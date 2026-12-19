# SPDX-License-Identifier: Apache-2.0
"""What this deployment has checked of its hosted archive (ADR-0039 §6), kept between runs.

The archive's whole history is re-read in slices, and a run publishes after the newest head this
deployment verified (`hosted.Archive`). Both need to know where the last run stopped. That is one
row of the application's own `settings`, sealed under a key derived from the archive's mapping key
and bound to one storage location, so whoever writes the database can make no claim of their own.
They can delete the row, alter it or put an older one back. The first two cost a longer check. An
older row shows an older complete check, and it also undoes what was written since: a fault the full
check found, or a check that storage stopped. Publication then goes on until the check comes to
that place again, and whoever puts the row back before every run keeps it going. No row makes a
check pass over an object nobody read, and none makes the last complete check look newer.

The row is replaced only while it is the one this run read, so two runs never merge their claims.
A fault is written over whatever is there.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mendari.core import clock, ids
from mendari.core.audit import AuditStore
from mendari.core.canonical import canonical
from mendari.core.db import repeatable
from mendari.core.log.archive_stage import Cursor
from mendari.core.log.archive_store import digest

FORMAT = "mendari.log-archive-checks/1"
START = "start"
# A full check begins this long after the one before it began, and a run reads about this many
# objects of it. At 48 runs a day that is 2.9 million objects in 30 days.
EVERY_S = 7 * 86_400
READS = 2_048
_MAX_ROW = 8_192


def cursor_digest(cursor: Cursor) -> str:
    return digest(canonical(asdict(cursor)).encode())


_NOTHING = cursor_digest(Cursor())


@dataclass(frozen=True)
class Mark:
    """How far a walk of the archive came. The last whole head it checked: its note's digest
    (`head`), its name (`path`) and the digest of the one before it, which names its preparation
    (`follows`). Then the pages it checked of the next head, and the last page receipt it read,
    with the digest of that receipt's cursor."""

    follows: str = START
    head: str = START
    path: str = ""
    pages: int = 0
    receipt: str = ""
    cursor: str = _NOTHING


@dataclass(frozen=True)
class Full:
    """A complete check of every object the export of `size` leaves needs. No object of it was
    read before `began`, so its age is counted from there."""

    began: int
    ended: int
    size: int

    def age_s(self, now: int) -> int:
        return (now - self.began) // 1000


@dataclass(frozen=True)
class Checks:
    """`front`: the newest head verified, in whole up to it. `since`: when the front left the
    first head, while it has not reached the checkpoint. `sweep`: the full check under way, up to
    the head `upto`, begun at `began`. `stopped`: storage gave no answer for what comes next in
    it, and nothing is published until it is read. `full`: the last one completed. Times are in
    ms."""

    front: Mark = Mark()
    since: int | None = None
    sweep: Mark | None = None
    upto: str = ""
    began: int = 0
    stopped: bool = False
    full: Full | None = None

    def doubted(self) -> Checks:
        """After a fault: nothing is verified any more, and the last complete check keeps its
        date."""
        return Checks(full=self.full)

    def due(self, now: int) -> bool:
        """A date ahead of this clock proves nothing of when the check was made."""
        return self.full is None or not 0 <= self.full.age_s(now) < EVERY_S


def now_ms() -> int:
    return int(clock.utc_now().timestamp() * 1000)


def _whole(*values: Any) -> bool:
    return all(type(value) is int and value >= 0 for value in values)


def _mark(value: Mapping[str, Any]) -> Mark:
    mark = Mark(**value)
    texts = (mark.follows, mark.head, mark.path, mark.receipt, mark.cursor)
    if not _whole(mark.pages) or not all(isinstance(text, str) for text in texts):
        raise ValueError
    return mark


def _read(said: Any) -> Checks:
    if not isinstance(said, dict) or said.pop("format", None) != FORMAT:
        raise ValueError
    checks = Checks(**said)
    if (
        not isinstance(checks.upto, str)
        or type(checks.stopped) is not bool
        or not _whole(checks.began, checks.since or 0)
    ):
        raise ValueError
    full = checks.full
    if full is not None:
        full = Full(**said["full"])
        if not _whole(full.began, full.ended, full.size):
            raise ValueError
    sweep = None if checks.sweep is None else _mark(said["sweep"])
    return replace(checks, front=_mark(said["front"]), sweep=sweep, full=full)


class Memory:
    """The row. `load` gives what it says, or a fresh start where it is missing or not ours."""

    def __init__(self, store: AuditStore, name: str, box: AESGCM):
        self._store = store
        self._name = name
        self._box = box
        self._held: str | None = None  # what the row must still say for this run to replace it

    def load(self) -> Checks:
        with self._store._db.snapshot() as db:
            row = db.one("SELECT value FROM settings WHERE name = ?", (self._name,))
        self._held = None if row is None else str(row["value"])
        if self._held is None or len(self._held) > _MAX_ROW:
            return Checks()
        try:
            raw = base64.b64decode(self._held, validate=True)
            return _read(json.loads(self._box.decrypt(raw[:12], raw[12:], self._name.encode())))
        except (ValueError, TypeError, KeyError, RecursionError, InvalidTag):
            return Checks()

    def remember(self, checks: Checks) -> None:
        """Replace the row this run read. Where another run replaced it first, theirs stays: this
        run then expects a value that was never stored, and keeps nothing more."""
        value = self._sealed(checks)
        with repeatable(), self._store._db.session(exclusive=False) as db:
            if self._held is None:
                db.all(
                    "INSERT INTO settings (name, value) VALUES (?, ?) ON CONFLICT (name) DO "
                    "NOTHING",
                    (self._name, value),
                )
            else:
                # The value itself too: a write sent again after its answer was lost is kept.
                db.all(
                    "UPDATE settings SET value = ? WHERE name = ? AND value IN (?, ?)",
                    (value, self._name, self._held, value),
                )
        self._held = value

    def doubt(self, checks: Checks) -> None:
        """A fault was found: whatever another run wrote, the next one checks in full."""
        value = self._sealed(checks)
        with repeatable(), self._store._db.session(exclusive=False) as db:
            db.all(
                "INSERT INTO settings (name, value) VALUES (?, ?) "
                "ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                (self._name, value),
            )
        self._held = value

    def _sealed(self, checks: Checks) -> str:
        body = canonical({"format": FORMAT, **asdict(checks)}).encode()
        nonce = ids.token_bytes(12)
        return base64.b64encode(
            nonce + self._box.encrypt(nonce, body, self._name.encode())
        ).decode()
