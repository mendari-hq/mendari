// SPDX-License-Identifier: Apache-2.0
// Sections 8 and 10.4: a whole log, from an export directory and its trust entry alone.
import { type Bytes, copyOf, equal, H, joined, whole } from "./bytes.js";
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
import { Tiling } from "./tiling.js";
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

/** What the tiles and the leaves are held to of a head: not its name, which is the log's, and which
 * would keep the note it was cut from. */
type CheckedHead = Pick<Head, "size" | "root" | "time" | "recalls">;

interface Heads {
  /** The first head of each size. Those after it say the same tree at a later time, so what holds
   * of it against the tiles and the leaves holds of them. */
  readonly heads: readonly CheckedHead[];
  readonly last: CheckedHead;
  readonly count: bigint;
}

/** Step 2: every head in its order, then the checkpoint. The file is read twice, since all of it is in
 * its form before any head is verified, and no more of it is kept than heads that were. The second
 * reading is checked whole, form and all: a file that changed after the first is held to as much. */
async function checkHeads(files: ExportFiles, trust: Trust): Promise<Heads> {
  for await (const _ of notesOf(files));
  const heads: CheckedHead[] = [];
  let last: { readonly note: Bytes; readonly head: CheckedHead } | undefined;
  let count = 0n;
  for await (const note of notesOf(files)) {
    const { origin: _, ...head } = await verifyHead(note, trust);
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

/** The hashes of tile `n` of a level that `total` hashes fill: a file of exactly its width. */
async function readTile(
  files: ExportFiles,
  level: number,
  n: bigint,
  total: bigint,
): Promise<Bytes> {
  const length = widthOf(n, total) * HASH;
  const tile = await files.read(tilePath(`${level}`, n, total), length);
  if (tile === null || tile.length !== length) throw new Refused("tiles");
  return tile;
}

/** Steps 3 and 4: the tiles give the last head, and then every earlier one. Level 0 is read once and
 * makes every root there is to compare, so an earlier head that is a fork waits for the last to hold. */
async function checkTiles(files: ExportFiles, { heads, last }: Heads): Promise<Tiling> {
  const tiling = new Tiling();
  let next = 0;
  let fork: Refused | undefined;
  for (let n = 0; BigInt(n) * TILE < last.size; n += 1) {
    const tile = await readTile(files, 0, BigInt(n), last.size);
    const first = BigInt(n) * TILE;
    const inside: CheckedHead[] = [];
    for (let head = heads[next]; head !== undefined && head.size <= first + TILE;) {
      inside.push(head);
      head = heads[(next += 1)];
    }
    const roots = await tiling.add(
      tile,
      inside.map(({ size }) => Number(size - first)),
    );
    for (const [i, { size, root }] of inside.entries()) {
      if (equal(roots[i] ?? new Uint8Array(0), root)) continue;
      if (size === last.size) throw new Refused("tiles");
      fork ??= new Refused("fork", size);
    }
  }
  for (let level = 1; last.size >> BigInt(8 * level) > 0n; level += 1) {
    const total = last.size >> BigInt(8 * level);
    for (let n = 0; BigInt(n) * TILE < total; n += 1) {
      const tile = await readTile(files, level, BigInt(n), total);
      if (!equal(await H(tile), await tiling.tileHash(level, n))) throw new Refused("tiles");
    }
  }
  if (fork !== undefined) throw fork;
  return tiling;
}

/** Step 5, of bundle `n`: its entries, each the one its level-0 hash is of. All their hashes are held at
 * once to the tile that step 3 read, by its hash. Where they are not that tile's, the answer is `tiles`
 * already, and the tile is read again only to say which entry is the first of another hash: one that is
 * no longer what step 3 read says nothing, and the bundle's first entry is the place. */
async function readEntries(
  files: ExportFiles,
  tiling: Tiling,
  n: number,
  size: bigint,
): Promise<readonly Bytes[]> {
  const first = BigInt(n) * TILE;
  const width = widthOf(BigInt(n), size);
  const read = await files.read(tilePath("entries", BigInt(n), size), width * MAX_FRAMED);
  if (read === null) throw new Refused("tiles", first);
  const bundle = copyOf(read); // hashed, then decoded, where the reader's may change
  const entries: Bytes[] = [];
  let offset = 0;
  while (entries.length < width) {
    const [high = 0, low = 0] = bundle.subarray(offset, offset + 2);
    const end = offset + 2 + high * 256 + low;
    if (end > bundle.length) break;
    entries.push(bundle.subarray(offset + 2, end));
    offset = end;
  }
  const hashes = await Promise.all(entries.map(leafHash));
  const tileHash = await tiling.tileHash(0, n);
  if (!equal(await H(...hashes), tileHash)) {
    const again = await files.read(tilePath("0", BigInt(n), size), width * HASH);
    const tile = copyOf(again ?? new Uint8Array(0));
    if (!equal(await H(tile), tileHash)) throw new Refused("tiles", first);
    const other = hashes.findIndex(
      (hash, i) => !equal(hash, tile.subarray(i * HASH, (i + 1) * HASH)),
    );
    throw new Refused("tiles", first + BigInt(other < 0 ? entries.length : other));
  }
  if (offset !== bundle.length) throw new Refused("tiles", first);
  return entries;
}

/** Section 5.2: a chain's last event whole, or none of it. */
function isBridgeForm({ seq, time, headHash }: BridgeLeaf): boolean {
  if (seq === 0n && time === "" && headHash === NO_HASH) return true;
  return seq !== 0n && msOf(time) !== undefined && headHash !== NO_HASH;
}

/** An entry's leaf, or nothing where it does not decode. */
function decoded(kind: LogKind, entry: Bytes): Leaf | undefined {
  try {
    return decodeLeaf(kind, entry);
  } catch (error) {
    if (error instanceof Refused) return undefined;
    throw error;
  }
}

/** Steps 6 and 7, a leaf at a time in index order. Nothing is kept of a leaf but what a later one or a
 * head is held to: the last index of each stream, and on a registry's log each recall. */
class Walk {
  /** The index of the next leaf. */
  #index = 0;
  #chained = "";
  #seq = 0n;
  /** The time no later event may be before, and that of the last event leaf. */
  #latest: bigint | undefined;
  #newest: bigint | undefined;
  readonly #introducedAt: Map<bigint, string>;
  readonly #lastOf = new Map<string, number>();
  /** Each version recalled, and the hash of the event that did. */
  readonly #recalled = new Map<string, string>();
  #hashed: { readonly recalls: number; readonly hash: Bytes } | undefined;
  #nextHead = 0;
  /** The first head that does not hold (step 7), which waits for every leaf to (step 6). */
  #uncovered: Refused | undefined;

  constructor(
    private readonly entry: TrustEntry,
    introductions: readonly Introduction[],
    private readonly heads: readonly CheckedHead[],
  ) {
    this.#introducedAt = new Map(introductions.map(({ from, note }) => [from - 1n, note]));
  }

  async take(entry: Bytes): Promise<void> {
    if (this.#index === 0) this.#bridge(entry);
    else this.#later(BigInt(this.#index), entry);
    this.#index += 1;
    const head = this.heads[this.#nextHead];
    if (head?.size !== BigInt(this.#index)) return;
    this.#nextHead += 1;
    if (this.#uncovered === undefined) await this.#cover(head);
  }

  #bridge(entry: Bytes): void {
    const bridge = decoded(this.entry.kind, entry);
    if (bridge?.type !== "bridge" || bridge.origin !== this.entry.origin || !isBridgeForm(bridge))
      throw new Refused("bridge", 0n);
    this.#chained = bridge.headHash;
    this.#seq = bridge.seq;
    this.#latest = msOf(bridge.time); // an empty chain has none
  }

  #later(index: bigint, entry: Bytes): void {
    const leaf = decoded(this.entry.kind, entry);
    if (leaf === undefined || leaf.type === "bridge") throw new Refused("leaf", index);
    if (leaf.type === "key") {
      if (this.#introducedAt.get(index) !== leaf.introduction) throw new Refused("keys", index);
      this.#introducedAt.delete(index);
      return;
    }
    if (leaf.prevHash !== this.#chained) throw new Refused("chain", index);
    if (leaf.seq <= this.#seq) throw new Refused("order", index);
    const time = msOf(leaf.time);
    if (time === undefined || (this.#latest !== undefined && time < this.#latest))
      throw new Refused("time", index);
    if (leaf.orgPrev !== BigInt(this.#lastOf.get(leaf.org) ?? 0))
      throw new Refused("org_walk", index);
    if (this.entry.kind === "registry" && leaf.kind === "agent.yanked") {
      if (versionParts(leaf.subject) === undefined || this.#recalled.has(leaf.subject))
        throw new Refused("leaf", index);
      this.#recalled.set(leaf.subject, leaf.eventHash);
    }
    this.#chained = leaf.eventHash;
    this.#seq = leaf.seq;
    this.#latest = time;
    this.#newest = time;
    this.#lastOf.set(leaf.org, this.#index);
  }

  /** Step 7, of the head that covers the leaves taken. */
  async #cover(head: CheckedHead): Promise<void> {
    if (this.#newest !== undefined && head.time < this.#newest) {
      this.#uncovered = new Refused("time", head.size);
    } else if (head.recalls !== undefined && !equal(await this.#recallsHash(), head.recalls)) {
      this.#uncovered = new Refused("recalls", head.size);
    }
  }

  /** The hash of the recalls so far: the set only grows, so it is made again only where it did. */
  async #recallsHash(): Promise<Bytes> {
    if (this.#hashed?.recalls !== this.#recalled.size) {
      const recalls = Array.from(this.#recalled, ([version, hash]) => recallText(version, hash));
      // Each is ASCII (a version's form), so a sort by UTF-16 code units is one by bytes.
      this.#hashed = { recalls: recalls.length, hash: await recallsHash(recalls.sort()) };
    }
    return this.#hashed.hash;
  }

  /** Once every leaf was taken: the introductions none of them held, then the first head that does not
   * hold. Gives the number of organizations' streams. */
  end(): bigint {
    for (const index of this.#introducedAt.keys()) {
      if (index < BigInt(this.#index)) throw new Refused("keys", index);
    }
    if (this.#uncovered !== undefined) throw this.#uncovered;
    return BigInt(this.#lastOf.size - (this.#lastOf.has("") ? 1 : 0));
  }
}

/** Steps 5 to 7: a bundle at a time, and none kept. A leaf that is refused waits until every entry
 * holds, since step 5 is of them all. */
async function checkLeaves(
  files: ExportFiles,
  tiling: Tiling,
  walk: Walk,
  size: bigint,
): Promise<bigint> {
  let refused: { readonly error: unknown } | undefined;
  for (let n = 0; BigInt(n) * TILE < size; n += 1) {
    const entries = await readEntries(files, tiling, n, size);
    if (refused !== undefined) continue;
    try {
      for (const entry of entries) await walk.take(entry);
    } catch (error) {
      refused = { error };
    }
  }
  if (refused !== undefined) throw refused.error;
  return walk.end();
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
    const tile = await readTile(files, level, n, size >> BigInt(8 * level));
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
  const tiling = await checkTiles(files, heads);
  const walk = new Walk(entry, introductions, heads.heads);
  const streams = await checkLeaves(files, tiling, walk, heads.last.size);
  return { leaves: heads.last.size, heads: heads.count, streams };
}
