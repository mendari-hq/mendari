# E4 retries across v0.5.0

**Drain v0.5.0 writers and pause queued retries before switching versions.**
Both engines write `mendari-engine/5`. They disagree about action judgments
and ownership of recycled reservations. Migrating the registry from
`mendari-registry/3` to `mendari-registry/4` leaves that engine boundary
unchanged.

## What survived a restart

The [five trials](../../tests/test_retry_predecessor.py) ran on 2026-12-13
against the candidate at `e70d76658f8a1c86c1fa631cb32ebdeda8b023de`.
The [driver](../../tests/support/retry_predecessor.py)
ran the pinned local `v0.5.0` source at
`99732607858e146aa3134bd4bef9c67493974b1b` under its own isolated Python
and frozen runtime dependencies. Both applications used the tag's synthetic
`actions-mini` fixture in open mode with PHI protection off, in-process HTTP
and private SQLite files. No external effect ran.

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

Five passed in 17.66 seconds on Python 3.12.12 and SQLite 3.50.4, then
again with a single xdist worker in 17.79 seconds. This exercise covers
one synthetic namespace, unsigned chains and local backup.
It leaves published-wheel parity, signed publication history, hosted restore,
PostgreSQL, PgBouncer, network cuts, lock costs and throughput to their
separate gates in the [completion plan](e4-replay-completion.md#upgrade-cost-and-rollback).
