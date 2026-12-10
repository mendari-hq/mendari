# The log's second verifier

A verifier of Mendari's log, `mendari.log/1`, in TypeScript. It was written from the
[specification](../../docs/spec/log.md) and its [test vectors](../../tests/vectors/log/README.md)
alone, and shares no code with the verifier in Python: where the two disagree, one of them or the
page is wrong. Keep it so: change it from the page, never from the Python.
`tests/test_log_verifiers_apart.py` holds what a machine can of that.

It has no runtime dependency. Hashes and Ed25519 are WebCrypto's (`crypto.subtle`), and JSON is
read by a parser of its own (`src/json.ts`), which keeps each number as it was written.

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
log that is checked. Each option is given once.

| Exit | Meaning |
|---|---|
| 0 | Valid |
| 2 | Misused, or a file that cannot be read: no verdict |
| 20 | Refused: the code of the specification's section 11, and the leaf index or head size where it applies |
| 21 | Not decided: the result rests on an ML-DSA-65 signature |

Any other is Node's own (1 where the build is missing, say), and no verdict. Only 0 is valid.

Files are read as ones their maker may have made to hurt: a pipe, a device or a folder is no file,
and no more of a file is read than its check needs. So an export with a pipe for its `checkpoint` is
refused as one with no `checkpoint`. The specification gives `heads.jsonl` and an answer no cap: one
past 1 GiB is no verdict.

It prints no payload, salt or key. `verify-receipt` keeps nothing between two runs, so it compares
the receipt's head with no earlier one (section 10.3): a program does, with `receiptStep`.

## What it does not do yet

**ML-DSA-65 signatures.** Their keys and lines are parsed and held to their forms, and a head that
lacks one its trust entry requires is refused. The signature itself is not verified until a library
is chosen (phase 1b of `notes/plans/e5-log.md`): such a check throws `Unsupported`, which is neither
valid nor a refusal. The vectors it cannot run for that reason are named in `test/not-yet-run.json`,
and a test fails if one that could run is listed or one that cannot is not.

**The hosted store's organization bundles** (section 8.2), which no vector covers.

## Cases the vectors do not have yet

`test/more-cases.ts` makes cases in the vectors' form for checks that no vector holds, and both test
runs run them. They belong in `tests/vectors/log/`, where any implementation is held to them: one that
a vector file gains is taken out here.

## The browser

Chromium is an environment the module is tested in: a second engine's WebCrypto, strings and numbers
under the same code. `browser/index.html` is that test's page. Mendari serves no such page, and
verifying a log in a browser is not a feature of the product.
