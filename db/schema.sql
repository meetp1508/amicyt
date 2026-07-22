-- Supabase schema backing the four tools.
-- Run once in the Supabase SQL editor (or via psql with SUPABASE_DB_PASSWORD).
-- See master-plan.md → "Database schema".

create table if not exists instruments (
  id serial primary key,
  symbol text unique not null,
  name text,
  sector text
);
-- master-plan-v3 Phase 1: a sector index (e.g. NIFTY_BANK) is just a price series, so it lives
-- in instruments/price_history like any stock — flagged here so the daily refresh and tools can
-- tell the two apart. 'stock' (default) | 'sector_index'.
alter table instruments add column if not exists instrument_type text default 'stock';

-- Backs get_price_history (Step 1)
create table if not exists price_history (
  id bigserial primary key,
  instrument_id int references instruments(id),
  date date not null,
  open numeric, high numeric, low numeric, close numeric, volume bigint,
  unique(instrument_id, date)
);
-- Where this row's close came from, so a repaired close is never mistaken for an official one.
--   'official'       the provider's daily bar (yfinance)
--   'screener_close' the exchange's settled close read off Screener, used when the provider
--                    published a bar with a NaN close (a real, recurring yfinance gap)
--   'intraday_ltp'   last traded price rebuilt from intraday bars — accurate, but NOT the
--                    official VWAP close, so it carries ~0.1% error
-- Only rows with a real close are ever written: prediction_engine casts closes to float, so a
-- NULL would poison every rolling window spanning it. Gaps surface at the tool boundary instead.
alter table price_history add column if not exists close_source text default 'official';

-- Backs get_fundamentals (Step 4)
create table if not exists fundamentals (
  id bigserial primary key,
  instrument_id int references instruments(id),
  period text not null,                       -- latest annual label from Screener, e.g. 'Mar 2026'
  pe_ratio numeric, roe numeric, revenue numeric, net_profit numeric,
  roce numeric, market_cap numeric, book_value numeric, dividend_yield numeric,
  fetched_at timestamptz default now(),       -- powers the freshness check
  unique(instrument_id, period)               -- money values stored in ₹ crore
);
-- 'consolidated' (the default view, and what investors quote) | 'standalone' (single-entity
-- companies, which have no consolidated statements). Reading the standalone page for a group
-- like JSW Steel reported P/E 43.2 against a real consolidated 32.6, so the basis is recorded
-- and stated in the answer. Ratios and P&L always come off the SAME page — never mixed.
alter table fundamentals add column if not exists basis text;

-- Backs get_value_score (value-investing.md, Tier 1). All read off the SAME Screener page the
-- ratios above come from, so they cost no extra fetch.
alter table fundamentals add column if not exists eps        numeric;  -- 'EPS in Rs', latest FY
alter table fundamentals add column if not exists borrowings numeric;  -- ₹ crore
alter table fundamentals add column if not exists equity     numeric;  -- Equity Capital + Reserves
-- NOTE: current_assets / current_liabilities are deliberately ABSENT. Graham's current-ratio test
-- and NCAV need them, and Screener's free balance sheet does not break them out (its buckets mix
-- current and non-current). See value-investing-notes.md → Tier 2. Nullable columns nothing can
-- ever fill would tell the next person the data is there.

-- The annual series behind the multi-year criteria (earnings stability, dividend record, 3-yr
-- average EPS). It is a SEPARATE table on purpose: `fundamentals` is a point-in-time snapshot
-- (today's P/E, today's market cap) and must stay one row per fetch. Writing 12 fiscal years into
-- it would stamp today's P/E onto 'Mar 2016' and break get_fundamentals' `order(fetched_at).limit(1)`.
create table if not exists fundamentals_annual (
  id bigserial primary key,
  instrument_id int references instruments(id),
  period text not null,                       -- fiscal-year label from Screener, e.g. 'Mar 2026'
  eps numeric,                                -- ₹ per share
  net_profit numeric, revenue numeric,        -- ₹ crore
  dividend_payout_pct numeric,
  basis text,                                 -- 'consolidated' | 'standalone' — same page as the row
  fetched_at timestamptz default now(),
  unique(instrument_id, period)
);
-- Public cache table, same posture as `fundamentals`: no personal data, so no RLS. ~12 rows per
-- symbol, far under the 1000-row PostgREST cap, so a plain .execute() cannot truncate it.

-- Backs search_news (Step 3). pgvector for on-the-fly embeddings.
-- embedding is 768-dim to match gemini-embedding-001 (output_dimensionality=768).
create extension if not exists vector;
create table if not exists news_items (
  id bigserial primary key,
  instrument_id int references instruments(id),
  title text, content text, source text, published_at timestamptz,
  url text,                                   -- article link, for verifiable citations
  fetched_at timestamptz default now(),       -- powers the freshness check
  embedding vector(768),
  unique(instrument_id, url)                  -- re-fetches upsert instead of duplicating
);

-- ─── master-plan-v4 · Feature 2: earnings / corporate-action awareness ─────────────────────
-- So the system never silently predicts THROUGH an earnings date. Source is yfinance's calendar,
-- NOT NSE's corporate-announcements endpoint: NSE IP-blocks datacenter traffic (CLAUDE.md), so
-- that endpoint 403s from this server, Render and GitHub Actions alike.
--
-- is_estimate matters. Yahoo's earnings date is a CONSENSUS EXPECTATION, not an exchange filing —
-- so earnings rows are stored as estimates and must be phrased "expected around", never asserted
-- as fact (CLAUDE.md forbids asserting a corporate-action date we can't stand behind). An
-- ex-dividend date, by contrast, is only published once declared.
create table if not exists corporate_events (
  id bigserial primary key,
  instrument_id int references instruments(id),
  event_type text,                    -- 'earnings' | 'dividend'
  event_date date,
  is_estimate boolean default true,   -- true => say "expected", never "will be"
  source text default 'yfinance',
  fetched_at timestamptz default now(),
  unique(instrument_id, event_type, event_date)
);
create index if not exists corporate_events_lookup_idx
  on corporate_events(instrument_id, event_date);

-- Backs get_prediction (Step 2). One row per (symbol, as_of_date, horizon).
-- raw_score and calibrated_probability are INTERNAL ONLY — never shown to the user.
-- Only confidence_band is surfaced.
create table if not exists predictions (
  id bigserial primary key,
  instrument_id int references instruments(id),
  as_of_date date not null,
  horizon text not null,              -- '5d', '6m', etc. — each horizon is its own model
  predicted_direction text,
  raw_score numeric,                  -- model's raw output before calibration (internal only)
  calibrated_probability numeric,     -- real-world frequency after calibration (internal only)
  confidence_band text,               -- qualitative band shown to the user
  model_version text,
  actual_outcome text,                -- backfilled later for Loop 2 accuracy checks
  unique(instrument_id, as_of_date, horizon)
);

-- Backs scan_market (discovery). PUBLIC cache table (no personal data) — served by the
-- anon key like price_history, no RLS. One row per (instrument, horizon, as_of_date),
-- precomputed nightly by data_pipeline/run_scan.py so the chat path only READS it.
-- rank_score is the INTERNAL calibrated probability used purely to rank — NEVER surfaced
-- to the user (same treatment as predictions.calibrated_probability). Only the band shows.
create table if not exists market_scan (
  id bigserial primary key,
  instrument_id int references instruments(id),
  symbol text not null,
  as_of_date date not null,
  horizon text not null,                 -- '5d' | '6m' — each maps to its own model
  direction text,                        -- 'up' | 'down' — which way the band leans
  confidence_band text,                  -- qualitative band shown to the user
  rank_score numeric,                    -- INTERNAL calibrated prob (up); ranking only, NEVER shown
  price numeric, change_pct numeric,
  rsi_14 numeric, ma_50 numeric, ma_200 numeric,
  above_ma_50 boolean, above_ma_200 boolean, macd_state text,
  ret_20d numeric, ret_60d numeric,      -- trailing 1m / 3m momentum, for display
  sector text,
  model_version text,
  computed_at timestamptz default now(),
  unique(instrument_id, horizon, as_of_date)
);
create index if not exists market_scan_rank_idx
  on market_scan(horizon, as_of_date, rank_score desc);

-- Improvement Loop 1 (intent/prompt). See master-plan.md → "Improving the system over time".
create table if not exists interaction_log (
  id bigserial primary key,
  created_at timestamptz default now(),
  user_input text,
  extracted_intent jsonb,             -- Phase-0 heuristic intent (orchestrator/intent.py)
  tools_called jsonb,
  final_response text,
  answer_audit jsonb,                 -- Phase-0 reflection diagnostics (orchestrator/verify.py)
  feedback text,                      -- thumbs up/down + optional "what did I get wrong?"
  -- ── Agentic roadmap v2 · Tier A · A1 Observability ──────────────────────────────────────
  -- Cost/latency trace for every answer (orchestrator/model.py builds it, db.client.log_interaction
  -- persists it, /admin/traces reads it). Scalars are real columns so the Tier-B agent-eval
  -- harness can aggregate them in SQL; only the nested per-tool timings are jsonb.
  total_latency_ms int,               -- wall-clock for the whole ask_traced() turn
  llm_calls int,                      -- successful Gemini responses (retries produce no tokens)
  prompt_tokens int,
  completion_tokens int,
  total_tokens int,
  tool_timings jsonb,                 -- [{tool, ms, ok}] — which tool was slow
  model_version text,                 -- GEMINI_MODEL that answered
  route text,                         -- A1+D1: 'chitchat' | 'focused' | 'full' (orchestrator/router.py)
  -- ── master-plan-v4 · P0 · session memory ────────────────────────────────────────────────
  -- Which conversation this turn belonged to, so a session can be reconstructed from Supabase
  -- after a Render cold start wipes in-memory history. Signed-in turns carry the conversations.id
  -- uuid; anonymous turns carry a client-minted id (they have no conversations row). Text, not a
  -- uuid FK, precisely so an anonymous session can be tagged without inventing a row for it.
  session_id text
);
-- If interaction_log already exists, add the newer columns:
alter table interaction_log add column if not exists answer_audit jsonb;
alter table interaction_log add column if not exists total_latency_ms int;
alter table interaction_log add column if not exists llm_calls int;
alter table interaction_log add column if not exists prompt_tokens int;
alter table interaction_log add column if not exists completion_tokens int;
alter table interaction_log add column if not exists total_tokens int;
alter table interaction_log add column if not exists tool_timings jsonb;
alter table interaction_log add column if not exists model_version text;
alter table interaction_log add column if not exists route text;
alter table interaction_log add column if not exists session_id text;
create index if not exists interaction_log_session_idx
  on interaction_log(session_id, created_at);
-- PERSONAL DATA, despite living next to the public cache tables: user_input and final_response
-- hold the same content as `messages` (including "I hold 500 shares at ₹174" — the intent
-- extractor is built to parse exactly that). The publishable/anon key is meant to be safe to
-- expose, so leaving this table readable by it exposed every question every user ever asked.
-- RLS on + no policies => anon denied; db/client.py reaches it via the service-role key.
alter table interaction_log enable row level security;

-- ─── Agentic roadmap · Phase 0 · Memory ────────────────────────────────────────────────────
-- Per-user PORTFOLIO + preferences. PERSONAL DATA, so (like conversations/messages) RLS is ON
-- with no policies => the anon/publishable key is denied; the app reaches these ONLY via the
-- service-role client (db.client.get_supabase_admin). user_id = the login email, same as
-- conversations.user_id. Injected into the system prompt so every answer is personalised
-- (see orchestrator/model.py + db/portfolio.py). No LLM cost — just context.
create table if not exists portfolio (
  id bigserial primary key,
  user_id text not null,              -- login email
  symbol text not null,               -- NSE/BSE symbol (uppercased at the app layer)
  quantity numeric,                   -- shares held (optional)
  avg_buy_price numeric,              -- average buy price in ₹ (optional)
  added_at timestamptz default now(),
  unique(user_id, symbol)             -- one row per holding; re-adds upsert
);
create index if not exists portfolio_user_idx on portfolio(user_id);
alter table portfolio enable row level security;  -- no policies => service-role key only.
-- Phase-1 investment-thesis memory: WHY the holding was bought, so a later "should I still
-- hold X?" can diff the original thesis against today's data (see db/portfolio.py, system_prompt).
alter table portfolio add column if not exists thesis text;
alter table portfolio add column if not exists thesis_date timestamptz;

-- One row per user: risk tolerance / horizon / goal. Also injected into the prompt.
create table if not exists user_context (
  user_id text primary key,           -- login email
  risk_tolerance text,                -- 'low' | 'medium' | 'high'
  horizon text,                       -- e.g. 'long-term (5y+)', 'swing', 'short-term'
  goal text,                          -- free text (e.g. 'retirement', 'dividend income')
  notes text,
  updated_at timestamptz default now()
);
alter table user_context enable row level security;  -- no policies => service-role key only.

-- ─── Agentic roadmap · Phase 2 · Autonomous alerts ─────────────────────────────────────────
-- Proactive portfolio alerts generated OFF the chat path by data_pipeline/monitor.py (run in the
-- daily cron). Each row is a code-templated, real-indicator alert on a symbol the user holds —
-- analysis only, never a trade instruction (SEBI). PERSONAL DATA: RLS on, service-role only.
create table if not exists alerts (
  id bigserial primary key,
  user_id text not null,              -- login email (matches portfolio.user_id)
  symbol text not null,
  kind text not null,                 -- e.g. 'bearish_macd', 'weak_setup' — de-dupes re-runs
  message text not null,              -- human-readable, built from real market_scan numbers
  as_of_date date,                    -- the market_scan date the alert was derived from
  created_at timestamptz default now(),
  seen boolean default false,
  unique(user_id, symbol, kind, as_of_date)   -- one alert per condition per scan day
);
create index if not exists alerts_user_idx on alerts(user_id, created_at desc);
alter table alerts enable row level security;  -- no policies => service-role key only.

-- Accounts (Tailwind frontend). PERSONAL DATA: RLS on + deny anon; reached ONLY via the
-- service-role key. password_hash is pbkdf2_sha256 (see db/users.py).
--
-- EVERY login writes a row here, Google included. That is a security requirement, not
-- bookkeeping: `user_id` is the bare email across conversations/portfolio/alerts, so if Google
-- users left no trace, anyone could sign up with a Google user's address, pick their own
-- password, and inherit that person's entire history (nothing verifies an email at signup).
-- The row IS the claim on the address — db/users.create_user() refuses any email already here.
--   provider 'google'   — email verified by Google. password_hash is NULL; password login denied.
--   provider 'password' — email NOT verified by anyone. A later Google sign-in for the same
--                         address takes it over (Google proved ownership; we never did).
create table if not exists users (
  email text primary key,             -- lowercased; also the user_id used for conversations
  name text,
  password_hash text,                 -- 'pbkdf2_sha256$iterations$salt_hex$hash_hex'; NULL for google
  created_at timestamptz default now()
);
alter table users add column if not exists provider text default 'password';
alter table users alter column password_hash drop not null;   -- google rows carry none
alter table users enable row level security;  -- no policies => service-role key only.

-- User sessions + saved chats (Google- or password-login users). PERSONAL DATA: RLS on + deny
-- anon; the app reaches these ONLY via the service-role key (server-side). user_id = email.
create table if not exists conversations (
  id uuid primary key default gen_random_uuid(),
  user_id text not null,
  title text,
  created_at timestamptz default now(),
  updated_at timestamptz default now()
);
create index if not exists conversations_user_idx on conversations(user_id, updated_at desc);

create table if not exists messages (
  id bigserial primary key,
  conversation_id uuid references conversations(id) on delete cascade,
  role text,                          -- 'user' | 'assistant'
  content text,
  tools_called jsonb,
  interaction_id bigint,              -- links to interaction_log (feedback/analytics)
  created_at timestamptz default now()
);
create index if not exists messages_conversation_idx on messages(conversation_id, created_at);

alter table conversations enable row level security;  -- no policies => anon/publishable key is
alter table messages      enable row level security;  -- fully denied; service-role key bypasses RLS.
