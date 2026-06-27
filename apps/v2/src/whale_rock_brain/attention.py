"""Attention signals builder — Wikipedia pageviews (reliable) + Google Trends
(best-effort). Both feed the Alternative Data and Momentum tabs as attention
proxies. Never raises into a refresh."""
from __future__ import annotations

import asyncio
from typing import Any

from .schemas import Attention
from .sources import trends_source, wikipedia_source


async def build_attention(ticker_meta: dict[str, Any]) -> tuple[Attention, str]:
    wiki, trends = await asyncio.gather(
        wikipedia_source.fetch(ticker_meta),
        trends_source.fetch(ticker_meta),
    )
    status = {"wikipedia": wiki.status}
    for s in trends:
        status[s.name] = s.status
    att = Attention(wikipedia=wiki, trends=trends, status=status)
    trend_summary = ",".join(s.status for s in trends) or "none"
    return att, f"wiki:{wiki.status}; trends:{trend_summary}"
