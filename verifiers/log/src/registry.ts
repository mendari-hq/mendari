// SPDX-License-Identifier: Apache-2.0
// Section 10.6: a registry's recalled list, and a pull of one version.
import { type Bytes, copyOf, equal, fromHex, H, ofLength, toHex } from "./bytes.js";
import {
  type ClientState,
  copied,
  isSmallerThanKept,
  type Step,
  stepped,
  takeHead,
  takeLogKeys,
  trustOf,
} from "./client.js";
import {
  asArray,
  asObject,
  asString,
  asWhole,
  onlyMembers,
  parseJson,
  parseJsonText,
} from "./json.js";
import { verifyHead } from "./keys.js";
import { recallsHash, recallText, versionParts } from "./recalls.js";
import { checkReceipt, parseReceipt } from "./receipt.js";
import { Refused } from "./refused.js";

const MAX_RECALLS = 16 * 1_024 * 1_024;
const LEAST_AGE = 300_000n;
/** The greatest age a site may take of a head: it may only set a lower one. */
const MAX_HEAD_AGE = 21_600_000n;

interface Recalls {
  readonly origin: string;
  readonly size: bigint;
  /** Each version and its event's hash, in the order served. */
  readonly recalls: ReadonlyMap<string, string>;
}

function parseRecalls(bytes: Uint8Array): Recalls {
  if (bytes.length > MAX_RECALLS) throw new Refused("too_large");
  const document = asObject(parseJson(bytes));
  onlyMembers(document, "format", "origin", "size", "recalls");
  const { members } = document;
  if (asString(members.get("format")) !== "mendari.registry-recalls/1")
    throw new Refused("malformed");
  const origin = asString(members.get("origin"));
  const size = asWhole(members.get("size"), 1n);
  const recalls = new Map<string, string>();
  for (const item of asArray(members.get("recalls"))) {
    const recall = asObject(item);
    onlyMembers(recall, "version", "index", "event_hash");
    const version = asString(recall.members.get("version"));
    if (versionParts(version) === undefined || recalls.has(version)) throw new Refused("malformed");
    asWhole(recall.members.get("index"));
    const hash = ofLength(fromHex(asString(recall.members.get("event_hash"))), 32);
    recalls.set(version, toHex(hash));
  }
  return { origin, size, recalls };
}

export interface Pull {
  readonly version: string;
  /** The newest head the registry offers, and the proof between it and the one kept. */
  readonly note: Uint8Array;
  readonly proof: readonly Bytes[];
  /** The registry's keys, where it served them with the head. */
  readonly logKeys?: Uint8Array;
  readonly recalls: Uint8Array;
  readonly receipt: Uint8Array;
  readonly archive: Bytes;
  /** The agent digest the client computed from the archive. */
  readonly digest: string;
  readonly clock: bigint;
  /** How old the head may be, in ms: 6 hours at most, 5 minutes at least. */
  readonly maxAge?: bigint;
}

/** A pull, allowed where the step has no code. The state it returns holds the head once step 3
 * took it, whether or not a later step refuses the version. */
export async function verifyPull(state: ClientState, pull: Pull): Promise<Step> {
  const wanted = versionParts(pull.version);
  const maxAge = pull.maxAge ?? MAX_HEAD_AGE;
  if (state.entry.kind !== "registry") throw new RangeError("a log that is no registry's");
  if (wanted === undefined) throw new RangeError("no <namespace>/<name>@<version> to pull");
  if (maxAge < LEAST_AGE || maxAge > MAX_HEAD_AGE)
    throw new RangeError("a maximum age out of range");
  return stepped(state, async (held) => {
    const { clock } = pull;
    const [note, proof] = [copyOf(pull.note), copied(pull.proof)];
    if (pull.logKeys !== undefined) await takeLogKeys(held, pull.logKeys);
    const head = await verifyHead(note, trustOf(held.state), clock);
    if (clock - head.time > maxAge) throw new Refused("stale", head.size);

    await takeHead(held, { note, head }, { clock, proof });
    // Each time, where `engineStep` reports it once: and what was reported here is reported there.
    if (isSmallerThanKept(head, held.state)) {
      held.state = { ...held.state, isRollbackReported: true };
      throw new Refused("rolled_back", head.size);
    }

    const list = parseRecalls(pull.recalls);
    if (list.size !== head.size || list.origin !== head.origin)
      throw new Refused("recalls", head.size);
    const listed = await recallsHash(
      Array.from(list.recalls, ([held, by]) => recallText(held, by)),
    );
    if (head.recalls === undefined || !equal(listed, head.recalls))
      throw new Refused("recalls", head.size);
    if (list.recalls.has(pull.version)) throw new Refused("recalled");

    const receipt = parseReceipt(pull.receipt);
    if (receipt.payload === undefined) throw new Refused("malformed");
    if (!equal(new TextEncoder().encode(receipt.head), note))
      throw new Refused("inclusion", receipt.index);
    const { leaf, index } = await checkReceipt(receipt, trustOf(held.state));

    const { members } = asObject(parseJsonText(receipt.payload));
    const says = (name: string, value: string): boolean => {
      const member = members.get(name);
      return member?.type === "string" && member.value === value;
    };
    const isPublished =
      leaf.kind === "agent.published" &&
      leaf.subject === pull.version &&
      says("agent", wanted.agent) &&
      says("version", wanted.version) &&
      says("archive_sha256", toHex(await H(pull.archive))) &&
      says("digest", pull.digest);
    if (!isPublished) throw new Refused("artifact", index);
  });
}
