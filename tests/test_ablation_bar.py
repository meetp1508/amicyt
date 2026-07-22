"""master-plan-v4 "Accuracy 1 + 3" — the bar a model change has to clear.

This file does not test a model. It tests the RULE, because the rule is the thing that keeps a
fake win out of production, and a rule that lives only in a docstring rots.

The v3 sector ablation is the cautionary tale: +0.0030 mean walk-forward AUC at 6m looked like a
win and was not — it lost 3 of 4 folds (paired p≈0.38), riding entirely on one lucky window. So a
candidate must beat baseline on the mean AND in most folds, and the harness has to expose per-fold
numbers for anyone to be able to see that.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from prediction_engine import features, train


def _shipped_learner(model: dict, horizon: str):
    """The actual fitted learner inside model.pkl for one horizon.

    Two wrappers deep, and both are load-bearing:
        CalibratedClassifierCV( FrozenEstimator( <the learner> ) )
    FrozenEstimator is what lets us calibrate on a held-out slice WITHOUT refitting the learner.
    """
    calibrated = model["horizons"][horizon]
    return calibrated.calibrated_classifiers_[0].estimator.estimator


def test_the_shipped_model_is_exactly_what_the_measurements_justified():
    """Every element of this is a measured decision, not a preference. Encoded so it can't drift.

    If this fails, someone changed the model. That's allowed — but it means the goldens must be
    regenerated deliberately (`python tests/_capture_goldens.py`) and the result recorded in
    CLAUDE.md, per hard-rule #7. It must never happen by accident.
    """
    from prediction_engine import infer

    model = infer._load_model()
    assert model["version"] == "nifty500-v4"

    # 28 features. VIX LOST its ablation (worse at both horizons, 1/4 folds) -> not an input.
    # VOLUME (v5) LOST too: a 4/4 single-seed 5d win that was noise across 3 seeds (6/12, t=0.75).
    assert model["features"] == features.FEATURE_COLUMNS
    assert len(model["features"]) == 28
    assert not any(c in model["features"] for c in features.VIX_COLUMNS)
    assert not any(c in model["features"] for c in features.VOLUME_COLUMNS)


def test_the_ensemble_ships_only_for_the_horizon_that_earned_it():
    """6m won 3/4 folds (+0.0155). 5d won 2/4 for +0.0001 — a coin flip, so it stays a single XGB.

    Adopting the ensemble at 5d anyway would be precisely the mean-chasing the v3 sector ablation
    warns against, and model.pkl holds one model per horizon specifically so it doesn't have to be
    all-or-nothing.
    """
    from sklearn.calibration import CalibratedClassifierCV
    from xgboost import XGBClassifier

    from prediction_engine import infer
    from prediction_engine.ensemble import AveragingEnsemble

    model = infer._load_model()
    assert set(train.ENSEMBLE_HORIZONS) == {"6m"}
    assert isinstance(_shipped_learner(model, "6m"), AveragingEnsemble)
    assert isinstance(_shipped_learner(model, "5d"), XGBClassifier)


def test_the_ensemble_is_calibrated_once_on_the_averaged_score():
    """Averaging three individually-calibrated probabilities does NOT yield a calibrated one.

    So the members must stay RAW and the average is what gets wrapped. Easy to get subtly wrong,
    invisible if you do, and it would quietly corrupt every band the 6m model produces.
    """
    from sklearn.calibration import CalibratedClassifierCV

    from prediction_engine import infer
    from prediction_engine.ensemble import AveragingEnsemble

    ens = _shipped_learner(infer._load_model(), "6m")
    assert isinstance(ens, AveragingEnsemble)
    assert len(ens.models_) == 3, "xgboost + lightgbm + logistic regression"
    assert not any(isinstance(m, CalibratedClassifierCV) for m in ens.models_), \
        "a member is pre-calibrated — the average of calibrated scores is not calibrated"


def _noisy_scorer(train_df, test_df, label, cols):
    """A cheap stand-in for a fitted model: signal + noise, so folds differ but stay > chance.

    Deliberately NOT a real XGBoost fit — these tests guard the DECISION RULE, not xgboost, and a
    suite that has to stay green in ~40s cannot afford 40 gradient-boosting fits to assert that a
    list has four entries in it.
    """
    rng = np.random.default_rng(len(train_df))
    return np.asarray(test_df["x"]) + rng.normal(scale=2.0, size=len(test_df))


def test_the_walk_forward_harness_exposes_every_fold():
    """The mean is what fooled v3. If the harness only returns a mean, nobody can see the folds."""
    rng = np.random.default_rng(0)
    n = 6000
    d = pd.DataFrame({
        "date": pd.date_range("2015-01-01", periods=n, freq="D").date,
        "x": rng.normal(size=n),
    })
    d["label"] = (d["x"] + rng.normal(scale=0.5, size=n) > 0).astype(float)

    aucs = train._walk_forward_aucs(d, "label", ["x"], n_folds=4, scorer=_noisy_scorer)

    assert isinstance(aucs, list)
    assert len(aucs) >= 2, "a fold list is the whole point — a mean cannot show a 3-of-4 loss"
    assert all(0.0 <= a <= 1.0 for a in aucs)
    assert float(np.mean(aucs)) > 0.5, "a scorer with real signal must beat chance"


def test_the_scorer_is_pluggable_so_the_ensemble_runs_on_identical_folds():
    """Ensemble vs XGB is only a fair comparison if both see exactly the same train/test splits."""
    rng = np.random.default_rng(1)
    n = 6000
    d = pd.DataFrame({
        "date": pd.date_range("2015-01-01", periods=n, freq="D").date,
        "x": rng.normal(size=n),
    })
    d["label"] = (d["x"] > 0).astype(float)

    seen = []

    def _spy(train_df, test_df, label, cols):
        seen.append((len(train_df), len(test_df)))
        return np.asarray(test_df["x"])          # a perfect scorer; we only care about the folds

    aucs = train._walk_forward_aucs(d, "label", ["x"], n_folds=4, scorer=_spy)

    assert len(seen) == len(aucs)
    # expanding window: each fold trains on strictly more history than the last
    assert [t for t, _ in seen] == sorted(t for t, _ in seen)
    assert all(a == pytest.approx(1.0) for a in aucs)


def test_vix_columns_are_a_candidate_set_not_part_of_the_baseline():
    """The v4 candidate must be OPT-IN. If it leaks into FEATURE_COLUMNS, it shipped unmeasured."""
    assert "+vix" in train.FEATURE_SETS
    assert train.FEATURE_SETS["+vix"] == features.FEATURE_COLUMNS + features.VIX_COLUMNS
    assert not any(c in features.FEATURE_COLUMNS for c in features.VIX_COLUMNS)


def test_volume_columns_are_a_candidate_set_not_part_of_the_baseline():
    """v5's volume signals are DISPLAY-ONLY facts, not model inputs — they lost the ablation.

    The single-seed 5d win (4/4 folds) did not survive 3 seeds (6/12, t=0.75): a lucky seed, the
    sector-saga mirage. If these leak into FEATURE_COLUMNS, that rejected result shipped unmeasured.
    """
    assert "+volume" in train.FEATURE_SETS
    assert train.FEATURE_SETS["+volume"] == features.FEATURE_COLUMNS + features.VOLUME_COLUMNS
    assert not any(c in features.FEATURE_COLUMNS for c in features.VOLUME_COLUMNS)


def test_plus_both_is_spelled_out_not_derived_from_all_columns():
    """ALL_FEATURE_COLUMNS grew VIX in v4. If '+both' still aliased it, the numbers recorded in
    train.py for '+both' would silently refer to a different feature set than the one measured."""
    assert train.FEATURE_SETS["+both"] == (
        features.FEATURE_COLUMNS + features.SECTOR_COLUMNS + features.CANDLE_COLUMNS)
    assert train.FEATURE_SETS["+both"] != features.ALL_FEATURE_COLUMNS


def test_vix_features_are_self_relative_not_absolute():
    """An absolute "VIX 14" means nothing across a decade whose whole volatility regime shifted.

    The z-score is against VIX's own trailing year, so it stays comparable over time — and the
    elevated flag has to be a real 1-sd event, not just "above average".
    """
    calm = pd.DataFrame({
        "date": pd.date_range("2024-01-01", periods=400, freq="D").date,
        "close": np.full(400, 12.0),
    })
    calm.loc[399, "close"] = 40.0                # a genuine volatility spike

    out = features.vix_features(calm)

    assert out["vix_elevated"].iloc[-1] == 1.0, "a 40 print after a year at 12 is elevated"
    assert out["vix_elevated"].iloc[300] == 0.0, "a flat tape is not elevated"
    assert out["vix_level_z"].iloc[-1] > 1


def test_a_model_without_vix_is_unaffected_by_a_missing_vix_frame():
    """compute_features(vix_feats=None) must not disturb a single baseline feature.

    This is what lets the VIX columns exist as a candidate without touching nifty500-v3 — and it's
    what the golden test would catch if it were ever untrue.
    """
    rng = np.random.default_rng(2)
    n = 400
    close = 100 + np.cumsum(rng.normal(0, 1, n))
    ohlcv = pd.DataFrame({
        "date": pd.date_range("2024-01-01", periods=n, freq="D").date,
        "open": close, "high": close + 1, "low": close - 1, "close": close,
        "volume": rng.integers(1e5, 1e6, n).astype(float),
    })
    market = pd.DataFrame({"date": ohlcv["date"], "close": np.linspace(100, 130, n)})
    mfeat = features.market_features(market)

    without = features.compute_features(ohlcv, mfeat)
    vfeat = features.vix_features(pd.DataFrame(
        {"date": ohlcv["date"], "close": np.full(n, 13.0)}))
    with_vix = features.compute_features(ohlcv, mfeat, vix_feats=vfeat)

    pd.testing.assert_frame_equal(without[features.FEATURE_COLUMNS],
                                  with_vix[features.FEATURE_COLUMNS])
    assert without["vix_level_z"].isna().all(), "no VIX frame => honest NaN, not a fabricated 0"
