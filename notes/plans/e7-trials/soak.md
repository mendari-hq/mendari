# E7 soak schedule and accounting controls

[ADR-0041, row 14](../../../docs/decisions/ADR-0041-organization-data-and-scale.md)
and [the proposed trials, section 6](../e7-organization-data-and-scale.md#soak-and-interruption)
remain open. This is test support for a future dedicated runner. No service,
database, timer, capacity measurement or soak is part of these controls.
Every report sets `observed_soak` and `qualified` to false. `checks_ok` only
describes the schedule and the aggregate checks below.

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
