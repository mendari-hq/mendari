// SPDX-License-Identifier: Apache-2.0
// Sections 9 and 10.2: receipts, whole and pending, and the answer a decision committed to.
import { type Bytes, framed, fromBase64Url, fromHex, H, ofLength, text, toHex } from "./bytes.js";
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
  parseJsonText,
} from "./json.js";
import { type Head, type Trust, verifyHead } from "./keys.js";
import { decodeLeaf, eventHash, type EventLeaf, streamKey } from "./leaf.js";
import { placed, Refused } from "./refused.js";
import { leafHash, verifyInclusion } from "./tree.js";

export const MAX_RECEIPT = 32 * 1_024;
const FORMAT = "mendari.log-receipt/1";
const SALT = 32;

/** The routes whose answers have a view (section 9.3). */
export const ROUTES = [
  "POST /api/agents/{namespace}/{name}/decide",
  "POST /api/agents/{namespace}/{name}/fhir/decide",
  "POST /api/smart/decide",
] as const;
export type Route = (typeof ROUTES)[number];

/** An object less some of its members, read and not written again. */
function without(object: JsonObject, ...names: readonly string[]): JsonObject {
  return {
    type: "object",
    members: new Map([...object.members].filter(([key]) => !names.includes(key))),
  };
}

/** `D` of section 9.3, its actions' release tokens left out, and `O`. */
function answerView(route: Route, body: Uint8Array): { decision: JsonObject; outputs: Json } {
  const answer = asObject(parseJson(body));
  const decision =
    route === ROUTES[0]
      ? without(answer, "outputs", "notice", "receipt", "replay")
      : asObject(answer.members.get("decision"));
  const members = new Map(decision.members);
  const actions = members.get("actions");
  if (actions?.type === "array") {
    const items = actions.items.map((item) =>
      item.type === "object" ? without(item, "release") : item,
    );
    members.set("actions", { type: "array", items });
  }
  const outputs = answer.members.get("outputs") ?? { type: "object", members: new Map() };
  return { decision: { type: "object", members }, outputs };
}

async function commitment(view: ReturnType<typeof answerView>, salt: Bytes): Promise<string> {
  const members = new Map<string, Json>([
    ["decision", view.decision],
    ["outputs", view.outputs],
  ]);
  const written = canonical({ type: "object", members });
  return toHex(
    await H(framed(text("mendari.answer/1")), framed(ofLength(salt, SALT)), framed(text(written))),
  );
}

/** Section 9.3: the commitment to an answer, from its bytes as received. */
export const answerSha256 = async (route: Route, body: Uint8Array, salt: Bytes): Promise<string> =>
  commitment(answerView(route, body), salt);

const saltOf = (value: Json | undefined): Bytes | undefined => {
  if (value === undefined) return undefined;
  const answer = asObject(value);
  onlyMembers(answer, "salt");
  return ofLength(fromBase64Url(asString(answer.members.get("salt"))), SALT);
};

function receiptObject(bytes: Uint8Array): JsonObject {
  if (bytes.length > MAX_RECEIPT) throw new Refused("too_large");
  const receipt = asObject(parseJson(bytes));
  if (asString(receipt.members.get("format")) !== FORMAT) throw new Refused("malformed");
  return receipt;
}

const isPending = ({ members }: JsonObject): boolean => {
  const status = members.get("status");
  return status?.type === "string" && status.value === "pending";
};

export interface Receipt {
  readonly origin: string;
  readonly index: bigint;
  readonly leaf: Bytes;
  readonly proof: readonly Bytes[];
  readonly head: string;
  readonly payload?: string;
  readonly salt?: Bytes;
}

/** Section 10.2, step 1. */
export function parseReceipt(bytes: Uint8Array): Receipt {
  const receipt = receiptObject(bytes);
  if (isPending(receipt)) throw new Refused("pending");
  onlyMembers(receipt, "format", "origin", "index", "leaf", "proof", "head", "event", "answer");
  const { members } = receipt;
  const salt = saltOf(members.get("answer"));
  let payload: string | undefined;
  if (members.has("event")) {
    const event = asObject(members.get("event"));
    onlyMembers(event, "payload");
    payload = asString(event.members.get("payload"));
  }
  return {
    origin: asString(members.get("origin")),
    index: asWhole(members.get("index")),
    leaf: asBase64(members.get("leaf")),
    proof: asArray(members.get("proof")).map((hash) => ofLength(asBase64(hash), 32)),
    head: asString(members.get("head")),
    ...(payload === undefined ? {} : { payload }),
    ...(salt === undefined ? {} : { salt }),
  };
}

/** Section 9.2: a pending receipt, with or without its `answer`. */
function parsePending(bytes: Uint8Array): {
  subject: string;
  eventHash: string;
  salt: Bytes | undefined;
} {
  const pending = receiptObject(bytes);
  if (!isPending(pending)) throw new Refused("malformed");
  onlyMembers(pending, "format", "status", "origin", "subject", "event_hash", "answer", "url");
  const { members } = pending;
  asString(members.get("origin"));
  asString(members.get("url"));
  return {
    subject: asString(members.get("subject")),
    eventHash: toHex(ofLength(fromHex(asString(members.get("event_hash"))), 32)),
    salt: saltOf(members.get("answer")),
  };
}

export interface GivenAnswer {
  readonly route: Route;
  readonly body: Uint8Array;
  /** The salt the caller supplied with its request, if it did. */
  readonly salt?: Bytes;
}

export interface CheckedReceipt {
  readonly index: bigint;
  readonly note: Bytes;
  readonly head: Head;
  readonly leaf: EventLeaf;
}

async function checkAnswer(
  answer: GivenAnswer,
  leaf: EventLeaf,
  payload: string | undefined,
  keptSalt: Bytes | undefined,
): Promise<void> {
  if (payload === undefined || leaf.kind !== "decision.created") throw new Refused("answer");
  const view = answerView(answer.route, answer.body);
  const salt = answer.salt ?? keptSalt;
  if (salt === undefined) throw new Refused("answer");
  const id = view.decision.members.get("id");
  if (id?.type !== "string" || id.value !== leaf.subject) throw new Refused("answer");
  const committed = asObject(parseJsonText(payload)).members.get("answer_sha256");
  if (committed?.type !== "string" || committed.value !== (await commitment(view, salt))) {
    throw new Refused("answer");
  }
}

/** Section 10.2, steps 2 to 8, of a receipt in its form. Step 9 is the client's (`receiptStep`). */
export async function checkReceipt(
  receipt: Receipt,
  trust: Trust,
  given: { readonly pending?: Uint8Array; readonly answer?: GivenAnswer } = {},
): Promise<CheckedReceipt> {
  const note = new TextEncoder().encode(receipt.head);
  const head = await verifyHead(note, trust);
  if (head.origin !== receipt.origin) throw new Refused("origin", head.size);
  const { index, payload } = receipt;
  return placed(index, async () => {
    if (index >= head.size) throw new Refused("inclusion");
    const leaf = decodeLeaf(trust.entry.kind, receipt.leaf);
    if (leaf.type !== "event") throw new Refused("leaf");
    const pending = given.pending === undefined ? undefined : parsePending(given.pending);
    if (
      pending !== undefined &&
      (pending.subject !== leaf.subject || pending.eventHash !== leaf.eventHash)
    ) {
      throw new Refused("event_hash");
    }
    if (payload !== undefined) {
      if ((await eventHash(leaf, payload)) !== leaf.eventHash) throw new Refused("event_hash");
      if (streamKey(trust.entry.kind, payload, leaf.subject) !== leaf.org)
        throw new Refused("event_hash");
    }
    if (given.answer !== undefined) {
      await checkAnswer(given.answer, leaf, payload, receipt.salt ?? pending?.salt);
    }
    const { proof } = receipt;
    await verifyInclusion({
      index,
      size: head.size,
      leafHash: await leafHash(receipt.leaf),
      proof,
      root: head.root,
    });
    return { index, note, head, leaf };
  });
}

/** Section 10.2, steps 1 to 8. */
export const verifyReceipt = async (
  receipt: Uint8Array,
  trust: Trust,
  given: { readonly pending?: Uint8Array; readonly answer?: GivenAnswer } = {},
): Promise<CheckedReceipt> => checkReceipt(parseReceipt(receipt), trust, given);
