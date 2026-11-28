# ADR-0028: An older writer is refused by the database

## Status
Accepted

Decided on 2026-11-28, for wave E1 of the engineering program (`notes/engineering.md`), under
the owner's instruction to build it. Its first draft was reviewed before any code by an
engineer who wrote none of it, with the released 0.1.2 and 0.2.0 from PyPI: the draft's fence
did not stop either, and this record is the design that does. It ships alone, as 0.2.1. The
bounds on waiting that the draft also held are
[ADR-0029](ADR-0029-every-wait-is-bounded.md), a release of their own: the step that cannot
be undone is kept apart from the one that changes how the engine behaves under load.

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
   - The database refuses a new row whose `writer` is not the store's number: on Postgres a
     check constraint that is not validated against the rows already there, on SQLite a
     trigger before insert. Events are never updated, so the constraint only ever meets new
     rows.
   - An older release's insert names no writer, so the database refuses it, whether that
     engine starts after the migration or was running through it, and nothing of its
     transaction is written. Measured on Postgres 16 with the released 0.2.0 running: the
     migration took 0.06 s; the server's next decision and review each failed and left the
     chain as it was (18 events before and after); an engine that names the mark wrote. On
     SQLite the same.
   - The comparison is equality, not "at least": a newer engine cannot write an older store
     either. The migration that raises a mark replaces the constraint, in its transaction.
   - The engine knows the refusal when it meets it (`WriterFenced`): every write answers 503
     and the instance reports not ready. It does not exit: a platform that restarted it
     would meet the refusal at open.
   - The registry's store is fenced the same way (`hub_events`), in the same step.

2. **The marks become `mendari-engine/2` and `mendari-registry/2`**, by the first migration
   either store has had. An engine that reads `/1` only (0.1.2, 0.2.0) refuses the database
   when it opens it, its read-only commands included, with the message it already has for a
   newer schema.

3. **Only a named step migrates.**
   - Opening a store never raises its mark. `mendari migrate --db …` does, and says what it
     did; `--check` says what it would do.
   - A server migrates when it starts only if told to (`MENDARI_MIGRATE=on`). The hosted
     entry point is told for its own environment's database: production and every preview
     have one each.
   - An engine that meets an older store and was not told to migrate reads what that schema
     lets it read (the read-only commands), and writes nothing. A server in that state
     reports not ready with the reason and answers 503: run the migration.
   - An empty database is still made at the current mark by whoever opens it first.

4. **The site's upgrade stops the old engine before it migrates,** then migrates by name and
   starts the new one. Its rollback reads the mark first and, when the older release cannot
   open it, says so before it changes anything: going back across a mark is a restore of the
   backup the upgrade took.

5. **Two versions in CI.** A job installs 0.1.2 and 0.2.0 from PyPI and runs each against
   this release, on SQLite and on Postgres: started after the migration (it refuses at
   open), and running through it (its chained writes accepted afterwards: 0, nothing of a
   refused transaction kept, and the chain verifies). Each release adds the one before it.

6. **The mark moves with what a writer writes.** A test pins, for each mark, the schema, the
   kinds of chained event and the keys of each kind's payload. A change to any of them
   without a new mark fails it, and a pin of a released mark cannot be edited: it is compared
   with the last tag's. The job of point 5 is the proof; the pin is the tripwire that says a
   new mark is due. Neither catches a change of rules that touches no table, kind or key:
   that is what a record like this one is for.

7. **The monitoring job finishes and tells the truth.**
   - A table holds, for each day and organization, that it was monitored. A run claims an
     organization before it starts it, so two runs never take the same one, and a run that
     stops leaves the rest for the next.
   - A run that left some is recorded `partial`, with how many; `ok` means the day is done;
     `failed` is an error. The system check turns to attention when a day ends with
     organizations not monitored, not at every run.
   - Once the day is done a further run does nothing, so calling the route again continues
     the work and never repeats an alert.
   - `jobs.sh` calls it until none is left, a bounded number of times; the hosted schedule
     calls it three times. Both messages that said every agent was checked say how many
     were, and how many were not.

## What it costs

- **Decisions:** none changes. The demo agent's evaluation is the same before and after (326
  of its 600 test cases automate).
- **Round trips:** none added. The insert names one more column.
- **The migration:** one more column and a constraint that reads no existing row: 0.06 s
  measured, whatever the table's size.
- **Going back:** once 0.2.1 has migrated a database, 0.2.0 and 0.1.2 cannot open it. Going
  back is a restore. That was already true of 0.1.2 once a text was held; now the database
  says so. 0.2.1 holds nothing else that changes behaviour, so that the release that cannot
  be undone is the smallest one.
- **An upgrade has a gap.** A site's engine is stopped for as long as the migration and the
  start take. On the hosted service an instance of the old release that is still warm
  answers 503 to a write until the platform retires it.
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
- The security log gains `writer.fenced` and `store.migrated`.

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
