// The workspace page: the sidebar is redrawn from /api/workspace every 5 s; the terminal frame is only replaced when the
// selected tmux window changes. Text from sessions goes in through textContent only.
(function () {
  'use strict';
  var POLL = 5000, SHOWN = 5;
  var $ = function (id) { return document.getElementById(id); };
  var root = document.documentElement;
  var OTHERS = document.body.dataset.others === '1';  // Gemini and Local sessions (the optional others.py) are here
  var KONSOLE = document.body.dataset.konsole === '1';  // the laptop's cs:// handler (laptop/, optional) is here
  var data = null;          // last /api/workspace
  var detail = null;        // last /api/workspace/<id> for the selection
  var sel = {};             // {s: session id} or {w: window}
  var frame = null, frameWindow = null, frameSession = null, offline = false, opened = {}, full = {}, drawn = '', bodyKey = '', turn = 0;

  // whole addresses: Firefox refuses a relative fetch when the page was opened as http://user:password@host
  function call(path, options) { return fetch(location.origin + path, options); }
  function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } }
  try { opened = JSON.parse(store('ws-open')) || {}; } catch (e) { opened = {}; }

  function el(tag, props, kids) {
    var n = document.createElement(tag);
    Object.keys(props || {}).forEach(function (k) {
      if (k === 'text') n.textContent = props[k];
      else if (k === 'on') Object.keys(props.on).forEach(function (e) { n.addEventListener(e, props.on[e]); });
      else if (props[k] !== null && props[k] !== undefined && props[k] !== false) n.setAttribute(k, props[k] === true ? '' : props[k]);
    });
    (kids || []).forEach(function (k) { if (k) n.append(k); });
    return n;
  }
  function chevron() {
    var t = document.createElement('template');
    t.innerHTML = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="m7 4 6 6-6 6"/></svg>';
    return t.content.firstChild;
  }
  function say(text) { $('say').textContent = text || ''; $('say').title = text || ''; }
  function age(ms) {
    if (!ms) return '';
    var m = Math.max(0, (Date.now() - ms) / 60000);
    return m < 1 ? 'now' : m < 60 ? Math.floor(m) + 'm' : m < 1440 ? Math.floor(m / 60) + 'h' : Math.floor(m / 1440) + 'd';
  }
  function stamp(iso) { var d = new Date(iso); return isNaN(d) ? '' : d.toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }); }
  function compact(n) { return n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1000 ? (n / 1000).toFixed(1) + 'K' : String(n || 0); }
  var SHORT = { needs: 'needs you', starting: 'starting', busy: 'working', shell: 'in shell', idle: 'ready' };
  // Gemini and local sessions (providers.py): the board knows only that their window is open. No prompt box, no side panel.
  var LABEL = { gemini: 'Gemini', local: 'Local model' };
  function otherKind(win) { var m = /^(gemini|local)--./.exec(win || ''); return m ? m[1] : null; }
  function isBot(i) { return !!i && i.provider === 'bot'; }  // a bot task (the optional bot_runs.py): a log, never a window
  function address(i) { return i.provider && !isBot(i) && i.state !== 'ended' ? { w: i.window } : { s: i.id }; }  // an ended Gemini/Local row has no window: it is picked by its id
  function endedOther(i) { return !!i && !!i.provider && !isBot(i) && i.state === 'ended'; }
  function word(i) { if (isBot(i)) return i.word; return LABEL[i.provider] || SHORT[i.state] || age(i.last_active); }

  function items() { return data ? data.projects.reduce(function (a, p) { return a.concat(p.sessions); }, []) : []; }
  function byId(id) { return items().filter(function (i) { return i.id === id; })[0]; }
  function byWindow(w) { return items().filter(function (i) { return i.window === w && i.state !== 'ended'; })[0]; }
  function current() { return sel.s ? byId(sel.s) : sel.w ? byWindow(sel.w) : null; }

  // ---- addresses ----
  function href(s) { return s.s ? '/?s=' + encodeURIComponent(s.s) : s.w ? '/?w=' + encodeURIComponent(s.w) : '/'; }
  function fromAddress() { var p = new URLSearchParams(location.search); sel = p.get('s') ? { s: p.get('s') } : p.get('w') ? { w: p.get('w') } : {}; }
  function select(next, how) {
    var changed = next.s !== sel.s || next.w !== sel.w;
    sel = next;
    if (how === 'replace') history.replaceState(null, '', href(sel)); else if (changed) history.pushState(null, '', href(sel));
    if (changed && how !== 'replace') { detail = null; say(''); }
    root.classList.remove('drawer');
    draw();
    load();
    if (how === 'click') focusInput();
  }
  // ttyd focuses itself whenever it connects. `held` is what the person was last using outside the terminal; until they
  // click or Tab into the terminal, focus goes back there, so typing meant for the prompt box cannot reach a shell.
  var held = null;
  document.addEventListener('focusin', function (e) { if (e.target !== frame) held = e.target; });
  document.addEventListener('keydown', function (e) { if (e.key === 'Tab') held = null; }, true);
  // A side panel frame fires no focusin here, but the window that loses the focus to it fires blur. From then on the frame
  // counts as what the person is using. The exception: a previewed page that takes the focus as it loads (a dev server
  // reloading it on save) while the pointer is elsewhere gives it back. Only for pages on the board's own host: Chrome does
  // not tell this page that the pointer is over a frame from another site or a scriptless one, and a click there must
  // never end up in the shell. When in doubt the frame keeps the focus.
  var tabbed = 0, loaded = 0, returns = 0, arrived = null;
  document.addEventListener('keydown', function (e) { if (e.key === 'Tab') tabbed = Date.now(); }, true);
  function canTake(f) {
    return f.sandbox.contains('allow-scripts') && new URL(f.src).hostname === location.hostname && !f.matches(':hover') &&
      Date.now() - tabbed > 500 && !window.matchMedia('(hover:none)').matches;
  }
  function frameFocus(fromTerminal) {
    setTimeout(function () {
      var a = document.activeElement;
      if (!a || a === frame || a === held || a.tagName !== 'IFRAME') return;
      arrived = canTake(a) ? { frame: a, at: Date.now(), terminal: fromTerminal, held: held } : null;
      held = a;
      if (Date.now() - loaded < 2000) giveBack();
    });
  }
  function giveBack() {
    var was = arrived;
    arrived = null;
    if (!was || document.activeElement !== was.frame || ++returns > 3) return;  // a page that insists wins
    if (was.terminal) focusTerminal();
    else if (was.held && was.held.isConnected && was.held.offsetParent) was.held.focus({ preventScroll: true });
    else { held = null; was.frame.blur(); }
  }
  document.addEventListener('load', function (e) {
    if (e.target.tagName !== 'IFRAME' || e.target === frame || !e.target.sandbox.contains('allow-scripts')) return;
    loaded = Date.now(); returns = 0;
    if (arrived && arrived.frame === e.target && loaded - arrived.at < 2000) giveBack();
  }, true);
  window.addEventListener('blur', function () { frameFocus(false); });
  function guardFocus(f) {
    f.contentWindow.addEventListener('blur', function () { frameFocus(true); });
    f.contentDocument.addEventListener('pointerdown', function () { held = null; }, true);
    f.contentDocument.addEventListener('focusin', function () { if (held && held.isConnected && held.offsetParent) held.focus({ preventScroll: true }); }, true);
  }
  function dropped() {  // ttyd's own notice, drawn over the terminal once it has given up
    try { return /Reconnecting|to Reconnect/.test(frame.contentDocument.querySelector('.xterm').textContent); } catch (e) { return false; }
  }
  function focusTerminal() {
    held = null;
    if (!frame) return;
    try { if (frame.contentWindow.term) frame.contentWindow.term.focus(); } catch (e) { /* still loading; ttyd focuses itself */ }
  }

  function focusInput() {  // where typing goes: the box when it is there, else the terminal; not the box on a phone, where it would open the keyboard
    if (!box.hidden && !narrow()) prompt.focus(); else focusTerminal();
  }

  // ---- one input ----
  // While the prompt box is in use, Claude's own empty input line and the rows under it are hidden. The whole terminal
  // comes back for questions, menus, text typed in the terminal, and when the box is put away.
  // seen: the screen could be read, so `found` being empty means Claude's input line is not there (a menu, typed text).
  // known: windows where it has been found at all; if a Claude Code update draws it differently, sending still works
  var found = null, missing = 0, used = {}, seen = false, known = {};  // used: context % by window, kept while a question covers the status line
  function trim() {
    if (!frame) { found = null; seen = false; $('body').classList.remove('one'); return drawFoot(); }
    var term = null, hit = null;
    seen = false;
    try { term = frame.contentWindow.term; if (term && !dropped()) { hit = window.inputLine.find(window.inputLine.screen(term)); seen = true; } } catch (e) { term = null; }
    if (hit) { used[frameWindow] = hit.ctx; known[frameWindow] = true; }
    if (box.hidden || !term) missing = 0;
    else if (!hit && found) {  // a half-drawn screen, or our own prompt passing through
      if (!missing) missing = Date.now();
      if (sending || Date.now() - missing < 400) return;
    } else missing = 0;
    found = box.hidden ? null : hit;
    $('body').classList.toggle('one', !!found);
    if (found) {
      var rows = frame.contentDocument.querySelector('.xterm-screen').getBoundingClientRect();
      var cut = Math.round(rows.top + found.top * rows.height / term.rows), space = $('body').clientHeight;
      var up = Math.max(0, cut - space);  // only up: a short conversation stays at the top
      frame.style.transform = 'translateY(' + -up + 'px)';
      frame.style.clipPath = 'inset(0 0 ' + Math.max(0, frame.getBoundingClientRect().height - cut) + 'px 0)';
    } else frame.style.transform = frame.style.clipPath = '';
    drawFoot();
  }
  function drawFoot() {
    var i = current(), u = detail && i && detail.id === i.id && detail.usage, size = u && u.ctx ? compact(u.ctx) : '', pct = frame && used[frameWindow];
    var ctx = pct ? pct + '%' + (size && !narrow() ? ' (' + size + ')' : '') : size;
    if ($('ctx').textContent !== ctx) { $('ctx').textContent = ctx; $('ctx').parentNode.hidden = !ctx; }
    if ($('mode').textContent !== (found ? found.mode : '')) $('mode').textContent = found ? found.mode : '';
    if ($('alert').textContent !== (found ? found.alert : '')) $('alert').textContent = $('alert').title = found ? found.alert : '';
  }
  setInterval(function () { if (document.visibilityState === 'visible') trim(); }, 150);

  // ---- sidebar ----
  function itemLink(i, withProject) {
    var on = sel.s === i.id || (sel.w && sel.w === i.window);
    return el('li', {}, [el('a', {
      class: 'item ' + i.state, href: href(address(i)), 'data-k': (withProject ? 'n-' : 's-') + i.id, title: i.title + (i.word ? '\n' + i.word : ''),
      'aria-current': on ? 'page' : null,
      on: { click: function (e) { if (e.ctrlKey || e.metaKey || e.shiftKey || e.button) return; e.preventDefault(); select(address(i), 'click'); } }
    }, [el('span', { class: 'lamp ' + i.state, 'aria-hidden': 'true' }), el('span', { class: 't', text: i.title }),
        el('small', { text: withProject ? i.project : word(i) })])]);
  }
  function setOpen(key, on) { opened[key] = on; store('ws-open', JSON.stringify(opened)); drawSidebar(); }
  // Start a session in a project straight from the sidebar, from its row's right-click menu.
  function startIn(p, prov) {
    say('Starting ' + (LABEL[prov] || 'Claude') + ' in ' + p.label + '...');
    call('/api/start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ project: p.path, provider: prov }) })
      .then(function (r) { return r.json(); })
      .then(function (r) { if (r.error) throw new Error(r.error); say(''); root.classList.remove('drawer'); setOpen(p.key, true); select({ w: r.window }, 'click'); refresh(); })
      .catch(function (err) { say(err.message || 'The board is not answering.'); });
  }
  var menu = null;
  function closeMenu(back) { if (!menu) return; var m = menu; menu = null; m.remove(); if (back && back.isConnected) back.focus({ preventScroll: true }); }
  function projMenu(e, p, open) {
    e.preventDefault(); closeMenu();
    var from = e.currentTarget.querySelector('.proj'), at = e.clientX || e.clientY ? { x: e.clientX, y: e.clientY } : (function () { var b = from.getBoundingClientRect(); return { x: b.left + 24, y: b.bottom }; })();
    function entry(text, fn, why) {
      return el('button', { type: 'button', role: 'menuitem', text: text, disabled: !!why, title: why || null,
        on: { click: function () { closeMenu(); fn(); } } }, why ? [el('small', { text: why })] : []);
    }
    var kids = [];
    if (p.path) {
      kids.push(entry('New Claude session', function () { startIn(p, 'claude'); }));
      (OTHERS ? ['gemini', 'local'] : []).forEach(function (k) {
        var b = entry('New ' + LABEL[k] + ' session', function () { startIn(p, k); }, 'checking');
        b.dataset.prov = k; kids.push(b);
      });
      kids.push(entry('New session\u2026', function () { openStart(p.path); }));
      kids.push(el('hr'));
    }
    kids.push(entry(open ? 'Collapse' : 'Expand', function () { setOpen(p.key, !open); from = null; }));
    menu = el('div', { class: 'menu', role: 'menu', 'aria-label': p.label }, kids);
    menu.addEventListener('keydown', function (k) {
      var items = [].slice.call(menu.querySelectorAll('[role=menuitem]:not(:disabled)')), i = items.indexOf(document.activeElement);
      if (k.key === 'Escape') { k.preventDefault(); closeMenu(from); }
      else if (k.key === 'ArrowDown' || k.key === 'ArrowUp') { k.preventDefault(); items[(i + (k.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length].focus(); }
      else if (k.key === 'Tab') closeMenu();
    });
    document.body.append(menu);
    var w = menu.offsetWidth, h = menu.offsetHeight;
    menu.style.left = Math.max(4, Math.min(at.x, innerWidth - w - 4)) + 'px';
    menu.style.top = Math.max(4, Math.min(at.y, innerHeight - h - 4)) + 'px';
    menu.querySelector('[role=menuitem]:not(:disabled)').focus({ preventScroll: true });
    if (p.path && OTHERS) json('/api/providers').then(function (r) {
      r.providers.forEach(function (x) {
        var b = menu && menu.querySelector('[data-prov=' + x.key + ']'); if (!b) return;
        var why = x.reason || (x.blocked.indexOf(p.path) !== -1 ? 'not allowed here' : '');
        b.disabled = !!why; b.title = why; b.replaceChildren(LABEL[x.key] ? 'New ' + LABEL[x.key] + ' session' : b.textContent);
        if (why) b.append(el('small', { text: why }));
      });
    }).catch(function () { if (menu) [].forEach.call(menu.querySelectorAll('[data-prov]'), function (b) { b.querySelector('small').textContent = 'not available'; }); });
  }
  document.addEventListener('pointerdown', function (e) { if (menu && !menu.contains(e.target)) closeMenu(); }, true);
  window.addEventListener('blur', function () { closeMenu(); });
  window.addEventListener('resize', function () { closeMenu(); });
  $('list').addEventListener('scroll', function () { closeMenu(); });
  function drawSidebar() {
    if (!data) return;
    var q = $('q').value.trim().toLowerCase(), out = [];
    if (data.needs.length && !q) {
      out.push(el('h2', { text: 'Needs you' }), el('ul', {}, data.needs.map(function (i) { return itemLink(i, true); })));
    }
    out.push(el('h2', { text: 'Projects' }));
    var any = false;
    data.projects.forEach(function (p) {
      var hit = p.label.toLowerCase().indexOf(q) !== -1;
      // sessions ended more than two days ago (old) are left out, except when searching or when one is the selection
      var list = p.sessions.filter(function (i) { return q ? hit || i.title.toLowerCase().indexOf(q) !== -1 : !i.old || i.id === sel.s; });
      if (!list.length) return;
      any = true;
      var open = q ? true : p.key in opened ? opened[p.key] : p.live > 0;
      out.push(el('div', { class: 'proj-row', on: { contextmenu: function (e) { projMenu(e, p, open); } } }, [el('button', {
        type: 'button', class: 'proj', 'aria-expanded': String(open), 'data-k': 'p-' + p.key, title: p.path ? 'Right-click for new sessions' : null,
        on: { click: function () { setOpen(p.key, !open); } }
      }, [chevron(), el('b', { text: p.label }), el('small', { text: p.live ? p.live + ' live' : age(p.last_used) })])]));
      if (!open) return;
      var live = list.filter(function (i) { return i.state !== 'ended'; }).length;
      var limit = full[p.key] || q ? list.length : Math.max(SHOWN, live);
      var shown = list.slice(0, limit), picked = list.filter(function (i) { return i.id === sel.s; })[0];
      if (picked && shown.indexOf(picked) === -1) shown.push(picked);
      out.push(el('ul', { class: 'sub' }, shown.map(function (i) { return itemLink(i, false); })));
      if (list.length > shown.length) {
        out.push(el('button', { type: 'button', class: 'all', 'data-k': 'a-' + p.key, text: 'Show all ' + list.length,
          on: { click: function () { full[p.key] = true; drawSidebar(); } } }));
      }
    });
    if (!any) out.push(el('p', { class: 'none', text: q ? 'No session or project matches.' : 'No sessions yet.' }));
    var box = $('list'), next = el('div', {}, out);
    if (next.innerHTML !== drawn) {  // only touch the page when something changed, and keep scroll and focus
      drawn = next.innerHTML;
      var top = box.scrollTop, k = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.k : null;
      box.replaceChildren.apply(box, out);
      box.scrollTop = top;
      if (k) { var again = [].filter.call(box.querySelectorAll('[data-k]'), function (n) { return n.dataset.k === k; })[0]; if (again) again.focus({ preventScroll: true }); }
    }
    document.title = (data.needs.length ? '(' + data.needs.length + ') ' : '') + 'Sessions';
    $('limits').replaceChildren.apply($('limits'), ((data.limits || {}).windows || []).map(function (w) {
      var n = Math.round(w.pct);
      return el('div', { class: 'lim' + (n >= 80 ? ' high' : ''), style: '--w:' + Math.min(100, n) + '%', title: w.resets ? 'Resets ' + w.resets : '' },
        [el('span', { text: w.key === 'five_hour' ? '5-hour limit' : 'Weekly limit' }), el('b', { text: n + '%' }), el('i')]);
    }));
  }

  // ---- the middle ----
  var log = null;  // the open bot log: {id, close()}
  function closeLog() { if (log) { log.close(); log = null; bodyKey = ''; } }
  function showLog(id) {
    if (log && log.id === id) return;
    closeLog();
    setFrame(null);
    bodyKey = 'log';
    log = window.botLog.open($('body'), id.slice(4), el, call, say);
    log.id = id;
  }
  function setFrame(win) {
    if (win) closeLog();
    if (win === frameWindow) return;
    frameWindow = win;
    if (frame) frame.remove();
    frame = null;
    if (!win) return;
    $('body').replaceChildren();
    bodyKey = '';
    frame = el('iframe', { src: '/term/?arg=' + encodeURIComponent(win), title: 'Terminal: ' + win, allow: 'clipboard-read; clipboard-write' });
    $('body').append(frame);
    document.dispatchEvent(new CustomEvent('ws-frame', { detail: frame }));
  }
  function showPage(key, build) {  // a page in place of the terminal; rebuilt only when its content changes
    closeLog();
    setFrame(null);
    if (key === bodyKey) return;
    bodyKey = key;
    $('body').replaceChildren(el('div', { class: 'page' }, build()));
  }
  function act(path, form, after) {
    say('');
    return call(path, { method: 'POST', body: new URLSearchParams(form) }).then(function (r) {
      var note = new URL(r.url).searchParams.get('notice') || (r.ok ? '' : 'The board refused that (' + r.status + ').');
      return refresh().then(function () { if (after && note.indexOf('Could not') !== 0) after(); say(note); });
    }).catch(function () { say('The board is not answering.'); });
  }
  function button(text, cls, fn, title) { return el('button', { type: 'button', class: cls, text: text, title: title, on: { click: fn } }); }

  function inPanel(tab) {  // a plain click opens the side panel; Ctrl, middle and the rest still open the page
    return { click: function (e) { if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button || !window.panel) return; e.preventDefault(); window.panel.show(tab); } };
  }
  function drawHead(i) {
    var d = detail && i && detail.id === i.id ? detail : null, head = [], acts = [];
    var title = i ? i.title : d ? d.title : sel.w || (sel.s && detail ? detail.title : 'Sessions');
    if (i) head.push(el('span', { class: 'lamp ' + i.state, 'aria-hidden': 'true' }));
    head.push(el('p', { class: 'name', text: title, title: title }));
    if (i) head.push(el('span', { class: 'where', text: i.project + ', ' + (isBot(i) ? i.word : i.state === 'ended' ? 'ended' : LABEL[i.provider] || i.word || word(i)) }));
    if (i) {
      if (d && d.cwd) acts.push(el('a', { class: 'wide', href: '/s/' + i.id + '/diff', target: '_blank', rel: 'noopener', text: 'Changes', on: inPanel('diff') }));
      var page = (d && i.state !== 'ended' ? d.previews || [] : []).filter(function (p) { return !p.loopback && /^https?:\/\//.test(p.url || ''); })[0];
      if (page) acts.push(el('a', { class: 'wide', href: page.url, target: '_blank', rel: 'noopener', text: 'Preview', on: inPanel('preview') }));  // the panel lists them when there are several
      if (i.window && KONSOLE) acts.push(el('a', { class: 'wide', href: 'cs://' + i.window, title: 'Open in Konsole on the laptop', text: 'Konsole' }));
      if (OTHERS && !i.provider && i.state !== 'ended') acts.push(continueButton(i.id));
      if (i.provider && !isBot(i) && !endedOther(i)) acts.push(button('End', 'danger', function () { if (window.confirm('End this ' + LABEL[i.provider] + ' session and close its window?')) act('/close-window', { name: i.window }); }, 'Stops it and closes its window'));
      if (d && i.state !== 'ended') {
        acts.push(button(d.kept ? 'Unkeep' : 'Keep', 'wide', function () { act(d.kept ? '/unkeep' : '/keep', { id: i.id }); },
          d.kept ? 'Let the idle closer close it again' : 'Never close this one automatically'));
        acts.push(button('End', 'danger', function () { if (window.confirm('End this Claude session and close its window?')) act('/end', { id: i.id }); },
          'Stops Claude and closes its window; Resume brings it back'));
      }
    }
    $('head').replaceChildren.apply($('head'), head);
    var sig = acts.map(function (n) { return n.outerHTML; }).join('');
    if ($('acts').dataset.sig !== sig) { $('acts').dataset.sig = sig; $('acts').replaceChildren.apply($('acts'), acts); }
    var u = d && d.usage, fig = [];
    if (u) {
      if (u.output) fig.push(['output', compact(u.output)]);
      if (u.cost) fig.push(['cost', '$' + u.cost.toFixed(2)]);
      if (u.model) fig.push(['', u.model.replace('claude-', '')]);
    }
    $('figures').replaceChildren.apply($('figures'), fig.map(function (f) { return el('span', { text: f[0] ? f[0] + ' ' : '' }, [el('b', { text: f[1] })]); }));
  }
  function pressed() { return ((data && data.limits || {}).windows || []).some(function (w) { return w.pct >= 90; }); }
  function continueButton(id) {
    return button('Continue with\u2026', pressed() ? 'btn primary' : 'btn', function () { openContinue(id); },
      'Starts Gemini or the local model here, with a note of where this session got to');
  }
  // An ended Gemini or Local row: the list item is all there is (OpenCode, not Claude, keeps the conversation).
  function otherPage(i) {
    return function () {
      var go = el('div', { class: 'go' });
      go.append(button('Resume', 'btn primary', function (e) {
        e.target.disabled = true; say('Starting ' + LABEL[i.provider] + '...');
        call('/api/other/resume', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ provider: i.provider, session: i.session, cwd: i.cwd }) })
          .then(function (r) { return r.json(); })
          .then(function (r) { if (r.error) throw new Error(r.error); say(''); select({ w: r.window }, 'click'); refresh(); })
          .catch(function (err) { say(err.message || 'The board is not answering.'); e.target.disabled = false; });
      }));
      return [el('h2', { text: i.title }), el('p', { class: 'meta', text: [LABEL[i.provider], i.cwd_short || i.cwd, i.last_active ? 'last used ' + stamp(i.last_active) : ''].filter(Boolean).join(', ') }), go];
    };
  }
  function endedPage(d) {
    return function () {
      var when = [d.started ? 'started ' + stamp(d.started) : '', d.last_active ? 'last used ' + stamp(d.last_active) : ''].filter(Boolean).join(', ');
      var live = d.state !== 'ended', go = el('div', { class: 'go' });
      if (!live) {
        go.append(button('Resume', 'btn primary', function (e) { e.target.disabled = true; if (!narrow()) stepped = d.id; say('Starting Claude...'); act('/resume', { id: d.id }).then(function () { e.target.disabled = false; }); }));
        if (OTHERS) go.append(continueButton(d.id));
        go.append(button(d.hidden ? 'Unhide' : 'Hide', 'btn', function () { act(d.hidden ? '/unhide' : '/hide', { id: d.id }, function () { if (!d.hidden) select({}); else { bodyKey = ''; load(); } }); }));
      }
      return [el('h2', { text: d.title }), el('p', { class: 'meta', text: [d.cwd_short, when].filter(Boolean).join(', ') }),
        d.last_prompt ? el('h3', { text: 'Last prompt' }) : null, d.last_prompt ? el('blockquote', { text: d.last_prompt }) : null,
        live ? el('p', { text: 'This session is running outside tmux, so it cannot be opened here.' }) : go];
    };
  }
  function homePage() {
    var recent = items().slice().sort(function (a, b) { return b.last_active - a.last_active; }).slice(0, 8);
    var out = [el('h2', { text: data.needs.length ? data.needs.length === 1 ? 'One session needs you' : data.needs.length + ' sessions need you' : 'Nothing needs you right now' })];
    if (data.needs.length) out.push(el('ul', { class: 'big' }, data.needs.map(function (i) { return itemLink(i, true); })));
    out.push(el('h3', { text: 'Recent' }), el('ul', { class: 'big' }, recent.map(function (i) { return itemLink(i, false); })));
    return out;
  }
  function draw() { if (data) { follow(); drawMiddle(current()); drawBox(current()); document.dispatchEvent(new Event('ws-draw')); } }
  function drawMiddle(i) {
    drawSidebar();
    drawHead(i);
    if (i && i.window && i.state !== 'ended') { frameSession = i.id; return setFrame(i.window); }
    if (sel.w) return setFrame(sel.w);
    if (sel.s && sel.s.indexOf('bot:') === 0 && window.botLog) return showLog(sel.s);
    if (endedOther(i)) return showPage('o' + JSON.stringify([i.id, i.title, i.last_active]), otherPage(i));
    if (!sel.s) return showPage('home' + JSON.stringify([data.needs, items().slice(0, 40)]), homePage);
    if (detail && detail.id === sel.s) return showPage('d' + JSON.stringify([detail.id, detail.state, detail.hidden, detail.last_prompt, detail.title]), endedPage(detail));
    showPage(detail === false ? 'missing' : 'loading', function () { return [el('p', { class: 'meta', text: detail === false ? 'There is no session with that address.' : 'Loading...' })]; });
  }
  var moved = {};  // old session id -> the id its window has now, for a prompt still on its way
  // /clear and a new start give a window a (new) session id: the page stays with the window that is on screen
  function follow() {
    var there;
    if (sel.w) there = byWindow(sel.w);
    else if (sel.s && frameWindow && sel.s === frameSession) {  // only the session on screen, not one just clicked
      var now = byId(sel.s); if (!now || now.state === 'ended') there = byWindow(frameWindow); }
    if (there && !there.provider && there.id !== sel.s) {
      var d = drafts(), old = sel.s || startKey(sel.w);  // what is being typed belongs to the window, so the draft moves along
      if (sel.s || boxFor === old) {
        moved[old] = there.id;
        if (d[old] && !d[there.id]) keepDraft(there.id, d[old]);
        keepDraft(old, '');
        if (boxFor === old) boxFor = there.id;
        if (stepped === old) stepped = there.id;
        if ($('say').textContent === EARLY) say('');
      }
      sel = { s: there.id }; detail = null; history.replaceState(null, '', href(sel));
    }
  }

  // ---- loading ----
  function json(url) { return call(url, { cache: 'no-store', signal: AbortSignal.timeout(12000) }).then(function (r) { if (r.status === 404) return false; if (!r.ok) throw new Error(r.status); return r.json(); }); }
  function load() {
    var id = sel.s, win = sel.w;
    if (win) return json('/api/start/' + encodeURIComponent(win)).then(function (st) {
      if (sel.w !== win) return;
      if (st.state === 'gone') { say('That window has closed.'); return select({}, 'replace'); }
      var asks = st.state === 'stuck' ? win : null;
      if (asks !== stuck) { stuck = asks; drawBox(current()); }
    }).catch(function () {});
    if (!id || /^(other|bot):/.test(id)) return Promise.resolve();  // the list item is the whole record
    return json('/api/workspace/' + encodeURIComponent(id)).then(function (d) { if (sel.s === id) { detail = d; draw(); } }).catch(function () {});
  }
  var polling = false;
  function refresh() {
    var mine = ++turn;
    polling = true;
    return json('/api/workspace').then(function (d) {
      if (mine !== turn) return;
      data = d;
      if (offline) { offline = false; say(''); }
      if (frame && dropped()) { frameWindow = null; frame.remove(); frame = null; }  // draw() opens it again if its window still exists
      draw();
      return load();
    }).catch(function () { if (mine === turn) { offline = true; say('The board is not answering. Reconnecting...'); } }).then(function () { if (mine === turn) polling = false; });
  }
  setInterval(function () { if (document.visibilityState === 'visible' && !polling) refresh(); }, POLL);
  document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'visible') refresh(); });

  // ---- controls ----
  window.addEventListener('popstate', function () { fromAddress(); detail = null; say(''); draw(); load(); });
  $('q').addEventListener('input', drawSidebar);
  $('theme').addEventListener('click', function () { root.dataset.theme = root.dataset.theme === 'dark' ? 'light' : 'dark'; store('ws-theme', root.dataset.theme); });
  function narrow() { return window.matchMedia('(max-width:899px)').matches; }
  function side(on) { if (narrow()) root.classList.toggle('drawer', on); else { root.classList.toggle('side-off', !on); store('ws-side', on ? 'on' : 'off'); } ($(on ? 'side-close' : 'side-open')).focus(); }
  $('side-close').addEventListener('click', function () { side(false); });
  $('side-open').addEventListener('click', function () { side(true); });
  $('scrim').addEventListener('click', function () { side(false); });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && root.classList.contains('drawer')) side(false); });

  var dlg = $('start');
  function mode() { return dlg.querySelector('input[name=mode]:checked').value; }
  var HINT = { gemini: 'Free key, with limits. What it reads goes to Google.', local: 'Small edits and questions only. Not private: these sessions are saved on this server.' };
  var rules = {};  // /api/providers by key, read each time the box opens
  function provider() { return dlg.querySelector('input[name=provider]:checked').value; }
  function barred() { var r = rules[provider()]; return !!r && r.blocked.indexOf($('n-project').value) !== -1; }
  function drawMode() {
    var p = provider(), claude = p === 'claude';
    if (!claude) dlg.querySelector('input[name=mode][value=existing]').checked = true;
    $('n-where').hidden = $('n-named').hidden = !claude;  // a new project starts with Claude, and the others name their own window
    $('n-hint').hidden = claude;
    $('n-hint').textContent = claude ? '' : barred() ? LABEL[p] + ' is not allowed in this project.' : HINT[p];
    [].forEach.call(dlg.querySelectorAll('div[data-mode]'), function (d) { d.hidden = d.dataset.mode !== mode(); });
    dlg.querySelector('[type=submit]').disabled = barred();
  }
  function drawProviders() {
    if (!OTHERS) return;
    ['gemini', 'local'].forEach(function (k) {
      var r = rules[k];
      dlg.querySelector('input[value=' + k + ']').disabled = !r || !!r.reason;
      dlg.querySelector('[data-why=' + k + ']').textContent = r ? r.reason || '' : 'checking';
    });
  }
  [].forEach.call(dlg.querySelectorAll('input[name=mode],input[name=provider],#n-project'), function (r) { r.addEventListener('change', drawMode); });
  $('new').addEventListener('click', function () { openStart(null); });
  function openStart(path) {  // path: a project to pick in the list, else the selected session's
    $('n-err').textContent = ''; $('n-window').value = ''; $('n-name').value = ''; $('n-about').value = ''; $('n-message').value = '';
    dlg.querySelector('input[name=provider][value=claude]').checked = true; rules = {}; drawProviders();
    if (OTHERS) json('/api/providers').then(function (r) { r.providers.forEach(function (p) { rules[p.key] = p; }); drawProviders(); drawMode(); })
      .catch(function () { ['gemini', 'local'].forEach(function (k) { dlg.querySelector('[data-why=' + k + ']').textContent = 'not available'; }); });
    drawMode(); root.classList.remove('drawer'); dlg.showModal();
    json('/api/projects').then(function (r) {
      var i = current(), here = i && data.projects.filter(function (p) { return p.label === i.project; })[0], want = path || (here && here.path);
      r.projects.sort(function (a, b) { return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }); });
      $('n-project').replaceChildren.apply($('n-project'), r.projects.map(function (p) { return el('option', { value: p.path, text: p.name, selected: !!want && want === p.path }); }));
      drawMode();
    }).catch(function () { $('n-err').textContent = 'Could not load the project list.'; });
  }
  $('n-cancel').addEventListener('click', function () { dlg.close(); });
  $('start-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var body = mode() === 'existing' ? { project: $('n-project').value, provider: provider(), called: provider() === 'claude' ? $('n-window').value.trim() : '', message: $('n-message').value.trim() } : { new_name: $('n-name').value.trim(), about: $('n-about').value.trim() };
    var go = dlg.querySelector('[type=submit]');
    if (mode() === 'project' && !body.new_name) { $('n-err').textContent = 'Give the project a name.'; return; }
    go.disabled = true;
    call('/api/start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (r) { return r.json(); })
      .then(function (r) { if (r.error) throw new Error(r.error); dlg.close(); select({ w: r.window }, 'click'); })
      .catch(function (err) { $('n-err').textContent = err.message || 'The board is not answering.'; })
      .then(function () { go.disabled = barred(); });
  });

  // ---- Continue with... ----
  var cdlg = $('continue'), cur = null, cRules = {};
  function cProvider() { var r = cdlg.querySelector('input[name=cprov]:checked'); return r ? r.value : ''; }
  function drawContinue() {
    ['gemini', 'local'].forEach(function (k) {
      var r = cRules[k], why = !r ? 'checking' : r.reason || (cur.cwd && r.blocked.indexOf(cur.cwd) !== -1 ? 'Not allowed in this project' : '');
      var radio = cdlg.querySelector('input[value=' + k + ']');
      radio.disabled = !!why; if (why && radio.checked) radio.checked = false;
      cdlg.querySelector('[data-why=' + k + ']').textContent = why;
    });
    if (!cProvider()) { var ok = ['gemini', 'local'].filter(function (k) { return !cdlg.querySelector('input[value=' + k + ']').disabled; })[0]; if (ok) cdlg.querySelector('input[value=' + ok + ']').checked = true; }
    var p = cProvider();
    $('c-google').hidden = p !== 'gemini';
    $('c-live').hidden = $('c-live-acts').hidden = !cur.live; $('c-one').hidden = cur.live;
    [].forEach.call(cdlg.querySelectorAll('[data-go]'), function (b) { b.disabled = !p || !!cur.busy; });
  }
  function openContinue(id) {
    var i = byId(id); if (!i) return;
    cur = { id: id, live: i.state !== 'ended', cwd: detail && detail.id === id ? detail.cwd : '' };
    if (!cur.cwd) json('/api/workspace/' + encodeURIComponent(id)).then(function (d) { if (d && cur && cur.id === id) { cur.cwd = d.cwd || ''; drawContinue(); } }).catch(function () {});
    $('c-err').textContent = ''; cRules = {};
    var was = cdlg.querySelector('input[name=cprov]:checked'); if (was) was.checked = false;
    drawContinue();
    json('/api/providers').then(function (r) { r.providers.forEach(function (p) { cRules[p.key] = p; }); drawContinue(); })
      .catch(function () { ['gemini', 'local'].forEach(function (k) { cdlg.querySelector('[data-why=' + k + ']').textContent = 'not available'; }); });
    root.classList.remove('drawer'); cdlg.showModal();
  }
  function sendContinue(end, alongside) {
    cur.busy = true; $('c-err').textContent = ''; drawContinue();
    call('/api/workspace/' + encodeURIComponent(cur.id) + '/continue', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ provider: cProvider(), end: end, alongside: alongside }) })
      .then(function (r) { return r.json().then(function (b) { return { status: r.status, body: b }; }); })
      .then(function (r) {
        if (r.status === 409 && r.body.error === 'live' && !cur.live) { cur.live = true; return; }  // it went live since the page was drawn: show the live choices
        if (r.status === 409 && r.body.error === 'live') throw new Error('Claude is still open here. Choose End Claude and continue, or Continue alongside.');
        if (r.body.error) throw new Error(r.body.error);
        cdlg.close(); select({ w: r.body.window }, 'click'); refresh();
      })
      .catch(function (err) { $('c-err').textContent = err.message || 'The board is not answering.'; })
      .then(function () { cur.busy = false; drawContinue(); });
  }
  if (cdlg) {  // only on a board with the optional Gemini and Local sessions
    [].forEach.call(cdlg.querySelectorAll('input[name=cprov]'), function (r) { r.addEventListener('change', drawContinue); });
    $('c-cancel').addEventListener('click', function () { cdlg.close(); });
    $('c-end').addEventListener('click', function () { sendContinue(true, false); });
    $('c-alongside').addEventListener('click', function () { sendContinue(false, true); });
    $('c-go').addEventListener('click', function () { sendContinue(false, false); });
  }

  // ---- prompt box and images ----
  var box = $('box'), prompt = $('prompt'), boxFor = null, sending = false, stepped = null, copyText = '';
  function drafts() { try { return JSON.parse(store('ws-drafts')) || {}; } catch (e) { return {}; } }
  function keepDraft(id, text) { var d = drafts(); if (text) d[id] = text; else delete d[id]; store('ws-drafts', JSON.stringify(d)); }
  function fit() { prompt.style.height = 'auto'; prompt.style.height = prompt.scrollHeight + 'px'; }
  // A window whose Claude has not registered yet has no session id. The box is there from the start all the same, or the
  // first words would be typed into the terminal; they are kept under this key until follow() knows the id.
  var stuck = null;  // the starting window that asks something (trust this folder?) or never became a session
  var EARLY = 'Claude is still starting. Press Enter again in a moment.';
  var COVERED = 'Not sent: Claude\u2019s input line is not on screen. Close the menu, or clear what is typed in the terminal, then send again.';
  function startKey(w) { return 'w:' + w; }
  function drawBox(i) {
    var plain = !!otherKind(i ? i.window : sel.w);  // these take their input in the terminal
    var early = !i && !!sel.w && !!frame && !plain;
    if (early) i = { id: startKey(sel.w), window: sel.w, state: stuck === sel.w ? 'needs' : 'early' };
    var can = !!(i && i.window && i.state !== 'ended' && frame && !plain), off = store('ws-box') === 'off';
    var asking = can && (i.state === 'needs' || i.state === 'starting');  // the answer goes in the terminal, so that is the one input
    var typing = document.activeElement === prompt;
    if (asking && (typing || (i.state === 'starting' && !narrow()))) stepped = i.id;
    var was = box.hidden, other = can && boxFor !== i.id;
    box.hidden = !can || off || asking;
    if (!box.hidden && stepped) {  // the question is answered: carry on typing where you were
      if (stepped === i.id && (document.activeElement === document.body || document.activeElement === frame)) prompt.focus();
      stepped = null;
    }
    if (early && asking && typing) focusTerminal();
    $('box-toggle').hidden = !can || asking;
    $('box-toggle').textContent = off ? 'Use the prompt box' : 'Type in the terminal';
    if (!can) { boxFor = null; return; }
    if (other) { boxFor = i.id; prompt.value = drafts()[i.id] || ''; }
    if (!box.hidden && (was || other)) fit();  // a hidden box has no height to measure
    $('send').disabled = asking || sending || early;
  }
  function send() {
    var id = boxFor, text = prompt.value;
    if (id && id === startKey(sel.w) && text.trim()) return say(EARLY);
    if (!id || sending || $('send').disabled || !text.trim()) return;
    if (seen && !found && known[frameWindow]) return say(COVERED);  // a menu such as /model would take the text, and Enter would choose in it
    sending = true; $('send').disabled = true; say('');
    call('/api/workspace/' + id + '/prompt', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: text }) })
      .then(function (r) { return r.json(); }).then(function (r) {
        if (r.error) throw new Error(r.error);
        id = moved[id] || id;
        if (drafts()[id] === text) keepDraft(id, '');
        if (boxFor === id && prompt.value === text) { prompt.value = ''; fit(); }
      }).catch(function (e) { say('Not sent: ' + (e instanceof TypeError || e instanceof SyntaxError ? 'the board is not answering' : e.message)); })
      .then(function () { sending = false; drawBox(current()); });
  }
  prompt.addEventListener('input', function () { fit(); if (boxFor) keepDraft(boxFor, prompt.value); });
  // Enter sends, Shift+Enter is a new line. A touch keyboard has no Shift+Enter, so there Enter stays a new line and the arrow sends
  var touch = window.matchMedia('(hover:none)');
  if (touch.matches) prompt.placeholder = 'Write your prompt here';
  prompt.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && (e.ctrlKey || e.metaKey || !touch.matches)) { e.preventDefault(); if (!e.repeat) send(); }
    // Esc stops Claude, as it does in the terminal; only while it works, and never when a question could take it
    var i = current();
    if (e.key === 'Escape' && !e.isComposing && found && i && i.state === 'busy') { e.preventDefault(); try { frame.contentWindow.term.input('\x1b'); } catch (err) { say('The terminal is not ready.'); } }
  });
  box.addEventListener('submit', function (e) { e.preventDefault(); send(); });
  $('box-toggle').addEventListener('click', function () { store('ws-box', store('ws-box') === 'off' ? 'on' : 'off'); drawBox(current()); fit(); trim(); if (box.hidden) focusTerminal(); else prompt.focus(); });

  function fileIn(dt) { return dt && dt.files && dt.files.length ? dt.files[0] : null; }
  function offerPath(path, why) { copyText = path; say(why + ' ' + path); $('copy').hidden = false; }
  // put(path) gives false (or a promise of it) when the path has nowhere to go; it is then offered to copy
  function upload(file, put) {
    $('copy').hidden = true;
    if (file.size > 10 * 1024 * 1024) { say('Image not added: it is over 10 MB.'); return; }  // the server drops bigger bodies unread
    say('Uploading the image...');
    call('/api/paste', { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file })
      .then(function (r) { return r.json(); }).then(function (r) {
        if (r.error) throw new Error(r.error);
        return Promise.resolve(put(r.path)).then(function (done) { if (done) say('Image added'); else offerPath(r.path, 'Image saved:'); });
      }).catch(function (e) { say('Image not added: ' + (e instanceof TypeError || e instanceof SyntaxError ? 'the board is not answering' : e.message)); });
  }
  function intoBox(file) {
    var id = boxFor;
    upload(file, function (path) {
      if (!id) return false;
      if (boxFor !== id) id = moved[id] || id;  // the session got its id, or a new one, meanwhile
      if (boxFor !== id) { var d = drafts()[id] || ''; keepDraft(id, d + (d && !/\s$/.test(d) ? ' ' : '') + path + ' '); return true; }
      var at = prompt.selectionStart, before = prompt.value.slice(0, at);
      prompt.setRangeText((before && !/\s$/.test(before) ? ' ' : '') + path + ' ', at, prompt.selectionEnd, 'end');
      keepDraft(id, prompt.value); fit(); prompt.focus();
      return true;
    });
  }
  function intoTerminal(file, target) {
    upload(file, function (path) {
      return refresh().then(function () {  // the session may have ended or been switched while the image uploaded
        if (frame !== target || offline) return false;
        try {
          if (target.contentDocument.querySelector('.xterm').textContent.indexOf('econnect') !== -1) return false;  // ttyd's notice
          target.contentWindow.term.paste(path + ' ');
          return true;
        } catch (e) { return false; }
      });
    });
  }
  function drops(node, take) {
    node.addEventListener('dragover', function (e) { if ([].indexOf.call(e.dataTransfer.types, 'Files') !== -1) { e.preventDefault(); box.classList.add('drop'); } }, true);
    node.addEventListener('dragleave', function () { box.classList.remove('drop'); }, true);
    node.addEventListener('drop', function (e) { var f = fileIn(e.dataTransfer); box.classList.remove('drop'); if (f) { e.preventDefault(); e.stopPropagation(); take(f); } }, true);
  }
  function pastes(node, take) {  // an image is ours; anything with text goes through untouched
    node.addEventListener('paste', function (e) {
      var f = fileIn(e.clipboardData);
      if (!f || e.clipboardData.getData('text/plain')) return;
      e.preventDefault(); e.stopPropagation(); take(f);
    }, true);
  }
  pastes(document, function (file) { if (frame && (store('ws-box') === 'off' || otherKind(frameWindow))) intoTerminal(file, frame); else intoBox(file); });
  drops(box, intoBox);
  $('attach').addEventListener('click', function () { $('file').click(); });
  $('file').addEventListener('change', function () { if (this.files[0]) intoBox(this.files[0]); this.value = ''; });
  function copy(text) {  // navigator.clipboard needs https, which the LAN board is not
    var t = el('textarea', { text: text }), back = document.activeElement;
    document.body.append(t); t.select();
    say(document.execCommand('copy') ? 'Copied' : 'Select and copy: ' + text); t.remove();
    if (back && back.isConnected) back.focus({ preventScroll: true });
  }
  $('copy').addEventListener('click', function () { copy(copyText); });
  document.addEventListener('ws-frame', function (e) {
    var f = e.detail;
    f.addEventListener('load', function () {
      guardFocus(f);
      pastes(f.contentDocument, function (file) { intoTerminal(file, f); });
      drops(f.contentDocument, function (file) { intoTerminal(file, f); });
    });
  });

  window.workspace = { frame: function () { return frame; }, say: say, current: current, act: act, el: el, store: store, copy: copy, detail: function () { return detail || null; } };
  fromAddress();
  refresh();
})();
