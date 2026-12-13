// SPDX-License-Identifier: Apache-2.0
// The synthetic states in tests/stub-registry.mjs have known counts. These
// expectations intentionally do not depend on the live catalog or its version.
import { expect, test, type Page } from "@playwright/test";
import { STATES } from "./sites";

async function open(page: Page, state: string) {
  const response = await page.goto(`${STATES}/agents/states/${state}/evaluation`);
  expect(response?.status(), state).toBe(200);
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Evaluation of");
  return page.getByRole("region", { name: "Evaluation charts" });
}

test("selecting a configuration changes provenance and clears the previous outcome", async ({ page }) => {
  const charts = await open(page, "two");
  const configs = charts.getByRole("group", { name: "Selected configuration" });
  const outcomes = charts.getByRole("group", { name: "Highlight an outcome" });
  const auto = outcomes.getByRole("button", { name: /Automatic decisions/ });
  await expect(configs.getByRole("button", { pressed: true })).toHaveText("reader=rules");
  await expect(charts).toContainText("Registry re-run matched");
  await auto.press("Space");
  await expect(auto).toHaveAttribute("aria-pressed", "true");
  await expect(charts.getByRole("status").filter({ hasText: "Automatic decisions" }))
    .toContainText("317 of 600 [48.8-56.9%]");

  await configs.getByRole("button", { name: "reader=agent" }).press("Enter");
  await expect(configs.getByRole("button", { pressed: true })).toHaveText("reader=agent");
  await expect(charts).toContainText("Not re-run by the registry");
  await expect(outcomes.getByRole("button", { pressed: true })).toHaveCount(0);
  await expect(charts).not.toContainText("317 of 600");
  await auto.click();
  await expect(charts).toContainText("326 of 600 [50.3-58.4%]");
  await auto.click();
  await expect(auto).toHaveAttribute("aria-pressed", "false");
});

test("critical cases keep their own denominator and switch between detection and automation", async ({ page }) => {
  const charts = await open(page, "clear");
  const critical = charts.getByRole("group", { name: "Critical measure" });
  await expect(charts).toContainText("urgent_symptoms=yes");
  await expect(charts.locator(".critical-number")).toHaveText("114 of 114 detected [96.8-100.0%]");
  await expect(charts.locator(".case-tiles .filled")).toHaveCount(114);
  await charts.getByRole("button", { name: /Sent to a person/ }).click();
  await expect(charts).toContainText("600 of 600 [99.4-100.0%]");
  await charts.getByRole("button", { name: /Automatic decisions/ }).click();
  await expect(charts).toContainText("0 of 600 [0.0-0.6%]");

  await critical.getByRole("button", { name: "Automated" }).press("Enter");
  await expect(critical.getByRole("button", { pressed: true })).toHaveText("Automated");
  await expect(charts.locator(".critical-number")).toHaveText("0 of 114 automated [0.0-3.2%]");
  await expect(charts.locator(".case-tiles .filled")).toHaveCount(0);
  await charts.getByRole("button", { name: "reader=rules" }).click();
  await expect(charts.locator(".critical-number")).toHaveText("9 of 114 automated [3.7-14.5%]");
  await expect(charts.locator(".case-tiles .filled")).toHaveCount(9);
  await expect(charts.getByRole("status").filter({ hasText: "without human review" }))
    .toContainText("9 of 114 [3.7-14.5%]");
});

test("plot switches measures in the registry's order and links to the exact counts", async ({ page }) => {
  const charts = await open(page, "two");
  const measure = charts.getByRole("combobox", { name: "Comparison measure" });
  const counts = charts.locator(".plot-count");
  await expect(measure).toHaveValue("critical_detection");
  await expect(counts).toHaveText(["81 of 114 [61.8-79.2%]", "81 of 114 [61.8-79.2%]"]);
  await measure.selectOption("critical_automated");
  await expect(counts).toHaveText(["9 of 114 [3.7-14.5%]", "9 of 114 [3.7-14.5%]"]);
  await measure.selectOption("false_automation");
  await expect(charts).toContainText("Lower is better");
  await expect(counts).toHaveText(["0 of 600 [0.0-0.6%]", "9 of 600 [0.7-2.8%]"]);
  await measure.selectOption("accuracy");
  await expect(charts).toContainText("Higher is better");
  await expect(charts.locator(".plot-row .mono")).toHaveText(["reader=rules", "reader=agent"]);
  await expect(counts).toHaveText(["570 of 600 [92.9-96.6%]", "549 of 600 [89.0-93.6%]"]);
  await charts.getByRole("link", { name: "Exact counts" }).click();
  await expect(page).toHaveURL(/#counts-0$/);
  await expect(page.locator("#counts-0")).toHaveText("Results by configuration");
  await expect(page.getByRole("group", { name: "Configuration comparison" }).getByRole("table")).toBeInViewport();
});

test("sparse and missing critical labels are distinguished from a measured zero", async ({ page }) => {
  const sparse = await open(page, "insufficient");
  await expect(sparse).toContainText("Too few cases");
  await expect(sparse.locator(".plot-count")).toHaveText([
    "43 of 60 [58.6-82.5%] · Insufficient evidence",
    "43 of 60 [58.6-82.5%] · Insufficient evidence",
  ]);
  const charts = await open(page, "no-critical");
  await expect(charts.getByRole("group", { name: "Critical measure" })).toHaveCount(0);
  const measure = charts.getByRole("combobox", { name: "Comparison measure" });
  await expect(measure).toHaveValue("accuracy");
  await expect(measure.getByRole("option", { name: "Critical cases automated" })).toBeDisabled();
  await expect(measure.getByRole("option", { name: "Critical cases detected" })).toBeDisabled();
});

test("verification exclusions and provider failures follow the plotted configuration", async ({ page }) => {
  const charts = await open(page, "tampered");
  await expect(charts.locator(".plot-row .mono")).toHaveText(["reader=agent"]);
  await expect(charts).not.toContainText("reader=rules");
  await expect(charts).not.toContainText("114 of 114");
  const failed = await open(page, "failed");
  await expect(failed).toContainText("provider failure on 3 of 600 cases");
});

test("no charts for recalled, absent or entirely unverified evaluations", async ({ page }) => {
  for (const state of ["recalled", "none", "unverified", "revoked"]) {
    await expect(await open(page, state), state).toHaveCount(0);
  }
});
