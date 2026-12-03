// What a person's phone does when Fidem opens INSIDE Telegram: a signed initData,
// nothing (or something stale) in localStorage. Counts every failed API call.
const { chromium } = require('playwright');
const crypto = require('crypto');
const fs = require('fs');
const U = JSON.parse(fs.readFileSync(__dirname + '/users.json'));
const APP = 'http://127.0.0.1:18101', API = 'http://127.0.0.1:18100/api';
const BOT = '123456:QA-FAKE-BOT-TOKEN-FOR-INITDATA';
const initData = (id, name) => {
  const p = { auth_date: String(Math.floor(Date.now() / 1000)), query_id: 'AAQA' + id, user: JSON.stringify({ id, first_name: name, language_code: 'uz' }) };
  const check = Object.keys(p).sort().map((k) => `${k}=${p[k]}`).join('\n');
  const secret = crypto.createHmac('sha256', 'WebAppData').update(BOT).digest();
  p.hash = crypto.createHmac('sha256', secret).update(check).digest('hex');
  return new URLSearchParams(p).toString();
};
(async () => {
  let ok = true;
  const check = (n, c, extra = '') => { console.log((c ? 'PASS ' : 'FAIL ') + n + (extra ? '  ' + extra : '')); if (!c) ok = false; };
  const b = await chromium.launch();
  const open = async (label, path, { token, tgid, name }) => {
    const ctx = await b.newContext({ viewport: { width: 390, height: 844 } });
    const page = await ctx.newPage();
    const failed = [];
    page.on('response', (r) => { if (r.status() >= 400 && r.url().includes('18100')) failed.push(`${r.status()} ${r.request().method()} ${r.url().replace('http://localhost:18100/api', '').split('?')[0]}`); });
    page.on('pageerror', (e) => failed.push('PAGEERROR ' + e.message));
    const nav = [];
    page.on('framenavigated', (f) => { if (f === page.mainFrame()) nav.push(new URL(f.url()).pathname); });
    await page.addInitScript(([t, data]) => {
      // seed the device ONCE (a real phone's storage is not rewritten on every page load)
      if (!sessionStorage.getItem('qa_seeded')) {
        sessionStorage.setItem('qa_seeded', '1');
        if (t) localStorage.setItem('fidem_token', t);
        localStorage.setItem('fidem_lang', 'uz');
      }
      window.Telegram = { WebApp: { initData: data, ready() {}, expand() {}, setHeaderColor() {}, setBackgroundColor() {}, enableClosingConfirmation() {}, HapticFeedback: null, colorScheme: 'light' } };
    }, [token || '', initData(tgid, name)]);
    await page.goto(APP + path, { waitUntil: 'networkidle' }).catch(() => {});
    await page.waitForTimeout(6000);
    const state = await page.evaluate(() => ({ url: location.pathname, token: !!localStorage.getItem('fidem_token'), text: ((document.body && document.body.innerText) || '').slice(0, 80).replace(/\n/g, ' | ') })).catch((e) => ({ url: 'EVAL-FAILED ' + e.message.slice(0, 60), token: false, text: '' }));
    console.log(`--- ${label}: failed calls=${failed.length} ${JSON.stringify(failed.slice(0, 6))}\n    navigations=${JSON.stringify(nav.slice(0, 10))} (${nav.length} total) final=${JSON.stringify(state)}`);
    await ctx.close();
    return { failed, state, nav };
  };

  // a brand-new Telegram person, nothing stored, opened straight on /messages (e.g. from a bot button)
  let r = await open('A. new person, deep link /messages', '/messages', { tgid: 5550001, name: 'Yangi' });
  check('A: no failed API calls', r.failed.length === 0, JSON.stringify(r.failed));
  check('A: signed in and stays signed in', r.state.token);

  // returning person with a valid session
  const ret = await (await fetch(API + '/qa/telegram-user', { method: 'POST' })).json();
  r = await open('B. returning person, valid token, deep link /messages', '/messages', { token: ret.token, tgid: 5550002, name: 'Qaytgan' });
  check('B: no failed API calls', r.failed.length === 0, JSON.stringify(r.failed));

  // stale token: the account behind it is gone (deleted, or demo clean-up), but Telegram can sign the person in again
  const gone = await (await fetch(API + '/qa/telegram-user', { method: 'POST' })).json();
  await fetch(API + '/account/delete', { method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + gone.token }, body: JSON.stringify({ confirm: 'DELETE' }) });
  r = await open('C. stale token (account gone), deep link /messages', '/messages', { token: gone.token, tgid: 5550003, name: 'Eski' });
  check('C: ends signed in with a working token', r.state.token && !r.state.url.startsWith('/auth'), JSON.stringify(r.state));
  // (known: a stale token costs one failed /auth/me and a short /auth -> / hop before Telegram signs the person in again)
  check('C: recovers in a handful of hops, no redirect loop', r.nav.length <= 8 && r.failed.length <= 2, `${r.nav.length} navigations, ${r.failed.length} failed calls`);

  await b.close();
  console.log(ok ? 'ALL PASS' : 'SOME FAILED');
  process.exit(ok ? 0 : 1);
})();
