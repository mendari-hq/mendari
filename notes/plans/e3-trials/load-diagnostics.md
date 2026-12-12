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
