# ADR-0031: Instruments — one clock, fuzzing, contract & machine tests, deterministic simulation, and PHI-free telemetry

## Status
Proposed (drafted for independent design review before code)

Drafted on 2026-12-05 for wave E2 of the engineering program (`notes/engineering.md`, statements 1,
11 and 12 of `docs/engineering-standard.md`). Wave E2 changes **no table** (`mendari-engine/3`
and `mendari-registry/2` stay unchanged, so any release carrying it can be taken back to 0.3.0),
adds **no dependency** (using `opentelemetry-api` and `hypothesis`, both already locked in
`uv.lock`), changes **no decision** (the demo agent stays at 326 of 600 automated), and adds **0**
database round trips and **0** statements under the chain's lock.

Per `notes/engineering.md`, the two provider-layer changes that alter which decisions automate
(`repeat` and `check` running concurrently, and an upstream circuit breaker) are kept out of this
record and wait for their own record (ADR-0032) after these instruments land.

## Context

Read from the 0.3.0 tree (`586fdc00`, 2026-12-05):

- **Time has 136 direct call sites outside one module.** `src/mendari/core/clock.py` already
  centralizes local calendar days (`today()`, `local_date()`, `seconds_until_tomorrow()`), but an
  AST audit of `src/mendari` finds **81** direct wall-clock reads (`datetime.now`, `time.time`,
  `date.today`) across 41 other modules and **53** direct monotonic/perf-counter reads
  (`time.monotonic`, `time.perf_counter`, including `providers/deadline.py`'s imported alias)
  across 19 modules. Five calls to `time.thread_time()` in `core/patterns.py` measure per-thread
  CPU work for bounded RE2 patterns and are intentionally a CPU meter rather than a clock.
- **Chained event timestamps come from each serving process's wall clock.** Both
  `core/audit/_chain.py` (`_append_many`) and `hub/registry.py` (`_append`) stamp `created_at`
  with Python's `datetime.now(UTC)`. On multi-instance serverless deployments (Vercel) or
  multi-replica sites, clock skew between instances lets a higher `seq` carry an earlier
  `created_at` than the event before it.
- **Concurrency and crash faults are tested by ad-hoc threads, not a seeded scheduler.** Existing
  tests prove chain integrity under concurrent writers (`tests/test_audit_integrity.py`) and
  restore verification (`tests/test_restore.py`), but no deterministic scheduler drives
  interleavings and crashes from a seed against a reference model on both SQLite and Postgres.
  Two real hold-window faults exist in unmodified 0.3.0 today:
  1. *Single-instance TOCTOU (`core/decision.py:968` -> `:1059`):* `Decision.decide()` checks
     `hold_source` before calling `store.record()`, so a concurrent `hold_automation()` that takes
     the chain lock in between commits `automation.held` before `decision.created` (`AUTO`).
  2. *Cross-instance cache (`server/serving.py:524-547`):* `HOLD_SECONDS = 5.0` caches
     `hold_for()` per instance, so a hold set on instance B is invisible to instance A for up to
     5 s while instance A commits `decision.created` (`AUTO`) after `automation.held`.
  Wave E4 closes both faults by making a hold a line on the chain; wave E2 proves its simulator
  by catching both in unmodified code from fixed seeds.
- **Untrusted parsers, the OpenAPI contract, and the review/action lifecycle lack systematic
  generative testing.** Property tests exist in 11 test files, but none fuzzes every parser of
  untrusted input, none drives all 88 OpenAPI operations (`82` paths: `55 GET`, `27 POST`,
  `5 DELETE`, `1 PUT` in open mode) from `app.openapi()`, and none runs a stateful machine with a
  reference model over reviews, held texts, held actions, outcomes, holds, and workflow runs.
- **Production observability stops at the security log.** `server/security_log.py` writes one
  allow-listed JSON line per request and security event, and `opentelemetry-api<1.46` is already a
  runtime dependency, yet `src/mendari` has **0** OpenTelemetry imports, no spans or W3C
  `traceparent` propagation upstream, no metrics, and no daily service-level computation.

## Decision

Wave E2 adds six instruments in one cohesive design without changing any decision, schema mark, or
dependency lock:

### 1. One clock (`src/mendari/core/clock.py`) and database-clock chained timestamps

- **Single source of wall and monotonic time.** `core/clock.py` exposes:
  - `utc_now() -> datetime` (timezone-aware UTC instant),
  - `utc_iso(timespec: Literal["milliseconds", "seconds"] = "milliseconds") -> str`,
  - `epoch_s() -> float` and `epoch_ms() -> int`,
  - `monotonic() -> float` and `perf_counter() -> float` (same monotonic source, one override),
  - `zone()`, `today()`, `local_date()`, `seconds_until_tomorrow()` (existing local-day helpers,
    rewritten to derive from `utc_now()` so overriding `utc_now()` moves `today()` and
    `seconds_until_tomorrow()` together, eliminating UTC-midnight rollover drift in tests).
- **Zero direct clock reads outside `core/clock.py`.** Every one of the 81 wall-clock calls and
  53 monotonic/perf-counter calls across `src/mendari/` is routed through `core/clock.py`
  (`providers/deadline.py:_now` delegates to `clock.monotonic()` so existing deadline tests remain
  compatible). `time.thread_time()` in `core/patterns.py` (5 calls) is explicitly documented and
  exempted as a thread CPU-time meter. An AST test (`tests/test_clock_source.py`) walks every
  `.py` file in `src/mendari/` and fails on any direct call or aliased import of `datetime.now`,
  `datetime.utcnow`, `date.today`, `time.time`, `time.time_ns`, `time.monotonic`,
  `time.monotonic_ns`, `time.perf_counter`, `time.perf_counter_ns`, `time.gmtime`, or
  `time.localtime` outside `core/clock.py`.
- **Context-scoped clock override (`clock.override(...)`).** Uses a `ContextVar` (with an optional
  process-wide mode for multi-thread simulation) so tests and the simulator can freeze, step, or
  skew wall and monotonic time without mutating global builtins.
- **Database clock for chained events (+0 round trips, +0 lock statements).**
  - Both `core/audit/_chain.py` (`_append_many`) and `hub/registry.py` (`_append`) already issue
    `SELECT hash FROM <events> ORDER BY seq DESC LIMIT 1` under the chain lock. That single
    statement is expanded with scalar subqueries to return `(hash, prev_at, db_now)` in one round
    trip, always yielding one row even on an empty table:
    - **Postgres:** `to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"')`
    - **SQLite:** `strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')`
  - Monotonic clamp: whenever `prev_at` is present and parses newer than `db_now` (e.g., an NTP
    step backwards on the database host), the event stamps `prev_at` so chained `created_at`
    never moves backwards across instances or restarts.
  - Simulation/test override: `clock.override(..., chain_uses_clock=False)` (default) keeps
    chained events on the database clock so multi-instance clock-skew tests can skew two Python
    processes by ±60 s and prove chained timestamps still follow the database monotonically.
    Setting `chain_uses_clock=True` (used by deterministic simulation replay and backdated-retention
    tests) stamps `clock.utc_iso("milliseconds")` (also clamped `>= prev_at` unless backdating is
    requested) so identical seeds reproduce byte-for-byte identical hashes.
  - Because `created_at` retains its exact `YYYY-MM-DDTHH:MM:SS.mmm+00:00` format and no schema,
    event kind, or payload key changes, `tests/pins/mendari-engine-3.json` and
    `tests/pins/mendari-registry-2.json` stay untouched.

### 2. Fuzzing every parser of untrusted input (`tests/test_fuzz_parsers.py`)

- Every parser boundary in `src/mendari/` that accepts untrusted bytes, JSON, YAML, headers,
  query strings, or FHIR payloads is listed in a single inventory checked by test so new parser
  modules are not left out:
  1. Manifest YAML & JSON loaders (`core/agent.py`: `_parse_yaml`, `parse_json`, `load_agent` on
     hostile/fuzzed manifests, duplicate keys, deep nesting, huge ints, lone surrogates, `!!binary`).
  2. Pattern & template compilers (`core/patterns.py`, `core/templates.py`, `core/shape.py`).
  3. Workflow-run & shadow header/query parsers (`core/workflow_runs.py`, `server/shared.py`).
  4. Input sanitization (`core/text.py`: `well_formed`, control/unseen character filtering).
  5. FHIR R4 structural validator, Bundle/Task extraction, search query parser & US Core checks
     (`standards/fhir.py`, `standards/fhir_search.py`, `standards/search.py`, `standards/us_core.py`).
  6. CDS Hooks request & prefetch template parser (`standards/cds_hooks.py`).
  7. Auth / JWT / JWKS / cookie / origin / request-id parsers (`server/auth.py`,
     `server/backend_services.py`, `server/cds_clients.py`, `server/origin.py`,
     `server/security_log.py`).
  8. Registry archive, site report, and yank record parsers (`hub/archive.py`,
     `hub/site_reports.py`, `hub/yank.py`).
  9. MCP JSON-RPC tool argument parsing (`mcp.py`).
  10. Provider HTTP & agent response validators (`providers/agent.py`, `providers/http.py`).
- Each target runs under Hypothesis with deterministic derandomized profiles in CI (`max_examples`
  sized so the entire fuzz suite finishes in <30 s in `test (3.12)`), plus an explicit
  `MENDARI_FUZZ_EXAMPLES` knob for deeper local/nightly runs and a committed corpus of minimized
  regression inputs (`tests/fixtures/fuzz/`).
- Invariant on every parser: arbitrary inputs must either succeed with well-formed output or raise
  only the documented Mendari refusal/validation exception — never `AttributeError`, `KeyError`,
  `TypeError`, `IndexError`, `RecursionError`, `UnicodeError`, `ZeroDivisionError`, or unhandled
  stack overflow, and never exceed the per-input time bound.

### 3. Contract-driven API testing from Mendari's own OpenAPI document (`tests/test_openapi_contract.py`)

- Reads the live `app.openapi()` schema in all three deployment modes (open mode, sign-in mode,
  and memberships mode) and asserts:
  1. Every route template, HTTP method, path/query parameter, request body schema, and documented
     response schema in `app.openapi()` is valid JSON Schema (draft 2020-12 / OpenAPI 3.1).
  2. Every operation is exercised against the real ASGI app with valid and boundary/malformed
     inputs generated from its own schema (and authenticated appropriately for sign-in and
     memberships modes), asserting:
     - no 500 Internal Server Error on any schema-valid or malformed-input call,
     - every response Content-Type and JSON body validates against the declared response schema
       (or Mendari's standard error envelope `{"detail": ..., "request_id": ...}`),
     - every `4xx` refusal echoes no raw input text and carries `X-Request-Id`.
  3. Coverage of the OpenAPI surface is complete: every operation in `app.openapi()["paths"]` is
     either exercised by the contract runner or on a small named exemption list with an explicit
     reason (e.g., OIDC external redirect callback requiring a live IdP).

### 4. Review & action stateful machine and Python reference model (`tests/test_state_machine.py`)

- A pure-Python reference model (`tests/sim/reference_model.py`) specifies the authoritative state
  transitions and invariants for:
  - `decide` (live and shadow, unlinked and linked via `after`, with and without held texts and
    proposed actions, under risk caps and active holds),
  - `resolve_review` (confirm vs override, held text `release`/`withhold` verdicts, `deny_actions`,
    `release_actions` by-name rules when free-text, request-sourced, or text-withheld),
  - `authorize_action` (before review, after confirm, after override, after denial, on AUTO/BLOCK),
  - `record_outcome` and `record_feedback` (including supersession),
  - `hold_automation` and `lift_hold` (deployment-wide, per-org, per-agent, per-digest).
- A Hypothesis `RuleBasedStateMachine` drives randomized sequences of these operations against the
  real `Decision` and `AuditStore` on **both SQLite and Postgres**, asserting after every step
  that:
  - return values and refusals match the reference model,
  - no held text leaves unread or without an explicit verdict,
  - no denied or unnamed free-text/request-sourced action is ever released,
  - `store.verify()` passes with zero integrity errors at the end of every run.

### 5. Fail points (`src/mendari/core/failpoints.py`), seeded IDs (`src/mendari/core/ids.py`), and the deterministic baton simulator (`tests/sim/`)

- **Zero-overhead fail points (`src/mendari/core/failpoints.py`).**
  - A module-level boolean `_ENABLED = False` guards every call (`if _ENABLED: failpoints.hit(name, ...)`),
    so production cost is one false-branch check with zero allocation and zero lock contention.
  - Named fail points cover every commit boundary, lock boundary, hold check, and outbound upstream
    call:
    - `db.session.open`, `db.statement.before`, `db.statement.after`, `db.commit.before`,
      `db.commit.after` (`core/db.py`),
    - `decision.hold.after_read`, `decision.record.before`, `decision.record.after`
      (`core/decision.py`),
    - `upstream.provider.before`, `upstream.provider.after` (`providers/http.py`),
    - `upstream.fhir.before`, `upstream.fhir.after` (`standards/fhir_client.py`),
    - `upstream.alert.before`, `upstream.alert.after` (`alerts.py`).
  - Supports raising an injected exception (before commit -> rollback; after commit -> committed in
    DB, caller sees dropped answer / connection loss) and invoking a scheduler yield callback.
- **Seeded IDs and nonces (`src/mendari/core/ids.py`).**
  - Exposes `uuid4() -> str`, `token_hex(nbytes: int) -> str`, and `urandom(nbytes: int) -> bytes`
    (production default: `uuid.uuid4()`, `secrets.token_hex()`, `os.urandom()`).
  - Under `ids.seeded(seed)` (simulation/tests only, never enabled in production), draws
    deterministically from an isolated `random.Random(seed)` so repeated runs of a seed produce
    byte-for-byte identical decision IDs, hold IDs, action IDs, AES-GCM nonces, and audit chain
    hashes.
- **Baton scheduler and non-waiting locks in simulation (`core/db.py` + `tests/sim/simulator.py`).**
  - To prevent deadlocks when a simulated worker holds the database lock while yielding the baton
    (the key hazard flagged in `notes/engineering.md`, "What is tried first"):
    - In simulation mode (enabled only via a context-scoped hook in `core/db.py`, zero effect in
      production), Postgres exclusive sessions acquire the chain lock with
      `SELECT pg_try_advisory_xact_lock(K) AS acquired`; if `False`, the worker rolls back its
      empty transaction (releasing the pooled connection), reports `blocked_on_lock` to the baton
      scheduler, yields the baton, and retries once the lock holder commits or rolls back.
    - SQLite exclusive sessions run with `busy_timeout = 0` (`timeout=0`) and non-blocking in-memory
      lock acquisition; on `SQLITE_BUSY`/`SQLITE_LOCKED`, the worker similarly yields to the
      scheduler and retries when unblocked.
    - Row-level lock contention in simulation uses a short `lock_timeout` (`1ms`) so no worker can
      park inside the driver while holding the baton.
  - The scheduler picks the next runnable worker at every yield point from `random.Random(seed)`,
    drives real `Decision`, `AuditStore`, and multi-instance `Serving` hold-cache look-ups on both
    SQLite and Postgres, checks histories against `reference_model.py` and the chain hold-order
    checker (`check_hold_order(events)`), and records a compact deterministic trace + final chain
    head.
  - **Exit criteria (Statement 1):**
    1. **Determinism:** the same seed run twice on SQLite (and twice on Postgres) yields the exact
       same schedule trace, event sequence, and final chain head hash.
    2. **Real fault detection:** in unmodified 0.3.0, the simulator finds both today's hold faults
       (single-instance TOCTOU and cross-instance `HOLD_SECONDS` cache) from committed seeds on
       both SQLite and Postgres (asserted as expected findings in E2; flipped to 0-violation
       invariants when E4 fixes them).
    3. **Planted fault catalog (`tests/test_simulator_faults.py`):** 6 planted faults (`PF-1`
       missing chain lock, `PF-2` double review resolution, `PF-3` held text released without
       verdict, `PF-4` denied action released, `PF-5` workflow-run upstream cap ignored, `PF-6`
       silent drop on commit failure) are each injected in isolation and **all 6** must be caught
       by the simulator on CI.
    4. **Regression corpus (`tests/sim/seeds.json`):** every seed that ever failed is committed
       and replayed on every CI run (both SQLite and Postgres).
    5. **Formal model check (`notes/engineering.md:271-272`, `378-380`):** E2 checks whether
       binding 1,000 simulator traces to a lightweight formal transition specification (TLA+/state
       table verifier) takes under a day and adds signal beyond `reference_model.py`. If binding
       would be brittle or expensive, the Python reference model + planted-fault suite gates CI and
       the formal spec stays a design note for E4, as `notes/engineering.md` specifies.

### 6. PHI-free traces, metrics, W3C trace context, and daily service levels (`src/mendari/core/telemetry.py`, `src/mendari/core/slo.py`)

- **OpenTelemetry API only (`opentelemetry-api`, zero new runtime dependencies).**
  - `src/mendari/core/telemetry.py` wraps `opentelemetry.trace.get_tracer("mendari")` and
    `opentelemetry.metrics.get_meter("mendari")`. When no OTel SDK is configured by the host
    deployment, every call hits OTel's built-in no-op implementation.
  - **Strict attribute allow-list (`SPAN_ATTRIBUTES`, `METRIC_ATTRIBUTES`),** enforcing the same
    discipline as `server/security_log.py`'s `FIELDS`:
    - Allowed keys: `http.request.method`, `http.route` (route template only, never raw path or
      query), `http.response.status_code`, `mendari.org`, `mendari.agent.id`,
      `mendari.agent.version`, `mendari.decision.outcome`, `mendari.decision.priority`,
      `mendari.decision.shadow`, `mendari.decision.workflow_linked`, `mendari.db.kind`,
      `mendari.db.exclusive`, `mendari.provider.slot`, `mendari.provider.variant`,
      `mendari.provider.outcome`, `mendari.error.type` (class name only, never `str(exc)`).
    - Any attribute outside the allow-list is dropped; string values are truncated to 200 chars
      and stripped of control characters. Exception messages are never recorded on spans
      (`record_exception` is never called with raw messages; only `mendari.error.type` is set).
  - **Spans emitted:**
    - ASGI request span (`server/security_log.py` middleware, sharing its route-template resolver)
      extracting incoming W3C `traceparent`/`tracestate` when present (ignoring malformed headers)
      and skipping health probes (`/api/health`, `/api/health/live`, `/api/health/ready`).
    - Decision span (`core/decision.py`), provider call span (`providers/http.py`), FHIR call span
      (`standards/fhir_client.py`), and database exclusive-session span (`core/db.py`).
  - **W3C trace context propagation upstream:** `providers/http.py`, `standards/fhir_client.py`,
    and `alerts.py` inject `traceparent` (and `tracestate` when present) via
    `TraceContextTextMapPropagator` on outbound HTTP requests (only when a valid sampled/recording
    span context is active, so existing outbound-header tests with no active SDK see unchanged
    headers!).
  - **Metrics emitted:**
    - `mendari.http.requests` (counter: method, route, status_class)
    - `mendari.http.duration_ms` (histogram: method, route)
    - `mendari.decisions` (counter: agent_id, outcome, priority, shadow, workflow_linked)
    - `mendari.decision.duration_ms` (histogram: agent_id, outcome)
    - `mendari.provider.calls` (counter: slot, variant, outcome)
    - `mendari.db.sessions` (counter: kind, exclusive, outcome)
    - `mendari.store.busy` (counter: wait)
    - `mendari.decide.shed` (counter: reason)
  - **PHI canary verification (`tests/test_telemetry_canary.py`):** uses a lightweight in-process
    recording `TracerProvider`/`MeterProvider` (`tests/support/otel_capture.py`) implementing the
    `opentelemetry-api` interfaces directly (zero new dev dependencies). Plants a unique canary
    string in patient message text, FHIR narrative, draft output text, action free-text arguments,
    reviewer notes, malformed query/header inputs, and injected provider exception messages across
    PHI modes `off`, `hash`, and `encrypt`, and asserts:
    1. All required signals (spans + metrics) are emitted with expected allow-listed attributes.
    2. The canary appears in **0** log lines, **0** span names/attributes/events/statuses, **0**
       metric names/labels, and **0** HTTP error bodies.
- **Daily service levels (`src/mendari/core/slo.py` + `mendari system slo` / `GET /api/system/slo`).**
  - Defines concrete operational service-level indicators computed per local calendar day
    (`core/clock.py`) over existing tables (`decisions`, `monitor_runs`, `audit_events`) — **no
    new database table**:
    - Decision availability (share of decisions without provider errors / unrecorded failures),
    - Decision latency percentiles (`p50`, `p95`, `p99` ms),
    - Automation & review mix (`AUTO`, `HUMAN_REVIEW`, `ABSTAIN`, `BLOCK`),
    - Review queue backlog & oldest pending age (minutes),
    - Monitoring completeness (share of active organizations with a completed `monitor_runs` row
      for the day),
    - Audit chain continuity (last verified/chained event timestamp and event count).
  - Exposed read-only via `AuditStore.daily_service_levels(days=7)` (operator-scoped at
    `GET /api/system/slo` under the same admin/operator guard as `/api/system/*`, plus CLI
    `mendari system slo --db ... --days 7`). Alerts on burn rates stay out of E2 per
    `notes/engineering.md:152-153` ("until someone is there to be paged").

## Cost and yield

- **Yield (what changes for decisions):** None. The demo agent's evaluation stays at **326 of 600**
  automated. No policy rule, manifest key, API payload, or schema mark changes.
- **Database round trips and chain lock:** **+0** sessions, **+0** round trips, **+0** statements
  under the chain lock on all 17 scenarios in `tests/baselines/round_trips.json` and all 101 sites
  in `tests/baselines/lock_ratchet.json`. The database-clock read merges into the existing head
  `SELECT` in `_append_many` and `hub/registry.py:_append`.
- **Runtime overhead in production:**
  - `core/clock.py` adds one thin function call (~30 ns) per clock read.
  - `core/failpoints.py` checks a single module boolean (`_ENABLED is False`, ~10 ns) at hook
    points; zero allocation when disabled.
  - `core/telemetry.py` uses `opentelemetry-api` no-op objects when no SDK is configured;
    `traceparent` injection is skipped when no recording span context is active.
  - Measured on `scripts/bench_chain.py` at 0, 1, and 5 ms RTT before and after to confirm zero
    throughput regression.
- **CI runtime budget:**
  - Fuzzing (`test_fuzz_parsers.py`): <30 s in `test (3.12)`.
  - OpenAPI contract suite (`test_openapi_contract.py`): <20 s in `test (3.12)`.
  - Stateful review/action machine (`test_state_machine.py`): <25 s on SQLite and <35 s on
    Postgres in `test (3.12)`.
  - Deterministic simulator + planted fault suite (`test_simulator.py`,
    `test_simulator_faults.py`): <45 s across SQLite and Postgres in `test (3.12)`.
  - Total CI addition target: **<= 2.5 minutes** wall-clock inside existing parallel xdist workers
    (measured and reported in `notes/engineering.md` and `tasks/todo.md`).

## Alternatives considered

1. **Adding `opentelemetry-sdk` as a runtime dependency.** Rejected: pulls in SDK exporters,
   background threads, and extra supply-chain surface for deployments that never configure OTel.
   `opentelemetry-api` alone gives full instrumentation when an operator attaches an SDK and
   zero background threads otherwise.
2. **Adding a `service_levels` table and bumping to `mendari-engine/4`.** Rejected: daily service
   levels can be computed directly from `decisions`, `monitor_runs`, and `audit_events` with zero
   schema change, keeping Wave E2 cleanly reversible to 0.3.0.
3. **Fixing the hold-window fault inside Wave E2.** Rejected: `notes/engineering.md` assigns the
   hold-on-the-chain fix to Wave E4 (after E3's single-statement write path so the write path is
   not rewritten twice). Detecting the real fault in unmodified 0.3.0 is Wave E2's strongest
   proof that the simulator catches real concurrency bugs.
4. **Thread-sleep / real-lock fuzzing instead of a baton scheduler.** Rejected: sleeping threads
   are non-deterministic across machines, miss narrow TOCTOU windows, and cannot replay a failing
   seed identically. Non-waiting lock acquisition (`pg_try_advisory_xact_lock`, SQLite `timeout=0`)
   under a seeded baton scheduler gives 100% deterministic replay with zero deadlocks.
5. **Including `repeat`/`check` concurrency and an upstream breaker in this ADR.** Rejected: E1's
   design review proved both alter which decisions automate under deadlines and transient faults;
   they require their own decision record (ADR-0032) and live-upstream measurement after E2 lands.

## Consequences

- Statements **1** and **12** of `docs/engineering-standard.md` become fully held (`STILL_TO_HOLD`
  in `tests/test_engineering_standard.py` drops from 14 to 12), and Statement **11** advances to
  cover traces, metrics, daily service levels, and PHI-canary verification (leaving only the
  column inventory & erasure test for Wave E7).
- Waves E3 (one statement under the lock) and E4 (idempotency keys and holds as a line on the
  chain) gain a seeded deterministic simulator, fail points, and a reference model to write their
  permanent failing scenarios against before implementing a line of production code.
- Any future direct clock read outside `core/clock.py` or unallowlisted telemetry attribute fails
  CI automatically.
