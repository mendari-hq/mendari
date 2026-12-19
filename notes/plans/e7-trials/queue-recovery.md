# SQLite review queue at one million events

**The queue returned the expected data. The empty and small organizations
missed the proposed latency target.** This is a diagnostic on a shared
machine. Statement 14 remains open. What most likely ended the first run's
queue worker is in [the qualifying run](../e7-qualifying-run.md#what-the-queue-stages-failure-was).

## Which run produced each result

The [first run](engine-1m-41-sqlite-queue-failure.json) completed two
identical logical builds, full verification, purge, checkpoint verification
and export. Its queue worker failed without recording an exception type.
The run never reached the decision benchmark or interrupted purge. Its
initial full verification took 209.875 seconds and checked 396,130 notes.
Both offline verifiers accepted 1,000,002 leaves.

The [100,000-event comparison](engineering-100k.md#sqlite-queue-follow-up)
then checked a change to the SQLite query at `edf2568a`. At one million
events the new run stopped during the seed stage. It left a closed synthetic
SQLite file and the independently generated queue order. The file had no
WAL, shared-memory or journal sidecar.

The [isolated queue result](engine-1m-41-sqlite-queue.json) uses a private
copy of that file. Its SHA-256 identifies the file alone. The earlier
two-build digest covers an entire logical manifest. The interrupted run
has no complete manifest or build timings. Its measurements cannot be
combined with the earlier run to claim a successful full trial.

## What the worker checked

1. Check the copy's 1,000,000 events, 1,000,002 log leaves, the signature
   of the checkpoint at event 429,246, the last event's time against the
   fixture clock and the 100,000 pending reviews. Hash the ordered witness.
2. Use the original [scale driver](../../../tests/support/bench_data.py)
   to make another private database for the queue worker. Run with a
   2,048 MiB worker limit, 12,288 MiB of scratch space, a 24,576 MiB disk
   reserve and a 3,600 second deadline. The worker permits only loopback.
3. Check all 90 [HTTP samples](../../../tests/support/bench_data_http.py)
   against the witness, including order, counts, visibility, actions,
   drafts and feedback. Separately check the default page, 500-row cap,
   summary and a deep page at offset 79,950. Match the complete multiset
   of 1,000 audited reads to the requests that actually disclosed inputs.
4. Integrate the 1,000 new events. Verify all 1,001,000 events, 1,001,002
   leaves and 396,130 notes, with zero unchecked notes and no stop-order
   findings. The [saved-result test](../../../tests/test_bench_scale.py)
   applies the ordinary queue checks and requires the complete-run
   validator to refuse this partial evidence.

## Timings

Each organization has 30 timed requests, split between viewer and reviewer,
with five requests each for no filter, a common agent and a missing agent.
The timed page limit was 50. The worker used 119.36 MiB at peak. The host's
one-minute load rose from 22.4 to 50.7 on ten cores during the run. Each
maximum is a single observation. Five samples per combination cannot
establish a production p99.

| Organization | Sum of request times | Slowest sample |
|---|---:|---:|
| Largest | 0.821 s | 205.8 ms |
| Small | 90.813 s | 6,165.6 ms |
| Empty | 332.254 s | 20,747.3 ms |

The deep read took 13.59 seconds. The worker spent 408.94 seconds verifying
the changed chain and 943.21 seconds in total. The proposed limits are
500 ms for each first-page p99 and 300 seconds for the full verification
at this size on the specified runner. This host did not meet the runner
conditions. Both the latency gap and the failed original run remain visible.

The current SQLite queue index starts with status and priority. The agent
index starts with the agent ID. Neither can seek directly to an organization.
The empty organization can therefore require many unrelated rows to be
examined before returning an empty page.

## Private index comparison

The [SQL measurements](queue-index-diagnostic.json) used a disposable copy
of that same closed database. The product schema, writer and reader are
unchanged. All three plans returned identical complete rows and current
feedback counts on twelve pages. The ordered witness separately checked
the IDs, organizations, agents, priorities and ratings. Nine pages cover
the three organizations crossed with the three filters at limit 50. The
others cover limits 100 and 500 and a deep page of 50 at offset 79,950.

The following times are milliseconds for a single SQL observation per
plan, including materializing rows. The HTTP, application, input audit,
log integration and verification costs are outside these timings.

| Page | Existing query | Organization index | Both indexes |
|---|---:|---:|---:|
| Empty, no filter | 19,273.227 | 0.572 | 0.349 |
| Empty, common agent | 18,257.664 | 0.099 | 0.129 |
| Small, no filter | 5,319.214 | 51.413 | 27.689 |
| Small, common agent | 5,322.478 | 1.238 | 0.836 |
| Largest, missing agent | 0.302 | 18,118.954 | 1.029 |
| Largest, common agent | 12.247 | 9.368 | 9.498 |
| Largest, deep read | 19,985.375 | 19.757 | 41.275 |

The organization index alone made the missing-agent case much worse
when forced for that filtered read. The existing query can rule out the
missing agent first. With both indexes the filter sought directly to
the organization and agent. The existing empty unfiltered query fired
16,125 SQLite progress callbacks at 100 virtual machine instructions per
callback. Both indexed versions completed in fewer than 100 instructions.
In the saved record `steps_per_100` counts those callbacks.

### Method and cost

Use only a fresh private copy of the same synthetic cut. The initial
plan calls [the existing pending-page query](../../../src/mendari/core/audit/_decisions.py)
with an organization, optional agent, pending status, limit and offset.
The next plan adds `trial_owner`. The final plan also adds
`trial_owner_agent`. The exact statements and query plans are in the
measurements. Each partial index includes only pending rows and orders
by organization, optionally agent, then the existing priority expression,
creation time and decision ID.

For the two alternatives, use the same columns and feedback subqueries
from `_WITH_RATINGS`. Force the tested index with `INDEXED BY`, retain
the organization and optional agent predicates, use the literal
`review_status = 'pending'` and apply the exact priority order, limit and
offset. Run each group in a read transaction. Compare complete ordered
rows to the first plan before retaining timings. Every indexed read avoided
a temporary sort. No application opened the altered catalog.

The first index took 16.57 seconds to build and added 8,372,224 bytes.
The second took 17.48 seconds and added 9,728,000 bytes. Each build was
followed by a WAL checkpoint outside the timed interval. Plan order was
fixed, shared-host load varied and cache state was uncontrolled. The
measurements support testing both access paths in a future compatible
layout. They leave write cost, migration, rollback, concurrent readers,
Postgres and end-to-end service timing unmeasured.

## Reading the same pages through the compatible engine

The [real reader comparison](queue-layout-reader.json) at `6e2e55ff`
covers the same 12 pages with the complete SQLite catalog checked on
each open. It includes the original closed database digest, the separate
queue witness digest, the two exact index definitions, every SELECT and
its bound values, query plans, ordered ID hashes and hashes of all
returned fields. All pages matched on order and complete content. The
[regression test](../../../tests/test_queue_layout_trial.py) also changes
latency without changing any ID and requires the comparison to fail.

Each indexed page used one statement with an organization prefix. Agent
filters included the agent prefix. None used a temporary sort. Timings
include opening the read transaction and projecting the returned records.
They exclude plan collection, hashing and HTTP. Each cell is one read
in milliseconds on a shared development machine, original layout first.

| Page | Original | Prepared |
| --- | ---: | ---: |
| Empty organization, common agent | 15,973.43 | 1.33 |
| Small organization, common agent | 3,505.89 | 6.69 |
| Busy organization, offset 79,950 | 16,703.29 | 24.50 |
| Busy organization, 500 rows | 164.57 | 242.99 |

The capped page was slower in this observation. Cache state and host
load were uncontrolled. No p99, production speedup or safe expansion
follows from the sample. The previous HTTP report predates per-request
audit reconciliation. Both that check and a representative service run
remain necessary at the intended sizes.

To repeat, supply the directory containing the exact closed seed and
its original ordered witness. The [driver](../../../tests/support/queue_layout_trial.py)
checks the saved fingerprints, creates a private copy under resource
limits, checks the original again, and removes only its private scratch.
It never installs an index on the source. A fresh build has a different
physical digest and needs a separately recorded comparison.

```sh
python -m tests.support.queue_layout_trial "$CLOSED_SYNTHETIC_SEED"
```
