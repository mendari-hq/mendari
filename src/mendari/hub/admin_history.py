# SPDX-License-Identifier: Apache-2.0
"""Historical projections for registry administration (ADR-0037, ADR-0039).

An event's unique predecessor and hash identify the exact transition. Sequence,
not wall time, orders later changes. These reads never sign, read archive bytes,
open a secret, append an event or contribute a public statement.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mendari.core.audit import GENESIS, _chain_hash
from mendari.core.db import Session
from mendari.hub import publications

Row = dict[str, Any]
Reference = tuple[str, ...]


class Missing(Exception):
    """The committed reference or one of its required rows cannot be verified."""


def require(ok: bool) -> None:
    if not ok:
        raise Missing


def _object(raw: str) -> Row:
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        raise Missing from None
    if not isinstance(parsed, dict):
        raise Missing
    return parsed


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    subject: str
    payload: Row

    def check(self, table: str, key: str, row: Mapping[str, Any]) -> None:
        """Compare the event's row evidence to the projection at that transition."""
        require(
            self.payload.get("row")
            == {"kind": table, "key": key, "sha256": publications.row_sha(row)}
        )


def _event(row: Row) -> Event:
    digest = _chain_hash(
        row["prev_hash"], row["subject"], row["event"], row["payload"], row["created_at"]
    )
    require(row["hash"] == digest)
    return Event(row["seq"], row["event"], row["subject"], _object(row["payload"]))


def event(db: Session, reference: Reference, actor: str, *kinds: str) -> Event:
    """Follow exactly one indexed link and verify its kind, hash and author."""
    if len(reference) != 2 or not all(re.fullmatch("[0-9a-f]{64}", s) for s in reference):
        raise Missing
    row = db.one(
        "SELECT e.*, "
        "(SELECT hash FROM hub_events WHERE seq < e.seq ORDER BY seq DESC LIMIT 1) AS previous, "
        "(SELECT prev_hash FROM hub_events WHERE seq > e.seq ORDER BY seq LIMIT 1) AS following "
        "FROM hub_events e WHERE prev_hash = ? AND hash = ?",
        reference,
    )
    if row is None or (row["previous"] or GENESIS) != reference[0]:
        raise Missing
    require(row["following"] is None or row["following"] == reference[1])
    found = _event(row)
    field = "reviewer" if found.kind == "agent.reviewed" else "by"
    require(found.kind in kinds and found.payload.get(field) == actor)
    return found


def claim(db: Session, at: Event, org: str, namespace: str) -> Row:
    """A claim as filed, or the immutable decision of its reviewer."""
    require(at.subject == f"namespace:{namespace}" and at.payload.get("namespace") == namespace)
    owner = org if at.kind == "namespace.claimed" else at.payload["org"]
    row = db.one("SELECT * FROM hub_claims WHERE namespace = ? AND org = ?", (namespace, owner))
    if row is None or row["org"] != at.payload.get("org"):
        raise Missing
    if at.kind == "namespace.claimed":
        require(row["org"] == org and row["claimed_by"] == at.payload["by"])
        row.update(status="pending", decided_by=None, decided_at=None, note=None)
    else:
        require(row["status"] == at.kind.split(".")[1] and row["decided_by"] == at.payload["by"])
    at.check("claims", namespace, row)
    return row


def issued(db: Session, at: Event, org: str, namespace: str) -> Row:
    """The one-time credential is absent. Even later use and revocation stay out."""
    require(
        at.subject == f"namespace:{namespace}"
        and at.payload.get("org") == org
        and at.payload.get("namespace") == namespace
    )
    row = db.one(
        "SELECT * FROM hub_publisher_tokens WHERE org = ? AND namespace = ? "
        "AND id = ? AND owner = ?",
        (org, namespace, at.payload["token_id"], at.payload["by"]),
    )
    if row is None:
        raise Missing
    row.update(revoked_at=None, revoked_by=None)
    at.check("publisher_tokens", row["id"], row)
    # The hash is used only for checking the original row. Keep this projection closed.
    fields = (
        "id",
        "namespace",
        "org",
        "owner",
        "name",
        "created_at",
        "expires_at",
        "revoked_at",
        "revoked_by",
    )
    return {**{field: row[field] for field in fields}, "last_used_day": None}


def site(db: Session, at: Event, site_id: str, org: str, *, reviewer: bool = False) -> Row:
    """The site at its creation or decision. For a key change, include earlier keys
    and revocations only. A closure never overwrites the original decision fields."""
    require(at.subject == f"site:{site_id}" and at.payload.get("site") == site_id)
    owner = at.payload["org"] if reviewer else org
    row = db.one("SELECT * FROM hub_sites WHERE id = ? AND org = ?", (site_id, owner))
    if row is None or row["org"] != at.payload.get("org"):
        raise Missing
    shown = {
        **row,
        "status": "pending",
        "decided_by": None,
        "decided_at": None,
        "note": None,
        "closed_by": None,
        "closed_at": None,
    }
    keys: dict[str, Row] = {}
    if at.kind == "site.registered":
        at.check("sites", site_id, shown)
    elif reviewer:
        require(row["org"] != org and row["created_by"] != at.payload["by"])
        shown.update(
            status=at.kind.split(".")[1],
            decided_by=row["decided_by"],
            decided_at=row["decided_at"],
            note=row["note"],
        )
        at.check("sites", site_id, shown)
    else:
        history = db.all(
            "SELECT * FROM hub_events WHERE subject = ? AND seq <= ? AND event IN "
            "('site.registered','site.verified','site.refused','site.closed',"
            "'site.key_added','site.key_revoked') ORDER BY seq",
            (at.subject, at.seq),
        )
        require(bool(history) and history[0]["event"] == "site.registered")
        events = [_event(item) for item in history]
        ids = [e.payload["key_id"] for e in events if e.kind == "site.key_added"]
        # Only keys with an addition at or before this event. Paginate the id list
        # because a site can have any number of old, revoked keys.
        original: dict[str, Row] = {}
        for start in range(0, len(ids), 256):
            batch = ids[start : start + 256]
            marks = ",".join("?" for _ in batch)
            for key in db.all(
                f"SELECT * FROM hub_site_keys WHERE site = ? AND key_id IN ({marks})",
                (site_id, *batch),
            ):
                original[key["key_id"]] = key
        for e in events:
            require(e.payload.get("site") == site_id and e.payload.get("org") == org)
            if e.kind in ("site.key_added", "site.key_revoked"):
                kid = e.payload["key_id"]
                current = original.get(kid)
                if current is None:
                    raise Missing
                if e.kind == "site.key_added":
                    keys[kid] = {
                        **current,
                        "revoked_at": None,
                        "revoked_by": None,
                        "compromised": 0,
                    }
                else:
                    require(kid in keys and current["revoked_at"] is not None)
                    keys[kid] = current
                e.check("site_keys", kid, keys[kid])
                continue
            if e.kind == "site.closed":
                shown.update(
                    status="closed", closed_at=row["closed_at"], closed_by=row["closed_by"]
                )
            elif e.kind != "site.registered":
                shown.update(
                    status=e.kind.split(".")[1],
                    decided_by=row["decided_by"],
                    decided_at=row["decided_at"],
                    note=row["note"],
                )
            e.check("sites", site_id, shown)
    ordered = sorted(keys.values(), key=lambda k: (k["created_at"], k["key_id"]))
    return {**shown, "keys": [{**k, "compromised": bool(k["compromised"])} for k in ordered]}


def _transitions(db: Session, at: Event) -> dict[str, Event]:
    """One read by subject and kind. Only reviews can have multiple private
    records, so select the latest one at the boundary by the same index."""
    found: dict[str, Event] = {}
    events = db.all(
        "SELECT * FROM hub_events WHERE subject = ? AND seq <= ? AND event IN "
        "('agent.submitted','agent.published','agent.accepted','agent.recalled',"
        "'agent.yanked','agent.deleted') UNION ALL "
        "SELECT * FROM hub_events WHERE seq = (SELECT seq FROM hub_events "
        "WHERE subject = ? AND event = 'agent.reviewed' AND seq <= ? "
        "ORDER BY seq DESC LIMIT 1)",
        (at.subject, at.seq, at.subject, at.seq),
    )
    for item in events:
        transition = _event(item)
        kind = transition.kind
        if kind in ("agent.published", "agent.yanked"):
            if "row" not in transition.payload:  # a public statement, never a private source
                continue
            kind = "agent.submitted" if kind == "agent.published" else "agent.recalled"
        require(kind not in found)
        found[kind] = transition
    require(found.get(at.kind) == at)
    return found


def version(db: Session, at: Event, namespace: str, name: str, number: str) -> Row:
    """Select the original review, acceptance, recall and deletion by their order
    on the chain. The version metadata and these four source rows are immutable.
    Older registries chained the private sources as published and yanked."""
    from mendari.hub.registry import _version_row

    named = (namespace, name, number)
    subject = f"{namespace}/{name}@{number}"
    require(publications.valid(*named) and at.subject == subject)
    where = "WHERE namespace = ? AND name = ? AND version = ?"
    row = db.one(
        "SELECT v.*, c.org AS owner, EXISTS (SELECT 1 FROM hub_events WHERE subject = ? "
        "AND event = 'namespace.approved' AND seq <= ?) AS approved "
        "FROM hub_versions v LEFT JOIN hub_claims c ON c.namespace = v.namespace "
        "WHERE v.namespace = ? AND v.name = ? AND v.version = ?",
        (f"namespace:{namespace}", at.seq, *named),
    )
    events = _transitions(db, at)
    source = events.get("agent.submitted")
    if row is None or source is None:
        raise Missing
    require(source.payload.get("org") == row.pop("owner"))
    listed = bool(row.pop("approved")) or source.payload.get("listed") is True
    source.check("versions", subject, row)
    digest = source.payload["digest"]
    sha = row["archive_sha256"]
    require(
        source.payload.get("archive_sha256") == sha
        and _object(row["metadata"]).get("digest") == digest
    )
    review = None
    reviewed = events.get("agent.reviewed")
    if reviewed is not None:
        review = db.one(
            f"SELECT * FROM hub_reviews {where} AND id = ?", (*named, reviewed.payload["review_id"])
        )
        if review is None or review["digest"] != digest:
            raise Missing
        reviewed.check("reviews", review["id"], review)
    accepted = None
    signed = events.get("agent.accepted")
    if signed is not None:
        acceptance = db.one(f"SELECT * FROM hub_acceptances {where}", named)
        if acceptance is None:
            raise Missing
        signed.check("acceptances", subject, acceptance)
        accepted = _object(acceptance["record"])
        require(accepted.get("digest") == digest and accepted.get("archive_sha256") == sha)
    recalled = events.get("agent.recalled")
    withdrawals: Row = {}
    if recalled is not None:
        yank = db.one(f"SELECT * FROM hub_yanks {where}", named)
        if yank is None:
            raise Missing
        recalled.check("yanks", subject, yank)
        record = _object(yank["record"])
        require(record.get("digest") == digest and record.get("archive_sha256") == sha)
        withdrawals["yank"] = record
    deleted = events.get("agent.deleted")
    if deleted is not None:
        tombstone = db.one(f"SELECT * FROM hub_deletions {where}", named)
        if tombstone is None:
            raise Missing
        deleted.check("deletions", subject, tombstone)
        require(deleted.payload.get("archive_sha256") == sha)
        withdrawals["deleted"] = {"reason": tombstone["reason"], "at": tombstone["created_at"]}
    require(listed or accepted is None)
    return _version_row(row, review, withdrawals, listed, accepted)
