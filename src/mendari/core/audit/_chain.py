# SPDX-License-Identifier: Apache-2.0
"""The hash chain's writes: how an event is hashed (`_chain_hash`), and the one place events
are appended (`_append_many`), each bound to its row's organization (`_bound`)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from mendari.core import tenancy
from mendari.core.audit._base import _Base, _canonical, _now
from mendari.core.audit._schema import (
    _APPEND_BATCH,
    DEPLOYMENT_KINDS,
    ENGINE_SCHEMA,
    GENESIS,
    HASH_EPOCH,
    KEYS_CHAIN,
)
from mendari.core.db import Insert, Read, Write, keep_head
from mendari.core.db import Session as _Session
from mendari.core.db import chain_head as read_chain_head
from mendari.core.phi import key_id


class _Chain(_Base):
    def _bound(self, payload: Mapping[str, Any], org: str | None) -> dict[str, Any]:
        """A payload as chained: with the organization of the row it is about (`org`, which the
        caller read in the same transaction). Every kind but the deployment's names it
        (`_append_many` refuses one that does not)."""
        return {**payload, "org": org}

    @staticmethod
    def _chained(kind: str, payload: Any) -> tuple[str, Any]:
        """An event laid out to be chained later in its write, `(kind, payload)`, as a
        decision's record lists its events before the chain's lock (ADR-0033). Its kind is a
        literal at each call, as at `_append`'s and `_append_many`'s, so that every kind the
        code chains is read from its source (`tests/test_audit_fhir.py`,
        `tests/test_shipped.py`)."""
        return kind, payload

    def _epoch_reads(self) -> list[Read]:
        """What a site that hashes under the input hash key reads in its opening (ADR-0038):
        whether this database marked the key's epoch. A new input hash key starts an epoch: the
        first record hashed under a key id this database has not seen chains `input_hash.epoch`
        (the key id), once per key, whichever deployments share the database. Old hashes stay
        as they were, under the key id each names; hashes of two epochs never match, and
        nothing here tries. Nothing to read where this process remembered it, or hashes under
        no key. A decision's record decides the same from the read its lock carries
        (`_Decisions._write`)."""
        if not self.phi.hash_key:
            return []
        current = key_id(self.phi.hash_key)
        if self._hash_epoch == current:
            return []
        return [Read("SELECT name FROM settings WHERE name = ?", (HASH_EPOCH + current,))]

    def _epoch_marked(
        self, db: _Session, found: Sequence[Sequence[Mapping[str, Any]]]
    ) -> tuple[str | None, list[Write]]:
        """The epoch's mark, from what `_epoch_reads` read (`found`, its rows, or none): the
        key id for the caller to remember once it commits (None: already remembered), and the
        mark's write, with `input_hash.epoch` chained where the epoch is new. Under the lock
        nothing else writes the mark, so a conflict is an error that rolls the write back."""
        if not self.phi.hash_key:
            return None, []
        current = key_id(self.phi.hash_key)
        if not found:
            return None, []
        if found[0]:
            return current, []
        self._append(db, KEYS_CHAIN, "input_hash.epoch", {"key_id": current})
        return current, [Insert("settings", ("name", "value"), ((HASH_EPOCH + current, _now()),))]

    def _append(self, db: _Session, decision_id: str, event: str, payload: Any) -> None:
        self._append_many(db, event, [(decision_id, payload)])

    def _append_many(
        self, db: _Session, event: str, entries: Sequence[tuple[str, Any]]
    ) -> list[dict[str, Any]]:
        """Chain one kind of event on several decisions (`(decision_id, payload)`), in order:
        the chain N `_append`s would write, with one insert (per `_APPEND_BATCH` rows). The
        head is read once a transaction (`chain_head`) and kept after the insert (`keep_head`,
        ADR-0033), so a session that appends again reads nothing more: one round trip under the
        lock where N `_append`s took 2N. Each row's `prev_hash` is the row before's `hash`, so
        `verify()` holds only if `seq` follows the insert's order, as an identity column does.
        The events, as `_events_of` gives them.

        Each row names its writer, the version of the mark this engine writes (ADR-0028): the
        database refuses a row that names another (`core/db.py`, the fence), so a release
        migrated past while it runs chains nothing more (`WriterFenced`). Not hashed."""
        if not entries:
            return []
        listed = [(decision_id, event, payload) for decision_id, payload in entries]
        self._checked(db, listed)
        head, created_at = read_chain_head(db, "audit_events")
        rows = _linked(listed, head, created_at)
        chained: list[dict[str, Any]] = []
        writer = ENGINE_SCHEMA.version
        if db.converted:  # laid out, and written last by the session's write (ADR-0038)
            chained = [
                {
                    "seq": None,  # the write's, once it runs (`Session.stage`)
                    "decision_id": decision_id,
                    "event": kind,
                    "payload": json.loads(body),
                    "created_at": created,
                    "prev_hash": before,
                    "hash": digest,
                }
                for decision_id, kind, body, created, before, digest in rows
            ]
            db.stage("audit_events", _EVENT_COLUMNS, [(*row, writer) for row in rows], chained)
            keep_head(db, "audit_events", rows[-1][5], rows[-1][3])
            return chained
        for start in range(0, len(rows), _APPEND_BATCH):
            batch = rows[start : start + _APPEND_BATCH]
            marks = ", ".join("(?, ?, ?, ?, ?, ?, ?)" for _ in batch)
            written = db.all(
                "INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, "
                f"hash, writer) VALUES {marks} RETURNING seq",
                [value for row in batch for value in (*row, writer)],
            )
            seqs = sorted(int(row["seq"]) for row in written)
            for (decision_id, kind, body, created_at, before, digest), seq in zip(
                batch, seqs, strict=True
            ):
                chained.append(
                    {
                        "seq": seq,
                        "decision_id": decision_id,
                        "event": kind,
                        "payload": json.loads(body),
                        "created_at": created_at,
                        "prev_hash": before,
                        "hash": digest,
                    }
                )
        keep_head(db, "audit_events", rows[-1][5], created_at)
        return chained

    def _checked(self, db: _Session, entries: Sequence[tuple[str, str, Any]]) -> None:
        """What may be chained (`(decision_id, kind, payload)`) in `db`, refused before anything
        is: what `_chainable` refuses, and a session the chain's lock does not hold
        (`_held`)."""
        _chainable(entries)
        _held(db)


# The columns of a chained row of `audit_events`, in the order `_linked` lays them out, and its
# writer.
_EVENT_COLUMNS = ("decision_id", "event", "payload", "created_at", "prev_hash", "hash", "writer")


def _chainable(entries: Sequence[tuple[str, str, Any]]) -> None:
    """What may be chained of `entries` (`(decision_id, kind, payload)`), in any session,
    refused before anything is: a kind or a subject that holds the chain's separator, an event
    of any kind but the deployment's that does not name its organization (`_bound`), so a new
    kind cannot leave it out, and one that no leaf of the log could hold (ADR-0039, point 1: a
    subject, a kind or an organization past `MAX_ORG_BYTES` bytes of UTF-8 or holding U+0000,
    `tenancy.fits`), which would stop the log for good at it. A decision's record asks before the
    chain's lock, as it makes its events (`_Decisions._prepared`, ADR-0033)."""
    # A separator in either would let two different events hash alike (`_chain_hash`).
    if any(_SEPARATOR in event or _SEPARATOR in subject for subject, event, _ in entries):
        raise ValueError("an event's kind or subject never holds the chain's separator")
    for subject, event, payload in entries:
        if event not in DEPLOYMENT_KINDS and not (
            isinstance(payload, Mapping) and "org" in payload
        ):
            raise ValueError(f"a {event} event names its organization: chain it bound")
        org = payload.get("org") if isinstance(payload, Mapping) else None
        if not all(tenancy.fits(text) for text in (subject, event)) or not (
            org is None or (isinstance(org, str) and tenancy.fits(org))
        ):
            raise ValueError(
                "an event's subject, kind and organization are text of at most "
                f"{tenancy.MAX_ORG_BYTES} bytes of UTF-8, with no U+0000: a leaf of the log holds "
                "no other"
            )


def _held(db: _Session) -> None:
    """Refuse to chain in a session that is not exclusive (`db.Session.exclusive`): only the
    chain's lock keeps the head a writer read the head its insert follows."""
    if not db.exclusive:
        # Outside the chain's lock two writers read the same head and fork the chain.
        raise RuntimeError("the audit chain is appended to in an exclusive session only")


def _linked(
    entries: Sequence[tuple[str, str, Any]], head: str | None, created_at: str
) -> list[tuple[str, str, str, str, str, str]]:
    """Each of `entries` (`(decision_id, kind, payload)`) chained in order after `head` (None: an
    empty chain) at `created_at`, each payload made canonical (`_hashed`)."""
    return _hashed(
        [(subject, event, _canonical(payload)) for subject, event, payload in entries],
        head,
        created_at,
    )


def _hashed(
    entries: Sequence[tuple[str, str, str]], head: str | None, created_at: str
) -> list[tuple[str, str, str, str, str, str]]:
    """Each of `entries` (`(decision_id, kind, body)`, its body a payload's canonical text,
    `_canonical`) chained in order after `head` (None: an empty chain) at `created_at`: its
    subject, kind, body, time, `prev_hash` and `hash`, each row's `prev_hash` the row before's
    `hash`. Nothing here makes JSON: under the chain's lock a decision's record hashes the
    bodies it made before it (`_Decisions._write`, ADR-0033)."""
    prev = head or GENESIS
    rows = []
    for decision_id, event, body in entries:
        digest = _chain_hash(prev, decision_id, event, body, created_at)
        rows.append((decision_id, event, body, created_at, prev, digest))
        prev = digest
    return rows


# The fields are joined with US (\x1f), unescaped, so the join is unambiguous only while no
# field holds one: `prev` is 64 hex digits, `payload` canonical JSON (which escapes every control
# character), `created_at` an ISO time, and `decision_id` and `event` are refused with one by
# `_append_many` (`_SEPARATOR`). Every event already chained hashes as before: never change this.
_SEPARATOR = "\x1f"


def _chain_hash(prev: str, decision_id: str, event: str, payload: str, created_at: str) -> str:
    joined = _SEPARATOR.join((prev, decision_id, event, payload, created_at))
    return hashlib.sha256(joined.encode()).hexdigest()
