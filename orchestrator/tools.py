"""The four tools — the only thing that makes Gemini "ours".

Each function fetches live per-symbol on demand, then caches into Supabase so the
same symbol is fast next time. NEVER bulk-load a fixed universe.

Return-value contract (see CLAUDE.md → "Hard rules"):
  - get_prediction returns a qualitative BAND + real indicator values. It must
    NEVER return or surface a forecast percentage / calibrated probability.
  - The other three return facts only (prices, headlines, ratios), never forecasts.

TODO(Step 1-4): implement one function per step, wiring each into orchestrator/model.py
after it works standalone.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from google.genai import types

from data_pipeline.ingest_prices import ingest_symbol
from data_pipeline.market_calendar import last_completed_session
from data_pipeline.quotes import cross_check_close, live_quote
from data_pipeline.resolve import (
    ambiguous_matches, company_name, resolve_symbol, retired_ticker,
)
from db.client import get_instrument_id, get_supabase, is_stock

RECENT_CANDLES = 20   # how many recent daily candles to hand the LLM
WINDOW_52W = 260      # ~52 weeks of trading days for the high/low window

# Appended to every "no data" error. A ticker guess that misses is usually recoverable by
# asking the SAME tool for the full company name — the resolver searches names, not just
# tickers. Saying so in the payload beats hoping the model remembers the system prompt.
_RETRY_HINT = ("no data for this symbol — it may be misspelt, unlisted, or a ticker that no "
               "longer trades. Call this SAME tool again with the full company name "
               "(e.g. 'Tata Motors Ltd') before giving up.")


def _blocked(query: str, symbol: str) -> dict[str, Any] | None:
    """Why this symbol must NOT be fetched — retired, or ambiguous — else None.

    Both cases are corporate-action fallout that fetching harder cannot fix, so the tools
    stop and hand the model something it can act on (see data_pipeline/resolve.py):
      - retired   the ticker is dead upstream; yfinance/Screener would only 404
      - ambiguous the NAME matches several live listings (a demerged family), and picking
                  hit #1 would answer confidently about the WRONG company
    """
    if (dead := _retired(symbol)):
        return dead
    if (cands := ambiguous_matches(query)):
        return {
            "query": query,
            "error": f"'{query}' matches several listed companies — do NOT pick one",
            "candidates": cands,
            "next_step": ("Ask the user which of these they mean (list them with their "
                          "symbols), then call this tool again with that exact symbol."),
        }
    return None


def _retired(symbol: str) -> dict[str, Any] | None:
    """Payload for a ticker that was demerged/renamed out of existence, else None."""
    rec = retired_ticker(symbol)
    if rec is None:
        return None
    successors = rec["successors"]
    return {
        "symbol": symbol,
        "error": f"'{symbol}' is a retired ticker and no longer trades",
        "reason": rec["reason"],
        "successors": successors,
        "next_step": (
            "Tell the user this ticker no longer exists, and ask which successor they mean. "
            "Then call this tool again with that symbol."
            if successors else
            "Tell the user this ticker no longer exists and say why. Do NOT guess a price or "
            "invent a successor ticker: name the surviving company only if you are sure of it, "
            "and ask them to confirm which listing to analyse."
        ),
    }


# --- Step 1 -----------------------------------------------------------------
def get_price_history(symbol: str) -> dict[str, Any]:
    """Recent OHLCV candles for `symbol` (any NSE/BSE symbol), cache-first.

    Serves from the Supabase `price_history` cache; re-fetches via yfinance when the cache
    doesn't reach the last COMPLETED trading session. Returns a compact, JSON-serializable
    payload the LLM can cite directly — never invents numbers.

    **Freshness contract.** A settled close never changes, so caching one is correctness,
    not staleness. What must never happen is a stale or holed session passing as the
    present. Every payload therefore carries:
      - `as_of`                    the session these numbers belong to
      - `is_current`               whether `as_of` IS the last completed session
      - `data_gap`                 set when it isn't, saying which session is missing
      - `close_source`             'official' | 'screener_close' | 'intraday_ltp'
      - `cross_check`              latest close vs Screener's, when we just re-fetched
    The model is required to date every price it quotes and to surface a gap or a
    disagreement rather than assert a number. See orchestrator/system_prompt.md.
    """
    raw, symbol = symbol, resolve_symbol(symbol)
    if (stop := _blocked(raw, symbol)):
        return stop
    sb = get_supabase()
    instrument_id = get_instrument_id(symbol)  # no create until data is confirmed
    session = last_completed_session()
    refetched = False

    if instrument_id is None:
        # First time we've seen this symbol — fetch (creates the instrument iff data exists).
        ingest_symbol(symbol)
        refetched = True
        instrument_id = get_instrument_id(symbol)
        if instrument_id is None:
            return {"symbol": symbol, "error": _RETRY_HINT}
    else:
        # Cache-first freshness check: only re-fetch when the cache misses a settled session.
        latest = (sb.table("price_history").select("date")
                  .eq("instrument_id", instrument_id)
                  .order("date", desc=True).limit(1).execute())
        latest_cached = (dt.date.fromisoformat(latest.data[0]["date"])
                         if latest.data else None)
        if latest_cached is None or latest_cached < session:
            ingest_symbol(symbol)
            refetched = True

    # Read recent window (desc) + exact total count in one query. `select("*")` rather than a
    # column list so a database that hasn't had close_source applied yet still works.
    res = (sb.table("price_history").select("*", count="exact")
           .eq("instrument_id", instrument_id)
           .order("date", desc=True).limit(WINDOW_52W).execute())
    # A NULL close is a session we could not price. ingest_prices promises never to write one, but
    # the column is nullable, ingest_index has its own write path, and rows predating the repair
    # logic can carry one — and a single NULL used to raise TypeError below, turning a symbol with
    # 500 good sessions into a blanket "get_price_history failed".
    rows = [r for r in (res.data or []) if r.get("close") is not None]
    if not rows:
        return {"symbol": symbol, "error": _RETRY_HINT}

    earliest = (sb.table("price_history").select("date")
                .eq("instrument_id", instrument_id)
                .order("date", desc=False).limit(1).execute())

    def _round(v: Any) -> float | None:
        return None if v is None else round(float(v), 2)

    latest_close = _round(rows[0]["close"])
    prev_close = _round(rows[1]["close"]) if len(rows) > 1 else None
    change_pct = (round((latest_close - prev_close) / prev_close * 100, 2)
                  if latest_close is not None and prev_close else None)
    recent = [
        {"date": r["date"], "open": _round(r["open"]), "high": _round(r["high"]),
         "low": _round(r["low"]), "close": _round(r["close"]), "volume": r["volume"]}
        for r in reversed(rows[:RECENT_CANDLES])  # chronological
    ]

    as_of = dt.date.fromisoformat(rows[0]["date"])
    is_current = as_of >= session
    out: dict[str, Any] = {
        "symbol": symbol,
        "source": "yfinance",
        "currency": "INR",
        "as_of": rows[0]["date"],
        "is_current": is_current,
        "last_completed_session": session.isoformat(),
        "close_source": rows[0].get("close_source") or "official",
        "latest_close": latest_close,
        "prev_close": prev_close,
        "change_pct": change_pct,
        "period_start": earliest.data[0]["date"] if earliest.data else rows[-1]["date"],
        "rows_cached": res.count,
        "high_52w": _round(max(float(r["high"]) for r in rows if r["high"] is not None)),
        "low_52w": _round(min(float(r["low"]) for r in rows if r["low"] is not None)),
        "recent": recent,
    }

    if not is_current:
        out["data_gap"] = (
            f"No closing price could be obtained for the {session.isoformat()} session "
            f"from any source. These figures are the {rows[0]['date']} close — say so "
            f"explicitly; do not present them as today's."
        )

    # Verify against an independent source on the path where we just spent the network
    # anyway (once per symbol per session), rather than on every cached read.
    if refetched and is_current and latest_close is not None:
        check = cross_check_close(symbol, as_of, latest_close)
        if check and not check["agree"]:
            out["cross_check"] = check
            out["data_gap"] = (
                f"Our close ({latest_close}) disagrees with Screener's "
                f"({check['screener_close']}) for {as_of.isoformat()} by "
                f"{check['diff_pct']}%. Tell the user the sources disagree; do not assert "
                f"either number as fact."
            )

    return out


def get_quote(symbol: str) -> dict[str, Any]:
    """The price of `symbol` RIGHT NOW, with the timestamp it belongs to.

    Use for "what's the price of X" / "how is X trading". During an open NSE session this
    is the last traded price. Outside one there is no current price, so it is the last
    completed session's official close, dated. Never cached — always fetched live.

    Distinct from get_price_history, which returns settled daily candles for analysis. Use
    that (not this) for indicators, trends and anything feeding a prediction.
    """
    raw, symbol = symbol, resolve_symbol(symbol)
    return _blocked(raw, symbol) or live_quote(symbol)


# --- Step 2 -----------------------------------------------------------------
# How far ahead an event is worth flagging, per horizon (calendar days).
#
# NOT simply "inside the horizon", which is what v4 proposed: a 6-month window ALWAYS contains two
# earnings dates, so flagging everything inside it would fire on every single 6m answer and the
# warning would become wallpaper. What actually changes the read is an IMMINENT event — results due
# before the ink is dry on the view. So: the whole window for a 5-day view, three weeks for a 6m one.
_EVENT_WINDOW_DAYS = {"5d": 7, "6m": 21}


def get_prediction(symbol: str, horizon: str = "6m") -> dict[str, Any]:
    """Qualitative band for `symbol` over `horizon` ('5d', '6m').

    Runs the calibrated XGBoost model for the horizon (via prediction_engine.infer),
    maps the calibrated probability to a BAND, and returns the band PLUS the real
    indicator values used (RSI, moving averages, MACD state).

    Also attaches `upcoming_events` (v4 Feature 2) when results or an ex-dividend date fall close
    enough to matter, so the model can never predict silently through an earnings date.

    Hard rule: returns the band and the facts — never the probability/percentage.
    """
    from prediction_engine.infer import predict

    raw, symbol = symbol, resolve_symbol(symbol)
    if (blocked := _blocked(raw, symbol)):
        return blocked

    out = predict(symbol, horizon=horizon)
    if "error" in out:
        return out

    from data_pipeline.ingest_events import upcoming_events

    events = upcoming_events(symbol, _EVENT_WINDOW_DAYS.get(horizon, 21))
    if events:
        out["upcoming_events"] = events
        out["events_note"] = (
            "A corporate event falls inside this view's window — say so explicitly and treat the "
            "read with extra caution. Earnings dates from this source are EXPECTED dates "
            "(is_estimate), so phrase them 'expected around <date>', never as confirmed.")
    return out


# --- Step 3 -----------------------------------------------------------------
def search_news(symbol: str, limit: int = 8) -> dict[str, Any]:
    """Recent real headlines for `symbol`, cache-first.

    Serves from the Supabase `news_items` cache; fetches live from Google News RSS
    (and embeds) only when the cache is empty or stale. Returns a compact list of
    headlines the LLM can cite — never the embedding or full article body.
    """
    from data_pipeline.ingest_news import ingest_symbol

    raw, symbol = symbol, resolve_symbol(symbol)
    if (stop := _blocked(raw, symbol)):
        return stop
    sb = get_supabase()
    instrument_id = get_instrument_id(symbol)

    if instrument_id is None:
        ingest_symbol(symbol)                # first sight — fetch (creates instrument iff news)
        instrument_id = get_instrument_id(symbol)
        if instrument_id is None:
            return {"symbol": symbol, "articles": [], "note": "no recent news found"}
    else:
        ingest_symbol(symbol)                # no-op when fresh (freshness check inside)

    rows = (sb.table("news_items")
            .select("title,source,published_at,url")
            .eq("instrument_id", instrument_id)
            .order("published_at", desc=True).limit(limit).execute().data)
    if not rows:
        return {"symbol": symbol, "articles": [], "note": "no recent news found"}

    articles = [
        {"title": r["title"], "source": r["source"],
         "published_at": r["published_at"], "url": r["url"]}
        for r in rows
    ]
    return {"symbol": symbol, "count": len(articles), "articles": articles}


# --- Step 4 -----------------------------------------------------------------
def get_fundamentals(symbol: str) -> dict[str, Any]:
    """Fundamental ratios for `symbol` (P/E, ROE, ROCE, revenue, etc.), cache-first.

    Serves from the Supabase `fundamentals` cache; scrapes Screener.in (and caches) only
    when empty or stale. Screener already computes the ratios — we read them, not derive
    them. Money values are in ₹ crore. Missing fields come back null (best-effort).
    """
    from data_pipeline.ingest_fundamentals import ingest_symbol

    raw, symbol = symbol, resolve_symbol(symbol)
    if (stop := _blocked(raw, symbol)):
        return stop
    sb = get_supabase()
    instrument_id = get_instrument_id(symbol)

    if instrument_id is None:
        ingest_symbol(symbol)                # first sight — scrape (creates instrument iff data)
        instrument_id = get_instrument_id(symbol)
        if instrument_id is None:
            return {"symbol": symbol, "error": f"no fundamentals — {_RETRY_HINT}"}
    else:
        ingest_symbol(symbol)                # no-op when fresh (freshness check inside)

    # `select("*")` so a database that hasn't had the `basis` column applied still works.
    rows = (sb.table("fundamentals").select("*")
            .eq("instrument_id", instrument_id)
            .order("fetched_at", desc=True).limit(1).execute().data)
    if not rows:
        return {"symbol": symbol, "error": f"no fundamentals — {_RETRY_HINT}"}

    r = rows[0]
    # Sector context (master-plan-v3 Phase 2b): the stock's sector + a median P/E across the
    # sector's cached constituents, so the model can say "P/E 22.4 vs sector ~26.1" from real data.
    sector = None
    inst = (sb.table("instruments").select("sector")
            .eq("id", instrument_id).limit(1).execute().data)
    if inst:
        sector = inst[0].get("sector")
    sector_pe = _sector_median_pe(sb, sector).get("sector_median_pe") if sector else None

    return {
        "symbol": symbol,
        "source": "screener.in",
        "currency": "INR",
        "unit": "crore",                     # market_cap / revenue / net_profit are in ₹ crore
        # 'consolidated' (group, incl. subsidiaries — what investors quote) | 'standalone'.
        # Every ratio below is read on this basis. Say which when you quote them.
        "basis": r.get("basis"),
        # null when the P&L table didn't parse — better an honest "unknown period" than a
        # today's-date string the model would read as a fiscal year.
        "period": None if r["period"] == "unknown" else r["period"],
        "pe_ratio": r["pe_ratio"],
        "roe_pct": r["roe"],
        "roce_pct": r["roce"],
        "revenue": r["revenue"],
        "net_profit": r["net_profit"],
        "market_cap": r["market_cap"],
        "book_value": r["book_value"],
        "dividend_yield_pct": r["dividend_yield"],
        "sector": sector,                    # canonical sector label (may be null if untagged)
        "sector_median_pe": sector_pe,       # median P/E of cached sector peers (null if <3 known)
        "as_of": r["fetched_at"],
    }


# --- value-investing.md · Tier 1: Graham's defensive screen ------------------
def _is_fund_symbol(symbol: str) -> bool:
    """True for an `MF:<amfi_code>` instruments.symbol — i.e. NOT something yfinance can price."""
    try:
        from data_pipeline.resolve_fund import amfi_code_from_symbol
        return amfi_code_from_symbol(symbol) is not None
    except Exception:
        return str(symbol or "").upper().startswith("MF:")


def _latest_close(sb, instrument_id: int, symbol: str) -> tuple[float | None, str | None]:
    """The latest cached close for a symbol, with the session it belongs to.

    Cache-first, then the same fetch-live-then-cache rule every other tool follows: a symbol may
    have fundamentals but no candles yet (get_fundamentals creates the instrument row without ever
    fetching prices), and without a price two of the five criteria could not be evaluated at all.
    """
    def read():
        return (sb.table("price_history").select("date,close")
                .eq("instrument_id", instrument_id)
                .order("date", desc=True).limit(1).execute().data)

    rows = read()
    if not rows and not _is_fund_symbol(symbol):
        # NEVER for a fund: ingest_symbol is the yfinance/exchange path, and a fund is priced by its
        # AMFI NAV or not at all. `MF:133035` went out as `MF:133035.NS` and `MF:133035.BO`, two
        # guaranteed 404s per uncached fund inside a 51-fund ranking (BUGS M18). Yahoo happens to
        # 404 today, but the rule is the point: an exchange close is not a fund's NAV.
        try:
            ingest_symbol(symbol)                # prices — bounded to this one symbol
        except Exception:
            return None, None                    # no price is a degraded score, never a crash
        rows = read()
    if not rows or rows[0].get("close") is None:
        return None, None
    return float(rows[0]["close"]), rows[0]["date"]


def get_value_score(symbol: str) -> dict[str, Any]:
    """Graham's defensive-investor screen for `symbol`: Graham Number + pass/fail on each criterion.

    Pure arithmetic over the fundamentals cache (data_pipeline/value_score.py) — no forecast, no
    model, nothing soft. Every figure is checkable against Screener's own page.

    Two honesty properties this tool is built around, both enforced in value_score.compute():
      - a criterion whose inputs are missing is NEVER counted as passed — it goes to
        `not_evaluated` with its reason, and the score names the denominator it actually used;
      - Graham's current-ratio test is ALWAYS un-evaluated, because the free data source publishes
        no current/non-current split (measured — value-investing-notes.md → Tier 2). `debt/equity`
        stands in for it and says so.
    """
    from data_pipeline import value_score as vs
    from data_pipeline.ingest_fundamentals import ingest_symbol as ingest_fundamentals

    raw, symbol = symbol, resolve_symbol(symbol)
    if (stop := _blocked(raw, symbol)):
        return stop
    sb = get_supabase()
    instrument_id = get_instrument_id(symbol)

    if instrument_id is None:
        ingest_fundamentals(symbol)              # first sight — scrape (creates instrument iff data)
        instrument_id = get_instrument_id(symbol)
        if instrument_id is None:
            return {"symbol": symbol, "error": f"no fundamentals — {_RETRY_HINT}"}
    else:
        ingest_fundamentals(symbol)              # no-op when fresh (freshness check inside)

    # `select("*")` so a database that hasn't had the new columns applied still answers (degraded).
    rows = (sb.table("fundamentals").select("*")
            .eq("instrument_id", instrument_id)
            .order("fetched_at", desc=True).limit(1).execute().data)
    if not rows:
        return {"symbol": symbol, "error": f"no fundamentals — {_RETRY_HINT}"}
    f = rows[0]

    # The fiscal-year series behind the multi-year criteria. ~12 rows — no pagination risk. A
    # database without the table yet simply scores fewer criteria rather than failing the call.
    try:
        annual = (sb.table("fundamentals_annual").select("*")
                  .eq("instrument_id", instrument_id).execute().data or [])
    except Exception:
        annual = []
    annual.sort(key=lambda r: vs.period_sort_key(r.get("period")))

    sector = None
    inst = sb.table("instruments").select("sector").eq("id", instrument_id).limit(1).execute().data
    if inst:
        sector = inst[0].get("sector")

    price, price_as_of = _latest_close(sb, instrument_id, symbol)

    result = vs.compute(
        price=price,
        price_as_of=price_as_of,
        pe=f.get("pe_ratio"),
        book_value=f.get("book_value"),
        eps_latest=f.get("eps"),
        eps_series=[r.get("eps") for r in annual],
        payout_series=[r.get("dividend_payout_pct") for r in annual],
        net_profit_series=[r.get("net_profit") for r in annual],
        borrowings=f.get("borrowings"),
        equity=f.get("equity"),
        sector=sector,
    )
    return {
        "symbol": symbol,
        "source": "screener.in",
        "currency": "INR",
        # 'consolidated' | 'standalone' — the basis every figure below was read on. Say which.
        "basis": f.get("basis"),
        "latest_period": None if f.get("period") == "unknown" else f.get("period"),
        "fundamentals_as_of": f.get("fetched_at"),
        **result,
    }


# --- Discovery tool (reads the nightly precomputed scan) --------------------
_HORIZON_LABEL = {"5d": "next ~1 week", "6m": "next ~6 months"}


_SCAN_EVENT_WINDOW_DAYS = 21


def _attach_earnings_soon(rows: list[dict]) -> int:
    """Tag scan rows whose results/ex-dividend date is imminent. Returns rows with a known calendar.

    master-plan-v4 Feature 2 says the system must never SILENTLY predict through an earnings date.
    The nightly scan DOES predict — it publishes a band for every row — and until now it had no
    idea a stock was reporting tomorrow.

    Deliberately a CACHED READ ONLY: one batched query against `corporate_events`, no yfinance. The
    alternative (fetching a calendar for each of ~500 scan symbols nightly) is a bulk-load of data
    nobody asked for, which hard-rule #6 forbids — and doing it for the ≤25 returned rows inside the
    chat path would put 25 live round-trips into a tool whose entire purpose is to be cache-fast.

    So coverage is partial by design, and `events_note` on the payload says so: a row without
    `earnings_soon` is a row we have not checked, NOT a row with a clear calendar. Coverage grows on
    its own — every get_prediction and every nightly portfolio-monitor pass caches more calendars.
    """
    ids = {r["instrument_id"]: r for r in rows if r.get("instrument_id")}
    for r in rows:
        r.pop("instrument_id", None)          # an internal key; never surfaced to the model
    if not ids:
        return 0
    try:
        today = dt.date.today()
        horizon_date = today + dt.timedelta(days=_SCAN_EVENT_WINDOW_DAYS)
        events = (get_supabase().table("corporate_events")
                  .select("instrument_id,event_type,event_date,is_estimate")
                  .in_("instrument_id", list(ids))
                  .gte("event_date", today.isoformat())
                  .lte("event_date", horizon_date.isoformat())
                  .order("event_date").execute().data or [])
        known = (get_supabase().table("corporate_events").select("instrument_id")
                 .in_("instrument_id", list(ids)).execute().data or [])
    except Exception:
        return 0                              # events are context; never take the scan down over them

    for e in events:
        row = ids.get(e["instrument_id"])
        if row is None or "earnings_soon" in row:
            continue                          # ordered by date — keep the soonest only
        row["earnings_soon"] = {
            "type": e["event_type"],
            "date": e["event_date"],
            "days_away": (dt.date.fromisoformat(e["event_date"]) - today).days,
            "is_estimate": bool(e.get("is_estimate", True)),
        }
    return len({k["instrument_id"] for k in known})


def scan_market(direction: str = "up", horizon: str = "6m",
                limit: int = 8, sector: str | None = None) -> dict[str, Any]:
    """Ranked shortlist of stocks with the strongest/weakest technical setups, cache-only.

    Answers market-wide DISCOVERY questions where no company is named ("which stocks look
    strong this week?", "top movers", "what to avoid"). Reads ONLY the `market_scan` table,
    which data_pipeline/run_scan.py precomputes nightly over a curated universe — so this is
    fast and never scans live in the chat path.

    direction: 'up' (strongest setups) or 'down' (weakest). horizon: '5d' (short-term/week)
    or '6m' (medium-term). Ranked by the model INTERNALLY; the internal score is never
    returned — only the qualitative band + real current indicators, per the hard rules.
    """
    direction = "down" if str(direction).lower().startswith("d") else "up"
    horizon = horizon if horizon in _HORIZON_LABEL else "6m"
    limit = max(1, min(int(limit or 8), 25))
    sb = get_supabase()

    latest = (sb.table("market_scan").select("as_of_date")
              .eq("horizon", horizon).order("as_of_date", desc=True).limit(1).execute().data)
    if not latest:
        return {"results": [], "note": ("market scan not computed yet — ask the user for a "
                                        "specific stock to analyse instead.")}
    as_of = latest[0]["as_of_date"]

    # Rank the WHOLE latest scan by internal score and take the ends — do NOT hard-filter on the
    # stored 'direction'. The model's up-rate base is >50%, so a firm market leaves the 'down'
    # bucket empty; ranking by score always yields a shortlist. 'up' → strongest (top, desc);
    # 'down' → RELATIVELY weakest (bottom, asc). Each row still carries its own honest band.
    q = (sb.table("market_scan")
         .select("instrument_id,symbol,direction,confidence_band,price,change_pct,rsi_14,ma_50,"
                 "ma_200,above_ma_50,above_ma_200,macd_state,ret_20d,ret_60d,sector")
         .eq("horizon", horizon).eq("as_of_date", as_of))
    if sector:
        q = q.ilike("sector", sector)                 # case-insensitive; never selects rank_score
    rows = q.order("rank_score", desc=(direction == "up")).limit(limit).execute().data or []
    if not rows:
        return {"results": [], "as_of": as_of, "horizon": horizon,
                "note": ("no scan rows for that filter — drop the sector or ask about a "
                         "specific stock.")}

    # Same honesty rule get_prediction applies (infer._lean): a row whose band is "Roughly an even
    # chance" has NO directional signal, so it must not carry one. market_scan stores the raw
    # up/down because the nightly ranking and Loop-2 evaluation need it — but a stored value is not
    # a licence to show it. Without this, the screen quietly reintroduced the very "leaning
    # positive" claim the 41%-accuracy measurement removed from get_prediction.
    #
    # Imported lazily, like every other prediction_engine reference in this module: at module level
    # it drags pandas_ta + sklearn into the web process on startup, so even "what's the price of X"
    # pays for the ML stack. Render's free tier cold-starts; that second is not free.
    from prediction_engine.infer import EVEN_CHANCE

    for r in rows:
        if r.get("confidence_band") == EVEN_CHANCE:
            r["direction"] = None

    covered = _attach_earnings_soon(rows)

    weak = direction == "down"
    return {
        "as_of": as_of,
        "horizon": horizon,
        "horizon_label": _HORIZON_LABEL[horizon],
        "direction": direction,
        "count": len(rows),
        "results": rows,
        # Absence of `earnings_soon` is NOT a statement that nothing is due — see
        # _attach_earnings_soon. Saying so explicitly, because the model would otherwise draw the
        # obvious (and wrong) inference from a missing key.
        "events_note": (
            "`earnings_soon` flags a row whose results/ex-dividend date is within 21 days. The "
            "calendar is only cached for symbols someone has already asked about, so its ABSENCE "
            f"means 'not known', not 'nothing due' ({covered}/{len(rows)} of these rows have a "
            "cached calendar). Never tell the user a stock has no upcoming results on the strength "
            "of a missing flag; earnings dates are estimates, so say 'expected around'."),
        "note": (
            "A technical-setup screen ranked by our own model — the "
            + ("RELATIVELY WEAKEST" if weak else "strongest")
            + " setups right now, NOT a guarantee of the move. "
            + ("These are the bottom of the ranking, not confirmed short candidates: many may "
               "still sit near 'Roughly an even chance' — present them as relative weakness "
               "(below key MAs, fading momentum), not predicted declines. " if weak else "")
            + "Bands are qualitative and the model's edge is modest, so many cluster near "
              "'Roughly an even chance'. A row in that band has `direction: null` — the model has "
              "NO directional read on it, so present it as a relative RANKING position and its "
              "real indicators, and never as 'leaning up/down'. For the 'why' behind any name, "
              "call search_news / get_fundamentals on it. Analysis only, not investment advice."),
    }


# --- Sector overview (master-plan-v3 Phase 2) -------------------------------
def _sector_index_performance(sb, instrument_id: int) -> dict:
    """Recent 1-week / 1-month % change for a sector index from its cached price_history."""
    rows = (sb.table("price_history").select("date,close")
            .eq("instrument_id", instrument_id)
            .order("date", desc=True).limit(30).execute().data or [])
    closes = [float(r["close"]) for r in rows if r["close"] is not None]
    if not closes:
        return {}
    latest = closes[0]

    def _chg(n: int) -> float | None:
        return (round((latest - closes[n]) / closes[n] * 100, 2)
                if len(closes) > n and closes[n] else None)

    return {"as_of": rows[0]["date"], "index_close": round(latest, 2),
            "change_1w_pct": _chg(5), "change_1m_pct": _chg(21)}


def _sector_median_pe(sb, sector: str) -> dict:
    """Median P/E across the sector's cached constituents — the IP-safe stand-in for NSE's
    (datacenter-blocked) index-level P/E. Latest fundamentals row per instrument; needs >=3."""
    import statistics

    # is_stock() is an ALLOWLIST. This read used to ask `!= 'sector_index'` — the denylist CLAUDE.md
    # records as recurring, and the last one left in the repo. Harmless only by accident (indices
    # and funds carry a NULL sector, so the .eq() above excluded them anyway); one tagged row of a
    # new instrument_type would have quietly joined the sector's P/E constituents. (BUGS L10.)
    inst = (sb.table("instruments").select("id,instrument_type")
            .eq("sector", sector).execute().data or [])
    ids = [r["id"] for r in inst if is_stock(r)]
    if not ids:
        return {"constituents_with_pe": 0}
    fr = (sb.table("fundamentals").select("instrument_id,pe_ratio,fetched_at")
          .in_("instrument_id", ids).order("fetched_at", desc=True).execute().data or [])
    latest_pe: dict[int, float] = {}
    for r in fr:                                      # desc order → first seen per id is newest
        iid = r["instrument_id"]
        if iid in latest_pe or r["pe_ratio"] is None:
            continue
        latest_pe[iid] = float(r["pe_ratio"])
    vals = [v for v in latest_pe.values() if v > 0]   # ignore negative/zero (loss-making) P/E
    if len(vals) < 3:
        return {"constituents_with_pe": len(vals)}
    return {"sector_median_pe": round(statistics.median(vals), 1),
            "constituents_with_pe": len(vals)}


def _sector_movers(sb, sector: str, horizon: str, n: int = 3) -> dict:
    """Top gainers / losers among the sector's constituents from the nightly market_scan."""
    latest = (sb.table("market_scan").select("as_of_date")
              .eq("horizon", horizon).ilike("sector", sector)
              .order("as_of_date", desc=True).limit(1).execute().data)
    if not latest:
        return {}
    as_of = latest[0]["as_of_date"]
    rows = (sb.table("market_scan")
            .select("symbol,change_pct,confidence_band,price,rsi_14,above_ma_50,above_ma_200")
            .eq("horizon", horizon).ilike("sector", sector)
            .eq("as_of_date", as_of).execute().data or [])
    rows = [r for r in rows if r.get("change_pct") is not None]
    if not rows:
        return {}
    rows.sort(key=lambda r: r["change_pct"], reverse=True)
    return {"movers_as_of": as_of, "top_gainers": rows[:n],
            "top_losers": list(reversed(rows[-n:])) if len(rows) > n else []}


def get_sector_overview(sector: str, horizon: str = "6m") -> dict[str, Any]:
    """Sector-level view for an NSE sectoral index (Bank, IT, Pharma, Auto, FMCG, ...).

    A sector index is just a price series, so this reuses the SAME calibrated model as
    get_prediction (band + real indicators), and adds: recent 1w/1m index performance, a
    sector median P/E computed from cached constituents (the free stand-in for NSE's
    datacenter-blocked index P/E), and the top constituent movers from the nightly scan.

    Hard rule carries over: a qualitative BAND for the sector's direction, never a percentage.
    """
    from data_pipeline.sectors import registry, resolve_sector, sector_index

    horizon = horizon if horizon in _HORIZON_LABEL else "6m"
    canonical = resolve_sector(sector)
    idx = sector_index(canonical) if canonical else None
    if not idx:
        covered = sorted({r["sector"] for r in registry()})
        return {"sector": sector, "error": "sector not covered",
                "covered_sectors": covered,
                "note": "Ask about one of the covered sectors, or a specific stock."}

    from prediction_engine.infer import predict
    sb = get_supabase()

    pred = predict(idx["symbol"], horizon=horizon)   # ingests the index on first sight if needed
    instrument_id = get_instrument_id(idx["symbol"])
    perf = _sector_index_performance(sb, instrument_id) if instrument_id else {}
    pe = _sector_median_pe(sb, canonical)
    movers = _sector_movers(sb, canonical, horizon)

    out: dict[str, Any] = {
        "sector": canonical,
        "index_name": idx["label"],
        "index_symbol": idx["symbol"],
        "horizon": horizon,
        "horizon_label": _HORIZON_LABEL[horizon],
        "band": pred.get("band"),
        # None inside the even-chance band (infer._lean). The note MUST travel with it: a bare null
        # is an invitation to fill the gap, which is exactly the manufactured lean we removed.
        "direction": pred.get("direction"),
        **({"direction_note": pred["direction_note"]} if pred.get("direction_note") else {}),
        "indicators": pred.get("indicators"),
        "as_of": pred.get("as_of"),
        **perf,
        **pe,
        **movers,
        "note": ("Sector view for the "
                 + idx["label"] + " index — the band is a qualitative directional view (no "
                 "forecast %). The sector P/E is a MEDIAN across the constituents we've cached "
                 "(a free proxy for NSE's index P/E, which is blocked from our servers). Movers "
                 "are the day's biggest constituent moves from the nightly screen. Analysis only."),
    }
    if pred.get("error"):
        out["band_note"] = f"directional band unavailable: {pred['error']}"
    return out


# --- master-plan-v4 · Feature 1: portfolio-level view ------------------------
MAX_HOLDINGS = 50        # bound the fan-out: one question must not trigger an unbounded scan
_STALE_DAYS = 14         # how far back to look for a holding's most recent cached close

# value-investing.md Tier 3 — Graham's diversification guidance, as thresholds the payload STATES
# rather than thresholds the model invents. These are advice; MAX_HOLDINGS above is a fan-out bound
# and means something entirely different. Below ~10 names one bad pick dominates the outcome; much
# above ~30 you are tracking an index at retail cost and fees.
MIN_HOLDINGS_ADVISED = 10
MAX_HOLDINGS_ADVISED = 30
POSITION_CAP_PCT = 20.0  # no single stock much beyond a fifth of the book
SECTOR_CAP_PCT = 25.0    # nor a single sector beyond a quarter of it


def _diversification(priced: list[dict], exposure: list[dict]) -> dict[str, Any]:
    """Graham's diversification rules, applied to the book — and WHY it fails, not just that it does.

    The tool could already say a portfolio was concentrated (HHI, top-3 weight). What it could not
    say was what to DO about it, because "HHI 3100" is not a reason. Each entry in `reasons` names
    the specific breach with the figure behind it.

    Computed over PRICED holdings only — the same basis as every other weight in this payload, since
    an unvaluable holding has no weight to contribute. The note says so rather than leaving the user
    to assume the count includes everything they own.
    """
    reasons: list[str] = []
    n = len(priced)

    if n < MIN_HOLDINGS_ADVISED:
        reasons.append(
            f"only {n} holding(s) with a value — below the ~{MIN_HOLDINGS_ADVISED} a defensive "
            f"investor would spread across, so a single bad pick moves the whole book")
    elif n > MAX_HOLDINGS_ADVISED:
        reasons.append(
            f"{n} holdings — beyond ~{MAX_HOLDINGS_ADVISED} you are effectively tracking an index, "
            f"but paying to pick stocks and having to follow all of them")

    heavy = [h for h in priced if h["weight_pct"] > POSITION_CAP_PCT]
    for h in heavy:
        reasons.append(
            f"{h['symbol']} alone is {h['weight_pct']}% of the book — above the ~"
            f"{POSITION_CAP_PCT:g}% a single position would normally be held to, however good "
            f"the company is")

    for b in exposure:
        if b["sector"] != "Untagged" and b["weight_pct"] > SECTOR_CAP_PCT:
            names = ", ".join(b["symbols"])
            reasons.append(
                f"{b['weight_pct']}% of the book sits in {b['sector']} ({names}) — above the ~"
                f"{SECTOR_CAP_PCT:g}% cap; those are one bet, not {b['holdings']} separate ones")

    return {
        "adequately_diversified": not reasons,
        "holdings_counted": n,
        "reasons": reasons,
        "guidance": {
            "holdings": f"{MIN_HOLDINGS_ADVISED}-{MAX_HOLDINGS_ADVISED}",
            "max_position_pct": POSITION_CAP_PCT,
            "max_sector_pct": SECTOR_CAP_PCT,
        },
        "note": ("Graham's defensive diversification rules. Computed over the holdings that could be "
                 "VALUED (see `unvaluable`) — the same basis as every weight above. These are rules "
                 "of thumb about risk, not instructions to trade."),
    }


def _holding_prices(sb, symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Latest cached close per symbol, in ONE round-trip. {symbol: {price, as_of, sector}}.

    Deliberately NOT live_quote(): that is one network call per symbol, so a 30-stock portfolio
    would fan out into 30 fetches on the chat path. The daily cron keeps every cached instrument
    current, so the settled close is both cheap and honest — the payload dates it, and the
    system prompt makes the model say which close it used.
    """
    if not symbols:
        return {}
    rows = (sb.table("instruments").select("id,symbol,sector,instrument_type")
            .in_("symbol", symbols).execute().data or [])

    # A holding the user has never ASKED about has no instruments row: upsert_holding resolves the
    # symbol but doesn't fetch its prices. Without this, a brand-new user's entire portfolio came
    # back "no cached price" — the tool technically worked and told them nothing. Ingest the
    # stragglers on demand (the same fetch-live-then-cache rule as every other tool), bounded by
    # MAX_HOLDINGS so one question can never trigger an unbounded crawl. A FUND (symbol 'MF:<code>')
    # is ingested via the NAV fetcher, NOT yfinance — ingest_symbol would 404 on a scheme code.
    known = {r["symbol"] for r in rows}
    for symbol in [s for s in symbols if s not in known]:
        try:
            if symbol.upper().startswith("MF:"):
                from data_pipeline.ingest_funds import ingest_fund
                ingest_fund(symbol)
            else:
                ingest_symbol(symbol)
        except Exception:
            continue                 # a delisted/bogus holding must not sink the whole overview
    if len(known) < len(symbols):
        rows = (sb.table("instruments").select("id,symbol,sector,instrument_type")
                .in_("symbol", symbols).execute().data or [])

    by_id = {r["id"]: r for r in rows}
    if not by_id:
        return {}

    # One query for everyone's recent candles, then keep the newest per instrument. A per-symbol
    # `.limit(1)` would be N round-trips; an unbounded `.in_()` would pull every candle ever.
    cutoff = last_completed_session() - dt.timedelta(days=_STALE_DAYS)
    candles = (sb.table("price_history").select("instrument_id,date,close")
               .in_("instrument_id", list(by_id))
               .gte("date", cutoff.isoformat()).execute().data or [])

    latest: dict[int, dict] = {}
    for c in candles:
        if c["close"] is None:
            continue
        best = latest.get(c["instrument_id"])
        if best is None or c["date"] > best["date"]:
            latest[c["instrument_id"]] = c

    out: dict[str, dict[str, Any]] = {}
    for iid, row in by_id.items():
        hit = latest.get(iid)
        if hit:
            out[row["symbol"]] = {"price": float(hit["close"]), "as_of": hit["date"],
                                  "sector": row.get("sector"),
                                  "instrument_type": row.get("instrument_type") or "stock"}
    return out


def get_portfolio_overview(user_id: str | None = None) -> dict[str, Any]:
    """Whole-portfolio view for the SIGNED-IN user: P&L, sector exposure, concentration.

    `user_id` is injected by the orchestrator from the session — it is NOT a parameter Gemini can
    supply (see ACTIVE_DECLARATIONS: the schema has no properties at all). That is the security
    boundary: if the model could pass a user_id, "show me alice@example.com's portfolio" — typed
    by a user or smuggled in via a prompt injection in a news headline — would simply work.

    Answers "how diversified am I really?", which no per-stock tool can: it needs every holding at
    once. Prices are the latest CACHED closes (see _holding_prices), dated in the payload.
    """
    from db import portfolio

    if not user_id:
        return {"error": "not signed in",
                "note": ("This user has no portfolio available — they are not signed in. Say so "
                         "and invite them to sign in and add holdings. Do NOT invent a portfolio.")}

    holdings = portfolio.list_holdings(user_id)
    if not holdings:
        return {"holdings_count": 0,
                "note": ("This user is signed in but has saved no holdings yet. Say so and invite "
                         "them to add some. Do NOT invent a portfolio.")}

    holdings = holdings[:MAX_HOLDINGS]
    prices = _holding_prices(get_supabase(), [h["symbol"] for h in holdings])

    priced: list[dict[str, Any]] = []       # STOCKS only — these drive the HHI / sector exposure
    funds: list[dict[str, Any]] = []        # v6 §4: valued, but a diversified fund is not one bet
    incomplete: list[dict[str, Any]] = []
    for h in holdings:
        symbol = h["symbol"]
        quote = prices.get(symbol)
        qty, cost = h.get("quantity"), h.get("avg_buy_price")
        # A holding may be saved without a quantity/price (the user just tracks the name), and a
        # symbol may have no cached candle yet. Either way it CANNOT be valued — so it is reported
        # separately rather than silently dropped, which would understate every weight below.
        if quote is None or not qty or cost is None:
            incomplete.append({"symbol": symbol, "quantity": qty, "avg_buy_price": cost,
                               "reason": "no cached price" if quote is None else "no quantity/cost saved"})
            continue
        qty, cost = float(qty), float(cost)
        value, invested = qty * quote["price"], qty * cost
        entry = {
            "symbol": symbol,
            "quantity": qty,
            "avg_buy_price": round(cost, 2),
            "price": round(quote["price"], 2),
            "price_as_of": quote["as_of"],
            "sector": quote.get("sector"),
            "invested": round(invested, 2),
            "market_value": round(value, 2),
            "unrealized_pnl": round(value - invested, 2),
            "unrealized_pnl_pct": round((value / invested - 1) * 100, 2) if invested else None,
        }
        # That position's OWN horizon/risk (M22), when the user set one. Present per ROW because
        # they legitimately differ — a swing trade and a five-year hold in the same book must not be
        # reviewed on one horizon. Absent means "follows their default", never "long-term".
        for pref in ("horizon", "risk_tolerance"):
            if h.get(pref):
                entry[pref] = h[pref]
        # A mutual fund is itself a diversified basket — folding it into the single-stock HHI would
        # score a well-diversified fund as one concentrated position, the OPPOSITE of the truth. So
        # funds are valued into the P&L totals but held out of the concentration maths, and the
        # payload says so rather than leaving the user to assume it was included.
        if (quote.get("instrument_type") == "mutual_fund"
                or symbol.upper().startswith("MF:")):
            entry["price"] = None                      # a fund is priced by NAV, not a "price"
            entry["nav"] = round(quote["price"], 2)
            funds.append(entry)
        else:
            priced.append(entry)

    stock_total = sum(h["market_value"] for h in priced)
    fund_total = sum(f["market_value"] for f in funds)
    total_value = stock_total + fund_total
    total_invested = sum(h["invested"] for h in priced) + sum(f["invested"] for f in funds)
    # Nothing valued at all (no cached price anywhere, or a zero/garbage close) — say so, don't
    # divide by zero. A book of only funds is NOT this case: it's valued, just with no stock HHI.
    if total_value <= 0:
        return {"holdings_count": len(holdings), "unvaluable": incomplete + priced + funds,
                "note": ("None of this user's holdings could be valued (no cached price, or no "
                         "quantity/average cost saved). Say exactly that — do not estimate.")}

    # Each holding's share of the WHOLE book (stocks + funds), for the P&L view.
    for h in priced + funds:
        h["weight_pct"] = round(h["market_value"] / total_value * 100, 2)
    priced.sort(key=lambda h: h["weight_pct"], reverse=True)
    funds.sort(key=lambda f: f["weight_pct"], reverse=True)

    out: dict[str, Any] = {
        "holdings_count": len(priced) + len(funds),
        "holdings": priced,
        "totals": {
            "invested": round(total_invested, 2),
            "current_value": round(total_value, 2),
            "unrealized_pnl": round(total_value - total_invested, 2),
            "unrealized_pnl_pct": (round((total_value / total_invested - 1) * 100, 2)
                                   if total_invested else None),
        },
        "unvaluable": incomplete,          # never silently dropped — they'd skew every weight
        "note": ("Portfolio view from the user's SAVED holdings, valued at the latest cached "
                 "closes/NAVs (each dated in `price_as_of`) — not live prices. HHI is a 0-10000 "
                 "concentration score over DIRECTLY-HELD STOCKS only. Analysis only, not advice."),
    }

    # Per-holding horizon/risk (M22): flag it explicitly, because reviewing a mixed book on one
    # horizon is exactly the error the per-holding setting exists to prevent — and a row WITHOUT a
    # horizon means "their default", not long-term.
    with_prefs = [h["symbol"] for h in priced + funds if h.get("horizon") or h.get("risk_tolerance")]
    if with_prefs:
        out["preferences_note"] = (
            f"{len(with_prefs)} holding(s) carry their OWN horizon/risk ({', '.join(with_prefs)}) — "
            "judge each of those on its own horizon, never on one horizon for the whole book. A "
            "holding with no `horizon`/`risk_tolerance` field follows the user's saved default; say "
            "that rather than assuming a horizon for it.")

    # Funds (v6 §4): valued into the totals, reported separately, and DELIBERATELY excluded from the
    # single-stock concentration maths below — a diversified fund is not one concentrated bet.
    if funds:
        out["funds"] = funds
        out["funds_note"] = (
            f"{len(funds)} mutual-fund holding(s), {round(fund_total / total_value * 100, 1)}% of "
            "the book, are valued at their latest NAV but held OUT of the stock concentration/HHI "
            "below — each fund is itself a diversified basket. Overlap between a fund's underlying "
            "holdings and a directly-held stock is NOT checked here (that data isn't in the free "
            "feed) — say so rather than implying the book has no overlap.")

    # Stock concentration — only over the directly-held STOCKS, weighted within the stock sleeve so
    # the HHI answers "how concentrated are your single-stock bets?" without funds diluting it.
    if priced and stock_total > 0:
        for h in priced:
            h["stock_weight_pct"] = round(h["market_value"] / stock_total * 100, 2)
        buckets: dict[str, dict[str, Any]] = {}
        for h in priced:
            key = h["sector"] or "Untagged"
            b = buckets.setdefault(key, {"sector": key, "market_value": 0.0, "symbols": []})
            b["market_value"] += h["market_value"]
            b["symbols"].append(h["symbol"])
        exposure = sorted(buckets.values(), key=lambda b: b["market_value"], reverse=True)
        for b in exposure:
            b["weight_pct"] = round(b["market_value"] / stock_total * 100, 2)
            b["market_value"] = round(b["market_value"], 2)
            b["holdings"] = len(b["symbols"])

        weights = [h["stock_weight_pct"] / 100 for h in priced]
        hhi = round(sum(w * w for w in weights) * 10000)     # 0-10000; 10000 = a single stock
        overlaps = [f"{b['holdings']} of {len(priced)} stocks are {b['sector']} "
                    f"({b['weight_pct']}% of the stock sleeve)"
                    for b in exposure if b["holdings"] >= 2 and b["sector"] != "Untagged"]
        # _diversification reads h["weight_pct"]; over the stock sleeve it must see stock weights.
        stock_view = [{**h, "weight_pct": h["stock_weight_pct"]} for h in priced]
        out["sector_exposure"] = exposure
        out["concentration"] = {
            "basis": "directly-held stocks only (funds excluded)",
            "top_holding": priced[0]["symbol"],
            "top_holding_pct": priced[0]["stock_weight_pct"],
            "top3_pct": round(sum(h["stock_weight_pct"] for h in priced[:3]), 2),
            "hhi": hhi,
            "reading": ("concentrated" if hhi >= 2500 else
                        "moderately concentrated" if hhi >= 1500 else "reasonably spread"),
        }
        out["diversification"] = _diversification(stock_view, exposure)
        out["overlapping_sector_bets"] = overlaps
    return out


# --- fund returns over ANY horizon / date range (BUGS M15) ------------------
# fund_details precomputes 1y/3y/5y CAGR only. To answer "10-year return", "return since 2019", or
# "since inception", we compute the CAGR on demand from the NAV series cached in price_history —
# with TWO targeted point reads (the NAV nearest each endpoint), NOT a full-series load (Supabase
# silently truncates >1000 rows and 20y of NAV is ~5000). If the cached window is too shallow for
# the horizon, the fund is re-fetched once at full depth (ingest_fund force=True) and retried.
_INCEPTION_WORDS = frozenset({"inception", "since inception", "since_inception", "sinceinception",
                              "max", "all", "lifetime", "launch", "start", "everything"})
_HORIZON_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(y|yr|yrs|year|years|m|mo|month|months)\s*$", re.I)


def _horizon_years(horizon: str) -> float | None:
    """'10y' / '7 years' / '6m' → float years. None if it isn't a plain duration."""
    m = _HORIZON_RE.match(horizon or "")
    if not m:
        return None
    val = float(m.group(1))
    return val / 12 if m.group(2).lower().startswith("m") else val


def _years_label(years: float) -> str:
    if years >= 1 and float(years).is_integer():
        return f"{int(years)}-year"
    if years >= 1:
        return f"{round(years, 1)}-year"
    return f"{int(round(years * 12))}-month"


def _nav_near(sb, instrument_id: int, date_iso: str | None = None,
              earliest: bool = False) -> tuple[float | None, str | None]:
    """The cached NAV nearest an endpoint: the earliest, the latest, or the one on-or-before a date."""
    q = sb.table("price_history").select("date,close").eq("instrument_id", instrument_id)
    if earliest:
        q = q.order("date", desc=False).limit(1)
    else:
        if date_iso is not None:
            q = q.lte("date", date_iso)
        q = q.order("date", desc=True).limit(1)
    try:
        rows = q.execute().data or []
    except Exception:
        return None, None
    if not rows or rows[0].get("close") in (None, 0):
        return None, None
    return float(rows[0]["close"]), rows[0]["date"]


def _annualise(from_nav: float, to_nav: float, span_years: float) -> float | None:
    """CAGR over the span, as a percent. A sub-year span is a SIMPLE (not annualised) return."""
    if from_nav <= 0 or span_years <= 0:
        return None
    if span_years < 1.0:
        return round((to_nav / from_nav - 1) * 100, 2)
    return round(((to_nav / from_nav) ** (1 / span_years) - 1) * 100, 2)


# Funds this PROCESS has already re-fetched at full depth. "Deepen once and retry" has to be
# enforced by something; without this it was only ever a comment (BUGS H11).
_DEEPENED_FUNDS: set[str] = set()


def _should_deepen(sb, instrument_id: int, code: str, target_iso: str, latest_iso: str) -> bool:
    """Could a full re-fetch actually reach back to `target_iso`? Usually NO — so ask before fetching.

    A cached NAV window that starts after the target has two causes that look identical from the
    database, and only ONE of them is fixable by fetching:

      * the window is OUR cap — the fund was cached under the old 6-year HISTORY_CAP_DAYS and mfapi
        holds more. A re-fetch genuinely deepens it. This is the case BUGS M15 added the retry for.
      * the fund is simply YOUNGER than the horizon — a 2019 fund has no 7-year return, and never
        will. Re-fetching returns byte-identical data.

    The old code couldn't tell them apart and so refetched in BOTH, which meant every fund younger
    than the requested horizon re-pulled its ENTIRE ~20-year NAV history (a fetch plus ~10 batched
    upserts, 11-18s measured) on EVERY question, forever, to learn what it already knew. Across the
    51-fund `suggest_funds` ranking that alone was minutes per turn (BUGS H11).

    So deepen only when it can help, and at most once per fund per process.
    """
    if code in _DEEPENED_FUNDS:
        return False                     # already tried — the history really does stop where it stops
    _, earliest_iso = _nav_near(sb, instrument_id, earliest=True)
    if not earliest_iso or earliest_iso <= target_iso:
        return False                     # the cache already reaches back far enough
    try:
        span_days = (dt.date.fromisoformat(latest_iso)
                     - dt.date.fromisoformat(earliest_iso)).days
    except (TypeError, ValueError):
        return False
    from data_pipeline.ingest_funds import HISTORY_CAP_DAYS, _is_fresh
    if span_days >= HISTORY_CAP_DAYS - 31:
        return False                     # the window IS the current cap; a re-fetch returns the same
    if _is_fresh(instrument_id):
        return False                     # written under the current cap within FRESH_HOURS, so this
                                         # short window is the fund's whole life, not a stale cap
    _DEEPENED_FUNDS.add(code)
    return True


def _fund_return(sb, instrument_id: int, code: str, *, horizon: str | None = None,
                 start: str | None = None, end: str | None = None,
                 allow_fetch: bool = True) -> dict[str, Any] | None:
    """A fund's return over `horizon` ('10y'/'since inception') or an explicit `start`..`end` range.

    Computed live from the cached NAV series — no new data source, checkable. Returns None if nothing
    was asked; otherwise a dict that is honest about what it could and could NOT compute (a fund
    younger than the horizon returns `available: False` with the real reason, never a guessed number).

    `allow_fetch=False` forbids the deepen-and-retry re-fetch, so a caller working inside a
    live-fetch budget gets a purely cache-priced answer (BUGS H10).
    """
    years: float | None = None
    inception = False
    if start or end:
        label = f"{start or 'inception'} → {end or 'latest'}"
    elif horizon:
        h = horizon.strip().lower()
        if h in _INCEPTION_WORDS:
            inception, label = True, "since inception"
        else:
            years = _horizon_years(horizon)
            if years is None:
                return {"requested": horizon, "available": False,
                        "reason": f"couldn't read '{horizon}' as a duration (try e.g. '10y')"}
            label = _years_label(years)
    else:
        return None

    to_nav, to_date = _nav_near(sb, instrument_id, end)
    if to_nav is None:
        return {"requested": label, "available": False, "reason": "no NAV data cached for this fund"}
    to_d = dt.date.fromisoformat(to_date)

    def _from(target_iso: str | None, earliest: bool):
        f_nav, f_date = _nav_near(sb, instrument_id, target_iso, earliest=earliest)
        # The cached window starting AFTER the target has two very different causes, and only one
        # of them is fixable by fetching (see _should_deepen).
        if f_nav is None and allow_fetch and not earliest and target_iso is not None:
            if _should_deepen(sb, instrument_id, code, target_iso, to_date):
                try:
                    from data_pipeline.ingest_funds import ingest_fund
                    ingest_fund(code, force=True)
                except Exception:
                    pass
                f_nav, f_date = _nav_near(sb, instrument_id, target_iso, earliest=False)
        return f_nav, f_date

    if inception:
        from_nav, from_date = _nav_near(sb, instrument_id, earliest=True)
    elif start:
        from_nav, from_date = _from(start, earliest=False)
    else:
        target = (to_d - dt.timedelta(days=round(years * 365.25))).isoformat()
        from_nav, from_date = _from(target, earliest=False)

    if from_nav is None:
        return {"requested": label, "available": False,
                "reason": "the fund's NAV history doesn't reach back that far"}
    from_d = dt.date.fromisoformat(from_date)
    span = (to_d - from_d).days / 365.25
    if years is not None and span < years * 0.9:
        return {"requested": label, "available": False,
                "reason": f"the fund is only ~{round(span, 1)} years old — no {label} return yet"}

    return {"requested": label, "available": True,
            "return_pct": _annualise(from_nav, to_nav, span),
            "annualised": span >= 1.0,
            "from_date": from_date, "to_date": to_date,
            "from_nav": round(from_nav, 4), "to_nav": round(to_nav, 4),
            "span_years": round(span, 2)}


# --- master-plan-v6 §4: mutual funds ----------------------------------------
def _fund_category_peers(sb, category: str | None, exclude_id: int) -> dict[str, Any]:
    """Median 3y/5y CAGR across OTHER cached funds in the same category. {} if <3 known.

    The fund analogue of `_sector_median_pe`: a fund's return is only high or low against its
    category (a debt fund and a small-cap fund are not comparable). Reads the cache only — no
    fetch — so it costs nothing and simply improves as more funds get cached.
    """
    if not category:
        return {}
    try:
        rows = (sb.table("fund_details").select("cagr_3y,cagr_5y,instrument_id")
                .eq("category", category).execute().data or [])
    except Exception:
        return {}
    peers = [r for r in rows if r.get("instrument_id") != exclude_id]
    if len(peers) < 3:
        return {}

    def _median(key: str) -> float | None:
        vals = sorted(float(r[key]) for r in peers if r.get(key) is not None)
        if not vals:
            return None
        mid = len(vals) // 2
        return round((vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2), 2)

    return {"peer_count": len(peers),
            "category_median_cagr_3y": _median("cagr_3y"),
            "category_median_cagr_5y": _median("cagr_5y")}


def _fund_screen(fd: dict, peers: dict) -> dict[str, Any]:
    """A small, HONEST fund screen — NOT Graham's (funds have no P/E in that sense; v6 §4).

    Deliberately modest, and the honesty guards ARE the feature, exactly as in get_value_score:
      - expense_ratio is ALWAYS un-evaluated — the free feed doesn't publish it, and a missing
        input must never read as a pass;
      - a CAGR-vs-category comparison only when ≥3 peers are cached, else un-evaluated;
      - no criterion is invented, and nothing forward-looking is claimed.
    """
    checks: dict[str, Any] = {}
    not_evaluated: list[dict[str, str]] = []

    not_evaluated.append({"criterion": "expense_ratio",
                          "reason": ("not published by AMFI's free NAV feed — a lower expense ratio "
                                     "raises long-run returns, but we cannot verify it here, so it "
                                     "is not scored (never assumed good or bad)")})

    med3 = peers.get("category_median_cagr_3y")
    if med3 is not None and fd.get("cagr_3y") is not None:
        beats = float(fd["cagr_3y"]) >= med3
        checks["cagr_3y_vs_category"] = {
            "pass": beats,
            "fund_cagr_3y": fd["cagr_3y"], "category_median_cagr_3y": med3,
            "note": (f"3-year CAGR {'beats' if beats else 'trails'} the median of "
                     f"{peers.get('peer_count')} cached {fd.get('category')} peers"),
        }
    else:
        not_evaluated.append({"criterion": "cagr_vs_category",
                              "reason": "fewer than 3 same-category funds cached yet, or no 3y CAGR"})

    passed = sum(1 for c in checks.values() if c.get("pass"))
    return {"checks": checks, "passed": passed, "evaluated": len(checks),
            "not_evaluated": not_evaluated,
            "score": (f"passes {passed} of {len(checks)} evaluated check(s)"
                      if checks else "no checks could be evaluated yet"),
            "note": ("Funds are screened on cost and category-relative return, NOT Graham's "
                     "defensive criteria (those are for individual stocks). This bar is modest by "
                     "design; a missing input is never counted as a pass.")}


def get_fund_overview(scheme: str, horizon: str | None = None,
                      start: str | None = None, end: str | None = None) -> dict[str, Any]:
    """NAV, category, CAGRs and a small screen for an Indian mutual fund (master-plan-v6 §4).

    `scheme` may be a fund NAME or an AMFI scheme code. Every name runs through resolve_fund FIRST,
    which — like resolve.py for stocks — REFUSES rather than guesses when the name spans several
    different funds (it returns the candidates to ask about). Where several PLANS of one fund match
    (Direct/Regular × Growth/IDCW), it resolves to the Direct-Growth default and names the plan, so
    a Regular-plan holder is told which plan the figures are for rather than silently misinformed.

    `horizon` (e.g. '10y', '7y', 'since inception') or an explicit `start`..`end` date range
    (ISO 'YYYY-MM-DD') asks for a return over ANY span, computed live from the cached NAV — beyond the
    fixed 1y/3y/5y CAGRs (BUGS M15). It's returned as `requested_return`, honest when the fund is too
    young for the span (available:false, never a guess).

    Facts + a modest screen only — never a forecast. CAGRs are computed from the NAV history (pure
    arithmetic); the expense ratio is reported as un-evaluated because the free feed omits it.
    """
    from data_pipeline import resolve_fund as rf
    from data_pipeline.ingest_funds import ingest_fund

    resolved = rf.resolve_fund(scheme)
    if resolved is None:
        return {"query": scheme, "error": "no mutual fund found matching that name",
                "next_step": ("Ask the user to check the fund name or give the AMFI scheme code. "
                              "Note some funds were renamed (e.g. 'SBI Blue Chip' is now 'SBI Large "
                              "Cap Fund').")}
    if resolved.get("ambiguous"):
        return {"query": scheme,
                "error": f"'{scheme}' matches several different funds — do NOT pick one",
                "candidates": resolved["candidates"],
                "next_step": ("List these funds and ask which one they mean, then call this tool "
                              "again with that exact scheme name or its AMFI code.")}

    code = resolved["amfi_code"]
    instrument_id = ingest_fund(code)
    if instrument_id is None:
        return {"query": scheme, "amfi_code": code,
                "error": "could not fetch NAV data for that scheme right now",
                "next_step": "Tell the user the fund data is temporarily unavailable; try again."}

    sb = get_supabase()
    try:
        fd_rows = (sb.table("fund_details").select("*")
                   .eq("instrument_id", instrument_id).limit(1).execute().data or [])
    except Exception:
        fd_rows = []
    fd = fd_rows[0] if fd_rows else {}

    # Latest NAV from price_history (the same read a stock's latest close uses).
    nav, nav_as_of = _latest_close(sb, instrument_id, rf.symbol_for_code(code))

    peers = _fund_category_peers(sb, fd.get("category"), instrument_id)
    out = {
        "scheme_code": code,
        "scheme_name": fd.get("scheme_name") or resolved.get("scheme_name"),
        "fund_house": fd.get("fund_house"),
        "category": fd.get("category"),
        "scheme_type": fd.get("scheme_type"),
        "plan": fd.get("plan") or resolved.get("plan"),
        "option": fd.get("option") or resolved.get("option"),
        "nav": nav,
        "nav_as_of": nav_as_of or fd.get("nav_as_of"),
        "cagr_1y_pct": fd.get("cagr_1y"),
        "cagr_3y_pct": fd.get("cagr_3y"),
        "cagr_5y_pct": fd.get("cagr_5y"),
        "expense_ratio_pct": None,           # not published — see screen.not_evaluated
        "category_peers": peers or None,
        "screen": _fund_screen(fd, peers),
        "source": "AMFI / mfapi.in",
        "currency": "INR",
        "note": ("Fund facts + a modest screen — NO forecast. CAGRs are annualised returns computed "
                 "from the NAV history, not a prediction of future returns; past performance does "
                 "not guarantee them. The expense ratio is not in the free feed, so it is reported "
                 "as unknown, never guessed. Say plainly it is a real risk to returns we couldn't "
                 "verify here."),
    }
    if resolved.get("plan_note"):
        out["plan_note"] = resolved["plan_note"]
    if resolved.get("alternatives"):
        out["other_plans"] = resolved["alternatives"]

    # A specific span the user asked for (BUGS M15) — computed on demand from the NAV history.
    requested = _fund_return(sb, instrument_id, code, horizon=horizon, start=start, end=end)
    if requested is not None:
        out["requested_return"] = requested
        if requested.get("available") and requested.get("annualised"):
            out["requested_return"]["note"] = ("annualised (CAGR) return over the requested span, "
                                               "computed from the NAV series — past performance, not "
                                               "a forecast")
    return out


# --- fund SUGGESTION (BUGS M14) ---------------------------------------------
# get_fund_overview answers "how is THIS fund doing?"; it cannot answer "which fund should I invest
# in?" because there is no way to ENUMERATE funds — and the model must never invent scheme names.
# suggest_funds fills that gap from a small CURATED universe (data_pipeline/fund_universe.py): real,
# established funds per category, resolved+priced through the SAME cache-first path as a named fund,
# ordered by PAST 5y CAGR, and framed as a shortlist to RESEARCH — never a ranking of what to buy.
MAX_SUGGEST_FUNDS = 10        # bound the display; the curated pool is small either way
DEFAULT_SUGGEST_FUNDS = 5

# A cross-category ranking prices the WHOLE curated pool (~51 funds) before it can name the top 5 —
# truncating the candidate list first would return "the first five in file order", not the top five.
# So the pool stays whole and the COST is bounded instead, two ways (BUGS H10):
#   * the per-fund work is I/O (a few PostgREST round-trips, sometimes an mfapi fetch), so it runs on
#     a small thread pool rather than 51 times in series;
#   * only funds with NO cached NAV at all can force a live fetch, and at most this many per call.
#     A fund that is merely a day STALE is priced from cache — a day-old NAV cannot move a 7-year
#     CAGR, and skipping it would silently drop a real candidate from the ranking.
# The nightly pre-warm (ingest_prices.refresh_cached_symbols) keeps the pool cached, so the steady
# state is zero live fetches.
FUND_FETCH_WORKERS = 8
MAX_COLD_FUND_FETCHES = 12


def _fund_card(scheme: str, horizon: str | None = None, *, allow_fetch: bool = True,
               instrument_id: int | None = None) -> dict[str, Any] | None:
    """Compact facts for ONE curated fund (name, category, plan, NAV, CAGRs), or None.

    Reuses resolve_fund + ingest_fund + fund_details exactly like get_fund_overview, but WITHOUT the
    per-fund screen/category-peer reads — a suggestion list needs the facts, not a verdict per name.
    Returns None (skip, never guess) when a curated name has gone AMBIGUOUS or its NAV can't be
    fetched: the curated list is a candidate pool, not an assertion that every entry still resolves.

    `horizon` (e.g. '10y', 'since inception') additionally computes that span's return on the card so
    a ranking can order by ANY horizon, not only the precomputed 1y/3y/5y (BUGS M15).

    `allow_fetch=False` prices the fund from the CACHE only and returns None if it has none — the
    live-fetch budget a batch ranking spends its network on (BUGS H10). `instrument_id`, when the
    caller already resolved it in a batch, saves the per-fund lookup that budget was meant to avoid.
    """
    from data_pipeline import resolve_fund as rf
    from data_pipeline.ingest_funds import ingest_fund

    resolved = rf.resolve_fund(scheme)
    if not resolved or resolved.get("ambiguous"):
        return None
    code = resolved["amfi_code"]
    if allow_fetch:
        instrument_id = ingest_fund(code)
    elif instrument_id is None:
        instrument_id = get_instrument_id(rf.symbol_for_code(code))
    if instrument_id is None:
        return None

    sb = get_supabase()
    try:
        fd_rows = (sb.table("fund_details").select("*")
                   .eq("instrument_id", instrument_id).limit(1).execute().data or [])
    except Exception:
        fd_rows = []
    fd = fd_rows[0] if fd_rows else {}
    nav, nav_as_of = _latest_close(sb, instrument_id, rf.symbol_for_code(code))
    card = {
        "scheme_code": code,
        "scheme_name": fd.get("scheme_name") or resolved.get("scheme_name"),
        "fund_house": fd.get("fund_house"),
        "category": fd.get("category"),
        "plan": fd.get("plan") or resolved.get("plan"),
        "option": fd.get("option") or resolved.get("option"),
        "nav": nav,
        "nav_as_of": nav_as_of or fd.get("nav_as_of"),
        "cagr_1y_pct": fd.get("cagr_1y"),
        "cagr_3y_pct": fd.get("cagr_3y"),
        "cagr_5y_pct": fd.get("cagr_5y"),
        "expense_ratio_pct": None,        # not in the free feed — reported unknown, never guessed
    }
    if horizon:
        r = _fund_return(sb, instrument_id, code, horizon=horizon)
        card["horizon"] = (r or {}).get("requested", horizon)
        card["horizon_return_pct"] = r.get("return_pct") if r and r.get("available") else None
    return card


def _rank_return(card: dict[str, Any]) -> tuple[int, float]:
    """(tier, value) a fund is ranked on. The PRIMARY figure is the requested-horizon return if one
    was computed, else the 5y CAGR. A fund that HAS it is tier 1; a fund missing it is tier 0 and
    sorts LAST no matter how high a shorter-horizon number it carries — a fund too young for the span
    is never given a fabricated figure that lets it leapfrog (the 'refuse to annualise too-short a
    series' honesty from ingest_funds._cagr). 3y is only a within-the-last-tier tiebreak."""
    primary = card.get("horizon_return_pct") if "horizon_return_pct" in card else card.get("cagr_5y_pct")
    if primary is not None:
        return (1, float(primary))
    for k in ("cagr_5y_pct", "cagr_3y_pct"):
        if card.get(k) is not None:
            return (0, float(card[k]))
    return (0, float("-inf"))


def _sort_by_return(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Descending by (tier, value); Python's stable sort keeps seed order within a tie."""
    return sorted(cards, key=_rank_return, reverse=True)


def _returns_disclaimer(horizon_label: str) -> str:
    return (
        f"These are REAL, established funds, shown in order of their PAST {horizon_label} return "
        "(annualised, computed from NAV history). This is a CURATED set of well-known funds — NOT the "
        "whole ~1,000-fund market, which a free feed can't rank — so read it as 'strong past "
        "performers among established funds', not 'the top funds in India'. Past performance does NOT "
        "predict future returns, higher past return usually means higher risk, and this is NOT advice "
        "to buy any of them. Figures are the Direct-Growth plan; the expense ratio is not in the free "
        "feed, so it is UNKNOWN for every fund — a real, unverified cost to returns. For a full look at "
        "any one, call get_fund_overview on it."
    )

_PORTFOLIO_DISCLAIMER = (
    "These are REAL, established funds in this category, shown in order of their PAST 5-year "
    "annualised return (CAGR). Past performance does NOT predict future returns, and this is NOT a "
    "recommendation, a ranking of 'the best', or advice to buy any of them — it is a starting "
    "shortlist to research. No forward-looking view is made for any fund (deliberately: get_prediction, "
    "the only forecasting tool, does not cover funds). Figures are for the Direct-Growth plan; the "
    "same fund's Regular plan returns a little less after distributor fees. The expense ratio is not "
    "published by the free data feed, so it is UNKNOWN for every fund here — a real cost to returns we "
    "could not verify. Tell the user to check a couple of these themselves (or ask for a full "
    "get_fund_overview on any one) before deciding, and never present this as a buy list."
)


def _cached_fund_ids(codes: list[str]) -> dict[str, int]:
    """{amfi_code: instrument_id} for the codes already in `instruments` — ONE batched round-trip.

    Asking per fund (get_instrument_id × 51) is what made the ranking's *cheap* half slow too.
    """
    from data_pipeline import resolve_fund as rf

    symbols = {rf.symbol_for_code(c): c for c in codes}
    found: dict[str, int] = {}
    keys = list(symbols)
    try:
        for i in range(0, len(keys), 200):
            rows = (get_supabase().table("instruments").select("id,symbol")
                    .in_("symbol", keys[i:i + 200]).execute().data or [])
            for r in rows:
                code = symbols.get(r.get("symbol"))
                if code:
                    found[code] = r["id"]
    except Exception:
        return {}
    return found


def _collect_cards(pairs: list[tuple[str, str]], horizon: str | None,
                   limit: int) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Compact cards for (code, display_name) seeds, cache-first. Returns (cards, coverage).

    The whole seed list is priced — a ranking that dropped candidates to save time would answer a
    different question ("the best of the ones that happened to be cached"). What is bounded instead
    is the NETWORK: cached funds are priced from cache, and only funds with no cached NAV at all can
    spend the per-call live-fetch budget. `coverage` reports what that cost the answer, so the caller
    can say so out loud rather than quietly ranking a subset (BUGS H10).
    """
    from concurrent.futures import ThreadPoolExecutor

    seeds = list(pairs)
    cached = _cached_fund_ids([c for c, _ in seeds])
    budget = MAX_COLD_FUND_FETCHES
    plan: list[tuple[str, str, bool]] = []          # (code, display_name, allow_fetch)
    skipped = 0
    for code, display_name in seeds:
        if code in cached:
            plan.append((code, display_name, False))
        elif budget > 0:
            budget -= 1
            plan.append((code, display_name, True))
        else:
            skipped += 1

    def _one(item: tuple[str, str, bool]) -> dict[str, Any] | None:
        code, display_name, allow_fetch = item
        try:   # a single fund's feed hiccup must never take down the whole ranking
            card = _fund_card(code, horizon=horizon, allow_fetch=allow_fetch,
                              instrument_id=cached.get(code))
        except Exception as e:
            print(f"[suggest_funds] {code}: {e}")   # never silent — a swallowed error here just
            return None                            # shortens the pool, which `coverage` reports
        if card and not card.get("scheme_name"):   # un-migrated DB has no fund_details name
            card["scheme_name"] = display_name
        return card

    if plan:
        with ThreadPoolExecutor(max_workers=min(FUND_FETCH_WORKERS, len(plan))) as pool:
            results = list(pool.map(_one, plan))   # ordered, so a tie keeps the curated seed order
    else:
        results = []

    cards = [c for c in results if c]
    coverage = {"candidates": len(seeds), "priced": len(cards),
                "not_priced": len(seeds) - len(cards), "awaiting_cache": skipped}
    return cards, coverage


def _note_coverage(out: dict[str, Any], coverage: dict[str, int]) -> None:
    """Stamp how much of the candidate pool was actually priced — and SAY SO when it wasn't all of it.

    A ranking is only as honest as the pool it ranked. If some candidates couldn't be priced this
    call (no cached NAV and the live-fetch budget spent, or a feed hiccup), the result is "the best
    of the ones we could price", and the payload has to admit that rather than present a top-5 as if
    it came from the whole list — the same rule scan_market's `events_note` follows for a partially
    cached calendar.
    """
    out["coverage"] = coverage
    if coverage.get("not_priced"):
        out["coverage_note"] = (
            f"Ranked {coverage['priced']} of {coverage['candidates']} curated candidates — "
            f"{coverage['not_priced']} could not be priced on this call (not cached yet). "
            "Say so: this is the best of what could be priced, not the whole curated list. "
            "Asking again shortly will cover more as the cache fills."
        )


def suggest_funds(category: str | None = None, limit: int = DEFAULT_SUGGEST_FUNDS,
                  horizon: str | None = None, basis: str | None = None,
                  user_id: str | None = None) -> dict[str, Any]:
    """REAL funds ranked by PAST return, or tailored to the user's portfolio (BUGS M14/M15).

    Two modes, and the DEFAULT is the neutral one:
      * `basis='returns'` (default) — rank real, established funds by PAST return, highest first. With
        a `category` it ranks within it; WITHOUT one it ranks ACROSS all categories ("which funds
        returned the most?"). `horizon` picks the span ('5y' default, '10y', 'since inception', …).
        NO portfolio framing — the payload instead OFFERS a portfolio-tailored list as a next step.
      * `basis='portfolio'` — pick a category that DIVERSIFIES the signed-in user's concentration and
        list its funds. Use this only when the user asks for picks *for them / their portfolio*.

    `user_id` is injected by the orchestrator (USER_SCOPED_TOOLS); the model cannot supply it, so a
    portfolio read can never touch another user's book. FACTS ONLY — no band, no buy-list, past ≠
    future; the expense ratio is reported unknown, figures are Direct-Growth.
    """
    from data_pipeline import fund_universe as fu

    try:
        limit = max(1, min(int(limit or DEFAULT_SUGGEST_FUNDS), MAX_SUGGEST_FUNDS))
    except (TypeError, ValueError):
        limit = DEFAULT_SUGGEST_FUNDS

    mode = "portfolio" if (basis or "").strip().lower() == "portfolio" else "returns"

    # --- portfolio-tailored mode (explicit) ---------------------------------
    if mode == "portfolio":
        overview = get_portfolio_overview(user_id=user_id) if user_id else None
        primary, others, gap_basis = fu.categories_for_portfolio(overview)
        raw, coverage = _collect_cards(fu.CURATED_FUNDS.get(primary, []), None, limit)
        shortlist = _sort_by_return(raw)[:limit]
        out: dict[str, Any] = {
            "mode": "portfolio", "category": primary, "basis": gap_basis,
            "ordered_by": "past 5-year CAGR (funds without a full 5-year history last)",
            "count": len(shortlist), "funds": shortlist, "also_consider": others or None,
            "source": "AMFI / mfapi.in", "currency": "INR", "disclaimer": _PORTFOLIO_DISCLAIMER,
        }
        _note_coverage(out, coverage)
        if not shortlist:
            out["error"] = "could not fetch NAV data for any fund in this category right now"
        return out

    # --- returns-ranking mode (default) -------------------------------------
    horizon_label = _years_label(_horizon_years(horizon)) if _horizon_years(horizon or "") \
        else ("since-inception" if horizon else "5-year")
    if category:
        # resolve_scope, not resolve_category: "equity" / "all" name a BREADTH, not one of the eight
        # curated categories, and answering those with "not a category I keep a list for" was a
        # refusal of a perfectly answerable question (BUGS M16).
        primary, pairs, scope = fu.resolve_scope(category)
        if pairs is None:
            return {"query": category,
                    "error": f"'{category}' isn't a fund category I keep a curated list for",
                    "known_categories": fu.category_names(),
                    "next_step": ("Ask which of the known categories the user wants, or — if they "
                                  "named a specific fund — call get_fund_overview with that name.")}
    else:
        primary = None
        pairs = [(code, name) for code, name, _cat in fu.all_curated()]
        scope = "curated funds across all categories"

    raw, coverage = _collect_cards(pairs, horizon, limit)
    shortlist = _sort_by_return(raw)[:limit]

    out = {
        "mode": "returns",
        "category": primary,               # None => ranked across all categories
        "scope": scope,
        "horizon": horizon_label,
        "ordered_by": f"past {horizon_label} return, highest first"
                      + ("" if horizon else " (annualised 5-year CAGR)"),
        "count": len(shortlist),
        "funds": shortlist,
        "portfolio_offer": ("Want funds picked for YOUR portfolio instead of a return ranking? "
                            "I can suggest funds that diversify your current holdings — just ask, "
                            "or call suggest_funds with basis='portfolio'."),
        "source": "AMFI / mfapi.in",
        "currency": "INR",
        "disclaimer": _returns_disclaimer(horizon_label),
    }
    _note_coverage(out, coverage)
    if not shortlist:
        out["error"] = "could not fetch NAV data for these funds right now"
        out["next_step"] = "Tell the user fund data is temporarily unavailable; try again shortly."
    return out


# --- master-plan-v6 §2: batch comparison ------------------------------------
MIN_COMPARE_SYMBOLS = 2
MAX_COMPARE_SYMBOLS = 5   # bounds the fan-out: one question must never trigger an unbounded crawl

# What a side-by-side actually needs. Each maps to data ANOTHER tool already fetches and caches —
# this tool adds no data source, it removes round-trips.
COMPARE_ASPECTS = ("valuation", "quality", "momentum", "value_screen")


def _coerce_symbol_list(symbols: Any) -> list[str]:
    """Accept what the model actually sends: a list, or one comma/'vs'-separated string.

    Gemini is inconsistent about array parameters — the same question yields `["INFY","TCS"]` on
    one turn and `"INFY, TCS"` or `"INFY vs TCS"` on the next. Rejecting the string form would
    turn a formatting quirk into a failed answer, and the model's recovery from that is usually to
    fall back to N single-symbol calls, i.e. exactly the behaviour this tool exists to replace.

    `and` is handled LAST and only as a fallback, because it is the one separator here that also
    occurs INSIDE Indian company names: splitting on it unconditionally turned "Procter and Gamble
    vs HUL" into three names, and "Larsen and Toubro" into two. The unambiguous separators are
    tried first; "and" is only consulted when they produced a single name, which keeps
    "INFY and TCS" working without breaking a company that has a conjunction in its name.
    (BUGS M8.)
    """
    if isinstance(symbols, str):
        parts = re.split(r"\s*(?:,|/|\bvs\.?\b|\bversus\b)\s*", symbols, flags=re.I)
        parts = [p for p in (p.strip() for p in parts) if p]
        if len(parts) < 2:
            parts = re.split(r"\s*\band\b\s*", symbols, flags=re.I)
    elif isinstance(symbols, (list, tuple)):
        parts = [str(s) for s in symbols]
    else:
        parts = []
    return [p.strip() for p in parts if p and p.strip()]


def _momentum_row(symbol: str) -> dict[str, Any]:
    """Compact momentum facts for one symbol, from the SAME cached candles get_prediction reads.

    Deliberately no band and no model call. A comparison is a FACT table — the moment it carried a
    directional band per name it would be five forward-looking claims in one payload, ranked, which
    reads as a recommendation however it is worded. get_prediction stays the only tool allowed to
    look forward, and the model can call it for whichever name the user then asks about.
    """
    from prediction_engine.features import latest_indicator_snapshot
    from prediction_engine.infer import _load_ohlcv   # cache-first + refresh-if-stale, as predict()

    df = _load_ohlcv(symbol)
    if df is None or df.empty:
        return {"error": "no price history cached"}

    snapshot = latest_indicator_snapshot(df)
    close = df["close"]

    def _ret(sessions: int) -> float | None:
        if len(close) <= sessions or close.iloc[-sessions - 1] == 0:
            return None
        return round((close.iloc[-1] / close.iloc[-sessions - 1] - 1) * 100, 2)

    return {
        "price": snapshot.get("price"),
        "as_of": str(df["date"].iloc[-1]),
        "rsi_14": snapshot.get("rsi_14"),
        "above_ma_50": snapshot.get("above_ma_50"),
        "above_ma_200": snapshot.get("above_ma_200"),
        "macd_state": snapshot.get("macd_state"),
        "return_1m_pct": _ret(21),
        "return_3m_pct": _ret(63),
        "return_1y_pct": _ret(252),
    }


def compare_symbols(symbols: Any, aspects: Any = None) -> dict[str, Any]:
    """Side-by-side comparison of 2-5 Indian-listed companies in ONE call (master-plan-v6 §2).

    This is a correctness fix as much as a convenience. Comparing three names used to mean the
    model issuing 3-9 single-symbol tool calls inside one MAX_TOOL_ITERATIONS budget: expensive,
    and fragile in a way that fails QUIETLY — run out of iterations and the answer arrives having
    compared two of the three, with nothing in the text admitting the third was dropped.

    It adds NO new data source. Every figure comes from the per-symbol tools' own cache-first
    fetchers (get_fundamentals, get_value_score, and the candles get_prediction reads), so a warm
    symbol costs a DB read and a cold one costs exactly what asking about it directly would.

    Two guards carried over from the single-symbol path, both load-bearing here:

    * EVERY name is resolved BEFORE anything is fetched, and if any one of them is ambiguous or
      retired the whole call refuses. Comparing the four names that resolved and silently dropping
      the fifth would produce a confident ranking that answers a question nobody asked — the
      multi-symbol version of CLAUDE.md's worst outcome.
    * `company_name` is stamped per ROW. model._dispatch only stamps a top-level `symbol`, so
      without this a comparison would be the one payload in the system carrying no evidence of
      WHICH companies it resolved to — and a wrong-but-real ticker returns a perfectly healthy row.
    """
    requested = _coerce_symbol_list(symbols)
    if len(requested) < MIN_COMPARE_SYMBOLS:
        return {"error": f"compare_symbols needs at least {MIN_COMPARE_SYMBOLS} symbols",
                "received": requested,
                "next_step": "Ask the user which companies to compare, or use the single-symbol "
                             "tools if they only named one."}
    if len(requested) > MAX_COMPARE_SYMBOLS:
        return {"error": f"compare_symbols accepts at most {MAX_COMPARE_SYMBOLS} symbols",
                "received": requested,
                "next_step": f"Tell the user you can compare up to {MAX_COMPARE_SYMBOLS} at once "
                             f"and ask which of these to keep."}

    wanted = [a for a in (_coerce_symbol_list(aspects) or COMPARE_ASPECTS)
              if a in COMPARE_ASPECTS] or list(COMPARE_ASPECTS)

    # --- phase 1: resolve everything, fetch nothing ---------------------------------------
    resolved: list[tuple[str, str]] = []
    refused: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in requested:
        symbol = resolve_symbol(raw)
        if (stop := _blocked(raw, symbol)):
            refused.append({"query": raw, **stop})
            continue
        if symbol in seen:
            continue                      # "Infosys" and "INFY" are one column, not two
        seen.add(symbol)
        resolved.append((raw, symbol))

    if refused:
        return {
            "error": "one or more of these could not be resolved to a single company — "
                     "nothing was fetched",
            "unresolved": refused,
            "resolved_so_far": [s for _raw, s in resolved],
            "next_step": ("Resolve the ambiguity with the user FIRST (list the candidates and ask "
                          "which they mean), then call compare_symbols again with exact symbols. "
                          "Do NOT compare the ones that did resolve and quietly drop the rest."),
        }
    if len(resolved) < MIN_COMPARE_SYMBOLS:
        return {"error": "after resolution there are not enough distinct companies to compare",
                "resolved": [s for _raw, s in resolved]}

    # --- phase 2: gather, per symbol, from the cache-first fetchers ------------------------
    rows: list[dict[str, Any]] = []
    for raw, symbol in resolved:
        row: dict[str, Any] = {"symbol": symbol, "asked_as": raw}
        if (name := company_name(symbol)):     # cache-only, never the network — see resolve.py
            row["company_name"] = name

        if "valuation" in wanted or "quality" in wanted:
            f = get_fundamentals(symbol)
            if "error" in f:
                row["fundamentals_error"] = f["error"]
            else:
                row["sector"] = f.get("sector")
                row["basis"] = f.get("basis")
                row["period"] = f.get("period")
                if "valuation" in wanted:
                    row["valuation"] = {
                        "pe_ratio": f.get("pe_ratio"),
                        "sector_median_pe": f.get("sector_median_pe"),
                        "market_cap_cr": f.get("market_cap"),
                        "book_value": f.get("book_value"),
                        "dividend_yield_pct": f.get("dividend_yield_pct"),
                    }
                if "quality" in wanted:
                    row["quality"] = {
                        "roe_pct": f.get("roe_pct"),
                        "roce_pct": f.get("roce_pct"),
                        "revenue_cr": f.get("revenue"),
                        "net_profit_cr": f.get("net_profit"),
                    }

        if "value_screen" in wanted:
            v = get_value_score(symbol)
            if "error" in v:
                row["value_screen_error"] = v["error"]
            else:
                row["value_screen"] = {
                    "score": v.get("score"),
                    "passed": v.get("passed"),
                    "evaluated": v.get("evaluated"),
                    "graham_number": v.get("graham_number"),
                    "vs_graham": v.get("vs_graham"),
                    "not_evaluated_count": len(v.get("not_evaluated") or []),
                }

        if "momentum" in wanted:
            row["momentum"] = _momentum_row(symbol)

        rows.append(row)

    return {
        "symbols": [r["symbol"] for r in rows],
        "aspects": wanted,
        "count": len(rows),
        "comparison": rows,
        "currency": "INR",
        "unit": "crore",                  # market cap / revenue / net profit
        "note": (
            "FACTS ONLY — no directional band and no ranking. Present this as a side-by-side and "
            "interpret it: a P/E is only high or low against the sector median and the company's "
            "own quality (ROE/ROCE), and Graham's screen is austere enough that failing it is "
            "information, not a sell signal. Figures may come from different fiscal periods and "
            "reporting bases (`period`, `basis`) — say so rather than comparing across them "
            "silently. A row with `fundamentals_error` or `value_screen_error` is MISSING, not "
            "zero and not bad: report the gap. For a forward-looking view on any one of these, "
            "call get_prediction for that symbol."
        ),
    }


# --- master-plan-v6 §1: transparency ----------------------------------------
def get_methodology() -> dict[str, Any]:
    """How this system works and how accurate it REALLY is — the honest numbers, for the user.

    Takes no arguments and touches nothing external (no network, no DB, no model inference), so it
    is safe on any turn and costs nothing.

    Everything it returns already existed inside the repo — the measured walk-forward AUCs, the
    walk-forward calibration error, the five candidate inputs that were tested and rejected — and
    none of it was reachable by the person actually relying on the answers. See
    orchestrator/methodology.py for provenance: the figures that CAN be read live from the shipped
    model.pkl are, so a retrain cannot leave this page stale.

    Note the tool's job is the opposite of every other tool's: the others exist to supply facts
    that make an answer confident. This one exists to make the answer's LIMITS checkable.
    """
    from . import methodology as methodology_module

    return methodology_module.methodology()


# --- Gemini tool declarations ----------------------------------------------
# The schemas Gemini sees when deciding which tool to call. Registered in model.py.
# TODO(Step 1+): flesh out parameter schemas as each tool is implemented.
TOOL_DECLARATIONS = [
    {
        "name": "get_price_history",
        "description": "Recent OHLCV price candles for any NSE-listed symbol.",
        "parameters": {
            "type": "object",
            "properties": {"symbol": {"type": "string"}},
            "required": ["symbol"],
        },
    },
    {
        "name": "get_prediction",
        "description": (
            "Qualitative directional band for a symbol over a horizon, plus the real "
            "technical indicator values behind it. Never returns a percentage."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "horizon": {"type": "string", "description": "e.g. '5d' or '6m'"},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "search_news",
        "description": "Recent real headlines for a symbol.",
        "parameters": {
            "type": "object",
            "properties": {"symbol": {"type": "string"}},
            "required": ["symbol"],
        },
    },
    {
        "name": "get_fundamentals",
        "description": "P/E, ROE, revenue and other fundamental ratios for a symbol.",
        "parameters": {
            "type": "object",
            "properties": {"symbol": {"type": "string"}},
            "required": ["symbol"],
        },
    },
    {
        "name": "scan_market",
        "description": ("Ranked shortlist of stocks with the strongest/weakest technical "
                        "setups, for discovery questions with no named company."),
        "parameters": {
            "type": "object",
            "properties": {
                "direction": {"type": "string"},
                "horizon": {"type": "string"},
                "limit": {"type": "integer"},
                "sector": {"type": "string"},
            },
        },
    },
    {
        "name": "get_sector_overview",
        "description": ("Sector-level view for an NSE sectoral index (Bank, IT, Pharma, ...): "
                        "directional band, recent performance, median P/E, top movers."),
        "parameters": {
            "type": "object",
            "properties": {
                "sector": {"type": "string"},
                "horizon": {"type": "string"},
            },
            "required": ["sector"],
        },
    },
]

# Name → callable, used by the tool-calling loop to dispatch a requested tool.
TOOL_REGISTRY = {
    "get_quote": get_quote,
    "get_price_history": get_price_history,
    "get_prediction": get_prediction,
    "search_news": search_news,
    "get_fundamentals": get_fundamentals,
    "scan_market": scan_market,
    "get_sector_overview": get_sector_overview,
}


# --- ACTIVE tools (what the orchestrator actually exposes right now) --------
# Only implemented tools are registered here. Steps 2-4 add their entries as they land,
# so Gemini never sees a tool that isn't wired yet. Declarations use google-genai types.
ACTIVE_DECLARATIONS = [
    types.FunctionDeclaration(
        name="get_quote",
        description=(
            "The CURRENT price of an Indian-listed stock, fetched live. Use this for "
            "'what's the price of X right now' / 'how is X trading today'. During an open "
            "NSE session it returns the last traded price; when the market is closed it "
            "returns the last completed session's official close. ALWAYS returns `as_of` "
            "(the timestamp or date the price belongs to) and `is_live` — quote both, and "
            "never describe a closing price as the live price. For indicators, trends or "
            "anything feeding a prediction, use get_price_history instead."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "symbol": types.Schema(
                    type=types.Type.STRING,
                    description="NSE ticker symbol or company name, e.g. RELIANCE or JSW Steel",
                ),
            },
            required=["symbol"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_price_history",
        description=(
            "Recent daily OHLCV price history for an Indian-listed stock. Pass the NSE "
            "ticker symbol (e.g. 'RELIANCE', 'TATAELXSI', 'INFY'). Returns real settled "
            "prices in INR (latest close, day change, 52-week high/low, recent candles), "
            "plus `as_of` (the session they belong to), `is_current`, and `data_gap` when "
            "a session could not be obtained. Always cite `as_of`; if `data_gap` or "
            "`cross_check` is present, tell the user rather than asserting the number."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "symbol": types.Schema(
                    type=types.Type.STRING,
                    description="NSE ticker symbol, e.g. RELIANCE or TATAELXSI",
                ),
            },
            required=["symbol"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_prediction",
        description=(
            "Qualitative directional outlook for an Indian-listed stock over a horizon, "
            "with the real technical indicators behind it (RSI, moving averages, MACD state). "
            "Returns a BAND (e.g. 'Roughly an even chance', 'Likely'), never a percentage. "
            "Use horizon '5d' for short-term (days/next week) questions and '6m' for "
            "medium-term (months) questions. "
            "If the stock is too newly listed to have enough price history, it returns "
            "`status: 'insufficient_history'` with NO band (plus `sessions`, `sessions_needed` "
            "and whatever indicators are computable) — report that honestly and answer from "
            "get_fundamentals / search_news instead. Do NOT invent or substitute a band."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "symbol": types.Schema(
                    type=types.Type.STRING,
                    description="NSE ticker symbol, e.g. RELIANCE or TATAELXSI",
                ),
                "horizon": types.Schema(
                    type=types.Type.STRING,
                    description="'5d' (short-term) or '6m' (medium-term). Default '6m'.",
                ),
            },
            required=["symbol"],
        ),
    ),
    types.FunctionDeclaration(
        name="search_news",
        description=(
            "Recent real news headlines for an Indian-listed stock, with source, date and a "
            "link. Use for questions about news, recent events, or 'what's happening' with a "
            "company. Large-caps return more than thinly-covered small-caps."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "symbol": types.Schema(
                    type=types.Type.STRING,
                    description="NSE ticker symbol, e.g. RELIANCE or TATAELXSI",
                ),
            },
            required=["symbol"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_fundamentals",
        description=(
            "Real fundamental ratios for an Indian-listed stock from Screener.in: P/E, ROE, "
            "ROCE, revenue, net profit, market cap, book value, dividend yield. Use for "
            "valuation / financial-health questions. Money values are in INR crore."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "symbol": types.Schema(
                    type=types.Type.STRING,
                    description="NSE ticker symbol, e.g. RELIANCE or TATAELXSI",
                ),
            },
            required=["symbol"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_value_score",
        description=(
            "VALUE SCREEN for an Indian-listed stock — Benjamin Graham's defensive-investor "
            "criteria, computed from real reported figures. Use it whenever the question is "
            "whether a stock is CHEAP or EXPENSIVE in the value-investing sense: 'is X "
            "undervalued?', 'is X cheap?', 'what's a fair price for X?', 'is X a value buy?', "
            "'does X have a margin of safety?', 'is X worth buying at this price?'. Returns the "
            "GRAHAM NUMBER (an implied price CEILING = sqrt(22.5 x EPS x book value per share), "
            "NOT a fair value, a target or a forecast) with the current price beside it, plus "
            "pass/fail on each defensive criterion (price vs 3-year average earnings, P/E x P/B "
            "<= 22.5, earnings stability, dividend record, debt/equity) and a 'passes N of M' "
            "score. Criteria it cannot evaluate are listed in `not_evaluated` and are NEVER "
            "counted as passed. This bar is deliberately austere — most quality growth companies "
            "fail it — so failing is information, not a sell signal. Pairs well with "
            "get_fundamentals (the raw ratios) for a full valuation answer."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "symbol": types.Schema(
                    type=types.Type.STRING,
                    description="NSE ticker symbol, e.g. RELIANCE or TATAELXSI",
                ),
            },
            required=["symbol"],
        ),
    ),
    types.FunctionDeclaration(
        name="scan_market",
        description=(
            "DISCOVERY tool for market-wide questions with NO named company — 'which stocks "
            "will move up this week?', 'what looks strong/weak right now?', 'top movers', "
            "'best momentum stocks'. Returns a ranked shortlist from a nightly precomputed "
            "screen of a curated liquid universe, each name with its qualitative band and real "
            "current indicators (price, RSI, MAs, MACD, recent returns). It ranks TECHNICAL "
            "SETUPS, not a guaranteed move. Use 'up' for strength / '5d' for this-week/short-"
            "term and '6m' for months. After showing the shortlist, offer to deep-dive one "
            "name with get_price_history / get_fundamentals / search_news. Do NOT use this for "
            "a question about a specific named stock — use the per-symbol tools for that."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "direction": types.Schema(
                    type=types.Type.STRING,
                    description="'up' (strongest setups, default) or 'down' (weakest).",
                ),
                "horizon": types.Schema(
                    type=types.Type.STRING,
                    description="'5d' (this week / short-term) or '6m' (months). Default '6m'.",
                ),
                "limit": types.Schema(
                    type=types.Type.INTEGER,
                    description="How many names to return (default 8).",
                ),
                "sector": types.Schema(
                    type=types.Type.STRING,
                    description="Optional sector filter, e.g. 'Bank', 'IT', 'Pharma'.",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="get_sector_overview",
        description=(
            "SECTOR-level analysis for an NSE sectoral index — use when the user asks about a "
            "whole sector/theme rather than one company ('how's the banking sector?', 'is IT "
            "looking weak?', 'pharma outlook', 'which sector is strong?'), or to frame a single "
            "stock against its sector. Covers Bank, IT, Pharma, Auto, FMCG, Metals, Realty, "
            "Energy, Media, Financials, PSU Bank, Private Bank, Infrastructure. Returns the "
            "sector index's qualitative directional BAND (never a %) with its real indicators "
            "(RSI, MAs, MACD), recent 1-week/1-month index performance, a sector median P/E "
            "(computed from cached constituents), and the top constituent movers. Pass 'up'/'6m' "
            "style horizons: '5d' short-term, '6m' (default) medium-term. Free-text sector names "
            "are resolved ('banking'->Bank, 'oil & gas'->Energy)."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "sector": types.Schema(
                    type=types.Type.STRING,
                    description="Sector name, e.g. 'banking', 'IT', 'pharma', 'metals'.",
                ),
                "horizon": types.Schema(
                    type=types.Type.STRING,
                    description="'5d' (short-term) or '6m' (medium-term). Default '6m'.",
                ),
            },
            required=["sector"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_portfolio_overview",
        description=(
            "The signed-in user's WHOLE PORTFOLIO at once — use it for questions about their "
            "holdings collectively rather than one stock: 'how diversified am I?', 'how is my "
            "portfolio doing?', 'am I too concentrated?', 'what's my overall P&L?', 'am I "
            "overexposed to banks?'. Returns every saved holding with its quantity, average cost, "
            "latest cached close and unrealised P&L; portfolio totals; sector exposure; and a "
            "concentration read (top holding %, top-3 %, HHI 0-10000) plus any overlapping sector "
            "bets. Takes NO arguments — it always and only reads the CURRENT user's own saved "
            "holdings. If the user isn't signed in, or has saved none, it says so: report that "
            "honestly and never invent holdings. For a view of ONE stock use the other tools."
        ),
        # No properties, deliberately: user identity is bound server-side by the orchestrator (see
        # model._dispatch / USER_SCOPED_TOOLS). If the model could pass a user_id, then "show me
        # alice@example.com's portfolio" — or a prompt injection hidden in a news headline — would
        # be a working data-exfiltration path straight through an RLS-protected table.
        parameters=types.Schema(type=types.Type.OBJECT, properties={}),
    ),
    types.FunctionDeclaration(
        name="compare_symbols",
        description=(
            "SIDE-BY-SIDE COMPARISON of 2 to 5 Indian-listed companies in ONE call. Use this "
            "whenever the question compares named companies — 'compare INFY and TCS', 'which is "
            "better, HDFC Bank or ICICI?', 'X vs Y', 'how does A stack up against B and C?', or a "
            "follow-up asking for peers to be put beside a stock already discussed. Prefer it over "
            "calling the single-symbol tools once per company: it returns valuation (P/E vs the "
            "sector median, market cap, book value, dividend yield), quality (ROE, ROCE, revenue, "
            "net profit), momentum (price, RSI, position vs the 50/200-day MAs, MACD state, 1m/3m/"
            "1y returns) and the Graham value-screen pass count for every name at once. "
            "FACTS ONLY — it deliberately returns NO directional band and NO ranking; call "
            "get_prediction separately for whichever single name the user then wants a view on. "
            "If any name is ambiguous or retired the whole call refuses and tells you so: ask the "
            "user which company they meant, then call again with exact symbols. Never compare the "
            "ones that resolved and quietly drop the rest."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "symbols": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(type=types.Type.STRING),
                    description=("2-5 NSE ticker symbols or company names, e.g. "
                                 "['INFY', 'TCS', 'Wipro']. Pass the user's own words for a "
                                 "company — do not translate a name to a ticker from memory."),
                ),
                "aspects": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(type=types.Type.STRING),
                    description=("Optional subset of 'valuation', 'quality', 'momentum', "
                                 "'value_screen'. Omit for all four."),
                ),
            },
            required=["symbols"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_fund_overview",
        description=(
            "MUTUAL FUND overview for an Indian (AMFI-listed) scheme — use for any question about a "
            "MUTUAL FUND rather than a stock: 'how is the Parag Parikh Flexi Cap fund doing?', "
            "'NAV of HDFC Balanced Advantage', 'is <fund> a good SIP?', 'compare my ELSS fund'. "
            "Accepts a fund NAME or an AMFI scheme code. Returns the latest NAV (dated), category, "
            "fund house, and 1y/3y/5y CAGR computed from real NAV history, plus a small screen "
            "(category-relative return; expense ratio reported as UNKNOWN because the free feed "
            "doesn't publish it — say so, never guess it). FACTS ONLY, no forecast: CAGR is past "
            "return, not a prediction. If the name matches several DIFFERENT funds it returns "
            "`candidates` and refuses — list them and ask which. If several PLANS of ONE fund match "
            "it resolves to the Direct-Growth plan and returns `plan_note`/`other_plans`; state "
            "which plan the figures are for, since Regular plans return less after fees. Do NOT use "
            "this for individual stocks — use the stock tools for those. To rank/compare SEVERAL "
            "funds or find top performers, use suggest_funds instead of calling this repeatedly."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "scheme": types.Schema(
                    type=types.Type.STRING,
                    description=("Fund name or AMFI scheme code, e.g. 'Parag Parikh Flexi Cap' or "
                                 "'122639'. Pass the user's own words — don't translate a fund name "
                                 "to a code from memory."),
                ),
                "horizon": types.Schema(
                    type=types.Type.STRING,
                    description=("Optional: a return span BEYOND the default 1y/3y/5y, e.g. '10y', "
                                 "'7y', or 'since inception'. Returned as `requested_return`, "
                                 "computed from the NAV history (honest if the fund is too young)."),
                ),
                "start": types.Schema(
                    type=types.Type.STRING,
                    description=("Optional ISO date 'YYYY-MM-DD' for a CUSTOM date-range return "
                                 "(pair with `end`), e.g. start='2019-01-01'. Use for 'return from "
                                 "2019 to 2023' — normalise the user's dates to ISO yourself."),
                ),
                "end": types.Schema(
                    type=types.Type.STRING,
                    description="Optional ISO date 'YYYY-MM-DD' end of the custom range (default: latest NAV).",
                ),
            },
            required=["scheme"],
        ),
    ),
    types.FunctionDeclaration(
        name="suggest_funds",
        description=(
            "REAL, established Indian mutual funds ranked by PAST return — the tool that lets you NAME "
            "actual funds (never invent scheme names). Two modes:\n"
            "• DEFAULT (basis omitted or 'returns') — rank funds by past return, highest first, for "
            "'which funds gave the most return?', 'best performing funds', 'top 10y return funds', "
            "'top flexi cap / small cap funds'. WITH a `category` it ranks within it; WITHOUT one it "
            "ranks ACROSS all categories. Use `horizon` for the span ('5y' default, '10y', '3y', "
            "'since inception'). This mode is NEUTRAL — do NOT frame it around the user's portfolio; "
            "the result carries a `portfolio_offer` you can relay as a follow-up.\n"
            "• basis='portfolio' — pick funds that DIVERSIFY the signed-in user's own holdings. Use "
            "ONLY when the user asks for picks *for them / their portfolio / their strategy*.\n"
            "Returns each fund's NAV and past CAGRs (Direct-Growth plan). FACTS ONLY — NO forecast, "
            "NOT advice to buy; it's a curated set of established funds, not the whole market. Quote "
            "the returns as PAST performance, note the expense ratio is unknown. Do NOT retreat to "
            "only listing sectors/categories. For deeper facts on one fund, call get_fund_overview."
        ),
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "category": types.Schema(
                    type=types.Type.STRING,
                    description=("Fund category IN THE USER'S OWN WORDS — pass what they typed, "
                                 "don't map it to a category name yourself. Handles a specific "
                                 "category ('flexi cap', 'index', 'tax saver', 'mid cap', 'small "
                                 "cap') AND a breadth ('equity' → ranks across all equity "
                                 "categories, 'all'/'any' → everything). OMIT only when the user "
                                 "named no scope at all, or in portfolio mode."),
                ),
                "horizon": types.Schema(
                    type=types.Type.STRING,
                    description=("Return span to rank by (returns mode): '5y' (default), '10y', '3y', "
                                 "'1y', or 'since inception'."),
                ),
                "basis": types.Schema(
                    type=types.Type.STRING,
                    description=("'returns' (default) to rank by past return, or 'portfolio' to pick "
                                 "funds that diversify the signed-in user's holdings."),
                ),
                "limit": types.Schema(
                    type=types.Type.INTEGER,
                    description="How many funds to return (default 5, max 10).",
                ),
            },
        ),
    ),
    types.FunctionDeclaration(
        name="get_methodology",
        description=(
            "HOW THIS SYSTEM WORKS AND HOW ACCURATE IT REALLY IS. Use it whenever the user asks "
            "about the assistant itself rather than about a stock: 'how accurate are you?', 'how "
            "reliable are your predictions?', 'can I trust this?', 'how does this work?', 'what's "
            "your track record?', 'why don't you give a percentage?', 'what data do you use?', "
            "'what are your limitations?'. Returns the REAL measured walk-forward AUC (barely "
            "above chance), the walk-forward calibration error, the per-regime accuracy split, the "
            "five candidate model inputs that were tested and REJECTED with the reason for each, "
            "why a qualitative band is shown instead of a forecast percentage, and what the system "
            "cannot do. Takes NO arguments. Relay these numbers plainly and do NOT soften them, "
            "round them up, or describe the system as more reliable than the payload says it is — "
            "an honest limitation is the whole point of this tool. Never answer a question about "
            "this system's accuracy from memory; call this."
        ),
        parameters=types.Schema(type=types.Type.OBJECT, properties={}),
    ),
]

# MUST cover every name in ACTIVE_DECLARATIONS. A declaration without a registry entry is worse
# than no tool at all: Gemini sees it, calls it, and _dispatch answers "unknown tool" — burning a
# round-trip of the tiny free-tier quota and then quietly falling back to a different tool. That is
# exactly what happened to get_quote, so tests/test_tools_registry.py now asserts the two agree.
ACTIVE_REGISTRY = {
    "get_quote": get_quote,
    "get_price_history": get_price_history,
    "get_prediction": get_prediction,
    "search_news": search_news,
    "get_fundamentals": get_fundamentals,
    "get_value_score": get_value_score,
    "scan_market": scan_market,
    "get_sector_overview": get_sector_overview,
    "get_portfolio_overview": get_portfolio_overview,
    "get_methodology": get_methodology,
    "compare_symbols": compare_symbols,
    "get_fund_overview": get_fund_overview,
    "suggest_funds": suggest_funds,
}

# Tools whose subject is THE CURRENT USER, not a symbol. The orchestrator injects `user_id` into
# these from the session and the model never sees the parameter (see model._dispatch). Keep this
# list and the "no user_id in the schema" rule above in lockstep: a user-scoped tool that accepts a
# model-supplied user_id is an IDOR waiting to happen. suggest_funds is here because, when called
# with NO category, it reads the signed-in user's portfolio to pick a diversifying category — the
# same RLS-protected book get_portfolio_overview reads, so its identity must come from the session,
# never from the model. Its declared params (category, limit) are safe; user_id is NOT declared.
USER_SCOPED_TOOLS = frozenset({"get_portfolio_overview", "suggest_funds"})

assert {d.name for d in ACTIVE_DECLARATIONS} == set(ACTIVE_REGISTRY), (
    "ACTIVE_DECLARATIONS and ACTIVE_REGISTRY are out of sync: "
    f"{ {d.name for d in ACTIVE_DECLARATIONS} ^ set(ACTIVE_REGISTRY) }")
