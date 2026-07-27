"""A company that listed after the LLM's training cutoff must not be answered from memory.

The bug, observed 2026-07-23. Asked *"How sbi funds will perform this week?"*, the model never
passed those words to a tool: it recalled "SBI -> SBIN" and answered, in full analyst detail,
about **State Bank of India** — price, MAs, MACD, sector context, all of it real and all of it
about the wrong company. Told it had the wrong one, it then declared SBI Funds a *mutual fund*
outside its coverage and refused. Both answers were wrong the same way: a claim sourced from
stale memory instead of a tool.

SBI Funds Management Ltd (SBIFUNDS) listed 21 Jul 2026 — two days before the question, and long
after the model's knowledge cutoff. `resolve.py` handles it correctly and always did; Screener's
live search returns it for "sbi funds". Nothing in the data layer failed. What failed was the
system prompt, which told the model to "resolve well-known names yourself" — so the resolver
never saw the string.

Why the existing guards could not catch it, and what now does:
  * `resolve.py`'s `_accept()` / `ambiguous_matches()` only run on text a tool RECEIVES. A guess
    substituted before the call is invisible to them.
  * The "if a tool returns no data, retry with the full name" fallback needs a FAILURE to fire.
    SBIN is a real, heavily-cached ticker, so the wrong guess returned a perfectly healthy
    payload. A guard that triggers on emptiness cannot see a confident wrong answer.
  * So the fix is a payload field that differs even when everything succeeds: `company_name`,
    stamped on every per-symbol tool result by `model._dispatch`. "SBIN" looks right; "State
    Bank of India" against a question about SBI Funds does not.

Same lesson as BUGS M1 and the LTI->MCX guard: answering about the wrong company is the worst
outcome there is, worse than "I don't know".
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

PROMPT = (Path(__file__).resolve().parent.parent
          / "orchestrator" / "system_prompt.md").read_text(encoding="utf-8")
# The prompt is hard-wrapped at ~95 cols, so a rule can be split across lines mid-sentence.
# Assert on the prose, not on where the wrapping happens to fall.
FLAT = re.sub(r"\s+", " ", PROMPT).lower()


# ------------------------------------------------- the prompt rule that caused it
def test_prompt_no_longer_tells_the_model_to_resolve_tickers_from_memory():
    """The exact instruction that produced the SBIN answer, and it must not come back.

    It read: 'Resolve well-known names yourself ("State Bank"->SBIN) and just call the tool.'
    That is an invitation to answer about whatever the model half-remembers, and it silently
    bypasses every resolution guard the repo has.
    """
    assert "Resolve well-known names yourself" not in PROMPT
    assert "exactly as the user wrote it" in FLAT
    assert "never substitute a ticker you remembered" in FLAT


def test_prompt_says_a_healthy_payload_is_not_proof_of_the_right_company():
    """The non-obvious half: the tool 'working' proves nothing when the guess is a real ticker."""
    assert "not evidence you asked about the right company" in FLAT
    assert "company_name" in PROMPT


def test_prompt_forbids_inventing_a_scope_limit():
    """Failure #2: 'SBI Funds is a mutual fund, outside what I cover' — asserted, never checked.

    An AMC/insurer/broker is itself a listed company even though its PRODUCTS are not. A refusal
    invented from memory denies the user an answer the tools could have given.
    """
    assert "un-analysable from memory" in FLAT
    assert "mutual fund" in FLAT


def test_prompt_warns_that_a_too_new_stock_is_one_it_has_never_heard_of():
    """insufficient_history and 'listed after my cutoff' are the same stocks — say so there too."""
    section = PROMPT[PROMPT.index("## Too new to call"):]
    section = section[: section.index("\n## ", 3)]
    assert "never heard of" in re.sub(r"\s+", " ", section).lower()


# ------------------------------------------------- the resolver was never the problem
@pytest.mark.net
@pytest.mark.parametrize("query", ["sbi funds", "SBI Funds Management", "SBIFUNDS"])
def test_a_two_day_old_listing_resolves_to_itself_not_to_the_famous_prefix(query):
    from data_pipeline.resolve import resolve_symbol

    assert resolve_symbol(query) == "SBIFUNDS", "must never collapse to SBIN"


@pytest.mark.net
def test_bare_sbi_is_ambiguous_and_refuses_to_guess():
    """'SBI' alone spans SBILIFE / SBIFUNDS / SBICARD / ... — the tools must ask, not pick."""
    from data_pipeline.resolve import ambiguous_matches

    cands = ambiguous_matches("SBI")
    assert cands and len(cands) >= 2
    assert "SBIFUNDS" in {c["symbol"] for c in cands}


# ------------------------------------------------- the safety net
@pytest.mark.net
@pytest.mark.db
def test_dispatch_stamps_the_company_it_actually_resolved():
    """The field that makes a mis-resolution visible even when every number is real."""
    from orchestrator.model import _dispatch

    wrong = _dispatch("get_price_history", {"symbol": "SBIN"})
    right = _dispatch("get_price_history", {"symbol": "sbi funds"})

    assert wrong["company_name"] == "State Bank of India"
    assert right["company_name"] == "SBI Funds Management Ltd"
    # The whole point: the symbols alone give the model nothing to compare against the question.
    assert wrong["company_name"] != right["company_name"]


@pytest.mark.net
@pytest.mark.db
def test_a_new_listing_gets_no_band_but_still_gets_fundamentals():
    """The honest answer to 'how will it do this week?' for a 2-session stock.

    No band (the v4 data-sufficiency gate), but fundamentals need no history — and that is the
    fallback the prompt sends the model to, so it has to actually work.
    """
    from orchestrator.model import _dispatch

    pred = _dispatch("get_prediction", {"symbol": "sbi funds", "horizon": "5d"})
    assert pred["status"] == "insufficient_history"
    assert "band" not in pred and "direction" not in pred
    assert pred["sessions"] < pred["sessions_needed"]

    fun = _dispatch("get_fundamentals", {"symbol": "sbi funds"})
    assert fun.get("error") is None
    assert fun["pe_ratio"] is not None


def test_company_name_never_resolves_over_the_network(monkeypatch):
    """It runs on EVERY tool result, so it must not add a Screener call to the request path.

    Learned the hard way while fixing this bug: a first cut resolved missing names inline, and
    the suite went red at `screener.parse_quote` — Screener rate-limited, and what broke was the
    unrelated PRICE-repair fetch sharing that host, several tools away from anything named. Names
    are filled out of band (`backfill_names`, `ingest_symbol`); the request path only reads.
    """
    from data_pipeline import resolve

    monkeypatch.setattr(resolve, "_name_from_db", lambda _s: None)
    monkeypatch.setattr(
        resolve, "_search", lambda _q: pytest.fail("company_name must not hit the network"))
    resolve._NAMES.pop("ZZZNOTASYMBOL", None)
    resolve._NAME_MISSES.discard("ZZZNOTASYMBOL")

    assert resolve.company_name("ZZZNOTASYMBOL") is None


def test_a_name_learned_after_the_first_miss_is_picked_up(monkeypatch):
    """BUGS M11: company_name was @lru_cache'd over a function that returns None on a miss, so a
    symbol asked about before its name was known stayed nameless for the life of the PROCESS —
    on the long-running server this field exists for. It is the only field that can reveal a
    mis-resolution when every other field succeeds, so losing it silently is the whole problem."""
    from data_pipeline import resolve

    monkeypatch.setattr(resolve, "_name_from_db", lambda _s: None)
    resolve._NAMES.pop("ZZZLATENAME", None)
    resolve._NAME_MISSES.discard("ZZZLATENAME")

    assert resolve.company_name("ZZZLATENAME") is None          # nothing stored yet
    resolve.remember_name("ZZZLATENAME", "Freshly Learned Ltd")  # ingest_symbol/resolve_symbol
    assert resolve.company_name("ZZZLATENAME") == "Freshly Learned Ltd"


def test_backfill_never_accepts_a_fuzzy_name_for_a_symbol(monkeypatch):
    """A wrong name on a right symbol is worse than no name — the model is told to trust it."""
    from data_pipeline import resolve

    # Screener's search is a substring match, so a query can return neighbours it does not equal.
    monkeypatch.setattr(resolve, "_search",
                        lambda _q: (("SBILIFE", "SBI Life Insurance Company Ltd"),
                                    ("SBICARD", "SBI Cards & Payment Services Ltd")))
    monkeypatch.setattr(resolve, "_persist_name", lambda *_a: None)

    assert resolve.backfill_name("SBIFUNDS") is None    # no exact slug -> store nothing


# ------------------------------------------------- un-migrated database
def test_fundamentals_upsert_survives_a_database_missing_the_value_columns(monkeypatch):
    """get_fundamentals was crashing for EVERY symbol on a DB behind on schema.sql.

    PostgREST rejects the whole upsert with PGRST204 over one unknown column, so the three
    value-screen columns (eps/borrowings/equity) took the entire tool down with them — including
    the fundamentals fallback a too-new stock depends on. Degrade to the columns that exist.
    """
    from data_pipeline import ingest_fundamentals as ing

    missing = {"eps", "borrowings", "equity"}
    written: dict = {}

    class _Tbl:
        def upsert(self, row, on_conflict=None):
            bad = missing & set(row)
            if bad:
                raise RuntimeError(
                    f"{{'message': \"Could not find the '{sorted(bad)[0]}' column of "
                    f"'fundamentals' in the schema cache\", 'code': 'PGRST204'}}")
            written.update(row)
            return _Done()

    class _Done:
        def execute(self):
            return None

    monkeypatch.setattr(ing, "get_supabase", lambda: type("C", (), {"table": lambda s, n: _Tbl()})())

    row = {"instrument_id": 1, "period": "Mar 2026", "pe_ratio": 38.8, "roe": 43.0,
           "eps": 12.0, "borrowings": 500.0, "equity": 900.0}
    dropped = ing._upsert_tolerating_missing_columns("fundamentals", row, "instrument_id,period")

    assert set(dropped) == missing
    assert written["pe_ratio"] == 38.8 and written["roe"] == 43.0   # the answer still caches


def test_an_unrelated_database_error_is_never_swallowed(monkeypatch):
    """Only PGRST204 degrades. A real failure must still surface, not silently write nothing."""
    from data_pipeline import ingest_fundamentals as ing

    class _Tbl:
        def upsert(self, row, on_conflict=None):
            raise RuntimeError("connection refused")

    monkeypatch.setattr(ing, "get_supabase", lambda: type("C", (), {"table": lambda s, n: _Tbl()})())

    with pytest.raises(RuntimeError, match="connection refused"):
        ing._upsert_tolerating_missing_columns("fundamentals", {"pe_ratio": 1.0}, "instrument_id")


# ------------------------------------------------- "and" vs "&" (BUGS H8)
def test_and_ampersand_variants_resolve(monkeypatch):
    """Screener's search is a literal substring match and returns ZERO hits for "Larsen and
    Toubro" — the company is registered as *Larsen & Toubro Ltd*. With no variant to fall back on,
    every tool answered "no data" for India's largest engineering conglomerate asked by the name
    people actually say, and neither documented recovery could help: the retry-with-the-full-name
    hint was already satisfied, and the prompt rightly forbids the model substituting LT from
    memory.

    Simulated rather than live, so the rule is pinned without depending on Screener's index.
    """
    from data_pipeline import resolve

    def _fake_search(query):
        return (("LT", "Larsen & Toubro Ltd"),) if "&" in query else ()

    monkeypatch.setattr(resolve, "_search", _fake_search)
    monkeypatch.setattr(resolve, "_has_cached_prices", lambda _s: False)
    resolve.resolve_symbol.cache_clear()

    assert resolve.resolve_symbol("Larsen and Toubro") == "LT"
    resolve.resolve_symbol.cache_clear()
    assert resolve.resolve_symbol("Larsen & Toubro") == "LT"


def test_the_variant_retry_does_not_weaken_the_wrong_company_guard(monkeypatch):
    """The retry must not become a second chance for fuzzy noise: _accept() still has to approve
    whatever the variant drags back. "LTI" -> MCX is the canonical case (CLAUDE.md)."""
    from data_pipeline import resolve

    monkeypatch.setattr(resolve, "_search",
                        lambda _q: (("MCX", "Multi Commodity Exchange of India Ltd"),))
    monkeypatch.setattr(resolve, "_has_cached_prices", lambda _s: False)
    monkeypatch.setattr(resolve, "_page_mentions", lambda *_a: False)
    resolve.resolve_symbol.cache_clear()

    assert resolve.resolve_symbol("LTI and something") != "MCX"
