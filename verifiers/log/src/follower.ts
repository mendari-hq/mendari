// SPDX-License-Identifier: Apache-2.0
// What one client keeps of a log between two runs (section 10.3's state), as a JSON document, and how
// long each head it accepted waited for an export that covers it. Nothing here opens a file.
import { type Bytes, fromBase64Url, fromUtf8, ofLength, toBase64Url } from "./bytes.js";
import {
  type ClientState,
  engineStep,
  type Evidence,
  exportStep,
  type KeptHead,
  newClient,
  type ServedHead,
  type Step,
} from "./client.js";
import {
  asArray,
  asBase64,
  asObject,
  asString,
  asWhole,
  canonical,
  type Json,
  type JsonObject,
  onlyMembers,
  parseJson,
} from "./json.js";
import {
  type Head,
  type Introduction,
  MAX_INTRODUCTIONS,
  type TrustEntry,
  verifyHead,
  verifyLogKeys,
} from "./keys.js";
import { MAX_NOTE } from "./note.js";
import { Refused } from "./refused.js";
import { MAX_CONSISTENCY } from "./tree.js";

const FORMAT = "mendari.log-follower/1";
/** A state's own cap: two lists of introductions past their trust entry are most of the longest. */
export const MAX_STATE = 32 * 1_024 * 1_024;
const MAX_UNCOVERED = 10_000;
const MAX_COVERED = 1_000;

/** How long, by the client's own clock, from when it accepted a head to the export check that found
 * the head covered. */
export interface Covered {
  readonly size: bigint;
  readonly ms: bigint;
}

export interface Follower {
  readonly client: ClientState;
  /** The last `MAX_COVERED` heads an export was found to cover, in the order they were. */
  readonly covered: readonly Covered[];
  /** The longest of all there ever were, those no longer in `covered` among them. */
  readonly longest: Covered | null;
  /** Heads dropped, past `MAX_UNCOVERED`, before any export covered them: how long each waited is
   * not known. */
  readonly unmeasured: bigint;
}

export interface Followed {
  readonly follower: Follower;
  readonly refused?: Refused;
}

export const newFollower = (entry: TrustEntry): Follower => ({
  client: newClient(entry),
  covered: [],
  longest: null,
  unmeasured: 0n,
});

const longer = (a: Covered | null, b: Covered): Covered => (a !== null && a.ms >= b.ms ? a : b);

/** A clock set back gives no time below zero. */
const waited = (received: bigint, clock: bigint): bigint =>
  clock > received ? clock - received : 0n;

function measured(before: Follower, { state, code, at }: Step, clock: bigint): Followed {
  const waiting = new Set(state.uncovered);
  const covered = before.client.uncovered
    .filter((head) => !waiting.has(head))
    .map(({ size, received }) => ({ size, ms: waited(received, clock) }));
  // The first entry goes stale as before, and the last is the one every later export is held to.
  const past = Math.max(state.uncovered.length - MAX_UNCOVERED, 0);
  const uncovered = past === 0 ? state.uncovered : state.uncovered.toSpliced(-1 - past, past);
  const follower = {
    client: { ...state, uncovered },
    covered: [...before.covered, ...covered].slice(-MAX_COVERED),
    longest: covered.reduce(longer, before.longest),
    unmeasured: before.unmeasured + BigInt(past),
  };
  return code === undefined ? { follower } : { follower, refused: new Refused(code, at) };
}

/** The newest head the engine serves (steps 1 to 6). */
export const followHead = async (follower: Follower, served: ServedHead): Promise<Followed> =>
  measured(follower, await engineStep(follower.client, { ...served, newest: true }), served.clock);

/** The newest exported head (steps 7 to 10). */
export const followExport = async (
  follower: Follower,
  exported: ServedHead & { readonly logKeys: Uint8Array },
): Promise<Followed> =>
  measured(follower, await exportStep(follower.client, exported), exported.clock);

/** The head that has waited longest, of those no export covers yet. */
export const openGap = ({ client }: Follower, clock: bigint): Covered | null =>
  client.uncovered
    .map(({ size, received }) => ({ size, ms: waited(received, clock) }))
    .reduce<Covered | null>(longer, null);

// The document. Each note is in base64url, so that nothing of one is read by mistake for the state's.

const str = (value: string): Json => ({ type: "string", value });
const num = (value: bigint): Json => ({ type: "number", lexeme: `${value}` });
const flag = (value: boolean): Json => ({ type: "boolean", value });
const arr = (items: readonly Json[]): Json => ({ type: "array", items });
const obj = (members: Readonly<Record<string, Json>>): Json => ({
  type: "object",
  members: new Map(Object.entries(members)),
});
const NULL: Json = { type: "null" };

const bytesShown = (bytes: Uint8Array): Json => str(toBase64Url(bytes));
const textShown = (text: string): Json => bytesShown(new TextEncoder().encode(text));
const coveredShown = ({ size, ms }: Covered): Json => obj({ size: num(size), ms: num(ms) });

const entryShown = ({ origin, kind, from, keys }: TrustEntry): Json =>
  obj({
    origin: str(origin),
    kind: str(kind),
    from: num(from),
    keys: arr(keys.map(({ text }) => text).sort().map(str)), // an entry's keys have no order
  });

function forkShown(fork: Evidence | null): Json {
  if (fork === null) return NULL;
  if (fork.of === "introductions")
    return obj({ lists: arr(fork.lists.map((list) => arr(list.map(textShown)))) });
  return obj({
    notes: arr(fork.notes.map(bytesShown)),
    proof: arr(fork.proof.map(bytesShown)),
    introductions: arr(fork.introductions.map(textShown)),
  });
}

export function writeFollower({ client, covered, longest, unmeasured }: Follower): Bytes {
  const { entry, kept, introductions, uncovered, fork, isRollbackReported } = client;
  const document = obj({
    format: str(FORMAT),
    entry: entryShown(entry),
    kept: kept === null ? NULL : bytesShown(kept.note),
    introductions: arr(introductions.map(({ note }) => textShown(note))),
    uncovered: arr(
      uncovered.map(({ size, received }) => obj({ size: num(size), received: num(received) })),
    ),
    fork: forkShown(fork),
    rollback_reported: flag(isRollbackReported),
    covered: arr(covered.map(coveredShown)),
    longest: longest === null ? NULL : coveredShown(longest),
    unmeasured: num(unmeasured),
  });
  return new TextEncoder().encode(`${canonical(document)}\n`);
}

function needed(condition: boolean): void {
  if (!condition) throw new Refused("malformed");
}

function members(value: Json | undefined, ...named: readonly string[]): JsonObject["members"] {
  const object = asObject(value);
  onlyMembers(object, ...named);
  return object.members;
}

function listOf<T>(value: Json | undefined, most: number, read: (item: Json) => T): T[] {
  const items = asArray(value);
  needed(items.length <= most);
  return items.map(read);
}

const orNull = <T>(value: Json | undefined, read: (value: Json | undefined) => T): T | null =>
  value?.type === "null" ? null : read(value);

function noteOf(value: Json | undefined): Bytes {
  const note = fromBase64Url(asString(value));
  needed(note.length <= MAX_NOTE);
  return note;
}
const textOf = (value: Json | undefined): string => fromUtf8(noteOf(value));
const textsOf = (value: Json | undefined): string[] => listOf(value, MAX_INTRODUCTIONS, textOf);

function coveredOf(value: Json | undefined): Covered {
  const held = members(value, "size", "ms");
  return { size: asWhole(held.get("size"), 1n), ms: asWhole(held.get("ms")) };
}

function pairOf<T>(items: readonly T[]): readonly [T, T] {
  const [first, second, ...more] = items;
  if (first === undefined || second === undefined || more.length > 0)
    throw new Refused("malformed");
  return [first, second];
}

function forkOf(value: Json | undefined): Evidence {
  if (asObject(value).members.has("lists")) {
    const lists = listOf(members(value, "lists").get("lists"), 2, textsOf);
    return { of: "introductions", lists: pairOf(lists) };
  }
  const held = members(value, "notes", "proof", "introductions");
  return {
    of: "heads",
    notes: pairOf(listOf(held.get("notes"), 2, noteOf)),
    proof: listOf(held.get("proof"), MAX_CONSISTENCY, (hash) =>
      ofLength(fromBase64Url(asString(hash)), 32),
    ),
    introductions: textsOf(held.get("introductions")),
  };
}

/** The introductions kept, each verified again from the trust entry on. */
function introductionsOf(
  notes: readonly string[],
  entry: TrustEntry,
): Promise<readonly Introduction[]> {
  const { origin, kind, from, keys } = entry;
  const root = canonical(obj({ from: num(from), keys: arr(keys.map(({ text }) => str(text))) }));
  // As short as a list is written: never past the cap of the one they were taken from.
  const listed =
    `{"format":"mendari.log-keys/1","origin":${JSON.stringify(origin)},"kind":"${kind}",` +
    `"root":${root},"introductions":${JSON.stringify(notes)}}`;
  return verifyLogKeys(new TextEncoder().encode(listed), entry);
}

/** The head kept, verified again. It may have been accepted before the last introductions were. */
async function keptOf(
  note: Bytes,
  entry: TrustEntry,
  introductions: readonly Introduction[],
): Promise<KeptHead> {
  for (let held = introductions.length; ; held -= 1) {
    try {
      const head: Head = await verifyHead(note, {
        entry,
        introductions: introductions.slice(0, held),
      });
      return { note, head };
    } catch (error) {
      if (!(error instanceof Refused) || held === 0) throw error;
    }
  }
}

async function followerOf(held: JsonObject["members"], entry: TrustEntry): Promise<Follower> {
  const introductions = await introductionsOf(textsOf(held.get("introductions")), entry);
  const note = orNull(held.get("kept"), noteOf);
  const kept = note === null ? null : await keptOf(note, entry, introductions);
  const uncovered = listOf(held.get("uncovered"), MAX_UNCOVERED, (item) => {
    const waiting = members(item, "size", "received");
    return {
      size: asWhole(waiting.get("size"), 1n),
      received: asWhole(waiting.get("received")),
    };
  });
  uncovered.forEach(({ size }, i) => {
    needed(size > (uncovered[i - 1]?.size ?? 0n) && size <= (kept?.head.size ?? 0n));
  });
  const covered = listOf(held.get("covered"), MAX_COVERED, coveredOf);
  const longest = orNull(held.get("longest"), coveredOf);
  needed((longest === null) === (covered.length === 0));
  needed(covered.every(({ ms }) => ms <= (longest?.ms ?? 0n)));
  const reported = held.get("rollback_reported");
  if (reported?.type !== "boolean") throw new Refused("malformed");
  const client = {
    ...newClient(entry),
    kept,
    introductions,
    uncovered,
    fork: orNull(held.get("fork"), forkOf),
    isRollbackReported: reported.value,
  };
  return { client, covered, longest, unmeasured: asWhole(held.get("unmeasured")) };
}

/** A state as `writeFollower` wrote it. One that is not in its form, or that was kept under another
 * trust entry, is a `RangeError`: the caller's file says nothing of the log. */
export async function readFollower(bytes: Uint8Array, entry: TrustEntry): Promise<Follower> {
  let held;
  try {
    needed(bytes.length <= MAX_STATE);
    held = members(
      parseJson(bytes),
      ...["format", "entry", "kept", "introductions", "uncovered", "fork"],
      ...["rollback_reported", "covered", "longest", "unmeasured"],
    );
    needed(asString(held.get("format")) === FORMAT);
    if (canonical(asObject(held.get("entry"))) === canonical(entryShown(entry)))
      return await followerOf(held, entry);
  } catch (error) {
    if (error instanceof Refused) throw new RangeError("the state is not in its form");
    throw error;
  }
  throw new RangeError("the state was kept under another trust entry");
}

/** A consistency proof as the engine serves it, `{"proof": [<base64>, ...]}`. One in any other form
 * proves nothing, as an empty one does, and the step it is given to says so. */
export function servedProof(bytes: Uint8Array): readonly Bytes[] {
  try {
    return asArray(asObject(parseJson(bytes)).members.get("proof")).map(asBase64);
  } catch (error) {
    if (error instanceof Refused) return [];
    throw error;
  }
}
