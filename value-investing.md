# Indian Stock Market AI — v4 Master Plan (Value-Investing Methods Extraction)

## The extraction workflow — one-time task, not a running system component

- [ ] A single Claude Code session, with the PDF as input, produces exactly two kinds of output: (a) short notes on each computable method/threshold, written fresh in your own words, and (b) executable code implementing the formulas
- [ ] The PDF is not saved, chunked, or embedded anywhere the running system touches. Once this session ends, the book isn't part of the architecture — only the resulting notes and code are
- [ ] This is a different shape from RAG, not a safer version of it: nothing about the book persists or gets retrieved live; the extraction happens once, the outputs are original work product from that point on

## What to extract, ranked by actual impact

**Tier 1 — directly computable, plugs straight into what already exists**
1. Graham Number: `√(22.5 × EPS × Book Value per Share)` — an implied fair-value ceiling
2. Defensive-investor screen: P/E ≤ 15× average 3-year earnings, P/E × P/B ≤ 22.5, current ratio ≥ 2, multi-year record of positive earnings and consistent dividends
3. Earnings stability: count of consecutive years with positive earnings, computable from the `fundamentals.period` rows already being collected

New tool:

| Tool | Returns | Backed by |
|---|---|---|
| `get_value_score(symbol)` | Graham Number, pass/fail on each defensive criterion, count passed | Pure arithmetic on `fundamentals` data already in the schema — same category as RSI, no new data source needed |

**Tier 2 — computable, but needs data not currently pulled**
4. Net-Net (NCAV) screening — buying below net current asset value — needs current assets and total liabilities, which `fundamentals` doesn't store yet (only P/E, ROE, revenue, net profit)
5. Growth-adjusted intrinsic value: `EPS × (8.5 + 2g)` — computable, but sensitive to the growth-rate assumption `g`, and worth noting Graham himself cautioned against leaning on it too heavily. If added, it needs the same treatment as the probability band: shown as one input with its growth assumption made explicit, never presented as a definitive fair value

**Tier 3 — extends the portfolio feature already planned in v3**
6. Diversification guidance (a minimum number of holdings, avoiding over-concentration in one sector) becomes an actual rule inside `get_portfolio_overview`, using sector tags v2 already populates

**Tier 4 — qualitative, belongs in the system prompt, not the model**
7. Margin of safety as a mindset, not overreacting to short-term price swings, sticking to businesses you understand — write a short paragraph in your own words for the system prompt. Not a formula, not model input, and this is exactly the category where paraphrasing into your own framing (rather than quoting) is both the safe and the correct move

## Schema additions

```sql
alter table fundamentals add column current_assets numeric;
alter table fundamentals add column current_liabilities numeric;
alter table fundamentals add column total_liabilities numeric;
-- nullable: not every data source will have these, Tier 2 features degrade gracefully when absent
```

## Build steps

**Step 1 — Extraction session (one-time)**
- [ ] Claude Code + the PDF → write up Tier 1–4 items above in your own words, with the exact formulas
- [ ] Done when: you have a notes document and no further need to reference the PDF from within the running system

**Step 2 — `get_value_score` (Tier 1)**
- [ ] Implement Graham Number + defensive-criteria checks as a pure function over existing `fundamentals` rows
- [ ] Wire it in as a fifth tool alongside `get_price_history`, `get_prediction`, `get_fundamentals`, `search_news`
- [ ] Done when: asking about any stock can return "passes 4 of 5 defensive criteria, Graham Number ₹X vs current price ₹Y" as a real, checkable fact

**Step 3 — Diversification rule (Tier 3)**
- [ ] Add a minimum-holdings / sector-concentration check to `get_portfolio_overview` from v3
- [ ] Done when: the portfolio tool can say *why* a portfolio is under-diversified, not just that it is

**Step 4 — NCAV + intrinsic value estimate (Tier 2, optional/stretch)**
- [ ] Gate this on actually finding a free source for current assets/liabilities at the per-stock level — confirm before building, since Screener's usual export may not include this granularity
- [ ] If built, the growth-rate assumption behind the intrinsic-value formula must always be shown alongside the result, never hidden inside a single number
- [ ] Done when: it's either built with its assumptions visible, or explicitly skipped because the data isn't reliably available for free

## What doesn't happen, as a standing reminder

- No chunking or embedding of the actual book text into the running system, ever
- No reproduction of Graham's sentences, attributed or not — only the formulas and ideas, which were never his to copyright in the first place