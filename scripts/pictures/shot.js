// Takes the README pictures from a demo board (scripts/demo_home.py DIR --live, run from a core copy).
// node shot.js BASE PASSWORD BUSY_SESSION_ID OUT_DIR — in the Playwright image, with the host network.
const { chromium } = require('playwright');
const [base, pass, busy, out] = process.argv.slice(2);
(async () => {
  const browser = await chromium.launch();
  const ctx = (w, h) => browser.newContext({ viewport: { width: w, height: h }, deviceScaleFactor: 1,
    httpCredentials: { username: 'demo', password: pass }, colorScheme: 'dark' });
  const errors = [];
  let c = await ctx(1440, 900); let p = await c.newPage();
  p.on('pageerror', e => errors.push(String(e)));
  await p.goto(base + '/?s=' + busy); await p.waitForTimeout(3500);
  await p.screenshot({ path: out + '/workspace.png' });
  await p.click('#panel-open'); await p.waitForTimeout(800);
  await p.click('#tab-diff'); await p.waitForTimeout(1500);
  await p.screenshot({ path: out + '/changes.png' });
  await p.goto(base + '/board'); await p.waitForTimeout(1500);
  await p.screenshot({ path: out + '/board.png', fullPage: true });
  await c.close();
  c = await ctx(390, 844); p = await c.newPage();
  p.on('pageerror', e => errors.push(String(e)));
  await p.goto(base + '/'); await p.waitForTimeout(2500);
  await p.screenshot({ path: out + '/phone.png' });
  await c.close(); await browser.close();
  console.log('page errors:', JSON.stringify(errors));
})();
