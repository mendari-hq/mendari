// SPDX-License-Identifier: Apache-2.0
// Every vector of tests/vectors/log/, the honest and the tampered logs among them, in Node.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, it } from "node:test";

import { directoryReader } from "../src/node-files.js";
import { runFile, runLog, type Verdict } from "./cases.js";
import { listed, notYetRun, VECTORS } from "./vector-files.js";

const { files, logs } = listed();
const unsupported: Record<string, string[]> = {};

function check(verdict: Verdict): void {
  if (verdict.result === "unsupported") (unsupported[verdict.file] ??= []).push(verdict.name);
  // An unsupported case is held by the last test: the list names it, or that test fails.
  else assert.equal(verdict.result, "pass", verdict.detail);
}

for (const file of files) {
  describe(file, async () => {
    const verdicts = await runFile(file, readFileSync(join(VECTORS, `${file}.json`), "utf8"));
    for (const verdict of verdicts) it(verdict.name, () => check(verdict));
  });
}

describe("logs", async () => {
  assert.ok(logs.length > 0, "no log");
  for (const name of logs) {
    const folder = join(VECTORS, "logs", name);
    const expect = readFileSync(join(folder, "expect.json"), "utf8");
    const verdict = await runLog(name, expect, directoryReader(folder));
    it(name, () => check(verdict));
  }
});

describe("the list of cases not yet run", () => {
  it("names exactly the cases that need an ML-DSA-65 signature verified", () => {
    const sorted = (held: Record<string, string[]>): [string, string[]][] =>
      Object.entries(held)
        .map(([file, names]): [string, string[]] => [file, names.toSorted()])
        .sort();
    assert.deepEqual(sorted(unsupported), sorted(notYetRun()));
  });
});
