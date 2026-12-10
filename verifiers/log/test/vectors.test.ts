// SPDX-License-Identifier: Apache-2.0
// Every vector of tests/vectors/log/, the honest and the tampered logs among them, in Node.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, it } from "node:test";

import { directoryFiles } from "../src/node-files.js";
import { runFile, runLog, type Verdict } from "./cases.js";
import { listed, VECTORS } from "./vector-files.js";

const { files, logs } = listed();

const check = ({ result, detail }: Verdict): void => assert.equal(result, "pass", detail);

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
    const verdict = await runLog(name, expect, directoryFiles(folder));
    it(name, () => check(verdict));
  }
});
