"""Conversation titles — the sidebar's "Recent" list.

The bug this guards: the title was the first user message truncated to 40 chars, so four different
chats all read "What should i do to …" and none of them said what they were about. A title has to
be a SUMMARY (subject + intent), not a prefix.

The security-shaped guarantee here is the same one as BUGS M1 and memory.py: symbols in a title
come from an ALLOWLIST. A capitalised word is not a stock, and a chat titled after a company the
user never asked about points them at the wrong stock — which CLAUDE.md calls the worst outcome
there is.
"""

from __future__ import annotations

import pytest

from db.chats import TITLE_MAX
from orchestrator import titles


@pytest.fixture(autouse=True)
def allowlist(monkeypatch):
    """Pin the symbol allowlist so these tests don't depend on the CSV or the live DB."""
    monkeypatch.setattr(titles, "known_symbols", lambda: frozenset(
        {"INFY", "TCS", "TATAMOTORS", "TATASTEEL", "JSWSTEEL", "HCLTECH"}))


# --------------------------------------------------------------- the reported bug
def test_identical_looking_questions_get_distinct_topical_titles():
    """The sidebar in the bug report: four rows, all reading "What should i do to …"."""
    a = titles.make_title("What should i do to my 50 INFY shares?", ["get_prediction"])
    b = titles.make_title("What should i do to buy TATASTEEL now?", ["get_fundamentals"])

    assert a != b
    assert "INFY" in a and "TATASTEEL" in b
    assert not a.startswith("What should i do")     # a summary, not a prefix


def test_a_title_names_the_stock_and_the_question():
    assert titles.make_title("latest news on infy", ["search_news"],
                             "INFY: three recent headlines...") == "INFY news"
    assert titles.make_title("will TCS go up?", ["get_prediction"]) == "TCS outlook"
    assert titles.make_title("How has TATAMOTORS performed this year?",
                             ["get_price_history", "get_prediction"]) == "TATAMOTORS performance"


def test_how_good_is_advice_only_when_it_is_about_owning_the_stock():
    """"How good is X as a buy?" is advice. "How good is X's ROE?" is a valuation question."""
    assert titles.make_title("How good is jsw steel as a long term buy?", ["get_fundamentals"],
                             "JSWSTEEL trades at a P/E of 9.8...") == "JSWSTEEL: buy or wait?"
    assert titles.make_title("how good is INFY's ROE?", ["get_fundamentals"]) == "INFY valuation"


def test_a_lowercase_company_name_is_not_guessed_at_from_the_question_alone():
    """Only an UPPERCASE token is taken as a ticker from the user's own words.

    Accepting lowercase words against the ticker list would title "any good idea?" after IDEA
    (Vodafone Idea) — BUGS M1 in a new costume. The answer is the canonical source, so the
    settle-pass (which always has one) recovers the symbol; the provisional title just stays
    generic for the second it exists.
    """
    provisional = titles.make_title("latest news on infy", ["search_news"])
    settled = titles.make_title("latest news on infy", ["search_news"], "INFY: headlines...")

    assert provisional == "Market news"      # honest and generic, never a guessed company
    assert settled == "INFY news"


def test_a_company_spelled_out_in_lowercase_is_still_recognised():
    """"tata motors" is the user's own words — the safest source there is. Matched on the allowlist."""
    title = titles.make_title("how has tata motors performed recently?",
                              ["get_price_history", "get_prediction"])

    assert title == "TATAMOTORS performance"


def test_a_pronoun_question_is_titled_from_what_the_tools_fetched():
    """"what should i do with these?" names nothing. Only the trace knows the chat is about INFY."""
    title = titles.make_title("what should i do with these?", ["get_prediction"],
                              answer="It is up 4% this month.", symbols=["INFY"])

    assert title == "INFY: sell or hold?"


def test_the_symbol_the_tools_fetched_beats_anything_read_out_of_prose():
    """model.py records the RESOLVED symbol on the trace. It is ground truth; nothing outranks it."""
    title = titles.make_title("is it a good buy?", ["get_fundamentals"],
                              answer="Against TCS, it looks cheaper...", symbols=["INFY"])

    assert title == "INFY: buy or wait?"


def test_a_peer_named_in_the_answer_never_becomes_the_subject():
    """The real bug, found by dry-running the backfill over saved chats.

    Asked "is this a good time to buy hcl tech?", the answer wrote "HCL Tech" (spaced, so there is
    no ticker in it to find) and named TCS once as a peer — and the chat came out titled
    "TCS: buy or wait?". Titling a chat after a company the user never asked about is the worst
    outcome there is (CLAUDE.md); a generic title is strictly better than a confident wrong one.
    """
    answer = "HCL Tech trades at a P/E of 24. Against TCS it looks cheaper. TCS earns more."
    title = titles.make_title("is this good time to buy hcl tech?", ["get_fundamentals"], answer)

    assert "TCS" not in title
    assert title.startswith("HCLTECH")     # the user's own words named it, so we can still title it


def test_an_unanchored_peer_leaves_the_chat_generically_titled(monkeypatch):
    """And if the company the user named isn't in the allowlist at all, we say nothing about it."""
    monkeypatch.setattr(titles, "known_symbols", lambda: frozenset({"TCS"}))   # no HCLTECH here

    title = titles.make_title("is this good time to buy hcl tech?", ["get_fundamentals"],
                              "HCL Tech trades at a P/E of 24. Against TCS it looks cheaper.")

    assert "TCS" not in title              # never the wrong company...
    assert title == "Is this good time to buy hcl tech?"   # ...just the user's own question back


def test_a_market_screen_is_never_titled_after_one_of_its_picks():
    """"Which stocks should I check?" ran get_prediction on ABB and got titled "ABB: buy or wait?"."""
    title = titles.make_title("Which stocks should i check for long term?",
                              ["scan_market", "get_prediction"],
                              "ABB looks strong, alongside four others...", symbols=["ABB"])

    assert "ABB" not in title
    assert title == "Long-term stock ideas"


def test_a_forward_looking_question_is_an_outlook_not_a_vague_analysis():
    assert titles.make_title("How good tata motors will perform this week?",
                             ["get_prediction", "get_fundamentals"],
                             symbols=["TATAMOTORS"]) == "TATAMOTORS outlook"


def test_holding_versus_buying_is_a_different_question():
    held = titles.make_title("i own 50 shares of INFY at 1400, should i sell?", ["get_prediction"])
    new = titles.make_title("should i buy INFY now?", ["get_prediction"])

    assert held == "INFY: sell or hold?"
    assert new == "INFY: buy or wait?"


# --------------------------------------------------------------- questions with no company
def test_portfolio_and_discovery_questions_are_titled_by_topic():
    assert titles.make_title("how diversified is my portfolio?",
                             ["get_portfolio_overview"]) == "Portfolio diversification"
    assert titles.make_title("which stocks look strong right now?",
                             ["scan_market"]) == "Stocks to watch"
    assert titles.make_title("today's top gainers", ["scan_market"]) == "Today's top movers"


def test_a_plain_question_falls_back_to_a_tidied_version_of_itself():
    """No company, no recognised intent — still better than a raw truncation."""
    assert (titles.make_title("Can you explain what a stop loss is?")
            == "Explain what a stop loss is?")     # the filler opener goes, the question stays


# --------------------------------------------------------------- invariants
def test_a_capitalised_word_is_never_mistaken_for_a_stock():
    """BUGS M1: a denylist over capitalised words minted a stock called "BUY".

    The title may still quote the user's words back (the fallback echoes the question) — what it
    must never do is treat one of them as the SUBJECT and title the chat after a company that
    doesn't exist.
    """
    title = titles.make_title("Should I BUY or SELL in this MARKET?", [])

    for invented in ("BUY", "SELL", "MARKET"):
        assert not title.startswith(invented)      # never "BUY: buy or wait?"


def test_an_indicator_is_never_the_subject(monkeypatch):
    """Questions and answers are full of RSI/ROE/MACD. If one is also a real ticker, it must lose."""
    monkeypatch.setattr(titles, "known_symbols", lambda: frozenset({"RSI", "INFY"}))

    assert titles.make_title("what is RSI saying about INFY?", ["get_prediction"]) == "INFY outlook"


def test_a_title_always_fits_the_sidebar_and_is_never_empty():
    long_q = "please tell me " + "everything about the indian stock market " * 5
    title = titles.make_title(long_q)

    assert 0 < len(title) <= TITLE_MAX + 1        # +1: the ellipsis
    assert not title.endswith(" ")
    assert titles.make_title("") == "New chat"
    assert titles.make_title("   ") == "New chat"


def test_titling_never_raises_and_never_breaks_an_answer():
    """A title is cosmetic. Whatever goes wrong, the caller still gets a usable string."""
    assert titles.make_title(None) == "New chat"                     # type: ignore[arg-type]
    assert titles.make_title("hi", None, None)


# --------------------------------------------------------------- the /ask wiring
def _signed_in_client(monkeypatch, renames: list):
    """A TestClient with a real signed session, and the chat/model layer stubbed out."""
    import base64
    import json

    import itsdangerous
    from fastapi.testclient import TestClient

    from backend import auth, main

    monkeypatch.setattr(main.chats, "create_conversation", lambda *a, **k: "conv-1")
    monkeypatch.setattr(main.chats, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(main.chats, "owns_conversation", lambda *a, **k: True)
    monkeypatch.setattr(main.chats, "rename_conversation",
                        lambda cid, title: renames.append((cid, title)))
    monkeypatch.setattr(main.portfolio, "build_memory_block", lambda *a, **k: None)
    monkeypatch.setattr(main, "log_interaction", lambda *a, **k: 1)
    monkeypatch.setattr(main, "ask_traced", lambda *a, **k: {
        "answer": "It trades at ₹142, with RSI(14) at 28.4.",
        "tools_called": ["get_prediction"], "plan": [], "audit": None,
        "trace": {"symbols": ["TATASTEEL"]}})   # what the tools actually resolved and fetched

    payload = base64.b64encode(
        json.dumps({"user": {"email": "u@example.com", "name": "u"}}).encode())
    client = TestClient(main.app)
    client.cookies.set("session",
                       itsdangerous.TimestampSigner(auth.session_secret()).sign(payload).decode())
    return client


def test_a_new_chat_is_titled_from_the_answer_the_model_actually_gave(monkeypatch):
    """The user's words never name the company; the answer does. The sidebar must show the latter."""
    renames: list = []
    client = _signed_in_client(monkeypatch, renames)

    body = client.post("/ask", json={"message": "what should i do with these?"}).json()

    assert body["title"] == "TATASTEEL: sell or hold?"     # not "what should i do with these?"
    assert renames == [("conv-1", "TATASTEEL: sell or hold?")]


def test_an_existing_chat_is_never_renamed_under_the_user(monkeypatch):
    """Turn 5 of a chat must not rewrite the title — least of all one the user set themselves."""
    renames: list = []
    client = _signed_in_client(monkeypatch, renames)

    body = client.post("/ask", json={"message": "and its P/E?",
                                     "conversation_id": "conv-1"}).json()

    assert body["title"] is None
    assert renames == []
