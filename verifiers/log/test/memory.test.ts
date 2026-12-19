// SPDX-License-Identifier: Apache-2.0
// What a verification holds does not grow with an export's leaves: in Node alone, whose collector can
// be asked to run. What is measured is what is still held after a collection, at many files of one
// run, so it says the same on any machine: a process's own size has the collector's delays in it.
import assert from "node:assert/strict";
import { it } from "node:test";
import { setFlagsFromString } from "node:v8";
import { runInNewContext } from "node:vm";

import { type ExportFiles, trustEntry, verifyDirectory } from "../src/index.js";
import { chainOf, exportOf, held, ORIGIN, signer } from "./made.js";

setFlagsFromString("--expose-gc");
const gc = runInNewContext("gc") as (how: object) => void;
/** Every object that is not held, and what the engine keeps to be fast. */
const collect = (): void => gc({ type: "major", execution: "sync", flavor: "last-resort" });

const [SMALL, LARGE] = [10_001, 40_001];
const SAMPLES = 8;

const key = await signer();
const entry = await trustEntry({ origin: ORIGIN, kind: "engine", from: 1n, keys: [key.text] });

async function inUse(): Promise<number> {
  await new Promise(setImmediate); // what is no longer awaited can go
  collect();
  collect(); // a buffer goes one collection after the object that held it
  const { heapUsed, external } = process.memoryUsage();
  return heapUsed + external;
}

/** What is in use once what the making of an export left has gone, which its buffers do late. */
async function settled(): Promise<number> {
  let [before, now] = [Infinity, await inUse()];
  while (now < before) {
    await new Promise((resolve) => setTimeout(resolve, 50));
    [before, now] = [now, await inUse()];
  }
  return now;
}

/** The most a verification of `size` leaves in `streams` streams held, over what was held before. */
async function heldBy(size: number, streams: number): Promise<number> {
  const files = held(await exportOf(key, chainOf(size, streams)));
  const every = Math.ceil((2 * size) / 256 / SAMPLES);
  const before = await settled();
  let [asked, most] = [0, 0];
  const sampled: ExportFiles = {
    ...files,
    read: async (path, length) => {
      asked += 1;
      if (asked % every === 0) most = Math.max(most, await inUse());
      return files.read(path, length);
    },
  };
  const checked = await verifyDirectory(sampled, entry);
  assert.deepEqual(checked, { leaves: BigInt(size), heads: 1n, streams: BigInt(streams) });
  return most - before;
}

/** Bytes for each leaf more, once a first run has compiled what is run. */
async function growth(streamsOf: (size: number) => number): Promise<number> {
  await heldBy(2_001, streamsOf(2_001));
  const small = await heldBy(SMALL, streamsOf(SMALL));
  return ((await heldBy(LARGE, streamsOf(LARGE))) - small) / (LARGE - SMALL);
}

it("nothing is held of a leaf: less than half its hash", async (t) => {
  const bytes = await growth(() => 1);
  t.diagnostic(`${bytes.toFixed(2)} bytes a leaf`);
  assert.ok(bytes < 16, `${bytes} bytes a leaf`);
});

it("a stream takes its name and the index of its last leaf", async (t) => {
  const bytes = await growth((size) => size - 1); // one for each event
  t.diagnostic(`${bytes.toFixed(2)} bytes a stream`);
  assert.ok(bytes < 160, `${bytes} bytes a stream`);
});
