# SPDX-License-Identifier: Apache-2.0
"""The two-worker experiment's independent offer ledger. No per-request data in reports."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tests.support import load_job as job

ROUTE_HEADER = "x-load-route"
# The reference patterns specify individual offers independently of worker_for's pair math.
# Columns are busy (including strangers) and sparse. Each client starts with K.
PATTERNS = {
    "balanced": ("0011", "0011"),
    "skewed": ("00000011", "11111100"),
    "same-skew": ("00000011", "00000011"),
    "segregated": ("0", "1"),
}


@dataclass(frozen=True)
class Trial:
    routing: str
    mirror: bool = False
    observe: bool = False
    score: bool = False
    wire: bool = False

    @property
    def controlled(self) -> bool:
        return self.routing != "natural"


def confirm(a: job.Answer, header: str | None) -> None:
    """Accept only the server's worker index, key presence and mixed-tenant bit."""
    a.confirmed_worker = a.confirmed_keyed = a.mixed = None
    if (
        header
        and len(header) == 3
        and header[0] in "01"
        and header[1] in "KU"
        and header[2] in "01"
    ):
        a.confirmed_worker = int(header[0])
        a.confirmed_keyed = header[1] == "K"
        a.mixed = header[2] == "1"


@dataclass(frozen=True)
class Plan:
    """One constant-rate stream, including the unmeasured parts on either side of a stop."""

    start: float
    end: float
    rate: float
    clients: int

    def due(self, client: int) -> Iterator[float]:
        # Reconstruct from the requested rate, not Offer, its queue, or any received answer.
        first = self.start + client / self.rate
        n = 0
        while (at := first + n / (self.rate / self.clients)) < self.end:
            yield at
            n += 1


def intended_worker(trial: Trial, org: str, n: int) -> int | None:
    from tests.support import load_job as job

    if not trial.controlled:
        return None
    pattern = PATTERNS[trial.routing][int(org == job.ORG_B)]
    return int(pattern[n % len(pattern)]) ^ trial.mirror


def _composition(pairs: Iterator[tuple[int | None, bool | None]]) -> dict[str, dict[str, int]]:
    counts = Counter(pairs)
    return {str(w): {"keyed": counts[(w, True)], "unkeyed": counts[(w, False)]} for w in range(2)}


def _coverage(
    planned: list[float], received: dict[int, job.Answer], start: float, end: float
) -> dict[str, Any]:
    from tests.support import load_job as job

    due = [n for n, at in enumerate(planned) if start <= at < end]
    sent = [n for n, a in received.items() if start <= a.sent < end]
    lag = {n: round((a.sent - planned[n]) * 1e9) for n, a in received.items()}
    due_lag = [lag[n] for n in due if n in received]
    sent_lag = [lag[n] for n in sent]
    timely = sum(
        n in received and start <= received[n].sent < end and 0 <= lag[n] <= job.CLIENT_LAG_S * 1e9
        for n in due
    )
    return {
        "due": len(due),
        "sent": len(sent),
        "missing": len(due) - len(due_lag),
        "timely": timely,
        "carry_in": sum(planned[n] < start for n in sent),
        "sent_after": sum(n in received and received[n].sent >= end for n in due),
        "due_lag_p99_ms": job.percentile(due_lag, 0.99) / 1e6 if due_lag else None,
        "sent_lag_p99_ms": job.percentile(sent_lag, 0.99) / 1e6 if sent_lag else None,
    }


def audit_stream(
    org: str,
    plan: Plan,
    rows: Sequence[job.Answer],
    phases: dict[str, tuple[float, float]],
    trial: Trial,
    failures: list[str],
) -> tuple[dict[str, Any], set[int]]:
    """Check the entire schedule once, then judge punctuality per client and phase.

    A duplicate cannot buy a second success, even with a different recorded decision.
    A late, correctly routed answer still confirms delivery of its logical offer.
    """
    from tests.support import load_job as job

    planned = [list(plan.due(c)) for c in range(plan.clients)]
    received: list[dict[int, job.Answer]] = [{} for _ in planned]
    counts = Counter(planned=sum(map(len, planned)), confirmed=0, duplicates=0, unexpected=0)
    for a in sorted(rows, key=lambda a: a.sent):
        c, n = a.client, a.ordinal
        if not (0 <= c < plan.clients and 0 <= n < len(planned[c])):
            counts["unexpected"] += 1
            continue
        if n in received[c]:
            counts["duplicates"] += 1
            continue
        received[c][n] = a
        due = planned[c][n]
        keyed = n % 2 == 0
        expected = intended_worker(trial, org, n) if trial.controlled else a.worker
        wrong = {
            "wrong_stream": a.org != org or a.intended != due,
            "wrong_key": a.keyed != keyed or a.confirmed_keyed is not keyed,
            "wrong_worker": expected not in (0, 1)
            or a.worker != expected
            or a.confirmed_worker != expected,
            "unprimed": trial.controlled and a.mixed is not True,
            "early": round((a.sent - due) * 1e9) < 0,
        }
        counts.update(k for k, bad in wrong.items() if bad)
        counts["confirmed"] += int(not any(wrong.values()))
    counts["missing"] = counts["planned"] - sum(map(len, received))
    if counts["planned"] != counts["confirmed"] or counts["unexpected"] or counts["duplicates"]:
        failures.append(f"{org} harness: offers or measured routing differ from the plan")

    clients: dict[str, Any] = {}
    for c, times in enumerate(planned):
        clients[str(c)] = {}
        for phase, (start, end) in phases.items():
            row = _coverage(times, received[c], start, end)
            clients[str(c)][phase] = row
            if (
                not row["timely"]
                or row["timely"] < job.SENT_SHARE * row["due"]
                or max(row["due_lag_p99_ms"], row["sent_lag_p99_ms"]) > job.CLIENT_LAG_S * 1000
            ):
                failures.append(f"{phase} {org} client {c} harness: empty, late or under-driven")
    bounds = list(phases.values())
    intervals = {
        "warm": (float("-inf"), bounds[0][0]),
        "drain": (bounds[-1][1], float("inf")),
    }
    if "beside" in phases and "stopped" in phases:
        intervals["gap"] = (phases["beside"][1], phases["stopped"][0])
    outside = {
        name: {
            "due": sum(start <= at < end for times in planned for at in times),
            "sent": sum(start <= a.sent < end for a in rows),
            "finished": sum(start <= a.sent + a.took < end for a in rows),
        }
        for name, (start, end) in intervals.items()
    }
    unique = {id(a) for group in received for a in group.values()}
    return {
        **counts,
        "clients": clients,
        "outside": outside,
        "expected_by_worker": _composition(
            (intended_worker(trial, org, n), n % 2 == 0)
            for times in planned
            for n in range(len(times))
        )
        if trial.controlled
        else None,
        "observed_by_worker": _composition((a.confirmed_worker, a.confirmed_keyed) for a in rows),
    }, unique
