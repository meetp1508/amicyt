"""master-plan-v5 Step 4 — the liquidity caveat, a SECOND data-quality dimension.

v3's gate refuses a band when there isn't enough HISTORY. This one is orthogonal: a stock can have
ten years of candles and still be too thinly traded for its technicals to mean much. So it does NOT
refuse the band — it attaches a caveat (`liquidity.thin`) the model must relay. Turnover
(close x volume), not share count, because a ₹50 stock and a ₹5,000 stock aren't comparable by
shares.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd

from prediction_engine import infer


def _flat(sessions: int, close: float, volume: float) -> pd.DataFrame:
    """A flat series at a fixed close + constant volume — turnover is exactly close*volume."""
    return pd.DataFrame({
        "date": [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(sessions)],
        "open": close, "high": close, "low": close, "close": float(close),
        "volume": float(volume),
    })


def test_turnover_is_rupees_traded_in_crore():
    """median_daily_turnover_cr == median(close*volume) / 1e7, checkable to the paisa."""
    liq = infer._liquidity(_flat(60, close=250.0, volume=4e5))     # 250*4e5 = 1e8 ₹ = 10 cr
    assert liq["median_daily_turnover_cr"] == 10.0
    assert liq["read"] == "adequate"
    assert liq["thin"] is False


def test_thin_stock_is_flagged():
    liq = infer._liquidity(_flat(60, close=100.0, volume=5e4))     # 100*5e4 = 5e6 ₹ = 0.5 cr
    assert liq["median_daily_turnover_cr"] == 0.5
    assert liq["thin"] is True
    assert liq["read"] == "very thin"


def test_moderate_band_is_not_flagged_thin():
    liq = infer._liquidity(_flat(60, close=100.0, volume=3e5))     # 3e7 ₹ = 3 cr (1 < 3 < 5)
    assert liq["thin"] is False
    assert liq["read"] == "moderate"


def test_absent_when_no_volume_to_summarise():
    assert infer._liquidity(_flat(15, close=100.0, volume=1e6)) is None   # < 20 sessions
    no_vol = _flat(60, close=100.0, volume=0.0)
    assert infer._liquidity(no_vol) is None                              # every turnover is zero


def test_a_thin_stock_with_full_history_STILL_gets_a_band_plus_caveat(monkeypatch):
    """The whole point of Step 4: history is fine, liquidity is not — band AND caveat, not refusal."""
    n = 300
    df = _flat(n, close=100.0, volume=5e4)                # 0.5 cr/day — thin, but 300 sessions
    df["date"] = pd.date_range("2024-01-01", periods=n, freq="D").date

    class _Likely:
        def predict_proba(self, X):
            return np.array([[0.30, 0.70]])               # a real directional band, not even-chance

    monkeypatch.setattr(infer, "_load_ohlcv", lambda s: df)
    monkeypatch.setattr(infer, "_load_model", lambda: {
        "version": "test", "features": ["rsi_14"], "horizons": {"6m": _Likely()}})
    monkeypatch.setattr(infer, "compute_features",
                        lambda *a, **k: pd.DataFrame({"rsi_14": [50.0] * n}))
    monkeypatch.setattr(infer, "_market_feats", lambda: None)      # hermetic: no DB / yfinance
    monkeypatch.setattr(infer, "_vix_feats", lambda: None)
    monkeypatch.setattr(infer, "get_instrument_id", lambda s: None)
    monkeypatch.setattr(infer, "_market_relative", lambda f: {})
    monkeypatch.setattr(infer, "_vix_regime", lambda: None)
    monkeypatch.setattr(infer, "_market_regime", lambda: None)
    monkeypatch.setattr(infer, "_symbol_sector", lambda s: None)

    out = infer.predict("THINCO", horizon="6m")

    assert out["band"] == "Likely"                        # history is sufficient — band is NOT refused
    assert "status" not in out                            # not the insufficient_history path
    assert out["liquidity"]["thin"] is True               # but the caveat rides along
    assert out["liquidity"]["median_daily_turnover_cr"] == 0.5
