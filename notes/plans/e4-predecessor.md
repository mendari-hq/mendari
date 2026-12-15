# E4 retries across v0.5.0

**Drain v0.5.0 writers and pause queued retries before switching versions.**
Both engines write `mendari-engine/5`. They disagree about action judgments
and ownership of recycled reservations. Migrating the registry from
`mendari-registry/3` to `mendari-registry/4` leaves that engine boundary
unchanged.

*Since 2026-12-15 `tests/test_retry_predecessor.py` runs against 0.5.1 alone, which keeps this
tree's retry protocol. The trials below are the record of what 0.5.0 did, and nothing repeats them.*

## What survived a restart

The [five trials](../../tests/test_retry_predecessor.py) ran on 2026-12-13
against the candidate at `e70d76658f8a1c86c1fa631cb32ebdeda8b023de`.
The [driver](../../tests/support/retry_predecessor.py)
ran the pinned local `v0.5.0` source at
`99732607858e146aa3134bd4bef9c67493974b1b` under its own isolated Python
and frozen runtime dependencies. Both applications used the tag's synthetic
`actions-mini` fixture in open mode with PHI protection off, in-process HTTP
and private SQLite files. No external effect ran. The same trials ran again on
2026-12-15 on PostgreSQL, directly and through PgBouncer, with one more
([the database paths](#the-same-trials-on-postgresql-and-through-pgbouncer)).

| Request | Observed result |
| --- | --- |
| Decision, action start and receipt | The candidate returned 200 with the original identities. The decision kept its outcome, recommendation, agent and actions. |
| Hold and lift | The candidate returned the original 201 hold even after its lift, then an empty 204 for the lift. |
| Action authorization | Two old keys named the same proposal. One ask was released and a repeat under a hold was blocked. The old reader replayed the blocked ask as released. The candidate returned terminal 409 on both keys without a release or a retry delay. |
| New action judgment | A fresh ask under the hold stored `action/1/blocked/not_automated/offline`. After lifting the hold and restarting, the candidate replayed the block. The old reader returned 410. |
| Keyed outcome | v0.5.0 refused the key with 400 both before and after the candidate committed it. The candidate recorded one outcome event and replayed its label. |

All five successful predecessor replays carried `Idempotent-Replayed: true`.
The five-key fixture held eight audit events. Replaying those requests and
then changing the decision body under its key (422) left the chain head,
table digests, row counts and schema inventory unchanged. A second key for
the same receipt originally stored nothing. The candidate added just that
key (five rows to six), and both readers replayed it without another event.

The first fresh use of the agent under the candidate recorded one deployment,
measured separately. Repeating the action then added one key and zero events.
The observed action kind grew from 6 to 38 bytes. Both stored 73 bytes of
identifiers. The outcome stored 166 bytes of identifiers. These are SQLite
`length(CAST(column AS BLOB))` measurements of the text fields alone.

## Two interruptions at the same point

The tagged request stopped at its own `decision.record.before` failpoint
after committing a generation-zero reservation. The only direct fixture
updates aged the lease or the lifetime on that row. Neither case seeded a result.

1. Killing the process left the lease live. Two fresh candidate instances
   each returned 409 with a positive `Retry-After` and changed nothing.
   After lease expiry, generation one took a new owner token and kept the
   decision ID, fingerprint and original expiry. A restart replayed the
   single committed decision.
2. With the process paused, the test expired the lifetime, ran retention
   and sent the same request to the candidate. The new reservation reused
   generation zero with a different owner and ID. Current cleanup with the
   stale identity changed nothing. Injecting `StoreBusy` at the old failpoint
   caused its middleware to release the **new** row while its lease was live.
   Only the key table changed. No event insert invoked a writer trigger.
   Both requests returned 503 and zero decisions committed. A fresh retry
   committed once under the replacement ID.

## The same trials on PostgreSQL and through PgBouncer

Local and synthetic, on 2026-12-15, against the candidate at
`78b39edcc47f2c46f223958a479bb23e1526c183`: each trial on three paths, a
private SQLite file, PostgreSQL 16.16, and that PostgreSQL through PgBouncer
1.26.1 in transaction mode. Each case has a fresh database, which the v0.5.0
process and the candidate both open, and which also holds a registry that
v0.5.0 made. The five trials kept their assertions and gave the same results
on every path:

- The old reader replayed the blocked action key as released. The candidate
  answered both old keys with a terminal 409.
- The paused v0.5.0 request released the newer reservation of its reused
  generation. The hazard is the same on PostgreSQL, and the trial documents it
  and does not fix it.
- The registry migration alone fenced the running old registry
  (`WriterFenced`). A cold one refused to open, and the old engine still
  committed a hold. Behind PgBouncer the migration ran over the direct URL, as
  a deployment's does. The backup was `pg_dump` and `pg_restore`, and v0.5.0
  reopened the restored copy on the same path and replayed its decision.

**A commit whose reply is cut** (PostgreSQL and PgBouncer only: a SQLite
`COMMIT` has no reply to lose). A v0.5.0 request paused on its reservation, its
lifetime expired, and the candidate reserved the same key at the same
generation. The candidate's connection was shut after the server had committed
the keyed decision and before the answer was read (`db.commit.sent`). One
look-up by transaction id found it committed and the candidate returned 200
with the reserved ID. The old request then unwound, answered 503, and changed
no row: the key was already `committed`, which the old release's update does
not match. Both versions replayed the one decision. The hazard above therefore
lasts from the reservation to its commit, and a lost reply does not extend it.

After each case both chains verified, the engine's and the registry's.

## Cutover and rollback

1. Stop admission, pause retry queues and drain or terminate all old writers
   including workers with outstanding claims. Preserve the request hash key.
   Verify a paired backup and record the cutoff before the named migration.
2. On the released `/5` and `/3` pair the mounted candidate reported
   `not_migrated` and refused a fresh mutation with 503. The check and the
   refused writes changed nothing. The named migration moved only the
   registry. It preserved both chains and the engine key, created one
   registry bridge at leaf zero and did nothing on rerun. The running old
   registry received `WriterFenced` and a cold old registry refused to open.
   The separate old engine still committed a keyed hold.
3. Check both stores and readiness before resuming traffic on the new
   version. Route old action conflicts to fresh authorization. Never treat
   the old replay as permission to execute a pending effect.
4. To roll back, stop traffic and restore the verified pre-upgrade pair
   with its matching binaries. In the trial the SQLite backup reopened
   under v0.5.0 and replayed its decision. It lacked the later hold and
   its key. Reconcile post-cutoff holds, actions, revocations, erasures and
   requests before any resend or reopening.

## Reproduce offline

Use a full clone with the pinned tag, the prepared candidate environment,
and the tag's runtime wheels in uv's cache. The opt-in run fails if these
inputs are missing. Default selection excludes the trials.

```sh
GIT_NO_LAZY_FETCH=1 UV_OFFLINE=1 .venv/bin/python -m pytest -n0 -m older -p no:cacheprovider tests/test_retry_predecessor.py
```

With neither variable below set, the five trials run on SQLite and the other
twelve cases are skipped. The PostgreSQL cases need `MENDARI_TEST_DATABASE_URL`,
the PgBouncer cases both variables (the containers are in `CLAUDE.md`), and the
registry trial on either needs `pg_dump` and `pg_restore` of the server's major
version on the path: without them it is skipped, and fails in CI.

```sh
export MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test
export MENDARI_TEST_POOLER_URL=postgresql://postgres:mendari-test@127.0.0.1:56433/mendari_test
GIT_NO_LAZY_FETCH=1 UV_OFFLINE=1 .venv/bin/python -m pytest -n0 -m older -p no:cacheprovider tests/test_retry_predecessor.py
```

Observed on one Mac, Python 3.12.12 and SQLite 3.50.4, on 2026-12-15: SQLite
alone, 5 passed and 12 skipped; with both variables, 17 passed. The file's three
tests of its own setup are besides (one needs PostgreSQL). CI's
`older-releases` and `postgres-hosted` jobs set only the first variable, so they
run the SQLite and direct PostgreSQL cases and skip the five PgBouncer trials
and its cut commit.

This exercise covers one synthetic namespace, unsigned chains and a local
backup. The cut is a socket the test shuts, not a network that fails. It leaves
published-wheel parity, signed publication history, hosted restore, a cut
between PgBouncer and PostgreSQL, lock costs and throughput to their separate
gates in the [completion plan](e4-replay-completion.md#upgrade-cost-and-rollback).
