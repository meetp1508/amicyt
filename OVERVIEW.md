# Overview — Indian Stock Market AI ("Amicyt")

A chat assistant that **analyses** Indian (NSE/BSE) stocks. It never places trades.
Everything runs on free tiers. `CLAUDE.md` is the working agreement; `master-plan*.md` the history.

---

## 1. What "the model" is

There is no fine-tuned model. The product is:

```
Gemini Flash  +  system prompt  +  12 tools  ⟶  tool-calling loop
```

Gemini supplies language. **The tools supply every fact**, fetched live per symbol and cached in
Supabase. One ML piece exists — an XGBoost/LightGBM ensemble behind `get_prediction` — and it is
the only tool allowed to say anything forward-looking.

---

## 2. Features

- **Ask anything about any listed symbol.** Name, ticker, or BSE code; nothing is pre-loaded.
- **Prediction bands** (5-day / 6-month) with the real indicators behind them — never a % forecast.
- **Fundamentals** (P/E, ROE, ROCE, market cap, book value, dividend yield, revenue/profit).
- **Value screen** — Graham's defensive criteria + Graham Number, pure arithmetic, no new source.
- **News** — Google News RSS headlines with verifiable URLs.
- **Market scan** — nightly ranking of cached symbols, "which stocks look strong?".
- **Sector overview** — index performance, median P/E, movers.
- **Portfolio overview** — P&L, sector exposure, concentration (HHI), diversification reasons.
- **Compare** — 2–5 companies side by side (valuation, quality, momentum, value-screen) in one call.
- **Custom alerts** — set a threshold on a real fact (price, RSI, volume spike, value-screen change,
  portfolio concentration); the nightly monitor fires it into the bell + email. Never on a forecast.
- **Mutual funds** — NAV, category, computed 1y/3y/5y CAGR for any AMFI scheme; funds sit in the
  same portfolio answer as stocks, valued at NAV and kept out of the single-stock concentration.
- **Transparency** — ask "how accurate are you really?" and get the real walk-forward AUC, the five
  rejected inputs, and why bands not percentages; also a static `/methodology` page.
- **Market context** — Nifty 50 level/regime, India VIX with its 1-year percentile.
- **Stateful chat** — multi-turn memory, clarifying questions, saved & auto-titled conversations.
- **Live progress** — SSE checklist ("Checking fundamentals · INFY") while a cold symbol loads.
- **Login optional** — Google OAuth or email+password; anonymous users chat without saving.

---

## 3. Architecture

```
 Browser (frontend/web — Tailwind + vanilla JS)     Streamlit fallback (frontend/app.py)
              │  POST /ask/stream (SSE)                        │ direct call
              ▼                                                ▼
 ┌──────────────────────── backend/main.py (FastAPI) ─────────────────────────┐
 │  auth · session cookie · conversation persistence · interaction_log        │
 └───────────────────────────────┬────────────────────────────────────────────┘
                                 ▼
 ┌──────────── orchestrator/model.py — ask_events() ──────────────────────────┐
 │  planner.py  → sketch a tool plan          (0 LLM calls)                   │
 │  router.py   → decide which tools Gemini may even see  (0 calls, saves 1)  │
 │  memory.py   → condense old turns into one recap turn  (0 calls)           │
 │  ── loop ──  Gemini ⇄ _dispatch() ⇄ tools.py   (≤10 iterations)            │
 │  verify.py   → audit numbers vs tool output, enforce the no-% rule         │
 │  titles.py   → name the saved chat from RESOLVED symbols  (0 calls)        │
 └───────────────────────────────┬────────────────────────────────────────────┘
                                 ▼
 ┌──── orchestrator/tools.py (9 fns) ───┐   ┌── prediction_engine/ ──┐
 │ resolve.py → canonical symbol first  │   │ features → infer       │
 │ data_pipeline/* → live fetch + cache │──▶│ model.pkl (v4, 28 ftr) │
 └──────────────┬───────────────────────┘   └────────────────────────┘
                ▼
        Supabase (Postgres + pgvector)  —  17 tables, cache + user data
                ▲
   GitHub Actions cron → data_pipeline/run_daily.py (refresh cached symbols, keep-alive)
```

### The twelve tools

| Tool | Returns | Source |
|---|---|---|
| `get_quote` | Last price / change | yfinance |
| `get_price_history` | OHLCV candles | yfinance → `price_history` |
| `get_prediction` | Band + indicators + regime + events | `model.pkl` → `predictions` |
| `get_fundamentals` | Ratios, revenue, profit | Screener.in → `fundamentals` |
| `get_value_score` | Graham screen, "passes N of M" | arithmetic on cached fundamentals |
| `search_news` | Headlines + URLs | Google News RSS → `news_items` |
| `scan_market` | Ranked strong/weak list | nightly `market_scan` |
| `get_sector_overview` | Sector index, median P/E, movers | `sectors.py` |
| `get_portfolio_overview` | **No arguments** — the signed-in user's book | `portfolio` + cached closes |
| `compare_symbols` | 2–5 companies side by side, **facts only** (no band) | reuses the per-symbol fetchers, batched |
| `get_methodology` | **No arguments** — the real accuracy, limits, rejected inputs | `orchestrator/methodology.py` (no I/O) |
| `get_fund_overview` | A mutual fund's NAV, category, 1y/3y/5y CAGR + screen — **facts only** | AMFI index + mfapi.in → `fund_details` |

`get_portfolio_overview` taking no arguments is a **security boundary**: identity is injected
server-side from the signed session; any model-supplied `user_id` is dropped. `compare_symbols`
resolves every name before fetching anything and refuses the whole call if one is ambiguous or
retired — the multi-symbol form of "never answer about the wrong company".

---

## 4. How one question flows

1. **Plan + route** (no LLM cost) — greeting? then expose zero tools and answer in one call.
2. **Resolve** — every symbol argument goes through `resolve.py` before any fetch: name → ticker,
   renames, BSE-only codes, retired tickers, ambiguous families (it *asks* instead of guessing).
3. **Fetch** — cache first (freshness: prices daily, news 12h, fundamentals 7d), else live, then cache.
4. **Loop** — Gemini reads the tool result and either calls another tool or writes the answer.
5. **Verify** — `verify.py` re-checks every number against the tool payloads and strips any
   forecast percentage before the answer leaves the process. The same payloads ride back to the
   UI as an optional "show your work" expander (never persisted — they can hold personal data).
6. **Persist** — answer, tools called, latency/tokens → `interaction_log`; chat saved and titled.

---

## 5. Non-negotiable rules

1. **Bands, never a forecast %.** The calibrated probability is stored, never shown.
2. **Every other number is a real, checkable fact** — always cite it.
3. **No manufactured lean.** Inside the even-chance band `direction` is `null`; the View is
   carried by valuation/quality/momentum/news, not by a hedge word.
4. **Fetch-live-then-cache per symbol** — never bulk-load a universe.
5. **Answering about the wrong company is worse than "I don't know."** Names are never resolved
   from the model's memory; `company_name` is stamped on every per-symbol payload.
6. **Honest accuracy** — walk-forward AUC ≈ 0.516. Sustained 80% would be a lookahead bug.
7. **Analysis only** — no auto-placed trades.

Five candidate model inputs were measured and **rejected** (sector-relative momentum,
candlestick patterns, India VIX, per-regime calibration, volume). They ship as display-only
facts. A written-down negative result is a deliverable.

A separate **volatility** target (v6 §5) was measured against a pre-registered bar and **not
shipped**: the model ranks turbulent-vs-calm days far better than a naive baseline (walk-forward
AUC ~0.65 at 5d, ~0.74 at 6m — well above the direction model), but 6m **calibration** failed the
bar, so no live volatility band ships. Shipping the clean-passing 5d horizon alone would be a
goalpost-move; a fresh 5d-scoped, multi-seed-confirmed re-test is the documented next step.

---

## 6. Stack

Gemini Flash · yfinance · Screener.in · Google News RSS · Supabase (Postgres + pgvector) ·
pandas-ta + XGBoost/LightGBM · FastAPI on Render · GitHub Actions cron · Tailwind + vanilla JS.

Config lives in `.env` (`GEMINI_API_KEY`, `GEMINI_MODEL`, `SUPABASE_*`). The free Gemini tier is
~20 requests/**day** per model and a question costs 2–5 — use `gemini-2.5-flash-lite` for dev.

---

## 7. Repo map

| Path | Role |
|---|---|
| `orchestrator/` | the model: prompt, tool loop, planner, router, verify, memory, titles |
| `data_pipeline/` | fetch + cache: prices, news, fundamentals, funds, events, sectors, resolve, scan |
| `prediction_engine/` | features, train, infer, ensemble, regime, calibration, volatility, evaluate, `model.pkl` |
| `backend/` | FastAPI app, auth, starter suggestions |
| `frontend/` | `web/` primary UI; `app.py` Streamlit fallback |
| `db/` | schema, shared client, chats, users, portfolio, alerts, alert_rules |
| `tests/` | regression suite — each file guards a specific past bug (`BUGS.md`) |

**Three DB invariants:** PostgREST silently caps reads at 1000 rows (use `select_all()`);
personal tables are RLS-denied to the public key (use `get_supabase_admin()`); `instruments`
holds indices too (use `is_stock()` — an allowlist, never a denylist).

---

## 8. Running it

```bash
uvicorn backend.main:app --reload     # full app at http://localhost:8000
python -m orchestrator.model          # terminal REPL
pytest                                # regression suite (~40s) — must stay green
NO_NET=1 pytest                       # offline only
RUN_LLM=1 pytest -m llm               # real Gemini, costs ~5 of ~20 daily free calls
```
