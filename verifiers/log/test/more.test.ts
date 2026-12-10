// SPDX-License-Identifier: Apache-2.0
// The cases the vectors do not have yet (more-cases.ts), in Node, and the places they do not name.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, it } from "node:test";

import { toHex } from "../src/index.js";
import { directoryReader } from "../src/node-files.js";
import { parseVectors, runFile, runLog, shown } from "./cases.js";
import { smallOrderEncodings } from "./ed25519.js";
import { moreCases } from "./more-cases.js";
import { listed, PACKAGE, VECTORS } from "./vector-files.js";

const read = (file: string): string => readFileSync(join(VECTORS, `${file}.json`), "utf8");

for (const [file, text] of await moreCases(read)) {
  describe(file, async () => {
    const verdicts = await runFile(file, text);
    const names = verdicts.map(({ name }) => name);
    assert.equal(new Set(names).size, names.length, "two cases of one name");
    for (const { name, result, detail } of verdicts)
      it(name, () => assert.equal(result, "pass", detail));
  });
}

it("there are 14 ways to write a point of small order", () => {
  assert.equal(new Set(smallOrderEncodings().map(toHex)).size, 14);
});

// Section 11: "the leaf index or head size where it applies". The rule this verifier follows:
// - `malformed` has no place, and `too_large` only for a proof past its cap, which has the place of a
//   proof that fails; nor has anything refused in `log-keys.json` or a trust entry, `recalled`,
//   `pending`, a whole level of tiles, or what a client refuses because it holds a fork;
// - what is refused of a head, or between two, is at the size of the head that was given;
// - what is refused of a leaf is at its index, and a proof's at the index or the second size given.
// places.json has the place of each negative vector that names none and has one; every other has none.
describe("the place of each refusal of the vectors", () => {
  type Places = Record<string, Record<string, number | (number | null)[]>>;
  const places = JSON.parse(readFileSync(join(PACKAGE, "test", "places.json"), "utf8")) as Places;
  const placed = (value: unknown): bigint | null =>
    typeof value === "number" ? BigInt(value) : null;
  const { files, logs } = listed();
  const used = new Set<string>();
  const placeOf = (file: string, name: string): number | (number | null)[] | undefined => {
    const held = places[file]?.[name];
    if (held !== undefined) used.add(`${file}: ${name}`);
    return held;
  };

  for (const file of files.filter((name) => !name.startsWith("tree"))) {
    it(file, async () => {
      type Step = { code?: string; at?: unknown };
      type Held = { name: string; input: Record<string, unknown>; error?: string; at?: unknown } & {
        output?: { after?: Step[] };
      };
      const document = parseVectors(read(file)) as { cases: Held[] };
      for (const held of document.cases) {
        const place = placeOf(file, held.name);
        if (held.error !== undefined && held.at === undefined) {
          const ofProof = { inclusion: held.input["index"], consistency: held.input["second"] };
          held.at = file in ofProof ? ofProof[file as "inclusion"] : placed(place);
        }
        for (const [i, step] of (held.output?.after ?? []).entries()) {
          if (step.code !== undefined && step.at === undefined)
            step.at = placed(Array.isArray(place) ? place[i] : undefined);
        }
      }
      const verdicts = await runFile(file, shown(document));
      assert.deepEqual(
        verdicts.filter(({ result }) => result === "fail"),
        [],
      );
    });
  }

  it("logs", async () => {
    for (const name of logs) {
      const folder = join(VECTORS, "logs", name);
      const expect = JSON.parse(readFileSync(join(folder, "expect.json"), "utf8")) as Held;
      type Held = { error?: string; at?: number | null };
      if (expect.error !== undefined && expect.at === undefined)
        expect.at = (placeOf("logs", name) as number | undefined) ?? null;
      const verdict = await runLog(name, JSON.stringify(expect), directoryReader(folder));
      assert.notEqual(verdict.result, "fail", `${name}: ${verdict.detail}`);
    }
  });

  it("names no case there is not", () => {
    const all = Object.entries(places).flatMap(([file, held]) =>
      Object.keys(held).map((name) => `${file}: ${name}`),
    );
    assert.deepEqual(all.sort(), [...used].sort());
  });
});
