# E3 admission controls on fixed synthetic offers

**Stop before a paired service trial.** Neither burst threshold protected the third
caller. Requiring repeated refusals avoided shedding healthy bursts, but a simpler
share served more of both tenants in the slow case. Keep the current defaults and
[row 5](../../../docs/engineering-standard.md) open. These results concern admission
on one worker at a time. They cannot establish a latency improvement at a shared
database.

## Replay

From the repository root, run all traces or select a case and policies.

```sh
uv run --frozen python -m tests.support.admission_trial_report --json
uv run --frozen python -m tests.support.admission_trial_report --case slow --case third --policy blocked-1
uv run --frozen pytest tests/test_admission_trial.py tests/test_admission_trial_report.py
```

The [replay](../../../tests/support/admission_trial.py) uses the real
[`Seen` and `ModelWork`](../../../src/mendari/server/capacity.py) per simulated worker.
An unseen credential takes a slot at sign-in. A seen API key reserves first, whether
the decision carries an idempotency key or not. The ordinary checks run first. A test
refusal immediately cancels or releases the tentative slot in the same event. This
costs an extra call in the harness. A serial replay cannot prove lock safety.

The input ordinal identifies a grant, including equal reservations at identical
times. At a tie the clock releases completed work, finishes older sign-ins, then
offers requests in input order. A matching claim keeps the grant, subject to the
ordinary hard share. A changed hint loses its provisional attribution and gets a
fresh check. As in the control, an authenticated take can fill a share before a
pending reservation claims it. A failed claim, replay, denied sign-in, cancellation
or failed limit check leaves no new start. Only a confirmed shared start updates
peer history. Kept hooks still count against the hard share. Every replay drains
and checks the physical, per-organization and provisional counts.

The [traces](../../../tests/support/admission_trial_cases.py) use integer microseconds
and fixed durations after confirmation. Unless specified, lookup is instantaneous.
The install's direct [benchmark](../../../tests/baselines/bench_chain.json) supplies
195.57/s. Overload uses 391.14/s, busy and stranger streams use
`391.14 × 16/28` (223.51/s), and sparse uses 19.557/s. Changing a cap leaves these
offers untouched. The 60 s traces keep the [load driver's](../../../tests/support/load_job.py)
3 s warm-up, interleaving and every-other keying per client. One last warm-up offer
falls 6.596 ms into overload. Shorter synthetic examples alternate keys per tenant.

The [report](../../../tests/support/admission_trial_report.py) emits a JSON line
per case with the trace digest, settings, policy costs, failure lists, and counts by
phase, tenant, worker, key use and refusal stage. A changed, missing or duplicated
offer fails the harness. Each admitted request counts once after drain, attributed
to its offer window. The report separately counts those completing inside the
window. A replay earns no further credit. Gained and lost count individual offers
against control, so both can be nonzero. Attempts per useful completion and the
number of retryable refusals measure the exposure to retries. No retries are fed
back into the offer.

## What was tested

The proposal is available with
`git show 05f81a38:notes/plans/e3-admission-fairness.md`. In addition to `control`
and `spare` alone, each burst option has thresholds `-1` and `-2` for overlapping
calls from the same organization.

| Policy | Extra condition for a refusal |
|---|---|
| `spare` | An organization already occupies all but one shared slot, including reservations. |
| `burst` or `both` | The original burst check alone or with the spare. A peer confirmed in the last 500 ms, the caller holds at least the threshold and has three grants in the last 100 ms. |
| `pressure` or `spare-pressure` | Also require at least eight confirmed shared calls continuously for 100 ms on this worker. Eight comes from the concurrency observation in [batch 8](../e3-completion.md). |
| `blocked` or `spare-blocked` | Also require ordinary work refusals for this tenant from `slots` or `org_share` spanning at least 100 ms in that occupancy interval. A gap or age of 100 ms expires the evidence. The extra refusals cannot renew it. |

The last option tests sustained unmet demand. A known key's early refusal can
contribute only for an organization already in confirmed history. It cannot
create or renew a peer start. The two pressure conditions are experimental.
Neither measures a thread, connection or chain-lock wait.

The score rejects any refusal of a protected caller and flags a refused first
arrival separately. It requires progress for each valid tenant, at least 95% of
control for solo work and at least 50% for each busy tenant per mixed phase.
Those throughput floors are proposals awaiting owner agreement. B beside A must
stay within 120% of its alone p99, including the first arrival checked separately.
Non-200 outcomes contribute infinity to p99 and fail protection even when too few
to move p99. Only the stopped interval has the extra 250 ms allowance. Its A work
must include a completion inside that interval. All times here are imposed by the
trace. The traffic label `stopped` does not imply a writer was stopped.

## Findings

**First reproduce the failures.** In ten 204 ms cycles, A sends calls at 0, 5,
10 and 15 ms and B does the same 102 ms later. Each runs for 40 ms. The tenants'
work never overlaps. Control and spare alone serve 80/80. Both original thresholds
drop 19 calls, every fourth after the first group, with 25 of 28 slots still free.
Both revised conditions serve 80/80.

When A and B each send every 51 ms, staggered by 1 ms, 700 ms calls let each
hold 14 slots with fewer than three starts per 100 ms. C sends a 40 ms call at
665 ms and every 1,020 ms thereafter. **Every burst and spare combination loses
all ten C calls**, five keyed and five unkeyed. A and B each complete 200. Shifting
C by 36 ms gives C all ten and costs B ten, leaving the total unchanged. A fixed
share of 13 gives A and B 186 apiece and C all ten. At 14, C loses all ten again.

**Useful work in six seconds.** A offers 1,342 calls of 150 ms, 671 of each key
type. B offers 118, 59 of each type. Only B's duration changes between the mixes.
The first five rows use the same hard share of 16. H=2 gives the same counts
here as H=1. Reversing the tenants reverses the outcome.

| Rule | A keyed / unkeyed with 40 ms B | A/s | Longest A refusal run | B served | A / B served with 700 ms B |
|---|---:|---:|---:|---:|---:|
| Control | 320 / 320 | 106.67 | 18 | 118 | 638 / 102 |
| Spare | 320 / 320 | 106.67 | 18 | 118 | 638 / 102 |
| Original, both | 89 / 88 | 29.50 | 20 | 118 | 177 / 118 |
| Sustained occupancy | 258 / 260 | 86.33 | 20 | 118 | 187 / 118 |
| Occupancy and repeated ordinary refusals | 282 / 282 | 94.00 | 20 | 118 | 550 / 103 |
| Share 13 | 280 / 240 | 86.67 | 21 | 118 | 520 / 110 |
| Share 14 | 280 / 280 | 93.33 | 20 | 118 | 560 / 118 |

The sweep tries every integer share up to the control share on the designated
mixed traces. It reports the closest achieved busy count and the signed difference,
plus the highest total among shares meeting that trace's gates. With fast B,
the nearest shares for the original, occupancy and repeated-refusal cases are
4, 13 and 14, with differences of +17, −2 and +4 A completions respectively.
B gains nothing. The original cuts A to 28% of control. The stricter experiment
swaps 354 of control's A completions for 278 others. Its 778 A refusals all
happen before lookup. A's attempts per completion rise from 2.10 to 2.38.

With slow B, occupancy alone rescues B but leaves A at 29% of control. Requiring
ordinary refusals still loses 15 B calls. Share 14 serves more of **both** than
that variant. Share 13 protects C in the previous example but loses eight slow B
calls here. These are individual controls, with no single winning fixed share.

### Other costs and limits

- **Balanced traffic.** At the busy rate for both tenants and 40 ms duration,
  control serves 2,684/2,684. Original H=1 and H=2 serve 354 and 598. Sustained
  occupancy alone serves 2,254. Requiring ordinary refusals serves all 2,684.
  At 150 ms for both, that last rule serves 980 against control's 1,120.
- **Arrival and recovery.** With A filling the process, the spare saves B at
  80 ms but loses B at 81 ms. With A throughout 60 s and B from seconds 20 to 40,
  spare alone saves the one lost first B, serving 392/392, at a cost of 131 A
  completions before B joins. Adding the stricter burst rule costs another 237 A
  completions in the mixed interval. The last B confirmation at 39.992841 s
  expires at 40.492841 s. No burst refusals follow expiry. The hard share stays
  active.
- **Workers and ties.** Splitting consecutive pairs across two workers, the
  stricter rule alone matches control at 1,194 A and 118 B. Segregating by tenant
  gives 1,108 A and 118 B under either rule. Neither worker sees a peer in the
  segregated case. The split recovery trace expires peers at 40.390576 and
  40.492841 s. With 64 simultaneous tenants across eight rounds, fixed order lets
  only 28 make progress. Rotating the input order each round lets all 64 progress.
  Both complete 224 calls. The worst refusal run falls from eight to four. Rotation
  changes the offers' tie order, with no scheduler giving anyone a turn.
- **Solo work.** Before a second organization is known, the spare retains
  10,744/11,142 at total 32, 3,182/3,580 at 12 and 398/795 at two. The last two
  miss 95%. With several known at startup and total 32, both serve 6,366. At
  total one, no total bound, a disabled share, or opt-out, every extra rule
  preserves control outcomes, including ordinary refusals.
- **Four phases.** B completes all 294, 293, 293 and 294 offers. The 3,353 invalid
  credentials get simulated sign-in failures. A's two mixed phases deliver
  1,584 and 1,576 under control, 438 and 438 under the original combination,
  and 1,408 and 1,395 under the stricter rule. At total 12, control and the
  stricter rule each give A 594 per phase. A fixed 40 ms duration makes B's
  simulated p99 identical across phases by construction.

### Overhead and decision

In the fast-B mix, `blocked-1` performs 937 extra checks and undoes 255 tentative
grants. At a burst refusal the shortest observed continuous occupancy interval is
241.601 ms and the shortest span of ordinary denials is 196.860 ms. Provisional
state is bounded by shared slots. History holds at most twice as many tenants,
three confirmed grant times and a confirmation time each, plus two denial times
where applicable. The rotating trace peaks at 56 history entries with 35 evictions.

```sh
uv run --frozen python -m tests.support.admission_trial_report --case mixed \
  --policy spare --policy both-1 --policy pressure-1 --policy blocked-1 --cpu
```

One local Python 3.12.12 run measured 4.49, 5.43, 7.41, 7.71 and 9.05 µs of
process CPU per offer for control and those four options, respectively. These
are medians of six whole replays in alternating order. They include event handling,
instrumentation and undo calls. They are machine-dependent and unsuitable for a
service latency claim. The default JSON excludes CPU timing. Two full runs under
`PYTHONHASHSEED=1` and `2` gave byte-identical results across 26 traces.

The spare alone has a narrow benefit for the first arrival at total 32. It cannot
protect a second burst or guarantee progress, and the more complex checks did
not earn a paired trial. A future candidate would need to improve protected work
at comparable useful throughput, keep the existing load checks intact, and show
lower absolute waits at the actual bottleneck. This replay measures no HTTP
responses, accounting writes, thread or pool waits, chain verification, probes
or real stopped-writer behavior. No change to the standard follows.
