# SPDX-License-Identifier: Apache-2.0
"""The candidate's two inert queue indexes. Construct them only in disposable fixtures."""

from __future__ import annotations

from tests.support.released import execute

PRIORITY = "CASE priority WHEN 'stat' THEN 0 WHEN 'asap' THEN 1 WHEN 'urgent' THEN 2 ELSE 3 END"
OWNER = "decisions_pending_org"
AGENT = "decisions_pending_org_agent"
INDEXES = (
    f"CREATE INDEX {OWNER} ON decisions (org, ({PRIORITY}), created_at, id) "
    "WHERE review_status = 'pending'",
    f"CREATE INDEX {AGENT} ON decisions (org, agent_id, ({PRIORITY}), created_at, id) "
    "WHERE review_status = 'pending'",
)
MARKER = "INSERT INTO settings (name, value) VALUES ('layout', '1')"


def prepare(target: str) -> None:
    """No writable open or ordinary migration may create these objects."""
    execute(target, "BEGIN", *INDEXES, MARKER, "COMMIT")
