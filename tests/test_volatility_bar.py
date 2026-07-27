"""master-plan-v6 §5 — the volatility experiment, and the discipline around its REJECT verdict.

Volatility was measured against a pre-registered bar (beat the persistence baseline on ≥3/4 AUC
folds AND on ECE, at BOTH horizons) and it did NOT clear it: 5d passed cleanly, 6m failed on
calibration. Unlike the five direction rejections this is a STRONG real signal — which makes the
temptation to ship it (or to quietly re-scope the bar to "5d only" after the fact) exactly the
goalpost-move the §5 ground rule forbids.

So these tests guard three things:
  * the pre-registered bar constants are not silently weakened;
  * the verdict logic still returns REJECT on the measured numbers;
  * volatility is NOT wired into anything shipped — no artifact key, no tool, no live band — and the
    label never leaks into the direction model's features.
No training and no network: the harness is exercised on tiny synthetic frames.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from prediction_engine import volatility as vol


# --------------------------------------------------------------------------- the bar itself
def test_the_pre_registered_bar_is_not_silently_weakened():
    """If someone lowers the bar to make volatility pass, this fails — the whole point of §5."""
    assert vol.BAR_MIN_FOLDS_WON == 3, "≥3 of 4 folds was the pre-registered AUC bar"
    assert vol.BAR_REQUIRE_ECE_IMPROVEMENT is True, "ECE improvement was required, not optional"
    assert vol.WF_FOLDS == 4


def test_the_verdict_logic_rejects_the_measured_result():
    """The actual 2026-07-23 numbers: both horizons win 4/4 on AUC, but 6m ECE got WORSE. The bar
    requires ECE improvement at BOTH horizons, so the honest verdict is REJECT."""
    measured = {
        "5d": {"folds": 4, "auc_wins": 4, "mean_dece": -0.0079},
        "6m": {"folds": 4, "auc_wins": 4, "mean_dece": +0.0066},   # calibration got worse
    }
    assert vol.passes_bar(measured) is False


def test_a_clean_pass_would_have_shipped():
    """Sanity that the gate isn't stuck on False — an all-pass result would return True."""
    clean = {"5d": {"folds": 4, "auc_wins": 4, "mean_dece": -0.01},
             "6m": {"folds": 4, "auc_wins": 3, "mean_dece": -0.02}}
    assert vol.passes_bar(clean) is True


def test_a_tie_or_partial_pass_is_not_a_pass():
    # 6m wins only 2/4 AUC folds → fail (a majority-of-folds bar, not a mean).
    assert vol.passes_bar({"5d": {"folds": 4, "auc_wins": 4, "mean_dece": -0.01},
                           "6m": {"folds": 4, "auc_wins": 2, "mean_dece": -0.01}}) is False
    # a horizon with no scorable folds is never a pass.
    assert vol.passes_bar({"5d": {"folds": 0}, "6m": {"folds": 4, "auc_wins": 4,
                                                      "mean_dece": -0.01}}) is False
    assert vol.passes_bar({}) is False


# --------------------------------------------------------------------------- not shipped
def test_volatility_is_not_wired_into_the_shipped_model():
    """REJECTED means REJECTED: no vol_horizons key rides in model.pkl."""
    from prediction_engine.infer import _load_model
    assert "vol_horizons" not in _load_model(), "a rejected model must not ship in the artifact"


def test_no_volatility_tool_is_registered():
    from orchestrator.tools import ACTIVE_REGISTRY
    assert "get_risk_profile" not in ACTIVE_REGISTRY
    assert not any("vol" in name.lower() for name in ACTIVE_REGISTRY)


def test_get_prediction_ships_no_volatility_band():
    """The direction payload must not carry a volatility band while the model is unshipped."""
    import inspect

    from prediction_engine import infer
    src = inspect.getsource(infer.predict)
    assert "volatility_outlook" not in src, "no live volatility band until a future pre-registered pass"


def test_the_vol_label_never_leaks_into_the_direction_features():
    """A forward-vol label in FEATURE_COLUMNS would be lookahead in the DIRECTION model."""
    from prediction_engine.features import FEATURE_COLUMNS
    assert not any(c.startswith("label_vol") or c == "vol_persist" for c in FEATURE_COLUMNS)


# --------------------------------------------------------------------------- labeling correctness
def test_forward_labels_use_only_the_future_and_never_leak_backward():
    """The clean causal guarantee: a volatility spike inside day t's FORWARD window (t+1..t+h) can
    flip t's label; the SAME spike far beyond that window must leave t's label untouched. If a
    future spike changed a distant earlier label, forward information would be leaking backward —
    the exact bug that makes a model look prescient in backtest and useless live."""
    rng = np.random.default_rng(3)
    ret = rng.normal(0, 0.005, 300)                                  # steady low-vol returns
    close = 100 * np.exp(np.cumsum(ret))
    raw = pd.DataFrame({"symbol": "X", "date": pd.date_range("2020-01-01", periods=300).date,
                        "close": close})
    before = vol.add_vol_labels(raw)["label_vol_5d"]

    # Insert one large jump at index 200 (a single spiky return there).
    spiked = close.copy()
    spiked[200:] *= 1.15                                             # a +15% jump at day 200
    raw2 = raw.assign(close=spiked)
    after = vol.add_vol_labels(raw2)["label_vol_5d"]

    # Day 197's forward window is 198..202 — it CONTAINS 200, so its label may move to elevated.
    assert after.iloc[197] == 1.0
    # Day 100 is nowhere near the spike (forward 101..105, trailing 41..100) — it must be UNCHANGED.
    assert before.iloc[100] == after.iloc[100]
    # And no peeking past the end: the last h rows have no forward window → NaN.
    assert np.isnan(before.iloc[-1])


def test_the_persistence_baseline_is_a_single_ratio_feature():
    raw = pd.DataFrame({"symbol": "X", "date": pd.date_range("2020-01-01", periods=200).date,
                        "close": 100 + np.cumsum(np.random.default_rng(2).normal(0, 1, 200))})
    out = vol.add_vol_labels(raw)
    assert "vol_persist" in out.columns
    # It's trail-10 / trail-60, so a settled series sits around 1.0 and is finite where defined.
    v = out["vol_persist"].dropna()
    assert (v > 0).all() and v.median() == pytest.approx(1.0, abs=0.6)


def test_labels_are_reasonably_balanced_not_degenerate():
    """A target that is ~all-0 or ~all-1 can't be learned OR calibrated — assert the 1.2× threshold
    keeps both classes present, which is why 1.2 (not 1.0) was chosen."""
    rng = np.random.default_rng(7)
    close = 100 + np.cumsum(rng.normal(0, 1, 3000))
    raw = pd.DataFrame({"symbol": "X", "date": pd.date_range("2015-01-01", periods=3000).date,
                        "close": close})
    out = vol.add_vol_labels(raw)
    for h in vol.VOL_HORIZONS:
        rate = out[f"label_vol_{h}"].dropna().mean()
        assert 0.1 < rate < 0.6, f"{h} elevated rate {rate:.2f} is degenerate"
