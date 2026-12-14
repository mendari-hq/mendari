// SPDX-License-Identifier: Apache-2.0
// All audiences use the public Hub. Sign-in, local execution and write operations are outside it.
import { expect, test } from "@playwright/test";

import { UNREACHABLE } from "./sites";

const AGENT = "/agents/mendari/portal-message-agent";
const PULL = "pip install mendari && mendari pull mendari/portal-message-agent";

test("clinical staff can search by keyboard, refresh and inspect the evidence", async ({ page }) => {
  await page.goto("/");
  const query = page.getByRole("search").getByRole("searchbox");
  await query.fill("portal");
  await query.press("Enter");
  await expect(page).toHaveURL((url) => url.searchParams.get("q") === "portal");
  await page.reload();
  await expect(query).toHaveValue("portal");
  const result = page.getByRole("list", { name: "Agents" }).getByRole("link", { name: "Portal Message Agent" });
  await result.focus();
  await result.press("Enter");
  await expect(page).toHaveURL(AGENT);
  await expect(page.getByRole("region", { name: "Checked by the registry" })).toContainText("Not reviewed by the registry");
  await expect(page.getByRole("region", { name: "Decision Card", exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: /^Site evidence/ })).toContainText("900 cases");
});

test("hospital IT can trace evaluation signatures to a publisher and back to the package", async ({ page }) => {
  await page.goto(AGENT);
  await page.getByRole("region", { name: "Published evaluations" }).getByRole("link", { name: /evaluation page/i }).click();
  await expect(page).toHaveURL(`${AGENT}/evaluation`);
  const comparison = page.getByRole("region", { name: "How the configurations compare" });
  await expect(comparison).toContainText("reader=rules");
  await expect(comparison).toContainText("reader=agent");
  await page.getByRole("region", { name: "Signatures" }).getByRole("link", { name: /keys Mendari registered/ }).click();
  await expect(page).toHaveURL("/publishers/mendari");
  await expect(page.getByRole("region", { name: "Signing keys" }).getByRole("listitem")).toHaveCount(1);
  await page.getByRole("region", { name: "Published agents" }).getByRole("link", { name: /mendari\/portal-message-agent/ }).click();
  await expect(page).toHaveURL(AGENT);
  await expect(page.getByRole("region", { name: "Versions", exact: true })).toBeVisible();
});

test("the developer can recover from a clipboard failure and copy the exact pull command", async ({ page }) => {
  // A private clipboard double keeps this test independent of system permissions and clipboard contents.
  await page.addInitScript(() => {
    let blocked = true;
    let copied = "";
    Object.defineProperty(navigator, "clipboard", {
      value: {
        async writeText(text: string) {
          if (blocked) {
            blocked = false;
            throw new DOMException("Denied", "NotAllowedError");
          }
          copied = text;
        },
        async readText() { return copied; },
      },
    });
  });
  await page.goto(AGENT);
  const install = page.getByRole("region", { name: /shadow-test this agent/i });
  const copy = install.getByRole("button", { name: /^Copy/ });
  await copy.click();
  await expect(install).toContainText("Copy failed");
  await expect(install).toContainText(PULL);
  await copy.click();
  await expect(install).toContainText("Copied");
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(PULL);
});

test("changing risk submits the filter, and an empty search can be cleared", async ({ page }) => {
  await page.goto("/");
  const risk = page.getByRole("search").getByLabel("Risk level");
  await risk.selectOption("2");
  await expect(page).toHaveURL((url) => url.searchParams.get("risk") === "2");
  await expect(risk).toHaveValue("2");
  await expect(page.getByText("No agent matches these filters.")).toBeVisible();
  await page.getByRole("main").getByRole("link", { name: "Clear filters", exact: true }).click();
  await expect(page).toHaveURL("/");
  await expect(risk).toHaveValue("");
  await expect(page.getByRole("list", { name: "Agents" }).getByRole("heading")).toHaveCount(2);
});

test("a stale link can return to search and an outage never looks like zero results", async ({ page }) => {
  await page.goto("/agents/mendari/no-such-agent");
  await page.getByRole("main").getByRole("link", { name: "Search the agents" }).click();
  await expect(page.getByRole("list", { name: "Agents" })).toBeVisible();
  await page.goto(`${UNREACHABLE}/?q=portal`);
  await expect(page.getByRole("main").getByRole("alert")).toContainText("Registry temporarily unreachable");
  await expect(page.getByText("No agent matches these filters.")).toHaveCount(0);
  await expect(page.getByRole("search").getByRole("searchbox")).toHaveValue("portal");
});
