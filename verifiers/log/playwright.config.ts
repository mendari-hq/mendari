// SPDX-License-Identifier: Apache-2.0
import { defineConfig, devices } from "@playwright/test";

// `npm run test:browser`, which builds first. No server: the test answers the page's requests.
export default defineConfig({
  testDir: "test",
  testMatch: "browser.spec.ts",
  timeout: 240_000, // a tree of a million leaves, each hash a call of WebCrypto
  workers: 1,
  forbidOnly: true,
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
