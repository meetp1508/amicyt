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
  };

  let auth = { logged_in: false, configured: false, user: null };
  let conversationId = null;   // active saved conversation (null = new/unsaved/anonymous)
  let history = [];            // multi-turn memory sent to the backend
  let busy = false;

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
    document.querySelectorAll('.theme-btn').forEach((b) =>
      b.classList.toggle('active', b.dataset.theme === theme));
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
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !els.backdrop.classList.contains('hidden')) closeDrawer();
  });

  // ---------------------------------------------------------------- thread render
  const EMPTY_HTML =
    `<div id="empty-state" class="text-center pt-[14vh] pb-[6vh]">
       <div class="w-12 h-12 mx-auto mb-4 rounded-2xl grid place-items-center bg-brand-soft dark:bg-[#16233B]"><i data-lucide="trending-up" class="w-6 h-6 text-brand dark:text-[#7ea6ff]"></i></div>
       <h2 class="text-2xl font-bold tracking-tight">How can I help with the markets today?</h2>
       <p class="text-ink-muted mt-1.5">Ask about any NSE-listed stock, an index, valuation or the outlook.</p>
     </div>`;

  function showEmpty() { els.thread.innerHTML = EMPTY_HTML; refreshIcons(); }
  function clearEmpty() { const e = $('#empty-state'); if (e) e.remove(); }
  function scrollDown() { els.messages.scrollTo({ top: els.messages.scrollHeight, behavior: 'smooth' }); }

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

  function addUser(text) {
    clearEmpty();
    hideChips();  // chat started → starter chips disappear
    const row = document.createElement('div');
    row.className = 'flex justify-end mb-4 animate-fade-up';
    row.innerHTML =
      `<div class="max-w-[78%] px-4 py-2.5 rounded-2xl rounded-tr-md bg-brand text-white text-[15px] leading-relaxed shadow-soft">${esc(text)}</div>`;
    els.thread.appendChild(row);
    scrollDown();
  }

  function addAssistantShell() {
    const row = document.createElement('div');
    row.className = 'flex justify-start mb-5 animate-fade-up';
    row.innerHTML =
      `<div class="max-w-[92%] w-fit px-[18px] py-3.5 rounded-2xl rounded-tl-md bg-white dark:bg-[#161B22] border border-[#E6E8EB] dark:border-[#262D37] shadow-card text-[15px] leading-relaxed prose-msg">
         <div class="msg-steps hidden"></div>
         <div class="msg-body"><span class="typing inline-flex gap-1 text-ink-faint text-xl leading-none"><span>•</span><span>•</span><span>•</span></span></div>
         <div class="msg-meta hidden mt-2.5 flex items-center gap-2"></div>
       </div>`;
    els.thread.appendChild(row);
    scrollDown();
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
    scrollDown();
  }

  // "Show your work" (master-plan-v6 §1): the raw tool payloads this answer was checked against.
  // verify.py already re-audits every number in the answer against exactly these; rendering them
  // lets the reader do the same check by hand instead of taking our word for it.
  //
  // Collapsed by default and escaped, never markdown-rendered: these payloads carry third-party
  // text (news headlines, company names) and must not be able to inject markup into the page.
  function evidenceBlock(evidence) {
    if (!evidence || !evidence.length) return null;
    const box = document.createElement('details');
    box.className = 'mt-3 text-[13px] border-t border-[#ECEEF1] dark:border-[#1C222B] pt-2.5';
    const items = evidence.map((e) => {
      const sym = e.args && (e.args.symbol || (e.args.symbols || []).join(', '));
      const head = (TOOL_LABELS[e.tool] || e.tool) + (sym ? ` · ${sym}` : '');
      let json = '';
      try { json = JSON.stringify(e.result, null, 2); } catch { json = String(e.result); }
      return `<div class="mt-2">
        <div class="font-medium text-ink-muted">${esc(head)}</div>
        <pre class="mt-1 max-h-64 overflow-auto scroll-thin rounded-lg bg-[#F7F8FA] dark:bg-[#0B0E12] border border-[#ECEEF1] dark:border-[#1C222B] p-2.5 text-[11.5px] leading-relaxed font-mono whitespace-pre">${esc(json)}</pre>
      </div>`;
    }).join('');
    box.innerHTML =
      `<summary class="cursor-pointer text-xs text-ink-faint hover:text-brand transition-colors select-none">Show the data behind this answer (${evidence.length})</summary>
       <div class="mt-1">${items}</div>`;
    return box;
  }

  function fillAssistant(row, { answer, tools_called, plan, interaction_id, feedback_token, feedback, evidence }) {
    const steps = $('.msg-steps', row);
    if (steps) steps.remove();   // the checklist is ephemeral — the answer replaces it
    const body = $('.msg-body', row);
    body.innerHTML = renderMd(answer);
    const work = evidenceBlock(evidence);
    if (work) body.after(work);
    const meta = $('.msg-meta', row);
    meta.classList.remove('hidden');
    meta.classList.add('flex');
    meta.innerHTML = '';
    // Copy (always available) — copies the raw answer text.
    const copyBtn = document.createElement('button');
    copyBtn.className = 'w-7 h-7 grid place-items-center rounded-lg text-ink-faint hover:text-brand hover:bg-brand-soft dark:hover:bg-[#16233B] transition-colors';
    copyBtn.title = 'Copy';
    copyBtn.setAttribute('aria-label', 'Copy answer');
    copyBtn.innerHTML = '<i data-lucide="copy" class="w-4 h-4"></i>';
    copyBtn.onclick = async () => {
      try { await navigator.clipboard.writeText(answer || ''); } catch {}
      copyBtn.innerHTML = '<i data-lucide="check" class="w-4 h-4"></i>';
      refreshIcons();
      setTimeout(() => { copyBtn.innerHTML = '<i data-lucide="copy" class="w-4 h-4"></i>'; refreshIcons(); }, 1400);
    };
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
    refreshIcons();
    scrollDown();
  }

  async function sendFeedback(id, token, value, meta, icon) {
    try {
      await fetch(API + '/feedback', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ interaction_id: id, feedback: value, token }),
      });
    } catch {}
    meta.innerHTML = `<span class="flex items-center gap-1.5 text-xs text-ink-faint"><i data-lucide="${icon}" class="w-3.5 h-3.5"></i> Thanks for the feedback</span>`;
    refreshIcons();
  }

  // ---------------------------------------------------------------- send flow
  // POST /ask/stream and read the SSE frames off the response body (EventSource can't POST).
  // Progress frames drive the checklist; the terminal `done` frame is returned and rendered.
  async function streamAsk(payload, shell) {
    const res = await fetch(API + '/ask/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify(payload),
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

  async function ask(text) {
    if (busy || !text.trim()) return;
    busy = true; setBusy(true);
    addUser(text);
    history.push({ role: 'user', content: text });
    const shell = addAssistantShell();
    const payload = {
      message: text,
      history: history.slice(0, -1),
      conversation_id: conversationId,
      session_id: sessionId,
    };
    try {
      let data;
      try {
        data = await streamAsk(payload, shell);
      } catch (streamErr) {
        // Older backend, a proxy that buffers SSE, or no ReadableStream → one-shot JSON.
        // Only fall back if the stream never started: once progress has been rendered the
        // model is already running server-side, and retrying /ask would re-answer (and
        // re-persist) the same turn. A mid-stream failure surfaces as an error bubble.
        if ($('.step-row', shell)) throw streamErr;
        const res = await fetch(API + '/ask', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        data = await res.json();
      }
      fillAssistant(shell, data);
      history.push({ role: 'assistant', content: data.answer });
      if (data.conversation_id) {
        const isNew = !conversationId;
        conversationId = data.conversation_id;
        if (isNew) loadRecent();            // new saved chat → refresh sidebar
      }
    } catch (e) {
      // Drop the user turn we optimistically pushed above: it never got an answer, and leaving it
      // in would send two consecutive user turns on the next request.
      history.pop();
      fillAssistant(shell, {
        answer: '⚠️ Something went wrong reaching the analyst service. ' +
          'Is the backend running? (`' + esc(String(e.message || e)) + '`)',
        tools_called: [], interaction_id: null,
      });
    } finally {
      busy = false; setBusy(false);
      els.input.focus();
    }
  }

  function setBusy(on) {
    els.send.disabled = on;
    els.input.disabled = on;
    els.chips.querySelectorAll('.chip').forEach((c) => (c.disabled = on));
  }

  // ---------------------------------------------------------------- conversations
  function newChat() {
    closeDrawer();
    conversationId = null;
    history = [];
    showEmpty();
    showChips();
    loadSuggestions();   // refresh — may reflect newly-mentioned stocks
    markActiveRecent();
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

  async function loadConversation(id) {
    if (busy) return;
    closeDrawer();
    try {
      const r = await fetch(API + '/conversations/' + id);
      if (!r.ok) throw 0;
      const msgs = (await r.json()).messages || [];
      conversationId = id;
      history = msgs.map((m) => ({ role: m.role, content: m.content }));
      els.thread.innerHTML = '';
      if (!msgs.length) { showEmpty(); showChips(); loadSuggestions(); }
      else { hideChips(); }
      msgs.forEach((m) => {
        if (m.role === 'user') { addUser(m.content); }
        else {
          const shell = addAssistantShell();
          fillAssistant(shell, {
            answer: m.content, tools_called: m.tools_called || [],
            interaction_id: m.interaction_id, feedback_token: m.feedback_token,
            feedback: null,
          });
        }
      });
      markActiveRecent();
    } catch {}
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

  function openLogin(mode = 'login') {
    signupMode = mode === 'signup';
    applyMode();
    modal.root.classList.remove('hidden');
    setTimeout(() => modal.email.focus(), 50);
  }
  function closeLogin() { modal.root.classList.add('hidden'); modal.form.reset(); }

  modal.toggle.onclick = () => { signupMode = !signupMode; applyMode(); modal.email.focus(); };
  $('#login-close').onclick = closeLogin;
  $('#login-backdrop').onclick = closeLogin;
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !modal.root.classList.contains('hidden')) closeLogin();
  });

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
    if (!history.length) loadSuggestions();  // personalization changes with sign-in/out
  }

  // ---------------------------------------------------------------- portfolio (memory)
  const pf = {
    root: $('#portfolio-modal'), list: $('#holdings-list'),
    holdingForm: $('#holding-form'), sym: $('#h-symbol'), qty: $('#h-qty'), price: $('#h-price'),
    thesis: $('#h-thesis'), submitBtn: $('#h-submit'), cancelBtn: $('#h-cancel'),
    ctxForm: $('#context-form'), risk: $('#c-risk'), horizon: $('#c-horizon'), goal: $('#c-goal'),
    saved: $('#portfolio-saved'),
    editing: null,   // symbol currently being edited, or null when adding a new holding
  };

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
      const thesis = (h.thesis || '').trim();
      const thesisRow = thesis
        ? `<div class="text-xs text-ink-muted mt-1 italic truncate">“${esc(thesis)}”</div>` : '';
      return `<div class="px-3 py-2 rounded-lg bg-[#F7F8FA] dark:bg-[#12171E] border border-[#ECEEF1] dark:border-[#1C222B]">
          <div class="flex items-center justify-between gap-2">
            <button class="pf-edit min-w-0 truncate text-left" data-i="${i}" title="Edit"><span class="font-semibold text-sm">${esc(h.symbol)}</span>${meta}</button>
            <button class="pf-del shrink-0 w-7 h-7 grid place-items-center rounded-md text-ink-faint hover:text-down hover:bg-down-soft dark:hover:bg-[#2A1615] transition" data-symbol="${esc(h.symbol)}" aria-label="Remove ${esc(h.symbol)}"><i data-lucide="trash-2" class="w-4 h-4"></i></button>
          </div>${thesisRow}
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
  }

  // Prefill the form from an existing holding so re-submitting upserts (edits) it. The symbol is
  // locked while editing — the upsert keys on it, so letting it change would spawn a duplicate
  // row instead of editing the one they clicked.
  function editHolding(h) {
    pf.editing = h.symbol;
    pf.sym.value = h.symbol || '';
    pf.qty.value = h.quantity != null ? h.quantity : '';
    pf.price.value = h.avg_buy_price != null ? h.avg_buy_price : '';
    pf.thesis.value = h.thesis || '';
    pf.sym.readOnly = true;
    pf.sym.classList.add('opacity-60', 'cursor-not-allowed');
    pf.submitBtn.textContent = 'Save';
    pf.cancelBtn.classList.remove('hidden');
    pf.qty.focus();
  }

  // POST the holding currently typed in the form (add or edit). Returns true if it sent one,
  // false if the symbol field was empty (nothing to save). Shared by the Add button and the
  // bottom Save button, so a holding typed but never "Add"-ed isn't silently lost on Save.
  async function submitHolding() {
    const symbol = pf.sym.value.trim();
    if (!symbol) return false;
    const body = {
      symbol,
      quantity: pf.qty.value ? +pf.qty.value : null,
      avg_buy_price: pf.price.value ? +pf.price.value : null,
      thesis: pf.thesis.value.trim(),   // WYSIWYG: "" clears the thesis, text sets it
    };
    try {
      await fetch(API + '/portfolio', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    } catch {}
    resetHoldingForm();
    return true;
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

  function openPortfolio() {
    pf.root.classList.remove('hidden');
    pf.saved.classList.add('hidden');
    resetHoldingForm();
    loadPortfolio();
  }
  function closePortfolio() { pf.root.classList.add('hidden'); }

  async function removeHolding(symbol) {
    try { await fetch(API + '/portfolio/' + encodeURIComponent(symbol), { method: 'DELETE' }); } catch {}
    loadPortfolio();
  }

  pf.cancelBtn.addEventListener('click', () => resetHoldingForm());

  pf.holdingForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (await submitHolding()) { pf.sym.focus(); loadPortfolio(); }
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

  els.portfolioNav.addEventListener('click', () => { openPortfolio(); if (isMobile()) closeDrawer(); });
  $('#portfolio-close').onclick = closePortfolio;
  $('#portfolio-backdrop').onclick = closePortfolio;
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !pf.root.classList.contains('hidden')) closePortfolio();
  });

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
      (b.onclick = () => { askAbout(b.dataset.sym); closeOpp(); if (isMobile()) closeDrawer(); }));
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
  function openOpp() { opp.root.classList.remove('hidden'); syncOppToggles(); loadScan(); }
  function closeOpp() { opp.root.classList.add('hidden'); }

  opp.root.querySelectorAll('.opp-dir').forEach((b) =>
    (b.onclick = () => { opp.dir = b.dataset.dir; syncOppToggles(); loadScan(); }));
  opp.root.querySelectorAll('.opp-hz').forEach((b) =>
    (b.onclick = () => { opp.hz = b.dataset.hz; syncOppToggles(); loadScan(); }));
  els.oppNav.addEventListener('click', () => { openOpp(); if (isMobile()) closeDrawer(); });
  $('#opportunities-close').onclick = closeOpp;
  $('#opportunities-backdrop').onclick = closeOpp;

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
      (b.onclick = () => { askAbout(b.dataset.sym); closeAlerts(); }));
  }

  async function openAlerts() {
    al.root.classList.remove('hidden');
    al.list.innerHTML = `<p class="text-sm text-ink-faint">Loading…</p>`;
    try {
      const r = await fetch(API + '/alerts');
      renderAlerts(r.ok ? (await r.json()).alerts || [] : []);
      await fetch(API + '/alerts/seen', { method: 'POST' });  // mark read on open
      els.alertsBadge.classList.add('hidden');
    } catch { renderAlerts([]); }
    loadRules();
  }
  function closeAlerts() { al.root.classList.add('hidden'); }

  // ── user-defined alert rules (v6 §3) ──────────────────────────────────────────────────────
  const ruleForm = $('#rule-form');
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
      syncRuleForm();
      loadRules();
    } catch {
      err.textContent = 'Could not reach the server.';
      err.classList.remove('hidden');
    }
  });

  els.alertsBtn.addEventListener('click', openAlerts);
  $('#alerts-close').onclick = closeAlerts;
  $('#alerts-backdrop').onclick = closeAlerts;
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!opp.root.classList.contains('hidden')) closeOpp();
    if (!al.root.classList.contains('hidden')) closeAlerts();
  });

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
  });

  // ---------------------------------------------------------------- wiring
  // Auto-grow the composer textarea up to its max-height, then scroll.
  function autoGrow() {
    els.input.style.height = 'auto';
    els.input.style.height = Math.min(els.input.scrollHeight, 180) + 'px';
  }
  function resetComposer() {
    els.input.value = '';
    els.input.style.height = 'auto';
  }
  els.input.addEventListener('input', autoGrow);
  // Enter sends; Shift+Enter inserts a newline. Ignore while a request is in flight.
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
    const t = els.input.value;
    resetComposer();
    ask(t);
  });
  $('#new-chat').addEventListener('click', newChat);

  // init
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
