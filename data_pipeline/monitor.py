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
from db import alerts, portfolio
from db.client import get_supabase


def _num(v):
    """Coerce to float or None (market_scan values may be Decimal/str/None)."""
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _latest_scan_row(symbol: str) -> dict | None:
    """The most recent market_scan row for `symbol` (prefer the 6m horizon)."""
    symbol = (symbol or "").upper().strip()
    rows = (get_supabase().table("market_scan")
            .select("symbol,as_of_date,horizon,price,rsi_14,ma_50,ma_200,"
                    "above_ma_50,above_ma_200,macd_state")
            .eq("symbol", symbol)
            .order("as_of_date", desc=True).limit(4).execute().data or [])
    if not rows:
        return None
    for r in rows:                       # prefer 6m at the latest date
        if r.get("horizon") == "6m":
            return r
    return rows[0]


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
