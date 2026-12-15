# SPDX-License-Identifier: Apache-2.0
"""ADR-0028, point 6: the mark moves with what a writer writes.

For each mark this release writes there is a pin (`tests/pins/`): the schema a new store has,
the kinds of chained event, the keys of each kind's payload, the keys of each document a reader
concludes from beside the chain (a decision's record first), and the values of the closed
vocabularies a reader branches on. A change under an unchanged mark fails, unless the pin
records it as compatible, with a reason; and what a released mark's pin held at the last tag
cannot change. The schema, the kinds, the documents and the declared vocabularies are held
here, from where they are listed; the keys and the values written are collected from what the
whole suite writes, and compared at the end of the run (`tests/support/writer_pin.py`).

The pin is the tripwire that says a new mark is due; the latest release run against this
one (`tests/test_older_releases.py`) is the proof, once it is at an older mark. Neither catches
a change of rules that touches no table, kind or key: that is what a decision record is for."""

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
    assert set(held) == {"mark", "schema", "kinds", "documents", "values", "compatible"}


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
def test_the_documents_a_store_pins_are_the_listed_ones(store: str) -> None:
    """The documents a reader concludes from (`writer_pin.DOCUMENTS`), each in the pin, which holds
    no other: a document read anew is added there, and pinned."""
    listed = set(writer_pin.listed_documents()[store])
    held = set(pin(store)["documents"])
    added = set(compatible(store, "document"))
    assert listed - held <= added, f"documents new under the mark: {sorted(listed - held - added)}"
    assert held <= listed, f"documents the pin holds that no list does: {sorted(held - listed)}"


@pytest.mark.parametrize("store", STORES)
def test_each_vocabulary_a_reader_branches_on_is_pinned_as_the_code_declares_it(
    store: str,
) -> None:
    """A value a reader branches on that it does not know is a change under the mark: the pin
    holds each vocabulary's values, and where the code declares them (a `Literal`, an enum, a
    tuple), the declaration, so that a value added there fails here, unless the pin records it
    as compatible, with a reason."""
    held = pin(store)["values"]
    added: dict[tuple[str, str], list[Any]] = {}
    for entry in pin(store).get("compatible", ()):
        for path, values in (entry.get("values") or {}).items():
            added.setdefault((entry.get("kind") or entry.get("document"), path), []).extend(values)
    for source, paths in writer_pin.vocabularies()[store].items():
        for path, declared in paths.items():
            assert path in held.get(source, {}), f"{source}: {path} is not pinned by value"
            if declared is None:
                continue
            pinned = {json.dumps(v) for v in held[source][path]}
            now = {json.dumps(json.loads(json.dumps(v))) for v in declared}
            new = now - pinned - {json.dumps(v) for v in added.get((source, path), ())}
            assert not new, f"{source}: values of {path} new under the mark: {sorted(new)}"
            assert pinned <= now, f"{source}: values of {path} the code no longer declares"


@pytest.mark.parametrize("store", STORES)
def test_every_compatible_entry_says_why(store: str) -> None:
    for entry in pin(store).get("compatible", ()):
        reason = str(entry.get("reason", "")).strip()
        assert len(reason) >= 20, f"a compatible change says why a reader can live with it: {entry}"
        assert {"kind", "document", "table", "index"} & set(entry), entry


@pytest.mark.parametrize(
    "pin_file", sorted(writer_pin.PINS.glob("*.json")), ids=lambda path: path.stem
)
def test_a_released_mark_s_pin_is_what_the_last_tag_held(pin_file: Path) -> None:
    """A pin no release shipped may still be written (`MENDARI_WRITE_PIN=1`); once a tag holds
    it, its schema and keys are what that tag held, and its compatible entries are only added
    to. Read from the repository's last tag: a clone without tags cannot say. Checks every
    released pin in `tests/pins/`, including earlier marks kept beside the current one."""
    now = json.loads(pin_file.read_text())
    mark = now["mark"]
    text = writer_pin.released_text(mark)
    if text is None:
        pytest.skip(f"no tag holds a pin of {mark} (not released yet, or no tags in this clone)")
    released = json.loads(text)
    assert released["schema"] == now["schema"]
    assert released["kinds"] == now["kinds"]
    assert released["documents"] == now["documents"]
    assert released["values"] == now["values"]
    assert all(entry in now["compatible"] for entry in released["compatible"])


# -- the comparison of keys and values -------------------------------------------------------------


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
    assert gone == "x.made: keys the pin holds and nothing written carried: ['a']"
    assert writer_pin.compare(held, {"x.made": {"org"}}, whole=False) == []  # a partial run
    (new,) = writer_pin.compare(held, {"y.made": {"org"}}, whole=False)
    assert new == "y.made: a kind the pin of mendari-engine/2 does not hold"


def test_a_document_s_keys_are_compared_as_a_payload_s() -> None:
    held: dict[str, Any] = {
        "mark": "mendari-engine/2",
        "documents": {"decisions.record": ["outcome", "written", "written.*", "written.*.state"]},
        "compatible": [],
    }
    seen = {"decisions.record": {"outcome", "written", "written.*", "written.*.state", "gate"}}
    (problem,) = writer_pin.compare(held, seen, whole=False, section="documents")
    assert problem == "decisions.record: keys the pin of mendari-engine/2 does not hold: ['gate']"
    (other,) = writer_pin.compare(held, {"notes.body": set()}, whole=False, section="documents")
    assert other == "notes.body: a document the pin of mendari-engine/2 does not hold"
    held["compatible"] = [
        {"document": "decisions.record", "keys": ["gate"], "reason": "optional, read by none"}
    ]
    assert writer_pin.compare(held, seen, whole=True, section="documents") == []


def test_a_value_a_reader_branches_on_that_the_pin_does_not_hold_fails() -> None:
    """A new `disposition` is a change under the mark, as a new key is: an older reader of the
    same mark would not know what to do with the action."""
    held: dict[str, Any] = {
        "mark": "mendari-engine/2",
        "values": {"action.proposed": {"disposition": ["blocked", "held"], "free_text": [False]}},
        "compatible": [],
    }
    seen = {"action.proposed": {"disposition": {'"held"', '"pending"'}, "free_text": {"true"}}}
    assert writer_pin.compare_values(held, seen) == [
        "action.proposed: values of disposition the pin of mendari-engine/2 does not hold: "
        """['"pending"']""",
        "action.proposed: values of free_text the pin of mendari-engine/2 does not hold: ['true']",
    ]
    held["compatible"] = [
        {
            "kind": "action.proposed",
            "values": {"disposition": ["pending"], "free_text": [True]},
            "reason": "read as held by every reader of the mark",
        }
    ]
    assert writer_pin.compare_values(held, seen) == []


def test_what_a_writer_writes_is_read_from_its_statements_as_the_store_runs_them() -> None:
    """A chained insert's payloads by kind, and a document's insert or update, by its table and
    column; the keys at every depth, through objects keyed by data and lists; the values of the
    vocabularies. A column given a literal, not a parameter, is not a writer's, nor an update of
    a document its writer only inserts (a test tampering with it)."""
    before = writer_pin._seen["engine"], writer_pin._values["engine"]
    seen: dict[str, dict[str, set[str]]] = {"kinds": {}, "documents": {}}
    values: dict[str, dict[str, set[str]]] = {}
    writer_pin._seen["engine"], writer_pin._values["engine"] = seen, values
    try:
        payload = {
            "org": "default",
            "agent": {"id": "a/b", "digest": "d"},
            "labels": {"urgency": "no"},
            "from": {"6d9d950aa1508f41": 3},
            "counts": [1, 2],
            "keys": [{"kid": "k1", "kty": "EC"}, {"kid": "k2", "kty": "RSA", "use": "sig"}],
        }
        writer_pin.record(
            "INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, "
            "hash, writer) VALUES (?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?) RETURNING seq",
            ("d1", "x.made", json.dumps(payload), "t", "p", "h", 2) * 2,
        )
        writer_pin.record(  # a test's own row, not a writer's: its kind and payload are literals
            "INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, hash, "
            "writer) VALUES ('x', 'y.made', '{}', 't', ?, ?, 2)",
            ("p", "h"),
        )
        proposed = {"action_id": "a1", "disposition": "held", "free_text": True}
        writer_pin.record(
            "INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, "
            "hash, writer) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("d1", "action.proposed", json.dumps(proposed), "t", "p", "h", 2),
        )
        record = {
            "outcome": "HUMAN_REVIEW",
            "answers": {"urgency": {"label": "no", "probabilities": {"no": 0.9, "yes": 0.1}}},
            "input_issues": [{"code": "structure", "resource": "Patient (entry 2)"}],
            "written": {"reply": {"state": "held"}},
        }
        writer_pin.record(
            "INSERT INTO decisions (id, created_at, outcome, record, review_status) "
            "VALUES (?, ?, ?, ?, 'pending')",
            ("d1", "t", "HUMAN_REVIEW", json.dumps(record)),
        )
        writer_pin.record(
            "UPDATE memberships SET roles = ?, updated_at = ? WHERE id = ? AND org = 'x'",
            (json.dumps(["reviewer", "admin"]), "t", "m1"),
        )
        writer_pin.record(  # a test tampering with a record, which no writer updates
            "UPDATE decisions SET record = ? WHERE id = ?", ('{"x": 1}', "d1")
        )
        writer_pin.record(  # a deployment's providers, keyed by slot at its root
            "INSERT INTO deployments (id, providers) VALUES (?, ?)",
            ("p1", json.dumps({"screen": "rules", "router": "llm"})),
        )
    finally:
        writer_pin._seen["engine"], writer_pin._values["engine"] = before
    assert seen["kinds"] == {
        "x.made": {"org", "agent", "agent.id", "agent.digest", "labels", "labels.*", "from",
                   "from.*", "counts", "keys", "keys[].kid", "keys[].kty", "keys[].use"},
        "action.proposed": {"action_id", "disposition", "free_text"},
    }  # fmt: skip
    assert seen["documents"] == {
        "decisions.record": {"outcome", "answers", "answers.*", "answers.*.label",
                             "answers.*.probabilities", "answers.*.probabilities.*",
                             "input_issues", "input_issues[].code", "input_issues[].resource",
                             "written", "written.*", "written.*.state"},
        "memberships.roles": set(),
        "deployments.providers": {"*"},
    }  # fmt: skip
    assert values == {
        "action.proposed": {"disposition": {'"held"'}, "free_text": {"true"}},
        "decisions.record": {"outcome": {'"HUMAN_REVIEW"'}, "written.*.state": {'"held"'}},
        "memberships.roles": {"[]": {'"reviewer"', '"admin"'}},
    }


def test_the_registry_chains_no_kind_it_does_not_list(tmp_path: Path) -> None:
    with (
        RegistryStore(tmp_path / "r.db") as store,
        store._db.session(exclusive=True) as db,
        pytest.raises(ValueError, match="list it in REGISTRY_EVENTS"),
    ):
        record_event(db, "namespace.made_up", "namespace:x", {"by": "x"})
    with RegistryStore(tmp_path / "r.db", read_only=True) as reading:
        assert reading.head()["events"] == 0
