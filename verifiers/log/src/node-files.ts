// SPDX-License-Identifier: Apache-2.0
// An export directory on disk. In Node only.
import { readFile } from "node:fs/promises";
import { join } from "node:path";

import type { ReadFile } from "./directory.js";

const isMissing = (error: unknown): boolean =>
  error instanceof Error &&
  "code" in error &&
  (error.code === "ENOENT" || error.code === "ENOTDIR");

/** Reads the files of `folder`. Only a file that is not there is `null`: one that cannot be read
 * says nothing of the log, and throws. */
export const directoryReader =
  (folder: string): ReadFile =>
  async (path) => {
    try {
      return new Uint8Array(await readFile(join(folder, path)));
    } catch (error) {
      if (isMissing(error)) return null;
      throw error;
    }
  };
