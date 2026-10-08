const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const tools = require('node:module').createRequire(path.join(process.env.LIME_AUTH_TOOLS || path.join(os.tmpdir(), 'lime-auth-tools'), 'package.json'));
const { Miniflare } = tools('miniflare');
const { chromium } = tools('playwright');
const root = path.resolve(__dirname, '../..');

test('browser: register, save preference, restore on another device, logout', async t => {
  const mf = new Miniflare({ modules: true, scriptPath: path.join(root, '_worker.js'),
    compatibilityDate: '2026-08-06', compatibilityFlags: ['nodejs_compat'], d1Databases: ['DB'] });
  t.after(() => mf.dispose());
  const db = await mf.getD1Database('DB');
  await db.exec(fs.readFileSync(path.join(root, 'migrations/0001_accounts.sql'), 'utf8').replace(/\r?\n/g, ' '));
  await db.exec(fs.readFileSync(path.join(root, 'migrations/0002_indicators.sql'), 'utf8').replace(/\r?\n/g, ' '));
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true });
  t.after(() => browser.close());
  async function device(width) {
    const context = await browser.newContext({ viewport: { width, height: 900 } });
    await context.route('**/*', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.origin !== 'https://lime.test') return route.abort();
      if (url.pathname.startsWith('/api/account/')) {
        const response = await mf.dispatchFetch(request.url(), { method: request.method(), headers: await request.allHeaders(),
          ...(request.postData() ? { body: request.postData() } : {}) });
        return route.fulfill({ status: response.status, headers: Object.fromEntries(response.headers), body: await response.text() });
      }
      const relative = url.pathname === '/data/' ? 'data/index.html' : decodeURIComponent(url.pathname).slice(1);
      const file = path.resolve(root, relative);
      if (!file.startsWith(root + path.sep) || !fs.existsSync(file)) return route.fulfill({ status: 404, body: '' });
      const types = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css', '.png': 'image/png' };
      return route.fulfill({ contentType: types[path.extname(file)] || 'text/plain', body: fs.readFileSync(file) });
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto('https://lime.test/data/');
    await page.evaluate(() => window.LimeAccount.ready);
    return { page, errors };
  }
  const first = await device(1440);
  const page = first.page;
  await page.locator('#account-open').click();
  await page.screenshot({ path: path.join(os.tmpdir(), 'lime-account-desktop.png') });
  await page.locator('#account-username').fill('browseruser');
  await page.locator('#account-password').fill('browser-test-password-only');
  await page.locator('button[value=register]').click();
  await page.waitForFunction(() => window.LimeAccount?.user?.username === 'browseruser');
  await page.locator('#global-interval').selectOption('15');
  await page.waitForFunction(() => document.getElementById('account-status').textContent === '配置已同步到云端');
  const stored = await db.prepare('SELECT value FROM preferences').first();
  assert.equal(JSON.parse(stored.value).interval, '15');
  await page.locator('[data-view=multi]').click();
  await page.locator('#pine-code-editor').evaluate(element => { element.open = true; });
  await page.locator('#pine-name').fill('Cloud private indicator');
  await page.locator('#pine-save').click();
  await page.waitForFunction(() => document.getElementById('pine-status').textContent.includes('已保存到你的账号'));
  assert.equal((await db.prepare('SELECT name FROM indicators').first()).name, 'Cloud private indicator');
  await page.waitForFunction(() => window.LimePine.hydrated);
  await page.locator('#pine-code-editor').evaluate(element => { element.open = true; });
  await page.locator('#pine-stack-add').click();
  await page.locator('#pine-basic-editor').evaluate(element => { element.open = true; });
  await page.locator('#pine-basic-type').selectOption('sma');
  await page.locator('#pine-period-0').fill('37');
  await page.locator('#pine-color-0').fill('#ff0000');
  await page.locator('#pine-basic-add').click();
  await page.locator('#pine-run').click();
  await page.waitForFunction(() => document.getElementById('account-status').textContent === '配置已同步到云端');
  const config = JSON.parse((await db.prepare('SELECT value FROM preferences').first()).value).pinePreferences;
  assert.equal(config.stack.length, 2);
  assert.equal(config.multi.length, 2);
  assert.equal(config.ranking.length, 2);
  assert.equal(config.stack[1].basic.periods[0], 37);
  assert.equal(config.stack[1].basic.colors[0], '#ff0000');
  assert.deepEqual(Object.keys(config).sort(), ['multi', 'ranking', 'stack', 'version']);
  assert.ok(config.stack.every(item => !('plots' in item) && !('data' in item)));

  const second = await device(390);
  await second.page.locator('#account-open').click();
  await second.page.screenshot({ path: path.join(os.tmpdir(), 'lime-account-mobile.png') });
  await second.page.locator('#account-username').fill('browseruser');
  await second.page.locator('#account-password').fill('browser-test-password-only');
  await second.page.locator('button[value=login]').click();
  await second.page.waitForFunction(() => window.LimeAccount?.user?.username === 'browseruser');
  assert.equal(await second.page.locator('#global-interval').inputValue(), '15');
  await second.page.waitForFunction(() => window.LimePine?.hydrated);
  const restored = await second.page.evaluate(() => ({stack: LimePine.stack, multi: LimePine.applied, ranking: LimePine.ranking.scripts}));
  assert.deepEqual(restored, { stack: config.stack, multi: config.multi, ranking: config.ranking });
  await second.page.locator('[data-view=multi]').click();
  await second.page.locator('#pine-code-editor').evaluate(element => { element.open = true; });
  await second.page.waitForFunction(() => window.LimePine.library.length === 1);
  await second.page.locator('#pine-library').selectOption({ label: 'Cloud private indicator' });
  assert.match(await second.page.locator('#pine-source').inputValue(), /ta.ema/);
  await second.page.locator('#account-open').click();
  await second.page.locator('#account-logout').click();
  await second.page.waitForFunction(() => window.LimeAccount && !window.LimeAccount.user && document.getElementById('account-open').textContent === '登录');
  assert.equal(await second.page.locator('#global-interval').inputValue(), '1');
  assert.deepEqual(first.errors, []);
  assert.deepEqual(second.errors, []);
});
