# SPDX-License-Identifier: Apache-2.0
"""Every operation of the API's own OpenAPI document, driven against a deployment that holds
something, by a caller who may use it (ADR-0031, section 3).

Four deployments, each read from its own `app.openapi()`: open (92 operations), sign-in with
roles from claims (92), memberships under PHI mode `encrypt` (107), and memberships with the
registry, the agent store and the registry's reviewers (180). No request leaves the process.

**A seeded world** (`tests/support/contract_world.py`). An operation asked with made-up
identifiers is refused at the door, and nothing of what it does is then held to anything. Each
deployment holds what its operations act on (decisions that await review, are automated or run
in shadow mode, with held texts and held actions; a hold, an approval, a key; with the registry
and the store on, a namespace with a published agent and a stored version, and more), a path's
identifiers are real ones, made for the operation that uses them (`RECIPES`), and each
operation is asked by a caller whose role holds its permission (`server/auth.py`
`PERMISSIONS`), never by one administrator for all.

**Reached.** Every documented operation answers under 400 to its own request, or is on
`UNREACHED` with why it cannot here. An operation on that list that does answer fails the
test: the list holds only what is true. It is empty.

**Asked three ways.** Its own request. The same request for what is not there: the path's
identifiers ones nothing has (`nowhere`). And the same request again with a marker in each
place a caller's value can go (`marked`): every property of the body in turn, an item of every
array, a key of every map, each branch of an `anyOf`, and every query parameter. A text is
marked twice, plainly and as a well-formed id (`MARKER_ID`), so that a field that checks its
shape (a decision id, a namespace) lets it through to the lookup that could repeat it; and a map
of FHIR resources (a hook's prefetch) is given the marker as a key holding a Patient. A marked
request is made as its recipe makes the operation's own, so that what a request used up (a
review resolved, a key revoked) is there again for the next. An operation is marked once: in
the open deployment if it has it, else in the fullest. A signed record (a ticket, a report, a
yank, an evaluation) is marked like any body, and is then a bad signature, refused before the
marked field is read: the fuzz files hold those parsers.

**What each answer is held to**, whatever its status:

- never a 5xx;
- `X-Request-Id` on every answer;
- a `204` has no body, an NDJSON answer parses line by line;
- under `/fhir/` (and an agent's `fhir/decide`), a JSON answer is a structurally valid FHIR
  resource, an `OperationOutcome` for an error included;
- under `/api/`, an error is `{"detail", "request_id"}`;
- under `/api/` and `/registry/`, a JSON answer under 400 conforms to the schema the document
  declares for it. What that holds is the document's: most operations declare an object or a
  list and no more, and the answers that matter most (a decision, a decision as the trail
  answers it, the review queue and its counts) declare what they always hold
  (`server/shared.py`).

**No echo: an error repeats no value it was sent.** No answer of 400 or more holds the marker.
The rule, exactly: an error may name an identifier taken from the path, which is in the URL the
caller sent and tells them which resource was not found; it may not repeat a value of the body
or of the query string (case text, a name, a label, a key the caller made up), which end up in
logs and in a browser's console. One kind of body is not a caller's value in this sense, an
agent's own files (`SOURCE`). And one answer names a query's key: a FHIR search asked to be
strict says which search parameter it does not know (`NAMED`), as FHIR's servers do. Both are
held here by name, so that neither grows unseen.

**The corpus** (`tests/fixtures/contract/`, `test_a_request_that_once_broke_the_contract`): each
request that once got an answer the contract forbids, kept with its fix.
"""

from __future__ import annotations

import copy
import json
import re
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from mendari.server.app import create_app
from mendari.server.errors import fhir_route
from mendari.standards import fhir_structure
from tests.conftest import TRIAGE_DIR
from tests.support.contract_world import MODES, RECIPES, TRIAGE, UNREACHED, World
from tests.test_held_texts import writing

MARKER = "synthetic_contract_value_81374"
# The marker again, as a value a field that checks its shape takes, so that the request gets past
# the check to what looks the value up: a well-formed decision id (a version 4 UUID), which is
# also a namespace's, an agent's or an organization's name (lowercase letters, digits and
# dashes). Planted beside the first wherever a text goes; where the document declares a pattern,
# only the markers it takes.
MARKER_ID = "8137c0de-5eed-4abc-8def-0c0de0c0de00"
MARKER_HEX = "8137c0de" * 8
MARKERS = (
    MARKER,
    MARKER_ID,
    "sha256:" + MARKER_HEX,
    MARKER_HEX,
    MARKER_HEX[:16],
    "ohi_" + MARKER.ljust(43, "x"),
)
# A map of FHIR resources (a hook's prefetch) is also given the marker as a key holding a
# Patient: a Patient that is not the hook's own is refused, and the refusal must not name the key.
PATIENT = {"resourceType": "Patient", "id": "synthetic-contract-patient"}
NOTHING = "nothing-has-this-id"  # an identifier in a path that names nothing
# How many places of a body the document leaves open take the marker, for one operation.
OPEN_PLACES = 6
# Where an operation is asked again with the marker: in the deployment with nothing on, each of
# its operations; in the fullest, each operation the first does not have. The two between hold
# the same routes under other callers.
MARKED = ("open", "registry")
OPERATIONS = {"open": 92, "claims": 92, "memberships": 107, "registry": 180}
# An agent's files are its source, not a caller's value in the rule's sense: the answer that
# says why an edited version does not load names what is wrong in them, as a compiler does
# (`tests/test_manifest_problems.py` holds those wordings, and the store looks for PHI in a
# version's files before it keeps any). The marker goes in every other place of these bodies.
SOURCE = {"POST /api/store/versions/{digest}/edits": ("files", "content")}
# The one thing of a query an answer of 400 or more may repeat. A FHIR search asked to be strict
# (`Prefer: handling=strict`) names the search parameter it does not know, at most 64 characters
# of it (`standards/search.py`): that name is how such a client learns which of its parameters
# was refused, and FHIR's servers answer so. Without the header the parameter is passed over.
STRICT = {"prefer": "handling=strict"}
SEARCHES = re.compile(r"^(GET /fhir/[A-Z][A-Za-z]+|POST /fhir/[A-Z][A-Za-z]+/_search)$")
NAMED = re.compile(rf'"diagnostics":"{MARKER} is not a search parameter of [A-Za-z]+"')
assert tuple(OPERATIONS) == MODES
CORPUS = sorted((Path(__file__).parent / "fixtures" / "contract").glob("*.json"))


def resolved(schema: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        target: Any = doc
        for key in schema["$ref"].removeprefix("#/").split("/"):
            target = target[key]
        schema = target
    return schema


def text_for(schema: dict[str, Any]) -> str:
    """A text the schema takes: its pattern's and its lengths'."""
    pattern = schema.get("pattern")
    known = {
        r"^ohi_[A-Za-z0-9_-]{43}$": "ohi_" + "a" * 43,
        r"^[0-9a-f]{16}$": "a" * 16,
        r"^[0-9a-f]{64}$": "a" * 64,
        r"^sha256:[0-9a-f]{64}$": "sha256:" + "a" * 64,
        r"^[a-z][a-z0-9_]{0,63}$": "look_up_medications",
        r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$": "ehr",
    }
    if pattern in known:
        return known[pattern]
    assert pattern is None, f"a pattern the sampler does not know: {pattern}"
    return "synthetic"[: schema.get("maxLength", 9)].ljust(schema.get("minLength", 0), "c")


def sample(schema: dict[str, Any], doc: dict[str, Any]) -> Any:
    """A value the schema takes, with every property it names."""
    schema = resolved(schema, doc)
    for key in ("const", "default"):
        if key in schema:
            return copy.deepcopy(schema[key])
    if schema.get("enum"):
        return schema["enum"][0]
    for key in ("anyOf", "oneOf"):
        if key in schema:
            branches = [b for b in schema[key] if resolved(b, doc).get("type") != "null"]
            return sample(branches[0], doc)
    kind = schema.get("type")
    if kind == "object":
        return {name: sample(sub, doc) for name, sub in schema.get("properties", {}).items()}
    if kind == "array":
        return [sample(schema.get("items", {}), doc)]
    if kind == "string":
        return text_for(schema)
    if kind in ("integer", "number"):
        return schema.get("minimum", 1)
    if kind == "boolean":
        return False
    return None if kind == "null" else {}


def marked(value: Any, schema: dict[str, Any], doc: dict[str, Any]) -> Iterator[Any]:
    """`value` again, once for each place a caller's own value can go in it, with the marker
    there: a text, an item more in an array, a key more in a map, and each branch of an
    `anyOf` that takes a text or an object. Every property the document declares is marked;
    of what it leaves open (a decision's input, a FHIR resource, a hook's request), `OPEN_PLACES`
    places, spread over the value."""
    places = list(_marked(value, resolved(schema, doc), doc, declared=True))
    named = [changed for changed, declared in places if declared]
    left = [changed for changed, declared in places if not declared]
    step = max(1, len(left) // OPEN_PLACES)
    yield from named
    yield from left[::step][:OPEN_PLACES]


def markers_for(schema: dict[str, Any], doc: dict[str, Any]) -> list[str]:
    """The markers a text of this schema takes: those its pattern matches, or, with none, the
    plain one and the one shaped as an id."""
    branches = [resolved(b, doc) for b in schema.get("anyOf", schema.get("oneOf", []))]
    patterns = {s["pattern"] for s in (schema, *branches) if isinstance(s.get("pattern"), str)}
    if not patterns:
        return [MARKER, MARKER_ID]
    taken = [m for m in MARKERS if all(re.fullmatch(p, m) for p in patterns)]
    assert taken, f"no marker takes the pattern {sorted(patterns)}"
    return taken


def _marked(
    value: Any, schema: dict[str, Any], doc: dict[str, Any], *, declared: bool
) -> Iterator[Any]:
    branches = [resolved(b, doc) for b in schema.get("anyOf", schema.get("oneOf", []))]
    kinds = {schema.get("type"), *(branch.get("type") for branch in branches)}
    if isinstance(value, str) or (value is None and "string" in kinds):
        for marker in markers_for(schema, doc):
            yield marker, declared
    if "object" in kinds and not isinstance(value, dict):
        yield {MARKER: MARKER}, declared
    if isinstance(value, dict):
        yield {**value, MARKER: MARKER}, declared
        if any(isinstance(kept, dict) and "resourceType" in kept for kept in value.values()):
            yield {**value, MARKER: PATIENT}, True  # a map of resources: always planted
        properties = dict(schema.get("properties", {}))
        for branch in branches:
            properties = {**branch.get("properties", {}), **properties}
        for name, kept in value.items():
            known = name in properties
            inner = resolved(properties.get(name, {}), doc)
            for changed, was in _marked(kept, inner, doc, declared=declared and known):
                yield {**value, name: changed}, was
    if isinstance(value, list):
        yield [*value, MARKER], declared
        items = resolved(schema.get("items", {}), doc)
        for position, kept in enumerate(value):
            for changed, was in _marked(kept, items, doc, declared=declared and bool(items)):
                yield [*value[:position], changed, *value[position + 1 :]], was


@pytest.mark.parametrize("mode", MODES)
def test_every_documented_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    def offline(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("the contract test attempted a network connection")

    monkeypatch.setattr(socket, "create_connection", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    marked_before = plain_operations(tmp_path) if mode == "registry" else set()
    world = World(mode, tmp_path, monkeypatch)
    doc = world.doc
    for schema in doc["components"]["schemas"].values():
        Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(doc)
    own: dict[str, int] = {}  # what each operation's own request answered
    echoed: list[str] = []
    named: set[str] = set()  # the searches that named a parameter they were strictly asked for

    def held(operation: str, declared: dict[str, Any], url: str, answer: Any) -> None:
        """One answer against what every answer is held to."""
        label = f"{mode} {operation} -> {answer.status_code}"
        assert answer.status_code < 500, f"{label}: {answer.text[:300]}"
        assert answer.headers.get("x-request-id"), label
        media = answer.headers.get("content-type", "").split(";")[0]
        if answer.status_code >= 400:
            said, allowed = (
                NAMED.subn("", answer.text) if SEARCHES.match(operation) else (answer.text, 0)
            )
            if any(marker in said for marker in MARKERS):
                echoed.append(f"{label}: {answer.text[:200]}")
            if allowed:
                named.add(operation)
            if url.startswith("/api/") and not fhir_route(url):
                assert {"detail", "request_id"} <= answer.json().keys(), label
        if answer.status_code == 204:
            assert not answer.content, label
        elif fhir_route(url) and "json" in media:
            issues = fhir_structure.blocking(fhir_structure.check(answer.json()))
            assert not issues, f"{label}: {issues[:2]}"
        elif answer.is_success and url.startswith(("/api/", "/registry/")):
            content = declared["responses"].get(str(answer.status_code), {}).get("content", {})
            if "ndjson" in media:
                for line in answer.iter_lines():
                    json.loads(line)
            elif "json" in media and media in content:
                validator.evolve(schema=content[media]["schema"]).validate(answer.json())

    with world:
        for path, operations in doc["paths"].items():
            for method, declared in operations.items():
                operation = f"{method.upper()} {path}"
                sent = request_for(world, operation, declared)
                answer = world.client.request(method, sent["url"], **sent["call"])
                own[operation] = answer.status_code
                held(operation, declared, sent["url"], answer)
                for url in nowhere(path):
                    held(
                        operation, declared, url, world.client.request(method, url, **sent["call"])
                    )
                if mode in MARKED and operation not in marked_before:
                    for url, call in asked_again(world, operation, declared, sent):
                        held(operation, declared, url, world.client.request(method, url, **call))
    reached = {operation for operation, status in own.items() if status < 400}
    assert not echoed, "\n".join(echoed)
    if mode == "open":  # the one allowance is used by every search, and by nothing else
        assert named == {operation for operation in own if SEARCHES.match(operation)}
    assert len(own) == OPERATIONS[mode]
    missed = sorted(set(own) - reached - set(UNREACHED))
    assert not missed, "\n".join(f"{operation}: {own[operation]}" for operation in missed)
    assert not sorted(reached & set(UNREACHED)), "on UNREACHED, and reached"


def nowhere(path: str) -> Iterator[str]:
    """The operation's path with identifiers nothing has: every one of them, and, where an
    agent is named beside others, the agent's kept, so that the request gets past the agent to
    the lookup of the rest."""
    names = set(re.findall(r"\{([^}]+)\}", path))
    if names:
        yield re.sub(r"\{[^}]+\}", NOTHING, path)
    if {"namespace", "name"} < names:
        kept = dict(zip(("namespace", "name"), TRIAGE, strict=True))
        yield re.sub(r"\{([^}]+)\}", lambda found: kept.get(found[1], NOTHING), path)


def plain_operations(tmp_path: Path) -> set[str]:
    """The operations of a deployment with nothing on: those every deployment has."""
    with TestClient(create_app(db_path=tmp_path / "plain.db", agents_paths=[TRIAGE_DIR])) as plain:
        paths = plain.get("/openapi.json").json()["paths"]
    return {
        f"{method.upper()} {path}" for path, operations in paths.items() for method in operations
    }


def request_for(world: World, operation: str, declared: dict[str, Any]) -> dict[str, Any]:
    """The operation's own request: what its recipe says, and the document's sample for the
    rest, sent by a caller whose role holds its permission unless the recipe names another."""
    method, path = operation.split(" ", 1)
    doc = world.doc
    made = RECIPES[operation](world) if operation in RECIPES else {}
    filled = {"namespace": TRIAGE[0], "name": TRIAGE[1], **made.get("path", {})}
    url = re.sub(r"\{([^}]+)\}", lambda found: str(filled.get(found[1], "contract")), path)
    query = {
        p["name"]: sample(p.get("schema", {}), doc)
        for p in declared.get("parameters", [])
        if p["in"] == "query" and p.get("required")
    }
    call: dict[str, Any] = {"params": {**query, **made.get("query", {})}}
    call["headers"] = made["headers"] if "headers" in made else world.headers_for(method, path)
    body = declared.get("requestBody", {}).get("content", {})
    schema: dict[str, Any] = {}
    if "content" in made:
        call["content"] = made["content"]
    elif body:
        media, described = next(iter(body.items()))
        schema = described.get("schema", {})
        value = made["json"] if "json" in made else sample(schema, doc)
        if media == "application/json":
            call["json"] = value
        elif media == "application/x-www-form-urlencoded":
            call["data"] = value
        else:
            call.update(content=b"", headers={**call["headers"], "content-type": media})
    elif "json" in made:  # a body the handler reads itself: the document declares none
        call["json"] = made["json"]
    return {"url": url, "call": call, "schema": schema}


def marked_calls(
    world: World, operation: str, declared: dict[str, Any], sent: dict[str, Any]
) -> Iterator[dict[str, Any]]:
    """The request again, once for each place a caller's value can go, the marker there."""
    call = sent["call"]
    listed, inside = SOURCE.get(operation, ("", ""))
    for parameter in declared.get("parameters", []):
        if parameter["in"] == "query":
            for marker in markers_for(parameter.get("schema", {}), world.doc):
                yield {**call, "params": {**call["params"], parameter["name"]: marker}}
    yield {**call, "params": {**call["params"], MARKER: MARKER}}
    if SEARCHES.match(operation):  # asked to be strict about a parameter it does not know
        strict = {**call["headers"], **STRICT}
        yield {**call, "headers": strict, "params": {**call["params"], MARKER: MARKER}}
    for key in ("json", "data"):
        if key in call:
            for changed in marked(call[key], sent["schema"], world.doc):
                source = changed.get(listed) if isinstance(changed, dict) else None
                if not any(
                    part.get(inside) in MARKERS for part in source or () if isinstance(part, dict)
                ):
                    yield {**call, key: changed}


def asked_again(
    world: World, operation: str, declared: dict[str, Any], sent: dict[str, Any]
) -> Iterator[tuple[str, dict[str, Any]]]:
    """The operation's marked requests, each made as its recipe makes the operation's own: what
    a request used up (a review resolved, a key revoked, a version deleted) is there again for
    the next, which so reaches as far as the first did."""
    for place in range(len(list(marked_calls(world, operation, declared, sent)))):
        again = request_for(world, operation, declared) if operation in RECIPES else sent
        calls = list(marked_calls(world, operation, declared, again))
        if place < len(calls):
            yield again["url"], calls[place]


@pytest.mark.parametrize("case", CORPUS, ids=lambda path: path.stem)
def test_a_request_that_once_broke_the_contract(case: Path, tmp_path: Path) -> None:
    """The corpus (`tests/fixtures/contract/`): each file is the smallest request, or the few in
    a row, that once got an answer the contract forbids, kept with the fix. `never` are the
    values of the request no answer may repeat; `keep` names a field of the answer a later
    path uses; `{"$nested": n}` stands for a list nested `n` deep."""
    told = json.loads(case.read_text(encoding="utf-8"))
    app = create_app(db_path=tmp_path / "audit.db", agents_paths=[TRIAGE_DIR, writing(tmp_path)])
    kept: dict[str, str] = {}
    with TestClient(app) as client:
        for step in told["requests"]:
            url = step["path"].format(**kept)
            sent = {"params": step.get("query"), "json": built(step.get("json"))}
            answer = client.request(step["method"], url, **sent)
            label = f"{step['method']} {url} -> {answer.status_code}"
            assert answer.status_code < 500, f"{label}: {answer.text[:300]}"
            if "status" in step:
                assert answer.status_code == step["status"], f"{label}: {answer.text[:300]}"
            for value in step.get("never", ()):
                assert value not in answer.text, label
            if "keep" in step:
                kept[step["keep"]] = str(answer.json()[step["keep"]])


def built(value: Any) -> Any:
    """A corpus body, with each `{"$nested": n}` in it made the list it stands for."""
    if isinstance(value, dict):
        if set(value) == {"$nested"}:
            deep: list[Any] = []
            for _ in range(value["$nested"]):
                deep = [deep]
            return deep
        return {key: built(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [built(inner) for inner in value]
    return value
