from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from release_laufzeitrader import (
    ACTOR_NAME,
    EVENT_NAME,
    ReleaseClient,
    active_pricing,
    error_record,
    release,
    update_state,
    validate_rows,
    verify_public_configuration,
)


def rows(count=2):
    return [{"signal_id": str(i), "evidence_url": "https://ted.europa.eu/en/notice/-/detail/1-2026", "re_tender_status": "not_confirmed", "contract_end_date": "2027-12-31"} for i in range(count)]


def public_actor():
    return {
        "id": "radar-id",
        "isPublic": True,
        "isListed": None,
        "title": "LaufzeitRadar",
        "stats": {"totalRuns": 2},
        "taggedBuilds": {"latest": {"buildId": "build-1"}},
        "pricingInfos": [{
            "pricingModel": "PAY_PER_EVENT",
            "startedAt": "2027-01-01T00:00:00+00:00",
            "pricingPerEvent": {"actorChargeEvents": {EVENT_NAME: {"eventPriceUsd": 0.02}}},
        }],
    }


class ReleaseGateTests(unittest.TestCase):
    def test_payload_contains_real_source_and_no_invalid_run_option(self):
        client = ReleaseClient("token")
        payload = client.actor_payload()
        self.assertEqual(payload["versions"][0]["versionNumber"], "0.1")
        self.assertNotIn("maxItems", payload["defaultRunOptions"])
        names = {item["name"] for item in payload["versions"][0]["sourceFiles"]}
        self.assertIn("src/laufzeitrader.py", names)
        self.assertIn(".actor/input_schema.json", names)

    def test_private_canary_omits_ppe_only_charge_parameter(self):
        class Resp:
            def __init__(self, body):
                self.body = body

            def json(self):
                return self.body

        def invoke(limit):
            client = ReleaseClient("token")
            calls = []

            def request(method, url, operation, **kwargs):
                calls.append((operation, kwargs))
                if operation == "run_start":
                    return Resp({"data": {"id": "run", "status": "SUCCEEDED", "defaultDatasetId": "dataset", "defaultKeyValueStoreId": "store"}})
                if operation == "dataset_items":
                    return Resp([{"id": 1}])
                return Resp({"rows_written": 1})

            client.api._request = request
            client.run("actor", {}, limit)
            return next(kwargs["params"] for operation, kwargs in calls if operation == "run_start")

        self.assertNotIn("maxTotalChargeUsd", invoke(None))
        self.assertEqual(invoke(0.04)["maxTotalChargeUsd"], 0.04)

    def test_rows_require_unique_official_evidence(self):
        validate_rows(rows(), 2)
        with self.assertRaises(RuntimeError):
            validate_rows([], 2)
        duplicate = rows()
        duplicate[1]["signal_id"] = duplicate[0]["signal_id"]
        with self.assertRaises(RuntimeError):
            validate_rows(duplicate, 2)

    def test_public_config_strict_but_owner_charge_counts_are_observations(self):
        actor = public_actor()
        verify_public_configuration(actor)
        wrong = public_actor()
        wrong["pricingInfos"][0]["pricingPerEvent"]["actorChargeEvents"]["apify-default-dataset-item"] = {"eventPriceUsd": 0.02}
        with self.assertRaises(RuntimeError):
            verify_public_configuration(wrong)

    def test_existing_public_actor_recovers_without_owner_charge_expectation(self):
        fake_client = object.__new__(ReleaseClient)
        fake_client.get_named_actor = lambda: public_actor()
        fake_client.get_actor = lambda actor_id: public_actor()
        fake_client.run = lambda actor_id, input_data, max_charge: (
            {"id": "public-run", "chargedEventCounts": {}},
            rows(2),
            {"rows_written": 2},
        )
        with tempfile.TemporaryDirectory() as tmp:
            release_path = Path(tmp) / "release.json"
            error_path = Path(tmp) / "error.json"
            error_path.write_text("old error")
            with patch("release_laufzeitrader.ReleaseClient", return_value=fake_client), patch("release_laufzeitrader.RELEASE_PATH", release_path), patch("release_laufzeitrader.ERROR_PATH", error_path), patch("release_laufzeitrader.update_state") as update:
                with patch.dict("os.environ", {"APIFY_TOKEN": "secret"}):
                    result = release()
        self.assertTrue(result["public_release_verified"])
        self.assertFalse(result["external_customer_billing_verified"])
        self.assertEqual(result["platform_charged_event_counts"], {})
        self.assertIsNone(result["paying_customers"])
        self.assertTrue(update.called)
        self.assertFalse(error_path.exists())

    def test_error_record_redacts_apify_token(self):
        record = error_record(RuntimeError("failed for secret-value"), "secret-value")
        self.assertNotIn("secret-value", json.dumps(record))

    def test_active_pricing_ignores_future_price(self):
        actor = {"pricingInfos": [
            {"pricingModel": "PAY_PER_EVENT", "startedAt": "2020-01-01T00:00:00+00:00"},
            {"pricingModel": "PAY_PER_USAGE", "startedAt": "2999-01-01T00:00:00+00:00"},
        ]}
        self.assertEqual(active_pricing(actor)["pricingModel"], "PAY_PER_EVENT")

    def test_state_marks_two_real_products_verified(self):
        release_data = {
            "actor_id": "radar-id",
            "actor_url": "https://apify.com/silent-apex-data/laufzeitrader",
            "published_at": "2027-01-01T01:00:00+00:00",
            "private_smoke_rows": None,
            "public_smoke_rows": 2,
            "platform_charged_event_counts": {},
            "verified_at": "2027-01-01T01:05:00+00:00",
        }
        sponsor = {
            "title": "SponsorScan",
            "isPublic": True,
            "stats": {"totalRuns": 1},
            "pricingInfos": [{"pricingModel": "PAY_PER_EVENT", "startedAt": "2026-12-31T20:25:33+00:00"}],
        }
        client = ReleaseClient("token")
        client.get_actor = lambda actor_id: sponsor
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"portfolio": [{"actor_id": "r2NGOl6pdu3wEoDRf", "status": "tracked"}], "history": []}))
            with patch("release_laufzeitrader.STATE_PATH", path):
                update_state(release_data, client)
            state = json.loads(path.read_text())
        verified = {item["actor_id"] for item in state["portfolio"] if item.get("public_release_verified")}
        self.assertEqual(verified, {"r2NGOl6pdu3wEoDRf", "radar-id"})
        self.assertEqual(state["portfolio"][1]["spec_name"], ACTOR_NAME)


if __name__ == "__main__":
    unittest.main()
