# E3 · Adaptive admission on the disposable worker

The single-worker trial at `6e6f1e59` missed the sparse latency target
on both database paths. [Row 5](../../../docs/engineering-standard.md)
stays open. The [earlier analysis](next-latency.md)
found substantial costs outside checkout and a loss of busy keyed work at a
fixed share of two. This experiment asks whether allowing more work between
overlaps can recover useful completions without losing sparse latency.

## Integration for the trial owner

The [trial server](../../../tests/support/e3_latency_server.py) runs the
hook after the wire meter and before the worker constructs its app. The
product imports none of the trial code. The adapter
does nothing without the explicit setting. The driver strips inherited
`MENDARI_` variables, so pass the setting through the driver's `--setting`.
Use the existing synthetic database procedure and a fresh output file per run.

```sh
out=$(mktemp -d)
uv run --offline --frozen python -m tests.support.load_job \
  --part orgs --shape install --seconds 60 --baseline tests/baselines/bench_chain.json \
  --routing natural --wire --score --lightweight \
  --setting MENDARI_TEST_E3_PRESSURE=1 --json "$out/pressure-direct.json"
```

Add `--pooler` for the pooled path. Omit the setting for a matched shipping
control. The server can check wire and lightweight mode only. Keep natural
routing and scoring in the driver. Controlled routing compares immutable
priming metadata and is outside this trial.

## The rule

- [The adapter](../../../tests/support/e3_pressure.py) delegates every physical
  slot and hard share check to [ModelWork](../../../src/mendari/server/capacity.py).
  One reentrant lock covers a grant and any immediate rollback. Unbounded work,
  disabled shares and fewer than two shared slots keep the original class. Kept
  CDS slots still count toward the hard share. Hook overflow uses shared slots.
- Only the existing seen-key hint can provisionally attribute a reservation.
  A matching claim retains the provisional decision after the ordinary share
  check. A changed or absent hint gets a fresh check for the verified organization.
  Only a passed guard with a shared slot confirms history. Replay, cancellation,
  failed sign-in and rate refusal leave no start. Date demand at grant time,
  keeping the three newest timestamps even if sign-ins finish out of order.
- Use the existing session listener for the credential reader and rate counter
  during the guard. Either a wait to first send of at least **0.5 ms** or full
  session wall time of at least **4 ms** gives one slow vote per confirmed
  request. Both include client overhead. Key-specific lookups and reservations,
  purge, writer and provider timings cast no votes.
- A vote counts toward contention only when another organization has confirmed
  local work at guard completion. Require distinct slow overlaps for the same
  observer spanning at least **25 ms**. A gap of **250 ms** resets the series.
  One long sparse call cannot renew its own vote. A caller cannot use its own
  votes to restrict itself.
- A new shared request faces a soft limit only after three confirmed grants to
  its organization within **100 ms** and sustained pressure observed by a
  different organization within **250 ms**. Allow two local requests for that
  caller while a confirmed peer is doing local work, three between overlaps.
  These are experimental parameters. A refusal gives back the tentative grant
  before the guard charges limits. It uses the existing 503 and Retry-After path.
  No queue, additional attempts, SQL, headers or changes to the offer or score.
- Local occupancy includes reservations and signed-in work. Each actual
  `http._post_once` suspends only that request's local and confirmed occupancy.
  Its physical slot and hard share remain held. Restore occupancy in `finally`
  even above target or on timeout. The guard drains the running thread before
  release. The clock never expires an in-flight grant.

Live state is bounded by shared slots. Keep at most twice that many organization
histories and the two most recent distinct pressure witnesses. Ages are checked
on use, with the upper bound excluded. Eviction can only relax the experiment.
No identifier is exported by the adapter.

## Read the raw evidence

Look for `parts.orgs.diagnostics.limits_by_worker[0].pressure`. Without it the
candidate was not active. These cumulative counters run from startup through
the driver's during-stop snapshot, including warm-up and the gap, excluding
later drain. They are not phase totals.

| Field | Count |
|---|---|
| `confirmed`, `readers`, `counters` | Passed shared guards and those observing each common site |
| `reader_wait`, `counter_wait`, `reader_wall`, `counter_wall` | Guards over each threshold, possibly overlapping |
| `slow`, `slow_overlap`, `sustained` | Slow guards, those with another active organization, and qualifying votes including renewals |
| `providers` | Transport attempts excluded from local occupancy |
| `shed_reserve`, `shed_claim`, `shed_take` | New pressure refusals at each boundary |
| `at_two`, `at_three` | The same refusals grouped by soft target |

The security event and shed counter use `org_pressure`. The unchanged wire
vocabulary labels these refusals `other` at their actual stage. Do not assign
all `other` responses to this cause. Keep every raw driver result, including
failure flags and null scores. Compare distinct recorded completions and
refusals separately by phase and key class. Require the existing
[offer, first-answer, p99 and stop checks](routing-experiment.md).

The [offline controls](../../../tests/test_e3_pressure.py) use synthetic times
and an in-memory guard. They cannot establish a throughput gain or an isolation
pass. Overlap at guard completion is a proxy for shared database contention.
Local time also includes dispatch and other non-provider work. Slow starts can
precede the first pressure signal, returning provider calls can exceed the soft
target, and a peer's last vote can restrict work briefly after it leaves. There
is no guarantee across workers or of a slot for every third caller.

## Measured outcomes on December 13

The [thirteen local observations](results/reader-pressure-2026-12-13.jsonl)
include the source revision, offer accounting, worker settings, whole-report
SHA-256, host load at either end, phase counts and failure flags. The
pre-pipeline comparison with different driver and checkout revisions was
excluded. Each observation used natural routing, one worker, lightweight
wire instrumentation, the installation shape and no added network delay.
Organization A sent the busy stream. Organization B sent the sparse stream. Times below
are milliseconds. The A columns count successful completions inside the
15-second overlap, separately for keyed and ordinary work.

| Path and arm, in execution order | A keyed | A ordinary | B solo p99 | B limit | B first | B p99 | B p99 after subtracting reader and counter waits |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct control | 557 | 593 | 78.37 | 94.05 | 157.27 | 414.00 | 207.11 |
| Direct pressure | 777 | 714 | 61.01 | 73.21 | 159.18 | 252.52 | 137.51 |
| Pooled pressure | 603 | 598 | 69.91 | 83.89 | 17.50 | 401.23 | 201.95 |
| Pooled control | 520 | 505 | 90.48 | 108.57 | 25.81 | 672.30 | 328.38 |

All four arms confirmed the planned offers and the stop. No B refusal was
observed. Each chain verified with zero missing records. The pressure
adapter refused 2,810 provisional reservations on direct Postgres and
1,447 on PgBouncer. Even subtracting all reader and counter waits from
each B response, holding the other durations fixed, leaves the 99th
percentile above the limit. A fairer handoff alone cannot close that gap
under this assumption.

At `ccb23c3e`, a fixed share of two met the B limits in both observations,
but direct A keyed completions fell from 693 at the default to 509, while
ordinary completions rose from 700 to 1,110. A share of three missed the
B p99 on both paths. At `ceac2e53` a repeat of three passed on the pooler
and refused two B requests on the direct path. Never average those away.

These comparisons used a shared development host with changing load,
including a serial compatibility run during the pressure measurements.
They do not establish a causal latency improvement or a stable throughput
floor. Keep the shipping defaults. The next measurement needs an isolated
host, matched busy completions by key class, and deliberate variation of
arrival order before choosing a local concurrency limit. Keep the original
offers and 1.20× target throughout.
