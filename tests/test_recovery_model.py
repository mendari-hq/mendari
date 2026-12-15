# SPDX-License-Identifier: Apache-2.0
"""ADR-0040's recovery protocol, checked in every interleaving (the E6 plan, phase 4).

`tests/sim/recovery_model.py` is the model: a keeper with its fencing tokens, two writers of one
request, a journal, a target, a backup taken anywhere and two controllers, each of which recovers
once. Here: its invariants hold in every reachable state of each program; each fault it can be
given breaks the invariant it should, on one path that is the same in every run; and the states it
leaves out as alike are alike. Nothing is bound to code: the protocol is Proposed, not built."""

from __future__ import annotations

import time
from dataclasses import fields

import pytest

from tests.sim import recovery_model
from tests.sim.recovery_model import (
    ERASE,
    GRANT,
    INVARIANTS,
    PROGRAMS,
    RECEIVERS,
    STARTS,
    Faults,
    Program,
    State,
    canonical,
    check,
    start,
    successors,
)
from tests.support.timing import time_bound


@pytest.mark.parametrize(
    ("program", "states"),
    [(PROGRAMS[0], 325_546), (PROGRAMS[1], 207_614), (PROGRAMS[2], 98_912)],
    ids=["two parts", "an erasure and a start", "a grant and an erasure"],
)
def test_every_interleaving_holds_the_invariants(program: Program, states: int) -> None:
    began = time.monotonic()
    checked = check(program)
    assert time.monotonic() - began < time_bound(120)  # 11 s at load 24 for the largest
    assert checked.violation is None, checked.path
    # The whole space, two recoveries one after the other included: a search that stopped early,
    # or a step that could never be taken, would reach another number.
    assert checked.states == states
    assert checked.recoveries == 2


WRITES = [
    "writer 1 takes the lease",
    "writer 1 tells the journal",
    "writer 1 tells the database",
    "writer 1 tells the target",
]


def recovers(token: int) -> list[str]:
    return [
        f"controller {token} {step}"
        for step in (
            "takes the lease",
            "tells the database",
            "tells the target",
            "seals the journal",
            "restores",
            "reconciles",
            "hands back",
        )
    ]


def takes_over(token: int) -> list[str]:
    return [line.replace("writer 1", f"writer {token}") for line in WRITES]


STARTED = ["prepares start 0", "commits start 0", "is given a permit", "releases start 0"]
TWICE = "a start had two effects"
REVIVED = "an erased item came back"
UNSPENT = "a start was unspent by a restore"


def by(writer: int, *steps: str) -> list[str]:
    return [f"writer {writer} {step}" for step in steps]


@pytest.mark.parametrize(
    ("fault", "program", "broken", "path"),
    [
        pytest.param(
            "no_preparation",
            (ERASE, STARTS[0]),
            REVIVED,
            [*WRITES, *by(1, "prepares nothing for erase", "commits erase"), *recovers(2)],
            id="preparation suppressed",
        ),
        pytest.param(
            "no_preparation",
            STARTS,
            TWICE,
            [
                *WRITES,
                *by(1, "prepares nothing for start 0", *STARTED[1:]),
                *recovers(2),
                *takes_over(4),
                *by(4, "prepares nothing for start 0", *STARTED[1:]),
            ],
            id="preparation suppressed before a start",
        ),
        pytest.param(
            "no_witness",
            STARTS,
            TWICE,
            [
                *WRITES,
                *by(1, *STARTED[:3]),
                "writer 2 takes the lease",
                *by(1, "releases start 0"),
                *takes_over(2)[1:],
                *by(2, *STARTED),
            ],
            id="a witness dropped",
        ),
        pytest.param(
            "replayed_start",
            STARTS,
            TWICE,
            [
                *WRITES,
                *by(1, *STARTED[:3]),
                "writer 2 takes the lease",
                *by(1, "releases start 0"),
                *takes_over(2)[1:],
                *by(2, "finds start 0 committed", *STARTED[2:]),
            ],
            id="a replayed start accepted",
        ),
        pytest.param(
            "stale_tail",
            (ERASE, STARTS[0]),
            REVIVED,
            [*WRITES, recovers(2)[0], *by(1, "prepares erase"), *recovers(2)[1:]],
            id="a stale tail trusted",
        ),
        pytest.param(
            "grant_inferred",
            (GRANT, ERASE),
            "a grant was inferred from an intent",
            [*WRITES, *by(1, "prepares grant"), *recovers(2)[:-1]],
            id="a grant processed during a restore",
        ),
        pytest.param(
            "erasure_revived",
            (ERASE, STARTS[0]),
            REVIVED,
            [*WRITES, *by(1, "prepares erase"), *recovers(2)],
            id="an erased item revived",
        ),
        pytest.param(
            "unproven_reopened",
            STARTS,
            UNSPENT,
            [*WRITES, *by(1, "prepares start 0"), *recovers(2)],
            id="an unproven start reopened",
        ),
        pytest.param(
            "denials_forgotten",
            STARTS,
            UNSPENT,
            [*WRITES, *by(1, "prepares start 0"), *recovers(2), *recovers(4)],
            id="a second recovery forgets the first",
        ),
        pytest.param(
            "journal_unfenced",
            STARTS,
            "the journal accepted a stale token",
            [
                WRITES[0],
                "writer 2 takes the lease",
                *WRITES[1:],
                "writer 2 tells the journal",
                *by(1, "prepares start 0"),
            ],
            id="a stale token accepted by the journal",
        ),
        pytest.param(
            "database_unfenced",
            STARTS,
            "the database accepted a stale token",
            [
                recovers(1)[0],
                recovers(2)[0],
                *recovers(1)[1:4],
                recovers(2)[1],
                recovers(1)[4],
            ],
            id="a stale token accepted by the database",
        ),
        pytest.param(
            "target_unfenced",
            STARTS,
            "the target accepted a stale token",
            [*WRITES, *by(1, *STARTED[:3]), *recovers(2)[:3], *by(1, STARTED[3])],
            id="a stale token accepted by the target",
        ),
        pytest.param(
            "seal_ignored",
            STARTS,
            "an intent was accepted after the seal",
            [*WRITES, *recovers(2)[:4], *by(1, "prepares start 0")],
            id="an append after the seal",
        ),
    ],
)
def test_each_fault_is_found_on_its_path(
    fault: str, program: Program, broken: str, path: list[str]
) -> None:
    """The shortest counterexample, whole: the same in every run, whatever the hashes' seed."""
    checked = check(program, Faults(**{fault: True}))
    assert checked.violation == broken
    assert list(checked.path) == path


def test_every_fault_and_every_invariant_is_exercised() -> None:
    marks = test_each_fault_is_found_on_its_path.pytestmark  # type: ignore[attr-defined]
    rows = [case.values for case in marks[0].args[1]]
    assert {row[0] for row in rows} == {field.name for field in fields(Faults)}
    stale = {row[2] for row in rows if "stale token" in row[2]}
    assert stale == {f"the {receiver} accepted a stale token" for receiver in RECEIVERS}
    assert len({row[2] for row in rows} - stale) == len(INVARIANTS) - 1


@pytest.mark.parametrize("receiver", range(len(RECEIVERS)), ids=RECEIVERS)
def test_a_receiver_that_checks_no_token_is_found_by_what_it_took(
    receiver: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no fault given and its check taken out: the invariant does not rest on the check."""
    checks = recovery_model._accepts

    def unchecked(state: State, at: int, token: int, faults: Faults) -> bool:
        return at == receiver or checks(state, at, token, faults)

    monkeypatch.setattr(recovery_model, "_accepts", unchecked)
    assert check(STARTS).violation == f"the {RECEIVERS[receiver]} accepted a stale token"


def reached(program: Program, faults: Faults, *, reduced: bool) -> set[State]:
    seen, waiting = {start()}, [start()]
    while waiting:
        for _, found in successors(waiting.pop(), program, faults):
            state = canonical(found) if reduced else found
            if state not in seen:
                seen.add(state)
                waiting.append(state)
    return seen


@pytest.mark.parametrize(
    ("fault", "program"),
    [
        (None, STARTS[:1]),
        ("no_witness", STARTS[:1]),
        ("stale_tail", (ERASE,)),
        ("database_unfenced", (GRANT,)),
    ],
)
def test_the_states_left_out_are_alike(fault: str | None, program: Program) -> None:
    """The search keeps one state of those no later step tells apart (`canonical`). On a program
    of one operation every state is searched instead: each is like one that was kept, none is
    missing, and the same invariants break."""
    faults = Faults() if fault is None else Faults(**{fault: True})
    whole, kept = reached(program, faults, reduced=False), reached(program, faults, reduced=True)
    assert len(whole) > 2 * len(kept)
    assert {canonical(state) for state in whole} == kept

    def broken(states: set[State]) -> set[str]:
        return {said for state in states for rule in INVARIANTS if (said := rule(state))}

    assert broken(whole) == broken(kept)
    assert bool(broken(whole)) == (fault is not None)
