# Wave E2: Instruments — implementation plan

Execution plan for [ADR-0031](../../docs/decisions/ADR-0031-instruments-clock-simulation-and-telemetry.md)
and wave E2 of `notes/engineering.md` (statements 1, 11, and 12 of `docs/engineering-standard.md`).
Revised after independent pre-code design review (`handoff/e2-plan-review/REPORT.md`, in the lead's
working notes outside the repository: all 24 findings `E2D-1`–`E2D-24` folded in).

**Invariants held across every task:**
- **No schema change:** `mendari-engine/3` and `mendari-registry/2` stay unchanged;
  `tests/pins/` diffs remain empty; rollback to `0.3.0` works both ways.
- **No decision change:** the demo agent's evaluation stays at **326 of 600** automated.
- **No new dependencies:** `uv.lock` stays unchanged (uses existing `opentelemetry-api==1.45.2`,
  `hypothesis`, `jsonschema`, stdlib).
- **No round-trip or lock-ratchet regression:** all 17 rows of `tests/baselines/round_trips.json`
  and all 101 sites of `tests/baselines/lock_ratchet.json` stay at or below baseline.
- **Import-linter contracts (`pyproject.toml`):**
  - `core/slo.py` stays outside `core/audit/` (`exhaustive = true` on `core/audit/*`) and exposes
    pure computation functions imported by `core/audit/_statistics.py` (never the reverse).
  - `mendari.errors`, `mendari.parallel`, and `mendari.agent_kit` never import `mendari.core`.
  - `core/telemetry.py` accepts plain strings/ints and never imports Starlette or `mendari.server`.
- **Coverage & mutation gates:** branch coverage meets/exceeds all floors, touched lines >= 90%,
  mutation score stays **100.00%** across `core/policy.py`, `core/spec.py`, and
  `core/workflow_runs.py` with 0 new equivalent records. All planted faults (`PF-1`–`PF-6`) are
  injected strictly from test code, never via branches in `src/mendari/`.
- **Hypothesis CI discipline:** every new Hypothesis test sets
  `@settings(derandomize=True, database=None, deadline=None, suppress_health_check=[HealthCheck.too_slow])`
  so `coverage-run` tracing never causes flaky deadline failures.
- **One vocabulary & public tree:** `tests/test_vocabulary.py` and `tests/test_public_tree.py`
  pass cleanly (no local paths anywhere in the repo).

---

## Task breakdown (test-first, two phases)

### Phase 1 — One clock, parser fuzzing, OpenAPI contract, and stateful machine (Tasks 1–4)

#### Task 1: One clock (`core/clock.py`), AST guard, and database-clock chained timestamps
- **Files:**
  - `src/mendari/core/clock.py` — add `utc_now()`, `utc_iso()`, `epoch_s()`, `epoch_ms()`,
    `monotonic()`, `perf_counter()`, `override(utc=..., monotonic=..., chain_uses_clock=False)`
    (supporting both `ContextVar` and process-wide multi-thread simulation mode), and derive
    `today()` / `seconds_until_tomorrow()` from `utc_now()`.
  - All 41 files with direct wall-clock calls (81 sites), 19 files with monotonic/perf-counter
    calls (51 sites; keeping `core/db.py:_Watchdog`'s 2 OS socket-timeout reads explicitly
    exempted so virtual clock jumps never kill live Postgres sockets), and the **5 non-call
    default-argument bindings** (`evals/store_jobs.py:280`, `server/cds_clients.py:213`,
    `server/recalls.py:162`, `server/system.py:1267`, `standards/bulk.py:72`) — route through
    `core/clock.py` (resolving defaults at call time so `clock.override()` applies;
    `providers/deadline.py:_now` delegates to `clock.monotonic()`). Keep `core/patterns.py`'s 5
    `time.thread_time()` calls explicitly exempted as a thread CPU meter.
  - Migrate/align the 16 existing test files monkeypatching module-level clock symbols
    (`test_session_store.py`, `test_smart.py`, `test_smart_sealing.py`, `test_sessions.py`,
    `test_monitor_cron.py`, `test_signed_checkpoint.py`, `test_rate_limit_cost.py`,
    `test_job_claim.py`, `test_job_held.py`, `test_packet.py`, `test_epic_data_fit.py`,
    `test_registry_tokens.py`, `tests/browser/test_agent_store.py`, and related suites).
  - `src/mendari/core/audit/_chain.py` (`_append_many`) and `src/mendari/hub/registry.py`
    (`record_event`) — replace the single head `SELECT` with one `LEFT JOIN` query returning
    `(hash, prev_at, db_now)` in 1 backward PK index scan (Postgres `clock_timestamp()`, SQLite
    `strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')`), monotonically clamped against `prev_at` via
    `datetime.fromisoformat` (stamping `prev_at` verbatim when `prev_at > db_now`; all entries in
    a batch share the clamped timestamp), honoring `chain_uses_clock=True` only when explicitly
    set.
  - `tests/test_clock_source.py` (new) — AST walk of `src/mendari/` inspecting ALL `ast.Attribute`
    and `ast.Name` references to banned clock functions (not only `ast.Call`), allowing only the
    2 pinned exemptions (`core/patterns.py` `thread_time` and `core/db.py:_Watchdog` `monotonic`)
    and non-clock primitives (`datetime.fromtimestamp`, `time.sleep`); multi-instance clock-skew
    test (+60 s vs -60 s Python clocks) on SQLite and Postgres proving chained timestamps follow
    the database clock monotonically; NTP-backwards & mixed-precision clamp tests.
- **Verification:** `pytest tests/test_clock.py tests/test_clock_source.py tests/test_audit_integrity.py tests/test_registry_chain.py tests/test_round_trips.py tests/browser/test_agent_store.py` + affected 16 test files on SQLite and Postgres 16.16 + `lint-imports` + `MENDARI_LOCK_RATCHET=check`.

#### Task 2: Fuzzing every parser of untrusted input (split across 3 files for parallel CI)
- **Files:**
  - `tests/test_fuzz_core_parsers.py` (new) — `core/agent.py` (`parse_yaml`, `parse_json`,
    `load_agent`), `core/origin.py` (`shape_problem`, `long_text`), `core/patterns.py`,
    `core/templates.py`, `core/workflow_runs.py`, `core/text.py`, `core/phi.py`, `core/checkpoint.py`.
  - `tests/test_fuzz_standards_parsers.py` (new) — `standards/fhir_structure.py`,
    `standards/fhir.py`, `standards/fhir_search.py`, `standards/search.py`, `standards/us_core.py`,
    `standards/cds_hooks.py`, `standards/oidc.py`, `standards/smart.py`, `standards/bulk.py`.
  - `tests/test_fuzz_server_hub_parsers.py` (new) — `server/shared.py`, `server/auth.py`,
    `server/backend_services.py`, `server/cds_clients.py`, `server/scopes.py`, `server/origin.py`,
    `server/limits.py`, `server/security_log.py`, `server/audit_routes.py`, `providers/agent.py`,
    `providers/llm.py`, `providers/http.py`, `hub/archive.py`, `hub/site_reports.py`,
    `hub/site_signing.py`, `hub/evaluations.py`, `hub/acceptance.py`, `hub/yank.py`,
    `hub/checkpoint.py`, `mcp.py`, plus an inventory completeness test.
  - `tests/fixtures/fuzz/` (new) — committed minimized regression corpus (fixing any real parser
    bugs uncovered during local `MENDARI_FUZZ_EXAMPLES=1000` sweeps test-first).
- **Verification:** `pytest tests/test_fuzz_*_parsers.py -v` (<15 s per file under `loadscope`).

#### Task 3: Contract-driven API testing from `app.openapi()` across all 4 modes
- **Files:**
  - `tests/test_openapi_contract.py` (new) — validates `app.openapi()` schemas across all 4 modes:
    (1) open (88 ops), (2) sign-in `claims` (88 ops), (3) memberships + `encrypt` (103 ops),
    (4) memberships + `encrypt` + `MENDARI_REGISTRY=on` + `MENDARI_AGENT_STORE=on` +
    `MENDARI_REGISTRY_REVIEW_ORG` (176 ops). Stubs outbound providers (zero network calls).
    Exercises every documented operation (except small named exemptions with explicit reasons),
    asserting: 0 unhandled 500s; schema-valid JSON on `/api/*` and `/registry/*` (and empty bodies
    on 204 / valid NDJSON on exports); FHIR R4 structural validation (`fhir_structure.py`) on
    `/fhir/*` responses including `OperationOutcome` errors; `{"detail", "request_id"}` on `/api/*`
    errors; `X-Request-Id` on all responses; zero echoed request-body or query-parameter input
    values in any 4xx/5xx body.
- **Verification:** `pytest tests/test_openapi_contract.py -v` (<25 s).

#### Task 4: Review & action stateful machine and Python reference model (split SQLite/Postgres)
- **Files:**
  - `tests/sim/__init__.py` and `tests/sim/reference_model.py` (new) — pure-Python reference model
    covering decisions (live/shadow, workflow runs, holds), reviews, held texts, held actions,
    post-decision action requests, outcomes, and feedback, plus `check_hold_order(events, decisions_by_id)`
    checking both automated `decision.created` (`outcome == AUTO`) and automated `action.proposed`
    (`disposition == "released"`).
  - `tests/test_state_machine_sqlite.py` and `tests/test_state_machine_postgres.py` (new) —
    Hypothesis `RuleBasedStateMachine` driving randomized operation sequences against real
    `Decision` + `AuditStore` with fixture held-text/action counts bounded to <= 2 each (staying
    within `lock_ratchet.json`'s 22-statement cap on `_Decisions.record` and 11 on
    `_Review.resolve_review`), asserting step-by-step equivalence with `reference_model.py` and
    `store.verify()["ok"] is True`.
- **Verification:** `pytest tests/test_state_machine_sqlite.py tests/test_state_machine_postgres.py -v`
  on SQLite and Postgres 16.16 with `MENDARI_LOCK_RATCHET=check`.

---

### Phase 2 — Fail points, deterministic simulator, PHI-free telemetry & daily SLOs (Tasks 5–8)

#### Task 5: Zero-overhead fail points (`core/failpoints.py`), seeded IDs (`core/ids.py`), and `core/db.py` simulation hooks
- **Files:**
  - `src/mendari/core/failpoints.py` (new) — `_ENABLED = False` fast path, named fail-point
    registry, scoped `install(...)` context manager, error/crash injection, scheduler yield callback.
  - `src/mendari/core/ids.py` (new) — `uuid4()`, `token_hex(nbytes)`, `token_bytes(nbytes)`
    (no unused `urandom()` or `token_urlsafe()`), with `seeded(seed)` override; route
    `core/decision.py`, `core/actions.py`, `core/phi.py`, `core/session_seal.py`, `core/written.py`,
    `core/audit/_notes.py`, `core/audit/_governance.py`, `core/audit/_feedback.py` through it.
  - `src/mendari/core/db.py` — fail-point hooks (`db.session.open`, `db.statement.before/after`,
    `db.commit.before/after`), Postgres simulation non-waiting lock path draining
    `while cursor.nextset():` on `pg_try_advisory_xact_lock` and rolling back + exiting
    `pool.connection()` before yielding on `acquired=False`, keeping `Bounds.sqlite_busy_s` and
    `_at_most` unchanged while letting `SqliteBackend._connect` bypass both (setting
    `waited = 0.0` directly) in non-blocking file-WAL simulation mode, and `db.retried()`
    simulation jitter/yield hook.
  - `src/mendari/core/decision.py` — `decision.hold.after_read` (around line 968),
    `decision.authorize.after_hold_read` (around line 613), `decision.record.before/after`.
  - `src/mendari/server/serving.py` — optional `recall_background: bool = True` on `build_serving`
    so simulator instances spawn zero background `RecallWatch` threads.
  - `src/mendari/providers/http.py`, `src/mendari/standards/fhir_client.py`, `src/mendari/alerts.py`
    — upstream fail points (`upstream.provider.*`, `upstream.fhir.*`, `upstream.alert.*`).
  - `tests/test_failpoints.py` (new) — disabled fast path, pre-commit rollback, post-commit
    dropped answer, upstream failure injection, seeded ID/nonce/note_ref determinism.
- **Verification:** `pytest tests/test_failpoints.py tests/test_round_trips.py` on SQLite &
  Postgres 16.16 + `lint-imports` + `MENDARI_LOCK_RATCHET=check`.

#### Task 6: Deterministic baton simulator, live 0.3.0 hold-fault reproduction, and 6 planted faults
- **Files:**
  - `tests/sim/scheduler.py` and `tests/sim/simulator.py` (new) — seeded baton scheduler driving
    concurrent workers (`decide`, `authorize_action`, `hold_automation`, `lift_hold`,
    `resolve_review`, multi-instance `build_serving(recall_background=False)` `held` closure, crash
    + restart) on file-based SQLite WAL and Postgres 16.16 (`Bounds(readers=max(8, n+2),
    writers=max(4, n), lock_s=0.001)`), stepping simulated monotonic and wall clocks per tick so
    `latency_ms` and chain hashes are bitwise deterministic.
  - `tests/sim/seeds.json` (new) — committed regression seeds (including fixed seeds reproducing
    all 3 live 0.3.0 hold faults on SQLite and Postgres).
  - `tests/test_simulator.py` (new) — proves identical trace + chain-head replay on twice-run seeds
    (SQLite & Postgres) and proves `check_hold_order(events, decisions_by_id)` catches all 3 live
    0.3.0 hold faults from committed seeds.
  - `tests/test_simulator_faults.py` (new) — injects all 6 planted faults (`PF-1` on Postgres,
    `PF-2`–`PF-6` on SQLite & Postgres) strictly from test code (zero production branches) and
    asserts all 6 are caught.
- **Verification:** `pytest tests/test_simulator.py tests/test_simulator_faults.py -v` on SQLite
  and Postgres 16.16 + `MENDARI_LOCK_RATCHET=check`.
- **As built (Tasks 5 and 6; ADR-0031, section 5, says each in full):** the fail points'
  switch is `failpoints.ENABLED`; `core/ids.py` also draws a retry's wait (`jitter`) and a
  deployment's id, and a refused write waits on `clock.sleep`; no lock path of the
  simulation's own was put in `core/db.py` (the scheduler asks the database whether the lock
  is held, on its own connection), so `_transaction` and `SqliteBackend._connect` are as they
  were but for their fail points; the function that takes `recall_background` is
  `start_serving`; a run's stores take a lock wait of one second and no idle bound; the
  planted faults are `tests/sim/planted.py`, and `PF-1` is found as the chain's unique index
  refusing the second writer; `tests/sim/seeds.json` holds a fourth hold window the
  simulator found (`forgetting`).

#### Task 7: PHI-free OpenTelemetry traces & metrics, W3C trace context, and PHI canary
- **Files:**
  - `src/mendari/core/telemetry.py` (new) — aligned `SPAN_ATTRIBUTES` and `METRIC_ATTRIBUTES`
    allow-lists, `start_span(..., record_exception=False, set_status_on_exception=False)` setting
    only `mendari.error.type` and `Status(StatusCode.ERROR, type(exc).__name__)` on exceptions,
    `telemetry.override(tracer_provider=..., meter_provider=...)` context override (avoiding OTel's
    global `Once` guard in xdist workers), W3C `extract_trace_context` / `inject_trace_headers`
    gated on `span.get_span_context().is_valid`, metric helpers with `MAX_METRIC_AGENTS = 64`
    cardinality cap and `mendari.org` excluded from high-volume metrics. Zero Starlette/`server`
    imports.
  - Instrumentation hooks in `src/mendari/server/security_log.py` (ASGI request span + HTTP
    metrics), `src/mendari/core/decision.py` (decision span + metrics AND provider span +
    `mendari.provider.calls` around `provider.answer(inputs)`), `src/mendari/core/db.py`
    (exclusive-session span + `mendari.db.sessions` / `mendari.store.busy`),
    `src/mendari/server/capacity.py` (`mendari.decide.shed`), and `src/mendari/providers/http.py`,
    `src/mendari/standards/fhir_client.py`, `src/mendari/alerts.py` (W3C `traceparent` injection).
  - `tests/support/otel_capture.py` (new) — in-process recording `TracerProvider`/`MeterProvider`
    implementing `opentelemetry-api` ABCs and delegating `start_as_current_span` through
    `opentelemetry.trace.use_span` (zero new dependencies).
  - `tests/test_telemetry_canary.py` (new) — tests all required spans & metrics, allow-list
    enforcement, all 3 W3C `traceparent` modes (no SDK + no header, no SDK + incoming header,
    recording provider), one isolated subprocess test verifying global `trace.set_tracer_provider`
    / `metrics.set_meter_provider`, and the full PHI canary matrix across `off`, `hash`, and
    `encrypt` (including an exception carrying the canary in `str(exc)` escaping a span).
- **Verification:** `pytest tests/test_telemetry_canary.py tests/test_security_log.py tests/test_held_texts.py tests/test_no_text_in_fhir_answers.py` + `lint-imports`.

#### Task 8: Daily service levels, standard update, docs, and full-wave verification
- **Files:**
  - `src/mendari/core/slo.py` (new, pure computation outside `core/audit/`) and
    `src/mendari/core/audit/_statistics.py` (`daily_service_levels(days=7)`): scoped by `_scope()`
    when `tenancy.current()` is set (deployment-wide on CLI/open mode, optional `org` on CLI),
    `days` bounded `1..90`, reading `decisions` (recorded availability `COALESCE(provider_errors, 0) = 0`,
    Postgres `percentile_cont` / bounded SQLite percentiles, outcomes, pending backlog/age),
    `monitor_days` (`null` beyond `MONITOR_KEPT_DAYS = 7`), and O(1) audit continuity
    (`audit_events ORDER BY seq DESC LIMIT 1` on CLI/open, `system_runs` and latest checkpoint
    date/status omitting `audit_checkpoints.hash` on HTTP).
  - `src/mendari/server/system_routes.py` (`GET /api/system/slo`, `days: int = Query(default=7, ge=1, le=90)`;
    already covered by `server/auth.py`'s `/api/system(/|$)` -> `operate` rule),
    `src/mendari/cli.py` (`mendari system slo --db ... --days 7 [--org ...]`).
  - `tests/test_slo.py` (new) + route-exhaustiveness updates in `tests/test_auth.py`,
    `tests/test_memberships.py`, `tests/test_two_organizations.py`, `tests/test_system_routes.py`.
  - `docs/engineering-standard.md`, `tests/test_engineering_standard.py` (`STILL_TO_HOLD: 14 -> 12`),
    `docs/decisions/ADR-0031-instruments-clock-simulation-and-telemetry.md` (measured figures +
    "What building it found"), `notes/engineering.md`, `tasks/todo.md`, `CHANGELOG.md`
    (`## Unreleased`).
  - The changelog names what phase 1 changed for a caller, which no commit of its own said: **an
    error repeats no value it was sent** (ADR-0031, section 3). The messages reworded for it: an
    unknown agent in a query (`no such agent`), an unknown dataset, an unknown decision of an
    agent, an unknown role, an administrative event kind that is none, a review's label; then,
    with the seeded contract test, a provider slot or a variant the agent does not have, a
    rating's expected question and label, a CDS hook's name, a card no decision answered (by its
    place, `feedback[0]`), a key's or a client's scope (by its place, `scope 2 of 3`, and no
    resource type), an edit's file path (`files[0]`), a promotion's report (`reports[0]`), a job's
    dataset name and variants, a launch's focus; and a validation error's `loc` holds the
    route's own names only. Also: a job's dataset reference takes exactly one key (`name` or
    `id`), and four answers declare what they always hold in the API's document
    (`DecisionAnswer`, `TrailRecord`, `PendingByAgent`).
  - And what Task 7 changed for an operator and a caller: **traces and metrics, to whoever
    listens** (ADR-0031, section 6; `docs/deploying-with-phi.md`, *Traces and metrics*: the four
    spans, the eight instruments, what they carry, and that nothing is emitted until the
    deployment sets its own SDK's providers); **a caller's `traceparent` is followed and passed
    upstream** (an agent's service, a model provider, a FHIR server, an EHR's and an identity
    provider's token and key endpoints, the alert webhook: a new header on those calls when the
    request came with one or an SDK listens, and never a `tracestate` of the caller's);
    **FastAPI's own OpenTelemetry telemetry is off** in the engine and the registry (a
    deployment that had set a global SDK got FastAPI's request spans, with the raw path and
    query, and its log records of unhandled exceptions: it now gets Mendari's spans instead);
    and **the security log's `method` is `_OTHER` for a method no server knows** (it was the
    word the client sent).
- **Verification:**
  - Demo agent evaluation: **326 of 600** automated unchanged.
  - `scripts/bench_chain.py --check tests/baselines/bench_chain.json` + `tests/test_round_trips.py`
    (direct + PgBouncer) + `MENDARI_LOCK_RATCHET=check` on Postgres 16.16.
  - Full SQLite suite, full Postgres 16.16 suite, `pytest -m browser`, `MENDARI_WRITE_PIN=1`
    (empty `tests/pins/` diff), `scripts/run_mutmut.py` + `scripts/check_mutants.py` (100.00%),
    `ruff`, `mypy`, `lint-imports`, `check_doc_snippets.py`, `mkdocs build --strict`, DCO.

---

## Independent reviews & merge gate

After Tasks 1–8 pass locally and on CI:
1. Two independent reviews in parallel (Review A: clock, DB-clock monotonicity, fail points, baton
   simulator, planted faults, security/tenancy/PHI; Review B: fuzzers, OpenAPI contract, stateful
   machine, OTel telemetry, PHI canary, SLOs, cost/round-trips, docs).
2. Fix all findings test-first and re-check until clean (0 defects, 0 nits).
3. All 37+ CI checks green (including `coverage`, `mutation`, `round-trips`, `browser`,
   `older-releases`).
4. Because Wave E2 changes no database schema (`mendari-engine/3` unchanged), merge into `main`
   once clean and green; release version bump can ride with E2 or combine with E3/E4 per owner's
   preference.
