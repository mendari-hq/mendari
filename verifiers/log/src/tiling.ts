// SPDX-License-Identifier: Apache-2.0
// Sections 6.1 and 8.1: the tree of an export's level-0 tiles, taken one at a time and not kept. What
// is left of a tile is one hash of its bytes, which holds a later reading to the first.
import { type Bytes, copyOf, H } from "./bytes.js";
import { nodeHash, Tree } from "./tree.js";

const HASH = 32;
const WIDTH = 256;
const TILE_HEIGHT = 8;

/** Hashes in their order, in blocks that are never copied to grow. */
class Hashes {
  readonly #blocks: Bytes[] = [];
  #count = 0;

  push(hash: Bytes): void {
    const at = this.#count % WIDTH;
    if (at === 0) this.#blocks.push(new Uint8Array(WIDTH * HASH));
    this.#blocks.at(-1)?.set(hash, at * HASH);
    this.#count += 1;
  }

  get length(): number {
    return this.#count;
  }

  at(i: number): Bytes {
    if (i < 0 || i >= this.#count) throw new RangeError("a hash that is not held");
    const start = (i % WIDTH) * HASH;
    return (this.#blocks[Math.floor(i / WIDTH)] ?? new Uint8Array(0)).slice(start, start + HASH);
  }
}

/** A level of tiles: the hashes of the one that is not full yet, and the hash of each before it. */
interface Level {
  readonly open: Bytes;
  width: number;
  readonly tiles: Hashes;
}

export class Tiling {
  /** At `h`: the root of the last 2^h leaves, where they are a whole run that is no part of a larger
   * one yet. These and an unfilled tile give any root there is to ask for. */
  readonly #runs: (Bytes | undefined)[] = [];
  readonly #levels: Level[] = [];

  /** Takes the next level-0 tile, full but for the last one. Gives, for each of `counts`, the root
   * of every leaf before it and that many of its own. */
  async add(given: Uint8Array, counts: readonly number[]): Promise<readonly Bytes[]> {
    const tile = copyOf(given); // the same bytes are hashed twice
    const tree = await Tree.of(tile);
    const roots: Bytes[] = [];
    for (const count of counts) {
      let root = await tree.root(BigInt(count));
      for (const run of this.#runs) if (run !== undefined) root = await nodeHash(run, root);
      roots.push(root);
    }
    this.#level(0).tiles.push(await H(tile));
    if (tile.length === WIDTH * HASH) await this.#carry(await tree.root(BigInt(WIDTH)));
    return roots;
  }

  /** The root of one more full tile, joined to the runs it completes. */
  async #carry(tile: Bytes): Promise<void> {
    let root = tile;
    for (let height = TILE_HEIGHT; ; height += 1) {
      if (height % TILE_HEIGHT === 0) await this.#hold(height / TILE_HEIGHT, root);
      const before = this.#runs[height];
      if (before === undefined) {
        this.#runs[height] = root;
        return;
      }
      this.#runs[height] = undefined;
      root = await nodeHash(before, root);
    }
  }

  #level(at: number): Level {
    return (this.#levels[at] ??= {
      open: new Uint8Array(WIDTH * HASH),
      width: 0,
      tiles: new Hashes(),
    });
  }

  async #hold(at: number, hash: Bytes): Promise<void> {
    const level = this.#level(at);
    level.open.set(hash, level.width * HASH);
    level.width += 1;
    if (level.width < WIDTH) return;
    level.tiles.push(await H(level.open));
    level.width = 0;
  }

  /** SHA-256 of the bytes of tile `n` of `level`: of those that were given at level 0, and above it of
   * those that level 0 makes. */
  async tileHash(level: number, n: number): Promise<Bytes> {
    const { open, width, tiles } = this.#level(level);
    return n === tiles.length && width > 0 ? H(open.subarray(0, width * HASH)) : tiles.at(n);
  }
}
