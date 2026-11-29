# SPDX-License-Identifier: Apache-2.0
"""ADR-0028, point 6: the mark moves with what a writer writes.

For each mark this release writes there is a pin (`tests/pins/`): the schema a new store has,
the kinds of chained event, and the keys of each kind's payload. A change under an unchanged
mark fails, unless the pin records it as compatible, with a reason; and what a released mark's
pin held at the last tag cannot change. The schema and the kinds are held here, from where they
are listed; the payloads' keys are collected from the events the whole suite chains, and
compared at the end of the run (`tests/support/writer_pin.py`).

The pin is the tripwire that says a new mark is due; the older releases run against this one
(`tests/test_older_releases.py`) are the proof. Neither catches a change of rules that touches
no table, kind or key: that is what a decision record is for."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from mendari.hub.registry import RegistryStore, record_event
from tests.support import writer_pin

STORES = ("engine", "registry")
# A run that writes the pins (`MENDARI_WRITE_PIN=1`) has none to read yet.
pytestmark = pytest.mark.skipif(
    os.environ.get("MENDARI_WRITE_PIN", "").strip() == "1", reason="the pins are being written"
)


def pin(store: str) -> dict[str, Any]:
    return dict(json.loads(writer_pin.pin_path(writer_pin.marks()[store]).read_text()))


def compatible(store: str, field: str) -> dict[str, str]:
    """The pin's compatible entries naming `field` (a table, a column, an index, a kind), with
    their reasons."""
    found = {}
    for entry in pin(store).get("compatible", ()):
        if field in entry:
            name = entry[field] if field != "column" else f"{entry['table']}.{entry['column']}"
            found[name] = entry["reason"]
    return found


@pytest.mark.parametrize("store", STORES)
def test_each_mark_this_release_writes_has_a_pin(store: str) -> None:
    mark = writer_pin.marks()[store]
    held = pin(store)
    assert held["mark"] == mark
    assert set(held) == {"mark", "schema", "kinds", "compatible"}


@pytest.mark.parametrize("store", STORES)
def test_the_schema_a_new_store_has_is_the_pin_s(store: str, tmp_path: Path) -> None:
    """Every table, column, index and trigger as the pin holds it: one the pin does not hold is
    a change under the mark, unless the pin records it as compatible, with a reason."""
    made = writer_pin.schema_of_new_store(store, tmp_path)
    held = pin(store)["schema"]
    tables = compatible(store, "table")
    columns = compatible(store, "column")
    indexes = compatible(store, "index")
    for table, listed in made["columns"].items():
        if table not in held["columns"]:
            assert table in tables, f"table {table} is new under {writer_pin.marks()[store]}"
            continue
        before = [column for column in listed if f"{table}.{column[0]}" not in columns]
        assert before == held["columns"][table], f"the columns of {table} changed"
    assert set(held["columns"]) <= set(made["columns"]), "a table the pin holds is gone"
    for name, index in made["indexes"].items():
        if name not in held["indexes"]:
            assert name in indexes, f"index {name} is new under {writer_pin.marks()[store]}"
            continue
        assert index == held["indexes"][name], f"index {name} changed"
    assert set(held["indexes"]) <= set(made["indexes"]), "an index the pin holds is gone"
    assert made["triggers"] == held["triggers"]


@pytest.mark.parametrize("store", STORES)
def test_the_kinds_a_store_chains_are_the_pin_s(store: str) -> None:
    """The kinds where they are listed (the engine's FHIR audit code systems, the registry's
    `REGISTRY_EVENTS`), each in the pin, which holds no other."""
    listed = set(writer_pin.listed_kinds()[store])
    held = set(pin(store)["kinds"])
    added = set(compatible(store, "kind"))
    assert listed - held <= added, f"kinds new under the mark: {sorted(listed - held - added)}"
    assert held <= listed, f"kinds the pin holds that no list does: {sorted(held - listed)}"


@pytest.mark.parametrize("store", STORES)
def test_every_compatible_entry_says_why(store: str) -> None:
    for entry in pin(store).get("compatible", ()):
        reason = str(entry.get("reason", "")).strip()
        assert len(reason) >= 20, f"a compatible change says why a reader can live with it: {entry}"
        assert {"kind", "table", "index"} & set(entry), entry


@pytest.mark.parametrize("store", STORES)
def test_a_released_mark_s_pin_is_what_the_last_tag_held(store: str) -> None:
    """A pin no release shipped may still be written (`MENDARI_WRITE_PIN=1`); once a tag holds
    it, its schema and keys are what that tag held, and its compatible entries are only added
    to. Read from the repository's last tag: a clone without tags cannot say."""
    mark = writer_pin.marks()[store]
    text = writer_pin.released_text(mark)
    if text is None:
        pytest.skip(f"no tag holds a pin of {mark} (not released yet, or no tags in this clone)")
    released, now = json.loads(text), pin(store)
    assert released["schema"] == now["schema"]
    assert released["kinds"] == now["kinds"]
    assert all(entry in now["compatible"] for entry in released["compatible"])


# -- the comparison of keys ----------------------------------------------------------------------


def test_a_key_the_pin_does_not_hold_fails_unless_it_is_recorded_compatible() -> None:
    held: dict[str, Any] = {
        "mark": "mendari-engine/2",
        "kinds": {"x.made": ["a", "org"]},
        "compatible": [],
    }
    assert writer_pin.compare(held, {"x.made": {"a", "org"}}, whole=True) == []
    (problem,) = writer_pin.compare(held, {"x.made": {"a", "org", "b"}}, whole=False)
    assert problem == "x.made: keys the pin of mendari-engine/2 does not hold: ['b']"
    held["compatible"] = [{"kind": "x.made", "keys": ["b"], "reason": "optional, read by none"}]
    assert writer_pin.compare(held, {"x.made": {"a", "org", "b"}}, whole=True) == []
    (gone,) = writer_pin.compare(held, {"x.made": {"org"}}, whole=True)
    assert gone == "x.made: keys the pin holds and no event carried: ['a']"
    assert writer_pin.compare(held, {"x.made": {"org"}}, whole=False) == []  # a partial run
    (new,) = writer_pin.compare(held, {"y.made": {"org"}}, whole=False)
    assert new == "y.made: a kind the pin of mendari-engine/2 does not hold"


def test_the_keys_are_read_from_a_chained_insert_as_the_store_runs_it() -> None:
    seen: dict[str, set[str]] = {}
    before = writer_pin._seen["engine"]
    writer_pin._seen["engine"] = seen
    try:
        payload = {
            "org": "default",
            "agent": {"id": "a/b", "digest": "d"},
            "labels": {"urgency": "no"},
            "from": {"6d9d950aa1508f41": 3},
            "counts": [1, 2],
        }
        writer_pin.record(
            "INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, "
            "hash, writer) VALUES (?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?) RETURNING seq",
            ("d1", "x.made", json.dumps(payload), "t", "p", "h", 2) * 2,
        )
        writer_pin.record(  # a test's own row, not a writer's: not all of its values are given
            "INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, hash, "
            "writer) VALUES ('x', 'y.made', '{}', 't', ?, ?, 2)",
            ("p", "h"),
        )
    finally:
        writer_pin._seen["engine"] = before
    assert seen == {
        "x.made": {"org", "agent", "agent.id", "agent.digest", "labels", "labels.*", "from",
                   "from.*", "counts"}
    }  # fmt: skip


def test_the_registry_chains_no_kind_it_does_not_list(tmp_path: Path) -> None:
    with (
        RegistryStore(tmp_path / "r.db") as store,
        store._db.session(exclusive=True) as db,
        pytest.raises(ValueError, match="list it in REGISTRY_EVENTS"),
    ):
        record_event(db, "namespace.made_up", "namespace:x", {"by": "x"})
    with RegistryStore(tmp_path / "r.db", read_only=True) as reading:
        assert reading.head()["events"] == 0
