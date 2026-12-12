# SPDX-License-Identifier: Apache-2.0
"""Facts for a FHIR projection, read in the decision replay's snapshot.

Only the creation event, the refusal flag and the original precision of the primary
confidence are needed in addition to the public record. Never expose the input, a note,
a later review's state or a Task read from the search API here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mendari.core import actions, tenancy
from mendari.core.audit._base import _canonical, _commitment_salt, _parsed, _sha_of_canonical
from mendari.core.audit._chain import _chain_hash
from mendari.core.audit._notes import _commitment
from mendari.core.idempotency import Replay, Why
from mendari.log_format import DECISION_CREATED


@dataclass
class DecisionReplay(Replay):
    creation: dict[str, Any] | None = None
    refused: bool = False
    confidence: float | None = None


def original(
    row: Mapping[str, Any],
    record: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
) -> DecisionReplay | None:
    """Check the scoped subject, its exact record and the creation history used to render it."""
    if not isinstance(record, Mapping) or not events or events[0]["event"] != DECISION_CREATED:
        return None
    # The key binds the opaque principal. requested_by is the historic actor
    # (often an email) used by Provenance, never the identity of a new session.
    created = events[0]
    if (
        row["org"] != (tenancy.current() or tenancy.DEFAULT_ORG)
        or row["id"] != record.get("id")
        or row["refused"] not in (0, 1)
        or record.get("agent")
        != {
            "id": row["agent_id"],
            "version": row["agent_version"],
            "digest": row["agent_digest"],
        }
        or record.get("data_coverage") is None
        or created["payload"].get("record_sha256") != _sha_of_canonical(row["record"])
    ):
        return None
    confidence = row["confidence"]
    if (None if confidence is None else round(confidence, 6)) != record["confidence"]:
        return None
    for event in events:
        if event["event"] not in (DECISION_CREATED, actions.PROPOSED):
            continue
        if event["payload"].get("org") != row["org"] or event["hash"] != _chain_hash(
            event["prev_hash"],
            row["id"],
            event["event"],
            _canonical(event["payload"]),
            event["created_at"],
        ):
            return None
    return DecisionReplay(
        body={},
        creation={
            **created,
            "decision_id": row["id"],
            "agent_id": row["agent_id"],
            "agent_version": row["agent_version"],
            "record": {"input_hash": record["input_hash"]},
        },
        refused=bool(row["refused"]),
        confidence=confidence,
    )


def proposal_note(
    ref: Any,
    notes: Mapping[str, Mapping[str, Any]],
    org: str,
    *,
    allow_plain: bool,
) -> tuple[str | None, Why] | None:
    """A permissible proposal note or an omission. None means a broken reference.

    Distinguish erasure and withholding from a commitment mismatch before
    deciding whether the reply can still offer the work item.
    """
    if ref is None:
        return None, "not_kept"
    if not isinstance(ref, Mapping):
        return None
    note = notes.get(str(ref.get("id")))
    if note is None or note["org"] != org or note["event"] != actions.PROPOSED:
        return None
    sealed = note["sealed"]
    if sealed is None:
        return None, "erased"
    if not str(sealed).startswith("{"):
        return None, "sealed"
    if not allow_plain:
        return None, "not_kept"
    body = _parsed(sealed)
    if not isinstance(body, dict) or not isinstance(body.get("text"), str):
        return None
    salt = _commitment_salt(body.get("salt"))
    if salt is None or _commitment(salt, body["text"]) != ref.get("sha256"):
        return None
    return body["text"], "not_kept"
