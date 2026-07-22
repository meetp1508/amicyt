"""master-plan-v4 P0 — session memory.

Two guarantees:
  1. A long conversation is CONDENSED, not silently truncated. Before this, history was cut to the
     last 10 messages and the rest dropped, so 20 turns in "what about its fundamentals?" no longer
     knew what "its" was.
  2. Every turn is tagged with a session_id in interaction_log, so a session survives the Render
     free-tier cold start that wipes in-memory history.
"""

from __future__ import annotations

import pytest

from conftest import FakeSupabase
from orchestrator import memory, model


@pytest.fixture
def allowlist(monkeypatch):
    """Pin the symbol allowlist so these tests don't depend on the CSV or the live DB."""
    monkeypatch.setattr(memory, "known_symbols",
                        lambda: frozenset({"INFY", "TATASTEEL", "TCS"}))


# --------------------------------------------------------------------- condensation
def test_condense_remembers_the_stock_and_what_the_user_said(allowlist):
    """The two things most costly to forget: which stock, and the user's own position in it."""
    recap = memory.condense([
        {"role": "user", "content": "should i buy tata steel?"},
        {"role": "assistant", "content": "TATASTEEL trades at ₹142 with a P/E of 9.8..."},
        {"role": "user", "content": "i hold 50 shares at ₹120, planning to retire on it"},
        {"role": "assistant", "content": "Holding 50 at ₹120 puts you comfortably in profit."},
    ])

    assert recap is not None
    assert "TATASTEEL" in recap
    assert "50" in recap and "120" in recap          # the cost basis survived
    assert "long-term" in recap                       # "retire" → long horizon
    assert "NOT a data source" in recap               # never becomes a source of quotable numbers


def test_condense_does_not_invent_tickers(allowlist):
    """BUGS M1's lesson, applied to memory: capitalised words are not symbols.

    A denylist over `[A-Z]{2,}` can't win — the space of shouted English words is unbounded. If
    this regresses, a chat about nothing produces a recap claiming stocks were discussed, and the
    analyst answers about a company called BUY.
    """
    recap = memory.condense([
        {"role": "user", "content": "Should I BUY NOW or WAIT? What does RSI mean?"},
        {"role": "assistant", "content": "RSI is the RSI indicator; MACD and ROE are others."},
    ])
    assert recap is None or "Stocks already discussed" not in recap


def test_condense_is_empty_when_there_is_nothing_to_recap(allowlist):
    assert memory.condense([]) is None
    assert memory.condense([{"role": "user", "content": "hello"}]) is None


def test_later_turns_win_when_the_user_revises_themselves(allowlist):
    """A person who changes their mind has changed their mind."""
    recap = memory.condense([
        {"role": "user", "content": "thinking of a quick intraday trade on INFY"},
        {"role": "user", "content": "actually i want to buy and hold this for 10 years"},
    ])
    assert "long-term" in recap
    assert "short-term" not in recap


# --------------------------------------------------------------------- history plumbing
def _turns(n: int) -> list[dict]:
    """n messages, alternating roles, with the subject named only in the FIRST one."""
    out = [{"role": "user", "content": "what do you think of INFY?"}]
    for i in range(1, n):
        out.append({"role": "assistant" if i % 2 else "user", "content": f"filler turn {i}"})
    return out


def test_a_long_history_is_condensed_not_dropped(allowlist):
    """The P0 bug: turn 1 named the stock, turn 30 says "it" — the name must survive."""
    contents = model._history_to_contents(_turns(30))

    # last 10 verbatim + exactly one recap turn in front
    assert len(contents) == model.MAX_HISTORY_MESSAGES + 1
    recap = contents[0].parts[0].text
    assert "INFY" in recap, "the stock from turn 1 was dropped — this is the P0 bug"
    assert contents[0].role == "user"

    # ...and the verbatim tail is untouched and correctly role-mapped
    assert contents[-1].parts[0].text == "filler turn 29"
    assert contents[-1].role == "model"       # 29 is odd => assistant => 'model'


def test_a_short_history_is_passed_through_verbatim(allowlist):
    """No recap turn when nothing was dropped — the common case must not grow a preamble."""
    contents = model._history_to_contents(_turns(4))
    assert len(contents) == 4
    assert all("Recap of earlier turns" not in c.parts[0].text for c in contents)


# --------------------------------------------------------------------- session_id logging
class _NoSessionColumn(FakeSupabase):
    """A database that predates the v4 migration: it rejects any insert naming session_id."""

    def table(self, name):
        real = super().table(name)
        insert = real.insert

        def guarded(row):
            if "session_id" in row:
                raise RuntimeError('column "session_id" of relation "interaction_log" does not exist')
            return insert(row)

        real.insert = guarded
        return real


def test_session_id_is_persisted(monkeypatch, fake_supabase):
    from db import client
    monkeypatch.setattr(client, "_log_client", lambda: fake_supabase)

    iid = client.log_interaction("is INFY a buy?", tools_called=["get_prediction"],
                                 session_id="sess-abc")

    row = fake_supabase.store["interaction_log"][0]
    assert iid is not None
    assert row["session_id"] == "sess-abc"


def test_logging_still_works_on_a_database_without_the_column(monkeypatch):
    """Never lose the row — and with it the interaction_id that 👍/👎 needs — over a new column."""
    fake = _NoSessionColumn()
    from db import client
    monkeypatch.setattr(client, "_log_client", lambda: fake)

    iid = client.log_interaction("is INFY a buy?", session_id="sess-abc")

    assert iid is not None, "an un-migrated database must still log the interaction"
    assert "session_id" not in fake.store["interaction_log"][0]
