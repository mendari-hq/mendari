# SPDX-License-Identifier: Apache-2.0
"""Reconcile the small mixed workload independently of the HTTP dispatcher."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from fractions import Fraction
from typing import Protocol

from tests.support.bench_data import JSON
from tests.support.e7_soak import Observation, Offer, Plan

WORK = {"decision": 60, "queue": 15, "review": 10, "retry": 5, "proof": 5, "registry": 5}
PROBES = {"live": 1, "queue_probe": 1, "hold": 1, "lift": 1}
COUNTS = {
    "work",
    "probes",
    "ready_decisions",
    "ready_keys",
    "ready_holds",
    "ready_organizations",
    "audited_reads",
    "probe_audited_reads",
    "engine_start",
    "registry_start",
    "engine_ready",
    "registry_ready",
    "engine_end",
    "registry_end",
    "expired_inputs",
    "expired_notes",
    "expired_written",
    "expired_keys",
    "expired_tickets",
    *WORK,
    *PROBES,
}


class Dispatch(Protocol):
    def dispatch(self, offer: Offer) -> Observation: ...
    def finish(self) -> dict[str, int]: ...


def expected() -> tuple[Offer, ...]:
    """An unpaced control with all six operations and one of each burst probe."""
    plan = Plan(Fraction(25, 9), control_minutes=35, seed=41, jobs=False)
    probes: dict[str, Offer] = {}
    for offer in plan.offers(30):
        if offer.operation in PROBES:
            probes.setdefault(offer.operation, offer)
            if len(probes) == len(PROBES):
                break
    return (*plan.offers(0), *probes.values())


def check(trial: Dispatch, offers: Sequence[Offer]) -> JSON:
    """Check identity, disposition, timing and durable effects before keeping any counters."""
    if tuple(offers) != expected() or Counter(o.operation for o in offers) != {**WORK, **PROBES}:
        raise ValueError("wrong mix")
    elapsed: Counter[str] = Counter()
    seen: Counter[str] = Counter()
    last = 0
    for offer in offers:
        reply = trial.dispatch(offer)
        if not (
            isinstance(reply, Observation)
            and all(
                type(n) is int
                for n in (
                    reply.minute,
                    reply.slot,
                    reply.due_ns,
                    reply.owner,
                    reply.sent_ns,
                    reply.end_ns,
                    reply.status,
                )
            )
            and Offer(reply.minute, reply.slot, reply.due_ns, reply.operation, reply.owner) == offer
            and reply.useful is True
            and reply.retry_after is False
            and 200 <= reply.status < 300
            and last <= reply.sent_ns <= reply.end_ns
        ):
            raise ValueError("wrong or incomplete mixed response")
        elapsed[offer.operation] += reply.end_ns - reply.sent_ns
        seen[offer.operation] += 1
        last = reply.end_ns
    counts = trial.finish()
    if not (
        counts.keys() == COUNTS
        and all(type(v) is int and v >= 0 for v in counts.values())
        and all(counts[op] == n for op, n in seen.items())
        and counts["work"] == sum(WORK.values())
        and counts["probes"] == sum(PROBES.values())
        and counts["engine_start"] == counts["registry_start"] == 200
        and counts["engine_ready"] >= 200 + counts["ready_decisions"]
        and counts["engine_end"]
        >= counts["engine_ready"]
        + counts["decision"]
        + counts["review"]
        + counts["audited_reads"]
        + counts["probe_audited_reads"]
        and counts["registry_ready"] >= 200
        and counts["registry_end"] == counts["registry_ready"] + counts["registry"]
        and counts["audited_reads"] > 0
        and counts["probe_audited_reads"] == 50
    ):
        raise ValueError("inconsistent mixed effects")
    return {
        "format": "mendari.mixed-control/1",
        "qualifying": False,
        "observed_soak": False,
        "counts": counts,
        "responses": {op: {"count": seen[op], "elapsed_ns": elapsed[op]} for op in seen},
    }
