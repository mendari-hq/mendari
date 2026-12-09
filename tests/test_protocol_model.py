# SPDX-License-Identifier: Apache-2.0
"""The retry contract's protocol, checked in every interleaving (ADR-0037, phase 1).

`tests/sim/protocol_model.py` is the model: three claimants of one key, a request of two parts,
a lease each, one crash, a hold set and lifted, every interleaving of them searched breadth
first. Here: the model holds its three invariants in every reachable state; each fault it can
be given (the fence removed, the check of a moved stop removed, a met part written again)
breaks the invariant it should, on the shortest path the search finds, which is what shows the
search checks something; and the code's own chains, from the simulator's runs of holds beside
decisions and actions, are traces the model's transition relation allows."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from tests.sim.protocol_model import CLAIMANTS, PARTS, Faults, check, check_trace
from tests.sim.review_machine import versions
from tests.sim.simulator import run_on
from tests.support.timing import time_bound


def test_every_interleaving_holds_the_three_invariants() -> None:
    began = time.monotonic()
    checked = check()
    assert time.monotonic() - began < time_bound(120)  # about 4 s at load 3: 342,255 states
    assert checked.violation is None, checked.path
    assert (CLAIMANTS, PARTS) == (3, 2)
    # The whole space, not a corner of it: a search that stopped early would reach far fewer.
    assert checked.states > 300_000
    assert checked.transitions > checked.states


@pytest.mark.parametrize(
    ("faults", "broken", "steps"),
    [
        (Faults(no_fence=True), "a fenced claimant wrote a chained row", "take over"),
        (
            Faults(no_stop_check=True),
            "a part was written automated while a hold was in force",
            "hold",
        ),
        (Faults(rewrite_met=True), "a part was written twice", "take over"),
    ],
    ids=["no fence", "no stop check", "a met part written again"],
)
def test_each_fault_breaks_its_invariant(faults: Faults, broken: str, steps: str) -> None:
    checked = check(faults)
    assert checked.violation == broken
    assert any(step.startswith(steps) for step in checked.path), checked.path
    assert checked.path[-1].startswith("write")  # found at the write that breaks it


def test_a_moved_stop_is_found_on_the_shortest_path() -> None:
    """Without the check under the lock, the shortest counterexample is the 0.3.0 window: a
    claimant reads no hold, the hold is set, the claimant writes automated."""
    assert check(Faults(no_stop_check=True)).path == ("claim 0", "read 0", "hold", "write 0 0")


# -- the code's traces ---------------------------------------------------------------------------


EVENTS = [
    {"seq": 1, "event": "automation.held", "decision_id": "hold:h1", "payload": {"id": "h1"}},
    {"seq": 2, "event": "decision.created", "decision_id": "d1", "payload": {}},
    {"seq": 3, "event": "automation.lifted", "decision_id": "hold:h1", "payload": {"id": "h1"}},
    {"seq": 4, "event": "decision.created", "decision_id": "d2", "payload": {}},
]


def test_a_trace_is_held_to_the_relation() -> None:
    capped = {"outcome": "HUMAN_REVIEW", "org": None, "agent_id": "x/y", "agent_digest": "v1"}
    auto = {**capped, "outcome": "AUTO"}
    assert check_trace(EVENTS, {"d1": capped, "d2": auto}) == []
    assert check_trace(EVENTS, {"d1": auto, "d2": auto}) == [
        "2 decision.created d1: written automated while a hold was in force"
    ]
    assert check_trace([*EVENTS, EVENTS[1]], {"d1": capped, "d2": auto}) == [
        "2 decision.created d1: a decision written twice"
    ]
    assert check_trace(EVENTS[2:3], {}) == [
        "3 automation.lifted hold:h1: no such hold in force to lift"
    ]


@pytest.fixture(scope="module")
def folders(tmp_path_factory: pytest.TempPathFactory) -> list[Path]:
    return [made.agent.root for made in versions(tmp_path_factory.mktemp("agents"))]


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
@pytest.mark.parametrize(
    ("plan", "seed"),
    [("decide beside holds", 0), ("ask beside holds", 3), ("two instances", 24)],
)
def test_the_simulators_chains_are_traces_of_the_model(
    kind: str, plan: str, seed: int, folders: list[Path], tmp_path: Path
) -> None:
    """The model bound to the code: each chain the simulator makes, holds set and lifted beside
    decisions and actions, is a sequence of transitions the model allows."""
    run = run_on(kind, tmp_path, folders, seed, plan)
    assert any(event["event"] == "automation.held" for event in run.events)
    assert check_trace(run.events, run.rows) == []
