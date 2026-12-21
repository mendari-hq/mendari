// SPDX-License-Identifier: Apache-2.0
// What no vector can hold: how this verifier asks WebCrypto and a reader of files, what it does with
// its caller's buffers and its caller's mistakes, its library's answers, and forms that take a tree or
// a list too large to keep beside the others. It uses nothing of Node: own.test.ts runs it there, and
// browser.spec.ts in Chromium.
import { type Bytes, concat, copyOf, equal, text, whole } from "../src/bytes.js";
import { tilePath } from "../src/directory.js";
import * as log from "../src/index.js";
import { mldsa65Verifies } from "../src/mldsa65.js";
import known from "./known-answers.json" with { type: "json" };
import {
  bridge,
  chainOf,
  consistencyOf,
  ed25519,
  exportedHead,
  exportOf,
  headText,
  held,
  leafHash,
  logKeys,
  mldsa65,
  NONCE,
  ORIGIN,
  rootOf,
  signed,
  type Signer,
  signer,
} from "./made.js";

/** Reads a vector file's text: some of these start from a valid case. */
type ReadVectors = (file: string) => string | Promise<string>;

function ok(condition: boolean, what: string): void {
  if (!condition) throw new Error(what);
}

/** How a check ends: `valid`, a code and its place, or the name of any other error. */
async function ending(check: () => unknown): Promise<string> {
  try {
    await check();
    return "valid";
  } catch (error) {
    return error instanceof log.Refused ? error.message : (error as Error).name;
  }
}

async function ends(wanted: string, check: () => unknown, what = ""): Promise<void> {
  const given = await ending(check);
  ok(given === wanted, `${what}: expected ${wanted}, got ${given}`);
}

const entryOf = (...keys: readonly Signer[]): Promise<log.TrustEntry> =>
  log.trustEntry({ origin: ORIGIN, kind: "engine", from: 1n, keys: keys.map((key) => key.text) });
const trustOf = async (...keys: readonly Signer[]): Promise<log.Trust> => ({
  entry: await entryOf(...keys),
  introductions: [],
});

const ROOT = new Uint8Array(32);
const ENTRIES = [0, 1, 2, 3, 4].map((i) => Uint8Array.of(i));
const cleared = (...buffers: readonly Uint8Array[]): void =>
  buffers.forEach((bytes) => bytes.fill(0));

async function encodings(): Promise<void> {
  const forms: [(value: string) => unknown, string[]][] = [
    [log.fromBase64, ["AA", "AA=", "AB==", "AA==\n", " AA==", "A===", "====", "AA=A", "-_8="]],
    [log.fromBase64Url, ["A", "AAAAA", "AB", "AA==", "+/8"]],
    [log.fromHex, ["0", "0A", "0x", " 0", "٠٠"]],
    [text, ["a\0", "\ud83d"]],
    [whole, ["9223372036854775808", "", "1\n", " 1", "+1", "01", "1_0", "0x1", "1n", "1e1"]],
  ];
  for (const [decode, refused] of forms)
    for (const value of refused) await ends("malformed", () => decode(value), value);
  for (let length = 0; length < 70; length += 1) {
    const bytes = crypto.getRandomValues(new Uint8Array(length));
    ok(equal(log.fromBase64(log.toBase64(bytes)), bytes), "base64");
    ok(equal(log.fromHex(log.toHex(bytes)), bytes), "hex");
    ok(log.toBase64(bytes) === btoa(String.fromCharCode(...bytes)), "the platform's base64");
  }
}

async function calendar(): Promise<void> {
  const padded = (value: number, length: number): string => `${value}`.padStart(length, "0");
  const years = [0, 1, 3, 4, 5, 99, 100, 101, 399, 400, 401, 1600, 1900, 1970, 2000, 2023, 2024];
  for (const year of [...years, 2100, 2400, 2401, 9999]) {
    for (let month = 0; month <= 13; month += 1) {
      for (let day = 0; day <= 32; day += 1) {
        const date = new Date(0);
        date.setUTCFullYear(year, month - 1, day);
        const isDay = year > 0 && date.getUTCMonth() === month - 1 && date.getUTCDate() === day;
        const time = `${padded(year, 4)}-${padded(month, 2)}-${padded(day, 2)}T00:00:00.000+00:00`;
        if (isDay) ok(log.ms(time) === BigInt(date.getTime()), time);
        else await ends("time", () => log.ms(time), time);
      }
    }
  }
}

/** Runs `run` with some of WebCrypto's functions replaced. */
async function withSubtle(
  replaced: Partial<Pick<SubtleCrypto, "importKey" | "verify">>,
  run: () => Promise<void>,
): Promise<void> {
  Object.entries(replaced).forEach(([name, value]) =>
    Object.defineProperty(crypto.subtle, name, { value, configurable: true }),
  );
  try {
    await run();
  } finally {
    for (const name of Object.keys(replaced)) Reflect.deleteProperty(crypto.subtle, name);
  }
}

/** Section 7.2's steps 1 and 2, where WebCrypto makes neither: some do, and then no vector tells. */
async function points(): Promise<void> {
  const little = (value: bigint): Bytes =>
    Uint8Array.from({ length: 32 }, (_, i) => Number((value >> BigInt(8 * i)) & 255n));
  const P = 2n ** 255n - 19n;
  const Y = 2707385501144840649318225287225658788936804267575313519463743609750303402022n;
  const bad = [0n, 1n, P - 1n, Y, P - Y, ...Array.from({ length: 19 }, (_, i) => P + BigInt(i))];
  const good = [2n, P - 2n, Y + 1n, P - Y - 1n];
  const S = new Uint8Array(32);
  const ending = async (wanted: string, A: Bytes, signature: Bytes): Promise<void> => {
    const key = await ed25519(A, () => signature);
    const note = text(await signed(headText(1, ROOT), key));
    const trust = await trustOf(key);
    await ends(wanted, () => log.verifyHead(note, trust), log.toHex(concat(A, signature)));
  };
  await withSubtle({ verify: async () => true }, async () => {
    const fine = little(2n);
    for (const top of [0n, 2n ** 255n]) {
      for (const y of good) {
        await ending("valid", little(y + top), concat(fine, S));
        await ending("valid", fine, concat(little(y + top), S));
      }
      for (const y of bad) {
        await ending("signature at 1", little(y + top), concat(fine, S));
        await ending("signature at 1", fine, concat(little(y + top), S));
      }
    }
    for (const length of [1, 63, 65])
      await ending("signature at 1", fine, new Uint8Array(length).fill(2));
  });
}

async function noVerdict(): Promise<void> {
  const key = await signer();
  const [note, trust] = [text(await signed(headText(1, ROOT), key)), await trustOf(key)];
  for (const [name, wanted] of [
    ["DataError", "signature at 1"], // the key is no point
    ["NotSupportedError", "NotSupportedError"], // there is no Ed25519
  ] as const) {
    const importKey = async (): Promise<never> => {
      throw new DOMException("", name);
    };
    await withSubtle({ importKey }, () => ends(wanted, () => log.verifyHead(note, trust)));
  }
  await ends("valid", () => log.verifyHead(note, trust));
}

/** The library throws for a key of another length. No parser gives one, and a caller who made one by
 * hand learns nothing of the log. */
async function libraryError(): Promise<void> {
  const companion = await mldsa65();
  const note = text(await signed(headText(1, ROOT), companion));
  const { entry } = await trustOf(companion);
  const keys = entry.keys.map((key) => ({ ...key, publicKey: key.publicKey.slice(1) }));
  const trust = { entry: { ...entry, keys }, introductions: [] };
  await ends("RangeError", () => log.verifyHead(note, trust));
  const step = { note, clock: 1n, proof: [], newest: true };
  await ends("RangeError", () => log.engineStep(log.newClient(trust.entry), step));
}

/** Wycheproof's answers, for each way a signature can be malformed. One made with a context is not
 * valid here: section 7.2's is empty. */
function knownAnswers(): void {
  let checked = 0;
  for (const { publicKey, tests } of known.testGroups) {
    for (const { tcId, comment, msg, sig, result, ...more } of tests) {
      const wanted = result === "valid" && !("ctx" in more);
      const given = mldsa65Verifies(log.fromHex(publicKey), log.fromHex(msg), log.fromHex(sig));
      ok(given === wanted, `${tcId}, ${comment}: ${given}`);
      checked += 1;
    }
  }
  ok(checked === 21, `${checked} known answers`);
}

async function trustFile(): Promise<void> {
  const entry = { origin: ORIGIN, kind: "engine", from: 1, keys: [(await signer()).text] };
  const parse = (value: object) => () => log.parseTrustEntry(text(JSON.stringify(value)));
  await ends("valid", parse(entry));
  await ends("RangeError", parse({ ...entry, more: 1 }));
  await ends("RangeError", parse({ ...entry, from: 0 }));
  await ends("RangeError", () => log.parseTrustEntry(text("{")));
  await ends("RangeError", () => log.trustEntry({ ...entry, from: 1n, keys: [] }));
  await ends("RangeError", () => log.trustEntry({ ...entry, from: 1n, origin: "o".repeat(256) }));
}

/** A pull that a vector says is valid, and the state it starts from. */
async function validPull(
  read: ReadVectors,
  name: string,
): Promise<{ state: log.ClientState; pull: log.Pull }> {
  type Input = Record<"version" | "note" | "recalls" | "receipt" | "archive" | "digest", string> & {
    entry: object;
    kept: { note: string; clock: number } | null;
    proof: string[];
    clock: number;
  };
  const { cases } = JSON.parse(await read("registry")) as {
    cases: { name: string; input: Input }[];
  };
  const input = cases.find((one) => one.name === name)?.input;
  if (input === undefined) throw new Error(`no case ${name}`);
  let state = log.newClient(await log.parseTrustEntry(text(JSON.stringify(input.entry))));
  if (input.kept !== null) {
    const kept = { note: text(input.kept.note), clock: BigInt(input.kept.clock), proof: [] };
    ({ state } = await log.engineStep(state, { ...kept, newest: true }));
  }
  const { version, digest } = input;
  const pull = {
    version,
    digest,
    note: text(input.note),
    proof: input.proof.map(log.fromBase64),
    recalls: text(input.recalls),
    receipt: text(input.receipt),
    archive: log.fromBase64(input.archive),
    clock: BigInt(input.clock),
  };
  return { state, pull };
}
const FRESH = "a pull: a fresh head, the list in the order of its bytes";

async function mistakes(read: ReadVectors): Promise<void> {
  const { state, pull } = await validPull(read, FRESH);
  const run =
    (more: Partial<log.Pull>, from = state) =>
    async (): Promise<void> => {
      const { code } = await log.verifyPull(from, { ...pull, ...more });
      if (code !== undefined) throw new log.Refused(code);
    };
  await ends("valid", run({}));
  await ends("valid", run({ maxAge: 300_000n }));
  await ends("RangeError", run({ maxAge: 299_999n }));
  await ends("RangeError", run({ maxAge: 21_600_001n }));
  await ends("RangeError", run({ version: "acme/triage" }));
  await ends("RangeError", run({}, log.newClient(await entryOf(await signer()))));
  // Before the evidence of a fork, which refuses everything else.
  const forked = { ...state, fork: { of: "introductions", lists: [[], []] } } as const;
  await ends("fork", run({}, forked));
  await ends("RangeError", run({ maxAge: 299_999n }, forked));
  await ends("RangeError", run({ version: "acme/triage" }, forked));
  const engine = log.newClient(await entryOf(await signer()));
  await ends("RangeError", run({}, { ...engine, fork: forked.fork }));
}

async function longList(read: ReadVectors): Promise<void> {
  const { state, pull } = await validPull(read, FRESH);
  const list = JSON.parse(new TextDecoder().decode(pull.recalls)) as { recalls: object[] };
  const event_hash = "0".repeat(64);
  list.recalls = Array.from({ length: 130_000 }, (_, i) => ({
    version: `a/b@1.0.${i}`,
    index: 1,
    event_hash,
  }));
  const { code } = await log.verifyPull(state, { ...pull, recalls: text(JSON.stringify(list)) });
  ok(code === "recalls", `${code}`);
}

async function pullBuffers(read: ReadVectors): Promise<void> {
  const { state, pull } = await validPull(read, "a head that extends the kept one");
  const note = copyOf(pull.note);
  ok(pull.proof.length > 0, "no proof");
  const pulling = log.verifyPull(state, pull);
  cleared(pull.note, ...pull.proof);
  const pulled = await pulling;
  ok(pulled.code === undefined, `${pulled.code}`);
  ok(equal(pulled.state.kept?.note ?? ROOT, note), "another note is kept");
}

async function clientBuffers(): Promise<void> {
  const key = await signer();
  const others = ENTRIES.map((entry, i) => (i === 0 ? entry : Uint8Array.of(9)));
  const first = text(await signed(headText(3, await rootOf(ENTRIES.slice(0, 3))), key));
  const second = text(await signed(headText(5, await rootOf(others)), key));
  const proof = await consistencyOf(3, others);
  const empty = log.newClient(await entryOf(key));
  for (const isExport of [false, true]) {
    const note = copyOf(first);
    const keeping = log.engineStep(empty, { note, clock: 1n, proof: [], newest: true });
    cleared(note); // before the step is done, and so after it
    const { state, code } = await keeping;
    ok(code === undefined && equal(state.kept?.note ?? ROOT, first), "another note is kept");
    const served = { note: copyOf(second), clock: 1n, proof: proof.map(copyOf) };
    const keys = text(logKeys(key));
    const forking = isExport
      ? log.exportStep(state, { ...served, logKeys: keys })
      : log.engineStep(state, { ...served, newest: true });
    cleared(served.note, ...served.proof, keys);
    const { fork } = (await forking).state;
    if (fork?.of !== "heads") throw new Error("no evidence of two heads");
    const [kept, given] = [concat(...fork.notes, ...fork.proof), concat(first, second, ...proof)];
    ok(equal(kept, given), "other evidence is kept");
  }
}

/** A log of its bridge and one event, and that event's entry, payload and proof. */
async function oneEvent(key: Signer) {
  const payload = '{"org":"default"}';
  const fields = { prevHash: "0".repeat(64), subject: "d", kind: "k", time: "" };
  const entry = log.encodeLeaf("engine", {
    ...fields,
    type: "event",
    seq: 1n,
    org: "default",
    orgPrev: 0n,
    eventHash: await log.eventHash(fields, payload),
    nonce: NONCE,
  });
  const entries = [bridge(), entry];
  const note = await signed(headText(2, await rootOf(entries)), key);
  return { entry, payload, note, proof: [await leafHash(bridge())] };
}

async function receiptStep(): Promise<void> {
  const key = await signer();
  const { entry, payload, note, proof } = await oneEvent(key);
  const receipt = (): Bytes =>
    text(
      JSON.stringify({
        format: "mendari.log-receipt/1",
        origin: ORIGIN,
        index: 1,
        leaf: log.toBase64(entry),
        proof: proof.map(log.toBase64),
        head: note,
        event: { payload },
      }),
    );
  const client = log.newClient(await entryOf(key));
  const first = text(await signed(headText(1, await leafHash(bridge())), key));
  const kept = await log.engineStep(client, { note: first, clock: 1n, proof: [], newest: true });
  const between = [await leafHash(entry)]; // the proof from the bridge alone to both leaves
  const given = { receipt: receipt(), clock: 1n, proof: between, logKeys: text(logKeys(key)) };
  const taking = log.receiptStep(kept.state, given);
  cleared(given.receipt, given.logKeys, ...between);
  const taken = await taking;
  ok(taken.code === undefined && taken.checked?.index === 1n, `${taken.code}`);
  // Where its head is refused, nothing is said to be checked.
  const early = { receipt: receipt(), clock: -600_000n, proof: [] };
  const refused = await log.receiptStep(client, early);
  ok(refused.code === "time" && refused.checked === undefined, `${refused.code}`);
}

async function otherBuffers(): Promise<void> {
  const key = await signer();
  const { entry, payload, note, proof } = await oneEvent(key);
  const served = { index: 1n, entry: copyOf(entry), payload, proof };
  const of = { org: "default", note: text(note), asked: null, leaves: [served] };
  const streaming = log.verifyStream(await trustOf(key), of);
  cleared(served.entry);
  ok((await streaming).leaves === 1n, "another entry is read");

  const given = copyOf(entry);
  const leaf = log.decodeLeaf("engine", given);
  cleared(given);
  ok(leaf.type === "event" && equal(leaf.nonce, NONCE), "another nonce");
  ok(equal(log.encodeLeaf("engine", leaf), entry), "the leaf changed with its entry");

  const root = `mendari.log-root/1\n${ORIGIN}\nkind registry\n${key.text}\ntime 1\n`;
  const acceptance = await signer();
  const publicKey = copyOf(acceptance.publicKey);
  const rooting = log.rootFromIntroduction(text(await signed(root, acceptance)), publicKey);
  cleared(publicKey);
  ok((await rooting).keys[0]?.text === key.text, "another root");

  const hashes = concat(...(await Promise.all(ENTRIES.map(leafHash))));
  const tree = await log.Tree.of(hashes);
  cleared(hashes, tree.level(0), tree.level(1));
  ok(equal(await tree.root(5n), await rootOf(ENTRIES)), "the tree changed");
}

async function notMade(): Promise<void> {
  const leaf = { type: "bridge", origin: "o".repeat(256), seq: 0n, time: "" } as const;
  await ends("leaf", () => log.encodeLeaf("engine", { ...leaf, headHash: "0".repeat(64) }));
}

function tileNames(): void {
  const total = 2n ** 62n;
  for (const [level, n, of, path] of [
    ["0", 5n, total, "tile/0/005"],
    ["0", 999n, total, "tile/0/999"],
    ["1", 1_000n, total, "tile/1/x001/000"],
    ["entries", 1_234_067n, total, "tile/entries/x001/x234/067"],
    ["0", 1_234n, 1_234n * 256n + 1n, "tile/0/x001/234.p/1"],
  ] as const)
    ok(tilePath(level, n, of) === path, path);
}

async function thirdLevel(): Promise<void> {
  const key = await signer();
  const tree = await log.Tree.of(new Uint8Array(65_536 * 32).map((_, i) => i % 251));
  const files = await exportedHead(key, 65_536, await tree.root(65_536n));
  for (const level of [0, 1]) {
    const hashes = tree.level(8 * level);
    for (let n = 0; n * 8_192 < hashes.length; n += 1)
      files[tilePath(`${level}`, BigInt(n), 2n ** 62n)] = hashes.slice(n * 8_192, (n + 1) * 8_192);
  }
  const entry = await entryOf(key);
  const run = (third: Bytes) => () =>
    log.verifyDirectory(held({ ...files, "tile/2/000.p/1": third }), entry);
  await ends("tiles", run(new Uint8Array(32)));
  await ends("tiles at 0", run(tree.level(16))); // the tiles hold, and there is no bundle
}

/** `heads.jsonl` comes in parts, cut anywhere, and no part is asked for once a line is too long. */
async function headsInParts(): Promise<void> {
  const key = await signer();
  const files = await exportOf(key, [bridge()]);
  const entry = await entryOf(key);
  const heads = concat(files["heads.jsonl"]!, files["heads.jsonl"]!);
  for (const length of [1, 2, 7, heads.length / 2 - 1, heads.length / 2, heads.length / 2 + 1]) {
    const pool = new Uint8Array(length); // one buffer for every part
    const reader: log.ExportFiles = {
      ...held(files),
      async *parts() {
        for (let at = 0; at < heads.length; at += length) {
          const part = heads.subarray(at, at + length);
          pool.set(part);
          yield pool.subarray(0, part.length);
        }
      },
    };
    const checked = await log.verifyDirectory(reader, entry);
    ok(checked.heads === 2n, `parts of ${length}: ${checked.heads} heads`);
  }
  let asked = 0;
  const endless: log.ExportFiles = {
    ...held(files),
    async *parts() {
      for (; asked < 1_000; asked += 1) yield new Uint8Array(65_536).fill(0x20);
    },
  };
  await ends("too_large", () => log.verifyDirectory(endless, entry));
  ok(asked === 2, `${asked} parts of 64 KiB before the one that passes 128`);
}

/** The proofs the tiles give are RFC 9162's, of each size to each larger one, and across the second
 * level of them. A directory they are not whole in gives none. */
async function exportedProofs(): Promise<void> {
  const key = await signer();
  const entries = Array.from({ length: 600 }, (_, i) => text(`${i}`));
  const below = (second: number): number[] => Array.from({ length: second - 1 }, (_, i) => i + 1);
  const sizes = below(17).map((i): [number, number[]] => [i + 1, below(i + 1)]);
  for (const [second, firsts] of [...sizes, [600, [1, 255, 256, 257, 512, 599]] as const]) {
    const files = await exportOf(key, entries.slice(0, second));
    const checkpoint = files["checkpoint"]!;
    for (const first of firsts) {
      const proof = await log.exportedProof(held(files), checkpoint, BigInt(first));
      const wanted = await consistencyOf(first, entries.slice(0, second));
      ok(equal(concat(...proof), concat(...wanted)), `${first} to ${second}`);
    }
    const none = await log.exportedProof(held({ checkpoint }), checkpoint, 1n);
    ok(none.length === 0, "a proof of no tiles");
  }
  const files = held(await exportOf(key, entries.slice(0, 5)));
  const none = async (note: Bytes, kept: bigint): Promise<void> =>
    ok((await log.exportedProof(files, note, kept)).length === 0, "a proof of no larger head");
  await none(text(await signed(headText(5, ROOT), key)), 5n);
  await none(text(await signed(headText(5, ROOT), key)), 9n);
  await none(text("no head"), 1n);
  // A size no tile is of ends at the first tile asked for.
  const five = await signed(headText(5, ROOT), key);
  await none(text(five.replace("\n5\n", `\n${2n ** 63n - 1n}\n`)), 1n);
}

const heads = (follower: log.Follower): string =>
  follower.client.uncovered.map(({ size, received }) => `${size}:${received}`).join(" ");

/** How long each head waited, the caps, and what is no state. */
async function followers(): Promise<void> {
  const key = await signer();
  const entry = await entryOf(key);
  const roots = await Promise.all(
    [1, 2, 3, 4, 5].map((size) => rootOf(ENTRIES.slice(0, size))),
  );
  const note = async (size: number): Promise<Bytes> =>
    text(await signed(headText(size, roots[size - 1]!), key));
  const at = async (size: number, first: number, clock: bigint) => ({
    note: await note(size),
    clock,
    proof:
      first === 0 || first === size
        ? []
        : await consistencyOf(Math.min(first, size), ENTRIES.slice(0, Math.max(first, size))),
  });
  const keys = { logKeys: text(logKeys(key)) };
  const gap = (covered: log.Covered | null): string =>
    covered === null ? "none" : `${covered.ms} at ${covered.size}`;

  let follower = log.newFollower(entry);
  for (const [size, kept, clock] of [
    [2, 0, 100n],
    [3, 2, 50n], // the clock was set back
    [5, 3, 300n],
  ] as const)
    ({ follower } = await log.followHead(follower, await at(size, kept, clock)));
  ok(heads(follower) === "2:100 3:50 5:300", heads(follower));
  ok(gap(log.openGap(follower, 400n)) === "350 at 3", "the longest open gap is not the first's");
  ok(gap(log.openGap(follower, 0n)) === "0 at 2", "a clock set back gives a time below zero");
  ({ follower } = await log.followExport(follower, { ...(await at(3, 5, 400n)), ...keys }));
  ok(heads(follower) === "5:300" && follower.covered.length === 2, "two were covered");
  ok(gap(follower.longest) === "350 at 3", gap(follower.longest));
  ({ follower } = await log.followExport(follower, { ...(await at(5, 5, 301n)), ...keys }));
  ok(gap(follower.longest) === "350 at 3" && heads(follower) === "", "a shorter one is longest");

  // Past its cap a history drops its first, and never the longest of all.
  const many = Array.from({ length: 1_000 }, () => ({ size: 1n, ms: 1n }));
  const uncovered = [{ size: 2n, received: 0n }];
  const full = { ...follower, covered: many, client: { ...follower.client, uncovered } };
  const next = (await log.followExport(full, { ...(await at(5, 5, 7n)), ...keys })).follower;
  ok(next.covered.length === 1_000 && gap(next.covered.at(-1)!) === "7 at 2", "the last is kept");
  ok(gap(next.longest) === "350 at 3", "the longest was dropped");

  // Past theirs the heads that wait keep the first and the last, and say how many were dropped.
  const waiting = Array.from({ length: 10_000 }, (_, i) => ({ size: BigInt(i + 1), received: 9n }));
  const crowded = { ...follower, client: { ...follower.client, kept: null, uncovered: waiting } };
  const { follower: cut } = await log.followHead(crowded, await at(5, 0, 10n));
  const sizes = cut.client.uncovered.map(({ size }) => size);
  ok(sizes.length === 10_000 && sizes[0] === 1n && sizes.at(-2) === 9_999n, `${sizes.length}`);
  ok(sizes.at(-1) === 5n && cut.unmeasured === 1n, `${cut.unmeasured} not measured`);

  const written = new TextDecoder().decode(log.writeFollower(next));
  const reading = (document: string, by = entry) => () => log.readFollower(text(document), by);
  const same = await log.readFollower(text(written), entry);
  ok(equal(log.writeFollower(same), text(written)), "another state is read back");
  await ends("RangeError", reading(written, await entryOf(await signer())), "another entry");
  const forged = text(await signed(headText(5, ROOT), await signer()));
  for (const [from, to] of [
    ["mendari.log-follower/1", "mendari.log-follower/2"],
    ['"unmeasured":0', '"unmeasured":-1'],
    ['"unmeasured":0', '"unmeasured":0,"more":1'],
    ['"unmeasured":0', '"unmeasured":0,"unmeasured":0'],
    ['"uncovered":[]', '"uncovered":[{"size":6,"received":1}]'], // past the head kept
    ['"uncovered":[]', '"uncovered":[{"size":2,"received":1},{"size":2,"received":1}]'],
    ['"longest":{"ms":350', '"longest":{"ms":6'], // shorter than one that was covered
    ['"fork":null', '"fork":{}'],
    ['"fork":null', '"fork":{"lists":[[]]}'],
    ['"fork":null', '"fork":{"introductions":[],"notes":["",""],"proof":["AA"]}'],
    ['"introductions":[]', '"introductions":["AA"]'],
    [/"kept":"[^"]*"/, `"kept":"${log.toBase64(forged).replace(/=+$/, "")}"`],
    [/"covered":\[/, '"covered":[{"ms":1,"size":1},'], // one past the cap,
  ] as const) {
    const changed = written.replace(from, to);
    ok(changed !== written, `${from}`);
    await ends("RangeError", reading(changed), `${to}`.slice(0, 80));
  }
}

/** A state is read back whatever order its trust entry lists its keys in: they have none. */
async function reordered(): Promise<void> {
  const keys = [await signer(), await mldsa65()] as const;
  const [entry, other] = [await entryOf(...keys), await entryOf(keys[1], keys[0])];
  ok(entry.keys[0]?.text === other.keys[1]?.text, "the two entries are in one order");
  const note = text(await signed(headText(1, await leafHash(bridge())), ...keys));
  const served = { note, clock: 1n, proof: [] };
  const { follower, refused } = await log.followHead(log.newFollower(entry), served);
  ok(refused === undefined, `${refused?.message}`);
  const written = log.writeFollower(follower);
  const read = await log.readFollower(written, other);
  ok(read.client.kept?.head.size === 1n, "the head kept is not read back");
  ok(equal(log.writeFollower(read), written), "another state is written under the other order");
}

/** A state, and each note in it, is read up to its cap and no further. The notes of a fork are its
 * evidence, which nothing else measures: the others are verified again. */
async function stateCaps(): Promise<void> {
  const entry = await entryOf(await signer());
  const empty = log.newFollower(entry);
  const forkedBy = (length: number): Bytes => {
    const notes = [new Uint8Array(length), new Uint8Array(1)] as const;
    const fork = { of: "heads", notes, proof: [], introductions: [] } as const;
    return log.writeFollower({ ...empty, client: { ...empty.client, fork } });
  };
  await ends("valid", () => log.readFollower(forkedBy(log.MAX_NOTE), entry), "a note at its cap");
  const over = forkedBy(log.MAX_NOTE + 1);
  await ends("RangeError", () => log.readFollower(over, entry), "a note past its cap");

  const written = log.writeFollower(empty);
  const padded = new Uint8Array(log.MAX_STATE + 1).fill(0x20);
  padded.set(written);
  const atCap = padded.subarray(0, log.MAX_STATE);
  await ends("valid", () => log.readFollower(atCap, entry), "a state at its cap");
  await ends("RangeError", () => log.readFollower(padded, entry), "a state past its cap");
}

/** A reader may use one buffer again for every file: here for three tiles of a level, and as
 * many bundles, each of which would be lost to the next. */
async function oneBuffer(): Promise<void> {
  const key = await signer();
  const files = await exportOf(key, chainOf(600));
  const pool = new Uint8Array(131_072);
  const reader: log.ExportFiles = {
    ...held(files),
    read: async (path) => {
      const bytes = files[path];
      if (bytes === undefined) return null;
      pool.fill(0).set(bytes);
      return pool.subarray(0, bytes.length);
    },
  };
  const { leaves, streams } = await log.verifyDirectory(reader, await entryOf(key));
  ok(leaves === 600n && streams === 1n, `${leaves} leaves, ${streams} streams`);
}

/** A bundle is hashed and decoded from one copy, and a tile hashed twice from one: a buffer that
 * changes once the verifier has it changes no answer. It changes before any hash is ready, which
 * takes a task of its own. */
async function changedOnceGiven(): Promise<void> {
  const key = await signer();
  const entry = await entryOf(key);
  const chain = chainOf(600);
  const files = await exportOf(key, chain);
  const other = await exportOf(key, chain.with(300, chain[301]!));
  const run = (from: Readonly<Record<string, Bytes>>) => () =>
    log.verifyDirectory(
      {
        ...held(from),
        read: async (path) => {
          const given = from[path]?.slice();
          if (given === undefined) return null;
          void (async () => {
            for (let turn = 0; turn < 20; turn += 1) await null;
            cleared(given);
          })();
          return given;
        },
      },
      entry,
    );
  await ends("valid", run(files), "an honest export");
  const bundle = "tile/entries/001";
  await ends("tiles at 300", run({ ...files, [bundle]: other[bundle]! }), "another entry");
}

/** A reader that counts what it is asked for, and from the second time on gives `later`'s files. */
function rereading(
  files: Readonly<Record<string, Bytes>>,
  later: Readonly<Record<string, Bytes | undefined>> = {},
): { readonly reader: log.ExportFiles; readonly asked: Map<string, number> } {
  const asked = new Map<string, number>();
  const now = (path: string): Bytes | undefined => {
    const before = asked.get(path) ?? 0;
    asked.set(path, before + 1);
    return before > 0 && path in later ? later[path] : files[path];
  };
  const reader = {
    read: async (path: string) => now(path) ?? null,
    async *parts(path: string) {
      const bytes = now(path);
      if (bytes !== undefined) yield bytes;
    },
  };
  return { reader, asked };
}

/** No verdict rests on bytes that were not checked, whatever a second reading gives. */
async function changedBetween(): Promise<void> {
  const key = await signer();
  const entry = await entryOf(key);
  const chain = chainOf(600);
  const files = await exportOf(key, chain);
  const honest = rereading(files);
  await log.verifyDirectory(honest.reader, entry);
  const twice = [...honest.asked].filter(([, times]) => times > 1);
  ok(`${twice}` === "heads.jsonl,2", `read again: ${twice}`);
  ok(honest.asked.size === Object.keys(files).length, "a file that is not read");

  // An entry that is not its hash's is placed by its tile, read again, and only by that tile.
  const other = await exportOf(key, chain.with(300, chain[301]!));
  const [bundle, tile] = ["tile/entries/001", "tile/0/001"];
  const changed = { ...files, [bundle]: other[bundle]! };
  const run = (later: Readonly<Record<string, Bytes | undefined>>, from = changed) => () =>
    log.verifyDirectory(rereading(from, later).reader, entry);
  await ends("tiles at 300", run({}), "the same tile");
  await ends("tiles at 256", run({ [tile]: other[tile] }), "the tile of the changed bundle");
  await ends("tiles at 256", run({ [tile]: files[tile]!.slice(1) }), "a shorter tile");
  await ends("tiles at 256", run({ [tile]: undefined }), "no tile");

  // The heads are in their form at the first reading: what is verified is the second, form and all.
  const heads = files["heads.jsonl"]!;
  await ends("malformed", run({ "heads.jsonl": heads.slice(1) }, files), "another form");
  const forged = text(`${JSON.stringify({ note: await signed(headText(600, ROOT), key) })}\n`);
  await ends("malformed", run({ "heads.jsonl": forged }, files), "another head, not the checkpoint");
  const stranger = await exportOf(await signer(), chain);
  const unsigned = { "heads.jsonl": stranger["heads.jsonl"] };
  await ends("missing_signature at 600", run(unsigned, files), "another signer's");
}

export const OWN: Readonly<Record<string, (read: ReadVectors) => void | Promise<void>>> = {
  "a decoder takes only what its encoder writes": encodings,
  "the calendar is the platform's, for every day there is and is not": calendar,
  "a point that is not canonical or is of small order is refused before WebCrypto": points,
  "a WebCrypto with no Ed25519 gives no verdict": noVerdict,
  "an error of the ML-DSA-65 library is no verdict": libraryError,
  "ML-DSA-65 gives the known answers": knownAnswers,
  "a file of a trust entry is held to its form": trustFile,
  "a caller's mistake in a pull is no code": mistakes,
  "a recalled list near its cap is hashed whole": longList,
  "a pull's buffers may change once it began": pullBuffers,
  "a client keeps nothing of its caller's buffers": clientBuffers,
  "a receipt a client takes is checked only where its head is kept": receiptStep,
  "no result changes with its caller's buffers": otherBuffers,
  "an entry that would not decode is not made": notMade,
  "tiles are named in groups of three digits": tileNames,
  "the third level of the tiles is held": thirdLevel,
  "heads.jsonl is read in parts, and no further than its first line past the cap": headsInParts,
  "a reader may use one buffer for every file": oneBuffer,
  "a reader's buffer may change once it was given": changedOnceGiven,
  "a file that changes while it is checked passes nothing": changedBetween,
  "an export's tiles give the proof from a smaller head": exportedProofs,
  "a follower measures how long each head waited, and reads back only its own state": followers,
  "a follower's state is read back with its entry's keys in another order": reordered,
  "a follower's state and its notes are read up to their caps": stateCaps,
};
