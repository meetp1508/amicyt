/* Amicyt frontend logic.
 *
 * Talks to the FastAPI backend (backend/main.py): /ask/stream (SSE progress + answer, with
 * /ask as the one-shot fallback), /feedback, /ticker, /auth/*,
 * /conversations. Google login (optional) unlocks saved, resumable chats; anonymous users
 * can still chat, but nothing is saved. Only real features are surfaced — no mock pages.
 * Analysis only — the model returns qualitative bands, every other number is a verifiable fact.
 */
(() => {
  'use strict';

  const API = window.STOCKSENSE_API || ''; // same-origin when served by FastAPI
  const $ = (s, r = document) => r.querySelector(s);

  const els = {
    messages: $('#messages'),
    thread: $('#messages').firstElementChild, // max-w wrapper that holds bubbles
    form: $('#composer'),
    input: $('#prompt'),
    send: $('#send'),
    chips: $('#chips'),
    ticker: $('#ticker'),
    recentHeader: $('#recent-header'),
    recentList: $('#recent-list'),
    authSlot: $('#auth-slot'),
    portfolioNav: $('#open-portfolio'),
    oppNav: $('#open-opportunities'),
    alertsBtn: $('#alerts-btn'),
    alertsBadge: $('#alerts-badge'),
    sidebar: $('#sidebar'),
    backdrop: $('#sidebar-backdrop'),
    menuBtn: $('#menu-btn'),
    jumpBtn: $('#jump-latest'),
  };

  let auth = { logged_in: false, configured: false, user: null };
  let conversationId = null;   // active saved conversation (null = new/unsaved/anonymous)
  let history = [];            // multi-turn memory sent to the backend
  let busy = false;
  // The in-flight request, so the user can stop it. A 10-30s answer with no way out is the
  // difference between "thinking" and "hung" (BUGS M19).
  let inflight = null;
  // Shell-style question recall: Up in the composer walks back through what you already asked.
  // `sentQuestions` is every question SUBMITTED (oldest → newest), which is deliberately not the
  // same as the `history` user turns — a question whose answer failed is popped from `history` but
  // is exactly the one you most want back.
  let sentQuestions = [];
  let recallIdx = null;    // position while browsing; null = not browsing
  let recallDraft = '';    // whatever was in the box when browsing started

  // Groups this browser session's turns in interaction_log so an ANONYMOUS conversation is still
  // reconstructible server-side (signed-in turns are keyed by their conversation id instead).
  // sessionStorage, not localStorage: a session ends with the tab, and survives a reload.
  const sessionId = (() => {
    try {
      let id = sessionStorage.getItem('sessionId');
      if (!id) {
        id = crypto.randomUUID();
        sessionStorage.setItem('sessionId', id);
      }
      return id;
    } catch {
      return null;             // private mode / storage blocked — logging just goes ungrouped
    }
  })();

  marked.setOptions({ breaks: true, gfm: true });
  const renderMd = (t) => DOMPurify.sanitize(marked.parse(t || ''));
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  // Render any <i data-lucide="…"> placeholders added since the last call into Lucide SVGs.
  const refreshIcons = () => { try { window.lucide && lucide.createIcons(); } catch {} };

  // ---------------------------------------------------------------- theme
  function setTheme(theme) {
    const dark = theme === 'dark';
    document.documentElement.classList.toggle('dark', dark);
    document.documentElement.classList.toggle('light', !dark);
    document.querySelectorAll('.theme-btn').forEach((b) => {
      const on = b.dataset.theme === theme;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', String(on));   // the class is visual only
    });
    try { localStorage.setItem('ss-theme', theme); } catch {}
  }
  document.querySelectorAll('.theme-btn').forEach((b) =>
    b.addEventListener('click', () => setTheme(b.dataset.theme)));
  setTheme((() => { try { return localStorage.getItem('ss-theme'); } catch { return null; } })() || 'light');

  // ---------------------------------------------------------------- mobile drawer
  // The sidebar is a slide-in drawer under md; static from md up. These no-op visually
  // on desktop (the sidebar ignores the transform via md:translate-x-0).
  function openDrawer() {
    els.sidebar.classList.remove('-translate-x-full');
    els.backdrop.classList.remove('hidden');
  }
  function closeDrawer() {
    els.sidebar.classList.add('-translate-x-full');
    els.backdrop.classList.add('hidden');
  }
  els.menuBtn && els.menuBtn.addEventListener('click', openDrawer);
  els.backdrop && els.backdrop.addEventListener('click', closeDrawer);
  const drawerOpen = () => !els.backdrop.classList.contains('hidden');

  // ---------------------------------------------------------------- dialogs
  // Portfolio / Opportunities / Alerts used to be plain modals: not linkable, gone on refresh, and
  // each owned its own independent Escape handler — so two could be open at once, stacked, and one
  // Escape closed both. They are now **hash routes** through a single manager:
  //
  //   - `/#/portfolio` reopens the portfolio after a reload, and can be sent to someone.
  //     A hash needs no server change (FastAPI serves index.html at `/`) and no build step.
  //   - Opening one closes any other, so two can never be stacked.
  //   - Focus moves INTO the dialog, Tab is trapped inside it, and focus returns to whatever
  //     opened it on close. Without that, Tab walks the page behind an open dialog.
  //
  // Login is registered here too (for the single-open rule and the focus trap) but is deliberately
  // NOT routed: the OAuth round-trip already comes back to `/?login=...`, and a second way to
  // express "show the login box" in the URL is a conflict waiting to happen.
  const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  const DIALOGS = {};
  let activeDialog = null;
  let dialogReturnFocus = null;

  function registerDialog(name, el, opts = {}) {
    DIALOGS[name] = { el, routed: opts.routed !== false, onOpen: opts.onOpen,
                      onClose: opts.onClose, focus: opts.focus,
                      requiresAuth: !!opts.requiresAuth };
    // Backdrop and the × both close. Registered here so no dialog can forget one.
    const backdrop = el.firstElementChild;
    if (backdrop && backdrop.id && backdrop.id.endsWith('-backdrop')) {
      backdrop.addEventListener('click', () => closeDialog());
    }
  }

  const visibleFocusable = (el) =>
    [...el.querySelectorAll(FOCUSABLE)].filter((n) => n.offsetParent !== null);

  // ---------------------------------------------------------------- the route
  // The URL describes WHERE YOU ARE, and it is composed from state rather than written by hand at
  // each call site — writing it per call site is how the dialog route ended up able to erase the
  // conversation route (BUGS M21).
  //
  //   (nothing)                  a new, unsaved thread
  //   #/c/<id>                   a saved conversation        <- the primary view
  //   #/portfolio                a dialog over the new thread
  //   #/c/<id>/portfolio         a dialog over a conversation
  //
  // The conversation comes FIRST and the dialog is an optional extra segment, so opening Portfolio
  // while reading a chat cannot lose the chat. pushState/popstate rather than `location.hash = …`:
  // one mechanism, and writing the URL never re-enters the router.
  let applyingRoute = false;

  function currentRoute() {
    const parts = [];
    if (conversationId) parts.push('c', conversationId);
    if (activeDialog && DIALOGS[activeDialog].routed) parts.push(activeDialog);
    return parts.length ? '#/' + parts.join('/') : '';
  }

  function writeRoute(opts = {}) {
    if (applyingRoute) return;            // we are mid-navigation; the URL is already right
    const want = currentRoute();
    const have = location.hash;
    if (have === want || (!want && (have === '' || have === '#'))) return;
    const url = location.pathname + location.search + want;
    // Opening something is a place you can come Back from; closing it just tidies the address.
    if (opts.replace) window.history.replaceState(null, '', url);
    else window.history.pushState(null, '', url);
  }

  function parseRoute() {
    const parts = location.hash.replace(/^#\/?/, '').split('/').filter(Boolean);
    if (parts[0] === 'c' && parts[1]) return { conv: parts[1], dialog: parts[2] || null };
    return { conv: null, dialog: parts[0] || null };
  }

  // Deep link, reload, Back and Forward all land here. Resolved only AFTER /auth/me has answered:
  // a saved chat is ownership-scoped, so `#/c/<id>` means nothing until we know who is asking.
  async function applyRoute() {
    const { conv, dialog } = parseRoute();
    applyingRoute = true;
    try {
      if (conv && conv !== conversationId) await loadConversation(conv, { fromRoute: true });
      else if (!conv && conversationId) newChat({ fromRoute: true });
      if (dialog && DIALOGS[dialog] && DIALOGS[dialog].routed) openDialog(dialog);
      else if (activeDialog && DIALOGS[activeDialog].routed) closeDialog();
    } finally {
      applyingRoute = false;
    }
  }
  window.addEventListener('popstate', applyRoute);

  function openDialog(name, opts = {}) {
    const d = DIALOGS[name];
    if (!d) return;
    if (activeDialog === name) return;               // already there — don't re-run onOpen
    // A deep link to a signed-in-only view offers the login box instead of an empty shell, and
    // drops the route so a stale #/portfolio can't sit in the URL behind it.
    if (d.requiresAuth && !auth.logged_in) {
      // Drop whatever is open FIRST: the corrected URL is computed from state, so writing it
      // while the previous dialog is still active would just swap one wrong route for another.
      if (activeDialog) closeDialog({ route: false });
      const wasApplying = applyingRoute;
      applyingRoute = false;                          // this correction MUST reach the URL
      writeRoute({ replace: true });
      applyingRoute = wasApplying;
      openDialog('login');
      return;
    }
    if (activeDialog) closeDialog({ route: false });  // one at a time
    dialogReturnFocus = document.activeElement;
    activeDialog = name;
    d.el.classList.remove('hidden');
    if (opts.route !== false) writeRoute();
    d.onOpen && d.onOpen();
    const target = (d.focus && d.el.querySelector(d.focus)) || visibleFocusable(d.el)[0];
    if (target) setTimeout(() => target.focus(), 30);
    if (isMobile()) closeDrawer();
  }

  function closeDialog(opts = {}) {
    const name = activeDialog;
    if (!name) return;
    const d = DIALOGS[name];
    activeDialog = null;
    d.el.classList.add('hidden');
    d.onClose && d.onClose();
    if (opts.route !== false) writeRoute({ replace: true });
    if (dialogReturnFocus && dialogReturnFocus.focus) dialogReturnFocus.focus();
    dialogReturnFocus = null;
  }

  // ONE Escape handler, with an explicit precedence. Four independent ones is how "Escape closed
  // two dialogs at once" happened, and how closing a dialog could also cancel a running answer.
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (activeDialog) { closeDialog(); return; }
    if (drawerOpen()) { closeDrawer(); return; }
    if (busy) stopAsk();
  });

  // Trap Tab inside the open dialog.
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Tab' || !activeDialog) return;
    const items = visibleFocusable(DIALOGS[activeDialog].el);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { last.focus(); e.preventDefault(); }
    else if (!e.shiftKey && document.activeElement === last) { first.focus(); e.preventDefault(); }
  });

  // ---------------------------------------------------------------- thread render
  // BUGS L13: this used to be a SECOND, hand-written copy of the empty state, and the two drifted —
  // the served markup shows the Amicyt logo (with its dark twin), the copy here showed a generic
  // Lucide `trending-up` tile. So the app dropped its own brand the moment you clicked "New chat".
  // Captured from the DOM at init instead: there is now exactly one empty state, and it cannot
  // drift from itself. Captured BEFORE anything can remove it.
  const EMPTY_HTML = (() => {
    const served = $('#empty-state');
    return served ? served.outerHTML : '';
  })();

  function showEmpty() { els.thread.innerHTML = EMPTY_HTML; refreshIcons(); }
  function clearEmpty() { const e = $('#empty-state'); if (e) e.remove(); }

  // -------------------------------------------------- scrolling (BUGS M20)
  // This used to scroll to the bottom on EVERY SSE frame, unconditionally. A cold-symbol question
  // emits ~10 frames over 10-30s, so scrolling up to re-read an earlier answer while the next one
  // was being built dragged you back down within a second, and again on every frame after — worst
  // exactly when the answer was slowest and there was most to re-read.
  //
  // The check has to run BEFORE the DOM grows: appending a 400px answer would otherwise make
  // "am I near the bottom?" false for a reader who was pinned to it. So call sites capture
  // `nearBottom()` first, mutate, then pass the captured verdict here.
  const STICK_PX = 120;
  const nearBottom = () => {
    const m = els.messages;
    return m.scrollHeight - m.scrollTop - m.clientHeight <= STICK_PX;
  };
  function scrollDown(stick = true) {
    if (!stick) { els.jumpBtn.classList.remove('hidden'); return; }
    els.jumpBtn.classList.add('hidden');
    els.messages.scrollTo({ top: els.messages.scrollHeight, behavior: 'smooth' });
  }
  els.jumpBtn.addEventListener('click', () => scrollDown(true));
  // Reaching the bottom by hand retires the pill — it has nothing left to offer.
  els.messages.addEventListener('scroll', () => {
    if (nearBottom()) els.jumpBtn.classList.add('hidden');
  }, { passive: true });

  // ---------------------------------------------------------------- starter chips
  // Shown only on the empty state; auto-generated + stock-market-only via GET /suggestions.
  function showChips() { els.chips.classList.remove('hidden'); }
  function hideChips() { els.chips.classList.add('hidden'); }

  async function loadSuggestions() {
    let items = [];
    try {
      const r = await fetch(API + '/suggestions');
      items = (await r.json()).suggestions || [];
    } catch {}
    els.chips.innerHTML = '';
    items.forEach((text) => {
      const b = document.createElement('button');
      b.className = 'chip';
      b.textContent = text;
      b.onclick = () => ask(text);
      els.chips.appendChild(b);
    });
  }

  // A small icon button for a message's hover actions. Shared by the question bubble and the
  // failure bubble so they can't drift apart visually.
  function iconButton(icon, label, fn) {
    const b = document.createElement('button');
    b.className = 'w-7 h-7 grid place-items-center rounded-lg text-ink-faint hover:text-brand hover:bg-brand-soft dark:hover:bg-[#16233B] transition-colors';
    b.title = label;
    b.setAttribute('aria-label', label);
    b.innerHTML = `<i data-lucide="${icon}" class="w-4 h-4"></i>`;
    b.onclick = fn;
    return b;
  }

  // Copy the raw text and flash a tick. Used by both the question and the answer.
  function wireCopy(btn, text) {
    btn.onclick = async () => {
      try { await navigator.clipboard.writeText(text || ''); } catch {}
      btn.innerHTML = '<i data-lucide="check" class="w-4 h-4"></i>';
      refreshIcons();
      setTimeout(() => {
        btn.innerHTML = '<i data-lucide="copy" class="w-4 h-4"></i>';
        refreshIcons();
      }, 1400);
    };
  }

  function addUser(text) {
    clearEmpty();
    hideChips();  // chat started → starter chips disappear
    const row = document.createElement('div');
    // flex-col so the hover actions can sit UNDER the bubble while both stay right-aligned.
    row.className = 'group flex flex-col items-end mb-4 animate-fade-up';
    row.innerHTML =
      // whitespace-pre-wrap: Shift+Enter puts real newlines in a question, and HTML would
      // otherwise collapse them into spaces — the transcript must show what was actually sent.
      `<div class="max-w-[78%] px-4 py-2.5 rounded-2xl rounded-tr-md bg-brand text-white text-[15px] leading-relaxed shadow-soft whitespace-pre-wrap">${esc(text)}</div>
       <div class="msg-actions mt-1 flex items-center gap-0.5 transition-opacity md:opacity-0 md:group-hover:opacity-100 md:focus-within:opacity-100"></div>`;
    // Always visible on touch (no hover there); revealed on hover from md up.
    const actions = $('.msg-actions', row);
    const copy = iconButton('copy', 'Copy question', null);
    wireCopy(copy, text);
    actions.appendChild(copy);
    // "Edit" loads the question back into the composer and asks it AGAIN as a new turn — it does
    // not rewrite the exchange in place. For a signed-in user the earlier turn is already saved
    // server-side and there is no API to delete messages after a point, so an in-place edit would
    // show one thing now and a different thing after a reload. A visibly-new turn is honest.
    actions.appendChild(iconButton('pencil', 'Edit and ask again', () => {
      if (busy) return;
      els.input.value = text;
      exitRecall();          // an explicit edit ends any history browsing
      autoGrow();
      els.input.focus();
      els.input.setSelectionRange(text.length, text.length);
    }));
    els.thread.appendChild(row);
    refreshIcons();
    scrollDown(true);   // sending is an explicit request to be at the bottom
    return row;
  }

  function addAssistantShell() {
    const stick = nearBottom();
    const row = document.createElement('div');
    row.className = 'flex justify-start mb-5 animate-fade-up';
    row.innerHTML =
      `<div class="max-w-[92%] w-fit px-[18px] py-3.5 rounded-2xl rounded-tl-md bg-white dark:bg-[#161B22] border border-[#E6E8EB] dark:border-[#262D37] shadow-card text-[15px] leading-relaxed prose-msg">
         <div class="msg-steps hidden"></div>
         <div class="msg-body"><span class="typing inline-flex gap-1 text-ink-faint text-xl leading-none"><span>•</span><span>•</span><span>•</span></span></div>
         <div class="msg-charts hidden mt-3"></div>
         <div class="msg-meta hidden mt-2.5 flex items-center gap-2 flex-wrap"></div>
         <div class="msg-followups hidden mt-3 flex flex-wrap gap-2"></div>
       </div>`;
    els.thread.appendChild(row);
    scrollDown(stick);
    return row;
  }

  // -------------------------------------------------- live progress ("what it's doing")
  // Tool name → what a human would call it. Mirrors orchestrator/tools.ACTIVE_REGISTRY.
  const TOOL_LABELS = {
    get_quote: 'Checking the live price',
    get_price_history: 'Reading price history',
    get_prediction: 'Running the prediction model',
    search_news: 'Searching recent news',
    get_fundamentals: 'Checking fundamentals',
    get_value_score: 'Running the value screen',
    scan_market: 'Scanning the market',
    get_sector_overview: 'Reviewing the sector',
    get_portfolio_overview: 'Reviewing your portfolio',
    get_methodology: 'Checking my own track record',
    compare_symbols: 'Comparing side by side',
    get_fund_overview: 'Looking up the fund',
    suggest_funds: 'Finding funds to research',
  };

  // One SSE progress event → the line of text we show for it (null = show nothing new).
  function eventLabel(ev) {
    switch (ev.type) {
      case 'plan': return 'Planning the approach';
      case 'thinking': return ev.step > 0 ? 'Reviewing the data' : 'Thinking';
      case 'waiting': return `Rate-limited, retrying in ${ev.seconds}s`;
      case 'tool_start': {
        const base = TOOL_LABELS[ev.tool] || ev.tool;
        const sym = ev.args && ev.args.symbol;
        return sym ? `${base} · ${sym}` : base;
      }
      case 'verifying': return 'Checking the numbers';
      default: return null;
    }
  }

  // Advance the checklist: settle the live row, then start a new one for this event.
  // `tool_end` only settles (marking failure) — it never opens a row of its own.
  function applyEvent(row, ev) {
    const stick = nearBottom();
    const steps = $('.msg-steps', row);
    const live = $('.step-live', steps);
    if (live) {
      live.classList.remove('step-live');
      const failed = ev.type === 'tool_end' && ev.ok === false;
      $('.step-icon', live).innerHTML = failed
        ? '<i data-lucide="alert-circle" class="w-3.5 h-3.5"></i>'
        : '<i data-lucide="check" class="w-3.5 h-3.5"></i>';
      if (failed) live.classList.add('step-failed');
    }
    const label = eventLabel(ev);
    if (label) {
      // First event → swap the typing dots for the checklist.
      if (steps.classList.contains('hidden')) {
        steps.classList.remove('hidden');
        $('.msg-body', row).innerHTML = '';
      }
      const el = document.createElement('div');
      el.className = 'step-row step-live';
      el.innerHTML = `<span class="step-icon"></span><span class="step-text">${esc(label)}</span>`;
      steps.appendChild(el);
    }
    refreshIcons();
    scrollDown(stick);
  }

  // "Show your work" (master-plan-v6 §1): the raw tool payloads this answer was checked against.
  // verify.py already re-audits every number in the answer against exactly these; rendering them
  // lets the reader do the same check by hand instead of taking our word for it.
  //
  // Collapsed by default and escaped, never markdown-rendered: these payloads carry third-party
  // text (news headlines, company names) and must not be able to inject markup into the page.
  // Human labels for the payload keys worth showing as a table. Anything not listed here falls
  // through to the raw JSON below it — a key we haven't labelled must still be readable, and
  // silently dropping one would make the "check it yourself" panel quietly incomplete.
  const FIELD_LABELS = {
    company_name: 'Company', symbol: 'Symbol', as_of: 'As of', currency: 'Currency',
    latest_close: 'Last close', prev_close: 'Previous close', change_pct: 'Change %',
    high_52w: '52-week high', low_52w: '52-week low', close_source: 'Close source',
    is_current: 'Is latest session', period_start: 'History from', rows_cached: 'Sessions cached',
    horizon: 'Horizon', confidence_band: 'Band', direction: 'Direction', model_version: 'Model',
    price: 'Price', rsi_14: 'RSI(14)', ma_50: '50-day MA', ma_200: '200-day MA',
    above_ma_50: 'Above 50-day', above_ma_200: 'Above 200-day', macd_state: 'MACD',
    pe: 'P/E', roe: 'ROE %', roce: 'ROCE %', market_cap: 'Market cap (₹ cr)',
    book_value: 'Book value', dividend_yield: 'Dividend yield %', period: 'Period',
    revenue: 'Revenue (₹ cr)', net_profit: 'Net profit (₹ cr)',
    graham_number: 'Graham number', passes: 'Criteria passed', of: 'out of',
    nav: 'NAV', category: 'Category', scheme_name: 'Scheme', plan_note: 'Plan',
    cagr_1y: '1-year CAGR %', cagr_3y: '3-year CAGR %', cagr_5y: '5-year CAGR %',
    total_value: 'Total value', total_pnl: 'Total P&L', hhi: 'Concentration (HHI)',
  };

  const fmtVal = (v) => {
    if (v === null || v === undefined) return '—';
    if (typeof v === 'boolean') return v ? 'yes' : 'no';
    if (typeof v === 'number') return Number.isInteger(v) ? v.toLocaleString('en-IN')
                                                          : (+v).toLocaleString('en-IN');
    return String(v);
  };

  // One tool payload → a small key/value table of the SCALAR fields we have labels for.
  // Nested objects (`indicators`) are flattened one level; lists and unlabelled keys are left to
  // the raw view, which is always one click away.
  function payloadTable(result) {
    if (!result || typeof result !== 'object' || Array.isArray(result)) return '';
    const flat = {};
    for (const [k, v] of Object.entries(result)) {
      if (v && typeof v === 'object' && !Array.isArray(v)) {
        for (const [k2, v2] of Object.entries(v)) {
          if (FIELD_LABELS[k2] && (v2 === null || typeof v2 !== 'object')) flat[k2] = v2;
        }
      } else if (FIELD_LABELS[k] && !Array.isArray(v)) {
        flat[k] = v;
      }
    }
    const keys = Object.keys(flat);
    if (!keys.length) return '';
    const rows = keys.map((k) =>
      `<tr><td class="py-1 pr-4 text-ink-muted whitespace-nowrap">${esc(FIELD_LABELS[k])}</td>
           <td class="py-1 font-mono text-[12.5px]">${esc(fmtVal(flat[k]))}</td></tr>`).join('');
    return `<table class="data-table"><tbody>${rows}</tbody></table>`;
  }

  // "Show your work" (master-plan-v6 §1): the raw tool payloads this answer was checked against.
  // verify.py already re-audits every number in the answer against exactly these; rendering them
  // lets the reader do the same check by hand instead of taking our word for it.
  //
  // It used to render ONLY `JSON.stringify(result, null, 2)`. That is honest and unreadable: the
  // point of the panel is that a retail user can verify a figure, and asking them to find `roe`
  // in 80 lines of JSON is transparency they can't spend. The labelled table is the default now
  // and the raw payload is one click under it — nothing is hidden, it is just no longer the only
  // thing on offer.
  //
  // Everything is escaped and never markdown-rendered: these payloads carry third-party text
  // (news headlines, company names) and must not be able to inject markup into the page.
  function evidenceBlock(evidence) {
    if (!evidence || !evidence.length) return null;
    const box = document.createElement('details');
    box.className = 'mt-3 text-[13px] border-t border-[#ECEEF1] dark:border-[#1C222B] pt-2.5';
    const items = evidence.map((e) => {
      const sym = e.args && (e.args.symbol || (e.args.symbols || []).join(', '));
      const head = (TOOL_LABELS[e.tool] || e.tool) + (sym ? ` · ${sym}` : '');
      let json = '';
      try { json = JSON.stringify(e.result, null, 2); } catch { json = String(e.result); }
      const table = payloadTable(e.result);
      return `<div class="mt-2.5">
        <div class="font-medium text-ink-muted">${esc(head)}</div>
        ${table ? `<div class="mt-1 rounded-lg bg-[#F7F8FA] dark:bg-[#0B0E12] border border-[#ECEEF1] dark:border-[#1C222B] px-2.5 py-1.5 overflow-x-auto scroll-thin">${table}</div>` : ''}
        <details class="mt-1">
          <summary class="cursor-pointer text-[11.5px] text-ink-faint hover:text-brand transition-colors select-none">${table ? 'Raw payload' : 'Show payload'}</summary>
          <pre class="mt-1 max-h-64 overflow-auto scroll-thin rounded-lg bg-[#F7F8FA] dark:bg-[#0B0E12] border border-[#ECEEF1] dark:border-[#1C222B] p-2.5 text-[11.5px] leading-relaxed font-mono whitespace-pre">${esc(json)}</pre>
        </details>
      </div>`;
    }).join('');
    box.innerHTML =
      `<summary class="cursor-pointer text-xs text-ink-faint hover:text-brand transition-colors select-none">Show the data behind this answer (${evidence.length})</summary>
       <div class="mt-1">${items}</div>`;
    return box;
  }

  // -------------------------------------------------- inline charts (facts, never forecasts)
  // Drawn from the SAME payloads the answer cites and the evidence panel prints, so a chart can
  // never show a number the text doesn't support. Everything here is a current fact — hard-rule
  // #2 — so it is safe to draw; the band is deliberately rendered as a WORD, never as a position
  // on a scale, because a bar labelled "roughly an even chance" invites reading a percentage off
  // it and hard-rule #1 says that number is never shown.
  const num = (v) => (typeof v === 'number' && isFinite(v) ? v : null);
  // Prices keep both decimals: ₹1,542.3 next to the answer's own "₹1,542.30" reads as a
  // different number, and every figure on screen is meant to be checkable against the payload.
  const rupee = (v) => '₹' + (+v).toLocaleString('en-IN',
    { minimumFractionDigits: 2, maximumFractionDigits: 2 });

  // Price line for the ~20 recent sessions get_price_history returns, with the 50/200-day MAs as
  // reference levels when they actually fall inside the drawn window. An MA outside the window is
  // NOT clamped to an edge — that would draw a line the price never traded near; it is stated in
  // words underneath instead.
  function sparkCard(ph, pred) {
    const pts = (ph.recent || []).map((c) => num(c.close)).filter((v) => v !== null);
    if (pts.length < 3) return '';
    const W = 300, H = 56, PAD = 3;
    let lo = Math.min(...pts), hi = Math.max(...pts);
    if (hi === lo) { hi += 0.5; lo -= 0.5; }
    const x = (i) => PAD + (i * (W - 2 * PAD)) / (pts.length - 1);
    const y = (v) => PAD + (H - 2 * PAD) * (1 - (v - lo) / (hi - lo));
    const d = pts.map((v, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join('');

    const ind = (pred && pred.indicators) || {};
    const mas = [['50-day', num(ind.ma_50), '#2563EB'], ['200-day', num(ind.ma_200), '#9CA3AF']];
    const drawn = mas.filter(([, v]) => v !== null && v >= lo && v <= hi);
    const offscale = mas.filter(([, v]) => v !== null && (v < lo || v > hi));
    const maLines = drawn.map(([, v, col]) =>
      `<line class="spark-ma" x1="${PAD}" x2="${W - PAD}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}" stroke="${col}" />`).join('');

    const rising = pts[pts.length - 1] >= pts[0];
    const cls = rising ? 'text-up' : 'text-down';
    const chg = num(ph.change_pct);
    const legend = [
      ...drawn.map(([n, v, col]) =>
        `<span class="inline-flex items-center gap-1"><span style="width:10px;height:0;border-top:1.5px dashed ${col};display:inline-block"></span>${n} ${rupee(v)}</span>`),
      ...offscale.map(([n, v]) => `<span>${n} ${rupee(v)} — outside this window</span>`),
    ].join('<span class="text-ink-faint">·</span>');

    return `<div class="fact-card">
      <div class="flex items-baseline justify-between gap-3 mb-1">
        <span class="text-[13px] font-semibold">${esc(ph.company_name || ph.symbol || '')}</span>
        <span class="font-mono text-[13px] font-semibold ${chg === null ? '' : (chg >= 0 ? 'text-up' : 'text-down')}">
          ${ph.latest_close != null ? rupee(ph.latest_close) : ''}${chg === null ? '' : ` <span class="text-[11px]">${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%</span>`}
        </span>
      </div>
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img"
           aria-label="Closing price over the last ${pts.length} sessions"
           class="w-full h-14 ${cls}">${maLines}<path class="spark-line" d="${d}" /></svg>
      <div class="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-ink-muted">
        <span>Last ${pts.length} sessions to ${esc(ph.as_of || '')}</span>
        ${legend ? `<span class="text-ink-faint">·</span>${legend}` : ''}
      </div>
      ${ph.is_current === false ? `<div class="mt-1 text-[11px] text-down">Not the latest session — these are the ${esc(ph.as_of || '')} figures.</div>` : ''}
      ${ph.close_source && ph.close_source !== 'official' ? `<div class="mt-1 text-[11px] text-ink-muted">Close source: ${esc(ph.close_source)}</div>` : ''}
    </div>`;
  }

  // RSI on its own 0-100 scale with the conventional 30/70 zones marked. A bare "41.2" in prose
  // means nothing without them.
  function rsiCard(pred) {
    const ind = (pred && pred.indicators) || {};
    const r = num(ind.rsi_14);
    if (r === null) return '';
    const zone = r >= 70 ? ['Overbought', 'text-down'] : r <= 30 ? ['Oversold', 'text-up']
                                                                : ['Neutral', 'text-ink-muted'];
    const band = pred.confidence_band;
    return `<div class="fact-card">
      <div class="flex items-baseline justify-between gap-3 mb-2">
        <span class="text-[13px] font-semibold">RSI(14)</span>
        <span class="font-mono text-[13px] font-semibold">${r.toFixed(1)}
          <span class="text-[11px] font-sans font-medium ${zone[1]}">${zone[0]}</span></span>
      </div>
      <svg viewBox="0 0 300 14" preserveAspectRatio="none" class="w-full h-3.5" role="img"
           aria-label="RSI ${r.toFixed(1)} of 100, oversold below 30, overbought above 70">
        <line class="gauge-track" x1="2" x2="298" y1="7" y2="7" stroke-width="4" stroke-linecap="round" />
        <line x1="2" x2="${(30 / 100) * 296 + 2}" y1="7" y2="7" stroke="#12833B" stroke-width="4" stroke-linecap="round" opacity=".35" />
        <line x1="${(70 / 100) * 296 + 2}" x2="298" y1="7" y2="7" stroke="#D33A2C" stroke-width="4" stroke-linecap="round" opacity=".35" />
        <!-- fill only: currentColor is ink on light and near-white on dark, which already
             separates the marker from the grey track. A hardcoded white ring would not. -->
        <circle cx="${(Math.max(0, Math.min(100, r)) / 100) * 296 + 2}" cy="7" r="5"
                fill="currentColor" />
      </svg>
      <div class="mt-1 flex justify-between text-[10.5px] text-ink-faint"><span>0</span><span>30</span><span>70</span><span>100</span></div>
      ${band ? `<div class="mt-2 pt-2 border-t border-[#ECEEF1] dark:border-[#1C222B] text-[11px] text-ink-muted">
        ${esc(pred.horizon || '')} view: <span class="font-medium text-ink dark:text-[#E6E9EE]">${esc(band)}</span>
        ${pred.direction ? '' : ' — no directional read'}</div>` : ''}
    </div>`;
  }

  // Charts are per-SYMBOL: pair each symbol's price payload with its prediction payload, so a
  // two-stock comparison draws two cards rather than mixing one stock's RSI into another's price.
  function chartsFor(evidence) {
    if (!evidence || !evidence.length) return '';
    const bySym = new Map();
    for (const e of evidence) {
      const r = e.result;
      if (!r || typeof r !== 'object' || r.error) continue;
      const sym = r.symbol || (e.args && e.args.symbol);
      if (!sym) continue;
      const slot = bySym.get(sym) || {};
      if (e.tool === 'get_price_history' && Array.isArray(r.recent)) slot.ph = r;
      if (e.tool === 'get_prediction' && r.indicators) slot.pred = r;
      bySym.set(sym, slot);
    }
    const cards = [];
    for (const [, slot] of bySym) {
      if (slot.ph) cards.push(sparkCard(slot.ph, slot.pred));
      if (slot.pred) cards.push(rsiCard(slot.pred));
    }
    const html = cards.filter(Boolean).join('');
    return html ? `<div class="grid gap-2.5 sm:grid-cols-2">${html}</div>` : '';
  }

  // -------------------------------------------------- follow-ups
  // A chat that ends every answer with nothing to do next is a search box. These are derived from
  // what the tools ACTUALLY resolved (the evidence payloads), never from the answer's prose — the
  // same rule titles.py follows, and for the same reason: prose names peer companies the user
  // never asked about, and a follow-up chip about the wrong company is a wrong answer waiting to
  // be clicked.
  function followUpsFor(evidence, toolsCalled) {
    if (!evidence || !evidence.length) return [];
    const called = new Set(toolsCalled || []);
    const syms = [];
    for (const e of evidence) {
      const r = e.result;
      if (!r || typeof r !== 'object' || r.error) continue;
      const s = r.symbol || (e.args && e.args.symbol);
      if (s && !syms.some((x) => x.symbol === s)) syms.push({ symbol: s, name: r.company_name });
    }
    if (!syms.length) return [];
    const out = [];
    const one = syms[0];
    const label = one.name || one.symbol;
    if (syms.length === 1) {
      if (!called.has('get_fundamentals')) out.push([`How do ${label}'s fundamentals look?`, 'How do the fundamentals look?']);
      if (!called.has('search_news')) out.push([`Any recent news on ${label}?`, 'Recent news?']);
      if (!called.has('get_value_score')) out.push([`Run the value screen on ${label}`, 'Value screen']);
      if (!called.has('get_prediction')) out.push([`What's the 6-month view on ${label}?`, '6-month view']);
    } else {
      out.push([`Compare ${syms.map((s) => s.symbol).join(' and ')} side by side`, 'Compare them']);
    }
    if (!called.has('get_methodology')) out.push(['How accurate is this system, really?', 'How accurate is this?']);
    return out.slice(0, 3);
  }

  // -------------------------------------------------- answer reveal
  // The server never streams answer TEXT — verify.review() rewrites it post-hoc to enforce the
  // forecast-% hard rule, so a partial answer could contradict the final one. But by the time the
  // `done` frame lands the text is final and verified, so releasing it block by block is purely a
  // display choice, and it removes the worst dead air in the app: the checklist settles on
  // "Checking the numbers" and then several hundred words used to appear in one thud.
  //
  // Split on BLANK LINES, never mid-token: a prefix cut inside `**bold` or a table renders as
  // broken markdown, and a half-drawn table is exactly the kind of thing a reader would screenshot.
  // Total reveal is capped, so a long answer arrives with rhythm rather than crawling.
  const REVEAL_TOTAL_MS = 1400;
  const settleReveals = () => document.querySelectorAll('.revealing').forEach(
    (el) => el._settleReveal && el._settleReveal());

  function revealAnswer(bodyEl, text, done) {
    const blocks = String(text || '').split(/\n{2,}/).filter((b) => b.trim());
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const finish = () => {
      bodyEl.innerHTML = renderMd(text);
      bodyEl.classList.remove('revealing');
      bodyEl._settleReveal = null;
      done && done();
    };
    if (reduced || blocks.length < 2) { finish(); return; }

    const step = Math.max(55, Math.min(150, REVEAL_TOTAL_MS / blocks.length));
    let i = 0, timer = null;
    bodyEl.classList.add('revealing');
    bodyEl._settleReveal = () => { clearTimeout(timer); finish(); };
    const tick = () => {
      i += 1;
      const stick = nearBottom();
      bodyEl.innerHTML = renderMd(blocks.slice(0, i).join('\n\n'));
      scrollDown(stick);
      if (i < blocks.length) timer = setTimeout(tick, step);
      else finish();
    };
    tick();
  }

  // A market answer is only true as of a moment: a ₹ price quoted at 10:05 is misleading by 15:30,
  // and a reloaded three-week-old chat renders its figures in exactly the same style as a live one.
  // Every answer therefore carries the time it was produced.
  function stampTime(meta, when) {
    const d = when instanceof Date ? when : new Date(when);
    if (isNaN(d)) return;
    const el = document.createElement('time');
    el.dateTime = d.toISOString();
    el.className = 'text-xs text-ink-faint';
    el.textContent = d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' });
    el.title = d.toLocaleString('en-IN');
    meta.appendChild(el);
  }

  function fillAssistant(row, data, opts = {}) {
    const { answer, tools_called, plan, interaction_id, feedback_token, feedback, evidence } = data;
    const stick = nearBottom();
    const steps = $('.msg-steps', row);
    if (steps) steps.remove();   // the checklist is ephemeral — the answer replaces it
    const body = $('.msg-body', row);

    // Facts drawn from the very payloads the answer cites (see chartsFor).
    const charts = $('.msg-charts', row);
    if (charts) {
      const html = chartsFor(evidence);
      if (html) { charts.innerHTML = html; charts.classList.remove('hidden'); }
      else charts.classList.add('hidden');
    }

    if (opts.reveal) revealAnswer(body, answer, () => scrollDown(stick));
    else body.innerHTML = renderMd(answer);

    const meta = $('.msg-meta', row);
    const work = evidenceBlock(evidence);
    if (work) meta.before(work);
    meta.classList.remove('hidden');
    meta.classList.add('flex');
    meta.innerHTML = '';
    // Copy (always available) — copies the raw answer text. Same helpers as the question bubble,
    // so the two can't drift apart.
    const copyBtn = iconButton('copy', 'Copy answer', null);
    wireCopy(copyBtn, answer);
    meta.appendChild(copyBtn);
    if (feedback) {
      const ic = feedback === 'up' ? 'thumbs-up' : 'thumbs-down';
      meta.innerHTML = `<span class="flex items-center gap-1.5 text-xs text-ink-faint"><i data-lucide="${ic}" class="w-3.5 h-3.5"></i> Thanks for the feedback</span>`;
    } else if (interaction_id != null && feedback_token) {
      // The token is the server's proof it served US this answer — /feedback rejects a bare id,
      // because interaction_log.id is sequential and anyone could otherwise walk it.
      const mk = (val, icon) => {
        const b = document.createElement('button');
        b.className = 'w-7 h-7 grid place-items-center rounded-lg text-ink-faint hover:text-brand hover:bg-brand-soft dark:hover:bg-[#16233B] transition-colors';
        b.setAttribute('aria-label', val === 'up' ? 'Good answer' : 'Bad answer');
        b.innerHTML = `<i data-lucide="${icon}" class="w-4 h-4"></i>`;
        b.onclick = () => sendFeedback(interaction_id, feedback_token, val, meta, icon);
        return b;
      };
      meta.appendChild(mk('up', 'thumbs-up'));
      meta.appendChild(mk('down', 'thumbs-down'));
    }
    // Phase-1 planner: the intended tool order (inspectable), shown before the actual "Tools:".
    if (plan && plan.length) {
      const p = document.createElement('span');
      p.className = 'text-xs text-ink-faint ml-1';
      p.title = plan.map((s) => `${s.tool}${s.why ? ' — ' + s.why : ''}`).join('\n');
      p.textContent = 'Planned: ' + plan.map((s) => s.tool).join(' → ');
      meta.appendChild(p);
    }
    if (tools_called && tools_called.length) {
      const t = document.createElement('span');
      t.className = 'text-xs text-ink-faint ml-1';
      t.textContent = 'Tools: ' + tools_called.join(', ');
      meta.appendChild(t);
    }
    stampTime(meta, opts.at || new Date());

    // Somewhere to go next. Suppressed on replayed history: a saved chat already contains
    // whatever the user asked next, so offering it again would be noise.
    const fu = $('.msg-followups', row);
    if (fu && !opts.replay) {
      const items = followUpsFor(evidence, tools_called);
      if (items.length) {
        fu.innerHTML = '';
        items.forEach(([question, label]) => {
          const b = document.createElement('button');
          b.className = 'followup';
          b.textContent = label;
          b.title = question;
          b.onclick = () => { if (!busy) ask(question); };
          fu.appendChild(b);
        });
        fu.classList.remove('hidden');
      }
    }
    refreshIcons();
    scrollDown(stick);
  }

  // A bare 👎 records that an answer was wrong but not HOW, and Loop 1 is a human review of
  // batched fixes — which needs a category to batch on. So the verdict is sent immediately (never
  // lose the signal if they don't elaborate) and the reason chips are an optional second click
  // that overwrites it with "down:<reason>".
  const FEEDBACK_REASONS = [
    ['wrong-company', 'Wrong company'],
    ['wrong-numbers', 'Wrong numbers'],
    ['too-vague', 'Too vague'],
    ['didnt-answer', "Didn't answer it"],
  ];

  async function postFeedback(id, token, value, reason) {
    try {
      await fetch(API + '/feedback', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ interaction_id: id, feedback: value, token, reason: reason || undefined }),
      });
    } catch {}
  }

  async function sendFeedback(id, token, value, meta, icon) {
    postFeedback(id, token, value);
    const thanks = `<span class="flex items-center gap-1.5 text-xs text-ink-faint"><i data-lucide="${icon}" class="w-3.5 h-3.5"></i> Thanks for the feedback</span>`;
    if (value === 'up') { meta.innerHTML = thanks; refreshIcons(); return; }

    meta.innerHTML = `<span class="text-xs text-ink-muted">What went wrong?</span>`;
    FEEDBACK_REASONS.forEach(([key, label]) => {
      const b = document.createElement('button');
      b.className = 'reason-chip text-ink-muted';
      b.textContent = label;
      b.onclick = () => {
        postFeedback(id, token, value, key);
        meta.innerHTML = thanks;
        refreshIcons();
      };
      meta.appendChild(b);
    });
    const skip = document.createElement('button');
    skip.className = 'text-xs text-ink-faint hover:text-ink-muted ml-1';
    skip.textContent = 'Skip';
    skip.onclick = () => { meta.innerHTML = thanks; refreshIcons(); };
    meta.appendChild(skip);
    refreshIcons();
  }

  // ---------------------------------------------------------------- send flow
  // POST /ask/stream and read the SSE frames off the response body (EventSource can't POST).
  // Progress frames drive the checklist; the terminal `done` frame is returned and rendered.
  async function streamAsk(payload, shell, signal) {
    const res = await fetch(API + '/ask/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify(payload),
      signal,
    });
    if (!res.ok || !res.body) throw new Error('HTTP ' + res.status);
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let done = null;
    for (;;) {
      const { value, done: eof } = await reader.read();
      if (eof) break;
      buf += decoder.decode(value, { stream: true });
      const frames = buf.split('\n\n');
      buf = frames.pop();                   // trailing partial frame stays buffered
      for (const frame of frames) {
        const line = frame.split('\n').find((l) => l.startsWith('data: '));
        if (!line) continue;
        const ev = JSON.parse(line.slice(6));
        if (ev.type === 'error') throw new Error(ev.message || 'stream failed');
        if (ev.type === 'done') { done = ev; continue; }
        applyEvent(shell, ev);
      }
    }
    if (!done) throw new Error('stream ended without an answer');
    return done;
  }

  // A turn that failed or was stopped, rendered so the QUESTION survives it (BUGS M19).
  // The old failure path cleared the composer before sending, dropped the turn from `history`,
  // and printed `Is the backend running? (HTTP 500)` — a question for whoever deploys the app,
  // shown to whoever is using it, with nothing to click. Since a Render cold start and the
  // free-tier daily quota both land here, this is a routine screen, not an edge case.
  function renderFailure(shell, text, userRow, stopped, err) {
    const steps = $('.msg-steps', shell);
    if (steps) steps.remove();
    const body = $('.msg-body', shell);
    body.innerHTML = stopped
      ? `<span class="text-ink-muted">You stopped this answer.</span>`
      : `<span class="text-ink-muted">I couldn't finish that one — the analysis service didn't respond. Your question is safe.</span>`;

    const meta = $('.msg-meta', shell);
    meta.classList.remove('hidden');
    meta.classList.add('flex');
    meta.innerHTML = '';

    const mk = (label, icon, fn) => {
      const b = document.createElement('button');
      b.className = 'h-7 px-2.5 rounded-lg border border-[#E1E4E8] dark:border-[#2A313B] text-xs font-semibold text-ink-muted hover:text-brand hover:border-brand transition-colors flex items-center gap-1.5';
      b.innerHTML = `<i data-lucide="${icon}" class="w-3.5 h-3.5"></i>${esc(label)}`;
      b.onclick = fn;
      return b;
    };
    // Both drop the failed exchange first, so a retry reads as one clean turn rather than
    // stacking a second copy of the question under the first.
    const dropTurn = () => {
      userRow && userRow.remove();
      shell.remove();
      if (!els.thread.children.length) { showEmpty(); showChips(); }
    };
    meta.appendChild(mk('Retry', 'rotate-ccw', () => { dropTurn(); ask(text); }));
    meta.appendChild(mk('Edit', 'pencil', () => {
      dropTurn();
      els.input.value = text;
      autoGrow();
      els.input.focus();
    }));
    if (!stopped && err) {
      // Kept for whoever needs it, out of the way of whoever doesn't.
      const d = document.createElement('span');
      d.className = 'text-xs text-ink-faint ml-1 cursor-help';
      d.textContent = 'Details';
      d.title = String((err && err.message) || err);
      meta.appendChild(d);
    }
    refreshIcons();
  }

  async function ask(text) {
    if (busy || !text.trim()) return;
    settleReveals();          // a still-revealing previous answer completes at once
    busy = true; setBusy(true);
    if (sentQuestions[sentQuestions.length - 1] !== text) sentQuestions.push(text);
    exitRecall();
    const userRow = addUser(text);
    history.push({ role: 'user', content: text });
    turnAt.push(Date.now());
    const shell = addAssistantShell();
    const payload = {
      message: text,
      history: history.slice(0, -1),
      conversation_id: conversationId,
      session_id: sessionId,
    };
    inflight = new AbortController();
    const signal = inflight.signal;
    try {
      let data;
      try {
        data = await streamAsk(payload, shell, signal);
      } catch (streamErr) {
        // Older backend, a proxy that buffers SSE, or no ReadableStream → one-shot JSON.
        // Only fall back if the stream never started: once progress has been rendered the
        // model is already running server-side, and retrying /ask would re-answer (and
        // re-persist) the same turn. A mid-stream failure surfaces as an error bubble.
        // A user-initiated stop is never retried either — that would defeat the button.
        if (streamErr.name === 'AbortError' || $('.step-row', shell)) throw streamErr;
        const res = await fetch(API + '/ask', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload), signal,
        });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        data = await res.json();
      }
      fillAssistant(shell, data, { reveal: true });
      history.push({ role: 'assistant', content: data.answer });
      turnAt.push(Date.now());
      if (data.conversation_id) {
        const isNew = !conversationId;
        conversationId = data.conversation_id;
        if (isNew) {
          loadRecent();                     // new saved chat → refresh sidebar
          writeRoute({ replace: true });    // …and it is addressable from its first answer
        }
      }
      saveLocalThread();
    } catch (e) {
      // Drop the user turn we optimistically pushed above: it never got an answer, and leaving it
      // in would send two consecutive user turns on the next request.
      history.pop();
      turnAt.pop();
      renderFailure(shell, text, userRow, e.name === 'AbortError', e);
    } finally {
      busy = false; setBusy(false);
      inflight = null;
      els.input.focus();
    }
  }

  // Stopping is client-side: it abandons the response we are reading. The server may still finish
  // the answer it already started (and, for a signed-in user, save it) — so a stopped turn can
  // reappear in that chat's history on reload. Cancelling server-side would need the tool loop to
  // be interruptible, which it isn't; what matters here is that the user is never stuck watching.
  function stopAsk() { if (inflight) inflight.abort(); }

  function setBusy(on) {
    // The send button BECOMES the stop button. The composer stays enabled throughout: locking the
    // only input for 10-30s is what made a slow answer feel like a hang.
    els.send.dataset.mode = on ? 'stop' : 'send';
    els.send.setAttribute('aria-label', on ? 'Stop generating' : 'Send');
    els.send.title = on ? 'Stop' : 'Send';
    els.send.innerHTML = on
      ? '<i data-lucide="square" class="w-[15px] h-[15px]" fill="currentColor"></i>'
      : '<i data-lucide="arrow-up" class="w-[18px] h-[18px]"></i>';
    els.chips.querySelectorAll('.chip').forEach((c) => (c.disabled = on));
    document.querySelectorAll('.followup').forEach((c) => (c.disabled = on));
    refreshIcons();
  }

  // ---------------------------------------------------------------- anonymous thread
  // A signed-in chat is saved server-side; an anonymous one lived only in a JS variable, so a
  // reload — or an accidental swipe-back on mobile — destroyed it with no warning and no way to
  // get it back. sessionStorage (not localStorage) matches what the user expects: it survives a
  // reload, and ends with the tab. Same reasoning as `sessionId` above.
  const THREAD_KEY = 'ss-thread';
  const turnAt = [];   // parallel to `history`: when each turn was rendered

  function saveLocalThread() {
    if (auth.logged_in) return;                       // saved chats already persist properly
    try {
      const turns = history.map((m, i) => ({ ...m, at: turnAt[i] || Date.now() })).slice(-40);
      sessionStorage.setItem(THREAD_KEY, JSON.stringify(turns));
    } catch {}
  }
  function clearLocalThread() { try { sessionStorage.removeItem(THREAD_KEY); } catch {} }

  function restoreLocalThread() {
    if (auth.logged_in || history.length) return false;
    let saved = [];
    try { saved = JSON.parse(sessionStorage.getItem(THREAD_KEY) || '[]'); } catch {}
    if (!Array.isArray(saved) || !saved.length) return false;
    history = saved.map(({ role, content }) => ({ role, content }));
    sentQuestions = saved.filter((m) => m.role === 'user').map((m) => m.content);
    exitRecall();
    turnAt.length = 0;
    saved.forEach((m) => turnAt.push(m.at));
    els.thread.innerHTML = '';
    hideChips();
    saved.forEach((m) => {
      if (m.role === 'user') addUser(m.content);
      else fillAssistant(addAssistantShell(),
                         { answer: m.content, tools_called: [], interaction_id: null },
                         { replay: true, at: m.at });
    });
    return true;
  }

  // ---------------------------------------------------------------- conversations
  function newChat(opts = {}) {
    closeDrawer();
    conversationId = null;
    history = [];
    turnAt.length = 0;
    sentQuestions = [];
    exitRecall();
    clearLocalThread();
    showEmpty();
    showChips();
    loadSuggestions();   // refresh — may reflect newly-mentioned stocks
    markActiveRecent();
    if (!opts.fromRoute) writeRoute();
    els.input.focus();
  }

  async function loadRecent() {
    if (!auth.logged_in) {
      els.recentHeader.classList.add('hidden');
      els.recentList.innerHTML = '';
      return;
    }
    let convs = [];
    try {
      const r = await fetch(API + '/conversations');
      convs = (await r.json()).conversations || [];
    } catch {}
    els.recentHeader.classList.toggle('hidden', convs.length === 0);
    els.recentList.innerHTML = '';
    convs.forEach((c) => {
      const row = document.createElement('div');
      row.className = 'recent-row group flex items-center gap-1';
      row.dataset.id = c.id;
      const title = c.title || 'New chat';
      row.innerHTML =
        `<button class="recent-item flex-1 min-w-0 text-left" title="${esc(title)}">${esc(title)}</button>
         <button class="recent-edit opacity-0 group-hover:opacity-100 w-7 h-7 grid place-items-center rounded-lg text-ink-faint hover:text-brand transition" title="Rename">
           <i data-lucide="pencil" class="w-3.5 h-3.5"></i>
         </button>
         <button class="recent-del opacity-0 group-hover:opacity-100 w-7 h-7 grid place-items-center rounded-lg text-ink-faint hover:text-down transition" title="Delete">
           <i data-lucide="trash-2" class="w-4 h-4"></i>
         </button>`;
      $('.recent-item', row).onclick = () => loadConversation(c.id);
      $('.recent-edit', row).onclick = (e) => { e.stopPropagation(); startRename(c.id, title, row); };
      $('.recent-del', row).onclick = (e) => { e.stopPropagation(); deleteConversation(c.id); };
      els.recentList.appendChild(row);
    });
    refreshIcons();
    markActiveRecent();
  }

  function markActiveRecent() {
    els.recentList.querySelectorAll('.recent-row').forEach((r) =>
      r.classList.toggle('active', r.dataset.id === conversationId));
  }

  async function loadConversation(id, opts = {}) {
    if (busy) return;
    closeDrawer();
    try {
      const r = await fetch(API + '/conversations/' + id);
      if (!r.ok) throw 0;
      const msgs = (await r.json()).messages || [];
      conversationId = id;
      history = msgs.map((m) => ({ role: m.role, content: m.content }));
      sentQuestions = msgs.filter((m) => m.role === 'user').map((m) => m.content);
      exitRecall();
      turnAt.length = 0;
      msgs.forEach((m) => turnAt.push(m.created_at));
      els.thread.innerHTML = '';
      if (!msgs.length) { showEmpty(); showChips(); loadSuggestions(); }
      else { hideChips(); }
      msgs.forEach((m) => {
        if (m.role === 'user') { addUser(m.content); }
        else {
          const shell = addAssistantShell();
          // `replay`: no reveal animation and no follow-up chips — the next turn is already
          // below this one. `at` is the message's real saved time, so a three-week-old answer
          // is never dressed up as a live one.
          fillAssistant(shell, {
            answer: m.content, tools_called: m.tools_called || [],
            interaction_id: m.interaction_id, feedback_token: m.feedback_token,
            feedback: null,
          }, { replay: true, at: m.created_at });
        }
      });
      markActiveRecent();
      if (!opts.fromRoute) writeRoute();
    } catch {
      // The chat is gone, or was never ours (a shared link opened by the wrong account). Leaving
      // `#/c/<id>` in the bar would be an address that lies about what is on screen.
      if (opts.fromRoute) {
        applyingRoute = false;
        conversationId = null;
        writeRoute({ replace: true });
        showEmpty();
        showChips();
      }
    }
  }

  // Inline-rename a saved chat: swap the title button for an input, commit on Enter/blur.
  function startRename(id, current, row) {
    const btn = $('.recent-item', row);
    if (!btn) return;
    const input = document.createElement('input');
    input.type = 'text';
    input.value = current;
    input.className = 'recent-item flex-1 min-w-0 px-3 py-2 rounded-lg bg-white dark:bg-[#0B0E12] border border-brand outline-none text-sm text-ink dark:text-[#E6E9EE]';
    btn.replaceWith(input);
    input.focus();
    input.select();
    let done = false;
    const commit = async (save) => {
      if (done) return; done = true;
      const title = input.value.trim();
      if (save && title && title !== current) {
        try {
          await fetch(API + '/conversations/' + id, {
            method: 'PATCH', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ title }),
          });
        } catch {}
      }
      loadRecent();
    };
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); commit(true); }
      else if (e.key === 'Escape') { e.preventDefault(); commit(false); }
    });
    input.addEventListener('blur', () => commit(true));
  }

  async function deleteConversation(id) {
    try { await fetch(API + '/conversations/' + id, { method: 'DELETE' }); } catch {}
    if (id === conversationId) newChat();
    loadRecent();
  }

  // ---------------------------------------------------------------- auth
  function renderAuth() {
    const slot = els.authSlot;
    if (auth.logged_in && auth.user) {
      const name = auth.user.name || auth.user.email;
      const initial = (name || '?')[0].toUpperCase();
      slot.innerHTML =
        `<div class="flex items-center gap-2.5 px-1 mb-2">
           <div class="w-8 h-8 rounded-full grid place-items-center bg-brand-soft dark:bg-[#16233B] text-brand dark:text-[#7ea6ff] font-bold text-sm">${esc(initial)}</div>
           <div class="leading-tight min-w-0">
             <div class="text-sm font-semibold truncate">${esc(name)}</div>
             <div class="text-xs text-ink-muted truncate">${esc(auth.user.email)}</div>
           </div>
         </div>
         <a href="${API}/auth/logout" class="flex items-center justify-center gap-2 text-sm font-medium py-2 rounded-lg text-ink-muted hover:bg-black/[.04] dark:hover:bg-white/[.05] transition"><i data-lucide="log-out" class="w-4 h-4"></i> Log out</a>`;
      els.portfolioNav.style.display = 'flex';    // Portfolio is signed-in only
      els.alertsBtn.style.display = 'grid';       // alerts bell is signed-in only
      loadAlertsBadge();
    } else {
      els.portfolioNav.style.display = 'none';
      els.alertsBtn.style.display = 'none';
      slot.innerHTML =
        `<div class="mb-1">
           <div class="text-sm font-semibold">Get responses tailored to you</div>
           <div class="text-[12px] text-ink-muted mt-0.5">Log in to save chats and pick up where you left off.</div>
         </div>
         <button id="open-login" class="w-full h-10 mt-1 rounded-full border border-[#D9DCE1] dark:border-[#2A313B] bg-white dark:bg-[#161B22] text-sm font-semibold hover:border-brand hover:text-brand transition-colors">Log in</button>`;
      $('#open-login').onclick = () => openLogin();
    }
    refreshIcons();
  }

  // ---------------------------------------------------------------- login modal
  const modal = {
    root: $('#login-modal'), form: $('#login-form'), email: $('#login-email'),
    pass: $('#login-password'), name: $('#login-name'), err: $('#login-error'),
    submit: $('#login-submit'), title: $('#login-title'), sub: $('#login-sub'),
    toggle: $('#login-toggle'), toggleText: $('#login-toggle-text'),
  };
  let signupMode = false;

  function applyMode() {
    modal.name.classList.toggle('hidden', !signupMode);
    modal.pass.autocomplete = signupMode ? 'new-password' : 'current-password';
    modal.title.textContent = signupMode ? 'Create your account' : 'Log in or sign up';
    modal.sub.textContent = signupMode
      ? 'Use your email and a password (at least 8 characters).'
      : 'Sign in to save your chats and pick up where you left off.';
    modal.submit.textContent = signupMode ? 'Create account' : 'Continue';
    modal.toggleText.textContent = signupMode ? 'Already have an account?' : "Don't have an account?";
    modal.toggle.textContent = signupMode ? 'Log in' : 'Sign up';
    modal.err.classList.add('hidden');
  }

  // Not routed — see the note on registerDialog. Focus goes to the email field rather than the
  // generic "first focusable", which would be the close button.
  registerDialog('login', modal.root, { routed: false, focus: '#login-email',
                                        onClose: () => modal.form.reset() });

  function openLogin(mode = 'login') {
    signupMode = mode === 'signup';
    applyMode();
    openDialog('login');
  }
  function closeLogin() { closeDialog(); }

  modal.toggle.onclick = () => { signupMode = !signupMode; applyMode(); modal.email.focus(); };
  $('#login-close').onclick = closeLogin;

  modal.form.addEventListener('submit', async (e) => {
    e.preventDefault();
    modal.err.classList.add('hidden');
    modal.submit.disabled = true;
    const body = {
      email: modal.email.value.trim(),
      password: modal.pass.value,
      name: signupMode ? modal.name.value.trim() : undefined,
    };
    try {
      const res = await fetch(API + (signupMode ? '/auth/signup' : '/auth/password-login'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const d = await res.json().catch(() => ({}));
        throw new Error(d.detail || 'Something went wrong. Please try again.');
      }
      closeLogin();
      await fetchAuth();       // re-render sidebar + load saved chats
      newChat();               // fresh thread under the new identity
    } catch (err) {
      modal.err.textContent = String(err.message || err);
      modal.err.classList.remove('hidden');
    } finally {
      modal.submit.disabled = false;
    }
  });

  // Surface a brief message if login bounced (e.g. OAuth not configured yet).
  function handleLoginStatus() {
    const params = new URLSearchParams(location.search);
    const status = params.get('login');
    if (!status) return;
    const msg = status === 'unconfigured'
      ? 'Google login isn\'t configured yet. Add GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET (see DEPLOY.md).'
      : status === 'failed' ? 'Sign-in failed or was cancelled. Please try again.' : null;
    if (msg) {
      const bar = document.createElement('div');
      bar.className = 'fixed top-4 left-1/2 -translate-x-1/2 z-[100] px-4 py-2.5 rounded-xl bg-ink text-white text-sm shadow-soft animate-fade-up';
      bar.textContent = msg;
      document.body.appendChild(bar);
      setTimeout(() => bar.remove(), 6000);
    }
    window.history.replaceState({}, '', location.pathname);
  }

  async function fetchAuth() {
    try {
      const r = await fetch(API + '/auth/me');
      auth = await r.json();
    } catch { auth = { logged_in: false, configured: false, user: null }; }
    renderAuth();
    loadRecent();
    // An anonymous thread only lives in this tab, so a reload must not silently destroy it.
    const restored = restoreLocalThread();
    if (!restored && !history.length) loadSuggestions();  // personalization changes with sign-in/out
    applyRoute();   // #/c/<id> and #/portfolio — needs auth resolved first, so it happens here
  }

  // ---------------------------------------------------------------- symbol typeahead
  // A symbol box used to be free text, so adding a holding meant KNOWING the ticker — and a wrong
  // guess was stored rather than refused: db.portfolio.canonical_symbol falls back to whatever was
  // typed, so "sbi bluechip fund" became a holding called SBI BLUECHIP FUND that matches nothing in
  // any tool, scan or alert. Now the user searches by name and picks a real listing.
  //
  // Rules this widget follows, all for the same reason — this project's worst outcome is confident
  // information about the WRONG company:
  //   - it never auto-selects, not even when exactly one row matches. It fills the box only when
  //     the user picks a row, so what is stored is always what they chose to store.
  //   - the picked company's NAME stays on screen under the box. The symbol alone cannot show a
  //     mis-pick, and for a fund `MF:122639` cannot even be read.
  //   - free text still submits. The picker is a shortcut past the resolver, never a gate in
  //     front of it: a listing our sources don't index must stay addable.
  const suggestBox = $('#symbol-suggest');
  const sug = { input: null, items: [], hi: -1, timer: 0, abort: null, kinds: 'all' };

  const suggestOpen = () => !suggestBox.classList.contains('hidden');

  // Positioned from the input's own rect, and re-positioned on any scroll (capture: the dialog
  // panel scrolls internally, and that scroll does not bubble).
  function placeSuggest() {
    if (!sug.input) return;
    const r = sug.input.getBoundingClientRect();
    const width = Math.max(r.width, 260);
    const below = window.innerHeight - r.bottom;
    suggestBox.style.width = Math.min(width, window.innerWidth - 16) + 'px';
    suggestBox.style.left = Math.max(8, Math.min(r.left, window.innerWidth - width - 8)) + 'px';
    // Flip above the box when there isn't room under it — otherwise the list opens off-screen on
    // a short viewport, which is exactly where the keyboard already eats half the screen.
    if (below < 220 && r.top > below) {
      suggestBox.style.top = 'auto';
      suggestBox.style.bottom = (window.innerHeight - r.top + 6) + 'px';
    } else {
      suggestBox.style.bottom = 'auto';
      suggestBox.style.top = (r.bottom + 6) + 'px';
    }
  }

  function closeSuggest() {
    suggestBox.classList.add('hidden');
    suggestBox.innerHTML = '';
    sug.items = []; sug.hi = -1;
    if (sug.input) {
      sug.input.setAttribute('aria-expanded', 'false');
      sug.input.removeAttribute('aria-activedescendant');
    }
  }

  function renderSuggest() {
    if (!sug.items.length) { closeSuggest(); return; }
    suggestBox.innerHTML = sug.items.map((it, i) => {
      const fund = it.type === 'fund';
      // A fund leads with its scheme name (its symbol is an AMFI code nobody can read); a stock
      // leads with the ticker, which is the thing being stored.
      const lead = fund ? (it.name || it.symbol) : it.symbol;
      const sub = fund ? [it.symbol, it.detail].filter(Boolean).join(' · ') : (it.name || '');
      const tag = fund
        ? '<span class="ml-auto shrink-0 px-1.5 py-0.5 rounded text-[10px] font-semibold bg-brand/10 text-brand dark:bg-brand/15">FUND</span>'
        : '';
      return `<li id="sug-opt-${i}" role="option" data-i="${i}" aria-selected="${i === sug.hi}"
                  class="px-3 py-2 cursor-pointer ${i === sug.hi ? 'bg-brand-soft dark:bg-[#16233B]' : ''}">
          <div class="flex items-center gap-2">
            <span class="font-semibold truncate">${esc(lead)}</span>${tag}
          </div>
          ${sub ? `<div class="text-xs text-ink-muted truncate">${esc(sub)}</div>` : ''}
        </li>`;
    }).join('');
    suggestBox.classList.remove('hidden');
    sug.input.setAttribute('aria-expanded', 'true');
    if (sug.hi >= 0) sug.input.setAttribute('aria-activedescendant', 'sug-opt-' + sug.hi);
    else sug.input.removeAttribute('aria-activedescendant');
    placeSuggest();
  }

  function moveSuggest(step) {
    if (!sug.items.length) return;
    sug.hi = (sug.hi + step + sug.items.length) % sug.items.length;
    renderSuggest();
    const row = suggestBox.children[sug.hi];
    if (row && row.scrollIntoView) row.scrollIntoView({ block: 'nearest' });
  }

  async function loadSuggest(input, q) {
    if (sug.abort) sug.abort.abort();
    sug.abort = new AbortController();
    let results = null;
    try {
      const r = await fetch(`${API}/symbols/search?q=${encodeURIComponent(q)}&kinds=${sug.kinds}`,
                            { signal: sug.abort.signal });
      if (r.ok) results = (await r.json()).results || [];
    } catch { return; }          // aborted by the next keystroke, or offline — leave the box alone
    if (results === null || sug.input !== input || input.value.trim() !== q) return;
    sug.items = results; sug.hi = -1;
    renderSuggest();
  }

  function attachSymbolPicker(input, opts = {}) {
    const caption = opts.caption ? $(opts.caption) : null;
    const kinds = opts.kinds || 'all';

    // Clearing the caption on every edit is the point of it: it may only ever describe the symbol
    // currently in the box, never the one picked two edits ago.
    function clear() {
      if (caption) { caption.textContent = ''; caption.classList.add('hidden'); }
      if (sug.input === input) closeSuggest();
    }

    function choose(i) {
      const it = sug.items[i];
      if (!it) return;
      input.value = it.symbol;
      if (caption) {
        caption.textContent = [it.name, it.detail].filter(Boolean).join(' · ');
        caption.classList.remove('hidden');
      }
      closeSuggest();
      if (opts.onPick) opts.onPick(it);
    }

    input.addEventListener('input', () => {
      if (caption) { caption.textContent = ''; caption.classList.add('hidden'); }
      clearTimeout(sug.timer);
      const q = input.value.trim();
      if (input.readOnly || q.length < 2) { if (sug.input === input) closeSuggest(); return; }
      sug.input = input; sug.kinds = kinds; sug.choose = choose;   // the box now belongs to us
      sug.timer = setTimeout(() => loadSuggest(input, q), 200);   // per keystroke -> per pause
    });

    input.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        if (!suggestOpen() || sug.input !== input) return;
        e.preventDefault();
        moveSuggest(e.key === 'ArrowDown' ? 1 : -1);
      } else if (e.key === 'Enter') {
        // Only when a row is actually highlighted. Enter on a typed symbol must still submit the
        // form — the picker is a shortcut, not a checkpoint.
        if (suggestOpen() && sug.input === input && sug.hi >= 0) { e.preventDefault(); choose(sug.hi); }
      } else if (e.key === 'Escape') {
        // Closing the list must not also close the dialog: there is ONE Escape handler, on
        // document, and stopping propagation here is what gives this the first say.
        if (suggestOpen() && sug.input === input) { e.stopPropagation(); closeSuggest(); }
      } else if (e.key === 'Tab') {
        if (sug.input === input) closeSuggest();
      }
    });

    input.addEventListener('blur', () => { if (sug.input === input) closeSuggest(); });
    return { clear };
  }

  // mousedown, not click, and prevented: the default would blur the input, whose own blur handler
  // closes the list — so the click would land on nothing.
  suggestBox.addEventListener('mousedown', (e) => {
    const row = e.target.closest('li[data-i]');
    if (!row || !sug.choose) return;
    e.preventDefault();
    sug.choose(+row.dataset.i);
  });

  window.addEventListener('resize', () => { if (suggestOpen()) placeSuggest(); });
  window.addEventListener('scroll', () => { if (suggestOpen()) placeSuggest(); }, true);

  // ---------------------------------------------------------------- portfolio (memory)
  const pf = {
    root: $('#portfolio-modal'), list: $('#holdings-list'),
    holdingForm: $('#holding-form'), sym: $('#h-symbol'), qty: $('#h-qty'), price: $('#h-price'),
    thesis: $('#h-thesis'), submitBtn: $('#h-submit'), cancelBtn: $('#h-cancel'),
    // this holding's OWN horizon/risk; '' means "use my default" (M22)
    hHorizon: $('#h-horizon'), hRisk: $('#h-risk'),
    ctxForm: $('#context-form'), risk: $('#c-risk'), horizon: $('#c-horizon'), goal: $('#c-goal'),
    saved: $('#portfolio-saved'), error: $('#h-error'),
    editing: null,   // symbol currently being edited, or null when adding a new holding
  };
  // Funds included: a fund IS addable here (v6 §4 values it into the P&L), and it is where a picker
  // helps most — canonical_symbol REFUSES an ambiguous fund name rather than storing the wrong
  // scheme, so "hdfc mutual fund" is a dead end that no amount of retyping fixes.
  pf.symPicker = attachSymbolPicker(pf.sym, { caption: '#h-symbol-picked', kinds: 'all',
                                              onPick: () => pf.error.classList.add('hidden') });

  // A holding's OWN horizon/risk, shown on its row so the per-position setting is visible at a
  // glance — the whole point of M22 is that these differ between holdings.
  const HOLDING_HORIZONS = { 'short-term': 'Short-term', 'swing': 'Swing',
                             'long-term (5y+)': 'Long-term (5y+)' };
  const HOLDING_RISKS = { low: 'Low risk', medium: 'Medium risk', high: 'High risk' };

  function renderHoldings(holdings) {
    if (!holdings.length) {
      pf.list.innerHTML = `<p class="text-sm text-ink-muted">No holdings yet — add one below.</p>`;
      return;
    }
    pf.list.innerHTML = holdings.map((h, i) => {
      const bits = [];
      if (h.quantity != null) bits.push(`${(+h.quantity).toLocaleString('en-IN')} sh`);
      if (h.avg_buy_price != null) bits.push(`@ ₹${(+h.avg_buy_price).toLocaleString('en-IN')}`);
      const meta = bits.length ? `<span class="text-xs text-ink-muted ml-2">${esc(bits.join(' '))}</span>` : '';
      const chips = [];
      if (h.horizon) chips.push(HOLDING_HORIZONS[h.horizon] || h.horizon);
      if (h.risk_tolerance) chips.push(HOLDING_RISKS[h.risk_tolerance] || h.risk_tolerance);
      // No chips is not "nothing set" — it means this holding follows the account defaults, and
      // saying so is the difference between an empty row and an informative one.
      const prefRow = chips.length
        ? `<div class="flex flex-wrap gap-1 mt-1.5">${chips.map((c) =>
            `<span class="px-1.5 py-0.5 rounded text-[11px] font-medium bg-brand/10 text-brand dark:bg-brand/15">${esc(c)}</span>`).join('')}</div>`
        : `<div class="text-[11px] text-ink-faint mt-1">Using your default horizon &amp; risk</div>`;
      const thesis = (h.thesis || '').trim();
      const thesisRow = thesis
        ? `<div class="text-xs text-ink-muted mt-1 italic truncate">“${esc(thesis)}”</div>` : '';
      return `<div class="px-3 py-2 rounded-lg bg-[#F7F8FA] dark:bg-[#12171E] border border-[#ECEEF1] dark:border-[#1C222B]">
          <div class="flex items-center justify-between gap-2">
            <button class="pf-edit min-w-0 truncate text-left" data-i="${i}" title="Edit"><span class="font-semibold text-sm">${esc(h.symbol)}</span>${meta}</button>
            <button class="pf-del shrink-0 w-7 h-7 grid place-items-center rounded-md text-ink-faint hover:text-down hover:bg-down-soft dark:hover:bg-[#2A1615] transition" data-symbol="${esc(h.symbol)}" aria-label="Remove ${esc(h.symbol)}"><i data-lucide="trash-2" class="w-4 h-4"></i></button>
          </div>${prefRow}${thesisRow}
        </div>`;
    }).join('');
    pf.list.querySelectorAll('.pf-del').forEach((b) =>
      (b.onclick = () => removeHolding(b.dataset.symbol)));
    pf.list.querySelectorAll('.pf-edit').forEach((b) =>
      (b.onclick = () => editHolding(holdings[+b.dataset.i])));
    refreshIcons();
  }

  // Back to "add a new holding" mode: clear the form and drop any edit lock.
  function resetHoldingForm() {
    pf.holdingForm.reset();
    pf.editing = null;
    pf.sym.readOnly = false;
    pf.sym.classList.remove('opacity-60', 'cursor-not-allowed');
    pf.submitBtn.textContent = 'Add';
    pf.cancelBtn.classList.add('hidden');
    pf.symPicker.clear();
    pf.error.classList.add('hidden');
  }

  // Prefill the form from an existing holding so re-submitting upserts (edits) it. The symbol is
  // locked while editing — the upsert keys on it, so letting it change would spawn a duplicate
  // row instead of editing the one they clicked.
  function editHolding(h) {
    pf.editing = h.symbol;
    pf.symPicker.clear();       // the caption describes a PICK; an edit is not one
    pf.sym.value = h.symbol || '';
    pf.qty.value = h.quantity != null ? h.quantity : '';
    pf.price.value = h.avg_buy_price != null ? h.avg_buy_price : '';
    pf.hHorizon.value = h.horizon || '';        // '' = the "Use my default" option
    pf.hRisk.value = h.risk_tolerance || '';
    pf.thesis.value = h.thesis || '';
    pf.sym.readOnly = true;
    pf.sym.classList.add('opacity-60', 'cursor-not-allowed');
    pf.submitBtn.textContent = 'Save';
    pf.cancelBtn.classList.remove('hidden');
    pf.qty.focus();
  }

  // POST the holding currently typed in the form (add or edit). Returns 'sent' | 'empty' |
  // 'failed'. Shared by the Add button and the bottom Save button, so a holding typed but never
  // "Add"-ed isn't silently lost on Save.
  //
  // A rejection here is a REACHABLE answer, not a theoretical one: POST /portfolio 400s when
  // canonical_symbol refuses an ambiguous fund name ("hdfc mutual fund") and when clean_pref gets
  // an off-vocabulary risk/horizon. The response used to be thrown away — the form reset itself,
  // the holding was never stored, and nothing on screen said so. (BUGS M23.)
  async function submitHolding() {
    const symbol = pf.sym.value.trim();
    if (!symbol) return 'empty';
    const body = {
      symbol,
      quantity: pf.qty.value ? +pf.qty.value : null,
      avg_buy_price: pf.price.value ? +pf.price.value : null,
      thesis: pf.thesis.value.trim(),   // WYSIWYG: "" clears the thesis, text sets it
      // Same WYSIWYG rule for this holding's own horizon/risk: the form always sends both, so
      // "Use my default" ("") clears the override rather than leaving a stale one behind.
      horizon: pf.hHorizon.value,
      risk_tolerance: pf.hRisk.value,
    };
    let problem = '';
    try {
      const r = await fetch(API + '/portfolio', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!r.ok) {
        const detail = await r.json().then((d) => d && d.detail).catch(() => '');
        problem = `Couldn't add “${symbol}”` + (detail ? ` — ${detail}` : '. Please try again.');
      }
    } catch {
      problem = "Couldn't reach the server — check your connection and try again.";
    }
    if (problem) {
      // The form is NOT reset: what they typed is the thing they still need, and retyping it is
      // the whole cost of the bug this replaces.
      pf.error.textContent = problem;
      pf.error.classList.remove('hidden');
      return 'failed';
    }
    resetHoldingForm();
    return 'sent';
  }

  async function loadPortfolio() {
    try {
      const r = await fetch(API + '/portfolio');
      if (!r.ok) return;
      const d = await r.json();
      renderHoldings(d.holdings || []);
      const c = d.context || {};
      pf.risk.value = c.risk_tolerance || '';
      pf.horizon.value = c.horizon || '';
      pf.goal.value = c.goal || '';
    } catch {}
  }

  registerDialog('portfolio', pf.root, { requiresAuth: true, focus: '#h-symbol', onOpen: () => {
    pf.saved.classList.add('hidden');
    resetHoldingForm();
    loadPortfolio();
  } });
  function openPortfolio() { openDialog('portfolio'); }
  function closePortfolio() { closeDialog(); }

  async function removeHolding(symbol) {
    try { await fetch(API + '/portfolio/' + encodeURIComponent(symbol), { method: 'DELETE' }); } catch {}
    loadPortfolio();
  }

  pf.cancelBtn.addEventListener('click', () => resetHoldingForm());

  pf.holdingForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const status = await submitHolding();
    if (status === 'failed') { pf.sym.focus(); return; }   // keep the typed row for a second go
    if (status === 'sent') { pf.sym.focus(); loadPortfolio(); }
  });

  pf.ctxForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    // Flush a holding that was typed but not "Add"-ed, so the prominent Save button never
    // silently drops it — the original "I can only add one / nothing saved" confusion.
    await submitHolding();
    try {
      await fetch(API + '/context', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          risk_tolerance: pf.risk.value || null,
          horizon: pf.horizon.value || null,
          goal: pf.goal.value.trim() || null,
        }),
      });
      pf.saved.classList.remove('hidden');
      setTimeout(() => pf.saved.classList.add('hidden'), 2000);
    } catch {}
    loadPortfolio();
  });

  els.portfolioNav.addEventListener('click', () => openPortfolio());
  $('#portfolio-close').onclick = closePortfolio;

  // ---------------------------------------------------------------- opportunities (scanner)
  const opp = { root: $('#opportunities-modal'), list: $('#opp-list'), dir: 'up', hz: '6m' };

  function askAbout(sym) {   // prefill the composer with a question about a symbol
    els.input.value = `Give me a full analysis of ${sym}.`;
    autoGrow(); els.input.focus();
  }

  const BAND_CLS = {
    'Very likely': 'text-up bg-up-soft dark:bg-[#122619]',
    'Likely': 'text-up bg-up-soft dark:bg-[#122619]',
    'Roughly an even chance': 'text-ink-muted bg-black/[.05] dark:bg-white/[.06]',
    'Unlikely': 'text-down bg-down-soft dark:bg-[#2A1615]',
    'Very unlikely': 'text-down bg-down-soft dark:bg-[#2A1615]',
  };

  function renderOpp(data) {
    const rows = (data && data.results) || [];
    if (!rows.length) {
      opp.list.innerHTML = `<p class="text-sm text-ink-muted">${esc((data && data.note) || 'No results yet — the nightly scan may not have run.')}</p>`;
      return;
    }
    opp.list.innerHTML = rows.map((r) => {
      const band = r.confidence_band || '—';
      const bandCls = BAND_CLS[band] || 'text-ink-muted bg-black/[.05] dark:bg-white/[.06]';
      const chg = r.change_pct != null ? `${r.change_pct >= 0 ? '+' : ''}${(+r.change_pct).toFixed(2)}%` : '';
      const chgCls = (r.change_pct || 0) >= 0 ? 'text-up' : 'text-down';
      const ma = `${r.above_ma_50 ? '>' : '<'}50D · ${r.above_ma_200 ? '>' : '<'}200D`;
      const rsi = r.rsi_14 != null ? `RSI ${(+r.rsi_14).toFixed(0)}` : '';
      return `<div class="flex items-center justify-between gap-3 px-3 py-2.5 rounded-lg bg-[#F7F8FA] dark:bg-[#12171E] border border-[#ECEEF1] dark:border-[#1C222B]">
          <div class="min-w-0">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="font-semibold text-sm">${esc(r.symbol)}</span>
              <span class="text-[11px] font-semibold px-1.5 py-0.5 rounded-md ${bandCls}">${esc(band)}</span>
              ${chg ? `<span class="font-mono text-xs font-semibold ${chgCls}">${chg}</span>` : ''}
            </div>
            <div class="text-xs text-ink-muted mt-0.5 truncate">${r.price != null ? '₹' + (+r.price).toLocaleString('en-IN') : ''} · ${esc(ma)}${rsi ? ' · ' + rsi : ''}${r.macd_state ? ' · MACD ' + esc(r.macd_state) : ''}</div>
          </div>
          <button class="opp-ask shrink-0 h-8 px-3 rounded-lg border border-[#E1E4E8] dark:border-[#2A313B] text-xs font-semibold hover:border-brand hover:text-brand transition" data-sym="${esc(r.symbol)}">Ask</button>
        </div>`;
    }).join('');
    opp.list.querySelectorAll('.opp-ask').forEach((b) =>
      (b.onclick = () => { closeOpp(); askAbout(b.dataset.sym); }));
  }

  async function loadScan() {
    opp.list.innerHTML = `<p class="text-sm text-ink-faint">Loading the screen…</p>`;
    try {
      const r = await fetch(`${API}/scan?direction=${opp.dir}&horizon=${opp.hz}&limit=8`);
      renderOpp(r.ok ? await r.json() : null);
    } catch { renderOpp(null); }
  }
  function syncOppToggles() {
    opp.root.querySelectorAll('.opp-dir').forEach((b) => b.classList.toggle('active', b.dataset.dir === opp.dir));
    opp.root.querySelectorAll('.opp-hz').forEach((b) => b.classList.toggle('active', b.dataset.hz === opp.hz));
  }
  registerDialog('opportunities', opp.root, { onOpen: () => { syncOppToggles(); loadScan(); } });
  function openOpp() { openDialog('opportunities'); }
  function closeOpp() { closeDialog(); }

  opp.root.querySelectorAll('.opp-dir').forEach((b) =>
    (b.onclick = () => { opp.dir = b.dataset.dir; syncOppToggles(); loadScan(); }));
  opp.root.querySelectorAll('.opp-hz').forEach((b) =>
    (b.onclick = () => { opp.hz = b.dataset.hz; syncOppToggles(); loadScan(); }));
  els.oppNav.addEventListener('click', () => openOpp());
  $('#opportunities-close').onclick = closeOpp;

  // ---------------------------------------------------------------- alerts (proactive)
  const al = { root: $('#alerts-modal'), list: $('#alerts-list') };

  async function loadAlertsBadge() {
    try {
      const r = await fetch(API + '/alerts');
      if (!r.ok) return;
      const n = (await r.json()).unseen || 0;
      els.alertsBadge.textContent = n > 9 ? '9+' : String(n);
      els.alertsBadge.classList.toggle('hidden', n === 0);
    } catch {}
  }

  function renderAlerts(list) {
    if (!list.length) {
      al.list.innerHTML = `<p class="text-sm text-ink-muted">No alerts right now. We'll flag bearish setups on your holdings here.</p>`;
      return;
    }
    al.list.innerHTML = list.map((a) => `
        <div class="px-3 py-2.5 rounded-lg bg-[#F7F8FA] dark:bg-[#12171E] border border-[#ECEEF1] dark:border-[#1C222B] ${a.seen ? '' : 'ring-1 ring-brand/30'}">
          <div class="flex items-center justify-between gap-2 mb-1">
            <span class="font-semibold text-sm">${esc(a.symbol)}</span>
            <button class="al-ask text-xs font-semibold text-brand hover:underline" data-sym="${esc(a.symbol)}">Ask about it</button>
          </div>
          <div class="text-xs text-ink-muted leading-relaxed">${esc(a.message)}</div>
        </div>`).join('');
    al.list.querySelectorAll('.al-ask').forEach((b) =>
      (b.onclick = () => { closeAlerts(); askAbout(b.dataset.sym); }));
  }

  registerDialog('alerts', al.root, { requiresAuth: true, onOpen: () => loadAlerts() });
  function openAlerts() { openDialog('alerts'); }

  async function loadAlerts() {
    al.list.innerHTML = `<p class="text-sm text-ink-faint">Loading…</p>`;
    try {
      const r = await fetch(API + '/alerts');
      renderAlerts(r.ok ? (await r.json()).alerts || [] : []);
      await fetch(API + '/alerts/seen', { method: 'POST' });  // mark read on open
      els.alertsBadge.classList.add('hidden');
    } catch { renderAlerts([]); }
    loadRules();
  }
  function closeAlerts() { closeDialog(); }

  // ── user-defined alert rules (v6 §3) ──────────────────────────────────────────────────────
  const ruleForm = $('#rule-form');
  // Stocks only. The monitor evaluates a rule against `market_scan`, which holds no funds, so a
  // fund picked here would be a rule that silently never fires.
  const rulePicker = attachSymbolPicker($('#rule-symbol'),
                                        { caption: '#rule-symbol-picked', kinds: 'stock' });
  const RULE_LABELS = {
    price_cross: 'Price', rsi_threshold: 'RSI', volume_anomaly: 'Volume',
    value_screen_change: 'Value screen', portfolio_concentration: 'Concentration',
  };

  // A rule as a short human sentence, mirroring what the monitor will actually check.
  function ruleSummary(r) {
    const c = r.condition || {};
    if (r.rule_type === 'price_cross') return `${r.symbol} price ${c.direction} ₹${c.level}`;
    if (r.rule_type === 'rsi_threshold') return `${r.symbol} RSI ${c.direction} ${c.level}`;
    if (r.rule_type === 'volume_anomaly') return `${r.symbol} volume ≥ ${c.ratio}× average`;
    if (r.rule_type === 'value_screen_change') return `${r.symbol} value-screen score changes`;
    if (r.rule_type === 'portfolio_concentration')
      return `Portfolio ${c.metric === 'hhi' ? 'HHI' : 'top holding'} ≥ ${c.level}`;
    return `${RULE_LABELS[r.rule_type] || r.rule_type}`;
  }

  function renderRules(list) {
    const box = $('#rules-list');
    if (!list.length) { box.innerHTML = ''; return; }
    box.innerHTML = list.map((r) => {
      const fired = r.status === 'triggered';
      return `<div class="flex items-center gap-2 px-3 py-2 rounded-lg bg-[#F7F8FA] dark:bg-[#12171E] border border-[#ECEEF1] dark:border-[#1C222B]">
        <span class="flex-1 text-xs ${fired ? 'text-ink-faint line-through' : 'text-ink dark:text-[#E6E9EE]'}">${esc(ruleSummary(r))}</span>
        ${fired ? `<button class="rule-rearm text-[11px] font-semibold text-brand hover:underline" data-id="${r.id}">re-arm</button>` : ''}
        <button class="rule-del shrink-0 w-6 h-6 grid place-items-center rounded-md text-ink-faint hover:text-down transition" data-id="${r.id}" aria-label="Delete rule"><i data-lucide="trash-2" class="w-3.5 h-3.5"></i></button>
      </div>`;
    }).join('');
    box.querySelectorAll('.rule-del').forEach((b) =>
      (b.onclick = async () => { await delRule(b.dataset.id); }));
    box.querySelectorAll('.rule-rearm').forEach((b) =>
      (b.onclick = async () => {
        try { await fetch(`${API}/alert-rules/${b.dataset.id}/reactivate`, { method: 'POST' }); } catch {}
        loadRules();
      }));
    refreshIcons();
  }

  async function loadRules() {
    if (!auth.logged_in) { renderRules([]); return; }
    try {
      const r = await fetch(API + '/alert-rules');
      renderRules(r.ok ? (await r.json()).rules || [] : []);
    } catch { renderRules([]); }
  }

  async function delRule(id) {
    try { await fetch(`${API}/alert-rules/${id}`, { method: 'DELETE' }); } catch {}
    loadRules();
  }

  // Show only the inputs a given rule type actually uses, and hint what it does.
  function syncRuleForm() {
    const t = $('#rule-type').value;
    const isPortfolio = t === 'portfolio_concentration';
    const usesDirection = t === 'price_cross' || t === 'rsi_threshold';
    const usesLevel = t !== 'value_screen_change';
    $('#rule-symbol').classList.toggle('hidden', isPortfolio);
    if (isPortfolio) rulePicker.clear();     // a hidden box must not leave its caption behind
    $('#rule-direction').classList.toggle('hidden', !usesDirection);
    $('#rule-metric').classList.toggle('hidden', !isPortfolio);
    $('#rule-level').classList.toggle('hidden', !usesLevel);
    const hints = {
      price_cross: 'Notifies once when the last cached close is above/below your level.',
      rsi_threshold: 'RSI(14). e.g. above 70 (overbought) or below 30 (oversold).',
      volume_anomaly: 'Fires when a day’s volume is at least N× its 20-day average.',
      value_screen_change: 'Fires when the Graham defensive pass count changes for this stock.',
      portfolio_concentration: 'Fires when your whole-book concentration reaches your level.',
    };
    $('#rule-hint').textContent = hints[t] || '';
  }
  $('#rule-type').addEventListener('change', syncRuleForm);
  syncRuleForm();

  ruleForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const t = $('#rule-type').value;
    const err = $('#rule-error');
    err.classList.add('hidden');
    const condition = {};
    let symbol = null;
    if (t === 'portfolio_concentration') {
      condition.metric = $('#rule-metric').value;
      condition.level = parseFloat($('#rule-level').value);
    } else {
      symbol = $('#rule-symbol').value.trim();
      if (t === 'value_screen_change') {
        // no condition fields
      } else if (t === 'volume_anomaly') {
        condition.ratio = parseFloat($('#rule-level').value);
      } else {
        condition.direction = $('#rule-direction').value;
        condition.level = parseFloat($('#rule-level').value);
      }
    }
    try {
      const r = await fetch(API + '/alert-rules', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rule_type: t, condition, symbol }),
      });
      if (!r.ok) {
        const d = await r.json().catch(() => ({}));
        err.textContent = d.detail || 'Could not create that rule.';
        err.classList.remove('hidden');
        return;
      }
      ruleForm.reset();
      rulePicker.clear();
      syncRuleForm();
      loadRules();
    } catch {
      err.textContent = 'Could not reach the server.';
      err.classList.remove('hidden');
    }
  });

  els.alertsBtn.addEventListener('click', () => openAlerts());
  $('#alerts-close').onclick = closeAlerts;

  // ---------------------------------------------------------------- ticker
  // There is deliberately NO fallback data here. This used to fall back to a hardcoded
  // { NIFTY 50: 24,891.40, +0.42% } — real-looking index values, styled identically to live ones,
  // shown whenever /ticker failed or yfinance returned nothing. A user cannot tell a placeholder
  // from a quote, and the entire premise of this product is that every number on screen is real
  // and independently checkable. When we don't have the data, we say so.
  let tickerItems = [];
  const isMobile = () => window.matchMedia('(max-width: 767px)').matches;

  function tickerItemHTML(d) {
    const cls = d.up ? 'text-up bg-up-soft dark:bg-[#122619]' : 'text-down bg-down-soft dark:bg-[#2A1615]';
    const sign = d.up ? '+' : '';
    return `<div class="flex items-center gap-2 shrink-0">
        <span class="text-[11px] font-semibold tracking-[0.05em] text-ink-muted">${d.name}</span>
        <span class="font-mono text-[13px] font-semibold">${d.value}</span>
        <span class="font-mono text-[11px] font-semibold px-1.5 py-0.5 rounded-md ${cls}">${sign}${d.pct.toFixed(2)}%</span>
      </div>`;
  }

  function renderTicker(items) {
    tickerItems = items || [];
    if (!tickerItems.length) {
      els.ticker.innerHTML =
        `<span class="text-[11px] font-medium text-ink-faint">Live index data unavailable</span>`;
      return;
    }
    const row = tickerItems.map(tickerItemHTML).join('');
    if (isMobile()) {
      // Seamless marquee: duplicate the row so translateX(-50%) loops cleanly.
      els.ticker.innerHTML =
        `<div class="flex items-center gap-6 w-max animate-marquee pr-6">${row}${row}</div>`;
    } else {
      els.ticker.innerHTML = `<div class="flex items-center gap-8 w-max">${row}</div>`;
    }
  }
  // Re-render when crossing the mobile/desktop breakpoint (marquee on/off).
  window.matchMedia('(max-width: 767px)').addEventListener('change', () => {
    if (tickerItems.length) renderTicker(tickerItems);
    syncPlaceholder();
  });

  // ---------------------------------------------------------------- wiring
  // Auto-grow the composer textarea up to its max-height, then scroll.
  // Grow the composer to fit its content, up to a cap (BUGS L15).
  //
  // Two things this has to get right, both of which it used to get wrong:
  //
  // 1. `box-sizing: border-box` (Tailwind sets it globally) means `height` INCLUDES the border,
  //    while `scrollHeight` does not. `height = scrollHeight` therefore left the content box 2px
  //    shorter than its own content — on every line count, forever — and `overflow-y: auto` duly
  //    painted a scrollbar on a single line of text that could only ever scroll by 2px.
  // 2. `overflow-y` must be conditional. Even with the arithmetic right, sub-pixel line-height
  //    rounding can leave a fraction of a pixel of overflow at some zoom levels, and a scrollbar
  //    on a box with nothing to scroll is never correct. It only appears at the cap, where it is
  //    the honest thing to show.
  const COMPOSER_MAX_PX = 180;

  function autoGrow() {
    const el = els.input;
    el.style.height = 'auto';                 // release the previous height before measuring
    const cs = getComputedStyle(el);
    const border = (parseFloat(cs.borderTopWidth) || 0) + (parseFloat(cs.borderBottomWidth) || 0);
    const needed = el.scrollHeight + border;  // scrollHeight excludes the border; height includes it
    el.style.height = Math.min(needed, COMPOSER_MAX_PX) + 'px';
    el.style.overflowY = needed > COMPOSER_MAX_PX ? 'auto' : 'hidden';
  }

  function resetComposer() {
    els.input.value = '';
    autoGrow();          // one place decides how tall the composer is
  }

  // The full prompt wraps to two lines inside a one-line box at ~390px, so the second line is
  // clipped. A placeholder is a hint, not content — the short form says the same thing.
  const PLACEHOLDER_WIDE = 'Ask about a stock, index or your portfolio…';
  const PLACEHOLDER_NARROW = 'Ask about a stock or fund…';
  function syncPlaceholder() {
    els.input.placeholder = isMobile() ? PLACEHOLDER_NARROW : PLACEHOLDER_WIDE;
  }
  // -------------------------------------------------- question recall (Up / PageUp)
  // Walks `sentQuestions` newest-first, readline-style. Down walks forward and restores the draft
  // you were typing when you started; Escape abandons the walk and gives the draft straight back.
  function setComposer(text) {
    els.input.value = text;
    autoGrow();
    // Caret at the end, so the recalled question is immediately editable rather than needing a
    // click first.
    els.input.setSelectionRange(text.length, text.length);
  }

  function exitRecall() { recallIdx = null; recallDraft = ''; }

  function recall(step) {
    if (!sentQuestions.length) return false;
    if (recallIdx === null) {
      if (step > 0) return false;              // Down does nothing until a walk has started
      recallDraft = els.input.value;
      recallIdx = sentQuestions.length - 1;
    } else {
      const next = recallIdx + (step < 0 ? -1 : 1);
      if (next < 0) return true;               // already at the oldest — stay put, don't wrap
      if (next >= sentQuestions.length) {       // walked back past the newest → your draft returns
        exitRecall();
        setComposer(recallDraft);
        return true;
      }
      recallIdx = next;
    }
    setComposer(sentQuestions[recallIdx]);
    return true;
  }

  // Up only takes over when there is nothing to navigate WITHIN — an empty box, or a walk already
  // in progress. Otherwise Up must keep moving the caret between the lines of a real draft.
  const upCanRecall = () => els.input.value === '' || recallIdx !== null;

  els.input.addEventListener('keydown', (e) => {
    if (busy) return;
    if ((e.key === 'ArrowUp' && upCanRecall()) || e.key === 'PageUp') {
      if (recall(-1)) e.preventDefault();
    } else if ((e.key === 'ArrowDown' && recallIdx !== null) || e.key === 'PageDown') {
      if (recall(1)) e.preventDefault();
    } else if (e.key === 'Escape' && recallIdx !== null) {
      const draft = recallDraft;
      exitRecall();
      setComposer(draft);
      e.preventDefault();
      e.stopPropagation();      // must not also stop a request or close a dialog
    }
  });

  // Typing over a recalled question makes it your own draft — the walk is over. (Setting .value
  // programmatically does not fire `input`, so recall itself can't trip this.)
  els.input.addEventListener('input', () => { if (recallIdx !== null) exitRecall(); });

  els.input.addEventListener('input', autoGrow);
  // Enter sends; Shift+Enter inserts a newline. Ignore while a request is in flight — the
  // composer stays typable so the next question can be drafted, but Enter must not queue a turn.
  els.input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (busy) return;
      const t = els.input.value;
      resetComposer();
      ask(t);
    }
  });
  els.form.addEventListener('submit', (e) => {
    e.preventDefault();
    if (busy) { stopAsk(); return; }      // the send button is the stop button while busy
    const t = els.input.value;
    resetComposer();
    ask(t);
  });
  $('#new-chat').addEventListener('click', newChat);

  // init
  syncPlaceholder();       // the long prompt clips at mobile widths
  autoGrow();              // size the composer from the start, so the first keystroke can't resize it
  refreshIcons();          // static icons: brand, new-chat, send, theme toggle, modal close
  (async () => {
    try {
      const r = await fetch(API + '/ticker');
      const j = r.ok ? await r.json() : {};
      renderTicker(j.items || []);       // no data -> "unavailable", never invented numbers
    } catch { renderTicker([]); }
  })();
  fetchAuth();
  handleLoginStatus();
})();
