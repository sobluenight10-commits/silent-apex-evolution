"""Bounded self-recursive evolution controller for Silent Apex.

Evolves three things under versioned guardrails:
1. Product candidates (generated code -> fixture tests -> private canary -> PPE public).
2. Candidate-selection weights and the generation prompt (versioned mutations).
3. Policy survival (rollback to the baseline genome when a mutation reduces fitness).
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests

import blueprints
import llm as llm_module
from apify_client import ApifyAPIError, ApifyClient
from engine_utils import make_actor_files, mutate_weights, portfolio_fitness, score_candidate, validate_spec
from sandbox import run_tests

ROOT = Path(__file__).resolve().parents[1]
GENOME_PATH = ROOT / "evolution" / "genome.json"
STATE_PATH = ROOT / "evolution" / "state.json"
REPORT_PATH = ROOT / "public" / "latest-report.json"
PUBLIC_STORE = "https://api.apify.com/v2"


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def spec_hash(spec: dict[str, Any]) -> str:
    """Fingerprint product behavior, not its title, price, formatting, or comments."""
    try:
        code = ast.dump(ast.parse(str(spec.get("worker_code", ""))), include_attributes=False)
    except (SyntaxError, ValueError):
        code = str(spec.get("worker_code", ""))
    domains = ",".join(sorted(str(domain).lower() for domain in spec.get("allowed_domains", [])))
    return hashlib.sha256((code + "\n" + domains).encode()).hexdigest()[:16]


def scan_market(queries: list[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for query in queries:
        try:
            response = requests.get(f"{PUBLIC_STORE}/store", params={"search": query, "limit": 10}, timeout=30)
            if response.status_code != 200:
                continue
            items = response.json().get("data", {}).get("items", [])
            stats = []
            for item in items:
                st = item.get("stats") or {}
                stats.append({
                    "actor": f"{item.get('username')}/{item.get('name')}",
                    "users_30d": st.get("totalUsers30Days", 0),
                    "rating": st.get("actorReviewRating", 0),
                })
            stats.sort(key=lambda row: row["users_30d"], reverse=True)
            top = stats[0] if stats else {"actor": None, "users_30d": 0, "rating": 0}
            # Demand proxy only. It is never represented as revenue for our future product.
            demand_score = round(min(100.0, sum(x["users_30d"] for x in stats[:5]) / 100.0), 2)
            results.append({"query": query, "demand_proxy": demand_score, "top_actor": top["actor"], "top_users_30d": top["users_30d"]})
        except Exception:
            continue
    return sorted(results, key=lambda row: row["demand_proxy"], reverse=True)


def refresh_portfolio(client: Any, portfolio: list[dict[str, Any]], now: datetime) -> tuple[list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    actor_ids = [item["actor_id"] for item in portfolio if item.get("status") in {"public", "private_canary", "tracked"}]
    analytics: dict[str, Any] = {}
    if actor_ids and hasattr(client, "analytics_breakdown"):
        try:
            analytics = client.analytics_breakdown(now.strftime("%Y-%m-01"), actor_ids)
        except Exception:
            warnings.append("analytics_breakdown_unavailable")
    updated: list[dict[str, Any]] = []
    for item in portfolio:
        item = dict(item)
        aid = item.get("actor_id")
        if item.get("status") in {"public", "private_canary", "tracked"}:
            try:
                actor = client.get_actor(aid)
                item["public_api_stats"] = {
                    "total_runs": (actor.get("stats") or {}).get("totalRuns"),
                    "total_users": (actor.get("stats") or {}).get("totalUsers"),
                }
                item["is_listed"] = actor.get("isListed")
            except Exception:
                warnings.append(f"public_stats_unavailable_{aid}")
            metrics = analytics.get(aid, {})
            item["paying_users"] = metrics.get("paying_users")
            item["profit_usd"] = metrics.get("profit_usd")
            item["cost_usd"] = metrics.get("cost_usd")
            item["total_runs"] = (item.get("public_api_stats") or {}).get("total_runs", item.get("total_runs", 0))
        updated.append(item)
    return updated, warnings


def apply_genome_mutation(genome: dict[str, Any], llm_result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"weights_changed": False, "prompt_changed": False, "rollback": False}
    mutated = json.loads(json.dumps(genome))
    suggestions = llm_result.get("weight_suggestions")
    if isinstance(suggestions, dict) and suggestions:
        new_weights = mutate_weights(genome["scoring_weights"], suggestions, 0.05)
        if new_weights != genome["scoring_weights"]:
            mutated["scoring_weights"] = new_weights
            out["weights_changed"] = True
    prompt = llm_result.get("prompt_suggestion")
    if isinstance(prompt, str) and 200 <= len(prompt) <= int(genome["mutation"]["max_prompt_chars"]):
        required_terms = ("run_job", "http_get", "test_cases", "JSON")
        forbidden = ("APIFY_TOKEN", "password", "CAPTCHA bypass", "os.environ")
        if all(term in prompt for term in required_terms) and not any(term in prompt for term in forbidden):
            if prompt != genome["prompt"]:
                mutated["prompt"] = prompt
                out["prompt_changed"] = True
    if out["weights_changed"] or out["prompt_changed"]:
        mutated["policy_version"] = int(genome.get("policy_version", 1)) + 1
        mutated["strategy_id"] = f"genome-v{mutated['policy_version']}"
    return {"genome": mutated, "mutation": out}


def rollback_if_needed(genome: dict[str, Any], state: dict[str, Any], current_fitness: float) -> tuple[dict[str, Any], bool]:
    baseline = state.get("baseline_genome")
    baseline_fitness = state.get("baseline_fitness")
    start_cycle = state.get("generation_start_cycle", 0)
    period = int(genome["mutation"]["cycles_per_generation"])
    if baseline and baseline_fitness is not None and state["cycle"] - start_cycle >= period:
        tolerance = float(genome["mutation"].get("rollback_tolerance", 0.20))
        if current_fitness < baseline_fitness - abs(tolerance):
            rolled = json.loads(json.dumps(baseline))
            rolled["policy_version"] = int(genome.get("policy_version", 1)) + 1
            rolled["strategy_id"] = f"rollback-to-v{baseline.get('policy_version')}-at-v{rolled['policy_version']}"
            state["baseline_genome"] = rolled
            state["baseline_fitness"] = current_fitness
            state["generation_start_cycle"] = state["cycle"]
            return rolled, True
        # Keep improved candidate as the new baseline after a successful evaluation window.
        state["baseline_genome"] = json.loads(json.dumps(genome))
        state["baseline_fitness"] = current_fitness
        state["generation_start_cycle"] = state["cycle"]
    return genome, False


def build_llm_user_context(genome: dict[str, Any], state: dict[str, Any], market: list[dict[str, Any]]) -> dict[str, Any]:
    seen_names = [item.get("spec_name") for item in state.get("portfolio", [])]
    recent_failures = [h for h in state.get("history", [])[-8:] if h.get("kind") in {"candidate_rejected", "canary_failed"}]
    active = [p for p in state.get("portfolio", []) if p.get("status") == "public"][:10]
    return {
        "objective": "Increase real owner-invisible net profit, not vanity users. Prefer evidence-linked B2B data tools with simple recurring demand.",
        "current_policy_prompt": genome["prompt"],
        "scoring_weights": genome["scoring_weights"],
        "weekly_production": {
            "target": int(genome.get("weekly_program_target", 2)),
            "published": int((state.get("weekly_production") or {}).get("published", 0)),
            "remaining": max(0, int(genome.get("weekly_program_target", 2)) - int((state.get("weekly_production") or {}).get("published", 0))),
        },
        "top_public_market_signals": market[:5],
        "existing_portfolio_safe_metrics": [
            {"title": p.get("title"), "paying_users": p.get("paying_users"), "profit_usd": p.get("profit_usd"), "total_runs": p.get("total_runs"), "status": p.get("status")}
            for p in active
        ],
        "already_used_names_do_not_repeat": seen_names,
        "recent_rejections_to_learn_from": recent_failures,
        "required_response_shape": {
            "candidate": "spec object following the system prompt fields",
            "weight_suggestions": "optional numeric weights for scoring_weights",
            "prompt_suggestion": "optional improved system prompt preserving run_job, http_get, test_cases, JSON requirements",
        },
    }


def utc_week_start(now: datetime) -> str:
    """Return Monday 00:00 UTC for deterministic weekly production windows."""
    midnight = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight - timedelta(days=midnight.weekday())).date().isoformat()


def update_weekly_status(weekly: dict[str, Any]) -> None:
    target = int(weekly["target"])
    published = int(weekly["published"])
    weekly["target_remaining"] = max(0, target - published)
    weekly["target_met"] = published >= target


def ensure_weekly_production(state: dict[str, Any], now: datetime, target: int) -> dict[str, Any]:
    """Create or roll weekly counters; only successful public promotions count as published."""
    week_start = utc_week_start(now)
    counter_names = ("generated", "validated", "canary_passed", "published", "rejected", "deprecated", "duplicates_skipped", "attempts")
    weekly = state.get("weekly_production")
    if not isinstance(weekly, dict) or weekly.get("week_start_utc") != week_start:
        if isinstance(weekly, dict) and weekly.get("week_start_utc"):
            previous = json.loads(json.dumps(weekly))
            update_weekly_status(previous)
            state.setdefault("weekly_production_history", []).append(previous)
            state["weekly_production_history"] = state["weekly_production_history"][-12:]
        weekly = {"week_start_utc": week_start, "target": int(target), **{name: 0 for name in counter_names}}
        state["weekly_production"] = weekly
    weekly["target"] = int(target)
    for name in counter_names:
        weekly[name] = int(weekly.get(name, 0))
    update_weekly_status(weekly)
    return weekly


def reconcile_verified_public_products(state: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Count verified manual and engine releases once, without counting private canaries."""
    weekly = state["weekly_production"]
    week_start = utc_week_start(now)
    verified_ids = set()
    for item in state.get("portfolio", []):
        status = item.get("status")
        verified = status == "public" or (
            status == "tracked"
            and item.get("public_release_verified") is True
            and item.get("pricing_model") == "PAY_PER_EVENT"
        )
        published_at = item.get("published_at")
        if not verified or not published_at or not item.get("actor_id"):
            continue
        try:
            published = datetime.fromisoformat(str(published_at).replace("Z", "+00:00"))
        except ValueError:
            continue
        if utc_week_start(published) == week_start:
            verified_ids.add(str(item["actor_id"]))
    weekly["published"] = max(int(weekly.get("published", 0)), len(verified_ids))
    weekly["verified_public_product_ids"] = sorted(verified_ids)
    update_weekly_status(weekly)
    return weekly


def process_candidate(
    candidate: dict[str, Any],
    source_kind: str,
    client: Any,
    genome: dict[str, Any],
    state: dict[str, Any],
    weekly: dict[str, Any],
    seen_hashes: set[str],
    failed_hashes: set[str],
    now: datetime,
    attempt_number: int,
) -> dict[str, Any]:
    """Run one candidate through every quality gate without quota-driven exceptions."""
    weekly["generated"] += 1
    experiment: dict[str, Any] = {
        "kind": "candidate_evaluation", "reason": None, "candidate_title": candidate.get("title"),
        "quality_score": None, "canary_passed": False, "promoted": False, "actor_url": None,
        "source_kind": source_kind, "attempt": attempt_number,
    }
    h = spec_hash(candidate)
    if h in seen_hashes or h in failed_hashes:
        weekly["duplicates_skipped"] += 1
        experiment["kind"] = "duplicate_skipped"
        experiment["reason"] = "duplicate_or_previously_failed_spec_skipped"
        return experiment

    spec_errors = validate_spec(candidate, genome["promotion"])
    test_result = run_tests(str(candidate.get("worker_code", "")), candidate.get("test_cases", [])) if not spec_errors else {"passed": False, "failures": spec_errors}
    quality = score_candidate(candidate, test_result, genome["scoring_weights"])
    experiment["quality_score"] = quality
    if spec_errors or not test_result.get("passed") or quality < float(genome["promotion"]["min_quality_score"]):
        failed_hashes.add(h)
        weekly["rejected"] += 1
        experiment["kind"] = "candidate_rejected"
        experiment["reason"] = "; ".join((spec_errors + test_result.get("failures", []))[:4]) or "quality threshold not met"
        state["history"].append({"cycle": state["cycle"], "attempt": attempt_number, "kind": "candidate_rejected", "title": candidate.get("title"), "reason": experiment["reason"][:300]})
        return experiment

    weekly["validated"] += 1
    if client is None:
        experiment["reason"] = "candidate passed offline tests; canary skipped because APIFY_TOKEN is not configured"
        return experiment

    try:
        actor_name = f"evo-{candidate['name']}-{state['cycle']}-{attempt_number}"[:44].rstrip("-")
        spec_for_actor = {**candidate, "actor_name": actor_name}
        files = make_actor_files(spec_for_actor)
        created = client.create_canary_actor(spec_for_actor, files)
        aid = created.get("id") or created.get("_id")
        client.build_actor(aid)
        smoke_rows = client.run_smoke(aid, candidate["smoke_input"], float(genome["promotion"]["max_smoke_charge_usd"]))
        canary_ok = isinstance(smoke_rows, list) and len(smoke_rows) > 0
        experiment["canary_passed"] = canary_ok
        if not canary_ok:
            failed_hashes.add(h)
            weekly["rejected"] += 1
            experiment["kind"] = "canary_failed"
            experiment["reason"] = "smoke run returned zero rows"
            state["history"].append({"cycle": state["cycle"], "attempt": attempt_number, "kind": "canary_failed", "title": candidate.get("title")})
            return experiment

        weekly["canary_passed"] += 1
        public_count = sum(1 for p in state["portfolio"] if p.get("status") == "public")
        if genome["promotion"]["auto_publish"] and public_count < int(genome["promotion"]["max_public_experiments"]):
            client.promote_ppe(aid, candidate)
            item = {
                "actor_id": aid, "title": candidate["title"], "spec_name": candidate["name"], "spec_hash": h,
                "status": "public", "published_at": now.isoformat(), "paying_users": None, "profit_usd": None, "cost_usd": None,
                "url": f"https://apify.com/silent-apex-data/{actor_name}", "quality_score": quality, "source_kind": source_kind,
            }
            state["portfolio"].append(item)
            seen_hashes.add(h)
            weekly["published"] += 1
            experiment["promoted"] = True
            experiment["kind"] = "candidate_promoted_public_ppe"
            experiment["actor_url"] = item["url"]
        else:
            state["portfolio"].append({"actor_id": aid, "title": candidate["title"], "spec_name": candidate["name"], "spec_hash": h, "status": "private_canary", "published_at": None})
            seen_hashes.add(h)
            experiment["reason"] = "canary passed; public cap or auto_publish setting kept it private"
    except Exception as exc:
        failed_hashes.add(h)
        weekly["rejected"] += 1
        experiment["kind"] = "canary_failed"
        status = getattr(exc, "status", None)
        operation = getattr(exc, "operation", None)
        detail = getattr(exc, "detail", "")
        experiment["reason"] = f"canary_deploy_or_smoke_failed_{type(exc).__name__}_{status or 'unknown'}"
        if operation:
            experiment["failure_operation"] = str(operation)[:80]
        if detail:
            experiment["failure_detail"] = str(detail)[:240]
        state["history"].append({"cycle": state["cycle"], "attempt": attempt_number, "kind": "canary_failed", "title": candidate.get("title"), "reason": experiment["reason"]})
    return experiment


def run_cycle(client: Any = None, llm_func: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    genome = read_json(GENOME_PATH)
    state = read_json(STATE_PATH)
    if (ROOT / "STOP").exists():
        report = {
            "schema_version": 2,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "data_complete": False,
            "status": "stopped_by_kill_switch",
            "portfolio": {"note": "STOP file present; no LLM call, deployment, or deprecation was performed."},
            "evolution": {"experiment": {"kind": "stopped"}},
            "warnings": ["STOP file present in repository"],
        }
        write_json(REPORT_PATH, report)
        return report
    now = datetime.now(timezone.utc)
    state["cycle"] = int(state.get("cycle", 0)) + 1
    warnings: list[str] = []
    market = scan_market(genome["demand_queries"])

    portfolio, portfolio_warnings = refresh_portfolio(client, state.get("portfolio", []), now) if client is not None else (state.get("portfolio", []), ["APIFY_TOKEN not configured; portfolio metrics unavailable"])
    warnings.extend(portfolio_warnings)
    state["portfolio"] = portfolio
    current_fitness = portfolio_fitness(portfolio, genome["fitness_weights"])

    if "baseline_genome" not in state:
        state["baseline_genome"] = json.loads(json.dumps(genome))
        state["baseline_fitness"] = current_fitness
        state["generation_start_cycle"] = state["cycle"]
    genome, did_rollback = rollback_if_needed(genome, state, current_fitness)

    # Kill/deprecate old zero-paying-user experiments.
    kill_after = int(genome["promotion"]["kill_after_days"])
    killed: list[str] = []
    for item in state["portfolio"]:
        if item.get("status") != "public" or not item.get("published_at"):
            continue
        age_days = (now - datetime.fromisoformat(item["published_at"].replace("Z", "+00:00"))).total_seconds() / 86400
        paying_users = item.get("paying_users")
        known_zero_paying_users = isinstance(paying_users, (int, float)) and not isinstance(paying_users, bool) and paying_users == 0
        if age_days >= kill_after and known_zero_paying_users and client is not None:
            try:
                client.mark_deprecated(item["actor_id"])
                item["status"] = "deprecated_zero_paying_users"
                killed.append(item.get("title", item["actor_id"]))
            except Exception:
                warnings.append(f"deprecate_failed_{item['actor_id']}")

    seen_hashes = set(state.get("seen_spec_hashes", []))
    failed_hashes = set(state.get("failed_spec_hashes", []))

    # The weekly target counts actual public PPE promotions, never candidate volume.
    weekly = ensure_weekly_production(state, now, int(genome.get("weekly_program_target", 2)))
    weekly = reconcile_verified_public_products(state, now)
    weekly["deprecated"] += len(killed)
    update_weekly_status(weekly)
    attempts_at_cycle_start = weekly["attempts"]
    published_at_cycle_start = weekly["published"]
    experiments: list[dict[str, Any]] = []
    mutation_info = apply_genome_mutation(genome, {})
    genome = mutation_info["genome"]
    mutation_out = mutation_info["mutation"]
    mutation_out["rollback"] = did_rollback

    public_count = sum(1 for p in state["portfolio"] if p.get("status") == "public")
    public_cap = int(genome["promotion"]["max_public_experiments"])
    if weekly["target_met"]:
        experiments.append({"kind": "policy_only", "reason": "weekly_target_already_met", "candidate_title": None, "quality_score": None, "canary_passed": False, "promoted": False, "actor_url": None, "source_kind": "none"})
    elif genome["promotion"]["auto_publish"] and public_count >= public_cap:
        experiments.append({"kind": "policy_only", "reason": "public_cap_reached_weekly_target_blocked", "candidate_title": None, "quality_score": None, "canary_passed": False, "promoted": False, "actor_url": None, "source_kind": "none"})
    else:
        # Each scheduled run is also a backfill: retry with fresh candidates until the
        # weekly target is met or the bounded attempt/publication budget is exhausted.
        max_attempts = max(1, int(genome["production"].get("max_generation_attempts_per_cycle", 4)))
        max_publications = max(1, int(genome["production"].get("max_publications_per_cycle", 2)))
        for attempt_number in range(1, max_attempts + 1):
            if weekly["published"] >= int(weekly["target"]):
                break
            if weekly["published"] - published_at_cycle_start >= max_publications:
                break
            weekly["attempts"] += 1
            llm_result: dict[str, Any] = {}
            attempt_error: str | None = None
            if llm_func is not None:
                try:
                    llm_result = llm_func(genome["prompt"], build_llm_user_context(genome, state, market))
                except Exception as exc:
                    attempt_error = f"llm_failed_{type(exc).__name__}"

            # At most one policy mutation per run, even when several candidates are tried.
            if attempt_number == 1:
                mutation_info = apply_genome_mutation(genome, llm_result)
                genome = mutation_info["genome"]
                mutation_out = mutation_info["mutation"]
                mutation_out["rollback"] = did_rollback

            candidate = llm_result.get("candidate") if isinstance(llm_result.get("candidate"), dict) else None
            source_kind = "llm" if candidate is not None else "blueprint_fallback"
            if candidate is None and (attempt_error or llm_func is None):
                if attempt_error:
                    warnings.append(attempt_error)
                candidate = blueprints.fallback_candidate()
            if candidate is None:
                experiments.append({"kind": "policy_only", "reason": "llm_returned_no_candidate", "candidate_title": None, "quality_score": None, "canary_passed": False, "promoted": False, "actor_url": None, "source_kind": "none", "attempt": attempt_number})
                continue

            experiments.append(process_candidate(candidate, source_kind, client, genome, state, weekly, seen_hashes, failed_hashes, now, attempt_number))
            update_weekly_status(weekly)
            # A missing/broken LLM has only one deterministic fallback; repeating it
            # cannot create a second distinct product and would only waste calls.
            if attempt_error or llm_func is None:
                break

    if not experiments:
        experiments.append({"kind": "policy_only", "reason": "no_candidate_generated", "candidate_title": None, "quality_score": None, "canary_passed": False, "promoted": False, "actor_url": None, "source_kind": "none"})
    update_weekly_status(weekly)

    state["seen_spec_hashes"] = sorted(seen_hashes)[-500:]
    state["failed_spec_hashes"] = sorted(failed_hashes)[-500:]
    state["history"] = (state.get("history") or [])[-50:]

    # Compute totals after candidate additions, keeping unknown values null rather than zero.
    public_items = [p for p in state["portfolio"] if p.get("status") in {"public", "tracked"}]
    all_profit_known = bool(public_items) and all(isinstance(p.get("profit_usd"), (int, float)) for p in public_items)
    all_cost_known = bool(public_items) and all(isinstance(p.get("cost_usd"), (int, float)) for p in public_items)
    all_users_known = bool(public_items) and all(isinstance(p.get("paying_users"), (int, float)) for p in public_items)
    monthly_profit = round(sum(float(p["profit_usd"]) for p in public_items), 4) if all_profit_known else None
    monthly_cost = round(sum(float(p["cost_usd"]) for p in public_items), 4) if all_cost_known else None
    paying_users = sum(int(p["paying_users"]) for p in public_items) if all_users_known else None

    report = {
        "schema_version": 2,
        "generated_at_utc": now.isoformat(),
        "data_complete": not warnings,
        "cycle": state["cycle"],
        "portfolio": {
            "public_experiments": sum(1 for p in state["portfolio"] if p.get("status") == "public"),
            "tracked_core_products": sum(1 for p in state["portfolio"] if p.get("status") == "tracked"),
            "paying_users_current_month": paying_users,
            "profit_usd_current_month": monthly_profit,
            "cost_usd_current_month": monthly_cost,
            "currency": "USD",
            "fitness_score": current_fitness,
            "items": [
                {"title": p.get("title"), "status": p.get("status"), "paying_users": p.get("paying_users"), "profit_usd": p.get("profit_usd"), "total_runs": p.get("total_runs"), "url": p.get("url")}
                for p in state["portfolio"] if p.get("status") in {"tracked", "public", "private_canary", "deprecated_zero_paying_users"}
            ],
        },
        "production": {
            "week_start_utc": weekly["week_start_utc"],
            "weekly_program_target": weekly["target"],
            "generated": weekly["generated"],
            "validated": weekly["validated"],
            "canary_passed": weekly["canary_passed"],
            "published": weekly["published"],
            "rejected": weekly["rejected"],
            "deprecated": weekly["deprecated"],
            "duplicates_skipped": weekly["duplicates_skipped"],
            "attempts": weekly["attempts"],
            "target_remaining": weekly["target_remaining"],
            "target_met": weekly["target_met"],
            "status": "target_met" if weekly["target_met"] else "backfill_required",
            "attempts_this_cycle": weekly["attempts"] - attempts_at_cycle_start,
            "published_this_cycle": weekly["published"] - published_at_cycle_start,
            "attainment_rule": "Only successful public PPE promotions count. Rejected, duplicate, offline-only, and private-canary candidates do not meet the target.",
        },
        "evolution": {
            "policy_version": genome["policy_version"],
            "strategy_id": genome["strategy_id"],
            "mutation": mutation_out,
            "source_kind": experiments[0].get("source_kind", "none"),
            "deprecated_this_cycle": killed,
            "experiment": experiments[0],
            "experiments": experiments,
        },
        "market_demand_proxy": market[:5],
        "guardrails": genome["promotion"],
        "production_guardrails": genome["production"],
        "warnings": warnings,
        "revenue_truth": "Only paying_users and profit_usd from Apify analytics represent payout-relevant results. Public users or free runs are not revenue.",
    }
    write_json(GENOME_PATH, genome)
    write_json(STATE_PATH, state)
    write_json(REPORT_PATH, report)
    return report


if __name__ == "__main__":
    token = os.environ.get("APIFY_TOKEN", "").strip()
    client = ApifyClient(token) if token else None
    result = run_cycle(client=client, llm_func=llm_module.complete_json if token else None)
    print(json.dumps({"cycle": result["cycle"], "data_complete": result["data_complete"], "experiment": result["evolution"]["experiment"]["kind"], "weekly_published": result["production"]["published"], "weekly_target": result["production"]["weekly_program_target"], "profit_usd": result["portfolio"]["profit_usd_current_month"], "warnings": result["warnings"]}))
