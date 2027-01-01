"""Bounded live TED smoke test; no Apify SDK or credentials required."""
from __future__ import annotations

import json
from pathlib import Path

from src.laufzeitrader import collect_signals


if __name__ == "__main__":
    rows, summary = collect_signals({
        "buyerCountry": "DEU",
        "cpvCodes": ["90910000"],
        "expiresWithinDays": 730,
        "maxResults": 3,
        "maxNoticesToScan": 5,
        "preferredLanguage": "deu",
    })
    assert rows, "Live TED smoke returned no rows"
    assert all(row["evidence_url"].startswith("https://ted.europa.eu/") for row in rows)
    assert all(row["re_tender_status"] == "not_confirmed" for row in rows)
    assert len({row["signal_id"] for row in rows}) == len(rows)
    output = Path(__file__).parent / "samples" / "live_smoke.json"
    output.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": "passed", "rows": len(rows), "notices_scanned": summary["notices_scanned"], "output": str(output)}, ensure_ascii=False))
