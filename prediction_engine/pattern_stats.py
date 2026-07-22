"""Measure what candlestick patterns are ACTUALLY worth (master-plan-v3 Step 5, honesty pass).

`features.candlestick_patterns()` used to tag each detected pattern with a textbook
`bias: bullish/bearish`. That label is an unearned directional claim: measured against real
outcomes, a "bullish engulfing" precedes a BELOW-average 5-day up-rate. Citing it next to a
"Roughly an even chance" band is exactly the false precision CLAUDE.md forbids.

So instead of a bias word, every cited pattern carries its own measured hit-rate vs the
unconditional baseline. This module computes those numbers from the local raw OHLCV cache
(no network, no Supabase) and prints a ready-to-paste PATTERN_STATS dict.

Regenerate after changing the pattern predicates:
    python -m prediction_engine.pattern_stats
then paste the printed dict into features.PATTERN_STATS.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from prediction_engine.features import _pattern_flags

RAW_PARQUET = Path(__file__).resolve().parent / "data" / "raw_ohlcv.parquet"
HORIZONS = {"5d": 5, "6m": 126}          # trading days — mirrors train.HORIZONS
_INDEX_PREFIXES = ("NIFTY_", "__")       # sector indices + the market frame: not tradable stocks


def _stock_frames(raw: pd.DataFrame):
    """Yield (symbol, ascending OHLCV frame) for real stocks only."""
    for sym, g in raw.groupby("symbol", sort=False):
        if sym.startswith(_INDEX_PREFIXES):
            continue
        yield sym, g.sort_values("date").reset_index(drop=True)


def measure() -> tuple[dict, dict]:
    """Return (per-pattern stats, baseline up-rates) measured across the whole cache.

    master-plan-v5 Step 3: each pattern is ALSO split by whether it formed on above- or
    below-average volume (`_vol_ratio` >= 1 vs < 1, volume against its own trailing-20 mean), so we
    can MEASURE whether "volume-confirmed" is a real edge rather than assert it — the same honesty
    the base up-rates exist for. `up_rate_{h}_hivol` / `_lovol` + their counts carry the split.
    """
    if not RAW_PARQUET.exists():
        raise SystemExit(f"{RAW_PARQUET} missing — run `python -m prediction_engine.train --refetch`")
    raw = pd.read_parquet(RAW_PARQUET)

    frames = []
    for _, df in _stock_frames(raw):
        flags = _pattern_flags(df)
        close = df["close"].astype(float)
        vol = df["volume"].astype(float)
        out = flags.copy()
        # Volume on the SIGNAL candle vs its own 20-day average (NaN during the warmup — those rows
        # are dropped from both buckets rather than miscounted as thin).
        out["_vol_ratio"] = vol / vol.rolling(20).mean()
        for name, h in HORIZONS.items():
            fwd = close.shift(-h)
            out[f"label_{name}"] = (fwd > close).where(fwd.notna())
        frames.append(out)

    all_rows = pd.concat(frames, ignore_index=True)
    patterns = [c for c in all_rows.columns if not c.startswith(("label_", "_"))]

    baseline = {h: float(all_rows[f"label_{h}"].mean()) for h in HORIZONS}
    stats: dict[str, dict] = {}
    for p in patterns:
        hit = all_rows[all_rows[p]]
        known = hit[hit["_vol_ratio"].notna()]
        hi = known[known["_vol_ratio"] >= 1.0]      # formed on above-average volume ("confirmed")
        lo = known[known["_vol_ratio"] < 1.0]       # formed on below-average volume ("weak")
        entry = {"n": int(len(hit)), "n_hivol": int(len(hi)), "n_lovol": int(len(lo))}
        for h in HORIZONS:
            for tag, bucket in (("", hit), ("_hivol", hi), ("_lovol", lo)):
                sub = bucket[f"label_{h}"].dropna()
                entry[f"up_rate_{h}{tag}"] = round(float(sub.mean()) * 100, 2) if len(sub) else None
        stats[p] = entry
    return stats, {h: round(v * 100, 2) for h, v in baseline.items()}


def _fmt(v) -> str:
    return "  n/a" if v is None else f"{v:>5}"


def main() -> None:
    stats, baseline = measure()
    print(f"baseline unconditional up-rate: "
          f"5d {baseline['5d']}%   6m {baseline['6m']}%\n")
    print(f"{'pattern':<20} {'n':>8}  {'5d up%':>7} {'edge':>7}   {'6m up%':>7} {'edge':>7}")
    print("-" * 66)
    for p, s in sorted(stats.items(), key=lambda kv: -kv[1]["n"]):
        e5 = s["up_rate_5d"] - baseline["5d"]
        e6 = s["up_rate_6m"] - baseline["6m"]
        print(f"{p:<20} {s['n']:>8,}  {s['up_rate_5d']:>7} {e5:>+7.2f}   "
              f"{s['up_rate_6m']:>7} {e6:>+7.2f}")

    # master-plan-v5 Step 3: the whole question — is a pattern on HEAVY volume worth more than the
    # same pattern on THIN volume? Printed as hivol vs lovol up-rate + the gap between them.
    print(f"\nVOLUME SPLIT — above-average (hivol) vs below-average (lovol) volume on the signal candle")
    print(f"{'pattern':<18} {'n hi/lo':>13}  {'5d hi':>6} {'5d lo':>6} {'Δ':>6}   "
          f"{'6m hi':>6} {'6m lo':>6} {'Δ':>6}")
    print("-" * 78)
    for p, s in sorted(stats.items(), key=lambda kv: -kv[1]["n"]):
        d5 = (None if s["up_rate_5d_hivol"] is None or s["up_rate_5d_lovol"] is None
              else round(s["up_rate_5d_hivol"] - s["up_rate_5d_lovol"], 2))
        d6 = (None if s["up_rate_6m_hivol"] is None or s["up_rate_6m_lovol"] is None
              else round(s["up_rate_6m_hivol"] - s["up_rate_6m_lovol"], 2))
        print(f"{p:<18} {s['n_hivol']:>6,}/{s['n_lovol']:<6,} "
              f"{_fmt(s['up_rate_5d_hivol'])} {_fmt(s['up_rate_5d_lovol'])} "
              f"{_fmt(d5)}   {_fmt(s['up_rate_6m_hivol'])} {_fmt(s['up_rate_6m_lovol'])} {_fmt(d6)}")

    print("\n# --- paste into features.py ---")
    print(f"PATTERN_BASELINE_UP_RATE = {baseline}")
    print("PATTERN_STATS = {")
    for p, s in stats.items():
        print(f'    "{p}": {{"up_rate_5d": {s["up_rate_5d"]}, "up_rate_6m": {s["up_rate_6m"]}, '
              f'"n": {s["n"]},')
        print(f'                "up_rate_5d_hivol": {s["up_rate_5d_hivol"]}, '
              f'"up_rate_5d_lovol": {s["up_rate_5d_lovol"]},')
        print(f'                "up_rate_6m_hivol": {s["up_rate_6m_hivol"]}, '
              f'"up_rate_6m_lovol": {s["up_rate_6m_lovol"]},')
        print(f'                "n_hivol": {s["n_hivol"]}, "n_lovol": {s["n_lovol"]}}},')
    print("}")


if __name__ == "__main__":
    main()
