# SPDX-License-Identifier: Apache-2.0
"""The HTTP API's published contract, 0.5.0 against this tree (ADR-0040, section 2).

Requests may only widen and responses may only narrow. The comparator is tested first on small
contracts that have to fail and one that has to pass, then against jsonschema on generated
schemas and values, then on the real documents, whose reviewed differences are exact."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from jsonschema import Draft202012Validator
from scripts import check_contracts as check
from scripts import contract_snapshot as snapshot

from tests.support import http_inclusion as http
from tests.support.schema_inclusion import compare

Document = dict[str, Any]
ROUTE = "POST /api/notes"
REVIEWED = check.BASE / "http-compatibility.json"

OPERATION: Document = {
    "operationId": "note",
    "security": [{"session": []}, {"token": ["notes.write"]}],
    "parameters": [
        {"name": "X-Org", "in": "header", "required": True, "schema": {"type": "string"}},
        {"name": "limit", "in": "query", "schema": {"type": "integer", "maximum": 50}},
    ],
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Note"}}},
    },
    "responses": {
        "200": {
            "description": "Kept",
            "headers": {"ETag": {"schema": {"type": "string"}}},
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Kept"}}},
        },
        "409": {"description": "Conflict"},
    },
}
DEFINITIONS: Document = {
    "#/components/schemas/Note": {
        "type": "object",
        "additionalProperties": False,
        "required": ["text"],
        "properties": {
            "text": {"type": "string", "maxLength": 200},
            "kind": {"enum": ["plain", "urgent"], "default": "plain"},
        },
    },
    "#/components/schemas/Kept": {
        "type": "object",
        "required": ["id", "state"],
        "properties": {"id": {"type": "string"}, "state": {"enum": ["open", "closed"]}},
    },
}


def _world(operation: Document, definitions: Document) -> tuple[Document, Document]:
    """A whole observation of one operation, with the documents its digest commits to."""
    graph = [operation, definitions]
    observed = {
        "operations": {ROUTE: {"open": http.digest(graph)}, "GET /page": {"open": "hidden"}},
        "permissions": {ROUTE: {"write": ["open"]}},
        "worlds": {"open": {"openapi": "3.1.0", "security": None, "schemes": "0"}},
        "roles": {"author": ["write"]},
        "auth_rules": "0",
        "retry": {ROUTE: {"policy": "keyed", "status": 200, "reason": "its words"}},
    }
    return observed, {http.digest(graph): graph}


def _found(change: Callable[[Document, Document, Document], Any]) -> list[http.Difference]:
    """What the gate says of one change to the operation, its schemas or the observation."""
    old, documents = _world(OPERATION, DEFINITIONS)
    operation, definitions = deepcopy(OPERATION), deepcopy(DEFINITIONS)
    facts: Document = {}
    change(operation, definitions, facts)
    new, more = _world(operation, definitions)
    for path, value in facts.items():
        target = new
        *parents, last = path.split("|")
        for part in parents:
            target = target[part]
        if value is None:
            del target[last]
        else:
            target[last] = value
    return [
        d for d in http.differences(old, new, {**documents, **more}) if d.subject != "GET /page"
    ]


NOTE, KEPT = "#/components/schemas/Note", "#/components/schemas/Kept"
BODY = "/requestBody/content/application~1json/schema"
ANSWER = "/responses/200/content/application~1json/schema"


@pytest.mark.parametrize(
    ("change", "pointers"),
    [
        pytest.param(lambda o, d, f: f.update({f"operations|{ROUTE}": None}), "", id="removed"),
        pytest.param(
            lambda o, d, f: d[NOTE]["required"].append("kind"),
            BODY + "/required/kind",
            id="new required field",
        ),
        pytest.param(
            lambda o, d, f: d[NOTE]["properties"]["kind"]["enum"].remove("urgent"),
            BODY + "/properties/kind/enum",
            id="narrower request enum",
        ),
        pytest.param(
            lambda o, d, f: d[NOTE]["properties"]["text"].update(maxLength=100),
            BODY + "/properties/text/maxLength",
            id="lower maxLength",
        ),
        pytest.param(
            lambda o, d, f: d[NOTE]["properties"]["kind"].update(default="urgent"),
            BODY + "/properties/kind/default",
            id="changed default",
        ),
        pytest.param(
            lambda o, d, f: d[KEPT]["properties"]["state"]["enum"].append("gone"),
            ANSWER + "/properties/state/enum",
            id="new response enum value",
        ),
        pytest.param(
            lambda o, d, f: d[KEPT]["properties"]["id"].update(type=["string", "null"]),
            ANSWER + "/properties/id/type",
            id="nullable response",
        ),
        pytest.param(
            lambda o, d, f: d[KEPT]["required"].remove("id"),
            ANSWER + "/required/id",
            id="response field no longer required",
        ),
        pytest.param(
            lambda o, d, f: (d[KEPT]["required"].remove("id"), d[KEPT]["properties"].pop("id")),
            f"{ANSWER}/properties/id/type {ANSWER}/required/id",
            id="removed response field",
        ),
        pytest.param(lambda o, d, f: o["security"].pop(), "/security", id="changed auth"),
        pytest.param(
            lambda o, d, f: o["security"][1].update(token=["notes.admin"]),
            "/security",
            id="changed scope",
        ),
        pytest.param(
            lambda o, d, f: f.update({f"permissions|{ROUTE}": {"admin": ["open"]}}),
            "/permissions",
            id="changed permission",
        ),
        pytest.param(
            lambda o, d, f: f.update({"roles|author": []}), "/roles/author", id="weaker role"
        ),
        pytest.param(
            lambda o, d, f: f.update({f"retry|{ROUTE}|status": 201}),
            "/retry/status",
            id="different retry status",
        ),
        pytest.param(
            lambda o, d, f: f.update({f"retry|{ROUTE}": None}), "/retry", id="no retry policy"
        ),
        pytest.param(
            lambda o, d, f: o["responses"]["200"].pop("headers"),
            "/responses/200/headers/etag",
            id="missing response header",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"].pop(0),
            "/parameters/header:x-org",
            id="missing request header",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"].append(
                {"name": "X-New", "in": "header", "required": True, "schema": {}}
            ),
            "/parameters/header:x-new/required",
            id="new required header",
        ),
        pytest.param(
            lambda o, d, f: o["responses"].update({"410": {"description": "Gone"}}),
            "/responses/410",
            id="new status",
        ),
        pytest.param(
            lambda o, d, f: o["responses"].pop("409"), "/responses/409", id="removed status"
        ),
    ],
)
def test_a_breaking_change_fails_at_its_own_place(
    change: Callable[[Document, Document, Document], Any], pointers: str
) -> None:
    assert [difference.pointer for difference in _found(change)] == pointers.split(" ")


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda o, d, f: d[NOTE]["properties"].update(more={"type": "string"}),
            id="optional request property",
        ),
        pytest.param(
            lambda o, d, f: d[NOTE]["properties"]["kind"]["enum"].append("later"),
            id="wider request enum",
        ),
        pytest.param(
            lambda o, d, f: d[KEPT]["properties"].update(more={"type": "string"}),
            id="response property where others were allowed",
        ),
        pytest.param(
            lambda o, d, f: d[KEPT]["properties"]["state"].update(enum=["open"]),
            id="narrower response",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"].append(
                {"name": "page", "in": "query", "schema": {"type": "integer"}}
            ),
            id="optional parameter",
        ),
        pytest.param(
            lambda o, d, f: f.update({f"retry|{ROUTE}|reason": "new words"}), id="explanation"
        ),
        pytest.param(
            lambda o, d, f: f.update({f"retry|{ROUTE}|fhir": False}), id="inactive attribute"
        ),
        pytest.param(
            lambda o, d, f: f.update({"operations|GET /new": {"open": "hidden"}}),
            id="new operation",
        ),
    ],
)
def test_a_compatible_change_passes(change: Callable[[Document, Document, Document], Any]) -> None:
    assert _found(change) == []


def test_an_optional_property_is_a_break_where_the_old_schema_let_any_value_in() -> None:
    """The old request could carry that name with any value. The new one wants a string."""
    old: Document = {"type": "object", "properties": {}}
    new = {"type": "object", "properties": {"more": {"type": "string"}}}
    assert [(f.pointer, f.verdict) for f in compare(old, new)] == [
        ("/properties/more/type", "excluded")
    ]


@pytest.mark.parametrize(
    ("schema", "pointer"),
    [
        ({"not": {"type": "null"}}, "/not"),
        ({"type": "array", "items": {"multipleOf": 2}}, "/items/multipleOf"),
        ({"properties": {"a/b": {"patternProperties": {}}}}, "/properties/a~1b/patternProperties"),
        ({"allOf": [{}]}, "/allOf"),
        ({"type": "text"}, "/type"),
        ({"minLength": -1}, "/minLength"),
        ({"anyOf": []}, "/anyOf"),
        ({"properties": {"a": "text"}}, "/properties/a"),
        ({"$ref": "#/$defs/gone"}, "/$ref"),
        ({"$ref": "https://example.test/schema"}, "/$ref"),
        ({"$defs": {"a": {"$ref": "#/$defs/a"}}, "$ref": "#/$defs/a"}, ""),
    ],
)
def test_what_the_comparator_cannot_decide_is_unknown_even_against_itself(
    schema: Document, pointer: str
) -> None:
    found = compare(schema, schema)
    assert {(f.pointer, f.verdict) for f in found} == {(pointer, "unknown")}


def test_different_patterns_and_too_much_work_are_unknown() -> None:
    a, b = {"type": "string", "pattern": "^a$"}, {"type": "string", "pattern": "^[a]$"}
    assert [(f.pointer, f.verdict) for f in compare(a, b)] == [("/pattern", "unknown")]
    assert compare(a, a) == []
    wide = {"type": "object", "properties": {str(i): {"type": "string"} for i in range(50)}}
    assert compare(wide, wide) == []
    assert [f.verdict for f in compare(wide, wide, limit=20)] == ["unknown"]
    deep: Document = {}
    for _ in range(5000):
        deep = {"type": "array", "items": deep}
    assert [f.verdict for f in compare(deep, deep)] == ["unknown"]


def test_references_resolve_on_their_own_side_and_recursion_ends() -> None:
    def tree(leaf: Document) -> Document:
        node = {
            "type": "object",
            "required": ["leaf"],
            "properties": {
                "leaf": leaf,
                "next": {"anyOf": [{"$ref": "#/$defs/node"}, {"type": "null"}]},
            },
        }
        return {"$defs": {"node": node}, "$ref": "#/$defs/node"}

    short, long = tree({"type": "string", "maxLength": 3}), tree({"type": "string"})
    assert compare(short, long) == []
    assert [f.pointer for f in compare(long, short)] == [
        "/properties/leaf/maxLength",
        "/properties/next/anyOf/0/anyOf",
    ]


def test_one_of_needs_the_same_members_or_members_that_cannot_both_match() -> None:
    a, b = {"required": ["a"]}, {"required": ["b"]}
    assert compare({"oneOf": [a, b]}, {"oneOf": [b, a]}) == []
    # {"a": 1, "b": 1} passes the union and not the exclusive one.
    assert compare({"anyOf": [a, b]}, {"oneOf": [a, b]})
    # Each old member fits inside a new one. {"a": 1, "c": 1} then matches both new members.
    c = {"required": ["a", "c"]}
    assert compare({"oneOf": [c]}, {"oneOf": [a, c]})
    tagged = [
        {"type": "object", "required": ["t"], "properties": {"t": {"const": t}}} for t in "xyz"
    ]
    assert compare(tagged[0], {"oneOf": tagged}) == []
    assert compare({"type": "string"}, {"oneOf": [{"type": "string"}, {"type": "array"}]}) == []


# Generated schemas of the subset. Small on purpose: names, values and bounds often meet.
NAMES = st.sampled_from(["a", "b", "c"])
SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-1, 3),
    st.sampled_from([0.5, 1.0, 2.5]),
    st.sampled_from(["", "a", "bb", "ccc"]),
)
VALUES = st.recursive(
    SCALARS,
    lambda v: st.one_of(st.lists(v, max_size=3), st.dictionaries(NAMES, v, max_size=3)),
    max_leaves=6,
)
TYPES = ["null", "boolean", "integer", "number", "string", "array", "object"]


def _some(members: dict[str, st.SearchStrategy[Any]]) -> st.SearchStrategy[Document]:
    return st.fixed_dictionaries({}, optional=members)


def _larger(inner: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    few = st.integers(0, 3)
    number = _some(
        {
            "minimum": few,
            "maximum": few,
            "exclusiveMinimum": few,
            "exclusiveMaximum": few,
        }
    )
    array = _some(
        {
            "items": inner,
            "prefixItems": st.lists(inner, min_size=1, max_size=2),
            "minItems": few,
            "maxItems": few,
        }
    )
    mapping = _some(
        {
            "properties": st.dictionaries(NAMES, inner, max_size=3),
            "required": st.lists(NAMES, unique=True, max_size=2),
            "additionalProperties": inner,
            "minProperties": few,
            "maxProperties": few,
        }
    )
    unions = st.lists(inner, min_size=1, max_size=3)
    kinds = st.lists(st.sampled_from(TYPES), min_size=1, max_size=3, unique=True)
    typed = st.builds(
        lambda kind, *parts: {"type": kind, **{k: v for p in parts for k, v in p.items()}},
        st.one_of(st.sampled_from(TYPES), kinds),
        number,
        _some({"minLength": few, "maxLength": few}),
        array,
        mapping,
    )
    union = st.one_of(
        unions.map(lambda m: {"anyOf": m}),
        unions.map(lambda m: {"oneOf": m}),
    )
    both = st.builds(lambda a, b: {**a, **b}, typed, union)
    return st.one_of(typed, mapping, array, union, both)


SCHEMAS: st.SearchStrategy[Any] = st.recursive(
    st.one_of(
        st.booleans(),
        st.just({}),
        st.sampled_from(TYPES).map(lambda t: {"type": t}),
        st.lists(SCALARS, min_size=1, max_size=3).map(lambda v: {"enum": v}),
        SCALARS.map(lambda v: {"const": v}),
    ),
    _larger,
    max_leaves=6,
)


@st.composite
def _pairs(draw: st.DrawFn) -> tuple[Any, Any]:
    """Two schemas, the second usually the first with a place changed: those are the near misses."""
    a = draw(SCHEMAS)
    if draw(st.integers(0, 3)) == 0:
        return a, draw(SCHEMAS)
    b = deepcopy(a)
    target: Any = b
    while isinstance(target, dict) and target:
        key = draw(st.sampled_from(sorted(target)))
        inner = target[key]
        if key == "properties" and inner:
            inner = inner[draw(st.sampled_from(sorted(inner)))]
        elif key in ("anyOf", "oneOf", "prefixItems"):
            inner = draw(st.sampled_from(inner))
        if isinstance(inner, dict) and inner and draw(st.booleans()):
            target = inner
            continue
        change = draw(st.sampled_from(["drop", "replace", "same"]))
        if change == "drop":
            del target[key]
        elif change == "replace" and key in ("items", "additionalProperties"):
            target[key] = draw(SCHEMAS)
        elif change == "replace" and isinstance(target[key], int):
            target[key] = draw(st.integers(0, 3))
        elif change == "replace" and key in ("anyOf", "oneOf"):
            target["oneOf" if key == "anyOf" else "anyOf"] = target.pop(key)
        break
    return a, b


@settings(max_examples=1500, deadline=None)
@given(_pairs(), st.lists(VALUES, min_size=5, max_size=25))
def test_what_is_included_never_holds_a_value_the_other_refuses(
    pair: tuple[Any, Any], values: list[Any]
) -> None:
    a, b = pair
    if compare(a, b):
        return
    old, new = Draft202012Validator(a), Draft202012Validator(b)
    for value in values:
        if old.is_valid(value):
            assert new.is_valid(value), (a, b, value)


@settings(max_examples=300, deadline=None)
@given(SCHEMAS)
def test_a_schema_of_the_subset_is_decided_against_itself_and_everything(schema: Any) -> None:
    assert compare(schema, True) == [] == compare(False, schema)
    assert all(f.verdict in ("excluded", "unknown") for f in compare(schema, schema))


def test_the_released_documents_are_the_ones_the_released_digests_commit_to() -> None:
    saved = check.release()["http"]
    documents = check.documents()
    digests = {sha for worlds in saved["operations"].values() for sha in worlds.values()}
    schemes = {world["schemes"] for world in saved["worlds"].values()}
    assert documents.keys() == (digests - {"hidden"}) | schemes
    folded = check.read(check.BASE / "openapi-0.5.0.json", limit=check.OPENAPI_LIMIT)
    assert http.unfold(folded) == documents
    folded["definitions"][0][1] = {"description": "private-sentinel"}
    with pytest.raises(ValueError, match="changed or invalid") as caught:
        http.unfold(folded)
    assert "private-sentinel" not in str(caught.value)


def test_every_released_operation_is_compatible_with_itself() -> None:
    """So a difference below is a difference, never a keyword the comparator cannot read."""
    documents = check.documents()
    graphs = [graph for graph in documents.values() if isinstance(graph, list)]
    assert len(graphs) > 300
    assert all(http.operations(graph, graph) == [] for graph in graphs)


def test_no_released_key_role_could_use_the_operations_that_stopped_naming_a_key() -> None:
    """The reason the list gives for `/security`, from the released facts themselves."""
    saved = check.release()["http"]
    machine = {p for role in ("viewer", "service") for p in saved["roles"][role]}
    (group,) = [
        g
        for g in check.read(REVIEWED)
        if any(d["pointer"] == "/security" for d in g["differences"])
    ]
    routes = {route for entry in group["differences"] for route in entry["operations"]}
    assert len(routes) == 17
    for route in routes:
        assert not machine & saved["permissions"][route].keys()


def test_a_status_for_a_key_is_reviewed_by_what_the_release_did_with_one() -> None:
    """A `410` needs a key. 0.5.0 refused it (`pending`), but for two operations it ignored it."""
    retry = check.release()["http"]["retry"]
    policies = [
        {retry[route]["policy"] for entry in g["differences"] for route in entry["operations"]}
        for g in check.read(REVIEWED)
        if {entry["pointer"] for entry in g["differences"]} == {"/responses/410"}
    ]
    assert sorted(map(sorted, policies)) == [["natural"], ["pending"]]


def test_this_tree_against_the_release_has_only_reviewed_differences() -> None:
    documents: Document = {}
    candidate = snapshot.candidate(documents)
    saved = check.release()
    check.compatible(saved, candidate, documents)

    reviewed = check.read(REVIEWED, check.COMPATIBILITY_SHA256)
    with pytest.raises(ValueError, match="not shown compatible"):
        check.compatible(saved, candidate, documents, reviewed=[])
    with pytest.raises(ValueError, match="stale"):
        check.compatible(saved, saved, documents, reviewed=reviewed)

    # A real operation made to answer one value more, with its digest moved as a producer would.
    route = "GET /api/health/live"
    changed = deepcopy(candidate)
    graph = deepcopy(documents[candidate["http"]["operations"][route]["open"]])
    graph[0]["responses"]["200"]["headers"] = {}
    graph[0]["responses"]["private-sentinel"] = {"description": "private-sentinel"}
    sha = http.digest(graph)
    changed["http"]["operations"][route]["open"] = sha
    with pytest.raises(ValueError, match="not shown compatible") as caught:
        check.compatible(saved, changed, {**documents, sha: graph})
    assert "GET /api/health/live (open) /responses/<new>" in str(caught.value)
    assert "private-sentinel" not in str(caught.value)
    # A digest whose document nobody gave is refused, never passed over.
    with pytest.raises(ValueError, match="missing OpenAPI document"):
        check.compatible(saved, changed, documents)


@pytest.mark.parametrize("damage", ["duplicate", "wildcard", "reason", "member", "digest"])
def test_the_reviewed_list_is_exact(damage: str) -> None:
    old, documents = _world(OPERATION, DEFINITIONS)
    page = http.digest(["hidden", "hidden"])
    entry = {
        "pointer": "",
        "verdict": "unknown",
        "sha256": page,
        "operations": {"GET /page": ["open"]},
    }
    groups = [{"reason": "A page with no schema.", "differences": [entry]}]
    http.check(old, old, documents, groups)
    if damage == "duplicate":
        groups.append(deepcopy(groups[0]))
    elif damage == "wildcard":
        entry["operations"] = {"GET /*": ["open"]}
    elif damage == "reason":
        groups[0]["reason"] = " "
    elif damage == "member":
        entry["note"] = "also"
    else:
        entry["sha256"] = "0" * 64
    with pytest.raises(ValueError, match=r"compatib"):
        http.check(old, old, documents, json.loads(json.dumps(groups)))
