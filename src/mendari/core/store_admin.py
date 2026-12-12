# SPDX-License-Identifier: Apache-2.0
"""Historical answers for the agent store's signed-in writes (ADR-0037).

The event provides the subject and actor. Some public fields, including the
timestamp, promotion reference and note, exist only on the business row. Bind
that projection to this exact use of the key without keeping a second copy.
A replacement promotion also names its adjacent retirement's predecessor.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from mendari.core import ids, tenancy
from mendari.core.audit import AuditStore, _parsed, _sha, store_version_sha256
from mendari.core.db import GUARD, Session, Write
from mendari.core.idempotency import Claim, KeyRow, Replay, commit_reserved
from mendari.log_format import event_hash

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_HASH = re.compile(r"[0-9a-f]{64}")
_KEY_ID = re.compile(r"ed25519:[0-9a-f]{16}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CREATED = "store_version.created"
BEGUN = "store_upload.begun"
PART = "store_upload.part"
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


def commit_upload(
    store: AuditStore,
    db: Session,
    claim: Claim | None,
    writes: list[Write],
    answer: dict[str, Any],
) -> None:
    """Upload state is temporary. Keep the exact receipt under the request's own guard."""
    if claim is None:
        db.commit_with(writes, "")
        return
    values = (
        (str(answer["size"]), answer["sha256"], answer["created_at"])
        if claim.result_kind == BEGUN
        else (str(answer["part"]), str(answer["received"]))
    )
    refs = (answer["upload"], *values, _binding(claim, claim.result_kind, None, answer))
    guarded = [replace(change, when=GUARD) for change in writes]
    db.commit_with([*store.key_written(db, claim, refs), *guarded], "")
    store.key_settled(db, claim, refs)


def _upload(key: KeyRow) -> Replay | None:
    """Replay metadata even after cleanup. No upload row or part is recreated."""
    begun = key.result_kind == BEGUN
    if len(key.ids) != (5 if begun else 4) or not _UUID.fullmatch(key.ids[0]):
        return None
    upload, first, second, *extra, digest = key.ids
    if not re.fullmatch(r"0|[1-9][0-9]{0,18}", first):
        return None
    if begun:
        if first == "0" or not _HASH.fullmatch(second):
            return None
        try:
            stamp = datetime.fromisoformat(extra[0])
        except ValueError:
            return None
        if stamp.tzinfo != UTC:
            return None
        answer = {"upload": upload, "size": int(first), "sha256": second, "created_at": extra[0]}
    else:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", second):
            return None
        answer = {"upload": upload, "part": int(first), "received": int(second)}
    if _binding(key, key.result_kind, None, answer) != digest:
        return None
    return Replay(answer)


def version_ids(hashed: str, fingerprint: str, target: str | None) -> tuple[str, ...]:
    """Reserve a version id once. Only a copy resolves a mutable target in addition
    to the request (an archive's bytes, or the parent digest and ordered edits)."""
    ident = str(ids.uuid4())
    work = (ident,) if target is None else (ident, target)
    return (*work, _sha(["store-admission/1", hashed, fingerprint, *work]))


def reserved_version(row: KeyRow, *, copying: bool) -> bool:
    """A takeover can never substitute a new id, source or request."""
    return (
        row.state in ("reserved", "released")
        and row.status is None
        and row.result_kind == CREATED
        and row.parts == 1
        and len(row.ids) == (3 if copying else 2)
        and _UUID.fullmatch(row.ids[0]) is not None
        and (not copying or _HASH.fullmatch(row.ids[1]) is not None)
        and row.ids[-1] == _sha(["store-admission/1", row.key_hash, row.fingerprint, *row.ids[:-1]])
    )


def commit_version(
    db: Session, claim: Claim | None, event: Mapping[str, Any], changes: Sequence[Write]
) -> None:
    """The id is reserved before work. The event's exact link is known only here."""
    if claim is None:
        db.commit_with(changes, "")
        return
    ident = claim.ids[0]
    before, expected = event["prev_hash"], event["hash"]
    proof = _binding(claim, expected, before, {"version": ident})
    commit_reserved(claim, db, changes, result_ids=(ident, before, expected, proof))


def created_version(store: AuditStore, key: KeyRow, source: str) -> dict[str, Any] | None:
    """Check the original version and its creation event in one indexed read.

    The event commits to all immutable columns, including validation, checks,
    copy provenance and any registry origin. No version file is needed.
    """
    if (
        tenancy.current() != key.org
        or key.result_kind != CREATED
        or len(key.ids) != 4
        or not _UUID.fullmatch(key.ids[0])
        or not all(_HASH.fullmatch(part) for part in key.ids[1:])
    ):
        return None
    ident, before, expected, proof = key.ids
    if proof != _binding(key, expected, before, {"version": ident}):
        return None
    subject = f"store_version:{ident}"
    with store._db.session(exclusive=False) as db:
        row = db.one(
            "SELECT v.*, e.payload, e.created_at AS chained_at FROM store_versions v "
            "JOIN audit_events e ON e.prev_hash = ? AND e.hash = ? "
            "AND e.decision_id = ? AND e.event = ? "
            "WHERE v.id = ? AND v.org = ? AND v.created_by = ? AND v.source = ?",
            (before, expected, subject, CREATED, ident, key.org, key.principal, source),
        )
    if row is None:
        return None
    payload = _parsed(row["payload"])
    if (
        not isinstance(payload, dict)
        or event_hash(before, subject, CREATED, row["payload"], row["chained_at"]) != expected
        or payload.get("org") != key.org
        or payload.get("by") != key.principal
        or payload.get("source") != source
        or payload.get("digest") != row["digest"]
        or payload.get("version_sha256") != store_version_sha256(row)
    ):
        return None
    return row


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
    if kind in (BEGUN, PART) and tenancy.current() == key.org:
        return _upload(key)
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
