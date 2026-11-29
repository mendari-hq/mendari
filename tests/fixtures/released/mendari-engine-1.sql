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
    observed_label  TEXT
);
CREATE INDEX IF NOT EXISTS decisions_queue ON decisions (review_status, priority, created_at);
CREATE INDEX IF NOT EXISTS decisions_agent ON decisions (agent_id, created_at);
CREATE TABLE IF NOT EXISTS audit_events (
    seq         {serial},
    decision_id TEXT NOT NULL,
    event       TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    prev_hash   TEXT NOT NULL,
    hash        TEXT NOT NULL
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
    ON written_assignments (round_id, item_id)
