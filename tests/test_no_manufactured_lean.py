"""Inside "Roughly an even chance" there is NO lean — master-plan-v4 "Accuracy 4" follow-through.

We used to emit `direction = "up" if p >= 0.5 else "down"` unconditionally, so a calibrated
probability of 0.504 became a lean and the analyst wrote "leaning slightly positive". The
regime-segmented evaluation measured what that lean was worth:

    6m, BULL tape:  model said up, directional accuracy 41.2%  <- worse than a coin flip
    6m, BEAR tape:  directional accuracy 71.0%
    pooled:         ~51%  <- the two errors cancel, and the problem becomes invisible

That band is wide precisely because the model cannot tell direction inside it. Splitting it at 0.5
hands the user a confident-sounding signal the measurement says isn't there, and a hedge word
("slightly") doesn't make an unfounded claim honest.

The internal direction is still persisted for Loop 2 — we score the model against what it actually
believed. It just isn't shown.
"""

from __future__ import annotations

import pytest

from prediction_engine import infer


@pytest.mark.parametrize("prob", [0.351, 0.42, 0.499, 0.5, 0.501, 0.58, 0.649])
def test_no_lean_anywhere_inside_the_even_chance_band(prob):
    band = infer.probability_to_band(prob)
    assert band == infer.EVEN_CHANCE
    assert infer._lean(prob, band) is None, \
        f"p={prob} produced a lean — this is the 41%-accurate 'leaning slightly positive'"


@pytest.mark.parametrize("prob,expected", [
    (0.02, "down"),    # Very unlikely
    (0.20, "down"),    # Unlikely
    (0.70, "up"),      # Likely
    (0.95, "up"),      # Very likely
])
def test_outside_the_band_the_direction_still_stands(prob, expected):
    """Suppressing the lean must not gut the calls the model CAN make — only the ones it can't."""
    band = infer.probability_to_band(prob)
    assert band != infer.EVEN_CHANCE
    assert infer._lean(prob, band) == expected


def test_the_payload_says_why_there_is_no_lean(monkeypatch, tmp_path):
    """A null `direction` alone would invite the model to fill the gap. It gets told not to."""
    import numpy as np
    import pandas as pd

    n = 300
    rng = np.random.default_rng(0)
    close = 100 + np.cumsum(rng.normal(0, 1, n))
    df = pd.DataFrame({
        "date": pd.date_range("2024-01-01", periods=n, freq="D").date,
        "open": close, "high": close + 1, "low": close - 1, "close": close,
        "volume": rng.integers(1e5, 1e6, n).astype(float),
    })

    class _EvenChance:
        def predict_proba(self, X):
            return np.array([[0.48, 0.52]])          # squarely mid-band

    monkeypatch.setattr(infer, "_load_ohlcv", lambda s: df)
    monkeypatch.setattr(infer, "_load_model", lambda: {
        "version": "test", "features": ["rsi_14"], "horizons": {"6m": _EvenChance()}})
    monkeypatch.setattr(infer, "compute_features",
                        lambda *a, **k: pd.DataFrame({"rsi_14": [50.0] * n}))
    monkeypatch.setattr(infer, "get_instrument_id", lambda s: None)   # don't persist in a test
    monkeypatch.setattr(infer, "_market_relative", lambda f: {})
    monkeypatch.setattr(infer, "_vix_regime", lambda: None)
    monkeypatch.setattr(infer, "_symbol_sector", lambda s: None)

    out = infer.predict("ANY", horizon="6m")

    assert out["band"] == infer.EVEN_CHANCE
    assert out["direction"] is None
    assert "direction_note" in out
    assert "no directional" in out["direction_note"].lower()
    assert "leans" in out["direction_note"]           # explicitly forbids the old phrasing


def test_the_prompt_forbids_manufacturing_a_lean():
    """The rule has to reach the model, not just the payload."""
    from pathlib import Path

    prompt = Path("orchestrator/system_prompt.md").read_text(encoding="utf-8").lower()
    assert "direction: null" in prompt
    assert "41%" in prompt, "the measured reason for the rule should travel with the rule"


# ------------------------------------------------------------------ EVERY surface, not just one
# The first cut of this fix only covered get_prediction, and two other tools went on handing the
# model the very lean it had just removed: scan_market surfaced the stored per-row direction, and
# get_sector_overview passed a bare null with no note. A rule enforced in one of three places is
# not enforced. These pin all three.
def test_the_market_scan_does_not_leak_a_stored_lean(monkeypatch):
    """market_scan STORES up/down (the nightly ranking and Loop 2 need it). Storing is not showing."""
    from orchestrator import tools

    scanned = [
        {"symbol": "AAA", "direction": "up", "confidence_band": infer.EVEN_CHANCE},
        {"symbol": "BBB", "direction": "up", "confidence_band": "Likely"},
        {"symbol": "CCC", "direction": "down", "confidence_band": "Unlikely"},
    ]

    class _Q:
        def select(self, *a, **k): return self
        def eq(self, *a): return self
        def ilike(self, *a): return self
        def order(self, *a, **k): return self
        def limit(self, *a): return self
        def execute(self):
            return type("R", (), {"data": [{"as_of_date": "2026-07-10"}] if self._first
                                  else [dict(r) for r in scanned]})()

    class _SB:
        def __init__(self): self.calls = 0
        def table(self, _n):
            q = _Q()
            q._first = self.calls == 0
            self.calls += 1
            return q

    monkeypatch.setattr(tools, "get_supabase", lambda: _SB())
    out = tools.scan_market(direction="up", horizon="6m")

    by_symbol = {r["symbol"]: r for r in out["results"]}
    assert by_symbol["AAA"]["direction"] is None, \
        "an even-chance row leaked a lean into the screen — the 41% claim, reintroduced"
    assert by_symbol["BBB"]["direction"] == "up"      # a real band keeps its direction
    assert by_symbol["CCC"]["direction"] == "down"
    assert "direction: null" in out["note"]


def test_the_sector_overview_carries_the_note_with_the_null(monkeypatch):
    """A bare null invites the model to fill the gap. The instruction must travel with it."""
    from orchestrator import tools

    monkeypatch.setattr("prediction_engine.infer.predict", lambda s, horizon="6m": {
        "band": infer.EVEN_CHANCE, "direction": None,
        "direction_note": "The model has NO directional signal here — do not say it leans.",
        "indicators": {"price": 100.0}, "as_of": "2026-07-10"})
    monkeypatch.setattr(tools, "get_instrument_id", lambda s: None)
    monkeypatch.setattr(tools, "_sector_median_pe", lambda sb, s: {})
    monkeypatch.setattr(tools, "_sector_movers", lambda sb, s, h: {})
    monkeypatch.setattr(tools, "get_supabase", lambda: None)

    out = tools.get_sector_overview("banking")

    assert out["direction"] is None
    assert "direction_note" in out, "the null shipped without its instruction"
    assert "leans" in out["direction_note"]
