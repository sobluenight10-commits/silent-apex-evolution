# LaufzeitRadar — EU Contract Expiry & Renewal Signals

LaufzeitRadar finds **published contract end dates** in EU TED award notices and turns them into an evidence-linked watch list for suppliers, bid teams, procurement analysts, and market researchers.

It is not another raw tender scraper. A normal tender search shows opportunities already open for bids. LaufzeitRadar looks upstream: which public contracts are approaching their stated end, who the buyer is, which winner names appear on the award notice, what notice-total value was published, and where to verify the original evidence.

## Use cases

- Build a contract-expiry watch list before possible re-procurement.
- Prioritize public-sector accounts by contract end window and CPV sector.
- Research incumbent suppliers without assigning them to lots by guesswork.
- Prepare procurement market maps with official source links.
- Schedule repeatable CSV/JSON exports through Apify.

## What each paid row contains

One row represents one unique **TED publication number × explicit contract period**. It includes:

- Contract title, buyer names, buyer country and cities.
- CPV codes and official TED publication number.
- Explicit contract start/end dates where published.
- Days to expiry and a 0–90 / 91–180 / 181–365 / 366–730 / 731+ day review bucket.
- Winner names exactly as notice-level evidence, with an attribution-status field.
- Notice-total award value and currency where published; never presented as a lot allocation.
- Official TED evidence URL, source fields, retrieval timestamp, and limitations.

The `SUMMARY` record reports the query, upstream match count, notices scanned, unique periods found, result caps, and output count.

## Pricing

- **$0.02 per unique contract-expiry signal** ($20 per 1,000 rows).
- No custom event charge for duplicate rows, empty results, summary records, invalid input, or failed upstream requests.
- Use `maxResults` and Apify's run spending limit to control cost.
- The release configuration does not enable the synthetic default-dataset-item event, avoiding a second per-row charge.

## Quick start

The prefilled input scans German cleaning-services awards (CPV `90910000`) with explicit contract ends in the next 730 days and returns at most 100 rows.

For another market:

1. Enter an ISO alpha-3 buyer country such as `DEU`, `FRA`, `AUT`, or `NLD`.
2. Enter one to ten eight-digit CPV codes.
3. Set the expiry horizon and maximum results.
4. Start with a small `maxResults`; inspect the evidence URLs before a larger export.

`maxNoticesToScan` defaults to the earliest 1,000 matching expiry notices. Increase it only when the summary says the scan cap was applied. `asOfDate` is optional and intended for reproducible research.

## Evidence limits — important

- A contract end date is **not confirmation** of renewal, re-tendering, future budget, or a sales opportunity. `re_tender_status` is always `not_confirmed`.
- Winner names are notice-level evidence. They are not silently mapped to individual periods or lots. Multi-winner notices are explicitly marked.
- Award values are notice totals when present, not per-lot values.
- TED does not cover every lower-value or national-only procurement. Notices and dates may be corrected.
- Always verify the official notice and buyer documentation before making commercial decisions.

## Data source and access

Source: **Tenders Electronic Daily (TED), official EU public procurement data**, through the public Search API v3 at `https://api.ted.europa.eu/v3/notices/search`.

No login, proxy, API key, CAPTCHA bypass, personal outreach, or browser scraping is required. LaufzeitRadar is independent and is not affiliated with or endorsed by TED or the European Union.

## Local verification

```bash
python -m unittest discover -s tests -v
python run_live.py
```

The unit suite uses deterministic fixtures. `run_live.py` performs a bounded real TED request and writes a sample JSON file locally; it does not require an Apify token and does not charge anyone.
