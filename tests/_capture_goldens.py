"""One-off: snapshot the CURRENT model output before the C3 feature-path fix touches it.

Run BEFORE changing prediction_engine/{features,infer}.py:

    PYTHONPATH=. .venv/bin/python tests/_capture_goldens.py

It freezes the model's INPUTS (each symbol's OHLCV, the Nifty frame, the sector frames) into
parquet, alongside the exact 28 feature values and the band/direction they produce.
tests/test_golden_predictions.py re-derives them from those frozen inputs and asserts nothing
moved.

Pinning the inputs is the whole point. If the test re-read the live cache it would break the
moment M3's fix makes the cache refresh -- for an entirely legitimate reason -- and it would tell
us nothing about whether the FEATURE MATH changed, which is the only thing C3 puts at risk. Frozen
inputs also make the test offline and deterministic: no DB, no network, runs on every `pytest`.

Deliberately bypasses infer.predict() so the capture writes nothing to the `predictions` table.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

from db.client import get_supabase, is_stock            # noqa: E402
from prediction_engine import infer                     # noqa: E402
from prediction_engine.features import compute_features  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
N_SYMBOLS = 8


def cached_stock_symbols() -> list[str]:
    rows = (get_supabase().table("instruments").select("symbol,instrument_type")
            .execute().data or [])
    return sorted(r["symbol"] for r in rows if is_stock(r))   # never an index — see db.client


def main() -> None:
    FIXTURES.mkdir(exist_ok=True)
    model = infer._load_model()
    market = infer._market_feats()
    cols = model["features"]

    expected: dict[str, dict] = {}
    ohlcv_frames, sector_frames = [], {}

    for symbol in cached_stock_symbols():
        if len(expected) >= N_SYMBOLS:
            break
        df = infer._load_ohlcv(symbol)
        if df is None or len(df) < infer.MIN_SESSIONS:
            continue
        sector = infer._symbol_sector(symbol)
        sfeat = infer._sector_feats(sector) if sector else None
        feats = compute_features(df, market, sector_feats=sfeat,
                                 has_sector_index=sfeat is not None)
        row = feats[cols].iloc[-1]
        if row.isna().any():
            continue

        entry = {"as_of": str(df["date"].iloc[-1]), "sector": sector,
                 "has_sector_index": sfeat is not None,
                 "features": {c: float(row[c]) for c in cols}}
        for horizon in model["horizons"]:
            prob = float(model["horizons"][horizon]
                         .predict_proba(feats[cols].iloc[[-1]])[:, 1][0])
            entry[horizon] = {"band": infer.probability_to_band(prob),
                              "direction": "up" if prob >= 0.5 else "down",
                              "prob": prob}
        expected[symbol] = entry

        frame = df.copy()
        frame.insert(0, "symbol", symbol)
        ohlcv_frames.append(frame)
        if sfeat is not None and sector not in sector_frames:
            sector_frames[sector] = sfeat
        print(f"  {symbol:12} {entry['as_of']}  sector={sector or '-':12} "
              f"6m={entry['6m']['band']}")

    pd.concat(ohlcv_frames, ignore_index=True).to_parquet(FIXTURES / "ohlcv.parquet")
    market.to_parquet(FIXTURES / "market.parquet")
    if sector_frames:
        pd.concat([f.assign(sector=s) for s, f in sector_frames.items()],
                  ignore_index=True).to_parquet(FIXTURES / "sectors.parquet")
    (FIXTURES / "expected.json").write_text(json.dumps(
        {"model_version": model["version"], "features": cols, "symbols": expected}, indent=2))

    print(f"\nFroze {len(expected)} symbols + inputs -> {FIXTURES}")


if __name__ == "__main__":
    main()
