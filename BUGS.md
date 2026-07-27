# BUGS.md — the bug ledger

> **This file is append-only history, not a scratchpad.** Every defect found in this repo — during a
> QA audit, while building a feature, or while chasing something else — gets an entry here **the
> moment it is found**, before it is fixed and whether or not it will be fixed today. When it is
> fixed, the same entry is updated in place (⬜ → ✅) with what changed and which test now guards it.
> Entries are never deleted; a bug that came back is worth more than a bug that was quietly erased.
> See CLAUDE.md → "The bug ledger" for the rule.
>
> **IDs are unique across the whole file and never reused.** Severity is in the id (`C`ritical /
> `H`igh / `M`edium / `L`ow), and each new finding continues that series — round 1 used C1–C5,
> H1–H4, M1–M6, L1–L9, N1; round 2 therefore starts at C6, H5, M7, L10.

## Status

| Round | Date | Scope | Found | Open | Fixed |
|---|---|---|---|---|---|
| 1 — QA audit | 2026-07-11 | whole system | 22 | 0 | **22** |
| 2 — feature audit | 2026-07-24 | v6 §1–§5 + the paths they touch | 16 | 0 | **16** |
| 3 — user report | 2026-07-26 | fund suggestions + returns | 2 | 0 | **2** |

Regression suite: `pytest` → **473 passed, 4 skipped** (the `llm` tests need `RUN_LLM=1`) before
Round 3; the M14+M15 fixes add a block of tests to `tests/test_funds.py` (`NO_NET=1 pytest` →
**486 passed, 25 skipped**, the extra skips being the DB/network suites NO_NET stubs). Round 2 was
found at **434 passed** and every finding was green under that suite — they were gaps in what was
tested, not regressions in what was. The tests added with the fixes close those gaps.

---

# Round 3 — fund suggestions (2026-07-26)

> Scope: a single defect reported from real use — "review my portfolio and suggest which mutual fund
> to invest in" returned only a list of SECTORS and not one fund name, so the user had nothing to act
> on. Reproduced against the shipped tools, fixed, and guarded.

### ✅ M14 — "Which fund should I invest in?" could never name a single fund
**Where:** [orchestrator/tools.py](orchestrator/tools.py) — the fund toolset (v6 §4);
[orchestrator/intent.py](orchestrator/intent.py) / [planner.py](orchestrator/planner.py) — routing.

**Was:** the only fund tool was `get_fund_overview(scheme)`, which looks up ONE fund the user already
NAMES. There was **no tool that enumerates funds**, and the system (correctly) forbids the model from
inventing scheme names — the whole of `resolve_fund.py` exists to stop it guessing a fund's identity.
So for a request for fund IDEAS ("suggest funds", "top 5 mutual funds", "which fund should I invest
in?") the model had nothing to enumerate from and retreated to describing sectors/categories and
asking the user to name funds themselves — the exact opposite of what was asked.

**Impact:** a whole class of reasonable questions dead-ended in a non-answer. Reproduced with the
user's own portfolio (100% Metals via Tata Steel): asked to suggest a mutual fund, the assistant
returned three *sectors* to "consider" and zero fund names. A suggestion feature that can name no
fund is not a feature.

**Fix direction:** a new `suggest_funds(category=None, limit=5)` tool. It enumerates a small
**curated** universe of real, established funds per category (`data_pipeline/fund_universe.py`), each
pinned to its exact **AMFI Direct-Growth scheme code** so it resolves unambiguously through the SAME
cache-first `resolve_fund` + `ingest_fund` path a named fund takes — no new data source, real names
only. When `category` is omitted it reads the signed-in user's portfolio (USER_SCOPED_TOOLS, identity
injected server-side — never model-supplied) and picks a category that DIVERSIFIES their
concentration. Funds are ordered by **past 5-year CAGR** (a fact; funds too young for a 5y history
listed last) and the payload + system prompt frame it as a shortlist to RESEARCH — facts only, no
band, no ranking-as-advice, expense ratio reported unknown, Direct-Growth stated. The curated NAMES
were rejected in favour of CODES after live validation showed names resolve ambiguously (e.g. "UTI
Nifty 50 Index" ties with the genuinely-different "UTI Nifty Next 50 Index", so the resolver refuses
it and the fund would be silently dropped).

**Guard to add:** `tests/test_funds.py` — `suggest_funds` orders by past 5y CAGR (young funds last),
refuses an unknown category, derives a diversifying category from a concentrated portfolio, returns
no forward-looking band, and is user-scoped with no model-supplied `user_id`; plus routing tests that
a fund-IDEAS question plans `suggest_funds` while a single-named-fund question still plans
`get_fund_overview`, and `fund_universe` category-resolution + portfolio-gap logic.

### ✅ M15 — Fund tools defaulted to portfolio framing, capped returns at 5y, and had no custom span
**Where:** [orchestrator/tools.py](orchestrator/tools.py) — `suggest_funds`, `get_fund_overview`;
[data_pipeline/ingest_funds.py](data_pipeline/ingest_funds.py) — `HISTORY_CAP_DAYS`.

**Was:** three defects the M14 design surfaced the moment it met a real *return-assessment* question
("which funds returned the most in the last 10 years?").
  1. **Portfolio hijack.** `suggest_funds` with no category ALWAYS derived a category from the user's
     portfolio, so a neutral "highest returns" question was answered with portfolio-diversification
     picks ("because your book is TATASTEEL, here's Flexi Cap") — a different question than asked, and
     Flexi Cap isn't even where the highest returns are.
  2. **No horizon beyond 5y.** `HISTORY_CAP_DAYS = 6*366` kept only ~6y of NAV and only 1y/3y/5y CAGR
     was ever computed, so "10-year return" / "since inception" were flatly unanswerable.
  3. **No custom span at all.** `_cagr(df, years)` accepted any span but was only ever called with
     1/3/5, so "last 7 years", "2019–2023" could not be computed even though the NAV series is right
     there.

**Impact:** reproduced with the user's book. Asked "which funds have the most return in last 10
years", the assistant returned portfolio-framed Flexi Cap funds ("Because your portfolio consists
entirely of TATASTEEL…") and said "I do not have access to 10-year return figures". Both halves wrong:
the framing wasn't asked for, and the 10y figure was computable from the NAV history we cache.

**Fix direction (user-chosen scope):**
  1. **Returns-ranking is the DEFAULT, neutral.** `suggest_funds(basis='returns')` ranks a CURATED
     set of established funds by past return, highest first — across all categories when none is
     named — with NO portfolio framing; it carries a `portfolio_offer` the model relays as a
     follow-up ("want funds picked for YOUR book instead? just ask"). Portfolio-tailored picks now
     require the explicit `basis='portfolio'`. The payload states plainly it's a curated set, **not**
     the whole market (ranking the entire ~1,000-fund universe would violate bounded-fetch).
  2. **Any horizon / date range, on demand.** `HISTORY_CAP_DAYS` → ~20y; a new `_fund_return` computes
     the CAGR for any `horizon` ('10y', 'since inception') or `start`..`end` range from the cached NAV
     with two point reads (never a >1000-row full-series load), auto-deepening the cache once if a
     fund was stored under the old 6y window. Exposed on `get_fund_overview` (`requested_return`) and
     as the ranking horizon on `suggest_funds`. Honest when a fund is too young (`available:false`).
  3. Routing (`intent._FUND_SUGGEST_VERB_RE`) now recognises "most/highest return", "best/top
     performing", "top small cap funds" → `suggest_funds`. Curated funds are pre-warmed by the daily
     refresh so the cross-category ranking is cache-first in production.

**Guard to add:** `tests/test_funds.py` — cross-category ranking by horizon with no portfolio read,
the neutral-default vs `basis='portfolio'` split, `_fund_return` 10y/since-inception/date-range maths,
honest degradation when a fund is too young, `get_fund_overview` `requested_return`, and the extended
declaration params. (`tests/conftest.py` gained `lte`/`gte` on the fake query builder.)

---

# Round 2 — closed (2026-07-24)

> Scope: every feature shipped in master-plan-v6 (§1 transparency, §2 comparison, §3 user-defined
> alert rules, §4 mutual funds, §5 volatility) plus the resolution, routing and portfolio paths they
> reach into. Each finding was **reproduced by running the code**; the evidence shown is real
> output, not a prediction.
>
> **Status: all 16 fixed** (15 from the audit + M13, found while fixing C6). Fixed in the order
> C6 → C7 → H5/H6/H7 → H8/H9 → the rest, worst-consequence first.

## Round 2 · Critical

### ✅ C6 — An explicitly requested fund plan was answered with the *other* plan's returns
**Where:** [data_pipeline/resolve_fund.py](data_pipeline/resolve_fund.py) — `_significant_tokens`,
`resolve_fund`.

**Was:** `_significant_tokens()` stripped `direct`, `regular`, `growth`, `idcw` as `_NOISE_WORDS`
*before* matching, so the plan the user named was discarded from the query. `resolve_fund()` then
sorted the surviving hits by `_canonical_score` and unconditionally returned **Direct-Growth**.

**Impact:** a Regular-plan holder — who asked by the fund's exact, full scheme name — was quoted the
Direct plan's NAV and CAGRs. The gap is the expense difference, i.e. real money, every year:

```
get_fund_overview("Parag Parikh Flexi Cap Fund - Regular Plan - Growth")
  returned ->  "Parag Parikh Flexi Cap Fund - Direct Plan - Growth"   3y 13.95%   5y 13.25%
  truth    ->  "Parag Parikh Flexi Cap Fund - Regular Plan - Growth"  3y 13.17%   5y 12.36%
```

`plan_note` did name the plan it used and offer to "switch" — but the user had already named
theirs, so the note inverted their intent rather than correcting it. `resolve_fund.py`'s own module
docstring names this exact scenario as the thing the module exists to prevent: *"Quoting one plan's
number while the user holds the other misstates their return."*

**Fixed:** `_plan_words_in()` reads the plan/option vocabulary out of the **raw** query, and
`_plan_affinity()` ranks candidates by how much of it each scheme name carries — ahead of
`_canonical_score`, which now only breaks ties. The discriminating power comes from the
**difference between the candidates**, which is what makes it safe to apply unconditionally: for
"ICICI Prudential Regular Savings Fund" every plan carries "regular" (it is part of the fund's
name), so they score alike and the Direct-Growth default still decides. `plan_note` now says the
plan was the one asked for, instead of offering to switch to it. Verified end-to-end:

```
get_fund_overview("Parag Parikh Flexi Cap Fund - Regular Plan - Growth")
  -> Regular-Growth, 3y 13.17%, 5y 12.36%            ← the plan that was asked for
get_fund_overview("Parag Parikh Flexi Cap")
  -> Direct-Growth,  3y 13.95%, 5y 13.25%            ← default unchanged
```

**Guarded by:** `test_an_explicitly_named_plan_is_the_one_returned` (Regular by full name, Direct
IDCW, and the unnamed default), `test_a_plan_word_inside_the_fund_name_does_not_pin_the_plan`.

---

### ✅ C7 — Ordinary market questions were routed to `get_methodology` with **zero** market tools
**Where:** [orchestrator/intent.py](orchestrator/intent.py) — `_WHY_NO_PERCENT_RE`, consumed by
[orchestrator/router.py:78](orchestrator/router.py#L78).

**Was:** `_WHY_NO_PERCENT_RE` matched `why` followed within 60 characters by
`percent|percentage|probability|exact number|specific number|price target` — with **no reference to
us anywhere in it**. `route()` checks `is_methodology_question()` first and, on a match, returns
`tools=frozenset({"get_methodology"})`, pruning every market tool for the turn. The ticker-veto
(`intent._symbols`) only fires on ALL-CAPS tokens, so a lowercase company name did not save it.

**Impact:** reproduced — four ordinary market questions, all answered with no market data at all:

```
methodology | why did the stock fall 5 percent today?
methodology | why is the dividend yield percentage so low for itc?
methodology | why has the probability of a rate cut gone up?
methodology | why is reliance trading below its price target?
```

The model was left holding a self-description payload and its own priors. That is the same failure
CLAUDE.md records for a guessed ticker and an invented scope limit, and it broke the router's own
stated rule that **a wrong prune is worse than no prune** — this is the only route in `router.py`
that prunes without going through `PRUNE_TYPES`.

**Fixed:** the pattern now requires a self-reference as well as the quantity, in **either order**
(`why … you … percentage` / `why … percentage … your answer`). It uses `_SELF_WORDS`, not
`_ITSELF`: the bare pronouns are safe in `_TRUST_RE` because "trust *object*" pins down what they
point at, and nothing here does — `"why is it down 5 percent?"` would have matched on "it". All
seven market phrasings above now keep the full registry; nine self-directed phrasings still reach
the tool.

**Guarded by:** `test_a_market_question_keeps_its_tools` (6 phrasings, asserting both
`is_methodology_question` and the route), `test_asking_why_we_withhold_a_number_still_reaches_the_tool`.

---

## Round 2 · High

### ✅ H5 — A zero-score tie was reported as "ambiguous" instead of "no match"
**Where:** [data_pipeline/resolve_fund.py](data_pipeline/resolve_fund.py) — `search_funds`,
`_exact_hits`, `resolve_fund`.

**Was:** `search_funds()` filtered candidates by **substring** (`t in _norm(name)`), while
`resolve_fund()` ranked them by **whole-word** `_exact_hits`. When no candidate contained any query
token as a whole word, every group tied at `top_score = 0`, `len(at_top) > 1`, and the function
returned `{"ambiguous": True, ...}`.

**Impact:** pure substring noise was presented to the model as a genuine choice, with
`next_step: "List these funds and ask which one they mean"`. Reproduced:

```
resolve_fund("UTI AMC")  ->  AMBIGUOUS, candidates:
    Sundaram Consumption Fund … Direct Plan - IDCW        (whole-word score 0)
    Sundaram Corporate Bond Fund … Direct Plan - IDCW     (whole-word score 0)
    Sundaram Conservative Hybrid Fund … Direct Plan       (whole-word score 0)
```

("uti" matched inside *distrib**uti**on*.) The module's whole point is that a lexical near-miss is
not a match — `_exact_hits`' own docstring says so — but that rule only governed *ranking*, never
*admission*.

**Fixed:** `top_score == 0` now returns `None`, so a non-match is a non-match and the caller can
fall back to the stock resolver. The naive version of that fix would have cost us `"SBI Bluechip"`
~ `"SBI Blue Chip"`, so `_exact_hits` now scores against `_name_keys()` — every whole word **plus
runs of adjacent words concatenated**. A query token still has to line up with word *boundaries*,
it just no longer has to agree with the spacing the AMC chose. `search_funds` also orders
word-boundary matches first, so substring noise can't push a real match past `limit`.

**Guarded by:** `test_substring_noise_is_a_non_match_not_an_ambiguity`,
`test_a_space_insensitive_name_still_resolves`, and the pre-existing
`test_whole_word_scoring_beats_substring_ambiguity` (quant vs quantum) which still passes.

---

### ✅ H6 — Listed asset-management stocks were misrouted into the fund resolver, and couldn't be added to a portfolio
**Where:** [data_pipeline/resolve_fund.py](data_pipeline/resolve_fund.py) — `is_fund_query` →
[db/portfolio.py:60-73](db/portfolio.py#L60-L73).

**Was:** `canonical_symbol()` sent anything `is_fund_query()` liked to `resolve_fund()` before the
stock resolver ever ran, and **raised `ValueError` if the result was ambiguous**. `\bamc\b` matches
the ordinary spoken name of several listed companies.

**Impact:** `POST /portfolio` returned **400 — "that fund name matches several schemes — add it by
its exact name or AMFI code"** to a user adding their **UTIAMC stock** holding. Reproduced:

```
is_fund_query("UTI AMC")                = True
resolve_fund("UTI AMC")                 = ambiguous (see H5)
canonical_symbol("UTI AMC")             -> raises ValueError -> HTTP 400
```

HDFCAMC, ABSLAMC and NAM-INDIA were all on the same path (they resolved to `None` only because no
AMFI scheme name happened to contain their tokens — H5's substring matching made that luck, not
design).

**Fixed:** `amc` is out of `is_fund_query`. An AMC is a **listed company**, which is exactly the
distinction CLAUDE.md records the SBI Funds incident for. Belt and braces with H5: even if a query
does reach the fund resolver, substring noise now returns `None` and falls through to the stock
resolver rather than raising.

**Guarded by:** `test_an_amc_is_a_listed_company_not_a_fund_query` (three AMC names must be false,
four real fund phrasings must stay true).

---

### ✅ H7 — The same `ValueError` was an unhandled **500** on `/alert-rules`
**Where:** [db/alert_rules.py](db/alert_rules.py) — `create_rule` →
[backend/main.py:412](backend/main.py#L412).

**Was:** `create_rule()` calls `canonical_symbol()`, which raises a **plain `ValueError`** (H6). The
endpoint catches only `alert_rules_db.InvalidRule`. `InvalidRule` subclasses `ValueError`, not the
reverse — so the exception escaped the handler entirely. Reproduced by driving the production path
with `canonical_symbol` stubbed to raise:

```
ESCAPES the `except InvalidRule` handler -> HTTP 500 : that fund name matches several schemes — ...
```

**Impact:** a 500 where a 400 with the reason was intended; the frontend's `d.detail` path rendered
its generic *"Could not create that rule."* instead.

**Fixed:** `create_rule` wraps the canonicalisation and re-raises as `InvalidRule`, keeping the
"malformed rule → 400" contract in the one place that owns it. The original message survives into
the response.

**Guarded by:** `test_an_unresolvable_symbol_is_a_400_not_a_500` (asserts the type *and* that the
reason survives).

---

### ✅ H8 — `resolve_symbol` had no `and` ↔ `&` fallback, so L&T was unreachable by its spoken name
**Where:** [data_pipeline/resolve.py](data_pipeline/resolve.py) — `resolve_symbol`,
`ambiguous_matches`.

**Was:** Screener's search is a literal substring match. It returns **zero hits** for
`"Larsen and Toubro"` (the company is registered as *Larsen & Toubro Ltd*), so `_search()` came back
empty and `resolve_symbol()` fell through to the normalised input. No variant was ever tried.

**Impact:** every tool answered *"no data for this symbol"* for India's largest engineering
conglomerate asked by the name people actually say. Neither documented mitigation helped: the
"retry with the full company name" hint was already satisfied, and the prompt correctly forbids the
model substituting `LT` from memory. Reproduced:

```
'Larsen and Toubro'     screener hits=0            -> resolve='LARSEN AND TOUBRO'   ✗
'Larsen & Toubro'       hits=1 ('LT', …)           -> resolve='LT'                  ✓
'Mahindra and Mahindra' hits=1 ('M&M', …)          -> resolve='M&M'                 ✓
```

Source-side, not a guard misfiring — `_accept()`'s difflib tier scores `LARSENANDTOUBRO` vs
`LARSENTOUBRO` at ≈0.89, well over `_MATCH_RATIO`. The query never got that far. ("Mahindra and
Mahindra" worked only because Screener happens to index it.)

**Fixed:** `_search_variants()` retries once with `and` ↔ `&` swapped when the first search finds
nothing, and both `resolve_symbol` and `ambiguous_matches` go through it. `AND` also joined
`_IGNORED_TOKENS`, so `_core`/`_anchored` compare the two spellings on equal terms rather than
leaning on the difflib fallback. One extra cached call, only on a total miss, and `_accept()` still
has to approve whatever comes back:

```
'Larsen and Toubro' -> 'LT'      'Procter and Gamble' -> 'PGHH'      'LTI' -> 'LTI'  (still refused)
```

**Guarded by:** `test_and_ampersand_variants_resolve` in `test_new_listing_resolution.py`; the
existing `LTI → MCX` refusal tests still pass, so the guard wasn't loosened to buy this.

---

### ✅ H9 — `active_rules()` violated the 1000-row invariant, silently un-monitoring users
**Where:** [db/alert_rules.py](db/alert_rules.py) — `active_rules`.

**Was:** a bare `.execute()` instead of `db.client.select_all()`. `active_rule_user_ids()` calls
`active_rules()` with **no `user_id`** — a whole-table read of every active rule for every user — to
build the monitor's work list.

**Impact:** past 1000 active rules across all users, PostgREST truncates the response **silently**.
Users beyond the cut-off stopped being evaluated, with no error, no log line, and no missing alert
to notice. This is CLAUDE.md's first DB invariant and the same failure already recorded as **M4** in
round 1 — the mechanism is documented in `select_all`'s own docstring.

**Fixed:** `active_rules()` pages with `select_all()`. `list_rules()` was already fine (explicit
`limit`).

**Guarded by:** `test_the_monitor_work_list_pages_past_the_1000_row_cap` — a fake client that
reproduces PostgREST's real behaviour (`.range()` windows, silent 1000-row cap) over 2500 rules,
asserting a user past row 1000 is still monitored.

---

## Round 2 · Medium

### ✅ M7 — The `%` branch of `_WHY_NO_PERCENT_RE` was dead code
**Where:** [orchestrator/intent.py](orchestrator/intent.py).

**Was:** the alternation sat inside `\b(?:percent(?:age)?|%|probabilit…)\b`. `%` is not a word
character, so the surrounding `\b` could never be satisfied around it.

**Impact:** *"why don't you give a %?"* — the phrasing named in the comment directly above the
pattern as the motivating case — did **not** match, while C7's four false positives did. The regex
was precisely inverted from its documented intent:

```
match=False | why don't you give a %?
match=False | why no % forecast?
match=True  | why not a percentage?
```

**Fixed:** `%` moved outside the `\b…\b` group (`_PCT_WORDS = (?:\b(?:percent…)\b|%)`), folded into
the C7 rewrite since both live in the same pattern.

**Guarded by:** `test_asking_why_we_withhold_a_number_still_reaches_the_tool`, which includes
`"why don't you give a %?"` explicitly.

---

### ✅ M8 — `compare_symbols` split company names on the word "and"
**Where:** [orchestrator/tools.py](orchestrator/tools.py) — `_coerce_symbol_list`.

**Was:** the separator regex included `\band\b` alongside `,`, `/`, `vs`, `versus`. "and" is the one
separator in that list that also occurs *inside* Indian company names.

**Impact:** reproduced —

```
"Larsen and Toubro vs Infosys"  -> ['Larsen', 'Toubro', 'Infosys']
"Procter and Gamble vs HUL"     -> ['Procter', 'Gamble', 'HUL']
```

Two-word names survived by luck: both halves resolved to the same ticker (`Larsen`→LT,
`Toubro`→LT; `Procter`→PGHH, `Gamble`→PGHH) and the `seen` set deduped them to one column. A name
whose halves resolve differently — or one half that resolves to nothing — produced a **bogus extra
column** in the comparison table, or tripped the `MAX_COMPARE_SYMBOLS` refusal on a two-name request.

**Fixed:** the unambiguous separators are applied first; `and` is consulted **only** when they
produced a single name. That keeps `"INFY and TCS"` working without breaking a company that has a
conjunction in its name.

**Guarded by:** `test_a_conjunction_in_a_company_name_is_not_a_separator` (8 cases: the two broken
phrasings, the "and"-as-separator case that must keep working, and the four unambiguous separators).

---

### ✅ M9 — `price_cross` fired immediately when the level was *already* crossed
**Where:** [data_pipeline/monitor.py](data_pipeline/monitor.py) — `evaluate_rule`, `_crossing`;
seeded by [backend/main.py](backend/main.py) `_seed_crossing_baseline`.

**Was:** `_crossed()` was a pure comparison against the latest scan row. Nothing recorded where the
price sat when the rule was created, so there was no *crossing* — only a *level test*.

**Impact:** "alert me if RELIANCE goes above ₹100" fired on the very first nightly run. Reproduced:

```
evaluate_rule(price_cross above 100, scan_row={"price": 2900})
  -> "RELIANCE is now ₹2,900 — above your alert level of ₹100. A price level you set was reached."
```

The user set a trigger and got a statement of the status quo.

**Fixed:** `_crossing()` compares against a baseline in `alert_rules.state` and fires only on the
transition from the far side to the near side. The first evaluation **arms** the rule (records the
value, says nothing) — the same discipline `value_screen_change` already used for its first
sighting — and `backend/main.py` seeds the baseline at creation time, so arming doesn't cost the
user a real crossing. `rsi_threshold` had the identical defect and got the identical fix. The
messages now read "has crossed … it is now X, from Y at the previous check".

**Guarded by:** `test_price_cross_arms_before_it_can_fire` (already-crossed at creation → no alert;
still across → no alert; genuine transition → alert), plus the updated
`test_price_cross_fires_on_the_right_side_only`, `test_a_boundary_touch_counts_as_crossed` and
`test_rsi_threshold_fires_and_labels_the_zone`, which now carry an explicit baseline. **Those three
tests encoded the buggy contract and were deliberately rewritten, not loosened** — the behaviour
they asserted is the bug.

---

### ✅ M10 — `_base_name` merged genuinely different funds into one "plan family"
**Where:** [data_pipeline/resolve_fund.py](data_pipeline/resolve_fund.py) — `_base_name`.

**Was:** `_base_name()` truncated at the **first** `-`/`–`/`(` whenever the name contained any plan
or option word. AMFI puts series/tenor identifiers after that same delimiter.

**Impact:** measured against the live AMFI index (~17.5k schemes), **467 base names collapsed more
than one distinct underlying fund**. Those were then treated as share classes of a single fund:
`resolve_fund` picked one and listed the rest under `other_plans` with a `plan_note` describing them
as *"other plan(s) of the same fund"*. Examples:

```
base 'reliance fixed horizon fund xxx'  <- ... xxx- series 1        (different maturities)
                                        <- ... xxx- series 2
base 'lic mf ulis'                      <- ... (10 yrs … half-yearly)-direct plan-idcw
                                        <- ... (10 yrs … monthly)-regular plan-idcw
```

> **Correction to the original report:** the first draft of this entry said 822, from a metric that
> split on `" - "` with spaces and so miscounted the many AMFI names that use `-` without them. The
> measured figure is **467**.

**Fixed:** only a **trailing run** of pure plan/option vocabulary is stripped, judged as one unit
rather than segment-by-segment (a lone `- Half Yearly -` has no plan word of its own and would
otherwise strand the `- Direct Plan -` in front of it, splitting a fund's own plans apart). Three
supporting normalisations were needed and each is guarded: AMFI's spelled-out *"Income Distribution
cum Capital Withdrawal"* folds to `idcw`; `"(formerly known as …)"` rename notes are dropped,
because a fund spells them inconsistently between its own plans; and payout **frequencies**
(`daily`, `monthly`, …) come off only when travelling with a real plan word, so
`"ULIS (… cover monthly)"` stays distinct from its half-yearly sibling. Re-measured over the live
index:

```
different funds merged into one family:  467 -> 0
'Reliance Fixed Horizon Fund XXX': 380 schemes -> 131 families (was 19)   ← one per series
'LIC MF ULIS':                      36 schemes ->  19 families (was  1)
'Groww Largecap Fund':              10 schemes ->   1 family              ← plans still group
```

Over-splitting (one fund across several base names) is the *safe* direction — it produces a
refuse-and-ask, never a wrong answer — and the named families above confirm the common path still
groups correctly.

**Guarded by:** `test_base_name_separates_funds_but_joins_plans` — 7 parametrised pairs covering
both directions: Direct/Regular, daily-IDCW, the rename-note spelling mismatch and the spelled-out
IDCW must join; FMP series, ULIS frequencies and two similarly-named funds must not.

---

### ✅ M11 — `company_name` cached `None` for the life of the process
**Where:** [data_pipeline/resolve.py](data_pipeline/resolve.py) — `company_name`, `remember_name`.

**Was:** `@lru_cache(maxsize=1024)` wrapped a function that returns `None` on a cache miss.
`backfill_name()` called `company_name.cache_clear()`; `ingest_symbol()` — which also writes
`instruments.name` — did not.

**Impact:** once a symbol was asked about before its name was known, the running server kept
omitting `company_name` from that symbol's payloads even after the name landed in the DB. That field
is, by the repo's own reasoning, **the only field that can reveal a mis-resolution when everything
else succeeds** — so the one thing designed to catch a confidently-wrong answer went missing exactly
on the long-lived Render process it was built for. Reproduced:

```
company_name("ZZZNOSUCHTICKER")           -> None      (cached)
_NAMES["ZZZNOSUCHTICKER"] = "Freshly Learned Ltd"      (as ingest_symbol would)
company_name("ZZZNOSUCHTICKER")           -> None      ← still
```

**Fixed:** the `lru_cache` is gone. Misses are still cached — one DB read per unnamed symbol per
process, not per tool call — but in a **separate** `_NAME_MISSES` set that `remember_name()` clears,
and every write to the positive cache now goes through `remember_name`. A name learned later is
visible immediately.

**Guarded by:** `test_a_name_learned_after_the_first_miss_is_picked_up`; the existing
`test_company_name_never_resolves_over_the_network` still passes, so the no-network rule is intact.

---

### ✅ M12 — `_latest_scan_row` never checked how old the row was
**Where:** [data_pipeline/monitor.py](data_pipeline/monitor.py) — `_latest_scan_row`, `_within_days`.

**Was:** it took the newest of the last 4 `market_scan` rows for the symbol regardless of
`as_of_date`, and every rule evaluated against it.

**Impact:** if a symbol dropped out of the nightly scan (fetch failure, delisting, a skipped run),
an alert could still fire and assert *"X **is now** ₹Y"* off a week-old close. The rest of the
system is scrupulous about dating every price it quotes — `get_price_history` carries `as_of`,
`is_current` and `data_gap` for exactly this — and the alert path carried none of it.

**Fixed:** rows older than `MAX_SCAN_AGE_DAYS` (5) are discarded, and an unparseable date counts as
stale. No row is better than a wrong one, so the rule simply doesn't fire that night.

**Guarded by:** `test_a_stale_scan_row_is_not_the_present` (yesterday's row is usable; one past the
limit returns `None`).

---

### ✅ M13 — A fund's Growth plan was labelled IDCW when the FUND's own name said "Dividend"
*Found while fixing C6 — not part of the original audit.*

**Where:** [data_pipeline/resolve_fund.py](data_pipeline/resolve_fund.py) — `_plan_of`.

**Was:** `_plan_of()` scanned the **whole** name for a substring: `any(w in low for w in ("idcw",
"dividend", "payout", "reinvestment"))` won before `"growth" in low` was ever tested. A fund whose
*name* contains one of those words therefore had every one of its plans read as IDCW.

**Impact:** measured over the live AMFI index, **14 schemes had their Growth option labelled IDCW**:

```
_plan_of("Kotak Dividend Yield Fund - Direct - Growth")                  -> ('Direct', 'IDCW')
_plan_of("Franklin India Liquid Fund - Unclaimed IDCW Plan - Growth")    -> (None,     'IDCW')
```

`get_fund_overview` reported the wrong option to the user, `ingest_funds` stored it in
`fund_details.option`, and — because `_canonical_score` reads `_plan_of` — the Direct-Growth default
for those funds became arbitrary rather than correct.

**Fixed:** `_plan_of` reads tokens from the **end** of the name. AMFI writes
`<fund name> - <plan> - <option>`, so the trailing occurrence is the one that means something. Down
to **0 mislabelled schemes** across the whole index, and
`"ICICI Prudential Regular Savings Fund - Direct Plan - Growth"` still reads as Direct-Growth rather
than Regular.

**Guarded by:** `test_the_option_is_read_from_the_name_tail_not_the_fund_name`; the pre-existing
`test_plan_and_base_name_parsing` still passes unchanged.

---

## Round 2 · Low

### ✅ L10 — The last surviving `instrument_type` denylist
**Where:** [orchestrator/tools.py](orchestrator/tools.py) — `_sector_median_pe`.

**Was:** `.neq("instrument_type", "sector_index")` — asking what a row *isn't*. Every other caller
had been converted to the `db.client.is_stock()` **allowlist** after market indices were
reclassified as stocks by exactly this pattern (CLAUDE.md, and round 1's M1 lesson).

**Impact:** latent — `market_index` and, since v6 §4, `mutual_fund` rows would have been included in
a sector's P/E constituents, and were excluded only because they carry a NULL `sector` and the query
also filters `.eq("sector", sector)`. No wrong number reached a user. Listed because the repo's own
note says this pattern "keeps recurring because a denylist is always one new case from being wrong",
and this was the one place left holding it.

**Fixed:** selects `instrument_type` and filters with `is_stock(row)`.

**Guarded by:** `test_the_sector_pe_uses_the_allowlist_not_a_denylist` — feeds it a market index, a
mutual fund and a sector index alongside three stocks and asserts only the stocks become
constituents.

---

### ✅ L11 — `evaluate_rule`'s return type contradicted its behaviour
**Where:** [data_pipeline/monitor.py](data_pipeline/monitor.py) — `evaluate_rule`.

**Was:** annotated `-> tuple[str, dict] | None`, documented as *"Returns (human message, new_state)
when the rule FIRES, else None"*. The `value_screen_change` branch returned `(None, new_state)` to
mean "record the baseline, don't alert" — a third case the type didn't admit.

**Impact:** none at runtime; `run_rules()` handled it correctly. Purely a contract that lied to the
next reader and to any type checker — and M9 made that third case the norm rather than the
exception, which is what made it worth correcting.

**Fixed:** `-> tuple[str | None, dict | None] | None`, with the three outcomes spelled out in the
docstring.

---

## Round 2 · Checked, no defect found

- **`get_methodology` / `/methodology.json` (v6 §1)** — every published figure traces to `model.pkl`
  or a named measurement command; band cut-points are correctly withheld. Pinned by
  `test_methodology.py`.
- **"Show your work" evidence (v6 §1)** — rides on the response envelope only; `log_interaction`
  receives `trace`, never `evidence`, so RLS-protected portfolio payloads are not persisted. The
  frontend escapes the JSON rather than rendering it as markdown.
- **`compare_symbols` refuse-don't-drop (v6 §2)** — one ambiguous or retired name does refuse the
  whole call; `company_name` is stamped per row; no band or ranking in the payload.
- **`get_portfolio_overview` security boundary** — still zero declared properties; `user_id`
  injected server-side; funds valued into totals but held out of the stock HHI as documented.
- **Alert rules never reference a band** — no rule type consults `direction`, `confidence_band` or
  `rank_score`; `run_rules` is bounded to users who have rules, and runs after the scan in
  `run_daily`.
- **Un-migrated-DB degradation (v6 §3/§4)** — `run_scan._upsert_rows` retries without
  `volume_ratio`, `fund_details` failures fall back to NAV-in-`price_history`, and the rules readers
  return `[]`. All behave as documented.
- **Volatility harness (v6 §5)** — the pre-registered bar is intact and the verdict still rejects
  the measured numbers; nothing is wired into `model.pkl` or the tools.

---

# Round 1 — closed (2026-07-11)

> Full-system QA pass. Scope: `orchestrator/`, `data_pipeline/`, `prediction_engine/`,
> `backend/`, `db/`, `frontend/`, `.github/workflows/`.
> Every finding was **reproduced by running the code**, then fixed, and is now **guarded by a test**.
>
> **Status: all 22 fixed** (21 from the audit + 1 found while verifying a fix).
> Regression suite at the time: `pytest` → **143 passed**, plus 4 LLM end-to-end tests behind
> `RUN_LLM=1`.

## Two things you must do before the next deploy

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

## Round 1 · Critical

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

## Round 1 · High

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

## Round 1 · Medium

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
**See also:** round 2's **H9** — `db/alert_rules.py` shipped with the same bare `.execute()`.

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

## Round 1 · Low — all fixed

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

## Round 1 · Found while verifying the fixes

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

## Round 1 · Checked, no defect found

- `resolve.py`'s three corporate-action guards (`_accept`, `_dead_marker`, `ambiguous_matches`) —
  the `LTI → MCX`, `MINDTREE` and `Vedanta` cases all behave as documented.
  (Round 2 found a *fourth* gap this pass didn't cover — see **H8**, the `and` ↔ `&` variant.)
- Password hashing: PBKDF2-SHA256, 200k iterations, per-user salt, constant-time compare.
- XSS: model output goes through `DOMPurify.sanitize(marked.parse(...))`; every interpolated field
  is escaped; `/admin/traces` escapes every cell.
- `_guard_owned` / `owns_conversation` correctly scope conversation reads and writes by email.
- The Streamlit ticker already degraded to *nothing* rather than faking data (unlike the Tailwind one).
