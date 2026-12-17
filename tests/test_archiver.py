# SPDX-License-Identifier: Apache-2.0
"""The archiver (`deploy/site/archive.sh`) and what the jobs set up for it (`jobs.sh archive-on`),
run for real beside a database of the site's own image and settings, with no engine: who may
connect from beside the database, what is proved while the receiver alone is stalled, how much
log the database keeps for an archive, what happens when another database takes the archived
one's place, and what a base taken after an erasure holds. Docker, synthetic rows only:

    MENDARI_SITE_E2E=1 uv run pytest tests/test_archiver.py -n0 -p no:cacheprovider

Each test has its own internal network (nothing is published on the machine), and every
container is named `mendari-archiver-*` and capped in memory. The whole site, the engine
included, is `tests/test_recovery_drill.py`.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.test_deploy import SITE, site_compose

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("MENDARI_SITE_E2E") != "1",
        reason="runs the site's database with Docker: set MENDARI_SITE_E2E=1 to run it",
    ),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker is not installed"),
]

ID = "cd" * 16
PASSWORD = "synthetic-archiver-password"
_COUNT = itertools.count()


def until(asked: Callable[[], bool], seconds: float, what: str) -> None:
    ends = time.monotonic() + seconds
    while not asked():
        assert time.monotonic() < ends, f"not within {seconds:g} s: {what}"
        time.sleep(0.5)


def docker(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, text=True, check=False, timeout=300
    )


class World:
    """One database as the site runs it (its image, command and mounts from the template), the
    jobs' one-off commands, and the archiver beside it, as the template starts them."""

    def __init__(self, folder: Path):
        self.name = f"mendari-archiver-{os.getpid()}-{next(_COUNT)}"
        postgres: dict[str, Any] = site_compose()["services"]["postgres"]
        self.image: str = postgres["image"]
        self.command: list[str] = postgres["command"]
        self.mounts = [
            f"type=bind,source={SITE / Path(each['source']).name},target={each['target']},readonly"
            for each in postgres["volumes"]
            if isinstance(each, dict)
        ]
        self.user = f"{os.getuid()}:{os.getgid()}"
        self.db, self.archive = f"{self.name}-db", f"{self.name}-archive"
        self.backups = folder / "backups"
        self.backups.mkdir()
        self.store = folder / "disk" / "mendari-archive"
        self.store.mkdir(parents=True)
        self.store.chmod(0o700)
        (self.store / "ARCHIVE").write_text(f"mendari.site-archive/1 {ID}\n")
        self.volumes: list[str] = []
        made = docker("network", "create", "--internal", self.name)
        assert made.returncode == 0, made.stderr

    def start_database(self) -> None:
        """A database of its own, on a volume of its own: another cluster each time."""
        volume = f"{self.name}-data-{len(self.volumes)}"
        self.volumes.append(volume)
        started = docker(
            *("run", "-d", "--name", self.db, "--network", self.name, "--network-alias"),
            *("postgres", "--memory", "1g", "--memory-swap", "1g", "--shm-size", "128m"),
            *("-e", "POSTGRES_DB=mendari", "-e", "POSTGRES_USER=mendari"),
            *("-e", f"POSTGRES_PASSWORD={PASSWORD}", "-e", "POSTGRES_INITDB_ARGS=--data-checksums"),
            *("-v", f"{volume}:/var/lib/postgresql/data"),
            *(word for mount in self.mounts for word in ("--mount", mount)),
            *("--security-opt", "no-new-privileges:true", self.image, *self.command),
        )
        assert started.returncode == 0, started.stderr
        # Over TCP: the server that sets the database up first listens on its socket alone.
        until(
            lambda: docker("exec", self.db, "pg_isready", "-h", "127.0.0.1", "-q").returncode == 0,
            90,
            "the database up",
        )

    def lose_database(self) -> None:
        assert docker("rm", "-f", "-v", self.db).returncode == 0

    def sql(self, statement: str, database: str = "mendari") -> str:
        ran = docker(
            *("exec", "-i", self.db, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "mendari"),
            *("-d", database),
            stdin=statement,
        )
        assert ran.returncode == 0, ran.stderr
        return ran.stdout.strip()

    def jobs(self, command: str) -> None:
        ran = docker(
            *("run", "--rm", "--network", self.name, "--memory", "256m", "--user", self.user),
            *("--cap-drop", "ALL", "--security-opt", "no-new-privileges:true"),
            *("-e", "PGHOST=postgres", "-e", "PGUSER=mendari", "-e", "PGDATABASE=mendari"),
            *("-e", f"PGPASSWORD={PASSWORD}", "-e", "HOME=/tmp"),
            *("--mount", f"type=bind,source={SITE / 'jobs.sh'},target=/jobs.sh,readonly"),
            *("--mount", f"type=bind,source={self.backups},target=/backups"),
            *("--entrypoint", "/bin/sh", self.image, "/jobs.sh", command),
        )
        assert ran.returncode == 0, ran.stderr

    def beside(self, *args: str) -> subprocess.CompletedProcess[str]:
        """psql from the archiver's place, the database's own network, with no password."""
        return docker(
            *("run", "--rm", "--network", f"container:{self.db}", "--memory", "128m"),
            *("--user", self.user, "--cap-drop", "ALL", "--security-opt"),
            *("no-new-privileges:true", "-e", "HOME=/tmp", "--entrypoint", "psql", self.image),
            *("-XAtq", "-w", *args),
        )

    def start_archiver(self) -> None:
        started = docker(
            *("run", "-d", "--name", self.archive, "--network", f"container:{self.db}"),
            *("--memory", "256m", "--user", self.user, "--cap-drop", "ALL", "--security-opt"),
            *("no-new-privileges:true", "-e", f"SITE_ARCHIVE_ID={ID}", "-e", "TICK=1"),
            *("-e", "HOME=/tmp"),
            *("--mount", f"type=bind,source={SITE / 'archive.sh'},target=/archive.sh,readonly"),
            *("--mount", f"type=bind,source={self.backups},target=/backups"),
            *("--mount", f"type=bind,source={self.store},target=/archive"),
            *("--entrypoint", "/bin/sh", self.image, "/archive.sh", "run"),
        )
        assert started.returncode == 0, started.stderr

    def stop_archiver(self) -> None:
        assert docker("stop", "-t", "20", self.archive).returncode == 0
        assert docker("rm", self.archive).returncode == 0

    def said(self) -> str:
        told = docker("logs", self.archive)
        return told.stdout + told.stderr

    def proved(self) -> int:
        told = self.backups / ".archive-proved"
        return int(told.read_text()) if told.exists() else 0

    def archived(self, seconds: float = 120) -> None:
        now = int(time.time()) + 1
        until(lambda: self.proved() >= now, seconds, "the archive proved up to date")

    def span(self) -> Path:
        return self.store / (self.store / "current").read_text().strip()

    def bases(self) -> set[Path]:
        return set(self.span().glob("base/[0-9]*"))

    def remove(self) -> None:
        for name in (self.archive, self.db):
            docker("rm", "-f", "-v", name)
        for volume in self.volumes:
            docker("volume", "rm", "-f", volume)
        docker("network", "rm", self.name)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = World(tmp_path)
    try:
        yield made
    finally:
        made.remove()


def test_only_the_archive_role_comes_in_from_beside_the_database(world: World) -> None:
    world.start_database()
    world.jobs("archive-on")
    owner = "host=127.0.0.1 user=mendari"
    for refused in (
        f"{owner} dbname=mendari",
        f"{owner} dbname=postgres",
        f"{owner} dbname=postgres replication=true",
        "host=127.0.0.1 user=mendari_archive dbname=mendari",
        "host=127.0.0.1 user=postgres dbname=postgres",
    ):
        ran = world.beside(refused, "-c", "SELECT 1")
        assert ran.returncode != 0, refused
        refusals = ("no password supplied", "no pg_hba.conf entry", "does not exist")
        assert any(words in ran.stderr for words in refusals), ran.stderr
    reader = "host=127.0.0.1 user=mendari_archive dbname=postgres"
    assert world.beside(reader, "-c", "SELECT 1").stdout.strip() == "1"
    named = world.beside(f"{reader} replication=true", "-c", "IDENTIFY_SYSTEM")
    assert named.returncode == 0 and named.stdout.split("|")[0].isdigit(), named.stderr
    # The engine and the jobs still come in over the site's network, with the password alone.
    for password, opens in ((PASSWORD, True), ("", False)):
        ran = docker(
            *("run", "--rm", "--network", world.name, "--memory", "128m", "-e"),
            *(f"PGPASSWORD={password}", "--entrypoint", "psql", world.image, "-XAtqw"),
            *("-h", "postgres", "-U", "mendari", "-d", "mendari", "-c", "SELECT 1"),
        )
        assert (ran.returncode == 0) is opens, ran.stderr
    # And the archiver works with only what it is let in as.
    world.start_archiver()
    world.archived()


def test_the_database_keeps_a_bounded_log_for_the_archive(world: World) -> None:
    """A stalled archive costs the database's disk this much at most, and then the archive
    breaks, not the database: why the log is received, and no archive_command waits for it."""
    world.start_database()
    assert world.sql("SHOW max_slot_wal_keep_size") == "-1"
    world.jobs("archive-on")
    assert world.sql("SHOW max_slot_wal_keep_size") == "4GB"
    world.jobs("archive-off")
    assert world.sql("SHOW max_slot_wal_keep_size") == "-1"
    assert world.sql("SELECT count(*) FROM pg_roles WHERE rolname = 'mendari_archive'") == "0"


def test_nothing_is_proved_while_the_receiver_alone_is_stalled(world: World) -> None:
    """The archiver runs and the database answers, but the log is not flushed to the folder:
    what is committed meanwhile is not in the archive, and is never said to be."""
    world.start_database()
    world.jobs("archive-on")
    world.start_archiver()
    world.archived()
    world.sql("CREATE TABLE synthetic_filler (n integer)")
    world.archived(30)
    stalled = docker("exec", world.archive, "pkill", "-STOP", "-x", "pg_receivewal")
    assert stalled.returncode == 0, stalled.stderr
    at = time.time()
    while time.time() < at + 15:
        world.sql("INSERT INTO synthetic_filler VALUES (1)")
        time.sleep(0.3)
    behind = "SELECT restart_lsn < pg_current_wal_lsn() FROM pg_replication_slots"
    assert world.sql(behind, "postgres") == "t"
    assert world.proved() <= at + 2, f"proved {world.proved() - at:.0f} s after the stall"
    assert docker("exec", world.archive, "pkill", "-CONT", "-x", "pg_receivewal").returncode == 0
    world.archived(30)


def test_another_database_in_the_archived_ones_place_is_not_archived(world: World) -> None:
    """Restored later from this folder, its newest span would be the other database's: so the
    archiver stops, says why every minute through the jobs, and writes nothing."""
    world.start_database()
    world.jobs("archive-on")
    world.start_archiver()
    world.archived()
    world.stop_archiver()
    span = world.span()
    _, position = (span / "proved").read_text().split()
    (span / "proved").write_text(f"{int(time.time()) - 600} {position}\n")  # long quiet
    world.lose_database()
    world.start_database()
    world.jobs("archive-on")
    world.start_archiver()
    running = ("inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", world.archive)
    until(lambda: docker(*running).stdout.split()[0] == "false", 60, "the archiver stops")
    assert docker(*running).stdout.split()[1] == "1", world.said()
    problem = (world.backups / ".archive-problem").read_text()
    assert "archives another database" in problem, world.said()
    assert world.span() == span and sorted(world.store.glob("gen-*")) == [span]


def test_a_base_taken_after_an_erasure_still_holds_what_was_erased(world: World) -> None:
    """Why the days the archive is kept do not bound an erasure: a deleted row's bytes stay in
    its page, VACUUM or not, and every base copies the page until it is written over."""
    world.start_database()
    world.jobs("archive-on")
    world.start_archiver()
    world.archived()
    marker = f"SYNTHETIC-ERASED-{os.urandom(6).hex()}"
    world.sql(
        "CREATE TABLE synthetic_inputs (n integer, body text);"
        "INSERT INTO synthetic_inputs SELECT n, 'synthetic filler' FROM generate_series(1, 10) n;"
        f"INSERT INTO synthetic_inputs VALUES (11, '{marker}');"
        f"DELETE FROM synthetic_inputs WHERE body = '{marker}';"
    )
    world.sql("VACUUM synthetic_inputs")
    world.sql("CHECKPOINT")
    assert world.sql(f"SELECT count(*) FROM synthetic_inputs WHERE body = '{marker}'") == "0"
    before = world.bases()
    assert docker("kill", "--signal", "USR1", world.archive).returncode == 0
    until(lambda: world.bases() - before != set(), 120, "a base taken after the erasure")
    (taken,) = world.bases() - before
    held = [
        path for path in taken.rglob("*") if path.is_file() and marker.encode() in path.read_bytes()
    ]
    assert held, "the erased row's bytes were not in the base: the docs can say less"
