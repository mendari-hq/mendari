# SPDX-License-Identifier: Apache-2.0
"""Separate experiment verdict and bounded aggregate evidence for the opt-in load trial."""

from __future__ import annotations

import math
import statistics
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tests.support import load_job as job
from tests.support import load_observer as observer


def worker_for(regime: str, org: str, ordinal: int) -> int:
    """The server of a fixed offer in a two-process trial. Route consecutive pairs
    together so idempotency keys don't divide the workers into two different populations."""
    pair = ordinal // job.KEYED_EVERY
    if regime == "balanced":
        return pair % 2
    if regime == "segregated":
        return int(org == job.ORG_B)
    if regime == "skewed":
        return int((pair % 4 == 3) != (org == job.ORG_B))
    raise ValueError("unknown two-worker regime")


@dataclass
class _Row:
    answer: job.Answer
    sample: dict[str, Any] | None
    useful: bool


def _counts(rows: Sequence[_Row], end: float) -> dict[str, Any]:
    useful = [row.answer for row in rows if row.useful]
    return {
        "sent": len(rows),
        "statuses": job.statuses([row.answer for row in rows]),
        "admitted": sum(
            row.sample is not None and row.sample["stage"] == "admitted" for row in rows
        ),
        "successes": len(useful),
        "completed_in_phase": sum(a.sent + a.took < end for a in useful),
        "ok_p99_ms": round(1000 * job.percentile([a.took for a in useful], 0.99), 4)
        if useful
        else None,
    }


def _timing(rows: Sequence[_Row]) -> dict[str, Any]:
    """Marginal percentiles and, separately, means on the SAME slow responses."""
    measured = [(r.answer, r.sample) for r in rows if r.sample is not None]
    if not measured:
        return {"count": 0}
    cutoff = job.percentile([a.took for a, _ in measured], 0.99)
    tail = [(a, sample["ms"]) for a, sample in measured if a.took >= cutoff]
    parts = (*observer.PARTS, "outside")
    inclusive = {
        "thread": ("guard_thread", "later_thread"),
        "pool": observer.POOLS,
        "transaction_with_chain": ("transaction", "chain_wait", "chain_held"),
    }
    return {
        "count": len(measured),
        "p99_ms": {
            key: round(job.percentile([s["ms"][key] for _, s in measured], 0.99), 4)
            for key in parts
        },
        "inclusive_p99_ms": {
            "guard": round(job.percentile([s["guard_ms"] for _, s in measured], 0.99), 4),
            "auth": round(job.percentile([s["auth_ms"] for _, s in measured], 0.99), 4),
            **{
                key: round(
                    job.percentile(
                        [sum(s["ms"][name] for name in names) for _, s in measured], 0.99
                    ),
                    4,
                )
                for key, names in inclusive.items()
            },
        },
        "tail_count": len(tail),
        "tail_by_worker": dict(sorted(Counter(str(a.worker) for a, _ in tail).items())),
        "tail_keyed": sum(a.keyed for a, _ in tail),
        "tail_elapsed_mean_ms": round(statistics.fmean(a.took for a, _ in tail) * 1000, 4),
        "tail_mean_ms": {key: round(statistics.fmean(s[key] for _, s in tail), 4) for key in parts},
    }


def _interval(
    phase: str,
    org: str,
    start: float,
    end: float,
    rate: float,
    stream: list[job.Answer],
    recorded: set[str],
    owners: dict[str, job.Answer],
    workers: int,
    failures: list[str],
) -> dict[str, Any]:
    label = f"{phase} {org}"
    seconds = end - start
    # As in the job, score responses by actual send, through the full body. A straggler
    # from outside the window cannot substitute for an offer due in it. Keep late sends
    # in the lag check even if they ran past the end.
    sent = sorted((a for a in stream if start <= a.sent < end), key=lambda a: (a.sent, a.intended))
    due = [a for a in stream if start <= a.intended < end]
    lag = [round((a.sent - a.intended) * 1e9) for a in due]
    sent_lag = [round((a.sent - a.intended) * 1e9) for a in sent]
    # A carry-in from warm-up or the gap can also distort the actual send cohort.
    p99 = max(job.percentile(lag, 0.99), job.percentile(sent_lag, 0.99))
    timely = sum(
        start <= a.sent < end and 0 <= ns <= job.CLIENT_LAG_S * 1e9
        for a, ns in zip(due, lag, strict=True)
    )
    if (
        not timely
        or not math.isfinite(rate)
        or rate <= 0
        or timely < job.SENT_SHARE * rate * seconds
        or p99 > job.CLIENT_LAG_S * 1e9
        or min(lag, default=0) < 0
        or min(sent_lag, default=0) < 0
        or len({a.intended for a in due}) != len(due)
    ):
        failures.append(f"{label} harness: empty, duplicate, late or under-driven stream")

    rows = []
    longest = streak = 0
    refused: dict[str, list[_Row]] = {}
    for a in sent:
        useful = False
        if a.status == 200 and a.decision and owners.get(a.decision) is a:
            owners.pop(a.decision)
            useful = a.decision in recorded
        sample = observer.decode(a.timing, a.took)
        if (
            a.org != org
            or not 0 <= a.worker < workers
            or (sample is not None and a.status == 200 and sample["stage"] != "admitted")
        ):
            sample = None
        row = _Row(a, sample, useful)
        rows.append(row)
        if a.status == 503:
            cause = f"{sample['stage']}.{sample['reason']}" if sample else "unobserved"
            refused.setdefault(cause, []).append(row)
            streak += 1
            longest = max(longest, streak)
        else:
            streak = 0
    counts = _counts(rows, end)
    invalid = sum(r.sample is None for r in rows)
    if invalid:
        failures.append(f"{label} harness: {invalid} missing or invalid diagnostic samples")
    if org != job.STRANGERS and not counts["successes"]:
        failures.append(f"{label} no distinct recorded success")
    if org == job.ORG_A and phase == "stopped" and not counts["completed_in_phase"]:
        failures.append(f"{label} no completion while the writer was stopped")
    if org == job.ORG_B and any(a.status != 200 for a in sent):
        failures.append(f"{label} refused")
    if counts["statuses"].get("200", 0) != counts["successes"]:
        failures.append(f"{label} duplicate or unrecorded success")
    first = sent[0] if sent else None
    observation = (rows[0].sample or {}) if rows else {}
    p99_s = job.p99_answered(sent) if sent else math.inf
    return {
        **counts,
        "offered_per_s": rate,
        "seconds": seconds,
        "due": len(due),
        "timely": timely,
        "lag_p99_ms": p99 / 1e6 if lag or sent_lag else None,
        "successes_per_s": round(counts["successes"] / seconds, 3) if seconds > 0 else None,
        "attempts_per_success": round(len(sent) / counts["successes"], 3)
        if counts["successes"]
        else None,
        "first": {
            "after_ms": round((first.sent - start) * 1000, 4),
            "lag_ms": round((first.sent - first.intended) * 1000, 4),
            "status": first.status,
            "refused": first.status == 503,
            "stage": observation.get("stage"),
            "reason": observation.get("reason") if first.status == 503 else None,
            "took_ms": first.took * 1000,
            "keyed": first.keyed,
            "worker": first.worker,
        }
        if first
        else None,
        "longest_refusal_run": longest,
        "scored_p99_ms": p99_s * 1000 if math.isfinite(p99_s) else None,
        "by_key": {
            key: _counts([r for r in rows if r.answer.keyed == keyed], end)
            for key, keyed in (("keyed", True), ("unkeyed", False))
        },
        "by_worker": {
            str(worker): _counts([r for r in rows if r.answer.worker == worker], end)
            for worker in range(workers)
        },
        "invalid_samples": invalid,
        "timing": _timing(
            [r for r in rows if r.useful or (org == job.STRANGERS and r.answer.status == 401)]
        ),
        "refusals": {
            cause: {
                "latency": job.latency([r.answer for r in group], 503),
                "timing": _timing(group),
            }
            for cause, group in sorted(refused.items())
        },
    }


def _isolation(phases: dict[str, Any], failures: list[str]) -> dict[str, Any]:
    b = {name: tenants[job.ORG_B] for name, tenants in phases.items()}
    alone, beside, stopped = (b[name]["scored_p99_ms"] for name in ("alone", "beside", "stopped"))
    first = b["beside"]["first"]
    factor = 1 + job.ORG_MARGIN
    limit = alone * factor if alone is not None and alone > 0 else None
    p99_held = limit is not None and beside is not None and beside <= limit
    first_held = bool(
        limit is not None and first and first["status"] == 200 and first["took_ms"] <= limit
    )
    if not p99_held:
        failures.append("beside B p99 must be within 1.20 times B alone")
    if not first_held:
        failures.append("beside B first must succeed within 1.20 times B alone p99")
    stop_limit = (
        beside + max(beside * job.ORG_MARGIN, 1000 * job.ORG_FLOOR_S)
        if beside is not None
        else None
    )
    stopped_held = stop_limit is not None and stopped is not None and stopped <= stop_limit
    if not stopped_held:
        failures.append("stopped B p99 outside stopped allowance")
    return {
        "rule": f"beside B p99 and first <= {factor:.2f} times alone B p99",
        "factor": factor,
        "alone_p99_ms": alone,
        "beside_p99_ms": beside,
        "beside_first_ms": first["took_ms"] if first else None,
        "limit_ms": limit,
        "p99_held": p99_held,
        "first_held": first_held,
        "stopped_limit_ms": stop_limit,
        "stopped_held": stopped_held,
        "zero_refusals": all(
            s["sent"] and s["sent"] == s["statuses"].get("200", 0) for s in b.values()
        ),
    }


def assess(
    phases: dict[str, tuple[float, float]],
    streams: dict[str, tuple[float, list[job.Answer]]],
    recorded: set[str],
    workers: int,
    regime: str,
) -> dict[str, Any]:
    """Judge the planned streams, even when an entire client's answers are absent."""
    failures: list[str] = []
    result: dict[str, Any] = {"routing": regime, "phases": {}, "failures": failures}
    # A later response for a warm-up or another stream's decision earns no progress.
    owners: dict[str, job.Answer] = {}
    for a in sorted((a for _, group in streams.values() for a in group), key=lambda a: a.sent):
        if a.status == 200 and a.decision:
            owners.setdefault(a.decision, a)
    expected = (
        {"overload": (job.LOAD_ORG,)}
        if "overload" in phases
        else {
            "alone": (job.ORG_B,),
            job.STRANGERS: (job.ORG_B, job.STRANGERS),
            "beside": (job.ORG_B, job.ORG_A),
            "stopped": (job.ORG_B, job.ORG_A),
        }
    )
    for name, orgs in expected.items():
        start, end = phases[name]
        result["phases"][name] = {
            org: _interval(
                name,
                org,
                start,
                end,
                *streams.get(org, (0.0, [])),
                recorded,
                owners,
                workers,
                failures,
            )
            for org in orgs
        }
    if "beside" in expected:
        duration = phases["alone"][1] - phases["alone"][0]
        if phases["stopped"][1] - phases["stopped"][0] + 1e-6 < duration:
            failures.append("stopped harness: shortened interval")
        result["isolation"] = _isolation(result["phases"], failures)
    return result
