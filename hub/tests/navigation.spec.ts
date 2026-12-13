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
