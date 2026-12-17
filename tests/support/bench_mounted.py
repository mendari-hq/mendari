# SPDX-License-Identifier: Apache-2.0
"""E7 mounted fixture. One owned database per build, one guarded worker at a time.

Use prepare(...), then trial.copy() for each independent request or soak worker.
Only the private copy and its own queue witness leave the runner.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Never

from tests.support import bench_data as bench
from tests.support import data_inventory
from tests.support.bench_data import JSON, PROFILES, ROOT, digest, elapsed, encoded
from tests.support.bench_scale_limits import MIB, Guard, Limits, Stopped
from tests.support.child_env import measured

if TYPE_CHECKING:
    from tests.support.bench_data_fixture import Scenario
    from tests.support.layout_hook import Hook

FORMAT = "mendari-bench-mounted/1"
RECIPE_VERSION = "e7-mounted/1"
BUILDS = {
    "seed": PROFILES,
    "rebuild": PROFILES,
    "reverse": PROFILES[::-1],
    "reverse_rebuild": PROFILES[::-1],
}
WORKER = "from tests.support.bench_mounted import _worker; _worker()"


@dataclass(frozen=True)
class Recipe:
    events: int
    engine_seed: int = 41
    registry_seed: int = 4101

    def __post_init__(self) -> None:
        for profile in PROFILES:
            self.store(profile)
        if self.engine_seed == self.registry_seed:
            raise ValueError("each store needs an independent seed")

    def store(self, profile: str) -> bench.Recipe:
        kind = bench.ScaleRecipe if self.events in bench.ScaleRecipe.sizes else bench.Recipe
        seed = self.engine_seed if profile == "engine" else self.registry_seed
        return kind(profile, self.events, seed)


def sources() -> JSON:
    """Content identities, independent of checkout location, mtimes and generated results."""
    paths = [
        ROOT / "scripts/bench_mounted.py",
        *sorted((ROOT / "tests/support").glob("bench_mounted*.py")),
        ROOT / "tests/__init__.py",
        ROOT / "tests/support/__init__.py",
        ROOT / "tests/support/child_env.py",
        ROOT / "tests/support/data_inventory.py",
        ROOT / "tests/baselines/postgres.json",
        ROOT / "src/mendari/core/layouts.json",
        ROOT / "pyproject.toml",
        *(ROOT / f"tests/pins/mendari-{p}-{m}.json" for p, m in data_inventory.MARKS.items()),
    ]
    if any(path.is_symlink() or not path.is_file() for path in paths):
        raise ValueError("missing mounted input")
    mounted = {path.relative_to(ROOT).as_posix(): digest(path.read_bytes()) for path in paths}
    return {**bench.sources(), "mounted_sha256": digest(encoded(mounted))}


def _unchanged(expected: JSON) -> None:
    if sources() != expected:
        raise Stopped("sources-changed")


def _checkout() -> tuple[str, bool]:
    """Local revision and dirtiness only. The input digests identify the bytes actually used."""
    status = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "status",
            "--porcelain=v2",
            "-z",
            "--branch",
            "--no-ahead-behind",
            "--untracked-files=normal",
            "--ignore-submodules=all",
        ],
        cwd=ROOT,
        env={"PATH": os.environ.get("PATH", os.defpath), "GIT_NO_LAZY_FETCH": "1"},
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout.split(b"\0")
    prefix = b"# branch.oid "
    commit = next(
        (s.removeprefix(prefix).decode("ascii") for s in status if s.startswith(prefix)), ""
    )
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("missing source revision")
    return commit, any(s and not s.startswith(b"# ") for s in status)


def _worker() -> None:
    """Only a pipe from the parent. Give stdout exclusively to the bounded result."""
    sys.addaudithook(bench.local_only)
    pipe = os.dup(sys.stdout.fileno())
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())
    request = json.load(sys.stdin)
    _unchanged(request["sources"])
    import mendari
    from tests.support.bench_mounted_fixture import _exercise

    if Path(mendari.__file__).resolve() != ROOT / "src/mendari/__init__.py":
        raise Stopped("wrong checkout")
    # Only layout tests supply this field. A benchmark imports no hook and has no observer.
    observation: AbstractContextManager[JSON | None] = nullcontext()
    if "layout" in request:
        from tests.support.layout_hook import mounted_child

        observation = mounted_child(request["layout"])
    with observation as layout:
        result = _exercise(
            Recipe(**request["recipe"]),
            request["order"],
            request["target"],
            Path(request["folder"]),
            request["fixture"],
        )
    if layout is not None:
        result["layout"] = layout
    _unchanged(request["sources"])
    result["source_sha256"] = digest(encoded(request["sources"]))
    result["peak_rss_bytes"] = bench.peak_bytes()
    record = encoded(result)
    if len(record) > bench.MAX_BYTES:
        raise ValueError("oversized measurement")
    with os.fdopen(pipe, "wb") as output:
        output.write(record)


@dataclass(frozen=True, repr=False)
class Copy:
    """Borrowed until the end of trial.copy(). Close all clients before leaving it."""

    target: str
    folder: Path
    fixture: JSON
    engine: Scenario
    registry: Scenario
    checks: JSON
    guard: Guard

    @property
    def queue(self) -> Path:
        return self.folder / "queue.jsonl"

    def settings(self) -> dict[str, str]:
        """For a disposable worker only. Both introductions are already committed."""
        from tests.support.bench_mounted_fixture import settings_for

        return settings_for(self.engine, self.registry)


def _clean(backend: str) -> None:
    if backend not in bench.BACKENDS or any(k.startswith(bench.SETTINGS) for k in os.environ):
        raise ValueError("inherited settings or invalid backend")


@dataclass
class Prepared:
    recipe: Recipe
    backend: str
    limits: Limits
    layout: Hook | None = field(default=None, repr=False)
    _stage: str = field(default="preflight", init=False)
    _report: JSON = field(default_factory=dict, init=False, repr=False)
    _guard: Guard = field(init=False, repr=False)
    _targets: bench._Targets = field(init=False, repr=False)
    _active: bool = field(default=False, init=False)
    _busy: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        _clean(self.backend)
        self._report = {
            "format": FORMAT,
            "recipe_version": RECIPE_VERSION,
            "scope": "engineering" if self.recipe.store("engine").engineering else "development",
            "qualifying": False,
            "backend": self.backend,
            "recipe": asdict(self.recipe),
            "limits": asdict(self.limits),
            "measurements": {},
            "failed": [],
        }

    @contextmanager
    def _open(self) -> Iterator[Prepared]:
        _clean(self.backend)
        commit, dirty = _checkout()
        report = self._report
        report["sources"] = sources()
        report["taken_utc"] = datetime.now(UTC).isoformat(timespec="seconds")
        report["machine"] = {
            "commit": commit,
            "dirty": dirty,
            "system": platform.system(),
            "release": platform.release(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "workers": 1,
            "cache": "OS cache uncontrolled",
            "rss": "fresh worker only",
        }
        if self.backend == "postgres":
            report["image"] = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())[
                "image"
            ]
        with tempfile.TemporaryDirectory(prefix="mendari-e7-mounted-") as temp:
            root = Path(temp)
            self._guard = Guard(root, self.limits)
            self._guard.preflight()
            self._stage = "provision"
            with bench._databases(root, self.backend, self._guard) as targets:
                self._targets = targets
                for stage in BUILDS:
                    with self._job(stage) as (_, _, stats):
                        self._guard.check()
                    report["measurements"][stage] = stats
                self._active = True
                try:
                    yield self
                    self._stage = "cleanup"
                finally:
                    self._active = False
            report["observed"] = self._guard.observations()
        self._stage = "validation"
        _unchanged(report["sources"])
        if _checkout()[0] != commit:
            raise Stopped("sources-changed")

    @contextmanager
    def _job(self, stage: str) -> Iterator[tuple[str, Path, JSON]]:
        self._stage = stage
        guard, report = self._guard, self._report
        _clean(self.backend)
        _unchanged(report["sources"])
        # Every repeat uses template0 / a fresh file. Only verify may copy the seed.
        name = stage if stage in ("seed", "verify") else "rebuild"
        folder = guard.root / name
        reserve = 0
        if self.backend == "postgres" and name != "seed":
            reserve = report["measurements"]["seed"]["storage"]["database_bytes"]
        guard.check(reserving=reserve)
        start = time.perf_counter_ns()
        target = self._targets(name)
        try:
            folder.mkdir()
            if name == "verify":
                witness = guard.root / "seed/queue.jsonl"
                guard.check(reserving=witness.stat().st_size)
                shutil.copyfile(witness, folder / "queue.jsonl")
            prepare_ms = elapsed(start)
            guard.check()
            request: JSON = {
                "recipe": asdict(self.recipe),
                "sources": report["sources"],
                "order": BUILDS.get(stage, PROFILES),
                "target": target,
                "folder": str(folder),
                "fixture": report["fixture"] if name == "verify" else None,
            }
            if self.layout is not None:
                request["layout"] = self.layout.child_request()
            env = measured(
                {
                    "HOME": str(folder),
                    "TMPDIR": str(folder),
                    "TZ": "UTC",
                    "PYTHONHASHSEED": "0",
                    "PYTHONUTF8": "1",
                    "PYTHONPATH": str(ROOT / "src"),
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
            )
            load = os.getloadavg()[0]
            start = time.perf_counter_ns()
            output = guard.run(
                [sys.executable, "-c", WORKER], cwd=ROOT, env=env, request=encoded(request)
            )
            wall = elapsed(start)
            guard.check()
            if wall > self.limits.worker_seconds * 1000:
                raise Stopped("worker-timeout")
            if len(output) > bench.MAX_BYTES:
                raise Stopped("oversized-measurement")
            stats = json.loads(output)
            if self.layout is not None:
                self.layout.accept_child(request["layout"], stats.pop("layout"))
            guard.check_rss(stats["peak_rss_bytes"])
            stats.update(
                wall_ms=wall, prepare_database_ms=prepare_ms, load_1m=[load, os.getloadavg()[0]]
            )
            found = stats.pop("fixture")
            if stage == "seed":
                _check_fixture(self.recipe, found)
                report["fixture"] = found
            elif encoded(found) != encoded(report["fixture"]):
                raise Stopped("non-reproducible-fixture")
            _unchanged(report["sources"])
            _check_job(self.recipe, stage, report, stats)
            yield target, folder, stats
        finally:
            if name != "seed":
                self._targets.release(name)
                if folder.exists():
                    shutil.rmtree(folder)

    @contextmanager
    def copy(self) -> Iterator[Copy]:
        """Verify a fresh copy against both rebuilt cuts before handing it to one worker."""
        if not self._active or not self._busy.acquire(blocking=False):
            raise RuntimeError("no disposable copy available")
        try:
            with self._job("verify") as (target, folder, checks):
                from tests.support.bench_data_fixture import Scenario

                fixture = copy.deepcopy(self._report["fixture"])
                engine, registry = (
                    Scenario(self.recipe.store(p), datetime.fromisoformat(fixture[p]["cut_utc"]))
                    for p in PROFILES
                )
                yield Copy(target, folder, fixture, engine, registry, checks, self._guard)
                self._guard.check()
        finally:
            self._busy.release()


def prepare(
    recipe: Recipe, backend: str, *, limits: Limits, layout: Hook | None = None
) -> AbstractContextManager[Prepared]:
    return Prepared(recipe, backend, limits, layout)._open()


def _fingerprinted(data: JSON) -> bool:
    actual = data["sha256"]
    return isinstance(actual, str) and actual == digest(
        encoded({k: v for k, v in data.items() if k != "sha256"})
    )


def _check_fixture(recipe: Recipe, fixture: JSON) -> None:
    from mendari.core import checkpoint
    from mendari.hub import checkpoint as registry_checkpoint
    from tests.support.bench_data_fixture import Scenario
    from tests.support.bench_mounted_fixture import LAYOUTS, signers

    catalog = data_inventory.expected(PROFILES)
    shared = fixture["shared"]
    if not (
        _fingerprinted(fixture)
        and _fingerprinted(shared)
        and type(fixture["tables"]) is int
        and type(fixture["columns"]) is int
        and fixture["tables"] == len(catalog)
        and fixture["columns"] == sum(map(len, catalog.values()))
        and fixture["catalog_sha256"] == digest(encoded(catalog))
        and shared["rows"] == {"rate_limits": 1}
        and type(shared["rows"]["rate_limits"]) is int
        and re.fullmatch("[0-9a-f]{64}", shared["rows_sha256"])
    ):
        raise ValueError("incomplete mounted image")
    for p in PROFILES:
        store, layout = fixture[p], LAYOUTS[p]
        scenario = Scenario(recipe.store(p))
        statement = store["checkpoint"]
        if p == "engine":
            valid = (
                checkpoint.problem(statement, scenario.signer("checkpoint").public_key()) is None
            )
            valid &= (
                type(store["checkpoint_events"]) is int
                and 0 < store["checkpoint_events"] < recipe.events
            )
        else:
            public = scenario.signer("registry").public_key()
            valid = registry_checkpoint.problem(statement, public) is None
            valid &= statement["head"] == store["head"]
        if not (
            valid
            and _fingerprinted(store)
            and store["signers"] == signers(scenario)
            and all(type(store[k]) is int for k in ("seed", "mark", "events", "leaves"))
            and store["seed"] == scenario.recipe.seed
            and store["mark"] == data_inventory.MARKS[p]
            and re.fullmatch("[0-9a-f]{64}", store["head"])
            and re.fullmatch("[0-9a-f]{64}", store["rows_sha256"])
            and set(store["rows"]) == set(data_inventory.expected((p,))) - shared["rows"].keys()
            and all(type(n) is int and n >= 0 for n in store["rows"].values())
            and all(type(n) is int and n > 0 for n in store["by_event"].values())
            and store["rows"][layout.events] == store["events"] == recipe.events
            and store["rows"][layout.leaves] == store["leaves"] == recipe.events + 2
            and sum(store["by_event"].values()) == recipe.events
        ):
            raise ValueError("invalid store manifest")
    if len({key for p in PROFILES for key in fixture[p]["signers"].values()}) != 6:
        raise ValueError("reused signer")


def _check_job(recipe: Recipe, stage: str, report: JSON, job: JSON) -> None:
    fixture = report["fixture"]
    if not (
        job["order"] == list(BUILDS.get(stage, PROFILES))
        and job["backend"] == report["backend"]
        and job["source_sha256"] == digest(encoded(report["sources"]))
        and job["fixture_sha256"] == fixture["sha256"]
        and job["shared_sha256"] == fixture["shared"]["sha256"]
        and type(job["storage"]["database_bytes"]) is int
        and job["storage"]["database_bytes"] > 0
    ):
        raise ValueError("wrong mounted cut")
    for p in PROFILES:
        checked, store = job[p], fixture[p]
        # Keep the single-store timing, population and note checks. Both verifications
        # are done after the last writer exits, even on a fresh build.
        bench._check_job(
            recipe.store(p),
            "verify" if stage == "verify" else "seed",
            store,
            {**job, **checked},
            False,
        )
        if not (
            checked["ok"] is True
            and checked["starting_events"] == store["events"]
            and checked["starting_head"] == store["head"]
            and type(checked["signed_leaves"]) is int
            and checked["signed_leaves"] == store["leaves"]
            and checked["sha256"] == store["sha256"]
            and bench._positive(checked["verify_ms"])
            and bench._positive(checked["validation_ms"])
            and checked["verify_ms"] <= checked["validation_ms"] <= job["elapsed_ms"]
        ):
            raise ValueError("unverified starting cut")


def validate_report(report: JSON) -> None:
    """Reject incomplete or stale evidence. Success is never a qualification decision."""
    try:
        recipe = Recipe(**report["recipe"])
        limits = Limits(**report["limits"])
        usage = report["observed"]
        jobs = report["measurements"]
        scope = "engineering" if recipe.store("engine").engineering else "development"
        if not (
            report["format"] == FORMAT
            and report["recipe_version"] == RECIPE_VERSION
            and report["recipe"] == asdict(recipe)
            and report["scope"] == scope
            and report["qualifying"] is False
            and report["failed"] == []
            and report["backend"] in bench.BACKENDS
            and re.fullmatch("[0-9a-f]{40}", report["machine"]["commit"])
            and type(report["machine"]["dirty"]) is bool
            and type(report["machine"]["workers"]) is int
            and report["machine"]["workers"] == 1
            and set(jobs) == {*BUILDS, "verify"}
            and all(type(n) is int for n in usage.values())
            and 0 < usage["peak_scratch_bytes"] <= limits.scratch_mib * MIB
            and usage["minimum_free_bytes"] >= limits.reserve_mib * MIB
            and 0 <= usage["sampled_group_rss_bytes"] <= limits.rss_mib * MIB
            and len(encoded(report)) + 1 <= bench.MAX_BYTES
        ):
            raise ValueError("incomplete mounted report")
        if report["backend"] == "postgres":
            pin = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())
            if report["image"] != pin["image"]:
                raise ValueError("wrong database image")
        elif "image" in report:
            raise ValueError("unexpected database image")
        _check_fixture(recipe, report["fixture"])
        for stage, job in jobs.items():
            _check_job(recipe, stage, report, job)
            if (
                job["peak_rss_bytes"] > limits.rss_mib * MIB
                or job["wall_ms"] > limits.worker_seconds * 1000
            ):
                raise ValueError("worker exceeded limits")
        if report["sources"] != sources():
            raise ValueError("stale mounted report")
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("missing mounted evidence") from error


def run(recipe: Recipe, backend: str, *, limits: Limits, layout: Hook | None = None) -> JSON:
    trial = Prepared(recipe, backend, limits, layout)
    report = trial._report
    try:
        with trial._open(), trial.copy() as instance:
            report["measurements"]["verify"] = instance.checks
        validate_report(report)
        return report
    except (Exception, KeyboardInterrupt) as error:
        reason = "stage-failed"
        if isinstance(error, Stopped) and str(error) in {
            "disk-reserve",
            "scratch-limit",
            "rss-limit",
            "worker-timeout",
            "worker-failed",
            "oversized-measurement",
            "sources-changed",
            "non-reproducible-fixture",
        }:
            reason = str(error)
        elif isinstance(error, KeyboardInterrupt):
            reason = "interrupted"
        elif isinstance(error, (KeyError, TypeError, ValueError)):
            reason = "incomplete-evidence"
        # No partial image, unvalidated worker values, exceptions, paths or targets.
        return {
            **{k: v for k, v in report.items() if k not in ("fixture", "measurements")},
            "failed": [trial._stage],
            "reason": reason,
            "completed": list(report["measurements"]),
        }


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        super().error("invalid mounted arguments (see --help)")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Arguments(
        description="Disposable E7 synthetic pair only. No existing target or qualification.",
        allow_abbrev=False,
    )
    parser.add_argument("--backend", choices=bench.BACKENDS, required=True)
    parser.add_argument(
        "--events",
        type=int,
        choices=(*bench.SIZES, *bench.ScaleRecipe.sizes),
        required=True,
        help="committed rows in EACH chain",
    )
    parser.add_argument("--engine-seed", type=int, default=41)
    parser.add_argument("--registry-seed", type=int, default=4101)
    parser.add_argument("--rss-mib", type=int, required=True)
    parser.add_argument("--scratch-mib", type=int, required=True)
    parser.add_argument("--reserve-mib", type=int, required=True)
    parser.add_argument("--worker-seconds", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        _clean(args.backend)
        recipe = Recipe(args.events, args.engine_seed, args.registry_seed)
        limits = Limits(args.rss_mib, args.scratch_mib, args.reserve_mib, args.worker_seconds)
    except ValueError:
        parser.exit(2, "Refusing inherited settings, invalid seeds or limits. Use a clean shell.\n")
    report = run(recipe, args.backend, limits=limits)
    print(encoded(report).decode())
    return int(bool(report["failed"]))
