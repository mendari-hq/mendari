// SPDX-License-Identifier: Apache-2.0
import { expect, test } from "@playwright/test";
import { UNREACHABLE } from "./sites";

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

test("open a version from the agent and jump to its results by keyboard", async ({ page }) => {
  await page.goto("/agents/mendari/portal-message-agent");
  await page.getByRole("navigation", { name: "On this page" }).getByText("Versions").click();
  const version = page.getByRole("region", { name: "Versions", exact: true }).getByRole("link").first();
  const value = await version.innerText();
  await version.press("Enter");
  await expect(page).toHaveURL(url => url.searchParams.get("version") === value);
  await page.getByRole("link", { name: "Compare configurations" }).press("Enter");
  await expect(page.locator("#dataset-0")).toBeInViewport();
});

test("evaluation retry preserves the requested version", async ({ page }) => {
  const path = "/agents/mendari/portal-message-agent/evaluation?version=1.0.0";
  await page.goto(UNREACHABLE + path);
  const retry = page.getByRole("link", { name: "Try again" });
  await expect(retry).toHaveAttribute("href", path);
  await retry.click();
  await expect(page).toHaveURL(UNREACHABLE + path);
});

test("developer instructions use the selected agent without executing it", async ({ page }) => {
  await page.goto("/agents/mendari/portal-message-agent");
  const section = page.getByRole("region", { name: /shadow-test this agent/ });
  await section.getByText("Check the release and prepare an evaluation").press("Enter");
  await expect(section.locator("pre")).toHaveText("mendari eval mendari/portal-message-agent --dataset your-cases.jsonl");
  await expect(section.getByRole("button", { name: "Copy digest" })).toBeVisible();
  await expect(section.getByRole("button", { name: "Copy evaluation command" })).toBeVisible();
});

test("display choices persist across navigation and reset to system", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
  await page.goto("/");
  const trigger = page.getByRole("button", { name: "Display settings" });
  await trigger.click();
  const modal = page.getByRole("dialog");
  await modal.getByLabel("Dark").check();
  await modal.getByLabel("Compact").check();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.locator("html")).toHaveAttribute("data-density", "compact");
  await trigger.click();
  await expect(modal.getByLabel("Dark")).toBeChecked();
  await modal.getByLabel("System").check();
  await expect(page.locator("html")).toHaveCSS("color-scheme", "light dark");
});

test("the guide changes tasks without changing access", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Getting started" }).click();
  const guide = page.getByRole("dialog");
  await expect(guide.getByRole("heading", { name: "Review an agent" })).toBeVisible();
  await guide.getByLabel("Hospital IT").check();
  await expect(guide.getByRole("link")).toHaveAttribute("href", "/publishers/mendari");
  await guide.getByLabel("Developers").check();
  await guide.getByRole("link").press("Enter");
  await expect(page.locator("#quick-start")).toBeInViewport();
  await expect(guide).toBeHidden();
});
