"""Volatility / risk estimation — master-plan-v6 §5. A SECOND prediction target, held to the same
bar as the five rejected direction inputs.

Direction is near its honest ceiling (five candidate inputs measured and rejected, walk-forward AUC
~0.516). Volatility is a DIFFERENT problem with better empirical grounding: volatility clustering —
calm and turbulent periods each tend to persist — is one of the more replicated findings in
empirical finance. That makes it *plausible*, not proven, and the whole point of this module is to
find out, honestly, with the bar set BEFORE the number is seen.

────────────────────────────────────────────────────────────────────────────────────────────────
THE PRE-REGISTERED BAR (fixed before running — v6 §5's own ground rule, and the lesson of the
sector-ablation mirage: testing enough candidates eventually produces a false positive by chance,
so the acceptance rule must be stated in advance and be strict).

A volatility model SHIPS only if it beats the NAIVE PERSISTENCE BASELINE — "recent realized vol
predicts forward realized vol", the volatility-clustering null — on BOTH of:
    1. walk-forward AUC, winning ≥ 3 of the 4 folds, AND
    2. calibration (ECE), lower on the pooled walk-forward number,
at BOTH horizons (5d and 6m).

Anything short of that is written up as REJECTED in CLAUDE.md, exactly as the five direction
candidates were. A model that merely ties the persistence baseline is NOT a deliverable — it means
"recent vol is already the answer", and we would just quote recent vol.
────────────────────────────────────────────────────────────────────────────────────────────────

The TARGET is binary, so the existing calibration machinery (bands, isotonic calibration, ECE/Brier)
applies unchanged: is forward realized volatility ELEVATED? — defined as forward-h-day realized vol
exceeding the trailing 60-day realized vol by a margin. Banded output only; no raw percentage, same
as direction.

────────────────────────────────────────────────────────────────────────────────────────────────
MEASURED RESULT (2026-07-23, `python -m prediction_engine.train --vol`, walk-forward, per fold,
28-feature model vs the single-feature persistence baseline, 874K/817K rows):

           base AUC   model AUC   ΔAUC (mean)   folds won   base ECE   model ECE   ΔECE (mean)
  5d        ~0.577      ~0.649      +0.0723        4/4        0.0261     0.0181       -0.0079   PASS
  6m        ~0.548      ~0.741      +0.1936        4/4        0.0859     0.0925       +0.0066   FAIL(ece)

VERDICT AGAINST THE PRE-REGISTERED BAR: **REJECT** — the bar required BOTH horizons to clear BOTH
AUC and ECE, and 6m fails on ECE. Not shipped.

But this is NOT the five direction rejections wearing a sixth hat, and the writeup must not pretend
it is. Those failed for absence of signal. Here the RANKING signal is the strongest in the whole
project — the model beats the persistence null in every single fold at both horizons, by +0.07 (5d)
and +0.19 (6m) AUC, and the 6m model AUC of ~0.74 dwarfs the direction model's ~0.52. Volatility
clustering is real and the model captures it decisively. What fails is 6m CALIBRATION: the model
ranks turbulent-vs-calm days far better than the naive baseline, but its stated 6m probabilities are
slightly less honest than the baseline's — the same "6m calibration is the broken part" pattern the
direction model shows, now with volatility.

TWO reasons NOT to ship the 5d band despite it passing cleanly, both grounded in this repo's own
scars:
  1. The bar was pre-registered as "both horizons". Shipping 5d-only NOW — having looked at the
     result and seen which horizon won — is exactly the goalpost-move the §5 ground rule forbids
     ("state the required improvement in advance, not after seeing the number"). The honest route to
     a 5d ship is a FRESH, 5d-scoped pre-registration, not a reinterpretation of this one.
  2. A 4/4 single-seed win is precisely what the VOLUME candidate showed before it evaporated under
     a 3-seed × 4-fold decomposition (train.py, the +volume block). This effect is ~30× larger so it
     is far more likely real — but "far more likely" is not the multi-seed confirmation that killed
     the volume mirage, and that check is cheap.

So the deliverable here is the WRITTEN-DOWN result + the reproducible harness, exactly as §5 asks
when the bar isn't cleanly met. VOL_HORIZONS stays UNWIRED (see test_volatility_bar.py): no artifact
key, no tool, no live band. A future, 5d-scoped, multi-seed-confirmed re-test is well-motivated and
is the honest way to turn this into a shipped feature.
────────────────────────────────────────────────────────────────────────────────────────────────
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import roc_auc_score
from xgboost import XGBClassifier

from prediction_engine.calibration import brier, ece
from prediction_engine.features import FEATURE_COLUMNS

# Horizons match the direction model, so a future volatility_outlook rides beside the direction band.
VOL_HORIZONS = {"5d": 5, "6m": 126}

# "Elevated" = forward vol more than this multiple of the trailing 60-day vol. 1.2 keeps the classes
# reasonably balanced (a strict >1.0 would make ~half the days "elevated" by noise); it is the same
# order of magnitude as a "meaningfully higher, not just wiggling" threshold.
ELEVATED_MULTIPLE = 1.2
TRAIL_WINDOW = 60          # the reference "normal" vol
BASELINE_SHORT = 10        # the recent-vol window the persistence baseline reads
WF_FOLDS = 4

# The acceptance thresholds, as code so a test can assert we didn't move them after seeing results.
BAR_MIN_FOLDS_WON = 3      # of WF_FOLDS, on AUC
BAR_REQUIRE_ECE_IMPROVEMENT = True


def _realized_vol(logret: pd.Series, window: int) -> pd.Series:
    """Trailing rolling standard deviation of daily log returns."""
    return logret.rolling(window).std()


def add_vol_labels(raw: pd.DataFrame) -> pd.DataFrame:
    """Per-symbol forward-vol labels + the persistence-baseline feature, from raw OHLCV.

    Returns a frame keyed by (symbol, date) carrying:
      * label_vol_5d / label_vol_6m  — 1 if forward realized vol > ELEVATED_MULTIPLE × trailing-60,
                                       NaN where the forward window isn't fully known yet;
      * vol_persist                  — the NAIVE baseline score: trailing-10 vol / trailing-60 vol,
                                       i.e. "how elevated is recent vol already?". This is the whole
                                       persistence null — the model has to beat THIS.
    Merged onto the feature frame by (symbol, date) in compare_vol_models.
    """
    frames = []
    for sym, g in raw.groupby("symbol", sort=False):
        g = g.sort_values("date").reset_index(drop=True)
        close = g["close"].astype(float)
        logret = np.log(close).diff()

        trail_60 = _realized_vol(logret, TRAIL_WINDOW)
        trail_short = _realized_vol(logret, BASELINE_SHORT)
        out = pd.DataFrame({"symbol": sym, "date": g["date"]})
        out["vol_persist"] = trail_short / trail_60          # the persistence baseline score

        for name, h in VOL_HORIZONS.items():
            # Forward realized vol over the NEXT h sessions: rolling std ending at t+h, shifted back
            # to t. shift(-h) drops the last h rows to NaN — correct, the future isn't known there.
            fwd_vol = _realized_vol(logret, h).shift(-h)
            label = (fwd_vol > ELEVATED_MULTIPLE * trail_60).astype("float")
            label[fwd_vol.isna() | trail_60.isna()] = np.nan
            out[f"label_vol_{name}"] = label.values
        frames.append(out)
    return pd.concat(frames, ignore_index=True)


def _xgb_score(train, test, label, cols) -> np.ndarray:
    m = XGBClassifier(n_estimators=250, max_depth=4, learning_rate=0.05,
                      subsample=0.8, colsample_bytree=0.8, eval_metric="logloss",
                      random_state=42, n_jobs=-1)
    m.fit(train[cols], train[label])
    return m.predict_proba(test[cols])[:, 1]


def _calibrated(train_scores, train_y, test_scores) -> np.ndarray:
    """Isotonic-calibrate a 1-D score on train, apply to test — so ECE compares like with like."""
    iso = IsotonicRegression(out_of_bounds="clip")
    iso.fit(train_scores, train_y)
    return iso.transform(test_scores)


def _fold_cuts(d: pd.DataFrame, n_folds: int = WF_FOLDS) -> list:
    return [d["date"].quantile(q) for q in np.linspace(0, 1, n_folds + 2)][1:-1]


def compare_vol_models(data: pd.DataFrame, cols: list[str] | None = None) -> dict:
    """Walk-forward, per fold, both horizons: the full-feature MODEL vs the PERSISTENCE BASELINE.

    `data` must already carry the vol labels + `vol_persist` (merged from add_vol_labels) alongside
    the feature columns. Prints a per-fold table and the verdict against the pre-registered bar.

    The baseline is a SINGLE feature (`vol_persist`) — recent vol relative to trailing vol — used
    both as the AUC score directly and, isotonic-calibrated, for ECE. The model is XGBoost on the
    full feature set. Both are scored on the IDENTICAL folds, because a comparison across different
    splits is not a comparison.
    """
    cols = cols or FEATURE_COLUMNS
    results: dict[str, dict] = {}

    print("=" * 82)
    print("VOLATILITY: full-feature MODEL vs the persistence BASELINE — walk-forward, per fold")
    print(f"target: forward vol > {ELEVATED_MULTIPLE}× trailing-{TRAIL_WINDOW}d  |  "
          f"baseline: vol_persist (trail-{BASELINE_SHORT}/trail-{TRAIL_WINDOW})")
    print("=" * 82)

    for horizon in VOL_HORIZONS:
        label = f"label_vol_{horizon}"
        d = data.dropna(subset=[label, "vol_persist"] + cols).sort_values("date")
        base_rate = d[label].mean()
        cuts = _fold_cuts(d)
        print(f"\n[{horizon}]  {len(d):,} rows   base rate elevated: {base_rate*100:.1f}%")
        print(f"  {'fold':<6}{'base AUC':>10}{'model AUC':>11}{'ΔAUC':>9}"
              f"{'base ECE':>10}{'model ECE':>11}{'ΔECE':>9}")

        folds = []
        for i, cut in enumerate(cuts):
            train = d[d["date"] <= cut]
            nxt = cuts[i + 1] if i + 1 < len(cuts) else d["date"].max()
            test = d[(d["date"] > cut) & (d["date"] <= nxt)]
            if len(test) < 500 or train[label].nunique() < 2 or test[label].nunique() < 2:
                continue
            yte = test[label].values

            # AUC — ranking only, so uncalibrated scores are fine and no calibration split is needed.
            base_auc = roc_auc_score(yte, test["vol_persist"].values)
            model_auc = roc_auc_score(yte, _xgb_score(train, test, label, cols))

            # ECE — needs probabilities, so fit on the first 85% of the train block and calibrate on
            # the last 15% (the same inner split train_horizon uses), for BOTH model and baseline.
            inner = train["date"].quantile(0.85)
            base_part, calib_part = train[train["date"] <= inner], train[train["date"] > inner]
            if calib_part[label].nunique() < 2 or len(calib_part) < 200:
                continue
            m = XGBClassifier(n_estimators=250, max_depth=4, learning_rate=0.05,
                              subsample=0.8, colsample_bytree=0.8, eval_metric="logloss",
                              random_state=42, n_jobs=-1)
            m.fit(base_part[cols], base_part[label])
            model_p = _calibrated(m.predict_proba(calib_part[cols])[:, 1],
                                  calib_part[label].values, m.predict_proba(test[cols])[:, 1])
            base_p = _calibrated(calib_part["vol_persist"].values, calib_part[label].values,
                                 test["vol_persist"].values)

            base_ece, model_ece = ece(yte, base_p), ece(yte, model_p)
            folds.append({"base_auc": base_auc, "model_auc": model_auc,
                          "base_ece": base_ece, "model_ece": model_ece,
                          "base_brier": brier(yte, base_p), "model_brier": brier(yte, model_p)})
            print(f"  {i:<6}{base_auc:>10.4f}{model_auc:>11.4f}{model_auc-base_auc:>+9.4f}"
                  f"{base_ece:>10.4f}{model_ece:>11.4f}{model_ece-base_ece:>+9.4f}")

        if not folds:
            print("  (no scorable folds)")
            results[horizon] = {"folds": 0}
            continue
        auc_wins = sum(1 for f in folds if f["model_auc"] > f["base_auc"])
        mean_dauc = float(np.mean([f["model_auc"] - f["base_auc"] for f in folds]))
        mean_dece = float(np.mean([f["model_ece"] - f["base_ece"] for f in folds]))
        pooled_base_ece = float(np.mean([f["base_ece"] for f in folds]))
        pooled_model_ece = float(np.mean([f["model_ece"] for f in folds]))
        print(f"  {'--':<6}{'':>10}{'':>11}{mean_dauc:>+9.4f}"
              f"{pooled_base_ece:>10.4f}{pooled_model_ece:>11.4f}{mean_dece:>+9.4f}")
        print(f"  AUC folds won by model: {auc_wins}/{len(folds)}   "
              f"mean ΔAUC {mean_dauc:+.4f}   mean ΔECE {mean_dece:+.4f}")
        results[horizon] = {
            "folds": len(folds), "auc_wins": auc_wins, "mean_dauc": mean_dauc,
            "mean_dece": mean_dece, "base_rate": float(base_rate),
            "pooled_base_ece": pooled_base_ece, "pooled_model_ece": pooled_model_ece,
        }

    _verdict(results)
    return results


def passes_bar(results: dict) -> bool:
    """True only if EVERY horizon clears the pre-registered bar (AUC folds + ECE), both horizons."""
    if not results or any(r.get("folds", 0) == 0 for r in results.values()):
        return False
    for r in results.values():
        auc_ok = r.get("auc_wins", 0) >= BAR_MIN_FOLDS_WON
        ece_ok = (r.get("mean_dece", 1.0) < 0) if BAR_REQUIRE_ECE_IMPROVEMENT else True
        if not (auc_ok and ece_ok):
            return False
    return True


def _verdict(results: dict) -> None:
    print("\n" + "=" * 82)
    print(f"BAR (pre-registered): model must win ≥{BAR_MIN_FOLDS_WON}/{WF_FOLDS} AUC folds AND lower "
          f"ECE, at BOTH horizons.")
    for h, r in results.items():
        if r.get("folds", 0) == 0:
            print(f"  [{h}] no scorable folds")
            continue
        auc_ok = "PASS" if r["auc_wins"] >= BAR_MIN_FOLDS_WON else "FAIL"
        ece_ok = "PASS" if r["mean_dece"] < 0 else "FAIL"
        print(f"  [{h}] AUC {r['auc_wins']}/{r['folds']} [{auc_ok}]   "
              f"ΔECE {r['mean_dece']:+.4f} [{ece_ok}]")
    print(f"\n  VERDICT: {'SHIP' if passes_bar(results) else 'REJECT'} "
          f"(a tie means the answer is just recent vol — nothing to ship).")
    print("=" * 82)
