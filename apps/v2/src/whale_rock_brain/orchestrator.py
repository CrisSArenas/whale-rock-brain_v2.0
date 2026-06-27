"""Refresh orchestrator. One entry point: ``refresh_ticker``.

Pipeline:
    1. Ingest from all 6 sources concurrently. Each source returns (items, status).
       Sources except EDGAR honor the requested ``time_window`` (1 week …
       1 year). EDGAR always returns the most recent filings regardless of
       window — the analyst always wants the latest authoritative anchor.
    2. Cross-refresh deduplication: items whose ids appear in the previous
       snapshot are reused with their existing summary. Only new items go to
       the per-item LLM summarizer.
    3. Brain Summary (one LLM call + optional repair).
    4. Connections (TF-IDF candidates + LLM judge per pair).
    5. Save the snapshot to disk.

The full set of summarized items is preserved on the snapshot regardless of
relevance score. The Brain Summary and Connection engine internally focus on
high-relevance items so the synthesis stays signal-heavy, but the dashboard
shows everything that came back so the analyst can scan thin-coverage names
without losing context.
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime

from .attention import build_attention
from .brain import generate_brain
from .config import get_ticker_meta
from .connections import build_connections
from .fundamentals import build_for_ticker as build_fundamentals
from .llm import summarize_items
from .quant import build_for_ticker as build_quant
from .summary import generate_summary
from .observability import log
from .schemas import RunMetrics, SourceItem, TickerSnapshot, TimeWindow
from .sources import (
    bluesky_source,
    edgar_source,
    github_source,
    hn_source,
    news_source,
    x_source,
)
from .storage import load_snapshot, save_snapshot


SOURCE_LIMITS = {
    "bluesky": 22,
    "hackernews": 16,
    "x": 12,
    "news": 10,
    "github": 12,
    "edgar": 8,
}


_URL_RE = re.compile(r"https?://\S+")
_NONALNUM_RE = re.compile(r"[^a-z0-9]+")
_HEADER_RE = re.compile(r"^\[[^\]]*\]\s*")


def _content_key(it: SourceItem) -> str:
    """Normalized text fingerprint of an item, for duplicate detection.

    Keys on the CONTENT BODY, not the title. ``raw_text`` opens with a bracketed
    per-source header ("[Bluesky @handle ...]", "[Google News · publisher ...]",
    "[SEC EDGAR | 4 | filed ...]") that carries the account/publisher identity we
    want to dedupe ACROSS — we strip it, then normalize the remaining body. The
    body is identical for a post reshared by different accounts (so they collapse)
    but distinct for separate SEC filings, whose body carries different accession
    numbers and names (so they are kept). Titles alone would wrongly merge filings
    that all read "FORM 4".
    """
    body = it.raw_text or it.summary or it.title or ""
    body = _HEADER_RE.sub(" ", body)
    body = _URL_RE.sub(" ", body.lower())
    body = _NONALNUM_RE.sub(" ", body).strip()
    return body[:150]


def _dedupe_items(items: list[SourceItem]) -> list[SourceItem]:
    """Remove duplicate items so each post/article/tweet shows once.

    Drops two kinds of repeat: exact id collisions, and same-source items whose
    normalized text is identical (a Bluesky post reshared by several accounts, or
    a wire story echoed by many publishers). Keeps the first occurrence and
    preserves order. Scoped per source — a news article and a separate Bluesky
    post about it are different feed items and both stay.
    """
    out: list[SourceItem] = []
    seen_ids: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    for it in items:
        if it.id in seen_ids:
            continue
        key = (it.source, _content_key(it))
        if key[1] and key in seen_keys:
            continue
        seen_ids.add(it.id)
        if key[1]:
            seen_keys.add(key)
        out.append(it)
    return out


async def _safe_fetch(name: str, coro) -> tuple[str, list[SourceItem], str]:
    try:
        result = await coro
        if isinstance(result, tuple):
            items, status = result
        else:
            items, status = result, "ok"
        return name, items, status
    except Exception as exc:
        log.warning("source.fetch_exception", source=name, error=str(exc))
        return name, [], f"failed: {exc}"


def _trim_per_source(items: list[SourceItem]) -> list[SourceItem]:
    """Cap items per source so a single noisy source can't dominate the LLM budget."""
    out: list[SourceItem] = []
    by_source: dict[str, int] = {}
    items_sorted = sorted(
        items,
        key=lambda it: (
            -len(it.raw_text or ""),
            -(it.published_at.timestamp() if it.published_at else 0),
        ),
    )
    for it in items_sorted:
        cap = SOURCE_LIMITS.get(it.source, 12)
        if by_source.get(it.source, 0) >= cap:
            continue
        out.append(it)
        by_source[it.source] = by_source.get(it.source, 0) + 1
    return out


def _merge_with_previous(
    new_items: list[SourceItem], previous: TickerSnapshot | None
) -> tuple[list[SourceItem], list[SourceItem], int]:
    if previous is None or not previous.items:
        return [], new_items, 0
    prev_by_id: dict[str, SourceItem] = {it.id: it for it in previous.items}
    already: list[SourceItem] = []
    todo: list[SourceItem] = []
    for it in new_items:
        prior = prev_by_id.get(it.id)
        if prior is not None and prior.summary:
            it.summary = prior.summary
            it.sentiment = prior.sentiment
            it.relevance = prior.relevance
            it.themes = prior.themes
            already.append(it)
        else:
            todo.append(it)
    return already, todo, len(already)


async def refresh_ticker(
    ticker: str, time_window: TimeWindow = "1month"
) -> TickerSnapshot:
    ticker = ticker.upper()
    meta = get_ticker_meta(ticker)
    company = meta.get("company_name", ticker)
    context = meta.get("context", "")

    metrics = RunMetrics(label=f"refresh:{ticker}")
    start = time.perf_counter()
    log.info("refresh.start", ticker=ticker, time_window=time_window)

    # Stage 1 — concurrent ingestion across all six sources.
    fetches = await asyncio.gather(
        _safe_fetch("bluesky", bluesky_source.fetch(meta, time_window)),
        _safe_fetch("hackernews", hn_source.fetch(meta, time_window)),
        _safe_fetch("x", x_source.fetch(ticker, meta, time_window)),
        _safe_fetch("news", news_source.fetch(ticker, meta, time_window)),
        _safe_fetch("github", github_source.fetch(meta, time_window)),
        _safe_fetch("edgar", edgar_source.fetch(meta, ticker)),
    )

    all_items: list[SourceItem] = []
    source_status: dict[str, str] = {}
    for name, items, status in fetches:
        source_status[name] = status
        all_items.extend(items)

    # Remove duplicate posts/articles/tweets (same id, or same-source identical
    # text reshared by multiple accounts/publishers) before anything downstream
    # sees them — so each item appears once and we don't pay to summarize repeats.
    pre_dedupe = len(all_items)
    all_items = _dedupe_items(all_items)
    if pre_dedupe != len(all_items):
        log.info("refresh.deduped", ticker=ticker, removed=pre_dedupe - len(all_items))

    log.info(
        "refresh.ingested",
        ticker=ticker,
        time_window=time_window,
        total=len(all_items),
        per_source={n: len(i) for n, i, _ in fetches},
    )

    capped = _trim_per_source(all_items)

    # Stage 2 — cross-refresh dedup, then summarize only the new items.
    previous = load_snapshot(ticker)
    already, todo, reused = _merge_with_previous(capped, previous)
    if reused:
        log.info("refresh.dedup", ticker=ticker, reused=reused, new=len(todo))

    if todo:
        todo = await summarize_items(todo, ticker, company, context, metrics)

    summarized = already + todo

    # Drop low-signal noise the summarizer flagged: pure marketing (theme
    # "promotional") and off-subject items (theme "tangential" — a sector
    # roundup, a competitor-led piece, a passing mention, or, on social feeds, a
    # stranger's personal post that only name-drops the company). Both are capped
    # at relevance <= 2 by the summarizer, so the relevance gate keeps a genuinely
    # material press release or a borderline item that earned a higher score.
    social_sources = {"bluesky", "hackernews", "x"}

    def _is_low_signal_noise(it: SourceItem) -> bool:
        themes = [t.lower() for t in (it.themes or [])]
        rel = it.relevance or 0
        # Pure marketing / pump, from any source.
        if "promotional" in themes and rel <= 2:
            return True
        # Off-subject, ANY source. This now includes social (Bluesky / HN / X):
        # personal chatter and unrelated posts that merely share the company's
        # name embarrassed the desk on the live feed, so a clean, sparse column
        # beats a full one with a stranger's PC-build post in it.
        if "tangential" in themes and rel <= 2:
            return True
        # Social relevance floor: a relevance-1 social item is "off-topic / pure
        # noise" by the summarizer's own calibration. Drop it even if the model
        # did not also tag it tangential, so personal posts never surface.
        if it.source in social_sources and rel <= 1:
            return True
        return False

    pre = len(summarized)
    summarized = [it for it in summarized if not _is_low_signal_noise(it)]
    dropped_noise = pre - len(summarized)
    if dropped_noise:
        log.info("refresh.noise_filtered", ticker=ticker, dropped=dropped_noise)

    # Sort items by source then relevance desc — the UI displays them in this order.
    summarized.sort(
        key=lambda it: (it.source, -(it.relevance or 0), -(it.published_at.timestamp() if it.published_at else 0))
    )

    # Stages 3-5 run concurrently: Brain + Connections (LLM, over the items) and
    # Fundamentals (SEC XBRL + price, independent of the alt-data items).
    async def _brain():
        return await generate_brain(ticker, summarized, metrics) if summarized else None

    async def _conns():
        return await build_connections(ticker, summarized, metrics) if summarized else []

    brain, connections, fund_result, quant_result, att_result = await asyncio.gather(
        _brain(), _conns(), build_fundamentals(ticker), build_quant(ticker), build_attention(meta)
    )
    fundamentals, fund_status = fund_result
    quant, quant_status = quant_result
    attention, att_status = att_result
    source_status["fundamentals"] = fund_status
    source_status["quant"] = quant_status
    source_status["attention"] = att_status

    snap = TickerSnapshot(
        ticker=ticker,
        company_name=company,
        refreshed_at=datetime.utcnow(),
        time_window=time_window,
        items=summarized,
        brain=brain,
        connections=connections,
        last_run_metrics=metrics,
        source_status=source_status,
        fundamentals=fundamentals,
        quant=quant,
        attention=attention,
    )

    # Stage 6 — cross-tab Summary (one LLM call over the assembled tabs).
    snap.summary = await generate_summary(snap, metrics)

    metrics.duration_seconds = round(time.perf_counter() - start, 3)
    save_snapshot(snap)
    log.info(
        "refresh.complete",
        ticker=ticker,
        items=len(summarized),
        connections=len(connections),
        cost_usd=metrics.total_cost_usd,
        duration_s=metrics.duration_seconds,
        reused_summaries=reused,
    )
    return snap
