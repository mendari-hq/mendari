// SPDX-License-Identifier: Apache-2.0
// The vectors' runner can fail: a result changed, a place moved, added or left out, a member that
// nothing reads, a form, a file or a log it does not know is never passed over.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { it } from "node:test";

import { directoryFiles } from "../src/node-files.js";
import { runFile, runLog } from "./cases.js";
import { listed, VECTORS } from "./vector-files.js";

// `tree` takes a tree of a million leaves, and is run by the same code as the others.
const FILES = listed().files.filter((file) => !file.startsWith("tree"));

type Held = Record<string, any>;
const read = (file: string): { cases: Held[] } =>
  JSON.parse(readFileSync(join(VECTORS, `${file}.json`), "utf8")) as { cases: Held[] };

/** The cases of a file that pass once `change` was made to each it can be made to. */
async function passing(file: string, change: (held: Held) => boolean): Promise<string[]> {
  const document = read(file);
  document.cases = document.cases.filter(change);
  if (document.cases.length === 0) return [];
  const verdicts = await runFile(file, JSON.stringify(document));
  return verdicts.filter(({ result }) => result === "pass").map(({ name }) => name);
}

const steps = (held: Held): Held[] => held["output"]?.after ?? [];
const CHANGES: Readonly<Record<string, (held: Held) => boolean>> = {
  "another result": (held) => {
    if ("error" in held) held["error"] = "another";
    else held["output"].more = 1;
    return true;
  },
  "another place": (held) => {
    const placed = [held, ...steps(held)].filter((one) => "at" in one);
    for (const one of placed) one["at"] += 1;
    return placed.length > 0;
  },
  "no place": (held) => {
    const placed = [held, ...steps(held)].filter((one) => "at" in one);
    for (const one of placed) delete one["at"];
    return placed.length > 0;
  },
  "a place where there is none": (held) => {
    const bare = [held, ...steps(held)].filter(
      (one) => ("error" in one || "code" in one) && !("at" in one),
    );
    for (const one of bare) one["at"] = 1;
    return bare.length > 0;
  },
  "other evidence": (held) => {
    const forked = steps(held).filter(({ fork }) => fork !== null);
    for (const one of forked) one["fork"].more = 1;
    return forked.length > 0;
  },
  "a member of the case": (held) => {
    held["more"] = 1;
    return true;
  },
  "a member of the input": (held) => {
    held["input"].more = 1;
    return true;
  },
  "a member of a step": (held) => {
    const given = held["input"].steps ?? [];
    for (const one of given) one.more = 1;
    return given.length > 0;
  },
  "no input": (held) => {
    held["input"] = {};
    return true;
  },
  "a valid case there is not": (held) => {
    held["from"] = "none";
    return true;
  },
};

for (const [name, change] of Object.entries(CHANGES)) {
  it(`fails every case with ${name}`, async () => {
    for (const file of FILES) assert.deepEqual(await passing(file, change), [], file);
  });
}

it("refuses a file it has no runner for, one with no case and one with a member more", async () => {
  const file = (name: string, cases: unknown[], more = {}): string =>
    JSON.stringify({ format: "mendari.log-vectors/1", file: name, cases, ...more });
  await assert.rejects(runFile("more", file("more", [{}])), /no runner reads/);
  await assert.rejects(runFile("time", file("time", [])), /no case/);
  const { cases } = read("time");
  await assert.rejects(runFile("time", file("time", cases, { more: 1 })), /does not read more/);
});

it("fails a log with another result, another place or a member more", async () => {
  const result = async (name: string, change: object): Promise<string> => {
    const folder = join(VECTORS, "logs", name);
    const expect = JSON.parse(readFileSync(join(folder, "expect.json"), "utf8")) as object;
    const changed = JSON.stringify({ ...expect, ...change });
    return (await runLog(name, changed, directoryFiles(folder))).result;
  };
  assert.equal(await result("honest-271", {}), "pass");
  assert.equal(await result("honest-271", { leaves: 272 }), "fail");
  assert.equal(await result("honest-271", { more: 1 }), "fail");
  assert.equal(await result("drop", {}), "pass");
  assert.equal(await result("drop", { at: 101 }), "fail");
  assert.equal(await result("drop", { at: undefined }), "fail");
  assert.equal(await result("drop", { error: "chain" }), "fail");
  assert.equal(await result("drop", { valid: true }), "fail");
});
