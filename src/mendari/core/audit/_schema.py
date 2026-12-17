# SPDX-License-Identifier: Apache-2.0
"""The audit store's schema and vocabulary: its tables (`_TABLES`) and the mark they carry
(`ENGINE_SCHEMA`, `_migrate`), the kinds of event the chain holds and what each is about, the
chain ids and `settings` rows the store writes, and its limits."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import Literal

from mendari.core.db import Baseline, Initial
from mendari.core.db import Session as _Session
from mendari.core.idempotency import ENGINE_TABLES as IDEMPOTENCY_TABLES
from mendari.core.idempotency import schema as idempotency_schema
from mendari.core.log import REGISTRY, identity
from mendari.core.spec import Outcome
from mendari.errors import MendariError
from mendari.log_format import MAX_TEXT_BYTES, leaf_text

Rating = Literal["up", "down"]

GENESIS = "0" * 64
# The events that create or change a decision's result. Each makes a new version of the
# decision's FHIR Task and gets a Provenance (standards/task_fhir.py, audit_fhir.py); the others
# (feedback, input reads and purges) change neither.
RESULT_EVENTS = ("decision.created", "review.resolved", "outcome.recorded")
_REVIEWABLE = (Outcome.HUMAN_REVIEW.value, Outcome.ABSTAIN.value)
# Arbitrary constant key for the Postgres advisory lock that serialises hash-chain appends.
_CHAIN_LOCK = 0x0E4_A0D17
# A system that reports a downstream outcome, named as an identifier ("ehr", "mendari",
# "urn:oid:1.2.3"), never free text: it is chained for good and exported in FHIR.
# A person acknowledged a notice version (mendari.notices; chained under notice:<v>:<id>).
NOTICE_EVENT = "notice.acknowledged"
SYSTEM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$")
# A served agent's labels for one of its questions, by (agent id, question); None when unknown.
QuestionLabels = Callable[[str, str], Sequence[str] | None]
# Notes (Phase 4b, ADR-0005: commit, don't copy). Free text a person writes about a decision
# is kept in `notes`, apart from the chain, which keeps `note: null` and a `note_ref`:
# the note's id and sha256(prefix || salt || text). The 32-byte salt is only in the note's row,
# so the commitment says nothing about the text, and once the row is erased it is noise.
# Why a person erases a note (chained, so a code): it should not have been written, or was wrong.
# Retention erases with its own reason, "retention".
ERASE_REASONS = ("request", "error")
# Retention deletes this many rows per transaction (and chains their events with them), so a
# backlog never holds the chain lock long and each batch done stays done.
PURGE_BATCH = 500
# The chain id a purge's summary is chained under (`retention.purged`): no decision's.
RETENTION_CHAIN = "retention"
# What the usage ledger counts remote calls for (LP-21g): live decisions, and evaluations.
USAGE_PURPOSES = ("decision", "evaluation")
# The chain id the break-glass ending of sessions is chained under (`sessions.ended`, LP-21l).
SESSIONS_CHAIN = "sessions"
# The `settings` row a database is marked with once a store opens it under PHI mode `hash` or
# `encrypt` (the first such mode): from then on no store under `off` keeps input text in it.
PROTECTED = "phi_protected"
# Key rotation (LP-09). Key events are chained under `KEYS_CHAIN` (`phi.rotated`,
# `input_hash.epoch`), no decision's. Every token names its key (`core/phi.py`). `settings`
# rows: the key the last rotation re-sealed under (`ROTATION_TARGET`); each key a rotation moved
# values off (`RETIRED` + its id), which then seals nothing more here; each PHI key a deployment
# ever held (`KNOWN` + its id), so a value naming another was altered; and each input hash key's
# epoch (`HASH_EPOCH` + its id: since when).
KEYS_CHAIN = "keys"
ROTATION_TARGET = "phi_key_target"
RETIRED = "phi_key_retired:"
KNOWN = "phi_key_known:"
HASH_EPOCH = "hash_epoch:"
ROTATE_BATCH = 200  # values a rotation re-seals per batch (one chained event each)
CHECK_FAILURES_SHOWN = 50
# Rows per insert when chaining several events at once (`_append_many`): a page is at most 500.
_APPEND_BATCH = 500
# The organization in the chain (LP-12g, ADR-0008): every event but the deployment's names the
# organization of the row it is about (`_bound`), whichever mode or command writes it, and
# `verify` checks that name against the row.
# The first administrator (`AuditStore.first_administrator`). A database on which the
# first-administrator setting was honoured is marked (`FIRST_ADMIN`, a `settings` row holding the
# membership it made, never removed): from then on the setting gives nothing here, whatever it
# names. The membership it makes is chained as made by `FIRST_ADMIN_BY`, no person's id.
FIRST_ADMIN = "first_admin"
FIRST_ADMIN_BY = "first-administrator setting"
# What the operator's checks read of the work a schedule or an operator does (`system_runs`,
# outside the chain, as `alert_deliveries` is): each job's last run, when, and how it ended.
# `detail` is a fixed code, never a message or a count of anyone's data; a run that left part of
# its work (`partial`, the monitor's: ADR-0028) says how much of the deployment's own work is
# left (`left:<n>`, organizations not monitored yet).
RUN_JOBS = (
    "retention",
    "checkpoint",
    "monitor",
    "backup",
    "audit.verify",
    "ehr.check",
    "log",
    "archive",
)
RUN_OUTCOMES = ("ok", "partial", "failed")
# The scheduled monitor's day (`monitor_days`, ADR-0028): how many days it keeps, and the
# `settings` row (+ the day) that says the organizations a day left were reported, once.
MONITOR_KEPT_DAYS = 7
MONITOR_REPORTED = "monitor_reported:"
# The log (ADR-0039, `core/log/`): its origin, fixed when it is opened, and the verifier key it was
# first signed with, written with its first head; and when an engine's integrator last ran
# (`log.alive`, once a minute), which `mendari log reopen` refuses beside.
LOG_ORIGIN = "log.origin"
# The engine's mark whose migration opens the log (ADR-0039, point 12): a store made, or brought
# from before it, opens its log under `settings.log_origin`'s name (`_first_rows`).
LOG_OPENED_AT = 5
LOG_ROOT = "log.root"
LOG_ALIVE = "log.alive"
# What a CDS Hooks card's feedback chains (LP-23f, `record_card_feedback`).
CARD_FEEDBACK = "card.feedback"
# Each kind of event by what it is about. On a decision: the kinds the FHIR export reads
# (standards/audit_fhir.py `_EVENTS`), whose organization is the decision's.
DECISION_KINDS = frozenset(
    {
        "decision.created",
        "review.resolved",
        "outcome.recorded",
        "feedback.recorded",
        "input.read",
        "input.purged",
        "input.erased",
        "note.erased",
        # A clinician's feedback on a CDS Hooks card (LP-23f): codes and ids only.
        CARD_FEEDBACK,
        # An action an agent proposed, or a caller asked about, and a held action's release or
        # denial by the decision's reviewer (spec §13.8, ADR-0023): ids, the declared name, the
        # effect, the disposition, a reason code and a hash of the arguments. Never the
        # arguments, nor a name the manifest does not declare.
        "action.proposed",
        "action.resolved",
        # An online action's one start and its receipt (ADR-0037, section 5): ids, who ran it,
        # and an outcome code (`done`, `failed`, `unknown`). No free text, no external reference.
        "action.started",
        "action.effected",
        # A text an agent wrote, held for the person who reviews its decision, and that
        # reviewer's verdict on it (spec §15, ADR-0027): the output's name as the manifest
        # declares it, a commitment to the text (`note_ref`) and the verdict. Never the text.
        "output.held",
        "output.resolved",
    }
)
# A held text's two events, as they are read back (`_texts`); its note is the kept text.
TEXT_HELD = "output.held"
TEXT_RESOLVED = "output.resolved"
# The verdict a review gives a held text (`resolve_review`'s `texts`), and how the chain and
# every answer say it afterwards.
VERDICTS = {"release": "released", "withhold": "withheld"}
# On a row of its own, under `<prefix>:<id>`: the table, its id column, and the row's
# organization column. A hold's is NULL when it is the deployment's, a hold set for every
# organization.
SUBJECT_TABLES: dict[str, tuple[str, str, str]] = {
    "key": ("api_keys", "id", "org"),
    "client": ("oauth_clients", "client_id", "org"),
    "governance": ("governance_approvals", "id", "org"),
    "registry_approval": ("registry_approvals", "id", "org"),  # a pulled agent (LP-18d)
    "hold": ("automation_holds", "id", "org"),
    "eval": ("eval_reports", "id", "org"),
    "org": ("organizations", "id", "id"),  # an organization is its own
    "membership": ("memberships", "id", "org"),
    "invitation": ("invitations", "id", "org"),
    "access": ("access_requests", "id", "org"),
    "store_version": ("store_versions", "id", "org"),  # a version in an agent store (LP-20e)
    "store_key": ("store_keys", "id", "org"),  # an author's key for an agent store (LP-20f)
    "store_dataset": ("store_datasets", "id", "org"),  # an agent store's dataset (LP-20g)
    "store_job": ("store_jobs", "id", "org"),  # an agent store's evaluation job (LP-20g)
    # An agent's connection, set in the console for one organization (ADR-0021).
    "agent_connection": ("agent_connections", "id", "org"),
    # A grading round of written output (ADR-0025, `core/written.py`).
    "written": ("written_rounds", "id", "org"),
}
ADMINISTRATIVE_KINDS: dict[str, str] = {  # kind -> its subject's prefix (`SUBJECT_TABLES`)
    "key.created": "key",
    "key.rotated": "key",
    "key.revoked": "key",
    "client.registered": "client",
    "client.revoked": "client",
    "client.keys_replaced": "client",  # a client's JWK Set replaced (LP-12h)
    "governance.approved": "governance",
    "governance.revoked": "governance",
    "registry_agent.approved": "registry_approval",  # a pulled agent's digest (LP-18d)
    "registry_agent.revoked": "registry_approval",
    "automation.held": "hold",
    "automation.lifted": "hold",
    "eval.recorded": "eval",
    "organization.created": "org",
    "membership.created": "membership",
    "membership.roles_changed": "membership",
    "membership.removed": "membership",
    "membership.bound": "membership",
    "invitation.created": "invitation",
    "invitation.accepted": "invitation",
    "invitation.revoked": "invitation",
    "access.requested": "access",
    "access.handled": "access",
    # An agent store's version (LP-20e, `core/agent_store.py`): its digest, the actor's id and the
    # hash of its row as written; each move of its state. Never a file's content.
    "store_version.created": "store_version",
    "store_version.withdrawn": "store_version",
    # Promotion (LP-20h): a version signed off to be served to its organization, by someone who
    # wrote no version of it, on named evaluation reports; and the promotion it replaced.
    "store_version.promoted": "store_version",
    "store_version.retired": "store_version",
    # An author's public key registered for an organization's store, and revoked (LP-20f).
    "store_key.added": "store_key",
    "store_key.revoked": "store_key",
    # A dataset uploaded to an organization's store (LP-20g): ids, its SHA-256 and how many
    # cases, never a case.
    "store_dataset.created": "store_dataset",
    # An evaluation job (LP-20g): what it runs, on which dataset (its SHA-256), who asked.
    "store_job.created": "store_job",
    # The improvement dataset's proposed behaviour tests, accepted or dismissed for a draft
    # (LP-20i): the dataset, the case (a decision's id) and the digest, never an input.
    "store_dataset.proposal_accepted": "store_dataset",
    "store_dataset.proposal_dismissed": "store_dataset",
    # An agent's connection for one organization (ADR-0021, `core/connections.py`): set or
    # changed (the agent, the endpoint's origin and whether it carries a token), and cleared.
    # Never the token, nor the endpoint's path.
    "agent_connection.set": "agent_connection",
    "agent_connection.cleared": "agent_connection",
    # An origin the deployment's allow-list does not name, allowed for one agent in one
    # organization by an operator of the deployment: the agent, the origin and who.
    "agent_connection.origin_allowed": "agent_connection",
    # A grading round of written output (ADR-0025, `core/written.py`): made from a run (the
    # agent's digest, the rubric and its hash, the run's ledger id, how many items); each
    # assignment, each showing of an item to its grader, each grade as a salted commitment; its
    # closing (how many grades, how many texts erased, the report's hash); and texts erased by
    # retention. Ids, hashes and counts: never a text, a context or a grade.
    "written.round_created": "written",
    "written.assigned": "written",
    "written.item_read": "written",
    "written.graded": "written",
    "written.round_closed": "written",
    "written.erased": "written",
}
# The kinds whose payload commits to something a grading round stores: its ledger and rubric,
# a grade, and a closed round's report (`core/written.py` `check_stored`, which `verify` runs).
_WRITTEN_COMMITTED = frozenset({"written.round_created", "written.graded", "written.round_closed"})
# An agent store version's state after each of its kinds: `verify` checks a version's row against
# its newest (LP-20e).
STORE_STATES: dict[str, str] = {
    "store_version.created": "draft",
    "store_version.withdrawn": "withdrawn",
    "store_version.promoted": "promoted",
    "store_version.retired": "retired",
}
# A version row's columns that never change once written, in the order their hash reads them.
STORE_VERSION_COLUMNS = (
    "id",
    "org",
    "digest",
    "agent_id",
    "version",
    "files",
    "parent_digest",
    "source",
    "copied_from",
    "validation",
    "checks",
    "created_by",
    "created_at",
)
# A person's, across organizations: the organization they acted for is in the payload, no row.
PERSON_KINDS = frozenset({NOTICE_EVENT})
# The deployment's own, no organization's: never bound.
DEPLOYMENT_KINDS = frozenset(
    {
        "deployment.recorded",
        "input_hash.epoch",
        "log.reopened",
        "phi.rotated",
        "retention.purged",
        "sessions.ended",
        "user.recorded",
    }
)

# The engine's schema at its mark, `mendari-engine/5` (`core/db.py`): the first release's, the
# baseline, with its migrations (`_migrate`). Refused at open when made by a pre-release
# Mendari. One chain runs through `audit_events` (`_append_many` reads its head over every
# row), so each event follows a different one: no two rows share a `prev_hash`, the first row's
# GENESIS included. The unique index `audit_events_prev_hash` makes the database itself refuse a
# second event chained after the same head (a fork), whatever a future writer gets wrong. Its
# `writer` (ADR-0028) is the version of the mark the engine that chained the row writes, which
# the database's fence holds to this mark's (`core/db.py`): NULL on rows an older release
# chained, and no part of an event's hash. Last, where a migration adds it.
# What a decision's record says it is from mendari-engine/6 on, and the member a record keeps
# when nothing captured a replay basis for it (a direct store call): canonical JSON, as
# `replay_capture._unavailable("no_basis")` writes it (`tests/test_replay_writer.py`).
RECORD_FORMAT = "mendari.decision-record/2"
NO_BASIS = '{"branch":"unavailable","code":"no_basis","format":"mendari.policy-replay/1"}'
_PRIORITY_ORDER = (
    "CASE priority WHEN 'stat' THEN 0 WHEN 'asap' THEN 1 WHEN 'urgent' THEN 2 ELSE 3 END"
)
# The pending queue's two partial indexes (mendari-engine/6; on /5 an optional layout revision,
# ADR-0040): an organization's page, and an agent's within it, in the queue's order. Each on one
# line, as the catalog of a /5 store that held them keeps it, so that both /5 layouts converge on
# one catalog. `{pending_agent}`: the agent's id, its first 256 characters on Postgres, whose
# B-tree key must fit beside the organization and the id.
_PENDING_QUEUE = (
    "CREATE INDEX IF NOT EXISTS decisions_pending_org ON decisions "
    f"(org, ({_PRIORITY_ORDER}), created_at, id) WHERE review_status = 'pending';\n"
    "CREATE INDEX IF NOT EXISTS decisions_pending_org_agent ON decisions "
    f"(org, {{pending_agent}}, ({_PRIORITY_ORDER}), created_at, id) "
    "WHERE review_status = 'pending';\n"
)
_TABLES = (
    """
CREATE TABLE IF NOT EXISTS decisions (
    id              TEXT PRIMARY KEY,
    created_at      TEXT NOT NULL,
    agent_id         TEXT NOT NULL,
    agent_version    TEXT NOT NULL,
    outcome         TEXT NOT NULL,
    recommendation  TEXT,
    priority        TEXT NOT NULL,
    confidence      {real},
    latency_ms      {real} NOT NULL,
    cost_usd        {real},
    record          TEXT NOT NULL,
    review_status   TEXT NOT NULL,
    final_label     TEXT,
    human_override  INTEGER,
    reviewer        TEXT,
    resolved_at     TEXT,
    org             TEXT NOT NULL,
    refused         INTEGER,
    provider_errors INTEGER,
    observed_label  TEXT,
    workflow_run_id TEXT,
    after_ids       TEXT,
    agent_digest    TEXT,
    held_from       TEXT
);
CREATE INDEX IF NOT EXISTS decisions_queue ON decisions (review_status, priority, created_at);
CREATE INDEX IF NOT EXISTS decisions_agent ON decisions (agent_id, created_at);
CREATE INDEX IF NOT EXISTS decisions_workflow_run
    ON decisions (workflow_run_id) WHERE workflow_run_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS audit_events (
    seq         {serial},
    decision_id TEXT NOT NULL,
    event       TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    prev_hash   TEXT NOT NULL,
    hash        TEXT NOT NULL,
    writer      INTEGER
);
CREATE INDEX IF NOT EXISTS audit_events_decision ON audit_events (decision_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS audit_events_prev_hash ON audit_events (prev_hash);
CREATE INDEX IF NOT EXISTS decisions_created ON decisions (created_at, id);
CREATE TABLE IF NOT EXISTS eval_reports (
    id          TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    agent_id     TEXT NOT NULL,
    dataset     TEXT NOT NULL,
    report      TEXT NOT NULL,
    org         TEXT NOT NULL,
    ledger      TEXT
);
CREATE TABLE IF NOT EXISTS provider_usage (
    day         TEXT NOT NULL,
    provider    TEXT NOT NULL,
    calls       INTEGER NOT NULL,
    PRIMARY KEY (day, provider)
);
CREATE TABLE IF NOT EXISTS feedback (
    id                TEXT PRIMARY KEY,
    decision_id       TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    agent_id           TEXT NOT NULL,
    rating            TEXT NOT NULL,
    reporter          TEXT,
    expected_question TEXT,
    expected_label    TEXT,
    superseded_by     TEXT
);
CREATE INDEX IF NOT EXISTS feedback_agent ON feedback (agent_id, rating, created_at);
CREATE INDEX IF NOT EXISTS feedback_decision ON feedback (decision_id);
CREATE TABLE IF NOT EXISTS decision_inputs (
    decision_id  TEXT PRIMARY KEY,
    created_at   TEXT NOT NULL,
    ciphertext   TEXT NOT NULL,
    details      TEXT
);
CREATE TABLE IF NOT EXISTS governance_approvals (
    id           TEXT PRIMARY KEY,
    org          TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    agent_digest  TEXT NOT NULL,
    risk_level   INTEGER NOT NULL,
    approver     TEXT NOT NULL,
    reference    TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    revoked_at   TEXT,
    revoked_by   TEXT
);
CREATE TABLE IF NOT EXISTS registry_approvals (
    id           TEXT PRIMARY KEY,
    org          TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    agent_digest  TEXT NOT NULL,
    registry     TEXT NOT NULL,
    approver     TEXT NOT NULL,
    reference    TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    revoked_at   TEXT,
    revoked_by   TEXT
);
CREATE TABLE IF NOT EXISTS automation_holds (
    id           TEXT PRIMARY KEY,
    org          TEXT,
    agent_id      TEXT,
    agent_digest  TEXT,
    reason       TEXT NOT NULL,
    set_by       TEXT NOT NULL,
    set_at       TEXT NOT NULL,
    lifted_by    TEXT,
    lifted_at    TEXT
);
CREATE TABLE IF NOT EXISTS deployments (
    id           TEXT PRIMARY KEY,
    environment  TEXT NOT NULL,
    release      TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    agent_version TEXT NOT NULL,
    agent_digest  TEXT NOT NULL,
    providers    TEXT NOT NULL,
    started_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS deployments_agent ON deployments (agent_id, started_at);
CREATE TABLE IF NOT EXISTS api_keys (
    id          TEXT PRIMARY KEY,
    key_sha256  TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    role        TEXT NOT NULL,
    org         TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    revoked_at  TEXT,
    scopes      TEXT,
    expires_at  TEXT,
    revoked_by  TEXT,
    replaced_by TEXT,
    preset      TEXT
);
CREATE TABLE IF NOT EXISTS capability_versions (
    environment  TEXT NOT NULL,
    version      TEXT NOT NULL,
    since        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS capability_versions_since ON capability_versions (environment, since);
CREATE TABLE IF NOT EXISTS smart_sessions (
    key_sha256  TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    expires_at  INTEGER NOT NULL,
    data        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS smart_sessions_expiry ON smart_sessions (expires_at);
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    org         TEXT NOT NULL,
    role        TEXT NOT NULL,
    scopes      TEXT NOT NULL,
    jwks        TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    revoked_at  TEXT,
    revoked_by  TEXT,
    keys_version      INTEGER,
    keys_replaced_at  TEXT
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_sha256  TEXT PRIMARY KEY,
    client_id     TEXT NOT NULL,
    scope         TEXT NOT NULL,
    expires_at    INTEGER NOT NULL,
    keys_version  INTEGER
);
CREATE INDEX IF NOT EXISTS oauth_tokens_expiry ON oauth_tokens (expires_at);
CREATE TABLE IF NOT EXISTS rate_limits (
    bucket      TEXT PRIMARY KEY,
    tat         BIGINT NOT NULL,
    expires_at  BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS rate_limits_expiry ON rate_limits (expires_at);
CREATE TABLE IF NOT EXISTS org_usage (
    day         TEXT NOT NULL,
    org         TEXT NOT NULL,
    metric      TEXT NOT NULL,
    count       INTEGER NOT NULL,
    PRIMARY KEY (day, org, metric)
);
CREATE TABLE IF NOT EXISTS principal_usage (
    day         TEXT NOT NULL,
    principal   TEXT NOT NULL,
    count       INTEGER NOT NULL,
    PRIMARY KEY (day, principal)
);
CREATE TABLE IF NOT EXISTS usage_ledger (
    day            TEXT NOT NULL,
    org            TEXT NOT NULL,
    provider_type  TEXT NOT NULL,
    purpose        TEXT NOT NULL,
    calls          INTEGER NOT NULL,
    priced_calls   INTEGER NOT NULL,
    input_tokens   BIGINT NOT NULL,
    output_tokens  BIGINT NOT NULL,
    cost_usd       {real} NOT NULL,
    PRIMARY KEY (day, org, provider_type, purpose)
);
CREATE TABLE IF NOT EXISTS notes (
    id          TEXT PRIMARY KEY,
    decision_id TEXT NOT NULL,
    event       TEXT NOT NULL,
    org         TEXT,
    created_at  TEXT NOT NULL,
    sealed      TEXT,
    erased_at   TEXT,
    erased_by   TEXT
);
CREATE INDEX IF NOT EXISTS notes_decision ON notes (decision_id);
CREATE TABLE IF NOT EXISTS users (
    id               TEXT PRIMARY KEY,
    issuer           TEXT NOT NULL,
    subject          TEXT NOT NULL,
    email            TEXT,
    name             TEXT,
    created_at       TEXT NOT NULL,
    last_sign_in_at  TEXT,
    UNIQUE (issuer, subject)
);
CREATE TABLE IF NOT EXISTS organizations (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memberships (
    id             TEXT PRIMARY KEY,
    org            TEXT NOT NULL,
    user_id        TEXT,
    pending_email  TEXT,
    roles          TEXT NOT NULL,
    created_by     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    removed_at     TEXT,
    removed_by     TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS memberships_member ON memberships (org, user_id)
    WHERE removed_at IS NULL AND user_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS memberships_pending ON memberships (org, pending_email)
    WHERE removed_at IS NULL AND user_id IS NULL;
CREATE TABLE IF NOT EXISTS invitations (
    id            TEXT PRIMARY KEY,
    token_sha256  TEXT NOT NULL UNIQUE,
    org           TEXT NOT NULL,
    email         TEXT NOT NULL,
    roles         TEXT NOT NULL,
    created_by    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    accepted_at   TEXT,
    accepted_by   TEXT,
    revoked_at    TEXT,
    revoked_by    TEXT
);
CREATE TABLE IF NOT EXISTS access_requests (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    org         TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    handled_at  TEXT,
    handled_by  TEXT,
    outcome     TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS access_requests_open ON access_requests (user_id, org)
    WHERE handled_at IS NULL;
CREATE TABLE IF NOT EXISTS settings (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_deliveries (
    id               TEXT PRIMARY KEY,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    event            TEXT NOT NULL,
    org              TEXT,
    body             TEXT NOT NULL,
    status           TEXT NOT NULL,
    attempts         INTEGER NOT NULL,
    next_attempt_at  TEXT,
    last_status      INTEGER,
    last_error       TEXT
);
CREATE INDEX IF NOT EXISTS alert_deliveries_due ON alert_deliveries (status, next_attempt_at);
CREATE TABLE IF NOT EXISTS audit_checkpoints (
    seq         BIGINT PRIMARY KEY,
    hash        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoint_statements (
    day         TEXT PRIMARY KEY,
    seq         BIGINT NOT NULL,
    statement   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS system_runs (
    job      TEXT PRIMARY KEY,
    ran_at   TEXT NOT NULL,
    outcome  TEXT NOT NULL,
    detail   TEXT
);
CREATE TABLE IF NOT EXISTS store_files (
    sha256  TEXT PRIMARY KEY,
    size    INTEGER NOT NULL,
    data    {blob} NOT NULL
);
CREATE TABLE IF NOT EXISTS store_versions (
    id             TEXT PRIMARY KEY,
    org            TEXT NOT NULL,
    digest         TEXT NOT NULL,
    agent_id        TEXT NOT NULL,
    version        TEXT NOT NULL,
    files          TEXT NOT NULL,
    parent_digest  TEXT,
    source         TEXT NOT NULL,
    copied_from    TEXT,
    validation     TEXT NOT NULL,
    checks         TEXT,
    created_by     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    state          TEXT NOT NULL,
    state_at       TEXT NOT NULL,
    pulled         TEXT,
    UNIQUE (org, digest)
);
CREATE INDEX IF NOT EXISTS store_versions_agent ON store_versions (org, agent_id, created_at);
CREATE TABLE IF NOT EXISTS store_pins (
    org        TEXT NOT NULL,
    registry   TEXT NOT NULL,
    name       TEXT NOT NULL,
    value      TEXT NOT NULL,
    pinned_by  TEXT NOT NULL,
    pinned_at  TEXT NOT NULL,
    PRIMARY KEY (org, registry, name)
);
CREATE TABLE IF NOT EXISTS agent_connections (
    id            TEXT PRIMARY KEY,
    org           TEXT NOT NULL,
    agent_id       TEXT NOT NULL,
    endpoint      TEXT,
    token         TEXT,
    token_set_by  TEXT,
    token_set_at  TEXT,
    changed_by    TEXT NOT NULL,
    changed_at    TEXT NOT NULL,
    allowed_origin TEXT,
    allowed_by    TEXT,
    allowed_at    TEXT,
    UNIQUE (org, agent_id)
);
CREATE TABLE IF NOT EXISTS store_usage (
    org      TEXT NOT NULL,
    day      TEXT NOT NULL,
    uploads  INTEGER NOT NULL,
    bytes    INTEGER NOT NULL,
    jobs     INTEGER NOT NULL DEFAULT 0,
    datasets INTEGER,
    PRIMARY KEY (org, day)
);
CREATE TABLE IF NOT EXISTS store_keys (
    id          TEXT PRIMARY KEY,
    org         TEXT NOT NULL,
    key_id      TEXT NOT NULL,
    public_pem  TEXT NOT NULL,
    added_by    TEXT NOT NULL,
    added_at    TEXT NOT NULL,
    revoked_at  TEXT,
    UNIQUE (org, key_id)
);
CREATE TABLE IF NOT EXISTS store_uploads (
    id          TEXT PRIMARY KEY,
    org         TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    size        INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS store_datasets (
    id          TEXT PRIMARY KEY,
    org         TEXT NOT NULL,
    name        TEXT NOT NULL,
    agent_id     TEXT NOT NULL,
    digest      TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    cases       INTEGER NOT NULL,
    data        TEXT NOT NULL,
    sealed      INTEGER NOT NULL,
    report      TEXT NOT NULL,
    size        INTEGER,
    kind        TEXT NOT NULL DEFAULT 'upload',
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    state       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS store_datasets_org ON store_datasets (org, created_at);
CREATE TABLE IF NOT EXISTS store_jobs (
    id              TEXT PRIMARY KEY,
    org             TEXT NOT NULL,
    target          TEXT NOT NULL,
    dataset         TEXT NOT NULL,
    dataset_sha256  TEXT NOT NULL,
    dataset_cases   INTEGER NOT NULL,
    config          TEXT NOT NULL,
    state           TEXT NOT NULL,
    done            INTEGER NOT NULL,
    total           INTEGER NOT NULL,
    lines           TEXT NOT NULL,
    latencies       TEXT,
    header          TEXT,
    claim           TEXT,
    claimed_until   TEXT,
    report_id       TEXT,
    error           TEXT,
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    finished_at     TEXT
);
CREATE INDEX IF NOT EXISTS store_jobs_org ON store_jobs (org, created_at);
CREATE TABLE IF NOT EXISTS store_promotions (
    id          TEXT PRIMARY KEY,
    org         TEXT NOT NULL,
    agent_id     TEXT NOT NULL,
    digest      TEXT NOT NULL,
    version     TEXT NOT NULL,
    version_id  TEXT NOT NULL,
    authors     TEXT NOT NULL,
    approver    TEXT NOT NULL,
    reports     TEXT NOT NULL,
    reference   TEXT NOT NULL,
    note        TEXT,
    automate    INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    retired_at  TEXT,
    retired_by  TEXT
);
CREATE INDEX IF NOT EXISTS store_promotions_org ON store_promotions (org, agent_id, retired_at);
CREATE TABLE IF NOT EXISTS store_proposals (
    id          TEXT PRIMARY KEY,
    org         TEXT NOT NULL,
    digest      TEXT NOT NULL,
    dataset_id  TEXT NOT NULL,
    case_id     TEXT NOT NULL,
    state       TEXT NOT NULL,
    decided_by  TEXT NOT NULL,
    decided_at  TEXT NOT NULL,
    UNIQUE (org, digest, dataset_id, case_id)
);
CREATE TABLE IF NOT EXISTS store_upload_parts (
    upload_id  TEXT NOT NULL,
    n          INTEGER NOT NULL,
    data       {blob} NOT NULL,
    PRIMARY KEY (upload_id, n)
);
CREATE INDEX IF NOT EXISTS governance_approvals_lookup
    ON governance_approvals (org, agent_id, agent_digest, revoked_at);
CREATE INDEX IF NOT EXISTS registry_approvals_lookup
    ON registry_approvals (org, agent_id, agent_digest, revoked_at);
CREATE INDEX IF NOT EXISTS automation_holds_active
    ON automation_holds (lifted_at, org, agent_id);
CREATE INDEX IF NOT EXISTS audit_events_event_seq
    ON audit_events (event, seq);
CREATE INDEX IF NOT EXISTS oauth_tokens_client
    ON oauth_tokens (client_id);
CREATE INDEX IF NOT EXISTS memberships_user_active
    ON memberships (user_id) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS memberships_pending_email
    ON memberships (pending_email) WHERE removed_at IS NULL AND user_id IS NULL;
CREATE INDEX IF NOT EXISTS decision_inputs_created
    ON decision_inputs (created_at, decision_id);
CREATE INDEX IF NOT EXISTS notes_created_sealed
    ON notes (created_at, id) WHERE sealed IS NOT NULL;
CREATE INDEX IF NOT EXISTS alert_deliveries_created
    ON alert_deliveries (created_at DESC);
CREATE TABLE IF NOT EXISTS written_rounds (
    id             TEXT PRIMARY KEY,
    org            TEXT NOT NULL,
    agent_id        TEXT NOT NULL,
    agent_digest    TEXT NOT NULL,
    rubric         TEXT NOT NULL,
    rubric_sha256  TEXT NOT NULL,
    header         TEXT NOT NULL,
    ledger         TEXT NOT NULL,
    state          TEXT NOT NULL,
    created_by     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    closed_at      TEXT,
    report         TEXT
);
CREATE TABLE IF NOT EXISTS written_items (
    id          TEXT PRIMARY KEY,
    round_id    TEXT NOT NULL,
    org         TEXT NOT NULL,
    item        TEXT NOT NULL,
    body        TEXT,
    sealed      INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    erased_at   TEXT,
    UNIQUE (round_id, item)
);
CREATE INDEX IF NOT EXISTS written_items_round ON written_items (round_id, id);
CREATE TABLE IF NOT EXISTS written_assignments (
    id             TEXT PRIMARY KEY,
    org            TEXT NOT NULL,
    round_id       TEXT NOT NULL,
    item_id        TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    membership_id  TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    ended_at       TEXT,
    grades         TEXT,
    graded_at      TEXT
);
CREATE INDEX IF NOT EXISTS written_assignments_user
    ON written_assignments (user_id, org, created_at);
CREATE INDEX IF NOT EXISTS written_assignments_round
    ON written_assignments (round_id, item_id);
CREATE TABLE IF NOT EXISTS log_leaves (
    leaf          BIGINT PRIMARY KEY,
    seq           BIGINT UNIQUE,
    org           TEXT,
    org_prev      BIGINT,
    org_n         BIGINT,
    nonce         {blob},
    introduction  TEXT
);
CREATE INDEX IF NOT EXISTS log_leaves_org ON log_leaves (org, leaf);
CREATE INDEX IF NOT EXISTS log_leaves_org_n ON log_leaves (org, org_n);
CREATE TABLE IF NOT EXISTS log_tiles (
    level   INTEGER NOT NULL,
    idx     BIGINT NOT NULL,
    width   INTEGER NOT NULL,
    hashes  {blob} NOT NULL,
    PRIMARY KEY (level, idx)
);
CREATE TABLE IF NOT EXISTS log_heads (
    size  BIGINT NOT NULL,
    time  BIGINT NOT NULL,
    root  {blob} NOT NULL,
    note  TEXT NOT NULL,
    PRIMARY KEY (size, time)
);
CREATE TABLE IF NOT EXISTS log_walked (
    one   INTEGER PRIMARY KEY CHECK (one = 1),
    walk  {blob} NOT NULL,
    mac   {blob} NOT NULL
);
CREATE TABLE IF NOT EXISTS monitor_days (
    day         TEXT NOT NULL,
    org         TEXT NOT NULL,
    claimed_at  TEXT,
    claimed_by  TEXT,
    done_at     TEXT,
    PRIMARY KEY (day, org)
);
"""
    + _PENDING_QUEUE
    + idempotency_schema(*IDEMPOTENCY_TABLES)
)
# Some columns, by table. `decisions`: `org`, the organization it was made for; `refused`, 1
# when the input was refused before any provider ran (a FHIR Task `failed`, `task_fhir`);
# `provider_errors`, how many of its questions have a provider error recorded (`errors`: a
# provider failed, or a composite's member did, so the answer is missing or incomplete; or a
# question they feed), for monitoring's provider error share (LP-21d), outside the chain;
# `observed_label`, what a downstream system saw happen (`record_outcome`), apart from a
# reviewer's `final_label`; `workflow_run_id`, the id of the workflow run's first decision when
# this decision joined one (ADR-0030, NULL on the first decision or a decision on its own);
# `after_ids`, a JSON list of the decision ids named in `after` (NULL when unlinked);
# `agent_digest`, the agent's digest as decided (written for every new decision from 0.3.0 on,
# NULL on rows migrated from an older release); `held_from`, what the outcome would have been
# without shadow mode's hold (NULL on a live decision). `eval_reports.ledger`: the run's
# mendari.ledger/1 (LP-10).
# `api_keys`: NULL `scopes` is a key with its role's permissions (ADR-0004); `replaced_by` is a
# rotated key's replacement (LP-09), `preset` the integration path it was made for (LP-12i).
# `oauth_clients.keys_version` (NULL is 0) is bumped each time the client's key set is replaced
# (LP-12h), and a token carries the version its assertion was checked against.
# `decision_inputs.details`: what a record leaves out beside its kept input, sealed (each
# answer's evidence; NULL: none). `store_usage.datasets`: the datasets an organization's store
# added that day (NULL: none yet).

# The `store_` tables (LP-20e, ADR-0016, `core/agent_store.py`) hold each organization's agent
# store: `store_files` each file once by its SHA-256, whichever versions hold it;
# `store_versions` a version's row, written once (`STORE_VERSION_COLUMNS`) but its `state`, each
# write one chained event; and `store_usage` an organization's uploads and bytes a day, outside
# the chain, as `rate_limits` is. LP-20f adds `store_keys` (authors' public keys, by
# organization, chained `store_key.*`) and `store_uploads` with `store_upload_parts` (an
# archive sent in parts, kept until it is joined or a day old, outside the chain). Empty unless
# the store is on. A version pulled from
# a registry in the console (`source` `hub`) keeps where it came from in `pulled` (the registry,
# the namespace, the signing key, the archive's SHA-256 and what was checked), hashed into its
# `store_version.created` event with the rest of its row; `store_pins` keeps the registry keys an
# organization pinned on first use (per registry: a namespace's key ids, the registry's own key
# id), outside the chain, as the command line keeps them in a file (`hub/client.py`).

# `agent_connections` (ADR-0021, `core/connections.py`): the service that answers for an agent
# in one organization, set in the console: one row per organization and agent, kept when the
# connection is cleared (`endpoint` NULL then), since its events name it. `token` is the bearer
# token sealed under the PHI key (`core/phi.py`, kind `connection`), bound to the row's id, its
# organization and its agent; never in an event, an answer or a log line. `allowed_origin`,
# with who and when, is the origin an operator of the deployment allowed for this agent in this
# organization where the deployment's allow-list does not name it (chained
# `agent_connection.origin_allowed`); NULL otherwise, and once the connection is cleared.

# The `written_` tables (ADR-0025, `core/written.py`) hold grading rounds of written output:
# `written_rounds` a round made from a run (`header`: the rubric's text as a grader reads it,
# clear, the manifest's own words; `ledger`: the run's `mendari.written-ledger/1`, hashes and
# the judge's grades, no text; `report`: the `mendari.written/1` report once closed);
# `written_items` each sampled text with its context, in `body`, which follows notes (sealed
# under the PHI key in `encrypt`, kind `written`, bound to the row's id; plain under `off`,
# never in a protected database; refused under `hash`) and is NULL once the round closes or
# retention erased it; `written_assignments` who grades which item, and their grades (`grades`:
# level names with a salt, whose commitment the chain holds).

# `monitor_days` (ADR-0028, `server/scheduled_routes.py`): the scheduled monitor's day, an
# organization a row, outside the chain. A run lists the day's organizations (a row each, none
# claimed), then claims one before it monitors it (`claimed_at`, `claimed_by`: the run, a random
# id), so two runs never take the same one, and marks it done once it is (`done_at`). A claim
# never done (a run that crashed or ran out of time mid-organization) is taken again once it is
# older than a run's time. A day with no row left undone is finished: a further run does
# nothing. Days older than a week are deleted by the first run of a day.

# `idempotency_keys` and `idempotency_parts` (ADR-0037, section 2, `core/idempotency.py`): a
# request's idempotency key, by its scope and keyed hash, with its fingerprint, state, generation,
# lease and the ids its effects take, outside the chain; a part a row for a request with several
# effects. No answer is stored. Expired rows are purged by the retention job, in batches.

# The `log_` tables (ADR-0039, docs/spec/log.md, `core/log/`): the signed log over the chain,
# outside its lock, written by the integrator alone once the log is opened (`_first_rows`).
# `log_leaves` is a leaf a row, what its entry holds that its event does not: leaf 0 the bridge
# (`seq` the chain's last event when the log was opened, 0 for none); an event's leaf its `seq`, its
# stream (`org`, empty for the deployment's own), the leaf before it there (`org_prev`, 0 for none),
# its place there (`org_n`, from 0: its record in the organization's bundles, an index for serving
# them that nothing checked rests on) and its `nonce`; a key's leaf its `introduction`, the signed
# note, and no `seq`. `log_tiles` is
# the tree, 256 hashes wide and 8 levels high a tile: a full one never changes, and a partial one
# is one row, replaced by the write that widens it. `log_heads` is each signed head, with the note
# as it is served. `log_walked` is one row: what an integrator checked of the log, at a size,
# under a MAC of a key derived from the log's key (`core/log/walked.py`), so that a process that
# starts walks the log from there and not from its leaf 0.

# How the engine's schema is marked and recognised at every open (`core/db.py`).
ENGINE_SCHEMA = Baseline(
    initial_reads=identity.opening_reads(REGISTRY),
    name="mendari-engine",
    version=6,
    anchor="audit_events",
    table="settings",
    key="name",
    missing="not a Mendari database (no audit chain in it): give the server's --db",
)
# API keys (ADR-0004): machines are viewer or service; a key lives 90 days unless asked
# otherwise, 365 at most.
MACHINE_ROLES = ("viewer", "service")
KEY_DAYS = 90
KEY_MAX_DAYS = 365
# A rotated key keeps working this many hours (24 unless asked, a week at most), then expires.
KEY_OVERLAP_HOURS = 24
KEY_MAX_OVERLAP_HOURS = 168
# A subject's history is its newest events, this many at most (a key's chain holds 2 or 3).
HISTORY_LIMIT = 200
# Expired session-table rows one put deletes (smart_put).
SESSION_PURGE_BATCH = 100
# Session-table kinds sealed under the secret that names the row (core/session_seal.py,
# ADR-0006): an EHR launch's session (its cookie) and its pending launch (its binding cookie,
# never its `state`, which travels in URLs, so `pending` must be given its secret).
# A person's session in memberships mode (`member`, server/auth.py) is sealed too: its organization
# and membership are what it may act for.
SEALED_KINDS = frozenset({"session", "pending", "member"})
# The session-table kinds the break-glass ends (`end_sessions`), by group: people's sessions
# (claims mode's `user`, memberships mode's `member`) with the sign-ins under way
# (`oidc-pending`), and EHR launches' sessions (`session`) with the launches under way
# (`pending`). Never a claim (`jti`, `cds-jti`): ending one would let the assertion or the CDS
# client's token it refused be replayed.
SESSION_GROUPS: dict[str, tuple[str, ...]] = {
    "people": ("member", "oidc-pending", "user"),
    "launches": ("pending", "session"),
}
BREAK_GLASS_REASON = 200  # characters, as a hold's


def _migrate(db: _Session, found: int) -> None:
    """Bring the schema of an earlier release (marked `found`) up to this one's, in the schema
    lock, in the transaction that read the mark (`core/db.py`): the tables it alters, before
    the schema's new tables and indexes are made and the fence and the mark are set. Only an
    open told to migrate runs it (ADR-0028).

    1 to 2: the chain's `writer` (the fence's column). `monitor_days` is new: the schema makes
    it.
    2 to 3: a decision's workflow run (ADR-0030): `workflow_run_id`, `after_ids`,
    `agent_digest` and `held_from` on `decisions`. `decisions_workflow_run` is new: the schema
    makes it.
    3 to 4: idempotency keys (ADR-0037): `idempotency_keys` and `idempotency_parts` are new, and
    the schema makes them; nothing is altered. The raise fences every release before it.
    4 to 5: the log (ADR-0039): `log_leaves`, `log_tiles`, `log_heads` and `log_walked` are new,
    and the schema makes them; nothing is altered. `_first_rows` opens the log on the chain as it
    then is. A chain that names an organization no leaf can hold is refused first
    (`_refuse_unleafable`).
    5 to 6: a decision's record keeps its replay member (record /2, notes/plans/e6-engine-6.md);
    the pending queue's two indexes are new, and the schema makes those a store lacks (a /5 store
    at layout revision 1 holds both). Nothing is altered: no row, event or hash changes, and the
    `layout` row goes with the raise (`core/db.py`)."""
    if found < 2:
        db.all("ALTER TABLE audit_events ADD COLUMN writer INTEGER")
    if found < 3:
        if db.kind == "postgres":
            db.all(
                "ALTER TABLE decisions "
                "ADD COLUMN workflow_run_id TEXT, "
                "ADD COLUMN after_ids TEXT, "
                "ADD COLUMN agent_digest TEXT, "
                "ADD COLUMN held_from TEXT"
            )
        else:
            db.all("ALTER TABLE decisions ADD COLUMN workflow_run_id TEXT")
            db.all("ALTER TABLE decisions ADD COLUMN after_ids TEXT")
            db.all("ALTER TABLE decisions ADD COLUMN agent_digest TEXT")
            db.all("ALTER TABLE decisions ADD COLUMN held_from TEXT")
    if found < 5:
        _refuse_unleafable(db)


# The events that may name an organization no leaf of the log can hold (spec section 5.1: past
# `MAX_TEXT_BYTES` bytes of UTF-8, or holding U+0000, or no UTF-8 at all), by `seq`, each with its
# payload, which `_refuse_unleafable` reads and decides on. A payload is canonical JSON written
# ASCII-only (`core/canonical.py`), so each character of a text takes at least as many units (a
# character, or `\` and the one after it) as its UTF-8 bytes (`\u00e9`, six units, for two bytes):
# an `org` past the bound is a string of 256 units or more. U+0000 is written `\u0000` and a
# surrogate `\ud800` to `\udfff`, so a payload holding either text anywhere is read too (an emoji,
# a surrogate pair, is read and passes). On Postgres a pattern finds them, not a parse: its JSON
# refuses a text holding `\u0000`, and it repeats a group 255 times at most (so 128, twice). On
# SQLite, whose JSON takes it, the top-level `org`'s bytes, and a pattern for the rest.
_UNLEAFABLE = {
    "sqlite": (
        "SELECT seq, payload FROM audit_events WHERE (json_valid(payload) "
        "AND json_type(payload, '$.org') = 'text' "
        f"AND length(CAST(json_extract(payload, '$.org') AS BLOB)) > {MAX_TEXT_BYTES}) "
        "OR payload GLOB '*\\u0000*' OR payload GLOB '*\\ud[89a-f]*' ORDER BY seq"
    ),
    "postgres": (
        "SELECT seq, payload FROM audit_events "
        'WHERE payload ~ \'"org":"(?:(?:[^"\\\\]|\\\\.){128}){2}\' '
        "OR payload ~ '\\\\u(0000|d[89a-f])' ORDER BY seq"
    ),
}


def _refuse_unleafable(db: _Session) -> None:
    """Refuses (`MendariError`) a chain that names an organization no leaf of the log can hold
    (`log_format.leaf_text`): claims mode took any id before the log. The events chained before
    the log opens never become leaves (the bridge names the last of them), but every event this
    release chains about such an organization later would be refused (`_chain._chainable`): a
    review's resolution, feedback, a retention purge, a key's revocation, which the chain could
    then never record. The operator is told how many there are and how long the first one is,
    never what it is: an organization's id is no one else's to read."""
    lengths = []
    for row in db.all(_UNLEAFABLE[db.kind]):
        try:
            org = json.loads(row["payload"]).get("org")
        except (ValueError, AttributeError, RecursionError):  # never a leaf: `log.untrusted`
            continue
        if isinstance(org, str) and not leaf_text(org):
            lengths.append(len(org.encode("utf-8", "surrogatepass")))
    if not lengths:
        return
    raise MendariError(
        f"This database's audit chain holds {len(lengths)} events whose organization's id no leaf "
        f"of the signed log can hold: longer than {MAX_TEXT_BYTES} bytes of UTF-8, or holding "
        f"U+0000 or a lone surrogate (the first is {lengths[0]} bytes). Every event this release "
        "would chain about one of those organizations later (a review, a retention purge, a key's "
        "revocation) would be refused, so nothing was migrated. Keep running the release you "
        "have, and see docs/operations/upgrades.md (an organization's id the log cannot hold)."
    )


def check_engine_opening(db: _Session) -> None:
    """Check the existing chain and the proposed log name on a read-only snapshot."""
    _refuse_unleafable(db)
    identity.engine_opening(db)


def _first_rows(db: _Session, found: int | None, initial: Initial | None) -> list[str]:
    """What opens the log (ADR-0039, point 12) in the transaction that makes the schema or brings it
    from before `mendari-engine/5`, the chain's lock held: its origin, fixed for its life, and its
    bridge, leaf 0, which names the chain's last event (0: an empty chain). An older release chains
    nothing after it: the fence is raised in the same transaction."""
    if found is not None and found >= LOG_OPENED_AT:
        return []
    origin = identity.engine_opening(db, initial).replace("'", "''")
    return [
        f" INSERT INTO settings (name, value) VALUES ('{LOG_ORIGIN}', '{origin}');",
        " INSERT INTO log_leaves (leaf, seq) SELECT 0, COALESCE(MAX(seq), 0) FROM audit_events;",
    ]
