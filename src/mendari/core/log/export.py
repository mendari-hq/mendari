# SPDX-License-Identifier: Apache-2.0
"""The site's export of the log (ADR-0039, point 6; docs/spec/log.md section 8.2): the newest
committed head, the tiles and entry bundles behind it, and the log's keys, in a folder that whoever
can write only the database cannot rewrite (`backups/log/` at a site), and that anyone given it and
the log's trust entry checks with no database (`mendari log verify --dir`, section 10.4).

**One snapshot.** The head, the keys, the tiles and the bundles are read in one read of the log's
tables (`Backend.snapshot`), so `log-keys.json` lists every introduction whose key leaf the
checkpoint covers, and those made past it (pending), and the tiles are those of exactly the
checkpoint's size: the tree may already be wider, and each tile is cut to the head's width.

**Checked against the last export before anything is written.** The folder's last exported head
(the last line of `heads.jsonl`, never `checkpoint`, which a crash may leave one head behind) and
its `log-keys.json` are given: the new head must verify by the log's keys, which must keep the
exported list's first key and extend its introductions; it must be the exported one or extend it
by a consistency proof from the snapshot's tiles; its tiles must give its root, and each entry
written must hash to its level-0 hash. Otherwise `ExportRefused`, with the specification's code
(`fork`, `tiles`, `rolled_back`, `time`, `keys`, ...), and nothing is written.

**The log's name is held to the one configured.** The trust root and the log's name are read from
the database, so whoever can write only the database could name the log anew and sign its heads
with a key of their own. The name the deployment is configured with (`MENDARI_LOG_ORIGIN`, outside
the database) is what the database's must be (`origin` otherwise, refused and alerted). A folder
whose last head is another log's, beside a database named as configured, is a restore
(`mendari log reopen` gave the log a new name): `AnotherLog`, and the old export is kept apart.
With no name configured nothing tells the two apart, and such a folder is refused (`origin`).

**What a crash leaves is named.** A last line of `heads.jsonl` with no end (a crash or a full disk
in the middle of its append) is `malformed`, said as torn; a file there that holds the start of what
would be written (renamed in, then lost to a power cut) is `tiles`, said as cut short. Neither is
repaired here: the incident runbook says how, after a copy is taken.

**Appended, never rewritten.** Only what the last export did not hold is sent: each level's tiles
from the one its last size ended in, and the bundles from the last one. A head is appended to
`heads.jsonl` when its size changed, and by the daily run (`daily`) when it is a later head of the
same size; otherwise nothing is appended and `checkpoint` stays the last line. A file already in the
folder under the name of one to write must hold the same bytes (`tiles`, its path named): a full
tile and a partial of a given width never change. The folder is written in this order: the tiles
and bundles, `log-keys.json` (which only grows), the line appended to `heads.jsonl`, `checkpoint`.
A reader that takes `checkpoint` and then `log-keys.json` so has keys that cover it (spec 8.2).

The folder reaches the disk in that order: it is synced after the tiles, bundles and keys, after
the line, and after `checkpoint`.

`export` writes a folder itself (`mendari log export --dir`); `archived` answers what the jobs'
container writes (`jobs.sh log`, through `POST /api/internal/log/export`): the same files, as a tar,
with a line saying what was done (`RESULT`)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import tarfile
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from mendari import log_format
from mendari.core import failpoints
from mendari.core.audit import LOG_ORIGIN, LOG_ROOT
from mendari.core.db import Session
from mendari.core.log.heads import NEWEST_HEAD, Trusted
from mendari.core.log.receipts import tiles_at
from mendari.core.log.tiles import LEAVES, PAGE, Tiles, entry_of
from mendari.errors import MendariError
from mendari.log_format import HASH_BYTES, TILE_HEIGHT, TILE_WIDTH, Head, LogRefused

HEADS = "heads.jsonl"
CHECKPOINT = "checkpoint"
KEYS = "log-keys.json"
# In the jobs' archive only, never in the folder: the line to append, and what was done.
APPEND = "append"
RESULT = "result"
# What `archived` says it did, the first word of `RESULT`'s line.
APPENDED, SAME, NONE, REFUSED, ANOTHER_LOG = "appended", "same", "none", "refused", "another-log"
MAX_SENT_BYTES = log_format.MAX_HEAD_LINE_BYTES + 1 + log_format.MAX_KEYS_BYTES
_SPOOLED = 16 * 1024 * 1024  # an archive held in memory up to this, on disk past it
_KEY_LEAVES = (
    "SELECT leaf, introduction FROM log_leaves WHERE seq IS NULL AND leaf > 0 ORDER BY leaf"
)
_SETTINGS = "SELECT name, value FROM settings WHERE name IN (?, ?)"


class ExportRefused(MendariError):
    """An export that would not extend the last one, or whose rows do not hold: `code` the
    specification's, `at` a size or an index where it has one, `why` what is known beside it.
    Nothing was written."""

    def __init__(self, code: str, at: int | None = None, why: str = ""):
        place = "" if at is None else f" at {at}"
        super().__init__(f"the log's export was refused: {code}{place}{why and f' ({why})'}")
        self.code, self.at, self.why = code, at, why


class AnotherLog(ExportRefused):
    """The folder's last head is another log's (`origin`): after a restore the log has a new name
    (`mendari log reopen`), and the old export is kept apart, never extended."""

    def __init__(self) -> None:
        super().__init__(log_format.ORIGIN, why="the folder holds another log's export")


@dataclass(frozen=True)
class Exported:
    """The head the folder's `checkpoint` holds after an export, and whether it was appended."""

    note: str
    head: Head
    appended: bool

    @property
    def origin(self) -> str:
        return self.head.origin

    @property
    def size(self) -> int:
        return self.head.size

    @property
    def time(self) -> int:
        return self.head.time

    @property
    def line(self) -> str:
        """The head as one line: its log's name, size, root (base64) and time (ms), what the
        jobs print (a host's system log keeps it, ADR-0039 point 6)."""
        root = base64.b64encode(self.head.root).decode()
        return f"{self.head.origin} {self.head.size} {root} {self.head.time}"


@dataclass(frozen=True)
class _Planned:
    exported: Exported
    keys: bytes
    append: bytes | None


def _refused(refused: LogRefused) -> ExportRefused:
    return ExportRefused(refused.code, refused.at)


def last_exported(sent: bytes) -> tuple[str | None, bytes | None]:
    """The last exported head's note and the exported `log-keys.json` from what the jobs send:
    the last line of `heads.jsonl` (with its `\\n`), then the key document, or nothing before the
    first export. A line not in its form is `malformed`."""
    if not sent:
        return None, None
    line, ended, keys = sent.partition(b"\n")
    if not ended or len(line) > log_format.MAX_HEAD_LINE_BYTES:
        raise ExportRefused(log_format.MALFORMED)
    return _note_of(line), keys or None


def _note_of(line: bytes) -> str:
    try:
        said = json.loads(line)
    except (ValueError, RecursionError):
        raise ExportRefused(log_format.MALFORMED) from None
    if not isinstance(said, dict) or set(said) != {"note"} or not isinstance(said["note"], str):
        raise ExportRefused(log_format.MALFORMED)
    return str(said["note"])


def _origin_of(note: str) -> str:
    """A note's log, from its first line, read before its signature is checked."""
    return note.split("\n", 1)[0]


def _keys_extend(exported: bytes, trusted: Trusted) -> None:
    """The log's keys keep the exported list's first key and extend its introductions: a key
    document only grows (section 7.4)."""
    try:
        held = log_format.checked_keys(exported, trusted.root)
    except LogRefused as refused:
        raise _refused(refused) from None
    then = [introduction.text for introduction in held.introductions]
    now = [introduction.text for introduction in trusted.introductions]
    if now[: len(then)] != then:
        raise ExportRefused(log_format.FORK, why="the log's keys are not the exported ones")


def _checked(trusted: Trusted, note: str, asked: _Asked, tree: Tiles) -> Head | None:
    """The newest head verified, its tiles giving its root, and extending the last exported head:
    that head, or None before the first export. The last exported head, once it verifies by the
    log's keys, is told (`asked.told`) before it is compared: the integrator holds the log to it
    (ADR-0039, point 4), refused or not."""
    last = asked.last
    try:
        head = trusted.head(note)
    except LogRefused as refused:
        raise _refused(refused) from None
    if tree.root() != head.root:
        raise ExportRefused(log_format.TILES, head.size)
    if last is None:
        return None
    try:
        prior = trusted.head(last)
    except LogRefused as refused:
        raise _refused(refused) from None
    asked.told(last)
    if head.size < prior.size:
        raise ExportRefused(log_format.ROLLED_BACK, prior.size)
    if Tiles(prior.size, tree.tile).root() != prior.root:
        raise ExportRefused(log_format.FORK, prior.size)  # the database holds another history
    if head.time < prior.time:
        raise ExportRefused(log_format.TIME, head.size)
    if head.size > prior.size:
        proof = log_format.consistency_proof(tree.levels, prior.size, head.size)
        try:
            log_format.verify_consistency(prior.size, head.size, proof, prior.root, head.root)
        except LogRefused:
            raise ExportRefused(log_format.TILES, head.size) from None
    return prior


def _tiles(tree: Tiles, start: int) -> dict[str, bytes]:
    """Every tile of `tree` from the one the tree of `start` leaves ended in, at each level, cut to
    `tree`'s width."""
    found: dict[str, bytes] = {}
    level = 0
    while tree.size >> TILE_HEIGHT * level:
        count = tree.size >> TILE_HEIGHT * level
        first = (start >> TILE_HEIGHT * level) // TILE_WIDTH
        for number in range(first, -(-count // TILE_WIDTH)):
            width = min(TILE_WIDTH, count - TILE_WIDTH * number)
            hashes = tree.tile(level, number)
            if len(hashes) != width * HASH_BYTES:
                raise ExportRefused(log_format.TILES, number * TILE_WIDTH << TILE_HEIGHT * level)
            found[log_format.tile_path(level, number, width)] = hashes
        level += 1
    return found


def _bundles(
    db: Session, origin: str, tree: Tiles, start: int, put: Callable[[str, bytes], None]
) -> None:
    """The entry bundles of `tree`'s leaves from the one the tree of `start` ended in, each entry
    made from its row and its event (`entry_of`) and hashing to its level-0 hash."""
    first = (start // TILE_WIDTH) * TILE_WIDTH
    held: list[bytes] = []
    at = first
    while at < tree.size:
        rows = db.all(
            LEAVES + "WHERE l.leaf >= ? AND l.leaf < ? ORDER BY l.leaf",
            (at, min(at + PAGE, tree.size)),
        )
        for row in rows:
            index = int(row["leaf"])
            if index != first + len(held):
                raise ExportRefused(log_format.TILES, first + len(held))
            try:
                entry = entry_of(origin, row)
            except LogRefused as refused:
                raise _refused(refused) from None
            number, within = divmod(index, TILE_WIDTH)
            hashes = tree.tile(0, number)
            if hashes[within * HASH_BYTES : (within + 1) * HASH_BYTES] != log_format.leaf_hash(
                entry
            ):
                raise ExportRefused(log_format.TILES, index)
            held.append(entry)
            if len(held) == TILE_WIDTH or index + 1 == tree.size:
                bundle = first // TILE_WIDTH
                put(log_format.entries_path(bundle, len(held)), log_format.entries_bundle(held))
                first, held = index + 1, []
        if not rows:
            raise ExportRefused(log_format.TILES, at)
        at += PAGE


@dataclass(frozen=True)
class _Asked:
    """What an export is asked: the last exported head and key document (None: none yet), whether
    it is the daily run, where each tile and bundle goes, who is told the last head once it
    verifies, and the log's name the deployment is configured with (None: none is)."""

    last: str | None
    keys: bytes | None
    daily: bool
    put: Callable[[str, bytes], None]
    told: Callable[[str], None] = lambda note: None
    origin: str | None = None


NOT_CONFIGURED = (
    "the database's log is not the one MENDARI_LOG_ORIGIN names: a log renamed in the database"
)
NOT_TOLD_APART = (
    "the folder holds another log's export, and no MENDARI_LOG_ORIGIN tells a restore from a log "
    "renamed in the database"
)


def _named(origin: str, asked: _Asked) -> None:
    """The database's log is the one the deployment is configured with, and a folder of another
    log's is set apart only then (`AnotherLog`, a restore): `origin` otherwise."""
    if asked.origin is not None and origin != asked.origin:
        raise ExportRefused(log_format.ORIGIN, why=NOT_CONFIGURED)
    if asked.last is not None and _origin_of(asked.last) != origin:
        if asked.origin is None:
            raise ExportRefused(log_format.ORIGIN, why=NOT_TOLD_APART)
        raise AnotherLog()


def _planned(db: Session, asked: _Asked) -> _Planned | None:
    """What an export writes, read in the one snapshot `db` is: the tiles and bundles given to
    `put`; None while no head was signed."""
    rows = {
        str(row["name"]): str(row["value"]) for row in db.all(_SETTINGS, (LOG_ORIGIN, LOG_ROOT))
    }
    newest = db.one(NEWEST_HEAD)
    if failpoints.ENABLED:
        failpoints.hit("log.export.read")
    origin = rows.get(LOG_ORIGIN)
    if origin is None or newest is None or LOG_ROOT not in rows:
        return None
    _named(origin, asked)
    try:
        return _read(db, origin, rows[LOG_ROOT], str(newest["note"]), int(newest["size"]), asked)
    except LogRefused as refused:
        raise _refused(refused) from None


def _read(db: Session, origin: str, root: str, note: str, size: int, asked: _Asked) -> _Planned:
    trusted = Trusted.read(origin, root, db.all(_KEY_LEAVES))
    if asked.keys is not None:
        _keys_extend(asked.keys, trusted)
    tree = tiles_at(db, size)
    prior = _checked(trusted, note, asked, tree)
    start = 0 if prior is None else prior.size
    for path, hashes in _tiles(tree, start).items():
        asked.put(path, hashes)
    _bundles(db, origin, tree, start, asked.put)
    head = trusted.head(note)
    last = asked.last
    appended = prior is None or head.size != prior.size or (asked.daily and note != last)
    kept = note if appended or last is None else last
    exported = Exported(kept, head if appended or prior is None else prior, appended)
    line = json.dumps({"note": note}).encode() + b"\n" if appended else None
    return _Planned(exported, trusted.document(), line)


TORN = (
    "heads.jsonl ends in a torn line, a crash or a full disk in the middle of its append: see "
    "docs/operations/incident-runbook.md (the log's export)"
)


def _read_folder(folder: Path) -> tuple[str | None, bytes | None]:
    """The folder's last exported head (the last line of `heads.jsonl`) and its key document. A
    last line with no end is `malformed`, said as torn."""
    heads = folder / HEADS
    last = None
    if heads.is_file():
        held = heads.read_bytes()
        if held and not held.endswith(b"\n"):
            raise ExportRefused(log_format.MALFORMED, why=TORN)
        lines = held.splitlines()
        if lines:
            last = _note_of(lines[-1])
    keys = folder / KEYS
    return last, keys.read_bytes() if keys.is_file() and last is not None else None


def _replaced(path: Path, data: bytes) -> None:
    """`path` holding `data`, whole or not at all: written beside it, then renamed over it."""
    partial = path.with_name(f".{path.name}.partial")
    with partial.open("wb") as written:
        written.write(data)
        written.flush()
        os.fsync(written.fileno())
    os.replace(partial, path)


def _synced() -> None:
    """What was written so far on the disk, before what covers it is (where the system can)."""
    sync = getattr(os, "sync", None)
    if sync is not None:
        sync()


def _changed(path: str, there: bytes, written: bytes) -> ExportRefused:
    """A file in the folder that holds other bytes than the export's: cut short where it holds
    their start (a write a crash or a full disk lost), else changed."""
    if len(there) < len(written) and written.startswith(there):
        why = f"{path} is cut short, a write lost to a crash or a full disk: see the runbook"
        return ExportRefused(log_format.TILES, why=why)
    return ExportRefused(log_format.TILES, why=f"{path} would change")


def export(
    store: Any, folder: Path, *, daily: bool = False, origin: str | None = None
) -> Exported | None:
    """The newest head exported to `folder` (made where it is not), checked against the last one
    there first: None while the log has no signed head. `origin`: the log's name the deployment
    is configured with. `ExportRefused`, with nothing written, where the head does not extend the
    last exported one, the rows do not hold, a file there would change, or the log is not the
    one configured."""
    folder.mkdir(parents=True, exist_ok=True)
    last, exported_keys = _read_folder(folder)
    stage = Path(tempfile.mkdtemp(prefix=".export-", dir=folder))
    try:
        written: list[str] = []

        def put(path: str, data: bytes) -> None:
            staged = stage / path
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(data)
            written.append(path)

        with store._db.snapshot(long=True) as db:
            planned = _planned(db, _Asked(last, exported_keys, daily, put, origin=origin))
        if planned is None:
            return None
        for path in written:  # never rewritten: a file there already holds these bytes
            there = folder / path
            if there.exists():
                held, sent = there.read_bytes(), (stage / path).read_bytes()
                if held != sent:
                    raise _changed(path, held, sent)
        for path in written:
            there = folder / path
            if not there.exists():
                there.parent.mkdir(parents=True, exist_ok=True)
                os.replace(stage / path, there)
        _replaced(folder / KEYS, planned.keys)
        _synced()
        if planned.append is not None:
            with (folder / HEADS).open("ab") as heads:
                heads.write(planned.append)
                heads.flush()
                os.fsync(heads.fileno())
            _synced()
        _replaced(folder / CHECKPOINT, planned.exported.note.encode())
        _synced()
        return planned.exported
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def newest_note(store: Any) -> str | None:
    """The newest committed head's note (`mendari log head`)."""
    with store._db.snapshot() as db:
        row = db.one(NEWEST_HEAD)
    return None if row is None else str(row["note"])


def root_entry(store: Any) -> dict[str, Any] | None:
    """The log's root trust entry as both verifiers take it (`{"origin", "kind", "from",
    "keys"}`), from its first key as the database holds it: None before the first head."""
    with store._db.snapshot() as db:
        rows = {str(r["name"]): str(r["value"]) for r in db.all(_SETTINGS, (LOG_ORIGIN, LOG_ROOT))}
    if LOG_ROOT not in rows or LOG_ORIGIN not in rows:
        return None
    root = Trusted.read(rows[LOG_ORIGIN], rows[LOG_ROOT], []).root
    keys = [log_format.key_text(key) for key in root.keys]
    return {"origin": root.origin, "kind": root.kind, "from": root.start, "keys": keys}


# -- what the jobs' container writes ---------------------------------------------------------------


@dataclass(frozen=True)
class Archived:
    """The jobs' answer: a tar of what to write (`files`), and what was done (`result`), with the
    head or the refusal it names."""

    archive: IO[bytes]
    result: str
    exported: Exported | None = None
    refused: ExportRefused | None = None


def _member(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    member = tarfile.TarInfo(name)
    member.size, member.mode = len(data), 0o600
    archive.addfile(member, _Bytes(data))


class _Bytes:
    """`data` as a file a tar reads, without a copy into a buffer of its own."""

    def __init__(self, data: bytes):
        self._data, self._at = memoryview(data), 0

    def read(self, size: int = -1) -> bytes:
        end = len(self._data) if size < 0 else self._at + size
        chunk = bytes(self._data[self._at : end])
        self._at += len(chunk)
        return chunk


def _result_line(result: str) -> bytes:
    return f"{result}\n".encode()


def archived(
    store: Any,
    sent: bytes,
    *,
    daily: bool,
    told: Callable[[str], None] = lambda note: None,
    origin: str | None = None,
) -> Archived:
    """What the jobs' container writes in `backups/log/`, for what it sent (`last_exported`): the
    tiles and bundles the last export did not hold, `log-keys.json`, `checkpoint`, the line to
    append (`append`, where one is), and `result`: `appended <head line>`, `same <head line>`,
    `none` (no signed head yet), `another-log` (the folder holds another log's export), or
    `refused <code>[ <at>]`, with nothing else. `told` is given the last exported head once it
    verifies by the log's keys (`_checked`); `origin` is the log's name the deployment is
    configured with (`_named`)."""
    spooled = tempfile.SpooledTemporaryFile(max_size=_SPOOLED)  # noqa: SIM115 (returned open)
    try:
        last, exported_keys = last_exported(sent)
        with tarfile.open(fileobj=spooled, mode="w", format=tarfile.USTAR_FORMAT) as archive:

            def put(path: str, data: bytes) -> None:
                _member(archive, path, data)

            with store._db.snapshot(long=True) as db:
                planned = _planned(db, _Asked(last, exported_keys, daily, put, told, origin))
            if planned is None:
                result = NONE
            else:
                _member(archive, KEYS, planned.keys)
                _member(archive, CHECKPOINT, planned.exported.note.encode())
                if planned.append is not None:
                    _member(archive, APPEND, planned.append)
                said = APPENDED if planned.exported.appended else SAME
                result = f"{said} {planned.exported.line}"
            _member(archive, RESULT, _result_line(result))
    except ExportRefused as refused:
        spooled.close()
        if isinstance(refused, AnotherLog):
            return _alone(ANOTHER_LOG)
        place = "" if refused.at is None else f" {refused.at}"
        return _alone(f"{REFUSED} {refused.code}{place}", refused=refused)
    except BaseException:
        spooled.close()
        raise
    spooled.seek(0)
    return Archived(spooled, result, None if planned is None else planned.exported)


def _alone(result: str, *, refused: ExportRefused | None = None) -> Archived:
    """An archive that holds only `result`'s line: nothing to write."""
    spooled = tempfile.SpooledTemporaryFile(max_size=_SPOOLED)  # noqa: SIM115 (returned open)
    with tarfile.open(fileobj=spooled, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        _member(archive, RESULT, _result_line(result))
    spooled.seek(0)
    return Archived(spooled, result, refused=refused)


class LastExported:
    """The newest head published outside the database, as the site's jobs last sent it (the last
    line of `backups/log/heads.jsonl`) and as it verified by the log's keys: what the server's
    integrator holds the log to (`Integrator(exported=...)`, ADR-0039, point 4), so that a
    database rolled back behind the export signs nothing over it. Called, it gives that note
    (None: none was sent since this process started). `refused` is the refusal under way, if any,
    its code and size (`refusing`): an alert is sent once an episode."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._note: str | None = None
        self.refused: str | None = None

    def __call__(self) -> str | None:
        with self._lock:
            return self._note

    def told(self, note: str) -> None:
        with self._lock:
            self._note = note

    def refusing(self, result: str | None) -> bool:
        """Whether `result` (a refusal's line, None: an export that passed) begins an episode."""
        with self._lock:
            begins = result is not None and result != self.refused
            self.refused = result
            return begins


__all__: Sequence[str] = (
    "AnotherLog",
    "ExportRefused",
    "Exported",
    "LastExported",
    "archived",
    "export",
    "last_exported",
    "newest_note",
    "root_entry",
)
