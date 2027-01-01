"""Build, smoke-test, monetize, and verify LaufzeitRadar through official APIs.

Requires APIFY_TOKEN in the GitHub Actions environment. No credential values or
raw upstream response bodies are written to release artifacts.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from apify_client import API, ApifyAPIError, ApifyClient

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = ROOT / "products" / "LaufzeitRadar_Actor"
STATE_PATH = ROOT / "evolution" / "state.json"
RELEASE_PATH = ROOT / "public" / "laufzeitrader-release.json"
ERROR_PATH = ROOT / "public" / "laufzeitrader-release-error.json"
ACTOR_NAME = "laufzeitrader"
ACTOR_TITLE = "LaufzeitRadar — EU Contract Expiry & Renewal Signals"
EVENT_NAME = "contract-expiry-signal"
EVENT_PRICE_USD = 0.02
SPONSORSCAN_ID = "r2NGOl6pdu3wEoDRf"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def source_files() -> dict[str, str]:
    paths = [PRODUCT / "Dockerfile", PRODUCT / "requirements.txt", PRODUCT / "README.md"]
    paths += sorted((PRODUCT / ".actor").glob("*.json"))
    paths += sorted((PRODUCT / "src").glob("*.py"))
    return {str(path.relative_to(PRODUCT)): path.read_text(encoding="utf-8") for path in paths}


def active_pricing(actor: dict[str, Any]) -> dict[str, Any] | None:
    now = datetime.now(timezone.utc)
    active = []
    for info in actor.get("pricingInfos") or []:
        try:
            started = datetime.fromisoformat(str(info.get("startedAt")).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if started <= now:
            active.append((started, info))
    return max(active, key=lambda pair: pair[0])[1] if active else None


class ReleaseClient:
    def __init__(self, token: str):
        self.api = ApifyClient(token)

    def data(self, response: Any) -> Any:
        return self.api._data(response)

    def get_actor(self, actor_id: str) -> dict[str, Any]:
        return self.api.get_actor(actor_id)

    def get_named_actor(self) -> dict[str, Any] | None:
        try:
            response = self.api._request("GET", f"{API}/acts/silent-apex-data~{ACTOR_NAME}", "get_named_actor")
            return self.data(response)
        except ApifyAPIError as exc:
            if exc.status == 404:
                return None
            raise

    def actor_payload(self, is_public: bool = False) -> dict[str, Any]:
        files = [{"name": name, "format": "TEXT", "content": content} for name, content in sorted(source_files().items())]
        return {
            "title": ACTOR_TITLE,
            "description": "Evidence-linked EU TED contract-expiry watch periods with buyer, notice-level winners, values, and official source URLs. Not confirmed re-tenders.",
            "isPublic": is_public,
            "actorPermissionLevel": "LIMITED_PERMISSIONS",
            "defaultRunOptions": {"build": "latest", "timeoutSecs": 180, "memoryMbytes": 512},
            "versions": [{"versionNumber": "0.1", "sourceType": "SOURCE_FILES", "sourceFiles": files, "buildTag": "latest"}],
        }

    def create_or_update_private(self) -> dict[str, Any]:
        existing = self.get_named_actor()
        payload = self.actor_payload(False)
        if existing:
            if existing.get("isPublic"):
                raise RuntimeError("Named Actor is already public but has no verified release state; refusing blind overwrite")
            response = self.api._request("PUT", f"{API}/actors/{existing['id']}", "update_private_actor", json=payload)
        else:
            payload["name"] = ACTOR_NAME
            response = self.api._request("POST", f"{API}/actors", "create_actor", json=payload)
        return self.data(response)

    def build(self, actor_id: str) -> dict[str, Any]:
        return self.api.build_actor(actor_id, timeout_seconds=420)

    def run(self, actor_id: str, input_data: dict[str, Any], max_charge: float | None) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        params = {"build": "latest", "timeout": 150, "memory": 512}
        if max_charge is not None:
            params["maxTotalChargeUsd"] = max_charge
        response = self.api._request(
            "POST",
            f"{API}/actors/{actor_id}/runs",
            "run_start",
            params=params,
            json=input_data,
        )
        run = self.data(response)
        run_id = run["id"]
        deadline = time.time() + 240
        while time.time() < deadline:
            if run.get("status") in {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}:
                break
            time.sleep(4)
            run = self.data(self.api._request("GET", f"{API}/actor-runs/{run_id}", "run_status"))
        if run.get("status") != "SUCCEEDED":
            raise RuntimeError(f"Cloud run did not succeed: {run.get('status')}")
        dataset_id = run.get("defaultDatasetId")
        store_id = run.get("defaultKeyValueStoreId")
        if not dataset_id or not store_id:
            raise RuntimeError("Cloud run did not expose required storage IDs")
        rows = self.data(self.api._request("GET", f"{API}/datasets/{dataset_id}/items", "dataset_items", params={"clean": "true"}))
        summary = self.data(self.api._request("GET", f"{API}/key-value-stores/{store_id}/records/SUMMARY", "run_summary"))
        if not isinstance(rows, list) or not isinstance(summary, dict):
            raise RuntimeError("Cloud output has an invalid shape")
        return run, rows, summary

    def promote(self, actor_id: str) -> dict[str, Any]:
        timestamp = now_iso()
        payload = {
            "title": ACTOR_TITLE,
            "description": "Evidence-linked EU contract-expiry watch periods. Published end dates are not confirmed renewals or re-tenders.",
            "isPublic": True,
            "pricingInfos": [{
                "pricingModel": "PAY_PER_EVENT",
                "apifyMarginPercentage": 0.2,
                "createdAt": timestamp,
                "startedAt": timestamp,
                "pricingPerEvent": {"actorChargeEvents": {
                    EVENT_NAME: {
                        "eventTitle": "Contract-expiry signal",
                        "eventDescription": "One unique TED notice and explicit contract-period row with official evidence and explicit limitations.",
                        "eventPriceUsd": EVENT_PRICE_USD,
                        "isPrimaryEvent": True,
                        "isOneTimeEvent": False,
                    }
                }},
                "minimalMaxTotalChargeUsd": EVENT_PRICE_USD,
                "isPPEPlatformUsagePaidByUser": False,
            }],
        }
        return self.data(self.api._request("PUT", f"{API}/actors/{actor_id}", "promote_ppe", json=payload))

    def unpublish(self, actor_id: str) -> None:
        self.api._request("PUT", f"{API}/actors/{actor_id}", "rollback_public_release", json={"isPublic": False})


def validate_rows(rows: list[dict[str, Any]], expected: int) -> None:
    if len(rows) != expected:
        raise RuntimeError(f"Expected {expected} cloud rows, received {len(rows)}")
    ids = [row.get("signal_id") for row in rows]
    if len(set(ids)) != expected or not all(ids):
        raise RuntimeError("Cloud rows are missing unique signal IDs")
    for row in rows:
        if not str(row.get("evidence_url", "")).startswith("https://ted.europa.eu/"):
            raise RuntimeError("Cloud row lacks official TED evidence")
        if row.get("re_tender_status") != "not_confirmed":
            raise RuntimeError("Cloud row overstates re-tender certainty")
        if not row.get("contract_end_date"):
            raise RuntimeError("Cloud row lacks an explicit contract end date")


def verify_public_configuration(actor: dict[str, Any]) -> None:
    pricing = active_pricing(actor)
    if not actor.get("isPublic") or not pricing or pricing.get("pricingModel") != "PAY_PER_EVENT":
        raise RuntimeError("Public PPE pricing was not activated")
    events = (pricing.get("pricingPerEvent") or {}).get("actorChargeEvents") or {}
    if set(events) != {EVENT_NAME} or float(events[EVENT_NAME].get("eventPriceUsd")) != EVENT_PRICE_USD:
        raise RuntimeError(f"Unexpected public event configuration: {sorted(events)}")


def observed_charges(run: dict[str, Any]) -> dict[str, Any]:
    """Owner-run charge observations only; never external-customer revenue."""
    return {key: value for key, value in (run.get("chargedEventCounts") or {}).items() if value}


def error_record(exc: Exception, token: str = "") -> dict[str, Any]:
    message = str(exc)
    if token:
        message = message.replace(token, "[redacted]")
    return {
        "schema_version": 1,
        "public_release_verified": False,
        "failed_at": now_iso(),
        "error_type": type(exc).__name__,
        "message": message[:500],
    }


def update_state(release: dict[str, Any], client: ReleaseClient) -> None:
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    portfolio = state.setdefault("portfolio", [])

    # SponsorScan was manually released and cloud-tested on 2026-12-31. Read its
    # actual public PPE timestamp rather than inventing a publication date.
    sponsor = client.get_actor(SPONSORSCAN_ID)
    sponsor_pricing = active_pricing(sponsor)
    if sponsor.get("isPublic") and sponsor_pricing and sponsor_pricing.get("pricingModel") == "PAY_PER_EVENT" and (sponsor.get("stats") or {}).get("totalRuns", 0) >= 1:
        sponsor_item = next((item for item in portfolio if item.get("actor_id") == SPONSORSCAN_ID), None)
        if sponsor_item is None:
            sponsor_item = {"actor_id": SPONSORSCAN_ID, "title": sponsor.get("title"), "spec_name": "sponsorscan", "status": "tracked"}
            portfolio.append(sponsor_item)
        sponsor_item.update({
            "status": "tracked",
            "url": "https://apify.com/silent-apex-data/sponsorscan",
            "published_at": sponsor_pricing.get("startedAt"),
            "pricing_model": "PAY_PER_EVENT",
            "public_release_verified": True,
        })

    item = next((entry for entry in portfolio if entry.get("actor_id") == release["actor_id"]), None)
    if item is None:
        item = {"actor_id": release["actor_id"]}
        portfolio.append(item)
    item.update({
        "title": ACTOR_TITLE,
        "spec_name": ACTOR_NAME,
        "status": "tracked",
        "url": release["actor_url"],
        "published_at": release["published_at"],
        "pricing_model": "PAY_PER_EVENT",
        "public_release_verified": True,
        "release_verification": {
            "private_smoke_rows": release["private_smoke_rows"],
            "public_smoke_rows": release["public_smoke_rows"],
            "platform_charged_event_counts": release["platform_charged_event_counts"],
        },
    })
    state.setdefault("history", []).append({
        "cycle": state.get("cycle"),
        "kind": "manual_product_public_ppe_verified",
        "title": ACTOR_TITLE,
        "actor_id": release["actor_id"],
        "verified_at": release["verified_at"],
    })
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def complete_public(client: ReleaseClient, actor_id: str, public_run: dict[str, Any], public_rows: list[dict[str, Any]], build_id: str | None = None, private_run_id: str | None = None, private_rows_count: int | None = 3) -> dict[str, Any]:
    actor = client.get_actor(actor_id)
    verify_public_configuration(actor)
    pricing = active_pricing(actor)
    release_data = {
        "schema_version": 1,
        "product": ACTOR_TITLE,
        "actor_id": actor_id,
        "actor_url": f"https://apify.com/silent-apex-data/{ACTOR_NAME}",
        "is_public": bool(actor.get("isPublic")),
        "is_listed": actor.get("isListed"),
        "pricing_model": "PAY_PER_EVENT",
        "event_name": EVENT_NAME,
        "event_price_usd": EVENT_PRICE_USD,
        "published_at": pricing.get("startedAt") if pricing else None,
        "build_id": build_id or (actor.get("taggedBuilds", {}).get("latest", {}) or {}).get("buildId"),
        "private_run_id": private_run_id,
        "public_run_id": public_run.get("id"),
        "private_smoke_rows": private_rows_count,
        "public_smoke_rows": len(public_rows),
        "platform_charged_event_counts": observed_charges(public_run),
        "public_ppe_and_smoke_verified": True,
        "external_customer_billing_verified": False,
        "public_release_verified": True,
        "verification_scope": "Public PPE configuration plus live output; not external customer payment proof.",
        "verified_at": now_iso(),
        "paying_customers": None,
        "net_profit_usd": None,
    }
    ERROR_PATH.unlink(missing_ok=True)
    RELEASE_PATH.write_text(json.dumps(release_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    update_state(release_data, client)
    return release_data


def smoke_public(client: ReleaseClient, actor_id: str, base_input: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    public_input = dict(base_input, maxResults=2)
    public_run, public_rows, public_summary = client.run(actor_id, public_input, 0.04)
    validate_rows(public_rows, 2)
    if int(public_summary.get("rows_written") or 0) != 2:
        raise RuntimeError("Public cloud summary does not match delivered rows")
    return public_run, public_rows, public_summary


def release() -> dict[str, Any]:
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if not token:
        raise RuntimeError("APIFY_TOKEN is not configured")
    client = ReleaseClient(token)
    smoke_input = {
        "buyerCountry": "DEU",
        "cpvCodes": ["90910000"],
        "expiresWithinDays": 730,
        "maxResults": 3,
        "maxNoticesToScan": 5,
        "preferredLanguage": "deu",
    }
    existing = client.get_named_actor()
    if existing and existing.get("isPublic"):
        # Idempotent recovery from a public rollout whose post-release gate failed.
        verify_public_configuration(existing)
        public_run, public_rows, _ = smoke_public(client, existing["id"], smoke_input)
        return complete_public(client, existing["id"], public_run, public_rows, private_rows_count=None)

    actor = client.create_or_update_private()
    actor_id = actor["id"]
    promoted = False
    try:
        build = client.build(actor_id)
        private_run, private_rows, private_summary = client.run(actor_id, smoke_input, None)
        validate_rows(private_rows, 3)
        if int(private_summary.get("rows_written") or 0) != 3:
            raise RuntimeError("Private cloud summary does not match delivered rows")
        if (private_run.get("chargedEventCounts") or {}).get(EVENT_NAME):
            raise RuntimeError("Private non-PPE canary unexpectedly recorded custom charges")

        actor = client.promote(actor_id)
        promoted = True
        public_run, public_rows, _ = smoke_public(client, actor_id, smoke_input)
        return complete_public(client, actor_id, public_run, public_rows, build.get("id"), private_run.get("id"), len(private_rows))
    except Exception:
        if promoted:
            client.unpublish(actor_id)
        raise


if __name__ == "__main__":
    try:
        result = release()
    except Exception as exc:
        token = os.environ.get("APIFY_TOKEN", "").strip()
        ERROR_PATH.write_text(json.dumps(error_record(exc, token), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        raise
    print(json.dumps(result, ensure_ascii=False, indent=2))
