# The engine, to the state of the art in engineering

Started 2026-11-28, at the owner's request ("let's build the SOTA engineering. It has to be
SOTA, nothing less"). This note is the program: what was found, what was measured, what "state
of the art" is taken to mean here, and the order of work. Each wave has its own decision record
and its own pull request; the plan and status are in `tasks/todo.md`.

## What was asked

On 2026-11-27 the owner asked for the trust core to be made state of the art. That was read as
a question about method, and a plan about what the trust core may claim was written
(`trust-core.md`). On 2026-11-28 the owner said it was meant from a pure engineering
standpoint: how the engine behaves under load, failure, retries and upgrades, and how it is
tested and run. Three reviews were given that day, by three models, each reading the code. This
program is what they agree on, with every fact checked again and one thing measured.

## Where it stands (read from the code at `110f7758`, 2026-11-28)

| Area | What exists | What is missing |
|---|---|---|
| The chain's lock | One advisory lock for every organization, held for a whole writing transaction (`core/audit.py` `_CHAIN_LOCK`, `core/db.py` `session`); 51 places take it | Nothing bounds how long it is held or waited for; a decision makes about 12 round trips while holding it (below) |
| Connections | A pool of 4 for each process, fixed | A writer waiting for the lock holds one, so four of them leave that process nothing to read with; no lock, statement or idle-transaction timeout but in `ping` |
| A request sent twice | The agent's own service is sent an idempotency key | No route takes one: a repeated request is a second decision, a second model call and a second draw |
| A hold | Read for each decision, kept 5 s in each instance (`server/app.py` `HOLD_SECONDS`) | An authorization reads it before its writing transaction opens (`core/decision.py`), and a hold set on another instance takes up to 5 s |
| Threads | Every route, and the admission check before it, on the default pool of 40 | No bound on decisions in flight; liveness waits behind slow model calls; nothing drains on a stop |
| Model calls | A deadline for each decision; one retry on 429 or 529 | No jitter, no breaker; `repeat` and `check` ask in series; the request's id is not passed on |
| The monitoring job | Each organization in turn, 180 s for a run | A run that did not reach them all is recorded as ok, and `jobs.sh` prints that every agent was checked |
| What is seen | One JSON line for each request and security event | No metric, no trace, no stated service level |
| The log | A SHA-256 chain; its head signed once a day (`core/checkpoint.py`); full verification | The chain is unkeyed and the signing key is in the environment; no proof for one decision; nothing an outsider holds; no page that specifies it; the registry's client never reads its head |
| Upgrades | A mark every engine reads when it opens a database (`core/db.py` `check_baseline`) | 0.2.0 changed what a writer must do and kept the mark, so a 0.1.2 engine still writes; the mark is read at start only; no test runs two versions |
| Recovery | A restore tested against signed checkpoints (`tests/test_restore.py`) | Revocations and erasures made after the backup are redone by hand |
| Tenancy and keys | An organization on every row; PHI sealed with AES-256-GCM | The organization is a predicate each query writes by hand; the keys are environment variables |
| The tests | About 8,500; property tests in 8 files; concurrency tests on Postgres | No coverage figure; no mutation testing (two reviewers' hand samples: 10 of 50 and 14 of 84 changes went unnoticed); no fuzzing; no test of the review and action states as a machine; one crash test; about 80 places read the clock directly |
| The artifacts | Actions pinned by commit, least-privilege tokens, trusted publishing with provenance on PyPI, a lock file with hashes, images by digest with an SBOM | Images are not signed and carry no provenance; what PyPI serves is compared with the build by hand |
| Structure | 84,000 lines of Python | Three files hold 16,000 of them: `core/audit.py` 6,482, `cli.py` 5,305, `server/app.py` 4,444 |

## What was measured

Two reviews argued about the chain's lock (shard it for each organization; measure first). So
it was measured: real decisions on the demo agent through `Decision.decide` and
`AuditStore.record`, on Postgres under PHI mode `encrypt`, behind a proxy that delays each
round trip to the database. One process, a pool of 4.

| The database is | The lock is held, for one decision | Eight callers record, together | Each waits (p50) |
|---|---|---|---|
| On the same machine | 4.5 ms | 185 decisions a second | 40 ms |
| About 1 ms away | 23 ms | 36 a second | 220 ms |
| About 5 ms away | 77 ms | 11 a second | 724 ms |

One decision makes about 20 round trips, about 12 of them while it holds the lock every
organization shares. On SQLite the same decision takes 3.2 ms in all, so the work itself is
small: the time is round trips. What follows:

- Hashing and sealing before the lock is taken would save almost nothing.
- A chain for each organization is not needed, and would give up the one order of events.
  What is needed is that no lock is held across a round trip.
- Making the server asynchronous does not move this limit.
- A site with its database on the same machine is far inside it. A hosted service with many
  organizations is not.

## The standard

"State of the art" is taken to mean the thirteen statements below. Each is to be held by a
machine: a test or a job that fails when the statement stops being true. Where a published
practice exists it is named, and followed rather than reinvented.

1. **Behaviour under concurrency and failure is checked by a machine, not by reading.** A
   formal model of the protocol is checked over every interleaving (TLA+, as used for
   distributed protocols in industry). The real store runs under a scheduler that picks, from
   a seed, which client's transaction goes next and where a crash falls, against a reference
   model (deterministic simulation, as FoundationDB and TigerBeetle test). Histories are
   checked for the order they claim (as Jepsen does).
2. **A request may be sent twice.** Every route that changes something takes an idempotency
   key and has one effect (the IETF's Idempotency-Key header draft). Asking again with the
   same input never gets a more automated answer.
3. **A hold is a line in time.** Nothing is released by a transaction that commits after a
   hold. There is no window, on one instance or across several.
4. **No lock is held across a round trip.** The round trips of a decision are counted by a
   test, and a benchmark with the database at a distance runs in CI.
5. **Every wait is bounded and overload is refused.** Each lock, statement, idle transaction,
   pool and upstream call has a time limit; work beyond capacity is answered at once with a
   503 and when to retry; health, review and holds keep capacity of their own; a stop lets
   work in flight finish.
6. **The log proves itself to someone who does not trust the operator.** A Merkle tree
   (RFC 9162's hashing), a signed head at every batch, a proof that one decision is in it, a
   proof that each head extends the last, heads countersigned by witnesses (the checkpoint and
   witness formats of C2SP), a page that specifies it, test vectors and a second verifier.
7. **A decision can be replayed.** What policy read is recorded as far as retention allows,
   and a command reproduces the outcome, the reasons and each action's disposition with no
   model. An upgrade lists the past decisions it would change.
8. **An upgrade cannot corrupt.** A writer that does not know the rules is refused by the
   writing transaction itself. The last release and this one write to one database in CI.
   Schema changes expand, then contract.
9. **Recovery is automatic and measured.** A restore replays what was revoked, held and erased
   after the backup, from a journal kept apart. How much is lost and how long it takes are
   measured by a test.
10. **The database enforces tenancy and no key lives in the environment.** Row-level security
    on every table that has an organization; a key for each organization, wrapped by a key
    manager.
11. **Everything is seen, and nothing a patient wrote is.** Traces and metrics
    (OpenTelemetry, W3C trace context passed to upstream calls), service levels with alerts
    on how fast the budget burns.
12. **The tests are measured.** Branch coverage with a floor; mutation testing on the gate
    code with a floor; a coverage-guided fuzzer on every parser of untrusted input; the API
    exercised from its own contract; one clock; the rules against leaking a text held by a
    type, not by sampling.
13. **What is published can be checked.** Provenance and signatures on images as on the
    package (SLSA provenance, Sigstore), builds that repeat, and a release that verifies what
    it published.

## The three reviews, and where each point went

| Point | From | Wave | As proposed, or changed |
|---|---|---|---|
| A chain for each organization; hash and seal before the lock | Neon | E3 | Changed by the measurement: no lock across a round trip, one order kept |
| Configurable pool | Neon | E0 | And writers kept apart from readers |
| Asynchronous I/O | Neon | not planned | Bounds and bulkheads first (Astra); to be measured again after E3 |
| Bulkheads, breakers, jitter | Neon, Astra | E0 | As proposed |
| `repeat` and `check` at once; skip later runs | Neon | E0 | At once with the same answers. Skipping runs changes the algorithm (Astra): not here |
| Idempotency keys | Neon, Astra | E2 | And asking again never helps, which a key does not cover |
| Release tokens, receipts, signed webhooks | Neon, Astra | E2 | As proposed; webhooks with the outbox in E2 if they fit, else E6 |
| An order between holds and releases | Astra | E2 | As proposed, held by the model and the simulator |
| Row-level security, a key manager | Neon | E5 | As proposed |
| Traces and metrics | Neon | E1 | Early: they are how the other waves are seen |
| Monitoring that finishes and says so | Astra | E0 | As proposed |
| A Merkle log, verification in pieces, partitions | Neon | E3 | The log; partitions when a table's size asks for them |
| Decisions replayed offline, test vectors, a second verifier | Astra, Neon | E3, E4 | As proposed |
| Two versions tested together, migrations that expand and contract | Neon, Astra | E0, E4 | The fence now; the rest in E4 |
| A faster CI | Neon | not planned | It takes about 12 minutes, not 70 (Astra) |
| Crash and restore proven end to end | Astra | E1, E4 | Fail points and the simulator in E1; the restore in E4 |
| The three large files split; clients; MCP over HTTP | Neon | E6 | Each wave moves out what it touches; the rest in E6 |
| Compound policy rules | Neon | not planned | A feature, not engineering |

Added by this review: the machine-checked protocol (E1), bounds on every wait on the lock
(E0), a log an outsider can check and the registry's client checking it (E3), the tests
measured (E1), the leak rules held by a type (E5), images signed (E5).

## The waves

Each wave ends with its numbers: the benchmark above before and after, and the demo agent's
evaluation unchanged (326 of its 600 test decisions automate), since no wave here is meant to
change a decision.

**E0. Bounds and a fence** (ships as 0.2.1).

- *A writer that does not know the rules cannot write.* The store's mark is read with the
  chain's head in every chained write, under the chain's lock, so it cannot change between
  the check and the write. 0.2.1 raises it: 0.1.2 and 0.2.0 refuse the database when they
  start.
- *Every wait on the database is bounded:* the lock, a statement, an idle transaction, a
  connection. A wait that runs out is a 503 that says when to retry.
- *Readers never wait behind writers:* they draw on separate connections, and at most one
  writer for each process waits in the database.
- *Slow model calls cannot starve the rest:* a bound on decisions in flight, for a process and
  for an organization; liveness answered without a thread or the database; a breaker for each
  upstream; jitter on a retry.
- *`repeat` and `check` ask at once,* with the answers they give in series.
- *The monitoring job finishes and tells the truth:* its work is kept for each organization
  and day, a run that left some is not ok, and the job says how many.
- *A stop lets decisions in flight finish.*

Done when, each by a test: an engine that knows only the old mark refuses the database; a
writer whose mark is raised under it is refused at its next write; a second writer is refused
within the bound while the lock is held, and a read answers meanwhile; with every decision
slot held by a stalled upstream, liveness, the review queue and a hold still answer; `repeat`
gives the same answers at once as in series; a monitoring run that left an organization says
so and the next one starts there.

**E1. Instruments.** How the later waves are known to be right, and what production shows.

- *One clock:* `core/clock.py` alone reads time, a test fails on a read elsewhere, and a test
  can set it.
- *Coverage* in CI, by branch, with a floor for `core/` that only rises.
- *Mutation testing* on the gate code (policy, spec, decision, actions, the store's writes),
  nightly, with a floor that only rises.
- *Fail points:* a named point at every commit where a test can stop or delay a writer.
- *The simulator:* the real store under a seeded scheduler, with crashes at the fail points,
  against a reference model, on SQLite and Postgres; a seed replays a failure.
- *A formal model* of decide, hold, review, release and retry, checked in CI. Before E2 it
  must show today's two faults as counterexamples: a release after a hold, and two decisions
  for one request.
- *The review and action states as a machine:* stateful property tests.
- *Fuzzing:* every parser of untrusted input (a manifest, an action's arguments, FHIR, CDS
  Hooks, an archive, a token), and the API from its own contract.
- *Traces and metrics:* OpenTelemetry, with the lock's wait, a connection's wait, the round
  trips, the queue's age, decisions by outcome and each upstream's time; the trace's context
  passed upstream; nothing a patient wrote.
- *The benchmark in CI,* with the database at 0, 1 and 5 ms.

Done when each instrument has found a planted fault: a mutation the suite must kill, an
ordering fault planted in a copy of the store, a parser that fails on one input.

**E2. The retry contract.**

- *Idempotency keys* on every route that changes something: the key is reserved before any
  work, and the reservation commits with the decision. The same key and request get the first
  answer; the same key and another request are refused; a request still in flight says so.
- *Asking again does not help:* the same input to the same agent version in one organization,
  inside a stated time, never gets a more automated outcome than it got first, and the chain
  says it was asked again.
- *A hold is a line:* a release commits only in a transaction that read the hold it depends
  on, and a decision is recorded only after the same check. No cache stands between them.
- *A release is a signed statement:* short-lived, for one audience, naming the decision, the
  action and a hash of its arguments (JWS with EdDSA; the keys published and rotated). A
  target checks it with no call to Mendari.
- *An effect has a receipt:* done or failed is reported once and chained, and what is neither
  is listed.

Done when the model and the simulator hold these with no counterexample, and this scenario is
a permanent test: one queue assignment through two instances, the answer dropped around both
commits, retries at once, a hold during the run. It ends with one decision, at most one
assignment, a receipt or a state that says it is unresolved, and the record of which
governance revision allowed it.

**E3. The log: in order, proven, fast.**

- *No lock across a round trip:* a chained write is one statement. A test counts a decision's
  round trips, and the wave's record sets the figures it must meet from the benchmark.
- *A Merkle tree over the events,* a signed head at every batch, and the old chain's head as
  its first leaf, so that every older event still verifies.
- *A receipt with each decision:* a proof that it is in the tree under a signed head, checked
  offline by a command.
- *Each head extends the last,* by proof, and a job checks it.
- *Witnesses* outside the operator countersign heads.
- *A page that specifies the log,* test vectors, and a second verifier in another language
  that CI runs against the first.
- *Verification in pieces:* from the last head that was checked, not from the first event.
- *The registry the same,* and its client checks that what it is served is in the log and
  that the log it sees extends the one it saw.

**E4. Replay, upgrades and recovery.**

- *A decision is replayed:* what policy read is kept as far as retention allows, and a command
  reproduces the outcome, the reasons and the dispositions with no model.
- *Two versions on one database in CI:* the last release and this one write in turn and at
  once.
- *Migrations expand, then contract,* and going back is tested.
- *A restore reconciles by itself,* from a journal kept apart from the database, and a test
  measures what is lost and how long it takes.

**E5. Tenancy, keys and artifacts.**

- *Row-level security* on every table that has an organization, and a test that runs each
  query with the predicate taken out.
- *A key for each organization,* wrapped by a key manager, rotated, and destroyed to erase.
- *Texts that cannot leak by type:* a text an agent or a patient wrote cannot be formatted,
  logged or serialized outside the places approved for it.
- *Images signed, with provenance;* builds that repeat; a release that checks what it
  published.

**E6. Structure and clients.**

- *Import contracts in CI,* and the three large files split along the boundaries the waves
  made.
- *Clients* in Python (blocking and asynchronous) and TypeScript, with retries and idempotency
  built in, tested against the one contract; MCP over HTTP with sign-in.

## How each wave is built

As the trust-core waves were, with what was learned from them (`tasks/lessons.md`): a decision
record first; a design review before any code, by an engineer who wrote none of it, briefed on
both what could go wrong and what the design costs; built test first in worktrees; combined;
two reviews by engineers who built none of it; the whole suite on SQLite and Postgres and the
browser suite; merged when CI is green; then checked in production. A release is published
when the owner approves it.

## What is not in this program

- The trust-core waves after T1 (`trust-core.md`). They are about method. They stay as
  written, parked, until the owner says otherwise. Wave T1 is released (0.2.0) and stays: it
  closed a hole and has no statistics in it.
- More than one region, and a database that fails over by itself. Named here so that it is a
  decision and not an omission: a site runs one machine, and the hosted service one primary.
