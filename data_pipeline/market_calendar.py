"""NSE trading calendar — ground truth for "which session should we already have?"

Backs the freshness contract in orchestrator.tools. The rule this replaces ("the most
recent weekday") was wrong twice over: it counted NSE holidays as sessions, and before
15:30 IST it counted *today* as a session that should already have a close — so at 09:00
every symbol looked stale and re-fetched on every single question.

Sessions are derived from the Nifty 50 index (^NSEI) itself: the index prints a daily bar
on exactly the days the market traded, so its date index IS the NSE calendar. Free, no new
dependency, no hard-coded holiday list to rot, and already fetched by prediction_engine.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import yfinance as yf

IST = ZoneInfo("Asia/Kolkata")
MARKET_TICKER = "^NSEI"
MARKET_OPEN = dt.time(9, 15)
MARKET_CLOSE = dt.time(15, 30)

# Providers publish the official close (a VWAP of the last 30 minutes) a little after the
# bell. Until then, today's bar is still in progress and must not count as "completed".
SETTLE_DELAY = dt.timedelta(minutes=30)

_CACHE_TTL = dt.timedelta(minutes=30)
_sessions: list[dt.date] = []
_fetched_at: dt.datetime | None = None


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def _settled_cutoff(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, MARKET_CLOSE, tzinfo=IST) + SETTLE_DELAY


def session_dates(force: bool = False) -> list[dt.date]:
    """Ascending NSE session dates over the last ~3 months, from ^NSEI's daily bars.

    Cached for _CACHE_TTL so the calendar costs at most one yfinance call per half hour.
    Returns [] if the index can't be fetched — callers fall back to a weekday rule.
    """
    global _sessions, _fetched_at
    now = now_ist()
    if not force and _fetched_at and (now - _fetched_at) < _CACHE_TTL and _sessions:
        return _sessions
    try:
        raw = yf.Ticker(MARKET_TICKER).history(
            period="3mo", interval="1d", auto_adjust=False, actions=False)
    except Exception:
        return _sessions
    if raw is None or raw.empty:
        return _sessions
    # A bar with no close is a session the provider hasn't settled (or holed) — not a
    # date we can assert anything about.
    raw = raw[raw["Close"].notna()]
    _sessions = sorted({ts.date() for ts in raw.index})
    _fetched_at = now
    return _sessions


def _weekday_fallback(now: dt.datetime) -> dt.date:
    """Used only when ^NSEI is unreachable. Ignores holidays, but respects the bell."""
    d = now.date() if now >= _settled_cutoff(now.date()) else now.date() - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def last_completed_session(now: dt.datetime | None = None) -> dt.date:
    """The most recent session whose official close should exist by now.

    Today only counts once the bell has rung and the settle delay has passed; otherwise
    the answer is the previous session. Holidays never count, because they never print
    an ^NSEI bar.
    """
    n = now or now_ist()
    sessions = session_dates()
    if not sessions:
        return _weekday_fallback(n)
    for d in reversed(sessions):
        if d < n.date():
            return d
        if d == n.date() and n >= _settled_cutoff(d):
            return d
    return sessions[0]


def missing_sessions(have: set[dt.date], since: dt.date,
                     until: dt.date | None = None) -> list[dt.date]:
    """Sessions in [since, until] the caller is missing. `until` defaults to the last
    completed session. Used to turn a silent data hole into a reportable fact."""
    end = until or last_completed_session()
    return [d for d in session_dates() if since <= d <= end and d not in have]


def is_market_open(now: dt.datetime | None = None) -> bool:
    """True during a live NSE session.

    Weekend/holiday aware. Today's ^NSEI bar only appears once trading is under way (and the
    calendar is cached for 30 minutes), so during the first part of a session the calendar has
    not caught up yet — we still have to answer "is the market open?" correctly.

    The gap to the last known session is measured in **weekdays we should have traded**, not in
    calendar days. The old rule allowed a gap of `<= 1` calendar day, but Friday -> Monday is a
    gap of THREE — so every Monday morning this returned False, and live_quote() served Friday's
    close as though the market were shut while NSE was actively trading. A long weekend broke
    Tuesday the same way.
    """
    n = now or now_ist()
    if n.weekday() >= 5 or not (MARKET_OPEN <= n.time() < MARKET_CLOSE):
        return False
    sessions = session_dates()
    if not sessions:
        return True                       # no calendar; the bell window is our best guess
    if n.date() in sessions:
        return True
    if n.date() < sessions[-1]:
        return False                      # `now` predates the calendar (tests / clock skew)
    # Weekdays strictly between the last known session and today. Zero means we are simply the
    # next trading day and the bar hasn't printed yet -> open. One or more means real weekdays
    # went by without a session, i.e. a holiday stretch -> today is probably a holiday too.
    missed = sum(1 for i in range(1, (n.date() - sessions[-1]).days)
                 if (sessions[-1] + dt.timedelta(days=i)).weekday() < 5)
    return missed == 0
