"""master-plan-v4 "Accuracy 4", the calibrate half — the candidate that LOST, and its plumbing.

Per-regime calibration was built, measured (`train.py --calibrate`, 2026-07-14) and REJECTED: worse
at both horizons on both metrics (5d 1/4 folds, 6m 2/4; ECE and Brier both up). It is the fourth
candidate to fail this bar, after sector-relative momentum, candlesticks and India VIX.

So these tests guard two different things, and both matter:

  1. THE RULE. The consumer path (`infer._calibrator_for`) is wired even though nothing ships
     through it, for the reason `_vix_feats` is wired for a model that doesn't read VIX: if someone
     flips REGIME_CALIBRATED_HORIZONS on a future dataset, model.pkl would carry calibrators that
     inference silently ignored, and the shipped bands would not be the bands that were measured.
     These tests prove the switch really works — and that it is currently OFF.

  2. THE FALLBACK. A band must never depend on a regime lookup succeeding. Missing key, unseeded
     DB, network-dark session, 'unknown' regime, a regime with no calibrator of its own — every one
     of them must land on the pooled calibrator, silently and correctly.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from prediction_engine import calibration, infer, train
from prediction_engine.regime import BEAR, BULL, SIDEWAYS


# --------------------------------------------------------------- the decision, encoded
def test_per_regime_calibration_is_not_shipped():
    """It lost. If this flips, someone re-measured — the numbers must be in train.py and CLAUDE.md.

    Deliberately strict: this is the fourth candidate to fail, and the pull to "just fix" the 17pp
    bull miscalibration by conditioning on regime is strong precisely because the defect is real.
    A real defect is not evidence that a given fix works.
    """
    assert train.REGIME_CALIBRATED_HORIZONS == set(), (
        "per-regime calibration was measured WORSE at both horizons (train.py). Shipping it needs "
        "a fresh cross-fold win from `--calibrate`, not a plausible argument.")

    model = infer._load_model()
    assert "horizons_by_regime" not in model, \
        "the shipped model.pkl must carry no per-regime calibrators"


def test_a_model_with_no_per_regime_calibrators_uses_the_pooled_one():
    """Backwards compatibility: today's model.pkl, and every one before it, has no such key."""
    pooled = object()
    model = {"horizons": {"6m": pooled}}
    assert infer._calibrator_for(model, "6m") is pooled


# --------------------------------------------------------------- the fallback, exhaustively
@pytest.mark.parametrize("regime_now", [
    None,                    # no Nifty cached at all (unseeded DB) / the lookup threw
    {},                      # a frame with no regime key
    {"regime": "unknown"},   # under 200 Nifty sessions — no 200-DMA, so no honest label
    {"regime": BEAR},        # a real regime that never earned its own calibrator
])
def test_every_doubt_falls_back_to_pooled(monkeypatch, regime_now):
    """A regime lookup failing must never take a band down, and must never pick the wrong model."""
    monkeypatch.setattr(infer, "_market_regime", lambda: regime_now)

    pooled, bull_cal = object(), object()
    model = {"horizons": {"6m": pooled}, "horizons_by_regime": {"6m": {BULL: bull_cal}}}

    assert infer._calibrator_for(model, "6m") is pooled


def test_the_switch_actually_works_when_a_regime_has_a_calibrator(monkeypatch):
    """The other half of the trap: if it DID ship, inference must really use it."""
    monkeypatch.setattr(infer, "_market_regime", lambda: {"regime": BULL})

    pooled, bull_cal = object(), object()
    model = {"horizons": {"6m": pooled}, "horizons_by_regime": {"6m": {BULL: bull_cal}}}

    assert infer._calibrator_for(model, "6m") is bull_cal


def test_a_horizon_without_calibrators_is_unaffected(monkeypatch):
    """Per-horizon, like ENSEMBLE_HORIZONS: 6m could ship them while 5d does not."""
    monkeypatch.setattr(infer, "_market_regime", lambda: {"regime": BULL})

    pooled_5d, pooled_6m, bull_cal = object(), object(), object()
    model = {"horizons": {"5d": pooled_5d, "6m": pooled_6m},
             "horizons_by_regime": {"6m": {BULL: bull_cal}}}

    assert infer._calibrator_for(model, "5d") is pooled_5d
    assert infer._calibrator_for(model, "6m") is bull_cal


# --------------------------------------------------------------- the thin-slice guard
def _slice(n_rows: int, n_dates: int, one_sided: bool = False) -> pd.DataFrame:
    dates = pd.date_range("2020-01-01", periods=n_dates, freq="D").date
    return pd.DataFrame({
        "date": [dates[i % n_dates] for i in range(n_rows)],
        "y": np.zeros(n_rows) if one_sided else np.arange(n_rows) % 2,
    })


def test_a_regime_needs_enough_distinct_SESSIONS_not_just_rows():
    """The trap this guard exists for. A regime is a MARKET-WIDE label: 500 stocks share one date,
    so 40,000 rows over 60 sessions is 60 independent observations wearing 40,000 hats. Isotonic
    fitted on that is noise with a probability's manners."""
    fat_but_shallow = _slice(n_rows=40_000, n_dates=10)       # plenty of rows, 10 sessions
    assert not calibration.eligible(fat_but_shallow["y"], fat_but_shallow["date"])

    genuinely_thick = _slice(n_rows=40_000, n_dates=200)
    assert calibration.eligible(genuinely_thick["y"], genuinely_thick["date"])


def test_a_thin_or_one_sided_regime_is_refused_a_calibrator():
    too_few_rows = _slice(n_rows=500, n_dates=200)
    assert not calibration.eligible(too_few_rows["y"], too_few_rows["date"])

    one_sided = _slice(n_rows=40_000, n_dates=200, one_sided=True)
    assert not calibration.eligible(one_sided["y"], one_sided["date"]), \
        "a slice where everything went up calibrates to a constant, which is not a calibration"


def test_a_refused_regime_falls_back_to_pooled_in_the_harness_too(monkeypatch):
    """The harness and inference must apply the SAME fallback rule, or the thing measured is not the
    thing shipped — which is the entire failure mode this repo keeps guarding against."""
    rng = np.random.default_rng(0)
    n = 600
    frame = pd.DataFrame({
        "date": pd.date_range("2021-01-01", periods=n, freq="D").date,
        "x": rng.normal(size=n),
    })
    regimes = {d: (BULL if i % 2 else BEAR) for i, d in enumerate(frame["date"])}

    class _Pooled:
        def predict_proba(self, X):
            return np.column_stack([np.full(len(X), 0.4), np.full(len(X), 0.6)])

    class _BullCal:
        def predict_proba(self, X):
            return np.column_stack([np.full(len(X), 0.9), np.full(len(X), 0.1)])

    p = calibration.predict_by_regime(_Pooled(), {BULL: _BullCal()}, frame, ["x"], regimes)

    labels = calibration.regime_labels(frame["date"], regimes)
    assert np.allclose(p[labels == BULL], 0.1), "bull rows must use the bull calibrator"
    assert np.allclose(p[labels == BEAR], 0.6), "bear has none — it must fall back to pooled"


# --------------------------------------------------------------- the metrics themselves
def test_ece_is_zero_for_a_perfectly_calibrated_forecast():
    rng = np.random.default_rng(1)
    p = rng.uniform(0.05, 0.95, 200_000)
    y = (rng.uniform(size=len(p)) < p).astype(float)     # outcomes drawn from the stated probability
    assert calibration.ece(y, p) < 0.01


def test_ece_catches_the_defect_it_was_built_to_catch():
    """The shipped 6m model in a bull tape: says 57.5%, delivers 41%. ECE must see ~0.165."""
    p = np.full(50_000, 0.575)
    y = np.zeros(50_000)
    y[: int(0.41 * 50_000)] = 1.0
    assert calibration.ece(y, p) == pytest.approx(0.165, abs=0.01)


def test_brier_is_not_foolable_by_binning():
    """Brier is the referee: ECE depends on how you bin, Brier does not. A candidate that improves
    ECE while making Brier worse has moved probability mass to flatter the metric."""
    y = np.array([1.0, 1.0, 0.0, 0.0])
    assert calibration.brier(y, np.array([1.0, 1.0, 0.0, 0.0])) == pytest.approx(0.0)
    assert calibration.brier(y, np.array([0.5, 0.5, 0.5, 0.5])) == pytest.approx(0.25)


def test_ece_survives_a_constant_forecast():
    """Isotonic output is a step function, so quantile bin edges collapse. A degenerate predictor
    must give a number, not a crash — the harness runs this on real folds."""
    y = np.array([1.0, 0.0, 1.0, 1.0])
    assert calibration.ece(y, np.full(4, 0.6)) == pytest.approx(0.15)


# --------------------------------------------------------------- the display fact
def test_the_regime_is_shown_as_a_fact_and_disclaims_moving_the_band(monkeypatch):
    """It is real, checkable context about the tape. It is NOT a licence to lean — the measurement
    that rejected per-regime calibration is exactly why it must not be read as a signal."""
    n = 400
    closes = pd.DataFrame({
        "date": pd.date_range("2024-01-01", periods=n, freq="D").date,
        "close": np.linspace(100, 150, n),                 # a clean uptrend => bull
    })
    monkeypatch.setattr(infer, "_index_closes", lambda *a, **k: closes)
    monkeypatch.setattr(infer, "last_completed_session", lambda: "2025-02-03")
    infer._cache["regime"] = {}

    out = infer._market_regime()

    assert out["regime"] == BULL
    assert out["above_200dma"] is True
    assert out["pct_from_peak"] == 0.0                      # it IS the peak
    assert "does NOT move the band" in out["note"]


def test_a_dark_nifty_never_takes_a_band_down(monkeypatch):
    """One cached-read failure must not cost every user their prediction — the C3 lesson."""
    def _boom(*a, **k):
        raise RuntimeError("supabase is down")

    monkeypatch.setattr(infer, "_index_closes", _boom)
    monkeypatch.setattr(infer, "last_completed_session", lambda: "2025-02-04")
    infer._cache["regime"] = {}

    assert infer._market_regime() is None
