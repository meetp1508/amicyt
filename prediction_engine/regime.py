"""Market regime (bull / bear / sideways) — master-plan-v4 "Accuracy 4".

The question this exists to answer: **does the model's calibration hold in a falling market, or
only in the mostly-rising period it was built and eyeballed in?** A model trained on 10 years of a
structurally rising index can look honest in aggregate while being badly overconfident in the
handful of quarters that actually hurt. Pooling every period into one AUC hides exactly that.

So we label each session by what the Nifty was doing, and report accuracy + calibration WITHIN each
label — in training (train.py, on the test split) and in production (evaluate.py, on resolved
predictions).

**This is measurement only: it changes no feature, no model and no band — and that is now a MEASURED
decision, not an unfinished one.** The obvious next move is to condition the band on the regime, and
v4 asked for exactly that ("validate *and calibrate* separately within each regime"). It was built
and tested (`train.py --calibrate`, 2026-07-14) and it came out WORSE at both horizons — 1 of 4
folds at 5d, 2 of 4 at 6m, degrading ECE *and* Brier. Two reasons, both structural:

  * A regime runs for months, so a contiguous calibration window often contains NONE of the regime
    you most need to fix. At 6m the bear slice was EMPTY in 3 of 4 folds.
  * The bull overconfidence is not a calibration bug at all. Given 221 bull sessions to learn from,
    the per-regime calibrator still predicted 73.2% up where the truth was 34.5% — it moved the
    pooled number by 0.2pp. The score->probability map is fine; the TAPE->OUTCOME relationship is
    non-stationary, and fitting the stale one harder is not an improvement.

The full numbers are in train.py above `ablate()`. The regime remains a fact we SHOW the user
(infer._market_regime) and a lens we EVALUATE through — never an input.

The definition is deliberately simple and computable from the Nifty's own close, with no
lookahead — every input is backward-looking, so a session's label uses only data available on that
session:

    bear      drawdown from the running peak >= 10%, or below the 200-DMA with negative 6m momentum
    bull      above the 200-DMA and within 5% of the running peak — trending, near highs
    sideways  everything else: the 5-10% drawdown chop, and dips below the 200-DMA that haven't
              (yet) turned into a real downtrend

The bull threshold is 5%, not the bear threshold of 10%, on purpose. Making them equal collapses
`sideways` to almost nothing (56 of 2,463 real Nifty sessions), which would leave a third class
that never has the rows to be scored — a label that only ever prints "too few to score" is not
measurement, it's decoration. The gap between the two thresholds IS the chop.

`min_periods` is NOT set on the rolling windows, on purpose: the first ~200 sessions have no
200-DMA and are honestly labelled "unknown" rather than assigned a regime on thin data (the same
principle as MIN_SESSIONS in infer.py).
"""

from __future__ import annotations

import pandas as pd

BULL, BEAR, SIDEWAYS, UNKNOWN = "bull", "bear", "sideways", "unknown"
REGIMES = (BULL, SIDEWAYS, BEAR)

DRAWDOWN_BEAR = 0.10      # >=10% off the running peak is a correction, in anyone's language
DRAWDOWN_BULL = 0.05      # within 5% of the peak and above the 200-DMA is a genuine uptrend
MOMENTUM_DAYS = 126       # ~6 months, matching the 6m horizon we most want to segment


def classify_regime(close: pd.Series) -> pd.Series:
    """Label every session bull / bear / sideways / unknown from the market index's close.

    `close` must be ordered oldest-first. Returns a Series aligned to its index.
    """
    close = pd.Series(close).astype(float)

    ma200 = close.rolling(200).mean()
    peak = close.cummax()
    drawdown = 1 - close / peak
    momentum = close.pct_change(MOMENTUM_DAYS)

    above_ma = close > ma200
    regime = pd.Series(SIDEWAYS, index=close.index, dtype=object)
    regime[above_ma & (drawdown < DRAWDOWN_BULL)] = BULL
    regime[(drawdown >= DRAWDOWN_BEAR) | (~above_ma & (momentum < 0))] = BEAR
    regime[ma200.isna()] = UNKNOWN     # no 200-DMA yet — say so rather than guess
    return regime


def regime_by_date(market: pd.DataFrame) -> dict:
    """{date: regime} for a market frame with `date` + `close` columns.

    The lookup both callers need: train.py tags its test rows by as-of date, evaluate.py tags each
    resolved prediction by the date it was made.
    """
    labels = classify_regime(market["close"])
    return dict(zip(market["date"], labels))


def summarize(regimes: pd.Series) -> dict[str, int]:
    """How many sessions fell in each regime — context for reading any per-regime number."""
    counts = regimes.value_counts().to_dict()
    return {r: int(counts.get(r, 0)) for r in (*REGIMES, UNKNOWN)}
