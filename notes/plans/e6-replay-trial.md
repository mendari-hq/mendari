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
