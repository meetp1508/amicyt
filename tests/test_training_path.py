"""The training path must actually RUN — master-plan-v4 follow-up.

Why this file exists: `_reliability()` referenced a module global `MODEL_VERSION` that had been
renamed to BASE_VERSION/NEW_VERSION when the ablation landed. Every real training run therefore
died with a NameError — *after* fitting both models, *before* saving model.pkl. Retraining was
impossible for anyone who tried, and the whole suite stayed green, because:

  * `--ablate` returns before it ever reaches _reliability, and
  * nothing else in tests/ ever called train_horizon().

The golden test pins the model's OUTPUT, which is worth a great deal — but a frozen model.pkl says
nothing about whether you can still BUILD a new one. That's what this covers: a fast smoke test of
the real training entry point on a tiny synthetic frame, so the retraining path can't rot again.

Deliberately does NOT write prediction_engine/model.pkl (train_horizon doesn't; only main() does).
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from prediction_engine import train
from prediction_engine.features import FEATURE_COLUMNS


@pytest.fixture
def tiny_dataset() -> pd.DataFrame:
    """A small but well-formed training frame: real column names, learnable signal, both labels."""
    rng = np.random.default_rng(0)
    n = 3000
    dates = pd.date_range("2020-01-01", periods=n, freq="D").date
    data = pd.DataFrame({c: rng.normal(size=n) for c in FEATURE_COLUMNS})
    data["date"] = dates
    # A real (if weak) signal, so the calibrator has something to calibrate.
    signal = data["rsi_14"] * 0.6 + rng.normal(scale=1.0, size=n)
    for horizon in train.HORIZONS:
        data[f"label_{horizon}"] = (signal > 0).astype(float)
    return data


def test_train_horizon_runs_end_to_end(tiny_dataset, tmp_path, monkeypatch):
    """The regression: this is the call that died on NameError before model.pkl could be written."""
    monkeypatch.setattr(train, "DATA_DIR", tmp_path)
    monkeypatch.setattr(train, "_market_regimes", lambda: {})   # no raw parquet needed

    model, by_regime, metrics = train.train_horizon(tiny_dataset, "5d", FEATURE_COLUMNS)

    assert hasattr(model, "predict_proba"), "train_horizon must return a fitted, calibrated model"
    probs = model.predict_proba(tiny_dataset[FEATURE_COLUMNS].head(5))[:, 1]
    assert ((0.0 <= probs) & (probs <= 1.0)).all()
    assert by_regime is None, "5d ships no per-regime calibrator until --calibrate says it earned one"

    for key in ("accuracy", "auc", "wf_auc", "n_test", "base_rate_up", "by_regime",
                "ece", "brier", "regime_calibrated"):
        assert key in metrics, f"metrics lost '{key}'"
    assert (tmp_path / "reliability_5d.png").exists(), \
        "the reliability diagram is where the training path used to crash"


def test_the_reliability_diagram_is_labelled_with_the_version_being_trained(tmp_path):
    """A dangling module global is exactly how this broke. The version must be PASSED IN."""
    rng = np.random.default_rng(1)
    y = rng.integers(0, 2, 500)
    p = np.clip(y * 0.3 + rng.normal(0.35, 0.1, 500), 0.01, 0.99)

    out = tmp_path / "rel.png"
    train._reliability(y, p, "6m", out, version="nifty500-v9")     # must not raise
    assert out.exists()

    # Check the COMPILED code's referenced names, not the source text — the source mentions the old
    # global in a comment explaining this very bug, and a substring check would trip over that.
    assert "MODEL_VERSION" not in train._reliability.__code__.co_names, \
        "the dangling global is back — retraining will crash again"


def test_a_candidate_feature_can_never_reshape_the_baselines_rows():
    """The dataset's row set must depend only on DATASET_COLUMNS, never on a candidate set.

    If someone adds a candidate to FEATURE_SETS whose warmup is longer than the baseline's, and
    DATASET_COLUMNS were to include it, the incumbent's rows would silently change underneath the
    comparison — and a baseline that moves when you add a candidate makes the ablation meaningless.
    """
    assert train.DATASET_COLUMNS == (
        FEATURE_COLUMNS + train.SECTOR_COLUMNS + train.CANDLE_COLUMNS)
    for name, cols in train.FEATURE_SETS.items():
        extra = set(cols) - set(train.DATASET_COLUMNS)
        assert not (extra & set(train.DATASET_COLUMNS)), name       # trivially true; documents intent
    # the v4 candidate is outside the dataset definition, which is the whole point
    assert not set(train.FEATURE_SETS["+vix"]) <= set(train.DATASET_COLUMNS)
