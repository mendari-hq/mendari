// SPDX-License-Identifier: Apache-2.0
// `follow`: one client's state from run to run, on small logs made here. Every run is told the time.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, describe, it } from "node:test";

import { text, toBase64 } from "../src/bytes.js";
import {
  bridge,
  consistencyOf,
  exportOf,
  headText,
  logKeys,
  ORIGIN,
  rootOf,
  signed,
  signer,
} from "./made.js";
import { PACKAGE } from "./vector-files.js";

const CLI = join(PACKAGE, "dist", "src", "cli.js");
const HOUR = 3_600_000;
const scratch = mkdtempSync(join(tmpdir(), "log-follower-"));
after(() => rmSync(scratch, { recursive: true }));

const key = await signer();
const ENTRIES = [bridge(), ...Array.from({ length: 8 }, (_, i) => text(`payload-${i}`))];
const OTHERS = ENTRIES.map((entry, i) => (i === 1 ? text("another") : entry));

let made = 0;
function file(held: string | Uint8Array): string {
  const path = join(scratch, `${(made += 1)}`);
  writeFileSync(path, held);
  return path;
}
const entryFile = (keyText: string): string =>
  file(JSON.stringify({ origin: ORIGIN, kind: "engine", from: 1, keys: [keyText] }));
const ENTRY = entryFile(key.text);
/** A path in a folder of its own, where nothing is yet. */
const newState = (): string => join(mkdtempSync(join(scratch, "state-")), "state.json");

const head = async (size: number, entries = ENTRIES): Promise<string> =>
  file(await signed(headText(size, await rootOf(entries.slice(0, size))), key));
const proof = async (first: number, second: number, entries = ENTRIES): Promise<string> => {
  const hashes = await consistencyOf(first, entries.slice(0, second));
  return file(JSON.stringify({ proof: hashes.map(toBase64) }));
};
async function exported(size: number, entries = ENTRIES): Promise<string> {
  const folder = mkdtempSync(join(scratch, "export-"));
  for (const [path, bytes] of Object.entries(await exportOf(key, entries.slice(0, size)))) {
    mkdirSync(dirname(join(folder, path)), { recursive: true });
    writeFileSync(join(folder, path), bytes);
  }
  return folder;
}

interface Ran {
  readonly status: number | null;
  readonly lines: readonly string[];
  readonly stderr: string;
}

/** Runs the command line, and holds what it prints to codes, sizes and times: no byte of a note, a
 * payload or a key has one of these forms. */
function ran(args: readonly string[], ...node: readonly string[]): Ran {
  const { status, stdout, stderr } = spawnSync(process.execPath, [...node, CLI, ...args], {
    encoding: "utf8",
    timeout: 30_000,
  });
  const lines = stdout.split("\n").slice(0, -1);
  const gap = String.raw`(?:none|\d+ at size \d+)`;
  const form = new RegExp(
    String.raw`^(?:valid|refused: [a-z_]+(?: at \d+)?|kept: (?:none|\d+)|` +
      String.raw`longest uncovered: ${gap}|uncovered now: ${gap}|not measured: [1-9]\d* heads)$`,
  );
  for (const line of lines) assert.match(line, form);
  for (const secret of [key.text, ORIGIN, "payload", "a secret"])
    assert.ok(!stderr.includes(secret));
  return { status, lines, stderr };
}
const follow = (state: string, now: number, ...args: readonly string[]): Ran =>
  ran(["follow", "--entry", ENTRY, "--state", state, "--now", `${now}`, ...args]);

const ends = ({ status, lines }: Ran, wanted: number, ...shown: readonly string[]): void =>
  assert.deepEqual([status, lines], [wanted, shown]);
const measured = (kept: string, longest = "none", now = "none"): readonly string[] => [
  `kept: ${kept}`,
  `longest uncovered: ${longest}`,
  `uncovered now: ${now}`,
];

describe("follow", () => {
  it("keeps the first head, advances to a larger one, and measures each once covered", async () => {
    const state = newState();
    const first = follow(state, 1_000, "--head", await head(3));
    ends(first, 0, "valid", ...measured("3", "none", "0 at size 3"));
    assert.equal(statSync(state).mode & 0o777, 0o600);
    const larger = ["--head", await head(5), "--proof", await proof(3, 5)];
    const second = follow(state, 5_000, ...larger);
    ends(second, 0, "valid", ...measured("5", "none", "4000 at size 3"));
    // The export is behind the head kept: the engine's proof shows what it covers.
    const behind = ["--export", await exported(4), "--export-proof", await proof(4, 5)];
    const third = follow(state, 8_000, ...behind);
    ends(third, 0, "valid", ...measured("5", "7000 at size 3", "3000 at size 5"));
    // It is past it: its own tiles do. Asked again, it measures nothing twice.
    const past = ["--export", await exported(8)];
    for (const now of [9_000, 99_000])
      ends(follow(state, now, ...past), 0, "valid", ...measured("5", "7000 at size 3"));
    const { covered } = JSON.parse(readFileSync(state, "utf8")) as { covered: unknown };
    assert.deepEqual(covered, [
      { size: 3, ms: 7_000 },
      { size: 5, ms: 4_000 },
    ]);
    assert.deepEqual(readdirSync(dirname(state)), ["state.json"]);
  });

  it("takes a head and the export in one run, the head first", async () => {
    const keys = file(logKeys(key));
    const given = ["--head", await head(5), "--log-keys", keys, "--export", await exported(5)];
    ends(follow(newState(), 7, ...given), 0, "valid", ...measured("5", "0 at size 5"));
  });

  it("says how many heads were dropped before an export covered them", async () => {
    const state = newState();
    follow(state, 0, "--head", await head(3));
    const before = readFileSync(state, "utf8");
    const dropped = before.replace('"unmeasured":0', '"unmeasured":2');
    assert.notEqual(dropped, before);
    writeFileSync(state, dropped);
    const run = follow(state, 4, "--export", await exported(3));
    ends(run, 0, "valid", ...measured("3", "4 at size 3"), "not measured: 2 heads");
  });

  it("says stale_export at the first head past T, until an export covers it", async () => {
    const state = newState();
    const behind = ["--export", await exported(2), "--export-proof", await proof(2, 5)];
    follow(state, 0, "--head", await head(3));
    follow(state, 10, "--head", await head(5), "--proof", await proof(3, 5));
    const inTime = follow(state, HOUR, ...behind);
    ends(inTime, 0, "valid", ...measured("5", "none", `${HOUR} at size 3`));
    const open = measured("5", "none", `${HOUR + 1} at size 3`);
    ends(follow(state, HOUR + 1, ...behind), 20, "refused: stale_export at 3", ...open);
    // With no proof too, or an engine that gives none could put it off for ever.
    const unproved = follow(state, HOUR + 1, ...behind.slice(0, 2));
    ends(unproved, 20, "refused: stale_export at 3", ...open);
    const covering = follow(state, 2 * HOUR, "--export", await exported(5));
    ends(covering, 0, "valid", ...measured("5", `${2 * HOUR} at size 3`));
  });

  it("checks the export though the head beside it is refused, and gives both codes", async () => {
    const state = newState();
    follow(state, 0, "--head", await head(5));
    const run = follow(state, HOUR + 1, "--head", file("none"), "--export", await exported(2));
    const codes = ["refused: malformed", "refused: stale_export at 5"];
    ends(run, 20, ...codes, ...measured("5", "none", `${HOUR + 1} at size 5`));
  });

  it("keeps a fork's evidence, and refuses everything until the state is removed", async () => {
    const other = [await head(5, OTHERS), await head(8, OTHERS)] as const;
    for (const [given, at] of [
      [["--head", other[0]], 5],
      [["--head", other[1], "--proof", await proof(5, 8, OTHERS)], 8],
      [["--export", await exported(8, OTHERS)], 8], // its own tiles show it
    ] as const) {
      const state = newState();
      const ours = await head(5);
      follow(state, 0, "--head", ours);
      const open = measured("5", "none", "1 at size 5");
      ends(follow(state, 1, ...given), 20, `refused: fork at ${at}`, ...open);
      const evidence = readFileSync(state);
      const { fork } = JSON.parse(evidence.toString()) as { fork: { notes: string[] } };
      const [mine, served] = fork.notes.map((note) => Buffer.from(note, "base64url").toString());
      assert.equal(mine, readFileSync(ours, "utf8"));
      assert.match(served ?? "", new RegExp(`^${ORIGIN}\n${at}\n`));
      const covering = ["--export", await exported(5)];
      for (const honest of [["--head", ours], covering, ["--head", ours, ...covering]])
        ends(follow(state, 1, ...honest), 20, "refused: fork", ...open);
      assert.deepEqual(readFileSync(state), evidence);
      rmSync(state);
      const anew = follow(state, 2, "--head", ours);
      ends(anew, 0, "valid", ...measured("5", "none", "0 at size 5"));
    }
  });

  it("says rolled_back, once, for a smaller newest head", async () => {
    const state = newState();
    follow(state, 0, "--head", await head(5));
    const smaller = ["--head", await head(3), "--proof", await proof(3, 5)];
    const open = measured("5", "none", "0 at size 5");
    ends(follow(state, 0, ...smaller), 20, "refused: rolled_back at 3", ...open);
    ends(follow(state, 0, ...smaller), 0, "valid", ...open);
  });

  it("says consistency where nothing proves one history, and keeps the head it had", async () => {
    const state = newState();
    follow(state, 0, "--head", await head(3));
    const before = readFileSync(state);
    for (const given of [[], ["--proof", await proof(2, 5)], ["--proof", file('{"detail":""}')]]) {
      const run = follow(state, 0, "--head", await head(5), ...given);
      ends(run, 20, "refused: consistency at 5", ...measured("3", "none", "0 at size 3"));
    }
    assert.deepEqual(readFileSync(state), before);
  });

  it("keeps no state where nothing was accepted", async () => {
    const state = newState();
    const note = await signed(headText(3, await rootOf(ENTRIES.slice(0, 3))), await signer());
    const run = follow(state, 0, "--head", file(note));
    ends(run, 20, "refused: missing_signature at 3", ...measured("none"));
    assert.ok(!existsSync(state));
  });

  it("leaves the state whole where a write fails, and still says what was refused", async () => {
    const broken = (call: string): string =>
      `data:text/javascript,${encodeURIComponent(
        "import fs from 'node:fs/promises'; import { syncBuiltinESMExports } from 'node:module';" +
          `const fail = async () => { throw new Error('a secret') }; ${call};` +
          "syncBuiltinESMExports();",
      )}`;
    const state = newState();
    follow(state, 0, "--head", await head(5));
    const before = readFileSync(state);
    const grown = ["--head", await head(8), "--proof", await proof(5, 8)];
    const forked = ["--head", await head(5, OTHERS)];
    const given = ["follow", "--entry", ENTRY, "--state", state, "--now", "1"];
    const unwritten = "NOT KEPT: the state could not be written\n";
    const cut =
      "const { open } = fs; fs.open = async (...args) => { const file = await open(...args);" +
      "if (args[1] === 'wx') file.sync = fail; return file }";
    for (const call of ["fs.rename = fail", cut]) {
      const valid = ran([...given, ...grown], "--import", broken(call));
      assert.deepEqual(valid, { status: 2, lines: [], stderr: unwritten });
      const refused = ran([...given, ...forked], "--import", broken(call));
      ends(refused, 20, "refused: fork at 5", ...measured("5", "none", "1 at size 5"));
      assert.equal(refused.stderr, unwritten);
      assert.deepEqual(readFileSync(state), before);
      assert.deepEqual(readdirSync(dirname(state)), ["state.json"]);
    }
    // Renamed into a folder that is not on stable storage, the state is whole and may yet be lost.
    const folder =
      "const { open } = fs; fs.open = async (...args) => { const file = await open(...args);" +
      "if ((await file.stat()).isDirectory()) file.sync = fail; return file }";
    const run = ran([...given, ...grown], "--import", broken(folder));
    assert.deepEqual(run, { status: 2, lines: [], stderr: unwritten });
    ends(follow(state, 1, ...grown), 0, "valid", ...measured("8", "none", "1 at size 5"));
  });

  it("exits 2 for a state of another entry or out of its form, and leaves it", async () => {
    const state = newState();
    const given = ["--head", await head(3)];
    follow(state, 0, ...given);
    const before = readFileSync(state);
    const other = entryFile((await signer()).text);
    const run = ran(["follow", "--entry", other, "--state", state, ...given, "--now", "0"]);
    ends(run, 2);
    assert.match(run.stderr, /^the state was kept under another trust entry/);
    assert.deepEqual(readFileSync(state), before);

    const [dangling, pipe] = [newState(), newState()];
    symlinkSync(join(scratch, "none"), dangling);
    assert.equal(spawnSync("mkfifo", [pipe]).status, 0);
    const cut = file(before.subarray(0, before.length / 2));
    // What is there and is not read is never taken for a new client's.
    for (const path of [cut, file(""), file("{}"), dangling, pipe, scratch]) {
      const unread = follow(path, 0, ...given);
      ends(unread, 2);
      assert.match(unread.stderr, /^the state/);
    }
    assert.deepEqual(readFileSync(cut), before.subarray(0, before.length / 2));
  });

  it("exits 2 where it is not given what it needs", async () => {
    const [note, folder, none] = [await head(3), await exported(3), join(scratch, "none")];
    const [entry, state] = [
      ["--entry", ENTRY],
      ["--state", newState()],
    ];
    const both = [...entry, ...state];
    for (const given of [
      [],
      [...entry, "--head", note],
      [...state, "--head", note],
      both,
      [...both, "--export", folder, "--proof", note],
      [...both, "--export", folder, "--log-keys", note],
      [...both, "--head", note, "--export-proof", note],
      [...both, "--head", note, "--now", "-1"],
      [...both, "--head", note, "--now", "1e3"],
      [...both, "--head", note, "--head", note],
      [...both, "--head", note, "--pending", note],
      [...both, "--head", note, folder],
      [...both, "--head", none],
      [...both, "--head", note, "--proof", none],
      [...both, "--export", none],
    ]) {
      const run = ran(["follow", ...given]);
      ends(run, 2);
      assert.match(run.stderr, /usage:/);
    }
    for (const command of ["verify-dir", "verify-receipt"])
      ends(ran([command, folder, ...both]), 2);
  });
});
