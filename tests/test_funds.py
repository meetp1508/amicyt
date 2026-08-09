"""master-plan-v6 §4 — mutual funds. One test per way the feature could mislead.

The danger a fund adds over a stock is the PLAN: "Parag Parikh Flexi Cap" is four live schemes and
the Direct-vs-Regular gap is real money. So the resolver tests are about accept-vs-refuse (the
resolve.py lesson, in fund form), and the tool tests are about the honesty guards — expense ratio
never guessed, CAGR never annualised on too-short history, a fund never scored by Graham, a fund
never folded into the single-stock HHI.

Resolver/CAGR maths are pure and tested with no network; the tool + portfolio paths use monkeypatched
fetchers and the in-memory fake_supabase, so nothing here touches the real DB or the internet.
"""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from data_pipeline import ingest_funds, resolve_fund as rf
from orchestrator import intent, planner, tools


# --------------------------------------------------------------------------- symbol convention
def test_fund_symbol_round_trips():
    assert rf.symbol_for_code(122639) == "MF:122639"
    assert rf.amfi_code_from_symbol("MF:122639") == "122639"
    assert rf.amfi_code_from_symbol("RELIANCE") is None


def test_a_fund_is_never_a_stock():
    """is_stock is an allowlist, so a fund is excluded from scans/universe for free — assert it."""
    from db.client import is_stock
    assert is_stock({"instrument_type": "mutual_fund"}) is False
    assert is_stock({"instrument_type": "stock"}) is True


# --------------------------------------------------------------------------- resolution
def _hit(code, name):
    return {"schemeCode": code, "schemeName": name}


def test_plan_and_base_name_parsing():
    assert rf._plan_of("Parag Parikh Flexi Cap Fund - Direct Plan - Growth") == ("Direct", "Growth")
    assert rf._plan_of("HDFC Balanced Advantage Fund - IDCW Plan - Regular Plan") == ("Regular", "IDCW")
    assert rf._base_name("Parag Parikh Flexi Cap Fund - Direct Plan - Growth") == \
        "parag parikh flexi cap fund"


def test_the_option_is_read_from_the_name_tail_not_the_fund_name():
    """BUGS M13: a whole-name substring scan cannot tell the OPTION from the fund's own name, so
    14 live schemes had their Growth plan stored — and reported — as IDCW, which also broke the
    Direct-Growth default for those funds."""
    assert rf._plan_of("Kotak Dividend Yield Fund - Direct - Growth") == ("Direct", "Growth")
    assert rf._plan_of("Franklin India Liquid Fund - Unclaimed IDCW Plan - Growth")[1] == "Growth"
    assert rf._plan_of("Tata Dividend Yield Fund-Direct Plan-IDCW Payout")[1] == "IDCW"
    # ...and a fund whose NAME carries a plan word still reports the plan from the suffix.
    assert rf._plan_of("ICICI Prudential Regular Savings Fund - Direct Plan - Growth") == \
        ("Direct", "Growth")


def test_an_explicitly_named_plan_is_the_one_returned(monkeypatch):
    """BUGS C6: the plan the user typed was stripped as a noise word before matching and then
    overridden by the Direct-Growth default, so asking by a fund's exact full REGULAR-plan name
    was answered with the DIRECT plan's NAV and CAGRs — ~0.9pp/yr overstated on the real fund."""
    monkeypatch.setattr(rf, "_amfi_index", lambda: [
        _hit(10, "Parag Parikh Flexi Cap Fund - Regular Plan - Growth"),
        _hit(11, "Parag Parikh Flexi Cap Fund - Direct Plan - Growth"),
        _hit(12, "Parag Parikh Flexi Cap Fund - Direct Plan - IDCW"),
    ])
    named = rf.resolve_fund("Parag Parikh Flexi Cap Fund - Regular Plan - Growth")
    assert named["amfi_code"] == "10" and named["plan"] == "Regular"
    assert "asked for" in (named["plan_note"] or "")

    idcw = rf.resolve_fund("parag parikh flexi cap direct idcw")
    assert idcw["amfi_code"] == "12" and idcw["option"] == "IDCW"

    # No plan named → the Direct-Growth default still decides (unchanged behaviour).
    assert rf.resolve_fund("parag parikh flexi cap")["amfi_code"] == "11"


def test_a_plan_word_inside_the_fund_name_does_not_pin_the_plan(monkeypatch):
    """"Regular" is part of "ICICI Prudential Regular Savings Fund", so EVERY plan of it carries
    the word. Since the candidates don't differ on it, it must not decide between them."""
    monkeypatch.setattr(rf, "_amfi_index", lambda: [
        _hit(30, "ICICI Prudential Regular Savings Fund - Regular Plan - Growth"),
        _hit(31, "ICICI Prudential Regular Savings Fund - Direct Plan - Growth"),
    ])
    r = rf.resolve_fund("ICICI Prudential Regular Savings Fund")
    assert r["amfi_code"] == "31" and r["plan"] == "Direct"


def test_substring_noise_is_a_non_match_not_an_ambiguity(monkeypatch):
    """BUGS H5: when nothing matched on a word boundary, every candidate tied at score 0 and the
    zero-score tie fell through to the ambiguity branch — so "UTI AMC" came back as three
    unrelated Sundaram schemes ("uti" matched inside "distribUTIon") with the model told to ask
    the user which they meant. A non-match must be a non-match, so the caller can fall back to
    the STOCK resolver."""
    monkeypatch.setattr(rf, "_amfi_index", lambda: [
        _hit(40, "Sundaram Corporate Bond Fund Direct Plan-Income Distribution cum Capital Withdrawal"),
        _hit(41, "Sundaram Consumption Fund Direct Plan-Income Distribution cum Capital Withdrawal"),
        _hit(42, "Sundaram Conservative Hybrid Fund Direct Plan-Income Distribution cum Capital"),
    ])
    monkeypatch.setattr(rf, "_mfapi_search", lambda _q: [])
    assert rf.resolve_fund("UTI AMC") is None


def test_a_space_insensitive_name_still_resolves(monkeypatch):
    """The H5 fix must not cost us "bluechip" ~ "Blue Chip": a query token has to line up with word
    BOUNDARIES, not with the spacing the AMC happened to choose."""
    monkeypatch.setattr(rf, "_amfi_index", lambda: [
        _hit(50, "ICICI Prudential Blue Chip Fund - Direct Plan - Growth"),
    ])
    assert rf.resolve_fund("ICICI Prudential Bluechip")["amfi_code"] == "50"


def test_an_amc_is_a_listed_company_not_a_fund_query():
    """BUGS H6: `\\bamc\\b` counted as fund vocabulary, so a user adding their UTI AMC *shares*
    was routed into the fund resolver and rejected with a 400 about fund schemes. UTIAMC,
    HDFCAMC, ABSLAMC and NAM-INDIA all trade on the NSE."""
    for q in ("UTI AMC", "HDFC AMC", "Aditya Birla Sun Life AMC"):
        assert rf.is_fund_query(q) is False, f"{q} is a listed company"
    # Real fund vocabulary still routes to funds.
    for q in ("Parag Parikh Flexi Cap Fund", "mutual fund", "MF:122639", "my SIP"):
        assert rf.is_fund_query(q) is True


@pytest.mark.parametrize("a,b,same_fund", [
    # Plans/options/frequencies of ONE fund — must group together.
    ("Axis Bluechip Fund - Direct Plan - Growth",
     "Axis Bluechip Fund - Regular Plan - Growth", True),
    ("Axis Banking & PSU Debt Fund - Direct Plan - Daily IDCW",
     "Axis Banking & PSU Debt Fund - Regular Plan - Daily IDCW", True),
    ("Groww Largecap Fund (formerly known as Indiabulls Blue Chip Fund) - Direct Plan - Growth",
     "Groww Largecap Fund (formerly known as Indiabulls Bluechip Fund)- Direct Plan- Monthly - IDCW",
     True),
    ("SBI Large Cap Fund Direct Plan Income Distribution cum Capital Withdrawal Option",
     "SBI Large Cap FUND-DIRECT PLAN -GROWTH", True),
    # Genuinely DIFFERENT funds — must stay apart.
    ("Reliance Fixed Horizon Fund XXX- Series 1 -Direct Plan- Growth",
     "Reliance Fixed Horizon Fund XXX- Series 2 -Direct Plan- Growth", False),
    ("LIC MF ULIS (10 yrs. regular premium reducing cover monthly)-direct plan-idcw",
     "LIC MF ULIS (10 yrs. regular premium reducing cover half-yearly)-direct plan-idcw", False),
    ("HDFC Growth Opportunities Fund - Direct Plan - Growth",
     "HDFC Opportunities Fund - Direct Plan - Growth", False),
])
def test_base_name_separates_funds_but_joins_plans(a, b, same_fund):
    """BUGS M10: _base_name cut at the FIRST delimiter, which merged 467 genuinely different funds
    into one "plan family" — every FMP series, and LIC's monthly vs half-yearly ULIS. resolve_fund
    then offered one of them as "another plan of the same fund"."""
    assert (rf._base_name(a) == rf._base_name(b)) is same_fund


def test_whole_word_scoring_beats_substring_ambiguity(monkeypatch):
    """'quant' must not be conflated with 'quantum', nor 'midcap' with 'large & mid cap'. A
    substring test manufactures false ambiguity; whole-word scoring resolves the real fund."""
    monkeypatch.setattr(rf, "_amfi_index", lambda: [
        _hit(1, "quant Small Cap Fund - Direct Plan - Growth"),
        _hit(2, "QUANTUM SMALL CAP FUND - DIRECT PLAN - GROWTH"),
    ])
    r = rf.resolve_fund("quant small cap")
    assert not r.get("ambiguous")
    assert r["amfi_code"] == "1", "the exact 'quant' fund, not 'quantum'"


def test_one_fund_many_plans_resolves_to_direct_growth(monkeypatch):
    monkeypatch.setattr(rf, "_amfi_index", lambda: [
        _hit(10, "Parag Parikh Flexi Cap Fund - Regular Plan - Growth"),
        _hit(11, "Parag Parikh Flexi Cap Fund - Direct Plan - Growth"),
        _hit(12, "Parag Parikh Flexi Cap Fund - Direct Plan - IDCW"),
    ])
    r = rf.resolve_fund("parag parikh flexi cap")
    assert not r.get("ambiguous")
    assert r["amfi_code"] == "11" and r["plan"] == "Direct" and r["option"] == "Growth"
    assert len(r["alternatives"]) == 2
    assert r["plan_note"] and "Direct" in r["plan_note"]


def test_different_funds_refuse_and_ask(monkeypatch):
    """Two genuinely different funds equally matching the query → ask, never pick (resolve.py rule)."""
    monkeypatch.setattr(rf, "_amfi_index", lambda: [
        _hit(20, "Axis Midcap Fund - Direct Plan - Growth"),
        _hit(21, "Axis Nifty Midcap 50 Index Fund - Direct Plan - Growth"),
    ])
    r = rf.resolve_fund("axis midcap")
    assert r.get("ambiguous")
    assert len(r["candidates"]) == 2


def test_an_exact_code_never_asks(monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(rf, "_amfi_index", lambda: called.__setitem__("n", called["n"] + 1) or [])
    r = rf.resolve_fund("122639")
    assert r["amfi_code"] == "122639" and not r.get("ambiguous")
    assert called["n"] == 0, "an explicit code must resolve without any search"


def test_nothing_matches_returns_none(monkeypatch):
    monkeypatch.setattr(rf, "_amfi_index", lambda: [_hit(1, "SBI Large Cap Fund - Direct - Growth")])
    monkeypatch.setattr(rf, "_mfapi_search", lambda q: [])
    assert rf.resolve_fund("nonexistent zzz fund") is None


# --------------------------------------------------------------------------- CAGR maths
def _nav_frame(points):
    """points: [(date, nav)] -> the ascending frame ingest_funds works on."""
    return pd.DataFrame(points, columns=["date", "nav"]).sort_values("date").reset_index(drop=True)


def test_cagr_is_annualised_correctly():
    today = dt.date(2026, 7, 22)
    df = _nav_frame([(today - dt.timedelta(days=365), 100.0), (today, 110.0)])
    assert ingest_funds._cagr(df, 1) == pytest.approx(10.0, abs=0.2)


def test_cagr_refuses_when_history_is_too_short():
    """A 2-year-old fund has NO 3-year CAGR — it must return None, never annualise 2 years as 3."""
    today = dt.date(2026, 7, 22)
    df = _nav_frame([(today - dt.timedelta(days=730), 100.0), (today, 150.0)])
    assert ingest_funds._cagr(df, 1) is not None
    assert ingest_funds._cagr(df, 3) is None
    assert ingest_funds._cagr(df, 5) is None


def test_nav_series_parses_and_orders_mfapi_data():
    data = [{"date": "22-07-2026", "nav": "90.4"}, {"date": "21-07-2026", "nav": "91.2"}]
    df = ingest_funds._nav_series(data)
    assert list(df["date"]) == [dt.date(2026, 7, 21), dt.date(2026, 7, 22)]   # ascending
    assert df.iloc[-1]["nav"] == 90.4


# --------------------------------------------------------------------------- the tool
def test_expense_ratio_is_never_a_pass_and_never_a_number():
    """The free feed omits the TER, so it must be reported un-evaluated — never guessed, never a
    silent pass. This is the get_value_score honesty rule, in fund form."""
    screen = tools._fund_screen({"cagr_3y": 12.0}, peers={})
    reasons = [c["criterion"] for c in screen["not_evaluated"]]
    assert "expense_ratio" in reasons
    assert screen["passed"] == 0 or "expense_ratio" not in [k for k in screen["checks"]]


def test_get_fund_overview_refuses_an_ambiguous_name(monkeypatch):
    monkeypatch.setattr("data_pipeline.resolve_fund.resolve_fund",
                        lambda s: {"ambiguous": True,
                                   "candidates": [{"scheme_name": "A Fund", "amfi_code": "1"},
                                                  {"scheme_name": "B Fund", "amfi_code": "2"}]})
    out = tools.get_fund_overview("some fund")
    assert "error" in out and "candidates" in out
    assert "comparison" not in out and "nav" not in out


def test_get_fund_overview_reports_facts_and_flags_unknown_expense(monkeypatch, fake_supabase):
    monkeypatch.setattr("data_pipeline.resolve_fund.resolve_fund",
                        lambda s: {"amfi_code": "122639", "scheme_name": "PPFAS Flexi - Direct - Growth",
                                   "plan": "Direct", "option": "Growth", "alternatives": [],
                                   "plan_note": None})
    monkeypatch.setattr("data_pipeline.ingest_funds.ingest_fund", lambda code: 7)
    fake_supabase.store["fund_details"] = [{
        "instrument_id": 7, "amfi_code": "122639", "scheme_name": "PPFAS Flexi - Direct - Growth",
        "fund_house": "PPFAS", "category": "Equity Scheme - Flexi Cap Fund", "scheme_type": "Open Ended",
        "plan": "Direct", "option": "Growth", "expense_ratio": None,
        "cagr_1y": -2.3, "cagr_3y": 14.2, "cagr_5y": 13.6, "nav_as_of": "2026-07-22"}]
    fake_supabase.store["price_history"] = [
        {"instrument_id": 7, "date": "2026-07-22", "close": 90.39}]
    fake_supabase.store["instruments"] = [
        {"id": 7, "symbol": "MF:122639", "instrument_type": "mutual_fund"}]
    monkeypatch.setattr(tools, "get_supabase", lambda: fake_supabase)

    out = tools.get_fund_overview("parag parikh flexi cap")
    assert out["scheme_code"] == "122639"
    assert out["cagr_3y_pct"] == 14.2
    assert out["nav"] == 90.39
    assert out["expense_ratio_pct"] is None
    # No forecast language, and the screen flags the expense ratio as unknown.
    ne = [c["criterion"] for c in out["screen"]["not_evaluated"]]
    assert "expense_ratio" in ne


def test_the_tool_declares_and_registers_in_lockstep():
    assert "get_fund_overview" in tools.ACTIVE_REGISTRY
    assert any(d.name == "get_fund_overview" for d in tools.ACTIVE_DECLARATIONS)
    assert {d.name for d in tools.ACTIVE_DECLARATIONS} == set(tools.ACTIVE_REGISTRY)


# --------------------------------------------------------------------------- portfolio integration
def test_a_fund_is_valued_but_kept_out_of_the_stock_hhi(monkeypatch):
    """The core v6 §4 'done when': a fund and a stock in one portfolio answer, the fund valued at
    NAV, and NOT folded into the single-stock concentration (which would misread a diversified
    basket as one concentrated bet)."""
    monkeypatch.setattr("db.portfolio.list_holdings", lambda uid: [
        {"symbol": "RELIANCE", "quantity": 10, "avg_buy_price": 2000},
        {"symbol": "MF:122639", "quantity": 100, "avg_buy_price": 80},
    ])
    monkeypatch.setattr(tools, "_holding_prices", lambda sb, syms: {
        "RELIANCE": {"price": 2500.0, "as_of": "2026-07-22", "sector": "Energy",
                     "instrument_type": "stock"},
        "MF:122639": {"price": 90.0, "as_of": "2026-07-22", "sector": None,
                      "instrument_type": "mutual_fund"},
    })
    monkeypatch.setattr(tools, "get_supabase", lambda: None)

    out = tools.get_portfolio_overview("alice@example.com")
    # Both are valued into the totals.
    assert out["totals"]["current_value"] == pytest.approx(10 * 2500 + 100 * 90)
    # The fund is reported separately, and the stock HHI covers ONLY the stock.
    assert "funds" in out and out["funds"][0]["symbol"] == "MF:122639"
    assert out["funds"][0]["nav"] == 90.0
    assert out["concentration"]["basis"].startswith("directly-held stocks")
    assert out["concentration"]["top_holding"] == "RELIANCE"
    assert out["concentration"]["hhi"] == 10000, "one stock in the stock sleeve => HHI 10000"
    assert "MF:122639" not in [h["symbol"] for h in out["holdings"]]


def test_a_funds_only_book_still_values(monkeypatch):
    """A portfolio of only funds must not fall through the 'nothing valued' guard."""
    monkeypatch.setattr("db.portfolio.list_holdings", lambda uid: [
        {"symbol": "MF:122639", "quantity": 100, "avg_buy_price": 80}])
    monkeypatch.setattr(tools, "_holding_prices", lambda sb, syms: {
        "MF:122639": {"price": 90.0, "as_of": "2026-07-22", "sector": None,
                      "instrument_type": "mutual_fund"}})
    monkeypatch.setattr(tools, "get_supabase", lambda: None)

    out = tools.get_portfolio_overview("alice@example.com")
    assert out["totals"]["current_value"] == pytest.approx(9000)
    assert "funds" in out and "concentration" not in out   # no stock sleeve => no stock HHI


# --------------------------------------------------------------------------- routing
@pytest.mark.parametrize("q", [
    "how is the parag parikh flexi cap fund doing?",
    "NAV of HDFC Balanced Advantage",
    "is the quant small cap fund a good SIP?",
])
def test_fund_questions_plan_the_fund_tool(q):
    the_plan = planner.plan(q)
    assert the_plan["question_type"] == "fund"
    assert [s["tool"] for s in the_plan["steps"]] == ["get_fund_overview"]


@pytest.mark.parametrize("q", ["what's the price of RELIANCE", "compare INFY and TCS",
                               "how is my portfolio doing?"])
def test_stock_questions_are_not_misrouted_to_funds(q):
    assert planner.plan(q)["question_type"] != "fund"


# --------------------------------------------------------------------------- BUGS M14: suggestions
@pytest.mark.parametrize("q", [
    "suggest some good mutual funds",
    "give me top 5 mutual funds based on my strategy",
    "which mutual fund should i invest in?",
    "best ELSS mutual fund",
    "recommend a flexi cap fund",
    "where should i put my SIP?",
    # BUGS M15: return/performance RANKING phrasings must reach suggest_funds, not fall to 'other'.
    "which funds have the most return in last 10 years",
    "best performing mutual funds",
    "top small cap funds by 10 year return",
])
def test_fund_suggestion_questions_plan_suggest_funds(q):
    """A request for fund IDEAS routes to suggest_funds, NOT the single-fund get_fund_overview —
    that mis-route is exactly why the assistant answered with only sectors and no fund names."""
    the_plan = planner.plan(q)
    assert the_plan["question_type"] == "fund_suggest"
    assert [s["tool"] for s in the_plan["steps"]] == ["suggest_funds"]


def test_calling_suggest_funds_classifies_the_turn():
    assert intent.extract_intent("tell me more", ["suggest_funds"])["question_type"] == "fund_suggest"


@pytest.mark.parametrize("q", ["how is the parag parikh flexi cap fund doing?",
                               "NAV of HDFC Balanced Advantage"])
def test_a_named_fund_question_is_not_a_suggestion(q):
    """Fund context WITHOUT an ask-for-ideas verb stays a single-fund lookup."""
    assert planner.plan(q)["question_type"] == "fund"


# --------------------------------------------------------------------------- fund_universe (pure)
@pytest.mark.parametrize("text,expected", [
    ("flexi cap", "Flexi Cap"), ("flexicap", "Flexi Cap"),
    ("index", "Nifty 50 Index"), ("nifty 50 index fund", "Nifty 50 Index"),
    ("tax saver", "ELSS"), ("80c", "ELSS"),
    ("large cap", "Large Cap"), ("bluechip", "Large Cap"),
    ("balanced advantage", "Balanced Advantage"),
    ("something random", None),
])
def test_resolve_category_maps_free_text(text, expected):
    from data_pipeline import fund_universe as fu
    assert fu.resolve_category(text) == expected


def test_a_concentrated_book_gets_a_broad_diversifier_with_a_grounded_reason():
    from data_pipeline import fund_universe as fu
    overview = {
        "holdings_count": 1,
        "concentration": {"reading": "concentrated", "top_holding": "TATASTEEL",
                          "top_holding_pct": 100.0},
        "sector_exposure": [{"sector": "Metals", "weight_pct": 100.0}],
    }
    primary, others, basis = fu.categories_for_portfolio(overview)
    assert primary == "Flexi Cap"                      # broad-market diversifier for a single bet
    assert others                                       # alternatives offered
    # The reason quotes the user's OWN numbers — a fact, never a forecast.
    assert "TATASTEEL" in basis and "Metals" in basis and "concentrated" in basis


def test_no_visible_book_falls_back_to_a_diversified_core():
    from data_pipeline import fund_universe as fu
    for overview in (None, {"error": "not signed in"}, {"holdings_count": 0}):
        primary, others, basis = fu.categories_for_portfolio(overview)
        assert primary == "Flexi Cap" and others
        assert "no saved portfolio" in basis


# --------------------------------------------------------------------------- the suggest_funds tool
def _card(name, c5=None, c3=None, c1=None, hz=None):
    card = {"scheme_code": "1", "scheme_name": name, "fund_house": "X", "category": "Flexi Cap",
            "plan": "Direct", "option": "Growth", "nav": 100.0, "nav_as_of": "2026-07-24",
            "cagr_1y_pct": c1, "cagr_3y_pct": c3, "cagr_5y_pct": c5, "expense_ratio_pct": None}
    if hz is not None:
        card["horizon"], card["horizon_return_pct"] = "10-year", hz
    return card


def _stub_cards(monkeypatch, cards, *, cached=True, record=None):
    """Patch the two DB-touching halves of _collect_cards: the batched cache probe and the per-fund
    card. `record` (a list) collects the (code, allow_fetch) each seed was priced with."""
    monkeypatch.setattr(tools, "_cached_fund_ids",
                        lambda codes: ({c: i for i, c in enumerate(codes, 1)} if cached else {}))

    def _one(code, horizon=None, *, allow_fetch=True, instrument_id=None):
        if record is not None:
            record.append((code, allow_fetch))
        return cards.get(code) if isinstance(cards, dict) else cards(code)

    monkeypatch.setattr(tools, "_fund_card", _one)


def test_suggest_funds_ranks_a_category_by_past_5y_cagr(monkeypatch):
    from data_pipeline import fund_universe as fu
    # Controlled curated list keyed by CODE, decoupled from the real AMFI codes.
    monkeypatch.setattr(fu, "CURATED_FUNDS", {"Flexi Cap": [
        ("1", "Parag Parikh Flexi Cap"), ("2", "HDFC Flexi Cap"), ("3", "Quant Flexi Cap")]})
    cards = {
        "1": _card("Parag Parikh Flexi Cap - Direct - Growth", c5=24.1, c3=20.0),
        "2": _card("HDFC Flexi Cap - Direct - Growth",         c5=26.8, c3=22.0),
        "3": _card("Quant Flexi Cap - Direct - Growth",        c5=None, c3=30.0),
    }
    _stub_cards(monkeypatch, cards)
    out = tools.suggest_funds(category="flexi cap")          # returns mode (default basis)

    names = [f["scheme_name"] for f in out["funds"]]
    assert names[0].startswith("HDFC Flexi Cap")          # 26.8 > 24.1
    assert names[1].startswith("Parag Parikh")
    assert names[-1].startswith("Quant Flexi Cap")        # no 5y history => listed LAST despite 30% 3y
    assert out["mode"] == "returns" and out["category"] == "Flexi Cap"
    # Facts only — NEVER a forward-looking band, direction, or ranking-as-advice.
    assert "direction" not in out and "band" not in out
    assert "not the whole" in out["disclaimer"].lower()   # curated set, not the entire market
    assert all(f["expense_ratio_pct"] is None for f in out["funds"])


def test_suggest_funds_ranks_across_all_categories_by_horizon_and_offers_portfolio(monkeypatch):
    """'Which funds returned the most in 10 years' — cross-category ranking, NO portfolio framing."""
    from data_pipeline import fund_universe as fu
    monkeypatch.setattr(fu, "CURATED_FUNDS", {
        "Flexi Cap": [("1", "A Flexi")], "Small Cap": [("2", "B Small"), ("3", "C Small")]})
    cards = {"1": _card("A Flexi", hz=15.0), "2": _card("B Small", hz=23.0), "3": _card("C Small", hz=None)}
    _stub_cards(monkeypatch, cards)
    # Portfolio must NOT be consulted in returns mode.
    monkeypatch.setattr(tools, "get_portfolio_overview",
                        lambda user_id=None: (_ for _ in ()).throw(AssertionError("portfolio read!")))
    out = tools.suggest_funds(horizon="10y", user_id="alice@example.com")

    assert out["mode"] == "returns" and out["category"] is None      # ranked ACROSS categories
    names = [f["scheme_name"] for f in out["funds"]]
    assert names[0] == "B Small"                                     # 23.0 highest
    assert names[-1] == "C Small"                                    # no 10y figure => last
    assert "portfolio_offer" in out                                  # the follow-up offer, not framing
    assert "all categories" in out["scope"]


def test_suggest_funds_refuses_an_unknown_category():
    out = tools.suggest_funds(category="crypto fund")
    assert "error" in out and "known_categories" in out and "funds" not in out


def test_suggest_funds_portfolio_mode_derives_a_diversifying_category(monkeypatch):
    monkeypatch.setattr(tools, "get_portfolio_overview", lambda user_id=None: {
        "holdings_count": 1,
        "concentration": {"reading": "concentrated", "top_holding": "TATASTEEL",
                          "top_holding_pct": 100.0},
        "sector_exposure": [{"sector": "Metals", "weight_pct": 100.0}],
    })
    _stub_cards(monkeypatch, lambda code: _card(code, c5=15.0))
    out = tools.suggest_funds(basis="portfolio", user_id="alice@example.com")

    assert out["mode"] == "portfolio"
    assert out["category"] == "Flexi Cap"
    assert "Metals" in out["basis"]
    assert out["funds"] and out["also_consider"]


# --------------------------------------------------------------------------- arbitrary-horizon returns
def _nav_history(instrument_id, start, end, start_nav=100.0, monthly=1.01):
    """Monthly NAV rows from `start` to `end` (dt.date), compounding `monthly` each month."""
    rows, nav, d = [], start_nav, start
    while d <= end:
        rows.append({"instrument_id": instrument_id, "date": d.isoformat(), "close": round(nav, 4)})
        nav *= monthly
        y, m = d.year + (d.month // 12), (d.month % 12) + 1
        d = dt.date(y, m, 1)
    return rows


@pytest.mark.parametrize("h,years", [("10y", 10), ("7 years", 7), ("6m", 0.5), ("3yr", 3)])
def test_horizon_parsing(h, years):
    assert tools._horizon_years(h) == pytest.approx(years, abs=0.01)


def test_fund_return_computes_a_ten_year_cagr_from_cached_nav(fake_supabase):
    fake_supabase.store["price_history"] = _nav_history(7, dt.date(2013, 1, 1), dt.date(2026, 7, 1))
    r = tools._fund_return(fake_supabase, 7, "999", horizon="10y")
    assert r["available"] is True
    assert r["span_years"] == pytest.approx(10, abs=0.3)
    assert r["return_pct"] == pytest.approx(12.68, abs=1.0)      # ~1%/month compounded
    assert r["annualised"] is True


def test_fund_return_is_honest_when_the_fund_is_too_young(fake_supabase, monkeypatch):
    # Only ~2 years of history; a 10y request must NOT be guessed — and the one deepen attempt is a no-op.
    fake_supabase.store["price_history"] = _nav_history(7, dt.date(2024, 6, 1), dt.date(2026, 7, 1))
    monkeypatch.setattr("data_pipeline.ingest_funds.ingest_fund", lambda code, force=False: 7)
    r = tools._fund_return(fake_supabase, 7, "999", horizon="10y")
    assert r["available"] is False and "return_pct" not in r


def test_fund_return_supports_a_since_inception_and_a_date_range(fake_supabase):
    fake_supabase.store["price_history"] = _nav_history(7, dt.date(2015, 1, 1), dt.date(2026, 7, 1))
    since = tools._fund_return(fake_supabase, 7, "999", horizon="since inception")
    assert since["available"] and since["span_years"] == pytest.approx(11.5, abs=0.3)
    rng = tools._fund_return(fake_supabase, 7, "999", start="2018-01-01", end="2020-01-01")
    assert rng["available"] and rng["span_years"] == pytest.approx(2, abs=0.2)


def test_get_fund_overview_reports_a_requested_horizon_return(monkeypatch, fake_supabase):
    monkeypatch.setattr("data_pipeline.resolve_fund.resolve_fund",
                        lambda s: {"amfi_code": "999", "scheme_name": "X - Direct - Growth",
                                   "plan": "Direct", "option": "Growth", "alternatives": [],
                                   "plan_note": None})
    monkeypatch.setattr("data_pipeline.ingest_funds.ingest_fund", lambda code, force=False: 7)
    fake_supabase.store["fund_details"] = [{"instrument_id": 7, "scheme_name": "X - Direct - Growth",
                                            "category": "Flexi Cap", "cagr_5y": 14.0}]
    fake_supabase.store["price_history"] = _nav_history(7, dt.date(2013, 1, 1), dt.date(2026, 7, 1))
    monkeypatch.setattr(tools, "get_supabase", lambda: fake_supabase)

    out = tools.get_fund_overview("some fund", horizon="10y")
    assert out["requested_return"]["available"] is True
    assert out["requested_return"]["return_pct"] == pytest.approx(12.68, abs=1.0)


# --------------------------------------------------------------------------- the security boundary
def test_suggest_funds_declares_and_registers_and_hides_identity():
    assert "suggest_funds" in tools.ACTIVE_REGISTRY
    assert "suggest_funds" in tools.USER_SCOPED_TOOLS         # reads the portfolio => user-scoped
    assert {d.name for d in tools.ACTIVE_DECLARATIONS} == set(tools.ACTIVE_REGISTRY)
    decl = next(d for d in tools.ACTIVE_DECLARATIONS if d.name == "suggest_funds")
    props = decl.parameters.properties or {}
    assert "user_id" not in props, "user_id must never be a model-supplied parameter (IDOR)"
    assert set(props) == {"category", "horizon", "basis", "limit"}


def test_suggest_funds_dispatch_ignores_a_model_supplied_user_id(monkeypatch):
    """The prompt-injection path: even if the model smuggles a user_id, the SESSION identity wins."""
    from orchestrator import model
    seen = {}
    monkeypatch.setitem(tools.ACTIVE_REGISTRY, "suggest_funds",
                        lambda category=None, limit=5, horizon=None, basis=None, user_id=None:
                        seen.setdefault("user_id", user_id) or {"ok": True})
    model._dispatch("suggest_funds", {"user_id": "victim@example.com"}, None, "real@example.com")
    assert seen["user_id"] == "real@example.com"


def test_calling_the_fund_tool_classifies_the_turn():
    assert intent.extract_intent("tell me more", ["get_fund_overview"])["question_type"] == "fund"


# --------------------------------------------------------------------------- Round 4 (BUGS H10–H11, M16, M18)
def test_a_fund_younger_than_the_horizon_deepens_at_most_once(monkeypatch):
    """BUGS H11 — the 'deepen once and retry' comment was never enforced.

    A fund launched in 2019 has no 7-year return and never will, but its cached window always starts
    after the 7-year target — so the retry fired on EVERY call, re-pulling the fund's whole ~20-year
    NAV history (11-18s measured) to re-learn the same thing. Deepening must happen at most once.
    """
    import datetime as dt
    from data_pipeline import ingest_funds as IF

    tools._DEEPENED_FUNDS.discard("999001")
    today = dt.date.today()
    born = today - dt.timedelta(days=int(3 * 365.25))        # a 3-year-old fund

    def _nav_near(sb, instrument_id, date_iso=None, earliest=False):
        if earliest:
            return 10.0, born.isoformat()
        if date_iso is None:
            return 20.0, today.isoformat()
        return (None, None) if date_iso < born.isoformat() else (12.0, date_iso)

    fetches = []
    monkeypatch.setattr(tools, "_nav_near", _nav_near)
    monkeypatch.setattr(IF, "ingest_fund", lambda code, force=False: fetches.append(code))
    monkeypatch.setattr(IF, "_is_fresh", lambda instrument_id: False)   # worst case: stale row

    for _ in range(4):
        out = tools._fund_return(object(), 1, "999001", horizon="7y")
        assert out["available"] is False          # honest, and the SAME answer every time
    assert len(fetches) == 1, f"deepened {len(fetches)}x — must be at most once ({fetches})"


def test_a_fresh_fund_is_never_deepened_for_a_horizon_it_cannot_reach(monkeypatch):
    """A row written under the CURRENT cap within the freshness window already holds everything
    mfapi has — its short window is the fund's whole life, so re-fetching cannot deepen it."""
    import datetime as dt
    from data_pipeline import ingest_funds as IF

    tools._DEEPENED_FUNDS.discard("999002")
    today = dt.date.today()
    born = today - dt.timedelta(days=int(2 * 365.25))
    monkeypatch.setattr(tools, "_nav_near",
                        lambda sb, iid, date_iso=None, earliest=False:
                        (10.0, born.isoformat()) if earliest
                        else (20.0, today.isoformat()) if date_iso is None
                        else (None, None))
    monkeypatch.setattr(IF, "_is_fresh", lambda instrument_id: True)
    assert tools._should_deepen(object(), 1, "999002", "2015-01-01", today.isoformat()) is False


def test_a_cache_only_card_never_reaches_the_network(monkeypatch):
    """BUGS H10 — the live-fetch budget only means something if allow_fetch=False fetches NOTHING."""
    from data_pipeline import ingest_funds as IF

    monkeypatch.setattr(IF, "ingest_fund",
                        lambda *a, **k: pytest.fail("cache-only card called ingest_fund"))
    monkeypatch.setattr(tools, "get_instrument_id", lambda symbol: None)
    assert tools._fund_card("122639", allow_fetch=False) is None


def test_the_ranking_bounds_live_fetches_but_never_drops_a_cached_candidate(monkeypatch):
    """BUGS H10 — the whole pool is priced from cache; only UNCACHED funds spend the fetch budget.

    Truncating the candidate list to `limit` would answer a different question (the first five in
    file order, not the top five), so what is bounded is the network, not the pool.
    """
    from data_pipeline import fund_universe as fu

    codes = [str(i) for i in range(1, 41)]
    monkeypatch.setattr(fu, "CURATED_FUNDS", {"Flexi Cap": [(c, f"Fund {c}") for c in codes]})
    cached = {c: int(c) for c in codes[:25]}          # 25 cached, 15 cold
    monkeypatch.setattr(tools, "_cached_fund_ids", lambda cs: cached)
    seen = []

    def _one(code, horizon=None, *, allow_fetch=True, instrument_id=None):
        seen.append((code, allow_fetch))
        # A cached fund must be handed the id the batch probe already resolved — not left to look
        # it up again, which is the per-fund round-trip the batch probe exists to remove.
        assert (instrument_id is None) is (code not in cached)
        return _card(f"Fund {code}", c5=float(code))

    monkeypatch.setattr(tools, "_fund_card", _one)

    out = tools.suggest_funds(category="flexi cap", limit=5)

    fetched = [c for c, allow in seen if allow]
    assert len(fetched) == tools.MAX_COLD_FUND_FETCHES        # budget respected
    assert all(not allow for c, allow in seen if c in cached)  # cached => priced without fetching
    assert len(seen) == 25 + tools.MAX_COLD_FUND_FETCHES      # every cached candidate was priced
    # ...and the answer admits it ranked a subset rather than presenting a top-5 as the whole list.
    assert out["coverage"]["candidates"] == 40
    assert out["coverage"]["awaiting_cache"] == 15 - tools.MAX_COLD_FUND_FETCHES
    assert "coverage_note" in out and "not the whole curated list" in out["coverage_note"]
    # Funds 38-40 were never priced (cold, past the budget), so the top of the list is the best of
    # what COULD be priced — which is exactly the claim coverage_note makes, and why it exists.
    assert out["funds"][0]["scheme_name"] == "Fund 37"
    assert out["coverage"]["priced"] == 37


def test_a_full_pool_reports_full_coverage_and_no_caveat(monkeypatch):
    """The flip side: when everything was priced, don't nag the model with a subset warning."""
    from data_pipeline import fund_universe as fu
    monkeypatch.setattr(fu, "CURATED_FUNDS", {"Flexi Cap": [("1", "A"), ("2", "B")]})
    _stub_cards(monkeypatch, {"1": _card("A", c5=10.0), "2": _card("B", c5=20.0)})
    out = tools.suggest_funds(category="flexi cap")
    assert out["coverage"] == {"candidates": 2, "priced": 2, "not_priced": 0, "awaiting_cache": 0}
    assert "coverage_note" not in out


def test_a_fund_is_never_priced_through_the_stock_fetcher(monkeypatch):
    """BUGS M18 — `MF:133035` went to yfinance as `MF:133035.NS`/`.BO`. A fund's price is its NAV."""
    monkeypatch.setattr(tools, "ingest_symbol",
                        lambda *a, **k: pytest.fail("a fund symbol reached the yfinance path"))

    class _EmptySB:
        def table(self, *_a):
            return self
        def select(self, *_a):
            return self
        def eq(self, *_a):
            return self
        def order(self, *_a, **_k):
            return self
        def limit(self, *_a):
            return self
        def execute(self):
            return type("R", (), {"data": []})()

    assert tools._latest_close(_EmptySB(), 1, "MF:133035") == (None, None)
    assert tools._is_fund_symbol("MF:122639") and not tools._is_fund_symbol("TATASTEEL")


# --------------------------------------------------------------------------- BUGS M16: "equity"
def test_equity_is_a_scope_not_an_unknown_category():
    """BUGS M16 — "top 5 funds from equity" was refused as an unknown category, and the eight
    categories offered back included six that ARE equity."""
    from data_pipeline import fund_universe as fu

    for phrasing in ("equity", "equity funds", "Equity", "stock funds"):
        primary, pairs, scope = fu.resolve_scope(phrasing)
        assert primary is None and pairs, f"{phrasing!r} still resolves to nothing"
        assert "EQUITY" in scope
        # Pure equity only — a hybrid's return is not comparable on a raw ranking.
        hybrids = {c for cat in ("Balanced Advantage", "Aggressive Hybrid")
                   for c, _ in fu.CURATED_FUNDS[cat]}
        assert not ({c for c, _ in pairs} & hybrids)
    assert len(fu.EQUITY_CATEGORIES) == 6


def test_a_named_category_still_beats_a_breadth_word():
    from data_pipeline import fund_universe as fu
    primary, pairs, scope = fu.resolve_scope("small cap equity funds")
    assert primary == "Small Cap" and pairs == fu.CURATED_FUNDS["Small Cap"]


def test_genuinely_unknown_categories_are_still_refused():
    from data_pipeline import fund_universe as fu
    assert fu.resolve_scope("crypto fund") == (None, None, None)
    out = tools.suggest_funds(category="crypto fund")
    assert "error" in out and "known_categories" in out and "funds" not in out
