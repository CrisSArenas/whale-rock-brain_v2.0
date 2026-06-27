"""Scheduled refresh of every ticker.

Run as a daily Azure Container Apps Job (cron), after the US market close. This
is the multi-user freshness mechanism: it rebuilds all snapshots so every user
opens fresh data each day without anyone triggering ingestion on page load. The
web app stays read-only and fast.

    python -m whale_rock_brain.refresh_all

Env:
    REFRESH_WINDOW   ingestion window for the alt-data sources (default "1month")
    REFRESH_PAUSE_S  seconds to pause between tickers (default 2.0; be polite)
"""
from __future__ import annotations

import asyncio
import os

from .config import load_tickers, settings
from .observability import log
from .orchestrator import refresh_ticker
from .schemas import TimeWindow


async def refresh_all(window: TimeWindow = "1month", pause: float = 2.0) -> dict[str, str]:
    tickers = list(load_tickers())
    if not settings.anthropic_api_key.get_secret_value():
        log.warning("refresh_all.no_anthropic_key")
        return {tk: "skipped: ANTHROPIC_API_KEY not set" for tk in tickers}

    results: dict[str, str] = {}
    total_cost = 0.0
    for i, tk in enumerate(tickers):
        try:
            snap = await refresh_ticker(tk, time_window=window)
            cost = snap.last_run_metrics.total_cost_usd if snap.last_run_metrics else 0.0
            total_cost += cost
            results[tk] = (f"ok: {len(snap.items)} items, fundamentals="
                          f"{snap.source_status.get('fundamentals', '?')[:12]}, "
                          f"quant={snap.source_status.get('quant', '?')[:12]}, ${cost}")
            log.info("refresh_all.ticker_ok", ticker=tk, cost_usd=cost)
        except Exception as exc:  # one bad ticker must not abort the batch
            results[tk] = f"failed: {exc}"
            log.warning("refresh_all.ticker_failed", ticker=tk, error=str(exc))
        if i < len(tickers) - 1:
            await asyncio.sleep(pause)
    log.info("refresh_all.done", tickers=len(tickers), total_cost_usd=round(total_cost, 4))
    return results


def main() -> None:
    window = os.getenv("REFRESH_WINDOW", "1month")
    pause = float(os.getenv("REFRESH_PAUSE_S", "2.0"))
    print(f"Refreshing all tickers (window={window})...")
    results = asyncio.run(refresh_all(window=window, pause=pause))
    print("\n=== Refresh summary ===")
    for tk, status in results.items():
        print(f"  {tk:6s} {status}")
    failures = [tk for tk, s in results.items() if s.startswith("failed")]
    if failures:
        print(f"\n{len(failures)} ticker(s) failed: {', '.join(failures)}")


if __name__ == "__main__":
    main()
