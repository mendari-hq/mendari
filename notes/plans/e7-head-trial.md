# E7 trial B · maintaining a shared chain head

**Both small fixtures passed on SQLite and direct PostgreSQL.**
The [tests](../../tests/test_e7_head_trial.py) and [trial](../../tests/support/e7_head_trial.py)
start from integration commit `8c539d927e128008be2eef680a34bdf8aad9eeac`.
They exercise the head portion of [trial B](e7-organization-data-and-scale.md#trial-b-head-and-impossible-rows)
in disposable `e7_*` tables only. No store opens or migrates those tables.

## Measured on SQLite 3.50.4

Eight tests passed in one process. In the interleaved run two connections
alternated across both stores. A third checked both chains after every commit.
Each store received a batch, a zero-row guard, a successful single event with
the same key and another batch. The empty request before this run sent no SQL.

| Store | Ordered inserts sent | Events inserted | Trigger updates | Final event count |
| --- | ---: | ---: | ---: | ---: |
| Engine | 4 | 5 | 5 | 5 |
| Registry | 4 | 7 | 7 | 7 |

The eight calls each sent `BEGIN IMMEDIATE`, one opening read, one insert and
`COMMIT` in process. The connection change counters rose by 24 in total,
including zero for both guarded inserts. SQLite updated the head once per
inserted row. This uses no network trips. In a separate fenced call SQLite
also ran a usage update. One unit committed, the chain stayed put and the
winning writer continued without a second charge for that synthetic call.

Each head stores only the store, last actual sequence, digest, timestamp
and count. The triggers check consecutive links and increasing ids, allow
equal timestamps and compare only the fixture's fixed UTC millisecond form.
The staged rows arrive backwards. Removing `ORDER BY pos` in a local control
caused both multi-row inserts to fail on the first link. Sorting the ids
from `RETURNING seq` gave exactly the new ids on the independent reader.
That checks membership. The fold below verifies **stored order**. No
ordering of the SQL result rows is required or established.

The two original publication examples were ordering placeholders and
failed the registry's version grammar. At `85ea269f` the interleaved
trial uses two synthetic public statements that pass
`publications.check_event`. The 16 database cases and one grammar check
passed. Those digests are example values. A full approval, its source
rows, signatures and authority remain outside this trial.

The observer folds the intended inputs in order, using the assigned ids
and timestamps. It compares canonical JSON and SHA-256 over the five fields
in [the log specification](../../docs/spec/log.md#4-the-chain-an-event-belongs-to)
with `log_format.event_hash` and every stored link. Writer marks (engine 5,
registry 4) are checked separately and stay outside the digest. PostgreSQL
allocates identities across rollbacks. SQLite reuses rolled-back identities,
so the gap test advances its disposable sequence explicitly.

**A correct increment preserves a bad starting count.** In a rolled-back
SQLite probe, adding one to the stored count before a valid append left a
head reporting seven events over six rows. The independent fold caught it.
The tests repeat the fault with a batch. Require a verified starting prefix
and independent reconciliation. Using the sequence as a count fails across
gaps. Recounting history on every write would change the cost under the lock.

## Reproduce and qualify

From the checkout with the project's development environment active, run SQLite
with the database URLs unset. Run the second command only with the existing
direct, disposable `MENDARI_TEST_DATABASE_URL` fixture configured.

```sh
env -u MENDARI_TEST_DATABASE_URL -u MENDARI_TEST_POOLER_URL PYTHONPATH=src:. python -m pytest -n0 -p no:cacheprovider tests/test_e7_head_trial.py -k sqlite
PYTHONPATH=src:. python -m pytest -n0 -p no:cacheprovider tests/test_e7_head_trial.py -k postgres
```

At integration commit `e382bb8b`, all eight PostgreSQL cases and all eight
SQLite cases passed without skips. Direct PostgreSQL took two psycopg
pipeline trips per measured request. The first carries BEGIN, a per-table
transaction advisory lock and a subsequent READ COMMITTED opening read. The
second carries the ordered write and COMMIT. The repository's trip counter
excludes setup and inspection. A statement trigger folds the transition
table by generated sequence, locks the head and updates it once per nonempty
batch. On each store, a separate rollback probe observed exactly one
head update in `pg_stat_xact_user_tables` for the entire batch. The
independent connection saw the previous prefix throughout the rollback.

The fixture models a single global hold, a single metered call and a unique
first-row ticket for retries of identical inputs. It drops an acknowledgement
after commit and retries from a fresh connection after intervening work.
Only `accepted` or `skipped` reaches the synthetic caller. The trial leaves
real request replay, transport failures, contention, access control,
historical activation, product writer fencing, the remaining row rules,
poolers and scale open. It establishes no change to product trip budgets.
