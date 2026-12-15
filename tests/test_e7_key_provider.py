# SPDX-License-Identifier: Apache-2.0
"""The scoped key provider's trial (ADR-0041, section 2; E7 plan, section 3), in simulated time.

The manager is synthetic and in this process: these tests hold the client's protocol, its faults
and its bounds, and say nothing of a real manager (`notes/plans/e7-key-provider-trial.md`, whose
figures are the constants here)."""

from __future__ import annotations

import asyncio
import contextlib
import math
import traceback
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import fields, replace
from typing import Any, NamedTuple

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mendari.core import clock
from tests.support import e7_key_provider as trial
from tests.support.e7_key_provider import (
    Envelope,
    FakeDatabase,
    Held,
    KeyClient,
    KeyFault,
    Kind,
    Place,
    Scope,
    SyntheticManager,
    WrappedKey,
    simulate,
)

TEXT = b"synthetic: refill request, no symptoms"
COLUMN = "decision_inputs.body"
ROW = trial.framed("row-1", "parent-1")  # owners A and B both hold a row of this id
MANAGER, READER, WRITER = "operator", "reader", "writer"


class World(NamedTuple):
    manager: SyntheticManager
    client: KeyClient
    database: FakeDatabase


def world() -> World:
    manager, database = SyntheticManager(), FakeDatabase()
    return World(manager, KeyClient(manager, under_lock=database.locked), database)


class Kept(NamedTuple):
    place: Place
    envelope: Envelope


async def scope_of(w: World, owner: str, purpose: str = "case") -> tuple[Scope, WrappedKey]:
    """A new version for an owner, granted to everyone here, and its data key."""
    scope = w.manager.add_version(owner, purpose)
    w.manager.grant(MANAGER, scope, "provision", "rotate", "revoke")
    w.manager.grant(WRITER, scope, "seal")
    w.manager.grant(READER, scope, "open")
    return scope, await w.client.provision(MANAGER, scope)


async def seal(w: World, scope: Scope, wrapped: WrappedKey, **place: Any) -> Kept:
    at = Place(scope, **({"column": COLUMN, "associated": ROW} | place))
    held = await w.client.hold(WRITER, scope, "seal", wrapped)
    return Kept(at, w.client.seal(held, at, TEXT))


async def kept_for(w: World, owner: str) -> Kept:
    return await seal(w, *await scope_of(w, owner))


async def owners(w: World, count: int) -> list[Kept]:
    return [await kept_for(w, f"clinic-{n:03}") for n in range(count)]


async def settled(calls: list[Awaitable[Any]]) -> Counter[str]:
    """How each call ended: `ok`, or the class that refused it."""
    ends = await asyncio.gather(*calls, return_exceptions=True)
    assert all(isinstance(end, KeyFault) for end in ends if isinstance(end, BaseException))
    return Counter(type(end).__name__ if isinstance(end, KeyFault) else "ok" for end in ends)


def fresh(w: World) -> KeyClient:
    """Another process: nothing cached, no lease."""
    return KeyClient(w.manager, under_lock=w.database.locked)


# -- separation -----------------------------------------------------------------------------------


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
@pytest.mark.parametrize("name", [field.name for field in fields(Envelope)])
def test_an_envelope_with_any_one_field_of_another_fails_closed(name: str, warm: bool) -> None:
    """A and B hold the same row id, purpose and column. One field of A's envelope is replaced
    by a genuine one from elsewhere (`format`, which has one value, by one nobody writes). The
    reader is authorized for every scope, so it is the envelope that is refused, read where it is
    kept or where it now says it belongs."""

    async def run() -> None:
        w = world()
        scope, wrapped = await scope_of(w, "clinic-a")
        mine = await seal(w, scope, wrapped)
        other_owner = await kept_for(w, "clinic-b")
        donors = {
            "purpose": await seal(w, *await scope_of(w, "clinic-a", "credential")),
            "column": await seal(w, scope, wrapped, column="notes.body"),
            "associated": await seal(
                w, scope, wrapped, associated=trial.framed("row-2", "parent-1")
            ),
            "version": await kept_for(w, "clinic-a"),
        }
        donor = donors.get(name, other_owner).envelope
        value = "mendari-e7-trial/2" if name == "format" else getattr(donor, name)
        assert value != getattr(mine.envelope, name)
        one: dict[str, Any] = {name: value}
        swapped = replace(mine.envelope, **one)
        said = Place(
            Scope(swapped.owner, swapped.purpose, swapped.version),
            swapped.column,
            swapped.associated,
        )
        client = w.client if warm else fresh(w)
        if warm:
            for kept in (mine, other_owner, *donors.values()):
                assert await client.read(READER, kept.place, kept.envelope) == TEXT
        for place in (mine.place, said):
            with pytest.raises(trial.KeyInvalid):
                await client.read(READER, place, swapped)
        assert await client.read(READER, mine.place, mine.envelope) == TEXT

    simulate(run)


def test_a_whole_envelope_never_opens_in_another_owner_s_row() -> None:
    async def run() -> None:
        w = world()
        a, b = await owners(w, 2)
        assert (a.place.associated, a.place.column) == (b.place.associated, b.place.column)
        for place, envelope in ((a.place, b.envelope), (b.place, a.envelope)):
            with pytest.raises(trial.KeyInvalid):
                await w.client.read(READER, place, envelope)

    simulate(run)


def test_a_key_held_opens_no_envelope_that_names_another() -> None:
    """The hold was had for the true wrapped key, so the data key would open the value."""

    async def run() -> None:
        w = world()
        mine, other = await owners(w, 2)
        held = await w.client.hold(READER, mine.place.scope, "open", mine.envelope.wrapped)
        assert w.client.open(held, mine.place, mine.envelope) == TEXT
        for swapped in (
            replace(mine.envelope, key_reference=other.envelope.key_reference),
            replace(mine.envelope, wrapped_key=other.envelope.wrapped_key),
        ):
            with pytest.raises(trial.KeyInvalid):
                w.client.open(held, mine.place, swapped)
        with pytest.raises(trial.KeyUnauthorized):  # nor another scope's, nor for another use
            w.client.open(held, other.place, other.envelope)
        with pytest.raises(trial.KeyUnauthorized):
            w.client.seal(held, mine.place, TEXT)

    simulate(run)


def test_a_hold_taken_to_seal_neither_opens_nor_seals_for_another_owner() -> None:
    async def run() -> None:
        w = world()
        mine, other = await owners(w, 2)
        held = await w.client.hold(WRITER, mine.place.scope, "seal", mine.envelope.wrapped)
        again = w.client.seal(held, mine.place, TEXT)
        assert await w.client.read(READER, mine.place, again) == TEXT
        with pytest.raises(trial.KeyUnauthorized):
            w.client.open(held, mine.place, mine.envelope)
        with pytest.raises(trial.KeyUnauthorized):
            w.client.seal(held, other.place, TEXT)

    simulate(run)


@pytest.mark.parametrize("name", ["owner", "purpose", "version"])
def test_the_value_s_tag_covers_its_scope_even_where_two_scopes_share_a_data_key(
    name: str,
) -> None:
    """Every other layer is taken away: the manager wrapped one data key for both scopes, the
    reader may open both, and the moved envelope says where it was put. Only the tag is left."""

    async def run() -> None:
        w = world()
        mine, _ = await scope_of(w, "clinic-a")
        owner, purpose = {
            "owner": ("clinic-b", "case"),
            "purpose": ("clinic-a", "credential"),
            "version": ("clinic-a", "case"),
        }[name]
        data_key = b"k" * 32
        wrapped = await w.manager.wrap(MANAGER, mine, data_key)
        kept = await seal(w, mine, wrapped)
        other, _ = await scope_of(w, owner, purpose)
        assert [f.name for f in fields(Scope) if getattr(mine, f.name) != getattr(other, f.name)]
        for_other = await w.manager.wrap(MANAGER, other, data_key)
        moved = replace(
            kept.envelope,
            owner=other.owner,
            purpose=other.purpose,
            version=other.version,
            key_reference=for_other.reference,
            wrapped_key=for_other.body,
        )
        with pytest.raises(trial.KeyInvalid):
            await w.client.read(READER, replace(kept.place, scope=other), moved)
        assert await w.client.read(READER, kept.place, kept.envelope) == TEXT

    simulate(run)


def test_a_reference_picks_among_its_own_scope_s_keys_only() -> None:
    """A row of A names B's wrapping key, over a body that key did seal, for A. Only the
    manager's look at whose key it is refuses it."""

    async def run() -> None:
        w = world()
        a, wrapped = await scope_of(w, "clinic-a")
        b, for_b = await scope_of(w, "clinic-b")

        def body(key_of: WrappedKey, scope: Scope) -> bytes:
            bound = trial.framed(scope.owner, scope.purpose, str(scope.version), key_of.reference)
            wrapping = w.manager._wrapping[key_of.reference][1]
            return b"n" * 12 + AESGCM(wrapping).encrypt(b"n" * 12, b"k" * 32, bound)

        good = WrappedKey(wrapped.reference, body(wrapped, a))
        assert await w.manager.unwrap(READER, a, "open", good) == b"k" * 32
        for reference, forged in (
            (for_b.reference, body(for_b, a)),  # another owner's key, bound to this scope
            (wrapped.reference, body(wrapped, b)),  # this scope's key, bound to another
        ):
            with pytest.raises(trial.ManagerError) as refused:
                await w.manager.unwrap(READER, a, "open", WrappedKey(reference, forged))
            assert refused.value.code == "invalid_tag"

    simulate(run)


def test_a_data_key_of_another_length_is_refused_and_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def short(*_: object) -> bytes:
        return b"k" * 16  # AES-128: the cipher would take it

    async def run() -> None:
        w = world()
        scope, wrapped = await scope_of(w, "clinic-a")
        monkeypatch.setattr(w.manager, "unwrap", short)
        with pytest.raises(trial.KeyInvalid):
            await w.client.hold(WRITER, scope, "seal", wrapped)
        assert len(w.client.cache) == 0

    simulate(run)


@pytest.mark.parametrize(("nonce", "tag"), [(11, 16), (0, 16), (12, 15), (12, 0)])
def test_a_misshapen_nonce_or_tag_is_refused_as_any_other(nonce: int, tag: int) -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        e = kept.envelope
        with pytest.raises(trial.KeyInvalid):
            await w.client.read(
                READER, kept.place, replace(e, nonce=e.nonce[:nonce], tag=e.tag[:tag])
            )

    simulate(run)


def test_a_rewrap_leaves_the_value_and_a_new_version_leaves_the_old_readable() -> None:
    async def run() -> None:
        w = world()
        scope, wrapped = await scope_of(w, "clinic-a")
        kept = await seal(w, scope, wrapped)
        w.manager.turn(scope)
        again = await w.client.rewrap(MANAGER, scope, wrapped)
        moved = replace(kept.envelope, key_reference=again.reference, wrapped_key=again.body)
        assert again.reference != wrapped.reference
        assert await w.client.read(READER, kept.place, moved) == TEXT

        assert await w.client.version(READER, "clinic-a", "case") == 1
        second, _ = await scope_of(w, "clinic-a")
        assert await w.client.version(READER, "clinic-a", "case") == second.version == 2
        other = fresh(w)
        assert await other.read(READER, kept.place, kept.envelope) == TEXT
        with pytest.raises(trial.KeyUnauthorized):  # retired: it opens and seals no more
            await other.hold(WRITER, scope, "seal", wrapped)

    simulate(run)


def test_a_signature_verifies_for_its_own_scope_only() -> None:
    async def run() -> None:
        w = world()
        a, b = (w.manager.add_version(o, "release", signing=True) for o in ("clinic-a", "clinic-b"))
        for scope in (a, b):
            w.manager.grant("signer", scope, "sign")
        signature = await w.client.sign("signer", a, b"release 1")
        w.manager.public_key(a).verify(signature, trial.signed_bytes(a, b"release 1"))
        for scope, said in ((b, a), (b, b), (a, b)):
            with pytest.raises(InvalidSignature):
                w.manager.public_key(scope).verify(
                    signature, trial.signed_bytes(said, b"release 1")
                )
        w.manager.revoke_now("signer", a)
        with pytest.raises(trial.KeyUnauthorized):
            await w.client.sign("signer", a, b"release 2")
        assert w.manager.calls["sign"] == 2

    simulate(run)


# -- faults ---------------------------------------------------------------------------------------

FAULTS: dict[trial.Fault, type[KeyFault]] = {
    "unavailable": trial.KeysUnavailable,
    "unauthorized": trial.KeyUnauthorized,
    "unknown_epoch": trial.UnknownEpoch,
    "invalid_tag": trial.KeyInvalid,
    "destroyed": trial.KeyDestroyed,
    "hang": trial.CallHung,
}
KINDS: tuple[Kind, ...] = ("authorize", "unwrap", "wrap", "rewrap", "version", "revoke", "sign")


def test_every_refusal_has_a_class_and_words_of_its_own() -> None:
    classes = [c for c in vars(trial).values() if isinstance(c, type) and issubclass(c, KeyFault)]
    assert set(FAULTS.values()) < set(classes)
    assert len(set(FAULTS.values())) == len(FAULTS)
    assert len({c.words for c in classes}) == len(classes)
    # None is a kind of another, so no handler takes one fault for a second.
    assert all(c.__bases__ == (KeyFault,) for c in classes if c is not KeyFault)


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("kind", KINDS)
def test_each_fault_of_each_call_has_its_class_and_tells_nothing_more(
    kind: Kind, fault: trial.Fault
) -> None:
    async def run() -> None:
        w = world()
        scope, wrapped = await scope_of(w, "clinic-a")
        kept = await seal(w, scope, wrapped)
        signing = w.manager.add_version("clinic-a", "release", signing=True)
        w.manager.grant("signer", signing, "sign")
        calls: dict[Kind, Callable[[], Awaitable[object]]] = {
            "authorize": lambda: w.client.read(READER, kept.place, kept.envelope),
            "unwrap": lambda: w.client.read(READER, kept.place, kept.envelope),
            "wrap": lambda: w.client.provision(MANAGER, scope),
            "rewrap": lambda: w.client.rewrap(MANAGER, scope, wrapped),
            "version": lambda: w.client.version(READER, "clinic-a", "case"),
            "revoke": lambda: w.client.revoke(MANAGER, READER, scope),
            "sign": lambda: w.client.sign("signer", signing, b"release 1"),
        }
        w.manager.faults[kind] = fault
        began = clock.monotonic()
        with pytest.raises(KeyFault) as refused:
            await calls[kind]()
        waited = clock.monotonic() - began
        if fault == "hang" and kind in ("authorize", "unwrap", "version", "sign"):
            # What a request waits for is left before the call itself is given up.
            assert refused.type is trial.ColdMissRefused
            assert waited == pytest.approx(trial.COLD_BOUND_S)
        else:
            assert refused.type is FAULTS[fault]
            assert waited == pytest.approx(trial.CALL_BOUND_S if fault == "hang" else 0)
        # The manager's words reach neither the refusal nor what it was raised from.
        told = "".join(traceback.format_exception(refused.value)) + repr(refused.value)
        assert trial.PLANTED not in told
        assert wrapped.reference not in told
        assert refused.value.__cause__ is None and refused.value.__context__ is None
        await asyncio.sleep(0)  # a load given up ends at the loop's next turn
        assert (w.client.slots.busy, w.manager.busy) == (0, 0)

    simulate(run)


def test_the_conditions_themselves_give_the_same_classes_as_the_faults_set_by_hand() -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        scope, wrapped = kept.place.scope, kept.envelope.wrapped
        with pytest.raises(trial.KeyUnauthorized):
            await w.client.hold("stranger", scope, "open", wrapped)
        never = replace(scope, version=9)
        w.manager.grant(READER, never, "open")
        with pytest.raises(trial.UnknownEpoch):
            await w.client.hold(READER, never, "open", wrapped)
        with pytest.raises(trial.KeyInvalid):
            await w.client.hold(
                READER, scope, "open", replace(wrapped, body=wrapped.body[:-1] + b"\0")
            )
        w.manager.destroy(scope)
        with pytest.raises(trial.KeyDestroyed):
            await w.client.read(READER, kept.place, kept.envelope)

    simulate(run)


@pytest.mark.parametrize("failure", [RuntimeError, OSError, trial.ManagerError])
def test_a_failure_no_adapter_named_is_unavailable_and_unquoted(
    failure: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object) -> int:
        raise failure("teapot", trial.PLANTED)

    async def run() -> None:
        w = world()
        monkeypatch.setattr(w.manager, "version", broken)
        with pytest.raises(trial.KeysUnavailable) as refused:
            await w.client.version(READER, "clinic-a", "case")
        assert refused.value.__context__ is None

    simulate(run)


def test_no_representation_shows_a_key() -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        held = await w.client.hold(READER, kept.place.scope, "open", kept.envelope.wrapped)
        key = w.client.check(held)
        entry = w.client.cache.get(held.key)
        for shown in (repr(held), repr(entry), repr(kept.envelope)):
            assert repr(key) not in shown and key.hex() not in shown

    simulate(run)


# -- cold, warm, coalesced, crowded ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("delay_ms", "waited_ms"), [(0, 0), (10, 20), (100, 200), (500, None)], ids=str
)
def test_a_cold_miss_is_served_within_the_bound_or_counted_as_a_refusal(
    delay_ms: int, waited_ms: int | None
) -> None:
    """A cold miss is two calls, so a manager 125 ms away is already too far: at 500 ms every
    miss is refused, however often it is tried, and each one is in the report."""

    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        client = fresh(w)
        w.manager.delay_s = delay_ms / 1000
        w.manager.calls.clear()
        for attempt in range(1, 4):
            began = clock.monotonic()
            if waited_ms is None:
                with pytest.raises(trial.ColdMissRefused):
                    await client.read(READER, kept.place, kept.envelope)
                assert clock.monotonic() - began == pytest.approx(trial.COLD_BOUND_S)
                assert client.refused == {"ColdMissRefused": attempt}
                await asyncio.sleep(0)
                assert client.slots.busy == 0
            else:
                assert await client.read(READER, kept.place, kept.envelope) == TEXT
                cold = attempt == 1
                assert clock.monotonic() - began == pytest.approx(waited_ms / 1000 if cold else 0)
                # A warm hit asks the manager nothing at all.
                assert w.manager.calls == {"authorize": 1, "unwrap": 1}
            assert client.requests == client.served.total() + client.refused.total() == attempt

    simulate(run)


def test_only_identical_authorized_requests_share_a_load() -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        w.manager.grant("second", kept.place.scope, "open")
        client = fresh(w)
        w.manager.delay_s = 0.010
        w.manager.calls.clear()
        readers = [READER] * 20 + ["second"] * 5 + ["stranger"] * 3
        ends = await settled([client.read(r, kept.place, kept.envelope) for r in readers])
        assert ends == {"ok": 25, "KeyUnauthorized": 3}
        assert w.manager.calls == {"authorize": 3, "unwrap": 2}
        assert len(client.cache) == 2  # one version, an entry for each reader of it
        # What another reader has in the cache is no answer to one who is refused.
        assert (await settled([client.read("stranger", kept.place, kept.envelope)]))["ok"] == 0

    simulate(run)


def test_a_waiter_that_leaves_neither_ends_the_load_nor_leaves_it_running_alone() -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        client = fresh(w)
        w.manager.delay_s = 0.100
        first, second = (
            asyncio.create_task(client.read(READER, kept.place, kept.envelope)) for _ in range(2)
        )
        await asyncio.sleep(0.050)
        first.cancel()
        assert await second == TEXT
        w.manager.faults["authorize"] = "hang"
        other = fresh(w)
        alone = asyncio.create_task(other.read(READER, kept.place, kept.envelope))
        await asyncio.sleep(0.050)
        assert (other.slots.busy, w.manager.busy) == (1, 1)
        alone.cancel()
        await asyncio.wait([alone])
        await asyncio.sleep(0)
        assert (other.slots.busy, w.manager.busy) == (0, 0)

    simulate(run)


# 40 owners at once on 8 slots: what each delay serves within 250 ms, and how long until the last
# is settled, in ms. The note's table.
CROWD = {0: (40, 0), 10: (40, 100), 100: (8, 250), 500: (0, 250)}


@pytest.mark.parametrize("delay_ms", CROWD)
def test_more_owners_than_slots_all_settle(delay_ms: int) -> None:
    """`simulate` raises `Deadlock` where every task waits on another; none does here."""

    async def run() -> None:
        w = world()
        rows = await owners(w, trial.SLOTS + trial.QUEUE)
        client = fresh(w)
        w.manager.delay_s = delay_ms / 1000
        w.manager.peak = 0
        began = clock.monotonic()
        ends = await settled([client.read(READER, k.place, k.envelope) for k in rows])
        served, last_ms = CROWD[delay_ms]
        assert (ends["ok"], ends["ColdMissRefused"]) == (served, len(rows) - served)
        assert clock.monotonic() - began == pytest.approx(last_ms / 1000)
        assert w.manager.peak == trial.SLOTS
        await asyncio.sleep(0)
        assert (client.slots.busy, w.manager.busy) == (0, 0)

    simulate(run)


def test_the_queue_is_bounded_and_past_it_a_request_is_refused_at_once() -> None:
    async def run() -> None:
        w = world()
        rows = await owners(w, 100)
        client = fresh(w)
        w.manager.delay_s = 0.010
        ends = await settled([client.read(READER, k.place, k.envelope) for k in rows])
        assert ends == {"ok": 40, "QueueFull": 60}
        assert client.refused == {"QueueFull": 60}

    simulate(run)


def test_a_hang_is_bounded_and_the_slots_come_back() -> None:
    async def run() -> None:
        w = world()
        rows = await owners(w, 40)
        client = fresh(w)
        w.manager.faults["unwrap"] = "hang"
        began = clock.monotonic()
        ends = await settled([client.read(READER, k.place, k.envelope) for k in rows])
        assert ends == {"ColdMissRefused": 40}
        assert clock.monotonic() - began == pytest.approx(trial.COLD_BOUND_S)
        await asyncio.sleep(0)
        assert (client.slots.busy, w.manager.busy) == (0, 0)
        w.manager.faults.clear()
        assert await client.read(READER, rows[0].place, rows[0].envelope) == TEXT

    simulate(run)


def test_a_hung_load_ends_though_requests_keep_joining_it() -> None:
    """Each waiter leaves at 250 ms, but with another always there the load is never cancelled:
    the bound on the call itself ends it."""

    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        client = fresh(w)
        w.manager.faults["authorize"] = "hang"
        w.manager.calls.clear()

        async def later(at: float) -> bytes:
            await asyncio.sleep(at)
            return await client.read(READER, kept.place, kept.envelope)

        ends = await settled([later(n / 10) for n in range(10)])
        assert ends == {"ColdMissRefused": 8, "CallHung": 2}
        assert w.manager.calls == {"authorize": 1}
        assert clock.monotonic() == pytest.approx(trial.CALL_BOUND_S)

    simulate(run)


@pytest.mark.parametrize("kind", ["version", "sign"])
def test_a_signature_or_a_version_waits_no_longer_than_a_key_the_queue_included(
    kind: Kind,
) -> None:
    async def run() -> None:
        w = world()
        signing = w.manager.add_version("clinic-a", "release", signing=True)
        w.manager.grant("signer", signing, "sign")

        def ask() -> Awaitable[object]:
            if kind == "sign":
                return w.client.sign("signer", signing, b"release 1")
            return w.client.version("signer", "clinic-a", "release")

        w.manager.faults[kind] = "hang"
        ends = await settled([ask() for _ in range(41)])
        assert ends == {"ColdMissRefused": 40, "QueueFull": 1}
        assert clock.monotonic() == pytest.approx(trial.COLD_BOUND_S)
        await asyncio.sleep(0)
        assert (w.client.slots.busy, w.manager.busy) == (0, 0)
        w.manager.faults.clear()
        w.manager.delay_s = 0.100  # two in a row fit, and a third does not
        assert await settled([ask() for _ in range(24)]) == {"ok": 16, "ColdMissRefused": 8}

    simulate(run)


def test_a_revocation_goes_ahead_of_a_full_queue() -> None:
    async def run() -> None:
        w = world()
        scope, _ = await scope_of(w, "clinic-a")
        w.manager.faults["wrap"] = "hang"
        crowd = [asyncio.create_task(w.client.provision(MANAGER, scope)) for _ in range(40)]
        await asyncio.sleep(0.001)
        with pytest.raises(trial.QueueFull):
            await w.client.version(MANAGER, "clinic-a", "case")
        # More of them than there are slots: all are told as the first calls are given up.
        revoked = await settled([w.client.revoke(MANAGER, f"r-{n}", scope) for n in range(20)])
        assert revoked == {"ok": 20}
        assert clock.monotonic() == pytest.approx(trial.CALL_BOUND_S)
        assert await settled(list(crowd)) == {"CallHung": 40}

        # Their own queue has the same bound.
        w.manager.faults["revoke"] = "hang"
        ends = await settled([w.client.revoke(MANAGER, f"r-{n}", scope) for n in range(41)])
        assert ends == {"CallHung": 40, "QueueFull": 1}
        assert w.client.slots.busy == 0

    simulate(run)


def test_the_simulation_tells_a_deadlock() -> None:
    """The control: what the tests above would see if slots were waited for in a circle."""

    async def run() -> None:
        slots = trial.Slots(size=1)
        async with slots, slots:
            pass

    with pytest.raises(trial.Deadlock):
        simulate(run)


# -- the cache ------------------------------------------------------------------------------------


def test_the_cache_keeps_at_most_256_versions_and_drops_the_least_recent() -> None:
    async def run() -> None:
        w = world()
        assert trial.CACHE_VERSIONS == 256
        rows = await owners(w, 260)
        client = fresh(w)
        for kept in rows[:-4]:
            await client.read(READER, kept.place, kept.envelope)
        await client.read(READER, rows[0].place, rows[0].envelope)  # now the most recent
        w.manager.calls.clear()
        for kept in rows[-4:]:
            await client.read(READER, kept.place, kept.envelope)
            assert len(client.cache) == 256
        await client.read(READER, rows[0].place, rows[0].envelope)
        assert w.manager.calls["unwrap"] == 4
        await client.read(READER, rows[1].place, rows[1].envelope)
        assert w.manager.calls["unwrap"] == 5
        assert 0 < client.cache.bytes < trial.CACHE_BYTES

    simulate(run)


def test_the_cache_keeps_at_most_4_mib() -> None:
    cache = trial.KeyCache()
    entry = trial.Entry(b"k" * 32, 1, math.inf, math.inf)

    def key(n: int, size: int) -> trial.Key:
        return READER, Scope("clinic-a", "case", n), "open", WrappedKey(f"r{n:03}", b"w" * size)

    for n in range(100):
        cache.put(key(n, 64 * 1024), entry)
        assert cache.bytes <= trial.CACHE_BYTES
    assert len(cache) == 63
    assert cache.get(key(36, 64 * 1024)) is None and cache.get(key(37, 64 * 1024)) is not None
    cache.put(key(101, trial.CACHE_BYTES), entry)  # larger than the whole: never kept
    assert (len(cache), cache.bytes) == (0, 0)


# -- locks ----------------------------------------------------------------------------------------


def test_no_manager_call_is_made_while_a_database_lock_is_held() -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        scope, wrapped = kept.place.scope, kept.envelope.wrapped
        cold = fresh(w)
        held = await w.client.hold(READER, scope, "open", wrapped)
        w.manager.calls.clear()
        asks: list[Callable[[], Awaitable[object]]] = [
            lambda: cold.read(READER, kept.place, kept.envelope),
            lambda: w.client.hold(READER, scope, "open", wrapped, for_s=28),
            lambda: w.client.provision(MANAGER, scope),
            lambda: w.client.rewrap(MANAGER, scope, wrapped),
            lambda: w.client.version(READER, "clinic-a", "case"),
            lambda: w.client.revoke(MANAGER, READER, scope),
            lambda: w.client.sign("signer", scope, b""),
        ]
        await asyncio.sleep(trial.RENEW_S + 1)  # the lease is due to be confirmed, and good
        async with w.database.exclusive():
            for ask in asks:
                with pytest.raises(trial.CallUnderLock):
                    await ask()
            # What was had before the lock serves under it, its renewal left for later.
            assert w.client.open(held, kept.place, kept.envelope) == TEXT
            assert await w.client.read(READER, kept.place, kept.envelope) == TEXT
            assert w.manager.calls == {}
        await w.client.read(READER, kept.place, kept.envelope)
        assert w.manager.calls == {"authorize": 1}
        assert w.manager.under_lock == []

        # The control: a client that does not look is caught by the manager.
        careless = KeyClient(w.manager, under_lock=lambda: False)
        async with w.database.exclusive():
            await careless.read(READER, kept.place, kept.envelope)
        assert w.manager.under_lock == ["authorize", "unwrap"]

    simulate(run)


def test_joining_a_load_under_a_lock_is_waiting_for_the_manager_too() -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        client = fresh(w)
        w.manager.delay_s = 0.100
        loading = asyncio.create_task(client.read(READER, kept.place, kept.envelope))
        await asyncio.sleep(0.010)
        async with w.database.exclusive():
            with pytest.raises(trial.CallUnderLock):
                await client.read(READER, kept.place, kept.envelope)
        assert await loading == TEXT

    simulate(run)


# -- leases ---------------------------------------------------------------------------------------


async def a_hold(w: World, **options: float) -> tuple[Kept, Held]:
    kept = await kept_for(w, "clinic-a")
    held = await w.client.hold(READER, kept.place.scope, "open", kept.envelope.wrapped, **options)
    return kept, held


def test_an_expired_lease_is_fenced_though_its_reader_has_a_new_one() -> None:
    async def run() -> None:
        w = world()
        kept, held = await a_hold(w)
        await asyncio.sleep(trial.LEASE_S - 0.001)
        assert w.client.open(held, kept.place, kept.envelope) == TEXT
        await asyncio.sleep(0.001)
        with pytest.raises(trial.LeaseLost):
            w.client.open(held, kept.place, kept.envelope)
        assert await w.client.read(READER, kept.place, kept.envelope) == TEXT
        for late in (w.client.check, w.client.renew):
            with pytest.raises(trial.LeaseLost):
                ended = late(held)
                if not isinstance(ended, bytes):
                    await ended

    simulate(run)


def test_a_long_operation_renews_its_lease_or_is_refused() -> None:
    async def run() -> None:
        w = world()
        with pytest.raises(trial.OperationTooLong):
            await a_hold(w, for_s=trial.LEASE_S)
        kept, held = await a_hold(w, for_s=20)
        for _ in range(6):  # two minutes, four times the window
            await asyncio.sleep(20)
            await w.client.renew(held, for_s=20)
            assert w.client.open(held, kept.place, kept.envelope) == TEXT
        w.manager.faults["authorize"] = "unavailable"
        await asyncio.sleep(20)
        with pytest.raises(trial.KeysUnavailable):  # 10 s are left, and it needs 20
            await w.client.renew(held, for_s=20)
        assert w.client.open(held, kept.place, kept.envelope) == TEXT

    simulate(run)


def test_a_lease_too_slow_to_come_does_not_cover_what_it_was_asked_for() -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        w.manager.delay_s = 0.100
        with pytest.raises(trial.OperationTooLong):
            await fresh(w).hold(READER, kept.place.scope, "open", kept.envelope.wrapped, for_s=29.9)

    simulate(run)


def test_a_revocation_here_stops_the_reader_at_once_even_unconfirmed() -> None:
    async def run() -> None:
        w = world()
        kept, held = await a_hold(w)
        scope = kept.place.scope
        w.manager.faults["revoke"] = "unavailable"
        with pytest.raises(trial.KeysUnavailable):
            await w.client.revoke(MANAGER, READER, scope)
        with pytest.raises(trial.LeaseLost):
            w.client.check(held)
        await asyncio.sleep(10 * trial.LEASE_S)
        with pytest.raises(trial.KeyUnauthorized):  # the manager would still say yes
            await w.client.read(READER, kept.place, kept.envelope)
        w.manager.faults.clear()
        await w.client.revoke(MANAGER, READER, scope)
        w.manager.grant(READER, scope, "open")  # and one granted again reads again
        assert await w.client.read(READER, kept.place, kept.envelope) == TEXT

    simulate(run)


@pytest.mark.parametrize(("granted_s", "used_s"), [(10, 10), (30, 30), (60, 30)])
def test_a_lease_lasts_what_the_manager_grants_and_never_past_the_client_s_cap(
    granted_s: float, used_s: float
) -> None:
    async def run() -> None:
        w = world()
        w.manager.window_s = granted_s
        kept, held = await a_hold(w)
        await asyncio.sleep(used_s - 0.001)
        assert w.client.open(held, kept.place, kept.envelope) == TEXT
        await asyncio.sleep(0.001)
        with pytest.raises(trial.LeaseLost):
            w.client.open(held, kept.place, kept.envelope)

    simulate(run)


def test_the_key_s_bytes_leave_the_cache_once_its_lease_ends_or_is_revoked() -> None:
    async def run() -> None:
        w = world()
        a, b, c = await owners(w, 3)
        client = fresh(w)
        await client.read(READER, a.place, a.envelope)
        await asyncio.sleep(trial.LEASE_S)
        assert len(client.cache) == 1  # an idle process has it still, and cannot use it
        await client.read(READER, b.place, b.envelope)
        assert len(client.cache) == 1  # the next request, though another's, drops it
        await client.read(READER, c.place, c.envelope)
        await client.revoke(MANAGER, READER, b.place.scope)
        assert len(client.cache) == 1
        w.manager.faults["revoke"] = "unavailable"
        with pytest.raises(trial.KeysUnavailable):
            await client.revoke(MANAGER, READER, c.place.scope)
        assert (len(client.cache), client.cache.bytes) == (0, 0)

    simulate(run)


def test_a_revocation_the_manager_refuses_takes_nothing_from_the_reader() -> None:
    async def run() -> None:
        w = world()
        kept, held = await a_hold(w)
        scope = kept.place.scope
        w.manager.delay_s = 0.100
        asking = asyncio.create_task(w.client.revoke("stranger", READER, scope))
        await asyncio.sleep(0.050)
        with pytest.raises(trial.LeaseLost):  # denied while the answer is not known
            w.client.check(held)
        with pytest.raises(trial.KeyUnauthorized):
            await w.client.read(READER, kept.place, kept.envelope)
        with pytest.raises(trial.KeyUnauthorized):
            await asking
        w.manager.calls.clear()
        assert w.client.open(held, kept.place, kept.envelope) == TEXT
        assert await w.client.read(READER, kept.place, kept.envelope) == TEXT
        assert w.manager.calls == {}
        assert (len(w.client._revoking), len(w.client._floors)) == (0, 0)  # nothing is kept

        # It lifts no denial that another revocation left or is still asking for.
        w.manager.delay_s = 0.0
        w.manager.faults["revoke"] = "unavailable"
        with pytest.raises(trial.KeysUnavailable):
            await w.client.revoke(MANAGER, READER, scope)
        w.manager.faults.clear()
        with pytest.raises(trial.KeyUnauthorized):
            await w.client.revoke("stranger", READER, scope)
        await asyncio.sleep(3600)
        with pytest.raises(trial.KeyUnauthorized):
            await w.client.read(READER, kept.place, kept.envelope)

    simulate(run)


def test_a_refused_revocation_beside_one_under_way_lifts_nothing() -> None:
    async def run() -> None:
        w = world()
        kept, held = await a_hold(w)
        scope = kept.place.scope
        w.manager.delay_s = 0.100
        good = asyncio.create_task(w.client.revoke(MANAGER, READER, scope))
        await asyncio.sleep(0)
        w.manager.delay_s = 0.010
        with pytest.raises(trial.KeyUnauthorized):
            await w.client.revoke("stranger", READER, scope)
        with pytest.raises(trial.LeaseLost):
            w.client.check(held)
        await good
        with pytest.raises(trial.LeaseLost):
            w.client.check(held)

    simulate(run)


def test_a_revocation_whose_caller_left_is_kept_as_one_unheard() -> None:
    async def run() -> None:
        w = world()
        kept, _ = await a_hold(w)
        w.manager.faults["revoke"] = "hang"
        asking = asyncio.create_task(w.client.revoke(MANAGER, READER, kept.place.scope))
        await asyncio.sleep(0.050)
        asking.cancel()
        await asyncio.wait([asking])
        with pytest.raises(trial.KeyUnauthorized):
            await w.client.read(READER, kept.place, kept.envelope)

    simulate(run)


def test_revoking_again_never_gives_an_earlier_end_than_a_lease_still_has() -> None:
    """A retry after a lost answer, or a second operator: the process that was not told still
    holds its lease, so the end is the same until it has passed."""

    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        scope = kept.place.scope
        client = fresh(w)
        began = clock.monotonic()
        assert await client.read(READER, kept.place, kept.envelope) == TEXT
        first = w.manager.revoke_now(READER, scope)
        w.manager.faults["authorize"] = "unavailable"
        assert w.manager.revoke_now(READER, scope).ends_at == first.ends_at == began + 30
        await asyncio.sleep(20)
        assert await client.read(READER, kept.place, kept.envelope) == TEXT
        again = w.manager.revoke_now(READER, scope)
        assert again.ends_at == first.ends_at and again.fence > first.fence
        # Other readers' ends are their own.
        assert w.manager.revoke_now("second", scope).ends_at == clock.monotonic()
        await asyncio.sleep(10)
        with pytest.raises(trial.KeysUnavailable):
            await client.read(READER, kept.place, kept.envelope)
        assert w.manager.revoke_now(READER, scope).ends_at == clock.monotonic()

    simulate(run)


def test_a_renewal_with_a_shorter_window_leaves_the_end_a_client_may_still_go_by() -> None:
    async def run() -> None:
        w = world()
        kept, held = await a_hold(w)
        scope = kept.place.scope
        w.manager.window_s = 5.0
        await w.manager.authorize(
            READER, scope, "open", held.fence
        )  # renewed, and the answer was lost
        assert w.manager.revoke_now(READER, scope).ends_at == trial.LEASE_S

    simulate(run)


@pytest.mark.parametrize("fault", ["unauthorized", "destroyed"])
def test_a_renewal_refused_ends_the_operations_already_under_way(fault: trial.Fault) -> None:
    async def run() -> None:
        w = world()
        kept, held = await a_hold(w)
        await asyncio.sleep(trial.RENEW_S)
        w.manager.faults["authorize"] = fault
        with pytest.raises(FAULTS[fault]):
            await w.client.read(READER, kept.place, kept.envelope)
        with pytest.raises(trial.LeaseLost):  # 25 s before its lease would have ended
            w.client.open(held, kept.place, kept.envelope)

    simulate(run)


def test_an_answer_given_before_a_revocation_and_heard_after_it_is_worth_nothing() -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        client = fresh(w)
        w.manager.delay_s = 0.100
        loading = asyncio.create_task(client.read(READER, kept.place, kept.envelope))
        await asyncio.sleep(0.180)  # authorized at 50 ms, its key decided on at 150 ms
        w.manager.delay_s = 0.0
        await client.revoke(MANAGER, READER, kept.place.scope)
        with pytest.raises(trial.LeaseLost):
            await loading
        assert len(client.cache) == 0

    simulate(run)


def test_a_confirmed_revocation_is_remembered_past_other_requests() -> None:
    """The requests in between sweep: the late answer must find the revocation still known."""

    async def run() -> None:
        w = world()
        kept, other = await owners(w, 2)
        client = fresh(w)
        w.manager.delay_s = 0.100
        loading = asyncio.create_task(client.read(READER, kept.place, kept.envelope))
        await asyncio.sleep(0.180)
        w.manager.delay_s = 0.0
        await client.revoke(MANAGER, READER, kept.place.scope)
        await asyncio.sleep(0.001)
        await client.read(READER, other.place, other.envelope)
        with pytest.raises(trial.LeaseLost):
            await loading
        assert len(client.cache) == 1

        # And it is forgotten once no lease from before it can live.
        await asyncio.sleep(trial.LEASE_S)
        with pytest.raises(trial.KeyUnauthorized):
            await client.read(READER, kept.place, kept.envelope)
        assert client._floors == {}

    simulate(run)


# The longest a revoked reader went on reading in a process that was not told, in ms: one read
# every 250 ms, the revocation tried at each quarter second of a renewal's cycle. The note's table.
READ_EVERY_S = 0.250
STOPPED_MS = {
    (0, None): 4749,
    (10, None): 4754,
    (100, None): 4799,
    (0, "unavailable"): 29749,
    (10, "unavailable"): 29754,
    (100, "unavailable"): 29849,
    (0, "hang"): 29749,
}


async def stops_after(
    w: World, kept: Kept, revoke_at: float, partition: trial.Fault | None
) -> float:
    """Seconds from the revocation to the last value read."""
    client = fresh(w)
    began = clock.monotonic()
    revoked: list[trial.Revocation] = []

    def revoke() -> None:
        revoked.append(w.manager.revoke_now(READER, kept.place.scope))
        if partition is not None:
            w.manager.faults = dict.fromkeys(KINDS, partition)

    asyncio.get_running_loop().call_at(began + revoke_at, revoke)
    last = -math.inf
    while True:
        try:
            assert await client.read(READER, kept.place, kept.envelope) == TEXT
        except KeyFault:
            assert revoked, "stopped before it was revoked"
            assert last < revoked[0].ends_at
            assert partition is not None or client.refused == {"KeyUnauthorized": 1}
            w.manager.faults = {}
            w.manager.grant(READER, kept.place.scope, "open")
            return last - (began + revoke_at)
        last = clock.monotonic()
        await asyncio.sleep(READ_EVERY_S)


@pytest.mark.parametrize(("delay_ms", "partition"), STOPPED_MS)
def test_how_long_a_revoked_reader_reads_on(delay_ms: int, partition: trial.Fault | None) -> None:
    """Told by its next renewal, or past a partition by its lease's own end: within the window
    either way, and never after the instant the manager said every lease would be over."""

    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        w.manager.delay_s = delay_ms / 1000
        # From 1 ms after the manager has decided the first renewal, the longest before another:
        # reads begin once the key is had, two trips in, and the first past RENEW_S renews.
        trip = delay_ms / 1000
        reads = math.ceil((trial.RENEW_S - 2 * trip) / READ_EVERY_S)
        renewed = 2 * trip + reads * READ_EVERY_S + trip / 2
        offsets = [renewed + 0.001 + n * READ_EVERY_S for n in range(21)]
        worst = max([await stops_after(w, kept, at, partition) for at in offsets])
        bound = trial.LEASE_S if partition else trial.RENEW_S + delay_ms / 1000 + READ_EVERY_S
        assert worst <= bound
        assert round(worst * 1000) == STOPPED_MS[delay_ms, partition]

    simulate(run)


# The same where the manager is reachable and no fault is set, by the round trip from the moment
# of the revocation, in ms. The lease was had at a delay of 0 just before. The note's table.
SLOW_MS = {100: 4750, 240: 4750, 300: 29750, 500: 29750}


async def reads_until_refused(client: KeyClient, kept: Kept) -> float:
    last = -math.inf
    while True:
        try:
            await client.read(READER, kept.place, kept.envelope)
        except KeyFault:
            return last
        last = clock.monotonic()
        await asyncio.sleep(READ_EVERY_S)


@pytest.mark.parametrize("delay_ms", SLOW_MS)
def test_a_renewal_that_cannot_finish_in_the_bound_leaves_the_lease_its_whole_window(
    delay_ms: int,
) -> None:
    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        client = fresh(w)
        await client.read(READER, kept.place, kept.envelope)
        w.manager.delay_s = delay_ms / 1000
        ends_at = w.manager.revoke_now(READER, kept.place.scope).ends_at
        last = await reads_until_refused(client, kept)
        assert round(last * 1000) == SLOW_MS[delay_ms]
        assert last < ends_at

    simulate(run)


def test_a_crowd_at_the_manager_leaves_a_revoked_reader_its_whole_window_too() -> None:
    """The manager answers at once, but every slot and the queue are taken."""

    async def run() -> None:
        w = world()
        kept = await kept_for(w, "clinic-a")
        client = fresh(w)
        await client.read(READER, kept.place, kept.envelope)
        w.manager.faults["wrap"] = "hang"

        async def busy() -> None:
            while True:
                with contextlib.suppress(KeyFault):
                    await client.provision(MANAGER, kept.place.scope)

        crowd = [asyncio.create_task(busy()) for _ in range(trial.SLOTS + trial.QUEUE)]
        await asyncio.sleep(0)
        ends_at = w.manager.revoke_now(READER, kept.place.scope).ends_at
        last = await reads_until_refused(client, kept)
        assert ends_at - 2 * READ_EVERY_S <= last < ends_at
        assert client.served["unconfirmed"] > 0
        for task in crowd:
            task.cancel()
        await asyncio.wait(crowd)

    simulate(run)


# -- what it costs --------------------------------------------------------------------------------


def test_the_calls_of_a_minute_by_kind() -> None:
    """Three owners, each read once a second for a minute and written once: the note's table."""

    async def run() -> None:
        w = world()
        signing = w.manager.add_version("deployment", "log", signing=True)
        w.manager.grant("signer", signing, "sign")
        rows = [await kept_for(w, owner) for owner in ("clinic-a", "clinic-b", "clinic-c")]
        for second in range(60):
            for kept in rows:
                await w.client.read(READER, kept.place, kept.envelope)
            if second % 10 == 0:
                await w.client.sign("signer", signing, str(second).encode())
            await asyncio.sleep(1)
        assert w.manager.calls == {"wrap": 3, "authorize": 39, "unwrap": 6, "sign": 6}
        assert w.client.served == {"cold": 6, "renewed": 33, "warm": 144}
        assert w.client.refused == {}
        assert w.client.requests == 183

    simulate(run)
