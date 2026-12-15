// SPDX-License-Identifier: Apache-2.0
// Runs one case of tests/vectors/log/ against the verifier and says how it went. It reads no
// file and uses nothing of Node, so the same compiled code runs in Node (vectors.test.ts) and in
// Chromium (browser.spec.ts).
import { u64 } from "../src/bytes.js";
import * as log from "../src/index.js";

type Input = Record<string, unknown>;

interface Case {
  readonly name: string;
  readonly input: Input;
  readonly output?: unknown;
  readonly error?: string;
  /** The place of the error. One with none has no such member. */
  readonly at?: bigint;
  /** The valid case a negative one changes. */
  readonly from?: string;
}

export interface Verdict {
  readonly file: string;
  readonly name: string;
  readonly result: "pass" | "fail";
  readonly detail?: string;
}

/** `JSON.parse` with every whole number a bigint, read from its own text: a size may pass 2^53. */
function parseVectors(text: string): unknown {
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
function shown(value: unknown): string {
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

// A case, read strictly: a member of another kind, or one no runner reads, is a failure of the runner
// and never of the verifier.
class Members {
  readonly #input: Input;
  readonly #read = new Set<string>();

  constructor(input: unknown) {
    if (typeof input !== "object" || input === null || Array.isArray(input))
      throw new Error("an input that is no object");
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

  /** A note or a document: its UTF-8 bytes as they are, with spaces after them to the size that
   * `<name>_bytes` says. */
  document(name: string): log.Bytes {
    const value = this.string(name);
    if (!value.isWellFormed()) throw new Error(`${name} has no UTF-8 bytes`);
    const bytes = new TextEncoder().encode(value);
    if (!this.has(`${name}_bytes`)) return bytes;
    const size = Number(this.whole(`${name}_bytes`));
    if (size < bytes.length) throw new Error(`${name} is longer than ${name}_bytes`);
    const padded = new Uint8Array(size).fill(0x20);
    padded.set(bytes);
    return padded;
  }

  boolean(name: string): boolean {
    const value = this.any(name);
    if (typeof value !== "boolean") throw new Error(`${name} is no boolean`);
    return value;
  }

  base64(name: string): log.Bytes {
    return decoded(log.fromBase64, this.string(name));
  }

  hex(name: string): log.Bytes {
    return decoded(log.fromHex, this.string(name));
  }

  /** The items of a list, each read whole. */
  each<T>(name: string, read: (item: Members) => T): T[] {
    return this.list(name).map((value) => {
      const item = new Members(value);
      const made = read(item);
      item.done();
      return made;
    });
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

  /** An object in this one, read whole. */
  within<T>(name: string, read: (held: Members) => T): T {
    const held = new Members(this.any(name));
    const made = read(held);
    held.done();
    return made;
  }

  /** A trust entry. One that is not in its form breaks the run. */
  async entry(): Promise<log.TrustEntry> {
    const given = this.within("entry", (held) => ({
      origin: held.string("origin"),
      kind: held.string("kind"),
      from: held.whole("from"),
      keys: held.strings("keys"),
    }));
    return log.trustEntry(given).catch((error: unknown) => {
      throw new Error(`a trust entry that is refused: ${error}`);
    });
  }

  done(): void {
    const left = Object.keys(this.#input).filter((name) => !this.#read.has(name));
    if (left.length > 0) throw new Error(`the runner does not read ${left.join(", ")}`);
  }
}

const ofEd25519 = (key: log.VerifierKey): boolean => key.algorithm === "ed25519";
const shownEntry = ({ origin, kind, from, keys }: log.TrustEntry): unknown => ({
  origin,
  kind,
  from,
  keys: [...keys.filter(ofEd25519), ...keys.filter((key) => !ofEd25519(key))].map(
    ({ text }) => text,
  ),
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

function leaf(input: Members): Check {
  const kind = logKind(input.string("kind"));
  if (input.has("entry")) {
    const entry = input.base64("entry");
    return async () => shownLeaf(log.decodeLeaf(kind, entry));
  }
  const fields = input.within("leaf", leafFields);
  const payload = input.has("payload") ? input.string("payload") : undefined;
  return async () => {
    if (payload !== undefined) {
      if (fields.type !== "event") throw new Error("a payload with no event");
      const hash = await log.eventHash(fields, payload);
      if (hash !== fields.eventHash) throw new Error(`the payload gives the hash ${hash}`);
      const org = log.streamKey(kind, payload, fields.subject);
      if (org !== fields.org) throw new Error("the payload gives another stream key");
    }
    const entry = log.encodeLeaf(kind, fields);
    if (shownLeaf(log.decodeLeaf(kind, entry)) !== shownLeaf(fields))
      throw new Error("the entry does not decode to its leaf");
    return { entry: log.toBase64(entry), leaf_hash: log.toHex(await log.leafHash(entry)) };
  };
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

async function keys(input: Members): Promise<Check> {
  if (input.has("root_introduction")) {
    const note = input.document("root_introduction");
    const acceptance = input.base64("acceptance_key");
    return async () => ({ entry: shownEntry(await log.rootFromIntroduction(note, acceptance)) });
  }
  const entry = await input.entry();
  const logKeys = input.any("log_keys") === null ? undefined : input.document("log_keys");
  const trust = async (): Promise<log.Trust> => ({
    entry,
    introductions: logKeys === undefined ? [] : await log.verifyLogKeys(logKeys, entry),
  });
  if (input.has("note")) {
    const note = input.document("note");
    return async () => shownHead(await log.verifyHead(note, await trust()));
  }
  const size = input.whole("size");
  return async () => ({ entry: shownEntry(log.entryInForce(await trust(), size)) });
}

function answer(input: Members): Check {
  const [given, salt] = [route(input.string("route")), input.string("salt")];
  const body = input.base64("body");
  const wanted = input.has("answer_sha256") ? input.string("answer_sha256") : undefined;
  return async () => {
    const sha256 = await log.answerSha256(given, body, log.fromBase64Url(salt));
    if (wanted !== undefined && wanted !== sha256) throw new log.Refused("answer");
    return { answer_sha256: sha256 };
  };
}

/** A receipt, and what is given beside it. */
function receiptGiven(input: Members) {
  const answer = (held: Members): log.GivenAnswer => ({
    route: route(held.string("route")),
    body: held.base64("body"),
    ...(held.has("salt") ? { salt: decoded(log.fromBase64Url, held.string("salt")) } : {}),
  });
  return {
    receipt: input.document("receipt"),
    ...(input.has("pending") ? { pending: input.document("pending") } : {}),
    ...(input.has("answer") ? { answer: input.within("answer", answer) } : {}),
  };
}

async function receipt(input: Members): Promise<Check> {
  const trust = { entry: await input.entry(), introductions: [] };
  const given = receiptGiven(input);
  return async () => {
    const { index, head, leaf } = await log.verifyReceipt(given.receipt, trust, given);
    const { subject, kind, eventHash } = leaf;
    return { index, size: head.size, subject, kind, event_hash: eventHash };
  };
}

const proofOf = (held: Members): log.Bytes[] =>
  held.strings("proof").map((hash) => decoded(log.fromBase64, hash));
const hexProofOf = (held: Members): log.Bytes[] =>
  held.strings("proof").map((hash) => decoded(log.fromHex, hash));

const shownKept = ({ kept }: log.ClientState): unknown =>
  kept === null ? null : { size: kept.head.size, time: kept.head.time };

function shownEvidence(evidence: log.Evidence | null): unknown {
  if (evidence === null) return null;
  if (evidence.of === "introductions") return { introductions: evidence.lists };
  const { notes, proof, introductions } = evidence;
  return {
    notes: notes.map((note) => new TextDecoder().decode(note)),
    proof: proof.length === 0 ? undefined : proof.map(log.toBase64),
    held: introductions.length === 0 ? undefined : introductions,
  };
}

type Advance = (state: log.ClientState) => Promise<log.Step>;

/** What a follower that kept this state in a file reads back. */
async function reread(client: log.ClientState): Promise<log.ClientState> {
  const { entry } = client;
  const bytes = log.writeFollower({ ...log.newFollower(entry), client });
  return (await log.readFollower(bytes, entry)).client;
}

/** Runs steps from an empty state, written and read back between two of them. The state after each,
 * the code and the place it gave with it. */
async function sequence(input: Members, read: (step: Members) => Advance): Promise<Check> {
  const entry = await input.entry();
  const steps = input.each("steps", read);
  return async () => {
    let state = log.newClient(entry);
    const after: unknown[] = [];
    for (const advance of steps) {
      const step = await advance(state);
      state = await reread(step.state);
      after.push({
        K: shownKept(state),
        I: state.introductions.map(({ from }) => from),
        U: state.uncovered.map(({ size, received }) => [size, received]),
        fork: shownEvidence(state.fork),
        code: step.code,
        at: step.at,
      });
    }
    return { after };
  };
}

function clientStep(held: Members): Advance {
  const source = held.string("source");
  const served = {
    clock: held.whole("clock"),
    proof: proofOf(held),
    ...(held.has("log_keys") ? { logKeys: held.document("log_keys") } : {}),
  };
  if (source === "receipt") {
    const given = { ...served, ...receiptGiven(held) };
    return (state) => log.receiptStep(state, given);
  }
  const given = { ...served, note: held.document("note") };
  if (source === "engine") {
    const newest = held.boolean("newest");
    return (state) => log.engineStep(state, { ...given, newest });
  }
  if (source !== "export") throw new Error(`no source ${source}`);
  const { logKeys } = given;
  if (logKeys === undefined) throw new Error("an export with no log_keys");
  return (state) => log.exportStep(state, { ...given, logKeys });
}

function pullStep(held: Members): Advance {
  const pull: log.Pull = {
    version: held.string("version"),
    note: held.document("note"),
    proof: proofOf(held),
    recalls: held.document("recalls"),
    receipt: held.document("receipt"),
    archive: held.base64("archive"),
    digest: held.string("digest"),
    clock: held.whole("clock"),
    ...(held.has("max_age") ? { maxAge: held.whole("max_age") } : {}),
    ...(held.has("log_keys") ? { logKeys: held.document("log_keys") } : {}),
  };
  return (state) => log.verifyPull(state, pull);
}

async function registry(input: Members): Promise<Check> {
  const empty = log.newClient(await input.entry());
  const kept =
    input.any("kept") === null
      ? undefined
      : input.within("kept", (held) => ({
          note: held.document("note"),
          clock: held.whole("clock"),
          proof: [],
          newest: true,
        }));
  const pull = pullStep(input);
  return async () => {
    const before = kept === undefined ? { state: empty } : await log.engineStep(empty, kept);
    if (before.code !== undefined) throw new Error(`the kept head is refused: ${before.code}`);
    const { state, code, at } = await pull(before.state);
    if (code !== undefined) throw new log.Refused(code, at);
    return { K: shownKept(state) };
  };
}

async function stream(input: Members): Promise<Check> {
  const trust = { entry: await input.entry(), introductions: [] };
  const served: log.ServedStream = {
    org: input.string("org"),
    note: input.document("note"),
    asked: input.any("asked") === null ? null : input.whole("asked"),
    leaves: input.each("leaves", (held) => ({
      index: held.whole("index"),
      entry: held.base64("leaf"),
      payload: held.string("payload"),
      proof: proofOf(held),
    })),
  };
  return async () => ({ leaves: (await log.verifyStream(trust, served)).leaves });
}

/** The check of an input that was read: it gives the case's output, or throws its refusal. */
type Check = () => Promise<unknown>;
/** Reads an input whole, before anything is checked. */
type Runner = (input: Members) => Check | Promise<Check>;
const RUNNERS: Readonly<Record<string, Runner>> = {
  answer,
  canonical: (input) => {
    const json = input.base64("json");
    return async () => ({ canonical: log.canonicalText(json) });
  },
  client: (input) => sequence(input, clientStep),
  consistency: (input) => {
    const given = {
      first: input.whole("first"),
      second: input.whole("second"),
      proof: hexProofOf(input),
      firstRoot: input.hex("first_root"),
      secondRoot: input.hex("second_root"),
    };
    return async () => {
      await log.verifyConsistency(given);
      return { valid: true };
    };
  },
  inclusion: (input) => {
    const given = {
      index: input.whole("index"),
      size: input.whole("size"),
      leafHash: input.hex("leaf_hash"),
      proof: hexProofOf(input),
      root: input.hex("root"),
    };
    return async () => {
      await log.verifyInclusion(given);
      return { valid: true };
    };
  },
  keys,
  leaf,
  note: async (input) => {
    const trust = { entry: await input.entry(), introductions: [] };
    const note = input.document("note");
    const clock = input.has("clock") ? input.whole("clock") : undefined;
    return async () => shownHead(await log.verifyHead(note, trust, clock));
  },
  pulls: (input) =>
    sequence(input, (held) => (held.has("source") ? clientStep(held) : pullStep(held))),
  receipt,
  registry,
  stream,
  time: (input) => {
    const time = input.string("time");
    return async () => ({ ms: log.ms(time) });
  },
  tree: (input) => {
    const size = input.whole("size");
    return async () => ({ root: await ruleRoot(size) });
  },
};

type Wanted = { readonly output: unknown } | { readonly error: string; readonly at?: bigint };

const placeOf = (code: string, at: bigint | undefined): string => `${code} at ${at ?? "no place"}`;

/** What a case or a log must give: `output`, or `error` with its place. */
function wantedOf(held: Members, output: () => unknown): Wanted {
  if (!held.has("error")) return { output: output() };
  const error = held.string("error");
  return held.has("at") ? { error, at: held.whole("at") } : { error };
}

/** `read` gives the check, or breaks the run: nothing it throws is a refusal of the verifier's. */
async function judged(
  file: string,
  name: string,
  read: () => Promise<{ wanted: Wanted; check: Check }>,
): Promise<Verdict> {
  const fail = (detail: string): Verdict => ({ file, name, result: "fail", detail });
  let held: Awaited<ReturnType<typeof read>>;
  try {
    held = await read();
  } catch (error) {
    return fail(`the runner cannot read it: ${error}`);
  }
  const { wanted, check } = held;
  const expected =
    "error" in wanted ? placeOf(wanted.error, wanted.at) : `valid: ${shown(wanted.output)}`;
  let given: string;
  try {
    given = `valid: ${shown(await check())}`;
  } catch (error) {
    if (!(error instanceof log.Refused)) return fail(`the runner or the verifier broke: ${error}`);
    given = placeOf(error.code, error.at);
  }
  return given === expected
    ? { file, name, result: "pass" }
    : fail(`expected ${expected}\n     got ${given}`);
}

/** Every case of one vector file. Throws for a file it does not know, or one with no case. */
export async function runFile(file: string, text: string): Promise<Verdict[]> {
  const document = new Members(parseVectors(text));
  if (document.string("format") !== "mendari.log-vectors/1" || document.string("file") !== file)
    throw new Error(`${file}: not a vector file of this name`);
  if (document.has("leaf_hash_rule") && document.string("leaf_hash_rule") !== LEAF_HASH_RULE)
    throw new Error(`${file}: another rule for its leaves' hashes`);
  const verdicts =
    file === "tree-sumdb" ? await runSumdb(document) : await runCases(file, document);
  document.done();
  if (verdicts.length === 0) throw new Error(`${file}: no case`);
  return verdicts;
}

async function runCases(file: string, document: Members): Promise<Verdict[]> {
  const runner = RUNNERS[file];
  if (runner === undefined) throw new Error(`${file}: a vector file no runner reads`);
  const cases = document.list("cases") as Case[];
  const valid = new Set(cases.filter((held) => held.output !== undefined).map(({ name }) => name));
  const verdicts: Verdict[] = [];
  for (const given of cases) {
    const read = async () => {
      const held = new Members(given);
      held.string("name");
      if (held.has("from") && !valid.has(held.string("from")))
        throw new Error("it changes no valid case");
      const wanted = wantedOf(held, () => held.any("output"));
      const input = new Members(held.any("input"));
      const check = await runner(input);
      input.done();
      held.done();
      return { wanted, check };
    };
    verdicts.push(await judged(file, given.name, read));
  }
  return verdicts;
}

/** Go's roots and proofs: each root recomputed, each proof verified against Go's roots. */
async function runSumdb(document: Members): Promise<Verdict[]> {
  const verdicts: Verdict[] = [];
  const add = async (name: string, output: unknown, check: Check): Promise<void> => {
    verdicts.push(await judged("tree-sumdb", name, async () => ({ wanted: { output }, check })));
  };
  const roots = document.any("roots") as Record<string, string>;
  const rootOf = (size: bigint): log.Bytes => {
    const root = roots[`${size}`];
    if (root === undefined) throw new Error(`no root of size ${size}`);
    return decoded(log.fromHex, root);
  };
  const path = (held: Members): log.Bytes[] =>
    held.strings("path").map((hash) => decoded(log.fromHex, hash));
  for (const [size, root] of Object.entries(roots).reverse())
    await add(`root of ${size}`, root, () => ruleRoot(BigInt(size)));
  for (const { index, size, proof } of document.each("inclusion", (held) => ({
    index: held.whole("index"),
    size: held.whole("size"),
    proof: path(held),
  }))) {
    await add(`leaf ${index} of ${size}`, null, async () => {
      const leafHash = await log.leafHash(u64(index));
      await log.verifyInclusion({ index, size, leafHash, proof, root: rootOf(size) });
      return null;
    });
  }
  for (const { first, second, proof } of document.each("consistency", (held) => ({
    first: held.whole("first"),
    second: held.whole("second"),
    proof: path(held),
  }))) {
    await add(`${first} to ${second}`, null, async () => {
      const [firstRoot, secondRoot] = [rootOf(first), rootOf(second)];
      await log.verifyConsistency({ first, second, proof, firstRoot, secondRoot });
      return null;
    });
  }
  return verdicts;
}

/** One export directory and what its `expect.json` says of it. */
export const runLog = (name: string, expect: string, files: log.ExportFiles): Promise<Verdict> =>
  judged("logs", name, async () => {
    const held = new Members(parseVectors(expect));
    const entry = await held.entry();
    const wanted = wantedOf(held, () => {
      if (held.any("valid") !== true) throw new Error("neither valid nor an error");
      return {
        leaves: held.whole("leaves"),
        heads: held.whole("heads"),
        streams: held.whole("streams"),
      };
    });
    held.done();
    return { wanted, check: async () => log.verifyDirectory(files, entry) };
  });
