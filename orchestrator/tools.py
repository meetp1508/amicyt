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
from typing import Any

from google.genai import types

from data_pipeline.ingest_prices import ingest_symbol
from data_pipeline.market_calendar import last_completed_session
from data_pipeline.quotes import cross_check_close, live_quote
from data_pipeline.resolve import ambiguous_matches, resolve_symbol, retired_ticker
from db.client import get_instrument_id, get_supabase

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
    if not rows:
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

    inst = (sb.table("instruments").select("id")
            .eq("sector", sector).neq("instrument_type", "sector_index").execute().data or [])
    ids = [r["id"] for r in inst]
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
    rows = (sb.table("instruments").select("id,symbol,sector")
            .in_("symbol", symbols).execute().data or [])

    # A holding the user has never ASKED about has no instruments row: upsert_holding resolves the
    # symbol but doesn't fetch its prices. Without this, a brand-new user's entire portfolio came
    # back "no cached price" — the tool technically worked and told them nothing. Ingest the
    # stragglers on demand (the same fetch-live-then-cache rule as every other tool), bounded by
    # MAX_HOLDINGS so one question can never trigger an unbounded crawl.
    known = {r["symbol"] for r in rows}
    for symbol in [s for s in symbols if s not in known]:
        try:
            ingest_symbol(symbol)
        except Exception:
            continue                 # a delisted/bogus holding must not sink the whole overview
    if len(known) < len(symbols):
        rows = (sb.table("instruments").select("id,symbol,sector")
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
                                  "sector": row.get("sector")}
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

    priced: list[dict[str, Any]] = []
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
        priced.append({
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
        })

    total_value = sum(h["market_value"] for h in priced)
    total_invested = sum(h["invested"] for h in priced)
    # `not priced` covers the normal empty case; `total_value <= 0` covers the pathological one (a
    # zero/garbage cached close), which would otherwise divide by zero computing weights below.
    if not priced or total_value <= 0:
        return {"holdings_count": len(holdings), "unvaluable": incomplete + priced,
                "note": ("None of this user's holdings could be valued (no cached price, or no "
                         "quantity/average cost saved). Say exactly that — do not estimate.")}
    for h in priced:
        h["weight_pct"] = round(h["market_value"] / total_value * 100, 2)
    priced.sort(key=lambda h: h["weight_pct"], reverse=True)

    # Sector exposure: the whole point of the tool — overlapping bets a per-stock view can't see.
    buckets: dict[str, dict[str, Any]] = {}
    for h in priced:
        key = h["sector"] or "Untagged"
        b = buckets.setdefault(key, {"sector": key, "market_value": 0.0, "symbols": []})
        b["market_value"] += h["market_value"]
        b["symbols"].append(h["symbol"])
    exposure = sorted(buckets.values(), key=lambda b: b["market_value"], reverse=True)
    for b in exposure:
        b["weight_pct"] = round(b["market_value"] / total_value * 100, 2)
        b["market_value"] = round(b["market_value"], 2)
        b["holdings"] = len(b["symbols"])

    weights = [h["weight_pct"] / 100 for h in priced]
    hhi = round(sum(w * w for w in weights) * 10000)     # 0-10000; 10000 = a single stock
    overlaps = [f"{b['holdings']} of {len(priced)} holdings are {b['sector']} "
                f"({b['weight_pct']}% of value)"
                for b in exposure if b["holdings"] >= 2 and b["sector"] != "Untagged"]

    return {
        "holdings_count": len(priced),
        "holdings": priced,
        "totals": {
            "invested": round(total_invested, 2),
            "current_value": round(total_value, 2),
            "unrealized_pnl": round(total_value - total_invested, 2),
            "unrealized_pnl_pct": (round((total_value / total_invested - 1) * 100, 2)
                                   if total_invested else None),
        },
        "sector_exposure": exposure,
        "concentration": {
            "top_holding": priced[0]["symbol"],
            "top_holding_pct": priced[0]["weight_pct"],
            "top3_pct": round(sum(h["weight_pct"] for h in priced[:3]), 2),
            "hhi": hhi,
            # Standard HHI reading, stated so the model doesn't have to invent a threshold.
            "reading": ("concentrated" if hhi >= 2500 else
                        "moderately concentrated" if hhi >= 1500 else "reasonably spread"),
        },
        # value-investing.md Tier 3: the same book measured against Graham's rules, with the REASON
        # it falls short. `concentration` above says how spread the book is; this says what to do.
        "diversification": _diversification(priced, exposure),
        "overlapping_sector_bets": overlaps,
        "unvaluable": incomplete,          # never silently dropped — they'd skew every weight
        "note": ("Portfolio view from the user's SAVED holdings, valued at the latest cached "
                 "closes (each dated in `price_as_of`) — not live prices. HHI is a 0-10000 "
                 "concentration score. Analysis only, not advice."),
    }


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
}

# Tools whose subject is THE CURRENT USER, not a symbol. The orchestrator injects `user_id` into
# these from the session and the model never sees the parameter (see model._dispatch). Keep this
# list and the "no properties" schemas above in lockstep: a user-scoped tool that accepts a
# model-supplied user_id is an IDOR waiting to happen.
USER_SCOPED_TOOLS = frozenset({"get_portfolio_overview"})

assert {d.name for d in ACTIVE_DECLARATIONS} == set(ACTIVE_REGISTRY), (
    "ACTIVE_DECLARATIONS and ACTIVE_REGISTRY are out of sync: "
    f"{ {d.name for d in ACTIVE_DECLARATIONS} ^ set(ACTIVE_REGISTRY) }")
