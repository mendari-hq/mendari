// SPDX-License-Identifier: Apache-2.0
// Ed25519 by hand (RFC 8032, section 5.1), for the signatures no library makes: under a key of small
// order, or with an R or an S that was tampered with. For tests only: it is slow, and its time tells
// its secrets.
import { type Bytes, concat, H, text, toBase64, toHex } from "../src/bytes.js";

const P = 2n ** 255n - 19n;
export const L = 2n ** 252n + 27742317777372353535851937790883648493n;

const mod = (value: bigint, by = P): bigint => ((value % by) + by) % by;
function power(base: bigint, exponent: bigint): bigint {
  let [result, square] = [1n, mod(base)];
  for (let left = exponent; left > 0n; left >>= 1n) {
    if (left & 1n) result = mod(result * square);
    square = mod(square * square);
  }
  return result;
}
const inverse = (value: bigint): bigint => power(value, P - 2n);
const D = mod(-121665n * inverse(121666n));

/** X, Y, Z, T with x = X/Z, y = Y/Z and xy = T/Z. */
export type Point = readonly [bigint, bigint, bigint, bigint];
const ZERO: Point = [0n, 1n, 1n, 0n];

export function add(p: Point, q: Point): Point {
  const a = mod((p[1] - p[0]) * (q[1] - q[0]));
  const b = mod((p[1] + p[0]) * (q[1] + q[0]));
  const c = mod(2n * p[3] * q[3] * D);
  const d = mod(2n * p[2] * q[2]);
  const [e, f, g, h] = [b - a, d - c, d + c, b + a];
  return [mod(e * f), mod(g * h), mod(f * g), mod(e * h)];
}

export function times(scalar: bigint, point: Point): Point {
  let [result, doubled] = [ZERO, point];
  for (let left = scalar; left > 0n; left >>= 1n) {
    if (left & 1n) result = add(result, doubled);
    doubled = add(doubled, doubled);
  }
  return result;
}

export const toLittle = (value: bigint): Bytes =>
  Uint8Array.from({ length: 32 }, (_, i) => Number((value >> BigInt(8 * i)) & 255n));
const fromLittle = (bytes: Bytes): bigint =>
  bytes.reduceRight((value, byte) => (value << 8n) | BigInt(byte), 0n);

export function encoded([x, y, z]: Point): Bytes {
  const inverted = inverse(z);
  return toLittle(mod(y * inverted) | ((mod(x * inverted) & 1n) << 255n));
}

/** The point `bytes` writes, its y reduced whether or not it is below p; nothing where there is
 * none. */
export function decoded(bytes: Bytes): Point | undefined {
  const written = fromLittle(bytes);
  const y = mod(written & (2n ** 255n - 1n));
  const square = mod((y * y - 1n) * inverse(mod(D * y * y + 1n)));
  let x = power(square, (P + 3n) / 8n);
  if (mod(x * x) !== square) x = mod(x * power(2n, (P - 1n) / 4n));
  if (mod(x * x) !== square) return undefined;
  if ((x & 1n) !== written >> 255n) x = mod(-x);
  return [x, y, 1n, mod(x * y)];
}

const BASE_Y = mod(4n * inverse(5n));
export const BASE = decoded(toLittle(BASE_Y)) as Point;

const sha512 = async (...parts: Bytes[]): Promise<Bytes> =>
  new Uint8Array(await crypto.subtle.digest("SHA-512", concat(...parts)));

/** `h` of RFC 8032: what a signature's S multiplies the key's scalar by. */
export const challenge = async (r: Bytes, key: Bytes, message: Bytes): Promise<bigint> =>
  fromLittle(await sha512(r, key, message)) % L;

/** The eight points whose order divides 8: the multiples of one of order 8. */
export function smallOrderPoints(): Point[] {
  const isOfOrder8 = (point: Point): boolean =>
    toHex(encoded(times(4n, point))) !== `01${"00".repeat(31)}`;
  for (let y = 2n; ; y += 1n) {
    const point = decoded(toLittle(y));
    const torsion = point === undefined ? ZERO : times(L, point);
    if (isOfOrder8(torsion)) return Array.from({ length: 8 }, (_, i) => times(BigInt(i), torsion));
  }
}

/** Every 32 bytes that a decoder could take for one of those points: y as itself or as y + p where
 * that fits, with either sign where x is 0. */
export function smallOrderEncodings(): Bytes[] {
  const written = new Map<string, Bytes>();
  for (const point of smallOrderPoints()) {
    const y = fromLittle(encoded(point)) & (2n ** 255n - 1n);
    for (const form of [y, y + P]) {
      for (const sign of [0n, 1n]) {
        if (form >= 2n ** 255n) continue;
        const bytes = toLittle(form | (sign << 255n));
        written.set(toHex(bytes), bytes);
      }
    }
  }
  return [...written.values()];
}

export interface Parts {
  readonly r: bigint;
  /** Added to R before it is hashed. */
  readonly torsion?: Point;
  /** Added to S after. */
  readonly more?: bigint;
  /** R as it is written, where that is not how RFC 8032 writes it. */
  readonly written?: Bytes;
}

export interface Signer {
  readonly name: string;
  readonly publicKey: Bytes;
  /** The verifier key string. */
  readonly text: string;
  readonly id: Bytes;
  sign(message: string, parts?: Parts): Promise<Bytes>;
  /** A signature line. */
  line(message: string, parts?: Parts): Promise<string>;
}

/** Any Ed25519 key under a name, as its verifier key string and its key id. */
export async function named(
  name: string,
  publicKey: Bytes,
  type = 1,
): Promise<Omit<Signer, "sign" | "line">> {
  const typed = concat(Uint8Array.of(type), publicKey);
  const id = (await H(text(`${name}\n`), typed)).slice(0, 4);
  return { name, publicKey, id, text: `${name}+${toHex(id)}+${toBase64(typed)}` };
}

export const signatureLine = (name: string, id: Bytes, signature: Bytes): string =>
  `— ${name} ${toBase64(concat(id, signature))}\n`;

/** The key of a seed of 32 equal bytes. With `torsion`, that point is added to the public key. */
export async function signer(name: string, seed: number, torsion = ZERO): Promise<Signer> {
  const hashed = await sha512(new Uint8Array(32).fill(seed));
  const clamped = (fromLittle(hashed.slice(0, 32)) & (2n ** 254n - 8n)) | (2n ** 254n);
  const publicKey = encoded(add(times(clamped, BASE), torsion));
  const key = await named(name, publicKey);
  const sign = async (message: string, parts?: Parts): Promise<Bytes> => {
    const bytes = text(message);
    const r = parts?.r ?? fromLittle(await sha512(hashed.slice(32), bytes)) % L;
    const R = parts?.written ?? encoded(add(times(r, BASE), parts?.torsion ?? ZERO));
    const s = mod(r + (await challenge(R, publicKey, bytes)) * clamped, L) + (parts?.more ?? 0n);
    return concat(R, toLittle(s));
  };
  return {
    ...key,
    sign,
    line: async (message, parts) => signatureLine(name, key.id, await sign(message, parts)),
  };
}
