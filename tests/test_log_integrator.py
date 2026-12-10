# SPDX-License-Identifier: Apache-2.0
"""The integrator of the engine's log (ADR-0039, points 1 to 5; notes/plans/e5-log.md, phase 2):
the chain's committed events become leaves, in order and once; the tiles grow by appending; a head
is signed over what was checked, and nothing else.

On SQLite, on Postgres and on Postgres through a pooler. Each log built here is checked by the
specification's own verifier from files written from the tables (`tests/support/log_tables.py`),
which reads nothing of the code that made it. Each rule of the integrator has the fault that would
break it planted here: in the database, in its clock, in a race, or at a fail point.

Every event is synthetic."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import log_format
from mendari.core import clock, failpoints
from mendari.core.audit import AuditStore
from mendari.core.log.heads import newest_head
from mendari.core.log.integrator import MAX_EVENTS, TRIES, Integrator, Turn
from mendari.core.log.tiles import Walk
from mendari.errors import MendariError
from mendari.log_format import EventLeaf, KeyLeaf, LogRefused
from tests.conftest import postgres_target
from tests.support.log_tables import (
    direct,
    heads,
    leaves,
    notes,
    put_back,
    taken,
    trusted,
    verified,
)
from tests.test_idempotency import pooled_database

KEY = bytes(range(32))
NEXT = bytes(range(32, 64))
ORGS = (None, "org-a", "org-b")
START = datetime(2026, 12, 10, 9, tzinfo=UTC)


@pytest.fixture(params=["sqlite", "postgres", "pooled"])
def target(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    """An empty database: a SQLite file, a Postgres schema, or a Postgres database through the
    pooler."""
    if request.param == "sqlite":
        yield str(tmp_path / "log.db")
        return
    with postgres_target() if request.param == "postgres" else pooled_database() as url:
        yield url


@pytest.fixture
def store(target: str) -> Iterator[AuditStore]:
    with AuditStore(target) as opened:
        yield opened


def chained(store: AuditStore, count: int, orgs: tuple[str | None, ...] = ORGS) -> None:
    """`count` events on the chain, the organizations in turn (None: the deployment's own)."""
    entries = [("notice", {"version": f"v{n}", "org": orgs[n % len(orgs)]}) for n in range(count)]
    with store._db.session(exclusive=True) as db:
        store._append_many(db, "notice.acknowledged", entries)


def events(target: str) -> list[tuple[int, str]]:
    with direct(target) as db:
        return [(row[0], row[1]) for row in db.all("SELECT seq, hash FROM audit_events")]


def every_event_is_a_leaf(target: str) -> None:
    """Each committed event is exactly one leaf, in the chain's order."""
    made = [(x.seq, x.event_hash) for x in leaves(target) if isinstance(x, EventLeaf)]
    assert made == sorted(events(target))


class Hands:
    """A clock a test sets, and what the integrator does where it waits."""

    def __init__(self) -> None:
        self.now = START
        self.slept: list[float] = []
        self.on_sleep: Callable[[], None] = lambda: None

    def ahead(self, **by: float) -> None:
        self.now += timedelta(**by)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.ahead(seconds=seconds)
        self.on_sleep()

    @property
    def ms(self) -> int:
        return round(self.now.timestamp() * 1000)


@pytest.fixture
def hands() -> Iterator[Hands]:
    """The process's clock and the chain's, both the test's to move."""
    held = Hands()
    with clock.override(
        utc=lambda: held.now,
        monotonic=lambda: held.now.timestamp(),
        sleep=held.sleep,
        chain_uses_clock=True,
    ):
        yield held


# -- what it makes --------------------------------------------------------------------------------


@pytest.mark.parametrize("count", [1, 255, 256, 257, MAX_EVENTS, 10_000])
def test_a_batch_becomes_leaves_tiles_and_one_signed_head(
    store: AuditStore, target: str, count: int
) -> None:
    chained(store, count)
    integrator = Integrator(store, KEY)
    turns = [integrator.turn()]
    while turns[-1].more:
        turns.append(integrator.turn())
    if count == MAX_EVENTS:  # a full batch: whether more waits is the next turn's to say
        assert turns.pop() == Turn()
    sizes = [min(MAX_EVENTS, count - done) for done in range(0, count, MAX_EVENTS)]
    assert [turn.leaves for turn in turns] == sizes
    assert all(turn.signed and turn.alert is None for turn in turns)
    assert len(sizes) == {10_000: 3}.get(count, 1)
    report = verified(target, KEY)
    assert (report.leaves, report.heads, report.streams) == (
        count + 1,
        len(sizes),
        min(count - 1, 2),
    )
    every_event_is_a_leaf(target)
    assert integrator.turn() == Turn()  # nothing new: nothing written, nothing signed
    assert store.verify()["ok"] is True


def test_batches_of_every_kind_make_the_log_one_batch_would(store: AuditStore, target: str) -> None:
    integrator = Integrator(store, KEY)
    for count in (1, 254, 1, 1, 255, 300, 2):
        chained(store, count)
        assert integrator.turn().leaves == count
        assert verified(target, KEY).leaves == len(events(target)) + 1
    every_event_is_a_leaf(target)


def test_a_log_opened_on_an_empty_chain_signs_its_bridge_and_then_rests(
    store: AuditStore, target: str
) -> None:
    integrator = Integrator(store, KEY)
    assert integrator.turn() == Turn(signed=True)
    assert integrator.turn() == Turn()
    assert verified(target, KEY).leaves == 1


def test_a_slow_log_keeps_one_row_a_partial_tile(tmp_path: Path) -> None:
    target = str(tmp_path / "slow.db")
    with AuditStore(target) as store:
        integrator = Integrator(store, KEY)
        for _ in range(1_000):
            chained(store, 1)
            assert integrator.turn().signed
    with direct(target) as db:
        rows = db.all("SELECT level, idx, width FROM log_tiles ORDER BY level, idx")
    assert rows == [(0, 0, 256), (0, 1, 256), (0, 2, 256), (0, 3, 233), (1, 0, 3)]
    assert verified(target, KEY).heads == 1_000


def test_every_leaf_has_a_nonce_of_its_own(store: AuditStore, target: str) -> None:
    """Even where a batch is made a second time: its first one's nonces went with it."""
    chained(store, 5)
    drawn: list[Any] = []

    def dies(name: str, context: Mapping[str, Any]) -> None:
        drawn.extend(context["nonces"])
        if len(drawn) == 5:
            raise failpoints.Crash(name)

    integrator = Integrator(store, KEY)
    with failpoints.install({"log.integrate.write": dies}):
        with pytest.raises(failpoints.Crash):
            integrator.turn()
        assert integrator.turn().leaves == 5
    chained(store, 5)
    integrator.turn()
    held = [leaf.nonce for leaf in leaves(target) if isinstance(leaf, EventLeaf)]
    assert len(set(held)) == 10 and {len(nonce) for nonce in held} == {16}
    assert len(drawn) == 10 and not set(drawn[:5]) & set(held)


def test_an_organization_whose_name_needs_escapes_keeps_its_walk(
    store: AuditStore, target: str
) -> None:
    odd = ('a"b\\c', "\N{GREEK SMALL LETTER ALPHA}", "", None)
    integrator = Integrator(store, KEY)
    for _ in range(3):
        chained(store, 7, odd)
        integrator.turn()
    verified(target, KEY)  # `org_walk` among its checks
    streams = {leaf.org for leaf in leaves(target) if isinstance(leaf, EventLeaf)}
    assert streams == {'a"b\\c', "\N{GREEK SMALL LETTER ALPHA}", ""}


# -- the checks before signing --------------------------------------------------------------------

ALTERED = {
    "a tile's hash": "UPDATE log_tiles SET hashes = ? WHERE level = 0 AND idx = 1",
    "a tile's width": "UPDATE log_tiles SET width = width + 1 WHERE level = 0 AND idx = 1",
    "an upper tile's hash": "UPDATE log_tiles SET hashes = ? WHERE level = 1 AND idx = 0",
    "a tile gone": "DELETE FROM log_tiles WHERE level = 0 AND idx = 1",
    "the last leaf's nonce": "UPDATE log_leaves SET nonce = ? WHERE leaf = 300",
    "the last leaf's organization": "UPDATE log_leaves SET org = 'org-z' WHERE leaf = 300",
    "the last leaf's walk": "UPDATE log_leaves SET org_prev = 1 WHERE leaf = 300",
    "the last leaf gone": "DELETE FROM log_leaves WHERE leaf = 300",
    "the head's root": "UPDATE log_heads SET root = ?",
    "the head's time": "UPDATE log_heads SET time = time + 1",
    "the head's size": "UPDATE log_heads SET size = size - 1",
    "the head's note": "UPDATE log_heads SET note = replace(note, 'time ', 'time 1')",
    "the head gone": "DELETE FROM log_heads",
    "the first key": "UPDATE settings SET value = 'x' WHERE name = 'log.root'",
    "the first key gone": "DELETE FROM settings WHERE name = 'log.root'",
    "the origin": "UPDATE settings SET value = 'example.org/log' WHERE name = 'log.origin'",
    "the origin gone": "DELETE FROM settings WHERE name = 'log.origin'",
}


@pytest.mark.parametrize("what", ALTERED)
@pytest.mark.parametrize("restarted", [False, True])
def test_nothing_is_signed_over_a_row_altered_in_the_database(
    store: AuditStore, target: str, what: str, restarted: bool
) -> None:
    chained(store, 300)
    integrator = Integrator(store, KEY)
    assert integrator.turn().signed
    sql = ALTERED[what]
    with direct(target) as db:
        params: tuple[Any, ...] = ()
        if "?" in sql:
            column = sql.split(" SET ")[1].split(" ")[0]
            table, where = sql.split()[1], sql.partition(" WHERE ")[2] or "1 = 1"
            held = bytes(db.all(f"SELECT {column} FROM {table} WHERE {where}")[0][0])
            params = (bytes([held[0] ^ 1]) + held[1:],)
        db.all(sql, params)
    before = taken(target)
    chained(store, 3)
    integrator = Integrator(store, KEY) if restarted else integrator
    said = integrator.turn()
    assert (said.alert, said.leaves, said.signed) == ("log.untrusted", 0, False)
    assert said.why
    assert taken(target) == before


@pytest.mark.parametrize("bridged", [0, 5])
def test_an_altered_bridge_is_found(target: str, bridged: int, tmp_path: Path) -> None:
    with AuditStore(target) as store:
        Integrator(store, KEY).turn()
        with direct(target) as db:
            db.all("UPDATE log_leaves SET seq = ? WHERE leaf = 0", (bridged + 1,))
        chained(store, 8)
        assert Integrator(store, KEY).turn().alert == "log.untrusted"


def test_a_head_the_logs_key_did_not_sign_is_found(store: AuditStore, target: str) -> None:
    """Its text is right, and so is its row: whoever wrote it held no key of the log."""
    chained(store, 3)
    Integrator(store, KEY).turn()
    text = log_format.read_note(notes(target)[0]).text
    other = Ed25519PrivateKey.from_private_bytes(NEXT)
    forged = log_format.signed(text, heads(target)[0].origin, [other])
    with direct(target) as db:
        db.all("UPDATE log_heads SET note = ?", (forged,))
    chained(store, 3)
    said = Integrator(store, KEY).turn()
    assert (said.alert, said.leaves, said.why) == ("log.untrusted", 0, "missing_signature at 4")


def test_a_key_that_is_not_the_logs_signs_nothing(
    store: AuditStore, target: str, hands: Hands
) -> None:
    chained(store, 3)
    Integrator(store, KEY).turn()
    chained(store, 3)
    assert Integrator(store, NEXT).turn().alert == "log.untrusted"
    assert hands.slept == []  # reading it again would not change it
    assert len(notes(target)) == 1
    assert Integrator(store, KEY).turn().leaves == 3


def test_a_database_rolled_back_before_the_exported_head_is_refused(
    store: AuditStore, target: str
) -> None:
    """With nothing in memory: the export's head is what holds it, wherever the tree has grown to
    since, and one of another history at a size the tree has passed is refused too."""
    chained(store, 300)
    Integrator(store, KEY).turn()
    early = taken(target)
    chained(store, 300)
    Integrator(store, KEY).turn()
    published = notes(target)[-1]
    assert Integrator(store, KEY, exported=lambda: published).turn() == Turn()

    put_back(target, early)
    assert Integrator(store, KEY, exported=lambda: published).turn().alert == "log.untrusted"
    assert taken(target) == early
    # Whoever rolled it back had another integrator go on past the published head's size.
    Integrator(store, KEY).turn()
    chained(store, 10)
    Integrator(store, KEY).turn()
    assert heads(target)[-1].size > 601
    forked = taken(target)
    chained(store, 1)
    assert Integrator(store, KEY, exported=lambda: published).turn().alert == "log.untrusted"
    assert taken(target) == forked


@pytest.mark.parametrize("key", [KEY, None])
def test_a_database_rolled_back_before_its_first_head_is_refused(
    store: AuditStore, target: str, key: bytes | None
) -> None:
    """With no key there is nothing to verify the published head by: that one was is enough."""
    opened = taken(target)
    chained(store, 3)
    Integrator(store, KEY).turn()
    published = notes(target)[-1]
    put_back(target, opened)
    said = Integrator(store, key, exported=lambda: published).turn()
    assert (said.alert, str(said.why).partition(" ")[0]) == ("log.untrusted", "rolled_back")
    assert taken(target) == opened


def test_an_export_that_holds_no_head_of_this_log_is_refused(store: AuditStore) -> None:
    chained(store, 3)
    Integrator(store, KEY).turn()
    chained(store, 3)
    for text in ("", "no note", "mendari\n1\nx\ntime 1\n\n"):
        said = Integrator(store, KEY, exported=functools.partial(str, text)).turn()
        assert said.alert == "log.untrusted", text


def test_an_export_that_cannot_be_read_stops_the_turn(store: AuditStore, target: str) -> None:
    """Nothing is signed unchecked: the reader's error is the caller's to place, and the next turn
    reads it again."""
    chained(store, 3)

    def broken() -> str | None:
        raise OSError("the export's folder is away")

    integrator = Integrator(store, KEY, exported=broken)
    for _ in range(2):
        with pytest.raises(OSError, match="away"):
            integrator.turn()
    assert notes(target) == []


def test_the_export_is_read_on_the_first_turn_and_once_a_minute(
    store: AuditStore, hands: Hands
) -> None:
    read: list[int] = []

    def exported() -> str | None:
        read.append(hands.ms)
        return None

    integrator = Integrator(store, KEY, exported=exported)
    for _ in range(13):
        integrator.turn()
        hands.ahead(seconds=10)
    assert [(at - read[0]) // 1000 for at in read] == [0, 60, 120]


def test_a_database_rolled_back_before_a_head_in_memory_is_refused(
    store: AuditStore, target: str
) -> None:
    """Nothing was exported: the integrator remembers the last head it committed. A restart forgets
    it, and then nothing here catches the rollback: what ADR-0039 point 4 leaves to a client that
    holds one of the heads."""
    integrator = Integrator(store, KEY)
    chained(store, 3)
    integrator.turn()
    early = taken(target)
    chained(store, 3)
    integrator.turn()
    put_back(target, early)
    assert integrator.turn().alert == "log.untrusted"
    assert taken(target) == early
    # Made again past the remembered head's size, with other nonces: another history.
    chained(store, 3)
    assert Integrator(store, KEY).turn().leaves == 6
    assert integrator.turn().alert == "log.untrusted"


@pytest.mark.parametrize("lost", ["leaves of the same moment", "a heartbeat"])
def test_a_rollback_shows_by_the_size_or_by_the_time_alone(
    store: AuditStore, target: str, hands: Hands, lost: str
) -> None:
    integrator = Integrator(store, KEY)
    chained(store, 3)
    integrator.turn()
    early = taken(target)
    if lost == "a heartbeat":
        hands.ahead(seconds=1)
    else:
        chained(store, 3)
    assert integrator.turn(heartbeat=True).signed
    put_back(target, early)
    for said in (integrator.turn(), integrator.turn(heartbeat=True)):
        assert (said.alert, str(said.why).partition(" ")[0]) == ("log.untrusted", "rolled_back")
    assert taken(target) == early


# -- order ----------------------------------------------------------------------------------------


class Hidden:
    """An event not visible yet, its row out of the table until `shown`."""

    def __init__(self, target: str, place: int):
        self.target = target
        with direct(target) as db:
            self.seq = sorted(row[0] for row in db.all("SELECT seq FROM audit_events"))[place]
            self.row = db.all("SELECT * FROM audit_events WHERE seq = ?", (self.seq,))[0]
            db.all("DELETE FROM audit_events WHERE seq = ?", (self.seq,))

    def shown(self) -> None:
        with direct(self.target) as db:
            marks = ", ".join("?" for _ in self.row)
            always = "OVERRIDING SYSTEM VALUE " if db.postgres else ""
            db.all(f"INSERT INTO audit_events {always}VALUES ({marks})", self.row)


@pytest.mark.parametrize("place", [0, 3, 8])
def test_an_event_made_visible_late_is_waited_for_and_never_passed_over(
    store: AuditStore, target: str, hands: Hands, place: int
) -> None:
    chained(store, 4)
    integrator = Integrator(store, KEY)
    integrator.turn()
    chained(store, 6)
    late = Hidden(target, 4 + min(place, 4))
    before = taken(target)
    said = integrator.turn()
    assert (said.alert, said.leaves, said.signed) == ("log.order", 0, False)
    assert taken(target) == before  # nothing over the hole, nor what came before it
    assert len(hands.slept) == TRIES - 1
    hands.on_sleep = late.shown  # it commits while the integrator waits
    assert integrator.turn() == Turn(leaves=6, signed=True)
    every_event_is_a_leaf(target)
    verified(target, KEY)


def test_an_event_whose_seq_is_not_after_the_last_is_never_a_leaf() -> None:
    """The reads give events by `seq`: only leaves made again from altered rows could meet it."""
    event = {"prev_hash": "a" * 64, "hash": "b" * 64, "created_at": "2026-12-10T09:00:00.000+00:00"}
    for seq in (4, 5):
        with pytest.raises(LogRefused, match="order at 9"):
            Walk(5, "a" * 64, None).follow(9, {**event, "seq": seq}, "")
    assert Walk(5, "a" * 64, None, {"org-a": 7}).follow(9, {**event, "seq": 6}, "org-a") == 7


def test_an_event_earlier_than_the_one_before_it_is_never_a_leaf(
    store: AuditStore, target: str, hands: Hands
) -> None:
    """Nor one whose time is in no form a leaf has: a verifier would refuse the whole log."""
    chained(store, 2)
    for time in ("2020-01-01T00:00:00.000+00:00", "yesterday"):
        with direct(target) as db:
            db.all(
                "UPDATE audit_events SET created_at = ? "
                "WHERE seq = (SELECT MAX(seq) FROM audit_events)",
                (time,),
            )
        assert Integrator(store, KEY).turn().alert == "log.order"
    assert notes(target) == []


# -- time -----------------------------------------------------------------------------------------


def test_a_heads_time_is_never_before_its_newest_leafs(
    store: AuditStore, target: str, hands: Hands
) -> None:
    chained(store, 2)
    newest = hands.ms
    hands.ahead(seconds=-10)  # the signer's clock, 10 s behind the database's
    assert Integrator(store, KEY).turn().signed
    assert heads(target)[-1].time == newest
    hands.ahead(seconds=30)
    chained(store, 1)
    hands.ahead(seconds=5)
    Integrator(store, KEY).turn()
    assert heads(target)[-1].time == newest + 25_000  # past the leaf: the signer's own


def test_a_heads_time_is_never_before_the_head_before_it(
    store: AuditStore, target: str, hands: Hands
) -> None:
    chained(store, 1)
    hands.ahead(seconds=60)
    Integrator(store, KEY).turn()
    signed = heads(target)[-1].time
    hands.ahead(seconds=-40)
    chained(store, 1)
    Integrator(store, KEY).turn()
    assert [head.time for head in heads(target)] == [signed, signed]
    verified(target, KEY)


def test_a_heartbeat_is_signed_only_at_a_later_time(
    store: AuditStore, target: str, hands: Hands
) -> None:
    integrator = Integrator(store, KEY)
    chained(store, 2)
    integrator.turn()
    assert integrator.turn(heartbeat=True) == Turn()  # the same millisecond: skipped
    hands.ahead(milliseconds=-5)
    assert integrator.turn(heartbeat=True) == Turn()
    hands.ahead(milliseconds=6)
    assert integrator.turn(heartbeat=True) == Turn(signed=True)
    said = heads(target)
    assert [head.size for head in said] == [3, 3]
    assert said[0].root == said[1].root and said[1].time == said[0].time + 1
    assert verified(target, KEY).heads == 2
    chained(store, 1)
    assert integrator.turn(heartbeat=True) == Turn(leaves=1, signed=True)


def test_a_clock_that_jumped_holds_the_signer_and_not_the_decisions(
    store: AuditStore, target: str, hands: Hands
) -> None:
    integrator = Integrator(store, KEY)
    chained(store, 2)
    integrator.turn()
    jumped = hands.ms + 3_600_000
    for count in (2, 300, 300):  # the chain goes on, each event at the jumped time
        hands.ahead(hours=1)
        chained(store, count)
        hands.ahead(hours=-1)
        said = integrator.turn()
        assert (said.alert, said.leaves, said.signed) == ("log.clock", count, False)
    assert len(notes(target)) == 1
    hands.ahead(milliseconds=jumped - hands.ms - log_format.SIGNER_AHEAD_MS - 1)
    assert integrator.turn().alert == "log.clock"
    assert integrator.turn(heartbeat=True).alert == "log.clock"
    hands.ahead(milliseconds=1)
    assert integrator.turn() == Turn(signed=True)
    assert heads(target)[-1].time == jumped
    assert heads(target)[-1].size == len(events(target)) + 1
    verified(target, KEY)


def test_a_signer_that_was_down_catches_up_in_order(
    store: AuditStore, target: str, hands: Hands
) -> None:
    integrator = Integrator(store, KEY)
    integrator.turn()
    for _ in range(60):
        chained(store, 5)
        hands.ahead(seconds=1)
    assert integrator.turn() == Turn(leaves=300, signed=True)
    every_event_is_a_leaf(target)
    verified(target, KEY)


# -- no key ---------------------------------------------------------------------------------------


def test_without_a_key_the_tree_is_built_and_one_head_then_covers_it(
    store: AuditStore, target: str
) -> None:
    keyless = Integrator(store, None)
    for count in (3, 300, 1):
        chained(store, count)
        assert keyless.turn() == Turn(leaves=count)
    assert keyless.turn() == Turn()
    assert keyless.turn(heartbeat=True) == Turn()
    assert notes(target) == [] and newest_head(store) is None
    assert Integrator(store, KEY).turn() == Turn(signed=True)
    assert verified(target, KEY).leaves == 305


# What a keyless period lets pass and the first head after it finds, in a log of 600 leaves past a
# head at 11: each is in a row no head covers.
UNSIGNED = {
    "a leaf's hash in a full tile": ("log_tiles", "hashes", "level = 0 AND idx = 1"),
    "a leaf's hash in the last tile": ("log_tiles", "hashes", "level = 0 AND idx = 2"),
    "a node's hash": ("log_tiles", "hashes", "level = 1 AND idx = 0"),
    "a leaf's nonce": ("log_leaves", "nonce", "leaf = 400"),
}


@pytest.mark.parametrize("what", UNSIGNED)
def test_what_was_altered_in_a_keyless_period_is_found_before_the_first_head(
    store: AuditStore, target: str, what: str
) -> None:
    chained(store, 10)
    Integrator(store, KEY).turn()
    chained(store, 589)
    Integrator(store, None).turn()
    table, column, where = UNSIGNED[what]
    with direct(target) as db:
        held = bytes(db.all(f"SELECT {column} FROM {table} WHERE {where}")[0][0])
        db.all(f"UPDATE {table} SET {column} = ? WHERE {where}", (held[:-1] + b"\xaa",))
    said = Integrator(store, KEY).turn()
    assert (said.alert, said.signed) == ("log.untrusted", False)
    assert len(notes(target)) == 1


UNSIGNED_ROWS = {
    "a leaf given another stream": "UPDATE log_leaves SET org = 'org-z' WHERE leaf = 400",
    # With its walk, and no later leaf in the stream it leaves: each stream still walks.
    "a leaf moved to another stream": "UPDATE log_leaves SET org = 'org-z', org_prev = 0 "
    "WHERE leaf = 598",
    "a leaf's walk": "UPDATE log_leaves SET org_prev = 0 WHERE leaf = 400",
    "a leaf gone": "DELETE FROM log_leaves WHERE leaf = 400",
    "an event's link": "UPDATE audit_events SET prev_hash = 'x' WHERE seq = "
    "(SELECT seq FROM log_leaves WHERE leaf = 400)",
}


@pytest.mark.parametrize("what", UNSIGNED_ROWS)
def test_a_leaf_altered_with_its_tiles_in_a_keyless_period_is_held_to_its_event(
    store: AuditStore, target: str, what: str
) -> None:
    """Its tiles are made again to match, as whoever can write the database would: the event's own
    link, the order and the organization's walk are what is left to find it."""
    chained(store, 10)
    Integrator(store, KEY).turn()
    chained(store, 589)
    Integrator(store, None).turn()
    with direct(target) as db:
        db.all(UNSIGNED_ROWS[what])
    if "gone" not in what:
        retiled(target)
    said = Integrator(store, KEY).turn()
    assert (said.alert, said.signed) == ("log.untrusted", False)
    assert len(notes(target)) == 1


def test_a_key_put_in_the_log_before_its_first_head_is_refused(
    store: AuditStore, target: str
) -> None:
    """A key leaf says who signs from there on: with no first key written down, nothing vouches for
    it, and a head over it is one no client would take."""
    chained(store, 10)
    Integrator(store, None).turn()
    with direct(target) as db:
        db.all("INSERT INTO log_leaves (leaf, introduction) VALUES (11, 'x')")
        db.all("UPDATE log_tiles SET width = 12")
    retiled(target)
    for key in (KEY, None):
        assert Integrator(store, key).turn().alert == "log.untrusted"
    assert notes(target) == []


def retiled(target: str) -> None:
    """Each tile made again from the leaves as they now are."""
    levels = log_format.tree_levels([entry_hash(leaf) for leaf in leaves(target)])
    with direct(target) as db:
        for level, number in db.all("SELECT level, idx FROM log_tiles"):
            nodes = b"".join(levels[8 * level][256 * number :][:256])
            at = (nodes, level, number)
            db.all("UPDATE log_tiles SET hashes = ? WHERE level = ? AND idx = ?", at)


def entry_hash(leaf: Any) -> bytes:
    """A leaf's hash, whatever its fields hold: one that has no entry has a hash all the same."""
    try:
        return log_format.leaf_hash(log_format.encoded(leaf))
    except log_format.LogRefused:
        return bytes(32)


def test_a_head_may_cover_more_unsigned_leaves_than_one_batch(
    store: AuditStore, target: str
) -> None:
    chained(store, 2 * MAX_EVENTS + 5)
    keyless = Integrator(store, None)
    while keyless.turn().more:
        pass
    chained(store, 4)
    assert Integrator(store, KEY).turn() == Turn(leaves=4, signed=True)
    assert verified(target, KEY).leaves == 2 * MAX_EVENTS + 10


# -- races ----------------------------------------------------------------------------------------


@contextmanager
def meanwhile(act: Callable[[], Any], point: str = "log.integrate.write") -> Iterator[list[Any]]:
    """What `act` answers where the first integrator to reach `point` is about to write."""
    said: list[Any] = []

    def once(name: str, context: Mapping[str, Any]) -> None:
        if not said:
            said.append(None)  # `act`'s own turn reaches the point too
            said[0] = act()

    with failpoints.install({point: once}):
        yield said


def test_of_two_integrators_racing_one_writes_the_batch(
    store: AuditStore, target: str, caplog: pytest.LogCaptureFixture
) -> None:
    """On Postgres the second does not get the lock and does nothing; on SQLite it commits first,
    and the first drops what it signed and starts again. No head that did not commit is seen: not
    by a reader while both are at it, not in a turn's answer, not in a log line."""
    caplog.set_level(logging.DEBUG)
    chained(store, 5)
    signed: list[str] = []
    seen: list[str | None] = []

    def watched(name: str, context: Mapping[str, Any]) -> None:
        signed.append(context["note"])
        seen.append(newest_head(store))

    with AuditStore(target) as other:
        first, second = Integrator(store, KEY), Integrator(other, KEY)

        with meanwhile(second.turn) as raced, failpoints.install({"log.sign": watched}):
            said = first.turn()
        if target.startswith("postgres"):
            assert raced == [Turn(ran=False)] and said == Turn(leaves=5, signed=True)
        else:
            assert raced == [Turn(leaves=5, signed=True)] and said == Turn()
        assert first.turn() == second.turn() == Turn()
    every_event_is_a_leaf(target)
    committed = notes(target)
    assert len(committed) == 1 and newest_head(store) == committed[0]
    assert verified(target, KEY).heads == 1
    assert all(note is None or note in committed for note in seen)
    lost = [note for note in signed if note and note not in committed]
    shown = caplog.text + repr(said) + repr(raced)
    for note in [*lost, *committed]:
        assert note.splitlines()[2] not in shown  # its root


def test_of_two_integrators_racing_with_no_key_one_writes_the_batch(
    store: AuditStore, target: str
) -> None:
    """No head says that another wrote first: the last leaf does."""
    chained(store, 5)
    with AuditStore(target) as other:
        with meanwhile(Integrator(other, None).turn) as raced:
            said = Integrator(store, None).turn()
        wrote, gave_way = Turn(leaves=5), Turn(ran=False)
        if target.startswith("postgres"):
            assert (raced, said) == ([gave_way], wrote)
        else:
            assert (raced, said) == ([wrote], Turn())
    every_event_is_a_leaf(target)


def test_a_heartbeat_and_a_batch_that_read_one_head_never_let_its_time_fall(
    store: AuditStore, target: str, hands: Hands
) -> None:
    """The heartbeat's clock is ahead of the batch's: on SQLite it commits first, and the batch,
    which adds leaves the heartbeat did not, starts again from its head."""
    chained(store, 2)
    with AuditStore(target) as other:
        batch, heart = Integrator(store, KEY), Integrator(other, KEY)
        batch.turn()
        chained(store, 2)
        with direct(target) as db:
            fresh = db.all("SELECT * FROM audit_events ORDER BY seq DESC LIMIT 2")
        assert len(fresh) == 2

        def beats() -> Turn:
            # What the heartbeat's snapshot held: the events, not yet there.
            hidden = [Hidden(target, -1), Hidden(target, -1)]
            hands.ahead(seconds=60)
            try:
                return heart.turn(heartbeat=True)
            finally:
                hands.ahead(seconds=-60)
                for event in reversed(hidden):
                    event.shown()

        if target.startswith("postgres"):
            with meanwhile(lambda: heart.turn(heartbeat=True)) as raced:
                assert batch.turn() == Turn(leaves=2, signed=True)
            assert raced == [Turn(ran=False)]
        else:
            with meanwhile(beats) as raced:
                assert batch.turn() == Turn(leaves=2, signed=True)
            assert raced == [Turn(signed=True)]
    said = heads(target)
    assert [head.size for head in said] == ([3, 5] if len(said) == 2 else [3, 3, 5])
    assert [head.time for head in said] == sorted(head.time for head in said)
    verified(target, KEY)


def test_an_integrator_that_always_loses_gives_up_its_turn(tmp_path: Path, hands: Hands) -> None:
    target = str(tmp_path / "lost.db")
    with AuditStore(target) as store, AuditStore(target) as other:
        racing = Integrator(other, KEY)

        def first(name: str, context: Mapping[str, Any]) -> None:
            with failpoints.install({"log.integrate.write": lambda name, context: None}):
                assert racing.turn().signed
                chained(other, 1)  # for the loser's next try

        with failpoints.install({"log.integrate.write": first}):
            chained(store, 1)
            assert Integrator(store, KEY).turn() == Turn(ran=False)
    assert len(notes(target)) == TRIES
    verified(target, KEY)


# -- a crash, and a commit whose answer was lost --------------------------------------------------


@pytest.mark.parametrize("keyed", [True, False])
@pytest.mark.parametrize("point", ["log.integrate.read", "log.sign", "log.integrate.write"])
def test_a_crash_leaves_nothing_half_written(
    store: AuditStore, target: str, point: str, keyed: bool
) -> None:
    if point == "log.sign" and not keyed:
        pytest.skip("nothing is signed without a key")
    seed = KEY if keyed else None
    chained(store, 300)
    Integrator(store, seed).turn()
    chained(store, 5)
    before = taken(target)
    integrator = Integrator(store, seed)
    with failpoints.install({point: failpoints.crash()}), pytest.raises(failpoints.Crash):
        integrator.turn()
    assert taken(target) == before
    assert integrator.turn() == Turn(leaves=5, signed=keyed)
    every_event_is_a_leaf(target)


@pytest.mark.parametrize("point", ["db.commit.before", "db.commit.after"])
def test_a_head_is_remembered_only_once_it_is_known_to_be_committed(
    store: AuditStore, target: str, point: str
) -> None:
    """A commit that failed leaves nothing signed behind it, in the database or in memory; one
    whose answer was lost is found by the next turn, as the database holds it."""
    integrator = Integrator(store, KEY)
    chained(store, 2)
    integrator.turn()
    chained(store, 2)
    armed = [False]

    def lost(name: str, context: Mapping[str, Any]) -> None:
        if armed[0]:
            armed[0] = False
            raise RuntimeError("synthetic")

    def arm(name: str, context: Mapping[str, Any]) -> None:
        armed[0] = True

    with (
        failpoints.install({"log.integrate.write": arm, point: lost}),
        pytest.raises(RuntimeError, match="synthetic"),
    ):
        integrator.turn()
    kept = point == "db.commit.after"
    assert len(notes(target)) == (2 if kept else 1)
    assert integrator.turn() == (Turn() if kept else Turn(leaves=2, signed=True))
    chained(store, 1)
    assert integrator.turn() == Turn(leaves=1, signed=True)
    verified(target, KEY)


# -- rotation -------------------------------------------------------------------------------------


def test_a_rotation_puts_the_key_leaf_before_the_first_head_the_new_key_signs(
    store: AuditStore, target: str
) -> None:
    chained(store, 3)
    Integrator(store, KEY).turn()
    chained(store, 2)
    both = Integrator(store, KEY, NEXT)
    assert both.turn() == Turn(leaves=2, signed=True)  # announced, and not yet introduced
    chained(store, 2)
    assert both.turn(introduce=True) == Turn(leaves=3, signed=True, introduced=True)
    held = leaves(target)
    introduction = held[-1]
    assert isinstance(introduction, KeyLeaf) and len(held) == 9
    read = log_format.read_introduction(introduction.introduction)
    assert read.start == 9 and read.key.public == public(NEXT)
    signers = [log_format.read_note(note).signatures for note in notes(target)]
    hints = [[line.hint for line in lines] for lines in signers]
    old, new = (log_format.key_hint(key) for key in (trusted_key(target, KEY), read.key))
    assert hints == [[old], [old], [new]]
    assert both.turn(introduce=True) == Turn()  # introduced already: nothing to do
    chained(store, 2)
    assert Integrator(store, KEY).turn().alert == "log.untrusted"  # the old key signs no more
    assert Integrator(store, NEXT).turn() == Turn(leaves=2, signed=True)
    assert verified(target, KEY).leaves == 11
    assert store.verify()["ok"] is True


def test_two_rotations_with_no_event_between_them(store: AuditStore, target: str) -> None:
    chained(store, 254)
    third = bytes(32)
    Integrator(store, KEY, NEXT).turn(introduce=True)
    assert Integrator(store, NEXT, third).turn(introduce=True).introduced
    chained(store, 3)
    assert Integrator(store, third).turn() == Turn(leaves=3, signed=True)
    assert verified(target, KEY).leaves == 260


def public(seed: bytes) -> bytes:
    return Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes_raw()


def trusted_key(target: str, seed: bytes) -> log_format.VerifierKey:
    return trusted(target, seed).keys[0]


def test_an_introduction_past_the_key_documents_room_is_refused(
    store: AuditStore, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its key leaf could not be taken back, and whoever holds the root could never verify the log
    again (spec 7.4): nothing of the turn is written."""
    Integrator(store, KEY).turn()
    seeds = [KEY, NEXT]
    Integrator(store, KEY, NEXT).turn(introduce=True)
    for cap, least in (("MAX_INTRODUCTIONS", 1), ("MAX_KEYS_BYTES", 1_000)):
        before = taken(target)
        with monkeypatch.context() as small:
            small.setattr(log_format, cap, least)
            with pytest.raises(MendariError, match="no room"):
                Integrator(store, NEXT, bytes(32)).turn(introduce=True)
        assert taken(target) == before
    assert Integrator(store, seeds[1], bytes(32)).turn(introduce=True).introduced


def test_a_rotation_needs_both_keys_and_a_clock_to_trust(
    store: AuditStore, target: str, hands: Hands
) -> None:
    for keys in ((KEY, None), (None, None)):
        with pytest.raises(MendariError, match="MENDARI_LOG_NEXT_KEY"):
            Integrator(store, *keys).turn(introduce=True)
    hands.ahead(hours=1)
    chained(store, 1)
    hands.ahead(hours=-1)
    said = Integrator(store, KEY, NEXT).turn(introduce=True)
    assert said == Turn(leaves=1, alert="log.clock", why=said.why)
    assert not any(isinstance(leaf, KeyLeaf) for leaf in leaves(target))


@pytest.mark.parametrize(
    "altered",
    [
        "UPDATE log_leaves SET introduction = replace(introduction, 'time ', 'time 1') "
        "WHERE introduction IS NOT NULL",
        # Changed places with an event leaf, far behind the last.
        "UPDATE log_leaves SET leaf = CASE leaf WHEN 4 THEN -5 ELSE -4 END WHERE leaf IN (4, 5)",
    ],
    ids=["its text", "its place"],
)
def test_an_altered_introduction_is_found(store: AuditStore, target: str, altered: str) -> None:
    chained(store, 3)
    Integrator(store, KEY).turn()
    Integrator(store, KEY, NEXT).turn(introduce=True)
    chained(store, 3)
    assert Integrator(store, NEXT).turn().signed
    with direct(target) as db:
        db.all(altered)
        db.all("UPDATE log_leaves SET leaf = -leaf WHERE leaf < 0")
    chained(store, 1)
    assert Integrator(store, NEXT).turn().alert == "log.untrusted"


# -- what it leaves alone -------------------------------------------------------------------------


def test_a_store_opened_to_read_only_is_never_integrated(target: str) -> None:
    AuditStore(target).close()
    with AuditStore(target, read_only=True) as store, pytest.raises(MendariError):
        Integrator(store, KEY).turn()
