# SPDX-License-Identifier: Apache-2.0
"""A model of the recovery journal's erasures (ADR-0042), run on the real code from a seed.

**What runs.** The real store (`AuditStore`, `WrittenStore`) on a SQLite file or a Postgres schema,
the real lane (`core/recovery/lane.py`), the real custodian (`FolderCustodian`, behind answers the
model can lose) and the real guard (`server/erasures.py`). Two to four workers each do some
operations, drawn from the seed: decisions, notes, grading rounds; every erasure the journal covers
(an input on request, one note, retention by age and then of the notes whose input went, a round's
close); backups, and the restore of any
of them, under the running processes, with everything stopped, or as another database that they
leave, and come back to later, the journal gone on with the other; an empty database in its place;
the custodian gone for good, another begun with the same keys and a person's acknowledgement;
an erasure by a process that has no journal's settings, over an enrolled store; enrolments, renewals
and recoveries, two at once too; requests and the guard's turns; the custodian gone and back; a
release that refuses the rounds' closes; a round's report that takes minutes; time, from a second
to days.

**How it is one run.** The workers are a baton scheduler's (`tests/sim/scheduler.py`): one runs at
a time, and hands over before each session of the store, before each call to the custodian and, at
times, before the commit of a write it holds the store's lock for, so between two hand-overs at most
one thing becomes durable. Time, ids and salts are the seed's. An
operation may be told to die at any hand-over (its process with it: a server's takes every other
operation it was doing), to meet a busy store, a commit whose answer is lost, or a backup put back
under it, or to be held up there for seconds or a minute while the others go on; a call to the
custodian may not arrive, or its answer may be lost once the entry is kept.

**What is kept beside it.** For each erasure, what the caller was told (made, unconfirmed, refused,
nothing at all), which items left the store in the very step it wrote, and since when each store
keeps each item. The model never asks the journal what it thinks: it compares what people were told
with what a store that answers requests still has.

**The invariants**, in plain words:

- **S, nothing confirmed is served.** When the guard lets a request through, the store keeps nothing
  whose erasure somebody was told is made. Nor anything an erasure that was asked for and never
  answered names, once its 120 s have passed and the guard has asked the journal since.
  A server with no thread of its own asks the journal as often as it looks at its store.
  The windows the plan documents: what a guard answers from a look at the store begun before the
  item came back (`EVERY_S`, 5 s); and where another process made the erasure after the server last
  asked the journal, or its store had no event then, until the custodian next answers it. A round
  whose close cannot be made again is withheld: its texts are shown to nobody, and count as not
  served. What only a journal lost for good had is served where a person was told that it is not
  known, on that database or on the one its backup is of, and never before.
- **L, nothing is refused for nothing.** A store that was never restored, once enrolled, is served
  by every request the custodian answers, whatever is being renewed, cut or erased beside it. Nor
  is it ever taken for one put back, whatever is being written to it. No erasure is asked for before
  what comes first and takes its own time, a round's report. At the end, with the
  custodian answering and the time past, it is served whatever happened.
- **R, one recovery is enough.** A whole `recover` that nobody disturbed leaves a store the journal
  has nothing against, with nothing left of what was asked to be erased; a second one does nothing;
  and every server over it serves again, with no restart.
- **N, nothing refused is made later.** An item leaves a store only by an erasure that names it and
  was not refused. An erasure that says nothing was erased erased nothing. The exceptions are
  the plan's: the store said it was refused, and another database, or a backup from before it did,
  was served before the journal heard; a refusal that took longer than an erasure may (120 s);
  one made while a recovery, which is for a store whose writers are stopped, was under way.
- **J, the journal can be read.** After every entry the custodian keeps, the current generation is
  read whole by a reader that followed it and by one that did not, and at the end so is every one.

At the end of a history every backup a person could still restore is restored in turn: refused or
clean (S), then, where it is refused, recovered (R).

**What it does not cover.** The custodian's folder put back or altered, and keys changed
(`tests/test_recovery_lane.py` has each); erasures made before the enrolment; the
site's scripts; a restore seen half done (one is a single step here); two databases
served at once under one journal; engines whose wall clocks are apart (all read one clock here:
`tests/test_recovery_lane.py` sets two apart); an enrolment beside an engine still running; what a
database orders inside one transaction, but for a write stamped and not committed yet; more than one
writer at that point; and the wire (the custodian is called as its service calls it). A seed is
searched, not proved.

**With no journal** there is another, smaller one (`KeptWorld`): what was erased is read from the
database a restore replaced (`--from`), which can have lost rows since, or be damaged."""

from __future__ import annotations

import io
import json
import random
import shutil
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from unittest import mock

from mendari import Agent, AuditStore, Decision
from mendari.core import clock, failpoints, ids
from mendari.core import written as written_store
from mendari.core.audit import _retention
from mendari.core.recovery import custodian, journal, lane
from mendari.core.recovery import erasures as again
from mendari.core.recovery.custodian import FolderCustodian, Moved
from mendari.core.recovery.lane import ErasureLane
from mendari.core.recovery.records import REFUSED, WITHHELD, Target
from mendari.core.written import WrittenStore
from mendari.errors import (
    ErasureUnconfirmed,
    JournalUnreachable,
    MendariError,
    StoreBusy,
)
from mendari.server.erasures import AWAY, EVERY_S, ErasureGuard
from tests.conftest import encrypted_store, message, postgres_target
from tests.sim.scheduler import Scheduler, Stuck, Worker
from tests.sim.simulator import Plan, Reader, _bounds
from tests.support.recovery_custodian import KEY, TAG_KEY
from tests.test_written_store import CLINIC, RUBRIC

DAY_S = 86_400
BOUND = (lane.ERASE_PREPARED_S + 2) * 1000  # ticks: past it an erasure with no end is made


class Violation(AssertionError):
    """An invariant does not hold: its letter, and what was found."""


@dataclass(frozen=True)
class Parts:
    """What a history decides with, made once: the two agents and a run to grade."""

    triage: Agent
    writer: Agent
    run: Any


# -- the databases --------------------------------------------------------------------------------


class Place:
    """One database, read on a connection of the model's own, and what is known of it: since when
    it keeps each item, and whether it was ever restored."""

    def __init__(self, name: str, target: str, tick: int, *, pristine: bool):
        self.name, self.target, self.pristine = name, target, pristine
        self.reader = Reader(target, None)
        self.postgres = self.reader.postgres
        self.since: dict[Target, int] = {}
        self.enrolled: int | None = None  # since when its row says it is in a journal
        self.left = tick  # when another was last used in its place
        self.restored: list[tuple[int, int]] = []  # (when, when the backup was made)
        self.told = 0  # how many of the journals lost somebody was told of, on this store
        self.writer: _Baton | None = None  # its lock, as the model's workers wait for it
        self._version: Any = None
        self.look(tick)

    def look(self, tick: int, *, restored: bool = False) -> set[Target]:
        """What it keeps now; returns what left it since the last look."""
        if not self.postgres and not restored:
            version = self.reader.all("PRAGMA data_version")
            if version == self._version:
                return set()
            self._version = version
        kept = self._kept()
        gone = set(self.since) - kept
        before = {} if restored else self.since
        self.since = {one: before.get(one, tick) for one in kept}
        if not self._row:
            self.enrolled = None
        elif self.enrolled is None:
            self.enrolled = tick
        return gone

    def _kept(self) -> set[Target]:
        read = self.reader.all
        rows = read("SELECT name FROM settings WHERE name LIKE ?", ("recovery.%",))
        names = {str(row["name"]) for row in rows}
        self._row = lane.ENROLMENT in names
        marked = {name.removeprefix(WITHHELD) for name in names if name.startswith(WITHHELD)}
        self.refused = {name.removeprefix(REFUSED) for name in names if name.startswith(REFUSED)}
        kept: set[Target] = {
            ("input", str(row["id"]))
            for row in read("SELECT decision_id AS id FROM decision_inputs")
        }
        kept |= {
            ("note", str(row["id"]))
            for row in read("SELECT id FROM notes WHERE sealed IS NOT NULL")
        }
        states = {
            str(row["id"]): row["state"] for row in read("SELECT id, state FROM written_rounds")
        }
        self.withheld = {one for one, state in states.items() if state == "closing"} & marked
        kept |= {
            ("round", one)
            for one, state in states.items()
            if state != "closed" and one not in self.withheld
        }
        self.round_of = {
            str(row["id"]): str(row["round_id"])
            for row in read("SELECT id, round_id FROM written_items")
        }
        live = read("SELECT id FROM written_items WHERE body IS NOT NULL")
        return kept | {("written_item", str(row["id"])) for row in live}

    def shown(self, one: Target) -> bool:
        """Whether whoever may read the store is shown this item, which it keeps."""
        return one[0] != "written_item" or self.round_of[one[1]] not in self.withheld

    @property
    def end(self) -> str:
        rows = self.reader.all("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1")
        return f"{rows[0]['seq']}:{rows[0]['hash']}" if rows else "0:-"

    def has(self, event: tuple[int, str]) -> bool:
        rows = self.reader.all("SELECT hash FROM audit_events WHERE seq = ?", (event[0],))
        return bool(rows) and rows[0]["hash"] == event[1]


@dataclass
class Backup:
    n: int
    tick: int
    content: Any
    place: str
    told: int = 0


class Databases:
    """How a database is made, copied and put back, on either backend. On Postgres a backup is its
    tables' rows: `pg_dump` and `pg_restore` take half a second each, and the tests of one
    restore run them."""

    def __init__(self, folder: Path, kind: str, stack: ExitStack[bool | None]):
        self.folder, self.kind, self.stack = folder, kind, stack
        self.made = 0

    def fresh(self) -> str:
        self.made += 1
        if self.kind == "sqlite":
            return str(self.folder / f"database-{self.made}.db")
        return self.stack.enter_context(postgres_target())

    def backup(self, target: str, n: int) -> Any:
        if self.kind == "sqlite":
            made = self.folder / f"backup-{n}.db"
            with closing(sqlite3.connect(target)) as source, closing(sqlite3.connect(made)) as copy:
                source.backup(copy)
            return made
        rows: dict[str, bytes] = {}
        with self._connected(target) as connection:
            tables, serials = self._tables(connection)
            for table in tables:
                with connection.cursor().copy(f'COPY "{table}" TO STDOUT') as out:
                    rows[table] = b"".join(bytes(part) for part in out)
            ends = {
                name: connection.execute(f"SELECT last_value, is_called FROM {name}").fetchone()
                for name in serials
            }
        return rows, ends

    def restore(self, content: Any, target: str) -> None:
        """Over whatever is there, in use or not, as one step."""
        if self.kind == "sqlite":
            with (
                closing(sqlite3.connect(content)) as copy,
                closing(sqlite3.connect(target)) as live,
            ):
                copy.backup(live)
            return
        rows, ends = content
        with self._connected(target) as connection, connection.transaction():
            connection.execute("SET LOCAL session_replication_role = replica")
            for table, data in rows.items():
                connection.execute(f'DELETE FROM "{table}"')
                with connection.cursor().copy(f'COPY "{table}" FROM STDIN') as into:
                    into.write(data)
            for name, (last, called) in ends.items():
                connection.execute("SELECT setval(%s, %s, %s)", (name, last, called))

    @contextmanager
    def _connected(self, target: str) -> Iterator[Any]:
        import psycopg

        with psycopg.connect(target, autocommit=True) as connection:
            yield connection

    @staticmethod
    def _tables(connection: Any) -> tuple[list[str], list[str]]:
        tables = connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() ORDER BY 1"
        ).fetchall()
        serials = connection.execute(
            "SELECT sequencename FROM pg_sequences WHERE schemaname = current_schema() ORDER BY 1"
        ).fetchall()
        return [name for (name,) in tables], [name for (name,) in serials]


# -- processes and what they do -------------------------------------------------------------------


@dataclass
class Intent:
    operation: str
    targets: tuple[Target, ...]
    tick: int


@dataclass
class Block:
    """One erasure as the lane records it: what it named, what left the store in its write, and
    what its caller was told (`said`)."""

    op: Op
    process: Process
    began: int
    intents: list[Intent] = field(default_factory=list)
    took: set[Target] = field(default_factory=set)
    ahead: set[Target] = field(
        default_factory=set
    )  # what another made of it while it was under way
    said: str = "under way"  # made, nothing, unconfirmed, refused, cut, unknown
    at: int = 0  # when it was told
    unheard: bool = False  # refused, and neither the journal nor the store says so
    aside: bool = False  # refused, and only the database it was asked of says so
    lost: int = 0  # which of the journals lost had it, from 1

    def names(self, one: Target) -> Intent | None:
        return next((intent for intent in self.intents if one in intent.targets), None)


@dataclass
class Op:
    n: int
    worker: str
    label: str
    process: Process | None = None
    told: tuple[str, int] | None = None  # what it is to meet, and at which hand-over
    reached: int = 0
    writes: int = 0  # of those hand-overs, the ones before a write to the store
    began: int = 0
    blocks: list[Block] = field(default_factory=list)
    heard: int = -1  # when the last question the custodian answered it was begun
    troubles: int = 0  # what it met that is not the journal's doing
    unwritten: int = 0  # of them, a store that did not take what it was given
    first: bool = False  # a restore of the oldest backup, not of any
    holds: _Baton | None = None  # the lock of the store it is writing to
    opens: Place | None = None  # the store it is opening, which waits for who is writing
    unset: bool = False  # an erasure by a process with no journal's settings


class Process:
    """A server or a command: its own store handle and its own lane, until it dies."""

    def __init__(self, world: World, place: Place, name: str):
        self.world, self.place, self.name, self.dead = world, place, name, False
        op = world.op()
        op.opens = place
        try:
            self.store = encrypted_store(place.target)
        finally:
            op.opens = None
        world.processes.append(self)
        # Only a pass over the file, which waits for readers a hand-over left open.
        whole = self.store.truncate_wal
        self.store.truncate_wal = lambda *, wait: whole(wait=False)  # type: ignore[method-assign]
        self.lane = ErasureLane(world.custodian, KEY, TAG_KEY, horizon_days=world.horizon)
        self.store.recovery = self.lane
        backend: Any = self.store._db
        backend.modelled = place  # whose lock a session of it takes
        for opened in ("session", "atomic", "unchained"):
            setattr(backend, opened, self._released(getattr(backend, opened)))
        self._watch()

    def _released(self, opened: Callable[..., Any]) -> Callable[..., Any]:
        """A session that, ended, leaves the store's lock if it took it (`World.at_point`)."""

        @contextmanager
        def session(*args: Any, **given: Any) -> Iterator[Any]:
            op = self.world.op()
            held = op.holds
            try:
                with opened(*args, **given) as db:
                    yield db
            finally:
                if held is None and op.holds is not None:
                    op.holds.release()
                    op.holds = None

        return session

    def _watch(self) -> None:
        """Write down what each erasure names and what its caller is told."""
        world, mine = self.world, self.lane
        recording, intent, mark = mine.recording, mine._intent, mine._mark

        def marked(store: AuditStore, row: dict[str, Any], judged: lane._Judged) -> None:
            with store._db.snapshot() as db, world.quiet():
                before = lane.enrolment(db)
            if world.losses and (before is None or before["journal"] != row["journal"]):
                if isinstance(self, Server):
                    raise world.violated("S", f"{self.name} takes a store no person was told of")
                self.place.told = world.losses  # the command says what the journal cannot have
            try:
                mark(store, row, judged)
            except Moved:
                if self.place.pristine:
                    raise world.violated(
                        "L", "a store never restored passes for one put back"
                    ) from None
                raise

        @contextmanager
        def recorded(store: AuditStore, find: Any) -> Iterator[Any]:
            op = world.op()
            block = Block(op, self, world.tick)
            op.blocks.append(block)
            world.blocks.append(block)
            try:
                with recording(store, find) as said:
                    yield said
            except failpoints.Crash:
                block.said = "cut"
                raise
            except ErasureUnconfirmed:
                block.said = "unconfirmed"
                raise
            except MendariError:
                block.said = "refused"
                raise
            except BaseException:
                block.said = "unknown"
                raise
            else:
                block.said = "made" if said.after is not None else "nothing"
            finally:
                block.at = world.tick
                world.told(block, self.place)

        def made(targets: Sequence[Target], fact: Any) -> Any:
            entry = intent(targets, fact)
            block = world.op().blocks[-1]
            block.intents.append(Intent(entry["operation"], tuple(targets), world.tick))
            return entry

        mine.recording = recorded  # type: ignore[method-assign]
        mine._intent = made  # type: ignore[method-assign]
        mine._mark = marked  # type: ignore[method-assign]


class _Baton:
    """A lock that hands the baton over while it is held by another worker."""

    def __init__(self, world: World):
        self.world, self.taken = world, False

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        while self.taken:
            if timeout == 0 or self.world.scheduler.current() is None:
                return False
            self.world.scheduler.pause("the guard's lock", wants=self)
        self.taken = True
        return True

    def release(self) -> None:
        self.taken = False

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *_: object) -> None:
        self.release()


class Server(Process):
    """A process that answers requests: its guard, with the thread that asks the journal or, as
    `mendari mcp`, without one."""

    def __init__(self, world: World, place: Place, name: str, *, thread: bool):
        super().__init__(world, place, name)
        self.guard = ErasureGuard(self.store, self.lane)
        self.guard._lock = _Baton(world)  # type: ignore[assignment]
        self.threaded, self.turning = thread, False
        if thread:
            self.guard._thread = mock.Mock()
        # When the last look at the store, answer of the journal and whole question began.
        self.looked = self.answered = self.asked = -1
        self.heard = -1  # when the journal's last answer came
        # What its last question met: a custodian or a store that did not answer.
        self.met = self.troubled = 0
        # Whether its store had no event and now has some: whose, only the journal can say.
        self.blank, self.begun = False, False
        self.served = False  # whether it has let a request through
        same, question, ask = self.guard._same, self.guard._question, self.guard._ask

        def look() -> bool:
            began = world.tick
            found = same()
            self.looked = began
            blank = not place.reader.all("SELECT seq FROM audit_events LIMIT 1")
            self.blank, self.begun = blank, self.begun or (self.blank and not blank)
            return found

        def asked() -> lane.Status:
            before, began = world.op().troubles, world.tick
            try:
                found = question()
            finally:
                self.met = world.op().troubles - before
            if found.detail not in AWAY:
                world.op().heard = began
            return found

        def whole(*given: Any) -> None:
            before, began = world.op().troubles, world.tick
            ask(*given)
            self.asked = began
            if world.op().heard > self.answered:
                self.answered, self.begun, self.heard = world.op().heard, False, world.tick
            self.troubled = world.op().troubles - before + (self.met if given else 0)

        self.guard._same = look  # type: ignore[method-assign]
        self.guard._question = asked  # type: ignore[method-assign]
        self.guard._ask = whole  # type: ignore[assignment, method-assign]


class Custody:
    """The custodian as a process reaches it: a hand-over before each call, which then may not
    arrive, and whose answer may be lost. A refusal of what it was sent is no answer, as it is to
    `HttpCustodian`."""

    def __init__(self, world: World, kept: FolderCustodian):
        self.world, self.kept = world, kept

    def _call(self, name: str, work: Callable[[], Any]) -> Any:
        world = self.world
        world.reached(f"custodian {name}")
        draw = world.faults.random() if world.scheduler.current() is not None else 0.5
        if world.down or draw < world.unsent:
            world.op().troubles += 1
            raise JournalUnreachable("synthetic: not reached")
        try:
            said = work()
        except journal.JournalRefused as refused:
            if name in ("trusted", "lane"):
                raise
            raise JournalUnreachable(f"the custodian refused it ({refused.code})") from None
        if draw > 1 - world.lost or (world.deaf and name == "append"):
            world.op().troubles += 1
            world.say(f"the answer to {name} was lost")
            raise JournalUnreachable("synthetic: its answer was lost")
        return said

    def enrol(self, trusted: bytes) -> None:
        self._call("enrol", lambda: self.kept.enrol(trusted))

    def trusted(self, deployment: str, generation: int | None = None) -> bytes | None:
        said: bytes | None = self._call(
            "trusted", lambda: self.kept.trusted(deployment, generation)
        )
        return said

    def lane(self, deployment: str, generation: int, lane: str, begin: int = 0) -> bytes:
        said: bytes = self._call(
            "lane", lambda: self.kept.lane(deployment, generation, lane, begin)
        )
        return said

    def append(self, deployment: str, generation: int, batch: bytes) -> None:
        def work() -> None:
            self.kept.append(deployment, generation, batch)
            self.world.landed(generation, batch)

        self._call("append", work)


# -- a history ------------------------------------------------------------------------------------

# How often each operation is drawn, among those that can be done. A history draws its own share of
# each, none of some, so that a few kinds meet often.
WEIGHTS = {
    "decide": 4, "note": 2, "round": 1, "erase": 6, "erase_note": 3, "purge": 3, "close": 3,
    "rules": 1, "backup": 4, "restore": 4, "empty": 1, "enrol": 2, "recover": 3, "renew": 2,
    "request": 4, "turn": 5, "restart": 1, "time": 4, "custodian": 1,
}  # fmt: skip
ALWAYS = ("decide", "erase", "backup", "restore", "request", "turn")
# Half the histories are of one of these instead: what meets in them is rare in an even mix. In
# `scenes`, what one worker often does in a row, with one server, whatever the others do meanwhile;
# after a name, what that operation is to meet.
THEMES: dict[str, dict[str, Any]] = {
    # Servers that go on while their database is put back, with the custodian there or not.
    "under": {
        "weights": {"decide": 2, "erase": 8, "erase_note": 2, "backup": 7, "restore": 6,
                    "recover": 2, "request": 7, "turn": 2, "time": 7, "custodian": 3},
        "under": 0.9, "serves": 0.9, "last": 0.7, "seconds": (1, 4, 6, 6, 6), "full": (10_000,),
        "scenes": (("backup", "erase", "restore", "time", "request"),),
    },
    # Days, and lanes renewed as they pass: what may be left out of the next generation, with
    # backups from before the horizon among them.
    "aged": {
        "weights": {"decide": 5, "erase": 6, "erase_note": 3, "purge": 1, "backup": 4,
                    "turn": 2, "renew": 4, "time": 2},
        "dies": (0.4,), "serves": 0.15, "horizon": (2,), "full": (2, 5), "last": 0.7,
        "scened": 0.6,
        "seconds": (DAY_S // 2, DAY_S, 3 * DAY_S, 3 * DAY_S),
        "scenes": (("erase", "time", "backup", "renew"),
                   # A backup older than the horizon, once the renewals left out what came after it.
                   ("decide", "backup", "erase", "time", "time", "renew", "renew"),
                   ("decide", "erase dies at a write", "time", "backup", "renew"),
                   # A backup of a restored store that nobody recovered for days.
                   ("decide", "backup", "erase", "restore", "time", "backup", "recover")),
    },
    # Refusals, with a journal that does not hear of them, beside renewals and recoveries.
    "refused": {
        "weights": {"decide": 4, "round": 4, "erase": 4, "close": 5, "rules": 1, "backup": 2,
                    "restore": 1, "recover": 1, "turn": 4, "renew": 5, "time": 2},
        "busy": (0.0, 0.2), "answers": ((0.0, 0.0), (0.0, 0.05), (0.05, 0.15)),
        "full": (5,), "serves": 0.2,
        "scenes": (("custodian", "erase", "custodian", "renew"),
                   ("rules", "close", "rules", "renew"),
                   ("close refused", "renew"),
                   ("custodian", "erase", "custodian", "turn")),
        "held_up": 0.3,
    },
    # Processes that die in the middle of changing a generation, one after the other.
    "cut": {
        "weights": {"decide": 1, "erase": 5, "erase_note": 4, "close": 1, "backup": 3,
                    "restore": 3, "recover": 6, "turn": 5, "renew": 5, "request": 3, "time": 2},
        "dies": (0.5,), "full": (5,), "part": (1,),
    },
    # Processes held up between two steps of an erasure or of a turn, while another renews.
    "beside": {
        "weights": {"decide": 5, "erase": 4, "erase_note": 4, "renew": 6, "turn": 5, "backup": 1,
                    "custodian": 1},
        "workers": (2, 3, 4), "dies": (0.0,), "answers": ((0.0, 0.0),), "held_up": 0.5,
        "full": (3, 5), "horizon": (0,), "seconds": (125,),
        "scened": 0.6,
        "scenes": (("erase held up",), ("erase_note held up",), ("turn held up",),
                   # One left with no end, ended while another may still be under way.
                   ("decide", "erase dies at a write", "time", "erase dies at a write", "turn",
                    "request"),
                   ("decide", "erase dies at a write", "time", "turn"),
                   ("custodian", "erase", "custodian", "turn held up")),
    },
    # A database put back, or an empty one in its place, while a recovery of the last one runs.
    "twice": {
        "weights": {"decide": 5, "erase": 5, "purge": 1, "backup": 5, "restore": 6, "empty": 1,
                    "recover": 5, "request": 3, "turn": 2, "time": 2},
        "under": 0.8, "answers": ((0.0, 0.0),), "put_back": 0.4, "scened": 0.6,
        "scenes": (("decide", "backup", "erase"), ("restore", "recover"),
                   ("empty", "recover put back"),
                   ("decide", "backup", "erase", "empty", "recover put back"),
                   ("decide", "backup", "erase", "empty", "recover put back at a write"),
                   ("erase", "empty", "recover", "restore first", "enrol", "request")),
    },
    # A store never put back, written to all the while its journal's generation is changed.
    "written": {
        "weights": {"decide": 9, "note": 3, "erase": 3, "renew": 6, "turn": 3, "request": 1},
        "workers": (3, 4), "dies": (0.0,), "answers": ((0.0, 0.0),), "held_up": 0.0,
        "put_back": 0.0, "full": (3, 5), "horizon": (0,), "slowly": 0.6, "scened": 0.0,
    },
}  # fmt: skip


class World:
    """One history under way."""

    def __init__(self, folder: Path, kind: str, parts: Parts, seed: int, size: int):
        self.seed, self.kind, self.parts, self.folder = seed, kind, parts, folder
        self.draw = random.Random(f"erasures/{seed}")
        self.faults = random.Random(f"faults/{seed}")
        self.slow = random.Random(f"commits/{seed}")
        self.slowly = self.slow.choice((0.0, 0.2, 0.6))  # how often a write waits to commit
        # Drawn aside, so that a history without any is the one its seed always gave.
        self.returns = random.Random(f"returns/{seed}")
        self.unset = random.Random(f"unset/{seed}")
        self.sources = random.Random(f"sources/{seed}")
        self.reports = random.Random(f"reports/{seed}")
        self.loses = random.Random(f"loses/{seed}")
        self.losses = 0  # journals lost for good, each followed by another with the same keys
        # Of a lane in one answer: others may add to it between two.
        self.answer = random.Random(f"answers/{seed}").choice((1 << 20, 1 << 20, 2000))
        self.scheduler = Scheduler(seed, held=self._held, seen=self.seen)
        self.steps: list[str] = []
        self.processes: list[Process] = []  # those whose store is open
        self.blocks: list[Block] = []
        self.ops: dict[str, Op] = {}  # by worker, what each is doing
        self.next: dict[str, list[str]] = {}  # by worker, the rest of its scene
        self.with_: dict[str, Server] = {}  # and the server it is played with
        self.main = Op(0, "main", "main")
        self.count = 0
        self.kept = FolderCustodian(folder / "custodian")
        self.custodian = Custody(self, self.kept)
        self.held_by_journal: dict[str, str] = {}  # each operation kept, and how it ended
        self.asked_at: dict[str, int] = {}  # and since when
        self.entries = 0
        self.commits = 0
        self.down = self.deaf = self.rules = self.calm = False
        self.violation: Violation | None = None
        self.backups: list[Backup] = []
        self.places: list[Place] = []
        self.servers: list[Server] = []
        self.recoveries: list[tuple[int, int]] = []  # when each began and ended

        draw = self.draw
        self.theme = draw.choice((*THEMES, *[""] * len(THEMES)))
        own = THEMES.get(self.theme, {})

        def drawn(name: str, *else_: Any) -> Any:
            return draw.choice(own.get(name, else_))

        self.workers = drawn("workers", 1, 2, 2, 3, 3, 4)
        self.each = max(2, size // self.workers)
        self.horizon = drawn("horizon", 0, 0, 2, 5)
        self.unsent, self.lost = drawn("answers", (0.0, 0.0), (0.0, 0.0), (0.02, 0.04), (0.0, 0.15))
        self.dies, self.busy = drawn("dies", 0.0, 0.15, 0.4), drawn("busy", 0.0, 0.0, 0.1)
        self.full = drawn("full", 5, 9, 17, 10_000)
        self.part = drawn("part", 1, 2, 200)  # carried erasures a batch
        self.targets, self.page = draw.choice((1, 2, 90)), draw.choice((2, 500))
        self.seconds = own.get("seconds", (1, 4, 6, 6, 31, 125, 125, 125, DAY_S, 2 * DAY_S))
        self.under = own.get("under", 0.4)  # how often a database is put back in use
        self.serves = own.get("serves", 0.4)  # how often a server does it, and no command
        self.last = own.get("last", 0.0)  # how often the last backup is the one put back
        # How often a database is put back in the middle of an operation, by somebody else.
        self.put_back = own.get("put_back", 0.05)
        if "slowly" in own:
            self.slowly = own["slowly"]
        # How often a process is held up for seconds between two steps, while the others go on.
        self.held_up = own.get("held_up", 0.05)
        self.scened = own.get("scened", 0.3)  # how often a worker that is free begins a scene
        self.scenes: tuple[tuple[str, ...], ...] = own.get("scenes", ())
        self.weights = own.get("weights") or {
            name: weight * (draw.choice((1, 1, 3)) if name in ALWAYS else draw.choice((0, 1, 1, 3)))
            for name, weight in WEIGHTS.items()
        }

    # -- the run -------------------------------------------------------------------------------

    @property
    def tick(self) -> int:
        return self.scheduler.now

    @property
    def place(self) -> Place:
        return self.places[-1]

    def run(self) -> None:
        scheduler = self.scheduler
        with ExitStack() as stack:
            stack.callback(self._close)
            self.databases = Databases(self.folder, self.kind, stack)
            for context in (
                _bounds(Plan(workers=6)),
                ids.seeded(self.seed),
                clock.override(
                    utc=scheduler.utc,
                    monotonic=scheduler.monotonic,
                    sleep=scheduler.sleep,
                    chain_uses_clock=True,
                ),
                failpoints.install(every=self.at_point),
                mock.patch.object(lane, "TARGETS", self.targets),
                mock.patch.object(lane, "FULL", self.full),
                mock.patch.object(custodian, "PART_BYTES", self.answer),
                mock.patch.object(lane, "_batches", self._batches),
                mock.patch.object(_retention, "PURGE_BATCH", self.page),
                mock.patch.object(again, "PAGE", self.page),
                mock.patch.object(written_store, "check_stored", self._check_stored),
                mock.patch.object(
                    written_store.written, "report", self._reported(written_store.written.report)
                ),
            ):
                stack.enter_context(context)
            self.begin()
            for n in range(self.workers):
                scheduler.spawn(f"w{n}", partial(self.work, f"w{n}"))
            try:
                scheduler.run()
            except Stuck as stuck:
                raise self.violated("stuck", str(stuck)) from None
            if self.violation is not None:
                raise self.violation
            for worker in scheduler.workers:
                if worker.error is not None:
                    raise worker.error
            self.settle()

    def _close(self) -> None:
        for process in self.processes:
            with suppress(Exception):
                process.store.close()
        for place in self.places:
            place.reader.close()

    def reap(self) -> None:
        """Close the stores of the processes that are gone, and that no operation is still in."""
        used = [op.process for op in (*self.ops.values(), self.main)]
        for process in list(self.processes):
            if process not in used and process not in self.servers:
                self.processes.remove(process)
                with self.quiet():
                    process.store.close()

    def _batches(self, pairs: Any) -> Iterator[list[Any]]:
        """`lane._batches`, with few carried erasures to a batch."""
        held = list(pairs)
        for at in range(0, len(held), self.part):
            yield [entry for pair in held[at : at + self.part] for entry in pair]

    def _check_stored(self, *_: Any) -> tuple[Any, int]:
        return ("synthetic", 0) if self.rules else (None, 0)

    def _reported(self, report: Callable[..., Any]) -> Callable[..., Any]:
        """A round's report, which can take longer than an erasure has, the others going on. None is
        asked for by then: a server would make it for a process that is well (L)."""

        def computed(*args: Any, **given: Any) -> Any:
            op = self.op()
            if any(block.said == "under way" for block in op.blocks):
                raise self.violated("L", "an erasure's time passes as its round's report is made")
            if not self.calm and self.scheduler.current() is not None:
                self.scheduler.sleep(self.reports.choice((0, 0, 30, 200)))
                if op.process is not None and op.process.dead:
                    raise failpoints.Crash("a report")
            if op.told is not None and op.told[0] == "refused":
                op.told = ("busy", 0)  # in its last step, once it is recorded
            return report(*args, **given)

        return computed

    def begin(self) -> None:
        """A store with a little in it, a backup from before its enrolment, and, mostly, the
        enrolment."""
        self.places.append(Place("d1", self._made(), 0, pristine=True))
        with self.doing(self.main):
            first = Process(self, self.place, "the first command")
            for _ in range(self.draw.choice((1, 2))):
                self._decided(first, noted=True)
            if self.draw.random() < 0.6:
                self._rounded(first)
            self.place.look(self.tick)
            if self.draw.random() < 0.5:
                self.backup()
            if self.theme or self.draw.random() < 0.7:
                first.lane.enrol(first.store)
                self.say("enrolled")
            self.place.look(self.tick)
            for _ in range(self.draw.choice((1, 1, 2))):
                self.start()

    def _made(self) -> str:
        target = self.databases.fresh()
        encrypted_store(target).close()
        return target

    # -- hand-overs ----------------------------------------------------------------------------

    def _held(self, lock: Any) -> bool:
        return bool(lock.taken)

    def op(self) -> Op:
        worker = self.scheduler.current()
        return self.main if worker is None else self.ops[worker.name]

    @contextmanager
    def doing(self, op: Op) -> Iterator[None]:
        before, self.main = self.main, op
        try:
            yield
        finally:
            self.main = before

    def at_point(self, name: str, context: Any) -> None:
        if self.calm:
            return
        if name == "db.session.open":
            self.reached("a write" if context["lock"] else "a read")
            op = self.op()
            if context["lock"] and op.told is not None and op.told[0] == "busy":
                op.told = None
                op.troubles += 1
                op.unwritten += 1
                self.say("the store was busy")
                raise StoreBusy("lock")
            if op.opens is not None:
                self.unwritten("an open", op.opens)
            elif context["lock"] and op.holds is None and self.scheduler.current() is not None:
                lock = self.lock_of(context["backend"].modelled)
                if lock.acquire():
                    op.holds = lock
        elif name == "db.commit.before":
            # Its event is stamped, and the others go on before it is there to be read.
            op = self.op()
            if op.holds is not None and self.slow.random() < self.slowly:
                for _ in range(self.slow.choice((1, 2, 8))):
                    self.scheduler.pause("a commit")
                if op.process is not None and op.process.dead:
                    raise failpoints.Crash(name)
        elif name == "db.commit.after":
            op = self.op()
            if op.told is not None and op.told[0] == "unanswered" and op.reached >= op.told[1]:
                op.told = None
                op.troubles += 1
                self.say("a commit's answer was lost")
                raise OSError("synthetic: the commit's answer was lost")

    def lock_of(self, place: Place) -> _Baton:
        if place.writer is None:
            place.writer = _Baton(self)
        return place.writer

    def unwritten(self, why: str, place: Place | None = None) -> None:
        """Wait for who is writing to `place`, or to the database then in use."""
        while self.lock_of(place or self.place).taken and self.scheduler.current() is not None:
            self.scheduler.pause(why, wants=self.lock_of(place or self.place))

    def reached(self, where: str) -> None:
        """One worker hands over here, and dies here if it was told to or its process has."""
        if self.calm or self.scheduler.current() is None:
            return
        op = self.op()
        self.scheduler.pause(where)
        if op.process is not None and op.process.dead:
            raise failpoints.Crash(where)
        op.reached += 1
        op.writes += where == "a write"
        if op.told in (("dies", op.reached), ("dies at a write", op.writes)):
            self.say(f"dies before {where}")
            if op.process is not None:
                op.process.dead = True
            raise failpoints.Crash(where)
        if op.told in (("put back", op.reached), ("put back at a write", op.writes)):
            op.told = None
            self.do_restore(how="under")
        elif op.told == ("held up", op.reached):
            op.told = None
            self.say("is held up")
            self.scheduler.sleep(self.faults.choice((1, 10, 60)))
            if op.process is not None and op.process.dead:
                raise failpoints.Crash(where)

    def seen(self, worker: Worker) -> None:
        """After each hand-over, with nobody running: what left a store, and by whom."""
        if self.violation is not None:
            raise self.violation
        self.steps.append(f"{self.tick:>10} {worker.name}   at {worker.at}")
        self.observe(self.ops.get(worker.name, self.main))

    def observe(self, op: Op) -> None:
        for place in self.places:
            gone = place.look(self.tick)
            if gone:
                self.commits += 1
                self.left(place, op, gone)

    def say(self, what: str) -> None:
        self.steps.append(f"{self.tick:>10} {self.op().worker} #{self.op().n} {what}")

    def violated(self, letter: str, what: str) -> Violation:
        steps = "\n".join(self.steps)
        found = Violation(f"{letter}: {what}\nseed {self.seed} on {self.kind}:\n{steps}")
        if self.violation is None:
            self.violation = found
        return found

    # -- N and J, and what each erasure was told -------------------------------------------------

    def left(self, place: Place, op: Op, gone: set[Target]) -> None:
        """Items left a store in one step of `op`: by the erasure it is making, or made again, and
        then one that names each and was not refused (N)."""
        self.say(f"{place.name} lost {self._named(gone)} by {op.label}")
        if op.unset and place.enrolled is None:
            return  # a backup from before the enrolment was put there meanwhile: nobody's journal
        block = next((one for one in op.blocks if one.said == "under way"), None)
        if block is not None:
            block.took |= gone
            return
        for one in gone:
            asked = [(made, intent) for made in self.blocks if (intent := self._names(made, one))]
            if not any(self._may_be_made(place, made, intent) for made, intent in asked):
                said = ", ".join(f"#{made.op.n} {made.said}" for made, _ in asked) or "nobody"
                raise self.violated("N", f"{one} was erased again, asked for by {said}")
            for made, intent in asked:
                if made.aside and self._may_be_made(place, made, intent):
                    made.unheard = True  # made here, so the journal has it, for the other one too
            kept = [(made, i) for made, i in asked if i.operation in self.held_by_journal]
            # Too early for any: each has its time to end, and may yet be refused.
            if all(
                made.said in ("under way", "refused", "nothing")
                and i.tick + BOUND - 2000 > self.tick
                for made, i in kept
            ):
                for made, _ in kept:
                    if made.said == "under way":
                        made.ahead.add(one)

    def _names(self, made: Block, one: Target) -> Intent | None:
        """The intent that names this item: a round's takes its texts with it."""
        if one[0] == "written_item":
            return made.names(one) or made.names(("round", self._round(one)))
        return made.names(one)

    def _round(self, one: Target) -> str:
        return next(p.round_of[one[1]] for p in reversed(self.places) if one[1] in p.round_of)

    def _may_be_made(self, place: Place, made: Block, intent: Intent) -> bool:
        if made.said not in ("refused", "nothing"):
            return True
        return (
            made.unheard
            or (
                made.aside
                and made.process.place is not place
                and self.held_by_journal.get(intent.operation) != journal.ABORTED
            )
            or made.at - made.began > BOUND - 2000
            or any(end >= made.began and began <= made.at for began, end in self._recovering())
        )

    def _recovering(self) -> list[tuple[int, int]]:
        under_way = [(op.began, self.tick) for op in self.ops.values() if op.label == "recover"]
        return [*self.recoveries, *under_way]

    def told(self, block: Block, place: Place) -> None:
        """An erasure's caller has its answer."""
        if self.scheduler.current() is None or not self.calm:
            with self.quiet():
                self.observe(block.op)
        self.say(f"was told {block.said}: {self._named(block.took)}")
        if block.said in ("refused", "nothing") and block.took:
            raise self.violated("N", f"#{block.op.n} said nothing was erased, and erased")
        if block.said in ("refused", "nothing") and any(
            not self._may_be_made(place, block, intent)
            for one in block.ahead
            if (intent := self._names(block, one))
        ):
            raise self.violated(
                "N", f"#{block.op.n} was told {block.said}, and another had made it"
            )
        if block.said == "refused":
            block.aside = any(
                self.held_by_journal.get(one.operation) == "open" for one in block.intents
            )
            unsaid = [
                one.operation
                for one in block.intents
                if self.held_by_journal.get(one.operation) == "open"
                and one.operation not in place.refused
            ]
            if unsaid:
                restored = any(when >= block.began for when, _ in place.restored)
                if not (restored or block.op.unwritten):
                    raise self.violated("N", f"#{block.op.n} was refused, and nothing says so")
                block.unheard = True

    def forget(self, place: Place) -> None:
        """A backup was put back: the refusals only the store told of are known to nobody."""
        for block in self.blocks:
            if block.said == "refused" and any(
                self.held_by_journal.get(one.operation) == "open"
                and one.operation not in place.refused
                for one in block.intents
            ):
                block.unheard = True

    def landed(self, generation: int, batch: bytes) -> None:
        """The custodian kept a batch: the journal is read (J)."""
        entries = json.loads(batch)["statement"]["entries"]
        self.entries += 1
        self.say(f"kept in {generation}: " + ", ".join(one["type"] for one in entries))
        for one in entries:
            if one["type"] == journal.INTENT:
                self.held_by_journal.setdefault(one["operation"], "open")
                self.asked_at.setdefault(one["operation"], self.tick)
            elif one["type"] in (journal.COMMITTED, journal.ABORTED):
                self.held_by_journal[one["operation"]] = one["type"]
        try:
            followed = self.checker.follow()
            whole = self._reader().follow()
        except (journal.JournalRefused, JournalUnreachable) as error:
            raise self.violated("J", f"the journal cannot be read: {error!r}") from None
        if followed != whole:
            raise self.violated("J", "two readers of the journal read two things")

    def _reader(self) -> ErasureLane:
        return ErasureLane(self.kept, KEY, TAG_KEY, horizon_days=self.horizon)

    @property
    def checker(self) -> ErasureLane:
        if not hasattr(self, "_checker"):
            self._checker = self._reader()
        return self._checker

    @contextmanager
    def quiet(self) -> Iterator[None]:
        """The model's own reads: no hand-over, and nothing goes wrong."""
        before, self.calm = self.calm, True
        try:
            yield
        finally:
            self.calm = before

    @staticmethod
    def _named(items: set[Target]) -> str:
        return ", ".join(sorted(f"{kind} {key[:8]}" for kind, key in items)) or "nothing"

    # -- S and L -------------------------------------------------------------------------------

    def judge(self, server: Server, code: str | None) -> None:
        """A request came: let through, the store has nothing it should not (S); refused, there is
        something to refuse it for (L)."""
        place, guard = server.place, server.guard
        with self.quiet():
            self.observe(self.op())
        self.say(f"{server.name} on {place.name}: {code or 'served'} {guard.detail}".rstrip())
        if code is not None:
            known = place.enrolled is not None and place.enrolled < server.asked
            if place.pristine and known and (server.served or not server.troubled):
                raise self.violated("L", f"{server.name} refuses a store never restored ({code})")
            return
        server.served = True
        busy = server.troubled or guard._lock.taken  # type: ignore[attr-defined]
        if not guard.fresh and not busy:
            raise self.violated("S", f"{server.name} answers from a look over {EVERY_S:g} s old")
        if not server.threaded and not busy and self.tick - server.heard >= EVERY_S * 1000:
            raise self.violated(
                "S", f"{server.name}, with no thread, has stopped asking the journal"
            )
        for block in self.blocks:
            for one, since, known in self._owed(block, place, server):
                wrong = max(since, place.since[one])
                if wrong < server.answered or (known and wrong < server.looked):
                    raise self.violated(
                        "S", f"{server.name} serves {one}, erased by #{block.op.n} ({block.said})"
                    )

    def _owed(
        self, block: Block, place: Place, server: Server | None = None
    ) -> Iterator[tuple[Target, int, bool]]:
        """What this erasure is to have taken and the store keeps: since when it is owed, and
        whether this server knows with the custodian away."""
        if block.said in ("refused", "nothing") or 0 < block.lost <= place.told:
            return
        for intent in block.intents:
            if block.said != "made" and intent.operation not in self.held_by_journal:
                continue  # the journal never had it, and nobody was told it was made
            if block.said == "cut" and self.held_by_journal[intent.operation] == journal.ABORTED:
                continue  # refused, and its process ended before it could say so
            for one in place.since:
                if self._names(block, one) is not intent or not place.shown(one):
                    continue
                if block.said == "made":
                    # A note it did not take, made after it was asked for, is nobody's to erase.
                    known = server is not None and (
                        block.process is server or (block.at < server.answered and not server.begun)
                    )
                    yield one, block.at, known
                else:
                    asked = self.asked_at[intent.operation]
                    yield one, max(intent.tick + BOUND, asked), False

    # -- what a worker does ----------------------------------------------------------------------

    def work(self, name: str) -> None:
        for _ in range(self.each):
            self.ops[name] = Op(0, name, "nothing")
            self.scheduler.pause("what next")
            label, run = self.choose()
            self.count += 1
            op = self.ops[name] = Op(self.count, name, label, began=self.tick)
            label, _, told = label.partition(" ")
            op.label = label
            if told == "first":
                op.first = True
            elif told:
                first, end = {
                    "dies": (4, 10), "held up": (4, 16), "put back at a write": (1, 4),
                    "dies at a write": (1, 2),
                }.get(told, (4, 30))  # fmt: skip
                op.told = (told, self.draw.randrange(first, end))
            elif self.draw.random() < self.dies:
                op.told = ("dies", self.draw.choice((1, 2, 3, 4, 5, 6, 8, 11, 15, 20)))
            elif self.draw.random() < self.busy:
                op.told = (self.draw.choice(("busy", "unanswered")), self.draw.randrange(1, 9))
            elif self.draw.random() < self.put_back:
                op.told = ("put back", self.draw.randrange(1, 25))
            elif self.draw.random() < self.held_up:
                op.told = ("held up", self.draw.randrange(1, 15))
            self.say(f"begins: {label}")
            try:
                run()
            except failpoints.Crash:
                self.say("its process ended")
            except Violation:
                return
            except (MendariError, OSError) as error:
                self.say(f"refused: {type(error).__name__}: {str(error)[:90]}")
            if label == "recover":
                self.recoveries.append((op.began, self.tick))
            op.process = None
            self.reap()

    def choose(self) -> tuple[str, Callable[[], None]]:
        self.servers = [one for one in self.servers if not one.dead]
        rest = self.next.setdefault(self.op().worker, [])
        if not rest and self.scenes and self.servers and self.draw.random() < self.scened:
            rest.extend(self.draw.choice(self.scenes))
            self.with_[self.op().worker] = self.draw.choice(self.servers)
        if rest:
            name = rest.pop(0)
            return name, getattr(self, f"do_{name.partition(' ')[0]}")
        self.with_.pop(self.op().worker, None)
        weights = dict.fromkeys(WEIGHTS, 0) | self.weights
        if not self.backups:
            weights["restore"] = 0
        if self.place.enrolled is not None:
            weights["enrol"] = 0
        elif self.place.pristine:
            weights["enrol"] += 2
        if not self.servers:
            return "restart", self.start
        if not self.place.pristine:
            weights["recover"] *= 2
        names = [name for name, weight in weights.items() if weight]
        name = self.draw.choices(names, [weights[name] for name in names])[0]
        return name, getattr(self, f"do_{name}")

    def process(self) -> Process | None:
        """Who does it: a command, whatever the store's state, or a server, if it serves."""
        op = self.op()
        if self.servers and self.draw.random() < self.serves:
            server = self.server()
            op.process = server
            if self.asked(server) is not None:
                return None
            return server
        made = Process(self, self.place, f"command {op.n}")
        op.process = made
        return made

    def server(self) -> Server:
        """Any server, or its scene's while that runs."""
        kept = self.with_.get(self.op().worker)
        return kept if kept in self.servers else self.draw.choice(self.servers)

    def asked(self, server: Server) -> str | None:
        code = server.guard.refusal()
        self.judge(server, code)
        return code

    def start(self) -> None:
        self.unwritten("a start")
        name = f"server {sum(1 for s in self.steps if 'starts server' in s) + 1}"
        self.say(f"starts {name} on {self.place.name}")
        with self.quiet():
            thread = self.draw.random() < 0.7
            self.servers.append(Server(self, self.place, name, thread=thread))

    def _decided(self, by: Process, *, noted: bool) -> None:
        made = Decision(self.parts.triage, store=by.store)(message("synthetic")).id
        if noted:
            by.store.record_feedback(made, rating="up", reporter="rater", note="synthetic note")

    def _rounded(self, by: Process) -> None:
        WrittenStore(by.store).create_round(
            CLINIC, self.parts.writer, RUBRIC, self.parts.run, sample=2, created_by="ops"
        )

    def one(self, kind: str) -> str | None:
        found = sorted(key for what, key in self.place.since if what == kind)
        return self.draw.choice(found) if found else None

    def do_decide(self) -> None:
        by = self.process()
        if by is not None:
            self._decided(by, noted=self.draw.random() < 0.5)

    def do_note(self) -> None:
        decision, by = self.one("input"), self.process()
        if by is not None and decision is not None:
            by.store.record_feedback(decision, rating="up", reporter="rater", note="synthetic note")

    def do_round(self) -> None:
        by = self.process()
        if by is not None:
            self._rounded(by)

    def do_erase(self) -> None:
        decision, by = self.one("input"), self.process()
        if self.place.enrolled is not None and self.unset.random() < 0.08:
            op = self.op()
            op.unset, by = True, Process(self, self.place, f"command {op.n}, with no settings")
            op.process, by.store.recovery = by, None
        if by is not None and decision is not None:
            by.store.erase_input(decision, erased_by="operator", reason="request")
            if self.op().unset:
                with self.quiet():
                    self.observe(self.op())  # no lane says what it took

    def do_erase_note(self) -> None:
        note, by = self.one("note"), self.process()
        if by is not None and note is not None:
            by.store.erase_note(note, erased_by="operator", reason="error")

    def do_purge(self) -> None:
        days, by = self.draw.choice((0, 0, 1, 2)), self.process()
        if by is not None:
            by.store.purge(days, source="command")
            gone = self.place.reader.all(
                "SELECT id FROM decisions WHERE id NOT IN "
                "(SELECT decision_id FROM decision_inputs) ORDER BY id"
            )
            if gone and self.sources.random() < 0.5:
                about = str(self.sources.choice(gone)["id"])
                by.store.record_feedback(about, rating="up", reporter="rater", note="a later note")
            if self.sources.random() < 0.5:
                by.store.erase_later_notes(days)

    def do_close(self) -> None:
        held, by = self.one("round"), self.process()
        if by is not None and held is not None:
            WrittenStore(by.store).close(held, by="operator")

    def do_rules(self) -> None:
        self.rules = not self.rules
        self.say(f"a round's close is {'refused' if self.rules else 'taken'} from here on")

    def do_custodian(self) -> None:
        if self.down or self.deaf:
            self.down = self.deaf = False
        elif self.draw.random() < 0.5:
            self.down = True
        else:
            self.deaf = True  # it keeps what it is sent, and nobody hears that it did
        self.say(f"the custodian is {'away' if self.down else 'unheard' if self.deaf else 'back'}")

    def do_time(self) -> None:
        seconds = self.draw.choice(self.seconds)
        self.scheduler.now += seconds * 1000
        self.say(f"{seconds} s pass")

    def do_backup(self) -> None:
        self.backup()

    def backup(self) -> None:
        n = len(self.backups) + 1
        content = self.databases.backup(self.place.target, n)
        self.backups.append(Backup(n, self.tick, content, self.place.name, self.place.told))
        self.say(f"backup {n} of {self.place.name}")

    def do_restore(self, how: str = "") -> None:
        self.unwritten("a restore")
        if how == "" and self.returns.random() < 0.15 and self.come_back():
            return
        if how == "" and self.loses.random() < 0.1 and self.lose_journal():
            return
        found = self.backups  # older than the horizon too: what a renewal left out is still kept
        if found:
            how = how or ("under" if self.draw.random() < self.under else "")
            how = how or self.draw.choice(("stopped", "elsewhere"))
            which = found[-1] if self.draw.random() < self.last else self.draw.choice(found)
            which = found[0] if self.op().first else which
            self.restore(which, how)

    def do_empty(self) -> None:
        self.unwritten("a restore")
        self.restore(None, "elsewhere")

    def restore(self, backup: Backup | None, how: str) -> None:
        with self.quiet():
            self.observe(self.op())
            if how != "under":
                for server in self.servers:
                    server.dead = True
                self.servers.clear()
                if self.draw.random() < 0.7:  # else a command goes on, on the database it had
                    for op in self.ops.values():
                        if op.process is not None:
                            op.process.dead = True
            if how == "elsewhere":
                self.place.left = self.tick
                place = Place(f"d{len(self.places) + 1}", self._made(), self.tick, pristine=False)
                self.places.append(place)
            place = self.place
            place.pristine = False
            if backup is not None:
                self.databases.restore(backup.content, place.target)
                place.restored.append((self.tick, backup.tick))
                place.told = backup.told
            place.look(self.tick, restored=True)
            for one in self.places:
                self.forget(one)
        self.say(f"{f'backup {backup.n}' if backup else 'nothing'} put in {place.name}, {how}")
        if how != "under":
            self.start()

    def come_back(self) -> bool:
        """The database in use is left for one that was left before it, as it is: everything on both
        stopped, as the runbook says."""
        left = self.places[:-1]
        if not left:
            return False
        with self.quiet():
            self.observe(self.op())
            for server in self.servers:
                server.dead = True
            self.servers.clear()
            for op in self.ops.values():
                if op.process is not None:
                    op.process.dead = True
            place = self.returns.choice(left)
            self.place.left = self.tick
            self.places.remove(place)
            self.places.append(place)
            place.pristine = False
        self.say(f"{place.name} is the database in use again")
        self.start()
        return True

    def lose_journal(self) -> bool:
        """The custodian is gone for good. With everything stopped a person sets up another with
        the same keys, and says so on the database in use (as one act here, which is cut before
        the store's row now and then). What the lost journal had is known to nobody."""
        if self.place.enrolled is None:
            return False
        with self.quiet():
            self.observe(self.op())
            for server in self.servers:
                server.dead = True
            self.servers.clear()
            for op in self.ops.values():
                if op.process is not None:
                    op.process.dead = True
            self.losses += 1
            self.kept = self.custodian.kept = FolderCustodian(
                self.folder / f"custodian-{self.losses + 1}"
            )
            self._checker = self._reader()
            self.held_by_journal.clear()
            for block in self.blocks:
                block.lost = block.lost or self.losses
            answers = self.unsent, self.lost
            self.unsent, self.lost, self.down, self.deaf = 0.0, 0.0, False, False
            by = Process(self, self.place, "acknowledge")
            detail = by.lane.status(by.store).detail
            if self.loses.random() < 0.3:
                self.place.pristine = False  # it is refused until it is recovered
                with (
                    mock.patch.object(by.lane, "_mark", side_effect=failpoints.Crash("cut")),
                    suppress(failpoints.Crash),
                ):
                    by.lane.enrol(by.store, acknowledged=(detail, "ops"))
            else:
                by.lane.enrol(by.store, acknowledged=(detail, "ops"))
            self.unsent, self.lost = answers
        self.say(f"journal {self.losses} was lost ({detail}), and another begun")
        self.start()
        return True

    def do_restart(self) -> None:
        for server in self.servers[:1]:
            server.dead = True
            self.servers.remove(server)
        self.start()

    def do_request(self) -> None:
        if not self.servers:
            self.start()
        server = self.server()
        self.op().process = server
        self.asked(server)

    def do_turn(self) -> None:
        if not self.servers:
            self.start()
        server = self.server()
        self.op().process = server
        self.turn(server)
        self.asked(server)

    def turn(self, server: Server) -> None:
        """What the guard's thread does at each of its turns, its errors included."""
        if not server.threaded or server.turning:
            return
        server.turning = True
        try:
            server.guard.tend()
        except failpoints.Crash:
            raise
        except Exception as error:
            self.say(f"a turn failed: {type(error).__name__}: {str(error)[:90]}")
        finally:
            server.turning = False

    def do_enrol(self) -> None:
        by = Process(self, self.place, "enrol")
        self.op().process = by
        self.say(f"enrolled: {by.lane.enrol(by.store).state}")

    def do_renew(self) -> None:
        by = Process(self, self.place, "renew")
        self.op().process = by
        if by.lane.status(by.store).state == "ok":
            self.say(f"renewed: {by.lane.renew(by.store)}")

    def do_recover(self) -> None:
        by = Process(self, self.place, "recover")
        self.op().process = by
        self.recover(by)

    def recover(self, by: Process) -> None:
        """One whole recovery; what it says it ended is ended, unless somebody came between (R)."""
        place, op = by.place, self.op()
        alone = self._disturbed(op, place)
        done = by.lane.recover(by.store)
        with self.quiet():
            self.observe(op)
            self.say(f"recovered: {done}")
            if alone is None or self._disturbed(op, place) != alone:
                return
            self.recovered(place)

    def _disturbed(self, op: Op, place: Place) -> Any:
        """What changes when another than `op` acts on this place; None while one is at it."""
        others = [one for one in self.ops.values() if one is not op and one.process is not None]
        return None if others else (len(place.restored), self.count)

    def recovered(self, place: Place) -> None:
        with self.quiet():
            with encrypted_store(place.target) as store:
                status = self._reader().status(store)
            if status.state != "ok":
                raise self.violated("R", f"after a recovery the store is {status}")
            for block in self.blocks:
                if block.said == "under way":
                    continue
                for one, _, _ in self._owed(block, place):
                    raise self.violated(
                        "R", f"a recovery left {one}, erased by #{block.op.n} ({block.said})"
                    )

    # -- the end -------------------------------------------------------------------------------

    def settle(self) -> None:
        """Nobody runs any more, the custodian answers, and the time is past. The store is served if
        it was never restored (L), and after one recovery if it was (R). Then each backup."""
        self.down = self.deaf = False
        self.steps.append("-- the end: the custodian answers, and time has passed")
        self.later(BOUND // 1000)
        with self.doing(Op(-1, "main", "the end")):
            place = self.place
            if self.entries == 0:  # nobody enrolled it yet: now somebody does
                one = Process(self, place, "enrol")
                one.lane.enrol(one.store)
                self.observe(self.main)
            for server in self.servers:
                self.turns(server)
                if place.pristine:
                    self.served(server, "L")
            if not place.pristine and (self._refused() or self.draw.random() < 0.5):
                self.once(place, self.servers)
            if self.loses.random() < 0.2 and self.lose_journal():
                for server in self.servers:
                    self.turns(server)
                if self._refused():
                    self.once(self.place, self.servers)
            self.draw.shuffle(self.backups)
            for backup in list(self.backups):
                self.restore(backup, self.draw.choice(("under", "elsewhere")))
                for server in self.servers:
                    self.turns(server)
                if self._refused() or self.draw.random() < 0.3:
                    self.once(self.place, self.servers)
                if self.returns.random() < 0.2 and self.come_back():
                    for server in self.servers:
                        self.turns(server)
                    if self._refused():
                        self.once(self.place, self.servers)
                if self.draw.random() < 0.3:
                    self.later(self.draw.choice((BOUND // 1000, DAY_S)))
        self.rules = False  # the chain's own check asks the same of a round's grades
        with self.quiet():
            self.read_all()
            with encrypted_store(self.place.target) as store:
                verified = store.verify(notes=True)
            if not verified["ok"]:
                raise self.violated("J", f"the store's own chain does not verify: {verified}")

    def _refused(self) -> bool:
        return any(server.guard.code is not None for server in self.servers)

    def later(self, seconds: float = EVERY_S + 1) -> None:
        self.scheduler.now += int(seconds * 1000)

    def turns(self, server: Server) -> None:
        for _ in range(2):
            self.later()
            self.turn(server)
            self.asked(server)

    def served(self, server: Server, letter: str) -> None:
        if server.guard.code is not None:
            raise self.violated(
                letter, f"{server.name} still refuses: {server.guard.code} {server.guard.detail}"
            )

    def once(self, place: Place, servers: Sequence[Server]) -> None:
        """One recovery, then another that has nothing to do; every server serves again."""
        one = Process(self, place, "recover")
        try:
            done = one.lane.recover(one.store)
        except MendariError as error:
            raise self.violated("R", f"a recovery is refused: {error}") from None
        self.observe(self.main)
        self.say(f"recovered: {done}")
        self.recovered(place)
        entries = self.entries
        more = one.lane.recover(one.store)
        if more.rolled or more.erased or self.entries != entries:
            raise self.violated("R", f"a second recovery had something to do: {more}")
        for server in servers:
            self.turns(server)
            self.served(server, "R")
        self.reap()

    def read_all(self) -> None:
        """Every generation, by a reader of each and by the format's own `follow` (J)."""
        mine = self._reader()
        held = mine._held()
        if held is None or not lane._begun(held):
            return
        for generation in range(1, held.generation + 1):
            told = self.kept.trusted(mine.deployment, generation)
            assert told is not None
            data = {name: io.BytesIO(mine._bytes(generation, name)) for name in journal.LANES}
            try:
                found = journal.follow(data, told)
            except journal.JournalRefused as refused:
                raise self.violated("J", f"generation {generation}: {refused.code}") from None
            if generation < held.generation and set(found.sealed) != set(journal.LANES):
                raise self.violated("J", f"generation {generation} was left unsealed")


def history(folder: Path, kind: str, parts: Parts, seed: int, size: int = 24) -> World:
    """One history from `seed`, of about `size` operations, its files removed after."""
    folder.mkdir()
    world = World(folder, kind, parts, seed, size)
    try:
        world.run()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return world


# -- a restore with no journal -------------------------------------------------------------------


class Damaged:
    """A session that cannot read one table, as where a page of it is damaged: the driver's own
    error, which on Postgres ends the transaction. Or (`an older page`) no event before `end`."""

    def __init__(self, db: Any, table: str, end: int = 0):
        self._db, self._table, self._end = db, table, end

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        if self._table == "an older page":
            if "FROM audit_events WHERE seq = ?" in sql and params[0] < self._end:
                sql = "SELECT seq FROM synthetic_damaged"
                params = ()
        else:
            sql = sql.replace(f"FROM {self._table} ", "FROM synthetic_damaged ")
        rows: list[dict[str, Any]] = self._db.all(sql, params)
        return rows


KEPT = {"decide": 5, "note": 2, "round": 2, "erase": 3, "erase_note": 3, "purge": 2, "cut": 2,
        "close": 2, "lose": 3, "backup": 3, "time": 3}  # fmt: skip
ROWS = {"decision_inputs": "decision_id", "notes": "id", "written_items": "id"}


class KeptWorld:
    """A store with no journal, one operation at a time, rows lost with no event among them. Then
    each of its backups is restored beside it, and what was erased since is erased again from it,
    now and then with a table of it damaged. The invariants:

    - **K, what an event names is not served.** Of what Mendari erased after the backup nothing is
      left in the restored store, whatever rows the kept one lost since. The one exception is
      said: a round of whose texts the kept chain says how many were erased and not which, their
      rows gone (`uncounted`). So is a chain that cannot be read, which says nothing.
    - **A, nothing else is.** What was only lost is live again, and listed where the kept
      database's rows can be read. A round closed since takes all its texts.
    - **E, it ends.** The next comparison finds nothing left (with a damaged table, the one
      after it: a table is no longer read once nothing here asks for its rows), every event added
      is one a site's restore accepts, and the restored chain verifies as the backup's did."""

    def __init__(self, folder: Path, kind: str, parts: Parts, seed: int, size: int):
        self.folder, self.kind, self.parts = folder, kind, parts
        self.seed, self.size, self.draw = seed, size, random.Random(f"kept/{seed}")
        self.steps: list[str] = []
        self.erased: dict[Target, int] = {}  # what an erasure of Mendari's took, and at which step
        self.lost: set[Target] = set()
        self.closed: dict[str, int] = {}
        self.backups: list[tuple[int, Any]] = []

    def violated(self, letter: str, what: str) -> Violation:
        steps = "\n".join(self.steps)
        return Violation(f"{letter}: {what}\nseed {self.seed} on {self.kind}:\n{steps}")

    def run(self) -> None:
        time = Scheduler(self.seed)
        with ExitStack() as stack:
            for context in (
                ids.seeded(self.seed),
                clock.override(utc=time.utc, monotonic=time.monotonic, chain_uses_clock=True),
                mock.patch.object(written_store, "check_stored", lambda *_: (None, 0)),
                mock.patch.object(_retention, "PURGE_BATCH", self.draw.choice((1, 2, 3))),
                mock.patch.object(again, "PAGE", 1),
            ):
                stack.enter_context(context)
            self.databases = Databases(self.folder, self.kind, stack)
            target = self.databases.fresh()
            self.store = stack.enter_context(encrypted_store(target))
            self.place = Place("kept", target, 0, pristine=True)
            stack.callback(self.place.reader.close)
            for step in range(1, self.size + 1):
                name = "decide" if step == 1 else self.draw.choices(
                    list(KEPT), list(KEPT.values()))[0]  # fmt: skip
                time.now += 1000
                self.steps.append(f"{step:>4} {name}")
                with suppress(MendariError, KeyboardInterrupt):
                    self.do(name, time)
                gone = self.place.look(step)
                self.steps[-1] += f": {World._named(gone)} gone"
                if name == "lose":
                    self.lost |= gone
                else:
                    self.erased |= dict.fromkeys(gone, step)
                    self.closed |= {key: step for what, key in gone if what == "round"}
                if name == "backup":
                    content = self.databases.backup(target, len(self.backups))
                    self.backups.append((step, content))
            for step, content in self.backups:
                self.restored(step, content, stack)

    def one(self, kind: str) -> str:
        found = sorted(key for what, key in self.place.since if what == kind)
        if not found:
            raise MendariError("there is none")
        return self.draw.choice(found)

    def do(self, name: str, time: Scheduler) -> None:
        store = self.store
        if name == "decide":
            made = Decision(self.parts.triage, store=store)(message("synthetic")).id
            store.record_feedback(made, rating="up", reporter="rater", note="synthetic note")
        elif name == "note":
            store.record_feedback(
                self.one("input"), rating="up", reporter="rater", note="synthetic"
            )
        elif name == "round":
            WrittenStore(store).create_round(
                CLINIC, self.parts.writer, RUBRIC, self.parts.run, sample=3, created_by="ops"
            )
        elif name == "erase":
            store.erase_input(self.one("input"), erased_by="operator", reason="request")
        elif name == "erase_note":
            store.erase_note(self.one("note"), erased_by="operator", reason="error")
        elif name == "purge":
            store.purge(self.draw.choice((0, 1, 2)), source="command")
        elif name == "cut":
            self.cut(
                self.draw.choice((store.purge_written, partial(store.purge, source="command")))
            )
        elif name == "close":
            WrittenStore(store).close(self.one("round"), by="operator")
        elif name == "time":
            time.now += self.draw.choice((1, DAY_S, 2 * DAY_S)) * 1000
        elif name == "lose":
            self.lose()

    def cut(self, purge: Callable[..., Any]) -> None:
        """A retention run whose process ends between two of its batches."""
        left, whole = [self.draw.randrange(1, 5)], self.store.recording

        def recording(find: Any) -> Any:
            left[0] -= 1
            if left[0] < 0:
                raise KeyboardInterrupt
            return whole(find)

        with mock.patch.object(self.store, "recording", recording):
            purge(0)

    def lose(self) -> None:
        """Rows gone with no event, erased ones and live ones alike: a table's, or some."""
        table = self.draw.choice(list(ROWS))
        key, share = ROWS[table], self.draw.choice((0.5, 1.0))
        with self.store._db.session(exclusive=True) as db:
            for row in db.all(f"SELECT {key} AS id FROM {table} ORDER BY {key}"):
                if self.draw.random() < share:
                    if table == "written_items":
                        db.all("DELETE FROM written_assignments WHERE item_id = ?", (row["id"],))
                    db.all(f"DELETE FROM {table} WHERE {key} = ?", (row["id"],))

    def restored(self, step: int, content: Any, stack: ExitStack[bool | None]) -> None:
        target = self.databases.fresh()
        encrypted_store(target).close()
        self.databases.restore(content, target)
        place = Place("restored", target, 0, pristine=False)
        stack.callback(place.reader.close)
        ended = place.end
        damage = self.draw.choice(("", "", "", *ROWS, "audit_events", "an older page"))
        # As the site gives it, and as a person may.
        end = ended if damage == "an older page" or self.draw.random() < 0.5 else None
        self.steps.append(
            f"-- the backup of step {step} is restored, {damage or 'nothing'} damaged"
        )

        def compared(store: AuditStore) -> tuple[again.Comparison, int]:
            with self.store._db.snapshot() as kept, store._db.snapshot() as mine:
                read: Any = Damaged(kept, damage, again.placed(ended)[0]) if damage else kept
                found = again.compare(read, mine, end)
                last = again.placed(found.anchor)[0]
            with self.store._db.snapshot() as kept, store._db.snapshot() as mine:
                again.only_these(kept, mine, last, end)
            return found, last

        with encrypted_store(target) as store:
            before, sound = set(place.since), store.verify(notes=True)["ok"]
            try:
                found, _ = compared(store)
            except again.KeptSaysNothing:
                if damage != "audit_events":
                    raise self.violated("K", "a chain that can be read says nothing") from None
                return
            if damage == "audit_events":
                raise self.violated("K", "a chain that cannot be read was read")
            again.apply(store, found.lost)
            if (
                damage and damage != "an older page"
            ):  # what is erased by now is not asked for: more of the rest may be read
                again.apply(store, compared(store)[0].lost)
            place.look(1)
            with self.store._db.snapshot() as db:
                rows = {str(row["id"]) for row in db.all("SELECT id FROM written_items")}
            for one in place.since:
                if one[0] == "round":
                    continue  # open again, and it holds no text but its items'
                said = (  # a text whose emptied row is there is known to be erased
                    one[0] == "written_item"
                    and place.round_of[one[1]] in found.uncounted
                    and (one[1] not in rows or found.damaged)
                )
                if self.erased.get(one, 0) > step and not said:
                    raise self.violated("K", f"{one} is served, erased at step {self.erased[one]}")
            taken = before - set(place.since)
            for one in taken:
                closed = one[0] == "written_item" and place.round_of[one[1]] in self.closed
                if self.erased.get(one, 0) <= step and not closed:
                    raise self.violated("A", f"{one} was erased again, and nobody had erased it")
            listed = {(what, key) for what, key in found.unexplained}
            lost = {one for one in place.since if one in self.lost and one[0] != "round"}
            if listed - set(place.since) or (
                damage in ("", "an older page") and not lost <= listed
            ):
                raise self.violated("A", f"{lost ^ listed} are not listed as what was lost")
            try:
                more, _ = compared(store)
            except MendariError as refused:
                raise self.violated("E", f"the site's restore stops: {refused}") from None
            if more.pending or store.verify(notes=True)["ok"] is not sound:
                raise self.violated("E", f"left after it: {more.pending}")


def kept_history(folder: Path, kind: str, parts: Parts, seed: int, size: int = 24) -> KeptWorld:
    """One history of a store with no journal, and the restore of each of its backups."""
    folder.mkdir()
    world = KeptWorld(folder, kind, parts, seed, size)
    try:
        world.run()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return world


__all__ = ["Damaged", "KeptWorld", "Parts", "Violation", "World", "history", "kept_history"]
