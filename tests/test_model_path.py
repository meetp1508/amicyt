"""Regression tests for the model path (BUGS.md C3, M3, M4, M5).

C3 is the headline: a stale Nifty frame used to NaN out every market feature on the newest row,
and predict() rejects any row with a NaN feature — so on a long-running server every band silently
became "insufficient history for a reliable view". These tests pin that shut.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from db.client import PAGE_SIZE, select_all
from prediction_engine import infer
from prediction_engine.features import FEATURE_COLUMNS, compute_features, market_features


def _stock(n: int = 400, seed: int = 0) -> pd.DataFrame:
    days = pd.bdate_range("2024-01-01", periods=n)
    px = 100 + np.cumsum(np.random.default_rng(seed).normal(0, 1, n))
    return pd.DataFrame({"date": [d.date() for d in days], "open": px, "high": px + 1,
                         "low": px - 1, "close": px, "volume": 1000})


def _nifty(dates, scale: float = 200.0) -> pd.DataFrame:
    px = 100 + np.cumsum(np.random.default_rng(7).normal(0, 1, len(dates)))
    return market_features(pd.DataFrame({"date": dates, "close": px * scale}))


# --------------------------------------------------------------------------- C3
@pytest.mark.parametrize("lag", [1, 2, 5])
def test_a_lagging_market_frame_no_longer_nans_the_prediction(lag):
    """The exact failure from BUGS.md C3, at 1 / 2 / 5 sessions of lag."""
    stock = _stock()
    market = _nifty(list(stock["date"])[:-lag])          # market frame ends `lag` sessions early

    row = compute_features(stock, market)[FEATURE_COLUMNS].iloc[-1]

    assert not row.isna().any(), (
        f"market frame {lag} session(s) behind still NaNs: "
        f"{[c for c in FEATURE_COLUMNS if pd.isna(row[c])]}")


def test_ffill_carries_the_last_market_observation_not_a_future_one():
    """No lookahead: the filled value must equal the LAST OBSERVED market row, never a later one."""
    stock = _stock()
    dates = list(stock["date"])
    full = _nifty(dates)
    lagged = full[full["date"] <= dates[-3]]

    filled = compute_features(stock, lagged).iloc[-1]
    last_seen = full[full["date"] == dates[-3]].iloc[0]

    assert filled["mkt_trend_50"] == pytest.approx(last_seen["mkt_trend_50"])
    assert filled["mkt_ret_20d"] == pytest.approx(last_seen["mkt_ret_20d"])


def test_market_cache_refreshes_when_a_new_session_settles(monkeypatch):
    """It used to be @lru_cache(maxsize=1) — one fetch per PROCESS, i.e. never refreshed."""
    calls = {"n": 0}
    dates = list(_stock()["date"])

    def fake_frame():
        calls["n"] += 1
        return _nifty(dates)

    monkeypatch.setattr(infer, "market_features", lambda _m: fake_frame())
    monkeypatch.setattr("yfinance.Ticker", lambda _t: type("T", (), {
        "history": staticmethod(lambda **_k: pd.DataFrame(
            {"Close": [1.0] * len(dates)}, index=pd.to_datetime(dates)))})())

    session = {"d": dt.date(2026, 7, 10)}
    monkeypatch.setattr(infer, "last_completed_session", lambda: session["d"])
    infer._cache["market"] = {}

    infer._market_feats()
    infer._market_feats()
    assert calls["n"] == 1, "should be cached within a session"

    session["d"] = dt.date(2026, 7, 11)          # a new close settles
    infer._market_feats()
    assert calls["n"] == 2, "must refetch once a new session settles"


# --------------------------------------------------------------------------- M3
def test_stale_cache_triggers_a_refetch(monkeypatch):
    """_load_ohlcv only ever ingested when the instrument row was ABSENT (BUGS.md M3)."""
    refetched = []
    monkeypatch.setattr(infer, "get_instrument_id", lambda _s: 7)
    monkeypatch.setattr(infer, "ingest_symbol", lambda s: refetched.append(s))
    monkeypatch.setattr(infer, "last_completed_session", lambda: dt.date(2026, 7, 10))

    class _SB:
        def table(self, _n):
            return self

        def select(self, *_a, **_k):
            return self

        def eq(self, *_a):
            return self

        def order(self, *_a, **_k):
            return self

        def limit(self, _n):
            return self

        def execute(self):
            return type("R", (), {"data": [{"date": "2026-06-15"}]})()   # three weeks stale

    monkeypatch.setattr(infer, "get_supabase", lambda: _SB())
    infer._refresh_if_stale("INFY", 7)
    assert refetched == ["INFY"], "a stale cache must be re-ingested"


def test_a_current_cache_is_not_refetched(monkeypatch):
    refetched = []
    monkeypatch.setattr(infer, "ingest_symbol", lambda s: refetched.append(s))
    monkeypatch.setattr(infer, "last_completed_session", lambda: dt.date(2026, 7, 10))

    class _SB:
        def table(self, _n):
            return self

        def select(self, *_a, **_k):
            return self

        def eq(self, *_a):
            return self

        def order(self, *_a, **_k):
            return self

        def limit(self, _n):
            return self

        def execute(self):
            return type("R", (), {"data": [{"date": "2026-07-10"}]})()   # current

    monkeypatch.setattr(infer, "get_supabase", lambda: _SB())
    infer._refresh_if_stale("INFY", 7)
    assert refetched == [], "a current cache must not hit the network"


class _StaleSB:
    """A price_history whose newest cached candle is older than the last completed session."""

    def table(self, _n):
        return self

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a):
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, _n):
        return self

    def execute(self):
        return type("R", (), {"data": [{"date": "2026-06-01"}]})()


@pytest.mark.parametrize("symbol,ticker,kind", [
    ("NIFTY_BANK", "^NSEBANK", "sector_index"),   # master-plan-v3
    ("NIFTY50", "^NSEI", "market_index"),         # master-plan-v4
    ("INDIAVIX", "^INDIAVIX", "market_index"),
])
def test_a_stale_index_refreshes_by_its_yfinance_ticker(monkeypatch, symbol, ticker, kind):
    """`NIFTY_BANK.NS` / `NIFTY50.NS` do not exist — ingest_symbol would find nothing and freeze
    the index forever. Every index type must route through its registry's raw yfinance ticker."""
    calls = {}
    monkeypatch.setattr(infer, "ingest_symbol", lambda s: calls.setdefault("symbol", s))
    monkeypatch.setattr(infer, "ingest_index",
                        lambda s, t, instrument_type=None:
                        calls.setdefault("index", (s, t, instrument_type)))
    monkeypatch.setattr(infer, "last_completed_session", lambda: dt.date(2026, 7, 10))
    monkeypatch.setattr(infer, "get_supabase", lambda: _StaleSB())

    infer._refresh_if_stale(symbol, 42)

    assert "symbol" not in calls, f"{symbol} must not be fetched as {symbol}.NS"
    assert calls["index"] == (symbol, ticker, kind)


# --------------------------------------------------------------------------- M4
def test_select_all_pages_past_the_1000_row_cap(fake_supabase):
    """PostgREST truncates at 1000 rows and says nothing about it (BUGS.md M4)."""
    rows = [{"id": i, "date": f"d{i:05d}", "close": float(i)} for i in range(2500)]
    fake_supabase.store["price_history"] = rows

    capped = (fake_supabase.table("price_history").select("date,close")
              .execute().data)
    assert len(capped) == PAGE_SIZE, "the fake must reproduce the real cap"

    whole = select_all(fake_supabase.table("price_history").select("date,close"))
    assert len(whole) == 2500
    assert whole[-1]["date"] == "d02499", "the NEWEST rows are the ones that were being dropped"


def test_select_all_handles_an_exact_multiple_of_the_page_size(fake_supabase):
    fake_supabase.store["t"] = [{"id": i} for i in range(PAGE_SIZE)]
    assert len(select_all(fake_supabase.table("t").select("id"))) == PAGE_SIZE


def test_select_all_handles_an_empty_table(fake_supabase):
    fake_supabase.store["t"] = []
    assert select_all(fake_supabase.table("t").select("id")) == []
