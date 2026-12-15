// SPDX-License-Identifier: Apache-2.0
// Files on disk, and an export directory among them. In Node only. Whoever made the files may be who
// is checked: nothing is read that is no regular file, nor more of one than its check needs.
import { constants } from "node:fs";
import { type FileHandle, lstat, open, rename, stat, unlink } from "node:fs/promises";
import { basename, dirname, join } from "node:path";

import type { Bytes } from "./bytes.js";
import type { ExportFiles } from "./directory.js";

const PART = 64 * 1_024;

// A path that leads nowhere, a loop of links among them.
const MISSING: ReadonlySet<unknown> = new Set(["ENOENT", "ENOTDIR", "ELOOP"]);
const isMissing = (error: unknown): boolean =>
  error instanceof Error && "code" in error && MISSING.has(error.code);

/** A regular file and its length. `null`: there is no file there, or what is there is a folder, a
 * pipe, a device or a socket, whose reading might never end. A file that cannot be read throws. */
async function openRegular(path: string): Promise<{ file: FileHandle; size: number } | null> {
  try {
    if (!(await stat(path)).isFile()) return null;
    // Asked again of what was opened, which may have been put there since: hence no blocking.
    const file = await open(path, constants.O_RDONLY | constants.O_NONBLOCK);
    const found = await file.stat();
    if (found.isFile()) return { file, size: found.size };
    await file.close();
    return null;
  } catch (error) {
    if (isMissing(error)) return null;
    throw error;
  }
}

/** The bytes of a regular file, or its first `most + 1` where it is longer than `most`. */
export async function readRegular(path: string, most: number): Promise<Bytes | null> {
  const opened = await openRegular(path);
  if (opened === null) return null;
  const { file, size } = opened;
  try {
    const bytes = new Uint8Array(Math.min(size, most + 1));
    let length = 0;
    while (length < bytes.length) {
      const { bytesRead } = await file.read(bytes, length, bytes.length - length, length);
      if (bytesRead === 0) break;
      length += bytesRead;
    }
    return length === bytes.length ? bytes : bytes.slice(0, length);
  } finally {
    await file.close();
  }
}

/** The bytes of a regular file in parts, each read when it is asked for, to the length the file had
 * when it was opened: one that grows as fast as it is read still ends. */
async function* partsOf(path: string): AsyncGenerator<Bytes> {
  const opened = await openRegular(path);
  if (opened === null) return;
  const { file, size } = opened;
  try {
    for (let at = 0; at < size;) {
      const part = new Uint8Array(Math.min(PART, size - at));
      const { bytesRead } = await file.read(part, 0, part.length, at);
      if (bytesRead === 0) return;
      at += bytesRead;
      yield part.subarray(0, bytesRead);
    }
  } finally {
    await file.close();
  }
}

/** The files of `folder`. */
export const directoryFiles = (folder: string): ExportFiles => ({
  read: (path, most) => readRegular(join(folder, path), most),
  parts: (path) => partsOf(join(folder, path)),
});

/** Whether nothing at all is at `path`: a link that leads nowhere is something. */
export async function isAbsent(path: string): Promise<boolean> {
  try {
    await lstat(path);
    return false;
  } catch (error) {
    if (error instanceof Error && "code" in error && error.code === "ENOENT") return true;
    throw error;
  }
}

/** Writes a file whole or not at all: beside its name, on stable storage, then renamed over it. Its
 * owner alone may read it. */
export async function writeWhole(path: string, bytes: Uint8Array): Promise<void> {
  const folder = dirname(path);
  const beside = join(folder, `.${basename(path)}.${crypto.randomUUID()}`);
  const file = await open(beside, "wx", 0o600);
  try {
    try {
      await file.writeFile(bytes);
      await file.sync();
    } finally {
      await file.close();
    }
    await rename(beside, path);
  } catch (error) {
    await unlink(beside).catch(() => undefined); // what went wrong is `error`
    throw error;
  }
  const held = await open(folder, constants.O_RDONLY);
  try {
    await held.sync();
  } finally {
    await held.close();
  }
}
