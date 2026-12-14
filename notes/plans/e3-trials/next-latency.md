# E3 · What still slows the sparse organization

**Keep [row 5](../../../docs/engineering-standard.md) open and all defaults unchanged.**
With two slots, removing every measured checkout, dispatch and chain wait from
the same responses still leaves sparse B above its limit. Busy A already loses
about 40% of its keyed completions. First vary placement at matched throughput.
Then test fewer database trips if the time is in repeated reads.

## What the 30 runs show

At `da93724f`, [12 initial](results/latency-2026-12-12.jsonl),
[10 queue](results/queue-control-2026-12-12.jsonl) and
[8 share and pool](results/share-and-pools-2026-12-12.jsonl) reports cover the
single-worker installation. Reproduce the counts and bounds offline from the root
with `python -m tests.support.e3_latency` ([analysis](../../../tests/support/e3_latency.py),
[tests](../../../tests/test_e3_latency.py)). No service trial ran for this design.

All 30 missed 1.20×. All chains verified with zero answered decisions missing.
The two plain controls lack request timings by component. Direct went from 338.1
to 581.4 ms and refused B once during the stop. Pooled went from 33.2 to 397.1 ms
and passed the ordinary job, which only reports isolation. Different host loads
preclude an estimate of observer overhead from that comparison.

All 28 instrumented runs routed to worker 0. K carries a fresh idempotency key.
U uses the same API credential without that header. Counts include invalid
intervals. The tail column sums counts at or above **each interval's own**
success p99 (401 for strangers). No percentiles are pooled.

| Phase and caller | K / U distinct recorded 200s | 503s | K / measured tail |
|---|---:|---:|---:|
| B alone | 4,104 / 4,115 | 0 | 72 / 84 |
| B with strangers | 3,989 / 3,992 | 0 | 56 / 82 |
| Strangers (92,075 responses, all 401) | 0 / 0 | 0 | 463 / 933 |
| B beside A | 3,974 / 3,964 | 535 | 81 / 82 |
| A beside B | 20,677 / 21,362 | 51,954 | 398 / 436 |
| B during stop | 3,954 / 3,965 | 308 | 80 / 82 |
| A during stop | 19,988 / 20,908 | 53,116 | 387 / 425 |

- Every instrumented B refusal was `pre_auth.slots`. The late `install-pooled-1`
  alone supplied 527 beside and 276 stopped. In beside, 295 offers were due, 120
  timely and 544 actually sent as late calls crossed phases. Also flag
  `install-direct-2` (one invalid stopped A sample) and `control-direct-2` (late
  stopped B). Excluding those three leaves eight beside and 24 stopped B refusals.
  Even among the 22 runs free of harness failures and B refusals, 65/66 beside
  B tail responses were keyed and all 22 missed isolation.
- Beside A, `install-direct-4` refused 2/293 B requests. Success p99 was 782.66 ms,
  scored p99 804.95 ms. Six refusals in `install-direct-5` made the score infinite
  (JSON null). Both fail. Of A's 51,954 beside refusals, 49,238 were pre-auth
  share, 2,532 pre-auth slots, four post-auth share and 180 post-auth slots.
- K success p99 exceeded U's for **both A and B in every beside interval**.
  Both B classes exceeded 1.20× their respective solo success p99s in all 28.
  The first B beside A was **always K direct** (3/14 within limit) and **always U
  pooled** (12/14). The [driver](../../../tests/support/load_job.py) starts B
  33 s before beside and alternates per client. At 19.557 and 19.605/s the first
  due ordinals are 646 and 647, about 31.65 and 1.79 ms after A starts. Key,
  path and A's scheduled head start are confounded. A's two client processes
  also start on K, producing K,K,U,U in due order. Admission can select
  different mixes without consulting the key.

### What two slots bought

The last series has one observation per setting and path. B had no refusals.
The share-2 times below are milliseconds. Each comparison is descriptive.

| Path | B p99 alone → beside (limit) | B first | K p99 alone → beside | U p99 alone → beside | B with strangers / stopped |
|---|---:|---:|---:|---:|---:|
| Direct | 24.65 → 36.42 (29.58) | 23.40 | 22.69 → 38.065 | 24.93 → 30.82 | 41.07 / 42.40 |
| Pooled | 28.58 → 44.94 (34.29) | 24.51 | 31.95 → 46.93 | 26.11 → 35.07 | 46.50 / 41.99 |

B was slower with strangers than with A on both paths. Strangers exercise
sign-in, readers, scheduling and the host without running a decision.

| A beside B, 15 s | K useful / sent | U useful / sent | 503s | Useful/s | Attempts per useful |
|---|---:|---:|---:|---:|---:|
| Direct default | 833 / 1,677 | 820 / 1,676 | 1,700 | 110.2 | 2.03 |
| Direct share 4 | 1,092 / 1,677 | 745 / 1,676 | 1,516 | 122.5 | 1.83 |
| Direct share 2 | 505 / 1,677 | 1,087 / 1,676 | 1,761 | 106.1 | 2.11 |
| Pooled default | 800 / 1,681 | 822 / 1,680 | 1,739 | 108.1 | 2.07 |
| Pooled share 4 | 939 / 1,681 | 719 / 1,680 | 1,703 | 110.5 | 2.03 |
| Pooled share 2 | 461 / 1,681 | 1,005 / 1,680 | 1,895 | 97.7 | 2.29 |

At two, A retained 96.3% and 90.4% of default totals but only **60.6% and
57.6% of K**. At four the direction reversed. At two A's K/U success p99s were
35.99/28.90 direct and 44.57/31.82 pooled. A's scored p99 is infinite in every
beside run. None measures busy A alone or actual retries.

### Where the time went

Disjoint means in the **same successful end-to-end tail** at share 2, in ms.
Pool covers all four local pools. Dispatch includes guard and later thread
entries. Other combines non-database auth and remaining server work.

| Path and role | K / tail | Elapsed | Transaction | Check | Pool | Dispatch | Chain wait / held | Other | Outside |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Direct B alone | 1/3 | 25.53 | 15.55 | 3.80 | 0.044 | 0.20 | 0.37 / 2.34 | 2.78 | 0.43 |
| Direct B beside | 3/3 | 38.94 | 23.48 | 3.95 | 0.055 | 1.20 | 0.21 / 2.02 | 3.49 | 4.52 |
| Direct A beside | 8/16 | 37.16 | 16.30 | 4.94 | 1.193 | 2.27 | 1.87 / 3.44 | 5.76 | 1.39 |
| Pooled B alone | 3/3 | 30.97 | 17.92 | 5.95 | 0.104 | 0.37 | 0.29 / 2.36 | 3.47 | 0.51 |
| Pooled B beside | 3/3 | 46.92 | 32.35 | 4.16 | 0.052 | 0.66 | 1.02 / 3.01 | 5.20 | 0.47 |
| Pooled A beside | 11/15 | 42.69 | 20.66 | 5.58 | 0.082 | 1.08 | 0.81 / 2.76 | 11.13 | 0.58 |

Across 28 B beside tails the largest single component was counters 13 times,
transaction eight, readers five, later dispatch once and other server work once.
All four counters-only increases put readers first (110–125 ms). Widening both
added six connections per worker. Writer checkout reached 23.00 / 52.51 ms,
other server work 94.34 / 27.13 ms. At share 4 transaction time was already
44.15 / 58.60 ms with under 0.6 ms of combined checkout. At two, checkout
**marginal** p99 still reached 2.85 / 1.90 ms on B, outside the tiny tail above.

**A bound, with every other duration fixed.** For 293 and 295 successful B calls,
the [p99](../../../tests/support/load_job.py) is the third slowest. Each of the
three remains at least the old p99 minus the **sum across all three** of checkout,
dispatch and chain wait, even if just one paid it all. The mean removable time
was 1.4670 / 1.7237 ms. Allowing 0.0001 ms per rounded field gives lower bounds
of **32.01 / 39.76 ms** (rounded down), still above 29.58 / 34.29. This rules out
direct subtraction as a solution. A real change may also shorten other work or
change which calls are slow. Never add marginal or inclusive p99s, subtract a
tail mean from p99, or use this bound on incomplete or refused populations.

## What the current observer cannot answer

Trace the warm signed-in, encrypted decision through the
[guard](../../../src/mendari/server/guard.py), [key middleware](../../../src/mendari/server/idempotency.py),
[decision](../../../src/mendari/core/decision.py) and [store](../../../src/mendari/core/db.py).

1. A seen API credential can reserve or shed on the event loop before sign-in.
   A stranger holds no slot during lookup. In the guard thread, both classes read
   the API credential. K also reads the idempotency row before claiming a slot
   and charging the rate bucket. A replay or live key can return the reservation
   uncharged. U skips the key work.
2. Fresh K fingerprints the body and dispatches settlement. The guard's lookup
   is reused. [Reservation](../../../src/mendari/core/idempotency.py) takes a
   counters session and commits before the provider. Rate counting also uses
   counters, with a purge every 100 takes. A's calls share a principal bucket.
   The trial enables rate counting and sets no principal cap or organization quota.
3. Both dispatch the decision. Encryption-key retirement and active approval are
   reader checks. Hold and connection cache misses can add work. The metered
   provider runs outside the chain lock. The writer rechecks stops and commits
   the record, usage and any key fence together. The ordinary pending receipt
   needs no wait. The [warm baselines](../../../tests/baselines/round_trips.json)
   give 19 trips in five sessions for signed-in U (including metered) and 26 in
   seven for signed-in K AUTO. Lookup adds four trips, reservation three. Both
   have one exclusive session and one statement under lock. These are separate
   scenarios' warm minima. The archived tails have no trip counts.

The [meter](../../../tests/support/load_observer.py) removes pool acquisition,
validation and chain time from transaction wall time. What remains mixes opening,
SQL, row waits, client processing, commit, network, PgBouncer and time off CPU.
Lock timings can fall back to client round trips. Zero waiting clients in 238
pooled share-2 samples roughly 250 ms apart cannot exclude shorter waits.
Other server work includes provider and dispatch return. Outside spans both
sides of ASGI through the full read. The
[report](../../../tests/support/load_diagnostics.py) retains separate key and
worker marginals, a tail composition and one first answer. It cannot identify
which site waited, retries, a blocking tenant or per-key × worker timings.
Direct solo's 1/3 K versus 3/3 beside makes even its transaction delta ambiguous.

## Measure before changing anything

In a future opt-in fixture, join the existing request-local meter to the
[session listener](../../../tests/support/round_trips.py) on the executing thread.
Map sites to credential, key lookup, rate/purge, reservation, retirement, approval,
cache refresh, record and other. Count attempts and trips. Split checkout,
validation, transaction opening, query, commit/return and chain times without
double counting. Treat the writer's combined write and commit as one trip.
Time provider transport, preparation and thread return separately. Keep worker CPU
as an overlapping diagnostic. This still cannot separate remote execution from
network delay within one trip.

Group on the client by phase × role × worker × K/U × outcome. Retain components
of both the global and class tails, first calls, refusals and in-phase completions.
Use bounded fields within the fixture's 512-byte header (e.g. packed microseconds
and fixed site codes). Fail overflow or missing samples. No extra SQL, identifiers,
request content, raw queries or production telemetry. Decouple routing from
observation to compare the same offers and ports with the meter off and on.

## 1. Move the same offers between workers

Use the existing two-process shape at 1 ms first, with the same database and
metered stub. For each path, rotate five blocks of the following four arms.
Route by **due ordinal per client**, consecutive K/U pairs together. Mirror worker
numbers between blocks. The last row needs only a future driver-side B reversal.

| Arm | A and strangers, workers 0:1 | B, workers 0:1 | Question |
|---|---:|---:|---|
| Balanced | 1:1 | 1:1 | Both contend locally |
| Skewed | 3:1 | 1:3 | B mostly on the less busy worker |
| Segregated | 1:0 | 0:1 | Residual with separate processes, same store |
| Same skew as A | 3:1 | 3:1 | Change B placement alone versus skewed |

In each arm use the same B placement alone and beside. Before warm-up, send
one successful request for **each tenant to each worker** and drain. Confirm
the effective share on both. Otherwise [ModelWork](../../../src/mendari/server/capacity.py)
can see only A on worker 0 and allow 28 instead of 16 under segregation. Keep
unprimed natural routing as a separate shipping control. Compare only within
shape. Adding a worker also adds pools and an interpreter. Segregation can idle
capacity and overload A's worker. It is a diagnostic extreme.

At the original offers, reverse B's initial key parity, stagger A's client
parities and shift B's phase relative to A separately as sensitivity checks.
Keep the original schedule for qualification. Report B's first and absolute
p99 by worker and key, alongside the run score. Show sample sizes. At 5 ms
about 105 B calls per phase leave roughly 13 per class on the less-used worker
under skew. Extend diagnostic windows for small cells, keeping 60 s gates intact.

**Decision.** Compare opposite and same skew with A fixed. Require A useful/s
within 5% per class for attribution. If unmatched, report the difference and
withhold the inference. Keep placement as a candidate only if moving B away
lowers both its absolute beside p99 and its p99 combined local checkout and
dispatch time in ≥4/5 matched blocks on **each** path, including mirrored workers.
If segregated B still misses at matched work, investigate shared database,
stub and host costs. Segregation alone cannot justify a routing policy.

## 2. Shorten common reader sessions if their trips are expensive

If repeated reader transactions explain the excess in both K and U, test
[ADR-0038 D5](../../../docs/decisions/ADR-0038-one-statement-under-the-chains-lock.md)
at `api_key`, `ready_to_keep` and `active_approval`. Keep the connection check.
Within **each** session send its bounded BEGIN, parameterized read and COMMIT
together. Consume the whole pipeline and discard partial results on error.
Preserve deadlines, error behavior, session order and separate snapshots.
Leave conditional multipart key reads, all counter writes, key reservations,
stop checks and the chained write alone. Verify two fewer turns per eligible
session on the wire, up to six per warm call. At 0 ms the Python overhead could
erase the gain. Faster solo calls could also tighten B's threshold.

Pair unchanged and candidate on install, defaults first, then share 2 only to
isolate the residual. Stop if the target sites cannot cover the gap even removing
their entire measured time on the frozen tails, if turns do not fall, or if
absolute beside latency fails to improve at matched work in four of five pairs
on each path. If reservation, provider or outside dominates instead, report that
site and stop this branch. A faster read alone does not qualify isolation.

## Cost and gates for either experiment

- **Budget.** One isolated host, synthetic data, one disposable database at a time.
  Each process defaults to 40 threads, 32 slots including four reserved for
  hooks and a per-organization share of 16. Four readers, two writers, two
  counters, two unchained plus an opener
  give a ceiling of 11 per server, 22 for two. Budget harness clients and the
  stopped writer separately. No new service or admission queue. The routing
  screen is 4 arms × 5 blocks × 2 paths = 40 measured minutes. The reader screen
  costs 2 arms × 5 pairs × 2 paths = 20 per setting. Add setup, controls and
  validation separately. Archived install runs took a median 1.36 wall minutes
  per measured minute. Two-worker cost is unmeasured.
- **Validity.** Freeze the [reference](../../../tests/baselines/bench_chain.json)
  per shape and path. Direct / pooled C is 195.57 / 196.05 for install,
  218.54 / 210 for two and 70.01 / 69.37 for two-5ms. Offer A and strangers
  2C × 16/28, B C/10, overload 2C, regardless of actual limits. Keep 3 s warm-up,
  four 15 s phases and alternate order within five matched blocks. Log commit,
  host load, proxy delay, actual limits and routing. Keep quiet and busy separate.
  Require unique offers in every planned stream and phase. At least 95% must
  be due and sent in the interval within 50 ms. Require ≤50 ms p99 lag for
  both due and sent cohorts. Audit late carry-in and drain.
  Preserve every failure. Repeat invalid harness blocks with a new label.
- **Useful progress.** Count a distinct recorded 200 once per logical offer,
  by send phase, and separately count those finished inside it. Show due, sent,
  timely, admitted, every status and cause, longest refusal streak, useful/s
  and attempts/useful by tenant, worker and K/U. No retries in the fixed offer.
  Compare to shipping and the nearest fixed-share control at matched K **and** U
  rates. Also run A for 60 s with B joining at 20 s and leaving at 40 s. Compare
  unprimed and primed workers separately so each solo window matches its control's
  share state. Reverse roles, test balanced peers and slow work.
  Keep the [admission replay](admission-controls.md) as a guard against
  reviving burst rules. The spare lost the second arrival and cut solo work to
  398/795 at total two. All burst variants lost ten of ten third-caller offers.
  Check both offsets and nonoverlapping calls. Fixed durations cannot establish
  latency. Reject starvation or a win from dropping expensive work. Propose ≥95% of
  shipping useful/s per busy tenant **and class** in each solo, recovery and mixed
  phase for qualification. This is an experiment proposal. The earlier 95% solo
  and 50% mixed floors remain unapproved.
- **Qualify only at shipping settings.** Repeat qualifying arms on both paths
  for install, two and two-5ms, including natural routing and the routing stress
  cases. Keep total 12 at 5 ms a separate sensitivity control. Require zero B
  non-200s in every phase. Score every non-200 as infinity, send through full read.
  Both beside p99 and first must be ≤1.20× B-alone p99 **in every valid run**.
  Require no paired-median regression in solo p99 or beside waits, and lower
  absolute beside p99. Only stopped gets beside + max(20% of beside, 250 ms).
  Require a confirmed full stop, chain hold ≤1 s and A completing recorded work
  inside it. Check overload separately. Require 200 (401 for strangers) or 503
  with Retry-After within 100 ms, at most 1/1,000 refusals up to 250 ms. Live,
  queue, hold and lift each need zero failures and p99 ≤500 ms. Keep per-second
  lock share, opener and pooler counts, verified chains and zero unrecorded work.
  Preserve replay, accounting, stop, bounded-wait and lock guarantees. Any breach
  blocks promotion, even if the ordinary job passes.
