"""Live quotes and close repair — the "is this number actually current?" layer.

Two jobs, both about never letting a source hole pass as the present:

1. `repair_close(symbol, date)` — recover a close yfinance failed to publish. Yahoo
   sometimes prints a daily bar with open/high/low/volume but a **NaN close** (this is
   real: JSWSTEEL, 2026-07-09). Two independent fallbacks, best first:
     - Screener's official close, but ONLY when its own as-of date matches the hole. It
       is the exchange's settled close, rounded to the rupee (±0.5, ~0.04%).
     - yfinance intraday last trade for that date. Exact, but it is the last *trade*, not
       NSE's official close (a VWAP of the final 30 minutes) — for JSWSTEEL 09 Jul that is
       ₹1227.50 vs an official ₹1226, a 0.12% gap. Hence second choice.

2. `live_quote(symbol)` — what "the price right now" honestly means. During a session that
   is the last traded price with its timestamp. Outside one there is no current price, so
   it is the last completed session's official close, dated. Deliberately separate from the
   daily bars `prediction_engine` consumes: the model was trained on official closes, and
   feeding it an intraday tick would be a train/serve mismatch.
"""

from __future__ import annotations

import datetime as dt

import yfinance as yf

from data_pipeline import screener
from data_pipeline.market_calendar import (
    IST,
    is_market_open,
    last_completed_session,
    now_ist,
)

EXCHANGE_SUFFIXES = (".NS", ".BO")
# 1m history only reaches ~30 days back; coarser intervals reach further. First hit wins.
_INTRADAY_INTERVALS = ("1m", "5m", "60m")


def _intraday(symbol: str, on: dt.date, interval: str):
    """Intraday bars for `symbol` on `on`, trying NSE then BSE. Empty frame if none."""
    for suffix in EXCHANGE_SUFFIXES:
        try:
            raw = yf.Ticker(f"{symbol}{suffix}").history(
                start=on, end=on + dt.timedelta(days=1),
                interval=interval, auto_adjust=False, actions=False)
        except Exception:
            continue
        if raw is None or raw.empty:
            continue
        raw = raw[raw["Close"].notna()]
        bars = raw[[ts.date() == on for ts in raw.index]]
        if not bars.empty:
            return bars
    return None


def intraday_last_trade(symbol: str, on: dt.date) -> float | None:
    """Last traded price for `symbol` on session `on`. NOT the official close."""
    for interval in _INTRADAY_INTERVALS:
        bars = _intraday(symbol, on, interval)
        if bars is not None:
            return round(float(bars["Close"].iloc[-1]), 2)
    return None


def intraday_ohlc(symbol: str, on: dt.date) -> dict | None:
    """Rebuild open/high/low for session `on` from intraday bars.

    A holed daily bar is often degenerate as well as close-less — Yahoo's 2026-07-09 bar
    for JSWSTEEL reports open=high=low=1232.30, a fake doji that would distort ADX,
    Bollinger width and every candlestick predicate. The intraday series is intact, so the
    true range is recoverable. Returns None when no intraday data exists.
    """
    for interval in _INTRADAY_INTERVALS:
        bars = _intraday(symbol, on, interval)
        if bars is None:
            continue
        return {
            "open": round(float(bars["Open"].iloc[0]), 2),
            "high": round(float(bars["High"].max()), 2),
            "low": round(float(bars["Low"].min()), 2),
        }
    return None


def repair_close(symbol: str, on: dt.date) -> tuple[float, str] | None:
    """Recover a close the daily bar is missing. Returns (close, source) or None.

    `source` is recorded on the row so a repaired close is never mistaken for an official
    one. Screener is only trusted for the exact session it says the price belongs to.
    """
    q = screener.quote(symbol)
    if q and q.is_close and q.as_of == on and q.price:
        return q.price, "screener_close"

    ltp = intraday_last_trade(symbol, on)
    if ltp is not None:
        return ltp, "intraday_ltp"
    return None


def cross_check_close(symbol: str, on: dt.date, close: float,
                      tolerance_pct: float = 0.5) -> dict | None:
    """Compare our close against Screener's for the same session (an independent source).

    Returns None when there is nothing to compare (Screener has a different session, or no
    quote). Otherwise a dict carrying both numbers and whether they agree — the caller
    surfaces a disagreement rather than silently asserting one of them.
    """
    q = screener.quote(symbol)
    if not (q and q.is_close and q.as_of == on and q.price):
        return None
    diff_pct = abs(close - q.price) / q.price * 100
    return {
        "our_close": close,
        "screener_close": q.price,
        "diff_pct": round(diff_pct, 3),
        "agree": diff_pct <= tolerance_pct,
        # Screener rounds the header price to the rupee, so tiny diffs are expected.
        "note": "Screener rounds to the nearest rupee (~0.04% on a ₹1,200 stock)",
    }


def live_quote(symbol: str) -> dict:
    """The honest 'price right now' for `symbol`.

    Market open  -> last traded price + its timestamp (`is_live: true`).
    Market shut  -> the last completed session's official close + its date, preferring
                    Screener (the exchange's settled close) over the daily bar.
    """
    now = now_ist()
    if is_market_open(now):
        bars = _intraday(symbol, now.date(), "1m")
        if bars is None:
            bars = _intraday(symbol, now.date(), "5m")
        if bars is not None:
            ts = bars.index[-1]
            return {
                "symbol": symbol,
                "price": round(float(bars["Close"].iloc[-1]), 2),
                "currency": "INR",
                "is_live": True,
                "as_of": ts.astimezone(IST).isoformat(),
                "source": "yfinance_intraday",
                "note": "Last traded price during an open session, not a settled close.",
            }

    session = last_completed_session(now)
    q = screener.quote(symbol)
    if q and q.is_close and q.as_of == session and q.price:
        return {
            "symbol": symbol, "price": q.price, "currency": "INR", "is_live": False,
            "as_of": session.isoformat(), "source": "screener_close",
            "note": "Market is closed. This is the official close, rounded to the rupee.",
        }
    return {
        "symbol": symbol, "price": None, "currency": "INR", "is_live": False,
        "as_of": session.isoformat(), "source": None,
        "error": f"no quote available for the {session.isoformat()} session",
    }
