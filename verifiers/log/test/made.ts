// SPDX-License-Identifier: Apache-2.0
// Small logs of the tests' own, made by RFC 9162's definitions and keys drawn for each run: nothing
// here uses the tree that is tested.
import { ml_dsa65 } from "@noble/post-quantum/ml-dsa.js";

import { type Bytes, concat, H, text } from "../src/bytes.js";
import { encodeLeaf, type ExportFiles, toBase64, toHex } from "../src/index.js";

export const ORIGIN = "engine.example/mendari/log";
const NO_HASH = "0".repeat(64);

/** The largest power of two smaller than `size`. */
function split(size: number): number {
  let k = 1;
  while (2 * k < size) k *= 2;
  return k;
}

export const leafHash = (entry: Uint8Array): Promise<Bytes> => H(Uint8Array.of(0), entry);

/** `MTH` (2.1.1). */
export async function rootOf(entries: readonly Uint8Array[]): Promise<Bytes> {
  if (entries.length === 1) return leafHash(entries[0]!);
  const k = split(entries.length);
  return H(Uint8Array.of(1), await rootOf(entries.slice(0, k)), await rootOf(entries.slice(k)));
}

/** The consistency proof from the first `first` entries to all of them (2.1.4.1). */
export async function consistencyOf(
  first: number,
  entries: readonly Uint8Array[],
  isWhole = true,
): Promise<Bytes[]> {
  if (first === entries.length) return isWhole ? [] : [await rootOf(entries)];
  const k = split(entries.length);
  const [left, right] = [entries.slice(0, k), entries.slice(k)];
  return first <= k
    ? [...(await consistencyOf(first, left, isWhole)), await rootOf(right)]
    : [...(await consistencyOf(first - k, right, false)), await rootOf(left)];
}

/** A key of the log `ORIGIN`: its verifier key string, and the line it signs a text with. */
export interface Signer {
  readonly text: string;
  readonly publicKey: Bytes;
  line(message: string): Promise<string>;
}

/** An Ed25519 key that may be no signer's, whose lines hold what `sign` gives. */
export async function ed25519(
  publicKey: Bytes,
  sign: (message: Bytes) => Bytes | Promise<Bytes>,
): Promise<Signer> {
  const typed = concat(Uint8Array.of(1), publicKey);
  const id = (await H(text(`${ORIGIN}\n`), typed)).slice(0, 4);
  return {
    text: `${ORIGIN}+${toHex(id)}+${toBase64(typed)}`,
    publicKey,
    line: async (message) => `— ${ORIGIN} ${toBase64(concat(id, await sign(text(message))))}\n`,
  };
}

export async function signer(): Promise<Signer> {
  const algorithm = { name: "Ed25519" };
  const pair = await crypto.subtle.generateKey(algorithm, true, ["sign", "verify"]);
  const { publicKey, privateKey } = pair as CryptoKeyPair;
  return ed25519(
    new Uint8Array(await crypto.subtle.exportKey("raw", publicKey)),
    async (message) => new Uint8Array(await crypto.subtle.sign(algorithm, privateKey, message)),
  );
}

/** Signed by the library that verifies: that it is right is for the vectors and the known answers. */
export async function mldsa65(): Promise<Signer> {
  const { publicKey, secretKey } = ml_dsa65.keygen();
  const id = (await H(text(`${ORIGIN}\nmendari-mldsa65\n`), publicKey)).slice(0, 4);
  return {
    text: `${ORIGIN}+${toHex(id)}+mendari-mldsa65:${toBase64(publicKey)}`,
    publicKey,
    line: async (message) =>
      `— ${ORIGIN} ${toBase64(concat(id, ml_dsa65.sign(text(message), secretKey)))}\n`,
  };
}

/** The note of a text and its lines. */
export async function signed(message: string, ...signers: readonly Signer[]): Promise<string> {
  const lines = [];
  for (const held of signers) lines.push(await held.line(message));
  return `${message}\n${lines.join("")}`;
}

export const headText = (size: number, root: Bytes, time = 1): string =>
  `${ORIGIN}\n${size}\n${toBase64(root)}\ntime ${time}\n`;

export const logKeys = (key: Signer): string =>
  JSON.stringify({
    format: "mendari.log-keys/1",
    origin: ORIGIN,
    kind: "engine",
    root: { from: 1, keys: [key.text] },
    introductions: [],
  });

export const bridge = (): Bytes =>
  encodeLeaf("engine", { type: "bridge", origin: ORIGIN, seq: 0n, time: "", headHash: NO_HASH });

export const NONCE = Uint8Array.from({ length: 16 }, (_, i) => i + 1);

/** A bridge and the events after it, of `streams` streams in turn. */
export function chainOf(size: number, streams = 1): Bytes[] {
  const hash = (i: number): string => `${i}`.padStart(64, "0");
  const event = (i: number): Bytes =>
    encodeLeaf("engine", {
      type: "event",
      seq: BigInt(i),
      time: "1970-01-01T00:00:00.001+00:00",
      org: `org-${i % streams}`,
      subject: `d${i}`,
      kind: "k",
      orgPrev: BigInt(Math.max(i - streams, 0)),
      prevHash: hash(i - 1),
      eventHash: hash(i),
      nonce: NONCE,
    });
  return Array.from({ length: size }, (_, i) => (i === 0 ? bridge() : event(i)));
}

/** The files of an export of a log under one head, by their paths, less its tiles. */
export async function exportedHead(
  key: Signer,
  size: number,
  root: Bytes,
): Promise<Record<string, Bytes>> {
  const note = await signed(headText(size, root), key);
  return {
    "log-keys.json": text(logKeys(key)),
    "heads.jsonl": text(`${JSON.stringify({ note })}\n`),
    checkpoint: text(note),
  };
}

/** The `heads.jsonl` of a log with a head at every size, its root from the whole trees in it. */
export async function headsAtEverySize(key: Signer, entries: readonly Bytes[]): Promise<Bytes> {
  const trees: { readonly leaves: number; readonly root: Bytes }[] = []; // the largest first
  const above = (left: Bytes, right: Bytes): Promise<Bytes> => H(Uint8Array.of(1), left, right);
  const lines: string[] = [];
  for (const [i, entry] of entries.entries()) {
    let tree = { leaves: 1, root: await leafHash(entry) };
    while (trees.at(-1)?.leaves === tree.leaves)
      tree = { leaves: 2 * tree.leaves, root: await above(trees.pop()!.root, tree.root) };
    trees.push(tree);
    let { root } = tree;
    for (const left of trees.slice(0, -1).reverse()) root = await above(left.root, root);
    lines.push(`${JSON.stringify({ note: await signed(headText(i + 1, root), key) })}\n`);
  }
  return text(lines.join(""));
}

/** The whole export of a log of 1 to 65,535 entries under one head. */
export async function exportOf(
  key: Signer,
  entries: readonly Bytes[],
): Promise<Record<string, Bytes>> {
  const size = entries.length;
  const framed = (held: Bytes): Bytes =>
    concat(Uint8Array.of(held.length >> 8, held.length & 255), held);
  const files = await exportedHead(key, size, await rootOf(entries));
  const above: Bytes[] = []; // the root of each full tile
  for (let first = 0; first < size; first += 256) {
    const tile = entries.slice(first, first + 256);
    const name = `${first / 256}`.padStart(3, "0") + (tile.length < 256 ? `.p/${tile.length}` : "");
    files[`tile/0/${name}`] = concat(...(await Promise.all(tile.map(leafHash))));
    files[`tile/entries/${name}`] = concat(...tile.map(framed));
    if (tile.length === 256) above.push(await rootOf(tile));
  }
  if (above.length > 0) files[`tile/1/000.p/${above.length}`] = concat(...above);
  return files;
}

/** Files held in memory. */
export const held = (files: Readonly<Record<string, Bytes>>): ExportFiles => ({
  read: async (path) => files[path] ?? null,
  async *parts(path) {
    const bytes = files[path];
    if (bytes !== undefined) yield bytes;
  },
});
