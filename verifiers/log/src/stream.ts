// SPDX-License-Identifier: Apache-2.0
// Section 10.5: an organization's events, or a registry namespace's, with none missing between the
// first leaf served and the last.
import type { Bytes } from "./bytes.js";
import { type Head, type Trust, verifyHead } from "./keys.js";
import { decodeLeaf, eventHash, type EventLeaf, streamKey } from "./leaf.js";
import { placed, Refused } from "./refused.js";
import { leafHash, verifyInclusion } from "./tree.js";

export interface ServedLeaf {
  readonly index: bigint;
  readonly entry: Bytes;
  readonly payload: string;
  readonly proof: readonly Bytes[];
}

export interface ServedStream {
  readonly org: string;
  readonly note: Uint8Array;
  /** The index of the first leaf asked for, or `null`: from the stream's start. */
  readonly asked: bigint | null;
  readonly leaves: readonly ServedLeaf[];
}

/** Step 5. Going through the leaves as served finds what the walk back from the last one does:
 * each names the one before it, and the first is where the walk ends. */
function checkWalk(
  leaves: readonly (ServedLeaf & { readonly leaf: EventLeaf })[],
  asked: bigint | null,
): void {
  for (const [i, { index, leaf }] of leaves.entries()) {
    const before = leaves[i - 1];
    if (leaf.orgPrev >= index || (before !== undefined && leaf.orgPrev !== before.index)) {
      throw new Refused("org_walk", index);
    }
  }
  const first = leaves[0];
  if (first === undefined) {
    if (asked !== null) throw new Refused("org_walk");
    return;
  }
  const isBefore = asked !== null && first.index < asked;
  if (isBefore || (first.leaf.orgPrev !== 0n && first.index !== asked)) {
    throw new Refused("org_walk", first.index);
  }
}

/** Each step goes over every leaf before the next one starts. */
export async function verifyStream(
  trust: Trust,
  served: ServedStream,
): Promise<{ readonly head: Head; readonly leaves: bigint }> {
  const { kind } = trust.entry;
  const { org } = served;
  const head = await verifyHead(served.note, trust);
  for (const { index, entry, proof } of served.leaves) {
    await placed(index, async () =>
      verifyInclusion({
        index,
        size: head.size,
        leafHash: await leafHash(entry),
        proof,
        root: head.root,
      }),
    );
  }
  const leaves: (ServedLeaf & { leaf: EventLeaf })[] = [];
  for (const held of served.leaves) {
    const leaf = await placed(held.index, () => decodeLeaf(kind, held.entry));
    if (leaf.type !== "event") throw new Refused("leaf", held.index);
    leaves.push({ ...held, leaf });
  }
  for (const { index, leaf, payload } of leaves) {
    const hash = await placed(index, () => eventHash(leaf, payload));
    if (hash !== leaf.eventHash) throw new Refused("event_hash", index);
  }
  for (const { index, leaf, payload } of leaves) {
    const key = await placed(index, () => streamKey(kind, payload, leaf.subject));
    if (leaf.org !== org || key !== org) throw new Refused("org_walk", index);
  }
  checkWalk(leaves, served.asked);
  return { head, leaves: BigInt(leaves.length) };
}
