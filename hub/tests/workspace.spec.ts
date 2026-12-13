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

test("save from the catalog and remove from the record after a refresh", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Save agent · Portal Message Agent" }).click();
  await page.reload();
  await page.getByRole("button", { name: /Saved agents 1/ }).click();
  await page.getByRole("dialog").getByRole("link", { name: /Portal Message Agent/ }).click();
  await expect(page).toHaveURL(agent);
  await page.getByRole("button", { name: "Remove from saved agents · Portal Message Agent" }).click();
  await page.getByRole("button", { name: /Saved agents 0/ }).click();
  await expect(page.getByRole("dialog")).toContainText("Choose the bookmark");
});

test("mobile navigation opens a saved record and respects storage denial", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await page.getByRole("button", { name: "Save agent · Portal Message Agent" }).click();
  await page.getByRole("button", { name: "Open navigation" }).click();
  await page.getByRole("button", { name: /Saved agents 1/ }).click();
  await page.getByRole("dialog").getByRole("link", { name: /Portal Message Agent/ }).click();
  await expect(page).toHaveURL(agent);
  await page.addInitScript(() => {
    Object.defineProperty(window, "localStorage", { get() { throw new Error("Storage blocked"); } });
  });
  await page.reload();
  await page.getByRole("button", { name: "Save agent · Portal Message Agent" }).click();
  await expect(page.getByText(/Could not save/)).toBeVisible();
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
