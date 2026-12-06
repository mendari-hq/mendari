# ADR-0031: Instruments — one clock, fuzzing, contract & machine tests, deterministic simulation, and PHI-free telemetry

## Status
Proposed (revised after independent design review `e2-plan-review/REPORT.md`)

Drafted on 2026-12-05 for wave E2 of the engineering program (`notes/engineering.md`, statements 1,
11 and 12 of `docs/engineering-standard.md`), then reviewed before any code by an engineer who
wrote none of it (`handoff/e2-plan-review/REPORT.md`, in the lead's working notes outside the
repository: 4 Critical, 9 High, 6 Medium, 3 Low, 2 Nit — all 24 findings incorporated below).

Wave E2 changes **no table** (`mendari-engine/3` and `mendari-registry/2` stay unchanged, so any
release carrying it can be taken back to 0.3.0), adds **no dependency** (using `opentelemetry-api`
and `hypothesis`, both already locked in `uv.lock`), changes **no decision** (the demo agent stays
at 326 of 600 automated), and adds **0** database round trips and **0** statements under the
chain's lock.

Per `notes/engineering.md`, the two provider-layer changes that alter which decisions automate
(`repeat` and `check` running concurrently, and an upstream circuit breaker) are kept out of this
record and wait for their own record (ADR-0032) after these instruments land.

## Context

Read from the 0.3.0 tree (`586fdc00`, 2026-12-05):

- **Time has 139 clock sites outside one module.** `src/mendari/core/clock.py` already centralizes
  local calendar days (`today()`, `local_date()`, `seconds_until_tomorrow()`), but an AST audit of
  `src/mendari/` finds **81** direct wall-clock calls (57 `datetime.now`, 24 `time.time`) across
  41 modules, **53** direct monotonic/perf-counter calls (48 `time.monotonic`, 5 `time.perf_counter`,
  including `providers/deadline.py`'s imported alias) across 19 modules, and **5** non-call default
  argument bindings (`= time.monotonic` in `evals/store_jobs.py:280`, `server/cds_clients.py:213`,
  `server/recalls.py:162`, `server/system.py:1267`, and `= time.time` in `standards/bulk.py:72`).
  Two non-clock primitives are intentionally separate: `core/patterns.py` makes 5 `time.thread_time()`
  calls to meter per-thread CPU work for bounded RE2 execution, and `core/db.py:_Watchdog`
  (`core/db.py:635, 658`) uses OS `time.monotonic()` on a daemon thread to cancel stuck TCP sockets
  (moving `_Watchdog` onto a virtual clock would kill live Postgres sockets when a test advances
  simulated time). `datetime.fromtimestamp()` (`server/auth.py:1269`) converts a numeric JWT claim
  rather than reading a clock.
- **Chained event timestamps come from each serving process's wall clock.** Both
  `core/audit/_chain.py` (`_append_many`) and `hub/registry.py` (`record_event`) stamp `created_at`
  with Python's `datetime.now(UTC)`. On multi-instance serverless deployments (Vercel) or
  multi-replica sites, clock skew between instances lets a higher `seq` carry an earlier
  `created_at` than the event before it.
- **Concurrency and crash faults are tested by ad-hoc threads, not a seeded scheduler.** Existing
  tests prove chain integrity under concurrent writers (`tests/test_audit_integrity.py`) and
  restore verification (`tests/test_restore.py`), but no deterministic scheduler drives
  interleavings and crashes from a seed against a reference model on both SQLite and Postgres.
  Three real hold-window faults exist in unmodified 0.3.0 today:
  1. *Single-instance decision TOCTOU (`core/decision.py:968` -> `:1059`):* `Decision.decide()`
     reads `hold_source` before opening `store.record()`, so a concurrent `hold_automation()` that
     takes the chain lock in between commits `automation.held` before `decision.created` (`AUTO`).
  2. *Single-instance action-authorization TOCTOU (`core/decision.py:613` -> `:649`):*
     `Decision.authorize_action()` checks `automation_stopped()` before calling
     `store.propose_action(...)`, allowing an automated action release after `automation.held`.
  3. *Cross-instance cache (`server/serving.py:62, 524-547`):* `HOLD_SECONDS = 5.0` caches
     `hold_for()` inside `build_serving`'s `held` closure per process, so a hold set on instance B
     is invisible to instance A for up to 5 s while instance A commits `decision.created` (`AUTO`)
     after `automation.held`.
  Wave E4 closes all three by making a hold a line on the chain; wave E2 proves its simulator by
  catching them in unmodified code from committed seeds.
- **Untrusted parsers, the OpenAPI contract, and the review/action lifecycle lack systematic
  generative testing.** Property tests exist in 11 test files, but none fuzzes every parser of
  untrusted input, none drives all **176** OpenAPI operations across deployment modes (88 in open
  mode, 103 in memberships + encrypt, **176** across 157 paths with `MENDARI_REGISTRY=on` +
  `MENDARI_AGENT_STORE=on` + `MENDARI_REGISTRY_REVIEW_ORG`), and none runs a stateful machine with
  a reference model over reviews, held texts, held actions, outcomes, holds, and workflow runs.
- **Production observability stops at the security log.** `server/security_log.py` writes one
  allow-listed JSON line per request and security event, and `opentelemetry-api<1.46` (`1.45.2`
  in `uv.lock`) is already a runtime dependency, yet `src/mendari/` has **0** OpenTelemetry
  imports, no spans or W3C `traceparent` propagation upstream, no metrics, and no daily
  service-level summary.

## Decision

Wave E2 adds six instruments without changing any decision, schema mark, or dependency lock:

### 1. One clock (`src/mendari/core/clock.py`) and database-clock chained timestamps

- **Single source of wall and monotonic time.** `core/clock.py` exposes:
  - `utc_now() -> datetime` (timezone-aware UTC instant),
  - `utc_iso(timespec: Literal["milliseconds", "seconds"] = "milliseconds") -> str`,
  - `epoch_s() -> float` and `epoch_ms() -> int`,
  - `monotonic() -> float` and `perf_counter() -> float` (one monotonic source, one override),
  - `zone()`, `today()`, `local_date()`, `seconds_until_tomorrow()` (derived from `utc_now()` so
    overriding `utc_now()` moves `today()` and `seconds_until_tomorrow()` together).
- **Zero direct clock reads or bindings outside `core/clock.py`.** All 81 wall-clock calls, 53
  monotonic/perf-counter calls (minus `_Watchdog`'s 2 exempted OS socket-timeout reads), and 5
  default-argument bindings across `src/mendari/` route through `core/clock.py` (default arguments
  resolve `clock.monotonic` / `clock.epoch_s` at call time so `clock.override()` always applies;
  `providers/deadline.py:_now` delegates to `clock.monotonic()`).
  - An AST test (`tests/test_clock_source.py`) walks every `.py` file in `src/mendari/` and
    inspects ALL `ast.Attribute` and `ast.Name` references (not just `ast.Call`) to banned clock
    functions (`datetime.now`, `datetime.utcnow`, `date.today`, `time.time`, `time.time_ns`,
    `time.monotonic`, `time.monotonic_ns`, `time.perf_counter`, `time.perf_counter_ns`, and the
    five that read the clock when they are given no time: `time.gmtime`, `time.localtime`,
    `time.strftime`, `time.ctime`, `time.asctime`).
  - Only two narrow, named exemptions exist, each pinned in `tests/test_clock_source.py` by
    file, by function and by how many reads the function makes: a read in another function of
    either file, or one more in a named one, fails.
    1. `core/patterns.py`, `time.thread_time`, 5 reads (`time_budget` 1, `cpu` 1,
       `outside_the_budget` 2, `check_time` 1): a thread's CPU meter.
    2. `core/db.py`, `time.monotonic`, 2 reads (`_Watchdog.arm` 1, `_Watchdog._run` 1): the
       daemon thread that cancels a stuck socket.
  - Non-clock primitives (`datetime.fromtimestamp`, `time.sleep` outside simulation) remain
    permitted.
  - **The tests that set a module's clock by hand.** Eleven now move `clock.override(...)`
    (conftest's `clock_override`): `test_session_store.py`, `test_smart.py`,
    `test_smart_sealing.py`, `test_sessions.py`, `test_monitor_cron.py`,
    `test_signed_checkpoint.py`, `test_rate_limit_cost.py`, `test_job_claim.py`,
    `test_job_held.py`, `test_packet.py`, `test_epic_data_fit.py`. Three keep a seam of their
    own, each for a reason. `test_registry_tokens.py` sets the registry routes' `_now` from
    inside a request's thread, where a context-scoped override does not reach and a
    process-wide one would move every other thread's clock. The deadline tests replace
    `providers/deadline.py`'s `_now`, the one name a deadline reads; `test_decision_deadline.py`
    pins that it reads `clock.monotonic()` when it is called, so an override moves a deadline
    too. `tests/browser/test_agent_store.py` set no clock.
- **A token's validity window is read on the same clock** (`standards/jwt_time.py`). A JWT's
  `exp`, `iat` and `nbf` were checked by PyJWT against `time.time()`, which no override moves:
  a simulator that steps time would have verified tokens on another clock than the one that
  issued them. `jwt_time.decode` has PyJWT verify the signature, the issuer, the audience and
  the required claims with its own time checks off, then checks the three times against
  `clock.epoch_s()` in PyJWT's order and with PyJWT's errors and words, so no caller sees a
  difference (`tests/test_jwt_time.py` holds it to PyJWT's own answers on drawn tokens). The
  three places that verify a JWT call it (`server/cds_clients.py`, `server/backend_services.py`,
  `standards/oidc.py`), and the clock guard bans `jwt.decode` anywhere else.
- **Context-scoped clock override (`clock.override(...)`).** Supports `ContextVar`-scoped overrides
  (and an explicit process-wide mode for multi-thread simulation) for `utc` and `monotonic` time.
  During deterministic simulation, monotonic time is stepped deterministically per scheduler tick
  so `DecisionResult.latency_ms` (which feeds `record_sha256`) replays byte-for-byte identically.
- **Database clock for chained events (+0 round trips, +0 lock statements, 1 index scan).**
  - Both `core/audit/_chain.py` (`_append_many`) and `hub/registry.py` (`record_event`) replace
    their single head `SELECT` with one `LEFT JOIN` query (`core/db.py` `chain_head`) returning
    `(seq, hash, created_at, db_now)` in a single backward PK index scan (always 1 row even on an
    empty table, guaranteeing `hash` and `created_at` come from the same row):
    ```sql
    SELECT h.seq, h.hash, h.created_at, <db_now> AS db_now
    FROM (SELECT 1) AS seed
    LEFT JOIN (SELECT seq, hash, created_at FROM <events> ORDER BY seq DESC LIMIT 1) AS h ON TRUE
    ```
    where `<db_now>` is:
    - **Postgres:** `to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"')`
    - **SQLite:** `strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')`
  - **Monotonicity clamp:** compare `datetime.fromisoformat(prev_at)` against
    `datetime.fromisoformat(db_now)`. If `prev_at` parses newer (e.g., NTP backwards step or
    mixed-precision legacy row), stamp `prev_at` verbatim so chained `created_at` never moves
    backwards across instances or restarts. All rows in one `_append_many` batch share the clamped
    timestamp.
  - **A head whose time cannot be compared** (not a timestamp, or one with no offset: only an
    altered database holds such a row) refuses the write by name: `ChainHeadUnreadable`, a `503`
    that says the table and the row's `seq` and what to do, where a bare `TypeError` stopped
    every write with nothing to go on. Nothing is written after such a row.
  - **Override behavior:** `clock.override(..., chain_uses_clock=False)` (default) keeps chained
    events on the database clock so multi-instance clock-skew tests (+60 s vs -60 s Python clocks)
    prove chained timestamps still follow the database monotonically. Setting
    `chain_uses_clock=True` (for deterministic simulation replay and backdated-retention tests)
    stamps `clock.utc_iso("milliseconds")`.
  - Because `created_at` keeps its exact `YYYY-MM-DDTHH:MM:SS.mmm+00:00` format and no schema,
    event kind, or payload key changes, `tests/pins/mendari-engine-3.json` and
    `tests/pins/mendari-registry-2.json` remain unchanged.

### 2. Fuzzing every parser of untrusted input (`tests/test_fuzz_*_parsers.py`)

- **One property** (`tests/support/parser_cases.py`, `fuzz`). A parser given anything its
  boundary can receive returns, or raises the error it documents, and nothing else: never an
  `AttributeError`, `KeyError`, `TypeError`, `IndexError`, `RecursionError`, `UnicodeError`,
  `ZeroDivisionError` or any other the caller was not told of. It also ends: one input costs at
  most 5 s of the test thread's CPU (a pattern that takes thirteen seconds to check stops a
  server as surely as one that raises). A target is a few lines: its strategy, the errors its
  parser documents, and the call.
- **The input is what the boundary can really receive**, not what is well-formed: raw bytes for a
  file, any JSON value for a body, any text for a header or a query, and near-valid forms of the
  parser's own format, which reach the code behind its first check. The forms this record names
  are in every strategy that can hold them, by name: duplicate keys, deep nesting (to the depth
  the interpreter's own reader takes: nothing deeper can arrive as JSON), huge integers, lone
  surrogates, `!!binary`, NaN and Infinity.
- **72 targets over 48 modules**, in three files so `--dist loadscope` and `coverage-run` spread
  them over workers: `tests/test_fuzz_core_parsers.py` (20: an agent's files and their loader, a
  decision's input and how deep JSON from outside nests, patterns and templates, a workflow
  run's ids, sealed values, a signed checkpoint, a proposed action),
  `tests/test_fuzz_standards_parsers.py` (23: what a FHIR, CDS
  Hooks, SMART, Bulk Data or OpenID Connect party sends) and
  `tests/test_fuzz_server_hub_parsers.py` (29: what a caller, a provider and a registry send, the
  MCP server's lines, and what the agent kit reads).
- **The inventory is held to `src/`** (`tests/support/fuzz_inventory.py`). Every module of the
  package is on one reviewed list, under where what it reads comes from: fuzzed directly (48,
  each with the file whose target calls it); reached only through a fuzzed parser's entry
  point, or only once a fuzzed parser checked the input (18, each with that parser); read over
  HTTP after the framework read the request into the route's model (28: the contract test's);
  the operator's own files and the store's own rows (84); and what takes nothing from outside
  the process (33). A module on no list fails `tests/test_fuzz_core_parsers.py`, and so does a
  listed one that no longer exists, or one listed as fuzzed that no target of its file imports:
  a new parser cannot arrive unseen.
- **The corpus** (`tests/fixtures/fuzz/`, `tests/test_fuzz_corpus.py`). Each input a sweep found
  is minimized and kept with what the parser did with it and what holds it now, and is run
  through its target every time.
- **How much.** CI runs each target on 25 inputs, the same ones every time
  (`derandomize=True, database=None, deadline=None`), beside the forms a target names and the
  corpus. `MENDARI_FUZZ_EXAMPLES=<n>` runs `n` inputs from fresh seeds instead, for a sweep, and
  a failure prints the input and how to run it again.

### 3. Contract-driven API testing from Mendari's own OpenAPI document (`tests/test_openapi_contract.py`)

- Reads the live `app.openapi()` schema across **four** deployment configurations so the full
  mounted surface (**176** operations across **157** paths) is covered:
  1. Open mode (88 ops)
  2. Sign-in (`claims`) mode (88 ops)
  3. Memberships + `encrypt` mode (103 ops)
  4. Memberships + `encrypt` + `MENDARI_REGISTRY=on` + `MENDARI_AGENT_STORE=on` +
     `MENDARI_REGISTRY_REVIEW_ORG` (176 ops)
- **A seeded world** (`tests/support/contract_world.py`). An operation asked with made-up
  identifiers is refused at the door, and the test then holds nothing of what the operation
  does. Each deployment serves six fixture agents and holds what its operations act on, made
  through the API where a route makes it: decisions that await review, are automated or run in
  shadow mode, each with held texts and held actions; a hold, an approval, a key, a connection,
  an EHR's launch; with memberships, an invitation, a member, a request to join and a round of
  texts to grade; with the registry and the store, a claimed namespace with a key, a token and a
  published version, a verified site with a ticket and a report, a stored draft, a dataset, a
  job run to its report and a promotion. A path's identifiers are real ones. Nothing leaves the
  process: the EHR, a name's lookup, every agent's service and the alert webhook are answered
  in the test (with sign-in on each agent's service is live there, since canned answers never
  automate with sign-in and a world holds an automated decision in every mode).
- **Each operation is asked by a caller whose role holds its permission**, the least role that
  grants it (`server/auth.py` `PERMISSIONS`), never by one administrator for all. A recipe names
  another caller only where the route itself asks for more than its permission: the
  deployment's operator, an author who may also read inputs, another organization's
  administrator (a registry's reviewer never decides on their own organization's claim), a
  person of no organization, an EHR's launch, a publisher's token.
- **Reached.** Every documented operation answers under 400 to its own request, in every
  deployment that has it: 88, 88, 103 and 176 of them. A list holds what cannot, with a reason
  each (`UNREACHED`); it is empty, and an operation on it that does answer fails the test.
- **Asked three ways.** Its own request; the same request for what is not there (the path's
  identifiers ones nothing has); and, once in the first deployment that has the operation, the
  same request again with a marker in each place a caller's value can go: every property of
  the body in turn, an item of every array, a key of every map, each branch of an `anyOf`, every
  query parameter. Each marked request is made as its recipe makes the operation's own, so that
  what a request used up (a review resolved, a key revoked, a version deleted) is there again
  and the next reaches as far. One kind of body it reaches no further than the door of: a
  signed record (a site's ticket and report, a yank, a publisher's evaluation) with a field
  changed is a bad signature, refused before the field is read. The fuzz files hold those
  parsers (section 2).
- **What every answer is held to**, whatever its status:
  - never a 5xx, and `X-Request-Id` on every answer;
  - a `204` has no body, an NDJSON answer parses line by line;
  - every `/fhir/*` answer (an `OperationOutcome` for an error included) validates structurally
    via `standards/fhir_structure.py`;
  - every `/api/*` error is Mendari's envelope (`detail`, `request_id`);
  - every `/api/*` and `/registry/*` JSON answer under 400 conforms to the schema the document
    declares for it.
- **What conforming to its schema holds today.** For most operations, little: of the 158 that
  declare a JSON answer in the fullest deployment, all but 14 declare "an object", "a list" or
  "anything" and no field, because the routes answer plain dictionaries. The answers that
  matter most now declare what they always hold, in `responses` only (the route answers what
  it did, and the document says which fields are always there, any other key allowed):
  a decision (`DecisionAnswer`, `POST /api/agents/{namespace}/{name}/decide`), a decision as the
  trail answers it (`TrailRecord`: `GET /api/audit`, `GET /api/audit/{decision_id}`, the review
  queue `GET /api/review`), and the queue's counts (`PendingByAgent`, `GET /api/review/summary`),
  all in `server/shared.py`. For the others the check holds that the answer is JSON of the
  declared kind and no more. That is a limit of the document, not of the test: a route gains
  from this check when its answer gains a model.
- **No echo: an error repeats no value it was sent.** No answer of 400 or more holds the marker,
  wherever it was put. The rule, exactly: an error may name an identifier taken from the path,
  which is in the URL the caller sent and tells them which resource was not found; it may not
  repeat a value of the body or of the query string (case text, a name, a label, a key the
  caller made up), which end up in logs and in a browser's console. So an error says which by
  its place (`reports[1]`, `scope 2 of 3`, `feedback[0]`) or by what there is to choose from
  (`it has ['router', 'screen']`), and a validation error's `loc` holds the route's own names
  and positions only (`server/errors.py` `own_words`). One kind of body is not a caller's value
  in this sense: an agent's own files. The answer that says why an edited version does not
  load names what is wrong in them, as a compiler does (the store looks for PHI in a version's
  files before it keeps any), and the marker goes in every other place of that body. And one
  answer names a query's key: a FHIR search asked to be strict (`Prefer: handling=strict`) says
  which search parameter it does not know, at most 64 characters of it, as FHIR's servers do
  (that name is how such a client learns which parameter was refused; without the header the
  parameter is passed over). The test asks every search so, and holds the allowance by name:
  every search uses it, and nothing else may.
- **The corpus** (`tests/fixtures/contract/`). Each request, or the few in a row, that once got
  an answer the contract forbids is kept with its fix and asked every time.

### 4. Review & action stateful machine and Python reference model (`tests/sim/reference_model.py`, `tests/test_state_machine_*.py`)

- `tests/sim/reference_model.py` defines the pure-Python reference model over decisions (live and
  shadow, workflow-linked and unlinked, with held texts and proposed actions, under risk caps and
  active holds), reviews (`resolve_review` confirm/override, held-text verdicts, `deny_actions`,
  `release_actions` by-name rules), `authorize_action`, `record_outcome`, `record_feedback`, and
  `hold_automation` / `lift_hold`, plus `check_hold_order(events, decisions_by_id)`:
  - Because `decision.created` chains `{"record_sha256", "org"}` (not `outcome`, `agent_id`, or
    `agent_digest`), `check_hold_order(events, decisions_by_id)` reads both the chain events and
    the `decisions` metadata map (as `AuditStore.verify()` already loads in one snapshot) and flags
    any `decision.created` (`outcome == AUTO`) or automated `action.proposed` (`disposition ==
    "released"`, not post-review human release) that appears after a covering `automation.held`
    and before its `automation.lifted`.
- **The model is the oracle, and it can fail** (`tests/test_reference_model.py`): on real
  chains, `check_hold_order` flags an automated decision made after a hold of each scope that
  covers it and an action with an effect released after one, and passes the same chain once the
  hold is lifted, a hold that does not cover the decision, a read, and a reviewer's release.
- **The machine** (`tests/sim/review_machine.py`) drives real decisions, reviews, actions and
  holds beside the model, and after every step the decisions the step touched must be what the
  model says. It has two parts on the same steps. A fixed walk meets every case the model
  names, once each at least, and fails if it met less: each kind of review (confirming,
  overriding, an abstention's; each text released or withheld; an action named, left out or
  denied), each reason a review releases an action only by name, each scope of hold, an action
  asked for in each state of a decision, a later step capped only through what its parent
  follows. Then Hypothesis draws random sequences of the same steps, steered so that each state
  of a decision comes up as often as the others.
- **What must be refused is tried, and must change nothing:** a second review of a decision
  that has one, a review of an automated or a blocked decision, verdicts or named actions that
  are not the decision's, a decision that would join two workflow runs or mix a live run with a
  shadow one, an outcome for a decision still awaiting its review.
- **How much.** 300 sequences of up to 40 steps on SQLite; on Postgres the walk whole and the
  first 30 sequences, on one store and one schema (a step costs about ten times as much there,
  and the rules of a review or a gate are the model's, held on SQLite). CI runs the same
  sequences every time; `MENDARI_FUZZ_EXAMPLES=<n>` runs `n` from fresh seeds.
- Split into `tests/test_state_machine_sqlite.py` and `tests/test_state_machine_postgres.py` so
  `--dist loadscope` and `coverage-run` run them in parallel.
- The state machine's fixture agent is bounded to **<= 2** held texts and **<= 2** proposed actions
  per decision so Postgres runs stay strictly within `tests/baselines/lock_ratchet.json`
  (`_Decisions.record`: 22 statements; `_Review.resolve_review`: 11 statements).

### 5. Fail points (`core/failpoints.py`), seeded IDs (`core/ids.py`), and deterministic baton simulator (`tests/sim/`)

- **Zero-overhead fail points (`src/mendari/core/failpoints.py`).**
  - Guarded by a module-level boolean `_ENABLED = False`; production overhead is a single false
    boolean check with zero allocation and zero locking.
  - Named points cover every commit boundary, lock boundary, hold check, and outbound upstream
    call:
    - `db.session.open`, `db.statement.before`, `db.statement.after`, `db.commit.before`,
      `db.commit.after` (`core/db.py`),
    - `decision.hold.after_read` (`core/decision.py:968`), `decision.authorize.after_hold_read`
      (`core/decision.py:613`), `decision.record.before`, `decision.record.after`
      (`core/decision.py`),
    - `upstream.provider.before`, `upstream.provider.after` (`providers/http.py`),
    - `upstream.fhir.before`, `upstream.fhir.after` (`standards/fhir_client.py`),
    - `upstream.alert.before`, `upstream.alert.after` (`alerts.py`).
- **Seeded IDs and nonces (`src/mendari/core/ids.py`).**
  - Exposes only what production actually calls: `uuid4()`, `token_hex(nbytes)`, and
    `token_bytes(nbytes)` (production default: stdlib `uuid.uuid4`, `secrets.token_hex`,
    `secrets.token_bytes`; no unused `urandom()` or `token_urlsafe()`).
  - Routes `core/decision.py`, `core/actions.py`, `core/phi.py`, `core/session_seal.py`,
    `core/written.py`, `core/audit/_notes.py`, `core/audit/_governance.py`,
    `core/audit/_feedback.py` through `core/ids.py`. Under `ids.seeded(seed)` (simulation/tests
    only), draws deterministically from an isolated `random.Random(seed)` so repeated runs produce
    identical IDs, salts, AES-GCM nonces, `note_ref`s, and SHA-256 chain hashes.
- **Deadlock-free baton scheduler (`core/db.py` simulation hook + `tests/sim/`).**
  - **Postgres non-waiting exclusive lock:** in simulation mode, `_transaction` executes
    `BEGIN ...; SET LOCAL ...; SELECT pg_try_advisory_xact_lock(K) AS acquired`, drains all
    result sets via `while cursor.nextset():` to read `acquired`, and whenever `acquired is False`,
    rolls back and **exits `pool.connection()`** before notifying the baton scheduler
    (`blocked_on_lock`) and yielding — retrying from outside `pool.connection()` once unblocked.
  - **Postgres pool sizing:** simulation constructs Postgres backends with
    `Bounds(readers=max(8, n_workers + 2), writers=max(4, n_workers), lock_s=0.001)` so no worker
    exhausts the reader pool or blocks on row locks while holding the baton.
  - **SQLite non-blocking WAL:** simulation always uses **file-based SQLite WAL** (never
    `:memory:`, whose single `RLock` serializes readers and writers). `Bounds.sqlite_busy_s` and
    `_at_most` stay unchanged (`lock_s=0` remains the documented "off" sentinel returning
    `SQLITE_LONGEST_WAIT_S`); instead, when non-blocking simulation mode is active,
    `SqliteBackend._connect` bypasses both `sqlite_busy_s` and `_at_most` and sets `waited = 0.0`
    directly so `SQLITE_BUSY`/`SQLITE_LOCKED` raises immediately and yields to the scheduler.
  - **`db.retried()` under simulation:** routes retry jitter and sleep through a simulation hook
    (seeded PRNG + baton yield + simulated clock step, never unseeded `random.uniform` or real
    `time.sleep` while holding the baton).
  - **Multi-instance `Serving` without thread leaks:** `build_serving` accepts
    `recall_background: bool = True`; simulation passes `recall_background=False` so creating two
    instances to exercise `build_serving`'s `held` closure / `hold_cache` spawns zero background
    `RecallWatch` threads.
- **Exit criteria (Statement 1):**
  1. **Bitwise deterministic replay:** running the same seed twice on SQLite (and twice on
     Postgres 16.16) under `clock.override(..., chain_uses_clock=True)` + `ids.seeded(seed)`
     produces the exact same schedule trace, event sequence, `latency_ms`, and final chain head.
  2. **Live 0.3.0 hold faults caught from committed seeds (`tests/sim/seeds.json`):** reproduces
     all three unmodified 0.3.0 hold faults (single-instance `decide` TOCTOU, single-instance
     `authorize_action` TOCTOU, and cross-instance `HOLD_SECONDS` cache) on SQLite and Postgres
     via `check_hold_order(events, decisions_by_id)`.
  3. **Six planted faults caught (`tests/test_simulator_faults.py`):** all 6 planted faults
     (`PF-1` missing chain lock verified on Postgres, `PF-2` double review resolution, `PF-3`
     held text released without verdict, `PF-4` denied action released, `PF-5` workflow-run
     upstream cap ignored, `PF-6` silent drop on commit failure) are injected strictly from test
     code (zero conditional branches in `src/mendari/`, protecting 100.00% mutation score) and
     **all 6** must be caught on CI.

### 6. PHI-free traces, metrics, W3C trace context, and daily service levels (`core/telemetry.py`, `core/slo.py`)

- **OpenTelemetry API only (`opentelemetry-api`, zero new dependencies, clean test isolation).**
  - `src/mendari/core/telemetry.py` wraps `opentelemetry.trace.get_tracer("mendari")` and
    `opentelemetry.metrics.get_meter("mendari")`, with a context-scoped override
    (`telemetry.override(tracer_provider=..., meter_provider=...)`) so tests never latch OTel's
    global one-shot `Once` provider guard across xdist workers. One isolated subprocess test
    verifies standard host-level `trace.set_tracer_provider` / `metrics.set_meter_provider`.
  - **Mandatory exception safety (anti-PHI leak):** `start_span(...)` MUST pass
    `record_exception=False, set_status_on_exception=False` to `tracer.start_as_current_span(...)`
    (disabling OTel Python's default recording of `str(exc)` and tracebacks into span events and
    `status.description`). On exception, `start_span` sets only
    `mendari.error.type = type(exc).__name__` and `Status(StatusCode.ERROR, type(exc).__name__)`,
    then re-raises.
  - **Aligned allow-lists (`SPAN_ATTRIBUTES` and `METRIC_ATTRIBUTES`):**
    - `SPAN_ATTRIBUTES`: `http.request.method`, `http.route` (template only),
      `http.response.status_code`, `mendari.org` (verified `tenancy.current()` only),
      `mendari.agent.id` (resolved `Agent.id` only — never raw path params),
      `mendari.agent.version`, `mendari.decision.outcome`, `mendari.decision.priority`,
      `mendari.decision.shadow`, `mendari.decision.workflow_linked`, `mendari.db.kind`,
      `mendari.db.exclusive`, `mendari.db.outcome`, `mendari.provider.slot`,
      `mendari.provider.variant`, `mendari.provider.outcome`, `mendari.error.type`.
    - `METRIC_ATTRIBUTES` (low-cardinality subset, keeping `mendari.org` off high-volume metrics):
      `http.request.method`, `http.route`, `http.response.status_class`, `mendari.agent.id`
      (resolved `Agent.id` only, capped/bucketed to `"other"` past `MAX_METRIC_AGENTS = 64`),
      `mendari.decision.outcome`, `mendari.decision.priority`, `mendari.decision.shadow`,
      `mendari.decision.workflow_linked`, `mendari.provider.slot`, `mendari.provider.variant`,
      `mendari.provider.outcome`, `mendari.db.kind`, `mendari.db.exclusive`, `mendari.db.outcome`,
      `mendari.store.wait`, `mendari.shed.reason`.
    - Every emitted attribute is filtered through its allow-list; values are truncated to 200 chars
      and stripped of control characters.
  - **Span & metric placement:**
    - ASGI request span + `mendari.http.requests` / `mendari.http.duration_ms` in
      `server/security_log.py` (skipping `/api/health*` probes; extracting incoming W3C
      `traceparent`/`tracestate` when valid).
    - Decision span + `mendari.decisions` / `mendari.decision.duration_ms` AND provider span +
      `mendari.provider.calls` in `core/decision.py` (where `slot`, `variant`, and resolved
      `Agent.id` exist).
    - DB exclusive-session span + `mendari.db.sessions` / `mendari.store.busy` in `core/db.py`.
    - `mendari.decide.shed` in `server/capacity.py`.
    - Outbound W3C `traceparent`/`tracestate` injection in `providers/http.py`,
      `standards/fhir_client.py`, and `alerts.py`, gated strictly on
      `span.get_span_context().is_valid` (so no SDK + no incoming `traceparent` sends zero new
      headers, no SDK + valid incoming `traceparent` passes context through, and a recording SDK
      propagates its child span context).
  - **PHI canary verification (`tests/support/otel_capture.py`, `tests/test_telemetry_canary.py`):**
    `otel_capture.py` delegates `start_as_current_span` directly through `opentelemetry.trace.use_span`
    so the canary test exercises the real OTel exception hook. Plants a unique canary string in
    patient text, FHIR narrative, draft output, action arguments, reviewer notes, query/header
    inputs, and **an exception `str(exc)` escaping a span**, across PHI modes `off`, `hash`, and
    `encrypt`, asserting **0** canary occurrences in log lines, span names/attributes/events/status
    descriptions, metric names/labels, and error bodies.
  - **What building it found** (telemetry). Where the build departs from the text above, the
    build holds, and `core/telemetry.py` says each as a limit:
    - *FastAPI instruments itself.* The FastAPI this release locks carries its own
      OpenTelemetry telemetry, on by default once a process has providers: a server span with
      the raw path (`url.path`) and the whole query string (`url.query`), and a log record of
      every unhandled exception with its message and stack. So Mendari's apps are made with it
      off, every signal (`FASTAPI_ARGUMENTS`), and the request's span is Mendari's own. The
      test that sets the process's providers runs a plain FastAPI app beside Mendari's as its
      control, and that app hands the listener all three.
    - *A caller's `tracestate` is not read.* It is free text of the caller's choosing (up to
      256 printable characters an entry), and would be recorded on every span of an SDK and
      sent to every upstream service. The standard lets a service at a boundary of trust drop
      it. A `traceparent` is read and passed on: its ids are hexadecimal. What goes upstream as
      `tracestate` is only what a listening SDK put on its own span. A request that already
      runs inside a span (a host's own instrumentation) is that span's child, and its header is
      not read again.
    - *A method is a caller's text.* A method no server knows is `_OTHER` on a span and a
      metric, and the canary found the security log writing it as sent: it says `_OTHER` too.
    - *A body's own key is a caller's text.* The canary found a `422` repeating, in `loc`, a key
      the route's model forbids, whatever its words, as section 3's contract test did in the
      same days: a refusal now says where a body is wrong in the route's own words
      (`server/errors.py` `own_words`), and the canary plants such a key in every body.
    - *Nobody listening is cheaper than a no-op span.* A hook asks whether anyone listens and,
      if nobody does, is handed one shared object: no span, no clock read, no attribute. The
      API's own answer costs half a microsecond while no provider is set, so the process's
      listener asks it on the first observation and every sixteenth after (`ASK_EVERY`): a
      provider set after the process began to work is heard within sixteen observations.
    - *The cap covers what hangs on an agent.* Past `MAX_METRIC_AGENTS` an agent's slot and
      variant are `other` with its id, since each agent brings its own. `mendari.org` is on
      spans only.
    - *A slot's span covers the whole asking of it*, the budget's count and the provider's own
      check included, so each slot of a decision is one span and one count, by `ok` or the code
      its failure is recorded under.
    - *A decision is one the trail records.* `Decision.decide` also decides an evaluation's
      cases, a test's and a probe's, with no store. Counted, a 600-case evaluation would be 600
      decisions on every dashboard and none in the audit trail: a decision made with no store
      has no span and is not counted, and the slots it asks are, as any are.
    - *Spans are for every request but the probes*, static files and pages included; the
      access line stays as it was.
    - A path identifier in a lookup's refusal (`unknown decision <id>`), which section 3 tracks
      apart, is never on a span, a measurement or a log line: the canary test plants a second
      string in every path and searches all three for it.
- **Daily service levels (`src/mendari/core/slo.py`, `GET /api/system/slo`, `mendari system slo`).**
  - `core/slo.py` holds pure computation helpers (outside `core/audit/`, imported by
    `core/audit/_statistics.py` to satisfy all `[tool.importlinter]` contracts; `core/telemetry.py`
    never imports Starlette or `mendari.server`).
  - **Tenant isolation:** on signed-in HTTP requests (`GET /api/system/slo`, already covered by
    `server/auth.py`'s `/api/system(/|$)` -> `operate` rule and verified by
    `tests/test_two_organizations.py`, `test_auth.py`, `test_memberships.py`,
    `test_system_routes.py`), queries are strictly scoped by `_scope()` to the caller's
    organization (matching `GET /api/system/checks`). On CLI (`mendari system slo`) and open mode,
    deployment-wide aggregation is returned (with optional `--org`).
  - **Bounded O(1)/indexed queries over existing tables (`days`: `1..90`, default `7`):**
    - From `decisions` (scoped): daily recorded decision availability (`COALESCE(provider_errors, 0) = 0`),
      latency percentiles (`p50`, `p95`, `p99` via Postgres `percentile_cont` / bounded SQLite
      per-day calculation), outcome mix (`AUTO`/`HUMAN_REVIEW`/`ABSTAIN`/`BLOCK`), pending review
      backlog & oldest pending age (minutes).
    - From `monitor_days` (real table; `MONITOR_KEPT_DAYS = 7`): daily monitoring completeness for
      the last 7 days, and `null` for days older than `MONITOR_KEPT_DAYS`.
    - Audit continuity (O(1), never scanning `audit_events`): `SELECT seq, created_at FROM
      audit_events ORDER BY seq DESC LIMIT 1` (CLI/open mode), plus `system_runs` (`audit.verify`,
      `checkpoint`) and latest checkpoint date/status (omitting `audit_checkpoints.hash` on HTTP so
      deployment-wide chain hashes are never exposed to tenant admins or tripped by
      `test_two_organizations.py`).

## Cost and yield

- **Yield:** Zero change to decisions (demo agent stays **326 of 600** automated). Zero schema
  change (`mendari-engine/3` unchanged). Zero new dependencies.
- **Database round trips & chain lock:** **+0** sessions, **+0** round trips, **+0** statements
  under the chain lock across all 17 `round_trips.json` scenarios and all 101 `lock_ratchet.json`
  sites.
- **Production overhead:** ~30 ns per clock call, ~10 ns per disabled fail point, no-op OTel
  objects when no SDK is configured; verified via `scripts/bench_chain.py` before and after.
- **CI wall-clock:** Splitting fuzzers into 3 files and state machines into 2 files keeps
  `--dist loadscope` and `coverage-run` balanced across xdist workers (target <= 2 min net wall
  time added; measured and recorded on merge).

## Alternatives considered

1. **Atheris / libFuzzer coverage-guided fuzzing vs derandomized Hypothesis + regression corpus.**
   Atheris requires native CPython instrumentation builds and lags Python 3.13 support on CI.
   Derandomized Hypothesis grammar/property fuzzing over every untrusted parser boundary plus a
   committed minimized regression corpus runs natively on Python 3.11–3.13 with zero new
   dependencies and reproducible CI failures; if a native fuzzer is ever added later it feeds into
   the same `tests/fixtures/fuzz/` corpus.
2. **Adding `opentelemetry-sdk` as a runtime dependency.** Rejected: pulls SDK exporters and
   background threads into deployments that never configure OTel.
3. **Formal TLA+ model spike in E2.** Deferred to Wave E4, where the distributed retry/hold
   protocol lands; `reference_model.py` + the 6 planted faults gate CI in E2 with zero throwaway
   tooling cost.
4. **Fixing the hold-window faults inside Wave E2.** Deferred to Wave E4 (after E3's single-statement
   write path); reproducing all three live 0.3.0 hold faults proves the simulator catches real bugs.
5. **Adding a `service_levels` table (`mendari-engine/4`).** Rejected: computing daily SLOs from
   existing tables keeps E2 cleanly reversible to 0.3.0.

## Consequences

- Statements **1** and **12** of `docs/engineering-standard.md` become fully held (`STILL_TO_HOLD`
  drops from 14 to 12; `notes/engineering.md` Statement 12 wording reconciled with Hypothesis +
  corpus fuzzing and CI job durations), and Statement **11** gains traces, metrics, W3C context,
  daily SLOs, and PHI-canary verification (leaving column inventory & erasure for Wave E7).
- Waves E3 and E4 can write their permanent failing scenarios directly against the baton simulator,
  fail points, and `reference_model.py`.
