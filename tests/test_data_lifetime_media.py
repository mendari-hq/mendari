# SPDX-License-Identifier: Apache-2.0
"""What a file and a backup keep of an item its store has erased. Read outside the product."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import Agent, AuditStore, Decision
from mendari.cli import main
from mendari.core import telemetry
from mendari.core.recovery import erasures
from mendari.core.recovery.records import RESTORE_ID
from mendari.core.written import WrittenStore
from mendari.errors import MendariError
from mendari.server import wal_retry
from mendari.server.app import create_app
from mendari.server.wal_retry import WalRetry
from tests.conftest import POSTGRES_URL, encrypt_mode, encrypted_store, message, signed_in
from tests.support.data_lifetime_scan import inspect_store
from tests.support.otel_capture import Capture
from tests.support.timing import time_bound
from tests.test_held_texts import MODES, of
from tests.test_restore import a_new_database

# Long enough that the shorter row written in its place cannot cover its beginning.
HEAD, TAIL = "synthetic-première-61", "synthetic-dernière-62"
NOTE = f"{HEAD} {'synthetic filler ' * 40}{TAIL}"
INPUT = "synthetic-entrée-63"
# What an erasure's attempt to truncate the log is counted as (`core/telemetry.py`).
WAL, OUTCOME = "mendari.store.wal_truncations", "mendari.wal.outcome"
ATTEMPT = "mendari.wal.attempt"
# The lock's bound where nothing may wait for it, and how soon what does not wait ends: half of
# it. Seconds, since the work writes to disk: a shared runner took 3.35 s over what a quiet
# machine does in 20 ms, and a wait would take the 30.
LOCK_WAIT_S = 30.0
NO_WAIT_S = time_bound(LOCK_WAIT_S / 2)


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
    """Simulate both SQLite defaults. Each writer must clear freed page space in either case.
    The old main file can still hold the value until the new pages replace it."""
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
        # The erasure truncated the log at once (no reader held it): its new pages, which
        # carry nothing of the erased values, are in the main file already.
        assert held() == {"main": set(), "wal": set()}
        _checkpoint(path)
        assert held() == {"main": set(), "wal": set()}
        assert store.verify(notes=True)["ok"]
    assert held() == {"main": set(), "wal": set()}


def _cells(store: AuditStore, sql: str) -> dict[str, bytes]:
    """The stored cells a query names, as bytes: what a file holds of them, sealed or not."""
    with store._db.snapshot() as db:
        return {
            f"cell{i}": str(next(iter(row.values()))).encode() for i, row in enumerate(db.all(sql))
        }


def _wal_size(path: Path) -> int:
    wal = Path(f"{path}-wal")
    return wal.stat().st_size if wal.exists() else 0


def _erase(store: AuditStore, path: Path, how: str, triage_agent: Agent) -> dict[str, bytes]:
    """Write a text and erase it as `how` does on the request path. A note (`input`, `note`) is
    still in the log's frames when it is erased; a round's texts are folded into the main file
    first, so that the close's own frames follow them. Returns the needles the erased text left
    (its stored cells), each shown held before the erasure. `path`: the store's file."""
    if how == "round":
        from tests.test_data_lifetime_grading import _assign
        from tests.test_improvement_sources import ORG_A

        round_id = _assign(store)[0]
        cells = _cells(store, "SELECT body FROM written_items")
        _checkpoint(path)
        assert cells and _held(path, cells)["main"] == set(cells)  # the control
        # Written again in the log by the close's own pages, then truncated with them.
        assert WrittenStore(store).close(round_id, by="operator", org=ORG_A)["erased"] == 1
        return cells
    case = Decision(triage_agent, store=store)(message(INPUT))
    store.record_feedback(case.id, rating="up", reporter="rater", note=NOTE)
    cells = _cells(store, "SELECT sealed FROM notes")
    assert cells and _held(path, cells)["wal"] == set(cells)  # the control
    if how == "note":
        with store._db.snapshot() as db:
            (note,) = db.all("SELECT id FROM notes")
        store.erase_note(note["id"], erased_by="operator", reason="request")
    else:
        store.erase_input(case.id, erased_by="operator", reason="request")
    return cells


@pytest.mark.parametrize("how", ["input", "note", "round"])
@pytest.mark.parametrize("mode", ["off", "encrypt"])
def test_an_erasure_truncates_the_log(
    tmp_path: Path, triage_agent: Agent, mode: str, how: str
) -> None:
    """The log is appended to, so the frame that brought a text in outlives its erasure until
    a checkpoint: each erasure on the request path tries a truncating one at once, and with
    no reader in the way the text is in neither file when the erasure answers."""
    path = tmp_path / "frames.sqlite"
    heard = Capture()
    with (
        AuditStore(path, phi=MODES[mode]) as store,
        _kept_open(path),
        telemetry.override(meter_provider=heard.meter_provider),
    ):
        cells = _erase(store, path, how, triage_agent)
        assert _held(path, cells) == {"main": set(), "wal": set()}
        assert _wal_size(path) == 0
        assert heard.total(WAL, **{OUTCOME: "truncated"}) >= 1
        assert heard.total(WAL, **{OUTCOME: "incomplete"}) == 0
    assert _held(path, cells) == {"main": set(), "wal": set()}


def test_a_reader_s_snapshot_never_stalls_an_erasure(
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A reader holding a snapshot keeps the log's frames from being folded and truncated. The
    erasure does not wait for it (no busy wait at all), says the truncation was incomplete,
    and answers as it always does; the purge waits for it, says so when it still could not, and
    truncates the log once the reader is gone."""
    path = tmp_path / "held.sqlite"
    heard = Capture()
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", f"{LOCK_WAIT_S:g}")  # a wait would show
    with (
        AuditStore(path) as store,
        telemetry.override(meter_provider=heard.meter_provider),
        closing(sqlite3.connect(path, isolation_level=None)) as reader,
    ):
        case = Decision(triage_agent, store=store)(message(INPUT))
        store.record_feedback(case.id, rating="up", reporter="rater", note=NOTE)
        cells = _cells(store, "SELECT sealed FROM notes")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM notes").fetchone()  # its snapshot holds the log
        started = time.perf_counter()
        erased = store.erase_input(case.id, erased_by="operator", reason="request")
        assert time.perf_counter() - started < NO_WAIT_S
        assert set(erased) == {
            "decision_id",
            "input",
            "notes",
            "reason",
            "erased_by",
            "erased_at",
            "still_in_chain",
        }
        assert heard.total(WAL, **{OUTCOME: "incomplete"}) == 1
        assert heard.total(WAL, **{OUTCOME: "truncated"}) == 0
        assert _held(path, cells)["wal"] == set(cells)
        # The purge waits for the reader (the lock's bound), and says it could not truncate.
        monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.2")
        capsys.readouterr()
        assert main(["phi", "purge", "--days", "30", "--db", str(path)]) == 1
        refused = capsys.readouterr()
        assert "write-ahead log" in refused.err and "could not be truncated" in refused.err
        assert _held(path, cells)["wal"] == set(cells)
        reader.execute("ROLLBACK")
        assert main(["phi", "purge", "--days", "30", "--db", str(path)]) == 0
        assert "write-ahead log truncated" in capsys.readouterr().out
        assert _held(path, cells) == {"main": set(), "wal": set()}
        assert _wal_size(path) == 0
        assert store.verify(notes=True)["ok"]


def test_the_scheduled_purge_truncates_a_sqlite_log(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retention route, where a SQLite server is asked for it, waits for a truncating
    checkpoint as the command does and says whether it completed; one that did not makes the
    run partial."""
    from tests.test_hosted_data import CRON, sign_in_env

    path = tmp_path / "route.sqlite"
    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    monkeypatch.setenv("CRON_SECRET", CRON)
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.2")
    with encrypted_store(path) as store:
        Decision(triage_agent, store=store)(message(INPUT))
    with (
        TestClient(create_app(db_path=str(path)), base_url="https://mendari.test") as client,
        closing(sqlite3.connect(path, isolation_level=None)) as reader,
    ):
        asked = {"authorization": f"Bearer {CRON}"}
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM decisions").fetchone()
        held = client.get("/api/internal/retention", headers=asked)
        assert held.status_code == 200, held.text
        assert held.json()["wal"] == "incomplete"
        with encrypted_store(path) as recorded:
            run = recorded.runs()["retention"]
        assert (run["outcome"], run["detail"]) == ("partial", "wal")
        reader.execute("ROLLBACK")
        done = client.get("/api/internal/retention", headers=asked)
        assert done.status_code == 200, done.text
        # Truncated before the run's own record, which is all the log holds after it.
        assert done.json()["wal"] == "truncated"


def test_a_retry_finishes_what_an_erasure_left_and_never_waits(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What an erasure's own attempt could not truncate (a reader's snapshot held the log) is
    held for the server's retry: with the reader still there the retry gives up at once and
    says so, counted `incomplete`; once the reader is gone it truncates, counted `truncated`;
    and then it has nothing to do, tries nothing and counts nothing, however often it runs, nor
    for a log that only writes since (no erasure's) fill."""
    path = tmp_path / "retried.sqlite"
    heard = Capture()
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", f"{LOCK_WAIT_S:g}")  # a wait would show
    with (
        AuditStore(path) as store,
        telemetry.override(meter_provider=heard.meter_provider),
        closing(sqlite3.connect(path, isolation_level=None)) as reader,
    ):
        retry = WalRetry(store)
        assert retry.step() is None  # nothing held yet: nothing tried
        case = Decision(triage_agent, store=store)(message(INPUT))
        store.record_feedback(case.id, rating="up", reporter="rater", note=NOTE)
        cells = _cells(store, "SELECT sealed FROM notes")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM notes").fetchone()  # its snapshot holds the log
        store.erase_input(case.id, erased_by="operator", reason="request")
        assert heard.total(WAL, **{OUTCOME: "incomplete", ATTEMPT: "erasure"}) == 1
        assert _held(path, cells)["wal"] == set(cells)  # the control: the erasure left them
        for _ in range(2):  # the reader still there: said, at once, and tried again next time
            started = time.perf_counter()
            assert retry.step() is False
            assert time.perf_counter() - started < NO_WAIT_S
            assert _held(path, cells)["wal"] == set(cells)
        assert heard.total(WAL, **{OUTCOME: "incomplete", ATTEMPT: "retry"}) == 2
        reader.execute("ROLLBACK")
        assert retry.step() is True
        assert _held(path, cells) == {"main": set(), "wal": set()}
        assert _wal_size(path) == 0
        assert heard.total(WAL, **{OUTCOME: "truncated", ATTEMPT: "retry"}) == 1
        attempts = heard.total(WAL)
        assert retry.step() is None and retry.step() is None  # done: idempotent
        Decision(triage_agent, store=store)(message(INPUT))
        assert _wal_size(path) > 0
        assert retry.step() is None  # a log no erasure left is the checkpoints' own business
        assert heard.total(WAL) == attempts == 4
        assert store.verify(notes=True)["ok"]


def test_a_store_that_opens_on_a_log_it_did_not_write_holds_it(
    tmp_path: Path, triage_agent: Agent
) -> None:
    """What an erasure left held is a note of the store that made it, gone when its process
    stops: a store that opens while another connection keeps a log of the file's (another
    process's reader, so the log outlived that close) cannot know whose frames it holds, and
    holds it for the retry, which truncates it once that reader is gone. A store that opens with
    no log (a file nothing else has open) holds nothing."""
    path = tmp_path / "restarted.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as reader:
        with AuditStore(path) as first:
            case = Decision(triage_agent, store=first)(message(INPUT))
            first.record_feedback(case.id, rating="up", reporter="rater", note=NOTE)
            cells = _cells(first, "SELECT sealed FROM notes")
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM notes").fetchone()  # its snapshot holds the log
            first.erase_input(case.id, erased_by="operator", reason="request")
            assert first.retry_wal() is False  # held by the store that made it
        assert _held(path, cells)["wal"] == set(cells)  # the control: its close was not the last
        with AuditStore(path) as restarted:
            retry = WalRetry(restarted)
            assert retry.step() is False  # the reader still there
            assert _held(path, cells)["wal"] == set(cells)
            reader.execute("ROLLBACK")
            assert retry.step() is True
            assert _held(path, cells) == {"main": set(), "wal": set()}
            assert retry.step() is None
    assert _wal_size(path) == 0
    with AuditStore(path) as quiet:  # nothing else has the file open: no log, nothing held
        assert quiet.retry_wal() is None


def test_a_completed_attempt_releases_the_log_and_a_failed_retry_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Any attempt that completes (a purge's, another erasure's) releases what was held, so the
    retry has nothing left to do; one that raises (a disk that fails) is incomplete, logged by
    its type alone, and holds the log for the next retry, whose thread goes on."""
    from mendari.core.db import SqliteBackend

    def broken(self: SqliteBackend, *, wait: bool) -> bool:
        raise OSError("synthetic-disk-gone")

    path = tmp_path / "released.sqlite"
    with (
        AuditStore(path) as store,
        closing(sqlite3.connect(path, isolation_level=None)) as writer,
    ):
        writer.execute("BEGIN IMMEDIATE")
        assert store.truncate_wal(wait=False) is False  # held
        writer.execute("ROLLBACK")
        assert store.truncate_wal(wait=True) is True  # a purge: released
        assert store.retry_wal() is None
        with monkeypatch.context() as patched:
            patched.setattr(SqliteBackend, "_checkpoint", broken)
            assert store.truncate_wal(wait=False) is False
            assert WalRetry(store).step() is False
        assert "OSError" in caplog.text and "synthetic-disk-gone" not in caplog.text
        assert store.retry_wal() is True
        assert store.retry_wal() is None


def test_nothing_the_retry_meets_ends_its_thread(caplog: pytest.LogCaptureFixture) -> None:
    """An attempt that raises is read as incomplete and logged by its type alone; the thread,
    started once however often it is asked, tries again at its next turn, and ends at the
    stop."""

    class Failing:
        calls = 0

        def retry_wal(self) -> bool | None:
            self.calls += 1
            if self.calls == 1:
                raise OSError("synthetic-disk-gone")
            return None

    failing = Failing()
    retry = WalRetry(failing, every_s=0.01)
    retry.start()
    retry.start()
    until = time.monotonic() + time_bound(5.0)
    while failing.calls < 3:
        assert time.monotonic() < until and retry.running
        time.sleep(0.01)
    retry.stop()
    assert not retry.running
    assert "OSError" in caplog.text and "synthetic-disk-gone" not in caplog.text


def test_the_server_retries_on_a_schedule_of_its_own(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SQLite server runs the retry on a thread of its own: an erasure through the API that a
    reader's snapshot kept from truncating the log answers at once, the retry never stalls the
    server's requests while the reader stays, and once the reader is gone the erased text is in
    neither file, without a purge or anything else asked for."""
    from tests.test_hosted_data import sign_in_env

    path = tmp_path / "server.sqlite"
    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", f"{LOCK_WAIT_S:g}")  # a wait would show
    monkeypatch.setattr(wal_retry, "RETRY_S", 0.05)
    with (
        TestClient(create_app(db_path=str(path)), base_url="https://mendari.test") as client,
        encrypted_store(path) as people,
        closing(sqlite3.connect(path, isolation_level=None)) as reader,
    ):
        assert client.app.state.wal_retry.running  # type: ignore[attr-defined]
        admin = signed_in(people, role="admin")
        decided = client.post(
            f"/api/agents/{triage_agent.id}/decide", json=message(INPUT), headers=admin
        )
        assert decided.status_code == 200, decided.text
        cells = _cells(people, "SELECT ciphertext FROM decision_inputs")
        assert cells and _held(path, cells)["wal"] == set(cells)  # the control
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM decisions").fetchone()
        started = time.perf_counter()
        erased = client.post(
            f"/api/audit/{decided.json()['id']}/erase", json={"reason": "request"}, headers=admin
        )
        assert erased.status_code == 200, erased.text
        time.sleep(0.3)  # several retries, each kept by the reader
        assert _held(path, cells)["wal"] == set(cells)
        again = client.post(
            f"/api/agents/{triage_agent.id}/decide", json=message(INPUT), headers=admin
        )
        assert again.status_code == 200, again.text
        assert time.perf_counter() - started < NO_WAIT_S
        reader.execute("ROLLBACK")
        until = time.monotonic() + time_bound(10.0)
        while _held(path, cells) != {"main": set(), "wal": set()}:
            assert time.monotonic() < until, "the server's retry never truncated the log"
            time.sleep(0.05)
        assert people.verify()["ok"]
    assert _held(path, cells) == {"main": set(), "wal": set()}


def test_a_postgres_store_has_no_log_of_its_own_to_truncate(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres keeps its write-ahead log itself, recycled as the installation sets it: the
    engine truncates nothing there, and says so by answering None; nor does it compact, retry
    or run the server's retry at all."""
    postgres = db_target.startswith("postgresql://")
    heard = Capture()
    with AuditStore(db_target) as store, telemetry.override(meter_provider=heard.meter_provider):
        assert store.retry_wal() is None  # nothing held, on either
        truncated = store.truncate_wal(wait=False)
        assert truncated is (None if postgres else True)
        assert store.truncate_wal(wait=True) is truncated
        assert store.retry_wal() is None
        assert heard.total(WAL) == (0 if postgres else 2)
        if postgres:
            with pytest.raises(MendariError, match="Postgres frees its own pages"):
                store.compact()
        else:
            assert store.compact() is True
    with TestClient(create_app(db_path=db_target)) as client:
        assert (client.app.state.wal_retry is None) is postgres  # type: ignore[attr-defined]


def test_a_store_with_no_file_of_its_own_to_write_has_no_log_to_truncate(tmp_path: Path) -> None:
    """The in-memory database, and a file opened read-only: nothing to fold, nothing to
    compact."""
    with AuditStore(":memory:") as memory:
        assert memory.truncate_wal(wait=False) is None
        assert memory.retry_wal() is None
        with pytest.raises(MendariError, match="only a SQLite file"):
            memory.compact()
    path = tmp_path / "read.sqlite"
    with AuditStore(path):
        pass
    with AuditStore(path, read_only=True) as read:
        assert read.truncate_wal(wait=True) is None
        assert read.retry_wal() is None
        with pytest.raises(MendariError, match="only a SQLite file"):
            read.compact()


@pytest.mark.parametrize("what", ["phi", "notes"])
def test_an_erasure_on_the_command_line_says_when_the_log_is_held(
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    what: str,
) -> None:
    """The command's erasure tries the truncation once without waiting for anyone, as every
    erasure does (a waiting checkpoint would hold off a live server's writers), and says when a
    reader kept it; the erasure itself is done either way, and the attempt is counted once."""
    path = tmp_path / "command.sqlite"
    heard = Capture()
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", f"{LOCK_WAIT_S:g}")  # a wait would show
    with AuditStore(path) as store:
        case = Decision(triage_agent, store=store)(message(INPUT))
        store.record_feedback(case.id, rating="up", reporter="rater", note=NOTE)
        cells = _cells(store, "SELECT sealed FROM notes")
        with store._db.snapshot() as db:
            (note,) = db.all("SELECT id FROM notes")
    erase = [what, "erase", "--db", str(path), "--reason", "request", "--by", "operator"]
    erase += ["--decision", case.id] if what == "phi" else ["--id", note["id"]]
    with (
        closing(sqlite3.connect(path, isolation_level=None)) as reader,
        telemetry.override(meter_provider=heard.meter_provider),
    ):
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM notes").fetchone()
        capsys.readouterr()
        started = time.perf_counter()
        assert main(erase) == 0
        assert time.perf_counter() - started < NO_WAIT_S
        said = capsys.readouterr()
        assert "erased" in said.out and "could not be truncated yet" in said.err
        assert heard.total(WAL, **{OUTCOME: "incomplete"}) == 1
        assert heard.total(WAL, **{OUTCOME: "truncated"}) == 0
        # The note's page, as the store's close folded it in, until the log is folded again.
        assert _held(path, cells)["main"] == set(cells)
        reader.execute("ROLLBACK")
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.2")
    assert main(["phi", "purge", "--days", "30", "--db", str(path)]) == 0
    assert _held(path, cells) == {"main": set(), "wal": set()}


@pytest.mark.parametrize("how", ["input", "note", "round"])
def test_a_truncation_that_fails_never_fails_an_erasure(
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    """The request path's attempt runs after the erasure committed (and its idempotency key
    settled): an error from it (a disk that fails, say) is counted `incomplete` and logged by
    its type alone, and the erasure answers as it always does."""
    from mendari.core.db import SqliteBackend

    def broken(self: SqliteBackend, *, wait: bool) -> bool:
        raise OSError("synthetic-disk-gone")

    path = tmp_path / "failing.sqlite"
    heard = Capture()
    with (
        AuditStore(path) as store,
        _kept_open(path),
        telemetry.override(meter_provider=heard.meter_provider),
    ):
        monkeypatch.setattr(SqliteBackend, "_checkpoint", broken)
        _erase(store, path, how, triage_agent)
        assert heard.total(WAL, **{OUTCOME: "incomplete"}) == 1
        assert heard.total(WAL, **{OUTCOME: "truncated"}) == 0
        assert "OSError" in caplog.text and "synthetic-disk-gone" not in caplog.text
        monkeypatch.undo()
        assert store.verify(notes=True)["ok"]


def test_another_writer_never_stalls_the_request_path_s_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another connection holding the write lock keeps a truncating checkpoint from starting:
    the request path's attempt (a busy timeout of 0) gives up at once and says so."""
    path = tmp_path / "writer.sqlite"
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", f"{LOCK_WAIT_S:g}")  # a wait would show
    with (
        AuditStore(path) as store,
        closing(sqlite3.connect(path, isolation_level=None)) as writer,
    ):
        writer.execute("BEGIN IMMEDIATE")
        started = time.perf_counter()
        assert store.truncate_wal(wait=False) is False
        assert time.perf_counter() - started < NO_WAIT_S
        writer.execute("ROLLBACK")
        assert store.truncate_wal(wait=False) is True


def test_a_truncation_that_fails_makes_the_scheduled_run_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error from the truncation, after the purge committed, is reported as `incomplete`
    with the error's type alone, as the other cleanups' are; the purge stands."""
    from tests.test_hosted_data import CRON, sign_in_env

    def broken(self: AuditStore, *, wait: bool) -> bool | None:
        raise OSError("synthetic-disk-gone")

    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    monkeypatch.setenv("CRON_SECRET", CRON)
    path = tmp_path / "broken.sqlite"
    with TestClient(create_app(db_path=str(path)), base_url="https://mendari.test") as client:
        monkeypatch.setattr(AuditStore, "truncate_wal", broken)
        ran = client.get("/api/internal/retention", headers={"authorization": f"Bearer {CRON}"})
    assert ran.status_code == 200, ran.text
    assert ran.json()["wal"] == "incomplete" and "synthetic-disk-gone" not in ran.text


def test_compact_clears_free_pages_written_before_secure_delete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file written before writers required `secure_delete` (or by another tool) can hold
    erased text in its free pages, which no later write overwrites: `mendari phi purge
    --compact` rebuilds the file (`VACUUM`) and truncates the log after it."""
    path = tmp_path / "older.sqlite"
    with AuditStore(path):
        pass
    left = f"{HEAD} {'synthetic filler ' * 400}{TAIL}"
    with closing(sqlite3.connect(path, isolation_level=None)) as older:
        older.execute("PRAGMA secure_delete = 0")
        older.execute("CREATE TABLE synthetic_older (body TEXT)")
        older.executemany("INSERT INTO synthetic_older VALUES (?)", [(left,)] * 20)
        older.execute("DROP TABLE synthetic_older")
        assert older.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    needles = {"head": HEAD.encode(), "tail": TAIL.encode()}
    assert _held(path, needles)["main"] == set(needles)
    assert main(["phi", "purge", "--days", "30", "--compact", "--db", str(path)]) == 0
    assert "compacted" in capsys.readouterr().out
    assert _held(path, needles) == {"main": set(), "wal": set()}
    with AuditStore(path) as store:
        assert store.verify()["ok"]


def test_compact_is_refused_on_postgres(capsys: pytest.CaptureFixture[str]) -> None:
    """Postgres frees its own pages (`VACUUM` there is the database's operator's): the flag is
    refused before anything is opened."""
    target = "postgresql://nobody@127.0.0.1:1/none"
    assert main(["phi", "purge", "--days", "30", "--compact", "--db", target]) == 1
    assert "--compact" in capsys.readouterr().err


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


def test_covered_restore(db_target: str, tmp_path: Path, triage_agent: Agent) -> None:
    """A backup from before an erasure brings the item back. Nothing in the copy says the item
    was erased: the chain verifies, and its reader opens both texts. The database the restore
    replaced says it, and what was erased there is erased again from it (ADR-0042)."""
    marks = {"input": INPUT, "note": HEAD}
    with encrypted_store(db_target) as store:
        case = Decision(triage_agent, store=store)(message(INPUT))
        store.record_feedback(case.id, rating="up", reporter="rater", note=HEAD)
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
                    assert [e["note"] for e in shown["events"] if e.get("note")] == [HEAD]
                    assert not of(restored, case.id, "input.erased")
                    verified = restored.verify(notes=True)
                    assert verified["ok"] and verified["notes"] == {
                        "checked": 1,
                        "erased": 0,
                        "unchecked": 0,
                    }
                    with store._db.snapshot() as kept, restored._db.snapshot() as mine:
                        found = erasures.compare(kept, mine)
                    assert [(e.what, e.subject) for e in found.lost] == [
                        ("input", case.id),
                        ("note", case.id),
                    ]
                    assert erasures.apply(restored, found.lost).erased
                    assert not inspect_store(copy, restored.phi, marks)
                    (again,) = of(restored, case.id, "input.erased")
                    assert again["payload"]["erased_by"] == RESTORE_ID
                    assert again["payload"]["reason"] == "request"
                    assert restored.verify(notes=True)["ok"]
