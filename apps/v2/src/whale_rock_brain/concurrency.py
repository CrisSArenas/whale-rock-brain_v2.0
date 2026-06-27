"""Per-ticker refresh coalescing for multi-user safety.

Several analysts may hit *Refresh* on the same ticker at the same time. Launching
a duplicate pipeline for each would double-spend Anthropic tokens and SEC/price
calls. Instead, the first request for ticker T starts the run and registers its
task; any concurrent request for T **awaits the same task** and gets the same
snapshot. Reads (`/api/dashboard`) never block on this — they just open the last
saved snapshot, which is written atomically (old or new, never torn).

Scope: this coalesces within one process. The Azure deployment runs a single
scale-to-zero replica, so that is sufficient. For multi-replica scale-out you'd
add a Blob lease as a cross-process lock — documented in azure-deploy.md.
"""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

from .observability import log
from .schemas import TickerSnapshot

_inflight: dict[str, asyncio.Task] = {}
_lock = asyncio.Lock()


async def coalesced_refresh(
    ticker: str, runner: Callable[[], Awaitable[TickerSnapshot]],
) -> TickerSnapshot:
    """Run ``runner()`` for ``ticker``, or join an in-flight run if one exists."""
    ticker = ticker.upper()
    async with _lock:
        task = _inflight.get(ticker)
        if task is not None and not task.done():
            joined = True
        else:
            task = asyncio.create_task(runner())
            _inflight[ticker] = task
            joined = False
    if joined:
        log.info("refresh.coalesced", ticker=ticker)
    try:
        return await task
    finally:
        if not joined:
            async with _lock:
                if _inflight.get(ticker) is task:
                    del _inflight[ticker]


def in_flight() -> set[str]:
    """Tickers with a refresh currently running (for diagnostics)."""
    return {t for t, task in _inflight.items() if not task.done()}
