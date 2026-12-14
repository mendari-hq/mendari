# E4 SQLite process loss

The [application effect matrix](e4-effect-matrix.md) raises an exception in
the writer. This [test](../../tests/test_retry_process_loss.py) ends an
independent interpreter with `os._exit` at the same selected business write.
Nothing unwinds the worker's request, reservation or SQLite transaction.
The surviving app and a new public SDK client recover the request.

## Observed on 2026-12-13 UTC

At `bdea7b93`, based on `3aef6d2a`, the full run passed **138 tests in
361.76 seconds**. The individual test names and the completion ledger
agreed on **68 exits before COMMIT and 68 after**. There were no missing,
duplicate or inconclusive entries. The default passed five tests in
16.62 seconds. These are local test durations with one pytest process.

All 68 committed results replayed, including nine empty 204 responses.
Before COMMIT, 51 in-write methods (including 13 registry methods) left
no key. Sixteen reserved methods and one explicitly keyed CDS hook had
outstanding work. In total 67 methods completed under the original key
after rollback. The remaining method, `advance_job`, recovered a payment
refusal under the original key and required a separately confirmed step.

## Run locally

Use one pytest process from the checkout root with cached project dependencies.
These commands give the test process an empty home and no inherited deployment
settings. The [worker](../../tests/support/retry_process_loss_worker.py)
receives a separate temporary home and a minimal environment.

```sh
(
  set -eu
  scratch=$(mktemp -d)
  trap 'rm -rf "$scratch"' EXIT
  UV_PROJECT_ENVIRONMENT="$scratch/venv" uv sync --offline --frozen --no-install-project
  for mode in smoke all
  do
    env -i HOME="$scratch" TMPDIR="$scratch" PYTHONPATH="$PWD/src" \
      PYTHONDONTWRITEBYTECODE=1 MENDARI_RETRY_PROCESS_LOSS="$mode" \
      "$scratch/venv/bin/python" -m pytest -n0 -p no:cacheprovider tests/test_retry_process_loss.py
  done
)
```

The default `smoke` selection runs two controls, a decision and a registry
claim lost after commit, and an advance lost before its progress save.
`all` requires both boundaries of every operation. Filtering a full run,
missing a cut, returning normally, timing out, or producing inconclusive
or duplicate evidence fails the run. No server listens on a port. The EHR,
agent service and publisher are synthetic in-process fixtures.

For a negative control, select only the SMART decision, access request,
upload completion and job advance plus the two controls. With `all` set,
appending the following filter to the pytest command passed the ten
selected tests and failed at teardown with exactly 128 missing boundaries.

```sh
-k 'smart_decide or request_access or complete_upload or advance_job or process_loss_inventory or test_exit_alone'
```

## Evidence for one exit

1. The parent starts a fresh Python interpreter before starting its threaded
   test client. It prepares the existing synthetic fixture once, then sends
   the SDK's exact request and the chosen boundary over stdin. The worker
   opens its own ASGI app over the same private SQLite file. It reuses the
   parent's signed publisher database for a pull. A SMART launch uses the
   fake EHR's first synthetic issuance in both processes.
2. The [independent cases](../../tests/support/retry_effects.py) bind a
   method and route to the expected guard, scoped key hash, status, business
   writes, ordered events and, for CDS, the final child. The failpoint is
   active only inside that matching SQLite `commit_with`. The worker
   confirms the database file and reads its own keyed result, including
   when the write is still uncommitted. It counts the selected business
   rows where the case defines a count.
3. The worker writes one JSON record to its output pipe and exits with
   code 81 before COMMIT or 82 after COMMIT. The [parent](../../tests/support/retry_process_loss.py)
   requires the actual child PID and exit code, matching request digest
   and route, transaction and commit flags, guard and table positions,
   every write count, and event names and hashes. It bounds the exchange
   at 60 seconds, kills and reaps a stuck child, and removes each trial's
   database and fixture files on exit.
4. The survivor reads durable state before retrying. The selected hashes
   must be absent after rollback or present in order at the end of the
   committed chain. A surviving key must have the writer's exact owner and
   generation. A committed key must match the entire row the worker read.
   A live lease must produce a bounded 409 without altering progress.
   Only then does the test expire that exact owner's lease in the fixture.
5. Recovery uses the original wire request, including its key. A takeover
   must replace the owner, increment generation and preserve the original
   bindings. The test checks the surviving event prefix, business rows,
   key and part rows, usage, [response identities and omissions](../../tests/support/retry_effects_replies.py),
   and a subsequent replay without further changes. It verifies both
   chains for registry writes and the engine chain for every case.

## Recovery rules

- An interrupted in-write operation has no durable key. A reserved
  evaluation and a new access request retain their live keys because
  their exception handlers never ran. The access key belongs to the
  person and carries no result ID.
- The two-order CDS hook keeps its first decision when the second rolls
  back. Upload completion checks the separate request and consumption
  owners, including a change of generation for both after rollback.
  A version test compares the published totals with the actual measurement
  and withholds case arrays on replay.
- SMART sends the synthetic service one call before the selected write.
  A pre-commit exit rolls back that call's ledger entry. Recovery reads
  the EHR again and uses the same upstream key for a second call. A
  post-commit replay makes neither call again. Both paths finish with
  one durable call in the ledger.
- An interrupted nonfinal job save leaves a running claim with no progress.
  After the request and job leases expire, the original key must settle
  and replay a 503 with `paid_again`, the matching pause identifier and
  no retry delay. No slice may run during that recovery. A separate
  synthetic confirmation names that pause and a new key, advances one
  case, then replays. The old key must still return its original refusal.

## Limits

This covers application process death on a live SQLite host. The test
advances leases directly and leaves the recovering app running. It does
not simulate host power loss, wait out leases, exercise Postgres or
test a remote service's payment or deduplication behavior. Preparatory
work can repeat after rollback. In-memory usage can disappear with a
worker before its transaction commits. The job check establishes the
need for fresh consent without making a real payment.
