// SPDX-License-Identifier: Apache-2.0
// Runs one case of tests/vectors/log/ against the verifier and says how it went. It reads no
// file and uses nothing of Node, so the same compiled code runs in Node (vectors.test.ts) and in
// Chromium (browser.spec.ts).
import { u64 } from "../src/bytes.js";
import * as log from "../src/index.js";

type Input = Record<string, unknown>;

export interface Case {
  readonly name: string;
  readonly input: Input;
  readonly output?: unknown;
  readonly error?: string;
  /** The place of the error; `null`: it has none. Where it is not named it is not compared. */
  readonly at?: bigint | null;
}

/** `unsupported`: the case needs a signature this verifier cannot check yet (ML-DSA-65). */
export interface Verdict {
  readonly file: string;
  readonly name: string;
  readonly result: "pass" | "fail" | "unsupported";
  readonly detail?: string;
}

/** The files of an export directory, by path; `null` where there is none. */
export type Reader = log.ReadFile;

/** `JSON.parse` with every whole number a bigint, read from its own text: a size may pass 2^53. */
export function parseVectors(text: string): unknown {
  return (JSON.parse as (text: string, reviver: unknown) => unknown)(
    text,
    (_key: string, value: unknown, context: { source?: string }) => {
      if (typeof value !== "number") return value;
      if (context.source === undefined) throw new Error("this JSON.parse gives no number's text");
      return BigInt(context.source);
    },
  );
}

/** One JSON text for two equal values, whatever the order of their members. */
export function shown(value: unknown): string {
  if (typeof value === "bigint") return `${value}`;
  if (Array.isArray(value)) return `[${value.map(shown).join(",")}]`;
  if (typeof value === "object" && value !== null) {
    const members = Object.entries(value).filter(([, held]) => held !== undefined);
    return `{${members
      .map(([key, held]) => `${JSON.stringify(key)}:${shown(held)}`)
      .sort()
      .join(",")}}`;
  }
  return JSON.stringify(value) ?? "undefined";
}

/** An input's own bytes. One that does not decode breaks the run: it is no refusal of the log. */
function decoded(decode: (text: string) => log.Bytes, text: string): log.Bytes {
  try {
    return decode(text);
  } catch {
    throw new Error("an input whose bytes do not decode");
  }
}

// A case's input, read strictly: a member of another kind, or one no runner reads, is a failure of
// the runner and never of the verifier.
class Members {
  readonly #input: Input;
  readonly #read = new Set<string>();

  constructor(input: unknown) {
    if (typeof input !== "object" || input === null) throw new Error("an input that is no object");
    this.#input = input as Input;
  }

  has(name: string): boolean {
    return Object.hasOwn(this.#input, name);
  }

  any(name: string): unknown {
    if (!this.has(name)) throw new Error(`no ${name} in the input`);
    this.#read.add(name);
    return this.#input[name];
  }

  string(name: string): string {
    const value = this.any(name);
    if (typeof value !== "string") throw new Error(`${name} is no string`);
    return value;
  }

  whole(name: string): bigint {
    const value = this.any(name);
    if (typeof value !== "bigint") throw new Error(`${name} is no whole number`);
    return value;
  }

  /** A note or a document: its UTF-8 bytes as they are. */
  document(name: string): log.Bytes {
    const value = this.string(name);
    if (!value.isWellFormed()) throw new Error(`${name} has no UTF-8 bytes`);
    return new TextEncoder().encode(value);
  }

  base64(name: string): log.Bytes {
    return decoded(log.fromBase64, this.string(name));
  }

  hex(name: string): log.Bytes {
    return decoded(log.fromHex, this.string(name));
  }

  list(name: string): unknown[] {
    const value = this.any(name);
    if (!Array.isArray(value)) throw new Error(`${name} is no list`);
    return value;
  }

  strings(name: string): string[] {
    return this.list(name).map((item) => {
      if (typeof item !== "string") throw new Error(`${name} holds more than strings`);
      return item;
    });
  }

  members(name: string): Members {
    return new Members(this.any(name));
  }

  entry(): Promise<log.TrustEntry> {
    return trustEntry(this.any("entry"));
  }

  done(): void {
    const left = Object.keys(this.#input).filter((name) => !this.#read.has(name));
    if (left.length > 0) throw new Error(`the runner does not read ${left.join(", ")}`);
  }
}

async function trustEntry(value: unknown): Promise<log.TrustEntry> {
  const held = new Members(value);
  const entry = await log.trustEntry({
    origin: held.string("origin"),
    kind: held.string("kind"),
    from: held.whole("from"),
    keys: held.strings("keys"),
  });
  held.done();
  return entry;
}

const shownEntry = (entry: log.TrustEntry): unknown => ({
  origin: entry.origin,
  kind: entry.kind,
  from: entry.from,
  keys: entry.keys.map((key) => key.text),
});

const shownHead = (head: log.Head): unknown => ({
  origin: head.origin,
  size: head.size,
  root: log.toBase64(head.root),
  time: head.time,
  recalls: head.recalls === undefined ? undefined : log.toBase64(head.recalls),
});

function logKind(value: string): log.LogKind {
  if (value !== "engine" && value !== "registry") throw new Error(`no kind of log: ${value}`);
  return value;
}

function route(value: string): log.Route {
  const found = log.ROUTES.find((known) => known === value);
  if (found === undefined) throw new Error(`no route with a view: ${value}`);
  return found;
}

function leafFields(held: Members): log.Leaf {
  const type = held.string("type");
  if (type === "event") {
    return {
      type,
      seq: held.whole("seq"),
      time: held.string("time"),
      org: held.string("org"),
      subject: held.string("subject"),
      kind: held.string("kind"),
      orgPrev: held.whole("org_prev"),
      prevHash: held.string("prev_hash"),
      eventHash: held.string("event_hash"),
      nonce: held.base64("nonce"),
    };
  }
  if (type === "bridge") {
    return {
      type,
      origin: held.string("origin"),
      seq: held.whole("seq"),
      time: held.string("time"),
      headHash: held.string("head_hash"),
    };
  }
  if (type === "key") return { type, introduction: held.string("introduction") };
  throw new Error(`no leaf of type ${type}`);
}

const shownLeaf = (leaf: log.Leaf): string =>
  shown(leaf.type === "event" ? { ...leaf, nonce: log.toHex(leaf.nonce) } : leaf);

async function leaf(input: Members): Promise<unknown> {
  const kind = logKind(input.string("kind"));
  if (input.has("entry")) {
    log.decodeLeaf(kind, input.base64("entry"));
    return "an entry that decodes";
  }
  const held = input.members("leaf");
  const fields = leafFields(held);
  held.done();
  if (input.has("payload")) {
    if (fields.type !== "event") throw new Error("a payload with no event");
    const payload = input.string("payload");
    const hash = await log.eventHash(fields, payload);
    if (hash !== fields.eventHash) throw new Error(`the payload gives the hash ${hash}`);
    const org = log.streamKey(kind, payload, fields.subject);
    if (org !== fields.org) throw new Error("the payload gives another stream key");
  }
  const entry = log.encodeLeaf(kind, fields);
  if (shownLeaf(log.decodeLeaf(kind, entry)) !== shownLeaf(fields)) {
    throw new Error("the entry does not decode to its leaf");
  }
  return { entry: log.toBase64(entry), leaf_hash: log.toHex(await log.leafHash(entry)) };
}

// The trees of tree, inclusion, consistency and tree-sumdb: leaf `i` has the hash
// H(0x00 || u64(i)). One tree, grown as larger sizes are asked for.
const LEAF_HASH_RULE = "leaf i's hash is SHA-256(0x00 || u64 big-endian i)";
let grown: log.Tree | undefined;

async function ruleRoot(size: bigint): Promise<string> {
  if (grown === undefined || grown.size < size) {
    const hashes = new Uint8Array(Number(size) * 32);
    const batch = 1024;
    for (let start = 0; start < Number(size); start += batch) {
      const end = Math.min(start + batch, Number(size));
      const made = await Promise.all(
        Array.from({ length: end - start }, (_, i) => log.leafHash(u64(BigInt(start + i)))),
      );
      made.forEach((hash, i) => hashes.set(hash, (start + i) * 32));
    }
    grown = await log.Tree.of(hashes);
  }
  return log.toHex(await grown.root(size));
}

async function keys(input: Members): Promise<unknown> {
  if (input.has("root_introduction")) {
    const note = input.document("root_introduction");
    return {
      entry: shownEntry(await log.rootFromIntroduction(note, input.base64("acceptance_key"))),
    };
  }
  const entry = await input.entry();
  const introductions =
    input.any("log_keys") === null
      ? []
      : await log.verifyLogKeys(input.document("log_keys"), entry);
  if (input.has("note")) {
    return shownHead(await log.verifyHead(input.document("note"), { entry, introductions }));
  }
  return { entry: shownEntry(log.entryInForce({ entry, introductions }, input.whole("size"))) };
}

async function answer(input: Members): Promise<unknown> {
  const salt = log.fromBase64Url(input.string("salt"));
  const sha256 = await log.answerSha256(route(input.string("route")), input.base64("body"), salt);
  if (input.has("answer_sha256") && input.string("answer_sha256") !== sha256) {
    throw new log.Refused("answer");
  }
  return { answer_sha256: sha256 };
}

async function receipt(input: Members): Promise<unknown> {
  const trust = { entry: await input.entry(), introductions: [] };
  let given: log.GivenAnswer | undefined;
  if (input.has("answer")) {
    const held = input.members("answer");
    given = {
      route: route(held.string("route")),
      body: held.base64("body"),
      ...(held.has("salt") ? { salt: log.fromBase64Url(held.string("salt")) } : {}),
    };
    held.done();
  }
  const checked = await log.verifyReceipt(input.document("receipt"), trust, {
    ...(input.has("pending") ? { pending: input.document("pending") } : {}),
    ...(given === undefined ? {} : { answer: given }),
  });
  return {
    index: checked.index,
    size: checked.head.size,
    subject: checked.leaf.subject,
    kind: checked.leaf.kind,
    event_hash: checked.leaf.eventHash,
  };
}

const proofOf = (held: Members): log.Bytes[] =>
  held.strings("proof").map((hash) => decoded(log.fromBase64, hash));

const shownEvidence = (evidence: log.Evidence | null): unknown => {
  if (evidence === null) return null;
  if (evidence.of === "introductions") return { lists: evidence.lists };
  return {
    notes: evidence.notes.map((note) => new TextDecoder().decode(note)),
    proof: evidence.proof.map(log.toBase64),
  };
};

/** A step's `evidence`, and the place of a code but `stale_export`, are compared where the case names
 * them. */
async function client(input: Members, output: unknown): Promise<unknown> {
  const wanted = (output as { after?: object[] } | undefined)?.after ?? [];
  let state = log.newClient(await input.entry());
  const after: unknown[] = [];
  for (const [i, item] of input.list("steps").entries()) {
    const isNamed = (name: string): boolean => Object.hasOwn(wanted[i] ?? {}, name);
    const held = new Members(item);
    const source = held.string("source");
    const given = {
      note: held.document("note"),
      clock: held.whole("clock"),
      proof: proofOf(held),
      ...(held.has("log_keys") ? { logKeys: held.document("log_keys") } : {}),
    };
    let step: log.Step;
    if (source === "engine") {
      const newest = held.any("newest");
      if (typeof newest !== "boolean") throw new Error("newest is no boolean");
      step = await log.engineStep(state, { ...given, newest });
    } else if (source === "export") {
      if (given.logKeys === undefined) throw new Error("an export with no log_keys");
      step = await log.exportStep(state, { ...given, logKeys: given.logKeys });
    } else {
      throw new Error(`no source ${source}`);
    }
    held.done();
    state = step.state;
    after.push({
      K: state.kept === null ? null : { size: state.kept.head.size, time: state.kept.head.time },
      I: state.introductions.map((introduction) => introduction.from),
      U: state.uncovered.map(({ size, received }) => [size, received]),
      fork: state.fork !== null,
      code: step.code,
      at: step.code === "stale_export" || isNamed("at") ? (step.at ?? null) : undefined,
      evidence: isNamed("evidence") ? shownEvidence(state.fork) : undefined,
    });
  }
  return { after };
}

async function stream(input: Members): Promise<unknown> {
  const asked = input.any("asked") === null ? null : input.whole("asked");
  const leaves = input.list("leaves").map((item) => {
    const held = new Members(item);
    const leaf = {
      index: held.whole("index"),
      entry: held.base64("leaf"),
      payload: held.string("payload"),
      proof: proofOf(held),
    };
    held.done();
    return leaf;
  });
  const trust = { entry: await input.entry(), introductions: [] };
  const checked = await log.verifyStream(trust, {
    org: input.string("org"),
    note: input.document("note"),
    asked,
    leaves,
  });
  return { leaves: checked.leaves };
}

async function registry(input: Members): Promise<unknown> {
  let state = log.newClient(await input.entry());
  if (input.any("kept") !== null) {
    const kept = input.members("kept");
    const step = await log.engineStep(state, {
      note: kept.document("note"),
      clock: kept.whole("clock"),
      proof: [],
      newest: true,
    });
    kept.done();
    if (step.code !== undefined) throw new Error(`the kept head is refused: ${step.code}`);
    state = step.state;
  }
  const pull: log.Pull = {
    version: input.string("version"),
    note: input.document("note"),
    proof: proofOf(input),
    recalls: input.document("recalls"),
    receipt: input.document("receipt"),
    archive: input.base64("archive"),
    digest: input.string("digest"),
    clock: input.whole("clock"),
    maxAge: input.whole("max_age"),
    ...(input.has("log_keys") ? { logKeys: input.document("log_keys") } : {}),
  };
  // `times`: the same pull again, from the state the one before left. The last one's result.
  const times = input.has("times") ? input.whole("times") : 1n;
  let pulled = await log.verifyPull(state, pull);
  for (let i = 1n; i < times; i += 1n) pulled = await log.verifyPull(pulled.state, pull);
  if (pulled.code !== undefined) throw new log.Refused(pulled.code, pulled.at);
  const kept = pulled.state.kept;
  return { K: kept === null ? null : { size: kept.head.size, time: kept.head.time } };
}

type Runner = (input: Members, output: unknown) => Promise<unknown>;
const RUNNERS: Readonly<Record<string, Runner>> = {
  answer,
  canonical: async (input) => ({ canonical: log.canonicalText(input.base64("json")) }),
  client,
  consistency: async (input) => {
    await log.verifyConsistency({
      first: input.whole("first"),
      second: input.whole("second"),
      proof: input.strings("proof").map((hash) => decoded(log.fromHex, hash)),
      firstRoot: input.hex("first_root"),
      secondRoot: input.hex("second_root"),
    });
    return { valid: true };
  },
  inclusion: async (input) => {
    await log.verifyInclusion({
      index: input.whole("index"),
      size: input.whole("size"),
      leafHash: input.hex("leaf_hash"),
      proof: input.strings("proof").map((hash) => decoded(log.fromHex, hash)),
      root: input.hex("root"),
    });
    return { valid: true };
  },
  keys,
  leaf,
  note: async (input) => {
    const trust = { entry: await input.entry(), introductions: [] };
    const clock = input.has("clock") ? input.whole("clock") : undefined;
    return shownHead(await log.verifyHead(input.document("note"), trust, clock));
  },
  receipt,
  registry,
  stream,
  time: async (input) => ({ ms: log.ms(input.string("time")) }),
  tree: async (input) => ({ root: await ruleRoot(input.whole("size")) }),
};

async function judged(
  file: string,
  name: string,
  wanted: { output: unknown } | { error: string; at: bigint | null | undefined },
  run: () => Promise<unknown>,
): Promise<Verdict> {
  const expected =
    "error" in wanted
      ? `${wanted.error}${wanted.at === undefined ? "" : ` at ${wanted.at ?? "no place"}`}`
      : shown(wanted.output);
  let given: string;
  try {
    given = shown(await run());
    if ("error" in wanted) given = `valid: ${given}`;
  } catch (error) {
    if (error instanceof log.Unsupported) return { file, name, result: "unsupported" };
    if (!(error instanceof log.Refused)) {
      return { file, name, result: "fail", detail: `the runner or the verifier broke: ${error}` };
    }
    const placed = "error" in wanted && wanted.at !== undefined;
    given = `${error.code}${placed ? ` at ${error.at ?? "no place"}` : ""}`;
    if (!("error" in wanted)) given = `refused: ${given}`;
  }
  return given === expected
    ? { file, name, result: "pass" }
    : { file, name, result: "fail", detail: `expected ${expected}\n     got ${given}` };
}

/** Every case of one vector file. Throws for a file it does not know, or one with no case. */
export async function runFile(file: string, text: string): Promise<Verdict[]> {
  const document = parseVectors(text) as Record<string, unknown>;
  if (document["format"] !== "mendari.log-vectors/1" || document["file"] !== file) {
    throw new Error(`${file}: not a vector file of this name`);
  }
  if ("leaf_hash_rule" in document && document["leaf_hash_rule"] !== LEAF_HASH_RULE) {
    throw new Error(`${file}: another rule for its leaves' hashes`);
  }
  const verdicts =
    file === "tree-sumdb" ? await runSumdb(document) : await runCases(file, document);
  if (verdicts.length === 0) throw new Error(`${file}: no case`);
  return verdicts;
}

async function runCases(file: string, document: Record<string, unknown>): Promise<Verdict[]> {
  const runner = RUNNERS[file];
  if (runner === undefined) throw new Error(`${file}: a vector file no runner reads`);
  const verdicts: Verdict[] = [];
  for (const held of document["cases"] as Case[]) {
    if ((held.output === undefined) === (held.error === undefined)) {
      throw new Error(`${file}: ${held.name}: one of output and error`);
    }
    const input = new Members(held.input);
    const run = async (): Promise<unknown> => {
      const output = await runner(input, held.output);
      input.done();
      return output;
    };
    const wanted =
      held.error === undefined ? { output: held.output } : { error: held.error, at: held.at };
    verdicts.push(await judged(file, held.name, wanted, run));
  }
  return verdicts;
}

/** Go's roots and proofs: each root recomputed, each proof verified against Go's roots. */
async function runSumdb(document: Record<string, unknown>): Promise<Verdict[]> {
  const file = "tree-sumdb";
  const roots = document["roots"] as Record<string, string>;
  const rootOf = (size: bigint): log.Bytes => {
    const root = roots[`${size}`];
    if (root === undefined) throw new Error(`no root of size ${size}`);
    return log.fromHex(root);
  };
  const valid = { output: { valid: true } };
  const verdicts: Verdict[] = [];
  for (const [size, root] of Object.entries(roots).reverse()) {
    verdicts.push(
      await judged(file, `root of ${size}`, { output: root }, () => ruleRoot(BigInt(size))),
    );
  }
  type Path = { size: bigint; index: bigint; path: string[] };
  for (const { size, index, path } of document["inclusion"] as Path[]) {
    verdicts.push(
      await judged(file, `leaf ${index} of ${size}`, valid, async () => {
        const leafHash = await log.leafHash(u64(index));
        const proof = path.map(log.fromHex);
        await log.verifyInclusion({ index, size, leafHash, proof, root: rootOf(size) });
        return { valid: true };
      }),
    );
  }
  type Between = { first: bigint; second: bigint; path: string[] };
  for (const { first, second, path } of document["consistency"] as Between[]) {
    verdicts.push(
      await judged(file, `${first} to ${second}`, valid, async () => {
        const proof = path.map(log.fromHex);
        const [firstRoot, secondRoot] = [rootOf(first), rootOf(second)];
        await log.verifyConsistency({ first, second, proof, firstRoot, secondRoot });
        return { valid: true };
      }),
    );
  }
  return verdicts;
}

/** One export directory and what its `expect.json` says of it. */
export async function runLog(name: string, expect: string, read: Reader): Promise<Verdict> {
  const held = new Members(parseVectors(expect));
  const entry = await held.entry();
  const run = async (): Promise<unknown> => ({ ...(await log.verifyDirectory(read, entry)) });
  if (held.has("error")) {
    const at = held.has("at") ? (held.any("at") === null ? null : held.whole("at")) : undefined;
    const error = held.string("error");
    held.done();
    return judged("logs", name, { error, at }, run);
  }
  if (held.any("valid") !== true) throw new Error(`${name}: neither valid nor an error`);
  const output = {
    leaves: held.whole("leaves"),
    heads: held.whole("heads"),
    streams: held.whole("streams"),
  };
  held.done();
  return judged("logs", name, { output }, run);
}
