# E4 application effect commits

The [transport matrix](e4-transport-matrix.md) covers loss on the way to the
application and while reading its answer. This slice interrupts the database
transaction that publishes the requested result. It uses the [ADR-0037
contract](../../docs/decisions/ADR-0037-the-retry-contract.md) and the
[operation gates](e4-replay-completion.md#gates-for-each-operation) at local
integration `fd1c3ea2`. It changes no server, client, release or CI job.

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
   SQLite executes and judges the writes before either point. Require exactly
   one interruption, complete matching write counts, an unfenced session and
   the expected committed flag. An exception at the first point rolls back
   the writes. At the second point the writes survive even though the
   application lost the return from COMMIT.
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

## Limits

These are deterministic SQLite failure injections. The request exception
unwinds in the same interpreter. No process is killed. A known busy save
does not test the consent needed after losing a worker that might have
spent money. The lease adjustment tests takeover without timing a real wait.
A rolled-back request can repeat preparatory work such as audited input
reads, fixture calls or a test run. The checks make no claim about the
number of executions at an external provider.

This slice does not establish PostgreSQL or pooler behavior, a socket cut
with an unknown COMMIT outcome, stale owners or contention, restart and
mixed-writer behavior, a headerless derived hook, or every authorization,
lifetime or paid-work permutation. Natural and excluded operations are
outside the 68 methods. This work leaves the production target at 0.5.0.
No deployment was inspected or changed.
