# Indian Stock Market AI — Master Plan (Free Stage), v2

## The core idea, stated plainly

Yes — this is completely buildable, and this is the cleanest way to think about it:

**Your "model" is not Gemini alone. It's Gemini + a system prompt + a set of tools, wired together in a loop — exactly the pattern in the corrected code example.** That whole construct is your Indian-stock-market-specific model. Gemini's weights never change. What makes it *yours* is which tools it has access to and what real data those tools return.

Everything else below — the database, the data pipeline, the prediction engine — exists for one reason: to make those tools return real answers instead of dummy ones.

## The model, as a pattern

```python
SYSTEM_PROMPT = "You are an expert Indian stock market analyst. Use your tools to answer factually."

tools = [get_price_history, get_prediction, search_news, get_fundamentals]

def ask(user_input):
    # 1. Send the message + tool definitions to Gemini
    # 2. If Gemini asks to call a tool, run the real Python function
    # 3. Feed the result back to Gemini
    # 4. Repeat until Gemini gives a final answer instead of another tool call
    ...
```

This loop — extended to check for *any* of the four tools below, not just one — is the whole model. (The example file from earlier already shows the exact mechanics for one tool; extending it to four is a small change, not a new concept.)

## The four tools, and what has to exist behind each one

| Tool | What it returns | What has to be built behind it | Works for |
|---|---|---|---|
| `get_price_history(symbol)` | Recent OHLCV candles | `openchart` fetched live for whatever symbol is asked, cached into Supabase `price_history` | Any NSE-listed symbol |
| `get_prediction(symbol, horizon)` | A qualitative band (e.g. "Likely to rise") *plus* the actual technical indicator values behind it (RSI, moving averages, MACD state) — real, verifiable numbers, just never a forecast percentage | A separate XGBoost model per horizon, calibrated against held-out history and mapped to a band; the same indicator values that feed the model are returned alongside it | Any symbol with enough price history to compute indicators |
| `search_news(symbol)` | Relevant recent headlines | Free news source queried live by company name, embedded on the fly, cached into `news_items` | Any symbol — large-caps return far more than thinly-covered small-caps |
| `get_fundamentals(symbol)` | P/E, ROE, revenue, etc. | Screener.in looked up live per symbol instead of pre-exported, cached into `fundamentals` | Any symbol Screener covers (most listed companies) |

`get_prediction` is the only genuinely "ML" piece here — and the only tool allowed to make any forward-looking claim at all. The other three return facts (prices, headlines, ratios), never predictions. The LLM explains the band and its reasoning; it never invents a number, and never states a percentage even when the underlying model has one.

### How `get_prediction` avoids false precision

The calibrated probability still gets computed internally — that rigor is what makes the band honest — but only the band is ever shown:

| Calibrated probability (internal only) | Band shown |
|---|---|
| ~90%+ | Very likely |
| ~65–90% | Likely |
| ~35–65% | Roughly an even chance |
| ~10–35% | Unlikely |
| <~10% | Very unlikely |

Given the realistic accuracy discussed below, expect most real answers to land in "Roughly an even chance" or the low end of "Likely" — that's honest, not disappointing. A rare "Very likely" is worth paying attention to precisely because it's rare.

**Important distinction — "no percentage" only means no fabricated forecast score.** RSI, moving averages, MACD state, P/E, ROE, revenue growth — these are current facts computed from real data, not predictions about the future. Hiding those would just make the system a less trustworthy black box. `get_prediction` and `get_fundamentals` should both return their real underlying numbers, and the final answer should cite them directly so the user can verify every figure themselves — the only thing that stays deliberately qualitative is the forward-looking band itself, because that's the one genuinely uncertain part.

## What a good final answer looks like

Putting this together for the Reliance example from earlier:

> **View: Roughly an even chance of rising over the next 6 months, leaning slightly positive**
>
> **Technical snapshot:** Current price ₹2,934 (vs. your ₹3,000 average — currently -2.2%). RSI(14): 28.4, oversold territory. Price is above both the 50-day (₹2,870) and 200-day (₹2,790) moving averages. MACD showed a bullish crossover 3 days ago.
>
> **Fundamental snapshot:** P/E 22.4 vs. its own 5-year average of 26.1 — cheaper than its historical norm. ROE 9.8%, revenue growth 6.2% YoY.
>
> **Recent news:** [2–3 real headlines from `search_news`]
>
> **Bottom line:** Technicals lean mildly positive short-term, fundamentals suggest reasonable value relative to history — but nothing here is a guarantee, and six months is long enough for this picture to change.

Every number in that answer is real and independently checkable — that's what `get_prediction` and `get_fundamentals` are built to support. The band is the only deliberately soft part, because it's the only genuinely uncertain part.

**The key shift from v1:** nothing is pre-loaded for a fixed list anymore. Each tool fetches live for whatever symbol the user actually asks about, then caches the result in Supabase so that symbol is fast the next time. This is also what keeps "any stock" free — you're never bulk-loading thousands of symbols nobody asks about, only the ones people actually query.

## Stack (unchanged, still the free-first picks)

| Piece | Choice | Cost |
|---|---|---|
| Prices | `openchart` | Free |
| News | Free RSS / NewsAPI free tier | Free |
| Fundamentals | Screener.in manual export | Free |
| Database | Supabase (Postgres + pgvector) | Free |
| Features/model | pandas-ta + XGBoost | Free |
| Backtesting | `backtesting.py` | Free |
| Orchestrator model | Gemini API (Flash, free tier) | Free |
| Backend | FastAPI on Render free tier | Free |
| Scheduling | GitHub Actions (public repo = unlimited) | Free |
| Frontend | Streamlit Community Cloud | Free |

## Where the numbers actually come from

Two very different kinds of "third-party" here — worth keeping straight as you build.

**Technical indicators — no third-party service, just a local library.** Once you have OHLCV price data from `get_price_history`, every indicator (RSI, MACD, moving averages, Bollinger Bands) is pure math computed on your own machine via `pandas-ta` — free, open-source, pip-installed, no API key, no account, no ongoing cost:
```python
import pandas_ta as ta
df['rsi_14'] = ta.rsi(df['close'], length=14)
df['ma_50']  = ta.sma(df['close'], length=50)
df['ma_200'] = ta.sma(df['close'], length=200)
```
(`TA-Lib` is the other well-known option here, but it has C-library install headaches `pandas-ta` doesn't — stick with `pandas-ta`.)

**Fundamental ratios — this genuinely needs a third-party data source.** A company's actual revenue, profit, or book value can't be derived from price data — it only exists because the company filed it. Screener.in already computes the standard ratios for you (P/E = price ÷ EPS, ROE = net profit ÷ shareholders' equity, ROCE = EBIT ÷ capital employed), so `get_fundamentals` is reading already-calculated numbers off Screener, not deriving them from raw filings yourself. No custom ratio-calculation code needed for the metrics already in this plan.

## Database schema (backs the four tools)

```sql
create table instruments (
  id serial primary key,
  symbol text unique not null,
  name text,
  sector text
);

create table price_history (
  id bigserial primary key,
  instrument_id int references instruments(id),
  date date not null,
  open numeric, high numeric, low numeric, close numeric, volume bigint,
  unique(instrument_id, date)
);

create table fundamentals (
  id bigserial primary key,
  instrument_id int references instruments(id),
  period text not null,
  pe_ratio numeric, roe numeric, revenue numeric, net_profit numeric,
  unique(instrument_id, period)
);

create extension if not exists vector;
create table news_items (
  id bigserial primary key,
  instrument_id int references instruments(id),
  title text, content text, source text, published_at timestamptz,
  embedding vector(768)              -- pgvector stores/searches this; a separate embedding call
                                      -- (e.g. Gemini's embedding model, requesting 768-dim output
                                      -- via output_dimensionality) is what creates it — the two
                                      -- numbers must match exactly or inserts will fail
);

create table predictions (
  id bigserial primary key,
  instrument_id int references instruments(id),
  as_of_date date not null,
  horizon text not null,              -- '5d', '6m', etc. — each horizon is its own model
  predicted_direction text,
  raw_score numeric,                  -- model's raw output before calibration (internal only, never shown)
  calibrated_probability numeric,     -- real-world frequency after calibration (internal only, never shown)
  confidence_band text,               -- qualitative band actually shown to the user, derived from calibrated_probability
  model_version text,
  actual_outcome text,
  unique(instrument_id, as_of_date, horizon)
);
```

## Repository structure

```
stock-ai-prototype/
├── .github/workflows/
│   └── daily_pipeline.yml       # refreshes already-cached symbols + keeps Supabase alive (new symbols are fetched on demand)
├── data_pipeline/
│   ├── ingest_prices.py         # backs get_price_history
│   ├── ingest_news.py           # backs search_news
│   └── ingest_fundamentals.py   # backs get_fundamentals
├── prediction_engine/
│   ├── features.py
│   ├── train.py
│   ├── infer.py                 # backs get_prediction
│   └── model.pkl
├── orchestrator/
│   ├── tools.py                 # the four functions, calling Supabase
│   └── model.py                 # the system prompt + tool-calling loop = "the model"
├── backend/
│   └── main.py                  # FastAPI wrapper around orchestrator.model.ask()
├── frontend/
│   └── app.py                   # Streamlit chat UI
├── db/schema.sql
├── requirements.txt
└── .env.example
```

## Build order — one tool at a time

Build the model with zero tools first, then add one tool at a time. It's a working (if limited) model from day one, and gets more capable with each step — rather than a big pile of infrastructure with nothing to show until the very end.

**Step 0 — Bare orchestrator**
- [ ] Gemini API key from Google AI Studio
- [ ] The chat loop from the example file, working with zero tools
- [ ] Done when: it chats normally, no bugs, no tools yet

**Step 1 — `get_price_history`**
- [ ] Supabase project + `price_history` table
- [ ] `openchart` lookup function: fetch on demand for whatever symbol is requested, upsert into Supabase as a cache
- [ ] Wire the tool into the orchestrator
- [ ] Done when: asking about RELIANCE *and* a random mid-cap you never pre-loaded both return real numbers

**Step 2 — `get_prediction` (calibrated, multi-horizon)**
- [ ] `features.py` (pandas-ta indicators, kept relative/normalized so they mean the same thing on any stock)
- [ ] Split historical data three ways: train / calibration / test — not just train/test
- [ ] `train.py`: one model per horizon (start with `5d` and `6m` as two separate models), each trained on a broad sample (e.g. Nifty 500 history, not a handful of names) so it generalizes — walk-forward validated
- [ ] Calibrate each model's raw output against the calibration set (`sklearn.calibration.CalibratedClassifierCV`) so its stated probability matches real historical frequency
- [ ] Check with a reliability diagram, not just accuracy — confirm the "~80%" bucket actually resolved positive ~80% of the time historically; recalibrate if not
- [ ] `infer.py`: computes features on demand for whatever symbol + horizon is asked, runs the matching calibrated model, and maps the result to a qualitative band (table above) — returns the band *and* the real indicator values used (RSI, moving averages, MACD state), since those are facts worth showing, not the forecast score itself
- [ ] Wire the tool in
- [ ] Done when: a stock outside your original test set still gets a real band backed by a real calibrated number underneath — and you, privately, know from the reliability diagram exactly how much to trust it
- [ ] Expect the honest underlying numbers to be modest: high-50s–mid-60s% on the best 6-month calls, not 80%+. Sustained 80%+ accuracy on 6-month individual-stock direction is a lookahead-bias bug to hunt for, not a result to trust

**Step 3 — `search_news`**
- [ ] News lookup function: query a free source live by company name, embed the results, cache into `news_items`
- [ ] Add a freshness check (skip re-fetching if you already have recent news cached for that symbol) — this is what keeps you inside free news-API request quotas once "any stock" means unpredictable query volume
- [ ] Wire the tool in
- [ ] Done when: answers cite real recent headlines for both a large-cap and a stock you didn't expect to be asked about

**Step 4 — `get_fundamentals`**
- [ ] Lookup function per symbol against Screener.in (rather than a one-time manual export for a fixed list), cached into `fundamentals`
- [ ] Wire the tool in
- [ ] Done when: the model can discuss real P/E, ROE, etc. for a symbol you pick on the spot, not just your original shortlist

**Step 5 — Automate and expose**
- [ ] GitHub Actions daily cron (also pings Supabase to prevent the free-tier pause)
- [ ] Wrap `orchestrator/model.py` in FastAPI
- [ ] Streamlit frontend calling the FastAPI backend
- [ ] Deploy: backend → Render free tier, frontend → Streamlit Community Cloud
- [ ] Done when: a public URL works end-to-end for a stranger

## What stays true regardless of how it's framed

- No fine-tuning — not needed, and not even available on Gemini's free tier right now (only on the paid, GCP-billed Gemini Enterprise Agent Platform)
- Analysis only at this stage, no auto-placed trades — so SEBI's algo-trading rules don't apply yet
- Any NSE-listed symbol is answerable — not a fixed list. Data is fetched live and cached rather than pre-loaded, which is also what keeps this free (you're never bulk-loading thousands of symbols nobody asks about)
- Coverage quality still varies by symbol: large-caps get rich price history, news, and fundamentals; thinly-traded micro-caps come back with a real but sparser answer, because that's genuinely what free sources have for them
- The first-ever question about a brand-new symbol is a little slower (that's the live fetch); every question after that is fast (that's the cache)
- No *forecast* percentage ever reaches the user — `get_prediction` maps its calibrated probability to a qualitative band internally. Everything else (RSI, moving averages, P/E, ROE, growth rates) is a current fact, not a forecast, and should always be shown with real numbers so the user can verify it independently

## Improving the system over time

Two separate loops here — don't conflate them, they're fixed by completely different work.

**Loop 1 — does it understand what the user means?** (system-prompt/intent problem)
- [ ] Add an `interaction_log` table: `user_input`, `extracted_intent` (jsonb), `tools_called` (jsonb), `final_response`, `feedback`
- [ ] Add an intent-extraction step before the main tool loop — a structured-output call that pulls out symbols mentioned, question type (price/prediction/news/fundamentals/hold-or-sell/general), tone (neutral/concerned/urgent), and — when mentioned — the user's cost basis and the actual time horizon they care about, so `get_prediction` gets called with the horizon that matches the question instead of defaulting to short-term
- [ ] Add a thumbs up/down (plus an optional "what did I get wrong?" box) in the Streamlit frontend, saved to `feedback`
- [ ] Weekly: read the logged misunderstandings yourself and make targeted fixes — a few-shot example in the system prompt for a query pattern it botched, a symbol-alias entry ("HDFC Bank" → `HDFCBANK`) for name-resolution misses, a clearer tool description if it called the wrong tool
- [ ] Do **not** auto-edit the system prompt on every message — an unsupervised, continuously self-mutating prompt has no human check, and mistakes compound. Human-reviewed, periodic, batched updates are the safe version of "self-improving."
- Tone detection should change *how* something is said, never *what* the numbers say — softening an accurate warning because someone sounds anxious is worse than the discomfort of the truth.

**Loop 2 — is the actual prediction correct?** (ML problem, unrelated to the LLM/prompt)
- [ ] Backfill `actual_outcome` in the `predictions` table a few days (or months, for the `6m` horizon) after each prediction
- [ ] Monthly: compare `predicted_direction` vs `actual_outcome` for your real accuracy number, per horizon
- [ ] Also recheck calibration periodically, not just directional accuracy — a model can stay right about direction while its stated confidence quietly drifts out of alignment with reality
- [ ] Retrain `train.py` as more data accumulates or when accuracy/calibration drifts — this, not the system prompt, is what actually improves prediction quality

## After this stage

Add the ₹500/month Zerodha Kite Connect subscription for real-time and deeper historical data, expand the universe, consider intraday granularity. The four-tool model doesn't change shape — `get_price_history` just starts pulling from a better source.