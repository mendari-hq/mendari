// SPDX-License-Identifier: Apache-2.0
// Sections 4 and 5: the event a leaf commits to, its stream, and the entries of the tree.
import {
  type Bytes,
  concat,
  copyOf,
  framed,
  fromHex,
  fromUtf8,
  H,
  text,
  toHex,
  u64,
} from "./bytes.js";
import { asObject, parseJsonText } from "./json.js";
import { Refused } from "./refused.js";

export type LogKind = "engine" | "registry";

export interface EventLeaf {
  readonly type: "event";
  readonly seq: bigint;
  readonly time: string;
  readonly org: string;
  readonly subject: string;
  readonly kind: string;
  readonly orgPrev: bigint;
  readonly prevHash: string;
  readonly eventHash: string;
  readonly nonce: Bytes;
}
export interface BridgeLeaf {
  readonly type: "bridge";
  readonly origin: string;
  readonly seq: bigint;
  readonly time: string;
  readonly headHash: string;
}
export interface KeyLeaf {
  readonly type: "key";
  readonly introduction: string;
}
export type Leaf = EventLeaf | BridgeLeaf | KeyLeaf;

const EVENT_LABEL: Readonly<Record<LogKind, string>> = {
  engine: "mendari.log-leaf/1",
  registry: "mendari.registry-log-leaf/1",
};
const BRIDGE_LABEL = "mendari.log-bridge/1";
const KEY_LABEL = "mendari.log-key-leaf/1";
const US = "\u001f"; // between the fields the chain hashes, so in none of them
const MAX_TEXT = 255;
const MAX_ENTRY = 1_024;
const MAX_KEY_ENTRY = 16_448;

/** The chain's hash of an event (section 4), in hex. */
export async function eventHash(
  event: Pick<EventLeaf, "prevHash" | "subject" | "kind" | "time">,
  payload: string,
): Promise<string> {
  const fields = [event.prevHash, event.subject, event.kind, payload, event.time];
  return toHex(await H(text(fields.join(US))));
}

/** The stream an event is in (section 4), from its payload as received and its subject. */
export function streamKey(kind: LogKind, payload: string, subject: string): string {
  const { members } = asObject(parseJsonText(payload));
  if (kind === "engine") {
    const org = members.get("org");
    if (org === undefined || org.type === "null") return "";
    if (org.type !== "string") throw new Refused("malformed");
    return org.value;
  }
  const namespace = members.get("namespace");
  if (namespace?.type === "string") return namespace.value;
  const agent = members.get("agent");
  if (agent?.type === "string") return agent.value.split("/", 1)[0] ?? "";
  return subject.startsWith("namespace:") ? subject.slice("namespace:".length) : "";
}

class Fields {
  #at = 0;

  constructor(readonly entry: Bytes) {}

  bytes(length: number): Bytes {
    if (length > this.entry.length - this.#at) throw new Refused("leaf");
    this.#at += length;
    return copyOf(this.entry.subarray(this.#at - length, this.#at));
  }

  number(length: number): bigint {
    return this.bytes(length).reduce((value, byte) => (value << 8n) | BigInt(byte), 0n);
  }

  text(most: number): string {
    const length = Number(this.number(4));
    if (length > most) throw new Refused("leaf");
    const bytes = this.bytes(length);
    if (bytes.includes(0)) throw new Refused("leaf");
    try {
      return fromUtf8(bytes);
    } catch {
      throw new Refused("leaf");
    }
  }

  done(): void {
    if (this.#at !== this.entry.length) throw new Refused("leaf");
  }
}

/** The leaf `entry` holds, in a log of this kind. Every failure is `leaf`. */
export function decodeLeaf(kind: LogKind, entry: Bytes): Leaf {
  if (entry.length > MAX_KEY_ENTRY) throw new Refused("leaf");
  const fields = new Fields(entry);
  const label = fields.text(MAX_TEXT);
  if (label !== KEY_LABEL && entry.length > MAX_ENTRY) throw new Refused("leaf");
  let leaf: Leaf;
  if (label === EVENT_LABEL[kind]) {
    leaf = {
      type: "event",
      seq: fields.number(8),
      time: fields.text(MAX_TEXT),
      org: fields.text(MAX_TEXT),
      subject: fields.text(MAX_TEXT),
      kind: fields.text(MAX_TEXT),
      orgPrev: fields.number(8),
      prevHash: toHex(fields.bytes(32)),
      eventHash: toHex(fields.bytes(32)),
      nonce: fields.bytes(16),
    };
  } else if (label === BRIDGE_LABEL) {
    leaf = {
      type: "bridge",
      origin: fields.text(MAX_TEXT),
      seq: fields.number(8),
      time: fields.text(MAX_TEXT),
      headHash: toHex(fields.bytes(32)),
    };
  } else if (label === KEY_LABEL) {
    leaf = { type: "key", introduction: fields.text(MAX_KEY_ENTRY) };
  } else {
    throw new Refused("leaf");
  }
  fields.done();
  if (leaf.type === "event" && (leaf.subject.includes(US) || leaf.kind.includes(US)))
    throw new Refused("leaf");
  return leaf;
}

/** The entry of a leaf, refused where it would not decode to it. */
export function encodeLeaf(kind: LogKind, leaf: Leaf): Bytes {
  const said = (value: string): Bytes => framed(text(value));
  let entry: Bytes;
  if (leaf.type === "event") {
    entry = concat(
      said(EVENT_LABEL[kind]),
      u64(leaf.seq),
      said(leaf.time),
      said(leaf.org),
      said(leaf.subject),
      said(leaf.kind),
      u64(leaf.orgPrev),
      fromHex(leaf.prevHash),
      fromHex(leaf.eventHash),
      leaf.nonce,
    );
  } else if (leaf.type === "bridge") {
    entry = concat(
      said(BRIDGE_LABEL),
      said(leaf.origin),
      u64(leaf.seq),
      said(leaf.time),
      fromHex(leaf.headHash),
    );
  } else {
    entry = concat(said(KEY_LABEL), said(leaf.introduction));
  }
  decodeLeaf(kind, entry);
  return entry;
}
