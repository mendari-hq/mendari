// SPDX-License-Identifier: Apache-2.0
import { expect, test } from "@playwright/test";

test("open commands from another page, exit by keyboard and search globally", async ({ page }) => {
  await page.goto("/publishers/mendari");
  const trigger = page.getByRole("button", { name: "Search and commands" });
  await trigger.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("searchbox")).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(dialog.getByRole("button", { name: /Search agents/ })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await page.keyboard.press("Control+k");
  await dialog.getByRole("searchbox").fill("portal");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL("/?q=portal");
  await expect(page.locator(".results h3")).toHaveText(["Portal Message Agent"]);
});

test("catalog views retain the results and expose package IDs in list view", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("radio", { name: "List view" }).check();
  await expect(page.getByText("mendari/portal-message-agent", { exact: true })).toBeVisible();
  await expect(page.getByText("Registry review · Risk 2")).toBeVisible();
  await page.getByRole("radio", { name: "Grid view" }).check();
  await expect(page.getByRole("list", { name: "Agents" }).getByRole("heading")).toHaveCount(2);
});
