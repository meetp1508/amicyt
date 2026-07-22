"""Streamlit chat UI — single deployable service with user sessions.

Calls orchestrator.model.ask_traced() directly, logs each Q&A to `interaction_log`, and
captures 👍/👎 feedback (Loop 1). Signed-in users (Google OIDC) get a ChatGPT-style sidebar
of saved, resumable conversations (persisted to Supabase via db/chats). Anonymous users can
still chat — those chats are ephemeral and not saved.

The look reproduces the "Amicyt" design (see frontend/ui.py for the CSS/theme layer).
Analysis only — not investment advice. The prediction is a qualitative band, never a forecast
percentage; every other number is a real, verifiable fact.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import streamlit as st

# --- make the repo root importable + bridge Streamlit secrets into the env ---
# On Streamlit Cloud there is no .env; secrets live in st.secrets. Mirror them into os.environ
# BEFORE importing orchestrator/db so their load_dotenv()/os.environ picks them up.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for key in ("GEMINI_API_KEY", "GEMINI_MODEL", "SUPABASE_URL", "SUPABASE_KEY",
            "SUPABASE_SERVICE_KEY", "SUPABASE_DB_PASSWORD", "NEWSAPI_KEY", "EMBED_MODEL"):
    if key not in os.environ:
        try:
            if key in st.secrets:
                os.environ[key] = str(st.secrets[key])
        except Exception:
            pass  # no secrets.toml locally — .env covers it

from db import chats, portfolio  # noqa: E402
from db.client import log_interaction, save_feedback  # noqa: E402
from frontend import ui  # noqa: E402
from orchestrator import titles  # noqa: E402
from orchestrator.model import MODEL_NAME, ask_traced  # noqa: E402

st.set_page_config(page_title="Amicyt", page_icon=str(ui.MARK_PNG), layout="wide")

ss = st.session_state
ss.setdefault("messages", [])        # working chat: {role, content, interaction_id?, tools_called?}
ss.setdefault("conversation_id", None)  # selected saved conversation (None = new/unsaved)
ss.setdefault("pending", None)       # a user message awaiting its answer (survives reruns)
ss.setdefault("retitle", False)      # this chat was created this turn → settle its title after
ss.setdefault("theme", "light")      # light | dark (Amicyt toggle)
ss.setdefault("session_id", str(uuid.uuid4()))   # v4 P0: groups this session's interaction_log
                                                 # rows when there's no saved conversation to key on
processing = ss.pending is not None  # while True: hide buttons + disable input (no interrupts)

# Inject the Amicyt theme (fonts, palette, layout) for the active light/dark mode.
st.markdown(ui.build_css(ss.theme), unsafe_allow_html=True)


# --------------------------------------------------------------------------- auth
def _current_user():
    """(logged_in, user_id, display_name). Degrades to anonymous if auth isn't configured."""
    try:
        if st.user.is_logged_in:
            email = getattr(st.user, "email", None) or st.user.get("email")
            name = getattr(st.user, "name", None) or (email or "").split("@")[0]
            return True, email, name
    except Exception:
        pass
    return False, None, None


def _load_conversation(conversation_id) -> None:
    ss.conversation_id = conversation_id
    ss.messages = ([{"role": m["role"], "content": m["content"],
                     "tools_called": m.get("tools_called"), "interaction_id": m.get("interaction_id")}
                    for m in chats.get_messages(conversation_id)] if conversation_id else [])


def _new_chat() -> None:
    ss.conversation_id = None
    ss.messages = []


def _set_theme(theme: str) -> None:
    ss.theme = theme


def queue_prompt(text: str) -> None:
    """Stash a user question as pending (survives reruns) and persist the user turn.

    Shared by the chat input and the suggestion chips. As an on_click callback it triggers a
    rerun automatically; the input path calls st.rerun() itself.
    """
    text = (text or "").strip()
    if not text or ss.pending:
        return
    logged_in, user_id, _ = _current_user()
    ss.messages.append({"role": "user", "content": text})
    ss.pending = text
    if logged_in:
        if ss.conversation_id is None:
            # Provisional title — settled below once the answer names the company canonically.
            ss.conversation_id = chats.create_conversation(user_id, titles.make_title(text))
            ss.retitle = True
        chats.add_message(ss.conversation_id, "user", text)


logged_in, user_id, display_name = _current_user()


# --------------------------------------------------------------------------- sidebar
with st.sidebar:
    ui.render_brand(ss.theme)
    st.button("＋  New chat", type="primary", use_container_width=True,
              on_click=_new_chat, disabled=processing)

    # No mock navigation here. This used to render Watchlist / Portfolio / Learn nav items that
    # led nowhere — the Tailwind UI dropped them for exactly that reason (CLAUDE.md: "surfaces
    # only real features"), and the fallback should not re-advertise pages that don't exist.

    if logged_in:
        st.markdown('<div class="ss-section">Recent</div>', unsafe_allow_html=True)
        for conv in chats.list_conversations(user_id):
            cid, title = conv["id"], (conv.get("title") or "New chat")
            selected = cid == ss.conversation_id
            row, menu = st.columns([0.82, 0.18])
            row.button(("• " if selected else "") + title, key=f"open_{cid}",
                       use_container_width=True, disabled=processing,
                       on_click=_load_conversation, args=(cid,))
            with menu.popover("⋯", use_container_width=True):
                new_title = st.text_input("Rename", value=title, key=f"rn_{cid}")
                if st.button("Save", key=f"sv_{cid}"):
                    chats.rename_conversation(cid, new_title)
                    st.rerun()
                if st.button("🗑️ Delete", key=f"del_{cid}"):
                    chats.delete_conversation(cid)
                    if selected:
                        _new_chat()
                    st.rerun()
    else:
        st.markdown('<div class="ss-section">Recent</div>', unsafe_allow_html=True)
        st.caption("Chatting anonymously — this conversation won't be saved.")

    st.divider()

    # Profile. No "Free plan" badge — there are no plans, and inventing a billing tier in the UI
    # is the same class of fiction as the mock nav above.
    initial = (display_name or "Guest")[0].upper()
    sub = "Signed in" if logged_in else "Not signed in — chats aren't saved"
    st.markdown(
        f'<div class="ss-profile"><div class="ss-avatar">{initial}</div>'
        f'<div><div class="ss-profile-name">{display_name or "Guest"}</div>'
        f'<div class="ss-profile-sub">{sub}</div></div></div>',
        unsafe_allow_html=True,
    )
    if logged_in:
        if st.button("Log out", use_container_width=True):
            st.logout()
    else:
        try:
            if st.button("🔒  Sign in with Google", use_container_width=True):
                st.login()
        except Exception:
            st.info("Google login isn't configured yet. See DEPLOY.md → 'Enable Google login'.")

    # Light / Dark toggle.
    t1, t2 = st.columns(2)
    t1.button("☀  Light", use_container_width=True, on_click=_set_theme, args=("light",),
              disabled=ss.theme == "light")
    t2.button("☾  Dark", use_container_width=True, on_click=_set_theme, args=("dark",),
              disabled=ss.theme == "dark")
    st.caption(f"Model: {MODEL_NAME}")


# --------------------------------------------------------------------------- main chat
ui.render_ticker()


def _record_feedback(interaction_id: int, value: str) -> None:
    save_feedback(interaction_id, value)
    ss[f"fb_{interaction_id}"] = value


if not ss.messages and not processing:
    st.markdown(
        '<div class="ss-empty"><h2>How can I help with the markets today?</h2>'
        '<p>Ask about any NSE-listed stock, an index, valuation or the outlook.</p></div>',
        unsafe_allow_html=True,
    )

for msg in ss.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])
        if msg["role"] == "assistant" and msg.get("interaction_id") and not processing:
            iid = msg["interaction_id"]
            given = ss.get(f"fb_{iid}")
            if given:
                st.caption(f"Thanks for the feedback: {'👍' if given == 'up' else '👎'}")
            else:
                c1, c2, _ = st.columns([1, 1, 8])
                c1.button("👍", key=f"up_{iid}", on_click=_record_feedback, args=(iid, "up"))
                c2.button("👎", key=f"down_{iid}", on_click=_record_feedback, args=(iid, "down"))
        if msg["role"] == "assistant" and msg.get("tools_called"):
            st.caption("Tools used: " + ", ".join(msg["tools_called"]))

# Process the pending question (feedback clicks can't reach it now — buttons hidden, input off).
if processing:
    with st.chat_message("assistant"):
        with st.spinner("Analysing… (first lookup of a new symbol is slower)"):
            try:
                # Phase-0 Memory: the signed-in user's holdings/preferences, exactly as the
                # Tailwind UI passes them. Without this, a Streamlit user's portfolio was stored
                # but never actually used to personalise an answer.
                memory = portfolio.build_memory_block(user_id) if logged_in else None
                result = ask_traced(ss.pending, history=ss.messages[:-1], user_memory=memory,
                                    user_id=user_id if logged_in else None)
            except Exception as e:  # never leave a dangling question / retry loop
                result = {"answer": f"⚠️ Something went wrong answering that: {e}",
                          "tools_called": []}
        answer, tools = result["answer"], result["tools_called"]
        st.markdown(answer)
    # trace/audit are absent on the exception path above — .get() keeps this safe either way.
    interaction_id = log_interaction(ss.pending, tools_called=tools, final_response=answer,
                                     answer_audit=result.get("audit"),
                                     trace=result.get("trace"),   # Tier-A A1 observability
                                     session_id=ss.conversation_id or ss.session_id)
    ss.messages.append({"role": "assistant", "content": answer,
                        "interaction_id": interaction_id, "tools_called": tools})
    if logged_in and ss.conversation_id:
        chats.add_message(ss.conversation_id, "assistant", answer,
                          tools_called=tools, interaction_id=interaction_id)
        if ss.retitle:   # only the turn that created the chat — never rename an existing one
            chats.rename_conversation(
                ss.conversation_id,
                titles.make_title(ss.pending, tools, answer,
                                  (result.get("trace") or {}).get("symbols")))
            ss.retitle = False
    ss.pending = None
    st.rerun()   # re-render so feedback buttons attach and the input re-enables

# Suggestion chips (one-tap prompts) — sit just above the docked input.
if not processing:
    cols = st.columns(len(ui.SUGGESTIONS) + 2)
    for col, chip in zip(cols, ui.SUGGESTIONS):
        col.button(chip, key=f"chip_{chip}", on_click=queue_prompt, args=(chip,))

# Capture a new question via the docked pill input.
prompt = st.chat_input("Ask about a stock, index or your portfolio…", disabled=processing)
if prompt:
    queue_prompt(prompt)
    st.rerun()

st.markdown(
    '<div class="ss-footer">Educational information only, not investment advice.</div>',
    unsafe_allow_html=True,
)
