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
