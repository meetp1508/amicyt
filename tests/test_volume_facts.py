"""master-plan-v5 Step 2 — volume surfaced as FACTS in the indicator snapshot.

Volume confirms price, and until v5 it was a model input (`volume_ratio`) that the user never
saw. These tests pin the three facts the snapshot now shows — volume-vs-average, OBV
direction/confirmation, MFI — plus the honesty properties: the raw cumulative OBV number is never
surfaced (it's meaningless across stocks), and the block degrades to absent rather than to zeros
when the 20-day window isn't there yet.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd

from prediction_engine.features import (
    PATTERN_STATS, _volume_block, candlestick_patterns, latest_indicator_snapshot,
)


def _series(deltas, volumes, start=100.0) -> pd.DataFrame:
    """Build an OHLCV frame from explicit per-day (close-delta, volume) pairs."""
    close = start + np.cumsum(np.concatenate([[0.0], np.asarray(deltas, dtype=float)]))
    n = len(close)
    return pd.DataFrame({
        "date": [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(n)],
        "open": close, "high": close + 1, "low": close - 1, "close": close,
        "volume": np.asarray(volumes, dtype=float),
    })


def _noise(n: int, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    return _series(rng.normal(0, 1, n - 1), rng.integers(1e5, 1e6, n).astype(float))


def test_volume_ratio_is_the_real_number():
    """`ratio_to_avg` is exactly latest volume / trailing-20 mean — a checkable fact."""
    vols = [100.0] * 19 + [100.0] * 20 + [250.0]      # last day well above its 20-day average
    df = _series([0.5] * (len(vols) - 1), vols)
    block = _volume_block(df)
    expected = 250.0 / float(np.mean(vols[-20:]))
    assert block["volume"]["ratio_to_avg"] == round(expected, 2)
    assert block["volume"]["read"] == "well above average"    # 250/107.5 ≈ 2.3x
    assert block["volume"]["latest"] == 250


def test_obv_divergence_is_flagged_not_hidden():
    """Price up over the window while OBV falls => confirms_price is False (a caution)."""
    # 20 flat warmup days, then 18 tiny up-days and 2 heavy down-days: net price up, net OBV down.
    deltas = [0.0] * 19 + [2.0] * 18 + [-15.0] * 2
    volumes = [100.0] * 20 + [10.0] * 18 + [500.0] * 2
    df = _series(deltas, volumes)
    assert df["close"].iloc[-1] > df["close"].iloc[-21]        # price rose over the window
    obv = _volume_block(df)["obv"]
    assert obv["direction_20d"] == "falling"
    assert obv["confirms_price"] is False


def test_raw_obv_level_is_never_surfaced():
    """The cumulative OBV number is scale-dependent nonsense across stocks — only direction shows."""
    obv = _volume_block(_noise(60))["obv"]
    assert set(obv) == {"direction_20d", "confirms_price"}


def test_mfi_is_a_bounded_reading():
    mfi = _volume_block(_noise(80))["mfi_14"]
    assert 0 <= mfi <= 100


def test_volume_facts_do_not_need_a_bandable_history():
    """A symbol too new for a band (35-259 sessions) still gets real volume facts."""
    snap = latest_indicator_snapshot(_noise(40))
    assert snap["ma_200"] is None                              # genuinely no 200-day MA yet
    assert "volume" in snap and snap["volume"]["ratio_to_avg"] > 0


def test_block_is_absent_not_zeroed_when_too_short():
    """Under 20 sessions there is no 20-day average — omit the block, don't fake it."""
    assert _volume_block(_noise(18)) == {}


# --- master-plan-v5 Step 3: pattern volume-confirmation (measured, not asserted) --------------
def _bullish_engulfing(last_volume: float) -> pd.DataFrame:
    """60 sessions ending in a bearish candle then a bullish engulfing on `last_volume`."""
    rng = np.random.default_rng(3)
    base, rows = 100.0, []
    for _ in range(60):
        o = base
        c = base + rng.normal(0, 0.5)
        base = c
        rows.append([o, max(o, c) + 0.5, min(o, c) - 0.5, c, 3e5])
    rows[-2] = [101.0, 101.2, 98.8, 99.0, 3e5]            # bearish
    rows[-1] = [98.5, 101.7, 98.3, 101.5, last_volume]    # bullish, engulfs the prior body
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"])
    df["date"] = [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(len(df))]
    return df


def test_pattern_carries_measured_volume_confirmation():
    """A detected pattern reports volume_confirmed + the up-rate for THAT volume bucket."""
    hit = candlestick_patterns(_bullish_engulfing(9e5), lookback=1)[0]   # last day ~3x avg volume
    assert hit["name"] == "bullish engulfing"
    assert hit["volume_confirmed"] is True
    assert hit["volume_ratio"] > 1
    # the surfaced rate is the measured hivol bucket, NOT the pooled one
    assert hit["up_rate_5d_on_this_volume_pct"] == PATTERN_STATS["bullish engulfing"]["up_rate_5d_hivol"]


def test_weak_volume_pattern_is_labelled_weak():
    """The same pattern on thin volume is volume_confirmed False and cites the lovol bucket."""
    hit = candlestick_patterns(_bullish_engulfing(5e4), lookback=1)[0]   # last day well below avg
    assert hit["volume_confirmed"] is False
    assert hit["up_rate_6m_on_this_volume_pct"] == PATTERN_STATS["bullish engulfing"]["up_rate_6m_lovol"]


def test_volume_confirmation_gap_is_small_by_construction():
    """The finding this whole step rests on: confirmation is ~1pp, so it's context not a signal.

    If a regeneration ever makes the gap large, this fails ON PURPOSE — someone must then revisit
    PATTERNS_NOTE and the prompt before presenting confirmation as a stronger signal.
    """
    for name, s in PATTERN_STATS.items():
        for h in ("5d", "6m"):
            gap = abs(s[f"up_rate_{h}_hivol"] - s[f"up_rate_{h}_lovol"])
            assert gap < 3.0, f"{name} {h}: hivol-lovol gap {gap}pp — reconsider 'context not signal'"


def test_confirmation_omitted_when_volume_history_too_short():
    """Fewer than 20 sessions => no 20-day average => volume_confirmed is not guessed."""
    short = _bullish_engulfing(9e5).tail(15).reset_index(drop=True)
    hits = candlestick_patterns(short, lookback=1)
    assert all("volume_confirmed" not in h for h in hits)
