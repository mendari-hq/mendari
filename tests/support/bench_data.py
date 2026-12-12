# SPDX-License-Identifier: Apache-2.0
"""E7's development runner. No target argument, inherited database or reset operation.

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
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Never

from tests.support.child_env import measured

ROOT = Path(__file__).resolve().parents[2]
FORMAT = "mendari-bench-data/1"
SIZES = (200, 10_000)
MAX_BYTES = 64 * 1024
PROFILES = ("engine", "registry")
BACKENDS = ("sqlite", "postgres")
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
    profile: str
    events: int
    seed: int

    def __post_init__(self) -> None:
        if self.profile not in PROFILES or self.events not in SIZES or not 0 <= self.seed < 2**32:
            raise ValueError("invalid development recipe")

    @property
    def jobs(self) -> tuple[str, ...]:
        both = ("seed", "rebuild", "verify", "purge")
        return both + (
            ("tail", "export", "queue", "benchmark", "resume") if self.profile == "engine" else ()
        )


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
            ROOT / "scripts/bench_chain.py",
            ROOT / "tests/support/metered.py",
            ROOT / "tests/support/round_trips.py",
            *(ROOT / "tests/support").glob("bench_data*.py"),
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


def peak_bytes() -> int:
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


@contextmanager
def _postgres() -> Iterator[Callable[[str], str]]:
    """Own the server too. Never connect to a pre-existing name or a user-specified port."""
    pin = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())
    password = secrets.token_hex(32)
    command = ["docker"]

    def docker(*args: str) -> str:
        return subprocess.run(
            [*command, *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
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
        "--env",
        "POSTGRES_PASSWORD",
        "--publish",
        "127.0.0.1::5432",
        "--label",
        "mendari.bench-data=development",
        pin["image"],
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

        def create(job: str) -> str:
            name = f"e7_{job}"
            template = "template0" if job in ("seed", "rebuild") else "e7_seed"
            docker("exec", identity, "createdb", "-U", "postgres", "-T", template, name)
            return f"postgresql://postgres:{password}@127.0.0.1:{port()}/{name}?sslmode=disable"

        yield create
    finally:
        docker("stop", "--time", "10", identity)


@contextmanager
def _databases(root: Path, backend: str) -> Iterator[Callable[[str], str]]:
    if backend == "postgres":
        with _postgres() as create:
            yield create
        return

    def sqlite(job: str) -> str:
        path = root / f"{job}.db"
        with path.open("xb") as destination:
            if job not in ("seed", "rebuild"):
                # Seed process exited, its last connection closed and its WAL checkpointed.
                source = root / "seed.db"
                if (root / "seed.db-wal").exists() or (root / "seed.db-journal").exists():
                    raise ValueError("snapshot still has a journal")
                with source.open("rb") as original:
                    shutil.copyfileobj(original, destination)
        return str(path)

    yield sqlite


def local_only(event: str, args: tuple[Any, ...]) -> None:
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        host = args[0] if event == "socket.getaddrinfo" else args[1][0]
        if host != "127.0.0.1":
            raise PermissionError("nonlocal network access")


def _worker() -> None:
    """Private pipe from the parent. Keep settings, seeded randomness and RSS in this child."""

    sys.addaudithook(local_only)
    # Reserve the pipe for one bounded result. Application logs never join the report.
    pipe = os.dup(sys.stdout.fileno())
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())
    from tests.support.bench_data_fixture import exercise

    request = json.load(sys.stdin)
    result = exercise(
        Recipe(**request["recipe"]),
        request["job"],
        request["target"],
        Path(request["folder"]),
        request["fixture"],
    )
    result["peak_rss_bytes"] = peak_bytes()
    with os.fdopen(pipe, "wb") as output:
        output.write(encoded(result))


def _child(recipe: Recipe, job: str, target: str, folder: Path, fixture: JSON) -> JSON:
    folder.mkdir()
    request = {
        "recipe": asdict(recipe),
        "job": job,
        "target": target,
        "folder": str(folder),
        "fixture": fixture,
    }
    # No inherited deployment, proxy, credential, provider or libpq configuration. No URL on
    # the command line. Only the worker can see the server's random, disposable password.
    start = time.perf_counter_ns()
    process = subprocess.run(
        [sys.executable, "-c", "from tests.support.bench_data import _worker; _worker()"],
        cwd=ROOT,
        env=measured(
            {
                "HOME": str(folder),
                "TMPDIR": str(folder),
                "TZ": "UTC",
                "PYTHONHASHSEED": "0",
                "PYTHONUTF8": "1",
            }
        ),
        input=encoded(request),
        capture_output=True,
        timeout=900,
        check=False,
    )
    wall = elapsed(start)
    if process.returncode or len(process.stdout) > MAX_BYTES:
        # Do not echo exception messages, request bodies, file paths or connection strings.
        raise RuntimeError("worker failed")
    result = json.loads(process.stdout)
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
        references += result["created"] + result["warmup"]
    expected = {"checked": references - erased, "erased": erased, "unchecked": 0}
    if result.get("notes") != expected or any(type(n) is not int for n in result["notes"].values()):
        raise ValueError("incomplete note checks")


def _engine_results(fixture: JSON, results: JSON, failures: list[str]) -> None:
    events = fixture["events"]
    for name in ("seed", "rebuild", "verify", "purge", "resume", "queue", "benchmark"):
        check_notes(fixture, name, results[name])
    tail = results["tail"]
    expected = events - fixture["checkpoint_events"]
    if tail["ok"]:
        if failures or tail["verified_events"] != expected:
            raise ValueError("incomplete tail")
    elif not (
        failures == ["tail"]
        and tail["failure"]["code"] == "org_walk"
        and "verified_events" not in tail
        and tail["attempted_events"] == expected
    ):
        raise ValueError("unclassified tail failure")
    if results["export"]["verified_leaves"] != fixture["leaves"]:
        raise ValueError("incomplete export")
    for name in ("purge", "resume"):
        swept = results[name]
        if not (
            swept["removed"] == fixture["expired"]
            and swept["removed"]["inputs"] == events // 10
            and swept["removed_parts"] == 6
            and swept["interrupted_after_inputs"]
            == (0 if name == "purge" else min(500, events // 10))
            and all(
                sum(b["rows"] for b in swept["batches"][key]) == swept["removed"][key]
                for key in ("inputs", "notes", "written")
            )
            and swept["remaining_inputs"] == fixture["rows"]["decision_inputs"] - events // 10
            and swept["application_readable"] == 0
            and swept["remaining_copies"] == fixture["expired_copies"] == 2
            and swept["verified_events"]
            == events + sum(swept["removed"][k] for k in ("inputs", "notes")) + 3
        ):
            raise ValueError("wrong retention result")
    queue = results["queue"]
    labels = {
        f"{org}/{role}/{agent}"
        for org in ("hot", "small", "empty")
        for role in ("viewer", "reviewer")
        for agent in ("all", "many", "missing")
    }
    if not (
        queue["audited_reads"] > 0
        and queue["verified_events"] == events + queue["audited_reads"]
        and set(queue["cells"]) == labels
        and queue["audited_reads"]
        == sum(
            c["returned"] * c["samples"]
            for name, c in queue["cells"].items()
            if "/reviewer/" in name
        )
    ):
        raise ValueError("incomplete queue")
    benchmark = results["benchmark"]
    if not (
        benchmark["offered"]
        == benchmark["admitted"]
        == benchmark["replies"]
        == benchmark["created"] + benchmark["cells"]["replay"]["samples"]
        and benchmark["verified_events"]
        == events + 2 + 2 * (benchmark["created"] + benchmark["warmup"])
        and benchmark["refused"] == 0
        and set(benchmark["cells"]) == {"unkeyed", "keyed", "replay", "linked", "heavy", "warm"}
    ):
        raise ValueError("incomplete benchmark")
    for job, expected_samples in (
        (queue, 1 if events == 200 else 5),
        (benchmark, 2 if events == 200 else 20),
    ):
        for name, cell in job["cells"].items():
            if not (
                cell["samples"] == (benchmark["warmup"] if name == "warm" else expected_samples)
                and all(cell[k] == v for k, v in latencies(cell["values_ms"]).items())
                and 0 < cell["p50_ms"] <= cell["p95_ms"] <= cell["p99_ms"] <= cell["max_ms"]
            ):
                raise ValueError("missing latency samples")


def validate_report(report: JSON) -> None:
    """Refuse missing jobs, corrupt cuts and missing OS samples. No performance pass/fail."""
    try:
        recipe = Recipe(**report["recipe"])
        fixture, results = report["fixture"], report["measurements"]
        if not (
            report["format"] == FORMAT
            and report["scope"] == "development"
            and report["qualifying"] is False
            and report["recipe_version"] == "e7-development/1"
            and report["backend"] in BACKENDS
            and set(results) == set(recipe.jobs)
            and fixture["events"] == recipe.events == sum(fixture["by_event"].values())
            and fixture["sha256"] == report["rebuild_sha256"]
            and fixture["sha256"]
            == digest(encoded({k: v for k, v in fixture.items() if k != "sha256"}))
            and results["seed"]["storage"]["database_bytes"] > 0
            and all(
                results[name]["verified_events"] == recipe.events for name in ("seed", "rebuild")
            )
            and results["verify"]["ok"] is True
            and results["verify"]["order_findings"] == 0
            and fixture["leaves"] == recipe.events + 2
            and results["verify"]["verified_events"] == recipe.events
            and results["purge"]["verified_events"] >= recipe.events
            and len(encoded(report)) + 1 <= MAX_BYTES
        ):
            raise ValueError("incomplete report")
        if recipe.profile == "engine":
            _engine_results(fixture, results, report["failed"])
            if "typescript" in report:
                node = results["export"]["typescript"]
                if not (
                    node["verified_leaves"] == fixture["leaves"]
                    and node["elapsed_ms"] > 0
                    and node["peak_rss_bytes"] > 0
                ):
                    raise ValueError("missing second verifier")
        elif (
            report["failed"]
            or results["purge"]["removed"] != {"orphan_archives": 1}
            or results["purge"]["verified_events"] != recipe.events
        ):
            raise ValueError("wrong registry cleanup")
        for name, job in results.items():
            if not (job["peak_rss_bytes"] > 0 and job["wall_ms"] >= job["elapsed_ms"] > 0):
                raise ValueError("missing measurement")
            if name not in ("seed", "rebuild") and (
                job["starting_head"] != fixture["head"] or job["starting_events"] != recipe.events
            ):
                raise ValueError("wrong starting cut")
    except (KeyError, TypeError) as error:
        raise ValueError("missing field") from error


def build_typescript(folder: Path) -> JSON:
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
        "PATH": str(Path(node).parent) + os.pathsep + os.defpath,
        "npm_config_cache": str(Path.home() / ".npm"),
        "npm_config_update_notifier": "false",
    }

    def command(*args: str) -> str:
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


def run(recipe: Recipe, backend: str, *, typescript: bool = False) -> JSON:
    if backend not in BACKENDS or any(k.startswith(SETTINGS) for k in os.environ):
        raise ValueError("inherited settings or invalid backend")
    report: JSON = {
        "format": FORMAT,
        "scope": "development",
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
        "recipe_version": "e7-development/1",
        "qualifying": False,
        **sources(),
        "measurements": {},
    }
    if backend == "postgres":
        report["image"] = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())["image"]
    with (
        tempfile.TemporaryDirectory(prefix="mendari-e7-") as folder,
        _databases(Path(folder), backend) as create,
    ):
        root = Path(folder)
        if typescript:
            report["typescript"] = build_typescript(root / "typescript")
        for job in recipe.jobs:
            load = os.getloadavg()[0]
            start = time.perf_counter_ns()
            target = create(job)
            prepare = elapsed(start)
            try:
                stats = _child(recipe, job, target, root / job, report.get("fixture", {}))
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(job) from exc
            if job == "seed":
                report["fixture"] = stats.pop("fixture")
            elif job == "rebuild":
                second = stats.pop("fixture")
                if second != report["fixture"]:
                    raise RuntimeError("non-reproducible fixture")
                report["rebuild_sha256"] = second["sha256"]
            report["measurements"][job] = {
                **stats,
                "prepare_database_ms": prepare,
                "load_1m": [load, os.getloadavg()[0]],
            }
    failed = [job for job, data in report["measurements"].items() if data.get("ok") is False]
    report["failed"] = failed
    if any(report[key] != value for key, value in sources().items()):
        raise RuntimeError("sources changed")
    validate_report(report)
    return report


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
