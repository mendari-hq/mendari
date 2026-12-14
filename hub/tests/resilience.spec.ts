// SPDX-License-Identifier: Apache-2.0
import { expect, test } from "@playwright/test";

const agent = "/agents/mendari/portal-message-agent";

test("keyboard navigation exposes landmarks and named evidence controls", async ({ page }) => {
  await page.goto("/");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "Skip to content" })).toBeFocused();
  await page.keyboard.press("Enter");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("searchbox")).toBeFocused();
  await page.keyboard.type("portal");
  await Promise.all([
    page.waitForURL(url => url.searchParams.get("q") === "portal", { waitUntil: "load" }),
    page.keyboard.press("Enter"),
  ]);
  await expect(page.getByRole("searchbox")).toHaveValue("portal");
  await expect(page.getByRole("list", { name: "Agents" })).toBeVisible();
  await page.keyboard.press("Control+k");
  await expect(page.getByRole("dialog")).toMatchAriaSnapshot(`
    - dialog "Search and commands":
      - heading "Search and commands" [level=2]
      - button "Close"
      - searchbox "Search the registry or filter commands"
  `);
  await page.keyboard.press("Escape");
  await page.goto(agent + "/evaluation");
  const tree = await page.getByRole("main").ariaSnapshot();
  for (const name of ["Evaluation at a glance", "Signatures", "Critical cases, by configuration", "What these numbers do not show"]) {
    expect(tree).toContain(name);
  }
});

test("core catalog, details and command text work without scripts", async ({ browser }) => {
  const page = await browser.newPage({ javaScriptEnabled: false });
  await page.goto("/");
  await page.getByRole("searchbox").fill("portal");
  await page.getByRole("searchbox").press("Enter");
  await page.getByRole("link", { name: "Portal Message Agent", exact: true }).click();
  await expect(page.locator(".pull")).toContainText("mendari pull");
  await page.getByRole("link", { name: "View evaluation" }).click();
  await expect(page.getByRole("table").first()).toBeVisible();
  await page.close();
});

if (process.env.HUB_SYNTHETIC === "1") {
  test("rare failures and partial evidence are explicit", async ({ page }) => {
    await page.goto("/?q=denied-test");
    await expect(page.getByRole("main").getByRole("alert")).toContainText("Access denied");
    await page.goto("/?q=failure-test");
    await expect(page.getByRole("main").getByRole("alert")).toContainText("Registry temporarily unreachable");
    await page.goto("/agents/sample/partial");
    await expect(page.locator(".facts")).toContainText("Unavailable");
    await expect(page.locator(".published-evals [role=alert]")).toBeVisible();
    await expect(page.locator(".evidence [role=alert]")).toBeVisible();
    await page.goto("/agents/sample/recalled");
    await expect(page.getByRole("main")).toContainText("Every version of this agent is recalled");
    await expect(page.locator(".pull")).toHaveCount(0);
    await page.goto("/agents/sample/unsigned");
    await expect(page.locator(".agent-hero").getByRole("alert")).toContainText("Signature not verified");
    await expect(page.locator(".pull")).toHaveCount(0);
    await page.goto("/publishers/revoked");
    await expect(page.locator(".revoked")).toContainText("Revoked");
    await page.goto("/publishers/empty");
    await expect(page.getByText("No signing keys are listed for this publisher.")).toBeVisible();
  });

  test("slow search shows progress, preserves layout and survives refresh", async ({ page }) => {
    await page.goto("/");
    await page.getByRole("radio", { name: "List view" }).check();
    await page.getByRole("searchbox").fill("slow-test");
    // Playwright waits for the native GET navigation before resolving some
    // locators. Watch the outgoing document for a rendered progress frame.
    let announced = false;
    await page.exposeFunction("progressSeen", () => { announced = true; });
    await page.evaluate(() => {
      const submit = document.querySelector<HTMLButtonElement>("form.search button")!;
      function frame() {
        if (submit.checkVisibility() && submit.getAttribute("aria-live") === "polite" && submit.innerText === "Searching…") {
          (window as unknown as { progressSeen: () => void }).progressSeen();
        } else requestAnimationFrame(frame);
      }
      requestAnimationFrame(frame);
    });
    await page.keyboard.press("Enter");
    await expect.poll(() => announced).toBe(true);
    await expect(page).toHaveURL(/q=slow-test/);
    await page.reload();
    await expect(page.getByRole("radio", { name: "List view" })).toBeChecked();
    await expect(page.getByRole("searchbox")).toHaveValue("slow-test");
    await page.getByRole("radio", { name: "Grid view" }).check();
    await page.reload();
    await expect(page.getByRole("radio", { name: "Grid view" })).toBeChecked();
  });

  test("320 px and equivalent 200% desktop reflow including unbroken tokens", async ({ browser }) => {
    for (const [width, height, scale] of [[320, 700, 1], [720, 480, 2]] as const) {
      const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: scale, reducedMotion: "reduce" });
      for (const path of ["/", "/?q=long-test", "/?q=portal", agent, agent + "/evaluation", "/publishers/mendari"]) {
        await page.goto(path);
        await page.evaluate(() => document.fonts.ready);
        expect(await page.evaluate(() => document.documentElement.scrollWidth), path).toBeLessThanOrEqual(width);
      }
      await page.close();
    }
  });
}

test("200 percent visual zoom and reduced motion preserve keyboard access", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.goto("/");
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Emulation.setPageScaleFactor", { pageScaleFactor: 2 });
  expect(await page.evaluate(() => window.visualViewport?.scale)).toBe(2);
  await page.keyboard.press("Control+k");
  const modal = page.getByRole("dialog");
  await expect(modal.getByRole("searchbox")).toBeFocused();
  await expect(modal).toHaveCSS("animation-name", "none");
  await page.keyboard.press("Escape");
  await expect(modal).toBeHidden();
});

test("keyboard selection and Back leave search usable", async ({ page }) => {
  await page.goto("/publishers/mendari");
  await page.keyboard.press("Control+k");
  await page.getByRole("dialog").getByRole("searchbox").fill("portal");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL("/?q=portal");
  await page.goBack();
  await expect(page.getByRole("dialog")).toBeHidden();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Mendari");
});

test("catalog search works when local storage is blocked", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", { get() { throw new Error("Storage blocked"); } });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Display settings" }).click();
  await page.getByRole("dialog").getByLabel("Compact").check();
  await expect(page.getByRole("dialog").getByRole("status")).toContainText("Storage unavailable");
  await page.keyboard.press("Escape");
  await page.getByRole("searchbox").fill("portal");
  await page.keyboard.press("Enter");
  await expect(page.locator(".results h3")).toHaveText(["Portal Message Agent"]);
});

test("older comparison bookmarks resolve to the selected dataset", async ({ page }) => {
  await page.goto(agent + "/evaluation#compare-test");
  await expect(page.locator("#compare-test").getByRole("heading", { level: 2 })).toBeInViewport();
});

test("forced colors preserve keyboard focus on layout controls", async ({ page }) => {
  await page.emulateMedia({ forcedColors: "active" });
  await page.goto("/");
  const grid = page.getByRole("radio", { name: "Grid view" });
  await grid.focus();
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("radio", { name: "List view" })).toBeFocused();
  await expect(page.locator(".view-switch label:has(:focus-visible)")).toHaveCSS("outline-style", "solid");
});
