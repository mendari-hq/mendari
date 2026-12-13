// SPDX-License-Identifier: Apache-2.0
import { expect, test } from "@playwright/test";

const agent = "/agents/mendari/portal-message-agent";

test("preview cycles results with keyboard and restores the trigger", async ({ page }) => {
  await page.goto("/");
  const trigger = page.getByRole("button", { name: "Preview Portal Message Agent" });
  await trigger.press("Enter");
  const panel = page.getByRole("dialog");
  await expect(panel).toHaveAccessibleName("Portal Message Agent");
  await expect(panel.getByRole("link", { name: "View evaluation" })).toHaveAttribute("href", agent + "/evaluation");
  await expect(panel).toContainText("Verified at publication");
  await page.keyboard.press("ArrowLeft");
  await expect(panel).toHaveAccessibleName("Hostile Text Example");
  await expect(panel).toContainText("Risk 2 found");
  await page.keyboard.press("ArrowRight");
  await expect(panel).toHaveAccessibleName("Portal Message Agent");
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(page).toHaveURL("/");
});

test("the single-result view exposes a versioned evaluation and no account shortcuts", async ({ page }) => {
  await page.goto("/?q=portal");
  await expect(page.getByRole("button", { name: /Saved agents/ })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Exact counts" })).toHaveAttribute("href",
    /portal-message-agent\/evaluation\?version=[^#]+#counts-0$/);
  await page.getByRole("link", { name: "Exact counts" }).click();
  await expect(page.locator("#counts-0")).toBeInViewport();
});

test("mobile navigation reaches signing keys and still works without storage", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", { get() { throw new Error("Storage blocked"); } });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Open navigation" }).click();
  await page.getByRole("link", { name: "Signing keys", exact: true }).click();
  await expect(page.locator("#signing-keys-heading")).toBeInViewport();
  await expect(page.getByRole("dialog")).toBeHidden();
});

test("the command palette links to the current evidence sections", async ({ page }) => {
  await page.goto(agent);
  await page.getByRole("button", { name: "Search and commands" }).click();
  const modal = page.getByRole("dialog");
  await modal.getByRole("searchbox").fill("site evidence");
  await modal.getByRole("link", { name: "Site evidence" }).click();
  await expect(page.locator("#evidence-heading")).toBeInViewport();
  await expect(modal).toBeHidden();
});
