"""master-plan-v4 "Accuracy 2" + "Honest handling of brand-new listings".

A band computed on three weeks of candles looks exactly as confident as one computed on ten years
of them. That is the whole danger, so a too-new symbol must get NO band — and must still get a
useful answer from the tools that need no history.

The gate is also the reason MIN_SESSIONS is what it is: it used to be 210, which let symbols with
210-252 sessions past the length check only to trip the NaN check a few lines later. Same refusal,
worse information. The real requirement comes from mom_12_1.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from prediction_engine import features, infer


def _ohlcv(sessions: int) -> pd.DataFrame:
    """A synthetic but well-formed daily series — the shape _load_ohlcv returns."""
    rng = np.random.default_rng(0)
    start = dt.date(2024, 1, 1)
    close = 100 + np.cumsum(rng.normal(0, 1, sessions))
    return pd.DataFrame({
        "date": [start + dt.timedelta(days=i) for i in range(sessions)],
        "open": close, "high": close + 1, "low": close - 1, "close": close,
        "volume": rng.integers(1e5, 1e6, sessions).astype(float),
    })


def test_min_sessions_covers_the_longest_lookback_feature():
    """mom_12_1 = close.shift(21) / close.shift(252) — 253 sessions before it is real.

    If someone lowers MIN_SESSIONS below that, thin-history symbols go back to failing via the
    opaque NaN door instead of being named as too new.
    """
    assert infer.MIN_SESSIONS >= 253
    assert "mom_12_1" in features.FEATURE_COLUMNS


@pytest.mark.parametrize("sessions", [15, 120, infer.MIN_SESSIONS - 1])
def test_a_new_listing_gets_no_band(monkeypatch, sessions):
    df = _ohlcv(sessions)
    monkeypatch.setattr(infer, "_load_ohlcv", lambda s: df)

    out = infer.predict("NEWIPO", horizon="6m")

    assert out["status"] == "insufficient_history"
    assert "band" not in out, "a too-new stock must never be handed a band"
    assert "direction" not in out
    assert out["sessions"] == sessions
    assert out["sessions_needed"] == infer.MIN_SESSIONS
    assert "recently" in out["reason"]


def test_the_honest_refusal_still_carries_real_facts(monkeypatch):
    """Refusing the band is not the same as going silent — the price is still a fact."""
    df = _ohlcv(40)
    monkeypatch.setattr(infer, "_load_ohlcv", lambda s: df)

    out = infer.predict("NEWIPO", horizon="6m")

    assert out["indicators"]["price"] == round(float(df["close"].iloc[-1]), 2)
    # 40 sessions: an RSI(14) is real, a 200-day MA cannot be — null, not a fabricated number
    assert out["indicators"]["rsi_14"] is not None
    assert out["indicators"]["ma_200"] is None
    assert out["indicators"]["above_ma_200"] is None
    # and it points the analyst at the tools that don't need history
    assert "fundamentals" in out["note"] and "news" in out["note"]


def test_a_thin_symbol_is_excluded_from_the_nightly_scan():
    """scan_one must not rank a stock it cannot honestly score."""
    model = {"horizons": {"6m": None}, "features": features.FEATURE_COLUMNS}
    thin = _ohlcv(infer.MIN_SESSIONS - 1)
    assert infer.scan_one(thin, pd.DataFrame(), model) is None
    assert infer.scan_one(None, pd.DataFrame(), model) is None
