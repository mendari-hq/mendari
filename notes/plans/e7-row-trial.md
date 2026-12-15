# E7 trial B · rows the database can refuse

**SQLite and direct PostgreSQL passed this subset.** The
[examples](../../tests/test_e7_row_trial.py) and [trial tables](../../tests/support/e7_row_trial.py)
start at `f1189fb0a7f593e799293eb80e53b94627f3524d`. They cover the row
portion of [trial B](e7-organization-data-and-scale.md#trial-b-head-and-impossible-rows)
in [ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md#rows-the-database-must-refuse).
The [head experiment](e7-head-trial.md) stays separate. No product store
opens, migrates or uses these 34 disposable tables. The first ten came with
the trial. The other 24, from branch `eng/tenancy-row-trial` on `78b39edc`,
cover the ADR families it had left.

## Evidence

On Python 3.12.12 and SQLite 3.50.4 the initial nine scenarios all failed
on the projections with only types, required fields and keys. After adding
the constraints and running the workflow in both live and shadow modes,
**10 SQLite tests passed**. At integration commit `acc95e88` all ten
scenarios passed on each database, including PostgreSQL 16.16, alongside
all 16 chain-head tests. Each used a fresh SQLite file or Postgres schema
with a writer and an independent observer. Independent review then found
that keeping only an update trigger let a replacement restore an erased
item or reopen a job. The direct delete controls failed on both databases.
At `85ea269f` 37 checks passed across the two trials. A separate run of
the 20 row tests counted their completed examples and refusals. Their
largest populated SQLite table held five rows.

The remaining families add 13 scenarios, and one more changes each settled
column of the first families alone. On Python 3.12.12, SQLite 3.50.4
and the pinned PostgreSQL 16 container, **all 48 tests passed**: the same 20
and 28 more.

| Projection | Accepted inserts per backend | Bad examples per backend | SQLite probes | PostgreSQL probes |
| --- | ---: | ---: | ---: | ---: |
| Decisions and feedback | 27 | 58 | 130 | 129 |
| Workflow links | 4 | 12 | 32 | 32 |
| Grading rounds and items | 4 | 7 | 29 | 27 |
| Evaluation jobs | 4 | 14 | 35 | 34 |
| Daily usage | 2 | 10 | 21 | 21 |
| Retry keys and parts | 5 | 14 | 32 | 32 |
| Registry versions | 3 | 1 | 17 | 16 |
| Holds and risk approvals | 5 | 30 | 79 | 77 |
| Invitations, memberships and machines | 11 | 43 | 102 | 100 |
| Promotions | 5 | 8 | 24 | 23 |
| Claims and publisher keys | 21 | 48 | 114 | 112 |
| Site tickets, reports and corrections | 12 | 19 | 71 | 70 |
| Uploads, parts and reservations | 8 | 17 | 60 | 59 |
| Agent connections | 2 | 10 | 24 | 24 |
| Chain events and public statements | 9 | 24 | 62 | 60 |
| Log leaves and tiles | 6 | 27 | 62 | 62 |
| Key epochs and protected values | 10 | 19 | 66 | 64 |
| Total | 138 | 361 | 960 | 942 |

Counts group calls to `Examples.example` and `Examples.reject` by target
table. Accepted inserts include setup rows, except the few a test writes
straight to the connection. Each bad row example runs as an insert and as an
update of a good row staged in the same transaction. The remaining 238 SQLite
and 220 Postgres probes cover transitions, relationships, conflicts and type
conversions. SQLite ran 406 inserts, 508 updates, 27 deletes, 16 replacements
and three conflict updates, and Postgres 405, 507, 27, none and three. Running
each probe twice produced **1,920 checked SQLite refusals and rollbacks and
1,884 on Postgres**. The observer compared rows after rollback and read back
successful work on the same writer. The counts include repetitions across
scenarios. They do not count distinct rules. The 34 tables declare 166 named
rules, and at least one probe on each database was refused by each of them.

A name can stand for several triggers, and a trigger for several clauses. So
each of the 75 triggers was also switched off, and each comparison in one
made always true and always false: 337 changes, one at a time, each against
the SQLite tests. Ten went unnoticed, and none of them accepts a bad row. Two
change nothing: a `CHECK` already implies the override clause of `review_final`,
and an upload's id alone already names the organization `reservation_kept`
compares. The other eight refuse a legal update that no example makes. Seven
of those leave a state as it is (a round, job, key, ticket, reservation or
epoch), and one takes a committed key to a later generation. This was a run by
hand, which no job repeats. It did not cover the `CHECK` constraints.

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

- **Stops.** A hold states its scope. Only a `deployment` hold has no
  organization, and neither kind becomes the other. A digest needs its agent.
  Risk approvals stop at levels 2 and 3. A lift and a revocation each record
  who and when together, once. An author's store key has no `revoked_by`
  column, so that pair is not a general rule.
- **Identity.** An invitation ends one way. An active membership names a user
  or a pending address. Binding one to a person who is already a member fails
  on the product's own partial index. A removed row is history and takes no
  one's place. Every membership role outside `MACHINE_ROLES` is refused to a
  machine.
- **Promotions and claims.** One promotion is in force for an organization and
  an agent, and replacing it retires the old one in the same transaction. A
  claim leaves `pending` once. Neither can be undone by a delete or a rename.
- **Site evidence.** A report shares its site, version, digest and
  configuration with its ticket through one composite key, and a correction
  with both its ticket and the report it supersedes. A key of another site or
  a publisher's key fails. `expired` is derived and never stored. A withdrawn
  ticket takes no report, and a second correction may then be opened. One
  report is superseded at most once.
- **Uploads.** A part names an upload of its own organization. A reservation
  moves by one generation, and a committed one is final. It must outlive the
  upload it consumed, so the trial checks its parent when it is made and uses
  no foreign key.
- **Connections.** A token needs an endpoint, who set it and when. It stays
  with its row, organization, agent and endpoint. Clearing it with the move is
  legal.
- **Chain and log.** A malformed digest, an unknown kind, a missing or other
  writer, a second successor and any later change of an event fail. The
  registry's public statements are unique from writer 4 on, while older private
  records under the same names may repeat. A new row must name the registry's own
  writer, so it cannot leave it out to repeat a statement. The older rows are
  loaded before that rule, as a migration would find them. A leaf is a bridge,
  an event or a key. A tile is 1 to 256 hashes wide and only grows over the
  hashes it holds.
- **Protected values.** Real `PhiPolicy` seals under fixed synthetic keys pass
  the envelope rule, and `PhiPolicy.open` refuses every shape the table does.
  A row names a purpose, and its key must be an epoch of that owner and
  purpose. A retired epoch seals nothing more and never returns: no epoch is
  deleted, replaced or given another owner, purpose or key, even once no value
  refers to it. Its values still open, are resealed under the new epoch or are
  erased. The same key under another owner or purpose has its own state. The
  epoch and its states are the ADR's proposal. No product table holds them.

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

Postgres rejected NaN even in nullable confidence. It rounded the numeric
expression `1.5` to `2` on assignment to an integer column. That assignment
and SQLite's conversion of nullable NaN show why a stored-value constraint
alone cannot validate the original input. Validate before conversion too.
The direct trial checked SQLSTATE and constraint or column names where
applicable, including failures inside triggers.

For rounds, items and jobs, this experiment preserves the row identifier
and permits content changes such as clearing an item's body. The earlier
278 SQLite and 276 Postgres probes at `acc95e88` covered no attempt to
delete or rename any of those three rows. The new tests check both,
plus SQLite replacement. Production retention and any later removal of
an identifier need their own lifecycle design.

A NaN bound to a nullable integer column also became NULL on SQLite, where
PostgreSQL refused it. `trial.finite` raises before either driver sees it, and
every accepted example passes through it. SQLite runs an `AFTER` trigger before
the statement's foreign keys and PostgreSQL after them. Where a row is never
changed at all, a `BEFORE` trigger makes both give the same refusal. Those
tables refuse an orphan by foreign key on insert and by that trigger on update.
A `CHECK` that is NULL passes, so a conditional rule must test for absence
first: `status IN (...)` alone would accept a committed reservation without one.
SQLite's `length` of a text stops at a NUL, which PostgreSQL text cannot hold,
so the SQLite digest rules count bytes too.

The existing `db_target` supplies a disposable schema in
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
visibility. The latest event cannot reconstruct registry history. The added
families leave these to a writer or a reader:

- A correct digest of the wrong content, and a chain with a gap. The rows
  accept any well-formed hash with no other successor.
- A seal made for another purpose or row under the right key. Only opening it
  finds that.
- An expired ticket, a held lease, a total of parts over the declared size, and
  an event whose organization disagrees with its subject or payload.
- The triggers that read another table (`value_epoch`, `ticket_report`,
  `report_open`, `report_correction`, `reservation_upload`,
  `reservation_kept`). They hold for one writer at a time. A concurrent switch
  could pass them without a lock on the row they read.

The trial keeps the identity of each ended row. Purging inputs, expired
reservations or old registry rows needs the lifecycle design above. Remaining
work includes the last event case above, OAuth and publisher tokens, notes and
grades as children, real `commit_with` sibling writes, atomicity under races,
lock and cascade costs, poolers, migration and writer fencing. Distinguish
policy, transient and fence failures and inspect diagnostics through the
server, pooler and client before enforcement.
