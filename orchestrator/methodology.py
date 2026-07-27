"""The honest numbers, in one place — backs get_methodology (master-plan-v6 §1). ZERO cost.

No network, no database, no LLM call. Every figure below already existed inside the repo — in
`prediction_engine/train.py`'s measured-result blocks, in `model.pkl`'s own metrics, and in
CLAUDE.md's hard rules — and none of it was reachable by a user. This module is the seam that
makes "how accurate are you really?" answerable with the real number instead of a dodge.

WHY A MODULE OF CONSTANTS RATHER THAN A LIVE READ. Most of this *is* read live from the shipped
artifact (see `_from_artifact`), because a retrain must never leave the published accuracy stale.
But three classes of figure cannot be: the walk-forward ECEs and the ensemble's walk-forward AUC
come from `train.py --calibrate` / `--compare-models`, which are separate measurement runs whose
output is recorded in comments, not saved into model.pkl. Those are transcribed here WITH the
command that reproduces them, so a reader can re-derive any number we publish. A figure with no
stated provenance is exactly the kind of confident unverifiable claim this whole page exists to
argue against.

The asymmetry is deliberate and matches CLAUDE.md hard-rule #2: what can be checked live, is.

`tests/test_methodology.py` pins the artifact-derived half against model.pkl and the rejected-input
half against `features.FEATURE_COLUMNS`, so a retrain or a shipped candidate that contradicts this
page fails the suite rather than quietly publishing a lie.
"""

from __future__ import annotations

from typing import Any

# ── Provenance for the figures that are NOT in model.pkl ──────────────────────────────────────
# Each of these was produced by a real measurement run whose full output is recorded in the
# comment blocks of prediction_engine/train.py. The command re-derives it locally (no network).
_CMD_COMPARE = "python -m prediction_engine.train --compare-models"
_CMD_CALIBRATE = "python -m prediction_engine.train --calibrate"
_CMD_ABLATE = "python -m prediction_engine.train --ablate"

# Walk-forward AUC of the learner each horizon ACTUALLY SHIPS.
#
# This is subtler than it looks, and getting it wrong would overstate us. model.pkl stores a
# `wf_auc` per horizon, but train_horizon computes it with the DEFAULT scorer (_xgb_probs) — so
# for 6m, which ships the ensemble, the stored 0.5165 is the single-XGBoost number, not the
# shipped model's. The ensemble's own walk-forward AUC comes from --compare-models. We publish
# the shipped learner's figure and name the baseline it beat, so neither is mistaken for the other.
SHIPPED_WALK_FORWARD_AUC = {
    "5d": {
        "learner": "single XGBoost",
        "walk_forward_auc": 0.5136,
        "folds_won_vs_alternative": "2 of 4",
        "note": ("The ensemble was tested here too and gained +0.0001 across 2 of 4 folds — a coin "
                 "flip, so 5d stays a single XGBoost."),
        "source": _CMD_COMPARE,
    },
    "6m": {
        "learner": "ensemble (XGBoost + LightGBM + logistic regression, averaged)",
        "walk_forward_auc": 0.5320,
        "baseline_it_beat": {"learner": "single XGBoost", "walk_forward_auc": 0.5165},
        "folds_won_vs_alternative": "3 of 4",
        "note": ("+0.0155 over the single XGBoost. This is a RANKING gain (AUC). It does not fix "
                 "calibration, which is the part that is actually broken — see `calibration`."),
        "source": _CMD_COMPARE,
    },
}

# The single time-ordered 70/15/15 test split, kept ONLY to show the gap. Publishing the
# single-split number alone would be the single most flattering thing we could truthfully say,
# and it is the least honest: 6m reads 0.578 on one lucky window and 0.532 walk-forward.
SINGLE_SPLIT_IS_OPTIMISTIC = (
    "A single test split can be a lucky window. Ours is: the 6-month model scores AUC 0.578 on it "
    "and 0.532 walk-forward across four folds. Walk-forward is the number we publish, because it "
    "is the one that survives being measured more than once."
)

# Pooled walk-forward calibration error. THE most important number on this page, and the least
# flattering — the 6m figure is far worse than the reliability diagram from the single split implies.
CALIBRATION = {
    "metric": "ECE (expected calibration error) — how far the stated likelihood sits from the "
              "realized frequency. 0 is perfect; lower is better.",
    "walk_forward_ece": {"5d": 0.0636, "6m": 0.2699},
    "reading": (
        "The 5-day bands are roughly calibrated. THE 6-MONTH BANDS ARE NOT: an ECE of ~0.27 "
        "walk-forward means the 6-month likelihoods are materially off, much worse than the "
        "single-split reliability diagram suggests. Treat a 6-month band as a weak hint, not a "
        "measurement."
    ),
    "source": _CMD_CALIBRATE,
}

# Why `direction` is null inside the even-chance band. Read live from model.pkl by _from_artifact()
# — this text explains what those numbers MEAN, and the numbers themselves are not hardcoded.
REGIME_HONESTY = (
    "Segmented by market regime, the 6-month model's directional calls in a RISING market were "
    "right less often than a coin flip, while it went on saying 'up'; in a falling market it was "
    "right about seven times in ten. Pooled, those two errors cancel and the calibration looks "
    "fine — which is exactly how a broken thing hides. So inside the 'Roughly an even chance' "
    "band the model now reports NO direction at all, and the assistant is forbidden from "
    "manufacturing a lean from it. A hedge word does not make an unfounded claim honest."
)

# Per-regime calibration looked like the obvious fix for the gap above. It was measured, and it lost.
REGIME_CALIBRATION_VERDICT = {
    "status": "tested and rejected",
    "measured": "2026-07-14",
    "result": {"5d": "ECE 0.0636 -> 0.0835, won 1 of 4 folds",
               "6m": "ECE 0.2699 -> 0.2785, won 2 of 4 folds"},
    "why": ("Worse at both horizons on both metrics. Two structural reasons: a regime runs for "
            "months, so a contiguous calibration window often contains none of it (at 6m the bear "
            "slice was empty in 3 of 4 folds); and the overconfidence is not a calibration bug at "
            "all — the tape-to-outcome relationship is non-stationary, so fitting the stale one "
            "harder degrades out of sample."),
    "source": _CMD_CALIBRATE,
}

# ── The five rejected inputs ──────────────────────────────────────────────────────────────────
# Each was proposed, measured against walk-forward AUC, and dropped. Several ship as DISPLAY-ONLY
# facts, which is a different thing from being a model input and is stated as such.
REJECTED_INPUTS = [
    {
        "candidate": "Sector-relative momentum",
        "measured": "2026-07-09, re-tested 2026-07-12",
        "verdict": "rejected",
        "reason": ("Momentum vs the stock's own sector index is noise (5d p=0.50, 6m p=0.46). A "
                   "later ablation appeared to favour it, but decomposing the set showed the whole "
                   "gain came from a static 'this sector has an NSE index' flag — a proxy for being "
                   "a large, liquid index constituent. The model was learning which stocks are big, "
                   "not sector strength. That is a selection artifact, and it would have made our "
                   "edge a size bet in a sector costume."),
        "still_shipped_as": "a display-only fact (`sector_relative`)",
        "source": _CMD_ABLATE,
    },
    {
        "candidate": "Candlestick patterns",
        "measured": "2026-07-09",
        "verdict": "rejected",
        "reason": ("5d -0.0005, 6m -0.0036 walk-forward AUC. Separately, the textbook NAMES are "
                   "unearned: measured over ~1.03M sessions a 'bullish engulfing' precedes a "
                   "BELOW-average 5-day up-rate (49.63% vs a 50.99% baseline)."),
        "still_shipped_as": ("a display-only fact carrying its MEASURED up-rate and edge, with no "
                             "'bullish'/'bearish' label attached"),
        "source": _CMD_ABLATE,
    },
    {
        "candidate": "India VIX",
        "measured": "2026-07-12",
        "verdict": "rejected",
        "reason": ("Not merely no better — measurably worse at both horizons (5d -0.0045, 6m "
                   "-0.0060), winning only 1 of 4 folds each. A weak learner handed a noisy "
                   "market-wide input mostly learns the noise."),
        "still_shipped_as": ("a display-only fact (`volatility_regime`) with its 1-year percentile "
                             "— it tells you how much weight a technical signal deserves today"),
        "source": _CMD_ABLATE,
    },
    {
        "candidate": "Per-regime calibration",
        "measured": "2026-07-14",
        "verdict": "rejected",
        "reason": REGIME_CALIBRATION_VERDICT["why"],
        "still_shipped_as": "a display-only fact (`market_regime`)",
        "source": _CMD_CALIBRATE,
    },
    {
        "candidate": "Volume signals (MFI, CMF, OBV slope, VWAP distance)",
        "measured": "2026-07-22",
        "verdict": "rejected",
        "reason": ("The cleanest-looking candidate yet — a single-seed ablation read +0.0023 at 5d "
                   "winning 4 of 4 folds. It did not survive decomposition: across 3 seeds x 4 "
                   "folds the gain collapsed to +0.0004 (6 of 12 folds, t=0.75). The baseline "
                   "itself moved by as much on the seed alone. It was a lucky seed."),
        "still_shipped_as": ("display-only facts — the volume/OBV/MFI snapshot, pattern "
                             "volume-confirmation, and the thin-liquidity caveat"),
        "source": _CMD_ABLATE,
    },
]

WHY_BANDS_NOT_PERCENTAGES = (
    "The model computes a calibrated probability internally, and you are never shown it. That is "
    "deliberate. A number like '68%' reads as a measurement, and at the accuracy above it is not "
    "one — the walk-forward calibration error at 6 months is ~0.27, so a published '68%' could "
    "honestly be anywhere from a coin flip to near-certain. A band says the same thing without "
    "implying a precision we do not have. Everything else the assistant tells you — price, RSI, "
    "moving averages, P/E, ROE, revenue — is a real current fact and is always quoted exactly, so "
    "you can check it yourself. The band is the only deliberately soft thing in any answer."
)

HONEST_CEILING = (
    "Expect high-50s to mid-60s percent on the best 6-month calls, not 80%+. Our walk-forward AUC "
    "is barely above 0.5, i.e. barely above chance. This is a technical-only model predicting "
    "ABSOLUTE direction of a single stock, which is close to the hardest version of the problem "
    "and matches what decades of market-efficiency research would predict. Five candidate inputs "
    "have now been tested and rejected; that is not bad luck, it is the ceiling. If this system "
    "ever showed sustained 80%+ on 6-month direction, the correct response would be to hunt for a "
    "lookahead bug, not to trust it."
)

WHAT_IT_CANNOT_DO = [
    "It does not place trades, and it never will — this is analysis only.",
    "It cannot tell you what a stock will be worth. No price targets, ever.",
    "It has no private information: every figure comes from a public source it names.",
    "It cannot see a corporate action, an earnings surprise, or a news event before it happens.",
    "A stock listed too recently gets NO band at all rather than a confident-looking guess.",
]


def _from_artifact() -> dict[str, Any]:
    """The half of this page read LIVE from the shipped model, so a retrain can't leave it stale.

    Best-effort: if model.pkl is missing (a checkout that hasn't trained yet), the page still
    renders with the static half. Returning a partial, honest payload beats raising inside the one
    tool whose entire job is to be trustworthy about limitations.
    """
    try:
        from prediction_engine.infer import BAND_THRESHOLDS, MIN_SESSIONS, _load_model

        model = _load_model()
        metrics = model.get("metrics") or {}
        bull = ((metrics.get("6m") or {}).get("by_regime") or {}).get("bull") or {}
        bear = ((metrics.get("6m") or {}).get("by_regime") or {}).get("bear") or {}

        def _pct(value: Any) -> float | None:
            return None if value is None else round(float(value) * 100, 1)

        return {
            "model_version": model.get("version"),
            "trained_at": model.get("trained_at"),
            "training_universe": model.get("universe"),
            "feature_count": len(model.get("features") or []),
            # ORDERED BAND NAMES ONLY — the numeric cut-points are deliberately withheld, and
            # that is not an oversight or a verify.py workaround. Publishing "Very likely = >=90%"
            # hands the reader a lookup table for converting every future band back into a
            # percentage, which is the precise false precision hard-rule #1 exists to prevent —
            # and which a walk-forward calibration error of ~0.27 at 6m makes indefensible. The
            # ordering is the honest, useful part: it says these are rungs on a ladder, not
            # measurements. Saying so out loud is more transparent than a number we can't stand
            # behind.
            "bands_most_to_least_likely": [band for _threshold, band in BAND_THRESHOLDS],
            "bands_note": ("The internal probability cut-points behind these labels are not "
                           "published, on purpose: quoting them would let any band be read back "
                           "as a percentage, and the calibration error above says that precision "
                           "is not real. The ladder's ORDER is the honest content."),
            "minimum_price_history_sessions": MIN_SESSIONS,
            "six_month_by_regime": {
                "rising_market": {"directional_accuracy_pct": _pct(bull.get("accuracy")),
                                  "model_said_up_pct": _pct(bull.get("mean_predicted")),
                                  "actually_went_up_pct": _pct(bull.get("actual_up_rate"))},
                "falling_market": {"directional_accuracy_pct": _pct(bear.get("accuracy")),
                                   "model_said_up_pct": _pct(bear.get("mean_predicted")),
                                   "actually_went_up_pct": _pct(bear.get("actual_up_rate"))},
                "reading": REGIME_HONESTY,
            },
        }
    except Exception as e:
        return {"artifact_read_failed": str(e),
                "note": "The shipped model could not be read; the measured results below still hold."}


def methodology() -> dict[str, Any]:
    """The full transparency payload: how this works, how accurate it really is, what it can't do.

    Takes no arguments and touches nothing external. Safe to call on any turn.
    """
    return {
        "what_this_is": (
            "An Indian-market analysis assistant. A general-purpose language model supplies the "
            "words; every number comes from a tool that fetched it from a named public source. "
            "The language model is not fine-tuned and has no market knowledge of its own that we "
            "rely on — if a tool did not return it, the assistant is not supposed to assert it."
        ),
        "model": _from_artifact(),
        "accuracy": {
            "headline": ("Walk-forward AUC is about 0.51-0.53 — barely above chance. That is the "
                         "honest number, and we publish it rather than the flattering one."),
            "shipped_walk_forward_auc": SHIPPED_WALK_FORWARD_AUC,
            "single_split_caveat": SINGLE_SPLIT_IS_OPTIMISTIC,
            "ceiling": HONEST_CEILING,
        },
        "calibration": CALIBRATION,
        "per_regime_calibration": REGIME_CALIBRATION_VERDICT,
        "why_bands_not_percentages": WHY_BANDS_NOT_PERCENTAGES,
        "rejected_inputs": REJECTED_INPUTS,
        "rejected_inputs_count": len(REJECTED_INPUTS),
        "what_it_cannot_do": WHAT_IT_CANNOT_DO,
        "note": (
            "Relay these figures to the user PLAINLY and do not soften them. If asked how accurate "
            "the predictions are, give the walk-forward AUC and say it is barely above chance. Do "
            "not claim a higher number, do not describe the system as reliable, and do not invent "
            "any figure that is not in this payload."
        ),
    }
