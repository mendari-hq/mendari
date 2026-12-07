# ADR-0033: Fewer round trips under the chain's lock, and groups behind a trigger

## Status
Accepted (by the owner on 2026-12-06, after two independent design reviews)

Drafted on 2026-12-06 from the survey of pull request #433 (`survey/integrate`, since merged as
main's `4c39222c`), section 1: hotspot 4 (the work a decision holds under the chain's lock),
change 7 (wave W10: one head read and one insert statement a transaction) and change 12 (group
commit, which the survey called "the only route to about 100x throughput" and sent to a record
because it changes how failures are answered). Measured before any code, with a throwaway
prototype kept with this record's working notes, outside the repository (`survey/adr/measure/`,
and for this revision `survey/adr/revise-0033/`).

Then reviewed before any code by two engineers who wrote none of it, each measuring what it
claimed on `mendari-pg-test` with scripts of their own, kept beside it (`survey/adr/review-0033/`
and `survey/adr/review0033/`): 6 High, 13 Medium, 8 Low, 3 Nit — all 30 findings incorporated
below, four of them in part (R1-4, R1-5, R2-1 and R2-3), each with the evidence for what was not
taken. "What the design reviews found" lists every finding and what was done. Their scripts were
run again for this revision, or their figures measured again by its own, and agreed. The draft
was titled "Decisions commit in groups, once one round trip is not enough"; the reviews moved
what it decides now, and the title follows.

Stage 1 was built on 2026-12-06 on `adr/0033-stage1`, test first: points 2, 3 and 6. An
engineer who wrote none of it then re-checked the build, and each of the 22 findings was fixed,
two of them in part ("The re-check of the build"). Where building it departed from the text
below, the text says what was built, and "What building it found" says what and why. Two of its
asks wait on others: the trial through the hosted pooler (Neon), a script
(`scripts/trial_pooler.py`) the owner runs against the pull request's Neon preview branch before
stage 1 is merged, since stage 1 was built where neither can be reached; and the CI runner's own
rates in its bench baseline (`bench_chain_ci.json`), which only runs on that runner write.
Group commit and point 4's function are not built. Built, the bench measured 2.6 to 4.8 times
main's decisions a second with the database 1 or 5 ms away and its 8 callers (the prototype's
5.3 to 10.6 times were with 64), and 1.20 times at the one-machine install's shape, 28 callers
(1.35 through PgBouncer), the lock held 59% of each second there and the p95 lower ("What
building it found", Measured).

It decides:

1. **Stage 1, as wave E3's first trial** (point 2): the record sends its read with `BEGIN` and its
   one statement with `COMMIT`, so a decision holds the chain's lock for one round trip, where it
   holds 11 today and the draft's stage 1 held three. Measured where the lock binds: 5.3 to 5.6
   times today's decisions a second with the database 1 ms away, and 10.0 to 10.6 times at 5 ms;
   at the one-machine install's shape, 1.41 times, its lock no longer what binds.
2. **A cut commit is looked up, for every decision** (point 3, amending ADR-0029): the
   transaction's id comes back before anything that can commit is sent, and a `COMMIT` cut on the
   client is answered from the database's own record of that transaction, not as an error whose
   outcome is unknown.
3. **What the rest of E3 keeps if it writes in one round trip** (point 4): the id first, the rows
   in chain order, times compared as instants, and, for a function, a fence it cannot defeat.
4. **Group commit waits for a trigger a deployment can read** (point 5): the lock's hold and
   waits measured at the server, across every instance, with the commit's own cost measured
   where it is paid. Its design is the record of the wave that builds it, after E3, E4 and E7;
   this record keeps what that design must hold.

Stage 1 changes no table, event kind or payload key: `mendari-engine/3` and its pin
(`tests/pins/mendari-engine-3.json`) stay as they are, and a release carrying it can be taken
back to the release before it without a restore. It adds no schema object, dependency or
setting. It changes no decision: the demo agent stays at 326 of 600 automated. ADR-0032 stays
reserved for the provider layer (`notes/engineering.md`).

## Context

Read from main (`4c39222c`) and measured on 2026-12-06 on a shared 10-core machine (Darwin
24.6.0, arm64; Python 3.12.12, psycopg 3.3.6; Postgres 16.16 in the container `mendari-pg-test`,
in Docker Desktop's Linux VM, `synchronous_commit` and `fsync` on), each figure with the load
average it was taken at, which other work on the machine moved between 4.5 and 26.

- **One lock orders every chained write, and a decision holds it through its commit.**
  `_Decisions.record` (`src/mendari/core/audit/_decisions.py:62-202`) opens one exclusive
  session (`:100`) whose `BEGIN` takes the chain's advisory lock (`core/db.py:343`, the key
  `_CHAIN_LOCK` of `core/audit/_schema.py:25`), which every organization shares and `COMMIT`
  releases. It has to be held that long: a writer that let go before its commit could leave the
  next one chained after a row that then rolls back. The unique index on `prev_hash`
  (`_schema.py:301`) refuses a second writer after the same head (ADR-0031: a chain with no lock
  does not fork on Postgres, it is refused).
- **Under it, a decision's record runs 8 to 15 statements, a round trip each.** For ex-01 (AUTO,
  one action, one usage row) under PHI `encrypt`, 10: the retired-key check (`_base.py:196`), the
  decision's row (`_decisions.py:111`), a head read and an insert for `decision.created`
  (`_chain.py:83`, `:96`), the key's check again and the action's note (`_notes.py:40-68`), a head
  read and an insert for `action.proposed`, the usage (`_decisions.py:188`) and the sealed input
  (`:189-200`). For ex-07 (HUMAN_REVIEW), 15. `tests/baselines/round_trips.json` holds 5 to 15 for
  the decide scenarios (10 of a signed-in AUTO's 29 round trips; 15 for HUMAN_REVIEW), and the
  lock ratchet 22 for `_Decisions.record` (`tests/baselines/lock_ratchet.json`; its most, 67, is
  `_Rotation._apply_inputs`). The head is read again for each kind of event (`_append_many`,
  `_chain.py:54-116`), the key's state again for each note, and the input and each note are
  sealed while the lock is held. The record's canonical text is already made before the lock
  (`_decisions.py:97-99`).
- **So the lock is held for round trips, and where it binds it is the deployment's ceiling.** The
  bench (`tests/baselines/bench_chain.json` as main holds it, 2026-12-04; its holds are timed
  from the lock's answer to `COMMIT`'s), 8 callers: 57.91 decisions a second with the database
  1 ms away, the lock held 16.99 ms at the median (1000 / 16.99 = 58.9), and 15.90 at 5 ms, held
  61.31 ms (16.3). Two processes: 58.38 and 16.02. A second process adds nothing at a distance.
- **At 0 ms the lock binds too, once callers overlap.** The database on the same machine is the
  one-machine install's shape (`deploy/site/docker-compose.yml`: one engine, 2 writers at `:44`,
  32 decisions at once at `:46`). There, in the bench, 8 callers hold the lock 152.35 x 6.227 ms
  = 95% of each second, each waiting 5.695 ms for it at the median, longer than it holds it; two
  processes hold it 181.26 x 5.38 ms = 97.5%, each waiting 15.77 ms; only one caller leaves it
  mostly free (70.37 x 4.543 ms = 32%). The hold itself rises from 4.5 ms alone to 6.2 ms with
  8 callers: between its statements, the thread that holds the lock waits for Python's
  interpreter. The draft said that at 0 ms the work outside the lock binds first: it does not.
- **A process has limits of its own.** A decision makes about 16 more round trips in 4 sessions
  outside the lock (29 in all on the signed-in route), on a pool of 4 readers; an exclusive
  session takes one of 2 writers (`core/db.py:306`), waited for 30 s at most (`connect_s`, `:304`,
  the bound ADR-0029 point 2 chose when a 5 s wait refused 23 of 96 decisions in a burst and 30 s
  refused none); a process runs 32 decisions at once at most (`MENDARI_MAX_DECISIONS`,
  `settings.py:181`). Four readers carrying 16 round trips a decision allow one process about
  4000 / (16 x the round trip in ms) decisions a second: about 175 at 1.43 ms and 45 at 5.48 ms
  (modelled).
- **A `COMMIT` cut on the client is an error whose outcome is unknown.** `_transaction`
  (`core/db.py:2026-2087`) raises a `COMMIT` the watchdog cut as the driver raised it, a 500,
  since it may have committed; a cut of any other statement is `StoreBusy` (`:1797-1804`), which
  `retried` (`:547`) tries again within the decision's time (`core/decision.py:1129-1133`).
  ADR-0029 left it so. Every call's client bound is its statement bound and the margin
  (`_client_s`, `core/db.py:809-812`: 30 + 5 s), `BEGIN`'s with its lock wait included.
- **The commit's own cost, c, is nearly nothing here, and that is the VM's, not a disk's.** A
  one-row `COMMIT` took 0.28 to 0.37 ms with `synchronous_commit` on and 0.28 to 0.29 ms with it
  off, against a round trip of 0.31 ms (review 1's script, run again, load 5.8), and 0.28 to 0.30
  against 0.27 to 0.28 ms (review 2's, the same load): the flush adds 0 to 0.17 ms across these
  runs, this revision's earlier ones and the reviewers' own. A durable disk on Linux, or a
  hosted Postgres that answers `COMMIT` once a quorum holds its log (Neon's safekeepers), costs
  more; neither was measured. Every ceiling below that rests on a hold is conditional on c.
- **SQLite holds no lock across a round trip.** On main (whose SQLite connections are kept since
  #433, wave W1), a record of ex-01 takes 0.33 ms at the median and of ex-07 0.52 ms; 8 threads
  record 1,872 a second; `BEGIN IMMEDIATE`, one insert and `COMMIT` alone take 0.066 ms (load
  9.4). That is on macOS: the store sets only `journal_mode=WAL` (`core/db.py:1575`), so
  `synchronous` is SQLite's FULL, whose `fsync` does not flush the drive's cache there without
  `fullfsync`; on Linux a commit costs what the disk's flush costs, not measured here. Before #433
  (`8ac2ca50`): 2.17 ms, 2.45 ms and 865 a second (load 6.3).
- **The survey estimated and did not measure** "3–5x throughput at 1–5 ms" for W10 (§1.4,
  change 7), and called group commit "the only route to about 100x throughput" (§1.3).
- **Wave E3 plans this write.** Statement 4 of `docs/engineering-standard.md`: "No lock is held
  across a round trip to the database, anywhere", held by a counter that "fails on more than one
  statement between taking the chain's lock and the commit" (`tests/lock_ratchet.py`). E3
  (`notes/engineering.md`): "One statement under the lock, for every exclusive session; an
  exemption is named and bounded", tried first as throwaway versions: "one query of several
  statements with the hash in SQL, pipeline mode, and a function, each through PgBouncer and the
  hosted pooler". The program's review item 3 sequenced the waves so that the chained write is
  rewritten once: "The write path (E3) comes before the retry contract (E4), which adds its
  conditions to the one write" (`notes/engineering.md:134`).
- **How this record measured.** A prototype replays, in a database of its own on
  `mendari-pg-test` (dropped after) and under an advisory key of its own, the statements and
  parameters main's record runs for ex-01, captured from the engine (PHI `encrypt`, AUTO, one
  action, one usage row), in each shape of point 1, with the database 0, 1 or 5 ms away through
  the tests' delay proxy (`tests/support/delay_proxy.py`, in a process of its own). Under
  contention each caller also makes 16 round trips outside the lock and spends 3 ms of CPU a
  decision, through a pool of 4 readers a process, as served, or a connection of its own. Every
  run's chain was verified after, hashed again in Python. Its shape of today reproduces the
  engine's bench within about 15%: four processes record 56.3 to 59.0 decisions a second at 1 ms
  and 13.7 to 14.3 at 5 ms (the bench, with one or two: 57.9 to 58.4 and 15.9 to 16.0), the lock
  held 16.1 to 16.4 ms and 67.0 to 69.8 ms (the bench: 17.0 and 61.3 to 65.5). This revision
  adds the shapes w10c, w10p and w10ps (`revise-0033/variants2.py`), the server's own stamps of
  each hold (`holds.py`, `holds_today.py`), several processes for every shape (`proto2_multi.py`),
  bursts of decisions that reach their record at once (`burst.py`), and runs taken again where
  the machine was busy (point 1).

## Decision

### 1. The shapes of the write, measured

| Shape | What is sent | Round trips the lock is held |
|---|---|---|
| Today | `BEGIN` with the lock; 10 statements, a round trip each; `COMMIT` | 11 |
| w10, the draft's stage 1 | `BEGIN` with the lock; the read; one statement; `COMMIT` | 3 |
| w10c | the read carried in `BEGIN`'s message; one statement; `COMMIT` | 2 |
| **w10p: stage 1, as revised** | the read carried in `BEGIN`'s message; one statement and `COMMIT` in one pipeline, one Sync at its end | 1 |
| w10ps | as w10p, with psycopg's `Pipeline.sync()` between the statement and `COMMIT` | 2: the Sync waits for the statement's answer |
| The function, the draft's stage 2 | `BEGIN`, the lock, the prototype's PL/pgSQL function `adr33_append` (it reads the head, hashes in SQL and inserts) and `COMMIT`, in one pipeline | 0 |
| Groups | the prototype's batcher (leaders and followers, two leaders) on w10, on w10p or on the function | as the shape batched, for B decisions |

**Held, and the record's time, alone.** One decision at a time (B = 1), or B in one transaction,
the median of 150 at each distance (100 for today), in two runs (loads 14.7 to 18.3, then 8.7 to
13.2; today's, one run at 5.8 to 6.2). The hold runs from the lock's grant to the end of
`COMMIT`. It is read at the server: `clock_timestamp()` just after the lock (a statement after it
in `BEGIN`'s message, or the read carried with it) and at the end of the write (its `RETURNING`,
or a statement after the function), to which is added the round trip before `COMMIT` reaches the
server where there is one (today, w10, w10c, w10ps; none for w10p and the function, whose
`COMMIT` follows the write in the pipeline). `COMMIT`'s own time, c, is measured apart (Context).
The record's time is the client's, from its first send to its last answer, the pool's check
before it left out. The lock's ceiling is modelled: 1000 B / the hold, at this container's c of
about 0.

| Shape | B | Held, ms, + c: 0 / 1 / 5 ms away | The record, on the client, ms: 0 / 1 / 5 ms | The lock's ceiling, modelled, decisions a second: 0 / 1 / 5 ms |
|---|---|---|---|---|
| Today | 1 | 3.9 / 18.8 / 67.0 (the draft's runs: 3.1–4.8 / 16.0–19.2 / 61.6–69.9) | 4.4 / 21.2 / 74.3 | 260 / 53 / 15 (210–320 / 52–62 / 14–16) |
| w10 | 1 | 1.1–1.8 / 4.7–7.2 / 17.1–19.8 | 1.8–2.6 / 7.0–10.8 / 23.2–28.1 | 550–910 / 140–210 / 50–59 |
| w10c | 1 | 0.7–1.3 / 3.2–4.7 / 11.4–12.8 | 1.5–2.3 / 5.8–7.8 / 17.8–20.2 | 790–1,350 / 210–320 / 78–87 |
| w10ps | 1 | 0.7–1.2 / 3.2–4.1 / 11.6–12.1 | 1.4–2.1 / 6.1–6.8 / 18.2–18.4 | 810–1,340 / 240–310 / 83–86 |
| **w10p** | 1 | 0.5–0.8 / 1.8–1.9 / 6.1 | 1.3–2.1 / 4.0–4.4 / 12.6–12.8 | 1,200–1,900 / 510–540 / 160–165 |
| w10p | 8 | 1.8–2.3 / 3.1–4.0 / 7.5–8.1 | | 3,400–4,500 / 2,000–2,600 / 980–1,060 |
| w10p | 32 | 3.2–5.2 / 5.7–7.4 / 11.5–12.0 | | 6,100–10,100 / 4,300–5,600 / 2,700–2,800 |
| The function | 1 | 0.30–0.35 / 0.27–0.47 / 0.32–0.36 | 1.2–1.5 / 2.2–2.8 / 6.4–6.5 | 2,800–3,400 / 2,100–3,700 / 2,800–3,100 |
| The function | 8 | 1.4–1.7 / 1.1–1.8 / 1.3–1.5 | | 4,700–5,900 / 4,400–7,000 / 5,400–6,000 |
| The function | 32 | 5.0–7.0 / 4.5–6.1 / 4.7–5.4 | | 4,500–6,400 / 5,200–7,100 / 5,900–6,800 |

Every ceiling falls with c: it is 1000 B / (the hold + c). With the database 5 ms away and c of
1 ms, w10p's is about 140 a second and the function's 730 to 760; with c of 2 ms, 120 and 420
to 430, and the function's in batches of 8 2,300 to 2,400. The draft gave the function's hold as
the pipeline's wall time less a round trip measured apart (0.6 to 1.7 ms); at the server it is
0.27 to 0.47 ms.

**Decisions a second, measured** under contention, 8 s a shape, every chain verified after
(batches: the mean decisions a transaction), with the load each run was taken at. Where a cell
was measured twice, it gives the later run, taken on a quieter machine (loads 5.8 to 11.7), and a
range where both runs were taken at loads under 11 (w10p and the function at 1 ms with a reader
for each caller); the earlier runs, at loads up to 24.3, are kept with the working notes
(`revise-0033/m_*.json`) and given in the text where a conclusion rests on how they differ:

| Shape | 4 processes x 16 callers, 4 readers each, as served: 1 / 5 ms | the same, a reader for each caller: 1 / 5 ms | 1 process x 32 callers, 4 readers: 0 / 1 / 5 ms | 1 caller: 0 / 1 / 5 ms |
|---|---|---|---|---|
| Today | 56.3 / 14.3 | 59.0 / 13.7 | 138.8 / 51.6 / 14.0 | 95.0 / 17.2 / 5.4 |
| w10 | 160.3 / 53.8 | 192.3 / 54.8 | 193.1 / 118.8 / 38.7 | 119.9 / 23.4 / 7.3 |
| w10c | 227.9 / 74.9 | 217.6 / 73.5 | 196.9 / 118.8 / 38.1 | 123.4 / 24.1 / 7.8 |
| **w10p** | 316.2 / 142.6 | 315.1–323.3 / 145.8 | 196.0 / 118.4 / 39.0 | 124.3 / 28.4 / 8.1 |
| The function | 393.4 / 127.6 | 548.0–572.9 / 427.1 | 196.5 / 117.3 / 37.5 | 118.8 / 27.6 / 8.3 |
| Groups on w10 | 402.9 (3.7) / 119.6 (3.6) | 397.6 (5.1) / 187.1 (4.1) | 197.0 (1.15) / 116.3 (1.1) / 37.9 (1.0) | |
| Groups on w10p | 395.5 (1.6) / 150.3 (1.3) | 487.7 (4.0) / 296.1 (3.0) | 197.7 (1.05) / 117.8 (1.0) / 38.9 (1.0) | |
| Groups on the function | 397.7 (1.0) / 147.0 (1.0) | 605.0 (1.6) / 420.4 (1.3) | 194.2 (1.0) / 118.5 (1.0) / 39.2 (1.0) | |
| Load | 6.1–8.5 / 7.0–11.0 | 7.5–11.7 / 5.8–10.8 | 7.1–10.5 / 7.1–10.1 / 6.6–12.5 | 6.2–7.4 / 6.2–6.8 / 7.2–9.2 |

What they say:

- **Stage 1 as revised is worth 5.3 to 5.6 times today wherever the lock binds with the database
  1 ms away, and 10.0 to 10.6 times at 5 ms** (316.2, and 315.1 to 323.3, decisions a second
  against 56.3 and 59.0; 142.6 and 145.8 against 14.3 and 13.7), where the draft's w10 is worth
  2.8 to 4.0 times (160.3 and 192.3; 53.8 and 54.8). It goes past the survey's estimate (3–5x)
  with the draft's own Python hashing, one statement and no schema object: only where the read
  and the `COMMIT` travel changed. It holds the lock for one round trip and the write, 6.1 ms at
  5 ms, against 17.1 to 19.8 for w10 and 61.6 to 69.9 today.
- **The lock binds again after it at 5 ms, at about 145 decisions a second** (142.6 and 145.8
  with four processes, each decision holding it 6.1 to 6.2 ms: 88 to 89% of each second), so more
  processes add little there. At 1 ms it was held 73 to 74% of each second (316.2 x 2.34 ms;
  323.3 x 2.29).
- **Past that, the function goes further, where readers do not bind first.** With a reader for
  each caller it recorded 548.0 to 572.9 decisions a second at 1 ms and 427.1 at 5 ms, 1.7 to 1.8
  and 2.9 times w10p (the draft's runs: 525.6 and 420.3). With 4 readers a process, as served,
  393.4 and 127.6: 1.2 times w10p at 1 ms, and 0.9 times it at 5 ms, where each process's readers
  bind (the draft's run of the same shape: 411.8 and 167.2, loads 6.5 to 8).
- **Groups raise a shape by what its hold leaves, and little past the best shape alone.** On w10,
  whose decisions hold the lock for three round trips, they recorded 2.1 to 3.4 times w10 alone
  (402.9 and 397.6 a second at 1 ms; 119.6 and 187.1 at 5 ms; batches of 3.6 to 5.1); on w10p,
  1.05 to 2.0 times (395.5 and 487.7; 150.3 and 296.1; batches of 1.3 to 4.0); on the function,
  0.98 to 1.15 times, its batches 1.0 to 1.6. The most any grouped shape went past the best shape
  alone at the same distance and readers was 6 to 10% (groups on the function, 605.0 a second at
  1 ms with a reader for each caller, against the function's 572.9 and 548.0). Groups on w10, the
  draft's measured option, recorded 0.84 times w10p alone at 5 ms as served (119.6 against 142.6)
  and 1.23 to 1.28 times it elsewhere (the draft's runs: 416.9 and 164.2 as served; 411.6 and
  194.4 with a reader for each caller). In one process, where callers wait for each other's work
  rather than the lock, batches stayed at 1.0 to 1.15 and groups recorded level with the shapes
  they batch: 194.2 to 197.7 a second against 193.1 to 196.5 at 0 ms, 116.3 to 118.5 against
  117.3 to 118.8 at 1 ms, 37.9 to 39.2 against 37.5 to 39.0 at 5 ms.
- **A busy machine moved the batcher's figures most.** The batcher's earlier runs, at loads of
  12.0 to 24.3, recorded 13 to 72% less than its later ones at 5.8 to 11.7: 34 to 71% less at
  0 ms in one process (57.4 to 127.5 a second, against 194.2 to 197.7), 13% at 1 ms in one
  process (101.0 to 102.6, against 116.3 to 118.5), 26 to 72% at 1 ms with a reader for each
  caller (139.2 to 295.1, against 397.6 to 605.0) and 19 to 27% at 5 ms (140.3 to 308.0, against
  187.1 to 420.4). At like loads the difference is the batcher's: in one process at 0 ms, groups
  on w10, at 14.8, lost 44% where w10 alone, at 16.7, lost 4.0%. Every other shape measured twice
  came within 5% of itself (a lone caller at 1 ms within 7%), but for two earlier runs that fell
  as far and are not used here: the function at 5 ms with a reader for each caller, by 33% (284.5
  at a load of 15.0, against 427.1 at 10.8), and a lone caller at 0 ms, which fell by half or more
  for today, w10 and w10c in a row (loads 9.6 to 18.2) and came within 10% for the two shapes run
  after them. Point 5 asks group commit's record to measure on a busy machine.
- **One process is bound by what is outside the lock once the lock is held for fewer round
  trips.** With 32 callers, every shape that holds it for fewer than today recorded 116.3 to
  118.8 decisions a second at 1 ms and 37.5 to 39.2 at 5 ms (its 4 readers allow about 175 and
  45, modelled), against today's 51.6 and 14.0.
- **At the one-machine install's shape (one process, 32 callers, 0 ms), today is bound by the
  lock and stage 1 is not.** Today recorded 138.0 and 138.8 decisions a second in two runs, each
  decision holding the lock 6.96 and 6.88 ms: 95 to 96% of each second; w10p 193.3 and 196.0,
  holding it 1.46 and 1.40 ms: 27 to 28%. What binds it then is the process: every shape that
  holds the lock for fewer round trips recorded 193.1 to 197.7 (loads 7.1 to 9.8; today's run
  10.5), 1.39 to 1.42 times today. The draft's w10 recorded as much but held the lock 94 to 95% of
  each second: its hold stretched from 1.11 ms with one caller to 4.94 ms with 32 (the bench's
  pattern, Context: between its round trips the thread that holds the lock waits for the
  interpreter), where w10p's, its write sent with `COMMIT`, went from 0.65 to 1.40 ms, and today's
  from 2.85 to 6.88. Each decision took 127.8 ms at the median with w10p against today's 228.4,
  but the p95 rose, from 259.2 to 396.2 ms (the first run alike: 264.4 and 421.5): once the lock
  no longer orders the callers, the tail is the process's, which the prototype only approximates
  (its readers and threads are its own, not the engine's), and the bench as built measures it
  (point 6). The install admits 28 decide calls at once, not 32 (4 of its 32 slots are kept for
  CDS Hooks): the bench as built measures 28 ("What building it found").
- **A lone decision gains as well.** With one caller, 95.0 decisions a second today, 124.3 with
  w10p and 118.8 with the function at 0 ms (each decision 10.0, 7.9 and 8.3 ms at the median);
  17.2, 28.4 and 27.6 at 1 ms (57.4, 34.8 and 35.8 ms, its 16 other round trips and 3 ms of CPU
  included; an earlier run, at loads of 10.2 to 13.6: 18.1, 26.5 and 27.9); 5.4, 8.1 and 8.3 at
  5 ms (181.7, 122.0 and 118.7 ms). A lone decision forms no batch.
- **All of it was measured where c is about 0.** Where a commit costs more, every hold grows by c
  and every ceiling falls with it (the arithmetic is point 5's); what is measured here holds for
  this container and for any host whose commit costs as little.

### 2. Stage 1: the read with `BEGIN`, the write with `COMMIT`, as wave E3's first trial

- **Where it sits.** Stage 1 is built as the first of E3's trials, "pipeline mode" in E3's words,
  not as a wave of its own before E3: the chained write is rewritten once, by E3, as the
  program's review item 3 requires. E3 keeps it as its form unless a write in one round trip
  (point 4), tried through PgBouncer and the hosted pooler beside it, records enough more to pay
  for what it adds. If E3 keeps it, stage 1 is the exemption from Statement 4 that E3 names and
  bounds: the record's write, one round trip.
- **Before the lock** (`_prepared`, in the caller's thread, before any session): everything that
  does not depend on the chain's head. The record's canonical text and its digest (as main does
  at `_decisions.py:97-99`); the `decision.created` payload with its `requested_by`
  (`tenancy.requester()`); each note's id, salt and sealed body (`_keep_note`'s work,
  `_notes.py:40-68`); the sealed input and its details; the usage by key; each event's canonical
  payload, in today's order; and which of the store's facts the write depends on: the PHI key's
  retirement (a value sealed under `encrypt`), the database's protection (a record kept in
  plaintext under `off`) and the input hash key's epoch (`_mark_hash_epoch`, `_chain.py:33-49`),
  each only where today's record reads it. The sealing leaves the lock.
- **The first round trip takes the lock and reads, at the session's open.** `BEGIN`'s message
  (`Bounds.begin`, `core/db.py:330-345`) carries, after the lock, one read with no parameters: the
  head and the database's time (`chain_head`'s join, `core/db.py:1070-1088`); the three facts on
  `settings`, whose only literals are names made from the deployment's key ids (`phi_key_retired:`,
  `phi_protected`, `hash_epoch:`, `core/audit/_schema.py:51-62`), never from a request, and any
  other text refused (`core/audit/_write.py`, `literal`): the key's retirement and the epoch each
  an `EXISTS`, the database's protection its mark's value, which its refusal names ("first kept
  under PHI mode encrypt"); the transaction's id and backend (`pg_current_xact_id()`,
  `pg_backend_pid()`), for point 3; and the server's clock at the lock's grant and at the
  message's arrival (`clock_timestamp()`, `statement_timestamp()`: in a message of several
  statements Postgres stamps the latter when the message arrived, measured: it trailed
  `clock_timestamp()` by 320.5 ms after a 300 ms sleep earlier in the same message). The id, the
  backend and the two clocks are the session's own (`_STAMPS`, `core/db.py`), joined to whatever
  read an exclusive session brings (`Backend.session`'s `reads`), so the record's read names only
  the head and its facts. On SQLite the read runs just after `BEGIN IMMEDIATE`, with no stamps.
  The read goes with the open's own message, so the lock is still taken at the open:
  `db.session.open` with `lock` stays the simulator's lock point, and the read is no statement of
  the caller's (`db.statement.*` is not reached for it).
- **Under the lock, in Python, no round trip.** A fact that refuses the write raises the error it
  raises today, from the one read. The chained time is `clock.chain_timestamp` of the head's and
  the database's times, as `chain_head` computes it (`core/clock.py:117-128`): the clamp, the
  refusal of a head whose time is not one (`ChainHeadUnreadable`, naming its row) and the
  simulator's override (`chain_uses_clock`, `tests/sim/simulator.py:576`) are unchanged. The usage
  day is read here (`clock.today()`, as `_add_usage` does today under the lock, `_usage.py:65`), so
  a decision that straddles midnight lands on the day it lands on today. The events are hashed in
  order (`_chain_hash`).
- **The second round trip writes and commits.** One statement and `COMMIT` go in one pipeline
  with one Sync at its end, so no answer comes back until `COMMIT` has answered and the lock is
  held for this one round trip. The statement writes the decision, its notes, its sealed input,
  its usage and its events: on Postgres a data-modifying `WITH`.
- **Every chained row of a write goes in one `INSERT INTO audit_events ... VALUES` list, in chain
  order,** the epoch's event first. Postgres runs sibling data-modifying statements of one `WITH`
  in no order it promises, and `verify` follows `seq` (`core/audit/_verify.py:513`, the link check
  at `:553`): review 1 measured the epoch's event, in a sibling statement fed by the settings
  insert, given `seq` 3 after the decision's two events, and two kinds of event in two siblings
  come out reversed, each breaking `verify`. Notes, the input, the usage and the decision's row may
  be siblings; chained rows never are.
- **The epoch is decided from the read.** Where the read finds the hash key's epoch unmarked, the
  write's `settings` row is a plain insert, with no `ON CONFLICT`, and its `input_hash.epoch` event
  the first row of the list: a conflict is an error and rolls the record back, never an event
  skipped while the statement writes the chain Python hashed. Under the lock, nothing else writes
  that row (`_mark_hash_epoch` alone does, `_chain.py:43-48`).
- **One head a transaction everywhere.** `_append_many` keeps in its session the head it wrote,
  by table (`audit_events`, `hub_events`), so an exclusive session that appends more than once
  reads the head once (a review's appends, `_review.py:112`, `:116`, `:146`). No `SAVEPOINT` is
  used anywhere in `src/`; a test holds the kept head to the table's at every append (point 6).
- **The write takes a list** of prepared decisions (`_write(db, prepared)`), of one for now, so
  that a later form changes how it is sent and how many it takes, never what it writes. On SQLite,
  which has no data-modifying `WITH`, it is one `INSERT` a table, in process, after the same read,
  reaching the fail point `db.statement.before` once, as Postgres's one statement does, so that a
  seed of the simulator hands over at the same places on both databases.
- **The rows are today's, with two compatible changes.** For the same head and the same chained
  time, every row is byte for byte today's (property 1 of point 6). One decision's events now
  share one `created_at`, where today each kind is stamped by its own head read a round trip or
  more apart; and a note's `created_at` (`_notes.py:66`, the application's clock) is taken before
  the lock rather than under it. `verify` never orders by time: it follows `seq` and each row's
  link (`_verify.py:513`, `:553`, `:710`). Nothing else orders notes by time. No module measured by
  mutation is touched (`core/policy.py`, `core/spec.py`, `core/workflow_runs.py`).
- **Counted.** The round-trip counter learns pipeline mode (`tests/support/round_trips.py`, whose
  docstring says Mendari uses none): a pipeline is one round trip, and each statement in it but
  `COMMIT` one statement under the lock. The record's session then shows 1 statement under the lock
  and holds it for 1 round trip; every decide scenario of `round_trips.json` sheds its statements
  under the lock (5 to 15) from its round trips (the signed-in AUTO's 29 fall to 19), and the
  ratchet's `_Decisions.record` falls from 22 to 1. Statement 4's counter passes; its words ("no
  lock across a round trip") hold only for a write in one round trip (point 4).
- **The lock's wait and hold go on the access line.** Each request's line
  (`server/security_log.py`, `FIELDS` at `:131`) gains `lock_wait_ms` and `lock_held_ms`, the
  chain's lock waited for and held by the exclusive sessions of the chain's store, summed: from
  the server's stamps where the write gives them (the lock's grant less the message's arrival;
  the write's end, once every row of it is written, less the lock's grant), and elsewhere from
  the lock's answer to `COMMIT`'s on the client, the interval the server held it, both answers
  coming back the same way. A session the lock refused (its wait run out, or the round trip
  that takes it cut) counts the wait it was given and no hold; a write whose answer was cut
  counts its wait and no hold, which the client cannot know (the look-up's time is none of it);
  the registry's own lock, on the same database, is another lock and counts nowhere. Numbers
  only, so no PHI;
  they need no SDK, so the hosted service emits them (point 5 reads them). The histogram
  `mendari.db.lock_held_ms` (ADR-0031's metrics, by database kind only) is recorded too, where a
  deployment brings its own SDK: `core/telemetry.py` uses `opentelemetry-api` alone
  (`pyproject.toml:32`), and `vercel.json` sets no exporter.
- **Through poolers.** Pipeline mode through PgBouncer in transaction mode and through the hosted
  pooler is E3's trial, before stage 1 ships; it was not measured here. Through PgBouncer 1.26 it
  was run as stage 1 was built ("What building it found"). Through the hosted pooler (Neon) it is
  a script, `scripts/trial_pooler.py`, which the owner runs against the pull request's Neon
  preview branch before stage 1 is merged: `main` deploys to the hosted service, so merging it
  ships it.

### 3. A cut commit is looked up, for every decision (amends ADR-0029)

- **What a cut leaves.** With the id read in the first round trip, the record sends nothing that
  can commit before it holds the transaction's id and backend. Measured on `mendari-pg-test`
  (`revise-0033/w10p_cut.py`, twice, load about 4.6), with another session holding the lock or
  `COMMIT` slowed, and the client's socket shut as the watchdog shuts it (`core/db.py:718`):
  - a cut in the first round trip (the lock's wait, the read): the driver's error, and nothing
    kept (0 rows): the server, idle in the transaction, ends it on the closed socket;
  - a cut in the second round trip (the write and `COMMIT`): the driver's error, the transaction
    `in progress`, then `committed` once the server finished (1 row kept): the server runs what it
    was sent;
  - the same, then `pg_terminate_backend(pid, 2000)`: true, and the transaction `aborted`, and
    still `aborted` later (0 rows kept).

  Review 1 measured the same of the one-round-trip form, where the write travels with the lock:
  today's shape kept 0 rows after a cut during the lock's wait, the pipeline 1, committed once the
  lock was free (`review-0033/pipeline_cut.py`).
- **So a cut of the round trip that carries the write is never `StoreBusy`.** It is looked up:

  | The transaction's status (`pg_xact_status`) | The decision is answered |
  |---|---|
  | `committed` | as recorded: `_wrote()` (`core/db.py:504`), `decision.record.after`, the route's answer |
  | `aborted` | `StoreBusy("statement")`: nothing kept, and `retried` tries again within the decision's time |
  | `in progress` | its backend is ended (`pg_terminate_backend`, only while that backend still holds this transaction: `pg_stat_activity.backend_xid` equals the id, which Postgres 16 casts from `xid8`, measured), then the status read again and answered as above |
  | unreadable: no connection, the store still busy past `READ_BACK_S`, a refusal, or the backend not ended within its 2 s | the driver's error, as today, never `StoreBusy` |

  A cut of the first round trip stays `StoreBusy`, as today: nothing written was sent.
- **A try that meets its own decision is answered from it.** A unique violation on a row of the
  decision's own id is read back (`read_back`) and the stored record's digest compared with the
  one it would write (`_decisions.py:139`): the same, and it is answered as recorded; otherwise
  the error. A read back that cannot answer within its bound leaves the error standing, never
  `StoreBusy`, which would say that nothing was kept; another table's refusal of a unique key
  is never read back. With the look-up no try should meet its own row; this keeps a try that
  does from answering a recorded decision with a 500 (review 1's case, and stage 3's rewrites).
- **Its bounds.** The look-up runs as `read_back` runs (`core/db.py:611`): on a reader, tried
  while the store is busy, `READ_BACK_S` (10 s, `:585`) at most and its first try `FIRST_TRY_S`
  (`:593`) at least, past the decision's instant if need be, as the read that answers kept work
  is. A decision's answer can so come up to 10 s after its record's last wait. Each round trip is
  armed on the client for the bounds the server enforces on what it carries, summed, and the
  client's margin (`CLIENT_MARGIN_S`, `:644`): the first for the lock's and the read's (5 + 30 +
  5 s, each lowered to the decision's instant as today), so that the watchdog never cuts a round
  trip the server is still entitled to finish; the second for the write's and `COMMIT`'s.
- **Where it holds.** The backend's id is the server's, through PgBouncer too; ending it needs
  the engine's own role, which opened it, and a refusal is "unreadable". On SQLite no commit is
  cut on a client, and nothing changes. A process that dies after sending its write leaves the
  outcome to the database, as today; a caller that sends the request again is E4's.
- **Tested** (point 6) with a new fail point, `db.commit.sent`, hit once the write and `COMMIT`
  are sent, in full, and before the pipeline's Sync, so before any answer is read (16 points in all): the
  server runs both as they arrive, with no Sync, so a cut there can find the transaction
  committed. And in the simulator, on Postgres, a new fault: the round trip is cut and the server
  completes it. Planted fault PF-7: a cut after the write was sent answered as recorded without
  the look-up.
- **What it changes for a caller.** Today a cut `COMMIT` is a 500 for a decision that may be
  recorded, and the caller's next request decides again; ADR-0029 left it so. Now it is the
  decision, when the database kept it, and a `503` with `Retry-After` only when it did not.
  Other exclusive sessions keep today's answer (Not decided here).

### 4. What the rest of E3 keeps, if it writes in one round trip

A write that sends the lock, the write and `COMMIT` together (the function measured in point 1,
or one statement that hashes in SQL) is what Statement 4's words ask for. This record asks of it:

- **The id first.** The transaction's id and backend come back in a round trip of their own before
  the one that carries the write (`BEGIN`, the bounds and `SELECT pg_current_xact_id(),
  pg_backend_pid()`, before the lock, so the hold is unchanged and one round trip is added outside
  it): review 1 measured that, so armed, a cut of the pipeline reads `in progress` while it waits
  for the lock, then `committed` once the lock is free, and `aborted` for good once its backend is
  ended (`review-0033/xid_first.py`). Any cut of that pipeline is then point 3's look-up, and the
  pipeline is armed for the lock's bound, the statements' and the margin. Under one Sync no answer
  comes back before `COMMIT`'s (review 2: all four results at 1,507.7 to 1,507.9 ms with `COMMIT`
  slowed to 1.5 s; run again, at 1,520.3 to 1,520.4 ms).
- **The rows in chain order:** point 2's rule, every chained row of one write in one insert, in the
  order Python would chain them.
- **Times as instants.** Where the time is stamped in SQL, it comes in as a parameter while the
  simulator's override is on; the clamp compares `timestamptz` values, an offset required, never
  text (the prototype compared text, `head_at > now_at`); a head whose time is not one raises an
  SQLSTATE of its own that the client maps to `ChainHeadUnreadable`, naming the row's `seq`; and a
  property holds SQL's stamps and hashes equal to Python's on both databases.
- **For a function in the schema, a fence it cannot defeat** (ADR-0028):
  - the writer's mark is an argument the function inserts as given, never a constant in its body
    (the prototype wrote 3), so the trigger stays the judge;
  - its name carries the mark (`..._3`), and a migration never replaces or drops a function an
    older mark calls: at most it replaces that function's body with a raise of the fence's own
    `check_violation` naming the anchor table. Measured (`revise-0033/fence_function.py`): such a
    body reaches psycopg as `CheckViolation` (23514) with `diag.table_name` `audit_events`, which
    `_fenced_by` (`core/db.py:2113-2120`) reads as `WriterFenced`, a 503; a dropped function
    reaches it as `UndefinedFunction` (42883) with no table, a 500 for a decision already paid for;
  - the older-releases job (`-m older`) covers a call made through the function after the
    database was fenced, refused with `WriterFenced`;
  - its definition is pinned (`pg_get_functiondef`) beside the SQLite catalog the pin reads
    (`schema_of_new_store`), since the writer pin sees no statement inside it;
  - and the door it opens is weighed: a function is DDL, so a migration, so a new mark, which
    fences every earlier release; a release with it cannot be taken back without a restore. w10p,
    and a statement that hashes in SQL, add no schema object.
- **E4's conditions apply to each decision of a list on their own** (the hold's revision, the
  key's reservation), so that a list can take one decision out and write the rest.
- **Under row-level security (E7)**, E3's record says whether one transaction may write more than
  one organization's rows, which decides whether batches can span organizations (point 5).

### 5. Group commit: its trigger, and what its record must hold

#### The trigger

Group commit is designed and built only when all of these hold, each measured:

1. E3's write and E4's conditions are in place.
2. **The lock binds at a deployment's peak, read at the server:** the access line's
   `lock_held_ms` (point 2), summed over each second across every instance that writes to one
   database (the deployment's log drain), and with c added for each commit, exceeds half of the
   second; or its `lock_wait_ms` exceeds the hold at the median. Not `mendari.store.busy`, which
   is logged only once a 5 s wait ran out and decisions were already shed, and not a client's
   wall time, which counts a round trip the server does not hold the lock for: at 5 ms, with
   the server holding the lock 0.30 to 0.41 ms for a decision written in one round trip, the
   client's wall time read 6.9 ms (review 1, `review-0033/stage2_hold.json`), and at 100 decisions
   a second would read the lock held 69% of each second where it was held 3 to 4%.
3. **Batches would form, within one organization if E7 confines a transaction to one,** at the
   deployment's measured concurrency: how many requests one instance of the hosted service serves
   at once (Fluid Compute may give it several; `vercel.json` sets nothing), measured with the
   owner's approval and synthetic data, never on production; the bench run at that concurrency
   reports the batches a shape forms and its members' p95 and p99.
4. **c is measured where commits are paid:** on a Linux host's durable disk and on a Neon
   preview branch, with synthetic data and the owner's approval. On those figures, group commit
   is chosen against asynchronous commit with a barrier (Alternatives), which takes c out of every
   hold without a batch.
5. After stage 1, the one-machine install's shape (one process, 28 callers, what the install
   admits at once, 0 ms) is measured in the bench as built, and its lock's share of each second
   is one of the inputs to 2.

#### The arithmetic, modelled and conditional on c

After a write in one round trip, the lock's ceiling is 1000 B / (the hold of B decisions + c): at
B = 1 and 5 ms, 2,800 to 3,100 a second here (c about 0), 730 to 760 with c of 1 ms, and 420 to
430 with c of 2 ms. Groups of B raise it by about B (h1 + c) / (hB + c): with c of 2 ms and
B = 8, 5.3 to 5.7 times; with c about 0, 1.7 to 2.2 times. With today's 4 readers and 16 reads a
decision, each process records at most about 175 a second at 1 ms and 45 at 5 ms (modelled), so
the lock binds again once about 12 to 21 processes write at full rate at 1 ms, or 60 to 70 at
5 ms, where c is about 0, and once 2 to 3, or 9 to 10, where c is 2 ms. A process with 32 callers
measured less than that (the function: 117.3 and 37.5 a second, point 1), so it takes more: about
18 to 32 and 74 to 83 where c is about 0, 3 to 4 and 11 to 12 where it is 2 ms. If E3 keeps w10p,
the lock binds at about 145 a second at 5 ms here (measured, point 1), and lower as c grows: its
ceiling, 160 to 165 here, is about 140 with c of 1 ms and 120 with 2 ms; groups on it of 8 raise
that to 980 to 1,060, and 790 to 840 with c of 2 ms (modelled). The survey's "only route to about
100x" is so neither retired nor shown: measured, stage 1 is worth 10.0 to 10.6 times at 5 ms and
the function 8.9 to 31 times (127.6 a second as served, against 14.3; 427.1 with a reader for each
caller, against 13.7); modelled, a write in one round trip raises the lock's ceiling from 14 to 16
a second to 2,800 to 3,100 where c is about 0, and to 420 to 430 where it is 2 ms. It stays open
until c is measured where commits are paid.

#### What its record must hold

What the reviews found in the draft's design of it, kept here so that the record that builds it
starts from them:

- **Who leads.** One batcher a store; the request's thread that waits leads (no thread of the
  batcher's own, no linger); at most as many batches in flight as the store has writers (2);
  `MENDARI_COMMIT_BATCH`, the most decisions a batch takes (1 writes each alone, by the same code).
- **What a member brings:** everything its rows hold, made in its own thread and context before it
  joins (point 2's `_prepared`: ids and salts from `core/ids.py`, its organization and requester,
  its sealed input and notes, its usage, its events), its instant, and a ticket. No organization,
  requester, id, salt, clock reading or `Kept` passes from one member to another.
- **The batch's transaction:** point 2's write of a list, members in queue order; one chained time
  for the batch (the compatible change of point 2); usage summed by key and written in key order,
  so that no row is updated twice in one statement and the ledger's rows are locked in one order.
- **Answers.** A committed flag is set the moment `COMMIT` returns, and every member is answered
  from it: committed members get their decisions whatever happens after (a fail point, a span's
  end, an exporter's error), and an error after the commit is logged and the leader's alone.
  `_wrote()` and `decision.record.after` run in each member's own thread and context. A member is
  answered what it would be alone, the look-up of point 3 included; no answer names another member.
  Each member raises an error of its own, built from the batch's code, `from None`: never the
  shared object, and never chained to the leader's error, whose text can hold a row's values
  (measured: `str(error)` and `diag.message_detail` read "Failing row contains (n1,
  SYNTHETIC-MARKER-7731)", and a traceback chained `from` it prints them,
  `revise-0033/error_detail.py`), which under PHI `off` the security log prints whole
  (`server/security_log.py:98-101`).
- **Failures, by SQLSTATE class:** 22 and 23 (a member's own data): each member written alone, in
  its own thread, outside the `except` block that caught the batch's error; a duplicate key on a
  member's own decision is read back and its digest compared (point 3). 40 (a deadlock, a
  serialization failure): the batch tried again, as a busy store. 08, 25, 53, 57, 58, XX and 42
  (the connection, a read-only failover, resources, a shutdown, the system, an undefined function
  after a migration): the whole batch refused, as a busy store. Any failure once the pipeline that
  carries `COMMIT` was flushed: unknown, and point 3's look-up answers every member at once, a
  batch being all or nothing. `WriterFenced`, `NotMigrated`, `ChainHeadUnreadable` and a store's
  refusals go to every member, as they would alone.
- **Bounds.** The queue takes the place of the wait for a writer it replaces, bounded as that wait
  is (`connect_s`, 30 s, ADR-0029 point 2), and the batch's session keeps the lock's 5 s: a try
  waits for the lock once, as today, never for a queue's bound and then the lock's. A member with
  less than the lock's bound left (or `FIRST_TRY_S`) is written alone, never in a shared batch; a
  member whose batch was cut by another member's instant joins the next at once, its try not
  counted and its wait not doubled; a wait its own instant cuts is `StoreBusy("lock")`, as a
  decision's record is answered today (`core/decision.py:1129-1133` runs `retried` under `within`
  without `own=True`). The look-up adds `READ_BACK_S` to a member's longest wait. A member's wait
  in the queue widens the window between its holds' read and its commit by that wait, as today's
  wait for a writer does; E4's hold, a condition of the write, closes it.
- **Size:** at most 32 decisions a batch and 500 chained rows (`_APPEND_BATCH`, `_schema.py:66`);
  a decision with more rows is written alone.
- **Telemetry, with no span link:** `core/telemetry.py:16` says "No span has an event or a link",
  and a link from a member's trace into the leader's would cross organizations. The batch's
  session is a root span of its own, with its size; each member's record carries the batch's id
  as an attribute, added to the allow-lists with `mendari.db.batch_size` in the same change, and
  ADR-0031's PHI canary covers the new span and attribute.
- **Tests,** beyond point 6's: deterministic simulation with plans where batches form on one
  instance or two, and the reference model told of each member at its batch's commit; a property
  that no member's instant shortens another member's wait; a property over batches that a marker
  in one member's input never appears in another member's error, log line or span; properties
  comparing `cost_usd` within a tolerance (float addition is not associative: summing by key
  changed the total in 6,165 of 10,000 random batches, by at most 3.6e-14,
  `revise-0033/float_sums.py`); the older-releases job writing a batch of several decisions from
  two organizations, the earlier release appending after it, and `verify` passing both ways; a
  bench gate on members' p95 and p99 against the unbatched write at the same load, on a quiet
  machine and on one whose CPU is busy (this record's batcher lost 26 to 72% of its rate on a
  busier machine, point 1); and planted
  faults: a member answered before its batch's commit, a member's note written under the leader's
  organization, an error at `db.commit.after` with every member still answered committed, and a
  cut after the pipeline's flush with the batch committed.

### 6. How stage 1 is tested

- **Property 1** (Hypothesis, derandomized, as ADR-0031's families), over decisions of every
  shape (organizations, agents, outcomes; PHI `off`, `hash` and `encrypt`; 0 to 5 outputs and
  actions; linked or not; a hash key new to the database or not), with ids and salts seeded and
  `clock.chain_timestamp` pinned, so that main's path, which reads the time once for each kind of
  event, stamps them alike: the new write's rows equal main's path's, kept in the tests as the
  reference, in every table, byte for byte; `seq` order equals hash order; and `verify` passes.
  Planted fault PF-8, a chained row in a sibling statement (the epoch's event, or one kind of
  event), is caught by it.
- **The look-up, on Postgres** (the fail point `db.commit.sent`, the delay proxy, and a deferred
  trigger that slows `COMMIT`): a cut in the first round trip is `StoreBusy`, keeps nothing, and the
  next try records the decision; a cut after the flush that the server completes is answered as
  recorded on the first try, in one exclusive session; the same with the backend ended is
  `StoreBusy`, keeps nothing, and the next try records it; a look-up that cannot run is the
  driver's error; a try that meets its own decision is answered as recorded. PF-7 is caught by the
  case where the backend is ended (answered as recorded, and not in the store). In the simulator,
  on Postgres, the fault "the round trip is cut and the server completes it", the reference model
  holding each answer to what the store holds.
- **The writer pin sees the new write.** `written()` (`tests/support/writer_pin.py:362`) reads only
  statements that begin `INSERT INTO` or `UPDATE`, and so returns nothing for a data-modifying
  `WITH` (review 2, measured on main; run again: `[]` for the `WITH` and for a function's call). The
  pin is fed instead from the prepared rows `_write` takes, through one hook both databases pass,
  and a test holds a Postgres record's tables, columns, kinds and payload keys to SQLite's.
- **The kept head** equals the table's head at every append, keyed by table, asserted in the tests.
- **Baselines.** `tests/baselines/round_trips.json` lowered as point 2 says, written from a run
  (`MENDARI_ROUND_TRIPS=update`); `lock_ratchet.json` lowered at every site the kept head lowers,
  21 of its 101: `_Decisions.record` from 22 to 1, and 20 others by one or two statements, each
  to what runs of every test that takes Postgres measured ("What building it found");
  `scripts/bench_chain.py` gains the one-machine install's shape (one process, 28 callers, what
  the install admits at once, 0 ms), reporting its decisions' p95 and the lock's share of each
  second beside its rate (at 0 ms the bench reports and does not hold: its figures there follow
  the machine's load, as one caller's at 1 ms do), and a new baseline, `bench_chain.json`,
  written from a run; `bench_chain_ci.json`, the CI runner's own, holds stage 1's round trips,
  the same on any machine, and its rates are written by a run on that runner; until then the
  test that holds its shape leaves the install's callers out of it. The demo agent's evaluation
  stays 326 of 600; the simulator's
  committed seeds (`tests/sim/seeds.json`) run again, since the record now hands over at two
  round trips where it handed over at 11, and a seed whose run changed is found again.
- **Older releases.** The same-mark tests (`tests/test_older_releases.py:431`, `:499`) write one
  decision at a time, which is what stage 1 writes, so they cover it unchanged: an older release
  of the same mark appends after a stage-1 record, and the other way round, and `verify` passes.

## What building it found

Stage 1 was built on 2026-12-06 on `adr/0033-stage1`, test first, from main's `4c39222c`:
points 2, 3 and 6, and what stage 1 owes point 5 (the access line's two fields, the histogram,
the bench's install shape). Group commit and point 4's function were not built. Where building
it departed from the text above, the text says what was built, and this says what and why:

- **The protection is read as its value** (point 2). The refusal of plaintext names the PHI mode
  the database was first kept under, which an `EXISTS` does not give; the key's retirement and
  the epoch are each an `EXISTS`, as written. The refusal before the lock stays as main has it
  (`refuse_plaintext`, on a reader, until the process knows the database's mark): the opening
  read is the check under the lock.
- **The stamps are the session's** (point 2). The transaction's id and backend and the server's
  two clocks are joined to any read an exclusive session brings (`SELECT` the stamps, then the
  read's columns, `LEFT JOIN`ed so that a read that finds nothing still answers them), not
  written into the record's read: whatever writer next brings a read has its look-up and its
  lock's times with it.
- **Where `db.commit.sent` is** (point 3): after the write and `COMMIT` are sent, before the
  pipeline's Sync. The server runs both as they arrive: the look-up's tests wait there until the
  transaction reads `committed`, then cut. Sent in full: psycopg sends a pipeline's commands only
  as far as the socket takes them at once, and the rest of a large write (4 MiB or more,
  measured) left with the Sync, after the fail point, so the record sends what is left first
  (`generators.send`, nothing more for a write the socket took whole), and a test holds an
  8 MiB write committed while the fail point holds.
- **What is a cut** (point 3): the watchdog's, or the driver's operational error with no answer
  of the server's read (a connection lost or refused, class 08; a server or backend ended,
  57P01 to 57P03; or no SQLSTATE at all). A refusal the server answered is raised as any
  statement's is, a pipeline aborted by an earlier statement's refusal among them (psycopg
  gives it no SQLSTATE), and an error of the client's own before anything was sent (a value the
  driver cannot adapt) is raised at once: looked up, it would find the session's own
  transaction in progress, end its backend and answer busy, to be tried again for nothing. A
  connection the client found closed is an `OperationalError` with no SQLSTATE too ("the
  connection is closed", psycopg 3.3), which no reading of the error tells from a cut, so the
  record asks whether its connection is closed before it sends anything: such a write is
  `StoreBusy`, with nothing sent and nothing to look up.
- **A look-up that cannot be told is never `Unavailable`** (point 3, the table's last row).
  Whatever stops it, a store still busy past `READ_BACK_S` among them, the cut's own driver's
  error stands, a `500`: `StoreBusy` would say that nothing was kept, and the record may have
  been. `tests/test_unavailable.py` lists the look-up among its boundaries, with why.
- **SQLite's write reaches `db.statement.before` once** (point 2), as Postgres's one statement
  does: otherwise a seed of the simulator hands over at more places on SQLite than on Postgres,
  and `test_a_seed_is_the_same_run_on_sqlite_and_on_postgres` fails.
- **The seeds moved, as point 6 expected.** The record now hands over at two round trips where it
  handed over at 11, so the four hold faults' seeds, one replay's and PF-1's ran otherwise and
  found something else, or nothing. Found again by running each test's own assertions over seeds
  0 to 399 on SQLite (0 to 1,499 for the fourth fault) and confirming the first ones on Postgres:
  the replay's `mixed 8` became `mixed 11` (its run now changed hands 8 times between its 3
  workers, where the test asks more than 9), and the faults' seeds `decide` 2 to 0, `authorize`
  2 to 3, `cache` 15 to 24, `forgetting` 588 to 98, PF-1 0 to 1; `mixed 9`, `served 4` and PF-2 to
  PF-6 still hold. The first three faults are common (234, 88 and 40 seeds in 400 find them), the
  fourth rare (4 in 1,500: 98, 650, 850 and 1,288).
- **The simulator's cut** (point 3): a plan's `cut`, in a thousand decisions, on Postgres, drawn
  only where it is not 0 so that no other plan's draws move. At `db.commit.sent` the round trip
  is cut once the server has completed it, and the look-up is one step of the operation
  (`_looking_up`), as an instance's opening again is one: its reader would otherwise reach a
  session's fail points and tell the scheduler that the operation's own session holds no lock.
  A plan whose every decision is cut (seed 1) answers each as recorded on its first try, the
  model holding each answer to the store.
- **PF-7 and PF-8 are the record's tests'.** They are planted from `tests/sim/planted.py` beside
  the simulator's six (`WRITE_FAULTS`) and caught by `tests/test_record_write.py`, as point 6
  says; the simulator's seeds and `FOUND_AS` stay the six. PF-6, a session that swallows its own
  `COMMIT`'s failure, cannot reach a decision's record on Postgres, whose commit is in
  `commit_with`: it is caught on the run's other writes, on its seed as before.
- **The wire, counted.** The delay proxy, which counts a round trip as a turn on the wire, met
  psycopg's end of a pipeline: a Sync, then a Flush, and the Sync's answer can come back before
  the Flush is sent; a bare Flush sent after an answer asks for nothing and is no turn. The test
  that the wire carries what the server counts held its signed-in decision to more than 20
  round trips: it makes 19 now, and the test holds it to more than 15.
- **The kept head lowers the reviews too.** `round_trips.json`, written from a run: each decide
  scenario fell as point 2 says, to the round trip (5 to 15; the signed-in AUTO's 29 to 19), and
  the reviews, which point 2 did not count, fell from 12 and 16 round trips to 10 and 14, from 9
  statements under the lock to 7, their appends reading the head once. Every scenario holds the
  same baseline through PgBouncer.
- **The ratchet** (point 6). The whole suite was not run on the shared machine stage 1 was
  built on, so the ratchet was lowered from runs of every test file that takes Postgres (137
  files, 5,067 tests, at loads of 3.4 to 14), with a plugin of the build's own beside the
  ratchet's counter: for each site, the most statements one of its sessions ran under the lock,
  and the most it would have run had each append read the chain's head again, as main's did.
  That second figure met each of the 101 sites' baselines exactly, so the runs reached every
  site's figure the whole suite wrote; where the first was lower, the kept head had lowered the
  site, and its baseline now holds the first: 20 sites beside `_Decisions.record` (22 to 1),
  `_Review.resolve_review` from 11 to 9, `_Accounts.accept_invitation` 16 to 14,
  `_Accounts.first_administrator` and `RegistryStore.decide_claim` 19 to 17, and 16 others by
  one (an account's, a key's, an erasure's, a connection's, the registry's and its sites').
  With the kept head taken away (each append reading the head, as main's), a check over the
  tests that reach those figures fails at each of the 20 sites (`OVER`), and with it passes. A
  test of the kept head first checked it with a statement of its own inside the product's
  session, which the ratchet counted against the product's site
  (`RegistryStore.create_namespace`, 6 against its 5): it now checks on a reader once each call
  is done, and adds nothing under the lock.
- **The bench's install shape is what the install admits** (point 6). The install takes 32
  pieces of work at once and keeps 4 of them for CDS Hooks (`DEFAULT_MAX_DECISIONS`,
  `server/capacity.py`'s `cds_slots`), so it admits 28 decide calls at once and refuses a 29th
  at once (`decide.shed`, `slots`). The bench's install shape is 28 callers, on servers left at
  the install's own capacity: they take no `MENDARI_*` of the deployment's but the sign-in, the
  PHI mode and keys and the rates. Its first measurement gave them 36 slots, and one
  organization's share of all 32, so that 32 callers were admitted, a shape the install does
  not run. A test holds the shape to the settings' own figures. Its rows gain the lock's share
  of each second (its holds summed over the time measured).
- **Through PgBouncer** (point 2's trial, in part): every round-trip scenario holds the same
  baseline through PgBouncer 1.26 in transaction mode; the look-up runs there as it runs straight
  (`test_through_a_pooler_a_cut_write_is_looked_up_as_it_is_straight`: the backend's id is the
  server's); and the bench runs there (below). Through the hosted pooler (Neon) the trial is
  the owner's, before stage 1 is merged, since `main` deploys to the hosted service: its
  credentials and the pull request's Neon preview branch are the owner's, and stage 1 was built
  on a machine with neither. It is a script, `scripts/trial_pooler.py`, given the database's
  direct URL and its pooler's: in a database of its own, which it drops, it records decisions
  through the pooler and verifies the chain, and cuts two writes there, one the server
  committed (answered as recorded, in one exclusive session) and one still running (its backend
  ended, `StoreBusy`, nothing kept, and the next try records it); it says each step, and fails
  the run on any. `tests/test_trial_pooler.py` runs it through PgBouncer, and holds that a step
  that fails is said and fails the run.
- **A layer for the write.** `core/audit/_write.py` lays out the write's rows and its opening
  read; it stands in its own layer of the audit store's import contract, between `_decisions` and
  `_notes | _usage`, and on the fuzz inventory among the modules that read only what the
  deployment or the engine wrote (`tests/support/fuzz_inventory.py`, `OWN`).
- **The kinds a record chains are still read from the source.** Two tests collect every kind the
  code chains from the literal at each call that chains one (`tests/test_audit_fhir.py`, whose
  set `tests/test_chain_orgs.py` reads too, and `tests/test_shipped.py`). A decision's record
  now lists its events before the lock and chains them in its one statement, so it names each
  kind at a call of its own, `_Chain._chained(kind, payload)`, which gives them back as they
  are, and the tests read that call as they read `_append`'s.
- **Measured.** The bench (`scripts/bench_chain.py`, this branch's for both trees: the engine's
  own servers, 8 s a setting) on `mendari-pg-test`, straight and through PgBouncer, once the
  re-check's fixes were committed. Stage 1 from its commit (`4cff2187`, the tree clean), 5 runs
  at loads 5.1 to 8.3. Main at 1 and 5 ms as the build measured it (`4c39222c`, in a worktree of
  its own), 3 runs at loads 3.8 to 7.5. At 0 ms, where main's lock binds and its figures follow
  the machine's load, main (`bd25a986`, the same code as `4c39222c`) and stage 1 ran in turn, a
  run of each at a time, 3 runs each at loads 6.0 to 9.4; a measurement of main alone there, at
  loads 5.9 to 13.9, spread 17 to 85% between runs and was set aside. A first measurement of
  stage 1 from its commit, at loads 6.1 to 9.4, was set aside too: its eight callers at 1 ms
  straight spread 29% (its first run, at a load spike, fell 22% under the median), so the
  baseline would have held that figure to nothing, where it must hold every eight-caller figure
  at 1 and 5 ms (`tests/test_bench_chain.py`). Two measurements of stage 1 taken before the
  re-check, of its tree before it was committed, are replaced: one of 5 runs at loads 4.7 to
  6.2, whose install's shape was 32 callers on 36 slots (RC-19), its figures at 1 and 5 ms 0.3
  to 3.9% higher than these for eight callers and 7 to 11% for one; and a first, set aside at
  loads 6.0 to 17.0, its figures at 1 ms spreading 12 to 24%. Medians of the runs; the lock's
  hold at the median, timed for both from the lock's answer to `COMMIT`'s
  (`tests/support/round_trips.py`); and its share of each second:

  | Setting (straight) | Decisions a second, main / stage 1 | Lock held, ms | Lock's share |
  |---|---|---|---|
  | 0 ms, 1 caller | 76.6 / 93.4 (1.22 times) | 3.96 / 1.24 | 0.31 / 0.12 |
  | 0 ms, 8 callers | 178.5 / 215.3 (1.21) | 5.32 / 2.53 | 0.97 / 0.57 |
  | 0 ms, 28 callers: the install's shape | 176.3 / 211.5 (1.20); p95 176.5 / 148.3 ms | 5.35 / 2.64 | 0.97 / 0.59 |
  | 0 ms, 8 callers over 2 processes | 194.2 / 328.7 (1.69) | 4.98 / 2.11 | 0.98 / 0.73 |
  | 1 ms, 1 caller | 17.5 / 22.4 (1.28) | 20.37 / 3.73 | 0.35 / 0.09 |
  | 1 ms, 8 callers | 57.6 / 150.2 (2.61); p95 146.6 / 63.5 ms | 16.84 / 2.66 | 0.99 / 0.43 |
  | 1 ms, 8 callers over 2 processes | 57.9 / 218.5 (3.78) | 16.95 / 2.67 | 0.99 / 0.61 |
  | 5 ms, 1 caller | 5.3 / 7.2 (1.36) | 69.43 / 9.43 | 0.37 / 0.07 |
  | 5 ms, 8 callers | 14.3 / 41.7 (2.91); p95 561.3 / 227.3 ms | 67.55 / 7.23 | 0.97 / 0.31 |
  | 5 ms, 8 callers over 2 processes | 14.6 / 70.0 (4.81) | 67.59 / 6.89 | 0.99 / 0.49 |

  Through PgBouncer stage 1's figures follow straight's: within 1.3% at 5 ms, 2 to 4% under at
  1 ms, and from 9% under to 0.5% over at 0 ms, where main's are 10 to 19% under. The install's
  shape there: 157.9 / 212.6 (1.35 times; p95 195.7 / 145.4 ms); two processes, 55.5 / 210.0 at
  1 ms (3.79) and 14.4 / 69.4 at 5 ms (4.81). What they say:

  - **The lock no longer binds.** Main held it 97 to 99% of each second wherever callers
    overlapped, stage 1 31 to 73%. It holds it for one round trip and the work between the
    read's answer and the write's sending: 1.24 ms alone at 0 ms and 2.1 to 2.8 ms with others
    at 0 and 1 ms (the thread that holds it shares the process's interpreter, Context's
    pattern), 6.9 to 7.2 ms at 5 ms (main's 67.6 to 68.6).
  - **At a distance the readers and the callers bind, not the lock.** A decision makes 19 round
    trips, 18 of them outside the lock. At 5 ms one process's 4 readers allow about 45 decisions
    a second (Context), and one process recorded 41.7; over two, each of the 8 callers waits
    about 112 ms a decision (its median), so they can make about 71 a second, and recorded 70.0,
    the lock held 49% of each second. Point 1's larger multiples (5.3 to 10.6 times) were
    measured with 4 processes of 16 callers, which this bench does not run; with its 8 callers it
    measured 2.6 to 4.8 times main.
  - **At the install's shape the process binds.** 1.20 times main straight and 1.35 through
    PgBouncer, each p95 lower (176.5 to 148.3 ms; 195.7 to 145.4), where point 1's prototype
    recorded its p95 rising. The prototype's 1.39 to 1.42 times were of a lower "today" (138.8 a
    second; the engine's main recorded 176.3 here) and of a hold read at the server, 1.40 to
    1.46 ms, 27 to 28% of each second. The engine's, timed on the client, is 2.64 ms, 59%, and
    1.24 ms alone, where the prototype's was 0.5 to 0.8: more than the clocks' difference (the
    answer's way back, under the 0.3 ms round trip) explains, so the engine does more between
    the read's answer and the write's sending (its events hashed, its rows laid out and their
    values adapted, in Python), while its callers' threads share one interpreter. Two processes
    went to 328.7 a second, holding it 73% of each second.
  - **A lone decision gains.** 1.22 times at 0 ms, 1.28 at 1 ms and 1.36 at 5 ms (p95 204.3 to
    150.3 ms): 10 fewer round trips on the bench's route (signed in, `encrypt`, AUTO: 29 to 19).

  `tests/baselines/bench_chain.json` is stage 1's five runs, from its commit (`machine.commit`
  `4cff2187`, `dirty` false: RC-22). Each figure at 1 and 5 ms is held to its runs' spread: at
  5 ms eight callers to a fall of 5 to 7% and one caller to 10 to 12%, at 1 ms eight callers to
  9 to 15%; one caller at 1 ms is reported only (RC-18; `tests/baselines/README.md`).

### The re-check of the build

Once stage 1 was built, an engineer who wrote none of it reviewed the branch, measuring on
`mendari-pg-test` with scripts of their own: 1 High, 3 Medium, 13 Low and 5 Nit findings, two of
them one (RC-5 and RC-16). Each finding, and what was done. Each fix has a test that fails
without it: every fix was taken back alone (its code as before, or a mutant of it), and its
test run, and failed, 22 times of 22 over 19 findings (RC-1, RC-3 and RC-11 two ways, RC-9
three); the ratchet's 20 sites failed with the kept head taken away. RC-8's trial is a test of
its own, and RC-21 a rebase. "In part" says what was not done, and why.

| # | Severity | Finding | Done |
|---|---|---|---|
| RC-1 | Medium | A try the lock refused added nothing to the access line: a request refused every time had no `lock_wait_ms`, and point 5's trigger read low exactly when the lock shed work | A session the lock refused counts, with the wait it was given and no hold, on both databases (`LockTimes`); `tests/test_lock_times.py`, and the line of a request whose first tries were refused (`tests/test_security_log.py`) |
| RC-2 | Low | A cut write's hold was the client's, the look-up's time with it (a second's look-up read as a second's hold, measured) | A write whose answer was cut counts its wait and no hold, which the client cannot know; the histogram is given only a hold that is known |
| RC-3 | Low | A statement after `commit_with` ran on Postgres outside the transaction and the lock, and on SQLite joined the transaction, which a later raise rolled back | Nothing runs on a session after `commit_with`, on either database (`RuntimeError`), and SQLite's commits there, as Postgres's does, so that nothing raised after it takes the write back |
| RC-4 | Nit | The registry's own lock was timed as the chain's | Only the audit store's backend times its lock (`connect`'s `times_lock`) |
| RC-5, RC-16 | Nit, Low | `_unanswered` said a connection the client had closed is no cut, and its test pinned an exception psycopg does not raise for one | psycopg 3.3 says "the connection is closed" with an `OperationalError` and no SQLSTATE, which nothing in the error tells from a lost connection: `commit_with` asks whether its connection is closed before it sends anything (`StoreBusy`, nothing looked up), and the test takes psycopg's own error from a closed connection ("What is a cut", above) |
| RC-6 | Nit | No test of the write's own watchdog | A relay lets the write and `COMMIT` through and freezes what follows: the client ends the round trip at two statements' bounds and looks the write up, committed or refused at its commit (`tests/test_client_bounds.py`) |
| RC-7 | Nit | `db.commit.sent` was reached before a large write had left (4 MiB and more still in libpq's buffer) | The rest is sent before the fail point ("Where `db.commit.sent` is", above); an 8 MiB write commits while it holds |
| RC-8 | High | The hosted pooler's trial, which point 2 asks before stage 1 ships, was not run, and merging ships it | In part. The trial is a script, `scripts/trial_pooler.py`, run through PgBouncer here (`tests/test_trial_pooler.py`, and by hand: every step `ok`); the owner runs it against the pull request's Neon preview branch before stage 1 is merged ("Through PgBouncer", above). Not run here: stage 1 was built on a machine with neither the owner's credentials nor the preview's deployment |
| RC-9 | Medium | No test held the two round trips' client bounds (two mutants survived) | The opening round trip, a lock held 2 s and a read of 2 s, waited for past one statement's bound and the margin, never cut; the write ended at two statements' bounds, never at one's nor never; and the guide's figures held to the code's |
| RC-10 | Medium | No Postgres test of the access line's lock figures (a mutant that read the client's clock survived) | On Postgres the wait and the hold are the server's: a read of 300 ms under the lock is in the hold and not the wait, and a second's pause after the commit in neither; and the line's figures are the session's |
| RC-11 | Low | Any unique violation was read back, and a read back that stayed busy raised `StoreBusy`, a 503 for a decision that may be kept | Only a refusal of the decision's own `decisions` row is read back (the table its report names); one that cannot be read back leaves the refusal standing (point 3) |
| RC-12 | Low | The kept head lowered other sites of the ratchet, which stayed at main's figures | 20 sites lowered ("The ratchet", above); with the kept head taken away, the check fails at each |
| RC-13 | Low | The write's end was stamped before its other inserts ran (a sibling's 300 ms left out, measured) | The statement's main query reads how many rows each insert wrote, the last insert's first, then the server's clock (`_written_with`): the end once every insert has run, with or without rows returned; Postgres runs the inserts in that order, the order property 1 and PF-8 hold |
| RC-14 | Low | Payloads were made canonical under the lock, unlike point 2, unrecorded | Made before the lock, as point 2 says (`_prepared`, and the epoch's event in `_marking`), each checked there as chainable; under the lock, only hashed (`_hashed`) |
| RC-15 | Low | Property 1's reference ran the new write's own helpers for notes, usage and chained rows | The reference holds main's own helpers (`4c39222c`), and a slip planted in each helper of the new write is caught |
| RC-17 | Low | `bench_chain_ci.json` held main's figures | In part. Its round trips are stage 1's, the same on any machine, and a test holds both baselines' alike; its rates wait for the `round-trips` job's own runs of this branch, which only CI makes |
| RC-18 | Low | One caller at 1 ms was held to a fall of 7%, from one measurement at a light load | Reported only, whatever one measurement's runs spread: it follows the machine's load (stage 1's runs of it spread 18 to 22% at loads 6 to 17, 7% at 4.7 to 6.2, 3 to 17% at 5.1 to 9.4) |
| RC-19 | Low | The install's shape was 32 callers on 36 slots, which the install does not run | 28 callers on the install's own capacity ("The bench's install shape", above), measured again |
| RC-20 | Low | The guide's §4 and §7 and the watchdog's docstring predated the look-up | §4 gives a decision's record its two bounds and the look-up, §7 every field of an access line, the docstring the look-up; tests hold §4's figures to the code's and §7's fields to a line's |
| RC-21 | Low | The branch stood on `4c39222c`, and main had since added this record as proposed, and ADR-0034 | Rebased on `bd25a986`: this record as accepted, and `mkdocs.yml` with both |
| RC-22 | Nit | The bench's `machine.commit` named main's commit for stage 1's figures | A measurement says whether its tree was its commit (`dirty`), and stage 1 was measured again from its own commit |

One limit stands, as point 5 already conditions on it: the server's hold ends at the write's
end, before `COMMIT`'s own work (the commit record's flush, c in point 1), after which the lock
is let go. Where c is about 0, as on `mendari-pg-test`, the hold is the lock's; where a commit
costs more, the lock is held c longer than the access line says, and c is measured where it is
paid before the trigger is read (point 5).

## What the design reviews found

Two engineers who wrote none of the draft reviewed it before any code, each measuring on
`mendari-pg-test`: the first (R1) approved it with changes, the second (R2) asked for rework. Each
finding, and what was done; "in part" says what was not taken, and why.

| # | Severity | Finding | Done |
|---|---|---|---|
| R1-1 | High | A write sent with the lock in one round trip commits after a cut (measured: 1 row kept, against today's 0), the watchdog's cut was `StoreBusy` and tried again, and point 4.5 (e) had no id to look up | Point 3: the id and backend come before anything that can commit; a cut of the round trip that carries the write is looked up, never `StoreBusy`; each round trip is armed for the server's bounds it carries; the fault is planted at `db.commit.sent` and in the simulator; point 4 asks the same of a one-round-trip form; "changes nothing in how a failure is answered" is gone |
| R1-2 | High | Sibling data-modifying statements chained rows out of `seq` order (the epoch's event at 3; two kinds reversed) | Point 2's rule: every chained row in one `VALUES` list, in chain order; the epoch decided from the read, its row inserted unconditionally; property 1 asserts `seq` order equals hash order; PF-8 |
| R1-3 | Medium | A function in the schema makes the fence depend on it: a replaced body lets an older writer through, a dropped one answers 500 | Point 4: the mark an argument, a name for each mark, a retired body that raises the fence's own `check_violation` (measured: read as `WriterFenced`), `-m older` over a call after the fence |
| R1-4 | Medium | The draft's (f) answers committed members as failed; one exception is shared by every member | In part. Point 5: a committed flag, members answered from it, an error after the commit the leader's alone, each member its own error, and the planted fault at `db.commit.after`. Not `from` the leader's error, as proposed, but `from None`: chained, it prints the leader's error, whose text can hold a row (measured, `error_detail.py`), which R2-14 asks to keep from crossing |
| R1-5 | Medium | Point 4.6's bounds: a soonest member's instant cuts batches again and again; the lock waited for twice; `OutOfTime` where a decision gets `StoreBusy` | In part. Point 5: a member with less than the lock's bound left is written alone; one cut by another's instant rejoins at once, its try not counted; `StoreBusy("lock")`, as today. Not the shared budget of the queue and the lock (the join time and 5 s): the queue takes the place of the wait for a writer and is bounded as it is, 30 s, then the lock's 5 s, so the lock is waited for once; a 5 s bound on that wait is the one ADR-0029 point 2 measured refusing 23 of 96 decisions (R2-12) |
| R1-6 | Medium | c was about 0 wherever the draft measured; its conclusions rest on that; asynchronous commit missing | Every ceiling and conclusion conditional on c, with the arithmetic at 1 and 2 ms (points 1 and 5); c measured on Linux and a Neon preview branch is a condition of the trigger; asynchronous commit with a barrier in the Alternatives, measured again |
| R1-7 | Medium | The trigger's metric, a client histogram, cannot see a one-round-trip hold, and would fire at 3–4% | Holds read at the server, and every hold in point 1 restated so; the trigger reads the server's hold and waits, summed across every instance (point 5) |
| R1-8 | Medium | Stamping in SQL loses `ChainHeadUnreadable` and the simulator's clock | Stage 1 keeps the time in Python, unchanged; point 4 asks a form that stamps in SQL for the time as a parameter under the override, `timestamptz`, a mapped SQLSTATE, and a property against Python on both databases |
| R1-9 | Medium | "At 0 ms the work outside the lock binds first" contradicts the bench (95%, 97.5%) | Context corrected; the site's shape measured in point 1 (stage 1 frees the lock there), and, after stage 1, in the bench, an input of the trigger |
| R1-10 | Low | Stage 1 held three round trips, not two; the read can ride with `BEGIN` and the write with `COMMIT` | Measured (w10c, w10p); stage 1 is w10p, one round trip, counted the same everywhere |
| R1-11 | Low | The draft's (d) wrote each member alone after any error | Point 5 classifies by SQLSTATE class, as proposed |
| R1-12 | Low | Summed usage is not byte for byte (float); the usage day was read before the queue | Stage 1 reads the day under the lock, as today; point 5's properties compare `cost_usd` within a tolerance (measured, `float_sums.py`) |
| R1-13 | Low | "Milliseconds" understated the holds' window; the burst model ignored the wait for a writer | The window is the member's wait, closed by E4; bursts measured with both waits (What it costs) |
| R1-14 | Nit | Citations anchored to `8ac2ca50` | Re-anchored to main, `4c39222c`; the contrasts with `survey/integrate` now describe main |
| R1-15 | Nit | SQLite's 0.066 ms is macOS's `fsync` | The platform is stated beside it |
| R2-1 | High | Stage 1 held three round trips; w10c and w10p measured 1.4–1.5 and 2.4–2.6 times its ceiling | In part. Stage 1 is w10p, measured again (point 1). The read goes with the open's own `BEGIN`, so the lock is still taken at `db.session.open` and the simulator's lock point does not move. Through PgBouncer and the hosted pooler: E3's trial, before it ships, not measured here. Not the Sync between the write and `COMMIT` (R2-3) |
| R2-2 | High | The function wrote mark 3 from its body, is a one-way door, compared times as text, and was invisible to the pin | Point 4: the mark an argument, a name for each mark, instants and `ChainHeadUnreadable`, an older-releases test after the fence, the definition pinned, the door weighed against w10p, which adds no schema object |
| R2-3 | High | (d) and (e) do not hold for a pipelined `COMMIT`: rewrites meet committed rows; under one Sync no id arrives | In part. Any failure after the flush is unknown and looked up (points 3 and 5); a duplicate key on a decision's own id is read back and compared; the cut after the flush is tested at `db.commit.sent`. Not the Sync, since the id now comes before anything that can commit, and psycopg's `Pipeline.sync()` waits for the answers, a round trip more (w10ps: 11.6–12.1 ms held at 5 ms, against w10p's 6.1). Not the look-up without the id: where the write travels with the lock, a look-up that takes the lock may take it before the cut transaction does, which then commits (R1's `pipeline_cut.py`); where it holds the lock, being sure without its backend means outwaiting its bounds, 35 s, past `READ_BACK_S`'s 10 |
| R2-4 | High | Unconditional conclusions on a `COMMIT` that costs nothing; "70 to 110 times" was a ratio of modelled ceilings | Conditional on c; modelled beside measured, each labelled; the survey's claim kept open until c is measured where commits are paid |
| R2-5 | Medium | The writer pin cannot see the new write | The pin fed from the prepared rows, a test of Postgres against SQLite (point 6), a function's definition pinned (point 4) |
| R2-6 | Medium | Stage 1 brought back the rewrite review item 3 sequenced away | Stage 1 is E3's first trial: the write is rewritten once, by E3 (Consequences) |
| R2-7 | Medium | Stage 3 designed in full for a trigger nobody measured | This record keeps the trigger, the measurements and what its record must hold; the asks that stand on their own (the list, E4's conditions for each decision, the look-up for single decisions) on their own merits |
| R2-8 | Medium | The trigger cannot be read without an SDK; `store.busy` fires only once decisions were shed | The lock's wait and hold on the access line, which needs no SDK (point 2); the metric stated as needing one; the bench at the hosted instance's measured concurrency (point 5) |
| R2-9 | Medium | The soonest member's instant bounds the whole batch | A member with less than the lock's bound left is written alone; a property that no member's instant shortens another's wait (point 5) |
| R2-10 | Medium | Four gaps in the tests | Point 5: older releases with a batch of two organizations, members' p95 and p99 gated; point 6: the chained time pinned in property 1, the kept head asserted by table; the cut after the flush, points 3 and 5 |
| R2-11 | Low | A span link from each member into the leader's trace | No link: a root span for the batch, its id an attribute on the allow-lists, the canary extended (point 5) |
| R2-12 | Low | The queue's 5 s silently replaced ADR-0029's measured 30 s | The queue is bounded as the wait for a writer it replaces, 30 s, then the lock's 5 s (point 5); bursts measured (What it costs) |
| R2-13 | Low | The look-up is worth having now for single decisions; the draft contradicted itself | Point 3 adopts it for every decision, amending ADR-0029; its 10 s added to a decision's wait; "answered what it would be alone" includes it |
| R2-14 | Low | Errors cross between members | Each member's own error, `from None`; rewrites outside the `except` block; a planted-marker property (point 5) |
| R2-15 | Nit | Title, round-trip counts, "byte for byte", holds beside latencies, an inferred hold | Retitled; counted the same everywhere; the shared `created_at` a stated compatible change; holds and the record's time in separate columns; every hold read at the server |

## What it costs, and what it yields

**Yield.** No stage lets an agent automate one more decision: each writes, after the policy's last
step, what the decision already is (326 of 600). What stage 1 buys is how many decisions a
deployment records, how soon, before its lock sheds them (ADR-0029: a wait for the lock past 5 s
is refused, tried again within the decision's time, then `DecisionUnrecorded`, a 503), and an
answer for a cut commit:

- **64 decisions in flight** on four processes as served, the database 5 ms away: each took
  4.31 s at the median today (p95 4.75 s, within a quarter of a second of the lock's bound), 1.14 s
  with w10 and 0.43 s with w10p (p95 0.49 to 0.50 s); the function 0.39 to 0.46 s (p95 1.0 to
  1.2 s). At 1 ms: 1.06 s, 0.38 s and 0.20 s; the function 0.14 s.
- **A burst** of decisions that reach their record at once, each written once (no try again), the
  database 5 ms away (`burst.py`, loads 7.1 to 10.7). As served, with 2 writers a process waited
  for 30 s and then the lock for 5 s: 3 processes of 32 (ADR-0029 point 2's burst) recorded all 96
  in every shape, the slowest after 6.99 s today, 0.71 s with stage 1 and 0.28 s with the
  function; 6 processes of 32 recorded all 192, the slowest after 13.82 s, 1.43 s and 0.26 s. With
  each decision on a connection of its own, waiting at the lock itself (many instances, one
  decision each), today recorded 66 of 80 and refused 14 at the lock's 5 s; stage 1 and the
  function recorded all 80, the slowest after 0.90 s and 0.45 s. The draft's "about 80 decisions
  today within the lock's 5 s" held only for that last shape: as served, today absorbs a larger
  burst, more slowly, because most of it waits for a writer.
- **The CDS order hook** decides and records up to 50 orders in turn (`MAX_ORDERS`,
  `standards/cds_hooks.py:96`; the loop at `:311-330`). At 5 ms their records hold the lock
  3.1 to 3.5 s in all today, 0.31 s with stage 1 and 0.016 to 0.018 s with the function; the
  records themselves take about 3.7 s, 0.63 to 0.64 s and 0.32 s, each record's pool check a
  round trip more. Groups give it nothing: its orders come in turn, never at once.
- **A cut commit is answered** with the decision when the database kept it, where today it is a
  500 whose resend decides again (point 3).
- **The one-machine install** (one process, 32 callers, 0 ms) records 1.41 times today's
  decisions a second with stage 1 (196.0 against 138.8), its lock held 27% of each second where
  today it is held 95 to 96%, so a burst there no longer queues at the lock; each decision takes
  127.8 ms at the median against 228.4, though in the prototype the p95 rose, 396.2 ms against
  259.2 (point 1), which the bench as built measures (point 6). Built, with the 28 callers the
  install admits at once, it measured 1.20 times main's (211.5 against 176.3; 1.35 times
  through PgBouncer), the lock held 59% of each second where main's is held 97%, and the p95
  lower, 148.3 ms against 176.5 ("What building it found").

**Cost.**

- **Stage 1:** the write path of `core/audit/_decisions.py`, `_chain.py`, `_notes.py` and
  `_usage.py`'s day, laid out in a module of its own (`_write.py`); in `core/db.py`, the read in
  `BEGIN`'s message, the write sent with `COMMIT`, the look-up and the round trips' client bounds;
  one fail point, two planted faults, the round-trip counter's pipeline mode, the pin's hook, two
  fields of the access line and a histogram. No table, kind, key,
  dependency or setting. Its risks: the one statement's correctness, which property 1 holds to
  main's path and PF-8 tests; the look-up's, which the cases of point 6 and PF-7 test; pipeline
  mode through the poolers, E3's trial; a role refused `pg_terminate_backend`, where a cut
  commit is answered as today; and the tail at the one-machine install's shape, whose p95 rose in
  the prototype (point 1) and fell in the bench as built (148.3 ms against 176.5). The baselines
  it lowers are written again and the simulator's seeds found again.
- **The rest of E3:** E3's, with point 4's asks.
- **Group commit:** its own record's, once its trigger is met.

## Consequences

- Stage 1 delivers the survey's change 7 past its estimate: measured at 5.3 to 5.6 times today
  where the lock binds at 1 ms and 10.0 to 10.6 times at 5 ms, where the survey estimated 3 to 5
  times and the draft's form measured 2.8 to 4.0; at the one-machine install's shape it records
  1.41 times today, and the lock is no longer what binds there. Those are the prototype's, with
  4 processes of 16 callers. Built, the bench, whose 8 callers run on one or two processes,
  measured 2.6 to 4.8 times main at 1 and 5 ms, and 1.20 times at the install's shape (28
  callers), where the lock is held 59% of each second.
- Review item 3 holds: the chained write is rewritten once, by E3, whose first trial is stage 1,
  and E4 adds its conditions to that write. Nothing here departs from it.
- Stage 1 holds the lock across one round trip. Statement 4's counter passes; its words are met
  only by a write in one round trip, and if E3 keeps stage 1 it names and bounds the exemption.
- ADR-0029 is amended for a decision's record: a `COMMIT` cut on the client is looked up, not
  raised as the driver raised it.
- Every exclusive session reads the head once; the access line says what each request held the
  lock for, and the trigger of group commit reads it.
- E4 designs its conditions as predicates on one read under the lock, applied to each decision of
  a list on its own.
- Group commit waits for its trigger, and its design for the record of the wave that builds it.
- The survey's "only route to about 100x" stays open: measured in the prototype, stage 1 is
  worth 10.0 to 10.6 times at 5 ms and the function 8.9 to 31; modelled, a write in one round
  trip raises the lock's ceiling about 170 to 220 times where c is about 0, and about 27 to 31
  times where it is 2 ms.

## Not decided here

- **E3's form:** stage 1 kept, a statement that hashes in SQL, or a function; its trials through
  PgBouncer and the hosted pooler; how it runs under row-level security (E7), and with it whether a
  batch may span organizations.
- **E4's conditions and keys,** beyond what point 4 asks of them.
- **The hosted service's numbers:** how many requests an instance serves at once, and what its
  database's `COMMIT` costs; and with them, group commit against asynchronous commit with a
  barrier. Measured before either is begun, never on production.
- **The look-up for other exclusive sessions** (a review, a hold, an evaluation's report): they
  keep today's answer to a cut `COMMIT`.
- **More readers, or fewer reads a decision:** what bounds one process after stage 1 (E3's ceiling
  on a decision's round trips).
- **Deciding a CDS hook's orders side by side,** which group commit would then batch.
- **A chain for each organization,** set aside by the program's measurement
  (`notes/engineering.md`: "no lock across a round trip, one order kept").

## Alternatives considered

- **The draft's stage 1 (w10):** the read and the write a round trip each, three round trips held.
  Measured at 2.8 to 4.0 times today where w10p, with the same hashing and statement, is 5.3 to
  10.6 times: only where two messages travel differs.
- **A Sync between the write and `COMMIT`** (w10ps), to have the write's answer, with its id,
  before `COMMIT`'s. Through psycopg's `Pipeline.sync()` it waits for that answer, a round trip
  more under the lock (held 11.6 to 12.1 ms at 5 ms, against w10p's 6.1); sent at the protocol
  level it adds none (review 2: the write's answer at 1.6 ms, `COMMIT`'s at 1,515 ms, run again),
  but the id it would bring is in hand before.
- **A look-up without the id** (take the chain's lock on another connection, then read the
  decision's row). Where the write travels with the lock, the look-up may take the lock before the
  cut transaction does, read nothing, and be wrong when that transaction commits after it; where
  the cut transaction holds the lock, being sure means outwaiting its bounds (5 + 30 s), past
  `READ_BACK_S`; with its backend's id it is ended at once.
- **Group commit now, on the draft's stage 1** (the survey's change 12 as written). Measured
  within about a quarter of w10p alone either way: 0.84 times it at 5 ms as served (119.6 against
  142.6) and 1.23 to 1.28 times it elsewhere; level with it in one process; 13 to 44% lower on a
  busier machine (point 1). It brings a batcher, a wider failure surface and Statement 4 still
  unmet, where w10p gets as much with one statement and no batcher.
- **Group commit on stage 1 as revised.** As served, 1.25 and 1.05 times w10p alone at 1 and 5 ms
  (395.5 and 150.3 a second); with a reader for each caller, 1.5 and 2.0 times (487.7 and 296.1),
  below the function alone there (548.0 to 572.9; 427.1); level with w10p in one process; 13 to
  72% lower on a busier machine (point 1). Left to the trigger: where c is large it is worth more
  (point 5).
- **Asynchronous commit with a barrier.** The chained write commits with `SET LOCAL
  synchronous_commit = off`, so the lock is let go before the log's flush, and the caller is
  answered only after a barrier outside the lock. The log's order makes a crash lose only a suffix,
  so the chain stays a durable prefix. Measured (`review-0033/async_barrier.py`, run again, load
  4.5): an asynchronous commit's log was not yet flushed right after it in 300 of 300 tries; a
  later synchronous commit that only takes an id flushed it in 0 of 150, since it writes no log and
  so commits asynchronously too; one that updates a row flushed it in 150 of 150. Its costs: rows
  are visible to readers before they are durable (a reviewer could act on a decision a crash then
  loses); one more round trip a decision, outside the lock; and a barrier that writes to the log,
  though one barrier covers every decision committed before it. It takes c out of every hold
  without a batch, which groups cannot do across organizations under E7: chosen against group
  commit once c is measured (point 5).
- **A linger** (waiting a millisecond or more for a batch to fill). It adds that wait to every
  decision when the lock is free, the one time a batch buys nothing; batches form by themselves
  while the lock is held.
- **A committer thread of the store's own.** No request's instant bounds it and no request's
  context is its own, and it runs when nothing is served. The waiting request's thread leads.
- **One answer for every failure of a batch:** every member refused (one bad record refuses its
  batch-mates, again each time they meet it), or the whole batch tried again (the same, until
  their time runs out). Point 5 classifies instead.
- **Letting go of the lock before the commit** (a session's lock released after the insert, or a
  sequence with the hash computed later). The next writer would chain after a row that may still
  roll back. E3 tries a sequencer with two writers that commit out of order; this record leaves it
  there.
- **More processes.** They add readers, callers and CPU, never the lock: the bench's second process
  added nothing at 1 or 5 ms, and four processes on w10p reached the lock's ceiling (142.6 and
  145.8 decisions a second at 5 ms) and no further.
