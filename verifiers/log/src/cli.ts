#!/usr/bin/env node
// SPDX-License-Identifier: Apache-2.0
// The verifier's command line, in Node only. It prints a result, a code and a place, and nothing of
// what it read: no payload, no salt, no key.
import { stat } from "node:fs/promises";
import { parseArgs } from "node:util";

import {
  type Bytes,
  fromBase64Url,
  type GivenAnswer,
  MAX_LOG_KEYS,
  MAX_RECEIPT,
  parseTrustEntry,
  Refused,
  type Route,
  ROUTES,
  type TrustEntry,
  Unsupported,
  verifyDirectory,
  verifyLogKeys,
  verifyReceipt,
} from "./index.js";
import { directoryFiles, readRegular } from "./node-files.js";

// Node itself exits with 1 (an error nothing caught, a build that is not there) and with other small
// numbers: a verdict has one Node never gives.
const VALID = 0;
const MISUSED = 2;
const REFUSED = 20;
const UNSUPPORTED = 21;

const MAX_ENTRY = 64 * 1_024; // two keys of the longest kind take 6 KiB
const MAX_ANSWER = 256 * 1_024 * 1_024; // the specification gives an answer no cap
const MAX_SALT = 64; // 43 characters and a line's end

const USAGE = `usage:
  cli.js verify-dir <export directory> --entry <trust entry>
  cli.js verify-receipt <receipt> --entry <trust entry> [--log-keys <file>]
         [--pending <receipt>] [--answer <file> --route <route> [--salt-file <file>]]

Every argument but the route is a regular file (no pipe) or a folder, and each option is given
once. A trust entry is
{"origin": ..., "kind": "engine" or "registry", "from": ..., "keys": [...]}. A route is one of
${ROUTES.map((route) => `  "${route}"`).join("\n")}
exit: ${VALID} valid, ${MISUSED} misused or not readable, ${REFUSED} refused, ${UNSUPPORTED} not decided (an ML-DSA-65 signature)`;

/** The command was not given what it needs: no verdict on any log. */
class Misused extends Error {}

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

async function verifyDir(folder: string, entry: TrustEntry): Promise<string> {
  const found = await stat(folder).catch(() => undefined);
  if (found?.isDirectory() !== true) throw new Misused("the export directory is no folder");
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

type Options = Partial<
  Record<"entry" | "log-keys" | "pending" | "answer" | "route" | "salt-file", string>
>;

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

function parsedArgs(args: string[]): { values: Options; positionals: string[] } {
  const option = { type: "string" } as const;
  let parsed;
  try {
    parsed = parseArgs({
      args,
      allowPositionals: true,
      tokens: true,
      options: {
        entry: option,
        "log-keys": option,
        pending: option,
        answer: option,
        route: option,
        "salt-file": option,
      },
    });
  } catch {
    throw new Misused("an option there is not, or one with no value");
  }
  // `parseArgs` keeps the last of two and says nothing, of the trust entry too.
  const given = parsed.tokens.flatMap((token) => (token.kind === "option" ? [token.name] : []));
  if (new Set(given).size < given.length) throw new Misused("an option given twice");
  return parsed;
}

async function run(args: readonly string[]): Promise<string> {
  const [command, ...rest] = args;
  const { values: options, positionals } = parsedArgs(rest);
  const [path, ...more] = positionals;
  if (command !== "verify-dir" && command !== "verify-receipt")
    throw new Misused("no such command");
  if (path === undefined || more.length > 0) throw new Misused("one path to verify");
  if (command === "verify-dir" && Object.keys(options).some((name) => name !== "entry")) {
    throw new Misused("verify-dir takes --entry alone");
  }
  const entry = await entryOf(options.entry);
  return command === "verify-dir" ? verifyDir(path, entry) : verifyOneReceipt(path, entry, options);
}

try {
  console.log(await run(process.argv.slice(2)));
  process.exitCode = VALID;
} catch (error) {
  if (error instanceof Refused) {
    console.log(`refused: ${error.message}`);
    process.exitCode = REFUSED;
  } else if (error instanceof Unsupported) {
    console.error(`NOT VERIFIED: ${error.message}`);
    process.exitCode = UNSUPPORTED;
  } else if (error instanceof Misused) {
    console.error(`${error.message}\n\n${USAGE}`);
    process.exitCode = MISUSED;
  } else {
    const code = error instanceof Error && "code" in error ? ` (${String(error.code)})` : "";
    console.error(`NOT VERIFIED: the check could not be finished${code}`);
    process.exitCode = MISUSED;
  }
}
