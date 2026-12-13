// SPDX-License-Identifier: Apache-2.0
// Test only. Run against a production build backed by catalog-fixture.mjs (HUB_LARGE_TABLE=1).
// node tests/measure.mjs http://127.0.0.1:PORT > results.json
import { chromium } from "@playwright/test";

const base = new URL(process.argv[2]);
if (!["127.0.0.1", "localhost"].includes(base.hostname)) throw Error("Use the local synthetic fixture");
const screens = {
  catalog: "/",
  list250: "/?q=load-test",
  table200: "/agents/mendari/portal-message-agent",
};

// This runs from document creation. Measure navigation through the first frame
// with all rows laid out. Includes registry request and SSR, not just DOM cost.
function monitor(screen) {
  const stats = { readyMs: null, lcpMs: null, cls: 0, inpProxyMs: null };
  window.lab = stats;
  function observe(type, each) {
    new PerformanceObserver(list => list.getEntries().forEach(each))
      .observe({ type, buffered: true, durationThreshold: 16 });
  }
  observe("largest-contentful-paint", entry => { stats.lcpMs = entry.startTime; });
  let start = 0, last = 0, score = 0;
  observe("layout-shift", entry => {
    if (entry.hadRecentInput) return;
    const time = entry.startTime;
    if (time - last >= 1000 || time - start >= 5000) {
      start = time;
      score = 0;
    }
    last = time;
    score += entry.value;
    stats.cls = Math.max(stats.cls, score);
  });
  // Fewer than 50 interactions. Event Timing omits events under 16 ms
  // except first-input. A sub-16 value describes the first input only.
  if (screen !== "table200") {
    const record = entry => {
      if (entry.interactionId) stats.inpProxyMs = Math.max(stats.inpProxyMs ?? 0, entry.duration);
    };
    observe("event", record);
    observe("first-input", record);
  }
  const selector = screen === "table200"
    ? "article.markdown tbody > tr:nth-child(200)"
    : 'ul[aria-label="Agents"] > li:nth-child(' + (screen === "list250" ? 250 : 2) + ')';
  function measure() {
    if (document.querySelector(selector)?.getBoundingClientRect().height) {
      requestAnimationFrame(() => { stats.readyMs = performance.now(); });
    } else requestAnimationFrame(measure);
  }
  requestAnimationFrame(measure);
}

async function sample(browser, screen, route) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, colorScheme: "light" });
  try {
    await page.addInitScript(monitor, screen);
    await page.goto(new URL(route, base).href);
    await page.waitForFunction(() => window.lab.readyMs !== null, null, { timeout: 10000 });
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(400);
    if (screen !== "table200") {
      await page.locator('main input[name="q"]').first().click();
      await page.keyboard.type("portal", { delay: 60 });
    }
    await page.waitForTimeout(300);
    return await page.evaluate(() => {
      const nav = performance.getEntriesByType("navigation")[0];
      const initial = performance.getEntriesByType("resource").filter(e => e.startTime <= nav.loadEventEnd);
      const bytes = ext => initial.filter(e => new URL(e.name).pathname.endsWith(ext))
        .reduce((total, e) => total + e.encodedBodySize, 0);
      return { ...window.lab, htmlBytes: nav.encodedBodySize, jsBytes: bytes(".js"), cssBytes: bytes(".css") };
    });
  } finally {
    await page.close();
  }
}

const browser = await chromium.launch();
try {
  const results = { chromium: browser.version(), viewport: "1440x960", screens: {} };
  for (const [screen, route] of Object.entries(screens)) {
    const runs = [];
    for (let n = 0; n < 3; n++) runs.push(await sample(browser, screen, route));
    const median = {};
    for (const key of Object.keys(runs[0])) {
      const values = runs.map(run => run[key]).sort((a, b) => a - b);
      median[key] = values.includes(null) ? null : values[1];
    }
    results.screens[screen] = { median, runs };
  }
  console.log(JSON.stringify(results, null, 2));
} finally {
  await browser.close();
}
