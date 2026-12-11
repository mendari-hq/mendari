# SPDX-License-Identifier: Apache-2.0
"""No JSON from outside is taken nested more than 64 deep, and what a store kept deeper still
reads (core/nesting.py).

One decide request whose input nested 400 deep was answered 200 (a `BLOCK`, its record keeping
the input), and from then on every read that rendered the record answered 500: the serializer
of the API's answers stops at 255 levels, the parser that read the request at some 10,000. So:

- one rule at the door, for every route: a request body nested past the bound is a `422` in
  words before its route has it (`server/guard.py` `BodyCap`, which counts its depth as it is
  read), whatever the route, its agent or its shape;
- the same rule where no door is (the library, the command line, MCP, a dataset's file):
  `Decision.decide` refuses such an input for every agent before anything is decided or kept;
- and a record a database already holds reads, shown down to the bound.
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

from mendari import Decision, load_agent
from mendari.cli import main
from mendari.core import accounts, nesting
from mendari.core import decision as decision_module
from mendari.core.audit import AuditStore
from mendari.core.nesting import MAX_DEPTH, NOT_SHOWN
from mendari.errors import InputRefused, MendariError
from mendari.evals.harness import load_dataset
from mendari.mcp import McpServer, serve
from mendari.server import guard
from mendari.server.app import create_app
from mendari.server.errors import fhir_route
from tests.conftest import (
    CHART_DIR,
    FIXTURE_AGENTS,
    TRIAGE_DIR,
    encrypt_mode,
    encrypted_store,
    member,
    message,
    run_async,
    signed_in,
)
from tests.test_registry_mount import APP, IDP

TRIAGE = "/api/agents/mendari-test/triage"
BODY_REFUSED = "a request body nests more than 64 deep (objects and lists inside each other)"
INPUT_REFUSED = (
    "the input nests more than 64 deep (objects and lists inside each other): it is not "
    "decided, and nothing of it is kept"
)


def nested(depth: int, kind: str = "list", inside: Any = "x") -> Any:
    """`depth` objects or lists inside each other, around `inside`."""
    value = inside
    for _ in range(depth):
        value = [value] if kind == "list" else {"a": value}
    return value


def deep_message(depth: int, kind: str = "list") -> dict[str, Any]:
    """A triage message whose whole input nests `depth` deep: the message, and `more` in it."""
    return {"message": {"body": "Please refill my lisinopril", "more": nested(depth - 2, kind)}}


def posted(client: TestClient, path: str, value: Any, **headers: str) -> Any:
    body = json.dumps(value).encode()
    return client.post(path, content=body, headers={"content-type": "application/json", **headers})


# -- one rule at the door, for every route ---------------------------------------------------------

MODES = ["open", "claims", "memberships", "registry"]
# The operations that answer a request before they read its body, in a mode where the caller
# of this test cannot be who they ask for, each with why. Every other operation that takes a
# JSON body, in every mode, answers a body nested past the bound with the bound's own refusal:
# a route added tomorrow that reads a body and lets a deep one through fails here.
NO_LAUNCH = ("POST", "/api/smart/decide")  # 401: no EHR launched this browser (open mode reads)
NO_TOKEN = [  # 403: a publisher's token for the namespace, which no person's session is
    ("POST", "/registry/v1/agents/{namespace}/{name}/{version}/yank"),
    ("POST", "/registry/v1/namespaces/{namespace}/keys"),
]
BEFORE_READING = {
    "open": [],
    "claims": [NO_LAUNCH],
    "memberships": [NO_LAUNCH],
    "registry": [NO_LAUNCH, *NO_TOKEN],
}
# At least this many operations took a JSON body and answered the bound, on 2026-12-05: the
# test is of every one the API describes, and not of a handful.
ANSWERED_BY_THE_BOUND = {"open": 19, "claims": 18, "memberships": 25, "registry": 49}
JSON_MEDIA = re.compile(r"^application/(?:[\w.-]+\+)?json$")


def app_in(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FastAPI, dict[str, str]]:
    """The server in one of its modes, and the headers of someone who may do the most in it: an
    administrator (in memberships mode, a member of the operator's organization, which reviews
    the registry too, holding every role a membership can)."""
    headers: dict[str, str] = {}
    if mode != "open":
        monkeypatch.setenv("MENDARI_ACCOUNTS", "memberships" if mode == "registry" else mode)
        monkeypatch.setenv("MENDARI_OIDC_ISSUER", IDP)
        monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "deep-input")
        monkeypatch.setenv("MENDARI_PUBLIC_URL", APP)
        encrypt_mode(monkeypatch)
    if mode in ("memberships", "registry"):
        monkeypatch.setenv("MENDARI_OPERATOR_ORG", "north")
    if mode == "registry":
        monkeypatch.setenv("MENDARI_REGISTRY", "on")
        monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
        monkeypatch.setenv("MENDARI_REGISTRY_REVIEW_ORG", "north")
    if mode != "open":
        with encrypted_store(tmp_path / "deep.db") as store:
            headers = (
                signed_in(store, role="admin")
                if mode == "claims"
                else member(store, org="north", roles=list(accounts.MEMBERSHIP_ROLES))
            )
    app = create_app(db_path=tmp_path / "deep.db", agents_paths=[TRIAGE_DIR, CHART_DIR])
    return app, headers


def json_operations(app: FastAPI) -> Iterator[tuple[str, str, str]]:
    """(method, path, media type) of every operation the API describes that takes a JSON body."""
    for path, operations in sorted(app.openapi()["paths"].items()):
        for method, operation in sorted(operations.items()):
            for media in operation.get("requestBody", {}).get("content", {}):
                if JSON_MEDIA.match(media):
                    yield method.upper(), path, media
                    break


def filled(path: str) -> str:
    """A path with something in each place a name goes: the triage fixture's where an agent's
    does, and a word elsewhere (the body is refused before the route asks what it names)."""
    known = {"namespace": "mendari-test", "name": "triage"}
    return re.sub(r"\{([^}]+)\}", lambda found: known.get(found[1], "deep"), path)


@pytest.mark.parametrize("mode", MODES)
def test_every_route_that_takes_a_json_body_refuses_one_nested_past_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    app, headers = app_in(mode, tmp_path, monkeypatch)
    deep = json.dumps({"message": {"body": "hello", "more": nested(MAX_DEPTH)}}).encode()
    refused, before_reading = [], []
    with TestClient(app, base_url=APP, headers=headers, raise_server_exceptions=False) as client:
        decided = posted(client, f"{TRIAGE}/decide", message("Please refill my lisinopril"))
        kept_before = client.get("/api/audit").json()
        assert decided.status_code == 200 and len(kept_before) == 1
        for method, path, media in json_operations(app):
            answer = client.request(
                method, filled(path), content=deep, headers={"content-type": media}
            )
            label = f"{mode}: {method} {path} -> {answer.status_code} {answer.text[:120]}"
            assert 400 <= answer.status_code < 500, label
            if BODY_REFUSED in answer.text:
                assert answer.status_code == 422, label
                said = answer.json()
                if fhir_route(filled(path)):
                    assert said["resourceType"] == "OperationOutcome", label
                    assert said["issue"][0]["diagnostics"] == BODY_REFUSED, label
                elif path.startswith("/api/"):
                    assert said["detail"] == BODY_REFUSED and said["request_id"], label
                refused.append((method, path))
            else:
                assert answer.status_code in (401, 403, 404, 405, 409), label
                before_reading.append((method, path))
        # Nothing of any of them was kept, and every read answers as before.
        assert client.get("/api/audit").json() == kept_before
        for read in ("/api/audit", "/api/review", "/api/audit/verify", "/fhir/Task", "/api/usage"):
            assert client.get(read).status_code == 200, read
    assert sorted(before_reading) == sorted(BEFORE_READING[mode])
    assert len(refused) >= ANSWERED_BY_THE_BOUND[mode]


# The routes the finding and its family name, each a way JSON someone else wrote is kept and
# shown again: a decision's input (as JSON, as FHIR, by a CDS hook, by an EHR's launch), an
# action's arguments, a review, a rating, an outcome, a hold, an evaluation's settings.
KEEPERS = [
    ("POST", "/api/agents/{namespace}/{name}/decide"),
    ("POST", "/api/agents/{namespace}/{name}/fhir/decide"),
    ("POST", "/fhir/$decide"),
    ("POST", "/cds-services/{service_id}"),
    ("POST", "/cds-services/{service_id}/feedback"),
    ("POST", "/api/smart/decide"),
    ("POST", "/api/agents/{namespace}/{name}/actions"),
    ("POST", "/api/agents/{namespace}/{name}/evals"),
    ("POST", "/api/review/{decision_id}"),
    ("POST", "/api/audit/{decision_id}/feedback"),
    ("POST", "/api/audit/{decision_id}/outcome"),
    ("POST", "/api/holds"),
    ("POST", "/api/governance"),
]


def test_the_routes_that_keep_what_they_are_sent_are_all_behind_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In open mode nothing answers before a body is read but a route that is not mounted: every
    route that keeps JSON from outside is among those the bound answered."""
    app, _ = app_in("open", tmp_path, monkeypatch)
    listed = {(method, path) for method, path, _ in json_operations(app)}
    assert set(KEEPERS) <= listed
    deep = json.dumps(nested(MAX_DEPTH + 1, "object")).encode()
    with TestClient(app, raise_server_exceptions=False) as client:
        for method, path in KEEPERS:
            for media in ("application/json", "application/fhir+json", "text/plain", None):
                sent = {} if media is None else {"content-type": media}
                answer = client.request(method, filled(path), content=deep, headers=sent)
                label = f"{method} {path} as {media}: {answer.status_code} {answer.text[:100]}"
                assert answer.status_code in (415, 422), label  # 415: FHIR takes FHIR JSON only
                assert answer.status_code == 415 or BODY_REFUSED in answer.text, label
        assert client.get("/api/audit").json() == []


@pytest.mark.parametrize("kind", ["list", "object"])
def test_a_body_at_the_bound_is_read_and_one_level_more_is_not(tmp_path: Path, kind: str) -> None:
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    with TestClient(app) as client:
        at = posted(client, f"{TRIAGE}/decide", deep_message(MAX_DEPTH, kind))
        assert at.status_code == 200 and at.json()["outcome"] == "BLOCK"
        past = posted(client, f"{TRIAGE}/decide", deep_message(MAX_DEPTH + 1, kind))
        assert past.status_code == 422 and past.json()["detail"] == BODY_REFUSED
        # However it is sent: in pieces, with no length given, in another encoding of JSON.
        body = json.dumps(deep_message(MAX_DEPTH + 1, kind))
        typed = {"content-type": "application/json"}
        pieces = iter([body[:40].encode(), body[40:].encode()])
        assert client.post(f"{TRIAGE}/decide", content=pieces, headers=typed).status_code == 422
        wide = client.post(f"{TRIAGE}/decide", content=body.encode("utf-16"), headers=typed)
        assert wide.status_code == 422 and wide.json()["detail"] == BODY_REFUSED
        kept = client.get("/api/audit").json()
        assert [item["id"] for item in kept] == [at.json()["id"]]
        # The decision at the bound reads, with its input as it was sent.
        shown = client.get(f"/api/audit/{at.json()['id']}").json()
        assert shown["record"]["input"] == deep_message(MAX_DEPTH, kind)


def part(body: bytes, more: bool) -> dict[str, Any]:
    """One message of a request's body, as a server hands it to the app."""
    return {"type": "http.request", "body": body, "more_body": more}


def through_asgi(
    app: Any, path: str, messages: list[dict[str, Any]]
) -> tuple[int | None, bytes, int]:
    """POST straight through ASGI, the request as these messages one after the other, and then
    the client gone: the answer's status and body (no status: the app answered nothing), and
    how many messages the app read. The test client hands every body over as one message; a
    server hands it over as it comes."""
    left = list(messages)
    read = 0

    async def receive() -> dict[str, Any]:
        nonlocal read
        await anyio.sleep(0)  # as a server's does, it waits: an app that gave up waiting gets none
        read += 1
        return left.pop(0) if left else {"type": "http.disconnect"}

    sent: list[dict[str, Any]] = []

    async def send(event: dict[str, Any]) -> None:
        sent.append(event)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "server": ("mendari.test", 443),
        "client": ("127.0.0.1", 50000),
    }
    run_async(app(scope, receive, send))
    status = next((e["status"] for e in sent if e["type"] == "http.response.start"), None)
    body = b"".join(e.get("body", b"") for e in sent if e["type"] == "http.response.body")
    return status, body, read


def test_a_body_that_comes_in_parts_is_refused_at_the_part_that_takes_it_past_the_bound(
    tmp_path: Path,
) -> None:
    """A server hands a body to the app in as many messages as it came in, and the depth is
    counted as they pass: a body is refused at the part whose brackets pass the bound, the
    parts after it never read, however it is cut; one within the bound is decided as one sent
    at once is."""
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    deep = json.dumps(deep_message(MAX_DEPTH + 1)).encode()
    cut = deep.index(b"[[[") + MAX_DEPTH // 2  # each part alone opens fewer than the bound
    parts = [part(deep[:20], True), part(deep[20:cut], True), part(deep[cut:], False)]
    status, answer, read = through_asgi(app, f"{TRIAGE}/decide", parts)
    assert (status, read) == (422, 3) and json.loads(answer)["detail"] == BODY_REFUSED
    end = deep.index(b'"x"')  # every level is open here: what follows only closes them
    parts = [part(deep[:20], True), part(deep[20:end], True), part(deep[end:], False)]
    status, answer, read = through_asgi(app, f"{TRIAGE}/decide", parts)
    assert (status, read) == (422, 2) and json.loads(answer)["detail"] == BODY_REFUSED
    fine = json.dumps(message("Please refill my lisinopril")).encode()
    parts = [part(fine[:10], True), part(b"", True), part(fine[10:], False)]
    status, answer, read = through_asgi(app, f"{TRIAGE}/decide", parts)
    assert (status, read) == (200, 3) and json.loads(answer)["outcome"] != "BLOCK"
    with TestClient(app) as client:
        kept = client.get("/api/audit").json()
        assert [item["id"] for item in kept] == [json.loads(answer)["id"]]


def test_a_body_in_parts_is_read_no_further_than_the_part_that_passes_the_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size is counted as the parts come, as before the bound on depth: the part after the
    one that passes it is never read."""
    monkeypatch.setenv("MENDARI_MAX_BODY_BYTES", str(64 * 1024))
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    parts = [part(b" " * 40_000, True), part(b" " * 40_000, True), part(b"{}", False)]
    status, answer, read = through_asgi(app, f"{TRIAGE}/decide", parts)
    assert (status, read) == (413, 2)
    assert json.loads(answer)["detail"] == "a request body is 65536 bytes at most"


def test_a_client_that_leaves_before_its_body_ends_is_its_routes_to_meet(tmp_path: Path) -> None:
    """Half a body and then nobody: nothing is decided or kept of it, the route is told the
    client left, as it was before the bound, and the server goes on."""
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    fine = json.dumps(message("Please refill my lisinopril")).encode()
    status, answer, read = through_asgi(app, f"{TRIAGE}/decide", [part(fine[:-5], True)])
    assert read == 2  # the part, and that the client is gone
    assert status is None or 400 <= status < 500, (status, answer)
    with TestClient(app) as client:
        assert client.get("/api/audit").json() == []
        assert posted(client, f"{TRIAGE}/decide", message("Please refill it")).status_code == 200


def test_an_app_is_handed_each_part_as_it_came_and_made_to_read_no_more() -> None:
    """The cap reads nothing itself and keeps nothing: an app that reads its body with a limit
    of its own (a form of a few kilobytes) and stops there has made nothing more be read."""
    heard: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        heard.extend([await receive(), await receive()])

    parts = [part(b'{"a": ', True), part(b"1, ", True), part(b'"b": 2}', False)]
    assert through_asgi(guard.BodyCap(app, limit=1024, within_s=60), "/x", parts) == (None, b"", 2)
    assert heard == parts[:2]


@pytest.mark.parametrize(
    ("limit", "refused"),
    [(4096, (422, BODY_REFUSED)), (64, (413, "a request body is 64 bytes at most"))],
    ids=["depth", "size"],
)
def test_asking_whether_the_client_left_takes_no_bound_off_the_body(
    limit: int, refused: tuple[int, str]
) -> None:
    """Starlette asks whether the client left by asking for the next message and giving up at
    once (`Request.is_disconnected`). An app that asks before it reads its body reads the body
    under both bounds all the same: a read given up reads nothing, and counts nothing."""
    heard: dict[str, Any] = {}

    async def app(scope: Any, receive: Any, send: Any) -> None:
        request = Request(scope, receive)
        heard["gone"] = await request.is_disconnected()
        try:
            heard["body"] = await request.body()
        except StarletteHTTPException as said:
            heard["refused"] = (said.status_code, said.detail)

    deep = json.dumps(nested(MAX_DEPTH + 1)).encode()
    capped = guard.BodyCap(app, limit=limit, within_s=60)
    through_asgi(capped, "/x", [part(deep[:30], True), part(deep[30:], False)])
    assert heard == {"gone": False, "refused": refused}
    heard.clear()
    through_asgi(
        guard.BodyCap(app, limit=4096, within_s=60),
        "/x",
        [part(b'{"a": ', True), part(b"1}", False)],
    )
    assert heard == {"gone": False, "body": b'{"a": 1}'}


def test_a_fhir_route_refuses_it_as_an_operation_outcome(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    bundle = {"resourceType": "Bundle", "type": "collection", "entry": nested(MAX_DEPTH)}
    with TestClient(app) as client:
        for path in (f"{TRIAGE}/fhir/decide", "/fhir/$decide"):
            refused = posted(client, path, bundle, **{"content-type": "application/fhir+json"})
            assert refused.status_code == 422
            assert refused.headers["content-type"].startswith("application/fhir+json")
            assert refused.json()["issue"] == [
                {"severity": "error", "code": "processing", "diagnostics": BODY_REFUSED}
            ]


def test_what_is_not_json_is_left_to_its_route(tmp_path: Path) -> None:
    """The bound is JSON's: a body that is no JSON is answered by whatever reads it, as before."""
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    typed = {"content-type": "application/json"}
    with TestClient(app) as client:
        garbled = client.post(f"{TRIAGE}/decide", content=b"[" * 100 + b"\xff", headers=typed)
        assert garbled.status_code == 400
        unclosed = client.post(f"{TRIAGE}/decide", content=b'{"a": "' + b"[" * 100, headers=typed)
        assert unclosed.status_code == 422 and BODY_REFUSED not in unclosed.text
        in_a_text = message("[" * 500 + "{" * 500)
        assert posted(client, f"{TRIAGE}/decide", in_a_text).json()["outcome"] != "BLOCK"
        form = client.post("/fhir/Task/_search", content=b"status=" + b"[" * 100)
        assert form.status_code != 422 or BODY_REFUSED not in form.text


# -- where no door is: the library, the command line, MCP, a dataset -----------------------------


@pytest.fixture
def triage() -> Decision:
    return Decision(load_agent(TRIAGE_DIR))


def test_decide_refuses_an_input_past_the_bound_for_every_agent(
    triage: Decision, tmp_path: Path
) -> None:
    with AuditStore(tmp_path / "a.db") as store:
        deciding = Decision(load_agent(TRIAGE_DIR), store=store)
        for kind in ("list", "object"):
            with pytest.raises(InputRefused) as refused:
                deciding.decide(deep_message(MAX_DEPTH + 1, kind))
            assert str(refused.value) == INPUT_REFUSED
            assert isinstance(refused.value, MendariError)
            at = deciding.decide(deep_message(MAX_DEPTH, kind))
            assert at.outcome.value == "BLOCK"
        assert len(store.query()) == 2 and store.verify()["events"] == 2  # the two at the bound
    assert triage.validate(deep_message(MAX_DEPTH + 1)) == [
        "(root): nests more than 64 deep (objects and lists inside each other)"
    ]


def test_an_agent_on_the_bounded_engine_keeps_its_own_lower_bound(tmp_path: Path) -> None:
    """32 values deep, a refusal its decision records, as before; past 64 it is not decided."""
    from tests.support.engine import pulled
    from tests.test_bounded_re2 import bounded_agent

    with AuditStore(tmp_path / "a.db") as store:
        deciding = Decision(pulled(bounded_agent(tmp_path / "agent")), store=store)
        assert deciding.agent.bounded
        blocked = deciding.decide({"message": "hello", "more": nested(40)})
        assert blocked.outcome.value == "BLOCK"
        assert blocked.reasons == (
            "input rejected: (root): nested more than 32 deep, the most an agent from a "
            "registry reads",
        )
        with pytest.raises(InputRefused):
            deciding.decide({"message": "hello", "more": nested(MAX_DEPTH)})
        assert len(store.query()) == 1


def test_a_fhir_decision_refuses_resources_past_the_bound(tmp_path: Path) -> None:
    deciding = Decision(load_agent(CHART_DIR))
    bundle = {"resourceType": "Bundle", "type": "collection", "entry": nested(MAX_DEPTH)}
    with pytest.raises(InputRefused):
        deciding.decide_fhir(bundle)
    with pytest.raises(InputRefused):
        deciding.decide_fhir({"resourceType": "Bundle"}, focus=nested(MAX_DEPTH + 1, "object"))


def test_the_store_keeps_no_input_past_the_bound(triage: Decision, tmp_path: Path) -> None:
    """Whoever calls it: the last place before a record is written."""
    result = triage.decide(message("Please refill my lisinopril"))
    with AuditStore(tmp_path / "a.db") as store:
        with pytest.raises(InputRefused):
            store.record(result, deep_message(MAX_DEPTH + 1))
        assert store.query() == [] and store.verify()["events"] == 0


def test_the_command_line_says_it_in_words(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_AGENTS_PATH", str(FIXTURE_AGENTS))
    deep = tmp_path / "deep.json"
    deep.write_text(json.dumps(deep_message(MAX_DEPTH + 1)))
    db = tmp_path / "a.db"
    run = ["decide", "mendari-test/triage", "--input", str(deep), "--db", str(db)]
    assert main(run) == 1
    assert capsys.readouterr().err == f"error: {INPUT_REFUSED}\n"
    with AuditStore(db) as store:
        assert store.query() == []


def test_the_mcp_tool_refuses_it_and_answers_the_next_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_AGENTS_PATH", str(FIXTURE_AGENTS))
    with AuditStore(tmp_path / "a.db") as store:

        def call(ident: int, payload: dict[str, Any]) -> str:
            arguments = {"agent": "mendari-test/triage", "input": payload}
            params = {"name": "decide", "arguments": arguments}
            return json.dumps(
                {"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": params}
            )

        lines = [call(1, deep_message(MAX_DEPTH + 1)), call(2, message("Please refill it"))]
        out = io.StringIO()
        serve(McpServer(store), lines, out)
        first, second = (json.loads(line)["result"] for line in out.getvalue().splitlines())
        assert first["isError"] is True
        assert first["structuredContent"] == {"error": INPUT_REFUSED}
        assert second["isError"] is False and len(store.query()) == 1


def test_a_dataset_with_a_case_past_the_bound_is_refused_by_its_line(tmp_path: Path) -> None:
    """An evaluation decides every case of its dataset: one past the bound is the file's
    problem, named by its line when the file is read, never met part-way through a run."""
    cases = [
        {"id": "c1", "input": message("hello"), "labels": {}},
        {"id": "c2", "input": deep_message(MAX_DEPTH + 1), "labels": {}},
    ]
    path = tmp_path / "cases.jsonl"
    path.write_text("\n".join(json.dumps(case) for case in cases) + "\n")
    with pytest.raises(MendariError) as refused:
        load_dataset(path)
    assert str(refused.value) == (
        f"{path}:2: its input nests more than 64 deep (objects and lists inside each other)"
    )
    path.write_text(json.dumps({"id": "c1", "input": deep_message(MAX_DEPTH)}) + "\n")
    assert len(load_dataset(path).records) == 1


# -- a record a database already holds ----------------------------------------------------------


class NeverTooDeep:
    """A count of a body's depth that says nothing: the door as it was before the bound."""

    def fed(self, part: bytes, last: bool = False) -> bool:
        return False


def kept_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """The door and the decision as they were before the bound: what a database from then holds
    is written by the code that wrote it."""
    monkeypatch.setattr(guard, "TextDepth", lambda: NeverTooDeep())
    monkeypatch.setattr(decision_module, "too_deep", lambda value: False)
    from mendari.core.audit import _decisions

    monkeypatch.setattr(_decisions, "too_deep", lambda value: False)


READS = [
    "/api/audit",
    "/api/audit/{id}",
    "/api/audit/{id}/fhir",
    "/api/audit/export",
    "/api/audit/verify",
    "/api/review",
    "/api/review/summary",
    "/api/feedback",
    "/api/workflow-runs/{id}",
    "/fhir/Task",
    "/fhir/Task/{id}",
    "/fhir/AuditEvent",
    "/fhir/Provenance",
]


@pytest.mark.parametrize("depth", [65, 250, 400, 900])
def test_a_record_kept_past_the_bound_reads_and_is_shown_down_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, depth: int
) -> None:
    """The finding: the record of a decision whose input nested 400 deep made `GET /api/audit`
    and `GET /api/audit/{id}` answer 500 from then on."""
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    with TestClient(app, raise_server_exceptions=False) as client:
        with monkeypatch.context() as before:
            kept_as_before(before)
            made = posted(client, f"{TRIAGE}/decide", deep_message(depth))
            assert made.status_code == 200 and made.json()["outcome"] == "BLOCK"
        decision = made.json()["id"]
        for read in READS:
            answer = client.get(read.replace("{id}", decision))
            assert answer.status_code in (200, 404), f"{read}: {answer.status_code}"
            assert answer.status_code == 200 or read == "/api/audit/export", read
        shown = client.get(f"/api/audit/{decision}").json()
        assert shown["record"]["input"] == nesting.shown(deep_message(depth))
        assert NOT_SHOWN in json.dumps(shown["record"]["input"])
        listed = client.get("/api/audit").json()
        assert [item["id"] for item in listed] == [decision]
        assert listed[0]["record"]["input"] == shown["record"]["input"]
        # The chain still holds the record as it was kept: its hash is of that.
        assert client.get("/api/audit/verify").json()["ok"] is True
        # And the trail goes on: the next decision is made, kept and read.
        after = posted(client, f"{TRIAGE}/decide", message("Please refill my lisinopril"))
        assert after.status_code == 200 and len(client.get("/api/audit").json()) == 2


def test_a_sealed_input_kept_past_the_bound_is_shown_down_to_it_to_who_may_read_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sign-in on, the input kept sealed: `GET /api/audit/{id}` answered 500 for the people who
    may read inputs (an administrator, a reviewer)."""
    app, admin = app_in("claims", tmp_path, monkeypatch)
    with encrypted_store(tmp_path / "deep.db") as store:
        people = {role: signed_in(store, role=role) for role in ("reviewer", "viewer")}
    people["admin"] = admin
    with TestClient(app, base_url=APP, raise_server_exceptions=False) as client:
        with monkeypatch.context() as before:
            kept_as_before(before)
            made = posted(client, f"{TRIAGE}/decide", deep_message(400), **admin)
            assert made.status_code == 200
        decision = made.json()["id"]
        for role, headers in people.items():
            assert client.get("/api/audit", headers=headers).status_code == 200, role
            one = client.get(f"/api/audit/{decision}", headers=headers)
            assert one.status_code == 200, role
            may_read = role != "viewer"
            assert (one.json()["record"]["input"] is not None) is may_read
            if may_read:
                assert one.json()["record"]["input"] == nesting.shown(deep_message(400))


def test_a_sealed_input_this_parser_cannot_read_is_not_shown_and_the_read_still_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database another Python wrote: its parser read ten times deeper than this one does."""
    from mendari.core.phi import PhiPolicy

    app, admin = app_in("claims", tmp_path, monkeypatch)
    with TestClient(app, base_url=APP, raise_server_exceptions=False) as client:
        made = posted(client, f"{TRIAGE}/decide", message("Please refill my lisinopril"), **admin)
        decision = made.json()["id"]

        def past_this_parser(self: PhiPolicy, decision_id: str, token: str) -> Any:
            raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")

        monkeypatch.setattr(PhiPolicy, "decrypt", past_this_parser)
        one = client.get(f"/api/audit/{decision}", headers=admin)
        assert one.status_code == 200 and one.json()["record"]["input"] == NOT_SHOWN


def test_the_chain_checks_a_record_this_parser_cannot_read_by_its_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chain's check reads every record whole: its hash is of all that was kept. One nested
    deeper than this interpreter's parser reads is checked by the text itself, which is the
    form its hash was taken of: the trail still verifies, and a changed row still fails."""
    from mendari.core.audit import _verify

    class LowerLimit:
        """`json`, with a parser that reads 300 levels and no more."""

        def __getattr__(self, name: str) -> Any:
            return getattr(json, name)

        def loads(self, text: str, **options: Any) -> Any:
            if text.count("[") > 300:
                raise RecursionError("maximum recursion depth exceeded")
            return json.loads(text, **options)

    with AuditStore(tmp_path / "a.db") as store:
        deciding = Decision(load_agent(TRIAGE_DIR), store=store)
        with monkeypatch.context() as before:
            kept_as_before(before)
            deep = deciding.decide(deep_message(400))
        deciding.decide(message("Please refill my lisinopril"))
        monkeypatch.setattr(_verify, "json", LowerLimit())
        assert store.verify() == {**store.verify(), "ok": True, "events": 2}
        with store._db.session(exclusive=True) as db:
            (row,) = db.all("SELECT record FROM decisions WHERE id = ?", (deep.id,))
            changed = row["record"].replace("lisinopril", "metformin")
            assert changed != row["record"]
            db.all("UPDATE decisions SET record = ? WHERE id = ?", (changed, deep.id))
        assert store.verify()["ok"] is False


def test_an_agents_own_test_past_the_bound_is_named_before_any_is_run(tmp_path: Path) -> None:
    """`mendari validate` and `mendari test` check each behaviour test's input as a decision
    would: one past the bound decides nothing, whatever it expects, and is named by its case."""
    from mendari.evals.validation import input_problems
    from tests.test_registry_engine import copied, yaml_edit

    def deep_cases(cases: Any) -> None:
        for expected in ("BLOCK", "HUMAN_REVIEW"):
            cases.append(
                {
                    "name": f"a deep input, expecting {expected}",
                    "input": deep_message(MAX_DEPTH + 1),
                    "expect": {"outcome": expected},
                }
            )
        cases.append(
            {
                "name": "an input at the bound that the schema refuses",
                "input": deep_message(MAX_DEPTH),
                "expect": {"outcome": "BLOCK"},
            }
        )

    edit = yaml_edit("tests/cases.yaml", deep_cases)
    root = copied(tmp_path, TRIAGE_DIR.name, version="9.9.9", edit=edit)
    for origin in ("local", "hub"):
        found = [str(problem) for problem in input_problems(load_agent(root, origin=origin))]
        deep = [text for text in found if "nests more than 64 deep" in text]
        assert len(deep) == 2 and all(text.endswith(": no decision is made of it") for text in deep)
        assert "(a deep input, expecting BLOCK)" in deep[0]
        assert "(a deep input, expecting HUMAN_REVIEW)" in deep[1]
        assert not any("at the bound" in text for text in found)
