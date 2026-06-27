"""Anthropic client + per-item summarization.

Single ``AsyncAnthropic`` instance is created lazily on first use and reused.
Each call records its cost into the supplied ``RunMetrics`` so the dashboard
can surface a real per-refresh dollar figure.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Optional

from anthropic import AsyncAnthropic
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .config import settings
from .observability import log, record_call
from .schemas import RunMetrics, SourceItem


_CLIENT: Optional[AsyncAnthropic] = None
_SEM = asyncio.Semaphore(4)


def get_client() -> AsyncAnthropic:
    global _CLIENT
    if _CLIENT is None:
        key = settings.anthropic_api_key.get_secret_value()
        if not key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY is not set. Add it to your .env file."
            )
        _CLIENT = AsyncAnthropic(api_key=key)
    return _CLIENT


async def call_claude(
    *,
    system: str,
    user: str,
    metrics: RunMetrics,
    label: str,
    max_tokens: Optional[int] = None,
    temperature: Optional[float] = None,
) -> str:
    """Single-turn Claude call. Returns the raw text from the assistant."""
    client = get_client()
    mt = max_tokens or settings.max_tokens
    temp = settings.temperature if temperature is None else temperature

    async with _SEM:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=2, max=20),
            retry=retry_if_exception_type(Exception),
            reraise=True,
        ):
            with attempt:
                start = time.perf_counter()
                resp = await client.messages.create(
                    model=settings.model,
                    max_tokens=mt,
                    temperature=temp,
                    system=system,
                    messages=[{"role": "user", "content": user}],
                )
                elapsed = time.perf_counter() - start

    text_parts = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
    text = "\n".join(text_parts).strip()

    record_call(
        metrics,
        label=label,
        model=settings.model,
        input_tokens=resp.usage.input_tokens,
        output_tokens=resp.usage.output_tokens,
        duration_seconds=elapsed,
    )
    return text


# ---------- Shared writing standard (imported by every analytical prompt) ----------

HOUSE_STYLE = """WRITING STANDARD. Your reader is a senior TMT portfolio manager or the CIO. Every word earns its place.

ASSUME NOTHING. State only what the evidence shows, not what it implies beyond the data. If the data does not support a claim, do not make it: say so plainly ("evidence is thin") or name what is missing. Only use a number, name, date, or quote that actually appears in the source material. Never fabricate.

NO AI SLOP. Never use these words or phrases: delve, leverage (as a verb), robust, game-changer, unlock, tapestry, navigate the landscape, in today's fast-paced, it's worth noting, it is worth noting, it is important to note, strategically positioned, potentially significant, could be a key driver, in light of, while it is true that, it remains to be seen, taken together the pattern is. Do not use the em-dash character at all; use a period, comma, colon, or parentheses instead. No throat-clearing, no hedged openers.

TONE. Measured, specific, concrete, the way a senior analyst writes a note to a PM. Lead with the point. Use numbers and direct quotes from the sources, not adjectives. Short, direct sentences."""


# ---------- Per-source-item summarization ----------

SUMMARIZER_SYSTEM = """You are a buy-side analyst at a TMT-focused hedge fund. \
You are reading one piece of alt-data and writing a one-line note on it for a \
portfolio manager. Extract the business-relevant signal, and flag and demote \
pure marketing.

""" + HOUSE_STYLE + """

Output strict JSON only, no prose around it, with this exact shape:
{
  "summary": "<=240 chars. Lead with the substance. \\"Operators say service quality dropped after the Q3 sales reorg\\" beats \\"User on Bluesky makes claims about service\\". If there is no business signal, write \\"No business signal: pure marketing\\" or \\"Tangential mention only\\".",
  "sentiment": "bullish" | "bearish" | "neutral" | "mixed",
  "relevance": <integer 1-10>,
  "themes": ["short_tag", ...]   // 1-4 lowercase tags
}

PROMOTIONAL CONTENT. If the item is a press release, sponsored post, marketing \
announcement, launch hype, or self-promotion with no commercial substance (no \
named customers, no $ amounts, no usage metrics, no executive specifics): add \
the theme tag "promotional", cap relevance at 2, and name it in the summary, \
e.g. \"Press release on agentic repository launch: no customers, pricing, or \
revenue detail.\" A press release WITH substance (e.g. \"Microsoft signs $5B \
Azure expansion with Walmart\") is not promotional. Use judgment.

OFF-SUBJECT NEWS. Tag a news article "tangential" and cap relevance at 2 ONLY \
when a different company or the broad sector is the lead and the target company \
is incidental: a multi-ticker roundup ("5 AI stocks to buy"), a competitor-led \
piece, or a one-line passing mention. An article about THIS company's own stock, \
earnings, products, or business is ON-subject, even if it is short or just \
opinion (a "why the stock moved" piece counts as on-subject). Do not tag those \
tangential.

SOCIAL POSTS (source bluesky, hackernews, or x). The company must be the \
substantive subject in a business, financial, product, competitive, hiring, or \
operational sense. Set relevance to 1 and add the theme "tangential" when the \
post is personal chatter (an individual's own purchase, PC build, gaming \
session, or unrelated life update), a meme or joke, an unrelated topic that \
merely shares the company's name or ticker letters, or a one-line passing \
mention with no business content. ON-subject social: a retail trader's \
substantive thesis, an operator's or user's first-hand product or competitive \
observation, a named-customer or hiring data point, or specific financial \
commentary. When in doubt about a social post, treat it as tangential. The \
analyst would rather see an empty feed than a stranger's personal post.

Relevance calibration (be strict, most items are 1-4):
  10   PM would forward to the desk today. Specific, material, non-consensus.
  7-9  Strong signal: named customer, pricing detail, executive departure, measurable adoption shift, regulatory event.
  4-6  Moderate signal: real product launch with partial detail, sector trend that touches this name, substantive operator commentary.
  2-3  Weak signal: opinion, generic commentary, tangential mention, low-engagement post.
  1    Off-topic, advertising, pure noise.

Sentiment is the directional read for the SECURITY, not the author's mood. A \
bullish-sounding operator complaint that signals churn is BEARISH for the stock. \
Promotional content with no substance is NEUTRAL.

Themes must be analyst-actionable (e.g. \"churn_signal\", \"capex_ramp\", \
\"competitor_intrusion\"), not generic (\"news\", \"tech\").
"""


def _build_item_user_prompt(item: SourceItem, ticker: str, company: str, context: str) -> str:
    return f"""TICKER: {ticker} ({company})
INVESTMENT CONTEXT: {context}

ITEM SOURCE: {item.source}
ITEM ID: {item.id}
ITEM TITLE: {item.title}
ITEM URL: {item.url}

ITEM RAW TEXT:
\"\"\"
{item.raw_text[:2000]}
\"\"\"

Produce the JSON note now.
"""


_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json(text: str) -> dict | None:
    m = _JSON_OBJECT_RE.search(text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


async def summarize_item(
    item: SourceItem,
    ticker: str,
    company: str,
    context: str,
    metrics: RunMetrics,
) -> SourceItem:
    """Mutates and returns the item with summary/sentiment/relevance/themes filled in.

    On any failure we attach a safe fallback rather than dropping the item, so
    the dashboard always shows something for each fetched source row.
    """
    user = _build_item_user_prompt(item, ticker, company, context)
    try:
        text = await call_claude(
            system=SUMMARIZER_SYSTEM,
            user=user,
            metrics=metrics,
            label=f"summarize:{item.source}:{item.id}",
            max_tokens=400,
            temperature=0.2,
        )
        parsed = _extract_json(text)
    except Exception as exc:
        log.warning("summarize.failed", item_id=item.id, error=str(exc))
        parsed = None

    if not parsed:
        item.summary = (item.title or "")[:240]
        item.sentiment = "neutral"
        item.relevance = 1
        item.themes = []
        return item

    summary = (parsed.get("summary") or "").strip()[:240]
    sentiment = parsed.get("sentiment")
    if sentiment not in {"bullish", "bearish", "neutral", "mixed"}:
        sentiment = "neutral"
    relevance = parsed.get("relevance")
    try:
        relevance = max(1, min(10, int(relevance)))
    except (TypeError, ValueError):
        relevance = 5
    themes = parsed.get("themes") or []
    if not isinstance(themes, list):
        themes = []
    themes = [str(t).strip().lower() for t in themes if str(t).strip()][:4]

    item.summary = summary or (item.title or "")[:240]
    item.sentiment = sentiment
    item.relevance = relevance
    item.themes = themes
    return item


async def summarize_items(
    items: list[SourceItem],
    ticker: str,
    company: str,
    context: str,
    metrics: RunMetrics,
) -> list[SourceItem]:
    coros = [summarize_item(it, ticker, company, context, metrics) for it in items]
    return await asyncio.gather(*coros)
