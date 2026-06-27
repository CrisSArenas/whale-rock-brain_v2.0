"""Daily price history — keyless, best-effort, never raises into a refresh.

**Primary: Yahoo Finance chart API** (``query1/2.finance.yahoo.com/v8/finance/chart``).
It is keyless, returns split/dividend-adjusted closes plus the current price, and
works reliably for US equities and the Nasdaq-100 (``^NDX``).

Fallbacks (documented tradeoff in DESIGN.md):
* **stooq** CSV — keyless and clean, but currently serves a JavaScript bot
  challenge from some egress IPs (incl. cloud), so it is a secondary attempt.
* **yfinance** — optional, lazy-imported, only used if installed.

Adjusted close is used for the series (correct for returns/momentum); the current
price for multiples comes from the chart ``meta.regularMarketPrice`` (else the
last raw close).
"""
from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass, field
from io import StringIO
from typing import Optional

import httpx

from .config import DATA_DIR
from .observability import log

_PRICE_CACHE_DIR = DATA_DIR / "price_cache"


_YAHOO_HOSTS = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) WhaleRockBrain/0.2"
STOOQ_CSV = "https://stooq.com/q/d/l/?s={symbol}&i=d"


@dataclass
class PriceHistory:
    ticker: str
    dates: list[str] = field(default_factory=list)     # ISO dates, ascending
    closes: list[float] = field(default_factory=list)  # adjusted closes
    source: str = ""                                    # "yahoo" / "stooq" / "yfinance" / ""
    currency: Optional[str] = None
    as_of: Optional[str] = None                         # last close date
    last_price: Optional[float] = None                  # current price for multiples

    def ok(self) -> bool:
        return bool(self.closes)


def _yahoo_symbol(ticker: str, is_index: bool) -> str:
    t = ticker.strip().upper()
    if is_index or t.startswith("^"):
        return t if t.startswith("^") else f"^{t}"
    return t


async def _fetch_yahoo(client: httpx.AsyncClient, ticker: str, is_index: bool, range_: str) -> Optional[PriceHistory]:
    from urllib.parse import quote
    sym = _yahoo_symbol(ticker, is_index)
    path = f"/v8/finance/chart/{quote(sym)}?range={range_}&interval=1d&includeAdjustedClose=true"
    for host in _YAHOO_HOSTS:
        try:
            r = await client.get(f"https://{host}{path}", timeout=20.0, headers={"User-Agent": _UA})
            if r.status_code != 200:
                continue
            result = r.json().get("chart", {}).get("result")
            if not result:
                continue
            res = result[0]
            ts = res.get("timestamp") or []
            quote_block = (res.get("indicators", {}).get("quote") or [{}])[0]
            adj_block = (res.get("indicators", {}).get("adjclose") or [{}])
            adj = adj_block[0].get("adjclose") if adj_block else None
            closes_raw = quote_block.get("close") or []
            import datetime as _dt
            dates: list[str] = []
            closes: list[float] = []
            for i, t in enumerate(ts):
                c = None
                if adj and i < len(adj) and adj[i] is not None:
                    c = adj[i]
                elif i < len(closes_raw) and closes_raw[i] is not None:
                    c = closes_raw[i]
                if c is None:
                    continue
                dates.append(_dt.datetime.utcfromtimestamp(t).date().isoformat())
                closes.append(float(c))
            if not closes:
                continue
            meta = res.get("meta", {})
            return PriceHistory(
                ticker=ticker, dates=dates, closes=closes, source="yahoo",
                currency=meta.get("currency"), as_of=dates[-1],
                last_price=float(meta.get("regularMarketPrice") or closes[-1]),
            )
        except Exception as exc:
            log.warning("prices.yahoo_failed", ticker=ticker, host=host, error=str(exc))
            continue
    return None


def _parse_stooq_csv(text: str) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for row in csv.DictReader(StringIO(text)):
        d = row.get("Date") or row.get("date")
        c = row.get("Close") or row.get("close")
        if not d or c in (None, "", "N/D"):
            continue
        try:
            out.append((d, float(c)))
        except ValueError:
            continue
    out.sort(key=lambda x: x[0])
    return out


async def _fetch_stooq(client: httpx.AsyncClient, ticker: str, is_index: bool) -> Optional[PriceHistory]:
    t = ticker.strip().lower()
    symbol = t if (is_index or t.startswith("^")) else f"{t}.us"
    try:
        r = await client.get(STOOQ_CSV.format(symbol=symbol), timeout=20.0, headers={"User-Agent": _UA})
        if r.status_code != 200 or not r.text or r.text.lstrip().startswith("<"):
            return None
        rows = _parse_stooq_csv(r.text)
        if not rows:
            return None
        return PriceHistory(
            ticker=ticker, dates=[d for d, _ in rows], closes=[c for _, c in rows],
            source="stooq", as_of=rows[-1][0], last_price=rows[-1][1],
        )
    except Exception as exc:
        log.warning("prices.stooq_failed", ticker=ticker, error=str(exc))
        return None


async def _fetch_yfinance(ticker: str) -> Optional[PriceHistory]:
    try:
        import yfinance as yf  # type: ignore
    except Exception:
        return None
    try:
        hist = yf.Ticker(ticker).history(period="max", interval="1d", auto_adjust=True)
        dates, closes = [], []
        for idx, row in hist.iterrows():
            try:
                dates.append(idx.date().isoformat())
                closes.append(float(row["Close"]))
            except Exception:
                continue
        if not closes:
            return None
        return PriceHistory(ticker=ticker, dates=dates, closes=closes, source="yfinance",
                            as_of=dates[-1], last_price=closes[-1])
    except Exception:
        return None


async def get_history(
    ticker: str, client: Optional[httpx.AsyncClient] = None,
    is_index: bool = False, range_: str = "10y",
) -> PriceHistory:
    """Yahoo -> stooq -> yfinance, in order. Always returns a PriceHistory
    (empty ``closes`` if every source failed)."""
    own = client is None
    if own:
        client = httpx.AsyncClient()
    try:
        hist = await _fetch_yahoo(client, ticker, is_index, range_)
        if hist and hist.ok():
            return hist
        hist = await _fetch_stooq(client, ticker, is_index)
        if hist and hist.ok():
            return hist
        if not is_index:
            hist = await _fetch_yfinance(ticker)
            if hist and hist.ok():
                return hist
        log.warning("prices.no_data", ticker=ticker)
        return PriceHistory(ticker=ticker)
    finally:
        if own:
            await client.aclose()


def _cache_key(ticker: str) -> str:
    return ticker.strip().upper().replace("^", "_IDX_")


async def get_history_cached(
    ticker: str, client: Optional[httpx.AsyncClient] = None,
    is_index: bool = False, range_: str = "10y", ttl_hours: float = 12.0,
) -> PriceHistory:
    """``get_history`` with a small on-disk cache so the benchmark and shared
    peers aren't re-pulled on every refresh. Cache is keyed by ticker; stale or
    missing entries are refetched. Failures fall through to a live fetch."""
    path = _PRICE_CACHE_DIR / f"{_cache_key(ticker)}.json"
    try:
        if path.exists() and (time.time() - path.stat().st_mtime) < ttl_hours * 3600:
            d = json.loads(path.read_text(encoding="utf-8"))
            if d.get("closes"):
                return PriceHistory(
                    ticker=ticker, dates=d["dates"], closes=d["closes"],
                    source=d.get("source", ""), currency=d.get("currency"),
                    as_of=d.get("as_of"), last_price=d.get("last_price"),
                )
    except Exception:
        pass
    hist = await get_history(ticker, client=client, is_index=is_index, range_=range_)
    if hist.ok():
        try:
            _PRICE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "dates": hist.dates, "closes": hist.closes, "source": hist.source,
                "currency": hist.currency, "as_of": hist.as_of, "last_price": hist.last_price,
            }), encoding="utf-8")
        except Exception:
            pass
    return hist
