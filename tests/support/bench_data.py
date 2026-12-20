# SPDX-License-Identifier: Apache-2.0
"""E7's shared runner. No target argument, inherited database or reset operation.

Each invocation owns a temporary directory and, on Postgres, a new container of the
locally cached CI image. Every operation runs in a fresh interpreter. Only the first
two build a database. Every other one gets a private copy of the verified first cut.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Never
from urllib.parse import urlsplit

from tests.support.bench_scale_limits import MIB, Guard, Limits, Stopped, follow_parent
from tests.support.child_env import measured

ROOT = Path(__file__).resolve().parents[2]
FORMAT = "mendari-bench-data/1"
SCALE_FORMAT = "mendari-bench-scale/2"
# Trials kept from before the populated grid. Still read, by their own rules, as evidence that
# says nothing of the grid. The runner never writes this format again.
SCALE_BEFORE_GRID = "mendari-bench-scale/1"
SIZES = (200, 10_000)
PATHS = ("direct", "pooled")
DIGESTS = (
    "engine_sha256",
    "harness_sha256",
    "agents_sha256",
    "typescript_sha256",
    "dependencies_sha256",
)
MAX_BYTES = 64 * 1024
WORKER = "from tests.support.bench_data import _worker; _worker()"
PROFILES = ("engine", "registry")
BACKENDS = ("sqlite", "postgres")
COMMON_JOBS = ("seed", "rebuild", "verify", "purge")
ENGINE_JOBS = (*COMMON_JOBS, "tail", "export", "queue", "benchmark", "resume")
SETTINGS = (
    "MENDARI_",
    "PG",
    "POSTGRES_",
    "DATABASE_",
    "VERCEL",
    "AGENT_",
    "LLM_",
    "OPENAI_",
    "AI_GATEWAY",
    "DOCKER_",
    "CRON_SECRET",
)
JSON = dict[str, Any]


@dataclass(frozen=True)
class Recipe:
    engineering: ClassVar[bool] = False
    sizes: ClassVar[tuple[int, ...]] = SIZES
    window_s: ClassVar[int] = 0  # the shortest steady load of a grid cell
    signed_in: ClassVar[bool] = False  # whether the grid's callers are people, not an API key
    max_bytes: ClassVar[int] = MAX_BYTES  # one measurement's record
    reply_seconds: ClassVar[float] = 30
    profile: str
    events: int
    seed: int

    def __post_init__(self) -> None:
        if (
            self.profile not in PROFILES
            or type(self.events) is not int
            or self.events not in self.sizes
            or type(self.seed) is not int
            or not 0 <= self.seed < 2**32
        ):
            raise ValueError("invalid recipe")

    @property
    def jobs(self) -> tuple[str, ...]:
        return ENGINE_JOBS if self.profile == "engine" else COMMON_JOBS

    @property
    def queue_samples(self) -> int:
        """Replies timed in each cell of the queue job."""
        return 1 if self.events == SIZES[0] else 5

    @property
    def repeats(self) -> int:
        """Replies timed in each of the benchmark's one-caller cells."""
        return 2 if self.events == SIZES[0] else 20

    @property
    def offered(self) -> int:
        """The fewest requests scheduled in a cell of the grid."""
        return grid_offered(self.events)


class ScaleRecipe(Recipe):
    engineering = True
    sizes = (100_000, 1_000_000, 10_000_000)
    # A slow page is a figure to report, held to its ceiling: giving up on it loses the stage and
    # says nothing (the first run at a million events, e7-trials/queue-recovery.md).
    reply_seconds = 600


class QualifyingRecipe(ScaleRecipe):
    """What ADR-0041's plan asks of a figure held to a ceiling: 1,000 replies in every latency
    cell, a minute of steady load in every cell of the grid, signed-in callers, and the peak
    memory of each serving process. Only `scripts/qualify_scale.py` runs it, under a profile."""

    window_s = 60
    signed_in = True
    max_bytes = 16 * 1024 * 1024
    queue_samples = repeats = offered = 1000


class RehearsalRecipe(QualifyingRecipe):
    """The same work at sizes a laptop runs in seconds, to try the machinery. Never evidence:
    the sizes and the samples are no qualifying ones."""

    sizes = (10_000, 14_000, 20_000)
    window_s = 2
    queue_samples = repeats = 5
    offered = 16


# The worker's pipe names its recipe. Nothing else can be asked of one.
RECIPES: dict[str, type[Recipe]] = {
    kind.__name__: kind for kind in (Recipe, ScaleRecipe, QualifyingRecipe, RehearsalRecipe)
}


@dataclass(frozen=True)
class Cell:
    """One point of the populated grid: who asks, who serves, and how far the database is."""

    callers: int
    processes: int
    added_delay_ms: int
    path: str

    @property
    def label(self) -> str:
        return f"{self.path}/{self.added_delay_ms}ms/{self.processes}p/{self.callers}c"


def grid(backend: str, events: int, paths: Sequence[str]) -> tuple[Cell, ...]:
    """Every cell a benchmark of this cut runs, those on the same servers together. A SQLite
    file has no distance and no pooler: its cells are the local HTTP control, at 0 ms. The
    200-event cut proves the wiring, so it leaves out 5 ms."""
    if backend not in BACKENDS or tuple(paths) not in (PATHS[:1], PATHS):
        raise ValueError("invalid grid")
    if backend == "sqlite" and len(paths) > 1:
        raise ValueError("no pooler serves SQLite")
    delays = (0,) if backend == "sqlite" else (0, 1) if events == SIZES[0] else (0, 1, 5)
    return tuple(
        Cell(callers, processes, delay, path)
        for path in paths
        for delay in delays
        for processes in (1, 2)
        for callers in (1, 8)
    )


def grid_offered(events: int) -> int:
    """Requests scheduled in each cell. Far too few to qualify anything: a thousand would be."""
    return 8 if events == SIZES[0] else 64


def scheduled(recipe: Recipe, per_s: float) -> int:
    """What a cell offers at this rate: the recipe's fewest, or its whole window's worth."""
    return max(recipe.offered, math.ceil(per_s * recipe.window_s))


def grid_decisions(job: JSON) -> int:
    """What the grid added to the store, its warm-ups included."""
    return sum(int(c["warmup"]) + int(c["created"]) for c in job.get("grid", {}).values())


def encoded(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sources() -> JSON:
    """Fingerprints of the actual code and fixture inputs, even in a dirty checkout."""

    def files(*paths: Path) -> str:
        return digest(
            encoded(
                {
                    str(path.relative_to(ROOT)): digest(path.read_bytes())
                    for path in paths
                    if path.is_file() and not path.is_symlink() and "__pycache__" not in path.parts
                }
            )
        )

    return {
        "engine_sha256": files(*(ROOT / "src/mendari").rglob("*.py")),
        "harness_sha256": files(
            ROOT / "scripts/bench_data.py",
            ROOT / "scripts/bench_scale.py",
            ROOT / "scripts/bench_chain.py",
            ROOT / "tests/support/delay_proxy.py",
            ROOT / "tests/support/metered.py",
            ROOT / "tests/support/round_trips.py",
            *(ROOT / "tests/support").glob("bench_data*.py"),
            *(ROOT / "tests/support").glob("bench_scale*.py"),
        ),
        "agents_sha256": files(
            *(ROOT / "agents/portal-message-agent").rglob("*"),
            *(ROOT / "tests/fixtures/mini-agents").rglob("*"),
        ),
        "typescript_sha256": files(
            *(ROOT / "verifiers/log/src").rglob("*.ts"),
            ROOT / "verifiers/log/tsconfig.json",
            ROOT / "verifiers/log/package-lock.json",
        ),
        "dependencies_sha256": digest((ROOT / "uv.lock").read_bytes()),
    }


def elapsed(start: int) -> float:
    """Milliseconds on the real monotonic counter, independent of the scenario's UTC clock."""
    return (time.perf_counter_ns() - start) / 1_000_000


def rss_bytes(peak: int, system: str) -> int:
    if peak <= 0 or system not in ("darwin", "linux"):
        raise ValueError("missing or unsupported RSS")
    return peak if system == "darwin" else peak * 1024


def _linux_peak_kib(status: str) -> int:
    """Parse VmHWM (KiB) from Linux /proc/self/status: this process's own post-exec peak RSS."""
    for line in status.splitlines():
        if line.startswith("VmHWM:"):
            parts = line.split()
            if len(parts) == 3 and parts[2] == "kB":
                return int(parts[1])
            raise ValueError("unexpected VmHWM format")
    raise ValueError("missing VmHWM")


def peak_bytes() -> int:
    if sys.platform == "linux":
        # On Linux, execve() folds the parent's hiwater_rss into the child's ru_maxrss
        # before replacing mm_struct, so RUSAGE_SELF reflects a larger parent (such as a
        # long-lived pytest worker) instead of the fresh worker. /proc/self/status VmHWM
        # measures only this process's own post-exec peak resident set size.
        return rss_bytes(_linux_peak_kib(Path("/proc/self/status").read_text()), "linux")
    import resource

    return rss_bytes(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, sys.platform)


def latencies(samples: Sequence[float]) -> JSON:
    ordered = sorted(samples)
    if not ordered or not all(math.isfinite(x) and x >= 0 for x in ordered):
        raise ValueError("invalid latency samples")
    return {
        "samples": len(ordered),
        **{f"p{p}_ms": ordered[math.ceil(p * len(ordered) / 100) - 1] for p in (50, 95, 99)},
        "max_ms": ordered[-1],
    }


def postgres_port(identity: str, owners: Sequence[str], ports: JSON) -> int:
    """Use only the loopback port Docker assigned to this run, with a unique owner."""
    entries = ports.get("5432/tcp")
    if (
        list(owners) != [identity]
        or not entries
        or len(entries) != 1
        or entries[0].get("HostIp") != "127.0.0.1"
    ):
        raise ValueError("ambiguous Postgres port")
    port = int(entries[0]["HostPort"])
    if not 0 < port <= 65535:
        raise ValueError("invalid Postgres port")
    return port


class _Targets:
    def __init__(self, create: Callable[[str], str], remove: Callable[[str], None]) -> None:
        self.create = create
        self.remove = remove
        self.owned: set[str] = set()

    def __call__(self, job: str) -> str:
        if job not in ENGINE_JOBS:
            raise ValueError("unknown job")
        target = self.create(job)
        self.owned.add(job)
        return target

    def release(self, job: str) -> None:
        if job not in self.owned or job == "seed":
            raise ValueError("not a private clone")
        self.remove(job)
        self.owned.remove(job)


@contextmanager
def _postgres(
    guard: Guard | None = None, name: str | None = None, settings: Sequence[str] = ()
) -> Iterator[_Targets]:
    """Own the server too. Never connect to a pre-existing name or a user-specified port.
    `name`: what `docker ps` shows; one already taken is refused by Docker. `settings`: the
    server's own, beside the image's."""
    pin = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())
    password = secrets.token_hex(32)
    command = ["docker"]

    def docker(*args: str, timeout: int = 60) -> str:
        return subprocess.run(
            [*command, *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
            env={
                "HOME": str(Path.home()),
                "PATH": os.environ["PATH"],
                "POSTGRES_PASSWORD": password,
            },
        ).stdout.strip()

    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith("unix:///"):
        raise ValueError("Docker must be local")
    command.extend(["--host", endpoint])
    identity = docker(
        "run",
        "--detach",
        "--rm",
        "--pull=never",
        *(["--name", name] if name else []),
        *(["--memory", f"{guard.limits.rss_mib}m"] if guard else []),
        "--env",
        "POSTGRES_PASSWORD",
        "--publish",
        "127.0.0.1::5432",
        "--label",
        "mendari.bench-data=engineering" if guard else "mendari.bench-data=development",
        pin["image"],
        *(part for setting in settings for part in ("-c", setting)),
    )
    if not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise ValueError("no container id")
    try:

        def port() -> int:
            ports = json.loads(
                docker("inspect", "--format", "{{json .NetworkSettings.Ports}}", identity)
            )
            public = postgres_port(identity, [identity], ports)
            shown = docker("ps", "--no-trunc", "--format", "{{.ID}} {{.Ports}}")
            owners = [line.split()[0] for line in shown.splitlines() if f":{public}->" in line]
            return postgres_port(identity, owners, ports)

        port()
        docker(
            "exec",
            identity,
            "sh",
            "-ec",
            "for i in $(seq 1 40); do pg_isready -q -h 127.0.0.1 -U postgres && exit 0; "
            "sleep 1; done; exit 1",
        )
        version = docker("exec", identity, "psql", "-U", "postgres", "-Atc", "SELECT version()")
        if pin["platform"] not in version or not version.startswith(
            f"PostgreSQL {pin['server_version']} "
        ):
            raise ValueError("Postgres version differs from CI")

        def usage() -> tuple[int, int]:
            lines = docker(
                "exec", identity, "sh", "-ec", 'du -sk "$PGDATA"; df -Pk "$PGDATA"', timeout=10
            ).splitlines()
            return int(lines[0].split()[0]) * 1024, int(lines[-1].split()[3]) * 1024

        if guard:
            guard.postgres = usage
            guard.preflight()
        timeout = guard.limits.worker_seconds if guard else 60

        def create(job: str) -> str:
            name = f"e7_{job}"
            template = "template0" if job in ("seed", "rebuild") else "e7_seed"
            docker(
                "exec",
                identity,
                "createdb",
                "-U",
                "postgres",
                "-T",
                template,
                name,
                timeout=timeout,
            )
            return f"postgresql://postgres:{password}@127.0.0.1:{port()}/{name}?sslmode=disable"

        def remove(job: str) -> None:
            docker("exec", identity, "dropdb", "-U", "postgres", f"e7_{job}", timeout=timeout)

        yield _Targets(create, remove)
    finally:
        if guard:
            guard.postgres = None
        docker("stop", "--time", "10", identity)


@dataclass(frozen=True)
class Borrowed:
    """The repository's two disposable test containers (CLAUDE.md), for the pooled path: a
    Postgres and a PgBouncer in front of it. Only databases made here are touched or dropped."""

    postgres: str = field(repr=False)
    pooler: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        for url in filter(None, (self.postgres, self.pooler)):
            parts = urlsplit(url)
            if (
                parts.scheme != "postgresql"
                or parts.hostname not in ("127.0.0.1", "localhost")
                or not parts.port
            ):
                raise ValueError("not a local test container")
        if not self.postgres:
            raise ValueError("missing test container")

    @property
    def paths(self) -> tuple[str, ...]:
        return PATHS if self.pooler else PATHS[:1]

    @staticmethod
    def _named(url: str, name: str) -> str:
        parts = urlsplit(url)
        login = parts.netloc.rpartition("@")[0]
        return f"postgresql://{login}@127.0.0.1:{parts.port}/{name}?sslmode=disable"

    def direct(self, name: str) -> str:
        return self._named(self.postgres, name)

    def pooled(self, target: str) -> str:
        """The same database as `target`, through the pooler."""
        return self._named(self.pooler, urlsplit(target).path.removeprefix("/"))


@contextmanager
def _borrowed(servers: Borrowed, guard: Guard | None = None) -> Iterator[_Targets]:
    """Databases of this run's own on a server someone else started and goes on using."""
    import psycopg

    pin = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())
    prefix = f"e7_{secrets.token_hex(6)}"
    made: set[str] = set()

    def sql(statement: str) -> list[Any]:
        with psycopg.connect(servers.postgres, autocommit=True, connect_timeout=30) as connection:
            found = connection.execute(statement.encode())
            return found.fetchall() if found.description else []

    version = str(sql("SELECT version()")[0][0])
    if pin["platform"] not in version or not version.startswith(
        f"PostgreSQL {pin['server_version']} "
    ):
        raise ValueError("Postgres version differs from CI")

    def usage() -> tuple[int, int]:
        # This run's databases only. The server's own disk is not this run's to read: the
        # second figure, the free space, is this machine's.
        size = sql(
            "SELECT COALESCE(SUM(pg_database_size(oid)), 0)::bigint FROM pg_database "
            f"WHERE starts_with(datname, '{prefix}_')"
        )[0][0]
        return int(size), shutil.disk_usage(ROOT).free

    def create(job: str) -> str:
        name = f"{prefix}_{job}"
        template = "template0" if job in ("seed", "rebuild") else f"{prefix}_seed"
        sql(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
        made.add(name)
        return servers.direct(name)

    def remove(job: str) -> None:
        name = f"{prefix}_{job}"
        sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')  # the pooler keeps connections
        made.discard(name)

    if guard:
        guard.postgres = usage
    try:
        if guard:
            guard.preflight()
        yield _Targets(create, remove)
    finally:
        if guard:
            guard.postgres = None
        for name in sorted(made):
            remove(name.removeprefix(f"{prefix}_"))


@contextmanager
def _databases(
    root: Path, backend: str, guard: Guard | None = None, borrowed: Borrowed | None = None
) -> Iterator[_Targets]:
    if borrowed is not None:
        with _borrowed(borrowed, guard) as create:
            yield create
        return
    if backend == "postgres":
        with _postgres(guard) as create:
            yield create
        return

    def sidecars(job: str) -> Iterator[Path]:
        for suffix in ("-wal", "-shm", "-journal"):
            yield root / f"{job}.db{suffix}"

    def sqlite(job: str) -> str:
        path = root / f"{job}.db"
        copy = job not in ("seed", "rebuild")
        # Seed process exited, its last connection closed and its WAL checkpointed.
        if copy and any(p.exists() for p in sidecars("seed")):
            raise ValueError("snapshot still has a journal")
        if any(p.exists() for p in sidecars(job)):
            raise FileExistsError("existing sidecar")
        source = root / "seed.db"
        if guard and job != "seed":
            guard.check(reserving=source.stat().st_size)
        with path.open("xb") as destination:
            if copy:
                with source.open("rb") as original:
                    while chunk := original.read(MIB):
                        destination.write(chunk)
                        if guard and destination.tell() % (64 * MIB) == 0:
                            guard.check()
        return str(path)

    def remove(job: str) -> None:
        for sidecar in sidecars(job):
            sidecar.unlink(missing_ok=True)
        (root / f"{job}.db").unlink()

    yield _Targets(sqlite, remove)


def local_only(event: str, args: tuple[Any, ...]) -> None:
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        host = args[0] if event == "socket.getaddrinfo" else args[1][0]
        if host != "127.0.0.1":
            raise PermissionError("nonlocal network access")


_LOCATIONS = (
    "bench_data",
    "bench_data_fixture",
    "bench_data_http",
    "bench_data_engine",
    "bench_data_registry",
    "bench_data_stream",
)
_KINDS = ("timeout", "transport", "validation", "database", "other")


class WorkerFailure(Stopped):
    """A failed measurement, never an answer. Only closed codes can leave the process."""

    def __init__(self, diagnostic: JSON):
        if not (
            isinstance(diagnostic, dict)
            and set(diagnostic) == {"module", "line", "kind"}
            and diagnostic["module"] in _LOCATIONS
            and diagnostic["kind"] in _KINDS
            and type(diagnostic["line"]) is int
            and 0 < diagnostic["line"] <= 100_000
        ):
            raise ValueError("invalid worker diagnostic")
        super().__init__("worker-failed")
        self.diagnostic = dict(diagnostic)


def _location(error: Exception) -> JSON:
    """Keep the innermost harness call site, never values, messages or stack text."""
    import httpx

    kind = "other"
    if isinstance(error, TimeoutError | httpx.TimeoutException | subprocess.TimeoutExpired):
        kind = "timeout"
    elif isinstance(error, httpx.HTTPError):
        kind = "transport"
    elif isinstance(error, sqlite3.Error):
        kind = "database"
    elif isinstance(error, ValueError | AssertionError | KeyError | TypeError):
        kind = "validation"
    site = error.__traceback__
    location: JSON = {}
    while site is not None:
        code = site.tb_frame.f_code
        module = Path(code.co_filename).stem
        if module in _LOCATIONS and code.co_name != "require":
            location = {"module": module, "line": site.tb_lineno, "kind": kind}
        site = site.tb_next
    return location


def _worker() -> None:
    """Private pipe from the parent. Keep settings, seeded randomness and RSS in this child."""

    sys.addaudithook(local_only)
    # Reserve the pipe for one bounded result. Application logs never join the report.
    pipe = os.dup(sys.stdout.fileno())
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())
    from tests.support.bench_data_fixture import exercise

    request = json.load(sys.stdin)
    made = RECIPES[request["kind"]](**request["recipe"])
    if made.engineering:
        follow_parent()
    try:
        result = exercise(
            made,
            request["job"],
            request["target"],
            Path(request["folder"]),
            request["fixture"],
            verifier_seconds=request["verifier_seconds"],
            pooler=request["pooler"],
        )
        result["peak_rss_bytes"] = peak_bytes()
        record = encoded(result)
        if len(record) > made.max_bytes:
            raise ValueError("oversized measurement")
    except Exception as error:
        if not made.engineering:
            raise
        record = encoded({"worker_failed": _location(error)})
    with os.fdopen(pipe, "wb") as output:
        output.write(record)


def _child(
    recipe: Recipe,
    job: str,
    target: str,
    folder: Path,
    fixture: JSON,
    *,
    guard: Guard | None = None,
    pooler: str | None = None,
) -> JSON:
    folder.mkdir()
    request = {
        "recipe": asdict(recipe),
        "kind": type(recipe).__name__,
        "verifier_seconds": guard.limits.worker_seconds if guard else 120,
        "job": job,
        "target": target,
        "folder": str(folder),
        "fixture": fixture,
        "pooler": pooler,
    }
    # No inherited deployment, proxy, credential, provider or libpq configuration. No URL on
    # the command line. Only the worker can see the server's random, disposable password.
    env = measured(
        {
            "HOME": str(folder),
            "TMPDIR": str(folder),
            "TZ": "UTC",
            "PYTHONHASHSEED": "0",
            "PYTHONUTF8": "1",
        }
    )
    args = [sys.executable, "-c", WORKER]
    start = time.perf_counter_ns()
    if guard:
        output = guard.run(args, cwd=ROOT, env=env, request=encoded(request))
    else:
        process = subprocess.run(
            args, cwd=ROOT, env=env, input=encoded(request), capture_output=True, timeout=900
        )
        if process.returncode:
            raise RuntimeError("worker failed")
        output = process.stdout
    wall = elapsed(start)
    if len(output) > recipe.max_bytes:
        # Do not echo exception messages, request bodies, file paths or connection strings.
        raise RuntimeError("worker failed")
    result = json.loads(output)
    if guard:
        if isinstance(result, dict) and "worker_failed" in result:
            raise WorkerFailure(result["worker_failed"])
        if wall > guard.limits.worker_seconds * 1000:
            raise Stopped("worker-timeout")
        guard.check_rss(result["peak_rss_bytes"])
        if "typescript" in result:
            guard.check_rss(result["typescript"]["peak_rss_bytes"])
        guard.check()
    return {**result, "wall_ms": wall}


def check_notes(fixture: JSON, job: str, result: JSON) -> None:
    """Every synthetic reference names one note, including those erased by a sweep.
    Each new HTTP decision contributes one proposal. A replay contributes none."""
    references = fixture["rows"]["notes"]
    if references != sum(
        fixture["by_event"][event]
        for event in ("action.proposed", "output.held", "review.resolved", "feedback.recorded")
    ):
        raise ValueError("wrong note population")
    erased = fixture["expired"]["notes"] if job in ("purge", "resume") else 0
    if job == "benchmark":
        references += result["created"] + result["warmup"] + grid_decisions(result)
    expected = {"checked": references - erased, "erased": erased, "unchecked": 0}
    if result.get("notes") != expected or any(type(n) is not int for n in result["notes"].values()):
        raise ValueError("incomplete note checks")


def _batches(data: Any, rows: int, compact: bool) -> bool:
    # The writer's 500-row boundary is also the interruption boundary.
    total = math.ceil(rows / 500)
    if not compact:
        return (
            isinstance(data, list)
            and len(data) == total
            and sum(b["rows"] for b in data) == rows
            and all(b["elapsed_ms"] > 0 for b in data)
        )
    if not isinstance(data, dict) or (
        data["count"] != total or data["rows"] != rows or data["elapsed_ms"] <= 0
    ):
        return False
    for sample, n in (("first", 1), ("middle", 1 + total // 2), ("last", total)):
        batch = data[sample]
        if not (
            batch["number"] == n
            and batch["rows"] == min(500, rows - (n - 1) * 500)
            and 0 < batch["elapsed_ms"] <= data["elapsed_ms"]
        ):
            return False
    return True


def _positive(value: Any) -> bool:
    """A JSON boolean is never a duration, even when it compares equal to one."""
    return type(value) in (float, int) and 0 < value < math.inf


def _tail(recipe: Recipe, fixture: JSON, job: JSON) -> None:
    events, cutoff = fixture["events"], fixture["checkpoint_events"]
    if (
        type(events) is not int
        or type(cutoff) is not int
        or events != recipe.events
        or not 0 < cutoff < events
        or "notes" in job
    ):
        raise ValueError("invalid checkpoint or suffix evidence")
    expected = events - cutoff
    if (
        job["ok"] is True
        and type(job.get("verified_events")) is int
        and job["verified_events"] == expected
        and "failure" not in job
        and "attempted_events" not in job
    ):
        return
    # A historical development failure is evidence of a particular log walk,
    # never evidence of successful verification. At this checkpoint both
    # the bridge and key introduction precede the zero-based suffix leaves.
    failure = job.get("failure")
    if (
        not recipe.engineering
        and job["ok"] is False
        and "verified_events" not in job
        and "order_findings" not in job
        and type(job.get("attempted_events")) is int
        and job["attempted_events"] == expected
        and isinstance(failure, dict)
        and failure.get("reason") == "log"
        and failure.get("code") == "org_walk"
        and all(
            type(failure.get(k)) is int
            for k in ("sequence", "leaf", "previous_leaf", "first_tail_leaf", "page_size")
        )
        and 0 < failure["previous_leaf"] < failure["first_tail_leaf"] == cutoff + 2
        and 0 < failure["page_size"] <= failure["leaf"] - failure["first_tail_leaf"]
        and failure["leaf"] == failure["sequence"] + 1 <= events + 1
    ):
        return
    raise ValueError("incomplete tail")


def _engine_job(recipe: Recipe, name: str, fixture: JSON, job: JSON, typescript: bool) -> None:
    events = fixture["events"]
    if name == "tail":
        _tail(recipe, fixture, job)
        return
    if name == "export":
        if not (
            type(job["verified_leaves"]) is int
            and job["verified_leaves"] == fixture["leaves"]
            and type(job["bytes"]) is int
            and job["bytes"] > 0
            and re.fullmatch(r"[0-9a-f]{64}", job["sha256"])
            and type(job["streams"]) is int
            and job["streams"] == len(fixture["decisions_per_owner"]) + 1
            and ("typescript" in job) == typescript
        ):
            raise ValueError("incomplete export")
        phases = [job["write_ms"], job["elapsed_ms"]]
        if typescript:
            node = job["typescript"]
            if not (
                type(node["verified_leaves"]) is int
                and node["verified_leaves"] == fixture["leaves"]
                and type(node["peak_rss_bytes"]) is int
                and node["peak_rss_bytes"] > 0
            ):
                raise ValueError("missing second verifier")
            phases.append(node["elapsed_ms"])
        # Writing and each independent verification run in sequence. None of
        # these intervals overlaps another or extends beyond the worker.
        if not (_positive(job["wall_ms"]) and all(map(_positive, phases))) or (
            sum(phases) > job["wall_ms"]
        ):
            raise ValueError("inconsistent export durations")
        return
    check_notes(fixture, name, job)
    if name in ("purge", "resume") and not (
        job["removed"] == fixture["expired"]
        and job["removed"]["inputs"] == events // 10
        and job["removed_parts"] == 6
        and job["interrupted_after_inputs"] == (0 if name == "purge" else min(500, events // 10))
        and all(
            _batches(job["batches"][key], job["removed"][key], recipe.engineering)
            for key in ("inputs", "notes", "written")
        )
        and job["remaining_inputs"] == fixture["rows"]["decision_inputs"] - events // 10
        and job["application_readable"] == 0
        and job["remaining_copies"] == fixture["expired_copies"] == 2
        and job["verified_events"]
        == events + sum(job["removed"][k] for k in ("inputs", "notes")) + 3
    ):
        raise ValueError("wrong retention result")
    if name == "queue":
        labels = {
            f"{org}/{role}/{agent}"
            for org in ("hot", "small", "empty")
            for role in ("viewer", "reviewer")
            for agent in ("all", "many", "missing")
        }
        if not (
            job["audited_reads"] > 0
            and job["verified_events"] == events + job["audited_reads"]
            and set(job["cells"]) == labels
            and all(
                c["returned"] == 0
                if label.startswith("empty/") or label.endswith("/missing")
                else 0 < c["returned"] <= 50
                for label, c in job["cells"].items()
            )
            and job["audited_reads"]
            == sum(
                c["returned"] * c["samples"]
                for label, c in job["cells"].items()
                if "/reviewer/" in label
            )
        ):
            raise ValueError("incomplete queue")
        expected_samples = recipe.queue_samples
    elif name == "benchmark":
        if not (
            job["offered"]
            == job["admitted"]
            == job["replies"]
            == job["created"] + job["cells"]["replay"]["samples"]
            and job["verified_events"]
            == events + 2 + 2 * (job["created"] + job["warmup"] + grid_decisions(job))
            and job["refused"] == 0
            and set(job["cells"]) == {"unkeyed", "keyed", "replay", "linked", "heavy", "warm"}
        ):
            raise ValueError("incomplete benchmark")
        expected_samples = recipe.repeats
    else:
        return
    for label, cell in job["cells"].items():
        if not (
            cell["samples"] == (job["warmup"] if label == "warm" else expected_samples)
            and all(cell[k] == v for k, v in latencies(cell["values_ms"]).items())
            and 0 < cell["p50_ms"] <= cell["p95_ms"] <= cell["p99_ms"] <= cell["max_ms"]
        ):
            raise ValueError("missing latency samples")


def _check_grid(recipe: Recipe, backend: str, paths: Sequence[str], job: JSON) -> None:
    """Every cell of the cut's grid, each with all its requests accounted for, the calls it was
    metered, the raw timings its percentiles are read from and, on Postgres, its own path as the
    server saw it. One absent, or one more, is no grid."""
    cells = {cell.label: cell for cell in grid(backend, recipe.events, paths)}
    if set(job["grid"]) != set(cells):
        raise ValueError("missing grid cell")
    for label, cell in cells.items():
        got = job["grid"][label]
        counts = ("warmup", "warmup_refused", "offered", "admitted", "completed", "refused")
        made = got["warmup"] + got["created"]
        if not (
            all(got[key] == value for key, value in asdict(cell).items())
            and all(
                type(got.get(key)) is int and got[key] >= 0
                for key in (*counts, "created", "metered")
            )
            and made <= got["metered"] <= made + got["refused"] + got["warmup_refused"]
            and got["warmup"] > 0
            and got["offered"] == got["admitted"] + got["refused"]
            and got["offered"] == scheduled(recipe, got["offered_per_s"])
            and 0 < got["admitted"] == got["completed"] == got["created"] == got["samples"]
            and all(got[k] == v for k, v in latencies(got["values_ms"]).items())
            and got["p50_ms"] > 0
            and all(_positive(got[key]) for key in ("offered_per_s", "completed_per_s"))
            and all(
                (key in got) == (backend == "postgres")
                for key in ("postgres", "round_trip_ms", "observed_path")
            )
        ):
            raise ValueError("incomplete grid cell")
        if recipe.signed_in and not (
            got["signed_in"] is True
            and len(got["server_peak_bytes"]) == cell.processes
            and all(type(n) is int and n > 0 for n in got["server_peak_bytes"])
        ):
            raise ValueError("missing serving process")
        if backend == "postgres" and not (
            got["round_trip_ms"] > cell.added_delay_ms
            and got["observed_path"] == cell.path
            and got["postgres"]["locks"] >= got["created"]
            and got["postgres"]["max_statements_under_lock"] > 0
        ):
            raise ValueError("missing Postgres measurements")


def _check_job(recipe: Recipe, name: str, fixture: JSON, job: JSON, typescript: bool) -> None:
    """Stop at the first incomplete job. Use this same check on a report read back."""
    durations = ["elapsed_ms"]
    if name in ("seed", "rebuild"):
        durations.extend(("open_ms", "write_ms", "validation_ms"))
    if name == "export":
        durations.append("write_ms")
    if name in ("purge", "resume"):
        durations.append("empty_ms")
    if name not in ("verify", "tail", "export"):
        durations.append("verify_ms")
        if recipe.profile == "engine" or name != "purge":
            durations.append("integrate_ms")
            if job["turns"] < 1 or job["leaves"] != job["verified_events"] + 2:
                raise ValueError("incomplete signed cut")
    if not (
        type(job["peak_rss_bytes"]) is int
        and job["peak_rss_bytes"] > 0
        and type(job["prepare_database_ms"]) in (int, float)
        and 0 <= job["prepare_database_ms"] < math.inf
        and len(job["load_1m"]) == 2
        and _positive(job["wall_ms"])
        and all(_positive(job[key]) and job["wall_ms"] >= job[key] for key in durations)
        and all(
            type(job[key]) is int and job[key] >= 0
            for key in ("order_findings", "verified_events", "starting_events", "turns", "leaves")
            if key in job
        )
    ):
        raise ValueError("missing measurement")
    if name != "tail" and job.get("ok", True) is not True:
        raise ValueError("worker refused")
    if name in ("seed", "rebuild"):
        if not (
            job["storage"]["database_bytes"] > 0
            and job["verified_events"] == recipe.events == fixture["events"]
            and job["leaves"] == fixture["leaves"] == recipe.events + 2
            and sum(fixture["by_event"].values()) == recipe.events
            and fixture["sha256"]
            == digest(encoded({k: v for k, v in fixture.items() if k != "sha256"}))
        ):
            raise ValueError("incomplete build")
    elif job["starting_head"] != fixture["head"] or job["starting_events"] != recipe.events:
        raise ValueError("wrong starting cut")
    if name == "verify" and not (job["ok"] is True and job["verified_events"] == recipe.events):
        raise ValueError("incomplete verification")
    if name != "export" and job.get("ok") is not False and job["order_findings"] != 0:
        raise ValueError("stop findings")
    if recipe.profile == "engine":
        _engine_job(recipe, name, fixture, job, typescript)
    elif name == "purge" and (
        job["removed"] != {"orphan_archives": 1} or job["verified_events"] != recipe.events
    ):
        raise ValueError("wrong registry cleanup")


def validate_report(report: JSON) -> None:
    """Refuse missing jobs, corrupt cuts and missing OS samples. No qualification verdict."""
    try:
        engineering = report["scope"] == "engineering"
        recipe = (ScaleRecipe if engineering else Recipe)(**report["recipe"])
        fixture, results = report["fixture"], report["measurements"]
        before_grid = engineering and report["format"] == SCALE_BEFORE_GRID
        if not (
            (before_grid or report["format"] == (SCALE_FORMAT if engineering else FORMAT))
            and all(re.fullmatch(r"[0-9a-f]{64}", report[key]) for key in DIGESTS)
            and report["scope"] in ("engineering", "development")
            and report["qualifying"] is False
            and report["recipe_version"] == f"e7-{report['scope']}/1"
            and report["backend"] in BACKENDS
            and set(results) == set(recipe.jobs)
            and fixture["sha256"] == report["rebuild_sha256"]
            and report["failed"] == (["tail"] if results.get("tail", {}).get("ok") is False else [])
            and len(encoded(report)) + 1 <= MAX_BYTES
        ):
            raise ValueError("incomplete report")
        if engineering:
            limits = Limits(**report["limits"])
            usage = report["observed"]
            if not (
                not report["failed"]
                and ("typescript" in report) == (recipe.profile == "engine")
                and 0 < usage["peak_scratch_bytes"] <= limits.scratch_mib * MIB
                and usage["minimum_free_bytes"] >= limits.reserve_mib * MIB
                and 0 <= usage["sampled_group_rss_bytes"] <= limits.rss_mib * MIB
                and all(
                    job["peak_rss_bytes"] <= limits.rss_mib * MIB
                    and job["wall_ms"] <= limits.worker_seconds * 1000
                    and job.get("typescript", {}).get("peak_rss_bytes", 0) <= limits.rss_mib * MIB
                    for job in results.values()
                )
            ):
                raise ValueError("incomplete engineering observation")
        if "typescript" in report:
            build = report["typescript"]
            if not (
                recipe.profile == "engine"
                and re.fullmatch(r"v24\.\d+\.\d+", build["node"])
                and re.fullmatch(r"[0-9a-f]{64}", build["lock_sha256"])
                and _positive(build["build_ms"])
            ):
                raise ValueError("incomplete second verifier build")
        for name, job in results.items():
            _check_job(recipe, name, fixture, job, "typescript" in report)
        if before_grid:
            if "paths" in report or "grid" in results.get("benchmark", {}):
                raise ValueError("a grid in a report from before it")
        elif recipe.profile == "engine":
            _check_grid(recipe, report["backend"], report["paths"], results["benchmark"])
    except (KeyError, TypeError) as error:
        raise ValueError("missing field") from error


def build_typescript(folder: Path, guard: Guard | None = None) -> JSON:
    """Optional Node 24 cross-check. Compile a clean copy, no download or install scripts."""
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        raise RuntimeError("TypeScript requires Node and npm")
    source = ROOT / "verifiers/log"
    start = time.perf_counter_ns()
    folder.mkdir()
    shutil.copytree(source / "src", folder / "src")
    for name in ("package.json", "package-lock.json", "tsconfig.json"):
        shutil.copyfile(source / name, folder / name)
    (folder / "node").symlink_to(node)
    env = {
        "HOME": str(folder),
        "TMPDIR": str(folder),
        "PATH": str(Path(node).parent) + os.pathsep + os.defpath,
        "npm_config_cache": str(Path.home() / ".npm"),
        "npm_config_logs_dir": str(folder / "npm-logs"),
        "npm_config_update_notifier": "false",
    }

    def command(*args: str) -> str:
        if guard:
            output = guard.run(args, cwd=folder, env=env, request=b"")
            guard.check()
            return output.decode().strip()
        return subprocess.run(
            list(args), cwd=folder, env=env, capture_output=True, text=True, check=True, timeout=120
        ).stdout.strip()

    version = command(node, "--version")
    if not re.fullmatch(r"v24\.\d+\.\d+", version):
        raise RuntimeError("TypeScript requires Node 24")
    command(npm, "ci", "--offline", "--no-audit", "--no-fund", "--ignore-scripts")
    command(node, "node_modules/typescript/bin/tsc")
    return {
        "node": version,
        "build_ms": elapsed(start),
        "lock_sha256": digest((folder / "package-lock.json").read_bytes()),
    }


def _measure(
    recipe: Recipe,
    report: JSON,
    job: str,
    root: Path,
    targets: _Targets,
    guard: Guard | None,
    borrowed: Borrowed | None = None,
) -> JSON:
    folder = root / job
    load = os.getloadavg()[0]
    if guard:
        reserve = 0
        if report["backend"] == "postgres" and job != "seed":
            reserve = report["measurements"]["seed"]["storage"]["database_bytes"]
        guard.check(reserving=reserve)
    start = time.perf_counter_ns()
    target = targets(job)
    prepare = elapsed(start)
    try:
        args = (recipe, job, target, folder, report.get("fixture", {}))
        more: JSON = {}
        if borrowed and borrowed.pooler and job == "benchmark":
            more["pooler"] = borrowed.pooled(target)
        if guard:
            guard.check()
            stats = _child(*args, guard=guard, **more)
        else:
            try:
                stats = _child(*args, **more)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(job) from exc
        stats.update(prepare_database_ms=prepare, load_1m=[load, os.getloadavg()[0]])
        if job == "seed":
            report["fixture"] = stats.pop("fixture")
        elif job == "rebuild":
            second = stats.pop("fixture")
            if second != report["fixture"]:
                raise Stopped("non-reproducible-fixture")
            report["rebuild_sha256"] = second["sha256"]
        _check_job(recipe, job, report["fixture"], stats, "typescript" in report)
        if job == "benchmark":
            _check_grid(recipe, report["backend"], report["paths"], stats)
        return stats
    finally:
        # Each private database and its export can go as soon as its worker has exited.
        # The seed and its independent queue witness live until every stage has finished.
        if job != "seed":
            targets.release(job)
            if folder.exists():
                shutil.rmtree(folder)


def _counts(job: JSON) -> JSON:
    """Only bounded aggregate observations survive a later worker failure."""
    keys = (
        "verified_events",
        "verified_leaves",
        "notes",
        "removed",
        "interrupted_after_inputs",
        "remaining_copies",
        "application_readable",
        "audited_reads",
        "created",
        "replies",
        "turns",
        "elapsed_ms",
        "wall_ms",
        "peak_rss_bytes",
    )
    result = {key: job[key] for key in keys if key in job}
    if "storage" in job:
        result["database_bytes"] = job["storage"]["database_bytes"]
    if "typescript" in job:
        result["typescript_leaves"] = job["typescript"]["verified_leaves"]
    return result


def _progress(stage: str, state: str, **counts: Any) -> None:
    event = {"scope": "engineering", "qualifying": False, "stage": stage, "state": state, **counts}
    print(encoded(event).decode(), file=sys.stderr, flush=True)


def _failure(stage: str, report: JSON, guard: Guard | None, error: BaseException) -> JSON:
    if isinstance(error, Stopped):
        reason = str(error)
    elif isinstance(error, KeyboardInterrupt):
        reason = "interrupted"
    elif isinstance(error, subprocess.TimeoutExpired):
        reason = "command-timeout"
    elif isinstance(error, (KeyError, TypeError, ValueError)):
        reason = "incomplete-evidence"
    else:
        reason = "stage-failed"
    extra = {"diagnostic": error.diagnostic} if isinstance(error, WorkerFailure) else {}
    _progress(stage, "failed", reason=reason, **extra)
    completed = {name: _counts(job) for name, job in report["measurements"].items()}
    return {
        **{key: value for key, value in report.items() if key not in ("measurements", "fixture")},
        "observed": guard.observations() if guard else {},
        "failed": [stage],
        "reason": reason,
        **extra,
        "completed": completed,
    }


def run(
    recipe: Recipe,
    backend: str,
    *,
    typescript: bool = False,
    limits: Limits | None = None,
    borrowed: Borrowed | None = None,
) -> JSON:
    if backend not in BACKENDS or any(k.startswith(SETTINGS) for k in os.environ):
        raise ValueError("inherited settings or invalid backend")
    if borrowed and (backend != "postgres" or recipe.profile != "engine"):
        raise ValueError("only an engine on Postgres has a pooled path")
    if recipe.engineering != (limits is not None):
        raise ValueError("limits required only for engineering")
    if typescript and recipe.profile != "engine":
        raise ValueError("only the engine exports a directory")
    if recipe.engineering and recipe.profile == "engine" and not typescript:
        raise ValueError("missing engineering verifier")
    scope = "engineering" if recipe.engineering else "development"
    report: JSON = {
        "format": SCALE_FORMAT if recipe.engineering else FORMAT,
        "scope": scope,
        "backend": backend,
        "recipe": asdict(recipe),
        "machine": {
            "system": platform.system(),
            "release": platform.release(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "cpus": os.cpu_count(),
            "workers": 1,
            "cache": "OS cache uncontrolled",
            "rss": "fresh worker only",
        },
        "taken_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "recipe_version": f"e7-{scope}/1",
        "qualifying": False,
        "measurements": {},
    }
    if recipe.profile == "engine":
        report["paths"] = list(borrowed.paths if borrowed else PATHS[:1])
    stage = "preflight"
    guard = None
    if limits:
        report["limits"] = asdict(limits)
    try:
        report.update(sources())
        if backend == "postgres":
            pin = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())
            report["image"] = pin["image"]
            report["server"] = "shared test container" if borrowed else "this run's own container"
        with tempfile.TemporaryDirectory(prefix="mendari-e7-") as folder:
            root = Path(folder)
            if limits:
                guard = Guard(root, limits)
                guard.preflight()
            if typescript:
                stage = "typescript"
                if guard:
                    _progress(stage, "started")
                report["typescript"] = build_typescript(root / "typescript", guard)
                if guard:
                    _progress(stage, "completed", build_ms=report["typescript"]["build_ms"])
            stage = "provision"
            with _databases(root, backend, guard, borrowed) as targets:
                for stage in recipe.jobs:
                    if guard:
                        _progress(stage, "started")
                    stats = _measure(recipe, report, stage, root, targets, guard, borrowed)
                    report["measurements"][stage] = stats
                    if guard:
                        _progress(stage, "completed", **_counts(stats))
                stage = "cleanup"
            if guard:
                report["observed"] = guard.observations()
        stage = "validation"
        report["failed"] = [
            job for job, data in report["measurements"].items() if data.get("ok") is False
        ]
        if any(report[key] != value for key, value in sources().items()):
            raise Stopped("sources-changed")
        validate_report(report)
        return report
    except (Exception, KeyboardInterrupt) as error:
        if not recipe.engineering:
            raise
        return _failure(stage, report, guard, error)


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        super().error("invalid development arguments (see --help)")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Arguments(
        description="E7 development, disposable local databases only.", allow_abbrev=False
    )
    parser.add_argument("--profile", choices=PROFILES, required=True)
    parser.add_argument("--backend", choices=BACKENDS, default="sqlite")
    parser.add_argument("--events", type=int, choices=SIZES, default=10_000)
    parser.add_argument("--seed", type=int, default=41)
    parser.add_argument(
        "--typescript",
        action="store_true",
        help="engine only: build the second verifier from the local npm cache",
    )
    args = parser.parse_args(argv)
    if args.typescript and args.profile != "engine":
        parser.error("only the engine exports a directory")
    if any(k.startswith(SETTINGS) for k in os.environ):
        parser.exit(2, "Refusing inherited deployment or database settings. Use a clean shell.\n")
    try:
        report = run(
            Recipe(args.profile, args.events, args.seed), args.backend, typescript=args.typescript
        )
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        stage = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(
            json.dumps(
                {
                    "format": FORMAT,
                    "scope": "development",
                    "failed": stage,
                    "profile": args.profile,
                    "backend": args.backend,
                    "events": args.events,
                    "seed": args.seed,
                }
            ),
            file=sys.stderr,
        )
        return 1
    print(encoded(report).decode())
    return int(bool(report["failed"]))
