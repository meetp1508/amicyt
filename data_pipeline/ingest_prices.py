"""Price ingestion — backs get_price_history (Step 1).

Fetch OHLCV live via yfinance (NSE `.NS`, BSE `.BO` fallback) and upsert into Supabase
`price_history` as a cache. Called on demand by orchestrator.tools.get_price_history and
in bulk by the daily GitHub Actions cron (refreshes symbols already cached; never bulk-
loads new ones).

Why yfinance and not openchart: NSE's charting API IP-blocks datacenter traffic (this
server, Render, GitHub Actions), so openchart returns no data there. See CLAUDE.md.

**Two invariants this module exists to hold** — every number downstream (indicators, the
model's features, the answer the user reads) is only as good as the rows written here:

1. *Never silently lose a session.* Yahoo sometimes publishes a daily bar with
   open/high/low/volume but a NaN close (real case: JSWSTEEL, 2026-07-09). The old code
   did `dropna(subset=["close"])`, which deleted the day — so the newest cached row was the
   *previous* session and the system reported it as current. We now repair the close from an
   independent source (see data_pipeline.quotes) and record where it came from. A row that
   cannot be repaired is left out rather than written as NULL, because prediction_engine
   casts closes to float; the gap is reported at the tool boundary instead.

2. *Never cache an unsettled close.* During a live session Yahoo's daily bar carries the
   current tick as its "close". Storing that would let an intraday price masquerade as an
   official one. Only sessions at or before `last_completed_session()` are written.
"""

from __future__ import annotations

import datetime as dt

import pandas as pd
import yfinance as yf

from data_pipeline.market_calendar import last_completed_session
from data_pipeline.quotes import intraday_ohlc, repair_close
from data_pipeline.resolve import resolved_name
from db.client import (
    get_instrument_id, get_or_create_instrument, get_supabase, is_stock, select_all,
)

# ~2 years of daily history on first fetch — enough for the 200-day MA and 6m horizon (Step 2).
DEFAULT_PERIOD = "2y"
EXCHANGE_SUFFIXES = (".NS", ".BO")  # NSE first, BSE fallback


def _normalize(symbol: str) -> str:
    """Canonical symbol: upper-cased, trimmed, with any exchange suffix stripped."""
    s = symbol.strip().upper()
    for suffix in EXCHANGE_SUFFIXES:
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    return s


def _fetch_ohlcv(symbol: str, start: dt.date | None = None) -> pd.DataFrame:
    """Fetch daily OHLCV for `symbol`, trying NSE then BSE.

    Returns a DataFrame with a `date` column + open/high/low/close/volume, or an empty
    DataFrame if neither exchange has data. `start` (inclusive) enables incremental fetch;
    when None, pulls DEFAULT_PERIOD.
    """
    for suffix in EXCHANGE_SUFFIXES:
        ticker = yf.Ticker(f"{symbol}{suffix}")
        if start is not None:
            raw = ticker.history(start=start, interval="1d",
                                 auto_adjust=False, actions=False)
        else:
            raw = ticker.history(period=DEFAULT_PERIOD, interval="1d",
                                 auto_adjust=False, actions=False)
        if raw is not None and not raw.empty:
            return _clean(raw)
    return pd.DataFrame()


def _clean(raw: pd.DataFrame) -> pd.DataFrame:
    """Normalize a yfinance frame: tz-aware index -> date column, int volume.

    A NaN close is KEPT here — it marks a session the provider holed, and _repair_closes
    decides what to do about it. Only a bar with no prices at all is dropped.
    """
    df = raw.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].copy()
    df = df.dropna(subset=["open", "high", "low", "close"], how="all")
    df.index = [ts.date() for ts in df.index]  # tz-aware (Asia/Kolkata) -> plain date
    df = df.reset_index(names="date")
    df["volume"] = df["volume"].fillna(0).astype("int64")
    return df


def _drop_unsettled(df: pd.DataFrame, as_of: dt.date | None = None) -> pd.DataFrame:
    """Keep only sessions whose official close has settled (invariant 2)."""
    if df.empty:
        return df
    cutoff = as_of or last_completed_session()
    return df[df["date"] <= cutoff]


def _repair_closes(symbol: str, df: pd.DataFrame) -> tuple[pd.DataFrame, list[dt.date]]:
    """Fill closes the provider left NaN (invariant 1).

    Returns the frame with a `close_source` column and the list of sessions that could not
    be repaired from any source. Unrepairable rows are dropped, never written as NULL —
    prediction_engine does `astype(float)` on closes and a NULL would poison every rolling
    window that spans it.
    """
    if df.empty:
        return df, []

    df = df.copy()
    df["close_source"] = "official"
    holes = df.index[df["close"].isna()]
    if len(holes) == 0:
        return df, []

    unrepaired: list[dt.date] = []
    for i in holes:
        session = df.at[i, "date"]
        repaired = repair_close(symbol, session)
        if repaired is None:
            unrepaired.append(session)
            continue
        df.at[i, "close"], df.at[i, "close_source"] = repaired

        # A holed bar is usually degenerate too (Yahoo gave 09 Jul open=high=low=1232.30),
        # which would fake a doji for ADX/Bollinger/pattern code. Rebuild the real range.
        ohlc = intraday_ohlc(symbol, session)
        if ohlc:
            for field, value in ohlc.items():
                df.at[i, field] = value

    return df[df["close"].notna()], unrepaired


def _latest_cached_date(instrument_id: int) -> dt.date | None:
    """Most recent cached date for an instrument, or None if nothing is cached."""
    res = (get_supabase().table("price_history")
           .select("date").eq("instrument_id", instrument_id)
           .order("date", desc=True).limit(1).execute())
    if res.data:
        return dt.date.fromisoformat(res.data[0]["date"])
    return None


def ingest_symbol(symbol: str) -> int:
    """Fetch OHLCV for `symbol` and upsert into price_history. Returns rows written.

    Incremental: if the symbol is already cached, fetch only from the last cached date
    onward (re-upserting that day is harmless thanks to the unique(instrument_id, date)
    constraint). First-time symbols get the full DEFAULT_PERIOD window.

    The instruments row is created only once data is confirmed, so bogus tickers never
    leave a dead instrument behind.
    """
    symbol = _normalize(symbol)
    existing_id = get_instrument_id(symbol)  # no create yet

    start = _latest_cached_date(existing_id) if existing_id else None
    df = _fetch_ohlcv(symbol, start=start)
    df = _drop_unsettled(df)
    if df.empty:
        return 0

    df, unrepaired = _repair_closes(symbol, df)
    if unrepaired:
        print(f"[ingest_prices] {symbol}: no close from any source for "
              f"{', '.join(d.isoformat() for d in unrepaired)}")
    if df.empty:
        return 0

    # Record the company name resolution just learned. It costs nothing here (it is already in
    # memory) and it is what lets a LATER process — one that served this symbol off the cached
    # fast path and never called Screener — still tell the model WHICH company it fetched.
    instrument_id = existing_id or get_or_create_instrument(
        symbol, name=resolved_name(symbol))
    rows = [
        {
            "instrument_id": instrument_id,
            "date": r.date.isoformat(),
            "open": None if pd.isna(r.open) else float(r.open),
            "high": None if pd.isna(r.high) else float(r.high),
            "low": None if pd.isna(r.low) else float(r.low),
            "close": float(r.close),
            "volume": int(r.volume),
            "close_source": r.close_source,
        }
        for r in df.itertuples(index=False)
    ]
    get_supabase().table("price_history").upsert(
        rows, on_conflict="instrument_id,date"
    ).execute()
    return len(rows)


def ingest_index(symbol: str, yf_ticker: str,
                 instrument_type: str = "sector_index") -> int:
    """Fetch an INDEX by its RAW yfinance ticker and upsert into price_history.

    An index (sector: NIFTY_BANK / ^NSEBANK — or market: NIFTY50 / ^NSEI, INDIAVIX / ^INDIAVIX)
    is stored like any stock so prediction_engine reuses the exact same pipeline against it
    (master-plan-v3 Phase 1; market indices added by v4). It differs only in that its yfinance
    ticker isn't `{symbol}.NS` — so we bypass the .NS/.BO suffix loop and fetch the ticker
    verbatim. The instrument is created (once data is confirmed) with the given `instrument_type`,
    which keeps it out of every stock-facing path (see db.client.is_stock). Incremental like
    ingest_symbol. Returns rows written.
    """
    symbol = _normalize(symbol)
    existing_id = get_instrument_id(symbol)
    start = _latest_cached_date(existing_id) if existing_id else None

    raw = yf.Ticker(yf_ticker).history(
        start=start, interval="1d", auto_adjust=False, actions=False) if start is not None \
        else yf.Ticker(yf_ticker).history(
            period=DEFAULT_PERIOD, interval="1d", auto_adjust=False, actions=False)
    if raw is None or raw.empty:
        return 0
    # An index has no Screener page to repair a holed close from, so a NaN close is simply
    # skipped. Unsettled sessions are excluded for the same reason stocks are.
    df = _drop_unsettled(_clean(raw)).dropna(subset=["close"])
    if df.empty:
        return 0

    instrument_id = existing_id or get_or_create_instrument(
        symbol, instrument_type=instrument_type)
    rows = [
        {
            "instrument_id": instrument_id,
            "date": r.date.isoformat(),
            "open": None if pd.isna(r.open) else float(r.open),
            "high": None if pd.isna(r.high) else float(r.high),
            "low": None if pd.isna(r.low) else float(r.low),
            "close": float(r.close),
            "volume": int(r.volume),
        }
        for r in df.itertuples(index=False)
    ]
    get_supabase().table("price_history").upsert(
        rows, on_conflict="instrument_id,date").execute()
    return len(rows)


def refresh_cached_symbols() -> int:
    """Refresh every symbol already in `instruments` (daily cron entrypoint, Step 5).

    Also serves as the Supabase keep-alive ping. Returns total rows written. INDICES — sector
    (NIFTY_BANK) and market (NIFTY50, INDIAVIX) — are refreshed via their raw yfinance ticker from
    the matching registry, since `NIFTY_BANK.NS` / `NIFTY50.NS` don't exist. An index whose type
    has no registry entry is SKIPPED LOUDLY: it used to fall through a bare `if tk:` and silently
    never update again, which is precisely how a market frame goes stale without anyone noticing.
    """
    # select_all: a bare execute() caps at 1000 rows, so past 1000 instruments the daily refresh
    # would silently stop refreshing the rest of the universe.
    instruments = select_all(get_supabase().table("instruments")
                             .select("symbol,instrument_type"))

    tickers: dict[str, dict[str, str]] = {"sector_index": {}, "market_index": {}}
    try:
        from data_pipeline.sectors import index_yf_tickers
        tickers["sector_index"] = index_yf_tickers()      # canonical symbol -> raw yf ticker
    except Exception:
        pass
    try:
        from data_pipeline.market_indices import index_yf_tickers as market_yf_tickers
        tickers["market_index"] = market_yf_tickers()
    except Exception:
        pass

    total = 0
    for row in instruments:
        symbol = row["symbol"]
        kind = row.get("instrument_type")
        try:
            if is_stock(row):
                total += ingest_symbol(symbol)
                continue
            if kind == "mutual_fund":
                from data_pipeline.ingest_funds import refresh_fund
                total += refresh_fund(symbol)      # NAV via AMFI/mfapi, never yfinance
                continue
            tk = tickers.get(kind, {}).get(symbol.upper().strip())
            if not tk:
                print(f"[refresh] {symbol}: no yfinance ticker registered for "
                      f"instrument_type={kind!r} — NOT refreshed")
                continue
            total += ingest_index(symbol, tk, instrument_type=kind)
        except Exception as e:
            # Per-symbol resilient: one delisted ticker or yfinance hiccup must not abort the
            # nightly refresh for every symbol after it.
            print(f"[refresh] {symbol}: {e}")

    # Pre-warm the CURATED fund universe (BUGS M14/M15) so "which funds returned the most" can rank
    # across categories from cache instead of ~50 live fetches on the first user question. Bounded
    # to the curated list and cache-first (12h freshness), so this adds at most one fetch per fund
    # per day. Best-effort — a fund-feed hiccup must not abort the stock refresh above.
    try:
        from data_pipeline.fund_universe import CURATED_FUNDS
        from data_pipeline.ingest_funds import refresh_fund
        for code, _name in {c: n for lst in CURATED_FUNDS.values() for c, n in lst}.items():
            try:
                total += refresh_fund(code)
            except Exception as e:
                print(f"[refresh] curated fund {code}: {e}")
    except Exception as e:
        print(f"[refresh] curated fund pre-warm skipped: {e}")
    return total


def ensure_market_indices() -> int:
    """Create/refresh the market indices (Nifty 50, India VIX) — v4 "market-regime context".

    Idempotent, so the daily cron just calls it: the first run creates the instruments rows and
    backfills their candles, every run after is a small incremental fetch. Returns rows written.
    """
    from data_pipeline.market_indices import index_yf_tickers as market_yf_tickers

    total = 0
    for symbol, ticker in market_yf_tickers().items():
        try:
            total += ingest_index(symbol, ticker, instrument_type="market_index")
        except Exception as e:
            print(f"[market-index] {symbol}: {e}")
    return total


if __name__ == "__main__":
    print("rows written:", refresh_cached_symbols())
