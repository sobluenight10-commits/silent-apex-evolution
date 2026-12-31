"""Deterministic fallback archetype when no LLM call is available.

The archetype still goes through the same static, fixture, canary, and promotion
gates as an LLM-generated candidate.
"""
from __future__ import annotations

WORKER_CODE = '''
import re

PAY_WORDS = ("paid", "paying", "pay for", "subscription", "expensive", "pricing", "budget", "worth it")
PAIN_WORDS = ("problem", "broken", "slow", "hard to", "hate", "issue", "frustrat", "complaint", "manual", "annoying")

def run_job(query, max_items, http_get):
    url = "https://hn.algolia.com/api/v1/search?query=" + str(query).replace(" ", "%20") + "&tags=story&hitsPerPage=30"
    payload = http_get(url, timeout=20)
    hits = payload.get("hits", []) if isinstance(payload, dict) else []
    rows = []
    seen = set()
    for hit in hits:
        object_id = str(hit.get("objectID", ""))
        if not object_id or object_id in seen:
            continue
        title = str(hit.get("title") or "Untitled")
        text = str(hit.get("story_text") or title)
        low = text.lower()
        pain = sum(1 for word in PAIN_WORDS if word in low)
        payment = sum(1 for word in PAY_WORDS if word in low)
        relevance = pain * 2 + payment * 3
        if pain == 0:
            continue
        seen.add(object_id)
        rows.append({
            "title": title[:240],
            "text": text[:800],
            "evidence_url": "https://news.ycombinator.com/item?id=" + object_id,
            "external_url": hit.get("url"),
            "pain_signals": pain,
            "payment_signals": payment,
            "score": relevance,
            "points": hit.get("points", 0),
            "comments": hit.get("num_comments", 0),
            "published_at": hit.get("created_at"),
            "source_query": str(query),
            "limitation": "Public Hacker News keyword sample; score is heuristic, not market-size proof."
        })
    rows.sort(key=lambda r: (r["score"], r["points"] or 0), reverse=True)
    return rows[:max(0, min(int(max_items), 50))]
'''


def fallback_candidate() -> dict:
    return {
        "name": "hn-buyer-pain-signals",
        "title": "HN Buyer Pain & Payment Signals",
        "description": "Finds Hacker News posts with problem and payment language and returns deduplicated evidence URLs and heuristic scores for market research.",
        "event_key": "pain-signal-row",
        "event_price_usd": 0.03,
        "allowed_domains": ["hn.algolia.com", "news.ycombinator.com"],
        "worker_code": WORKER_CODE,
        "test_cases": [
            {
                "input": {"query": "invoice software", "max_items": 2},
                "fixtures": {
                    "https://hn.algolia.com/api/v1/search?query=invoice%20software&tags=story&hitsPerPage=30": {
                        "hits": [
                            {"objectID": "1", "title": "Manual invoice tool is slow and expensive", "story_text": "problem with manual billing", "url": "https://example.com/1", "points": 40, "num_comments": 12, "created_at": "2026-12-01"},
                            {"objectID": "2", "title": "Release notes", "story_text": "new logo", "points": 5, "num_comments": 1},
                            {"objectID": "3", "title": "Subscription invoice problem", "story_text": "paying subscription but broken export", "points": 20, "num_comments": 4}
                        ]
                    }
                },
                "min_rows": 1,
                "required_fields": ["title", "evidence_url", "score"]
            },
            {
                "input": {"query": "zero", "max_items": 2},
                "fixtures": {"https://hn.algolia.com/api/v1/search?query=zero&tags=story&hitsPerPage=30": {"hits": []}},
                "min_rows": 0,
                "required_fields": ["title", "evidence_url"]
            }
        ],
        "smoke_input": {"query": "software problem", "max_items": 2}
    }
