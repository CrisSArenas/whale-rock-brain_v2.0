"""Wikipedia pageviews — a reliable, official attention proxy.

The Wikimedia REST pageviews API (no key) gives daily views for a company's
Wikipedia article. Attention often leads news, so we surface the trailing-90-day
series plus a spike flag (recent views vs the trailing median). This is treated
as a first-class signal — it should essentially always work.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

import statistics

import httpx

from ..observability import log
from ..schemas import AttentionSeries

_API = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
        "en.wikipedia/all-access/all-agents/{article}/daily/{start}/{end}")
_UA = "WhaleRockBrain/0.3 (research dashboard; contact research@example.com)"


def _spike(values: list[float]) -> tuple[bool, str]:
    """Flag when recent attention is well above the trailing baseline."""
    if len(values) < 14:
        return False, ""
    recent = statistics.mean(values[-3:])
    baseline_window = values[:-7] if len(values) > 14 else values
    baseline = statistics.median(baseline_window)
    if baseline <= 0:
        return False, ""
    ratio = recent / baseline
    note = f"recent {recent:,.0f}/day vs median {baseline:,.0f}/day ({ratio:.1f}x)"
    return ratio >= 1.5, note


async def fetch(ticker_meta: dict[str, Any], days: int = 90) -> AttentionSeries:
    """Daily pageviews for the company's Wikipedia article over the trailing
    window. Never raises; returns an AttentionSeries with status ok/unavailable."""
    title = ticker_meta.get("wikipedia_title")
    label = f"Wikipedia: {title}" if title else "Wikipedia pageviews"
    if not title:
        return AttentionSeries(name="wikipedia", label=label, source="wikimedia",
                               status="unavailable", spike_note="no wikipedia_title configured")
    article = quote(title.replace(" ", "_"), safe="")
    end = date.today()
    start = end - timedelta(days=days)
    url = _API.format(article=article, start=start.strftime("%Y%m%d"), end=end.strftime("%Y%m%d"))
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(url, headers={"User-Agent": _UA}, timeout=15.0)
        if r.status_code != 200:
            log.warning("wikipedia.http", status=r.status_code, title=title)
            return AttentionSeries(name="wikipedia", label=label, source="wikimedia",
                                   source_url=url, status="unavailable",
                                   spike_note=f"HTTP {r.status_code}")
        items = r.json().get("items", [])
    except Exception as exc:
        log.warning("wikipedia.failed", title=title, error=str(exc))
        return AttentionSeries(name="wikipedia", label=label, source="wikimedia",
                               source_url=url, status="unavailable", spike_note=str(exc))
    dates, values = [], []
    for it in items:
        ts = it.get("timestamp", "")
        if len(ts) >= 8:
            dates.append(f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}")
            values.append(float(it.get("views", 0)))
    if not values:
        return AttentionSeries(name="wikipedia", label=label, source="wikimedia",
                               source_url=url, status="unavailable", spike_note="no data returned")
    spike, note = _spike(values)
    return AttentionSeries(
        name="wikipedia", label=label, dates=dates, values=values, unit="views/day",
        source="wikimedia", source_url=url, as_of=dates[-1], spike=spike,
        spike_note=note, status="ok",
    )
