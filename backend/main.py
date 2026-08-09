"""FastAPI app — serves the Tailwind frontend (frontend/web) AND the HTTP API.

This is the primary way to run the polished UI: `uvicorn backend.main:app` serves the static
Amicyt frontend at `/` and answers its `/ask`, `/feedback`, `/ticker` calls. Google login
(optional — backend/auth.py) unlocks saved, resumable conversations for signed-in users;
anonymous users can still chat, but those chats aren't saved. (The Streamlit app in
frontend/app.py stays as a zero-JS fallback.)

Analysis only — the model returns qualitative bands; every other number is a verifiable fact.
"""

from __future__ import annotations

import html
import json
import os
import time
import traceback
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend import auth, suggestions
from db import alert_rules as alert_rules_db
from db import alerts as alerts_db
from db import chats, portfolio
from db.client import log_interaction, recent_interactions, save_feedback
from orchestrator import intent, titles
from orchestrator.model import ask_events, ask_traced
from orchestrator.tools import scan_market

WEB_DIR = Path(__file__).resolve().parent.parent / "frontend" / "web"

app = FastAPI(title="Amicyt")

# The UI is served from WEB_DIR below, i.e. same-origin, so it needs no CORS at all. Only a
# separately-hosted frontend does — so that case is opt-in via ALLOWED_ORIGINS (comma-separated)
# rather than the blanket "*" this used to carry.
_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
if _ORIGINS:
    app.add_middleware(
        CORSMiddleware, allow_origins=_ORIGINS, allow_credentials=True,
        allow_methods=["*"], allow_headers=["*"],
    )
auth.install(app)   # session middleware + Google OAuth routes (/auth/*, /oauth2callback)


# --------------------------------------------------------------------------- models
class Turn(BaseModel):
    role: str        # 'user' | 'assistant'
    content: str


class AskRequest(BaseModel):
    message: str
    history: list[Turn] | None = None          # prior turns for multi-turn memory
    conversation_id: str | None = None         # persist into this saved chat (signed-in only)
    session_id: str | None = None              # client-minted id, so ANONYMOUS turns are groupable
                                               # in interaction_log (signed-in turns use conv_id)


class AskResponse(BaseModel):
    answer: str
    tools_called: list[str]
    plan: list[dict] | None = None             # Phase-1 planner: intended tools (inspectable)
    interaction_id: int | None = None
    feedback_token: str | None = None          # signed capability to rate THIS answer (see /feedback)
    conversation_id: str | None = None         # set when the turn was saved
    title: str | None = None                   # set when a new conversation was auto-created
    evidence: list[dict] | None = None         # v6 §1 "show your work": the raw tool payloads this
                                               # answer was checked against. Never persisted — see
                                               # orchestrator/model.ask_events.


class FeedbackRequest(BaseModel):
    interaction_id: int
    feedback: Literal["up", "down"]            # not free text — this column feeds the Loop-1 review
    token: str | None = None                   # the feedback_token we issued with the answer
    # Optional, and a CLOSED set for the same reason `feedback` is: Loop 1 is a weekly human review
    # of batched fixes, and free text doesn't batch. A bare 👎 says an answer was wrong but not in
    # which of the ways this system can be wrong — and "wrong company" in particular is the exact
    # failure the whole resolve.py guard stack exists to catch, so it is worth being able to count.
    reason: Literal["wrong-company", "wrong-numbers", "too-vague",
                    "didnt-answer", "other"] | None = None


class RenameRequest(BaseModel):
    title: str


class HoldingRequest(BaseModel):
    symbol: str
    quantity: float | None = None
    avg_buy_price: float | None = None
    thesis: str | None = None
    # This holding's OWN risk/horizon (M22) — "" clears it back to the account default, None leaves
    # whatever is stored. Validated against db.portfolio's vocabulary, so a bad value is a 400.
    risk_tolerance: str | None = None
    horizon: str | None = None


class ContextRequest(BaseModel):
    risk_tolerance: str | None = None
    horizon: str | None = None
    goal: str | None = None
    notes: str | None = None


# --------------------------------------------------------------------------- core API
@app.get("/health")
def health() -> dict[str, str]:
    """Liveness probe (also handy for the daily cron ping)."""
    return {"status": "ok"}


def _ask_prologue(req: AskRequest, request: Request) -> tuple:
    """Everything /ask and /ask/stream do BEFORE the model runs.

    Returns (user, conv_id, title, user_memory, history). For signed-in users this resolves or
    creates the conversation and saves the user turn first, and loads their portfolio/preferences
    to personalise the answer (Phase-0 Memory). `title` is set only when a chat was auto-created.

    Raises HTTPException(403) — which is why /ask/stream calls this OUTSIDE its response
    generator, where the status code can still reach the client.
    """
    user = auth.current_user(request)
    history = [t.model_dump() for t in req.history] if req.history else None
    conv_id, title, user_memory = req.conversation_id, None, None
    if user:
        if conv_id and not chats.owns_conversation(user["email"], conv_id):
            raise HTTPException(status_code=403, detail="Not your conversation")
        if not conv_id:
            # Provisional: the row needs a title now. _ask_epilogue re-titles it once the answer
            # exists, which is when the subject and the intent are actually known.
            title = titles.make_title(req.message)
            conv_id = chats.create_conversation(user["email"], title)
        chats.add_message(conv_id, "user", req.message)
        user_memory = portfolio.build_memory_block(user["email"])
    return user, conv_id, title, user_memory, history


def _ask_epilogue(req: AskRequest, result: dict, user: dict | None, conv_id: str | None,
                  title: str | None) -> tuple[int | None, str | None]:
    """Everything /ask and /ask/stream do AFTER the model runs: log the interaction, save the turn.

    Also settles the conversation's title. `title` is non-None only for a chat auto-created this
    turn, so an established chat is never silently renamed under the user (least of all one they
    renamed themselves).
    """
    # Log intent + the planned tools (Loop-1 can compare planned vs actually-called tools).
    extracted_intent = intent.extract_intent(req.message, result["tools_called"])
    extracted_intent["planned_tools"] = [s.get("tool") for s in (result.get("plan") or [])]
    interaction_id = log_interaction(
        req.message, tools_called=result["tools_called"], final_response=result["answer"],
        extracted_intent=extracted_intent, answer_audit=result.get("audit"),
        trace=result.get("trace"),   # Tier-A A1: latency / tokens / per-tool timings / route
        # v4 P0: group the turns of one session. A signed-in turn already has a durable id — the
        # conversation it was saved into; an anonymous turn only has the one its browser minted.
        session_id=conv_id or req.session_id)

    if user and conv_id:
        chats.add_message(conv_id, "assistant", result["answer"],
                          tools_called=result["tools_called"], interaction_id=interaction_id)
        if title:
            # trace["symbols"] = what the tools actually resolved and fetched — the one source
            # that can't name the wrong company.
            settled = titles.make_title(req.message, result["tools_called"], result["answer"],
                                        (result.get("trace") or {}).get("symbols"))
            if settled != title:
                chats.rename_conversation(conv_id, settled)
            title = settled
    return interaction_id, title


@app.post("/ask", response_model=AskResponse)
def ask_endpoint(req: AskRequest, request: Request) -> AskResponse:
    """Answer a question (with optional history); persist the turn for signed-in users.

    Blocking one-shot JSON. The web UI prefers /ask/stream (live progress) and falls back to
    this; the Streamlit UI and any API client use it directly.
    """
    user, conv_id, title, user_memory, history = _ask_prologue(req, request)
    result = ask_traced(req.message, history=history, user_memory=user_memory,
                        user_id=user["email"] if user else None)
    interaction_id, title = _ask_epilogue(req, result, user, conv_id, title)

    return AskResponse(answer=result["answer"], tools_called=result["tools_called"],
                       plan=result.get("plan"), interaction_id=interaction_id,
                       feedback_token=auth.feedback_token(interaction_id),
                       conversation_id=conv_id if user else None, title=title,
                       evidence=result.get("evidence"))


def _sse(obj: dict) -> str:
    """One server-sent-event frame."""
    return f"data: {json.dumps(obj)}\n\n"


@app.post("/ask/stream")
def ask_stream_endpoint(req: AskRequest, request: Request) -> StreamingResponse:
    """Same answer as /ask, but narrates the agent loop as it happens.

    Emits SSE progress frames (plan → thinking → tool_start/tool_end → verifying) so the UI can
    show WHAT it's doing during the 10-30s a cold-symbol question takes, then one terminal
    `done` frame carrying exactly the fields AskResponse would have.

    Status only — the answer text is never streamed. verify.review() rewrites it post-hoc to
    enforce the forecast-% hard rule, so partial text could contradict the final answer.

    Stays `def` (not `async def`): FastAPI iterates a sync generator on the threadpool, which is
    what keeps the blocking Gemini/Supabase calls and rate-limit sleeps off the event loop.
    """
    # Outside the generator on purpose: a 403 here is still a real HTTP status, not a surprise
    # after `200 OK` has already gone out on the wire.
    user, conv_id, title, user_memory, history = _ask_prologue(req, request)

    def events():
        gen = ask_events(req.message, history=history, user_memory=user_memory,
                         user_id=user["email"] if user else None)
        try:
            while True:
                yield _sse(next(gen))          # progress frame
        except StopIteration as stop:
            result = stop.value
        except Exception:                      # never strand the UI on a half-stream
            # Log the detail server-side; don't ship str(e) to the browser — it leaks DB errors,
            # key names and internal paths to anyone who can trigger a failure.
            traceback.print_exc()
            yield _sse({"type": "error",
                        "message": "Something went wrong while answering. Please try again."})
            return
        interaction_id, settled_title = _ask_epilogue(req, result, user, conv_id, title)
        yield _sse({"type": "done", "answer": result["answer"],
                    "tools_called": result["tools_called"], "plan": result.get("plan"),
                    "interaction_id": interaction_id,
                    "feedback_token": auth.feedback_token(interaction_id),
                    "conversation_id": conv_id if user else None, "title": settled_title,
                    "evidence": result.get("evidence")})

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",   # Render/nginx must not buffer the stream
    })


@app.post("/feedback")
def feedback_endpoint(req: FeedbackRequest) -> dict[str, str]:
    """Attach 👍/👎 to a logged interaction (Loop 1).

    Guarded by the `feedback_token` we handed out with the answer. interaction_log.id is a
    sequential bigserial, so without this anyone could walk the ids and rewrite the feedback on
    every answer in the table — poisoning the only quality signal the project has. A token beats
    requiring a login here, because anonymous users are meant to be able to rate an answer too.
    """
    if not auth.verify_feedback_token(req.interaction_id, req.token):
        raise HTTPException(status_code=403, detail="Invalid feedback token")
    # `interaction_log.feedback` is a text column that the schema already reserves for
    # "thumbs up/down + optional 'what did I get wrong?'". Storing the reason as a SUFFIX keeps
    # every existing reader working — `startswith("up")` / `startswith("down")` still classifies
    # the row — so no migration, and no ambiguity about which half is the verdict.
    save_feedback(req.interaction_id,
                  f"{req.feedback}:{req.reason}" if req.reason else req.feedback)
    return {"status": "ok"}


# --------------------------------------------------------------------------- saved chats
def _require_user(request: Request) -> dict:
    user = auth.current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sign in required")
    return user


def _guard_owned(user: dict, conversation_id: str) -> None:
    if not chats.owns_conversation(user["email"], conversation_id):
        raise HTTPException(status_code=404, detail="Conversation not found")


@app.get("/suggestions")
def suggestions_endpoint(request: Request) -> dict[str, list[str]]:
    """Starter chips for the empty state — personalised from the user's recent chats when signed
    in, a curated market pool otherwise. Always stock-market related, no LLM cost."""
    user = auth.current_user(request)
    texts: list[str] = []
    if user:
        try:
            texts = [c.get("title", "") for c in chats.list_conversations(user["email"])]
        except Exception:
            texts = []
    return {"suggestions": suggestions.build_suggestions(texts, logged_in=bool(user))}


@app.get("/conversations")
def list_conversations(request: Request) -> dict[str, list[dict]]:
    """This user's saved conversations, newest first ([] when anonymous)."""
    user = auth.current_user(request)
    return {"conversations": chats.list_conversations(user["email"]) if user else []}


@app.post("/conversations")
def new_conversation(request: Request) -> dict[str, str]:
    user = _require_user(request)
    cid = chats.create_conversation(user["email"])
    return {"id": cid, "title": "New chat"}


@app.get("/conversations/{conversation_id}")
def conversation_messages(conversation_id: str, request: Request) -> dict[str, list[dict]]:
    user = _require_user(request)
    _guard_owned(user, conversation_id)
    messages = chats.get_messages(conversation_id)
    # Re-issue a feedback capability for each answer, so reopening a saved chat keeps its 👍/👎.
    # Safe to mint here: ownership of the conversation was just checked above.
    for m in messages:
        m["feedback_token"] = auth.feedback_token(m.get("interaction_id"))
    return {"messages": messages}


@app.patch("/conversations/{conversation_id}")
def rename(conversation_id: str, req: RenameRequest, request: Request) -> dict[str, str]:
    user = _require_user(request)
    _guard_owned(user, conversation_id)
    chats.rename_conversation(conversation_id, req.title)
    return {"status": "ok"}


@app.delete("/conversations/{conversation_id}")
def delete(conversation_id: str, request: Request) -> dict[str, str]:
    user = _require_user(request)
    _guard_owned(user, conversation_id)
    chats.delete_conversation(conversation_id)
    return {"status": "ok"}


# --------------------------------------------------------------------------- portfolio (memory)
@app.get("/portfolio")
def get_portfolio(request: Request) -> dict:
    """This user's saved holdings + preferences (401 when anonymous)."""
    user = _require_user(request)
    return {"holdings": portfolio.list_holdings(user["email"]),
            "context": portfolio.get_context(user["email"]) or {}}


@app.post("/portfolio")
def add_holding(req: HoldingRequest, request: Request) -> dict[str, str]:
    """Add or update one holding (upsert on symbol)."""
    user = _require_user(request)
    try:
        portfolio.upsert_holding(user["email"], req.symbol, req.quantity,
                                 req.avg_buy_price, req.thesis,
                                 req.risk_tolerance, req.horizon)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "ok"}


@app.delete("/portfolio/{symbol}")
def delete_holding(symbol: str, request: Request) -> dict[str, str]:
    """Remove one holding by symbol."""
    user = _require_user(request)
    portfolio.remove_holding(user["email"], symbol)
    return {"status": "ok"}


@app.put("/context")
def set_context(req: ContextRequest, request: Request) -> dict[str, str]:
    """Save this user's DEFAULT risk / horizon / goal / notes preferences.

    Defaults only since M22 — a holding's own risk/horizon (POST /portfolio) overrides these.
    """
    user = _require_user(request)
    try:
        portfolio.set_context(user["email"], **req.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "ok"}


# --------------------------------------------------------------------------- symbol picker
_SUGGEST_SECONDARY_CAP = 3   # slots reserved for the OTHER kind, so funds aren't buried by stocks


def _fund_detail(hit: dict) -> str:
    """'Direct · Growth · 3 other plans' — the plan spelled out, never left implied.

    Direct-vs-Regular is a real, recurring difference in return, so a picker that quietly hands
    back one plan's code while the user holds the other is the exact silent misinformation
    resolve_fund exists to prevent. The row says which plan it is and that others exist.
    """
    bits = [b for b in (hit.get("plan"), hit.get("option")) if b]
    others = hit.get("other_plans") or 0
    if others:
        bits.append(f"{others} other plan{'s' if others > 1 else ''}")
    return " · ".join(bits)


@app.get("/symbols/search")
def symbol_search(q: str = "", kinds: str = "all", limit: int = 8) -> dict:
    """Typeahead for the Portfolio / alert-rule symbol boxes: real listings only, never a guess.

    Public and unauthenticated, like /ticker and /scan — it is a reference lookup over public
    listing data, and the Portfolio dialog that uses it is signed-in only anyway. What protects
    the upstream is not auth but `resolve._budget_ok()`: a typeahead is the one caller that can
    fire a request per keystroke, and over-calling Screener rate-limits the host that the
    unrelated price-repair fetch shares. Over budget, suggestions fall back to cached symbols.

    `kinds='stock'` excludes mutual funds — an alert rule is evaluated against `market_scan`,
    which holds no funds, so offering one there would create a rule that can never fire.
    Each source is independent: an AMFI outage costs the fund half, not the whole list.
    """
    limit = max(1, min(limit, 15))
    stocks: list[dict] = []
    funds: list[dict] = []
    if len((q or "").strip()) >= 2:
        try:
            from data_pipeline.resolve import suggest_symbols
            stocks = [{"symbol": h["symbol"], "name": h["name"], "type": "stock", "detail": ""}
                      for h in suggest_symbols(q, limit=limit)]
        except Exception:
            stocks = []
        if kinds != "stock":
            try:
                from data_pipeline.resolve_fund import suggest_schemes
                funds = [{"symbol": h["symbol"], "name": h["scheme_name"], "type": "fund",
                          "detail": _fund_detail(h)} for h in suggest_schemes(q, limit=limit)]
            except Exception:
                funds = []

    # Whichever kind the query LOOKS like leads; the other keeps a few reserved slots so a
    # crowded ticker prefix ("hdfc") can't push every fund off the list.
    try:
        from data_pipeline.resolve_fund import is_fund_query
        fund_first = is_fund_query(q)
    except Exception:
        fund_first = False
    primary, secondary = (funds, stocks) if fund_first else (stocks, funds)
    tail = secondary[:min(_SUGGEST_SECONDARY_CAP, max(0, limit - 1))]
    return {"query": q, "results": primary[:limit - len(tail)] + tail}


# --------------------------------------------------- discovery scanner + alerts (Phase 2)
@app.get("/scan")
def scan_endpoint(direction: str = "up", horizon: str = "6m",
                  sector: str | None = None, limit: int = 8) -> dict:
    """Today's Opportunities — the precomputed market scan (public cache, 0 LLM)."""
    return scan_market(direction=direction, horizon=horizon, sector=sector, limit=limit)


@app.get("/alerts")
def list_alerts_endpoint(request: Request) -> dict:
    """This user's proactive portfolio alerts + unseen count (401 when anonymous)."""
    user = _require_user(request)
    return {"alerts": alerts_db.list_alerts(user["email"]),
            "unseen": alerts_db.unseen_count(user["email"])}


@app.post("/alerts/seen")
def mark_alerts_seen(request: Request) -> dict[str, str]:
    """Mark all of this user's alerts as read."""
    user = _require_user(request)
    alerts_db.mark_seen(user["email"])
    return {"status": "ok"}


# --------------------------------------------------- user-defined alert rules (v6 §3)
class AlertRuleRequest(BaseModel):
    rule_type: str
    condition: dict = {}
    symbol: str | None = None


@app.get("/alert-rules")
def list_alert_rules(request: Request) -> dict:
    """This user's authored alert rules (401 when anonymous)."""
    user = _require_user(request)
    return {"rules": alert_rules_db.list_rules(user["email"]),
            "types": sorted(alert_rules_db.RULE_TYPES)}


@app.post("/alert-rules")
def create_alert_rule(req: AlertRuleRequest, request: Request) -> dict:
    """Create one alert rule. UI-only — the model never reaches this (see schema.sql §3).

    Creating a rule ingests its symbol so it enters the nightly scan universe, the same
    fetch-live-then-cache idiom portfolio.upsert_holding follows.
    """
    user = _require_user(request)
    try:
        rule = alert_rules_db.create_rule(user["email"], req.rule_type, req.condition, req.symbol)
    except alert_rules_db.InvalidRule as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Best-effort: pull the symbol into the scan universe so the rule has data to evaluate against.
    if rule.get("symbol"):
        try:
            from data_pipeline.ingest_prices import ingest_symbol
            ingest_symbol(rule["symbol"])
        except Exception:
            pass
    _seed_crossing_baseline(rule)
    return {"status": "ok", "rule": rule}


_BASELINE_FIELDS = {"price_cross": ("price", "last_price"),
                    "rsi_threshold": ("rsi_14", "last_rsi")}


def _seed_crossing_baseline(rule: dict) -> None:
    """Record where the value sits right now, so the rule is armed the moment it is created.

    A crossing rule cannot fire on its first evaluation — it has nothing to compare against
    (monitor._crossing). Seeding here means the arming happens at creation instead of costing the
    user the first real crossing. Best-effort: without it the rule just arms on its first nightly
    run, which is the old behaviour minus the false immediate alert. (BUGS M9.)
    """
    field_key = _BASELINE_FIELDS.get(rule.get("rule_type") or "")
    if not field_key or not rule.get("id") or not rule.get("symbol"):
        return
    field, key = field_key
    try:
        from data_pipeline.monitor import _latest_scan_row
        row = _latest_scan_row(rule["symbol"]) or {}
        if row.get(field) is not None:
            alert_rules_db.touch(rule["id"], {key: float(row[field])})
    except Exception:
        pass


@app.delete("/alert-rules/{rule_id}")
def delete_alert_rule(rule_id: int, request: Request) -> dict[str, str]:
    """Delete one of this user's rules (scoped by user_id — the id alone is not enough)."""
    user = _require_user(request)
    alert_rules_db.delete_rule(user["email"], rule_id)
    return {"status": "ok"}


@app.post("/alert-rules/{rule_id}/reactivate")
def reactivate_alert_rule(rule_id: int, request: Request) -> dict[str, str]:
    """Re-arm a rule that already fired (flipped to 'triggered'), so it can fire again."""
    user = _require_user(request)
    alert_rules_db.reactivate(user["email"], rule_id)
    return {"status": "ok"}


# --------------------------------------------------------------------------- market ticker
_INDICES = [("NIFTY 50", "^NSEI"), ("SENSEX", "^BSESN"), ("BANK NIFTY", "^NSEBANK")]
_ticker_cache: dict[str, object] = {"at": 0.0, "items": []}


@app.get("/ticker")
def ticker_endpoint() -> dict[str, list[dict]]:
    """Live NSE/BSE index snapshots for the header strip (real data via yfinance, cached)."""
    return {"items": _market_ticker()}


def _market_ticker() -> list[dict]:
    if time.time() - float(_ticker_cache["at"]) < 300 and _ticker_cache["items"]:
        return _ticker_cache["items"]  # type: ignore[return-value]
    items: list[dict] = []
    try:
        import yfinance as yf
        for name, sym in _INDICES:
            try:
                closes = yf.Ticker(sym).history(period="5d")["Close"].dropna()
                if len(closes) < 2:
                    continue
                last, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
                pct = (last - prev) / prev * 100 if prev else 0.0
                items.append({"name": name, "value": f"{last:,.2f}",
                              "pct": round(pct, 2), "up": pct >= 0})
            except Exception:
                continue
    except Exception:
        pass
    if items:
        _ticker_cache.update(at=time.time(), items=items)
    return items


# ------------------------------------------------- /admin/traces (Tier-A A2: observability)
# A read-only window on interaction_log's A1 traces: which route the router chose, which tool was
# slow, how much free-tier quota the answer burned, and whether the reflection audit flagged it.
# Zero new dependencies. Disabled entirely unless ADMIN_EMAILS is set.
def _admin_emails() -> set[str]:
    return {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}


def _require_admin(request: Request) -> dict:
    """404 (not 403) for non-admins — don't reveal that the route exists."""
    allowed = _admin_emails()
    user = auth.current_user(request)
    if not allowed or not user or (user.get("email") or "").lower() not in allowed:
        raise HTTPException(status_code=404, detail="Not found")
    return user


def _fmt_tools(row: dict) -> str:
    """'get_fundamentals 302ms · get_price_history 1.2s' from the A1 tool_timings."""
    timings = row.get("tool_timings") or []
    if not timings:
        return ", ".join(row.get("tools_called") or []) or "—"
    out = []
    for t in timings:
        ms = t.get("ms") or 0
        dur = f"{ms/1000:.1f}s" if ms >= 1000 else f"{ms:.0f}ms"
        out.append(f"{t.get('tool')} {dur}{'' if t.get('ok') else ' ⚠'}")
    return " · ".join(out)


def _fmt_audit(row: dict) -> str:
    audit = row.get("answer_audit") or {}
    if not audit:
        return "—"
    bits = []
    if audit.get("blocked"):
        bits.append("🚫 forecast-%")
    n = audit.get("unsourced_count") or 0
    bits.append(f"{n} unsourced" if n else "clean")
    return " · ".join(bits)


@app.get("/admin/traces.json")
def admin_traces_json(request: Request, limit: int = 100) -> dict:
    """Raw A1 traces as JSON — scriptable, and the seam the Tier-B eval harness will read."""
    _require_admin(request)
    return {"traces": recent_interactions(limit=min(limit, 500))}


@app.get("/admin/traces", response_class=HTMLResponse)
def admin_traces(request: Request, limit: int = 100) -> HTMLResponse:
    """Human-readable trace table. Every cell is escaped — user_input/final_response are untrusted."""
    _require_admin(request)
    rows = recent_interactions(limit=min(limit, 500))

    body = []
    for r in rows:
        latency = r.get("total_latency_ms")
        latency_s = f"{latency/1000:.1f}s" if latency else "—"
        route = r.get("route") or "—"
        tint = {"chitchat": "text-emerald-600", "focused": "text-sky-600",
                "full": "text-amber-600"}.get(route, "text-slate-500")
        fb = {"up": "👍", "down": "👎"}.get(r.get("feedback") or "", r.get("feedback") or "—")
        body.append(
            f"<tr class='border-b border-slate-200 dark:border-slate-700 align-top'>"
            f"<td class='p-2 text-slate-400 whitespace-nowrap'>{r.get('id')}</td>"
            f"<td class='p-2 max-w-xs truncate' title='{html.escape(r.get('user_input') or '')}'>"
            f"{html.escape((r.get('user_input') or '')[:90])}</td>"
            f"<td class='p-2 font-medium {tint}'>{html.escape(route)}</td>"
            f"<td class='p-2 text-xs'>{html.escape(_fmt_tools(r))}</td>"
            f"<td class='p-2 whitespace-nowrap'>{latency_s}</td>"
            f"<td class='p-2 whitespace-nowrap'>{r.get('llm_calls') or '—'}</td>"
            f"<td class='p-2 whitespace-nowrap'>{r.get('total_tokens') or '—'}</td>"
            f"<td class='p-2 text-xs'>{html.escape(_fmt_audit(r))}</td>"
            f"<td class='p-2'>{html.escape(str(fb))}</td></tr>")

    empty = ("<p class='text-slate-500 mt-6'>No interactions logged yet — ask a question, or "
             "re-apply <code>db/schema.sql</code> if the trace columns are missing.</p>")
    head = ("id", "question", "route", "tools (timing)", "latency", "calls", "tokens",
            "audit", "fb")
    ths = "".join(f"<th class='p-2 text-left font-semibold'>{h}</th>" for h in head)
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8">
<title>Traces · Amicyt</title><script src="https://cdn.tailwindcss.com"></script></head>
<body class="bg-white dark:bg-slate-900 text-slate-800 dark:text-slate-100 p-6 font-sans">
<h1 class="text-xl font-semibold">Agent traces</h1>
<p class="text-sm text-slate-500 mb-4">Last {len(rows)} interactions ·
<a class="underline" href="/admin/traces.json">json</a> · route: chitchat=no tools,
focused=pruned, full=all tools</p>
{"<table class='w-full text-sm'><thead><tr class='border-b-2 border-slate-300 dark:border-slate-600'>"
 + ths + "</tr></thead><tbody>" + "".join(body) + "</tbody></table>" if rows else empty}
</body></html>""")


# ------------------------------------------------- /methodology (v6 §1: transparency)
@app.get("/methodology.json")
def methodology_json() -> dict:
    """The honest numbers as JSON — the same payload get_methodology hands the model.

    Public and unauthenticated on purpose: it is a statement about how well this system works,
    which is precisely the thing a sceptical person should be able to read without signing up.
    """
    from orchestrator.methodology import methodology

    return methodology()


# --- static frontend (mounted last so it doesn't shadow the API routes above) ----------------
if WEB_DIR.is_dir():
    @app.get("/")
    def _index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    # Registered BEFORE the StaticFiles mount below, which is what makes the pretty URL work:
    # the mount would otherwise only serve it at /methodology.html.
    @app.get("/methodology")
    def _methodology_page() -> FileResponse:
        return FileResponse(WEB_DIR / "methodology.html")

    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
