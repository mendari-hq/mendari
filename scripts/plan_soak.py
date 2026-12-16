# SPDX-License-Identifier: Apache-2.0
"""Plan a serial E7 trial before reserving a runner. Never starts a service or a benchmark.

With no arguments, print the time floor for the two sizes and one comparison.
With --control, read one measured control as JSON on stdin and estimate its storage needs.
See notes/plans/e7-trials/soak.md for the measurements and the limits of this estimate.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support.bench_data import PATHS, grid
from tests.support.e7_soak_plan import NS, PROBES, Plan

SIZES = (1_000_000, 10_000_000)
OPERATIONS = ("keyed", "unkeyed", "replay", "linked", "metered", "heavy")
FIXED = ("seed", "clone", "indexes", "wal", "spool", "rollback", "next_maintenance")
CONTROL = {"events", "path", "hours", "jobs", "seed", "requests", "elapsed_ns"}
STORAGE = {"fixed_bytes", "free_bytes", "increments"}
GROWTH = ("engine", "registry", "input_reads", "bytes")
MAX_BYTES = 64 * 1024
Document = dict[str, Any]


def calendar() -> Document:
    """The planned paired comparison uses the existing grid for each of six operation types."""
    short = Plan(1, hours=6)
    final = Plan(1, hours=24)
    runs = len(SIZES) * (1 + len(PATHS))
    endurance = runs * short.total_minutes + final.total_minutes
    # One SQLite control at zero delay. Only Postgres crosses all three delays.
    cells = sum(
        len(grid("sqlite", size, PATHS[:1])) + len(grid("postgres", size, PATHS)) for size in SIZES
    ) * len(OPERATIONS)
    comparison = cells * 5 * 2  # five pairs, at least one minute per member
    return {
        "qualifying": False,
        "measured": False,
        "short_runs": runs,
        "warmup_minutes": runs * short.warmup + final.warmup,
        "endurance_minutes": endurance,
        "comparison_cells": cells,
        "comparison_minutes": comparison,
        "minimum_minutes": endurance + comparison,
    }


def _counts(plan: Plan) -> Counter[str]:
    """Budget warmup, every regular and burst offer, probes, scheduled jobs and faults.

    The cycle resets after warmup. Use the scheduler's own exact fractional credit and
    count at most a cycle per minute, even at the largest supported rate.
    """
    counts: Counter[str] = Counter()
    cycle = Counter(name for name, _ in plan.cycle)
    for i in range(plan.total_minutes):
        minute = plan.minute(i)
        full, extra = divmod(minute.workload, len(plan.cycle))
        if full:
            for name, n in cycle.items():
                counts[name] += full * n
        for j in range(extra):
            name, _ = plan.cycle[(minute.first + j) % len(plan.cycle)]
            counts[name] += 1
        if minute.mode == "burst":
            for name, _, hz, _ in PROBES:
                counts[name] += 60 * hz
        counts.update(minute.jobs)
        if minute.fault:
            counts[minute.fault] += 1
    return counts


def _natural(value: Any, *, positive: bool = False) -> int:
    if type(value) is not int or not int(positive) <= value < 2**63:
        raise ValueError
    return value


def _fields(value: Any, names: Sequence[str]) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != set(names):
        raise ValueError
    return {key: _natural(value[key]) for key in names}


def _storage(data: Document, counts: Counter[str]) -> Document:
    fixed = _fields(data["fixed_bytes"], FIXED)
    free = _natural(data["free_bytes"])
    increments = data["increments"]
    if not isinstance(increments, dict) or increments.keys() != counts.keys():
        raise ValueError
    totals: Counter[str] = Counter()
    for name, count in counts.items():
        row = _fields(increments[name], GROWTH)
        if row["input_reads"] > row["engine"] or (
            not row["bytes"] and (row["engine"] or row["registry"])
        ):
            raise ValueError
        for key in GROWTH:
            totals[key] += row[key] * count
    if not (fixed["seed"] and fixed["clone"] and fixed["next_maintenance"] and totals["bytes"]):
        raise ValueError
    # Growth counts physical additions once. input.read events are already part of engine.
    required = (5 * (sum(fixed.values()) + totals["bytes"]) + 3) // 4
    return {
        "storage": "fits_estimate" if free >= required else "shortfall",
        "fixed_bytes": sum(fixed.values()),
        "growth_bytes": totals["bytes"],
        "engine_events": totals["engine"],
        "registry_events": totals["registry"],
        "input_reads": totals["input_reads"],
        "required_bytes": required,
        "shortfall_bytes": max(0, required - free),
    }


def preflight(data: Document) -> Document:
    """Project one control only. Never scale a small cut into a larger one."""
    if not isinstance(data, dict) or set(data) not in (CONTROL, CONTROL | STORAGE):
        raise ValueError
    if (
        _natural(data["events"]) not in SIZES
        or data["path"] not in ("sqlite", *PATHS)
        or (data["hours"] == 24 and data["events"] != SIZES[-1])
    ):
        raise ValueError
    capacity = Fraction(
        _natural(data["requests"], positive=True) * NS, _natural(data["elapsed_ns"], positive=True)
    )
    plan = Plan(capacity, hours=data["hours"], seed=data["seed"], jobs=data["jobs"])
    counts = _counts(plan)
    report: Document = {
        "qualifying": False,
        "measured": False,
        "minutes": plan.total_minutes,
        "counts": dict(counts),
        "storage": "unmeasured",
        "control": {k: data[k] for k in CONTROL},
    }
    if "increments" in data:
        report.update(_storage(data, counts))
    return report


def _unique(pairs: list[tuple[str, Any]]) -> Document:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def main(args: Sequence[str], stream: BinaryIO) -> int:
    if not args:
        print(json.dumps(calendar(), sort_keys=True))
        return 0
    if list(args) == ["--help"]:
        print(__doc__)
        return 0
    try:
        if list(args) != ["--control"]:
            raise ValueError
        raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        result = preflight(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))
    except (ValueError, RecursionError, OSError):
        print("incomplete or invalid soak control", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return {"fits_estimate": 0, "shortfall": 1, "unmeasured": 2}[result["storage"]]


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], sys.stdin.buffer))
