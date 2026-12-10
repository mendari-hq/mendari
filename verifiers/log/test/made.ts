// SPDX-License-Identifier: Apache-2.0
// Small logs of the tests' own, made by RFC 9162's definitions and this folder's keys: nothing here
// uses the tree or the signature check that is tested.
import { type Bytes, concat, framed, H, text, u32, u64 } from "../src/bytes.js";
import { encodeLeaf, eventHash, type LogKind, toBase64 } from "../src/index.js";
import type { Signer } from "./ed25519.js";

export const ENGINE = "engine.example/mendari/log";
export const REGISTRY = "hub.example/mendari/registry-log";
export const NO_HASH = "0".repeat(64);

/** The hash of a range of leaves taken as one node, or nothing where the range is to be split. */
type Node = (from: bigint, to: bigint) => Promise<Bytes> | undefined;

/** RFC 9162's trees (2.1.1) and proofs (2.1.3.1, 2.1.4.1), over the nodes given. */
export class Made {
  constructor(private readonly node: Node) {}

  async root(from: bigint, to: bigint): Promise<Bytes> {
    const held = this.node(from, to);
    if (held !== undefined) return held;
    const middle = from + split(to - from);
    return H(Uint8Array.of(1), await this.root(from, middle), await this.root(middle, to));
  }

  async inclusion(index: bigint, to: bigint, from = 0n): Promise<Bytes[]> {
    if (to - from === 1n) return [];
    const middle = from + split(to - from);
    return index < middle
      ? [...(await this.inclusion(index, middle, from)), await this.root(middle, to)]
      : [...(await this.inclusion(index, to, middle)), await this.root(from, middle)];
  }

  async consistency(first: bigint, to: bigint, from = 0n, isWhole = true): Promise<Bytes[]> {
    if (first === to) return isWhole ? [] : [await this.root(from, to)];
    const middle = from + split(to - from);
    return first <= middle
      ? [...(await this.consistency(first, middle, from, isWhole)), await this.root(middle, to)]
      : [...(await this.consistency(first, to, middle, false)), await this.root(from, middle)];
  }
}

/** The largest power of two smaller than `size`. */
function split(size: bigint): bigint {
  let k = 1n;
  while (2n * k < size) k *= 2n;
  return k;
}

export const leafHash = (entry: Uint8Array): Promise<Bytes> => H(Uint8Array.of(0), entry);
export const treeOf = (entries: readonly Bytes[]): Made =>
  new Made((from, to) => (to - from === 1n ? leafHash(entries[Number(from)]!) : undefined));

const opaque = (from: bigint, to: bigint): Promise<Bytes> => H(text(`${from} to ${to}`));
/** A tree too large to build, in which only the leaf `index` is known. */
export const around = (index: bigint): Made =>
  new Made((from, to) =>
    from <= index && index < to
      ? to - from === 1n
        ? leafHash(u64(index))
        : undefined
      : opaque(from, to),
  );
/** A tree of `second` leaves too large to build, split only where its first `first` leaves end. */
export const between = (first: bigint, second: bigint): Made =>
  new Made((from, to) => {
    const size = to - from;
    const isNode = (size & (size - 1n)) === 0n || to === second;
    return (from < first && first < to) || !isNode ? undefined : opaque(from, to);
  });

export const headText = (
  origin: string,
  size: bigint,
  root: Bytes,
  time: bigint,
  recalls?: Bytes,
): string =>
  `${origin}\n${size}\n${toBase64(root)}\ntime ${time}\n` +
  (recalls === undefined ? "" : `recalls ${toBase64(recalls)}\n`);

/** The note of a text and its lines. */
export async function signed(message: string, ...signers: Pick<Signer, "line">[]): Promise<string> {
  const lines = [];
  for (const signer of signers) lines.push(await signer.line(message));
  return `${message}\n${lines.join("")}`;
}

/** An introduction's note. */
export const introduction = (
  key: Signer,
  from: bigint,
  signers: readonly Signer[],
  origin = ENGINE,
): Promise<string> =>
  signed(`mendari.log-key/1\n${origin}\nfrom ${from}\n${key.text}\ntime 1\n`, ...signers);

export const bridge = (kind: LogKind, origin: string): Bytes =>
  encodeLeaf(kind, { type: "bridge", origin, seq: 0n, time: "", headHash: NO_HASH });

export interface Event {
  readonly org: string;
  readonly subject: string;
  readonly kind: string;
  readonly payload: string;
}

/** The entry of a log's first event, and the event's hash. */
export async function firstEvent(
  log: LogKind,
  { payload, ...event }: Event,
): Promise<{ entry: Bytes; hash: string }> {
  const fields = { ...event, prevHash: NO_HASH, time: "2026-12-01T08:00:00.000+00:00" };
  const hash = await eventHash(fields, payload);
  const entry = encodeLeaf(log, {
    ...fields,
    type: "event",
    seq: 1n,
    orgPrev: 0n,
    eventHash: hash,
    nonce: new Uint8Array(16),
  });
  return { entry, hash };
}

/** A recalled list's hash, over its items' texts as they are. */
export const recallsHash = (items: readonly { version: string; event_hash: string }[]) =>
  H(
    framed(text("mendari.recalls/1")),
    u32(items.length),
    concat(...items.map((item) => framed(text(`${item.version} ${item.event_hash}`)))),
  );
