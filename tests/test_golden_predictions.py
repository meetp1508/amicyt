"""The model must not move.

C3 (BUGS.md) fixes a stale-market-frame bug by touching compute_features(). That is the one fix
in this batch that could silently change every prediction the app makes. These tests re-derive the
features and bands from FROZEN inputs (tests/fixtures/, captured before the fix) and assert every
one of the 28 feature values is bit-for-bit unchanged.

Frozen inputs, not live ones — so this stays a test of the feature MATH, not of what happens to be
in the cache today. Offline and deterministic: no DB, no network.

Regenerate only when a feature change is intended:  python tests/_capture_goldens.py
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from prediction_engine import infer
from prediction_engine.features import compute_features

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def golden() -> dict:
    return json.loads((FIXTURES / "expected.json").read_text())


@pytest.fixture(scope="module")
def frames() -> dict:
    ohlcv = pd.read_parquet(FIXTURES / "ohlcv.parquet")
    market = pd.read_parquet(FIXTURES / "market.parquet")
    sectors = pd.read_parquet(FIXTURES / "sectors.parquet")
    return {"ohlcv": ohlcv, "market": market, "sectors": sectors}


def _features_for(symbol: str, entry: dict, frames: dict) -> pd.Series:
    df = frames["ohlcv"]
    df = df[df["symbol"] == symbol].drop(columns=["symbol"]).reset_index(drop=True)
    sfeat = None
    if entry["has_sector_index"]:
        s = frames["sectors"]
        sfeat = (s[s["sector"] == entry["sector"]]
                 .drop(columns=["sector"]).reset_index(drop=True))
    feats = compute_features(df, frames["market"], sector_feats=sfeat,
                             has_sector_index=entry["has_sector_index"])
    return feats.iloc[-1]


def test_model_version_unchanged(golden):
    assert infer._load_model()["version"] == golden["model_version"]


def test_feature_columns_unchanged(golden):
    assert infer._load_model()["features"] == golden["features"]


@pytest.mark.parametrize("symbol", json.loads(
    (FIXTURES / "expected.json").read_text())["symbols"])
def test_features_unchanged(symbol, golden, frames):
    """Every one of the 28 model inputs is identical to what it was before the fix."""
    entry = golden["symbols"][symbol]
    row = _features_for(symbol, entry, frames)
    for col, want in entry["features"].items():
        got = float(row[col])
        assert got == pytest.approx(want, rel=1e-9, abs=1e-12), (
            f"{symbol}.{col} moved: {want} -> {got}")


@pytest.mark.parametrize("symbol", json.loads(
    (FIXTURES / "expected.json").read_text())["symbols"])
def test_bands_unchanged(symbol, golden, frames):
    """The user-visible band and direction are identical, for both horizons."""
    entry = golden["symbols"][symbol]
    model = infer._load_model()
    row = _features_for(symbol, entry, frames)
    feat = row[model["features"]].to_frame().T.astype(float)

    for horizon in ("5d", "6m"):
        prob = float(model["horizons"][horizon].predict_proba(feat)[:, 1][0])
        assert prob == pytest.approx(entry[horizon]["prob"], rel=1e-9)
        assert infer.probability_to_band(prob) == entry[horizon]["band"]
        assert ("up" if prob >= 0.5 else "down") == entry[horizon]["direction"]


def test_no_nan_when_market_frame_is_current(golden, frames):
    """Sanity: with an aligned market frame nothing is NaN — the baseline C3 must preserve."""
    for symbol, entry in golden["symbols"].items():
        row = _features_for(symbol, entry, frames)
        assert not row[golden["features"]].isna().any(), f"{symbol} has NaN features"
