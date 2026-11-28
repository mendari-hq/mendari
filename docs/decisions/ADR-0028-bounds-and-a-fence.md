# ADR-0028: Bounds and a fence

## Status
Proposed

Drafted on 2026-11-28 for wave E0 of the engineering program (`notes/engineering.md`), and not
yet reviewed. It changes no decision: an agent's outcome, its reasons and what becomes of each
action are as they were. It changes what the engine does when it is overloaded, when a database
or an upstream stalls, when an older engine meets a newer database, and when a job does not
finish.

## Context
Read from the code and measured on 2026-11-28 (`notes/engineering.md`):

- **An older engine still writes.** Every engine reads the store's mark when it opens a
  database and refuses a newer one (`core/db.py`, `check_baseline`). 0.2.0 changed what a
  writer must do (ADR-0027: a held text is kept, free text is released by name) and kept the
  mark `mendari-engine/1`. So a 0.1.2 engine opens a 0.2.0 database and resolves a review by
  the old rules: a label releases free text. The changelog asks the operator to stop every
  0.1.2 instance first. Nothing enforces it. And a mark is read at start only, so an engine
  that was running before an upgrade keeps writing after it.
- **Nothing bounds a wait on the database.** A writing transaction takes one advisory lock,
  which every organization shares (`_CHAIN_LOCK`), and holds it until it commits. No lock,
  statement or idle-transaction timeout is set but in `ping`. A writer that stalls with the
  lock (a frozen serverless instance, a connection half open) stops every write in every
  organization for as long as the server keeps its connection.
- **A waiting writer holds a connection.** The pool has four, for reads and writes. Four
  writers waiting for the lock leave that process nothing to read with: the review queue and
  the audit list wait behind them.
- **Slow model calls take every thread.** Every route is a blocking function on the default
  pool of 40 threads, and so is the admission check that runs before each (`_guard`, `admit`).
  Forty decisions waiting on an upstream that takes 10 s leave no thread for liveness, the
  review queue or a hold. Nothing bounds decisions in flight, and nothing stops calls to an
  upstream that has stopped answering. A retry waits a fixed time, so callers that failed
  together retry together.
- **`repeat` and `check` ask in series.** Three runs of a 5 s call take 15 s, inside the same
  decision deadline.
- **The monitoring job reports success when it did not finish.** A run stops starting
  organizations after 180 s and records `ok` whatever it left (`scheduled_run(store,
  "monitor", ok=True)`); `deploy/site/jobs.sh` then prints "every agent was checked for
  drift". The next day's run starts one organization later, so on a deployment with more
  organizations than a run reaches, some wait many days.
- **A stop cuts decisions in flight.** Nothing drains. A decision the store recorded may lose
  its answer, and the caller asks again.

## Decision

1. **A writer that does not know the rules cannot write.**
   - The engine store's mark becomes `mendari-engine/2`, and this release migrates a store
     marked `/1` to it, in the schema lock, as the first migration (`_migrate`). An engine
     that reads `/1` only (0.1.2, 0.2.0) then refuses the database when it opens it, with the
     message it already has for a newer schema.
   - Every chained write reads the mark with the chain's head, in the same statement
     (`_append_many`), and refuses to write when the mark is not the one this release writes
     (`WriterFenced`). A chained write runs in an exclusive session, and a migration runs
     under the same lock, so the mark cannot change between the check and the write. This is
     what stops an engine that was already running.
   - An instance that is fenced answers 503 to every write and reports not ready. It does not
     exit by itself: a platform that restarts it would meet the refusal at open.
   - The number moves with the rules. A test pins, for each mark, a hash of what a writer
     writes (the schema and the kinds of chained event). Changing either without a new mark
     fails the test, with the reason.
   - One number for now: it stands both for what the tables are and for what a writer must
     know. Wave E4 separates the two, so that a change of tables an older writer can live
     with does not fence it.

2. **Every wait on the database is bounded** (Postgres; SQLite keeps its busy timeout, read
   from the same setting).
   - An exclusive session's first statement sets, for that transaction only, how long it may
     wait for a lock, how long one statement may run and how long the transaction may sit
     idle, and then takes the chain's lock: one round trip, as today
     (`SET LOCAL lock_timeout = …; SET LOCAL statement_timeout = …; SET LOCAL
     idle_in_transaction_session_timeout = …; SELECT pg_advisory_xact_lock(…)`).
     Checked on Postgres 16: the lock timeout does bound a wait for an advisory lock
     (SQLSTATE 55P03), the settings end with the transaction, and a transaction left idle is
     ended by the server, which frees the lock.
   - Defaults: 5 s for a lock (`MENDARI_DB_LOCK_WAIT_S`), 30 s for a statement
     (`MENDARI_DB_STATEMENT_S`), 15 s idle (`MENDARI_DB_IDLE_S`). The schema lock at start
     waits 60 s, since cold starts take it in turn.
   - Taking a connection from a pool waits at most the lock's time.
   - Each of these ends as one error, `StoreBusy`, which a route answers with 503 and
     `Retry-After`. A wait is never silent and never without an end.

3. **Readers never wait behind writers.** A process has two pools: one for reads (4 by
   default, `MENDARI_DB_POOL`) and one for exclusive sessions (1 by default,
   `MENDARI_DB_WRITERS`). With one writing connection, at most one writer for each process
   waits in the database for the chain's lock; the others wait in the process, and no reader
   waits for either.

4. **Slow model calls cannot starve the rest.**
   - The thread pool's size is set, not inherited (`MENDARI_THREADS`, 40).
   - At most `MENDARI_MAX_DECISIONS` decisions run in a process at once (32 by default, and
     never more than the threads less 8). A request for one more is refused at once with 503
     and `Retry-After: 1`, before it takes a thread. It is not queued: a queue hides overload
     from the caller and holds what the caller would otherwise retry elsewhere. A deployment
     with several organizations may also bound each (`MENDARI_MAX_DECISIONS_PER_ORG`, unset
     by default).
   - It covers every route that runs an agent: the decide routes, the FHIR ones, CDS Hooks,
     a SMART launch's decide and `$decide`.
   - Liveness (`GET /api/health` with no credential) is answered on the event loop, with no
     thread and no database.
   - A breaker for each upstream origin: after 5 failures in a row to reach it (a timeout, a
     refused connection, a 5xx), calls to it fail at once as `provider_unavailable` for 10 s,
     then one call is let through to try. A failed provider already sends a decision to a
     person (the policy's cap), so an upstream that is down costs a caller milliseconds, not
     the deadline.
   - A retry's wait is drawn at random up to its backoff (full jitter). A `Retry-After` the
     upstream sent is kept.

5. **`repeat` and `check` ask at once, with the answers they give in series.** `repeat`
   makes its first call alone (canned answers stop it there, as today) and the others
   together; the results are read in the order of the runs. `check` asks both members
   together. What differs is cost on a failure: a member that would not have been asked
   after the other failed is now asked.

6. **The monitoring job finishes and tells the truth.**
   - A run that left an organization unmonitored is recorded `failed`, with how many.
   - A run starts where the last one stopped, and once every organization has been monitored
     that day, a further run that day does nothing. So calling the route again continues the
     work, and never repeats an alert.
   - `jobs.sh` calls it until none is left, a bounded number of times, and says how many were
     not reached if any are. The hosted schedule calls it three times, ten minutes apart.

7. **A stop lets decisions in flight finish.** On a stop signal the server reports not
   ready, refuses new decisions with 503, and waits up to `MENDARI_DRAIN_S` (30 s) for those
   in flight. The site's compose file gives the container that long plus ten seconds.

## What it costs

- **Decisions:** none changes. The demo agent's evaluation is the same before and after (326
  of its 600 test cases automate), and a test holds it.
- **Refusals that were waits:** a request beyond the bound, or one that meets a busy store,
  gets a 503 where it used to wait. A caller has to retry. Until wave E2 gives requests an
  idempotency key, a retry after a decision was recorded and its answer lost is a second
  decision, as it is today.
- **Round trips:** none added. The timeouts ride on the lock's statement and the mark on the
  head's read.
- **Connections:** five for each process by default, where there were four.
- **Going back:** once 0.2.1 has opened a database, 0.2.0 and 0.1.2 refuse it. Going back is
  a restore of the backup the upgrade takes. That was already true of 0.1.2 once a text was
  held; now the database says so.
- **Model calls on a failure:** `check` and `repeat` may make a call they would have skipped.

## Consequences

- An upgrade is forward only, and enforced: the changelog's "stop every older instance
  first" becomes something the database does.
- A deployment that was overloaded and slow becomes overloaded and explicit. Dashboards and
  clients see 503s with a retry time. The security log gains `store.busy`, `decide.shed`,
  `upstream.open` and `writer.fenced`.
- Two settings change what an operator may need to raise: the bound on decisions and the
  writing connections. Both are in the operations guide with how to choose them.
- The engine store is no longer at `/1` (ADR-0026 said every format the first release writes
  is at `/1`): the schema's baseline is still the first release's, and it now has one
  migration.

## Not decided here

- **Fewer round trips under the lock.** The measurement says a decision makes about 12 while
  holding it. That is wave E3. This record only bounds the wait.
- **A limit on a reading statement.** A read sets no timeout of its own here: doing so costs
  a round trip for each read, or a connection setting a pooler refuses. A read is bounded by
  the pool's wait and by the request. Wave E3 revisits it with the round trips.
- **Idempotency.** Wave E2.
- **A bound for each upstream on calls in flight,** beside the breaker. The shared client
  already holds at most 64 connections; a bound by origin waits for the metrics of wave E1.
- **Breakers shared between instances.** Each process learns by itself that an upstream is
  down. Sharing it needs a write for each failure.
- **Asynchronous I/O.** Not planned: to be measured again after wave E3.

## Alternatives considered

- **Raise the mark and nothing else.** It stops an old engine at its next start and leaves
  one that is running. The check in the write costs nothing, since the head is read anyway.
- **A lock for each organization.** It would shorten waits between organizations and give up
  the one order of events. The measurement says the time is round trips, not contention
  between organizations as such, and wave E3 removes those.
- **Set the timeouts on the connection.** A pooler in transaction mode does not keep a
  session's settings, and refuses them at start. `SET LOCAL` in the lock's own round trip
  works behind any pooler.
- **One pool, with a share kept back for reads.** It needs a count of who is writing in the
  process as well as the pool's own, and still lets several writers wait in the database.
- **Queue a decision beyond the bound for a short time.** It trades a refusal the caller
  sees for latency the caller cannot tell from a slow model, and it holds the caller's
  connection while it waits.
- **Skip a later run of `repeat` once the first cannot automate.** It makes fewer calls, and
  it changes what the agent answers: a later run can change the majority, the confidence and
  the proposed actions. That is a change of the algorithm, to be evaluated as one, not an
  engineering change.
- **Record each organization's monitoring in a table of its own.** The runs' log already
  holds what a run needs to know: where the last one stopped, and whether the day is done.
