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
