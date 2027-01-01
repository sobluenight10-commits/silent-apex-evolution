from __future__ import annotations

import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import requests

from src.laufzeitrader import (
    EVENT_NAME,
    InputError,
    TedAPIError,
    _values,
    build_query,
    collect_signals,
    notice_rows,
    search_page,
    validate_input,
)

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2027, 1, 1)


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def fixture_notice(pub="123456-2026", end="2027-06-30+02:00"):
    return {
        "publication-number": pub,
        "procedure-identifier": "procedure-1",
        "title-proc": {"deu": "Gebäudereinigung", "eng": "Building cleaning"},
        "description-proc": {"eng": "Public cleaning contract"},
        "publication-date": "2026-12-15+01:00",
        "buyer-name": {"deu": ["Stadt Beispiel"]},
        "buyer-city": {"deu": ["Frankfurt am Main"]},
        "classification-cpv": ["90910000", "90911200", "90911200"],
        "contract-conclusion-date": "2026-12-01+01:00",
        "winner-name": {"deu": ["Example Facility GmbH"]},
        "winner-identifier": {"deu": ["winner-1"]},
        "result-value-notice": "125000.50",
        "result-value-cur-notice": "EUR",
        "contract-duration-start-date-lot": ["2027-01-01+01:00"],
        "contract-duration-end-date-lot": [end, end],
        "renewal-maximum-lot": [1],
        "renewal-description-lot": {"deu": ["Option"]},
        "links": {"html": {"ENG": f"https://ted.europa.eu/en/notice/-/detail/{pub}"}},
    }


class InputTests(unittest.TestCase):
    def test_defaults_and_bounded_query(self):
        config = validate_input({}, TODAY)
        self.assertEqual(config["buyer_country"], "DEU")
        self.assertEqual(config["cpv_codes"], ["90910000"])
        self.assertEqual(config["expiry_to"].isoformat(), "2028-12-31")
        query = build_query(config)
        self.assertIn("contract-duration-end-date-lot>=20270101", query)
        self.assertIn("contract-duration-end-date-lot<=20281231", query)
        self.assertIn("form-type=result", query)

    def test_multiple_cpv_query_is_valid_syntax(self):
        config = validate_input({"cpvCodes": ["72000000", "90910000"]}, TODAY)
        query = build_query(config)
        self.assertIn("classification-cpv IN (72000000 90910000)", query)
        self.assertNotIn("=IN", query)

    def test_invalid_inputs_are_rejected(self):
        bad = [
            {"buyerCountry": "DE"},
            {"cpvCodes": ["9091000"]},
            {"cpvCodes": []},
            {"maxResults": 0},
            {"maxResults": True},
            {"maxResults": 1.5},
            {"maxNoticesToScan": 15001},
            {"preferredLanguage": "en"},
            {"asOfDate": "01/01/2027"},
        ]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(InputError):
                validate_input(item, TODAY)


class ParsingTests(unittest.TestCase):
    def test_deduplicates_identical_periods_and_preserves_evidence(self):
        config = validate_input({"preferredLanguage": "deu"}, TODAY)
        rows = notice_rows(fixture_notice(), config, "2027-01-01T00:00:00+00:00")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["title"], "Gebäudereinigung")
        self.assertEqual(row["contract_end_date"], "2027-06-30")
        self.assertEqual(row["days_to_expiry"], 180)
        self.assertEqual(row["expiry_bucket"], "91-180_days")
        self.assertEqual(row["winner_attribution"], "single_notice_level_winner")
        self.assertEqual(row["award_value_notice_total"], 125000.5)
        self.assertEqual(row["cpv_codes"], ["90910000", "90911200"])
        self.assertEqual(row["re_tender_status"], "not_confirmed")

    def test_multiple_winners_are_not_assigned_to_period(self):
        notice = fixture_notice()
        notice["winner-name"] = {"deu": ["A GmbH", "B GmbH"]}
        rows = notice_rows(notice, validate_input({}, TODAY), "now")
        self.assertEqual(rows[0]["winner_attribution"], "multiple_notice_level_winners_not_assigned_to_period")

    def test_missing_winner_and_value_remain_unknown(self):
        notice = fixture_notice()
        del notice["winner-name"]
        notice["result-value-notice"] = "not-a-number"
        row = notice_rows(notice, validate_input({}, TODAY), "now")[0]
        self.assertEqual(row["winner_names"], [])
        self.assertEqual(row["winner_attribution"], "not_published_in_notice")
        self.assertIsNone(row["award_value_notice_total"])

    def test_mismatched_start_arrays_are_not_zipped(self):
        notice = fixture_notice()
        notice["contract-duration-start-date-lot"] = ["2026-01-01", "2026-02-01", "2026-03-01"]
        row = notice_rows(notice, validate_input({}, TODAY), "now")[0]
        self.assertIsNone(row["contract_start_date"])
        self.assertEqual(row["period_mapping"], "notice_level_end_date_unpaired_start")

    def test_invalid_publication_number_is_discarded(self):
        notice = fixture_notice(pub="not a publication")
        self.assertEqual(notice_rows(notice, validate_input({}, TODAY), "now"), [])

    def test_multilingual_flattening_is_deterministic(self):
        self.assertEqual(_values({"eng": ["Hello"], "deu": ["Hallo"]}, "deu"), ["Hallo", "Hello"])


class CollectionTests(unittest.TestCase):
    def test_collection_caps_results_and_reports_coverage(self):
        first = fixture_notice("111111-2026", "2027-07-01")
        second = fixture_notice("222222-2026", "2027-05-01")
        second["winner-name"] = {"deu": ["Zweite GmbH"]}
        session = FakeSession([FakeResponse(body={"totalNoticeCount": 2, "notices": [first, second]})])
        rows, summary = collect_signals({"maxResults": 1, "maxNoticesToScan": 5}, session, TODAY)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["publication_number"], "222222-2026")
        self.assertEqual(summary["eligible_unique_periods_scanned"], 2)
        self.assertTrue(summary["result_cap_applied"])
        self.assertFalse(summary["scan_cap_applied"])
        self.assertEqual(len(session.calls), 1)

    def test_empty_upstream_result_is_not_a_row(self):
        session = FakeSession([FakeResponse(body={"totalNoticeCount": 0, "notices": []})])
        rows, summary = collect_signals({}, session, TODAY)
        self.assertEqual(rows, [])
        self.assertEqual(summary["rows_returned"], 0)

    def test_api_error_is_sanitized(self):
        session = FakeSession([FakeResponse(400, {"message": "bad query", "token": "do-not-expose"})])
        with self.assertRaises(TedAPIError) as caught:
            search_page(validate_input({}, TODAY), 1, 10, session)
        self.assertEqual(caught.exception.status, 400)
        self.assertNotIn("do-not-expose", str(caught.exception))

    def test_rate_limit_retries_then_succeeds(self):
        session = FakeSession([
            FakeResponse(429, {"message": "slow"}, {"Retry-After": "1"}),
            FakeResponse(body={"totalNoticeCount": 0, "notices": []}),
        ])
        with patch("src.laufzeitrader.time.sleep") as sleep:
            body = search_page(validate_input({}, TODAY), 1, 10, session)
        self.assertEqual(body["totalNoticeCount"], 0)
        self.assertEqual(len(session.calls), 2)
        sleep.assert_called_once_with(1)

    def test_network_failure_does_not_return_fake_data(self):
        session = FakeSession([requests.ConnectionError("offline")] * 3)
        with patch("src.laufzeitrader.time.sleep"), self.assertRaises(TedAPIError):
            search_page(validate_input({}, TODAY), 1, 10, session)


class PackageTests(unittest.TestCase):
    def test_schemas_and_billing_configuration(self):
        actor = json.loads((ROOT / ".actor" / "actor.json").read_text())
        schema = json.loads((ROOT / ".actor" / "input_schema.json").read_text())
        dataset = json.loads((ROOT / ".actor" / "dataset_schema.json").read_text())
        output = json.loads((ROOT / ".actor" / "output_schema.json").read_text())
        main = (ROOT / "src" / "main.py").read_text()
        self.assertEqual(actor["name"], "laufzeitrader")
        self.assertEqual(schema["properties"]["cpvCodes"]["default"], ["90910000"])
        self.assertIn("charged_event_name=EVENT_NAME", main)
        self.assertNotIn("await Actor.charge", main)
        self.assertNotIn("apify-default-dataset-item", main.replace("apify-default-dataset-item, preventing", "disabled-synthetic-event"))
        self.assertEqual(EVENT_NAME, "contract-expiry-signal")
        self.assertIn("re_tender_status", dataset["fields"]["properties"])
        self.assertEqual(output["properties"]["results"]["template"], "{{links.apiDefaultDatasetUrl}}/items")


if __name__ == "__main__":
    unittest.main()
