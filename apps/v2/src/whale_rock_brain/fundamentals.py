"""SEC XBRL fundamentals extraction — careful, auditable, never fabricated.

This module turns the SEC ``companyfacts`` JSON into a tidy, traceable set of
period records and a computed scorecard. **Correctness is the priority.** The
raw XBRL is messy; the traps below are handled explicitly and each is covered by
a unit test in ``tests/test_fundamentals.py``.

Traps handled (learned from real filings):

1. **Concept tag fallbacks.** Each line maps to an ordered list of us-gaap tags;
   we take the first tag that actually has data (e.g. revenue moved from
   ``Revenues`` to ``RevenueFromContractWithCustomerExcludingAssessedTax``).

2. **``fy`` / ``fp`` are NOT the period's fiscal identity.** In companyfacts a
   fact's ``fy``/``fp`` reflect the *filing* it was tagged in, so a comparative
   prior-year figure carries the *filer's* current fy. AMD's FY2025 10-K tags the
   2023, 2024 and 2025 annuals all as ``fy=2025``. We therefore derive period
   identity purely from the ``start``/``end`` dates and never trust ``fy``/``fp``.

3. **Duration vs instant.** Income-statement / cash-flow facts are durations
   (``start``->``end``); balance-sheet facts are instants (``start`` is null,
   ``end`` only). We bucket by the day-count: ~90d = quarterly, ~365d = annual.

4. **Cumulative-YTD vs standalone quarters (the subtle one).** Income statements
   are usually tagged as standalone quarters (Q1, Q2, Q3) but cash-flow
   statements are tagged *cumulative year-to-date* (3mo, 6mo, 9mo, 12mo). Naively
   bucketing only ~90d facts would drop Q2/Q3 cash-flow entirely and make a "TTM"
   silently stitch together non-consecutive quarters. We reconstruct standalone
   quarters uniformly: standalone(end) = YTD(end) - YTD(prior end), which yields
   correct quarters whether the issuer reported standalone or cumulative.

5. **Restatement / duplicate periods.** The same (concept, period) appears in
   multiple filings. We keep the latest ``filed`` and prefer a base form
   (10-K/10-Q) over an ``/A`` amendment.

6. **Missing Q4.** Many issuers (AMD included) never file a standalone Q4. It
   falls out of the same reconstruction as annual - YTD(Q3); the resulting
   quarter is flagged ``derived`` — we never fabricate it.

7. **Units.** We respect the ``units`` key (USD, USD/shares, shares) and never
   mix them; the unit is carried through to the chart axis.

8. **Calculated metrics computed AFTER clean extraction**: gross/operating/net
   margin, FCF = OCF - capex, R&D % of revenue, net cash = cash - total debt.

Total debt = ``LongTermDebtNoncurrent`` + ``LongTermDebtCurrent`` when present
(the components an analyst sums), else the single ``LongTermDebt`` tag —
documented at ``_total_debt``.

Extraction (``build_fundamentals``) is pure and unit-testable; the only network
call is ``load_companyfacts``.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

import httpx

from .observability import log
from .prices import get_history
from .schemas import (
    DataQuality, Fundamentals, FundamentalMetric, PeriodRecord, RatioAverage,
)
from .sources.edgar_source import _headers, _resolve_cik


COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

# Bucket tolerances (days). Quarters cluster near 91, annuals near 364.
_Q_MIN, _Q_MAX = 80, 100
_A_MIN, _A_MAX = 350, 380
_YTD_START_TOL = 20   # a cumulative fact starts within this many days of FY start
_INSTANT_TOL = 7      # a balance-sheet instant within this many days of a period end


# Ordered us-gaap tag fallbacks per metric. Kind tells us where the fact lives
# (income/cashflow = duration; balance sheet = instant). Unit guards against
# mixing scales.
CONCEPTS: dict[str, dict[str, Any]] = {
    "revenue": {
        "tags": [
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "Revenues",
            "SalesRevenueNet",
        ],
        "unit": "USD", "kind": "duration",
    },
    "cost_of_revenue": {
        "tags": ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold"],
        "unit": "USD", "kind": "duration",
    },
    "gross_profit": {"tags": ["GrossProfit"], "unit": "USD", "kind": "duration"},
    "operating_income": {"tags": ["OperatingIncomeLoss"], "unit": "USD", "kind": "duration"},
    "net_income": {"tags": ["NetIncomeLoss"], "unit": "USD", "kind": "duration"},
    "eps_basic": {"tags": ["EarningsPerShareBasic"], "unit": "USD/shares", "kind": "duration"},
    "eps_diluted": {"tags": ["EarningsPerShareDiluted"], "unit": "USD/shares", "kind": "duration"},
    "operating_cash_flow": {
        "tags": [
            "NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        ],
        "unit": "USD", "kind": "duration",
    },
    "capex": {
        "tags": [
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "PaymentsToAcquireProductiveAssets",
        ],
        "unit": "USD", "kind": "duration",
    },
    "rd_expense": {"tags": ["ResearchAndDevelopmentExpense"], "unit": "USD", "kind": "duration"},
    "dep_amort": {
        "tags": [
            "DepreciationDepletionAndAmortization",
            "DepreciationAmortizationAndAccretionNet",
            "DepreciationAndAmortization",
        ],
        "unit": "USD", "kind": "duration",
    },
    # Components used to compose D&A when the combined tag is absent (issuers
    # often split it once acquisition amortization gets material).
    "depreciation": {"tags": ["Depreciation", "DepreciationNonproduction"], "unit": "USD", "kind": "duration"},
    "amortization_intangibles": {
        "tags": ["AmortizationOfIntangibleAssets", "AmortizationOfAcquiredIntangibleAssets"],
        "unit": "USD", "kind": "duration",
    },
    "shares_diluted": {
        "tags": ["WeightedAverageNumberOfDilutedSharesOutstanding"],
        "unit": "shares", "kind": "duration",
    },
    # Balance-sheet instants.
    "equity": {
        "tags": [
            "StockholdersEquity",
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        ],
        "unit": "USD", "kind": "instant",
    },
    "assets": {"tags": ["Assets"], "unit": "USD", "kind": "instant"},
    "current_assets": {"tags": ["AssetsCurrent"], "unit": "USD", "kind": "instant"},
    "current_liabilities": {"tags": ["LiabilitiesCurrent"], "unit": "USD", "kind": "instant"},
    "cash": {
        "tags": [
            "CashAndCashEquivalentsAtCarryingValue",
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        ],
        "unit": "USD", "kind": "instant",
    },
    "shares_outstanding": {
        "tags": ["CommonStockSharesOutstanding", "EntityCommonStockSharesOutstanding"],
        "unit": "shares", "kind": "instant",
    },
    "lt_debt_noncurrent": {"tags": ["LongTermDebtNoncurrent"], "unit": "USD", "kind": "instant"},
    "lt_debt_current": {
        "tags": ["LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent"],
        "unit": "USD", "kind": "instant",
    },
    "lt_debt_total": {"tags": ["LongTermDebt"], "unit": "USD", "kind": "instant"},
}

# Flow metrics reconstructed into standalone quarters via YTD differencing.
# (shares_diluted is a weighted average — NOT additive — so it is standalone-only.)
_FLOW_METRICS = [
    "revenue", "cost_of_revenue", "gross_profit", "operating_income", "net_income",
    "operating_cash_flow", "capex", "rd_expense", "dep_amort", "eps_basic", "eps_diluted",
]
_STANDALONE_ONLY = ["shares_diluted"]
# Reconstructed like flows but composed into dep_amort (not stored as record fields).
_DA_COMPONENTS = ["depreciation", "amortization_intangibles"]
_INSTANT_METRICS = ["cash", "shares_outstanding", "equity", "assets",
                    "current_assets", "current_liabilities",
                    "lt_debt_noncurrent", "lt_debt_current", "lt_debt_total"]

# Metrics whose Q4/derivation by subtraction is an accepted approximation rather
# than exact arithmetic (per-share figures aren't perfectly additive).
_APPROX_ON_DERIVE = {"eps_basic", "eps_diluted"}


@dataclass
class Fact:
    """One normalized XBRL fact, identified by its dates (never by fy/fp)."""

    metric: str
    tag: str
    priority: int          # index in the concept's fallback list (0 = most preferred)
    val: float
    unit: str
    start: Optional[date]
    end: date
    bucket: str            # "quarterly" | "annual" | "instant" | "other"
    duration_days: Optional[int]
    form: str
    accn: str
    filed: str
    frame: Optional[str]


def _to_date(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _classify(start: Optional[date], end: Optional[date]) -> tuple[str, Optional[int]]:
    if end is None:
        return "other", None
    if start is None:
        return "instant", None
    days = (end - start).days
    if _A_MIN <= days <= _A_MAX:
        return "annual", days
    if _Q_MIN <= days <= _Q_MAX:
        return "quarterly", days
    return "other", days


def _is_base_form(form: str) -> bool:
    return not form.endswith("/A")


def _prefer(new: Fact, cur: Optional[Fact]) -> bool:
    """For one (period, bucket): prefer the more-canonical tag (lower priority);
    then the latest filed (restatement); then a base form over an /A amendment."""
    if cur is None:
        return True
    if new.priority != cur.priority:
        return new.priority < cur.priority
    if new.filed != cur.filed:
        return new.filed > cur.filed
    return _is_base_form(new.form) and not _is_base_form(cur.form)


def _extract_facts(companyfacts: dict) -> tuple[dict[str, list[Fact]], dict[str, str]]:
    """Collect facts from ALL fallback tags (not just the first with data), each
    stamped with its tag priority. This handles issuers that *switch tags over
    time* — e.g. NVDA reported revenue under
    ``RevenueFromContractWithCustomerExcludingAssessedTax`` through FY2022 then
    moved to ``Revenues``. Per period we later keep the highest-priority tag that
    covers it, so old and new periods are both captured."""
    gaap = companyfacts.get("facts", {}).get("us-gaap", {})
    out: dict[str, list[Fact]] = {}
    fallbacks: dict[str, str] = {}
    for metric, spec in CONCEPTS.items():
        unit = spec["unit"]
        facts: list[Fact] = []
        for prio, tag in enumerate(spec["tags"]):
            node = gaap.get(tag)
            if not node:
                continue
            raw = node.get("units", {}).get(unit)
            if not raw:
                continue
            for f in raw:
                end = _to_date(f.get("end"))
                if end is None:
                    continue
                start = _to_date(f.get("start"))
                bucket, days = _classify(start, end)
                try:
                    val = float(f["val"])
                except (TypeError, ValueError, KeyError):
                    continue
                facts.append(Fact(
                    metric=metric, tag=tag, priority=prio, val=val, unit=unit,
                    start=start, end=end, bucket=bucket, duration_days=days,
                    form=f.get("form", ""), accn=f.get("accn", ""),
                    filed=f.get("filed", ""), frame=f.get("frame"),
                ))
        out[metric] = facts
        # Report a fallback when the tag covering the most recent period isn't the
        # primary choice — that's what an analyst needs to know.
        if facts:
            latest = max(facts, key=lambda x: x.end)
            if latest.tag != spec["tags"][0]:
                fallbacks[metric] = latest.tag
    return out, fallbacks


def _dedup_instants(facts: list[Fact]) -> dict[date, Fact]:
    best: dict[date, Fact] = {}
    for f in facts:
        if f.bucket != "instant":
            continue
        if _prefer(f, best.get(f.end)):
            best[f.end] = f
    return best


def _dedup_annual(facts: list[Fact]) -> dict[date, Fact]:
    best: dict[date, Fact] = {}
    for f in facts:
        if f.bucket != "annual":
            continue
        if _prefer(f, best.get(f.end)):
            best[f.end] = f
    return best


def _dedup_durations(facts: list[Fact]) -> dict[tuple[date, date], Fact]:
    """All duration facts (any length), keyed by (start, end), restatement-deduped."""
    best: dict[tuple[date, date], Fact] = {}
    for f in facts:
        if f.start is None:
            continue
        k = (f.start, f.end)
        if _prefer(f, best.get(k)):
            best[k] = f
    return best


def _fiscal_year(end: date) -> int:
    """Fiscal-year label (display only; period logic is always date-driven). US
    filers overwhelmingly name the fiscal year by the calendar year it *ends* in:
    AMD Dec-2025 = FY2025, MSFT Jun-2025 = FY2025, NVDA Jan-2026 = FY2026,
    Walmart Jan-2025 = FY2025, Apple Sep-2025 = FY2025."""
    return end.year


def _annual_ranges(facts_by_metric: dict[str, list[Fact]]) -> list[tuple[date, date, int]]:
    """(start, end, fy) per fiscal year, sourced from the most reliable annual
    facts (revenue first). Drives quarter reconstruction and labels."""
    ranges: dict[date, tuple[date, date, int]] = {}
    for metric in ("revenue", "net_income", "operating_cash_flow"):
        for end, f in _dedup_annual(facts_by_metric.get(metric, [])).items():
            if end in ranges:
                continue
            start = f.start if f.start else date.fromordinal(end.toordinal() - 364)
            ranges[end] = (start, end, _fiscal_year(end))
    return [ranges[e] for e in sorted(ranges)]


def _reconstruct_quarters(
    durs: dict[tuple[date, date], Fact], annual_ranges: list[tuple[date, date, int]],
) -> dict[date, tuple[float, Fact, bool, Optional[str]]]:
    """Standalone quarterly values per period end, from cumulative-or-standalone
    reporting. Returns end -> (value, source_fact, derived, note).

    Within each fiscal year we walk the period ends in order, tracking the
    year-to-date value Y. A fact whose start is at the FY start is a cumulative
    checkpoint (Y = its value); otherwise it's a standalone quarter
    (Y = running total + its value). The standalone quarter is always
    Y(end) - Y(prior end). ``derived`` is True whenever the standalone had to be
    computed by differencing rather than read directly.
    """
    out: dict[date, tuple[float, Fact, bool, Optional[str]]] = {}
    for s_fy, e_fy, _fy in annual_ranges:
        cum: dict[date, Fact] = {}   # cumulative YTD checkpoints (start ~ FY start)
        std: dict[date, Fact] = {}   # standalone ~quarter facts
        for (st, en), f in durs.items():
            if not (s_fy <= en <= e_fy) or en <= s_fy:
                continue
            if abs((st - s_fy).days) <= _YTD_START_TOL:
                cum[en] = f
            if f.duration_days is not None and _Q_MIN <= f.duration_days <= _Q_MAX:
                std.setdefault(en, f)
        ends = sorted(set(cum) | set(std))
        if not ends:
            continue
        prev_y = 0.0
        prev_end: Optional[date] = None
        for en in ends:
            # The annual end is only a real quarter (Q4) if earlier quarters exist.
            if en == e_fy and prev_end is None and en not in std:
                continue
            if en in cum:
                y, src = cum[en].val, cum[en]
            elif en in std:
                y, src = prev_y + std[en].val, std[en]
            else:
                continue
            standalone = y - prev_y
            derived = en not in std  # came from differencing / annual-minus-YTD
            note = None
            if derived and prev_end is not None:
                note = f"{src.accn} minus YTD through {prev_end.isoformat()}"
            elif derived:
                note = f"derived from {src.accn}"
            if _prefer(src, out[en][1]) if en in out else True:
                out[en] = (standalone, src, derived, note)
            prev_y, prev_end = y, en
    return out


def _total_debt(inst: dict[str, dict[date, Fact]], end: date) -> Optional[float]:
    """Total debt = LongTermDebtNoncurrent + LongTermDebtCurrent when either is
    present (the line items that reconcile to the balance sheet face); otherwise
    fall back to the single LongTermDebt tag. Documented choice."""
    nc = _nearest_instant(inst.get("lt_debt_noncurrent", {}), end)
    cu = _nearest_instant(inst.get("lt_debt_current", {}), end)
    if nc is not None or cu is not None:
        return (nc.val if nc else 0.0) + (cu.val if cu else 0.0)
    tot = _nearest_instant(inst.get("lt_debt_total", {}), end)
    return tot.val if tot else None


def _nearest_instant(best: dict[date, Fact], target: date, tol: int = _INSTANT_TOL) -> Optional[Fact]:
    if target in best:
        return best[target]
    nearest, gap = None, tol + 1
    for d, f in best.items():
        g = abs((d - target).days)
        if g <= tol and g < gap:
            nearest, gap = f, g
    return nearest


def build_fundamentals(
    companyfacts: dict, cik: Optional[str] = None,
    price: Optional[float] = None, price_as_of: Optional[str] = None,
    price_source: Optional[str] = None,
) -> Fundamentals:
    """Pure transform: companyfacts JSON -> tidy, traceable Fundamentals.

    ``price`` (current, from the price source) enables price-based multiples
    (P/E, P/S, EV/EBITDA, ...). Without it, multiples are shown as
    'price unavailable' rather than fabricated."""
    facts_by_metric, fallbacks = _extract_facts(companyfacts)
    dq = DataQuality(fallback_concepts=fallbacks)
    ranges = _annual_ranges(facts_by_metric)
    # Extend with one in-progress fiscal year so the most recent (post-last-10-K)
    # quarters still reconstruct — without this the latest quarter is dropped.
    recon_ranges = list(ranges)
    if ranges:
        _s, last_end, last_fy = ranges[-1]
        recon_ranges.append((date.fromordinal(last_end.toordinal() + 1),
                             date.fromordinal(last_end.toordinal() + 380), last_fy + 1))

    # Per-metric: reconstructed quarters (flows), standalone quarters, annual, instant.
    q_recon: dict[str, dict[date, tuple[float, Fact, bool, Optional[str]]]] = {}
    for metric in _FLOW_METRICS + _DA_COMPONENTS:
        q_recon[metric] = _reconstruct_quarters(_dedup_durations(facts_by_metric.get(metric, [])), recon_ranges)
    q_std: dict[str, dict[date, Fact]] = {}
    for metric in _STANDALONE_ONLY:
        q_std[metric] = {f.end: f for f in facts_by_metric.get(metric, []) if f.bucket == "quarterly"}
    a_best: dict[str, dict[date, Fact]] = {
        m: _dedup_annual(facts_by_metric.get(m, [])) for m in _FLOW_METRICS + _STANDALONE_ONLY + _DA_COMPONENTS
    }
    inst: dict[str, dict[date, Fact]] = {
        m: _dedup_instants(facts_by_metric.get(m, [])) for m in _INSTANT_METRICS
    }

    # ---- Quarterly records.
    q_ends = sorted({e for m in q_recon.values() for e in m}
                    | {e for m in q_std.values() for e in m})
    derived_periods: list[str] = []
    quarterly: dict[date, PeriodRecord] = {}
    for end in q_ends:
        rec = PeriodRecord(period_end=end.isoformat(), bucket="quarterly")
        anchor, any_derived = _fill_flow(rec, end, q_recon, q_std)
        _fill_instants(rec, end, inst)
        rec.fy = _fy_of(end, ranges)
        if any_derived:
            rec.derived = True
            note = None
            for m in ("revenue", "operating_cash_flow", "net_income"):
                tup = q_recon.get(m, {}).get(end)
                if tup and tup[2] and tup[3]:
                    note = tup[3]
                    break
            rec.derived_note = note or "standalone quarter reconstructed by YTD differencing"
            fe = _fy_end_for(end, ranges)  # only completed years have an annual close
            if fe is not None and abs((end - fe).days) <= 12:
                derived_periods.append(f"FY{rec.fy} Q4 (derived = annual - 9mo YTD)")
        if anchor is not None:
            rec.source_accn, rec.source_form, rec.filed = anchor.accn, anchor.form, anchor.filed
            if anchor.start:
                rec.duration_days = (end - anchor.start).days
        quarterly[end] = rec
    dq.derived_periods = sorted(set(derived_periods))

    # ---- Annual records.
    annual: dict[date, PeriodRecord] = {}
    for s_fy, e_fy, fy in ranges:
        rec = PeriodRecord(period_end=e_fy.isoformat(), bucket="annual", fy=fy, duration_days=(e_fy - s_fy).days)
        anchor = None
        for metric in _FLOW_METRICS + _STANDALONE_ONLY:
            f = a_best.get(metric, {}).get(e_fy)
            if f is not None:
                setattr(rec, metric, f.val)
                if anchor is None and metric in ("revenue", "net_income"):
                    anchor = f
        _fill_instants(rec, e_fy, inst)
        if anchor is not None:
            rec.source_accn, rec.source_form, rec.filed = anchor.accn, anchor.form, anchor.filed
        annual[e_fy] = rec

    # Compose D&A from depreciation + intangible amortization where the combined
    # tag is absent (correct decomposition; only when both components exist).
    for end, rec in quarterly.items():
        if rec.dep_amort is None:
            dep = q_recon["depreciation"].get(end)
            am = q_recon["amortization_intangibles"].get(end)
            if dep is not None and am is not None:
                rec.dep_amort = dep[0] + am[0]
    for end, rec in annual.items():
        if rec.dep_amort is None:
            dep = a_best["depreciation"].get(end)
            am = a_best["amortization_intangibles"].get(end)
            if dep is not None and am is not None:
                rec.dep_amort = dep.val + am.val

    for rec in list(quarterly.values()) + list(annual.values()):
        _compute_derived(rec)

    q_sorted = [quarterly[d] for d in sorted(quarterly)]
    a_sorted = [annual[d] for d in sorted(annual)]
    _label_quarters(q_sorted, ranges)
    _compute_returns(a_sorted)  # ROE/ROA need prior-year balance sheet (average)
    for rec in q_sorted + a_sorted:
        _round_record(rec)

    periods = q_sorted + a_sorted
    scorecard = _build_scorecard(q_sorted, a_sorted, q_recon, a_best, inst)
    ratio_averages = _build_ratio_averages(a_sorted)
    multiples, market_cap = _build_multiples(q_sorted, a_sorted, price)
    _record_gaps(facts_by_metric, dq)
    if any(p.derived for p in q_sorted):
        dq.notes.append("Derived quarters use exact arithmetic for $ flows; per-share (EPS) "
                        "Q4 is an accepted approximation (per-share figures aren't perfectly additive).")

    as_of = max((p.filed for p in periods if p.filed), default=None)
    return Fundamentals(
        cik=cik, as_of=as_of, currency="USD",
        periods=periods, scorecard=scorecard, ratio_averages=ratio_averages,
        multiples=multiples, price=price, price_as_of=price_as_of, price_source=price_source,
        market_cap=market_cap, data_quality=dq,
        status=f"ok: {len(q_sorted)} quarters, {len(a_sorted)} annual periods",
    )


def _compute_returns(a_sorted: list[PeriodRecord]) -> None:
    """ROE = net income / average equity; ROA = net income / average assets.
    Uses the average of this and last year's balance sheet (standard), falling
    back to the period-end value when the prior year is absent."""
    for i, rec in enumerate(a_sorted):
        prev = a_sorted[i - 1] if i > 0 else None
        if rec.net_income is not None and rec.equity:
            base = (rec.equity + prev.equity) / 2 if (prev and prev.equity) else rec.equity
            rec.roe = rec.net_income / base if base else None
        if rec.net_income is not None and rec.assets:
            base = (rec.assets + prev.assets) / 2 if (prev and prev.assets) else rec.assets
            rec.roa = rec.net_income / base if base else None


# Ratios that get trailing 1/3/5/10-year averages (the ones where a normalized
# multi-year average is meaningful for fundamental analysis).
_AVG_RATIOS = [
    ("gross_margin", "Gross margin", "ratio"),
    ("operating_margin", "Operating margin", "ratio"),
    ("net_margin", "Net margin", "ratio"),
    ("fcf_margin", "FCF margin", "ratio"),
    ("ebitda_margin", "EBITDA margin", "ratio"),
    ("rd_pct_revenue", "R&D % of revenue", "ratio"),
    ("roe", "Return on equity", "ratio"),
    ("roa", "Return on assets", "ratio"),
]


def _mean(xs: list[float]) -> Optional[float]:
    return sum(xs) / len(xs) if xs else None


def _build_ratio_averages(a_sorted: list[PeriodRecord]) -> list[RatioAverage]:
    out: list[RatioAverage] = []
    for attr, label, unit in _AVG_RATIOS:
        series = [(r.fy, getattr(r, attr)) for r in a_sorted if getattr(r, attr) is not None]
        vals = [v for _fy, v in series]
        if not vals:
            out.append(RatioAverage(key=attr, label=label, unit=unit, n_years=0,
                                    source="SEC XBRL annual filings"))
            continue
        fys = [fy for fy, _v in series if fy is not None]
        ra = RatioAverage(
            key=attr, label=label, unit=unit, n_years=len(vals),
            latest=vals[-1],
            avg_3y=_mean(vals[-3:]) if len(vals) >= 3 else None,
            avg_5y=_mean(vals[-5:]) if len(vals) >= 5 else None,
            avg_10y=_mean(vals[-10:]) if len(vals) >= 10 else None,
            period_range=(f"FY{min(fys)}–FY{max(fys)}" if fys else None),
        )
        out.append(ra)
    # Revenue growth (annual YoY) average — a growth ratio analysts watch.
    rev = [(r.fy, r.revenue) for r in a_sorted if r.revenue]
    growths = [(rev[i][0], rev[i][1] / rev[i - 1][1] - 1) for i in range(1, len(rev)) if rev[i - 1][1]]
    if growths:
        g = [v for _fy, v in growths]
        fys = [fy for fy, _v in growths if fy is not None]
        out.append(RatioAverage(
            key="revenue_growth", label="Revenue growth (YoY)", unit="ratio", n_years=len(g),
            latest=g[-1], avg_3y=_mean(g[-3:]) if len(g) >= 3 else None,
            avg_5y=_mean(g[-5:]) if len(g) >= 5 else None,
            avg_10y=_mean(g[-10:]) if len(g) >= 10 else None,
            period_range=(f"FY{min(fys)}–FY{max(fys)}" if fys else None),
        ))
    return out


def _build_multiples(
    q_sorted: list[PeriodRecord], a_sorted: list[PeriodRecord], price: Optional[float],
) -> tuple[list[FundamentalMetric], Optional[float]]:
    """Price-based valuation multiples. Each is honestly labelled; without a price
    we emit 'price unavailable' notes rather than fabricating a number."""
    out: list[FundamentalMetric] = []
    last_q = q_sorted[-1] if q_sorted else None
    shares = last_q.shares_outstanding if last_q else None
    # fall back to most recent annual share count if the quarter lacks it
    if not shares:
        for r in reversed(a_sorted):
            if r.shares_outstanding:
                shares = r.shares_outstanding
                break
    market_cap = price * shares if (price and shares) else None

    rev_ttm, _ = _ttm(q_sorted, "revenue")
    eps_ttm, _ = _ttm(q_sorted, "eps_diluted")
    fcf_ttm, _ = _ttm(q_sorted, "free_cash_flow")
    ni_ttm, _ = _ttm(q_sorted, "net_income")
    # EBITDA: prefer a clean TTM; fall back to the latest annual EBITDA (quarterly
    # D&A is often too sparse to form a TTM). The basis is labelled honestly.
    ebitda_ttm, _ = _ttm(q_sorted, "ebitda")
    ebitda_basis = "TTM"
    if ebitda_ttm is None:
        for r in reversed(a_sorted):
            if r.ebitda is not None:
                ebitda_ttm, ebitda_basis = r.ebitda, f"FY{r.fy}"
                break
    equity = last_q.equity if (last_q and last_q.equity) else (a_sorted[-1].equity if a_sorted else None)
    cash = last_q.cash if last_q else None
    debt = last_q.total_debt if last_q else None
    ev = (market_cap + (debt or 0) - (cash or 0)) if market_cap is not None else None

    def m(key, label, value, formula):
        note = formula if value is not None else "price unavailable" if price is None else "underlying metric not in XBRL"
        return FundamentalMetric(key=key, label=label, value=value, unit="x",
                                 period=("price-based, current" if value is not None else None),
                                 derived=True, note=note)

    pe = (price / eps_ttm) if (price and eps_ttm and eps_ttm > 0) else None
    ps = (market_cap / rev_ttm) if (market_cap and rev_ttm) else None
    pfcf = (market_cap / fcf_ttm) if (market_cap and fcf_ttm and fcf_ttm > 0) else None
    pb = (market_cap / equity) if (market_cap and equity) else None
    ev_ebitda = (ev / ebitda_ttm) if (ev is not None and ebitda_ttm and ebitda_ttm > 0) else None
    ev_sales = (ev / rev_ttm) if (ev is not None and rev_ttm) else None
    fcf_yield = (fcf_ttm / market_cap) if (market_cap and fcf_ttm is not None) else None

    out.append(m("pe", "P/E (TTM)", pe, "price / diluted EPS (TTM)"))
    out.append(m("ps", "P/S (TTM)", ps, "market cap / revenue (TTM)"))
    out.append(m("pfcf", "P/FCF (TTM)", pfcf, "market cap / free cash flow (TTM)"))
    out.append(m("pb", "P/B", pb, "market cap / shareholders' equity"))
    out.append(m(f"ev_ebitda", f"EV/EBITDA ({ebitda_basis})", ev_ebitda,
                 f"(mkt cap + debt - cash) / EBITDA ({ebitda_basis})"))
    out.append(m("ev_sales", "EV/Sales (TTM)", ev_sales, "(mkt cap + debt - cash) / revenue (TTM)"))
    fy = FundamentalMetric(key="fcf_yield", label="FCF yield (TTM)", value=fcf_yield, unit="ratio",
                           period=("price-based, current" if fcf_yield is not None else None),
                           derived=True,
                           note="free cash flow (TTM) / market cap" if fcf_yield is not None else "price unavailable")
    out.append(fy)
    return out, market_cap


def _fy_of(end: date, ranges: list[tuple[date, date, int]]) -> Optional[int]:
    for s, e, fy in ranges:
        if s <= end <= e:
            return fy
    # In-progress year beyond the last completed annual.
    if ranges and end > ranges[-1][1]:
        return ranges[-1][2] + 1
    return _fiscal_year(end)


def _fy_end_for(end: date, ranges: list[tuple[date, date, int]]) -> Optional[date]:
    for s, e, fy in ranges:
        if s <= end <= e:
            return e
    return None


def _fill_flow(rec, end, q_recon, q_std) -> tuple[Optional[Fact], bool]:
    anchor, any_derived = None, False
    for metric in _FLOW_METRICS:
        tup = q_recon.get(metric, {}).get(end)
        if tup is None:
            continue
        val, src, derived, _note = tup
        setattr(rec, metric, val)
        any_derived = any_derived or derived
        if anchor is None and metric in ("revenue", "net_income"):
            anchor = src
    for metric in _STANDALONE_ONLY:
        f = q_std.get(metric, {}).get(end)
        if f is not None:
            setattr(rec, metric, f.val)
    return anchor, any_derived


def _fill_instants(rec, end, inst) -> None:
    for metric in ("cash", "shares_outstanding", "equity", "assets",
                   "current_assets", "current_liabilities"):
        f = _nearest_instant(inst.get(metric, {}), end)
        if f is not None:
            setattr(rec, metric, f.val)
    rec.total_debt = _total_debt(inst, end)


def _compute_derived(rec: PeriodRecord) -> None:
    """Margins / FCF / EBITDA / leverage ratios — only from extracted values.
    ROE/ROA need the prior period's balance sheet and are computed separately."""
    if rec.gross_profit is None and rec.revenue is not None and rec.cost_of_revenue is not None:
        rec.gross_profit = rec.revenue - rec.cost_of_revenue
    if rec.operating_income is not None and rec.dep_amort is not None:
        rec.ebitda = rec.operating_income + rec.dep_amort
    if rec.revenue:
        if rec.gross_profit is not None:
            rec.gross_margin = rec.gross_profit / rec.revenue
        if rec.operating_income is not None:
            rec.operating_margin = rec.operating_income / rec.revenue
        if rec.net_income is not None:
            rec.net_margin = rec.net_income / rec.revenue
        if rec.rd_expense is not None:
            rec.rd_pct_revenue = rec.rd_expense / rec.revenue
        if rec.ebitda is not None:
            rec.ebitda_margin = rec.ebitda / rec.revenue
    if rec.operating_cash_flow is not None and rec.capex is not None:
        rec.free_cash_flow = rec.operating_cash_flow - rec.capex
        if rec.revenue:
            rec.fcf_margin = rec.free_cash_flow / rec.revenue
    if rec.cash is not None and rec.total_debt is not None:
        rec.net_cash = rec.cash - rec.total_debt
    if rec.current_assets is not None and rec.current_liabilities:
        rec.current_ratio = rec.current_assets / rec.current_liabilities
    if rec.total_debt is not None and rec.equity:
        rec.debt_to_equity = rec.total_debt / rec.equity
    if rec.ebitda and rec.total_debt is not None and rec.cash is not None:
        rec.net_debt_to_ebitda = (rec.total_debt - rec.cash) / rec.ebitda


_MONEY_FIELDS = ("revenue", "cost_of_revenue", "gross_profit", "operating_income",
                 "net_income", "operating_cash_flow", "capex", "free_cash_flow",
                 "cash", "total_debt", "net_cash", "rd_expense", "dep_amort", "ebitda",
                 "equity", "assets", "current_assets", "current_liabilities")
_RATIO_FIELDS = ("gross_margin", "operating_margin", "net_margin", "fcf_margin",
                 "ebitda_margin", "rd_pct_revenue", "roe", "roa", "current_ratio",
                 "debt_to_equity", "net_debt_to_ebitda")
_PERSHARE_FIELDS = ("eps_basic", "eps_diluted")


def _round_record(rec: PeriodRecord) -> None:
    """Tidy float noise from differencing/derivation. Money to whole dollars,
    ratios to 6 dp, per-share to 4 dp. Does not change reconciled magnitudes."""
    for f in _MONEY_FIELDS:
        v = getattr(rec, f)
        if v is not None:
            setattr(rec, f, round(v))
    for f in _RATIO_FIELDS:
        v = getattr(rec, f)
        if v is not None:
            setattr(rec, f, round(v, 6))
    for f in _PERSHARE_FIELDS:
        v = getattr(rec, f)
        if v is not None:
            setattr(rec, f, round(v, 4))


def _label_quarters(q_sorted: list[PeriodRecord], ranges: list[tuple[date, date, int]]) -> None:
    by_fy: dict[Optional[int], list[PeriodRecord]] = defaultdict(list)
    for rec in q_sorted:
        by_fy[rec.fy].append(rec)
    for _fy, recs in by_fy.items():
        for i, rec in enumerate(sorted(recs, key=lambda r: r.period_end)):
            rec.fp = f"Q{i + 1}"


def _ttm(records: list[PeriodRecord], attr: str) -> tuple[Optional[float], list[PeriodRecord]]:
    have = [r for r in records if getattr(r, attr) is not None]
    if len(have) < 4:
        return None, []
    window = have[-4:]
    # Guard: the 4 quarters must be consecutive (no silent stitching across gaps).
    ends = [date.fromisoformat(r.period_end) for r in window]
    for a, b in zip(ends, ends[1:]):
        if not (60 <= (b - a).days <= 120):
            return None, []
    return sum(getattr(r, attr) for r in window), window


def _metric(key, label, value, unit, period=None, yoy=None, qoq=None,
            src: Optional[Fact] = None, derived=False, note=None) -> FundamentalMetric:
    m = FundamentalMetric(key=key, label=label, value=value, unit=unit, period=period,
                          yoy=yoy, qoq=qoq, derived=derived, note=note)
    if src is not None:
        m.source_accn, m.source_form, m.filed = src.accn, src.form, src.filed
    return m


def _delta(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    if cur is None or prev is None or prev == 0:
        return None
    return (cur - prev) / abs(prev)


def _build_scorecard(
    q: list[PeriodRecord], a: list[PeriodRecord],
    q_recon: dict[str, dict[date, tuple[float, Fact, bool, Optional[str]]]],
    a_best: dict[str, dict[date, Fact]], inst: dict[str, dict[date, Fact]],
) -> list[FundamentalMetric]:
    """Latest-quarter + TTM values with YoY / QoQ, each carrying provenance."""
    sc: list[FundamentalMetric] = []
    USD, RATIO, EPS = "USD", "ratio", "USD/shares"

    def src_for(metric: str) -> Optional[Fact]:
        m = q_recon.get(metric, {})
        if not m:
            return None
        return m[max(m)][1]

    def q_attr(idx_back: int, attr: str) -> Optional[float]:
        return getattr(q[-idx_back], attr) if len(q) >= idx_back else None

    if q:
        last = q[-1]
        period_q = f"Quarter ending {last.period_end}"
        sc.append(_metric("revenue_q", "Revenue (latest Q)", last.revenue, USD, period_q,
                          yoy=_delta(last.revenue, q_attr(5, "revenue")),
                          qoq=_delta(last.revenue, q_attr(2, "revenue")),
                          src=src_for("revenue"), derived=last.derived,
                          note=None if last.revenue is not None else "not reported / not in XBRL"))
        for key, attr, lbl in (("gross_margin_q", "gross_margin", "Gross margin (latest Q)"),
                               ("operating_margin_q", "operating_margin", "Operating margin (latest Q)"),
                               ("net_margin_q", "net_margin", "Net margin (latest Q)")):
            sc.append(_metric(key, lbl, getattr(last, attr), RATIO, period_q,
                              yoy=_delta(getattr(last, attr), getattr(q[-5], attr) if len(q) >= 5 else None),
                              src=src_for("revenue"), derived=last.derived,
                              note=None if getattr(last, attr) is not None else "not reported / not in XBRL"))
        sc.append(_metric("eps_diluted_q", "EPS diluted (latest Q)", last.eps_diluted, EPS, period_q,
                          yoy=_delta(last.eps_diluted, q_attr(5, "eps_diluted")),
                          qoq=_delta(last.eps_diluted, q_attr(2, "eps_diluted")),
                          src=src_for("eps_diluted"), derived=last.derived,
                          note=None if last.eps_diluted is not None else "not reported / not in XBRL"))
        sc.append(_metric("fcf_q", "Free cash flow (latest Q)", last.free_cash_flow, USD, period_q,
                          src=src_for("operating_cash_flow"), derived=True,
                          note=None if last.free_cash_flow is not None else "OCF or capex not in XBRL"))
        sc.append(_metric("net_cash", "Net cash (cash - debt)", last.net_cash, USD,
                          f"As of {last.period_end}", src=src_for("revenue"), derived=True,
                          note=None if last.net_cash is not None else "cash or debt not in XBRL"))

        rev_ttm, win = _ttm(q, "revenue")
        prev_rev_ttm, _ = _ttm(q[:-1], "revenue") if len(q) >= 5 else (None, [])
        end_lbl = f"TTM ending {win[-1].period_end}" if win else "TTM"
        sc.append(_metric("revenue_ttm", "Revenue (TTM)", rev_ttm, USD, end_lbl,
                          yoy=_delta(rev_ttm, prev_rev_ttm), src=src_for("revenue"), derived=True,
                          note=None if rev_ttm is not None else "fewer than 4 consecutive quarters in XBRL"))
        gp_ttm, _ = _ttm(q, "gross_profit")
        sc.append(_metric("gross_margin_ttm", "Gross margin (TTM)",
                          (gp_ttm / rev_ttm) if (gp_ttm is not None and rev_ttm) else None, RATIO, end_lbl,
                          src=src_for("revenue"), derived=True,
                          note=None if (gp_ttm is not None and rev_ttm) else "insufficient data"))
        ni_ttm, _ = _ttm(q, "net_income")
        sc.append(_metric("net_margin_ttm", "Net margin (TTM)",
                          (ni_ttm / rev_ttm) if (ni_ttm is not None and rev_ttm) else None, RATIO, end_lbl,
                          src=src_for("net_income"), derived=True,
                          note=None if (ni_ttm is not None and rev_ttm) else "insufficient data"))
        eps_ttm, _ = _ttm(q, "eps_diluted")
        prev_eps_ttm, _ = _ttm(q[:-1], "eps_diluted") if len(q) >= 5 else (None, [])
        sc.append(_metric("eps_diluted_ttm", "EPS diluted (TTM)", eps_ttm, EPS, end_lbl,
                          yoy=_delta(eps_ttm, prev_eps_ttm), src=src_for("eps_diluted"), derived=True,
                          note=None if eps_ttm is not None else "insufficient data"))
        fcf_ttm, _ = _ttm(q, "free_cash_flow")
        prev_fcf_ttm, _ = _ttm(q[:-1], "free_cash_flow") if len(q) >= 5 else (None, [])
        sc.append(_metric("fcf_ttm", "Free cash flow (TTM)", fcf_ttm, USD, end_lbl,
                          yoy=_delta(fcf_ttm, prev_fcf_ttm), src=src_for("operating_cash_flow"), derived=True,
                          note=None if fcf_ttm is not None else "insufficient data"))
    return sc


def _record_gaps(facts_by_metric: dict[str, list[Fact]], dq: DataQuality) -> None:
    important = ["revenue", "gross_profit", "operating_income", "net_income",
                 "eps_diluted", "operating_cash_flow", "capex", "cash", "rd_expense"]
    for metric in important:
        if not facts_by_metric.get(metric):
            dq.gaps.append(f"{metric}: not reported / not in XBRL")


# --------------------------------------------------------------------------- #
# Network entry points
# --------------------------------------------------------------------------- #

async def load_companyfacts(client: httpx.AsyncClient, cik10: str) -> Optional[dict]:
    """Fetch the companyfacts JSON for a 10-digit CIK (SEC-polite headers)."""
    url = COMPANYFACTS_URL.format(cik=cik10)
    try:
        r = await client.get(url, headers=_headers(), timeout=30.0)
        if r.status_code != 200:
            log.warning("fundamentals.companyfacts_http", status=r.status_code, cik=cik10)
            return None
        return r.json()
    except Exception as exc:
        log.warning("fundamentals.companyfacts_failed", error=str(exc), cik=cik10)
        return None


async def build_for_ticker(ticker: str) -> tuple[Optional[Fundamentals], str]:
    """Resolve CIK -> fetch companyfacts -> extract. Never raises; returns a
    source-status string like the other ingestion modules."""
    async with httpx.AsyncClient() as client:
        cik = await _resolve_cik(client, ticker)
        if not cik:
            return None, f"failed: could not resolve CIK for {ticker}"
        cf = await load_companyfacts(client, cik)
        if cf is None:
            return None, "failed: companyfacts unavailable"
        # Current price enables valuation multiples (best-effort; never blocks).
        price = price_as_of = price_source = None
        try:
            hist = await get_history(ticker, client=client, range_="1mo")
            if hist.ok():
                price, price_as_of, price_source = hist.last_price, hist.as_of, hist.source
        except Exception as exc:
            log.warning("fundamentals.price_failed", ticker=ticker, error=str(exc))
    try:
        fund = build_fundamentals(cf, cik=cik, price=price,
                                  price_as_of=price_as_of, price_source=price_source)
    except Exception as exc:  # extraction must never crash a refresh
        log.warning("fundamentals.extract_failed", ticker=ticker, error=str(exc))
        return None, f"failed: extraction error ({exc})"
    return fund, fund.status
