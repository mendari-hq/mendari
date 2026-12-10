// SPDX-License-Identifier: Apache-2.0
// Files on disk, and an export directory among them. In Node only. Whoever made the files may be who
// is checked: nothing is read that is no regular file, nor more of one than its check needs.
import { constants } from "node:fs";
import { open, stat } from "node:fs/promises";
import { join } from "node:path";

import type { Bytes } from "./bytes.js";
import type { ReadFile } from "./directory.js";

/** What is read of a file the specification gives no cap (`heads.jsonl`, an answer). */
const MOST = 2 ** 30;

/** A file this reader does not read whole. It says nothing of the log. */
export class TooLong extends Error {
  override readonly name = "TooLong";
  readonly code = "a file past 1 GiB";
}

// A path that leads nowhere, a loop of links among them.
const MISSING: ReadonlySet<unknown> = new Set(["ENOENT", "ENOTDIR", "ELOOP"]);
const isMissing = (error: unknown): boolean =>
  error instanceof Error && "code" in error && MISSING.has(error.code);

/** The bytes of a regular file, or its first `most + 1` where it is longer than `most`. `null`:
 * there is no file there, or what is there is a folder, a pipe, a device or a socket, whose reading
 * might never end. A file that cannot be read throws. */
export async function readRegular(path: string, most?: number): Promise<Bytes | null> {
  try {
    if (!(await stat(path)).isFile()) return null;
    // Asked again of what was opened, which may have been put there since: hence no blocking.
    const file = await open(path, constants.O_RDONLY | constants.O_NONBLOCK);
    try {
      const found = await file.stat();
      if (!found.isFile()) return null;
      if (most === undefined && found.size > MOST) throw new TooLong();
      const bytes = new Uint8Array(Math.min(found.size, (most ?? MOST) + 1));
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
  } catch (error) {
    if (isMissing(error)) return null;
    throw error;
  }
}

/** Reads the files of `folder`. Only where there is no file is it `null`: one that cannot be read
 * says nothing of the log, and throws. */
export const directoryReader =
  (folder: string): ReadFile =>
  (path, most) =>
    readRegular(join(folder, path), most);
