# E4 worker and runner exits

These six acceptance cases exercise the contract at
`3aef6d2a12430d2d36a6ffc9c427c408d783669a`.
They complement the application commit matrix. See
[ADR-0037, sections 2, 3, 5 and 7](../../docs/decisions/ADR-0037-the-retry-contract.md)
and [interrupted model work](e4-replay-completion.md#interrupted-model-work).

[The worker](../../tests/support/retry_runner_exit.py) uses a fresh Python
interpreter, an in-process application, synthetic fixtures and mock transports.
Each stop calls `os._exit` with a distinct code. An exception, a normal exit
or failure to reach the stop fails the test. The SDK and application share that
process. [The observer](../../tests/test_retry_runner_exit.py) runs outside
it, reads the engine and a separate SQLite file after the worker exits, then
opens a fresh application and client for recovery. No handler in the dead
worker has a chance to give back a claim or send a receipt.

## Decisions and paid work

- Exit just after the reservation commits. Its one decision id survives,
  with no provider calls, usage or decision record.
- Exit at the entrance to the record operation with three priced agent
  answers in memory. The peer saw three different draw keys. The configured
  call budget counted three calls. The usage ledger has no entry yet.
- In both cases, a live lease returns 409 with a bounded retry delay. The
  test expires the lease in the fixture. The same key takes over once, using
  the reserved decision id and the three expected draw keys. Replaying the
  committed answer makes no calls. After the second stop the peer has seen
  six sends, the budget has counted six, and the ledger holds the three
  answers that reached the record transaction. Only a service that
  deduplicates these keys can avoid repeated execution.
- Payment consent belongs to the stored job protocol. A separate one-case
  job exits with a priced model result before saving progress. The active
  claim and unconfirmed step remain. After a live conflict the test expires
  both leases. The original key and a fresh poll require confirmation for
  the same pause, with no automatic retry delay. A stale confirmation fails.
  Explicit consent bound to that pause completes one report. Replaying the
  confirmation leaves two model sends, two budget and quota counts and one
  ledger charge. The dead process's in-memory meter cannot be reconstructed.

## Online runner

The fixture's only effect inserts a fictional row keyed by the action id.
A separate append records every invocation in the same SQLite transaction
so deduplication cannot hide an extra call. The three exits occur after a
successful start before delivery to the runner, after the effect returns
before its receipt reaches the server, and after a committed receipt before
delivery of its reply.

Each original start key replays. A fresh start identifies the previous one
with a 409, and a restarted `run_action` never invokes the effect again.
The first case leaves a missing receipt visible past the one-hour threshold.
The second uses the local row to justify a later `done` after `unknown`.
The third recovers the original receipt by key. A conflicting final outcome
is refused. None of these cases establishes what an external service did.

## Running the checks

Run the SQLite selection with cached dependencies in a single pytest worker.

```sh
uv run --offline --frozen pytest -n0 tests/test_retry_runner_exit.py -k sqlite
```

The `postgres` and `pooler` selections use the existing opt-in
`postgres_target` and `pooled_database` fixtures. They require the disposable
Mendari test database and, for the latter, its transaction pooler. The peer
remains local on every backend. Only SQLite was exercised for this handoff.
