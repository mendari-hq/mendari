// SPDX-License-Identifier: Apache-2.0
// The module `npm run build` made, in Chromium, over every vector that Node runs: the logs too,
// read through `fetch`.
import { existsSync, readFileSync } from "node:fs";
import { extname, join, normalize } from "node:path";

import { expect, type Page, test } from "@playwright/test";

import type { Verdict } from "./cases.js";
import { listed, notYetRun, PACKAGE, VECTORS } from "./vector-files.js";

interface Vectors {
  more(): Promise<Verdict[]>;
  file(name: string): Promise<Verdict[]>;
  log(name: string): Promise<Verdict>;
}
declare global {
  var vectors: Vectors | undefined;
}

const ORIGIN = "http://localhost"; // a secure context, which WebCrypto needs
const TYPES: Record<string, string> = { ".html": "text/html", ".js": "text/javascript" };
const { files, logs } = listed();

/** The file a request is for: the page, the compiled module or a vector, and nothing else. */
function served(pathname: string): string | undefined {
  const path = normalize(decodeURIComponent(pathname));
  if (path === "/") return join(PACKAGE, "browser", "index.html");
  if (path.startsWith("/dist/")) return join(PACKAGE, path);
  if (path.startsWith("/vectors/")) return join(VECTORS, path.slice("/vectors/".length));
  return undefined;
}

async function open(page: Page): Promise<void> {
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    const path = url.origin === ORIGIN ? served(url.pathname) : undefined;
    if (path === undefined || !existsSync(path)) return route.fulfill({ status: 404 });
    const contentType = TYPES[extname(path)] ?? "application/octet-stream";
    return route.fulfill({ body: readFileSync(path), contentType });
  });
  await page.goto(`${ORIGIN}/`);
  await page.waitForFunction(() => globalThis.vectors !== undefined);
}

/** Every verdict passes, but for the cases the list names, which are exactly the unsupported. */
function check(file: string, verdicts: readonly Verdict[]): void {
  expect(verdicts.filter(({ result }) => result === "fail")).toEqual([]);
  const unsupported = verdicts.filter(({ result }) => result === "unsupported");
  expect(unsupported.map(({ name }) => name).sort()).toEqual((notYetRun()[file] ?? []).sort());
}

for (const file of files) {
  test(file, async ({ page }) => {
    await open(page);
    const verdicts = await page.evaluate((name) => globalThis.vectors!.file(name), file);
    const held = JSON.parse(readFileSync(join(VECTORS, `${file}.json`), "utf8")) as Record<
      string,
      object
    >;
    const lists = [held["cases"], held["roots"], held["inclusion"], held["consistency"]];
    const count = lists.reduce((sum, list) => sum + Object.keys(list ?? {}).length, 0);
    expect(count).toBeGreaterThan(0);
    expect(verdicts).toHaveLength(count);
    check(file, verdicts);
  });
}

test("logs", async ({ page }) => {
  await open(page);
  expect(logs.length).toBeGreaterThan(0);
  const verdicts: Verdict[] = [];
  for (const name of logs) {
    verdicts.push(await page.evaluate((held) => globalThis.vectors!.log(held), name));
  }
  check("logs", verdicts);
});

test("the cases the vectors do not have yet", async ({ page }) => {
  await open(page);
  const verdicts = await page.evaluate(() => globalThis.vectors!.more());
  expect(verdicts.length).toBeGreaterThan(0);
  expect(verdicts.filter(({ result }) => result !== "pass")).toEqual([]);
});
