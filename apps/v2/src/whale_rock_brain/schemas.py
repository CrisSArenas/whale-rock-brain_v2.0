"""Pydantic models that flow across module boundaries."""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


SourceName = Literal["bluesky", "hackernews", "x", "news", "github", "edgar"]
Sentiment = Literal["bullish", "bearish", "neutral", "mixed"]
Confidence = Literal["Low", "Medium", "High"]
TimeWindow = Literal["1week", "1month", "3months", "6months", "1year"]


# Translate a logical window into days (used by HN, GitHub, news).
WINDOW_DAYS: dict[TimeWindow, int] = {
    "1week": 7,
    "1month": 30,
    "3months": 90,
    "6months": 180,
    "1year": 365,
}

# Reddit's `t=` only supports a fixed list of bucket names.
WINDOW_REDDIT: dict[TimeWindow, str] = {
    "1week": "week",
    "1month": "month",
    "3months": "year",
    "6months": "year",
    "1year": "year",
}

# Google News uses a `when:` operator inside the query string.
WINDOW_NEWS: dict[TimeWindow, str] = {
    "1week": "7d",
    "1month": "1m",
    "3months": "3m",
    "6months": "6m",
    "1year": "1y",
}


class SourceItem(BaseModel):
    """Normalized item across all sources."""

    id: str  # short, stable, citable id like R-7f3a, H-12345, G-jfrog/artifactory#9281
    source: SourceName
    title: str
    url: str
    author: Optional[str] = None
    published_at: Optional[datetime] = None
    raw_text: str = ""  # truncated body / comments / description
    metadata: dict = Field(default_factory=dict)

    # Filled in by the LLM summarizer pass
    summary: Optional[str] = None
    sentiment: Optional[Sentiment] = None
    relevance: Optional[int] = None  # 1-10
    themes: list[str] = Field(default_factory=list)


class Connection(BaseModel):
    """A judged link between two source items."""

    item_ids: list[str]  # 2 ids
    theme: str
    rationale: str  # what the LLM saw
    confidence: Confidence
    similarity: float  # raw cosine score from TF-IDF


class CostRecord(BaseModel):
    """Per-LLM-call cost trace."""

    label: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    duration_seconds: float
    timestamp: datetime = Field(default_factory=datetime.utcnow)


class RunMetrics(BaseModel):
    """Aggregated metrics for one refresh / one chat turn."""

    label: str  # e.g. "refresh:AMD" or "chat:AMD"
    started_at: datetime = Field(default_factory=datetime.utcnow)
    duration_seconds: float = 0.0
    calls: list[CostRecord] = Field(default_factory=list)

    @property
    def total_cost_usd(self) -> float:
        return round(sum(c.cost_usd for c in self.calls), 4)

    @property
    def total_input_tokens(self) -> int:
        return sum(c.input_tokens for c in self.calls)

    @property
    def total_output_tokens(self) -> int:
        return sum(c.output_tokens for c in self.calls)


class BrainSummary(BaseModel):
    """The headline output. Every claim must cite at least one item id."""

    headline: str  # one-line read of the cross-source narrative
    narrative: str  # 2-4 paragraphs synthesizing across sources, every claim cites [ID]
    whats_changing: list[str]  # bullet list of recent shifts, each cites [ID]
    bear_case: str  # the non-consensus bear, cites [ID]
    bull_case: str  # the non-consensus bull, cites [ID]

    # PM-actionable fields (added v0.2)
    position_read: str  # "What this argues for / against." Analyst commentary, not a buy/sell rating.
    watch_list: list[str]  # 2-4 concrete events / metrics that would confirm or invalidate the read
    confidence: Confidence  # Low / Medium / High
    confidence_rationale: str  # one sentence: why this confidence level

    # Next action items: 1-5 questions to ask management. Count scales with the
    # depth/quality of the alt-data: thin coverage gets fewer, rich coverage gets more.
    management_questions: list[str] = Field(default_factory=list)

    cited_ids: list[str]  # all ids referenced anywhere


# ---------------------------------------------------------------------------
# Fundamentals & Financials (Milestone 1)
#
# Every number is traceable to the filing it came from. A metric carries either
# a real filing reference (accn/form/period) or, when it could not be sourced,
# an explicit note ("not reported / not in XBRL") — never a fabricated value.
# ---------------------------------------------------------------------------

class PeriodRecord(BaseModel):
    """One fiscal period's extracted line items. Each row traces to a filing.

    Income-statement / cash-flow items are durations (start->end); balance-sheet
    items are instants (end only). ``bucket`` distinguishes quarterly vs annual
    so a 3-month figure is never compared against a 12-month one.
    """

    fy: Optional[int] = None
    fp: Optional[str] = None          # "Q1".."Q4", "FY"
    period_end: Optional[str] = None  # ISO date
    duration_days: Optional[int] = None
    frame: Optional[str] = None       # e.g. "CY2024Q4"
    bucket: Optional[str] = None      # "quarterly" | "annual"

    # Reported line items (native units; USD unless the field name says otherwise).
    revenue: Optional[float] = None
    cost_of_revenue: Optional[float] = None
    gross_profit: Optional[float] = None
    operating_income: Optional[float] = None
    net_income: Optional[float] = None
    eps_basic: Optional[float] = None
    eps_diluted: Optional[float] = None
    operating_cash_flow: Optional[float] = None
    capex: Optional[float] = None
    free_cash_flow: Optional[float] = None
    cash: Optional[float] = None
    total_debt: Optional[float] = None
    net_cash: Optional[float] = None
    rd_expense: Optional[float] = None
    dep_amort: Optional[float] = None
    ebitda: Optional[float] = None
    shares_diluted: Optional[float] = None
    shares_outstanding: Optional[float] = None
    equity: Optional[float] = None
    assets: Optional[float] = None
    current_assets: Optional[float] = None
    current_liabilities: Optional[float] = None

    # Computed margins / ratios (0-1), derived AFTER clean extraction.
    gross_margin: Optional[float] = None
    operating_margin: Optional[float] = None
    net_margin: Optional[float] = None
    fcf_margin: Optional[float] = None
    ebitda_margin: Optional[float] = None
    rd_pct_revenue: Optional[float] = None
    roe: Optional[float] = None
    roa: Optional[float] = None
    current_ratio: Optional[float] = None
    debt_to_equity: Optional[float] = None
    net_debt_to_ebitda: Optional[float] = None

    # Provenance for the row.
    source_accn: Optional[str] = None
    source_form: Optional[str] = None
    filed: Optional[str] = None
    derived: bool = False             # True for derived rows (e.g. Q4 = FY - 9mo)
    derived_note: Optional[str] = None


class FundamentalMetric(BaseModel):
    """A headline scorecard metric carrying provenance so it can be quoted/checked."""

    key: str                          # stable id, e.g. "revenue_ttm", "gross_margin_q"
    label: str                        # human label, e.g. "Revenue (TTM)"
    value: Optional[float] = None
    unit: Optional[str] = None        # "USD", "USD/shares", "shares", "ratio"
    period: Optional[str] = None      # human period, e.g. "TTM ending 2025-03-31"
    yoy: Optional[float] = None       # year-over-year delta (ratio)
    qoq: Optional[float] = None       # quarter-over-quarter delta (ratio)
    source_accn: Optional[str] = None
    source_form: Optional[str] = None
    filed: Optional[str] = None
    derived: bool = False
    note: Optional[str] = None        # "not reported / not in XBRL" or a derivation note

    def has_provenance(self) -> bool:
        """A metric is traceable if it cites a filing, is explicitly derived, or
        carries an honest 'not available' note. Used by the provenance test."""
        if self.value is None:
            return bool(self.note)
        return bool(self.source_accn) or self.derived or bool(self.note)


class DataQuality(BaseModel):
    """What resolved cleanly vs. via fallback vs. was derived vs. is missing."""

    fallback_concepts: dict[str, str] = Field(default_factory=dict)  # metric -> tag used
    derived_periods: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class RatioAverage(BaseModel):
    """A ratio with its trailing 1/3/5/10-year averages, computed from the annual
    filings (each of which is independently traceable in ``periods``)."""

    key: str
    label: str
    unit: str = "ratio"               # "ratio" (0-1) or "x" or "%"
    latest: Optional[float] = None    # most recent fiscal year (the "1yr")
    avg_3y: Optional[float] = None
    avg_5y: Optional[float] = None
    avg_10y: Optional[float] = None
    n_years: int = 0                  # annual data points available
    period_range: Optional[str] = None  # e.g. "FY2016–FY2025"
    source: str = "SEC XBRL annual filings"

    def has_provenance(self) -> bool:
        if self.latest is None and self.avg_3y is None and self.avg_5y is None and self.avg_10y is None:
            return True  # honest gap
        return bool(self.source) and self.n_years > 0


class Fundamentals(BaseModel):
    cik: Optional[str] = None
    as_of: Optional[str] = None       # latest filing date covered
    currency: str = "USD"
    periods: list[PeriodRecord] = Field(default_factory=list)
    scorecard: list[FundamentalMetric] = Field(default_factory=list)
    ratio_averages: list[RatioAverage] = Field(default_factory=list)
    multiples: list[FundamentalMetric] = Field(default_factory=list)
    price: Optional[float] = None
    price_as_of: Optional[str] = None
    price_source: Optional[str] = None
    market_cap: Optional[float] = None
    data_quality: DataQuality = Field(default_factory=DataQuality)
    status: str = "ok"                # source-status style string


# ---------------------------------------------------------------------------
# Quant & Momentum (Milestone 2) — everything computed from prices, never imported.
# ---------------------------------------------------------------------------

class QuantMetric(BaseModel):
    """A computed quant figure. ``source`` + ``as_of`` + ``formula`` make it verifiable."""

    key: str
    label: str
    value: Optional[float] = None
    unit: Optional[str] = None        # "%", "x", "ratio", "USD", "days", "rank"
    source: Optional[str] = None      # "stooq" / "yfinance"
    as_of: Optional[str] = None       # last close date used
    formula: Optional[str] = None     # how it was computed
    note: Optional[str] = None

    def has_provenance(self) -> bool:
        if self.value is None:
            return bool(self.note)
        return bool(self.source) and bool(self.as_of) and bool(self.formula)


class QuantSeries(BaseModel):
    """A named date/value series for charting."""

    name: str
    dates: list[str] = Field(default_factory=list)
    values: list[Optional[float]] = Field(default_factory=list)
    unit: Optional[str] = None


class Quant(BaseModel):
    as_of: Optional[str] = None       # last close date
    source: Optional[str] = None      # price source used
    benchmark: str = "^ndx"           # Nasdaq-100
    scorecard: list[QuantMetric] = Field(default_factory=list)
    insights: list[str] = Field(default_factory=list)  # plain-English quant-momentum read
    series: dict[str, QuantSeries] = Field(default_factory=dict)
    peers: list[str] = Field(default_factory=list)
    peer_rank: Optional[dict] = None  # {"rank": n, "of": m, "window": "...", "returns": {...}}
    status: str = "ok"


# ---------------------------------------------------------------------------
# Attention signals (Milestone 3) — Wikipedia pageviews + Google Trends.
# ---------------------------------------------------------------------------

class AttentionSeries(BaseModel):
    name: str
    label: str
    dates: list[str] = Field(default_factory=list)
    values: list[Optional[float]] = Field(default_factory=list)
    unit: Optional[str] = None        # "views/day", "interest 0-100"
    source: str = ""                  # "wikimedia" / "google_trends"
    source_url: Optional[str] = None
    as_of: Optional[str] = None
    spike: bool = False               # current vs trailing median
    spike_note: Optional[str] = None
    status: str = "ok"                # "ok" / "stale" / "unavailable"


class Attention(BaseModel):
    wikipedia: Optional[AttentionSeries] = None
    trends: list[AttentionSeries] = Field(default_factory=list)
    status: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Summary tab (Milestone 3) — cross-tab synthesis, validated like the Brain.
# ---------------------------------------------------------------------------

class SummaryRow(BaseModel):
    tab: str                          # "Alternative Data" / "Fundamentals" / "Quant"
    read: str                         # "constructive" / "mixed" / "cautionary"
    headline: str                     # the single most important number/claim
    cite: Optional[str] = None        # token linking into the tab


class CrossTabSummary(BaseModel):
    headline: str                     # one-sentence unified read
    agreement: str                    # where the three signals align (cited)
    divergence: str                   # where they diverge (cited) — the alpha
    scorecard: list[SummaryRow] = Field(default_factory=list)
    confidence: Confidence = "Low"
    confidence_rationale: str = ""
    thin_tabs: list[str] = Field(default_factory=list)  # tabs with no data
    cited_tokens: list[str] = Field(default_factory=list)


class TickerSnapshot(BaseModel):
    """Everything stored for one ticker — read by the dashboard."""

    ticker: str
    company_name: str
    refreshed_at: datetime
    time_window: TimeWindow = "1month"
    items: list[SourceItem]
    brain: Optional[BrainSummary] = None
    connections: list[Connection] = Field(default_factory=list)
    last_run_metrics: Optional[RunMetrics] = None
    source_status: dict[str, str] = Field(default_factory=dict)
    # Per-source freshness/health tag, e.g. {"reddit": "ok: 23 items", "github": "rate-limited"}

    # Four-tab terminal additions (all optional so prior snapshots still validate).
    fundamentals: Optional[Fundamentals] = None
    quant: Optional[Quant] = None
    attention: Optional[Attention] = None
    summary: Optional[CrossTabSummary] = None


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    cited_ids: list[str] = Field(default_factory=list)


class ChatRequest(BaseModel):
    ticker: str
    question: str
    history: list[ChatMessage] = Field(default_factory=list)


class ChatResponse(BaseModel):
    answer: str
    cited_ids: list[str]
    metrics: RunMetrics
