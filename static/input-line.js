// Finds Claude's own input line on the terminal screen, so the page can hide it while the prompt box is in use.
// Pure functions, tested by tests/input_line.cjs. A screen is a list of {text, typed}: `typed` is whether the row holds
// anything after the prompt mark that a person entered, as opposed to Claude's grey suggestion.
(function (root) {
  'use strict';
  var RULE = /^─{3}.*─$/, FOOT = 14;  // the rows under the input: status line, mode, running agents, the tmux bar

  // {top: first row to hide, mode, alert, ctx: context used in %} when the input is on screen and empty; null for questions, menus and typed text
  function find(rows) {
    for (var i = rows.length - 1; i >= 2; i--) {
      if (!RULE.test(rows[i].text.trim())) continue;
      if (!/^❯/.test(rows[i - 1].text) || rows[i - 1].typed || !RULE.test(rows[i - 2].text.trim())) return null;
      var foot = rows.slice(i + 1).map(function (r) { return r.text.trim(); });
      while (foot.length && !foot[foot.length - 1]) foot.pop();
      if (foot.length > FOOT || foot.some(function (t) { return /^❯/.test(t); })) return null;
      var out = { top: i - 2, mode: '', alert: '', ctx: '' };
      foot.forEach(function (t) {
        var m = /^(?:⏵⏵|⏸)\s*(.+? on)\b/.exec(t);
        if (m) out.mode = m[1];
        var c = /(?:^|· )ctx (\d+)%/.exec(t);
        if (c) out.ctx = c[1];
        if (/^⚠/.test(t)) out.alert = t.replace(/^⚠️?\s*/, '');
      });
      return out;
    }
    return null;
  }
  // Claude's suggestion is dim or grey, its drawn cursor inverse; anything else was typed
  function isTyped(cell) {
    if (!cell.getChars().trim() || cell.isDim() || cell.isInverse()) return false;
    return !(cell.isFgPalette() && cell.getFgColor() >= 232 && cell.getFgColor() <= 250);
  }
  function screen(term) {
    var b = term.buffer.active, rows = [];
    for (var y = 0; y < term.rows; y++) {
      var line = b.getLine(b.baseY + y), text = line ? line.translateToString(true) : '', typed = false;
      if (/^❯/.test(text)) for (var x = 1; x < line.length && !typed; x++) typed = isTyped(line.getCell(x));
      rows.push({ text: text, typed: typed });
    }
    return rows;
  }
  root.inputLine = { find: find, screen: screen, isTyped: isTyped };
})(typeof module === 'object' ? module.exports : window);
