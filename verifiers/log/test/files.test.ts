// SPDX-License-Identifier: Apache-2.0
// Files on disk, in Node alone: none is read that is no regular file, nor more of one than its check
// needs.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, symlinkSync, truncateSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, it } from "node:test";

import * as log from "../src/index.js";
import { directoryFiles, readRegular } from "../src/node-files.js";
import { bridge, exportOf, ORIGIN, signer } from "./made.js";

const scratch = mkdtempSync(join(tmpdir(), "log-verifier-"));
after(() => rmSync(scratch, { recursive: true }));
let folders = 0;
/** A folder of files, by their paths in it. */
function folderOf(files: Readonly<Record<string, string | Uint8Array>>): string {
  const folder = join(scratch, `${(folders += 1)}`);
  mkdirSync(folder);
  for (const [path, bytes] of Object.entries(files)) {
    mkdirSync(dirname(join(folder, path)), { recursive: true });
    writeFileSync(join(folder, path), bytes);
  }
  return folder;
}

const key = await signer();
const entry = await log.trustEntry({
  origin: ORIGIN,
  kind: "engine",
  from: 1n,
  keys: [key.text],
});
const refused = (message: string) => (error: unknown) =>
  error instanceof log.Refused && error.message === message;
const regular = join(folderOf({ file: "0123456789" }), "file");

it("a file is read to a byte past what is asked for", async () => {
  for (const [most, length] of [
    [11, 10],
    [10, 10],
    [9, 10],
    [8, 9],
    [0, 1],
  ] as const) {
    const bytes = await readRegular(regular, most);
    assert.equal(new TextDecoder().decode(bytes ?? undefined), "0123456789".slice(0, length));
  }
});

it("a folder, a pipe, a device or a link that leads nowhere is no file", async () => {
  const folder = folderOf({ "folder/file": "" });
  assert.equal(spawnSync("mkfifo", [join(folder, "pipe")]).status, 0);
  symlinkSync("/dev/zero", join(folder, "device"));
  symlinkSync("loop", join(folder, "loop"));
  symlinkSync("nowhere", join(folder, "dangling"));
  symlinkSync(regular, join(folder, "link"));
  const files = directoryFiles(folder);
  const inParts = async (name: string): Promise<number> => {
    let length = 0;
    for await (const part of files.parts(name)) length += part.length;
    return length;
  };
  for (const name of ["folder", "pipe", "device", "loop", "dangling", "none", "link/more"]) {
    assert.equal(await files.read(name, 10), null, name);
    assert.equal(await inParts(name), 0, name);
  }
  assert.equal((await files.read("link", 10))?.length, 10);
  assert.equal(await inParts("link"), 10);
});

it("a file of any length is refused by what the page says of it", async () => {
  const files = await exportOf(key, [bridge()]);
  assert.equal((await log.verifyDirectory(directoryFiles(folderOf(files)), entry)).leaves, 1n);
  for (const [path, message] of [
    ["log-keys.json", "too_large"],
    ["heads.jsonl", "too_large"],
    ["checkpoint", "malformed"],
    ["tile/0/000.p/1", "tiles"],
    ["tile/entries/000.p/1", "tiles at 0"],
  ] as const) {
    const folder = folderOf(files);
    truncateSync(join(folder, path), 2 ** 42); // sparse: it takes no room
    const check = log.verifyDirectory(directoryFiles(folder), entry);
    await assert.rejects(check, refused(message), path);
  }
});

it("a bundle holds an entry past its cap whole, so that the leaf is refused", async () => {
  const files = await exportOf(key, [bridge(), new Uint8Array(0xffff).fill(1)]);
  const check = log.verifyDirectory(directoryFiles(folderOf(files)), entry);
  await assert.rejects(check, refused("leaf at 1"));
});
