# Amicyt — v6 Master Plan (Alerts, Risk, Comparison, Funds, Transparency)

Rate limits are no longer the constraint. This plan assumes the paid tier and focuses purely on
what makes the product better. Ordered by build sequence, not importance — the transparency page
is genuinely the cheapest win here and probably belongs first.

## Ground rule before any of this: a policy on further accuracy-chasing

Five inputs tested, five rejected, AUC ≈ 0.516. That's not a string of bad luck — it's the honest
ceiling for this problem, and it matches decades of market-efficiency literature. None of the five
features below are about improving direction accuracy further. If a sixth candidate input ever
gets proposed after this plan, the bar has to be set *before* looking at the result: state the
required calibration improvement in advance, on a held-out period, not after seeing the number.
Testing enough candidates eventually produces a false positive by chance alone — that's the actual
risk now, not a lack of ideas.

---

## 1. Transparency page — cheapest win, do it first

The honest numbers already exist internally (rule 6, `BUGS.md`, the rejected-features list). None
of it is user-facing. Most competing fintech-AI tools hide exactly this kind of thing; surfacing it
is a real trust differentiator for anyone sophisticated enough to be suspicious of confident AI —
which is the audience worth keeping.

- [ ] New tool `get_methodology()` — no arguments, returns the real walk-forward AUC, the five
  rejected inputs with one-line reasons each, and a plain-language explanation of why bands are
  shown instead of percentages
- [ ] Recognize "how accurate are you really" / "how does this work" as a routed intent in
  `router.py` that exposes this tool without needing the full 9-tool set
- [ ] A static `/methodology` page in `frontend/web/` for anyone who wants it without asking
- [ ] Optional, once the above is live: expose `verify.py`'s audit trail per-answer — a "show your
  work" expand showing the raw tool payloads a given answer was checked against
- [ ] Done when: asking the assistant about its own reliability gets the real number, not a dodge

---

## 2. Comparative reasoning — also fixes a real architectural limit

Right now comparing 3 stocks means the LLM calls single-symbol tools 3+ times inside the same
≤10-iteration loop budget — expensive and fragile, not just slower. A dedicated batch tool is a
correctness fix as much as a feature.

| Tool | Returns | Backed by |
|---|---|---|
| `compare_symbols(symbols, aspects=None)` | A structured side-by-side table (valuation, quality, momentum, value-screen pass count) for 2–5 symbols in one call | The same per-symbol fetchers already in `data_pipeline/`, batched into a single tool response instead of N round-trips |

- [ ] Implement `compare_symbols` in `orchestrator/tools.py`, reusing existing fetch/cache logic
  per symbol internally rather than duplicating it
- [ ] Update `router.py` so a comparison question routes here directly instead of letting Gemini
  discover it needs multiple single-symbol calls
- [ ] `resolve.py` runs for every symbol in the list before any fetch, same as today — ambiguous
  names still get asked about, not guessed
- [ ] Done when: "compare INFY and TCS" resolves in one or two tool calls instead of four-plus, and
  extends cleanly to a stock-vs-fund comparison once section 4 lands

---

## 3. Alerts

`db/alerts.py` already exists as a placeholder — this section proposes what goes in it. Every
alert type here is a fact crossing a threshold, never a forecast — that's what keeps this
consistent with rule 3 (no manufactured lean). "AI thinks it's going up" is explicitly not a
notification this system sends.

```sql
create table alerts (
  id bigserial primary key,
  user_id text not null,
  instrument_id int references instruments(id),
  alert_type text not null,   -- 'price_cross', 'value_screen_change', 'volume_anomaly', 'rsi_threshold', 'portfolio_concentration'
  condition jsonb not null,   -- e.g. {"direction": "above", "level": 3000}
  status text default 'active',   -- 'active', 'triggered', 'dismissed'
  created_at timestamptz default now(),
  triggered_at timestamptz
);
```

- [ ] Reconcile this schema with whatever's already stubbed in `db/alerts.py`
- [ ] Alert types to start with: price crosses a level, value-screen pass count changes, volume
  anomaly (already computed and shipping as a display-only fact — this is its first real use as
  more than decoration), RSI entering overbought/oversold, portfolio concentration exceeding a
  threshold
- [ ] Extend `data_pipeline/run_daily.py`'s existing cron job to check active alerts against
  freshly-cached data and flip `status` to `triggered` — reuses the job that already exists rather
  than standing up a second one
- [ ] Delivery: email, since email+password auth already exists — a free-tier transactional email
  provider (e.g. Resend's free tier) is the practical choice; research the current best option at
  build time rather than assuming one
- [ ] Done when: setting a price alert on a portfolio holding actually emails you when it fires,
  end to end, no manual checking

---

## 4. Mutual funds

AMFI publishes free daily NAV data for 18,000+ schemes with history back to 2008, no
authentication required, and free wrapper APIs already sit on top of it — this is genuinely as
accessible as the equity data already in use. Worth adding for reach as much as capability: more
retail Indian investors interact with mutual funds day-to-day than pick individual stocks, and
nothing in the current 9 tools touches that.

```sql
alter table instruments add column instrument_type set default 'stock';
-- 'mutual_fund' becomes a third valid value alongside 'stock' and the existing index types

create table fund_details (
  id bigserial primary key,
  instrument_id int references instruments(id),
  amfi_code text unique,
  category text,        -- e.g. 'Large Cap', 'Debt', 'ELSS'
  expense_ratio numeric,
  cagr_3y numeric,
  cagr_5y numeric,
  unique(instrument_id)
);
```

| Tool | Returns | Backed by |
|---|---|---|
| `get_fund_overview(scheme)` | NAV, category, expense ratio, 3y/5y CAGR | AMFI NAV feed via a free wrapper API → `fund_details` |

- [ ] Because `holdings`/portfolio already key off `instrument_id`, not a stock-specific field,
  fund holdings should slot into `get_portfolio_overview` with no structural change there —
  confirm this rather than assume it
- [ ] `get_value_score`'s Graham criteria don't transfer to funds (funds don't have a P/E in the
  same sense) — funds need their own, different screen: expense ratio thresholds, category
  consistency, tracking error for index funds. Don't force-fit the equity screen onto this
- [ ] Real differentiator once both exist: holdings-overlap detection — "3 of your funds already
  hold Reliance, which you also own directly" — genuinely something existing single-purpose tools
  (Screener, fund-only trackers) don't do
- [ ] Done when: a fund and a stock can appear in the same portfolio answer, with real overlap
  called out, not just listed separately

---

## 5. Volatility / risk estimation — a second, more tractable prediction target

Direction is near its honest ceiling (section 0). Volatility is a different problem with better
empirical grounding — volatility clustering (calm periods and turbulent periods each tend to
persist) is one of the more replicated findings in empirical finance, unlike short-term direction.
This deserves the exact same skepticism and testing discipline as the five rejected direction
features, not an assumption that it'll work because the theory sounds better.

```sql
create table volatility_predictions (
  id bigserial primary key,
  instrument_id int references instruments(id),
  as_of_date date not null,
  horizon text not null,
  volatility_band text,             -- 'elevated' / 'typical' / 'subdued'
  raw_score numeric,                -- internal only, same discipline as predictions.raw_score
  calibrated_probability numeric,   -- internal only
  model_version text,
  actual_realized_vol numeric,      -- filled in after the fact, for calibration tracking
  unique(instrument_id, as_of_date, horizon)
);
```

- [ ] `prediction_engine/`: new target — realized volatility over the horizon, computed from
  historical price data as the label, same walk-forward split discipline as the direction models
- [ ] Same calibration requirement as everything else in this system: reliability diagram before
  it ships, banded output, no raw percentage
- [ ] New tool `get_risk_profile(symbol, horizon)`, or extend `get_prediction`'s existing response
  to carry a second band alongside direction — decide based on whether they're usually asked about
  together or separately once the model exists
- [ ] Done when: there's an honest calibration number for this exactly like AUC ≈ 0.516 exists for
  direction — and if it's not actually better calibrated than a naive baseline, it gets written up
  as rejected, the same way the five before it were