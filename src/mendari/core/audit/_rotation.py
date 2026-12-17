# SPDX-License-Identifier: Apache-2.0
"""PHI key rotation: re-sealing under the current key what is sealed under another
(`rotate_phi`), and the read-only proof that the current key alone opens everything
(`phi_check`)."""

from __future__ import annotations

import base64
import binascii
import json
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from mendari.core.audit._base import _now, _record
from mendari.core.audit._chain import _Chain
from mendari.core.audit._notes import _commitment
from mendari.core.audit._schema import (
    CHECK_FAILURES_SHOWN,
    KEYS_CHAIN,
    RETIRED,
    ROTATE_BATCH,
    ROTATION_TARGET,
)
from mendari.core.db import (
    LOCK_WRITE_BYTES,
    RESEAL_SPARE_BYTES,
    Insert,
    Read,
    Update,
    Write,
    param_bytes,
)
from mendari.core.db import Session as _Session
from mendari.core.phi import PhiPolicy, Sealed, key_id, token_key
from mendari.errors import MendariError, Unavailable

# A value to re-seal: its row as read, its new values (its sealed columns', in order) and the
# key ids its old values were opened with.
_Change = tuple[Mapping[str, Any], tuple[Any, ...], Sequence[str]]
# What a part's write may send beside its values: its chained event and its keys' marks.
_PART_SPARE_BYTES = RESEAL_SPARE_BYTES


def _parts(changes: Sequence[_Change], key: str) -> Iterator[list[_Change]]:
    """A page of re-sealed values in parts each one write may send (`LOCK_WRITE_BYTES`, with
    `_PART_SPARE_BYTES` for its event and marks), in order, one value at least: a value over
    the bound alone is a part of its own, rotated alone rather than stalling the rotation
    (notes/plans/e3-completion.md, section 2.8; its site is listed in `LOCK_EXEMPTIONS` where a
    value can pass the bound). A change is sized as its write sends it: the row's `key` and its
    new values, not the old values it was read with."""
    part: list[_Change] = []
    held = 0
    for change in changes:
        row, values, _ = change
        size = param_bytes(row[key]) + sum(param_bytes(value) for value in values)
        if part and held + size > LOCK_WRITE_BYTES - _PART_SPARE_BYTES:
            yield part
            part, held = [], 0
        part.append(change)
        held += size
    if part:
        yield part


def _reseal_reads(
    table: str, key: str, columns: tuple[str, ...], part: Sequence[_Change], to: str
) -> list[Read]:
    """A part's opening (ADR-0038, section 2.3): its rows' sealed columns, locked (`NOWAIT`),
    and the marks of the keys its values were opened with, other than `to`, where any."""
    ids = tuple(row[key] for row, _, _ in part)
    reads = [
        Read(
            f"SELECT {key}, {', '.join(columns)} FROM {table} "
            f"WHERE {key} IN ({', '.join('?' for _ in ids)})",
            ids,
            lock=True,
        )
    ]
    keys = tuple(sorted({RETIRED + by for _, _, froms in part for by in froms if by != to}))
    if keys:
        marks = ", ".join("?" for _ in keys)
        reads.append(Read(f"SELECT name FROM settings WHERE name IN ({marks})", keys))
    return reads


def _still(
    db: _Session, key: str, columns: tuple[str, ...], part: Sequence[_Change], *, keys: bool
) -> tuple[list[_Change], set[str]]:
    """The values of a part whose rows the opening found as they were read (the rows locked
    from then to its commit, so the write needs no compare-and-set), and the marks it found
    (`keys`: it read some)."""
    found = {row[key]: row for row in db.found[0]}
    still = [
        change
        for change in part
        if change[0][key] in found
        and all(found[change[0][key]][column] == change[0][column] for column in columns)
    ]
    marked = {str(row["name"]) for row in db.found[1]} if keys else set()
    return still, marked


class _Rotation(_Chain):
    # -- key rotation (LP-09) -------------------------------------------------------------
    # The PHI key: `rotate_phi` re-seals under the current key what is sealed under another
    # (kept inputs, their details, notes); `phi_check` proves, read-only, that everything opens
    # with the current key alone before the read keys are dropped. Chained records are never
    # touched. The input hash key needs no rotation: each hash names its key (`_epoch_marked`).

    def rotate_phi(self, *, to: str, batch: int = ROTATE_BATCH) -> dict[str, Any]:
        """Re-seal under the current PHI key every kept input, its details and every note sealed
        under another key (`mendari phi rotate`). `to` is the current key's id, as the operator
        read it off `/api/health` (`phi_keys.current`): a run whose key is another refuses, and so
        does one to a key an earlier rotation retired. Values are read in pages by
        id, opened with the ring and re-sealed outside the chain lock, then written in parts
        (`_parts`), each a short exclusive session whose opening locks its rows (`NOWAIT`,
        ADR-0038) and compares them with what was read: only a value still as read is changed,
        in one write sent with its COMMIT that chains one `phi.rotated` with what it changed; the
        keys values moved off are marked retired in that write, so nothing seals with them here
        again. A row another transaction holds ends the run at once with `StoreBusy` (`row`),
        never waited for, and nothing retries it here. An interrupted or refused run is run
        again: what is done stays done. A value no key opens is left as it is and listed in
        `unopenable` (a missing read key, or a value to erase)."""
        if self.phi.mode != "encrypt":
            raise MendariError("a PHI key rotation runs under MENDARI_PHI_MODE=encrypt")
        if batch < 1:
            raise MendariError("a batch is 1 value or more")
        current = key_id(self.phi.key)
        if to != current:
            raise MendariError(
                f"this run's MENDARI_PHI_KEY is key {current}, not {to}: run with the key the "
                "deployment seals with (its id is phi_keys.current in /api/health)"
            )
        if not self.protected:
            raise MendariError("this database was never kept under PHI mode hash or encrypt")
        # An unchained transaction (ADR-0038, point 5, release N+1): whether the key was
        # retired, and the target's row, locked, in the opening; the target set as its last
        # step, sent with its COMMIT.
        reads = [
            Read("SELECT name FROM settings WHERE name = ?", (RETIRED + to,)),
            Read("SELECT value FROM settings WHERE name = ?", (ROTATION_TARGET,), lock=True),
        ]
        with self._db.unchained(reads) as db:
            retired, _target = db.found
            if retired:
                raise MendariError(
                    f"key {to} was retired by an earlier rotation: make a new key and rotate to "
                    "it (docs/deploying-with-phi.md, Rotating the keys)"
                )
            db.commit_with(
                [
                    Insert(
                        "settings",
                        ("name", "value"),
                        ((ROTATION_TARGET, to),),
                        "ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                    )
                ],
                "",
            )
        summary: dict[str, Any] = {
            "to": to,
            "inputs": 0,
            "details": 0,
            "notes": 0,
            "batches": 0,
            "from": Counter(),
            "unopenable": [],
        }
        prefix = f"v2:{to}:"
        self._rotate_inputs(prefix, batch, summary)
        self._rotate_notes(prefix, batch, summary)
        self._rotate_datasets(prefix, batch, summary)
        self._rotate_connections(prefix, batch, summary)
        self._rotate_written(prefix, batch, summary)
        return {**summary, "from": dict(summary["from"])}

    def _rotate_inputs(self, prefix: str, batch: int, summary: dict[str, Any]) -> None:
        after = ""
        while True:
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    "SELECT decision_id, ciphertext, details FROM decision_inputs "
                    "WHERE decision_id > ? AND (substr(ciphertext, 1, 20) <> ? "
                    "OR (details IS NOT NULL AND substr(details, 1, 20) <> ?)) "
                    "ORDER BY decision_id LIMIT ?",
                    (after, prefix, prefix, batch),
                )
            if not rows:
                return
            after = rows[-1]["decision_id"]
            changes: list[Any] = []
            for row in rows:
                decision_id = row["decision_id"]
                try:
                    value, opened = self.phi.open("input", row["ciphertext"], decision_id)
                    froms = [opened]
                    details = None
                    if row["details"] is not None:
                        evidence, by = self.phi.open("details", row["details"], decision_id)
                        details = self.phi.seal("details", evidence, decision_id)
                        froms.append(by)
                except Unavailable:
                    raise
                except MendariError:
                    summary["unopenable"].append(
                        {"kind": "input", "id": decision_id, "key": token_key(row["ciphertext"])}
                    )
                    continue
                cipher = self.phi.seal("input", value, decision_id)
                changes.append((row, cipher, details, froms))
            if changes:
                self._apply_inputs(changes, summary)

    def _apply_inputs(self, changes: list[Any], summary: dict[str, Any]) -> None:
        """A page of re-sealed inputs, a part at a time (`_parts`): each part's rows locked in its
        opening (`NOWAIT`), compared there with what was read, and the new values of those still
        as read written with the part's `phi.rotated` in one write sent with its COMMIT
        (ADR-0038)."""
        columns = ("ciphertext", "details")
        to = summary["to"]
        for part in _parts(
            [(row, (cipher, details), froms) for row, cipher, details, froms in changes],
            "decision_id",
        ):
            reads = _reseal_reads("decision_inputs", "decision_id", columns, part, to)
            with self._db.session(exclusive=True, reads=reads) as db:
                # Neither erased, purged nor re-sealed since it was read.
                still, marked = _still(db, "decision_id", columns, part, keys=len(reads) > 1)
                if not still:
                    continue
                inputs = len(still)
                details = sum(values[1] is not None for _, values, _ in still)
                rows = tuple((row["decision_id"], *values) for row, values, _ in still)
                written = Update("decision_inputs", ("decision_id",), columns, rows)
                moved, marks = self._chain_rotation(
                    db, still, to, marked, inputs=inputs, details=details
                )
                db.commit_with([written, *marks], "")
            summary["inputs"] += inputs
            summary["details"] += details
            summary["from"].update(moved)
            summary["batches"] += 1

    def _rotate_notes(self, prefix: str, batch: int, summary: dict[str, Any]) -> None:
        after = ""
        while True:
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    "SELECT id, decision_id, sealed FROM notes WHERE id > ? AND sealed IS NOT NULL "
                    "AND substr(sealed, 1, 1) <> '{' AND substr(sealed, 1, 20) <> ? "
                    "ORDER BY id LIMIT ?",
                    (after, prefix, batch),
                )
            if not rows:
                return
            after = rows[-1]["id"]
            changes: list[_Change] = []
            for row in rows:
                try:
                    body, opened = self.phi.open(
                        "note", row["sealed"], row["id"], row["decision_id"]
                    )
                except Unavailable:
                    raise
                except MendariError:
                    summary["unopenable"].append(
                        {"kind": "note", "id": row["id"], "key": token_key(row["sealed"])}
                    )
                    continue
                sealed = self.phi.seal("note", body, row["id"], row["decision_id"])
                changes.append((row, (sealed,), (opened,)))
            if not changes:
                continue
            to = summary["to"]
            for part in _parts(changes, "id"):
                reads = _reseal_reads("notes", "id", ("sealed",), part, to)
                with self._db.session(exclusive=True, reads=reads) as db:
                    # Neither erased nor re-sealed since it was read.
                    still, marked = _still(db, "id", ("sealed",), part, keys=len(reads) > 1)
                    if not still:
                        continue
                    rows = tuple((row["id"], *values) for row, values, _ in still)
                    written = Update("notes", ("id",), ("sealed",), rows)
                    moved, marks = self._chain_rotation(db, still, to, marked, notes=len(still))
                    db.commit_with([written, *marks], "")
                summary["notes"] += len(still)
                summary["from"].update(moved)
                summary["batches"] += 1

    def _rotate_datasets(self, prefix: str, batch: int, summary: dict[str, Any]) -> None:
        """An agent store's datasets sealed under another key (LP-20g), re-sealed as notes are."""
        after = ""
        while True:
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    "SELECT id, data FROM store_datasets WHERE id > ? AND sealed = 1 "
                    "AND substr(data, 1, 20) <> ? ORDER BY id LIMIT ?",
                    (after, prefix, batch),
                )
            if not rows:
                return
            after = rows[-1]["id"]
            changes: list[_Change] = []
            for row in rows:
                try:
                    text, opened = self.phi.open("dataset", row["data"], row["id"])
                except Unavailable:
                    raise
                except MendariError:
                    summary["unopenable"].append(
                        {"kind": "dataset", "id": row["id"], "key": token_key(row["data"])}
                    )
                    continue
                changes.append((row, (self.phi.seal("dataset", text, row["id"]),), (opened,)))
            if not changes:
                continue
            to = summary["to"]
            for part in _parts(changes, "id"):
                reads = _reseal_reads("store_datasets", "id", ("data",), part, to)
                with self._db.session(exclusive=True, reads=reads) as db:
                    still, marked = _still(db, "id", ("data",), part, keys=len(reads) > 1)
                    if not still:
                        continue
                    rows = tuple((row["id"], *values) for row, values, _ in still)
                    written = Update("store_datasets", ("id",), ("data",), rows)
                    moved, marks = self._chain_rotation(db, still, to, marked, datasets=len(still))
                    db.commit_with([written, *marks], "")
                summary["datasets"] = summary.get("datasets", 0) + len(still)
                summary["from"].update(moved)
                summary["batches"] += 1

    def _rotate_connections(self, prefix: str, batch: int, summary: dict[str, Any]) -> None:
        """Agents' connection tokens sealed under another key (ADR-0021), re-sealed as notes
        are: each bound to its row, its organization and its agent, as it was."""
        after = ""
        while True:
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    "SELECT id, org, agent_id, token FROM agent_connections WHERE id > ? "
                    "AND token IS NOT NULL AND substr(token, 1, 20) <> ? ORDER BY id LIMIT ?",
                    (after, prefix, batch),
                )
            if not rows:
                return
            after = rows[-1]["id"]
            changes: list[_Change] = []
            for row in rows:
                ids = (str(row["id"]), str(row["org"]), str(row["agent_id"]))
                try:
                    token, opened = self.phi.open("connection", row["token"], *ids)
                except Unavailable:
                    raise
                except MendariError:
                    summary["unopenable"].append(
                        {"kind": "connection", "id": row["id"], "key": token_key(row["token"])}
                    )
                    continue
                changes.append((row, (self.phi.seal("connection", token, *ids),), (opened,)))
            if not changes:
                continue
            to = summary["to"]
            for part in _parts(changes, "id"):
                reads = _reseal_reads("agent_connections", "id", ("token",), part, to)
                with self._db.session(exclusive=True, reads=reads) as db:
                    # Neither replaced nor cleared since it was read.
                    still, marked = _still(db, "id", ("token",), part, keys=len(reads) > 1)
                    if not still:
                        continue
                    rows = tuple((row["id"], *values) for row, values, _ in still)
                    written = Update("agent_connections", ("id",), ("token",), rows)
                    moved, marks = self._chain_rotation(
                        db, still, to, marked, connections=len(still)
                    )
                    db.commit_with([written, *marks], "")
                summary["connections"] = summary.get("connections", 0) + len(still)
                summary["from"].update(moved)
                summary["batches"] += 1

    def _rotate_written(self, prefix: str, batch: int, summary: dict[str, Any]) -> None:
        """Written outputs a grading round keeps, sealed under another key (ADR-0025), re-sealed
        as notes are: each bound to its item row's id, as it was."""
        after = ""
        while True:
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    "SELECT id, body FROM written_items WHERE id > ? AND sealed = 1 "
                    "AND body IS NOT NULL AND substr(body, 1, 20) <> ? ORDER BY id LIMIT ?",
                    (after, prefix, batch),
                )
            if not rows:
                return
            after = rows[-1]["id"]
            changes: list[_Change] = []
            for row in rows:
                try:
                    body, opened = self.phi.open("written", row["body"], row["id"])
                except Unavailable:
                    raise
                except MendariError:
                    summary["unopenable"].append(
                        {"kind": "written", "id": row["id"], "key": token_key(row["body"])}
                    )
                    continue
                changes.append((row, (self.phi.seal("written", body, row["id"]),), (opened,)))
            if not changes:
                continue
            to = summary["to"]
            for part in _parts(changes, "id"):
                reads = _reseal_reads("written_items", "id", ("body",), part, to)
                with self._db.session(exclusive=True, reads=reads) as db:
                    # Neither erased nor re-sealed since it was read.
                    still, marked = _still(db, "id", ("body",), part, keys=len(reads) > 1)
                    if not still:
                        continue
                    rows = tuple((row["id"], *values) for row, values, _ in still)
                    resealed = Update("written_items", ("id",), ("body",), rows)
                    moved, marks = self._chain_rotation(db, still, to, marked, written=len(still))
                    db.commit_with([resealed, *marks], "")
                summary["written"] = summary.get("written", 0) + len(still)
                summary["from"].update(moved)
                summary["batches"] += 1

    def _chain_rotation(
        self,
        db: _Session,
        still: Sequence[_Change],
        to: str,
        marked: set[str],
        *,
        inputs: int = 0,
        details: int = 0,
        notes: int = 0,
        datasets: int = 0,
        connections: int = 0,
        written: int = 0,
    ) -> tuple[Counter[str], list[Write]]:
        """One part's chained event (`phi.rotated`: key ids and counts, never a key), from the
        values re-sealed (`still`); the keys it moved values off, and the marks of those retired
        that the opening did not find marked (`marked`), each a `settings` row whose first value
        stays, written with the part."""
        moved: Counter[str] = Counter(by for _, _, froms in still for by in froms)
        retired = [(RETIRED + key, _now()) for key in moved if key != to]
        fresh = tuple(row for row in retired if row[0] not in marked)
        marks: list[Write] = [Insert("settings", ("name", "value"), fresh)] if fresh else []
        payload = {
            "to": to,
            "from": dict(sorted(moved.items())),
            "inputs": inputs,
            "details": details,
            "notes": notes,
            **({"datasets": datasets} if datasets else {}),
            **({"connections": connections} if connections else {}),
            **({"written": written} if written else {}),
        }
        self._append(db, KEYS_CHAIN, "phi.rotated", payload)
        return moved, marks

    def phi_check(self, *, batch: int = 500) -> dict[str, Any]:
        """Reads only (`mendari phi rotate --check`, on a store opened with `marks=False`): whether
        every sealed value opens with the current key alone, as dropping the read keys
        requires. Counts sealed values by the key each names (`invalid`: a value that names
        none), with the newest under each other key; opens every kept input, its details and
        every note with the current key only; recomputes the input hash of each record
        hashed under the current hash key, and checks each note against the commitment its
        event chained. Lists the input hash epochs (key id, first and last decision, how
        many). `ready` only when everything opened and matched. A positive `batch` is
        an upper bound, further limited by `ROTATE_BATCH` and the encoded byte budget."""
        batch = _check_batch(batch)
        with self._db.snapshot(long=True) as db:
            return self._survey(db, batch)

    def _survey(self, db: _Session, batch: int) -> dict[str, Any]:
        """One cut for both passes over notes, the row sizes and contents, and the key marks."""
        alone = self.phi.current_only()
        current = key_id(self.phi.key) if self.phi.key else None
        hash_now = key_id(self.phi.hash_key) if self.phi.hash_key else None
        by_key: dict[str, Counter[str]] = {"inputs": Counter(), "notes": Counter()}
        newest: dict[str, str] = {}
        failures = 0
        failed: list[dict[str, str]] = []

        def failure(kind: str, name: str, why: str) -> None:
            nonlocal failures
            failures += 1
            if len(failed) < CHECK_FAILURES_SHOWN:
                failed.append({"kind": kind, "id": name, "key": why})

        def seen(kind: str, token: str, created_at: str) -> str:
            named = token_key(token)
            by_key[kind][named] += 1
            if named != current:
                newest[named] = max(newest.get(named, ""), str(created_at))
            return named

        def check_input(row: Mapping[str, Any]) -> None:
            decision_id = row["decision_id"]
            named = seen("inputs", row["ciphertext"], row["created_at"])
            try:
                value, _ = alone.open("input", row["ciphertext"], decision_id)
                if row["details"] is not None:
                    seen("inputs", row["details"], row["created_at"])
                    alone.open("details", row["details"], decision_id)
            except Unavailable:
                raise
            except MendariError:
                failure("input", decision_id, named)
                return
            hashed = str(_record(row["record"] or "{}").get("input_hash") or "")
            under_current = bool(hash_now) and hashed.startswith(f"hmac-sha256:{hash_now}:")
            if under_current and hashed != self.phi.input_hash(value):
                failure("input", decision_id, "input_hash")

        record = "(SELECT d.record FROM decisions d WHERE d.id = i.decision_id)"
        for page in _check_pages(
            db,
            batch,
            "decision_inputs i",
            f"i.decision_id, i.created_at, i.ciphertext, i.details, {record} AS record",
            "TRUE",
            ("i.ciphertext", "i.details", record),
            key="i.decision_id",
        ):
            for row in page:
                check_input(row)
            del row, page

        # The verdicts of references can change all the way to the end of the chain.
        # Count and sample once per kept note, in id order, including unreferenced notes.
        mismatches = _note_mismatches(db, batch, alone)
        for page in _sealed_notes(db, batch):
            for row in page:
                named = seen("notes", row["sealed"], row["created_at"])
                try:
                    opened = _open_note(alone, row)
                except Unavailable:
                    raise
                except MendariError:
                    failure("note", row["id"], named)
                    continue
                word, bit = _note_bit(row["place"])
                if opened is None or mismatches.get(word, 0) & bit:
                    failure("note", row["id"], "commitment")
                del opened
            del row, page
        del mismatches

        # These optional families previously had no ORDER BY. Keep their scan order,
        # including for the first failures, and omit a family without any sealed value.
        for kind, table, fields, where, column in _OTHER_VALUES:
            for page in _check_pages(db, batch, table, fields, where, (column,), key=None):
                group = "written" if kind == "written" else kind + "s"
                by_key.setdefault(group, Counter())
                for row in page:
                    ids: tuple[str, ...]
                    if kind == "connection":
                        when = row["token_set_at"] or ""
                        ids = (str(row["id"]), str(row["org"]), str(row["agent_id"]))
                    else:
                        when = row["created_at"]
                        ids = (row["id"],)
                    named = seen(group, row[column], when)
                    try:
                        alone.open(kind, row[column], *ids)
                    except Unavailable:
                        raise
                    except MendariError:
                        failure(kind, row["id"], named)
                del row, page

        # Only marks in this ring can affect this answer.
        ring = sorted(self.phi.ring_ids)
        retired: set[str] = set()
        for start in range(0, len(ring), batch):
            names = tuple(RETIRED + name for name in ring[start : start + batch])
            marks = ", ".join("?" for _ in names)
            retired.update(
                str(row["name"])[len(RETIRED) :]
                for row in db.all(f"SELECT name FROM settings WHERE name IN ({marks})", names)
            )
        read = [name for name in ring if name != current]
        return {
            "current": current,
            "read": read,
            # A read key no rotation moved values off is not retired: a deployment that still
            # seals with it (built before the swap) would go on doing so; delete those first.
            "read_not_retired": [key for key in read if key not in retired],
            "current_retired": current in retired,
            "by_key": {kind: dict(sorted(counts.items())) for kind, counts in by_key.items()},
            "newest_not_current": dict(sorted(newest.items())),
            "failures": failures,
            "failed": failed,
            "hash_epochs": self._hash_epochs(batch, db=db),
            "ready": not failures and current not in retired,
        }

    def _hash_epochs(self, batch: int, *, db: _Session | None = None) -> dict[str, dict[str, Any]]:
        """Each input hash key id the records name (`sha256`: unkeyed), with how many decisions
        and the first and last one's time."""
        if db is None:
            with self._db.snapshot(long=True) as snapshot:
                return self._hash_epochs(_check_batch(batch), db=snapshot)
        epochs: dict[str, dict[str, Any]] = {}
        for page in _check_pages(db, batch, "decisions", "created_at, record", "TRUE", ("record",)):
            for row in page:
                hashed = str(_record(row["record"]).get("input_hash") or "")
                named = hashed.split(":")[1] if hashed.startswith("hmac-sha256:") else "sha256"
                epoch = epochs.setdefault(named, {"decisions": 0, "first": None, "last": None})
                epoch["decisions"] += 1
                when = str(row["created_at"])
                epoch["first"] = min(filter(None, (epoch["first"], when)))
                epoch["last"] = max(filter(None, (epoch["last"], when)))
            del row, page
        return epochs


# A read bound, independent of the writer's lock budget. An oversized row travels alone.
_CHECK_BYTES = 1024 * 1024
_OTHER_VALUES: tuple[tuple[Sealed, str, str, str, str], ...] = (
    ("dataset", "store_datasets", "id, created_at, data", "sealed = 1", "data"),
    (
        "connection",
        "agent_connections",
        "id, org, agent_id, token, token_set_at",
        "token IS NOT NULL",
        "token",
    ),
    ("written", "written_items", "id, created_at, body", "sealed = 1 AND body IS NOT NULL", "body"),
)


def _check_batch(batch: int) -> int:
    if not isinstance(batch, int) or batch < 1:
        raise MendariError("a batch is 1 value or more")
    return min(int(batch), ROTATE_BATCH)


def _scan_sizes(
    db: _Session, batch: int, sql: str, key: str, ordered: bool
) -> Iterator[list[dict[str, Any]]]:
    """One forward scan of keys and lengths. A non-holdable cursor on Postgres preserves
    the scan order where the old SELECT had no ORDER BY. Only the snapshot owns it.
    SQLite's table order is rowid order. Only the original ordered text-ID walks start
    after ''. Replace that bound on subsequent pages. SQLite can otherwise choose the
    constant bound for every seek and walk the whole prefix again."""
    after = f" AND {key} > ''" if ordered and key != "seq" else ""
    if db.kind == "postgres":
        order = f" ORDER BY {key}" if ordered else ""
        db.all(f"DECLARE phi_survey NO SCROLL CURSOR FOR {sql}{after}{order}")
        while True:
            page = db.all(f"FETCH FORWARD {batch} FROM phi_survey")
            if page:
                yield page
            if len(page) < batch:
                break
            del page
        db.all("CLOSE phi_survey")
        return
    params: tuple[Any, ...] = ()
    while True:
        page = db.all(f"{sql}{after} ORDER BY {key} LIMIT ?", (*params, batch))
        if page:
            yield page
        if len(page) < batch:
            return
        after, params = f" AND {key} > ?", (page[-1]["lookup"],)
        del page


def _lookup(
    db: _Session, source: str, key: str, fields: str, names: Sequence[Any], where: str = ""
) -> list[dict[str, Any]]:
    """Drive indexed lookups from this batch. SQLite can scan history for each IN
    list after ANALYZE, and Postgres before statistics exist (as in verification).
    CROSS JOIN fixes the loop order on SQLite. LIMIT keeps the Postgres lookup lateral."""
    columns = f"{key} AS lookup, {fields}"
    if db.kind == "postgres":
        cast = "bigint" if key == "seq" else "text"
        values = ", ".join(f"(?::{cast})" for _ in names)
        return db.all(
            f"SELECT found.* FROM (VALUES {values}) AS wanted(name) CROSS JOIN LATERAL "
            f"(SELECT {columns} FROM {source} WHERE {key} = wanted.name{where} LIMIT 1) found",
            names,
        )
    values = ", ".join("(?)" for _ in names)
    return db.all(
        f"SELECT {columns} FROM (VALUES {values}) AS wanted CROSS JOIN {source} "
        f"WHERE {key} = wanted.column1{where}",
        names,
    )


def _blocks(sizes: Sequence[Mapping[str, Any]]) -> Iterator[list[Any]]:
    names: list[Any] = []
    total = 0
    for row in sizes:
        if names and total + row["width"] > _CHECK_BYTES:
            yield names
            names, total = [], 0
        names.append(row["lookup"])
        total += row["width"]
    if names:
        yield names


def _in_order(rows: list[dict[str, Any]], names: Sequence[Any]) -> list[dict[str, Any]]:
    """Let the caller drop a whole value page before the next read, even inside a yield."""
    found = {row["lookup"]: row for row in rows}
    return [found[name] for name in names]


def _check_pages(
    db: _Session,
    batch: int,
    source: str,
    fields: str,
    where: str,
    large: tuple[str, ...],
    *,
    key: str | None = "id",
    wanted: Sequence[str] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Size the large fields before loading any of them, then restore the scan's order
    after each indexed read. All SQL fragments are fixed here, never taken from a row."""
    position = key or (f"{source}.rowid" if db.kind == "sqlite" else "id")
    length = "length(CAST({} AS BLOB))" if db.kind == "sqlite" else "octet_length({})"
    width = " + ".join(f"COALESCE({length.format(name)}, 0)" for name in large)
    measured = f"{width} AS width"
    if wanted is None:
        sql = f"SELECT {position} AS lookup, {measured} FROM {source} WHERE {where}"
        pages = _scan_sizes(db, batch, sql, position, key is not None)
    else:
        pages = iter([_lookup(db, source, position, measured, wanted, f" AND {where}")])
    for sizes in pages:
        for names in _blocks(sizes):
            yield _in_order(_lookup(db, source, position, fields, names), names)
        del sizes


def _sealed_notes(
    db: _Session, batch: int, wanted: Sequence[str] | None = None
) -> Iterator[list[dict[str, Any]]]:
    # _lookup joins notes to a VALUES table. SQLite 3.40 cannot resolve an
    # unqualified rowid in that join, even when only notes has a rowid.
    place = "notes.rowid" if db.kind == "sqlite" else "ctid::text"
    return _check_pages(
        db,
        batch,
        "notes",
        f"id, decision_id, created_at, sealed, {place} AS place",
        "sealed IS NOT NULL AND substr(sealed, 1, 1) <> '{'",
        ("sealed",),
        wanted=wanted,
    )


def _note_bit(place: int | str) -> tuple[int, int]:
    """A snapshot-local address, never persisted. Rowids can be sparse or negative.
    A Postgres tuple has a block and a 16-bit offset within it. Allocate only nonempty
    words so that even an extreme address cannot size an array or a shift."""
    if isinstance(place, str):
        block, offset = place[1:-1].split(",")
        place = int(block) << 16 | int(offset)
    word, index = divmod(place, 256)
    return word, 1 << index


def _open_note(alone: PhiPolicy, row: Mapping[str, Any]) -> tuple[bytes, str] | None:
    body, _ = alone.open("note", row["sealed"], row["id"], row["decision_id"])
    try:
        salt = base64.b64decode(str(body.get("salt", "")), validate=True)
    except (binascii.Error, ValueError):
        return None
    return salt, str(body.get("text"))


def _references(db: _Session, page: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Last commitment per ID on this page. Ignore IDs that cannot match stored text."""
    refs = {}
    for event in page:
        ref = json.loads(event["payload"]).get("note_ref")
        if not isinstance(ref, Mapping):
            continue
        name = str(ref["id"])
        if not name or (db.kind == "postgres" and "\0" in name):
            continue
        try:
            name.encode()
        except UnicodeEncodeError:
            continue
        refs[name] = str(ref.get("sha256"))
    return refs


def _check_reference(
    alone: PhiPolicy, row: Mapping[str, Any], expected: str, bad: dict[int, int]
) -> None:
    try:
        opened = _open_note(alone, row)
    except Unavailable:
        raise
    except MendariError:
        return  # Count opening and salt failures in the ordered note pass.
    if opened is None:
        return
    word, bit = _note_bit(row["place"])
    if _commitment(*opened) != expected:
        bad[word] = bad.get(word, 0) | bit
    elif word in bad:
        bad[word] &= ~bit
        if not bad[word]:
            del bad[word]


def _note_mismatches(db: _Session, batch: int, alone: PhiPolicy) -> dict[int, int]:
    """Process references in sequence order, the last per note winning across pages.
    Only provisional mismatches need a bit. Never retain note IDs, text, commitments
    or event payloads across batches. A second opening trades work for that space."""
    bad: dict[int, int] = {}
    contains = "instr" if db.kind == "sqlite" else "strpos"
    for page in _check_pages(
        db,
        batch,
        "audit_events",
        "payload",
        f"""{contains}(payload, '"note_ref"') > 0""",
        ("payload",),
        key="seq",
    ):
        refs = _references(db, page)
        del page
        if refs:
            for notes in _sealed_notes(db, batch, list(refs)):
                for row in notes:
                    _check_reference(alone, row, refs[row["id"]], bad)
                del row, notes
        del refs
    return bad
