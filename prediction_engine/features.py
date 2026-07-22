"""Feature engineering — technical + market-relative indicators (Step 2).

Pure local math via pandas-ta on OHLCV data (no API, no key). Features are kept
RELATIVE / NORMALIZED so they mean the same thing on any stock — that's what lets one
model trained on ~Nifty 200 generalize to any NSE symbol at inference.

v2 signal focus: the two factors with documented cross-sectional predictive power —
**momentum** (a 20/60/120-day return ladder + ADX trend strength) and **relative
strength vs the market** (excess returns vs Nifty + market regime). Both train.py and
infer.py must pass the same market (Nifty) frame so FEATURE_COLUMNS stays consistent.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pandas_ta as ta

# Exact columns the model trains on / infers from. Order matters — keep in sync with model.pkl.
FEATURE_COLUMNS = [
    # --- per-stock technicals ---
    "rsi_14",          # 0-100 momentum oscillator
    "price_to_ma50",   # close / MA50 - 1
    "price_to_ma200",  # close / MA200 - 1
    "ma50_to_ma200",   # MA50 / MA200 - 1  (golden/death-cross trend)
    "macd_hist_norm",  # MACD histogram (line - signal) / close
    "macd_line_norm",  # MACD line / close
    "bb_pos",          # Bollinger %B: 0 at lower band, 1 at upper
    "adx_14",          # trend strength (0-100)
    "price_to_ma20",   # close / MA20 - 1   (short-term trend)
    "ma50_slope_20",   # MA50 / MA50[20d ago] - 1  (is the medium trend accelerating)
    "rsi_slope_5",     # RSI - RSI[5d ago]  (momentum of momentum)
    "ret_5d",          # trailing 1-week return
    "ret_20d",         # trailing 1-month return   (momentum ladder)
    "ret_60d",         # trailing 3-month return
    "ret_120d",        # trailing 6-month return
    "mom_12_1",        # 12-1 momentum: close[21d ago]/close[252d ago]-1 (classic factor)
    "vol_20d",         # 20-day realized volatility
    "vol_regime",      # vol_20d / vol_60d  (rising vs falling volatility)
    "volume_ratio",    # volume / 20-day avg volume
    "dist_52w_high",   # close / rolling-252 max - 1  (<=0)
    "dist_52w_low",    # close / rolling-252 min - 1  (>=0)
    "dist_63d_high",   # close / rolling-63 max - 1   (3-month drawdown)
    # --- market-relative (needs Nifty) ---
    "excess_ret_20d",  # stock ret_20d  - Nifty ret_20d   (relative strength)
    "excess_ret_60d",  # stock ret_60d  - Nifty ret_60d
    "excess_ret_120d", # stock ret_120d - Nifty ret_120d
    "mkt_trend_50",    # Nifty close / Nifty MA50 - 1     (market regime)
    "mkt_above_ma200", # Nifty above its 200-day MA (0/1)
    "regime_mom",      # ret_120d * mkt_above_ma200 (own momentum, gated by market regime)
]

_TA_ONLY = [c for c in FEATURE_COLUMNS if not c.startswith(("excess_", "mkt_"))]

# --- master-plan-v3 Step 3: sector-relative inputs (candidate; kept only if the ablation says so).
# A stock outperforming its own SECTOR is a different signal from one merely rising with it.
SECTOR_COLUMNS = [
    "sect_excess_ret_20d",   # stock ret_20d  - sector index ret_20d  (relative strength vs sector)
    "sect_excess_ret_60d",
    "sect_excess_ret_120d",
    "sect_trend_50",         # sector index close / its MA50 - 1  (sector regime)
    "has_sector_index",      # 1 when a real sector index backs the above, 0 when it fell back to
                             # the market frame (43% of the universe) — lets the model discount those
]

# --- master-plan-v3 Step 5 (ML half): candlestick patterns as compact model inputs.
# Compact counts beat 7 sparse binaries for a weak-signal model.
CANDLE_COLUMNS = [
    "cdl_bull_5d",           # # of bullish patterns in the trailing 5 sessions
    "cdl_bear_5d",           # # of bearish patterns in the trailing 5 sessions
    "cdl_bias_1d",           # +1 bullish / -1 bearish / 0 none, on the latest candle
]

# --- master-plan-v4 "Accuracy 1": India VIX as a model input (candidate; ablation-gated).
# The v4 claim is that "high VIX changes how much weight a technical signal deserves" — i.e. VIX
# should show up as an INTERACTION, not just a level. So we offer the model all three shapes and
# let the walk-forward ablation decide, exactly as the sector/candlestick sets were decided.
# Self-relative (a z-score against VIX's own trailing year), because an absolute "14" means
# nothing across a decade in which the whole volatility regime shifted.
VIX_COLUMNS = [
    "vix_level_z",           # VIX vs its own trailing-year mean/sd — is the tape unusually jumpy?
    "vix_elevated",          # 1 when vix_level_z > 1, else 0 — the discrete "risk-off" flag
    "vix_x_mom",             # ret_20d * vix_elevated — momentum's payoff in a volatile tape
]

# --- master-plan-v5: volume indicators as candidate MODEL inputs (ablation-gated).
# NOTE volume_ratio (volume / 20-day avg) has been a BASELINE feature since Step 2 — these are the
# NEW volume signals. Every one is NORMALIZED / scale-free so it means the same on any stock (the
# same discipline as the rest of FEATURE_COLUMNS): raw OBV is cumulative and stock-specific, so it
# is carried only as a self-relative slope, never as a level.
VOLUME_COLUMNS = [
    "mfi_14",                # Money Flow Index (0-100) — a volume-weighted RSI
    "cmf_20",                # Chaikin Money Flow (-1..1) — buying vs selling pressure over 20d
    "obv_slope_20",          # (OBV - OBV[20d ago]) / total volume over the window ∈ [-1, 1]
    "vwap_dist_20",          # close / rolling-20 VWAP - 1  (distance from the volume-weighted price)
]

# Every column compute_features() produces. FEATURE_COLUMNS stays the 28-col BASELINE so an older
# model.pkl (nifty500-v4) keeps loading unchanged — the ablation picks which set a new model uses.
ALL_FEATURE_COLUMNS = (FEATURE_COLUMNS + SECTOR_COLUMNS + CANDLE_COLUMNS + VIX_COLUMNS
                       + VOLUME_COLUMNS)


def vix_features(vix_ohlcv: pd.DataFrame) -> pd.DataFrame:
    """Per-date India VIX features to join onto any stock (v4 candidate).

    Same shape as market_features() so compute_features() joins it on `date` identically.
    `vix_ohlcv` needs `date` + `close` (VIX is just a price series; its volume is always 0).
    """
    v = vix_ohlcv[["date", "close"]].copy()
    close = v["close"]
    mean, sd = close.rolling(252).mean(), close.rolling(252).std()
    v["vix_level_z"] = (close - mean) / sd
    v["vix_elevated"] = (v["vix_level_z"] > 1).astype("float")
    return v.drop(columns=["close"])


def market_features(nifty_ohlcv: pd.DataFrame) -> pd.DataFrame:
    """Per-date Nifty features to join onto any stock: returns + regime.

    `nifty_ohlcv` needs a `date` column and `close`. Returns date + mkt_ret_20/60/120d,
    mkt_trend_50, mkt_above_ma200.
    """
    m = nifty_ohlcv[["date", "close"]].copy()
    close = m["close"]
    ma50 = ta.sma(close, length=50)
    ma200 = ta.sma(close, length=200)
    m["mkt_ret_20d"] = close.pct_change(20)
    m["mkt_ret_60d"] = close.pct_change(60)
    m["mkt_ret_120d"] = close.pct_change(120)
    m["mkt_trend_50"] = close / ma50 - 1
    m["mkt_above_ma200"] = (close > ma200).astype("float")
    return m.drop(columns=["close"])


def sector_features(sector_ohlcv: pd.DataFrame) -> pd.DataFrame:
    """Per-date SECTOR-index features to join onto a stock in that sector.

    Same shape as market_features() so compute_features() joins it on `date` identically.
    `sector_ohlcv` needs a `date` column and `close` (a sector index is just a price series).
    """
    s = sector_ohlcv[["date", "close"]].copy()
    close = s["close"]
    ma50 = ta.sma(close, length=50)
    s["sect_ret_20d"] = close.pct_change(20)
    s["sect_ret_60d"] = close.pct_change(60)
    s["sect_ret_120d"] = close.pct_change(120)
    s["sect_trend_50"] = close / ma50 - 1
    return s.drop(columns=["close"])


def _sector_from_market(market_feats: pd.DataFrame) -> pd.DataFrame:
    """Fallback sector frame for a stock with no sector index: reuse the market frame.

    43% of the universe (Capital Goods, Chemicals, Consumer Services, ...) has no NSE sector index.
    Renaming the market frame keeps every sector column NON-NaN — critical, because infer.predict()
    rejects a row if ANY feature is NaN, which would otherwise break get_prediction for those names.
    Callers pair this with has_sector_index=False so the model knows these are market duplicates.
    """
    return market_feats.rename(columns={
        "mkt_ret_20d": "sect_ret_20d", "mkt_ret_60d": "sect_ret_60d",
        "mkt_ret_120d": "sect_ret_120d", "mkt_trend_50": "sect_trend_50",
    })[["date", "sect_ret_20d", "sect_ret_60d", "sect_ret_120d", "sect_trend_50"]]


def _pattern_flags(df: pd.DataFrame) -> pd.DataFrame:
    """Vectorized candlestick detection — ONE source of truth for display AND model features.

    Returns a bool frame (same index) with a column per pattern. Pure OHLC math, no TA-Lib.
    """
    o, h, l, c = (df["open"].astype(float), df["high"].astype(float),
                  df["low"].astype(float), df["close"].astype(float))
    body = (c - o).abs()
    rng = (h - l).clip(lower=1e-9)
    upper = h - pd.concat([o, c], axis=1).max(axis=1)
    lower = pd.concat([o, c], axis=1).min(axis=1) - l
    bull, bear = c > o, c < o

    f = pd.DataFrame(index=df.index)
    f["doji"] = body <= 0.1 * rng
    f["hammer"] = (lower >= 0.6 * rng) & (upper <= 0.1 * rng) & (body <= 0.3 * rng)
    f["shooting star"] = (upper >= 0.6 * rng) & (lower <= 0.1 * rng) & (body <= 0.3 * rng)
    f["bullish engulfing"] = (bear.shift(1) & bull & (c >= o.shift(1)) & (o <= c.shift(1))
                              & (body > body.shift(1)))
    f["bearish engulfing"] = (bull.shift(1) & bear & (o >= c.shift(1)) & (c <= o.shift(1))
                              & (body > body.shift(1)))
    mid1 = (o.shift(2) + c.shift(2)) / 2
    star_body = body.shift(1) <= 0.4 * body.shift(2)
    big1 = body.shift(2) >= 0.3 * rng.shift(2)
    f["morning star"] = bear.shift(2) & big1 & star_body & bull & (c > mid1)
    f["evening star"] = bull.shift(2) & big1 & star_body & bear & (c < mid1)
    return f.fillna(False).astype(bool)


# TEXTBOOK nomenclature only — used to build the (currently unused) cdl_* model features.
# It is NOT a directional claim: measured on 10y of Nifty-500 history, a "bullish" engulfing
# precedes a BELOW-average 5-day up-rate (-1.36pp) while a "bearish" engulfing precedes a
# slightly above-average one (+0.22pp). Never surface these words to the user — cite the
# measured PATTERN_STATS instead. See prediction_engine/pattern_stats.py.
_TEXTBOOK_BULLISH = ["hammer", "bullish engulfing", "morning star"]
_TEXTBOOK_BEARISH = ["shooting star", "bearish engulfing", "evening star"]

# Unconditional up-rate of the whole sample, and each pattern's realized up-rate.
# Measured by `python -m prediction_engine.pattern_stats` over ~1.03M sessions (Nifty 500, 10y).
# Every edge is under ~2pp and several invert their own name — patterns are CONTEXT, not signal.
# Caveat: 6m outcomes on adjacent sessions overlap heavily, so the effective sample is far
# smaller than `n` and 6m edges are less certain than they look.
#
# master-plan-v5 Step 3 — VOLUME-CONFIRMATION, MEASURED (up_rate_*_hivol / _lovol = the up-rate when
# the signal candle formed on above- / below-average volume). The v5 doc asserted a pattern on heavy
# volume is a "materially stronger signal". IT IS NOT: the hivol−lovol gap is ~1pp at most and FLIPS
# SIGN across patterns — at 5d it splits 3 up / 4 down (noise); at 6m it leans faintly positive
# (5 of 7, ~1pp) but that is the same order as the pattern edges themselves, and 6m labels overlap so
# it is even less certain. So volume-confirmation is surfaced as a checkable FACT with its measured
# bucket up-rate, and PATTERNS_NOTE forbids calling it "stronger" — the fifth "sounds thorough,
# isn't" candidate, consistent with hard-rule #7. Regenerate all fields together with pattern_stats.
PATTERN_BASELINE_UP_RATE = {"5d": 50.99, "6m": 59.77}
PATTERN_STATS = {
    "doji": {"up_rate_5d": 50.86, "up_rate_6m": 60.40, "n": 116129,
             "up_rate_5d_hivol": 50.84, "up_rate_5d_lovol": 51.18,
             "up_rate_6m_hivol": 60.74, "up_rate_6m_lovol": 60.30, "n_hivol": 32487, "n_lovol": 82073},
    "hammer": {"up_rate_5d": 51.48, "up_rate_6m": 61.93, "n": 14712,
               "up_rate_5d_hivol": 51.19, "up_rate_5d_lovol": 51.58,
               "up_rate_6m_hivol": 62.70, "up_rate_6m_lovol": 61.57, "n_hivol": 4652, "n_lovol": 9953},
    "shooting star": {"up_rate_5d": 49.79, "up_rate_6m": 59.83, "n": 20514,
                      "up_rate_5d_hivol": 49.78, "up_rate_5d_lovol": 49.75,
                      "up_rate_6m_hivol": 59.71, "up_rate_6m_lovol": 59.77, "n_hivol": 8451, "n_lovol": 11818},
    "bullish engulfing": {"up_rate_5d": 49.63, "up_rate_6m": 59.31, "n": 35024,
                          "up_rate_5d_hivol": 49.28, "up_rate_5d_lovol": 49.93,
                          "up_rate_6m_hivol": 59.42, "up_rate_6m_lovol": 59.25, "n_hivol": 15150, "n_lovol": 19590},
    "bearish engulfing": {"up_rate_5d": 51.21, "up_rate_6m": 59.26, "n": 62420,
                          "up_rate_5d_hivol": 51.62, "up_rate_5d_lovol": 51.08,
                          "up_rate_6m_hivol": 60.20, "up_rate_6m_lovol": 58.91, "n_hivol": 16458, "n_lovol": 45393},
    "morning star": {"up_rate_5d": 50.62, "up_rate_6m": 60.15, "n": 32612,
                     "up_rate_5d_hivol": 50.25, "up_rate_5d_lovol": 50.94,
                     "up_rate_6m_hivol": 60.05, "up_rate_6m_lovol": 60.22, "n_hivol": 14484, "n_lovol": 17871},
    "evening star": {"up_rate_5d": 50.24, "up_rate_6m": 59.64, "n": 20917,
                     "up_rate_5d_hivol": 50.84, "up_rate_5d_lovol": 49.97,
                     "up_rate_6m_hivol": 60.39, "up_rate_6m_lovol": 59.37, "n_hivol": 5797, "n_lovol": 14930},
}

PATTERNS_NOTE = (
    "Pattern names are traditional labels, NOT predictions. up_rate_*_pct is how often a higher "
    "close actually followed this pattern in ~1.03M sessions of Nifty-500 history; "
    f"edge_*_pp is that minus the unconditional baseline ({PATTERN_BASELINE_UP_RATE['5d']}% over "
    f"5 sessions, {PATTERN_BASELINE_UP_RATE['6m']}% over 6 months). Every edge is tiny and some "
    "patterns invert their own name (a 'bullish engulfing' precedes a below-average 5-day "
    "up-rate). Treat a pattern as chart context, never as a directional signal. "
    "`volume_confirmed` says the pattern formed on above-average volume, and "
    "`up_rate_*_on_this_volume_pct` is the measured up-rate in that volume bucket — but the "
    "confirmed-vs-weak gap is ~1pp and inconsistent in sign, so do NOT present a volume-confirmed "
    "pattern as a 'stronger' signal; it is the same chart context on heavier turnover."
)


def _candle_features(df: pd.DataFrame) -> pd.DataFrame:
    """Compact candlestick MODEL features derived from the same flags the display path uses."""
    f = _pattern_flags(df)
    bullish, bearish = f[_TEXTBOOK_BULLISH].any(axis=1), f[_TEXTBOOK_BEARISH].any(axis=1)
    out = pd.DataFrame(index=df.index)
    out["cdl_bull_5d"] = bullish.rolling(5).sum()
    out["cdl_bear_5d"] = bearish.rolling(5).sum()
    out["cdl_bias_1d"] = bullish.astype(float) - bearish.astype(float)
    return out


def compute_features(ohlcv: pd.DataFrame, market_feats: pd.DataFrame,
                     sector_feats: pd.DataFrame | None = None,
                     has_sector_index: bool = False,
                     vix_feats: pd.DataFrame | None = None) -> pd.DataFrame:
    """Append normalized feature columns to an OHLCV frame (needs Nifty market_feats).

    `ohlcv` must be sorted ascending by date with columns date/open/high/low/close/volume.
    `market_feats` comes from market_features(nifty). `sector_feats` comes from
    sector_features(<the stock's sector index>); when None it falls back to the market frame and
    has_sector_index is forced False. `vix_feats` comes from vix_features(india_vix) — when None
    the VIX columns are emitted as NaN, which is harmless for any model whose feature list omits
    them (every shipped model to date). Returns a copy with ALL_FEATURE_COLUMNS added (leading rows
    are NaN during indicator warmup / before market history exists).
    """
    df = ohlcv.copy()
    close, high, low, vol = df["close"], df["high"], df["low"], df["volume"]
    ret1 = close.pct_change()

    ma20 = ta.sma(close, length=20)
    ma50 = ta.sma(close, length=50)
    ma200 = ta.sma(close, length=200)
    macd = ta.macd(close, fast=12, slow=26, signal=9)
    bb = ta.bbands(close, length=20, std=2)
    adx = ta.adx(high, low, close, length=14)
    rsi = ta.rsi(close, length=14)

    df["rsi_14"] = rsi
    df["price_to_ma50"] = close / ma50 - 1
    df["price_to_ma200"] = close / ma200 - 1
    df["ma50_to_ma200"] = ma50 / ma200 - 1
    df["macd_hist_norm"] = macd.iloc[:, 1] / close        # MACDh = line - signal
    df["macd_line_norm"] = macd.iloc[:, 0] / close        # MACD line
    df["bb_pos"] = bb.iloc[:, 4]                            # BBP (%B)
    df["adx_14"] = adx.iloc[:, 0]                           # ADX_14
    df["price_to_ma20"] = close / ma20 - 1
    df["ma50_slope_20"] = ma50 / ma50.shift(20) - 1
    df["rsi_slope_5"] = rsi - rsi.shift(5)
    df["ret_5d"] = close.pct_change(5)
    df["ret_20d"] = close.pct_change(20)
    df["ret_60d"] = close.pct_change(60)
    df["ret_120d"] = close.pct_change(120)
    df["mom_12_1"] = close.shift(21) / close.shift(252) - 1
    df["vol_20d"] = ret1.rolling(20).std()
    df["vol_regime"] = df["vol_20d"] / ret1.rolling(60).std()
    df["volume_ratio"] = vol / vol.rolling(20).mean()
    df["dist_52w_high"] = close / close.rolling(252, min_periods=60).max() - 1
    df["dist_52w_low"] = close / close.rolling(252, min_periods=60).min() - 1
    df["dist_63d_high"] = close / close.rolling(63, min_periods=20).max() - 1

    # Volume indicators (master-plan-v5 candidates — ablation-gated; ship display-only regardless).
    # All scale-free so they generalize across stocks, like everything else here.
    df["mfi_14"] = ta.mfi(high, low, close, vol, length=14)
    df["cmf_20"] = ta.cmf(high, low, close, vol, length=20)
    obv = ta.obv(close, vol)
    df["obv_slope_20"] = (obv - obv.shift(20)) / vol.rolling(20).sum()   # net dir. volume fraction
    rolling_vwap = (close * vol).rolling(20).sum() / vol.rolling(20).sum()
    df["vwap_dist_20"] = close / rolling_vwap - 1

    # Candlestick model features (same flags the display path cites).
    df = pd.concat([df, _candle_features(df)], axis=1)

    # Market-relative: join Nifty per-date features on date, then compute excess returns.
    df = df.merge(market_feats, on="date", how="left")
    # Forward-fill for the same reason the sector columns below are: an EXACT-date join leaves the
    # newest rows NaN whenever the market frame lags the stock's latest session even by a day, and
    # infer.predict() rejects a row with ANY NaN feature — so a one-day lag took the whole
    # prediction down rather than merely dating one input. (Only PAST market observations are
    # carried forward, so this cannot leak future information into a feature.)
    _mkt = ["mkt_ret_20d", "mkt_ret_60d", "mkt_ret_120d", "mkt_trend_50", "mkt_above_ma200"]
    df[_mkt] = df[_mkt].ffill()
    df["excess_ret_20d"] = df["ret_20d"] - df["mkt_ret_20d"]
    df["excess_ret_60d"] = df["ret_60d"] - df["mkt_ret_60d"]
    df["excess_ret_120d"] = df["ret_120d"] - df["mkt_ret_120d"]
    df["regime_mom"] = df["ret_120d"] * df["mkt_above_ma200"]

    # Sector-relative: same join, pointed at the stock's own sector index (market frame if none).
    if sector_feats is None:
        sector_feats = _sector_from_market(market_feats)
        has_sector_index = False
    df = df.merge(sector_feats, on="date", how="left")
    # Some sector indices lag the stock's latest session on Yahoo (e.g. ^CNXENERGY runs a few days
    # behind). An exact-date join would leave the NEWEST rows NaN — which infer.predict() rejects
    # outright. Forward-fill carries only PAST sector observations forward (no lookahead).
    _sect = ["sect_ret_20d", "sect_ret_60d", "sect_ret_120d", "sect_trend_50"]
    df[_sect] = df[_sect].ffill()
    df["sect_excess_ret_20d"] = df["ret_20d"] - df["sect_ret_20d"]
    df["sect_excess_ret_60d"] = df["ret_60d"] - df["sect_ret_60d"]
    df["sect_excess_ret_120d"] = df["ret_120d"] - df["sect_ret_120d"]
    df["has_sector_index"] = 1.0 if has_sector_index else 0.0

    # India VIX (v4 candidate). Absent => NaN columns, which no shipped model reads. ffill for the
    # same no-lookahead reason as above: only PAST VIX observations are carried forward.
    if vix_feats is None:
        df[["vix_level_z", "vix_elevated"]] = np.nan
    else:
        df = df.merge(vix_feats, on="date", how="left")
        df[["vix_level_z", "vix_elevated"]] = df[["vix_level_z", "vix_elevated"]].ffill()
    df["vix_x_mom"] = df["ret_20d"] * df["vix_elevated"]

    df[ALL_FEATURE_COLUMNS] = df[ALL_FEATURE_COLUMNS].replace([np.inf, -np.inf], np.nan)
    return df


def candlestick_patterns(ohlcv: pd.DataFrame, lookback: int = 3) -> list[dict]:
    """Detect classic candlestick patterns in the last `lookback` sessions — pure OHLC math.

    No TA-Lib (CLAUDE.md forbids the C-library dependency). Reads the SAME _pattern_flags() the
    model features are built from, so a cited pattern name can never disagree with the model's
    input.

    Each hit carries its MEASURED historical up-rate and edge vs baseline instead of a textbook
    "bias" word — because the word is an unearned directional claim (a "bullish engulfing" is
    followed by a below-average 5-day up-rate). sessions_ago=0 is the most recent session.
    Display FACTS, not a forecast.

    master-plan-v5 Step 3: each hit also reports whether it formed on above-average volume
    (`volume_confirmed`, with `volume_ratio`) and the measured up-rate in that volume bucket
    (`up_rate_*_on_this_volume_pct`). The confirmed-vs-weak gap is ~1pp and flips sign across
    patterns, so this is context, not a stronger signal — see PATTERNS_NOTE.
    """
    n = len(ohlcv)
    if n < 3:
        return []
    flags = _pattern_flags(ohlcv)
    # Signal-candle volume vs its own 20-day average — NaN during the warmup (then volume_confirmed
    # is simply omitted, never guessed). Only computed when a volume column is present.
    vol_ratio = None
    if "volume" in ohlcv.columns:
        vol = ohlcv["volume"].astype(float)
        vol_ratio = vol / vol.rolling(20).mean()
    out: list[dict] = []
    for k in range(min(lookback, n)):
        i = n - 1 - k                                 # completing/signal candle
        row = flags.iloc[i]
        confirmed = None
        if vol_ratio is not None and not pd.isna(vol_ratio.iloc[i]):
            confirmed = bool(vol_ratio.iloc[i] >= 1.0)
        for name in flags.columns:
            if not row[name]:
                continue
            s = PATTERN_STATS.get(name, {})
            entry = {"name": name, "sessions_ago": k}
            for h in ("5d", "6m"):
                rate = s.get(f"up_rate_{h}")
                if rate is not None:
                    entry[f"up_rate_{h}_pct"] = rate
                    entry[f"edge_{h}_pp"] = round(rate - PATTERN_BASELINE_UP_RATE[h], 2)
            if confirmed is not None:
                entry["volume_confirmed"] = confirmed
                entry["volume_ratio"] = round(float(vol_ratio.iloc[i]), 2)
                tag = "hivol" if confirmed else "lovol"
                for h in ("5d", "6m"):                 # the measured up-rate on THIS kind of volume
                    r = s.get(f"up_rate_{h}_{tag}")
                    if r is not None:
                        entry[f"up_rate_{h}_on_this_volume_pct"] = r
            out.append(entry)
    return out


def latest_indicator_snapshot(ohlcv: pd.DataFrame) -> dict:
    """Real, human-facing indicator VALUES for the most recent session.

    These are current facts (not forecasts) shown to the user alongside the band, per the
    hard rules. No market join needed here. Returns a sparse dict when history is too short.
    """
    df = ohlcv.copy()
    close = df["close"]
    if len(df) < 35:
        return {"insufficient_history": True, "sessions": len(df)}

    ma50 = ta.sma(close, length=50)
    ma200 = ta.sma(close, length=200)
    macd = ta.macd(close, fast=12, slow=26, signal=9)
    rsi = ta.rsi(close, length=14)

    def _v(series):
        """Latest value, or None.

        pandas_ta returns None — not a NaN series — when the window is longer than the history it
        was given. A stock listed 120 sessions ago genuinely HAS no 200-day MA, and since v4 this
        snapshot is also built for exactly those symbols (infer._insufficient), so the honest
        answer is a null, not an AttributeError.
        """
        if series is None:
            return None
        val = series.iloc[-1]
        return None if pd.isna(val) else round(float(val), 2)

    def _above(ma):
        val = _v(ma)
        return None if val is None else bool(close.iloc[-1] > val)

    macd_state, days_since_cross = None, None
    if macd is not None:
        macd_line, macd_sig = macd.iloc[:, 0], macd.iloc[:, 2]
        if not (pd.isna(macd_line.iloc[-1]) or pd.isna(macd_sig.iloc[-1])):
            macd_state = "bullish" if macd_line.iloc[-1] > macd_sig.iloc[-1] else "bearish"
            diff_sign = np.sign((macd_line - macd_sig).dropna())
            crosses = diff_sign.ne(diff_sign.shift())
            days_since_cross = (int((~crosses[::-1].cumsum().astype(bool)).sum())
                                if crosses.any() else None)

    return {
        "price": _v(close),
        "rsi_14": _v(rsi),
        "ma_50": _v(ma50),
        "ma_200": _v(ma200),
        "above_ma_50": _above(ma50),
        "above_ma_200": _above(ma200),
        "macd_state": macd_state,
        "sessions_since_macd_cross": days_since_cross,
        **_volume_block(df),
        **_patterns_block(df),
    }


def _volume_block(df: pd.DataFrame) -> dict:
    """Real, human-facing VOLUME facts for the latest session (master-plan-v5).

    Volume confirms price: a move on heavy volume is better-supported than the same move on thin
    trading. These are current FACTS (not forecasts), shown alongside RSI/MAs — never a forecast.
    Returns {} rather than nulls when the 20-day window isn't there yet, so a too-new symbol's
    snapshot simply omits the block instead of carrying meaningless zeros.

    Note on OBV: the CUMULATIVE OBV level is scale-dependent and meaningless across stocks, so we
    only ever surface its DIRECTION and whether it confirms the price move — never the raw number.
    """
    vol = df["volume"].astype(float)
    close = df["close"].astype(float)
    if len(df) < 20:
        return {}

    out: dict = {}

    # Volume vs its own 20-day average — the headline "unusual interest" signal.
    avg20 = vol.rolling(20).mean().iloc[-1]
    if not pd.isna(avg20) and avg20 > 0:
        ratio = float(vol.iloc[-1] / avg20)
        out["volume"] = {
            "latest": int(vol.iloc[-1]),
            "avg_20d": int(round(avg20)),
            "ratio_to_avg": round(ratio, 2),
            "read": ("well above average" if ratio >= 2 else
                     "above average" if ratio >= 1.25 else
                     "below average" if ratio <= 0.75 else "about average"),
        }

    # OBV direction over the last ~20 sessions, and whether it CONFIRMS the price move. A classic
    # warning is price rising while OBV falls — buying pressure not actually backing the move.
    obv = ta.obv(close, vol)
    if obv is not None and len(df) > 21:
        obv_chg = float(obv.iloc[-1] - obv.iloc[-21])
        price_chg = float(close.iloc[-1] - close.iloc[-21])
        confirms = None
        if price_chg != 0 and obv_chg != 0:
            confirms = (price_chg > 0) == (obv_chg > 0)
        out["obv"] = {
            "direction_20d": "rising" if obv_chg > 0 else "falling" if obv_chg < 0 else "flat",
            # False = a divergence (price and volume-flow disagree) — worth flagging, not a signal.
            "confirms_price": confirms,
        }

    # MFI(14) — a volume-weighted RSI, a sharper overbought/oversold read than RSI alone.
    mfi = ta.mfi(df["high"].astype(float), df["low"].astype(float), close, vol, length=14)
    if mfi is not None and not pd.isna(mfi.iloc[-1]):
        out["mfi_14"] = round(float(mfi.iloc[-1]), 2)

    return out


def _patterns_block(df: pd.DataFrame) -> dict:
    """Detected patterns + the caveat, so the numbers never travel without their context."""
    patterns = candlestick_patterns(df)
    if not patterns:
        return {"patterns": []}
    return {"patterns": patterns, "patterns_note": PATTERNS_NOTE}
