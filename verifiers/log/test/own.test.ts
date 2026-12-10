// SPDX-License-Identifier: Apache-2.0
// What no vector can hold (own.ts), in Node.
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { it } from "node:test";

import { OWN } from "./own.js";
import { VECTORS } from "./vector-files.js";

const read = (file: string): string => readFileSync(join(VECTORS, `${file}.json`), "utf8");
for (const [name, run] of Object.entries(OWN)) it(name, async () => run(read));
