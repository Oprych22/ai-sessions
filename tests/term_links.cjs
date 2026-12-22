const test = require('node:test'), assert = require('node:assert');
const { pathAt } = require('../static/term-links.js').termLinks;
const at = (row, word) => pathAt(row, row.indexOf(word) + 1);

test('a Markdown path under the pointer', () => {
  assert.equal(at('● Proposed lines in docs/projects-first-pass.md (committed)', 'docs/'), 'docs/projects-first-pass.md');
  assert.equal(at('see /srv/code/x/README.md.', 'README'), '/srv/code/x/README.md');
  assert.equal(at('  ⎿  Updated `DESIGN.md`, then', 'DESIGN'), 'DESIGN.md');
  assert.equal(at('open **notes.markdown**:', 'notes'), 'notes.markdown');
  assert.equal(at('at docs/plan.md:12 now', 'plan'), 'docs/plan.md');
  assert.equal(at('(~/code/a/b.md)', 'code'), '~/code/a/b.md');
});
test('the very first and last columns of a word count', () => {
  const row = 'x docs/a.md y';
  assert.equal(pathAt(row, 2), 'docs/a.md');
  assert.equal(pathAt(row, 10), 'docs/a.md');
  assert.equal(pathAt(row, 1), null);
});
test('anything else is left to Claude', () => {
  assert.equal(at('edit app.py now', 'app'), null);
  assert.equal(at('https://example.com/a.md', 'example'), null);
  assert.equal(at('a .md file', '.md'), null);
  assert.equal(at('README.md', 'README'), 'README.md');
  assert.equal(pathAt('', 0), null);
  assert.equal(pathAt('abc.md', 9), null);
});
