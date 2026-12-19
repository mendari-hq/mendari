# SPDX-License-Identifier: Apache-2.0
"""Erasure and retention: what a decision keeps apart from the chain (its sealed input, its
notes, a grading round's texts), erased on request or once older than the retention
period, each erasure chained."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

from mendari.core import clock, idempotency
from mendari.core.audit._base import _now, _scope
from mendari.core.audit._decisions import _decision_found, _decision_read, _held_input
from mendari.core.audit._replay import _Replays
from mendari.core.audit._schema import (
    ERASE_REASONS,
    PURGE_BATCH,
    RETENTION_CHAIN,
    SESSION_PURGE_BATCH,
    SYSTEM_ID,
)
from mendari.core.db import GUARD, Delete, Read, Update, Write
from mendari.core.db import Session as _Session
from mendari.core.idempotency import IdempotencyKeys
from mendari.core.recovery import records
from mendari.core.recovery.records import RESTORE_ID, Erasure
from mendari.errors import NoteError


def _before(days: int, at: datetime | None) -> str:
    """The exclusive UTC bound for all stored millisecond timestamps in a purge.

    Text comparison of '.123+00:00' and '.123000+00:00' would delete equality.
    Keep the writer's precision at a tick. Between ticks a stored value at the
    preceding millisecond really is older. Zero days includes the current tick.
    """
    instant = (at if at is not None else clock.utc_now()) - timedelta(days=days)
    if days == 0:
        instant += timedelta(milliseconds=1)
    if days and instant.microsecond % 1000:
        return instant.isoformat(timespec="microseconds")
    return instant.isoformat(timespec="milliseconds")


def _last_purge(db: _Session) -> dict[str, Any] | None:
    """The last purge's summary, with when it ran (None: none ever did), read in the caller's
    session."""
    row = db.one(
        "SELECT created_at, payload FROM audit_events WHERE decision_id = ? "
        "ORDER BY seq DESC LIMIT 1",
        (RETENTION_CHAIN,),
    )
    return None if row is None else {"at": row["created_at"], **json.loads(row["payload"])}


def _a_person(erased_by: str) -> None:
    """Refuse the name an erasure made again after a restore is chained under (ADR-0042)."""
    if erased_by.strip() == RESTORE_ID:
        raise NoteError(f"{RESTORE_ID} is Mendari's own name for an erasure made again: give yours")


# What erasing a note sets on its row (`notes`), in order after its id.
_ERASED = ("sealed", "erased_at", "erased_by")


class _Retention(_Replays):
    def erase_note(
        self, note_id: str, *, erased_by: str, reason: str, truncate: bool = True
    ) -> dict[str, Any]:
        """Erase a note (`mendari notes erase`): its row keeps its id, decision and when, and
        loses its text and salt, so the commitment chained on its event is noise from now on;
        `note.erased` is chained on its decision. Backups, the database's history and earlier
        exports still hold it (docs/deploying-with-phi.md). Another organization's note is
        refused as an unknown one is (through its decision, as `erase_input`). Then a SQLite
        store's log is truncated without waiting (`truncate_wal`), unless `truncate` is False:
        for a caller that makes that one attempt itself, to report it."""
        if reason not in ERASE_REASONS:
            raise NoteError(f"the reason is one of {ERASE_REASONS}")
        if not SYSTEM_ID.fullmatch(erased_by):
            raise NoteError("who erases is an identifier, such as an email address")
        _a_person(erased_by)
        scope, scoped = _scope()
        read = Read(
            "SELECT n.decision_id, n.sealed, d.org FROM notes n "
            f"LEFT JOIN decisions d ON d.id = n.decision_id WHERE n.id = ? AND {scope}",
            (note_id, *scoped),
        )
        # The note in the opening; its erasure and its event in one write sent with its COMMIT
        # (ADR-0038).
        with self._db.session(exclusive=True, reads=[read]) as db:
            row = db.found[0][0] if db.found[0] else None
            if row is None or row["sealed"] is None:
                raise NoteError(f"no note {note_id} to erase")
            erased_at = _now()
            erased = Update("notes", ("id",), _ERASED, ((note_id, None, erased_at, erased_by),))
            payload = {"note_id": note_id, "reason": reason, "erased_by": erased_by}
            chained = self._bound(payload, row["org"])
            self._append(db, row["decision_id"], "note.erased", chained)
            db.commit_with([erased], "")
        if truncate:
            self._db.truncate_wal(wait=False)
        return {**payload, "decision_id": row["decision_id"], "erased_at": erased_at}

    def purge_notes(self, older_than_days: int, *, _at: datetime | None = None) -> int:
        """Retention, with inputs (`purge`): erase notes older than N days, in batches of
        `PURGE_BATCH`, each chained with its `note.erased` events."""
        cutoff = _before(older_than_days, _at)
        retention = {"reason": "retention", "retention_days": older_than_days}
        total = 0
        while True:
            read = Read(
                "SELECT n.id, n.decision_id, d.org FROM notes n "
                "LEFT JOIN decisions d ON d.id = n.decision_id "
                "WHERE n.created_at < ? AND n.sealed IS NOT NULL "
                "ORDER BY n.created_at, n.id LIMIT ?",
                (cutoff, PURGE_BATCH),
            )
            # A batch in the opening; its erasure and its events in one write sent with its
            # COMMIT (ADR-0038).
            with self._db.session(exclusive=True, reads=[read]) as db:
                doomed = db.found[0]
                if not doomed:
                    return total
                at = _now()
                rows = tuple((row["id"], None, at, "retention") for row in doomed)
                gone = Update("notes", ("id",), _ERASED, rows)
                erased = [
                    (
                        row["decision_id"],
                        self._bound({"note_id": row["id"], **retention}, row["org"]),
                    )
                    for row in doomed
                ]
                self._append_many(db, "note.erased", erased)
                db.commit_with([gone], "")
            total += len(doomed)

    def erase_input(
        self, decision_id: str, *, erased_by: str, reason: str, truncate: bool = True
    ) -> dict[str, Any]:
        """Erase what one decision keeps apart from the chain, on request (`mendari phi erase`):
        its sealed input and evidence are deleted (`input.erased`) and its notes erased (one
        `note.erased` each), all chained with who and why. Its record and the chain are
        untouched, so `audit verify` still passes. What the chained record holds itself (an
        input kept under PHI mode `off`, with its answers' evidence) nothing erases without
        breaking the chain: `still_in_chain` says so, and retiring that database removes it
        (docs/deploying-with-phi.md). Backups, the database's history and earlier exports still
        hold what was erased. `truncate`: as `erase_note`'s."""
        if reason not in ERASE_REASONS:
            raise NoteError(f"the reason is one of {ERASE_REASONS}")
        if not erased_by.strip() or len(erased_by) > 200 or not erased_by.isprintable():
            raise NoteError("who erases is a name or identifier of at most 200 characters")
        _a_person(erased_by)
        claim = self.keyed("erase")
        kept_input = Read(
            "SELECT decision_id AS kept_input FROM decision_inputs WHERE decision_id = ?",
            (decision_id,),
        )
        reads = [
            _decision_read(self._db.kind, decision_id),
            Read(
                "SELECT id FROM notes WHERE decision_id = ? AND sealed IS NOT NULL "
                "ORDER BY created_at, id",
                (decision_id,),
            ),
            self.key_lookup(claim, kept_input),
        ]
        # The decision, its sealed input and its notes in the opening; the input's deletion,
        # the notes' erasure and their events in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            found, noted, inputs = db.found
            if claim is not None:
                claim.check_opening(inputs[0])
            item = _decision_found(db, found)
            if item is None:
                raise NoteError(f"no decision {decision_id}")
            in_chain = _held_input(item)
            kept = inputs[0]["kept_input"] if inputs else None
            notes = [row["id"] for row in noted]
            if kept is None and not notes:
                if in_chain:
                    raise NoteError(
                        f"decision {decision_id} keeps nothing apart from the chain: its chained "
                        "record holds its input and evidence, which only retiring the database "
                        "removes (docs/deploying-with-phi.md)"
                    )
                raise NoteError(f"decision {decision_id} keeps no input or note to erase")
            who = {"reason": reason, "erased_by": erased_by}
            org = item["org"]
            group = self._append_many(
                db,
                "note.erased",
                [(decision_id, self._bound({"note_id": note, **who}, org)) for note in notes],
            )
            if kept is not None:
                group.extend(
                    self._append_many(db, "input.erased", [(decision_id, self._bound(who, org))])
                )
            # The keyed answer and the erased note rows use the same immutable clock
            # reading. This works even for an input-only erasure with no note left.
            erased_at = group[0]["created_at"] if claim is not None else _now()
            answered = (
                decision_id,
                group[0]["prev_hash"],
                group[-1]["prev_hash"],
                group[-1]["hash"],
            )
            when = None if claim is None else GUARD
            writes: list[Write] = self.key_written(db, claim, answered)
            if kept is not None:
                writes.append(
                    Delete("decision_inputs", ("decision_id",), ((decision_id,),), when=when)
                )
            if notes:
                rows = tuple((note, None, erased_at, erased_by) for note in notes)
                writes.append(Update("notes", ("id",), _ERASED, rows, when=when))
            db.commit_with(writes, "")
            self.key_settled(db, claim, answered)
        if truncate:
            self._db.truncate_wal(wait=False)
        return {
            "decision_id": decision_id,
            "input": kept is not None,
            "notes": notes,
            **who,
            "erased_at": erased_at,
            "still_in_chain": in_chain,
        }

    def erase_again(self, lost: Sequence[Erasure]) -> int:
        """Make again erasures a restore undid (ADR-0042): of `lost` (inputs, notes and grading
        items, at most `PURGE_BATCH`), each still kept here, read again under the chain's lock,
        is erased as it first was, and chained under the same kind with the same reason or
        retention days. An erasure on request names `RESTORE_ID`. What is already gone is
        passed over, so a second run changes and chains nothing: how many it erased. A round's
        close is `WrittenStore.close_again`'s."""
        if len(lost) > PURGE_BATCH:
            raise ValueError(f"at most {PURGE_BATCH} erasures are made again at a time")
        named: dict[tuple[str, str], Erasure] = {(one.what, one.id): one for one in lost}

        def kept(what: str, columns: str, source: str, key: str) -> Read:
            ids = [one for kind, one in named if kind == what]
            marks = ", ".join("?" for _ in ids) or "NULL"
            return Read(
                f"SELECT {columns} FROM {source} WHERE {key} IN ({marks}) ORDER BY {key}",
                tuple(ids),
            )

        decisions = "LEFT JOIN decisions d ON d.id ="
        reads = [
            kept("input", "i.decision_id AS id, d.org", f"decision_inputs i {decisions} "
                 "i.decision_id", "i.decision_id"),
            kept("note", "n.id, n.sealed IS NOT NULL AS live, d.org", f"notes n {decisions} "
                 "n.decision_id", "n.id"),
            kept("written_item", "w.id, w.body IS NOT NULL AS live, w.org", "written_items w",
                 "w.id"),
        ]  # fmt: skip
        with self._db.session(exclusive=True, reads=reads) as db:
            inputs, notes, items = (
                [(named[what, str(row["id"])], row["org"]) for row in rows if row.get("live", True)]
                for what, rows in zip(("input", "note", "written_item"), db.found, strict=True)
            )
            if not (inputs or notes or items):
                return 0
            at = _now()

            def facts(one: Erasure) -> dict[str, Any]:
                if one.retention_days is not None:
                    return {"reason": "retention", "retention_days": one.retention_days}
                return {"reason": one.reason, "erased_by": RESTORE_ID}

            if notes:
                told = [(n.subject, self._bound({"note_id": n.id, **facts(n)}, org))
                        for n, org in notes]  # fmt: skip
                self._append_many(db, "note.erased", told)
            asked = [(i.subject, self._bound(facts(i), org))
                     for i, org in inputs if i.kind == records.INPUT_ERASED]  # fmt: skip
            self._append_many(db, "input.erased", asked)
            aged = [(i.subject, self._bound({"retention_days": i.retention_days}, org))
                    for i, org in inputs if i.kind == records.INPUT_PURGED]  # fmt: skip
            self._append_many(db, "input.purged", aged)
            rounds: dict[tuple[str, str, int | None], int] = {}
            for item, org in items:
                held = (item.round_id, str(org), item.retention_days)
                rounds[held] = rounds.get(held, 0) + 1
            cleared = [
                (
                    f"written:{round_id}",
                    self._bound(
                        {
                            "round": round_id,
                            "erased": count,
                            "reason": "retention",
                            "retention_days": days,
                        },
                        org,
                    ),
                )
                for (round_id, org, days), count in rounds.items()
            ]
            self._append_many(db, "written.erased", cleared)
            writes: list[Write] = []
            if inputs:
                gone = tuple((one.id,) for one, _ in inputs)
                writes.append(Delete("decision_inputs", ("decision_id",), gone))
            if notes:
                rows = tuple(
                    (one.id, None, at, RESTORE_ID if one.retention_days is None else "retention")
                    for one, _ in notes
                )
                writes.append(Update("notes", ("id",), _ERASED, rows))
            if items:
                emptied = tuple((one.id, None, at) for one, _ in items)
                writes.append(Update("written_items", ("id",), ("body", "erased_at"), emptied))
            db.commit_with(writes, "")
        return len(inputs) + len(notes) + len(items)

    def truncate_wal(self, *, wait: bool) -> bool | None:
        """Fold a SQLite store's write-ahead log into its file and cut it to nothing, so that
        the frames that brought in what an erasure removed leave the disk (`core/db.py`
        `truncate_wal`): True when it did, False when a reader or a writer kept it, None on
        Postgres (whose log is the installation's). Every erasure tries it without waiting and
        without failing (`erase_input`, `erase_note`, a grading round's close, the erase
        commands); `mendari phi purge` and the scheduled purge wait for it, holding off every
        other writer meanwhile, and say when it still could not complete. Nothing schedules
        a purge on SQLite: there a server retries what an attempt of its own left incomplete
        (`retry_wal`) until it completes, and otherwise the frames last until the next purge,
        or the store's last close, which folds the log and deletes it."""
        return self._db.truncate_wal(wait=wait)

    def retry_wal(self) -> bool | None:
        """The truncation an attempt on this store left incomplete, tried again without waiting
        and without failing (`core/db.py` `retry_wal`): True when it completed, False when a
        reader or a writer still kept it, None when nothing is held (or on Postgres). The
        server runs it on a schedule of its own (`server/wal_retry.py`)."""
        return self._db.retry_wal()

    def compact(self) -> bool:
        """Rebuild a SQLite store's file (`VACUUM`), then truncate its log, waiting: whether that
        completed (`mendari phi purge --compact`). Once, for a file written before writers
        required `secure_delete`, whose free pages can still hold what was erased. Refused on
        Postgres."""
        return self._db.compact()

    def purge(
        self, older_than_days: int, *, source: Literal["schedule", "command"]
    ) -> dict[str, Any]:
        """Retention (`mendari phi purge`, the scheduled purge): delete kept inputs and erase
        notes older than N days (0: all of them), each deletion chained, then chain a summary
        (`retention.purged`, under `RETENTION_CHAIN`), which `last_purge` reads back. Its callers
        then truncate a SQLite store's log (`truncate_wal`), which the summary does not chain."""
        at = clock.utc_now()
        inputs = self.purge_inputs(older_than_days, _at=at)
        notes = self.purge_notes(older_than_days, _at=at)
        written = self.purge_written(older_than_days, _at=at)
        keys = self.purge_keys()
        summary = {
            "retention_days": older_than_days,
            "inputs": inputs,
            "notes": notes,
            # Written outputs kept to grade (`purge_written`), counted only where there were any.
            **({"written": written} if written else {}),
            # Idempotency keys past their day (`purge_keys`), likewise.
            **({"idempotency_keys": keys} if keys else {}),
            "source": source,
        }
        with self._db.session(exclusive=True, reads=[]) as db:  # its event, its one write
            self._append(db, RETENTION_CHAIN, "retention.purged", summary)
        return summary

    def purge_access(self) -> int:
        """Delete expired sign-in, launch and claim rows and expired machine tokens, even if
        nobody signs in or issues another token: how many went.

        Housekeeping apart from `purge`, run after its summary is chained, so a failure here
        never hides a completed purge. Both tables use epoch seconds and their own expiry
        index, with one cutoff for the run. Each page's rows are locked before they are
        deleted by key, so none is renewed in between. One another transaction holds (a
        sign-in deletes the oldest ones itself) is passed over, never waited for: a short page
        therefore means that nothing else is free to remove. A page of each table commits at a
        time, outside the chain's lock."""
        now, removed = int(clock.epoch_s()), 0
        reads = [
            Read(
                "SELECT key_sha256 FROM smart_sessions WHERE expires_at <= ? "
                "ORDER BY expires_at LIMIT ?",
                (now, SESSION_PURGE_BATCH),
                lock=True,
                skip=True,
            ),
            Read(
                "SELECT token_sha256 FROM oauth_tokens WHERE expires_at <= ? "
                "ORDER BY expires_at LIMIT ?",
                (now, SESSION_PURGE_BATCH),
                lock=True,
                skip=True,
            ),
        ]
        while True:
            with self._db.unchained(reads) as db:
                sessions, tokens = (tuple(tuple(row.values()) for row in page) for page in db.found)
                gone: list[Write] = []
                if sessions:
                    gone.append(Delete("smart_sessions", ("key_sha256",), sessions))
                if tokens:
                    gone.append(Delete("oauth_tokens", ("token_sha256",), tokens))
                if gone:
                    db.commit_with(gone, "")
            removed += len(sessions) + len(tokens)
            if max(len(sessions), len(tokens)) < SESSION_PURGE_BATCH:
                return removed

    def purge_keys(self) -> int:
        """Delete the idempotency keys past their day (ADR-0037, section 2, point 8), in batches
        (`core/idempotency.py` `PURGE_BATCH`), each its own short transaction, never under the
        chain's lock: how many went."""
        keys, gone = IdempotencyKeys(self._db), 0
        while True:
            batch = keys.purge(batch=idempotency.PURGE_BATCH)
            gone += batch
            if batch < idempotency.PURGE_BATCH:
                return gone

    def last_purge(self) -> dict[str, Any] | None:
        """The last purge's summary (`purge`), with when it ran; None if none ever did."""
        with self._db.session(exclusive=False) as db:
            return _last_purge(db)

    def purge_written(self, older_than_days: int, *, _at: datetime | None = None) -> int:
        """Retention, with inputs and notes (`purge`): erase the written outputs a grading round
        still keeps (`written_items.body`: a text and its context) that are older than N days
        (0: all of them), a round at a time, each round's erasure chained (`written.erased`: the
        round, how many, never an item's text). Closing a round erases its texts at once
        (`core/written.py`); this is the backstop for a round left open. An item whose text is
        gone is no longer shown to its grader."""
        cutoff = _before(older_than_days, _at)
        total = 0
        while True:
            read = Read(
                "SELECT id, round_id, org FROM written_items WHERE created_at < ? "
                "AND body IS NOT NULL ORDER BY round_id, id LIMIT ?",
                (cutoff, PURGE_BATCH),
            )
            # A batch in the opening; its erasure and its events in one write sent with its
            # COMMIT (ADR-0038).
            with self._db.session(exclusive=True, reads=[read]) as db:
                doomed = db.found[0]
                if not doomed:
                    return total
                at = _now()
                rows = tuple((row["id"], None, at) for row in doomed)
                gone = Update("written_items", ("id",), ("body", "erased_at"), rows)
                by_round: dict[str, tuple[str, int]] = {}
                for row in doomed:
                    org, count = by_round.get(str(row["round_id"]), (str(row["org"]), 0))
                    by_round[str(row["round_id"])] = (org, count + 1)
                erased = [
                    (
                        f"written:{round_id}",
                        self._bound(
                            {
                                "round": round_id,
                                "erased": count,
                                "reason": "retention",
                                "retention_days": older_than_days,
                            },
                            org,
                        ),
                    )
                    for round_id, (org, count) in sorted(by_round.items())
                ]
                self._append_many(db, "written.erased", erased)
                db.commit_with([gone], "")
            total += len(doomed)

    def purge_inputs(self, older_than_days: int, *, _at: datetime | None = None) -> int:
        """Retention: delete kept (encrypted) inputs older than N days (0: all of them), in
        batches of `PURGE_BATCH`, each chained with its `input.purged` events; the chain is
        untouched. Notes have their own purge (`purge_notes`); `purge` runs both."""
        cutoff = _before(older_than_days, _at)
        purged = {"retention_days": older_than_days}
        total = 0
        while True:
            read = Read(
                "SELECT i.decision_id, d.org FROM decision_inputs i "
                "LEFT JOIN decisions d ON d.id = i.decision_id WHERE i.created_at < ? "
                "ORDER BY i.created_at, i.decision_id LIMIT ?",
                (cutoff, PURGE_BATCH),
            )
            # A batch in the opening; its deletion and its events in one write sent with its
            # COMMIT (ADR-0038).
            with self._db.session(exclusive=True, reads=[read]) as db:
                rows = db.found[0]
                doomed = [row["decision_id"] for row in rows]
                if not doomed:
                    return total
                gone = Delete("decision_inputs", ("decision_id",), tuple((d,) for d in doomed))
                self._append_many(
                    db,
                    "input.purged",
                    [
                        (
                            row["decision_id"],
                            self._bound(purged, row["org"]),
                        )
                        for row in rows
                    ],
                )
                db.commit_with([gone], "")
            total += len(doomed)
