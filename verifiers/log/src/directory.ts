// SPDX-License-Identifier: Apache-2.0
// Sections 8 and 10.4: a whole log, from an export directory and its trust entry alone.
import { type Bytes, copyOf, equal, joined, whole } from "./bytes.js";
import { asObject, asString, onlyMembers, parseJson } from "./json.js";
import {
  type Head,
  type Introduction,
  isOneTree,
  MAX_LOG_KEYS,
  type Trust,
  type TrustEntry,
  verifyHead,
  verifyLogKeys,
} from "./keys.js";
import { type BridgeLeaf, decodeLeaf, type Leaf, type LogKind } from "./leaf.js";
import { parseNote } from "./note.js";
import { recallsHash, recallText, versionParts } from "./recalls.js";
import { Refused } from "./refused.js";
import { ms } from "./time.js";
import { leafHash, nodeHash, Tree } from "./tree.js";

const HASH = 32;
const TILE = 256n;
const NO_HASH = "0".repeat(2 * HASH);
const NEWLINE = 10;
const MAX_LINE = 128 * 1_024;
/** The longest entry a bundle can frame, with its length. One past an entry's cap is `leaf`, once
 * its hash holds, so a bundle is read past the caps. */
const MAX_FRAMED = 2 + 0xffff;

/** The files of an export, by their paths in it with `/` between the parts. A buffer given may be used
 * again once the next file or part is asked for: nothing is kept of it but copies. */
export interface ExportFiles {
  /** A file's bytes; `null`: there is none. Of one longer than `most` bytes, its first `most + 1` are
   * enough: no more need be read to refuse it. */
  read(path: string, most: number): Promise<Bytes | null>;
  /** A file's bytes in parts of any length, in order; none where there is no file. What follows the
   * last part asked for need not be read. */
  parts(path: string): AsyncIterable<Uint8Array>;
}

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

async function needed(files: ExportFiles, path: string, most: number): Promise<Bytes> {
  const bytes = await files.read(path, most);
  if (bytes === null) throw new Refused("malformed");
  return bytes;
}

/** The lines of a file, less the newline that ends each. One past its cap is refused before more of
 * it is asked for. */
async function* linesOf(parts: AsyncIterable<Uint8Array>): AsyncGenerator<Bytes> {
  let line: Bytes[] = []; // in pieces, until its newline
  let length = 0;
  for await (const part of parts) {
    for (let start = 0; start < part.length;) {
      const newline = part.indexOf(NEWLINE, start);
      const end = newline < 0 ? part.length : newline;
      length += end - start;
      if (length > MAX_LINE) throw new Refused("too_large");
      line.push(copyOf(part.subarray(start, end)));
      start = end + 1;
      if (newline < 0) continue;
      yield joined(line);
      [line, length] = [[], 0];
    }
  }
  if (length > 0) throw new Refused("malformed");
}

/** `heads.jsonl`: each line's note. */
async function* notesOf(files: ExportFiles): AsyncGenerator<Bytes> {
  for await (const held of linesOf(files.parts("heads.jsonl"))) {
    const line = asObject(parseJson(held));
    onlyMembers(line, "note");
    yield new TextEncoder().encode(asString(line.members.get("note")));
  }
}

interface Heads {
  /** The first head of each size. Those after it say the same tree at a later time, so what holds
   * of it against the tiles and the leaves holds of them. */
  readonly heads: readonly Head[];
  readonly last: Head;
  readonly count: bigint;
}

/** Step 2: every head in its order, then the checkpoint. The file is read twice, since all of it is in
 * its form before any head is verified, and no more of it is kept than heads that were. */
async function checkHeads(files: ExportFiles, trust: Trust): Promise<Heads> {
  for await (const _ of notesOf(files));
  const heads: Head[] = [];
  let last: { readonly note: Bytes; readonly head: Head } | undefined;
  let count = 0n;
  for await (const note of notesOf(files)) {
    const head = await verifyHead(note, trust);
    const before = last?.head;
    if (before !== undefined) {
      if (head.size < before.size) throw new Refused("rolled_back", head.size);
      if (head.size === before.size && !isOneTree(head, before))
        throw new Refused("fork", head.size);
      if (head.time < before.time) throw new Refused("time", head.size);
    }
    if (head.size !== before?.size) heads.push(head);
    last = { note, head };
    count += 1n;
  }
  if (last === undefined) throw new Refused("malformed");
  if (!equal(await needed(files, "checkpoint", last.note.length), last.note))
    throw new Refused("malformed");
  return { heads, last: last.head, count };
}

/** The hashes of one level of the tiles of `size` leaves, each file of exactly its width. */
async function readLevel(files: ExportFiles, level: bigint, size: bigint): Promise<Bytes> {
  const total = size >> (8n * level);
  const tiles: Bytes[] = [];
  for (let n = 0n; n * TILE < total; n += 1n) {
    const length = widthOf(n, total) * HASH;
    const tile = await files.read(tilePath(`${level}`, n, total), length);
    if (tile === null || tile.length !== length) throw new Refused("tiles");
    tiles.push(copyOf(tile)); // kept, where the reader's may change
  }
  // Only now is `total` known to be a number of hashes that were read.
  const hashes = new Uint8Array(Number(total) * HASH);
  tiles.forEach((tile, n) => hashes.set(tile, n * Number(TILE) * HASH));
  return hashes;
}

/** Steps 3 and 4: the tiles give the last head, and then every earlier one. */
async function checkTiles(files: ExportFiles, { heads, last }: Heads): Promise<Bytes> {
  const hashes = await readLevel(files, 0n, last.size);
  const tree = await Tree.of(hashes);
  if (!equal(await tree.root(last.size), last.root)) throw new Refused("tiles");
  for (let level = 1n; last.size >> (8n * level) > 0n; level += 1n) {
    if (!equal(await readLevel(files, level, last.size), tree.level(8 * Number(level)))) {
      throw new Refused("tiles");
    }
  }
  for (const head of heads) {
    if (!equal(await tree.root(head.size), head.root)) throw new Refused("fork", head.size);
  }
  return hashes;
}

/** Step 5: the entries of the bundles, each the one its level-0 hash is of. */
async function readEntries(
  files: ExportFiles,
  hashes: Bytes,
  size: bigint,
): Promise<readonly Bytes[]> {
  const entries: Bytes[] = [];
  for (let first = 0n; first < size; first += TILE) {
    const n = first / TILE;
    const bundle = await files.read(tilePath("entries", n, size), widthOf(n, size) * MAX_FRAMED);
    if (bundle === null) throw new Refused("tiles", first);
    let offset = 0;
    for (let index = first; index < size && index < first + TILE; index += 1n) {
      const [high = 0, low = 0] = bundle.subarray(offset, offset + 2);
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
  /** The index of each recall of a registry's log, and its text in the hash of them. */
  readonly recalls: readonly { readonly index: bigint; readonly recall: string }[];
  readonly streams: bigint;
}

/** Section 5.2: a chain's last event whole, or none of it. */
function isBridgeForm({ seq, time, headHash }: BridgeLeaf): boolean {
  if (seq === 0n && time === "" && headHash === NO_HASH) return true;
  return seq !== 0n && msOf(time) !== undefined && headHash !== NO_HASH;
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
  if (bridge?.type !== "bridge" || bridge.origin !== entry.origin || !isBridgeForm(bridge))
    throw new Refused("bridge", 0n);
  const introducedAt = new Map(introductions.map(({ from, note }) => [from - 1n, note]));
  const lastOf = new Map<string, bigint>();
  const times: { index: bigint; time: bigint }[] = [];
  const recalled = new Set<string>();
  const recalls: { index: bigint; recall: string }[] = [];
  let { headHash: chained, seq } = bridge;
  let latest = msOf(bridge.time); // an empty chain has none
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
    if (leaf.seq <= seq) throw new Refused("order", index);
    const time = msOf(leaf.time);
    if (time === undefined || (latest !== undefined && time < latest))
      throw new Refused("time", index);
    if (leaf.orgPrev !== (lastOf.get(leaf.org) ?? 0n)) throw new Refused("org_walk", index);
    if (entry.kind === "registry" && leaf.kind === "agent.yanked") {
      const { subject } = leaf;
      if (versionParts(subject) === undefined || recalled.has(subject))
        throw new Refused("leaf", index);
      recalled.add(subject);
      recalls.push({ index, recall: recallText(subject, leaf.eventHash) });
    }
    chained = leaf.eventHash;
    seq = leaf.seq;
    latest = time;
    times.push({ index, time });
    lastOf.set(leaf.org, index);
  }
  for (const index of introducedAt.keys()) {
    if (index < BigInt(entries.length)) throw new Refused("keys", index);
  }
  lastOf.delete("");
  return { times, recalls, streams: BigInt(lastOf.size) };
}

/** A leaf's time, or nothing where it is not in its form. */
function msOf(time: string): bigint | undefined {
  try {
    return ms(time);
  } catch (error) {
    if (error instanceof Refused) return undefined;
    throw error;
  }
}

/** Step 7: each head against the leaves it covers. */
async function checkCovered(heads: readonly Head[], { times, recalls }: Walked): Promise<void> {
  const below = (size: bigint, held: readonly { index: bigint }[], from: number): number => {
    let count = from;
    while ((held[count]?.index ?? size) < size) count += 1;
    return count;
  };
  let [events, listed] = [0, 0];
  let hash = await recallsHash([]);
  for (const head of heads) {
    events = below(head.size, times, events);
    const newest = times[events - 1];
    if (newest !== undefined && head.time < newest.time) throw new Refused("time", head.size);
    if (head.recalls === undefined) continue;
    const before = listed;
    listed = below(head.size, recalls, listed);
    // Each is ASCII (a version's form), so a sort by UTF-16 code units is one by bytes.
    if (listed > before)
      hash = await recallsHash(
        recalls
          .slice(0, listed)
          .map(({ recall }) => recall)
          .sort(),
      );
    if (!equal(hash, head.recalls)) throw new Refused("recalls", head.size);
  }
}

/** The largest power of two smaller than `width`, and its exponent. */
function splitOf(width: bigint): { readonly k: bigint; readonly height: number } {
  const height = (width - 1n).toString(2).length - 1;
  return { k: 1n << BigInt(height), height };
}

/** The consistency proof (section 6.4) from the first `first` leaves to the `size` a directory's
 * tiles are of, reading no tile it does not need. Nothing is checked here: the proof is, against two
 * signed roots. Refused where a tile is not there. */
async function proofFrom(files: ExportFiles, first: bigint, size: bigint): Promise<Bytes[]> {
  /** The root of 2^`height` leaves, the `i`th such run: of some hashes of one tile. */
  const node = async (height: number, i: bigint): Promise<Bytes> => {
    const level = Math.floor(height / 8);
    const count = 1n << BigInt(height % 8);
    const n = (i * count) / TILE;
    const total = size >> BigInt(8 * level);
    const length = widthOf(n, total) * HASH;
    const tile = await files.read(tilePath(`${level}`, n, total), length);
    if (tile === null || tile.length !== length) throw new Refused("tiles");
    const start = Number((i * count) % TILE) * HASH;
    return (await Tree.of(tile.slice(start, start + Number(count) * HASH))).root(count);
  };
  const rootOf = async (start: bigint, end: bigint): Promise<Bytes> => {
    const width = end - start;
    if (width === 1n) return node(0, start);
    const { k, height } = splitOf(width);
    if (2n * k === width) return node(height + 1, start / width);
    return nodeHash(await rootOf(start, start + k), await rootOf(start + k, end));
  };
  const proof = async (
    m: bigint,
    start: bigint,
    end: bigint,
    isWhole: boolean,
  ): Promise<Bytes[]> => {
    if (m === end - start) return isWhole ? [] : [await rootOf(start, end)];
    const { k } = splitOf(end - start);
    const middle = start + k;
    return m <= k
      ? [...(await proof(m, start, middle, isWhole)), await rootOf(middle, end)]
      : [...(await proof(m - k, middle, end, false)), await rootOf(start, middle)];
  };
  return proof(first, 0n, size, true);
}

/** The proof from a head of `kept` leaves to a directory's `checkpoint`, made from its tiles. Empty
 * where they make none: the checkpoint is no larger, or is no head, or a tile is not there. */
export async function exportedProof(
  files: ExportFiles,
  checkpoint: Uint8Array,
  kept: bigint,
): Promise<readonly Bytes[]> {
  try {
    const size = whole(parseNote(checkpoint).text.split("\n")[1] ?? "", 1n);
    return size > kept ? await proofFrom(files, kept, size) : [];
  } catch (error) {
    if (error instanceof Refused) return [];
    throw error;
  }
}

/** Section 10.4. */
export async function verifyDirectory(files: ExportFiles, entry: TrustEntry): Promise<CheckedLog> {
  const listed = await needed(files, "log-keys.json", MAX_LOG_KEYS);
  const introductions = await verifyLogKeys(listed, entry);
  const heads = await checkHeads(files, { entry, introductions });
  const hashes = await checkTiles(files, heads);
  const entries = await readEntries(files, hashes, heads.last.size);
  const walked = walkLeaves(entries, entry, introductions);
  await checkCovered(heads.heads, walked);
  return { leaves: heads.last.size, heads: heads.count, streams: walked.streams };
}
