# E3 measurement of B's slow responses

The [load driver](../../../tests/support/load_job.py) can measure the shipping
configuration after the failed admission replays. This trial changes no admission
rule. Isolation stays open in the engineering standard.

## On a quiet machine

Use only the disposable Mendari Postgres and transaction-mode PgBouncer from
[CLAUDE.md](../../../CLAUDE.md). Verify both port owners with `docker ps` first.
Set `MENDARI_TEST_DATABASE_URL` and `MENDARI_TEST_POOLER_URL` to those containers.
Run from the repository root without coverage. Each command creates and drops
its own database and uses the synthetic metered service. Keep failed runs too.

```sh
out=$(mktemp -d)
echo "$out"
uv run --frozen python -m tests.support.load_job --part orgs --diagnostics \
  --shape install --seconds 60 --baseline tests/baselines/bench_chain.json --json "$out/direct.json"
uv run --frozen python -m tests.support.load_job --part orgs --diagnostics --pooler \
  --shape install --seconds 60 --baseline tests/baselines/bench_chain.json --json "$out/pooled.json"
```

Repeat each comparison five times, alternating order and naming each file separately.
Keep the same baseline, target, shape and factor within a comparison. Each target has
its own capacity C. A and strangers get 2C × 16/28, B gets C/10, overload gets 2C,
including when varying the actual slots. Keep host load, commit, limits and
connection budgets with each result. Compare one uninstrumented control to estimate
observer cost. Omit `--diagnostics` to restore the ordinary job and verdict.

For two workers use `--shape two` (1 ms) or `--shape two-5ms` (5 ms).
`--diagnostics` alone preserves the existing free caller's server. With an explicit
regime, each client routes consecutive keyed/unkeyed pairs by offer order.

| Regime | Traffic on workers 0 and 1 |
|---|---|
| `--diagnostics balanced` | Both streams alternate pairs, 1:1. |
| `--diagnostics skewed` | A and strangers split 3:1, B splits 1:3. |
| `--diagnostics segregated` | A and strangers use 0, B uses 1. Requires `--part orgs` alone. |

Use `--part overload` separately for probe and connection checks. At 5 ms repeat
with `--setting MENDARI_MAX_DECISIONS=12` as a separate control. Overload has no B.

## Read the result

Inspect `parts.orgs.diagnostics`. The opt-in verdict adds failures to the ordinary
job. In each measured interval, at least 95% of the fixed rate must be due and
sent there within 50 ms, with nonempty traffic and p99 lag ≤ 50 ms. Use the
higher p99 of offers due and requests sent, so late sends across either boundary
stay visible. Repeat an invalid harness run under a fresh name.
The 3 s warm-up, writer startup gap and drain receive no interval of their own.

- `phases` groups actual sends in half-open intervals. `first` and
  `longest_refusal_run` use send order and HTTP 503s. Status, key and worker
  counts distinguish guard passes from distinct recorded 200s. A needs progress
  in both shared phases. In `stopped`, at least one such response must also finish
  before the interval ends, after the OS confirms the writer stopped.
- `isolation` requires every B response to succeed. B's beside p99 and first
  response must each be ≤ **1.20 × B's alone p99**. Every non-200 scores infinity
  (JSON null for a nonfinite or missing percentile). Only stopped B gets
  beside p99 + max(20% of beside p99, 250 ms).
- Compare B alone, with strangers, beside A and stopped. Check `by_worker`,
  `tail_by_worker` and `tail_keyed` for concentration. A shift that persists
  under segregation warrants checking shared resources. Read `refusals` by guard
  stage and cause before interpreting success times.

The [fixture](../../../tests/support/load_observer.py) returns fixed counters on
the local decision response. Reports retain aggregates without credentials, ids
or bodies. `timing.tail_mean_ms` partitions the **same** successful responses at
or above their end-to-end p99 (401 for strangers). Only these disjoint means
can be added. Never sum marginal percentiles or the overlapping
`inclusive_p99_ms`. Invalid nesting, missing samples and impossible times fail.

Thread time covers dispatch to worker entry. Auth excludes nested database work.
Each local pool checkout excludes its validation round trip (`check`). Transaction
time excludes checkout, check and the engine's chain wait and hold. Chain times
use server stamps where available and can include a round trip otherwise.
`server_other` includes provider and application work. `outside` includes time
before ASGI entry and after response start through the full client read.
These are wall times. They cannot identify a blocking tenant, separate scheduler
delay from queueing, or isolate PgBouncer's backend wait from SQL and network
time. Use the existing pooler samples as corroboration only.

## Initial instrumented runs on 2026-12-12

All ten instrumented trials missed the 1.20× limit. Leave the defaults
unchanged. In eight of those ten trials the largest component of B's slow
successful responses was the wait for a counters connection. The server's
audit chain wait was a smaller component. This identifies an experiment,
without establishing what caused the wait.

The [twelve reports](results/latency-2026-12-12.jsonl) include every run at
`31a5b0a9`, including refusals, missed sends and periods of unusually high
machine load. The paths were removed. Each trial used an Apple M2 Pro,
the normal single-process installation settings, Postgres 16.16 with
durable commits and the existing offer rates. Trials alternated direct
and transaction-pooled paths. Each ran four 15-second intervals. The
two controls omit diagnostics and use the ordinary job's scoring.

Load is the host average at start and finish. Times are milliseconds.
The first two percentiles describe B alone and with A. A failed percentile
represents a nonfinite score. Failures of individual B requests in the
shared interval are counted under B refused. A/s is successful A calls
per second there. Counters, readers and chain give mean wait in the
same successful B tail. Flags count all checks that failed in the run.

| Trial | Load | Alone p99 | Beside p99 | B refused | B first | A/s | Counters | Readers | Chain | Flags |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| control-direct | 25.9 / 29.1 | 338.1 | 581.4 | 0 | — | 52.1 | — | — | — | 1 |
| control-pooled | 29.1 / 14.7 | 33.2 | 397.1 | 0 | — | 102.4 | — | — | — | 0 |
| install-direct-1 | 7.4 / 9.9 | 50.5 | 440.8 | 0 | 90.5 | 91.9 | 204.5 | 63.4 | 4.5 | 2 |
| install-direct-2 | 19.1 / 31.8 | 260.1 | 568.9 | 0 | 220.7 | 62.3 | 84.6 | 291.7 | 10.7 | 2 |
| install-direct-3 | 31.8 / 23.7 | 93.8 | 552.0 | 0 | 330.8 | 62.5 | 258.5 | 87.8 | 2.6 | 2 |
| install-direct-4 | 11.0 / 15.8 | 43.6 | 805.0 | 2 | 181.1 | 87.2 | 358.2 | 163.4 | 5.2 | 6 |
| install-direct-5 | 15.8 / 31.1 | 300.9 | failed | 6 | 163.7 | 47.5 | 328.8 | 174.0 | 5.9 | 7 |
| install-pooled-1 | 8.5 / 52.6 | 2527.0 | failed | 527 | 11743.2 | 1.9 | 0.1 | 3598.0 | 0.4 | 14 |
| install-pooled-2 | 52.6 / 19.1 | 65.3 | 307.8 | 0 | 22.0 | 109.3 | 117.9 | 24.3 | 2.0 | 1 |
| install-pooled-3 | 23.7 / 13.7 | 46.1 | 213.6 | 0 | 21.3 | 119.5 | 109.7 | 6.0 | 3.0 | 1 |
| install-pooled-4 | 13.7 / 11.0 | 56.3 | 230.0 | 0 | 17.6 | 114.7 | 101.9 | 23.4 | 2.5 | 1 |
| install-pooled-5 | 31.1 / 25.9 | 109.0 | 676.4 | 0 | 59.5 | 51.7 | 418.9 | 62.2 | 2.0 | 5 |

The uninstrumented pooled control passed its ordinary score while still
missing isolation. In pooled trials 2, 3 and 4 the only failed check was
B's shared p99. Every run verified the chain and counted zero unrecorded
decisions. These are development observations on a shared machine. The
failure of pooled trial 1 coincided with a host load increase from 8.5 to
52.6. A change in load also limits comparisons with the controls.

Repeat on an idle host. Pair the current two counters connections with
four, then compare a smaller per-organization share under the same offers.
Keep total connection demand, A's successful throughput and every B
refusal visible. Raising one pool's limit may simply move contention to
another pool. Separately compare worker assignments at fixed settings.

### Queue controls on 2026-12-12

The [ten follow-up trials](results/queue-control-2026-12-12.jsonl) used
`ad18ab25`, one service worker and the same four phases. Every row has
diagnostics enabled. Direct and pooled controls used the installation
defaults. The counters4 runs changed only `MENDARI_DB_COUNTERS` to four,
adding two connections per writable store and worker. The share8 runs
changed only `MENDARI_MAX_DECISIONS_PER_ORG` to eight. All ten verified
their chains and counted zero unrecorded decisions.

| Trial | Load | Alone p99 | Beside p99 | B refused | B first | A/s | Counters | Readers | Chain | Flags |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| control-direct-1 | 4.9 / 6.6 | 48.0 | 196.0 | 0 | 124.8 | 122.3 | 89.1 | 19.9 | 1.1 | 2 |
| control-direct-2 | 7.1 / 5.4 | 46.3 | 231.7 | 0 | 91.4 | 118.9 | 67.7 | 41.9 | 1.0 | 8 |
| control-pooled-1 | 8.3 / 6.8 | 49.8 | 228.5 | 0 | 17.5 | 118.7 | 117.7 | 10.7 | 0.7 | 1 |
| control-pooled-2 | 6.8 / 6.8 | 47.9 | 221.5 | 0 | 34.1 | 118.6 | 79.0 | 36.6 | 0.6 | 1 |
| direct-counters4-1 | 6.6 / 6.5 | 47.4 | 228.1 | 0 | 133.1 | 116.2 | 0.0 | 124.7 | 0.3 | 2 |
| direct-counters4-2 | 7.3 / 7.1 | 51.0 | 248.8 | 0 | 123.6 | 113.5 | 0.0 | 118.1 | 0.6 | 2 |
| direct-share8-1 | 5.4 / 5.5 | 40.7 | 105.8 | 0 | 59.1 | 121.8 | 9.6 | 4.3 | 1.7 | 2 |
| pooled-counters4-1 | 6.5 / 8.3 | 51.7 | 210.2 | 0 | 31.8 | 114.2 | 0.0 | 113.0 | 1.8 | 1 |
| pooled-counters4-2 | 6.8 / 7.3 | 68.6 | 213.0 | 0 | 22.2 | 116.3 | 0.0 | 110.3 | 1.2 | 1 |
| pooled-share8-1 | 5.5 / 6.3 | 40.5 | 107.6 | 0 | 19.8 | 120.9 | 12.2 | 7.3 | 2.5 | 1 |

Every shared interval missed the 1.20× threshold despite zero B refusals
in that interval. In the second direct control, eight B refusals and late
requests in the stopped-writer interval also invalidated its overall score.
Changing the counter pool alone moved the measured wait to readers. With
eight slots per organization, B's shared p99 fell to 105.8 and 107.6 ms
while A completed at least 120 requests per second. Each result is still
over 2.5 times B's solo p99. The first direct request also missed its target.

Keep the defaults and the original acceptance threshold. A single pair
with the smaller share cannot establish solo throughput, worker routing
effects or performance under a different offered load. Next compare
smaller shares and simultaneous reader and counter changes, then vary
routing across two workers. Keep the stopped-writer failures visible.

### Smaller shares and wider pools

The [next eight trials](results/share-and-pools-2026-12-12.jsonl) used
`58801886` with the same machine, diagnostics and four 15-second phases.
A offered 223.5 requests per second directly and 224.1 through PgBouncer.
B offered 19.6 on both paths. The pool experiment set `MENDARI_DB_COUNTERS=4`
and `MENDARI_DB_POOL=8` together, adding six connections per writable store
and process. The share experiments changed only `MENDARI_MAX_DECISIONS_PER_ORG`.

| Trial | Load | Alone p99 | Beside p99 | B refused | B first | A/s | Counters | Readers | Chain | Flags |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| direct-counters4-readers8-1 | 8.4 / 8.0 | 25.4 | 248.3 | 0 | 101.3 | 108.1 | 1.5 | 2.7 | 4.7 | 2 |
| direct-default-1 | 8.2 / 7.7 | 36.7 | 250.1 | 0 | 110.5 | 110.2 | 140.4 | 19.5 | 3.1 | 2 |
| direct-share2-1 | 8.0 / 6.3 | 24.6 | 36.4 | 0 | 23.4 | 106.1 | 0.0 | 0.0 | 0.2 | 1 |
| direct-share4-1 | 7.7 / 8.9 | 24.9 | 74.0 | 0 | 34.3 | 122.5 | 0.5 | 0.0 | 0.7 | 2 |
| pooled-counters4-readers8-1 | 9.2 / 8.4 | 35.0 | 196.1 | 0 | 55.0 | 109.4 | 0.0 | 0.0 | 3.2 | 2 |
| pooled-default-1 | 10.1 / 9.2 | 32.7 | 250.3 | 0 | 23.7 | 108.1 | 137.0 | 19.1 | 2.9 | 1 |
| pooled-share2-1 | 6.3 / 5.8 | 28.6 | 44.9 | 0 | 24.5 | 97.7 | 0.0 | 0.0 | 1.0 | 1 |
| pooled-share4-1 | 8.9 / 10.1 | 32.8 | 98.5 | 0 | 23.5 | 110.5 | 0.0 | 0.4 | 1.3 | 1 |

All eight histories verified and all decisions were recorded. All eight
missed the 1.20× threshold. There were no stopped-writer failures in
this set. With two slots per organization, B's p99 ratio was 1.48×
directly and 1.57× through PgBouncer. A completed 106.1 and 97.7 per
second. With both pools enlarged, counter and reader waits each averaged
under 3 ms in B's tail. Writer pool waits averaged 23.0 and 52.5 ms there.
The added connections did not establish isolation. The results do not
justify changing the defaults or the acceptance threshold.

## Late refusals in the first second (2026-12-16)

The question is why the ordinary overload run, on some CI runners, answers refusals later than
100 ms, and nearly always in its first second. The earlier findings are in
[the E3 plan](../e3-completion.md). This section adds the reading of eight CI reports, the
paired trial of the job's own observer, and the code path a new connection takes. The figures
are in [one record](results/session-overload-2026-12-16.json). No product default changes.

### What the observer was costing

The ordinary run used to read every statement its servers sent (its shape, its parameters, its
rows) and reported none of it. It now times sessions, lock holds and connections only. The
traffic, the 100 ms limit and every judgment are the same.

| What the run no longer reads | Where it is enforced |
|---|---|
| Statements, parameter bytes, parameters and rows of a session under the lock | `tests/lock_ratchet.py`, in CI's `test (3.12)` and `coverage-run` |
| Shapes of those statements | Kept by the same ratchet, compared and never held |
| Parameters and rows of sessions outside the lock | Nowhere, before or now. A request's round trips and sessions are held by `tests/test_round_trips.py` |

The ratchet was checked on a decision made through the route: with its baseline for
`_Decisions.record` lowered in a copy, one figure at a time, the run failed on the parameters, on
the rows and on the bytes, each time naming that site and the test.

Five pairs, 60 s each, order alternating, in a Linux container under a 0.75 CPU quota:

| Observer | Runs that passed | Late refusals by run | Decisions/s by run |
|---|---:|---|---|
| Full | 3 of 5 | 10, 0, 17, 0, 53 | 78.4, 78.8, 78.2, 76.2, 77.2 |
| Sessions only | 4 of 5 | 22, 0, 1, 0, 2 | 79.6, 81.8, 82.5, 84.1, 81.9 |

Throughput was higher without the analysis in each of the five pairs. The totals of late
refusals (80 and 25) do not show that it cures them: they come in bursts, one stall each, and
two bursts (47 and 22) make most of both totals. CI has not yet run the new observer.

**The lock's share gives no size for this cost.** Its median fell from 0.728 to 0.659 in these
pairs, but the two observers did not measure the same interval. A session that sends its reads in
one pipeline with the lock was timed by the sessions-only observer from that pipeline's answer.
The full one did not time pipelines: such a hold began before the wait for the lock, counted the
wait as held and overlapped the hold it waited for. In this part those are the hold probe's two
sessions, up to four times a second each. A decision's own record opens with one statement, and
both observers timed it alike. With another writer holding the lock for 0.4 s, the full observer
reported a probe's hold as 0.409 s with no wait, and the other as 0.003 s after a wait of 0.405 s;
the server's own stamps said 0.402 s of waiting in both. How much of the fall is the definition
and how much is less work under the lock was not measured.

Both observers now use one definition, in both parts of the job: a hold leaves out the wait for
the lock and keeps the reads a pipeline ran under it, which the sessions-only runs above left out.
So no `lock_share` in this section, CI's 0.69 to 0.80 included, is to be compared with a later
report's, which says `lock_waits_apart`. The limit on the longest hold in `orgs` while a writer
is stopped stays 1 s. It now judges a hold alone, where a wait could have failed a run; that
part's load is decisions, so its earlier figures should hardly differ. The trials' own servers
already left the wait out, and their later holds will include those reads. No load run was made
with this definition.

A later trial under a tighter quota was not finished, and its reports were not kept. Its log has
seven runs of four variants, each of which missed at least once while the machine slowed from
51 to 36 decisions a second. It supports no comparison.

### What CI's reports show

| Report | Decisions/s | Late | Refusal p50 (ms) | Worst loop tick (ms late) | Loop late in second 0 (ms) | Median second (ms) | Later seconds worse than second 0 |
|---|---:|---:|---:|---:|---:|---:|---:|
| pr509-7f2739cd | 104.4 | 0 | 4.9 | 33.6 | 0 | 0 | 20 |
| pr510-312319b9 | 86.7 | 0 | 8.6 | 47.7 | 137 | 68 | 16 |
| pr510-e5153f2c | 84.9 | 0 | 5.4 | 35.4 | 114 | 0 | 1 |
| pr510-c26e8aea | 79.1 | 0 | 8.2 | 58.6 | 424 | 74 | 0 |
| pr511-6cc19525 | 64.6 | 38 | 37.4 | 90.2 | 684 | 746 | 44 |
| pr511-repeat-6cc19525 | 55.8 | 103 | 24.7 | 96.1 | 731 | 488 | 4 |
| pr511-d97b6f59 | 85.3 | 0 | 6.1 | 36.7 | 262 | 21 | 0 |
| pr511-32a8782f | 61.7 | 36 | 25.3 | 90.9 | 708 | 583 | 10 |

1. **The three failures are the three slowest runs, slow for all of their 60 seconds.** All
   three are of #511, but its fourth run passed at 85.3 a second, and `d97b6f59` (no late
   refusal) and `32a8782f` (36) differ only in the coverage job's time limits and their test. So
   the same served code passes and fails. Whether #511 also makes a slow run likelier, four runs
   cannot say. No report names the runner's processor.
2. **The first second is not the loop's worst.** In the failed runs 44, 4 and 10 later seconds
   had a later loop, with single ticks up to 94 ms late, and no refusal in them was late. A slow
   loop alone does not produce the misses.
3. **No one stall explains the latest refusals.** No tick woke more than 96.1 ms late (106 ms
   after the one before). The five latest refusals of each failed run took 128 to 148 ms, 126 ms
   or more of it before the application saw them. Each waited through more than one late tick.
4. **Not the harness falling behind, nor the collector.** In those runs no client or driver tick
   was late, offers left at most 0.7 ms late at p99, and no collector pause overlapped the five
   latest.

### What a new connection waits for

A request on an open connection reaches the application in 2 turns of the server's loop: one
reads the bytes and makes the request's task, the next runs it. On a new connection it takes 5:
accept; the task that makes uvicorn's protocol object and its transport; `connection_made` and
the start of reading; the read; the request's task. Counted on loopback, on an idle server with
Python 3.12 and the locked uvicorn 0.54 (asyncio, h11), 20 connections of each, the same count
every time. Under load each turn also runs whatever else is ready and waits for the
interpreter's lock, so the same lateness a turn costs a new connection more.

The slot refusal comes after all of it. For an API key already seen it is made on the loop
(`pre_thread_refusal`) with no thread and no database, and the latest refusals spent 0.3 to
7.9 ms inside the application in CI's failed runs. The time goes before any code of Mendari's
runs, so the shed itself is not what is slow.

### Why "new connection" and "first second" are one fact here

Earlier notes read "every late refusal was on a new connection" as evidence about connections.
The driver makes it true by construction. Three client processes hold 96 callers each, and idle
callers take offers in turn. The 3 s warm-up, at a quarter of capacity, uses about 34 callers of
each 96. When the overload starts, the next 62 of each process have never sent. Run against a
stub server, the driver's own callers opened a connection for every offer of the first 0.68 s
and reused one for the first time at 0.69 s. In CI's failed runs the five latest refusals of
each were sent between 0.20 and 0.69 s.

So in that window there is no refusal on an open connection to compare with, and these also
happen only there: the rate goes from 34 to 268 a second, the slots fill for the first time, and
the thread and connection pools grow to their working size.

**Shown.** The misses need a slow run. They wait before the application, through several loop
turns. A new connection needs more turns than an open one. An equally slow loop later in the
same run, when connections are open and the load is steady, produced none.

**Not shown.** That opening a connection is the cause, and not the start of the overload. Why
some runners are slow, and what holds the loop in each turn (the ticks' CPU and run-queue times
say part of it, the interpreter's lock is the likely rest, and nothing measures it). That the
lighter observer, a shorter switch interval, a warmed thread pool or another HTTP parser would
hold the 100 ms on a slow runner. The local quota runs do not reproduce CI's case: 86 of their
105 late refusals came after the first second, all on connections already open.

### The trial

It separates the two in one run. At 30 s into the same overload the whole schedule, at the same
rate, passes to a second set of callers that have never connected. The slots are full, the pools
are grown and the rate does not change: only the connections are new. It is an opt-in mode of
the load driver (`--move-callers`, `tests/support/late_refusal.py`), reported and never judged.
The ordinary job's traffic, limits and judgments are the same. The rule below was committed
(`423dbc99`) before any CI run, and names itself `mendari-late-refusal/2` in each report. A change
to it takes a new name and leaves the earlier runs out. `/1` (`903b56c2`) was replaced after a
review of its code and no CI run: its stopping rule was written and not enforced, and a vote could
rest on a quicker or slower moment.

**It has been run to its end: forty runs, undecided** ([below](#what-the-forty-runs-said)). Before
them, one run on a busy Mac showed only that the mode does what it says: 186 of the 188 requests of the first window and all 188 at 30 s
opened their connection. That is the most there can be: the warm-up has used 34 of each process's
96 callers, so 62 are left for the first window's 62 or 63 offers. It was not slow, so the rule
does not read it.

#### What is compared

| Window | From the start of the overload | What it is |
|---|---|---|
| `start` | 0 to 0.7 s | New connections, the slots filling and the pools growing |
| `steady` | 0.7 to 30 s | Open connections, the load steady |
| `moved` | 30 to 30.7 s | New connections, the load steady |
| `after` | 30.7 to 60 s | Shown, never read |

A request belongs to the window it was sent in. Only refusals (503 with `Retry-After`) on a
connection they opened are compared, as a share of such refusals in the window: some of the
start's offers find a free slot, so it has fewer. Late is over 100 ms, as in the job.

A late refusal **counts** if the server's event loop was late for at least half of its time and
its client was not stalled for half of it too. One a client or a garbage collection held up is
neither explanation. It is shown, and it never makes its window look less late: each window's
share is compared with the most the other's could be, all its late refusals counted. A window is
**late** when more count in it than the job lets a whole run have (one in 1,000 of the run's
refusals, about 12). The three failed runs above had 36, 38 and 103.

#### What one run shows

Only a **slow** run is read: one whose median second has 480 ms or more of loop lateness, the
level of those three. The others are listed and vote for nothing.

| A slow run with | Votes |
|---|---|
| `moved` late, its share at least half of `start`'s, the loop in `start` at least 0.8 as late as in `moved` | **connections** |
| Both late, `moved`'s share under half of `start`'s, the loop in `moved` at least 0.8 as late as in `start` | **both** |
| `start` late, `moved` with no late refusal at all, its loop at least 0.8 as late as in `start` and late for 336 ms or more of its 700 | **start** |
| Anything else: a few late at 30 s, neither late, loops that differ, `steady` late as well (over one in 1,000), the harness not doing what it says | nothing |

**The loop's lateness can explain a difference by itself.** It varies from second to second in one
run: from 249 to 784 ms in `pr511-repeat-6cc19525`. So a vote that the difference favours is
*withheld*. One it works against stands: late at 30 s on a quicker loop is still late. In the
three failed runs 57, 21 and 32 of the 59 later seconds had a loop at least 0.8 as late as second
0's, and second 30 did in each. So some slow runs will lose a vote for *start* or *both*.

A withheld vote supports nothing and still counts against the explanations it would have opposed.
Otherwise dropping the votes for the start would leave those for connections to win. And if the
start is itself what makes the loop later, the trial cannot tell that from a slower moment: its
votes are withheld and it ends undecided, with both figures in the report.

- **Connections explain it**: opening one in a full, steady server is enough. The accept path is
  then worth a product decision (what uvicorn parses with and how it accepts).
- **The start explains it**: new connections alone are not enough, and work on the accept path
  could miss it. It does not say an open connection would be late at the start. Almost no offer
  there is sent on one, and this trial does not change that.
- **Both**: connections are enough to be late, and the start makes it worse.

#### How many runs, and the slow ones

Each run is one pair of windows. Ten runs make a dispatch, all of one commit and one baseline.
Dispatch again until **five** runs were slow, or **forty** were made. When to stop rests on how
slow the runners were, which is read without the windows, and never on a vote. Then an
explanation holds with at least **three** votes and **four fifths** of all that count, and the verdict
is otherwise **undecided**. For *both*, the votes for connections count too, when neither
explanation holds alone.

No run is chosen after it is seen, and the command holds to that. It reads the dispatches in the
order they were made and stops where the rule does: one made after that is listed and not read. Each
report names its dispatch, attempt and repeat, and GitHub's own listing says how many dispatches
there were. One whose reports are not given is ten lost runs, and those at other commits are
named. Every report is listed with its vote and why. A slow run whose harness did not do what it
says, and a run that left no report, count against every conclusion. A repeat run again does not
replace its first. The command trusts the listing it is given: one edited, or cut short by
`--limit`, can still hide a dispatch.

This note first said up to ten runs. Too few of them would be slow: 3 of the 8 reports above
were, but only 4 of the last 32 CI runs had the failure. At one in eight, ten runs give three
slow ones 12% of the time and forty give them 89%. Three votes for one side come up one time in
eight if each were a coin's toss, so a verdict of three is weak evidence, and one of five (at least
four agreeing) comes up 19% of the time. Say the count of votes with the verdict.

#### What else could differ at 30 s

| Confound | Answer |
|---|---|
| The first callers' open sockets | They stay open and idle, up to 288 more than at 0 s. uvicorn closes them after 5 s idle, from about 34 s: after the window. A cost of holding them would add to `moved` and not to `start`. |
| Who takes an offer | In this mode each caller's first offer is its own, in turn. In the ordinary job one that has answered sometimes takes an offer before a caller still to connect wakes: 184, 185 and 180 of the 188 were on new connections in three earlier runs. Both windows are offered alike. |
| Ephemeral ports | At most 576 connections in all, none closed before its window ends, so no port waits to be used again. |
| The client's cost of connecting | The same processes, with as many callers a process, connect in both windows. Each late refusal says what its client was stalled for, and one stalled for half of it does not count. A stall under 20 ms is not recorded. |
| The second callers' threads | Started with the first, before the load, and idle until 30 s. None is started at 30 s. |
| Garbage collection | Each window has the server's and the clients' pauses. A refusal a collection held up does not count. |
| Keyed and unkeyed | The order of the offers is one sequence through both sets, so every other one is keyed throughout. Late ones are counted by it. |
| The admission queue at 30 s | Full, where it is empty at 0 s. That is the start, the thing compared, with the growing pools. `statuses` gives what each window admitted. |
| A slower or quicker moment | The loop's lateness in each window is reported, and a vote it could explain is withheld (above). |
| Something due every 30 s | None found in the served code. The time is fixed, so one in the runner would not show. |
| The order | The moved window is always second, in a process that has served for 30 s. That warmth is part of what "the start" means here. |

#### To read it again

Its forty reports can be read again by the command that gave the verdict, from GitHub's artifacts
while they last. Nothing makes more of them. On `main` the workflow's `late_refusal` input runs
the same experiment on the shipped server for the record ([below](#on-main)), under another
title, its windows under another key: neither trial's command takes those reports, nor the
other trial's.

```sh
gh run list --workflow load.yml --event workflow_dispatch --limit 1000 \
  --json databaseId,displayTitle,event,headSha,number,status > dispatches.json
gh run download RUN_ID --pattern 'late-refusal-*' --dir reports/RUN_ID   # for each of them
uv run python -m tests.support.late_refusal reports --dispatches dispatches.json
```

### What the forty runs said

**Undecided, and final.** Four dispatches of ten, all at `61669b84` under `mendari-late-refusal/2`
(16 December 2026), made the forty runs the rule allows. No report was lost and no slow run's
harness failed. Four runs were slow, where the rule stops early at five. They gave **one** vote,
for connections, of the three it takes. Nothing here says that opening a connection is the cause
or that the start of the overload is.

The trial is closed. No run is to be added to these forty, they are not to be read again by
another rule, and one vote is not a result. The
[compact record](results/late-refusal-2026-12-16.json) has all forty, each with the hash of its
report, its windows, its vote and why. These are the runs that were slow or had a late refusal:

| Dispatch, repeat | Processor | Decisions/s | Loop late, median second (ms) | Late at start | Late at 30 s | Late in the run | Vote | Why |
|---|---|---:|---:|---:|---:|---:|---|---|
| 49956034362, 1 | AMD EPYC 7763 | 65.2 | 91.3 | 4 of 118 | 0 of 141 | 6 | none | not slow |
| 49956034362, 2 | Xeon Platinum 8573C | 74.1 | 519.0 | 0 of 114 | 6 of 132 | 6 | none | late in neither window |
| 49956034362, 3 | Xeon Platinum 8573C | 66.7 | 756.5 | 41 of 116 | 52 of 135 | 101 | connections | late in both windows |
| 49956034362, 5 | AMD EPYC 7763 | 64.6 | 99.6 | 0 of 121 | 10 of 137 | 26 | none | not slow |
| 49956034362, 10 | AMD EPYC 7763 | 58.3 | 390.9 | 24 of 125 | 42 of 145 | 101 | none | not slow |
| 49956593721, 5 | Xeon Platinum 8573C | 71.2 | 631.1 | 18 of 117 | 11 of 133 | 54 | none | late at the start, and a few at 30 s (11) |
| 49956593721, 6 | AMD EPYC 7763 | 60.3 | 275.2 | 35 of 124 | 0 of 140 | 62 | none | not slow |
| 49957117667, 8 | AMD EPYC 7763 | 63.1 | 140.5 | 0 of 121 | 76 of 142 | 93 | none | not slow |
| 49957996070, 3 | AMD EPYC 7763 | 59.9 | 295.0 | 27 of 121 | 38 of 142 | 111 | none | not slow |
| 49957996070, 4 | AMD EPYC 9V74 | 74.0 | 426.4 | 0 of 111 | 14 of 130 | 16 | none | not slow |
| 49957996070, 5 | Xeon Platinum 8573C | 72.0 | 548.2 | 7 of 115 | 1 of 135 | 18 | none | late in neither window |
| 49957996070, 9 | AMD EPYC 9V74 | 77.8 | 87.8 | 0 of 107 | 0 of 131 | 74 | none | not slow |

The other 28 were not slow and had no late refusal.

#### Exploratory: what else is in the reports

**Nothing in this part is the trial's.** It was looked for after the reports were seen, with no
rule written before, so it can choose what to measure next and settle nothing.

- **Who missed.** 12 of the 40 runs had late refusals, 668 in all. Ten of them, a quarter of the
  runs, would have failed the ordinary job. Eight of the 12 were not slow by the rule, whose
  480 ms came from three earlier failures: it was set too high to read most of the misses.
- **Where.** 594 of 12,027 refusals on new connections were late, all in seconds 0, 30 and 31. On
  open connections it was 74 of 423,779, all in second 18 of one run, where the loop stopped once
  for 336 ms. That is another failure, and its cause is not known.
- **On which processors.** All 6 runs on an EPYC 7763 and 4 of 5 on a Xeon 8573C had late
  refusals, 2 of 15 on an EPYC 9V74 (one of them the stop in second 18), none of 14 on the others.
- **Not one long stop.** The reports keep the five latest of each window and kind. All 122 of those
  on new connections spent 90% or more of their time before the application, and every one took
  longer than the latest single tick of its whole run. They waited through several turns of the
  loop. No client was stalled during them and no collection covered half of one.
- **A late loop was not enough.** In eight of the 11 runs with late refusals on new connections, 117
  seconds other than 0, 30 and 31 had a loop at least 0.8 as late as second 30's. None of them
  had a late refusal. Nearly every refusal there was on an open connection.

#### What stays open

1. What makes these refusals late. The reports fit a loop made late by many waits for the
   interpreter's lock and a processor, with a new connection waiting through more turns of it. They
   do not record who held the lock, so this is a reading and not a finding.
2. The single 336 ms stop.
3. Requirement 5 itself. On a quarter of these runners the ordinary job would have failed. The
   100 ms limit and the job's checks stand as they are.

### The log written once a turn

The reports above record no call of the loop's, so they cannot say what it waits for. A separate
count on the real server, under the job's own load on a busy Mac, can say what a refusal does.
These are counts, not times, and from one kind of machine. They are exploratory.

- A refusal on an open connection made five calls that let another thread take the interpreter's
  lock: one read, two sends, and **two writes of the security log** (`decide.shed` and the access
  line). Of the calls that did lose it under load, the log's flush was behind only `select`:
  24% of flushes lost it.
- A turn of the loop runs everything that was ready, so each of those waits is every request's in
  that turn. A late refusal had about three to six times as many requests run during its wait as a
  quick one.

That supported one change that stands by itself, made on the branch `eng/late-refusal-trial` and
**not on `main`** (below): `mendari serve` writing the lines of one turn together
(`server/security_log.py`, `one_write_a_turn` there). Ten decisions shed in one turn are one
write, where they were twenty (`tests/test_log_turns.py`). In one pair of runs on the same Mac the
server made 12,840 writes for 30,137 lines, against 30,324 for 30,324. Its answers, the lines
and their order are the same. The cost: a process killed outright can lose its last turn's lines.

**The same count shows no benefit on new connections**, where 594 of the 668 late refusals of
the forty runs were. What was counted is how often another thread held the interpreter's lock
before a refusal was answered, each run's mean:

| Refusals on | Each line written at once | One write a turn |
|---|---|---|
| open connections | 12.0, 11.0, 12.8, 10.2, 7.4, 9.3 | 9.7, 7.7, 7.1 |
| new connections | 26, 57, 37, 71, 8.5, 6 | 35, 26, 13 |

On new connections the ranges overlap. On open ones they do too, by less. Nor were the arms
balanced: the runs with one write a turn were made beside the first three of the six others,
while the machine's speed drifted. Of the two changes counted, this was the weaker: the other
also sent a refusal's head and body together.

**It is not shown to be the cause, or a cure.** The log's two writes are part of what a refusal
waits for. The wait for a processor, the sends and a new connection's five turns stay. In the
count above the loop lost the lock less in the log and more in `select`, so some of the wait moves.

Not done, each for its own decision: one send for a refusal's head and body (it needs a change
inside uvicorn's protocol class), and a cheaper accept.

### The paired trial

Does writing the log once a turn make late refusals fewer, with no fewer decisions accepted? Two
runs of the same experiment (`--move-callers`), one after the other on **one** runner: `turn`, the
server as it ships, and `line`, the same server with each line written at once. The harness makes
`line` by undoing the change inside the server's process: the product has no setting for it, and
each server reports how it wrote. Odd repeats run `line` first, even ones `turn`.

The rule is `mendari-late-refusal-pairs/2` (`tests/support/late_refusal_pairs.py`). It and its
stopping rule were written and tested before any run on CI, and the command enforces both. (`/1`,
never run on CI, spoiled a pair for what a server failed, so it could hide harm by `turn`.)

| A pair | When | Counts |
|---|---|---|
| **telling** | The ordinary job would have failed either run for its late refusals | A vote: `fewer` if `turn`'s share of late refusals is at most half of `line`'s, `more` the other way round, else `alike` |
| quiet | It would have passed both | For accepted decisions only |
| spoiled | The harness did not do what it says (it fell behind, did not count, or a server wrote its log the wrong way), the order or the processor was not one pair's, or a run refused nothing | Against every conclusion from late refusals or accepted decisions |
| lost | Either report is missing, or the repeat was run again | The same |

What a server **failed** of the job's other checks is an outcome of its arm. It spoils nothing, and
it is counted in every pair read, a spoiled one too. The graver is **broken**: a decision answered
and not recorded, a chain that does not verify, or an answer that is neither a success nor a refusal
with `Retry-After`. The other is any other check (a probe, the connections, no decision accepted),
or no report where the other arm left one, for that run ended in an error. `turn` did **worse** in a
pair where what it failed is graver than what `line` did.

All late refusals count, on new connections or open, in any second. Nothing is asked of how slow the
runner was: the first trial's 480 ms left out most of the runs that missed.

**When it stops.** Ten pairs make a dispatch. Dispatch again, at the same commit, until **fifteen**
pairs were telling or **sixty** were made. That counts the pairs with a late run and never says
which run it was. A dispatch made after that is listed and not read. At the first trial's rate, a
quarter of runs failing, about a quarter to four tenths of pairs would be telling.

**What it says.** A count of pairs shows something when a fair coin would give as many or more at
most 2.5% of the time: 12 of 15, 15 of 20, 39 of 60.

| Verdict | Needs |
|---|---|
| **helps** | `fewer` shown among the telling pairs, and `turn` accepting over 98% of `line`'s decisions shown among all pairs and true of over half of the telling ones, and `turn` broke nothing in any pair and failed in no more pairs than `line`, and nothing of the next row |
| **hurts** | `more` shown, or `turn` accepting less than `line`, by however little, shown among all pairs, or `turn` doing worse shown among the pairs where the two arms differ (6 of 6, 12 of 15) |
| **undecided** | Anything else |

So a fall in accepted decisions a second stops it from ever helping: one seen in most pairs is
`hurts`, and one that could be over 2% leaves it undecided. The 2% is there because no number of
pairs can show that two rates are equal.

`hurts` can be reached in three ways. Each would come by chance at most 2.5% of the time if the
arms were alike, so it is the easier of the two to reach, on purpose. The verdict's line says how
many pairs each arm failed in, and each pair's row what it failed.

`helps` would say late refusals were at least halved in most telling pairs. It would not say
requirement 5 holds. The command also says how many runs of each arm the job would have failed, and
only none, over enough runs, would be that.

**Undecided, and final** (2026-12-17). Six dispatches at `2856df5b`, under
`mendari-late-refusal-pairs/2`: 49985774077, whose ten pairs were lost (every pair job but one
failed pulling Postgres, Docker Hub's pull limit), then 50106588517, 50107590205, 50108568644,
50109552475 and 50126388275. Sixty pairs were made and fifteen were telling, so it stopped there.

- Late refusals, in the fifteen telling pairs: `turn` had **fewer in 11**, more in 1, alike in 3.
  Shown needs 12 of 15, so it is one short.
- Accepted decisions: `turn` accepted over 98% of `line`'s in 36 of the 60 pairs (39 are needed),
  and in 11 of the 15 telling ones. The median pair: 0.9975.
- What else the job holds: each arm failed in 2 pairs, none of them broken; `turn` was worse in none.
- The ordinary job would have failed 14 runs of `line` and 8 of `turn` for late refusals.

So the rule says neither `helps` nor `hurts`. Writing the log once a turn leans towards fewer late
refusals, and it is not shown; it does not land on `main` on this evidence, and requirement 5 stays
open. The reports, GitHub's listing and the command's summary are kept with the qualification's
records (`late-refusal/pairs/`).

**It cannot be run from `main`.** Its `turn` arm is a server that writes its log once a turn,
which `main` does not have, and its `line` arm undid that change inside the server's process. So
on `main` the driver has no `--log-writes`, the server no `serve-log-` command, and the workflow
no job for the pairs; `late_refusal_pairs.py` stays to read the reports kept, for the record, and
reads no other. As it was run, from `eng/late-refusal-trial` (about 5 minutes; the ordinary job
ran beside it, unchanged):

```sh
gh workflow run load.yml --ref BRANCH -f late_refusal=true
```

Each repeat keeps its pair as `late-refusal-1-1` to `late-refusal-1-10` (the attempt, then the
repeat), and a last job reads that dispatch alone. All of them together give the verdict:

```sh
gh run list --workflow load.yml --event workflow_dispatch --limit 1000 \
  --json databaseId,displayTitle,event,headSha,number,status > dispatches.json
gh run download RUN_ID --pattern 'late-refusal-*' --dir reports/RUN_ID   # for each of them
uv run python -m tests.support.late_refusal_pairs reports --dispatches dispatches.json
```

One run of an arm on a Mac, from that branch, against the disposable Postgres above, said only
that the code worked:

```sh
uv run python -m tests.support.load_job --part overload --move-callers --log-writes turn \
  --baseline tests/baselines/bench_chain_ci.json --json var/late-refusal-turn.json
```

### On main

Both trials' harness is on `main` (tests/support only; no product change). Both rules are
closed: `mendari-late-refusal/2` stopped at its forty runs and `mendari-late-refusal-pairs/2` at
its sixty pairs, and each reader takes only reports under its own key and rule, read in the order
dispatched up to where it stopped. A run of `main`'s `--move-callers` keeps its windows under
`late_refusal_runs` with no rule, so neither reads it.

Five dispatch inputs of `load.yml`, each ten runs on runners of their own beside the ordinary job,
at the install's shape straight to Postgres, reported and never judged:

| Input | Title | What it runs | Read by |
|---|---|---|---|
| `late_refusal` | `load: late refusal runs` | `--move-callers` on the shipped server | no rule: for the record |
| `gil_sampling` | `load: GIL sampling` | the same with py-spy ([who holds the lock](#who-holds-the-lock)) | no rule: a diagnostic |
| `isolation_calibration` | `load: isolation calibration (mendari-isolation-aa/1)` | the orgs part with nobody beside B ([the noise floor](#the-isolation-checks-noise-floor)) | `mendari-isolation-aa/1` |
| `org_isolation` | `load: organization isolation pairs (mendari-org-isolation/1)` | ten pairs: both parts as shipped and with `MENDARI_TURNS=1` on one runner ([its note](org-isolation.md)) | `mendari-org-isolation/1` |
| `matched_cap` | `load: matched cap pairs (mendari-matched-cap/1)` | ten pairs: both parts with 32 slots and with 12 on one runner ([below](#the-matched-cap-trial-mendari-matched-cap1)) | `mendari-matched-cap/1` |

**Each new mode ran end to end once before its runs were read.** Their tests replace the servers,
the stream, py-spy and time with stand-ins, so each first ran for real, and only so:

- The A/A run, on this machine, against Mendari's own local Postgres when nothing else is running
  on it, never as a dispatch: a dispatch at any commit makes that commit the calibration's, and a
  harness failure there would be ten runs lost for good (`quiet` needs at most one).
  `MENDARI_TEST_DATABASE_URL=... uv run python -m tests.support.load_job --part orgs
  --calibrate-isolation --json /tmp/aa.json`: the report's `isolation_calibration` has a finite
  p99 in both phases, no `harness`, and A and the strangers sent nothing.
- The GIL sampling, as one dispatch of `gil_sampling` (no rule reads it, so a broken first dispatch
  costs only its minutes; py-spy needs Linux's ptrace, which the job sets, and root on a Mac):
  every window has samples and no `harness`, before its runs are read for anything.

**The first GIL dispatch** (run 50186513172, at `1bdee3fe`, 2026-12-17): ten runs, every job green,
no `harness` in any report, and yet runs 3 and 4 had no `steady` window. In each, `--nonblocking`
had torn one stack of about 2,000 lines into bytes that are no UTF-8; the strict read raised inside
the sampler's thread, the thread ended, and `join` said nothing, since it listed only what was
recorded. The criterion above caught it only by reading the windows. Now a torn line is counted
as its thread's sample (`torn` says how many), output that cannot be read is said under `harness`
as `unread`, and a sampler that stops says why and each window it left
(`tests/test_gil_samples.py`). Read again from their kept raw files, all twenty windows have samples
(run 3's `steady` 3,004 with one torn line, run 4's 2,760 with one). These ten runs are still read
for nothing: the criterion is met by the dispatch below, at the fixed commit.

**GIL sampling at `db44c30f`** (load run 50218615786, after #537): 10 of 10 runs, every window
read, no `harness` in any. `start` (2 s at 500 a second): 320 to 392 samples of 1,000, a held share
of 0.32 to 0.39. `steady` (10 s): 2,658 to 3,057 of 5,000, a held share of 0.53 to 0.61. Worker
threads held 0.66 to 0.76 of the held samples. One torn line (run 8, `steady`) was counted and
skipped; nothing `unread`; py-spy exited 0 everywhere. These agree with the windows re-read by
hand from the first dispatch's runs 3 and 4. The criterion is met.

### Who holds the lock

The forty runs fit a loop made late by many waits for the interpreter's lock with a new
connection waiting through more turns of it, and they do not record who held the lock
([what stays open](#what-stays-open), 1). `--gil-samples` records it (`tests/support/gil_samples.py`):
on the late refusal experiment's run, py-spy 0.4.1, pinned by hash in `tests/support/py_spy.txt`
and installed into an environment of its own (not in `pyproject.toml` or `uv.lock`, nothing
shipped; MIT; it reads Python 3.12 and 3.13, and the runners run 3.12), samples each server for
the thread that holds the lock (`--gil --threads --nonblocking`, 500 a second) in two windows:

| Window | From the start of the overload |
|---|---|
| `start` | launched at -1 s, for 2 s: takes in the first 0.7 s, where the late refusals were |
| `steady` | launched at 10 s, for 10 s: steady seconds, where almost none were |

py-spy samples only once it has attached to a server, on a runner whose processors the overload's
callers are just then taking, and its raw output has no times. So `start` is launched a second
early and lasts two: the first 0.7 s fall inside it as long as sampling begins within a second of
the launch. Its figures are of the whole two seconds, about a second of the warm-up (a quarter of
the rate) before the late refusals and some steady time after them. Each window records when py-spy
was launched and when it ended; sampling began between the two less the window's seconds, and a
window that may have missed its stretch (or, for `steady`, reached outside the steady seconds) says
so under `harness`.

Each window says, for each server, how many samples found a thread holding the lock against what
500 a second would take (the rest is nobody's or missed, not told apart), each thread's count, its
role (the event loop, a worker thread, a database pool's, an executor's, another), and the frames
it most often held the lock in. The raw output and the report are kept as the artifact
`gil-samples-ATTEMPT-REPEAT`, which no job and no reader takes, so these runs are never pooled with
judged ones or with any trial's. A diagnostic: nothing is concluded from it by rule. What to look
at first: whether worker threads hold the lock for a larger share of `start` than of `steady`, and
whether the loop's share falls there.

```sh
gh workflow run load.yml --ref BRANCH -f gil_sampling=true
```

### The isolation check's noise floor

The orgs part reads B's p99 beside A over B's alone, and calls it over beyond 20%
(`load_job.isolation`, under `NOT_YET_HELD`). That reading assumes two phases of B with nothing
else would come out within 20% of each other on a GitHub runner. Nothing has tested that. The A/A
run does (`--calibrate-isolation`, `tests/support/isolation_calibration.py`): the orgs part as the
job runs it, B's schedule unchanged, A and the strangers offering nothing, so both phases the check
compares are B beside nobody (one difference: the job runs orgs after overload on a warmed runner,
a calibration run runs orgs alone on a fresh one; each part starts its own world and servers, so
the difference is likely small). It judges nothing. The rule, `mendari-isolation-aa/1`, was written
and tested before any run:

- **The margin is the job's**, applied by the job's own function; the rule has none of its own,
  and no result of it widens the job's 20%.
- **A run** is `over` (the check fires beside nobody), `under`, or `spoiled`: A or the strangers
  sent anything, B's stream fell behind or lagged, a p99 is not finite, or the server failed B
  (refused it, answered neither a success nor a refusal, lost a decision, a chain that does not
  verify).
- **Twenty runs**, two dispatches of ten at one commit, read in the order made; a dispatch after
  that is not read. A lost run (no report, or its repeat run again) and a spoiled one count
  against `quiet` and for nothing else.
- **The calibration is the commit it was first dispatched at.** Dispatches at any other commit are
  never read (the reader refuses their reports), so no verdict, `undecided` included, is tried
  again by pushing a commit and dispatching twenty more. It stands unless the rule is raised to
  `/2` with a written reason; the title names the rule, so a raised rule's dispatches start
  afresh.
- **`noisy`**: the check fired in two or more. Then one run beside A failing it is not by itself
  evidence of A, and the check needs more of B's answers in each phase (longer B phases) before it
  is read. Never a wider margin.
- **`quiet`**: it fired in at most one, the lost and spoiled counted as fired. Its false alarm
  rate on these runners is then under about 22% at 95% confidence (one-sided, Clopper and Pearson;
  under 14% with none). Whether B's p99 beside A at several times B's alone is A's doing rests
  more on the ratios beside nobody (reported; the most of them above all) than on that rate.
- **`undecided`**: anything else.

Each run's ratio, beside over alone, is reported and never read. The rule is asymmetric on
purpose: `quiet`, the reading that would let a failure beside A stand as evidence, is the harder to
reach. Its verdict feeds the owner's isolation decision; it changes no check.

```sh
gh workflow run load.yml --ref BRANCH -f isolation_calibration=true   # twice, at one commit: the first's
gh run list --workflow load.yml --event workflow_dispatch --limit 1000 \
  --json databaseId,displayTitle,event,headSha,number,status > dispatches.json
gh run download RUN_ID --pattern 'isolation-aa-*' --dir reports/RUN_ID   # for each of them
uv run python -m tests.support.isolation_calibration reports --dispatches dispatches.json
```

**The verdict: `quiet`** (`mendari-isolation-aa/1`, read 2026-12-18 with `--dispatches`). The
calibration is commit `1bdee3fe`, its two dispatches 50188779289 and 50189561916, ten runs each,
read in that order. The local try before them (on this machine, never a dispatch) met every
condition above. Of the twenty, the check fired beside nobody in one (the first dispatch's fourth,
an AMD EPYC 9V45: B's p99 15.7 ms alone, 30.9 ms beside nobody, 1.96 times), with none spoiled and
none lost. The ratios' median was 1.021; the other nineteen lay between 0.94 and 1.19. Processors
varied run to run (Intel Xeon 6975P-C and 6973P-C, AMD EPYC 7763, 9V45, 9V74).

What it says, and only that: on these runners the check's false alarm rate beside nobody is under
about 22% at 95% confidence. It is not a measure of A's effect, and one run in twenty did reach
nearly twice B's p99 with nothing beside it: a single failure beside A at that size is within
what nobody produced here, and none of the twenty went past it. Twenty runs, so this is a
floor of the right order, not a fine estimate. It feeds the owner's isolation decision and changes
no check; the 20% margin stays. The reports and the reader's table are kept outside the repository
(`var/qualification/isolation-aa/`).

## The matched cap trial (`mendari-matched-cap/1`)

Statement 5 of the engineering standard says: "A cap of 12 passed all four comparisons. Repeat
under matched load and demonstrate isolation with useful throughput before changing defaults
(2026-12-12)." The four comparisons were the two-process, 5 ms overload pairs of
[the admission note](../e3-admission-fairness.md) (holds 556 to 200 ms, 917 to 272 ms, 313 to
80 ms and 248 to 102 ms, decisions a second within 2% or better), each pair two runs at different
moments on a shared Mac. The local install replays of [the E3 plan](../e3-completion.md) (12:
5 of 5 and 4 of 5 passed, 173.4 and 83.5 decisions a second, against 164.8 and 78.7) were not
paired either, and those are against the base's figures. And no run at 12 measured the orgs part, where isolation is read. The same row
keeps open the late refusals past 100 ms, the review queue's 500 ms and B slowed beyond 20%.

The question, fixed before any run: **does `MENDARI_MAX_DECISIONS=12` hold the load job's checks
at least as well as the shipped 32, under matched load, with useful throughput?** The rule is
`tests/support/matched_cap.py` (its docstring is the rule in full), its tests
`tests/test_matched_cap.py`, written and passing before any run. A verdict changes no default and
no check: `MENDARI_MAX_DECISIONS` is the owner's, and this feeds that decision.

### A pair

One job of the dispatch's matrix runs the ordinary job's two parts (`overload`, then `orgs`, as
`load` runs them: the install's shape, two CPUs for the site, straight to Postgres, 60 s, the CI
baseline) twice on its one runner: `default`, the server as it ships (32 slots, a share of 16), and
`cap12`, the same with `MENDARI_MAX_DECISIONS=12` alone. What follows from that one setting is
part of the arm: an organization's share takes the setting's default (6 of 9 shared slots), and
the provider HTTP pools are sized from the slots (`app.py`, `provider_http.size_pools`). Odd repeats run `default` first and even ones `cap12`. The runner, its
processor and its moment are common to both runs and cancel in the pair; that is what matched
means here. About eight minutes a pair.

The offers are the job's in both arms and do not follow the slots: twice the bench's capacity in
`overload`, and in `orgs` B at a tenth of it, A and the strangers at twice the shipped share (16 of
28), as `load_job.orgs` already freezes them. Each server says what it runs at once
(`load_server._limits`, from its own settings: 40 threads, 32 and 16, or 12 and 6), and a run whose
servers said anything else is the harness's failure.

### What is compared

Each of four comparisons is read in each arm with the job's own function and margin; the trial
has none of its own:

| Comparison | Read by | Holds |
|---|---|---|
| `overload` | `judge_overload`, less the harness's lines | every answer a success or a refusal with `Retry-After` within 100 ms (one in 1,000 up to 250 ms), liveness, the review queue and a hold under 500 ms at p99, nothing unrecorded, the chain, the connections |
| `orgs` | `judge_orgs`, less the harness's lines and isolation | B never refused, the stopped writer's allowance and its 1 s hold, the strangers' answers, the connections |
| `isolation` | `isolation` (still under `NOT_YET_HELD`) | B's p99 beside A at most 20% over its p99 alone |
| `answered` | `misanswered_summary`'s `unanswered`, in both parts (the strangers' too) | no request went without an answer (status 0: a reset, the client's 60 s timeout). Such a request also fails `overload` or `orgs`, which count it wrong; this says it apart, so a 12 that left requests unanswered beside a 32 that left none failed a comparison 32 held, whatever else 32 failed |

**Useful throughput**, as numbers fixed now, against what the `default` arm of the same pair
accepted. That arm is the runner's capacity measured under the same load at the same moment; the
bench's capacity (134.1 a second on CI's runners) only sets the offers, and both arms' figures are
reported against it.

- The overload: `cap12` accepts at least **95%** of the decisions `default` did. This is one
  organization alone at twice the capacity, and 95% is the floor the admission note already
  proposed for a lone organization. The earlier pairs at 12 moved by -1.7% to +27%.
- A beside B: `cap12`'s A accepts at least **80%** of what `default`'s did. The admission note
  proposed 50% for a mixed phase. In the runs of 2026-12-12 made beside a control at about the same
  load, A with a share of 2, 4 or 8 of 28 kept 90% or more of the shipped share's rate; the one run
  at four on a busier machine kept 84% of an earlier control's. A loss of half would not be the cost
  of a smaller share, so 80% is the stricter floor the evidence supports. Both are counted exactly
  (no division, no rounding).

**Isolation and the A/A noise floor.** `mendari-isolation-aa/1` read **quiet** at `1bdee3fe`
(dispatches 50188779289 and 50189561916; the check fired beside nobody in 1 of 20 runs, the
ratios' median 1.021, the worst 1.96 times; recorded in [its section](#the-isolation-checks-noise-floor), on main since #537). That is
what lets one arm's failure of the check be read as A's doing, with a false alarm rate under about
22% (the one-sided 95% bound for 1 of 20; at the trial's own 2.5% level the bound is 25%). The 20% margin stays as the job has it. The 1.96 is context only: a single pair's ratio is
shown beside it in the table, and no reading widens the margin to it. About one or two of thirty
`cap12` runs could fail isolation with no effect of A at all, so the trial does not ask that every
pair hold it.

### What one pair reads as

| Outcome | When |
|---|---|
| **worse** | `cap12` missed either floor, or failed a comparison `default` held, whatever it gained: a default may not trade one held check for another |
| **better** | both floors met, every comparison `default` held held, and one more |
| **alike** | both floors met, the same comparisons held |
| *behind*, *ahead*, *both* (beside the outcome) | read only by the test of `not shown`, each way alike. An arm is behind the other where it accepted under a floor of the other's or failed a comparison the other held. *behind*: 12 alone was (a **worse** pair, or a `cap12` run that ended in an error). *ahead*: 32 alone was (every **better** pair, an **alike** one where 32 fell under a floor of 12's, or a `default` run that ended in an error). *both*: each was behind the other (12 failed one comparison and 32 another, or each fell under a different floor of the other's, or one of each): a **worse** pair, which reads the same with its arms swapped, so it weighs neither way |
| **spoiled** | the harness did not do what it says in either arm (a stream fell behind or lagged, in the overload, A, or B in any of its four phases; a server timed no session; a server ran with other slots than its arm's; the overload refused nothing), or the pair ran in the other order (or its two runs started at one instant), on two processors, or with phases of two lengths |
| **lost** | a report missing, or the repeat run again (never read). A `cap12` run with no report beside a `default` report ended in an error, and is *behind* for 12 in the test of `not shown`; a `default` run that ended so is *ahead* for 12 there, and never counts for 12 in `shown` |

What a server **broke** (a decision answered and not recorded, a chain that does not verify, an
answer neither a success nor a refusal with `Retry-After`, or not a stranger's 401) is counted in
every pair with a report of `cap12`, spoiled ones too; where `default` left none, 12's break counts
as it is. A request no answer came to (a reset, the client's 60 s timeout: status 0, counted as
`unanswered`) is no wrong answer, since the runner may have made it. It breaks nothing; it fails
`overload` or `orgs` and `answered`, read in both arms alike, and the table shows each arm's count.

### The verdict and when it stops

**Thirty pairs**: three dispatches of ten, at the commit the trial was first dispatched at, read in
the order made. Nothing seen in a pair ends it sooner or later. A fourth dispatch is listed and not
read, and one at another commit never is (the reader refuses its reports): no verdict, `undecided`
included, is tried again by pushing a commit. Nor is the reader changed after the pairs are seen:
each run records the hash of the code that reads it (`READER`: `matched_cap.py`,
`late_refusal_pairs.py`, `isolation_calibration.py`, `late_refusal.py`), and the reader refuses a
report made with other code, so the verdict is read at the trial's commit. Nothing the reader takes
from outside those files decides a reading: which arm is 12 (`ARMS`) is written in `matched_cap.py`,
not taken from `load_job.py`, which runs the other jobs and is not hashed (a test holds the two
equal). What the reader cannot
see is GitHub's listing changed under it: a dispatch deleted, or more than the listing's 1,000 runs.
Neither is done, and a trial dropped after a bad start, or raised to `/2` without a reason written
before its first dispatch, is reported as such, not replaced. The rule changes only by raising it to `/2` with a
written reason; the title names the rule, so a raised rule's dispatches start afresh.

A count **shows** something when a fair coin gives as many or more at most 2.5% of the time (the
exact binomial of `late_refusal_pairs.shown`): 6 of 6, 9 of 10, 12 of 15, 21 of 30.

| Verdict | Needs |
|---|---|
| **not shown** | `cap12` broke something in a pair where `default` did not, or *behind* shown among the pairs that go one way alone, *behind* and *ahead*: the pairs go against 12 |
| **shown** | not that, and `better` shown among every pair that is not `alike`, a spoiled or lost pair counted as not better. Every `alike` pair met both floors, and a pair under one is `worse`, so this is 12 doing better with useful throughput |
| **undecided** | anything else |

The rule is asymmetric on purpose: harm is reached on fewer pairs (spoiled and lost ones do not
dilute it, nor `alike` ones), with any one break, and a pair that trades one held check for another
is **worse**, never **better**. Its coin is a fair one's, though. A floor makes a pair **worse** for
12 alone, and were the arms alike, noise in what they accepted (A's count beside B has moved by
about a tenth between runs, near the 80% floor) and in the checks (the ordinary job failed 14 of 60
`line` runs for late refusals; isolation fired in 1 of 20 runs beside nobody) would make pairs
**worse** far more often than a sign test at 2.5% allows. So the test of `not shown` weighs the
pairs where 12 alone was behind (*behind*) against those where 32 alone was (*ahead*), and leaves
out those where each was behind the other (*both*): such a pair reads the same with its arms
swapped. Were the arms alike, and running first or second the same, each pair that goes one way
alone would go either way with even chance, so the count is a fair coin's over those pairs and
`not shown` comes at most 2.5% of the time, whatever the noise, but for breaks. A break by 12
alone decides with no coin: where each run breaks with chance b, that adds about 30·b(1−b) (none
of the late refusal trials' runs broke). A test holds this pair by pair
(`test_swapping_the_arms_swaps_behind_and_ahead_in_every_pair`): over every pair of two runs made
from the job's report shapes (each comparison held or failed, a request unanswered or not, what
each accepted at, above or under each floor of the other's, broken or not, the harness failed, no
report), in both orders, the same two runs with the arms swapped read *behind* for *ahead*, *both*
for *both*, spoiled and lost alike; **better** always mirrors to **worse**, and **worse** back to
**better** only where 12 failed a comparison 32 held, a floor alone mirroring to an **alike** pair
where 32 was under 12's (the one-sidedness of `shown`, which so is no likelier than a coin with
the arms alike); and a break counts in exactly one of a pair and its mirror where exactly one run
broke, in neither where none did. It found one thing read apart: two runs that started at one
instant were read in the order of `ARMS`, so a pair was spoiled at one parity and not at the
other. Such a tie is spoiled now at both (it weighed neither way, so no rate moves). With fifteen
pairs of each order, a run made second being behind more often than one made first does not move
`not shown` either (first 5% and second 20%: 0.65%; first 0% and second 40%: 0.22%; alike at 10%:
0.64%). (Before the second recheck, a pair that went both ways
counted against 12 alone, and at those noise levels `not shown` came 5% to 16% of the time with
no difference between the arms.) `shown` reads as before, and a floor of 32's never makes 12
better. A hang that runs into the job's 30 minutes is weighed alike too: in an odd repeat a hung
`cap12` leaves `default`'s report (*behind*), in an even one a hung `default` leaves `cap12`'s
(*ahead*), and the other two cases lose both reports. For orientation, by the exact sums: with no
difference between the arms, a tenth of pairs going each way by chance, none going both ways and
nothing broken, each verdict comes about 0.6% of the time; if 12 does better in three pairs of ten
and worse in one of twenty, `shown` comes 57% of the time, and at half and one of twenty, 95%.

`shown` would say 12 held the job's checks better in most pairs that differ. It would not say
isolation holds, nor that requirement 5 does: the reader says how many runs of each arm held
isolation, and how many late refusals and unanswered requests each had, and only a 12 that held everything, over enough
pairs, would be that. The owner decides the default either way.

### How it is first tried

Never as a first dispatch: a dispatch at a commit makes that commit the trial's for good, and a
harness failure there would be ten pairs lost. First one pair on this machine, against Mendari's
own local Postgres (`docker ps` first), when nothing else is running on it, and only to see that
the code works (the reader refuses these reports: they were made outside a dispatch):

```sh
MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test \
  uv run python -m tests.support.load_job --part overload --part orgs --matched-cap default \
  --json var/matched-cap-default.json
MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test \
  uv run python -m tests.support.load_job --part overload --part orgs --matched-cap cap12 \
  --json var/matched-cap-cap12.json
```

Each report's `matched_cap` must have no `harness` and no `broken` and a `reader` hash, each part's
`limits` (`parts.overload.limits`, `parts.orgs.limits`) 32 and 16 or 12 and 6, finite B p99s, a nonzero `accepted` and `a_beside`, and both parts `unjudged`
with an exit status of 0. Tried on 2026-12-18 with other work running on the machine:
both arms ran to the end and left whole reports, nothing broken, and the reader refused them as no
pair of the trial. The `default` report did name a `harness` failure, the load sent 59.5 ms late at
p99 against 50 allowed, which is the busy machine's, so this condition was not met here. The
dispatches were made all the same; none of their sixty reports names one.

Then, at one commit, three times (the ordinary job runs beside it, unchanged):

```sh
gh workflow run load.yml --ref BRANCH -f matched_cap=true
```

Each repeat keeps its pair as `matched-cap-ATTEMPT-REPEAT` (`default.json`, `cap12.json`), a
pattern no other job's artifact begins with, and a last job reads that dispatch alone. All three
together give the verdict:

```sh
gh run list --workflow load.yml --event workflow_dispatch --limit 1000 \
  --json databaseId,displayTitle,event,headSha,number,status > dispatches.json
gh run download RUN_ID --pattern 'matched-cap-*' --dir reports/RUN_ID   # for each of them
uv run python -m tests.support.matched_cap reports --dispatches dispatches.json
```

### The verdict: `undecided` (2026-12-18)

Read with `--dispatches` by the code the pairs were made with. The trial's commit is `4b21bcd7`,
its three dispatches 50433895824, 50433904859 and 50433913695, ten pairs each, none spoiled and
none lost. **12 did better in 3 pairs, worse in none, alike in 27.** Three of three is a chance of
one in eight for a fair coin, and the rule asks for six of six, so nothing is shown either way. The
trial is over: the rule reads no further dispatch.

| Thirty pairs | 32 slots | 12 slots |
|---|---|---|
| Accepted a second in the overload, median | 84.0 | 87.4 |
| A's decisions accepted beside B, median | 1,213 | 1,268 |
| Runs that failed `overload` | 3 | 0 |
| Refusals past 100 ms | 125, in 7 runs | 0 |
| Requests without an answer, or anything broken | 0 | 0 |
| B's p99 beside A over its p99 alone: least, median, most | 14.0, 17.1, 29.5 times | 3.8, 6.2, 8.4 times |
| Runs that held isolation (at most 1.2 times) | 0 | 0 |

Both floors were met in every pair: 12 accepted between 96% and 114% of 32's in the overload, and
between 92% and 113% beside B. All three better pairs were on an AMD EPYC 7763, the slowest of the
runners' processors, where 32 slots refused late. Only the first two rows, the comparisons and the
breaks feed the verdict; the rest is description, read after the pairs were seen, and shows nothing
by the rule.

**What it leaves open.** Isolation was held by neither arm in any run, at sizes the A/A runs never
came near (at most 1.96 times beside nobody). A smaller cap makes B's wait shorter and does not
bring it within 20%. So requirement 5's isolation is not a matter of this setting, and needs the
work itself shared fairly between organizations. `MENDARI_MAX_DECISIONS` stays 32 until the owner
says otherwise. The reports, the listing and the reader's table are kept outside the repository
(`var/qualification/matched-cap/`).

## The late cure trial (`mendari-late-cure/1`)

The next question on late refusals: the shipped server against 12 slots and against 8 decisions at
work, read by how late the refusals are and not only by pass or fail. Its rule, its power and how it
is run are in [late-cure.md](late-cure.md), written on 2026-12-20 before any run.

### The verdict: `atwork8` recommended (2026-12-21)

Run 50730233081 at `c8f35a1c`: 42 jobs, 12 on slow machines, none lost or spoiled. Every job's row is
in [late-cure.md](late-cure.md#the-verdict-atwork8-recommended-2026-12-21).

| | Shipped (32 slots) | 12 slots | 32 slots, 8 at work |
|---|---|---|---|
| Failed the late limit, slow machines | 23 of 36 | 0 of 36 | 0 of 36 |
| Failed it, every other machine | 3 of 90 | 0 of 90 | 0 of 90 |
| Better than shipped, slow jobs | | 12 of 12 | 12 of 12 |
| Accepted, of shipped's: `install` | | 102.1% | 98.1% |
| Accepted: the agent 300 ms later | | **38.1%** | 99.3% |
| Accepted: two processes, the database 5 ms away | | 99.3% | 95.4% |
| Waits that ran out | | 0 | 0 |

Both cure the late refusals. 12 slots refuse most of the work an agent of 300 ms could have had, as
the rule predicted, so 8 at work was taken: `MENDARI_DECISIONS_AT_WORK` is 8 unless set. It costs 2 to
5% of the work at full load. The trial ran the `overload` part alone and says nothing of isolation
between organizations, which stays open.
