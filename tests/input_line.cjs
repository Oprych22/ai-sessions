const test = require('node:test'), assert = require('node:assert');
const { find, isTyped } = require('../static/input-line.js').inputLine;
const R = '─'.repeat(40);
const s = (...rows) => rows.map(r => typeof r === 'string' ? { text: r, typed: false } : r);
const FOOT = ['  demo · Opus 5.5 · ctx 18%', '  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt', '[demo0:claude*   14:43'];

test('an empty input is found, with the mode and context under it', () =>
  assert.deepEqual(find(s('● Done', '', R, '❯ ', R, ...FOOT)), { top: 2, mode: 'auto mode on', alert: '', ctx: '18' }));
test('no context figure before the first reply', () =>
  assert.equal(find(s(R, '❯ ', R, '  demo · Opus 5.5', '  ctx notes 50%')).ctx, ''));
test('a titled top rule counts', () => assert.equal(find(s('x', '──── demo ──', '❯', R, ...FOOT)).top, 1));
test('the usage warning is passed on', () =>
  assert.equal(find(s(R, '❯ ', R, '  ⚠ Usage limit reached · limit resets 3:50pm', ...FOOT)).alert, 'Usage limit reached · limit resets 3:50pm'));
test('a short conversation, with blank rows under the footer', () => assert.equal(find(s('hi', R, '❯ ', R, ...FOOT, '', '', '')).top, 1));
test('running agents under the input', () => assert.equal(find(s(R, '❯ ', R, ...FOOT, '  ● main', '  ◯ general-purpose  37s')).top, 0));
test('typed text keeps the terminal whole', () => {
  assert.equal(find(s(R, { text: '❯ hello', typed: true }, R, ...FOOT)), null);
  assert.equal(find(s(R, { text: '❯ one', typed: true }, '  two', R, ...FOOT)), null);
});
test('questions and menus keep the terminal whole', () => {
  assert.equal(find(s('text', R, ' Do you want to proceed?', ' ❯ 1. Yes', '   2. No', '', ' Esc to cancel')), null);
  assert.equal(find(s(R, '❯ ', R, '❯ 1. Yes', '  2. No')), null);
  assert.equal(find(s(R, '❯ ', R, 'later', R, ' Select model', ' ❯ 1. Opus')), null);
});
test('no input at all', () => { assert.equal(find(s('$ ls', 'a b')), null); assert.equal(find([]), null); });
test('a rule in the conversation is not the input', () => assert.equal(find(s('before', R, 'after')), null));

const cell = o => ({ getChars: () => o.c ?? 'a', isDim: () => !!o.dim, isInverse: () => !!o.inv, isFgPalette: () => o.fg !== undefined, getFgColor: () => o.fg ?? -1 });
test('typed text against suggestions', () => {
  for (const o of [{}, { fg: 153 }]) assert.equal(isTyped(cell(o)), true);
  for (const o of [{ c: ' ' }, { dim: 1 }, { inv: 1 }, { fg: 246 }]) assert.equal(isTyped(cell(o)), false);
});
