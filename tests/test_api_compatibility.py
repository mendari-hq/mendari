# SPDX-License-Identifier: Apache-2.0
"""The HTTP API's published contract, each reviewed release against this tree (ADR-0040, section 2).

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
REVIEWED = check.BASE / "http-compatibility.json"  # against 0.5.0, the only long one
release = pytest.mark.parametrize("version", check.BASELINES)

OPERATION: Document = {
    "operationId": "note",
    "security": [{"session": []}, {"token": ["notes.write"]}],
    "parameters": [
        {"name": "X-Org", "in": "header", "required": True, "schema": {"type": "string"}},
        {"name": "limit", "in": "query", "schema": {"type": "integer", "maximum": 50}},
        {"name": "order", "in": "query", "schema": {"enum": ["old", "new"], "default": "old"}},
    ],
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Note"}}},
    },
    "responses": {
        "200": {
            "description": "Kept",
            "headers": {"ETag": {"required": True, "schema": {"type": "string"}}},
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
    hidden = http.Difference("GET /page", "open", "", "unknown", http.digest(["hidden"] * 2))
    found = http.differences(old, new, {**documents, **more})
    assert hidden in found  # a route with no schema is never passed over
    return [difference for difference in found if difference != hidden]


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
            lambda o, d, f: d[NOTE]["properties"].pop("kind"),
            BODY + "/properties/kind",
            id="removed request field",
        ),
        pytest.param(
            lambda o, d, f: (
                d[NOTE].pop("additionalProperties"),
                d[NOTE]["properties"].pop("kind"),
            ),
            BODY + "/properties/kind",
            id="removed request field that is still accepted",
        ),
        pytest.param(
            lambda o, d, f: o["requestBody"]["content"].update(
                {"application/json": {"schema": {"type": "object"}}}
            ),
            f"{BODY}/properties/kind {BODY}/properties/text",
            id="request body no longer described",
        ),
        pytest.param(
            lambda o, d, f: o["responses"]["200"]["headers"]["ETag"].update(required=False),
            "/responses/200/headers/etag",
            id="response header no longer required",
        ),
        pytest.param(
            lambda o, d, f: o["responses"]["200"]["headers"]["ETag"].update(
                schema={"type": ["string", "null"]}
            ),
            "/responses/200/headers/etag/schema/type",
            id="wider response header",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"][1]["schema"].update(maximum=20),
            "/parameters/query:limit/schema/maximum",
            id="lower query maximum",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"][2]["schema"]["enum"].remove("new"),
            "/parameters/query:order/schema/enum",
            id="narrower parameter enum",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"][2]["schema"].update(default="new"),
            "/parameters/query:order/schema/default",
            id="changed parameter default",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"].pop(1),
            "/parameters/query:limit",
            id="removed query parameter",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"][1].update(required=True),
            "/parameters/query:limit/required",
            id="query parameter now required",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"][0].update(required=False),
            "/parameters/header:x-org/required",
            id="request header no longer required",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"].append(dict(o["parameters"][1])),
            "/parameters/query:limit",
            id="parameter named twice",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"][1].pop("schema"),
            "/parameters/query:limit",
            id="parameter with no schema",
        ),
        pytest.param(
            lambda o, d, f: o["parameters"][1].update(explode=False),
            "/parameters/explode",
            id="unknown parameter key",
        ),
        pytest.param(lambda o, d, f: o.update(servers=[]), "/servers", id="unknown operation key"),
        pytest.param(
            lambda o, d, f: o["requestBody"].update({"x-more": 1}),
            "/requestBody/x-more",
            id="unknown body key",
        ),
        pytest.param(
            lambda o, d, f: o["requestBody"]["content"]["application/json"].update(encoding={}),
            "/requestBody/content/application~1json/encoding",
            id="unknown media key",
        ),
        pytest.param(
            lambda o, d, f: o["responses"]["200"].update(links={}),
            "/responses/200/links",
            id="unknown response key",
        ),
        pytest.param(
            lambda o, d, f: o["responses"]["200"]["headers"]["ETag"].update(style="simple"),
            "/responses/200/headers/etag/style",
            id="unknown response header key",
        ),
        pytest.param(
            lambda o, d, f: o["requestBody"].update(
                content={"text/plain": o["requestBody"]["content"].pop("application/json")}
            ),
            "/requestBody/content/application~1json",
            id="another request media type",
        ),
        pytest.param(
            lambda o, d, f: o["responses"]["200"]["content"].update({"text/plain": {}}),
            "/responses/200/content/text~1plain",
            id="new response media type",
        ),
        pytest.param(lambda o, d, f: o.pop("requestBody"), "/requestBody", id="removed body"),
        pytest.param(
            lambda o, d, f: f.update(
                {"worlds|open": {"openapi": "3.1.0", "security": None, "schemes": "1"}}
            ),
            "/worlds/open",
            id="changed security schemes",
        ),
        pytest.param(
            lambda o, d, f: f.update(
                {"worlds|open": {"openapi": "3.1.0", "security": [{"key": []}], "schemes": "0"}}
            ),
            "/worlds/open",
            id="changed application-wide security",
        ),
        pytest.param(lambda o, d, f: f.update({"auth_rules": "1"}), "/auth_rules", id="auth rules"),
        pytest.param(
            lambda o, d, f: f.update({"retry|GET /page": {"policy": "keyed"}}),
            "/retry",
            id="retry rule for a route that had none",
        ),
        pytest.param(
            lambda o, d, f: f.update({f"retry|{ROUTE}|fhir": True}),
            "/retry/fhir",
            id="new active retry attribute",
        ),
        pytest.param(
            lambda o, d, f: f.update({f"operations|{ROUTE}|open": "hidden"}),
            "",
            id="documented operation now hidden",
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


def _tagged(tag: str, **more: Any) -> Document:
    return {"type": "object", "required": ["t"], "properties": {"t": {"const": tag}, **more}}


def test_a_request_body_may_stop_being_required_and_never_start() -> None:
    old = deepcopy(OPERATION)
    old["requestBody"]["required"] = False
    pair = [old, DEFINITIONS], [OPERATION, DEFINITIONS]
    assert [(f.pointer, f.verdict) for f in http.operations(*pair)] == [
        ("/requestBody/required", "excluded")
    ]
    assert http.operations(*reversed(pair)) == []
    del old["requestBody"]
    assert [f.pointer for f in http.operations(*pair)] == ["/requestBody"]


def test_a_response_may_drop_a_media_type_and_a_keyword_of_the_old_side_is_read_too() -> None:
    old = deepcopy(OPERATION)
    old["responses"]["200"]["content"]["text/plain"] = {}
    assert http.operations([old, DEFINITIONS], [OPERATION, DEFINITIONS]) == []
    old["servers"] = []
    found = http.operations([old, DEFINITIONS], [OPERATION, DEFINITIONS])
    assert [(f.pointer, f.verdict) for f in found] == [("/servers", "unknown")]


THING: Document = {"type": "object", "properties": {"a": {"type": "string"}, "b": {}}}
LESS: Document = {"type": "object", "properties": {"b": {}}}


@pytest.mark.parametrize(
    ("old", "new", "pointers"),
    [
        (THING, LESS, ["/properties/a"]),
        (THING, {}, ["/properties/a", "/properties/b"]),
        (THING, True, ["/properties/a", "/properties/b"]),
        # A map still takes the name, as one more of its keys.
        (THING, {"type": "object", "additionalProperties": {}}, ["/properties/a", "/properties/b"]),
        (
            {"type": "array", "items": THING},
            {"type": "array", "items": LESS},
            ["/items/properties/a"],
        ),
        (
            {"type": "object", "additionalProperties": THING},
            {"type": "object", "additionalProperties": LESS},
            ["/additionalProperties/properties/a"],
        ),
        # Another conjunct of the old schema already proves the inclusion.
        ({**THING, "anyOf": [LESS, {}]}, {"anyOf": [LESS, {}]}, ["/properties/a"]),
        ({"anyOf": [THING, {"type": "null"}]}, {"anyOf": [LESS, {"type": "null"}]}, None),
        # `a` moved from one member to the other, so the names together are the same.
        (
            {"anyOf": [_tagged("x", a={}), _tagged("y", b={})]},
            {"anyOf": [_tagged("x"), _tagged("y", a={}, b={})]},
            ["/anyOf/0/anyOf"],
        ),
        # What was refused before was never read.
        ({"type": "object", "properties": {"a": False}}, {"type": "object"}, []),
        (LESS, {**THING, "properties": {"b": {}, "c": {}}}, []),
        (THING, THING, []),
    ],
)
def test_a_request_property_the_new_schema_stops_reading_is_reported(
    old: Any, new: Any, pointers: list[str] | None
) -> None:
    """An open object still accepts the name, and a 0.5.0 client's field is then ignored."""
    found = [f.pointer for f in compare(old, new, request=True)]
    if pointers is None:
        assert "/properties/a" in found
    else:
        assert found == pointers
    if pointers != ["/anyOf/0/anyOf"]:
        assert compare(old, new) == []  # no value is refused, which is all a response asks


def _kind(default: str) -> Document:
    return {"enum": ["a", "b"], "default": default}


@pytest.mark.parametrize(
    "shape",
    [
        lambda leaf: leaf,
        lambda leaf: {"$defs": {"kind": leaf}, "$ref": "#/$defs/kind"},
        lambda leaf: {"anyOf": [{"type": "null"}, leaf]},
        lambda leaf: {"oneOf": [{"type": "null"}, leaf]},
        lambda leaf: {"type": "array", "items": leaf},
        lambda leaf: {"type": "array", "prefixItems": [leaf]},
        lambda leaf: {"type": "object", "additionalProperties": leaf},
        lambda leaf: {
            "$defs": {
                "kind": leaf,
                "body": {"anyOf": [{"$ref": "#/$defs/kind"}, {"type": "null"}]},
            },
            "type": "object",
            "properties": {"a/b": {"$ref": "#/$defs/body"}},
        },
    ],
)
def test_a_changed_default_is_seen_wherever_it_sits(shape: Callable[[Document], Any]) -> None:
    old, same, new = shape(_kind("a")), shape(_kind("a")), shape(_kind("b"))
    none = shape({"enum": ["a", "b"]})
    assert compare(old, same, request=True) == []
    for a, b in ((old, new), (old, none), (none, old)):
        found = compare(a, b, request=True)
        assert found and {f.verdict for f in found} == {"unknown"}
        assert all(f.pointer.endswith("/default") for f in found)
        assert compare(a, b) == []


def test_what_a_request_means_is_read_once_around_a_loop() -> None:
    def tree(**more: Any) -> Document:
        node = {"type": "object", "properties": {"next": {"$ref": "#/$defs/node"}, **more}}
        return {"$defs": {"node": node}, "$ref": "#/$defs/node"}

    assert compare(tree(), tree(), request=True) == []
    found = compare(tree(leaf={}), tree(), request=True)
    assert "/properties/leaf" in {f.pointer for f in found}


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


def _needs(*names: str) -> Document:
    return {"type": "object", "required": list(names)}


def _refutes(a: Document, b: Document, value: Any) -> None:
    """`value` passes A and not B, so an answer of `included` would be wrong."""
    assert Draft202012Validator(a).is_valid(value)
    assert not Draft202012Validator(b).is_valid(value)
    assert compare(a, b)


def test_one_of_needs_the_same_members_or_members_that_cannot_both_match() -> None:
    a, b, ac = _needs("a"), _needs("b"), _needs("a", "c")
    assert compare({"oneOf": [a, b]}, {"oneOf": [b, a]}) == []
    both = {"a": 1, "b": 1}
    _refutes({"anyOf": [a, b]}, {"oneOf": [a, b]}, both)
    _refutes(a, {"oneOf": [a, b]}, both)
    # Each old member fits inside one new member, one for one, and two new ones then match.
    _refutes({"oneOf": [ac, b]}, {"oneOf": [a, b]}, both)
    _refutes({"oneOf": [ac]}, {"oneOf": [a, ac]}, {"a": 1, "c": 1})
    tagged = [_tagged(t) for t in "xyz"]
    assert compare(tagged[0], {"oneOf": tagged}) == []
    assert compare({"anyOf": tagged}, {"oneOf": tagged}) == []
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


@release
def test_the_released_documents_are_the_ones_the_released_digests_commit_to(version: str) -> None:
    saved = check.release(version)["http"]
    documents = check.documents(version)
    digests = {sha for worlds in saved["operations"].values() for sha in worlds.values()}
    schemes = {world["schemes"] for world in saved["worlds"].values()}
    assert documents.keys() == (digests - {"hidden"}) | schemes
    folded = check.read(check.BASE / f"openapi-{version}.json", limit=check.OPENAPI_LIMIT)
    assert http.unfold(folded) == documents
    folded["definitions"][0][1] = {"description": "private-sentinel"}
    with pytest.raises(ValueError, match="changed or invalid") as caught:
        http.unfold(folded)
    assert "private-sentinel" not in str(caught.value)


@release
def test_every_released_operation_is_compatible_with_itself(version: str) -> None:
    """So a difference below is a difference, never a keyword the comparator cannot read."""
    documents = check.documents(version)
    graphs = [graph for graph in documents.values() if isinstance(graph, list)]
    assert len(graphs) > 300
    assert all(http.operations(graph, graph) == [] for graph in graphs)


def test_no_released_key_role_could_use_the_operations_that_stopped_naming_a_key() -> None:
    """The reason the list gives for `/security`, from the released facts themselves."""
    saved = check.release("0.5.0")["http"]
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
    """A `410` needs a key. 0.5.0 refused it (`pending`), but for two operations it ignored it.
    The CDS hook's comes without the header too, so it is in a group of its own."""
    retry = check.release("0.5.0")["http"]["retry"]
    policies = [
        {retry[route]["policy"] for entry in g["differences"] for route in entry["operations"]}
        for g in check.read(REVIEWED)
        if {entry["pointer"] for entry in g["differences"]} == {"/responses/410"}
    ]
    assert sorted(map(sorted, policies)) == [["natural"], ["pending"]]


def test_a_409_is_reviewed_by_what_could_conflict_in_the_release() -> None:
    """Each is under a reason about conflicts, never among the statuses any route may give. The
    guard's own `409` (a window on another organization) exists with memberships alone."""
    reasons: dict[str, set[tuple[str, str]]] = {}
    for group in check.read(REVIEWED):
        for entry in group["differences"]:
            if entry["pointer"] == "/responses/409":
                places = reasons.setdefault(group["reason"], set())
                places |= {
                    (r, world) for r, worlds in entry["operations"].items() for world in worlds
                }
                assert "conflict" in group["reason"] or "409" in group["reason"]
    assert len({route for places in reasons.values() for route, _ in places}) == 39
    (guard,) = [places for reason, places in reasons.items() if "X-Mendari-Org" in reason]
    assert {world for _, world in guard} == {"hub", "memberships", "registry"}
    revoke = "DELETE /api/registry/tokens/{token_id}"  # revoking a token twice changes nothing
    assert [p for p in reasons.values() if (revoke, "registry") in p] == [guard]
    # What a client that sends no key can now meet is said to be new.
    for route in ("POST /cds-services/{service_id}", "POST /cds-services/{service_id}/feedback"):
        (reason,) = [reason for reason, places in reasons.items() if (route, "open") in places]
        assert reason.startswith("New for a client that sends no Idempotency-Key too")


@pytest.fixture(scope="module")
def tree() -> tuple[Document, Document]:
    """This tree's observation, and the documents its digests commit to."""
    documents: Document = {}
    return snapshot.candidate(documents), documents


@release
def test_this_tree_against_each_release_has_only_reviewed_differences(
    version: str, tree: tuple[Document, Document]
) -> None:
    candidate, documents = tree
    saved = check.release(version)
    check.compatible(version, saved, candidate, documents)

    name, sha256 = check.BASELINES[version].compatibility
    reviewed = check.read(check.BASE / name, sha256)
    with pytest.raises(ValueError, match="not shown compatible"):
        check.compatible(version, saved, candidate, documents, reviewed=[])
    with pytest.raises(ValueError, match="stale"):
        gone = deepcopy(reviewed[0])
        gone["differences"][0]["pointer"] = "/gone"
        check.compatible(version, saved, candidate, documents, reviewed=[*reviewed, gone])
    if version == "0.5.0":  # what was reviewed there is a difference from it, not of it
        with pytest.raises(ValueError, match="stale"):
            check.compatible(version, saved, saved, documents, reviewed=reviewed)

    # A real operation made to answer one value more, with its digest moved as a producer would.
    route = "GET /api/health/live"
    changed = deepcopy(candidate)
    graph = deepcopy(documents[candidate["http"]["operations"][route]["open"]])
    graph[0]["responses"]["200"]["headers"] = {}
    graph[0]["responses"]["private-sentinel"] = {"description": "private-sentinel"}
    sha = http.digest(graph)
    changed["http"]["operations"][route]["open"] = sha
    with pytest.raises(ValueError, match="not shown compatible") as caught:
        check.compatible(version, saved, changed, {**documents, sha: graph})
    assert "GET /api/health/live (open) /responses/<new>" in str(caught.value)
    assert "private-sentinel" not in str(caught.value)
    # A digest whose document nobody gave is refused, never passed over.
    with pytest.raises(ValueError, match="missing OpenAPI document"):
        check.compatible(version, saved, changed, documents)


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
