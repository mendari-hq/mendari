# SPDX-License-Identifier: Apache-2.0
"""Separate experiment verdict and bounded aggregate evidence for the opt-in load trial."""

from __future__ import annotations

import math
import statistics
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from tests.support import load_job as job
from tests.support import load_observer as observer
from tests.support.e3_latency_routing import Plan, Trial, audit_stream, intended_worker

P99_MISS = "beside B p99 must be within 1.20 times B alone"
FIRST_MISS = "beside B first must succeed within 1.20 times B alone p99"


def worker_for(regime: str, org: str, ordinal: int, mirror: bool = False) -> int:
    """The server of a fixed offer in a two-process trial. Route consecutive pairs
    together so idempotency keys don't divide the workers into two different populations."""
    pair = ordinal // job.KEYED_EVERY
    if regime == "balanced":
        worker = pair % 2
    elif regime == "segregated":
        worker = int(org == job.ORG_B)
    elif regime in ("skewed", "same-skew"):
        worker = int((pair % 4 == 3) != (regime == "skewed" and org == job.ORG_B))
    else:
        raise ValueError("unknown two-worker regime")
    return worker ^ mirror


@dataclass
class _Row:
    answer: job.Answer
    sample: dict[str, Any] | None
    useful: bool


def _transport(answers: Sequence[job.Answer]) -> dict[str, Any]:
    """Aggregate only closed labels, including failed sends with no routing header."""
    ages: Counter[str] = Counter()
    retired: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    by_idle: dict[str, Counter[str]] = {}
    for a in answers:
        band = a.idle_band if a.idle_band == "new" or a.idle_band in job.IDLE_BANDS else "unknown"
        ages[band] += 1
        if a.retired_idle is not None:
            retired[a.retired_idle if a.retired_idle in job.IDLE_BANDS else "unknown"] += 1
        if not a.status:
            code = a.error if a.error and a.error in job.TRANSPORT_ERRORS.values() else "other"
            errors[code] += 1
            by_idle.setdefault(band, Counter())[code] += 1
    return {
        "idle_bands": dict(ages),
        "retired_by_idle": dict(retired),
        "errors": dict(errors),
        "errors_by_idle": by_idle,
    }


def _unanswered(
    summary: dict[str, Any], rows: list[job.Answer], unique: set[int], trial: Trial, org: str
) -> None:
    """The delivery audit treats absent echoes as mismatches. A transport failure stays
    unconfirmed and fails that audit, but proves nothing about the answering worker."""
    workers = len(summary["observed_by_worker"])
    lost = {id(a): a for a in rows if not a.status and id(a) in unique}
    for a in lost.values():
        planned = intended_worker(trial, org, a.ordinal)
        if a.confirmed_worker is None and 0 <= a.worker < workers and planned in (None, a.worker):
            summary["wrong_worker"] -= 1
        if a.confirmed_keyed is None and a.keyed == (a.ordinal % job.KEYED_EVERY == 0):
            summary["wrong_key"] -= 1
        if a.mixed is None and trial.controlled:
            summary["unprimed"] -= 1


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


def _wait_ns(sample: dict[str, Any]) -> int:
    # The timing header carries integer nanoseconds. Recover each duration
    # independently so splitting a wait across pools cannot change its total.
    return sum(
        round(sample["ms"][name] * 1e6)
        for name in (*observer.POOLS, "guard_thread", "later_thread")
    )


def _checkout_floor(rows: Sequence[_Row]) -> dict[str, int] | None:
    """Optimistic diagnostic only. Freeze every cost except reader and counter checkout.

    Even this removes waits that an arriving tenant cannot preempt. A result
    below the target does not predict that fair handoff can meet it.
    """
    residuals: list[int] = []
    for row in rows:
        if not row.useful or row.sample is None:
            return None
        ms = row.sample["ms"]
        wait = round(ms["readers"] * 1e6) + round(ms["counters"] * 1e6)
        residuals.append(max(0, round(row.answer.took * 1e9) - wait))
    if not residuals:
        return None
    return {"first": residuals[0], "p99": int(job.percentile(residuals, 0.99))}


def _timing(rows: Sequence[_Row], detailed: bool = False) -> dict[str, Any]:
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
    extra: dict[str, Any] = {}
    if detailed:
        if all("wire" in s for _, s in measured):
            from tests.support.e3_latency_wire import summarize

            extra["wire"] = summarize(
                [s["wire"] for _, s in measured],
                [s["wire"] for a, s in measured if a.took >= cutoff],
            )
        waits = [_wait_ns(s) for _, s in measured]
        extra["combined_wait_p99_ns"] = int(job.percentile(waits, 0.99))
        extra["combined_wait_ms"] = {
            f"p{p}": round(job.percentile(waits, p / 100) / 1e6, 4) for p in (50, 95, 99)
        }
    return {
        **extra,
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
        "tail_by_worker": dict(
            sorted(
                Counter(str(a.confirmed_worker if detailed else a.worker) for a, _ in tail).items()
            )
        ),
        "tail_keyed": sum(bool(a.confirmed_keyed) if detailed else a.keyed for a, _ in tail),
        "tail_elapsed_mean_ms": round(statistics.fmean(a.took for a, _ in tail) * 1000, 4),
        "tail_mean_ms": {key: round(statistics.fmean(s[key] for _, s in tail), 4) for key in parts},
    }


def _outcomes(
    rows: list[_Row],
    stream: list[job.Answer],
    start: float,
    end: float,
    org: str,
    trial: Trial | None,
) -> dict[str, Any]:
    """A send cohort in actual send order. Include its own due cohort and first arrival."""
    detailed = trial is not None
    metered = trial is None or trial.observe
    seconds = end - start
    sent = [r.answer for r in rows]
    due = [a for a in stream if start <= a.intended < end]
    longest = streak = 0
    refused: dict[str, list[_Row]] = {}
    for row in rows:
        if row.answer.status == 503:
            sample = row.sample
            cause = f"{sample['stage']}.{sample['reason']}" if sample else "unobserved"
            refused.setdefault(cause, []).append(row)
            streak += 1
            longest = max(longest, streak)
        else:
            streak = 0
    counts = _counts(rows, end)
    if not metered:
        counts["admitted"] = None
    first = sent[0] if sent else None
    observation = (rows[0].sample or {}) if rows else {}
    p99_s = job.p99_answered(sent) if sent else math.inf
    result = {
        **counts,
        "seconds": seconds,
        "due": len(due),
        "timely": sum(
            start <= a.sent < end
            and 0 <= round((a.sent - a.intended) * 1e9) <= job.CLIENT_LAG_S * 1e9
            for a in due
        ),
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
        "scored_p99_ns": round(p99_s * 1e9) if math.isfinite(p99_s) else None,
        "invalid_samples": sum(r.sample is None for r in rows) if metered else 0,
        "checkout_floor_ns": _checkout_floor(rows) if metered else None,
        "timing": _timing(
            [r for r in rows if r.useful or (org == job.STRANGERS and r.answer.status == 401)],
            detailed,
        ),
        "refusals": {
            cause: {
                "latency": job.latency([r.answer for r in group], 503),
                "timing": _timing(group, detailed),
            }
            for cause, group in sorted(refused.items())
        },
    }
    if detailed:
        result.update(
            transport=_transport(sent),
            carry_in=sum(a.intended < start for a in sent),
            sent_after=sum(a.sent >= end for a in due),
            in_flight_at_start=sum(a.sent < start < a.sent + a.took for a in stream),
        )
        if first:
            result["first"].update(
                carry_in=first.intended < start,
                requested_worker=first.worker,
                requested_keyed=first.keyed,
                worker=first.confirmed_worker,
                keyed=first.confirmed_keyed,
            )
            if observation:
                result["first"]["combined_wait_ms"] = round(_wait_ns(observation) / 1e6, 4)
                result["first"]["ms"] = observation["ms"]
                if "wire" in observation:
                    result["first"]["wire"] = observation["wire"]
    return result


def observation(a: job.Answer, trial: Trial | None) -> dict[str, Any] | None:
    """A missing meter, caller or key path cannot count as a zero-cost sample."""
    if trial is not None and not trial.observe:
        return None
    if trial and trial.wire:
        from tests.support.e3_latency_wire import decode

        sample = decode(a.timing, a.took)
        if sample is None:
            return None
        sites = sample["wire"]["sites"]
        if a.status in (200, 401) and not sites.get("credential", {}).get("trips"):
            return None
        if a.status == 200 and (
            any(not sites.get(k, {}).get("trips") for k in ("record", "retirement", "approval"))
            or not sample["wire"]["provider_attempts"]
            or any(
                bool(sites.get(k, {}).get("trips")) != a.keyed for k in ("lookup", "reservation")
            )
        ):
            return None
    else:
        sample = observer.decode(a.timing, a.took)
    if sample is not None and a.status == 200 and sample["stage"] != "admitted":
        return None
    return sample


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
    trial: Trial | None,
    plan: Plan | None,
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
    for a in sent:
        useful = False
        if a.status == 200 and a.decision and owners.get(a.decision) is a:
            owners.pop(a.decision)
            useful = a.decision in recorded
        sample = observation(a, trial) if a.org == org and 0 <= a.worker < workers else None
        rows.append(_Row(a, sample, useful))
    result = _outcomes(rows, stream, start, end, org, trial)
    if invalid := result["invalid_samples"]:
        failures.append(f"{label} harness: {invalid} missing or invalid diagnostic samples")
    if org != job.STRANGERS and not result["successes"]:
        failures.append(f"{label} no distinct recorded success")
    if org == job.ORG_A and phase == "stopped" and not result["completed_in_phase"]:
        failures.append(f"{label} no completion while the writer was stopped")
    if org == job.ORG_B and any(a.status != 200 for a in sent):
        failures.append(f"{label} refused")
    if result["statuses"].get("200", 0) != result["successes"]:
        failures.append(f"{label} duplicate or unrecorded success")

    def group(worker: int | None = None, keyed: bool | None = None) -> dict[str, Any]:
        def selected(a: job.Answer) -> bool:
            w = a.confirmed_worker if trial else a.worker
            k = a.confirmed_keyed if trial else a.keyed
            return (worker is None or w == worker) and (keyed is None or k == keyed)

        chosen = [r for r in rows if selected(r.answer)]
        if trial is None:
            return _counts(chosen, end)
        return _outcomes(chosen, [a for a in stream if selected(a)], start, end, org, trial)

    def by_key(worker: int | None = None) -> dict[str, Any]:
        return {"keyed": group(worker, True), "unkeyed": group(worker, False)}

    result.update(
        offered_per_s=rate,
        lag_p99_ms=p99 / 1e6 if lag or sent_lag else None,
        by_key=by_key(),
        by_worker={str(w): group(w) for w in range(workers)},
    )
    if trial is not None:
        assert plan is not None
        planned = Counter(
            (intended_worker(trial, org, n), n % 2 == 0)
            for c in range(plan.clients)
            for n, at in enumerate(plan.due(c))
            if start <= at < end
        )
        result["planned_due"] = planned.total()
        for key, keyed in (("keyed", True), ("unkeyed", False)):
            result["by_key"][key]["planned_due"] = sum(
                v for (_, k), v in planned.items() if k == keyed
            )
        result["due_lag_p99_ms"] = job.percentile(lag, 0.99) / 1e6 if lag else None
        result["sent_lag_p99_ms"] = job.percentile(sent_lag, 0.99) / 1e6 if sent_lag else None
        for w in range(workers):
            worker = result["by_worker"][str(w)]
            worker["by_key"] = by_key(w)
            worker["planned_due"] = (
                planned[w, True] + planned[w, False] if trial.controlled else None
            )
            for key, keyed in (("keyed", True), ("unkeyed", False)):
                worker["by_key"][key]["planned_due"] = (
                    planned[w, keyed] if trial.controlled else None
                )
    return result


def _isolation(phases: dict[str, Any], failures: list[str]) -> dict[str, Any]:
    b = {name: tenants[job.ORG_B] for name, tenants in phases.items()}
    alone, beside, stopped = (b[name]["scored_p99_ns"] for name in ("alone", "beside", "stopped"))
    first = b["beside"]["first"]
    factor = 1 + job.ORG_MARGIN
    limit = job.org_limit_ns(alone) if alone is not None and alone > 0 else None
    p99_held = limit is not None and beside is not None and beside <= limit
    first_held = bool(
        limit is not None
        and first
        and first["status"] == 200
        and round(first["took_ms"] * 1e6) <= limit
    )
    if not p99_held:
        failures.append(P99_MISS)
    if not first_held:
        failures.append(FIRST_MISS)
    stop_limit = job.org_limit_ns(beside, stopped=True) if beside is not None else None
    stopped_held = stop_limit is not None and stopped is not None and stopped <= stop_limit
    if not stopped_held:
        failures.append("stopped B p99 outside stopped allowance")
    return {
        "rule": f"beside B p99 and first <= {factor:.2f} times alone B p99",
        "factor": factor,
        "alone_p99_ms": b["alone"]["scored_p99_ms"],
        "beside_p99_ms": b["beside"]["scored_p99_ms"],
        "beside_first_ms": first["took_ms"] if first else None,
        "limit_ms": limit / 1e6 if limit is not None else None,
        "p99_held": p99_held,
        "first_held": first_held,
        "stopped_limit_ms": stop_limit / 1e6 if stop_limit is not None else None,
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
    *,
    trial: Trial | None = None,
    plans: dict[str, Plan] | None = None,
    primed: set[str] | None = None,
) -> dict[str, Any]:
    """Judge the planned streams, even when an entire client's answers are absent."""
    failures: list[str] = []
    result: dict[str, Any] = {"routing": regime, "phases": {}, "failures": failures}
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
    eligible: set[int] = set()
    if trial is not None:
        allowed = (2,) if trial.controlled else (1, 2)
        if workers not in allowed or regime != trial.routing or not plans:
            raise ValueError("the routing experiment needs matching workers and an offer plan")
        result.update(
            schedule={},
            mirrored=trial.mirror,
            observed=trial.observe,
            scored=trial.score,
            wire=trial.wire,
        )
        for org in (job.ORG_A, job.ORG_B, job.STRANGERS):
            intervals = {name: phases[name] for name, orgs in expected.items() if org in orgs}
            rate, rows = streams.get(org, (0.0, []))
            # The placement ledger knows two possible ports. An echo from the absent
            # second port cannot confirm an install offer or earn recorded progress.
            audited = rows
            if workers == 1:
                audited = [
                    replace(a, confirmed_worker=None) if a.confirmed_worker == 1 else a
                    for a in rows
                ]
            summary, unique = audit_stream(org, plans[org], audited, intervals, trial, failures)
            if workers == 1:
                del summary["observed_by_worker"]["1"]
            summary["transport"] = _transport(rows)
            if summary["transport"]["errors"]:
                _unanswered(summary, audited, unique, trial, org)
            if rate != plans[org].rate:
                failures.append(f"{org} harness: different offered rate")
            outside = [
                a for a in rows if not any(lo <= a.sent < hi for lo, hi in intervals.values())
            ]
            summary["outside_statuses"] = job.statuses(outside)
            summary["outside_transport"] = _transport(outside)
            if org == job.ORG_B and any(a.status != 200 for a in outside):
                failures.append(f"{org} refused outside the phases")
            invalid = sum(observation(a, trial) is None for a in outside) if trial.observe else 0
            summary["outside_invalid_samples"] = invalid
            if invalid:
                failures.append(f"{org} harness: {invalid} invalid samples outside the phases")
            summary["outside_unrecorded"] = sum(
                a.status == 200 and a.decision not in recorded for a in outside
            )
            if summary["outside_unrecorded"]:
                failures.append(f"{org} harness: unrecorded answers outside the phases")
            result["schedule"][org] = summary
            eligible.update(unique)
    # A later answer for a prime, warm-up or another stream's decision earns no progress.
    owners: dict[str, job.Answer] = {}
    for a in sorted((a for _, group in streams.values() for a in group), key=lambda a: a.sent):
        if a.status == 200 and a.decision and (not primed or a.decision not in primed):
            owners.setdefault(a.decision, a)
    if trial is not None:
        owners = {d: a for d, a in owners.items() if id(a) in eligible}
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
                trial,
                plans[org] if plans else None,
            )
            for org in orgs
        }
    if "beside" in expected:
        duration = phases["alone"][1] - phases["alone"][0]
        if phases["stopped"][1] - phases["stopped"][0] + 1e-6 < duration:
            failures.append("stopped harness: shortened interval")
        result["isolation"] = _isolation(result["phases"], failures)
        if trial is not None:
            sparse = streams.get(job.ORG_B, (0.0, []))[1]
            result["isolation"]["zero_refusals"] &= bool(sparse) and all(
                a.status == 200 for a in sparse
            )
    return result
