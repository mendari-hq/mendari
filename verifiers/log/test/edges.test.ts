// SPDX-License-Identifier: Apache-2.0
// What the page says and no vector decides alone: each check here could be taken out of the
// verifier with every vector still passing.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, it } from "node:test";

import * as log from "../src/index.js";
import { directoryReader } from "../src/node-files.js";
import { smallOrderResults } from "./small-order.js";
import { VECTORS } from "./vector-files.js";

const ORIGIN = "engine.example/mendari/log";
const utf8 = (value: string): log.Bytes => new TextEncoder().encode(value);
const refused = (code: log.Code, at?: bigint) => (error: unknown) =>
  error instanceof log.Refused && error.code === code && (at === undefined || error.at === at);

interface Signer {
  readonly text: string;
  line(text: string): Promise<string>;
}

async function ed25519(name = ORIGIN, type = 1): Promise<Signer> {
  const pair = await crypto.subtle.generateKey({ name: "Ed25519" }, false, ["sign", "verify"]);
  const typed = log.concat(
    Uint8Array.of(type),
    new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey)),
  );
  const id = (await log.H(utf8(`${name}\n`), typed)).slice(0, 4);
  return {
    text: `${name}+${log.toHex(id)}+${log.toBase64(typed)}`,
    line: async (text) => {
      const signature = await crypto.subtle.sign({ name: "Ed25519" }, pair.privateKey, utf8(text));
      return `\u2014 ${name} ${log.toBase64(log.concat(id, new Uint8Array(signature)))}\n`;
    },
  };
}

/** A key of ML-DSA-65's form, whose lines hold `length` bytes that no key signed. */
async function mldsa65(length: number): Promise<Signer> {
  const key = new Uint8Array(1_952).fill(7);
  const id = (await log.H(utf8(`${ORIGIN}\nmendari-mldsa65\n`), key)).slice(0, 4);
  return {
    text: `${ORIGIN}+${log.toHex(id)}+mendari-mldsa65:${log.toBase64(key)}`,
    line: async () => `\u2014 ${ORIGIN} ${log.toBase64(log.concat(id, new Uint8Array(length)))}\n`,
  };
}

const trustIn = async (...signers: Signer[]): Promise<log.Trust> => ({
  entry: await log.trustEntry({
    origin: ORIGIN,
    kind: "engine",
    from: 1n,
    keys: signers.map(({ text }) => text),
  }),
  introductions: [],
});

const signed = async (text: string, ...signers: Signer[]): Promise<log.Bytes> =>
  utf8(`${text}\n${(await Promise.all(signers.map((signer) => signer.line(text)))).join("")}`);

const headText = (size: bigint | string, root = new Uint8Array(32)): string =>
  `${ORIGIN}\n${size}\n${log.toBase64(root)}\ntime 1\n`;

describe("encodings", () => {
  it("take only what their encoder writes", () => {
    for (const text of [
      "AA",
      "AA=",
      "AB==",
      "AA==\n",
      " AA==",
      "A===",
      "====",
      "AA=A",
      "-_8=",
      "AAA==AAA",
    ]) {
      assert.throws(() => log.fromBase64(text), refused("malformed"), text);
    }
    for (const text of ["A", "AAAAA", "AB", "AA==", "+/8"]) {
      assert.throws(() => log.fromBase64Url(text), refused("malformed"), text);
    }
    for (const text of ["0", "0A", "0x", " 0", "\u0660\u0660"]) {
      assert.throws(() => log.fromHex(text), refused("malformed"), text);
    }
  });

  it("give every length back", () => {
    for (let length = 0; length < 70; length += 1) {
      const bytes = crypto.getRandomValues(new Uint8Array(length));
      assert.deepEqual(log.fromBase64(log.toBase64(bytes)), bytes);
      assert.deepEqual(log.fromHex(log.toHex(bytes)), bytes);
      assert.equal(log.toBase64(bytes), Buffer.from(bytes).toString("base64"));
    }
  });

  it("refuse a text with U+0000 or a lone surrogate", () => {
    for (const text of ["a\0", "\ud83d"]) assert.throws(() => log.text(text), refused("malformed"));
  });

  it("take a whole number to 2^63 - 1", () => {
    assert.equal(log.whole("9223372036854775807"), 2n ** 63n - 1n);
    for (const text of ["9223372036854775808", "", "1\n", " 1", "+1", "1_0", "0x1", "1n", "1e1"]) {
      assert.throws(() => log.whole(text), refused("malformed"), text);
    }
  });
});

describe("JSON", () => {
  const texts = [
    ...[
      "[1 2]",
      "[1",
      "[1,]",
      "[,1]",
      "{",
      "[",
      '"a',
      '{"a" 1}',
      '{"a":1',
      '{"a":1,}',
      "{a:1}",
      "{1:1}",
    ],
    ...[
      '"\\x"',
      '"\\u12"',
      '"\\u12G4"',
      '"\\u 123"',
      '"\\',
      "nul",
      "True",
      "\u00a0null",
      "-",
      "1e",
      "1e+",
      "- 1",
    ],
    ...['"\\ud83d\\u0041"', '"\\ude00\\ud83d"', "/**/null", "\u0000"],
    `${'{"a":'.repeat(257)}1${"}".repeat(257)}`,
  ];
  it("refuses what its grammar does not allow", () => {
    for (const text of texts)
      assert.throws(() => log.canonicalText(utf8(text)), refused("malformed"), text);
  });

  it("takes objects nested 256 deep", () => {
    const text = `${'{"a":'.repeat(256)}1${"}".repeat(256)}`;
    assert.equal(log.canonicalText(utf8(text)), text);
  });

  it("sorts by code point where UTF-16 code units say otherwise", () => {
    const sorted = ["", "a", "a\uffee", "a\u{10000}", "\ue000", "\uffff", "\u{1f600}", "\u{1f601}"];
    const text = `{${sorted
      .toReversed()
      .map((key) => `${JSON.stringify(key)}:0`)
      .join(",")}}`;
    assert.deepEqual(Object.keys(JSON.parse(log.canonicalText(utf8(text))) as object), sorted);
  });

  it("keeps a member named __proto__ as any other", () => {
    assert.equal(
      log.canonicalText(utf8('{"b":1,"__proto__":{"a":2}}')),
      '{"__proto__":{"a":2},"b":1}',
    );
  });
});

describe("the tree past 2^53", () => {
  it("verifies a leaf of a tree of 2^62 + 1, and no other index or size", async () => {
    const size = 2n ** 62n + 1n;
    const leafHash = await log.leafHash(utf8("a leaf"));
    const proof = [await log.leafHash(utf8("the tree before it"))];
    const root = await log.H(Uint8Array.of(1), proof[0]!, leafHash);
    await log.verifyInclusion({ index: size - 1n, size, leafHash, proof, root });
    for (const [index, other] of [
      [size - 2n, size],
      [size - 1n, size + 1n],
      [size, size],
    ] as const) {
      await assert.rejects(
        log.verifyInclusion({ index, size: other, leafHash, proof, root }),
        refused("inclusion"),
      );
    }
  });

  it("refuses an inclusion proof whose bytes moved from one hash to the next", async () => {
    const [a, b, leafHash] = [
      new Uint8Array(33).fill(1),
      new Uint8Array(31).fill(2),
      new Uint8Array(32),
    ];
    const inner = await log.H(Uint8Array.of(1), leafHash, a);
    const root = await log.H(Uint8Array.of(1), inner, b);
    const given = { index: 0n, size: 4n, leafHash, proof: [a, b], root };
    await assert.rejects(log.verifyInclusion(given), refused("inclusion"));
  });

  it("reads a head of 2^63 - 1 leaves exactly", async () => {
    const key = await ed25519();
    const trust = await trustIn(key);
    const head = await log.verifyHead(await signed(headText(2n ** 63n - 1n), key), trust);
    assert.equal(head.size, 9223372036854775807n);
  });
});

describe("notes and keys", () => {
  it("refuses U+0000 and a byte order mark", async () => {
    const key = await ed25519();
    const trust = await trustIn(key);
    const text = headText(1n);
    const line = `\u2014 a\0b ${log.toBase64(new Uint8Array(5))}\n`;
    const good = new TextDecoder().decode(await signed(text, key));
    for (const note of [`${good}${line}`, `\ufeff${good}`, good.replace("time", "\0time")]) {
      await assert.rejects(log.verifyHead(utf8(note), trust), refused("malformed"));
    }
    await log.verifyHead(utf8(good), trust);
  });

  it("refuses a key that names no field, another name or another type", async () => {
    const { text } = await ed25519();
    const other = await ed25519("other.example/log");
    const typed = await ed25519(ORIGIN, 2);
    for (const key of [
      "",
      ORIGIN,
      `${ORIGIN}+1c16d6a7`,
      `${text}\n`,
      text.toUpperCase(),
      other.text,
      typed.text,
    ]) {
      const given = { origin: ORIGIN, kind: "engine", from: 1n, keys: [key] };
      await assert.rejects(log.trustEntry(given), refused("malformed"), key);
    }
  });

  it("refuses a head nobody signed, under a key of small order", async () => {
    assert.deepEqual(await smallOrderResults(), []);
  });

  it("refuses a list of keys past 256 KiB, whatever it holds", async () => {
    const { entry } = await trustIn(await ed25519());
    await assert.rejects(
      log.verifyLogKeys(new Uint8Array(256 * 1_024 + 1), entry),
      refused("too_large"),
    );
    await assert.rejects(
      log.verifyLogKeys(new Uint8Array(256 * 1_024), entry),
      refused("malformed"),
    );
  });
});

describe("an ML-DSA-65 key in force", () => {
  it("makes a head neither valid nor refused", async () => {
    const [key, companion] = [await ed25519(), await mldsa65(3_309)];
    const trust = await trustIn(key, companion);
    const note = await signed(headText(1n), key, companion);
    const isUnsupported = (error: unknown): boolean =>
      error instanceof log.Unsupported && !(error instanceof log.Refused);
    await assert.rejects(log.verifyHead(note, trust), isUnsupported);
    const step = { note, clock: 1n, proof: [], newest: true };
    await assert.rejects(log.engineStep(log.newClient(trust.entry), step), isUnsupported);
  });

  it("leaves what its signature cannot change as it is", async () => {
    const [key, companion, short] = [await ed25519(), await mldsa65(3_309), await mldsa65(3_308)];
    const trust = await trustIn(key, companion);
    const text = headText(1n);
    const check = async (code: log.Code, ...signers: Signer[]): Promise<void> =>
      assert.rejects(log.verifyHead(await signed(text, ...signers), trust), refused(code, 1n));
    await check("missing_signature", key);
    await check("missing_signature", companion);
    await check("signature", key, short);
    const wrong = { ...key, line: async () => key.line("another text\n") };
    await check("signature", companion, wrong);
  });
});

type Held = Record<string, unknown>;
const vectorInput = (file: string, name: string): Held => {
  const document = JSON.parse(readFileSync(join(VECTORS, `${file}.json`), "utf8")) as {
    cases: { name: string; input: Held }[];
  };
  const found = document.cases.find((held) => held.name === name);
  assert.ok(found, name);
  return found.input;
};
const entryIn = (value: unknown): Promise<log.TrustEntry> =>
  log.parseTrustEntry(utf8(JSON.stringify(value)));

describe("a pull", () => {
  it("is refused each time the registry answers a smaller head", async () => {
    const input = vectorInput("registry", "a rolled-back head") as Record<string, string> & {
      proof: string[];
    };
    const kept = input["kept"] as unknown as { note: string; clock: number };
    const first = log.newClient(await entryIn(input["entry"]));
    const step = { note: utf8(kept.note), clock: BigInt(kept.clock), proof: [], newest: true };
    let { state } = await log.engineStep(first, step);
    const pull = {
      version: input["version"]!,
      note: utf8(input["note"]!),
      proof: input.proof.map(log.fromBase64),
      recalls: utf8(input["recalls"]!),
      receipt: utf8(input["receipt"]!),
      archive: log.fromBase64(input["archive"]!),
      digest: input["digest"]!,
      clock: BigInt(input["clock"]!),
    };
    for (let i = 0; i < 3; i += 1) {
      const pulled = await log.verifyPull(state, pull);
      assert.equal(pulled.code, "rolled_back");
      state = pulled.state;
    }
  });

  it("refuses a recalled list past 16 MiB, whatever it holds", async () => {
    const name = "a pull: a fresh head, the list in the order of its bytes";
    const input = vectorInput("registry", name) as Record<string, string>;
    const pull = async (recalls: log.Bytes): Promise<log.Step> =>
      log.verifyPull(log.newClient(await entryIn(input["entry"])), {
        version: input["version"]!,
        note: utf8(input["note"]!),
        proof: [],
        recalls,
        receipt: utf8(input["receipt"]!),
        archive: log.fromBase64(input["archive"]!),
        digest: input["digest"]!,
        clock: BigInt(input["clock"]!),
      });
    assert.equal((await pull(new Uint8Array(16 * 1_024 * 1_024 + 1))).code, "too_large");
    assert.equal((await pull(new Uint8Array(16 * 1_024 * 1_024))).code, "malformed");
    assert.equal((await pull(utf8(input["recalls"]!))).code, undefined);
    // A list near the cap is hashed whole, however many versions it names.
    const list = JSON.parse(input["recalls"]!) as { recalls: object[] };
    const event_hash = "0".repeat(64);
    list.recalls = Array.from({ length: 130_000 }, (_, i) => ({
      version: `a/b@1.0.${i}`,
      index: 1,
      event_hash,
    }));
    const long = utf8(JSON.stringify(list));
    assert.ok(long.length < 16 * 1_024 * 1_024);
    assert.equal((await pull(long)).code, "recalls");
  });
});

describe("a receipt a client takes", () => {
  it("is checked, and its head kept or refused as any other", async () => {
    const input = vectorInput("receipt", "a decision's receipt under PHI mode off") as Record<
      string,
      string
    >;
    const client = log.newClient(await entryIn(input["entry"]));
    const given = { receipt: utf8(input["receipt"]!), clock: 2n ** 60n, proof: [] };
    const taken = await log.receiptStep(client, given);
    assert.equal(taken.code, undefined);
    assert.equal(taken.checked?.index, 1n);
    assert.equal(taken.state.kept?.head.size, 9n);
    // The same receipt to a client whose clock is far behind: the head is not kept.
    const early = await log.receiptStep(client, { ...given, clock: 0n });
    assert.deepEqual([early.code, early.checked, early.state.kept], ["time", undefined, null]);
  });
});

describe("an export", () => {
  const folder = join(VECTORS, "logs", "honest-271");
  const check = async (
    path: string,
    change: (bytes: log.Bytes) => log.Bytes,
  ): Promise<log.CheckedLog> => {
    const { entry } = JSON.parse(readFileSync(join(folder, "expect.json"), "utf8")) as {
      entry: unknown;
    };
    const read = directoryReader(folder);
    let isRead = false;
    const changed: log.ReadFile = async (asked) => {
      const bytes = await read(asked);
      if (asked !== path) return bytes;
      isRead = true;
      return change(bytes ?? new Uint8Array());
    };
    try {
      return await log.verifyDirectory(changed, await entryIn(entry));
    } finally {
      assert.ok(isRead, path);
    }
  };

  it("has a heads.jsonl of one line or more, each ended by a newline", async () => {
    for (const change of [
      (bytes: log.Bytes) => bytes.slice(0, -1),
      () => new Uint8Array(),
      (bytes: log.Bytes) => log.concat(bytes, utf8("\n")),
      (bytes: log.Bytes) => log.concat(utf8("\ufeff"), bytes),
    ]) {
      await assert.rejects(check("heads.jsonl", change), refused("malformed"));
    }
  });

  it("has bundles that hold each entry whole", async () => {
    const last = "tile/entries/001.p/15";
    await assert.rejects(
      check(last, (bytes) => bytes.slice(0, -1)),
      refused("tiles", 270n),
    );
    await assert.rejects(
      check(last, (bytes) => bytes.slice(0, 1)),
      refused("tiles", 256n),
    );
    await assert.rejects(
      check(last, () => new Uint8Array()),
      refused("tiles", 256n),
    );
    assert.equal((await check(last, (bytes) => bytes)).leaves, 271n);
  });
});
