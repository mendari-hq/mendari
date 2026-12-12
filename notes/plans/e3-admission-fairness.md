# E3 admission when one organization is busy

Design for the owner, 2026-12-12, from `01d9b739`.
[Engineering standard, row 5](../../docs/engineering-standard.md) remains open.
No default changes or new load runs accompany this plan.

**Original proposal for comparison.** Keep one shared slot available
for a second organization. While both are active, refuse extra overlapping requests
from a frequent caller. A sparse caller can still overlap its own slow requests up to
the existing share. Drop the burst restriction after 500 ms without a peer start.

The owner decides how much of the busy organization's traffic (A) to give up to
protect the sparse one (B). Require zero refusals for B and a p99 at most 20% above
B alone. The initial 95% solo and 50% mixed throughput proposals below remain
unapproved. Neither is sufficient to recommend a change on its own.

## Changes required by the independent review

Keep the shipping rule as control. Test the spare alone, the original burst
rule alone and the combination, with a same-throughput fixed cap as a second
control. The original burst rule is unsuitable for deployment. A recent start
by a peer does not establish competition. A revised burst trial must first
show sustained concurrent pressure and stop suppressing calls once it ends.
Retain immediate refusal. No extra waiting room is proposed.

Keep the three review counterexamples as deterministic controls.

- Four calls at 0, 5, 10 and 15 ms every 204 ms, taking 40 ms each, with
  a second organization offset by 102 ms. No calls from the two overlap.
  Neither organization can be refused.
- Two organizations arrive every 51 ms, 1 ms apart. Work takes 700 ms.
  A third arrives at 665 ms and then every 1,020 ms. Report its longest
  run of refusals. The spare alone can be consumed by the second organization.
- With the measured offers, 150 ms of work for A and 40 ms for B, compare
  the busy organization's individual success count with B's absolute delay.
  Fewer successes with no gain for B fails the trial.

Vary phase and role, include two busy peers, balanced and segregated workers
and slow calls. Score first arrivals as well as p99. Count offered, timely
and admitted work for each phase and key class. Record distinct successes,
amplification from retries, pre-admission, pool and chain waits, rejection
causes and A's progress within the actual stopped interval. Reject empty,
late or under-driven samples. A passing load process with isolation recorded
under `not_yet_held` still fails this experiment. Check total capacity one,
two and twelve, unbounded work and disabled shares separately. Track each
grant with an independent identity until confirmed and released or canceled.
No process-local rule here demonstrates fairness across workers.

## What the trials distinguish

[E3 batch 8](e3-completion.md) found B's p99 at 52 ms alone and 210 ms beside A. It
also showed why reserving before sign-in matters. A refusal behind a thread and a
reader could itself cost 90 ms at the median. Keep that early refusal.

The [13 reports](e3-trials/results/admission-2026-12-12.jsonl) are local
60-second synthetic runs from `tests.support.load_job` on an Apple M2 Pro.
Each line keeps the original commit and load. It omits the checkout path and
adds the trial name and its command-line overrides. A scored infinite latency
is encoded as JSON null. The associated refusal count and failure remain.
All 13 chains verified with no missing records. Use `--part orgs` for the
install, `--part overload --shape two-5ms` for the two processes, `--pooler`
for PgBouncer, `--seconds 60` throughout and `--setting NAME=VALUE` for each
override. The install offered A 223.5/s and B 19.6/s throughout their
shared phases. A's rate served below is its 200 count in `beside` divided by 15 s.

| Direct install | Host load | B p99 alone → beside A (ms) | B refusals | A served/s |
|---|---|---|---|---|
| `orgs-original-again` (16) | 19.0 → 25.2 | 52.0 → 634.0 | 0/293 | 66.5 |
| `orgs-eight` | 26.5 → 20.8 | 133.9 → 273.4 | 0/293 | 59.9 |
| `orgs-four` | 25.5 → 33.3 | 99.8 → ∞ | 4/293 | 55.7 |
| `orgs-four-quiet` | 7.0 → 6.3 | 47.4 → 82.9 | 0/293 | 121.0 |
| `orgs-two-quiet` | 5.0 → 5.2 | 23.7 → 38.5 | 0/293 | 104.9 |

At eight, B took 2.04 times as long. At four under load, the 312.88 ms p99 of B's
289 successes excludes four 503s. The scored p99 is infinite. Even the quieter run
at two misses 1.20. A smaller fixed share also limits B when its calls overlap.
The reports do not say which check produced those 503s. Attribute them before tuning.

The **two-process, 5 ms overload** trials measure a separate problem. Each pair
compares the default 32 total slots per process (28 shared) with 12 (9 shared).

| Reports, default → `-12` | Hold p99 (ms) | Pool wait p99 (ms) | Served/s |
|---|---|---|---|
| `direct-five` | 556.4 → 200.5 | 256.62 → 46.49 | 67.2 → 67.5 |
| `pooled-five` | 916.6 → 271.6 | 440.20 → 53.68 | 53.4 → 67.9 |
| `direct-five`, `-quiet` | 312.6 → 80.4 | 136.82 → 31.26 | 92.8 → 91.2 |
| `pooled-five`, `-quiet` | 248.0 → 101.5 | 140.60 → 32.16 | 92.1 → 91.0 |

The busy pooled control also had eight late refusals. Both quieter controls passed
at the default. These are individual observations at different machine loads. The
first direct control was on `c4da0964`, which differs from `01d9b739` only in coverage
floors. Keep 12 as a separate comparison. The overload job has one organization
doing model work, so it cannot establish isolation.

## One rule at the existing slot boundary

Opt in only for multi-tenant deployments with a finite total, a share enabled and
at least two shared slots. All other configurations keep today's behavior.
Keep `settings.max_decisions_per_org` and the existing `_several` rule. Membership
records or a second organization seen long ago can impose the hard share. Neither
establishes current contention.

Apply the ordinary total, CDS and organization checks first. CDS Hooks still take
their kept slots first and count toward the hard share. Only a request that would
use a shared slot, including hook overflow, faces the extra check. Use organization
identity across keys and routes. Compute the following under the existing process
lock, excluding the request being checked.

- `S` is `total - cds_slots(total)`.
- `n` counts this organization's occupied shared slots, including reservations.
  Track shared occupancy separately because `_by_org` and `_pending` include kept hooks.
- `recent` counts its shared slots granted in the last 100 ms, up to three. Include
  provisional grants. Remove one if sign-in or limits fail or the key is a replay.
  Keep a confirmed grant for the interval even if its work finishes. Date each grant
  when the slot was taken so slow sign-ins cannot turn spaced requests into a burst.
- `peer` means another organization passed the guard for shared work in the last 500 ms.

Start with `H = 1` because even the quiet two-slot run missed isolation. Compare
`H = 2` to see what a second concurrent call buys A.

```text
if n >= S - 1                        refuse for the spare slot
if peer and n >= H and recent >= 3   refuse for repeated work
otherwise                            grant the shared slot
```

These are trial values. A at the install's offer sends about 22 requests per 100 ms,
B about two. The third start allows some bunching. At normal spacing B can have
more than four slow calls outstanding without meeting this test. A can start again
whenever it has fewer than H outstanding, even after a burst. H is a threshold for
repeat work. If slow calls outlive the 100 ms window, new starts can again take
occupancy above H. Measure that case explicitly.

The 500 ms history spans several gaps between B's calls. Looking only at currently
held slots would let A refill between them. On the first check 500 ms after the
last peer start, A can again use its ordinary allowance up to the spare. One stalled
request cannot renew the restriction. Use `core.clock.monotonic()` and half-open ages
`0 <= age < window`. No timer, polling, database read, sleep or new request queue.

At 28 shared slots, a lone A can take 27, or 16 when its hard share already applies.
That leaves room for B's first shared slot even if A arrived first. Admitted work
finishes normally when the limit tightens. B can still meet a backlog on arrival.
One spare cannot guarantee a burst, a third organization a slot when several have
filled the process, or a turn at a busy database. Each process acts on its own traffic.
If A and B land on different workers they can still contend at the same chain lock.

## Accounting and failures

1. Keep [the guard's order](../../src/mendari/server/guard.py). Only a previously
   seen API key can reserve on the event loop. A hint may refuse or provisionally
   hold capacity for its likely organization. It never authenticates or updates
   peer history. Unknown keys, sessions and tokens occupy no slot during lookup.
   A stranger normally gets 401. Keyed and unkeyed work follow the same path.
2. In [`ModelWork`](../../src/mendari/server/capacity.py), use one predicate for
   `reserve` and `take`. On `claim`, always verify the authenticated organization's
   hard share. For a matching organization, retain the original fair grant so a
   peer arriving during lookup cannot create a late fairness refusal. For a wrong
   or missing hint, remove any provisional attribution and apply the predicate to
   the actual organization under the same lock. Count the physical slot exactly once.
   If claim fails, give it back once. An unconfirmed hint cannot authorize work.
3. On passing the guard, including when limits are off, move one provisional claim
   to started exactly once. No second refusal here. A replay or live idempotency
   key found after sign-in cancels the reservation and stays uncharged. A known key
   can still meet an early 503 before that lookup. A denied sign-in, cancelled
   reservation or 429 leaves no start. Retain `give_slot_back`, response-start and
   finally cleanup, including early return before a receipt wait. A disconnect
   cannot release a slot while a worker can still commit.
4. Store provisional grant times by slot in grant order per organization (at most S
   total). Look at the newest three. Separately, keep an ordered map of the last
   `2 * S` distinct organizations to pass the guard. Each entry holds its last pass
   time and three newest confirmed grant times, even if sign-ins finished out of
   order. Move entries only on confirmation. The two most recent distinct entries
   answer the peer question. Evicting the oldest history can allow a fresh burst.
   It never frees a slot or bypasses a hard share. No tenant scan or I/O under lock.
5. A fairness refusal is `Overloaded`, in the route's own shape, with 503,
   `Retry-After` (1–3 s) and `no-store`. Count it once in `decide.shed` and
   `mendari.decide.shed` with reason `org_spare` or `org_burst`, distinct from
   `slots` and `org_share`. No credential or tenant metric label. Spend no rate unit,
   principal day, organization quota, provider budget or idempotency reservation.
   Read no body, call no provider and write no chain event on that path.

Leave [rate and principal limits](../../src/mendari/server/limits.py), the atomic
quota and budget counts in [the usage store](../../src/mendari/core/audit/_usage.py)
and [`CallBudget`](../../src/mendari/core/decision.py) alone. An admitted decision
over its organization's quota keeps its human-review path. Never shed paid work.
Keep [the database bounds](../../src/mendari/core/db.py), one chain order and the
stopped-writer protection. A shared slot reserves no reader, counter or writer.
Keep the four pools (4 readers, 2 writers, 2 counters and 2 unchained connections
by default), plus one opening connection per process. No extra connection, round
trip or change to a deadline. Liveness, review and holds stay outside model admission.

## How to decide

**Check the accounting first.** Extend `tests/test_capacity.py` with a controlled
clock and barriers. Fill 27 shared slots with A, including pending sign-ins. A's
next request fails immediately, B's first gets the spare and the four kept slots
remain available to eligible hooks. Reverse the identities. With multiple memberships
known at startup, A stops at 16 even alone. In a fresh test start B every 51 ms
while keeping five calls open, including slow sign-ins that finish out of order.
Once a peer is active, three A starts in 100 ms block a fourth while A holds
at least H. Check both time boundaries just before and at expiry, simultaneous
reservations, a changed hint, key rotation, a third caller, eviction and idle recovery.
At drain, all slot and provisional counts must be zero.

Exercise failures before and after claim, replays, rate and day refusals, an idle
client, an abandoned request with a running thread, and a stop. Assert the exact
status, headers, shed counts, unchanged quota rows and absence of provider calls on
fairness refusals. Keep the limits, idempotency, receipt, stop, telemetry, bounded
waits, connection budget and round-trip tests green. In `tests/test_load_job.py`
prove a single B refusal fails even below 1%, 40 → 48 ms passes isolation and
40 → 48.1 ms fails it, and deliberately starving A fails the new experiment.

**Then measure on disposable synthetic data.** Use the same
[`load_job.py`](../../tests/support/load_job.py) driver, baseline and metered stub
for both trees. Run without the coverage tracer. Alternate control and candidate
order in five paired 60 s runs per configuration. Start with direct and
transaction-pooled `install`. Repeat qualifying candidates on `two` and `two-5ms`
with default totals, then separately with 12 at 5 ms. Keep quiet and busy runs
separate. Retain every result, effective setting, commit, host load and per-process
count. A harness failure needs a labelled repeat.

- Keep the open-loop offer fixed. With baseline capacity C, overload gets `2C`,
  A and strangers each get `2C × 16/28` in their phases and B gets `C/10`. Freeze
  that reference even when varying slots. Keep every other decision keyed, the
  warm-up and the four 15 s phases of `orgs` (alone, strangers, beside, stopped).
  Check ≥95% sent and ≤50 ms p99 send lag.
  The driver checks overload and A today. Also report and check each stream per
  phase so a stalled B client cannot manufacture isolation.
- Require **zero non-200 B answers in every phase** and
  **`B_beside_p99 <= 1.20 × B_alone_p99` in every run**. Use `b_p99_s`, where
  every non-200 contributes infinity. A green job alone is insufficient while
  `isolation` is in `NOT_YET_HELD`. Only the stopped-writer comparison gets an
  additive floor. Keep `B_stopped <= B_beside + max(0.20 × B_beside, 250 ms)`,
  longest lock hold ≤1 s there and A still recording decisions.
- Keep the existing refusal checks. Valid load gets 200 or 503 with `Retry-After`.
  Refusals take at most 100 ms, with at most one in 1,000 allowed up to 250 ms.
  Strangers get 401 or the same quick 503. No probe failures. Live, queue, hold and lift each
  stay within 500 ms at p99. Require zero missing records, a verified chain,
  per-second lock share, all opener and process budgets and PgBouncer counts.
- Record all statuses by organization, phase and key use, plus refusal reason and
  timing before and after sign-in. In the harness, separate B's thread, pool and
  chain-lock waits from A's. Include time from send through the full response in
  the existing latency score. Require no increase in the paired median of B's
  beside-A p99 waits or its alone p99. In a separate 60 s run, offer A throughout
  and add B from second 20 to 40. Count B's first arrivals and A's recovery from
  second 40, including the 500 ms expiry. Test two busy peers, skewed worker routing
  and slow upstream calls separately.

**Owner trade-off.** Propose two extra floors for each pair, using recorded successes
per second. Keep at least 95% of control throughput for a lone organization, both
before and after seeing a peer, and at least 50% of control A throughput in each
mixed phase. Match the hard share state in each comparison. Report both rates and
refusal fractions. One spare costs one possible concurrent call before a second
organization is known. Both busy peers can be throttled while slots sit idle.
Agree on the acceptable loss before trials. Prefer the highest mixed throughput
that meets every gate.

If neither choice works, leave the experiment off and keep isolation open. Use
the measured wait breakdown to decide whether to prioritize sparse work at an
existing bottleneck. A new admission queue would spend the refusal budget. Promote
isolation to a failing CI check only once the shipping configuration passes the
repeated tests. A passing opt-in trial alone cannot close row 5.
