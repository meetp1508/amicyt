# Agentic Upgrade Roadmap — v2 (Production-Maturity Layer)

> Turns the **v2** external-AI feedback in [`response-ai-v2.md`](response-ai-v2.md) into a
> grounded, prioritized plan for **this** repo. Read [`CLAUDE.md`](CLAUDE.md),
> [`master-plan.md`](master-plan.md), and the first-round [`agentic-roadmap.md`](agentic-roadmap.md)
> first — this doc sits **on top of** them.
>
> **Optimized for:** *learning production agentic patterns* + **free-tier now, billing later**.
> Front-load upgrades that cost **zero extra LLM calls**; gate call-multiplying ones behind flags.

---

## Why a v2 roadmap at all

The first roadmap answered `response-ai.md` (v1). **Most of it is already built** — so before
adding anything, here's the honest ledger of what v1 asked for and where it landed in code:

| v1 pattern | Status | Lives in |
|---|---|---|
| Memory (portfolio + user context + thesis) | ✅ built | [`db/portfolio.py`](db/portfolio.py), `portfolio`/`user_context` tables |
| Code-based reflection / number audit | ✅ built | [`orchestrator/verify.py`](orchestrator/verify.py) |
| Intent extraction (Loop 1) | ✅ built | [`orchestrator/intent.py`](orchestrator/intent.py) → `interaction_log.extracted_intent` |
| Planning (heuristic; LLM gated) | ✅ built | [`orchestrator/planner.py`](orchestrator/planner.py) |
| Multi-agent (Quant/Fundamental/Synth) | ✅ built, gated | [`orchestrator/multi_agent.py`](orchestrator/multi_agent.py) (`MULTI_AGENT=1`) |
| Proactive monitoring / alerts | ✅ built | [`data_pipeline/run_scan.py`](data_pipeline/run_scan.py), [`db/alerts.py`](db/alerts.py), [`monitor.py`](data_pipeline/monitor.py) |
| Learning Agent (Loop 2) | ✅ built | [`prediction_engine/evaluate.py`](prediction_engine/evaluate.py) |
| Self-correction (errors fed back to model) | ⚠️ passive | [`orchestrator/model.py`](orchestrator/model.py) `_dispatch` returns `{"error": …}` |

So the app is already a **solid single-agent ReAct loop with memory, planning, reflection, and a
learning loop**. v2 asks a *different, harder* question: **is it a production-grade agent?** The
v2 replies converge on six capabilities we do **not** have yet — and they are exactly the ones
that separate a working prototype from something operable, debuggable, and trustworthy at scale.

---

## What v2 actually adds (and where we stand)

| # | v2 concept (Gemini + ChatGPT) | Plain meaning | This repo today |
|---|---|---|---|
| A | **Observability / AgentOps** (Langfuse, Arize Phoenix) | See every LLM call, tool call, latency, token spend, and *why* the model chose a tool | ✅ **built** — per-turn trace in [`model.py`](orchestrator/model.py) → 8 `interaction_log` columns → `/admin/traces` |
| B | **Output guardrails via structured output** (Pydantic / JSON Schema) | Enforce the answer shape *in code*, not just via prompt + regex | ⚠️ partial — [`verify.py`](orchestrator/verify.py) regex-checks numbers & the forecast-% rule, but the final answer is free-form prose, not schema-validated |
| C | **State-machine orchestration + durable checkpoints** (LangGraph-style) | Explicit states; resume a conversation from DB after a crash/restart | ❌ none — the loop is an in-memory `for` range in [`model.py`](orchestrator/model.py); state is lost on restart |
| D | **Router pattern** | A cheap gate *before* the tool loop: greetings/chit-chat skip tools entirely; simple asks expose only the needed tool | ✅ **built** — [`router.py`](orchestrator/router.py) prunes the exposed tool set (chitchat / focused / full) |
| E | **Agent-level evaluation harness** (tool-selection %, hallucination rate, cache-hit, latency) | Measure whether the *agent* improved, not just the ML model | ⚠️ partial — Loop 2 evaluates **predictions** only; no agent-behaviour metrics. **Now unblocked** by A1's trace columns |
| F | **Cost-aware execution** (deterministic-before-LLM, cache analyses, cheap/expensive routing) | Don't spend a Gemini call when code or cache can answer | ⚠️ partial — data is cached and D1 now skips tools for chit-chat; **answers/LLM passes still aren't cached**, no model-tier routing |

Two v2 ideas are **already covered — don't rebuild:**
- **Reflection loop with a capped Critic** → we have the *free* version ([`verify.py`](orchestrator/verify.py)).
  The LLM-critic escalation is the billing-later upgrade (item **B2** below), capped at 2 iters.
- **Richer memory taxonomy** (semantic/episodic/procedural/working) → partly present. `user_context`
  = semantic, `conversations`/`messages` = episodic, thesis-memory = procedural-ish. Gap is small
  and additive (item **F3**), not a new subsystem.

---

## Reality checks that shape what's worth doing

1. **Free-tier Gemini quota is tiny** (~20 req/day/model, 2–5 calls/question). Anything that adds
   an LLM pass is *deferred behind a flag*. The high-value v2 work (**A, C, D, E, F**) is mostly
   **plumbing and code** — **zero extra LLM calls** — which is why v2 is a *great* free-tier fit.
2. **We already own the loop.** Auto-function-calling is deliberately disabled
   ([`model.py:76-77`](orchestrator/model.py)). Observability wraps `_generate`/`_dispatch`; a
   router slots in *before* the loop; checkpointing wraps `contents`. The seams exist.
3. **Analysis only — no auto-trading** (SEBI). Event-driven items stay framed as *analysis*.
4. **`ask_traced` already returns `{answer, tools_called, audit, plan}`** — a ready-made trace
   envelope. Most of observability is *persisting what we already compute*, not new computation.

---

## Priority at a glance

| Tier | Item | v2 concept | Extra LLM calls | Effort |
|---|---|---|---|---|
| **✅ Done** | A1. Trace + cost/latency capture → `interaction_log` | Observability | **0** | S |
| **✅ Done** | A2. Local trace viewer (`/admin/traces`) | Observability | **0** | M |
| **✅ Done** | D1. Router gate (skip tools for chit-chat; expose only needed tools) | Router | **0** (saves calls) | S |
| **A — Now** | B1. Structured final-answer envelope (Pydantic) | Guardrails | **0**→+1 ⚠️ | M |
| **B — Next** | E1. Agent-eval harness (tool-selection, hallucination, cache-hit, latency) | Evaluation | **0** | M |
| **B — Next** | F1. Answer/response cache (skip the whole loop on repeats) | Cost | **0** (saves calls) | S |
| **B — Next** | C1. Durable conversation checkpointing (resume after restart) | State machine | **0** | M |
| **C — Later** | B2. LLM-critic reflection escalation (capped at 2) | Reflection | +1–2 (gated) | M |
| **C — Later** | C2. Explicit state-machine refactor (states, not a bare loop) | State machine | 0 | L |
| **C — Later** | F2. Cheap/expensive model routing | Cost | 0 | M |
| **C — Later** | F3. Memory taxonomy fill (episodic recall + procedural) | Memory | 0 | M |
| **C — Later** | G1. Event-driven triggers (news/earnings → analysis) | Event-driven | batched | L |

---

## Tier A — A1 / A2 / D1 shipped ✅

### A1. Trace + cost/latency capture ⭐ *(concept: Observability)* — **DONE**

- **Was:** `interaction_log` stored no latency, no tokens, no per-tool timing. An agent failure
  was invisible.
- **Now:** [`model.py`](orchestrator/model.py) builds a `_new_trace()` per turn; `_generate`
  accumulates `resp.usage_metadata` (prompt/completion/total tokens, `llm_calls`) and `_dispatch`
  records `{tool, ms, ok}` timings. `ask_traced` stamps `total_latency_ms` and returns `trace` on
  **all four** exit paths (answer, 429, 503, loop-exhausted). Persisted by
  `db.client.log_interaction(trace=…)` into 8 new `interaction_log` columns.
  [`multi_agent.py`](orchestrator/multi_agent.py) shares one trace across both sub-agents +
  synthesizer, so `MULTI_AGENT=1`'s real ~3× cost is now visible.
- **Resilience:** if the trace columns don't exist yet, `log_interaction` retries the insert
  *without* them — the row (and the `interaction_id` that 👍/👎 depends on) is never lost.
- **Known gap:** `planner._llm_steps` calls `generate_content` directly, so its tokens aren't
  counted. Inert unless `PLANNER_LLM=1`; noted in a comment there.

### A2. Trace viewer *(concept: Observability)* — **DONE**

- `GET /admin/traces` (HTML) + `GET /admin/traces.json` in [`backend/main.py`](backend/main.py),
  reading `db.client.recent_interactions()`. Shows question, route, per-tool timings, latency,
  llm_calls, tokens, reflection-audit flags, and thumbs.
- Gated on a new `ADMIN_EMAILS` env var; non-admins get **404** (not 403 — the route's existence
  isn't leaked). Unset ⇒ page disabled entirely. All cells `html.escape()`d.
- **Zero new dependencies.** Arize Phoenix / OTel stays optional and unbuilt — revisit if the
  simple table stops being enough.

### D1. Router gate *(concept: Router pattern)* — **DONE**

- [`orchestrator/router.py`](orchestrator/router.py) decides which tools Gemini even *sees*,
  reusing `planner._PLANS` rather than inventing a second mapping:
  - **chitchat** ("hi", "thanks", "what can you do?") → **no tools exposed**; the turn costs
    1 LLM call instead of a tool round-trip. Requires a *positive* greeting match **and** no
    ticker, so "Hi, what is RELIANCE trading at?" correctly stays a real question.
  - **focused** (`price`/`news`/`valuation`/`discovery`) → only that question type's tools.
  - **full** (`outlook`/`analysis`/`compare`/`debate`/`other`) → every tool, unchanged. Ambiguous
    questions keep their tools so the clarifying-question behaviour still works.
- `planner.plan()` now returns `question_type`; `_config(…, tool_names=…)` filters
  `ACTIVE_DECLARATIONS` (same trick [`multi_agent.py`](orchestrator/multi_agent.py) already used)
  and omits `tools` entirely when the set is empty.
- **Pruning is conservative and measurable:** the chosen route lands in `interaction_log.route`,
  so E1 can *measure* whether pruning ever cost an answer instead of us guessing.

### B1. Structured final-answer envelope *(concept: Output guardrails)* — **still to do**

> ⚠️ **Correction found while building Tier A:** this is **not** free. Gemini rejects
> `response_schema` together with `tools` in the same request, and the frontend renders answers as
> markdown (`renderMd(answer)`, `frontend/web/app.js`). So B1 costs either **+1 LLM call** (a
> separate, tool-less structuring turn) or a prompt-instructed-JSON + Pydantic-validate approach
> plus a renderer change in both `frontend/web/app.js` and `frontend/app.py`. Plan it as its own
> pass, not a quick add-on.

v2's point: don't trust the prompt alone to keep the answer shape — enforce it in code. We
already enforce the *forecast-%* rule; extend that to a validated **answer envelope**.

- **Status:** partial. [`verify.py`](orchestrator/verify.py) enforces the one hard rule + audits
  numbers, but the answer is free-form; there's no schema guaranteeing the View/Technicals/
  Fundamentals/News/Bottom-line structure or a machine-readable band.
- **Build (0 extra calls — validate, don't re-ask):**
  - A **Pydantic** `AnswerEnvelope` (`view`, `band: Literal[the 5 allowed bands]`,
    `technicals`, `fundamentals`, `news: list[Citation]`, `bottom_line`, `caveats`).
  - Ask Gemini's **final** turn for JSON via `response_mime_type="application/json"` +
    `response_schema` (already used in [`planner.py:79`](orchestrator/planner.py)); validate with
    Pydantic; render prose from the validated object in [`frontend/web/`](frontend/web/).
  - On validation failure, **fall back to the current free-form path** (no extra call, no
    regression). The band `Literal` makes hard-rule #1 *structurally impossible* to violate.
- **Payoff:** guardrails at the type level (v2's core point), citations become first-class, and
  the UI can render a consistent card instead of parsing markdown.

---

## Tier B — Next (still free, needs Tier A first)

### E1. Agent-evaluation harness *(concept: Evaluation)*

Loop 2 measures the **prediction**; nothing measures the **agent**. Once A1 logs traces, add an
offline report over `interaction_log` — the metrics v2 lists.

- **Build:** `prediction_engine/`-style `orchestrator/eval_agent.py` (or extend
  [`evaluate.py`](prediction_engine/evaluate.py)) computing, per period:
  **tool-selection sanity** (did tools match `question_type`?), **hallucination proxy**
  (`answer_audit.unsourced_count` rate + `blocked` rate from verify.py), **cache-hit rate**,
  **p50/p95 latency**, **tokens/question**, **thumbs-up rate**. Optionally a tiny **golden set**
  (~20 hand-labelled Q→expected-tools) run on demand.
- **Wire:** a monthly GitHub Action mirroring
  [`monthly_evaluation.yml`](.github/workflows/monthly_evaluation.yml). Human-reviewed, never
  auto-mutating the prompt (same discipline as Loop 1).

### F1. Answer/response cache *(concept: Cost-aware execution)*

Data is cached; **answers aren't**. Identical/near-identical questions re-run the whole loop.

- **Build:** hash `(normalized_question, symbol, date_bucket)` → cache the final envelope for a
  short TTL (e.g. same trading day) in a `response_cache` table or the existing cache layer.
  Serve cache-hits with **zero** LLM calls; record a `cache_hit` flag for E1.
- **Guard:** never cache across a fresh news/price event for the symbol (bust on new
  `news_items`/`price_history` for that instrument).

### C1. Durable conversation checkpointing *(concept: State machine / LangGraph checkpointers)*

v2's LangGraph headline feature, minus LangGraph: persist loop state so a conversation survives a
restart. We **already** persist `conversations`/`messages` — extend that to the *in-flight* loop.

- **Build:** before/after each loop iteration in `ask_traced`, checkpoint `contents` +
  `tools_called` + `plan` to a `checkpoints` row keyed by `conversation_id` + turn. On resume,
  rehydrate instead of restarting. Small, but it's the real "pick up where it left off" property.
- **Note:** full LangGraph adoption is **not** recommended yet — it's a heavy dependency for a
  free-tier prototype and we'd lose the transparent, own-the-loop design. Hand-rolled
  checkpointing teaches the same concept at a fraction of the weight.

---

## Tier C — Later (gated / heavier / billing-aware)

- **B2. LLM-critic reflection escalation** — when `verify.py` flags unsourced numbers, a *second*
  Gemini pass rewrites to drop them. **Cap at 2 iterations** (v2's explicit guard). +1–2 calls →
  gate behind `CRITIC_LLM=1`, off on free tier.
- **C2. Explicit state-machine refactor** — replace the bare `for` loop with named states
  (`ROUTE → PLAN → ACT → REFLECT → RESPOND`) as a small hand-rolled FSM. Pure clarity/debuggability
  win; do it *after* A–B so traces/checkpoints have states to attach to.
- **F2. Cheap/expensive model routing** — router (D1) picks `gemini-*-flash-lite` for simple asks,
  a stronger model for full analysis. Real value only once billing/multiple tiers are in play.
- **F3. Memory taxonomy fill** — add **episodic recall** (retrieve relevant past turns for a
  returning user, not just the last 10) and **procedural** notes ("this user always wants the
  fundamentals first"). Builds on existing tables; 0 extra calls.
- **G1. Event-driven triggers** — in the daily cron, a new-earnings / bearish-cross / negative-news
  event on a portfolio symbol *starts* an analysis (v2's event-driven pattern). Reuses
  [`alerts.py`](db/alerts.py) + [`monitor.py`](data_pipeline/monitor.py); batched, off the
  interactive path, framed as analysis (SEBI).

---

## Sprint 1 — shipped ✅

**A1 + D1 + A2** landed together: the app now has **eyes** (traces), a **reflex not to waste
calls** (router), and a **window to watch itself** (`/admin/traces`) — with **zero extra LLM
calls**, exactly as planned. Files: `orchestrator/router.py` (new), `model.py`, `planner.py`,
`multi_agent.py`, `db/client.py`, `db/schema.sql`, `backend/main.py`, `frontend/app.py`,
`.env.example`.

## Suggested next sprint

1. **E1 — agent-eval harness.** Now unblocked: `interaction_log` finally carries route, latency,
   tokens, per-tool timings, and audit flags. First question to answer with real data: *did D1's
   pruning ever deny the model a tool it needed?* (compare `route='focused'` rows' thumbs-down
   rate against `route='full'`). Tune `router.PRUNE_TYPES` from evidence, not intuition.
2. **F1 — answer cache.** Cheapest remaining quota saving.
3. **B1 — structured envelope.** Now understood to be a real chunk of work (see its ⚠️ above),
   not a freebie. Do it deliberately.

---

## Follow-up worth doing before real traffic

**`interaction_log` has no RLS.** Every other user-content table (`portfolio`, `user_context`,
`alerts`, `users`, `conversations`, `messages`) is `enable row level security` with no policies,
reachable only via the service-role client. `interaction_log` — which stores raw `user_input` and
`final_response` — is readable and writable with the **publishable anon key**. The `/admin/traces`
HTTP gate does not change that. Fix is small and self-contained: enable RLS on the table and
switch `log_interaction`/`save_feedback`/`recent_interactions` to `get_supabase_admin()`.

---

## Explicitly *not* doing yet (and why)

- **Full LangGraph / CrewAI / AutoGen adoption** — heavy deps; we already own a transparent loop.
  Hand-roll the *concepts* (checkpointing C1, FSM C2) instead. Both v2 replies agree: learn the
  patterns, not the framework.
- **Managed observability SaaS** — Langfuse cloud has a free tier, but A2-lightweight needs no
  new vendor. Revisit if self-hosting becomes a chore.
- **Cloud-native scaling (Lambda/Step Functions)** — premature for a free-tier prototype
  (unchanged from v1's verdict).
