# E7 trial B · maintaining a shared chain head

**Both small fixtures passed on SQLite, direct PostgreSQL and PostgreSQL
through PgBouncer in transaction mode.**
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
real request replay, contention, access control, historical activation,
product writer fencing, the remaining row rules, other poolers and scale
open. It establishes no change to product trip budgets.

## Through PgBouncer in transaction mode

Every case above also runs on a database of its own served by PgBouncer
1.26.1 (`POOL_MODE=transaction`) in front of PostgreSQL 16.16. With
`MENDARI_TEST_POOLER_URL` unset the pooled cases are skipped with the reason
`pooled path not configured`. CI's `round-trips` job sets it.

| Behaviour | Through the pooler |
| --- | --- |
| Trips per request | Two pipelines, as direct |
| Head updates | One per nonempty batch, read inside its transaction |
| Rollback | No head advance. A separate client saw the previous prefix throughout |
| Two stores interleaved | The same fold over the same inputs |
| Two stores overlapping | Two transactions open at once, the writers moved between two backends (checked by `pg_backend_pid`), both chains folded |

Two facts bind anything that measures or uses the head there.

- **A pooled backend carries an earlier client's counts.**
  `pg_stat_xact_user_tables` started the second writer's transaction at one
  head update, left by the first writer and not yet reported. The test takes
  the difference within the transaction. An absolute count can report two
  updates where the trigger made one.
- **The trial's connections prepare no statement**, as the product's do not.
  The trigger needs nothing else of a session. Its lock is the transaction's.

### The connection lost after COMMIT is sent

A relay in front of the server, or of the pooler, reads the protocol and cuts
at one exact point of the exchange. No case depends on a time: one that never
reaches its point ends after a minute with the reason. Twelve cases
passed: both stores, direct and pooled, at three points.

| Cut | State the retry must find | Measured |
| --- | --- | --- |
| `request`: the COMMIT never reaches the server | The original head | The retry appended the batch once |
| `running`: the write waits for the head's row lock, held by another session | Either, whole | Committed in all four cases, after the client had gone (seen, not held) |
| `answer`: the server answered COMMIT and the client never heard | The committed head | The retry appended nothing |

**A write whose client has gone can still commit**, through the pooler too.
In both runs of 2026-12-15 the backend waited for the row lock with nobody
listening, then committed. That is an observation and no case holds it: which
way it goes is the server's to decide, and the test accepts either, whole.
Each run prints which it was (`-rP` shows it).
The retry is safe because its opening takes the chain's lock first and reads
the ticket in a later statement, so it waits for whatever the lost write is
to become. With that check ignored in a local control, all twelve cases
failed, the appends refused by the ticket's unique index.

```sh
MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test \
MENDARI_TEST_POOLER_URL=postgresql://postgres:mendari-test@127.0.0.1:56433/mendari_test \
  uv run pytest tests/test_e7_head_trial.py -n0 -rP
```

On 2026-12-15 this ran 40 cases without a skip: 8 on SQLite, 15 direct, 16
pooled and the grammar check. It covers PgBouncer in this one configuration.
The hosted pooler (Neon's) and PostgreSQL 18 stay open.
