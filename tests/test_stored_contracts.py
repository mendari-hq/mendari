# SPDX-License-Identifier: Apache-2.0
"""The stored record and every kind of chained event have a versioned schema (ADR-0040, section
2; `tests/contracts/stored/`, `tests/support/stored_contracts.py`).

The inventory is exact: one schema for each kind each pinned mark writes, with the keys and the
values its pin holds, and the rules `rules.json` lists (`scripts/event_schemas.py`). The vectors
(`vectors/<store>.jsonl`, one event or record a line) hold synthetic data:
`tests/contracts/README.md` says where those of an earlier mark are from. Each fits the schema of
the mark that wrote it and no other mark's; and each, changed in one place in every way that could
pass for a stored row, is refused. What the whole suite writes is checked at the end of the run:
here, that the check sees it, and tells the product's rows from a test's."""

from __future__ import annotations

import copy
import functools
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest
from scripts import event_schemas

from mendari import AuditStore
from mendari.core.audit import ENGINE_SCHEMA
from tests.support import stored_contracts, writer_pin
from tests.support.older import LATEST
from tests.support.stored_contracts import RECORD, Contract

VECTORS = stored_contracts.SCHEMAS / "vectors"
RELEASED = stored_contracts.ROOT / "tests" / "contracts" / "releases" / LATEST.version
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


def first(store: str, name: str, /, mark: int | None = None, **having: Any) -> Any:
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
            "names ['note'], which mark 6 does not write",
        ),
        (
            "engine/decision.created.r1",
            lambda s: _payload(s)["required"].append("answer_sha256"),
            "requires ['answer_sha256'], which mark 2 does not write",
        ),
        (
            "engine/output.resolved",
            lambda s: _payload(s)["properties"]["verdict"]["enum"].append("kept"),
            "allows other values of verdict than mark 6 pins",
        ),
        (
            "engine/output.resolved",
            lambda s: _payload(s)["properties"].update(verdict={"type": "string"}),
            "allows other values of verdict than mark 6 pins",
        ),
        (  # a value the pin records as compatible, not one of those it was released with
            "common",
            lambda s: s["$defs"]["action_reason"]["enum"].remove("text_erased"),
            "allows other values of reason than mark 6 pins",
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
            "registry/key.revoked",
            lambda s: s["properties"].update(writer={"type": "integer"}),
            "its event's writer is not one of its marks",
        ),
        (
            "registry/key.revoked",
            lambda s: s["x-mendari"]["equal"].pop("row.key"),
            "its `equal` of row.key is not the one rules.json lists",
        ),
        (
            "registry/agent.accepted",
            lambda s: s["x-mendari"]["equal"].update(subject="{agent}"),
            "its `equal` of subject is not the one rules.json lists",
        ),
        (
            "engine/key.created",
            lambda s: _payload(s)["properties"].update(role={"type": "string"}),
            "its `closed` of payload.role is not the one rules.json lists",
        ),
        (
            "engine/governance.approved",
            lambda s: _payload(s)["properties"]["risk_level"]["enum"].append(4),
            "its `closed` of payload.risk_level is not the one rules.json lists",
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
        assert contract.problems({**event, "writer": 99})


def _at_place(value: Any, steps: list[str], path: tuple[Any, ...] = ()) -> Iterator[Any]:
    """Where a document holds a place named as `event_schemas.closed_places` names it."""
    if not steps:
        yield path, value
    elif steps[0] == "[]":
        for at, item in enumerate(value if isinstance(value, list) else ()):
            yield from _at_place(item, steps[1:], (*path, at))
    elif isinstance(value, dict):
        for key in value if steps[0] == "*" else {steps[0]} & set(value):
            yield from _at_place(value[key], steps[1:], (*path, key))


@pytest.mark.parametrize(
    ("contract", "at"),
    [
        pytest.param(contract, at, id=f"{named(contract)}-{at}")
        for contract in stored_contracts.contracts()
        for at in contract.equal
    ],
)
def test_a_value_that_is_not_the_payload_s_own_is_refused(contract: Contract, at: str) -> None:
    """An event under the wrong subject, or that names the wrong row or grade, of the right
    grammar: only the equality refuses it."""
    place = at.split(".") if at == "subject" else ["payload", *at.split(".")]
    for event in of(contract):
        ((path, value),) = _at_place(event, place)
        moved = value[:-1] + ("2" if value.endswith("1") else "1")
        assert contract.problems(put(event, path, moved)) == [f"{at}: is not {contract.equal[at]}"]


def test_a_value_no_vocabulary_lists_is_refused_wherever_one_is_closed() -> None:
    """Each place `rules.json` lists as closed, in every vector that has it, with a value of the
    same type that the list does not name."""
    for contract in stored_contracts.contracts():
        closed = event_schemas.rules(contract)["closed"]
        for place, allowed in closed.items():
            kinds = {type(value) for value in allowed} - {type(None)}
            found = [
                (document, path)
                for document in of(contract)
                for path, value in _at_place(document, place.replace("[]", ".[]").split("."))
                if value is not None
            ]
            assert found, f"{named(contract)}: no vector has {place}"
            for document, path in found:
                unknown = [other for kind, other in ((str, "an unknown value"), (int, 99))
                           if kind in kinds] or [99]  # fmt: skip
                # An error is at the place, or at the choice (`anyOf`) the place is in.
                where = [".".join(map(str, path[:at])) for at in range(1, len(path) + 1)]
                for other in unknown:
                    said = contract.problems(put(document, path, other))
                    assert any(line.partition(": ")[0] in where for line in said), (place, other)


# -- what one key of a payload says of another ---------------------------------------------------

GONE = object()
DIGEST = f"sha256:{'1' * 64}"
PULLED = {"accepted": True, "archive_sha256": "1" * 64, "key_id": f"ed25519:{'1' * 16}",
          "namespace": "acme", "registry": "https://registry.example"}  # fmt: skip
OF_ANOTHER_KEY: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
    ("action.proposed", {"name": "file_note"}, {"free_text": GONE}),
    ("action.proposed", {"name": "file_note"}, {"effect": None}),
    ("action.proposed", {"name": None}, {"free_text": True}),
    ("action.proposed", {"name": None}, {"effect": "write"}),
    ("automation.held", {"agent_id": None}, {"agent_digest": DIGEST}),
    ("card.feedback", {"outcome": "accepted"},
     {"override_reason": {"code": "other", "system": "urn:synthetic"}}),
    ("card.feedback", {"outcome": "overridden"},
     {"accepted_suggestions": ["680fc6a1-425d-5581-92bc-65a5ac729073"]}),
    ("membership.created", {"user": "user:cc06bde883e8b76f"}, {"user": GONE}),
    ("membership.created", {"user": "user:cc06bde883e8b76f"}, {"email_digest": DIGEST}),
    ("note.erased", {"reason": "request"}, {"erased_by": GONE}),
    ("note.erased", {"reason": "request"}, {"retention_days": 1}),
    ("note.erased", {"reason": "retention"}, {"retention_days": GONE}),
    ("note.erased", {"reason": "retention"}, {"erased_by": "dpo"}),
    ("store_version.created", {"source": "hub"}, {"pulled": GONE}),
    ("store_version.created", {"source": "edit"}, {"pulled": PULLED}),
]  # fmt: skip
CONDITIONS = ("if", "then", "else", "oneOf", "allOf")


def _changed(kind: str, having: dict[str, Any], change: dict[str, Any]) -> Any:
    event = first("engine", kind, **having)
    payload = {**event["payload"], **change}
    return {**event, "payload": {k: v for k, v in payload.items() if v is not GONE}}


def _taken(schema: Any, event: Any) -> bool:
    return bool(stored_contracts.validator(schema).is_valid(event))


def _looser(schema: Any) -> Iterator[tuple[str, Any]]:
    """A schema without each thing its payload's conditions ask, one at a time."""
    for word in ("then", "else"):
        asked = _payload(schema).get(word, {})
        assert set(asked) <= {"required", "properties"}, asked
        for at, key in enumerate(asked.get("required", ())):
            changed = copy.deepcopy(schema)
            del _payload(changed)[word]["required"][at]
            yield f"{word} requires {key}", changed
        for key in asked.get("properties", {}):
            changed = copy.deepcopy(schema)
            del _payload(changed)[word]["properties"][key]
            yield f"{word} holds {key}", changed
    if "oneOf" in _payload(schema):
        changed = copy.deepcopy(schema)
        either = _payload(changed).pop("oneOf")
        yield "oneOf", copy.deepcopy(changed)
        _payload(changed)["anyOf"] = either
        yield "oneOf, not both", changed


@pytest.mark.parametrize(("kind", "having", "change"), OF_ANOTHER_KEY)
def test_a_key_is_refused_for_what_another_says(
    kind: str, having: dict[str, Any], change: dict[str, Any]
) -> None:
    """Such as a proposal that names an action and does not say whether it can hold free text:
    each key is of its own type, and the schema's condition alone refuses the payload."""
    event = _changed(kind, having, change)
    assert broken("engine", kind, event)
    held = stored_contracts.contract("engine", kind, CURRENT["engine"])
    assert held is not None
    without = copy.deepcopy(dict(held.schema))
    for word in CONDITIONS:
        _payload(without).pop(word, None)
    assert _taken(without, event)


def test_every_condition_of_an_event_s_payload_has_a_case() -> None:
    """A condition taken out of a schema, whole or in part, lets one of the cases through."""
    conditional = [
        contract
        for contract in stored_contracts.contracts()
        if contract.name != RECORD and set(CONDITIONS) & set(_payload(contract.schema))
    ]
    assert {(c.store, c.name) for c in conditional} == {("engine", k) for k, _, _ in OF_ANOTHER_KEY}
    for contract in conditional:
        events = [_changed(*case) for case in OF_ANOTHER_KEY if case[0] == contract.name]
        for what, schema in _looser(contract.schema):
            assert any(_taken(schema, event) for event in events), f"{contract.name}: {what}"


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
        ("engine", "decisions.record"),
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


def records(mark: int | None = None) -> list[Any]:
    """The record vectors: every mark's, or one mark's."""
    return [
        document
        for _, name, wrote, document in vectors()
        if name == RECORD and mark in (None, wrote)
    ]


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
    not read as it, whatever it names. `/2` (mendari-engine/6) names itself, and keeps its
    replay member: one that names another format, or none, or has no member, is not it."""
    for record in records(5):
        for said in ("mendari.decision-record/1", "mendari.decision-record/2", None):
            assert broken("engine", RECORD, {**record, "record_format": said}, mark=5)
    current = records(CURRENT["engine"])
    assert current
    for record in current:
        for said in ("mendari.decision-record/1", "mendari.decision-record/3", None):
            assert broken("engine", RECORD, {**record, "record_format": said})
        for key in ("record_format", "policy_replay"):
            assert broken("engine", RECORD, {k: v for k, v in record.items() if k != key})


def test_a_record_holds_no_evidence_where_it_keeps_no_input() -> None:
    record = next(r for r in records(CURRENT["engine"]) if r["input"] is None and r["answers"])
    question = next(iter(record["answers"]))
    changed = put(record, ("answers", question, "evidence"), ["a synthetic quote"])
    assert broken("engine", RECORD, changed) == [f"answers.{question}.evidence: maxItems"]
    assert not broken("engine", RECORD, {**changed, "input": {"message": "synthetic"}})


def test_a_record_s_outcome_agrees_with_its_texts_and_its_shadow() -> None:
    current = records(CURRENT["engine"])
    held = next(r for r in current if "written" in r and r["outcome"] == "HUMAN_REVIEW")
    assert broken("engine", RECORD, {**held, "outcome": "AUTO"})
    shadow = next(r for r in current if "shadow" in r)
    assert broken("engine", RECORD, {**shadow, "outcome": "AUTO"})


def test_a_workflow_run_s_list_is_a_list_of_ids_and_states() -> None:
    record = next(r for r in records(CURRENT["engine"]) if "workflow_run" in r)
    upstream = record["workflow_run"]["upstream"]
    for other in ([one["id"] for one in upstream], upstream[0], [{**upstream[0], "note": "x"}]):
        assert broken("engine", RECORD, put(record, ("workflow_run", "upstream"), other))


def test_a_list_of_one_type_may_say_what_its_fields_could_not_read() -> None:
    """The keys the schema lists as `unpinned`: the code writes them, and no vector has them."""
    held = stored_contracts.contract("engine", RECORD, CURRENT["engine"])
    assert held is not None
    record = next(
        r for r in records(CURRENT["engine"])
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


def test_what_the_latest_release_stored_fits_the_schemas_of_its_marks() -> None:
    """The observations of the published wheel (`tests/contracts/README.md`): its decisions and
    their events at engine `/6`, and its publication and withdrawal, private and public, at
    registry `/4`."""
    decisions = json.loads((RELEASED / "decisions.json").read_text())["cases"]
    chained = [("engine", 6, event) for case in decisions.values() for event in case["events"]]
    published = json.loads((RELEASED / "events.json").read_text())["publication"]
    chained += [("registry", 4, event) for event in published]
    for case in decisions.values():
        assert stored_contracts.record_problems(case["record"], mark=6) == []
    row = first("engine", "decision.created")  # the rest of the row, which they leave out
    for store, mark, event in chained:
        whole = {**row, "store": store, "event": event["kind"], "subject": event["subject"],
                 "payload": event["payload"], "writer": mark}  # fmt: skip
        assert stored_contracts.event_problems(whole, store=store, mark=mark) == []
    assert {event["kind"] for _, mark, event in chained if mark == 4} == {
        "agent.submitted",
        "agent.published",
        "agent.recalled",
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
    stored_contracts.merge([("engine x: from another worker", 2, "tests/a.py::b")])
    lines = stored_contracts.finish(CURRENT)
    assert lines[0].startswith("what a writer wrote breaks its schema")
    said = " ".join(lines)
    assert 'notice.acknowledged: payload.actor: type "string" (1 written, first in tests/' in said
    assert "notice.acknowledged: the whole: is not canonical JSON" in said
    assert "notice.acknowledged: writer: is not the mark's" in said
    assert "engine x: from another worker (2 written, first in tests/a.py::b)" in said
    assert "secret" not in said
    assert stored_contracts.finish(CURRENT) == []  # said once


def test_a_test_made_to_break_a_kind_is_excused_for_that_kind_alone(seen: list[Any]) -> None:
    """And each is there, in the file the table names."""
    for name, (kinds, why) in stored_contracts.MADE_TO_BREAK.items():
        file, _, function = name.partition("::")
        assert f"def {function}(" in (stored_contracts.ROOT / file).read_text()
        assert kinds and why
        for kind in (min(kinds), "notice.acknowledged"):
            row = {"event": kind, "payload": "{}", "record": "{}", "writer": ENGINE_SCHEMA.version}
            seen.append(("engine", kind, row, f"{name}[sqlite]"))
        lines = stored_contracts.finish(CURRENT)
        assert lines and all(" notice.acknowledged: " in line for line in lines[1:])


def test_what_several_workers_found_is_said_once_with_every_row_counted(seen: list[Any]) -> None:
    row = {"event": "notice.acknowledged", "payload": "{}", "writer": ENGINE_SCHEMA.version}
    seen.append(("engine", "notice.acknowledged", row, "tests/c.py::d"))
    here = stored_contracts.verdict(CURRENT)
    line = next(line for line, _, _ in here if line.endswith("lacks actor, org, version"))
    seen.append(("engine", "notice.acknowledged", row, "tests/c.py::d"))
    stored_contracts.merge([(line, 18, "tests/a.py::b")])
    stored_contracts.merge([(line, 3, "tests/e.py::f")])
    said = [told for told in stored_contracts.finish(CURRENT) if line in told]
    assert said == [f"  {line} (22 written, first in tests/a.py::b)"]


@pytest.mark.parametrize("text", ["{", "", None])
def test_a_row_that_is_not_json_is_said_and_hides_no_other(seen: list[Any], text: Any) -> None:
    """It is a line like any other: the run still says the rest, and forgets the rows."""
    test = "tests/a.py::b"
    seen.append(
        ("engine", "user.recorded", {"payload": text, "writer": ENGINE_SCHEMA.version}, test)
    )
    seen.append(("engine", RECORD, {"record": text}, test))
    seen.append(
        ("engine", "notice.acknowledged", {"event": "notice.acknowledged", "payload": "{}"}, test)
    )
    lines = stored_contracts.finish(CURRENT)
    assert f"  engine user.recorded: the whole: is not JSON (1 written, first in {test})" in lines
    assert f"  engine {RECORD}: the whole: is not JSON (1 written, first in {test})" in lines
    assert any("engine notice.acknowledged: payload: lacks" in line for line in lines)
    assert seen == []


@pytest.mark.parametrize("workers", ["0", "2"])
def test_a_run_that_writes_a_broken_row_fails(workers: str, tmp_path: Path) -> None:
    """A run of its own, in one process and under pytest-xdist: its one test passes, the product
    writes a row its schema (a copy, made wrong) refuses, and the run says so and fails."""
    moved = tmp_path / "stored"
    shutil.copytree(stored_contracts.SCHEMAS, moved)
    _edit(
        moved / "engine" / "notice.acknowledged.schema.json",
        lambda schema: _payload(schema)["required"].append("made_up"),
    )
    (tmp_path / "wrong_schemas.py").write_text(
        "from pathlib import Path\n\n"
        "def pytest_sessionstart(session):\n"
        "    from tests.support import stored_contracts\n"
        f"    stored_contracts.SCHEMAS = Path({str(moved)!r})\n"
    )
    paths = [str(tmp_path), str(stored_contracts.ROOT)]
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", workers]
    command += ["-p", "wrong_schemas"]
    command += ["tests/test_notice.py::test_a_new_notice_version_asks_again[sqlite]"]
    ran = subprocess.run(
        command,
        cwd=stored_contracts.ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(paths)},
        capture_output=True,
        text=True,
    )
    said = ran.stdout + ran.stderr
    assert "1 passed" in said, said[-3000:]
    assert "engine notice.acknowledged: payload: lacks made_up (1 written, first in" in said
    assert ran.returncode == pytest.ExitCode.TESTS_FAILED, said[-3000:]
