"""Regression tests for the ops/UI findings (BUGS.md C5, H3, L1, L5, L6, L7, L9)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _strip_js_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"^\s*//.*$", "", src, flags=re.M)


def _strip_py_comments(src: str) -> str:
    src = re.sub(r'"""(.*?)"""', "", src, flags=re.S)
    return re.sub(r"^\s*#.*$", "", src, flags=re.M)


# Comments are stripped: these tests assert on what the code DOES. A comment that names the thing
# it removed ("this used to render 24,891.40") is documentation worth keeping, not a violation.
APP_JS_RAW = (ROOT / "frontend" / "web" / "app.js").read_text()
APP_JS = _strip_js_comments(APP_JS_RAW)
STREAMLIT = _strip_py_comments((ROOT / "frontend" / "app.py").read_text())
WORKFLOW = (ROOT / ".github" / "workflows" / "daily_pipeline.yml").read_text()


# --------------------------------------------------------------------------- C5
def test_no_hardcoded_index_values_in_the_frontend():
    """BUGS.md C5 — the header used to paint invented NIFTY/SENSEX quotes when /ticker failed.

    The product's entire premise is that every number on screen is real and checkable. A
    placeholder styled exactly like a live quote is indistinguishable from one.
    """
    assert "FALLBACK_TICKER" not in APP_JS

    # No number that looks like an index level (e.g. 24,891.40 / 81,742.10) may be literal.
    literals = re.findall(r"'\d{2},\d{3}\.\d{2}'", APP_JS)
    assert not literals, f"hardcoded index-like values still present: {literals}"

    for ghost in ("24,891.40", "81,742.10", "51,983.65"):
        assert ghost not in APP_JS


def test_the_ticker_says_so_when_it_has_no_data():
    assert "Live index data unavailable" in APP_JS


# --------------------------------------------------------------------------- C4 (UI half)
def test_every_tool_has_a_human_label_in_the_progress_checklist():
    """An unlabelled tool renders as a raw function name in the live checklist."""
    from orchestrator.tools import ACTIVE_REGISTRY

    labels = re.search(r"const TOOL_LABELS = \{(.*?)\};", APP_JS, re.S).group(1)
    for tool in ACTIVE_REGISTRY:
        assert f"{tool}:" in labels, f"{tool} has no human label in app.js"


# --------------------------------------------------------------------------- H3
def test_the_daily_cron_has_the_key_the_portfolio_monitor_needs():
    """Without SUPABASE_SERVICE_KEY the monitor raised every night and the alerts feature was dead."""
    assert "SUPABASE_SERVICE_KEY" in WORKFLOW


def test_a_configured_stage_that_crashes_is_loud():
    """'skipped' and 'crashed' used to print the same line, which is how H3 hid for so long."""
    from data_pipeline import run_daily

    with pytest.raises(RuntimeError):
        run_daily._stage("boom", lambda: (_ for _ in ()).throw(RuntimeError("kaboom")))


def test_an_unconfigured_stage_is_skipped_quietly(monkeypatch, capsys):
    from data_pipeline import run_daily

    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    ran = []
    run_daily._stage("monitor", lambda: ran.append(1), requires="SUPABASE_SERVICE_KEY")
    assert ran == []
    assert "skipped" in capsys.readouterr().out


# --------------------------------------------------------------------------- L1
def test_multi_agent_rate_limits_are_handled(monkeypatch):
    """The MULTI_AGENT branch used to return BEFORE the try/except, so a 429 escaped as a 500."""
    from google.genai import errors as genai_errors

    from orchestrator import model

    monkeypatch.setenv("MULTI_AGENT", "1")

    class _Err(genai_errors.ClientError):
        def __init__(self):
            self.code = 429
            self.message = "quota"

    import orchestrator.multi_agent as ma
    monkeypatch.setattr(ma, "run", lambda *a, **k: (_ for _ in ()).throw(_Err()))

    out = model.ask_traced("hi there")            # must NOT raise
    # Pinned to the constant, not to a phrase: the copy is user-facing and will be reworded, and
    # a test that greps for wording quietly stops testing the routing it was written to test.
    assert out["answer"] == model.QUOTA_MESSAGE


# --------------------------------------------------------------------------- L5
def test_screener_page_is_fetched_once_per_symbol_per_day(monkeypatch):
    """repair_close + cross_check_close + get_fundamentals each hit the same page independently."""
    from data_pipeline import screener

    calls = []
    monkeypatch.setattr(screener, "_get", lambda url: (calls.append(url), ("View Standalone", None))[1])
    # Swap the cache rather than clear it (BUGS L12). The stub `_get` returns a soup of None, so
    # this test mints `CompanyPage(soup=None)` — a state `_get` can never actually produce. Clearing
    # only on the way IN left those entries in the module-level, day-keyed cache for the rest of the
    # pytest process, and the next test to price INFY or TCS through Screener died in `parse_quote`
    # with `'NoneType' object has no attribute 'find'` — a failure that reads as Screener being down.
    monkeypatch.setattr(screener, "_page_cache", {})

    screener.fetch_company("INFY")
    screener.fetch_company("INFY")
    screener.fetch_company("INFY")
    assert len(calls) == 1, f"page refetched {len(calls)}x for the same symbol"

    screener.fetch_company("TCS")
    assert len(calls) == 2, "a different symbol must still be fetched"


# --------------------------------------------------------------------------- L6
def test_a_failed_turn_does_not_leave_a_dangling_user_message():
    catch = re.search(r"\} catch \(e\) \{(.*?)\n    \} finally \{", APP_JS, re.S).group(1)
    assert "history.pop()" in catch


# --------------------------------------------------------------------------- L7
def test_the_streamlit_fallback_has_no_mock_ui():
    """CLAUDE.md: the UI surfaces only real features. The fallback kept advertising dead pages."""
    for fiction in ("Watchlist", "Learn", "Free plan"):
        assert fiction not in STREAMLIT, f"mock UI element still present: {fiction}"


def test_the_streamlit_fallback_personalises_answers():
    assert "build_memory_block" in STREAMLIT
    assert "user_memory=memory" in STREAMLIT


# --------------------------------------------------------------------------- L8
def test_the_gemini_default_agrees_across_code_and_docs():
    from orchestrator.model import MODEL_NAME  # noqa: F401  (import proves it loads)
    import orchestrator.model as m

    default = re.search(r'GEMINI_MODEL", "([^"]+)"', Path(m.__file__).read_text()).group(1)
    example = re.search(r"^GEMINI_MODEL=(.+)$",
                        (ROOT / ".env.example").read_text(), re.M).group(1).strip()
    assert default == example, f"code default {default!r} != .env.example {example!r}"


# --------------------------------------------------------------------------- L9
def test_fundamentals_period_is_stable_when_the_pl_table_fails_to_parse():
    """`period` is half the unique key, so a today's-date fallback inserted a NEW row every fetch."""
    from data_pipeline.ingest_fundamentals import UNKNOWN_PERIOD

    assert UNKNOWN_PERIOD == "unknown"
    assert not re.match(r"\d{4}-\d{2}-\d{2}", UNKNOWN_PERIOD)


def test_an_unknown_period_is_reported_as_null_not_as_a_date():
    import orchestrator.tools as t

    src = Path(t.__file__).read_text()
    assert 'None if r["period"] == "unknown" else r["period"]' in src


# ===========================================================================================
# Round 5 — the chat surface (BUGS.md M19, M20, L13, L14)
#
# These are text assertions on the shipped frontend, like the rest of this file. They pin the
# STRUCTURE of each fix (the state exists, the guard is applied, the copy is gone) — the
# BEHAVIOUR is verified by driving the real UI with Playwright, which is what found all four.
# ===========================================================================================

# --------------------------------------------------------------------------- M19
def test_a_failed_turn_keeps_the_question_and_offers_a_way_back():
    """The question used to be unrecoverable: cleared from the composer, dropped from history,
    and answered with a dead-end bubble. Retry/Edit both need the original text in hand."""
    fail = re.search(r"function renderFailure\((.*?)\n  \}\n", APP_JS, re.S).group(0)
    assert "ask(text)" in fail, "Retry must re-send the original question"
    assert "els.input.value = text" in fail, "Edit must put the question back in the composer"
    # Retry/Edit remove the failed exchange first — otherwise a retry stacks a second copy of
    # the same question under the first.
    assert "dropTurn" in fail


def test_the_failure_copy_does_not_ask_the_user_about_the_backend():
    """`Is the backend running?` is a question the reader cannot answer. Comments are stripped
    here, so the note explaining what was removed is allowed to keep saying it."""
    assert "Is the backend running?" not in APP_JS


def test_a_running_answer_can_be_stopped():
    """A 10-30s answer with no way out reads as a hang. The send button becomes the stop button."""
    assert "new AbortController()" in APP_JS
    assert "inflight.abort()" in APP_JS
    # The signal has to reach BOTH request paths, or stopping works only when SSE is available.
    assert APP_JS.count("signal") >= 4
    assert re.search(r"if \(busy\) \{ stopAsk\(\); return; \}", APP_JS)


def test_stopping_is_never_retried_as_a_fallback():
    """The /ask fallback exists for a stream that never started. Re-sending a turn the user just
    cancelled would defeat the button and re-persist the turn server-side."""
    assert "streamErr.name === 'AbortError'" in APP_JS


def test_the_composer_is_not_disabled_while_busy():
    """Locking the only input for the length of an answer is what made slow feel like broken."""
    busy_fn = re.search(r"function setBusy\(on\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "els.input.disabled" not in busy_fn


# --------------------------------------------------------------------------- M20
def test_auto_scroll_checks_where_the_reader_is():
    """Every SSE frame used to scroll to the bottom unconditionally, dragging a reader who had
    scrolled up back down — once per frame, for the whole answer."""
    assert "function scrollDown(stick = true)" in APP_JS
    assert re.search(r"if \(!stick\) \{[^}]*jumpBtn[^}]*\}", APP_JS)
    # The verdict must be captured BEFORE the DOM grows: appending a 400px answer would
    # otherwise make "am I near the bottom?" false for a reader who was pinned to it.
    apply_ev = re.search(r"function applyEvent\(row, ev\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert apply_ev.index("nearBottom()") < apply_ev.index("appendChild")
    assert "scrollDown(stick)" in apply_ev


def test_no_call_site_scrolls_unconditionally_except_the_users_own_message():
    """Sending is an explicit request to be at the bottom; nothing else may assume it."""
    forced = re.findall(r"scrollDown\(true\)", APP_JS)
    assert len(forced) == 2, "only addUser and the jump-to-latest button may force a scroll"
    assert "scrollDown()" not in APP_JS, "a bare scrollDown() is the old unconditional behaviour"


# --------------------------------------------------------------------------- L13
def test_there_is_only_one_empty_state():
    """The served markup showed the Amicyt logo; a second hand-written copy in app.js showed a
    generic icon, so 'New chat' silently dropped the brand. Now captured from the DOM."""
    assert "$('#empty-state')" in APP_JS
    assert "served.outerHTML" in APP_JS
    # The give-away of a second copy: app.js must not restate the empty state's own content.
    assert "How can I help with the markets today?" not in APP_JS


# --------------------------------------------------------------------------- L14
def test_the_app_shell_uses_the_dynamic_viewport():
    """100vh does not shrink for the iOS keyboard, which pushed the composer out of reach."""
    index = (ROOT / "frontend" / "web" / "index.html").read_text()
    shell = re.search(r'<div class="flex h-screen[^"]*"', index).group(0)
    assert "h-[100dvh]" in shell, "the app shell must track the dynamic viewport"


# --------------------------------------------------------------------------- UX additions
def test_the_answer_reveal_cannot_show_text_the_final_answer_does_not_have():
    """verify.review() rewrites the answer post-hoc, so text may never be streamed from the
    server. Revealing the ALREADY-FINAL string is display-only — and it must split on blank
    lines, never mid-token, or a prefix cut inside `**bold` renders as broken markdown."""
    reveal = re.search(r"function revealAnswer\((.*?)\n  \}\n", APP_JS, re.S).group(0)
    assert r"split(/\n{2,}/)" in reveal
    assert "renderMd(blocks.slice(0, i).join('\\n\\n'))" in reveal
    # It always settles on the complete text, whatever happens in between.
    assert "bodyEl.innerHTML = renderMd(text)" in reveal


def test_the_charts_never_plot_the_band():
    """Hard rule #1: the calibrated probability is never surfaced. A band drawn as a position on
    a scale is a percentage the reader can measure with a ruler, so it is rendered as a WORD."""
    rsi = re.search(r"function rsiCard\(pred\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "confidence_band" in rsi
    # the band appears only as escaped text, never as a coordinate/width/percentage
    assert not re.search(r"(cx|cy|x1|x2|width|stroke-dasharray)=\"\$\{[^}]*band", rsi)
    assert "esc(band)" in rsi


def test_a_moving_average_outside_the_drawn_window_is_stated_not_clamped():
    """Clamping it to an edge would draw a line at a price the stock never traded near."""
    spark = re.search(r"function sparkCard\(ph, pred\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "offscale" in spark and "outside this window" in spark


def test_followups_come_from_resolved_symbols_not_the_answer_prose():
    """The titles.py lesson: prose names peer companies the user never asked about, and a
    follow-up chip about the wrong company is a wrong answer waiting to be clicked."""
    fu = re.search(r"function followUpsFor\(evidence, toolsCalled\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "e.result" in fu and "r.symbol" in fu
    assert "answer" not in fu, "follow-ups must never be derived from the answer text"


def test_every_answer_carries_the_time_it_was_produced():
    """A price quoted at 10:05 is misleading by 15:30, and a reloaded month-old chat used to
    render its figures in exactly the same style as a live one."""
    assert "function stampTime(" in APP_JS
    assert "stampTime(meta, opts.at || new Date())" in APP_JS
    # Replayed history must use the message's OWN saved time, not now.
    assert "{ replay: true, at: m.created_at }" in APP_JS


def test_saved_messages_carry_their_timestamp_from_the_database():
    from db import chats

    src = Path(chats.__file__).read_text()
    assert "created_at" in re.search(r'\.select\("id,role,content[^"]*"\)', src).group(0)


def test_a_downvote_can_say_what_went_wrong():
    """Loop 1 is a weekly human review of BATCHED fixes, which needs a category to batch on."""
    from backend.main import FeedbackRequest

    reasons = FeedbackRequest.model_fields["reason"].annotation
    assert "wrong-company" in str(reasons), "the failure resolve.py guards must be countable"
    # The verdict is sent before the reason is asked for, so an ignored follow-up loses nothing.
    send = re.search(r"async function sendFeedback\((.*?)\n  \}\n", APP_JS, re.S).group(0)
    assert send.index("postFeedback(id, token, value)") < send.index("What went wrong?")


def test_a_reason_is_stored_without_losing_the_verdict():
    """`interaction_log.feedback` is read by every existing Loop-1 consumer as up/down."""
    src = Path(__file__).resolve().parent.parent / "backend" / "main.py"
    assert 'f"{req.feedback}:{req.reason}" if req.reason else req.feedback' in src.read_text()


def test_the_quota_message_is_written_for_the_user_not_the_operator():
    """With ~20 free calls/day at 2-5 a question, a visitor reaches this after ~5 questions."""
    from orchestrator.model import QUOTA_MESSAGE

    for operator_only in ("GEMINI_MODEL", ".env", "billing", "gemini-2.5"):
        assert operator_only not in QUOTA_MESSAGE, f"{operator_only!r} means nothing to a user"


def test_a_question_can_be_copied_and_edited():
    """The answer had Copy; the question — the thing a user is most likely to want to reuse or
    fix a typo in — had nothing."""
    add_user = re.search(r"function addUser\(text\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "'Copy question'" in add_user
    assert "'Edit and ask again'" in add_user
    # Hover-only actions are invisible on touch, where there is no hover.
    assert "md:opacity-0 md:group-hover:opacity-100" in add_user


def test_editing_a_question_asks_again_rather_than_rewriting_the_transcript():
    """A signed-in user's earlier turn is already saved server-side and there is no API to delete
    messages after a point, so an in-place edit would show one thing now and another after a
    reload. The failure path is the one place a turn may be dropped — it never got an answer."""
    add_user = re.search(r"function addUser\(text\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "dropTurn" not in add_user
    assert "row.remove()" not in add_user
    assert "els.input.value = text" in add_user


def test_up_arrow_recalls_a_previous_question():
    """"Like other AIs": Up in the composer walks back through what you already asked."""
    assert "function recall(step)" in APP_JS
    assert "sentQuestions.push(text)" in APP_JS
    assert re.search(r"e\.key === 'ArrowUp'.*?recall\(-1\)", APP_JS, re.S)
    assert re.search(r"e\.key === 'ArrowDown'.*?recall\(1\)", APP_JS, re.S)


def test_recall_does_not_hijack_a_real_draft():
    """Up must keep moving the caret between the lines of a multi-line question. It only takes
    over when there is nothing to navigate within — an empty box, or a walk already going."""
    guard = re.search(r"const upCanRecall = \(\) => (.*?);", APP_JS, re.S).group(1)
    assert "els.input.value === ''" in guard
    assert "recallIdx !== null" in guard


def test_recall_gives_the_draft_back():
    """Walking into history must not silently eat what you were half-way through typing."""
    assert "recallDraft = els.input.value" in APP_JS
    recall = re.search(r"function recall\(step\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "setComposer(recallDraft)" in recall, "walking past the newest restores the draft"
    assert "if (next < 0) return true" in recall, "the oldest question must not wrap around"


def test_a_question_whose_answer_failed_is_still_recallable():
    """It is popped from `history` (two consecutive user turns would break the next request) —
    but it is exactly the question you most want back."""
    assert "sentQuestions.pop()" not in APP_JS
    ask_fn = re.search(r"async function ask\(text\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert ask_fn.index("sentQuestions.push(text)") < ask_fn.index("try {")


def test_recall_is_scoped_to_the_conversation_on_screen():
    """Recalling a question from a chat you have navigated away from would be baffling."""
    for fn in ("function newChat(opts = {})", "async function loadConversation(id, opts = {})",
               "function restoreLocalThread()"):
        block = re.search(re.escape(fn) + r" \{(.*?)\n  \}", APP_JS, re.S).group(1)
        assert "sentQuestions" in block, f"{fn} does not reset the recall list"


# --------------------------------------------------------------------------- L15
def test_the_composer_height_accounts_for_its_border():
    """`box-sizing: border-box` means `height` INCLUDES the border but `scrollHeight` does not, so
    `height = scrollHeight` left the content box 2px short of its own content — forever, on every
    line count — and `overflow-y: auto` painted a scrollbar on one line of text."""
    grow = re.search(r"function autoGrow\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "borderTopWidth" in grow and "borderBottomWidth" in grow
    assert "el.scrollHeight + border" in grow


def test_the_composer_only_scrolls_at_its_cap():
    """A scrollbar on a box with nothing to scroll is never right; sub-pixel line-height rounding
    can leave a fraction of a pixel of overflow even with the arithmetic correct."""
    grow = re.search(r"function autoGrow\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "el.style.overflowY = needed > COMPOSER_MAX_PX ? 'auto' : 'hidden'" in grow
    index = (ROOT / "frontend" / "web" / "index.html").read_text()
    textarea = re.search(r'<textarea id="prompt".*?></textarea>', index, re.S).group(0)
    assert "overflow-y-auto" not in textarea, "the resting state must not be `auto`"
    assert "overflow-hidden" in textarea


def test_one_function_owns_the_composer_height():
    """resetComposer used to set `height: auto` itself, which is a second, wrong opinion."""
    reset = re.search(r"function resetComposer\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "autoGrow()" in reset
    assert "style.height" not in reset


# --------------------------------------------------------------------------- M21
def test_an_open_chat_is_addressable():
    """Opening a saved chat only set a JS variable, so a refresh threw you back to the empty
    state — the conversation, the app's primary view, was the one thing with no URL."""
    load = re.search(r"async function loadConversation\(id, opts = \{\}\) \{(.*?)\n  \}\n",
                     APP_JS, re.S).group(1)
    assert "writeRoute()" in load
    route = re.search(r"function currentRoute\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "parts.push('c', conversationId)" in route


def test_a_dialog_cannot_erase_the_conversation_route():
    """The hash held ONE name, so opening Portfolio while reading a chat would have dropped the
    chat. The conversation is the primary segment and the dialog is an optional extra."""
    route = re.search(r"function currentRoute\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert route.index("conversationId") < route.index("activeDialog"), \
        "the conversation must come first in the route"
    parse = re.search(r"function parseRoute\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "conv: parts[1], dialog: parts[2]" in parse


def test_the_route_is_composed_from_state_not_written_by_hand():
    """Writing the URL at each call site is exactly how one route came to overwrite another."""
    assert "function writeRoute(" in APP_JS
    # `location.hash = …` anywhere is a second, competing way to navigate.
    assert not re.search(r"location\.hash\s*=", APP_JS), "navigate via writeRoute(), not location.hash"


def test_a_new_chat_becomes_addressable_from_its_first_answer():
    """The id only exists once the server has saved the turn; without this, refreshing right
    after the first reply still lost the chat."""
    ask_fn = re.search(r"async function ask\(text\) \{(.*?)\n  \}\n", APP_JS, re.S).group(1)
    assert "writeRoute({ replace: true })" in ask_fn


def test_a_dead_chat_link_does_not_leave_a_lying_url():
    """A deleted chat, or someone else's, must fall back to the empty state — not sit behind a
    URL claiming to be a conversation."""
    load = re.search(r"async function loadConversation\(id, opts = \{\}\) \{(.*?)\n  \}\n",
                     APP_JS, re.S).group(1)
    catch = load[load.index("} catch"):]
    assert "conversationId = null" in catch
    assert "writeRoute({ replace: true })" in catch
    assert "showEmpty()" in catch


def test_the_route_is_resolved_only_after_auth():
    """A saved chat is ownership-scoped, so `#/c/<id>` means nothing until /auth/me has answered."""
    fetch_auth = re.search(r"async function fetchAuth\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "applyRoute()" in fetch_auth
    # Exactly one call site — the popstate listener passes the function by reference, so a second
    # `applyRoute();` would be an init-time call that runs before /auth/me has answered.
    assert APP_JS.count("applyRoute();") == 1, "applyRoute must only be called once auth is known"


# --------------------------------------------------------------------------- dialogs as routes
def test_the_dialogs_are_addressable():
    """They were modals: not linkable, gone on refresh. `/#/portfolio` now reopens the portfolio."""
    assert "async function applyRoute()" in APP_JS
    assert "window.addEventListener('popstate', applyRoute)" in APP_JS
    for name in ("portfolio", "opportunities", "alerts"):
        assert f"registerDialog('{name}'" in APP_JS, f"{name} is not registered as a dialog"


def test_only_one_dialog_can_be_open():
    """Four independent open/close pairs meant two could be stacked, with one Escape closing both."""
    open_fn = re.search(r"function openDialog\(name, opts = \{\}\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "if (activeDialog) closeDialog({ route: false });" in open_fn


def test_there_is_exactly_one_escape_handler():
    """Precedence has to be explicit: dialog, then drawer, then stop the answer. Independent
    handlers are how closing a dialog could also cancel a running request."""
    handlers = re.findall(r"if \(e\.key !== 'Escape'\) return;", APP_JS)
    assert len(handlers) == 1, f"{len(handlers)} Escape handlers — precedence is ambiguous"
    block = re.search(r"if \(e\.key !== 'Escape'\) return;(.*?)\n  \}\);", APP_JS, re.S).group(1)
    assert block.index("activeDialog") < block.index("drawerOpen()") < block.index("stopAsk()")


def test_focus_is_moved_in_trapped_and_returned():
    """Without this, Tab walks the page behind an open dialog and focus is lost on close."""
    assert "dialogReturnFocus = document.activeElement" in APP_JS
    assert "dialogReturnFocus.focus()" in APP_JS
    trap = re.search(r"if \(e\.key !== 'Tab' \|\| !activeDialog\) return;(.*?)\n  \}\);",
                     APP_JS, re.S).group(1)
    assert "last.focus()" in trap and "first.focus()" in trap


def test_a_signed_in_only_dialog_is_not_deep_linkable_while_signed_out():
    """A link to /#/portfolio must not open an empty shell for an anonymous visitor."""
    open_fn = re.search(r"function openDialog\(name, opts = \{\}\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "d.requiresAuth && !auth.logged_in" in open_fn
    assert "openDialog('login')" in open_fn
    for reg in re.findall(r"registerDialog\('(portfolio|alerts)', [^;]*?\}\);", APP_JS, re.S):
        pass
    assert APP_JS.count("requiresAuth: true") == 2, "portfolio and alerts are the signed-in views"


def test_window_history_is_never_shadowed():
    """`let history = []` (the chat turns) shadows window.history inside the IIFE, so a bare
    `history.replaceState` is a TypeError at runtime — and it silently broke every route."""
    assert re.search(r"(?<!window\.)history\.replaceState", APP_JS) is None
    assert re.search(r"(?<!window\.)history\.pushState", APP_JS) is None


def test_the_sidebar_actions_are_real_buttons():
    """They were <a> with no href: not focusable, not keyboard-activatable, so focus could never
    return to them when their dialog closed."""
    index = (ROOT / "frontend" / "web" / "index.html").read_text()
    for nav_id in ("open-portfolio", "open-opportunities"):
        el = re.search(r"<(\w+)[^>]*id=\"" + nav_id + r"\"", index).group(1)
        assert el == "button", f"#{nav_id} is a <{el}>, which cannot take focus"


def test_the_mobile_placeholder_fits():
    """The full prompt wraps to two lines inside a one-line box at ~390px and clips."""
    assert "PLACEHOLDER_NARROW" in APP_JS
    assert "function syncPlaceholder()" in APP_JS


def test_an_anonymous_thread_survives_a_reload():
    """It lived only in a JS variable, so a reload destroyed it with no warning and no undo."""
    assert "sessionStorage.setItem(THREAD_KEY" in APP_JS
    assert "function restoreLocalThread()" in APP_JS
    # Signed-in chats persist server-side; duplicating them here would fight the real store.
    save = re.search(r"function saveLocalThread\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "if (auth.logged_in) return;" in save


# --------------------------------------------------------------------------- symbol picker + M23
INDEX_HTML = (ROOT / "frontend" / "web" / "index.html").read_text()
PICKER = re.search(r"function attachSymbolPicker\(input, opts = \{\}\) \{(.*?)"
                   r"\n    return \{ clear \};", APP_JS, re.S).group(1)
PICKER_KEYDOWN = re.search(r"input\.addEventListener\('keydown'.*?\n    \}\);",
                           PICKER, re.S).group(0)
PICKER_INPUT = re.search(r"input\.addEventListener\('input'.*?\n    \}\);",
                         PICKER, re.S).group(0)


def test_the_symbol_boxes_are_comboboxes():
    """A screen reader is told the box searches, and which list it drives."""
    for box_id in ("h-symbol", "rule-symbol"):
        tag = re.search(r"<input id=\"" + box_id + r"\"[^>]*>", INDEX_HTML, re.S).group(0)
        assert 'role="combobox"' in tag, f"#{box_id} is not announced as a combobox"
        assert 'aria-controls="symbol-suggest"' in tag
        assert 'autocomplete="off"' in tag, f"#{box_id} would stack the browser's own dropdown"
    assert 'id="symbol-suggest" role="listbox"' in INDEX_HTML


def test_the_suggestion_list_is_not_nested_in_a_scrolling_dialog():
    """Both dialogs are `overflow-y-auto` and animate with a transform — either clips or
    mis-anchors a dropdown declared inside them, so the listbox is a child of <body>."""
    body_tail = INDEX_HTML.split("</div>\n\n  <!-- ===================== SYMBOL TYPEAHEAD")[-1]
    assert 'id="symbol-suggest"' in body_tail
    assert "fixed z-[300]" in body_tail


def test_the_picker_never_selects_for_the_user():
    """Nothing is auto-filled, not even when exactly one row matches: what gets stored has to be
    what the user chose to store. `choose` is reachable only from a click or Enter-on-highlight."""
    choose_calls = re.findall(r"(?<!function )\bchoose\(", APP_JS)
    assert len(choose_calls) == 2, f"choose() has {len(choose_calls)} call sites, expected 2"
    assert "sug.hi >= 0" in PICKER_KEYDOWN, "Enter picks only when a row is actually highlighted"
    assert "sug.hi = -1" in APP_JS, "a fresh result set starts with nothing highlighted"


def test_escape_closes_the_list_before_the_dialog():
    """There is ONE Escape handler, on document, and it closes the dialog. The picker gets the
    first say only by stopping propagation — otherwise one Escape closes both."""
    esc = re.search(r"e\.key === 'Escape'.*?\n      \}", PICKER_KEYDOWN, re.S).group(0)
    assert "e.stopPropagation()" in esc
    assert "closeSuggest()" in esc and "closeDialog" not in esc


def test_the_picked_company_is_named_on_screen():
    """The symbol alone cannot reveal a mis-pick, and `MF:122639` cannot even be read."""
    assert 'id="h-symbol-picked"' in INDEX_HTML
    assert 'id="rule-symbol-picked"' in INDEX_HTML
    # ...and the caption may only ever describe the symbol currently in the box.
    assert "caption.classList.add('hidden')" in PICKER_INPUT


def test_the_alert_rule_picker_offers_no_funds():
    """A rule is evaluated against `market_scan`, which holds no funds — picking one there would
    create a rule that silently never fires."""
    attach = re.search(r"attachSymbolPicker\(\$\('#rule-symbol'\).*?\}\);", APP_JS, re.S).group(0)
    assert "kinds: 'stock'" in attach


def test_the_typeahead_is_debounced():
    """One request per keystroke is exactly what rate-limits Screener (see resolve._budget_ok)."""
    assert "clearTimeout(sug.timer)" in PICKER_INPUT
    assert "setTimeout(() => loadSuggest" in PICKER_INPUT
    assert "sug.abort.abort()" in APP_JS, "an in-flight search must be dropped, not raced"


def test_a_rejected_holding_says_why_and_keeps_what_was_typed():
    """BUGS M23 — POST /portfolio 400s on an ambiguous fund name and on an off-vocabulary
    risk/horizon. The response was never read: the form reset itself and the holding vanished."""
    fn = re.search(r"async function submitHolding\(\) \{(.*?)\n  \}", APP_JS, re.S).group(1)
    assert "if (!r.ok)" in fn, "the response status is checked"
    assert "d.detail" in fn, "the server's reason reaches the user"
    # The form is reset ONLY on success — retyping the row is the whole cost of the bug.
    assert re.search(r"return 'failed';", fn)
    assert fn.index("problem") < fn.index("resetHoldingForm()")


def test_the_add_button_does_not_reload_on_a_rejection():
    handler = re.search(r"pf\.holdingForm\.addEventListener\('submit'.*?\n  \}\);",
                        APP_JS, re.S).group(0)
    assert "status === 'failed'" in handler and "loadPortfolio()" in handler
    assert handler.index("'failed'") < handler.index("loadPortfolio()")
