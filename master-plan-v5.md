# Indian Stock Market AI — v5 Master Plan (Volume Analysis)

## Why volume matters, and the good news about adding it

Volume confirms price — a move on high volume is treated as more meaningful than the same move on thin trading, one of the oldest and most consistent principles in technical analysis. Two pieces of good news: raw volume has been sitting in `price_history` since v1 (the `volume` column was already there, just unused for this), and `pandas-ta` — already the library in use for RSI/MACD/moving averages — computes volume indicators the exact same way: `ta.obv()`, `ta.vwap()`, `ta.mfi()`, `ta.cmf()`. No new data source, no new dependency.

## What to add, ranked by impact

**Tier 1 — directly computable, immediate value**
1. **Volume-relative-to-average** — today's/recent volume vs. its own 20-day average. Simple, and one of the more genuinely informative signals here: unusual volume flags unusual interest before price necessarily reflects it
2. **OBV (On-Balance Volume)** — cumulative volume flow; a classic warning sign is price rising while OBV falls (buying pressure not actually confirming the move)
3. **Volume confirmation of candlestick patterns** (extends v2 Step 5) — a detected pattern on above-average volume is a materially stronger signal than the same pattern on thin volume. This should change how a pattern gets presented in the final answer, not sit as a footnote
4. **VWAP** — volume-weighted average price, the actual benchmark institutional desks trade against

**Tier 2 — combines price and volume for a sharper read**
5. **Money Flow Index (MFI)** — often described as a volume-weighted RSI, a sharper overbought/oversold read than RSI alone
6. **Chaikin Money Flow (CMF)** — buying vs. selling pressure over a window

**Tier 3 — risk/honesty framing, not a signal**
7. **Liquidity flag** — a stock with persistently low average volume gets an explicit caveat: wider spreads, harder to exit without moving the price yourself. This is a second, independent dimension of data quality alongside v3's price-history-length check — a stock can have five years of price history and still be too thinly traded for its technical signals to mean much

## Where this plugs into what's already built

- `features.py`: add Tier 1/2 indicators alongside the existing RSI/MACD/moving-average features — same file, same pattern as everything before it
- `get_prediction`'s technical snapshot: include volume-relative-to-average and OBV alongside RSI/MA — these are facts, not forecasts, so they belong with the rest of the numbers-shown-openly snapshot, not hidden
- Retrain with volume features included, recheck the reliability diagram — same discipline as every prior feature addition: keep it only if it actually improves calibration, not because it sounds thorough
- v2's candlestick pattern output: tag each detected pattern as volume-confirmed or volume-weak
- v3's data-sufficiency gate: extend to also check average volume, not just history length

## Build steps

**Step 1 — Volume features**
- [ ] Add `obv`, `vwap`, `mfi`, `cmf`, and volume-relative-to-average to `features.py`
- [ ] Done when: these values are computed for every symbol alongside the existing indicators

**Step 2 — Surface them honestly**
- [ ] Add OBV and volume-relative-to-average to `get_prediction`'s returned technical snapshot
- [ ] Done when: a final answer can say "volume today is 2.4× the 20-day average" as a real, checkable number

**Step 3 — Pattern confirmation**
- [ ] Tag each candlestick pattern detected in v2 Step 5 with volume-confirmed / volume-weak based on whether it occurred on above- or below-average volume
- [ ] Done when: "bullish engulfing pattern, volume-confirmed" is a real, distinguishable statement from an unconfirmed one

**Step 4 — Liquidity gate**
- [ ] Extend v3's data-sufficiency check to also flag persistently low average volume
- [ ] Done when: a thinly-traded stock gets an explicit liquidity caveat even if it has plenty of price history

**Step 5 — Retrain and recalibrate**
- [ ] Retrain the prediction models with volume features included
- [ ] Recheck reliability diagrams per horizon (and per sector, from v2 Step 4) — keep the features only where they measurably help
- [ ] Done when: you have real before/after calibration numbers, not just an assumption that "more features = better"