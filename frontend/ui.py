"""UI theming for the Streamlit app — reproduces the "Amicyt" design.

Pure presentation: a Tailwind-equivalent CSS layer injected into Streamlit's real widgets
(Streamlit strips <script>, so a Tailwind CDN can't drive the app chrome — this hand-written
CSS matches the same palette, Inter + JetBrains Mono fonts, radii and shadows), a live market
ticker strip (real index values via yfinance), and small render helpers.

No business logic lives here. app.py owns the chat/auth/persistence flow.
"""

from __future__ import annotations

import base64
from functools import lru_cache
from pathlib import Path

import streamlit as st

# Brand assets, shared with the Tailwind frontend (frontend/web/assets).
ASSETS = Path(__file__).resolve().parent / "web" / "assets"
MARK_PNG = ASSETS / "amicyt-mark.png"

# One-tap prompts shown as chips above the input (each submits as a real question).
SUGGESTIONS = ["Show me RELIANCE", "Explain P/E ratio", "Today's top gainers"]

# Indian benchmark indices for the top ticker strip (Yahoo symbols).
_INDICES = [("NIFTY 50", "^NSEI"), ("SENSEX", "^BSESN"), ("BANK NIFTY", "^NSEBANK")]

# --------------------------------------------------------------------------- palette
_LIGHT = {
    "font-sans": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
    "font-mono": "'JetBrains Mono', ui-monospace, 'SFMono-Regular', monospace",
    "bg": "#FFFFFF", "sidebar-bg": "#F7F8FA", "sidebar-border": "#ECEEF1",
    "text": "#111827", "text-muted": "#6B7280", "text-faint": "#9CA3AF",
    "blue": "#2563EB", "blue-hover": "#1E52D0", "blue-soft": "#E8EEFD",
    "card-bg": "#FFFFFF", "card-border": "#E6E8EB",
    "panel-bg": "#F1F3F6", "panel-border": "#E6E8EB",
    "chip-bg": "#FFFFFF", "chip-border": "#E1E4E8",
    "green": "#12833B", "green-bg": "#E6F4EA", "red": "#D33A2C", "red-bg": "#FBE9E7",
    "shadow": "0 1px 2px rgba(16,24,40,.06)",
}
_DARK = {
    "font-sans": "'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
    "font-mono": "'JetBrains Mono', ui-monospace, 'SFMono-Regular', monospace",
    "bg": "#0E1116", "sidebar-bg": "#0B0E12", "sidebar-border": "#1C222B",
    "text": "#E6E9EE", "text-muted": "#9AA4B2", "text-faint": "#6B7480",
    "blue": "#3B82F6", "blue-hover": "#2E6FE0", "blue-soft": "#16233B",
    "card-bg": "#161B22", "card-border": "#262D37",
    "panel-bg": "#12171E", "panel-border": "#262D37",
    "chip-bg": "#161B22", "chip-border": "#2A313B",
    "green": "#3FB950", "green-bg": "#122619", "red": "#F85149", "red-bg": "#2A1615",
    "shadow": "0 1px 2px rgba(0,0,0,.35)",
}

# Static rules — reference the CSS variables set per-theme. Kept out of any f-string so the
# many CSS braces don't need escaping.
_STATIC_CSS = """
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@500;600;700&display=swap');

/* ---- base ---- */
.stApp { background: var(--bg); color: var(--text); font-family: var(--font-sans); }
[data-testid="stMain"] { background: var(--bg); }
[data-testid="stHeader"] { background: transparent; height: 0; }
#MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"] { display: none; }
[data-testid="stMainBlockContainer"] {
  max-width: 880px; padding-top: .5rem; padding-bottom: 8rem;
}
.stApp h1, .stApp h2, .stApp h3, .stApp p, .stApp li, .stApp label, .stApp span {
  font-family: var(--font-sans);
}

/* ---- sidebar ---- */
[data-testid="stSidebar"] {
  background: var(--sidebar-bg); border-right: 1px solid var(--sidebar-border);
}
[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] { padding-top: 1.1rem; }
[data-testid="stSidebar"] * { color: var(--text); }
[data-testid="stSidebar"] hr { margin: .7rem 0; border-color: var(--sidebar-border); }

/* brand */
.ss-brand { display:flex; align-items:center; gap:10px; padding:2px 4px 10px; }
.ss-logo { width:34px; height:34px; flex:none; display:block; }
.ss-brand-name { font-weight:700; font-size:17px; letter-spacing:-.01em; }

/* nav (static, visual) */
.ss-nav { margin: 2px 0 6px; }
.ss-nav-item {
  display:flex; align-items:center; gap:10px; padding:8px 12px; border-radius:8px;
  color:var(--text-muted); font-weight:500; font-size:14px; margin:2px 0;
}
.ss-nav-item .dot { width:6px; height:6px; border-radius:50%; background:var(--text-faint); }
.ss-nav-item.active { background:var(--blue-soft); color:var(--text); font-weight:600; }
.ss-nav-item.active .dot { background:var(--blue); }
.ss-section {
  font-size:11px; font-weight:600; letter-spacing:.08em; color:var(--text-faint);
  text-transform:uppercase; padding:6px 12px 2px;
}

/* profile */
.ss-profile { display:flex; align-items:center; gap:10px; padding:8px 6px; }
.ss-avatar {
  width:32px; height:32px; border-radius:50%; flex:none; background:var(--blue-soft);
  color:var(--blue); display:flex; align-items:center; justify-content:center;
  font-weight:700; font-size:14px;
}
.ss-profile-name { font-weight:600; font-size:14px; line-height:1.2; }
.ss-profile-sub { font-size:12px; color:var(--text-muted); }

/* sidebar buttons: ghost list rows, New chat = blue */
[data-testid="stSidebar"] .stButton > button {
  width:100%; justify-content:flex-start; text-align:left; background:transparent;
  border:none; color:var(--text); border-radius:8px; padding:8px 12px; font-weight:500;
  font-size:14px; box-shadow:none;
}
[data-testid="stSidebar"] .stButton > button:hover { background: rgba(127,127,127,.12); color:var(--text); }
[data-testid="stSidebar"] .stButton > button[kind="primary"],
[data-testid="stSidebar"] .stButton > button[data-testid="stBaseButton-primary"] {
  background:var(--blue); color:#fff; justify-content:center; text-align:center;
  border-radius:10px; font-weight:600; box-shadow:0 2px 6px rgba(37,99,235,.30);
}
[data-testid="stSidebar"] .stButton > button[kind="primary"]:hover { background:var(--blue-hover); }
[data-testid="stSidebar"] [data-testid="stPopover"] button {
  border:none; background:transparent; color:var(--text-muted);
}

/* ---- market ticker ---- */
.mkt-ticker {
  position:sticky; top:0; z-index:60; display:flex; flex-wrap:wrap; gap:26px;
  align-items:center; padding:11px 2px; margin:0 0 14px;
  background:var(--bg); border-bottom:1px solid var(--card-border);
}
.mkt-item { display:flex; align-items:center; gap:8px; }
.mkt-name {
  font-size:11px; font-weight:600; letter-spacing:.05em; color:var(--text-muted);
}
.mkt-val { font-family:var(--font-mono); font-size:13px; font-weight:600; color:var(--text); }
.mkt-pill {
  font-family:var(--font-mono); font-size:11px; font-weight:600;
  padding:1px 7px; border-radius:6px;
}
.mkt-up { color:var(--green); background:var(--green-bg); }
.mkt-down { color:var(--red); background:var(--red-bg); }

/* ---- chat messages ---- */
[data-testid="stChatMessage"] { background:transparent; padding:0; gap:.4rem; box-shadow:none; }
[data-testid="stChatMessageAvatarUser"], [data-testid="stChatMessageAvatarAssistant"] { display:none; }

/* assistant = white card, left */
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarAssistant"]) [data-testid="stChatMessageContent"] {
  background:var(--card-bg); border:1px solid var(--card-border); border-radius:16px;
  border-top-left-radius:6px; padding:14px 18px; box-shadow:var(--shadow); max-width:100%;
}
/* user = blue bubble, right */
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) { flex-direction:row-reverse; }
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] {
  background:var(--blue); color:#fff; border-radius:16px; border-top-right-radius:6px;
  padding:10px 16px; margin-left:auto; max-width:78%;
}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] * {
  color:#fff !important;
}

/* ---- suggestion chips + feedback (main-area buttons) ---- */
[data-testid="stMain"] .stButton > button {
  background:var(--chip-bg); border:1px solid var(--chip-border); color:var(--text);
  border-radius:999px; padding:6px 15px; font-weight:500; font-size:13.5px;
  box-shadow:var(--shadow);
}
[data-testid="stMain"] .stButton > button:hover {
  border-color:var(--blue); color:var(--blue); background:var(--chip-bg);
}

/* ---- chat input pill ---- */
[data-testid="stBottom"] { background:var(--bg); }
[data-testid="stChatInput"] {
  background:var(--panel-bg); border:1px solid var(--panel-border); border-radius:26px;
}
[data-testid="stChatInput"] textarea { color:var(--text); font-size:15px; }
[data-testid="stChatInput"] textarea::placeholder { color:var(--text-faint); }
[data-testid="stChatInputSubmitButton"] {
  background:var(--blue); color:#fff; border-radius:50%; width:34px; height:34px;
}
[data-testid="stChatInputSubmitButton"]:hover:not(:disabled) { background:var(--blue-hover); }
[data-testid="stChatInputSubmitButton"] svg { fill:#fff; color:#fff; }
[data-testid="stChatInputSubmitButton"]:disabled { background:var(--text-faint); opacity:.6; }

/* footer + empty state */
.ss-footer {
  text-align:center; font-size:12px; color:var(--text-faint); padding:10px 0 2px;
}
.ss-empty { text-align:center; padding:16vh 0 4vh; color:var(--text-muted); }
.ss-empty h2 { font-size:22px; font-weight:700; color:var(--text); margin-bottom:6px; }
.ss-empty p { font-size:14px; }
"""


def build_css(theme: str) -> str:
    """Full <style> block for the given theme ('light' | 'dark')."""
    c = _DARK if theme == "dark" else _LIGHT
    root = ":root{" + "".join(f"--{k}:{v};" for k, v in c.items()) + "}"
    return f"<style>{root}{_STATIC_CSS}</style>"


@lru_cache(maxsize=4)
def logo_uri(theme: str = "light", kind: str = "mark") -> str:
    """data: URI for a brand asset. Streamlit serves no static files, so it must be inlined.

    The artwork is near-black navy; the *-dark variants are light-tinted for the dark theme.
    """
    suffix = "-dark" if theme == "dark" else ""
    path = ASSETS / f"amicyt-{kind}{suffix}.png"
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()


def render_brand(theme: str) -> None:
    """Sidebar brand lockup: the Amicyt mark + wordmark."""
    st.markdown(
        f'<div class="ss-brand"><img class="ss-logo" src="{logo_uri(theme)}" alt="" />'
        '<span class="ss-brand-name">Amicyt</span></div>',
        unsafe_allow_html=True,
    )


@st.cache_data(ttl=300, show_spinner=False)
def fetch_market_ticker() -> list[dict]:
    """Live index snapshots for the top strip. Real data (yfinance), cached 5 min.

    Returns [{name, value, pct, up}]; empty list if the fetch fails (strip then hides).
    """
    try:
        import yfinance as yf
    except Exception:
        return []
    out: list[dict] = []
    for name, sym in _INDICES:
        try:
            hist = yf.Ticker(sym).history(period="5d")
            closes = hist["Close"].dropna()
            if len(closes) < 2:
                continue
            last, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
            pct = (last - prev) / prev * 100 if prev else 0.0
            out.append({"name": name, "value": f"{last:,.2f}", "pct": pct, "up": pct >= 0})
        except Exception:
            continue
    return out


def render_ticker() -> None:
    """Render the sticky market-ticker strip (no-op if no data)."""
    data = fetch_market_ticker()
    if not data:
        return
    items = []
    for d in data:
        cls = "mkt-up" if d["up"] else "mkt-down"
        sign = "+" if d["up"] else ""
        items.append(
            f'<div class="mkt-item"><span class="mkt-name">{d["name"]}</span>'
            f'<span class="mkt-val">{d["value"]}</span>'
            f'<span class="mkt-pill {cls}">{sign}{d["pct"]:.2f}%</span></div>'
        )
    st.markdown(f'<div class="mkt-ticker">{"".join(items)}</div>', unsafe_allow_html=True)
