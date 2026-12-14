# SPDX-License-Identifier: Apache-2.0
"""The development mix requires exact dispatch and independent effect evidence."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import Any

import pytest

from tests.support import mixed_control as control
from tests.support.e7_soak import Observation, Offer


class Stub:
    def __init__(self, fault: str = "") -> None:
        self.fault = fault
        self.calls = 0
        self.closed = False
        self.history: Counter[str] = Counter()

    def dispatch(self, offer: Offer) -> Observation:
        self.calls += 1
        self.history[offer.operation] += 1
        observed = Observation(
            offer.minute,
            offer.slot,
            offer.due_ns,
            offer.operation,
            offer.owner,
            10 * self.calls,
            10 * self.calls + 5,
            200,
            True,
        )
        if self.calls == 2 and self.fault:
            wrong: dict[str, Any] = {
                "owner": 100,
                "slot": 0,
                "operation": "made_up",
                "minute": 3,
                "due_ns": -1,
                "useful": False,
                "status": 429,
                "retry_after": True,
                "end_ns": 0,
                "sent_ns": True,
            }
            if self.fault in wrong:
                return replace(observed, **{self.fault: wrong[self.fault]})
        return observed

    def finish(self) -> dict[str, int]:
        self.closed = True
        report = dict(
            self.history,
            work=100,
            probes=4,
            audited_reads=593,
            probe_audited_reads=50,
            ready_decisions=22,
            ready_keys=5,
            ready_holds=1,
            ready_organizations=6,
            engine_start=200,
            registry_start=200,
            engine_ready=230,
            registry_ready=200,
            engine_end=945,
            registry_end=205,
            expired_inputs=12,
            expired_notes=8,
            expired_written=0,
            expired_keys=2,
            expired_tickets=0,
        )
        if self.fault == "false_receipts":
            report["proof"] -= 1
        if self.fault == "replaced_cut":
            report["engine_start"] = 201
        if self.fault == "no_progress":
            report["registry_end"] = report["registry_ready"]
        if self.fault == "unexpected":
            report["other"] = 0
        if self.fault == "boolean":
            report["ready_holds"] = True
        return report


def test_only_the_declared_mix_can_produce_a_control_result() -> None:
    observed = Stub()
    offers = control.expected()
    report = control.check(observed, offers)
    assert observed.closed and observed.calls == len(offers) == 104
    assert report["counts"]["decision"] == 60 and report["counts"]["probes"] == 4
    assert report["observed_soak"] is report["qualifying"] is False
    assert sum(cell["count"] for cell in report["responses"].values()) == 104
    assert all(cell["elapsed_ns"] == 5 * cell["count"] for cell in report["responses"].values())
    for changed in (offers[:-1], (*offers[:-1], offers[0]), (*offers, offers[0])):
        refused = Stub()
        with pytest.raises(ValueError):
            control.check(refused, changed)
        assert refused.calls == 0


@pytest.mark.parametrize(
    "fault",
    [
        "owner",
        "slot",
        "operation",
        "minute",
        "due_ns",
        "useful",
        "status",
        "retry_after",
        "end_ns",
        "sent_ns",
        "false_receipts",
        "replaced_cut",
        "no_progress",
        "unexpected",
        "boolean",
    ],
)
def test_reject_misattributed_work_even_if_all_requests_finished(fault: str) -> None:
    with pytest.raises(ValueError):
        control.check(Stub(fault), control.expected())
