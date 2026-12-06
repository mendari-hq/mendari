# SPDX-License-Identifier: Apache-2.0
"""No route answers 5xx, whatever it is sent (survey family A, wave W12).

About 90 of the bugs in the history were a parser or a route that raised on input nobody
expected: YAML, JSON, FHIR, a token, a huge integer, NaN, a lone surrogate, deep nesting, a value
of the wrong type. `tests/test_fuzz_*` hold the parsers one by one, and the contract test
(`tests/test_openapi_contract.py`) asks every documented operation its own request and a
marked one. This is the property over all of them at once: for every operation of the API's own
OpenAPI document, in a deployment with nothing on (open mode) and in the fullest (sign-in,
memberships, the registry and the agent store), and for requests drawn by Hypothesis around
the operation's own (its path's identifiers real or made up; its query parameters and a few
more given any text; its body the document's sample with one place changed to any JSON value,
any JSON at all, or bytes that are not JSON, sent as JSON, a form, FHIR or plain text), the
answer is never a 5xx and always carries its request id.

Bounded: `EXAMPLES` requests for each operation in each deployment (about 1,100 in all, under a
minute on a quiet machine). The deeper run, `DEEP` for each, is marked `slow`
(`uv run pytest -m slow tests/test_property_routes.py`). A request leaves no process: the world
answers its EHR, services and webhook in place of the network (`tests/support/contract_world.py`).
"""

from __future__ import annotations

import copy
import json
import socket
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from tests.conftest import message
from tests.support.contract_world import TRIAGE, World
from tests.test_openapi_contract import resolved, sample

EXAMPLES = 6  # each operation, in each deployment, in every run
DEEP = 60  # each operation, in each deployment, in the slow run
NOTHING = "nothing-has-this-id"
# Identifiers a path may name: the world's own where it has them, made up, and malformed.
PATH_TEXT = st.one_of(
    st.just(NOTHING),
    st.just(str(uuid.UUID(int=0, version=4))),
    st.text(st.characters(codec="utf-8"), min_size=1, max_size=40),
    st.sampled_from(["..", ".", "%", "a" * 300, "‮", "😀", "%00", "\\", "$decide"]),
)
NUMBERS = st.one_of(
    st.integers(min_value=-(10**30), max_value=10**30),
    st.floats(allow_nan=False, allow_infinity=False),
    st.sampled_from([0, -1, 2**63, -(2**63) - 1, 1e308, 5e-324]),
)
ODD = ["", " ", "null", "NaN", "-Infinity", "1e999", "\x00", "\n", "%", "\u202e"]
TEXT = st.one_of(st.text(max_size=60), st.sampled_from([*ODD, "\ud800"]))
# A URL carries UTF-8, so no lone surrogate: what a client can send at all.
URL_TEXT = st.one_of(st.text(st.characters(codec="utf-8"), max_size=60), st.sampled_from(ODD))
JSON: st.SearchStrategy[Any] = st.recursive(
    st.one_of(st.none(), st.booleans(), NUMBERS, TEXT),
    lambda inner: st.one_of(st.lists(inner, max_size=4), st.dictionaries(TEXT, inner, max_size=4)),
    max_leaves=12,
)
# Bytes no JSON parser should take, and a few it may take and the engine must not.
RAW = st.one_of(
    st.binary(max_size=200),
    st.sampled_from(
        [
            b"",
            b"NaN",
            b"[1e999999]",
            b'{"a": Infinity}',
            b"[" * 5000 + b"]" * 5000,
            b'{"a":' * 2000 + b"1" + b"}" * 2000,
            b"9" * 5000,
            b'"\\ud800"',
            b"\xff\xfe{\x00}\x00",
            b'{"resourceType": "Bundle", "entry": [null]}',
            b"a=1&a=2&%zz=%",
        ]
    ),
)
MEDIA = st.sampled_from(
    [
        "application/json",
        "application/fhir+json",
        "application/x-www-form-urlencoded",
        "text/plain",
        "application/octet-stream",
    ]
)


def _places(value: Any, at: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Every place in a JSON value: the value itself, each key's and each item's."""
    found = [at]
    if isinstance(value, dict):
        for key, inner in value.items():
            found += _places(inner, (*at, key))
    elif isinstance(value, list):
        for position, inner in enumerate(value):
            found += _places(inner, (*at, position))
    return found


def _put(value: Any, at: tuple[Any, ...], new: Any) -> Any:
    if not at:
        return new
    changed = copy.copy(value)
    changed[at[0]] = _put(changed[at[0]], at[1:], new)
    return changed


@st.composite
def _request(
    draw: st.DrawFn, world: World, method: str, path: str, declared: dict[str, Any], ids: list[str]
) -> dict[str, Any]:
    """A request around the operation's own: what Hypothesis may change, it changes."""
    doc = world.doc
    real = {"namespace": TRIAGE[0], "name": TRIAGE[1]}

    def segment(found: str) -> str:
        known = real.get(found)
        choice = draw(st.one_of(st.sampled_from([known] if known else ids), PATH_TEXT))
        return quote(choice, safe="")

    url = ""
    rest = path
    while "{" in rest:
        before, _, after = rest.partition("{")
        name, _, rest = after.partition("}")
        url += before + segment(name)
    url += rest
    params: dict[str, str] = {}
    for parameter in declared.get("parameters", []):
        if parameter["in"] == "query" and draw(st.booleans()):
            given_value = sample(parameter.get("schema", {}), doc)
            params[parameter["name"]] = draw(
                st.one_of(st.just(str(given_value)), URL_TEXT, NUMBERS.map(str))
            )
    params.update(draw(st.dictionaries(URL_TEXT.filter(bool), URL_TEXT, max_size=2)))
    headers = dict(world.headers_for(method, path))
    call: dict[str, Any] = {"params": params, "headers": headers}
    body = declared.get("requestBody", {}).get("content", {})
    kind = draw(st.sampled_from(["changed", "any", "raw"] if body else ["none", "any", "raw"]))
    if kind == "none":
        return {"url": url, "call": call}
    media = draw(MEDIA)
    if kind == "raw":
        call["content"] = draw(RAW)
    else:
        if kind == "changed":
            described = next(iter(body.values()))
            schema = resolved(described.get("schema", {}), doc)
            base = sample(schema, doc)
            if method == "POST" and path.endswith("/decide") and not base.get("input"):
                base = {**base, "input": message("synthetic routine refill")}
            place = draw(st.sampled_from(_places(base)))
            value = _put(base, place, draw(JSON))
        else:
            value = draw(JSON)
        call["content"] = json.dumps(value).encode()
    call["headers"] = {**headers, "content-type": media}
    return {"url": url, "call": call}


def _ids(world: World) -> list[str]:
    """Identifiers the world holds, for paths that name one: a decision of each kind it makes
    in its first moments, and the agent's."""
    found = [NOTHING]
    decide = f"/api/agents/{TRIAGE[0]}/{TRIAGE[1]}/decide"
    answer = world.client.post(
        decide,
        json={"input": message("synthetic routine refill")},
        headers=world.headers_for("POST", decide),
    )
    if answer.status_code == 200:
        found.append(answer.json()["id"])
    return found


def _no_route_answers_5xx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, examples: int
) -> None:
    def offline(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("the property test attempted a network connection")

    monkeypatch.setattr(socket, "create_connection", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    world = World(mode, tmp_path, monkeypatch)
    failures: list[str] = []
    with world:
        ids = _ids(world)
        operations = [
            (method.upper(), path, declared)
            for path, methods in world.doc["paths"].items()
            for method, declared in methods.items()
        ]
        assert len(operations) > 80
        for method, path, declared in operations:
            failures += _asked(world, mode, (method, path, declared), ids, examples)
    assert not failures, "\n".join(sorted(set(failures))[:40])


def _asked(
    world: World,
    mode: str,
    operation: tuple[str, str, dict[str, Any]],
    ids: list[str],
    examples: int,
) -> list[str]:
    """One operation asked `examples` requests drawn around its own: what each answered
    wrongly."""
    method, path, declared = operation
    failures: list[str] = []

    @settings(
        max_examples=examples,
        deadline=None,
        database=None,
        derandomize=examples <= EXAMPLES,  # the run of every suite asks the same requests
        phases=(Phase.generate,),
        suppress_health_check=list(HealthCheck),
    )
    @given(_request(world, method, path, declared, ids))
    def holds(sent: dict[str, Any]) -> None:
        answer = world.client.request(method, sent["url"], **sent["call"])
        label = f"{mode} {method} {path} as {sent['url'][:120]} -> {answer.status_code}"
        if answer.status_code >= 500 or not answer.headers.get("x-request-id"):
            failures.append(f"{label}: {answer.text[:200]}")

    holds()
    return failures


@pytest.mark.parametrize("mode", ["open", "registry"])
def test_no_route_answers_5xx_whatever_it_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _no_route_answers_5xx(tmp_path, monkeypatch, mode, EXAMPLES)


@pytest.mark.slow
@pytest.mark.parametrize("mode", ["open", "registry"])
def test_no_route_answers_5xx_whatever_it_is_sent_deeply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _no_route_answers_5xx(tmp_path, monkeypatch, mode, DEEP)
