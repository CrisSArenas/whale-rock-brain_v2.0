"""Quant & momentum — everything computed from daily prices, never imported.

Pulls adjusted daily closes for the ticker, the Nasdaq-100 benchmark (``^NDX``)
and the ticker's peer set, then computes returns, momentum, risk and relative
strength. Every figure carries its provenance: the price ``source``, the ``as_of``
last-close date, and the ``formula`` used. Nothing is fabricated — if price
history is missing or too short, metrics are returned as honest gaps.

The compute helpers are pure (operate on plain date/close arrays) so they are
unit-testable on synthetic series; only ``build_for_ticker`` touches the network.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

import httpx
import numpy as np

from .config import get_ticker_meta
from .observability import log
from .prices import PriceHistory, get_history_cached
from .schemas import Quant, QuantMetric, QuantSeries

BENCHMARK = "^NDX"           # Nasdaq-100
_TRADING_DAYS = 252
_PRICE_SERIES_CAP = 504      # ~2y for price/SMA/drawdown charts
_OSC_SERIES_CAP = 252        # ~1y for RSI/MACD/rolling-beta/rebased


# --------------------------------------------------------------------------- #
# Pure compute helpers
# --------------------------------------------------------------------------- #

def _ema(vals: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(vals, dtype=float)
    if len(vals) == 0:
        return out
    out[0] = vals[0]
    for i in range(1, len(vals)):
        out[i] = alpha * vals[i] + (1 - alpha) * out[i - 1]
    return out


def _sma(closes: np.ndarray, n: int) -> Optional[float]:
    if len(closes) < n:
        return None
    return float(np.mean(closes[-n:]))


def _rsi(closes: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder's RSI, aligned to ``closes`` (leading values are NaN)."""
    rsi = np.full(len(closes), np.nan)
    if len(closes) <= period:
        return rsi
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = gains[:period].mean()
    avg_loss = losses[:period].mean()
    for i in range(period, len(deltas) + 1):
        if i > period:
            avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        rs = (avg_gain / avg_loss) if avg_loss > 0 else np.inf
        rsi[i] = 100.0 - 100.0 / (1.0 + rs)
    return rsi


def _macd(closes: np.ndarray):
    macd = _ema(closes, 12) - _ema(closes, 26)
    signal = _ema(macd, 9)
    return macd, signal, macd - signal


def _max_drawdown(closes: np.ndarray):
    """(max drawdown as a negative ratio, drawdown series)."""
    if len(closes) == 0:
        return None, np.array([])
    running_max = np.maximum.accumulate(closes)
    dd = closes / running_max - 1.0
    return float(dd.min()), dd


def _daily_returns(closes: np.ndarray) -> np.ndarray:
    if len(closes) < 2:
        return np.array([])
    return closes[1:] / closes[:-1] - 1.0


def _ann_vol(closes: np.ndarray) -> Optional[float]:
    r = _daily_returns(closes)
    if len(r) < 20:
        return None
    return float(np.std(r, ddof=1) * np.sqrt(_TRADING_DAYS))


def _beta(ticker_ret: np.ndarray, bench_ret: np.ndarray) -> Optional[float]:
    n = min(len(ticker_ret), len(bench_ret))
    if n < 20:
        return None
    tr, br = ticker_ret[-n:], bench_ret[-n:]
    cov = np.cov(tr, br)  # cov[0,1]=covariance, cov[1,1]=benchmark variance (same ddof)
    if cov[1, 1] <= 0:
        return None
    return float(cov[0, 1] / cov[1, 1])


def _price_on_or_before(dates: list[date], closes: np.ndarray, target: date) -> Optional[float]:
    """Latest close on or before ``target`` (calendar-based window lookups)."""
    idx = None
    for i in range(len(dates) - 1, -1, -1):
        if dates[i] <= target:
            idx = i
            break
    return float(closes[idx]) if idx is not None else None


def _return_over(dates: list[date], closes: np.ndarray, days_back: int) -> Optional[float]:
    if len(closes) < 2:
        return None
    last = closes[-1]
    base = _price_on_or_before(dates, closes, dates[-1] - timedelta(days=days_back))
    if base is None or base == 0:
        return None
    return float(last / base - 1.0)


def _return_ytd(dates: list[date], closes: np.ndarray) -> Optional[float]:
    if len(closes) < 2:
        return None
    base = _price_on_or_before(dates, closes, date(dates[-1].year, 1, 1))
    if base is None or base == 0:
        return None
    return float(closes[-1] / base - 1.0)


def _momentum_12_1(dates: list[date], closes: np.ndarray) -> Optional[float]:
    """12-1 momentum: return from 12 months ago to 1 month ago (skip last month)."""
    p12 = _price_on_or_before(dates, closes, dates[-1] - timedelta(days=365))
    p1 = _price_on_or_before(dates, closes, dates[-1] - timedelta(days=30))
    if not p12 or not p1:
        return None
    return float(p1 / p12 - 1.0)


_WINDOWS = [("1w", 7, "1W"), ("1m", 30, "1M"), ("3m", 91, "3M"),
            ("6m", 182, "6M"), ("1y", 365, "1Y")]


# --------------------------------------------------------------------------- #
# Builder
# --------------------------------------------------------------------------- #

def _to_dates(hist: PriceHistory) -> tuple[list[date], np.ndarray]:
    ds = [date.fromisoformat(d) for d in hist.dates]
    return ds, np.asarray(hist.closes, dtype=float)


def _aligned_returns(a: PriceHistory, b: PriceHistory) -> tuple[np.ndarray, np.ndarray]:
    """Daily returns of two series over their common trading dates."""
    bmap = dict(zip(b.dates, b.closes))
    common = [(d, c, bmap[d]) for d, c in zip(a.dates, a.closes) if d in bmap]
    if len(common) < 3:
        return np.array([]), np.array([])
    ac = np.array([c for _, c, _ in common], dtype=float)
    bc = np.array([c for _, _, c in common], dtype=float)
    return _daily_returns(ac), _daily_returns(bc)


def _rolling_beta(a: PriceHistory, b: PriceHistory, window: int = 90):
    bmap = dict(zip(b.dates, b.closes))
    common = [(d, c, bmap[d]) for d, c in zip(a.dates, a.closes) if d in bmap]
    if len(common) < window + 2:
        return [], []
    dates = [d for d, _, _ in common]  # already ISO strings
    ar = _daily_returns(np.array([c for _, c, _ in common], dtype=float))
    br = _daily_returns(np.array([c for _, _, c in common], dtype=float))
    out_dates, out_beta = [], []
    for i in range(window, len(ar) + 1):
        tr, brr = ar[i - window:i], br[i - window:i]
        cov = np.cov(tr, brr)
        beta = float(cov[0, 1] / cov[1, 1]) if cov[1, 1] > 0 else None
        out_dates.append(dates[i])
        out_beta.append(round(beta, 3) if beta is not None else None)
    return out_dates, out_beta


def _rebased(hist: PriceHistory, common_dates: list[str]) -> Optional[QuantSeries]:
    cmap = dict(zip(hist.dates, hist.closes))
    vals = [cmap.get(d) for d in common_dates]
    base = next((v for v in vals if v), None)
    if not base:
        return None
    return QuantSeries(name="rebased", dates=common_dates,
                       values=[round(v / base * 100, 2) if v else None for v in vals], unit="index=100")


def _metric(key, label, value, unit, source, as_of, formula, note=None, ndigits=4) -> QuantMetric:
    if value is not None and isinstance(value, float):
        value = round(value, ndigits)
    return QuantMetric(key=key, label=label, value=value, unit=unit,
                       source=source, as_of=as_of, formula=formula, note=note)


def build_quant(
    ticker: str, hist: PriceHistory, bench: PriceHistory,
    peer_hists: dict[str, PriceHistory], peers: list[str],
) -> Quant:
    """Pure transform: price histories -> computed Quant. Network-free."""
    src, as_of = hist.source, hist.as_of
    if not hist.ok() or len(hist.closes) < 30:
        return Quant(as_of=as_of, source=src, benchmark=BENCHMARK, peers=peers,
                     status=f"insufficient price history ({len(hist.closes)} closes)")

    dates, closes = _to_dates(hist)
    q = Quant(as_of=as_of, source=src, benchmark=BENCHMARK, peers=peers, status="ok")
    PCT, X = "%", "x"

    # ---- Returns (absolute + excess vs Nasdaq)
    bdates, bcloses = (_to_dates(bench) if bench.ok() else ([], np.array([])))
    for key, days, lbl in _WINDOWS:
        r = _return_over(dates, closes, days)
        q.scorecard.append(_metric(f"ret_{key}", f"Return {lbl}", r, PCT, src, as_of,
                                   f"close / close[{lbl} ago] - 1",
                                   note=None if r is not None else "insufficient history"))
        if bench.ok():
            br = _return_over(bdates, bcloses, days)
            ex = (r - br) if (r is not None and br is not None) else None
            q.scorecard.append(_metric(f"excess_{key}", f"Excess vs Nasdaq {lbl}", ex, PCT, src, as_of,
                                       f"ticker {lbl} return - Nasdaq-100 {lbl} return",
                                       note=None if ex is not None else "needs ticker+benchmark history"))
    q.scorecard.append(_metric("ret_ytd", "Return YTD", _return_ytd(dates, closes), PCT, src, as_of,
                               "close / prior year-end close - 1"))

    # ---- Momentum (quant factors — time-series & cross-sectional, not TA oscillators)
    mom = _momentum_12_1(dates, closes)
    q.scorecard.append(_metric("mom_12_1", "12-1 month momentum", mom, PCT, src, as_of,
                               "price[1M ago] / price[12M ago] - 1 (academic momentum factor)"))
    hi = float(np.max(closes[-_TRADING_DAYS:])) if len(closes) >= 20 else None
    lo = float(np.min(closes[-_TRADING_DAYS:])) if len(closes) >= 20 else None
    last = float(closes[-1])
    q.scorecard.append(_metric("dist_52w_high", "From 52-wk high", (last / hi - 1) if hi else None, PCT, src, as_of,
                               "close / 52-week high - 1"))
    q.scorecard.append(_metric("dist_52w_low", "From 52-wk low", (last / lo - 1) if lo else None, PCT, src, as_of,
                               "close / 52-week low - 1"))

    # ---- Risk & risk-adjusted momentum
    vol = _ann_vol(closes)
    q.scorecard.append(_metric("vol_ann", "Annualized volatility", vol, PCT, src, as_of,
                               "stdev(daily returns) * sqrt(252)"))
    ret1y = _return_over(dates, closes, 365)
    sharpe = (ret1y / vol) if (ret1y is not None and vol) else None
    q.scorecard.append(_metric("sharpe", "Return / risk (1Y)", sharpe, X, src, as_of,
                               "1Y return / annualized volatility", ndigits=2))
    ram = (mom / vol) if (mom is not None and vol) else None
    q.scorecard.append(_metric("risk_adj_mom", "Risk-adjusted momentum", ram, X, src, as_of,
                               "12-1 momentum / annualized volatility", ndigits=2))
    mdd, dd_series = _max_drawdown(closes[-_PRICE_SERIES_CAP:])
    q.scorecard.append(_metric("max_drawdown", "Max drawdown (2y)", mdd, PCT, src, as_of,
                               "min(close / running peak - 1) over ~2y"))
    if bench.ok():
        tr, br = _aligned_returns(hist, bench)
        beta = _beta(tr[-_TRADING_DAYS:], br[-_TRADING_DAYS:]) if len(tr) else None
        q.scorecard.append(_metric("beta_1y", "Beta vs Nasdaq (1y)", beta, X, src, as_of,
                                   "cov(ticker, Nasdaq daily ret) / var(Nasdaq), ~1y", ndigits=2,
                                   note=None if beta is not None else "needs overlapping history"))

    # ---- Relative strength vs peers (rank by 6-month return)
    rs_returns = {ticker: _return_over(dates, closes, 182)}
    for p in peers:
        ph = peer_hists.get(p)
        if ph and ph.ok():
            pd, pc = _to_dates(ph)
            rs_returns[p] = _return_over(pd, pc, 182)
    valid = {k: v for k, v in rs_returns.items() if v is not None}
    if len(valid) >= 2 and valid.get(ticker) is not None:
        ranked = sorted(valid, key=lambda k: valid[k], reverse=True)
        rank = ranked.index(ticker) + 1
        q.peer_rank = {"window": "6M", "rank": rank, "of": len(valid),
                       "returns": {k: round(v, 4) for k, v in valid.items()}}
        q.scorecard.append(QuantMetric(key="rs_rank", label="Rel. strength rank (6M)", value=float(rank),
                                       unit="rank", source=src, as_of=as_of,
                                       formula="rank of trailing 6M return within peer set",
                                       note=f"{rank} of {len(valid)} ({', '.join(ranked)})"))

    # ---- Chart series
    pdates = [d.isoformat() for d in dates[-_PRICE_SERIES_CAP:]]
    pcloses = closes[-_PRICE_SERIES_CAP:]
    q.series["price"] = QuantSeries(name="price", dates=pdates,
                                    values=[round(float(x), 2) for x in pcloses], unit="USD")
    sma50_series = [round(float(np.mean(closes[max(0, i - 49):i + 1])), 2) if i >= 49 else None
                    for i in range(len(closes))][-_PRICE_SERIES_CAP:]
    sma200_series = [round(float(np.mean(closes[max(0, i - 199):i + 1])), 2) if i >= 199 else None
                     for i in range(len(closes))][-_PRICE_SERIES_CAP:]
    q.series["sma50"] = QuantSeries(name="sma50", dates=pdates, values=sma50_series, unit="USD")
    q.series["sma200"] = QuantSeries(name="sma200", dates=pdates, values=sma200_series, unit="USD")
    q.series["drawdown"] = QuantSeries(name="drawdown", dates=pdates,
                                       values=[round(float(x), 4) for x in dd_series], unit="ratio")
    if bench.ok():
        rbd, rbb = _rolling_beta(hist, bench, 90)
        if rbd:
            q.series["rolling_beta"] = QuantSeries(name="rolling_beta", dates=rbd[-_OSC_SERIES_CAP:],
                                                   values=rbb[-_OSC_SERIES_CAP:], unit="x")

    # ---- Rebased cumulative return (ticker vs Nasdaq vs peers), common dates ~1y
    cutoff = (dates[-1] - timedelta(days=370)).isoformat()
    series_for_common = [hist] + ([bench] if bench.ok() else []) + [peer_hists[p] for p in peers if peer_hists.get(p) and peer_hists[p].ok()]
    date_sets = [set(d for d in s.dates if d >= cutoff) for s in series_for_common]
    common = sorted(set.intersection(*date_sets)) if date_sets and all(date_sets) else []
    if len(common) >= 30:
        rb = _rebased(hist, common)
        if rb:
            rb.name = ticker
            q.series["rebased_ticker"] = rb
        if bench.ok():
            rbn = _rebased(bench, common)
            if rbn:
                rbn.name = "Nasdaq-100"
                q.series["rebased_nasdaq"] = rbn
        for p in peers:
            ph = peer_hists.get(p)
            if ph and ph.ok():
                rbp = _rebased(ph, common)
                if rbp:
                    rbp.name = p
                    q.series[f"rebased_peer_{p}"] = rbp

    q.insights = _quant_insights(q)
    return q


def _quant_insights(q: Quant) -> list[str]:
    """Plain-English quant-momentum read, derived purely from the computed metrics
    (each insight traces to the metrics it cites — no opinions imported)."""
    by = {m.key: m for m in q.scorecard}

    def v(k):
        return by[k].value if k in by else None

    out: list[str] = []
    r1y, r6m, ex1y = v("ret_1y"), v("ret_6m"), v("excess_1y")
    if r1y is not None:
        trend = ("strong uptrend" if r1y > 0.20 else "uptrend" if r1y > 0.05
                 else "downtrend" if r1y < -0.05 else "rangebound")
        s = f"Trend: {trend} — {r1y*100:+.0f}% over 1Y"
        if ex1y is not None:
            s += f", {'beating' if ex1y > 0 else 'lagging'} the Nasdaq by {abs(ex1y)*100:.0f}pp"
        out.append(s + ".")
    if q.peer_rank:
        pr = q.peer_rank
        lead = "leads" if pr["rank"] == 1 else ("trails" if pr["rank"] == pr["of"] else "mid-pack")
        out.append(f"Relative strength: {lead} its peer set — ranks {pr['rank']} of {pr['of']} on trailing {pr['window']} return.")
    mom = v("mom_12_1")
    if mom is not None:
        out.append(f"Momentum factor (12-1): {mom*100:+.0f}% — {'positive, favors continuation' if mom > 0 else 'negative, momentum is against the name'}.")
    sharpe, vol, beta, mdd = v("sharpe"), v("vol_ann"), v("beta_1y"), v("max_drawdown")
    risk_bits = []
    if vol is not None:
        risk_bits.append(f"volatility {vol*100:.0f}%")
    if beta is not None:
        risk_bits.append(f"beta {beta:.1f}x")
    if mdd is not None:
        risk_bits.append(f"max drawdown {mdd*100:.0f}%")
    if sharpe is not None:
        qual = "attractive" if sharpe > 1 else "moderate" if sharpe > 0.5 else "weak"
        out.append(f"Risk-adjusted: return/risk of {sharpe:.2f} is {qual}"
                   + (f" ({', '.join(risk_bits)})." if risk_bits else "."))
    elif risk_bits:
        out.append("Risk profile: " + ", ".join(risk_bits) + ".")
    return out


async def build_for_ticker(ticker: str) -> tuple[Optional[Quant], str]:
    """Resolve peers -> fetch ticker + Nasdaq + peers -> compute. Never raises."""
    ticker = ticker.upper()
    try:
        meta = get_ticker_meta(ticker)
    except ValueError:
        meta = {}
    peers = [p.upper() for p in (meta.get("peers") or [])]
    try:
        async with httpx.AsyncClient() as client:
            # Primary ticker stays fresh for intraday refreshes; the shared
            # benchmark/peers tolerate a longer TTL. The daily scheduled job
            # (azure-deploy.md) refreshes everything after the close.
            hist = await get_history_cached(ticker, client=client, range_="3y", ttl_hours=2)
            bench = await get_history_cached(BENCHMARK, client=client, is_index=True, range_="3y", ttl_hours=6)
            peer_hists: dict[str, PriceHistory] = {}
            for p in peers:
                peer_hists[p] = await get_history_cached(p, client=client, range_="3y", ttl_hours=6)
    except Exception as exc:
        log.warning("quant.fetch_failed", ticker=ticker, error=str(exc))
        return None, f"failed: price fetch error ({exc})"

    if not hist.ok():
        return Quant(benchmark=BENCHMARK, peers=peers, status="failed: no price data"), "failed: no price data"
    missing = [p for p in peers if not peer_hists.get(p, PriceHistory(ticker=p)).ok()]
    if missing:
        log.warning("quant.peers_missing", ticker=ticker, missing=missing)
    if not bench.ok():
        log.warning("quant.benchmark_missing", ticker=ticker)

    try:
        q = build_quant(ticker, hist, bench, peer_hists, peers)
    except Exception as exc:
        log.warning("quant.compute_failed", ticker=ticker, error=str(exc))
        return None, f"failed: compute error ({exc})"
    note = f" (peers missing: {', '.join(missing)})" if missing else ""
    return q, q.status + note
