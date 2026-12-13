// SPDX-License-Identifier: Apache-2.0
// Opt-in only. Use the local catalog-fixture.mjs, never a populated service.
// axe-core ships in the existing eslint-plugin-jsx-a11y dependency tree.
import axe from "axe-core";
import { expect, test } from "@playwright/test";
import { mkdirSync, writeFileSync } from "node:fs";

const agent = "/agents/mendari/portal-message-agent";
const screens: Record<string, string> = {
  catalog: "/", agent, evaluation: agent + "/evaluation", publisher: "/publishers/mendari",
  comparison: agent + "/evaluation#dataset-0", local: agent + "#use-heading",
  evidence: agent + "#evidence-heading", revoked: "/publishers/revoked", unlisted: "/publishers/empty", empty: "/?risk=4", failure: "/?q=failure-test", missing: "/agents/example/missing",
  list: "/", denied: "/?q=denied-test", partial: "/agents/sample/partial",
  preview: "/", saved: "/", palette: "/", preferences: "/", guide: "/", shell: "/",
};
const stage = process.env.HUB_REVIEW;
if (stage === "before" || stage === "after") {
  const selected = process.env.HUB_SCREENS?.split(",") ?? ["catalog", "agent", "evaluation", "publisher"];
  for (const screen of selected) {
    const path = screens[screen];
    if (!path) throw Error("Unknown screen");
    test("visual and WCAG review of " + screen, async ({ browser }) => {
      test.setTimeout(120_000);
      const dir = "docs/redesign/" + stage;
      mkdirSync(dir, { recursive: true });
      const issues = new Set<string>();
      for (const [device, width, height] of [
        ["desktop", 1440, 960], ["tablet", 820, 1050], ["mobile", 390, 844],
      ] as const) {
        for (const colorScheme of ["light", "dark"] as const) {
          const page = await browser.newPage({ viewport: { width, height }, colorScheme, reducedMotion: "reduce" });
          await page.goto(path);
          if (screen === "list") await page.getByRole("radio", { name: "List view" }).check();
          if (screen === "preview") await page.getByRole("button", { name: "Preview Portal Message Agent" }).click();
          if (screen === "saved") {
            await page.getByRole("button", { name: "Save agent · Portal Message Agent" }).click();
            if (width <= 980) await page.getByRole("button", { name: "Open navigation" }).click();
            await page.getByRole("button", { name: /^Saved agents/ }).click();
          }
          if (screen === "palette") await page.getByRole("button", { name: "Search and commands" }).click();
          if (screen === "preferences") await page.getByRole("button", { name: "Display settings" }).click();
          if (screen === "guide") await page.getByRole("button", { name: "Getting started" }).click();
          await page.evaluate(() => document.fonts.ready);
          if (screen === "local") await page.locator(".release-details summary").click();
          if (path.includes("#")) await page.locator("#" + path.split("#")[1]).scrollIntoViewIfNeeded();
          const key = [screen, device, colorScheme].join("-");
          await page.screenshot({ path: dir + "/" + key + ".jpg", quality: 84, animations: "disabled" });
          await page.evaluate(axe.source);
          const results = await page.evaluate(async () => {
            const result = await (window as unknown as { axe: typeof axe }).axe.run(document, {
              runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
            });
            return result.violations.map(v => v.id + " " + v.nodes.slice(0, 3).map(n => n.target.join(" ")).join(", "));
          });
          if (await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)) results.push("Horizontal overflow");
          for (const issue of results) issues.add(key + " " + issue);
          await page.close();
        }
      }
      const findings = [...issues].join("\n");
      writeFileSync(dir + "/" + screen + ".txt", findings ? findings + "\n" : "No automated violations in six samples.\n");
      if (stage === "after") expect([...issues]).toEqual([]);
    });
  }
}
