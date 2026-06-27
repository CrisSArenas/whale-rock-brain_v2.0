"""Cross-tab Summary — the 30-second unified read across the four tabs.

One Claude call synthesizes the Brain (alt-data), the Fundamentals scorecard and
the Momentum scorecard into a single read that explicitly flags where the three
signals AGREE and — more importantly — where they DIVERGE (divergence is the
alpha). It is closed-world and cited into the underlying tab data with a token
scheme, validated exactly like the Brain (validator + single repair pass):

* ``[A:<item-id>]``  -> an alt-data SourceItem id
* ``[F:<metric-key>]`` -> a Fundamentals scorecard / multiple / ratio key
* ``[Q:<metric-key>]`` -> a Momentum scorecard key

Un-citable claims are stripped/repaired; tabs with no data are declared thin
rather than faked. No buy/sell rating.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from pydantic import ValidationError

from .config import get_ticker_meta
from .llm import HOUSE_STYLE, call_claude
from .observability import log
from .schemas import CrossTabSummary, RunMetrics, SummaryRow, TickerSnapshot


SUMMARY_SYSTEM = """You are the senior analyst at Whale Rock, an ALT-DATA-FIRST \
hedge fund, writing the 30-second cross-tab read for a PM. The ALTERNATIVE DATA \
(the Brain) is your ANCHOR and edge: it is what you believe and lead with. The \
other two tabs are checks on it:
- ALTERNATIVE DATA (the Brain), THE ANCHOR: the alt-data narrative plus position read. Lead with this.
- FUNDAMENTALS: the latest SEC-reported narrative (growth, margins, EPS, FCF, valuation).
- MOMENTUM: what the price action and quant momentum are doing.

Your job: state the alt-data read, then judge whether the FUNDAMENTALS' latest \
narrative and the MOMENTUM CONFIRM it or DIVERGE from it. DIVERGENCE between the \
alt-data narrative and the reported fundamentals or price action is the ALPHA. \
Make it the centerpiece. Example: \"Alt-data shows operators churning off the \
product [A:...], yet the last 10-Q still shows margins expanding [F:...] and the \
stock is at new highs [Q:...]. The tape hasn't caught up to the ground truth.\"

CLOSED WORLD: use ONLY the data provided below. If a tab has no data, list it in \
thin_tabs and do NOT invent alignment for it. No buy/sell rating. Describe what \
the data argues for or against.

""" + HOUSE_STYLE + """

CITATIONS — every sentence in agreement and divergence must cite at least one token:
- [A:<item-id>] for an alt-data item, e.g. [A:G-7f3a2c]
- [F:<metric-key>] for a fundamentals metric, e.g. [F:revenue_ttm]
- [Q:<metric-key>] for a momentum metric, e.g. [Q:ret_1y]
Use ONLY the ids/keys present in the data below. Never invent a token.

Output strict JSON only:
{
  "headline": "<= 140 chars. Lead with the ALT-DATA read, then the key divergence.",
  "agreement": "where the FUNDAMENTALS and MOMENTUM CONFIRM the alt-data narrative, with [tokens]. If little confirms it, say so plainly.",
  "divergence": "where the FUNDAMENTALS and/or MOMENTUM DIVERGE from the alt-data narrative — the most important part — with [tokens]. Anchor every divergence to what the alt-data says vs what the fundamentals/price say.",
  "scorecard": [
    {"tab": "Alternative Data", "read": "constructive|mixed|cautionary", "headline": "the alt-data read — the anchor", "cite": "[A:...]"},
    {"tab": "Fundamentals", "read": "constructive|mixed|cautionary", "headline": "does the reported financial narrative confirm or contradict the alt-data?", "cite": "[F:...]"},
    {"tab": "Momentum", "read": "constructive|mixed|cautionary", "headline": "is the price action confirming or diverging from the alt-data?", "cite": "[Q:...]"}
  ],
  "confidence": "Low" | "Medium" | "High",
  "confidence_rationale": "one sentence",
  "thin_tabs": ["<exact tab name that had no data>", ...]
}

Put the Alternative Data row FIRST in the scorecard. Only include rows for tabs \
that HAVE data. Keep every sentence plain and concrete."""

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_TOKEN_RE = re.compile(r"\[([AFQ]):([A-Za-z0-9_\-]+)\]")
_TABS = {"Alternative Data", "Fundamentals", "Momentum"}


def _fmt_num(v: Optional[float], unit: Optional[str]) -> str:
    if v is None:
        return "n/a"
    if unit == "USD":
        a = abs(v)
        return (f"${v/1e9:.2f}B" if a >= 1e9 else f"${v/1e6:.1f}M" if a >= 1e6 else f"${v:.2f}")
    if unit == "ratio":
        return f"{v*100:.1f}%"
    if unit == "%":
        return f"{v*100:+.1f}%"
    if unit == "USD/shares":
        return f"${v:.2f}"
    if unit == "x":
        return f"{v:.1f}x"
    return f"{v}"


def _valid_tokens(snap: TickerSnapshot) -> dict[str, set[str]]:
    alt = {it.id for it in snap.items}
    fund: set[str] = set()
    if snap.fundamentals:
        fund |= {m.key for m in snap.fundamentals.scorecard}
        fund |= {m.key for m in snap.fundamentals.multiples}
        fund |= {r.key for r in snap.fundamentals.ratio_averages}
    quant = {m.key for m in snap.quant.scorecard} if snap.quant else set()
    return {"A": alt, "F": fund, "Q": quant}


def _build_user_prompt(snap: TickerSnapshot) -> tuple[str, list[str]]:
    meta = get_ticker_meta(snap.ticker)
    company = meta.get("company_name", snap.ticker)
    thin: list[str] = []
    blocks: list[str] = []

    # Alternative Data
    if snap.brain:
        b = snap.brain
        top = sorted(snap.items, key=lambda it: -(it.relevance or 0))[:8]
        items = "\n".join(f"  [A:{it.id}] {it.source}: {(it.summary or it.title)[:140]}" for it in top)
        blocks.append(
            f"ALTERNATIVE DATA (Brain):\n  headline: {b.headline}\n  position read: {b.position_read}\n"
            f"  confidence: {b.confidence}\n  top items (cite as [A:id]):\n{items}")
    else:
        thin.append("Alternative Data")

    # Fundamentals
    if snap.fundamentals and snap.fundamentals.scorecard:
        f = snap.fundamentals
        sc = "\n".join(f"  [F:{m.key}] {m.label} = {_fmt_num(m.value, m.unit)}"
                       + (f" (YoY {m.yoy*100:+.1f}%)" if m.yoy is not None else "")
                       for m in f.scorecard)
        mult = "\n".join(f"  [F:{m.key}] {m.label} = {_fmt_num(m.value, m.unit)}" for m in f.multiples[:5] if m.value is not None)
        blocks.append(f"FUNDAMENTALS scorecard (cite as [F:key]):\n{sc}\n  valuation:\n{mult}")
    else:
        thin.append("Fundamentals")

    # Momentum
    if snap.quant and snap.quant.scorecard and not str(snap.quant.status).startswith("failed"):
        q = snap.quant
        keep = {"ret_1m", "ret_6m", "ret_1y", "excess_1y", "mom_12_1", "sharpe",
                "risk_adj_mom", "vol_ann", "max_drawdown", "beta_1y", "rs_rank"}
        sc = "\n".join(f"  [Q:{m.key}] {m.label} = {m.note if (m.value is None and m.note) else _fmt_num(m.value, m.unit)}"
                       for m in q.scorecard if m.key in keep)
        rank = f"\n  relative strength: {q.peer_rank}" if q.peer_rank else ""
        reads = ("\n  read: " + " ".join(q.insights)) if q.insights else ""
        blocks.append(f"MOMENTUM scorecard (cite as [Q:key]):\n{sc}{rank}{reads}")
    else:
        thin.append("Momentum")

    prompt = f"""TICKER: {snap.ticker} ({company})
Snapshot refreshed at {snap.refreshed_at.isoformat()}.
Tabs WITH data: {', '.join(b.split(chr(10))[0].split(' ')[0] for b in blocks) or 'none'}.
Tabs that are THIN (no data — must go in thin_tabs): {', '.join(thin) or 'none'}.

{chr(10).join(blocks)}

Now produce the cross-tab JSON. ANCHOR on the Alternative Data read (it is the \
edge), then judge whether the Fundamentals' reported narrative and the Momentum \
confirm or DIVERGE from it — divergence is the point. Cite every claim with \
[A:]/[F:]/[Q:] tokens from above, put the Alternative Data row first, and list \
any thin tabs."""
    return prompt, thin


def _extract_json(text: str) -> Optional[dict]:
    m = _JSON_RE.search(text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def _find_tokens(text: str) -> set[str]:
    return {f"{p}:{k}" for p, k in _TOKEN_RE.findall(text or "")}


def _validate(summary: CrossTabSummary, valid: dict[str, set[str]], thin: list[str]) -> list[str]:
    errors: list[str] = []
    non_thin = _TABS - set(thin)

    def bad_tokens(text: str) -> list[str]:
        out = []
        for pref, key in _TOKEN_RE.findall(text or ""):
            if key not in valid.get(pref, set()):
                out.append(f"[{pref}:{key}]")
        return out

    all_text = " ".join([summary.agreement, summary.divergence] +
                        [r.headline + " " + (r.cite or "") for r in summary.scorecard])
    bad = bad_tokens(all_text)
    if bad:
        errors.append(f"These citation tokens don't exist in the data: {sorted(set(bad))}. "
                      "Use only [A:]/[F:]/[Q:] tokens listed in the prompt.")
    if non_thin and not _find_tokens(summary.agreement):
        errors.append("agreement must cite at least one [A:]/[F:]/[Q:] token.")
    if non_thin and not _find_tokens(summary.divergence):
        errors.append("divergence must cite at least one token (or state the signals are consistent, with a token).")
    if not summary.headline.strip():
        errors.append("headline is empty.")
    if summary.confidence not in {"Low", "Medium", "High"}:
        errors.append("confidence must be Low / Medium / High.")
    for r in summary.scorecard:
        if r.read not in {"constructive", "mixed", "cautionary"}:
            errors.append(f"scorecard row '{r.tab}' read must be constructive/mixed/cautionary.")
        if r.tab in non_thin and not (r.cite and _find_tokens(r.cite)):
            errors.append(f"scorecard row '{r.tab}' must carry a citation token in cite.")
    return errors


async def _call(system: str, user: str, metrics: RunMetrics, label: str) -> tuple[Optional[CrossTabSummary], list[str]]:
    text = await call_claude(system=system, user=user, metrics=metrics, label=label,
                             max_tokens=1400, temperature=0.3)
    parsed = _extract_json(text)
    if not parsed:
        return None, ["model output was not valid JSON"]
    conf = parsed.get("confidence")
    if conf not in {"Low", "Medium", "High"}:
        conf = "Medium"
    try:
        rows = []
        for r in (parsed.get("scorecard") or [])[:3]:
            rows.append(SummaryRow(tab=str(r.get("tab", ""))[:40], read=str(r.get("read", "mixed")),
                                   headline=str(r.get("headline", ""))[:200], cite=str(r.get("cite", "")) or None))
        summary = CrossTabSummary(
            headline=str(parsed.get("headline", ""))[:200],
            agreement=str(parsed.get("agreement", "")),
            divergence=str(parsed.get("divergence", "")),
            scorecard=rows,
            confidence=conf,
            confidence_rationale=str(parsed.get("confidence_rationale", ""))[:300],
            thin_tabs=[str(x) for x in (parsed.get("thin_tabs") or [])][:3],
        )
    except ValidationError as ve:
        return None, [str(ve)]
    return summary, []


async def generate_summary(snap: TickerSnapshot, metrics: RunMetrics) -> Optional[CrossTabSummary]:
    """Synthesize the cross-tab read; validate; repair once if needed."""
    if not (snap.brain or snap.fundamentals or snap.quant):
        return None
    user, thin = _build_user_prompt(snap)
    valid = _valid_tokens(snap)

    summary, perr = await _call(SUMMARY_SYSTEM, user, metrics, f"summary:{snap.ticker}")
    if summary is None:
        # One retry — a transient non-JSON response must not leave the Summary
        # tab blank when the underlying tabs all have data.
        log.info("summary.parse_retry", errors=perr)
        summary, perr = await _call(
            SUMMARY_SYSTEM,
            user + "\n\nReturn ONLY the JSON object — no prose before or after it.",
            metrics, f"summary:{snap.ticker}:retry")
    if summary is None:
        log.warning("summary.parse_failed", errors=perr)
        return None

    errors = _validate(summary, valid, thin)
    if errors:
        log.info("summary.repairing", errors=errors)
        repair = (user + "\n\nYour previous output failed validation:\n- " + "\n- ".join(errors)
                  + "\n\nReturn corrected JSON using ONLY tokens that appear above.")
        summary2, perr2 = await _call(SUMMARY_SYSTEM, repair, metrics, f"summary:{snap.ticker}:repair")
        if summary2 is not None and not _validate(summary2, valid, thin):
            summary = summary2
        else:
            log.warning("summary.repair_failed", errors=perr2 or _validate(summary2, valid, thin) if summary2 else perr2)

    # Populate cited_tokens from validated text.
    cited = _find_tokens(summary.agreement) | _find_tokens(summary.divergence)
    for r in summary.scorecard:
        cited |= _find_tokens(r.cite or "")
    valid_all = {f"{p}:{k}" for p, ks in valid.items() for k in ks}
    summary.cited_tokens = sorted(cited & valid_all)
    if not summary.thin_tabs and thin:
        summary.thin_tabs = thin
    return summary
