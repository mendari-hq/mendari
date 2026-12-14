# SPDX-License-Identifier: Apache-2.0
"""The engine's log as a database holds it (ADR-0039), read past the store: the files of an export
(docs/spec/log.md section 8.2) written from the rows alone, which the specification's verifiers
check (`mendari.log_format.verify_log`, and `verifiers/log` from a folder), and the log's tables
taken and put back whole, as whoever can write the database rolls it back.

Nothing here reads the code that writes the log (`mendari.core.log`): each entry is made again from
the event's row and the leaf's."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import log_format
from mendari.log_format import ENGINE_LOG, Bridge, EventLeaf, KeyLeaf, LogReport, TrustEntry

# The physical order can change on restore or between two Postgres scans.
TABLES = {
    "log_heads": "size, time",
    "log_tiles": "level, idx",
    "log_leaves": "leaf",
    "log_walked": "one",
}
SETTINGS = ("log.origin", "log.root")


class Direct:
    """A connection of the test's own, past every store: `?` for each parameter."""

    def __init__(self, target: str):
        self.postgres = target.startswith(("postgres://", "postgresql://"))
        self.connection: Any
        if self.postgres:
            import psycopg

            self.connection = psycopg.connect(target, autocommit=True, prepare_threshold=None)
        else:
            self.connection = sqlite3.connect(target, isolation_level=None, timeout=30)

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        sent = sql.replace("?", "%s") if self.postgres else sql
        found = self.connection.execute(sent, tuple(params))
        return [tuple(row) for row in found.fetchall()] if found.description else []


@contextmanager
def direct(target: str) -> Iterator[Direct]:
    opened = Direct(target)
    with closing(opened.connection):
        yield opened


def taken(target: str) -> dict[str, list[tuple[Any, ...]]]:
    """Keep every row and column, ordered by the table's primary key."""
    with direct(target) as db:
        found = {
            table: db.all(f"SELECT * FROM {table} ORDER BY {key}") for table, key in TABLES.items()
        }
        marks = ", ".join("?" for _ in SETTINGS)
        rows = db.all(
            f"SELECT name, value FROM settings WHERE name IN ({marks}) ORDER BY name", SETTINGS
        )
    return {**found, "settings": rows}


def put_back(target: str, held: dict[str, list[tuple[Any, ...]]]) -> None:
    """The log's tables and its settings as `taken` found them: a rollback of the log alone."""
    with direct(target) as db:
        for table in TABLES:
            db.all(f"DELETE FROM {table}")
        for name in SETTINGS:
            db.all("DELETE FROM settings WHERE name = ?", (name,))
        for table, rows in held.items():
            for row in rows:
                marks = ", ".join("?" for _ in row)
                db.all(f"INSERT INTO {table} VALUES ({marks})", row)


def leaves(target: str) -> list[Bridge | EventLeaf | KeyLeaf]:
    """Each leaf the rows say, in order."""
    with direct(target) as db:
        origin = db.all("SELECT value FROM settings WHERE name = 'log.origin'")[0][0]
        rows = db.all(
            "SELECT l.leaf, l.seq, l.org, l.org_prev, l.nonce, l.introduction, e.created_at, "
            "e.decision_id, e.event, e.prev_hash, e.hash FROM log_leaves l "
            "LEFT JOIN audit_events e ON e.seq = l.seq ORDER BY l.leaf"
        )
    assert [row[0] for row in rows] == list(range(len(rows)))
    made: list[Bridge | EventLeaf | KeyLeaf] = []
    for leaf, seq, org, org_prev, nonce, introduction, time, subject, kind, prev, chained in rows:
        if leaf == 0:
            made.append(Bridge(origin, seq, time or "", chained or "0" * 64))
        elif introduction is not None:
            made.append(KeyLeaf(introduction))
        else:
            said = (seq, time, org, subject, kind, org_prev, prev, chained, bytes(nonce))
            made.append(EventLeaf(ENGINE_LOG, *said))
    return made


def notes(target: str) -> list[str]:
    """Each committed head's note, oldest first."""
    with direct(target) as db:
        return [row[0] for row in db.all("SELECT note FROM log_heads ORDER BY size, time")]


def heads(target: str) -> list[log_format.Head]:
    """What each committed head says, oldest first (its signature is `verified`'s to check)."""
    read = [log_format.read_note(note).text for note in notes(target)]
    return [log_format.read_head(text, ENGINE_LOG) for text in read]


def trusted(target: str, seed: bytes) -> TrustEntry:
    """The log's root entry, as a verifier is given it: the origin, and the first key's."""
    with direct(target) as db:
        origin = db.all("SELECT value FROM settings WHERE name = 'log.origin'")[0][0]
    key = log_format.public_of(origin, Ed25519PrivateKey.from_private_bytes(seed))
    return log_format.trust_entry(origin, ENGINE_LOG, 1, [log_format.key_text(key)])


def exported(target: str, entry: TrustEntry) -> dict[str, bytes]:
    """The files of an export of the log at its newest head, by their path in its folder."""
    size = heads(target)[-1].size
    entries = [log_format.encoded(leaf) for leaf in leaves(target)[:size]]
    introductions = [x.introduction for x in leaves(target)[:size] if isinstance(x, KeyLeaf)]
    document = {
        "format": log_format.KEYS_FORMAT,
        "origin": entry.origin,
        "kind": entry.kind,
        "root": {"from": 1, "keys": [log_format.key_text(key) for key in entry.keys]},
        "introductions": introductions,
    }
    signed = notes(target)
    files = {
        "log-keys.json": json.dumps(document).encode(),
        "heads.jsonl": b"".join(json.dumps({"note": note}).encode() + b"\n" for note in signed),
        "checkpoint": signed[-1].encode(),
    }
    with direct(target) as db:
        tiles = db.all("SELECT level, idx, width, hashes FROM log_tiles")
    for level, number, width, hashes in tiles:
        # A partial tile's row may hold more than the newest head covers: the tree goes on.
        covered = min(256, (size >> 8 * level) - 256 * number)
        if covered > 0:
            assert width >= covered
            path = log_format.tile_path(level, number, covered)
            files[path] = bytes(hashes)[: 32 * covered]
    for number, width in log_format.tile_spans(size):
        bundle = entries[number * 256 : number * 256 + width]
        files[log_format.entries_path(number, width)] = log_format.entries_bundle(bundle)
    return files


def verified(target: str, seed: bytes) -> LogReport:
    """The whole log, checked by the specification's verifier from files alone."""
    entry = trusted(target, seed)
    return log_format.verify_log(exported(target, entry), entry)


def written_to(folder: Path, target: str, seed: bytes) -> None:
    """The export in `folder`, and the trust entry beside it (`<folder>.entry.json`): what
    `verifiers/log`'s command line is given."""
    entry = trusted(target, seed)
    said = {"origin": entry.origin, "kind": entry.kind, "from": entry.start}
    keys = [log_format.key_text(key) for key in entry.keys]
    folder.mkdir(parents=True, exist_ok=True)
    folder.with_name(f"{folder.name}.entry.json").write_text(json.dumps({**said, "keys": keys}))
    for path, data in exported(target, entry).items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(data)
