"use strict";

// Optional live smoke check. Uses the real Binance/TradingView endpoints.
// Run separately from the deterministic regression suite; requires network.
const assert = require("node:assert/strict");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { chromium } = require("playwright");
const { serveSite } = require("./site-server.cjs");

async function main() {
  const layoutOnly = process.argv.includes("--layout-only");
  const server = http.createServer(serveSite);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true,
      ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}),
    });
    const page = await browser.newPage({ viewport: { width: 3840, height: 2160 } });
    let tickerResponses = 0;
    let widgetNavigations = 0;
    const failures = [];
    const errors = [];
    page.on("response", (response) => {
      if (response.url().includes("fapi.binance.com/fapi/v1/ticker/24hr") && response.ok()) tickerResponses += 1;
    });
    page.on("framenavigated", (frame) => {
      if (frame.url().includes("/embed-widget/advanced-chart")) widgetNavigations += 1;
    });
    page.on("requestfailed", (request) => {
      if (failures.length < 12) failures.push({ url: request.url().split("?")[0], error: request.failure()?.errorText });
    });
    page.on("pageerror", (error) => { if (errors.length < 12) errors.push({ message: error.message, stack: error.stack?.slice(0, 700) }); });
    await page.goto(`http://127.0.0.1:${server.address().port}/data`, { waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => document.querySelectorAll("#overview-view iframe").length === 40, { }, { timeout: 45000 });
    await page.waitForTimeout(10000);
    await page.evaluate(() => {
      window.__liveChartFrames = [...document.querySelectorAll("#overview-view iframe")].map((element) => ({
        element, window: element.contentWindow,
        key: element.closest('[data-role="chart-host"]').dataset.tvKey,
      }));
    });
    const snapshot = async () => ({
      tickerResponses, widgetNavigations,
      ...(await page.evaluate(() => {
        const baseline = window.__liveChartFrames || [];
        const retained = baseline.filter((entry) => entry.element.isConnected);
        return {
          charts: document.querySelectorAll("#overview-view iframe").length,
          retained: retained.length,
          recreatedBrowsingContexts: retained.filter((entry) => entry.element.contentWindow !== entry.window).map((entry) => entry.key),
          visibleSide: document.querySelector(".rank-pane:not([hidden])").dataset.rankingPanel,
          status: document.getElementById("connection-status").textContent,
        };
      })),
    });
    console.log("Initial:", JSON.stringify(await snapshot()));
    for (const side of ["losers", "gainers", "losers", "gainers"]) {
      await page.locator(`[data-ranking-side="${side}"]`).click();
      await page.waitForTimeout(400);
      assert.equal(
        await page.locator('.rank-pane:not([hidden])').getAttribute("data-ranking-panel"),
        side,
        `Top20 side switch should show ${side}`,
      );
    }
    console.log("After rank switches:", JSON.stringify(await snapshot()));
    for (let cycle = 0; cycle < (layoutOnly ? 0 : 3); cycle += 1) {
      await page.waitForTimeout(25000);
      const result = await snapshot();
      console.log(`Live check ${cycle + 1}:`, JSON.stringify(result));
      assert.deepEqual(result.recreatedBrowsingContexts, [], "Retained charts must not lose their browsing context");
    }
    if (!layoutOnly) assert.ok(tickerResponses >= 3, "Observe at least two automatic refreshes after startup");
    const screenshotPath = path.join(os.tmpdir(), "lime-radar-live-4k.png");
    await page.screenshot({ path: screenshotPath });
    await page.locator('[data-ranking-side="losers"]').click();
    await page.waitForTimeout(15000);
    const dimensions = await page.locator("#overview-view .chart-host").evaluateAll((hosts) => hosts.map((host) => {
      const box = host.getBoundingClientRect();
      const frameBox = host.querySelector("iframe").getBoundingClientRect();
      return { key: host.dataset.tvKey, width: box.width, height: box.height,
        frameWidth: frameBox.width, frameHeight: frameBox.height };
    }));
    assert.ok(dimensions.every((size) => size.width > 0 && size.height > 0
      && Math.abs(size.width - size.frameWidth) < 2 && Math.abs(size.height - size.frameHeight) < 2),
      "Both visible and cached iframe viewports fit their chart hosts");
    console.log("Chart viewport check:", JSON.stringify({ charts: dimensions.length, sample: dimensions[0] }));
    const loserScreenshotPath = path.join(os.tmpdir(), "lime-radar-live-losers-4k.png");
    await page.screenshot({ path: loserScreenshotPath });
    const chartStates = await Promise.all(page.frames()
      .filter((frame) => frame.url().includes("/embed-widget/advanced-chart"))
      .map(async (frame) => {
        try {
          return await frame.evaluate(() => ({
            title: document.title,
            canvases: document.querySelectorAll("canvas").length,
            text: document.body.innerText.replace(/\s+/g, " ").slice(0, 160),
          }));
        } catch (error) { return { error: error.message }; }
      }));
    console.log("Chart render states:", JSON.stringify(chartStates));
    console.log("Screenshots:", JSON.stringify([screenshotPath, loserScreenshotPath]));
    console.log("Page errors:", JSON.stringify(errors));
    console.log("Request failures:", JSON.stringify(failures));
  } finally {
    if (browser) await browser.close();
    await new Promise((resolve) => { server.close(resolve); server.closeAllConnections(); });
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
