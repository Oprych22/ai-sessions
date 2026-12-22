// The side panel: files the session handled (Shown), its running pages (Preview), its changes (Diff). It follows workspace.js through its `ws-draw` event and never
// touches the terminal frame. Text from transcripts goes in through textContent; files are only ever shown in a sandbox.
(function () {
  'use strict';
  var W = window.workspace, el = W.el, root = document.documentElement;
  var $ = function (id) { return document.getElementById(id); };
  var POLL = 5000, TABS = ['shown', 'preview', 'diff'];
  var wide = window.matchMedia('(min-width:1200px)');  // narrower, the panel is a drawer over the terminal
  var tab = TABS.indexOf(W.store('ws-panel-tab')) !== -1 ? W.store('ws-panel-tab') : 'shown';
  var open = wide.matches && W.store('ws-panel') === 'on';
  var session = null, views = {}, drawn = null;  // drawn: the tab on screen

  function ask(path) {
    return fetch(location.origin + path, { cache: 'no-store', signal: AbortSignal.timeout(12000) })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); });
  }
  function fill(id, kids) {  // focus inside what goes away moves to the tab: left on nothing, a reconnecting terminal would take it
    if ($(id).contains(document.activeElement)) $('tab-' + tab).focus();
    $(id).replaceChildren.apply($(id), kids);
  }
  function theme() { return root.dataset.theme === 'light' ? 'light' : 'dark'; }

  // ---- the frame around the tabs ----
  function selected() { var i = W.current() || W.detail(); return i && !i.provider ? i.id : null; }
  function draw() {
    var id = selected(), on = open && !!id;
    if (id !== session) { session = id; TABS.forEach(function (t) { views[t].reset(); }); }
    $('panel-open').hidden = !id;
    $('panel-open').setAttribute('aria-expanded', String(on));
    $('panel').hidden = !on;
    root.classList.toggle('panel-on', on);
    TABS.forEach(function (t) {
      $('tab-' + t).setAttribute('aria-selected', String(t === tab));
      $('tab-' + t).tabIndex = t === tab ? 0 : -1;
      $('pane-' + t).hidden = t !== tab;
    });
    var fresh = on && drawn !== tab;
    drawn = on ? tab : null;
    if (on) views[tab].show(fresh);
  }
  function setOpen(on) {
    open = on;
    if (wide.matches) W.store('ws-panel', on ? 'on' : 'off');  // a drawer is always closed on load
    draw();
    $(on ? 'tab-' + tab : 'panel-open').focus();
  }
  function show(t) { tab = t; W.store('ws-panel-tab', t); setOpen(true); }
  TABS.forEach(function (t, n) {
    $('tab-' + t).addEventListener('click', function () { show(t); });
    $('tab-' + t).addEventListener('keydown', function (e) {
      var to = { ArrowRight: n + 1, ArrowLeft: n - 1, Home: 0, End: TABS.length - 1 }[e.key];
      if (to !== undefined) { e.preventDefault(); show(TABS[(to + TABS.length) % TABS.length]); }
    });
  });
  $('panel-open').addEventListener('click', function () { setOpen(!open); });
  $('panel-close').addEventListener('click', function () { setOpen(false); });
  $('panel-scrim').addEventListener('click', function () { setOpen(false); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && !e.defaultPrevented && !wide.matches && root.classList.contains('panel-on') && !document.querySelector('dialog[open]')) setOpen(false);
  });
  wide.addEventListener('change', function () { open = wide.matches && W.store('ws-panel') === 'on'; draw(); });

  // ---- Shown: the list ----
  var list = $('files'), viewer = $('viewer');
  var last = null, items = [], cards = {}, asking = null, openPath = null, openV = null, scrolled = 0;

  function fileUrl(i) {
    return '/s/' + session + '/file?p=' + encodeURIComponent(i.path) + '&v=' + i.v + (i.kind === 'markdown' ? '&theme=' + theme() : '');
  }
  function when(iso) {
    var d = new Date(iso);
    if (isNaN(d)) return '';
    var time = d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
    return d.toDateString() === new Date().toDateString() ? time : d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' }) + ' ' + time;
  }
  function picture(src, alt) {  // scrolling fast through many can meet the board's rate limit, so a failed one tries again
    var left = 2;
    return el('img', { src: src, alt: alt, loading: 'lazy', decoding: 'async', on: { error: function () {
      var img = this;
      if (left--) setTimeout(function () { if (img.isConnected) img.src = src; }, 4000);
    } } });
  }
  function card(i) {
    if (i.type === 'artifact') {
      return el('a', { class: 'card', href: i.url, target: '_blank', rel: 'noopener', 'data-k': i.url },
        [el('b', { text: i.title }), el('small', { text: 'artifact, ' + when(i.at) + ', opens in a new tab' })]);
    }
    var text = [el('b', { text: i.name }), el('small', { class: 'dir', text: i.folder }),
      el('small', { text: i.gone ? 'no longer on disk' : i.how + ', ' + when(i.at) })];
    if (i.gone) return el('div', { class: 'card gone' }, text);
    if (i.kind === 'image') text.unshift(picture(fileUrl(i), ''));
    return el('button', { type: 'button', class: 'card', title: i.path, 'data-k': i.path, on: { click: function () { view(i.path); } } }, text);
  }
  function drawList(more) {
    var kept = {}, focus = document.activeElement && list.contains(document.activeElement) ? document.activeElement.dataset.k : null, top = list.scrollTop;
    var nodes = items.map(function (i) {  // a card that did not change is the same node, so its picture does not load again
      var key = (i.path || i.url) + '\n' + JSON.stringify(i) + when(i.at);
      return kept[key] = cards[key] || card(i);
    });
    cards = kept;
    if (!nodes.length) nodes.push(el('p', { class: 'hint', text: 'Images, documents and pages this session opens or writes appear here.' }));
    if (more) nodes.push(el('p', { class: 'hint', text: more + (more === 1 ? ' older file' : ' older files') + ' not shown' }));
    list.replaceChildren.apply(list, nodes);
    list.scrollTop = top;
    if (focus) refocus(focus);
  }
  function refocus(key) {
    var n = [].filter.call(list.children, function (c) { return c.dataset.k === key; })[0];
    if (n) n.focus({ preventScroll: true });
  }
  function load() {
    var id = session;
    if (!id || asking === id) return;
    asking = id;
    ask('/api/workspace/' + encodeURIComponent(id) + '/shown').then(function (text) {
      if (id !== session || text === last) return;  // another session was picked meanwhile, or nothing is new
      last = text;
      var got = JSON.parse(text);
      items = got.items;
      drawList(got.more);
      follow();
    }).catch(function () {
      if (id === session && last === null) list.replaceChildren(el('p', { class: 'hint', text: 'The board is not answering. Trying again...' }));
    }).then(function () { if (asking === id) asking = null; });
  }

  // ---- Shown: one file ----
  function find(path) { return items.filter(function (i) { return i.path === path; })[0]; }
  function content(i) {
    if (i.gone) return [el('p', { class: 'hint', text: 'That file is no longer on disk.' })];
    var src = fileUrl(i);
    if (i.kind === 'image') {
      return [el('button', { type: 'button', class: 'zoom', 'aria-label': 'Switch between fitted and full size', on: { click: function () { this.classList.toggle('full'); } } },
        [el('img', { src: src, alt: i.name })])];
    }
    if (i.kind === 'markdown') return [el('iframe', { src: src, title: i.name, sandbox: 'allow-popups allow-popups-to-escape-sandbox' })];
    if (i.kind === 'html') {
      return [el('p', { class: 'note', text: 'Scripts are off here. Running pages are in Preview.' }),
        el('iframe', { class: 'paper', src: src, title: i.name, sandbox: '' })];
    }
    // Chrome shows no PDF in a frame with a sandbox attribute; the board checks that it is one and sends a sandbox header
    return [el('iframe', { class: 'paper', src: src, title: i.name })];
  }
  function drawViewer(i) {
    openV = i.v;
    $('view-name').textContent = $('view-name').title = i.name;
    $('view-open').hidden = i.gone;
    $('view-open').href = i.gone ? '#' : fileUrl(i);
    fill('view-body', content(i));
  }
  function view(path) {
    var i = find(path);
    if (!i) return;
    scrolled = list.scrollTop;
    openPath = path;
    drawViewer(i);
    list.hidden = true; viewer.hidden = false;
    $('view-back').focus();
  }
  function closeViewer() {
    openPath = null;
    fill('view-body', []);
    viewer.hidden = true; list.hidden = false;
    list.scrollTop = scrolled;
  }
  function follow() {  // the open file changed on disk, or went
    var i = openPath && find(openPath);
    if (i && i.v !== openV) drawViewer(i);
  }
  $('view-back').addEventListener('click', function () { var path = openPath; closeViewer(); refocus(path); });
  $('view-copy').addEventListener('click', function () { if (openPath) W.copy(openPath); });

  var shownFor = null;
  views.shown = {
    reset: function () { last = null; items = []; cards = {}; scrolled = 0; shownFor = null; closeViewer(); list.replaceChildren(); },
    show: function () { if (shownFor !== session) { shownFor = session; load(); } }
  };
  setInterval(function () { if (root.classList.contains('panel-on') && tab === 'shown' && document.visibilityState === 'visible') load(); }, POLL);

  // ---- Preview: the pages this session's project is running ----
  var page = null, turn = 0, listed = '';  // page: the address being shown
  function links() {
    var d = W.detail();
    return d && d.id === session && d.state !== 'ended' ? (d.previews || []).filter(function (p) { return /^https?:\/\//.test(p.url || ''); }) : [];
  }
  function openPage(url) {
    var mine = ++turn, link = links().filter(function (p) { return p.url === url; })[0];
    page = url; listed = '';
    $('page-bar').hidden = false;
    $('page-name').textContent = $('page-name').title = link ? link.label : url;
    $('page-open').href = url;
    fill('page-body', [el('p', { class: 'hint', text: 'Opening the page...' })]);
    ask('/api/workspace/' + encodeURIComponent(session) + '/preview?url=' + encodeURIComponent(url))
      .then(function (text) { return JSON.parse(text).refused; }, function () { return 'This page could not be checked.'; })
      .then(function (refused) {
        if (mine !== turn) return;
        // the page works, on its own address, but cannot send the board's tab somewhere else
        fill('page-body', refused ? [el('p', { class: 'hint', text: refused }), el('p', { class: 'hint' }, [el('a', { class: 'btn', href: url, target: '_blank', rel: 'noopener', text: 'Open in a new tab' })])]
          : [el('iframe', { class: 'paper', src: url, title: 'Preview: ' + (link ? link.label : url), sandbox: 'allow-scripts allow-same-origin allow-forms allow-popups allow-modals allow-downloads' })]);
      });
  }
  function closePage() { page = null; turn++; listed = ''; $('page-bar').hidden = true; fill('page-body', []); }
  function drawPages() {  // runs on every poll, so an open page is never touched
    var d = W.detail(), all = links();
    if (page) { $('page-back').hidden = all.length < 2 && all.some(function (p) { return p.url === page; }); return; }
    if (all.length === 1 && !all[0].loopback) { openPage(all[0].url); return drawPages(); }
    var now = JSON.stringify([d && d.state, all]);
    if (now === listed) return;
    listed = now;
    if (!d) return fill('page-body', [el('p', { class: 'hint', text: 'Loading...' })]);
    if (!all.length) return fill('page-body', [el('p', { class: 'hint', text: d.state === 'ended' ? 'Previews are for running sessions.' : 'Nothing is running for this project.' })]);
    fill('page-body', [el('div', { class: 'cards' }, all.map(function (p) {
      var text = [el('b', { text: p.label }), el('small', { class: 'dir', text: p.url }), el('small', { text: p.loopback ? 'loopback only' : '' })];
      return p.loopback ? el('div', { class: 'card gone' }, text) : el('button', { type: 'button', class: 'card', on: { click: function () { openPage(p.url); drawPages(); $('page-reload').focus(); } } }, text);
    }))]);
  }
  views.preview = { reset: closePage, show: drawPages };
  $('page-back').addEventListener('click', function () { closePage(); drawPages(); $('tab-preview').focus(); });
  $('page-reload').addEventListener('click', function () { openPage(page); });

  // ---- Diff: the Changes page, read again each time the tab is opened ----
  function loadDiff() {
    var url = '/s/' + encodeURIComponent(session) + '/diff';
    $('diff-open').href = url;
    fill('diff-body', [el('iframe', { src: url + '?embed=1&theme=' + theme(), title: 'Changes', sandbox: '' })]);
  }
  var diffFor = null;
  views.diff = {
    reset: function () { diffFor = null; fill('diff-body', []); },
    show: function (fresh) { if (fresh || diffFor !== session) { diffFor = session; loadDiff(); } }
  };
  $('diff-reload').addEventListener('click', loadDiff);

  $('theme').addEventListener('click', function () {  // Markdown and the diff are drawn by the board in the theme they are asked for
    var i = openPath && find(openPath);
    if (i && i.kind === 'markdown') drawViewer(i);
    if (drawn === 'diff') loadDiff();
  });
  document.addEventListener('ws-draw', draw);
  // term-links.js: a Markdown link clicked in the terminal opens here, when the session handled the file (only those can be served)
  function match(word) {  // the Markdown file of this session that a path as printed names: absolute, from the folder, or a unique tail
    if (!word) return null;
    var md = items.filter(function (i) { return i.type === 'file' && i.kind === 'markdown' && !i.gone; }), d = W.detail();
    var want = word.charAt(0) === '/' ? word : d && d.id === session && d.cwd ? d.cwd.replace(/\/$/, '') + '/' + word.replace(/^\.\//, '') : null;
    var hit = md.filter(function (i) { return i.path === want; });
    if (!hit.length && word.charAt(0) !== '/') {
      var tail = '/' + word.replace(/^(\.\.?\/|~\/)+/, '');
      hit = md.filter(function (i) { return i.path.slice(-tail.length) === tail; });
    }
    return hit.length === 1 ? hit[0].path : null;
  }
  function openFile(path) { show('shown'); view(path); }
  window.panel = { show: show, match: match, prefetch: load, openFile: openFile };
})();
