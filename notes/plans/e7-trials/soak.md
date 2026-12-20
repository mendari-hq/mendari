# E7 soak schedule and accounting controls

[ADR-0041, row 14](../../../docs/decisions/ADR-0041-organization-data-and-scale.md)
and [the proposed trials, section 6](../e7-organization-data-and-scale.md#soak-and-interruption)
remain open. This is test support for a future dedicated runner. No service,
database, timer, capacity measurement or soak is part of the scorer's controls.
The [paced driver](#paced-development-run) below feeds them for minutes, in
development only. Every score sets `observed_soak` and `qualified` to false.
`checks_ok` only describes the schedule and the aggregate checks below.
The full durations run from [the qualifying run](../e7-qualifying-run.md), on real servers.

## Driver contract

Import `Plan`, `Offer`, `Observation`, `Sample` and `Scorer` from
`tests.support.e7_soak`. Use one monotonic nanosecond clock for the entire run.
For example, the caller can construct the plan and ledger as follows.

```python
from fractions import Fraction

from tests.support.e7_soak import Plan, Scorer

rate = Fraction(control_requests * 10**9, control_elapsed_ns)
plan = Plan(rate, start_ns=origin_ns, hours=6, seed=41, jobs=True)
score = Scorer(plan, processes=2, deadline_ns=request_bound_ns, alone_p99_ns=sparse_alone_ns)
```

1. Measure sustainable capacity on the populated control with this mix and
   fixed limits. Use an exact integer or Fraction in requests per second.
   The implementation supports up to 100,000 per second and 1–64 serving
   processes. These limits bound the memory used for accounting.
   Use 6 hours for each starting size and 24 hours for the ten-million
   pre-release profile. Both have 15 additional warmup minutes.
2. For zero-based `i` in `range(plan.total_minutes)`, get `m = plan.minute(i)`.
   Dispatch the lazy `plan.offers(i)` in absolute `due_ns` order independently
   of responses. Keep the original due times through stalls. Slot numbers
   identify logical offers within the minute and need not increase in send
   order. `m.workload` counts the six operations and `m.count` includes probes.
3. Feed a single consumer with
   `score.observe(Observation(minute, slot, due_ns, operation, owner, sent_ns, end_ns, status, useful, retry_after))`.
   Supply the actual operation and confirmed owner index, the instant of send
   and the end of the full read. `useful` means an independently verified
   expected result or effect. A status alone is insufficient. `retry_after`
   is a boolean for validated advice. Use status zero for a lost response.
   Never pass a request, payload, token, header value or exception text.
4. Capture one `Sample` per interval at its end, before the following
   interval ends. Seal in order with `score.close_minute(sample)` after
   the replies for that interval or their deadline. The next minute's
   replies may arrive first. The request bound is positive and at most
   60 seconds, the default. Use `None` to record a missing sample.
   Offers outside these two open minutes fail. Never pause the schedule
   to wait for a seal.
5. Call `score.finish()` once. It charges all omitted minutes and slots
   to the denominator even on early termination. Persist the aggregate
   report alongside the independent fixture, host and witness evidence.

## Proposed offsets and populations

The recipe freezes choices left open in the plan. Use seeds 41 and 4101.
Run the same offered stream with jobs on and off.

- At 60% of capacity, one minute consumes 36 capacity-seconds. Minute
  30 of every measured hour instead consumes 120, twice capacity for
  60 seconds. Partial arrivals carry across all measured boundaries.
  For cumulative credit `C`, the half-open prefix has `ceil(C)` offers
  starting at zero. Each due time is rounded down once to a nanosecond.
  The measurement epoch starts with a fresh mix and credit after warmup.
- Each complete 100 offers has 60 decisions, 15 queue reads, 10 review
  or feedback writes, 5 retries or actions, 5 receipts or proofs and
  5 registry operations. A seeded permutation repeats every 20 operations.
  Every 100 offers place 80 with owner 0, 10 with owner 1, 5 with small
  owner 2 and 5 across rotating owners 3–62. Decisions split 48/6/6
  among hot, second and the remainder. Owner 63 stays empty. During a
  burst the hot owner receives twice its capacity share. The small
  owner's decisions have their own population every minute.
- Probes are additional to the mix. Each burst schedules 300 liveness
  checks (owner sentinel −1), 240 hot queue probes, and 240 holds and
  240 lifts for a separate synthetic probe owner 64. Lifts are offset by
  125 ms. The driver must provide valid independent prerequisites for
  overlapping operations. Refuse an incomplete fixture before timing.
- With jobs enabled, integration runs continuously. During measurement
  start retention every five minutes and a checkpoint every fifteen,
  starting at offset zero. Verification and rotation start together at
  minute 15 each hour. Mark that minute for interrupted rotation, a stalled
  row, a dropped commit reply, cache expiry, a manager outage or a signer
  restart, respectively. Repeat the six-hour sequence for 24 hours. Only
  the first hot decision in the dropped-reply minute may lose its response.
  Keep the effect in the independent witness. The next five minutes are
  recovery. Disabling jobs also disables fault injection and recovery.

## What the scorer checks

The scorer reconstructs minute boundaries, rates, slots, routing and probe
times without iterating over the sender's stream. It retains one bit per
scheduled slot in each of at most two active minutes. For each timed
population it keeps at most `floor(N/100) + 1` upper-tail durations in ns.
A seal discards both. Only minute and window aggregates survive, bounded
by 1,455 minutes and 291 aligned five-minute windows.

- `minutes` includes populations, exact nearest-rank p99 values, the
  schedule, sample and failure codes. `windows` and `modes` keep steady,
  recovery, warmup, burst and fault work separate. `totals` includes
  warmup and `measured` excludes it. The `work` population excludes probes.
  Operation and owner slices overlap. Missing, duplicate, unexpected,
  substituted, premature and cross-minute sends fail independently.
  Count lag over 50 ms and require its share at most 1% per minute and
  population. All durations include lag from scheduled arrival.
- In each five-minute window, check steady and recovery populations
  separately for at least 99.9% useful work and p99 at most 750 ms for
  decisions and 500 ms for queue reads. Compare exact exceedance counts
  with `floor(N/100)`. Unserved work ranks above every useful answer.
  A null p99 means the rank was unserved or empty. Maintenance grants
  no steady-load exemption.
- Every minute needs useful hot and small decisions. Refusing the small
  owner or any probe fails. Each probe population must stay strictly below
  500 ms at p99. A 503 always needs retry advice. At most one refusal per
  thousand refusals may exceed 100 ms each minute, and none may exceed
  250 ms. Refusals never count as useful work. Check the small owner's
  stalled p99 against the preceding minute plus the larger of 20% and
  250 ms. The separate 20% beside-versus-alone comparison is advisory.
  Missing comparisons remain null. E3 isolation stays open.
- Use keyword-only `Sample` fields `minute`, `at_ns`, `engine_events`,
  `registry_events`, `jobs` (observed starts or running integration),
  `fault` (observed injection or None), `rss_bytes` and `peak_bytes`
  (current and interval peak tuples in stable process order), `backlog`,
  `leaked_connections` and `abandoned_leases` (after expiry and drain).
  During recovery supply `fault_pending` for the number of fault-related
  items still in the backlog. Within five minutes of fault end the backlog
  must reach its pre-fault level or lower with zero fault-related items.
  An empty backlog also proves this. Pass restarted process indexes in
  `restarted` and closed incident codes in `violations` (see
  `e7_soak_health.VIOLATIONS`). Never copy the plan into the observed fields.
- Check the 512 MiB serving-process cap throughout. Compare the last and
  first 30 steady minutes of each uninterrupted segment with at least 60
  steady samples. The last median may exceed the first by 10% plus 16 MiB.
  A restart or missing sample breaks continuity. Restart peaks are separate.
  Short controls can report insufficient trend data. The long profiles
  require an assessable interval per process.

## Paced development run

[`scripts/bench_soak.py`](../../../scripts/bench_soak.py) offers the plan in
real time to the [mixed control](mixed.md) for 5 or 10 minutes, from a clean
checkout and a shell without deployment settings. It runs in process with no
network. It refuses any other length, a target, a 6-hour or a 24-hour run.

```sh
env -i PATH="$PATH" .venv/bin/python scripts/bench_soak.py --minutes 5 \
  --rss-mib 1024 --scratch-mib 2048 --reserve-mib 4096 --worker-seconds 500
```

`--seed 4101` takes the other seed and `--jobs off` the same stream without
jobs. One JSON report goes to standard output. Exit 0 means `checks_ok`, 1
with a report means a check failed, 1 without one that the trial did not end.

1. One worker runs the whole unpaced control on a private copy. The 100
   requests of its cycle over their wall time, evidence included, are the
   measured capacity, an exact ratio. `Plan` takes its own 60% of it.
2. A second worker, on another copy, paces the plan with
   [`tests/support/e7_soak_driver.py`](../../../tests/support/e7_soak_driver.py).
   Each offer leaves from a pool of eight workers at its absolute `due_ns`,
   whatever the answers do. The scheduling thread is also the scorer's only
   consumer. It seals a minute once its answers and sample are in or their
   deadline has come. An offer still queued at its deadline is not sent.
3. The jobs of a minute start behind its first offer: integration each
   minute, retention every five and both stores' checkpoints every fifteen.
   Each is checked against the witness. An observed job is one that ended.
4. The end drains both logs, closes the stores, reopens them read-only,
   verifies both chains and compares every row with the witness.

Know these limits before reading a report.

- The fixture bounds the load, at 300 offers a run. An organization keeps at
  most 20 sites and a person makes 500 decisions a day, and the hot owner
  has most of both. `capacity` gives the measured ratio and the one used.
  Nearly every machine is far above it, so a run says nothing of 60% load.
- The control takes one caller at a time. Offers and jobs wait for it, so
  `sent_ns` is when a request really left and a wait shows as lag. There is
  no concurrent writer. The served clock advances with the run, as an
  allowance a minute would otherwise never refill.
- After the sweep, pending decisions whose input is gone stay in the queue.
  The driver checks that they disclose nothing and add no audited read.
- Sampled RSS, descriptors, connections and scratch are the worker's own,
  the test client and the witness among them. `peak_bytes` is the peak since
  the process began. No trend is judged under sixty steady minutes.
- No fault, rotation, verification under load or burst falls in ten minutes,
  and the driver injects none. A longer plan would fail for them.
- `offered` counts what was sent and `answered` what came back with a status.
  A call that failed is offered, never answered, and the scorer charges it.
- `qualifying` is always false. `observed_soak` is false in every
  development run. Only a whole profile on the real clock could set it.

On 2026-12-15 one five-minute run, on a development machine whose load
average was 53 to 76 with other builds, sent and answered all 300 offers and
reconciled 2,230 engine and 215 registry events. Its `checks_ok` was
**false**: offers left late in three of five minutes (`lag`) and the slowest
queue read took 634 ms beside the first minute's jobs (`queue_p99`). A second run
that day of revision `19b5fa9f`, with the same options and seed and the load
average at 41 before and 29 after, ended with `checks_ok` **true**: 300 sent,
300 answered, the same events reconciled, no resource violation. One pass in
two on a shared machine settles no latency, and a quiet one has not been tried.

The tests' passing run is on a virtual clock that stands still during a
request, where neither lag nor latency can fail. It shows the mix, the jobs'
durable effects, the samples and the command's two stages, and no speed.

### Two five-minute checks on the same revision

On 2026-12-16 UTC, `23e05b85` ran with seed 41 and the limits in the
example above, first with jobs enabled and then with `--jobs off`. Each
run on the shared development machine answered and reconciled all 300
scheduled calls. Each had 180 decisions, 45 queue reads, 30 reviews and
15 calls apiece for retries, proofs and registry work. Neither missed an
offer or recorded a refusal.

| Scheduled jobs | Final engine events | Final registry events | Audited input reads |
| --- | ---: | ---: | ---: |
| Integration each minute, one retention pass and one checkpoint | 2,230 | 215 | 1,704 |
| None during the five minutes | 2,340 | 215 | 1,848 |

The fixture capped both runs at one offer per second. They exercised
the accounting and the final checks after reopening each store. They
cannot establish a throughput ceiling or the cost of maintenance on a
populated service.

## Evidence still needed

The tests use compressed virtual time (`control_minutes` in multiples
of five, no warmup), arithmetic for both full durations, and deliberately
bad observations. They exercise neither admission nor storage. A dedicated
run still needs a qualified host, measured mix capacity, verified clones
and prerequisites, independently measured resources and job completions,
fault and recovery proof, adequate latency samples, matched sparse controls,
paired comparisons, a final drain, both chain and export checks, reopen and
witness reconciliation. Preserve failures and actual growing cuts separately
from fixed-size maintenance measurements. No release or performance decision
follows from this file.

## Estimate time and disk before a rental

Run `python scripts/plan_soak.py` from the repository root. The
[planner](../../../scripts/plan_soak.py) uses the actual schedule and benchmark
grid. It starts no workers and opens no database. Six 6-hour runs at two
starting sizes on three paths, plus one 24-hour run and seven 15-minute
warmups, take 3,705 minutes in sequence. Each size has four local SQLite cells
and 24 Postgres cells across direct and pooled connections. For the proposed
six request types this gives 336 comparisons. Five one-minute pairs require
at least 3,360 more minutes. This estimate excludes setup, rebuilding clones,
draining and all other comparisons. A cell needing longer to reach 1,000
replies extends the run. The development driver still runs for minutes only.

For a single profile, give `--control` a JSON object on standard input.
The following synthetic example prints the scheduled counts and exits 2
because it supplies no storage measurements.

```sh
printf '%s\n' '{"events":1000000,"path":"sqlite","hours":6,"jobs":true,"seed":41,"requests":100,"elapsed_ns":2000000000}' |
  python scripts/plan_soak.py --control
```

Use the completed request count and elapsed nanoseconds of a sustainable
control at the same starting size, path and machine limits. Choose 1 or 10
million events, `sqlite`, `direct` or `pooled`, and six hours. Only the
ten-million cut has a 24-hour plan. To estimate storage, supply three
additional fields together.

- `fixed_bytes` gives separate integer byte counts for `seed`, `clone`,
  `indexes`, `wal`, `spool`, `rollback` and `next_maintenance`. Include one
  complete additional maintenance cycle. Count each byte once, including
  journals, temporary exports and space for a rollback. Use zero only for
  components accounted for elsewhere or absent on that profile.
- `increments` has one entry for every name under `counts`, including scheduled
  work, overload probes, jobs and faults. Each entry gives measured upper
  bounds per occurrence for `engine` and `registry` events, `input_reads` (the
  subset of engine events audited for disclosures) and `bytes` of additional
  disk use. Include the cost of reading a full page and growth under bursts.
  Never substitute zero for a missing observation.
- `free_bytes` is usable free space before staging anything, on one volume.
  The minimum is the fixed total plus scheduled growth, with 25% headroom
  rounded up to the byte. Multi-volume capacity needs separate checks.

A complete estimate that fits exits 0. A shortfall exits 1. Incomplete or
invalid evidence exits 2. Every result is a forecast. The tool cannot
authenticate the inputs, measure the host or establish qualification.
[Tests](../../../tests/test_e7_soak_preflight.py) compare the counts against
every scheduled offer at a small rate and check the largest rate without
materializing the requests.
