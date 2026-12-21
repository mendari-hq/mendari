# The qualifying run at 1 and 10 million events

Row 14 of [the engineering standard](../../docs/engineering-standard.md) is open until verification,
the review queue, retention and the benchmark stay under stated ceilings at 1 and 10 million events,
on a machine set aside for it. This page is the steps, what one command does, and what was found
while building it. **No qualifying run has been made.** Nothing here ran at a million events.

## The steps

1. The owner reads `tests/baselines/scale-profiles/qualifying.json`: the machine, the ceilings, the
   durations and the most hours the last size may take, which the run holds to. Its ceilings are
   [ADR-0041's proposals](../../docs/decisions/ADR-0041-organization-data-and-scale.md#proposed-acceptance-budgets)
   and are marked `proposed`.
2. To approve, change two fields and **commit**: `approved` from `null` to
   `{"by": "...", "on": "2026-12-31"}`, and `ceilings.status` to `approved`. The commit must be
   on a branch the server can fetch. Any other edit makes another profile.
3. Rent the machine: Debian or Ubuntu with systemd, 8 dedicated cores, 32 GiB, no swap, 700 GiB
   free on a local SSD. It serves nothing else and holds no real data. Copy one file to it,
   `scripts/bootstrap_scale.sh`, and as root:

   ```sh
   sh bootstrap_scale.sh prepare 0123456789abcdef0123456789abcdef01234567   # the commit's whole hash
   sh bootstrap_scale.sh start tests/baselines/scale-profiles/rehearsal.json
   sh bootstrap_scale.sh status
   ```

   The rehearsal tries the machine for two or three hours and proves nothing. Then clear its folder and
   start the real one, which goes on alone, after a reboot too:

   ```sh
   sh bootstrap_scale.sh stop
   sh bootstrap_scale.sh reset
   sh bootstrap_scale.sh start tests/baselines/scale-profiles/qualifying.json
   ```
4. `status` shows the last stages. `sh bootstrap_scale.sh collect` writes the reports and records to
   one archive and prints its SHA-256. Copy it away, then delete the server.
5. Anyone can judge the records again, in a checkout of the same commit, with the archive opened in a
   folder of its own:

   ```sh
   uv run python scripts/qualify_scale.py check --work FOLDER
   ```

There is no key, password or token in any of this. The run makes a random password for its own
disposable database, and `collect` leaves it out.

## What one command does

`scripts/qualify_scale.py run --profile FILE --work FOLDER` runs 169 stages in a fixed order and
chooses nothing while it runs but to stop.

| Size | What runs, on SQLite and on Postgres |
|---|---|
| 100,000 (pilot) | One seed: two builds, then every offline job, the queue and the grid, engine and registry. It only measures growth. |
| 1,000,000 | The same with seeds 41 and 4101. Then both histories in one database, each fault once as a soak will meet it (the drill), and twelve soaks of 6 hours after a 15-minute warmup: SQLite, direct and pooled, both seeds, with the jobs and without. |
| the stop rule | below |
| 10,000,000 | As at 1,000,000, and one soak of 24 hours, direct, seed 41. |

The soaks' schedules alone take 75 hours at the first size and 99.25 at the last.

- **The soak** starts two real `mendari serve` processes on a clone, measures for two minutes what
  they complete flat out, then offers 60% of it on
  [the plan's schedule](e7-trials/soak.md#proposed-offsets-and-populations), whatever the answers
  do. The jobs run in processes of their own. A witness apart from the store notes what each caller
  was told. At the end everything is drained, reopened, verified and compared with it.
- **Before its hours are spent** a soak reckons the disk its whole schedule will fill, from what each
  request stored flat out, with 25% to spare. One that would not fit fails in its first minutes.
- **The drill** gives each fault its own minute of the plan and the steady minute before it, on the real
  clock, at the soak's load and held to the soak's score. What breaks there costs a quarter of an hour. It
  holds back the soaks that rest on it.
- **Two faults are stand-ins**, and the report says what each one is: 0.6.0 has no key cache and no key
  manager. `cache_expiry` replaces every session, `manager_outage` stops the agent's service.
- **The stalled row** is the `load` job's fault: a process of the product's own writes the hot owner's
  usage row and is stopped (`SIGSTOP`) for 30 seconds once its write has left
  ([what it was before](#the-stalled-row)).
- **The development soak** (`scripts/bench_soak.py`, 5 or 10 minutes) is as it was and says
  `qualifying: false`, as do `bench_data.py` and `bench_scale.py`.

### Stopped and started again

Each stage's record is written whole when it ends. The same command on the same folder keeps every
finished stage, drops what the stop cut short and does that stage again from its start, a soak
included: six hours in two halves are not six hours. The folder refuses another profile, changed code, a
second runner, and **another machine**: one whose processors, memory, disk or swap are not those the run
began on, or a checkout that is not the same clean commit. The machine is read again around every stage.

A failed stage stays failed, so that no plain restart hides it. `--retry-failed` tries it again, with the
earlier attempts kept in its record and printed with the verdict. **A failure that may be the product's
stands whatever a later attempt shows**: that run cannot qualify, and does not start its last size. Only
what the machine or the run itself stopped may be tried again and still qualify: the disk's reserve, a
machine or code that changed, a clean-up that waited for another stage. So may a stage cut short by a
reboot or a stop, which the report names. It cannot tell a reboot from a person who did not like how a
soak was going, so read `tried_again` in the report.

### The stop rule

Before the last size, the hours are reckoned from the pilot and the first size: each job takes as much
longer again as it just did, and never less than the data grows. Soaks add their schedules, and
latency cells, a fixed number of requests, do not grow. The run ends with exit 3 when that is over
`stop.last_hours` (220), when the disk would not hold it, or when a stage of the first size failed. A soak
or a drill that ended and found something wrong, a lost decision or a late answer, has failed. (A
rehearsal goes on past late answers alone.)

**The hours are held to, not only reckoned.** Before each stage of the last size, the hours on the wall
since it was let start, stops included, and those still forecast must fit in the 220. No worker may
outlast what is left of them. A run stopped there ends with exit 3, and no later start goes on.

The forecast, by stage, is in the record either way. It also names each job whose memory is on its way
past its ceiling. That is a warning alone: a ceiling missed at 1,000,000 does not stop the run, since
the larger size is still worth knowing, and the owner may stop it there with `bootstrap_scale.sh stop`.

### What qualifies

`report.json` says `qualifying: true` only where all of these hold, and otherwise gives each reason:

- the profile is of the kind `qualifying`, approved, and byte for byte the file of the commit that
  ran, made before the start, in a clean checkout;
- the machine is at least the one the profile names;
- every stage finished, with no failure tried again but those named above, the two databases agree on each build, and each soak ran whole on the real
  clock with no failure in its score, its faults or its comparison with the witness;
- every figure is under its ceiling: 1,000 replies or more in each latency cell, none refused. A
  figure that is missing is a failed check.

A run that could never qualify (not approved, not committed, a smaller machine) is refused before any
work. A profile of the kind `rehearsal` can be neither approved nor qualify. A qualifying one cannot
shorten a duration, drop a seed, path or store, speed up the clock, raise a ceiling over ADR-0041's, allow
swap, or give Postgres any setting but the sizes of its memory, its log and its connections.

Left to the owner's reading alone: how large the machine is (a smaller one makes the ceilings harder to
meet, not easier), what each stage may use of it (`limits`), and the 220 hours.

## Why builds, purge and full checks grew faster than the data

The old SQLite trial took 25 to 33 times as long to build, 32 to 36 to purge and 18 to 21 to check
fully for ten times the data (100,000 to 1,000,000). On 2026-12-19 version 0.6.0 was measured at 10,000
and 100,000 events, seed 41, on a shared Mac. Counts are SQLite's own.

| Ten times the data | Seconds | Instructions | Pages written | Pages not in SQLite's cache |
|---|---:|---:|---:|---:|
| Build | 16.7 to 167 (10.0) | 10.1 | 10.4 | 16.9 |
| Full check | 0.87 to 9.4 (10.9) | 10.1 | none | 13.4 |
| Sweep (the `purge` job's timed part) | 0.22 to 4.7 (21) | 10.2 (with its checks) | **24** | 15.2 (with its checks) |

**No step of these three reads or computes more than its share.** Instructions follow the data exactly, so there is no
hidden scan and no query to mend. What grows is the pages each row touches. The write-ahead log of one
sweep, unfolded, by what each page belongs to:

| Pages the sweep wrote | 10,000 events | 100,000 events | Times |
|---|---:|---:|---:|
| `audit_events_prev_hash` | 609 | 16,965 | 28 |
| `audit_events_decision` | 386 | 13,048 | 34 |
| `decision_inputs`, its key's index | 122 | 6,885 | 56 |
| `decision_inputs`, its rows | 798 | 9,191 | 12 |
| everything else | 144 | 1,405 | 10 |
| all | 2,059 | 47,494 | 23 |

Three indexes are in the order of random values: a hash, and decision ids. A batch of 500 rows lands in
500 random places. In an index of 60 pages they share pages. In one of 2,000 nearly every row has a page
of its own. That ends: at 100,000 events a chained row already writes 1.1 pages of the first index, and
it cannot write many more. So from 1,000,000 to 10,000,000 the pages written should grow as the data.
The rest of the old figures is the disk. Those same random pages came from a 3.7 GB file on a busy Mac
with 16 GiB, where the system no longer kept them all in memory. This is reasoned from the counts, not
measured: the pilot and the first size on the rented machine will show it, and the stop rule uses what
they show.

**Where it lies, and what is proposed.** The indexes are in `core/audit/_schema.py` and the connection's
settings in `core/db.py`. Both are in `SOURCES` (`tests/support/signed_crossing.py`), so neither was
changed, and neither change is recommended now:

1. *A larger page cache* (`PRAGMA cache_size`, 64 MiB for 2). Tried here: 31% fewer pages missed in a
   full check (8.2 s for 9.4) and half as many in a build, which was no faster (194 s for 167, on a
   machine whose load had risen), with the sweep the same (4.6 s for 4.7). It adds up to 64 MiB to each
   pooled connection, against a ceiling of 512 MiB a server. Not worth it on these figures.
2. *No index on `prev_hash`.* It is what makes the database itself refuse a second event after the same
   one. Its cost is a page a row. Giving that up would need another guard, a new mark and a migration.
3. *Ids in the order of time* for decisions would put new rows side by side in both other indexes. An id
   would then tell when its decision was made. That is a choice for its own record, with a new mark.

### Looked at again on 2026-12-20, to 300,000 events

Counts at 10,000, 30,000, 100,000 and 300,000 events, both databases, seed 41, on the same shared Mac:
SQLite's instructions and page misses, Postgres's rows and pages read. Nothing larger was built, so every
figure below for a million or more is reckoned. The table above holds for the engine on SQLite. Three
things in the product did grow faster than the data, all in retention, and are mended:

| What grew | Why | Now |
|---|---|---|
| **The notes that follow an erased input** (`erase_later_notes`), on Postgres | Its `EXISTS` became a join. With figures behind, as they are right after a large sweep, every page of notes read every erasure on the chain, mostly under the chain's lock. | One look by decision for each note |
| **A sweep's batches** (`purge_inputs`, `purge_notes`), on Postgres while a long export or a dump runs | Each batch began again at the first row, and passed over all those already deleted, under the lock. | Each batch goes on from the last. The look from the start again is made once, outside the lock |
| **The sweep of abandoned uploads**, on both | Each batch passed over every live upload again. | Each batch goes on from the last |

Pages read before and after. The chain ends at the same hash either way, at each size on both databases:

| Step | | 10,000 | 30,000 | 100,000 | 300,000 |
|---|---|---:|---:|---:|---:|
| Later notes, Postgres | before | 37,081 | 274,004 | 3,418,142 | 5,152,716 |
| | after | 29,085 | 90,381 | 319,821 | 952,802 |
| Inputs, Postgres, an old snapshot held | before | 20,455 | 76,490 | 321,770 | 1,337,251 |
| | after | 20,115 | 71,471 | 257,908 | 741,100 |
| Inputs, Postgres, none held | before | 19,918 | 71,532 | 258,976 | 750,898 |
| | after | 19,615 | 71,252 | 257,898 | 741,108 |
| Notes, Postgres, none held | before | 13,026 | 38,899 | 155,706 | 455,325 |
| | after | 13,039 | 38,849 | 155,330 | 470,618 |

| Uploads, half of them live | | 2,000 | 6,000 | 20,000 |
|---|---|---:|---:|---:|
| SQLite | before | 38,603 | 220,784 | 1,817,492 |
| | after | 25,046 | 90,553 | 332,386 |
| Postgres | before | 34,934 | 133,639 | 907,147 |
| | after | 30,824 | 93,656 | 413,933 |

The 300,000 on Postgres is a copy of SQLite's rows. The later notes' old figure there is smaller than its
growth foretold: how bad that plan was depended on what Postgres knew at the time. The notes' 3% more is a
parallel plan it chose for eight of the 31 batches, whose workers read ahead by some 370 rows, whatever the backlog. On SQLite inputs, notes and later notes write the
same pages as before and take 5%, 4% and 21% more instructions.

`tests/test_retention_growth.py` holds all three by those counts. The `retention` figure times `purge`
alone, so it never held the first and the third: `mendari phi purge` and the scheduled job run them after it.

**What was found and not mended:**

- **The registry's build is truly quadratic, in the product's own writes, and stands in the way of the
  run.** 45 million, 486 million and 5,686 million instructions at 10,000, 30,000 and 100,000 events. A
  review reads its version's whole history and then all reviews for the next number, a token counts all
  tokens and a ticket reads all tickets, for want of an index, the last three under the chain's lock. The
  seed would take about 15 hours at a million, where a worker has 8, and cannot reach ten. A trial with six indexes and
  two narrower reads made the same bytes in proportion to the data (81 million at 100,000, 247 million at
  300,000). It needs a new registry mark and a migration, and `hub/registry.py` is in `SOURCES`, so it is
  proposed here for the next mark and not made: indexes on `hub_reviews (namespace, name, version,
  ordinal)` and `(ordinal)`, `hub_publisher_tokens (org, created_at)` and `(org, namespace, expires_at)`
  where `revoked_at` is null, `hub_tickets (site, commitment)`, and `hub_site_reports (site)` and
  `(supersedes)`. The harness does not add them by itself: it would hide what a large registry costs.
- **The registry's full check may pass its 1,024 MiB at ten million.** It keeps a key and a hash for
  every row: 135 MiB at a million and some 1,480 at ten, by a simulation of that dictionary. It also lies in
  `hub/registry.py`. Checking the reviews in a further pass of the chain should bring it to about 820. The
  time is in proportion (about 400 s of 3,000).
- **The engine's check, the export and both verifiers** grow with the data, on both databases.
- **The engine's sweep on SQLite** has no query to mend, as said above. At 300,000 events a batch writes 694,
  623 and 441 pages of those three indexes for its 500 rows, so it can hardly grow further.
  Reckoned at 1,050 to 1,150 s of 1,200 at ten million, it is the ceiling with the least to spare.
- **The queue's page for no organization** (open mode) on Postgres sorts every decision: 11,206 pages at
  100,000 events. An organization's page is flat. The mend is in `core/audit/_decisions.py`, in `SOURCES`.

## What the queue stage's failure was

The [first run at a million events](e7-trials/engine-1m-41-sqlite-queue-failure.json) lost its queue
worker and kept no reason, so what follows is the best explanation and not a certainty.

- **The slow page.** The queue had no index by organization. An empty organization's first page walked
  every pending decision. Here, with the two indexes of `/6` dropped from a copy, that page takes 16,200
  instructions at 10,000 events and 161,400 at 100,000. At a million it took 1.6 million and 20.7 seconds
  alone ([the isolated check](e7-trials/queue-recovery.md)). With the indexes it takes under 100 at
  either size here, and `tests/test_queue_pages.py` holds that by counting.
- **The lost stage.** The harness's HTTP client gave up after 30 seconds, and that ended the worker. A
  page of 20.7 seconds is close enough to it on a machine that busy. Nothing else in that worker has a
  bound of that order.

Both are mended. The product's part came with `/6`. In the harness, a page at scale is now waited for up
to ten minutes and reported as the figure it is, which its ceiling of 500 ms then fails, and a worker
that fails says where and with what kind of error (`tests/test_scale_service.py`).

## What may keep the run from qualifying

Known before it starts, so that nobody is surprised by it after two weeks:

- **The soaks grow past their own size.** Every page of the queue a reviewer opens chains up to 50
  `input.read` events. In the rehearsal one request stored 4.7 events and 14 KB. At 100 requests a second,
  six hours would add about 11 million events and 33 GB, and the 24 hours about 43 million and 127 GB. Each
  soak ends by exporting its whole log to both verifiers. The second one (`verifiers/log`) kept every
  entry in memory, 4 GiB at ten million by its line, which the soak's last check would not have
  survived. It now keeps neither entries nor tiles: 193 to 220 MiB at ten million leaves, on an export a
  script made (2026-12-19). The run is its first at that size on a log the engine wrote.
- **SQLite's write-ahead file grows while requests never pause.** SQLite starts the file over only at a
  moment when no reader needs it, and two busy servers leave few such moments. In five sped-up soaks of
  some 14,000 to 22,000 requests it reached 200 to 960 MB, 14 to 61 KB a request, with the jobs or without,
  while the store itself grew by about 0.2 GB. That no reader is merely left open is likely, since the file did
  start over between, but it was not proved. At 100 requests a second six hours could write 140 GB at worst, so the first size may use 256 GiB of disk, and `wal_peak_bytes` in the soak's
  record says what it came to. The remedy would be the product's: have a server empty the file once it is
  past a bound, as it already does after an erasure (`truncate_wal` in `core/db.py`, which is in
  `SOURCES`, and `server/wal_retry.py`). It is proposed here and not made.
- **The registry's build does not reach a million events in its 8 hours**
  ([why](#looked-at-again-on-2026-12-20-to-300000-events)). Until the registry has its indexes, the run
  stops at that stage.
- **A million-event soak has never run.** Its capacity, and so its size, is not known.

## The rehearsal of 2026-12-19

`rehearsal.json` was run whole, from a clean checkout, on a shared Mac with other work on it: 10,000,
14,000 and 20,000 events, both databases, seed 41, soaks of 35 planned minutes sped up 15 times. All 105
stages finished in an hour and 49 minutes, the stop rule let the last size start (1.1 hours reckoned of 2
allowed), and `check` judged the records the same again. In the two drills each of the six faults was
confirmed and recovered from. In all 13 soaks and both drills nothing was lost, doubled or unexplained
against the witness, and both verifiers passed the final export.

The report says `qualifying: false`: a rehearsal never qualifies, the profile is not approved, every
sped-up soak failed its score (late answers above all), and 72 latency cells had too few replies to
count. None of the 72 was over its time.

What earlier tries of the same day showed:

- **Killed** (`kill -9`) during a build and **stopped** (`SIGTERM`) during a full check, it went on from
  there. The finished records were the same bytes.
- **A changed source file** ended the run, with each later stage marked `sources-changed`.
- **The stop rule stopped one for real**, on the disk. Its forecast then took a day's soak as four times
  six hours where the rehearsal's are equally long, and now goes by the schedule.
- **One soak of five minutes on the real clock** (Postgres, direct, 48 requests a second flat out): all
  8,686 requests answered and kept, with the busy machine's slow answers its only failures (`lag`, and the
  p99 of decisions and of the queue). **No soak has passed its score yet**, and until the change below
  none with the jobs on could have.

This rehearsal came before the review's changes of the same day. It was not run whole again: what was tried
of the changed parts is below.

A sped-up clock also hid one fault of the harness, found by reading: a session ends after 30 idle minutes,
and the administrator who sets holds asks once an hour. Everyone now signs in again every 15 minutes.

### The stalled row

Every soak with the jobs on meets this fault in its second hour, 13 of the 25. As first built, the harness
itself locked the hot owner's usage row for 20 seconds (on SQLite, the one writer's lock for two). A
decision's record waits for that row while it holds the chain's lock, so everyone waited, up to the five
seconds of a lock's bound and one after another. The score allows a small owner's p99 250 ms more. So on
Postgres each of those soaks would have failed on any machine, and on SQLite nearly every one.

The bound was not changed. The fault was the wrong one. The bound is the `load` job's, for a writer of the
product's own that is stopped, and since [ADR-0038](../../docs/decisions/ADR-0038-one-statement-under-the-chains-lock.md)
(D3) such a writer sends its row and its `COMMIT` together and holds nothing while it is stopped. The soak
now does what that job does. A release whose writer held the row again would fail here.

One minute of the plan on real servers and the real clock, 14,000 events, the shared Mac, the p99 of the small
owner in the steady minute before and in the fault's:

| Offered | What was stalled | SQLite | Postgres | The minute's failures |
|---|---|---|---|---|
| 12 a second | the row locked by the harness | 36 to 1,497 ms | 58 to 19,508 ms | late answers; on Postgres also late refusals and a failed job |
| 12 a second | the product's writer stopped | 23 to 30 ms | 186 to 407 ms | none on SQLite, `lag` on Postgres |
| 36 a second | the row locked by the harness | 27 to 2,206 ms | 487 to 19,627 ms | as above |
| 36 a second | the product's writer stopped | 25 to 28 ms | 134 to 112 ms, then 35 to 102 | none |
| 36 a second | nothing, the minute's jobs alone | not tried | 41 to 131 ms, then 46 to 87 | none |

In a busier quarter of an hour the same Postgres trial at 36 a second went from 107 to 1,346 ms, with no
refusal. The whole drill at 77 a second, on Postgres, confirmed all six faults, refused nothing and
agreed with the witness on every decision, but was late in most of its minutes, with a fault or without. So this Mac
shows that the fault no longer fails a soak by itself. Whether a machine set aside holds the score at 60% of its
capacity, with four jobs starting in the same minute, only the drill there will show, in its first quarter
of an hour.

**What stays true of the product.** A transaction that is not Mendari's own, such as a person's at a
database prompt, that keeps that row locked makes every organization's decisions wait, up to five
seconds each. The soak no longer tries it.

## What this run does not cover

The plan also asks for five alternated pairs of a candidate and its control, relative budgets on their
medians, a history of 4,096 streams, and the costs of changes not yet built (managed keys, ownership
policies). None is in the profile. This run answers row 14's question, absolute ceilings at two sizes.
