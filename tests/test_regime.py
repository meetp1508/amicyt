"""master-plan-v4 "Accuracy 4" — regime-segmented evaluation.

The point of the whole thing: a model trained on a structurally rising index can look honest in
aggregate while being badly overconfident in exactly the quarters that hurt. Pooling every period
into one AUC hides that. So we label each session by what the market was doing and score within
the label.

Measurement only — no feature, no model and no band changes here.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from prediction_engine.regime import (
    BEAR, BULL, MOMENTUM_DAYS, REGIMES, SIDEWAYS, UNKNOWN, classify_regime, regime_by_date,
)


def _series(values) -> pd.Series:
    return pd.Series(values, dtype=float)


def test_a_steady_climb_is_a_bull_market():
    labels = classify_regime(_series(np.linspace(100, 200, 600)))
    assert labels.iloc[-1] == BULL


def test_a_deep_drawdown_is_a_bear_market():
    """A 25% fall off the peak is a bear tape whatever the moving averages say."""
    climb = np.linspace(100, 200, 500)
    crash = np.linspace(200, 150, 60)          # -25% from the peak
    labels = classify_regime(_series(np.concatenate([climb, crash])))
    assert labels.iloc[-1] == BEAR


def test_a_shallow_dip_is_sideways_not_a_bear_market():
    """The 5-10% chop is exactly what `sideways` is FOR — it must not read as a crash."""
    climb = np.linspace(100, 200, 500)
    dip = np.linspace(200, 187, 20)            # -6.5%: past bull's 5%, short of bear's 10%
    labels = classify_regime(_series(np.concatenate([climb, dip])))
    assert labels.iloc[-1] == SIDEWAYS


def test_the_first_200_sessions_are_unknown_not_guessed():
    """No 200-DMA yet ⇒ say so. Same principle as MIN_SESSIONS: don't label on thin data."""
    labels = classify_regime(_series(np.linspace(100, 120, 250)))
    assert (labels.iloc[:199] == UNKNOWN).all()
    assert labels.iloc[-1] != UNKNOWN


def test_every_session_gets_exactly_one_known_label():
    rng = np.random.default_rng(7)
    walk = 100 + np.cumsum(rng.normal(0.05, 1.5, 1200))
    labels = classify_regime(_series(walk))

    assert set(labels.unique()) <= {*REGIMES, UNKNOWN}
    assert labels.iloc[200:].ne(UNKNOWN).all(), "past the 200-DMA warmup, every session is labelled"


def test_all_three_regimes_are_reachable():
    """A class that never fires is decoration, not measurement — sideways used to be ~2%."""
    climb = np.linspace(100, 200, 400)
    dip = np.linspace(200, 188, 30)            # -6%  -> sideways
    crash = np.linspace(188, 150, 40)          # -25% -> bear
    recover = np.linspace(150, 205, 300)       # back to highs -> bull
    labels = classify_regime(_series(np.concatenate([climb, dip, crash, recover])))

    assert set(REGIMES) <= set(labels.unique())


def test_the_label_uses_only_backward_looking_data():
    """No lookahead: appending FUTURE sessions must not change any past session's label.

    If it did, the per-regime report would be scoring the model against a regime it could only
    know in hindsight — which is the exact bias hard-rule #7 tells us to hunt.
    """
    rng = np.random.default_rng(3)
    walk = 100 + np.cumsum(rng.normal(0.05, 1.5, 900))

    before = classify_regime(_series(walk))
    after = classify_regime(_series(np.concatenate([walk, np.linspace(walk[-1], 40, 200)])))

    assert (before.values == after.iloc[:len(walk)].values).all()


def test_momentum_window_matches_the_horizon_we_segment():
    assert MOMENTUM_DAYS == 126        # ~6 months, the horizon we most want to check


def test_regime_by_date_maps_dates_to_labels():
    market = pd.DataFrame({
        "date": pd.date_range("2020-01-01", periods=300, freq="D").date,
        "close": np.linspace(100, 200, 300),
    })
    lookup = regime_by_date(market)

    assert lookup[market["date"].iloc[-1]] == BULL
    assert lookup[market["date"].iloc[0]] == UNKNOWN
    assert len(lookup) == 300
