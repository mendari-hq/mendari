# SPDX-License-Identifier: Apache-2.0
"""Run one fixed, unpaced, in-process E7 control on a fresh private SQLite copy."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Never

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support import bench_data as bench
from tests.support import bench_mounted as mounted
from tests.support.bench_scale_limits import Guard, Limits, Stopped
from tests.support.child_env import measured
from tests.support.mixed_control import check

RECIPE = mounted.Recipe(200)
WORKER = "from scripts.bench_mixed import _worker; _worker()"


def _no_network(event: str, args: tuple[Any, ...]) -> None:
    if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
        raise PermissionError("the mixed control is entirely in process")


def _code() -> str:
    paths = [
        Path(__file__).resolve(),
        *sorted((bench.ROOT / "tests/support").glob("e7_*.py")),
        bench.ROOT / "tests/support/mixed_control.py",
    ]
    return bench.digest(
        bench.encoded(
            [
                mounted.sources(),
                {p.relative_to(bench.ROOT).as_posix(): bench.digest(p.read_bytes()) for p in paths},
            ]
        )
    )


def _digest(path: Path) -> str:
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError("expected a private file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _observe(request: bench.JSON) -> bench.JSON:
    from tests.support.bench_data_fixture import Scenario
    from tests.support.e7_mixed import control_offers, mixed

    root = Path(os.environ["TMPDIR"])
    folder = root / "verify"
    path = root / "verify.db"
    if (
        not root.is_absolute()
        or not root.name.startswith("mendari-e7-mounted-")
        or root.is_symlink()
        or folder.is_symlink()
        or path.samefile(root / "seed.db")
        or _digest(path) != request["database"]
        or _digest(folder / "queue.jsonl") != request["witness"]
        or request["source"] != _code()
    ):
        raise ValueError("changed mounted worker input")
    fixture = request["fixture"]
    mounted._check_fixture(RECIPE, fixture)

    def scenario(profile: str) -> Scenario:
        return Scenario(RECIPE.store(profile), datetime.fromisoformat(fixture[profile]["cut_utc"]))

    copy = mounted.Copy(
        str(path),
        folder,
        fixture,
        scenario("engine"),
        scenario("registry"),
        request["checks"],
        Guard(root, Limits(**request["limits"])),
    )
    offers = tuple(control_offers())
    with mixed(copy, offers, clock_ns=time.monotonic_ns) as trial:
        result = check(trial, offers)
    copy.guard.check()
    result.update(
        peak_rss_bytes=bench.peak_bytes(),
        source=request["source"],
        fixture_sha256=fixture["sha256"],
    )
    return result


def _worker() -> None:
    sys.addaudithook(_no_network)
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


def run(limits: Limits) -> bench.JSON:
    mounted._clean("sqlite")
    commit, dirty = mounted._checkout()
    if dirty:
        raise ValueError("a clean revision is required")
    source = _code()
    with mounted.prepare(RECIPE, "sqlite", limits=limits) as trial, trial.copy() as copy:
        guard = copy.guard
        request = bench.encoded(
            {
                "fixture": copy.fixture,
                "checks": copy.checks,
                "database": _digest(Path(copy.target)),
                "witness": _digest(copy.queue),
                "source": source,
                "limits": asdict(limits),
            }
        )
        env = measured(
            {
                "TMPDIR": str(guard.root),
                "HOME": str(guard.root),
                "TZ": "UTC",
                "PYTHONHASHSEED": "0",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": str(bench.ROOT / "src"),
            }
        )
        started = time.monotonic_ns()
        output = guard.run([sys.executable, "-c", WORKER], cwd=bench.ROOT, env=env, request=request)
        wall = time.monotonic_ns() - started
        if wall > limits.worker_seconds * 10**9 or len(output) > bench.MAX_BYTES:
            raise Stopped("worker-limit")
        report: bench.JSON = json.loads(output)
        if "failed" in report:
            raise Stopped("request-worker")
        if (
            report["source"] != source
            or report["fixture_sha256"] != copy.fixture["sha256"]
            or report["observed_soak"] is not False
            or report["qualifying"] is not False
        ):
            raise ValueError("unexpected evidence")
        guard.check_rss(report["peak_rss_bytes"])
        guard.check()
        report.update(
            revision=commit, limits=asdict(limits), observed=guard.observations(), wall_ns=wall
        )
    if source != _code() or mounted._checkout() != (commit, False):
        raise Stopped("sources-changed")
    return report


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise SystemExit("mixed trial refused")


def main() -> None:
    parser = _Arguments(description=__doc__, allow_abbrev=False)
    for field in ("rss-mib", "scratch-mib", "reserve-mib", "worker-seconds"):
        parser.add_argument("--" + field, required=True, type=int)
    args = parser.parse_args()
    try:
        report = run(Limits(**vars(args)))
    except (ValueError, TypeError, KeyError, OSError, RuntimeError):
        raise SystemExit("mixed trial incomplete") from None
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
