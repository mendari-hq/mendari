# SPDX-License-Identifier: Apache-2.0
"""An improvement dataset from reviewers' corrections (LP-20i, ADR-0016 Proposed).

One record per decision a reviewer resolved (`final_label` on its row, `resolve_review`): its
input, the final label of its primary question, and that label's provenance: the decision's id,
the reviewer (by id, never an address), when, whether the reviewer confirmed or overrode what
the system recommended, and the digest of the version that decided. A decision kept as a hash
only, or an encrypted input without a reader, is counted as skipped, as the ratings export
counts it (`evals/feedback.py`).

These are patients' inputs wherever the server holds real data. The dataset is kept in the
organization's agent store, sealed under the PHI policy, offered to a draft as proposed behaviour
tests that stay beside it (never written into an agent's files), and may be a job's dataset. It is
never downloadable: no route returns its cases, no export, registry or site report carries it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

from mendari.core import tenancy
from mendari.core.audit import AuditStore
from mendari.errors import NoOrganization

FORMAT = "mendari.corrections/1"


def _reviewer(value: Any) -> str | None:
    """A reviewer as the dataset names them: a person's id as it is (`user:…`); anything that
    could be an address as a digest of it."""
    if value is None:
        return None
    text = str(value)
    if text.startswith("user:") and "@" not in text:
        return text
    return "reviewer:" + hashlib.sha256(text.encode()).hexdigest()[:16]


def correction(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """One reviewed decision as a case, shared by the builder and the store's source check.
    An abstention had no recommendation to override, so its null override projects to false."""
    record = item["record"]
    primary = record.get("primary")
    if record.get("input") is None or not isinstance(primary, str):
        return None
    agent = record.get("agent") or {}
    return {
        "id": str(item["id"]),
        "input": record["input"],
        "labels": {primary: item["final_label"]},
        "provenance": {
            primary: {
                "decision": str(item["id"]),
                "reviewer": _reviewer(item.get("reviewer")),
                "at": item.get("resolved_at"),
                "overrode": bool(item.get("human_override")),
                "digest": agent.get("digest"),
            }
        },
    }


def corrections_dataset(
    store: AuditStore,
    *,
    org: str,
    agent_ids: Iterable[str],
    limit: int = 1000,
    reader: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """(records, skipped) of `org`'s decisions of these agents that a reviewer resolved, newest
    first, `limit` in all. Each read of a kept input is chained for `reader` (as every read of
    one is). Never another organization's: the read acts for `org`."""
    # A library caller may narrow an unscoped read. Never replace a signed-in scope
    # (including a principal with no organization) with the explicit argument.
    if not org or tenancy.current() not in (None, org):
        raise NoOrganization()
    from mendari.core import _improvement
    from mendari.core.agent_store import _dataset_evidence

    records: list[dict[str, Any]] = []
    skipped = 0
    eligible = list(dict.fromkeys(agent_ids))
    with tenancy.acting_for(org):
        for agent_id in eligible:
            for item in store.labelled(agent_id=agent_id, limit=limit, reader=reader):
                if item.get("final_label") is None:
                    continue  # an outcome alone is not a reviewer's correction
                projected = correction(item)
                if projected is None:
                    skipped += 1
                    continue
                records.append(projected)
                if len(records) >= limit:
                    break
            if len(records) >= limit:
                break
        # A surviving ciphertext alone cannot establish eligibility. Verify
        # all selected decisions together, after the audited input reads.
        if records:
            with _dataset_evidence(), store._db.snapshot() as db, db.text_as_found():
                _improvement.reviewed(
                    db, store.phi, org, eligible, records, sealed=store.phi.mode == "encrypt"
                )
    return records, skipped


def jsonl(records: list[dict[str, Any]]) -> bytes:
    """The records as JSON Lines, as a dataset is kept."""
    return "".join(json.dumps(r, sort_keys=True) + "\n" for r in records).encode("utf-8")
