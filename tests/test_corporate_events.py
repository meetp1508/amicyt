"""master-plan-v4 Feature 2 — earnings / corporate-action awareness.

The rule being enforced: the system never silently predicts THROUGH an earnings date. A 5-day
view published three days before results is a materially different claim from one published in a
quiet week.

Two design decisions get pinned here:
  * The flag window is IMMINENCE, not "inside the horizon". A 6-month horizon always contains two
    earnings dates, so flagging everything inside it would fire on every 6m answer ever and the
    warning would become wallpaper.
  * Yahoo's earnings date is a CONSENSUS EXPECTATION, not an exchange filing, so it is stored as
    an estimate and must be phrased "expected around" — CLAUDE.md forbids asserting a
    corporate-action date we can't stand behind.
"""

from __future__ import annotations

import datetime as dt

import pytest

from data_pipeline import ingest_events
from orchestrator import tools


# --------------------------------------------------------------------- parsing yfinance
def test_the_calendar_is_parsed_into_events(monkeypatch):
    calendar = {
        "Earnings Date": [dt.date(2026, 7, 23)],
        "Ex-Dividend Date": dt.date(2026, 6, 10),
        "Earnings High": 19.9,                       # noise we must ignore
    }
    monkeypatch.setattr("yfinance.Ticker", lambda t: type("T", (), {"calendar": calendar})())

    events = {e["event_type"]: e for e in ingest_events.fetch_events("INFY")}

    assert events["earnings"]["event_date"] == dt.date(2026, 7, 23)
    assert events["earnings"]["is_estimate"] is True, "Yahoo's earnings date is a forecast"
    assert events["dividend"]["event_date"] == dt.date(2026, 6, 10)
    assert events["dividend"]["is_estimate"] is False, "an ex-dividend date is declared, not guessed"


def test_an_unconfirmed_earnings_window_is_an_estimate(monkeypatch):
    """Yahoo returns TWO dates when it means "somewhere in here" — take the conservative end."""
    calendar = {"Earnings Date": [dt.date(2026, 7, 20), dt.date(2026, 7, 25)]}
    monkeypatch.setattr("yfinance.Ticker", lambda t: type("T", (), {"calendar": calendar})())

    events = ingest_events.fetch_events("INFY")

    assert len(events) == 1
    assert events[0]["event_date"] == dt.date(2026, 7, 25)
    assert events[0]["is_estimate"] is True


def test_a_missing_calendar_is_not_a_crash(monkeypatch):
    """Events decorate a prediction — they must never be able to take one down."""
    monkeypatch.setattr("yfinance.Ticker",
                        lambda t: (_ for _ in ()).throw(RuntimeError("yfinance is down")))
    assert ingest_events.fetch_events("INFY") == []

    monkeypatch.setattr(ingest_events, "get_instrument_id",
                        lambda s: (_ for _ in ()).throw(RuntimeError("db down")))
    assert ingest_events.upcoming_events("INFY", 21) == []


# --------------------------------------------------------------------- the flag window
def test_the_window_is_imminence_not_the_whole_horizon():
    """If this becomes "inside the horizon", every 6m answer flags earnings and the warning dies."""
    assert tools._EVENT_WINDOW_DAYS["5d"] == 7      # the whole (calendar) week the view covers
    assert tools._EVENT_WINDOW_DAYS["6m"] == 21     # NOT ~182 days
    assert tools._EVENT_WINDOW_DAYS["6m"] < 182


@pytest.mark.parametrize("horizon,expected_window", [("5d", 7), ("6m", 21)])
def test_get_prediction_flags_an_imminent_event(monkeypatch, horizon, expected_window):
    seen = {}

    def _upcoming(symbol, within_days):
        seen["within_days"] = within_days
        return [{"type": "earnings", "date": "2026-07-23", "days_away": 11,
                 "is_estimate": True, "source": "yfinance"}]

    monkeypatch.setattr("data_pipeline.ingest_events.upcoming_events", _upcoming)
    monkeypatch.setattr("prediction_engine.infer.predict",
                        lambda s, horizon="6m": {"symbol": s, "band": "Likely"})
    monkeypatch.setattr(tools, "resolve_symbol", lambda s: s)
    monkeypatch.setattr(tools, "_blocked", lambda raw, sym: None)

    out = tools.get_prediction("INFY", horizon=horizon)

    assert seen["within_days"] == expected_window
    assert out["upcoming_events"][0]["type"] == "earnings"
    assert "expected around" in out["events_note"]      # never "will report on"
    assert out["band"] == "Likely"                      # the event does NOT move the band


def test_a_quiet_week_carries_no_event_block(monkeypatch):
    """No block ⇒ the prompt forbids mentioning earnings at all. Silence must stay silent."""
    monkeypatch.setattr("data_pipeline.ingest_events.upcoming_events", lambda s, d: [])
    monkeypatch.setattr("prediction_engine.infer.predict",
                        lambda s, horizon="6m": {"symbol": s, "band": "Likely"})
    monkeypatch.setattr(tools, "resolve_symbol", lambda s: s)
    monkeypatch.setattr(tools, "_blocked", lambda raw, sym: None)

    out = tools.get_prediction("INFY", horizon="6m")

    assert "upcoming_events" not in out
    assert "events_note" not in out


def test_a_dead_symbol_is_not_decorated_with_events(monkeypatch):
    """A retired/ambiguous ticker short-circuits before we ever look for its earnings."""
    monkeypatch.setattr(tools, "resolve_symbol", lambda s: s)
    monkeypatch.setattr(tools, "_blocked",
                        lambda raw, sym: {"error": "retired", "successors": ["TMPV", "TMCV"]})

    out = tools.get_prediction("TATAMOTORS")

    assert out["successors"] == ["TMPV", "TMCV"]
    assert "upcoming_events" not in out


# ------------------------------------------- the two paths that ALSO predict (v4 follow-up)
#
# `get_prediction` honoured "never silently predict through an earnings date" from the start. The
# other two paths that publish a band never did — and nobody noticed, because the rule was only
# ever enforced where it was first written. `grep -rn ingest_events` used to hit exactly one caller.
#
#   * the nightly ALERT MONITOR mails "INFY is in a downtrend" — possibly the evening before INFY
#     reports, which is the moment a technical read is worth least and most likely to be acted on;
#   * the nightly SCAN publishes a band for every row it returns.
#
# A rule enforced in one of three places is not a rule, it's a coincidence.
def _scan_row() -> dict:
    """A market_scan row that trips the strongest bearish alert."""
    return {"symbol": "INFY", "price": 1400.0, "ma_50": 1500.0, "ma_200": 1600.0,
            "rsi_14": 35.0, "macd_state": "bearish",
            "above_ma_50": False, "above_ma_200": False}


def test_an_alert_on_a_stock_about_to_report_says_so():
    from data_pipeline import monitor

    events = [{"type": "earnings", "date": "2026-07-16", "days_away": 2,
               "is_estimate": True, "source": "yfinance"}]
    (kind, message), = monitor.evaluate(_scan_row(), events)

    assert kind == "downtrend"
    assert "results are expected around 2026-07-16" in message
    assert "in 2 days" in message
    # An ESTIMATE, never asserted — Yahoo's date is a consensus expectation, not a filing.
    assert "estimated date" in message
    assert "will report on" not in message


def test_a_quiet_calendar_leaves_the_alert_text_byte_identical():
    """The v4 addition must be invisible for the overwhelmingly common case, or it is a regression
    dressed as a feature. Every existing caller passes no events at all."""
    from data_pipeline import monitor

    row = _scan_row()
    assert monitor.evaluate(row, []) == monitor.evaluate(row)
    assert monitor.evaluate(row, None) == monitor.evaluate(row)
    (_, message), = monitor.evaluate(row)
    assert "expected around" not in message


def test_an_ex_dividend_date_is_stated_plainly_not_hedged():
    """is_estimate=false: an ex-dividend date is only published once DECLARED, so it can be stated."""
    from data_pipeline import monitor

    events = [{"type": "dividend", "date": "2026-07-15", "days_away": 1,
               "is_estimate": False, "source": "yfinance"}]
    (_, message), = monitor.evaluate(_scan_row(), events)

    assert "ex-dividend date falls on 2026-07-15" in message
    assert "tomorrow" in message
    assert "expected around" not in message


def test_the_scan_flags_an_imminent_event_from_CACHE_without_a_live_fetch(monkeypatch):
    """scan_market is cache-only by design. Fetching a calendar for each of ~25 rows in the chat
    path would put 25 live round-trips into the one tool whose whole purpose is to be fast."""
    today = dt.date.today()
    soon = (today + dt.timedelta(days=3)).isoformat()

    class _FakeTable:
        def __init__(self, rows): self._rows = rows
        def select(self, *a, **k): return self
        def in_(self, *a, **k): return self
        def gte(self, *a, **k): return self
        def lte(self, *a, **k): return self
        def order(self, *a, **k): return self
        def execute(self): return type("R", (), {"data": self._rows})()

    events = [{"instrument_id": 1, "event_type": "earnings",
               "event_date": soon, "is_estimate": True}]
    monkeypatch.setattr(tools, "get_supabase",
                        lambda: type("SB", (), {"table": lambda self, _: _FakeTable(events)})())

    rows = [{"instrument_id": 1, "symbol": "INFY"}, {"instrument_id": 2, "symbol": "TCS"}]
    covered = tools._attach_earnings_soon(rows)

    assert rows[0]["earnings_soon"] == {"type": "earnings", "date": soon,
                                        "days_away": 3, "is_estimate": True}
    assert "earnings_soon" not in rows[1], "TCS has nothing in the window"
    assert covered == 1
    # instrument_id is internal plumbing — it must never reach the model.
    assert all("instrument_id" not in r for r in rows)


def test_a_missing_flag_never_means_the_calendar_is_clear():
    """The subtle honesty bug this feature could have introduced.

    The calendar is cached only for symbols someone already asked about, so an absent
    `earnings_soon` means NOT CHECKED, not NOTHING DUE. Show a model a mix of flagged and unflagged
    rows and it will draw the obvious, wrong inference — "the others have nothing coming up" — which
    is a fabricated claim about a corporate action, the exact thing CLAUDE.md forbids. Partial data
    is fine; partial data presented as complete is not.
    """
    from pathlib import Path

    prompt = (Path(tools.__file__).parent / "system_prompt.md").read_text()
    rule = prompt.split("## Never predict silently")[1].split("\n## ")[0]

    assert "scan_market" in rule, \
        "the earnings rule must name scan_market, or it only ever bound get_prediction"
    assert "not checked" in rule and "nothing coming up" in rule, \
        "the prompt must say an absent earnings_soon is UNKNOWN, not a clear calendar"

    # And the payload itself has to carry the caveat — the prompt is a rule, events_note is the
    # evidence at the point of use. A model that ignores one should still trip over the other.
    from orchestrator.tools import scan_market  # noqa: F401
    import inspect
    src = inspect.getsource(tools)
    assert "events_note" in src and "means 'not known', not 'nothing due'" in src


def test_the_scan_survives_a_dead_events_table(monkeypatch):
    """Events decorate a scan. They must never take one down."""
    def _boom():
        raise RuntimeError("corporate_events is gone")

    monkeypatch.setattr(tools, "get_supabase", _boom)
    rows = [{"instrument_id": 1, "symbol": "INFY"}]

    assert tools._attach_earnings_soon(rows) == 0
    assert "earnings_soon" not in rows[0]
    assert "instrument_id" not in rows[0]
