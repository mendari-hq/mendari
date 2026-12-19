# ADR-0028: An older writer is refused by the database

## Status
Accepted

Decided on 2026-11-28, for wave E1 of the engineering program (`notes/engineering.md`), under
the owner's instruction to build it. Its first draft was reviewed before any code by an
engineer who wrote none of it, with the released 0.1.2 and 0.2.0 from PyPI: the draft's fence
did not stop either, and this record is the design that does. It ships alone, as 0.2.1. The
bounds on waiting that the draft also held are
ADR-0029 (its own record, on its way), a release of their own: the step that cannot
be undone is kept apart from the one that changes how the engine behaves under load.

Two independent reviews of the merged release, before its tag, found where it fell short: a
migration's wait for its table without limit, a refused server's scheduled jobs that posted
and recorded, the hosted entry point migrating by default, words that claimed more than the
fence does, and a pin blind to a decision's record. What changed for each is said where it
belongs below, as "after the review of the release".

It changes no decision: an agent's outcome, its reasons and what becomes of each action are
as they were.

## Context

- **An older engine still writes.** Every engine reads the store's mark when it opens a
  database and refuses a newer one (`core/db.py`, `check_baseline`). 0.2.0 changed what a
  writer must do (ADR-0027: a held text is kept, free text is released by name) and kept the
  mark `mendari-engine/1`. So a 0.1.2 engine opens a 0.2.0 database and resolves a review by
  the old rules. Reproduced: 0.1.2 resolved, with a label alone, a review that 0.2.0 had
  recorded with a held text and two held actions; it chained the `contact` action as released
  and gave the text no verdict.
- **Raising the mark does not stop an engine that is running.** The mark is read at start
  only. Reproduced on Postgres: with the mark raised by hand under a running 0.2.0 server, it
  went on deciding (its chain grew from 3 events to 5 to 7), and the chain verified.
- **The site's upgrade migrates while the old engine serves** (`deploy/site/mendari-site`),
  and on a serverless platform old instances stay warm beside new ones.
- **Opening is enough to migrate.** Every writable open runs the migration hook: the server,
  and also `decide --db`, `eval --db`, `audit checkpoint`, a hold, `phi purge`, `mcp`. Once a
  migration exists, any one of these run from a newer release against a shared database
  would raise its mark and stop every engine that serves it.
- **The monitoring job reports success when it did not finish.** A run stops starting
  organizations after 180 s and records `ok` whatever it left; `deploy/site/jobs.sh` and the
  system checks then say every agent was checked. Its only state is one row for each job, so
  it cannot know where the last run stopped. Putting that right needs a table, and a table
  comes with a mark.

## Decision

1. **The chain's table refuses a writer that does not name the store's mark.**
   - `audit_events` gains a column, `writer`. Every chained insert names the number of the
     mark its engine writes.
   - `writer` is no part of an event's hash: the chain's format, its verification and every
     checkpoint already signed stay as they are. The column is a fence, not evidence (the
     lead's decision, when this was built).
   - The database refuses a new row whose `writer` is not the store's number, or is NULL, with
     a trigger before insert on both databases: on SQLite `WHEN NEW.writer IS NOT 2`, which
     rolls the transaction back; on Postgres a function that tests `NEW.writer IS DISTINCT
     FROM 2` and raises `check_violation` naming the table. The trigger reads the new row only,
     never one already there. Its message says what to do, and holds nothing of the row: `this
     database was migrated to mendari-engine/2: stop this engine and run the release that
     writes that mark`. Not a check constraint, as the first build had it: a check's refusal
     carries `Failing row contains (…)`, the refused event's whole row with its payload, into
     the older engine's error and the Postgres server's own log (found by the engineer who
     built the older releases' harness). And not a check of `writer = 2` alone in any form: a
     check passes when its expression is NULL, which is what an older insert names.
   - An older release's insert names no writer, so the database refuses it, whether that
     engine starts after the migration or was running through it, and nothing of its
     transaction is written. Measured on Postgres 16 with the released 0.2.0 running: the
     migration took 0.06 s; the server's next decision and review each failed and left the
     chain as it was (18 events before and after); an engine that names the mark wrote. On
     SQLite the same.
   - **What the fence does not stop.** It is on the chain's table: an older engine's writes
     outside the chain, in transactions that chain nothing, are taken until it is stopped.
     Reproduced by the review of the release, with 0.2.0 and 0.1.2 holding the database open
     through a migration: their chained inserts were refused, and their records of a job's
     run, a rate bucket, an alert's delivery, a session, a capability's version, a usage
     counter and a checkpoint were taken. What goes on is sign-in sessions, a user's profile,
     OAuth tokens, rate buckets, usage counters, alert deliveries and the alerts they post,
     the scheduled jobs' records, checkpoints, capability versions and the agent store's
     upload parts. None of them makes or changes a decision, an input, a note, a review, an
     action, a held text, a hold or an approval: each of those is chained. Stopping the older
     engine remains the operator's step, which the upgrade's order says first.
   - The comparison is equality, not "at least": a newer engine cannot write an older store
     either. The migration that raises a mark replaces the trigger, in its transaction.
   - The engine knows the refusal when it meets it (`WriterFenced`): at a chained insert the
     database refuses (SQLite's `SQLITE_CONSTRAINT_TRIGGER`; Postgres's `check_violation` on
     the chain's table); at readiness, which reads the mark with the chain's table when
     something asks it (the Kubernetes template's readiness probe every 10 s, `./mendari-site
     status` when it is run; the one-machine install's own healthcheck asks liveness, which
     reads nothing, and on the hosted service nothing asks unless a status page or a probe
     does), and so finds a newer release's migration before the next write; or at a scheduled
     job's start, whose first read is the mark. Until then its writes outside the chain go
     on, as an older release's do (above). From then on it writes nothing: an exclusive
     session is refused at once, and every connection refuses a write (SQLite `query_only`,
     Postgres `READ ONLY` transactions), each refusal raised as the one error. The server
     answers a write with a 503 before its route runs, a scheduled job with a 503 before any
     work (so it posts no pending
     alert again and records nothing: added after the review of the release, which saw a
     fenced monitor post the same alert at every run and record none), and any refusal met
     inside a route with a 503; readiness says `fenced`; the security log has
     `writer.fenced`. It does not exit: a platform that restarted it would meet the refusal at
     open. It answers a read only where reading writes nothing: with sign-in on, signing in, a
     session's refresh, a rate bucket and an agent's first use in the process (its deployment's
     record) are writes, so most routes answer 503 and nobody signs in; in open mode with the
     rate limits off, reads answer. The state is read from readiness and the log.
   - The registry's store is fenced the same way (`hub_events`), in the same step, and its own
     app answers a write with a 503 too.

2. **The marks become `mendari-engine/2` and `mendari-registry/2`**, by the first migration
   either store has had. An engine that reads `/1` only (0.1.2, 0.2.0) refuses the database
   when it opens it, its read-only commands included, with the message it already has for a
   newer schema.

3. **Only a named step migrates.**
   - Opening a store never raises its mark. `mendari migrate --db …` does: every store the
     database holds (the engine's, and the registry's where its tables are), each in one
     transaction under its own lock, a line a store of what it did; `--check` says what it
     would do and writes nothing. The site's `python -m mendari.install migrate` does the same
     for `DATABASE_URL`. A migration (`_migrate`) is told the version it found.
   - A server migrates when it starts only if told to (`MENDARI_MIGRATE=on`), the hosted
     entry point included: the operator sets it for Production and Preview, which have a
     database each, and never for Development. (The release first had the hosted entry point
     migrate unless told `off`. The review of the release found that importing it with
     `DATABASE_URL` alone migrated that database, under a warm 0.2.0 server using it: `vercel
     dev` with the project's settings pulled, or a preview sharing production's database by a
     misconfiguration, would migrate production. The lead's decision: told, as everywhere.)
     **Amended on 2026-12-16: no server start migrates an existing store.** See "Amendment" below.
   - An engine that meets an older store and was not told to migrate runs no DDL at all, not
     even `CREATE TABLE IF NOT EXISTS` (a new table would change the older database), and marks
     nothing; it reads what that schema lets it read where reading writes nothing (above), and
     refuses every write with the one error that names `mendari migrate` (`NotMigrated`; the
     database's own read-only refusals raised as it). A decision is refused before any
     provider sees the case, an evaluation before its run. A server in that state reports not
     ready with the reason (`not_migrated`), answers a write with a 503 and logs
     `store.not_migrated`: run the migration, then restart it. It stays `not_migrated` until
     it is restarted, the database migrated or not: its refusal never lifts while it runs.
   - **A migration waits for a table 5 s at most** (added after the review of the release;
     from 0.2.2 this wait is the lock's bound, `MENDARI_DB_LOCK_WAIT_S`, set in the open's
     first statement: [ADR-0029](ADR-0029-every-wait-is-bounded.md)).
     Once the schema's lock is held and the mark read, the migration sets its transaction's
     `lock_timeout` on Postgres (`MIGRATION_LOCK_WAIT_S`); a table another transaction holds
     longer than that makes it roll back and refuse, saying that another transaction holds the
     chain's table and to run the migration again. The store is as it was; `mendari migrate`
     and the site's step say so, each store's line said as soon as it is done (a store
     migrated before the one that refused stays migrated: each is its own transaction); a
     hosted cold start fails its request, and the next start tries again.
   - An empty database is still made at the current mark by whoever opens it first.

4. **The site's upgrade stops the old engine before it migrates,** then migrates by name and
   starts the new one. It stops the front, the jobs and the engine, runs the `migrate`
   service with the new image, and starts the version before again if that fails; it keeps
   the backup it made, by name, for a rollback (`backups/.upgrade`). Its rollback asks the
   older image first, with a read-only command (`mendari audit verify --since-checkpoint`,
   which an older release runs and refuses a newer mark with), and when the older release
   cannot open the database, says so before it changes anything: going back across a mark is
   a restore of the backup the upgrade took. `rollback --restore <file>` does that restore
   with the version before, and records the newer one again if it fails. A restore migrates
   the restored database with the version that will serve it before it writes to it (a
   backup an older release made).

5. **Two versions in CI.** A job installs 0.1.2 and 0.2.0 from PyPI and runs each against
   this release, on SQLite and on Postgres: started after the migration (it refuses at
   open), and running through it (its chained writes accepted afterwards: 0, nothing of a
   refused transaction kept, and the chain verifies). Each release adds the one before it.
   The job is `older-releases` (`tests/test_older_releases.py`, `uv run pytest -m older`); a
   running older server's decide, review and action routes answer 500 there and write
   nothing (nothing can change a released one), where this release's answer 503.

   *Note, 2026-12-15.* The job now runs one release, the latest published, and each new release
   replaces the one before it: the owner decided it, since nobody outside the project runs an
   earlier one. That release (0.5.1) is at the marks this tree writes, so no released engine is
   refused there at present. Until a mark rises again, the fence is proven with stores made by
   hand and an older writer's inserts (`tests/test_writer_fence.py`, `tests/test_migrate.py`,
   `tests/test_registry_migration.py`), and upgrades from releases before 0.5.1 are no longer
   tested. The fence itself and the migrations are unchanged. The scenarios that fence a release
   are kept, skipped, for each store (`tests/test_older_releases.py`, `tests/test_older_registry.py`)
   and run once its mark rises. The job's other tests are written for equal marks: a change that
   raises one rewrites those that fail.

   *Baseline update, 2026-12-16.* The sole pin is now 0.5.2. It retains engine
   `/5` and registry `/4`. Results from earlier release checks remain historical
   evidence. The suite installs only the current pin.

   *Baseline update, 2026-12-19.* The sole pin is now 0.6.0, at engine `/6` and registry `/4`,
   the marks this tree writes. While 0.5.2 was the pin the engine's mark had risen, so its four
   fence scenarios ran against a released engine, and this tree's migration refused that
   engine's writes, as they stand at the tag `v0.6.0`. They are skipped again until a mark
   rises. The migration from `/5` is tested on stores built at that mark, at each of its two
   layouts (`tests/test_migrate.py`, `tests/test_layout_manifests.py`,
   `tests/test_layout_releases.py`).

6. **The mark moves with what a writer writes.** A test pins, for each mark (`tests/pins/`):
   the schema; the kinds of chained event and the keys of each kind's payload; the keys of the
   documents a reader concludes from beside the chain; and the values of the closed
   vocabularies a reader branches on. A change to any of them without a new mark fails it,
   unless the pin records it as compatible, with a reason: a new optional key an older reader
   of the same mark can ignore is; a key whose absence changes what a reader concludes (as
   `free_text` was in 0.2.0), or a value it does not know where it branches (a new
   `disposition`), is not. What a released mark's pin held at the last tag cannot change: it is
   compared with the last tag's (a clone without tags cannot say, and skips it).
   - **Where each is read.** The schema is a new store's catalog; the kinds are read where they
     are listed, the engine's FHIR audit code systems and the registry's `REGISTRY_EVENTS`,
     which its writer now enforces; the documents are listed in the pin's module
     (`tests/support/writer_pin.py`, `DOCUMENTS`); a vocabulary the code declares (a `Literal`,
     an enum, a tuple) is pinned as declared, and a test holds the two equal.
   - **What is collected.** The keys and the values are built in many places, so they are
     collected from what the whole suite really writes: every insert and update a store's
     session runs, merged across the test workers and compared at the end of the run. A key,
     a document or a value no pin holds fails any run; on a whole run that passed, a pinned
     key nothing written carried fails too. Keys are collected at every depth: through an
     object keyed by data (answers by question, texts by output name, a confusion matrix twice),
     pinned as `.*` with its values' keys under it, and through lists (`[]`).
   - **The documents** (18 of the engine's, 3 of the registry's): a decision's record, which
     holds most of what a reader reads (its agent, answers, governance, data coverage and the
     `written` of ADR-0027); an evaluation's report; a grading round's rubric and report, and a
     grader's grades; an agent store version's checks, files, origin and problems, a
     promotion's authors and reports, a dataset's checks and a job's definition; a member's and
     an invitation's roles; a deployment's providers; the registry's version metadata and its
     signed acceptances and recalls. A document its writer never updates is collected from its
     inserts only: an update of it is a test tampering with it.
   - **The vocabularies:** an action's `disposition`, `effect`, `reason`, `source` and
     `free_text` (a held action, one a review releases only by name), a held text's `verdict`,
     a review's `human_override` (the FHIR export's confirmed review), a decision's `outcome`,
     `priority` and where its texts stand, a member's and an invitation's roles, a recall's
     `severity`.
   - **How complete.** The suite chains every listed kind (62 and 27) and writes every listed
     document. Not seen: a key only a path no test takes would write. Not collected, with why:
     what is sealed, whose plaintext no statement holds (a decision's kept input and evidence,
     a note, a held text, a session); what is written whole and only sent or verified as it was
     (an alert's body, a signed checkpoint statement, a client's JWK Set, which RFC 7517
     defines); an evaluation job's ledger and a grading round's (`mendari.ledger/1`,
     `mendari.written-ledger/1`: formats of their own, checked where they are read); a
     dataset's cases and a decision's kept input (the agent's own content: the input is pinned
     by its key alone); a body a client signed and the
     registry keeps as sent (a shared report); one value a row (`settings`, `hub_meta`); and
     the values of the tables' own columns (a row's state, a namespace's publisher type),
     which the schema pins by name only.
   - (The first pin collected the chain's payloads alone, one level deep, and no value: it did
     not see a decision's record, so it would not have caught 0.2.0's `written`. Found by the
     review of the release.)

   The job of point 5 is the proof; the pin is the tripwire that says a new mark is due.
   Neither catches a change of rules that touches no table, kind, key or value: that is what a
   record like this one is for.

7. **The monitoring job finishes and tells the truth.**
   - A table holds, for each day and organization, that it was monitored (`monitor_days`). A
     run lists the day's organizations, claims one before it starts it, so two runs never take
     the same one, and marks it done once it is; a run that stops leaves the rest for the next.
   - A claim never finished (a run that crashed, or was stopped mid-organization) is taken
     again once it is older than a run's time, 300 s, the function's limit, so a crash does
     not leave an organization unmonitored for the day (the lead's addition).
   - A run that left some is recorded `partial`, with how many (`left:<n>`); `ok` means the day
     is done; `failed` is an error. The system check turns to attention when a day ends with
     organizations not monitored, not at every run.
   - Once the day is done a further run does nothing, so calling the route again continues the
     work and never repeats an alert: no organization is monitored or alerted again. (Alerts
     still pending from before are sent again when due, as at every run.)
   - A run that leaves some sends no alert about them, since the next run may finish the day.
     The first run of a later day sends one alert naming the organizations the day before
     ended with unmonitored, once, whichever run comes first. It says what is known, how many
     of the day's organizations were not monitored and which, never why: the runs ran out of
     time, or a run that claimed one never finished it while no later run that day found the
     claim old enough to take again, or no run came. (It first said the runs ran out of time,
     which the review of the release found untrue for a held claim; the System view said the
     same, and now says only the count.)
   - `jobs.sh` calls it until none is left: six calls that start organizations at most,
     and while another run holds the rest, a call a minute, five minutes in all at most. The
     hosted schedule calls it three times, at 09:00, 09:10 and 09:20 UTC (three entries, each
     once a day). Both
     messages that said every agent was checked say how many were, and how many were not.

## What it costs

- **Decisions:** none changes. The demo agent's evaluation is the same before and after (326
  of its 600 test cases automate).
- **Round trips:** none added. The insert names one more column. Measured through a counting
  proxy on Postgres, a decision of the demo agent makes 19 round trips, 12 of them under the
  chain's lock, before this change and after it.
- **The trigger:** it reads the new row only. Measured per row inserted, 2.8 µs on SQLite
  (5.2 µs with it, 2.4 without) and below this machine's noise on Postgres (7.4 µs with it,
  9.3 without); a chained insert's whole session, with and without it, differed by 60 to
  90 µs in 2 to 6 ms.
- **The migration:** one more column, a trigger that reads no existing row, and an empty
  table: 0.09 s on Postgres and 0.01 s on SQLite for a store of 5,500 events (0.06 s measured
  by the review with the first build).
- **The migration's wait for its table, 5 s at most.** On Postgres its `ALTER TABLE` takes the
  chain's table whole, so it waits for every transaction that holds it, as a verification or
  an export reading the chain in one snapshot does until it ends; and while it waits, every
  other reader of the table queues behind it, readiness's read of the mark among them, and
  every chained write of every engine waits for the schema's lock it holds. Measured by the
  review of the release on Postgres 16, with a REPEATABLE READ reader of `audit_events`:
  `mendari migrate` waited 8.1 s, until the reader committed (without limit in general), a
  plain count from another connection waited as long, and readiness reported `unreachable`
  on every instance. Bounded now (point 3): for 5 s at most, readers and chained writers wait
  and readiness may say `unreachable`; then the migration gives up with the store as it was
  (measured here: refused after 5.03 s), and runs again once the reader is done. On SQLite a
  reader holds no writer back (WAL).
- **Going back:** once 0.2.1 has migrated a database, 0.2.0 and 0.1.2 cannot open it. Going
  back is a restore. That was already true of 0.1.2 once a text was held; now the database
  says so. Beside the fence, 0.2.1 holds the monitor's day (point 7), which needs the table
  the mark comes with; nothing else in it changes behaviour, so that the release that cannot
  be undone is as small as it can be. On the hosted service, going back is a restore of the
  database (Neon's history: a branch from a point in time before the migration) and a
  deployment of the older release on it: never Instant Rollback, a Rolling Release or a staged
  promotion across a mark, each of which leaves production on a deployment that cannot open
  the database.
- **An upgrade has a gap.** A site's engine is stopped for as long as the migration and the
  start take. On the hosted service an instance of the old release that is still warm answers
  an error to a chained write until the platform retires it, and writes what is not chained
  meanwhile (point 1).
- **A step to run.** An operator who does not use the site's script runs `mendari migrate`.
  A newer engine pointed at an older database by mistake now refuses to write, where it used
  to migrate it under everyone.
- **Every change of schema raises the mark,** and so fences the release before it, until
  wave E6 separates what the tables are from what a writer must know. One number for now.

## Consequences

- An upgrade is forward only, and enforced by the database: the changelog's "stop every
  older instance first" is no longer the only thing between an old engine and a new store.
- The engine's store is no longer at `/1` (ADR-0026 said every format the first release
  writes is at `/1`): the schema's baseline is still the first release's, and it now has one
  migration.
- The security log gains `writer.fenced`, `store.migrated` and `store.not_migrated`.
- Readiness reads the schema's mark with the chain's table, where it read the chain's table
  alone, and says `not_migrated` or `fenced` beside `ok` and `unreachable`; each scheduled job
  reads the mark first.

## Amendment: no server start migrates (2026-12-16)

Point 3 let a server migrate when it started with `MENDARI_MIGRATE=on`, and the hosted deployment
set it. Every merge to `main` deploys, so a merged raise of the mark would have migrated
production at its first cold start: under warm instances of the release before, with no writer
stopped, no restore point and nobody asking. [ADR-0040](ADR-0040-replay-upgrades-and-recovery.md)
already forbids that setting from starting an activation that needs a drain, and every raise of
a mark fences the writers before it. So:

- A server start makes an empty database and migrates no existing one, through `mendari serve`
  and the hosted entry point alike. It opens an older one to read only, as a server that was not
  told to always did: `not_migrated` on readiness, a 503 to each write, until the named step has
  run and the server is started again.
- `MENDARI_MIGRATE=on` is still taken, so that a deployment that sets it starts, and has no effect
  on an existing store. The server says so in its log. Any value but `on` and `off` still stops it.
- `create_app` no longer takes `migrate`, and the security log no longer has `store.migrated`.
- The cost: a deployment across a mark answers writes with a 503 from its first start to the end
  of the named step. Such a step needs the writers stopped anyway.
- A migration deletes the store's `layout` row with the mark it was written under, in the schema's
  own script, and refuses, before any change, a store holding an object the new mark's catalog does
  not name: it could never be opened again.

`tests/test_later_mark.py` proves each with a fictional release that writes the next marks.

## Not decided here

- **Bounds on waiting.** ADR-0029, the next release.
- **A change of tables an older writer can live with.** Wave E6: migrations that expand,
  then contract, and a fence that tells the two apart.
- **A change of rules that touches no table, kind or key.** No test finds it. The two
  versions in CI find what it does to a held decision only if a scenario exercises it; each
  such record names the scenario it adds.

## Alternatives considered

- **The check in the write only** (the first draft: the mark read with the chain's head).
  Only a release that has the check makes it. It stops neither 0.1.2 nor 0.2.0, as
  reproduced.
- **Raise the mark and nothing else.** It stops an old engine at its next start and leaves
  one that is running.
- **A check constraint on Postgres** (the first build: `CHECK (writer IS NOT NULL AND writer =
  2) NOT VALID`). It refuses the same inserts, and its refusal carries the refused row, its
  payload included, into the writer's error and the server's log. A trigger refuses them with a
  message of its own.
- **A floor instead of equality** (a trigger that reads the least writer from a setting). A
  floor is raised with no change of schema, and it lets a newer engine write an older store
  before anyone migrated it.
- **Exit when fenced.** A platform restarts what exits, and each start would meet the
  refusal at open: a loop where a 503 and "not ready" say the same once.
- **Migrate at open, as before, with the fence beside it.** Then a command run from a newer
  release against a shared database fences everyone serving it, by accident.
- **Keep the monitoring job's place in the log of runs.** That log holds one row for a job,
  with a short code: no place and no day. A place kept there moves when organizations come
  and go, two runs read the same one, and a crash overwrites it.
