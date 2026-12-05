# Wave E2: Instruments — implementation plan

Execution plan for [ADR-0031](../../docs/decisions/ADR-0031-instruments-clock-simulation-and-telemetry.md)
and wave E2 of `notes/engineering.md` (statements 1, 11, and 12 of `docs/engineering-standard.md`).

**Invariants held across every task:**
- **No schema change:** `mendari-engine/3` and `mendari-registry/2` stay unchanged;
  `tests/pins/` diffs remain empty; rollback to `0.3.0` works both ways.
- **No decision change:** the demo agent's evaluation stays at **326 of 600** automated.
- **No new dependencies:** `uv.lock` stays unchanged (uses existing `opentelemetry-api`,
  `hypothesis`, `jsonschema`, stdlib).
- **No round-trip or lock-ratchet regression:** all 17 rows of `tests/baselines/round_trips.json`
  and all 101 sites of `tests/baselines/lock_ratchet.json` stay at or below baseline.
- **Coverage & mutation gates:** branch coverage meets/exceeds all floors, touched lines >= 90%,
  mutation score stays **100.00%** across `core/policy.py`, `core/spec.py`, and
  `core/workflow_runs.py` with 0 new equivalent records.
- **One vocabulary & public tree:** `tests/test_vocabulary.py` and `tests/test_public_tree.py`
  pass cleanly (no local paths anywhere in the repo).

---

## Pre-code gate: independent design review

Before Task 1 begins, an independent reviewer (who wrote none of ADR-0031 or this plan) reviews
ADR-0031 and this plan against the live 0.3.0 codebase on two axes of equal weight:
1. **Correctness & blind spots:** clock/DB-clock monotonicity edge cases, baton-scheduler
   deadlock or non-determinism hazards on Postgres & SQLite, fail-point safety, parser/OpenAPI
   gaps, PHI leakage paths in OTel spans/metrics/headers, and import-linter contract interactions.
2. **Cost & complexity:** production runtime overhead, round-trip/lock impact, CI wall-clock
   budget, and test maintainability.

All accepted findings are folded into ADR-0031 and this plan before code starts.

---

## Task breakdown (test-first, two parallelizable phases)

### Phase 1 — Pure test instruments & one clock (Tasks 1–4)

#### Task 1: One clock (`core/clock.py`), AST guard, and database-clock chained timestamps
- **Files:**
  - `src/mendari/core/clock.py` — add `utc_now()`, `utc_iso()`, `epoch_s()`, `epoch_ms()`,
    `monotonic()`, `perf_counter()`, `override()` context manager (with `chain_uses_clock`),
    and derive `today()` / `seconds_until_tomorrow()` from `utc_now()`.
  - All 41 files with direct wall-clock reads and 19 files with direct monotonic/perf-counter
    reads in `src/mendari/` — route through `core/clock.py` (`providers/deadline.py:_now` wraps
    `clock.monotonic()`). Keep `core/patterns.py`'s 5 `time.thread_time()` calls explicitly
    documented as CPU time.
  - `src/mendari/core/audit/_chain.py` (`_append_many`) and `src/mendari/hub/registry.py`
    (`_append`) — fetch `(hash, prev_at, db_now)` in the existing single head-read statement
    (Postgres `clock_timestamp()` / SQLite `strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')`),
    monotonically clamped against `prev_at`, respecting `clock.override(chain_uses_clock=True)`
    only when explicitly set.
  - `tests/test_clock_source.py` (new) — AST walk of `src/mendari/` failing on any direct clock
    call outside `core/clock.py` (only `core/patterns.py`'s `time.thread_time` exempted); tests
    verifying `clock.override()` moves `utc_now()`, `today()`, `seconds_until_tomorrow()`, and
    `monotonic()` consistently; multi-instance clock-skew test (+60 s vs -60 s Python clocks)
    proving chained timestamps on SQLite and Postgres follow the database clock monotonically;
    NTP-backwards clamp test proving `created_at` never moves backwards below `prev_at`.
- **Verification:** `pytest tests/test_clock.py tests/test_clock_source.py tests/test_audit_integrity.py tests/test_registry_chain.py tests/test_round_trips.py` on SQLite and Postgres 16.16 + `lint-imports` + `MENDARI_LOCK_RATCHET=check`.

#### Task 2: Fuzzing every parser of untrusted input
- **Files:**
  - `tests/test_fuzz_parsers.py` (new) — Hypothesis fuzz targets covering all 10 untrusted parser
    families enumerated in ADR-0031 §2, plus an inventory completeness test checking every parser
    module is covered, `MENDARI_FUZZ_EXAMPLES` override, and deterministic CI profile (<30 s).
  - `tests/fixtures/fuzz/` (new) — committed minimized regression corpus (including any bugs found
    during fuzzing, fixed test-first!).
- **Verification:** `pytest tests/test_fuzz_parsers.py -v` (confirm runtime <30 s, 0 crashes/hangs;
  run locally with `MENDARI_FUZZ_EXAMPLES=2000` once to hunt for real parser edge bugs before
  settling the CI default).

#### Task 3: Contract-driven API testing from `app.openapi()`
- **Files:**
  - `tests/test_openapi_contract.py` (new) — validates `app.openapi()` schemas across open mode,
    sign-in mode, and memberships mode; exercises every documented operation against the ASGI app
    with schema-derived valid and boundary/invalid inputs; asserts 0 unhandled 500s, schema-valid
    responses, standard error envelopes (`detail` + `request_id` + `X-Request-Id`), zero echoed
    input text in 4xx/5xx bodies, and 100% route accounting (exercised or explicitly exempted).
- **Verification:** `pytest tests/test_openapi_contract.py -v` (<20 s).

#### Task 4: Review & action stateful machine + Python reference model
- **Files:**
  - `tests/sim/__init__.py` and `tests/sim/reference_model.py` (new) — pure-Python reference model
    for decisions (live/shadow, workflow runs, holds), reviews, held texts, held actions,
    post-decision action requests, outcomes, and feedback, plus `check_hold_order(events)`
    (shared with the simulator and ready for E4's `audit verify`).
  - `tests/test_state_machine.py` (new) — Hypothesis `RuleBasedStateMachine` driving randomized
    operation sequences against real `Decision` + `AuditStore` on both SQLite and Postgres 16.16,
    asserting step-by-step equivalence with `reference_model.py` and `store.verify()["ok"] is True`.
- **Verification:** `pytest tests/test_state_machine.py -v` on SQLite and Postgres 16.16 (<35 s).

---

### Phase 2 — Fail points, deterministic simulator, PHI-free telemetry & SLOs (Tasks 5–8)

#### Task 5: Zero-overhead fail points (`core/failpoints.py`) & seeded IDs (`core/ids.py`)
- **Files:**
  - `src/mendari/core/failpoints.py` (new) — `_ENABLED` fast path, named point registry, scoped
    `install(...)` context manager, error/crash injection, yield callback hook.
  - `src/mendari/core/ids.py` (new) — `uuid4()`, `token_hex()`, `urandom()` with context/scoped
    `seeded(seed)` override (production always uses stdlib `uuid`/`secrets`/`os.urandom`).
  - Minimal hooks in `src/mendari/core/db.py` (session open, statement before/after, commit
    before/after, plus non-waiting lock simulation hook), `src/mendari/core/decision.py`
    (`ids.uuid4()`, `decision.hold.after_read`, `decision.record.before/after`),
    `src/mendari/core/audit/_governance.py` / `_feedback.py` / `core/actions.py` / `core/phi.py`
    (routed through `core/ids.py`), `src/mendari/providers/http.py`,
    `src/mendari/standards/fhir_client.py`, and `src/mendari/alerts.py`.
  - `tests/test_failpoints.py` (new) — verifies zero-overhead disabled path, pre-commit rollback,
    post-commit dropped answer, upstream failure injection, and seeded ID determinism.
- **Verification:** `pytest tests/test_failpoints.py tests/test_round_trips.py` on SQLite &
  Postgres 16.16 + `lint-imports` + `MENDARI_LOCK_RATCHET=check`.

#### Task 6: Deterministic baton simulator, real hold-fault reproduction, and planted-fault suite
- **Files:**
  - `tests/sim/scheduler.py` and `tests/sim/simulator.py` (new) — deterministic baton scheduler
    driving concurrent workers (`decide`, `hold_automation`, `lift_hold`, `resolve_review`,
    `authorize_action`, multi-instance `Serving` `hold_cache`, crash + restart) on both SQLite
    (`timeout=0`, non-blocking lock) and Postgres (`pg_try_advisory_xact_lock`, short row-lock
    timeout) from `random.Random(seed)`.
  - `tests/sim/seeds.json` (new) — committed regression seeds (including fixed seeds that
    reproduce both unmodified 0.3.0 hold faults on SQLite and Postgres).
  - `tests/test_simulator.py` (new) — runs seeded scenarios on SQLite and Postgres, proves
    identical trace + chain-head replay when a seed runs twice, proves unmodified 0.3.0
    single-instance TOCTOU and cross-instance `HOLD_SECONDS` cache hold faults are caught by
    `check_hold_order(events)`.
  - `tests/test_simulator_faults.py` (new) — injects all 6 planted faults (`PF-1` through `PF-6`)
    one at a time and asserts the simulator catches **all 6** on CI.
  - Lightweight formal-model feasibility spike (`notes/engineering.md:378-380`): verify 1,000
    simulator traces against `reference_model.py` (and document whether a separate formal spec
    tool adds signal or stays a note for E4).
- **Verification:** `pytest tests/test_simulator.py tests/test_simulator_faults.py -v` on SQLite
  and Postgres 16.16 (<45 s).

#### Task 7: PHI-free OpenTelemetry traces & metrics, W3C trace context, and PHI canary
- **Files:**
  - `src/mendari/core/telemetry.py` (new) — allow-listed `SPAN_ATTRIBUTES` and `METRIC_ATTRIBUTES`,
    `start_span(...)`, metric helpers (`record_http`, `record_decision`, `record_provider`,
    `record_db_session`, `record_store_busy`, `record_shed`), W3C `inject_trace_headers(...)` and
    `extract_trace_context(...)` via `opentelemetry-api` alone.
  - Instrumentation hooks in `src/mendari/server/security_log.py` (ASGI request span + HTTP
    metrics), `src/mendari/core/decision.py` (decision span + metrics), `src/mendari/core/db.py`
    (exclusive-session span + `store.busy` metric), `src/mendari/providers/http.py` /
    `src/mendari/standards/fhir_client.py` / `src/mendari/alerts.py` (upstream span + W3C
    `traceparent` injection when recording), and `src/mendari/server/capacity.py` (`decide.shed`
    metric).
  - `tests/support/otel_capture.py` (new) — in-process recording `TracerProvider`/`MeterProvider`
    implementing `opentelemetry-api` ABCs (zero new dependencies).
  - `tests/test_telemetry_canary.py` (new) — verifies all required spans, metrics, allow-list
    enforcement, W3C `traceparent` extraction/injection, no-SDK overhead/header neutrality, and
    the full PHI canary matrix across `off`, `hash`, and `encrypt` modes (0 leaks in logs, spans,
    metrics, or error bodies).
- **Verification:** `pytest tests/test_telemetry_canary.py tests/test_security_log.py tests/test_held_texts.py tests/test_no_text_in_fhir_answers.py` + `lint-imports`.

#### Task 8: Daily service levels, docs, standard update, and full-wave verification
- **Files:**
  - `src/mendari/core/slo.py` (new) and `src/mendari/core/audit/_statistics.py` — compute daily
    service-level indicators per local day (`core/clock.py`) from existing tables (`decisions`,
    `monitor_runs`, `audit_events`), zero schema change.
  - `src/mendari/server/system_routes.py` (`GET /api/system/slo`) and `src/mendari/cli.py`
    (`mendari system slo`) — operator-scoped read-only access; zero PHI.
  - `tests/test_slo.py` (new) — unit, API auth/tenancy, CLI, and PHI-canary tests for daily SLOs.
  - `docs/engineering-standard.md` and `tests/test_engineering_standard.py` — update statements 1,
    11, and 12 (`STILL_TO_HOLD`: `14 -> 12`).
  - `docs/decisions/ADR-0031-instruments-clock-simulation-and-telemetry.md` — record measured
    benchmark, CI minutes, and any "What building it found" notes; update status at merge.
  - `notes/engineering.md`, `tasks/todo.md`, `CHANGELOG.md` (`## Unreleased`).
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
4. Since Wave E2 changes no database schema (`mendari-engine/3` unchanged), merge into `main`
   once clean and green; release version bump can ride with E2 or combine with E3/E4 per owner's
   preference.
