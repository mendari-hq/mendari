# SPDX-License-Identifier: Apache-2.0
"""The hash chain's writes: how an event is hashed (`_chain_hash`), and the one place events
are appended (`_append_many`), each bound to its row's organization (`_bound`)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from mendari.core.audit._base import _Base, _canonical, _now
from mendari.core.audit._schema import (
    _APPEND_BATCH,
    DEPLOYMENT_KINDS,
    ENGINE_SCHEMA,
    GENESIS,
    HASH_EPOCH,
    KEYS_CHAIN,
)
from mendari.core.db import Session as _Session
from mendari.core.phi import key_id


class _Chain(_Base):
    def _bound(self, payload: Mapping[str, Any], org: str | None) -> dict[str, Any]:
        """A payload as chained: with the organization of the row it is about (`org`, which the
        caller read in the same transaction). Every kind but the deployment's names it
        (`_append_many` refuses one that does not)."""
        return {**payload, "org": org}

    def _mark_hash_epoch(self, db: _Session) -> str | None:
        """A new input hash key starts an epoch: the first record hashed under a key id this
        database has not seen chains `input_hash.epoch` (the key id), once per key, whichever
        deployments share the database. Old hashes stay as they were, under the key id each
        names; hashes of two epochs never match, and nothing here tries. The key id, for the
        caller to remember once its transaction commits (None: already remembered)."""
        current = key_id(self.phi.hash_key)
        if self._hash_epoch == current:
            return None
        added = db.all(
            "INSERT INTO settings (name, value) VALUES (?, ?) ON CONFLICT (name) DO NOTHING "
            "RETURNING name",
            (HASH_EPOCH + current, _now()),
        )
        if added:
            self._append(db, KEYS_CHAIN, "input_hash.epoch", {"key_id": current})
        return current

    def _append(self, db: _Session, decision_id: str, event: str, payload: Any) -> None:
        self._append_many(db, event, [(decision_id, payload)])

    def _append_many(
        self, db: _Session, event: str, entries: Sequence[tuple[str, Any]]
    ) -> list[dict[str, Any]]:
        """Chain one kind of event on several decisions (`(decision_id, payload)`), in order:
        the chain N `_append`s would write, with one read of its head and one insert (per
        `_APPEND_BATCH` rows), so 2 round trips under the lock instead of 2N. Each row's
        `prev_hash` is the row before's `hash`, so `verify()` holds only if `seq` follows the
        insert's order, as an identity column does. The events, as `_events_of` gives them.

        Every kind but the deployment's names its organization (`_bound`): a writer that
        forgets is refused here, before anything is chained, so a new kind cannot leave it out.
        So is a session that is not exclusive (`db.Session.exclusive`): only the chain's lock
        keeps the head read here the head the insert follows.

        Each row names its writer, the version of the mark this engine writes (ADR-0028): the
        database refuses a row that names another (`core/db.py`, the fence), so a release
        migrated past while it runs chains nothing more (`WriterFenced`). Not hashed."""
        if not entries:
            return []
        # A separator in either would let two different events hash alike (`_chain_hash`).
        if _SEPARATOR in event or any(_SEPARATOR in decision_id for decision_id, _ in entries):
            raise ValueError("an event's kind or subject never holds the chain's separator")
        if not db.exclusive:
            # Outside the chain's lock two writers read the same head and fork the chain.
            raise RuntimeError("the audit chain is appended to in an exclusive session only")
        if event not in DEPLOYMENT_KINDS:
            for _, payload in entries:
                if not (isinstance(payload, Mapping) and "org" in payload):
                    raise ValueError(f"a {event} event names its organization: chain it bound")
        last = db.one("SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")
        prev = last["hash"] if last else GENESIS
        rows = []
        for decision_id, payload in entries:
            created_at = _now()
            body = _canonical(payload)
            digest = _chain_hash(prev, decision_id, event, body, created_at)
            rows.append((decision_id, event, body, created_at, prev, digest))
            prev = digest
        chained = []
        writer = ENGINE_SCHEMA.version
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
        return chained


# The fields are joined with US (\x1f), unescaped, so the join is unambiguous only while no
# field holds one: `prev` is 64 hex digits, `payload` canonical JSON (which escapes every control
# character), `created_at` an ISO time, and `decision_id` and `event` are refused with one by
# `_append_many` (`_SEPARATOR`). Every event already chained hashes as before: never change this.
_SEPARATOR = "\x1f"


def _chain_hash(prev: str, decision_id: str, event: str, payload: str, created_at: str) -> str:
    joined = _SEPARATOR.join((prev, decision_id, event, payload, created_at))
    return hashlib.sha256(joined.encode()).hexdigest()
