// SPDX-License-Identifier: Apache-2.0
// What a verification holds does not grow with an export's leaves: in Node alone, whose collector can
// be asked to run. What is measured is what is still held after a collection, at many files of one
// run, so it says the same on any machine: a process's own size has the collector's delays in it.
import assert from "node:assert/strict";
import { it } from "node:test";
import { setFlagsFromString } from "node:v8";
import { runInNewContext } from "node:vm";

import { type ExportFiles, trustEntry, verifyDirectory } from "../src/index.js";
import { chainOf, exportOf, headsAtEverySize, held, ORIGIN, signer } from "./made.js";

setFlagsFromString("--expose-gc");
const gc = runInNewContext("gc") as (how: object) => void;
/** Every object that is not held, and what the engine keeps to be fast. */
const collect = (): void => gc({ type: "major", execution: "sync", flavor: "last-resort" });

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

interface Log {
  readonly size: number;
  readonly streams: number;
  /** One for the whole log, or one at every size. */
  readonly heads: number;
}

/** The files of a log's export: what made them goes with this call. */
async function exported({ size, streams, heads }: Log): Promise<ExportFiles> {
  const entries = chainOf(size, streams);
  const files = await exportOf(key, entries);
  return held(
    heads === 1 ? files : { ...files, "heads.jsonl": await headsAtEverySize(key, entries) },
  );
}

/** The most a verification of a log held, over what was held before. */
async function heldBy(log: Log): Promise<number> {
  const { size, streams, heads } = log;
  const files = await exported(log);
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
  assert.deepEqual(checked, {
    leaves: BigInt(size),
    heads: BigInt(heads),
    streams: BigInt(streams),
  });
  return most - before;
}

/** Bytes for each leaf more, once a first run has compiled what is run. */
async function growth(
  logOf: (size: number) => Log,
  [small, large] = [10_001, 40_001],
): Promise<number> {
  await heldBy(logOf(2_001));
  const least = await heldBy(logOf(small));
  return ((await heldBy(logOf(large))) - least) / (large - small);
}

it("nothing is held of a leaf: less than half its hash", async (t) => {
  const bytes = await growth((size) => ({ size, streams: 1, heads: 1 }));
  t.diagnostic(`${bytes.toFixed(2)} bytes a leaf`);
  assert.ok(bytes < 16, `${bytes} bytes a leaf`);
});

it("a stream takes its name and the index of its last leaf", async (t) => {
  // One for each event.
  const bytes = await growth((size) => ({ size, streams: size - 1, heads: 1 }));
  t.diagnostic(`${bytes.toFixed(2)} bytes a stream`);
  assert.ok(bytes < 160, `${bytes} bytes a stream`);
});

it("a head of another size takes what is compared, and not the note it was read from", async (t) => {
  const bytes = await growth((size) => ({ size, streams: 1, heads: size }), [500, 5_500]);
  t.diagnostic(`${bytes.toFixed(2)} bytes a head`);
  assert.ok(bytes < 600, `${bytes} bytes a head`);
});
