# Indian Stock Market AI — v3 Master Plan (Fixes, Accuracy, Features)

Builds on v1 (core system) and v2 (sector analysis + chart strategies). Ordered by priority, not by category — do these roughly top to bottom.

## Priority 0 — Fix: give the orchestrator memory

Not a new feature, a missing basic requirement. `ask()` currently starts a fresh `messages` list on every call, so a follow-up like "what about its fundamentals?" has no idea what "its" refers to.

- [ ] Keep the `messages` list alive per session instead of rebuilding it each call — `st.session_state.messages` in Streamlit is enough for personal use
- [ ] Add a `session_id` to `interaction_log` (already exists from the feedback-loop work) so conversation history can be reconstructed from Supabase, not just held in memory — Render's free tier restarts/cold-starts and would otherwise silently wipe an in-progress conversation
- [ ] Trim or summarize once a session gets long (e.g. after ~20 turns, condense older turns into a short summary, keep recent turns verbatim) rather than letting the context grow unbounded
- [ ] Done when: asking a follow-up question without repeating the stock name works correctly

```sql
alter table interaction_log add column session_id text;
```

## Accuracy improvements, ranked by leverage

**1. Market-regime context** (bigger gap than sector-relative was)
- [ ] Add Nifty 50 and India VIX as `instruments` rows (`instrument_type = 'market_index'`) — same pattern as v2's sector indices, reusing `price_history` directly, no new table
- [ ] Add `market_relative_momentum` to `features.py`: the stock's return minus Nifty 50's return over the same window, alongside v2's sector-relative version
- [ ] Add current India VIX level as context — high VIX changes how much weight a technical signal deserves
- [ ] Done when: `get_prediction`'s technical snapshot includes both sector-relative *and* market-relative standing, not just sector

**2. Data-sufficiency gating**
- [ ] Define a minimum history requirement per horizon (e.g. enough days for the longest lookback feature, such as the 200-day MA, to be real)
- [ ] If a symbol doesn't meet it, `get_prediction` returns an explicit "not enough history yet" status instead of a band computed on thin data
- [ ] Done when: asking about a stock listed 3 weeks ago gets an honest "too new to have a reliable technical read" instead of a confident-looking band

**3. Ensembling instead of one model per horizon**
- [ ] Train XGBoost, LightGBM, and a simple baseline (logistic regression on core features) per horizon
- [ ] Combine via averaging or a small stacking layer
- [ ] Recalibrate the *ensemble's* output, not just each individual model — averaging raw scores can shift calibration even if each input model was individually calibrated
- [ ] Done when: the ensemble's reliability diagram is at least as good as the best single model's, ideally better

**4. Backtesting segmented by market regime**
- [ ] Classify historical periods into bull / bear / sideways (e.g. via Nifty 50's own trend/drawdown pattern), not one continuous pooled split
- [ ] Validate and calibrate separately within each regime, extending v2's per-sector calibration check to also be per-regime
- [ ] Done when: you know whether the model's calibration holds up in a falling market, not just in the (likely mostly-rising) period it was probably built and eyeballed in

## New features, ranked by how directly they extend what's built

**1. Portfolio-level view** (completes the original Reliance-style use case properly)
- [ ] New `holdings` table: symbol, quantity, average cost
- [ ] New tool `get_portfolio_overview()`: aggregate sector exposure (reusing v2's sector tags), concentration risk, overlapping sector bets the user might not have noticed, overall unrealized P&L
- [ ] Done when: asking "how diversified am I really?" gets a real answer instead of requiring one stock at a time

```sql
create table holdings (
  id bigserial primary key,
  instrument_id int references instruments(id),
  quantity numeric,
  avg_cost numeric,
  added_at timestamptz default now()
);
```

**2. Earnings / corporate-action awareness**
- [ ] New `corporate_events` table, populated from NSE's free corporate announcements/results-calendar data (verify current free access when building — this specific endpoint is worth double-checking at build time)
- [ ] `get_prediction` and the final answer check for events falling inside the requested horizon and flag them explicitly (e.g. "earnings due in 3 days — treat this with extra caution")
- [ ] Done when: the system never silently predicts through an earnings date without saying so

```sql
create table corporate_events (
  id bigserial primary key,
  instrument_id int references instruments(id),
  event_type text,      -- 'earnings', 'agm', 'dividend', 'split'
  event_date date,
  unique(instrument_id, event_type, event_date)
);
```

**3. Honest handling of brand-new listings**
- [ ] Directly reuses the data-sufficiency gate above: when a symbol fails it, still answer using `get_fundamentals` and `search_news` (neither needs price history), but say plainly that the technical read isn't reliable yet
- [ ] Done when: a recent IPO still gets a useful, honest answer instead of either silence or a fabricated-looking band

## Deliberately not in this plan

- **Chart-image vision reading** — covered in v2: current multimodal models aren't reliable enough for this to be worth the accuracy trade-off yet
- **Alerts / push notifications** — a genuinely different piece of infrastructure (continuous monitoring, a delivery channel), not worth adding until everything above is solid