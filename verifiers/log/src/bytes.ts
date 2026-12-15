// SPDX-License-Identifier: Apache-2.0
// Section 2: bytes, texts, their encodings and whole numbers. A decoder takes only what its
// encoder writes, so `atob`, `parseInt` and `Number` are not used: each takes more.
import { Refused } from "./refused.js";

export type Bytes = Uint8Array<ArrayBuffer>;

const MAX_WHOLE = 2n ** 63n - 1n;

const BASE64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
const BASE64_URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

const valuesOf = (alphabet: string): ReadonlyMap<string, number> =>
  new Map([...alphabet].map((character, value) => [character, value]));
const BASE64_VALUES = valuesOf(BASE64);
const BASE64_URL_VALUES = valuesOf(BASE64_URL);

/** The parts joined: a list, since one of many thousands is too long for a call's arguments. */
export function joined(parts: readonly Uint8Array[]): Bytes {
  const whole = new Uint8Array(parts.reduce((length, part) => length + part.length, 0));
  let offset = 0;
  for (const part of parts) {
    whole.set(part, offset);
    offset += part.length;
  }
  return whole;
}

export const concat = (...parts: readonly Uint8Array[]): Bytes => joined(parts);

/** A copy that shares nothing with `bytes`. A `Buffer` is a `Uint8Array`, and its `slice` is a view
 * of the same memory: what a caller gave is copied so, never with `slice`. */
export const copyOf = (bytes: Uint8Array): Bytes => new Uint8Array(bytes);

export function equal(a: Uint8Array, b: Uint8Array): boolean {
  return a.length === b.length && a.every((byte, i) => byte === b[i]);
}

/** SHA-256. */
export async function H(...parts: readonly Uint8Array[]): Promise<Bytes> {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", joined(parts)));
}

/** `text(s)`: a text with no UTF-8 bytes (a lone surrogate) or with U+0000 is refused. */
export function text(value: string): Bytes {
  if (!value.isWellFormed() || value.includes("\0")) throw new Refused("malformed");
  return new TextEncoder().encode(value);
}

/** The text of `bytes`. A byte order mark is kept as the character it is, never dropped, so that
 * whatever reads the text refuses it. */
export function fromUtf8(bytes: Uint8Array): string {
  try {
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
  } catch {
    throw new Refused("malformed");
  }
}

function unsigned(value: bigint, length: number): Bytes {
  if (value < 0n || value >> BigInt(8 * length) !== 0n) throw new RangeError("out of range");
  const bytes = new Uint8Array(length);
  for (let i = length - 1, left = value; i >= 0; i -= 1, left >>= 8n)
    bytes[i] = Number(left & 255n);
  return bytes;
}

export const u32 = (value: number): Bytes => unsigned(BigInt(value), 4);
export const u64 = (value: bigint): Bytes => unsigned(value, 8);
export const framed = (bytes: Uint8Array): Bytes => concat(u32(bytes.length), bytes);

export function toHex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export function fromHex(value: string): Bytes {
  if (value.length % 2 !== 0 || !/^[0-9a-f]*$/.test(value)) throw new Refused("malformed");
  return Uint8Array.from({ length: value.length / 2 }, (_, i) =>
    Number.parseInt(value.slice(2 * i, 2 * i + 2), 16),
  );
}

export function toBase64(bytes: Uint8Array): string {
  let written = "";
  for (let i = 0; i < bytes.length; i += 3) {
    const [a = 0, b = 0, c = 0] = bytes.subarray(i, i + 3);
    const group = (a << 16) | (b << 8) | c;
    const held = Math.min(bytes.length - i, 3);
    for (let j = 0; j < 4; j += 1) {
      written += j <= held ? BASE64.charAt((group >> (18 - 6 * j)) & 63) : "=";
    }
  }
  return written;
}

/** Base64 digits with no padding, whose unused last bits are zero. */
function fromDigits(digits: string, values: ReadonlyMap<string, number>): Bytes {
  if (digits.length % 4 === 1) throw new Refused("malformed");
  const bytes = new Uint8Array(Math.floor((digits.length * 3) / 4));
  let [held, bits, length] = [0, 0, 0];
  for (const digit of digits) {
    const value = values.get(digit);
    if (value === undefined) throw new Refused("malformed");
    held = (held << 6) | value;
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      bytes[length] = held >> bits;
      length += 1;
      held &= (1 << bits) - 1;
    }
  }
  if (held !== 0) throw new Refused("malformed");
  return bytes;
}

export function fromBase64(value: string): Bytes {
  if (value.length % 4 !== 0) throw new Refused("malformed");
  const padding = value.endsWith("==") ? 2 : value.endsWith("=") ? 1 : 0;
  return fromDigits(value.slice(0, value.length - padding), BASE64_VALUES);
}

/** With no padding. */
export const toBase64Url = (bytes: Uint8Array): string =>
  toBase64(bytes).replace(/=+$/, "").replaceAll("+", "-").replaceAll("/", "_");

export const fromBase64Url = (value: string): Bytes => fromDigits(value, BASE64_URL_VALUES);

/** `bytes`, where they are as many as they must be. */
export function ofLength(bytes: Bytes, length: number): Bytes {
  if (bytes.length !== length) throw new Refused("malformed");
  return bytes;
}

/** A whole number as a note and JSON write one: decimal, with no sign, leading zero, fraction or
 * exponent, 2^63 - 1 at most. */
export function whole(value: string, least = 0n): bigint {
  if (value.length > 19 || !/^(?:0|[1-9][0-9]*)$/.test(value)) throw new Refused("malformed");
  const number = BigInt(value);
  if (number > MAX_WHOLE || number < least) throw new Refused("malformed");
  return number;
}
