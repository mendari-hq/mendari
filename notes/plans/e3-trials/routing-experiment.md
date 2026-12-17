# E3 routing experiment

This test harness covers the [placement and reader experiments](next-latency.md).
The lightweight reader diagnostic has only been checked offline.
The isolation target remains **1.20×**.
The ordinary job, its `NOT_YET_HELD` policy, archived results, admission settings,
CI and production at 0.5.0 are unchanged.

## Offline checks

From the repository root with the project's existing Python 3.12 development
environment active, run the synthetic unit checks in one pytest process.
The exclusions omit three tests that use sockets (four cases), the clean
interpreter subprocess and the real AnyIO dispatch. The new tests use inline
dispatch, synthetic worker labels, stub connections and virtual clocks.

```sh
unset MENDARI_TEST_DATABASE_URL MENDARI_TEST_POOLER_URL MENDARI_LOCK_RATCHET MENDARI_WRITE_PIN MENDARI_ROUND_TRIPS PYTEST_XDIST_WORKER
export PYTHONPATH="$PWD/src:$PWD" UV_OFFLINE=1 PYTEST_ADDOPTS="" RAYON_NUM_THREADS=1
python -m pytest -n0 -p no:cacheprovider --tb=short \
  tests/test_e3_latency*.py tests/test_load_job*.py tests/test_load_diagnostics*.py \
  -k 'not test_a_watch_that_cannot_reach_the_pooler_says_why and not test_a_stream_keys_every_other_decision_and_strangers_sign_in_as_nobody and not test_a_hold_set_and_its_lift_are_two_answers and not test_load_server_can_install_the_fixture_on_a_clean_interpreter and not test_response_header_tracks_the_request_across_anyio_without_an_exporter'
```

## Measurement commands for the operator after integration

Use a separate shell on the isolated synthetic host with the disposable Mendari
database and transaction pooler described in [the existing runbook](load-diagnostics.md).
Use its verified port owners and test environment. Run without coverage.
Keep every report, including invalid trials. The commands below run real services.
The four runs in the loop form one direct, unmirrored 1 ms block.

```sh
out=$(mktemp -d)
printf '%s\n' "$out"
for arm in balanced same-skew segregated skewed
do
  uv run --offline --frozen python -m tests.support.load_job \
    --part orgs --shape two --seconds 60 --baseline tests/baselines/bench_chain.json \
    --routing "$arm" --observe --score --json "$out/$arm.json" \
    || printf 'Inspect the failure for %s\n' "$arm"
done
uv run --offline --frozen python -m tests.support.e3_latency_pair \
  "$out/same-skew.json" "$out/skewed.json" > "$out/pair.json"
```

Create a fresh output directory per block. Rotate the arm order across five
blocks, reverse the pair order on alternating blocks and add `--mirror` to
**all** controlled arms on those blocks. Repeat on the pooled path with
`--pooler`. Repeat the two paths separately with `--shape two-5ms`.
Keep quiet and busy hosts separate. Label invalid reruns separately.

| Shape | Direct C | Pooled C | Client processes per A or stranger stream |
|---|---:|---:|---:|
| `install` (0 ms, natural only) | 195.57 | 196.05 | 2 |
| `two` (1 ms) | 218.54 | 210.00 | 2 |
| `two-5ms` (5 ms) | 70.01 | 69.37 | 1 |

Leave the factor at 1. A and strangers each offer 2C × 16/28. B has one
client offering C/10. The 3 s warm-up and four 15 s phases keep the existing
schedule, including the writer-start gap and trailing offers. Each client's
due ordinal starts at zero and continues across boundaries. Consecutive K/U
pairs stay together. K has a fresh key and U has no key. The same placement
holds for B alone and beside A. Mirroring swaps worker indices 0 and 1.

| `--routing` | A and strangers, workers 0 to 1 | B, workers 0 to 1 |
|---|---:|---:|
| `balanced` | 1 to 1 | 1 to 1 |
| `skewed` | 3 to 1 | 1 to 3 |
| `same-skew` | 3 to 1 | 3 to 1 |
| `segregated` | 1 to 0 | 0 to 1 |

For a meter-off control, remove `--observe` while keeping placement, mirror
and `--score` fixed. For optional caller timings replace `--observe` with
`--wire` in both arms. Use `--routing natural` without `--mirror` for an
unprimed free-caller control. It still echoes placement. Omit all new flags
for the ordinary job. The older `--diagnostics [REGIME]` modes run separately
and keep their previous behavior. Overload remains a separate job.

### Single-worker reader experiment

For a natural, unprimed install run, use the same driver against each
product checkout with `--tree DIR`. Select a fresh output path each time.

```sh
out=$(mktemp -d)
printf '%s\n' "$out"
uv run --offline --frozen python -m tests.support.load_job \
  --part orgs --shape install --seconds 60 --baseline tests/baselines/bench_chain.json \
  --routing natural --wire --score --lightweight --json "$out/install.json"
```

`--lightweight` skips cursor shapes, parameter sizing and row counting.
It retains physical turns, session boundaries, connection tallies and the
lock budget. It works independently of `--wire`, `--observe` and `--score`
on all three shapes. Omit it for full analysis. Keep the same setting in
both arms. The placement comparator rejects mixed settings and treats older
reports without `lightweight` as full. It only compares the two skew arms.

## Reading one report

Look under `parts.orgs.diagnostics`. The new switches work only with
`--part orgs`. Controlled placement and mirroring require two workers.
Natural routing skips priming and checks each actual worker. On install,
only worker 0 can answer. Observation and score enforcement default off. Omitting
`--routing` with another experiment switch selects natural routing. The
driver always computes the experiment score. With `--score` a missed score
also fails the job. Ordinary and harness failures always fail it.

- Controlled runs first drain one unkeyed 200 per tenant on **each** worker.
  `priming` and `limits_by_worker` check four distinct recorded decisions,
  mixed state, zero held work and the effective share (16 at defaults).
  Priming earns no measured progress. Both meter modes require OS confirmation
  of the stop and a check for exit or resumption after the interval. Failed
  priming or stop confirmation produces a failed, aborted report.
- `schedule` reconstructs the whole plan from rate, clients and bounds. A
  single absent, repeated or unexpected offer invalidates the trial. The driver
  checks every client's due ordinal, timestamp, key class and intended worker.
  The server's routing header carries its worker index, observed key presence
  and mixed-state bit. Natural placement has no predicted worker split. See
  `expected_by_worker`, `observed_by_worker`, `clients` and `outside`.
  Separately check at least 95% timely and p99 lag at most 50 ms for each
  client's due and sent cohorts and the whole phase stream.
- Each stream's `schedule` and each phase group include `transport`. See
  `idle_bands` for all sends, `errors` for failures without a full response
  and `errors_by_idle` for both together. `outside_transport` covers sends
  outside the phases. `new` means no open connection to reuse. Idle time
  runs from the previous full read on that caller's connection to this send.
  Bands start at 0, 100 ms, 1 s, 4 s and 5 s. Only closed labels survive,
  with `other` for an unknown error and `unknown` for an absent band. A lost
  reply fails delivery, stays in the offer and status counts, and supplies
  no evidence of worker, key or priming mismatch. No offer is resubmitted.
- With `--routing`, the client checks an idle socket for readability before
  sending the next request. Once the previous reply was fully read, the
  non-pipelined client expects no data. A readable socket, including one
  with a pending end-of-stream, is closed. The client opens a fresh connection
  to the planned worker for that offer. Both operations count toward its
  latency. A close after the check still counts as a failed offer.
  `transport.retired_by_idle` counts the discarded sockets by their previous
  idle time. Their replacements count as `new` in `idle_bands`. The pair
  and placement comparisons require the same `check_idle_socket` setting.
  Reports without the field use the original behavior.
- `phases.PHASE.ROLE.by_worker.W.by_key.KEY` uses the answering worker and
  observed key. `planned_due` counts scheduled offers and `due` counts returned
  offers due there. `carry_in` counts sends due earlier. `sent_after` counts
  offers due here but sent later. `in_flight_at_start` counts earlier sends
  still running. `first` and `longest_refusal_run` use send order within each
  group. Successes count one distinct recorded 200 per logical offer by send
  phase. `completed_in_phase` also requires the full read before the end.
  With the meter off, admissions and refusal causes are unknown.
- Any B non-200 fails, including warm-up, the gap before the stopped writer
  and drain. Each schedule records `outside_statuses` by send time. The pair
  reader withholds attribution if those counts are missing or B was refused.
  Each non-200 scores infinity (nonfinite or absent
  scores appear as JSON null). B's beside p99 and first must each be at most
  1.20× its alone p99. Only stopped B gets beside p99 plus the larger of
  20% of beside and 250 ms. A must finish recorded work during the confirmed
  stop. Keep the 1 s hold limit, per-second lock shares, connection checks,
  chain verification and missing-record count with the trial.

## Attribution and limits

`timing.combined_wait_ms` takes p50, p95 and p99 **after** summing the four
local pool checkouts and both dispatch waits per response. The pair comparator
uses `scored_p99_ns` and `timing.combined_wait_p99_ns` before display rounding.
The ordinary and diagnostic scores apply the inclusive margin to nanoseconds.
Validation and
chain waits are separate. Success timing uses distinct recorded 200s (401s
for strangers). Refusals have separate timing by stage and cause. Each tail
uses its own group's full-read p99 and includes ties.

With `--wire`, the 512-byte timing value also carries a second partition.
Add `timing.wire.tail_mean_ms` to the site tail means within that view only.
The site fields cover checkout, check, entry, statement, finish (commit or
rollback), `write_commit` and `read_transaction`. The last records D5's
opening pipeline with read-only BEGIN, local bounds, SELECT and COMMIT.
The separate checkout check and that pipeline count as two turns in a
successful attempt. The compact header omits zero durations and pads to
the original size. Each pipeline counts once, including client work through
Sync. The E3 hold interval starts when the lock opening answers, including
when that opening uses a pipeline. A rollback after an unsuccessful opening is
counted as finish time. The existing chain durations overlap those
turns and remain in the original view. Worker CPU overlaps wall time.
Caller labels are closed, with unclassified sites under `other`. Compact
durations round down to microseconds, leaving fractions in the residual.
Overflow, missing samples and invalid nesting fail the harness. No extra
queries, request ids, bodies or SQL text are needed for these timings.

The offline pair command takes **same-skew first**. It compares unrounded
beside A recorded 200s/s against that reference for K and U independently.
Both must be positive and within 5% inclusive. It reports the rates and
differences even when attribution is withheld. Exit 1 means withheld,
including meter-off pairs with unknown waits. Exit 2 means unreadable or
incomplete input. Exit 0 means a comparison was possible. Inspect
`both_lower` for the result. An isolation miss is still a failed isolation
score even when the pair is comparable.

The operator checks host conditions and retains every original report.
Require lower absolute B beside p99 **and** lower combined-wait p99 in at
least four of five matched blocks per path, including mirrored workers,
before further study. Never pool percentiles across runs or treat a single
pair as qualification. Short 5 ms cells can have very few observations.
These hooks cannot separate network, pooler, remote execution and scheduling
within a turn. Observer overhead, real process delivery, database timing and
the actual stop remain unmeasured here.

## Repeated placement screen

For a full screen use one new directory per database path and delay.
The [reader](../../../tests/support/e3_placement.py) expects one JSON
report per invocation named `{block}-{position}-{arm}.json`. Number both
from one, for example `1-1-same-skew.json`. Keep summaries outside the
directory. The following order puts every arm in each position once in
the first four blocks. Use `--observe --score` for all twenty. The
worker numbers and the order of the two main arms change together.

| Block | Mirror | First | Second | Third | Fourth |
| --- | --- | --- | --- | --- | --- |
| 1 | no | same-skew | skewed | balanced | segregated |
| 2 | yes | skewed | same-skew | segregated | balanced |
| 3 | no | balanced | segregated | same-skew | skewed |
| 4 | yes | segregated | balanced | skewed | same-skew |
| 5 | no | balanced | same-skew | skewed | segregated |

Run `uv run --offline --frozen python -m tests.support.e3_placement "$out"`
from the checkout. Exit 2 indicates a wrong inventory or incompatible
conditions. Exit 1 keeps the result but withholds the comparison when
one or more blocks lack evidence, including when A's useful rates
differ by more than 5% in either class. A recorded abort stays in the
denominator. Exit 0 means all five blocks are comparable. The JSON
keeps each trial's SHA-256 over sorted compact JSON, failures and raw
nanoseconds. The `further_study` flag requires both metrics to decrease
in at least four of five matched pairs on that path. Check both paths.
The `isolation_passes` count uses the original 1.20× bound independently.
None of the flags qualifies a deployment. Keep controls with wire timing
or the observer off in different directories.

## First direct pair

The [first pair](results/placement-first-pair.json) at `32054a08` used two
workers, direct Postgres and 1 ms of delay. Both arms recorded the four
priming requests, confirmed the stop and verified the chain. Neither passed
the delivery or isolation check. The table uses milliseconds and rounds
only for display.

| Placement | B confirmed / offered | Solo p99 | 1.20× limit | Beside p99 | First beside |
|---|---:|---:|---:|---:|---:|
| Same skew | 1,590 / 1,596 | 73.886 | 88.663 | 478.983 | 170.609 |
| Opposite skew | 1,587 / 1,596 | 192.019 | 230.423 | 596.114 | 59.219 |

Six and nine B requests respectively ended in transport errors, including
three outside the scored phases in each arm. A's keyed and unkeyed useful
rates decreased by 6.82% and 13.94%. Both exceeded the 5% matching tolerance.
The comparison therefore withholds attribution. This is one failed pair on
a shared machine. It supplies no basis for changing the serving defaults.

## Four routing comparisons on the 0.5.2 tag

The [observations from 16 December 2026](results/placement-2026-12-16.json)
cover the original direct pair and all 80 subsequent trials. The application
was `78deca90` throughout. The original pair lost 656 responses, all on
connections that had been idle for at least five seconds, the server's
keep-alive timeout. Neither run qualified for comparison. Both verified the
chain and recorded every successful decision.

Driver `49e19b1b` checked the idle socket before sending. In 80 runs it
retired 13,012 sockets and confirmed all 797,000 scheduled requests,
including warm-up, gap, drain and the stranger stream. Priming is accounted
for separately. Every run confirmed the writer stop, verified the chain and
reported zero unrecorded successes. All 80 passed the delivery checks.

We ran the five blocks above for each path on a shared 10-core Apple
silicon Mac with 16 GiB of memory. The clients and two servers used
Python 3.12.12. PostgreSQL 16.16 and transaction-mode PgBouncer 1.26.1
ran in disposable local containers. The driver used the local benchmark
capacity, four 15-second phases, `--observe --score` and `--tree` pointing
to the unmodified tag. The offered rate changes with the path. Comparing
the two delay settings cannot isolate the effect of delay.

Each latency cell below gives B's solo and beside p99 in milliseconds.
The last two columns give A's recorded successes per second beside B,
keyed and unkeyed combined. Each number is a median of five per-run
values. The matched comparison still checks the two classes separately.

| Database and delay | Balanced B | Separate workers B | Balanced A | Separate workers A |
| --- | ---: | ---: | ---: | ---: |
| Direct 1 ms | 66.0 → 191.7 | 62.9 → 45.7 | 195.5 | 132.1 |
| Pooled 1 ms | 68.5 → 185.5 | 66.8 → 48.1 | 195.6 | 131.9 |
| Direct 5 ms | 191.9 → 173.3 | 191.8 → 154.4 | 80.1 | 61.9 |
| Pooled 5 ms | 199.4 → 174.1 | 195.7 → 153.1 | 79.3 | 61.6 |

Only 30 of 80 runs met both latency limits. Separate workers passed all
20 times, with less useful work for A on every path. Balanced routing
passed all ten 5 ms runs and neither set of 1 ms runs. Neither skewed
placement met both latency limits in any run. Only five of 20 block
pairs matched A's keyed and unkeyed throughput within 5%. All five had
lower B p99 and combined wait with opposite skew. No path met the
five-pair comparison rule. Keep the defaults and the isolation target
unchanged. The next comparison needs equal useful rates in both classes.

## Comparing the same amount of completed work

The [follow-up plan](results/matched-plan-2026-12-16.json) fixed 40 runs
before measurement. The [results](results/matched-rates-2026-12-16.json)
cover all 20 pairs. The product was still the unmodified `v0.5.2` tag.
The driver's tree is the one merged in [#509](https://github.com/mendari-hq/mendari/pull/509).
The separate release suite was idle for these measurements on the shared Mac.
PostgreSQL 16.16 used synchronous commit, fsync and full-page writes. The
pooled path used transaction-mode PgBouncer 1.26.1.

This is a lower-rate diagnostic. It cannot qualify the full-rate screen.
In each of the four previous screens, take the smallest observed success
rate for either busy-tenant key class in either skew arm across all five
blocks. Divide twice that minimum by the original combined offer rate,
then round down to an eighth. The factors were 0.625 at 1 ms and 0.875
at 5 ms on both paths. This keeps the same number of client processes.

Use the measurement command above with `--tree` pointing at the tag and
the corresponding `--factor`. Run only the two skew arms, in the order and
orientation specified in the plan. A and the stranger stream both use
the factor. B still offers C/10. Each pair uses the
[original comparison](../../../tests/support/e3_latency_pair.py), including a
5% match separately for keyed and unkeyed successes and the 1.20× bound
on B's first response and p99. Count each phase's p99 separately.

All 286,520 scheduled requests were accounted for. All 40 chains verified,
with zero missing successful decisions. Every pair matched in both key
classes. The largest difference was 0.191% rounded up. Each latency entry
is the median of five per-run p99 values in milliseconds for the smaller
tenant B alongside A. Same and opposite describe whether the tenants
send most requests to the same worker or to different workers.

| Path | A offered/s | Same worker | Opposite worker | Opposite lowered both B latency and combined wait |
| --- | ---: | ---: | ---: | ---: |
| Direct, 1 ms | 156.10 | 78.44 | 60.78 | 5 of 5 |
| Pooler, 1 ms | 150.00 | 67.97 | 67.48 | 3 of 5 |
| Direct, 5 ms | 70.01 | 193.42 | 163.88 | 5 of 5 |
| Pooler, 5 ms | 69.37 | 164.89 | 199.54 | 0 of 5 |

Thirty-six runs met both latency limits. All four misses were in the
same-worker arm at 1 ms. Opposite placement lowered the median wait on
direct connections, but at 5 ms through the pooler it rose from 40.26
to 50.67 ms. Keep the routing defaults. The two paths do not support a
single placement rule, and the full-pressure isolation target remains open.
