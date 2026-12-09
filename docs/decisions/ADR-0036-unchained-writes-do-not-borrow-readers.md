# ADR-0036: Unchained writes do not borrow readers

## Status

Accepted, 2026-12-08. First remaining increment of E3, after ADR-0033 stage 1. Proposed the
same day; an independent design review approved it with three corrections, folded into the
decision below: (a) the guarantee is narrowed to counter rows the audit chain never writes,
(b) the new pool's wait for a connection is short, (c) a signed-in hold is tested while every
counter waits.

## Context

An exclusive Postgres session uses the chain writers' pool, but every other session
used the readers' pool. Quota, usage and rate-limit updates are unchained writes.
When another transaction holds their row, these writes consumed reader connections
until the lock timeout. Sustained arrivals could repeatedly occupy every reader.
`tests/test_bounds.py` recorded this remaining limitation after ADR-0029.

Moving these writes into the chain writers' pool would instead put a hold behind
the same blocked counters. Taking the chain lock for them would also introduce a
global serialization point for unrelated counters. Neither is the intended fix.

## Decision

- **A counter's session is named at the backend boundary**: `Backend.session(exclusive=False,
  counter=True)`, and `Backend.atomic()`, which is a counter's session always (its one use is
  counting one call against two limits). It is an unchained write to a row that many requests
  count on. `counter=True` with `exclusive=True` is refused (`ValueError`).
- **On Postgres it takes a connection of a third pool**, `counters` (`Bounds.counters`,
  `MENDARI_DB_COUNTERS`, default 2, 1 to 100), and no advisory lock. Its transaction begins
  as a reader's does (`READ COMMITTED` with the deployment's lock, statement and idle bounds
  in the one `BEGIN` statement), on the same `_transaction` path: `within` and a stop's drain,
  the client watchdog, `StoreBusy` and `OutOfTime`, commit bookkeeping (`_wrote`, `kept`),
  telemetry (`@_observed`) and the simulator's fail points are unchanged. Reads, readiness's
  `ping` and snapshots stay on `readers`; exclusive sessions stay on `writers`.
- **Its wait for a connection is short** (correction b): `Bounds.counter_connect_s`, the lock's
  bound where that is on and shorter than the connection's (or the connection's is off), else
  the connection's; with the defaults, 5 s rather than 30 s. Each counter's connection is held
  for one statement, or for the lock's bound at most where another transaction holds its row,
  so a counter that would wait for its row that long at most waits no longer for a connection.
  It is clamped by `within` and a stop's drain like every other wait, and a wait that runs out
  is `StoreBusy("connection")`, as today, which a route answers with a `503` and `Retry-After`
  and a decision's budget check reads as "not counted, so the call is not made". It never
  exceeds `MENDARI_DB_CONNECT_WAIT_S`, so `mendari serve`'s longest-wait check is unchanged.
- **SQLite keeps its semantics exactly.** A counter's plain session is a plain session (each
  write commits as it runs), and `atomic` is one `BEGIN IMMEDIATE` transaction as before; the
  keyword selects no pool there and flips neither.
- **Signing in is not a counter.** The rate buckets a caller with no session yet counts
  against, sign-in's (`signin`: `GET /auth/login`, `GET /smart/launch`, a person's own `POST`s
  in memberships mode), a token's (`token`: `POST /auth/token`) and a token's refused
  assertions (`token_failures`), take a reader's session (`rate_take(..., counter=False)`, set by
  the `Limiter` from the class, `SIGN_IN_CLASSES` in `server/limits.py`), and so does the purge
  that follows such a take. Each is one row per address (or address and client), as the sign-in
  sessions it leads to are, not a row many requests share. So with every counter waiting for a
  held row, a governance lead with no session yet signs in and places a hold, and a machine
  client is issued a token. Every other class's bucket (`decide`, `evaluate`, `export`, `label`,
  `store`) is a counter's.
- **A store that writes nothing has no counters' pool**: one opened `read_only`, or under a
  refusal at open (`NotMigrated`). A counter's session there is a reader's, `READ ONLY`, so the
  server refuses its write as it did before (`ReadOnlySqlTransaction`, or the refusal through
  `Backend.refuse`). A store fenced while it runs keeps its pool, but `_level` makes every
  transaction `READ ONLY` from the refusal on, so a counter is refused with `WriterFenced`.
  `close()` closes the counters' pool with the others.
- **The guarantee is for counter rows the audit chain never writes** (correction a). A
  decision's usage-ledger row, written inside the chain's exclusive session by its record
  (`core/audit/_decisions.py`, under the chain's lock), and the other counters chained writes
  update (an evaluation's usage at a job's slice, a written round's and a report's usage, an
  agent store's upload and job counts in `store_usage`), stay where they are. A decision can
  therefore still wait for a held usage-ledger row while it holds the chain's lock, and so
  delay every chained write for up to the lock's bound: that is left to ADR-0033's remaining
  exclusive-session work, not claimed here.
- No table, event kind, payload key, writer mark, policy outcome, model call, counter
  arithmetic, retry promise or retention rule changes.

## What building it found

**The caller inventory.** Every `session(exclusive=False)` and `atomic()` in `src/mendari`
(about 170 sites) was read; most only read. Those that write outside the chain:

| Caller | Writes | Before | After | Why |
|---|---|---|---|---|
| `_Usage.consume_call`, `consume` (`core/audit/_usage.py`, `atomic`) | `org_usage`, `provider_usage` (a call against its quota and the daily budget) | readers | counters | a counter's hot row |
| `_Usage.give_back_call` (`atomic`) | the same two, taken back | readers | counters | a counter's hot row |
| `_Usage.consume_org` | `org_usage` | readers | counters | a counter's hot row |
| `_Usage.consume_principal` | `principal_usage` (a principal's daily cap) | readers | counters | a counter's hot row |
| `_Usage.add_usage` | `usage_ledger` (a decision not recorded, an evaluation's calls) | readers | counters | a counter's hot row, the very row a record writes under the chain's lock |
| `RateBuckets.rate_take` (`core/rate_buckets.py`; engine and registry) | `rate_limits` | readers | counters, but readers for `signin`, `token` and `token_failures` | a rate bucket; sign-in's and a token's are one row per address, on the path to a session, and stay on readers so that signing in never waits for counters |
| `RateBuckets.rate_purge` | `rate_limits` (expired buckets) | readers | the pool of the take it follows | a rate bucket |
| `RegistryStore.token_used` (`hub/registry.py`) | `hub_token_use` (an owned token's day of use) | readers | counters | a counter-like row, written on a publisher's requests, outside the chain "as the rate buckets are" |
| `_Sessions.smart_put`, `smart_read`, `smart_touch`, `smart_replace`, `smart_take`, `smart_delete`, `smart_claim` (`core/audit/_sessions.py`) | `smart_sessions` (sign-in sessions, launch state, one-time claims) | readers | readers | one row per session or claim, no shared hot row; moved, a sign-in would wait for counters, as its rate bucket no longer does |
| `_Machines.issue_token` | `oauth_tokens` (a client's token; expired ones deleted first) | readers | readers | one row per token, on a client's sign-in path |
| `_Accounts.record_user` | `users` | readers | readers | one row per person, at sign-in |
| `_Operations.record_alert`, `update_alert`, `record_run`, `list_monitoring`, `claim_monitoring`, `finish_monitoring`, `report_missed_monitoring` | alert deliveries, job runs, monitoring days | readers | readers | scheduled jobs' bookkeeping, one row per job or day; never on a decision's path, and a job read beside it must not wait for counters |
| `_Verify.record_checkpoint` | `audit_checkpoints`, `checkpoint_statements` | readers | readers | a scheduled job's, not contended |
| `_Base._protected` (`settings` marks) | `settings` | readers | readers | at open, once per process; a mark written `ON CONFLICT DO NOTHING` |

Every other site reads. Chained writes (exclusive sessions) are not unchained writes and stay
on `writers`, including those that update counters (correction a, above). The rows left on
`readers` are written once per session, token, person, job or day: none is a row that many
concurrent requests update, so none was found to hold a reader for long, and moving them would
let counter contention delay sign-in (whose rate buckets are on readers too, above), readiness's
jobs or a hold's route. They are listed so the
isolation is not claimed complete: a writer stalled on one of their rows still holds a reader for
the lock's bound at most (ADR-0029).

**The added connection budget.** Each store a process writes to keeps up to `readers + writers
+ counters` connections on Postgres: 4 + 2 + 2 = 8 with the defaults, where it was 6, and 16
where the registry is served by the same engine (it was 12). A store opened to read keeps
`readers` alone. Size the database's `max_connections`, or the pooler's client and pool limits,
for that sum times the instances. Each pool keeps one connection open while idle
(`min_size=1`), as the others do, so a cold first counter does not wait for a connection to be
made against its short bound. Under transaction-mode PgBouncer a server connection is held only
while a transaction is open, so the added pool costs server connections only while counters
actually run or wait.

**The test that recorded the limitation now asserts the fix**
(`tests/test_bounds.py::test_a_writer_stalled_on_a_budget_row_holds_no_reader_and_each_counter_the_lock_bound`):
four counters wait for a held budget row (the server's `pg_blocking_pids` says so), a read and
readiness answer in under a second, and each counter still ends at the lock's bound. With the
selection reverted to readers, the new tests' reads waited the whole lock bound (15 s) instead.

## Acceptance evidence

1. With every counter connection occupied by updates waiting on a held counter row, an
   ordinary read, readiness and a chain hold complete before that row is released, both
   `store.hold_automation` and the signed-in `POST /api/holds` route (with `GET /api/holds`
   and `GET /api/health/ready`), straight on Postgres and through PgBouncer in transaction mode;
   synchronized on `pg_blocking_pids`, not a sleep (`tests/test_counter_isolation.py`). So does
   a lead with no session yet, rate limits on: `GET /auth/login` (the `signin` bucket), the
   provider's callback and the hold; with sign-in's bucket on the counters' pool the login
   waited the whole lock bound (15 s) instead. Each caller the inventory moves is seen, by its
   own call, to take the counters' pool, and sign-in's, a token's and a token's failures'
   buckets a reader's.
2. Each cap holds under twelve callers at once (a quota, a principal's cap, a budget), and one
   call's two counts commit or roll back together, on SQLite and Postgres.
3. A read-only store and one not migrated have no counters' pool and write no counter; a store
   fenced while it runs refuses every counter with `WriterFenced` (engine and registry);
   bounds apply to a counter's transaction and it holds no advisory lock; its wait for a
   connection ends at the lock's bound (`StoreBusy("connection")` in about 0.5 s of a 30 s
   connection bound) and by `within`'s instant; the pool closes with the store.
4. Direct Postgres and transaction-mode PgBouncer behave alike; `tests/test_round_trips.py`
   passes on both against an unchanged `tests/baselines/round_trips.json`: an uncontended
   counter makes the round trips it made on a reader (the pool's check, `BEGIN`, its
   statement, `COMMIT`).
5. Relevant suites and the full database suites pass before merge; independent reviewers assess
   both correctness and the additional connection cost.

This increment does not claim that one tenant cannot affect another's tail latency:
unchained writes can still contend with other unchained writes, and a counter waits the lock's
bound at most for a connection another counter holds. E3's mixed load tests and E7's scale tests
must establish their own bounds. It also does not close the remaining exclusive-session work of
ADR-0033, including a decision waiting for a held usage-ledger row under the chain's lock.
