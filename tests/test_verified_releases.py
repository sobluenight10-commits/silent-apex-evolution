from __future__ import annotations

import unittest
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import evolve
from evolve import ensure_weekly_production, reconcile_verified_public_products


NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


class VerifiedReleaseTests(unittest.TestCase):
    def test_manual_and_engine_releases_count_once_with_strict_verification(self):
        state = {
            "portfolio": [
                {"actor_id": "sponsor", "status": "tracked", "pricing_model": "PAY_PER_EVENT", "public_release_verified": True, "published_at": "2026-12-31T20:25:33+00:00"},
                {"actor_id": "radar", "status": "tracked", "pricing_model": "PAY_PER_EVENT", "public_release_verified": True, "published_at": "2027-01-01T01:00:00+00:00"},
                {"actor_id": "engine", "status": "public", "published_at": "2027-01-01T02:00:00+00:00"},
                {"actor_id": "private", "status": "private_canary", "published_at": "2027-01-01T02:00:00+00:00"},
                {"actor_id": "unknown", "status": "tracked", "published_at": "2027-01-01T02:00:00+00:00"},
                {"actor_id": "old", "status": "public", "published_at": "2026-12-01T02:00:00+00:00"},
            ]
        }
        ensure_weekly_production(state, NOW, 3)
        weekly = reconcile_verified_public_products(state, NOW)
        self.assertEqual(weekly["published"], 3)
        self.assertTrue(weekly["target_met"])
        self.assertEqual(weekly["verified_public_product_ids"], ["engine", "radar", "sponsor"])

    def test_unverified_products_never_fill_quota(self):
        state = {"portfolio": [{"actor_id": "tracked", "status": "tracked", "published_at": "2027-01-01T00:00:00+00:00"}]}
        ensure_weekly_production(state, NOW, 2)
        weekly = reconcile_verified_public_products(state, NOW)
        self.assertEqual(weekly["published"], 0)
        self.assertFalse(weekly["target_met"])

    def test_two_verified_tracked_products_stop_generation_in_full_cycle(self):
        root = Path(evolve.__file__).resolve().parents[1]
        genome = json.loads((root / "evolution" / "genome.json").read_text())
        published_at = datetime.now(timezone.utc).isoformat()
        state = {
            "portfolio": [
                {"actor_id": "sponsor", "title": "SponsorScan", "status": "tracked", "pricing_model": "PAY_PER_EVENT", "public_release_verified": True, "published_at": published_at},
                {"actor_id": "radar", "title": "LaufzeitRadar", "status": "tracked", "pricing_model": "PAY_PER_EVENT", "public_release_verified": True, "published_at": published_at},
            ],
            "history": [],
        }

        class Client:
            def analytics_breakdown(self, month, actor_ids):
                return {}

            def get_actor(self, actor_id):
                return {"stats": {"totalRuns": 1, "totalUsers": 1}, "isListed": None}

        with tempfile.TemporaryDirectory() as tmp:
            gp, sp, rp = Path(tmp) / "genome.json", Path(tmp) / "state.json", Path(tmp) / "report.json"
            gp.write_text(json.dumps(genome))
            sp.write_text(json.dumps(state))

            def unexpected_llm(system, user):
                raise AssertionError("LLM must stop when two verified public products meet the target")

            with patch.object(evolve, "GENOME_PATH", gp), patch.object(evolve, "STATE_PATH", sp), patch.object(evolve, "REPORT_PATH", rp), patch.object(evolve, "scan_market", return_value=[]):
                report = evolve.run_cycle(client=Client(), llm_func=unexpected_llm)
        self.assertEqual(report["production"]["published"], 2)
        self.assertTrue(report["production"]["target_met"])
        self.assertEqual(report["evolution"]["experiment"]["reason"], "weekly_target_already_met")


if __name__ == "__main__":
    unittest.main()
