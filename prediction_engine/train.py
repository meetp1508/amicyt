"""Model training — one calibrated XGBoost model per horizon (Step 2).

Offline, one-off job. Fetches ~Nifty 200 daily history via yfinance into a LOCAL parquet
(never Supabase — see CLAUDE.md), builds normalized features + up/down labels per horizon,
does a strict TIME-ORDERED train/calibration/test split (no shuffling — the anti-lookahead
discipline), fits XGBoost, calibrates it, and reports accuracy/AUC + a reliability diagram.

Output: prediction_engine/model.pkl  and  prediction_engine/data/reliability_<h>.png

Honesty guard (CLAUDE.md #7): sustained >80% accuracy on the 6m horizon is a lookahead-bias
bug to hunt, not a result to trust — the script warns loudly if it sees it.
"""

from __future__ import annotations

import datetime as dt
import warnings
from functools import lru_cache
from pathlib import Path

import joblib
import matplotlib
import numpy as np
import pandas as pd
import yfinance as yf
from sklearn.calibration import CalibratedClassifierCV, calibration_curve
from sklearn.frozen import FrozenEstimator
from sklearn.metrics import accuracy_score, roc_auc_score
from xgboost import XGBClassifier

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from data_pipeline.sectors import full_sector_map, registry  # noqa: E402
from prediction_engine.regime import REGIMES, regime_by_date  # noqa: E402
from prediction_engine.calibration import (  # noqa: E402
    CALIB_METHOD, CALIB_QUANTILE, MIN_CALIB_ROWS, brier, ece, fit_regime_calibrators,
    per_regime_errors, predict_by_regime,
)
from prediction_engine.ensemble import AveragingEnsemble  # noqa: E402
from prediction_engine.features import (  # noqa: E402
    ALL_FEATURE_COLUMNS, CANDLE_COLUMNS, FEATURE_COLUMNS, SECTOR_COLUMNS, VIX_COLUMNS,
    VOLUME_COLUMNS, compute_features, market_features, sector_features, vix_features,
)

warnings.filterwarnings("ignore")

HORIZONS = {"5d": 5, "6m": 126}          # label horizon in trading days
BASE_VERSION = "nifty500-v4"             # v4: 6m is an ensemble (see ENSEMBLE_HORIZONS); 28 features
NEW_VERSION = "nifty500-v4x"             # an experimental feature set (--features=...), not shipped

# WHICH HORIZONS SHIP THE ENSEMBLE (master-plan-v4 "Accuracy 3").
#
# MEASURED 2026-07-12 (`--compare-models`, walk-forward, per fold, 28-feature baseline):
#         xgb      ensemble   delta      folds won
#   5d    0.5136   0.5137     +0.0001    2/4   -> single XGBoost (no edge; the folds are a coin flip)
#   6m    0.5165   0.5320     +0.0155    3/4   -> ENSEMBLE  (per-fold: +.029 +.024 -.011 +.020)
#
# So the ensemble ships for 6m ONLY. model.pkl has always held one model per horizon, so mixing
# them costs nothing at inference. Adopting it for 5d as well would be exactly the mean-chasing the
# v3 sector ablation warns about — 2/4 folds and +0.0001 is not a result.
#
# HONEST CAVEAT: +0.0155 is a ranking (AUC) gain. The band a user actually sees comes from the
# CALIBRATED probability, and the per-regime report (v4 "Accuracy 4") shows calibration is the
# broken part — 6m is ~17pp overconfident in a bull tape. The ensemble does not fix that, and was
# not expected to.
ENSEMBLE_HORIZONS = {"6m": "ensemble(xgb+lgbm+logreg)"}

# WHICH HORIZONS SHIP A PER-REGIME CALIBRATOR (master-plan-v4 "Accuracy 4", the calibrate half).
#
# Empty = nobody. It stays empty until `--calibrate` produces a cross-fold win, on exactly the terms
# ENSEMBLE_HORIZONS above had to meet. The per-regime report says 6m is ~17pp overconfident in a
# bull tape, which is a real defect and a tempting one to "fix" — but the pull to fix it is not
# evidence that fixing it this way works, and three candidates (sector-relative, candlesticks, VIX)
# have already failed this bar. MEASURED RESULT is recorded below compare_calibration().
REGIME_CALIBRATED_HORIZONS: set[str] = set()

MARKET_TICKER = "^NSEI"                  # Nifty 50, for market-relative features
MARKET_KEY = "__MARKET__"                # its row label inside raw_ohlcv.parquet
VIX_TICKER = "^INDIAVIX"                 # India VIX — v4 candidate input (ablation-gated)
VIX_KEY = "__VIX__"
# The market-wide series every training run needs, whatever the universe. _top_up_indices() adds
# any of these the cached parquet predates, so a new one costs ONE fetch, not a 500-symbol crawl.
_INDEX_TARGETS = ((MARKET_KEY, MARKET_TICKER), (VIX_KEY, VIX_TICKER))
WF_FOLDS = 4                             # walk-forward evaluation folds (expanding window)
HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
UNIVERSE_CSV = HERE / "universe_nifty500.csv"
RAW_PARQUET = DATA_DIR / "raw_ohlcv.parquet"      # raw OHLCV cache — network only on --refetch
TRAINING_PARQUET = DATA_DIR / "training.parquet"  # derived feature frame — rebuilt locally
MODEL_PATH = HERE / "model.pkl"
HISTORY_PERIOD = "10y"                    # per-symbol history depth from yfinance

# The feature sets the ablation compares. Baseline must stay first (it's the bar to beat).
#
# MEASURED RESULT (2026-07-09, `--ablate`, walk-forward AUC, 873K rows) — don't redo this blind:
#           5d                       6m
#   baseline  0.5145                 0.5149
#   +sector   0.5142  (-0.0003)      0.5179  (+0.0030)
#   +candles  0.5140  (-0.0005)      0.5113  (-0.0036)
#   +both     0.5145  (-0.0000)      0.5176  (+0.0027)
#
# The lone apparent win (+sector @ 6m) does NOT survive scrutiny. Per-fold, baseline is
# [.506 .507 .509 .538]; the sector-relative features ALONE (sect_excess_*, no flag) score
# [.499 .507 .507 .536] — worse in every fold. The "+sector" gain rides entirely on one fold
# (+0.011 on fold 2); paired t~1.0, p~0.38, and fold spread (.495-.538) is 10x the effect.
# => Both sets DROPPED from the model; model.pkl stays nifty500-v3 (28 baseline features).
# Sector-relative momentum and candlestick patterns still ship as DISPLAY-ONLY facts
# (infer.predict -> sector_relative / indicators.patterns), which is where their value is.
# Re-testing is now cheap: raw_ohlcv.parquet means `--ablate` needs no network.
#
# MEASURED RESULT (2026-07-12, master-plan-v4, `--ablate --rebuild`, walk-forward AUC, 876K rows).
# NOTE the dataset is NOT the one the v3 block above was measured on: it now runs ~7 sessions later
# (876,445 rows vs 873,205), which is why the untouched baseline reads 0.5136/0.5165 here rather
# than 0.5145/0.5149. Compare rows only WITHIN a block.
#           5d                          6m
#   baseline  0.5136                    0.5165
#   +vix      0.5091  (-0.0045, 1/4)    0.5104  (-0.0060, 1/4)      <- DROPPED
#
# => INDIA VIX AS A MODEL INPUT IS REJECTED. Not "no better" — measurably WORSE at both horizons,
#    winning only 1 of 4 folds each. It is the third candidate (after sector-relative and
#    candlesticks) to fail this bar, which is what hard-rule #7 predicts: the technical-only
#    ceiling is low, and a weak learner given a noisy market-wide input mostly learns the noise.
#    VIX still ships as a DISPLAY-ONLY fact (infer._vix_regime -> volatility_regime), where its
#    value is real: it tells the reader how much weight a technical signal deserves today.
#
# RESOLVED (2026-07-12): "+sector" reads KEEP on the single-seed ablation above, contradicting v3.
# The deliberate re-test — 3 seeds x 4 folds, paired t-test, and the set DECOMPOSED — shows why,
# and it is not what it looks like:
#
#                        5d                              6m
#   +sector          +0.0014  p=0.000  REAL          +0.0059  p=0.024  REAL
#   +sector_only     +0.0004  p=0.500  NOISE         +0.0012  p=0.456  NOISE   <- momentum, no flag
#   +flag_only       +0.0007  p=0.004  REAL          +0.0052  p=0.007  REAL    <- the flag ALONE
#
# Sector-relative MOMENTUM is noise at both horizons, exactly as v3 concluded. The whole gain comes
# from `has_sector_index` — a STATIC per-stock binary meaning "this stock's sector has an NSE
# index", i.e. a proxy for being a large, liquid index constituent. The model was not learning
# sector strength; it was learning WHICH STOCKS ARE BIG. That is a selection/period artifact (large
# caps happened to behave differently in this sample), it tells the user nothing checkable, and it
# would make the model's "edge" a size bet wearing a sector costume.
#
# => STILL DROPPED, now for a proven reason rather than a suspected one. Sector-relative momentum
#    remains a DISPLAY-ONLY fact (infer._sector_relative), which is where its value is.
#
# v4 adds "+vix" (India VIX level z-score, an elevated flag, and a momentum×volatility
# interaction) on the same terms: it ships only if it beats baseline on walk-forward AUC in MOST
# FOLDS. See the ENSEMBLE result recorded below `compare_models()`.
#
# MEASURED RESULT (2026-07-22, master-plan-v5, `--ablate --rebuild`, walk-forward AUC, 874K/816K
# rows). "+volume" = the FOUR new volume signals (mfi_14, cmf_20, obv_slope_20, vwap_dist_20);
# note volume_ratio was already a baseline feature, so this is the NEW volume information only.
#           5d                          6m
#   baseline  0.5136                    0.5165
#   +volume   0.5159  (+0.0023, 4/4)    0.5150  (-0.0015, 2/4)
#
# The single-seed ablation read KEEP at 5d — the CLEANEST candidate result yet (all 4 folds, and
# volume genuinely should matter more short-term). IT DID NOT SURVIVE DECOMPOSITION. Re-run across
# 3 seeds x 4 folds, per-feature (the sector-saga protocol), the 5d win EVAPORATES:
#           5d mean Δ   folds won   t          6m mean Δ
#   +volume  +0.0004     6/12       0.75       -0.0001
#   +mfi     +0.0004     7/12       1.72       -0.0002      <- best single feature, still n.s.
#   +cmf     +0.0002     6/12       0.44       -0.0004
#   +obv     +0.0001     4/12       0.17       -0.0008
#   +vwap    +0.0001     4/12       0.22       +0.0008
# The baseline itself moved 0.5136 -> 0.5144 just from the seed, i.e. seed variance ~= the whole
# "effect". The 4/4 single-seed win was a LUCKY SEED, exactly the mirage the sector ablation warns
# about — decomposed, +volume at 5d is noise (6/12 folds, t=0.75) and the best single feature (MFI)
# is not significant (t=1.72, 7/12). At 6m it is flatly nothing.
#
# => VOLUME AS A MODEL INPUT IS REJECTED — the FIFTH candidate to fail this bar, after sector-
#    relative momentum, candlesticks, India VIX and per-regime calibration. Model.pkl stays
#    nifty500-v4 (28 features). The volume signals still ship as DISPLAY-ONLY FACTS: the indicator
#    snapshot's volume/OBV/MFI block (v5 Step 2), pattern volume-confirmation (Step 3) and the
#    liquidity caveat (Step 4) — which is where volume's real value is. A negative result written
#    down is a deliverable: it stops the next person re-running a lucky single seed and believing it.
FEATURE_SETS = {
    "baseline": FEATURE_COLUMNS,
    "+sector": FEATURE_COLUMNS + SECTOR_COLUMNS,
    "+candles": FEATURE_COLUMNS + CANDLE_COLUMNS,
    # Spelled out, NOT ALL_FEATURE_COLUMNS: that constant grew VIX columns in v4, which would have
    # silently redefined the set this row's measured numbers above refer to.
    "+both": FEATURE_COLUMNS + SECTOR_COLUMNS + CANDLE_COLUMNS,
    "+vix": FEATURE_COLUMNS + VIX_COLUMNS,
    # master-plan-v5: the new volume signals (mfi, cmf, obv-slope, vwap-distance) on the same terms
    # as every other candidate — ships to the model ONLY on a most-folds walk-forward AUC win.
    "+volume": FEATURE_COLUMNS + VOLUME_COLUMNS,
}

# The columns whose warmup NaNs define WHICH ROWS the dataset has (see build_dataset). Frozen at
# the pre-v4 set on purpose: if a new candidate's NaNs could delete rows, the baseline it is being
# compared against would move underneath it, and the measurement would be meaningless. Adding a
# candidate to FEATURE_SETS must NEVER change this.
DATASET_COLUMNS = FEATURE_COLUMNS + SECTOR_COLUMNS + CANDLE_COLUMNS


# --------------------------------------------------------------------------- data
def _load_universe() -> list[str]:
    syms = pd.read_csv(UNIVERSE_CSV)["symbol"].str.upper().str.strip()
    return sorted(set(syms))              # dedupe


def _fetch_daily(ticker: str) -> pd.DataFrame | None:
    """Fetch a ticker's daily history as a clean date/OHLCV frame (or None)."""
    raw = yf.Ticker(ticker).history(
        period=HISTORY_PERIOD, interval="1d", auto_adjust=False, actions=False)
    if raw is None or raw.empty or len(raw) < 260:
        return None
    df = raw.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].copy()
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    df["date"] = [ts.date() for ts in raw.index[: len(df)]]
    return df


def _top_up_indices(raw: pd.DataFrame) -> pd.DataFrame:
    """Add any REQUIRED index the cached parquet predates, without a 500-symbol re-crawl.

    The raw cache is expensive to rebuild (a ~500-ticker yfinance crawl) but a newly-required
    INDEX is a single ticker — so top it up in place. Added for v4's India VIX candidate feature:
    without this, evaluating one new market-wide input would have meant refetching everything.
    """
    have = set(raw["symbol"].unique())
    missing = [(k, t) for k, t in _INDEX_TARGETS if k not in have]
    if not missing:
        return raw

    print(f"Raw cache is missing {[k for k, _ in missing]} — fetching just those...")
    frames = []
    for key, ticker in missing:
        try:
            df = _fetch_daily(ticker)
        except Exception as e:
            print(f"  ! {key} ({ticker}) failed: {e}")
            continue
        if df is None:
            print(f"  ! {key} ({ticker}) returned nothing")
            continue
        df["symbol"] = key
        frames.append(df)
        print(f"  {key}: {len(df):,} rows")
    if not frames:
        return raw

    raw = pd.concat([raw, *frames], ignore_index=True)
    raw.to_parquet(RAW_PARQUET)
    print(f"Raw cache topped up -> {len(raw):,} rows")
    return raw


def build_raw(force: bool = False) -> pd.DataFrame:
    """Fetch + cache RAW OHLCV for the universe, the market index and every sector index.

    This is the ONLY networked step. Caching raw candles (rather than only derived features) means
    a later FEATURE_COLUMNS change is a pure local recompute — no 500-symbol yfinance re-fetch.
    Rows are keyed by `symbol`: a stock's ticker, MARKET_KEY for Nifty, VIX_KEY for India VIX, or
    the sector index's canonical name (NIFTY_BANK, ...).
    """
    DATA_DIR.mkdir(exist_ok=True)
    if RAW_PARQUET.exists() and not force:
        print(f"Using cached raw OHLCV {RAW_PARQUET}")
        raw = pd.read_parquet(RAW_PARQUET)
        raw["date"] = pd.to_datetime(raw["date"]).dt.date
        return _top_up_indices(raw)

    targets: list[tuple[str, str]] = list(_INDEX_TARGETS)
    targets += [(r["symbol"], r["yf_ticker"]) for r in registry()]      # 13 sector indices
    targets += [(s, f"{s}.NS") for s in _load_universe()]

    print(f"Fetching raw OHLCV for {len(targets)} tickers via yfinance (one-time)...")
    frames, ok, fail = [], 0, []
    for i, (key, ticker) in enumerate(targets, 1):
        try:
            df = _fetch_daily(ticker)
        except Exception:
            df = None
        if df is None:
            fail.append(key)
        else:
            df["symbol"] = key
            frames.append(df)
            ok += 1
        if i % 25 == 0:
            print(f"  {i}/{len(targets)} fetched (ok={ok}, failed={len(fail)})")
    print(f"Raw fetch done: {ok} usable, {len(fail)} failed{': ' + ','.join(fail) if fail else ''}")

    raw = pd.concat(frames, ignore_index=True)
    raw.to_parquet(RAW_PARQUET)
    print(f"Cached raw OHLCV: {len(raw):,} rows -> {RAW_PARQUET}")
    return raw


def _labelled(df: pd.DataFrame) -> pd.DataFrame:
    """Attach per-horizon up/down labels (NaN where the future isn't known yet)."""
    for name, h in HORIZONS.items():
        df[f"label_{name}"] = (df["close"].shift(-h) > df["close"]).astype("float")
        df.loc[df["close"].shift(-h).isna(), f"label_{name}"] = np.nan
    return df


def build_dataset(force: bool = False, refetch: bool = False) -> pd.DataFrame:
    """Compute (and cache) the full feature frame from the raw OHLCV cache. Local, no network."""
    DATA_DIR.mkdir(exist_ok=True)
    if TRAINING_PARQUET.exists() and not force and not refetch:
        print(f"Using cached dataset {TRAINING_PARQUET}")
        return pd.read_parquet(TRAINING_PARQUET)

    raw = build_raw(force=refetch)
    by_symbol = {s: g.sort_values("date").reset_index(drop=True)
                 for s, g in raw.groupby("symbol", sort=False)}

    if MARKET_KEY not in by_symbol:
        raise RuntimeError(f"raw cache missing the market index {MARKET_TICKER}")
    market_feats = market_features(by_symbol[MARKET_KEY])
    # India VIX (v4 candidate). Absent => the VIX columns come out NaN, which only matters if you
    # actually train on the '+vix' set; the baseline is untouched either way.
    vix_feats = vix_features(by_symbol[VIX_KEY]) if VIX_KEY in by_symbol else None
    print(f"India VIX frame: {'yes' if vix_feats is not None else 'MISSING (VIX sets will be NaN)'}")

    # One sector frame per sector index, computed once and joined onto each of its constituents.
    sector_frames: dict[str, pd.DataFrame] = {}
    for r in registry():
        if r["symbol"] in by_symbol:
            sector_frames[r["sector"]] = sector_features(by_symbol[r["symbol"]])
    sym_to_sector = full_sector_map()
    print(f"Sector frames: {len(sector_frames)} | symbol->sector entries: {len(sym_to_sector)}")

    index_keys = {MARKET_KEY, VIX_KEY} | {r["symbol"] for r in registry()}
    stocks = [s for s in by_symbol if s not in index_keys]
    print(f"Computing features for {len(stocks)} symbols (local)...")

    frames, with_sector = [], 0
    for i, sym in enumerate(stocks, 1):
        sector = sym_to_sector.get(sym)
        sfeat = sector_frames.get(sector)              # None => market fallback inside compute_features
        if sfeat is not None:
            with_sector += 1
        try:
            f = compute_features(by_symbol[sym], market_feats,
                                 sector_feats=sfeat, has_sector_index=sfeat is not None,
                                 vix_feats=vix_feats)
            f = _labelled(f)
        except Exception:
            continue
        f["symbol"] = sym
        frames.append(f)
        if i % 100 == 0:
            print(f"  {i}/{len(stocks)} featurized")
    print(f"Symbols with a real sector index: {with_sector}/{len(stocks)} "
          f"({with_sector/max(len(stocks),1)*100:.0f}%) — the rest use the market fallback.")

    cols = ["date", "symbol"] + ALL_FEATURE_COLUMNS + [f"label_{h}" for h in HORIZONS]
    data = pd.concat(frames, ignore_index=True)[cols]
    # Drop indicator-warmup rows — on DATASET_COLUMNS, never on ALL_FEATURE_COLUMNS.
    #
    # This used to say ALL_FEATURE_COLUMNS, which is a latent trap: a CANDIDATE feature drags its
    # own warmup NaNs in, so merely *offering* the model a new input could delete rows from the
    # dataset the INCUMBENT is measured on — and a baseline that moves when you add a candidate
    # makes the comparison meaningless. Pinning the dataset to the pre-v4 columns means:
    # ADDING A CANDIDATE CAN NEVER CHANGE THE BASELINE'S ROWS.
    #
    # Honesty about the size of this: for v4's VIX columns it is a NO-OP, verified — VIX's 252-day
    # z-score warmup is fully covered by mom_12_1's existing 252-day warmup, so row count and every
    # ablation AUC came out bit-identical before and after this change. It is a guard against the
    # NEXT candidate (a 500-day feature would have silently truncated the baseline), not a fix for
    # an observed bug. Candidates may now carry NaNs, which XGBoost/LightGBM handle natively and the
    # ensemble's logistic member imputes — honest, since a feature that isn't computable yet
    # genuinely has no information to give.
    data = data.dropna(subset=DATASET_COLUMNS)
    data = data.sort_values("date").reset_index(drop=True)
    data.to_parquet(TRAINING_PARQUET)
    print(f"Cached dataset: {len(data):,} rows x {len(ALL_FEATURE_COLUMNS)} features "
          f"-> {TRAINING_PARQUET}")
    return data


# ----------------------------------------------------------------------- training
def _time_split(dates: pd.Series):
    """Return the two date cutoffs for a 70/15/15 time-ordered split."""
    q70, q85 = dates.quantile(0.70), dates.quantile(0.85)
    return q70, q85


def _xgb_probs(train, test, label: str, cols: list[str]) -> np.ndarray:
    """The incumbent: a single XGBoost. This is the bar every candidate has to clear."""
    m = XGBClassifier(n_estimators=250, max_depth=4, learning_rate=0.05,
                      subsample=0.8, colsample_bytree=0.8, eval_metric="logloss",
                      random_state=42, n_jobs=-1)
    m.fit(train[cols], train[label])
    return m.predict_proba(test[cols])[:, 1]


def _walk_forward_aucs(d: pd.DataFrame, label: str, feature_cols: list[str],
                       n_folds: int = WF_FOLDS, scorer=None) -> list[float]:
    """PER-FOLD walk-forward AUCs — the raw numbers behind _walk_forward_auc's mean.

    Kept separate because the mean is exactly what fooled the v3 sector ablation: +0.0030 on the
    average, while losing 3 of the 4 folds (p≈0.38). A candidate is only interesting if it wins
    MOST FOLDS, and you cannot see that in an average. `scorer(train, test, label, cols) ->
    probabilities` makes the model pluggable so an ensemble runs on the identical folds.
    """
    d = d.sort_values("date")
    scorer = scorer or _xgb_probs
    cuts = [d["date"].quantile(q) for q in np.linspace(0, 1, n_folds + 2)][1:-1]
    aucs = []
    for i, cut in enumerate(cuts):
        train = d[d["date"] <= cut]
        nxt = cuts[i + 1] if i + 1 < len(cuts) else d["date"].max()
        test = d[(d["date"] > cut) & (d["date"] <= nxt)]
        if len(test) < 500 or train[label].nunique() < 2 or test[label].nunique() < 2:
            continue
        aucs.append(float(roc_auc_score(test[label], scorer(train, test, label, feature_cols))))
    return aucs


def _walk_forward_auc(d: pd.DataFrame, label: str, feature_cols: list[str],
                      n_folds: int = WF_FOLDS, quiet: bool = False) -> float:
    """Expanding-window walk-forward AUC — a robust out-of-sample estimate across time.

    Splits the time-ordered data into n_folds+1 chronological blocks; fold k trains on
    blocks[0..k] and tests on block k+1 (uncalibrated — we only need ranking/AUC here).
    Returns the mean test AUC; more honest than a single split that could be a lucky window.
    """
    aucs = _walk_forward_aucs(d, label, feature_cols, n_folds)
    mean_auc = float(np.mean(aucs)) if aucs else float("nan")
    if not quiet:
        print(f"    walk-forward AUC ({len(aucs)} folds): "
              f"{mean_auc:.3f}  [{', '.join(f'{a:.3f}' for a in aucs)}]")
    return mean_auc


def _reliability(y_true, p_pred, horizon: str, out: Path, version: str = BASE_VERSION):
    """Print a bucketed calibration table and save a reliability-diagram PNG."""
    frac_pos, mean_pred = calibration_curve(y_true, p_pred, n_bins=10, strategy="quantile")
    print(f"    calibration (bucket predicted -> actual positive rate):")
    for mp, fp in zip(mean_pred, frac_pos):
        print(f"      pred ~{mp*100:5.1f}%  ->  actual {fp*100:5.1f}%")

    plt.figure(figsize=(5, 5))
    plt.plot([0, 1], [0, 1], "--", color="gray", label="perfect")
    plt.plot(mean_pred, frac_pos, "o-", label=f"{horizon} model")
    plt.xlabel("Predicted probability of rise")
    plt.ylabel("Actual frequency of rise")
    # `version` is passed in, not read from a module global: MODEL_VERSION was renamed to
    # BASE_VERSION/NEW_VERSION when the ablation landed and this reference was left dangling, so
    # EVERY real training run crashed here — after fitting, before saving model.pkl. Retraining was
    # impossible and nothing caught it, because --ablate never reaches this line.
    plt.title(f"Reliability — {horizon} ({version})")
    plt.legend(); plt.tight_layout()
    plt.savefig(out, dpi=110); plt.close()
    print(f"    reliability diagram -> {out}")


@lru_cache(maxsize=1)
def _market_regimes() -> dict:
    """{date: 'bull'|'bear'|'sideways'} from the Nifty series already in the raw cache."""
    raw = pd.read_parquet(RAW_PARQUET, columns=["symbol", "date", "close"])
    market = raw[raw["symbol"] == MARKET_KEY].sort_values("date")
    return regime_by_date(market)


def _regime_breakdown(test: pd.DataFrame, y_true, p_pred, horizon: str) -> dict:
    """Accuracy + AUC + calibration WITHIN each market regime (master-plan-v4 "Accuracy 4").

    The pooled test number can look honest while the model is badly overconfident in exactly the
    quarters that hurt. This is the check for that: it answers "does calibration hold in a falling
    market, or only in the mostly-rising tape this was built in?".
    """
    try:
        regimes = _market_regimes()
    except Exception as e:
        print(f"    (regime breakdown skipped: {e})")
        return {}

    labels = pd.Series([regimes.get(d, "unknown") for d in test["date"]], index=test.index)
    out: dict[str, dict] = {}
    print(f"    by market regime (v4 — is it calibrated in a BEAR tape too?):")
    for regime in REGIMES:
        mask = (labels == regime).values
        n = int(mask.sum())
        if n < 200:                    # too few rows for AUC to mean anything
            print(f"      {regime:<9} n={n:<7} — too few to score")
            continue
        y, p = np.asarray(y_true)[mask], np.asarray(p_pred)[mask]
        if len(set(y.tolist())) < 2:   # single-class slice: AUC undefined
            print(f"      {regime:<9} n={n:<7} — one-sided outcomes, AUC undefined")
            continue
        acc = accuracy_score(y, (p >= 0.5).astype(int))
        auc = roc_auc_score(y, p)
        mean_pred, actual = float(p.mean()), float(y.mean())
        print(f"      {regime:<9} n={n:<7} acc={acc*100:5.1f}%  AUC={auc:.3f}  "
              f"predicted-up {mean_pred*100:4.1f}% vs actual-up {actual*100:4.1f}%")
        out[regime] = {"n": n, "accuracy": float(acc), "auc": float(auc),
                       "mean_predicted": mean_pred, "actual_up_rate": actual}
    return out


def _base_learner(horizon: str):
    """The UNFITTED learner this horizon ships: the ensemble at 6m, a single XGBoost at 5d.

    Factored out so train_horizon and the calibration harness build the identical estimator from one
    place. Same reason _ensemble_probs delegates to ensemble.py: if the thing measured and the thing
    shipped drift apart, the measurement is worthless.
    """
    if horizon in ENSEMBLE_HORIZONS:
        return AveragingEnsemble()
    return XGBClassifier(
        n_estimators=300, max_depth=4, learning_rate=0.05,
        subsample=0.8, colsample_bytree=0.8, eval_metric="logloss",
        random_state=42, n_jobs=-1,
    )


def train_horizon(data: pd.DataFrame, horizon: str, feature_cols: list[str] | None = None,
                  version: str = BASE_VERSION):
    """Train + calibrate one horizon. Returns (calibrated_model, per_regime_calibrators, metrics)."""
    feature_cols = feature_cols or FEATURE_COLUMNS
    label = f"label_{horizon}"
    d = data.dropna(subset=[label])
    q70, q85 = _time_split(d["date"])
    train = d[d["date"] <= q70]
    calib = d[(d["date"] > q70) & (d["date"] <= q85)]
    test = d[d["date"] > q85]

    Xtr, ytr = train[feature_cols], train[label]
    print(f"\n[{horizon}] train={len(train):,}  calib={len(calib):,}  test={len(test):,}"
          f"  (base rate up: {ytr.mean()*100:.1f}%)  learner={ENSEMBLE_HORIZONS.get(horizon, 'xgboost')}")

    base = _base_learner(horizon)
    base.fit(Xtr, ytr)

    # FrozenEstimator = calibrate on the calibration set without refitting base (the
    # modern replacement for the deprecated cv="prefit"). For the ensemble this is the ONE place
    # calibration happens, and it is applied to the AVERAGED score — never to the members, whose
    # individually-calibrated probabilities would not average to a calibrated probability.
    calibrated = CalibratedClassifierCV(FrozenEstimator(base), method="isotonic")
    calibrated.fit(calib[feature_cols], calib[label])

    # v4 "Accuracy 4", the calibrate half: one isotonic fit per regime over the SAME frozen base,
    # so this costs three extra regressions, not three extra models. Gated on a measured win —
    # REGIME_CALIBRATED_HORIZONS is empty until `--calibrate` says otherwise.
    by_regime = None
    if horizon in REGIME_CALIBRATED_HORIZONS:
        print(f"    per-regime calibrators (v4 Accuracy 4):")
        by_regime = fit_regime_calibrators(
            base, calib, label, feature_cols, _market_regimes()) or None

    p_test = calibrated.predict_proba(test[feature_cols])[:, 1]
    if by_regime:
        p_test = predict_by_regime(calibrated, by_regime, test, feature_cols, _market_regimes())
    acc = accuracy_score(test[label], (p_test >= 0.5).astype(int))
    auc = roc_auc_score(test[label], p_test)
    print(f"[{horizon}] test accuracy={acc*100:.1f}%  AUC={auc:.3f}")

    if horizon == "6m" and acc > 0.80:
        print(f"  ⚠️  {horizon} accuracy {acc*100:.1f}% > 80% — investigate LOOKAHEAD BIAS "
              f"before trusting this (CLAUDE.md hard-rule #7).")

    wf_auc = _walk_forward_auc(d, label, feature_cols)

    DATA_DIR.mkdir(exist_ok=True)
    _reliability(test[label].values, p_test, horizon,
                 DATA_DIR / f"reliability_{horizon}.png", version)
    breakdown = _regime_breakdown(test, test[label].values, p_test, horizon)
    return calibrated, by_regime, {
        "accuracy": float(acc), "auc": float(auc), "wf_auc": wf_auc,
        "n_test": int(len(test)), "base_rate_up": float(ytr.mean()),
        "ece": ece(test[label].values, p_test), "brier": brier(test[label].values, p_test),
        "regime_calibrated": sorted(by_regime) if by_regime else [],
        "by_regime": breakdown,
    }


# ---------------------------------------------------------------------------- ensemble (v4)
def _ensemble_probs(train, test, label: str, cols: list[str]) -> np.ndarray:
    """Walk-forward scorer for the ensemble — the SAME estimator train_horizon ships.

    Deliberately delegates to prediction_engine.ensemble rather than rebuilding the members here:
    if the thing measured and the thing shipped drift apart, the measurement is worthless.
    """
    return (AveragingEnsemble().fit(train[cols], train[label])
            .predict_proba(test[cols])[:, 1])


def compare_models(data: pd.DataFrame, feature_set: str = "baseline") -> dict:
    """Ensemble vs the single XGBoost, PER FOLD (master-plan-v4 "Accuracy 3").

    Reported per fold, not as a mean, because the mean is exactly what fooled the v3 sector
    ablation: +0.0030 on the average while losing 3 of 4 folds. The bar is winning MOST FOLDS.
    """
    cols = FEATURE_SETS[feature_set]
    results: dict[str, dict] = {}

    print("=" * 72)
    print(f"ENSEMBLE vs SINGLE XGBOOST — walk-forward, per fold ({feature_set}, {len(cols)} feats)")
    print("=" * 72)
    for horizon in HORIZONS:
        label = f"label_{horizon}"
        d = data.dropna(subset=[label] + cols)
        solo = _walk_forward_aucs(d, label, cols, scorer=_xgb_probs)
        ens = _walk_forward_aucs(d, label, cols, scorer=_ensemble_probs)

        deltas = [e - s for e, s in zip(ens, solo)]
        wins = sum(1 for x in deltas if x > 0)
        print(f"\n[{horizon}]  {len(d):,} rows")
        print(f"  {'fold':<6}{'xgb':>9}{'ensemble':>11}{'delta':>10}")
        for i, (s, e, x) in enumerate(zip(solo, ens, deltas), 1):
            print(f"  {i:<6}{s:>9.4f}{e:>11.4f}{x:>+10.4f}")
        print(f"  {'mean':<6}{np.mean(solo):>9.4f}{np.mean(ens):>11.4f}"
              f"{np.mean(deltas):>+10.4f}   folds won: {wins}/{len(deltas)}")
        results[horizon] = {"xgb": solo, "ensemble": ens,
                            "wins": wins, "folds": len(deltas),
                            "mean_delta": float(np.mean(deltas)) if deltas else float("nan")}

    print("\n" + "-" * 72)
    print("RULE (CLAUDE.md #7): ship the ensemble only if it wins MOST FOLDS at BOTH horizons.")
    print("A win on the mean that loses most folds is the sector-ablation trap, not a result.")
    for horizon, r in results.items():
        verdict = "SHIP" if r["wins"] > r["folds"] / 2 else "DROP"
        print(f"  [{horizon}] folds won {r['wins']}/{r['folds']}  "
              f"mean delta {r['mean_delta']:+.4f}  -> {verdict}")
    return results


# ------------------------------------------------------- regime-conditional calibration (v4)
def _fold_cuts(d: pd.DataFrame, n_folds: int = WF_FOLDS) -> list:
    """The expanding-window fold boundaries _walk_forward_aucs uses. Shared so the calibration
    harness scores the SAME splits the AUC harness does — a comparison across different folds is
    not a comparison."""
    return [d["date"].quantile(q) for q in np.linspace(0, 1, n_folds + 2)][1:-1]


def compare_calibration(data: pd.DataFrame, feature_set: str = "baseline") -> dict:
    """Per-regime calibrator vs the pooled one, PER FOLD (master-plan-v4 "Accuracy 4").

    Each fold: fit the shipped base learner on the first 85% of the training block, then fit BOTH a
    pooled calibrator and one calibrator per regime on the last 15%, and score the held-out block
    both ways. Nothing here refits the learner — a per-regime calibrator is three isotonic
    regressions over scores that already exist.

    Scored on ECE (the bar) and Brier (the referee, because ECE depends on binning and Brier does
    not). AUC is printed only as a no-regression check: calibrating within a regime is a monotone
    map inside that regime and structurally cannot reorder it, so AUC is not a test of this change.
    """
    cols = FEATURE_SETS[feature_set]
    regimes = _market_regimes()
    results: dict[str, dict] = {}

    print("=" * 78)
    print(f"PER-REGIME vs POOLED CALIBRATION — walk-forward, per fold "
          f"({feature_set}, {len(cols)} feats)")
    print("=" * 78)

    for horizon in HORIZONS:
        label = f"label_{horizon}"
        d = data.dropna(subset=[label] + cols).sort_values("date")
        cuts = _fold_cuts(d)
        print(f"\n[{horizon}]  {len(d):,} rows  learner={ENSEMBLE_HORIZONS.get(horizon, 'xgboost')}")

        folds: list[dict] = []
        for i, cut in enumerate(cuts):
            train = d[d["date"] <= cut]
            nxt = cuts[i + 1] if i + 1 < len(cuts) else d["date"].max()
            test = d[(d["date"] > cut) & (d["date"] <= nxt)]
            if len(test) < 500 or train[label].nunique() < 2 or test[label].nunique() < 2:
                continue

            inner = train["date"].quantile(CALIB_QUANTILE)
            base_part = train[train["date"] <= inner]
            calib_part = train[train["date"] > inner]
            if (len(calib_part) < MIN_CALIB_ROWS
                    or base_part[label].nunique() < 2 or calib_part[label].nunique() < 2):
                continue

            print(f"  fold {len(folds)+1}: base={len(base_part):,} calib={len(calib_part):,} "
                  f"test={len(test):,}")
            base = _base_learner(horizon)
            base.fit(base_part[cols], base_part[label])

            pooled = CalibratedClassifierCV(FrozenEstimator(base), method=CALIB_METHOD)
            pooled.fit(calib_part[cols], calib_part[label])
            by_regime = fit_regime_calibrators(base, calib_part, label, cols, regimes)

            y = test[label].values
            p_pool = pooled.predict_proba(test[cols])[:, 1]
            p_reg = predict_by_regime(pooled, by_regime, test, cols, regimes)
            folds.append({
                "ece_pooled": ece(y, p_pool), "ece_regime": ece(y, p_reg),
                "brier_pooled": brier(y, p_pool), "brier_regime": brier(y, p_reg),
                "auc_pooled": float(roc_auc_score(y, p_pool)),
                "auc_regime": float(roc_auc_score(y, p_reg)),
                "fitted": sorted(by_regime),
                "per_regime_pooled": per_regime_errors(y, p_pool, test["date"], regimes),
                "per_regime_regime": per_regime_errors(y, p_reg, test["date"], regimes),
            })

        if not folds:
            print("  (no scorable folds)")
            continue

        print(f"\n  {'fold':<6}{'ECE pooled':>12}{'ECE regime':>12}{'delta':>10}"
              f"{'Brier pool':>12}{'Brier reg':>11}{'AUC pool':>10}{'AUC reg':>9}")
        for i, f in enumerate(folds, 1):
            # A NEGATIVE ECE delta is the improvement — it is an error, so lower is better.
            print(f"  {i:<6}{f['ece_pooled']:>12.4f}{f['ece_regime']:>12.4f}"
                  f"{f['ece_regime'] - f['ece_pooled']:>+10.4f}"
                  f"{f['brier_pooled']:>12.4f}{f['brier_regime']:>11.4f}"
                  f"{f['auc_pooled']:>10.4f}{f['auc_regime']:>9.4f}")

        wins = sum(1 for f in folds if f["ece_regime"] < f["ece_pooled"])
        mean_ece_delta = float(np.mean([f["ece_regime"] - f["ece_pooled"] for f in folds]))
        mean_brier_delta = float(np.mean([f["brier_regime"] - f["brier_pooled"] for f in folds]))
        results[horizon] = {"folds": folds, "n_folds": len(folds), "wins": wins,
                            "mean_ece_delta": mean_ece_delta,
                            "mean_brier_delta": mean_brier_delta}
        print(f"  {'mean':<6}{np.mean([f['ece_pooled'] for f in folds]):>12.4f}"
              f"{np.mean([f['ece_regime'] for f in folds]):>12.4f}{mean_ece_delta:>+10.4f}"
              f"{np.mean([f['brier_pooled'] for f in folds]):>12.4f}"
              f"{np.mean([f['brier_regime'] for f in folds]):>11.4f}")
        print(f"  ECE folds won: {wins}/{len(folds)}   mean Brier delta {mean_brier_delta:+.5f}")

        # The diagnostic v4 actually asked for: is the BULL overconfidence fixed, or just moved?
        print(f"\n  within-regime calibration on the LAST fold (predicted vs actual up-rate):")
        last = folds[-1]
        for r in REGIMES:
            a, b = last["per_regime_pooled"].get(r), last["per_regime_regime"].get(r)
            if not a or not b:
                continue
            print(f"    {r:<9} n={a['n']:<7} pooled {a['mean_predicted']*100:5.1f}% vs actual "
                  f"{a['actual_up_rate']*100:5.1f}%  (ECE {a['ece']:.4f})   ->   "
                  f"per-regime {b['mean_predicted']*100:5.1f}%  (ECE {b['ece']:.4f})")

    print("\n" + "-" * 78)
    print("RULE (CLAUDE.md #7): ship per-regime calibration only where it beats pooled ECE in MOST")
    print("FOLDS *and* does not make Brier worse. A metric that only improves on the mean is the")
    print("sector-ablation trap; an ECE win paid for with a Brier loss is binning, not forecasting.")
    for horizon, r in results.items():
        won = r["wins"] > r["n_folds"] / 2
        verdict = "SHIP" if (won and r["mean_brier_delta"] <= 0) else "DROP"
        print(f"  [{horizon}] ECE folds won {r['wins']}/{r['n_folds']}  "
              f"mean ECE delta {r['mean_ece_delta']:+.4f}  "
              f"mean Brier delta {r['mean_brier_delta']:+.5f}  -> {verdict}")
    return results


# MEASURED RESULT (2026-07-14, `--calibrate`, walk-forward, 874K/817K rows) — PER-REGIME
# CALIBRATION IS REJECTED. It is the FOURTH candidate to fail this bar, after sector-relative
# momentum, candlestick patterns and India VIX.
#
#         ECE pooled   ECE per-regime   folds won   mean Brier delta
#   5d      0.0636       0.0835          1/4         +0.00338        <- WORSE
#   6m      0.2699       0.2785          2/4         +0.00226        <- WORSE
#
# Not "no better" — measurably worse at both horizons, on both metrics. Two structural reasons, and
# both are visible in the harness output rather than inferred:
#
# 1. A REGIME IS TEMPORALLY CLUSTERED, so a calibration window often contains NONE OF IT. The calib
#    split is one contiguous 15% slice of time; regimes come in runs of months. At 6m the bear slice
#    was EMPTY in 3 of the 4 folds (n=0), so the bear calibrator that was supposed to fix the bear
#    miscalibration could not be fitted at all and fell back to pooled. You cannot calibrate for a
#    market you have no calibration data from — and the market you most need it for is exactly the
#    rare one.
#
# 2. THE BULL OVERCONFIDENCE IS NOT A CALIBRATION BUG. This is the finding that matters. Fold 4, 6m:
#    pooled predicts 73.4% up in a bull tape, actual is 34.5%. The per-regime calibrator — fitted on
#    221 bull sessions, i.e. plenty of data, no thin-slice excuse — predicts 73.2%. It moves the
#    number by 0.2pp. It cannot do better, because it learned the up-rate of PAST bull sessions and
#    the test window's bull sessions went the other way. The score->probability map is not what is
#    broken; the tape->outcome relationship is NON-STATIONARY. Conditioning on regime just fits the
#    stale relationship harder, which is why it degrades out of sample.
#
# So the 17pp bull gap in the shipped model's by_regime report is real, and this does not fix it —
# nothing that reads only the past tape can. The honest response stays what CLAUDE.md already does:
# the even-chance band returns direction: null, the prompt forbids manufacturing a lean from it, and
# the answer is carried by facts the system actually knows. A hedge word does not make an unfounded
# claim honest, and neither does a second calibrator.
#
# Worth recording separately: the 6m pooled ECE of ~0.27 walk-forward is far worse than the single
# test split suggests. The 6m bands are less trustworthy than the reliability diagram implies —
# which is the same warning hard-rule #7 gives, now with a number on it.
#
# Re-run with `python -m prediction_engine.train --calibrate` (local, no network). To ship it if a
# future dataset ever earns it, add the horizon to REGIME_CALIBRATED_HORIZONS — train.py will fit
# the calibrators, main() will save them under `horizons_by_regime`, and infer._calibrator_for will
# pick them up. That path is wired and tested; it is simply switched off, because it lost.


# ---------------------------------------------------------------------------- ablation
def ablate(data: pd.DataFrame) -> dict:
    """Compare feature sets on WALK-FORWARD AUC (the honest metric) — master-plan-v3 Steps 3 + 5.

    The doc's rule: keep a new feature ONLY if it measurably improves the model. Walk-forward AUC is
    the bar (a single split can be a lucky window). Prints a decision table per horizon and returns
    {horizon: {set_name: wf_auc}}. Does NOT write model.pkl — the decision is human-reviewed.
    """
    folds: dict[str, dict[str, list[float]]] = {}
    results: dict[str, dict[str, float]] = {}
    for horizon in HORIZONS:
        label = f"label_{horizon}"
        d = data.dropna(subset=[label])
        print(f"\n=== ablation [{horizon}] — {len(d):,} rows ===")
        results[horizon], folds[horizon] = {}, {}
        for name, cols in FEATURE_SETS.items():
            per_fold = _walk_forward_aucs(d, label, cols)
            folds[horizon][name] = per_fold
            results[horizon][name] = float(np.mean(per_fold)) if per_fold else float("nan")
            print(f"  {name:<10} {len(cols):>2} features   walk-forward AUC = "
                  f"{results[horizon][name]:.4f}  "
                  f"[{', '.join(f'{a:.3f}' for a in per_fold)}]")

    print("\n" + "=" * 68)
    print("ABLATION DECISION (walk-forward AUC vs baseline)")
    print("=" * 68)
    for horizon, r in results.items():
        base = r["baseline"]
        print(f"\n[{horizon}]  baseline = {base:.4f}  "
              f"[{', '.join(f'{a:.3f}' for a in folds[horizon]['baseline'])}]")
        for name, wf in r.items():
            if name == "baseline":
                continue
            delta = wf - base
            # FOLDS WON, not just the mean delta. The v3 sector ablation won on the mean (+0.0030)
            # while losing 3 of 4 folds — the mean alone would have shipped a feature set that was
            # worse in most of time. A candidate must beat baseline in MOST folds.
            wins = sum(1 for a, b in zip(folds[horizon][name], folds[horizon]["baseline"]) if a > b)
            n = len(folds[horizon][name])
            verdict = "KEEP" if (delta > 0 and wins > n / 2) else "drop"
            print(f"  {name:<10} {wf:.4f}   delta {delta:+.4f}   folds won {wins}/{n}  -> {verdict}")
    print("\nRule (CLAUDE.md #7 / doc Step 3): adopt a set only if it beats baseline on the mean "
          "AND in MOST FOLDS. A mean-only win is the v3 sector trap. A big jump would be a "
          "lookahead-bias bug, not a result.")
    return results


def main(force_rebuild: bool = False, refetch: bool = False,
         feature_set: str = "baseline") -> None:
    data = build_dataset(force=force_rebuild, refetch=refetch)
    cols = FEATURE_SETS[feature_set]
    version = BASE_VERSION if feature_set == "baseline" else NEW_VERSION
    print(f"\nTraining with feature set '{feature_set}' ({len(cols)} features) -> {version}")

    models, by_regime, metrics = {}, {}, {}
    for horizon in HORIZONS:
        models[horizon], regime_cals, metrics[horizon] = train_horizon(data, horizon, cols, version)
        if regime_cals:
            by_regime[horizon] = regime_cals

    artifact = {
        "version": version,
        "trained_at": dt.datetime.now().isoformat(timespec="seconds"),
        "universe": "nifty500",
        "feature_set": feature_set,
        "features": cols,
        "horizons": models,
        "metrics": metrics,
    }
    # OPTIONAL key, written only for horizons that earned it. Its absence is the pooled behaviour,
    # so an older model.pkl keeps working unchanged and infer._calibrator_for needs no migration.
    if by_regime:
        artifact["horizons_by_regime"] = by_regime
    joblib.dump(artifact, MODEL_PATH)
    print(f"\nSaved {MODEL_PATH}")
    print("metrics:", metrics)


if __name__ == "__main__":
    import sys

    argv = sys.argv[1:]
    refetch = "--refetch" in argv                       # re-download raw OHLCV (slow, rare)
    rebuild = "--rebuild" in argv or refetch            # recompute features from raw (local)

    if "--vol" in argv:                                   # v6 §5: volatility vs persistence baseline
        from prediction_engine.volatility import add_vol_labels, compare_vol_models

        data = build_dataset(force=rebuild, refetch=refetch)
        raw = build_raw(force=refetch)
        labels = add_vol_labels(raw)
        merged = data.merge(labels, on=["symbol", "date"], how="inner")
        compare_vol_models(merged)
    elif "--ablate" in argv:
        ablate(build_dataset(force=rebuild, refetch=refetch))
    elif "--compare-models" in argv:                     # v4: ensemble vs the single XGBoost
        fs = next((a.split("=", 1)[1] for a in argv if a.startswith("--features=")), "baseline")
        compare_models(build_dataset(force=rebuild, refetch=refetch), feature_set=fs)
    elif "--calibrate" in argv:                          # v4: per-regime vs pooled calibration
        fs = next((a.split("=", 1)[1] for a in argv if a.startswith("--features=")), "baseline")
        compare_calibration(build_dataset(force=rebuild, refetch=refetch), feature_set=fs)
    else:
        fs = next((a.split("=", 1)[1] for a in argv if a.startswith("--features=")), "baseline")
        if fs not in FEATURE_SETS:
            raise SystemExit(f"--features must be one of {list(FEATURE_SETS)}")
        main(force_rebuild=rebuild, refetch=refetch, feature_set=fs)
