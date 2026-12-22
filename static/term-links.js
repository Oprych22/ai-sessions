// Markdown paths clicked in the terminal open rendered in the side panel. Claude Code holds the mouse and opens a click on
// a path in its own viewer, which shows Markdown raw. So a plain mousedown is looked at first: when the word under the
// pointer is a .md path that the session handled (only those can be served), the board takes the click before Claude
// sees it and the panel shows the file. Anything else goes to Claude as before. `pathAt` is pure, tested by tests/term_links.cjs.
(function (root) {
  'use strict';

  var EDGE = /^[`'"([{<*_]+|[`'"\])}>*_,.;:!?]+$/g;  // quotes, brackets and Markdown marks around a path in prose

  function pathAt(text, col) {  // the Markdown path that covers column `col` of a screen row, else null
    if (!text || col < 0 || col >= text.length || /\s/.test(text[col])) return null;
    var a = col, b = col;
    while (a > 0 && !/\s/.test(text[a - 1])) a--;
    while (b < text.length - 1 && !/\s/.test(text[b + 1])) b++;
    var word = text.slice(a, b + 1).replace(EDGE, '').replace(/:\d+(?::\d+)?$/, '').replace(EDGE, '');  // file.md:12 too
    return /^[\w.~\/@%+-]+\.(md|markdown)$/i.test(word) && /\w/.test(word.replace(/\.(md|markdown)$/i, '')) ? word : null;
  }
  root.termLinks = { pathAt: pathAt };
  if (typeof document === 'undefined') return;

  function cellAt(f, term, e) {  // [column, row on the screen] under a mouse event inside the frame
    var r = f.contentDocument.querySelector('.xterm-screen').getBoundingClientRect();
    var x = Math.floor((e.clientX - r.left) / (r.width / term.cols)), y = Math.floor((e.clientY - r.top) / (r.height / term.rows));
    return x >= 0 && y >= 0 && x < term.cols && y < term.rows ? [x, y] : null;
  }

  function row(line, cols) {  // one character a cell, so a column is an index; wide and joined characters only need to not be a path
    var s = '';
    for (var x = 0; x < cols; x++) { var c = line.getCell(x), ch = c ? c.getChars() : ''; s += ch.length === 1 ? ch : ch ? '?' : ' '; }
    return s;
  }

  function wire(f) {
    var doc = f.contentDocument, asked = 0;
    if (!doc || doc.boardLinks) return;
    doc.boardLinks = true;
    doc.addEventListener('mousemove', function () {  // keep the panel's list of the session's files fresh enough to answer
      if (window.panel && Date.now() - asked > 5000) { asked = Date.now(); window.panel.prefetch(); }
    });
    doc.addEventListener('mousedown', function (e) {  // capture: before xterm passes it to Claude
      if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || !window.panel) return;
      var term, at, line, path;
      try { term = f.contentWindow.term; } catch (err) { return; }
      if (!term || !(at = cellAt(f, term, e))) return;
      line = term.buffer.active.getLine(term.buffer.active.viewportY + at[1]);
      if (!line || !(path = window.panel.match(pathAt(row(line, term.cols), at[0])))) return;
      e.preventDefault(); e.stopImmediatePropagation();
      window.panel.openFile(path);
    }, true);
  }
  document.addEventListener('ws-frame', function (e) {
    var f = e.detail;
    f.addEventListener('load', function () { wire(f); });
  });
})(typeof module === 'object' ? module.exports : window);
