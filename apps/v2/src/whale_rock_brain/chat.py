"""Chat endpoint over a ticker's snapshot.

Closed-world RAG: the model sees the per-item notes (id, source, date, title,
summary, sentiment), the Brain Summary, and the connections list. It is told
to answer ONLY from those items and to cite ids inline. Off-topic or
unsupported questions get an honest "I don't see that in the current data"
response rather than a hallucinated answer.
"""
from __future__ import annotations

import re
import time

from .brain import _format_items_for_brain  # internal reuse
from .config import get_ticker_meta
from .llm import HOUSE_STYLE, call_claude
from .schemas import ChatMessage, ChatResponse, RunMetrics, TickerSnapshot


CHAT_SYSTEM = """You are a research assistant embedded in the Whale Rock Brain \
dashboard. You answer a portfolio manager's question about a single ticker using \
ONLY the saved snapshot shown below. The snapshot spans four tabs: ALTERNATIVE \
DATA (items + Brain + Connections), FUNDAMENTALS (SEC financials), MOMENTUM \
(prices/technicals), and the cross-tab SUMMARY.

Hard rules:
- Closed world. Use ONLY the snapshot below — never outside/training knowledge, \
never live data. If the answer isn't in the snapshot, say plainly: "The current \
data doesn't show that."
- The snapshot is as of the timestamp given below; treat it as the only truth and \
note that as-of date if the user asks how fresh the data is.
- Cite your source inline for every claim, tagging the tab: alt-data items as \
"[H-7c1a]"; fundamentals as "[F:revenue_ttm]"; momentum as "[Q:ret_1y]". Stack \
multiples when needed.
- You CAN and SHOULD reason ACROSS tabs. For "is the price action confirming the \
fundamentals?", compare the Momentum returns to the Fundamentals trend and state \
where they agree or diverge — citing both sides.
- Be direct, under 180 words unless asked for a list. No buy/sell rating.
- Only give a number if it actually appears in the snapshot.

""" + HOUSE_STYLE + """

Format: short paragraphs of plain prose. No headings unless asked.
"""


_CITATION_RE = re.compile(r"\[([A-Za-z]-[0-9a-f]{6})\]")


def _format_history(history: list[ChatMessage]) -> str:
    if not history:
        return "(no prior turns)"
    lines = []
    for msg in history[-6:]:  # last 6 turns to keep prompt bounded
        prefix = "PM" if msg.role == "user" else "Assistant"
        lines.append(f"{prefix}: {msg.content[:600]}")
    return "\n".join(lines)


def _format_brain(snapshot: TickerSnapshot) -> str:
    if not snapshot.brain:
        return "(no brain summary available)"
    b = snapshot.brain
    bullets = "\n".join(f"  - {x}" for x in b.whats_changing)
    return (
        f"HEADLINE: {b.headline}\n"
        f"NARRATIVE: {b.narrative}\n"
        f"WHATS_CHANGING:\n{bullets}\n"
        f"BEAR: {b.bear_case}\n"
        f"BULL: {b.bull_case}"
    )


def _format_connections(snapshot: TickerSnapshot) -> str:
    if not snapshot.connections:
        return "(no connections surfaced)"
    lines = []
    for c in snapshot.connections[:10]:
        lines.append(
            f"  - {c.confidence} · {' + '.join(c.item_ids)} · {c.theme} — {c.rationale}"
        )
    return "\n".join(lines)


def _fnum(v, unit) -> str:
    if v is None:
        return "n/a"
    if unit == "USD":
        a = abs(v)
        return f"${v/1e9:.2f}B" if a >= 1e9 else (f"${v/1e6:.1f}M" if a >= 1e6 else f"${v:.2f}")
    if unit == "ratio":
        return f"{v*100:.1f}%"
    if unit == "%":
        return f"{v*100:+.1f}%"
    if unit == "USD/shares":
        return f"${v:.2f}"
    if unit == "x":
        return f"{v:.1f}x"
    return str(v)


def _format_fundamentals(snapshot: TickerSnapshot) -> str:
    f = snapshot.fundamentals
    if not f or not f.scorecard:
        return "(no fundamentals in snapshot)"
    sc = "\n".join(f"  [F:{m.key}] {m.label} = {_fnum(m.value, m.unit)}"
                   + (f" (YoY {m.yoy*100:+.1f}%)" if m.yoy is not None else "")
                   for m in f.scorecard)
    mult = "\n".join(f"  [F:{m.key}] {m.label} = {_fnum(m.value, m.unit)}"
                     for m in f.multiples[:5] if m.value is not None)
    return f"as of filing {f.as_of}\n{sc}\n  valuation:\n{mult}"


def _format_quant(snapshot: TickerSnapshot) -> str:
    q = snapshot.quant
    if not q or not q.scorecard or str(q.status).startswith("failed"):
        return "(no momentum data in snapshot)"
    sc = "\n".join(f"  [Q:{m.key}] {m.label} = {m.note if (m.value is None and m.note) else _fnum(m.value, m.unit)}"
                   for m in q.scorecard)
    rank = f"\n  relative strength: {q.peer_rank}" if q.peer_rank else ""
    read = ("\n  read: " + " ".join(q.insights)) if q.insights else ""
    return f"as of close {q.as_of} (source {q.source}, benchmark Nasdaq-100){rank}\n{sc}{read}"


def _format_summary(snapshot: TickerSnapshot) -> str:
    s = snapshot.summary
    if not s:
        return "(no cross-tab summary in snapshot)"
    return (f"HEADLINE: {s.headline}\n  AGREEMENT: {s.agreement}\n  DIVERGENCE: {s.divergence}\n"
            f"  confidence: {s.confidence}" + (f"; thin tabs: {', '.join(s.thin_tabs)}" if s.thin_tabs else ""))


def _format_attention(snapshot: TickerSnapshot) -> str:
    a = snapshot.attention
    if not a:
        return "(no attention data)"
    parts = []
    if a.wikipedia:
        w = a.wikipedia
        parts.append(f"  Wikipedia pageviews [{w.status}]: {w.spike_note or '—'}" + (" SPIKE" if w.spike else ""))
    for t in a.trends:
        parts.append(f"  {t.label} [{t.status}]: {t.spike_note or '—'}" + (" SPIKE" if t.spike else ""))
    return "\n".join(parts) or "(no attention data)"


def _build_user_prompt(snapshot: TickerSnapshot, question: str, history: list[ChatMessage]) -> str:
    meta = get_ticker_meta(snapshot.ticker)
    company = meta.get("company_name", snapshot.ticker)
    age = ""
    if snapshot.refreshed_at:
        age = f"SNAPSHOT AS OF: {snapshot.refreshed_at.isoformat()} UTC (this is the only data you may use).\n"
    return f"""TICKER: {snapshot.ticker} ({company})
{age}Answer the PM's question using only this saved snapshot, which spans four tabs.

CONVERSATION SO FAR:
{_format_history(history)}

CURRENT QUESTION:
{question}

=== ALTERNATIVE DATA TAB ===
BRAIN SUMMARY:
{_format_brain(snapshot)}

CONNECTIONS:
{_format_connections(snapshot)}

ATTENTION:
{_format_attention(snapshot)}

ITEMS ({len(snapshot.items)}):
{_format_items_for_brain(snapshot.items)}

=== FUNDAMENTALS TAB ===
{_format_fundamentals(snapshot)}

=== MOMENTUM TAB ===
{_format_quant(snapshot)}

=== SUMMARY TAB (cross-tab read) ===
{_format_summary(snapshot)}

Answer the PM directly. Cite alt-data items as [id], fundamentals as [F:key], \
momentum as [Q:key]. If the snapshot doesn't support an answer, say "The current \
data doesn't show that."
"""


async def answer_question(
    snapshot: TickerSnapshot,
    question: str,
    history: list[ChatMessage],
) -> ChatResponse:
    metrics = RunMetrics(label=f"chat:{snapshot.ticker}")
    start = time.perf_counter()
    user = _build_user_prompt(snapshot, question, history)
    answer = await call_claude(
        system=CHAT_SYSTEM,
        user=user,
        metrics=metrics,
        label=f"chat:{snapshot.ticker}",
        max_tokens=900,
        temperature=0.3,
    )
    metrics.duration_seconds = round(time.perf_counter() - start, 3)

    valid_ids = {it.id for it in snapshot.items}
    cited = sorted(set(_CITATION_RE.findall(answer)) & valid_ids)
    return ChatResponse(answer=answer.strip(), cited_ids=cited, metrics=metrics)
