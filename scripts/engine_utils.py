"""Candidate validation, packaging, quality scoring, and policy fitness helpers."""
from __future__ import annotations

import copy
import json
import math
import re
from typing import Any
from urllib.parse import urlparse

BANNED_SOURCE_DOMAINS = {"reddit.com", "amazon.com", "instagram.com", "tiktok.com", "linkedin.com", "facebook.com"}
REQUIRED_SPEC_KEYS = ("name", "title", "description", "event_key", "event_price_usd", "allowed_domains", "worker_code", "test_cases", "smoke_input")


def validate_spec(spec: Any, promotion: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not isinstance(spec, dict):
        return ["candidate must be an object"]
    for key in REQUIRED_SPEC_KEYS:
        if key not in spec:
            errors.append(f"missing {key}")
    if errors:
        return errors
    name = spec.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,30}", name):
        errors.append("invalid slug name")
    event_key = spec.get("event_key")
    if not isinstance(event_key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,40}", event_key):
        errors.append("invalid event_key")
    try:
        price = float(spec["event_price_usd"])
        if not (promotion["min_event_price_usd"] <= price <= promotion["max_event_price_usd"]):
            errors.append("event price outside genome bounds")
    except (TypeError, ValueError):
        errors.append("event_price_usd must be numeric")

    domains = spec.get("allowed_domains")
    if not isinstance(domains, list) or not (1 <= len(domains) <= 8):
        errors.append("allowed_domains must contain 1..8 domains")
        domains = []
    clean_domains: list[str] = []
    for domain in domains:
        if not isinstance(domain, str) or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain.lower()):
            errors.append(f"invalid domain: {domain}")
            continue
        domain = domain.lower().removeprefix("www.")
        root = ".".join(domain.split(".")[-2:])
        if domain in BANNED_SOURCE_DOMAINS or root in BANNED_SOURCE_DOMAINS:
            errors.append(f"domain is disallowed by policy: {domain}")
        clean_domains.append(domain)
    spec["allowed_domains"] = sorted(set(clean_domains))

    text_blob = str(spec.get("worker_code", ""))
    for url in re.findall(r"https?://[^\s\"'<>]+", text_blob):
        host = (urlparse(url).netloc or "").lower().removeprefix("www.")
        if host and not any(host == d or host.endswith("." + d) for d in clean_domains):
            errors.append(f"worker URL host not in allowed_domains: {host}")
    description = str(spec.get("description", "")).lower()
    if any(term in description for term in ("guaranteed income", "100% accurate", "legal compliance guaranteed")):
        errors.append("description contains an unsupported guarantee")
    return sorted(set(errors))


def score_candidate(spec: dict[str, Any], test_result: dict[str, Any], weights: dict[str, float]) -> float:
    if not test_result.get("passed"):
        return 0.0
    tests_score = min(1.0, len(spec["test_cases"]) / 2.0)
    evidence_fields = sum(
        1 for case in spec["test_cases"] if "evidence_url" in (case.get("required_fields") or ["title", "evidence_url"])
    )
    evidence_score = min(1.0, evidence_fields / max(1, len(spec["test_cases"])))
    fit_score = 0.8 if 0.01 <= float(spec["event_price_usd"]) <= 0.10 else 0.3
    honest_score = 0.9 if "limitation" in str(spec["worker_code"]).lower() or "source" in str(spec["worker_code"]).lower() else 0.5
    total = (
        weights["test_reliability"] * tests_score
        + weights["evidence_value"] * evidence_score
        + weights["market_fit"] * fit_score
        + weights["honest_limits"] * honest_score
    )
    return round(min(1.0, total), 4)


def make_actor_files(spec: dict[str, Any]) -> dict[str, str]:
    event_key = spec["event_key"]
    allowed_json = json.dumps(spec["allowed_domains"])
    main_code = f'''from __future__ import annotations
import asyncio
from urllib.parse import urlparse
from apify import Actor
import requests
from .worker import run_job

ALLOWED_DOMAINS = {allowed_json}
EVENT_KEY = {event_key!r}

def http_get(url, timeout=20, **kwargs):
    parsed = urlparse(str(url))
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS):
        raise ValueError("URL domain is not allowlisted")
    response = requests.get(str(url), timeout=min(float(timeout or 20), 30), headers={{"User-Agent": "SilentApexResearch/1.0", **(kwargs.get("headers") or {{}})}})
    final_host = (urlparse(response.url).hostname or "").lower()
    if response.status_code >= 400 or not any(final_host == d or final_host.endswith("." + d) for d in ALLOWED_DOMAINS):
        raise RuntimeError(f"Source request failed: HTTP {{response.status_code}}")
    if len(response.content) > 2000000:
        raise RuntimeError("Response exceeds 2MB limit")
    return response.json()

async def main():
    async with Actor:
        data = await Actor.get_input() or {{}}
        query = str(data.get("query", "market research"))[:200]
        max_items = max(1, min(int(data.get("max_items", 10)), 50))
        rows = run_job(query, max_items, http_get) or []
        dataset = await Actor.open_dataset(alias="audits")
        is_ppe = Actor.get_charging_manager().get_pricing_info().is_pay_per_event
        written = 0
        for row in rows[:max_items]:
            if not isinstance(row, dict) or not row.get("title") or not row.get("evidence_url"):
                continue
            if is_ppe:
                charge = await Actor.charge(event_name=EVENT_KEY)
                if charge.event_charge_limit_reached:
                    break
            await dataset.push_data(row)
            written += 1
        await Actor.set_value("SUMMARY", {{"rows": written, "event_key": EVENT_KEY, "limitation": "Public-data screening output; verify evidence before business decisions."}})
        Actor.log.info(f"Completed: {{written}} rows")

if __name__ == "__main__":
    asyncio.run(main())
'''
    actor_json = {
        "actorSpecification": 1,
        "name": spec["name"][:40],
        "title": spec["title"],
        "version": "0.1",
        "buildTag": "latest",
        "output": "./output_schema.json",
        "storages": {"datasets": {"default": "./dataset_schema.json", "audits": "./dataset_schema.json"}},
    }
    input_schema = {
        "title": "Research input",
        "type": "object",
        "schemaVersion": 1,
        "properties": {
            "query": {"title": "Research query", "description": "Keyword or topic to investigate.", "type": "string", "editor": "textfield", "prefill": "market research", "minLength": 2, "maxLength": 200},
            "max_items": {"title": "Maximum items", "description": "Maximum rows to return (1 to 50).", "type": "integer", "editor": "number", "prefill": 10, "minimum": 1, "maximum": 50},
        },
        "required": ["query"],
    }
    output_schema = {
        "actorOutputSchemaVersion": 1,
        "title": "Research rows",
        "properties": {"results": {"type": "string", "title": "Results", "template": "{{storages.datasets.audits.apiUrl}}/items"}},
    }
    dataset_schema = {
        "actorSpecification": 1,
        "title": "Evidence-linked row",
        "fields": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "title": "Title"},
                "evidence_url": {"type": "string", "title": "Evidence URL"},
                "text": {"type": "string", "title": "Text"},
                "score": {"type": "number", "title": "Heuristic score"},
            },
            "required": ["title", "evidence_url"],
        },
    }
    readme = (
        f"# {spec['title']}\n\n{spec['description']}\n\n"
        "## Limits\n\nPublic-data research output only. Scores are heuristics, not demand guarantees. "
        "Sources are returned for manual verification. No login, personal-data collection, or external outreach is performed.\n"
    )
    return {
        "Dockerfile": "FROM apify/actor-python:3.12\nCOPY requirements.txt ./\nRUN pip install --no-cache-dir -r requirements.txt\nCOPY src ./src\nCMD [\"python\", \"-m\", \"src.main\"]\n",
        "requirements.txt": "requests>=2.32,<3\napify>=2.0,<4\n",
        ".actor/actor.json": json.dumps(actor_json, indent=2),
        ".actor/input_schema.json": json.dumps(input_schema, indent=2),
        ".actor/output_schema.json": json.dumps(output_schema, indent=2),
        ".actor/dataset_schema.json": json.dumps(dataset_schema, indent=2),
        "src/__init__.py": "",
        "src/worker.py": spec["worker_code"],
        "src/main.py": main_code,
        "README.md": readme,
    }


def portfolio_fitness(items: list[dict[str, Any]], weights: dict[str, float]) -> float:
    profit = sum(float(item.get("profit_usd") or 0) for item in items)
    paying = sum(int(item.get("paying_users") or 0) for item in items)
    runs = sum(int(item.get("total_runs") or 0) for item in items)
    cost = sum(float(item.get("cost_usd") or 0) for item in items)
    return round(
        weights["profit_usd"] * profit
        + weights["paying_users"] * paying
        + weights["log_runs"] * math.log1p(max(0, runs))
        - weights["cost_penalty"] * cost,
        4,
    )


def mutate_weights(current: dict[str, float], suggestions: dict[str, Any], step: float) -> dict[str, float]:
    result = copy.deepcopy(current)
    for key in result:
        value = suggestions.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            result[key] = round(max(0.05, min(0.70, float(value))), 4)
    total = sum(result.values())
    return {key: round(value / total, 4) for key, value in result.items()}
