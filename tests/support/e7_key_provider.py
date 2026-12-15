# SPDX-License-Identifier: Apache-2.0
"""The scoped key provider of ADR-0041, section 2, as a trial (E7 plan, section 3).

`ScopedKeys` is what a key manager's adapter must answer, each call naming an owner, a purpose
and a version. `KeyClient` is the half a deployment would run in front of it: leases, the bounded
cache, the bound on a cold miss. `SyntheticManager` is an in-process manager that keeps its keys
in memory, for tests only. Nothing in the product imports this module, and what it proves is the
client's protocol, never a manager's custody (`notes/plans/e7-key-provider-trial.md`).

`simulate` runs a trial on an event loop whose time only moves when every task waits, so a
500 ms delay costs no time and a deadlock is an error, not a hang.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import math
import selectors
from collections import Counter, OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NoReturn, Protocol, TypeVar

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mendari.core import clock, ids

T = TypeVar("T")

# The trial's parameters (the E7 plan, section 3, and ADR-0041's proposed budgets). LEASE_S,
# RENEW_S and CALL_BOUND_S are this trial's own: the operator chooses the revocation window.
CACHE_VERSIONS = 256
CACHE_BYTES = 4 * 1024 * 1024
SLOTS = 8
QUEUE = 32
COLD_BOUND_S = 0.250  # the wait a request may be made to add, the queue for a slot included
CALL_BOUND_S = 1.0  # one manager call, whoever waits for it
LEASE_S = 30.0  # the revocation window: how long an authorization is used unconfirmed
RENEW_S = 5.0  # the age at which the next use confirms it again
RENEW_RETRY_S = 1.0  # after a renewal the manager did not answer

# -- simulated time -------------------------------------------------------------------------------


class Deadlock(RuntimeError):
    """Every task waits and no timer is set: nothing can ever run again."""


class _Jump(selectors.DefaultSelector):
    """Where the loop would wait for `timeout`, its time moves by it at once."""

    now = 0.0

    def select(self, timeout: float | None = None) -> list[Any]:
        if timeout is None:
            raise Deadlock("every task waits and no timer is set")
        self.now += max(timeout, 0.0)
        return []


class _SimulatedLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self._jump = _Jump()
        super().__init__(self._jump)

    def time(self) -> float:
        return self._jump.now


def simulate(trial: Callable[[], Coroutine[Any, Any, T]], *, seed: int = 41) -> T:
    """Run one trial from time 0, on the engine's clock (`core/clock.py`) set to its loop's."""

    def never(_: float) -> None:
        raise AssertionError("a trial waited on the operating system's clock")

    began = datetime(2026, 12, 15, tzinfo=UTC)
    with asyncio.Runner(loop_factory=_SimulatedLoop) as runner:
        time = runner.get_loop().time
        with (
            ids.seeded(seed),
            clock.override(
                utc=lambda: began + timedelta(seconds=time()), monotonic=time, sleep=never
            ),
        ):
            return runner.run(trial(), context=contextvars.copy_context())


# -- the interface --------------------------------------------------------------------------------

Use = Literal["open", "seal", "provision", "rotate", "sign", "revoke"]
Kind = Literal["authorize", "unwrap", "wrap", "rewrap", "version", "revoke", "sign"]
Code = Literal["unavailable", "unauthorized", "unknown_epoch", "invalid_tag", "destroyed"]
Fault = Literal[Code, "hang"]


@dataclass(frozen=True)
class Scope:
    """What a data key is for: one owner, one purpose, one version (epoch) of it."""

    owner: str
    purpose: str
    version: int


@dataclass(frozen=True)
class WrappedKey:
    """A data key as a row may keep it: the manager's opaque reference and the sealed key."""

    reference: str
    body: bytes


@dataclass(frozen=True)
class Grant:
    """The manager's yes to one reader, scope and use, for `window_s` from when it was asked.
    `fence` rises with every new grant and every revocation; a renewal keeps its own."""

    fence: int
    window_s: float


@dataclass(frozen=True)
class Revocation:
    """Grants below `fence` are dead. A client that cannot hear so may use one until `ends_at`,
    and before then nobody may say the reader has lost access."""

    fence: int
    ends_at: float


class ManagerError(Exception):
    """What an adapter raises. `detail` stands for the manager's own response, which the client
    reads nothing of: only `code` decides, and an unknown one means unavailable."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


class ScopedKeys(Protocol):
    """A key manager's adapter. Each call carries the caller and authorizes it for itself."""

    async def authorize(
        self, caller: str, scope: Scope, use: Use, renewing: int | None = None
    ) -> Grant: ...
    async def unwrap(self, caller: str, scope: Scope, use: Use, wrapped: WrappedKey) -> bytes: ...
    async def wrap(self, caller: str, scope: Scope, data_key: bytes) -> WrappedKey: ...
    async def rewrap(self, caller: str, scope: Scope, wrapped: WrappedKey) -> WrappedKey: ...
    async def version(self, caller: str, owner: str, purpose: str) -> int: ...
    async def revoke(self, caller: str, reader: str, scope: Scope) -> Revocation: ...
    async def sign(self, caller: str, scope: Scope, message: bytes) -> bytes: ...


# -- what a caller is refused with ----------------------------------------------------------------


class KeyFault(Exception):
    """A refusal. Its words are fixed by its class: never a manager's, never a key's."""

    words = "the key was refused"

    def __init__(self) -> None:
        super().__init__(self.words)


class KeysUnavailable(KeyFault):
    words = "the key manager is unavailable"


class KeyUnauthorized(KeyFault):
    words = "the key manager does not authorize this use"


class UnknownEpoch(KeyFault):
    words = "the key manager knows no such version"


class KeyInvalid(KeyFault):
    words = "the sealed value does not authenticate here"


class KeyDestroyed(KeyFault):
    words = "the key was permanently destroyed"


class CallHung(KeyFault):
    words = "the key manager did not answer in time"


class ColdMissRefused(KeyFault):
    words = "the manager's answer did not come within the bound on a request's wait"


class QueueFull(KeyFault):
    words = "too many requests wait for the key manager"


class CallUnderLock(KeyFault):
    words = "a key manager is never asked while a database lock is held"


class LeaseLost(KeyFault):
    words = "the lease ended, was replaced, or its key was dropped"


class OperationTooLong(KeyFault):
    words = "the operation is longer than the lease that covers it"


BY_CODE: dict[str, type[KeyFault]] = {
    "unavailable": KeysUnavailable,
    "unauthorized": KeyUnauthorized,
    "unknown_epoch": UnknownEpoch,
    "invalid_tag": KeyInvalid,
    "destroyed": KeyDestroyed,
}
# A renewal that failed so says nothing of the authorization: the lease runs to its own end.
UNHEARD = (KeysUnavailable, CallHung, ColdMissRefused, QueueFull)

# -- the envelope ---------------------------------------------------------------------------------

FORMAT = "mendari-e7-trial/1"


def framed(*parts: str | bytes) -> bytes:
    """The parts, each after its length, so no two lists of parts make the same bytes."""
    raw = [part.encode() if isinstance(part, str) else part for part in parts]
    return b"".join(len(part).to_bytes(4, "big") + part for part in raw)


@dataclass(frozen=True)
class Place:
    """Where a value is kept, as its reader knows it without asking the value: the scope, the
    table's column and the framed ids of its row and parents."""

    scope: Scope
    column: str
    associated: bytes


@dataclass(frozen=True)
class Envelope:
    format: str
    owner: str
    purpose: str
    version: int
    column: str
    associated: bytes
    key_reference: str
    wrapped_key: bytes = field(repr=False)
    nonce: bytes
    ciphertext: bytes = field(repr=False)
    tag: bytes

    @property
    def wrapped(self) -> WrappedKey:
        return WrappedKey(self.key_reference, self.wrapped_key)


def _bound_to(place: Place) -> bytes:
    """What the value's tag covers. Not its wrapped key: a rewrap leaves the value as it is."""
    scope = place.scope
    return framed(
        FORMAT, scope.owner, scope.purpose, str(scope.version), place.column, place.associated
    )


# -- the client -----------------------------------------------------------------------------------

Key = tuple[str, Scope, Use, WrappedKey]


@dataclass(frozen=True)
class Entry:
    """A data key and the lease it was had under, which is the reader's own: another reader of
    the same version authorizes and unwraps for itself."""

    data_key: bytes = field(repr=False)
    fence: int
    expires: float
    renew_at: float


@dataclass(frozen=True)
class Held:
    """One operation's hold on a key: good while the lease it began under is."""

    reader: str
    scope: Scope
    use: Use
    wrapped: WrappedKey
    fence: int

    @property
    def key(self) -> Key:
        return self.reader, self.scope, self.use, self.wrapped


class KeyCache:
    """Entries by their whole key, least recently used dropped first, under both bounds."""

    def __init__(self, versions: int = CACHE_VERSIONS, max_bytes: int = CACHE_BYTES) -> None:
        self._versions, self._max_bytes = versions, max_bytes
        self._entries: OrderedDict[Key, Entry] = OrderedDict()
        self.bytes = 0

    def __len__(self) -> int:
        return len(self._entries)

    @staticmethod
    def size(key: Key, entry: Entry) -> int:
        """The bytes an entry is charged: its texts and keys, and 64 for its four numbers (a
        Python object's own overhead is not counted)."""
        reader, scope, use, wrapped = key
        texts = (reader, scope.owner, scope.purpose, use, wrapped.reference)
        return sum(len(t.encode()) for t in texts) + len(wrapped.body) + len(entry.data_key) + 64

    def get(self, key: Key) -> Entry | None:
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
        return entry

    def put(self, key: Key, entry: Entry) -> None:
        self.drop(key)
        self._entries[key] = entry
        self.bytes += self.size(key, entry)
        while len(self._entries) > self._versions or self.bytes > self._max_bytes:
            self.drop(next(iter(self._entries)))

    def drop(self, key: Key) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self.bytes -= self.size(key, entry)

    def sweep(self, dead: Callable[[Key, Entry], bool]) -> None:
        for key in [key for key, entry in self._entries.items() if dead(key, entry)]:
            self.drop(key)


class Slots:
    """At most `size` at work and `queue` waiting, in order; one more is refused at once. A
    second queue, as long, goes ahead of the first: revocations wait there (`ahead`)."""

    def __init__(self, size: int = SLOTS, queue: int = QUEUE) -> None:
        self._size, self._queue = size, queue
        self.busy = 0
        self._first: deque[asyncio.Future[None]] = deque()
        self._waiting: deque[asyncio.Future[None]] = deque()

    async def __aenter__(self) -> None:
        await self._take(self._waiting)

    async def __aexit__(self, *_: object) -> None:
        self._release()

    @asynccontextmanager
    async def ahead(self) -> AsyncIterator[None]:
        await self._take(self._first)
        try:
            yield
        finally:
            self._release()

    async def _take(self, line: deque[asyncio.Future[None]]) -> None:
        if self.busy < self._size:
            self.busy += 1
            return
        if len(line) >= self._queue:
            raise QueueFull
        turn = asyncio.get_running_loop().create_future()
        line.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            if turn.cancelled():
                if turn in line:
                    line.remove(turn)
            else:
                self._release()  # handed a slot in the instant it stopped waiting
            raise

    def _release(self) -> None:
        """Hand the slot to the next in line, so nobody can take it in between."""
        while line := self._first or self._waiting:
            turn = line.popleft()
            if not turn.done():
                turn.set_result(None)
                return
        self.busy -= 1


@dataclass
class _Flight:
    """One load of a key, and how many requests wait for it."""

    task: asyncio.Task[Entry]
    waiters: int = 0


class KeyClient:
    """What a process asks for keys. `hold` is the only way to a data key and may ask the
    manager; `seal`, `open` and `check` never do, so they are what runs under a database lock."""

    def __init__(self, manager: ScopedKeys, *, under_lock: Callable[[], bool]) -> None:
        self._manager = manager
        self._under_lock = under_lock
        self.cache = KeyCache()
        self.slots = Slots()
        self._flights: dict[tuple[Key, int | None], _Flight] = {}
        # A revoked reader's lowest fence still good, and until when an older grant could live;
        # infinite where the manager was asked to revoke it and its answer was not heard.
        self._floors: dict[tuple[str, Scope], tuple[float, float]] = {}
        # Revocations asked for here and not answered yet: the reader is denied meanwhile.
        self._revoking: Counter[tuple[str, Scope]] = Counter()
        self.requests = 0
        self.served: Counter[str] = Counter()
        self.refused: Counter[str] = Counter()

    # Leases.

    async def hold(
        self, reader: str, scope: Scope, use: Use, wrapped: WrappedKey, *, for_s: float = 0.0
    ) -> Held:
        """A hold on one key for an operation of `for_s` seconds, every request counted as
        served (`warm`, `cold`, `renewed`, `unconfirmed`) or refused, by class."""
        self.requests += 1
        try:
            how, held = await self._hold((reader, scope, use, wrapped), for_s)
        except KeyFault as fault:
            self.refused[type(fault).__name__] += 1
            raise
        self.served[how] += 1
        return held

    async def renew(self, held: Held, *, for_s: float = 0.0) -> None:
        """Extend a hold for the next `for_s` seconds of a long operation. A lease that ended
        meanwhile is never revived, though the reader may have a new one."""
        again = await self.hold(*held.key, for_s=for_s)
        if again.fence != held.fence:
            raise LeaseLost

    def check(self, held: Held) -> bytes:
        """The data key, while the lease the operation began under lives: checked at each use,
        at the committing write and before a disclosure."""
        entry = self._live(held.key)
        if entry is None or entry.fence != held.fence:
            raise LeaseLost
        return entry.data_key

    async def _hold(self, key: Key, for_s: float) -> tuple[str, Held]:
        if for_s >= LEASE_S:
            raise OperationTooLong
        reader, scope, _, _ = key
        if self._revoking[reader, scope] or self._floor(reader, scope) == math.inf:
            raise KeyUnauthorized
        self._sweep()
        entry = self._live(key)
        if entry is None:
            how, entry = "cold", await self._load(key, None)
        elif self._covers(entry, for_s) and (
            clock.monotonic() < entry.renew_at or self._under_lock()
        ):
            how = "warm"
        elif self._under_lock():
            raise CallUnderLock  # the lease it has stays: only this operation is too long for it
        else:
            how, entry = await self._renewed(key, entry, for_s)
        if not self._covers(entry, for_s):
            raise OperationTooLong
        held = Held(*key, entry.fence)
        self.check(held)  # a revocation may have come between the answer and here
        return how, held

    async def _renewed(self, key: Key, entry: Entry, for_s: float) -> tuple[str, Entry]:
        try:
            return "renewed", await self._load(key, entry)
        except UNHEARD:
            still = self._live(key)
            if still is None or not self._covers(still, for_s):
                raise
            still = replace(still, renew_at=clock.monotonic() + RENEW_RETRY_S)
            self.cache.put(key, still)
            return "unconfirmed", still
        except KeyFault:
            self.cache.drop(key)  # the manager said no: the lease ends now, not at its expiry
            raise

    @staticmethod
    def _covers(entry: Entry, for_s: float) -> bool:
        return clock.monotonic() + for_s < entry.expires

    def _live(self, key: Key) -> Entry | None:
        entry = self.cache.get(key)
        denied = self._revoking[key[0], key[1]] > 0
        return None if entry is None or denied or self._dead(key, entry) else entry

    def _dead(self, key: Key, entry: Entry) -> bool:
        reader, scope, _, _ = key
        return clock.monotonic() >= entry.expires or entry.fence < self._floor(reader, scope)

    def _floor(self, reader: str, scope: Scope) -> float:
        return self._floors.get((reader, scope), (0.0, 0.0))[0]

    def _sweep(self) -> None:
        """Drop what is dead: the keys of ended leases, and the floors no grant can be under."""
        self.cache.sweep(self._dead)
        now = clock.monotonic()
        self._floors = {at: floor for at, floor in self._floors.items() if now < floor[1]}

    # Loading: one flight for identical requests (the same reader, scope, use and wrapped key).

    async def _load(self, key: Key, entry: Entry | None) -> Entry:
        """Wait at most `COLD_BOUND_S` for a key. A load nobody waits for any more is cancelled,
        so a hung call gives its slot back."""
        if self._under_lock():
            raise CallUnderLock
        at = (key, None if entry is None else entry.fence)
        flight = self._flights.get(at)
        if flight is None:
            flight = _Flight(asyncio.create_task(self._fetch(key, entry)))
            flight.task.add_done_callback(lambda task: task.cancelled() or task.exception())
            self._flights[at] = flight
        flight.waiters += 1
        refusal: type[KeyFault]
        try:
            async with asyncio.timeout(COLD_BOUND_S):
                return await asyncio.shield(flight.task)
        except TimeoutError:
            refusal = ColdMissRefused
        except KeyFault as fault:
            refusal = type(fault)  # each waiter raises its own
        finally:
            flight.waiters -= 1
            if flight.task.done() or not flight.waiters:
                flight.task.cancel()
                if self._flights.get(at) is flight:
                    del self._flights[at]
        raise refusal

    async def _fetch(self, key: Key, entry: Entry | None) -> Entry:
        """Authorize, and unwrap unless the key is at hand, in one slot: a load never waits for
        a second slot while it holds one, so owners past the slots cannot deadlock."""
        reader, scope, use, wrapped = key
        async with self.slots:
            asked = clock.monotonic()
            renewing = None if entry is None else entry.fence
            grant = await _bounded(self._manager.authorize(reader, scope, use, renewing))
            data_key = (
                await _bounded(self._manager.unwrap(reader, scope, use, wrapped))
                if entry is None
                else entry.data_key
            )
        if len(data_key) != 32:
            raise KeyInvalid
        # From when it was asked, which is never later than when the manager decided.
        expires = asked + min(grant.window_s, LEASE_S)
        loaded = Entry(data_key, grant.fence, expires, asked + RENEW_S)
        if not self._dead(key, loaded):
            self.cache.put(key, loaded)
        return loaded

    # What goes to the manager every time.

    async def provision(self, caller: str, scope: Scope) -> WrappedKey:
        """A new data key for a version, wrapped. The key itself stays here and is dropped."""
        return await self._ask(
            lambda: self._manager.wrap(caller, scope, AESGCM.generate_key(bit_length=256))
        )

    async def rewrap(self, caller: str, scope: Scope, wrapped: WrappedKey) -> WrappedKey:
        return await self._ask(lambda: self._manager.rewrap(caller, scope, wrapped))

    async def version(self, caller: str, owner: str, purpose: str) -> int:
        return await self._ask_in_time(lambda: self._manager.version(caller, owner, purpose))

    async def sign(self, caller: str, scope: Scope, message: bytes) -> bytes:
        return await self._ask_in_time(lambda: self._manager.sign(caller, scope, message))

    async def revoke(self, caller: str, reader: str, scope: Scope) -> Revocation:
        """End a reader's access to a scope. This process denies it while it asks, and goes on
        denying it if the answer was not heard. If the manager refuses the revocation, nothing
        was revoked, and the reader keeps what it had."""
        if self._under_lock():
            raise CallUnderLock
        at = (reader, scope)
        self._revoking[at] += 1
        try:
            done = await self._revoke(caller, reader, scope)
        except KeyFault as fault:
            if isinstance(fault, UNHEARD):
                self._fence_off(at, math.inf, math.inf)
            raise
        except BaseException:  # its caller left: the manager may have been told
            self._fence_off(at, math.inf, math.inf)
            raise
        finally:
            self._revoking[at] -= 1
            self._revoking += Counter()  # forget those at zero
        # A load asked before the revocation may still land, its lease running from its asking.
        self._fence_off(at, done.fence, clock.monotonic() + LEASE_S)
        return done

    def _fence_off(self, at: tuple[str, Scope], fence: float, until: float) -> None:
        self._floors[at] = (fence, until)
        self._sweep()

    async def _revoke(self, caller: str, reader: str, scope: Scope) -> Revocation:
        """Ahead of everything else that waits: a process is stopped by it elsewhere too."""
        async with self.slots.ahead():
            return await _bounded(self._manager.revoke(caller, reader, scope))

    async def _ask(self, call: Callable[[], Awaitable[T]]) -> T:
        if self._under_lock():
            raise CallUnderLock
        async with self.slots:
            return await _bounded(call())

    async def _ask_in_time(self, call: Callable[[], Awaitable[T]]) -> T:
        """What a request waits for: within its bound, the queue for a slot included."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(COLD_BOUND_S):
                return await self._ask(call)
        raise ColdMissRefused

    # Values. Neither asks the manager.

    def seal(self, held: Held, place: Place, value: bytes) -> Envelope:
        if held.use != "seal" or held.scope != place.scope:
            raise KeyUnauthorized
        nonce = ids.token_bytes(12)
        sealed = AESGCM(self.check(held)).encrypt(nonce, value, _bound_to(place))
        return Envelope(
            FORMAT, place.scope.owner, place.scope.purpose, place.scope.version, place.column,
            place.associated, held.wrapped.reference, held.wrapped.body, nonce,
            sealed[:-16], sealed[-16:],
        )  # fmt: skip

    def open(self, held: Held, place: Place, envelope: Envelope) -> bytes:
        """The value, if it was sealed for this very place under the key held. The envelope's
        own fields are compared with the place, and what opens it is bound to the place."""
        if held.use != "open" or held.scope != place.scope:
            raise KeyUnauthorized
        data_key = self.check(held)
        said = Place(
            Scope(envelope.owner, envelope.purpose, envelope.version),
            envelope.column,
            envelope.associated,
        )
        shaped = len(envelope.nonce) == 12 and len(envelope.tag) == 16
        if envelope.format != FORMAT or said != place or envelope.wrapped != held.wrapped:
            raise KeyInvalid
        value = (
            _opened(data_key, envelope.nonce, envelope.ciphertext + envelope.tag, _bound_to(place))
            if shaped
            else None
        )
        if value is None:
            raise KeyInvalid
        return value

    async def read(self, reader: str, place: Place, envelope: Envelope) -> bytes:
        held = await self.hold(reader, place.scope, "open", envelope.wrapped)
        return self.open(held, place, envelope)


async def _bounded(call: Awaitable[T]) -> T:
    """One manager call within `CALL_BOUND_S`, its failure turned into a class of ours. The
    refusal is raised outside the handler, so no exception chain holds the manager's response."""
    refusal: type[KeyFault]
    try:
        async with asyncio.timeout(CALL_BOUND_S):
            return await call
    except TimeoutError:
        refusal = CallHung
    except ManagerError as error:
        refusal = BY_CODE.get(error.code, KeysUnavailable)
    except Exception:  # an adapter's own failure, whose words may quote a response
        refusal = KeysUnavailable
    raise refusal


def _opened(key: bytes, nonce: bytes, sealed: bytes, bound: bytes) -> bytes | None:
    try:
        return AESGCM(key).decrypt(nonce, sealed, bound)
    except InvalidTag:
        return None


# -- the synthetic manager ------------------------------------------------------------------------

_LOCKED: ContextVar[bool] = ContextVar("e7_key_trial_locked", default=False)


class FakeDatabase:
    """A database's exclusive lock, and nothing else. `locked` says whether the code that asks
    runs inside it, in this task or one it started."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        async with self._lock:
            token = _LOCKED.set(True)
            try:
                yield
            finally:
                _LOCKED.reset(token)

    @staticmethod
    def locked() -> bool:
        return _LOCKED.get()


class SyntheticManager:
    """A key manager in this process, with a wrapping key or a signing key of its own for each
    scope. `delay_s` is a call's round trip, half of it before the manager decides and half after,
    a refusal's too. `window_s` is the lease it grants. `faults` gives a kind of call an answer
    of its own. `calls` counts what arrived, by kind."""

    def __init__(self) -> None:
        self._grants: set[tuple[str, Scope, Use]] = set()
        self._state: dict[Scope, Literal["active", "retired", "destroyed"]] = {}
        self._wrapping: dict[str, tuple[Scope, bytes]] = {}  # by reference
        self._current: dict[Scope, str] = {}
        self._signing: dict[Scope, Ed25519PrivateKey] = {}
        self._leases: dict[int, tuple[str, Scope, Use, float]] = {}  # by fence
        # When the last lease a revoked reader was ever given is over, kept until it is.
        self._ends: dict[tuple[str, Scope], float] = {}
        self._fence = 0
        self.delay_s = 0.0
        self.window_s = LEASE_S
        self.faults: dict[Kind, Fault] = {}
        self.calls: Counter[Kind] = Counter()
        self.under_lock: list[Kind] = []
        self.busy = self.peak = 0

    # What an operator does at the manager itself.

    def add_version(self, owner: str, purpose: str, *, signing: bool = False) -> Scope:
        """The next version, now the active one: the last is retired, which opens still."""
        old = [s for s in self._state if (s.owner, s.purpose) == (owner, purpose)]
        for scope in old:
            if self._state[scope] == "active":
                self._state[scope] = "retired"
        scope = Scope(owner, purpose, len(old) + 1)
        self._state[scope] = "active"
        if signing:
            self._signing[scope] = Ed25519PrivateKey.from_private_bytes(ids.token_bytes(32))
        else:
            self.turn(scope)
        return scope

    def turn(self, scope: Scope) -> None:
        """A new wrapping key for the version. The old one still unwraps."""
        reference = f"synthetic-{ids.token_hex(8)}"
        self._wrapping[reference] = (scope, ids.token_bytes(32))
        self._current[scope] = reference

    def grant(self, caller: str, scope: Scope, *uses: Use) -> None:
        self._grants |= {(caller, scope, use) for use in uses}

    def destroy(self, scope: Scope) -> None:
        self._state[scope] = "destroyed"
        self._wrapping = {at: kept for at, kept in self._wrapping.items() if kept[0] != scope}
        self._signing.pop(scope, None)

    def public_key(self, scope: Scope) -> Ed25519PublicKey:
        return self._signing[scope].public_key()

    # `ScopedKeys`.

    async def authorize(
        self, caller: str, scope: Scope, use: Use, renewing: int | None = None
    ) -> Grant:
        async with self._call("authorize"):
            self._allow(caller, scope, use)
            now = clock.monotonic()
            self._leases = {at: kept for at, kept in self._leases.items() if now < kept[3]}
            fence = renewing
            if fence is None or self._leases.get(fence, ())[:3] != (caller, scope, use):
                self._fence += 1
                fence = self._fence
            # A client that does not hear this answer goes by the one before it.
            before = self._leases[fence][3] if fence in self._leases else now
            ends = max(before, now + self.window_s)
            self._leases[fence] = (caller, scope, use, ends)
            return Grant(fence, self.window_s)

    async def unwrap(self, caller: str, scope: Scope, use: Use, wrapped: WrappedKey) -> bytes:
        async with self._call("unwrap"):
            if use not in ("open", "seal"):
                self._refuse("unauthorized")
            self._allow(caller, scope, use)
            return self._unwrapped(scope, wrapped)

    async def wrap(self, caller: str, scope: Scope, data_key: bytes) -> WrappedKey:
        async with self._call("wrap"):
            self._allow(caller, scope, "provision")
            return self._wrapped(scope, data_key)

    async def rewrap(self, caller: str, scope: Scope, wrapped: WrappedKey) -> WrappedKey:
        async with self._call("rewrap"):
            self._allow(caller, scope, "rotate")
            return self._wrapped(scope, self._unwrapped(scope, wrapped))

    async def version(self, caller: str, owner: str, purpose: str) -> int:
        async with self._call("version"):
            known = [s for s in self._state if (s.owner, s.purpose) == (owner, purpose)]
            if not any(who == caller and scope in known for who, scope, _ in self._grants):
                self._refuse("unauthorized")
            active = [scope.version for scope in known if self._state[scope] == "active"]
            if not active:
                self._refuse("destroyed")
            return active[0]

    async def revoke(self, caller: str, reader: str, scope: Scope) -> Revocation:
        async with self._call("revoke"):
            self._allow(caller, scope, "revoke")
            return self.revoke_now(reader, scope)

    def revoke_now(self, reader: str, scope: Scope) -> Revocation:
        """The revocation itself, as an operator at the manager makes it past any partition.
        Made again, it gives no earlier end: the leases it ended are still in use where no
        renewal has been refused."""
        now, at = clock.monotonic(), (reader, scope)
        self._grants = {kept for kept in self._grants if kept[:2] != at}
        ends = [kept[3] for kept in self._leases.values() if kept[:2] == at]
        self._leases = {n: kept for n, kept in self._leases.items() if kept[:2] != at}
        self._ends = {kept: end for kept, end in self._ends.items() if now < end}
        self._ends[at] = max([now, self._ends.get(at, now), *ends])
        self._fence += 1
        return Revocation(self._fence, self._ends[at])

    async def sign(self, caller: str, scope: Scope, message: bytes) -> bytes:
        async with self._call("sign"):
            self._allow(caller, scope, "sign")
            return self._signing[scope].sign(signed_bytes(scope, message))

    # How it decides.

    @asynccontextmanager
    async def _call(self, kind: Kind) -> AsyncIterator[None]:
        self.calls[kind] += 1
        if FakeDatabase.locked():
            self.under_lock.append(kind)
        self.busy += 1
        self.peak = max(self.peak, self.busy)
        try:
            fault = self.faults.get(kind)
            if fault == "hang":
                await asyncio.get_running_loop().create_future()
            await asyncio.sleep(self.delay_s / 2)
            try:
                if fault is not None:
                    self._refuse(fault)
                yield
            except ManagerError:
                await asyncio.sleep(self.delay_s / 2)
                raise
            await asyncio.sleep(self.delay_s / 2)
        finally:
            self.busy -= 1

    def _allow(self, caller: str, scope: Scope, use: Use) -> None:
        if (caller, scope, use) not in self._grants:
            self._refuse("unauthorized")
        state = self._state.get(scope)
        if state is None:
            self._refuse("unknown_epoch")
        if state == "destroyed":
            self._refuse("destroyed")
        if state == "retired" and use in ("seal", "provision", "sign"):
            self._refuse("unauthorized")

    def _wrapped(self, scope: Scope, data_key: bytes) -> WrappedKey:
        reference = self._current[scope]
        nonce = ids.token_bytes(12)
        bound = framed(scope.owner, scope.purpose, str(scope.version), reference)
        return WrappedKey(
            reference, nonce + AESGCM(self._wrapping[reference][1]).encrypt(nonce, data_key, bound)
        )

    def _unwrapped(self, scope: Scope, wrapped: WrappedKey) -> bytes:
        """The reference only picks among this scope's own keys: a row cannot name another's."""
        kept_for, key = self._wrapping.get(wrapped.reference, (None, b""))
        bound = framed(scope.owner, scope.purpose, str(scope.version), wrapped.reference)
        nonce, sealed = wrapped.body[:12], wrapped.body[12:]
        data_key = _opened(key, nonce, sealed, bound) if kept_for == scope else None
        if data_key is None:
            self._refuse("invalid_tag")
        return data_key

    def _refuse(self, code: str) -> NoReturn:
        """Refuse with a detail as bad as a manager's could be: every reference and key it has."""
        kept = ", ".join(f"{at}={key.hex()}" for at, (_, key) in self._wrapping.items())
        raise ManagerError(code, f"{PLANTED} {kept}")


# What every raw refusal of the synthetic manager holds, for a test to look for.
PLANTED = "synthetic-manager-response"


def signed_bytes(scope: Scope, message: bytes) -> bytes:
    """What a signature covers: the scope beside the message, so it verifies for no other."""
    return framed(FORMAT, "sign", scope.owner, scope.purpose, str(scope.version), message)
