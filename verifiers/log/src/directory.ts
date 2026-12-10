// SPDX-License-Identifier: Apache-2.0
// Sections 8 and 10.4: a whole log, from an export directory and its trust entry alone.
import { type Bytes, copyOf, equal } from "./bytes.js";
import { asObject, asString, onlyMembers, parseJson } from "./json.js";
import {
  type Head,
  type Introduction,
  MAX_LOG_KEYS,
  type TrustEntry,
  verifyHead,
  verifyLogKeys,
} from "./keys.js";
import { decodeLeaf, type Leaf, type LogKind } from "./leaf.js";
import { Refused } from "./refused.js";
import { ms } from "./time.js";
import { leafHash, Tree } from "./tree.js";

const HASH = 32;
const TILE = 256n;
const NEWLINE = 10;
/** The longest entry a bundle can frame, with its length. One past an entry's cap is `leaf`, once
 * its hash holds, so a bundle is read past the caps. */
const MAX_FRAMED = 2 + 0xffff;

/** Reads one file of the export by its path, with `/` between its parts; `null`: there is none. Of a
 * file longer than `most` bytes, where that is given, its first `most + 1` are enough: no more need
 * be read to refuse it. */
export type ReadFile = (path: string, most?: number) => Promise<Bytes | null>;

export interface CheckedLog {
  readonly leaves: bigint;
  readonly heads: bigint;
  /** Organizations' streams, the deployment's own not among them. */
  readonly streams: bigint;
}

/** How many of a level's `total` items tile `n` holds. */
const widthOf = (n: bigint, total: bigint): number =>
  Number(total - n * TILE < TILE ? total - n * TILE : TILE);

/** The path of tile `n` of a level, or of an entry bundle, where `total` items fill the level. */
export function tilePath(level: string, n: bigint, total: bigint): string {
  const digits = `${n}`;
  const groups = digits.padStart(Math.ceil(digits.length / 3) * 3, "0").match(/.{3}/g) ?? [];
  const width = widthOf(n, total);
  const name = groups.map((group, i) => (i < groups.length - 1 ? `x${group}` : group)).join("/");
  return `tile/${level}/${name}${width < Number(TILE) ? `.p/${width}` : ""}`;
}

async function needed(read: ReadFile, path: string, most?: number): Promise<Bytes> {
  const bytes = await read(path, most);
  if (bytes === null) throw new Refused("malformed");
  return bytes;
}

/** `heads.jsonl`: each line's note. */
function parseHeads(bytes: Bytes): readonly string[] {
  if (bytes.length === 0 || bytes.at(-1) !== NEWLINE) throw new Refused("malformed");
  const notes: string[] = [];
  for (let start = 0; start < bytes.length; ) {
    const end = bytes.indexOf(NEWLINE, start);
    const line = asObject(parseJson(bytes.subarray(start, end)));
    onlyMembers(line, "note");
    notes.push(asString(line.members.get("note")));
    start = end + 1;
  }
  return notes;
}

/** Step 2: every head in its order, then the checkpoint. */
async function checkHeads(
  read: ReadFile,
  trust: { readonly entry: TrustEntry; readonly introductions: readonly Introduction[] },
): Promise<{ heads: readonly Head[]; last: Head }> {
  const notes = parseHeads(await needed(read, "heads.jsonl")).map((note) =>
    new TextEncoder().encode(note),
  );
  const heads: Head[] = [];
  for (const note of notes) {
    const head = await verifyHead(note, trust);
    const before = heads.at(-1);
    if (before !== undefined) {
      if (head.size < before.size) throw new Refused("rolled_back", head.size);
      if (head.size === before.size) {
        const sameRecalls = equal(
          head.recalls ?? new Uint8Array(),
          before.recalls ?? new Uint8Array(),
        );
        if (!equal(head.root, before.root) || !sameRecalls) throw new Refused("fork", head.size);
      }
      if (head.time < before.time) throw new Refused("time", head.size);
    }
    heads.push(head);
  }
  const [last, lastNote] = [heads.at(-1), notes.at(-1)];
  if (last === undefined || lastNote === undefined) throw new Refused("malformed");
  if (!equal(await needed(read, "checkpoint", lastNote.length), lastNote))
    throw new Refused("malformed");
  return { heads, last };
}

/** The hashes of one level of the tiles of `size` leaves, each file of exactly its width. */
async function readLevel(read: ReadFile, level: bigint, size: bigint): Promise<Bytes> {
  const total = size >> (8n * level);
  const tiles: Bytes[] = [];
  for (let n = 0n; n * TILE < total; n += 1n) {
    const length = widthOf(n, total) * HASH;
    const tile = await read(tilePath(`${level}`, n, total), length);
    if (tile === null || tile.length !== length) throw new Refused("tiles");
    tiles.push(tile);
  }
  // Only now is `total` known to be a number of hashes that were read.
  const hashes = new Uint8Array(Number(total) * HASH);
  tiles.forEach((tile, n) => hashes.set(tile, n * Number(TILE) * HASH));
  return hashes;
}

/** Steps 3 and 4: the tiles give the last head, and then every earlier one. */
async function checkTiles(read: ReadFile, heads: readonly Head[], last: Head): Promise<Bytes> {
  const hashes = await readLevel(read, 0n, last.size);
  const tree = await Tree.of(hashes);
  if (!equal(await tree.root(last.size), last.root)) throw new Refused("tiles");
  for (let level = 1n; last.size >> (8n * level) > 0n; level += 1n) {
    if (!equal(await readLevel(read, level, last.size), tree.level(8 * Number(level)))) {
      throw new Refused("tiles");
    }
  }
  for (const head of heads) {
    if (!equal(await tree.root(head.size), head.root)) throw new Refused("fork", head.size);
  }
  return hashes;
}

/** Step 5: the entries of the bundles, each the one its level-0 hash is of. */
async function readEntries(read: ReadFile, hashes: Bytes, size: bigint): Promise<readonly Bytes[]> {
  const entries: Bytes[] = [];
  for (let first = 0n; first < size; first += TILE) {
    const n = first / TILE;
    const bundle = await read(tilePath("entries", n, size), widthOf(n, size) * MAX_FRAMED);
    if (bundle === null) throw new Refused("tiles", first);
    let offset = 0;
    for (let index = first; index < size && index < first + TILE; index += 1n) {
      const [high, low] = bundle.subarray(offset, offset + 2);
      if (high === undefined || low === undefined) throw new Refused("tiles", index);
      const start = offset + 2;
      offset = start + high * 256 + low;
      if (offset > bundle.length) throw new Refused("tiles", index);
      const entry = copyOf(bundle.subarray(start, offset)); // kept, where the reader's may change
      const at = Number(index) * HASH;
      if (!equal(await leafHash(entry), hashes.subarray(at, at + HASH)))
        throw new Refused("tiles", index);
      entries.push(entry);
    }
    if (offset !== bundle.length) throw new Refused("tiles", first);
  }
  return entries;
}

interface Walked {
  /** Each event leaf's index and time, in order: neither ever decreases. */
  readonly times: readonly { readonly index: bigint; readonly time: bigint }[];
  readonly streams: bigint;
}

/** An entry's leaf, or nothing where it does not decode. */
function decoded(kind: LogKind, entry: Bytes | undefined): Leaf | undefined {
  try {
    return entry === undefined ? undefined : decodeLeaf(kind, entry);
  } catch (error) {
    if (error instanceof Refused) return undefined;
    throw error;
  }
}

/** Step 6: the leaves, in index order, then the introductions none of them held. */
function walkLeaves(
  entries: readonly Bytes[],
  entry: TrustEntry,
  introductions: readonly Introduction[],
): Walked {
  const bridge = decoded(entry.kind, entries[0]);
  if (bridge?.type !== "bridge" || bridge.origin !== entry.origin) throw new Refused("bridge", 0n);
  const introducedAt = new Map(introductions.map(({ from, note }) => [from - 1n, note]));
  const lastOf = new Map<string, bigint>();
  const times: { index: bigint; time: bigint }[] = [];
  let chained = bridge.headHash;
  let seq: bigint | undefined;
  for (const [i, held] of entries.entries()) {
    if (i === 0) continue;
    const index = BigInt(i);
    const leaf = decoded(entry.kind, held);
    if (leaf === undefined || leaf.type === "bridge") throw new Refused("leaf", index);
    if (leaf.type === "key") {
      if (introducedAt.get(index) !== leaf.introduction) throw new Refused("keys", index);
      introducedAt.delete(index);
      continue;
    }
    if (leaf.prevHash !== chained) throw new Refused("chain", index);
    if (seq !== undefined && leaf.seq <= seq) throw new Refused("order", index);
    const time = timeOf(leaf.time, index);
    if (time < (times.at(-1)?.time ?? time)) throw new Refused("time", index);
    if (leaf.orgPrev !== (lastOf.get(leaf.org) ?? 0n)) throw new Refused("org_walk", index);
    chained = leaf.eventHash;
    seq = leaf.seq;
    times.push({ index, time });
    lastOf.set(leaf.org, index);
  }
  for (const index of introducedAt.keys()) {
    if (index < BigInt(entries.length)) throw new Refused("keys", index);
  }
  lastOf.delete("");
  return { times, streams: BigInt(lastOf.size) };
}

function timeOf(time: string, index: bigint): bigint {
  try {
    return ms(time);
  } catch (error) {
    if (error instanceof Refused) throw new Refused(error.code, index);
    throw error;
  }
}

/** Section 10.4. */
export async function verifyDirectory(read: ReadFile, entry: TrustEntry): Promise<CheckedLog> {
  const introductions = await verifyLogKeys(
    await needed(read, "log-keys.json", MAX_LOG_KEYS),
    entry,
  );
  const { heads, last } = await checkHeads(read, { entry, introductions });
  const hashes = await checkTiles(read, heads, last);
  const entries = await readEntries(read, hashes, last.size);
  const { times, streams } = walkLeaves(entries, entry, introductions);
  let covered = 0;
  for (const head of heads) {
    while ((times[covered]?.index ?? head.size) < head.size) covered += 1;
    const newest = times[covered - 1];
    if (newest !== undefined && head.time < newest.time) throw new Refused("time", head.size);
  }
  return { leaves: last.size, heads: BigInt(heads.length), streams };
}
