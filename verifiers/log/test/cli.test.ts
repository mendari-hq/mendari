// SPDX-License-Identifier: Apache-2.0
// The command line: its exit codes, and that it prints no payload, salt or key.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, describe, it } from "node:test";

import { PACKAGE, VECTORS } from "./vector-files.js";

const CLI = join(PACKAGE, "dist", "src", "cli.js");
const scratch = mkdtempSync(join(tmpdir(), "log-verifier-"));
after(() => rmSync(scratch, { recursive: true }));

function run(...args: string[]): { status: number | null; stdout: string; stderr: string } {
  const { status, stdout, stderr } = spawnSync(process.execPath, [CLI, ...args], {
    encoding: "utf8",
  });
  return { status, stdout, stderr };
}

let written = 0;
function file(held: string | Uint8Array): string {
  const path = join(scratch, `${(written += 1)}`);
  writeFileSync(path, held);
  return path;
}

const logAt = (name: string): string => join(VECTORS, "logs", name);
const entryOf = (name: string): string => {
  const { entry } = JSON.parse(readFileSync(join(logAt(name), "expect.json"), "utf8")) as {
    entry: unknown;
  };
  return file(JSON.stringify(entry));
};

describe("verify-dir", () => {
  it("exits 0 for an honest log", () => {
    const { status, stdout, stderr } = run(
      "verify-dir",
      logAt("honest-271"),
      "--entry",
      entryOf("honest-271"),
    );
    assert.deepEqual([status, stderr], [0, ""]);
    assert.equal(stdout, "valid: 271 leaves, 7 heads, 3 organizations' streams\n");
  });

  it("exits 1 for a refused one, with the code and the place", () => {
    const { status, stdout } = run("verify-dir", logAt("drop"), "--entry", entryOf("drop"));
    assert.deepEqual([status, stdout], [1, "refused: fork at 100\n"]);
  });

  it("exits 3, and says so, where an ML-DSA-65 signature decides", () => {
    const { status, stdout, stderr } = run(
      "verify-dir",
      logAt("honest-two-keys"),
      "--entry",
      entryOf("honest-two-keys"),
    );
    assert.deepEqual([status, stdout], [3, ""]);
    assert.match(stderr, /^NOT VERIFIED: unsupported: an ML-DSA-65 signature/);
  });
});

interface Input {
  entry: { keys: string[] };
  receipt: string;
  answer: { route: string; body: string; salt: string };
}
const receipts = JSON.parse(readFileSync(join(VECTORS, "receipt.json"), "utf8")) as {
  cases: { name: string; input: Input }[];
};

function receiptArgs(name: string): { args: string[]; secrets: string[] } {
  const input = receipts.cases.find((held) => held.name === name)?.input;
  assert.ok(input, name);
  const { route, body, salt } = input.answer;
  const { payload } = (JSON.parse(input.receipt) as { event: { payload: string } }).event;
  const args = [
    "verify-receipt",
    file(input.receipt),
    "--entry",
    file(JSON.stringify(input.entry)),
  ];
  args.push(
    "--answer",
    file(Buffer.from(body, "base64")),
    "--route",
    route,
    "--salt-file",
    file(`${salt}\n`),
  );
  return { args, secrets: [payload, salt, ...input.entry.keys] };
}

describe("verify-receipt", () => {
  it("exits 0 for a receipt and the answer it committed to", () => {
    const { args, secrets } = receiptArgs("a receipt, the answer and its salt");
    const { status, stdout, stderr } = run(...args);
    assert.deepEqual([status, stderr], [0, ""]);
    assert.match(
      stdout,
      /^valid: leaf 1 in a head of 9, and the answer is the one it committed to/,
    );
    for (const secret of secrets) assert.ok(!stdout.includes(secret));
  });

  it("exits 1 for another answer, and shows nothing of it", () => {
    const { args, secrets } = receiptArgs("an answer changed");
    const { status, stdout, stderr } = run(...args);
    assert.deepEqual([status, stdout, stderr], [1, "refused: answer at 1\n", ""]);
    for (const secret of secrets) assert.ok(!stdout.includes(secret));
  });
});

describe("misuse", () => {
  it("exits 2, with no verdict and nothing of what was read", () => {
    const { args } = receiptArgs("a receipt, the answer and its salt");
    const folder = logAt("honest-271");
    const entry = entryOf("honest-271");
    for (const given of [
      [],
      ["verify"],
      ["verify-dir"],
      ["verify-dir", folder],
      ["verify-dir", folder, folder, "--entry", entry],
      ["verify-dir", join(folder, "none"), "--entry", entry],
      ["verify-dir", join(folder, "checkpoint"), "--entry", entry],
      ["verify-dir", folder, "--entry", join(folder, "none")],
      ["verify-dir", folder, "--entry", file('{"secret-word": 1}')],
      ["verify-dir", folder, "--entry", entry, "--pending", entry],
      ["verify-dir", folder, "--entry", entry, "--more"],
      args.slice(0, 6), // an answer with no route
      [...args.slice(0, -1), file("secret-word")],
      [...args.slice(0, 4), "--route", "POST /api/smart/decide"],
    ]) {
      const { status, stdout, stderr } = run(...given);
      assert.deepEqual([status, stdout], [2, ""], given.join(" "));
      assert.match(stderr, /usage:/);
      assert.ok(!stderr.includes("secret-word"));
    }
  });
});
