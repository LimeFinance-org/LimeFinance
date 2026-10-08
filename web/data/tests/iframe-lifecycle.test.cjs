"use strict";

// Isolated browser regression: mocked market responses and real local iframe
// documents. Counting widget scripts alone misses browser-triggered reloads.
const assert = require("node:assert/strict");
const http = require("node:http");
const { test } = require("node:test");
const { chromium } = require("playwright");
const { serveSite } = require("./site-server.cjs");

const defaults = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"];
const widgetScript = `(() => {
  const script = document.currentScript;
  const config = JSON.parse(script.textContent);
  const frame = document.createElement('iframe');
  frame.title = config.symbol + ' ' + config.interval;
  frame.src = location.origin + '/__test/widget?' + new URLSearchParams({
    symbol: config.symbol, interval: config.interval,
    studies: (config.studies || []).join(',')
  });
  frame.style.cssText = 'width:100%;height:100%;border:0';
  script.parentElement.appendChild(frame);
})();`;

function makeTickers() {
  return [
    ...Array.from({ length: 22 }, (_, index) => ({
      symbol: `GAIN${String(index + 1).padStart(2, "0")}USDT`,
      priceChangePercent: String(50 - index),
    })),
    ...Array.from({ length: 22 }, (_, index) => ({
      symbol: `LOSS${String(index + 1).padStart(2, "0")}USDT`,
      priceChangePercent: String(-50 + index),
    })),
    ...defaults.map((symbol) => ({ symbol, priceChangePercent: "0" })),
  ].map((row) => ({
    ...row, lastPrice: "100", quoteVolume: "10000000", count: "10000",
    highPrice: "110", lowPrice: "90",
  }));
}

async function createHarness(t) {
  const state = { tickers: makeTickers(), tickerRequests: 0, documents: 0, scripts: 0, failTicker: false };
  const server = http.createServer(async (request, response) => {
    const url = new URL(request.url, "http://localhost");
    if (url.pathname === "/__test/widget") {
      const id = ++state.documents;
      response.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
      response.end(`<!doctype html><html><body><script>window.chartInstanceId=${id}</script>Test widget ${id}</body></html>`);
      return;
    }
    await serveSite(request, response);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => { server.close(resolve); server.closeAllConnections(); }));
  const browser = await chromium.launch({
    headless: true,
    ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}),
  });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 3840, height: 2160 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("https://fapi.binance.com/**", async (route) => {
    if (route.request().url().includes("exchangeInfo")) {
      await route.fulfill({ json: { symbols: state.tickers.map((row) => ({
        symbol: row.symbol, status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT", underlyingType: "COIN",
      })) } });
    } else {
      state.tickerRequests += 1;
      await route.fulfill(state.failTicker ? { status: 503, body: "test outage" } : { json: state.tickers });
    }
  });
  await page.route("https://s3.tradingview.com/**", async (route) => {
    state.scripts += 1;
    await route.fulfill({ contentType: "text/javascript", body: widgetScript });
  });
  // Pause the page clock so batching and 30-second refreshes can be tested
  // deterministically without shortening the production refresh interval.
  const clockStart = new Date();
  await page.clock.install({ time: clockStart });
  await page.clock.pauseAt(new Date(clockStart.getTime() + 10000));
  await page.goto(`http://127.0.0.1:${server.address().port}/data`, { waitUntil: "domcontentloaded" });
  await page.waitForFunction(() => document.getElementById("connection-status").textContent === "币安行情在线");
  async function settle() {
    await page.clock.runFor(5500);
    await page.waitForFunction(() => [...document.querySelectorAll('[data-role="chart-host"]')].every((host) => host.querySelector("iframe")?.contentWindow?.chartInstanceId));
  }
  async function snapshot(selector = "#overview-view .chart-card") {
    return page.locator(selector).evaluateAll((cards) => cards.map((card) => {
      const frame = card.querySelector("iframe");
      return {
        key: card.querySelector('[data-role="chart-host"]').dataset.tvKey,
        instance: frame?.contentWindow?.chartInstanceId,
        order: Number(getComputedStyle(card).order),
        badge: card.querySelector(".rank-badge")?.textContent,
        index: card.dataset.index,
        top: card.getBoundingClientRect().top,
        left: card.getBoundingClientRect().left,
      };
    }));
  }
  async function refresh() {
    const next = state.tickerRequests + 1;
    await page.locator("#refresh-button").click();
    await page.waitForFunction(() => document.getElementById("connection-status").textContent !== "正在刷新币安榜单");
    assert.equal(state.tickerRequests, next);
    await settle();
  }
  await settle();
  t.after(() => assert.deepEqual(errors, [], "No uncaught page errors"));
  return { page, state, settle, snapshot, refresh };
}

function assertRetained(before, after) {
  const beforeIds = new Set(before.map((card) => card.instance));
  for (const card of after) {
    assert.ok(beforeIds.has(card.instance), `iframe ${card.key} must retain its document, not just its DOM node`);
  }
}

test("rank refresh, reorder, entry/exit, lock and failure preserve retained iframe documents", { timeout: 120000 }, async (t) => {
  const h = await createHarness(t);
  const { page, state } = h;
  const initial = await h.snapshot();
  assert.equal(initial.length, 40);
  assert.equal(state.documents, 40);
  for (let repeat = 0; repeat < 3; repeat += 1) {
    await h.refresh();
    assert.equal(state.documents, 40, "An unchanged refresh must not reload any of the 40 iframes");
    assertRetained(initial, await h.snapshot());
  }

  const initialRequests = state.tickerRequests;
  for (let cycle = 0; cycle < 3; cycle += 1) {
    await page.clock.runFor(31000);
    await page.waitForFunction(() => document.getElementById("connection-status").textContent === "币安行情在线");
    await h.settle();
  }
  assert.ok(state.tickerRequests >= initialRequests + 3, "Exercise at least three real timer-triggered refreshes");
  assert.equal(state.documents, 40);

  state.tickers.find((row) => row.symbol === "GAIN20USDT").priceChangePercent = "60";
  await h.refresh();
  assert.equal(state.documents, 40);
  const reordered = await h.snapshot("#gainers-grid .chart-card");
  const visuallyFirst = reordered.sort((a, b) => a.top - b.top || a.left - b.left)[0];
  assert.equal(visuallyFirst.key, "GAIN20USDT|1|");
  assert.equal(visuallyFirst.badge, "01");
  assertRetained(initial, await h.snapshot());

  state.tickers.find((row) => row.symbol === "GAIN21USDT").priceChangePercent = "61";
  await h.refresh();
  assert.equal(state.documents, 41, "Only the new entrant should load");
  const afterEntry = await h.snapshot();
  assertRetained(initial, afterEntry.filter((card) => card.key !== "GAIN21USDT|1|"));
  assert.equal(afterEntry.length, 40);
  assert.ok(!afterEntry.some((card) => card.key === "GAIN19USDT|1|"));

  await page.locator("#lock-button").click();
  assert.equal(await page.locator("#lock-button .lock-closed").isVisible(), true);
  assert.equal(await page.locator("#refresh-button").isVisible(), false);
  assert.equal(await page.locator(".auto-refresh-control").isVisible(), false);
  const lockedRequests = state.tickerRequests;
  const lockedDocuments = state.documents;
  state.tickers.find((row) => row.symbol === "GAIN22USDT").priceChangePercent = "62";
  await page.clock.runFor(31000);
  await h.settle();
  assert.equal(state.tickerRequests, lockedRequests, "Locking pauses automatic and manual ranking refreshes");
  assert.equal(state.documents, lockedDocuments);
  assertRetained(afterEntry, await h.snapshot());
  await page.locator("#lock-button").click();
  assert.equal(await page.locator("#lock-button .lock-open").isVisible(), true);
  assert.equal(await page.locator("#refresh-button").isVisible(), true);
  assert.equal(await page.locator(".auto-refresh-control").isVisible(), true);
  await h.refresh();
  assert.equal(state.documents, 42, "Unlock resumes refresh and loads the new entrant");

  state.failTicker = true;
  const lastGood = await h.snapshot();
  await h.refresh();
  assert.equal(state.documents, 42);
  assertRetained(lastGood, await h.snapshot());
  assert.match(await page.locator("#ranking-status").textContent(), /保留上一份快照/);
  state.failTicker = false;
  await h.refresh();
  assert.equal(state.documents, 42);
});

test("ranking cards expose independent 1m/5m/15m/1h/1d quick intervals", { timeout: 120000 }, async (t) => {
  const h = await createHarness(t);
  const { page, state } = h;
  const firstCard = page.locator("#gainers-grid .chart-card").first();
  const firstSymbol = (await firstCard.locator('[data-role="symbol"]').textContent()).replace(/\.P$/, "");
  const before = await h.snapshot();
  assert.equal(await firstCard.locator('[data-role="rank-interval"]').count(), 5);
  assert.deepEqual(
    await firstCard.locator('[data-role="rank-interval"]').allTextContents(),
    ["1m", "5m", "15m", "1h", "1d"],
  );
  assert.equal(await firstCard.locator('[data-role="rank-interval"].is-active').textContent(), "1m");

  await firstCard.locator('[data-role="rank-interval"][data-rank-interval="5"]').click();
  await h.settle();
  assert.equal(state.documents, 41, "Changing one ranking card only initializes one new widget");
  const after = await h.snapshot();
  const changed = after.find((card) => card.key.startsWith(`${firstSymbol}|`));
  assert.equal(changed.key, `${firstSymbol}|5|`);
  assertRetained(
    before.filter((card) => !card.key.startsWith(`${firstSymbol}|`)),
    after.filter((card) => !card.key.startsWith(`${firstSymbol}|`)),
  );
  const changedCard = page.locator("#gainers-grid .chart-card").filter({ hasText: `${firstSymbol}.P` }).first();
  assert.equal(await changedCard.locator('[data-role="rank-interval"].is-active').textContent(), "5m");

  await h.refresh();
  assert.equal(state.documents, 41, "A ranking refresh preserves the selected card interval");
});

test("view switches, fixed six-chart multi view and watch removal only load affected charts", { timeout: 120000 }, async (t) => {
  const h = await createHarness(t);
  const { page, state } = h;
  const overview = await h.snapshot();
  assert.equal(await page.locator(".site-header > .header-inner > .topbar").count(), 1);
  assert.equal(await page.locator(".topbar > .control-bar").count(), 1);
  assert.equal(await page.locator(".main-shell > .control-bar").count(), 0);
  assert.equal(await page.locator(".pane-header, .pane-rule, .app-footer, .overview-footer").count(), 0);
  assert.equal(await page.locator(".topbar-actions .button-label").count(), 0);
  assert.equal(await page.locator("#fullscreen-button").getAttribute("aria-label"), "进入全屏");
  assert.equal(await page.locator("#refresh-button").getAttribute("aria-label"), "立即刷新榜单");
  await page.locator('[data-view="multi"]').click();
  await h.settle();
  const multi = await h.snapshot(".multi-card");
  assert.equal(multi.length, 6);
  assert.equal(await page.locator("[data-multi-layout]").count(), 0);
  assert.equal(await page.locator("#multi-symbol").getAttribute("type"), "search");
  assert.equal(await page.locator("#multi-symbol-search-toggle").count(), 1);
  assert.equal(state.documents, 46);
  await page.locator('[data-view="watch"]').click();
  await h.settle();
  const watch = await h.snapshot(".watch-card");
  assert.equal(state.documents, 50);
  for (const view of ["overview", "multi", "watch", "overview"]) {
    const viewButton = view === "overview"
      ? page.locator("#ranking-toggle")
      : page.locator(`[data-view="${view}"]`);
    await viewButton.click();
    await h.settle();
  }
  await h.refresh();
  assert.equal(state.documents, 50);
  assertRetained(overview, await h.snapshot());
  assertRetained(multi, await h.snapshot(".multi-card"));
  assertRetained(watch, await h.snapshot(".watch-card"));

  await page.locator('[data-view="multi"]').click();
  const six = await h.snapshot(".multi-card");
  await page.locator('.multi-card[data-index="1"] select').selectOption("30");
  await h.settle();
  assert.equal(state.documents, 51, "Only the edited period reloads");
  const edited = await h.snapshot(".multi-card");
  assert.equal(edited.find((card) => card.index === "1").key, "BTCUSDT|30|");
  assert.equal(edited.find((card) => card.index === "0").key, "BTCUSDT|1|");
  assertRetained(six, edited.filter((card) => card.index !== "1"));
  await h.refresh();
  assert.equal(state.documents, 51, "Hidden overview keeps its iframes during refresh");

  await page.locator('[data-view="watch"]').click();
  await page.locator('.watch-card[data-index="0"] .remove-watch-button').click();
  await h.settle();
  assert.equal(state.documents, 51, "Removing a watch card does not reload survivors");
  assertRetained(watch, await h.snapshot(".watch-card"));
  assert.equal(await page.locator('.watch-card[data-index="0"] .rank-badge').textContent(), "01");
  await page.locator('.watch-card[data-index="0"] .watch-interval-select').selectOption("60");
  await h.settle();
  assert.equal(state.documents, 52);
  const afterEdit = await h.snapshot(".watch-card");
  assert.equal(afterEdit.find((card) => card.index === "0").key, "ETHUSDT|60|");
  assert.equal(afterEdit.find((card) => card.index === "1").key, "SOLUSDT|15|");
  await page.locator("#add-watch-button").click();
  await h.settle();
  assert.equal(state.documents, 53);
  assertRetained(afterEdit, (await h.snapshot(".watch-card")).filter((card) => card.index !== "3"));

  // Duplicate symbol + period slots must keep their own document identities.
  await page.locator('.watch-card[data-index="1"] .watch-symbol-select').selectOption("ETHUSDT");
  await h.settle();
  await page.locator('.watch-card[data-index="1"] .watch-interval-select').selectOption("60");
  await h.settle();
  const duplicates = await h.snapshot(".watch-card");
  assert.equal(duplicates.find((card) => card.index === "0").instance, afterEdit.find((card) => card.index === "0").instance);
  assert.notEqual(duplicates.find((card) => card.index === "0").instance, duplicates.find((card) => card.index === "1").instance);
  const beforeRemove = state.documents;
  const duplicateSurvivor = duplicates.find((card) => card.index === "1").instance;
  await page.locator('.watch-card[data-index="0"] .remove-watch-button').click();
  await h.settle();
  assert.equal(state.documents, beforeRemove);
  assert.equal((await h.snapshot(".watch-card")).find((card) => card.index === "0").instance, duplicateSurvivor);

  await page.locator('[data-view="multi"]').click();
  const beforeDuplicatePeriod = await h.snapshot(".multi-card");
  const beforePeriodEdit = state.documents;
  await page.locator('.multi-card[data-index="0"] select').selectOption("30");
  await h.settle();
  assert.equal(state.documents, beforePeriodEdit + 1);
  assertRetained(beforeDuplicatePeriod, (await h.snapshot(".multi-card")).filter((card) => card.index !== "0"));
});

test("fixed twenty-per-side layout and rapid interval changes do not revive discarded widgets", { timeout: 120000 }, async (t) => {
  const h = await createHarness(t);
  const { page, state } = h;
  const initial = await h.snapshot();
  assert.equal(await page.locator("#density-select").count(), 0);
  assert.equal((await h.snapshot()).length, 40);
  assert.equal(await page.locator("#gainers-grid .chart-card").count(), 20);
  assert.equal(await page.locator("#losers-grid .chart-card").count(), 20);
  assertRetained(initial, await h.snapshot());

  await page.locator("#global-interval").selectOption("60");
  await page.locator("#global-interval").selectOption("240");
  await h.settle();
  const changed = await h.snapshot();
  assert.equal(changed.length, 40);
  assert.ok(changed.every((card) => card.key.endsWith("|240|")));
  assert.equal(await page.locator("#overview-view iframe").count(), 40);
  const loaded = state.documents;
  await h.refresh();
  assert.equal(state.documents, loaded);
  assertRetained(changed, await h.snapshot());
});

test("top ranking toggle preserves charts, viewport layout and selected side", { timeout: 120000 }, async (t) => {
  const h = await createHarness(t);
  const { page, state } = h;
  const initial = await h.snapshot();
  const hiddenViewport = await page.locator('.rank-pane[hidden] iframe').first().boundingBox();
  assert.ok(hiddenViewport && hiddenViewport.width > 0 && hiddenViewport.height > 0,
    "A cached hidden chart retains a real viewport for TradingView autosizing");
  const rankingToggle = page.locator("#ranking-toggle");
  assert.equal((await rankingToggle.textContent()).replace(/\s+/g, ""), "Top20↑↓");
  assert.equal(await page.locator("[data-ranking-side]").count(), 1);
  assert.equal(await rankingToggle.getAttribute("aria-pressed"), "true");
  const paneSurface = await page.locator(".rank-pane").first().evaluate((pane) => {
    const style = getComputedStyle(pane);
    return { border: style.borderWidth, background: style.backgroundColor, shadow: style.boxShadow };
  });
  assert.equal(paneSurface.border, "0px");
  assert.equal(paneSurface.background, "rgba(0, 0, 0, 0)");
  assert.equal(paneSurface.shadow, "none");
  for (const side of ["losers", "gainers", "losers"]) {
    await rankingToggle.click();
    await h.settle();
    assert.equal(await rankingToggle.getAttribute("data-ranking-side"), side);
    assert.equal((await rankingToggle.textContent()).replace(/\s+/g, ""), "Top20↑↓");
    assert.equal(await rankingToggle.locator('[data-ranking-arrow="gainers"]').evaluate((arrow) => arrow.classList.contains("is-active")), side === "gainers");
    assert.equal(await rankingToggle.locator('[data-ranking-arrow="losers"]').evaluate((arrow) => arrow.classList.contains("is-active")), side === "losers");
    assert.equal(await rankingToggle.getAttribute("aria-pressed"), "true");
    assert.equal(await page.locator('.rank-pane:not([hidden])').count(), 1);
    assert.equal(await page.locator('.rank-pane:not([hidden])').getAttribute("data-ranking-panel"), side);
    assert.equal(await page.locator('.rank-pane:not([hidden]) iframe').count(), 20);
    assert.equal(state.documents, 40);
    assertRetained(initial, await h.snapshot());
  }
  await h.refresh();
  assert.equal(state.documents, 40);

  for (const viewport of [{ width: 3840, height: 2160 }, { width: 2733, height: 1537 }, { width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport);
    const layout = await page.evaluate(() => {
      const button = document.getElementById("ranking-toggle");
      const rect = button.getBoundingClientRect();
      const paneRect = document.querySelector(".rank-pane:not([hidden])").getBoundingClientRect();
      const viewRect = document.getElementById("overview-view").getBoundingClientRect();
      const tabs = document.querySelector(".view-tabs").getBoundingClientRect();
      return { left: rect.left, right: rect.right, bottom: rect.bottom,
        paneLeft: paneRect.left, paneRight: paneRect.right, viewLeft: viewRect.left, viewRight: viewRect.right,
        radius: parseFloat(getComputedStyle(button).borderRadius),
        tabRadius: parseFloat(getComputedStyle(button).borderRadius),
        tabsRight: tabs.right,
        pageWidth: document.documentElement.scrollWidth,
        columns: getComputedStyle(document.querySelector(".rank-pane:not([hidden]) .chart-grid")).gridTemplateColumns.split(" ").length,
      };
    });
    assert.ok(layout.radius >= 12);
    assert.ok(layout.left >= 0 && layout.right <= viewport.width && layout.bottom <= viewport.height);
    assert.ok(layout.pageWidth <= viewport.width, `No horizontal page overflow: ${JSON.stringify(viewport)} / ${layout.pageWidth}`);
    assert.ok(layout.tabsRight <= viewport.width);
    assert.ok(Math.abs(layout.paneLeft - layout.viewLeft) < 2 && Math.abs(layout.paneRight - layout.viewRight) < 2,
      "Charts use the full width without reserving a gutter for ranking controls");
    if (viewport.width === 3840) assert.equal(layout.columns, 5);
  }
  await page.setViewportSize({ width: 3840, height: 2160 });
  await page.locator('[data-view="multi"]').click();
  await h.settle();
  assert.equal(await page.locator("#ranking-elevator").count(), 0);
  await rankingToggle.click();
  assert.equal(await rankingToggle.getAttribute("data-ranking-side"), "gainers");
  assert.equal((await rankingToggle.textContent()).replace(/\s+/g, ""), "Top20↑↓");
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.waitForFunction(() => document.getElementById("connection-status").textContent === "币安行情在线");
  await h.settle();
  assert.equal(await page.locator('.rank-pane:not([hidden])').getAttribute("data-ranking-panel"), "losers");
  assert.equal(await page.locator("#ranking-toggle").getAttribute("data-ranking-side"), "gainers");
  assert.equal(await page.locator("#ranking-toggle").getAttribute("aria-pressed"), "true");
});

test("website navigation opens /data with shared naming, correct assets and a return link", { timeout: 120000 }, async (t) => {
  const h = await createHarness(t);
  const { page } = h;
  const origin = new URL(page.url()).origin;

  await page.goto(`${origin}/`, { waitUntil: "domcontentloaded" });
  await page.setViewportSize({ width: 1280, height: 900 });
  assert.equal(await page.locator('#site-header [data-i18n="nav.cta"]').count(), 0);
  const liveLink = page.locator('.story-live-link[href="https://live.limefinance.org/"]');
  assert.equal((await liveLink.textContent()).trim(), "Live直播");
  assert.equal(await liveLink.getAttribute("target"), "_blank");
  assert.equal(await liveLink.getAttribute("rel"), "noopener noreferrer");
  const navLiveLink = page.locator('.desktop-nav a[href="/live"]');
  assert.equal(await navLiveLink.count(), 1);
  assert.equal((await navLiveLink.textContent()).trim(), "Live");
  assert.equal(await page.locator(".site-footer .footer-live").count(), 0);
  assert.equal(await page.locator("#language-toggle .language-icon svg").count(), 1);

  for (const [language, name] of [["zh", "指标数据"], ["en", "TradingData"]]) {
    await page.locator("#language-toggle").click();
    await page.clock.runFor(300);
    await page.locator(`#language-menu [data-lang="${language}"]`).click();
    const link = page.locator('.desktop-nav [data-i18n="nav.tradingData"]');
    assert.equal(await link.textContent(), name);
    assert.equal(await link.evaluate((element) => element.previousElementSibling.dataset.i18n), "nav.live");
    assert.ok(await page.evaluate(() => {
      const links = [...document.querySelectorAll(".desktop-nav .nav-link")].map((item) => item.getBoundingClientRect());
      const actions = document.querySelector(".header-actions").getBoundingClientRect();
      return links.every((box, i) => i === 0 || box.left >= links[i - 1].right) && links.at(-1).right <= actions.left;
    }), "Header links fit on one line without covering the language switch");

    await link.click();
    await page.waitForFunction(() => document.getElementById("connection-status")?.textContent === "币安行情在线");
    await h.settle();
    assert.equal(new URL(page.url()).pathname, "/data");
    assert.equal(await page.title(), `${name} | LimeFinance`);
    assert.equal(await page.locator("#product-name").textContent(), name);
    assert.equal(await page.evaluate(() => document.baseURI), `${origin}/data/`);
    assert.equal(await page.locator("#overview-view iframe").count(), 40);
    assert.equal(await page.locator(".brand-mark img").evaluate((img) => img.complete && img.naturalWidth > 0), true);
    await page.locator("#site-home-link").click();
    await page.waitForFunction(() => document.getElementById("language-toggle"));
  }

  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator("#mobile-toggle").click();
  await page.clock.runFor(300);
  const mobileLink = page.locator('#mobile-panel [data-i18n="nav.tradingData"]');
  assert.equal(await mobileLink.isVisible(), true);
  assert.equal(await mobileLink.textContent(), "TradingData");
  assert.equal(await mobileLink.evaluate((element) => element.previousElementSibling.dataset.i18n), "nav.live");
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  await mobileLink.click();
  await page.waitForFunction(() => document.getElementById("connection-status")?.textContent === "币安行情在线");

  // Reloadable directory and explicit index URLs must both preserve their asset base.
  for (const pathname of ["/data/", "/data/index.html"]) {
    await page.goto(`${origin}${pathname}`, { waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => document.getElementById("connection-status")?.textContent === "币安行情在线");
    assert.equal(await page.evaluate(() => document.baseURI), `${origin}/data/`);
    assert.equal(await page.title(), "TradingData | LimeFinance");
  }
});

test("multi view searches and selects a Binance contract with a fixed six-chart layout", { timeout: 120000 }, async (t) => {
  const h = await createHarness(t);
  const { page, state } = h;
  await page.locator('[data-view="multi"]').click();
  await h.settle();

  const input = page.locator("#multi-symbol");
  const results = page.locator("#multi-symbol-results");
  assert.equal(await page.locator(".multi-card").count(), 6);
  assert.equal(await page.locator("[data-multi-layout]").count(), 0);
  assert.equal(await input.inputValue(), "BTCUSDT");

  await input.fill("ETH");
  assert.equal(await results.isVisible(), true);
  assert.equal(await results.locator('[data-symbol="ETHUSDT"]').count(), 1);
  await results.locator('[data-symbol="ETHUSDT"]').click();
  await h.settle();
  assert.equal(await input.inputValue(), "ETHUSDT");
  assert.equal(await page.locator(".multi-card").count(), 6);
  assert.ok((await page.locator(".multi-card").allTextContents()).every((text) => text.includes("ETHUSDT.P")));
  assert.equal(state.documents, 52, "Changing the selected contract only initializes six new widgets");

  await page.locator("#multi-symbol-search-toggle").click();
  assert.equal(await results.isVisible(), true);
  await page.locator("#multi-symbol-search-toggle").click();
  assert.equal(await results.isVisible(), false);
});
