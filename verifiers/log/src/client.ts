// SPDX-License-Identifier: Apache-2.0
// Section 10.3: what a client keeps of a log, and how each head it is served or finds in the export
// changes it. A step returns the next state and changes nothing it was given. Where a step throws
// `Unsupported` there is no next state: the client's is as it was.
import { type Bytes, copyOf } from "./bytes.js";
import {
  checkNotAhead,
  type Head,
  type Introduction,
  isOneTree,
  type Trust,
  type TrustEntry,
  verifyHead,
  verifyLogKeys,
} from "./keys.js";
import { type CheckedReceipt, type GivenAnswer, verifyReceipt } from "./receipt.js";
import { type Code, Refused } from "./refused.js";
import { consistency } from "./tree.js";

const DEFAULT_EXPORT_INTERVAL = 3_600_000n;

export interface KeptHead {
  readonly note: Uint8Array;
  readonly head: Head;
}

/** What shows two histories to anyone who holds the trust entry, the client's own side first. With
 * two heads: the proof, empty where they are of one size, and the notes of `I`. */
export type Evidence =
  | {
      readonly of: "heads";
      readonly notes: readonly [Uint8Array, Uint8Array];
      readonly proof: readonly Bytes[];
      readonly introductions: readonly string[];
    }
  | {
      readonly of: "introductions";
      readonly lists: readonly [readonly string[], readonly string[]];
    };

export interface ClientState {
  readonly entry: TrustEntry;
  /** `T`: how long an accepted head may go without an exported one that covers it. */
  readonly exportInterval: bigint;
  /** `K` */
  readonly kept: KeptHead | null;
  /** `I` */
  readonly introductions: readonly Introduction[];
  /** `U` */
  readonly uncovered: readonly { readonly size: bigint; readonly received: bigint }[];
  readonly fork: Evidence | null;
  /** `rolled_back` was reported since `kept` last grew. */
  readonly isRollbackReported: boolean;
}

/** The state a step changes as it goes. */
interface Held {
  state: ClientState;
}

export interface Step {
  readonly state: ClientState;
  readonly code?: Code;
  readonly at?: bigint;
}

export interface ServedHead {
  readonly note: Uint8Array;
  readonly clock: bigint;
  /** The consistency proof between this head and the one kept, the smaller first. */
  readonly proof: readonly Bytes[];
  readonly logKeys?: Uint8Array;
}

export const newClient = (
  entry: TrustEntry,
  exportInterval = DEFAULT_EXPORT_INTERVAL,
): ClientState => ({
  entry,
  exportInterval,
  kept: null,
  introductions: [],
  uncovered: [],
  fork: null,
  isRollbackReported: false,
});

/** A proof of this module's own. A step takes its copies before its first `await`: what it checks is
 * then what it keeps, whatever the caller does with its buffers meanwhile or after. */
export const copied = (proof: readonly Uint8Array[]): readonly Bytes[] => proof.map(copyOf);

export const trustOf = ({ entry, introductions }: ClientState): Trust => ({ entry, introductions });

/** Runs the steps of `walk`, each of which may change the state before one refuses. */
export async function stepped(
  state: ClientState,
  walk: (held: Held) => Promise<void>,
): Promise<Step> {
  // A fork stands until a person clears it: everything after it is refused, unread.
  if (state.fork !== null) return { state, code: "fork" };
  const held = { state };
  try {
    await walk(held);
    return { state: held.state };
  } catch (error) {
    if (!(error instanceof Refused)) throw error;
    const { code, at } = error;
    return at === undefined ? { state: held.state, code } : { state: held.state, code, at };
  }
}

/** "Introductions": takes a list, whole, and keeps what it has past the ones held. */
export async function takeLogKeys(held: Held, logKeys: Uint8Array): Promise<void> {
  const { state } = held;
  const listed = await verifyLogKeys(logKeys, state.entry);
  const served = listed.filter(({ from }) => from > state.entry.from);
  const kept = state.introductions;
  const isOneHistory = served
    .slice(0, kept.length)
    .every((introduction, i) => introduction.signed.text === kept[i]?.signed.text);
  if (!isOneHistory) {
    const lists = [kept.map(({ note }) => note), served.map(({ note }) => note)] as const;
    held.state = { ...state, fork: { of: "introductions", lists } };
    throw new Refused("fork");
  }
  held.state = { ...state, introductions: [...kept, ...served.slice(kept.length)] };
}

/** "Comparing two heads". On a fork, the evidence is kept. */
async function compare(
  held: Held,
  kept: KeptHead,
  other: KeptHead,
  proof: readonly Bytes[],
): Promise<void> {
  const [a, b] = [kept.head, other.head];
  const isOneSize = a.size === b.size;
  let shows: "consistent" | "fork" | "neither";
  if (isOneSize) {
    shows = isOneTree(a, b) ? "consistent" : "fork";
  } else {
    const [smaller, larger] = a.size < b.size ? [a, b] : [b, a];
    try {
      shows = await consistency({
        first: smaller.size,
        second: larger.size,
        proof,
        firstRoot: smaller.root,
        secondRoot: larger.root,
      });
    } catch (error) {
      if (error instanceof Refused) throw new Refused(error.code, b.size);
      throw error;
    }
  }
  if (shows === "fork") {
    const fork: Evidence = {
      of: "heads",
      notes: [kept.note, other.note],
      proof: isOneSize ? [] : proof,
      introductions: held.state.introductions.map(({ note }) => note),
    };
    held.state = { ...held.state, fork };
    throw new Refused("fork", b.size);
  }
  if (shows === "neither") throw new Refused("consistency", b.size);
}

/** Steps 3 to 6: a head that was verified and is not ahead of the clock. A smaller one changes
 * nothing, and whoever asked for the newest reports it. */
export async function takeHead(
  held: Held,
  next: KeptHead,
  { clock, proof }: { readonly clock: bigint; readonly proof: readonly Bytes[] },
): Promise<void> {
  const { kept, uncovered } = held.state;
  const { head } = next;
  if (kept !== null) {
    await compare(held, kept, next, proof);
    if (head.size < kept.head.size) return;
    if (head.size === kept.head.size) {
      if (head.time > kept.head.time) held.state = { ...held.state, kept: next };
      return;
    }
    if (head.time < kept.head.time) throw new Refused("time", head.size);
  }
  held.state = {
    ...held.state,
    kept: next,
    uncovered: [...uncovered, { size: head.size, received: clock }],
    isRollbackReported: false,
  };
}

export const isSmallerThanKept = (head: Head, { kept }: ClientState): boolean =>
  kept !== null && head.size < kept.head.size;

/** Steps 1 to 6: a head the engine served. `newest`: it is the newest the server offers. */
export const engineStep = (
  state: ClientState,
  served: ServedHead & { readonly newest: boolean },
): Promise<Step> =>
  stepped(state, async (held) => {
    const { clock, newest, logKeys } = served;
    const [note, proof] = [copyOf(served.note), copied(served.proof)];
    if (logKeys !== undefined) await takeLogKeys(held, logKeys);
    const head = await verifyHead(note, trustOf(held.state), clock);
    await takeHead(held, { note, head }, { clock, proof });
    if (newest && isSmallerThanKept(head, held.state) && !held.state.isRollbackReported) {
      held.state = { ...held.state, isRollbackReported: true };
      throw new Refused("rolled_back", head.size);
    }
  });

/** Steps 7 to 10: the newest exported head and the keys beside it, read from the export itself. */
export const exportStep = (
  state: ClientState,
  exported: ServedHead & { readonly logKeys: Uint8Array },
): Promise<Step> =>
  stepped(state, async (held) => {
    const { clock, logKeys } = exported;
    const [note, proof] = [copyOf(exported.note), copied(exported.proof)];
    await takeLogKeys(held, logKeys);
    const head = await verifyHead(note, trustOf(held.state), clock);
    const { kept } = held.state;
    let unproved: Refused | undefined;
    if (kept !== null) {
      try {
        await compare(held, kept, { note, head }, proof);
      } catch (error) {
        if (!(error instanceof Refused) || error.code === "fork") throw error;
        unproved = error;
      }
    }
    if (unproved === undefined) {
      const uncovered = held.state.uncovered.filter(({ size }) => size > head.size);
      held.state = { ...held.state, uncovered };
    }
    const { uncovered, exportInterval } = held.state;
    const stale = uncovered.find(({ received }) => clock - received > exportInterval);
    if (stale !== undefined) throw new Refused("stale_export", stale.size);
    if (unproved !== undefined) throw unproved;
  });

/** "A receipt": section 10.2 whole, with the keys the engine served and the head kept as any. */
export async function receiptStep(
  state: ClientState,
  given: Omit<ServedHead, "note"> & {
    readonly receipt: Uint8Array;
    readonly pending?: Uint8Array;
    readonly answer?: GivenAnswer;
  },
): Promise<Step & { readonly checked?: CheckedReceipt }> {
  let checked: CheckedReceipt | undefined;
  const step = await stepped(state, async (held) => {
    const { clock, logKeys } = given;
    const [bytes, proof] = [copyOf(given.receipt), copied(given.proof)];
    if (logKeys !== undefined) await takeLogKeys(held, logKeys);
    const receipt = await verifyReceipt(bytes, trustOf(held.state), given);
    const { note, head } = receipt;
    checkNotAhead(head, clock);
    await takeHead(held, { note, head }, { clock, proof });
    checked = receipt;
  });
  return checked === undefined ? step : { ...step, checked };
}
