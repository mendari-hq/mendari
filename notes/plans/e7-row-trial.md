# E7 trial B · rows the database can refuse

**SQLite passed this subset. Direct PostgreSQL is unmeasured here.** The
[examples](../../tests/test_e7_row_trial.py) and [trial tables](../../tests/support/e7_row_trial.py)
start at `f1189fb0a7f593e799293eb80e53b94627f3524d`. They cover the row
portion of [trial B](e7-organization-data-and-scale.md#trial-b-head-and-impossible-rows)
in [ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md#rows-the-database-must-refuse).
The [head experiment](e7-head-trial.md) stays separate. No product store
opens, migrates or uses these ten disposable tables.

## Evidence

On Python 3.12.12 and SQLite 3.50.4 the initial nine scenarios all failed
on the projections with only types, required fields and keys. After adding
the constraints and running the workflow in both live and shadow modes,
**10 tests passed**. Ten PostgreSQL tests were deselected. One process
used a fresh SQLite file per test, one writer and an independent observer.
The largest populated table held five rows.

| Projection | Accepted inserts | Bad row examples | Refusal probes |
| --- | ---: | ---: | ---: |
| Decisions and feedback | 24 | 58 | 125 |
| Workflow links | 4 | 12 | 32 |
| Grading rounds and items | 4 | 7 | 23 |
| Evaluation jobs | 4 | 14 | 32 |
| Daily usage | 2 | 10 | 21 |
| Retry keys and parts | 5 | 14 | 32 |
| Registry versions | 2 | 1 | 13 |
| Total | 45 | 116 | 278 |

Counts group calls to `Examples.example` and `Examples.reject` by target
table. Accepted inserts include setup rows. Each bad row example runs as
an insert and as an update of a good row staged in the same transaction.
The remaining 46 probes cover transitions, relationships, conflicts and
type conversions. The 278 probes include 129 inserts, 143 updates, three
deletes, two conflict updates and one SQLite replacement. Each ran twice
for **556 checked refusals and rollbacks**. The observer compared rows
after rollback and read back successful work on the same writer. The counts
include repetitions across scenarios. They do not count distinct rules.

## What the examples establish

- **Decisions.** The four outcomes and priorities come from `core/spec.py`.
  The triage fixture's policy accepts the front desk example for automation.
  Its primary question and the feedback validator supply a valid correction.
  The audit verifier checks the accepted review shapes against the synthetic
  [reviewed rows](../../tests/fixtures/store_rows/). A confirmation, a changed
  recommendation and a resolution without a recommendation give override
  0, 1 and NULL respectively. A pending review cannot have an observed
  label. After resolution a later observation can replace an earlier one
  while leaving the review intact. Feedback can carry a question and label
  together only on a down rating. The owner and decision must match.
- **Workflow.** Each normalized edge references both endpoints by owner,
  agent, effective run, shadow flag, id and creation sequence. Both must
  exist and the parent sequence must be lower. The root uses its own id as
  its run. The sequence stands for the order of `decision.created` events.
  The fixture reverses UUID order and skips sequence numbers. Version stays
  outside the equality key. `workflow_runs.link` accepts the earlier digest.
  Passing its cap to `apply_policy` changes the same AUTO to HUMAN_REVIEW.
- **Grading.** An open round may enter `closing` with live items. Cascading
  the round state through a composite foreign key makes closing with even
  one remaining body fail. A partial erase rolls back. The retry preserves
  an earlier erasure and removes the last body before closing with a JSON
  object. Missing and malformed reports also roll back that last removal.
  This requires ordered writes in the trial. The cascade touches every item.
- **Jobs and usage.** The frozen queued and completed jobs fit. A running
  job can reach its total before recording the report. A failure can retain
  partial progress. Decreased progress, a changed total and reopening a
  completed job fail. The ledger uses
  `Metered`, `usage_rows` and the current additive conflict expression.
  An otherwise valid insert whose conflict update prices more calls than
  were made fails. The next addition matches `Metered.add`.
- **Retries.** Generation zero and zero or one effect without children fit.
  Multipart children carry the parent count and reference its owner,
  principal and key identity. Ordinals are zero-based. A takeover keeps
  part zero committed and `KeyRow.uncommitted_parts()` returns only part one.
  Three stale generation or claimant combinations matched zero rows under
  the example's guarded update. The matching claimant settled both rows.
  Those zero counts are separate from constraint errors.
- **Registry.** The latest private event projects submission, optional
  recall and deletion. [Frozen rows](../../tests/fixtures/registry_rows/)
  include a version both recalled and deleted. The trial also accepts direct
  deletion. It checks names and event subjects with `publications` and the
  registry vocabulary. A duplicate key, a public statement used as private
  state, a repeated recall and a reopened tombstone fail separately.

## Database differences and decision gates

SQLite `STRICT` converted numeric text `'2'` to an integer and rejected
a fractional value in the same column. A bound NaN became SQL NULL. This
failed for required latency and passed for nullable confidence. Validate
non-finite inputs before binding if absence must remain legal. Infinity
failed the finite bounds. With recursive triggers off, `INSERT OR REPLACE`
restored a deleted version in a rolled-back control. With them on, its
implicit delete failed. Both SQLite handles enable and verify foreign keys
and recursive triggers. SQLite identifies foreign-key failures by code
alone. The PostgreSQL assertions also require the named constraint.

The next gate is the same corpus on a dedicated direct PostgreSQL fixture.
Check native type coercion, NaN, JSON predicates, trigger diagnostics and
cascades there. The existing `db_target` supplies a disposable schema in
the configured test database. Use only an isolated Mendari test database
with the repository's pinned server, with the pooler URL unset.

```sh
env -u MENDARI_TEST_DATABASE_URL -u MENDARI_TEST_POOLER_URL PYTHONPATH=src:. python -m pytest -n0 -p no:cacheprovider tests/test_e7_row_trial.py -k sqlite
env -u MENDARI_TEST_POOLER_URL PYTHONPATH=src:. python -m pytest -n0 -p no:cacheprovider tests/test_e7_row_trial.py -k postgres
```

Keep row 10 open. These projections trust the supplied order and scope.
They do not prove authorization, authenticated lineage, label or report
content, timestamp grammar, full historical compatibility, multipart
completeness, leases, concurrent claims, signature verification or public
visibility. The latest event cannot reconstruct registry history. Remaining
work includes the other ADR families, real `commit_with` sibling writes,
atomicity under races, lock and cascade costs, poolers, migration and writer
fencing. Distinguish policy, transient and fence failures and inspect
diagnostics through the server, pooler and client before enforcement.
