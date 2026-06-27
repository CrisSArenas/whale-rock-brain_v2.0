"""Google Trends search interest — best-effort, never breaks a refresh.

pytrends is unofficial and aggressively rate-limited from cloud IPs (frequent
429s). This module treats it as best-effort: it caches every good result and, on
any failure, serves the last-good cached value with a ``stale`` badge — or
``unavailable`` if there's no cache. It NEVER throws, never blocks a refresh, and
never shows a fabricated zero line.

DESIGN NOTE: from Azure egress this will often degrade to ``stale``/
``unavailable``. Wikipedia pageviews are the reliable attention proxy; Trends is
a bonus when it works.
"""
from __future__ import annotations

import asyncio
import json
import re
import statistics
import time
from typing import Any, Optional

from ..config import DATA_DIR
from ..observability import log
from ..schemas import AttentionSeries

_TRENDS_CACHE_DIR = DATA_DIR / "trends_cache"


def _safe(term: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", term).strip("_").lower()


def _spike(values: list[float]) -> tuple[bool, str]:
    if len(values) < 8:
        return False, ""
    recent = statistics.mean(values[-3:])
    baseline = statistics.median(values[:-3]) if len(values) > 6 else statistics.median(values)
    if baseline <= 0:
        return False, ""
    ratio = recent / baseline
    return ratio >= 1.5, f"recent {recent:.0f} vs median {baseline:.0f} ({ratio:.1f}x)"


def _write_cache(term: str, dates: list[str], values: list[float]) -> None:
    try:
        _TRENDS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (_TRENDS_CACHE_DIR / f"{_safe(term)}.json").write_text(
            json.dumps({"term": term, "dates": dates, "values": values, "fetched_at": time.time()}),
            encoding="utf-8")
    except Exception:
        pass


def _read_cache(term: str) -> Optional[dict]:
    try:
        p = _TRENDS_CACHE_DIR / f"{_safe(term)}.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _fetch_sync(terms: list[str], timeframe: str = "today 3-m") -> dict[str, tuple[list[str], list[float]]]:
    """Blocking pytrends call (run in a thread). Raises on rate-limit/failure."""
    from pytrends.request import TrendReq  # lazy — optional dependency
    py = TrendReq(hl="en-US", tz=360)
    py.build_payload(terms, timeframe=timeframe)
    df = py.interest_over_time()
    out: dict[str, tuple[list[str], list[float]]] = {}
    if df is None or df.empty:
        return out
    dates = [d.date().isoformat() for d in df.index]
    for term in terms:
        if term in df.columns:
            out[term] = (dates, [float(v) for v in df[term].tolist()])
    return out


async def fetch(ticker_meta: dict[str, Any]) -> list[AttentionSeries]:
    """One AttentionSeries per configured search term. Best-effort with cache
    fallback; always returns (possibly status=unavailable) — never raises."""
    terms = ticker_meta.get("trends_terms") or []
    if not terms:
        return []
    data: dict[str, tuple[list[str], list[float]]] = {}
    try:
        data = await asyncio.to_thread(_fetch_sync, terms)
    except Exception as exc:
        log.warning("trends.failed", error=str(exc)[:160])

    out: list[AttentionSeries] = []
    for term in terms:
        label = f"Search interest: {term}"
        name = f"trends:{term}"
        if term in data and data[term][1]:
            dates, values = data[term]
            _write_cache(term, dates, values)
            spike, note = _spike(values)
            out.append(AttentionSeries(name=name, label=label, dates=dates, values=values,
                                       unit="interest 0-100", source="google_trends",
                                       as_of=dates[-1], spike=spike, spike_note=note, status="ok"))
            continue
        cached = _read_cache(term)
        if cached and cached.get("values"):
            dates, values = cached["dates"], cached["values"]
            spike, note = _spike(values)
            out.append(AttentionSeries(name=name, label=label, dates=dates, values=values,
                                       unit="interest 0-100", source="google_trends",
                                       as_of=dates[-1] if dates else None, spike=spike,
                                       spike_note="STALE — live fetch failed; " + note, status="stale"))
        else:
            out.append(AttentionSeries(name=name, label=label, source="google_trends",
                                       status="unavailable",
                                       spike_note="Google Trends unavailable (rate-limited from this host)"))
    return out
