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
node dist/src/cli.js follow --entry <trust entry> --state <file> \
  [--head <note> [--proof <file>] [--log-keys <file>]] \
  [--export <export directory> [--export-proof <file>]] [--now <Unix ms>]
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
the receipt's head with no earlier one (section 10.3): a program does, with `receiptStep`, and
`follow` does for the heads of a log.

## Memory and time

`verify-dir` reads an export a tile and a bundle at a time and keeps neither, so its memory does not
follow the number of leaves. Peak resident memory, and processor time, of Node 24 on an Apple M2 Pro
that was busy with other work (2026-12-19), of exports with one head, all in one stream and, in
brackets, with 20 leaves a stream:

| Leaves | Memory | Processor time |
|---|---|---|
| 10,000 | 70 MiB (71) | 0.5 s (0.5) |
| 100,000 | 91 MiB (93) | 3.3 s (3.3) |
| 1,000,000 | 93 MiB (100) | 30 s (44) |
| 10,000,000 | 193 MiB (220) | 369 s (355) |

Most of that is Node's own and garbage not collected yet: the step up by ten million is V8 letting its
young objects take more room, up to a limit of its own, and not something kept. The ten million were
written by a script, not exported by an engine.

What it must keep, measured in Node once its garbage is collected:

| For each | Kept | Bytes |
|---|---|---|
| Tile of 256 hashes | The SHA-256 of its bytes | 32: 0.13 a leaf, 1.3 MB for ten million |
| Organization's stream | Its name, and the index of its last leaf | About 65, and the name's length |
| Head of another size | Its size, root, time and `recalls` | About 375 |
| Recalled version (a registry's log) | Its name, and its event's hash | About 150, and the name's length; more while they are sorted and hashed |

A name's length is in characters, and twice that where one of them is past U+00FF. Section 10.4's
`org_prev` check needs each stream's last index, so a log where every leaf is another organization's
takes that much a leaf: 78 bytes with names of 12 characters, 103 with 36 (a UUID) and 318 with 255,
the longest there is. For ten million such organizations that is 0.8, 1.0 and 3.2 GB.

**A file that changes while it is checked.** A tile of level 0 and every bundle are read once, and
the entries are hashed and decoded from one copy, taken before anything else is asked for. A
bundle's entries are held to the hash of the tile that the signed root was computed from, so a valid
log rests on no second reading. The tile is read again only where the two differ, which is `tiles`
whatever is read then, to say which entry is the first: one that no longer has that hash is not
believed, and the place is the bundle's first leaf. `heads.jsonl` is read twice, as section 10.4 has
every line in its form before any head is verified, and the second reading is checked whole, its
form included.

**What each step finds waits for its turn.** The leaves are read along with the entries, and the heads
held to them on the way, but what is refused first is what section 10.4 refuses first.

`test/memory.test.ts` holds what is kept for a leaf, between logs of 10,001 and 40,001, under half of
one hash, for a stream under 160 bytes, and for a head, between 500 and 5,500 of them, under 600.

## Following a log

`follow` is one client of section 10.3 that lasts from run to run. It keeps the last head it
accepted in `--state`, compares it with the head the engine serves now (`--head`) and with the
newest exported one (`--export`), and measures how long each head it accepted went without an export
that covers it. It fetches nothing: you give it files. [Following a log from
outside](../../docs/operations/log-export.md#following-a-log-from-outside) has a script that does.

| Option | What it is |
|---|---|
| `--state` | The follower's state. None there: a new client, which accepts the first head that verifies. |
| `--head` | The newest head the engine serves: its note alone, not the JSON around it. |
| `--proof` | The consistency proof between that head and the one kept, the smaller first, as `GET /api/log/proof/consistency` serves it. |
| `--log-keys` | The keys document the engine serves with the head. |
| `--export` | A folder with the export's `checkpoint` and the `log-keys.json` read after it. |
| `--export-proof` | The proof between the checkpoint and the larger of the head kept and `--head`. Needed where the checkpoint is the smaller. Where it is the larger, the proof is made from the folder's tiles if this is not given. |
| `--now` | The clock, where it is not the machine's. |

It prints a verdict, then what it measured, in milliseconds of its own clock:

```text
valid
kept: 1840213
longest uncovered: 1912044 at size 1795520
uncovered now: 61007 at size 1840213
```

- **Refusals.** `refused: <code>`, with the head's size where it has one, is printed once for the
  head and once for the export where both are refused: the export is checked whatever became of the
  head. `stale_export` is a head that waited more than an hour (section 10.3's `T`).
- **No proof.** A proof that is missing or in another form proves nothing: `consistency`.
- **A fork stays.** The two notes and the proof that show it are kept in the state, and every later
  run is `fork` until you remove the file. Copy it first: it is the evidence.
- **`rolled_back` is said once**, as section 10.3 has it, until a larger head is accepted.
- **What is measured.** A wait runs from the run that accepted a head to the run that found it
  covered, so it is never finer than the time between two runs, and says nothing of the time before
  the first of them or of heads signed between two runs. `longest uncovered` is of heads that were
  covered: one that still waits is under `uncovered now`, which shows the longest such wait.
- **The state** is JSON, its owner's alone (`0600`), each note in base64url. It is checked whole when
  it is read, and written whole or not at all. One kept under another trust entry, or out of its
  form, is exit 2 and is left as it is. It keeps the last 1,000 waits and the longest of all, and
  10,000 heads that wait: past that the first and the last are kept, and a line `not measured` counts
  those dropped. Run one `follow` at a time on a state.
- **A state that cannot be written** is exit 2, with no verdict. A refusal is still said, with exit
  20.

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
lists too large to keep. Both run in Node and in Chromium; `test/files.test.ts`, `test/cli.test.ts`
and `test/memory.test.ts`, the files on disk, the command line and the memory, in Node alone. A check that a vector could hold belongs in
`tests/vectors/log/`, where any implementation is held to it, and not here.

`test/known-answers.json` is 21 of Wycheproof's tests, one or more for each way an ML-DSA-65
signature can be malformed (its length, its hints, a `z` out of range, another commitment) and for
the edges of what is valid. The file names its source, commit and licence (Apache-2.0).

## The browser

Chromium is an environment the module is tested in: a second engine's WebCrypto, strings and numbers
under the same code. `browser/index.html` is that test's page: an import map names the library's
files, so nothing is bundled, and the test answers every request, so nothing is fetched. Mendari
serves no such page, and verifying a log in a browser is not a feature of the product.
