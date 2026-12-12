# SPDX-License-Identifier: Apache-2.0
"""Check pending archives on a reader before namespace approval (ADR-0038/0039).

Archives are immutable and content-addressed. A publish can only insert a missing
hash, never replace its bytes. Under the registry lock check the exact candidate
rows and keys before signing. A concurrent publication not checked by this attempt
requires a new read. A concurrent deletion removes that candidate from the list.
The chain and public statements are still checked and built in the writer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mendari.core.db import Backend
from mendari.core.registry import precedence
from mendari.errors import StoreBusy
from mendari.hub.opening import Found, Opening

_KEYS = "SELECT key_id, public_pem FROM hub_keys WHERE namespace = ? ORDER BY key_id"
_PENDING = (
    "SELECT v.name, v.version, v.archive_sha256, ar.archive_sha256 AS present "
    "FROM hub_versions v LEFT JOIN hub_deletions d ON d.namespace = v.namespace "
    "AND d.name = v.name AND d.version = v.version "
    "LEFT JOIN hub_acceptances a ON a.namespace = v.namespace AND a.name = v.name "
    "AND a.version = v.version LEFT JOIN hub_archives ar ON ar.archive_sha256 = v.archive_sha256 "
    "WHERE v.namespace = ? AND d.version IS NULL AND a.version IS NULL"
)
Row = dict[str, Any]
Subject = tuple[str, str]


def _subject(row: Row) -> Subject:
    return row["name"], row["version"]


@dataclass
class Candidates:
    keys: list[Row]
    checks: dict[Subject, tuple[Row, Row, bool]]

    def ready(self, found: Found) -> list[Row]:
        """Only a version checked against these keys can be countersigned."""
        if self.keys != found.rows("keys"):
            raise StoreBusy("row", "the namespace's keys changed as it was reviewed")
        current = {_subject(row): row for row in found.rows("versions")}
        accepted = []
        for candidate in found.rows("waiting"):
            subject = _subject(candidate)
            before = self.checks.get(subject)
            if before is None or before[0] != candidate or before[1] != current.get(subject):
                raise StoreBusy("row", "the pending versions changed as they were reviewed")
            if before[2]:
                accepted.append(current[subject])
        return sorted(accepted, key=lambda row: (row["name"], precedence(row["version"])))


def prepare(backend: Backend, opening: Opening, namespace: str) -> Candidates:
    """Read one archive at a time, retaining only the identity and verdict."""
    from mendari.hub.registry import _not_genuine

    opening.read("waiting", _PENDING, (namespace,))
    opening.read("keys", _KEYS, (namespace,))
    with backend.snapshot() as db:
        keys = db.all(_KEYS, (namespace,))
        checked = Candidates(keys, {})
        for candidate in db.all(_PENDING, (namespace,)):
            subject = _subject(candidate)
            row = db.one(
                "SELECT * FROM hub_versions WHERE namespace = ? AND name = ? AND version = ?",
                (namespace, *subject),
            )
            assert row is not None
            held = db.one(
                "SELECT data FROM hub_archives WHERE archive_sha256 = ?",
                (candidate["archive_sha256"],),
            )
            data = bytes(held["data"]) if held is not None else None
            try:
                genuine = _not_genuine(row, data, keys) is None
            except (ValueError, TypeError, AttributeError, RecursionError):
                # The writer checks the original chain and the stored version. An
                # invalid metadata document cannot receive a countersignature.
                genuine = False
            checked.checks[subject] = (candidate, row, genuine)
    return checked
