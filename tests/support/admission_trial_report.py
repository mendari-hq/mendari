# SPDX-License-Identifier: Apache-2.0
"""Score synthetic E3 slot traces. This never runs or changes the load job.

uv run python -m tests.support.admission_trial_report --case mixed --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import time
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from typing import Any

from tests.support import load_job
from tests.support.admission_trial import (
    CONTROL,
    PEER,
    PRESSURE_CALLS,
    PRESSURE_US,
    RECENT,
    SECOND,
    Policy,
    Pressure,
    Result,
    Run,
    replay,
)
from tests.support.admission_trial_cases import BUSY, CAPACITY, SPARSE, Case, Phase, cases

_BURST_RULES: tuple[tuple[str, bool, Pressure | None], ...] = (
    ("burst", False, None),
    ("both", True, None),
    ("pressure", False, "occupancy"),
    ("spare-pressure", True, "occupancy"),
    ("blocked", False, "denials"),
    ("spare-blocked", True, "denials"),
)
POLICIES = {
    "control": CONTROL,
    "spare": Policy(spare=True),
    **{
        f"{name}-{h}": Policy(spare, h, pressure)
        for name, spare, pressure in _BURST_RULES
        for h in (1, 2)
    },
}
SHED = {"slots", "org_share", "org_spare", "org_burst"}


def _counts(rows: list[Result], seconds: float) -> dict[str, Any]:
    reasons = Counter(r.reason for r in rows)
    return {
        "offered": len(rows),
        "useful": reasons["served"],
        "useful_per_s": round(reasons["served"] / seconds, 3),
        "success_fraction": round(reasons["served"] / len(rows), 6) if rows else None,
        "reasons": dict(reasons),
    }


def _tenant(rows: list[Result], phase: Phase, baseline: set[int]) -> dict[str, Any]:
    seconds = (phase.end - phase.start) / SECOND
    served = {r.ordinal for r in rows if r.reason == "served"}
    first = rows[0]
    streak = longest = 0
    for row in rows:
        streak = streak + 1 if row.reason in SHED else 0
        longest = max(longest, streak)
    # As in load_job.p99_answered, a non-200 contributes infinity. A replay
    # can be a 200 but earns no further credit for work.
    p99 = load_job.percentile(
        [r.ended - r.offer.at if r.reason in ("served", "replay") else math.inf for r in rows],
        0.99,
    )
    retryable = sum(r.reason in SHED for r in rows)
    return {
        **_counts(rows, seconds),
        "by_key": {
            name: _counts([r for r in rows if r.offer.keyed == keyed], seconds)
            for name, keyed in (("keyed", True), ("unkeyed", False))
        },
        "by_worker": dict(Counter(r.offer.worker for r in rows)),
        "served_by_worker": dict(Counter(r.offer.worker for r in rows if r.ordinal in served)),
        "refusals_by_stage": dict(Counter(r.stage for r in rows if r.reason in SHED)),
        "lookups": sum(r.stage != "reserve" for r in rows),
        "retryable": retryable,
        "refusal_fraction": round(retryable / len(rows), 6),
        "attempts_per_useful": round(len(rows) / len(served), 4) if served else None,
        "longest_refusal_run": longest,
        "first_reason": first.reason,
        "first_at_us": first.offer.at,
        "first_elapsed_us": first.ended - first.offer.at,
        "first_useful_us": min((r.ended for r in rows if r.ordinal in served), default=None),
        "first_start_us": min(
            (r.ended - r.offer.duration for r in rows if r.ordinal in served), default=None
        ),
        "p99_us": "infinite" if math.isinf(p99) else p99,
        "completed_in_phase": sum(r.ordinal in served and r.ended < phase.end for r in rows),
        "gained": len(served - baseline),
        "lost": len(baseline - served),
        "control_useful": len(baseline),
    }


def _check_offers(case: Case, run: Run) -> None:
    if len(run.results) != len(case.offers) or any(
        r.ordinal != i or r.offer != case.offers[i] for i, r in enumerate(run.results)
    ):
        raise ValueError("the run changed the fixed offers")


def _recovery(run: Run) -> dict[int, dict[str, Any]]:
    found = {}
    for worker in run.costs:
        rows = [r for r in run.results if r.offer.worker == worker]
        last = max(
            (
                r.ended - r.offer.duration
                for r in rows
                if r.offer.org == "B" and r.reason == "served"
            ),
            default=None,
        )
        if last is None:
            continue
        after = [r for r in rows if r.offer.org == "A" and r.offer.at >= last + PEER]
        found[worker] = {
            "last_peer_us": last,
            "expires_us": last + PEER,
            "burst_before_expiry": sum(
                r.reason == "org_burst" and last <= r.offer.at < last + PEER
                for r in rows
                if r.offer.org == "A"
            ),
            "burst_after_expiry": sum(r.reason == "org_burst" for r in after),
            "next_start_us": next(
                (r.ended - r.offer.duration for r in after if r.reason == "served"), None
            ),
        }
    return found


def score(case: Case, run: Run, control: Run) -> dict[str, Any]:
    """Check the proposal's floors per tenant and phase, after draining every offer."""
    _check_offers(case, run)
    _check_offers(case, control)
    failures = []
    phases: dict[str, Any] = {}
    for phase in case.phases:
        groups: dict[str, list[Result]] = defaultdict(list)
        for row in run.results:
            if phase.start <= row.offer.at < phase.end:
                groups[row.offer.org].append(row)
        if not groups or set(phase.protected + phase.expected) - groups.keys():
            raise ValueError(f"empty expected offer stream in {phase.name}")
        tenants = {}
        for org, rows in groups.items():
            baseline = {r.ordinal for r in rows if control.results[r.ordinal].reason == "served"}
            s = tenants[org] = _tenant(rows, phase, baseline)
            label = f"{phase.name} {org}"
            if org == "strangers":
                if s["reasons"] != {"auth": s["offered"]}:
                    failures.append(f"{label} unexpected outcome")
                continue
            if not s["useful"]:
                failures.append(f"{label} made no progress")
            if org in phase.protected:
                if s["useful"] + s["reasons"].get("replay", 0) != s["offered"]:
                    failures.append(f"{label} refused")
                if s["first_reason"] not in ("served", "replay"):
                    failures.append(f"{label} first refused")
            else:
                floor = 95 if phase.solo else 50
                if s["useful"] * 100 < floor * len(baseline):
                    failures.append(f"{label} below {floor}% of control")
            if phase.name == "stopped" and org == "A" and not s["completed_in_phase"]:
                failures.append(f"{label} no completion during interval")
        useful = sum(t["useful"] for t in tenants.values())
        baseline_useful = sum(t["control_useful"] for t in tenants.values())
        phases[phase.name] = {
            "tenants": tenants,
            "useful": useful,
            "useful_delta": useful - baseline_useful,
            "retained": round(useful / baseline_useful, 6) if baseline_useful else None,
            "progress": sum(t["useful"] > 0 for t in tenants.values()),
        }
    if "alone" in phases and "beside" in phases:
        alone = phases["alone"]["tenants"]["B"]["p99_us"]
        beside = phases["beside"]["tenants"]["B"]
        if (
            alone == "infinite"
            or beside["p99_us"] == "infinite"
            or (beside["p99_us"] > alone * (1 + load_job.ORG_MARGIN))
        ):
            failures.append("beside B over 120% of alone p99")
        if alone != "infinite" and beside["first_elapsed_us"] > alone * (1 + load_job.ORG_MARGIN):
            failures.append("beside B first over 120% of alone p99")
        if "stopped" in phases and beside["p99_us"] != "infinite":
            baseline_p99 = beside["p99_us"]
            allowance = max(baseline_p99 * load_job.ORG_MARGIN, load_job.ORG_FLOOR_S * SECOND)
            stopped = phases["stopped"]["tenants"]["B"]["p99_us"]
            if stopped == "infinite" or stopped > baseline_p99 + allowance:
                failures.append("stopped B above the stopped allowance")
    recovery = _recovery(run) if "after" in phases else {}
    if any(t["burst_after_expiry"] for t in recovery.values()):
        failures.append("burst suppression after peer expiry")
    return {
        "phases": phases,
        "costs": {w: asdict(cost) for w, cost in run.costs.items()},
        "failures": failures,
        "recovery": recovery,
    }


def _totals(report: dict[str, Any]) -> dict[str, int]:
    totals: Counter[str] = Counter()
    for phase in report["phases"].values():
        totals.update({org: t["useful"] for org, t in phase["tenants"].items()})
    return dict(totals)


def compare(case: Case, policies: tuple[str, ...] = tuple(POLICIES)) -> dict[str, Any]:
    """Find the closest *achieved* busy throughput, without changing any offer."""
    control = replay(case.offers, CONTROL, case.limits)
    runs = {"control": score(case, control, control)}
    cap_totals: dict[int, dict[str, int]] = {}
    eligible: list[int] = []
    if case.match and case.limits.per_org:
        for share in range(1, case.limits.per_org + 1):
            if share == case.limits.per_org:
                summary = runs["control"]
            else:
                run = replay(case.offers, CONTROL, replace(case.limits, per_org=share))
                summary = score(case, run, control)
            if share in (2, 4, 8, 13, 14):
                runs[f"cap-{share}"] = summary
            cap_totals[share] = _totals(summary)
            if not summary["failures"]:
                eligible.append(share)
    for name in policies:
        if name == "control":
            continue
        run = replay(case.offers, POLICIES[name], case.limits)
        result = runs[name] = score(case, run, control)
        if case.match and cap_totals:
            org = case.match
            useful = _totals(result)[org]
            nearest = min(cap_totals, key=lambda share: abs(cap_totals[share][org] - useful))
            result["nearest_cap"] = {
                "share": nearest,
                "useful": cap_totals[nearest],
                "delta": useful - cap_totals[nearest][org],
            }
    current = runs["control"]["failures"]
    for candidate in runs.values():
        candidate["new_failures"] = [f for f in candidate["failures"] if f not in current]
        candidate["resolved"] = [f for f in current if f not in candidate["failures"]]
    return {
        "case": case.name,
        "limits": asdict(case.limits),
        "offers": len(case.offers),
        "trace_sha256": hashlib.sha256(repr(case.offers).encode()).hexdigest(),
        "phases": [asdict(phase) for phase in case.phases],
        "matched_tenant": case.match,
        "cap_totals": cap_totals,
        "most_useful_passing_cap": max(
            eligible, key=lambda s: sum(cap_totals[s].values()), default=None
        ),
        "runs": runs,
    }


def _cpu_cost(case: Case, policies: tuple[str, ...]) -> dict[str, float]:
    """Optional whole-replay CPU cost. Timing never enters a decision or a score."""
    samples: dict[str, list[float]] = defaultdict(list)
    for i in range(6):
        for name in policies if i % 2 == 0 else reversed(policies):
            start = time.process_time_ns()
            replay(case.offers, POLICIES[name], case.limits)
            samples[name].append((time.process_time_ns() - start) / len(case.offers))
    return {name: round(statistics.median(ns)) for name, ns in samples.items()}


def main(argv: list[str] | None = None) -> None:
    matrix = cases()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=tuple(matrix))
    parser.add_argument("--policy", action="append", choices=tuple(POLICIES))
    parser.add_argument("--json", action="store_true", help="full results as JSON Lines")
    parser.add_argument("--cpu", action="store_true", help="also time local replay CPU per offer")
    args = parser.parse_args(argv)
    policies = tuple(dict.fromkeys(("control", *(args.policy or POLICIES))))
    for name in args.case or matrix:
        case = matrix[name]
        report = compare(case, policies)
        report["synthetic"] = True
        report["reference_per_s"] = {"capacity": CAPACITY, "busy": BUSY, "sparse": SPARSE}
        report["windows_us"] = {"recent": RECENT, "peer": PEER, "pressure": PRESSURE_US}
        report["pressure_calls"] = PRESSURE_CALLS
        report["policies"] = {p: asdict(POLICIES[p]) for p in policies}
        if args.cpu:
            report["cpu_ns_per_offer"] = _cpu_cost(case, policies)
        if args.json:
            print(json.dumps(report, allow_nan=False, sort_keys=True))
            continue
        print(f"{name}  {report['offers']} synthetic offers including warm-up")
        for policy, found in report["runs"].items():
            totals = _totals(found)
            useful = str(totals) if len(totals) <= 4 else f"{sum(totals.values())} useful"
            failures = ", ".join(found["failures"][:4]) or "no slot gate failed"
            print(f"  {policy:18s} {useful}  {failures}")
        if args.cpu:
            print("  Replay CPU ns/offer", report["cpu_ns_per_offer"])


if __name__ == "__main__":
    main()
