# SPDX-License-Identifier: Apache-2.0
"""Read only the 30 archived E3 orgs reports. Run with python -m tests.support.e3_latency."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

RESULTS = Path(__file__).resolve().parents[2] / "notes/plans/e3-trials/results"
SERIES = ("latency", "queue-control", "share-and-pools")
POOLS = ("readers", "counters", "writers", "unchained")
WAITS = (*POOLS, "guard_thread", "later_thread", "chain_wait")
KEYS = ("keyed", "unkeyed")
A, B = "org-a", "org-b"


def reports() -> dict[str, dict[str, Any]]:
    found = {}
    for series in SERIES:
        path = RESULTS / f"{series}-2026-12-12.jsonl"
        for line in path.read_text(encoding="utf-8").splitlines():
            run = json.loads(line)
            name = run["trial"]
            if name in found:
                raise ValueError(f"duplicate trial {name}")
            found[name] = run["parts"]["orgs"]
    return found


def residual_floor_ms(row: dict[str, Any]) -> float | None:
    """Lower bound on p99 if only the measured waits vanish, with all else frozen.

    The original tail still contains enough requests to determine a lower bound on
    the new p99, even if the order changes. Charge its ENTIRE wait to each member
    as an upper bound on what that member could save. Allow a full last decimal
    per stored mean. A success tail cannot bound a different scored population.
    """
    n, score, timing = row["sent"], row["scored_p99_ms"], row["timing"]
    if (
        not n
        or score is None
        or row["invalid_samples"]
        or row["statuses"] != {"200": n}
        or row["successes"] != n
        or timing["count"] != n
    ):
        return None
    count, parts = timing["tail_count"], timing["tail_mean_ms"]
    if not n - int(0.99 * n) <= count <= n:
        raise ValueError("incomplete p99 tail")
    return max(0.0, score - count * sum(parts[k] + 0.0001 for k in WAITS))


def summarize(runs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Count observations, never pool percentiles. Keep failed trials and plain controls."""
    totals: dict[str, Counter[str]] = {}
    first: Counter[str] = Counter()
    leaders: Counter[str] = Counter()
    details: dict[str, Any] = {}
    for name, run in runs.items():
        result = details[name] = {
            "failures": run["failures"],
            "a_statuses": run["a_statuses"],
            "b_non_200": {
                phase: sum(n for status, n in counts.items() if status != "200")
                for phase, counts in run["b_statuses"].items()
            },
            "b_scored_ms": {
                phase: None if value is None else round(value * 1000, 1)
                for phase, value in run["b_p99_s"].items()
            },
        }
        if "diagnostics" not in run:
            continue
        diag = run["diagnostics"]
        phases = diag["phases"]
        for phase, roles in phases.items():
            for role, row in roles.items():
                counts = totals.setdefault(f"{phase} {role}", Counter())
                counts.update(row["statuses"])
                counts.update({k: v["latency"]["count"] for k, v in row["refusals"].items()})
                for key in KEYS:
                    counts[key] += row["by_key"][key]["successes"]
                timing = row["timing"]
                counts["tail"] += timing["tail_count"]
                counts["tail_keyed"] += timing["tail_keyed"]
                counts.update({f"worker_{k}": v["sent"] for k, v in row["by_worker"].items()})

        alone, beside, busy = phases["alone"][B], phases["beside"][B], phases["beside"][A]
        kind = "keyed" if beside["first"]["keyed"] else "unkeyed"
        first[f"{run['target']} {kind} held={diag['isolation']['first_held']}"] += 1
        parts = beside["timing"]["tail_mean_ms"]
        leaders[max(parts, key=parts.__getitem__)] += 1
        result.update(
            b_scored_ms={phase: roles[B]["scored_p99_ms"] for phase, roles in phases.items()},
            b_ok_p99_ratio={
                k: beside["by_key"][k]["ok_p99_ms"] / alone["by_key"][k]["ok_p99_ms"] for k in KEYS
            },
            b_tail_pool_ms=sum(parts[k] for k in POOLS),
            b_tail_wait_ms=sum(parts[k] for k in WAITS),
            b_residual_floor_ms=residual_floor_ms(beside),
            b_limit_ms=diag["isolation"]["limit_ms"],
            a_useful_per_s={k: busy["by_key"][k]["successes"] / busy["seconds"] for k in KEYS},
        )
    return {"roles": totals, "first": first, "largest_b_tail_part": leaders, "trials": details}


if __name__ == "__main__":
    print(json.dumps(summarize(reports()), sort_keys=True, allow_nan=False, indent=2))
