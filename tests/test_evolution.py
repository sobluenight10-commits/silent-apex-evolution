from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import blueprints  # noqa: E402
import evolve  # noqa: E402
from engine_utils import make_actor_files, validate_spec  # noqa: E402
from sandbox import run_tests, validate_source  # noqa: E402


def fresh_state() -> dict:
    """Isolated state independent of real weekly production and portfolio history."""
    return {
        "cycle": 0,
        "portfolio": [],
        "history": [],
        "seen_spec_hashes": [],
        "failed_spec_hashes": [],
    }


class FakeClient:
    def __init__(self) -> None:
        self.promoted: list[str] = []
        self.deprecated: list[str] = []

    def analytics_breakdown(self, month, actor_ids):
        return {aid: {"paying_users": 2 if aid == "canary-1" else 0, "free_users": 1, "profit_usd": 4.5 if aid == "canary-1" else 0.0, "cost_usd": 0.2} for aid in actor_ids}

    def get_actor(self, aid):
        return {"isListed": True if aid.startswith("canary") else False, "stats": {"totalRuns": 5 if aid.startswith("canary") else 1, "totalUsers": 2}}

    def create_canary_actor(self, spec, files):
        assert "src/worker.py" in files and "src/main.py" in files
        return {"id": "canary-1"}

    def build_actor(self, aid):
        return {"status": "SUCCEEDED"}

    def run_smoke(self, aid, input_data, max_charge):
        return [{"title": "Smoke row", "evidence_url": "https://example.com/1"}]

    def promote_ppe(self, aid, spec):
        self.promoted.append(aid)
        return {}

    def mark_deprecated(self, aid):
        self.deprecated.append(aid)
        return {}


class MultiFakeClient(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.created = 0

    def create_canary_actor(self, spec, files):
        assert "src/worker.py" in files and "src/main.py" in files
        self.created += 1
        return {"id": f"canary-{self.created}"}


class SandboxTests(unittest.TestCase):
    def test_blocks_env_and_subprocess(self):
        self.assertTrue(validate_source("import os\n" + blueprints.WORKER_CODE))
        bad = blueprints.WORKER_CODE + "\nX = os.environ\n"
        self.assertTrue(any("import" in e or "environ" in e for e in validate_source("import os\n" + bad)))

    def test_title_price_and_comment_changes_do_not_create_a_new_product(self):
        spec = blueprints.fallback_candidate()
        renamed = copy.deepcopy(spec)
        renamed["title"] = "Renamed Clone"
        renamed["event_price_usd"] = 0.09
        renamed["worker_code"] += "\n# cosmetic comment\n"
        self.assertEqual(evolve.spec_hash(spec), evolve.spec_hash(renamed))

    def test_fallback_blueprint_passes_fixture_tests(self):
        result = run_tests(blueprints.WORKER_CODE, blueprints.fallback_candidate()["test_cases"])
        self.assertTrue(result["passed"], result)

    def test_spec_validation_rejects_price_and_domain(self):
        spec = blueprints.fallback_candidate()
        spec["event_price_usd"] = 5.0
        spec["allowed_domains"] = ["reddit.com"]
        errors = validate_spec(spec, {"min_event_price_usd": 0.01, "max_event_price_usd": 0.1})
        self.assertTrue(any("price" in e for e in errors))
        self.assertTrue(any("domain" in e for e in errors))


class EvolutionCycleTests(unittest.TestCase):
    def test_promotes_canary_once_and_uses_null_until_metrics_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            genome = copy.deepcopy(json.loads((ROOT / "evolution/genome.json").read_text()))
            state = fresh_state()
            gp, sp, rp = tmp_path / "genome.json", tmp_path / "state.json", tmp_path / "report.json"
            gp.write_text(json.dumps(genome))
            sp.write_text(json.dumps(state))
            fake = FakeClient()

            def fake_llm(system, user):
                return {"candidate": blueprints.fallback_candidate()}

            with patch.object(evolve, "GENOME_PATH", gp), patch.object(evolve, "STATE_PATH", sp), patch.object(evolve, "REPORT_PATH", rp), patch.object(evolve, "scan_market", return_value=[]):
                first = evolve.run_cycle(client=fake, llm_func=fake_llm)
                self.assertTrue(first["evolution"]["experiment"]["promoted"])
                self.assertEqual(first["evolution"]["experiment"]["kind"], "candidate_promoted_public_ppe")
                # Newly promoted products have unknown analytics on the same cycle, never invented 0.
                self.assertIsNone(first["portfolio"]["profit_usd_current_month"])
                self.assertEqual(fake.promoted, ["canary-1"])

                second = evolve.run_cycle(client=fake, llm_func=fake_llm)
                self.assertEqual(second["evolution"]["experiment"]["reason"], "duplicate_or_previously_failed_spec_skipped")
                self.assertEqual(len(fake.promoted), 1)
                self.assertIsNotNone(second["portfolio"]["profit_usd_current_month"])
                self.assertTrue(second["data_complete"])

    def test_publishes_two_distinct_products_and_stops_after_weekly_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            genome = copy.deepcopy(json.loads((ROOT / "evolution/genome.json").read_text()))
            state = fresh_state()
            gp, sp, rp = tmp_path / "genome.json", tmp_path / "state.json", tmp_path / "report.json"
            gp.write_text(json.dumps(genome))
            sp.write_text(json.dumps(state))
            fake = MultiFakeClient()
            first_spec = blueprints.fallback_candidate()
            second_spec = copy.deepcopy(first_spec)
            second_spec["name"] = "second-buyer-pain-radar"
            second_spec["title"] = "Second Buyer Pain Radar"
            second_spec["event_key"] = "second-buyer-row"
            second_spec["worker_code"] = second_spec["worker_code"].replace("relevance = pain * 2 + payment * 3", "relevance = pain * 3 + payment * 4")
            candidates = [first_spec, second_spec]
            calls = []

            def fake_llm(system, user):
                calls.append(user["weekly_production"])
                return {"candidate": copy.deepcopy(candidates[len(calls) - 1])}

            with patch.object(evolve, "GENOME_PATH", gp), patch.object(evolve, "STATE_PATH", sp), patch.object(evolve, "REPORT_PATH", rp), patch.object(evolve, "scan_market", return_value=[]):
                report = evolve.run_cycle(client=fake, llm_func=fake_llm)
                production = report["production"]
                self.assertEqual(production["weekly_program_target"], 2)
                self.assertEqual(production["generated"], 2)
                self.assertEqual(production["validated"], 2)
                self.assertEqual(production["canary_passed"], 2)
                self.assertEqual(production["published"], 2)
                self.assertTrue(production["target_met"])
                self.assertEqual(len(fake.promoted), 2)
                self.assertEqual(len(calls), 2)
                self.assertEqual(len(report["evolution"]["experiments"]), 2)

                def unexpected_llm(system, user):
                    raise AssertionError("LLM must not run after the weekly target is met")

                second = evolve.run_cycle(client=fake, llm_func=unexpected_llm)
                self.assertEqual(second["evolution"]["experiment"]["reason"], "weekly_target_already_met")
                self.assertEqual(second["production"]["published"], 2)
                self.assertEqual(len(fake.promoted), 2)

    def test_failed_candidates_never_fill_weekly_publication_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            genome = copy.deepcopy(json.loads((ROOT / "evolution/genome.json").read_text()))
            state = fresh_state()
            gp, sp, rp = tmp_path / "genome.json", tmp_path / "state.json", tmp_path / "report.json"
            gp.write_text(json.dumps(genome))
            sp.write_text(json.dumps(state))
            fake = MultiFakeClient()
            calls = 0

            def bad_llm(system, user):
                nonlocal calls
                calls += 1
                spec = blueprints.fallback_candidate()
                spec["name"] = f"bad-product-{calls}"
                spec["title"] = f"Bad Product {calls}"
                spec["event_price_usd"] = 5.0
                return {"candidate": spec}

            with patch.object(evolve, "GENOME_PATH", gp), patch.object(evolve, "STATE_PATH", sp), patch.object(evolve, "REPORT_PATH", rp), patch.object(evolve, "scan_market", return_value=[]):
                report = evolve.run_cycle(client=fake, llm_func=bad_llm)
                self.assertEqual(report["production"]["rejected"], 1)
                self.assertEqual(report["production"]["duplicates_skipped"], 3)
                self.assertEqual(report["production"]["published"], 0)
                self.assertFalse(report["production"]["target_met"])
                self.assertEqual(report["production"]["status"], "backfill_required")
                self.assertEqual(fake.promoted, [])

    def test_weekly_counters_roll_over_on_monday_utc(self):
        state = {"weekly_production_history": []}
        first = evolve.ensure_weekly_production(state, datetime(2027, 1, 7, 23, 0, tzinfo=timezone.utc), 2)
        first["published"] = 2
        evolve.update_weekly_status(first)
        second = evolve.ensure_weekly_production(state, datetime(2027, 1, 11, 0, 0, tzinfo=timezone.utc), 2)
        self.assertEqual(second["week_start_utc"], "2027-01-11")
        self.assertEqual(second["published"], 0)
        self.assertFalse(second["target_met"])
        self.assertEqual(len(state["weekly_production_history"]), 1)
        self.assertTrue(state["weekly_production_history"][0]["target_met"])

    def test_underperforming_genome_rolls_back(self):
        genome = json.loads((ROOT / "evolution/genome.json").read_text())
        baseline = copy.deepcopy(genome)
        state = {"cycle": 5, "generation_start_cycle": 1, "baseline_genome": baseline, "baseline_fitness": 100.0}
        updated, rolled = evolve.rollback_if_needed(genome, state, 10.0)
        self.assertTrue(rolled)
        self.assertIn("rollback-to-v1", updated["strategy_id"])

    def test_unknown_paying_user_metrics_never_trigger_deprecation(self):
        class UnknownMetricsClient(FakeClient):
            def analytics_breakdown(self, month, actor_ids):
                return {}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            genome = copy.deepcopy(json.loads((ROOT / "evolution/genome.json").read_text()))
            state = fresh_state()
            state["portfolio"].append({
                "actor_id": "old-public", "title": "Old experiment", "spec_name": "old-experiment",
                "status": "public", "published_at": "2020-01-01T00:00:00+00:00",
                "paying_users": None, "profit_usd": None, "cost_usd": None,
            })
            gp, sp, rp = tmp_path / "genome.json", tmp_path / "state.json", tmp_path / "report.json"
            gp.write_text(json.dumps(genome))
            sp.write_text(json.dumps(state))
            fake = UnknownMetricsClient()
            with patch.object(evolve, "GENOME_PATH", gp), patch.object(evolve, "STATE_PATH", sp), patch.object(evolve, "REPORT_PATH", rp), patch.object(evolve, "scan_market", return_value=[]):
                evolve.run_cycle(client=fake, llm_func=None)
                saved = json.loads(sp.read_text())
                old = next(item for item in saved["portfolio"] if item["actor_id"] == "old-public")
                self.assertEqual(old["status"], "public")
                self.assertNotIn("old-public", fake.deprecated)

    def test_kill_switch_stops_without_client_or_llm_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for name in ['genome.json', 'state.json']:
                (tmp_path / name).write_text((ROOT / 'evolution' / name).read_text())
            (tmp_path / 'STOP').write_text('STOP')
            with patch.object(evolve, 'ROOT', tmp_path), patch.object(evolve, 'GENOME_PATH', tmp_path / 'genome.json'), patch.object(evolve, 'STATE_PATH', tmp_path / 'state.json'), patch.object(evolve, 'REPORT_PATH', tmp_path / 'report.json'):
                report = evolve.run_cycle(client=FakeClient(), llm_func=lambda s, u: (_ for _ in ()).throw(RuntimeError('should not be called')))
                self.assertEqual(report['status'], 'stopped_by_kill_switch')

    def test_generated_actor_input_schema_uses_editor_and_prefill(self):
        files = make_actor_files(blueprints.fallback_candidate())
        schema = json.loads(files[".actor/input_schema.json"])
        for prop in schema["properties"].values():
            self.assertIn("editor", prop)
            self.assertIn("prefill", prop)
        actor_schema = json.loads(files[".actor/actor.json"])
        self.assertIn("audits", actor_schema["storages"]["datasets"])
        self.assertIn('Actor.open_dataset(alias="audits")', files["src/main.py"])
        self.assertIn("await dataset.push_data(row)", files["src/main.py"])
        self.assertNotIn("await Actor.push_data(row)", files["src/main.py"])
        output_schema = json.loads(files[".actor/output_schema.json"])
        self.assertIn("storages.datasets.audits.apiUrl", output_schema["properties"]["results"]["template"])


if __name__ == "__main__":
    unittest.main()
