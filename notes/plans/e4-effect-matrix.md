# E4 application effect commits

The [transport matrix](e4-transport-matrix.md) covers loss on the way to the
application and while reading its answer. This slice interrupts the database
transaction that publishes the requested result. It uses the [ADR-0037
contract](../../docs/decisions/ADR-0037-the-retry-contract.md) and the
[operation gates](e4-replay-completion.md#gates-for-each-operation) at local
integration `fd1c3ea2`. The Postgres checks at `d7ce3c0a` use the same
business observations and account for the different write boundary.

## Reproduce on synthetic SQLite

Run from the checkout root with the project's test dependencies installed.
Use one pytest process. Each interruption gets a fresh temporary directory
and database. The engine runs in Starlette's test client. The EHR, agent
service and remote registry use in-process fixtures. A network attempt fails
the test.

```sh
unset MENDARI_TEST_DATABASE_URL MENDARI_TEST_POOLER_URL MENDARI_WRITE_PIN MENDARI_LOCK_RATCHET
unset MENDARI_RETRY_EFFECTS
export PYTHONPATH=src
python -m pytest -n 0 -p no:cacheprovider tests/test_retry_effects.py
MENDARI_RETRY_EFFECTS=all python -m pytest -n 0 -p no:cacheprovider tests/test_retry_effects.py
```

The default exercises decisions, CDS, one nonfinal job step and namespace
registration, plus the controls below. To diagnose individual methods, give
their public names, for example `MENDARI_RETRY_EFFECTS=complete_upload,pull_agent`.
Only `all` requests complete coverage. Filtering that run leaves an explicit
failure with the missing methods and boundaries. Do not distribute the
accounting fixture across pytest workers.

## Direct and pooled Postgres

With the project’s disposable Postgres and PgBouncer fixtures configured,
run the same inventory separately through each connection. Use a pinned
local test server and the test database settings from the contributor guide.

```sh
MENDARI_RETRY_EFFECTS=all MENDARI_RETRY_BACKEND=postgres python -m pytest -n0 tests/test_retry_effects.py
MENDARI_RETRY_EFFECTS=all MENDARI_RETRY_BACKEND=pooler python -m pytest -n0 tests/test_retry_effects.py
```

Both runs passed 152 tests, including the 136 required interruptions and
two additional checks of the Postgres boundary. Direct took 255.21 seconds
and transaction pooling took 278.03 seconds on the shared test host.
The SQLite and Postgres counts below describe the same 68 operations.

## Observations on 2026-12-13 UTC

The one-process run exercised every keyed public method at both boundaries.
The [test module](../../tests/test_retry_effects.py) counts a method only
after its application checks succeed. Its full-run ledger covers **136
cuts across 68 methods**, with zero missing or inconclusive entries. The
six extra cuts below and eight controls bring the full run to **150 tests**.
The default selection passed **22 tests** in 20.98 seconds. Appending
`tests/test_retry_transport_matrix.py` to the full command ran the 150
application tests and controls with the 748 transport tests in one
process. All **898 passed** in 115.44 seconds. These are local test
durations, with no throughput measurement. A deliberately filtered
`all` run with just the namespace claim's before-cut failed and named
all 135 missing entries.

| Primary methods | Methods | Before and after cuts |
| --- | ---: | ---: |
| In-write key, including 13 registry methods | 51 | 102 |
| Reservation before work | 16 | 32 |
| CDS with an explicit SDK key | 1 | 2 |

At the before-cut the 51 in-write operations and a new access request
left no request key. Evaluation released its key. Fourteen operations
retained live reservations, including the unfinished CDS hook. The
nonfinal job recovered by resubmitting the same save within the request.
All 68 after-cuts left the selected result committed. The next public
call returned a replay, including all nine bodyless 204 responses.

The extra trials cut both sides of the first CDS child, the final child
after a returned partial response, and a key-only notice acknowledgement.
For SMART the recorded fixture traffic was two service calls with one
upstream key after rollback and one call after a committed loss. The
ledger counted the actual attempts. A completed retry made no additional
service or EHR request.

## What counts

The [executable inventory](../../tests/support/retry_effects.py) joins each
business observation to a public method, HTTP verb, route template and
expected status from the independent SDK cases. The tests require exact
agreement with both `OPERATIONS` and the keyed, in-write and derived rows of
`ROUTES`. Each trial calls that public method with a saved key. The relay
checks the actual method and template, key, concrete URL, body bytes, media
type and status. The [application fixtures](../../tests/support/retry_effects_app.py)
reuse the contract recipes, two-order hook, Backend Services keys and
registry administration fixtures. The pull client verifies a signed archive
from a second in-process registry.

1. Finish setup and snapshot the database. Inspect the actual `commit_with`
   plan, including the chain insert staged by the session. Match the target
   key table, the scoped hash of the submitted key, the operation in the
   insert or ownership predicate, the state and status transition and the
   expected guarded business row or ordered event group. A reservation,
   binding update, first-sight deployment, content staging or cleanup cannot
   select that commit.
2. Install `db.commit.before` or `db.commit.after` only inside that invocation.
   Require one interruption, an unfenced session and the expected committed
   flag. At the first point SQLite has applied the writes, so the observer
   requires exact counts and the exception rolls them back. Postgres has yet
   to send its pipeline, so counts must be absent there. At the second point
   both backends require exact counts and the writes survive the lost reply.
3. Read durable progress outside the writer. Check the exact event sequence,
   business count or state transition, and the presence or absence of the
   selected event hashes. When a reservation remains live, first require a
   real 409 with a bounded retry delay and unchanged progress. Move only
   the observed owner's lease to zero in the temporary database, leaving
   the operation lifetime intact. A takeover must advance generation and
   replace the owner.
4. Resend the same request, requiring a new answer for outstanding work or
   a replay for a completed operation. Send again and require a replay
   with unchanged business rows, key rows, event hashes and usage. The
   [reply checks](../../tests/support/retry_effects_replies.py) compare
   returned identities and fields with stored results, enforce empty 204
   responses, and check withheld one-time fields and other omissions.
   Verify the engine chain, and the registry chain for registry writes.

## Cases where the distinction matters

| Case | Required observation |
| --- | --- |
| Decision, FHIR and SMART | The keyed decision and its creation event share a commit. The synthetic encrypted store's first hash epoch belongs to that commit. The deployment event is a separate earlier write. |
| CDS | Cut the final order of a two-order request and separately cut the first order. Also begin with an actual partial response and warning, then cut the resumed final order. Check each ordinal, original IDs, surviving prefix, ordered cards, suggestions and targets. |
| Advance | Set the local slice limit to one case. Match the save of lines, latencies and progress. A known pre-commit busy error lets the application retry the save in the same request. A post-commit interruption loses the reply. The job remains running at one case with no report. |
| Uploads and store | Check the unchained upload and part, including exact bytes. Completion commits both consumption and the version. Its two reservations have separate owners. A later cleanup is independent. Check one dataset, job, proposal, draft or administrative transition as applicable. |
| Version tests | The final write publishes only the aggregate receipt. Independently observe the completed test execution and compare its counts with the replay while requiring the case arrays to remain unavailable. |
| Notice | The ordinary case records the acknowledgement. A separate already-acknowledged request writes only its key. Both must leave exactly one acknowledgement for that person and version. |
| Registry | All 13 administration methods use the registry key table and expected private and public events. The engine key table remains empty. |

The negative controls reject invalid counts, fences, missed cuts, duplicates,
a job claim in place of progress and a wrong decision ID. The identity checks
cover both a fresh answer after rollback and two consistently wrong replays.
The wrong-event control sends a real request that succeeds and still requires
the observer to report a missed cut.

## Two application instances

The [saved results](e4-trials/integration.json) at `adde997d` use the
CI retry workload, seed 4, the synthetic actions agent and a 10% drop
probability on keyed requests. Requests include retries and reads. Each
simulated crash replaces one application instance between reservation and
recording. The other instance uses the same database.

| Database | Requests | Dropped before / after | Decisions asked / recorded | Client starts / acknowledgements | Recoveries in seconds |
|---|---:|---:|---:|---:|---|
| SQLite | 10,004 | 474 / 509 | 1,783 / 1,783 | 711 / 711 | 27.61, 27.75, 29.04 |
| Postgres | 2,004 | 87 / 105 | 365 / 365 | 136 / 136 | 27.49, 27.91 |

Both runs reported zero duplicates, repeated effects, starts after a stop
or refused traces. The Postgres run checked 644 release tokens. SQLite
ran with signing disabled. Independent review reproduced a false pass by
acknowledging a receipt without storing it. These initial counts cannot
prove that each receipt survived. The [saved-run test](../../tests/test_retries_job.py)
explicitly withholds that conclusion from the initial reports. The SDK
requires a [fresh judgment before execution](e4-transport-matrix.md#recovering-an-answer-and-running-an-effect).

### Durable receipt reconciliation

At `284c3b6c` the [revised workload](../../tests/support/retries_job.py)
matches each observed online effect to its start and one later
`action.effected` in chain order, by decision, action, start and outcome.
It rejects duplicates, absent and misplaced receipts, even when the
reported totals match. The missing-write counterexample failed on both
databases before the correction. The [new measurements](e4-trials/receipts.json)
use the same seed, fixture, drop probability and requested crash counts.

| Database | Requests | Dropped before / after | Decisions asked / recorded | Durable starts / receipts | Recoveries in seconds |
|---|---:|---:|---:|---:|---|
| SQLite | 10,004 | 474 / 509 | 1,803 / 1,803 | 684 / 684 | 29.27, 27.62, 27.47 |
| Postgres | 2,002 | 87 / 104 | 354 / 354 | 147 / 147 | 27.61, 27.70 |

All 831 starts matched both the runner and the stored receipt. There
were zero duplicates, repeated online effects, protocol violations,
starts beyond a stop or receipt mismatches. The Postgres run checked
648 tokens. Both runs replaced instances within the same process.
The [separate worker exit cases](e4-runner-exit.md) stop real processes
at the reservation, provider, action start, external effect and receipt
boundaries. All six scenarios passed on SQLite, direct Postgres and
PgBouncer at `abc79b4f`.

### Callbacks as well as receipts

Those 831 stored receipts leave a separate question. A test double could
skip the callback and report an outcome anyway. The workload now requires
one observed callback per online action ID as well as a matching start,
later receipt and client acknowledgement. Skipping the callback fails this
check even when the other three observations agree.

The [observations at `10d24667`](e4-trials/callbacks.json) used the same
two-instance workload on a shared development machine. They measure
correctness with synthetic in-process effects.

| Database | Requests | Dropped before / after | Decisions asked / recorded | Matched starts, callbacks and receipts | Recoveries in seconds |
|---|---:|---:|---:|---:|---|
| SQLite | 10,009 | 474 / 509 | 1,771 / 1,771 | 720 | 27.83, 27.82, 27.48 |
| Postgres | 2,004 | 87 / 105 | 332 / 332 | 166 | 27.62, 28.08 |

Both runs reported zero mismatches, duplicate decisions, repeated online
effects, starts after a stop and rejected traces. Postgres checked 664 tokens.
The [real process exits](e4-process-loss.md) and [0.5.0 overlap
trial](e4-predecessor.md) measure separate risks. Stop all old writers before
cutover. A process can still die before recording external work.

## Losing the database reply

At `067c4af6` the [lost-reply check](../../tests/test_retry_commit_loss.py)
and [outcome tests](../../tests/test_retry_outcomes.py) added four cases for
each operation to the two original application interruptions. The
[observer](../../tests/support/retry_outcomes.py) selects the guarded
business write. It waits for a separate connection to see the terminal
transaction ID and shuts the disposable writer connection before the
driver reads its result. The fixture installs a deferred constraint in its
disposable schema before the request. It fires on the selected operation's
first transition to committed, including an insert already in that state.
A sequence keeps the one refusal spent through rollback. The test then
removes the fixture objects. For the two unknown cases
it withholds the driver's outcome lookup. The independent observation
is still mandatory.

The earlier fixture created a temporary table and inserted two rows inside
the measured transaction. The [guarded hold regression](../../tests/test_retry_outcomes.py)
observed three statements on the first attempt and one on retry. Moving the
fault setup outside the request restored one on each. The keyed agent hold
in this workload measured 813 parameter bytes both before and after that
change. The prior maximum was 747 with a 64-byte tolerance. Only the
observed byte maximum changes. The 29-parameter ceiling, tolerance and
one-statement limit remain in force.

| Independent observation | What the application can establish | Required result |
|---|---|---|
| Committed | The transaction committed, write counts lost | Recover the guarded result, then compare the receipt and business state. |
| Aborted | The transaction aborted | Permit retry and verify exactly one final effect. |
| Committed | Lookup unavailable | Preserve the original effect. The next request returns its replay. |
| Aborted | Lookup unavailable | Reconcile the remaining reservation. Preserve a still-held job slice even after the operation lease expires. |

The earlier check expected the job to advance in the last case.
The actual job lease was still live. Its successor must report the hold
and zero progress. The test now blocks a second dispatch and verifies the
original job, usage, chain and repeated observation. An aborted SMART
write with unknown outcome can leave two sends under one upstream key
and one durable charge. These tests establish the database effect and
draw identity. They cannot reconstruct an unrecorded charge.

All 408 required cells per Postgres path passed. Including controls, direct
Postgres passed 426 tests in 478.29 seconds and PgBouncer 426 in 480.32.
SQLite passed the 136 original cells and 16 controls in 79.43 seconds.
The [CI workflow](../../.github/workflows/ci.yml) now requires each complete
matrix. The local run with the workflow's `localhost` settings passed 21
focused tests on each Postgres path after the test fixture isolated
database name resolution from application lookups.

```sh
MENDARI_RETRY_EFFECTS=all MENDARI_RETRY_BACKEND=postgres python -m pytest -n0 \
  tests/test_retry_effects.py tests/test_retry_commit_loss.py tests/test_retry_outcomes.py
MENDARI_RETRY_EFFECTS=all MENDARI_RETRY_BACKEND=pooler python -m pytest -n0 \
  tests/test_retry_effects.py tests/test_retry_commit_loss.py tests/test_retry_outcomes.py
```

## Limits

The original before and after cuts unwind in the same interpreter.
The [SQLite process matrix](e4-process-loss.md) separately interrupts
every one of the 68 methods before and after the selected commit by
exiting the writer process. A known busy save
does not test the consent needed after losing a worker that might have
spent money. The lease adjustment tests takeover without timing a real wait.
A rolled-back request can repeat preparatory work such as audited input
reads, fixture calls or a test run. The checks make no claim about the
number of executions at an external provider.

This matrix leaves separate tests for stale owners, contention, process restart, mixed writers,
a headerless derived hook and all combinations of permissions, expiry
and paid work. Natural and excluded operations are
outside the 68 methods. This work leaves the production target at 0.5.0.
No deployment was inspected or changed.
