# SPDX-License-Identifier: Apache-2.0
"""What a file and a backup keep of an item its store has erased. Read outside the product."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision
from tests.conftest import POSTGRES_URL, encrypted_store, message
from tests.support.data_lifetime_scan import inspect_store
from tests.test_held_texts import MODES, of
from tests.test_restore import a_new_database

# Long enough that the shorter row written in its place cannot cover its beginning.
HEAD, TAIL = "synthetic-première-61", "synthetic-dernière-62"
NOTE = f"{HEAD} {'synthetic filler ' * 40}{TAIL}"
INPUT = "synthetic-entrée-63"


def _escaped(text: str) -> bytes:
    return json.dumps(text)[1:-1].encode()


def _held(path: Path, needles: dict[str, bytes]) -> dict[str, set[str]]:
    """Which needles the main file and the write-ahead log hold, as bytes, whatever page, row or
    freed space they are in."""
    found = {}
    for name, file in (("main", path), ("wal", Path(f"{path}-wal"))):
        raw = file.read_bytes() if file.exists() else b""
        found[name] = {key for key, needle in needles.items() if needle in raw}
    return found


def _checkpoint(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)


@contextmanager
def _kept_open(path: Path) -> Iterator[None]:
    """Another reader, as a second process is: the log then outlives each of the store's own
    sessions on Python 3.11 too, whose store keeps no connection between them."""
    with closing(sqlite3.connect(path)) as db:
        db.execute("SELECT COUNT(*) FROM settings").fetchone()
        yield


@pytest.mark.parametrize("secure", [False, True], ids=["stock", "secure_delete"])
@pytest.mark.parametrize("mode", ["off", "encrypt"])
def test_retained_sqlite_pages(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, mode: str, secure: bool
) -> None:
    """SQLite alone: an erased value's bytes stay in freed page space until something else is
    written there, unless SQLite was built to overwrite them. Some builds are (Debian's), so
    each connection is set here as each kind of build leaves it. The product sets neither."""
    path = tmp_path / "pages.sqlite"
    opening = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        made = opening(*args, **kwargs)
        made.execute(f"PRAGMA secure_delete = {int(secure)}").fetchall()
        return made

    monkeypatch.setattr(sqlite3, "connect", connect)
    encrypted = mode == "encrypt"
    with AuditStore(path, phi=MODES[mode]) as store, _kept_open(path):
        case = Decision(triage_agent, store=store)(message(INPUT))
        _checkpoint(path)
        store.record_feedback(case.id, rating="up", reporter="rater", note=NOTE)
        with store._db.snapshot() as db:
            (note,) = db.all("SELECT sealed FROM notes")
            inputs = db.all("SELECT ciphertext FROM decision_inputs")
        cell = note["sealed"].encode()
        needles = {"cell": cell}
        if encrypted:
            needles |= {"head": cell[:64], "input": inputs[0]["ciphertext"].encode()}
        else:
            needles |= {"head": _escaped(HEAD), "tail": _escaped(TAIL)}
        # In neither mode is either text anywhere in the plain form it was typed in.
        absent = {f"raw {text}": text.encode() for text in (HEAD, TAIL, INPUT)}
        if encrypted:
            absent |= {f"escaped {text}": _escaped(text) for text in (HEAD, TAIL, INPUT)}
        everything = set(needles)

        def held() -> dict[str, set[str]]:
            assert _held(path, absent) == {"main": set(), "wal": set()}
            return _held(path, needles)

        # The controls: a live note is found in the log, then, once folded, in the main file.
        first = {"input"} if encrypted else set()
        assert held() == {"main": first, "wal": everything - first}
        _checkpoint(path)
        assert held() == {"main": everything, "wal": set()}

        erased = store.erase_input(case.id, erased_by="operator", reason="request")
        assert erased["input"] == encrypted and len(erased["notes"]) == 1
        marks = {"head": HEAD, "tail": TAIL}
        assert not inspect_store(path, store.phi, marks)  # no row has it
        # Until a checkpoint the main file is as it was. What the new pages already carry of
        # the erased values is what they will leave in it.
        residue = set() if secure else ({"head", "input"} if encrypted else {"head"})
        assert held() == {"main": everything, "wal": residue}
        _checkpoint(path)
        assert held() == {"main": residue, "wal": set()}
        assert store.verify(notes=True)["ok"]
    assert held() == {"main": residue, "wal": set()}
    if encrypted and not secure:
        # Whole: the deleted row's seal still opens for whoever holds the file and the key.
        raw, token = path.read_bytes(), needles["input"]
        at = raw.index(token)
        assert store.phi.decrypt(case.id, raw[at : at + len(token)].decode()) == message(INPUT)


@pytest.mark.parametrize("mode", ["off", "encrypt"])
def test_an_erasure_before_any_checkpoint_leaves_the_log_whole(
    tmp_path: Path, triage_agent: Agent, mode: str
) -> None:
    """Whatever the build: the log is appended to, so the frame that brought the note in is
    there until a checkpoint, and the last connection to close makes one."""
    path = tmp_path / "frames.sqlite"
    with AuditStore(path, phi=MODES[mode]) as store, _kept_open(path):
        case = Decision(triage_agent, store=store)(message(INPUT))
        _checkpoint(path)
        store.record_feedback(case.id, rating="up", reporter="rater", note=NOTE)
        with store._db.snapshot() as db:
            (note,) = db.all("SELECT sealed FROM notes")
        cell = {"cell": note["sealed"].encode()}
        store.erase_input(case.id, erased_by="operator", reason="request")
        assert _held(path, cell) == {"main": set(), "wal": {"cell"}}
    assert not Path(f"{path}-wal").exists()
    assert _held(path, cell) == {"main": set(), "wal": set()}


@contextmanager
def _backups(target: str, tmp_path: Path) -> Iterator[list[str]]:
    """The store as the runbook backs it up (`tests/test_restore.py` runs the same commands),
    restored elsewhere on demand. For SQLite also its files, copied while it is open."""
    if not target.startswith("postgresql://"):
        made, files = tmp_path / "backup.sqlite", tmp_path / "files.sqlite"
        with closing(sqlite3.connect(target)) as source, closing(sqlite3.connect(made)) as copy:
            source.backup(copy)
        for suffix in ("", "-wal"):
            shutil.copyfile(f"{target}{suffix}", f"{files}{suffix}")
        yield [str(made), str(files)]
        return
    dump, restore = shutil.which("pg_dump"), shutil.which("pg_restore")
    if dump is None or restore is None:
        if os.environ.get("CI"):
            pytest.fail("CI runs the restore witness: pg_dump and pg_restore must be installed")
        pytest.skip("pg_dump and pg_restore are not installed")
    schema = target.rpartition("%3D")[2]
    archive = tmp_path / "before.dump"
    subprocess.run(
        [dump, "--format=custom", f"--schema={schema}", f"--file={archive}", POSTGRES_URL],
        check=True,
    )
    with a_new_database() as fresh:
        subprocess.run([restore, "--no-owner", f"--dbname={fresh}", str(archive)], check=True)
        separator = "&" if "?" in fresh else "?"
        yield [f"{fresh}{separator}options=-csearch_path%3D{schema}"]


def test_retained_restore(db_target: str, tmp_path: Path, triage_agent: Agent) -> None:
    """A backup from before an erasure brings the item back. Nothing in the copy, nor beside
    it, says the item was erased: the chain verifies, and its reader opens both texts."""
    marks = {"input": INPUT, "note": HEAD}
    with encrypted_store(db_target) as store:
        case = Decision(triage_agent, store=store)(message(INPUT))
        store.record_feedback(case.id, rating="up", reporter="rater", note=NOTE)
        before = inspect_store(db_target, store.phi, marks)
        assert before == {"input": ["decision_inputs.ciphertext"], "note": ["notes.sealed"]}
        with _backups(db_target, tmp_path) as copies:
            assert store.erase_input(case.id, erased_by="operator", reason="request")["input"]
            assert not inspect_store(db_target, store.phi, marks)
            assert len(of(store, case.id, "input.erased")) == 1
            for copy in copies:
                with encrypted_store(copy) as restored:
                    assert inspect_store(copy, restored.phi, marks) == before
                    shown = restored.get(case.id, reader="reviewer")
                    assert shown and shown["record"]["input"] == message(INPUT)
                    assert [e["note"] for e in shown["events"] if e.get("note")] == [NOTE]
                    assert not of(restored, case.id, "input.erased")
                    verified = restored.verify(notes=True)
                    assert verified["ok"] and verified["notes"] == {
                        "checked": 1,
                        "erased": 0,
                        "unchecked": 0,
                    }
                    # The erasure is the operator's to make again. The copy takes it.
                    restored.erase_input(case.id, erased_by="operator", reason="request")
                    assert not inspect_store(copy, restored.phi, marks)
                    assert restored.verify(notes=True)["ok"]
