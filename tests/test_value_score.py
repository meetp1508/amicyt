"""value-investing.md Tier 1 — Graham's defensive screen (data_pipeline/value_score.py).

The formulas are trivial. What these tests guard is every way the screen could return a confident,
checkable-looking, WRONG answer — which is the only kind of wrong that matters in a payload where
the user is told every figure is verifiable:

  * √(negative) has no answer, so a loss-maker must get `null` + a reason, never a number.
  * A NEGATIVE ratio silently satisfies a "<=" bar. Three years of losses would otherwise score as
    "cheap" (price ÷ negative average EPS ≤ 15), and Vodafone Idea's negative equity would sail past
    "debt/equity ≤ 0.5". Two separate sign traps, one test each.
  * A missing input is not a pass. It goes to `not_evaluated`, and the denominator says so.
  * A claim may not exceed its data — 12 years on the page can never evidence Graham's 20-year
    dividend bar, and 3 years of history cannot evidence "earnings stability" at all.
  * Graham's current-ratio test is ALWAYS un-evaluated (the free source has no current/non-current
    split — see value-investing-notes.md → Tier 2). If that silently became a pass, the screen would
    overstate every company's financial strength.
"""

from __future__ import annotations

import math

import pytest

from data_pipeline import value_score as vs

# A genuinely defensive industrial — it clears all five bars, which takes some doing:
#   P/E on 3-yr avg EPS  1000 / mean(75, 78, 80) = 12.88   <= 15    ✓
#   P/E x P/B            12 x (1000/600) = 20.0            <= 22.5  ✓
#   earnings             12 straight profitable years               ✓
#   dividend             paid in all 12                             ✓
#   debt/equity          1000 / 10000 = 0.10                <= 0.5  ✓
HEALTHY = dict(
    price=1000.0, price_as_of="2026-07-11", pe=12.0, book_value=600.0, eps_latest=80.0,
    eps_series=[50.0, 55.0, 58.0, 60.0, 62.0, 65.0, 68.0, 70.0, 72.0, 75.0, 78.0, 80.0],
    payout_series=[30.0] * 12,
    borrowings=1000.0, equity=10000.0, sector="Metals",
)


def _criterion(out, name):
    return out["criteria"].get(name)


def _skipped(out, name):
    return next((n for n in out["not_evaluated"] if n["criterion"] == name), None)


# --------------------------------------------------------------------------- the formula
def test_graham_number_is_the_actual_formula():
    out = vs.compute(**HEALTHY)
    assert out["graham_number"] == pytest.approx(math.sqrt(22.5 * 80.0 * 600.0), abs=0.01)
    assert out["graham_number"] == pytest.approx(1039.23, abs=0.01)


def test_the_graham_number_is_reported_against_a_DATED_price():
    """A price without its date is a wrong answer even when the number is right (system prompt)."""
    out = vs.compute(**HEALTHY)
    assert out["vs_graham"]["price_as_of"] == "2026-07-11"
    assert out["vs_graham"]["gap_pct"] == pytest.approx(-3.8, abs=0.1)   # ₹1,000 vs ₹1,039.23
    assert "BELOW" in out["vs_graham"]["reading"]


def test_a_healthy_company_passes_everything_it_is_scored_on():
    out = vs.compute(**HEALTHY)
    assert out["passed"] == 5 and out["evaluated"] == 5
    assert all(c["pass"] for c in out["criteria"].values())
    assert _criterion(out, "pe_vs_3yr_avg_eps")["value"] == pytest.approx(12.88, abs=0.01)
    assert _criterion(out, "pe_x_pb")["value"] == pytest.approx(20.0, abs=0.1)


# --------------------------------------------------------------------------- sign trap #1
def test_a_loss_maker_has_NO_graham_number_and_never_a_fabricated_one():
    out = vs.compute(**{**HEALTHY, "eps_latest": -6.2, "book_value": -3.3})
    assert out["graham_number"] is None
    assert "undefined" in out["graham_note"]
    assert out["vs_graham"] is None


def test_a_negative_3yr_average_eps_does_NOT_pass_the_cheapness_test():
    """THE trap: price ÷ negative is negative, and negative <= 15. Three loss years would score CHEAP."""
    losses = {**HEALTHY,
              "eps_series": [50.0, 40.0, 20.0, 5.0, -10.0, -20.0, -30.0, -25.0, -20.0,
                             -6.23, -3.84, -2.0]}
    out = vs.compute(**losses)

    assert _criterion(out, "pe_vs_3yr_avg_eps") is None, "a loss-maker was scored on P/E — the ratio is negative"
    skipped = _skipped(out, "pe_vs_3yr_avg_eps")
    assert skipped and "not been profitable" in skipped["reason"]


# --------------------------------------------------------------------------- sign trap #2
def test_negative_equity_fails_the_debt_test_rather_than_passing_it():
    """Vodafone Idea: equity ₹-35,758 cr. debt ÷ negative equity is negative, and negative <= 0.5."""
    out = vs.compute(**{**HEALTHY, "borrowings": 192528.0, "equity": -35758.0, "sector": "Telecom"})

    strength = _criterion(out, "financial_strength")
    assert strength["pass"] is False
    assert strength["value"] is None, "a negative debt/equity ratio was reported as a real figure"
    assert "NEGATIVE" in strength["note"]


# --------------------------------------------------------------------------- never a silent pass
def test_a_missing_input_is_not_evaluated_and_never_counted_as_passed():
    out = vs.compute(**{**HEALTHY, "pe": None, "borrowings": None, "equity": None})

    assert _criterion(out, "pe_x_pb") is None
    assert _criterion(out, "financial_strength") is None
    assert _skipped(out, "pe_x_pb") and _skipped(out, "financial_strength")
    # The denominator names what was ACTUALLY scored — it never absorbs the unknowns.
    assert out["evaluated"] == 3
    assert out["score"] == "passes 3 of 3 evaluated criteria"


def test_grahams_current_ratio_test_is_ALWAYS_reported_as_un_evaluated():
    """The negative result, locked in: no free source has the current/non-current split."""
    for case in (HEALTHY, {**HEALTHY, "sector": "Bank"}, {**HEALTHY, "equity": None}):
        out = vs.compute(**case)
        skipped = _skipped(out, "current_ratio")
        assert skipped, "current_ratio silently vanished — a reader would assume it passed"
        assert "could NOT be evaluated" in skipped["reason"]
        assert "current_ratio" not in out["criteria"]


def test_the_debt_test_announces_itself_as_a_substitute():
    out = vs.compute(**HEALTHY)
    assert "current-ratio" in _criterion(out, "financial_strength")["substitute_for"]


# --------------------------------------------------------------------------- banks
def test_a_bank_is_not_failed_on_a_ratio_that_does_not_apply_to_banks():
    """Leverage IS the business model of a lender. Failing every bank on debt/equity is noise."""
    out = vs.compute(**{**HEALTHY, "sector": "Bank", "borrowings": 500000.0, "equity": 100000.0})

    assert _criterion(out, "financial_strength") is None
    assert "inapplicable" in _skipped(out, "financial_strength")["reason"]
    assert out["evaluated"] == 4, "the bank was scored out of 5 on a test it was never given"


# --------------------------------------------------------------------------- a claim vs its data
def test_a_thin_record_cannot_evidence_earnings_stability():
    """Three profitable years is not a decade of stability — and must not PASS a test about one."""
    out = vs.compute(**{**HEALTHY, "eps_series": [60.0, 70.0, 80.0],
                        "payout_series": [30.0, 30.0, 30.0]})

    assert _criterion(out, "earnings_stability") is None
    assert _criterion(out, "dividend_record") is None
    assert "too short" in _skipped(out, "earnings_stability")["reason"]
    assert "too short" in _skipped(out, "dividend_record")["reason"]


def test_the_dividend_claim_never_outruns_the_years_on_the_page():
    """Graham's bar is a 20-year record. The source reaches ~12 years, so we may not claim it."""
    out = vs.compute(**HEALTHY)
    div = _criterion(out, "dividend_record")

    assert div["value"] == 12
    assert "12 years of data available" in div["note"]
    assert "cannot reach back far enough" in div["note"]
    assert "20" not in div["threshold"], "claimed a 20-year record from 12 years of data"


def test_a_broken_streak_stops_at_the_break_not_at_the_best_run():
    """A profit last year after a decade of losses is a 1-year streak, not a 12-year record."""
    out = vs.compute(**{**HEALTHY,
                        "eps_series": [5.0, 4.0, -3.0, -9.0, -14.0, -20.0, -11.0, -9.0, -8.0,
                                       -6.23, -3.84, 3.19]})
    assert _criterion(out, "earnings_stability")["value"] == 1


def test_an_unknown_year_breaks_a_streak_rather_than_being_skipped_over():
    """A None year is not evidence of a profit — an unbroken record cannot span a year we can't see."""
    out = vs.compute(**{**HEALTHY,
                        "eps_series": [50.0, 55.0, 58.0, 60.0, 62.0, 65.0, 68.0, 70.0, 72.0,
                                       None, 78.0, 80.0]})
    assert _criterion(out, "earnings_stability")["value"] == 2


# --------------------------------------------------------------------------- ordering
def test_the_annual_series_is_ordered_oldest_to_latest_by_a_parsed_period():
    """compute() reads the LAST 3 entries as the recent years — a scrambled series scores the wrong ones."""
    rows = ["Mar 2019", "Mar 2026", "Mar 2015", "Mar 2021"]
    assert sorted(rows, key=vs.period_sort_key) == ["Mar 2015", "Mar 2019", "Mar 2021", "Mar 2026"]
    # A company with a non-March fiscal year end sorts correctly too.
    assert vs.period_sort_key("Dec 2025") < vs.period_sort_key("Mar 2026")
    assert vs.period_sort_key("unknown") == (0, 0)


# --------------------------------------------------------------------------- the payload's honesty
def test_the_payload_says_the_bar_is_austere_so_a_failure_is_not_read_as_a_verdict():
    """A quality compounder failing on P/B is information, not a sell signal — the note must say so."""
    out = vs.compute(**HEALTHY)
    assert "not a fair value" in out["note"] or "not a fair value, a target" in out["note"]
    assert "failing it is information, not a sell signal" in out["note"]


# --------------------------------------------------------------------------- the TOOL wrapper
# compute() is exhaustively tested above; these guard the DB read/assembly in get_value_score —
# that it pulls the right rows, orders the annual series, dates the price, and (critically) DEGRADES
# honestly on a database that hasn't had the new columns/table applied yet, rather than crashing.
from orchestrator import tools   # noqa: E402


def _wire(monkeypatch, store):
    """Point get_value_score at an in-memory Supabase and stub the network out."""
    from tests.conftest import FakeSupabase

    fake = FakeSupabase(store)
    monkeypatch.setattr(tools, "resolve_symbol", lambda s: s.upper())
    monkeypatch.setattr(tools, "ambiguous_matches", lambda q: [])
    monkeypatch.setattr(tools, "retired_ticker", lambda s: None)
    monkeypatch.setattr(tools, "get_instrument_id", lambda s: 1)
    monkeypatch.setattr(tools, "get_supabase", lambda: fake)
    # get_value_score imports this inside the function — patch it where it lives.
    import data_pipeline.ingest_fundamentals as ing
    monkeypatch.setattr(ing, "ingest_symbol", lambda s: 0)   # cache is "fresh": no scrape
    return fake


def _infy_store():
    annual = [{"instrument_id": 1, "period": p, "eps": e, "net_profit": n,
               "dividend_payout_pct": d}
              for p, e, n, d in [
                  ("Mar 2015", 30.0, 12000, 40), ("Mar 2016", 35.0, 14000, 42),
                  ("Mar 2017", 40.0, 15000, 43), ("Mar 2018", 44.0, 16000, 45),
                  ("Mar 2019", 48.0, 17000, 45), ("Mar 2020", 52.0, 18000, 50),
                  ("Mar 2021", 55.0, 19000, 52), ("Mar 2022", 60.0, 22000, 55),
                  ("Mar 2023", 64.0, 24000, 58), ("Mar 2024", 68.0, 26000, 73),
                  ("Mar 2025", 70.0, 27000, 67), ("Mar 2026", 72.59, 29474, 66)]]
    return {
        "instruments": [{"id": 1, "symbol": "INFY", "sector": "IT"}],
        "fundamentals": [{"id": 1, "instrument_id": 1, "period": "Mar 2026", "pe_ratio": 14.5,
                          "book_value": 229.0, "eps": 72.59, "borrowings": 9176.0,
                          "equity": 92852.0, "basis": "consolidated",
                          "fetched_at": "2026-07-15T00:00:00+00:00"}],
        "fundamentals_annual": annual,
        "price_history": [{"instrument_id": 1, "date": "2026-07-15", "close": 1076.0}],
    }


def test_the_tool_assembles_a_dated_scored_payload_from_the_cache(monkeypatch):
    _wire(monkeypatch, _infy_store())
    out = tools.get_value_score("infy")   # lower-case → resolve → INFY

    assert out["symbol"] == "INFY"
    assert out["basis"] == "consolidated"
    assert out["latest_period"] == "Mar 2026"
    assert out["graham_number"] == pytest.approx(611.57, abs=0.5)
    # The price came from the latest cached close, and it carries that date (system-prompt rule).
    assert out["vs_graham"]["price"] == 1076.0
    assert out["vs_graham"]["price_as_of"] == "2026-07-15"
    assert out["score"] == "passes 3 of 5 evaluated criteria"
    assert _criterion(out, "financial_strength")["pass"] is True    # debt/equity 0.10


def test_the_annual_series_is_scored_in_period_order_even_if_the_DB_returns_it_shuffled(monkeypatch):
    """PostgREST gives no ordering guarantee; the tool must sort before scoring the recent years."""
    store = _infy_store()
    store["fundamentals_annual"].reverse()          # latest-first, the wrong way round
    import random
    random.shuffle(store["fundamentals_annual"])
    _wire(monkeypatch, store)

    out = tools.get_value_score("INFY")
    # 12 unbroken profitable years — only correct if the series was ordered before the streak walk.
    assert _criterion(out, "earnings_stability")["value"] == 12
    assert out["graham_number"] == pytest.approx(611.57, abs=0.5)


def test_the_tool_degrades_honestly_on_an_un_migrated_database(monkeypatch):
    """No new columns, no annual table — the screen scores what it can, never inventing the rest."""
    store = {
        "instruments": [{"id": 1, "symbol": "INFY", "sector": "IT"}],
        # An old-schema fundamentals row: no eps / borrowings / equity columns at all.
        "fundamentals": [{"id": 1, "instrument_id": 1, "period": "Mar 2026", "pe_ratio": 14.5,
                          "book_value": 229.0, "basis": "consolidated",
                          "fetched_at": "2026-07-15T00:00:00+00:00"}],
        # fundamentals_annual absent entirely (KeyError path → empty series).
        "price_history": [{"instrument_id": 1, "date": "2026-07-15", "close": 1076.0}],
    }
    _wire(monkeypatch, store)
    out = tools.get_value_score("INFY")

    assert out["graham_number"] is None            # no EPS → no Graham Number, not a fabricated one
    assert "not computable" in out["graham_note"]
    # Everything that needed the missing data is un-evaluated; nothing is counted as a pass.
    skipped = {n["criterion"] for n in out["not_evaluated"]}
    assert {"pe_vs_3yr_avg_eps", "earnings_stability", "dividend_record",
            "financial_strength", "current_ratio"} <= skipped
    assert _criterion(out, "pe_x_pb") is not None   # the one thing it CAN still score (P/E × P/B)
    assert out["passed"] <= out["evaluated"]
