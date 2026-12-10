# The log's second verifier

A verifier of Mendari's log, `mendari.log/1`, in TypeScript. It was written from the
[specification](../../docs/spec/log.md) and its [test vectors](../../tests/vectors/log/README.md)
alone, and shares no code with the verifier in Python: where the two disagree, one of them or the
page is wrong. Keep it so: change it from the page, never from the Python.
`tests/test_log_verifiers_apart.py` holds what a machine can of that.

Hashes and Ed25519 are WebCrypto's (`crypto.subtle`), and JSON is read by a parser of its own
(`src/json.ts`), which keeps each number as it was written. The points of an Ed25519 signature that
section 7.2 refuses are refused here first, since libraries differ. ML-DSA-65 is its one runtime
dependency's ([below](#its-one-library)).

## Run it

Node 24.

```bash
npm ci
npm run typecheck
npm test                                  # builds, then every vector in Node
npx playwright install chromium           # once
npm run test:browser                      # builds, then the same module over them in Chromium
```

```bash
npm run build
node dist/src/cli.js verify-dir <export directory> --entry <trust entry>
node dist/src/cli.js verify-receipt <receipt> --entry <trust entry> \
  [--log-keys <file>] [--pending <receipt>] [--answer <file> --route <route> [--salt-file <file>]]
```

A trust entry is a JSON file, `{"origin", "kind", "from", "keys"}`. It comes from you, never from the
log that is checked: one in another form is your mistake, and has no code of the specification's.
Each option is given once.

| Exit | Meaning |
|---|---|
| 0 | Valid |
| 2 | Misused, a file that cannot be read, or a check that could not be finished: no verdict |
| 20 | Refused: the code of the specification's section 11, and the leaf index or head size where it applies |

Any other is Node's own (1 where the build is missing, say), and no verdict. Only 0 is valid.

Files are read as ones their maker may have made to hurt: a pipe, a device or a folder is no file,
and no more of a file is read than its check needs. So an export with a pipe for its `checkpoint` is
refused as one with no `checkpoint`. `heads.jsonl` is read in parts: no further than the first line
past its cap, and nothing of it is kept but heads that were verified. The specification gives an
answer no cap: one past 256 MiB is no verdict.

It prints no payload, salt or key. `verify-receipt` keeps nothing between two runs, so it compares
the receipt's head with no earlier one (section 10.3): a program does, with `receiptStep`.

## Its one library

ML-DSA-65 signatures are verified by [`@noble/post-quantum`](https://github.com/paulmillr/noble-post-quantum)
0.7.1 (MIT). Of `src/`, `mldsa65.ts` alone imports it; the tests also sign with it. npm installs three
more with it, by the same author and under the same licence, at the exact versions it names:
`@noble/hashes` and `@noble/curves`, of which it loads SHAKE and the number-theoretic transform, and
`@noble/ciphers`, of which this verifier loads nothing.

- **Not independently audited**, by its own README: 0.6.1 was audited by its own author. The same
  READMEs name outside audits of `@noble/hashes` (1.0.0) and `@noble/curves` (2.3.0, and parts of
  earlier ones), not of the versions here.
- **What was checked** (2026-12-10): npm's signatures and build provenance of the four; the code that
  a verification runs; Wycheproof's 210 ML-DSA-65 verification tests and NIST's 15 (ACVP, the
  external interface, pure), each answered rightly in Node and in Chromium, nine of them (a key or a
  context of a wrong length) by an error; and 20,000 signatures, most of them changed, on which it
  agreed with OpenSSL and with mldsa-native.
- **What it does with bad input.** A malformed signature gives `false`, which is `signature` here. A
  key of another length throws; parsing has refused it before. It writes to none of the bytes given.
- **What it costs.** About 2.4 ms a signature (Node 24, on a busy laptop), some 25 times what the
  Python verifier's OpenSSL takes: 17 s for an export of 5,000 heads that both keys signed. 0.8.0
  says it is about ten times faster; it was two days old when this was chosen.
- **Why not WebCrypto's.** Node 24 and Chromium have ML-DSA-65 and gave every one of those answers.
  But Node calls it experimental, has it from 24.7 and only where it is built with OpenSSL 3.5 or
  later: elsewhere a log that an ML-DSA-65 key signs could not be checked at all. Once Node calls it
  stable, it can take the library's place.

To move to another version, read what changed in that code, and run the tests: the known answers are
there for it.

## What it does not do yet

**The hosted store's organization bundles** (section 8.2), which no vector covers.

## Its tests

Every vector is run strictly: a code at another place, or a file, a form or a member that the runner
(`test/cases.ts`) does not know, fails. `test/own.ts` holds only what no vector can: how WebCrypto and
a reader of files are asked, a caller's buffers and mistakes, the library's answers, and trees and
lists too large to keep. Both run in Node and in Chromium; `test/files.test.ts` and `test/cli.test.ts`,
the files on disk and the command line, in Node alone. A check that a vector could hold belongs in
`tests/vectors/log/`, where any implementation is held to it, and not here.

`test/known-answers.json` is 21 of Wycheproof's tests, one or more for each way an ML-DSA-65
signature can be malformed (its length, its hints, a `z` out of range, another commitment) and for
the edges of what is valid. The file names its source, commit and licence (Apache-2.0).

## The browser

Chromium is an environment the module is tested in: a second engine's WebCrypto, strings and numbers
under the same code. `browser/index.html` is that test's page: an import map names the library's
files, so nothing is bundled, and the test answers every request, so nothing is fetched. Mendari
serves no such page, and verifying a log in a browser is not a feature of the product.
