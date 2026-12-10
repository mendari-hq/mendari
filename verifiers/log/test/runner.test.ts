// SPDX-License-Identifier: Apache-2.0
// The vectors' runner can fail: an expected result changed, a file it does not know, a file with no
// case, or an input it does not read is never passed over.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { it } from "node:test";

import { directoryReader } from "../src/node-files.js";
import { runFile, runLog } from "./cases.js";
import { VECTORS } from "./vector-files.js";

const CASES = [
  "answer",
  "canonical",
  "client",
  "inclusion",
  "keys",
  "leaf",
  "note",
  "receipt",
  "registry",
  "stream",
  "time",
];

const changed = (file: string, change: (held: Record<string, unknown>) => void): string => {
  const document = JSON.parse(readFileSync(join(VECTORS, `${file}.json`), "utf8")) as {
    cases: Record<string, unknown>[];
  };
  document.cases.forEach(change);
  return JSON.stringify(document);
};

for (const file of CASES) {
  it(`fails every case of ${file} whose result is changed`, async () => {
    const text = changed(file, (held) => {
      if ("error" in held) held["error"] = "another";
      else held["output"] = { ...(held["output"] as object), more: 1 };
    });
    const verdicts = await runFile(file, text);
    assert.deepEqual(
      verdicts.filter(({ result }) => result === "pass"),
      [],
    );
  });
}

it("fails a case refused at another place", async () => {
  const text = changed("stream", (held) => {
    if (typeof held["at"] === "number") held["at"] += 1;
  });
  const passed = (await runFile("stream", text)).filter(({ result }) => result === "pass");
  const unplaced = JSON.parse(text) as { cases: { at?: number }[] };
  assert.equal(passed.length, unplaced.cases.filter(({ at }) => at === undefined).length);
});

it("fails a case with a member of the input it does not read", async () => {
  const text = changed("time", (held) => Object.assign(held["input"] as object, { more: 1 }));
  const passed = (await runFile("time", text)).filter(({ result }) => result === "pass");
  // A refusal comes before the input's end: only those still pass.
  const refused = (JSON.parse(text) as { cases: object[] }).cases.filter((held) => "error" in held);
  assert.equal(passed.length, refused.length);
});

it("refuses a file it has no runner for, and one with no case", async () => {
  const file = (name: string, cases: unknown[]): string =>
    JSON.stringify({ format: "mendari.log-vectors/1", file: name, cases });
  await assert.rejects(runFile("more", file("more", [{}])), /no runner reads/);
  await assert.rejects(runFile("time", file("time", [])), /no case/);
});

it("fails an honest log said to be refused, and a tampered one said to be valid", async () => {
  const at = (name: string): string => join(VECTORS, "logs", name);
  const expect = (name: string): string => readFileSync(join(at(name), "expect.json"), "utf8");
  const { entry } = JSON.parse(expect("honest-271")) as { entry: object };
  const tampered = JSON.stringify({ entry, error: "fork" });
  const honest = JSON.stringify({ entry, valid: true, leaves: 271, heads: 7, streams: 3 });
  assert.equal((await runLog("x", tampered, directoryReader(at("honest-271")))).result, "fail");
  assert.equal((await runLog("x", honest, directoryReader(at("drop")))).result, "fail");
});
