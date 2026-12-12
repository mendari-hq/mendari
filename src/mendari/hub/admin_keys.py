# SPDX-License-Identifier: Apache-2.0
"""One registry administration write and its optional retry key (ADR-0037).

The engine authenticates the person. Only the registry owns the result. Its opening
checks the scoped key *before* mutable preconditions, and its one guard conditions
every business row and the session's staged events, including public statements.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from mendari.core.db import GUARD, SCHEMA_ROW, Insert, Read, Session, Write
from mendari.core.idempotency import REGISTRY_TABLES, Claim, IdempotencyKeys, claimed
from mendari.errors import HubError
from mendari.hub.opening import Found, Opening, found_in


@dataclass
class Pending:
    claim: Claim
    slot: int
    now: int | None = None

    def reservation(self, reference: tuple[str, ...]) -> Insert:
        if self.now is None:
            raise RuntimeError("check the key in the opening before committing")
        return self.claim.keys.reservation(self.claim, reference, self.now)


def prepare(
    opening: Opening,
    operation: str,
    by: str,
    org: str | None = None,
    *,
    join: str,
    holder: str | None = None,
) -> Pending | None:
    """Share a single-row, unlocked opening read with the clock and key lookup.
    The left join preserves the key even if a competing request consumed its target."""
    key = claimed()
    if key is None:
        return None
    if (
        not key.in_write
        or key.result_kind != f"registry.{operation}"
        or key.keys.tables != REGISTRY_TABLES
        or key.scope.principal != by
        or (org is not None and key.scope.org != org)
    ):
        raise RuntimeError("a registry key belongs to one operation and one caller")
    lookup = (
        f"SELECT {key.keys._now} AS retry_now, (SELECT expires_at FROM hub_idempotency "
        "WHERE org = ? AND principal = ? AND key_hash = ?) AS retry_expiry, "
        "(SELECT value FROM hub_meta WHERE key = ?) AS retry_mark"
    )
    params: tuple[str, ...] = (key.scope.org, key.scope.principal, key.key_hash, SCHEMA_ROW)
    if holder is not None:
        lookup += (
            ", (SELECT c.status FROM hub_claims c JOIN hub_namespaces n ON n.name = c.namespace "
            "WHERE c.org = ? AND c.namespace = ?) AS retry_holder"
        )
        params += (key.scope.org, holder)
    slot = opening.named.get(join)
    if slot is None:  # invalid site or token id: still check the key before refusing
        opening.read("retry", lookup, params)
        slot = opening.named["retry"]
    else:
        business = opening.reads[slot]
        if business.lock:
            raise ValueError("a registry key cannot replace a row lock")
        opening.reads[slot] = Read(
            f"{lookup}, target.* FROM (SELECT 1 AS base) b LEFT JOIN "
            f"(SELECT 1 AS retry_present, r.* FROM ({business.sql}) r) target ON 1 = 1",
            (*params, *business.params),
        )
    return Pending(key, slot)


def opened(db: Session, opening: Opening, key: Pending | None) -> Found:
    """Restore the original business projection before hashing it for the chain."""
    found = found_in(db, opening)
    if key is not None:
        if db.backend is not key.claim.keys._db:
            raise RuntimeError("a registry key must commit on its own database")
        rows = db.found[key.slot]
        (row,) = rows
        # A key-only success has no chained insert to fire the writer fence.
        # The migration and this opening hold the same registry lock.
        key.claim.keys._db.judge_mark(row.pop("retry_mark") or "")
        key.now = int(row.pop("retry_now"))
        expires = row.pop("retry_expiry")
        if expires is not None and expires > key.now:
            IdempotencyKeys.settled(key.claim, (), fenced=True)
        if "retry_holder" in row:
            status = row.pop("retry_holder")
            if status is None:
                raise HubError("this organization has no such namespace", 404)
            if status == "refused":
                raise HubError("this organization's claim on the namespace was refused", 409)
        if row.pop("retry_present", None) is None:
            rows.clear()
    return found


def commit(
    db: Session, key: Pending | None, reference: tuple[str, ...], writes: Sequence[Write]
) -> None:
    """The reservation is the only guard. A successful no-op binds just its key."""
    if key is None:
        if writes:
            db.commit_with(writes, "")
        return
    if not reference or any(write.guard or write.when is not None for write in writes):
        raise ValueError("a registry result needs a reference and one unconditional write group")
    guard = key.reservation(reference)
    db.commit_with([guard, *(replace(write, when=GUARD) for write in writes)], "")
    # A cut with a known commit but no returned counts cannot establish who won
    # the guard. Resolve from the authoritative row before answering, even on mint.
    key.claim.unconfirmed = db.counts is None
    IdempotencyKeys.settled(key.claim, reference, fenced=db.fenced or key.claim.unconfirmed)
