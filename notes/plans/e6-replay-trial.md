# E6 phase 1 offline replay trial

**Statement 7 remains open.** This local trial started at `fd1c3ea2` and ran
at `7cea998d` on 2026-12-13 UTC. The development reader recognizes the proposed
test members under its existing 0.5.1 identifier. The engine still writes `/5`. The trial
produces no release vectors and provides no evidence that a release emitted
these members. It leaves production 0.5.0 untouched.

## Two populations

The [trial](../../tests/support/e6_replay_trial.py) makes four synthetic
decisions in a fresh in-memory SQLite store with hash-mode retention, fixed
clocks and seeded ids. A local provider supplies the operands, proposals and
output. The actual decision path fills missing scores, checks proposals, runs
the policy and writes the rows. The fixture borrows the demo's action and output
declarations and uses a synthetic identity.

- **Stored rows.** The trial checks the writer on each creation event and its
  digest of the original record bytes. All 24 rows across six source runs lacked
  a replay member. The real document reader returned `legacy`, exit 2, with no
  candidate. **Zero of 24 were replayed.** Each target comparison checks the
  same four source rows again.
- **Proposed members.** The existing [demo projection](../../tests/support/replay_demo.py)
  uses the live answers, judgment and policy trace. A temporary typed view uses
  the proposed envelope's agreement check to catch mispaired rows. It is never
  serialized or counted. Only detached members travel by pipe to the
  [cold reader](../../tests/support/e6_replay_trial_reader.py). The reader checks
  each member with the installed candidate and a separate test control.
  During evaluation an audit hook rejects file, socket, SQLite and subprocess
  opens. The output contains counts, arithmetic metadata and closed field names.
  Every comparison is unauthenticated. The local digest check supplies no
  independent signed anchor.

## Measured results

Each cell counts installed candidate **runtime differences out of four**.
Target columns show CPython minor version and hash seed. The source traversal
stays fixed even when the target seed differs. All **144 of 144** historical
checks agreed. The installed candidate showed **zero policy changes** on the
recorded arithmetic. There were 16 runtime differences in eight of 36 pairs.

| Source CPython | Seed | Reducer | Order | Mass bits | 3.11/0 | 3.11/2 | 3.12/0 | 3.12/2 | 3.13/0 | 3.13/2 |
| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 3.11.14 | 0 | `left64/1` | 2,0,1 | `3fe3333333333334` | 0 | 0 | 2 | 2 | 2 | 2 |
| 3.11.14 | 2 | `left64/1` | 2,1,0 | `3fe3333333333333` | 0 | 0 | 0 | 0 | 0 | 0 |
| 3.12.12 | 0 | `compensated64/1` | 2,0,1 | `3fe3333333333333` | 2 | 2 | 0 | 0 | 0 | 0 |
| 3.12.12 | 2 | `compensated64/1` | 2,1,0 | `3fe3333333333333` | 0 | 0 | 0 | 0 | 0 | 0 |
| 3.13.8 | 0 | `compensated64/1` | 2,0,1 | `3fe3333333333333` | 2 | 2 | 0 | 0 | 0 | 0 |
| 3.13.8 | 2 | `compensated64/1` | 2,1,0 | `3fe3333333333333` | 0 | 0 | 0 | 0 | 0 | 0 |

The `filled` and `below` answers display identically. In `filled` the live
score is exactly 2 and rule 0 blocks. In `below` the score is one binary64
step lower. Rule 1 then compares the mass against `0.6000000000000001`.
Only the upper mass selects AUTO. The lower mass leads to ABSTAIN.
Eight `filled` comparisons changed only `rules[1].mass`. Eight `below`
comparisons changed the decision and reported the following ordered fields
in both directions.

`outcome, recommendation, priority, rule, fallback, review, reasons, outputs, actions, rules[1].mass`

The two shadow cases end in HUMAN_REVIEW. In `stacked` the label restriction
lowers automation before the shadow and action reasons. In `shadow` the hold
alone does so. Removing only the shadow hold leaves HUMAN_REVIEW and AUTO
respectively.

## Controls

Raising rule 0's score minimum by one binary64 step only inside the candidate
makes it visit rule 1 on `filled`. This changed exactly one policy result per
pair, outside the installed candidate counts. On eight pairs the same row also
showed the ordered runtime differences above.

| Candidate transition on source arithmetic | Pairs | Ordered policy differences |
| --- | ---: | --- |
| BLOCK to AUTO | 6 | `outcome, recommendation, priority, rule, fallback, reasons, actions` |
| BLOCK to ABSTAIN | 30 | `outcome, recommendation, priority, rule, review, reasons, outputs, actions` |

Reordering two informational reasons yielded only `reasons` and exit 1.
Changing a low bit of the unvisited rule's saved mass yielded `invalid` and
exit 2. Neither ran the candidate. The [tests](../../tests/test_e6_replay_trial.py)
also use three explicit arithmetic controls so a single interpreter checks
both sides of the threshold. Missing, duplicated, swapped, relabelled and
altered cases fail the trial. The initial tests at `ba8c2d46` failed to
collect without the helper. The swap control at `0d613899` reproduced false
agreement before the common-field check was added.

## Rerun offline

Run from the checkout with the three CPython versions installed and the
locked dependencies cached. The loops are serial. The trial prints one
summary per source and target pair. A successful run requires every expected
difference and refusal.

```sh
set -eu
for v in 3.11 3.12 3.13
do
  UV_CONCURRENT_BUILDS=1 UV_CONCURRENT_INSTALLS=1 UV_PROJECT_ENVIRONMENT=".venv-e6-trial-$v" \
    uv sync --offline --no-python-downloads --frozen --python "$v"
done
for v in 3.11 3.12 3.13
do
  for seed in 0 2
  do
    py=".venv-e6-trial-$v/bin/python"
    env -i HOME="$HOME" PATH="$PATH" PYTHONHASHSEED="$seed" "$py" \
      -m pytest -n0 -p no:cacheprovider tests/test_e6_replay_trial.py
    env -i HOME="$HOME" PATH="$PATH" PYTHONHASHSEED="$seed" "$py" \
      -m tests.support.e6_replay_trial .venv-e6-trial-3.11/bin/python \
      .venv-e6-trial-3.12/bin/python .venv-e6-trial-3.13/bin/python
  done
done
```

The 36 JSON summaries matched byte for byte on a second run and all counts
matched the table. The 10 focused tests passed on each profile and under
coverage on 3.12.12 seed 0. On that profile 236 tests passed in this overlapping check.
The two demo sweeps and the large random arithmetic trial were excluded.

```sh
env -i HOME="$HOME" PATH="$PATH" PYTHONHASHSEED=0 .venv-e6-trial-3.12/bin/python \
  -m pytest -n0 -p no:cacheprovider tests/test_e6_replay_trial.py \
  tests/test_policy_replay.py tests/test_replay_arithmetic.py \
  tests/test_replay_documents.py tests/test_replay_reasons.py \
  -k 'not 600_demo and not ten_thousand'
```

### Independent review corrections

Review at `ed7b30d4` found that swapping two whole shadow cases or editing
the stored reasons escaped the original checks. Both controls failed at
`476fd583`. At `e82411de` the trial carries the creation event's record
digest into comparison, rechecks the stored bytes, binds the synthetic
input hash to the named case and checks which outcome a shadow held back.
All 36 profile pairs still agreed on 144 historical projections with
zero installed policy differences and the 16 expected runtime differences.
The fixture observer now identifies a failing worker or child, expected
node, phase and process status without printing the underlying test error.
The combined replay and prepared-fixture selection passed 65 tests.

The matrix covers four policy cases on one checkout. It excludes released
wheels, historical producers, pre-policy branches, authenticated scans,
provider transport, Postgres, deployments and resource measurements.

## Detached capture of the final attempt

On 2026-12-16 UTC the [capture adapter](../../src/mendari/core/replay_capture.py)
was exercised alongside the unchanged engine `/5` writer. The
[synthetic observer](../../tests/support/replay_capture.py) takes each attempt's
checked proposals, separate stop inputs and rejection count before the real write.
It keeps its own bytes in memory. A callback's identifier alone never counts as
proof of a stored approval. After a replacement the observer uses the override
returned by the scoped lookup. Only the source category and effective flag enter
the detached member.

The [input inventory](../../tests/test_replay_inputs.py) checks the 26 fields
missing from current records on separate, in-memory copies. The cases include an
exhausted quota, a failed provider, a linked decision, a refused input and an
unreadable input. The [attempt tests](../../tests/test_replay_capture.py) run on
SQLite and Postgres. They compare both original commitments and the event hash
with the actual stored decision, match the initial review and ordered action events,
and compare an in-flight hold or registry revocation with a decision made under
the final stops from the start. Replacements preserve action ids and answer salt.
A third change leaves no decision. A lost commit response followed by a new hold
keeps the first committed outcome. Tests exercise expiry at the chained time,
callback provenance, missing facts and marker exclusion.

The standalone reader compares each proposed member without authenticating it.
The real stored bytes still report `legacy`. No one can reconstruct missing inputs
from those rows.

### Source facts at the decision boundary

The decision now carries a private, frozen [attempt](../../src/mendari/core/replay_basis.py)
alongside the original policy operands. It records refusal counts, typed stop causes,
quota, approval provenance, and each proposal's position, declared gate inputs, dispute
flag and initial refusal. It retains no proposal names, arguments, identifiers, references
or free-form reasons. Operator text identical to the database-busy fallback is still an
operator hold. A callback reporting a recall in the words of a registry remains an unknown
source. A callback's approval id alone cannot prove a stored override.

A rebuild replaces the stop facts without changing earlier attempts. The test observer
now intercepts only the call to `store.record`. The independent input inventory continues
to observe the policy calls and compares their projected bytes with the decision's own.
The demo and trial vectors use the real attempt. Python 3.11, 3.12 and 3.13, each at hash
seeds 0 and 2, reproduced the committed corpus with no historical mismatch or policy
change. Each reported two expected arithmetic differences and five legacy records.

The projection runs on demand. There is no extra policy evaluation, database trip or
change to the stored record on the serving path. Enabling persistence requires the
writer transition, privacy checks and rollback evidence in
[ADR-0040](../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md).

### Checking source evidence

The [scan](../../src/mendari/core/audit/_replay_scan.py) independently checks
immutable decision columns, the initial outcome and ordered held outputs
and proposals against the chain, keeping the selected end and owner throughout.
It can check note associations after erasure without opening the note. It cannot
recover deleted content, validate proposal arguments or prove an external effect.

The [fixtures](../../tests/test_replay_scan.py) add a member to synthetic records
and recompute their test chain. They exercise a complete scan and a resumed scan
against inconsistent source fields, a prefix cut before the proposal, a later
request and review, erasure, hash-only storage and a refusal before policy.
The current writer still produces legacy records. No fixture upgrades one in place
outside the isolated test.
