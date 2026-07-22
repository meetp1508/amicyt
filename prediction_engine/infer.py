"""Inference — backs get_prediction (Step 2).

Computes features on demand for whatever symbol + horizon is asked, runs the matching
calibrated model, and maps the calibrated probability to a QUALITATIVE BAND.

Returns the band + the real indicator values used. The calibrated probability is computed
and persisted to `predictions` (internal only, for Loop-2 backfill) but is NEVER surfaced.
"""

from __future__ import annotations

import datetime as dt
from functools import lru_cache
from pathlib import Path
from typing import Any

import pandas as pd

from data_pipeline.ingest_prices import ingest_index, ingest_symbol
from data_pipeline.market_calendar import last_completed_session
from data_pipeline.market_indices import INDIAVIX, NIFTY50
from db.client import get_instrument_id, get_supabase, select_all
from prediction_engine.features import (
    compute_features, latest_indicator_snapshot, market_features, sector_features, vix_features,
)
from prediction_engine.regime import classify_regime

MODEL_PATH = Path(__file__).resolve().parent / "model.pkl"

# Data-sufficiency gate (master-plan-v4 "Accuracy 2"). The binding constraint is NOT the 200-day
# MA — it's mom_12_1 = close.shift(21) / close.shift(252), which needs 253 sessions to be real.
# This used to be 210, which let 210-252-session symbols through the front door only to fail the
# NaN check below: same refusal, but reported with less information. Gate on the true requirement
# so a too-new listing is identified as too new.
MIN_SESSIONS = 260        # 253 for mom_12_1 (see features.py) + slack
MARKET_TICKER = "^NSEI"   # Nifty 50, for market-relative features (matches train.py)

# Liquidity caveat (master-plan-v5 Step 4) — a SECOND, independent data-quality dimension beside the
# history-length gate above. A stock can have ten years of candles and still be too thinly traded
# for its technicals to mean much: wide spreads, and a retail exit moves the price itself. This
# NEVER refuses the band (unlike insufficient_history); it attaches a caveat the model must relay.
# Turnover (close x volume), not share count — a ₹50 stock and a ₹5,000 stock aren't comparable by
# shares traded. The ₹1-crore line is a rule of thumb, like the diversification caps in tools.py.
LIQUIDITY_WINDOW = 30          # sessions of daily turnover to summarise
THIN_TURNOVER_CR = 1.0         # ₹ crore/day median below which a retail exit can move the price

# Calibrated probability → band. Internal probability never leaves this module as a number.
BAND_THRESHOLDS = [
    (0.90, "Very likely"),
    (0.65, "Likely"),
    (0.35, "Roughly an even chance"),
    (0.10, "Unlikely"),
    (0.00, "Very unlikely"),
]

EVEN_CHANCE = "Roughly an even chance"


def probability_to_band(calibrated_probability: float) -> str:
    """Map a calibrated probability to its qualitative band (highest matching threshold)."""
    for threshold, band in BAND_THRESHOLDS:
        if calibrated_probability >= threshold:
            return band
    return "Very unlikely"


def _lean(probability: float, band: str) -> str | None:
    """Which way the band leans — or None inside the even-chance band.

    We used to always emit "up" if p >= 0.5 else "down", so a 50.4% probability was surfaced as a
    lean and the analyst dutifully wrote "leaning slightly positive". The v4 per-regime evaluation
    showed what that lean is actually worth: in a bull tape the 6m model's directional accuracy is
    41% — WORSE THAN A COIN FLIP — while it kept reporting "up", because momentum features say up
    right up until the turn. Pooled accuracy hid it (the bear-tape error points the other way and
    the two cancel).

    A band this wide exists precisely because the model cannot tell direction here. Splitting it on
    the 0.5 boundary hands the user a confident-sounding signal that the measurement says is not
    there. So inside the even-chance band there is NO lean, and the prompt forbids inventing one.
    Outside it (Likely / Unlikely / …) the band itself already carries the direction.
    """
    return None if band == EVEN_CHANCE else ("up" if probability >= 0.5 else "down")


@lru_cache(maxsize=1)
def _load_model() -> dict:
    if not MODEL_PATH.exists():
        raise FileNotFoundError(
            "model.pkl not found — train it first: `python -m prediction_engine.train`")
    import joblib
    return joblib.load(MODEL_PATH)


# --- session-scoped caches --------------------------------------------------
# These used to be @lru_cache, i.e. fetched ONCE per process and never again. On a long-running
# server (Render runs for days) that quietly broke get_prediction outright: compute_features joins
# the Nifty frame on an EXACT date, so the moment a stock's cache advanced past the frozen market
# frame — which happens the first time a close settles while the process is up — every market
# feature on the newest row went NaN, and predict() rejects any row with a NaN feature. Every band,
# scan and sector view degraded to "insufficient history for a reliable view" until someone
# restarted the app.
#
# Keying on last_completed_session() means the cache is reused all day and refreshes exactly when a
# new session settles, which is the only moment the answer can change.
_cache: dict[str, dict] = {"market": {}, "sector": {}, "symbol_sector": {}, "vix": {},
                           "vix_feats": {}, "regime": {}}


def _live_index_closes(yf_ticker: str) -> pd.DataFrame:
    """date+close straight from yfinance — the fallback for a DB that isn't seeded yet."""
    import yfinance as yf

    raw = yf.Ticker(yf_ticker).history(
        period="2y", interval="1d", auto_adjust=False, actions=False)
    m = raw.rename(columns=str.lower)[["close"]].copy()
    m["date"] = [ts.date() for ts in raw.index[: len(m)]]
    return m


def _index_closes(symbol: str, min_rows: int = 60) -> pd.DataFrame | None:
    """date+close for a cached INDEX instrument, refreshed on demand. None if unavailable.

    Same read as _sector_feats does for a sector index — market indices (Nifty 50, India VIX) are
    just instruments too (v4), so one helper serves both.
    """
    instrument_id = get_instrument_id(symbol)
    _refresh_if_stale(symbol, instrument_id)
    if instrument_id is None:
        instrument_id = get_instrument_id(symbol)     # created by the refresh above, if it existed
        if instrument_id is None:
            return None

    rows = select_all(get_supabase().table("price_history").select("date,close")
                      .eq("instrument_id", instrument_id).order("date"))
    rows = [r for r in rows if r["close"] is not None]
    if len(rows) < min_rows:
        return None
    df = pd.DataFrame(rows)
    df["close"] = df["close"].astype(float)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df


def _market_feats():
    """Per-date Nifty features for market-relative inputs, refreshed once per trading session.

    DB-FIRST since v4. This used to pull ^NSEI live from yfinance every session, which quietly made
    EVERY band, scan and sector view depend on a third-party fetch succeeding right then — one blip
    and the whole prediction surface went dark. The Nifty is now a cached `market_index` instrument
    like any other price series, so it's as durable as the stock data it's joined against.
    yfinance remains the fallback for a database that hasn't been seeded yet (first deploy, before
    the daily cron's ensure_market_indices() has run).
    """
    session = last_completed_session()
    hit = _cache["market"]
    if hit.get("session") == session and hit.get("frame") is not None:
        return hit["frame"]

    frame = None
    try:
        closes = _index_closes(NIFTY50)
        if closes is not None:
            frame = market_features(closes)
    except Exception:
        frame = None                       # fall through to the live fetch
    if frame is None:
        try:
            frame = market_features(_live_index_closes(MARKET_TICKER))
        except Exception:
            if hit.get("frame") is not None:
                return hit["frame"]        # a network blip must not take predictions down
            raise
    _cache["market"] = {"session": session, "frame": frame}
    return frame


def _vix_feats():
    """Per-date India VIX features for compute_features (v4 candidate input), session-cached.

    Supplied even though the SHIPPED model (nifty500-v3) doesn't read VIX: without it, training a
    model on the '+vix' feature set would produce a model.pkl whose columns are NaN at inference,
    and every band would silently degrade to "insufficient history". Wiring it now costs one cached
    DB read and removes that trap. None when VIX isn't cached — the baseline model is unaffected.
    """
    session = last_completed_session()
    hit = _cache["vix_feats"]
    if hit.get("session") == session:
        return hit.get("frame")

    frame = None
    try:
        closes = _index_closes(INDIAVIX, min_rows=60)
        if closes is not None:
            frame = vix_features(closes)
    except Exception:
        frame = None
    _cache["vix_feats"] = {"session": session, "frame": frame}
    return frame


def _vix_regime() -> dict | None:
    """India VIX now, and where that sits in its own trailing year. A FACT, not a forecast.

    The percentile is the point: a bare "12.25" is unreadable, while "12.25 — the 18th percentile
    of the past year, i.e. an unusually calm tape" tells the user how much a technical signal is
    worth right now. This is DISPLAY ONLY — VIX is not a model input, and does not move the band
    (CLAUDE.md: no feature ships without an ablation win). None when VIX isn't cached yet.
    """
    session = last_completed_session()
    hit = _cache["vix"]
    if hit.get("session") == session:
        return hit.get("value")

    value = None
    try:
        closes = _index_closes(INDIAVIX, min_rows=30)
        if closes is not None:
            level = float(closes["close"].iloc[-1])
            trailing = closes["close"].tail(252)
            percentile = float((trailing <= level).mean() * 100)
            value = {
                "india_vix": round(level, 2),
                "percentile_1y": round(percentile),
                "read": ("calm" if percentile < 25 else
                         "elevated" if percentile > 75 else "normal"),
                "as_of": str(closes["date"].iloc[-1]),
                "note": ("Volatility context only. An elevated tape means technical signals "
                         "deserve less weight — it does NOT change the band."),
            }
    except Exception:
        value = None                       # VIX is context; never take a prediction down over it
    _cache["vix"] = {"session": session, "value": value}
    return value


def _market_regime() -> dict | None:
    """What the Nifty itself is doing — bull / bear / sideways. A FACT, not a forecast.

    Reads the same cached Nifty series _market_feats() uses, but goes to _index_closes directly:
    market_features() drops `close` (features.py), and classify_regime needs the raw series. One
    extra cached DB read per session, and _market_feats keeps the stale-frame fallback that the C3
    regression test guards — worth more than saving the read.

    DISPLAY ONLY, and pointedly so. The obvious use of a regime label is to condition the band on
    it; that was measured (train.py, `--calibrate`, 2026-07-14) and REJECTED — per-regime
    calibration came out WORSE at both horizons, because the tape->outcome relationship is not
    stationary, so a calibrator fitted on past bull sessions just misprices the next ones harder.
    So this tells the reader what the market is doing. It does not tell the model anything.
    """
    session = last_completed_session()
    hit = _cache["regime"]
    if hit.get("session") == session:
        return hit.get("value")

    value = None
    try:
        closes = _index_closes(NIFTY50, min_rows=200)      # 200 sessions or there is no 200-DMA
        if closes is not None:
            label = str(classify_regime(closes["close"]).iloc[-1])
            close = closes["close"]
            level = float(close.iloc[-1])
            peak = float(close.cummax().iloc[-1])
            ma200 = float(close.rolling(200).mean().iloc[-1])
            value = {
                "regime": label,
                "nifty": round(level, 2),
                "pct_from_peak": round((level / peak - 1) * 100, 1),
                "above_200dma": bool(level > ma200),
                "as_of": str(closes["date"].iloc[-1]),
                "basis": ("Nifty 50 against its own 200-day MA and its drawdown from the running "
                          "peak — bear at 10% off the peak, bull within 5% of it and above the MA."),
                "note": ("Market backdrop only. It does NOT move the band: conditioning the band on "
                         "the regime was measured and rejected (worse out of sample). Treat it as "
                         "context for how much any technical read is worth today."),
            }
    except Exception:
        value = None                       # context; never take a prediction down over it
    _cache["regime"] = {"session": session, "value": value}
    return value


def _calibrator_for(model: dict, horizon: str):
    """The calibrator to score this row with: today's regime's, if one shipped. Else the pooled one.

    `horizons_by_regime` is an OPTIONAL key. It is absent from every model.pkl shipped so far —
    per-regime calibration lost its ablation (train.py) — so this returns the pooled calibrator and
    behaves exactly as it always has.

    It is wired anyway, for the reason _vix_feats() is wired for a model that doesn't read VIX: the
    alternative is a trap. If someone flips REGIME_CALIBRATED_HORIZONS on a future dataset that
    earns it, train.py would write per-regime calibrators into model.pkl and inference would
    silently ignore them, and the shipped bands would not be the bands that were measured. Wiring
    the consumer now costs one dict lookup and removes that whole class of mistake.

    Falls back to pooled on ANY doubt: no such key, no regime today (an unseeded DB, a network-dark
    session), an 'unknown' regime (the Nifty has under 200 sessions cached), or a regime that never
    earned its own calibrator. A band must never depend on a regime lookup succeeding.
    """
    by_regime = (model.get("horizons_by_regime") or {}).get(horizon)
    if not by_regime:
        return model["horizons"][horizon]
    current = (_market_regime() or {}).get("regime")
    return by_regime.get(current) or model["horizons"][horizon]


def _liquidity(df: pd.DataFrame) -> dict | None:
    """Median daily traded VALUE + a thin-liquidity caveat (master-plan-v5 Step 4). A FACT.

    A stock with plenty of history can still be too thinly traded for its technical signals to mean
    much. This is the caveat for exactly that case — reported alongside the band, never in place of
    it. Turnover = close x volume in ₹, summarised as a MEDIAN (robust to a single frantic session)
    and reported in ₹ crore. None when there's no volume to summarise.
    """
    if "volume" not in df.columns or len(df) < 20:
        return None
    tail = df.tail(LIQUIDITY_WINDOW)
    turnover = tail["close"].astype(float) * tail["volume"].astype(float)
    turnover = turnover[turnover > 0]
    if turnover.empty:
        return None
    median_cr = float(turnover.median()) / 1e7          # ₹ -> ₹ crore (1 crore = 1e7)
    return {
        "median_daily_turnover_cr": round(median_cr, 2),
        "window_sessions": int(len(tail)),
        "thin": median_cr < THIN_TURNOVER_CR,
        "read": ("very thin" if median_cr < THIN_TURNOVER_CR else
                 "moderate" if median_cr < 5 * THIN_TURNOVER_CR else "adequate"),
        "note": ("Median daily traded value (close x volume) over the window, in ₹ crore. Below "
                 f"~₹{THIN_TURNOVER_CR:g} crore/day a retail exit can move the price and spreads "
                 "widen, so technical signals deserve less trust — say so plainly when `thin` is "
                 "true. A risk/data-quality caveat only; it does NOT change the band."),
    }


def _market_relative(feats_df: pd.DataFrame) -> dict:
    """The stock's standing vs the Nifty 50 — already computed as model features, never shown.

    excess_ret_* have been model inputs since Step 2, but get_prediction only ever surfaced the
    SECTOR-relative view, so the user couldn't see whether a stock was beating the market or just
    rising with it. v4's "Done when" for market-regime context is exactly this line.
    """
    def _pct(col):
        v = feats_df[col].iloc[-1]
        return None if pd.isna(v) else round(float(v) * 100, 2)

    above = feats_df["mkt_above_ma200"].iloc[-1]
    trend = None if pd.isna(above) else (
        "Nifty above its 200-day MA" if above else "Nifty below its 200-day MA")
    return {
        "index": "Nifty 50",
        "vs_market_20d_pct": _pct("excess_ret_20d"),    # stock's 1m return minus the Nifty's
        "vs_market_60d_pct": _pct("excess_ret_60d"),    # 3m
        "market_trend": trend,
    }


def _symbol_sector(symbol: str) -> str | None:
    """The stock's canonical sector from `instruments` (auto-tagged at creation). None if untagged."""
    session = last_completed_session()
    store = _cache["symbol_sector"]
    if store.get("session") != session:
        store.clear()
        store["session"] = session
    if symbol in store:
        return store[symbol]
    try:
        rows = (get_supabase().table("instruments").select("sector")
                .eq("symbol", symbol).limit(1).execute().data)
        sector = rows[0].get("sector") if rows else None
    except Exception:
        return None
    store[symbol] = sector
    return sector


def _sector_feats(sector: str):
    """Per-date sector-index features, read from the cached price_history (no network).

    Returns None when the sector has no index (43% of the universe) or it isn't backfilled — the
    caller then lets compute_features fall back to the market frame with has_sector_index=0, so a
    feature is never NaN and get_prediction keeps working for every symbol.
    """
    from data_pipeline.sectors import sector_index

    session = last_completed_session()
    store = _cache["sector"]
    if store.get("session") != session:
        store.clear()
        store["session"] = session
    if sector in store:
        return store[sector]

    frame = None
    idx = sector_index(sector)
    if idx and (instrument_id := get_instrument_id(idx["symbol"])) is not None:
        rows = select_all(get_supabase().table("price_history").select("date,close")
                          .eq("instrument_id", instrument_id).order("date"))
        rows = [r for r in rows if r["close"] is not None]
        if len(rows) >= 60:
            df = pd.DataFrame(rows)
            df["close"] = df["close"].astype(float)
            df["date"] = pd.to_datetime(df["date"]).dt.date
            frame = sector_features(df)
    store[sector] = frame
    return frame


def _sector_relative(feats_df: pd.DataFrame, sector: str) -> dict | None:
    """Real, citable sector-relative momentum for the latest session (a FACT, not a forecast)."""
    from data_pipeline.sectors import sector_index

    def _pct(col):
        v = feats_df[col].iloc[-1]
        return None if pd.isna(v) else round(float(v) * 100, 2)

    idx = sector_index(sector)
    return {
        "sector": sector,
        "sector_index": idx["label"] if idx else None,
        "vs_sector_20d_pct": _pct("sect_excess_ret_20d"),   # stock's 1m return minus its sector's
        "vs_sector_60d_pct": _pct("sect_excess_ret_60d"),   # 3m
    }


def _refresh_if_stale(symbol: str, instrument_id: int | None) -> None:
    """Re-ingest `symbol` when the cache doesn't reach the last COMPLETED session.

    This module used to fetch ONLY when the instrument row was absent, so a symbol that was cached
    weeks ago (or on a day the cron didn't run) kept serving weeks-old candles. get_price_history
    has always had this freshness check — get_prediction did not, so a single answer could quote
    today's close from one tool and compute its RSI/MAs from three-week-old data in another, with
    no data_gap to say so.
    """
    if instrument_id is None:
        ingest_symbol(symbol)          # first sight — creates the instrument iff data exists
        return

    latest = (get_supabase().table("price_history").select("date")
              .eq("instrument_id", instrument_id)
              .order("date", desc=True).limit(1).execute().data)
    cached = dt.date.fromisoformat(latest[0]["date"]) if latest else None
    if cached is not None and cached >= last_completed_session():
        return

    # An index is NOT `{symbol}.NS` — ingest_symbol would look up "NIFTY_BANK.NS" / "NIFTY50.NS",
    # find nothing, and silently leave the index frozen forever. Refresh it by its real yfinance
    # ticker, from whichever registry knows it (sector indices, or v4's market indices).
    from data_pipeline.market_indices import index_yf_tickers as market_tickers
    from data_pipeline.sectors import index_yf_tickers as sector_tickers

    sym = symbol.upper()
    if ticker := sector_tickers().get(sym):
        ingest_index(symbol, ticker, instrument_type="sector_index")
    elif ticker := market_tickers().get(sym):
        ingest_index(symbol, ticker, instrument_type="market_index")
    else:
        ingest_symbol(symbol)


def _load_ohlcv(symbol: str) -> pd.DataFrame | None:
    """Full cached OHLCV series for `symbol`, refreshed on demand. None if unavailable."""
    instrument_id = get_instrument_id(symbol)
    _refresh_if_stale(symbol, instrument_id)
    if instrument_id is None:
        instrument_id = get_instrument_id(symbol)
        if instrument_id is None:
            return None

    # select_all, not a bare execute(): PostgREST silently caps a response at 1000 rows, and this
    # read is ASCENDING — so past ~4 years of daily refresh a bare read would hand back the OLDEST
    # 1000 sessions and the model would happily compute "today's" indicators from them.
    rows = select_all(get_supabase().table("price_history")
                      .select("date,open,high,low,close,volume")
                      .eq("instrument_id", instrument_id).order("date"))
    rows = [r for r in rows if r["close"] is not None]   # a NULL close poisons every rolling window
    if not rows:
        return None
    df = pd.DataFrame(rows)
    for c in ["open", "high", "low", "close", "volume"]:
        df[c] = df[c].astype(float)
    # Supabase returns ISO date strings; the Nifty market frame keys on datetime.date,
    # so normalize here or the market-feature merge silently produces all-NaN.
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df


def _persist(instrument_id: int, as_of, horizon, direction, prob, band, version) -> None:
    """Store the prediction (probability internal-only) for later Loop-2 backfill."""
    try:
        get_supabase().table("predictions").upsert({
            "instrument_id": instrument_id,
            "as_of_date": str(as_of),
            "horizon": horizon,
            "predicted_direction": direction,
            "raw_score": float(prob),
            "calibrated_probability": float(prob),
            "confidence_band": band,
            "model_version": version,
        }, on_conflict="instrument_id,as_of_date,horizon").execute()
    except Exception:
        pass  # persistence is best-effort; never block the answer on it


def _insufficient(symbol: str, horizon: str, df: pd.DataFrame, reason: str) -> dict[str, Any]:
    """The honest no-band payload (master-plan-v4 "Accuracy 2" + "brand-new listings").

    A band computed on thin data looks exactly as confident as one computed on ten years of it,
    which is the whole problem. So we refuse the band — but we do NOT go silent: the indicator
    snapshot degrades gracefully (features.latest_indicator_snapshot), so a three-week-old listing
    still returns its real price and whatever MAs exist, and fundamentals/news need no history at
    all. `status` (not `error`) because nothing failed: this IS the correct answer.
    """
    return {
        "symbol": symbol,
        "horizon": horizon,
        "status": "insufficient_history",
        "sessions": len(df),
        "sessions_needed": MIN_SESSIONS,
        "reason": reason,
        "indicators": latest_indicator_snapshot(df),
        "note": ("No directional band for this symbol — there isn't enough price history to "
                 "compute the model's features honestly. Say so plainly, then answer from "
                 "fundamentals and news, which don't need history."),
    }


def predict(symbol: str, horizon: str = "6m") -> dict[str, Any]:
    """Return {band, direction, indicators, ...} for `symbol` over `horizon`.

    The calibrated probability drives the band and is persisted internally, but is NEVER
    part of the returned payload — only the band plus the real indicator snapshot.

    A symbol with too little history gets `status: insufficient_history` and NO band — see
    _insufficient().
    """
    symbol = symbol.strip().upper()
    model = _load_model()
    if horizon not in model["horizons"]:
        return {"symbol": symbol, "error": f"unsupported horizon '{horizon}'",
                "available": list(model["horizons"])}

    df = _load_ohlcv(symbol)
    if df is None:
        return {"symbol": symbol, "error": "no price data found"}
    if len(df) < MIN_SESSIONS:
        return _insufficient(symbol, horizon, df,
                             "listed too recently for a reliable technical read")

    sector = _symbol_sector(symbol)
    sfeat = _sector_feats(sector) if sector else None
    feats_df = compute_features(df, _market_feats(),
                                sector_feats=sfeat, has_sector_index=sfeat is not None,
                                vix_feats=_vix_feats())
    feat = feats_df[model["features"]].iloc[[-1]]
    if feat.isna().any(axis=None):
        # Long enough, yet a feature still won't compute — gaps or a halted/illiquid series.
        return _insufficient(symbol, horizon, df,
                             "price history has gaps, so some indicators cannot be computed")

    prob = float(_calibrator_for(model, horizon).predict_proba(feat)[:, 1][0])
    band = probability_to_band(prob)
    lean = _lean(prob, band)                 # None inside the even-chance band — see _lean()
    snapshot = latest_indicator_snapshot(df)
    as_of = df["date"].iloc[-1]

    instrument_id = get_instrument_id(symbol)
    if instrument_id is not None:
        # Persist the RAW internal direction, not the (possibly suppressed) user-facing lean:
        # Loop 2 scores the model against what it actually believed, and nulling most rows here
        # would quietly gut accuracy_report(). Internal, exactly like raw_score — never surfaced.
        internal_direction = "up" if prob >= 0.5 else "down"
        _persist(instrument_id, as_of, horizon, internal_direction, prob, band, model["version"])

    horizon_label = {"5d": "next ~1 week", "6m": "next ~6 months"}.get(horizon, horizon)
    out = {
        "symbol": symbol,
        "horizon": horizon,
        "horizon_label": horizon_label,
        "band": band,                 # e.g. "Roughly an even chance"
        "direction": lean,            # "up" / "down", or NULL inside the even-chance band
        "as_of": str(as_of),
        "indicators": snapshot,       # real current facts to cite (RSI, MAs, MACD state)
        "model_version": model["version"],
        "note": ("Qualitative directional view only — no forecast percentage. "
                 "Indicators are current facts, not predictions."),
    }
    if lean is None:
        out["direction_note"] = (
            "The model has NO directional signal here — this is the middle of its range, not a "
            "close call it resolved. Do not say it 'leans' up or down, and do not infer a lean "
            "from the indicators. Say plainly that the model sees roughly an even chance either "
            "way, then let the fundamentals, news and technical facts carry the answer.")
    # Sector-relative momentum: a real, checkable fact (only when a true sector index backs it).
    if sfeat is not None:
        out["sector_relative"] = _sector_relative(feats_df, sector)
    # Market-relative standing + the volatility regime it's happening in (v4 "market-regime
    # context"). Both are current facts, computed from real data — neither moves the band.
    out["market_relative"] = _market_relative(feats_df)
    vix = _vix_regime()
    if vix is not None:
        out["volatility_regime"] = vix
    # What the tape itself is doing (v4 "Accuracy 4"). A fact about the Nifty, not a claim about
    # this stock — and explicitly NOT an input to the band; see _market_regime().
    market_regime = _market_regime()
    if market_regime is not None:
        out["market_regime"] = market_regime
    # Liquidity caveat (v5 Step 4): a second data-quality dimension beside history length. A thin
    # stock still gets its band — with a caveat the model must relay. Never moves the band.
    liquidity = _liquidity(df)
    if liquidity is not None:
        out["liquidity"] = liquidity
    return out


def scan_one(df: pd.DataFrame | None, market_feats: pd.DataFrame,
             model: dict, horizons: list[str] | None = None,
             sector_feats: pd.DataFrame | None = None,
             vix_feats: pd.DataFrame | None = None) -> dict | None:
    """Batch-friendly variant of predict(): bands + indicators for one symbol, all horizons.

    Takes a PRELOADED OHLCV frame plus a shared market_feats + model so a scan over many
    symbols fetches the Nifty frame and loads the model only ONCE. `sector_feats` / `vix_feats` are
    the caller's shared frames (sector: None => market fallback), so the scan computes the EXACT
    same features as predict() and bands stay consistent with get_prediction. Returns
    {horizon: {band, direction, rank_score, indicators, change_pct, ret_20d, ret_60d}} (rank_score
    is the internal calibrated prob — the caller must NOT surface it), or None when history is too
    short / features incomplete.
    """
    if df is None or len(df) < MIN_SESSIONS:
        return None
    horizons = horizons or list(model["horizons"])

    # Fail LOUD if the shipped model needs an input this call wasn't given. Without this, a model
    # trained on the '+vix' set would make every feature row NaN here, scan_one would return None
    # for every symbol, and the nightly scan would write ZERO rows — surfacing to users as a bland
    # "market scan not computed yet" with nothing in any log. A silent, total failure of a feature
    # is far worse than a crash in the cron.
    missing = [c for c in ("vix_level_z", "vix_elevated", "vix_x_mom")
               if c in model["features"] and vix_feats is None]
    if missing:
        raise RuntimeError(
            f"model {model.get('version')} needs {missing}, but scan_one got no vix_feats — "
            f"pass one (see data_pipeline/run_scan.py), or the whole scan silently yields nothing.")

    feats_df = compute_features(df, market_feats,
                                sector_feats=sector_feats,
                                has_sector_index=sector_feats is not None,
                                vix_feats=vix_feats)
    feat_row = feats_df[model["features"]].iloc[[-1]]
    if feat_row.isna().any(axis=None):
        return None

    snapshot = latest_indicator_snapshot(df)
    close = df["close"]
    change_pct = (round((close.iloc[-1] - close.iloc[-2]) / close.iloc[-2] * 100, 2)
                  if len(close) > 1 and close.iloc[-2] else None)

    def _r(v):
        return None if pd.isna(v) else round(float(v), 4)

    ret_20d, ret_60d = _r(feats_df["ret_20d"].iloc[-1]), _r(feats_df["ret_60d"].iloc[-1])

    out: dict[str, dict] = {}
    for h in horizons:
        if h not in model["horizons"]:
            continue
        # _calibrator_for, not model["horizons"][h] directly: if a per-regime calibrator ever ships,
        # the nightly scan must score with the SAME one get_prediction uses, or the screen and the
        # chat would hand a user two different bands for one stock on one day.
        prob = float(_calibrator_for(model, h).predict_proba(feat_row)[:, 1][0])
        out[h] = {
            "band": probability_to_band(prob),
            "direction": "up" if prob >= 0.5 else "down",
            "rank_score": prob,          # INTERNAL only — ranking, never surfaced
            "indicators": snapshot,
            "change_pct": change_pct,
            "ret_20d": ret_20d,
            "ret_60d": ret_60d,
        }
    return out
