"""Graham's defensive value screen — backs get_value_score (value-investing.md, Tier 1).

Pure arithmetic over figures `ingest_fundamentals` already caches. No network, no DB, no LLM — the
same category as an RSI: every number here is independently checkable on Screener's own page. It is
a FACT tool, never a model input (see value-investing-notes.md → "Why none of this is a feature").

The formulas are the easy half. **The guards are the feature**, because every one of them is a way
this returns a confident, checkable-looking, wrong answer:

  * √(negative) has no answer.        A loss-maker has no Graham Number — we return null, not a
                                      number, because a fabricated one looks exactly as authoritative
                                      as a real one.
  * A NEGATIVE ratio passes a "≤" bar. price ÷ (negative average EPS) is negative, and negative is
                                      ≤ 15, so three years of losses would score as *cheap*. Same
                                      trap in the debt test: Vodafone Idea's equity is ₹-35,758 cr
                                      (accumulated losses exceed capital), and debt ÷ negative equity
                                      is negative, which would sail past "≤ 0.5".
  * A missing input is not a pass.     Anything we cannot evaluate goes to `not_evaluated` with its
                                      reason and is excluded from the denominator — "4 of 5
                                      evaluated", never a score that quietly absorbs the unknowns.
  * A record cannot exceed its data.   Screener gives ~12 years, so we can say "profitable in each of
                                      the last 12 years"; we can never claim Graham's 20-year dividend
                                      bar, and `years_available` ships with the claim.
"""

from __future__ import annotations

import math
from typing import Any

# Graham's defensive thresholds.
MAX_PE_ON_3YR_AVG = 15.0      # price <= 15x the average of the last 3 years' earnings
MAX_PE_X_PB = 22.5            # and P/E x P/B <= 22.5  (15 x 1.5 — the two halves trade off)
MAX_DEBT_TO_EQUITY = 0.5      # our SUBSTITUTE for "current ratio >= 2" (see below)
EPS_AVG_YEARS = 3
# Below this, a multi-year record is too short to judge. Three profitable years is not evidence of
# "earnings stability", and scoring it as a PASS on a test whose whole subject is the long record
# would flatter a recent listing exactly the way the prediction engine's data-sufficiency gate
# refuses to (a band on thin data looks as confident as one on ten years of it).
MIN_RECORD_YEARS = 5

# Graham's criterion 3 is a current ratio >= 2. Screener's free balance sheet has no current/
# non-current split (measured — see value-investing-notes.md → Tier 2), so it CANNOT be evaluated and
# is reported as un-evaluated: not a pass, not a fail, unknown. Debt-to-equity stands in its place as
# a real, checkable financial-strength test off the same page, and says so in its own payload.
CURRENT_RATIO_UNAVAILABLE = (
    "Graham's current-ratio test (current assets / current liabilities >= 2) could NOT be evaluated: "
    "the free data source publishes only balance-sheet aggregates, with no current/non-current split. "
    "Not a pass and not a fail — unknown. `financial_strength` (debt/equity) stands in for it.")

# A bank or NBFC funds itself with deposits and borrowings — leverage is the business model, not a
# warning sign. Graham applied these tests to industrials and treated financials separately, so we
# mark the debt test INAPPLICABLE rather than failing every bank on a ratio that doesn't apply to it.
# Labels are the canonical ones from data_pipeline/sectors.py.
_FINANCIAL_SECTORS = frozenset({"Bank", "PSU Bank", "Private Bank", "Financials"})


def period_sort_key(period: str | None) -> tuple[int, int]:
    """'Mar 2026' -> (2026, 3), so a cached annual series can be ordered oldest -> latest.

    The series MUST reach `compute()` in chronological order — the criteria read the last 3 entries
    as the most recent years and walk backwards for the streaks, so a scrambled series would score
    the wrong years. Sorting on the raw label happens to work while a company's fiscal month never
    changes; parsing it means we don't depend on that.
    """
    if not period:
        return (0, 0)
    parts = period.strip().split()
    month = _MONTH_INDEX.get(parts[0][:3].lower(), 0) if parts else 0
    year = next((int(p) for p in parts if p.isdigit() and len(p) == 4), 0)
    return (year, month)


_MONTH_INDEX = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def _trailing_streak(values: list[float | None], positive_of) -> int:
    """How many consecutive years, counting back from the LATEST, satisfy `positive_of`.

    A None year breaks the streak rather than being skipped: we don't know what happened that year,
    and an unknown year cannot extend a claim of an unbroken record.
    """
    streak = 0
    for v in reversed(values):
        if v is None or not positive_of(v):
            break
        streak += 1
    return streak


def compute(
    *,
    price: float | None,
    price_as_of: str | None = None,
    pe: float | None,
    book_value: float | None,          # ₹ per share
    eps_latest: float | None,          # ₹ per share, latest fiscal year
    eps_series: list[float | None] | None = None,        # oldest -> latest
    payout_series: list[float | None] | None = None,     # oldest -> latest, dividend payout %
    net_profit_series: list[float | None] | None = None,  # oldest -> latest, ₹ crore
    borrowings: float | None = None,   # ₹ crore
    equity: float | None = None,       # ₹ crore
    sector: str | None = None,
) -> dict[str, Any]:
    """Graham Number + the defensive criteria. Never raises; never invents a number."""
    eps_series = [e for e in (eps_series or [])]
    payout_series = [p for p in (payout_series or [])]
    net_profit_series = [n for n in (net_profit_series or [])]
    years_available = max(len(eps_series), len(net_profit_series))

    criteria: dict[str, dict[str, Any]] = {}
    not_evaluated: list[dict[str, str]] = []

    def skip(name: str, reason: str) -> None:
        not_evaluated.append({"criterion": name, "reason": reason})

    # --- The Graham Number ---------------------------------------------------------------
    # sqrt(22.5 x EPS x book value per share): the price at which P/E x P/B lands exactly on 22.5.
    # An implied CEILING for a defensive buyer — not a fair value, not a target, not a forecast.
    graham_number = None
    graham_note = None
    if eps_latest is None or book_value is None:
        graham_note = "not computable — EPS or book value per share is unavailable"
    elif eps_latest <= 0 or book_value <= 0:
        graham_note = (
            f"undefined for this company: the formula needs positive earnings and book value, and "
            f"EPS is ₹{eps_latest} with book value ₹{book_value} per share. There is no adjusted "
            f"number to quote here — a company that has not earned anything has no Graham Number.")
    else:
        graham_number = round(math.sqrt(22.5 * eps_latest * book_value), 2)

    vs_graham = None
    if graham_number and price:
        gap = (price / graham_number - 1) * 100
        vs_graham = {
            "price": round(price, 2),
            "price_as_of": price_as_of,
            "graham_number": graham_number,
            "gap_pct": round(gap, 1),
            "reading": (f"{abs(round(gap, 1))}% "
                        f"{'ABOVE' if gap > 0 else 'BELOW'} its Graham Number"),
        }

    # --- 1. Price against the AVERAGE of the last 3 years' earnings -----------------------
    recent_eps = [e for e in eps_series[-EPS_AVG_YEARS:] if e is not None]
    if price is None:
        skip("pe_vs_3yr_avg_eps", "no cached price for this symbol")
    elif len(recent_eps) < EPS_AVG_YEARS:
        skip("pe_vs_3yr_avg_eps",
             f"only {len(recent_eps)} of the last {EPS_AVG_YEARS} years' EPS are available")
    else:
        avg_eps = sum(recent_eps) / len(recent_eps)
        if avg_eps <= 0:
            # THE TRAP. price / negative is negative, and negative <= 15 — so a company that lost
            # money for three straight years would score as CHEAP. Refuse to evaluate it.
            skip("pe_vs_3yr_avg_eps",
                 f"average EPS over the last {EPS_AVG_YEARS} years is ₹{round(avg_eps, 2)} — the "
                 f"company has not been profitable on average, so a P/E against it is meaningless "
                 f"(a negative ratio would score as 'cheap'). Not a pass and not a fail.")
        else:
            ratio = price / avg_eps
            criteria["pe_vs_3yr_avg_eps"] = {
                "pass": ratio <= MAX_PE_ON_3YR_AVG,
                "value": round(ratio, 2),
                "threshold": f"<= {MAX_PE_ON_3YR_AVG:g}",
                "note": (f"price ₹{round(price, 2)} against average EPS of ₹{round(avg_eps, 2)} "
                         f"over the last {len(recent_eps)} years"),
            }

    # --- 2. P/E x P/B ---------------------------------------------------------------------
    pb = (price / book_value) if price and book_value and book_value > 0 else None
    if pe is None or pe <= 0 or pb is None:
        skip("pe_x_pb",
             "needs a positive P/E and a positive book value per share; "
             f"P/E is {pe} and book value is {book_value}")
    else:
        product = pe * pb
        criteria["pe_x_pb"] = {
            "pass": product <= MAX_PE_X_PB,
            "value": round(product, 1),
            "threshold": f"<= {MAX_PE_X_PB:g}",
            "note": f"P/E {round(pe, 1)} x P/B {round(pb, 2)}",
        }

    # --- 3. Earnings stability ------------------------------------------------------------
    earnings = eps_series or net_profit_series
    if len(earnings) < MIN_RECORD_YEARS:
        skip("earnings_stability",
             f"only {len(earnings)} year(s) of earnings history — too short to judge stability "
             f"(needs at least {MIN_RECORD_YEARS})")
    else:
        streak = _trailing_streak(earnings, lambda v: v > 0)
        # Graham wanted 10 straight profitable years. We score against what we can SEE — the bar is
        # 10 years, or the whole record when the source gives us fewer.
        bar = min(10, len(earnings))
        criteria["earnings_stability"] = {
            "pass": streak >= bar,
            "value": streak,
            "threshold": f"positive earnings in each of the last {bar} years",
            "note": (f"profitable in each of the last {streak} year(s); "
                     f"{len(earnings)} years of data available"),
        }

    # --- 4. Dividend record ---------------------------------------------------------------
    if len(payout_series) < MIN_RECORD_YEARS:
        skip("dividend_record",
             f"only {len(payout_series)} year(s) of dividend history — too short to judge a record "
             f"(needs at least {MIN_RECORD_YEARS})")
    else:
        streak = _trailing_streak(payout_series, lambda v: v > 0)
        bar = min(10, len(payout_series))
        criteria["dividend_record"] = {
            "pass": streak >= bar,
            "value": streak,
            "threshold": f"a payout in each of the last {bar} years",
            # Graham's actual bar is a TWENTY-year uninterrupted record. The free source reaches back
            # ~12 years, so that claim is not ours to make and the note says exactly what we can see.
            "note": (f"paid in each of the last {streak} year(s); {len(payout_series)} years of data "
                     f"available — Graham's own bar was an uninterrupted 20-year record, which this "
                     f"source cannot reach back far enough to confirm"),
        }

    # --- 5. Financial strength (SUBSTITUTE for the current ratio) -------------------------
    # Graham's own criterion 3 is ALWAYS reported as un-evaluated — whether or not the substitute
    # below could be computed. It is the one test we know we cannot run, and saying so every time is
    # the point: silence would let a reader assume it passed.
    skip("current_ratio", CURRENT_RATIO_UNAVAILABLE)
    substitute = "stands in for Graham's current-ratio test, which could not be evaluated (see `not_evaluated`)"

    if sector in _FINANCIAL_SECTORS:
        skip("financial_strength",
             f"inapplicable to a {sector} company — banks and lenders are leveraged by design, so "
             f"a debt/equity bar meant for an industrial says nothing about their soundness")
    elif borrowings is None or equity is None:
        skip("financial_strength", "borrowings or shareholders' equity is unavailable")
    elif equity <= 0:
        # The second sign trap: debt / negative equity is NEGATIVE, and negative <= 0.5 would PASS.
        # Negative equity means accumulated losses have wiped out capital — substantively the worst
        # possible result on this test, so it fails, but with no fabricated ratio attached.
        criteria["financial_strength"] = {
            "pass": False,
            "value": None,
            "threshold": f"debt/equity <= {MAX_DEBT_TO_EQUITY:g}",
            "note": (f"shareholders' equity is NEGATIVE (₹{round(equity, 0):,.0f} crore) — accumulated "
                     f"losses exceed the capital in the business, so the ratio is undefined. That is "
                     f"itself a failure of the financial-strength test, not a missing number."),
            "substitute_for": substitute,
        }
    else:
        de = borrowings / equity
        criteria["financial_strength"] = {
            "pass": de <= MAX_DEBT_TO_EQUITY,
            "value": round(de, 2),
            "threshold": f"debt/equity <= {MAX_DEBT_TO_EQUITY:g}",
            "note": (f"borrowings ₹{round(borrowings, 0):,.0f} crore against equity "
                     f"₹{round(equity, 0):,.0f} crore"),
            "substitute_for": substitute,
        }

    passed = sum(1 for c in criteria.values() if c["pass"])
    return {
        "graham_number": graham_number,
        "graham_note": graham_note,
        "vs_graham": vs_graham,
        "criteria": criteria,
        "passed": passed,
        "evaluated": len(criteria),
        "score": f"passes {passed} of {len(criteria)} evaluated criteria",
        "not_evaluated": not_evaluated,
        "years_available": years_available,
        "inputs": {
            "price": round(price, 2) if price else None,
            "price_as_of": price_as_of,
            "eps_latest": eps_latest,
            "book_value_per_share": book_value,
            "pe_ratio": pe,
            "borrowings_cr": borrowings,
            "equity_cr": equity,
            "sector": sector,
        },
        "note": (
            "Graham's DEFENSIVE-investor screen. The Graham Number is an implied price CEILING "
            "(where P/E x P/B = 22.5), not a fair value, a target or a forecast. The bar is "
            "deliberately austere and most quality growth companies fail it — usually on P/B "
            "alone — so failing it is information, not a sell signal. Every figure here is "
            "arithmetic on real reported numbers and can be checked."),
    }
