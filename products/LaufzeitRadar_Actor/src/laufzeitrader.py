"""LaufzeitRadar: evidence-linked TED contract-expiry watch signals.

The Actor reports published contract end dates. It never claims that a renewal,
re-tender, budget, or incumbent-to-lot mapping is confirmed.
"""
from __future__ import annotations

import hashlib
import math
import re
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterable

import requests

TED_SEARCH_URL = "https://api.ted.europa.eu/v3/notices/search"
EVENT_NAME = "contract-expiry-signal"
EVENT_PRICE_USD = 0.02
FIELDS = [
    "publication-number",
    "procedure-identifier",
    "title-proc",
    "description-proc",
    "publication-date",
    "buyer-name",
    "buyer-country",
    "buyer-city",
    "classification-cpv",
    "contract-conclusion-date",
    "contract-identifier",
    "contract-title",
    "winner-name",
    "winner-country",
    "tender-value",
    "tender-value-cur",
    "result-value-notice",
    "result-value-cur-notice",
    "contract-duration-start-date-lot",
    "contract-duration-end-date-lot",
    "renewal-maximum-lot",
    "renewal-description-lot",
    "previous-notice-id-proc",
]
LIMITATIONS = [
    "A published contract end date is a watch signal, not confirmation of a renewal or future tender.",
    "Winner names are notice-level evidence and are not assigned to individual lots or periods unless the source structure is unambiguous.",
    "Award values are notice totals when present, not lot allocations.",
    "TED coverage excludes some lower-value and national-only procurement; dates and notices can be corrected by the publisher.",
    "Verify every opportunity against the official TED notice and buyer documentation before commercial action.",
]


class InputError(ValueError):
    """Invalid buyer input; no billable rows should be produced."""


class TedAPIError(RuntimeError):
    """Sanitized upstream API failure."""

    def __init__(self, status: int | None, detail: str = ""):
        self.status = status
        self.detail = detail[:300]
        suffix = f": {self.detail}" if self.detail else ""
        super().__init__(f"TED Search API failed with HTTP {status or 'unknown'}{suffix}")


def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise InputError(f"{name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise InputError(f"{name} must be an integer") from exc
    if parsed != value and not (isinstance(value, str) and str(parsed) == value.strip()):
        raise InputError(f"{name} must be an integer")
    if not minimum <= parsed <= maximum:
        raise InputError(f"{name} must be between {minimum} and {maximum}")
    return parsed


def _date(value: Any, name: str) -> date:
    if not isinstance(value, str):
        raise InputError(f"{name} must use YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise InputError(f"{name} must use YYYY-MM-DD") from exc


def validate_input(actor_input: dict[str, Any] | None, today: date | None = None) -> dict[str, Any]:
    data = actor_input or {}
    country = str(data.get("buyerCountry") or "DEU").upper()
    if not re.fullmatch(r"[A-Z]{3}", country):
        raise InputError("buyerCountry must be an ISO 3166-1 alpha-3 code such as DEU")

    raw_cpv = data.get("cpvCodes") if "cpvCodes" in data else ["90910000"]
    if raw_cpv is None:
        raw_cpv = ["90910000"]
    if not isinstance(raw_cpv, list) or not 1 <= len(raw_cpv) <= 10:
        raise InputError("cpvCodes must contain 1 to 10 eight-digit CPV codes")
    cpv_codes = sorted(set(str(code).strip() for code in raw_cpv))
    if any(not re.fullmatch(r"\d{8}", code) for code in cpv_codes):
        raise InputError("Every CPV code must contain exactly eight digits")

    language = str(data.get("preferredLanguage") or "eng").lower()
    if not re.fullmatch(r"[a-z]{3}", language):
        raise InputError("preferredLanguage must be a three-letter language code such as eng or deu")

    as_of = _date(data["asOfDate"], "asOfDate") if data.get("asOfDate") else (today or datetime.now(timezone.utc).date())
    days = _integer(data.get("expiresWithinDays", 730), "expiresWithinDays", 1, 3650)
    return {
        "buyer_country": country,
        "cpv_codes": cpv_codes,
        "preferred_language": language,
        "as_of_date": as_of,
        "expiry_to": as_of + timedelta(days=days),
        "expires_within_days": days,
        "max_results": _integer(data.get("maxResults", 100), "maxResults", 1, 1000),
        "max_notices": _integer(data.get("maxNoticesToScan", 1000), "maxNoticesToScan", 1, 15000),
    }


def build_query(config: dict[str, Any]) -> str:
    codes = config["cpv_codes"]
    cpv = f"classification-cpv={codes[0]}" if len(codes) == 1 else f"classification-cpv IN ({' '.join(codes)})"
    return (
        f"{cpv} AND buyer-country={config['buyer_country']} "
        f"AND form-type=result AND contract-duration-end-date-lot>={config['as_of_date']:%Y%m%d} "
        f"AND contract-duration-end-date-lot<={config['expiry_to']:%Y%m%d} "
        "SORT BY contract-duration-end-date-lot"
    )


def _retry_seconds(response: requests.Response, attempt: int) -> int:
    raw = response.headers.get("Retry-After", "")
    if raw.isdigit():
        return min(20, max(1, int(raw)))
    if raw:
        try:
            target = parsedate_to_datetime(raw)
            now = datetime.now(target.tzinfo or timezone.utc)
            return min(20, max(1, math.ceil((target - now).total_seconds())))
        except (TypeError, ValueError):
            pass
    return min(8, 2**attempt)


def search_page(config: dict[str, Any], page: int, limit: int, session: requests.Session) -> dict[str, Any]:
    payload = {"query": build_query(config), "fields": FIELDS, "page": page, "limit": limit, "scope": "ALL"}
    for attempt in range(3):
        try:
            response = session.post(TED_SEARCH_URL, json=payload, timeout=60)
        except requests.RequestException as exc:
            if attempt == 2:
                raise TedAPIError(None, type(exc).__name__) from exc
            time.sleep(2**attempt)
            continue
        if response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
            time.sleep(_retry_seconds(response, attempt))
            continue
        if response.status_code != 200:
            detail = ""
            try:
                body = response.json()
                detail = str(body.get("message") or body.get("error") or "")[:300]
            except (ValueError, AttributeError):
                detail = ""
            raise TedAPIError(response.status_code, detail)
        body = response.json()
        if body.get("timedOut"):
            raise TedAPIError(200, "upstream query timed out; narrow the expiry window or CPV scope")
        return body
    raise TedAPIError(None, "retry budget exhausted")


def fetch_notices(config: dict[str, Any], session: requests.Session) -> tuple[list[dict[str, Any]], int, int]:
    notices: list[dict[str, Any]] = []
    total = 0
    pages = 0
    while len(notices) < config["max_notices"]:
        page = pages + 1
        limit = min(250, config["max_notices"] - len(notices))
        body = search_page(config, page, limit, session)
        batch = body.get("notices") or []
        if page == 1:
            total = int(body.get("totalNoticeCount") or 0)
        pages += 1
        if not batch:
            break
        notices.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < limit:
            break
    return notices, total, pages


def _values(value: Any, language: str = "eng") -> list[str]:
    """Flatten TED multilingual values without inventing missing content."""
    if value is None:
        return []
    if isinstance(value, dict):
        keys = list(value)
        preferred = [language, "eng", "deu"]
        keys.sort(key=lambda key: (preferred.index(key.lower()) if key.lower() in preferred else len(preferred), key))
        result: list[str] = []
        for key in keys:
            result.extend(_values(value[key], language))
        return list(dict.fromkeys(result))
    if isinstance(value, (list, tuple)):
        result = []
        for item in value:
            result.extend(_values(item, language))
        return list(dict.fromkeys(result))
    text = " ".join(str(value).split()).strip()
    return [text] if text else []


def _first(value: Any, language: str) -> str:
    values = _values(value, language)
    return values[0] if values else ""


def _iso_date(value: Any) -> str | None:
    values = _values(value)
    if not values:
        return None
    try:
        return date.fromisoformat(values[0][:10]).isoformat()
    except ValueError:
        return None


def _date_list(value: Any) -> list[str]:
    result = []
    for text in _values(value):
        try:
            result.append(date.fromisoformat(text[:10]).isoformat())
        except ValueError:
            continue
    return list(dict.fromkeys(result))


def _number(value: Any) -> float | None:
    values = _values(value)
    if not values:
        return None
    try:
        parsed = float(values[0])
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _source_url(notice: dict[str, Any], publication_number: str, language: str) -> str:
    links = notice.get("links") or {}
    html = links.get("html") or {}
    if isinstance(html, dict):
        for key in (language.upper(), "ENG", "DEU"):
            if isinstance(html.get(key), str) and html[key].startswith("https://ted.europa.eu/"):
                return html[key]
    safe_id = re.sub(r"[^0-9-]", "", publication_number)
    return f"https://ted.europa.eu/en/notice/-/detail/{safe_id}"


def _periods(notice: dict[str, Any], config: dict[str, Any]) -> Iterable[tuple[str | None, str, str]]:
    starts = _date_list(notice.get("contract-duration-start-date-lot"))
    ends = _date_list(notice.get("contract-duration-end-date-lot"))
    for index, end in enumerate(ends):
        end_date = date.fromisoformat(end)
        if not config["as_of_date"] <= end_date <= config["expiry_to"]:
            continue
        mapping = "explicit_notice_period"
        start: str | None = None
        if len(starts) == len(ends):
            start = starts[index]
            mapping = "paired_source_date_arrays"
        elif len(starts) == 1:
            start = starts[0]
            mapping = "single_start_notice_period"
        elif starts:
            mapping = "notice_level_end_date_unpaired_start"
        yield start, end, mapping


def _expiry_bucket(days: int) -> str:
    if days <= 90:
        return "0-90_days"
    if days <= 180:
        return "91-180_days"
    if days <= 365:
        return "181-365_days"
    if days <= 730:
        return "366-730_days"
    return "731+_days"


def notice_rows(notice: dict[str, Any], config: dict[str, Any], retrieved_at: str) -> list[dict[str, Any]]:
    publication_number = str(notice.get("publication-number") or "").strip()
    if not re.fullmatch(r"\d+-\d{4}", publication_number):
        return []
    winners = _values(notice.get("winner-name"), config["preferred_language"])
    if not winners:
        winner_status = "not_published_in_notice"
    elif len(winners) == 1:
        winner_status = "single_notice_level_winner"
    else:
        winner_status = "multiple_notice_level_winners_not_assigned_to_period"
    buyers = _values(notice.get("buyer-name"), config["preferred_language"])
    rows = []
    for start, end, period_mapping in _periods(notice, config):
        identity = f"{publication_number}|{start or 'unknown'}|{end}"
        signal_id = hashlib.sha256(identity.encode()).hexdigest()[:20]
        days = (date.fromisoformat(end) - config["as_of_date"]).days
        rows.append({
            "signal_id": signal_id,
            "opportunity_type": "published_contract_expiry_watch",
            "publication_number": publication_number,
            "procedure_identifier": _first(notice.get("procedure-identifier"), "eng") or None,
            "title": _first(notice.get("title-proc"), config["preferred_language"]) or _first(notice.get("contract-title"), config["preferred_language"]) or "Untitled TED notice",
            "description": _first(notice.get("description-proc"), config["preferred_language"])[:2000] or None,
            "buyer_names": buyers,
            "buyer_country": config["buyer_country"],
            "buyer_cities": _values(notice.get("buyer-city"), config["preferred_language"]),
            "cpv_codes": sorted(set(_values(notice.get("classification-cpv")))),
            "publication_date": _iso_date(notice.get("publication-date")),
            "contract_conclusion_date": _iso_date(notice.get("contract-conclusion-date")),
            "contract_start_date": start,
            "contract_end_date": end,
            "end_date_basis": "explicit_TED_contract_duration_end_date_lot",
            "period_mapping": period_mapping,
            "days_to_expiry": days,
            "expiry_bucket": _expiry_bucket(days),
            "winner_names": winners,
            "winner_attribution": winner_status,
            "award_value_notice_total": _number(notice.get("result-value-notice")),
            "award_value_currency": _first(notice.get("result-value-cur-notice"), "eng") or None,
            "award_value_scope": "notice_total_not_lot_allocation",
            "renewal_maximum_source_values": _values(notice.get("renewal-maximum-lot")),
            "renewal_description_source_text": [text[:2000] for text in _values(notice.get("renewal-description-lot"), config["preferred_language"])[:20]],
            "evidence_url": _source_url(notice, publication_number, config["preferred_language"]),
            "evidence_source": "EU TED Search API v3",
            "evidence_fields": ["contract-duration-start-date-lot", "contract-duration-end-date-lot", "buyer-name", "winner-name"],
            "as_of_date": config["as_of_date"].isoformat(),
            "retrieved_at": retrieved_at,
            "re_tender_status": "not_confirmed",
            "limitations": LIMITATIONS,
        })
    return rows


def collect_signals(actor_input: dict[str, Any] | None, session: requests.Session | None = None, today: date | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    config = validate_input(actor_input, today)
    http = session or requests.Session()
    retrieved_at = datetime.now(timezone.utc).isoformat()
    notices, total, pages = fetch_notices(config, http)
    deduplicated: dict[str, dict[str, Any]] = {}
    for notice in notices:
        for row in notice_rows(notice, config, retrieved_at):
            deduplicated[row["signal_id"]] = row
    eligible = sorted(deduplicated.values(), key=lambda row: (row["contract_end_date"], row["publication_number"], row["signal_id"]))
    rows = eligible[: config["max_results"]]
    summary = {
        "product": "LaufzeitRadar",
        "event_name": EVENT_NAME,
        "event_price_usd": EVENT_PRICE_USD,
        "as_of_date": config["as_of_date"].isoformat(),
        "expiry_from": config["as_of_date"].isoformat(),
        "expiry_to": config["expiry_to"].isoformat(),
        "buyer_country": config["buyer_country"],
        "cpv_codes": config["cpv_codes"],
        "query": build_query(config),
        "ted_matching_notices": total,
        "notices_scanned": len(notices),
        "api_pages": pages,
        "eligible_unique_periods_scanned": len(eligible),
        "rows_returned": len(rows),
        "result_cap_applied": len(eligible) > len(rows),
        "scan_cap_applied": total > len(notices),
        "retrieved_at": retrieved_at,
        "re_tender_status": "not_confirmed",
        "limitations": LIMITATIONS,
    }
    return rows, summary
