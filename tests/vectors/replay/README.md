# Replay corpus

These vectors check `mendari audit replay` against the decisions of each
release ([ADR-0040](../../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md),
"A corpus with every release"). `scripts/replay_corpus.py` writes them. Its
`--check` mode verifies them, makes them again and replays them through the
installed command. The data is synthetic.

## Sets

- `0.5.0/` holds four records exactly as 0.5.0 stored them. They come from
  the committed observation in `tests/contracts/releases/0.5.0/decisions.json`,
  and each matches the digest its creation event chained. They predate the
  replay member, so each must read as `legacy` and exit 2. A fifth record adds
  a member to a legacy record and must be refused as `invalid`. This set is
  frozen.
- `candidate/` holds projected replay members for each arithmetic profile
  (`left64-1`, `compensated64-1`). `demo.jsonl` has the demo agent's 600 test
  cases decided live. `fixtures.jsonl` has a member whose every first ordinal
  is zero and the two pre-policy branches. `seed-0.jsonl` and `seed-2.jsonl`
  have the phase 1 trial's `filled`, `below`, `stacked` and `shadow` cases
  under the two hash seeds, whose label traversals differ.

**The candidate set is unreleased and not frozen.** No release has written a
replay member, and the bridge format is still proposed. The set is frozen
under a release's name only once that release writes members. Until then it
changes with the engine version it names.

## Expected results

`expected.json` in each set is written from the specification, never by
running the reader. Every member's historical result is its recorded
observation: `same`, or `no_policy` for a pre-policy branch. For each target
profile, the runtime differences are what the two reducers in the ADR give
over the saved traversal. The demo and fixture masses have one term and never
differ. In the trial's `filled` case only the unvisited rule's mass can
differ. In `below`, a mass on the other side of the rule's minimum also moves
the decision between AUTO and ABSTAIN. A candidate on the recorded arithmetic
must change no policy result.

`index.json` lists every file, its SHA-256 and its case ids, the revisions
the members declare and the branches and reasons they cover. The checker pins
the index's own digest. No file may hold input text, a note or a credential.
