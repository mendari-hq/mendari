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
from mendari.core.phi import key_id, token_key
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
        # Whether the key was retired, and the target's row, locked (ADR-0038, point 5,
        # release N: `NOWAIT` under the chain's lock), in the opening; the target set as the
        # session's last step, sent with its COMMIT.
        reads = [
            Read("SELECT name FROM settings WHERE name = ?", (RETIRED + to,)),
            Read("SELECT value FROM settings WHERE name = ?", (ROTATION_TARGET,), lock=True),
        ]
        with self._db.session(exclusive=True, reads=reads) as db:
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
        many). `ready` only when everything opened and matched."""
        alone = self.phi.current_only()
        current = key_id(self.phi.key) if self.phi.key else None
        hash_now = key_id(self.phi.hash_key) if self.phi.hash_key else None
        by_key: dict[str, Counter[str]] = {"inputs": Counter(), "notes": Counter()}
        newest: dict[str, str] = {}
        failures: list[dict[str, str]] = []

        def seen(kind: str, token: str, created_at: str) -> str:
            named = token_key(token)
            by_key[kind][named] += 1
            if named != current:
                newest[named] = max(newest.get(named, ""), str(created_at))
            return named

        after = ""
        while True:
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    "SELECT i.decision_id, i.created_at, i.ciphertext, i.details, d.record "
                    "FROM decision_inputs i LEFT JOIN decisions d ON d.id = i.decision_id "
                    "WHERE i.decision_id > ? ORDER BY i.decision_id LIMIT ?",
                    (after, batch),
                )
            if not rows:
                break
            after = rows[-1]["decision_id"]
            for row in rows:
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
                    failures.append({"kind": "input", "id": decision_id, "key": named})
                    continue
                hashed = str(_record(row["record"] or "{}").get("input_hash") or "")
                under_current = bool(hash_now) and hashed.startswith(f"hmac-sha256:{hash_now}:")
                if under_current and hashed != self.phi.input_hash(value):
                    failures.append({"kind": "input", "id": decision_id, "key": "input_hash"})
        with self._db.session(exclusive=False) as db:
            refs = {
                str(ref["id"]): str(ref.get("sha256"))
                for row in db.all(
                    "SELECT payload FROM audit_events WHERE payload LIKE ?", ('%"note_ref"%',)
                )
                if isinstance(ref := json.loads(row["payload"]).get("note_ref"), Mapping)
            }
        after = ""
        while True:
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    "SELECT id, decision_id, created_at, sealed FROM notes WHERE id > ? "
                    "AND sealed IS NOT NULL AND substr(sealed, 1, 1) <> '{' ORDER BY id LIMIT ?",
                    (after, batch),
                )
            if not rows:
                break
            after = rows[-1]["id"]
            for row in rows:
                named = seen("notes", row["sealed"], row["created_at"])
                try:
                    body, _ = alone.open("note", row["sealed"], row["id"], row["decision_id"])
                except Unavailable:
                    raise
                except MendariError:
                    failures.append({"kind": "note", "id": row["id"], "key": named})
                    continue
                try:
                    salt = base64.b64decode(str(body.get("salt", "")), validate=True)
                except (binascii.Error, ValueError):
                    failures.append({"kind": "note", "id": row["id"], "key": "commitment"})
                    continue
                if (
                    row["id"] in refs
                    and _commitment(salt, str(body.get("text"))) != refs[row["id"]]
                ):
                    failures.append({"kind": "note", "id": row["id"], "key": "commitment"})
        # An agent store's sealed datasets (LP-20g), counted only where there are any.
        with self._db.session(exclusive=False) as db:
            sealed_sets = db.all("SELECT id, created_at, data FROM store_datasets WHERE sealed = 1")
        for row in sealed_sets:
            by_key.setdefault("datasets", Counter())
            named = seen("datasets", row["data"], row["created_at"])
            try:
                alone.open("dataset", row["data"], row["id"])
            except Unavailable:
                raise
            except MendariError:
                failures.append({"kind": "dataset", "id": row["id"], "key": named})
        # Agents' connection tokens (ADR-0021), counted only where there are any.
        with self._db.session(exclusive=False) as db:
            sealed_tokens = db.all(
                "SELECT id, org, agent_id, token, token_set_at FROM agent_connections "
                "WHERE token IS NOT NULL"
            )
        for row in sealed_tokens:
            by_key.setdefault("connections", Counter())
            named = seen("connections", row["token"], row["token_set_at"] or "")
            try:
                alone.open(
                    "connection",
                    row["token"],
                    str(row["id"]),
                    str(row["org"]),
                    str(row["agent_id"]),
                )
            except Unavailable:
                raise
            except MendariError:
                failures.append({"kind": "connection", "id": row["id"], "key": named})
        # Written outputs a grading round keeps (ADR-0025), counted only where there are any.
        with self._db.session(exclusive=False) as db:
            sealed_texts = db.all(
                "SELECT id, created_at, body FROM written_items "
                "WHERE sealed = 1 AND body IS NOT NULL"
            )
        for row in sealed_texts:
            by_key.setdefault("written", Counter())
            named = seen("written", row["body"], row["created_at"])
            try:
                alone.open("written", row["body"], row["id"])
            except Unavailable:
                raise
            except MendariError:
                failures.append({"kind": "written", "id": row["id"], "key": named})
        with self._db.session(exclusive=False) as db:
            retired = {
                str(row["name"])[len(RETIRED) :]
                for row in db.all("SELECT name FROM settings WHERE name LIKE ?", (RETIRED + "%",))
            }
        read = sorted(self.phi.ring_ids - {current})
        return {
            "current": current,
            "read": read,
            # A read key no rotation moved values off is not retired: a deployment that still
            # seals with it (built before the swap) would go on doing so; delete those first.
            "read_not_retired": [key for key in read if key not in retired],
            "current_retired": current in retired,
            "by_key": {kind: dict(sorted(counts.items())) for kind, counts in by_key.items()},
            "newest_not_current": dict(sorted(newest.items())),
            "failures": len(failures),
            "failed": failures[:CHECK_FAILURES_SHOWN],
            "hash_epochs": self._hash_epochs(batch),
            "ready": not failures and current not in retired,
        }

    def _hash_epochs(self, batch: int) -> dict[str, dict[str, Any]]:
        """Each input hash key id the records name (`sha256`: unkeyed), with how many decisions
        and the first and last one's time."""
        epochs: dict[str, dict[str, Any]] = {}
        after = ""
        while True:
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    "SELECT id, created_at, record FROM decisions WHERE id > ? ORDER BY id LIMIT ?",
                    (after, batch),
                )
            if not rows:
                return epochs
            after = rows[-1]["id"]
            for row in rows:
                hashed = str(_record(row["record"]).get("input_hash") or "")
                named = hashed.split(":")[1] if hashed.startswith("hmac-sha256:") else "sha256"
                epoch = epochs.setdefault(named, {"decisions": 0, "first": None, "last": None})
                epoch["decisions"] += 1
                when = str(row["created_at"])
                epoch["first"] = min(filter(None, (epoch["first"], when)))
                epoch["last"] = max(filter(None, (epoch["last"], when)))
