# Indian Stock Market AI — v2 Master Plan (Sector Analysis + Accuracy)

## What v1 already covers

Four tools (`get_price_history`, `get_prediction`, `get_fundamentals`, `search_news`) wired to Gemini via function calling, working for any NSE symbol on demand with Supabase as cache, calibrated predictions shown as a qualitative band (never a raw percentage) backed by real technical/fundamental numbers, and a feedback/calibration-tracking loop. v2 builds on top of this — nothing here replaces it.

## What's new in v2

1. **Sector-wise analysis** — a new tool, plus sector context added to existing ones
2. **Accuracy improvements** — sector-relative signals as real model inputs, not just display
3. **Wider, systematic coverage** — all of NSE's official sectors, not just a handful of large-cap names
4. **Chart-based technical strategies** — candlestick pattern detection and geometric pattern approximation, computed from data rather than read off images

## Research: how sector data actually works for Indian markets

NSE maintains roughly 15–20 official sectoral indices — Nifty Bank, Nifty IT, Nifty Auto, Nifty FMCG, Nifty Pharma, Nifty Private Bank, Nifty PSU Bank, Nifty Financial Services, Nifty Metal, Nifty Realty, Nifty Media, Nifty Healthcare, Nifty Oil & Gas, Nifty Energy, Nifty Chemicals, Nifty Consumer Durables, and more — each tracking a defined basket of stocks in that industry.

Two free data sources make this buildable:
- **Sector/constituent mapping:** NSE Indices Ltd. (niftyindices.com) publishes free CSV downloads per index (e.g. `ind_nifty500list.csv`, `ind_niftybanklist.csv`) listing every constituent's company name, symbol, ISIN, and industry classification. This is the free source for populating which sector each stock belongs to — no manual tagging needed.
- **Sector-level valuation:** NSE's own index-quote data (accessible via free tools like `nsetools`, or NSE's index API directly) already includes each sectoral index's own P/E, P/B, and dividend yield, updated live — the same way Screener already computes P/E for individual stocks, NSE already computes it for whole sectors. No custom aggregation math needed.

**Architectural shortcut worth using:** a sector index is just a price series like any stock. Rather than building a separate "sector model," add sector indices as rows in `instruments` (flagged by type) and reuse the *exact same* `get_price_history` / `get_prediction` pipeline from v1 against them. Sector analysis becomes mostly a data-population exercise, not a new subsystem.

## Schema additions (migrations on top of v1)

```sql
alter table instruments add column instrument_type text default 'stock';  -- 'stock' or 'sector_index'

create table sector_index_history (
  id bigserial primary key,
  sector text not null,               -- e.g. 'NIFTY BANK', 'NIFTY IT'
  date date not null,
  close numeric,
  pe_ratio numeric,
  pb_ratio numeric,
  dividend_yield numeric,
  unique(sector, date)
);
```

## New tool: `get_sector_overview(sector)`

| Returns | Backed by |
|---|---|
| Recent index performance (e.g. 1-week/1-month % change), index-level P/E and P/B vs. its own historical range, a qualitative band for the sector's own near-term direction, and the top constituent movers | `sector_index_history` (from NSE index-quote data) + the same calibrated model from v1 Step 2, run against the sector index's own price series instead of a single stock |

Same rule as v1 carries over unchanged: no forecast percentage, ever — just the band, plus the real index-level numbers behind it.

## Enhancing the existing tools with sector context

- **`get_fundamentals(symbol)`**: now also returns the stock's sector and a one-line relative-valuation note — e.g. "P/E 22.4 vs. Nifty Bank's sector P/E of 26.1" — sourced the same way as the stock's own P/E, just pointed at the sector index instead
- **`get_prediction(symbol, horizon)`**: add **sector-relative momentum** as a genuine model input — the stock's return minus its sector index's return over the same window. This is a well-established factor (relative strength / sector rotation — capital genuinely does rotate between sectors across the economic cycle, and a stock outperforming its own sector is a different signal than a stock merely rising with its whole sector). This is an actual accuracy improvement, not a cosmetic addition — it gives the model information "is this stock XYZ or is its whole sector doing this" that raw price alone can't provide

## Chart-based technical strategies

"Reading the chart" mostly breaks down into things that don't actually need vision:

**Candlestick patterns — pure math, already solved.** `TA-Lib`'s pattern-recognition module has 60+ functions (`CDLDOJI`, `CDLENGULFING`, `CDLHAMMER`, `CDLHARAMI`, `CDLMORNINGSTAR`, `CDLEVENINGSTAR`, and more) that detect classic candlestick patterns directly from OHLC relationships — no chart image involved. These slot into `features.py` alongside RSI and moving averages, and get returned in `get_prediction`'s technical snapshot the same way, giving the LLM a real, checkable pattern name instead of vague "the chart looks bullish" language.

**Geometric patterns (trendlines, support/resistance, head-and-shoulders) — approximate algorithmically, not visually.** These are inherently fuzzier even for human chartists — their boundaries aren't standardized the way candlestick rules are — but detecting local price peaks/troughs and fitting trendlines through them is still more reliable than a vision model guessing from a picture. Worth adding as a second-tier feature once candlestick patterns are working, not before.

**Why not just show the AI a chart image and let it read it, since it's tempting:** a 2026 benchmark study on multimodal LLMs and chart reading found they reliably reconstruct chart structure but struggle with precise value recovery, frequently miscounting values. Since `get_price_history` and `features.py` already produce exact numbers, having the model read the same information off a picture instead would be strictly less accurate, not an upgrade. Free chart-image sources do exist if wanted — TradingView's free embeddable widgets for showing the *person* a chart in your UI, or a service like chart-img.com for capturing chart screenshots via API — but the right use for those is a human looking at the chart, not the model deriving its analysis from a picture of it.

**If chart-image reading ever gets added anyway:** treat it as a supplementary, clearly-labeled sanity check layered on top of the real numeric analysis, never a replacement for it — the same no-false-precision discipline already built into the probability band applies here too.

## Build steps

**Step 1 — Sector data foundation**
- [ ] Download and parse the free niftyindices.com constituent CSVs, populate `instruments.sector` and `instruments.instrument_type` for every symbol touched so far
- [ ] Add the ~15–20 major sector indices themselves as `instruments` rows (`instrument_type = 'sector_index'`)
- [ ] Backfill `sector_index_history` for each, same pattern as v1's price backfill
- [ ] Done when: every stock in your system has a real sector tag, and every sector index has its own price + valuation history

**Step 2 — `get_sector_overview`**
- [ ] Reuse v1's `infer.py` pipeline against sector index price series — same calibration approach, same band table, same "no percentage" rule
- [ ] Wire the tool in
- [ ] Done when: asking about "the banking sector" returns a real band plus real index P/E — not just a list of bank stocks

**Step 3 — Sector-relative features**
- [ ] Add relative-momentum as a new feature in `features.py`, retrain `get_prediction`'s models with it included
- [ ] Re-run calibration (reliability diagrams) with the new feature — confirm it actually improves calibration/accuracy before keeping it; if it doesn't, don't keep it just because it sounds sophisticated
- [ ] Extend `get_fundamentals` to add the one-line sector-relative valuation note
- [ ] Done when: a stock's answer naturally references how it's doing versus its own sector, backed by real numbers on both sides

**Step 4 — Calibration, now segmented by sector**
- [ ] Extend Loop 2 (from v1) to check calibration *per sector*, not just in aggregate — a model can be well-calibrated for, say, IT stocks while being off for Realty, since volatility and typical drivers differ by sector
- [ ] Recalibrate or retrain per-sector if a specific sector's reliability diagram looks off, rather than assuming one global calibration fits everything
- [ ] Done when: you have a real answer to "is this model actually reliable for every sector, or just some of them"

**Step 5 — Candlestick pattern detection**
- [ ] Add TA-Lib's candlestick pattern functions to `features.py`, run against every symbol's cached price history
- [ ] Return any detected pattern as part of `get_prediction`'s technical snapshot, alongside RSI and moving averages
- [ ] Include the most relevant patterns as model features too, retrain, recheck calibration the same way as Step 3
- [ ] Done when: the model can say "bullish engulfing pattern formed 2 days ago" as a real, checkable fact — not vibes

## On "wider finance sector" coverage

Taking this as: systematic coverage of all of NSE's official sectors (not just Nifty 50 names), which is what Steps 1–4 above deliver. Going further — adding macro indicators like repo rate, crude oil price, or USD/INR as sector-sensitivity context (e.g. IT's exposure to the rupee, energy's exposure to crude) — is a reasonable next direction, but a v3 one: it's a genuinely different data problem (macro time series, not equity data) and is worth tackling once v2's sector foundation is solid, not before.