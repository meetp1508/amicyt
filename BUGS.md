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
| 4 — user report | 2026-07-27 | the fund RANKING path + the Supabase transport | 6 | 0 | **6** |
| 5 — UX audit | 2026-07-27 | the chat surface (`frontend/web/`) | 4 | 0 | **4** |
| 6 — user report | 2026-07-28 | the composer + saved-chat routing | 2 | 0 | **2** |
| 7 — user report | 2026-07-30 | saved preferences vs. per-position reality | 1 | 0 | **1** |
| 8 — user report | 2026-07-31 | entering a symbol (Portfolio + alert rules) | 2 | 1 | **1** |

Regression suite: `pytest` → **473 passed, 4 skipped** (the `llm` tests need `RUN_LLM=1`) before
Round 3; the M14+M15 fixes add a block of tests to `tests/test_funds.py` (`NO_NET=1 pytest` →
**486 passed, 25 skipped**, the extra skips being the DB/network suites NO_NET stubs). Round 2 was
found at **434 passed** and every finding was green under that suite — they were gaps in what was
tested, not regressions in what was. The tests added with the fixes close those gaps.

After Round 4: `pytest` → **528 passed, 4 skipped** (the `llm` tests need `RUN_LLM=1`).

After Rounds 5-6: `NO_NET=1 pytest` → **550 passed, 25 skipped** (the extra skips are the DB/network
suites `NO_NET` stubs; the networked `pytest` was not re-run in that session). Round 5's fixes, plus the UX work
alongside them, take `tests/test_ops_ui.py` from **14 tests to 57** (Round 6 included). All four findings were green under the Round-4
suite, and the reason is structural rather than an oversight: this file asserts on `app.js` as
**text**, which can catch a fabricated number but cannot catch a scroll position, a lost input, or
two empty states that disagree. The new tests pin the *structure* of each fix; the behaviour is
verified by driving the real UI with Playwright, which is what found all four in the first place.

After Round 7: `NO_NET=1 pytest` → **584 passed, 25 skipped** (550 + the 34 in the new
`tests/test_holding_preferences.py`). M22 was green under the Round-6 suite for a third reason worth
naming beside the other two: nothing was *broken*. `build_memory_block` did exactly what it was
written to do, every test of it passed, and the defect was in the **data model** — one risk/horizon
for a book that holds positions bought on different horizons. A suite can only catch a wrong answer
to the question it was given; this was the wrong question.

After Round 8: `pytest` → **635 passed, 4 skipped** (networked+DB), `NO_NET=1 pytest` → **614 passed,
25 skipped`. Round 8 came out of a *feature* request — "let the user search for a stock instead of
typing its ticker" — which is where both findings came from: building the picker meant reading the
path a typed symbol actually takes, and that path had a silent failure (M23) and a silent success
(M24) sitting in it. Neither is a regression; both were green under the Round-7 suite, because no
test had ever asked what the UI does when `POST /portfolio` says **no**.

Round 4's five product findings were **all green under the Round-3 suite too**, and the reason is
worth naming: every test of `suggest_funds` monkeypatched `_fund_card`, so the suite measured the
ranking logic and never once measured what the ranking COST. A tool that returns the right answer in
nineteen minutes passes every assertion about its answer. The sixth (**L12**) is the opposite kind —
a defect *in* the suite, found only because Round 4 ran the whole thing in one process.

---

# Round 8 — entering a symbol (2026-07-31)

> Scope: the path a typed symbol takes from the Portfolio / alert-rule box to the `portfolio` table.
> Found while building the **symbol picker** a user asked for ("sometimes users don't know the proper
> name"). Both findings are about what the UI does with an answer it never looked at: **M23** — the
> server said *no* and nothing on screen said so; **M24** — the resolver said *"I couldn't"* and the
> row was stored as if it had said *yes*. Same shape, opposite direction, and the second is why the
> first is worth more than a cosmetic fix: between them, a mistyped holding could fail loudly with
> no message, or succeed silently with no data.

### ✅ M23 — A rejected holding vanished, with no error and no way to get it back
**Where:** [frontend/web/app.js:1611](frontend/web/app.js#L1611) (`submitHolding`), against
[backend/main.py:351](backend/main.py#L351) (`POST /portfolio`, which raises
`HTTPException(400, str(e))`).

**Was:** the response was never read.

```js
try { await fetch(API + '/portfolio', {...}); } catch {}
resetHoldingForm();
return true;
```

`fetch` only rejects on a *transport* failure, so a 400 sailed straight through the `catch`, and
the very next line **cleared the form**. The function then returned `true`, so the caller cheerfully
re-read the portfolio and rendered a list without the holding in it.

Two live paths reach that 400, neither of them exotic: `db.portfolio.canonical_symbol` **refuses**
an ambiguous fund name rather than storing the wrong scheme (the C6 rule), and `clean_pref` rejects
an off-vocabulary risk/horizon. Reproduced at the API:

```
'hdfc mutual fund'             RAISED ValueError: that fund name matches several schemes — …
'icici prudential bluechip fund' RAISED ValueError: that fund name matches several schemes — …
'axis fund'                    RAISED ValueError: that fund name matches several schemes — …
```

**Impact:** reproduced end-to-end by driving the real dialog with Playwright against a stub that
returns the real 400 (`scratchpad/repro_m23.py`), on the pre-fix frontend:

```
server replied                      : 400
symbol box after the click          : ''
qty box after the click             : ''
price box after the click           : ''
holdings list on screen             : 'No holdings yet — add one below.'
any mention of the failure on screen : False
```

Every field the user filled in is gone, the list says they have nothing, and the app never says why
— the failure is indistinguishable from a successful add of a holding that then didn't render. The
same dialog's **alert-rule** form two sections below already did this correctly (`if (!r.ok)` →
`#rule-error`), which is the tell: this was an omission in one form, not a missing convention.

**Fix direction:** read the status, show the server's `detail`, and **do not reset the form** — the
typed row is the thing the user still needs.

**Guard to add:** that the status is checked, that the reason reaches the screen, that the form is
reset only on success, and that a rejection doesn't trigger a reload of the list.

**Fixed:** `submitHolding` now returns `'sent' | 'empty' | 'failed'`; on `!r.ok` it renders
`Couldn't add “<symbol>” — <detail>` into a new `#h-error` line and leaves every field alone. Same
run, post-fix:

```
server replied                      : 400
symbol box after the click          : 'hdfc mutual fund'
qty box after the click             : '50'
price box after the click           : '312'
#h-error                            : Couldn't add “hdfc mutual fund” — that fund name matches
                                      several schemes — add it by its exact name or AMFI code
                                      (e.g. 'MF:122639'), or specify Direct/Regular
```

Guarded by `test_a_rejected_holding_says_why_and_keeps_what_was_typed` and
`test_the_add_button_does_not_reload_on_a_rejection` in `tests/test_ops_ui.py`, plus the Playwright
pass (32 assertions over the picker + this).

### ⬜ M24 — A symbol that resolved to *nothing* is stored anyway, and looks identical to one that resolved
**Where:** [db/portfolio.py:128](db/portfolio.py#L128) (`canonical_symbol`'s final fallback) →
[db/portfolio.py:169](db/portfolio.py#L169) (`upsert_holding`'s unconditional upsert).

**Was — and still is:** `canonical_symbol` is documented best-effort: "a symbol we can't resolve is
still stored (just as it was before) rather than rejected". That is the right call for *resolution*
— our sources don't index every listing, and refusing would make a real holding unaddable. What is
missing is that the caller is **never told which happened**. A resolved symbol and an unresolvable
string come back as the same type, with the same shape, and are written to the same column.

**Impact:** reproduced against the real resolver:

```
'sbi bluechip fund'    -> stored as 'SBI BLUECHIP FUND'     instruments row: None
'reliance industriess' -> stored as 'RELIANCE INDUSTRIESS'  instruments row: None
'tata stee'            -> stored as 'TATASTEEL'             instruments row: 8
```

The first two are accepted, appear in the Holdings list looking exactly like the third, and are
**inert**: no `instruments` row, so no cached close (the position is reported unvalued in
`get_portfolio_overview`), no `market_scan` row for the monitor to evaluate, and every per-symbol
tool dead-ends on "no data". The user's own screen shows a holding; the assistant behaves as though
they own nothing. ("SBI Blue Chip" is not a contrived example — SBI *renamed* it to SBI Large Cap
Fund, so the old name is genuinely gone from AMFI's index.)

This is **N1's family in a new place**. N1 was "holdings were stored un-canonicalised, so alerts
could never fire"; canonicalisation now happens, and silently no-ops when it can't. Filed rather
than fixed because the honest fix is a product decision beyond the picker that surfaced it, and
rejecting the input is *not* it.

**Fix direction:** keep storing it — never reject — but return whether the symbol was **verified**
(resolved to a listing we can actually fetch) and say so on the row: "we couldn't find this listing
— saved, but the assistant can't price it". `resolve_symbol` already knows; it just throws the
distinction away by returning a bare `str`.

**Guard to add:** that an unresolvable symbol is still stored, that it is flagged as unverified, and
that a resolved one never is — the two halves have to be tested together, or the flag drifts into
being always-on or always-off.

**Mitigated meanwhile:** the symbol picker (this round) makes the common path a *pick* from real
listings rather than a guess, so an unverified symbol is now something a user has to go out of their
way to type. That reduces how often M24 is reached; it does not close it.

---

# Round 7 — one horizon for a whole book (2026-07-30)

> Scope: one defect reported from real use, and it is a **data-model** defect rather than a broken
> code path — which is why the suite was green and always would have been. Risk tolerance and horizon
> were stored once per USER, so the assistant weighted every holding on a single horizon. Nobody buys
> every stock the same way.

### ✅ M22 — Risk and horizon were saved per USER, so every holding was judged on one horizon
**Where:** [db/portfolio.py:146](db/portfolio.py#L146) (`build_memory_block`) over
[db/schema.sql:263](db/schema.sql#L263) (`user_context` — one row per user), surfaced by
[frontend/web/index.html:331](frontend/web/index.html#L331) (a single global "Preferences" form) and
consumed by [orchestrator/system_prompt.md:306](orchestrator/system_prompt.md#L306) ("Tailor the lean
to their saved risk tolerance and horizon").

**Was:** `risk_tolerance` and `horizon` lived **only** in `user_context`, keyed by `user_id` alone.
`portfolio` had no such columns, the Portfolio dialog offered no per-holding control, and the prompt
memory block emitted the pair once, unqualified, under a `- Preferences:` line that read as a
property of the whole book. So the model was told the user's horizon was "long-term (5y+)" while
looking at a position they had bought as a two-week swing trade — and, symmetrically, told to be
cautious on a "low" risk tolerance about the one holding they were deliberately speculating with.

Nothing failed. Every function did exactly what it was written to do, and every existing test of it
passed: the *question* the schema answered was the wrong one.

**Impact:** reproduced by rendering the block that goes into the system prompt for a two-holding book
(a five-year hold and a swing trade), against `HEAD`:

```
---- OLD (HEAD) ----
## User portfolio & preferences (known context — use it, don't re-ask)
- Holdings: TATASTEEL (65 @ ₹174); INFY (10 @ ₹1500)
- Preferences: risk tolerance high, horizon long-term (5y+).
```

Two things to see in three lines. The holdings are **semicolon-joined onto one line**, so there is
no place a per-position fact could even attach; and `- Preferences:` carries no scope, so the only
reading available to the model is "this user is a high-risk long-term investor" — applied to both
names, including the one it shouldn't be. There was also nowhere to put a correction: `POST
/portfolio` accepted `{symbol, quantity, avg_buy_price, thesis}` and pydantic **silently dropped**
any `horizon` a caller sent, because no column existed to receive it.

This is the same failure family as answering about the wrong company, one level down: the answer is
confidently tailored, and *reads* tailored, to a horizon the user never chose for that stock.

**Fix direction:** move risk/horizon onto the **holding**, keep the account row as an explicitly
labelled **default** for holdings that state none (and for stocks the user doesn't hold). One line
per holding in the memory block so the setting has an unambiguous owner. NULL = "use my default", so
every existing holding keeps its current behaviour and nothing needs backfilling.

**Guard to add:** that a holding's own horizon reaches the prompt attached to that symbol, that it
never leaks onto another holding, that an unset holding is never *given* one, that the account row
reads as a default, and that an un-migrated DB degrades instead of 400-ing the whole panel.

**Fixed:** `portfolio` gains nullable `risk_tolerance` + `horizon`
(`db/migrate_holding_prefs.py`, idempotent, also in `schema.sql`). `upsert_holding` takes both with
the same WYSIWYG semantics as `thesis` — `None` leaves the stored value alone so a quantity edit
can't wipe a horizon, `""` clears it back to the default. Values go through `clean_pref`, a
vocabulary whitelist, because these strings are written **verbatim into the system prompt**: three
spellings of "high" are three risk tolerances, and free text there is an injection surface. The same
whitelist now covers `set_context`, so a default and an override can never be read differently.

The memory block puts **one holding per line** with its own horizon/risk marked `(this position)`,
an explicit `no own horizon/risk set` where there is none, and relabels the account row:

```
---- NEW ----
## User portfolio & preferences (known context — use it, don't re-ask)
- Holdings (each line is ONE position; a horizon/risk stated on it is that position's own and overrides the defaults below):
  - TATASTEEL (65 @ ₹174) — horizon long-term (5y+), risk tolerance high (this position) — thesis (recorded Mar 2026): steel cycle turning
  - INFY (10 @ ₹1500) — horizon swing, risk tolerance low (this position)
  - HDFCBANK (5 @ ₹1600) — no own horizon/risk set
- Default preferences (apply ONLY where a holding states none of its own, and to a stock they don't hold): risk tolerance medium, horizon long-term (5y+).
```

The prompt rule follows the data: a horizon on the holding's line **wins and never carries across**,
"short-term"/"swing" maps to `get_prediction(horizon='5d')` and "long-term (5y+)" to `'6m'` (with the
instruction to say plainly that 6m is the longest band we have rather than implying a five-year
read), the default is used only where a holding states none — and *say* when you're falling back on
it — and an unset holding is never assigned a horizon inferred from how long they've held it or from
what the numbers look like. `get_portfolio_overview` carries the two fields **per row** plus a
`preferences_note`, since reviewing a mixed book on one horizon is the same error at book level.

The UI gives each holding its own **Horizon**/**Risk** select defaulting to *"Use my default"*, shows
the setting as chips on the holding's row (and says *"Using your default horizon & risk"* when there
is none — an empty row would be indistinguishable from "no preferences exist"), and renames the
global section **Defaults**, "used only for holdings that don't set their own".

**Guarded by:** `tests/test_holding_preferences.py` (34) —
`test_one_holdings_horizon_never_leaks_onto_another` is the reported bug in one assertion, plus
`test_a_holding_with_no_preference_is_not_given_one`,
`test_the_account_row_reads_as_a_default_not_the_books_setting`,
`test_editing_quantity_leaves_the_saved_preferences_alone`,
`test_choosing_use_my_default_clears_the_override`,
`test_a_value_outside_the_vocabulary_is_refused`,
`test_an_unmigrated_database_still_lists_holdings` / `…_still_saves_the_holding`,
`test_a_real_write_failure_is_not_swallowed` (the retry is for the missing *column* only),
`test_portfolio_overview_carries_each_holdings_own_horizon`, and the prompt/UI wiring tests.
Behaviourally verified by driving the real dialog in Chromium against a stub backend — 17 assertions
over the chips, edit-prefill, clearing an override, adding a new holding with its own horizon, the
defaults form, and both themes at 390px:

```
ok   a swing holding shows ITS horizon, not the other one's
ok   a holding with no override says it follows the default
ok   editing prefills the holding's own horizon
ok   clearing sends empty strings, not a stale override
ok   a new holding posts its own horizon + risk
17 ok, 0 failed
```

**Migration: already applied** (`PYTHONPATH=. python db/migrate_holding_prefs.py`, 2026-07-30) — both
columns exist and are nullable, and the one live holding reads back `horizon=None`, i.e. still on the
account default, so no stored behaviour changed. It is idempotent and also lives in `schema.sql`. A
database without it degrades rather than breaking: `list_holdings` retries with the legacy columns and
`upsert_holding` saves the holding without the two fields — the same degradation `alert_rules` and
`fund_details` use.

---

# Round 6 — the composer (2026-07-28)

> Scope: two defects reported from real use — a scrollbar sitting in the chat input on a **single
> line** of text (**L15**), and an open chat being lost on refresh (**M21**).
>
> **L15** first: Cosmetic in effect, but it is an arithmetic error with an exact cause, and it was
> **introduced by the auto-grow itself**, which is the interesting part.
>
> **Worth knowing before you touch `app.js`:** the IIFE declares `let history = []` (the chat
> turns), which **shadows `window.history`** for the whole file. A bare `history.replaceState(...)`
> is therefore a `TypeError` at runtime, not a no-op — it threw inside the dialog router added in
> the same session and silently broke every route until it was spelled `window.history`.
> `handleLoginStatus` had always written it in full; now everything does, and
> `test_window_history_is_never_shadowed` keeps it that way.

### ✅ M21 — Refreshing an open chat throws you back to the empty state
**Where:** [frontend/web/app.js](frontend/web/app.js) — `loadConversation()` / `newChat()`, and the
hash router added for the dialogs in this same round.

**Was:** opening a saved chat sets the module-level `conversationId` and re-renders the thread, and
that is *all* it does — the URL never changes. So the app has no durable record of which
conversation is on screen, and a reload starts from scratch: `fetchAuth()` runs, `history` is empty,
and the empty state is rendered. The chat is not gone (it is still in `Recent`), but your place in
it is, and nothing about the URL hints that the page had any state to keep.

Round 6's dialog router had made Portfolio/Opportunities/Alerts addressable but stopped at dialogs,
so the conversation — the app's actual primary view — was the one thing still unaddressable. The
hash also held **one** name, so a dialog opened over a conversation would have overwritten the
conversation route even once it existed.

**Impact:** reproduced against a signed-in stub with two saved chats:

```
opened chat, thread   : 'Tell me about INFY\n\nHere is the read on INFY.\n\n10:01 am'
URL after opening     : /index.html
after refresh, thread : 'How can I help with the markets today?\n\nAsk about any NSE-li'
URL after refresh     : /index.html
```

The same absence also means a chat cannot be linked or bookmarked, and Back does not walk between
chats.

**Fix direction:** make the conversation the primary route (`#/c/<id>`) and the dialog an optional
extra segment (`#/c/<id>/portfolio`), so neither can erase the other. Compose the hash from state
rather than writing it at each call site, drive everything off `popstate`, and resolve the route
only after `/auth/me` has answered (a saved chat is ownership-scoped, so the route is meaningless
until we know who is asking). A route naming a chat that 404s — deleted, or someone else's — must
fall back to the empty state and clean the URL rather than leave a lying address in the bar.

**Guard to add:** that opening a chat writes `#/c/<id>`, that a dialog over a chat keeps both
segments, that a failed conversation load clears the route, and that the route is resolved after
auth rather than at init.

**Fixed:** the hash is now **composed from state** by `currentRoute()` — conversation first, dialog
as an optional extra segment — and written by a single `writeRoute()`. Nothing else may navigate;
`location.hash = …` no longer appears in the file, which is what stopped the two routes overwriting
each other. Navigation is `pushState`/`popstate` throughout (opening pushes, closing replaces), so
writing the URL never re-enters the router, and an `applyingRoute` guard stops `applyRoute()` →
`loadConversation()` → `writeRoute()` pushing a duplicate entry for the navigation it is already
performing.

`applyRoute()` runs at the end of `fetchAuth()`, not at init, because a saved chat is
ownership-scoped. A conversation that 404s — deleted, or someone else's link — clears
`conversationId`, replaces the URL and falls back to the empty state rather than leaving an address
that lies. `ask()` also writes the route when a brand-new chat receives its server-side id, which is
the moment it first becomes addressable; without that, refreshing straight after the first answer
still lost it.

Re-measured against a signed-in stub with two saved chats — the reported case first:

```
opening a chat writes a route     #/c/conv-alpha
REFRESH KEEPS THE CHAT            'Tell me about INFY …'      (was: the empty state)
switching chats updates the route #/c/conv-beta
Back returns to the previous chat #/c/conv-alpha
a dialog over a chat keeps BOTH   #/c/conv-alpha/opportunities
refresh restores chat AND dialog  dialogs=1
a dead chat link falls back       'How can I help …', hash ''
```

**Found while fixing it, by the round's own regression run:** refusing an auth-gated route wrote the
corrected URL *before* closing the dialog that was already open, so it swapped one wrong route for
another (`#/alerts` → `#/opportunities` behind the login box). Because the route is computed from
state, the correction has to happen *after* the state is corrected. `verify3.py` caught it on the
re-run — the reason the earlier suites are re-run rather than assumed.

**Guarded by:** `test_an_open_chat_is_addressable`,
`test_a_dialog_cannot_erase_the_conversation_route`,
`test_the_route_is_composed_from_state_not_written_by_hand` (asserts `location.hash = …` appears
nowhere), `test_a_new_chat_becomes_addressable_from_its_first_answer`,
`test_a_dead_chat_link_does_not_leave_a_lying_url`, `test_the_route_is_resolved_only_after_auth`.

### ✅ L15 — The composer paints a scrollbar it can never scroll
**Where:** [frontend/web/app.js:1611](frontend/web/app.js#L1611) — `autoGrow()`, with
[index.html:238](frontend/web/index.html#L238) (`overflow-y-auto` on `#prompt`).

**Was:** `autoGrow()` does `el.style.height = Math.min(el.scrollHeight, 180) + 'px'`. Tailwind sets
`box-sizing: border-box` globally, so that height **includes** the textarea's 1px top and bottom
border — but `scrollHeight` does not. Assigning `height = scrollHeight` therefore leaves the content
box exactly **2px shorter than its own content**, forever, and `overflow-y-auto` duly paints a
scrollbar. The box is off by precisely the border width, so it is off on *every* line count: the
scrollbar never goes away, and it can only ever scroll by 2px.

The auto-grow is what causes it. On first paint the textarea is sized by `rows="1"` and is clean;
the scrollbar appears the moment the user types the first character and `autoGrow()` runs.

**Impact:** reproduced by measuring the element in the real page:

```
on load (empty)        clientH 52  scrollH 52   -> clean
after typing "SBIN"    clientH 50  scrollH 52   -> overflow 2px, overflow-y: auto
after clearing         clientH 50  scrollH 52   -> still 2px; it never recovers
```

Reported from real use with a screenshot: the thumb sits against the inside right edge of the input
pill. (Headless Chromium runs with `--hide-scrollbars`, so the *rendering* cannot be seen there —
only the overflow that produces it. That is why the Round-5 Playwright pass, which drove this very
element repeatedly, never showed it.)

**Fix direction:** add the border widths when setting the height (border-box), and make
`overflow-y` conditional — `auto` only once the content genuinely exceeds the 180px cap, `hidden`
otherwise. The second half is not redundant: sub-pixel line-height rounding can still leave a
fraction of a pixel of overflow at some zoom levels, and a scrollbar on a box with nothing to
scroll is never correct. Also size it once at init and route `resetComposer()` through the same
function, so there is one place that knows how tall the composer should be.

**Guard to add:** assert the height calculation accounts for the border, that `overflow-y` is
conditional on the cap, and — behaviourally — that `scrollHeight === clientHeight` for a short
value, which is the necessary and sufficient condition for no scrollbar.

**Fixed:** `autoGrow()` reads the computed border widths and sets
`height = min(scrollHeight + border, 180)`, and sets `overflow-y` to `auto` **only** when the
content genuinely exceeds the cap (`hidden` otherwise). The textarea's resting class went from
`overflow-y-auto` to `overflow-hidden` so there is no scrollbar before JS runs either, `autoGrow()`
is called once at init so the first keystroke cannot resize the box, and `resetComposer()` now
routes through it instead of holding a second, wrong opinion about the height.

Re-measured in the real page — and note the resting height is **unchanged at 54px**, so the fix
moves nothing visually; it only stops the box lying about its own content:

```
on load (empty)        overflow=  0  overflow-y=hidden  h=54px
one line               overflow=  0  overflow-y=hidden  h=54px     (was overflow=2, auto)
cleared                overflow=  0  overflow-y=hidden  h=54px     (was overflow=2, auto)
three lines            overflow=  0  overflow-y=hidden  h=103px
very long (past cap)   overflow=216  overflow-y=auto    h=180px    <- correct: it can scroll
```

**Guarded by:** `test_the_composer_height_accounts_for_its_border`,
`test_the_composer_only_scrolls_at_its_cap`, `test_one_function_owns_the_composer_height`.

---

# Round 5 — the chat surface (2026-07-27)

> Scope: a UX review of the primary frontend (`frontend/web/index.html` + `app.js`) — what the app
> is like to *use*, rather than whether it computes the right answer. Most of what came out of that
> review is missing capability (no stop button, no charts, no follow-ups) and is enhancement, not
> defect; it is **not** in this ledger. The four below are defects: the code does something
> measurably wrong with what it already has.
>
> All four were reproduced by driving the real UI with Playwright against a stub backend
> (`scratchpad/stub_server.py` + `drive.py` — the repo's stated verification route for UI changes),
> not by reading the source.
>
> The common thread is that every one of them is invisible to `pytest`. The suite asserts on
> `app.js` as **text** (`test_ops_ui.py` greps it for `FALLBACK_TICKER`, tool labels, `history.pop()`),
> which catches a fabricated number but cannot catch a scroll position, a lost input, or two empty
> states that disagree. That is the gap this round documents.

### ✅ M19 — A failed turn destroys the question, and tells the user to check their backend
**Where:** [frontend/web/app.js:378](frontend/web/app.js#L378) — the `catch` in `ask()`, with
[app.js:1068](frontend/web/app.js#L1068) (`resetComposer`).

**Was:** the composer is cleared by `resetComposer()` *before* `ask()` runs, and the failure path
renders a terminal bubble and drops the turn from `history`. There is no `AbortController`, no
retry affordance, and nothing anywhere holds the text the user typed. So a transient 500 — or a
Render cold start, or the Gemini daily quota, which a real visitor hits after roughly five
questions — ends the interaction: the only recovery is to retype the question from memory.

The message is also written for whoever is running the server, not whoever is using the app.

**Impact:** reproduced against a stub backend returning 500 on `/ask/stream` and `/ask`
(`python drive.py before-fail`):

```
=== visible thread ===
How is INFY looking right now?

⚠️ Something went wrong reaching the analyst service. Is the backend running? (HTTP 500)
=== composer still holds ===
''
```

The user's question is in the transcript, gone from the composer, and un-resendable. "Is the
backend running?" is a question the user cannot answer and should never be asked.

**Fix direction:** keep the last question in memory; render Retry (re-sends it) and Edit (puts it
back in the composer) on the failure bubble; map the failure to a human sentence, keeping the
technical detail in a `title=` for whoever needs it. Separately, wire an `AbortController` so a
running request can be stopped — the same state makes the failed turn resumable.

**Fixed:** `ask()` holds the question for the life of the turn and hands it to a new
`renderFailure()`, which renders **Retry** (drops the failed exchange, re-sends) and **Edit**
(drops it, puts the text back in the composer). Both call `dropTurn()` first, so a retry reads as
one clean turn instead of stacking a second copy of the question under the first. The copy is now
*"I couldn't finish that one — the analysis service didn't respond. Your question is safe."*, with
the exception text moved to a `title=` on a **Details** hint.

A single `AbortController` (`inflight`) is passed to **both** request paths, and the send button
**becomes** the stop button while busy (`setBusy` swaps the icon and `dataset.mode`); Escape stops
too, but only when no dialog owns the key. Stopping renders *"You stopped this answer."* with the
same Retry/Edit pair, and is explicitly **never** retried through the `/ask` fallback — that would
defeat the button and re-persist the turn. The composer also **stays enabled** throughout: locking
the app's only input for 10-30s is what made a slow answer feel like a hung one.

Two things worth naming. The stop is client-side — it abandons the response we are reading, and the
server may still finish (and, for a signed-in user, save) the answer it already started, so a
stopped turn can reappear on reload; cancelling properly would need the tool loop to be
interruptible, which it isn't, and the point here is that the user is never stuck watching.
Separately, the *operator's* half of the quota message was extracted to
`model.QUOTA_OPERATOR_HINT` on stderr, so the same 429 now tells each audience something it can
act on (`model.QUOTA_MESSAGE`).

**Guarded by:** `test_a_failed_turn_keeps_the_question_and_offers_a_way_back`,
`test_the_failure_copy_does_not_ask_the_user_about_the_backend`,
`test_a_running_answer_can_be_stopped`, `test_stopping_is_never_retried_as_a_fallback`,
`test_the_composer_is_not_disabled_while_busy`,
`test_the_quota_message_is_written_for_the_user_not_the_operator`, and
`test_multi_agent_rate_limits_are_handled` — which now pins the answer to `model.QUOTA_MESSAGE`
rather than grepping for a phrase, so rewording the copy can no longer silently stop it testing
the routing it was written for.

### ✅ M20 — Auto-scroll yanks the reader back down mid-answer
**Where:** [frontend/web/app.js:103](frontend/web/app.js#L103) (`scrollDown`), called
unconditionally from [app.js:211](frontend/web/app.js#L211) (`applyEvent`), `addUser`,
`addAssistantShell` and `fillAssistant`.

**Was:** every SSE progress frame calls `scrollDown()` with no check for where the reader actually
is. A cold-symbol question emits ~10 frames over 10–30s, so anyone who scrolls up to re-read an
earlier answer while the next one is being built is dragged back to the bottom within a second, and
again on every subsequent frame. The longer the answer takes — i.e. exactly when there is most to
re-read — the more often it fires.

**Impact:** reproduced (`python scroll_repro.py`): with a four-turn thread, scroll to the top
mid-stream and wait for one more frame.

```
reader scrolled to      : scrollTop=0
after next SSE frame    : scrollTop=867  (scrollHeight=1423)
hijacked?               : True
```

**Fix direction:** only auto-scroll when the reader is already near the bottom (within ~120px);
otherwise leave the scroll position alone and offer a "jump to latest" control.

**Fixed:** `scrollDown(stick)` now takes the verdict as an argument, and each call site captures
`nearBottom()` **before** it mutates the DOM. That ordering is the whole fix and it is not
cosmetic: appending a 400px answer grows `scrollHeight`, so a check made *after* the append reports
"the reader has scrolled away" for a reader who was pinned to the bottom — the bug inverted. When
`stick` is false the scroll position is left alone and a **Jump to latest** pill appears
(`#jump-latest`), which retires itself once the reader reaches the bottom by hand.

`addUser` is the one deliberate exception and forces the scroll: sending a message *is* a request
to be at the bottom. Re-verified with the original reproduction — `scrollTop=0 -> 0`, where it was
`0 -> 867`.

**Guarded by:** `test_auto_scroll_checks_where_the_reader_is` (which asserts the `nearBottom()`
call precedes the `appendChild` in `applyEvent`, i.e. the ordering and not just the presence of a
check) and `test_no_call_site_scrolls_unconditionally_except_the_users_own_message` — a bare
`scrollDown()` anywhere in the file now fails the suite.

### ✅ L13 — "New chat" silently swaps the brand for a generic icon
**Where:** [frontend/web/index.html:170](frontend/web/index.html#L170) vs
[frontend/web/app.js:94](frontend/web/app.js#L94) (`EMPTY_HTML`).

**Was:** the empty state exists twice — once as server-served markup, once as a JS template that
replaces it on "New chat" and on opening an empty saved conversation. The two drifted: the served
one shows the Amicyt logo (with its light/dark twin, per the brand note in CLAUDE.md), the
rebuilt one shows a Lucide `trending-up` tile in a rounded square.

**Impact:** reproduced by extracting both blocks from the shipped files:

```
served on first paint : (['/assets/amicyt-logo-dark.png', '/assets/amicyt-logo.png'], [])
after 'New chat'      : ([], ['trending-up'])
identical?            : False
```

So the product loses its own logo the first time anyone starts a second chat — the one moment the
app is meant to look most like itself.

**Fix direction:** one source of truth. Keep the served markup as the template (it is what the
brand note describes) and have `showEmpty()` reuse it rather than a second hand-written copy.

**Fixed:** `EMPTY_HTML` is now **captured from the DOM** at init (`$('#empty-state').outerHTML`),
before anything can remove it, so there is exactly one empty state and it cannot drift from itself.
Deliberately not fixed by copying the logo markup into the JS template — that would leave two
copies that merely *agree today*, which is the state this bug was already in.

**Guarded by:** `test_there_is_only_one_empty_state`, which asserts app.js captures the served
markup **and** that it does not restate the empty state's own copy — the give-away of a second
hand-written version returning.

### ✅ L14 — `h-screen` puts the composer under the iOS keyboard
**Where:** [frontend/web/index.html:97](frontend/web/index.html#L97) — `<div class="flex h-screen">`.

**Was:** `h-screen` is `height: 100vh`. On mobile Safari `100vh` is the viewport with the browser
chrome *retracted* and it does not shrink when the on-screen keyboard opens, so the flex column is
taller than the visible area and its last row — the composer, the only input in the app — is pushed
underneath the keyboard on the tallest layouts. `100dvh` tracks the dynamic viewport and is what
this layout wants; nothing else in the app depends on `100vh` semantics.

**Impact:** structural, on the one element the app cannot function without. Not reproducible in
headless Chromium (no soft keyboard), which is precisely why it survived the Playwright checks the
repo already runs.

**Fix direction:** `h-[100dvh]` with `h-screen` retained as the fallback for browsers without
`dvh` (`class="h-screen h-[100dvh]"` — the later utility wins where supported).

**Fixed:** `class="flex h-screen h-[100dvh]"` — `dvh` where supported, `h-screen` as the fallback,
later utility winning. Confirmed at a 390x780 viewport that the composer's bottom edge sits inside
the viewport (742 of 780); the keyboard case itself remains untestable headlessly, which is the
honest limit of the check.

**Guard to add:** assert the app shell uses a dynamic-viewport height, so a later edit cannot
regress it to plain `h-screen`.

**Guarded by:** `test_the_app_shell_uses_the_dynamic_viewport`.

---

# Round 4 — the fund ranking never returned (2026-07-27)

> Scope: one defect reported from real use — *"Give me top 5 funds from equity which has most returns
> in last 7 years"* left the UI spinning on **"Finding funds to research"** and never produced an
> answer. Reproduced, and the reproduction split into three independent defects on the same path
> (**H10**, **H11**, **M16**) plus one in the shared DB transport (**M17**) that the user's log
> showed as an unrelated-looking `500` on `GET /alerts`.
>
> The common thread: `suggest_funds` was built and tested as a *ranking*, and every cost question —
> how many funds, how many round-trips, how many re-fetches — was left to whatever the loop happened
> to do. What it happened to do was ~51 funds × several network calls each, in series, with a
> re-fetch that fired forever.

### ✅ H10 — A cross-category fund ranking never returned (the reported bug)
**Where:** [orchestrator/tools.py](orchestrator/tools.py) — `_collect_cards` / `suggest_funds`.

**Was:** `suggest_funds` with no `category` ranks across `fund_universe.all_curated()` — **51 funds**.
`_collect_cards` walked them **in series**, calling `_fund_card` per fund, and each card is a
`resolve_fund` + `ingest_fund` (freshness read, and an mfapi fetch plus ~10 batched `price_history`
upserts when stale) + a `fund_details` read + `_latest_close` + `_fund_return` (2-3 more point
reads). That is ~5-7 sequential PostgREST round-trips per fund even when nothing is fetched, and a
full ~20-year NAV re-write per fund when something is. `limit` was passed into `_collect_cards` and
**never used** — the parameter existed but bounded nothing.

**Impact:** the tool never returns inside any reasonable turn, and there is no timeout anywhere on
the path, so `/ask/stream` holds the SSE connection open and the frontend checklist spins on
"Finding funds to research" indefinitely. The turn never reaches `_ask_epilogue`, so it is never even
logged — the reported question has **no row in `interaction_log`**, which is why the failure is
invisible from `/admin/traces`. Reproduced:

```
$ python -c "tools.suggest_funds(horizon='7y', limit=5)"
   ... killed at 19m04s, still running, no output
```

**Fix direction:** the candidate pool must stay whole — truncating it to `limit` first would return
"the first five in file order", not the top five, i.e. a *wrong answer* rather than a slow one. So
bound the **cost** instead: run the per-fund work on a bounded `ThreadPoolExecutor` (it is all I/O),
batch the "which of these 51 are cached?" probe into one `in_()` query instead of 51, and cap the
number of funds that may trigger a LIVE fetch per call (`MAX_COLD_FUND_FETCHES`). A fund that is
merely a day **stale** is priced from cache — a day-old NAV cannot move a 7-year CAGR, and skipping
it would silently drop a real candidate. Only a fund with *no* cached NAV can spend the budget.
Whatever could not be priced is reported in a new `coverage` block + `coverage_note`, so a partial
ranking is stated as one rather than presented as the whole list (the same rule `scan_market`'s
`events_note` follows for a partially cached earnings calendar).

**Now:** measured on the same call, same machine — **19m+ (killed) → 38.4s cold / 8.0s warm** for
the 51-fund cross-category rank, **0.9s** for a single category. The nightly pre-warm in
`refresh_cached_symbols` already caches the curated list, so the steady state spends zero live
fetches.

**Guarded by:** `test_the_ranking_bounds_live_fetches_but_never_drops_a_cached_candidate` (the
budget is respected, every *cached* candidate is still priced, and the coverage note appears),
`test_a_full_pool_reports_full_coverage_and_no_caveat`, `test_a_cache_only_card_never_reaches_the_network`.

---

### ✅ H11 — "Deepen once and retry" re-fetched the fund's entire history on EVERY call, forever
**Where:** [orchestrator/tools.py](orchestrator/tools.py) — `_fund_return._from`.

**Was:** M15 added an auto-deepen: if the cached NAV window starts *after* the horizon's target date,
the fund may have been cached under the old 6-year `HISTORY_CAP_DAYS`, so re-fetch it at full depth
and retry. The comment said "deepen once and retry" and **nothing enforced the once**. Worse, the
condition cannot distinguish the two reasons a window starts too late:

| cache starts after the target because… | re-fetching… |
|---|---|
| it was written under the old 6y cap | genuinely deepens it — this is the case M15 was for |
| **the fund is younger than the horizon** | returns byte-identical data, forever |

A fund launched in 2019 has no 7-year return and never will, so on *every single call* it re-pulled
its whole ~20-year NAV history (an mfapi fetch + ~10 batched upserts) to re-learn that. Reproduced —
note the cached span already starts at the fund's inception, and that the answer is correctly
`available: False` both times:

```
147794 cached NAV span 2019-12-26 -> 2026-07-24
   call1: 11.1s forced-refetches=1  {'requested': '7-year', 'available': False,
                                     'reason': "the fund's NAV history doesn't reach back that far"}
   call2: 18.0s forced-refetches=1          <-- same fund, same answer, refetched AGAIN
151130 cached NAV span 2022-11-28 -> 2026-07-24
   call1: 16.9s forced-refetches=1
   call2: 12.7s forced-refetches=1
122639 cached NAV span 2013-05-28 -> 2026-07-24
   call1:  1.2s forced-refetches=0  {'available': True, 'return_pct': 19.71, ...}
```

**Impact:** 11-18s of pure waste per young fund per question, permanently — it never converges,
because the thing it re-fetches is the thing that told it to re-fetch. It also hits the single-fund
tool: `get_fund_overview("<any fund younger than the horizon>", horizon="10y")` pays it too. Across
H10's 51-fund ranking this was the dominant term.

**Fix direction:** ask whether a deeper fetch *can* help before making one (`_should_deepen`), and
say no when (a) this process already deepened this fund, (b) the cached span already equals the
current cap — the window IS the cap, so a re-fetch returns the same window, or (c) the
`fund_details` row is FRESH, meaning it was written under the current cap within `FRESH_HOURS` and
its short window is therefore the fund's whole life, not a stale cap. Also skip the deepen entirely
when the caller is inside H10's cache-only budget (`allow_fetch=False`), so "no network" means no
network.

**Guarded by:** `test_a_fund_younger_than_the_horizon_deepens_at_most_once` (four calls, one fetch,
identical honest answer each time), `test_a_fresh_fund_is_never_deepened_for_a_horizon_it_cannot_reach`.

---

### ✅ M16 — "funds from equity" was refused as an unknown category
**Where:** [data_pipeline/fund_universe.py](data_pipeline/fund_universe.py) `resolve_category` →
[orchestrator/tools.py](orchestrator/tools.py) `suggest_funds`.

**Was:** `resolve_category` can only match one of the eight curated categories or fail. The user's
literal words — *"top 5 funds from **equity**"* — match none of them, so `suggest_funds` returned:

```
{'query': 'equity',
 'error': "'equity' isn't a fund category I keep a curated list for",
 'known_categories': ['Flexi Cap', 'Large Cap', 'Nifty 50 Index', 'Mid Cap',
                      'Small Cap', 'ELSS', 'Balanced Advantage', 'Aggressive Hybrid']}
```

**Impact:** a refusal of a perfectly answerable question, and an incoherent one — six of the eight
categories it offers back *are* equity. "Equity" names a **breadth**, not a category, and the code
had no way to express that, so the most natural phrasing there is fell into the error branch. (It
is also the phrasing that dodges H10's worst case, since the model's other option — omitting
`category` — is the 51-fund path that never returns.)

**Fix direction:** `resolve_scope(text) -> (category, seed_pairs, scope_label)`, wider than a
category lookup: an exact category still wins, "all"/"any" ranks across everything, and
equity/breadth words rank across `EQUITY_CATEGORIES` — the six PURE-equity ones. Balanced Advantage
and Aggressive Hybrid are deliberately excluded: they hold bonds, so their return is not comparable
to a small-cap's on a raw ranking, and a user who says "equity" did not ask for a hybrid. Genuinely
unknown categories ("crypto fund") are still refused, unchanged.

**Guarded by:** `test_equity_is_a_scope_not_an_unknown_category` (incl. no hybrids in the pool),
`test_a_named_category_still_beats_a_breadth_word`, `test_genuinely_unknown_categories_are_still_refused`.

---

### ✅ M17 — A dropped Supabase connection was a 500, and silently dropped writes
**Where:** [db/client.py](db/client.py) — the shared PostgREST session; surfaced at
[db/alerts.py:41](db/alerts.py#L41) and `data_pipeline/ingest_funds._upsert_fund_details`.

**Was:** postgrest-py builds its httpx session with `http2=True`, and `send_with_retry` retries only
on a **503/520 response** — never on a transport-level failure. So when Supabase's edge closed a
pooled connection that we then reused, `httpx.RemoteProtocolError: Server disconnected` came
straight out of `.execute()`. Reported by the user as a 500 on an endpoint that has nothing to do
with funds:

```
INFO: 127.0.0.1:50808 - "GET /alerts HTTP/1.1" 500 Internal Server Error
  File "/var/www/html/AI-Stock/db/alerts.py", line 41, in list_alerts
    return q.order("created_at", desc=True).limit(limit).execute().data or []
  File ".../httpcore/_sync/http2.py", line 443, in _read_incoming_data
    raise RemoteProtocolError("Server disconnected")
httpx.RemoteProtocolError: Server disconnected
```

**Impact:** two faces of one mechanism. On a read it is a user-visible **500** (`db/alerts.py` has no
try/except — correctly, since an empty bell would be a silent lie). On a **write** it is worse and
quieter: under H10's now-concurrent ranking it dropped `fund_details` upserts, and those funds came
back displaying their curated **placeholder** names instead of their real scheme names — observed
mid-fix as `Quant Mid Cap` where every other row read `quant Mid Cap Fund - Growth Option - Direct
Plan`. A fund displayed under a name that is not its registered name is exactly the class of error
`resolve_fund` exists to prevent.

**Fix direction:** fix the mechanism once, in the one place connection logic lives. Give both
supabase clients (anon *and* service-role — covering only one leaves half the 500s) an httpx session
that is **HTTP/1.1** with a short `keepalive_expiry`, so an idle socket is discarded by us before the
edge closes it; h2's GOAWAY-on-idle is what produced the `httpcore/_sync/http2.py` traceback and we
multiplex nothing. Plus a bounded retry whose policy is explicit and conservative: GET/HEAD are
idempotent and always safe to repeat; every other method is retried **only** on `ConnectError`
(no socket was established, so the write provably never landed). A POST that died *after* being sent
is not retried — duplicating an `interaction_log` insert is worse than surfacing the error.

**Guarded by:** `tests/test_db_transport.py` — `test_a_dropped_read_is_retried_and_succeeds`,
`test_a_dropped_write_is_NOT_retried` / `..._not_retried_by_the_loop_either`,
`test_a_write_that_never_connected_may_be_repeated`,
`test_retries_are_bounded_and_the_real_error_still_surfaces`,
`test_both_supabase_clients_get_the_retrying_session`.

---

### ✅ M18 — A mutual fund was priced through the yfinance stock path
**Where:** [orchestrator/tools.py](orchestrator/tools.py) `_latest_close`.

**Was:** `_latest_close` falls back to `ingest_symbol(symbol)` when a instrument has no cached close.
`get_fund_overview` and `_fund_card` both call it with a **fund** symbol, so an uncached fund went
out to yfinance as `MF:133035.NS` and then `MF:133035.BO`. Found in the H10 reproduction output:

```
HTTP Error 404: {"error":{"code":"Not Found","description":"Quote not found for symbol: MF:133035.NS"}}
$MF:133035.NS: possibly delisted; no price data found (period=2y)
HTTP Error 404: {"error":{"code":"Not Found","description":"Quote not found for symbol: MF:133035.BO"}}
```

**Impact:** two guaranteed-404 network round-trips per uncached fund (51 of them in a cold ranking),
and it contradicts the rule the rest of the fund path is built on — CLAUDE.md v6 §4: *"a
`mutual_fund` branch routes to the NAV fetcher, **never** yfinance"*. Yahoo happens to 404 on an
`MF:`-prefixed ticker today, so no wrong number reached a user; the rule is the point, since an
exchange close is not a fund's NAV.

**Fix direction:** `_latest_close` refuses the stock fetcher for an `MF:` symbol (`_is_fund_symbol`).
The guard lives in `_latest_close` rather than its callers because the invariant belongs to every
caller, present and future.

**Guarded by:** `test_a_fund_is_never_priced_through_the_stock_fetcher`.

---

### ✅ L12 — A test poisoned Screener's page cache for the rest of the pytest process
**Where:** [tests/test_ops_ui.py:114](tests/test_ops_ui.py#L114) —
`test_screener_page_is_fetched_once_per_symbol_per_day`.

**Was:** the test stubs `screener._get` to return `("View Standalone", None)` — a soup of **None** —
and calls `fetch_company("INFY")` / `("TCS")`, so the module-level, day-keyed `_page_cache` ends up
holding `CompanyPage(soup=None)` for both. It cleared the cache on the way **in** and never on the
way **out**, and `monkeypatch` restores `_get` but not the dict it filled. Every later test in the
same process that priced INFY or TCS through Screener then got the poisoned page — and `quote()`'s
guard is `if page else None`, which a truthy dataclass with a null `soup` sails straight through.

**Impact:** found by this round's full run, where `test_tools_live.py::test_get_price_history_returns_real_dated_candles`
(`SYMBOL = "INFY"`) failed:

```
data_pipeline/screener.py:169: in quote
    return parse_quote(page.soup) if page else None
soup = None, today = datetime.date(2026, 7, 27)
>       label = soup.find(string=_PRICE_LABEL_RE)
E       AttributeError: 'NoneType' object has no attribute 'find'
```

It passes in isolation and fails in the suite, and the failure reads as *"Screener is down / rate-
limiting us"* — a diagnosis this repo has genuinely had before (see the docstring on
`test_company_name_never_resolves_over_the_network`). That is the real cost: a test-isolation bug
wearing a production bug's clothes.

**Fix direction:** `monkeypatch.setattr(screener, "_page_cache", {})` instead of `.clear()` — the
test gets a private cache and pytest restores the real one automatically. Deliberately NOT fixed by
teaching `parse_quote` to tolerate a null soup: `_get` cannot produce that state, so a production
guard there would only make a future test-only corruption harder to see.

**Guarded by:** the fix is the guard (the leak is structurally impossible now);
`pytest tests/test_ops_ui.py tests/test_tools_live.py` in one process is the reproduction, and it
is now green.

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
