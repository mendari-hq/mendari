# SPDX-License-Identifier: Apache-2.0
"""The databases of one qualifying scale run, kept in its work folder between two starts.

A run owns everything here: SQLite files under its own folder, or one Postgres container with a
volume of its own and one PgBouncer in front of it, both named after the run and labelled with
it. Nothing else on the machine is opened, stopped or removed, and no address is ever given.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from tests.support.bench_data import ROOT, Borrowed, _Targets, postgres_port
from tests.support.bench_scale_limits import MIB, Guard, Stopped

LABEL = "mendari.scale-run"
POOLER = (
    "edoburu/pgbouncer:v1.26.1-p0"
    "@sha256:488422e38cff912895d0d65d8963fcd306e6ac589a724398b6eb8e294e94d624"
)
SIDECARS = ("", "-wal", "-shm", "-journal")


def postgres_image() -> str:
    pin = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())
    return str(pin["image"])


class Files:
    """SQLite: a file for each name, in one folder."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    def url(self, name: str) -> str:
        return str(self.folder / f"{name}.db")

    def pooled(self, name: str) -> str | None:
        return None

    def holds(self, name: str) -> bool:
        return Path(self.url(name)).is_file()

    def drop(self, name: str) -> None:
        for suffix in SIDECARS:
            Path(self.url(name) + suffix).unlink(missing_ok=True)

    def create(self, name: str, source: str | None, guard: Guard | None = None) -> str:
        """An empty file, or a copy of `source`, whose last connection has closed."""
        target = Path(self.url(name))
        with target.open("xb") as written:
            if source is None:
                return str(target)
            original = Path(self.url(source))
            if any(Path(f"{original}{suffix}").exists() for suffix in SIDECARS[1:]):
                raise ValueError("snapshot still has a journal")
            if guard:
                guard.check(reserving=original.stat().st_size)
            with original.open("rb") as read:
                while chunk := read.read(MIB):
                    written.write(chunk)
                    if guard and written.tell() % (256 * MIB) == 0:
                        guard.check()
        return str(target)

    def settle(self, name: str) -> None:
        """Fold a finished store's log into its file, so that a copy of the file is whole."""
        connection = sqlite3.connect(self.url(name))
        try:
            if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise ValueError("a reader holds the finished store")
        finally:
            connection.close()


class Server:
    """Postgres and its pooler in two containers of this run's own."""

    def __init__(self, run: str, folder: Path, memory_mib: int, settings: Sequence[str]) -> None:
        if not re.fullmatch(r"[0-9a-f]{12}", run):
            raise ValueError("invalid run")
        self.run, self.memory, self.settings = run, memory_mib, tuple(settings)
        self.base = f"mendari-scale-{run}"
        self.database, self.pooler = f"{self.base}-db", f"{self.base}-pool"
        secret = folder / "postgres.secret"  # random, of this disposable server, never reported
        if not secret.exists():
            descriptor = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as file:
                file.write(secrets.token_hex(32))
        self.password = secret.read_text()
        self.command: list[str] = ["docker"]

    def _docker(self, *args: str, timeout: int = 120, check: bool = True) -> str:
        return subprocess.run(
            [*self.command, *args],
            env={
                "HOME": str(Path.home()),
                "PATH": os.environ["PATH"],
                "POSTGRES_PASSWORD": self.password,
                "DB_PASSWORD": self.password,
            },
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        ).stdout.strip()

    def _owned(self, name: str) -> bool:
        """Whether the container exists. One of that name without this run's label is refused."""
        found = self._docker("ps", "--all", "--filter", f"name=^/{name}$", "--format", "{{.Names}}")
        if not found:
            return False
        label = self._docker("inspect", "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}', name)
        if label != self.run:
            raise ValueError("a container of that name is another's")
        return True

    def start(self) -> None:
        endpoint = self._docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
        if not endpoint.startswith("unix:///"):
            raise ValueError("Docker must be local")
        self.command = ["docker", "--host", endpoint]
        own = ("--label", f"{LABEL}={self.run}", "--network", self.base, "--pull=never")
        if not self._owned(self.database):
            if not self._docker("network", "ls", "-q", "--filter", f"name=^{self.base}$"):
                self._docker("network", "create", "--label", f"{LABEL}={self.run}", self.base)
            self._docker("volume", "create", "--label", f"{LABEL}={self.run}", self.base)
            self._docker(
                *("run", "--detach", "--name", self.database, *own),
                *("--memory", f"{self.memory}m", "--shm-size", "1g"),
                *("--env", "POSTGRES_PASSWORD", "--publish", "127.0.0.1::5432"),
                *("--volume", f"{self.base}:/var/lib/postgresql/data", postgres_image()),
                *(part for setting in self.settings for part in ("-c", setting)),
            )
        self._docker("start", self.database)
        self._ready()
        if not self._owned(self.pooler):
            self._docker(
                *("run", "--detach", "--name", self.pooler, *own),
                *("--publish", "127.0.0.1::5432", "--env", "DB_PASSWORD"),
                *("--env", f"DB_HOST={self.database}", "--env", "DB_USER=postgres"),
                *("--env", "POOL_MODE=transaction", "--env", "AUTH_TYPE=scram-sha-256"),
                *("--env", "MAX_CLIENT_CONN=400", "--env", "DEFAULT_POOL_SIZE=40", POOLER),
            )
        self._docker("start", self.pooler)
        for url in (self._url(self.database, "postgres"), self._url(self.pooler, "postgres")):
            self._answers(url)

    def _ready(self) -> None:
        for _ in range(120):  # recovery after a kill can take a while
            with suppress(subprocess.CalledProcessError):
                self._docker("exec", self.database, "pg_isready", "-q", "-h", "127.0.0.1")
                break
            time.sleep(1)
        pin = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())
        version = self._psql("SELECT version()")
        if not version.startswith(f"PostgreSQL {pin['server_version']} "):
            raise ValueError("Postgres version differs from CI")

    @staticmethod
    def _answers(url: str) -> None:
        import psycopg

        until = time.monotonic() + 60
        while True:
            try:
                with psycopg.connect(url, connect_timeout=5, autocommit=True) as connection:
                    connection.execute("SELECT 1")
                return
            except psycopg.OperationalError:
                if time.monotonic() > until:
                    raise
                time.sleep(0.5)

    def _psql(self, statement: str, *, timeout: int = 120) -> str:
        return self._docker(
            *("exec", self.database, "psql", "-U", "postgres", "-Atc", statement), timeout=timeout
        )

    def _url(self, container: str, name: str) -> str:
        ports = json.loads(
            self._docker("inspect", "--format", "{{json .NetworkSettings.Ports}}", container)
        )
        port = postgres_port(container, [container], ports)
        return f"postgresql://postgres:{self.password}@127.0.0.1:{port}/{name}?sslmode=disable"

    def usage(self) -> tuple[int, int]:
        size = self._psql(
            "SELECT COALESCE(SUM(pg_database_size(oid)), 0)::bigint + "
            "(SELECT COALESCE(SUM(size), 0) FROM pg_ls_waldir())::bigint FROM pg_database"
        )
        free = self._docker("exec", self.database, "df", "-Pk", "/var/lib/postgresql/data")
        return int(size), int(free.splitlines()[-1].split()[3]) * 1024

    def stop(self) -> None:
        for name in (self.pooler, self.database):
            with suppress(subprocess.CalledProcessError):
                self._docker("stop", "--time", "60", name)

    def remove(self) -> None:
        """Everything of this run's, and only what carries its label."""
        for name in (self.pooler, self.database):
            if self._owned(name):
                self._docker("rm", "--force", "--volumes", name)
        for kind in ("network", "volume"):
            listed = self._docker(kind, "ls", "-q", "--filter", f"label={LABEL}={self.run}")
            for item in listed.splitlines():
                self._docker(kind, "rm", item)


class Databases:
    """Postgres: a database for each name, all starting with the store's own prefix."""

    def __init__(self, server: Server, prefix: str, timeout: int) -> None:
        if not re.fullmatch(r"[a-z0-9_]{1,40}", prefix):
            raise ValueError("invalid store")
        self.server, self.prefix, self.timeout = server, prefix, timeout

    def _name(self, name: str) -> str:
        if not re.fullmatch(r"[a-z0-9_]{1,20}", name):
            raise ValueError("invalid database")
        return f"{self.prefix}_{name}"

    def url(self, name: str) -> str:
        return self.server._url(self.server.database, self._name(name))

    def pooled(self, name: str) -> str | None:
        return self.server._url(self.server.pooler, self._name(name))

    def holds(self, name: str) -> bool:
        found = self.server._psql(
            f"SELECT 1 FROM pg_database WHERE datname = '{self._name(name)}'"  # checked above
        )
        return found == "1"

    def drop(self, name: str) -> None:
        # The pooler keeps connections of a database it has served.
        self.server._psql(
            f'DROP DATABASE IF EXISTS "{self._name(name)}" WITH (FORCE)', timeout=self.timeout
        )

    def create(
        self, name: str, source: str | None, guard: Guard | None = None, *, own: bool = True
    ) -> str:
        """`own`: whether `source` is this store's, or the whole name of another's."""
        template = "template0" if source is None else self._name(source) if own else source
        if not re.fullmatch(r"[a-z0-9_]{1,63}", template):
            raise ValueError("invalid template")
        if guard and source is not None:
            size = self.server._psql(f"SELECT pg_database_size('{template}')")
            guard.check(reserving=int(size))
        self.server._psql(
            f'CREATE DATABASE "{self._name(name)}" TEMPLATE "{template}"', timeout=self.timeout
        )
        return self.url(name)

    def settle(self, name: str) -> None:
        """Statistics, as autovacuum gives a store that stands still: a clone copies them."""
        self.server._docker(
            *("exec", self.server.database, "vacuumdb", "-U", "postgres", "--analyze"),
            self._name(name),
            timeout=self.timeout,
        )


Store = Files | Databases


def targets(store: Store, guard: Guard) -> _Targets:
    """The job runner's clones (`bench_data._measure`), made from this store's kept seed."""

    def create(job: str) -> str:
        return store.create(job, None if job in ("seed", "rebuild") else "seed", guard)

    return _Targets(create, store.drop)


def borrowed(store: Store) -> Borrowed | None:
    """The pooled path's two addresses, as the job runner takes them."""
    if isinstance(store, Files):
        return None
    server = store.server
    return Borrowed(
        server._url(server.database, "postgres"), server._url(server.pooler, "postgres")
    )


@contextmanager
def watched(guard: Guard, store: Store) -> Iterator[None]:
    if isinstance(store, Databases):
        guard.postgres = store.server.usage
    try:
        yield
    finally:
        guard.postgres = None


def clear(folder: Path) -> None:
    """What a stopped stage left in a folder of its own."""
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise Stopped("unexpected-folder")
    if folder.exists():
        shutil.rmtree(folder)


def summary(server: Server | None) -> dict[str, Any]:
    if server is None:
        return {}
    return {"postgres": postgres_image(), "pooler": POOLER, "settings": list(server.settings)}
