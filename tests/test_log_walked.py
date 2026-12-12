# SPDX-License-Identifier: Apache-2.0
"""The checkpoint of the integrator's walk (ADR-0039, point 4): what a process checked of the log,
kept in one row under a MAC of a key derived from the log's key, so that a process that starts walks
from there, not from leaf 0.

Whoever can write the database and holds no key may alter it, swap it, replay an older one, bring
one from another database, from before a rotation, or from a longer log, or one whose tree is no
longer the stored one: each is planted here, and each costs at most a walk from leaf 0. The memory
a walk from a checkpoint ends with is the one a walk from leaf 0 ends with, and what is signed
after it is held by the specification's verifier.

On SQLite and on Postgres. Every event is synthetic."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mendari.core.audit import AuditStore
from mendari.core.log import integrator as module
from mendari.core.log import walked
from mendari.core.log.integrator import Integrator, Turn
from tests.conftest import postgres_target
from tests.support.log_tables import direct, notes, put_back, taken, verified
from tests.test_log_integrator import KEY, NEXT, chained

WALK = 64  # leaves walked a turn, here: a checkpoint is written every 64 leaves or more


@pytest.fixture(params=["sqlite", "postgres"])
def target(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    if request.param == "sqlite":
        yield str(tmp_path / "log.db")
        return
    with postgres_target() as url:
        yield url


@pytest.fixture
def other(target: str, tmp_path: Path) -> Iterator[str]:
    """A second database of the same kind."""
    if not target.startswith("postgres"):
        yield str(tmp_path / "other.db")
        return
    with postgres_target() as url:
        yield url


@pytest.fixture
def store(target: str) -> Iterator[AuditStore]:
    with AuditStore(target) as opened:
        yield opened


@pytest.fixture(autouse=True)
def short_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "CHECKED_A_TURN", WALK)


@pytest.fixture
def starts(monkeypatch: pytest.MonkeyPatch) -> list[int | None]:
    """Where each walk began: None at leaf 0, else the size of the log it walked from."""
    began: list[int | None] = []
    walked = module.walked

    def spied(
        db: Any, origin: str, stored: Any, size: int, checked: Any, most: int, **options: Any
    ) -> Any:
        began.append(None if checked is None else checked.size)
        return walked(db, origin, stored, size, checked, most, **options)

    monkeypatch.setattr(module, "walked", spied)
    return began


def caught_up(integrator: Integrator) -> Turn:
    """Turns until one is not the walk's alone."""
    for _ in range(1_000):
        said = integrator.turn()
        if not said.more or said.leaves:
            return said
    raise AssertionError("the walk never ended")


def memory(integrator: Integrator) -> tuple[Any, ...]:
    """What a process holds of the log: its walk and its tree's size and root."""
    checked = integrator._checked
    assert checked is not None
    return checked.walk, checked.size, checked.tree.root()


def checkpoint(target: str) -> tuple[bytes, bytes] | None:
    with direct(target) as db:
        rows = db.all("SELECT walk, mac FROM log_walked")
    return None if not rows else (bytes(rows[0][0]), bytes(rows[0][1]))


def put(target: str, row: tuple[bytes, bytes] | None) -> None:
    with direct(target) as db:
        db.all("DELETE FROM log_walked")
        if row is not None:
            db.all("INSERT INTO log_walked (one, walk, mac) VALUES (1, ?, ?)", row)


def from_leaf_0(store: AuditStore) -> tuple[Any, ...]:
    """The memory of a process that walks the whole log, with no checkpoint (and no key)."""
    walker = Integrator(store, None)
    caught_up(walker)
    return memory(walker)


# -- what it saves --------------------------------------------------------------------------------


def test_a_process_that_starts_walks_from_the_checkpoint(
    store: AuditStore, target: str, starts: list[int | None]
) -> None:
    chained(store, 300)
    first = Integrator(store, KEY)
    assert caught_up(first) == Turn(leaves=300, signed=True)
    assert starts[0] is None and checkpoint(target) is not None
    starts.clear()
    chained(store, 3)
    restarted = Integrator(store, KEY)
    assert restarted.turn() == Turn(leaves=3, signed=True)  # one turn, not five
    assert starts == []  # the checkpoint is at the log's size: nothing to walk
    assert first.turn() == Turn()
    assert memory(restarted) == memory(first) == from_leaf_0(store)
    verified(target, KEY)
    assert store.verify()["ok"] is True


def test_a_checkpoint_is_written_once_the_walk_is_a_turn_past_it(
    store: AuditStore, target: str, starts: list[int | None]
) -> None:
    """With a head, and only once the log is `CHECKED_A_TURN` leaves past the one stored: a process
    that starts walks at most about that many."""
    integrator = Integrator(store, KEY)
    chained(store, 100)
    caught_up(integrator)
    stored = checkpoint(target)
    chained(store, 10)
    assert integrator.turn().signed
    assert checkpoint(target) == stored  # 10 leaves past it
    chained(store, 60)
    assert integrator.turn().signed
    assert checkpoint(target) != stored  # 70 leaves past it
    starts.clear()
    assert Integrator(store, KEY).turn() == Turn()
    assert starts == []  # from 171, the log's size


def test_nothing_is_written_with_no_head(
    store: AuditStore, target: str, starts: list[int | None]
) -> None:
    """No key, no head, no checkpoint; and one stored is not read: a keyless process walks from
    leaf 0 before its first head, as it always did."""
    chained(store, 200)
    assert caught_up(Integrator(store, None)) == Turn(leaves=200)
    assert checkpoint(target) is None
    caught_up(Integrator(store, KEY))
    assert checkpoint(target) is not None
    starts.clear()
    chained(store, 1)
    caught_up(Integrator(store, None))
    assert starts[0] is None


# -- what whoever writes the database can do with it: cost, nothing more ------------------------


def flipped(data: bytes, at: int = 40) -> bytes:
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1 :]


@pytest.mark.parametrize(
    "altered", ["its walk", "its mac", "a mac of the writer's", "swapped", "gone"]
)
def test_a_checkpoint_altered_is_not_taken(
    store: AuditStore, target: str, starts: list[int | None], altered: str
) -> None:
    integrator = Integrator(store, KEY)
    chained(store, 100)
    caught_up(integrator)
    early = checkpoint(target)
    chained(store, 100)
    caught_up(integrator)
    late = checkpoint(target)
    assert early is not None and late is not None and early != late
    walk, mac = late
    planted = {
        "its walk": (flipped(walk), mac),
        "its mac": (walk, flipped(mac, 3)),
        # A MAC under the log's key itself, or the release's: not the key derived for this.
        "a mac of the writer's": (walk, hmac.new(KEY, walk, hashlib.sha256).digest()),
        "swapped": (early[0], mac),
        "gone": None,
    }[altered]
    put(target, planted)
    chained(store, 3)
    starts.clear()
    restarted = Integrator(store, KEY)
    assert caught_up(restarted) == Turn(leaves=3, signed=True)
    assert starts[0] is None
    assert memory(restarted) == from_leaf_0(store)
    verified(target, KEY)


def test_an_older_checkpoint_replayed_costs_only_a_longer_walk(
    store: AuditStore, target: str, starts: list[int | None]
) -> None:
    """Its MAC holds: it is what an honest walk held at its size, and the stored tree still holds
    that walk's right edge. The walk from it checks every leaf after it, as one from leaf 0 does,
    and ends with the same memory."""
    integrator = Integrator(store, KEY)
    chained(store, 100, ("org-a",))
    caught_up(integrator)
    early = checkpoint(target)
    chained(store, 100, ("org-b", None))
    caught_up(integrator)
    chained(store, 100, ("org-a", "org-c"))
    caught_up(integrator)
    put(target, early)
    chained(store, 3)
    starts.clear()
    restarted = Integrator(store, KEY)
    assert caught_up(restarted) == Turn(leaves=3, signed=True)
    assert starts[:2] == [101, 101 + WALK]  # the leaves since, a turn of them at a time
    assert integrator.turn() == Turn()  # the process that never stopped walks the 3 leaves
    assert memory(restarted) == memory(integrator) == from_leaf_0(store)
    verified(target, KEY)
    assert store.verify()["ok"] is True


def test_an_older_checkpoint_replayed_finds_what_was_altered_after_it(
    store: AuditStore, target: str
) -> None:
    """A leaf past the checkpoint altered: the walk from the checkpoint meets it, as one from leaf 0
    would."""
    integrator = Integrator(store, KEY)
    chained(store, 100)
    caught_up(integrator)
    early = checkpoint(target)
    chained(store, 100)
    caught_up(integrator)
    put(target, early)
    with direct(target) as db:
        db.all("UPDATE log_leaves SET org_prev = 0 WHERE leaf = 150")
    chained(store, 1)
    said = caught_up(Integrator(store, KEY))
    assert (said.alert, said.signed) == ("log.untrusted", False)


@pytest.mark.parametrize("origin", ["its own", "the same"])
def test_a_checkpoint_from_another_database_is_not_taken(
    target: str,
    other: str,
    starts: list[int | None],
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    """With the same key: a staging database given production's. Each log has its own origin by
    default, which the MAC covers; with one origin set for both, the other's tree is not this
    one's."""
    if origin == "the same":
        monkeypatch.setenv("MENDARI_LOG_ORIGIN", "decide.example.org/mendari/log")
    for each in (other, target):
        with AuditStore(each) as opened:
            chained(opened, 150)
            caught_up(Integrator(opened, KEY))
    put(target, checkpoint(other))
    with AuditStore(target) as store:
        chained(store, 3)
        starts.clear()
        restarted = Integrator(store, KEY)
        assert caught_up(restarted) == Turn(leaves=3, signed=True)
        assert starts[0] is None
        assert memory(restarted) == from_leaf_0(store)
    verified(target, KEY)


def test_a_checkpoint_from_before_a_rotation_is_not_taken(
    store: AuditStore, target: str, starts: list[int | None]
) -> None:
    """Its MAC is under the key that was the log's: the next process, with the key it was rotated
    to, walks from leaf 0 once, and writes its own."""
    chained(store, 100)
    caught_up(Integrator(store, KEY))
    before = checkpoint(target)
    assert Integrator(store, KEY, NEXT).turn(introduce=True).introduced
    chained(store, 3)
    starts.clear()
    rotated = Integrator(store, NEXT)
    assert caught_up(rotated) == Turn(leaves=3, signed=True)
    assert starts[0] is None
    assert memory(rotated) == from_leaf_0(store)
    assert checkpoint(target) not in (None, before)
    starts.clear()
    assert Integrator(store, NEXT).turn() == Turn()
    assert starts == []
    verified(target, KEY)


def test_a_checkpoint_past_the_log_is_not_taken(
    store: AuditStore, target: str, starts: list[int | None]
) -> None:
    """The log rolled back past its checkpoint, the checkpoint kept: what is left is walked from
    leaf 0 (whether it is trusted is the heads' question, as without a checkpoint)."""
    integrator = Integrator(store, KEY)
    chained(store, 100)
    caught_up(integrator)
    rolled = taken(target)
    chained(store, 100)
    caught_up(integrator)
    late = checkpoint(target)
    put_back(target, rolled)
    put(target, late)
    starts.clear()
    restarted = Integrator(store, KEY)
    assert caught_up(restarted) == Turn(leaves=100, signed=True)
    assert starts[0] is None
    verified(target, KEY)


def test_a_checkpoint_whose_tree_is_not_the_stored_one_is_not_taken(
    store: AuditStore, target: str, starts: list[int | None]
) -> None:
    """The log rolled back and the same events made leaves again (their nonces new): a checkpoint
    of the first history, put back once the second is longer, holds a right edge the stored tiles
    do not."""
    integrator = Integrator(store, KEY)
    chained(store, 100)
    caught_up(integrator)
    rolled = taken(target)
    chained(store, 100)
    caught_up(integrator)
    first = checkpoint(target)
    put_back(target, rolled)
    chained(store, 20)
    assert caught_up(Integrator(store, KEY)) == Turn(leaves=120, signed=True)
    put(target, first)
    starts.clear()
    chained(store, 1)
    restarted = Integrator(store, KEY)
    assert caught_up(restarted) == Turn(leaves=1, signed=True)
    assert starts[0] is None
    assert memory(restarted) == from_leaf_0(store)
    verified(target, KEY)


def test_a_tile_under_the_checkpoint_altered_is_never_signed_over(
    store: AuditStore, target: str
) -> None:
    """A tile on the checkpoint's right edge altered: the checkpoint is not taken, and the walk from
    leaf 0 meets the tile."""
    integrator = Integrator(store, KEY)
    chained(store, 300)
    caught_up(integrator)
    held = len(notes(target))
    with direct(target) as db:
        (hashes,) = db.all("SELECT hashes FROM log_tiles WHERE level = 0 AND idx = 1")[0]
        db.all("UPDATE log_tiles SET hashes = ? WHERE level = 0 AND idx = 1", (flipped(hashes),))
    chained(store, 1)
    said = caught_up(Integrator(store, KEY))
    assert (said.alert, said.signed) == ("log.untrusted", False)
    assert len(notes(target)) == held


def test_a_full_tile_under_the_checkpoint_altered_is_audit_verifys_to_find(
    store: AuditStore, target: str
) -> None:
    """A full tile left of the right edge is read by nothing a turn builds on, by a process that
    kept running or one that started from the checkpoint: the head it signs is over the tree it
    checked, and `audit verify`, from leaf 0, meets the tile."""
    chained(store, 300)
    caught_up(Integrator(store, KEY))
    with direct(target) as db:
        (hashes,) = db.all("SELECT hashes FROM log_tiles WHERE level = 0 AND idx = 0")[0]
        db.all("UPDATE log_tiles SET hashes = ? WHERE level = 0 AND idx = 0", (flipped(hashes),))
    chained(store, 1)
    assert caught_up(Integrator(store, KEY)) == Turn(leaves=1, signed=True)
    assert store.verify()["ok"] is False
    with direct(target) as db:
        db.all("UPDATE log_tiles SET hashes = ? WHERE level = 0 AND idx = 0", (hashes,))
    assert store.verify()["ok"] is True
    verified(target, KEY)


@pytest.mark.parametrize(
    "altered",
    [
        "not json",
        "another format",
        "a field of another kind",
        "a field missing",
        "an edge not base64",
        "an edge a level short",
        "an edge a hash short",
    ],
)
def test_a_checkpoint_under_its_mac_not_in_its_form_is_not_taken(
    store: AuditStore, target: str, starts: list[int | None], altered: str
) -> None:
    """As another release's form of it, or a fault, could write one with the key: its MAC holds,
    and it is still not taken. The process walks from leaf 0, to the same memory."""
    integrator = Integrator(store, KEY)
    chained(store, 100)
    caught_up(integrator)
    held = checkpoint(target)
    assert held is not None
    said = json.loads(held[0])
    tile = base64.b64decode(said["edge"][0])
    assert len(said["edge"]) == 1 and len(tile) == 32 * said["size"]
    planted = {
        "another format": {**said, "format": "mendari.log-walked/2"},
        "a field of another kind": {**said, "size": str(said["size"])},
        "a field missing": {name: value for name, value in said.items() if name != "counts"},
        "an edge not base64": {**said, "edge": ["*" + said["edge"][0]]},
        "an edge a level short": {**said, "edge": []},
        "an edge a hash short": {**said, "edge": [base64.b64encode(tile[:-32]).decode()]},
    }
    walk = b"{" if altered == "not json" else json.dumps(planted[altered]).encode()
    put(target, (walk, hmac.new(walked.mac_key(KEY), walk, hashlib.sha256).digest()))
    chained(store, 3)
    starts.clear()
    restarted = Integrator(store, KEY)
    assert caught_up(restarted) == Turn(leaves=3, signed=True)
    assert starts[0] is None
    assert memory(restarted) == from_leaf_0(store)
    verified(target, KEY)
