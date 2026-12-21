// SPDX-License-Identifier: Apache-2.0
// Section 7.4: trust entries, introductions, `mendari.log-keys/1` and a registry's root
// introduction; section 10.1, a head.
import {
  type Bytes,
  concat,
  copyOf,
  equal,
  framed,
  fromBase64,
  H,
  ofLength,
  text,
  u32,
  u64,
  whole,
} from "./bytes.js";
import { asArray, asObject, asString, asWhole, onlyMembers, parseJson } from "./json.js";
import type { LogKind } from "./leaf.js";
import {
  after,
  checkSignatures,
  ed25519Key,
  parseNote,
  parseOrigin,
  parseVerifierKey,
  type SignedNote,
  textLines,
  type VerifierKey,
} from "./note.js";
import { placed, Refused } from "./refused.js";

export const MAX_LOG_KEYS = 4 * 1_024 * 1_024;
const MAX_KEYS = 2;
export const MAX_INTRODUCTIONS = 256;
const MAX_AHEAD = 600_000n;

export interface TrustEntry {
  readonly origin: string;
  readonly kind: LogKind;
  readonly from: bigint;
  readonly keys: readonly VerifierKey[];
}

export interface Introduction {
  readonly origin: string;
  readonly from: bigint;
  /** The hash of the entry it was made against. */
  readonly entryHash: Bytes;
  readonly key: VerifierKey;
  /** The note as it was listed, and its parts. */
  readonly note: string;
  readonly signed: SignedNote;
}

/** What a verifier holds for a log: its entry, and the introductions it accepted, in their order. */
export interface Trust {
  readonly entry: TrustEntry;
  readonly introductions: readonly Introduction[];
}

export interface Head {
  readonly origin: string;
  readonly size: bigint;
  readonly root: Bytes;
  readonly time: bigint;
  readonly recalls?: Bytes;
}

function logKind(value: string): LogKind {
  if (value !== "engine" && value !== "registry") throw new Refused("malformed");
  return value;
}

async function entryKeys(
  written: readonly (() => string)[],
  origin: string,
): Promise<VerifierKey[]> {
  if (written.length > MAX_KEYS) throw new Refused("too_large");
  if (written.length === 0) throw new Refused("malformed");
  const keys: VerifierKey[] = [];
  for (const read of written) {
    const key = await parseVerifierKey(read(), origin);
    if (keys.some((held) => held.algorithm === key.algorithm)) throw new Refused("malformed");
    keys.push(key);
  }
  return keys;
}

/** Runs `read` on what a caller configured: its mistake is no failure of the log, and has no code. */
async function configured(read: () => Promise<TrustEntry>): Promise<TrustEntry> {
  try {
    return await read();
  } catch (error) {
    if (error instanceof Refused) throw new RangeError("a trust entry that is not in its form");
    throw error;
  }
}

async function entryOf(given: {
  readonly origin: string;
  readonly kind: string;
  readonly from: bigint;
  readonly keys: readonly string[];
}): Promise<TrustEntry> {
  const origin = parseOrigin(given.origin);
  const kind = logKind(given.kind);
  const from = whole(`${given.from}`, 1n);
  return {
    origin,
    kind,
    from,
    keys: await entryKeys(
      given.keys.map((key) => () => key),
      origin,
    ),
  };
}

/** A trust entry from its parts. Throws a `RangeError` where one is not in its form. */
export const trustEntry = (given: Parameters<typeof entryOf>[0]): Promise<TrustEntry> =>
  configured(() => entryOf(given));

/** A trust entry written as JSON: `{"origin", "kind", "from", "keys"}`, as the vectors write it.
 * Throws a `RangeError` where it is not in its form. */
export const parseTrustEntry = (bytes: Uint8Array): Promise<TrustEntry> =>
  configured(async () => {
    const document = asObject(parseJson(bytes));
    onlyMembers(document, "origin", "kind", "from", "keys");
    const { members } = document;
    return entryOf({
      origin: asString(members.get("origin")),
      kind: asString(members.get("kind")),
      from: asWhole(members.get("from")),
      keys: asArray(members.get("keys")).map(asString),
    });
  });

/** The entry hash of section 7.4, which an introduction names the entry before it by: Ed25519's key
 * first, whatever order the entry lists them in. */
function hashOf({ origin, kind, from, keys }: TrustEntry): Promise<Bytes> {
  const ordered = (["ed25519", "mldsa65"] as const).flatMap((algorithm) =>
    keys.filter((key) => key.algorithm === algorithm),
  );
  return H(
    framed(text("mendari.log-entry/1")),
    framed(text(origin)),
    framed(text(kind)),
    u64(from),
    u32(ordered.length),
    concat(...ordered.map((key) => framed(text(key.text)))),
  );
}

async function parseIntroduction(note: string): Promise<Introduction> {
  const signed = parseNote(new TextEncoder().encode(note)); // a JSON string, so it has UTF-8 bytes
  const lines = textLines(signed, 6);
  if (lines[0] !== "mendari.log-key/1") throw new Refused("malformed");
  const origin = parseOrigin(lines[1]);
  const from = whole(after("from", lines[2]), 1n);
  const entryHash = ofLength(fromBase64(after("after", lines[3])), 32);
  const key = await parseVerifierKey(lines[4], origin);
  whole(after("time", lines[5]));
  return { origin, from, entryHash, key, note, signed };
}

/** The entry an introduction makes of the one before it. */
function introduced(entry: TrustEntry, { from, key }: Introduction): TrustEntry {
  const at = entry.keys.findIndex((held) => held.algorithm === key.algorithm);
  const keys = at < 0 ? [...entry.keys, key] : entry.keys.with(at, key);
  return { ...entry, from, keys };
}

/** The entry in force at `size`. A size before the entry held is `missing_signature`, at that size:
 * no key is held for that part of the log. */
export function entryInForce({ entry, introductions }: Trust, size: bigint): TrustEntry {
  if (size < entry.from) throw new Refused("missing_signature", size);
  return introductions
    .filter(({ from }) => from > entry.from && from <= size)
    .reduce(introduced, entry);
}

function sameKeys(a: TrustEntry, b: TrustEntry): boolean {
  return (
    a.keys.length === b.keys.length &&
    a.keys.every((key) => b.keys.some((held) => held.text === key.text))
  );
}

interface LogKeys {
  readonly root: TrustEntry;
  readonly introductions: readonly Introduction[];
}

/** `mendari.log-keys/1`, its members read in the order the format writes them. One it does not
 * name is refused once those beside it are read. */
async function parseLogKeys(bytes: Uint8Array): Promise<LogKeys> {
  if (bytes.length > MAX_LOG_KEYS) throw new Refused("too_large");
  const document = asObject(parseJson(bytes));
  const { members } = document;
  if (asString(members.get("format")) !== "mendari.log-keys/1") throw new Refused("malformed");
  const origin = parseOrigin(asString(members.get("origin")));
  const kind = logKind(asString(members.get("kind")));
  const root = asObject(members.get("root"));
  const from = asWhole(root.members.get("from"), 1n);
  const written = asArray(root.members.get("keys"));
  const keys = await entryKeys(
    written.map((key) => () => asString(key)),
    origin,
  );
  onlyMembers(root, "from", "keys");
  const notes = asArray(members.get("introductions"));
  if (notes.length > MAX_INTRODUCTIONS) throw new Refused("too_large");
  const introductions: Introduction[] = [];
  for (const note of notes) introductions.push(await parseIntroduction(asString(note)));
  onlyMembers(document, "format", "origin", "kind", "root", "introductions");
  return { root: { origin, kind, from, keys }, introductions };
}

/** Section 10.4, step 1: the document against a trust entry. Returns every introduction it lists,
 * each valid; `entryInForce` applies those past the entry. */
export async function verifyLogKeys(
  bytes: Uint8Array,
  entry: TrustEntry,
): Promise<readonly Introduction[]> {
  const { root, introductions } = await parseLogKeys(bytes);
  if (root.origin !== entry.origin || root.kind !== entry.kind) throw new Refused("origin");
  const isLater = entry.from > root.from;
  if (!isLater && (root.from !== entry.from || !sameKeys(root, entry))) throw new Refused("keys");
  let current = root;
  let isMade = !isLater;
  for (const introduction of introductions) {
    if (introduction.from <= current.from) throw new Refused("keys");
    if (introduction.origin !== current.origin) throw new Refused("origin");
    // It holds after one entry alone, so none can be left out of a list but at its end.
    if (!equal(introduction.entryHash, await hashOf(current))) throw new Refused("keys");
    await checkSignatures(introduction.signed, current.keys);
    await checkSignatures(introduction.signed, [introduction.key]);
    current = introduced(current, introduction);
    isMade ||= current.from === entry.from && sameKeys(current, entry);
  }
  if (!isMade) throw new Refused("keys");
  return introductions;
}

/** A registry pinned on first use: the root entry of its log, from the note its acceptance key
 * signed. */
export async function rootFromIntroduction(
  note: Uint8Array,
  acceptanceKey: Bytes,
): Promise<TrustEntry> {
  const acceptance = copyOf(acceptanceKey);
  const signed = parseNote(note);
  const lines = textLines(signed, 5);
  if (lines[0] !== "mendari.log-root/1") throw new Refused("malformed");
  const origin = parseOrigin(lines[1]);
  if (lines[2] !== "kind registry") throw new Refused("malformed");
  const key = await parseVerifierKey(lines[3], origin);
  whole(after("time", lines[4]));
  await checkSignatures(signed, [await ed25519Key(origin, acceptance)]);
  return { origin, kind: "registry", from: 1n, keys: [key] };
}

/** Section 7.1: a head's text, for a log of this kind. */
function parseHead(note: SignedNote, kind: LogKind): Head {
  const lines = textLines(note, kind === "registry" ? 5 : 4);
  const root = (line: string | undefined): Bytes => ofLength(fromBase64(line ?? ""), 32);
  const head = {
    origin: parseOrigin(lines[0]),
    size: whole(lines[1] ?? "", 1n),
    root: root(lines[2]),
    time: whole(after("time", lines[3])),
  };
  return kind === "registry" ? { ...head, recalls: root(after("recalls", lines[4])) } : head;
}

/** Two heads of one size say one tree: one root, and on a registry's log one list of recalls. */
export function isOneTree(
  a: Pick<Head, "root" | "recalls">,
  b: Pick<Head, "root" | "recalls">,
): boolean {
  const none = new Uint8Array();
  return equal(a.root, b.root) && equal(a.recalls ?? none, b.recalls ?? none);
}

/** Section 10.3, step 2. */
export function checkNotAhead(head: Head, clock: bigint): void {
  if (head.time > clock + MAX_AHEAD) throw new Refused("time", head.size);
}

/** Section 10.1: a head, against the entry in force at its size. With `clock`, 10.3's step 2 too. */
export async function verifyHead(note: Uint8Array, trust: Trust, clock?: bigint): Promise<Head> {
  const signed = parseNote(note);
  const head = parseHead(signed, trust.entry.kind);
  return placed(head.size, async () => {
    if (head.origin !== trust.entry.origin) throw new Refused("origin");
    await checkSignatures(signed, entryInForce(trust, head.size).keys);
    if (clock !== undefined) checkNotAhead(head, clock);
    return head;
  });
}
