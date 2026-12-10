// SPDX-License-Identifier: Apache-2.0
// What the page says and no case in the vectors' form can hold (more-cases.ts has those that can): the
// encodings, ML-DSA-65's half, the files of an export, and what a caller does with its buffers.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  cpSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  truncateSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, describe, it } from "node:test";

import { concat, H, text, whole } from "../src/bytes.js";
import * as log from "../src/index.js";
import { tilePath } from "../src/directory.js";
import { directoryReader, readRegular } from "../src/node-files.js";
import { named, type Signer as Ed25519Signer, signatureLine, signer } from "./ed25519.js";
import {
  bridge,
  ENGINE,
  firstEvent,
  headText,
  leafHash,
  NO_HASH,
  signed as signedText,
  treeOf,
} from "./made.js";
import { VECTORS } from "./vector-files.js";

const utf8 = (value: string): log.Bytes => new TextEncoder().encode(value);
const refused = (code: log.Code, at?: bigint) => (error: unknown) =>
  error instanceof log.Refused && error.code === code && (at === undefined || error.at === at);

type Signer = Pick<Ed25519Signer, "text" | "line">;
const key = await signer(ENGINE, 1);

/** A key of ML-DSA-65's form, whose lines hold `length` bytes that no key signed. */
async function mldsa65(length: number): Promise<Signer> {
  const key = new Uint8Array(1_952).fill(7);
  const id = (await H(utf8(`${ENGINE}\nmendari-mldsa65\n`), key)).slice(0, 4);
  return {
    text: `${ENGINE}+${log.toHex(id)}+mendari-mldsa65:${log.toBase64(key)}`,
    line: async () => signatureLine(ENGINE, id, new Uint8Array(length)),
  };
}

const trustIn = async (...signers: Signer[]): Promise<log.Trust> => ({
  entry: await log.trustEntry({
    origin: ENGINE,
    kind: "engine",
    from: 1n,
    keys: signers.map(({ text }) => text),
  }),
  introductions: [],
});

const signed = async (message: string, ...signers: Signer[]): Promise<log.Bytes> =>
  utf8(await signedText(message, ...signers));
const headOf = (size: bigint): string => headText(ENGINE, size, new Uint8Array(32), 1n);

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
    for (const held of ["a\0", "\ud83d"]) assert.throws(() => text(held), refused("malformed"));
  });

  it("take a whole number to 2^63 - 1", () => {
    assert.equal(whole("9223372036854775807"), 2n ** 63n - 1n);
    for (const text of ["9223372036854775808", "", "1\n", " 1", "+1", "1_0", "0x1", "1n", "1e1"]) {
      assert.throws(() => whole(text), refused("malformed"), text);
    }
  });
});

describe("JSON", () => {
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

describe("notes and keys", () => {
  it("refuses a key that names no field, another name or another type", async () => {
    const { text } = key;
    const other = await named("other.example/log", key.publicKey);
    const typed = await named(ENGINE, key.publicKey, 2);
    for (const held of [
      "",
      ENGINE,
      `${ENGINE}+1c16d6a7`,
      `${text}\n`,
      text.toUpperCase(),
      other.text,
      typed.text,
    ]) {
      const given = { origin: ENGINE, kind: "engine", from: 1n, keys: [held] };
      await assert.rejects(log.trustEntry(given), refused("malformed"), held);
    }
  });
});

describe("the calendar", () => {
  it("is the platform's, for every day there is and is not", () => {
    const padded = (value: number, length: number): string => `${value}`.padStart(length, "0");
    const years = [0, 1, 3, 4, 5, 99, 100, 101, 399, 400, 401, 1600, 1900, 1970, 2000, 2023];
    years.push(2024, 2100, 2400, 2401, 9999);
    for (const year of years) {
      for (let month = 0; month <= 13; month += 1) {
        for (let day = 0; day <= 32; day += 1) {
          const date = new Date(0);
          date.setUTCFullYear(year, month - 1, day);
          const isDay = date.getUTCMonth() === month - 1 && date.getUTCDate() === day;
          const held = `${padded(year, 4)}-${padded(month, 2)}-${padded(day, 2)}T00:00:00.000+00:00`;
          if (isDay) assert.equal(log.ms(held), BigInt(date.getTime()), held);
          else assert.throws(() => log.ms(held), refused("time"), held);
        }
      }
    }
  });
});

describe("an entry", () => {
  it("is not made where it would not decode", () => {
    const leaf = { type: "bridge", origin: "o".repeat(256), seq: 0n, time: "" } as const;
    const make = (): log.Bytes => log.encodeLeaf("engine", { ...leaf, headHash: NO_HASH });
    assert.throws(make, refused("leaf"));
  });

  it("of trust has its four members alone", async () => {
    const held = { origin: ENGINE, kind: "engine", from: 1, keys: [key.text] };
    assert.equal((await entryIn(held)).origin, ENGINE);
    await assert.rejects(entryIn({ ...held, x: 1 }), refused("malformed"));
  });

  it("in force has an ML-DSA-65 key added beside the Ed25519 one", async () => {
    const { entry } = await trustIn(key, await mldsa65(1));
    const alone = { ...entry, keys: entry.keys.slice(0, 1) };
    const signed = { text: "", signatures: [] };
    const added = { origin: ENGINE, from: 5n, key: entry.keys[1]!, note: "", signed };
    const trust = { entry: alone, introductions: [added] };
    assert.deepEqual(log.entryInForce(trust, 4n), alone);
    assert.deepEqual(log.entryInForce(trust, 5n), { ...entry, from: 5n });
  });
});

describe("an ML-DSA-65 key in force", () => {
  it("makes a head neither valid nor refused", async () => {
    const companion = await mldsa65(3_309);
    const trust = await trustIn(key, companion);
    const note = await signed(headOf(1n), key, companion);
    const isUnsupported = (error: unknown): boolean =>
      error instanceof log.Unsupported && !(error instanceof log.Refused);
    await assert.rejects(log.verifyHead(note, trust), isUnsupported);
    const step = { note, clock: 1n, proof: [], newest: true };
    await assert.rejects(log.engineStep(log.newClient(trust.entry), step), isUnsupported);
  });

  it("leaves what its signature cannot change as it is", async () => {
    const [companion, short] = [await mldsa65(3_309), await mldsa65(3_308)];
    const trust = await trustIn(key, companion);
    const text = headOf(1n);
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
  it("takes a maximum age in its range alone, and a recalled list of 16 MiB at most", async () => {
    const name = "a pull: a fresh head, the list in the order of its bytes";
    const input = vectorInput("registry", name) as Record<string, string>;
    const empty = log.newClient(await entryIn(input["entry"]));
    const pull = async (
      recalls: log.Bytes,
      more: Partial<log.Pull> = {},
      state = empty,
    ): Promise<log.Step> =>
      log.verifyPull(state, {
        version: input["version"]!,
        note: utf8(input["note"]!),
        proof: [],
        recalls,
        receipt: utf8(input["receipt"]!),
        archive: log.fromBase64(input["archive"]!),
        digest: input["digest"]!,
        clock: BigInt(input["clock"]!),
        ...more,
      });
    // Set higher, a head's age would let a site take a list that is years old.
    for (const maxAge of [299_999n, 21_600_001n])
      await assert.rejects(pull(utf8(input["recalls"]!), { maxAge }), RangeError);
    assert.equal((await pull(utf8(input["recalls"]!), { maxAge: 300_000n })).code, undefined);
    const { entry: ofEngine } = await trustIn(key);
    await assert.rejects(pull(utf8("{}"), {}, log.newClient(ofEngine)), RangeError);
    await assert.rejects(pull(utf8(input["recalls"]!), { version: "acme/triage" }), RangeError);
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

describe("a pull's buffers", () => {
  it("may change once it began", async () => {
    const input = vectorInput("registry", "a head that extends the kept one") as Record<
      string,
      string
    > & { proof: string[] };
    const kept = input["kept"] as unknown as { note: string; clock: number };
    const { state } = await log.engineStep(log.newClient(await entryIn(input["entry"])), {
      note: utf8(kept.note),
      clock: BigInt(kept.clock),
      proof: [],
      newest: true,
    });
    const note = Buffer.from(input["note"]!);
    const proof = input.proof.map((hash) => Buffer.from(hash, "base64"));
    assert.ok(proof.length > 0);
    const pulling = log.verifyPull(state, {
      version: input["version"]!,
      note,
      proof,
      recalls: utf8(input["recalls"]!),
      receipt: utf8(input["receipt"]!),
      archive: log.fromBase64(input["archive"]!),
      digest: input["digest"]!,
      clock: BigInt(input["clock"]!),
    });
    [note, ...proof].forEach((bytes) => bytes.fill(0));
    const pulled = await pulling;
    assert.equal(pulled.code, undefined);
    assert.deepEqual(pulled.state.kept?.note, utf8(input["note"]!));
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
    assert.equal(early.at, 9n);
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
      (bytes: log.Bytes) => concat(bytes.slice(0, -1), utf8(" ")),
      () => new Uint8Array(),
      (bytes: log.Bytes) => concat(bytes, utf8("\n")),
      (bytes: log.Bytes) => concat(utf8("\ufeff"), bytes),
      (bytes: log.Bytes) => concat(bytes, utf8('{"note": "", "x": 1}\n')),
      // Each head as it was, and a member more in the first line.
      (bytes: log.Bytes) =>
        utf8(new TextDecoder().decode(bytes).replace('{"note"', '{"x": 1, "note"')),
    ]) {
      await assert.rejects(check("heads.jsonl", change), refused("malformed"));
    }
  });

  it("has for its checkpoint the last head, byte for byte", async () => {
    for (const change of [
      (bytes: log.Bytes) => bytes.slice(0, -1),
      (bytes: log.Bytes) => concat(bytes, utf8("\n")),
      () => new Uint8Array(),
    ]) {
      await assert.rejects(check("checkpoint", change), refused("malformed"));
    }
  });

  it("names its tiles in groups of three digits", () => {
    const total = 2n ** 62n;
    assert.equal(tilePath("0", 5n, total), "tile/0/005");
    assert.equal(tilePath("0", 999n, total), "tile/0/999");
    assert.equal(tilePath("1", 1_000n, total), "tile/1/x001/000");
    assert.equal(tilePath("entries", 1_234_067n, total), "tile/entries/x001/x234/067");
    assert.equal(tilePath("0", 1_234n, 1_234n * 256n + 1n), "tile/0/x001/234.p/1");
  });

  it("has every level of its tiles, the third among them", async () => {
    const count = 65_536;
    const tree = await log.Tree.of(new Uint8Array(count * 32).map((_, i) => i % 251));
    const size = BigInt(count);
    const note = await signed(headText(ENGINE, size, await tree.root(size), 1n), key);
    const { entry } = await trustIn(key);
    const run = (third: log.Bytes): Promise<log.CheckedLog> =>
      log.verifyDirectory(async (path) => {
        if (path === "log-keys.json") return utf8(noIntroductions);
        if (path === "heads.jsonl")
          return utf8(`${JSON.stringify({ note: new TextDecoder().decode(note) })}\n`);
        if (path === "checkpoint") return note;
        if (path === "tile/2/000.p/1") return third;
        const [, level, n] = /^tile\/([01])\/([0-9]{3})$/.exec(path) ?? [];
        if (level === undefined) return null;
        return tree.level(8 * Number(level)).slice(Number(n) * 8_192, (Number(n) + 1) * 8_192);
      }, entry);
    const isAt = (at: bigint | undefined) => (error: unknown) =>
      error instanceof log.Refused && error.code === "tiles" && error.at === at;
    await assert.rejects(run(new Uint8Array(32)), isAt(undefined));
    await assert.rejects(run(tree.level(16)), isAt(0n)); // the tiles hold, and there is no bundle
  });

  it("has no head before the newest leaf it covers, though after the one before it", async () => {
    const leaf = (i: number, prevHash: string, eventHash: string): log.Bytes =>
      log.encodeLeaf("engine", {
        type: "event",
        seq: BigInt(i),
        time: `1970-01-01T00:00:00.${i}00+00:00`,
        org: "",
        subject: "d",
        kind: "k",
        orgPrev: BigInt(i - 1),
        prevHash,
        eventHash,
        nonce: new Uint8Array(16),
      });
    const [one, two] = ["11".repeat(32), "22".repeat(32)];
    const entries = [bridge("engine", ENGINE), leaf(1, NO_HASH, one), leaf(2, one, two)];
    const { entry } = await trustIn(key);
    const run = async (time: bigint): Promise<log.CheckedLog> =>
      log.verifyDirectory(directoryReader(await exportOf(entries, time)), entry);
    assert.equal((await run(200n)).leaves, 3n);
    await assert.rejects(run(199n), refused("time", 3n));
  });

  it("may come from a reader that uses one buffer again for every bundle", async () => {
    const { entry } = JSON.parse(readFileSync(join(folder, "expect.json"), "utf8")) as {
      entry: unknown;
    };
    const [read, pool] = [directoryReader(folder), Buffer.alloc(2 ** 20)];
    const reusing: log.ReadFile = async (path, most) => {
      const bytes = await read(path, most);
      if (bytes === null || !path.startsWith("tile/entries/")) return bytes;
      pool.set(bytes);
      return pool.subarray(0, bytes.length);
    };
    assert.equal((await log.verifyDirectory(reusing, await entryIn(entry))).leaves, 271n);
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

const noIntroductions = JSON.stringify({
  format: "mendari.log-keys/1",
  origin: ENGINE,
  kind: "engine",
  root: { from: 1, keys: [key.text] },
  introductions: [],
});

const scratch = mkdtempSync(join(tmpdir(), "log-verifier-"));
after(() => rmSync(scratch, { recursive: true }));
let folders = 0;
/** A folder of files, by their paths in it. */
function folderOf(files: Readonly<Record<string, string | Uint8Array>>): string {
  const folder = join(scratch, `${(folders += 1)}`);
  mkdirSync(folder);
  for (const [path, held] of Object.entries(files)) {
    mkdirSync(dirname(join(folder, path)), { recursive: true });
    writeFileSync(join(folder, path), held);
  }
  return folder;
}

/** The export of a log of a few entries under one head. */
async function exportOf(entries: readonly log.Bytes[], time: bigint): Promise<string> {
  const size = BigInt(entries.length);
  const root = await treeOf(entries).root(0n, size);
  const note = await signedText(headText(ENGINE, size, root, time), key);
  const bundle = entries.flatMap((held) => [
    Uint8Array.of(held.length >> 8, held.length & 255),
    held,
  ]);
  return folderOf({
    "log-keys.json": noIntroductions,
    "heads.jsonl": `${JSON.stringify({ note })}\n`,
    checkpoint: note,
    [`tile/0/000.p/${size}`]: concat(...(await Promise.all(entries.map(leafHash)))),
    [`tile/entries/000.p/${size}`]: concat(...bundle),
  });
}

describe("files on disk", () => {
  const regular = join(folderOf({ file: "0123456789" }), "file");

  it("are read to a byte past what is asked for", async () => {
    for (const [most, length] of [
      [undefined, 10],
      [11, 10],
      [10, 10],
      [9, 10],
      [8, 9],
      [0, 1],
    ] as const) {
      const bytes = await readRegular(regular, most);
      assert.equal(new TextDecoder().decode(bytes ?? undefined), "0123456789".slice(0, length));
    }
  });

  it("are none where there is a folder, a pipe, a device or a link that leads nowhere", async () => {
    const folder = folderOf({ "folder/file": "" });
    assert.equal(spawnSync("mkfifo", [join(folder, "pipe")]).status, 0);
    symlinkSync("/dev/zero", join(folder, "device"));
    symlinkSync("loop", join(folder, "loop"));
    symlinkSync("nowhere", join(folder, "dangling"));
    symlinkSync(regular, join(folder, "link"));
    for (const name of ["folder", "pipe", "device", "loop", "dangling", "none", "link/more"])
      assert.equal(await readRegular(join(folder, name), 10), null, name);
    assert.equal((await readRegular(join(folder, "link"), 10))?.length, 10);
  });

  it("of any length are refused by what the page says of them", async () => {
    const honest = join(VECTORS, "logs", "honest-271");
    const { entry } = JSON.parse(readFileSync(join(honest, "expect.json"), "utf8")) as {
      entry: unknown;
    };
    for (const [path, code, at] of [
      ["log-keys.json", "too_large", undefined],
      ["checkpoint", "malformed", undefined],
      ["tile/0/000", "tiles", undefined],
      ["tile/1/000.p/1", "tiles", undefined],
      ["tile/entries/000", "tiles", 0n],
    ] as const) {
      const folder = join(scratch, `${(folders += 1)}`);
      cpSync(honest, folder, { recursive: true });
      truncateSync(join(folder, path), 3 * 2 ** 30); // sparse: it takes no room
      const check = log.verifyDirectory(directoryReader(folder), await entryIn(entry));
      await assert.rejects(check, refused(code, at), path);
    }
    // The one file with no cap: what the reader does not read whole is no verdict.
    const folder = join(scratch, `${(folders += 1)}`);
    cpSync(honest, folder, { recursive: true });
    truncateSync(join(folder, "heads.jsonl"), 3 * 2 ** 30);
    const check = log.verifyDirectory(directoryReader(folder), await entryIn(entry));
    await assert.rejects(check, (error) => !(error instanceof log.Refused));
  });

  it("hold an entry past its cap whole, so that it is the leaf that is refused", async () => {
    const folder = await exportOf([bridge("engine", ENGINE), new Uint8Array(0xffff).fill(1)], 1n);
    const { entry } = await trustIn(key);
    await assert.rejects(log.verifyDirectory(directoryReader(folder), entry), refused("leaf", 1n));
  });
});

// A `Buffer` is a `Uint8Array` whose `slice` is a view of the same memory.
describe("a caller's buffers", () => {
  const cleared = (...held: Uint8Array[]): void => held.forEach((bytes) => bytes.fill(0));
  const entries = [0, 1, 2, 3, 4].map((i) => Uint8Array.of(i));
  const others = entries.map((held, i) => (i === 0 ? held : Uint8Array.of(9)));

  it("are not what a client keeps, nor its evidence", async () => {
    const { entry } = await trustIn(key);
    const head = async (size: bigint, of = entries): Promise<string> =>
      signedText(headText(ENGINE, size, await treeOf(of).root(0n, size), 1n), key);
    const logKeys = utf8(noIntroductions);
    const [first, second] = [await head(3n), await head(5n, others)];
    const proof = await treeOf(others).consistency(3n, 5n);
    for (const made of [
      (held: Uint8Array) => Buffer.from(held),
      (held: Uint8Array) => held.slice(),
    ]) {
      for (const isExport of [false, true]) {
        const kept = made(utf8(first));
        const step = log.engineStep(log.newClient(entry), {
          note: kept,
          clock: 1n,
          proof: [],
          newest: true,
        });
        cleared(kept); // before the step is done, and so after it
        const { state, code } = await step;
        assert.equal(code, undefined);
        assert.deepEqual(state.kept?.note, utf8(first));

        const served = { note: made(utf8(second)), clock: 1n, proof: proof.map(made) };
        const forking = isExport
          ? log.exportStep(state, { ...served, logKeys: made(logKeys) })
          : log.engineStep(state, { ...served, newest: true });
        cleared(served.note, ...served.proof);
        const forked = await forking;
        assert.equal(forked.code, "fork");
        const notes = [utf8(first), utf8(second)];
        assert.deepEqual(forked.state.fork, { of: "heads", notes, proof });
      }
    }
  });

  it("are not changed, nor part of a result", async () => {
    // A key whose sign bit is set: what looks at its y alone must not clear it in the caller's.
    let acceptance = await signer(ENGINE, 1);
    for (let seed = 2; ((acceptance.publicKey[31] ?? 0) & 128) === 0; seed += 1)
      acceptance = await signer(ENGINE, seed);
    const root = `mendari.log-root/1\n${ENGINE}\nkind registry\n${key.text}\ntime 1\n`;
    const given = Buffer.from(acceptance.publicKey);
    const note = await signed(root, acceptance);
    await log.rootFromIntroduction(note, given);
    assert.deepEqual(new Uint8Array(given), acceptance.publicKey);
    const taking = log.rootFromIntroduction(note, given);
    cleared(given);
    assert.equal((await taking).keys[0]?.text, key.text);

    const held = { prevHash: "11".repeat(32), eventHash: "22".repeat(32), time: "", org: "" };
    const nonce = new Uint8Array(16).fill(3);
    const leaf = {
      ...held,
      type: "event",
      seq: 1n,
      subject: "",
      kind: "",
      orgPrev: 0n,
      nonce,
    } as const;
    const entry = Buffer.from(log.encodeLeaf("engine", leaf));
    const read = log.decodeLeaf("engine", entry);
    cleared(entry);
    assert.deepEqual(read, leaf);

    const payload = '{"org":""}';
    const event = await firstEvent("engine", { org: "", subject: "d", kind: "k", payload });
    const tree2 = treeOf([bridge("engine", ENGINE), event.entry]);
    const head = headText(ENGINE, 2n, await tree2.root(0n, 2n), 1n);
    const first = { index: 1n, payload, proof: await tree2.inclusion(1n, 2n) };
    const leaves = [{ ...first, entry: Buffer.from(event.entry) }];
    const trust = await trustIn(key);
    const of = { org: "", note: await signed(head, key), asked: null };
    const streaming = log.verifyStream(trust, { ...of, leaves });
    cleared(...leaves.map((one) => one.entry));
    assert.equal((await streaming).leaves, 1n);

    const hashes = Buffer.from(concat(...(await Promise.all(entries.map(leafHash)))));
    const tree = await log.Tree.of(hashes);
    cleared(hashes, tree.level(0), tree.level(1));
    assert.deepEqual(await tree.root(5n), await treeOf(entries).root(0n, 5n));
  });
});
