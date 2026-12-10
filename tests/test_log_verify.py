# SPDX-License-Identifier: Apache-2.0
"""`audit verify` and the log (ADR-0039, point 12): each leaf against its event, by the row that
makes it and the hash the tiles hold; a difference fails with `reason: "log"`, and
whatever the rows hold it answers and never raises.

Every event is synthetic."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from mendari.core.audit import AuditStore
from mendari.core.log.integrator import Integrator
from tests.support.log_tables import direct, put_back, taken
from tests.test_log_integrator import KEY, NEXT, chained, events

# Of leaf 280 of 600, in the second tile, and of the rest of the log.
ALTERED: dict[str, str] = {
    "its event": "UPDATE log_leaves SET seq = seq + 100000 WHERE leaf = 280",
    "its organization": "UPDATE log_leaves SET org = 'org-z' WHERE leaf = 280",
    "its organization gone": "UPDATE log_leaves SET org = NULL WHERE leaf = 280",
    "its walk": "UPDATE log_leaves SET org_prev = 0 WHERE leaf = 280",
    "its walk gone": "UPDATE log_leaves SET org_prev = NULL WHERE leaf = 280",
    "its nonce": "UPDATE log_leaves SET nonce = ? WHERE leaf = 280",
    "its nonce gone": "UPDATE log_leaves SET nonce = NULL WHERE leaf = 280",
    "its nonce short": "UPDATE log_leaves SET nonce = ?2 WHERE leaf = 280",
    "itself gone": "DELETE FROM log_leaves WHERE leaf = 280",
    "its tile's hash": "UPDATE log_tiles SET hashes = ? WHERE level = 0 AND idx = 1",
    "its tile's width": "UPDATE log_tiles SET width = 3 WHERE level = 0 AND idx = 1",
    "its tile gone": "DELETE FROM log_tiles WHERE level = 0 AND idx = 1",
    "a node above it": "UPDATE log_tiles SET hashes = ? WHERE level = 1 AND idx = 0",
    "the bridge": "UPDATE log_leaves SET seq = seq + 100000 WHERE leaf = 0",
    "the bridge gone": "DELETE FROM log_leaves WHERE leaf = 0",
    "the origin": "UPDATE settings SET value = 'example.org/log' WHERE name = 'log.origin'",
    "the origin gone": "DELETE FROM settings WHERE name = 'log.origin'",
    "a key leaf": "UPDATE log_leaves SET introduction = 'x' WHERE seq IS NULL",
}


def log_of(store: AuditStore) -> None:
    chained(store, 300)
    Integrator(store, KEY).turn()
    Integrator(store, KEY, NEXT).turn(introduce=True)
    chained(store, 299)
    Integrator(store, NEXT).turn()


def test_a_log_as_the_integrator_made_it_verifies(store: AuditStore, db_target: str) -> None:
    assert store.verify()["ok"] is True  # before its first turn, too
    log_of(store)
    assert len(taken(db_target)["log_leaves"]) == 601
    assert store.verify()["ok"] is True
    chained(store, 5)  # events not yet in the log are no fault of it
    assert store.verify()["ok"] is True


@pytest.mark.parametrize("what", ALTERED)
def test_a_leaf_that_is_not_its_events_fails_with_reason_log(
    store: AuditStore, db_target: str, what: str
) -> None:
    log_of(store)
    sql = ALTERED[what]
    params: tuple[Any, ...] = ()
    with direct(db_target) as db:
        if "?" in sql:
            column = sql.split(" SET ")[1].split(" ")[0]
            table, where = sql.split()[1], sql.partition(" WHERE ")[2]
            held = bytes(db.all(f"SELECT {column} FROM {table} WHERE {where}")[0][0])
            at = 32 * (280 - 256) if table == "log_tiles" and "level = 0" in sql else 0
            changed = held[:at] + bytes([held[at] ^ 1]) + held[at + 1 :]
            params = (held[:3] if "?2" in sql else changed,)
        db.all(sql.replace("?2", "?"), params)
    said = store.verify()
    assert (said["ok"], said["reason"], said["events"]) == (False, "log", len(events(db_target)))


@pytest.mark.parametrize("value", [b"\xff", "x", 1.5, -1, None])
@pytest.mark.parametrize(
    "column",
    [
        "log_leaves.leaf",
        "log_leaves.seq",
        "log_leaves.org",
        "log_leaves.org_prev",
        "log_leaves.nonce",
        "log_leaves.introduction",
        "log_tiles.level",
        "log_tiles.idx",
        "log_tiles.width",
        "log_tiles.hashes",
        "settings.value",
    ],
)
def test_whatever_a_sqlite_column_holds_it_answers(
    tmp_path: Path, column: str, value: object
) -> None:
    """SQLite keeps a value of any kind in any column."""
    target = str(tmp_path / "kinds.db")
    table, name = column.split(".")
    with AuditStore(target) as store:
        log_of(store)
        key = {"log_leaves": "leaf = 280", "settings": "name = 'log.origin'"}.get(
            table, "level = 0 AND idx = 1"
        )
        before = taken(target)
        with direct(target) as db:
            try:
                db.all(f"UPDATE {table} SET {name} = ? WHERE {key}", (value,))
            except sqlite3.IntegrityError:
                return  # the column's own rule keeps it out
        assert taken(target) == before or store.verify()["reason"] == "log"


def test_an_event_passed_over_by_the_log_is_found(store: AuditStore, db_target: str) -> None:
    """Every leaf past it moved down by one, as a log that never held it: each leaf is its event's,
    and an event is missing. Its tiles are made by an integrator that never saw it."""
    chained(store, 5)
    Integrator(store, KEY).turn()
    with direct(db_target) as db:
        db.all("DELETE FROM log_leaves WHERE leaf = 3")
        for leaf in (4, 5):
            db.all("UPDATE log_leaves SET leaf = ? WHERE leaf = ?", (leaf - 1, leaf))
    assert store.verify()["reason"] == "log"


def test_from_a_checkpoint_the_log_is_checked_from_there(store: AuditStore, db_target: str) -> None:
    """As the chain is: the leaves of the events read. A full verification reads them all."""
    chained(store, 300)
    Integrator(store, KEY).turn()
    assert store.record_checkpoint()["recorded"] is not None
    chained(store, 10)
    Integrator(store, KEY).turn()
    assert store.verify(since_checkpoint=True)["ok"] is True
    made = taken(db_target)
    with direct(db_target) as db:  # as if no event had a leaf past the checkpoint: the tiles say so
        db.all("DELETE FROM log_leaves WHERE leaf > 300")
    assert store.verify(since_checkpoint=True)["reason"] == "log"
    put_back(db_target, made)
    with direct(db_target) as db:
        db.all("UPDATE log_leaves SET org = 'org-z' WHERE leaf = 100")
    assert store.verify(since_checkpoint=True)["ok"] is True
    assert store.verify()["reason"] == "log"
    with direct(db_target) as db:
        db.all("UPDATE log_leaves SET org = 'org-z' WHERE leaf = 305")
    assert store.verify(since_checkpoint=True)["reason"] == "log"
