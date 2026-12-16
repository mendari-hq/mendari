# SPDX-License-Identifier: Apache-2.0
"""Read one matched block offline: python -m tests.support.e3_latency_pair SAME.json SKEW.json."""

from __future__ import annotations

import argparse
import json
from fractions import Fraction
from pathlib import Path
from typing import Any

from tests.support.e3_latency import KEYS, A, B
from tests.support.load_diagnostics import FIRST_MISS, P99_MISS

ARMS = ("same-skew", "skewed")


def _sparse_population(d: dict[str, Any]) -> bool:
    """Reconcile B's whole offer plan, including everything between windows."""
    schedule = d["schedule"][B]
    outside = schedule.get("outside", {})
    if set(outside) != {"warm", "gap", "drain"}:
        return False
    counts = [interval.get("sent") for interval in outside.values()]
    if not all(type(n) is int and n >= 0 for n in counts):
        return False
    total = sum(counts)
    if schedule.get("outside_statuses") != ({"200": total} if total else {}):
        return False
    for phase in ("alone", "strangers", "beside", "stopped"):
        cell = d["phases"].get(phase, {}).get(B, {})
        n = cell.get("sent")
        if type(n) is not int or n <= 0 or cell.get("statuses") != {"200": n}:
            return False
        total += n
    return bool(total == schedule["planned"])


def _valid(run: dict[str, Any], d: dict[str, Any]) -> bool:
    """Allow the two isolation misses the experiment is trying to explain, no other failures."""
    limits = d["limits_by_worker"]
    if d["routing"] == "natural":
        workers_ready = len(limits) == (1 if run["shape"] == "install" else 2) and not d["mirrored"]
    else:
        priming = d["priming"]
        workers_ready = (
            priming["successes"] == priming["recorded"] == 4
            and len(limits) == 2
            and limits == priming["limits_by_worker"]
            and all(w["mixed"] and w["held"] == 0 for w in limits)
        )
    isolation = d["isolation"]
    return bool(
        run["verified"]
        and run["unrecorded"] == 0
        and set(d["failures"]) <= {P99_MISS, FIRST_MISS}
        and set(run["failures"]) <= {f"diagnostics: {f}" for f in d["failures"]}
        and isolation["zero_refusals"]
        and _sparse_population(d)
        and isolation["stopped_held"]
        and d["stop_confirmed"]
        and workers_ready
        and all(
            row["planned"] == row["confirmed"] > 0
            and not row["duplicates"]
            and not row["unexpected"]
            for row in (d["schedule"][org] for org in (A, B, "strangers"))
        )
    )


def _conditions(report: dict[str, Any], *, include_mirror: bool = True) -> tuple[Any, ...]:
    run = report["parts"]["orgs"]
    d = run["diagnostics"]
    beside = d["phases"]["beside"]
    return (
        report["commit"],
        report["baseline"],
        run["shape"],
        run["delay_ms"],
        run["target"],
        run["capacity"],
        run["connections"]["budget"],
        d["limits_by_worker"],
        d["mirrored"] if include_mirror else None,
        d["observed"],
        d.get("wire", False),
        d.get("lightweight", False),
        d.get("check_idle_socket", False),
        [(beside[o]["offered_per_s"], beside[o]["seconds"]) for o in (A, B)],
        [sorted(d["schedule"][o]["clients"]) for o in (A, B, "strangers")],
    )


def _busy(same: dict[str, Any], skew: dict[str, Any], key: str) -> dict[str, Any]:
    # Do not test a rounded rate or percentage, especially near the inclusive 5% edge.
    base, moved = (
        Fraction(a["by_key"][key]["successes"]) / Fraction(str(a["seconds"])) for a in (same, skew)
    )
    delta = (moved - base) / base if base > 0 else None
    return {
        "same_skew_per_s": float(base),
        "skewed_per_s": float(moved),
        "change_pct": round(float(delta * 100), 5) if delta is not None else None,
        "within_5pct": delta is not None and abs(delta) <= Fraction(1, 20),
    }


def _sparse(d: dict[str, Any]) -> dict[str, Any]:
    b = d["phases"]["beside"][B]
    timing = b["timing"]
    wait = None
    if d["observed"] and timing["count"] == b["sent"] > 0:
        wait = timing.get("combined_wait_p99_ns")
    p99 = b.get("scored_p99_ns")
    return {
        "sent": b["sent"],
        "p99_ns": p99,
        "combined_wait_p99_ns": wait,
        "p99_ms": p99 / 1e6 if type(p99) is int else None,
        "combined_wait_p99_ms": wait / 1e6 if type(wait) is int else None,
        "p99_held": d["isolation"]["p99_held"],
        "first_held": d["isolation"]["first_held"],
    }


def compare(same: dict[str, Any], skew: dict[str, Any]) -> dict[str, Any]:
    """Compare A's two useful rates and both absolute beside metrics. No qualification verdict."""
    runs = [r["parts"]["orgs"] for r in (same, skew)]
    diagnostics = [run["diagnostics"] for run in runs]
    withheld = []
    if tuple(d["routing"] for d in diagnostics) != ARMS:
        withheld.append("expected same-skew followed by skewed")
    if not same["commit"] or _conditions(same) != _conditions(skew):
        withheld.append("different or unknown trial conditions")
    for name, run, d in zip(ARMS, runs, diagnostics, strict=True):
        if not _valid(run, d):
            withheld.append(f"{name} failed delivery, progress or ordinary checks")
    a0, a1 = (d["phases"]["beside"][A] for d in diagnostics)
    busy = {key: _busy(a0, a1, key) for key in KEYS}
    matched = all(v["within_5pct"] for v in busy.values())
    if not matched:
        withheld.append("A useful rates must be positive and within 5% in each key class")
    b = {arm: _sparse(d) for arm, d in zip(ARMS, diagnostics, strict=True)}
    metrics = ("p99_ns", "combined_wait_p99_ns")
    if any(type(row[m]) is not int or row[m] < 0 for row in b.values() for m in metrics):
        withheld.append("missing or incomplete B latency or wait measurements")
    return {
        "shape": runs[0]["shape"],
        "target": runs[0]["target"],
        "mirrored": diagnostics[0]["mirrored"],
        "a": busy,
        "b": b,
        "matched": matched,
        "withheld": withheld,
        "both_lower": None
        if withheld
        else all(b["skewed"][m] < b["same-skew"][m] for m in metrics),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("same", type=Path)
    parser.add_argument("skew", type=Path)
    args = parser.parse_args(argv)
    try:
        result = compare(
            json.loads(args.same.read_text(encoding="utf-8")),
            json.loads(args.skew.read_text(encoding="utf-8")),
        )
        print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        parser.error("expected two complete routing experiment reports")
    return int(bool(result["withheld"]))


if __name__ == "__main__":
    raise SystemExit(main())
