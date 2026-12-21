# SPDX-License-Identifier: Apache-2.0
"""A store that may hold erased text again serves nothing (ADR-0042): `ErasureGuard`, in front of
every route but the few that say what is wrong.

A restored backup holds what was erased since it was made, and its trail verifies. So a server
whose store is in a recovery journal (one is configured, or the store's own row says one was)
asks before it answers whether the store lacks an erasure (`core/recovery/lane.py` `status`), and
while it does, or while nobody can tell, answers `503` with the state's code before any route
reads the store: an erased text can leave by many routes, and a list of them would be wrong the
day one is added. `OPEN` names what still answers: health, readiness, sign-in, the console's own
page and the System view's checks.

**When it asks.** Before the first answer. Then, at most every `EVERY_S`, on whichever request
comes first, one read of the store: is the last event this process saw still there, with its
hash, and the last one it knows the journal to name? A database put back under a running server
lacks one of them, and is refused from that moment. While refused the whole question is asked
again at the same interval, so the refusal lifts by itself once the erasures are made again, with
no restart. A thread (`start`) asks the journal as often, and renews a lane nearly full, so no
request waits for the custodian while all is well; where no thread runs, the request asks.

What that leaves: a backup that has the last event seen, put back over an erasure another process
made since the thread last asked, is found at the next time the custodian answers.

**What a stopped process left.** An erasure asked for and not confirmed for longer than one may
take (`lane.ERASE_PREPARED_S`) is made, if what it names is still kept, before the question is
answered: a restored store may be one whose erasure was made and its confirmation lost. A younger
one may be under way; the thread's next turns end it. The journal's next generation is begun for
that, as when a lane is renewed. A change of generation that was cut, or waits for an erasure to
end, is gone on with too, and refuses no request: the store is asked whether it lacks an erasure,
and it does not.

**A custodian that stops answering** refuses erasures, not the server: what it said before still
holds while the store's events are the ones seen then. A server that starts without it is refused.

`mendari mcp`, which answers from a store too, asks the same before each tool (`require`).

With no journal, none of this is installed, and every request is as it was."""

from __future__ import annotations

import logging
import math
import threading

from starlette.types import ASGIApp, Receive, Scope, Send

from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.recovery.custodian import Moved
from mendari.core.recovery.journal import JournalRefused
from mendari.core.recovery.lane import UNKNOWN, ErasureLane, Status, enrolment, status_of
from mendari.errors import ErasuresWaiting, JournalUnreachable, MendariError, Unavailable
from mendari.server.asgi import on_a_thread
from mendari.server.errors import unavailable_response

THREAD = "mendari-erasures"  # the thread, by name
EVERY_S = 5.0  # between two reads of the store, as readiness's
TEND_S = EVERY_S  # between two questions to the journal while all is well
LACKING_S = 60.0  # between two readings of all a refused store keeps, its state unchanged
STOP_WAIT_S = 5.0
FIRST_WAIT_S = 30.0  # for another request's question, while none was answered yet
SERVES = ("ok", "off")
AWAY = ("unreachable", "token", "contended")  # details that say nothing of the store
FULL = "full"  # the one of a store that is served, and whose next erasure is refused

# What answers whatever the state is: exact paths, and the prefixes of sign-in and the console's
# own files. Nothing here reads an input, a note, a decision or a grade.
OPEN = frozenset(
    {
        "/",
        "/favicon.ico",
        "/status",
        "/api/health",
        "/api/health/live",
        "/api/health/ready",
        "/api/auth/me",
        "/api/auth/organization",
        "/api/system/checks",
    }
)
OPEN_UNDER = ("/auth/", "/static/")

logger = logging.getLogger("mendari.recovery")


def guard_for(store: AuditStore) -> ErasureGuard | None:
    """The guard, where the store is in a journal or one is configured; None otherwise."""
    lane = store.recovery
    if lane is None:
        with store._db.snapshot() as db:
            if enrolment(db) is None:
                return None
    return ErasureGuard(store, lane)


class ErasureGuard:
    """Whether the store may be served, kept for `EVERY_S`. One caller asks at a time; the others
    get the last answer."""

    def __init__(self, store: AuditStore, lane: ErasureLane | None):
        self._store, self._lane = store, lane
        self._lock = threading.Lock()
        self._status: Status | None = None
        self._at = 0.0
        self._told = float("-inf")  # when that status was
        self._seen: tuple[int, str] | None = None  # the last event read, and its hash
        self._lacking: tuple[Status, float] | None = None  # a state found to lack, and until when
        # Why the journal took no erasure when last asked: its custodian did not answer (`AWAY`), or
        # it is `FULL`. "" where it would take one.
        self.away = ""
        self._ended = threading.Event()
        self._thread: threading.Thread | None = None

    # -- the question --------------------------------------------------------------------------

    @property
    def code(self) -> str | None:
        """The state the store is refused under, as last found; None while it is served."""
        status = self._status
        return None if status is None or status.state in SERVES else status.state

    @property
    def detail(self) -> str:
        return "" if self._status is None else self._status.detail

    @property
    def journal(self) -> str:
        """For readiness, which anyone may read: whether an erasure would be recorded now."""
        return "unavailable" if self.away or self.code else "ok"

    @property
    def fresh(self) -> bool:
        return self._status is not None and clock.monotonic() - self._at < EVERY_S

    def refusal(self) -> str | None:
        """The code to refuse with, asked again when the last answer is old. Reads the store, so
        never on the event loop."""
        if self.fresh:
            return self.code
        patience = FIRST_WAIT_S if self._status is None else 0.0
        if not self._lock.acquire(timeout=patience):
            return "erasures_unknown" if self._status is None else self.code
        try:
            if not self.fresh:
                self._ask()
            return self.code
        finally:
            self._lock.release()

    def require(self) -> None:
        """Refuse a caller that is not a request while the store is refused."""
        code = self.refusal()
        if code is not None:
            raise ErasuresWaiting(code)

    def _whole(self) -> Status:
        """The whole question; what a stopped process left is ended before it is answered `ok`,
        and the question is then asked again: the store may be another by now."""
        found = status_of(self._store, self._lane)
        if self._lane is None or found.state != "ok":
            return found
        try:
            ended = self._lane.settle(self._store)
        except JournalUnreachable as error:
            return Status("erasures_unknown", error.why)
        except JournalRefused as refused:
            return Status("erasures_unknown", refused.code)
        except Moved:  # another process ended the generation meanwhile: what it left is asked
            return status_of(self._store, self._lane)
        if not ended:
            return found
        logger.warning("%d erasure(s) a stopped process left were ended", ended)
        return status_of(self._store, self._lane)

    def _question(self) -> Status:
        """`_whole`, where a generation's change that was cut is gone on with first: a store that
        lacks no erasure is served whoever finishes it."""
        found = self._whole()
        if self._lane is None or found.state != "erasures_pending":
            return found
        known, until = self._lacking or (None, 0.0)
        if known == found and clock.monotonic() < until:
            return found
        try:
            if self._lane.finish(self._store):
                self._lacking = None
                return Status("ok", "renewal", found.generation)
        except JournalUnreachable as error:
            if found.detail != "witness":  # which says already that the store lacks an erasure
                return Status("erasures_unknown", error.why)
        except Unavailable:
            raise  # the store is busy: nothing was learned of it, and it is asked again
        except (MendariError, JournalRefused) as error:
            logger.warning("the journal was not gone on with (%s)", type(error).__name__)
        self._lacking = found, clock.monotonic() + LACKING_S
        return found

    def _ask(self, found: Status | None = None, asked: float = math.inf) -> None:
        """Read the store's end, and ask the whole question where that is not enough to go on
        serving. `found` is its answer, where the caller asked it already, and `asked` when: where
        another was answered since, either can be the older one, and it is asked again."""
        kept = self._status is not None and self.code is None
        empty = self._seen is None
        try:
            same = self._same()
            # The first event of a store that had none may be a put-back database's: nothing in it
            # says which, so the journal is asked: an answer about the empty one is not enough.
            again = (empty and self._seen is not None) or asked < self._told
            if kept and not same:
                logger.error("the store lacks an event this server read: it was put back")
                self._said(Status("erasures_unknown", "replaced"))
            if again or not (kept and same) or (found is None and self._thread is None):
                found = self._question()
            away = found is not None and found.detail in AWAY
            if found is not None:
                why = found.detail if away or found.detail == FULL else ""
                if why and not self.away:
                    logger.warning("%s: no erasure is made", UNKNOWN[why])
                self.away = why
            if away and kept and same:
                found = None
        except Exception as error:
            # The database does not answer, and the routes say so; nothing was learned of it.
            logger.warning("the store was not read (%s)", type(error).__name__)
            if self._status is None:
                self._said(Status("erasures_unknown", "database"))
            return
        if found is not None:
            self._said(found)
            self._told = clock.monotonic()
        self._at = clock.monotonic()

    def _said(self, status: Status) -> None:
        before, self._status = self._status, status
        if before is None or (before.state, before.detail) != (status.state, status.detail):
            level = logging.INFO if status.state in SERVES else logging.ERROR
            logger.log(level, "recovery journal: %s %s", status.state, status.detail)

    def _same(self) -> bool:
        """Whether the event seen last is still in the store, and the last one the journal is
        known to name; the store's last one now is seen."""
        named = None if self._lane is None else self._lane.witness
        with self._store._db.snapshot() as db:
            row = db.one("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1")
            now = None if row is None else (int(row["seq"]), str(row["hash"]))
            same = True
            for seen in {self._seen, None if named is None else named[1:]} - {None, now}:
                assert seen is not None
                there = db.one("SELECT hash FROM audit_events WHERE seq = ?", (seen[0],))
                same = same and there is not None and there["hash"] == seen[1]
        self._seen = now
        if not same and self._lane is not None:
            self._lane.witness = None  # the journal says again which it is
        return same

    # -- the journal's upkeep ------------------------------------------------------------------

    def tend(self) -> None:
        """The whole question, then the journal's upkeep where the store is served."""
        asked = clock.monotonic()
        found = self._question()  # no request waits for this
        with self._lock:
            self._ask(found, asked)
        if self._lane is None or found.state != "ok" or self.code is not None:
            return
        self._lane.renew(self._store)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=THREAD, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._ended.set()
        if self._thread is not None:
            self._thread.join(STOP_WAIT_S)

    def _run(self) -> None:
        while not self._ended.is_set():
            try:
                self.tend()
            except Exception as error:  # the next turn tries again: the thread never ends on one
                logger.warning("the journal's upkeep failed (%s)", type(error).__name__)
            self._ended.wait(TEND_S)

    # -- the gate ------------------------------------------------------------------------------

    async def handle(self, app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        """One request (`server/asgi.py` `Handled`), refused before sign-in reads the store."""
        path = str(scope["path"])
        if path not in OPEN and not path.startswith(OPEN_UNDER):
            code = self.code if self.fresh else await on_a_thread(self.refusal)
            if code is not None:
                await unavailable_response(path, ErasuresWaiting(code))(scope, receive, send)
                return
        await app(scope, receive, send)
