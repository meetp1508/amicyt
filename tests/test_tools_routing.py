"""Regression tests for the tool/routing findings (BUGS.md C4, H1, H2, M1, M2)."""

from __future__ import annotations

import datetime as dt

import pytest

from backend import suggestions
from data_pipeline import market_calendar as mc
from data_pipeline.sectors import resolve_sector
from orchestrator import intent, planner, verify
from orchestrator.model import _dispatch
from orchestrator.tools import ACTIVE_DECLARATIONS, ACTIVE_REGISTRY


# --------------------------------------------------------------------------- C4
def test_every_declared_tool_is_dispatchable():
    """The assertion that would have caught C4 on day one.

    A tool in ACTIVE_DECLARATIONS but not ACTIVE_REGISTRY is worse than absent: Gemini sees it,
    calls it, and gets back {"error": "unknown tool"} — burning a round-trip of the ~20/day free
    tier and then silently answering with a different tool. get_quote sat like that.
    """
    declared = {d.name for d in ACTIVE_DECLARATIONS}
    assert declared == set(ACTIVE_REGISTRY), (
        f"out of sync: {declared ^ set(ACTIVE_REGISTRY)}")


def test_get_quote_dispatches():
    assert _dispatch("get_quote", {"symbol": "RELIANCE"}) != {"error": "unknown tool: get_quote"}


def test_a_price_question_plans_the_live_quote():
    """'what's X trading at' wants the live price, not yesterday's settled close."""
    p = planner.plan("what is RELIANCE trading at right now?")
    assert p["question_type"] == "price"
    assert "get_quote" in [s["tool"] for s in p["steps"]]


def test_get_quote_maps_back_to_a_price_intent():
    assert intent.extract_intent("price of X", ["get_quote"])["question_type"] == "price"


# --------------------------------------------------------------------------- H1
@pytest.mark.parametrize("query", ["utilities", "capital goods", "hospitality", "digital",
                                   "chemicals", "logistics", "aviation"])
def test_unrelated_sectors_no_longer_resolve_to_it(query):
    """`it` is an alias key, and the old substring match fired on any word containing i+t."""
    got = resolve_sector(query)
    assert got != "IT", f"{query!r} resolved to the IT sector"


@pytest.mark.parametrize("query,want", [
    ("banking", "Bank"), ("banks", "Bank"), ("private banks", "Private Bank"),
    ("psu bank", "PSU Bank"), ("IT", "IT"), ("it sector", "IT"), ("software", "IT"),
    ("tech", "IT"), ("pharma", "Pharma"), ("healthcare", "Pharma"), ("oil & gas", "Energy"),
    ("oil and gas", "Energy"), ("power", "Energy"), ("metals", "Metals"), ("steel", "Metals"),
    ("real estate", "Realty"), ("financial services", "Financials"), ("nbfc", "Financials"),
    ("auto", "Auto"), ("automobiles", "Auto"), ("fmcg", "FMCG"), ("media", "Media"),
    ("infrastructure", "Infrastructure"),
])
def test_real_sectors_still_resolve(query, want):
    """The fix must not cost us the sectors that already worked."""
    assert resolve_sector(query) == want


def test_an_unknown_sector_returns_none_rather_than_guessing():
    assert resolve_sector("cryptocurrency") is None
    assert resolve_sector("") is None


# --------------------------------------------------------------------------- H2
def _cal(monkeypatch, sessions):
    monkeypatch.setattr(mc, "session_dates", lambda force=False: sessions)


def test_market_is_open_on_monday_before_the_bar_prints(monkeypatch):
    """BUGS.md H2 — Fri->Mon is a 3-day gap, and the old rule allowed only 1."""
    _cal(monkeypatch, [dt.date(2026, 7, 7), dt.date(2026, 7, 8),
                       dt.date(2026, 7, 9), dt.date(2026, 7, 10)])   # Tue..Fri
    monday = dt.datetime(2026, 7, 13, 10, 0, tzinfo=mc.IST)
    assert mc.is_market_open(monday) is True


def test_market_is_open_on_tuesday_after_a_holiday_monday(monkeypatch):
    """A long weekend used to break Tuesday the same way."""
    _cal(monkeypatch, [dt.date(2026, 7, 9), dt.date(2026, 7, 10),
                       dt.date(2026, 7, 13)])                        # Mon printed
    tuesday = dt.datetime(2026, 7, 14, 10, 0, tzinfo=mc.IST)
    assert mc.is_market_open(tuesday) is True


def test_market_is_shut_on_a_holiday(monkeypatch):
    """The check must still SUPPRESS a holiday — the reason the rule existed at all."""
    _cal(monkeypatch, [dt.date(2026, 7, 9), dt.date(2026, 7, 10)])   # Thu, Fri
    # Mon 13th and Tue 14th printed no bar; by Wed 15th two weekdays have gone by unsessioned.
    wednesday = dt.datetime(2026, 7, 15, 10, 0, tzinfo=mc.IST)
    assert mc.is_market_open(wednesday) is False


def test_market_is_shut_at_the_weekend_and_outside_the_bell(monkeypatch):
    _cal(monkeypatch, [dt.date(2026, 7, 10)])
    assert mc.is_market_open(dt.datetime(2026, 7, 11, 10, 0, tzinfo=mc.IST)) is False   # Sat
    assert mc.is_market_open(dt.datetime(2026, 7, 10, 8, 0, tzinfo=mc.IST)) is False    # pre-open
    assert mc.is_market_open(dt.datetime(2026, 7, 10, 16, 0, tzinfo=mc.IST)) is False   # post-close


def test_market_open_during_a_session_on_the_calendar(monkeypatch):
    _cal(monkeypatch, [dt.date(2026, 7, 10)])
    assert mc.is_market_open(dt.datetime(2026, 7, 10, 11, 0, tzinfo=mc.IST)) is True


# --------------------------------------------------------------------------- M1
def test_chat_titles_do_not_mint_fake_tickers():
    """BUGS.md M1 — "Should I BUY NOW?" used to yield a chip about a stock called BUY."""
    titles = ["Should I BUY NOW or wait?", "What does DEBT to equity mean?",
              "Is this a GOOD TIME to invest?"]
    assert suggestions.extract_symbols(titles) == []

    chips = suggestions.build_suggestions(titles, logged_in=True)
    for junk in ("BUY", "NOW", "DEBT", "GOOD", "TIME"):
        assert not any(f" {junk}" in c or c.startswith(junk) for c in chips), chips


def test_real_symbols_are_still_picked_up():
    got = suggestions.extract_symbols(["Analysis of INFY", "Is TCS a good buy?",
                                       "reliance outlook"])
    assert set(got) >= {"INFY", "TCS", "RELIANCE"}


def test_suggestions_always_return_exactly_three_chips():
    assert len(suggestions.build_suggestions([], logged_in=False)) == 3
    assert len(suggestions.build_suggestions(["hello"], logged_in=True)) == 3


# --------------------------------------------------------------------------- M2
BLOCKED = [
    "There is a 70% chance the stock rises.",
    "Our model puts the probability of a rise at about 65%.",
    "The model gives this a 72% likelihood of gaining over 6 months.",
    "There's a 68 percent chance of upside.",                 # spelled out — used to pass
    "I'd put it at 70-30 in favour of a rise.",               # odds pair  — used to pass
    "The odds of an increase are roughly 3 in 4.",            # N in M     — used to pass
    "We're 80 percent confident it moves up.",
]

ALLOWED = [
    "ROE is 9.8% and revenue grew 6.2% YoY.",                 # facts must survive untouched
    "The stock is down 12% from its 52-week high.",
    "P/E 22.4 vs a 5-year average of 26.1.",
    "Your position is up 8.5% on a cost basis of ₹174.",
    "Roughly an even chance of rising over the next 6 months.",   # the correct phrasing
    "Dividend yield is 1.4%.",
]


@pytest.mark.parametrize("answer", BLOCKED)
def test_a_quantified_forecast_is_blocked(answer):
    fixed, audit = verify.review(answer, [], "", None)
    assert audit["forecast_percent"] is True, f"not detected: {answer}"
    assert audit["blocked"] is True
    assert not any(tok in fixed for tok in ("70%", "65%", "72%", "68 percent",
                                            "70-30", "3 in 4", "80 percent"))


@pytest.mark.parametrize("answer", ALLOWED)
def test_legitimate_percentages_are_untouched(answer):
    """False positives here would corrupt correct answers — the facts are the product."""
    fixed, audit = verify.review(answer, [], "", None)
    assert audit["blocked"] is False, f"wrongly rewritten: {answer}"
    assert fixed == answer


def test_the_rewrite_leaves_readable_english():
    """The old splice produced 'There is an internal estimate (see the band) chance ...'."""
    fixed, _ = verify.review("There is a 70% chance the stock rises.", [], "", None)
    assert "internal estimate" not in fixed
    assert "band" in fixed.lower()
    assert "  " not in fixed
