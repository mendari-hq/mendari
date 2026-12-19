# Replay corpus

Synthetic decision records with the results that replaying them must give
(ADR-0040, "A corpus with every release"). `scripts/replay_corpus.py --check`
verifies these files and replays every case. The CI job `policy-replay` runs it
on Python 3.11, 3.12 and 3.13.

## Sets

- `0.5.2/` is the legacy set. It holds the four decisions the released 0.5.2
  stored, exactly as stored. They come from the observation of that release in
  `tests/contracts/decisions-0.5.2.json`, and each matches the digest its creation
  event chained. They predate the replay member, so each must read as `legacy`
  and exit 2. A fifth record adds a member to a legacy record and must be
  refused as `invalid`.
- A set named by any other version was written by that release's wheel.
- `candidate/`, when it is here, holds the records this tree's own wheel writes.
  **A candidate set is unreleased and not frozen.** It is made again when what a
  record holds changes. Making a release's set removes it, and the next change
  to a record after that release makes a new one.

Every set but `candidate/` is frozen: a set that the previous release tag held
may never change.

## What a set holds

A built wheel is installed alone, with the locked dependencies. Its own engine
decides each case into a real SQLite store in PHI mode `hash`
(`scripts/replay_corpus_writer.py`), and each line here is a row's record as it
stands. Ids, times and latency are fixed. There is one folder for each
arithmetic profile: Python 3.11 writes `left64-1`, and 3.12 and 3.13 write
`compensated64-1`.

- `demo.jsonl` has the demo agent's 600 test cases.
- `fixtures.jsonl` has the decisions the demo does not reach. Between them they
  hold every reason code and cause a replay member may, every cap and both
  omission codes, `bounds` and `no_basis`. Each stop is, in some record, the
  only thing that keeps the decision from being automated, and others sit at a
  threshold's edge or hold several stops at once.
- `seed-0.jsonl` and `seed-2.jsonl` have the phase 1 trial's `filled`, `below`,
  `stacked` and `shadow` cases under the two hash seeds, whose label traversals
  differ.

The set is a sample, not a proof. It has at least one record for each code, and
not one for each combination, so a change of policy that none of these records
meets is not found here. `mendari audit replay` over an installation's own
records says what an upgrade changes there.

## Expected results

`expected.json` in each set is written from the specification, never by
running the reader. The script also names each fixture's outcome and reason
codes, and refuses a wheel that decided one otherwise. `expected.json` also holds the digest each decision's creation event
chained. Every member's historical result is its recorded observation: `same`,
or `no_policy` for a branch that ended before policy. A record with an omission
code must read as `unavailable`. For each target profile, the runtime
differences are what the two reducers in the ADR give over the saved traversal.
The demo and fixture masses have one term and never differ. In the trial's
`filled` case only the unvisited rule's mass can differ. In `below`, a mass on
the other side of the rule's minimum also moves the decision between AUTO and
ABSTAIN. A candidate on the recorded arithmetic must change no policy result.

`index.json` lists every file, its SHA-256 and its case ids, and for each set
the revisions its records declare and the branches, reasons and codes they
cover. The checker pins the index's own digest. No file may hold input text, a
note or a credential.

## Making a set

Build the wheel, then give the script an interpreter of each profile.

```
uv build --wheel --out-dir DIR
uv run python scripts/replay_corpus.py --make candidate --wheel DIR/WHEEL \
  --python 3.11 --python 3.12 --python 3.13
```

It prints the index's new digest, which `INDEX_SHA256` in the script must hold.
`--compare candidate` makes the set again and requires the same bytes. A
release's set takes the version in place of `candidate` and the wheel's
`--sha256` too. Making it replaces `candidate/`. It can be made again while the
release commit still changes, until the release's tag exists.
