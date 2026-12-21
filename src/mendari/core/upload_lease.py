# SPDX-License-Identifier: Apache-2.0
"""Serialize the two consumers of an upload without holding a lock during assembly.

The internal key names a server-generated upload independently of the caller.
Acquisition, release, rejection and cleanup use short unchained transactions.
The publishing transaction checks the same owner under NOWAIT and conditions
its whole write on both leases. Cleanup can fail after publication without
making the parts usable again. See notes/plans/e4-upload-ownership.md.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any

from mendari.core import idempotency
from mendari.core.audit import AuditStore, _sha
from mendari.core.db import GUARD, Insert, Read, Session, Update, Write, db_now, repeatable
from mendari.core.idempotency import Claim, KeyRow, KeyScope
from mendari.errors import PartlyDone, StoreBusy, Unavailable

_PREFIX = "internal:upload:"
_KEY = _sha(["store-upload/1", "consumption"])
_KIND = "store_upload.consume"
_IDENTITY = ("org", "principal", "key_hash")
_REJECTED = (404, 409, 413, 422)
LEASE_S = 60


def new_id() -> str:
    """Keep the UUID wire shape while distinguishing /5's older UUID4 uploads.

    Old clients could leave the original parts after already making a dataset.
    Do not infer that these can be consumed just because no lease exists.
    """
    return str(uuid.uuid5(uuid.uuid4(), "mendari.store-upload/1"))


def issued(value: str) -> bool:
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return parsed.version == 5 and str(parsed) == value


def _expires(store: AuditStore) -> str:
    created = (
        "(extract(epoch FROM u.created_at::timestamptz) * 1000)::bigint"
        if store._db.kind == "postgres"
        else "CAST(round((julianday(u.created_at)-2440587.5)*86400000) AS INTEGER)"
    )
    return f"({created} + {int(idempotency.KEY_TTL_S * 1000)})"


def lifetime(store: AuditStore) -> str:
    """One database clock for the active interval [created, created + 24 h)."""
    return f"({_expires(store)} > {store.idempotency._now})"


def sweep(store: AuditStore, limit: int, after: str = "") -> Read:
    """Skip uploads still owned at the retention boundary, including during assembly.
    `after`: only those past this id, for a sweep that goes on from its last batch."""
    now = store.idempotency._now
    return Read(
        "SELECT u.id FROM store_uploads u WHERE u.id > ? AND "
        f"(NOT {lifetime(store)} OR EXISTS (SELECT 1 FROM idempotency_keys t "
        "WHERE t.org=u.org AND t.principal=? || u.id AND t.key_hash=? AND t.state='committed')) "
        "AND NOT EXISTS "
        "(SELECT 1 FROM idempotency_keys k WHERE k.org=u.org AND k.principal=? || u.id "
        f"AND k.key_hash=? AND k.state='reserved' AND k.lease_until>{now}) "
        f"ORDER BY u.id LIMIT {limit}",
        (after, _PREFIX, _KEY, _PREFIX, _KEY),
        lock=True,
        skip=True,
    )


def pending(store: AuditStore, org: str) -> Read:
    """Count only consumable UUID5 parents. UUID4 leftovers still expire normally."""
    return Read(
        f"SELECT {db_now(store._db.kind)} AS stamp, COUNT(*) AS n FROM store_uploads u "
        "WHERE u.org=? AND LENGTH(u.id)=36 AND SUBSTR(u.id,15,1)='5' "
        f"AND {lifetime(store)} AND NOT EXISTS (SELECT 1 FROM idempotency_keys k "
        "WHERE k.org=u.org AND k.principal=? || u.id AND k.key_hash=? AND k.state='committed')",
        (org, _PREFIX, _KEY),
    )


def observe(store: AuditStore, org: str, upload_id: str) -> Read:
    """Always read *after* locking the parent, in a fresh READ COMMITTED statement."""
    return Read(
        f"SELECT {store.idempotency._now} AS now, k.generation, k.state, k.lease_until, "
        "k.result_kind FROM (SELECT 1) t LEFT JOIN idempotency_keys k "
        "ON k.org=? AND k.principal=? AND k.key_hash=?",
        (org, _PREFIX + upload_id, _KEY),
    )


def available(row: Mapping[str, Any]) -> bool:
    if row["state"] is None:
        return True
    if row["result_kind"] != _KIND:
        return False
    if row["state"] == "reserved" and row["lease_until"] > row["now"]:
        raise StoreBusy("row", "another request is finishing this upload")
    return row["state"] in ("released", "reserved")


def stamp(org: str, ident: str, row: Mapping[str, Any] | None) -> str:
    source = None if row is None else (row["size"], row["sha256"], row["created_at"])
    return _sha(["store-upload/1", org, ident, source])


def target(store: AuditStore, org: str, ident: str) -> str:
    with store._db.session(exclusive=False) as db:
        row = db.one(
            "SELECT size,sha256,created_at FROM store_uploads WHERE org=? AND id=?", (org, ident)
        )
    return stamp(org, ident, row)


def _refusal(key: Claim | KeyRow, code: int) -> str:
    owner = key.owner if isinstance(key, Claim) else key.claim
    return _sha(["store-rejection/1", key.key_hash, key.fingerprint, owner, key.ids[0], code])


def refused(key: KeyRow) -> bool:
    return (
        key.status is not None
        and key.status in _REJECTED
        and len(key.ids) == 3
        and key.ids[1] == "refused"
        and key.ids[2] == _refusal(key, key.status)
    )


@dataclass(frozen=True)
class Lease:
    store: AuditStore = field(repr=False)
    org: str
    upload_id: str
    size: int
    digest: str
    generation: int
    owner: str = field(repr=False)
    identity: str = field(repr=False)

    @property
    def key(self) -> tuple[str, str, str]:
        return self.org, _PREFIX + self.upload_id, _KEY

    def _condition(self, prefix: str = "k.") -> tuple[str, tuple[Any, ...]]:
        now = self.store.idempotency._now
        return (
            f"{prefix}org=? AND {prefix}principal=? AND {prefix}key_hash=? "
            f"AND {prefix}generation=? AND {prefix}claim=? AND {prefix}fingerprint=? "
            f"AND {prefix}result_kind=? AND {prefix}state='reserved' "
            f"AND {prefix}lease_until>{now} AND {prefix}expires_at>{now}",
            (*self.key, self.generation, self.owner, self.identity, _KIND),
        )

    def read(self) -> Read:
        where, params = self._condition()
        return Read(
            "SELECT u.id FROM store_uploads u JOIN idempotency_keys k ON k.org=u.org "
            f"WHERE {where} AND u.id=? AND u.size=? AND u.sha256=? AND {lifetime(self.store)}",
            (*params, self.upload_id, self.size, self.digest),
            lock=True,
        )

    def check(self, rows: Sequence[Mapping[str, Any]]) -> None:
        if len(rows) != 1 or rows[0]["id"] != self.upload_id:
            raise StoreBusy("row", "the upload changed during completion")

    def release(self) -> None:
        """Release only this attempt. A confirmed result or a successor always wins."""
        with suppress(Unavailable), repeatable(), self.store._db.unchained() as db:
            change = Update(
                "idempotency_keys",
                _IDENTITY,
                ("state", "lease_until"),
                ((*self.key, "released", 0),),
                where="state='reserved' AND claim=? AND generation=? AND fingerprint=?",
                where_params=(self.owner, self.generation, self.identity),
                guard=True,
            )
            db.commit_with([change], "")

    def settle(
        self,
        db: Session,
        claim: Claim | None,
        changes: Sequence[Write],
        refs: tuple[str, ...],
        status: int,
        check: Callable[[Sequence[Write]], None] | None = None,
    ) -> None:
        """The two rows share a table but have different keys. One guard owns every effect."""
        where, params = self._condition()
        spent = Update(
            "idempotency_keys", _IDENTITY, ("state", "status"), ((*self.key, "committed", status),)
        )
        if claim is not None:
            if claim.scope.org != self.org or claim.scope.principal == self.key[1]:
                raise ValueError("the request and upload must have distinct scoped keys")
            claim.status = status
            idempotency.commit_reserved(
                claim,
                db,
                [spent, *changes],
                result_ids=refs,
                required=Read(f"SELECT 1 FROM idempotency_keys k WHERE {where}", params),
                check=check,
            )
            return
        own, params = self._condition("")
        writes: list[Write] = [
            replace(spent, guard=True, where=own, where_params=params),
            *(replace(change, when=GUARD) for change in changes),
        ]
        if check is not None:
            check(writes)
        try:
            db.commit_with(writes, "")
        except StoreBusy:
            if not db.committed:
                raise
            # The driver confirmed COMMIT before the interruption. Its
            # guarded count, if present, already proves the exact owner.
        if db.fenced:
            raise StoreBusy("row")
        if db.counts is None:
            self._require_result(status)

    def _require_result(self, status: int) -> None:
        try:
            if self._confirmed("committed", status):
                return
        except Unavailable:
            # The bytes may already be spent. No automatic retry advice.
            raise PartlyDone("connection") from None
        raise PartlyDone("connection")

    def _confirmed(self, state: str, status: int | None) -> bool:
        row = self.store.idempotency.look_up(KeyScope(*self.key[:2]), _KEY)
        return bool(
            row
            and row.state == state
            and row.status == status
            and row.claim == self.owner
            and row.generation == self.generation
            and row.fingerprint == self.identity
            and row.result_kind == _KIND
        )

    def reject(self, claim: Claim | None, status: int) -> None:
        """Record only a fixed terminal refusal. A retry never repeats detector details."""
        if status not in _REJECTED:
            raise ValueError("expected a terminal upload refusal")
        refs = () if claim is None else (claim.ids[0], "refused", _refusal(claim, status))
        with self.store._db.unchained([self.read()]) as db:
            self.check(db.found[0])
            self.settle(db, claim, (), refs, status)


def reserve(store: AuditStore, org: str, ident: str, claim: Claim | None) -> Lease | None:
    """Reserve the immutable declared bytes. The upload lock ends before assembly."""
    if not issued(ident):
        return None
    reads = [
        Read(
            f"SELECT u.size,u.sha256,u.created_at,{_expires(store)} AS until_ms "
            f"FROM store_uploads u WHERE u.org=? AND u.id=? AND {lifetime(store)}",
            (org, ident),
            lock=True,
        ),
        observe(store, org, ident),
    ]
    with repeatable(), store._db.unchained(reads) as db:
        parent, (old,) = db.found
        if not parent or not available(old):
            return None
        row = parent[0]
        identity = stamp(org, ident, row)
        if claim is not None and (
            claim.scope.org != org or len(claim.ids) != 3 or claim.ids[1] != identity
        ):
            return None
        now = int(old["now"])
        generation = 0 if old["generation"] is None else int(old["generation"]) + 1
        lease = Lease(
            store,
            org,
            ident,
            int(row["size"]),
            row["sha256"],
            generation,
            idempotency.ids_claim(),
            identity,
        )
        end = min(now + LEASE_S * 1000, int(row["until_ms"]))
        if end <= now:
            return None
        values = (
            *lease.key,
            identity,
            _KIND,
            "reserved",
            generation,
            lease.owner,
            end,
            "",
            1,
            _KIND,
            None,
            now,
            now + int(idempotency.KEY_TTL_S * 1000),
        )
        # The parent lock orders every acquisition. A simultaneous release
        # can only shorten the preceding lease, never introduce a new owner.
        take = Insert(
            "idempotency_keys",
            idempotency.KEY_COLUMNS,
            (values,),
            "ON CONFLICT (org,principal,key_hash) DO UPDATE SET "
            "generation=excluded.generation, claim=excluded.claim, state=excluded.state, "
            "fingerprint=excluded.fingerprint, lease_until=excluded.lease_until, "
            "created_at=excluded.created_at, expires_at=excluded.expires_at "
            "WHERE idempotency_keys.state='released' OR (idempotency_keys.state='reserved' "
            "AND idempotency_keys.lease_until<=excluded.created_at)",
            guard=True,
        )
        db.commit_with([take], "")
        counts = db.counts
    if counts != [1] and not (counts is None and lease._confirmed("reserved", None)):
        raise StoreBusy("row")
    return lease


def commit(
    db: Session,
    claim: Claim | None,
    changes: Sequence[Write],
    refs: tuple[str, ...],
    lease: Lease | None,
    check: Callable[[Sequence[Write]], None] | None = None,
) -> None:
    if lease is not None:
        lease.settle(db, claim, changes, refs, 201, check)
    elif claim is None:
        if check is not None:
            check(changes)
        db.commit_with(changes, "")
    else:
        idempotency.commit_reserved(claim, db, changes, result_ids=refs, check=check)
