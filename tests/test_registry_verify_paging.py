# SPDX-License-Identifier: Apache-2.0
"""The registry verifies by pages what it verified whole (ADR-0041, section 4).

A registry with a row of every kind the chain covers, a deletion, recalls and three signed heads
(`tests/test_registry_rows.py`'s scenario, every draw fixed) is verified as it is and with each
fault planted in turn. The answers, the count of versions that hold a NUL byte with them, are
held equal to those `verify` gave when it still read every table whole
(`tests/fixtures/registry_verify.json`, written with `MENDARI_REGISTRY_VERIFY=update` on the
commit before), at every page size. The rest holds what is in memory at once."""

from __future__ import annotations

import base64
import io
import json
import os
import tarfile
import weakref
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import log_format as fmt
from mendari.core.db import Session
from mendari.hub import log as log_module
from mendari.hub import registry as registry_module
from mendari.hub.log import RegistryLog
from mendari.hub.registry import COLUMNS, ROWS, RegistryStore, record_event
from tests.conftest import ROOT
from tests.support.verification_plan import registry_stage
from tests.test_registry_row_projection import target_of
from tests.test_registry_rows import fixed_draws, pem, scenario

FROZEN = ROOT / "tests" / "fixtures" / "registry_verify.json"
SIZES = (1, 2, 3, 7, None)  # None: the sizes the verifier ships with
LOG_SEED = bytes([7]) * 32
Plant = Callable[[Session], None]


def _sql(*statements: tuple[str, tuple[Any, ...]]) -> Plant:
    def plant(db: Session) -> None:
        for sql, params in statements:
            db.all(sql, params)

    return plant


def _rows(db: Session, table: str) -> list[dict[str, Any]]:
    first = COLUMNS[table][0]
    return db.all(f"SELECT * FROM {table} ORDER BY {first}, created_at")


def _where(table: str, row: dict[str, Any]) -> tuple[str, tuple[Any, ...]]:
    names = ("namespace", "name", "version")
    key = names if f"PRIMARY KEY ({', '.join(names)})" in _body(table) else (COLUMNS[table][0],)
    return " AND ".join(f"{name} = ?" for name in key), tuple(row[name] for name in key)


def _body(table: str) -> str:
    return registry_module.SCHEMA.partition(f"EXISTS {table} (")[2].partition("\n)")[0]


def _insert(db: Session, table: str, row: dict[str, Any]) -> None:
    marks = ", ".join("?" for _ in row)
    db.all(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))


def _changed(kind: str) -> Plant:
    def plant(db: Session) -> None:
        table = ROWS[kind][0]
        where, params = _where(table, _rows(db, table)[-1])
        db.all(f"UPDATE {table} SET created_at = 'changed' WHERE {where}", params)

    return plant


def _removed(kind: str) -> Plant:
    def plant(db: Session) -> None:
        table = ROWS[kind][0]
        where, params = _where(table, _rows(db, table)[0])
        db.all(f"DELETE FROM {table} WHERE {where}", params)

    return plant


def _unchained(kind: str) -> Plant:
    """Two rows more than the chain holds, one sorted before every other and one after."""

    def plant(db: Session) -> None:
        table = ROWS[kind][0]
        row = _rows(db, table)[0]
        for name in ("0-extra", "zz-extra"):
            unique: dict[str, Any] = {
                c: name for c in ("token_sha256", "submit_sha256") if c in row
            }
            if table == "hub_site_reports":
                unique["ticket"] = name
            _insert(db, table, {**row, COLUMNS[table][0]: name, **unique})

    return plant


def _both(*plants: Plant) -> Plant:
    def plant(db: Session) -> None:
        for each in plants:
            each(db)

    return plant


def _rechained(table: str, event: str) -> Plant:
    """A key row replaced by another key under the same id, with an event that says so."""

    def plant(db: Session) -> None:
        row = _rows(db, table)[0]
        kind = next(kind for kind, (named, _) in ROWS.items() if named == table)
        db.all(f"UPDATE {table} SET public_pem = ? WHERE key_id = ?", (pem(99), row["key_id"]))
        record_event(db, event, "a-subject", {}, row=(kind, "key_id = ?", (row["key_id"],)))

    return plant


def _misread_key(db: Session) -> None:
    row = _rows(db, "hub_keys")[0]
    db.all("UPDATE hub_keys SET public_pem = 'no key' WHERE key_id = ?", (row["key_id"],))
    record_event(db, "key.added", "a-subject", {}, row=("keys", "key_id = ?", (row["key_id"],)))


def _unlisted(db: Session) -> None:
    """A listed namespace's claim made pending again, its row chained: its public statements
    then name versions nobody may read."""
    db.all("UPDATE hub_claims SET status = 'pending' WHERE namespace = 'north'")
    record_event(db, "namespace.claimed", "namespace:north", {},
                 row=("claims", "namespace = ?", ("north",)))  # fmt: skip


def _with_nul() -> bytes:
    """An archive one of whose covered files holds a NUL byte: nothing else of it is read."""
    made, data = io.BytesIO(), b"id: \0"
    with tarfile.open(fileobj=made, mode="w:gz") as tar:
        member = tarfile.TarInfo("agent/agent.yaml")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return made.getvalue()


def _nul_archive(db: Session) -> None:
    db.all(
        "UPDATE hub_archives SET data = ? WHERE archive_sha256 = (SELECT archive_sha256 "
        "FROM hub_versions WHERE namespace = 'acme' AND version = '1.0.0')",
        (_with_nul(),),
    )


def _resigned(**fields: bytes) -> Plant:
    """The last signed head saying otherwise, signed by the log's own key."""

    def plant(db: Session) -> None:
        row = db.all("SELECT size, time, note FROM hub_log_heads ORDER BY size, time")[-1]
        with_key = [Ed25519PrivateKey.from_private_bytes(LOG_SEED)]
        origin, size, root, time, recalls = row["note"].split("\n")[:5]
        said = fmt.Head(origin, int(size), base64.b64decode(root), int(time.split()[1]),
                        base64.b64decode(recalls.split()[1]))  # fmt: skip
        changed = replace(said, **fields)  # type: ignore[arg-type]
        db.all(
            "UPDATE hub_log_heads SET root = ?, note = ? WHERE size = ? AND time = ?",
            (changed.root, fmt.signed(fmt.head_text(changed), origin, with_key), said.size,
             said.time),
        )  # fmt: skip

    return plant


def _unstated_recall(db: Session) -> None:
    """A listed version recalled on the chain with no public statement of it."""
    version = {"namespace": "acme", "name": "router", "version": "1.0.0"}
    _insert(db, "hub_yanks", {**version, "record": "{}", "created_at": "now"})
    record_event(
        db, "agent.recalled", "acme/router@1.0.0", {"agent": "acme/router", "version": "1.0.0"},
        row=("yanks", "namespace = ? AND name = ? AND version = ?", tuple(version.values())),
    )  # fmt: skip


def _unstated_version(version: str) -> Plant:
    """A version of a listed namespace submitted on the chain with no public statement."""

    def plant(db: Session) -> None:
        row = next(row for row in _rows(db, "hub_versions") if row["namespace"] == "acme")
        _insert(db, "hub_versions", {**row, "version": version})
        record_event(
            db, "agent.submitted", f"acme/router@{version}",
            {"agent": "acme/router", "version": version},
            row=("versions", "namespace = ? AND version = ?", ("acme", version)),
        )  # fmt: skip

    return plant


def _ungrammatical_version(db: Session) -> None:
    """The same of a version whose name is outside the grammar: this release's writer refuses
    its event (`check_event`), so it is chained past that check, as a tampered store can hold it."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(registry_module.publications, "check_event", lambda *_: None)
        _unstated_version("not a version")(db)


def _later_smaller_head(db: Session) -> None:
    """A head of one leaf less, true of the tree and signed by the log's own key, a millisecond
    after the last one: every larger head is then earlier than the head before it."""
    last = db.all("SELECT size, time, note FROM hub_log_heads ORDER BY size, time")[-1]
    origin, recalls = (last["note"].split("\n")[at] for at in (0, 4))
    tree = log_module.stored_tiles(db, last["size"], layout=log_module.REGISTRY)
    size = last["size"] - 1
    said = fmt.Head(origin, size, log_module.Tiles(size, tree.tile).root(), last["time"] + 1,
                    base64.b64decode(recalls.split()[1]))  # fmt: skip
    with_key = [Ed25519PrivateKey.from_private_bytes(LOG_SEED)]
    note = fmt.signed(fmt.head_text(said), origin, with_key)
    _insert(db, "hub_log_heads",
            {"size": said.size, "time": said.time, "root": said.root, "note": note})  # fmt: skip


_EIGHTH = "(SELECT seq FROM hub_events ORDER BY seq LIMIT 1 OFFSET 7)"
_LINK = _sql((f"UPDATE hub_events SET prev_hash = ? WHERE seq = {_EIGHTH}", ("f" * 64,)))
_EVENT = _sql((f"UPDATE hub_events SET subject = 'another' WHERE seq = {_EIGHTH}", ()))
_BAD_ARCHIVE = _sql(
    ("UPDATE hub_archives SET data = ? WHERE archive_sha256 = (SELECT MAX(archive_sha256) "
     "FROM hub_archives)", (b"not an archive",)),
)  # fmt: skip
_NO_ARCHIVE = _sql(("DELETE FROM hub_archives", ()))
_NO_ORIGIN = _sql(("DELETE FROM hub_meta WHERE key = 'log.origin'", ()))
_HEAD_TIME = _sql(
    ("UPDATE hub_log_heads SET time = time - 1 WHERE time = (SELECT MAX(time) FROM hub_log_heads)",
     ())
)  # fmt: skip

PLANTS: dict[str, Plant] = {
    "nothing": _sql(),
    "link": _LINK,
    "event": _EVENT,
    "last event removed": _sql(
        ("DELETE FROM hub_events WHERE seq = (SELECT MAX(seq) FROM hub_events)", ())
    ),
    "first event removed": _sql(
        ("DELETE FROM hub_events WHERE seq = (SELECT MIN(seq) FROM hub_events)", ())
    ),
    **{f"{kind} changed": _changed(kind) for kind in ROWS},
    **{f"{kind} removed": _removed(kind) for kind in ROWS},
    **{f"{kind} unchained": _unchained(kind) for kind in ROWS},
    "statements": _unlisted,
    "statement of a version": _unstated_version("9.9.9"),
    "statement of a version no grammar names": _ungrammatical_version,
    "statement of a recall": _unstated_recall,
    "archive": _BAD_ARCHIVE,
    "archive with a NUL byte": _nul_archive,
    # The last version written is the first by key: the count names them by key.
    "archive with a NUL byte, of two versions": _both(_unstated_version("0.9.0"), _nul_archive),
    "archives removed": _NO_ARCHIVE,
    "key under another's id": _rechained("hub_keys", "key.added"),
    "key that does not read": _misread_key,
    "site key under another's id": _rechained("hub_site_keys", "site.key_added"),
    "log origin": _NO_ORIGIN,
    "log head": _HEAD_TIME,
    "log head earlier than a smaller one": _later_smaller_head,
    "log heads removed": _sql(("DELETE FROM hub_log_heads", ())),
    "log head's root": _resigned(root=bytes(32)),
    "log head's recalls": _resigned(recalls=bytes(32)),
    "log bridge": _sql(("UPDATE hub_log_leaves SET leaf = -1 WHERE leaf = 0", ())),
    # Of several faults the first in the verifier's own order is the one it names.
    "all of a kind": _both(_unchained("keys"), _removed("keys"), _changed("keys")),
    "removed and changed": _both(_removed("reviews"), _changed("reviews")),
    "two kinds": _both(_changed("namespaces"), _unchained("tickets")),
    "event and rows": _both(_EVENT, _unchained("namespaces"), _BAD_ARCHIVE),
    "row and archive": _both(_changed("key_revocations"), _NO_ARCHIVE),
    "archive and key": _both(_BAD_ARCHIVE, _rechained("hub_keys", "key.added")),
    "key and log": _both(_rechained("hub_site_keys", "site.key_added"), _HEAD_TIME),
}


def _signed(target: str, moved: Any) -> None:
    """Three signed heads, of which the last two are heartbeats."""
    with RegistryStore(target) as store:
        writer = RegistryLog(store).integrator()
        for _ in range(3):
            assert writer.turn(heartbeat=True).signed
            moved.step(seconds=61)


@contextmanager
def built(
    database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[RegistryStore, Any]]:
    with target_of(database, tmp_path) as target, fixed_draws(monkeypatch) as moved:
        monkeypatch.setattr(RegistryLog, "start", lambda self: None)
        scenario(target, moved, tmp_path, monkeypatch)
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(LOG_SEED).decode())
        _signed(target, moved)
        with RegistryStore(target) as store:
            yield store, moved


class _Undone(Exception):
    pass


@contextmanager
def planted(store: RegistryStore, plant: Plant, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`plant` run in a session that never commits, which `verify` reads in: what it finds is
    the planted database, and the next plant starts from the sound one."""
    try:
        with store._db.session(exclusive=True) as db:
            plant(db)

            @contextmanager
            def inside(*, long: bool = False) -> Iterator[Session]:
                yield db

            with monkeypatch.context() as patched:
                patched.setattr(store._db, "snapshot", inside)
                yield
            raise _Undone
    except _Undone:
        pass


def _paged(monkeypatch: pytest.MonkeyPatch, size: int | None) -> None:
    if size is not None:
        monkeypatch.setattr(registry_module, "_VERIFY_PAGE", size)
        monkeypatch.setattr(registry_module, "_VERIFY_BATCH", size)
        monkeypatch.setattr(log_module, "_HEADS_PAGE", size)


@pytest.mark.parametrize("database", ["sqlite", "postgres"])
def test_every_page_size_answers_as_the_whole_read_did(
    database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with built(database, tmp_path, monkeypatch) as (store, _):
        with store._db.snapshot() as db:
            events = db.all("SELECT hash FROM hub_events ORDER BY seq")
        heads = {"none": None, "fifth": events[4]["hash"], "last": events[-1]["hash"],
                 "unknown": "0" * 64}  # fmt: skip

        def answers(size: int | None = None) -> dict[str, Any]:
            found: dict[str, Any] = {}
            for n, (name, plant) in enumerate(PLANTS.items()):
                # Each statement is a round trip on Postgres: a fault of one kind's rows is
                # planted there at one of the small sizes, in turn, and on SQLite at each.
                alone = name.partition(" ")[0] in ROWS and database == "postgres"
                if alone and size not in (None, SIZES[n % 4]):
                    continue
                with planted(store, plant, monkeypatch):
                    found[name] = store.verify(nul_bytes=True)
                    if name in ("nothing", "event", "namespaces changed", "log head"):
                        for stated, head in heads.items():
                            found[f"{name}, {stated} head"] = store.verify(head=head)
            return found

        if os.environ.get("MENDARI_REGISTRY_VERIFY") == "update":
            FROZEN.write_text(json.dumps(answers(), indent=1, sort_keys=True) + "\n")
        expected = json.loads(FROZEN.read_text())
        assert expected["nothing"]["ok"] and not any(
            expected[name]["ok"] for name in PLANTS if name != "nothing"
        )
        for size in SIZES:
            with monkeypatch.context() as patched:
                _paged(patched, size)
                found = answers(size)
            assert size is not None or found.keys() == expected.keys()
            for name, answer in found.items():
                assert answer == expected[name], (name, size)


class _Row(dict[str, Any]):
    """A row that says when it is let go."""


class _Data(bytes):
    """An archive's bytes, which say when they are: `bytes` of them is them."""

    living = 0

    def __new__(cls, data: bytes) -> _Data:
        cls.living += 1
        return super().__new__(cls, data)

    def __bytes__(self) -> bytes:
        return self

    def __del__(self) -> None:
        type(self).living -= 1


@contextmanager
def _watched(
    store: RegistryStore, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[tuple[str, int]]]:
    """Each statement of a `verify`, with how many rows it gave; and no row of one is held when
    the next is read, but for what the log's own walk reads (`core/log/tiles.py`)."""
    reads: list[tuple[str, int]] = []
    held: list[weakref.ref[_Row]] = []
    snapshot = store._db.snapshot

    @contextmanager
    def watch(*, long: bool = False) -> Iterator[Session]:
        assert long
        with snapshot(long=long) as db:
            query = db.all

            def read(sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
                assert not any(row() is not None for row in held), sql
                assert not _Data.living, sql
                held.clear()
                rows = [_Row(row) for row in query(sql, params)]
                reads.append((sql, len(rows)))
                if " FROM hub_archives" in sql:
                    for row in rows:
                        row["data"] = _Data(row["data"])
                if registry_stage(sql) not in ("log", "other"):
                    held.extend(weakref.ref(row) for row in rows)
                return list(rows)

            monkeypatch.setattr(db, "all", read)
            yield db

    with monkeypatch.context() as patched:
        patched.setattr(store._db, "snapshot", watch)
        yield reads


@pytest.mark.parametrize("database", ["sqlite", "postgres"])
def test_one_page_and_one_archive_are_in_memory_at_a_time(
    database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever its history, `verify` holds the rows of one page, and the bytes of one archive;
    and a stage asks the database once a page."""
    with built(database, tmp_path, monkeypatch) as (store, _):
        expected = json.loads(FROZEN.read_text())["nothing"]
        with store._db.snapshot() as db:
            counts = {
                table: int(db.all(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])
                for table in ("hub_events", "hub_archives", "hub_log_heads",
                              *(table for table, _ in ROWS.values()))
            }  # fmt: skip
        assert counts["hub_events"] == 75 and counts["hub_archives"] == 5
        for size in (3, None):
            with monkeypatch.context() as patched, _watched(store, monkeypatch) as reads:
                _paged(patched, size)
                assert store.verify(nul_bytes=True) == expected
            asked = Counter(registry_stage(sql) for sql, _ in reads)
            for table, count in counts.items():
                page = 1 if table == "hub_archives" else size
                passes = 2 if table == "hub_versions" else 1  # its rows, then its statements
                pages = 1 if page is None else count // page + 1
                assert asked[table] == passes * pages, (table, size)
            assert max(n for sql, n in reads if registry_stage(sql) == "hub_archives") == 1
            if size is not None:
                assert (
                    max(n for sql, n in reads if registry_stage(sql) not in ("log", "other"))
                    == size
                )
            assert not any("SELECT *" in sql for sql, _ in reads)


def test_a_row_under_a_null_key_hides_none_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite takes a NULL in a primary key that is text: the pages go on past such a row."""
    with RegistryStore(tmp_path / "registry.db") as store:
        for name in ("acme", "north", "south"):
            store.create_namespace(name, "community", name)
        with store._db.session(exclusive=True) as db:
            for planted_name in (None, "extra", None):
                _insert(db, "hub_namespaces", {
                    "name": planted_name, "publisher_type": "community", "display_name": "extra",
                    "created_at": "now",
                })  # fmt: skip
        for size in SIZES:
            with monkeypatch.context() as patched:
                _paged(patched, size)
                assert store.verify()["problem"] == "2 of the namespaces have no chained event"
