# SPDX-License-Identifier: Apache-2.0
"""Every module of the package, by where what it reads comes from (ADR-0031, section 2).

A reviewed list. A module that parses untrusted input is under `FUZZED`, with the fuzz file
whose target calls it; one that such input reaches only through a fuzzed parser, or only once a
fuzzed parser checked it, is under `THROUGH` or `AFTER`, with that parser. Every other module
is under the reason it reads none. `tests/test_fuzz_core_parsers.py` holds
the list to `src/mendari/`: a module that is on none of these fails there, so a new parser
cannot arrive unseen, and a new module is placed by whoever adds it, under review.

**Untrusted input** is what a party outside the deployment controls before anything checked it:
a caller's headers, query and body; a token, a cookie, a cursor; a file or an archive a
registry or an upload brought; a provider's or a remote server's answer; and a stored value a
writer to the database could change where the engine seals it against that.

Paths are relative to `src/mendari/`.
"""

from __future__ import annotations

CORE = "test_fuzz_core_parsers.py"
STANDARDS = "test_fuzz_standards_parsers.py"
SERVER_HUB = "test_fuzz_server_hub_parsers.py"
LOG = "test_fuzz_log_parsers.py"
JOURNAL = "test_fuzz_recovery_journal_parsers.py"

# A parser of untrusted input, fuzzed directly: a target of the file named calls it.
FUZZED: dict[str, str] = {
    # An agent's files, a decision's input and how deep JSON from outside nests, patterns and
    # templates, a workflow run's ids, sealed values, a signed checkpoint, a proposed action.
    "core/agent.py": CORE,
    "core/_improvement.py": CORE,
    "core/nesting.py": CORE,
    "core/origin.py": CORE,
    "core/patterns.py": CORE,
    "core/templates.py": CORE,
    "core/workflow_runs.py": CORE,
    "core/text.py": CORE,
    "core/phi.py": CORE,
    "core/checkpoint.py": CORE,
    "core/actions.py": CORE,
    "core/session_seal.py": CORE,
    "core/decision.py": CORE,
    # An `Idempotency-Key` header, and a keyed request's body as its fingerprint reads it.
    "core/request_key.py": CORE,
    "core/layout.py": CORE,
    "core/layout_catalog.py": CORE,
    "core/replay_arithmetic.py": CORE,
    "core/replay.py": CORE,
    "core/replay_wire.py": CORE,
    "core/telemetry.py": CORE,  # a request's `traceparent` header, and its method
    # A release token a runner sends back, and the key set and introductions it is checked by.
    "release_format.py": CORE,
    # What a verifier of a log is given: heads, receipts, keys, tiles, an answer (ADR-0039).
    "log_format.py": LOG,
    "core/log/identity.py": LOG,
    "hub/pull_log.py": LOG,
    "core/log/s3.py": LOG,
    "core/log/archive_store.py": LOG,
    # The recovery journal as a custodian gives it back (ADR-0042).
    "core/recovery/journal.py": JOURNAL,
    # What a FHIR, CDS Hooks, SMART or OpenID Connect party sends.
    "standards/fhir_structure.py": STANDARDS,
    "standards/fhir.py": STANDARDS,
    "standards/fhir_search.py": STANDARDS,
    "standards/search.py": STANDARDS,
    "standards/us_core.py": STANDARDS,
    "standards/cds_hooks.py": STANDARDS,
    "standards/oidc.py": STANDARDS,
    "standards/smart.py": STANDARDS,
    "standards/bulk.py": STANDARDS,
    "standards/decide_op.py": STANDARDS,
    "standards/jwt_time.py": STANDARDS,
    # What a caller, a provider and a registry send, and what the agent kit reads.
    "server/shared.py": SERVER_HUB,
    "server/auth.py": SERVER_HUB,
    "server/backend_services.py": SERVER_HUB,
    "server/cds_clients.py": SERVER_HUB,
    "server/cds_replay.py": SERVER_HUB,
    "server/scopes.py": SERVER_HUB,
    "server/origin.py": SERVER_HUB,
    "server/limits.py": SERVER_HUB,
    "server/security_log.py": SERVER_HUB,
    "server/audit_routes.py": SERVER_HUB,
    # `Prefer: wait`, `Mendari-Answer-Salt` and a tile's name in a log route's path (ADR-0039).
    "server/log_routes.py": SERVER_HUB,
    "core/log/receipts.py": SERVER_HUB,
    "server/sessions.py": SERVER_HUB,
    "server/cors.py": SERVER_HUB,
    "server/recalls.py": SERVER_HUB,
    "providers/agent.py": SERVER_HUB,
    "providers/llm.py": SERVER_HUB,
    "providers/http.py": SERVER_HUB,
    "providers/agent_calibration.py": SERVER_HUB,
    "hub/archive.py": SERVER_HUB,
    "hub/site_reports.py": SERVER_HUB,
    "hub/site_signing.py": SERVER_HUB,
    "hub/evaluations.py": SERVER_HUB,
    "hub/acceptance.py": SERVER_HUB,
    "hub/admin_history.py": SERVER_HUB,
    "client/_registry.py": SERVER_HUB,
    "hub/yank.py": SERVER_HUB,
    "hub/checkpoint.py": SERVER_HUB,
    "mcp.py": SERVER_HUB,
    "agent_kit.py": SERVER_HUB,
    "server/fhir_replay.py": SERVER_HUB,
    "server/registry_retries.py": SERVER_HUB,
    "server/smart_replay.py": SERVER_HUB,
}

# Untrusted input reaches it only through a fuzzed parser's entry point, named beside it, and
# that parser's target drives it with the same hostile input (a coverage run of the three fuzz
# files shows each of these running under them).
THROUGH: dict[str, str] = {
    # A manifest, read by `load_agent`: its models, its caps on the bounded engine, its input
    # schema's graph, its providers' settings, and the syntax of its patterns as RE2 takes them.
    "core/spec.py": "core/agent.py",
    "core/caps.py": "core/agent.py",
    "core/schema_graph.py": "core/agent.py",
    "core/re2_syntax.py": "core/patterns.py",
    "providers/__init__.py": "core/agent.py",
    "providers/composite.py": "core/agent.py",
    # A decision's input, read by `Decision.decide`: the agent's input schema, its rules'
    # keywords on the input's texts, and the canonical JSON it is hashed and sealed as.
    "core/canonical.py": "core/decision.py",
    # What a recovery journal's custodian is sent, and its client is answered: the journal's own
    # verifier reads both.
    "core/recovery/custodian.py": "core/recovery/journal.py",
    "core/input_schema.py": "core/decision.py",
    "providers/base.py": "core/decision.py",
    "providers/rules.py": "core/decision.py",
    "providers/fixture.py": "core/decision.py",
    # A FHIR record, read by `Decision.decide_fhir` and the profile check: what of it the
    # agent's sources cover, and its terminology.
    "standards/data_coverage.py": "core/decision.py",
    "standards/terminology.py": "standards/us_core.py",
}

# What it reads of untrusted input was checked by a fuzzed parser first, named beside it: it is
# handed that parser's result, never the raw input.
AFTER: dict[str, str] = {
    "core/policy_view.py": "core/replay_wire.py",
    "core/card.py": "core/agent.py",  # an agent's files, through the agent's own readers
    "providers/judge.py": "providers/llm.py",  # a model judge's answer is a model's
    "server/guard.py": "server/auth.py",  # a caller's credentials and scopes
    "core/idempotency.py": "core/request_key.py",  # a key's hash and a request's fingerprint
    "server/idempotency.py": "core/request_key.py",  # a caller's key and a keyed body
    "core/releases.py": "release_format.py",  # a release token's claims, once verified
    "client/_releases.py": "release_format.py",  # a deployment's key set and its tokens
    "client/_logs.py": "log_format.py",  # an engine's heads, receipts and export, and its state
    "hub/sites.py": "hub/site_signing.py",  # a site's signed records
    "hub/site_evidence.py": "hub/site_reports.py",  # what is computed from its reports
    "hub/regression.py": "hub/evaluations.py",  # and from evaluation records
}

# A caller's values reach it over HTTP only, after the framework read the request into the
# route's declared model (or the route read it with a parser above): the contract test asks
# every documented operation for what is there, for what is not, and with a value of its own in
# each place a caller's can go (`tests/test_openapi_contract.py`).
OVER_HTTP: tuple[str, ...] = (
    "server/action_routes.py",
    "server/agent_routes.py",
    "server/app.py",
    "server/archive_job.py",  # scheduler authentication before a request-scoped identity
    "server/connection_routes.py",
    "server/custodian.py",  # a service of its own, whose bodies the journal's verifier reads
    "server/decide_routes.py",
    "server/errors.py",
    "server/feedback_routes.py",
    "server/fhir_routes.py",
    "server/governance_routes.py",
    "server/health_routes.py",
    "server/hub_routes.py",
    "server/registry_routes.py",
    "server/scheduled_routes.py",
    "server/smart_check.py",
    "server/smart_routes.py",
    "server/store_routes.py",
    "server/store_tests.py",  # authenticated version-test requests and aggregate replays
    "server/system_routes.py",
    "server/written_routes.py",
    "hub/registry.py",  # the registry's own routes, mounted under /registry in the fourth mode
    "hub/log.py",  # registry proofs use the same tile paths and log documents as the engine
    # What those routes hand a caller's checked values to.
    "core/accounts.py",
    "core/agent_store.py",
    "core/connections.py",
    "core/written.py",
    "evals/dataset_checks.py",
    "evals/store_jobs.py",
    "providers/reach.py",
    "server/serving.py",
    "standards/fhir_client.py",  # an EHR's answers, read as JSON and then by the parsers above
    "standards/linked.py",
)

# It reads what the deployment's own operator wrote, or what the engine itself stored: the
# environment, a settings or data file named on the command line, the store's own rows and the
# records made from them. Not an outside party's (the threat model's operator is trusted).
OWN: tuple[str, ...] = (
    "alerts.py",
    "cli.py",
    "install.py",
    "notices.py",
    "settings.py",
    "hub/evaluation_page.py",
    "hub/admin_approval.py",  # candidate rows from the registry's own opening
    "hub/admin_keys.py",  # the middleware's typed claim and the database clock
    "core/store_admin.py",  # the organization's signed-in administration results, from its own rows
    "core/upload_lease.py",  # generated upload IDs and server-owned lease rows
    "core/outstanding.py",  # the stores' own rows, read for the operator: ids and counts
    "server/evaluation_replay.py",  # stored key bindings and the chosen evaluation configuration
    "server/cds_cards.py",  # reconstruct cards from stored decisions and ordered references
    "core/audit/__init__.py",
    "core/audit/_fhir_replay.py",  # scoped immutable rows and previously validated events
    "core/audit/_accounts.py",
    "core/audit/_administrative_events.py",
    "core/audit/_base.py",
    "core/audit/_chain.py",
    "core/audit/_decisions.py",
    "core/audit/_feedback.py",
    "core/audit/_governance.py",
    "core/audit/_health.py",
    # the log's lag and its reopening (ADR-0039): the chain's and the log's own rows
    "core/audit/_log.py",
    "core/audit/_machines.py",
    "core/audit/_notes.py",
    "core/audit/_operations.py",
    # the stops' order (ADR-0037): the chain's own events and records (`_payload`,
    # `_record_of`, `_instant` read their stored payloads, records and times)
    "core/audit/_order.py",
    # a replay (ADR-0037): the store's own record, events and notes, rebuilt as first answered
    "core/audit/_replay.py",
    # a replay scan (ADR-0040): the store's own rows, hashed against the chain, then handed to
    # the fuzzed offline reader (`core/replay.py`)
    "core/audit/_replay_scan.py",
    "core/audit/_reports.py",
    "core/audit/_retention.py",
    "core/audit/_review.py",
    "core/audit/_rotation.py",
    "core/audit/_schema.py",
    "core/audit/_sessions.py",
    "core/audit/_statistics.py",
    "core/audit/_usage.py",
    "core/audit/_verify.py",
    "core/audit/_workflow_runs.py",
    "core/audit/_write.py",  # a record's rows and the read its lock carries (ADR-0033)
    "core/db.py",
    # the engine's log (ADR-0039): the chain's events and the log's own rows, whose heads and
    # introductions `log_format.py` reads
    "core/recovery/__init__.py",
    "core/recovery/lane.py",  # the store's own rows; the journal it reads is the verifier's
    "core/recovery/erasures.py",  # two databases' rows, the deployment's own
    "core/recovery/records.py",
    "core/log/__init__.py",
    "core/log/archive_stage.py",  # checked database rows under an exact signed head
    "core/log/archive_checks.py",  # its own sealed row, read only after authentication
    "core/log/archive_session.py",  # encrypted local projection read only after authentication
    "core/log/hosted.py",  # private progress authenticated by archive_store before decoding
    "core/log/export.py",  # the folder's last head and keys, which `log_format.py` reads
    "core/log/heads.py",
    "core/log/integrator.py",
    "core/log/runner.py",  # the integrator's batches: what a turn says, and the lag
    "core/preflight.py",  # typed catalog census, already checked log evidence and local settings
    "core/log/tiles.py",
    "core/log/walked.py",
    "core/migration.py",
    "core/packet.py",
    "core/phi_detect.py",  # scans a version's files for what looks like PHI: texts, by line
    "core/query.py",
    "core/rate_buckets.py",
    "core/reference.py",
    "core/registry.py",
    "core/site_cases.py",
    "core/site_codes.py",
    "core/validation_brief.py",
    "standards/ehr_declarations.py",
    "server/system.py",
    "server/vercel.py",
    "hub/client.py",  # a registry's answers: each archive and record through the parsers above
    "hub/publications.py",  # a registry's own rows and their original chained projections
    "client/_client.py",  # the deployment a runner names: its answers; tokens as AFTER says
    # An evaluation the operator runs, on datasets the operator names.
    "evals/__init__.py",
    "evals/_job_steps.py",  # persisted slice reservations and historical observations
    "evals/_job_evidence.py",  # persisted job progress, report and first-slice evidence
    "evals/behaviour_tests.py",
    "evals/canonical.py",
    "evals/compare.py",
    "evals/confidence.py",
    "evals/corrections.py",
    "evals/coverage.py",
    "evals/feedback.py",
    "evals/figures.py",
    "evals/gate.py",
    "evals/harness.py",
    "evals/leaderboard.py",
    "evals/ledger.py",
    "evals/metrics.py",
    "evals/monitoring.py",
    "evals/operating_point.py",
    "evals/paired.py",
    "evals/pooling.py",
    "evals/probe.py",
    "evals/probe_cases.py",
    "evals/probe_model.py",
    "evals/probe_report.py",
    "evals/probe_tests.py",
    "evals/probe_transforms.py",
    "evals/probe_variants.py",
    "evals/ranking.py",
    "evals/rater_agreement.py",
    "evals/render.py",
    "evals/result.py",
    "evals/share.py",
    "evals/stats.py",
    "evals/validation.py",
    "evals/written.py",
    # The demo's simulated outside parties: they send, and read this deployment's own answers.
    "sandbox/__init__.py",
    "sandbox/bulk_check.py",
    "sandbox/cds_client.py",
    "sandbox/code_systems.py",
    "sandbox/demo.py",
    "sandbox/fhir_records.py",
    "sandbox/fhir_workflow.py",
    "sandbox/pilot_check.py",
    "sandbox/smart_launch.py",
)

# It takes nothing from outside the process: it computes on values already checked, renders
# what the engine holds, or holds constants, errors and wiring.
NO_INPUT: tuple[str, ...] = (
    "providers/upstream.py",  # an upstream key, derived from a decision's ids and a counter
    "__init__.py",
    "errors.py",
    "parallel.py",
    "retrying.py",
    "client/__init__.py",
    "core/__init__.py",
    "core/activation.py",  # typed rehearsal values constructed by the local controller
    "core/activation_controller.py",  # steps over the checked transition and typed receivers
    "core/clock.py",
    "core/failpoints.py",
    "core/https_only.py",
    "core/ids.py",
    "core/policy.py",
    "core/replay_basis.py",  # flags and positions from the checked proposals and policy stops
    "core/replay_capture.py",  # the checked in-memory decision and its final policy inputs
    "core/slo.py",  # puts a day's service levels together from counts the store read
    "core/status.py",
    "core/tenancy.py",
    "core/turns.py",  # whose decision runs next, from its organization's name and the clock
    "hub/__init__.py",
    "hub/badge.py",
    "hub/opening.py",  # a registry session's reads of its own rows, and the rows it lays out
    "hub/paging.py",  # a registry table's rows, a page at a time, handed on as they are read
    "providers/availability.py",  # typed timing evidence, no request or response parsing
    "providers/batch.py",
    "providers/calibration.py",
    "providers/check.py",
    "providers/credentials.py",
    "providers/deadline.py",
    "providers/draws.py",  # schedules prepared calls, response parsing stays in each provider
    "providers/pace.py",
    "providers/repeat.py",
    "providers/signals.py",
    "server/__init__.py",
    "server/api_docs.py",
    "server/fhir_contract.py",  # OpenAPI response schemas
    "server/registry_contract.py",  # OpenAPI response schemas
    "server/store_contract.py",  # store OpenAPI response schemas
    "server/asgi.py",
    "server/capacity.py",
    "server/headers.py",
    "server/landing.py",
    "server/pages.py",
    "server/presets.py",
    "server/readiness.py",
    "server/snippets.py",
    "server/erasures.py",  # a request's path, compared with a fixed list, and the store's state
    "server/wal_retry.py",  # a timer that asks the store to retry its own truncation
    "standards/__init__.py",
    "standards/audit_fhir.py",
    "standards/capability.py",
    "standards/task_fhir.py",
)


def every_module() -> list[str]:
    """Each module on the list, once for each place it is listed."""
    return [*FUZZED, *THROUGH, *AFTER, *OVER_HTTP, *OWN, *NO_INPUT]
