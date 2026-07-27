"""Nightly market scan — backs the scan_market discovery tool (#2).

Ranks a BOUNDED universe (curated ~Nifty 100 seed ∪ already-cached symbols) by our own
model and writes the result to the `market_scan` cache table, so the chat path only ever
READS a precomputed table (instant, free) — no live per-symbol compute in a chat turn.

Runs inside the GitHub Actions daily cron via run_daily.py (AFTER prices are refreshed, so
cached symbols are current). Fetches the Nifty market frame and loads the model ONCE, then
reuses the exact feature/model path get_prediction uses (prediction_engine.infer.scan_one)
so scan bands stay consistent with per-symbol predictions.

rank_score (internal calibrated prob) is stored ONLY to order the shortlist — the tool never
surfaces it. Only the qualitative band + real indicators reach the user (CLAUDE.md hard rules).
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from db.client import get_instrument_id, get_supabase, is_stock, select_all
from prediction_engine import infer

SEED_CSV = Path(__file__).resolve().parent / "scan_universe.csv"
UPSERT_CHUNK = 200  # rows per upsert call


def _load_seed() -> dict[str, str | None]:
    """Curated seed symbols -> sector (sector optional). {} if the CSV is missing."""
    if not SEED_CSV.exists():
        return {}
    df = pd.read_csv(SEED_CSV)
    df["symbol"] = df["symbol"].str.upper().str.strip()
    sectors = df["sector"] if "sector" in df.columns else pd.Series([None] * len(df))
    return {s: (sec if isinstance(sec, str) and sec.strip() else None)
            for s, sec in zip(df["symbol"], sectors)}


def _cached_symbols() -> list[str]:
    """Every STOCK already in `instruments` (demand-driven half of the universe).

    Excludes every index — sector (NIFTY_BANK) and market (Nifty 50, India VIX) alike: the
    discovery scan ranks TRADABLE stocks, and an index would otherwise show up in scan_market's
    'which stocks look strong?' shortlist. Sector direction is served by get_sector_overview.
    db.client.is_stock is an allowlist, so a future index type can't leak in here either.
    """
    rows = select_all(get_supabase().table("instruments").select("symbol,instrument_type"))
    return [r["symbol"].upper().strip() for r in rows if is_stock(r)]


def _pct(v) -> float | None:
    return None if v is None else round(float(v) * 100, 2)


def _rows_for_symbol(symbol: str, sector: str | None, market_feats, model) -> list[dict]:
    """Load OHLCV (cache-first, ingesting a first-seen seed name), compute all horizons."""
    df = infer._load_ohlcv(symbol)                 # cache-first; ingests on first sight
    # Same sector + VIX frames predict() would use, so scan bands match get_prediction exactly.
    # Both are session-cached inside infer, so this is one fetch for the whole scan, not per symbol.
    sector_feats = infer._sector_feats(sector) if sector else None
    result = infer.scan_one(df, market_feats, model, sector_feats=sector_feats,
                            vix_feats=infer._vix_feats())
    if not result:
        return []
    instrument_id = get_instrument_id(symbol)
    if instrument_id is None:                       # _load_ohlcv returned data but no row — skip
        return []
    as_of = str(df["date"].iloc[-1])

    out = []
    for horizon, r in result.items():
        ind = r["indicators"]
        # v6 §3: latest volume vs its own 20-day average — already computed by _volume_block, just
        # persisted here so the monitor can evaluate a 'volume_anomaly' rule off a cached number.
        volume_ratio = (ind.get("volume") or {}).get("ratio_to_avg")
        out.append({
            "instrument_id": instrument_id,
            "symbol": symbol,
            "as_of_date": as_of,
            "horizon": horizon,
            "direction": r["direction"],
            "confidence_band": r["band"],
            "rank_score": r["rank_score"],          # internal only — for ordering
            "price": ind.get("price"),
            "change_pct": r["change_pct"],
            "rsi_14": ind.get("rsi_14"),
            "ma_50": ind.get("ma_50"),
            "ma_200": ind.get("ma_200"),
            "above_ma_50": ind.get("above_ma_50"),
            "above_ma_200": ind.get("above_ma_200"),
            "macd_state": ind.get("macd_state"),
            "ret_20d": _pct(r["ret_20d"]),
            "ret_60d": _pct(r["ret_60d"]),
            "volume_ratio": volume_ratio,
            "sector": sector,
            "model_version": model["version"],
        })
    return out


def main() -> int:
    """Scan the universe and upsert into market_scan. Returns rows written."""
    seed = _load_seed()
    universe = dict.fromkeys([*seed.keys(), *_cached_symbols()])  # dedupe, preserve order
    print(f"Scanning {len(universe)} symbols ({len(seed)} seed ∪ cached)...")

    market_feats = infer._market_feats()
    model = infer._load_model()

    rows, ok, skipped = [], 0, 0
    for i, symbol in enumerate(universe, 1):
        try:
            # instruments.sector is the broader, index-aligned tag (backfill_sectors); the CSV seed
            # is the fallback for a symbol that somehow isn't tagged yet.
            sector = infer._symbol_sector(symbol) or seed.get(symbol)
            r = _rows_for_symbol(symbol, sector, market_feats, model)
        except Exception as e:                      # per-symbol resilient — never abort the run
            print(f"  ! {symbol}: {e}")
            r = []
        if r:
            rows.extend(r)
            ok += 1
        else:
            skipped += 1
        if i % 25 == 0:
            print(f"  {i}/{len(universe)} (ok={ok}, skipped={skipped})")

    sb = get_supabase()
    _upsert_rows(sb, rows)

    print(f"Market scan done: {ok} symbols scanned, {skipped} skipped, {len(rows)} rows written.")
    return len(rows)


# Columns a database that predates a migration might not have yet. If the upsert is rejected, we
# retry once WITHOUT them (same posture as db.client.log_interaction) so a scan still lands on an
# un-migrated DB — the volume_anomaly rule is simply dark until the migration is applied.
_OPTIONAL_SCAN_COLUMNS = ("volume_ratio",)


def _upsert_rows(sb, rows: list[dict]) -> None:
    for j in range(0, len(rows), UPSERT_CHUNK):
        chunk = rows[j:j + UPSERT_CHUNK]
        try:
            sb.table("market_scan").upsert(
                chunk, on_conflict="instrument_id,horizon,as_of_date").execute()
        except Exception as e:
            stripped = [{k: v for k, v in r.items() if k not in _OPTIONAL_SCAN_COLUMNS}
                        for r in chunk]
            print(f"  ! market_scan upsert retried without {list(_OPTIONAL_SCAN_COLUMNS)} ({e})")
            sb.table("market_scan").upsert(
                stripped, on_conflict="instrument_id,horizon,as_of_date").execute()


if __name__ == "__main__":
    main()
