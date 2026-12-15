// SPDX-License-Identifier: Apache-2.0
// Section 6: the Merkle tree, as RFC 9162 hashes and proves one.
import { type Bytes, copyOf, equal, H } from "./bytes.js";
import { Refused } from "./refused.js";

const HASH = 32;
const MAX_INCLUSION = 63;
export const MAX_CONSISTENCY = 64;
const BATCH = 1_024;
const LEAF = Uint8Array.of(0);
const NODE = Uint8Array.of(1);

export const leafHash = (entry: Uint8Array): Promise<Bytes> => H(LEAF, entry);
export const nodeHash = (left: Uint8Array, right: Uint8Array): Promise<Bytes> => H(NODE, left, right);

/** A tree's complete subtrees: level `h` holds the root of each whole run of 2^h leaves. Any
 * size's root is the fold of at most one node a level. */
export class Tree {
  private constructor(private readonly levels: readonly Bytes[]) {}

  /** The tree of these leaf hashes, 32 bytes each, one after another. */
  static async of(leafHashes: Bytes): Promise<Tree> {
    const leaves = copyOf(leafHashes); // the caller's may change after
    const levels = [leaves];
    for (let below = leaves; below.length >= 2 * HASH;) {
      const count = Math.floor(below.length / (2 * HASH));
      const level = new Uint8Array(count * HASH);
      for (let start = 0; start < count; start += BATCH) {
        const length = Math.min(BATCH, count - start);
        const made = await Promise.all(
          Array.from({ length }, (_, i) => {
            const at = (start + i) * 2 * HASH;
            return nodeHash(
              below.subarray(at, at + HASH),
              below.subarray(at + HASH, at + 2 * HASH),
            );
          }),
        );
        made.forEach((hash, i) => level.set(hash, (start + i) * HASH));
      }
      levels.push(level);
      below = level;
    }
    return new Tree(levels);
  }

  get size(): bigint {
    return BigInt((this.levels[0]?.length ?? 0) / HASH);
  }

  /** The hashes of level `height`: each covers 2^height leaves. */
  level(height: number): Bytes {
    return (this.levels[height] ?? new Uint8Array(0)).slice();
  }

  /** `MTH` of the first `size` leaves. */
  async root(size: bigint): Promise<Bytes> {
    if (size < 1n || size > this.size) throw new RangeError("a size the tree does not hold");
    let root: Bytes | undefined;
    for (let height = 0, left = Number(size); left > 0; height += 1, left = Math.floor(left / 2)) {
      if (left % 2 === 0) continue;
      const node = (this.levels[height] ?? new Uint8Array(0)).slice((left - 1) * HASH, left * HASH);
      root = root === undefined ? node : await nodeHash(node, root);
    }
    if (root === undefined) throw new RangeError("a size the tree does not hold");
    return root;
  }
}

export interface Inclusion {
  readonly index: bigint;
  readonly size: bigint;
  readonly leafHash: Bytes;
  readonly proof: readonly Bytes[];
  readonly root: Bytes;
}

/** Section 6.3. Refused with `inclusion`, or `too_large`, at the index. */
export async function verifyInclusion(given: Inclusion): Promise<void> {
  if (given.proof.length > MAX_INCLUSION) throw new Refused("too_large", given.index);
  const refused = new Refused("inclusion", given.index);
  if (given.index < 0n || given.index >= given.size) throw refused;
  let [fn, sn, r] = [given.index, given.size - 1n, given.leafHash];
  for (const p of given.proof) {
    if (sn === 0n || p.length !== HASH) throw refused;
    if (fn % 2n === 1n || fn === sn) {
      r = await nodeHash(p, r);
      while (fn % 2n === 0n && fn !== 0n) [fn, sn] = [fn >> 1n, sn >> 1n];
    } else {
      r = await nodeHash(r, p);
    }
    [fn, sn] = [fn >> 1n, sn >> 1n];
  }
  if (sn !== 0n || !equal(r, given.root)) throw refused;
}

export interface Consistency {
  readonly first: bigint;
  readonly second: bigint;
  readonly proof: readonly Bytes[];
  readonly firstRoot: Bytes;
  readonly secondRoot: Bytes;
}

/** Section 6.4. `fork`: the proof leads to the second root from another first tree, which no one
 * can make between two heads of one history. `neither`: it shows nothing. A proof past its cap is
 * refused (`too_large`), at the second size. */
export async function consistency(given: Consistency): Promise<"consistent" | "fork" | "neither"> {
  const { first, second, firstRoot, secondRoot } = given;
  if (given.proof.length > MAX_CONSISTENCY) throw new Refused("too_large", second);
  if (first === second) {
    return given.proof.length === 0 && equal(firstRoot, secondRoot) ? "consistent" : "neither";
  }
  if (first > second || first <= 0n) return "neither";
  if (given.proof.length === 0 || given.proof.some((hash) => hash.length !== HASH))
    return "neither";
  const isPower = (first & (first - 1n)) === 0n;
  const [start, ...rest] = isPower ? [firstRoot, ...given.proof] : given.proof;
  if (start === undefined) return "neither";
  let [fn, sn] = [first - 1n, second - 1n];
  while (fn % 2n === 1n) [fn, sn] = [fn >> 1n, sn >> 1n];
  let [fr, sr] = [start, start];
  for (const c of rest) {
    if (sn === 0n) return "neither";
    if (fn % 2n === 1n || fn === sn) {
      [fr, sr] = [await nodeHash(c, fr), await nodeHash(c, sr)];
      while (fn % 2n === 0n && fn !== 0n) [fn, sn] = [fn >> 1n, sn >> 1n];
    } else {
      sr = await nodeHash(sr, c);
    }
    [fn, sn] = [fn >> 1n, sn >> 1n];
  }
  if (sn !== 0n || !equal(sr, secondRoot)) return "neither";
  return equal(fr, firstRoot) ? "consistent" : "fork";
}

/** Section 6.4, as a check of its own: refused with `consistency` whatever the proof shows, at
 * the second size. */
export async function verifyConsistency(given: Consistency): Promise<void> {
  if ((await consistency(given)) !== "consistent") throw new Refused("consistency", given.second);
}
