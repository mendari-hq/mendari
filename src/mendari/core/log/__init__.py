# SPDX-License-Identifier: Apache-2.0
"""The engine and registry logs over their chains (ADR-0039, docs/spec/log.md): the leaves and the
tiles (`tiles.py`), the keys and the heads (`heads.py`), and what makes them from committed events,
outside the chain's lock (`integrator.py`). Its format, and every check of it, is
`mendari.log_format`'s. The two stores can share a database. Their tables, advisory locks,
origins, trust entries and signed heads are independent."""

from __future__ import annotations

from dataclasses import dataclass

from mendari.log_format import ENGINE_LOG, REGISTRY_LOG


@dataclass(frozen=True)
class Layout:
    """SQL identifiers from the two shipped schemas. None is supplied by a caller or a row."""

    kind: str
    events: str
    subject: str
    settings: str
    key: str
    leaves: str
    tiles: str
    heads: str
    walked: str

    @property
    def joined(self) -> str:
        """A leaf and its event. Both chains use the same internal name for the subject."""
        return (
            "SELECT l.leaf, l.seq, l.org, l.org_prev, l.org_n, l.nonce, l.introduction, "
            f"e.{self.subject} AS decision_id, e.event, e.payload, "
            "e.created_at, e.prev_hash, e.hash "
            f"FROM {self.leaves} l LEFT JOIN {self.events} e ON e.seq = l.seq "
        )

    @property
    def newest(self) -> str:
        return (
            f"SELECT size, time, root, note FROM {self.heads} ORDER BY size DESC, time DESC LIMIT 1"
        )


ENGINE = Layout(
    ENGINE_LOG,
    "audit_events",
    "decision_id",
    "settings",
    "name",
    "log_leaves",
    "log_tiles",
    "log_heads",
    "log_walked",
)
REGISTRY = Layout(
    REGISTRY_LOG,
    "hub_events",
    "subject",
    "hub_meta",
    "key",
    "hub_log_leaves",
    "hub_log_tiles",
    "hub_log_heads",
    "hub_log_walked",
)
