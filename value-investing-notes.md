# Value-investing notes — the computable methods

> The extraction deliverable named in `value-investing.md` Step 1. Written fresh: formulas,
> thresholds, and an honest note on what each is worth. No text from the book is reproduced,
> stored, chunked or embedded anywhere the running system touches. Once this file existed, the
> PDF stopped being part of the architecture — the code below points here, never at the book.
>
> Implemented in `data_pipeline/value_score.py` (the arithmetic) and surfaced by
> `orchestrator/tools.get_value_score` (the tool). Nothing here is a model input — see
> "Why none of this is a feature" at the bottom.

## The one-line idea

Graham's defensive screen asks a different question from everything else in this repo. The
prediction engine asks *which way is this going?* — and answers honestly that it mostly doesn't
know. The value screen asks *what am I paying, against what the business has actually earned?*
That question has a checkable answer, and it needs no forecast at all. It is a **fact tool**, in
the same category as RSI: arithmetic over real figures, every one of them verifiable on Screener's
own page.

## Tier 1 — the computable core (SHIPPED)

### Graham Number

```
graham_number = √(22.5 × EPS × book value per share)
```

The implied **ceiling** a defensive buyer would pay — the price at which `P/E × P/B` lands exactly
on 22.5. It is not a fair value, not a target, and not a forecast. Above it, you are paying more
than the defensive standard allows; below it, you are not.

**Undefined for a loss-maker.** A negative EPS (or negative book value) puts a negative number
under the square root. There is no "adjusted" answer to reach for here: the formula simply does not
apply to a company that hasn't earned anything, and `value_score.py` returns `null` with a reason
rather than a number. A number would be a fabrication, and it would look exactly as authoritative
as a real one.

### The defensive criteria

| # | Criterion | Test | Notes |
|---|---|---|---|
| 1 | Moderate price against earnings | `price ÷ mean(last 3 years' EPS)` ≤ **15** | Three-year average, not the trailing year — the point is to price the business against what it *has earned*, not against one lucky (or awful) year. |
| 2 | Moderate price against assets | `P/E × P/B` ≤ **22.5** | The combined test. 15 × 1.5 = 22.5; the two halves trade off against each other, which is why it is one test and not two. |
| 3 | Strong financial condition | current ratio ≥ 2 | **NOT EVALUATED — the data is not free. See below.** Substituted with debt-to-equity ≤ 0.5. |
| 4 | Earnings stability | positive earnings in every one of the last N years | Graham wanted 10. Screener gives ~12 fiscal years, so the real record is reportable — but only ever against the years we actually have. |
| 5 | Dividend record | an uninterrupted payout across the last N years | Graham wanted **20 years**. We have ~12. So the claim is scoped to the data: "paid in each of the last 12 available years" — never "a 20-year record" we cannot see. |

**The sharpest trap in the whole feature: a negative three-year average EPS must not PASS test 1.**
`price ÷ negative` is negative, and negative is ≤ 15. A company that has lost money for three
straight years would score as *cheap* — a confident, checkable-looking, completely wrong answer.
Guarded explicitly; there is a test named after it.

**Nothing is silently scored as a pass.** A criterion whose inputs are missing goes to
`not_evaluated` with its reason, and the score reads "passes 4 of 5 evaluated" — never a
denominator that quietly absorbs the unknowns.

## Tier 2 — NCAV and growth-adjusted intrinsic value (SKIPPED, on purpose)

### Net-net / NCAV: no free data. Measured, not assumed.

```
NCAV per share = (current assets − TOTAL liabilities) ÷ shares outstanding
```

`value-investing.md` Step 4 said to gate this on confirming a free source for current assets and
current liabilities. **Confirmed: there isn't one.** Screener's free balance sheet gives only
aggregates:

```
Equity Capital · Reserves · Borrowings · Other Liabilities · Total Liabilities
Fixed Assets · CWIP · Investments · Other Assets · Total Assets
```

Two things go wrong, and the first one is a trap:

- **`Total Liabilities` is not total liabilities.** It is the balance-sheet total — it equals
  `Total Assets` and *includes shareholders' equity*. For INFY: Total Liabilities 154,288 = Total
  Assets 154,288. Graham's total liabilities are `Borrowings + Other Liabilities`. Anyone computing
  NCAV off that row gets nonsense, confidently.
- **There is no current/non-current split.** `/api/company/{id}/schedules/` does return a free
  breakdown (Trade receivables, Cash Equivalents, Loans n Advances, Other asset items · Trade
  Payables, Advance from Customers, Other liability items) — but those buckets mix current and
  non-current items. A current ratio reconstructed from them is an *estimate*, and it would sit in
  a payload where every other figure is exactly checkable. That's worse than not having it.

So NCAV and Graham's current-ratio test are **not computable for free**, and the schema does not
gain nullable columns nothing can ever fill — dead columns would tell the next person the data is
there.

**The substitute for criterion 3** — because "is this company financially sound?" is too important
to just drop — is debt-to-equity, off the same page and fully real:

```
debt_to_equity = Borrowings ÷ (Equity Capital + Reserves)     pass ≤ 0.5
```

It is labelled a substitute in the payload, and the un-evaluated current-ratio test is reported as
un-evaluated, not as a pass. **A bank or NBFC is leveraged by design**, so for
`Bank / PSU Bank / Private Bank / Financials` the test is marked *inapplicable* rather than failed —
failing every bank on a ratio that doesn't apply to banks is noise, not a finding.

### Growth-adjusted intrinsic value: declined

```
value = EPS × (8.5 + 2g)
```

Computable, and deliberately not shipped. Everything in it rides on `g`, an assumed growth rate we
would be inventing — and the output is a single rupee figure that reads as a hard valuation. That
is the same sin as a forecast percentage, which hard-rule #1 already forbids: a soft assumption
wearing a precise number's clothes. Graham was himself wary of leaning on it. If it is ever
revisited, `g` must be shown beside the answer as the assumption it is.

## Tier 3 — diversification (SHIPPED, in `get_portfolio_overview`)

Concentration is the one risk a per-stock tool structurally cannot see. The rules, as thresholds
the payload states rather than the model invents:

- **10 to 30 holdings** — the defensive range. Below 10, one bad name can dominate; above ~30 you
  are tracking an index at retail cost.
- **No single position over ~20%** of the book.
- **No single sector over ~25%** of the book.

The tool already computed weights, sector exposure and HHI. What it could not do was say **why** a
book was under-diversified. The `diversification` block now names it: "only 4 holdings, below the
10 a defensive investor would hold", "62% of value sits in Bank", "top holding is 41% of the book".
Empty `reasons` means adequately spread.

## Tier 4 — the mindset (SHIPPED, in the system prompt)

**Margin of safety.** The gap between what you pay and what the business is plausibly worth is what
absorbs being wrong — about the forecast, about the cycle, about management. It is not a formula and
it is not a number the tools return; it is the reason a fine business at a rich price can still be a
poor investment, and the reason a cheap price does not rescue a deteriorating one.

**A price swing is not a loss.** A quoted price falling is only information about what someone else
will pay today. It becomes a loss when the business changed, or when you sell into it. The
distinction is what separates a temporary decline from a permanent impairment, and the tools can
help with the second question — is the business still what you thought? — in a way they can never
help with the first.

**Stay inside what you understand.** A screen that says "passes 5 of 5" is not a reason to buy a
business you cannot explain.

## Why none of this is a feature

The value score is a **fact tool**, never a model input, and this is not a stylistic call:

- Four candidates have already failed the ablation bar (sector-relative momentum, candlestick
  patterns, India VIX, per-regime calibration). The technical-only ceiling is low and a weak learner
  handed a noisy new input mostly learns the noise — hard-rule #7.
- Worse, fundamentals are only free as **today's** snapshot. Training on today's P/E against a
  historical label is lookahead bias — precisely the bug hard-rule #7 tells us to hunt, not ship.
  Point-in-time fundamentals are not free, and the plan has always said so.

The screen earns its place by being *checkable*, not by being predictive.
