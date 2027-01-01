"""Apify API client for canary deployment, PPE promotion, and metrics.

Uses documented public endpoints. Token values are never included in exceptions.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

import requests

API = "https://api.apify.com/v2"
BACKEND = "https://console-backend.apify.com"


class ApifyAPIError(RuntimeError):
    def __init__(self, status: int, operation: str, detail: str = ""):
        self.status = status
        self.operation = operation
        self.detail = detail[:240]
        suffix = f": {self.detail}" if self.detail else ""
        super().__init__(f"Apify API {operation} failed with HTTP {status}{suffix}")


class ApifyClient:
    def __init__(self, token: str, session: requests.Session | None = None):
        self.token = token
        self.session = session or requests.Session()

    def _request(self, method: str, url: str, operation: str, **kwargs: Any) -> requests.Response:
        headers = dict(kwargs.pop("headers", {}))
        headers["Authorization"] = f"Bearer {self.token}"
        response = self.session.request(method, url, headers=headers, timeout=kwargs.pop("timeout", 60), **kwargs)
        if response.status_code >= 400:
            detail = ""
            try:
                payload = response.json()
                error = payload.get("error", {}) if isinstance(payload, dict) else {}
                detail = str(error.get("message") or payload.get("message") or "")[:240]
            except (ValueError, AttributeError):
                pass
            raise ApifyAPIError(response.status_code, operation, detail.replace(self.token, "[redacted]"))
        return response

    @staticmethod
    def _data(response: requests.Response) -> Any:
        payload = response.json()
        return payload.get("data", payload) if isinstance(payload, dict) else payload

    def create_canary_actor(self, spec: dict[str, Any], files: dict[str, str]) -> dict[str, Any]:
        source_files = [{"name": name, "format": "TEXT", "content": content} for name, content in sorted(files.items())]
        payload = {
            "name": spec["actor_name"],
            "title": spec["title"],
            "description": spec["description"],
            "isPublic": False,
            "actorPermissionLevel": "LIMITED_PERMISSIONS",
            "defaultRunOptions": {"build": "latest", "timeoutSecs": 180, "memoryMbytes": 512},
            "versions": [{
                "versionNumber": "0.1",
                "sourceType": "SOURCE_FILES",
                "sourceFiles": source_files,
                "buildTag": "latest",
            }],
        }
        response = self._request("POST", f"{API}/actors", "create_actor", json=payload)
        return self._data(response)

    def build_actor(self, actor_id: str, timeout_seconds: int = 300) -> dict[str, Any]:
        response = self._request("POST", f"{API}/actors/{actor_id}/builds", "build_start", params={"version": "0.1", "tag": "latest"})
        build = self._data(response)
        build_id = build.get("id")
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            status = build.get("status")
            if status in {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}:
                if status != "SUCCEEDED":
                    raise ApifyAPIError(500, f"build_{status.lower()}")
                return build
            time.sleep(5)
            build = self._data(self._request("GET", f"{API}/actors/{actor_id}/builds/{build_id}", "build_status"))
        raise ApifyAPIError(408, "build_timeout")

    def run_smoke(self, actor_id: str, input_data: dict[str, Any], max_charge_usd: float) -> list[dict[str, Any]]:
        response = self._request(
            "POST",
            f"{API}/actors/{actor_id}/run-sync-get-dataset-items",
            "smoke_run",
            # Private canaries are not PPE yet; a PPE charge limit is invalid at this stage.
            params={"build": "latest", "timeout": 150, "memory": 512},
            json=input_data,
            timeout=180,
        )
        data = response.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            return data["data"]
        return []

    def get_actor(self, actor_id: str) -> dict[str, Any]:
        return self._data(self._request("GET", f"{API}/actors/{actor_id}", "get_actor"))

    def promote_ppe(self, actor_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        event_key = spec["event_key"]
        payload = {
            "title": spec["title"],
            "description": spec["description"],
            "isPublic": True,
            "pricingInfos": [{
                "pricingModel": "PAY_PER_EVENT",
                "apifyMarginPercentage": 0.2,
                "createdAt": now,
                "startedAt": now,
                "pricingPerEvent": {
                    "actorChargeEvents": {
                        event_key: {
                            "eventTitle": "Analyzed item",
                            "eventDescription": "One unique evidence-linked research row returned by the tool.",
                            "eventPriceUsd": float(spec["event_price_usd"]),
                            "isPrimaryEvent": True,
                            "isOneTimeEvent": False,
                        }
                    }
                },
                "minimalMaxTotalChargeUsd": float(spec["event_price_usd"]),
                "isPPEPlatformUsagePaidByUser": False,
            }],
        }
        return self._data(self._request("PUT", f"{API}/actors/{actor_id}", "promote_ppe", json=payload))

    def mark_deprecated(self, actor_id: str) -> dict[str, Any]:
        return self._data(self._request("PUT", f"{API}/actors/{actor_id}", "deprecate", json={"isDeprecated": True}))

    def analytics_breakdown(self, month: str, actor_ids: list[str]) -> dict[str, Any]:
        if not actor_ids:
            return {}
        response = self._request(
            "GET",
            f"{BACKEND}/actor-analytics/actor-breakdown",
            "analytics_breakdown",
            params={"month": month, "actorIds": ",".join(actor_ids)},
        )
        payload = response.json()
        rows = payload if isinstance(payload, list) else payload.get("data", [])
        result: dict[str, Any] = {}
        for row in rows or []:
            actor = row.get("actor") or {}
            aid = actor.get("_id") or row.get("actorId") or row.get("_id")
            if not aid:
                continue
            users = row.get("usersStats") or {}
            earnings = row.get("earningsStats") or {}
            result[aid] = {
                "paying_users": users.get("payingUsers", 0),
                "free_users": users.get("freeUsers", 0),
                "profit_usd": earnings.get("totalProfitUsd", 0.0),
                "cost_usd": earnings.get("totalCostUsd", 0.0),
            }
        return result
