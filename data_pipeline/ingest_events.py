"""Corporate events (earnings, ex-dividend) — master-plan-v4 Feature 2.

Backs the earnings flag on `get_prediction`, so the system never silently predicts THROUGH an
earnings date: a 5-day view published three days before results is a materially different claim
from one published in a quiet week, and saying nothing about that is a form of overconfidence.

**Source: yfinance's `Ticker.calendar`, NOT NSE.** v4 proposed NSE's free corporate-announcements
endpoint and flagged it as "worth double-checking at build time" — and rightly: NSE IP-blocks
datacenter traffic (CLAUDE.md), so every nseindia.com endpoint 403s from this server, from Render
and from GitHub Actions. yfinance's calendar carries the same two fields we need for NSE tickers
and is reachable from all three (verified). `Ticker.get_earnings_dates()` would give more, but it
needs lxml, which isn't a dependency — `.calendar` does not.

**Earnings dates are ESTIMATES.** Yahoo's date is a consensus expectation, not an exchange filing,
so every earnings row is stored with is_estimate=true and MUST be phrased "expected around" rather
than asserted. CLAUDE.md is explicit that we don't assert corporate-action dates we can't stand
behind; the fix is to label the uncertainty, not to hide the event.

Cache-first with a 7-day freshness window (a results date rarely moves), fetched on demand from
the chat path — the same shape as news (12h) and fundamentals (7d), and deliberately NOT part of
the daily cron, which would mean one yfinance call per cached instrument every night.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from db.client import get_instrument_id, get_supabase

FRESHNESS_DAYS = 7
EVENT_TYPES = ("earnings", "dividend")

# Yahoo's calendar key -> (our event_type, is_estimate).
# An ex-dividend date only exists once the dividend is DECLARED; an earnings date is a forecast.
_CALENDAR_KEYS = {
    "Earnings Date": ("earnings", True),
    "Ex-Dividend Date": ("dividend", False),
}


def _as_dates(value: Any) -> list[dt.date]:
    """Yahoo hands back a date, a list of dates, or a range of two (an unconfirmed window)."""
    values = value if isinstance(value, (list, tuple)) else [value]
    out = []
    for v in values:
        if isinstance(v, dt.datetime):
            out.append(v.date())
        elif isinstance(v, dt.date):
            out.append(v)
    return out


def fetch_events(symbol: str) -> list[dict[str, Any]]:
    """Upcoming corporate events for `symbol` from yfinance. [] on any failure (best-effort)."""
    import yfinance as yf

    events: list[dict[str, Any]] = []
    for suffix in (".NS", ".BO"):
        try:
            calendar = yf.Ticker(f"{symbol}{suffix}").calendar
        except Exception:
            continue
        if not isinstance(calendar, dict) or not calendar:
            continue
        for key, (event_type, is_estimate) in _CALENDAR_KEYS.items():
            dates = _as_dates(calendar.get(key))
            # A 2-date "Earnings Date" is Yahoo saying "somewhere in this window" — the LAST date
            # is the conservative read (the event has not happened before the window closes).
            for date in dates[-1:]:
                events.append({"event_type": event_type, "event_date": date,
                               "is_estimate": is_estimate or len(dates) > 1})
        if events:
            return events
    return events


def has_fresh_events(instrument_id: int) -> bool:
    """True if this instrument's events were fetched within FRESHNESS_DAYS."""
    res = (get_supabase().table("corporate_events").select("fetched_at")
           .eq("instrument_id", instrument_id)
           .order("fetched_at", desc=True).limit(1).execute())
    if not res.data or not res.data[0].get("fetched_at"):
        return False
    last = dt.datetime.fromisoformat(res.data[0]["fetched_at"])
    return (dt.datetime.now(dt.timezone.utc) - last) < dt.timedelta(days=FRESHNESS_DAYS)


def ingest_symbol(symbol: str) -> int:
    """Cache `symbol`'s corporate events. Returns rows written (0 = fresh already, or none found).

    Best-effort throughout: an absent calendar, a yfinance hiccup or a missing table must never
    take down the prediction this is decorating.
    """
    symbol = symbol.upper().strip()
    instrument_id = get_instrument_id(symbol)
    if instrument_id is None:
        return 0                      # not cached yet — price ingestion creates the instrument
    if has_fresh_events(instrument_id):
        return 0

    events = fetch_events(symbol)
    if not events:
        return 0

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    rows = [{"instrument_id": instrument_id,
             "event_type": e["event_type"],
             "event_date": e["event_date"].isoformat(),
             "is_estimate": e["is_estimate"],
             "source": "yfinance",
             "fetched_at": now} for e in events]
    get_supabase().table("corporate_events").upsert(
        rows, on_conflict="instrument_id,event_type,event_date").execute()
    return len(rows)


def upcoming_events(symbol: str, within_days: int) -> list[dict[str, Any]]:
    """Events in the next `within_days` calendar days, soonest first. [] on any failure.

    Refreshes the cache first (7-day freshness), so a question about a stock whose results are
    tomorrow sees them even if the last fetch was a fortnight ago.
    """
    try:
        symbol = symbol.upper().strip()
        instrument_id = get_instrument_id(symbol)
        if instrument_id is None:
            return []
        ingest_symbol(symbol)

        today = dt.date.today()
        horizon = today + dt.timedelta(days=within_days)
        rows = (get_supabase().table("corporate_events")
                .select("event_type,event_date,is_estimate,source")
                .eq("instrument_id", instrument_id)
                .gte("event_date", today.isoformat())
                .lte("event_date", horizon.isoformat())
                .order("event_date").execute().data or [])

        return [{
            "type": r["event_type"],
            "date": r["event_date"],
            "days_away": (dt.date.fromisoformat(r["event_date"]) - today).days,
            "is_estimate": bool(r.get("is_estimate", True)),
            "source": r.get("source") or "yfinance",
        } for r in rows]
    except Exception:
        return []                     # events are context; never take a prediction down over them
