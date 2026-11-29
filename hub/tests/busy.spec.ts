// SPDX-License-Identifier: Apache-2.0
// A registry too busy to answer now (ADR-0029) says so with a 503 and a Retry-After, having
// done nothing: the Hub asks again after those seconds, and the page shows as if nothing had
// happened. The stand-in registry (tests/stub-registry.mjs) answers each route of `states/busy`
// so the first time it is asked, then as the state `clean`.
import { expect, test } from "@playwright/test";

import { STATES } from "./sites";

test("a registry busy for a moment is asked again, and the page shows", async ({ page }) => {
  await page.goto(`${STATES}/agents/states/busy/evaluation`);
  await expect(page.getByRole("region", { name: "How the configurations compare" })).toBeVisible();
  await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
});
