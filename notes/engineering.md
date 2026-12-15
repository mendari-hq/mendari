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
program is what they agree on, with every fact checked again and one thing measured. It was
then reviewed itself, before any code, by an engineer who wrote none of it ("What the
program's review found", below).

## Where it stands (read from the code at `110f7758`, 2026-11-28)

| Area | What exists | What is missing |
|---|---|---|
| The chain's lock | One advisory lock for every organization, held for a whole writing transaction (`core/audit.py` `_CHAIN_LOCK`, `core/db.py` `session`); 77 places take it (51 in `core/audit.py`, 13 in `core/agent_store.py`, 6 in `core/written.py`, 5 in `evals/store_jobs.py`, 2 in `core/connections.py`) | Nothing bounds how long it is held or waited for. A decision makes about 12 round trips while holding it (below), two more for each text or action kept; an upload to the store writes each file's bytes under it |
| Connections | A pool of 4 for each process, fixed; taking one waits 30 s at most | A writer waiting for the lock holds one, so four of them leave that process nothing to read with; no lock, statement or idle-transaction timeout but in `ping`. A read of one statement costs four round trips (the pool's check, `BEGIN`, the statement, `COMMIT`) |
| A request sent twice | The agent's own service is sent an idempotency key, a new one for each call | No route takes one: a repeated request is a second decision, a second model call and a second draw |
| A hold | Read for each decision, kept 5 s in each instance (`server/app.py` `HOLD_SECONDS`) | A decision and an authorization read it before their writing transaction opens (`core/decision.py`), and a hold set on another instance takes up to 5 s |
| Threads | Every route, and the admission check before it, on the default pool of 40 | No bound on decisions in flight; liveness waits behind slow model calls |
| A stop | The server waits for requests in flight | The site's compose file gives no grace period, so the container is cut after 10 s; the server does not report not ready or refuse new work meanwhile |
| Model calls | A deadline for each decision; one retry on 429 or 529 | No jitter, no breaker; `repeat` and `check` ask in series; the request's id is not passed on |
| The monitoring job | Each organization in turn, 180 s for a run | A run that did not reach them all is recorded as ok, and `jobs.sh` prints that every agent was checked |
| What is seen | One JSON line for each request and security event | No metric, no trace, no stated service level |
| The log | A SHA-256 chain; its head signed once a day (`core/checkpoint.py`); verification of the whole chain or from the last checkpoint | The chain is unkeyed and the signing key is in the environment, so the checkpoint a verification starts from is one the operator can rewrite; no proof for one decision; nothing an outsider holds; no page that specifies it; the registry's client never reads its head |
| Upgrades | A mark every engine reads when it opens a database (`core/db.py` `check_baseline`) | 0.2.0 changed what a writer must do and kept the mark, so a 0.1.2 engine still writes; the mark is read at start only, so an engine already running keeps writing whatever the mark becomes (reproduced with 0.2.0); the site's upgrade migrates while the old engine serves; no test runs two versions |
| Recovery | A restore tested against signed checkpoints (`tests/test_restore.py`) | Revocations and erasures made after the backup are redone by hand; the site's backup is a nightly dump kept on the same machine, so up to a day of decisions can be lost |
| Tenancy and keys | An organization column on 27 of the engine's 45 tables; PHI sealed with AES-256-GCM | The organization is a predicate each query writes by hand; 18 tables have no such column, among them the sealed inputs, the chain's events, feedback and the SMART sessions; the keys are environment variables |
| The tests | 8,663, and 469 in the browser; property tests in 8 files; concurrency tests on Postgres | No coverage figure; no mutation testing (two reviewers' hand samples: 10 of 50 and 14 of 84 changes went unnoticed; nothing in the repository reproduces them); no fuzzing; no test of the review and action states as a machine; one crash test; 79 places read the clock directly and 30 more read the monotonic one; CI connects straight to Postgres, never through a pooler |
| The artifacts | Actions pinned by commit, least-privilege tokens, trusted publishing with provenance on PyPI, a lock file with hashes, images by digest with an SBOM | Images are not signed and carry no provenance; what PyPI serves is compared with the build by hand |
| Structure | 84,455 lines of Python | Three files hold 16,000 of them: `core/audit.py` 6,482, `cli.py` 5,305, `server/app.py` 4,444. Every wave below edits the first and the third |

## What was measured

Two reviews argued about the chain's lock (shard it for each organization; measure first). So
it was measured: real decisions on the demo agent through `Decision.decide` and
`AuditStore.record`, on Postgres under PHI mode `encrypt`, behind a proxy that delays each
round trip to the database. One process, a pool of 4. The program's reviewer ran it again with
scripts of their own and found the same within about 10% (the second figures).

| The database is | The lock is held, for one decision | Eight callers record, together | Each waits (p50) |
|---|---|---|---|
| On the same machine | 4.5 ms (4.7) | 185 decisions a second (167) | 40 ms (46) |
| About 1 ms away | 23 ms (22.5) | 36 a second (38) | 220 ms (205) |
| About 5 ms away | 77 ms (84) | 11 a second (11) | 724 ms (720) |

One decision makes about 20 round trips, about 12 of them while it holds the lock every
organization shares; through the HTTP route with its defaults, 17 and 6. On SQLite the same
decision takes 3.2 ms in all, so the work itself is small: the time is round trips. What
follows:

- Hashing and sealing before the lock is taken would save almost nothing.
- A chain for each organization is not needed, and would give up the one order of events.
  What is needed is that no lock is held across a round trip.
- Making the server asynchronous does not move this limit. (It says nothing of the limit of
  40 threads: no upstream was called.)
- A site with its database on the same machine is far inside it. A hosted service with many
  organizations is not.

What it does not show: the signed-in route (the key's look-up, rate buckets, quotas); a pooler
or TLS; more than one process; the pool's queue apart from the lock's (eight callers on four
connections); decisions with many actions or texts, and uploads or purges under the same lock;
a database with data in it; a mixed workload; a holder that stalls; variance (single runs).
The benchmark that goes into CI (wave E0) covers the first four; wave E7 the data.

## The standard

"State of the art" is taken to mean the fifteen statements below. Each is held by a machine:
the second column is what fails when the statement stops being true. Where a published
practice exists it is named, and followed rather than reinvented.

| # | The statement | What a machine fails on |
|---|---|---|
| 1 | **Behaviour under concurrency and failure is checked by a machine, not by reading.** The real code runs under a scheduler that picks, from a seed, which client goes next and where a crash falls, against a reference model (deterministic simulation, as FoundationDB and TigerBeetle test; histories checked for the order they claim, as Jepsen does) | CI fails unless the simulator ran its seeds on both databases with no invariant broken, every seed that ever failed still replays, and a fixed set of planted faults is all found |
| 2 | **A request may be sent twice** (the IETF's Idempotency-Key header draft) | Every POST, PUT, PATCH and DELETE route in the OpenAPI document takes the key or is on a named list with a reason. For each, the request sent twice, with the answer dropped before and after the commit, gives one set of events, one upstream call and one answer |
| 3 | **A hold is a line on the chain.** No automated decision and no released action follows a hold that covers it, before that hold is lifted. A signed release lives a stated number of seconds, and that number is the only window; an effect that cannot be undone is checked online | `audit verify` and the simulator check the chain's order with one function, and production's chain is checked nightly. A test holds the release's lifetime |
| 4 | **No lock is held across a round trip, anywhere.** | A counter wraps every exclusive session the suite runs and fails on more than one statement between the lock and the commit; an exemption is named and has its own bound. A decision's round trips through the route have a ceiling. The benchmark runs in CI with the database at 0, 1 and 5 ms, straight and through a pooler |
| 5 | **Every wait is bounded, overload is refused, and one organization cannot slow another.** | At twice the measured capacity for 60 s every answer is a success or a 503 with `Retry-After` inside 100 ms, and health, the review queue and a hold stay under a stated time. A test of the source finds no wait without a limit. One organization saturating does not move another's p99. A lock holder frozen with a signal delays nobody past the bound |
| 6 | **The log proves itself to someone who does not trust the operator** (a Merkle tree with RFC 9162's hashing; the checkpoint format of C2SP). Its specification says what an outsider can check, that a leaf holds no free text and carries a nonce, what a head reveals of volume, and who distrusts whom at a site and in the hosted service | A verifier that shares no code with the engine accepts every test vector and rejects a named corpus of tampering (rewrite, cut, fork, reorder, drop, backdate). A job checks that each head extends the last |
| 7 | **A decision can be replayed.** | Every decision from a stated release on replays from its record alone, with no model. A corpus of each release's records is committed, and CI fails when the code replays one differently without the release notes listing it |
| 8 | **An upgrade cannot corrupt, and what is published stays compatible.** | Writes the database accepts from each older release CI installs from PyPI: 0. The previous release's suite passes on this one's schema before any step that removes something. The API, the agent contract, the record and each kind of chained event have a versioned schema, compared with the last release's. Each release has a drill of going back |
| 9 | **Recovery is automatic, bounded and measured.** How much may be lost and how long it may take are stated, for a site and for the hosted service | A drill on the site's compose file: the database is killed under load and restored. Decisions lost and minutes to ready stay under the stated figures, with no step by hand. A backup counts once it is off the machine |
| 10 | **The database enforces tenancy and refuses an impossible row, and no key lives in the environment.** | The catalog shows a forced policy on every table that holds an organization's data, and the exempt tables are named. A session bound to one organization reads none of another's seeded rows, from any table. A named list of rows the rules forbid is refused by the database itself. No environment variable decodes to key material |
| 11 | **Everything is seen, and nothing a patient wrote is** (OpenTelemetry, W3C trace context passed upstream) | With a canary string in every input, text and note, none appears in a log line, a span, a metric's label or an error's body. A test fails when a required signal is absent. Every column that can hold a patient's text is listed, a test fails on one that is not, and after an erasure the canary is found nowhere |
| 12 | **The tests are measured, and time has one source.** | Branch coverage with a floor that only rises; mutation testing on the gate code with a floor that only rises; a fuzzer on every parser of untrusted input (Hypothesis, derandomized, with every input it found kept as a corpus: ADR-0031, Alternatives); the API exercised from its own contract; direct reads of a clock outside `core/clock.py`: 0; a chained event's time from the database's clock, so it never goes backwards between instances; CI's minutes, by job, and its flaky tests reported |
| 13 | **What is published can be checked** (SLSA provenance, Sigstore) | The release itself verifies what it published: signatures and provenance on the images as on the package, and a wheel and an sdist that rebuild to the same bytes |
| 14 | **It works with data in it.** | With 1 and 10 million events seeded, verification, the review queue, retention and the benchmark stay under stated ceilings of time and memory, and a soak run holds them |
| 15 | **This standard is executable.** | Each statement names its checks, as the threat model's entries do (`tests/test_threat_model.py`). A test fails when a statement names none, or names one that did not run |

## The three reviews, and where each point went

| Point | From | Wave | As proposed, or changed |
|---|---|---|---|
| A chain for each organization; hash and seal before the lock | Neon | E3 | Changed by the measurement: no lock across a round trip, one order kept |
| Configurable pool | Neon | E1b | Two pools: four for reads, two for writes (one writer cost a quarter of the rate of writes) |
| Asynchronous I/O | Neon | not planned | Bounds first (Astra); to be measured again after E3, with upstream calls |
| Bulkheads, breakers, jitter | Neon, Astra | E1b, E2 | The bound on work that calls a model in E1b. The breaker after the instruments, with a record of its own: it changes decisions |
| `repeat` and `check` at once; skip later runs | Neon | E2 | After the instruments, with a record of its own: asked at once, runs answer inside a deadline that runs in series overrun, so decisions change. Skipping runs changes the algorithm (Astra): not here |
| Idempotency keys | Neon, Astra | E4 | As proposed, with what a repeated answer carries under each PHI mode |
| Release tokens, receipts, signed webhooks | Neon, Astra | E4 | As proposed; the token's lifetime is the stated window |
| An order between holds and releases | Astra | E4 | As proposed, checked on the chain |
| Row-level security, a key manager | Neon | E7 | As proposed, on every table that holds an organization's data |
| Traces and metrics | Neon | E2 | Early: they are how the other waves are seen |
| Monitoring that finishes and says so | Astra | E1a | As proposed, with a table for each day and organization |
| A Merkle log, verification in pieces, partitions | Neon | E5 | The log, its specification first; partitions when a table's size asks for them (E7 measures) |
| Decisions replayed offline, test vectors, a second verifier | Astra, Neon | E5, E6 | As proposed |
| Two versions tested together, migrations that expand and contract | Neon, Astra | E1a, E6 | The fence and the real older releases in CI now; the rest in E6 |
| A faster CI | Neon | not planned | It takes about 12 minutes, not 70 (Astra); its minutes are reported with every wave |
| Crash and restore proven end to end | Astra | E2, E6 | Fail points and the simulator in E2; the restore in E6 |
| The three large files split | Neon | E0 | First, as a move that changes nothing, so that the waves can be built side by side |
| Clients; MCP over HTTP; compound policy rules | Neon | E4, not planned | One Python client with the retry contract. The rest are features |

Added by this review: the machine-checked protocol (E2), bounds on every wait on the lock
(E1), a log an outsider can check and the registry's client checking it (E5), the tests
measured (E0, E2), the leak rules held by a type (E7), images signed (E0).

## What the program's review found (2026-11-28)

One engineer who wrote none of it read the program and the code, checked 26 of its claims (22
right, 3 wrong, 1 that nothing can check) and ran the measurement again. The verdict: execute
with changes. What it found, and what was done:

| # | Finding | Done |
|---|---|---|
| 1 | **The fence did not stop the engines it names.** The mark is read at start only: a 0.2.0 store recorded an automated decision after the mark was raised under it, and the chain still verified. The site's upgrade migrates while the old engine serves | The fence is at the database: the migration makes an older writer's insert one the database refuses. CI installs 0.1.2 and 0.2.0 from PyPI and counts the writes accepted (0). The site's upgrade stops the old engine first, and its rollback says what it cannot cross (E1) |
| 2 | **The tools the numbers come from were not in the repository** | The benchmark and a counter of round trips go into CI first, through the route, with today's figures recorded (E0) |
| 3 | **The chained write would have been rewritten three times** (the mark, then the hold and the key, then one statement), and a fourth for row-level security | The write path (E3) comes before the retry contract (E4), which adds its conditions to the one write; E3's record decides how it runs under row-level security. The log is its own wave (E5) |
| 4 | **Statement 4 spoke of a decision; the lock is taken at 77 places, not 51**, and an upload writes bytes under it | The statement covers every exclusive session, by a counter; bytes are written before the lock (E3) |
| 5 | **"There is no window" contradicted a release checked offline** | Statement 3 is the chain's order and the release's stated lifetime |
| 6 | **Statement 6 did not say what an outsider can check:** whether all of a decision's events are there; free text in a leaf; what a head's size tells one tenant of another | The log's specification and its vectors are written before any code, and settle each (E5) |
| 7 | **Row-level security left out the tables that matter:** 18 of 45 have no organization | Statement 10 is every table that holds an organization's data, with the exempt ones named (E7) |
| 8 | **"Asking again never gets a more automated answer" changes decisions**, which no wave here may | Taken out. It is a change of policy, for a record of its own |
| 9 | **"The same key gets the first answer" cannot hold as written under the PHI modes**, and the agent's service gets a new key for each call | E4's record says what a repeated answer carries in each mode, and the key sent upstream derives from the caller's |

And nine more, each taken: the instruments come before the changes that are not urgent
(`repeat` and `check` at once, the breaker); a decision is refused before its model is asked,
and a record is tried again while its result is in memory; a reading session is bounded too,
at no cost, since `BEGIN` is already a round trip; how much a restore may lose is stated, and
a backup counts once it is off the machine; the large files are moved first; the formal model
gates CI only if traces can be checked against it, and the simulator drives the decision and
the server's look-ups, where today's faults are; CI runs through a pooler, and freezes a lock
holder; the standard is a test; and seven things the standard lacked are in it (data,
fairness between organizations, compatibility, rows the database refuses, an inventory of
where a patient's text can be, one clock for the chain, a drill of going back). Deferred, as
it advised: countersigning by outside witnesses until heads are exported and clients keep
them; alerts on a budget's burn until someone is there to be paged; images that rebuild to the
same bytes; a TypeScript client and MCP over HTTP, which are features.

## What wave E1's design review found (2026-11-28)

The first draft of wave E1 was one record, "bounds and a fence". An engineer who wrote none
of it reviewed it before any code, with the released 0.1.2 and 0.2.0 from PyPI, a pooler in
transaction mode and the suite run under a recorder of sessions (156,162 of them: no product
path opens one inside another). The verdict: sound with changes. The mechanisms held (the
three timeouts, behind a pooler too). What did not, and what was done:

| # | Finding | Done |
|---|---|---|
| 1 | **The fence did not stop the engines it was written for.** Only a release that has the check makes it. With the mark raised under them, 0.2.0 went on deciding, and 0.1.2 resolved with a label alone a review 0.2.0 had recorded with a held text | The fence is a constraint on the chain's table: an insert that names no writer is refused. Measured: 0.06 s to migrate; the running 0.2.0 refused, with nothing written (ADR-0028) |
| 2 | **Opening was enough to migrate,** for the server and for a dozen commands, and for a preview deployment: from the first migration on, any of them run from a newer release would fence everyone serving that database | Only a named step migrates (ADR-0028). A preview has a database of its own |
| 3 | **The counters a decision writes had no bound,** and they are writes on hot rows, not reads: one stalled writer on a budget's row took all four connections, and readiness failed | Every transaction begins with its bounds, on its `BEGIN`, at no round trip (ADR-0029) |
| 4 | **One writing connection was the wrong default:** it cost 21 to 28% of the rate of writes; and 5 s for a connection refused 23 of 96 decisions in a burst with no writer stalled | Two writers, 30 s for a connection, 5 s for the lock. A refused decision's usage is written anyway (ADR-0029) |
| 5 | **"It changes no decision" was false for `repeat` at once:** runs asked together answer inside a deadline that runs in series overrun | Out of this wave: a record of its own, after the instruments (E2) |
| 6 | **A breaker would reach evaluations and jobs,** and spend the rest of a dataset on a ten-second fault | Out of this wave, with what it must count (whole attempts that time out, by decision, by origin and model) kept for its record (E2) |

And eleven that should change, each taken: the bound on work that calls a model is checked
before admission, covers the store's jobs and the connection check, gives each organization
a share and keeps slots for CDS Hooks; liveness gets a route of its own, since in open mode
`/api/health` does database work; the monitoring job gets a table, since the log of runs
holds no place and no day, and a run that left some is `partial`, not `failed`; a stop needs
only the compose file's grace period and a clamp on deadlines in flight, since the server
already waits; the pin of what a writer writes covers each kind's payload keys and cannot be
edited for a released mark; the registry is fenced too; a hold is tried until it holds; the
release that cannot be undone ships apart from the one that changes behaviour under load,
and each bound has an off value; `Retry-After` varies.

## The waves

Each wave ends with its numbers ("The numbers", below), and with the demo agent's evaluation
unchanged (326 of its 600 test decisions automate), since no wave here is meant to change a
decision.

**E0. Groundwork.** Four things side by side, none of which changes what the engine does.

- *The move.* `core/audit.py` and `server/app.py` are split along their seams into modules,
  with no change of behaviour and every name where callers find it, under import contracts
  that CI holds. Merged first: every later wave edits these two files, and side-by-side work
  is not possible until they are several.
- *The numbers' tools.* The benchmark and a counter of round trips, in the repository and in
  CI: through the HTTP route, signed in, straight to Postgres and through PgBouncer in
  transaction mode, with today's figures recorded as the baseline.
- *The tests' measures.* Branch coverage and a mutation score for the pure gate code
  (`core/policy.py`, `core/spec.py`), as baselines with floors. The score covers the body of
  every function of the two modules that mutmut mutates: mutmut makes no mutant of a decorated
  function or of code at module or class level, so a validator or property hands its work to a
  module function, a function with no mutant is recorded with why, and the values at module
  and class level (each limit, table, field bound and default) are held as written, each bound
  at its edge, by `tests/test_gate_constants.py`, outside the score.
- *The artifacts.* Images signed, with provenance; the release verifies what it published, so
  the comparison with PyPI is no longer made by hand; the wheel and the sdist rebuild to the
  same bytes.
- *The standard as a test.* Each statement names its checks; the test fails on one that
  names none.

**E1. A fence, then bounds.** Two releases, so that the step that cannot be undone is
apart from the one that changes how the engine behaves under load.

*E1a. An older writer is refused by the database* (0.2.1; ADR-0028).

- *The chain's table refuses a writer that does not name the store's mark:* a column the
  chained insert fills, and a constraint on new rows, on SQLite and on Postgres, for the
  engine's store and the registry's. An older release's insert names none, so the database
  refuses it whether that engine starts afterwards or was already running.
- *Only a named step migrates:* `mendari migrate`, or a server told to. Opening a store
  never raises its mark.
- *The site's upgrade stops the old engine before it migrates,* and its rollback says that
  it cannot cross a mark, before it changes anything.
- *Two versions in CI:* 0.1.2 and 0.2.0 from PyPI against this release, started after the
  migration and running through it. Chained writes accepted afterwards: 0.
- *The mark moves with what a writer writes:* a pin of the schema, the event kinds and each
  kind's payload keys, which a released mark's cannot change.
- *The monitoring job finishes and tells the truth.* It needs a table, so it ships with the
  mark.

*E1b. Every wait is bounded* (0.2.2; ADR-0029). No change of table: it can be taken back to
0.2.1.

- *Every transaction begins with its bounds,* on its `BEGIN`: the lock, a statement, an idle
  transaction, for a writing session and a reading one, at no round trip. Each has an off
  value. A test freezes a lock holder with a signal.
- *Readers never wait behind the chain's writers:* two pools, four for reads and two for
  writes. The counters a decision writes shared the readers' (bounded) until E3's
  ADR-0036 gave them a third pool (`MENDARI_DB_COUNTERS`).
- *A wait that runs out is a 503* with a time to retry that varies.
- *A decision that was paid for is not thrown away:* its record is tried again while its
  result is in memory, and what it reads after its models answered (its hold, a pulled
  agent's approval) is taken as the stricter answer when the store is too busy to say.
  Decisions decided and not recorded: 0.
- *A hold is tried until it holds,* from the route and from the break-glass command.
- *A bound on work that calls a model,* checked once sign-in says whose it is and before the
  rate limit and the daily cap, with a share for each organization where there are several
  and slots kept for CDS Hooks; every route is placed, as model work or not, by a test.
- *Liveness has a route of its own,* with no thread and no database.
- *A stop:* the compose file gives the time, the server takes no new connection (a balancer
  stops sending first: the Kubernetes example waits before the signal), deadlines in flight are
  clamped to it, a drain shorter than the longest call is refused, and what a stop cuts is
  said (`stop.cut`).

Built on 2026-11-29, by an engineer whose session ended before it was checked, then taken over
and finished. Where the build departed from ADR-0029 or said more than it, the record's text
was changed, and its "What building it found" says what and why, with the wave's numbers.

**E2. Instruments.** How the later waves are known to be right, and what production shows.

- Beside E1, in new files only: fuzzing of every parser of untrusted input; the API
  exercised from its own contract; the review and action states tested as a machine; the
  reference model.
- Then, since they share E1's files: *one clock* (81 direct reads to 0, and the 30 monotonic
  ones settable); *fail points* at every commit and every upstream call; *the simulator*,
  which drives the decision and the server's look-ups as well as the store, on both
  databases, with seeded ids and nonces. It is done when it finds today's hold fault in the
  unmodified code from a seed, and the same seed gives the same history twice.
- *Traces and metrics* through `opentelemetry-api` alone, with nothing a patient wrote:
  service levels are defined and computed each day; alerts wait for someone to page.
- *A formal model* gates CI only if the simulator's traces can be checked against it;
  otherwise it stays a note in E4's record.
- Then, in `providers/` only, with a record of their own, since E1's design review showed
  that both change decisions: `repeat` and `check` asking at once (runs asked together all
  answer inside a deadline that runs asked in series overrun, so fewer decisions are capped),
  and a breaker for each upstream (an open one fails calls that might have succeeded). Each
  is measured on a live upstream, states what it does to what automates, and never reaches
  an evaluation or a job, which would spend the rest of a dataset on a ten-second fault.

Built on 2026-12-05 and 2026-12-06 (ADR-0031, `notes/plans/e2-instruments.md`), test first, in
eight tasks on `eng/e2-instruments`; two independent reviews of what was built come before the
merge. What it found and measured:

- *One clock:* direct reads 81 to 0 outside `core/clock.py`, two exemptions held by function (a
  stuck socket's watchdog, a pattern's meter of CPU), and a token's times read on the same clock.
- *Fuzzing:* 73 targets over 49 modules, and every one of the package's 215 modules placed on an
  inventory held to `src/`. Six defects found and fixed, each kept in the corpus.
- *The contract:* every operation of the API's document (89, 89, 104 and 177 in four
  deployments) reached by a caller whose role holds its permission. An error now repeats no value
  it was sent: the changelog lists the messages reworded for it.
- *The simulator:* the three live hold faults of 0.3.0 found in unmodified code from committed
  seeds, on both databases, and a fourth window it found: on the instance that sets a hold, a
  decision begun between the hold's commit and that instance forgetting what it kept is
  automated past it (E4's, with the other three). Six planted faults found, 6 of 6. The same
  seed gives the same run twice and on either database.
- *Traces and metrics:* four spans and eight instruments, none carrying what a patient wrote
  under any PHI mode (the canary); 2.02 µs a recorded decision with nobody listening. Daily
  service levels for whoever operates the deployment: `GET /api/system/slo`, `mendari system
  slo`.
- *Not here:* the formal model does not gate (deferred to E4's record: ADR-0031, Alternatives);
  `repeat` and `check` at once, and the breaker, wait for ADR-0032. E4's record settled the
  model (ADR-0037): an explicit-state model in Python, `tests/sim/protocol_model.py`, no TLA+,
  bound to the code by checking the simulator's and the `retries` job's traces against its
  transition relation (`tests/test_protocol_model.py`).
- *CI's minutes:* the job `test` took 15.6 to 24.8 minutes on the wave's last three runs, against
  16.2 to 19.3 on main's; the draft's target of 2 minutes added is not shown met (ADR-0031, Cost
  and yield).

**E3. The write path.**

- *One statement under the lock,* for every exclusive session; an exemption is named and
  bounded. Bytes are written before the lock.
- *A ceiling on a decision's round trips* through the route, in all.
- *Room for what E4 adds:* the hold's revision and the key's reservation are conditions of
  the one write, not statements beside it.
- Its record decides how the write runs under row-level security, so that E7 does not
  rewrite it.
- Tried first, as throwaway versions: one query of several statements with the hash in SQL,
  pipeline mode, and a function, each through PgBouncer and the hosted pooler; 100,000
  generated events hashed both ways over the stored bytes; one statement against a sequencer
  with two writers that commit out of order.

**E4. The retry contract.**

- *Idempotency keys* on every route that changes something: reserved before any work, and
  committed with the decision. The record says what a repeated answer carries under each PHI
  mode, and the key sent to an agent's service derives from the caller's.
- *A hold is a line on the chain:* a release commits only in a transaction that read the
  hold it depends on, and a decision is recorded only after the same check. One function
  checks the order, in `audit verify` and in the simulator.
- *A release is a signed statement* with a stated lifetime, for one audience, naming the
  decision, the action and a hash of its arguments (JWS with EdDSA; the keys published and
  rotated). An effect that cannot be undone is checked online.
- *An effect has a receipt,* and what has none is listed.
- *One Python client* with retries and keys built in, tested against the contract.

Done when the simulator holds these, and this scenario is a permanent test, written first and
failing: one queue assignment through two instances, the answer dropped around both commits,
retries at once, a hold during the run, and the instance killed between the reservation and
the commit, with held drafts, under each PHI mode. It ends with one decision, at most one
assignment, a receipt or a state that says it is unresolved, and the record of which
governance revision allowed it.

**E5. The log.**

- *Its specification and test vectors first:* whether "these are all the events of this
  decision, up to this head" is provable (a link to the organization's previous event in
  every leaf is the cheap way); a leaf with no free text and a nonce; what a head reveals of
  volume, on a tree every tenant shares or one for each; what stays provable after an
  erasure, a purge or a key destroyed; who distrusts whom in each form.
- *A Merkle tree* over the events, a signed head at every batch, and the old chain's head as
  its first leaf.
- *A receipt with each decision,* checked offline, under PHI mode `hash` too.
- *Each head extends the last,* by proof; heads exported where the operator cannot rewrite
  them (at a site, the backups folder and the system log; verified from that folder alone on
  another machine), and a client keeps the last head it saw, so a split view is caught.
- *A second verifier* in TypeScript, sharing no code with the engine, which CI runs against
  the first and which also runs in a browser.
- *The registry the same:* its client checks inclusion and consistency, refuses a head older
  than a stated age, and reads the recalled set each head commits to.
- Countersigning by outside witnesses comes after these.

**E6. Replay, upgrades and recovery.**

- *A decision is replayed* from its record alone, and a corpus of each release's records is
  committed.
- *The last release's suite passes on this one's schema;* migrations expand, then contract;
  each release has a drill of going back.
- *A restore reconciles by itself,* from a journal kept apart from the database; a site
  archives continuously, and a backup counts once it is off the machine. How much may be
  lost and how long recovery may take are stated for each form, and a drill measures both.

**E7. Tenancy, keys and data.**

- *Every table that holds an organization's data has the column* (a migration that expands)
  *and a forced policy;* the application's role does not own the tables.
- *The database refuses an impossible row.*
- *An inventory of every column that can hold a patient's text,* and an erasure test.
- *A key for each organization,* wrapped by a key manager; the record says what that is at a
  site with no cloud.
- *Texts that cannot leak by type.*
- *Data:* 1 and 10 million events seeded, with ceilings of time and memory, and a soak.

## The numbers

| Wave | What is reported |
|---|---|
| Every wave | Decisions a second and p50 with the database at 0, 1 and 5 ms (185, 36 and 11 today). A decision's round trips through the route, in all and under the lock (17 and 6). The evaluation at 326 of 600. CI's minutes and its flaky tests |
| E0 | Contract violations between modules (0). Lines in the largest module (6,482 today). Branch coverage of `core/` and the mutation score of the gate code, as baselines: `core/` 96.50% of statements and 92.75% of branches (10,904 of 11,299 and 3,478 of 3,750; the package 96.32% and 92.20%, 39,882 of 41,406 and 12,132 of 13,158, every file measured, the gate code's every line and branch run), and of the gate code's 2,134 mutants 2,119 killed and 15 equivalent, a score of 100% over the bodies of the functions mutmut mutates, the validators' and properties' work included, the arguments of `len` and `isinstance` and the words of f-strings included (`scripts/run_mutmut.py`), every mutant mutmut stops at its time limits judged by its tests run again alone; the 24 functions with no mutant recorded with why, and the values at module and class level held as written by `tests/test_gate_constants.py`, its bounds each at its edge, each dataclass field, parameter default and decorator with them (CI's report of pull request #397 on 0.2.2, run 47468540841, 2026-12-04). Published artifacts the release verified (all) |
| E1 | Writes accepted from 0.1.2 and 0.2.0 after the migration (0). The longest wait behind a stalled holder (inside the bound). Decisions decided and not recorded under saturation (0) |
| E2 | Planted faults the simulator finds (all: 6 of 6, and the three live hold faults of 0.3.0 from committed seeds on both databases, with a fourth window it found, E4's). Direct clock reads (79 to 0, two exemptions held by function) |
| E3 | Statements under the lock for a write (1 at most). Decisions a second at 5 ms (at least today's same-machine 185) |
| E4 | Duplicate effects in 10,000 retried requests with dropped answers (0). Releases chained after a hold that covers them (0, in histories and nightly in production) |
| E5 | Tamper cases the second verifier catches (all). Commit to signed head, p99 (222 to 232 ms at the default batch of 200 ms, Postgres 0, 1 and 5 ms away, 8 callers; measured 2026-12-11, load 1.6 to 7.2: ADR-0039, "What it costs") |
| E6 | Past decisions replayed the same (all of the corpus). Decisions lost and minutes to ready in the drill. Steps by hand in a restore (0) |
| E7 | Tables with an organization's data and no forced policy (0). Another tenant's rows visible (0). Keys in the environment (0). Time and memory at 10 million events |

## What is tried first

The program's review named what could sink a wave, and the experiment that would settle each
before the wave is designed:

- **E2, a scheduler that can see a blocked thread** (the store blocks inside the database's
  client): a baton scheduler with points at a session's opening, each statement, the commit
  and each upstream call; the lock taken with the non-waiting call in simulation; SQLite
  with no busy wait.
- **E2, model against code:** the Python reference model first, then 1,000 of the
  simulator's traces checked against the formal model. If binding them costs more than a few
  days, the formal model does not gate. Settled by ADR-0037: the model is
  `tests/sim/protocol_model.py`, checked against every trace of the permanent scenario and of
  the `retries` job rather than a fixed 1,000.
- **E3, one round trip through the hosted pooler with the same hashes,** and one statement
  against a sequencer (above).
- **E4, a key reserved across a long decision and a crash:** the permanent scenario, written
  first as a failing test.
- **E5, what an erasure leaves provable,** on paper: five cases (an input erased, a
  retention purge, an organization's key destroyed, a note erased, a hold's reason that
  names a person) against each claim. A claim that needs erased data is dropped.
- **E5, a receipt under PHI mode `hash`:** issued, then verified with only what the caller
  holds. It fails today (the answer is not the record that is hashed, and the input's hash
  is keyed): a salted commitment whose salt the caller keeps, as notes already have.
- **E5, the receipt's latency and the signer:** p50 and p99 with batches every 50, 200 and
  1,000 ms, and decisions that continue while the signer is down.
- **E5, the registry's log:** a recorded registry served forked, rolled back, and with a
  recall withheld. Inclusion and consistency catch the first two only.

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
- "Asking again never gets a more automated answer." It changes decisions, so it is a change
  of policy with a record of its own, and what it costs in automation stated.
- A TypeScript client, MCP over HTTP and compound policy rules: features.
- More than one region, and a database that fails over by itself. Named here so that it is a
  decision and not an omission: a site runs one machine, and the hosted service one primary.
