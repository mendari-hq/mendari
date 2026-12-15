#!/usr/bin/env node
// SPDX-License-Identifier: Apache-2.0
// The verifier's command line, in Node only. It prints a result, a code and a place, and nothing of
// what it read: no payload, no salt, no key.
import { stat } from "node:fs/promises";
import { parseArgs } from "node:util";

import {
  type Bytes,
  type Covered,
  exportedProof,
  type Followed,
  type Follower,
  followExport,
  followHead,
  fromBase64Url,
  type GivenAnswer,
  MAX_LOG_KEYS,
  MAX_NOTE,
  MAX_RECEIPT,
  MAX_STATE,
  newFollower,
  openGap,
  parseTrustEntry,
  readFollower,
  Refused,
  type Route,
  ROUTES,
  servedProof,
  type TrustEntry,
  verifyDirectory,
  verifyLogKeys,
  verifyReceipt,
  writeFollower,
} from "./index.js";
import { directoryFiles, isAbsent, readRegular, writeWhole } from "./node-files.js";

// Node itself exits with 1 (an error nothing caught, a build that is not there) and with other small
// numbers: a verdict has one Node never gives.
const VALID = 0;
const MISUSED = 2;
const REFUSED = 20;

const MAX_ENTRY = 64 * 1_024; // two keys of the longest kind take 6 KiB
const MAX_ANSWER = 256 * 1_024 * 1_024; // the specification gives an answer no cap
const MAX_SALT = 64; // 43 characters and a line's end
const MAX_PROOF = 64 * 1_024; // 64 hashes take 3 KiB

const USAGE = `usage:
  cli.js verify-dir <export directory> --entry <trust entry>
  cli.js verify-receipt <receipt> --entry <trust entry> [--log-keys <file>]
         [--pending <receipt>] [--answer <file> --route <route> [--salt-file <file>]]
  cli.js follow --entry <trust entry> --state <file>
         [--head <note> [--proof <file>] [--log-keys <file>]]
         [--export <export directory> [--export-proof <file>]] [--now <Unix ms>]

Every argument but the route and the time is a regular file (no pipe) or a folder,
and each option is given once. Only a follow's state may not be there yet. A trust entry is
{"origin": ..., "kind": "engine" or "registry", "from": ..., "keys": [...]}. A route is one of
${ROUTES.map((route) => `  "${route}"`).join("\n")}
exit: ${VALID} valid, ${MISUSED} misused or not readable, ${REFUSED} refused`;

/** The command was not given what it needs: no verdict on any log. */
class Misused extends Error {}

interface Verdict {
  readonly text: string | undefined;
  readonly exit: number;
}

/** Its bytes, or its first `most + 1` where it is longer, which the check of it refuses. */
async function file(path: string, what: string, most: number): Promise<Bytes> {
  let bytes;
  try {
    bytes = await readRegular(path, most);
  } catch {
    throw new Misused(`${what} cannot be read`);
  }
  if (bytes === null) throw new Misused(`${what} is no file`);
  return bytes;
}

async function entryOf(path: string | undefined): Promise<TrustEntry> {
  if (path === undefined) throw new Misused("--entry is needed: the verifier trusts nothing else");
  const bytes = await file(path, "the trust entry", MAX_ENTRY);
  if (bytes.length > MAX_ENTRY) throw new Misused("the trust entry is too long");
  try {
    return await parseTrustEntry(bytes);
  } catch (error) {
    if (error instanceof RangeError) throw new Misused("the trust entry is not in its form");
    throw error;
  }
}

async function folderAt(path: string): Promise<void> {
  const found = await stat(path).catch(() => undefined);
  if (found?.isDirectory() !== true) throw new Misused("the export directory is no folder");
}

async function verifyDir(folder: string, entry: TrustEntry): Promise<string> {
  await folderAt(folder);
  const { leaves, heads, streams } = await verifyDirectory(directoryFiles(folder), entry);
  return `valid: ${leaves} leaves, ${heads} heads, ${streams} organizations' streams`;
}

async function saltIn(path: string): Promise<Bytes> {
  const bytes = await file(path, "the salt", MAX_SALT);
  const written = new TextDecoder().decode(bytes).replace(/\r?\n$/, "");
  let salt;
  try {
    salt = fromBase64Url(written);
  } catch {
    throw new Misused("the salt is not base64url");
  }
  if (salt.length !== 32) throw new Misused("the salt is not 32 bytes");
  return salt;
}

const VERIFY_OPTIONS = [
  "entry",
  "log-keys",
  "pending",
  "answer",
  "route",
  "salt-file",
] as const;
const FOLLOW_OPTIONS = [
  "entry",
  "state",
  "head",
  "proof",
  "log-keys",
  "export",
  "export-proof",
  "now",
] as const;

type Options = Partial<Record<(typeof VERIFY_OPTIONS | typeof FOLLOW_OPTIONS)[number], string>>;

async function answerOf(options: Options): Promise<GivenAnswer | undefined> {
  const { answer, route, "salt-file": salt } = options;
  if (answer === undefined) {
    if (route !== undefined || salt !== undefined)
      throw new Misused("--route and --salt-file go with --answer");
    return undefined;
  }
  const known: Route | undefined = ROUTES.find((held) => held === route);
  if (known === undefined)
    throw new Misused("--answer needs --route, one whose answers can be checked");
  const body = await file(answer, "the answer", MAX_ANSWER);
  if (body.length > MAX_ANSWER) throw new Misused("the answer is too long");
  return salt === undefined
    ? { route: known, body }
    : { route: known, body, salt: await saltIn(salt) };
}

async function verifyOneReceipt(
  path: string,
  entry: TrustEntry,
  options: Options,
): Promise<string> {
  const receipt = await file(path, "the receipt", MAX_RECEIPT);
  const { pending, "log-keys": logKeys } = options;
  const answer = await answerOf(options);
  const given = {
    ...(pending === undefined
      ? {}
      : { pending: await file(pending, "the pending receipt", MAX_RECEIPT) }),
    ...(answer === undefined ? {} : { answer }),
  };
  const listed =
    logKeys === undefined ? undefined : await file(logKeys, "the log's keys", MAX_LOG_KEYS);
  const introductions = listed === undefined ? [] : await verifyLogKeys(listed, entry);
  const { index, head } = await verifyReceipt(receipt, { entry, introductions }, given);
  const checked = answer === undefined ? "" : ", and the answer is the one it committed to";
  return `valid: leaf ${index} in a head of ${head.size}${checked} (no earlier head was compared)`;
}

/** What a follower prints: sizes and times, and nothing else of what it read. */
function followed(follower: Follower, clock: bigint, refusals: readonly Refused[]): string {
  const shown = (gap: Covered | null): string =>
    gap === null ? "none" : `${gap.ms} at size ${gap.size}`;
  return [
    ...(refusals.length === 0 ? ["valid"] : refusals.map(({ message }) => `refused: ${message}`)),
    `kept: ${follower.client.kept?.head.size ?? "none"}`,
    `longest uncovered: ${shown(follower.longest)}`,
    `uncovered now: ${shown(openGap(follower, clock))}`,
    ...(follower.unmeasured === 0n ? [] : [`not measured: ${follower.unmeasured} heads`]),
  ].join("\n");
}

async function stateIn(path: string, entry: TrustEntry): Promise<Follower> {
  if (await isAbsent(path)) return newFollower(entry);
  try {
    return await readFollower(await file(path, "the state", MAX_STATE), entry);
  } catch (error) {
    if (error instanceof RangeError) throw new Misused(`${error.message}: it was left as it is`);
    throw error;
  }
}

function clockOf(now: string | undefined): bigint {
  if (now === undefined) return BigInt(Date.now());
  if (!/^(?:0|[1-9][0-9]{0,17})$/.test(now)) throw new Misused("--now is whole milliseconds");
  return BigInt(now);
}

/** One run of a client that lasts (section 10.3): its state is read, stepped and written back. */
async function follow(entry: TrustEntry, options: Options): Promise<Verdict> {
  const { state: path, head, "log-keys": logKeys, export: folder } = options;
  if (path === undefined) throw new Misused("--state is needed: where the head kept is");
  if (head === undefined && folder === undefined)
    throw new Misused("a head, an export or both to follow");
  if (head === undefined && (options.proof !== undefined || logKeys !== undefined))
    throw new Misused("--proof and --log-keys go with --head");
  if (folder === undefined && options["export-proof"] !== undefined)
    throw new Misused("--export-proof goes with --export");
  const clock = clockOf(options.now);
  const proofIn = async (given: string | undefined): Promise<readonly Bytes[]> =>
    given === undefined ? [] : servedProof(await file(given, "the proof", MAX_PROOF));
  const served =
    head === undefined
      ? undefined
      : {
          note: await file(head, "the head", MAX_NOTE),
          clock,
          proof: await proofIn(options.proof),
          ...(logKeys === undefined
            ? {}
            : { logKeys: await file(logKeys, "the log's keys", MAX_LOG_KEYS) }),
        };
  if (folder !== undefined) await folderAt(folder);

  let follower = await stateIn(path, entry);
  const before = writeFollower(follower);
  const refusals: Refused[] = [];
  const take = (step: Followed): void => {
    follower = step.follower;
    if (step.refused !== undefined) refusals.push(step.refused);
  };
  if (served !== undefined) take(await followHead(follower, served));
  // Whatever became of the head, or an engine that serves a bad one would put `stale_export` off.
  // A fork alone ends everything.
  if (folder !== undefined && (served === undefined || follower.client.fork === null)) {
    const files = directoryFiles(folder);
    // The checkpoint first: the keys read after it cover it (section 8.2).
    const note = (await files.read("checkpoint", MAX_NOTE)) ?? new Uint8Array();
    const listed = (await files.read("log-keys.json", MAX_LOG_KEYS)) ?? new Uint8Array();
    const kept = follower.client.kept?.head.size;
    const proof =
      options["export-proof"] !== undefined
        ? await proofIn(options["export-proof"])
        : kept === undefined
          ? []
          : await exportedProof(files, note, kept);
    take(await followExport(follower, { note, clock, proof, logKeys: listed }));
  }

  const isRefused = refusals.length > 0;
  const text = followed(follower, clock, refusals);
  const after = writeFollower(follower);
  if (Buffer.compare(before, after) !== 0) {
    try {
      await writeWhole(path, after);
    } catch {
      // What was refused is said all the same: the state that shows it may be lost.
      console.error("NOT KEPT: the state could not be written");
      return { text: isRefused ? text : undefined, exit: isRefused ? REFUSED : MISUSED };
    }
  }
  return { text, exit: isRefused ? REFUSED : VALID };
}

function parsedArgs(
  args: string[],
  takes: readonly (keyof Options)[],
): { values: Options; positionals: string[] } {
  const option = { type: "string" } as const;
  let parsed;
  try {
    parsed = parseArgs({
      args,
      allowPositionals: true,
      tokens: true,
      options: Object.fromEntries(takes.map((name) => [name, option])),
    });
  } catch {
    throw new Misused("an option there is not, or one with no value");
  }
  // `parseArgs` keeps the last of two and says nothing, of the trust entry too.
  const given = parsed.tokens.flatMap((token) => (token.kind === "option" ? [token.name] : []));
  if (new Set(given).size < given.length) throw new Misused("an option given twice");
  return parsed;
}

async function run(args: readonly string[]): Promise<Verdict> {
  const [command, ...rest] = args;
  if (command === "follow") {
    const { values, positionals } = parsedArgs(rest, FOLLOW_OPTIONS);
    if (positionals.length > 0) throw new Misused("follow takes options alone");
    return follow(await entryOf(values.entry), values);
  }
  const { values: options, positionals } = parsedArgs(rest, VERIFY_OPTIONS);
  const [path, ...more] = positionals;
  if (command !== "verify-dir" && command !== "verify-receipt")
    throw new Misused("no such command");
  if (path === undefined || more.length > 0) throw new Misused("one path to verify");
  if (command === "verify-dir" && Object.keys(options).some((name) => name !== "entry")) {
    throw new Misused("verify-dir takes --entry alone");
  }
  const entry = await entryOf(options.entry);
  const text = await (command === "verify-dir"
    ? verifyDir(path, entry)
    : verifyOneReceipt(path, entry, options));
  return { text, exit: VALID };
}

try {
  const { text, exit } = await run(process.argv.slice(2));
  if (text !== undefined) console.log(text);
  process.exitCode = exit;
} catch (error) {
  if (error instanceof Refused) {
    console.log(`refused: ${error.message}`);
    process.exitCode = REFUSED;
  } else if (error instanceof Misused) {
    console.error(`${error.message}\n\n${USAGE}`);
    process.exitCode = MISUSED;
  } else {
    const code = error instanceof Error && "code" in error ? ` (${String(error.code)})` : "";
    console.error(`NOT VERIFIED: the check could not be finished${code}`);
    process.exitCode = MISUSED;
  }
}
