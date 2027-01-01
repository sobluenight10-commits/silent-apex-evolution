"""Apify entry point; local unit tests exercise the core without the SDK."""
from __future__ import annotations

import asyncio

from apify import Actor

from .laufzeitrader import EVENT_NAME, EVENT_PRICE_USD, InputError, TedAPIError, collect_signals


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}
        try:
            rows, summary = await asyncio.to_thread(collect_signals, actor_input)
        except (InputError, TedAPIError):
            # Invalid input and upstream failures produce no billable result rows.
            raise

        written = 0
        charged = 0
        for row in rows:
            # Default dataset + explicit custom event; the release gate forbids
            # apify-default-dataset-item, preventing duplicate synthetic billing.
            result = await Actor.push_data(row, charged_event_name=EVENT_NAME)
            written += 1
            charged += int(getattr(result, "charged_count", 0) or 0)
            if getattr(result, "event_charge_limit_reached", False):
                Actor.log.info("Buyer charge limit reached; stopping after the last permitted row.")
                break

        summary.update({
            "rows_written": written,
            "custom_event_charges_recorded_by_sdk": charged,
            "unwritten_rows": max(0, len(rows) - written),
            "billing_note": "Only written expiry-signal rows use the custom event; run summary records are not separately charged.",
        })
        await Actor.set_value("SUMMARY", summary)
        Actor.log.info(f"LaufzeitRadar completed: {written} unique expiry signals written; {charged} custom charges recorded by SDK.")


if __name__ == "__main__":
    asyncio.run(main())
