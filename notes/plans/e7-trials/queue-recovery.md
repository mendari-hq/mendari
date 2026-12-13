# SQLite review queue at one million events

**The queue returned the expected data. The empty and small organizations
missed the proposed latency target.** This is a diagnostic on a shared
machine. Statement 14 remains open.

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
