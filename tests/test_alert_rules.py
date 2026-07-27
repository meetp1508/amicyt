"""master-plan-v6 §3 — user-defined alert rules.

Two objects, kept deliberately separate: `alerts` is the notification FEED the monitor generates,
`alert_rules` is the CONDITIONS a user authors. These tests guard the seam between them and the
handful of ways a rule could misbehave:

  * a malformed rule must be refused at creation, not discovered dead at evaluation;
  * a rule fires on the right side of its boundary and NOT the wrong one;
  * a fired rule doesn't re-alert the same day (alerts' unique constraint + the id in `kind`);
  * one user's rule can never read another user's data;
  * no rule type consults a prediction band / direction / rank_score (hard-rule #3).

evaluate_rule is pure given its inputs, so the fire/no-fire matrix is tested with no DB at all;
the DB-scoping and rule-3 tests use the in-memory fake_supabase.
"""

from __future__ import annotations

import pytest

from data_pipeline import monitor
from db import alert_rules


def _rule(rule_type, condition, symbol="RELIANCE", state=None, rid=1):
    return {"id": rid, "rule_type": rule_type, "condition": condition,
            "symbol": symbol, "state": state}


# --------------------------------------------------------------------------- validation at the door
@pytest.mark.parametrize("rule_type,symbol,condition", [
    ("price_cross", "RELIANCE", {"direction": "above", "level": 3000}),
    ("rsi_threshold", "INFY", {"direction": "below", "level": 30}),
    ("volume_anomaly", "INFY", {"ratio": 2}),
    ("value_screen_change", "TCS", {}),
    ("portfolio_concentration", None, {"metric": "hhi", "level": 3000}),
])
def test_well_formed_rules_validate(rule_type, symbol, condition):
    alert_rules._validate(rule_type, symbol, condition)   # must not raise


@pytest.mark.parametrize("rule_type,symbol,condition,why", [
    ("bogus", "INFY", {}, "unknown type"),
    ("price_cross", "INFY", {"level": 3000}, "missing direction"),
    ("price_cross", "INFY", {"direction": "sideways", "level": 3000}, "bad direction"),
    ("price_cross", "INFY", {"direction": "above"}, "missing level"),
    ("rsi_threshold", "INFY", {"direction": "above", "level": 150}, "RSI out of 0-100"),
    ("volume_anomaly", "INFY", {"ratio": 0.5}, "ratio below 1"),
    ("price_cross", None, {"direction": "above", "level": 3000}, "per-stock rule needs a symbol"),
    ("portfolio_concentration", "INFY", {"metric": "hhi", "level": 3000}, "portfolio rule takes no symbol"),
    ("portfolio_concentration", None, {"metric": "sharpe", "level": 1}, "unknown metric"),
])
def test_malformed_rules_are_refused(rule_type, symbol, condition, why):
    with pytest.raises(alert_rules.InvalidRule):
        alert_rules._validate(rule_type, symbol, condition)


# --------------------------------------------------------------------------- the fire/no-fire matrix
# NOTE (BUGS M9): these rules observe a CROSSING, so every case below carries the baseline the
# previous check recorded. A rule with no baseline arms itself and fires nothing — see
# test_price_cross_arms_before_it_can_fire.
def test_price_cross_fires_on_the_right_side_only():
    above = _rule("price_cross", {"direction": "above", "level": 3000}, state={"last_price": 2900})
    assert monitor.evaluate_rule(above, scan_row={"price": 3100})[0] is not None
    assert monitor.evaluate_rule(above, scan_row={"price": 2999})[0] is None
    below = _rule("price_cross", {"direction": "below", "level": 2500}, state={"last_price": 2600})
    assert monitor.evaluate_rule(below, scan_row={"price": 2400})[0] is not None
    assert monitor.evaluate_rule(below, scan_row={"price": 2600})[0] is None


def test_a_boundary_touch_counts_as_crossed():
    """>= / <=, not strict: a price arriving exactly on the level has reached it."""
    r = _rule("price_cross", {"direction": "above", "level": 3000}, state={"last_price": 2900})
    assert monitor.evaluate_rule(r, scan_row={"price": 3000})[0] is not None


def test_price_cross_arms_before_it_can_fire():
    """A level ALREADY met when the rule is written is not a crossing.

    Without a baseline this was a bare comparison, so "tell me if RELIANCE goes above ₹100" fired
    on the first nightly run with the stock at ₹2,900 and announced the level had been "reached".
    The first sighting must record where the price sits and say nothing.
    """
    r = _rule("price_cross", {"direction": "above", "level": 100}, state=None)
    msg, new_state = monitor.evaluate_rule(r, scan_row={"price": 2900})
    assert msg is None, "a rule created while already across its level must not fire"
    assert new_state == {"last_price": 2900}, "it must arm itself instead"

    # Still armed above the level next night — nothing changed, so still nothing to say.
    armed = _rule("price_cross", {"direction": "above", "level": 100},
                  state={"last_price": 2900})
    assert monitor.evaluate_rule(armed, scan_row={"price": 3000})[0] is None
    # And it fires only on a genuine transition back across the level.
    recrossed = _rule("price_cross", {"direction": "above", "level": 100},
                      state={"last_price": 90})
    assert monitor.evaluate_rule(recrossed, scan_row={"price": 105})[0] is not None


def test_rsi_threshold_fires_and_labels_the_zone():
    over = _rule("rsi_threshold", {"direction": "above", "level": 70}, state={"last_rsi": 65})
    msg, _ = monitor.evaluate_rule(over, scan_row={"rsi_14": 72})
    assert "overbought" in msg
    assert monitor.evaluate_rule(over, scan_row={"rsi_14": 68})[0] is None
    # Same arming discipline as price_cross.
    fresh = _rule("rsi_threshold", {"direction": "above", "level": 70}, state=None)
    assert monitor.evaluate_rule(fresh, scan_row={"rsi_14": 80})[0] is None


def test_a_stale_scan_row_is_not_the_present(monkeypatch):
    """Every crossing message says "is now", so the row behind it has to be recent. A symbol that
    dropped out of the nightly scan must produce NO alert, not one quoting a week-old close."""
    import datetime as dt

    def _rows(days_old):
        d = (dt.date.today() - dt.timedelta(days=days_old)).isoformat()
        return [{"symbol": "RELIANCE", "horizon": "6m", "price": 3100, "as_of_date": d}]

    monkeypatch.setattr(monitor, "get_supabase",
                        lambda: _FakeScan(_rows(1)))
    assert monitor._latest_scan_row("RELIANCE") is not None, "yesterday's scan is current enough"
    monkeypatch.setattr(monitor, "get_supabase",
                        lambda: _FakeScan(_rows(monitor.MAX_SCAN_AGE_DAYS + 3)))
    assert monitor._latest_scan_row("RELIANCE") is None, "a stale row must not speak for 'now'"


class _FakeScan:
    """Minimal stand-in for the PostgREST builder chain _latest_scan_row uses."""

    def __init__(self, rows):
        self._rows = rows

    def table(self, _n): return self
    def select(self, *_a, **_k): return self
    def eq(self, *_a): return self
    def order(self, *_a, **_k): return self
    def limit(self, *_a): return self

    def execute(self):
        return type("R", (), {"data": self._rows})()


def test_volume_anomaly_needs_the_ratio_and_the_data():
    r = _rule("volume_anomaly", {"ratio": 2})
    assert monitor.evaluate_rule(r, scan_row={"volume_ratio": 2.5}) is not None
    assert monitor.evaluate_rule(r, scan_row={"volume_ratio": 1.4}) is None
    # An un-migrated DB / too-new symbol has no ratio — must be silent, never a crash or false fire.
    assert monitor.evaluate_rule(r, scan_row={"volume_ratio": None}) is None
    assert monitor.evaluate_rule(r, scan_row={}) is None


def test_value_screen_change_records_a_baseline_before_it_ever_fires():
    """First sighting has nothing to diff against — it must store state, not alert."""
    r = _rule("value_screen_change", {}, state=None)
    msg, new_state = monitor.evaluate_rule(r, scan_row=None,
                                           value_score={"passed": 3, "evaluated": 6})
    assert msg is None and new_state == {"last_passed": 3}


def test_value_screen_change_fires_only_on_a_change():
    changed = _rule("value_screen_change", {}, state={"last_passed": 2})
    msg, new_state = monitor.evaluate_rule(changed, scan_row=None,
                                           value_score={"passed": 4, "evaluated": 6})
    assert msg is not None and "improved" in msg and new_state == {"last_passed": 4}

    same = _rule("value_screen_change", {}, state={"last_passed": 4})
    msg2, _ = monitor.evaluate_rule(same, scan_row=None,
                                    value_score={"passed": 4, "evaluated": 6})
    assert msg2 is None


def test_portfolio_concentration_reads_the_overview_not_a_symbol():
    ov = {"concentration": {"hhi": 3200, "top_holding": "INFY", "top_holding_pct": 35}}
    hhi = _rule("portfolio_concentration", {"metric": "hhi", "level": 3000}, symbol=None)
    assert monitor.evaluate_rule(hhi, scan_row=None, portfolio_overview=ov) is not None
    high = _rule("portfolio_concentration", {"metric": "hhi", "level": 4000}, symbol=None)
    assert monitor.evaluate_rule(high, scan_row=None, portfolio_overview=ov) is None
    top = _rule("portfolio_concentration", {"metric": "top_holding_pct", "level": 30}, symbol=None)
    assert monitor.evaluate_rule(top, scan_row=None, portfolio_overview=ov) is not None


# --------------------------------------------------------------------------- hard-rule #3
def test_no_rule_type_can_reference_a_prediction():
    """'the AI thinks it's going up' is deliberately not something a rule can say. A rule handed a
    scan row full of band/direction/rank_score must ignore all of it — it reads only facts."""
    band_row = {"price": 2900, "rsi_14": 50, "volume_ratio": 1.0,
                "direction": "up", "confidence_band": "Likely", "rank_score": 0.9}
    for rule_type, cond, state in [
            ("price_cross", {"direction": "above", "level": 3000}, {"last_price": 2800}),
            ("rsi_threshold", {"direction": "above", "level": 70}, {"last_rsi": 45}),
            ("volume_anomaly", {"ratio": 2}, None)]:
        fired = monitor.evaluate_rule(_rule(rule_type, cond, state=state), scan_row=band_row)
        assert fired is None or fired[0] is None, \
            f"{rule_type} fired off a non-fact — it must read only price/rsi/volume"


def test_a_fired_message_never_states_a_forecast():
    from orchestrator import verify

    fires = [
        monitor.evaluate_rule(_rule("price_cross", {"direction": "above", "level": 3000},
                                    state={"last_price": 2900}), scan_row={"price": 3100}),
        monitor.evaluate_rule(_rule("rsi_threshold", {"direction": "above", "level": 70},
                                    state={"last_rsi": 60}), scan_row={"rsi_14": 75}),
        monitor.evaluate_rule(_rule("volume_anomaly", {"ratio": 2}),
                              scan_row={"volume_ratio": 3.0}),
    ]
    for fired in fires:
        assert fired is not None and fired[0] is not None
        assert verify.detect_forecast_percent(fired[0]) is None, \
            "an alert message must not read as a forecast percentage"


# --------------------------------------------------------------------------- DB scoping / de-dup
def test_creating_a_rule_is_scoped_and_stored(monkeypatch, fake_supabase):
    monkeypatch.setattr(alert_rules, "get_supabase_admin", lambda: fake_supabase)
    # canonical_symbol resolves through resolve_symbol; stub it so the test needs no network.
    monkeypatch.setattr("db.portfolio.canonical_symbol", lambda s: (s or "").upper().strip())

    row = alert_rules.create_rule("alice@example.com", "price_cross",
                                  {"direction": "above", "level": 3000}, "reliance")
    assert row["user_id"] == "alice@example.com"
    assert row["symbol"] == "RELIANCE"
    assert row["status"] == "active"

    assert len(alert_rules.list_rules("alice@example.com")) == 1
    assert alert_rules.list_rules("bob@example.com") == [], "bob must not see alice's rule"


def test_delete_is_scoped_by_user(monkeypatch, fake_supabase):
    monkeypatch.setattr(alert_rules, "get_supabase_admin", lambda: fake_supabase)
    monkeypatch.setattr("db.portfolio.canonical_symbol", lambda s: (s or "").upper().strip())

    r = alert_rules.create_rule("alice@example.com", "rsi_threshold",
                                {"direction": "below", "level": 30}, "INFY")
    alert_rules.delete_rule("bob@example.com", r["id"])          # wrong user — must be a no-op
    assert len(alert_rules.list_rules("alice@example.com")) == 1
    alert_rules.delete_rule("alice@example.com", r["id"])        # owner — gone
    assert alert_rules.list_rules("alice@example.com") == []


def test_a_creation_failure_degrades_to_no_rules(monkeypatch):
    """An un-migrated DB (no alert_rules table) must not take down the alerts UI."""
    def _boom():
        raise RuntimeError("relation alert_rules does not exist")
    monkeypatch.setattr(alert_rules, "get_supabase_admin", _boom)
    assert alert_rules.list_rules("alice@example.com") == []
    assert alert_rules.active_rules() == []
    assert alert_rules.active_rule_user_ids() == []


def test_the_monitor_still_runs_when_there_are_no_rules(monkeypatch):
    """run_rules over an empty/absent table returns 0, never raises — the cron must not fail."""
    monkeypatch.setattr(alert_rules, "active_rule_user_ids", lambda: [])
    assert monitor.run_rules() == 0


# --------------------------------------------------------------------------- API contract (BUGS H7)
def test_an_unresolvable_symbol_is_a_400_not_a_500(monkeypatch):
    """canonical_symbol raises a PLAIN ValueError when a name matches several fund schemes.

    InvalidRule subclasses ValueError, not the reverse, so `except InvalidRule` at the endpoint did
    not catch it and the user got a 500 with no reason instead of the 400 carrying one.
    """
    def _boom(_s):
        raise ValueError("that fund name matches several schemes")
    monkeypatch.setattr("db.portfolio.canonical_symbol", _boom)

    with pytest.raises(alert_rules.InvalidRule) as e:
        alert_rules.create_rule("alice@example.com", "price_cross",
                                {"direction": "above", "level": 100}, "some flexi cap fund")
    assert "several schemes" in str(e.value), "the reason must survive into the 400"


# --------------------------------------------------------------------------- the 1000-row cap (H9)
def test_the_monitor_work_list_pages_past_the_1000_row_cap(monkeypatch):
    """active_rules() with no user_id IS a whole-table read — it builds the monitor's work list.

    Supabase caps a response at 1000 rows SILENTLY, so past that many active rules the users beyond
    the cut-off simply stopped being evaluated: no error, no log line, nothing to notice. Same cap
    that produced BUGS M4.
    """
    total = 2500
    all_rows = [{"id": i, "user_id": f"u{i}@example.com", "symbol": "INFY",
                 "rule_type": "price_cross", "condition": {}, "state": None, "status": "active"}
                for i in range(total)]

    class _Paged:
        """PostgREST's real behaviour: .range() windows, and a bare .execute() is capped at 1000."""

        def table(self, _n): return self
        def select(self, *_a, **_k): return self
        def eq(self, *_a): return self

        def range(self, lo, hi):
            self._window = (lo, hi)
            return self

        def execute(self):
            lo, hi = getattr(self, "_window", (0, 999))
            hi = min(hi, lo + 999)                     # the silent cap
            return type("R", (), {"data": all_rows[lo:hi + 1]})()

    monkeypatch.setattr(alert_rules, "get_supabase_admin", _Paged)
    assert len(alert_rules.active_rules()) == total
    assert len(alert_rules.active_rule_user_ids()) == total, \
        "a user past row 1000 must still be monitored"
