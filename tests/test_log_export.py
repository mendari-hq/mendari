# SPDX-License-Identifier: Apache-2.0
"""The site's export of the log (ADR-0039, point 6; docs/spec/log.md sections 8.2 and 10.4;
notes/plans/e5-log.md, phase 3): `mendari log export --dir`, which `jobs.sh` runs every minute
through the engine's scheduled route, and `mendari log verify --dir`, which checks the folder alone.

- the folder after 10,000 events verifies, copied to another directory with no database, by both
  verifiers (Mendari's own and the TypeScript one, where it is built);
- a head is appended per change (and by the daily run, once a day, for a later head of the same
  size), never rewritten; what was written stays byte for byte;
- a database row rewritten after an export is found by the next one (`fork` or `tiles`), and a
  database rolled back behind it (`rolled_back`), and nothing is written then;
- an export made between a rotation's introduction and the head over its key leaf verifies, the
  introduction pending;
- `log-keys.json` and `checkpoint` come from one snapshot, whatever an integrator commits while
  the export reads.

On SQLite and Postgres. Every event and key is synthetic."""

from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
import tarfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import log_format
from mendari.cli import main
from mendari.core import failpoints
from mendari.core.audit import AuditStore
from mendari.core.log import export as log_export
from mendari.core.log import integrator as integrator_module
from mendari.core.log.integrator import Integrator
from mendari.server.app import create_app
from tests.conftest import ROOT, postgres_target
from tests.support.log_tables import direct, heads, notes, put_back, taken, trusted
from tests.test_log_integrator import chained

KEY = bytes(range(32))
NEXT = bytes(range(32, 64))
THIRD = bytes(range(64, 96))
CLI = ROOT / "verifiers" / "log" / "dist" / "src" / "cli.js"
NODE = shutil.which("node")
CRON = "zq-export-secret-0123456789abcdef"


@pytest.fixture(params=["sqlite", "postgres"])
def target(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    if request.param == "sqlite":
        yield str(tmp_path / "log.db")
        return
    with postgres_target() as url:
        yield url


@pytest.fixture
def store(target: str) -> Iterator[AuditStore]:
    with AuditStore(target) as opened:
        yield opened


def integrated(store: AuditStore, key: bytes = KEY, next_key: bytes | None = None) -> None:
    """Every event integrated, and a head signed over them."""
    integrator = Integrator(store, key, next_key)
    while integrator.turn().more:
        pass


def files_of(folder: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def entry_file(target: str, folder: Path, seed: bytes = KEY) -> Path:
    """The log's root trust entry, as both verifiers are given it."""
    entry = trusted(target, seed)
    said = {"origin": entry.origin, "kind": entry.kind, "from": entry.start}
    path = folder / "entry.json"
    path.write_text(json.dumps({**said, "keys": [log_format.key_text(k) for k in entry.keys]}))
    return path


def lines_of(folder: Path) -> list[str]:
    return (folder / "heads.jsonl").read_text().splitlines()


# -- the folder, checked on another copy with no database ----------------------------------------


def test_an_export_of_10000_events_verifies_on_a_copy_with_both_verifiers(
    store: AuditStore,
    target: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chained(store, 10_000)
    integrated(store)
    made = tmp_path / "machine" / "backups" / "log"
    exported = log_export.export(store, made)
    assert exported is not None and exported.appended and exported.size == 10_001
    assert exported.line.startswith(f"{exported.origin} 10001 ")  # the head line jobs.sh prints
    entry = entry_file(target, tmp_path)
    copy = tmp_path / "elsewhere" / "log"
    shutil.copytree(made, copy)
    store.close()  # nothing of the database is read from here on
    if target.endswith(".db"):
        Path(target).unlink()
    assert main(["log", "verify", "--dir", str(copy), "--entry", str(entry)]) == 0
    told = capsys.readouterr().out
    assert "valid: 10,001 leaves, 1 heads, 2 organizations' streams" in told
    # The command line reads the folder with `log_format` alone: a folder altered is refused.
    tile = next(path for path in copy.rglob("*") if path.is_file() and "/tile/0/" in str(path))
    tile.write_bytes(bytes(32) + tile.read_bytes()[32:])
    assert main(["log", "verify", "--dir", str(copy), "--entry", str(entry)]) == 1
    assert "refused: tiles" in capsys.readouterr().err
    tile.write_bytes((made / tile.relative_to(copy)).read_bytes())
    if NODE is None or not CLI.exists():
        pytest.skip("verifiers/log is not built here (npm ci && npm run build)")
    ran = subprocess.run(
        [NODE, str(CLI), "verify-dir", str(copy), "--entry", str(entry)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "valid: 10001 leaves, 1 heads, 2 organizations' streams" in ran.stdout


def test_the_command_line_exports_and_says_the_head(
    target: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with AuditStore(target) as store:
        chained(store, 4)
        assert main(["log", "export", "--dir", str(tmp_path / "log"), "--db", target]) == 0
        assert "no signed head yet" in capsys.readouterr().out
        assert not (tmp_path / "log" / "checkpoint").exists()
        integrated(store)
    assert main(["log", "head", "--db", target]) == 0
    assert capsys.readouterr().out == notes(target)[-1]
    assert main(["log", "export", "--dir", str(tmp_path / "log"), "--db", target]) == 0
    said = capsys.readouterr().out
    assert said.startswith("log: appended ") and " 5 " in said
    assert (tmp_path / "log" / "checkpoint").read_text() == notes(target)[-1]
    entry = entry_file(target, tmp_path)
    assert main(["log", "verify", "--dir", str(tmp_path / "log"), "--entry", str(entry)]) == 0
    assert main(["log", "head", "--entry", "--db", target]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == json.loads(entry.read_text())


# -- appended, never rewritten --------------------------------------------------------------------


def test_a_head_is_appended_per_change_and_once_a_day_and_never_rewritten(
    store: AuditStore, target: str, tmp_path: Path
) -> None:
    folder = tmp_path / "log"
    chained(store, 300)
    integrated(store)
    first = log_export.export(store, folder)
    assert first is not None and first.appended
    written = files_of(folder)
    # Nothing new: nothing appended, nothing written, even by the daily run.
    again = log_export.export(store, folder)
    assert again is not None and not again.appended
    assert log_export.export(store, folder, daily=True) is not None
    assert files_of(folder) == written
    # A heartbeat (a later head of the same size): kept for the daily run, which appends it.
    time.sleep(0.01)
    assert Integrator(store, KEY).turn(heartbeat=True).signed
    assert not log_export.export(store, folder).appended  # type: ignore[union-attr]
    assert files_of(folder) == written
    daily = log_export.export(store, folder, daily=True)
    assert daily is not None and daily.appended and daily.size == first.size
    assert len(lines_of(folder)) == 2
    # More events: a head appended at once, the file only grown.
    before = (folder / "heads.jsonl").read_bytes()
    chained(store, 300)
    integrated(store)
    grown = log_export.export(store, folder)
    assert grown is not None and grown.appended and grown.size == 601
    assert (folder / "heads.jsonl").read_bytes().startswith(before)
    now = files_of(folder)
    # Every full tile and every earlier partial stays as it was written.
    for path, data in written.items():
        if path.startswith("tile/"):
            assert now[path] == data, path
    assert (folder / "checkpoint").read_text() == json.loads(lines_of(folder)[-1])["note"]
    report = log_format.verify_log(now, trusted(target, KEY))
    assert (report.leaves, report.heads) == (601, 3)


def test_an_export_that_would_change_a_written_tile_writes_nothing(
    store: AuditStore, tmp_path: Path
) -> None:
    """The tiles the next export sends again (from the one the last size ended in, at each level)
    are compared with the folder's: level 1's partial tile, the same at 301 and 305 leaves."""
    folder = tmp_path / "log"
    chained(store, 300)
    integrated(store)
    log_export.export(store, folder)
    tile = folder / log_format.tile_path(1, 0, 1)
    tile.write_bytes(bytes(32))  # someone altered the folder
    chained(store, 4)
    integrated(store)
    held = files_of(folder)
    with pytest.raises(log_export.ExportRefused) as refused:
        log_export.export(store, folder)
    assert refused.value.code == "tiles"
    assert files_of(folder) == held


# -- what a database writer did after the export is found -----------------------------------------


# What the next export reads of the rows: the tiles on the consistency proof's way from the
# exported head (level 1's, over the full tiles of level 0), the right edge it widens, and the
# entries of the bundle it writes. A row it does not read (a full tile below an upper one) is the
# integrator's walk to find (`tests/test_log_integrator.py`): the export holds it as it was.
REWRITES = {
    "an upper tile": "UPDATE log_tiles SET hashes = ? WHERE level = 1 AND idx = 0",
    "the right edge's tile": "UPDATE log_tiles SET hashes = ? WHERE level = 0 AND idx = 2",
    "a leaf of the right edge": "UPDATE log_leaves SET nonce = ? WHERE leaf = 520",
}


@pytest.mark.parametrize("row", sorted(REWRITES))
def test_a_row_rewritten_after_the_export_is_found(
    store: AuditStore, target: str, tmp_path: Path, row: str
) -> None:
    folder = tmp_path / "log"
    chained(store, 600)
    integrated(store)
    log_export.export(store, folder)
    chained(store, 5)
    integrated(store)  # an honest head past the export: 606 leaves
    held = files_of(folder)
    with direct(target) as db:
        width = db.all("SELECT width FROM log_tiles WHERE level = 0 AND idx = 2")[0][0]
        value = {
            "an upper tile": bytes(64),
            "the right edge's tile": bytes(32) * int(width),
            "a leaf of the right edge": bytes(log_format.NONCE_BYTES),
        }[row]
        db.all(REWRITES[row], (value,))
    with pytest.raises(log_export.ExportRefused) as refused:
        log_export.export(store, folder)
    assert refused.value.code in ("fork", "tiles")
    assert files_of(folder) == held


def test_a_database_rolled_back_behind_the_export_is_refused(
    store: AuditStore, target: str, tmp_path: Path
) -> None:
    folder = tmp_path / "log"
    chained(store, 300)
    integrated(store)
    early = taken(target)
    chained(store, 300)
    integrated(store)
    log_export.export(store, folder)
    held = files_of(folder)
    put_back(target, early)  # the log's rows as they were before the exported head
    with pytest.raises(log_export.ExportRefused) as refused:
        log_export.export(store, folder)
    assert refused.value.code == "rolled_back"
    # Integrated again from there with other nonces: the same size, another history.
    integrated(store)
    assert heads(target)[-1].size == 601
    with pytest.raises(log_export.ExportRefused) as forked:
        log_export.export(store, folder)
    assert forked.value.code == "fork"
    assert files_of(folder) == held


def test_an_export_of_another_log_is_refused_and_names_it(
    store: AuditStore, tmp_path: Path
) -> None:
    folder = tmp_path / "log"
    chained(store, 3)
    integrated(store)
    log_export.export(store, folder)
    line = json.loads(lines_of(folder)[-1])["note"]
    other = line.replace(line.split("\n", 1)[0], "other.example/mendari/log")
    (folder / "heads.jsonl").write_text(json.dumps({"note": other}) + "\n")
    with pytest.raises(log_export.ExportRefused) as refused:
        log_export.export(store, folder)
    assert refused.value.code == "origin"


# -- a rotation ------------------------------------------------------------------------------------


def test_an_export_between_an_introduction_and_its_head_verifies_it_pending(
    store: AuditStore, target: str, tmp_path: Path
) -> None:
    """The introduction is in `log-keys.json` past the checkpoint's size (spec 8.2): its key leaf
    is in the tree and under no head yet."""
    chained(store, 10)
    integrated(store)
    folder = tmp_path / "log"
    log_export.export(store, folder)
    chained(store, 3)
    assert Integrator(store, KEY, NEXT).turn(introduce=True).introduced
    covering = taken(target)
    with direct(target) as db:  # the head over the key leaf, not yet there
        db.all("DELETE FROM log_heads WHERE size = (SELECT MAX(size) FROM log_heads)")
    pending = log_export.export(store, folder)
    assert pending is not None and pending.size == 11 and not pending.appended
    keys = json.loads((folder / "log-keys.json").read_text())
    (introduction,) = keys["introductions"]
    assert log_format.read_introduction(introduction).start == 15  # past the checkpoint's 11
    assert log_format.verify_log(files_of(folder), trusted(target, KEY)).heads == 1
    put_back(target, covering)
    covered = log_export.export(store, folder)
    assert covered is not None and covered.appended and covered.size == 15
    report = log_format.verify_log(files_of(folder), trusted(target, KEY))
    assert (report.leaves, report.heads) == (15, 2)


def test_log_keys_and_the_checkpoint_come_from_one_snapshot(
    store: AuditStore, target: str, tmp_path: Path
) -> None:
    """A rotation commits while the export reads (its fail point): the export holds the head and
    the keys as one read found them, and verifies, every time."""
    chained(store, 10)
    integrated(store)
    folder = tmp_path / "log"
    seeds = [KEY, NEXT, THIRD, bytes(range(96, 128)), bytes(range(128, 160))]
    for n in range(len(seeds) - 1):
        chained(store, 2)

        def rotated(name: str, context: Mapping[str, Any], n: int = n) -> None:
            assert Integrator(store, seeds[n], seeds[n + 1]).turn(introduce=True).introduced

        with failpoints.install({"log.export.read": rotated}):
            exported = log_export.export(store, folder)
        assert exported is not None
        report = log_format.verify_log(files_of(folder), trusted(target, KEY))
        assert report.heads == n + 1
        # The export after it takes the head the rotation signed, with its introduction.
    last = log_export.export(store, folder)
    assert last is not None and last.appended
    keys = json.loads((folder / "log-keys.json").read_text())
    assert len(keys["introductions"]) == len(seeds) - 1
    assert log_format.verify_log(files_of(folder), trusted(target, KEY)).heads == len(seeds)


# -- the scheduled route jobs.sh calls ---------------------------------------------------------


def unpacked(answer: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(answer)) as archive:
        found = {}
        for member in archive.getmembers():
            assert member.isfile() and not member.name.startswith(("/", "..")), member.name
            held = archive.extractfile(member)
            assert held is not None
            found[member.name] = held.read()
    return found


def sent_of(folder: Path) -> bytes:
    """What jobs.sh sends: the last line of heads.jsonl, then log-keys.json."""
    if not (folder / "heads.jsonl").exists():
        return b""
    line = (folder / "heads.jsonl").read_bytes().splitlines(keepends=True)[-1]
    return line + (folder / "log-keys.json").read_bytes()


def applied(folder: Path, files: Mapping[str, bytes]) -> None:
    """What jobs.sh does with the answer: tiles, keys, the line appended, the checkpoint."""
    for path, data in files.items():
        if path.startswith("tile/") or path in ("log-keys.json", "checkpoint"):
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_bytes(data)
    if "append" in files:
        with (folder / "heads.jsonl").open("ab") as heads_file:
            heads_file.write(files["append"])


def test_the_scheduled_route_answers_what_to_write_and_checks_the_last_export(
    target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRON_SECRET", CRON)
    jobs = {"authorization": f"Bearer {CRON}"}
    folder = tmp_path / "log"
    folder.mkdir()
    with AuditStore(target) as store:
        pass  # the log opened, and named
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", direct_origin(target))
    app = create_app(db_path=target)
    with TestClient(app) as client:
        route = "/api/internal/log/export"
        assert client.post(route, content=b"").status_code == 401
        none = client.post(route, content=b"", headers=jobs)
        assert none.status_code == 200 and unpacked(none.content) == {"result": b"none\n"}
        with AuditStore(target) as store:
            chained(store, 300)
            integrated(store)
        answer = client.post(route, content=sent_of(folder), headers=jobs)
        files = unpacked(answer.content)
        assert files["result"].startswith(b"appended ")
        applied(folder, files)
        assert log_format.verify_log(files_of(folder), trusted(target, KEY)).leaves == 301
        same = unpacked(client.post(route, content=sent_of(folder), headers=jobs).content)
        assert same["result"].startswith(b"same ") and "append" not in same
        with AuditStore(target) as store:
            chained(store, 300)
            integrated(store)
        grown = unpacked(client.post(route, content=sent_of(folder), headers=jobs).content)
        # Only what the last export did not hold: no full tile it wrote is sent again.
        assert log_format.tile_path(0, 0, 256) in files
        assert log_format.tile_path(0, 0, 256) not in grown
        applied(folder, grown)
        assert log_format.verify_log(files_of(folder), trusted(target, KEY)).heads == 2
        # A last export the log does not extend: refused, written nowhere, and said.
        forged = json.loads(lines_of(folder)[-1])["note"].replace("\n601\n", "\n602\n")
        sent = json.dumps({"note": forged}).encode() + b"\n"
        sent += (folder / "log-keys.json").read_bytes()
        refused = unpacked(client.post(route, content=sent, headers=jobs).content)
        assert set(refused) == {"result"} and refused["result"].startswith(b"refused ")
        # A folder of another log's: the engine says so, and jobs.sh keeps it apart.
        other = forged.replace(forged.split("\n", 1)[0], "other.example/mendari/log", 1)
        sent = json.dumps({"note": other}).encode() + b"\n"
        moved = unpacked(client.post(route, content=sent, headers=jobs).content)
        assert moved == {"result": b"another-log\n"}


def test_the_engine_holds_its_log_to_the_last_export_jobs_sh_sent(
    target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The export's head reaches the integrator through the route (ADR-0039, point 4: the newest
    head known outside the database): an engine that starts on a database rolled back behind it,
    with nothing in its memory, signs nothing more once jobs.sh has sent the export it forks."""
    monkeypatch.setenv("CRON_SECRET", CRON)
    monkeypatch.setenv("MENDARI_LOG_KEY", base64.b64encode(KEY).decode())
    monkeypatch.setattr(integrator_module, "EXPORT_READ_S", 0.0)
    with AuditStore(target) as store:
        chained(store, 3)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", direct_origin(target))
    jobs = {"authorization": f"Bearer {CRON}"}
    route = "/api/internal/log/export"
    folder = tmp_path / "log"
    folder.mkdir()
    early = taken(target)
    app = create_app(db_path=target)
    with TestClient(app) as client:
        app.state.log_runner.stop()  # the test turns it
        with AuditStore(target) as store:
            chained(store, 300)
        app.state.log_runner.step()
        applied(folder, unpacked(client.post(route, content=sent_of(folder), headers=jobs).content))
    assert heads(target)[-1].size >= 304
    put_back(target, early)
    with AuditStore(target) as store:
        chained(store, 1)
    restarted = create_app(db_path=target)
    with TestClient(restarted) as client:
        restarted.state.log_runner.stop()
        # Knowing nothing outside the database yet, it signs over the rolled-back rows: the
        # chain's 304 events again, with other nonces (its thread may have, before the stop).
        restarted.state.log_runner.step()
        assert heads(target)[-1].size == 305
        said = unpacked(client.post(route, content=sent_of(folder), headers=jobs).content)
        assert said["result"] == b"refused fork 304\n"
        with AuditStore(target) as store:
            chained(store, 1)
        turns = restarted.state.log_runner.step()
        assert turns and turns[0].alert == "log.untrusted" and not turns[0].signed


def direct_origin(target: str) -> str:
    with direct(target) as db:
        return str(db.all("SELECT value FROM settings WHERE name = 'log.origin'")[0][0])


# -- the re-check of phase 3 -----------------------------------------------------------------------

EVIL = bytes(range(128, 160))
EVIL_ORIGIN = "evil.example/mendari/log"


def renamed_in_the_database(store: AuditStore) -> None:
    """What whoever can write only the database can do: name the log anew and sign its heads
    with a key of their own."""
    store.reopen_log(EVIL_ORIGIN, by="someone", engines_stopped=True)
    chained(store, 3)
    integrator = Integrator(store, EVIL, origin=EVIL_ORIGIN)
    while integrator.turn().more:
        pass


def test_a_log_renamed_in_the_database_alone_is_refused_and_alerted(
    target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log's name the engine is configured with (MENDARI_LOG_ORIGIN) is outside the
    database: a database whose log has another name is refused (`origin`), alerted, and the
    folder is not set aside. Only a database named as configured, beside a folder of another
    log's, is a restore (`another-log`)."""
    from mendari.server import scheduled_routes

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        scheduled_routes,
        "log_alert_for",
        lambda *args, **kwargs: lambda kind, why: sent.append((kind, why)),
    )
    monkeypatch.setenv("CRON_SECRET", CRON)
    with AuditStore(target) as store:
        chained(store, 3)
        integrated(store)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", direct_origin(target))
    jobs = {"authorization": f"Bearer {CRON}"}
    route = "/api/internal/log/export"
    folder = tmp_path / "log"
    folder.mkdir()
    app = create_app(db_path=target)
    with TestClient(app) as client:
        app.state.log_runner.stop()
        applied(folder, unpacked(client.post(route, content=sent_of(folder), headers=jobs).content))
        with AuditStore(target) as store:
            renamed_in_the_database(store)
        held = files_of(folder)
        for _ in range(2):
            said = unpacked(client.post(route, content=sent_of(folder), headers=jobs).content)
            assert said == {"result": b"refused origin\n"}
        assert [kind for kind, _ in sent] == ["log.export"]  # once an episode
        assert "origin" in sent[0][1]
        assert files_of(folder) == held
        # Nothing exported yet, the database's log not the one configured: refused too.
        first = unpacked(client.post(route, content=b"", headers=jobs).content)
        assert first == {"result": b"refused origin\n"}
    # A restore: the engine configured with the log's new name, beside the old export.
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", EVIL_ORIGIN)
    restored = create_app(db_path=target)
    with TestClient(restored) as client:
        restored.state.log_runner.stop()
        moved = unpacked(client.post(route, content=sent_of(folder), headers=jobs).content)
        assert moved == {"result": b"another-log\n"}


def test_a_folder_of_another_log_with_no_name_configured_is_refused(
    store: AuditStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With no log's name configured, nothing outside the database tells a restore from a log
    renamed in it: a folder of another log's is refused, never set aside."""
    monkeypatch.delenv("MENDARI_LOG_ORIGIN", raising=False)
    folder = tmp_path / "log"
    chained(store, 3)
    integrated(store)
    log_export.export(store, folder)
    renamed_in_the_database(store)
    held = files_of(folder)
    with pytest.raises(log_export.ExportRefused) as refused:
        log_export.export(store, folder)
    assert refused.value.code == "origin" and not isinstance(refused.value, log_export.AnotherLog)
    answer = log_export.archived(store, sent_of(folder), daily=False)
    answer.archive.close()
    assert answer.result == "refused origin" and answer.refused is not None
    # Configured with the database's name, it is a restore: set apart by whoever writes.
    with pytest.raises(log_export.AnotherLog):
        log_export.export(store, folder, origin=EVIL_ORIGIN)
    restore = log_export.archived(store, sent_of(folder), daily=False, origin=EVIL_ORIGIN)
    restore.archive.close()
    assert restore.result == "another-log"
    # Configured with the old name, the renamed database is refused, folder or none.
    with pytest.raises(log_export.ExportRefused) as named:
        log_export.export(store, tmp_path / "empty", origin=direct_origin_of(held))
    assert named.value.code == "origin"
    assert not (tmp_path / "empty" / "checkpoint").exists()
    assert files_of(folder) == held


def direct_origin_of(files: Mapping[str, bytes]) -> str:
    return str(json.loads(files["heads.jsonl"].splitlines()[-1])["note"]).split("\n", 1)[0]


def test_the_command_line_holds_the_database_to_the_configured_name(
    target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = tmp_path / "log"
    with AuditStore(target) as store:
        chained(store, 3)
        integrated(store)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", direct_origin(target))
    assert main(["log", "export", "--dir", str(folder), "--db", target]) == 0
    capsys.readouterr()
    with AuditStore(target) as store:
        renamed_in_the_database(store)
    held = files_of(folder)
    assert main(["log", "export", "--dir", str(folder), "--db", target]) == 1
    said = capsys.readouterr().err
    assert said.startswith("refused: origin") and "MENDARI_LOG_ORIGIN" in said
    assert files_of(folder) == held


def test_a_torn_last_line_or_a_file_cut_short_is_said_as_such(
    store: AuditStore, tmp_path: Path
) -> None:
    """What a crash or a full disk leaves (a line of heads.jsonl cut in its middle, a file renamed
    in and lost) is not a fork: it is named, and nothing is written; the runbook says the repair."""
    folder = tmp_path / "log"
    chained(store, 3)
    integrated(store)
    log_export.export(store, folder)
    newest = folder / log_format.tile_path(0, 0, 4)
    kept = newest.read_bytes()
    newest.write_bytes(b"")  # renamed in, then lost to a power cut
    with pytest.raises(log_export.ExportRefused) as short:
        log_export.export(store, folder)
    assert short.value.code == "tiles" and "cut short" in str(short.value)
    assert newest.read_bytes() == b""
    newest.write_bytes(kept)
    whole = (folder / "heads.jsonl").read_bytes()
    (folder / "heads.jsonl").write_bytes(whole + b'{"note": "localhost/mendari/lo')
    chained(store, 3)
    integrated(store)
    with pytest.raises(log_export.ExportRefused) as torn:
        log_export.export(store, folder)
    assert torn.value.code == "malformed" and "torn" in str(torn.value)
    assert (folder / "heads.jsonl").read_bytes().endswith(b"/lo")


def test_the_command_line_writes_the_folder_in_its_order_on_disk(
    store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tiles and the keys reach the disk before the line that covers them, and the line before
    `checkpoint` (spec 8.2): the folder is synced between them."""
    import os

    folder = tmp_path / "log"
    seen: list[tuple[bool, int, bool]] = []

    def synced() -> None:
        heads_file = folder / "heads.jsonl"
        lines = len(heads_file.read_bytes().splitlines()) if heads_file.exists() else 0
        seen.append(((folder / "log-keys.json").exists(), lines, (folder / "checkpoint").exists()))

    monkeypatch.setattr(os, "sync", synced)
    chained(store, 3)
    integrated(store)
    log_export.export(store, folder)
    assert seen == [(True, 0, False), (True, 1, False), (True, 1, True)]


def test_the_folder_read_by_verify_is_its_own_files_only(tmp_path: Path) -> None:
    """`mendari log verify --dir` reads no file a link points to: whoever made the folder may be
    who is checked."""
    from mendari.cli import _ExportFolder

    folder = tmp_path / "log"
    (folder / "tile").mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "0").mkdir(parents=True)
    (outside / "0" / "000").write_bytes(b"a tile from elsewhere")
    (outside / "note").write_bytes(b"outside the folder")
    (folder / "checkpoint").symlink_to(outside / "note")
    (folder / "tile" / "0").symlink_to(outside / "0", target_is_directory=True)
    (folder / "heads.jsonl").write_bytes(b"")
    read = _ExportFolder(folder)
    assert "checkpoint" not in read and "tile/0/000" not in read
    assert sorted(read) == ["heads.jsonl"]
    assert not hasattr(log_export, "files_of")  # one reading of a folder, the verifier's
