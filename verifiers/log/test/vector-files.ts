// SPDX-License-Identifier: Apache-2.0
// The vectors on disk: the one path outside this folder that anything here reads. npm runs every
// script from this folder, which both test runs start from.
import { readdirSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

export const PACKAGE = process.cwd();
export const VECTORS = resolve(PACKAGE, "../../tests/vectors/log");

/** The vector files' names, with no extension, and the export directories' names. */
export function listed(): { files: string[]; logs: string[] } {
  const files: string[] = [];
  let logs: string[] = [];
  for (const held of readdirSync(VECTORS, { withFileTypes: true })) {
    if (held.name === "README.md") continue;
    if (held.isFile() && held.name.endsWith(".json")) files.push(held.name.slice(0, -5));
    else if (held.isDirectory() && held.name === "logs") logs = readdirSync(join(VECTORS, "logs"));
    else throw new Error(`${held.name}: neither a vector file nor the logs`);
  }
  return { files: files.sort(), logs: logs.sort() };
}

/** The cases this verifier cannot run yet, by file: each needs an ML-DSA-65 signature verified. */
export function notYetRun(): Record<string, string[]> {
  const path = join(PACKAGE, "test", "not-yet-run.json");
  return JSON.parse(readFileSync(path, "utf8")) as Record<string, string[]>;
}
