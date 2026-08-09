# CLAUDE.md — Indian Stock Market AI (Free Stage)

> Working agreement + architecture for this repo. Distilled from `master-plan.md`.
> Read this first every session. When in doubt, `master-plan.md` is the source of truth.

## What this project is

An Indian stock-market **analysis** assistant (no auto-trading). The "model" is **not
Gemini alone** — it is:

```
Gemini Flash  +  a system prompt  +  four tools  ⟶  wired in a tool-calling loop
```

Gemini's weights never change. What makes it *ours* is the four tools and the real
data they return. Everything else (database, pipelines, prediction engine) exists
only to make those tools return real answers instead of dummy ones.

Data is fetched **live per-symbol on demand**, then **cached in Supabase** so the same
symbol is fast next time. Any NSE-listed symbol is answerable — we never bulk-load a
fixed universe (that's what keeps it free).

**Symbol resolution (`data_pipeline/resolve.py`):** every tool runs its input through
`resolve_symbol()` first, which maps a company **name** → canonical symbol via Screener's
free search API — handling plain names ("Tata Steel"→TATASTEEL), renames ("Zomato"→ETERNAL),
and **BSE-only** stocks ("ARC Finance"→`540135`, its BSE code, which price/`.BO` + Screener
both accept). Cached instruments fast-path (**only if the row actually holds candles** — a retired ticker
leaves a data-less instrument row behind, and trusting it let a dead symbol skip resolution
entirely); any failure falls back to the normalized input. The system prompt also tells the LLM
to resolve well-known names itself and to retry a tool with the **full company name** if a ticker
guess returns "no data".

**Corporate actions are the hard part of resolution.** Screener's search is a substring match
over live *and* dead listings, so a naive `results[0]` fails three ways — each now guarded:

| Failure | Example | Guard |
|---|---|---|
| **Wrong company** (fuzzy noise) | `LTI` → *Mu-**lti** Commodity Exchange* (MCX), which has live data — we'd have answered confidently about the wrong stock | `_accept()`: the hit must be *lexically anchored* on the query, or a near-typo, or the company page must name-drop the query (`_page_mentions` — ETERNAL's page says "Zomato", MCX's never says "LTI"). Otherwise reject → honest "no data". |
| **Ghost page** (merged away) | `MINDTREE` → Screener still serves *"Mindtree Ltd(Merged)"*; the ticker is dead on yfinance | `_dead_marker()` reads Screener's own tombstone in the NAME → tools report it as retired (successor unknown). |
| **Ambiguous family** (demerger) | `Vedanta` → VEDL / VAML / VEDPOWER / VOGL / VISL, and Screener ranks **VAML first**, not the parent | `ambiguous_matches()` returns the candidates and the tools **refuse to fetch** → the model asks which. An exact ticker (`VEDL`) never asks. |
| **Guessed before any tool ran** (listed after the LLM's cutoff) | *"How sbi funds will perform this week?"* → the model recalled "SBI"→SBIN and answered in full detail about **State Bank of India**. SBIFUNDS listed 21 Jul 2026, two days earlier — `resolve.py` resolves it fine, but never saw the string | The prompt no longer says "resolve well-known names yourself": user words go to the tool **verbatim**. Plus `company_name` on every per-symbol payload (`model._dispatch`), which the model must check and state. |

`_is_stock()` drops non-companies from those lists (issuer ETFs, the defunct `-DVR` class,
"Partly Paid Up" lines) — they're noise, and they made unambiguous names look ambiguous.
**Answering about the wrong company is the worst outcome there is — worse than "I don't know".**

**The fourth row is the one that generalises: every guard in `resolve.py` only sees text a tool
RECEIVES.** A ticker the LLM substituted from memory bypasses all of them, and the "retry with the
full company name on no-data" fallback can't help either — it needs a *failure* to fire, and a
wrong-but-real ticker returns a perfectly healthy payload. So the request path never resolves
names from the model's priors, and `company_name` is stamped on every per-symbol result: it is the
only field that differs when everything *succeeds* and the company is still wrong. `company_name`
reads **cache only, never the network** (`data_pipeline/backfill_names.py` + `ingest_symbol` fill
`instruments.name` out of band) — resolving it inline rate-limits Screener, and the first thing
that breaks is the unrelated *price-repair* fetch sharing that host. The same rule covers the
model's *second* wrong answer that day: told SBIN was wrong, it declared SBI Funds a mutual fund
outside its coverage. An AMC is a listed company; a scope limit invented from memory is the same
bug as a guessed ticker, only quieter. Never assert something isn't listed without a tool saying so.

**Retired tickers (`_RETIRED` in `resolve.py`).** A rename/demerger can delete a ticker outright:
post-demerger **TATAMOTORS** trades nowhere — yfinance 404s `.NS` *and* `.BO`, and Screener's
search for the dead string returns `[]`, so live resolution cannot save it and all four tools
dead-ended on "no data". `_RETIRED` maps those few dead strings to their successors: **one**
successor resolves silently (never needed — Screener still handles ZOMATO→ETERNAL), **several**
(a demerger) are returned by `retired_ticker()` and surfaced by the tools as
`{error, reason, successors}` *instead of fetching*, so the model states the ticker is dead and
asks which entity. Keep the map SMALL — it's only for corporate actions live search can't resolve.
Current entry: `TATAMOTORS → TMPV` (passenger vehicles, incl. JLR) / `TMCV` (commercial vehicles).

**Answer style:** the system prompt makes the model an *analyst* — it interprets every figure
(valuation vs history/sector, ROE/ROCE quality, momentum) and synthesises a reasoned lean,
not just a data dump. It may weigh buy/sell both ways and give an honest lean, but never a
definitive instruction, and must not assert specific events/dates/corporate-actions unless
they came from `search_news`.

**Stateful chat + clarifying questions:** `ask(user_input, history=...)` /
`ask_traced(..., history=...)` take prior turns (`[{role, content}]`, capped at
`MAX_HISTORY_TURNS`) so the model has memory. The prompt tells it to ask ONE short clarifying
question first — without calling tools — when the company is ambiguous (e.g. "Adani" → 7 listed
entities) or the intent is unclear ("what should I do with my N shares?": sell/hold/add?
horizon? buy price?), then answer using the reply. The Streamlit UI passes
`st.session_state.history[:-1]`; the REPL keeps its own history list.

## The four tools

| Tool | Returns | Backed by | Cache table |
|---|---|---|---|
| `get_price_history(symbol)` | Recent OHLCV candles | `openchart` (live) | `price_history` |
| `get_prediction(symbol, horizon)` | A **qualitative band** + the real indicator values behind it (RSI, MAs, MACD state) | XGBoost model per horizon | `predictions` |
| `search_news(symbol)` | Recent headlines | Free RSS / NewsAPI free tier | `news_items` |
| `get_fundamentals(symbol)` | P/E, ROE, revenue, etc. | Screener.in (live) | `fundamentals` |
| `get_value_score(symbol)` | Graham Number + pass/fail on each **defensive** criterion, a "passes N of M" score | Pure arithmetic on `fundamentals` + `fundamentals_annual` (no new data source) | — |
| `get_portfolio_overview()` | The signed-in user's WHOLE book: P&L, sector exposure, concentration (HHI), **diversification reasons** | `portfolio` table + cached closes | — |
| `compare_symbols(symbols, aspects=None)` | 2–5 companies side by side (valuation, quality, momentum, value-screen), **facts only — no band** | Batches the per-symbol fetchers into ONE call | — |
| `get_methodology()` | The REAL walk-forward AUC, the five rejected inputs, why bands not %, what it can't do | `orchestrator/methodology.py` — no network, no DB, no inference | — |
| `get_fund_overview(scheme)` | A mutual fund's NAV, category, 1y/3y/5y CAGR + a modest screen; **facts only — no forecast** | AMFI NAV index + mfapi.in → `fund_details` (+ NAV in `price_history`) | `fund_details` |
| `suggest_funds(category=None, horizon=None, basis=None)` | REAL funds ranked by **past return** — the tool that lets the assistant NAME funds. **Default `basis='returns'`**: rank a curated universe (`data_pipeline/fund_universe.py`, exact AMFI Direct-Growth codes) by past return over any `horizon` ('5y' default, '10y', 'since inception'), within a `category` or **across all** — neutral, NO portfolio framing. `basis='portfolio'`: pick funds that diversify the signed-in user's book. **Facts only — no band, no buy-list** | Same cache-first `resolve_fund` + `ingest_fund` path as `get_fund_overview` — no new data source | `fund_details` |

(Plus `get_quote`, `scan_market`, `get_sector_overview` — **thirteen** in all; the five above are the core.)

**`suggest_funds` is the tool that lets the assistant NAME funds (BUGS M14/M15).** `get_fund_overview`
looks up a fund the user already names; nothing could *enumerate* funds, and the model must never
invent scheme names, so "suggest a mutual fund" / "which funds returned the most?" dead-ended in a
list of sectors. It enumerates a small CURATED list of real, established schemes — pinned to exact
AMFI **codes** (a code resolves directly; the NAMES resolve ambiguously — "UTI Nifty 50 Index" ties
with the different "UTI Nifty Next 50 Index" and the resolver correctly refuses it). The **default is
a NEUTRAL returns ranking** (M15): a bare "highest-return funds" question must NOT be answered with
portfolio-diversification picks — that answered a different question — so portfolio-tailoring is the
explicit `basis='portfolio'` and the returns payload instead carries a `portfolio_offer` to relay as
a follow-up. It is **user-scoped** (portfolio read only in `basis='portfolio'`; identity injected
server-side, never model-supplied). Every honesty guard applies: past return is not a forecast, it's
a **curated set not the whole market**, the expense ratio is unknown, figures are Direct-Growth.

**Returns over ANY span (BUGS M15).** `get_fund_overview` and `suggest_funds` compute a CAGR for any
`horizon` ('10y', 'since inception') or `start`..`end` date range on demand from the cached NAV
series (`tools._fund_return`, two point reads — never a >1000-row full-series load), auto-deepening
the cache once if a fund was stored under the old 6-year window. `ingest_funds.HISTORY_CAP_DAYS` is
~20y so the depth is there; honest `available:false` when a fund is too young for the span.
**"Once" is now enforced, and it wasn't (BUGS H11).** A cached window that starts after the target has
two indistinguishable causes and only one is fixable by fetching: the old 6y cap (re-fetch helps) or
*the fund being younger than the horizon* (re-fetch returns byte-identical data). The condition
couldn't tell them apart, so every fund younger than the asked-for span re-pulled its whole ~20y NAV
history on **every call, forever** — 11–18s each, measured — to re-learn what it already knew.
`_should_deepen` now refuses when this process already deepened that fund, when the cached span
already equals the current cap, or when the `fund_details` row is fresh (written under the current
cap, so its short window is the fund's whole life). The rule generalises: **before paying for a
fetch, ask whether the fetch could possibly change the answer.**

**Ranking `suggest_funds` costs are bounded, not the candidate pool (BUGS H10).** A cross-category
rank prices all ~51 curated funds, and it must — truncating to `limit` first returns "the first five
in file order", i.e. a *wrong* answer rather than a slow one. So the pool stays whole and the cost is
capped instead: the per-fund work is I/O so it runs on a small thread pool, the "which of these are
cached?" probe is ONE batched `in_()` query, and only funds with **no cached NAV at all** may spend
the per-call live-fetch budget (`MAX_COLD_FUND_FETCHES`). A merely *stale* fund is priced from cache —
a day-old NAV cannot move a 7-year CAGR, and dropping it would silently shrink the pool. Whatever
couldn't be priced is reported in `coverage`/`coverage_note` and the prompt must relay it: a partial
ranking has to say it's partial, the same rule `scan_market`'s `events_note` follows. 19min+ → ~8s
warm. `category` also accepts a **breadth** — `resolve_scope` maps "equity" to the six pure-equity
categories and "all" to everything, because "top 5 funds from equity" used to be refused as an
unknown category while the error listed six equity categories back (BUGS M16).

`get_prediction` is the only ML piece and the only tool allowed to make a
forward-looking claim. The others return facts only.

**`get_value_score` is Graham's defensive screen (`value-investing.md` → `value-investing-notes.md`),
a FACT tool, never a model input.** Pure arithmetic (`data_pipeline/value_score.py`) over figures
`ingest_fundamentals` already scrapes off the SAME Screener page — the Graham Number
(`√(22.5·EPS·BVPS)`, an implied **ceiling**, never a target) and five defensive criteria. **The
guards are the feature**, because each is a way it could return a confident wrong answer: a
loss-maker has NO Graham Number (√ of a negative), a negative 3-yr-avg EPS must not "pass" the ≤15
cheapness test (negative ≤ 15), negative equity must not "pass" the debt test, a missing input goes
to `not_evaluated` and is NEVER counted as a pass, and a record claim never outruns the ~12 years on
the page. **Two Tier-2 items were measured and dropped, not forgotten:** NCAV and Graham's
current-ratio test need a current/non-current split the free Screener balance sheet does not publish
(its `Total Liabilities` row is the balance-sheet TOTAL, = Total Assets, incl. equity — a naive NCAV
off it is nonsense). So `current_ratio` is **always** reported un-evaluated, `debt/equity ≤ 0.5`
stands in for it (marked *inapplicable* for `Bank`/`PSU Bank`/`Private Bank`/`Financials` — leverage
is their model), and the schema gained **no** dead current-asset columns. Graham's bar is austere and
most quality compounders fail it on P/B — failing is information, not a sell signal, and the payload +
prompt both say so.

**`get_portfolio_overview` takes NO arguments, and that is a security boundary, not an oversight.**
Its `FunctionDeclaration` has zero properties; the user's identity is injected server-side by
`model._dispatch()` from the signed session (`USER_SCOPED_TOOLS`), and any model-supplied `user_id`
in the args is *dropped*. If Gemini could pass one, then "show me alice@example.com's portfolio" —
typed by a user, or smuggled in via a prompt injection inside a news headline the model just read —
would read straight out of an RLS-protected table. Never give a user-scoped tool a model-supplied
identity.

**Risk tolerance and horizon are PER HOLDING; the account row is only a DEFAULT (BUGS M22).** They
used to live only in `user_context`, one pair per user, so the memory block told the model "horizon
long-term (5y+)" while it looked at a position bought as a two-week swing trade — and nothing was
broken: every function did what it was written to do and every test passed. The defect was the
**data model**, which is why the suite was green and always would have been (a suite can only catch a
wrong answer to the question it was given). `portfolio.risk_tolerance` / `portfolio.horizon` now carry
each position's own answer, NULL = "use my default", and `build_memory_block` emits **one line per
holding** — the pair has to have an unambiguous owner, which a semicolon-joined single line cannot
give it. `get_portfolio_overview` carries both **per row** plus a `preferences_note`, since reviewing
a mixed book on one horizon is the same error at book level, and an *absent* field means "their
default", never "long-term". Values pass `db.portfolio.clean_pref`, a vocabulary whitelist, because
these strings go **verbatim into the system prompt**: three spellings of "high" are three risk
tolerances, and free text there is an injection surface. Same WYSIWYG rule as `thesis` — `None`
leaves the stored value alone (a quantity edit must not wipe a horizon), `""` clears it back to the
default. Un-migrated DB degrades (`db/migrate_holding_prefs.py`), it never 400s the panel.

## Hard rules — never break these

1. **Bands, never a forecast percentage.** `get_prediction` computes a calibrated
   probability *internally*, then maps it to a band and shows **only the band**:

   | Calibrated probability (internal only) | Band shown |
   |---|---|
   | ~90%+ | Very likely |
   | ~65–90% | Likely |
   | ~35–65% | Roughly an even chance |
   | ~10–35% | Unlikely |
   | <~10% | Very unlikely |

   `raw_score` and `calibrated_probability` are stored but **never surfaced to the user**.

2. **Everything else is a current fact — always show the real number.** RSI, moving
   averages, MACD state, P/E, ROE, revenue growth are facts computed from real data,
   not forecasts. Cite them directly so the user can verify every figure. The *only*
   deliberately soft thing is the forward-looking band.

3. **Tone changes *how* something is said, never *what* the numbers say.** Never soften
   an accurate warning because the user sounds anxious.

4. **No fine-tuning.** Not needed and not on Gemini's free tier. The system prompt +
   tools are the whole model.

5. **Analysis only — no auto-placed trades** (so SEBI algo-trading rules don't apply yet).

6. **Fetch-live-then-cache per symbol.** Never bulk-load thousands of symbols nobody asked
   about. First question about a new symbol is slower (live fetch); every one after is fast (cache).

7. **Honest accuracy.** Expect high-50s–mid-60s% on the best 6-month calls, not 80%+.
   Sustained 80%+ on 6-month single-stock direction is a **lookahead-bias bug to hunt**,
   not a result to trust. Most real answers land in "Roughly an even chance" — that's honest.

## What a good final answer looks like

> **View:** The model sees roughly an even chance either way over the next 6 months — it has no
> directional read here. On the facts, the setup is mildly constructive: oversold, above both MAs,
> and cheap against its own history.
> **Technical snapshot:** price ₹2,934, RSI(14) 28.4 (oversold), above 50-day (₹2,870) and 200-day (₹2,790) MAs, bullish MACD crossover 3 days ago. India VIX 12.3 (53rd percentile of the past year — a normal tape).
> **Fundamental snapshot:** P/E 22.4 vs 5-yr avg 26.1, ROE 9.8%, revenue +6.2% YoY.
> **Recent news:** [2–3 real headlines from `search_news`]
> **Bottom line:** technicals mildly positive, fundamentals reasonable value — no guarantees.

Every number is real and independently checkable. The band is the only soft part.

**Note what the View does NOT say: "leaning slightly positive".** It used to. Inside the
even-chance band `get_prediction` now returns `direction: null`, and the prompt forbids
manufacturing a lean from it — because we measured what that lean was worth. Segmented by market
regime (v4 "Accuracy 4"), the 6-month model's directional calls in a **rising** market were right
**41% of the time — worse than a coin flip** — while it went on saying "up"; in a falling market it
was right 71% of the time. Pooled, the two errors cancel and calibration looks fine, which is
exactly how a broken thing hides. A hedge word ("slightly") does not make an unfounded claim
honest. The band may say "I don't know" — the analysis still can't. So the View is now carried by
facts the system actually knows (valuation, quality, growth, momentum, news), and the band is
reported as the non-answer it is.

## Repo map

```
data_pipeline/     ingest_prices.py · ingest_news.py · ingest_fundamentals.py (also parses the
                   ~12-year P&L series + balance sheet for the value screen) · value_score.py
                   (Graham's defensive screen — pure arithmetic, backs get_value_score) ·
                   ingest_events.py · market_indices.py (Nifty 50 + India VIX registry) · sectors.py
                   · resolve_fund.py + ingest_funds.py (mutual funds — AMFI/mfapi, v6 §4)
prediction_engine/ features.py · train.py · infer.py · regime.py · calibration.py (the rejected
                   per-regime-calibration candidate + its ECE/Brier harness) · volatility.py (the
                   rejected v6 §5 volatility target + its pre-registered-bar harness) · model.pkl
orchestrator/      tools.py (the 11 fns) · model.py (system prompt + loop = "the model")
                   · methodology.py (the honest numbers, backs get_methodology — no I/O; v6 §1)
                   · memory.py (condenses a long chat — zero LLM calls)
                   · titles.py (names a saved chat — zero LLM calls; see below)
backend/           main.py  (FastAPI: serves the Tailwind UI + /ask /feedback /ticker
                   /symbols/search)
frontend/          web/ (Tailwind + JS "Amicyt" UI — primary) · app.py (Streamlit fallback)
                   · ui.py (Amicyt CSS theme for the Streamlit fallback)
                   · web/assets/ (brand: mark, lockup, favicon — cut from the master Amicyt.png
                     at the repo root; each ships a light-tinted *-dark twin because the artwork
                     is near-black navy and vanishes on the dark theme)
db/                schema.sql · client.py (shared Supabase client) · alerts.py (the notification
                   FEED) · alert_rules.py (user-AUTHORED conditions the monitor evaluates; v6 §3)
tests/             regression suite (see below)
BUGS.md            the bug LEDGER — every defect found, open and fixed, and what guards each one.
                   Append on discovery, update in place on fix. See "The bug ledger" below.
.github/workflows/ daily_pipeline.yml (refresh cached symbols + ping Supabase)
```

## Tests — run these after any change

```bash
pytest                       # offline + real-Supabase.       ~40s.  MUST stay green.
RUN_LLM=1 pytest -m llm      # real Gemini end-to-end. Costs ~5 of the ~20 free calls/DAY.
NO_NET=1 pytest              # offline only (no yfinance/Screener)
```

`tests/test_golden_predictions.py` is the important one: it freezes all 28 model features and both
bands for 8 symbols against **pinned input frames** (`tests/fixtures/`). Any change to
`features.py` / `infer.py` that moves a single feature value fails it. That is deliberate — if you
*intend* a feature change, regenerate with `python tests/_capture_goldens.py` and say so in the
commit; never "fix" the test by loosening it.

The other suites map 1:1 onto the findings in `BUGS.md` (security, model path, tool routing, ops/UI),
so a regression there tells you exactly which bug came back. The v4 suites guard the *rules* rather
than any one bug: `test_ablation_bar.py` (a model change ships only on a cross-fold win, and the
shipped model is exactly what the measurements justified: 28 features, ensemble at 6m only), `test_data_sufficiency.py` (a too-new stock
never gets a band), `test_portfolio_overview.py` (the P&L maths, and that Gemini cannot ask for
another user's portfolio), `test_symbol_search.py` (the picker never offers a dead listing, a
non-company, or a fund where a rule can't fire; a weak match is ranked last but not dropped; and
the per-keystroke Screener budget is a real ceiling), `test_holding_preferences.py` (risk/horizon
are per HOLDING — one
position's horizon never leaks onto another, an unset one is never *given* one, and the account row
reads as a default), `test_market_context.py` (an index is never mistaken for a stock),
`test_corporate_events.py` (and that the earnings rule binds the alert monitor + `scan_market`, not
just `get_prediction` — a rule enforced in one of three places is a coincidence, not a rule),
`test_regime_calibration.py` (per-regime calibration stays UNSHIPPED until a fresh cross-fold win,
every regime-lookup failure falls back to pooled, and a regime slice is judged on distinct
**sessions** not rows), `test_value_score.py` (Graham's screen — one test per way it could return a
confident WRONG answer: √(negative) → null not a number, a negative 3-yr-avg EPS never "passes"
cheapness, a missing input is never a silent pass, `current_ratio` is always un-evaluated, a bank's
debt test is *inapplicable* not failed, a claim never outruns its years — plus the tool wrapper's
DB assembly and honest degradation on an un-migrated DB), `test_memory.py`, `test_regime.py`,
`test_chat_titles.py` (a chat is never titled after a company the user didn't ask about).

**Four invariants worth knowing before you touch the DB layer:**
- Supabase caps every PostgREST response at **1000 rows, silently**. Use `db.client.select_all()`
  for any read that can grow (price series, instruments, predictions) — a bare `.execute()` will
  quietly truncate and the ascending reads will hand you the *oldest* rows.
- Personal tables (`conversations`, `messages`, `portfolio`, `user_context`, `alerts`,
  `alert_rules`, `users`, `interaction_log`) have **RLS on with no policies**, so the publishable
  key is denied. Reach them only through `db.client.get_supabase_admin()`.
- **`instruments` holds indices as well as stocks** (`instrument_type` = `stock` | `sector_index` |
  `market_index`). To enumerate tradable companies use **`db.client.is_stock(row)`** — an allowlist.
  Every caller used to ask `!= 'sector_index'`, a denylist, and the day v4 added market indices that
  silently reclassified **Nifty 50 and India VIX as stocks**: the nightly scan would have offered
  *India VIX* in answer to "which stocks look strong right now?". Ask what a row **is**, never what
  it isn't. (Same lesson as BUGS M1, where a denylist over capitalised words minted a ticker called
  "BUY". It keeps recurring because a denylist is always one new case from being wrong.)
- **Both Supabase clients get our own httpx session** (`db.client._client_options`), because
  postgrest-py's stock one is HTTP/2 and retries only on a 503/520 *response* — never on a transport
  failure. A pooled connection closed by Supabase's edge therefore came out of `.execute()` as
  `httpx.RemoteProtocolError: Server disconnected`: a **500 on GET /alerts**, and, once the fund
  ranking went concurrent, silently dropped `fund_details` upserts that left funds displaying their
  placeholder names (BUGS M17). Ours is HTTP/1.1 with a short `keepalive_expiry` (we discard an idle
  socket before the edge does) plus a bounded retry whose policy is deliberately narrow:
  `is_safe_to_retry` repeats GET/HEAD freely, and any other method **only** on `ConnectError` — a
  POST that died after being sent may already have landed, and duplicating an `interaction_log`
  insert is worse than surfacing the error. Add new clients through `_client_options()`, not
  `create_client(url, key)`.

## The bug ledger — `BUGS.md`

**RULE: every defect found in this repo gets an entry in `BUGS.md` the moment it is found, and that
same entry is updated in place when it is fixed. No exceptions, in either direction.**

- **On finding one** — during a QA pass, while building a feature, or while chasing something else —
  write the entry **before** fixing it, and whether or not it will be fixed today. A bug you
  discovered and silently repaired is a bug the next person cannot learn from; a bug you discovered
  and left unwritten is one that will be re-found from scratch. If a change is blocked or
  out of scope, the entry *is* the deliverable.
- **On fixing one** — update the existing entry (⬜ → ✅) with what changed and which test now
  guards it. Never delete an entry and never reuse an id: a bug that came back is worth more than
  a bug that was erased, and round 2's **H9** is round 1's **M4** in a new file, which is only
  visible because M4 was still there to compare against.
- **Entry shape** (match the surrounding house style): **Where** (`file:line`), **Was** (the
  mechanism, not the symptom), **Impact** (who sees what, with the real reproduction output pasted
  in — every finding must be reproduced by running the code, never inferred from reading it),
  **Fix direction**, **Guard to add**.
- **IDs are unique across the whole file and never reused.** Severity is in the id — `C`ritical /
  `H`igh / `M`edium / `L`ow — and a new finding continues the series (round 1 used C1–C5, H1–H4,
  M1–M6, L1–L9, N1; round 2 starts at C6, H5, M7, L10).
- **"Checked, no defect found" is also a deliverable.** Record what you audited and cleared, so the
  next pass knows where not to spend its time — and so a later bug in that area is visibly a *gap in
  the check*, not a gap in the effort.
- Keep the top-of-file **Status** table honest: rounds, counts, open vs fixed, and the current
  `pytest` result. A finding that is green under the suite must say so — that means the suite has a
  hole, and the hole is the more useful fact.

## Build order (one tool at a time)

Build the model with **zero tools first**, then add one tool at a time. It's a working
(if limited) model from day one.

- **Step 0 — Bare orchestrator (DONE):** Gemini chat loop, zero tools.
- **Step 1 — `get_price_history` (DONE):** yfinance on-demand → Supabase `price_history` cache.
- **Step 2 — `get_prediction` (DONE):** `features.py` (20 normalized/self-relative features:
  momentum ladder 20/60/120d, RSI, MA ratios, MACD, Bollinger %B, ADX, vol, volume, 52w
  distance, **+ market-relative** excess-returns-vs-Nifty and market regime).
  `train.py` fetches ~Nifty 200 history + `^NSEI` via yfinance into a LOCAL parquet (never
  Supabase), strict time-ordered train/calibration/test split, one calibrated XGBoost per
  horizon (`5d`, `6m`), reliability-diagram PNG + text calibration table. `infer.py` returns
  band + real indicator snapshot; internal calibrated probability persists to `predictions`
  but is never surfaced. Predicts for ANY NSE symbol (normalized features generalize beyond
  the training universe). **Current model `nifty500-v4`:** 28 features (v2 set + short
  momentum, 12-1 momentum, MA/RSI slopes, vol regime, 3-month drawdown, regime interaction),
  trained on ~Nifty 500 (480 usable symbols, 876K rows) with **walk-forward CV**.
  **The 6m horizon is an ENSEMBLE** (XGBoost + LightGBM + logistic regression, averaged, then
  calibrated ONCE on the averaged score — `prediction_engine/ensemble.py`); **5d stays a single
  XGBoost**. That split is measured, not stylistic: walk-forward, the ensemble beat the lone
  XGBoost in **3 of 4 folds at 6m (+0.0155, 0.5165→0.5320)** but only 2 of 4 at 5d (+0.0001 — a
  coin flip). `model.pkl` has always held one model per horizon, so mixing them costs nothing.
  Honest numbers: 6m single-split AUC 0.578 / 5d 0.517, but **walk-forward AUC is ~0.516/0.514** —
  the single-split is the lucky window, so the robust edge is modest (barely above chance),
  exactly as the plan warns. Ceiling is low because this is technical-only ABSOLUTE direction;
  bigger gains would need a relative-to-index target or point-in-time fundamentals (not free).
  **⚠️ The bands are LESS trustworthy than the pooled calibration suggests** — see the per-regime
  numbers under v4 below, and the "no manufactured lean" rule they forced.
  The value remains hedged bands + real verifiable indicators. **When changing FEATURE_COLUMNS,
  retrain with `--rebuild`** (train + infer share the feature set + Nifty market frame).
  **Raw-OHLCV cache:** `prediction_engine/data/raw_ohlcv.parquet` holds the fetched candles, so a
  feature change is now a LOCAL recompute (`--rebuild`, ~2 min); only `--refetch` hits yfinance.
  **Ablation harness:** `train.py --ablate` scores candidate feature sets on walk-forward AUC.
  **Measured 2026-07-09 — sector-relative momentum and candlestick patterns were TESTED and
  REJECTED as model inputs** (5d −0.0003 / −0.0005; 6m +0.0030 / −0.0036 — and the lone 6m "win"
  rides on a single fold: the sector features *alone* are worse in all 4 folds, paired p≈0.38).
  Model keeps the 28 baseline features. Both still ship as **display-only facts**
  (`sector_relative`, `indicators.patterns`). Exactly what hard-rule #7 anticipates: the
  technical-only ceiling is low — don't ship a fake win.
  **Candlestick honesty (`prediction_engine/pattern_stats.py`):** a pattern's textbook name is an
  unearned directional claim — measured over ~1.03M sessions, a "bullish engulfing" precedes a
  **below**-average 5-day up-rate (49.63% vs 50.99% baseline) and a "bearish engulfing" a slightly
  above-average one. So `candlestick_patterns()` carries **no `bias` field**; each hit ships its
  measured `up_rate_*_pct` + `edge_*_pp` and the model must cite those, never call a pattern
  "bullish"/"bearish", and never let it sway the View. Only `hammer` shows a non-trivial edge
  (+2.16pp at 6m, and 6m labels overlap so treat that cautiously). Regenerate the stats with
  `python -m prediction_engine.pattern_stats` after changing any pattern predicate.
  **Sector-relative momentum is real but redundant:** sorted into deciles it produces a monotonic
  55.7%→61.4% up-rate gradient (6m), yet `corr` with the outcome (+0.030) is *lower* than the
  `excess_ret_60d` vs-market feature the model already has (+0.045) — informative standalone,
  ~zero marginal value. That's why it's a displayed fact, not a model input.
  **Measured 2026-07-12 — INDIA VIX was TESTED and REJECTED as a model input** (v4 "Accuracy 1").
  Not merely "no better": measurably **worse** at both horizons — 5d −0.0045, 6m −0.0060
  walk-forward AUC, winning only **1 of 4 folds each**. Three candidates have now failed this bar
  (sector-relative, candlesticks, VIX), which is exactly what hard-rule #7 predicts: the
  technical-only ceiling is low, and a weak learner handed a noisy market-wide input mostly learns
  the noise. VIX ships as a **display-only** fact (`volatility_regime`), where its value is real —
  it tells the reader how much weight a technical signal deserves *today*. **A negative result,
  written down, is a deliverable**: it stops the next person spending a week re-discovering it.
  **Measured 2026-07-12 — why `+sector` keeps looking like a winner, settled for good.** On a newer
  dataset the one-shot ablation flips `+sector` to KEEP. A proper re-test (3 seeds × 4 folds, paired
  t-test, and the set **decomposed**) shows it is a mirage:
  sector-relative *momentum alone* is **noise** (5d p=0.50, 6m p=0.46), while the
  `has_sector_index` **flag alone** carries essentially the entire gain (6m +0.0052, p=0.007). That
  flag is a static per-stock binary — "this stock's sector has an NSE index" — i.e. a proxy for
  being a **large, liquid index constituent**. The model was never learning sector strength; it was
  learning *which stocks are big*. That's a selection/period artifact, it tells the user nothing
  checkable, and it would make the model's edge a size bet in a sector costume. **Still dropped —
  now for a proven reason rather than a suspected one.** If a future ablation "discovers" `+sector`
  again, this is why: decompose it before believing it.
- **Step 3 — `search_news` (DONE):** Google News RSS (free, no key, rich Indian sources) by
  company name → embed with `gemini-embedding-001` (768-dim, matches `news_items.embedding`) →
  cache. `news_items` gained `url` (verifiable citations) + `fetched_at` + `unique(instrument_id,
  url)`. Cache-first with a **12h freshness check** (skips re-fetch/re-embed) to stay inside
  free quotas. Embedding is best-effort (NULL on failure — headlines still cache/return);
  stored for future semantic search, not queried yet. Tool returns compact
  {title, source, published_at, url}; "no recent news found" for thin coverage.
- **Step 4 — `get_fundamentals` (DONE):** Screener.in public company page (no login) →
  parse `#top-ratios` (P/E, ROE, ROCE, market cap, book value, dividend yield) + `#profit-loss`
  (latest annual revenue/net profit) → cache. `fundamentals` gained roce, market_cap,
  book_value, dividend_yield, fetched_at. Best-effort (bad field → NULL, never a crash);
  money in **₹ crore**; `period` = latest FY label (e.g. 'Mar 2026'); **7-day freshness**
  (fundamentals move quarterly). Screener-only (no yfinance fallback). Tool returns a compact
  ratios dict; "no fundamentals found" for unlisted symbols.
- **Step 5 — Automate & expose (DONE):** Ships as a **single Streamlit app** (`frontend/app.py`
  calls `orchestrator.model.ask_traced()` directly — one free deploy; bridges `st.secrets`→env
  for Streamlit Cloud). `ask_traced()` returns `{answer, tools_called}`; `ask()` wraps it.
  **Minimal Loop 1:** every Q&A logs to `interaction_log` via `db.client.log_interaction`, and
  👍/👎 in the UI calls `save_feedback`. `data_pipeline/run_daily.py` (GitHub Actions cron)
  refreshes cached-symbol prices + pings Supabase (keep-alive); news/fundamentals stay
  on-demand. **Two UIs:** the **primary** is a lightweight **Tailwind + vanilla-JS** frontend in
  `frontend/web/` (the "Amicyt" design — sidebar, live index ticker, blue/white chat bubbles,
  suggestion chips, light/dark). It surfaces **only real features** (no mock Watchlist/Portfolio/
  Learn pages, no fabricated profile). A **ChatGPT-style login modal** (`backend/auth.py`) offers
  **two** methods: **Google OAuth** (Authlib) and **email + password** (`db/users.py`, PBKDF2-
  SHA256 in an RLS-protected `users` table, service-role only). Both set the same signed session
  cookie and key saved chats by email, so signed-in users (either method) get a resumable
  **Recent** list; anonymous users chat without saving. Login is optional — the modal always
  shows, Google is gated on `GOOGLE_CLIENT_ID`/`_SECRET`, email/password needs the `users` table
  applied. Saved chats reuse the same Supabase `conversations`/`messages` tables (service-role)
  as the Streamlit app. Served by FastAPI `backend/main.py`,
  which answers `/ask` (`{message, history, conversation_id}` — multi-turn + persists for
  signed-in users), `/ask/stream` (same answer, narrated — see **Live progress** below),
  `/feedback`, `/ticker` (live indices via yfinance, 5-min cache),
  `/conversations…` (saved-chat CRUD), `/auth/*`, `/suggestions`, `/symbols/search` (the symbol
  picker — see below), `/health`. **Starter chips**
  (`backend/suggestions.py`) follow the standard chatbot pattern: empty-state only (hidden once a
  chat starts), auto-generated and **stock-market-only by construction** (templated from
  `{symbol} × {market-intent}` + a curated topic pool, no LLM cost), personalised for signed-in
  users from the symbols in their recent chat titles, rotating pool for new/anonymous users. The Streamlit app is the **zero-JS
  fallback**. Tailwind/fonts/markdown load from CDNs (no build step). UI changes are verified by
  driving **Playwright** to screenshot both themes (browsers cached under `~/.cache/ms-playwright`).
  **Deploy:** `model.pkl` is git-tracked (predictions need it shipped);
  `DEPLOY.md` + `.streamlit/secrets.toml.example` hold the exact steps. Cloud deploy is
  user-driven (their GitHub/Streamlit/Render accounts).
- **User sessions + saved chats (DONE):** optional **Google login** (Streamlit native OIDC,
  `st.login`/`st.user`) gives a ChatGPT-style sidebar of saved, resumable conversations
  (new/rename/delete/auto-title), persisted in Supabase `conversations` + `messages` via
  `db/chats.py`. Anonymous users can still chat (ephemeral, not saved). **Two-key security:**
  chat tables have **RLS on (deny anon)**; the app reaches them only through the **service-role**
  client `db.client.get_supabase_admin()` (`SUPABASE_SERVICE_KEY`, server-side only) — the
  publishable key still serves the public cache tables. The frontend keeps the interruption-proof
  pending pattern + multi-turn memory (`ask_traced(history=…)`). Login is optional: the app runs
  anonymously until the Google OAuth client is configured (DEPLOY.md → "Enable Google login").
- **Live progress — "what the analyst is doing" (DONE):** a cold-symbol question takes 10–30s
  (planner + 2–5 Gemini calls + live yfinance/RSS/Screener fetches); three static dots read as
  "hung". `orchestrator/model.py` exposes **`ask_events()`** — the same tool loop as a
  **generator** that `yield`s status events (`plan` → `thinking` → `waiting` → `tool_start` /
  `tool_end` → `verifying`) and `return`s the unchanged
  `{answer, tools_called, audit, plan, trace}` envelope. `ask_traced()` is now a thin
  `_drain(ask_events(…))` wrapper, so **every existing caller is untouched** (same signature,
  same return); `_generate_stream()` / `_generate()` are the same pattern one level down (the
  blocking shim keeps `multi_agent.py` working). No threads, no async — the loop only yields
  *between* blocking calls.
  `backend/main.py` `POST /ask/stream` wraps it in **SSE** (`StreamingResponse`, no new dep;
  `X-Accel-Buffering: no` so Render/nginx don't buffer it), sharing `_ask_prologue`/`_ask_epilogue`
  with `/ask` so auth, persistence and `log_interaction` behave identically. Auth runs **outside**
  the response generator, so a 403 is still a real HTTP status. `frontend/web/app.js` reads the
  frames off `res.body` (`EventSource` can't POST) and renders a **live checklist** — settled steps
  get a ✓, the in-flight one spins ("Checking fundamentals · INFY") — which the answer replaces on
  the terminal `done` frame. Falls back to one-shot `/ask` **only if the stream never started**
  (retrying mid-stream would re-answer and re-persist the turn).
  **Status only — the answer text is never streamed:** `verify.review()` rewrites it post-hoc to
  enforce the forecast-% hard rule, so partial text could contradict the final answer.

### master-plan-v4 (DONE) — honesty, memory, portfolio, market context

- **Session memory.** History was hard-truncated to the last 10 *messages* and the rest silently
  dropped, so 20 turns in, "what about its fundamentals?" no longer knew what "its" meant.
  `orchestrator/memory.py` now **condenses** the dropped turns into one recap turn (stocks
  discussed, what the user said about their own position, stated horizon) which
  `_history_to_contents()` prepends — so `multi_agent.py`'s three call sites inherit it with no
  signature change. **Zero LLM calls**: summarising with Gemini would cost a call per turn against
  a ~20/day quota. Symbols come from an **allowlist** (scan universe ∪ `instruments`), never a
  regex over capitalised words — see the BUGS-M1 lesson above. `interaction_log.session_id` ties a
  session's turns together (conversation uuid when signed in, a client-minted id when anonymous),
  so a Render cold start no longer loses the thread.
- **Chat titles (`orchestrator/titles.py`).** A saved chat used to be titled by truncating the first
  message to 40 chars, so the sidebar read "What should i do to …" four times and said what *none*
  of them were about. A title is a summary — SUBJECT + INTENT ("TATAMOTORS performance",
  "INFY: sell or hold?", "Long-term stock ideas"). **Zero LLM calls**, same maths as memory.py: a
  titling call per new chat is real money against a ~20/day quota, and the domain is narrow enough
  to compose one in code. Titled **twice**: a provisional title when the row is created (it needs
  one), then settled in `_ask_epilogue` once the answer exists — which is the only moment the
  subject is actually known.
  **The subject comes from `trace["symbols"]` — what the tools RESOLVED and fetched** (`_dispatch`
  records each per-symbol tool's canonical `symbol`; scan/portfolio tools return none, which is
  right — a screen is not "about" whichever stock it listed first). Reading the subject out of the
  answer's prose instead is what broke it: asked *"good time to buy hcl tech?"*, the answer wrote
  "HCL Tech" (spaced — no ticker to find) and named **TCS** once as a peer, and the chat came out
  titled **"TCS: buy or wait?"** — a confident answer about the wrong company, the worst outcome
  there is. So prose is now the last resort and only for a symbol the question is **lexically
  anchored** on (the same guard as `resolve.py`'s `_accept()`); an unanchored peer is discarded and
  the chat keeps the user's own words instead. Backfill old chats with
  `python -m db.retitle_chats` (dry run) / `--apply`.
- **Data-sufficiency gate + honest IPO answers.** `MIN_SESSIONS` was 210, but the binding
  constraint is `mom_12_1` (`close.shift(21)/close.shift(252)`), which needs **253** sessions — so
  210-252-session symbols passed the length check and then failed an opaque NaN check. Now gated at
  **260**, and a too-new symbol returns a structured **`status: "insufficient_history"`** with NO
  band (plus `sessions`, `sessions_needed`, and whatever indicators ARE computable) instead of a
  bare error. The prompt tells the model to say so plainly and answer from `get_fundamentals` /
  `search_news`, which need no history. A band on thin data looks exactly as confident as one built
  on ten years of it — that's the whole danger.
- **Market indices in the DB.** Nifty 50 + India VIX are `instruments` rows
  (`instrument_type='market_index'`, `data_pipeline/market_indices.py`), refreshed by the daily
  cron like sector indices. `infer._market_feats()` is now **DB-first** (yfinance only as the
  unseeded fallback): it used to hit yfinance live every session, so one blip took down *every*
  band, scan and sector view. `get_prediction` finally **shows** `market_relative` (the
  `excess_ret_*` features have been model inputs since Step 2 but were never surfaced) and a
  `volatility_regime` block — India VIX **with its 1-year percentile**, because a bare "12.25" is
  unreadable. VIX weights how much trust a technical signal deserves; it never moves the band.
- **`get_portfolio_overview()`** — reuses the existing `portfolio` table (v4 proposed a new
  `holdings` table; it would have been a strictly worse duplicate, keyed by `instrument_id` with no
  user column). Prices come from **cached closes in one round-trip**, not `live_quote` per symbol.
  Holdings that can't be valued (no cached price, or no saved quantity) are **reported, never
  dropped** — dropping them would misstate every weight. See the security note under "The tools".
- **Earnings awareness.** `corporate_events` + `data_pipeline/ingest_events.py`, sourced from
  **yfinance's `Ticker.calendar`, not NSE** — v4 proposed NSE's corporate-announcements endpoint and
  flagged it as worth re-checking; it 403s from every host we run on (see the IP-block note below).
  `get_prediction` attaches `upcoming_events` for **imminent** events only — `min(horizon, 21d)`,
  NOT "inside the horizon" as v4 proposed, because a 6-month window *always* contains two earnings
  dates and a warning that fires every time is wallpaper. Yahoo's earnings date is a **consensus
  estimate**, so it ships `is_estimate: true` and must be phrased "expected around", never asserted.
- **Regime-segmented evaluation** (`prediction_engine/regime.py`): bull / bear / sideways from the
  Nifty's own 200-DMA + drawdown, no lookahead. `train.py` reports AUC + calibration **per regime**
  on the test split; `evaluate.py` gains `regime_report()` beside `sector_report()`. This answers
  the one question a pooled AUC cannot: *does calibration hold in a falling market, or only in the
  mostly-rising tape the model was built in?* Thresholds are asymmetric (bull <5% off the peak,
  bear ≥10%) because equal ones collapse `sideways` to ~2% of sessions — a class that can never be
  scored is decoration, not measurement.
  **Measured 2026-07-14 — PER-REGIME CALIBRATION WAS TESTED AND REJECTED** (`train.py --calibrate`,
  `prediction_engine/calibration.py`). v4 asked to "validate **and calibrate** separately within
  each regime"; only the validate half had shipped, and what it found (6m predicting 57.5% up in a
  bull tape where the truth was 41%) makes conditioning the band on the regime look obviously right.
  It isn't. Walk-forward it is **worse at both horizons on both metrics** — 5d won **1 of 4** folds
  (ECE 0.0636→0.0835), 6m **2 of 4** (0.2699→0.2785), and Brier degraded at both. The fourth
  candidate to fail this bar, after sector-relative, candlesticks and VIX. Two structural reasons,
  and the second is the one that matters:
  - **A regime runs for months, so a contiguous calibration window often contains none of it.** At
    6m the *bear* slice was **empty in 3 of the 4 folds** — you cannot calibrate for the market you
    most need it for when you have no calibration data from it.
  - **The bull overconfidence is not a calibration bug.** Given 221 bull sessions to learn from —
    no thin-slice excuse — the per-regime calibrator still predicted 73.2% up where the truth was
    34.5%, moving the pooled number by **0.2pp**. The score→probability map is fine; the
    **tape→outcome relationship is non-stationary**, and fitting the stale one harder is not an
    improvement. It would have been a market-timing bet in a stock-forecast costume, and it doesn't
    even work as one.

  So the 17pp bull gap is real and **nothing that reads only the past tape fixes it**. The honest
  response stays what it already was: `direction: null` inside the even-chance band, no manufactured
  lean, and the answer carried by facts. Also worth knowing: the 6m **walk-forward ECE is ~0.27**,
  far worse than the single test split implies — the 6m bands are *less* trustworthy than the
  reliability diagram suggests, which is hard-rule #7 with a number on it. The regime now ships as a
  **display-only fact** (`infer._market_regime` → `market_regime` on `get_prediction`: label, Nifty
  level, % from peak, above/below the 200-DMA), the same treatment VIX gets. `infer._calibrator_for`
  is wired to consume `horizons_by_regime` if `train.REGIME_CALIBRATED_HORIZONS` is ever flipped —
  the switch is off, but it is real, so a future re-measure can't ship calibrators that inference
  silently ignores.
- **Earnings awareness reaches every path that predicts (2026-07-14).** v4's "Done when: the system
  never *silently* predicts through an earnings date" was only true of `get_prediction` —
  `ingest_events` had exactly one caller. The two other paths that publish a band were blind: the
  nightly **alert monitor** could mail "INFY is in a downtrend" the evening before INFY reports, and
  the nightly **scan** ranked stocks with no idea one was reporting tomorrow. Both now carry it.
  `monitor.evaluate(row, events=None)` appends "results are expected around <date> — an estimated
  date" (keyword arg, `None` default: a quiet calendar produces byte-identical text, so no existing
  caller changed), and `monitor.run()` fetches events for **held symbols only** — bounded, cache-
  first with the existing 7-day freshness gate, never a per-universe crawl (hard-rule #6).
  `scan_market` attaches `earnings_soon` from a **single batched cached read** of `corporate_events`
  — zero live fetches in the chat path. **Coverage is partial by design, and the payload says so:**
  the calendar is cached only for symbols someone has already asked about, so an absent
  `earnings_soon` means *not checked*, **not** *nothing due* — `events_note` and the system prompt
  both spell that out, because a model shown a mix of flagged and unflagged rows would otherwise
  announce that the rest have a clear diary, which is a fabricated corporate action.

### master-plan-v5 (DONE) — volume analysis

The plan asked to add volume. **Volume-relative-to-average was already a model input** —
`volume_ratio` has been in `FEATURE_COLUMNS` since Step 2 — so the real work split along the repo's
existing line: **display facts** (ship now, they're facts like RSI) vs **new model inputs**
(ablation-gated, and — as hard-rule #7 predicts — rejected).

- **Volume surfaced as FACTS (`features._volume_block`, Step 2).** `latest_indicator_snapshot` now
  carries a `volume` block (latest vs 20-day average + a plain-word read), an `obv` block (direction
  over 20 sessions and whether it *confirms* the price move — a price-up/OBV-down divergence is
  flagged, never as a signal) and `mfi_14`. Flows through `get_prediction` / `scan_one` /
  `get_sector_overview` unchanged. The raw cumulative OBV **level** is never surfaced (scale-
  dependent nonsense across stocks) — only its direction. Needs 20 sessions, not the 260 a band
  needs, so a too-new stock still gets real volume facts.
- **Pattern volume-confirmation, MEASURED not asserted (Step 3).** Each detected candlestick now
  carries `volume_confirmed` + its up-rate *in that volume bucket* (`pattern_stats.py` splits every
  pattern by above/below-average volume). The v5 doc asserted a pattern on heavy volume is
  "materially stronger" — **measured over 10y it is not:** the confirmed−weak gap is ~1pp and flips
  sign across patterns (5d splits 3 up / 4 down). So the tag is context, and `PATTERNS_NOTE` + the
  prompt forbid calling it "stronger" — the same honesty the pattern-bias words got.
- **Liquidity caveat (`infer._liquidity`, Step 4).** A SECOND data-quality dimension beside the
  history-length gate: a stock with ten years of candles can still be too thin to trade. Median
  daily **rupee turnover** (`close × volume`, not share count — a ₹50 and a ₹5,000 stock aren't
  comparable by shares), flagged `thin` below ~₹1 crore/day. Unlike `insufficient_history` it does
  **not** refuse the band; it attaches a caveat the prompt must relay.
- **Measured 2026-07-22 — VOLUME AS A MODEL INPUT WAS TESTED AND REJECTED** (`--ablate`, then
  decomposed). Four new signals (`mfi_14`, `cmf_20`, `obv_slope_20`, `vwap_dist_20`, in
  `VOLUME_COLUMNS`). The single-seed ablation read **5d +0.0023, 4/4 folds → KEEP** — the *cleanest*
  candidate result yet, and theoretically sensible (volume should matter more short-term). **It did
  not survive decomposition:** across 3 seeds × 4 folds the 5d gain collapsed to +0.0004 (6/12
  folds, t=0.75 — noise), the best single feature MFI only t=1.72; 6m was flatly nothing. The
  baseline itself moved 0.5136→0.5144 on the seed alone, i.e. seed variance ≈ the whole effect — a
  **lucky seed**, exactly the sector-ablation mirage. The **fifth** candidate to fail this bar
  (after sector-relative, candlesticks, VIX, per-regime calibration). `model.pkl` stays
  `nifty500-v4` (28 features); the volume signals ship display-only (Steps 2–4). `test_ablation_bar`
  guards that they stay out of `FEATURE_COLUMNS`.

### master-plan-v6 (Phases 1–2 DONE) — transparency + comparison

- **Transparency (`get_methodology`, `orchestrator/methodology.py`).** The honest numbers already
  existed — the walk-forward AUCs and the five rejected-input results in `train.py`'s comment
  blocks, the 6m walk-forward **ECE ≈ 0.27**, the bull-regime **41%** directional accuracy — and
  **none of it was reachable by the user**. `get_methodology()` takes no arguments and touches
  nothing (no network, DB, or inference). It reads what it CAN live from the shipped `model.pkl`
  (version, feature count, the 6m by-regime split) so a retrain can't leave the page stale, and
  transcribes the measurement-run figures (ECE, ensemble WF-AUC) WITH the command that reproduces
  each — the same check-it-yourself posture as hard-rule #2.
  **The load-bearing part is the ROUTE, not the tool.** `router._CHITCHAT_RE` already matched "how
  do you work" / "what can you do", so a question about our own accuracy was answered with **zero
  tools exposed** — i.e. from Gemini's priors, the same failure as a guessed ticker or an invented
  scope limit, on the one subject where confident-wrong is least forgivable. So `router.route`
  checks `intent.is_methodology_question()` **before** the chitchat gate and exposes only
  `get_methodology`. `intent`/`planner`/`router` all agree via a shared `methodology` question_type.
  The classifier is built like `verify._FORECAST_PCT_RE`: a self-word ("you"/"this system") next to
  a reliability-word ("accurate"/"trust"/"backtested"), both required — and a ticker-ish token vetoes
  it, so "how accurate is your read on INFY?" keeps the full toolset (a wrong prune is worse than no
  prune). **The band cut-points are deliberately NOT published** (only the ordered band names): a
  lookup table would let any band be read back as a percentage, which hard-rule #1 and the 0.27 ECE
  forbid. Static page at `/methodology` (renders `/methodology.json`, so it can't drift either).
  `test_methodology.py` pins every published figure to its source and guards the routing.
- **Show your work.** `ask_events` already collected each tool payload for `verify.py`'s number-audit
  and discarded them; they now ride back on the answer envelope as `evidence` (and the SSE `done`
  frame) for a collapsible per-answer expander. **Never persisted** — a `get_portfolio_overview`
  payload is RLS-protected personal data and `interaction_log` is read by `/admin/traces`;
  per-answer, in memory, back to the asker only.
- **Comparison (`compare_symbols`).** Comparing N names used to be N single-symbol calls inside one
  `MAX_TOOL_ITERATIONS` budget — a **correctness** bug, not just cost: run out of iterations and the
  answer compares two of three with nothing admitting the third was dropped. `compare_symbols(2–5)`
  batches the SAME cache-first fetchers (`get_fundamentals`, `get_value_score`, plus the candles
  `get_prediction` reads) into one call — no new data source. Two guards carry over from the
  single-symbol path and are the point: **every name is resolved before anything is fetched, and one
  ambiguous/retired name refuses the WHOLE call** (comparing the four that resolved and dropping the
  fifth is the multi-symbol form of answering about the wrong company); and **`company_name` is
  stamped per ROW**, because `model._dispatch` only stamps a top-level `symbol` and a wrong-but-real
  ticker returns a healthy row. **Facts only — no band, no ranking**: a band per name would be five
  ranked forward-looking claims, i.e. a recommendation; `get_prediction` stays the only forward tool.
  `_dispatch` now absorbs a top-level `symbols` list onto `trace["symbols"]` so a comparison titles
  "INFY vs TCS", and `compare` stays OUT of `router.PRUNE_TYPES` (the follow-up usually needs the
  other tools). `test_compare_symbols.py` guards the bounds, the refuse-don't-drop rule, per-row
  `company_name`, and the no-band invariant.

### master-plan-v6 · §3 (DONE) — user-defined alerts

**`alerts` and `alert_rules` are two different objects, and merging them would break the shipped
feed.** `alerts` (db/alerts.py) is the notification FEED the monitor GENERATES — already wired to
the bell, badge, `mark_seen`, `/alerts`, and the SMTP digest. `alert_rules` (new table +
`db/alert_rules.py`) is the CONDITIONS a user AUTHORS. The monitor evaluates rules and, when one
trips, writes a row into `alerts` via the existing `create_alert` — so a fired rule lights up the
same bell and email with no change to that side.

- **Every rule is a FACT crossing a threshold** — `price_cross`, `rsi_threshold`, `volume_anomaly`,
  `value_screen_change`, `portfolio_concentration`. NONE reference a band, `direction`, or
  `rank_score`: "the AI thinks it's going up" is deliberately not a rule this system can hold
  (hard-rule #3). `test_alert_rules.py` asserts a rule handed a scan row full of band/direction
  never fires off it, and no fired message trips `verify.detect_forecast_percent`.
- **UI-created ONLY — no LLM write tool.** A model-writable per-user table is the exact
  prompt-injection surface `USER_SCOPED_TOOLS` exists to close. Rules come through the authenticated
  `/alert-rules` endpoints (ownership-scoped by `user_id`, like `_guard_owned`), never a tool.
- **No new fetches.** `market_scan` already carries `price`/`rsi_14`; `scan_one` already computes
  volume-vs-20-day, so `volume_anomaly` costs ONE new persisted column (`market_scan.volume_ratio`,
  written by `run_scan.py`), not a computation. `value_screen_change` calls cache-first
  `get_value_score` and diffs against `alert_rules.state.last_passed`; `portfolio_concentration`
  calls `get_portfolio_overview` server-side. `monitor.run_rules()` runs in the SAME cron stage as
  `run()`, bounded to users-with-rules.
- **Lifecycle:** a fired rule flips `active → triggered` and stops until the user re-arms it (no
  daily spam for a price that stays across its level). The rule id is encoded into the alert `kind`
  (`rule:{id}`), so two rules on one symbol don't collide under `alerts`'
  `unique(user_id, symbol, kind, as_of_date)` and a fired rule is de-duped for the day.
- **Un-migrated DB degrades, never crashes:** every new read (`alert_rules`, `volume_ratio`) is
  wrapped, and `run_scan` retries its upsert without `volume_ratio` — the feature is simply dark
  until `db/migrate_alert_rules.py` is applied. `evaluate_rule` is pure given its inputs, so the
  whole fire/no-fire matrix is unit-tested with no DB.

### master-plan-v6 · §4 (DONE) — mutual funds

**A fund reuses the stock plumbing where it can and forks only where it must.** A fund is an
`instruments` row (`instrument_type='mutual_fund'`, symbol `MF:<amfi_code>`) and its NAV history
lives in `price_history` as `close` — so every cached-close reader (portfolio valuation,
`_latest_close`) values it for free. `is_stock()` being an allowlist keeps funds out of every scan
and universe read automatically. The fund-specific parts live in `fund_details` + three new modules.

- **Data source (verified 2026-07-23):** the scheme NAME index is **AMFI's NAVAll.txt** (the
  complete ~17.5k-scheme universe, cached once per process per day in `resolve_fund._amfi_index` —
  mfapi.in's own `/search` is incomplete, e.g. it misses "SBI Blue Chip" outright). NAV **history**
  (needed for CAGR) comes from **mfapi.in** `/mf/{code}`. `data_pipeline/ingest_funds.py` fetches,
  writes a bounded NAV window to `price_history` (`close_source='amfi_nav'`), and stores metadata +
  CAGRs in `fund_details`. Refresh runs in the existing `refresh_cached_symbols` (a `mutual_fund`
  branch routes to the NAV fetcher, **never** yfinance).
- **The PLAN is the resolution trap, sharper than a stock's.** "Parag Parikh Flexi Cap" is four
  live schemes (Direct/Regular × Growth/IDCW) and Direct-vs-Regular is real money. `resolve_fund`
  mirrors `resolve.py`'s accept-vs-refuse split: **different underlying funds → refuse and ask**
  (`ambiguous`); **plans of ONE fund → resolve to the Direct-Growth default and NAME the plan**
  (`plan_note` + `other_plans`), so a Regular-plan holder is told which plan the figures are for,
  never silently misinformed. Matching is **whole-word** (`_exact_hits`), because a substring test
  conflates "quant" with "quantum" and "Midcap" with "Large & Mid Cap" — the `_accept()` lesson in
  fund form. An exact AMFI code never asks.
- **Honesty guards are the feature, per `get_value_score`.** CAGRs are **computed** from the NAV
  series (pure arithmetic, checkable) and **refuse to annualise** a series shorter than the horizon
  (a 2-year-old fund has no 3y CAGR — `None`, not a guess). **Expense ratio is NOT published** by
  the free feed, so it is always `not_evaluated` — never guessed, never a silent pass. Funds are
  screened on cost + category-relative return, **NOT** Graham's stock criteria.
- **Portfolio:** a fund is **valued** into the P&L totals but **held OUT of the single-stock HHI /
  sector exposure** — a diversified basket is not one concentrated bet — and the payload says so
  (`funds`, `funds_note`). Holdings-overlap detection ("your fund already holds Reliance") is
  **out of scope and stated as such**: AMFI's NAV feed doesn't publish fund holdings.
- **Un-migrated DB degrades:** no `fund_details` table → the fund still prices off its NAV in
  `price_history`, just without CAGRs, until `db/migrate_funds.py` is applied. `test_funds.py`
  (25 tests) covers resolution, CAGR maths, the honesty guards, and the portfolio split with no
  network and no DB.

### master-plan-v6 · §5 (MEASURED — REJECTED on its pre-registered bar) — volatility

**Volatility was tested as a SECOND prediction target and did NOT clear the bar — but read the
result before filing it next to the direction rejections, because it is a different animal.**
`prediction_engine/volatility.py` is the reproducible harness (like `calibration.py` for the
rejected per-regime work); `train.py --vol` runs it. Target: binary "is forward realized vol
elevated?" (forward-h vol > 1.2× trailing-60d), so the existing ECE/isotonic machinery applies.

- **The bar was pre-registered IN CODE before the run** (`BAR_MIN_FOLDS_WON=3`,
  `BAR_REQUIRE_ECE_IMPROVEMENT=True`), because §5's ground rule — and the sector/volume mirages —
  say the acceptance rule must be fixed in advance: beat the persistence baseline ("recent vol
  predicts forward vol") on ≥3/4 walk-forward AUC folds AND on ECE, at BOTH horizons.
- **Measured 2026-07-23:** the model wins **4/4 AUC folds at BOTH horizons** by wide margins
  (+0.072 5d, +0.194 6m; 6m model AUC ≈ **0.74** vs the direction model's ~0.52). **5d also
  improves ECE** (−0.008). **6m ECE gets worse** (+0.007). Bar requires ECE at both → **REJECT**.
- **This is NOT "no signal" like the five direction candidates** — it is the strongest signal in
  the project; volatility clustering is real and the model captures it decisively. What fails is
  **6m calibration** (ranks turbulence well, but its stated 6m probabilities are slightly less
  honest than the naive baseline's — the same "6m calibration is the broken part" pattern direction
  shows). `test_volatility_bar.py` asserts the bar wasn't weakened, the verdict logic still rejects
  the measured numbers, and volatility stays **UNWIRED**: no `vol_horizons` in `model.pkl`, no tool,
  no band on `get_prediction`, and `label_vol_*` never in `FEATURE_COLUMNS`.
- **Why 5d is NOT shipped despite passing cleanly:** shipping 5d-only *now* — after seeing which
  horizon won — is the goalpost-move §5 forbids, and a 4/4 **single-seed** win is exactly what the
  volume candidate showed before it evaporated under 3-seed decomposition. The honest route to a 5d
  volatility band is a FRESH, 5d-scoped, multi-seed-confirmed pre-registration — well-motivated by
  this result, and left as the documented next step rather than taken here.

### Symbol picker (DONE) — you search by NAME, the system stores the listing

**A symbol box was free text, so adding a holding meant already knowing the ticker.** Nobody
remembers that Bajaj Finserv is BAJAJFINSV, that ARC Finance has only a BSE code, or that a fund is
`MF:122639` — and a wrong guess was *stored*, because `canonical_symbol` falls back to whatever was
typed. `GET /symbols/search` (public, like `/ticker`) turns both symbol boxes — Portfolio and
alert rules — into pickers over the SAME two sources resolution already uses: cached `instruments`
rows, then Screener (`resolve.suggest_symbols`) and AMFI's index (`resolve_fund.suggest_schemes`).
A suggestion is therefore never a name this system invented.

The rules are the resolver's rules one step earlier, because a suggestion is an **invitation to
store the thing**:

- **It never auto-selects**, not even when exactly one row matches. What gets stored is always what
  the user chose to store.
- **A dead or non-company listing is never offered** — `_dead_marker` drops Screener's tombstones
  ("Mindtree Ltd(Merged)"), `_is_stock` drops the issuer's ETFs, the DVR class and partly-paid
  lines. Offering one hands the user a symbol that dead-ends in every tool.
- **A weak match is ranked LAST, never dropped** — deliberately unlike `_accept()`, which *hides*
  fuzzy noise because it gates silent resolution. Here the user reads the company name and chooses.
- **The picked company's NAME stays on screen** under the box. Same reason every tool payload
  carries `company_name`: the symbol alone cannot reveal a mis-pick, and `MF:122639` can't be read.
- **A fund row states its plan** (`Direct · Growth · 3 other plans`) and shows one row per
  underlying FUND, not one per share class — Direct-vs-Regular is real money, and four
  near-identical lines would push every other fund off the list.
- **The alert-rule box is `kinds=stock`.** A rule is evaluated against `market_scan`, which holds
  no funds, so a fund there is a rule that can never fire.
- **Free text still submits.** The picker is a shortcut past the resolver, never a gate in front of
  it: a listing our sources don't index must stay addable.

**The cost guard is the load-bearing part.** This is the one caller in the repo that can fire a
request per KEYSTROKE, and `company_name` already records what over-calling Screener costs — the
host rate-limits, and the first thing that breaks is the unrelated *price-repair* fetch several
tools away. So: 200ms debounce + `AbortController` on the client; cache-first, a 2-character floor,
and a rolling `_SUGGEST_BUDGET` on the server, over which suggestions degrade to the cached
instruments rather than making more calls. Both AMFI and Screener are wrapped independently — an
AMFI outage costs the fund half, not the picker.

Two defects in the same path came out of building it (BUGS **Round 8**): **M23** (fixed) a rejected
holding vanished with no message, because `submitHolding` never read the response — and `POST
/portfolio` genuinely 400s on an ambiguous fund name; **M24** (open) an unresolvable symbol is
stored looking exactly like a resolved one, and is inert everywhere afterwards.

### Chat-surface UX (DONE) — control, charts, and the honesty of *when*

A UX review of `frontend/web/` (BUGS.md **Round 5**) found four defects — **M19** a failed turn
destroyed the question, **M20** auto-scroll dragged the reader back down, **L13** "New chat" swapped
the brand for a generic icon, **L14** `h-screen` put the composer under the iOS keyboard — plus a
set of missing capabilities. The defects are in the ledger; what shipped alongside them:

- **The user can stop, retry, and edit.** One `AbortController` per turn, passed to **both** request
  paths; the send button *becomes* the stop button (`setBusy`), Escape stops when no dialog owns the
  key, and the composer **stays enabled** so the next question can be drafted. Every failed or
  stopped turn renders **Retry** / **Edit** carrying the original text. The stop is client-side:
  the server may still finish (and, for a signed-in user, save) the answer it began, so a stopped
  turn can reappear on reload — cancelling properly needs an interruptible tool loop, which this
  isn't. What matters is that the user is never stuck watching.
- **The answer is revealed, not streamed.** Answer *text* still never comes off the wire
  progressively — `verify.review()` rewrites it post-hoc to enforce the forecast-% rule, so a
  partial answer could contradict the final one. But once the `done` frame lands the string is
  final and verified, so `revealAnswer()` releases it **block by block**, capped at ~1.4s. Split on
  **blank lines only**: a prefix cut inside `**bold` or a table renders as broken markdown. This is
  display-only and cannot show text the finished answer doesn't have — that invariant is the test.
- **Charts, from the same payloads the answer cites.** A price sparkline over the ~20 sessions
  `get_price_history` returns, plus an RSI(14) gauge with the 30/70 zones — both built from the
  `evidence` array, so a chart can never plot a number the text doesn't support. Two honesty rules
  are load-bearing: an MA that falls **outside** the drawn window is stated in words, never clamped
  to an edge (that would draw a line at a price the stock never traded near), and **the band is
  never plotted** — it renders as a word, because a band drawn as a position on a scale is a
  percentage the reader can measure with a ruler, which hard-rule #1 forbids.
- **"Show the data behind this answer" is readable.** It was `JSON.stringify` only — honest and
  unspendable, since the point is that a retail user can verify a figure. Now a labelled key/value
  table (`FIELD_LABELS`) with the raw payload one click under it; unlabelled keys fall through to
  raw rather than being dropped, so the panel is never quietly incomplete.
- **Follow-ups come from resolved symbols, never prose.** 2-3 per answer, derived from the
  `evidence` payloads and suppressed on replayed history. Same rule as `titles.py`, for the same
  reason: prose names peer companies the user never asked about, and a follow-up chip about the
  wrong company is a wrong answer waiting to be clicked.
- **The question has Copy and Edit too**, not just the answer — hover actions under the user
  bubble (always visible on touch, where there is no hover). **Edit loads it back into the composer
  and asks again as a NEW turn**; it does not rewrite the exchange in place, because a signed-in
  user's earlier turn is already saved server-side and there is no API to delete messages after a
  point — an in-place edit would show one thing now and another after a reload.
- **Up recalls a previous question** (`recall()`, readline-style): Up walks back through
  `sentQuestions`, Down walks forward and hands back the draft you were typing, Escape abandons the
  walk. `PageUp`/`PageDown` do the same and are not gated on an empty box. Two rules make it safe:
  Up only takes over when there is **nothing to navigate within** (empty composer, or a walk
  already in progress) so it still moves the caret inside a multi-line question; and the list is
  every question **submitted**, not the `history` user turns — a question whose answer failed is
  popped from `history` and is exactly the one you most want back. Reset per conversation.
- **Every answer carries its time**, and a replayed message uses its **own** saved
  `messages.created_at` — a price quoted at 10:05 is misleading by 15:30, and a reloaded month-old
  chat used to render its figures in exactly the style of a live one.
- **A 👎 can say what went wrong** — a closed set (`wrong-company` / `wrong-numbers` / `too-vague` /
  `didnt-answer` / `other`), because Loop 1 is a weekly human review of *batched* fixes and free
  text doesn't batch. Stored as a **suffix** (`down:wrong-numbers`) in the `feedback` text column
  the schema already reserved for it, so every existing up/down reader keeps working and no
  migration is needed. The verdict posts immediately; the reason is an optional second click.
- **An anonymous thread survives a reload** (`sessionStorage`, so it ends with the tab, like
  `sessionId`). Evidence payloads are deliberately **not** persisted, matching the v6 §1 rule.
- **The quota message is written for the user.** It told them to edit `GEMINI_MODEL` in `.env`;
  at ~20 free calls/day and 2-5 per question a visitor reaches it after about five questions, so it
  is a routine screen. `model.QUOTA_MESSAGE` is the reader's version, `QUOTA_OPERATOR_HINT` goes to
  stderr where the operator is.
- **The URL says where you are.** The app had no route at all: a reload dropped whatever chat you
  were reading (BUGS M21) and the dialogs were unlinkable. The hash is now **composed from state**
  by `currentRoute()` — never written by hand at a call site, which is precisely how one route came
  to overwrite another:

  | hash | means |
  |---|---|
  | *(none)* | a new, unsaved thread |
  | `#/c/<id>` | a saved conversation — the **primary** view |
  | `#/portfolio` | a dialog over the new thread |
  | `#/c/<id>/portfolio` | a dialog over a conversation |

  The conversation comes first and the dialog is an optional extra segment, so opening Portfolio
  while reading a chat cannot lose the chat. Navigation is `pushState`/`popstate` (opening pushes,
  closing replaces) so writing the URL never re-enters the router, and an `applyingRoute` guard
  stops the router pushing a duplicate entry for the navigation it is already performing.
  `location.hash = …` appears nowhere — a second way to navigate is a second source of truth.

  `applyRoute()` runs at the end of `fetchAuth()`, **not** at init: a saved chat is
  ownership-scoped, so `#/c/<id>` is meaningless until `/auth/me` has answered. A chat that 404s
  (deleted, or someone else's link) falls back to the empty state and clears the URL rather than
  leaving an address that lies. A brand-new chat becomes addressable the moment its first answer
  returns a server-side id.

  One `registerDialog` / `openDialog` / `closeDialog` manager owns all four dialogs, which is what
  makes the rest true: **only one can be open at a time** (two used to stack), there is **exactly
  one Escape handler** with explicit precedence — dialog, then drawer, then stop-the-answer — and
  the signed-in-only views (`requiresAuth`) offer the login box instead of an empty shell when a
  signed-out visitor follows the link. Login is registered but deliberately **not** routed: OAuth
  already returns to `/?login=…`, and a second URL spelling of "show the login box" is a conflict
  waiting to happen.
- **a11y:** `role="log"` + `aria-live="polite"` on the thread (a screen reader was never told an
  answer had arrived), `role="dialog"`/`aria-modal` on all four modals, live `aria-pressed` on the
  theme toggle, **focus moved into a dialog, Tab trapped inside it, and focus returned to whatever
  opened it** — which also meant turning the two sidebar actions from `<a>` with no `href` (not
  focusable at all) into real `<button>`s.
- **The composer sizes itself honestly** (BUGS L15): `box-sizing: border-box` makes `height` include
  the border while `scrollHeight` excludes it, so `height = scrollHeight` left the box 2px short of
  its own content and painted a permanent scrollbar on one line of text. It now adds the border and
  only sets `overflow-y: auto` at the 180px cap. The placeholder also switches to a short form under
  `md`, where the long one wrapped to two lines in a one-line box and clipped.

**One trap in `app.js` worth knowing:** the IIFE declares `let history = []` (the chat turns), which
**shadows `window.history` for the whole file** — a bare `history.replaceState(...)` is a runtime
`TypeError`, not a no-op. Always write `window.history`; `test_window_history_is_never_shadowed`
enforces it.

**How UI work is verified here.** `pytest` asserts on `app.js` as *text*, which catches a fabricated
number but cannot catch a scroll position, a lost input, or two empty states that disagree — all
four Round-5 defects were green under the existing suite. So the behaviour is verified by driving
the real UI with **Playwright against a stub backend** (`scratchpad/stub_server.py` + `verify.py`:
58 assertions over stop/retry/charts/evidence/scroll/reload/dark/mobile/failure, question
copy/edit, the recall walk, chat + dialog routing and the focus trap), and the tests in
`test_ops_ui.py` (14 → 57) pin the *structure* of each fix so it cannot silently regress. Re-run
the earlier suites after touching the router — that is what caught the auth-gated-route regression
noted under M21.

## Stack (all free-tier)

| Piece | Choice |
|---|---|
| Prices | `yfinance` (`.NS`/`.BO` suffix) — see note below |
| News | Free RSS / NewsAPI free tier |
| Fundamentals | Screener.in |
| Mutual funds | AMFI NAVAll.txt (scheme index) + mfapi.in (NAV history) — both free, no key (v6 §4) |
| Database | Supabase (Postgres + pgvector) |
| Features/model | `pandas-ta` + XGBoost |
| Backtesting | `backtesting.py` |
| Orchestrator LLM | Gemini API (Flash, free tier) |
| Backend | FastAPI on Render free tier (serves the UI + API) |
| Scheduling | GitHub Actions (public repo = unlimited) |
| Frontend | Tailwind + vanilla JS (`frontend/web/`, CDN, no build); Streamlit fallback |

**Where numbers come from:** technical indicators are **pure local math** via `pandas-ta`
(no API, no key). Fundamentals **genuinely need a third-party source** — Screener.in already
computes the standard ratios, so `get_fundamentals` reads them, it doesn't derive them.
(Use `pandas-ta`, not `TA-Lib` — no C-library install headaches.)

**Price source — why yfinance, not openchart (Step 1 decision):** the plan named `openchart`,
but NSE's API (`charting.nseindia.com`) **IP-blocks datacenter traffic** — `www.nseindia.com`
returns 403 on the cookie warm-up and search only ever returns default indices, so openchart
returns no data from this server, Render, or GitHub Actions. We use **`yfinance`** instead:
NSE tickers get a `.NS` suffix (BSE `.BO` as fallback), it works from any datacenter IP, and
it's free. Same `price_history` schema and tool interface. openchart stays commented in
`requirements.txt` for anyone running the pipeline from an unblocked Indian residential IP.

## Environment variables

Values live in `.env` (gitignored; user-filled). `.env.example` is the committed template.

| Var | Purpose |
|---|---|
| `GEMINI_API_KEY` | Google AI Studio key for the orchestrator |
| `GEMINI_MODEL` | Model id. **Free-tier daily limits are per-model and tiny** — `gemini-2.5-flash` is only ~20 requests/**day** and each question costs 2-5 calls, so it exhausts fast. Use `gemini-2.5-flash-lite` (higher free daily quota) for dev, or enable billing. `ask()` handles 429 (quota) and 503 (busy) gracefully with bounded retries. |
| `SUPABASE_URL` | Supabase project URL |
| `SUPABASE_KEY` | Supabase service/anon key |
| `SUPABASE_DB_PASSWORD` | Direct Postgres password (for pipeline/schema) |
| `NEWSAPI_KEY` | Optional — RSS works without it |

Load with `python-dotenv`. `db/client.py` is the single place that reads `SUPABASE_*`.

## Two improvement loops — keep them separate

**Loop 1 — does it understand the user?** (prompt/intent problem)
- `interaction_log` table + an intent-extraction step (symbols, question type, tone, cost
  basis, horizon) before the tool loop.
- Thumbs up/down in the frontend → `feedback`.
- Weekly, **human-reviewed** batched fixes (few-shot examples, symbol aliases, clearer tool
  descriptions). **Never auto-mutate the system prompt per message.**

**Loop 2 — is the prediction correct? (DONE — `prediction_engine/evaluate.py`)** (ML problem)
- `backfill_outcomes()` fills `actual_outcome` once a horizon elapses (reads `price_history`,
  `close[t+h] > close[as_of]` — same rule as the training label); wired into `run_daily.py` so
  it fills automatically every day (DB-only, no API cost, per-row resilient).
- `accuracy_report()` = per (horizon, model_version): directional accuracy + **live calibration**
  (does the stated probability match the realized up-rate?). Run monthly via
  `.github/workflows/monthly_evaluation.yml` (also `python -m prediction_engine.evaluate`).
- `sector_report()` = the same, per sector. `regime_report()` (v4) = the same, **per market
  regime** — the only one that can tell you whether the bands hold up in a *falling* market rather
  than the mostly-rising decade the model was fitted on. Both refuse to score a slice with <20
  resolved rows: with a handful of rows an accuracy number is noise, not evidence.
- Retraining stays **manual/human-reviewed**: rerun `train.py --rebuild` when the report shows
  accuracy/calibration drift — no unsupervised auto-retrain. Report is sparse until real usage
  accumulates predictions (5d resolves in days, 6m in months).

## Conventions for this repo

- Python. Keep the free-first stack above; don't add paid services without saying so.
- Each module states which tool/step it backs. Stubs carry `TODO(Step N)` markers.
- Secrets only in `.env` — never commit real keys; `.env.example` holds placeholders.
