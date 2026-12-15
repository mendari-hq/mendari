# SPDX-License-Identifier: Apache-2.0
"""The stored record and every kind of chained event have a versioned schema (ADR-0040, section
2; `tests/contracts/stored/`, `tests/support/stored_contracts.py`).

The inventory is exact: one schema for each kind each pinned mark writes, with the keys and the
values its pin holds (`scripts/event_schemas.py`). The vectors (`vectors/<store>.jsonl`, one
event or record a line) hold synthetic data: `tests/contracts/README.md` says where those of an
earlier mark are from. Each fits the schema of the mark that wrote it and no other mark's; and
each, changed in one place in every way that could pass for a stored row, is refused. What the
whole suite writes is checked at the end of the run: here, that the check sees it, and tells the
product's rows from a test's."""

from __future__ import annotations

import copy
import functools
import json
import shutil
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest
from scripts import event_schemas

from mendari import AuditStore
from tests.support import stored_contracts, writer_pin
from tests.support.stored_contracts import RECORD, Contract

VECTORS = stored_contracts.SCHEMAS / "vectors"
RELEASED = stored_contracts.ROOT / "tests" / "contracts" / "releases" / "0.5.0"
CURRENT = writer_pin.mark_versions()


@functools.cache
def vectors() -> list[tuple[str, str, int, Any]]:
    """Each committed vector: its store, its kind (or the record), the mark that wrote it and
    the document."""
    return [
        (path.stem, line["name"], line["mark"], line["document"])
        for path in sorted(VECTORS.glob("*.jsonl"))
        for line in map(json.loads, path.read_text().splitlines())
    ]


def of(contract: Contract) -> list[Any]:
    return [
        document
        for store, name, mark, document in vectors()
        if (store, name) == (contract.store, contract.name) and mark in contract.marks
    ]


def first(store: str, name: str, mark: int | None = None, **having: Any) -> Any:
    """A copy of the first vector of a kind (whose payload holds `having`), to change."""
    for at, named, wrote, document in vectors():
        held = document if named == RECORD else document["payload"]
        if (at, named, wrote) == (store, name, mark or CURRENT[store]) and all(
            held.get(key) == value for key, value in having.items()
        ):
            return copy.deepcopy(document)
    raise LookupError(f"no vector of {store} {name} with {having}")


def named(contract: Contract) -> str:
    return f"{contract.store}-{contract.name}-{contract.revision}"


EACH = pytest.mark.parametrize("contract", stored_contracts.contracts(), ids=named)


# -- the inventory -----------------------------------------------------------------------------


def test_the_schemas_the_pins_and_the_code_are_one_inventory() -> None:
    assert event_schemas.problems() == []


def _edit(path: Path, change: Any) -> None:
    schema = json.loads(path.read_text())
    change(schema)
    path.write_text(json.dumps(schema))


def _payload(schema: Any) -> Any:
    return schema["properties"]["payload"]


@pytest.mark.parametrize(
    ("file", "change", "said"),
    [
        ("engine/user.recorded", None, "engine user.recorded: no schema"),
        (
            "registry/agent.published.r1",
            None,
            "its revisions do not each have their own marks",
        ),
        (
            "engine/input.read",
            lambda s: _payload(s)["properties"].pop("notes"),
            "names no ['notes'], which mark 2 writes",
        ),
        (
            "engine/input.read",
            lambda s: _payload(s)["properties"].update(note={"type": "string"}),
            "names ['note'], which mark 5 does not write",
        ),
        (
            "engine/decision.created.r1",
            lambda s: _payload(s)["required"].append("answer_sha256"),
            "requires ['answer_sha256'], which mark 2 does not write",
        ),
        (
            "engine/output.resolved",
            lambda s: _payload(s)["properties"]["verdict"]["enum"].append("kept"),
            "allows other values of verdict than mark 5 pins",
        ),
        (
            "engine/output.resolved",
            lambda s: _payload(s)["properties"].update(verdict={"type": "string"}),
            "allows other values of verdict than mark 5 pins",
        ),
        (
            "registry/key.revoked",
            lambda s: s["properties"].update(store={"const": "engine"}),
            "its event is of another store or kind",
        ),
        (
            "registry/key.revoked",
            lambda s: s.update({"$id": "urn:mendari:stored:engine:key.revoked:1"}),
            "its $id is urn:mendari:stored:engine:key.revoked:1",
        ),
        (
            "engine/input.read",
            lambda s: _payload(s).pop("additionalProperties"),
            "an object that does not say what its other keys hold",
        ),
        (
            "engine/input.read",
            lambda s: _payload(s).update(dependentRequired={}),
            "keywords nothing here reads: ['dependentRequired']",
        ),
    ],
)
def test_a_schema_that_leaves_the_inventory_is_said(
    file: str, change: Any, said: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = tmp_path / "stored"
    shutil.copytree(stored_contracts.SCHEMAS, moved)
    path = moved / f"{file}.schema.json"
    if change is None:
        path.unlink()
    else:
        _edit(path, change)
    monkeypatch.setattr(stored_contracts, "SCHEMAS", moved)
    read = stored_contracts.contracts.__wrapped__
    monkeypatch.setattr(stored_contracts, "contracts", read)
    assert any(said in problem for problem in event_schemas.problems())


def test_a_reference_names_the_common_schema_or_the_schema_s_own() -> None:
    with pytest.raises(KeyError):
        stored_contracts.closed({"$ref": "https://example.org/other.json#/$defs/text"}, {"": {}})


# -- the vectors -------------------------------------------------------------------------------


@EACH
def test_what_each_mark_wrote_fits_its_schema(contract: Contract) -> None:
    """Every vector, and between them every key the schema names: an optional key is there in
    one, and a key that may be left out is left out of one."""
    found = of(contract)
    assert found, "no vector"
    for document in found:
        assert contract.problems(document) == []
    held = contract.schema if contract.name == RECORD else _payload(contract.schema)
    payloads = [d if contract.name == RECORD else d["payload"] for d in found]
    seen = set().union(*(writer_pin.keys_of(payload) for payload in payloads))
    assert event_schemas.keys_of(held) - set(contract.unpinned) - seen == set()


def places(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], Any]]:
    """Every place in a document, with what it holds. A decision's kept input is the agent's
    own, and what it holds is no schema of Mendari's."""
    yield path, value
    inner: Iterable[tuple[Any, Any]] = value.items() if isinstance(value, dict) else ()
    if isinstance(value, list):
        inner = enumerate(value)
    for step, held in inner:
        if path or step != "input":
            yield from places(held, (*path, step))


def put(document: Any, path: tuple[Any, ...], value: Any) -> Any:
    changed = copy.deepcopy(document)
    at = changed
    for step in path[:-1]:
        at = at[step]
    at[path[-1]] = value
    return changed


def _another_type(value: Any) -> list[Any]:
    """Values of another JSON type that a careless writer or reader takes for the same."""
    if isinstance(value, bool):
        return [str(value).lower(), int(value)]
    if isinstance(value, int | float):
        return [str(value), [value], True]
    if isinstance(value, str):
        return [7, [value], {"value": value}]
    if isinstance(value, list):
        return [{str(at): item for at, item in enumerate(value)}, json.dumps(value), None]
    return [[value], json.dumps(value)]


@EACH
def test_a_value_of_another_type_is_refused_wherever_it_is(contract: Contract) -> None:
    """Each value at every depth, lists' items and the row around the payload included: a string
    where a boolean belongs, a list that became an object, an object that became its text."""
    for document in of(contract):
        for path, value in places(document):
            if not path or value is None:
                continue
            for other in _another_type(value):
                assert contract.problems(put(document, path, other)), (path, other)


def objects(value: Any, at: str = "", path: tuple[Any, ...] = ()) -> Iterator[tuple[str, Any, Any]]:
    """Every object whose keys Mendari names, at every depth: where it stands as the writer pin
    names a place (`answers.*`, `keys[]`), where it is in this document, and the object."""
    key = path[-1] if path else None
    if isinstance(value, list):
        for step, item in enumerate(value):
            yield from objects(item, f"{at}[]", (*path, step))
    elif isinstance(value, dict) and at != "input":
        data = bool(path) and writer_pin.keyed_by_data(str(key), value)
        if not data:
            yield at, path, value
        for step, item in value.items():
            yield from objects(item, f"{at}.{'*' if data else step}".lstrip("."), (*path, step))


def _without(document: Any, path: tuple[Any, ...], key: str) -> Any:
    changed = copy.deepcopy(document)
    at = changed
    for step in path:
        at = at[step]
    del at[key]
    return changed


@EACH
def test_an_unknown_key_is_refused_wherever_mendari_names_the_keys(contract: Contract) -> None:
    for document in of(contract):
        for at, path, _ in objects(document):
            assert contract.problems(put(document, (*path, "added"), "x")), at


@EACH
def test_a_key_is_optional_or_null_only_where_a_writer_made_it_so(contract: Contract) -> None:
    """A key every vector has is missed when it is gone, and one no vector has null is refused
    null, at every depth. So a schema that lets a key go, or be null, needs a vector to show
    that a writer does, or a null the pin itself has among the key's values."""
    found = of(contract)
    mark = f"mendari-{contract.store}/{max(contract.marks)}"
    pin = json.loads(writer_pin.pin_path(mark).read_text())
    values = pin["values"].get(contract.name, {})
    pinned = {f"payload.{path}" for path, held in values.items() if None in held}
    keys: dict[str, list[dict[str, Any]]] = {}
    for document in found:
        for at, _, value in objects(document):
            keys.setdefault(at, []).append(value)
    for document in found:
        for at, path, value in objects(document):
            for key in value:
                if all(key in other for other in keys[at]):
                    assert contract.problems(_without(document, path, key)), f"{at}.{key} gone"
                if f"{at}.{key}" not in pinned and all(
                    other.get(key, 0) is not None for other in keys[at]
                ):
                    null = put(document, (*path, key), None)
                    assert contract.problems(null), f"{at}.{key} null"


@EACH
def test_an_event_of_another_store_kind_or_subject_is_refused(contract: Contract) -> None:
    if contract.name == RECORD:
        return
    other = {"engine": "registry", "registry": "engine"}[contract.store]
    for event in of(contract):
        assert contract.problems({**event, "store": other})
        assert contract.problems({**event, "event": f"{contract.name}.made_up"})
        assert contract.problems({**event, "subject": ""})
        assert contract.problems({**event, "subject": f"{event['subject']}\n"})
        assert contract.problems({**event, "subject": f"other:{event['subject']}"})
        if "subject" in contract.equal:  # another of the same grammar, and not its payload's
            moved = event["subject"][:-1] + ("2" if event["subject"].endswith("1") else "1")
            assert any("subject" in problem for problem in contract.problems(
                {**event, "subject": moved}))  # fmt: skip


# -- what a schema must refuse, by name ---------------------------------------------------------


def broken(store: str, name: str, document: Any, mark: int | None = None) -> list[str]:
    held = stored_contracts.contract(store, name, mark or CURRENT[store])
    assert held is not None
    return held.problems(document)


def test_a_string_is_no_boolean() -> None:
    proposed = first("engine", "action.proposed", free_text=True)
    said = broken("engine", "action.proposed", put(proposed, ("payload", "free_text"), "true"))
    assert said == ['payload.free_text: type "boolean"']


def test_a_list_s_items_keep_their_shape() -> None:
    replaced = first("engine", "client.keys_replaced")
    ids = [key["kid"] for key in replaced["payload"]["keys"]]
    assert broken("engine", "client.keys_replaced", put(replaced, ("payload", "keys"), ids)) == [
        'payload.keys.0: type "object"'
    ]


def test_a_vocabulary_is_closed() -> None:
    proposed = first("engine", "action.proposed")
    for key in ("disposition", "reason", "effect", "source"):
        assert broken("engine", "action.proposed", put(proposed, ("payload", key), "maybe"))
    recalled = put(first("registry", "agent.recalled"), ("payload", "severity"), "grave")
    assert broken("registry", "agent.recalled", recalled)


def test_a_kind_both_stores_chain_is_each_store_s_own() -> None:
    """`key.revoked` is in both chains: an API key's in the engine's, a publisher's key in the
    registry's."""
    ours, theirs = first("engine", "key.revoked"), first("registry", "key.revoked")
    assert broken("engine", "key.revoked", {**theirs, "store": "engine"})
    assert broken("registry", "key.revoked", {**ours, "store": "registry"})


@pytest.mark.parametrize(("public", "private"), [("agent.published", "agent.submitted"),
                                                 ("agent.yanked", "agent.recalled")])  # fmt: skip
def test_a_public_statement_carries_no_private_field(public: str, private: str) -> None:
    """Each field of the private record the statement is about, one at a time."""
    statement, record = first("registry", public), first("registry", private)
    fields = set(record["payload"]) - set(statement["payload"])
    assert {"by", "key_id", "row"} <= fields
    for field in fields:
        told = put(statement, ("payload", field), record["payload"][field])
        assert broken("registry", public, told) == [
            f"payload: holds keys the schema does not name: ['{field}']"
        ]


REVISED = [c for c in stored_contracts.contracts() if c.revision > 1]


@pytest.mark.parametrize("contract", REVISED, ids=named)
def test_a_revision_is_not_taken_for_another(contract: Contract) -> None:
    """A private `agent.published` of before the log's bridge where a public statement belongs,
    and the reverse; likewise of each kind whose payload changed."""
    before = stored_contracts.contract(contract.store, contract.name, min(contract.marks) - 1)
    assert before is not None
    assert before.revision == contract.revision - 1
    for event in of(contract):
        assert before.problems(event)
    for event in of(before):
        assert contract.problems(event)


def test_the_revised_kinds_are_these() -> None:
    assert {(c.store, c.name) for c in REVISED} == {
        ("engine", "decision.created"),
        ("registry", "agent.published"),
        ("registry", "agent.yanked"),
        ("registry", "report.shared"),
        ("registry", "site.ticket_issued"),
    }


def test_a_mark_chains_no_kind_of_a_later_one() -> None:
    reopened = first("engine", "log.reopened")
    assert stored_contracts.event_problems(reopened, store="engine", mark=5) == []
    assert stored_contracts.event_problems(reopened, store="engine", mark=4) == [
        "event: mendari-engine/4 chains no log.reopened"
    ]


# -- the stored record -------------------------------------------------------------------------


def records() -> list[Any]:
    return [document for _, name, _, document in vectors() if name == RECORD]


def test_the_record_s_variants_are_among_the_vectors() -> None:
    """An input kept in the record (PHI mode `off`) and one that is not, a shadow decision, one
    of a workflow run, one that abstained, one refused for its input, one read from FHIR, one
    whose agent wrote a text, and each outcome."""
    found = records()
    assert {record["input"] is None for record in found} == {True, False}
    assert {record["input_hash"].partition(":")[0] for record in found} == {"sha256", "hmac-sha256"}
    for key in ("shadow", "workflow_run", "written", "promotion"):
        assert any(key in record for record in found), key
    for key in ("governance", "data_coverage", "site_codes", "ehr_declaration", "input_issues"):
        assert any(record[key] for record in found), key
    assert any(not record["answers"] for record in found)
    assert any(record["errors"] for record in found)
    assert {record["outcome"] for record in found} == {"ABSTAIN", "AUTO", "BLOCK", "HUMAN_REVIEW"}


def test_a_record_that_names_a_format_is_another_revision() -> None:
    """`mendari.decision-record/1` is the record that names none (ADR-0040): one that does is
    not read as it, whatever it names."""
    for record in records():
        for said in ("mendari.decision-record/1", "mendari.decision-record/2", None):
            assert broken("engine", RECORD, {**record, "record_format": said})


def test_a_record_holds_no_evidence_where_it_keeps_no_input() -> None:
    record = next(r for r in records() if r["input"] is None and r["answers"])
    question = next(iter(record["answers"]))
    changed = put(record, ("answers", question, "evidence"), ["a synthetic quote"])
    assert broken("engine", RECORD, changed) == [f"answers.{question}.evidence: maxItems"]
    assert not broken("engine", RECORD, {**changed, "input": {"message": "synthetic"}})


def test_a_record_s_outcome_agrees_with_its_texts_and_its_shadow() -> None:
    held = next(r for r in records() if "written" in r and r["outcome"] == "HUMAN_REVIEW")
    assert broken("engine", RECORD, {**held, "outcome": "AUTO"})
    shadow = next(r for r in records() if "shadow" in r)
    assert broken("engine", RECORD, {**shadow, "outcome": "AUTO"})


def test_a_workflow_run_s_list_is_a_list_of_ids_and_states() -> None:
    record = next(r for r in records() if "workflow_run" in r)
    upstream = record["workflow_run"]["upstream"]
    for other in ([one["id"] for one in upstream], upstream[0], [{**upstream[0], "note": "x"}]):
        assert broken("engine", RECORD, put(record, ("workflow_run", "upstream"), other))


def test_a_list_of_one_type_may_say_what_its_fields_could_not_read() -> None:
    """The keys the schema lists as `unpinned`: the code writes them, and no vector has them."""
    held = stored_contracts.contract("engine", RECORD, CURRENT["engine"])
    assert held is not None
    record = next(
        r for r in records()
        if any("sources" not in kept and kept["fields"]
               for kept in (r["data_coverage"] or {"lists": {}})["lists"].values())
    )  # fmt: skip
    lists = record["data_coverage"]["lists"]
    name = next(n for n, kept in lists.items() if "sources" not in kept and kept["fields"])
    field = next(iter(lists[name]["fields"]))
    at = ("data_coverage", "lists", name, "fields", field)
    more = {
        **lists[name]["fields"][field],
        "follow": {"path": "medicationReference", "references": 1, "reached": 0},
        "unread_formats": {"pdf": 1},
        "unreadable": {"not_fetched": 1},
    }
    assert held.problems(put(record, at, more)) == []
    assert held.problems(put(record, (*at, "unreadable"), {"a reason of its own": 1}))


# -- what the published predecessor stored ------------------------------------------------------


def test_what_the_released_0_5_0_stored_fits_the_schemas_of_its_marks() -> None:
    """The observations of the published wheel (`tests/contracts/README.md`): its decisions and
    their events at engine `/5`, and its private publication and withdrawal at registry `/3`."""
    decisions = json.loads((RELEASED / "decisions.json").read_text())["cases"]
    chained = [("engine", 5, event) for case in decisions.values() for event in case["events"]]
    published = json.loads((RELEASED / "events.json").read_text())["publication"]
    chained += [("registry", 3, event) for event in published]
    for case in decisions.values():
        assert stored_contracts.record_problems(case["record"], mark=5) == []
    row = first("engine", "decision.created")  # the rest of the row, which they leave out
    for store, mark, event in chained:
        whole = {**row, "store": store, "event": event["kind"], "subject": event["subject"],
                 "payload": event["payload"], "writer": mark}  # fmt: skip
        assert stored_contracts.event_problems(whole, store=store, mark=mark) == []
    assert {event["kind"] for _, mark, event in chained if mark == 3} == {
        "agent.published",
        "agent.yanked",
    }


# -- what a run writes -------------------------------------------------------------------------


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What this test writes, apart from what the run has seen."""
    rows: list[Any] = []
    monkeypatch.setattr(stored_contracts, "_observed", rows)
    monkeypatch.setattr(stored_contracts, "_by_tests", set())
    monkeypatch.setattr(stored_contracts, "_found", [])
    return rows


def test_the_product_s_events_are_checked_and_a_test_s_own_are_not(
    seen: list[Any], tmp_path: Path
) -> None:
    """Each way to the database: an append in a session's own statement, one laid out for its
    commit, and a test's SQL."""
    with AuditStore(tmp_path / "a.db") as store:
        store.acknowledge_notice("notice:1:rn-1", version="1", actor="rn-1")
        assert [name for _, name, _, _ in seen] == ["notice.acknowledged"]
        with store._db.session(exclusive=True) as db:
            store._append(db, "retention", "retention.purged", {"inputs": "none"})
        with store._db.session(exclusive=True, reads=[]) as db:
            store._append(db, "retention", "retention.purged", {"inputs": "none"})
            db.commit_with([], "")
        assert store.verify()["ok"]
    assert stored_contracts.finish(CURRENT) == []


def test_a_row_that_breaks_its_schema_fails_the_run_and_shows_no_value(
    seen: list[Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AuditStore(tmp_path / "a.db") as store:
        store.acknowledge_notice("notice:1:rn-1", version="1", actor="rn-1")
    store_name, kind, row, test = seen[0]
    payload = {"actor": ["a secret name"], "org": None, "version": "1"}
    seen[0] = (store_name, kind, {**row, "payload": json.dumps(payload), "writer": 4}, test)
    stored_contracts.merge(["engine x: from another worker"])
    lines = stored_contracts.finish(CURRENT)
    assert lines[0].startswith("what a writer wrote breaks its schema")
    said = " ".join(lines)
    assert 'notice.acknowledged: payload.actor: type "string" (1 written, first in tests/' in said
    assert "notice.acknowledged: the whole: is not canonical JSON" in said
    assert "notice.acknowledged: writer: is not the mark's" in said
    assert "engine x: from another worker" in said
    assert "secret" not in said
    assert stored_contracts.finish(CURRENT) == []  # said once


def test_a_test_made_to_break_a_kind_is_excused_for_that_kind_alone(seen: list[Any]) -> None:
    """And each is there, in the file the table names."""
    for name, (kinds, why) in stored_contracts.MADE_TO_BREAK.items():
        file, _, function = name.partition("::")
        assert f"def {function}(" in (stored_contracts.ROOT / file).read_text()
        assert kinds and why
        for kind in (min(kinds), "notice.acknowledged"):
            row = {"event": kind, "payload": "{}", "record": "{}", "writer": 5}
            seen.append(("engine", kind, row, f"{name}[sqlite]"))
        lines = stored_contracts.finish(CURRENT)
        assert lines and all(" notice.acknowledged: " in line for line in lines[1:])
