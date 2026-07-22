# BUGS.md — QA audit

> Full-system QA pass, 2026-07-11. Scope: `orchestrator/`, `data_pipeline/`, `prediction_engine/`,
> `backend/`, `db/`, `frontend/`, `.github/workflows/`.
> Every finding was **reproduced by running the code**, then fixed, and is now **guarded by a test**.
>
> **Status: all 22 fixed** (21 from the audit + 1 found while verifying a fix).
> Regression suite: `pytest` → **143 passed**, plus 4 LLM end-to-end tests behind `RUN_LLM=1`.

## ⚠️ Two things you must do before the next deploy

1. **Add `AUTH_SECRET` to your Render environment.** Its value is now in your local `.env`. The
   backend deliberately **refuses to boot without it** (C1), so a deploy without it will crash.
   Changing the secret also invalidates existing login sessions — a one-time re-login.
2. **Add `SUPABASE_SERVICE_KEY` to your GitHub Actions secrets.** Without it the nightly portfolio
   monitor has been silently dead (H3).

The database migration (`users.provider`, `interaction_log` RLS) has **already been applied** to
your Supabase via `db/migrate_qa_fixes.py`. It is idempotent and also lives in `db/schema.sql`.

---

## How this was verified

| Suite | What it covers |
|---|---|
| `tests/test_golden_predictions.py` (19) | Every one of the 28 model features + both bands, frozen **before** the C3 fix and asserted bit-for-bit after it. The guard that C3 didn't silently move every prediction. |
| `tests/test_security.py` (12) | Cookie forgery, cross-provider takeover, feedback IDOR, CORS. |
| `tests/test_db_security.py` (13) | RLS is really on: the anon key is denied all 7 private tables, still reads all 5 cache tables, and interaction logging still round-trips. |
| `tests/test_model_path.py` (11) | Stale market frame, stale price cache, the 1000-row cap. |
| `tests/test_tools_routing.py` (57) | Declaration↔registry parity, sector resolution, the market calendar, chips, and the full forecast-% blocked/allowed table. |
| `tests/test_ops_ui.py` (14) | No fabricated ticker values, cron key, stage failure loudness, Screener caching. |
| `tests/test_tools_live.py` (8) | All six tools end-to-end against real Supabase + yfinance + Screener. |
| `tests/test_portfolio_symbols.py` (9) | Holdings are stored under canonical tickers. |
| `tests/test_llm_e2e.py` (4) | The real agent loop against the real Gemini API (`RUN_LLM=1`). |
| Playwright | Both themes, `/ticker` forced to fail, signup → question → live checklist → 👍. |

---

## Critical

### ✅ C1 — Session cookies were forgeable when `AUTH_SECRET` was unset
**Was:** `backend/auth.py` fell back to `secret_key="dev-insecure-change-me"` — a constant committed
to a public repo. `AUTH_SECRET` was blank in `.env.example` and unset in the real `.env`. Anyone
could mint a valid session for any email in three lines and read or delete that user's saved chats,
holdings and alerts (`current_user()["email"]` is the only scope on every per-user endpoint).

**Fixed:** `auth.session_secret()` raises if the secret is missing *or* equals the old default, so
the app cannot boot insecurely. `https_only` now auto-enables in production instead of being
hardcoded `False`. A strong key was generated into `.env`.

**Guarded by:** `test_boot_refuses_the_known_public_default`,
`test_cookie_forged_with_the_default_secret_is_rejected` (mints the exact attack cookie and asserts
`/auth/me`, `/portfolio`, `/alerts`, `/conversations` all reject it),
`test_a_correctly_signed_cookie_still_works`.

---

### ✅ C2 — Email/password signup could claim a Google user's identity
**Was:** `create_user()` rejected duplicates only if the email was already in the `users` table — but
Google users deliberately had **no row there**, while `conversations.user_id`, `portfolio.user_id`
and `alerts.user_id` are all the bare email. An attacker could sign up with a victim's Gmail address,
any password, and inherit everything. No email verification existed anywhere.

**Fixed:** every login now writes a `users` row, Google included (`provider` column). The row *is*
the claim on the address, so `create_user()`'s existing duplicate check now blocks squatting.
The two providers are deliberately asymmetric:
- `google` — Google verified the address; there is no password hash, so password login can't touch it.
- `password` — nobody verified it. If the real owner later signs in with Google,
  `upsert_google_user()` takes the row over and **revokes the password**, closing the reverse
  direction (pre-registering an address someone hasn't used yet).

`user_id` stays the bare email, so CLAUDE.md's "same email = same chats across both methods" design
survives and no data migration was needed.

**Guarded by:** `test_signup_cannot_claim_a_google_users_email`,
`test_google_signin_revokes_a_squatting_password_row`,
`test_normal_password_signup_and_login_still_work`.

---

### ✅ C3 — `get_prediction` died every afternoon on the deployed server
**Was:** `infer._market_feats()` was `@lru_cache(maxsize=1)` — the Nifty frame was fetched **once per
process and never again**. `compute_features()` joins it on an **exact date**, so the first time a
close settled while the process was up, every market feature on the newest row went NaN — and
`predict()` rejects any row with a NaN feature. On Render (which runs for days) **every band, every
`scan_market` result and every `get_sector_overview` silently degraded to "insufficient history for a
reliable view"** until someone restarted the app.

**Fixed:** the market/sector/symbol-sector caches are now keyed on `last_completed_session()`, so
they refresh exactly when a new session settles and are otherwise reused all day. As a safety net,
`compute_features()` forward-fills the `mkt_*` columns exactly as it already did for `sect_*` — a
one-day index lag should degrade one input, not take the whole prediction down. (Only *past* market
observations carry forward, so no lookahead is introduced.)

**Guarded by:** `test_a_lagging_market_frame_no_longer_nans_the_prediction` (at 1/2/5 sessions of
lag), `test_ffill_carries_the_last_market_observation_not_a_future_one` (no lookahead),
`test_market_cache_refreshes_when_a_new_session_settles`, and — critically — the whole
`test_golden_predictions.py` suite proving all 28 features and both bands are **identical** to the
pre-fix values on current data.

---

### ✅ C4 — `get_quote` was advertised to Gemini but couldn't be dispatched
**Was:** `get_quote` was in `ACTIVE_DECLARATIONS` but missing from `ACTIVE_REGISTRY`, so calling it
returned `{"error": "unknown tool: get_quote"}`. The model burned a tool round-trip of the ~20/day
free tier, then silently fell back to `get_price_history` — which returns a *settled close*, not the
live price. The honest "price right now" path in `data_pipeline/quotes.py` never reached a user.

**Fixed:** registered it; added it to `planner._PLANS["price"]`, `intent._TOOL_TYPE`, and the
frontend's `TOOL_LABELS` (which was also missing `get_sector_overview`). `tools.py` now carries a
module-level `assert` that the declarations and the registry agree, so this class of bug can't
recur silently.

**Verified live:** asking *"What is INFY trading at?"* in the browser now shows
`Planned: get_quote → get_price_history · Tools: get_quote` and answers
*"Infosys (INFY) closed at ₹1,068 on 10 Jul… the market is currently closed."*

**Guarded by:** `test_every_declared_tool_is_dispatchable`, `test_get_quote_dispatches`,
`test_a_price_question_plans_the_live_quote`,
`test_every_tool_has_a_human_label_in_the_progress_checklist`.

---

### ✅ C5 — The ticker displayed fabricated index values
**Was:** `FALLBACK_TICKER` in `app.js` hardcoded `NIFTY 50 24,891.40 +0.42%`, `SENSEX 81,742.10`,
`BANK NIFTY 51,983.65` and rendered them **identically to live quotes** whenever `/ticker` failed or
yfinance returned nothing. A user cannot tell a placeholder from a real quote — and "every number is
real and independently checkable" is the entire premise of the product.

**Fixed:** deleted. The strip now renders *"Live index data unavailable"* when there is no data.

**Verified live:** Playwright with `/ticker` aborted — the header shows the honest message and *no
index-like number appears anywhere on the page*.

**Guarded by:** `test_no_hardcoded_index_values_in_the_frontend` (also fails on any
`'NN,NNN.NN'` literal), `test_the_ticker_says_so_when_it_has_no_data`.

---

## High

### ✅ H1 — `resolve_sector()` mapped unrelated sectors to IT
**Was:** the loose pass did `if key in q`, and `it` is an alias key — so any word merely *containing*
the letters i-t resolved to the IT sector. `utilities`, `capital goods` and `hospitality` all
returned **Nifty IT**, and the tool then reported that index's band, RSI, median P/E and top movers
as if they were the user's sector. Same answer-about-the-wrong-thing failure that `resolve.py` works
so hard to prevent for stocks.

**Fixed:** matching is now token-based (whole words, plural-tolerant), never substring. `utilities`
→ `None`, which is a *good* outcome: the tool then lists the sectors it does cover.

**Guarded by:** `test_unrelated_sectors_no_longer_resolve_to_it` (7 cases) plus
`test_real_sectors_still_resolve` (23 cases, so the fix can't cost us the sectors that worked).

---

### ✅ H2 — `is_market_open()` returned False every Monday
**Was:** `(n.date() - sessions[-1]).days <= 1` — but Friday→Monday is a **3-day** gap. Before Yahoo
printed today's `^NSEI` bar, `live_quote()` took the market-closed branch and served **Friday's
close** with `is_live: false` while NSE was actively trading. A long weekend broke Tuesday the same way.

**Fixed:** the gap is now measured in *weekdays that should have traded*, not calendar days.

**Guarded by:** `test_market_is_open_on_monday_before_the_bar_prints`,
`test_market_is_open_on_tuesday_after_a_holiday_monday`, plus `test_market_is_shut_on_a_holiday` and
the weekend/bell cases — the suppression behaviour the rule existed for in the first place.

---

### ✅ H3 — The autonomous alerts feature had never run
**Was:** `daily_pipeline.yml` didn't pass `SUPABASE_SERVICE_KEY`, so `monitor.run()` raised
`RuntimeError` every night; `run_daily` caught it and printed *"Portfolio monitor skipped
(non-fatal)"* — the same line it printed when a stage was legitimately not configured. The entire
Phase-2 alerts feature was dead in production and the failure was invisible.

**Fixed:** added the key to the workflow. `run_daily._stage()` now distinguishes **skipped**
(not configured → quiet) from **crashed** (configured and broken → loud, and fails the job).

**Verified live:** `monitor.run()` now executes and evaluates the real holding against real
indicators.

**Guarded by:** `test_the_daily_cron_has_the_key_the_portfolio_monitor_needs`,
`test_a_configured_stage_that_crashes_is_loud`, `test_an_unconfigured_stage_is_skipped_quietly`.

---

### ✅ H4 — `/feedback` was unauthenticated and unscoped (IDOR)
**Was:** no session check, no ownership check, and `interaction_log.id` is a sequential `bigserial` —
so anyone could walk the ids and overwrite the 👍/👎 on **every** answer in the table, poisoning the
only quality signal Loop 1 has. `feedback` was also unbounded free text.

**Fixed:** each answer is issued a **signed HMAC `feedback_token`** for its own id; `/feedback`
rejects a bare id with 403. This beats requiring a login, because anonymous users are *meant* to be
able to rate an answer. `feedback` is now `Literal["up","down"]`. Reopening a saved chat re-issues
tokens (after the ownership check), so the thumbs survive.

**Guarded by:** `test_feedback_token_is_bound_to_one_interaction` (a token for id 42 does not work
on 43), `test_feedback_endpoint_rejects_an_unsigned_id`, `test_feedback_endpoint_rejects_free_text`.
**Verified live:** 👍 in the browser → `POST /feedback` → 200.

---

## Medium

### ✅ M1 — Starter chips invented tickers out of ordinary words
**Was:** every capitalised word in a chat title became a "symbol". Real titles produced chips reading
*"BUY 6-month outlook"* and *"BUY vs NOW"*. A denylist cannot win this — the space of capitalised
English words is unbounded.

**Fixed:** replaced with an **allowlist** (`_ALIASES` ∪ `scan_universe.csv`, 102 symbols).
**Guarded by:** `test_chat_titles_do_not_mint_fake_tickers`, `test_real_symbols_are_still_picked_up`.

### ✅ M2 — The forecast-% hard rule only caught the `%` glyph
**Was:** three natural phrasings walked straight through the one rule `verify.py` actually *enforces*:
*"68 percent chance"*, *"70-30 in favour of a rise"*, *"3 in 4"*. And when it did fire, it spliced
over the digits and left broken English: *"There is an internal estimate (see the band) chance the
stock rises."*

**Fixed:** the quantity pattern now covers spelled-out `percent`, odds pairs and `N in M`; the
context terms now include *"in favour of"* / *"leaning towards"*. Enforcement replaces the offending
**sentence** (the smallest unit that can be swapped and still read like English), leaving every other
sentence — and the real numbers in them — untouched.

**Guarded by:** `test_a_quantified_forecast_is_blocked` (7 phrasings) and
`test_legitimate_percentages_are_untouched` (6 real figures: ROE, growth, P/E, P&L, dividend yield —
false positives here would corrupt correct answers), plus `test_the_rewrite_leaves_readable_english`.

### ✅ M3 — `get_prediction` never refreshed a stale price cache
**Was:** `_load_ohlcv()` ingested only when the instrument row was *absent*. A symbol cached weeks
ago kept serving weeks-old candles, so one answer could quote today's close from `get_price_history`
and compute its RSI/MAs from three-week-old data in `get_prediction` — with no `data_gap` to say so.
Confirmed live: the cached symbols were dated 2026-07-03 … 07-09 while the last session was 07-10.

**Fixed:** `_refresh_if_stale()` gives it the same freshness check `get_price_history` always had.
Sector indices refresh via `ingest_index(symbol, yf_ticker)` — `ingest_symbol("NIFTY_BANK")` would
look up `NIFTY_BANK.NS`, find nothing, and leave the index frozen forever.

**Guarded by:** `test_stale_cache_triggers_a_refetch`, `test_a_current_cache_is_not_refetched`,
`test_a_stale_sector_index_refreshes_by_its_yfinance_ticker`, and the live
`test_price_history_and_prediction_agree_on_the_session`.

### ✅ M4 — Unbounded Supabase reads were silently capped at 1000 rows
**Was:** confirmed live — a bare `.execute()` returns exactly 1000 rows and says nothing. `_load_ohlcv`
reads **ascending**, so past ~4 years of daily refresh the model would compute "today's" indicators
from the **oldest** 1000 sessions. `refresh_cached_symbols` / the nightly scan would shrink to a
prefix of the universe; `backfill_outcomes` would only ever resolve the first 1000 predictions.
(Latent today — the largest symbol has ~500 sessions — but it fails *silently*, which is the worst way.)

**Fixed:** `db.client.select_all()` pages with `.range()` until exhausted; applied to every unbounded
read (`infer`, `ingest_prices`, `run_scan`, `evaluate`, `alerts`).
**Guarded by:** `test_select_all_pages_past_the_1000_row_cap` (2500 rows, asserts the *newest* ones
are no longer dropped) + page-boundary and empty cases.

### ✅ M5 — A NULL close crashed `get_price_history`
**Was:** `latest_close - prev_close` raised `TypeError` on a NULL close, turning a symbol with 500
good sessions into a blanket *"get_price_history failed"*. **Fixed:** NULL-close rows are filtered on
read in both `tools.py` and `infer._load_ohlcv`.

### ✅ M6 — `interaction_log` had no RLS
**Was:** it stores `user_input` / `final_response` verbatim — the same personal content as `messages`,
including the "I hold 500 shares at ₹174" questions the intent extractor is built to parse — but was
the only personal table readable by the **publishable/anon key**, which is designed to be safe to
expose.

**Fixed:** RLS enabled (`db/migrate_qa_fixes.py`, applied); `log_interaction` / `save_feedback` /
`recent_interactions` moved to the service-role client **in the same change** — RLS alone would have
made logging silently no-op, since it swallows exceptions.

**Guarded by:** `test_anon_key_is_denied_private_tables` (all 7),
`test_anon_key_still_reads_the_public_cache` (all 5),
`test_interaction_logging_still_works_end_to_end` (the half that would have failed silently).

---

## Low — all fixed

| | Was | Now |
|---|---|---|
| **L1** | `MULTI_AGENT=1` returned *before* the try/except, so a 429 escaped as an HTTP 500 | Branch moved inside; a rate limit gets the same friendly quota message as every other path. `test_multi_agent_rate_limits_are_handled` |
| **L2** | `allow_origins=["*"]` | Opt-in via `ALLOWED_ORIGINS`; CORS is off entirely for the same-origin default. `test_cors_is_not_wide_open_by_default` |
| **L3** | No rate limit on `/auth/password-login` | 5 attempts/minute per address → 429 |
| **L4** | `/ask/stream` echoed `str(e)` to the browser | Logged server-side; the client gets a generic message |
| **L5** | Screener fetched 3–6× per analysis (`repair_close` + `cross_check_close` + `get_fundamentals` each independently) | Page cached per (symbol, day). `test_screener_page_is_fetched_once_per_symbol_per_day` |
| **L6** | A failed turn left a dangling user message in `history`, sending two consecutive user turns | `history.pop()` on error |
| **L7** | Streamlit fallback still rendered mock **Watchlist / Portfolio / Learn** nav and a fabricated **"Free plan"** badge; never passed `user_memory` | Mock UI removed; signed-in users now get the same personalisation as the Tailwind UI |
| **L8** | `GEMINI_MODEL` default disagreed three ways (`gemini-3-flash` / `gemini-2.5-flash` / CLAUDE.md) | All agree on `gemini-2.5-flash-lite`; your `.env` override is untouched. `test_the_gemini_default_agrees_across_code_and_docs` |
| **L9** | `fundamentals.period` fell back to *today's date* — half the unique key, so a **new row was inserted on every fetch**, and the tool reported `"period": "2026-07-11"` as if it were a fiscal period | Stable `"unknown"` label, surfaced to the model as `null` |

---

## Found while verifying the fixes

### ✅ N1 — Portfolio holdings were stored un-canonicalised, so alerts could never fire
Fixing H3 revealed the alerts pipeline still raised nothing for the only real holding. The cause:
`db/portfolio.py` did a bare `.upper().strip()`, so typing the company name into the Portfolio form
stored **`"TATA STEEL"`** (with a space). That matches no row in `market_scan`, `instruments`, or
anything else keyed on the NSE ticker. The row looked perfectly fine in the UI, the monitor skipped
it every night, and `remove_holding("TATASTEEL")` wouldn't have found it either.

**Fixing the cron key alone would have left the feature just as dead — and just as silently.**

The repo already had the resolver for exactly this (`resolve_symbol("Tata Steel")` → `TATASTEEL`);
the portfolio simply never called it. `portfolio.canonical_symbol()` now does, `remove_holding`
deletes both forms, and the existing row was migrated.

**Guarded by:** `test_a_typed_company_name_is_stored_as_its_ticker`,
`test_every_stored_holding_is_canonical` (asserts against the live DB),
`test_an_unresolvable_symbol_still_stores_rather_than_raising`.

---

## Checked, no defect found

- `resolve.py`'s three corporate-action guards (`_accept`, `_dead_marker`, `ambiguous_matches`) —
  the `LTI → MCX`, `MINDTREE` and `Vedanta` cases all behave as documented.
- Password hashing: PBKDF2-SHA256, 200k iterations, per-user salt, constant-time compare.
- XSS: model output goes through `DOMPurify.sanitize(marked.parse(...))`; every interpolated field
  is escaped; `/admin/traces` escapes every cell.
- `_guard_owned` / `owns_conversation` correctly scope conversation reads and writes by email.
- The Streamlit ticker already degraded to *nothing* rather than faking data (unlike the Tailwind one).
</content>
