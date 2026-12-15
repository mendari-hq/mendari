# SPDX-License-Identifier: Apache-2.0
"""Pace the E7 soak plan for minutes against the mixed control, on private SQLite copies.

Development only: 5 or 10 minutes, in process, on synthetic data. It measures the mix unpaced on
one copy, then offers it open-loop on another, and prints one JSON report that never qualifies.
The 6-hour and 24-hour profiles are not offered: they need a qualified host, and faults, a
rotation and a verification under load that nothing here injects.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Never

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import bench_mixed
from tests.support import bench_data as bench
from tests.support import bench_mounted as mounted
from tests.support.bench_scale_limits import Guard, Limits, Stopped
from tests.support.child_env import measured

WORKER = "from scripts.bench_soak import _worker; _worker()"
MINUTES = (5, 10)
SEEDS = (41, 4101)
SETUP_SECONDS = 60  # what a worker must have beyond the paced minutes
MAX_BYTES = 256 * 1024  # ten minutes of aggregates, no record of any request


def _code() -> str:
    """The mixed control's sources, every `e7_*` helper among them, and this file."""
    own = bench.digest(Path(__file__).resolve().read_bytes())
    return bench.digest(bench.encoded([bench_mixed._code(), own]))


def _borrow(request: bench.JSON) -> mounted.Copy:
    """The parent's private copy, refused unless it is byte for byte the one it verified."""
    from tests.support.bench_data_fixture import Scenario

    root = Path(os.environ["TMPDIR"])
    folder, path = root / "verify", root / "verify.db"
    if (
        not root.is_absolute()
        or not root.name.startswith("mendari-e7-mounted-")
        or root.is_symlink()
        or folder.is_symlink()
        or path.samefile(root / "seed.db")
        or bench_mixed._digest(path) != request["database"]
        or bench_mixed._digest(folder / "queue.jsonl") != request["witness"]
        or request["source"] != _code()
    ):
        raise ValueError("changed mounted worker input")
    fixture = request["fixture"]
    mounted._check_fixture(bench_mixed.RECIPE, fixture)
    engine, registry = (
        Scenario(bench_mixed.RECIPE.store(p), datetime.fromisoformat(fixture[p]["cut_utc"]))
        for p in bench.PROFILES
    )
    guard = Guard(root, Limits(**request["limits"]))
    return mounted.Copy(str(path), folder, fixture, engine, registry, request["checks"], guard)


def _observe(request: bench.JSON) -> bench.JSON:
    from tests.support import e7_soak_driver as driver

    copy = _borrow(request)
    result: bench.JSON
    if request["stage"] == "capacity":
        rate, control = driver.measure(copy, driver.Monotonic())
        result = {"capacity": [rate.numerator, rate.denominator], "control": control}
    else:
        result = driver.development(
            copy,
            Fraction(*request["capacity"]),
            request["minutes"],
            seed=request["seed"],
            jobs=request["jobs"],
        )
    copy.guard.check()
    return {**result, "peak_rss_bytes": bench.peak_bytes(), "source": request["source"]}


def _worker() -> None:
    sys.addaudithook(bench_mixed._no_network)
    # Only the final aggregate may escape. Server logs and exception text remain local.
    pipe = os.dup(sys.stdout.fileno())
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())
    try:
        raw = sys.stdin.buffer.read(bench.MAX_BYTES + 1)
        if len(raw) > bench.MAX_BYTES:
            raise ValueError("oversized input")
        result = _observe(json.loads(raw))
    except Exception as error:
        result = {"failed": type(error).__name__}
    with os.fdopen(pipe, "wb") as output:
        output.write(bench.encoded(result))


def _stage(trial: mounted.Prepared, source: str, request: bench.JSON) -> bench.JSON:
    """One fresh verified copy and one fresh interpreter, bounded by the trial's limits."""
    with trial.copy() as copy:
        guard = copy.guard
        root = str(guard.root)
        environment = {
            "TMPDIR": root,
            "HOME": root,
            "TZ": "UTC",
            "PYTHONHASHSEED": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(bench.ROOT / "src"),
        }
        given = {
            **request,
            "fixture": copy.fixture,
            "checks": copy.checks,
            "database": bench_mixed._digest(Path(copy.target)),
            "witness": bench_mixed._digest(copy.queue),
            "source": source,
            "limits": asdict(guard.limits),
        }
        output = guard.run(
            [sys.executable, "-c", WORKER],
            cwd=bench.ROOT,
            env=measured(environment),
            request=bench.encoded(given),
        )
        if len(output) > MAX_BYTES:
            raise Stopped("worker-limit")
        result: bench.JSON = json.loads(output)
        if "failed" in result:
            raise Stopped("request-worker")
        if result.pop("source") != source:
            raise ValueError("unexpected evidence")
        guard.check_rss(result["peak_rss_bytes"])
        guard.check()
        return result


def run(limits: Limits, minutes: int, seed: int, jobs: bool) -> bench.JSON:
    if minutes not in MINUTES or seed not in SEEDS:
        raise ValueError("invalid development run")
    if limits.worker_seconds < 60 * minutes + SETUP_SECONDS:
        raise ValueError("a worker needs the paced minutes and its setup")
    mounted._clean("sqlite")
    commit, dirty = mounted._checkout()
    if dirty:
        raise ValueError("a clean revision is required")
    source = _code()
    started = time.monotonic_ns()
    with mounted.prepare(bench_mixed.RECIPE, "sqlite", limits=limits) as trial:
        first = _stage(trial, source, {"stage": "capacity"})
        request = {"capacity": first["capacity"], "minutes": minutes, "seed": seed, "jobs": jobs}
        report = _stage(trial, source, {"stage": "paced", **request})
        observed = trial._guard.observations()
    if report["qualifying"] is not False or report["observed_soak"] is not False:
        raise ValueError("unexpected evidence")
    if source != _code() or mounted._checkout() != (commit, False):
        raise Stopped("sources-changed")
    return {
        **report,
        "control": first["control"],
        "revision": commit,
        "source": source,
        "limits": asdict(limits),
        "observed": observed,
        "wall_ns": time.monotonic_ns() - started,
    }


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise SystemExit("soak trial refused")


def main() -> None:
    parser = _Arguments(description=__doc__, allow_abbrev=False)
    parser.add_argument("--minutes", required=True, type=int, choices=MINUTES)
    parser.add_argument("--seed", type=int, choices=SEEDS, default=SEEDS[0])
    parser.add_argument("--jobs", choices=("on", "off"), default="on")
    for field in ("rss-mib", "scratch-mib", "reserve-mib", "worker-seconds"):
        parser.add_argument("--" + field, required=True, type=int)
    args = vars(parser.parse_args())
    minutes, seed, jobs = args.pop("minutes"), args.pop("seed"), args.pop("jobs") == "on"
    try:
        report = run(Limits(**args), minutes, seed, jobs)
    except (ValueError, TypeError, KeyError, OSError, RuntimeError):
        raise SystemExit("soak trial incomplete") from None
    print(json.dumps(report, sort_keys=True))
    raise SystemExit(not report["checks_ok"])


if __name__ == "__main__":
    main()
