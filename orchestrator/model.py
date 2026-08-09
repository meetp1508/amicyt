"""The model = system prompt + Gemini + the four tools, wired in a loop.

Gemini's weights never change. This file is what makes it an Indian-stock-market
analyst: the system prompt below + the tools from tools.py.

Build order:
  Step 0 (DONE) — `ask()` works with ZERO tools (bare chat loop).
  Step 1-4 — register one tool at a time from tools.TOOL_REGISTRY inside the loop.

SDK: google-genai (the current, supported package). `google-generativeai` is deprecated.
"""

from __future__ import annotations

import os
import re
import sys
import time
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from data_pipeline.resolve import company_name

from . import memory, planner, router, verify
from .tools import ACTIVE_DECLARATIONS, ACTIVE_REGISTRY, USER_SCOPED_TOOLS

load_dotenv()

# Free-tier daily limits are PER-MODEL and tiny, and each question costs 2-5 calls — so the
# default is the lite model, which has the highest free quota. Override with GEMINI_MODEL in .env.
# Keep this value in step with .env.example and CLAUDE.md; they disagreed three ways before.
MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite")
MAX_TOOL_ITERATIONS = 10  # headroom for multi-peer comparisons; still guards runaway loops
MAX_RETRIES_429 = 2       # free-tier rate-limit retries before giving up (bounded)
DEFAULT_RETRY_WAIT = 6.0  # seconds, used when the API doesn't suggest a retryDelay
RATE_LIMIT_MAX_WAIT = 20  # never sleep longer than this on a single 429 (avoid long hangs)

# What the USER sees when the daily quota is gone. It used to read "Switch GEMINI_MODEL in .env to
# another model ... or enable billing" — instructions for whoever deploys the app, shown to whoever
# is using it. With ~20 free calls/day per model at 2-5 calls a question, a visitor reaches this
# after roughly five questions, so it is a routine screen, not an edge case: it has to say what
# happened and what the reader can do, in that reader's terms. The operator's version of the same
# event goes to stderr, where the operator actually is.
QUOTA_MESSAGE = (
    "⚠️ I've reached today's limit with the AI service that powers me, so I can't run another "
    "analysis right now. The limit resets each day — please try again later. Nothing you asked "
    "was lost, and none of the market data you've already seen is affected.")
QUOTA_OPERATOR_HINT = (
    f"Gemini free-tier daily quota exhausted for {MODEL_NAME}. Switch GEMINI_MODEL in .env to a "
    f"model with a larger free allowance (e.g. gemini-2.5-flash-lite), wait for the daily reset, "
    f"or enable billing.")

# The system prompt lives in orchestrator/system_prompt.md so it's easy to edit without
# touching code (no Python-string escaping). Edit that file; restart to pick up changes.
_PROMPT_PATH = Path(__file__).resolve().parent / "system_prompt.md"
try:
    SYSTEM_PROMPT = _PROMPT_PATH.read_text(encoding="utf-8").strip()
except FileNotFoundError:  # fallback keeps the app runnable if the file is missing
    SYSTEM_PROMPT = "You are an expert Indian stock market analyst. Use your tools to answer factually."


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    """Lazily build one cached Gemini client from GEMINI_API_KEY."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing — fill it in .env")
    return genai.Client(api_key=key)


def _config(user_memory: str | None = None,
            plan_hint: str | None = None,
            tool_names: frozenset[str] | None = None) -> types.GenerateContentConfig:
    """Generation config exposing the tools the router allows this turn.

    Automatic function calling is disabled so we drive the loop ourselves — that keeps
    control over dispatch and leaves a clean hook for Loop-1 interaction logging later.

    `user_memory` (Phase-0 Memory pattern) is the signed-in user's portfolio + preferences
    block from db.portfolio.build_memory_block(); appended to the system prompt so answers are
    personalised. `plan_hint` (Phase-1 Planning pattern) is a one-line suggested tool order from
    orchestrator/planner.py — a soft nudge the model may follow or override. Both ride along in
    the SAME request, so neither costs an extra LLM call.

    `tool_names` (Tier-A Router pattern, orchestrator/router.py): None exposes every ACTIVE tool
    (the historical behaviour); a subset exposes only those; an EMPTY set exposes none at all, so
    a greeting can't trigger a tool round-trip. Same name-filter trick multi_agent.py uses.
    """
    instruction = SYSTEM_PROMPT
    if user_memory:
        instruction = f"{instruction}\n\n{user_memory}"
    if plan_hint:
        instruction = f"{instruction}\n\n{plan_hint}"

    decls = (ACTIVE_DECLARATIONS if tool_names is None
             else [d for d in ACTIVE_DECLARATIONS if d.name in tool_names])
    return types.GenerateContentConfig(
        system_instruction=instruction,
        # Omit `tools` entirely when nothing is exposed — an empty Tool() is rejected by the API.
        tools=[types.Tool(function_declarations=decls)] if decls else None,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )


def _new_trace() -> dict:
    """A fresh cost/latency trace for one turn (Tier-A A1 Observability).

    Filled in by _generate (tokens/calls) and _dispatch (per-tool timings), stamped with the
    router's decision, and persisted to interaction_log by db.client.log_interaction. Everything
    here is metadata the API already returns, so capturing it costs ZERO extra LLM calls.
    """
    return {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "tool_timings": [], "symbols": [], "model_version": MODEL_NAME, "route": None,
            "exposed_tools": None, "total_latency_ms": 0}


def _record_usage(resp, trace: dict | None) -> None:
    """Accumulate one response's token usage onto the trace (best-effort; usage may be None)."""
    if trace is None:
        return
    trace["llm_calls"] += 1
    usage = getattr(resp, "usage_metadata", None)
    if usage is None:
        return
    # `thoughts_token_count` is billed as output on thinking models, so fold it into completion.
    completion = (getattr(usage, "candidates_token_count", 0) or 0) + \
                 (getattr(usage, "thoughts_token_count", 0) or 0)
    trace["prompt_tokens"] += getattr(usage, "prompt_token_count", 0) or 0
    trace["completion_tokens"] += completion
    trace["total_tokens"] += getattr(usage, "total_token_count", 0) or 0


def _retry_seconds(err: genai_errors.ClientError) -> float:
    """Pull the API-suggested retry delay out of a 429, else fall back to a default."""
    m = re.search(r"retryDelay['\"]?:\s*['\"]?(\d+(?:\.\d+)?)", str(err))
    return float(m.group(1)) + 0.5 if m else DEFAULT_RETRY_WAIT


def _drain(gen):
    """Run a progress-emitting generator to completion and return its return value.

    The streaming and non-streaming paths share one implementation: the generator yields
    progress events for callers that want them, and returns the real result. Callers that
    don't care about progress just drain it.
    """
    try:
        while True:
            next(gen)
    except StopIteration as stop:
        return stop.value


def _generate_stream(client, contents, config, trace: dict | None = None):
    """generate_content with BOUNDED, visible backoff on 429 (free-tier rate limits).

    A generator: yields {"type": "waiting", "seconds": n} before each backoff sleep so the UI
    can explain the pause, and RETURNS the response. Use `yield from` to call it, or _generate()
    below if you don't want the events.

    The free tier is tiny (~20 requests/window) and each question costs 2+ calls, so 429s
    are common. We cap each wait and the retry count so a rate limit never turns into a
    multi-minute silent hang; if it still fails, the 429 propagates for ask() to explain.

    When `trace` is passed, each SUCCESSFUL response adds its token usage to it (A1). Failed
    retries are not counted — a 429/503 produced no tokens.
    """
    for attempt in range(MAX_RETRIES_429 + 1):
        try:
            resp = client.models.generate_content(
                model=MODEL_NAME, contents=contents, config=config)
            _record_usage(resp, trace)
            return resp
        except genai_errors.ClientError as e:
            if e.code == 429 and attempt < MAX_RETRIES_429:
                wait = min(_retry_seconds(e), RATE_LIMIT_MAX_WAIT)
                print(f"⏳ Gemini rate limit — waiting {wait:.0f}s "
                      f"(retry {attempt + 1}/{MAX_RETRIES_429})...", file=sys.stderr)
                yield {"type": "waiting", "seconds": round(wait)}
                time.sleep(wait)
                continue
            raise
        except genai_errors.ServerError as e:
            # Transient 5xx ("model busy / high demand") — short backoff and retry.
            if attempt < MAX_RETRIES_429:
                print(f"⏳ Gemini busy ({e.code}) — retrying "
                      f"({attempt + 1}/{MAX_RETRIES_429})...", file=sys.stderr)
                yield {"type": "waiting", "seconds": 3}
                time.sleep(3)
                continue
            raise


def _generate(client, contents, config, trace: dict | None = None):
    """Blocking wrapper around _generate_stream for callers that don't stream (multi_agent)."""
    return _drain(_generate_stream(client, contents, config, trace))


def _dispatch(name: str, args: dict, trace: dict | None = None,
              user_id: str | None = None) -> dict:
    """Run one requested tool by name, returning a JSON-serializable result dict.

    When `trace` is passed, records {tool, ms, ok} so /admin/traces can show WHICH tool was slow
    (A1). Timing wraps the tool itself — a cold symbol (live fetch) vs a cache hit is visible.

    `user_id` is the SESSION's identity, injected here into the user-scoped tools (v4's
    get_portfolio_overview). It is deliberately not a declared parameter of those tools, and any
    model-supplied `user_id` in `args` is DROPPED: the identity of the person whose private,
    RLS-protected holdings we read must come from the signed cookie, never from text the model
    generated — text that a prompt injection in a news headline can influence.
    """
    started = time.perf_counter()
    fn = ACTIVE_REGISTRY.get(name)
    if fn is None:
        result = {"error": f"unknown tool: {name}"}
    else:
        try:
            call_args = dict(args or {})
            if name in USER_SCOPED_TOOLS:
                call_args.pop("user_id", None)      # never trust a model-supplied identity
                call_args["user_id"] = user_id
            result = fn(**call_args)
        except Exception as e:  # surface the failure to the model rather than crashing
            result = {"error": f"{name} failed: {e}"}
    # Tell the model WHICH company it just got, not merely which ticker. A wrong-but-real
    # ticker ("SBI Funds" guessed as SBIN) returns a completely healthy payload, so nothing
    # else in it can betray a mis-resolution. Stamped here rather than in each tool so every
    # per-symbol tool and every return path — including the error ones — carries it.
    if isinstance(result, dict) and "company_name" not in result:
        symbol = result.get("symbol")
        if isinstance(symbol, str) and symbol:
            if (resolved_name := company_name(symbol)):
                result["company_name"] = resolved_name
    if trace is not None:
        trace["tool_timings"].append({
            "tool": name,
            "ms": round((time.perf_counter() - started) * 1000, 1),
            "ok": not (isinstance(result, dict) and "error" in result),
        })
        # The CANONICAL symbol(s) this turn was actually about, straight from the tool that fetched
        # them — resolve_symbol() has already turned "hcl tech" into HCLTECH. A per-symbol tool
        # returns one at the top level as `symbol`; compare_symbols (v6 §2) resolves several and
        # returns them as `symbols`. Both feed titles.make_title, which is why a comparison must
        # contribute ALL its names — titling "INFY vs TCS" after only the first would be the same
        # wrong-subject bug titles.py already guards against. scan_market and the portfolio tools
        # return neither, which is right: a screen is not "about" whichever stock it listed first.
        if isinstance(result, dict):
            resolved_syms = result.get("symbols")
            if not isinstance(resolved_syms, list):
                one = result.get("symbol")
                resolved_syms = [one] if isinstance(one, str) and one else []
            for sym in resolved_syms:
                if isinstance(sym, str) and sym and sym not in trace["symbols"]:
                    trace["symbols"].append(sym)
    return result


MAX_HISTORY_MESSAGES = 10   # prior MESSAGES (not exchanges) kept verbatim — caps tokens/cost


def _history_to_contents(history: list[dict] | None) -> list[types.Content]:
    """Map prior chat turns [{role, content}] to genai Content (assistant -> 'model').

    The last MAX_HISTORY_MESSAGES ride along verbatim; everything older is CONDENSED into one
    recap turn (orchestrator/memory.py, zero LLM calls) rather than dropped. Dropping them was
    master-plan-v4's P0 bug: 20 turns in, "what about its fundamentals?" no longer knew what "its"
    referred to. Condensing here — not in _config's system instruction — means every caller
    (ask_events and all three of multi_agent's) inherits the memory without a signature change.
    """
    turns = history or []
    out: list[types.Content] = []

    recap = memory.condense(turns[:-MAX_HISTORY_MESSAGES]) if len(turns) > MAX_HISTORY_MESSAGES \
        else None
    if recap:
        out.append(types.Content(role="user", parts=[types.Part(text=recap)]))

    for turn in turns[-MAX_HISTORY_MESSAGES:]:
        text = (turn.get("content") or "").strip()
        if not text:
            continue
        role = "model" if turn.get("role") == "assistant" else "user"
        out.append(types.Content(role=role, parts=[types.Part(text=text)]))
    return out


def ask(user_input: str, history: list[dict] | None = None,
        user_memory: str | None = None, user_id: str | None = None) -> str:
    """Run one user turn through the tool-calling loop and return the final answer."""
    return ask_traced(user_input, history=history, user_memory=user_memory,
                      user_id=user_id)["answer"]


def ask_traced(user_input: str, history: list[dict] | None = None,
               user_memory: str | None = None, user_id: str | None = None) -> dict:
    """Run one user turn and return {"answer", "tools_called", "audit", "plan", "trace"}.

    Blocking wrapper over ask_events() — identical behaviour, progress events discarded.
    Streaming callers (backend/main.py's /ask/stream) iterate ask_events() directly.
    """
    return _drain(ask_events(user_input, history=history, user_memory=user_memory,
                             user_id=user_id))


def ask_events(user_input: str, history: list[dict] | None = None,
               user_memory: str | None = None, user_id: str | None = None):
    """The tool-calling loop as a generator: yields progress events, returns the answer envelope.

    Yields (for the UI to narrate what the analyst is doing — status only, never answer text):
      {"type": "plan",       "steps": [{tool, why}], "route": str}   once, before any LLM call
      {"type": "thinking",   "step": int}                            before each LLM call
      {"type": "waiting",    "seconds": int}                         rate-limit / busy backoff
      {"type": "tool_start", "tool": str, "args": dict}              before each tool runs
      {"type": "tool_end",   "tool": str, "ok": bool}                after each tool runs
      {"type": "verifying"}                                          before the reflection pass
    Returns {"answer", "tools_called", "audit", "plan", "trace"} — the same envelope ask_traced
    has always returned. The answer is NEVER streamed: verify.review() rewrites it post-hoc to
    enforce the forecast-% hard rule, so partial text could contradict the final text.

    `history` is the prior conversation as [{"role": "user"|"assistant", "content": str}, ...];
    it gives the model memory so a clarify-then-answer flow works across turns (e.g. it asks
    "which Adani stock?" and can use the reply). `user_memory` is the signed-in user's
    portfolio/preferences block (Phase-0 Memory) appended to the system prompt. `user_id` is that
    user's identity, injected into the user-scoped tools by _dispatch and never exposed to the
    model (v4 Feature 1 — see USER_SCOPED_TOOLS); None for an anonymous turn. Records
    dispatched tool names for Loop-1 logs, runs a code-based reflection audit (Phase-0
    Reflection, verify.py) over the final answer, and attaches a pre-loop plan (Phase-1
    Planning, planner.py) as a soft hint + an inspectable trace.

    1. Sketch a tool plan and inject it as a soft hint (planner.py — 0 extra calls).
    2. Ask the router which tools to even expose (router.py — 0 extra calls, often SAVES one).
    3. Send the history + message + allowed tool definitions to Gemini.
    4. If Gemini asks to call a tool, dispatch via ACTIVE_REGISTRY and run it.
    5. Feed the tool result back to Gemini.
    6. Repeat until Gemini returns a final answer (or the iteration guard trips).
    7. Audit the answer's numbers against the tool results (soft flag) and enforce the
       forecast-% hard rule before returning.

    `trace` (Tier-A A1) carries latency/tokens/per-tool timings/route for interaction_log.
    """
    started = time.perf_counter()
    trace = _new_trace()
    the_plan = planner.plan(user_input, history)
    # Router gate: decide which tools Gemini may see. A greeting exposes none, so it answers in a
    # single call instead of burning a tool round-trip of the free-tier quota.
    the_route = router.route(user_input, the_plan)
    trace["route"] = the_route["mode"]
    trace["exposed_tools"] = (None if the_route["tools"] is None
                              else sorted(the_route["tools"]))
    yield {"type": "plan", "steps": the_plan.get("steps") or [], "route": the_route["mode"]}

    client = _client()
    # A chit-chat turn has no tools to order, so the planner hint would just be noise.
    plan_hint = None if the_route["mode"] == "chitchat" else the_plan.get("hint")
    config = _config(user_memory, plan_hint, the_route["tools"])
    contents: list[types.Content] = _history_to_contents(history)
    contents.append(types.Content(role="user", parts=[types.Part(text=user_input)]))
    tools_called: list[str] = []
    tool_results: list = []   # raw results, for the reflection number-audit
    # The same payloads, paired with the tool that produced them, for the UI's "show your work"
    # (master-plan-v6 §1). verify.review() already re-checks every number in the answer against
    # these; this makes the thing it checked against VISIBLE, so the user can do it too.
    #
    # NOT PERSISTED, deliberately. A get_portfolio_overview payload is the user's real holdings,
    # and interaction_log is read by /admin/traces — writing evidence there would move personal
    # data out of the RLS-protected tables that exist to hold it. Per-answer, in memory, back to
    # the person who asked and nobody else.
    evidence: list[dict] = []

    def _done(answer: str, audit: dict | None = None) -> dict:
        """Stamp the wall-clock latency and return ask_traced's standard envelope."""
        trace["total_latency_ms"] = round((time.perf_counter() - started) * 1000)
        return {"answer": answer, "tools_called": tools_called, "audit": audit,
                "plan": the_plan.get("steps"), "trace": trace, "evidence": evidence}

    def _final(answer: str) -> dict:
        """Reflection pass: audit numbers vs tool outputs, enforce the forecast-% rule."""
        corrected, audit = verify.review(answer, tool_results, user_input, history)
        return _done(corrected, audit)

    try:
        # Phase-2 multi-agent mode (Quant + Fundamental + Synthesizer) is OFF by default — it makes
        # ~3 LLM calls/question, unaffordable on the free tier. Enable with MULTI_AGENT=1 once
        # billing is on; the single-loop path below is unchanged otherwise.
        #
        # INSIDE the try on purpose: it used to return before it, so a 429 in multi-agent mode
        # escaped as an unhandled ClientError (HTTP 500) instead of getting the friendly
        # quota message every other path gives.
        if os.environ.get("MULTI_AGENT"):
            from . import multi_agent   # lazy import avoids a circular import at module load
            # multi_agent runs its own 3-call pipeline; narrate it as one opaque "thinking" step.
            yield {"type": "thinking", "step": 0}
            return multi_agent.run(user_input, history=history, user_memory=user_memory,
                                   user_id=user_id)

        for step in range(MAX_TOOL_ITERATIONS):
            # step 0 is the first pass; later steps mean "re-reading the data it just fetched".
            yield {"type": "thinking", "step": step}
            resp = yield from _generate_stream(client, contents, config, trace)
            calls = resp.function_calls or []
            if not calls:
                yield {"type": "verifying"}
                return _final((resp.text or "").strip())

            # Record the model's tool-request turn, then answer each call.
            contents.append(resp.candidates[0].content)
            for call in calls:
                tools_called.append(call.name)
                args = dict(call.args or {})
                yield {"type": "tool_start", "tool": call.name, "args": args}
                result = _dispatch(call.name, args, trace, user_id)
                yield {"type": "tool_end", "tool": call.name,
                       "ok": not (isinstance(result, dict) and "error" in result)}
                tool_results.append(result)
                evidence.append({"tool": call.name, "args": args, "result": result})
                contents.append(types.Content(
                    role="user",
                    parts=[types.Part.from_function_response(
                        name=call.name, response={"result": result})],
                ))
    except genai_errors.ClientError as e:
        if e.code == 429:
            print(f"⚠️ {QUOTA_OPERATOR_HINT}", file=sys.stderr)
            return _done(QUOTA_MESSAGE)
        raise
    except genai_errors.ServerError:
        return _done("⚠️ The Gemini model is temporarily busy (high demand). Please try again in "
                     "a few seconds.")

    return _done("I wasn't able to finish gathering the data for that — "
                 "please try asking again or narrow the question.")


if __name__ == "__main__":
    # Multi-turn REPL — keeps history so clarify-then-answer works (Ctrl-C to quit).
    print(f"Indian Stock Market AI [{MODEL_NAME}] — type a question (Ctrl-C to quit)")
    history: list[dict] = []
    try:
        while True:
            msg = input("> ")
            if not msg.strip():
                continue
            answer = ask(msg, history=history)
            print(answer)
            history.append({"role": "user", "content": msg})
            history.append({"role": "assistant", "content": answer})
    except (KeyboardInterrupt, EOFError):
        print()
