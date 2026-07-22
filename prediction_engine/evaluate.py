"""Loop 2 — is the prediction actually correct? (outcome backfill + accuracy/calibration)

get_prediction logs every call to the `predictions` table but leaves `actual_outcome` NULL.
Once a prediction's horizon elapses, `backfill_outcomes()` fills what really happened by
reading the cached `price_history`; `accuracy_report()` then measures real directional
accuracy AND live calibration per horizon + model version.

This is the honest check on the "calibrated bands" promise and what tells you WHEN to retrain
(retraining stays a human decision — run `python -m prediction_engine.train --rebuild`).
No API cost; DB-only. Run daily (backfill, via run_daily) + monthly (full report).
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict

from db.client import get_supabase, select_all

# Horizon length in TRADING days — mirrors prediction_engine.train.HORIZONS (kept local so
# this batch job doesn't import the heavy training stack).
HORIZON_DAYS = {"5d": 5, "6m": 126}


def _closes_by_instrument(instrument_ids: set[int]) -> dict[int, list[tuple[dt.date, float]]]:
    """Load each instrument's (date, close) series ascending, once."""
    sb = get_supabase()
    out: dict[int, list[tuple[dt.date, float]]] = {}
    for iid in instrument_ids:
        rows = select_all(sb.table("price_history").select("date,close")
                          .eq("instrument_id", iid).order("date"))
        out[iid] = [(dt.date.fromisoformat(r["date"]), float(r["close"]))
                    for r in rows if r["close"] is not None]
    return out


def backfill_outcomes() -> int:
    """Fill actual_outcome for every matured prediction. Returns rows updated.

    For a row (as_of_date D, horizon h): find D's session in price_history, look h trading
    days ahead; if that session exists, actual_outcome = 'up' if close[D+h] > close[D] else
    'down' (same rule as the training label). Not-yet-elapsed rows are left untouched.
    """
    sb = get_supabase()
    # select_all: a bare read caps at 1000, so only the first 1000 matured predictions would
    # ever resolve — the rest would sit unbackfilled forever, silently starving the Loop-2 report.
    pending = select_all(sb.table("predictions")
                         .select("id,instrument_id,as_of_date,horizon,predicted_direction")
                         .is_("actual_outcome", "null"))
    if not pending:
        return 0

    series = _closes_by_instrument({p["instrument_id"] for p in pending})
    updated = 0
    for p in pending:
        try:
            h = HORIZON_DAYS.get(p["horizon"])
            s = series.get(p["instrument_id"])
            if not h or not s:
                continue
            as_of = dt.date.fromisoformat(p["as_of_date"])
            # Index of the as_of session (last session on or before as_of).
            idx = next((i for i in range(len(s) - 1, -1, -1) if s[i][0] <= as_of), None)
            if idx is None or idx + h >= len(s):
                continue  # not enough future sessions yet → not matured
            outcome = "up" if s[idx + h][1] > s[idx][1] else "down"
            sb.table("predictions").update(
                {"actual_outcome": outcome}).eq("id", p["id"]).execute()
            updated += 1
        except Exception:
            continue  # one bad row must never halt the unattended batch
    return updated


def _calibration_buckets(rs: list[dict], indent: str = "    ") -> None:
    """Print 'predicted band -> actual up-rate' buckets for a group of resolved predictions."""
    buckets: dict[str, list[int]] = {"<40%": [], "40-60%": [], "60-80%": [], ">=80%": []}
    for r in rs:
        p = r["calibrated_probability"]
        if p is None:
            continue
        key = ("<40%" if p < 0.40 else "40-60%" if p < 0.60
               else "60-80%" if p < 0.80 else ">=80%")
        buckets[key].append(1 if r["actual_outcome"] == "up" else 0)
    print(f"{indent}calibration (predicted band -> actual up-rate):")
    for key, vals in buckets.items():
        if vals:
            print(f"{indent}  {key:<7} n={len(vals):<4} actual up {sum(vals)/len(vals)*100:.0f}%")


def _sector_by_instrument() -> dict[int, str]:
    """instrument_id -> sector, for the per-sector calibration breakdown (master-plan-v3 Step 4)."""
    try:
        rows = (get_supabase().table("instruments")
                .select("id,sector").not_.is_("sector", "null").execute().data or [])
        return {r["id"]: r["sector"] for r in rows if r.get("sector")}
    except Exception:
        return {}


def sector_report(min_n: int = 20) -> dict:
    """Calibration segmented PER SECTOR (master-plan-v3 Step 4).

    A model can be well calibrated for IT while being off for Realty — volatility and drivers
    differ. Sectors with fewer than `min_n` resolved predictions are listed but not scored: with a
    handful of rows an accuracy number is noise, not evidence.
    """
    sb = get_supabase()
    rows = select_all(sb.table("predictions")
                      .select("instrument_id,horizon,predicted_direction,actual_outcome,"
                              "calibrated_probability")
                      .not_.is_("actual_outcome", "null"))

    print("=" * 64)
    print("LOOP 2 — CALIBRATION BY SECTOR")
    print("=" * 64)
    if not rows:
        print("No resolved predictions yet — nothing to segment.")
        return {}

    sectors = _sector_by_instrument()
    groups: dict[tuple, list[dict]] = defaultdict(list)
    untagged = 0
    for r in rows:
        sec = sectors.get(r["instrument_id"])
        if not sec:
            untagged += 1
            continue
        groups[(r["horizon"], sec)].append(r)

    result: dict[str, dict] = {}
    for (horizon, sector), rs in sorted(groups.items()):
        n = len(rs)
        acc = sum(1 for r in rs if r["predicted_direction"] == r["actual_outcome"]) / n
        up_rate = sum(1 for r in rs if r["actual_outcome"] == "up") / n
        if n < min_n:
            print(f"\n[{horizon} · {sector}]  n={n}  — too few to score (need >={min_n})")
            continue
        print(f"\n[{horizon} · {sector}]  n={n}  directional accuracy={acc*100:.1f}%  "
              f"(actual up-rate {up_rate*100:.1f}%)")
        _calibration_buckets(rs)
        result[f"{horizon}:{sector}"] = {"n": n, "accuracy": acc, "up_rate": up_rate}

    if untagged:
        print(f"\n{untagged} resolved prediction(s) on untagged instruments — excluded. "
              f"Run `python -m data_pipeline.backfill_sectors` to tag them.")
    if not result:
        print("\nNo sector has enough resolved predictions yet. This fills in as horizons elapse "
              "(5d in days, 6m in months) — it does NOT mean the model is validated per sector.")
    print()
    return result


def _regime_by_date() -> dict:
    """{date: 'bull'|'bear'|'sideways'} from the cached Nifty 50 (v4 "Accuracy 4").

    Reads the market_index instrument the daily cron maintains — so this needs no network and no
    training stack. {} when the Nifty isn't cached yet (run data_pipeline.run_daily once).
    """
    try:
        import pandas as pd

        from data_pipeline.market_indices import NIFTY50
        from db.client import get_instrument_id
        from prediction_engine.regime import regime_by_date

        instrument_id = get_instrument_id(NIFTY50)
        if instrument_id is None:
            return {}
        rows = select_all(get_supabase().table("price_history").select("date,close")
                          .eq("instrument_id", instrument_id).order("date"))
        rows = [r for r in rows if r["close"] is not None]
        if not rows:
            return {}
        market = pd.DataFrame(rows)
        market["close"] = market["close"].astype(float)
        return regime_by_date(market)          # keys are ISO date strings, as stored
    except Exception:
        return {}


def regime_report(min_n: int = 20) -> dict:
    """Calibration segmented by MARKET REGIME (master-plan-v4 "Accuracy 4").

    The question no pooled number can answer: does the model stay calibrated in a FALLING market,
    or only in the mostly-rising tape it was built in? Regimes with fewer than `min_n` resolved
    predictions are listed but not scored — with a handful of rows an accuracy figure is noise.

    Expect this to be unflattering, and expect it to be EMPTY for a while: 6m predictions take six
    months to resolve, and a bear stretch has to actually happen before it can be measured.
    """
    rows = select_all(get_supabase().table("predictions")
                      .select("as_of_date,horizon,predicted_direction,actual_outcome,"
                              "calibrated_probability")
                      .not_.is_("actual_outcome", "null"))

    print("=" * 64)
    print("LOOP 2 — CALIBRATION BY MARKET REGIME")
    print("=" * 64)
    if not rows:
        print("No resolved predictions yet — nothing to segment.")
        return {}

    regimes = _regime_by_date()
    if not regimes:
        print("Nifty 50 isn't cached yet — run `python -m data_pipeline.run_daily` first.")
        return {}

    groups: dict[tuple, list[dict]] = defaultdict(list)
    unlabelled = 0
    for r in rows:
        # The regime AS OF the day the prediction was made — that's the tape it was made in.
        regime = regimes.get(r["as_of_date"])
        if not regime or regime == "unknown":
            unlabelled += 1
            continue
        groups[(r["horizon"], regime)].append(r)

    result: dict[str, dict] = {}
    for (horizon, regime), rs in sorted(groups.items()):
        n = len(rs)
        acc = sum(1 for r in rs if r["predicted_direction"] == r["actual_outcome"]) / n
        up_rate = sum(1 for r in rs if r["actual_outcome"] == "up") / n
        if n < min_n:
            print(f"\n[{horizon} · {regime}]  n={n}  — too few to score (need >={min_n})")
            continue
        print(f"\n[{horizon} · {regime}]  n={n}  directional accuracy={acc*100:.1f}%  "
              f"(actual up-rate {up_rate*100:.1f}%)")
        _calibration_buckets(rs)
        result[f"{horizon}:{regime}"] = {"n": n, "accuracy": acc, "up_rate": up_rate}

    if unlabelled:
        print(f"\n{unlabelled} resolved prediction(s) predate the Nifty cache or fall before its "
              f"200-DMA exists — excluded rather than guessed at.")
    if not result:
        print("\nNo regime has enough resolved predictions yet. This does NOT mean calibration "
              "holds across regimes — it means we cannot say yet.")
    print()
    return result


def accuracy_report() -> dict:
    """Directional accuracy + live calibration per (horizon, model_version). Prints + returns."""
    sb = get_supabase()
    rows = select_all(sb.table("predictions")
                      .select("horizon,model_version,predicted_direction,actual_outcome,"
                              "calibrated_probability")
                      .not_.is_("actual_outcome", "null"))

    print("=" * 64)
    print("LOOP 2 — PREDICTION ACCURACY & CALIBRATION")
    print("=" * 64)
    if not rows:
        print("No resolved predictions yet — outcomes fill in as horizons elapse "
              "(5d in days, 6m in months).")
        return {}

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["horizon"], r["model_version"])].append(r)

    result: dict[str, dict] = {}
    for (horizon, version), rs in sorted(groups.items()):
        n = len(rs)
        hits = sum(1 for r in rs if r["predicted_direction"] == r["actual_outcome"])
        up_rate = sum(1 for r in rs if r["actual_outcome"] == "up") / n
        acc = hits / n
        print(f"\n[{horizon} · {version}]  n={n}  directional accuracy={acc*100:.1f}%  "
              f"(actual up-rate {up_rate*100:.1f}%)")
        _calibration_buckets(rs)     # live calibration: does the stated probability match reality?
        result[f"{horizon}:{version}"] = {"n": n, "accuracy": acc, "up_rate": up_rate}
    print()
    return result


def main() -> None:
    filled = backfill_outcomes()
    print(f"backfilled {filled} matured prediction outcome(s).\n")
    accuracy_report()
    sector_report()
    regime_report()


if __name__ == "__main__":
    main()
