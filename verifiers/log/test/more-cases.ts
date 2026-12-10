// SPDX-License-Identifier: Apache-2.0
// Cases that tests/vectors/log/ does not have, in its form: each holds a check that could be taken
// out, or moved by one, with every vector still passing. A verifier in another language needs them as
// much as this one, so they belong there; one that a vector file gains is to be taken out of here.
// It uses nothing of Node, so that Chromium runs the same cases.
//
// Three things are more than the vectors' form has today: `at: null` (the code has no place), a
// client step's `evidence`, and a pull's `times` and `log_keys` (cases.ts says what each is).
import { type Bytes, concat, framed, H, text, u64 } from "../src/bytes.js";
import { fromHex, toBase64, toHex } from "../src/index.js";
import { type Case, parseVectors, shown } from "./cases.js";
import {
  add,
  BASE,
  challenge,
  encoded,
  L,
  named,
  type Parts,
  type Point,
  type Signer,
  signatureLine,
  signer,
  smallOrderEncodings,
  smallOrderPoints,
  decoded,
  times,
  toLittle,
} from "./ed25519.js";
import {
  around,
  between,
  bridge,
  ENGINE,
  type Event,
  firstEvent,
  headText,
  introduction,
  leafHash,
  type Made,
  recallsHash,
  REGISTRY,
  signed,
  treeOf,
} from "./made.js";

type Input = Record<string, unknown>;
type Result = { readonly output: unknown } | { readonly error: string; readonly at: bigint | null };
/** The inputs of the vectors, by file and name. Each call gives a copy. */
type Given = (file: string, name: string) => Input;

const ZERO = new Uint8Array(32);
const MAX = 2n ** 63n - 1n;
const refused = (error: string, at: bigint | null = null): Result => ({ error, at });
const trust = (keys: readonly { text: string }[], more: Input = {}): Input => ({
  origin: ENGINE,
  kind: "engine",
  from: 1n,
  keys: keys.map((key) => key.text),
  ...more,
});
const base64s = (hashes: readonly Bytes[]): string[] => hashes.map(toBase64);
const hexes = (hashes: readonly Bytes[]): string[] => hashes.map(toHex);

/** `json` with white space after it, `length` bytes in all. */
const padded = (json: string, length: number): string =>
  json + " ".repeat(length - text(json).length);

/** A JSON document's text, less or with some of its members. */
function edited(json: unknown, change: (document: any) => void): string {
  const document: unknown = JSON.parse(json as string);
  change(document);
  return JSON.stringify(document);
}

class Cases {
  readonly held: Case[] = [];

  add(name: string, input: Input, result: Result): void {
    this.held.push({ name, input, ...result });
  }
}

async function canonical(cases: Cases): Promise<void> {
  const json = (value: string): Input => ({ json: toBase64(text(value)) });
  const objects = (depth: number): string => `${'{"a":'.repeat(depth)}1${"}".repeat(depth)}`;
  cases.add("objects nested 256 deep", json(objects(256)), { output: { canonical: objects(256) } });
  for (const [name, value] of [
    ["objects nested 257 deep", objects(257)],
    ["an escape there is not", '"\\x"'],
    ["an escape in upper case", '"\\N"'],
    ["a \\u of two digits", '"\\u12"'],
    ["a \\u with a letter that is no digit", '"\\u12G4"'],
    ["a \\u with a space", '"\\u 123"'],
    ["a string that ends in a backslash", '"\\'],
    ["a string with no end", '"a'],
    ["an array with no comma", "[1 2]"],
    ["an array with a comma more", "[1,]"],
    ["an array with no end", "[1"],
    ["an object with no colon", '{"a" 1}'],
    ["an object with a comma more", '{"a":1,}'],
    ["an object with no end", '{"a":1'],
    ["a key that is no string", "{1:1}"],
    ["a no-break space", " null"],
  ] as const) {
    cases.add(name, json(value), refused("malformed"));
  }
  cases.add("white space wherever JSON has it", json(' \t\r\n{ "a" : [ 1 , 2 , [ ] , { } ] } '), {
    output: { canonical: '{"a":[1,2,[],{}]}' },
  });
}

async function inclusion(cases: Cases): Promise<void> {
  const largest = around(0n);
  const proof = await largest.inclusion(0n, MAX);
  const valid = {
    index: 0n,
    size: MAX,
    leaf_hash: toHex(await leafHash(u64(0n))),
    proof: hexes(proof),
    root: toHex(await largest.root(0n, MAX)),
  };
  cases.add("leaf 0 of 2^63 - 1, a proof of 63 hashes", valid, { output: { valid: true } });
  const wide = around(2n ** 62n);
  const [index, size] = [2n ** 62n, 2n ** 62n + 1n];
  const last = {
    index,
    size,
    leaf_hash: toHex(await leafHash(u64(index))),
    proof: hexes(await wide.inclusion(index, size)),
    root: toHex(await wide.root(0n, size)),
  };
  cases.add("leaf 2^62 of 2^62 + 1", last, { output: { valid: true } });
  cases.add(
    "leaf 2^62 of 2^62 + 2, the proof of another size",
    { ...last, size: size + 1n },
    refused("inclusion", index),
  );
  for (const [a, b] of [
    [33, 31],
    [31, 33],
  ] as const) {
    const [first, second] = [new Uint8Array(a).fill(1), new Uint8Array(b).fill(2)];
    const inner = await H(Uint8Array.of(1), ZERO, first);
    const root = await H(Uint8Array.of(1), inner, second);
    cases.add(
      `hashes of ${a} and ${b} bytes, leading to the root given`,
      {
        index: 0n,
        size: 4n,
        leaf_hash: toHex(ZERO),
        proof: hexes([first, second]),
        root: toHex(root),
      },
      refused("inclusion", 0n),
    );
  }
}

async function consistency(cases: Cases): Promise<void> {
  const add = async (first: bigint, second: bigint, name: string, result: Result) => {
    const tree = between(first, second);
    const proof = await tree.consistency(first, second);
    const input = {
      first,
      second,
      proof: hexes(proof),
      first_root: toHex(await tree.root(0n, first)),
      second_root: toHex(await tree.root(0n, second)),
    };
    cases.add(name, input, result);
  };
  const valid = { output: { valid: true } };
  await add(3n, 2n ** 62n, "3 to 2^62, a proof of 63 hashes", valid);
  await add(2n ** 61n + 8n, 2n ** 62n + 9n, "2^61 + 8 to 2^62 + 9", valid);
  await add(3n, 2n ** 62n + 1n, "3 to 2^62 + 1, the 64 hashes of the proof", {
    error: "too_large",
    at: 2n ** 62n + 1n,
  });
}

/** A head of one leaf under a key that may be no signer's. */
const headOf = (time: bigint, size = 1n): string => headText(ENGINE, size, ZERO, time);
const shownHead = (time: bigint, size = 1n, origin = ENGINE): Result => ({
  output: { origin, size, root: toBase64(ZERO), time },
});

async function ed25519(cases: Cases, key: Signer): Promise<void> {
  const points = smallOrderPoints();
  // Two signatures under a key A of small order that nobody made, and that a library which checks no
  // more than SB = R + hA takes: S = 0 with the R of small order that fits, and any S with R = SB,
  // which is of no small order, where h makes hA vanish.
  const ordinary = encoded(times(5n, BASE));
  for (const publicKey of smallOrderEncodings()) {
    const held = await named(ENGINE, publicKey);
    const point = decoded(publicKey);
    if (point === undefined) throw new Error("a small-order encoding that decodes to nothing");
    const forged = async (forms: readonly (readonly [R: Bytes, S: bigint])[]): Promise<string> => {
      for (let time = 0n; ; time += 1n) {
        for (const [R, S] of forms) {
          const h = await challenge(R, publicKey, text(headOf(time)));
          const sum = add(decoded(R) as Point, times(h % 8n, point));
          if (toHex(encoded(sum)) !== toHex(encoded(times(S, BASE)))) continue;
          return `${headOf(time)}\n${signatureLine(ENGINE, held.id, concat(R, toLittle(S)))}`;
        }
      }
    };
    const small = points.map((R) => [encoded(R), 0n] as const);
    for (const [what, forms] of [
      ["S = 0", small],
      ["S = 5", [[ordinary, 5n]]],
    ] as const) {
      cases.add(
        `nobody's signature, ${what}, under the key of small order ${toHex(publicKey)}`,
        { entry: trust([held]), note: await forged(forms) },
        refused("signature", 1n),
      );
    }
  }
  const made = async (name: string, by: Signer, parts: Parts | undefined, result: Result) =>
    cases.add(
      name,
      { entry: trust([by]), note: `${headOf(1n)}\n${await by.line(headOf(1n), parts)}` },
      result,
    );
  const bad = refused("signature", 1n);
  const order8 = points[1]!;
  await made("an R and an S made by hand", key, { r: 5n }, shownHead(1n));
  await made("S with the group's order added", key, { r: 5n, more: L }, bad);
  await made("S with its highest bit set", key, { r: 5n, more: 2n ** 255n }, bad);
  await made("R the identity, by the key's holder", key, { r: 0n }, bad);
  await made(
    "R the identity, its y written as p + 1",
    key,
    { r: 0n, written: fromHex(`ee${"ff".repeat(30)}7f`) },
    bad,
  );
  await made("R with a point of order 8 added", key, { r: 5n, torsion: order8 }, bad);
  await made("R a point of order 8", key, { r: 0n, torsion: order8 }, bad);

  // A key of mixed order is one the equation with no cofactor takes where h is a multiple of 8, and
  // refuses elsewhere; with the cofactor it would take both.
  const mixed = await signer(ENGINE, 9, order8);
  const isTaken = async (time: bigint): Promise<boolean> => {
    const signature = await mixed.sign(headOf(time));
    const h = await challenge(signature.slice(0, 32), mixed.publicKey, text(headOf(time)));
    return h % 8n === 0n;
  };
  let [taken, not] = [0n, 0n];
  while (!(await isTaken(taken))) taken += 1n;
  while (await isTaken(not)) not += 1n;
  const entry = trust([mixed]);
  const note = (time: bigint): Promise<string> => signed(headOf(time), mixed);
  const name = "a key with a point of order 8 added";
  cases.add(`${name}, h a multiple of 8`, { entry, note: await note(taken) }, shownHead(taken));
  cases.add(`${name}, h no multiple of 8`, { entry, note: await note(not) }, bad);

  let y = 2;
  while (decoded(Uint8Array.of(y, ...ZERO.slice(1))) !== undefined) y += 1;
  const none = await named(ENGINE, Uint8Array.of(y, ...ZERO.slice(1)));
  const line = signatureLine(ENGINE, none.id, await key.sign(headOf(1n)));
  cases.add(
    "a key that is no point of the curve",
    { entry: trust([none]), note: `${headOf(1n)}\n${line}` },
    bad,
  );
}

/** A key of ML-DSA-65's form. No one can sign with it. */
async function mldsa65(): Promise<{ text: string; line(length: number): string }> {
  const key = new Uint8Array(1_952).fill(7);
  const id = (await H(text(`${ENGINE}\nmendari-mldsa65\n`), key)).slice(0, 4);
  return {
    text: `${ENGINE}+${toHex(id)}+mendari-mldsa65:${toBase64(key)}`,
    line: (length) => signatureLine(ENGINE, id, new Uint8Array(length)),
  };
}

async function note(cases: Cases, key: Signer): Promise<void> {
  const entry = trust([key]);
  const good = await signed(headOf(1n), key);
  const add = (name: string, held: string, result: Result, by: Input = entry): void =>
    cases.add(name, { entry: by, note: held }, result);

  add("size and time 2^63 - 1", await signed(headOf(MAX, MAX), key), shownHead(MAX, MAX));
  add("a time of 2^63", await signed(headOf(MAX + 1n), key), refused("malformed"));
  // A line by another key fills the note to its cap.
  const filled = (length: number): string => {
    const left = length - text(good).length - text("—  \n").length;
    const signature = 4 * Math.floor((left - 8) / 4);
    return `${good}— ${"k".repeat(left - signature)} ${"A".repeat(signature)}\n`;
  };
  add("a note of 16 KiB", filled(16_384), shownHead(1n));
  add("a note of 16 KiB and a byte", filled(16_385), refused("too_large"));

  const long = "o".repeat(255);
  const longKey = await signer(long, 1);
  add(
    "an origin of 255 bytes",
    await signed(headText(long, 1n, ZERO, 1n), longKey),
    shownHead(1n, 1n, long),
    trust([longKey], { origin: long }),
  );
  add("an empty origin", await signed(headText("", 1n, ZERO, 1n), key), refused("malformed"));
  const other = toBase64(new Uint8Array(5));
  for (const [what, name] of [
    ["U+0000", "a\0b"],
    ["a tab", "a\tb"],
    ["U+007F", "a\u007fb"],
    ["a plus sign", "a+b"],
  ] as const) {
    add(
      `${what} in the name of a key not held`,
      `${good}— ${name} ${other}\n`,
      refused("malformed"),
    );
  }
  add(
    "a line after U+2028 and other characters",
    `${good}x\u2028\u2014 k ${other}\n`,
    refused("malformed"),
  );
  add("a line with no key name", `${good}—  ${other}\n`, refused("malformed"));
  add(
    "a line of a key not held, one byte after its key id",
    `${good}— k ${other}\n`,
    shownHead(1n),
  );
  add("a note after a byte order mark", `﻿${good}`, refused("malformed"));
  const line = await key.line(headOf(1n));
  add(
    "four lines, the last not ended",
    `${good}${line.repeat(3)}`.slice(0, -1),
    refused("malformed"),
  );
  add(
    "five lines, the last not ended (two codes)",
    `${good}${line.repeat(4)}`.slice(0, -1),
    refused("too_large"),
  );

  const companion = await mldsa65();
  for (const length of [3_308, 3_310]) {
    add(
      `an ML-DSA-65 signature of ${length} bytes`,
      good + companion.line(length),
      refused("signature", 1n),
      trust([key, companion]),
    );
  }
  await ed25519(cases, key);
}

async function keys(cases: Cases, key: Signer): Promise<void> {
  const entry = trust([key]);
  interface Document {
    origin: string;
    root: Input;
    introductions: unknown;
  }
  const document = (change: Partial<Document & Input> = {}): string =>
    shown({
      format: "mendari.log-keys/1",
      origin: ENGINE,
      kind: "engine",
      root: { from: 1n, keys: [key.text] },
      introductions: [],
      ...change,
    });
  const add = (name: string, log_keys: string, result: Result, by: Input = entry): void =>
    cases.add(name, { entry: by, log_keys, size: 1n }, result);
  const root = (held: readonly string[], more: Input = {}): Input => ({
    root: { from: 1n, keys: held, ...more },
  });
  const [bad, large] = [refused("malformed"), refused("too_large")];
  const companion = await mldsa65();

  add("a root of one key, the entry of two", document(), refused("keys"), trust([key, companion]));
  add(
    "a root of two keys, the entry of one",
    document(root([key.text, companion.text])),
    refused("keys"),
  );
  add(
    "a root of two keys, the entry's in the other order",
    document(root([key.text, companion.text])),
    { output: { entry: trust([companion, key]) } },
    trust([companion, key]),
  );
  add(
    "a root of the entry's keys from 2",
    document(root([key.text], { from: 2n })),
    refused("keys"),
  );
  add("a member of root the format does not name", document(root([key.text], { x: 1n })), bad);
  add("a list of 256 KiB", padded(document(), 262_144), { output: { entry } });
  add("a list of 256 KiB and a byte", padded(document(), 262_145), large);

  const chain: string[] = [];
  let held = key;
  for (let i = 0; i < 16; i += 1) {
    const next = await signer(ENGINE, 20 + i);
    chain.push(await introduction(next, BigInt(i + 2), [held, next]));
    held = next;
  }
  cases.add(
    "16 introductions",
    { entry, log_keys: document({ introductions: chain }), size: 17n },
    { output: { entry: trust([held], { from: 17n }) } },
  );

  // The order in which members are read, and a key's fields.
  const without = (name: string, held: string): string => edited(held, (read) => delete read[name]);
  const three = root([key.text, key.text, key.text]);
  const many = { introductions: new Array(17).fill("") };
  const longName = (await signer("o".repeat(256), 1)).text;
  const otherName = (await signer("other.example/log", 1)).text;
  add(
    "an origin of 256 bytes, no introductions (two codes)",
    without("introductions", document({ origin: "o".repeat(256) })),
    large,
  );
  add("three keys and a member not named (two codes)", document({ ...three, x: 1n }), large);
  add(
    "three keys and a member of root not named (two codes)",
    document(root([key.text, key.text, key.text], { x: 1n })),
    large,
  );
  add("17 introductions and a member not named (two codes)", document({ ...many, x: 1n }), large);
  add(
    "17 introductions and a member of root not named (two codes)",
    document({ ...many, ...root([key.text], { x: 1n }) }),
    bad,
  );
  add(
    "a key of another name, the next one's of 256 bytes (two codes)",
    document(root([otherName, longName])),
    bad,
  );
  add(
    "a key's name of 256 bytes, the next one's another (two codes)",
    document(root([longName, otherName])),
    large,
  );
  add("a key of 256 bytes with no plus sign", document(root(["a".repeat(256)])), bad);
  add(
    "a key whose name is 256 bytes, with one plus sign",
    document(root([`${"a".repeat(256)}+00`])),
    bad,
  );
  add("a key followed by a newline", document(root([`${key.text}\n`])), bad);
  add(
    "an Ed25519 key of another type byte",
    document(root([(await named(ENGINE, key.publicKey, 2)).text])),
    bad,
  );
  add("an origin with a newline", document({ origin: `${ENGINE}\nx` }), bad);
  add("an empty origin", document({ origin: "" }), bad);
  const twoLines = await signer(`${ENGINE}\nx`, 1);
  add(
    "an origin with a newline, and its key's name",
    document({ origin: twoLines.name, ...root([twoLines.text]) }),
    bad,
  );
  const [, id = "", typed = ""] = /\+([0-9a-f]{8})\+(.*)$/.exec(key.text) ?? [];
  add("a key id of 3 bytes", document(root([`${ENGINE}+${id.slice(0, 6)}+${typed}`])), bad);
  add("an empty key id", document(root([`${ENGINE}++${typed}`])), bad);
  add("a key id with a newline", document(root([`${ENGINE}+${id}\n+${typed}`])), bad);
  const type2 = toBase64(concat(Uint8Array.of(2), key.publicKey));
  add(
    "an Ed25519 key of another type byte, under the id it has with its own",
    document(root([`${ENGINE}+${id}+${type2}`])),
    bad,
  );
  add("keys that are no list", document({ root: { from: 1n, keys: key.text } }), bad);
  add("introductions that are no list", document({ introductions: {} }), bad);
  const zero = await introduction(held, 0n, [key, held]);
  add("an introduction from 0 (two codes)", document({ introductions: [zero] }), bad);
}

/** A log of its bridge and one event, the head's recalls where it is a registry's, and the event's
 * receipt. */
async function oneEvent(
  key: Signer,
  event: Event,
  recalls?: Bytes,
): Promise<{ note: string; receipt: Input; hash: string }> {
  const kind = recalls === undefined ? "engine" : "registry";
  const { entry, hash } = await firstEvent(kind, event);
  const tree = treeOf([bridge(kind, key.name), entry]);
  const note = await signed(headText(key.name, 2n, await tree.root(0n, 2n), 5n, recalls), key);
  const receipt = {
    format: "mendari.log-receipt/1",
    origin: key.name,
    index: 1n,
    leaf: toBase64(entry),
    proof: base64s(await tree.inclusion(1n, 2n)),
    head: note,
    event: { payload: event.payload },
  };
  return { note, receipt, hash };
}

async function receipt(cases: Cases, key: Signer, given: Given): Promise<void> {
  const bad = refused("malformed");
  const plain = (): Input => given("receipt", "a decision's receipt under PHI mode off");
  const salted = (): Input => given("receipt", "the salt from the receipt");
  const kept = (): Input => given("receipt", "the salt from the pending receipt");
  const short = toBase64(new Uint8Array(31));
  const change = (name: string, input: Input, member: string, edit: (held: any) => void): void =>
    cases.add(name, { ...input, [member]: edited(input[member], edit) }, bad);

  change("a member of event not named", plain(), "receipt", (held) => (held.event.x = 1));
  change("an event with no payload", plain(), "receipt", (held) => (held.event = {}));
  change("a member of answer not named", salted(), "receipt", (held) => (held.answer.x = 1));
  change("an answer with no salt in it", salted(), "receipt", (held) => (held.answer = {}));
  change(
    "a receipt's salt of 31 bytes",
    salted(),
    "receipt",
    (held) => (held.answer.salt = "A".repeat(42)),
  );
  change("a proof's hash of 31 bytes", plain(), "receipt", (held) => (held.proof[0] = short));
  change("a proof that is no list", plain(), "receipt", (held) => (held.proof = held.proof[0]));
  change(
    "a pending receipt's event_hash with a newline",
    kept(),
    "pending",
    (held) => (held.event_hash = `${held.event_hash.slice(0, 62)}\n0`),
  );
  change("a member of a pending receipt not named", kept(), "pending", (held) => (held.x = 1));
  change(
    "a member of a pending receipt's answer not named",
    kept(),
    "pending",
    (held) => (held.answer.x = 1),
  );
  change(
    "a pending receipt's event_hash of 31 bytes",
    kept(),
    "pending",
    (held) => (held.event_hash = "00".repeat(31)),
  );
  change(
    "a pending receipt's event_hash in upper case",
    kept(),
    "pending",
    (held) => (held.event_hash = held.event_hash.toUpperCase()),
  );
  change(
    "a pending receipt's salt of 31 bytes",
    kept(),
    "pending",
    (held) => (held.answer.salt = "A".repeat(42)),
  );

  const valid = { output: { index: 1n, size: 9n, ...shownLeaf(given) } };
  for (const [member, input, what] of [
    ["receipt", plain(), "a receipt"],
    ["pending", kept(), "a pending receipt"],
  ] as const) {
    const json = input[member] as string;
    cases.add(`${what} of 32 KiB`, { ...input, [member]: padded(json, 32_768) }, valid);
    cases.add(
      `${what} of 32 KiB and a byte`,
      { ...input, [member]: padded(json, 32_769) },
      refused("too_large"),
    );
  }

  // Which salt is taken: each wrong one is in its form.
  const wrong = "A".repeat(43);
  const caller = given("receipt", "a receipt, the answer and its salt");
  const withSalt = (json: unknown, salt: string): string =>
    edited(json, (held) => (held.answer = { salt }));
  cases.add(
    "the caller's salt before the receipt's",
    { ...caller, receipt: withSalt(caller["receipt"], wrong) },
    valid,
  );
  cases.add(
    "the caller's salt before the pending receipt's",
    { ...caller, pending: withSalt(kept()["pending"], wrong) },
    valid,
  );
  cases.add(
    "the receipt's salt before the pending one's",
    { ...salted(), pending: withSalt(kept()["pending"], wrong) },
    valid,
  );
  cases.add(
    "the receipt's salt wrong, the pending one's right",
    { ...kept(), receipt: withSalt(kept()["receipt"], wrong) },
    refused("answer", 1n),
  );

  const subject = "d-1";
  const made = async (name: string, payload: string, result: Result, answer?: string) => {
    const event = { org: "default", subject, kind: "decision.created", payload };
    const { receipt: held } = await oneEvent(key, event);
    const route = "POST /api/agents/{namespace}/{name}/decide";
    const asked = { route, body: toBase64(text(answer ?? "")), salt: wrong };
    const more = answer === undefined ? {} : { answer: asked };
    cases.add(name, { entry: trust([key]), receipt: shown(held), ...more }, result);
  };
  const answer = `{"id":"${subject}"}`;
  await made("a payload with no answer_sha256", '{"org":"default"}', refused("answer", 1n), answer);
  await made(
    "an answer_sha256 that is null",
    '{"answer_sha256":null,"org":"default"}',
    refused("answer", 1n),
    answer,
  );
  await made("an answer with no id", '{"org":"default"}', refused("answer", 1n), "{}");
  await made(
    "an answer whose id is a number",
    '{"org":"default"}',
    refused("answer", 1n),
    '{"id":1}',
  );
  await made("an answer with a member twice", '{"org":"default"}', bad, '{"id":"d-1","id":"d-1"}');
  const nul = await oneEvent(key, { org: "", subject, kind: "k", payload: "{}" });
  nul.receipt["event"] = { payload: "{}\0" };
  // `shown` writes U+0000 as the escape JSON has for it.
  cases.add(
    "U+0000 in a payload, not the leaf's (two codes)",
    { entry: trust([key]), receipt: shown(nul.receipt) },
    bad,
  );
}

const shownLeaf = (given: Given): Input => {
  // The subject and the hash are in the pending receipt kept beside the same decision's receipt.
  const { pending } = given("receipt", "the salt from the pending receipt");
  const { subject, event_hash } = JSON.parse(pending as string) as Record<string, string>;
  return { subject, event_hash, kind: "decision.created" };
};

async function answer(cases: Cases): Promise<void> {
  const salt = new Uint8Array(32);
  const add = async (name: string, body: string, view: string): Promise<void> => {
    const hash = await H(framed(text("mendari.answer/1")), framed(salt), framed(text(view)));
    const route = "POST /api/agents/{namespace}/{name}/decide";
    const input = { route, body: toBase64(text(body)), salt: "A".repeat(43) };
    cases.add(name, input, { output: { answer_sha256: toHex(hash) } });
  };
  await add(
    "actions that are no objects, kept",
    '{"id":"d","actions":[1,null,["release"],{"release":"t","a":{"release":1}}]}',
    '{"decision":{"actions":[1,null,["release"],{"a":{"release":1}}],"id":"d"},"outputs":{}}',
  );
  await add(
    "actions that are no array, kept",
    '{"id":"d","actions":{"release":"t"},"release":1,"outputs":null}',
    '{"decision":{"actions":{"release":"t"},"id":"d","release":1},"outputs":null}',
  );
}

async function stream(cases: Cases, key: Signer): Promise<void> {
  const payload = '{"org":"default"}';
  const { entry } = await firstEvent("engine", {
    org: "default",
    subject: "d",
    kind: "k",
    payload,
  });
  for (const [a, b] of [
    [33, 31],
    [31, 33],
  ] as const) {
    const proof = [new Uint8Array(a).fill(1), new Uint8Array(b).fill(2)];
    const inner = await H(Uint8Array.of(1), proof[0]!, await leafHash(entry));
    const root = await H(Uint8Array.of(1), inner, proof[1]!);
    const leaves = [{ index: 1n, leaf: toBase64(entry), payload, proof: base64s(proof) }];
    const note = await signed(headText(ENGINE, 4n, root, 1n), key);
    cases.add(
      `a proof of hashes of ${a} and ${b} bytes, leading to the head's root`,
      { entry: trust([key]), org: "default", note, asked: null, leaves },
      refused("inclusion", 1n),
    );
  }
  cases.add(
    "none served of a stream from its start",
    {
      entry: trust([key]),
      org: "none",
      note: await signed(headOf(1n), key),
      asked: null,
      leaves: [],
    },
    { output: { leaves: 0n } },
  );
}

async function client(cases: Cases, key: Signer): Promise<void> {
  const [T0, MINUTE] = [1_796_112_000_000n, 60_000n];
  const entries = (from: number, change: bigint): Bytes[] =>
    Array.from({ length: 20 }, (_, i) => u64(BigInt(i) + (i < from ? 0n : change)));
  const honest = treeOf(entries(0, 0n));
  const forked = treeOf(entries(2, 100n));
  const log_keys = (introductions: readonly string[]): string =>
    shown({
      format: "mendari.log-keys/1",
      origin: ENGINE,
      kind: "engine",
      root: { from: 1n, keys: [key.text] },
      introductions,
    });
  const head = async (size: bigint, time = T0, tree: Made = honest): Promise<string> =>
    signed(headText(ENGINE, size, await tree.root(0n, size), time), key);
  const step = (note: string, clock: bigint, proof: readonly Bytes[] = []): Input => ({
    source: "engine",
    note,
    clock,
    proof: base64s(proof),
    newest: true,
  });
  const exported = (note: string, clock: bigint, proof: readonly Bytes[] = []): Input => ({
    source: "export",
    note,
    clock,
    proof: base64s(proof),
    log_keys: log_keys([]),
  });
  const state = (
    size: bigint,
    U: readonly (readonly [bigint, bigint])[],
    more: Input = {},
  ): Input => ({
    K: { size, time: T0 },
    I: [],
    U,
    fork: false,
    ...more,
  });
  const add = (name: string, steps: Input[], after: Input[]): void =>
    cases.add(name, { entry: trust([key]), steps }, { output: { after } });

  // The client's own clock set back between two heads: the one accepted last is the older.
  const ten: readonly [bigint, bigint] = [10n, T0 + 50n * MINUTE];
  const both = [ten, [20n, T0]] as const;
  const setBack = [
    step(await head(10n), T0 + 50n * MINUTE),
    step(await head(20n), T0, await honest.consistency(10n, 20n)),
  ];
  const first = [state(10n, [ten]), state(20n, both)];
  const five = await honest.consistency(5n, 20n);
  for (const [minutes, at] of [
    [60n, undefined],
    [61n, 20n],
    [111n, 10n],
  ] as const) {
    const given = at === undefined ? {} : { code: "stale_export", at };
    add(
      `the client's clock set back, an export behind ${minutes} minutes on`,
      [...setBack, exported(await head(5n), T0 + minutes * MINUTE, five)],
      [...first, state(20n, both, given)],
    );
  }

  add(
    "an export check with no head kept",
    [exported(await head(5n), T0)],
    [{ K: null, I: [], U: [], fork: false }],
  );
  const nine: readonly [bigint, bigint] = [9n, T0];
  const small = step(await head(5n), T0, await honest.consistency(5n, 9n));
  add(
    "a smaller newest head, then a heartbeat, then the smaller again",
    [step(await head(9n), T0), small, step(await head(9n, T0 + 1n), T0), small],
    [
      state(9n, [nine]),
      state(9n, [nine], { code: "rolled_back", at: 5n }),
      state(9n, [nine], { K: { size: 9n, time: T0 + 1n } }),
      state(9n, [nine], { K: { size: 9n, time: T0 + 1n } }),
    ],
  );

  // What is kept of a fork: the kept note, then the other, and the proof where their sizes differ.
  const shows = async (
    name: string,
    kept: string,
    size: bigint,
    other: string,
    at: bigint,
    proof: readonly Bytes[],
    isOneSize = false,
  ) => {
    const evidence = { notes: [kept, other], proof: isOneSize ? [] : base64s(proof) };
    add(
      `the evidence of a fork: ${name}`,
      [step(kept, T0), step(other, T0, proof), step(kept, T0)],
      [
        state(size, [[size, T0]], { evidence: null }),
        state(size, [[size, T0]], { fork: true, code: "fork", at, evidence }),
        state(size, [[size, T0]], { fork: true, code: "fork", at: null, evidence }),
      ],
    );
    const evidenceAtExport = [
      state(size, [[size, T0]]),
      state(size, [[size, T0]], { fork: true, code: "fork", at, evidence }),
    ];
    add(
      `the evidence of a fork at an export check: ${name}`,
      [step(kept, T0), exported(other, T0, proof)],
      evidenceAtExport,
    );
  };
  const [five5, nine9] = [await head(5n), await head(9n)];
  const [other5, other9] = [await head(5n, T0, forked), await head(9n, T0, forked)];
  await shows("a larger head", five5, 5n, other9, 9n, await forked.consistency(5n, 9n));
  await shows("a smaller head", nine9, 9n, other5, 5n, await honest.consistency(5n, 9n));
  await shows(
    "one size, a proof served",
    nine9,
    9n,
    other9,
    9n,
    await honest.consistency(5n, 9n),
    true,
  );

  const [a, b] = [await signer(ENGINE, 2), await signer(ENGINE, 3)];
  const [toA, toB] = [await introduction(a, 100n, [key, a]), await introduction(b, 100n, [key, b])];
  const withKeys = (note: string): Input => ({ ...step(five5, T0), log_keys: log_keys([note]) });
  const taken = state(5n, [[5n, T0]], { I: [100n] });
  add(
    "the evidence of a fork: two lists of introductions",
    [withKeys(toA), withKeys(toB)],
    [taken, { ...taken, fork: true, code: "fork", at: null, evidence: { lists: [[toA], [toB]] } }],
  );
}

async function registry(cases: Cases, key: Signer, given: Given): Promise<void> {
  const [version, digest, archive] = ["acme/triage@1.0.0", "00".repeat(32), text("an archive")];
  const entry = { origin: REGISTRY, kind: "registry", from: 1n, keys: [key.text] };
  type Item = { version: string; index: unknown; event_hash: string };
  const pull = async (
    payload: Input = {},
    items: readonly Item[] = [],
    list: Input = {},
    by = key,
    event: Partial<Event> = {},
  ): Promise<Input> => {
    const published = {
      agent: "acme/triage",
      archive_sha256: toHex(await H(archive)),
      digest,
      version: "1.0.0",
      ...payload,
    };
    const held = {
      org: "acme",
      subject: version,
      kind: "agent.published",
      payload: shown(published),
      ...event,
    };
    const { note, receipt } = await oneEvent(by, held, await recallsHash(items));
    const recalls = {
      format: "mendari.registry-recalls/1",
      origin: REGISTRY,
      size: 2n,
      recalls: items,
      ...list,
    };
    return {
      entry,
      kept: null,
      version,
      note,
      proof: [],
      recalls: shown(recalls),
      receipt: shown(receipt),
      archive: toBase64(archive),
      digest,
      clock: 5n,
      max_age: 21_600_000n,
    };
  };
  const valid = { output: { K: { size: 2n, time: 5n } } };
  const [bad, other] = [refused("malformed"), refused("artifact", 1n)];
  cases.add("a pull of the registry's one event", await pull(), valid);
  cases.add(
    "a payload of another version, under the version's subject",
    await pull({ version: "9.9.9" }),
    other,
  );
  // The same namespace, so that the leaf's stream is still the payload's.
  cases.add(
    "a payload of another agent, under the version's subject",
    await pull({ agent: "acme/other" }),
    other,
  );

  for (const member of ["agent", "version", "archive_sha256", "digest"]) {
    // With no `agent` the stream is the payload's `namespace`.
    const payload = { [member]: undefined, namespace: "acme" };
    cases.add(`a payload with no ${member}`, await pull(payload), other);
  }

  const item = (held: string, more: Partial<Item> = {}): Item => ({
    version: held,
    index: 1n,
    event_hash: "00".repeat(32),
    ...more,
  });
  const listed = async (name: string, held: Item, result: Result): Promise<void> =>
    cases.add(name, await pull({}, [held]), result);
  const suffixed = (length: number): string => `a/b@1.0.0-${"x".repeat(length - 6)}`;
  await listed("a listed version of 64 bytes", item(suffixed(64)), valid);
  await listed("a listed version of 65 bytes", item(suffixed(65)), bad);
  await listed("a listed version with a newline and more", item("a/b@1.0.0\nx"), bad);
  await listed("a listed version after a line of its own", item("x\na/b@1.0.0"), bad);
  await listed("a listed version with a final newline", item("a/b@1.0.0\n"), bad);
  await listed("a listed version with an empty suffix", item("a/b@1.0.0-"), bad);
  await listed("a listed version of two numbers", item("a/b@1.0"), bad);
  const [name63, name64] = ["n".repeat(63), "n".repeat(64)];
  await listed("a namespace and a name of 63", item(`${name63}/${name63}@1.0.0+b`), valid);
  await listed("a namespace of 64", item(`${name64}/b@1.0.0`), bad);
  await listed("a name of 64", item(`a/${name64}@1.0.0`), bad);
  await listed("a namespace that starts with a hyphen", item("-a/b@1.0.0"), bad);
  await listed("a name that starts with a hyphen", item("a/-b@1.0.0"), bad);
  await listed("an item's member not named", { ...item("a/b@1.0.0"), x: 1n } as Item, bad);
  await listed("an item's index a string", item("a/b@1.0.0", { index: "1" }), bad);
  await listed("an item's index below 0", item("a/b@1.0.0", { index: -1n }), bad);
  await listed("an item's index of 2^63", item("a/b@1.0.0", { index: MAX + 1n }), bad);
  await listed(
    "an item's event_hash of 31 bytes",
    item("a/b@1.0.0", { event_hash: "00".repeat(31) }),
    bad,
  );
  await listed(
    "an item's event_hash in upper case",
    item("a/b@1.0.0", { event_hash: "AA".repeat(32) }),
    bad,
  );
  cases.add("a member of the list not named", await pull({}, [], { x: 1n }), bad);
  cases.add("a list whose recalls are no list", await pull({}, [], { recalls: {} }), bad);
  cases.add("a list of size 0 (two codes)", await pull({}, [], { size: 0n }), bad);
  cases.add(
    "a list whose origin is in no origin's form",
    await pull({}, [], { origin: "a b" }),
    refused("recalls", 2n),
  );

  cases.add(
    "a rolled-back head, pulled from three times",
    { ...given("registry", "a rolled-back head"), times: 3n },
    refused("rolled_back", rolledBackTo(given)),
  );

  const next = await signer(REGISTRY, 5);
  const log_keys = shown({
    format: "mendari.log-keys/1",
    origin: REGISTRY,
    kind: "registry",
    root: { from: 1n, keys: [key.text] },
    introductions: [await introduction(next, 2n, [key, next], REGISTRY)],
  });
  const rotated = await pull({}, [], {}, next);
  cases.add(
    "the first pull after a rotation, the keys served with the head",
    { ...rotated, log_keys },
    valid,
  );
  cases.add(
    "the first pull after a rotation, no keys served",
    rotated,
    refused("missing_signature", 2n),
  );
}

const rolledBackTo = (given: Given): bigint =>
  BigInt((given("registry", "a rolled-back head")["note"] as string).split("\n")[1]!);

/** Each file's cases, as a vector file's text. `read` gives a vector file's own text, whose valid
 * cases some of these change. */
export async function moreCases(
  read: (file: string) => string | Promise<string>,
): Promise<Map<string, string>> {
  const vectors = new Map<string, string>();
  for (const file of ["receipt", "registry"]) vectors.set(file, await read(file));
  const given: Given = (file, name) => {
    const { cases } = parseVectors(vectors.get(file) ?? "") as { cases: Case[] };
    const found = cases.find((held) => held.name === name);
    if (found === undefined) throw new Error(`${file}: no case ${name}`);
    return found.input;
  };
  const [engine, hub] = [await signer(ENGINE, 1), await signer(REGISTRY, 4)];
  const makers: Record<string, (cases: Cases) => Promise<void>> = {
    answer,
    canonical,
    client: (cases) => client(cases, engine),
    consistency,
    inclusion,
    keys: (cases) => keys(cases, engine),
    note: (cases) => note(cases, engine),
    receipt: (cases) => receipt(cases, engine, given),
    registry: (cases) => registry(cases, hub, given),
    stream: (cases) => stream(cases, engine),
  };
  const files = new Map<string, string>();
  for (const [file, make] of Object.entries(makers)) {
    const cases = new Cases();
    await make(cases);
    files.set(file, shown({ format: "mendari.log-vectors/1", file, cases: cases.held }));
  }
  return files;
}
