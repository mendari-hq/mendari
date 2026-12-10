// SPDX-License-Identifier: Apache-2.0
// Section 3: every JSON text the log names is parsed here, and none by `JSON.parse`, which loses a
// number's lexeme and keeps the last of two members of one name.
import { type Bytes, fromBase64, fromUtf8, whole } from "./bytes.js";
import { Refused } from "./refused.js";

export type Json =
  | { readonly type: "null" }
  | { readonly type: "boolean"; readonly value: boolean }
  | { readonly type: "number"; readonly lexeme: string }
  | { readonly type: "string"; readonly value: string }
  | { readonly type: "array"; readonly items: readonly Json[] }
  | JsonObject;
export interface JsonObject {
  readonly type: "object";
  readonly members: ReadonlyMap<string, Json>;
}

const MAX_DEPTH = 256;
const NUMBER = /-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?/y;
const PLAIN = /[^"\\\u0000-\u001f]*/y;
const SPACE = /[ \t\n\r]*/y;
const ESCAPED = new Map(
  Object.entries({ '"': '"', "\\": "\\", "/": "/", b: "\b", f: "\f", n: "\n", r: "\r", t: "\t" }),
);

class Parser {
  #at = 0;

  constructor(readonly source: string) {}

  whole(): Json {
    const value = this.#value(0);
    if (this.#at !== this.source.length) throw new Refused("malformed");
    return value;
  }

  #match(pattern: RegExp): string | undefined {
    pattern.lastIndex = this.#at;
    const found = pattern.exec(this.source)?.[0];
    this.#at += found?.length ?? 0;
    return found;
  }

  #take(expected: string): boolean {
    if (!this.source.startsWith(expected, this.#at)) return false;
    this.#at += expected.length;
    return true;
  }

  #need(expected: string): void {
    if (!this.#take(expected)) throw new Refused("malformed");
  }

  /** A value with the white space around it. `depth`: the arrays and objects it is in. */
  #value(depth: number): Json {
    this.#match(SPACE);
    const value = this.#bare(depth);
    this.#match(SPACE);
    return value;
  }

  #bare(depth: number): Json {
    if (this.#take("null")) return { type: "null" };
    if (this.#take("true")) return { type: "boolean", value: true };
    if (this.#take("false")) return { type: "boolean", value: false };
    if (this.#take('"')) return { type: "string", value: this.#string() };
    if (this.#take("[")) return this.#array(depth + 1);
    if (this.#take("{")) return this.#object(depth + 1);
    const lexeme = this.#match(NUMBER);
    if (lexeme === undefined) throw new Refused("malformed");
    return { type: "number", lexeme };
  }

  #array(depth: number): Json {
    if (depth > MAX_DEPTH) throw new Refused("malformed");
    const items: Json[] = [];
    this.#match(SPACE);
    if (this.#take("]")) return { type: "array", items };
    do items.push(this.#value(depth));
    while (this.#take(","));
    this.#need("]");
    return { type: "array", items };
  }

  #object(depth: number): Json {
    if (depth > MAX_DEPTH) throw new Refused("malformed");
    const members = new Map<string, Json>();
    this.#match(SPACE);
    if (this.#take("}")) return { type: "object", members };
    do {
      this.#match(SPACE);
      this.#need('"');
      const key = this.#string();
      if (members.has(key)) throw new Refused("malformed");
      this.#match(SPACE);
      this.#need(":");
      members.set(key, this.#value(depth));
    } while (this.#take(","));
    this.#need("}");
    return { type: "object", members };
  }

  /** The rest of a string whose opening quote was read. */
  #string(): string {
    let value = "";
    for (;;) {
      value += this.#match(PLAIN) ?? "";
      if (this.#take('"')) break;
      this.#need("\\");
      const escape = this.source.charAt(this.#at);
      this.#at += 1;
      if (escape === "u") {
        const digits = this.source.slice(this.#at, this.#at + 4);
        if (!/^[0-9a-fA-F]{4}$/.test(digits)) throw new Refused("malformed");
        value += String.fromCharCode(Number.parseInt(digits, 16));
        this.#at += 4;
      } else {
        const character = ESCAPED.get(escape);
        if (character === undefined) throw new Refused("malformed");
        value += character;
      }
    }
    if (!value.isWellFormed()) throw new Refused("malformed");
    return value;
  }
}

export const parseJsonText = (source: string): Json => new Parser(source).whole();
export const parseJson = (bytes: Uint8Array): Json => parseJsonText(fromUtf8(bytes));

/** By Unicode code point. `<` on strings compares UTF-16 code units, which puts U+1F600 (D83D
 * DE00) before U+FFFF. */
export function byCodePoint(a: string, b: string): number {
  for (let i = 0; i < a.length && i < b.length; i += 1) {
    if (a.charCodeAt(i) !== b.charCodeAt(i)) {
      // Two pairs that differ in their low halves alone are in the order of those halves.
      return (a.codePointAt(i) ?? 0) - (b.codePointAt(i) ?? 0);
    }
  }
  return a.length - b.length;
}

const NAMED = new Map(
  Object.entries({
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
  }),
);

function canonicalString(value: string): string {
  // With no `u` flag the pattern takes one UTF-16 code unit at a time, as the escapes do.
  const escaped = value.replace(
    /["\\]|[^ -~]/g,
    (unit) => NAMED.get(unit) ?? `\\u${unit.charCodeAt(0).toString(16).padStart(4, "0")}`,
  );
  return `"${escaped}"`;
}

export function canonical(value: Json): string {
  switch (value.type) {
    case "null":
      return "null";
    case "boolean":
      return value.value ? "true" : "false";
    case "number":
      return value.lexeme;
    case "string":
      return canonicalString(value.value);
    case "array":
      return `[${value.items.map(canonical).join(",")}]`;
    case "object": {
      const members = [...value.members].sort(([a], [b]) => byCodePoint(a, b));
      return `{${members.map(([key, held]) => `${canonicalString(key)}:${canonical(held)}`).join(",")}}`;
    }
  }
}

export const canonicalText = (bytes: Uint8Array): string => canonical(parseJson(bytes));

// Reading a document's members. A member that is missing or of another kind is `malformed`.

export function asObject(value: Json | undefined): JsonObject {
  if (value?.type !== "object") throw new Refused("malformed");
  return value;
}

export function asString(value: Json | undefined): string {
  if (value?.type !== "string") throw new Refused("malformed");
  return value.value;
}

export function asWhole(value: Json | undefined, least = 0n): bigint {
  if (value?.type !== "number") throw new Refused("malformed");
  return whole(value.lexeme, least);
}

export function asArray(value: Json | undefined): readonly Json[] {
  if (value?.type !== "array") throw new Refused("malformed");
  return value.items;
}

export const asBase64 = (value: Json | undefined): Bytes => fromBase64(asString(value));

export function onlyMembers(object: JsonObject, ...named: readonly string[]): void {
  for (const key of object.members.keys()) if (!named.includes(key)) throw new Refused("malformed");
}
