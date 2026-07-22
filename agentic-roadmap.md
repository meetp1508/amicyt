# Agentic Upgrade Roadmap

> Turning the external-AI feedback in [`response-ai.md`](response-ai.md) into a grounded,
> prioritized plan for **this** repo. Read [`CLAUDE.md`](CLAUDE.md) and
> [`master-plan.md`](master-plan.md) first — this doc sits on top of them.
>
> **Optimized for:** *learning agentic patterns* (rank by the pattern each upgrade teaches).
> **Budget:** *free-tier now, billing later* — front-load upgrades that add value with **zero
> extra LLM calls**; defer call-multiplying ones until billing is on.

---

## The 7 characteristics of an agent (what we're building toward)

Both external AIs converged on the same list. This is the yardstick for every item below.

| # | Characteristic | Plain meaning | Where this app is today |
|---|---|---|---|
| 1 | **Goal-driven** | Reacts to *intent*, not just the literal question | ❌ literal Q→A only |
| 2 | **Planning** | Decides sub-tasks *before* acting | ❌ ReAct loop picks tools ad-hoc |
| 3 | **Memory** | Remembers portfolio, risk, past reasoning | ⚠️ last-10-turn transcript only |
| 4 | **Decision-making** | Dynamically chooses which tools it needs | ✅ the tool loop already does this |
| 5 | **Reflection** | Checks its own draft before answering | ❌ none |
| 6 | **Self-correction** | Recovers from a failed/ambiguous tool call | ⚠️ errors fed back, no active retry-with-fix |
| 7 | **Multi-step reasoning** | Chains many steps toward a compound goal | ⚠️ implicit in the loop, not orchestrated |

Today the app is a solid **single-agent ReAct loop** (roughly "Level 2–3" in the ChatGPT
reply's framing). The gaps are **Memory, Planning, and Reflection** — which is exactly where
Phase 0 aims.

---

## Reality check the external AIs missed

Their advice is good but ungrounded. Three constraints shape *what's actually worth doing now*:

1. **Free-tier Gemini quota is tiny.** Per [`CLAUDE.md`](CLAUDE.md), free-tier flash is
   ~20 requests/**day** and each question already costs 2–5 calls. **Every extra LLM pass
   multiplies that.** So multi-agent, per-turn LLM reflection, and debate loops are *deferred*
   — not because they're bad, but because they're unaffordable until billing is on. The clever
   move for now is agentic patterns that cost **zero extra calls** (memory injection,
   code-based verification).
2. **Analysis only — no auto-trading** (SEBI). "Proactive alerts" are fine *as analysis*;
   never frame them as trade instructions.
3. **The "Learning Agent" they recommend is already built.** Loop 2 lives in
   [`prediction_engine/evaluate.py`](prediction_engine/evaluate.py) (`backfill_outcomes`,
   `accuracy_report`) + [`monthly_evaluation.yml`](.github/workflows/monthly_evaluation.yml).
   It's just sparse until real usage accumulates predictions. Don't rebuild it — feed it.

**Key architectural fact that makes this cheap:** auto-function-calling is *deliberately
disabled* in [`orchestrator/model.py`](orchestrator/model.py) (see the comment at
`model.py:59`). **We already own the tool loop.** A planner slots in cleanly *before* the loop
starts (`~model.py:153`) and a reflector slots in *before* the final return (`~model.py:157`).
The seams are already there.

---

## Priority at a glance

| Phase | Item | Pattern taught | Extra LLM calls | Effort |
|---|---|---|---|---|
| **0 — Now** | 1. Portfolio + User-Context memory | Memory | **0** | M |
| **0 — Now** | 2. Code-based reflection / number check | Reflection + Self-correction | **0** | S |
| **0 — Now** | 3. Intent extraction (Loop 1) | Goal-driven | 0–1 | S |
| **1 — Next** | 4. Explicit planner pass | Planning | +1 (gate on billing) | M |
| **1 — Next** | 5. Investment-thesis memory | Memory + multi-step | 0 | M |
| **1 — Next** | 6. Bull/Bear/Moderator debate | Multi-perspective | 0 (single-prompt) → +2 | S→L |
| **2 — Later** | 7. Multi-agent (Quant/Fundamental/Synth) | Multi-agent collaboration | ×2–3 | L |
| **2 — Later** | 8. Proactive monitoring & alerts | Autonomous/background | batched, off-path | L |
| **2 — Later** | 9. Research-report generator (PDF) | Orchestrated synthesis | call-heavy | L |
| **2 — Later** | 10. Market-scanner UI surface | (product polish) | 0 | S |
| **Done** | Learning Agent (Loop 2) | Self-improvement | — | ✅ |

---

## Phase 0 — Now (free-tier-safe, highest leverage)

These three add the most "agentic feel" per rupee, and **none require leaving the free tier.**
Do them in order — each builds a seam the later phases reuse.

### 1. Memory subsystem — Portfolio + User Context ⭐ *(pattern: Memory)*

The single biggest jump from "chatbot" to "agent," and it costs **zero extra LLM calls** —
it's database + prompt injection. Both external AIs rated this ⭐⭐⭐⭐⭐; they're right, and it's
the foundation Phase 1's thesis-memory and Phase 2's alerts personalize on.

- **Status:** absent. No `portfolio`/`holdings`/`watchlist`/`user_context` table exists.
  [`db/schema.sql`](db/schema.sql) has only market-cache + `conversations`/`messages`/`users`.
- **Build:**
  - New tables in [`db/schema.sql`](db/schema.sql), RLS-on + service-role only (mirror the
    `conversations` pattern at `schema.sql:112`, keyed by `user_id = email`):
    - `portfolio` — `user_id, symbol, avg_buy_price, quantity, added_at`.
    - `user_context` — `user_id, risk_tolerance, horizon, goal, notes` (one row per user).
  - CRUD helpers next to [`db/chats.py`](db/chats.py), using the existing service-role client
    `db.client.get_supabase_admin()`.
  - **Injection point:** fetch the signed-in user's portfolio + context in
    [`backend/main.py`](backend/main.py) `ask_endpoint` (`main.py:77`) and pass them into
    `ask_traced(...)` as a new `user_context=` block prepended to the system prompt in
    [`orchestrator/model.py`](orchestrator/model.py). Now "Should I hold Reliance?" auto-knows
    their cost basis, risk, and horizon — no restating.
  - UI: a lightweight Portfolio panel in [`frontend/web/`](frontend/web/) (add/edit holdings).
    Guard behind login (anonymous users stay ephemeral).
- **Why zero extra calls:** the model already runs once per question; we just give it richer
  context in the *same* call.

### 2. Code-based reflection / number-verification pass *(pattern: Reflection + Self-correction)*

The free-tier-smart version of the "Reflector" both AIs described. Instead of a second LLM
call, **verify in code** — this directly enforces the repo's #1 and #2 hard rules
(bands-only; every other number must be real and cited).

- **Status:** absent. The loop returns the model's text verbatim.
- **Build:** after the loop produces its draft (before the return at `~model.py:157`), collect
  every numeric value from the tool results captured during the loop, extract the numbers the
  draft *asserts*, and flag any number that doesn't trace to a tool output (or any forecast
  **percentage**, which is banned outright). On a violation: strip/annotate the unsourced
  figure, or log it for review.
- **LLM cost:** **zero** — pure Python (regex + set membership). An optional LLM-rewrite
  escalation ("rewrite removing the unsourced figure") is the *billing-later* upgrade.
- **Payoff:** teaches the reflection pattern *and* hard-guarantees the property the whole app's
  credibility rests on ("every number is independently checkable").

### 3. Intent extraction — Loop 1 *(pattern: Goal-driven / intent-vs-instruction)*

The seam is already stubbed and waiting.

- **Status:** the `interaction_log.extracted_intent jsonb` column exists
  ([`db/schema.sql:93`](db/schema.sql)) but **nothing populates it**; `tools_called` is already
  tracked in `ask_traced` expressly for this.
- **Build:** extract a small intent object — `{symbols, question_type, tone, horizon,
  cost_basis}` — and persist it via `log_interaction` in [`backend/main.py`](backend/main.py)
  (`main.py:93`). Cheapest path: **fold the extraction into the first model turn** (ask it to
  emit intent alongside its first action) so it's **0 extra calls**; a dedicated tiny
  classifier call is the fallback if that proves unreliable.
- **Payoff:** powers analytics (Loop 1's weekly human-reviewed fixes), sharper clarifying
  questions, and feeds the memory system (detected symbols → suggest adding to portfolio).

---

## Phase 1 — Next (richer patterns, mostly free)

### 4. Explicit planner pass *(pattern: Planning)*

Split the loop into **plan → act**. One call emits a JSON plan of which tools, in what order,
before execution begins.

- **Status:** absent — tool selection is ad-hoc inside the ReAct loop.
- **Build:** insert before the loop (`~model.py:153`). Two variants:
  - **Heuristic planner (free, ship now):** map intent (Phase 0.3) → tool set with plain rules
    (e.g. "valuation question" → fundamentals+price; "outlook" → prediction+news). 0 extra calls.
  - **LLM planner (billing-later):** ask Gemini for the JSON plan. +1 call/question — gate
    behind a `PLANNER_LLM=on` flag so it lights up when billing is enabled.
- **Payoff:** makes reasoning inspectable (you can *show* the plan in the UI) and is the
  textbook Planning pattern.

### 5. Investment-thesis memory *(pattern: Memory + multi-step reasoning)*

The ChatGPT reply's standout idea — "almost no retail AI has this." Depends on Phase 0 portfolio.

- **Status:** absent (needs portfolio first).
- **Build:** extend the portfolio table (or a `theses` child table): store *why bought,
  expected growth, expected risks, valuation, horizon* at add-time. On a later "should I still
  hold X?", the model diffs **original thesis vs today's** price/fundamentals/news and reports
  *what changed*. Reuses the existing tools for "today's situation."
- **LLM cost:** 0 extra — same single call, richer context.

### 6. Bull / Bear / Moderator debate *(pattern: multi-perspective reasoning)*

- **Status:** absent.
- **Build — free version first:** one prompt that instructs the model to argue *both* sides
  then adjudicate (0 extra calls). This alone reduces one-sided answers. The **true multi-agent
  version** (three separate calls) is a Phase 2 / billing-later upgrade that shares
  infrastructure with item 7.

---

## Phase 2 — Later (needs billing and/or background execution)

### 7. Multi-agent orchestration — Quant / Fundamental / Synthesizer *(pattern: multi-agent collaboration)*

The highest architectural-learning payoff, and the biggest quota cost.

- **Status:** absent — one Gemini client, one loop.
- **Build:** a **Quant agent** (`get_price_history`, `get_prediction`, `scan_market`), a
  **Fundamental agent** (`get_fundamentals`, `search_news`), and a **Synthesizer** that
  delegates and merges. Naturally unlocks the "compare the top 3 private banks" scenario.
- **Why deferred:** multiplies calls ×2–3 per question → **unaffordable on free tier.** Turn on
  once billing is enabled. (The disabled-auto-calling design already makes each sub-agent a
  plain function of the shared tool registry, so this is a refactor, not a rewrite.)

### 8. Proactive monitoring & alerts *(pattern: autonomous / background execution)*

- **Status:** infra exists ([`data_pipeline/run_daily.py`](data_pipeline/run_daily.py) +
  [`daily_pipeline.yml`](.github/workflows/daily_pipeline.yml) cron;
  [`run_scan.py`](data_pipeline/run_scan.py) nightly scan), but no per-user alerting.
- **Build:** in the daily cron, loop the symbols in each user's **Phase 0 portfolio**; on a
  bearish MACD cross + negative news, generate an analysis alert. Needs a **notification
  channel** (email is the free choice). Batched/off the interactive path, so quota impact is
  bounded and predictable.
- **Constraint:** phrase as *analysis*, never a trade instruction (SEBI).

### 9. Research-report generator (PDF export) *(orchestrated synthesis)*

- **Status:** absent (no PDF/report code).
- **Build:** an orchestrated multi-tool run (overview, financials, technicals, news, AI
  conclusion) rendered to a downloadable PDF. High wow-factor but call-heavy → billing-later.

### 10. Market-scanner UI surface *(product polish)*

- **Status:** the engine already exists — [`run_scan.py`](data_pipeline/run_scan.py) precomputes
  `market_scan` nightly and `scan_market` reads it. **There is no UI for it.**
- **Build:** a "Today's Top Opportunities" view in [`frontend/web/`](frontend/web/) reading the
  existing tool. Cheap (0 LLM calls), but it's product polish rather than an agentic pattern, so
  it ranks low against the *learn-patterns* goal.

---

## Already done / de-prioritized

- **Learning Agent (Loop 2) — ✅ done.** [`prediction_engine/evaluate.py`](prediction_engine/evaluate.py)
  + monthly workflow. Action item is only "let usage accumulate," not "build."
- **Explainability agent — mostly covered.** The structured answer template in
  `orchestrator/system_prompt.md` (View / Valuation / Technicals / News / Bottom line) plus the
  qualitative bands already deliver reasons + evidence + confidence. Treat as an *enhancement*
  (add an explicit "missing information" line), not a new build.
- **Cloud-native scaling (AWS Lambda / Step Functions) — premature.** Correct long-term
  instinct, wrong time for a free-tier prototype. Revisit only when traffic justifies it.

---

## Suggested first sprint

1. Portfolio + `user_context` tables and CRUD ([`db/schema.sql`](db/schema.sql), new
   `db/portfolio.py`) → inject into the prompt in [`backend/main.py`](backend/main.py) +
   [`orchestrator/model.py`](orchestrator/model.py).
2. Code-based number-verification reflector in [`orchestrator/model.py`](orchestrator/model.py).
3. Populate `extracted_intent` in [`backend/main.py`](backend/main.py).

All three are **free-tier-safe**, reuse seams that already exist, and together move the app from
a reactive chatbot to a **goal-aware, self-checking, remembering** assistant — the three
missing agentic characteristics — before spending a single extra API call.
