// SPDX-License-Identifier: Apache-2.0
// node tests/public-site.mjs http://127.0.0.1:PORT
// Check the static overlay and original legal pages together. Never follows outbound links,
// runs the displayed CLI examples or writes to disk. The host must support clean URLs.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { chromium } from "@playwright/test";
import axe from "axe-core";

const base = new URL(process.argv[2]);
const local = url => ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname);
assert(local(base) && /^https?:$/.test(base.protocol), "Use a local preview only");
const notice = "Research preview. Not a medical device. Not for emergencies: patients should call 911.";
const legal = { "/terms": "Terms of use", "/privacy": "Privacy notice", "/acceptable-use": "Acceptable use policy" };
const paths = ["/", ...Object.keys(legal)];
const original = readFileSync(new URL("../../web/index.html", import.meta.url), "utf8");
const originalFigure = original.slice(original.indexOf('<figure class="decision"'), original.indexOf("</figure>"));
const issues = new Set();
const destinations = new Map();
const links = new Set();
let scans = 0;

function checkDemo(source, commands) {
  // The exact values in web/index.html are tied to the bundled offline demo by test_agent_provider.py.
  const example = source.slice(source.indexOf('<figure class="decision"'), source.indexOf("</figure>"));
  for (const pattern of [
    /mendari\/portal-message-agent \S+ · offline mock agent/, /<blockquote>“.+?”<\/blockquote>/,
    /<div><dt>Request<\/dt><dd>\w+<\/dd><\/div>/, /<div><dt>Urgent symptoms<\/dt><dd>\w+<\/dd><\/div>/,
    /<span class="chip chip-review">\w+<\/span>/, /Suggested: [^<]+<\/span>/,
    /<b>[0-9.]+ sure<\/b>/, /Confident \([0-9.]+\)/,
  ]) {
    const expected = originalFigure.match(pattern)?.[0];
    assert(expected && example.includes(expected), "Missing original demo detail " + pattern);
  }
  assert(source.includes('<span class="k">12 / 12</span>'), "Missing bundled example count");
  const lines = commands.flatMap(block => block.replace(/\n$/, "").split("\n"));
  for (const command of [
    "git clone https://github.com/mendari-hq/mendari.git", "cd mendari", "uv sync",
    "uv run mendari test agents/portal-message-agent",
    "uv run mendari eval agents/portal-message-agent --dataset examples",
    "uv run mendari serve",
  ]) assert(lines.includes(command), "Missing quickstart command " + command);
  for (const line of lines) assert.match(line, /^(git|cd|uv|mendari) [^#$]+$/);
}

async function inspect(page, path, width) {
  const response = await page.goto(new URL(path, base).href);
  assert.equal(response.status(), 200, "Page failed to load");
  await page.evaluate(() => document.fonts.ready);
  const data = await page.evaluate(() => {
    const all = selector => Array.from(document.querySelectorAll(selector));
    const ids = all("[id]").map(el => el.id);
    window.scrollTo(100, 0);
    return {
      width: document.documentElement.scrollWidth, offset: window.scrollX, ids,
      inline: all("script, style, [style]").length + all("*").filter(el =>
        el.getAttributeNames().some(name => name.startsWith("on"))).length,
      commands: all("pre").map(el => el.textContent),
      footer: all("nav.foot-links a").map(el => el.getAttribute("href")),
      anchors: all("a[href]").map(el => [el.href, el.rel]),
      levels: all("h1,h2,h3,h4,h5,h6").map(el => Number(el.tagName[1])),
    };
  });
  assert.equal(data.width, width, "Page width exceeds viewport");
  assert.equal(data.offset, 0, "Unexpected horizontal scrolling");
  assert.equal(data.inline, 0, "Scripts or inline styling in static page");
  assert.equal(new Set(data.ids).size, data.ids.length, "Duplicate id");
  assert.deepEqual(data.footer, Object.keys(legal), "Missing ordered footer links");
  assert.equal(data.levels[0], 1);
  assert(data.levels.every((level, index) => !index || level - data.levels[index - 1] <= 1), "Skipped heading level");
  destinations.set(path, new Set(data.ids));
  for (const [href, rel] of data.anchors) {
    const url = new URL(href);
    if (url.origin === base.origin) links.add(href);
    else {
      // The preview may temporarily point Hub links at a separate loopback port.
      assert(local(url) || url.protocol === "https:", "External link must use HTTPS");
      assert.equal(rel, "noopener noreferrer", "Missing external link attributes on " + url.pathname);
    }
  }
  for (const role of ["banner", "main", "contentinfo"]) {
    assert.equal(await page.getByRole(role).count(), 1, "Expected one " + role);
  }
  assert.equal(await page.getByRole("heading", { level: 1 }).count(), 1, "Expected one h1");
  const warning = page.locator(".notice");
  assert(await warning.isVisible() && (await warning.innerText()).trim() === notice, "Preview notice missing");
  if (path === "/") {
    checkDemo(await response.text(), data.commands);
    assert(await page.locator("figure.decision").isVisible(), "Hidden decision example");
    assert.match(await page.locator("figure.decision").innerText(), /Synthetic example\. Not clinically reviewed\. Not for patient care\./);
    assert(await page.locator("span.k").filter({ hasText: "12 / 12" }).isVisible(), "Hidden example count");
  } else {
    assert.equal(await page.title(), legal[path] + " (draft) · Mendari");
    assert.equal(await page.locator("h1").innerText(), legal[path]);
    assert.equal(await page.locator('meta[name="robots"]').getAttribute("content"), "noindex");
    const draft = page.locator("main .draft");
    assert(await draft.isVisible(), "Draft marker missing");
    assert.match(await draft.innerText(), /^Draft, pending legal review\. Not yet in effect\..*not legal advice/);
    assert((await draft.boundingBox()).y < (await page.locator("main h2").first().boundingBox()).y,
      "Draft marker below the first section");
  }
}

async function keyboard(page) {
  await page.keyboard.press("Tab");
  const skip = page.locator("a.skip:focus");
  assert(await skip.isVisible(), "Skip link did not receive first focus");
  const box = await skip.boundingBox();
  assert(box.x >= 0 && box.y >= 0, "Focused skip link offscreen");
  await page.keyboard.press("Enter");
  assert.equal(new URL(page.url()).hash, "#main", "Skip link did not navigate to main");
  await page.keyboard.press("Tab");
  assert(await page.locator("main :focus").count(), "Tab did not continue inside main");
  for (const summary of await page.locator("details > summary").all()) {
    await summary.focus();
    await page.keyboard.press("Enter");
    assert(await summary.evaluate(el => el.parentElement.open), "Cannot open disclosure with Enter");
    await page.keyboard.press("Space");
    assert(await summary.evaluate(el => !el.parentElement.open), "Cannot close disclosure with Space");
  }
}

const browser = await chromium.launch();
try {
  for (const [width, colorScheme, script] of [
    [1440, "light", true], [1440, "dark", true], [820, "light", true], [820, "dark", true],
    [390, "light", true], [390, "dark", true], [320, "light", true], [320, "dark", true],
    [320, "light", false],
  ]) {
    const label = width + " " + colorScheme + (script ? "" : " JS disabled");
    const context = await browser.newContext({
      viewport: { width, height: 800 }, colorScheme, reducedMotion: "reduce", javaScriptEnabled: script,
    });
    await context.route("**/*", route => {
      if (new URL(route.request().url()).origin === base.origin) return route.continue();
      issues.add(label + " blocked non-local asset " + route.request().resourceType());
      return route.abort();
    });
    const before = issues.size;
    for (const path of paths) {
      const page = await context.newPage();
      const issue = detail => issues.add(label + " " + path + " " + detail);
      page.setDefaultTimeout(5000);
      page.on("response", response => {
        if (response.status() >= 400) issue(response.status() + " " + new URL(response.url()).pathname);
      });
      page.on("requestfailed", request => issue("failed asset " + new URL(request.url()).pathname));
      page.on("console", message => { if (message.type() === "error") issue(message.text().slice(0, 220)); });
      try {
        await inspect(page, path, width);
        if (script) {
          // axe runs through Playwright's evaluation context. No page scripts or CSP exceptions.
          await page.evaluate(axe.source);
          const violations = await page.evaluate(async () => {
            const result = await window.axe.run(document, {
              runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
            });
            return result.violations.flatMap(v => v.nodes.map(node => v.id + " " + node.target.join(" ")));
          });
          scans++;
          violations.forEach(issue);
        }
        await keyboard(page);
      } catch (error) {
        issue(error.message);
      } finally {
        await page.close();
      }
    }
    await context.close();
    console.log(label, paths.length, "pages,", issues.size - before, "new findings");
  }
  for (const href of links) {
    const url = new URL(href);
    if (url.pathname === "/.well-known/security.txt") continue;
    const target = destinations.get(url.pathname.replace(/\.html$/, ""));
    if (!target || (url.hash && !target.has(decodeURIComponent(url.hash.slice(1))))) {
      issues.add("Unresolved link " + url.pathname + url.hash);
    }
  }
  console.log("Chromium", browser.version(), scans, "axe scans,", links.size, "local destinations checked");
  for (const issue of issues) console.error(issue);
  if (issues.size) process.exitCode = 1;
} finally {
  await browser.close();
}
