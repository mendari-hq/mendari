// SPDX-License-Identifier: Apache-2.0
// Sections 7.2, 7.3 and 7.5: signed notes, origins, verifier keys and what a signature check
// requires.
import {
  type Bytes,
  concat,
  equal,
  fromBase64,
  fromUtf8,
  H,
  ofLength,
  text,
  toBase64,
  toHex,
} from "./bytes.js";
import { Refused, Unsupported } from "./refused.js";

const MAX_NOTE = 16 * 1_024;
const MAX_LINES = 4;
const MAX_ORIGIN = 255;
const ED25519_TYPE = 1;
const ED25519_KEY = 32;
const ED25519_SIGNATURE = 64;
const MLDSA65_NAME = "mendari-mldsa65";
const MLDSA65_KEY = 1_952;
const MLDSA65_SIGNATURE = 3_309;

export type Algorithm = "ed25519" | "mldsa65";

export interface VerifierKey {
  readonly name: string;
  readonly id: Bytes;
  readonly algorithm: Algorithm;
  readonly publicKey: Bytes;
  /** The key as it was written. One key is written in one way. */
  readonly text: string;
}

interface SignatureLine {
  readonly name: string;
  readonly keyId: Bytes;
  readonly signature: Bytes;
}

export interface SignedNote {
  /** What was signed: the text, up to and including its last newline. */
  readonly text: string;
  readonly signatures: readonly SignatureLine[];
}

function signatureLine(line: string): SignatureLine {
  // The key name holds no space, so the first space after it ends it.
  const fields = /^\u2014 ([^\u0000-\u0020+\u007f]+) ([^ ]+)$/u.exec(line);
  const [, name, encoded] = fields ?? [];
  if (name === undefined || encoded === undefined) throw new Refused("malformed");
  const bytes = fromBase64(encoded);
  if (bytes.length < 5) throw new Refused("malformed");
  return { name, keyId: bytes.slice(0, 4), signature: bytes.slice(4) };
}

/** Section 10.1's first step: the text and its signature lines, whatever the text says. */
export function parseNote(note: Uint8Array): SignedNote {
  if (note.length > MAX_NOTE) throw new Refused("too_large");
  const whole = fromUtf8(note);
  if (whole.includes("\0")) throw new Refused("malformed");
  const blank = whole.lastIndexOf("\n\n");
  if (blank < 0) throw new Refused("malformed");
  const lines = whole.slice(blank + 2).split("\n");
  const unended = lines.pop(); // what follows the last newline: nothing, in a whole note
  if (lines.length + (unended === "" ? 0 : 1) > MAX_LINES) throw new Refused("too_large");
  if (unended !== "" || lines.length === 0) throw new Refused("malformed");
  return { text: whole.slice(0, blank + 1), signatures: lines.map(signatureLine) };
}

/** The lines of a note's text, which are as many as its format has. */
export function textLines(note: SignedNote, count: number): readonly string[] {
  const lines = note.text.slice(0, -1).split("\n");
  if (lines.length !== count) throw new Refused("malformed");
  return lines;
}

/** What follows `word` and a space on a line that starts with them. */
export function after(word: string, line: string | undefined): string {
  if (line?.startsWith(`${word} `) !== true) throw new Refused("malformed");
  return line.slice(word.length + 1);
}

export function parseOrigin(value: string | undefined): string {
  if (value === undefined) throw new Refused("malformed");
  if (new TextEncoder().encode(value).length > MAX_ORIGIN) throw new Refused("too_large");
  if (!/^[!-*,-~]+$/.test(value) || value.startsWith("mendari.")) throw new Refused("malformed");
  return value;
}

async function keyId(name: string, algorithm: Algorithm, publicKey: Bytes): Promise<Bytes> {
  const type = algorithm === "ed25519" ? Uint8Array.of(ED25519_TYPE) : text(`${MLDSA65_NAME}\n`);
  return (await H(text(`${name}\n`), type, publicKey)).slice(0, 4);
}

/** An Ed25519 key under a name, as a line by it is matched. */
export async function ed25519Key(
  name: string,
  publicKey: Bytes,
): Promise<Omit<VerifierKey, "text">> {
  const id = await keyId(name, "ed25519", ofLength(publicKey, ED25519_KEY));
  return { name, id, algorithm: "ed25519", publicKey };
}

/** A verifier key string of the log `origin`, whose name is that origin. */
export async function parseVerifierKey(
  value: string | undefined,
  origin: string,
): Promise<VerifierKey> {
  // Base64 may hold a `+`: only the first two part the fields.
  const [, name, written] = /^([^+]*)\+[^+]*\+(.*)$/s.exec(value ?? "") ?? [];
  if (value === undefined || written === undefined) throw new Refused("malformed");
  parseOrigin(name);
  const prefix = `${MLDSA65_NAME}:`;
  const algorithm: Algorithm = written.startsWith(prefix) ? "mldsa65" : "ed25519";
  const publicKey =
    algorithm === "mldsa65"
      ? ofLength(fromBase64(written.slice(prefix.length)), MLDSA65_KEY)
      : ofLength(fromBase64(written), 1 + ED25519_KEY).slice(1);
  const id = await keyId(origin, algorithm, publicKey);
  const key =
    algorithm === "mldsa65"
      ? `${prefix}${toBase64(publicKey)}`
      : toBase64(concat(Uint8Array.of(ED25519_TYPE), publicKey));
  // Its name, its key id and its type byte are all held by this.
  if (value !== `${origin}+${toHex(id)}+${key}`) throw new Refused("malformed");
  return { name: origin, id, algorithm, publicKey, text: value };
}

const P = 2n ** 255n - 19n;
const ORDER_8 = 2707385501144840649318225287225658788936804267575313519463743609750303402022n;
/** The `y` of the 8 points of edwards25519 whose order divides 8. */
const SMALL_ORDER: readonly bigint[] = [0n, 1n, P - 1n, ORDER_8, P - ORDER_8];

/** Section 7.2's steps 1 and 2, for bytes that are a point: not the canonical encoding of one, or one
 * of small order. Where `x` is 0 the point is of small order, so the top bit says nothing more. */
function isRefusedPoint(point: Bytes): boolean {
  const y = point.reduceRight((value, byte) => (value << 8n) | BigInt(byte), 0n) % 2n ** 255n;
  return y >= P || SMALL_ORDER.includes(y);
}

async function ed25519Verifies(
  publicKey: Bytes,
  message: Bytes,
  signature: Bytes,
): Promise<boolean> {
  if (signature.length !== ED25519_SIGNATURE) return false;
  // Libraries differ on these, so they are refused here. The rest is WebCrypto's: bytes that are no
  // point, S below the group's order, and the equation with no cofactor.
  if (isRefusedPoint(publicKey) || isRefusedPoint(signature.slice(0, 32))) return false;
  let key: CryptoKey;
  try {
    key = await crypto.subtle.importKey("raw", publicKey, { name: "Ed25519" }, false, ["verify"]);
  } catch (error) {
    // 32 bytes that are no point of the curve verify nothing. Anything else (an environment with
    // no Ed25519) is no verdict on the signature.
    if (error instanceof DOMException && error.name === "DataError") return false;
    throw error;
  }
  return crypto.subtle.verify({ name: "Ed25519" }, key, signature, message);
}

/** Section 7.5, points 3 and 4: every key has a line, then every line of a key verifies. */
export async function checkSignatures(
  note: SignedNote,
  keys: readonly Omit<VerifierKey, "text">[],
): Promise<void> {
  const held = keys.map((key) => ({
    key,
    lines: note.signatures.filter((line) => line.name === key.name && equal(line.keyId, key.id)),
  }));
  if (held.some(({ lines }) => lines.length === 0)) throw new Refused("missing_signature");
  const message = text(note.text);
  let unchecked = false;
  for (const { key, lines } of held) {
    for (const { signature } of lines) {
      if (key.algorithm === "ed25519") {
        if (!(await ed25519Verifies(key.publicKey, message, signature)))
          throw new Refused("signature");
      } else if (signature.length !== MLDSA65_SIGNATURE) {
        throw new Refused("signature");
      } else {
        unchecked = true;
      }
    }
  }
  // Last, since any line that fails gives `signature` whatever the others are. Never passed over.
  if (unchecked) throw new Unsupported();
}
