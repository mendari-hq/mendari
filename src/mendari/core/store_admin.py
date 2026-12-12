# SPDX-License-Identifier: Apache-2.0
"""Historical answers for the agent store's administrative writes (ADR-0037).

The event provides the subject and actor. Some public fields, including the
timestamp, promotion reference and note, exist only on the business row. Bind
that projection to this exact use of the key without keeping a second copy.
A replacement promotion also names its adjacent retirement's predecessor.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from mendari.core import tenancy
from mendari.core.audit import AuditStore, _parsed, _sha
from mendari.core.db import Session, Write
from mendari.core.idempotency import Claim, KeyRow, Replay
from mendari.log_format import event_hash

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_HASH = re.compile(r"[0-9a-f]{64}")
_KEY_ID = re.compile(r"ed25519:[0-9a-f]{16}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REFERENCES = {
    "store_key.added": {"key_id": _KEY_ID},
    "store_key.revoked": {"key_id": _KEY_ID},
    "store_version.withdrawn": {"digest": _DIGEST},
    "store_version.promoted": {"digest": _DIGEST, "promotion": _UUID},
    "store_version.retired": {"digest": _DIGEST, "promotion": _UUID},
}


def promotion_shown(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "agent_id": row["agent_id"],
        "digest": row["digest"],
        "version": row["version"],
        "authors": json.loads(row["authors"]),
        "approver": row["approver"],
        "reports": json.loads(row["reports"]),
        "reference": row["reference"],
        "note": row["note"],
        "automate": bool(int(row["automate"])),
        "created_at": row["created_at"],
        "retired_at": row["retired_at"],
        "retired_by": row["retired_by"],
    }


def _binding(key: Claim | KeyRow, last: str, prior: str | None, answer: Mapping[str, Any]) -> str:
    owner = key.owner if isinstance(key, Claim) else key.claim
    return _sha(["store-admin/1", key.key_hash, key.fingerprint, owner, last, prior, answer])


def commit(
    store: AuditStore,
    db: Session,
    claim: Claim | None,
    event: Mapping[str, Any],
    changes: Sequence[Write],
    answer: Mapping[str, Any],
    *,
    retirement: Mapping[str, Any] | None = None,
) -> None:
    """Guard every staged event and business row with the one key insert."""
    digests: tuple[str, ...] = ()
    if claim is not None:
        prior = retirement["prev_hash"] if retirement else None
        binding = _binding(claim, event["hash"], prior, answer)
        digests = (binding,) if prior is None else (binding, prior)
    store.commit_event(db, claim, event, changes, digests=digests)


def _event(
    row: Mapping[str, Any], key: KeyRow, kind: str, before: str, expected: str
) -> dict[str, Any] | None:
    """Verify one link, including its indexed predecessor, actor and result identifiers."""
    subject = row["decision_id"]
    payload = _parsed(row["payload"])
    actor = "approver" if kind == "store_version.promoted" else "by"
    if (
        row["event"] != kind
        or row["prev_hash"] != before
        or row["hash"] != expected
        or not isinstance(payload, dict)
        or payload.get("org") != key.org
        or payload.get(actor) != key.principal
        or any(
            not isinstance(payload.get(name), str) or not pattern.fullmatch(payload[name])
            for name, pattern in _REFERENCES[kind].items()
        )
        or event_hash(before, subject, kind, row["payload"], row["created_at"]) != expected
    ):
        return None
    return payload


def _promotion(
    db: Session, key: KeyRow, version_id: str, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
    # The promotion and the version it names must both belong to this organization.
    row = db.one(
        "SELECT p.* FROM store_promotions p JOIN store_versions v "
        "ON v.id = p.version_id AND v.org = p.org AND v.digest = p.digest "
        "AND v.agent_id = p.agent_id AND v.version = p.version "
        "WHERE p.id = ? AND p.org = ? AND p.version_id = ? AND p.digest = ?",
        (payload["promotion"], key.org, version_id, payload["digest"]),
    )
    if not row:
        return None
    if key.result_kind == "store_version.promoted":
        # A later retirement never changes the creation answer.
        row.update(retired_at=None, retired_by=None)
    return promotion_shown(row)


def replay(store: AuditStore, key: KeyRow) -> Replay | None:
    """Rebuild only an intact, scoped result. Never load an agent or read a file."""
    kind = key.result_kind
    if (
        tenancy.current() != key.org
        or kind not in _REFERENCES
        or len(key.ids) not in ((4, 5) if kind == "store_version.promoted" else (4,))
        or not all(_HASH.fullmatch(part) for part in key.ids[1:])
    ):
        return None
    subject, before, expected, binding, *group = key.ids
    prior = group[0] if group else None
    prefix, _, ident = subject.partition(":")
    if prefix != kind.partition(".")[0] or not _UUID.fullmatch(ident):
        return None
    with store._db.snapshot() as db:
        # One or two unique predecessor lookups. Read the replacement and
        # the version it retired together, in their actual chain order.
        events = db.all(
            "SELECT decision_id, event, payload, created_at, prev_hash, hash FROM audit_events "
            "WHERE prev_hash IN (?, ?) ORDER BY seq",
            (before, prior),
        )
        if len(events) != 1 + len(group) or events[-1]["decision_id"] != subject:
            return None
        payload = _event(events[-1], key, kind, before, expected)
        if payload is None:
            return None
        if prior is not None:
            previous = _event(events[0], key, "store_version.retired", prior, before)
            if previous is None or previous.get("replaced_by") != payload["promotion"]:
                return None
        if prefix == "store_key":
            row = db.one(
                "SELECT key_id, added_by, added_at, revoked_at FROM store_keys "
                "WHERE id = ? AND org = ? AND key_id = ?",
                (ident, key.org, payload["key_id"]),
            )
            if not row:
                return None
            if kind == "store_key.added":
                answer = {**row, "revoked_at": None}
            else:
                answer = {"key_id": row["key_id"], "revoked_at": row["revoked_at"]}
        elif kind == "store_version.withdrawn":
            row = db.one(
                "SELECT org, digest, state, state_at FROM store_versions "
                "WHERE id = ? AND org = ? AND digest = ? AND state = 'withdrawn'",
                (ident, key.org, payload["digest"]),
            )
            if not row:
                return None
            answer = row
        else:
            try:
                promotion = _promotion(db, key, ident, payload)
            except (ValueError, RecursionError, TypeError):
                return None
            if promotion is None:
                return None
            answer = promotion
    if _binding(key, expected, prior, answer) != binding:
        return None
    return Replay(answer)
