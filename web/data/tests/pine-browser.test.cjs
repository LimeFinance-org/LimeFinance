// SPDX-License-Identifier: AGPL-3.0-only
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const tools = require('node:module').createRequire(path.join(process.env.LIME_AUTH_TOOLS || path.join(os.tmpdir(), 'lime-auth-tools'), 'package.json'));
const { chromium } = tools('playwright');
const root = path.resolve(__dirname, '../..');

test('Pine browser: isolated runtime, six charts and cached Top20 up/down indicators', { timeout: 180000 }, async t => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true });
  t.after(() => browser.close());
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
  const symbols = ['BTCUSDT', ...Array.from({length:38}, (_, i) => `COIN${i}USDT`), '4USDT'];
  await context.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.hostname === 'fapi.binance.com') {
      if (url.pathname.endsWith('/exchangeInfo')) return route.fulfill({ json: { symbols: symbols.map(symbol => ({ symbol, status: 'TRADING', contractType: 'PERPETUAL', quoteAsset: 'USDT', baseAsset: symbol.slice(0,-4), onboardDate: 1500000000000 })) } });
      if (url.pathname.endsWith('/ticker/24hr')) return route.fulfill({ json: symbols.map((symbol, i) => ({ symbol, priceChangePercent: String(i<20 ? 20-i : -(i-19)), lastPrice: '100', quoteVolume: '100000000' })) });
      if (url.pathname.endsWith('/klines')) {
        const step = ({ '1m': 60000, '3m': 180000, '5m': 300000, '15m': 900000, '1h': 3600000, '4h': 14400000, '1d': 86400000 })[url.searchParams.get('interval')] || 60000;
        const end = Number(url.searchParams.get('endTime') || 1788998400000);
        return route.fulfill({ json: Array.from({ length: 1000 }, (_, i) => {
          const at = Math.floor(end / step) * step - (1000 - i) * step;
          const v = 100 + Math.sin(at / step / 7) * 5;
          return [at, `${v}`, `${v + 2}`, `${v - 2}`, `${v + 1}`, '500', at + step - 1];
        }) });
      }
    }
    if (url.origin !== 'https://lime.test') return route.abort();
    if (url.pathname === '/api/account/me') return route.fulfill({ json: { user: null } });
    const file = path.resolve(root, url.pathname === '/data/' ? 'data/index.html' : decodeURIComponent(url.pathname).slice(1));
    if (!file.startsWith(root + path.sep) || !fs.existsSync(file) || !fs.statSync(file).isFile()) return route.fulfill({ status: 404, body: '' });
    const types = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css', '.png': 'image/png' };
    return route.fulfill({ contentType: types[path.extname(file)] || 'text/plain', body: fs.readFileSync(file) });
  });
  const page = await context.newPage();
  const errors = [];
  const tvRequests = [];
  page.on('request', request => { if (/tradingview\.com/.test(request.url())) tvRequests.push(request.url()); });
  page.on('pageerror', error => errors.push(error.message));
  await page.goto('https://lime.test/data/');
  await page.waitForFunction(() => window.LimePine);
  assert.equal(await page.locator('input[type=file]').count(), 0);
  await page.locator('[data-view=multi]').click();
  await page.locator('#pine-code-editor').evaluate(element => { element.open = true; });
  await page.waitForFunction(() => window.LimePine.cards.length === 6 && !window.LimePine.running, { timeout: 30000 });
  console.log(await page.locator('#pine-status').innerText(), await page.locator('#pine-grid .pine-caption').allTextContents());
  assert.equal(await page.locator('#pine-grid .pine-card[data-pine-state=ready]').count(), 6);
  assert.ok(await page.evaluate(() => window.LimePine.cards.every(c => c.studies.length === 0)));
  assert.equal(await page.locator('#multi-grid').isVisible(), false);
  const anchor = await page.evaluate(() => {
    const c = window.LimePine.cards[0]; const r = c.chart.timeScale().getVisibleLogicalRange();
    return (c.data.length - 1 - r.from) / (r.to - r.from);
  });
  assert.ok(Math.abs(anchor - .8) < .01, `latest bar at ${anchor}`);
  await page.screenshot({ path: path.join(os.tmpdir(), 'lime-pine-desktop.png') });
  assert.equal(await page.getByRole('button', { name: '更多历史' }).count(), 0);
  assert.equal(await page.getByRole('button', { name: '适应全部' }).count(), 0);
  await page.evaluate(() => {
    const card = window.LimePine.cards[0];
    const range = card.chart.timeScale().getVisibleLogicalRange();
    card.allowAutoHistory = true;
    card.chart.timeScale().setVisibleLogicalRange({ from: -40, to: range.to - 40 });
  });
  await page.waitForFunction(() => !window.LimePine.running);
  assert.ok(await page.evaluate(() => window.LimePine.cards[0].data.length > 1000));
  const numerical = await page.evaluate(async () => {
    const { executePine } = await import('/data/pine/runtime.mjs');
    const data = window.LimePine.cards[0].data.slice(-100);
    const result = await executePine('//@version=6\nindicator("Test")\nplot(ta.sma(close, 5), "SMA")', data, 'BTCUSDT', '1');
    return { expected: data.slice(-5).reduce((sum, bar) => sum + bar.close, 0) / 5, actual: result.plots[0].data.at(-1).value };
  });
  assert.ok(Math.abs(numerical.expected - numerical.actual) < 1e-8);
  const legacyWaveTrend = await page.evaluate(async () => {
    const { executePine } = await import('/data/pine/runtime.mjs?v=20260910-legacy-pine');
    const source = `//
// @author LazyBear
//
study(title="WaveTrend [LazyBear]", shorttitle="WT_LB")
n1 = input(10, "Channel Length")
n2 = input(21, "Average Length")
obLevel1 = input(60, "Over Bought Level 1")
obLevel2 = input(53, "Over Bought Level 2")
osLevel1 = input(-60, "Over Sold Level 1")
osLevel2 = input(-53, "Over Sold Level 2")
ap = hlc3
esa = ema(ap, n1)
d = ema(abs(ap - esa), n1)
ci = (ap - esa) / (0.015 * d)
tci = ema(ci, n2)
wt1 = tci
wt2 = sma(wt1, 4)
plot(0, color=gray)
plot(obLevel1, color=red)
plot(osLevel1, color=green)
plot(obLevel2, color=red, style=3)
plot(osLevel2, color=green, style=3)
plot(wt1, color=green)
plot(wt2, color=red, style=3)
plot(wt1-wt2, color=blue, style=area, transp=80)`;
    return executePine(source, window.LimePine.cards[0].data.slice(-200), 'BTCUSDT', '1');
  });
  assert.equal(legacyWaveTrend.plots.length, 8);
  assert.ok(legacyWaveTrend.plots.every(plot => plot.data.some(point => Number.isFinite(point.value))));
  const isolated = await page.evaluate(() => new Promise(resolve => {
    const frame = document.createElement('iframe'); frame.sandbox = 'allow-scripts'; frame.hidden = true; frame.src = '/data/pine/runner.html';
    const listener = event => {
      if (event.source !== frame.contentWindow || event.origin !== 'null') return;
      if (event.data.type === 'pine-ready') frame.contentWindow.postMessage({ type: 'run', id: 'isolation-check', bundle: `self.onmessage = async () => {
        const result = {};
        try { await fetch('https://lime.test/api/account/me'); result.network = true; } catch { result.network = false; }
        try { indexedDB.open('account-data'); result.storage = true; } catch { result.storage = false; }
        result.document = typeof document; self.postMessage(result);
      };` }, '*');
      if (event.data.type === 'pine-result') { window.removeEventListener('message', listener); frame.remove(); resolve(event.data.result); }
    };
    window.addEventListener('message', listener); document.body.append(frame);
  }));
  assert.deepEqual(isolated, { network: false, storage: false, document: 'undefined' });
  const aborted = await page.evaluate(async () => {
    const { executePine } = await import('/data/pine/runtime.mjs'); const controller = new AbortController();
    const promise = executePine('//@version=6\nindicator("Test")\nplot(close)', window.LimePine.cards[0].data, 'BTCUSDT', '1', controller.signal);
    controller.abort(); try { await promise; return false; } catch (error) { return error.name === 'AbortError'; }
  });
  assert.equal(aborted, true);
  await page.locator('#pine-name').fill('Private test SMA');
  await page.locator('#pine-save').click();
  assert.match(await page.locator('#pine-status').innerText(), /已保存到本机/);
  if (process.env.LIME_PINE_TEST_SOURCE) {
    await page.locator('#pine-source').fill(fs.readFileSync(process.env.LIME_PINE_TEST_SOURCE, 'utf8'));
    await page.locator('#pine-run').click();
    await page.waitForFunction(() => !window.LimePine.running);
    assert.equal(await page.locator('#pine-grid .pine-card[data-pine-state=ready]').count(), 6);
    assert.ok(await page.evaluate(() => window.LimePine.cards.every(c => c.studies.length >= 2)));
  }
  await page.locator('#pine-source').fill('//@version=6\nindicator("Unsupported")\nplot(request.security("BINANCE:BTCUSDT", "D", close))');
  await page.locator('#pine-stack-add').click();
  await page.locator('#pine-run').click();
  await page.waitForFunction(() => !window.LimePine.running);
  assert.equal(await page.locator('#pine-grid .pine-card[data-pine-state=error]').count(), 6);
  assert.match(await page.locator('#pine-grid .pine-caption').first().innerText(), /request/);
  assert.ok(await page.evaluate(() => window.LimePine.cards.every(c => c.studies.length === 0)));
  await page.locator('#pine-library').selectOption({ label: 'Private test SMA' });
  await page.locator('#pine-stack-clear').click();
  await page.locator('#pine-run').click();
  await page.waitForFunction(() => !window.LimePine.running);
  assert.equal(await page.locator('#pine-grid .pine-card[data-pine-state=ready]').count(), 6);
  assert.equal(await page.locator('#pine-apply-ranking').count(), 0);
  await page.evaluate(() => window.dispatchEvent(new Event('lime-pine-show-ranking')));
  await page.waitForFunction(() => window.LimePine.ranking.cards.size === 20 && !window.LimePine.ranking.running);
  assert.equal(await page.locator('#pine-ranking-gainers .pine-card[data-pine-state=ready]').count(), 20);
  assert.equal(await page.locator('#overview-view .overview-layout').isVisible(), false);
  const rankCard = page.locator('#pine-ranking-gainers .pine-card').first();
  assert.deepEqual(await rankCard.locator('[data-role=rank-interval]').allTextContents(), ['1m', '3m', '5m', '15m', '1d']);
  assert.equal(await rankCard.locator('[data-role=rank-multi]').textContent(), '多周期');
  assert.doesNotMatch(await rankCard.locator('header strong').innerText(), /·/);
  await rankCard.locator('[data-role=rank-interval][data-rank-interval="3"]').click();
  await page.waitForFunction(() => [...window.LimePine.ranking.cards.values()].some(card => card.interval === '3' && card.root.dataset.pineState === 'ready') && !window.LimePine.ranking.running);
  const rankSymbol = await page.evaluate(() => [...window.LimePine.ranking.cards.values()][0].symbol);
  await rankCard.locator('[data-role=rank-multi]').click();
  await page.waitForFunction(() => document.getElementById('multi-view').classList.contains('is-active'));
  assert.equal(await page.locator('#multi-symbol').inputValue(), rankSymbol);
  await page.evaluate(() => window.dispatchEvent(new Event('lime-pine-show-ranking')));
  await page.waitForFunction(() => document.getElementById('overview-view').classList.contains('is-active'));
  await page.evaluate(() => { window.rankChartRefs = [...window.LimePine.ranking.cards.values()].map(card => card.chart); });
  await page.locator('#ranking-toggle').click();
  await page.waitForFunction(() => window.LimePine.ranking.cards.size === 40 && !window.LimePine.ranking.running);
  assert.equal(await page.locator('#pine-ranking-losers .pine-card[data-pine-state=ready]').count(), 20);
  assert.equal(await page.locator('#pine-ranking-gainers').isVisible(), false);
  await page.locator('#ranking-toggle').click();
  assert.ok(await page.evaluate(() => window.rankChartRefs.every(chart => [...window.LimePine.ranking.cards.values()].some(card => card.chart === chart))));
  assert.ok(await page.evaluate(() => [...window.LimePine.ranking.cards.values()].every(card => card.studies.length === 2 && card.source === window.LimePine.ranking.source)));
  await page.screenshot({ path: path.join(os.tmpdir(), 'lime-pine-top20-desktop.png') });
  await page.locator('#global-interval').selectOption('5');
  await page.waitForFunction(() => !window.LimePine.ranking.running && window.LimePine.ranking.cards.size === 20);
  assert.ok(await page.evaluate(() => [...window.LimePine.ranking.cards.values()].every(card => card.interval === '5' && card.root.dataset.pineState === 'ready')));
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: path.join(os.tmpdir(), 'lime-pine-top20-mobile.png') });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  await page.locator('[data-view=multi]').click();
  await page.waitForFunction(() => document.getElementById('multi-view').classList.contains('is-active'));
  await page.locator('#pine-code-editor').evaluate(element => { element.open = true; });
  await page.locator('#pine-stack-clear').click();
  await page.evaluate(() => window.dispatchEvent(new Event('lime-pine-show-ranking')));
  await page.waitForFunction(() => !window.LimePine.ranking.running);
  assert.ok(await page.evaluate(() => [...window.LimePine.ranking.cards.values()].every(c => c.studies.length === 0)));
  await page.locator('[data-view=multi]').click();
  await page.locator('#pine-code-editor').evaluate(element => { element.open = true; });
  assert.equal(await page.locator('#pine-source').isVisible(), true);
  await page.locator('#pine-basic-editor').evaluate(element => { element.open = true; });
  await page.locator('#pine-basic-type').selectOption('sma');
  await page.locator('#pine-period-0').fill('37');
  await page.locator('#pine-color-0').fill('#ff0000');
  await page.locator('#pine-basic-add').click();
  await page.locator('#pine-basic-type').selectOption('rsi');
  await page.locator('#pine-period-0').fill('17');
  await page.locator('#pine-color-0').fill('#00ffff');
  await page.locator('#pine-basic-add').click();
  await page.locator('#pine-run').click();
  await page.waitForFunction(() => !window.LimePine.running);
  assert.ok(await page.evaluate(() => window.LimePine.cards.every(c => c.studies.length === 2 && c.chart.panes().length === 2)));
  assert.ok(await page.evaluate(() => window.LimePine.cards[0].studies.some(series => series.options().color === '#ff0000')));
  assert.ok(await page.evaluate(() => window.LimePine.cards.every(c => c.legendEntries.length === 2 && !c.legend.hidden && c.studies.every(series => series.options().lastValueVisible === false))));
  await page.locator('#pine-library').selectOption('');
  await page.locator('#pine-name').fill('Second Pine');
  await page.locator('#pine-source').fill('//@version=6\nindicator("Another", overlay=true)\nplot(ta.sma(close, 7), "Other", color.blue)');
  await page.locator('#pine-stack-add').click();
  await page.locator('#pine-run').click();
  await page.waitForFunction(() => !window.LimePine.running);
  assert.ok(await page.evaluate(() => window.LimePine.cards.every(c => c.studies.length === 3)));
  await page.locator('[data-view=watch]').click();
  await page.waitForFunction(() => window.LimePine.watch.cards.size > 0 && !window.LimePine.watch.running);
  assert.ok(await page.evaluate(() => [...window.LimePine.watch.cards.values()].every(c => c.data.length === 1000 && c.studies.length === 3)));
  await page.locator('#watch-grid select[aria-label="自选周期"]').first().selectOption('60');
  await page.waitForFunction(() => !window.LimePine.watch.running);
  assert.equal(await page.locator('#watch-grid select[aria-label="自选周期"]').first().inputValue(), '60');
  await page.locator('[data-view=multi]').click();
  await page.waitForFunction(() => !window.LimePine.running);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: path.join(os.tmpdir(), 'lime-pine-mobile.png') });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  assert.deepEqual(errors, []);
  assert.deepEqual(tvRequests, []);
  assert.equal(await page.locator('iframe[sandbox="allow-scripts"]').count(), 0);
});
