// SPDX-License-Identifier: Apache-2.0
// The command line: its exit codes, and that it prints no payload, salt or key.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  cpSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  truncateSync,
  writeFileSync,
} from "node:fs";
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
    timeout: 30_000, // one that waits on a pipe ends with no status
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

  it("exits 20 for a refused one, with the code and the place", () => {
    const { status, stdout } = run("verify-dir", logAt("drop"), "--entry", entryOf("drop"));
    assert.deepEqual([status, stdout], [20, "refused: fork at 100\n"]);
  });

  it("exits 2, and says so, where the check could not be finished", () => {
    const broken = "crypto.subtle.verify = () => { throw new Error('a secret') };";
    const loaded = ["--import", `data:text/javascript,${encodeURIComponent(broken)}`];
    const given = ["verify-dir", logAt("honest-271"), "--entry", entryOf("honest-271")];
    const { status, stdout, stderr } = spawnSync(process.execPath, [...loaded, CLI, ...given], {
      encoding: "utf8",
    });
    assert.deepEqual(
      [status, stdout, stderr],
      [2, "", "NOT VERIFIED: the check could not be finished\n"],
    );
  });

  it("gives no verdict's exit code where the program cannot start", () => {
    const { status } = spawnSync(process.execPath, [join(scratch, "cli.js"), "verify-dir"]);
    assert.equal(status, 1);
  });

  it("keeps nothing of a heads.jsonl that no key signed, however many lines it has", () => {
    const folder = join(scratch, "many-lines");
    cpSync(logAt("honest-271"), folder, { recursive: true });
    writeFileSync(join(folder, "heads.jsonl"), '{"note":""}\n'.repeat(1_000_000));
    const given = [CLI, "verify-dir", folder, "--entry", entryOf("honest-271")];
    // Kept, a million notes take more than this heap.
    const { status, stdout } = spawnSync(process.execPath, ["--max-old-space-size=32", ...given], {
      encoding: "utf8",
    });
    assert.deepEqual([status, stdout], [20, "refused: malformed\n"]);
  });

  it("refuses a folder whose files are pipes, devices or of any length", () => {
    const changes: ((path: string) => void)[] = [
      (path) => assert.equal(spawnSync("mkfifo", [path]).status, 0),
      (path) => symlinkSync("/dev/zero", path),
      (path) => {
        writeFileSync(path, "");
        truncateSync(path, 3 * 2 ** 30);
      },
    ];
    for (const [i, change] of changes.entries()) {
      for (const [name, codes] of [
        ["log-keys.json", ["malformed", "malformed", "too_large"]],
        ["heads.jsonl", ["malformed", "malformed", "too_large"]],
        ["checkpoint", ["malformed", "malformed", "malformed"]],
        ["tile/0/000", ["tiles", "tiles", "tiles"]],
      ] as const) {
        const folder = join(scratch, `log-${i}-${name.replaceAll("/", "-")}`);
        cpSync(logAt("honest-271"), folder, { recursive: true });
        rmSync(join(folder, name));
        change(join(folder, name));
        const { status, stdout } = run("verify-dir", folder, "--entry", entryOf("honest-271"));
        assert.deepEqual([status, stdout], [20, `refused: ${codes[i]}\n`], folder);
      }
    }
  });

  it("decides a log whose heads an ML-DSA-65 key signs too, with nothing on stderr", () => {
    for (const [name, wanted] of [
      ["honest-two-keys", [0, "valid: 31 leaves, 2 heads, 3 organizations' streams\n", ""]],
      ["stripped", [20, "refused: missing_signature at 31\n", ""]],
    ] as const) {
      const { status, stdout, stderr } = run("verify-dir", logAt(name), "--entry", entryOf(name));
      assert.deepEqual([status, stdout, stderr], wanted, name);
    }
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

  it("exits 20 for another answer, and shows nothing of it", () => {
    const { args, secrets } = receiptArgs("an answer changed");
    const { status, stdout, stderr } = run(...args);
    assert.deepEqual([status, stdout, stderr], [20, "refused: answer at 1\n", ""]);
    for (const secret of secrets) assert.ok(!stdout.includes(secret));
  });

  it("refuses a receipt, a pending one or a list of keys past its cap", () => {
    const { args } = receiptArgs("a receipt, the answer and its salt");
    const long = file("");
    truncateSync(long, 3 * 2 ** 30);
    for (const given of [
      ["verify-receipt", long, ...args.slice(2, 4)],
      [...args.slice(0, 4), "--pending", long],
      [...args.slice(0, 4), "--log-keys", long],
    ]) {
      const { status, stdout } = run(...given);
      assert.deepEqual([status, stdout], [20, "refused: too_large\n"]);
    }
  });
});

describe("misuse", () => {
  it("exits 2, with no verdict and nothing of what was read", () => {
    const { args } = receiptArgs("a receipt, the answer and its salt");
    const folder = logAt("honest-271");
    const entry = entryOf("honest-271");
    const [pipe, long] = [join(scratch, "pipe"), file("")];
    assert.equal(spawnSync("mkfifo", [pipe]).status, 0);
    truncateSync(long, 3 * 2 ** 30);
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
      ["verify-dir", folder, "--entry", join(folder, "none"), "--entry", entry],
      ["verify-dir", folder, "--entry", entry, "--entry", entry],
      ["verify-dir", folder, `--entry=${entry}`, "--entry", entry],
      [...args, "--salt-file", args.at(-1) ?? ""],
      ["verify-dir", folder, "--entry", pipe],
      ["verify-dir", folder, "--entry", "/dev/zero"],
      ["verify-dir", folder, "--entry", long],
      ["verify-dir", folder, "--entry", file(readFileSync(entry, "utf8").padEnd(65_537))],
      ["verify-dirs", folder, "--entry", entry],
      [...args.slice(0, -1), file("A".repeat(42))], // 31 bytes
      [...args.slice(0, 4), ...args.slice(-2)], // a salt with no answer
      ["verify-receipt", pipe, "--entry", entry],
      [...args.slice(0, 5), long, ...args.slice(6)],
      [...args.slice(0, -1), long],
      [...args.slice(0, -1), pipe],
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
