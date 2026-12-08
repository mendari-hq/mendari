# SPDX-License-Identifier: Apache-2.0
"""The retry contract's protocol as an explicit-state model (ADR-0037, phase 1).

**What it is.** A small transition system of the protocol a keyed request follows (section 2)
beside the stops (section 1), and a check of *every* interleaving of it from its start state,
breadth first, each state seen once. It settles ADR-0031's deferred formal model: a model in
Python, checked here, and bound to the code by the simulator's traces (`check_trace`), as
`notes/engineering.md` asks of a model that gates CI. No TLA+, which would need Java in CI.

**What is modelled.** Three claimants of one key (so two takeovers), a request of two parts
(two chained writes), each claimant's lease, one crash (of any claimant, at any step), and one
hold, set and lifted at any moment. A claimant:

1. *reserves* the key: it makes the key's row (generation 1), or, where the row's lease lapsed
   or the row was `released` or `partial`, takes it over (the next generation); a live lease
   is `409` and the claimant stops; a `done` row is replayed and it stops;
2. for each part, *reads the stops* (a hint, as `Decision.decide` reads them early), then
   *writes* the part under the chain's lock: the write is *fenced* (its generation must still
   be the row's, or it writes nothing and stops), a part already committed is *met* (answered
   as recorded), and a write that would automate checks the hold *under the lock*: one it was
   not decided under is a moved stop, and the part is rebuilt, capped, and written so;
3. *completes* the row (`done`), fenced the same way.

The environment can let a live lease lapse at any moment (time is not modelled otherwise), set
the hold once and lift it once.

**What every state must hold** (`INVARIANTS`):

- *one commit per part*: no part is written twice, whoever writes it;
- *no automated write past a stop*: a part written automated was written while no hold was in
  force;
- *a fenced claimant writes no chained row*: each write is by the row's owner, at the row's
  generation, at that moment.

**Faults it can be given** (`Faults`): the fence removed, the check of a moved stop under the
lock removed (the write trusts its early read: the four hold faults of 0.3.0, and planted fault
PF-9), and a met part written again. Each is found by the same search, which is what shows the
search checks something.

**Bound to the code.** `check_trace` reads a chain's events as the model's transitions (a hold,
a lift, a write) and holds each to the transition relation: a write is a transition the model
allows only where its stops allow it. Until phase 2 adds keys, the trace holds phase 1's
events only: holds, lifts and writes (a decision's record, an action released on a decision's
own word); the keyed transitions (claims, generations) are checked once the code makes them."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

CLAIMANTS = 3
PARTS = 2


@dataclass(frozen=True)
class Faults:
    """What the model is given wrong, to show that the search finds it."""

    no_fence: bool = False
    no_stop_check: bool = False
    rewrite_met: bool = False


NONE = Faults()  # the protocol as written


@dataclass(frozen=True)
class Row:
    """The key's row: its generation, its owner, its state, and whether its lease lapsed."""

    generation: int
    owner: int
    state: str  # "claimed", "released", "partial", "done"
    lapsed: bool = False


@dataclass(frozen=True)
class Claimant:
    """Where a claimant is: `step` (0 reserve, 1 + 2 * part read, 2 + 2 * part write, then
    complete), the generation it holds, what it read of the hold for the part it is on, and
    whether it is stopped (done, refused, fenced or crashed)."""

    step: int = 0
    generation: int = 0
    read_hold: bool = False
    stopped: bool = False


@dataclass(frozen=True)
class Write:
    """A part written: by whom, at which generation, the row's at that moment, automated or
    capped, and whether a hold was in force."""

    part: int
    claimant: int
    generation: int
    row_generation: int
    owner: int
    automated: bool
    held: bool


@dataclass(frozen=True)
class State:
    row: Row | None
    claimants: tuple[Claimant, ...]
    hold: bool  # in force
    holds: int  # set so far (at most one)
    lifts: int  # lifted so far (at most one)
    crashes: int  # at most one
    writes: tuple[Write, ...]


def start() -> State:
    return State(None, tuple(Claimant() for _ in range(CLAIMANTS)), False, 0, 0, 0, ())


COMPLETE = 1 + 2 * PARTS  # the step that completes the row


def _with(state: State, n: int, claimant: Claimant, **changes: Any) -> State:
    claimants = list(state.claimants)
    claimants[n] = claimant
    return replace(state, claimants=tuple(claimants), **changes)


def _fenced(state: State, n: int, faults: Faults) -> bool:
    """Whether claimant `n`'s write is refused by the key's fence: its generation is no longer
    the row's (or the row is no longer its own)."""
    if faults.no_fence:
        return False
    row, me = state.row, state.claimants[n]
    return row is None or row.generation != me.generation or row.owner != n


def successors(state: State, faults: Faults = NONE) -> Iterator[tuple[str, State]]:
    """Each transition enabled in `state`, named, and the state it leads to."""
    # The environment: a lease lapses, a hold is set, a hold is lifted.
    row = state.row
    if row is not None and row.state == "claimed" and not row.lapsed:
        yield "lapse", replace(state, row=replace(row, lapsed=True))
    if not state.hold and state.holds == 0:
        yield "hold", replace(state, hold=True, holds=1)
    if state.hold and state.lifts == 0:
        yield "lift", replace(state, hold=False, lifts=1)
    for n, me in enumerate(state.claimants):
        if me.stopped:
            continue
        if state.crashes == 0:
            yield f"crash {n}", _with(state, n, replace(me, stopped=True), crashes=1)
        if me.step == 0:
            yield from _reserve(state, n)
        elif me.step < COMPLETE and me.step % 2 == 1:
            # Read the stops early, as a hint.
            yield f"read {n}", _with(state, n, replace(me, step=me.step + 1, read_hold=state.hold))
        elif me.step < COMPLETE:
            yield from _write(state, n, (me.step - 2) // 2, faults)
        else:
            if _fenced(state, n, faults):
                yield f"fenced {n}", _with(state, n, replace(me, stopped=True))
                continue
            assert state.row is not None
            done = replace(state.row, state="done", lapsed=False)
            yield f"complete {n}", _with(state, n, replace(me, stopped=True), row=done)


def _reserve(state: State, n: int) -> Iterator[tuple[str, State]]:
    me, row = state.claimants[n], state.row
    if row is None:
        made = Row(generation=1, owner=n, state="claimed")
        yield f"claim {n}", _with(state, n, replace(me, step=1, generation=1), row=made)
    elif row.state == "done":
        yield f"replay {n}", _with(state, n, replace(me, stopped=True))
    elif row.state == "claimed" and not row.lapsed:
        yield f"busy {n}", _with(state, n, replace(me, stopped=True))  # 409
    else:
        taken = Row(generation=row.generation + 1, owner=n, state="claimed")
        claimant = replace(me, step=1, generation=taken.generation)
        yield f"take over {n}", _with(state, n, claimant, row=taken)


def _write(state: State, n: int, part: int, faults: Faults) -> Iterator[tuple[str, State]]:
    me = state.claimants[n]
    if _fenced(state, n, faults):
        yield f"fenced {n}", _with(state, n, replace(me, stopped=True))
        return
    assert state.row is not None
    met = any(write.part == part for write in state.writes)
    if met and not faults.rewrite_met:
        # The part's earlier commit, met: answered as recorded, nothing written again.
        yield f"met {n} {part}", _with(state, n, replace(me, step=me.step + 1))
        return
    # Decided on its early read: automated unless it read a hold. Under the lock, a hold it was
    # not decided under is a moved stop: the part is rebuilt, capped.
    automated = not me.read_hold
    if automated and state.hold and not faults.no_stop_check:
        automated = False
    write = Write(
        part=part,
        claimant=n,
        generation=me.generation,
        row_generation=state.row.generation,
        owner=state.row.owner,
        automated=automated,
        held=state.hold,
    )
    yield (
        f"write {n} {part}",
        _with(state, n, replace(me, step=me.step + 1), writes=(*state.writes, write)),
    )


def _one_commit_per_part(state: State) -> str | None:
    parts = [write.part for write in state.writes]
    return None if len(parts) == len(set(parts)) else "a part was written twice"


def _no_automated_write_past_a_stop(state: State) -> str | None:
    if any(write.automated and write.held for write in state.writes):
        return "a part was written automated while a hold was in force"
    return None


def _no_fenced_write(state: State) -> str | None:
    for write in state.writes:
        if write.generation != write.row_generation or write.claimant != write.owner:
            return "a fenced claimant wrote a chained row"
    return None


INVARIANTS = (_one_commit_per_part, _no_automated_write_past_a_stop, _no_fenced_write)


@dataclass(frozen=True)
class Checked:
    """What a search found: how many states it reached, how many transitions it took, and the
    first violation with the path to it (None: every invariant held in every state)."""

    states: int
    transitions: int
    violation: str | None
    path: tuple[str, ...]


def check(faults: Faults = NONE, *, limit: int = 2_000_000) -> Checked:
    """Every interleaving from the start, breadth first: each reachable state once, each held to
    every invariant. The first state that breaks one ends the search, with the shortest path to
    it."""
    first = start()
    seen: dict[State, tuple[State | None, str]] = {first: (None, "")}
    queue = deque([first])
    transitions = 0
    while queue:
        state = queue.popleft()
        for invariant in INVARIANTS:
            broken = invariant(state)
            if broken is not None:
                return Checked(len(seen), transitions, broken, _path(seen, state))
        for name, following in successors(state, faults):
            transitions += 1
            if following not in seen:
                if len(seen) >= limit:
                    raise RuntimeError(f"the model has more than {limit:,} states")
                seen[following] = (state, name)
                queue.append(following)
    return Checked(len(seen), transitions, None, ())


def _path(seen: Mapping[State, tuple[State | None, str]], state: State) -> tuple[str, ...]:
    steps: list[str] = []
    at: State | None = state
    while at is not None:
        before, name = seen[at]
        if before is not None:
            steps.append(name)
        at = before
    return tuple(reversed(steps))


# -- the code's traces, against the transition relation ------------------------------------------


# The effects an action released on a decision's own word can have (what a hold stops).
_GATED = ("write", "contact", "order")


def check_trace(
    events: Sequence[Mapping[str, Any]], decisions: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """A chain's events read as the model's transitions, each held to the relation: what was not
    a transition the model allows, by its event's place (empty: the trace is one the model
    makes). Phase 1's events: `automation.held` (the hold), `automation.lifted` (the lift), and
    writes: a `decision.created` (automated where the decision's outcome is AUTO) and an
    `action.proposed` released `automated`. A write is allowed automated only where no hold
    that covers it is in force; a decision is written once. A keyed claim, its generation and
    its fence join once phase 2 chains them."""
    holds: dict[str, Mapping[str, Any]] = {}
    written: set[str] = set()
    refused: list[str] = []
    for event in events:
        kind, payload = event["event"], event["payload"]
        at = f"{event.get('seq')} {kind} {event['decision_id']}"
        if kind == "automation.held":
            if payload["id"] in holds:
                refused.append(f"{at}: the hold was set twice")
            holds[payload["id"]] = payload
            continue
        if kind == "automation.lifted":
            if holds.pop(payload["id"], None) is None:
                refused.append(f"{at}: no such hold in force to lift")
            continue
        if kind not in ("decision.created", "action.proposed"):
            continue
        row = decisions.get(str(event["decision_id"]))
        if row is None:
            refused.append(f"{at}: a write of no decision")
            continue
        if kind == "decision.created":
            if event["decision_id"] in written:
                refused.append(f"{at}: a decision written twice")
            written.add(str(event["decision_id"]))
            automated = row.get("outcome") == "AUTO"
        else:
            automated = (
                payload.get("disposition") == "released"
                and payload.get("reason") == "automated"
                and payload.get("effect") in _GATED
            )
        covering = [
            hold
            for hold in holds.values()
            if all(hold.get(k) in (None, row.get(k)) for k in ("org", "agent_id", "agent_digest"))
        ]
        if automated and covering:
            refused.append(f"{at}: written automated while a hold was in force")
    return refused
