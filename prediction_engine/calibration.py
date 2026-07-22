"""Regime-conditional calibration — master-plan-v4 "Accuracy 4", the half that never shipped.

v4 asked for two things: *validate* per regime, and *calibrate* per regime. Only the first was
built (regime.py did the measuring), and what it measured is why this module exists. Read straight
out of the shipped nifty500-v4 model.pkl, 6m horizon, on the test split:

    regime     n        mean predicted    actual up-rate
    bull       52,099   0.575             0.410            <- 17pp overconfident, wrong direction
    sideways   35,711   0.573             0.470
    bear       34,396   0.627             0.710            <- underconfident

Pooled, the bull and bear errors cancel and the reliability diagram looks honest. They are not
cancelling for the user, who only ever lives in ONE regime at a time — today's. The calibrated
probability drives the band, so a probability that is 17 points wrong in a rising tape is a band
that is wrong in a rising tape.

The fix under test: fit a separate calibrator per (horizon, regime) on the calibration split, and
at inference use the one matching TODAY'S regime.

**Nothing here is pickled.** Only plain functions and constants. `train.py` stores the fitted
calibrators as an ordinary `{horizon: {regime: CalibratedClassifierCV}}` dict, so model.pkl
unpickles with sklearn alone and this module never has to be importable at inference time. That is
deliberate: ensemble.py had to become a real class for exactly that reason, and not repeating the
constraint where it isn't needed is the cheaper choice.

**Where a fake win would come from, and the guard against it.** A regime is a MARKET-WIDE label:
every stock shares it on a given date. So a slice's effective sample size is the number of distinct
SESSIONS in it, not the row count — 40,000 rows spread over 60 trading days is 60 independent
observations wearing 40,000 hats. Isotonic regression fitted on that is noise with a probability's
manners. Hence MIN_CALIB_DATES alongside MIN_CALIB_ROWS: a regime that clears neither gets NO
calibrator of its own and falls back to the pooled one — in the walk-forward harness and at
inference alike, so the thing measured and the thing shipped can never drift apart.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator

from prediction_engine.regime import REGIMES

# A regime earns its own calibrator only if its slice of the calibration split clears BOTH.
# Rows are cheap (500 stocks x 1 session = 500 rows); distinct sessions are the real currency.
MIN_CALIB_ROWS = 2_000
MIN_CALIB_DATES = 40

CALIB_METHOD = "isotonic"       # the same method train_horizon uses for the pooled calibrator
CALIB_QUANTILE = 0.85           # inside a walk-forward fold: fit the base on the first 85% of the
                                # training block, calibrate on the last 15% — mirrors production's
                                # 70/15 train/calib proportions.


def regime_labels(dates: pd.Series, regimes_by_date: dict) -> np.ndarray:
    """Map a frame's `date` column onto its market regime. Unseen dates -> 'unknown'."""
    return np.asarray([regimes_by_date.get(d, "unknown") for d in dates])


def eligible(y: pd.Series | np.ndarray, dates: pd.Series) -> bool:
    """Is this slice thick enough to fit an honest calibrator on? See the module docstring."""
    y = np.asarray(y)
    return (len(y) >= MIN_CALIB_ROWS
            and pd.Series(dates).nunique() >= MIN_CALIB_DATES
            and len(np.unique(y)) == 2)          # a one-sided slice calibrates to a constant


def fit_regime_calibrators(base, calib: pd.DataFrame, label: str, cols: list[str],
                           regimes_by_date: dict, verbose: bool = True) -> dict:
    """One calibrator per regime, fitted on `base`'s scores over that regime's calibration rows.

    `base` is the ALREADY-FITTED learner (an XGBClassifier, or the AveragingEnsemble at 6m). It is
    wrapped in FrozenEstimator so calibrating never refits it — the same contract train_horizon
    relies on, and the reason a per-regime calibrator costs no extra model fitting at all: three
    isotonic regressions over scores we already have.

    Returns {regime: CalibratedClassifierCV} containing ONLY the regimes that cleared eligible().
    A regime absent from this dict falls back to the pooled calibrator at inference.
    """
    labels = regime_labels(calib["date"], regimes_by_date)
    out: dict = {}
    for r in REGIMES:
        slice_ = calib[labels == r]
        if not eligible(slice_[label], slice_["date"]):
            if verbose:
                print(f"      {r:<9} n={len(slice_):<7} sessions={slice_['date'].nunique():<5}"
                      f" — too thin for its own calibrator, falls back to pooled")
            continue
        cal = CalibratedClassifierCV(FrozenEstimator(base), method=CALIB_METHOD)
        cal.fit(slice_[cols], slice_[label])
        out[r] = cal
        if verbose:
            print(f"      {r:<9} n={len(slice_):<7} sessions={slice_['date'].nunique():<5}"
                  f" — calibrator fitted")
    return out


def predict_by_regime(pooled, by_regime: dict, frame: pd.DataFrame, cols: list[str],
                      regimes_by_date: dict) -> np.ndarray:
    """Score every row with the calibrator for ITS OWN date's regime; pooled where there isn't one.

    Used by the walk-forward harness to score a whole test block at once. Inference scores a single
    row and does the same lookup inline (infer._calibrator_for) — the fallback rule is identical in
    both, which is the point.
    """
    labels = regime_labels(frame["date"], regimes_by_date)
    p = pooled.predict_proba(frame[cols])[:, 1]          # the default for every row
    for r, cal in by_regime.items():
        mask = labels == r
        if mask.any():
            p[mask] = cal.predict_proba(frame.loc[mask, cols])[:, 1]
    return p


# ------------------------------------------------------------------ calibration metrics
def ece(y_true, p_pred, n_bins: int = 10) -> float:
    """Expected calibration error: size-weighted mean |predicted - actual| across probability bins.

    QUANTILE bins, not equal-width. The model's probabilities live in a narrow band (~0.40-0.70 at
    6m), so ten equal-width bins over [0,1] would leave most of them empty and measure almost
    nothing. Isotonic output is a step function, so bin edges can repeat — deduped, which is why the
    effective bin count can come out below n_bins. That is honest, not a bug.

    This is the bar the per-regime candidate must clear. AUC would be the wrong scorer: calibrating
    within a regime is a MONOTONE map inside that regime, so it cannot reorder anything within it —
    ranking is structurally almost unchanged, and a metric that cannot move is not a test.
    """
    y, p = np.asarray(y_true, dtype=float), np.asarray(p_pred, dtype=float)
    if len(y) == 0:
        return float("nan")
    edges = np.unique(np.quantile(p, np.linspace(0, 1, n_bins + 1)))
    if len(edges) < 2:
        return float(abs(p.mean() - y.mean()))          # a constant predictor: one bin, by definition
    idx = np.clip(np.digitize(p, edges[1:-1], right=True), 0, len(edges) - 2)

    total = 0.0
    for b in range(len(edges) - 1):
        mask = idx == b
        n = int(mask.sum())
        if n:
            total += n * abs(p[mask].mean() - y[mask].mean())
    return float(total / len(y))


def brier(y_true, p_pred) -> float:
    """Mean squared error of the probability. A proper scoring rule — it cannot be gamed by binning.

    Reported alongside ECE as the referee: ECE depends on how you bin, Brier does not. A candidate
    that improves ECE while making Brier worse has moved probability mass around to flatter the
    metric, not made the forecast better, and does not ship.
    """
    y, p = np.asarray(y_true, dtype=float), np.asarray(p_pred, dtype=float)
    return float(np.mean((p - y) ** 2)) if len(y) else float("nan")


def per_regime_errors(y_true, p_pred, dates: pd.Series, regimes_by_date: dict) -> dict:
    """ECE + mean-predicted vs actual, WITHIN each regime. The diagnostic v4 actually asked for."""
    labels = regime_labels(dates, regimes_by_date)
    y, p = np.asarray(y_true, dtype=float), np.asarray(p_pred, dtype=float)
    out: dict[str, dict] = {}
    for r in REGIMES:
        mask = labels == r
        n = int(mask.sum())
        if n < 200:                      # too few rows for the number to mean anything
            continue
        out[r] = {"n": n,
                  "ece": ece(y[mask], p[mask]),
                  "mean_predicted": float(p[mask].mean()),
                  "actual_up_rate": float(y[mask].mean())}
    return out
