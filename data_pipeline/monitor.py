"""Autonomous portfolio monitor — the Phase-2 "background execution" pattern (0 LLM calls).

Runs OFF the chat path (daily GitHub Actions cron via run_daily.py, or `python -m
data_pipeline.monitor`). For every user who has holdings, it reads the freshest precomputed
`market_scan` row for each held symbol and raises conservative, TECHNICAL alerts built entirely
from real indicators — no LLM, no fabricated numbers, and framed as analysis, never a trade
instruction (SEBI). Alerts persist to the `alerts` table and surface in the frontend bell;
email is optional (SMTP_* env). Per-user/-symbol resilient: one failure never aborts the run.
"""

from __future__ import annotations

import os

from data_pipeline.ingest_events import upcoming_events
from db import alert_rules, alerts, portfolio
from db.client import get_supabase


def _num(v):
    """Coerce to float or None (market_scan values may be Decimal/str/None)."""
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


MAX_SCAN_AGE_DAYS = 5    # a scan row older than this is not "now" — see _latest_scan_row


def _latest_scan_row(symbol: str, max_age_days: int = MAX_SCAN_AGE_DAYS) -> dict | None:
    """The most recent market_scan row for `symbol` (prefer the 6m horizon), or None if it's stale.

    `select("*")` rather than an explicit column list, so a database that predates the
    `volume_ratio` column (v6 §3) still returns the row instead of erroring — the volume_anomaly
    rule just reads it as absent. Every field the callers touch is named in schema.sql.

    STALENESS IS CHECKED, because every message built from this row says "is now". If a symbol
    drops out of the nightly scan — a fetch failure, a delisting, a skipped run — the newest row
    can be a week old, and an alert asserting a week-old close as the current price is the one
    thing the rest of the system refuses to do (get_price_history carries `as_of`, `is_current`
    and `data_gap` for exactly this reason). No row is better than a wrong one. (BUGS M12.)
    """
    symbol = (symbol or "").upper().strip()
    rows = (get_supabase().table("market_scan")
            .select("*")
            .eq("symbol", symbol)
            .order("as_of_date", desc=True).limit(4).execute().data or [])
    if not rows:
        return None
    fresh = [r for r in rows if _within_days(r.get("as_of_date"), max_age_days)]
    if not fresh:
        return None
    for r in fresh:                      # prefer 6m at the latest date
        if r.get("horizon") == "6m":
            return r
    return fresh[0]


def _within_days(as_of_date, max_age_days: int) -> bool:
    """Is this scan row recent enough to speak about the present? Unparseable dates are not."""
    import datetime as dt

    if not as_of_date:
        return False
    try:
        seen = dt.date.fromisoformat(str(as_of_date)[:10])
    except ValueError:
        return False
    return (dt.date.today() - seen).days <= max_age_days


def _rupee(v) -> str:
    f = _num(v)
    return f"₹{f:,.0f}" if f is not None else "n/a"


def _event_caveat(events: list[dict] | None) -> str:
    """The 'results are due' rider appended to every alert for a stock about to report.

    master-plan-v4 Feature 2 says the system must never SILENTLY predict through an earnings date.
    get_prediction has honoured that since v4; this path never did — the nightly monitor would mail
    a user "INFY is in a downtrend" the evening before INFY reports, which is precisely the moment a
    technical read is worth least and precisely when a bare alert is most likely to be acted on.

    Phrased "expected around", never asserted: Yahoo's earnings date is a consensus estimate, not an
    exchange filing (ingest_events.py), and CLAUDE.md forbids stating a corporate-action date we
    cannot stand behind.
    """
    if not events:
        return ""
    e = events[0]                                   # soonest first, from upcoming_events()
    when = "tomorrow" if e["days_away"] <= 1 else f"in {e['days_away']} days"
    if e["type"] == "earnings":
        return (f" Note: results are expected around {e['date']} ({when}) — an estimated date. "
                "A technical read carries less weight going into an earnings print.")
    return (f" Note: an ex-dividend date falls on {e['date']} ({when}), which mechanically moves "
            "the price.")


def evaluate(row: dict, events: list[dict] | None = None) -> list[tuple[str, str]]:
    """Return [(kind, message)] alerts for one market_scan row. Real numbers only, bearish-biased.

    `events` is this symbol's imminent corporate events (from ingest_events.upcoming_events). It is
    OPTIONAL and defaults to None, so the alert text is byte-identical to before for a stock with a
    quiet calendar — and every existing caller keeps working untouched.
    """
    out: list[tuple[str, str]] = []
    sym = row.get("symbol")
    price, ma50, ma200 = _num(row.get("price")), _num(row.get("ma_50")), _num(row.get("ma_200"))
    rsi = _num(row.get("rsi_14"))
    macd = (row.get("macd_state") or "").lower()
    below50 = row.get("above_ma_50") is False
    below200 = row.get("above_ma_200") is False
    rsi_txt = f", RSI {rsi:.0f}" if rsi is not None else ""

    # Most-severe bearish signal first (one technical alert per symbol).
    if below50 and below200 and macd == "bearish":
        out.append(("downtrend",
            f"{sym} is in a downtrend — trading below both its 50-DMA ({_rupee(ma50)}) and "
            f"200-DMA ({_rupee(ma200)}) at {_rupee(price)}, with a bearish MACD{rsi_txt}. "
            "The setup has clearly weakened — worth reviewing. Analysis, not advice."))
    elif macd == "bearish" and below50:
        out.append(("bearish_macd",
            f"{sym} shows a bearish MACD and is trading below its 50-DMA "
            f"({_rupee(price)} vs {_rupee(ma50)}){rsi_txt}. Momentum has turned down — "
            "worth a look. Analysis, not advice."))

    # Independent heads-up: an extended winner (not a sell signal).
    if rsi is not None and rsi >= 78:
        out.append(("overbought",
            f"{sym} looks extended — RSI {rsi:.0f} (overbought) at {_rupee(price)}. "
            "Momentum may be stretched near-term; a heads-up, not a sell signal. "
            "Analysis, not advice."))

    caveat = _event_caveat(events)
    return [(kind, message + caveat) for kind, message in out] if caveat else out


EVENT_WINDOW_DAYS = 7          # "imminent" for an alert. Matches get_prediction's 5d window.


# ─── master-plan-v6 · §3: USER-DEFINED alert rules ─────────────────────────────────────────────
# The `evaluate()` above raises GENERATED alerts (bearish setups) on holdings. The functions below
# evaluate the rules a user AUTHORED (db/alert_rules.py) and, when one trips, write the same kind of
# `alerts` row — so a fired rule lights up the same bell, badge and email digest.
#
# Every rule is a FACT crossing a threshold. None consult a prediction band, direction or rank_score
# (CLAUDE.md hard-rule #3): "the AI thinks it's going up" is deliberately not something a rule can
# say. That keeps this consistent with the rest of the system — analysis, never a manufactured lean.

def _crossed(direction: str, value: float, level: float) -> bool:
    return value >= level if direction == "above" else value <= level


def _crossing(direction: str, value: float, level: float, previous, *,
              key: str = "last_price") -> tuple[bool, dict]:
    """Did `value` CROSS `level` since the last check? Returns (fired, state to persist).

    A rule called `price_cross` has to observe a crossing, not just a comparison. Without a
    baseline it was a bare level test, so "alert me if RELIANCE goes above ₹100" fired on the first
    nightly run with the stock at ₹2,900 and announced that a level had been "reached". The user
    set a trigger and got a statement of the status quo.

    The first evaluation therefore ARMS the rule (records where the value sits, fires nothing);
    afterwards it fires only on the transition from the far side to the near side. That mirrors
    what value_screen_change already does with its first sighting, and the backend seeds the
    baseline at creation time so the arming run does not cost the user a real crossing. A level
    that is already met when the rule is written is, correctly, not a crossing. (BUGS M9.)
    """
    new_state = {key: value}
    prev = _num(previous)
    if prev is None:                       # first sighting — arm, never fire
        return False, new_state
    return (_crossed(direction, value, level) and not _crossed(direction, prev, level)), new_state


def evaluate_rule(rule: dict, *, scan_row: dict | None,
                  value_score: dict | None = None,
                  portfolio_overview: dict | None = None) -> tuple[str | None, dict | None] | None:
    """Evaluate one authored rule against fresh cached data.

    Returns None when there is nothing to do, else a `(message, new_state)` pair:
      * `message` set     — the rule FIRED; the caller writes the alert and marks it triggered.
      * `message` None    — nothing to report, but `new_state` must be persisted (the caller calls
                            `touch`). This is how the crossing rules arm themselves and how
                            value_screen_change records its first baseline.
    Pure given its inputs — the data-fetching (which scan row, whether to read the value screen or
    the portfolio) is the caller's job, so this stays trivially testable one rule at a time.
    (The middle case is real and was always reachable, but the old signature said `tuple[str, dict]`
     and the docstring said "fires, else None" — BUGS L11.)
    """
    rtype = rule.get("rule_type")
    cond = rule.get("condition") or {}
    sym = rule.get("symbol")
    state = rule.get("state") or {}

    if rtype == "price_cross":
        price = _num((scan_row or {}).get("price"))
        level, direction = _num(cond.get("level")), cond.get("direction")
        if price is None or level is None or direction not in ("above", "below"):
            return None
        fired, new_state = _crossing(direction, price, level, state.get("last_price"))
        if not fired:
            return None, new_state
        return (f"{sym} has crossed {direction} your alert level of {_rupee(level)} — it is now "
                f"{_rupee(price)}, from {_rupee(state.get('last_price'))} at the previous check. "
                "A price level you set was reached. Analysis, not advice."), new_state

    if rtype == "rsi_threshold":
        rsi = _num((scan_row or {}).get("rsi_14"))
        level, direction = _num(cond.get("level")), cond.get("direction")
        if rsi is None or level is None or direction not in ("above", "below"):
            return None
        fired, new_state = _crossing(direction, rsi, level, state.get("last_rsi"), key="last_rsi")
        if not fired:
            return None, new_state
        zone = ("overbought" if direction == "above" and level >= 60 else
                "oversold" if direction == "below" and level <= 40 else None)
        tail = f" ({zone})" if zone else ""
        return (f"{sym} RSI(14) has crossed {direction} your level of {level:.0f} — it is now "
                f"{rsi:.0f}{tail}. A technical level you set was reached. "
                "Analysis, not advice."), new_state

    if rtype == "volume_anomaly":
        ratio = _num((scan_row or {}).get("volume_ratio"))
        want = _num(cond.get("ratio"))
        if ratio is None or want is None:
            return None
        if ratio >= want:
            return (f"{sym} traded on unusually heavy volume — about {ratio:.1f}× its 20-day "
                    f"average (your alert: {want:.1f}×). Heavy volume marks unusual interest; it "
                    "does not say which way. Analysis, not advice."), None
        return None

    if rtype == "value_screen_change":
        if not value_score or "passed" not in value_score:
            return None
        now = value_score.get("passed")
        evaluated = value_score.get("evaluated")
        prev = (rule.get("state") or {}).get("last_passed")
        new_state = {"last_passed": now}
        # First sighting (no baseline) or an unchanged count: record the baseline, don't alert.
        # A message of None with a real new_state tells run_rules to persist the state via touch()
        # WITHOUT firing an alert or flipping the rule to 'triggered'.
        if prev is None or now == prev:
            return None, new_state
        arrow, way = ("improved", "up") if now > prev else ("weakened", "down")
        return (f"{sym}'s Graham value-screen score {arrow}: it now passes {now} of {evaluated} "
                f"defensive criteria, {way} from {prev}. Analysis, not advice."), new_state

    if rtype == "portfolio_concentration":
        if not portfolio_overview:
            return None
        metric, level = cond.get("metric"), _num(cond.get("level"))
        if level is None:
            return None
        conc = portfolio_overview.get("concentration") or {}
        if metric == "hhi":
            val = _num(conc.get("hhi"))
            if val is not None and val >= level:
                return (f"Your portfolio concentration (HHI {val:.0f}) has reached your alert "
                        f"level of {level:.0f} — 0–10000, higher is more concentrated. "
                        "Analysis, not advice."), None
        elif metric == "top_holding_pct":
            val = _num(conc.get("top_holding_pct"))
            top = conc.get("top_holding")
            if val is not None and val >= level:
                return (f"Your largest holding{f' ({top})' if top else ''} is {val:.0f}% of the "
                        f"book — at or above your alert level of {level:.0f}%. Analysis, "
                        "not advice."), None
        return None

    return None


def _value_score_for(symbol: str) -> dict | None:
    """Cache-first Graham screen for a value_screen_change rule. None on any failure."""
    try:
        from orchestrator.tools import get_value_score
        out = get_value_score(symbol)
        return out if isinstance(out, dict) and "error" not in out else None
    except Exception:
        return None


def run_rules() -> int:
    """Evaluate every user's active rules, writing alerts + flipping fired rules. Returns count.

    Bounded to users who actually have rules, and — per user — reads each symbol's cached scan row
    once, the value screen only for value rules, and the portfolio overview only for portfolio
    rules. No live per-symbol crawl (hard-rule #6). Per-rule resilient: one failure never aborts.
    """
    written = 0
    for user_id in alert_rules.active_rule_user_ids():
        rules = alert_rules.active_rules(user_id)
        overview = None                                   # lazily fetched, once, if a rule needs it
        fired_for_user: list[str] = []
        for rule in rules:
            try:
                sym = rule.get("symbol")
                rtype = rule.get("rule_type")
                scan_row = _latest_scan_row(sym) if sym else None
                vscore = _value_score_for(sym) if rtype == "value_screen_change" and sym else None
                if rtype == "portfolio_concentration" and overview is None:
                    from orchestrator.tools import get_portfolio_overview
                    overview = get_portfolio_overview(user_id)

                fired = evaluate_rule(rule, scan_row=scan_row, value_score=vscore,
                                      portfolio_overview=overview)
                if fired is None:
                    continue
                message, new_state = fired
                if message is None:                       # baseline recorded, nothing to alert yet
                    if new_state is not None:
                        alert_rules.touch(rule["id"], new_state)
                    continue

                as_of = (scan_row or {}).get("as_of_date")
                # kind carries the rule id, so two rules on one symbol don't collide under
                # alerts' unique(user_id, symbol, kind, as_of_date), and a fired rule is de-duped
                # for the day. symbol is a sentinel for a portfolio-level rule.
                alerts.create_alert(user_id, sym or "PORTFOLIO", f"rule:{rule['id']}",
                                    message, as_of_date=as_of)
                alert_rules.mark_triggered(rule["id"], new_state)
                fired_for_user.append(message)
                written += 1
            except Exception as e:
                print(f"  ! rule {rule.get('id')} for {user_id}: {e}")
        if fired_for_user and os.environ.get("SMTP_HOST"):
            _try_email(user_id, fired_for_user)
    print(f"Alert rules: {written} rule(s) triggered.")
    return written


def run() -> int:
    """Scan every user's holdings, write new alerts, optionally email. Returns alerts written."""
    written = 0
    for user_id in alerts.all_portfolio_user_ids():
        try:
            holdings = portfolio.list_holdings(user_id)
        except Exception as e:
            print(f"  ! {user_id}: holdings read failed: {e}")
            continue
        new_for_user: list[str] = []
        for h in holdings:
            symbol = h.get("symbol")
            try:
                row = _latest_scan_row(symbol)
                if not row:
                    continue                 # not in the scan universe yet — skip
                as_of = row.get("as_of_date")
                # Cache-first with a 7-day freshness gate, so most nights this fetches nothing.
                # Bounded to HELD symbols — never the whole scan universe (CLAUDE.md hard-rule #6).
                events = upcoming_events(symbol, EVENT_WINDOW_DAYS)
                for kind, message in evaluate(row, events):
                    alerts.create_alert(user_id, symbol, kind, message, as_of_date=as_of)
                    new_for_user.append(message)
                    written += 1
            except Exception as e:
                print(f"  ! {user_id}/{symbol}: {e}")
        if new_for_user and os.environ.get("SMTP_HOST"):
            _try_email(user_id, new_for_user)
    print(f"Monitor: {written} alert(s) written.")
    # v6 §3: evaluate the user-AUTHORED rules in the same run — they write into the same `alerts`
    # feed and email through the same digest. Kept as a separate pass (its own users/work list)
    # rather than folded in, because generated-alerts and user-rules are different objects.
    written += run_rules()
    return written


def _try_email(user_id: str, messages: list[str]) -> None:
    """Optional email digest (only when SMTP_* is configured). Best-effort, never fatal."""
    try:  # pragma: no cover - depends on external SMTP creds
        import smtplib
        from email.mime.text import MIMEText

        host = os.environ["SMTP_HOST"]
        port = int(os.environ.get("SMTP_PORT", "587"))
        user = os.environ.get("SMTP_USER")
        pwd = os.environ.get("SMTP_PASSWORD")
        sender = os.environ.get("SMTP_FROM", user or "alerts@amicyt.app")

        body = "Amicyt portfolio alerts:\n\n" + "\n\n".join(f"• {m}" for m in messages)
        msg = MIMEText(body)
        msg["Subject"] = f"Amicyt — {len(messages)} portfolio alert(s)"
        msg["From"], msg["To"] = sender, user_id
        with smtplib.SMTP(host, port) as s:
            s.starttls()
            if user and pwd:
                s.login(user, pwd)
            s.send_message(msg)
    except Exception as e:
        print(f"  ! email to {user_id} failed: {e}")


if __name__ == "__main__":
    run()
