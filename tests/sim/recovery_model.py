# SPDX-License-Identifier: Apache-2.0
"""The recovery protocol of ADR-0040 as an explicit-state model (the E6 plan, phase 4).

**What it is.** A small transition system of the keeper, its fencing tokens, the recovery journal
and a restore, and a check of *every* interleaving of it from its start, breadth first, each state
seen once, as `tests/sim/protocol_model.py` is for the retry contract. The protocol is Proposed and
none of it is built: this checks the design, and nothing binds it to code yet.

**What is modelled.**

- The **keeper**: one owner at a time (a writer or a recovering controller), a mode (`closed`,
  `serving`, `recovering`) and a token that only grows. A lease can lapse at any moment, so another
  can take over at any moment, at the next token; until one does, the owner is still given permits,
  which is more than a lapsed lease allows.
- The **receivers**: the database and the effects' target each keep the highest token they were
  told, and refuse a lower one. The journal does too, and refuses any append once its generation
  is sealed. A new owner tells each receiver in turn, and does nothing else first; until it has, an
  earlier owner's writes are still accepted there.
- Two **writers** running the same request, so that each can resume the other's. Its operations are
  the two parts of one action's work (`start 0`, `start 1`), an `erase` and a `grant`, in the order
  of a `Program`. Each is prepared (its intent in the journal, under a fresh operation id),
  committed (with its witness, in one transaction) and, for a start, released: the keeper issues a
  single-use permit, and the target consumes it with its operation id. An erasure is acknowledged
  once committed. A writer that finds a witness asks for that operation's release again; one that
  finds an intent with no witness knows the attempt aborted (it fenced it first) and prepares anew.
- Two **controllers**, each of which recovers once: the second takes over from the first, or runs a
  second recovery after it. A controller fences, seals the journal's generation, restores the
  backup, applies what the sealed journal and the denials already carried say, and hands back under
  a new generation. One paused anywhere is a stale one when it goes on.
- The **backup**: taken at any moment the database serves, so a restore's cut is anywhere before.

A crash is not a step of its own: a writer or a controller that never moves again is one
interleaving of every state, since nothing waits for it.

**What every state must hold** (`INVARIANTS`): at most one accepted effect for each start, whatever
its operation id; nothing positive (a grant, a release) that was never committed; no stale token
accepted by a receiver (seen where its append, write or effect happens, apart from its own check of
the token, so that a receiver that checked nothing is found); no intent accepted under a sealed
generation; every start a sealed journal holds still spent after the restore, proven or not; and
every erasure such a journal holds, or that was ever acknowledged, in force whenever the database
serves.

**What is left out.** Step 4 of the ADR, *Confirm*: no `committed` result is appended to the
journal, and a writer asks the keeper for its permit right after its commit, so the rule that a
permission, or an erasure's success, waits for that confirmation is not checked here. Nor does any
state test that a restore keeps the restrictions the restored copy itself holds: the journal or the
denials carried always hold them too, so only those are shown to survive. Also two lanes, batches,
signatures and key epochs; a receiver that cannot check a token (ADR-0040 leaves it unsupported);
settlement of an unknown outcome, which changes no authority; a clock (a lease lapses at any moment
instead); and more than two writers, two controllers or three leases of the writers. A target
consumes its permit in one step with its effect."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, NamedTuple

STARTS = ("start 0", "start 1")
ERASE, GRANT = "erase", "grant"
Program = tuple[str, ...]
# The requests checked, each over every interleaving: the two parts alone, and each restriction or
# grant beside a start.
PROGRAMS: tuple[Program, ...] = (STARTS, (ERASE, STARTS[0]), (GRANT, ERASE))

JOURNAL, DATABASE, TARGET = 0, 1, 2
RECEIVERS = ("journal", "database", "target")
CLOSED, SERVING, RECOVERING = "closed", "serving", "recovering"
IDLE = "idle"  # an actor that has not begun, or is done or refused
LEASES = 3  # how often a writer takes the lease, the two together


@dataclass(frozen=True)
class Faults:
    """What the model is given wrong, to show that the search finds it."""

    no_preparation: bool = False  # a commit with no intent before it
    no_witness: bool = False  # a commit that leaves no witness
    replayed_start: bool = False  # the target consumes an operation id twice
    stale_tail: bool = False  # recovery trusts the journal as read before the seal
    grant_inferred: bool = False  # recovery applies a grant from its intent
    erasure_revived: bool = False  # recovery leaves out the erasures
    unproven_reopened: bool = False  # recovery takes a start with no witness for an abort
    denials_forgotten: bool = False  # a second recovery reads the last generation alone
    journal_unfenced: bool = False  # it accepts a lower token than it was told
    database_unfenced: bool = False  # likewise
    target_unfenced: bool = False  # likewise
    seal_ignored: bool = False  # the journal's seal closes nothing


NONE = Faults()  # the protocol as written


class Database(NamedTuple):
    """Committed state: the witnesses (an operation and its id), the starts recovery denies, and
    whether the item is erased and the grant given."""

    witnesses: frozenset[tuple[str, int]]
    spent: frozenset[str]
    erased: bool
    granted: bool


class Actor(NamedTuple):
    """A writer or a controller: its token, its next step, and the operation it is on. `tail` is
    what a controller read of the journal when it took the lease (kept only where a fault has it
    trusted)."""

    token: int = 0
    step: str = IDLE
    at: int = 0  # the operation, in the program's order
    ident: int = 0  # the operation's id
    used: bool = False  # a controller recovers once
    tail: frozenset[str] | None = None


class History(NamedTuple):
    """What happened, for the invariants: no step reads it."""

    effects: tuple[int, int]  # accepted by the target, for each start
    committed: frozenset[str]
    acknowledged: bool  # the erasure
    sealed: frozenset[str]  # the operations every sealed generation held
    stale: str | None  # the receiver that accepted a stale token
    late: bool  # an append accepted after the seal


class State(NamedTuple):
    mode: str  # the keeper's
    token: int  # the keeper's newest: whoever holds it owns the lease
    leases: int  # the writers' so far
    told: tuple[int, int, int]  # the highest token each receiver was told
    generation: int
    intents: frozenset[str]  # the journal's, in this generation
    is_sealed: bool
    carried: frozenset[str]  # the denials earlier recoveries carried into this generation
    consumed: frozenset[tuple[str, int]]  # the target's, by operation id
    database: Database
    backup: Database
    writers: tuple[Actor, Actor]
    controllers: tuple[Actor, Actor]
    history: History


EMPTY = Database(frozenset(), frozenset(), False, False)


def start() -> State:
    return State(
        mode=CLOSED,
        token=0,
        leases=0,
        told=(0, 0, 0),
        generation=0,
        intents=frozenset(),
        is_sealed=False,
        carried=frozenset(),
        consumed=frozenset(),
        database=EMPTY,
        backup=EMPTY,
        writers=(Actor(), Actor()),
        controllers=(Actor(), Actor()),
        history=History((0, 0), frozenset(), False, frozenset(), None, False),
    )


def _accepts(state: State, receiver: int, token: int, faults: Faults) -> bool:
    """The receiver's own check of a token."""
    unfenced = (faults.journal_unfenced, faults.database_unfenced, faults.target_unfenced)
    return token >= state.told[receiver] or unfenced[receiver]


def _reached(state: State, receiver: int, token: int) -> State:
    """The state as an append, a write or an effect of this token happens at the receiver, noted
    for the invariant if the token is stale. Whoever changes a receiver calls it, whatever
    `_accepts` said."""
    if token >= state.told[receiver]:
        return state
    return state._replace(history=state.history._replace(stale=RECEIVERS[receiver]))


def _tell(state: State, receiver: int, token: int) -> State:
    told = list(state.told)
    told[receiver] = max(told[receiver], token)
    return state._replace(told=(told[0], told[1], told[2]))


def _writer(state: State, n: int, me: Actor) -> State:
    return state._replace(writers=(me, state.writers[1]) if n == 0 else (state.writers[0], me))


def _controller(state: State, n: int, me: Actor) -> State:
    mine, other = me, state.controllers[1 - n]
    return state._replace(controllers=(mine, other) if n == 0 else (other, mine))


def canonical(state: State) -> State:
    """The state without what no later step can tell apart, so that each is searched once: the two
    writers and the two controllers are alike, in any order; a receiver's token says something only
    to an actor below it; an operation id the target consumed, only while someone or some copy
    holds it; and the backup, only while a controller may restore it."""
    live = [me.token for me in (*state.writers, *state.controllers) if me.token]
    low = min(live, default=state.token)
    told = [highest if low < highest else 0 for highest in state.told]
    restorable = any(
        not me.used or me.step in ("tell 1", "tell 2", "seal", "restore")
        for me in state.controllers
    )
    backup = state.backup if restorable else EMPTY
    held = {me.ident for me in state.writers if me.ident}
    held |= {ident for copy in (state.database, backup) for _, ident in copy.witnesses}
    first, second = sorted(state.writers, key=_order)
    one, other = sorted(state.controllers, key=_order)
    return state._replace(
        told=(told[0], told[1], told[2]),
        consumed=frozenset(done for done in state.consumed if done[1] in held),
        backup=backup,
        writers=(first, second),
        controllers=(one, other),
    )


def _order(me: Actor) -> tuple[Any, ...]:
    return (me.token, me.step, me.at, me.ident, me.used, sorted(me.tail or ()))


def successors(
    state: State, program: Program, faults: Faults = NONE
) -> Iterator[tuple[str, State]]:
    """Each transition enabled in `state`, named, and the state it leads to."""
    restorable = any(not me.used for me in state.controllers)
    if state.mode != RECOVERING and restorable and state.backup != state.database:
        yield "back up", state._replace(backup=state.database)
    for n, me in enumerate(state.writers):
        yield from _write(state, n, me, program, faults)
    for n, me in enumerate(state.controllers):
        yield from _recover(state, n, me, faults)


# -- a writer --------------------------------------------------------------------------------------


def _write(
    state: State, n: int, me: Actor, program: Program, faults: Faults
) -> Iterator[tuple[str, State]]:
    name = f"writer {me.token}"
    owns = me.step != IDLE and me.token == state.token
    if state.mode != RECOVERING and not owns and state.leases < LEASES:
        token = state.token + 1
        mine = Actor(token=token, step="tell 0")
        yield (
            f"writer {token} takes the lease",
            _writer(state._replace(mode=SERVING, token=token, leases=state.leases + 1), n, mine),
        )
    if me.step.startswith("tell"):
        receiver = int(me.step[-1])
        after = "prepare" if receiver == TARGET else f"tell {receiver + 1}"
        told = _tell(state, receiver, me.token)
        yield f"{name} tells the {RECEIVERS[receiver]}", _writer(told, n, me._replace(step=after))
    elif me.step == "prepare":
        yield _prepare(state, n, me, program, faults)
    elif me.step == "commit":
        yield _commit(state, n, me, program, faults)
    elif me.step == "permit":
        if state.token == me.token:  # the keeper's own check
            yield f"{name} is given a permit", _writer(state, n, me._replace(step="release"))
        else:
            yield f"{name} is refused a permit", _writer(state, n, _stopped(me))
    elif me.step == "release":
        yield _release(state, n, me, program, faults)


def _stopped(me: Actor) -> Actor:
    """Done, or refused: its token is never used again, so it is not kept to tell states apart."""
    return Actor(used=me.used)


def _next(me: Actor, program: Program) -> Actor:
    if me.at + 1 == len(program):
        return _stopped(me)
    return me._replace(step="prepare", at=me.at + 1, ident=0)


def _prepare(
    state: State, n: int, me: Actor, program: Program, faults: Faults
) -> tuple[str, State]:
    """Read what is already known of the operation, and append its intent if nothing is."""
    name, operation, kept = f"writer {me.token}", program[me.at], state.database
    known = [ident for witnessed, ident in kept.witnesses if witnessed == operation]
    if operation in kept.spent or (operation == ERASE and kept.erased):
        return f"{name} finds {operation} settled", _writer(state, n, _next(me, program))
    if known:
        if operation in STARTS:  # the answer may have been lost: its release is asked again
            again = me._replace(step="permit", ident=min(known))
            return f"{name} finds {operation} committed", _writer(state, n, again)
        return f"{name} finds {operation} committed", _writer(state, n, _next(me, program))
    prepared = me._replace(step="commit", ident=me.token)
    if faults.no_preparation:
        return f"{name} prepares nothing for {operation}", _writer(state, n, prepared)
    accepted = _accepts(state, JOURNAL, me.token, faults)
    if not accepted or (state.is_sealed and not faults.seal_ignored):
        return f"{name} is refused by the journal", _writer(state, n, _stopped(me))
    noted = _reached(state, JOURNAL, me.token)
    if state.is_sealed:
        noted = noted._replace(history=noted.history._replace(late=True))
    appended = noted._replace(intents=noted.intents | {operation})
    return f"{name} prepares {operation}", _writer(appended, n, prepared)


def _commit(state: State, n: int, me: Actor, program: Program, faults: Faults) -> tuple[str, State]:
    name, operation, kept = f"writer {me.token}", program[me.at], state.database
    if not _accepts(state, DATABASE, me.token, faults):
        return f"{name} is refused by the database", _writer(state, n, _stopped(me))
    noted = _reached(state, DATABASE, me.token)
    done = (operation, me.ident)
    written = kept._replace(
        witnesses=kept.witnesses if faults.no_witness else kept.witnesses | {done},
        erased=kept.erased or operation == ERASE,
        granted=kept.granted or operation == GRANT,
    )
    past = noted.history
    noted = noted._replace(
        database=written,
        history=past._replace(
            committed=past.committed | {operation},
            acknowledged=past.acknowledged or operation == ERASE,
        ),
    )
    following = me._replace(step="permit") if operation in STARTS else _next(me, program)
    return f"{name} commits {operation}", _writer(noted, n, following)


def _release(
    state: State, n: int, me: Actor, program: Program, faults: Faults
) -> tuple[str, State]:
    name, operation = f"writer {me.token}", program[me.at]
    if not _accepts(state, TARGET, me.token, faults):
        return f"{name} is refused by the target", _writer(state, n, _stopped(me))
    done = (operation, me.ident)
    if done in state.consumed and not faults.replayed_start:
        return f"{name} is told {operation} ran", _writer(state, n, _next(me, program))
    noted = _reached(state, TARGET, me.token)
    effects = list(noted.history.effects)
    effects[STARTS.index(operation)] += 1
    noted = noted._replace(
        consumed=noted.consumed | {done},
        history=noted.history._replace(effects=(effects[0], effects[1])),
    )
    return f"{name} releases {operation}", _writer(noted, n, _next(me, program))


# -- a controller ----------------------------------------------------------------------------------


def _recover(state: State, n: int, me: Actor, faults: Faults) -> Iterator[tuple[str, State]]:
    name = f"controller {me.token}"
    if not me.used:
        token = state.token + 1
        tail = state.intents if faults.stale_tail else None
        mine = Actor(token=token, step="tell 1", used=True, tail=tail)
        yield (
            f"controller {token} takes the lease",
            _controller(state._replace(mode=RECOVERING, token=token), n, mine),
        )
    if me.step.startswith("tell"):  # the journal is fenced by its seal
        receiver = int(me.step[-1])
        after = "seal" if receiver == TARGET else f"tell {receiver + 1}"
        told = _tell(state, receiver, me.token)
        yield (
            f"{name} tells the {RECEIVERS[receiver]}",
            _controller(told, n, me._replace(step=after)),
        )
    elif me.step == "seal":
        if not _accepts(state, JOURNAL, me.token, faults):
            yield f"{name} is refused by the journal", _controller(state, n, _stopped(me))
            return
        noted = _reached(state, JOURNAL, me.token)
        past = noted.history
        if not faults.seal_ignored:
            noted = _tell(noted, JOURNAL, me.token)
        noted = noted._replace(
            is_sealed=True, history=past._replace(sealed=past.sealed | noted.intents)
        )
        yield f"{name} seals the journal", _controller(noted, n, me._replace(step="restore"))
    elif me.step in ("restore", "reconcile"):
        noted = _reached(state, DATABASE, me.token)
        if not _accepts(state, DATABASE, me.token, faults):
            yield f"{name} is refused by the database", _controller(state, n, _stopped(me))
        elif me.step == "restore":
            noted = noted._replace(database=noted.backup)
            yield f"{name} restores", _controller(noted, n, me._replace(step="reconcile"))
        else:
            noted = _reconciled(noted, me, faults)
            yield f"{name} reconciles", _controller(noted, n, me._replace(step="hand back"))
    elif me.step == "hand back":
        if state.token != me.token:
            yield f"{name} is refused by the keeper", _controller(state, n, _stopped(me))
            return
        opened = state._replace(
            mode=CLOSED,
            token=state.token + 1,
            generation=state.generation + 1,
            intents=frozenset(),
            is_sealed=False,
        )
        yield f"{name} hands back", _controller(opened, n, _stopped(me))


def _reconciled(state: State, me: Actor, faults: Faults) -> State:
    """The restrictions of the sealed journal and of what earlier recoveries carried, added to the
    restored copy's own, which they always hold already. An intent denies and erases, and grants
    nothing."""
    known = state.intents if me.tail is None else me.tail
    if not faults.denials_forgotten:
        known |= state.carried
    restored = state.database
    starts = {operation for operation in known if operation in STARTS}
    if faults.unproven_reopened:
        starts &= {operation for operation, _ in restored.witnesses}
    return state._replace(
        carried=known,
        database=restored._replace(
            spent=restored.spent | starts,
            erased=restored.erased or (ERASE in known and not faults.erasure_revived),
            granted=restored.granted or (GRANT in known and faults.grant_inferred),
        ),
    )


# -- the invariants --------------------------------------------------------------------------------


def _one_effect(state: State) -> str | None:
    return "a start had two effects" if max(state.history.effects) > 1 else None


def _nothing_inferred(state: State) -> str | None:
    committed = state.history.committed
    if state.database.granted and GRANT not in committed:
        return "a grant was inferred from an intent"
    released = {one for one, count in zip(STARTS, state.history.effects, strict=True) if count}
    return None if released <= committed else "a start was released and never committed"


def _no_stale_token(state: State) -> str | None:
    receiver = state.history.stale
    return None if receiver is None else f"the {receiver} accepted a stale token"


def _sealed_is_closed(state: State) -> str | None:
    return "an intent was accepted after the seal" if state.history.late else None


def _starts_stay_spent(state: State) -> str | None:
    if state.mode == RECOVERING:
        return None
    starts = state.history.sealed & set(STARTS)
    return None if starts <= state.database.spent else "a start was unspent by a restore"


def _restrictions_survive(state: State) -> str | None:
    if state.mode == RECOVERING or state.database.erased:
        return None
    owed = state.history.acknowledged or ERASE in state.history.sealed
    return "an erased item came back" if owed else None


INVARIANTS = (
    _one_effect,
    _nothing_inferred,
    _no_stale_token,
    _sealed_is_closed,
    _starts_stay_spent,
    _restrictions_survive,
)


@dataclass(frozen=True)
class Checked:
    """What a search found: the states it reached, the transitions it took, the most recoveries
    finished in one state, and the first violation with the path to it (None: no state has one)."""

    states: int
    transitions: int
    recoveries: int
    violation: str | None
    path: tuple[str, ...]


def check(program: Program, faults: Faults = NONE, *, limit: int = 2_000_000) -> Checked:
    """Every interleaving of one program, breadth first: each reachable state once, held to every
    invariant. The first that breaks one ends the search, with the shortest path to it."""
    first = start()
    seen: dict[State, tuple[State | None, str]] = {first: (None, "")}
    queue = deque([first])
    transitions = recoveries = 0
    while queue:
        state = queue.popleft()
        recoveries = max(recoveries, state.generation)
        for invariant in INVARIANTS:
            broken = invariant(state)
            if broken is not None:
                return Checked(len(seen), transitions, recoveries, broken, _path(seen, state))
        for name, found in successors(state, program, faults):
            transitions += 1
            following = canonical(found)
            if following not in seen:
                if len(seen) >= limit:
                    raise RuntimeError(f"the model has more than {limit:,} states")
                seen[following] = (state, name)
                queue.append(following)
    return Checked(len(seen), transitions, recoveries, None, ())


def _path(seen: dict[State, tuple[State | None, str]], state: State) -> tuple[str, ...]:
    steps: list[str] = []
    before, name = seen[state]
    while before is not None:
        steps.append(name)
        before, name = seen[before]
    return tuple(reversed(steps))
