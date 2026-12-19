# ADR-0031: Instruments — one clock, fuzzing, contract & machine tests, deterministic simulation, and PHI-free telemetry

## Status
Proposed (revised after independent design review `e2-plan-review/REPORT.md`)

Drafted on 2026-12-05 for wave E2 of the engineering program (`notes/engineering.md`, statements 1,
11 and 12 of `docs/engineering-standard.md`), then reviewed before any code by an engineer who
wrote none of it (`handoff/e2-plan-review/REPORT.md`, in the lead's working notes outside the
repository: 4 Critical, 9 High, 6 Medium, 3 Low, 2 Nit — all 24 findings incorporated below).

Built on 2026-12-05 and 2026-12-06 on `eng/e2-instruments`, test first, in the eight tasks of
`notes/plans/e2-instruments.md`. Where building it departed from the text below, the text says
what was built, and "What building it found" says what and why. Two independent reviews of
what was built come before the merge.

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
    altered database holds such a row) is a new refusal: every chained write after it is
    refused by name, `ChainHeadUnreadable`, a `503` that says the table and the row's `seq` and
    what to do. Nothing is written after such a row until it is set right.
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
- **73 targets over 49 modules**, in three files so `coverage-run`, which gives each file to one
  part, can spread them over its parts (pytest-xdist schedules by `worksteal`, `pyproject.toml`,
  and spreads a file's tests over its workers whatever the files): `tests/test_fuzz_core_parsers.py` (21: an agent's files and their loader, a
  decision's input and how deep JSON from outside nests, patterns and templates, a workflow
  run's ids, sealed values, a signed checkpoint, a proposed action),
  `tests/test_fuzz_standards_parsers.py` (23: what a FHIR, CDS
  Hooks, SMART, Bulk Data or OpenID Connect party sends) and
  `tests/test_fuzz_server_hub_parsers.py` (29: what a caller, a provider and a registry send, the
  MCP server's lines, and what the agent kit reads).
- **The inventory is held to `src/`** (`tests/support/fuzz_inventory.py`). Every module of the
  package is on one reviewed list, under where what it reads comes from: fuzzed directly (49,
  each with the file whose target calls it); reached only through a fuzzed parser's entry
  point, or only once a fuzzed parser checked the input (18, each with that parser); read over
  HTTP after the framework read the request into the route's model (28: the contract test's);
  the operator's own files and the store's own rows (84); and what takes nothing from outside
  the process (36). A module on no list fails `tests/test_fuzz_core_parsers.py`, and so does a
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
  mounted surface (**177** operations across **158** paths, with section 6's daily service
  levels) is covered:
  1. Open mode (89 ops)
  2. Sign-in (`claims`) mode (89 ops)
  3. Memberships + `encrypt` mode (104 ops)
  4. Memberships + `encrypt` + `MENDARI_REGISTRY=on` + `MENDARI_AGENT_STORE=on` +
     `MENDARI_REGISTRY_REVIEW_ORG` (177 ops)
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
  deployment that has it: 89, 89, 104 and 177 of them. A list holds what cannot, with a reason
  each (`UNREACHED`); it is empty, and an operation on it that does answer fails the test.
- **Asked three ways.** Its own request; the same request for what is not there (the path's
  identifiers ones nothing has); and, once in the first deployment that has the operation, the
  same request again with a marker in each place a caller's value can go: every property of
  the body in turn, an item of every array, a key of every map, each branch of an `anyOf`, every
  query parameter. A text is marked twice, plainly and as a well-formed id (a version 4 UUID,
  which is also a namespace's or an organization's name), and a field whose pattern the
  document declares takes only a marker that matches it, so that a field that checks a value's
  shape lets it through to the lookup that could repeat it; a map of FHIR resources (a hook's
  prefetch) is also given the marker as a key holding a Patient. Each marked request is made as its recipe makes the operation's own, so that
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
- **What conforming to its schema holds today.** For most operations, little: of the 147 under
  `/api/` and `/registry/` whose answer of 200 or 201 the fullest deployment's document declares
  as JSON, all but 15 declare "an object", "a list" or "anything" and no field, because the
  routes answer plain dictionaries. The answers that matter most now declare what they always
  hold, in `responses` only (the route answers what it did, and the document says which fields
  are always there, any other key allowed): a decision (`DecisionAnswer`, `POST /api/agents/{namespace}/{name}/decide`), a decision as the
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
  every search uses it, and nothing else may. A modifier is not covered by it: an unsupported
  one is refused, strict or not, by what the parameter takes (`status: this modifier is not
  supported (takes no modifier)`), never by the modifier sent.
  - *The single plain marker missed three echoes.* It fails the shape a decision id or a
    namespace must have, so the lookups behind those checks were never reached, and it was never
    a prefetch key holding a Patient. With the shaped marker and the Patient, the test found a
    decision's `after` naming nothing (`unknown decision <id>`, now `after[0] names no decision
    this agent may follow`), a prefetch key the client made up (now named only when the service
    declares it), and a publisher token's namespace (`no namespace '<name>'`, now `this
    organization has no such namespace`); each is in the corpus where the open deployment
    reaches it.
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
  `coverage-run`, which gives each file to one part, can run them in parallel (pytest-xdist
  schedules by `worksteal`, `pyproject.toml`, and spreads a file's tests over its workers).
- The state machine's fixture agent is bounded to **<= 2** held texts and **<= 2** proposed actions
  per decision so Postgres runs stay strictly within `tests/baselines/lock_ratchet.json`
  (`_Decisions.record`: 22 statements; `_Review.resolve_review`: 11 statements).

### 5. Fail points (`core/failpoints.py`), seeded ids (`core/ids.py`), and the deterministic simulator (`tests/sim/`)

- **A fail point is a named place where a test makes the engine fail, stop or hand over**
  (`src/mendari/core/failpoints.py`). Every site is the same two lines,
  `if failpoints.ENABLED: failpoints.hit("<name>", ...)`: with nothing installed it is one
  false check, with no call, no allocation and no lock (`ENABLED`, which the draft called
  `_ENABLED`: every site reads it). Measured, the check takes 2.6 ns, and a recorded decision
  passes 32 sites on SQLite and 36 on Postgres: about 90 ns of a decision that takes
  milliseconds. `tests/test_failpoints.py` walks the package: each site is
  one guarded `hit` of a listed point and nothing else, each point has a site, and the package
  uses nothing else of the module, so no branch of the product exists for a test.
  - Fifteen points: `db.session.open` (which says whether the session takes the lock every
    other such session waits for), `db.statement.before`, `db.statement.after`,
    `db.commit.before`, `db.commit.after` (`core/db.py`, on both databases, a store's own open
    among them); `decision.hold.after_read`, `decision.authorize.after_hold_read`,
    `decision.record.before`, `decision.record.after` (`core/decision.py`);
    `upstream.provider.before` and `.after` (one attempt of a call, `providers/http.py`);
    `upstream.fhir.before` and `.after` (one request, `standards/fhir_client.py`);
    `upstream.alert.before` and `.after` (one post, `alerts.py`). Each upstream point is inside
    what places a failure of its call, so an `httpx` error raised there is placed as the same
    error from the network is.
  - `install` holds for a block, in the context that installed it and in its copies (a thread
    a test runs in one), never in another thread's. An action is any callable: `fail` raises an
    error; `crash` raises `Crash`, which is no `Exception`, so nothing the engine does with an
    error catches it; one action may be given for every point (a scheduler's).
- **Ids, salts, nonces and a retry's wait are drawn in one place**
  (`src/mendari/core/ids.py`): `uuid4()`, `token_hex()`, `token_bytes()` and `jitter()`, the
  operating system's randomness unless `ids.seeded(seed)` fixes them (a block, in its context
  and its copies). A decision, its actions, notes, holds, approvals, ratings, written rounds,
  sealed values and sealed sessions, a deployment's record, and the wait before a refused
  write is tried again draw there (`core/decision.py`, `core/actions.py`, `core/phi.py`,
  `core/session_seal.py`, `core/written.py`, `core/db.py`, and `_notes.py`, `_governance.py`,
  `_feedback.py`, `_operations.py` of `core/audit/`), so seeded work writes the same bytes
  twice: ids, salts and their commitments, AES-GCM nonces, the chain's hashes. What a seed can
  fix is never a secret: each place that draws there is listed as an id, a salt or a nonce,
  and a secret shown once, a sign-in's state and a file's secret draw from `secrets` itself
  (`tests/test_secrets_shown_once.py`). A refused write waits on the engine's clock
  (`clock.sleep`), and an override may say what waiting does.
- **The scheduler** (`tests/sim/scheduler.py`): several workers, each a thread, one running at
  a time. A worker hands the baton back at the engine's fail points, and a seed says who runs
  next. Time is the scheduler's: a tick is a millisecond of both clocks, a sleeper goes on when
  its time has come, and time jumps to the soonest sleeper when nobody else can run. A run that
  cannot go on is stuck and says who waits for what; it never hangs.
- **No worker waits while it holds the baton, and nothing in `core/db.py` knows of a
  simulation.** A session about to take the chain's lock says so at `db.session.open`, and its
  worker is not chosen while the lock is held. Whether it is held, the scheduler asks the
  database itself, with a call that does not wait, on a connection of its own
  (`pg_try_advisory_lock` and its unlock on Postgres; `BEGIN IMMEDIATE` with no busy wait,
  rolled back, on SQLite), never a book of its own. So the lock path that runs is the engine's
  own, the one production runs; a product that took no lock is not made to wait for one (the
  first planted fault); and a store's open, which takes the same lock, waits its turn the same
  way. The draft put the non-waiting call in `_transaction` and a bypass in
  `SqliteBackend._connect`, each a branch of the product that only a simulation would take:
  neither was built. A run is on file-based SQLite (WAL), never `:memory:` (one connection),
  or on Postgres with pools that hold a connection for every worker at once
  (`MENDARI_DB_POOL`, `MENDARI_DB_WRITERS`), a lock wait of one second (no session of a run
  should wait at all: one that did fails soon, where the draft's millisecond could fail a wait
  that was no fault) and no idle bound (a worker that waits its turn inside a transaction is
  idle on the operating system's clock).
- **The simulator** (`tests/sim/simulator.py`) runs the engine itself: `Decision`, `AuditStore`
  and, served, `start_serving` (with `recall_background=False`, so several instances in one
  process start no thread). One or two instances and several workers, each deciding (alone or
  after earlier decisions), asking for actions, setting and lifting holds, reviewing (rightly,
  wrongly, a second time), recording outcomes and ratings, waiting. An operation may be told
  to crash (its instance dies with every operation under way on it, and is opened again), to
  meet a commit that ran out of time, or one that failed. Each operation takes effect at the
  commit of its one exclusive session, which the scheduler sees with no other worker running:
  there the reference model is told of it, and the engine's answer is held to what the model
  then says. At the end of a run the chain verifies, `check_hold_order` reads it, every
  decision is in the store as the model has it (`Steps.check`, the state machine's own
  comparison), and the store holds the decisions and the holds that were committed, no more
  and no fewer.
- **A seed is a run** (`tests/sim/seeds.json`, `tests/test_simulator.py`): the same seed gives
  the same hand-overs, the same operations and answers, the same `latency_ms` and the same
  chain to the byte, twice on SQLite, twice on Postgres 16.16, and on one as on the other.
- **The live hold faults of 0.3.0, each from a committed seed, on both databases**, found by
  `check_hold_order` on the run's chain and by the model at the commit: a decision automated
  past a hold committed while it was being made; an action released on a decision's own word
  past such a hold; a decision automated on one served instance, within the seconds it keeps
  what it read, past a hold committed on the other before the decision began. Wave E4 closes
  them; each test then finds nothing, and is turned to say so.
- **Six planted faults, each caught** (`tests/sim/planted.py`,
  `tests/test_simulator_faults.py`): each is a patch a test makes and undoes, and the seed's
  run of unchanged code finds nothing at all. `PF-1`, no chain lock (Postgres); `PF-2`, a
  review resolved twice; `PF-3`, a held text released without a verdict; `PF-4`, a denied
  action released; `PF-5`, a workflow run's cap ignored; `PF-6`, a commit that failed and was
  not said.
- **What building it found.**
  - *A fourth window.* On the instance that set a hold, a decision another request begins
    between the hold's commit and that instance forgetting what it kept of the holds is
    automated past it: the route commits first and forgets after. The same kept look-up as the
    third fault, and wave E4's to close with it; a seed is committed for it (`forgetting`).
  - *A chain with no lock does not fork on Postgres.* The chain's unique index on `prev_hash`
    refuses the second writer that chains after the same head, so the fault shows as a write
    refused (`UniqueViolation`), not as a chain that no longer verifies. The planted fault is
    found as that error.
  - *What a shadow decision says it was held from can be out of date* by the first fault's
    window: `held_from` AUTO, recorded with a hold in force at its commit. A shadow decision is
    never automated, so no hold is passed; the model excuses it as a late read.
  - *The same seed is the same run on both databases*, sequence numbers aside (Postgres skips
    those a rolled-back insert took): the simulator found no difference between the two in
    what a run reads or writes.
  - *Showing each test failing* (84 properties broken one at a time, each put back): one was
    not caught at first, a retry's wait drawn outside the seed, because no replayed seed tried
    a write again. The run whose commits all run out of time is now replayed.
- **Limits** are said where the simulator is described (`tests/sim/simulator.py`, *Limits*):
  one agent and one organization with canned answers, so no provider, budget or tenancy; hand-
  overs between statements only; an oracle as wide as the reference model; a late read of the
  holds excused for as long as it can be late; a crash of the process, never of the machine.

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
      `mendari.store.wait`, `mendari.shed.reason`, `mendari.turn.at`.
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
    - `mendari.turns.waited`, `mendari.turns.forced` and `mendari.turns.wait_ms` in
      `core/turns.py`, with where a decision waited and never whose it is.
    - Outbound W3C `traceparent`/`tracestate` injection in `providers/http.py`,
      `standards/fhir_client.py`, and `alerts.py`, gated strictly on
      `span.get_span_context().is_valid` (so no SDK + no incoming `traceparent` sends zero new
      headers, no SDK + valid incoming `traceparent` passes context through, and a recording SDK
      propagates its child span context). A quota alert posted inside a job's slice or a stop's
      drain runs on a thread of its own (`server/app.py` `quota_alert`), started in a copy of the
      poster's context (`contextvars.copy_context().run`), so it carries the same trace as one
      posted inline (`tests/test_telemetry_canary.py`).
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
  - **What it tells**, for each local calendar day of `MENDARI_TIMEZONE`, today the last (`days`,
    1 to 90, 7 by default): the decisions recorded; `available`, those with no provider error
    recorded (`COALESCE(provider_errors, 0) = 0`), and their share; the 50th, 95th and 99th
    percentiles of a decision's latency; how many ended in each outcome; and how many
    organizations the scheduled monitor listed and monitored that day, null for a day more than
    7 days before today, which the monitor no longer keeps (`MONITOR_KEPT_DAYS`). A day is
    bounded by its own local midnights taken to UTC, so a day the clocks change on is 23 or 25
    hours long and every instant falls in exactly one day.
    And, as they stand when asked: the decisions that await a person (how many, when the oldest
    was made, how many whole minutes it has waited), and the chain's continuity (its last event's
    sequence number and time; the last `audit.verify` and `checkpoint` runs, when and how they
    ended; the last checkpoint's time).
  - **Read in one snapshot, from tables that exist** (no table, event kind or key added): the
    window's decisions joined to its days (a `VALUES` list of each day's date and bounds, a range
    of `created_at` that `decisions_created` serves), the percentiles by window functions over
    the same rows, the pending count and the oldest, `monitor_days` for the kept days,
    `system_runs` for the two jobs, the last checkpoint's time, and the chain's last event
    (`ORDER BY seq DESC LIMIT 1`). Six statements, seven with the chain's last event, in one
    read-only transaction, none under the chain's lock. Nothing read is an input, a note, an id or
    a hash: counts, times and fixed codes only. `core/slo.py` only computes (the days and their
    bounds, a percentile's rank, each day's entry); it sits outside `core/audit/` and imports
    nothing of the server's.
  - **A limit: its cost grows with the window's decisions.** The percentiles rank each day's
    latencies, so a read of 90 days reads and sorts every decision made in them. Reading it is
    not limited, as reading the checks is not, and it is not yet measured at the sizes of
    statement 14 of the standard (1 and 10 million events, wave E7).
  - **Whose figures.** Signed in, the route (`operate`, by `server/auth.py`'s `/api/system(/|$)`
    rule, as `GET /api/system/checks`) answers for the caller's organization only, through
    `_scope()`: its decisions, its backlog, its monitored days; the chain's last event, a count of
    every organization's, is left out (`audit.head` is null, and `scope` says `organization`).
    The jobs' runs and the last checkpoint's time are the deployment's in every case, as the
    checks' are. In open mode and on the command line the figures are the deployment's (`scope`:
    `deployment`); `mendari system slo --org <id>` gives one organization's, as the route does.
    The deployment's leave out the status checks' organization (`MENDARI_STATUS_ORG`), as the
    scheduled monitor does: its synthetic decisions, 288 a day, each wait in review for ever,
    and counted they made the backlog's oldest the first status check ever made and the day's
    outcomes and latencies the probe's. The answer names it under `excluded` (an organization's
    id the deployer set, nothing a caller sent; empty with an organization's figures), and
    `--org` with that id gives its own figures (`tests/test_slo.py`).
  - **Done otherwise than drafted**, and why:
    - *One percentile, the same on both databases.* The draft named Postgres's `percentile_cont`
      and a bounded calculation on SQLite: two definitions, the first interpolating between
      observed latencies, and the SQLite Python ships has no percentile function (SQLite's is an
      extension built in only by choice). Each percentile is the nearest rank instead, the
      smallest latency that at least that share of the day's decisions took no longer than: rank
      `ceil(p × n / 100)`, in integers (`slo.rank_sql`), picked by `ROW_NUMBER()` over the day's
      latencies. Both databases run the same statement and give the same figure, and it is a
      latency that was observed.
    - *No checkpoint's hash or sequence number*, on any path: its time and the jobs' outcomes
      say whether the chain is kept up, and the route serves each organization's administrators.
    - *The chain's last event only with the deployment's figures*: signed in, or with `--org` on
      the command line, `audit.head` is null. The draft gave it on the command line whatever its
      scope.
    - *A decision awaits a person while its `review_status` is `pending`*, as the review queue
      and its counts say (`pending_by_agent`).
  - **What building it found** (service levels):
    - *The first property test could not see a wrong rank.* Its reference computed the nearest
      rank in Python and the store returned each day's latencies at the ranks it had asked for:
      a rank that rounded (`+ 50`) instead of taking the ceiling (`+ 99`) passed, since the drawn
      days rarely held the eleven or more decisions where the two differ, and a look-up by rank
      found a row returned for another percentile. Now the statement returns `p50`, `p95` and
      `p99` themselves; `rank_sql` is held on both databases to `ceil(p × n / 100)` for every count
      from 1 to 2,000; known ranks tell the ceiling from rounding (12 decisions: 6, 12, 12); and
      the drawn days hold up to 80 decisions, with a busy day. The rounding rank and a latency
      order reversed each fail them (`tests/test_slo.py`).
    - *A day is not 24 hours.* November's change makes a 25-hour day (New York, 2026-11-01),
      March's a 23-hour one, and where the clocks skip midnight (Santiago, 2026-09-06) the day
      begins at 01:00. The property test draws decisions on every day's bounds, before the window
      and after it, and through the 25-hour day, for the deployment and each organization, on
      both databases, against a reference computed in Python from the same decisions.

## Cost and yield

- **Yield:** no decision changes: the demo agent still automates **326 of 600**. No table, event
  kind or payload key changes (`mendari-engine/3` and `mendari-registry/2`; the writer pin
  unchanged), and no dependency is added.
- **Database round trips and the chain's lock:** no statement is added to any session a decision
  or a request makes. Each of the 17 scenarios of `tests/baselines/round_trips.json` stays at its
  baseline, direct and through PgBouncer, and the lock ratchet over the whole suite on Postgres
  stays at its 101 sites, none over, none new (CI's jobs `round-trips` and `test`). The daily
  service levels are read on their own route only: one read-only snapshot, none of it under the
  chain's lock.
- **Production overhead, measured** (each the best of several timings on a busy machine, less an
  empty loop):
  - the one clock: `clock.utc_now()` 15 ns over `datetime.now(UTC)` (219 against 203 ns), and
    `clock.monotonic()` 58 ns over `time.monotonic()` (95 against 38 ns), at a load of 19;
  - a fail point with nothing installed: 2.6 ns, and a recorded decision passes 32 on SQLite and
    36 on Postgres, about 90 ns of a decision of 213 µs at best; a draw through `core/ids.py`, 0 to
    190 ns over the call it replaced;
  - telemetry with nobody listening: 2.02 µs a recorded decision (0.040% of 5.0 ms on a SQLite
    file), 2.68 µs over HTTP, 0.76 µs (0.81%) for the fastest decision there is; importing the
    OpenTelemetry API's modules adds 15 to 22 ms to a command's start (a server imported them
    already);
  - decisions a second with the database 1 and 5 ms away: CI's job `round-trips` holds its
    baseline (`tests/baselines/bench_chain_ci.json`) at the wave's head. On the shared machine
    the local check failed for the base as for the head; measured turn about, the head's
    decisions a second were 0.91 to 1.07 of the base's (median 0.98), one run's spread.
- **CI's minutes, by job** (GitHub's runners; three runs of main before the wave merged it, at
  0.3.1, `dab81014` and `3d90ef01`, against the wave's last three, at `f1f03846`, `ab7af538` and
  `798cf544`):
  - `test`, on Python 3.12 with SQLite and Postgres: the suite took 921, 1,026 and 1,093 s on main
    (11,065 and 10,812 tests) and 884, 1,216 and 1,413 s on the wave (11,246 and 11,435); the job,
    16.2 to 19.3 minutes against 15.6 to 24.8. The same 11,246 tests took 884 s on one run and
    1,216 s on the next, so one run's spread is as large as the difference; the wave's last run,
    its slowest, is 5.3 minutes over main's slowest. The draft's target, no more than 2 minutes
    added, is not shown met. CI prints no test's duration, so where the minutes go is not
    measured there.
  - `coverage-run`, its longest part: 11.6 to 16.5 minutes on main, 17.2 to 18.5 on the wave.
  - Every other job is within a minute of main's, or faster, on 0.3.1's run against `798cf544`'s.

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
6. **A lock path of the simulation's own in `core/db.py`** (the draft's: a non-waiting advisory
   lock in `_transaction`, and SQLite's busy wait bypassed in `_connect`, when a simulation
   runs). Rejected while building: each is a branch of the product that only a simulation
   takes, so a run would exercise another lock path than production's. The scheduler asks the
   database whether the lock is held, on a connection of its own, before it lets a worker
   take it (section 5).

## Consequences

- Statements **1** and **12** of `docs/engineering-standard.md` become fully held (`STILL_TO_HOLD`
  drops from 14 to 12; `notes/engineering.md` Statement 12 wording reconciled with Hypothesis +
  corpus fuzzing and CI job durations), and Statement **11** gains traces, metrics, W3C context,
  daily SLOs, and PHI-canary verification (leaving column inventory & erasure for Wave E7).
- Statement **3** records the simulator's half of its order check and says what holds today: a
  hold takes effect, on the instance that set it, for every decision begun after the request
  that set it was answered.
  The same check in `audit verify` and the four windows stay wave E4's.
- Waves E3 and E4 can write their permanent failing scenarios directly against the baton simulator,
  fail points, and `reference_model.py`.
