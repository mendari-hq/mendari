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
    `time.monotonic`, `time.monotonic_ns`, `time.perf_counter`, `time.perf_counter_ns`,
    `time.gmtime`, `time.localtime`).
  - Only two narrow, named exemptions exist and are pinned by file/function in
    `tests/test_clock_source.py`:
    1. `core/patterns.py` (`time.thread_time`, 5 calls: per-thread CPU meter).
    2. `core/db.py:_Watchdog` (`time.monotonic`, 2 calls: daemon thread cancelling stuck sockets).
  - Non-clock primitives (`datetime.fromtimestamp`, `time.sleep` outside simulation) remain
    permitted. All 16 existing test files that monkeypatched module-level clock symbols are
    migrated cleanly to `clock.override(...)` (or thin delegating shims where appropriate).
- **Context-scoped clock override (`clock.override(...)`).** Supports `ContextVar`-scoped overrides
  (and an explicit process-wide mode for multi-thread simulation) for `utc` and `monotonic` time.
  During deterministic simulation, monotonic time is stepped deterministically per scheduler tick
  so `DecisionResult.latency_ms` (which feeds `record_sha256`) replays byte-for-byte identically.
- **Database clock for chained events (+0 round trips, +0 lock statements, 1 index scan).**
  - Both `core/audit/_chain.py` (`_append_many`) and `hub/registry.py` (`record_event`) replace
    their single head `SELECT` with one `LEFT JOIN` query returning `(hash, prev_at, db_now)` in a
    single backward PK index scan (always 1 row even on an empty table, guaranteeing `hash` and
    `prev_at` come from the same row):
    ```sql
    SELECT h.hash, h.created_at AS prev_at, <db_now> AS db_now
    FROM (SELECT 1) AS _
    LEFT JOIN (SELECT hash, created_at FROM <events> ORDER BY seq DESC LIMIT 1) AS h ON TRUE
    ```
    where `<db_now>` is:
    - **Postgres:** `to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"')`
    - **SQLite:** `strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')`
  - **Monotonicity clamp:** compare `datetime.fromisoformat(prev_at)` against
    `datetime.fromisoformat(db_now)`. If `prev_at` parses newer (e.g., NTP backwards step or
    mixed-precision legacy row), stamp `prev_at` verbatim so chained `created_at` never moves
    backwards across instances or restarts. All rows in one `_append_many` batch share the clamped
    timestamp.
  - **Override behavior:** `clock.override(..., chain_uses_clock=False)` (default) keeps chained
    events on the database clock so multi-instance clock-skew tests (+60 s vs -60 s Python clocks)
    prove chained timestamps still follow the database monotonically. Setting
    `chain_uses_clock=True` (for deterministic simulation replay and backdated-retention tests)
    stamps `clock.utc_iso("milliseconds")`.
  - Because `created_at` keeps its exact `YYYY-MM-DDTHH:MM:SS.mmm+00:00` format and no schema,
    event kind, or payload key changes, `tests/pins/mendari-engine-3.json` and
    `tests/pins/mendari-registry-2.json` remain unchanged.

### 2. Fuzzing every parser of untrusted input (`tests/test_fuzz_*_parsers.py`)

- Every untrusted-input parser boundary in `src/mendari/` is listed in a checked inventory and
  split across three files so `--dist loadscope` and `coverage-run` parallelize cleanly across
  workers:
  - **`tests/test_fuzz_core_parsers.py`:**
    - `core/agent.py` (`parse_yaml`, `parse_json`, `load_agent` on hostile/fuzzed manifests:
      duplicate keys, deep nesting, huge ints, lone surrogates, `!!binary`, NaN/Inf)
    - `core/origin.py` (`shape_problem`, `long_text`)
    - `core/patterns.py` & `core/templates.py` (RE2 pattern & template compilation/expansion)
    - `core/workflow_runs.py` (`named`, `ordered`, `link`)
    - `core/text.py` (`well_formed`, control/unseen character handling)
    - `core/phi.py` (sealed ciphertext envelope parser)
    - `core/checkpoint.py` (`problem`, `load_public`)
  - **`tests/test_fuzz_standards_parsers.py`:**
    - `standards/fhir_structure.py` (R4 JSON Schema structural validator)
    - `standards/fhir.py`, `standards/fhir_search.py`, `standards/search.py`, `standards/us_core.py`
    - `standards/cds_hooks.py` (CDS Hooks request & prefetch template parser)
    - `standards/oidc.py` (`verify_id_token`, `_valid_jwk`)
    - `standards/smart.py` (`normalize_base`, launch/token parsing)
    - `standards/bulk.py` (`_outputs`, `_retry_after`, `read_ndjson`)
  - **`tests/test_fuzz_server_hub_parsers.py`:**
    - `server/shared.py` (`shadow_mode`, `links`, `refuse_links`)
    - `server/auth.py`, `server/backend_services.py`, `server/cds_clients.py`, `server/scopes.py`,
      `server/origin.py`, `server/limits.py`, `server/security_log.py`, `server/audit_routes.py`
      (JWT/JWKS/cookie/scope/origin/IP/request-id/cursor parsers)
    - `providers/agent.py`, `providers/llm.py` (`parse_response`, `validate_response`), `providers/http.py`
    - `hub/archive.py`, `hub/site_reports.py`, `hub/site_signing.py`, `hub/evaluations.py`,
      `hub/acceptance.py`, `hub/yank.py`, `hub/checkpoint.py`
    - `mcp.py` (JSON-RPC tool argument parsing)
- **Settings & invariant:** Every Hypothesis fuzz target uses
  `@settings(derandomize=True, database=None, deadline=None, suppress_health_check=[HealthCheck.too_slow])`
  so `coverage-run` branch tracing never flakes, with `MENDARI_FUZZ_EXAMPLES` for deeper local runs
  and minimized regression inputs committed under `tests/fixtures/fuzz/`. Arbitrary inputs must
  either return well-formed output or raise only the documented Mendari refusal/validation error —
  never `AttributeError`, `KeyError`, `TypeError`, `IndexError`, `RecursionError`, `UnicodeError`,
  `ZeroDivisionError`, or unhandled crash.

### 3. Contract-driven API testing from Mendari's own OpenAPI document (`tests/test_openapi_contract.py`)

- Reads the live `app.openapi()` schema across **four** deployment configurations so the full
  mounted surface (**176** operations across **157** paths) is covered:
  1. Open mode (88 ops)
  2. Sign-in (`claims`) mode (88 ops)
  3. Memberships + `encrypt` mode (103 ops)
  4. Memberships + `encrypt` + `MENDARI_REGISTRY=on` + `MENDARI_AGENT_STORE=on` +
     `MENDARI_REGISTRY_REVIEW_ORG` (176 ops)
- Stubs outbound providers so no contract call ever reaches a live network endpoint.
- Validates every schema in `app.openapi()` as valid JSON Schema, and drives every operation (except
  a small named exemption list with explicit reasons, such as OIDC external callback requiring a
  live IdP) with schema-derived valid and boundary/malformed inputs, asserting:
  - **0** unhandled 500 Internal Server Errors,
  - every `/api/*` and `/registry/*` 2xx JSON response conforms to its declared OpenAPI schema
    (and 204 responses carry empty bodies; NDJSON exports parse cleanly),
  - every `/fhir/*` response (2xx and 4xx `OperationOutcome`) validates structurally via
    `standards/fhir_structure.py`,
  - every `/api/*` 4xx error conforms to Mendari's error envelope (`detail`, `request_id`), and
    every response across all prefixes carries `X-Request-Id`,
  - **no request-body or query-parameter input values** are echoed in any 4xx/5xx body (404
    unknown-resource path identifiers returned by existing lookup handlers are tracked separately
    and never contain patient bodies or query values).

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
- Split into `tests/test_state_machine_sqlite.py` and `tests/test_state_machine_postgres.py` (with
  `deadline=None, suppress_health_check=[HealthCheck.too_slow]`) so `--dist loadscope` and
  `coverage-run` run them in parallel.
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
      the route's model forbids, whatever its words: a key not shaped like a field's name is
      shown as `*`, as a decision's reasons show one.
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
