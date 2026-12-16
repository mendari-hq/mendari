# SPDX-License-Identifier: Apache-2.0
"""Summarize one five-block E3 routing screen. The input directory keeps all 20 reports."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tests.support import e3_latency_pair as pair
from tests.support.e3_latency import KEYS, A, B

# The first four blocks put every arm in every position once. Reverse the
# two main arms and worker numbers together on every second block.
ORDER = (
    ("same-skew", "skewed", "balanced", "segregated"),
    ("skewed", "same-skew", "segregated", "balanced"),
    ("balanced", "segregated", "same-skew", "skewed"),
    ("segregated", "balanced", "skewed", "same-skew"),
    ("balanced", "same-skew", "skewed", "segregated"),
)
Report = dict[str, Any]


def names() -> list[str]:
    return [
        f"{block}-{at}-{arm}.json"
        for block, arms in enumerate(ORDER, 1)
        for at, arm in enumerate(arms, 1)
    ]


def _summary(run: Report, d: Report) -> Report:
    """Preserve failures and the unrounded inputs, even when a pair cannot be compared."""
    if "aborted" in d:
        return {"aborted": d["aborted"], "valid": False, "isolation_pass": False}
    b = pair._sparse(d)
    beside = d["phases"]["beside"]
    a, first = beside[A], beside[B]["first"]
    alone = d["phases"]["alone"][B]["scored_p99_ns"]
    first_ns = round(first["took_ms"] * 1e6) if first and first["status"] == 200 else None
    p99 = b["p99_ns"]
    valid = (
        pair._valid(run, d)
        and type(alone) is int
        and alone > 0
        and type(p99) is int
        and p99 > 0
        and type(first_ns) is int
        and first_ns > 0
        and type(b["combined_wait_p99_ns"]) is int
        and b["combined_wait_p99_ns"] >= 0
        and b["p99_held"] is (5 * p99 <= 6 * alone)
        and b["first_held"] is (5 * first_ns <= 6 * alone)
    )
    return {
        **b,
        "alone_p99_ns": alone,
        "first_ns": first_ns,
        "a_successes": {k: a["by_key"][k]["successes"] for k in KEYS},
        "b_statuses": beside[B]["statuses"],
        "zero_refusals": d["isolation"]["zero_refusals"],
        "stopped_held": d["isolation"]["stopped_held"],
        "valid": valid,
        "isolation_pass": valid and b["p99_held"] and b["first_held"],
    }


def summarize(reports: Sequence[Report]) -> Report:
    """One shape/path, all scheduled blocks, no substitution or pooling of percentiles."""
    if len(reports) != len(names()):
        raise ValueError("expected five complete blocks")
    seen: set[str] = set()
    identity = settings = None
    blocks: list[Report] = []
    pending = iter(reports)
    for number, order in enumerate(ORDER, 1):
        mirrored = number % 2 == 0
        records = {}
        runs = []
        for arm in order:
            report = records[arm] = next(pending)
            payload = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False)
            digest = hashlib.sha256(payload.encode()).hexdigest()
            if digest in seen:
                raise ValueError("duplicate trial")
            seen.add(digest)
            run = report["parts"]["orgs"]
            d = run["diagnostics"]
            current = (
                report["commit"],
                report["baseline"],
                run["shape"],
                run["target"],
                run["delay_ms"],
                d.get("check_idle_socket", False),
            )
            if identity is None:
                identity = current
            if not (
                current == identity
                and report["commit"]
                and report["baseline"]
                and type(d.get("check_idle_socket", False)) is bool
                and run["shape"] in ("two", "two-5ms")
                and run["target"] in ("direct", "pooler")
                and run["delay_ms"] == (1 if run["shape"] == "two" else 5)
                and d["routing"] == arm
                and d["mirrored"] is mirrored
                and d["observed"] is True
                and d["scored"] is True
                and d["wire"] is False
            ):
                raise ValueError("wrong arm, conditions or meter")
            row = _summary(run, d)
            if "aborted" not in d:
                # Freeze the proposed screen's exposure even if every arm
                # has the same override. The driver uses the bench capacity.
                rate = run["capacity"]
                beside = d["phases"]["beside"]
                if not (
                    run["phase_s"] == 15
                    and d["isolation"]["factor"] == 1.2
                    and rate > 0
                    and math.isclose(beside[A]["offered_per_s"], 2 * rate * 16 / 28, rel_tol=1e-12)
                    and math.isclose(beside[B]["offered_per_s"], rate / 10, rel_tol=1e-12)
                    and all(
                        w["total"] == 32 and w["per_org"] == w["effective_share"] == 16
                        for w in d["limits_by_worker"]
                    )
                ):
                    raise ValueError("different exposure or isolation threshold")
                # Skip only mirror here. Its order has already been checked.
                signature = pair._conditions(report, include_mirror=False)
                if settings is None and row["valid"]:
                    settings = signature
                if settings is not None and row["valid"] and signature != settings:
                    raise ValueError("different load or admission settings")
            runs.append(
                {
                    **row,
                    "routing": arm,
                    "sha256": digest,
                    "load": report["load"],
                    "minutes": report["minutes"],
                    "failures": run["failures"],
                }
            )
        withheld = [r["routing"] + " incomplete" for r in runs if not r["valid"]]
        comparison: Report = {}
        if not any("aborted" in records[x]["parts"]["orgs"]["diagnostics"] for x in pair.ARMS):
            comparison = pair.compare(*(records[k] for k in pair.ARMS))
            withheld.extend(comparison["withheld"])
        blocks.append(
            {
                "block": number,
                "mirrored": mirrored,
                "runs": runs,
                "a": comparison.get("a"),
                "withheld": withheld,
                "both_lower": None if withheld else comparison["both_lower"],
            }
        )
    assert identity is not None
    matched = sum(not block["withheld"] for block in blocks)
    lower = sum(block["both_lower"] is True for block in blocks)
    return {
        "format": "mendari.e3-placement/1",
        "qualifying": False,
        "commit": identity[0],
        "baseline": identity[1],
        "shape": identity[2],
        "target": identity[3],
        "check_idle_socket": identity[5],
        "placements": len(seen),
        "isolation_passes": sum(row["isolation_pass"] for block in blocks for row in block["runs"]),
        "matched": matched,
        "both_lower": lower,
        "blocks": blocks,
        "further_study": matched == len(ORDER) and lower >= 4,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        if set(p.name for p in args.folder.glob("*.json")) != set(names()):
            raise ValueError("different run inventory")
        records = [json.loads((args.folder / name).read_text(encoding="utf-8")) for name in names()]
        result = summarize(records)
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError):
        parser.error("use one complete five-block directory, with no other JSON files")
    return int(result["matched"] != len(ORDER))


if __name__ == "__main__":
    raise SystemExit(main())
