# SPDX-License-Identifier: Apache-2.0
"""Hostile input into the parsers of what a caller, a provider and a registry send (ADR-0031,
section 2): headers, queries, cookies and tokens before anything checked them; a model's and an
agent service's answers; archives and signed records; a registry's feed; MCP's messages; and
what the agent kit reads on the other side.

Each target is one parser, the input its boundary can receive, and the errors it documents
(`tests/support/parser_cases.py` `fuzz`). The inventory is `tests/support/fuzz_inventory.py`."""

from __future__ import annotations

import base64
import datetime
import io
import json
import tarfile
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import unquote

import httpx
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from hypothesis import strategies as st
from pydantic import ValidationError
from starlette.datastructures import Headers

from mendari import AuditStore, agent_kit, mcp
from mendari.client import _registry
from mendari.core import agent as agents
from mendari.core.idempotency import KeyRefused
from mendari.core.log import receipts as log_receipts
from mendari.errors import (
    AgentValidationError,
    ClientError,
    HubError,
    MendariError,
    ProviderError,
    ScopeError,
    SmartError,
    WorkflowRunRefused,
)
from mendari.hub import (
    acceptance,
    admin_history,
    archive,
    evaluations,
    site_reports,
    site_signing,
    yank,
)
from mendari.hub import checkpoint as hub_checkpoint
from mendari.providers import agent as agent_provider
from mendari.providers import agent_calibration, llm
from mendari.providers import http as provider_http
from mendari.server import (
    audit_routes,
    auth,
    backend_services,
    cds_clients,
    cds_replay,
    cors,
    fhir_replay,
    limits,
    log_routes,
    recalls,
    registry_retries,
    scopes,
    security_log,
    sessions,
    shared,
    smart_replay,
)
from mendari.server import origin as server_origin
from tests.conftest import TRIAGE_DIR
from tests.jwt_signers import Signer
from tests.support.parser_cases import (
    DATE_FORMS,
    JSON_BYTES_FORMS,
    JSON_FORMS,
    JWT_FORMS,
    LONE,
    URL_FORMS,
    anything,
    b64,
    encoded,
    fuzz,
    header_bytes,
    header_text,
    joined,
    json_bytes,
    json_values,
    jwt_like,
    keyed,
    plain_text,
    request_with,
    shaped,
    url_like,
    wild_text,
)

KEY = bytes(range(32))
SIGNER = Ed25519PrivateKey.from_private_bytes(KEY)
PUBLIC = SIGNER.public_key()

# -- a request, before anything checked it --------------------------------------------------------


@fuzz(st.uuids().map(str), examples=("00000000-0000-0000-0000-000000000000",))
def test_hook_instance_spelling_for_retry(instance: str) -> None:
    """Only the canonical, nonzero UUID form identifies the same retry across letter cases."""
    expected = None if instance == "00000000-0000-0000-0000-000000000000" else instance
    assert cds_replay._instance(instance) == cds_replay._instance(instance.upper()) == expected
    assert cds_replay._instance(instance.replace("-", "")) is None


@fuzz(json_bytes, examples=(*JSON_BYTES_FORMS, b"{}", b'{"agent_id":"example/name"}'))
def test_retry_request_objects(data: bytes) -> None:
    admin = registry_retries._request_object(data)
    try:
        clinical = fhir_replay._request_object(data)
    except KeyRefused:
        assert admin is None
    else:
        assert isinstance(clinical, dict) and isinstance(admin, dict)
        assert admin.keys() == clinical.keys()


@fuzz(
    wild_text | json_bytes.map(lambda b: b.decode("utf-8", "replace")),
    admin_history.Missing,
    examples=("{}", "[]", LONE, "[" * 4000),
)
def test_registry_administrative_history(raw: str) -> None:
    assert isinstance(admin_history._object(raw), dict)


@fuzz(wild_text, ValueError, examples=("example", "", ".", "..", "a/b", LONE, "a?b#c"))
def test_registry_client_paths(value: str) -> None:
    method, url = _registry.registry_path("decide_namespace", {"namespace": value})
    assert method == "POST" and "?" not in url and "#" not in url
    assert unquote(url.split("/")[-1]) == value


@fuzz(
    st.lists(header_bytes, max_size=3),
    SmartError,
    examples=([], [b"valid"], [b"valid", b"valid"], [b"other"]),
)
def test_smart_retry_pin(values: list[bytes]) -> None:
    request = request_with([(b"x-mendari-launch", v) for v in values])
    launch = SimpleNamespace(session={"launch_id": "valid"}, principal=None)
    checked = cast(auth.Auth, SimpleNamespace(launch=lambda *a, **kw: launch))
    smart_replay.SmartWork.admit(request, checked, KEY)
    assert not values or values == [b"valid"]


@fuzz(
    st.tuples(header_bytes, st.binary(max_size=80)),
    WorkflowRunRefused,
    examples=((b"yes,no", b"shadow=1&shadow=0"), (b"\xff", b"after=%ff&after="), (b",,", b"&&=")),
)
def test_shadow_and_links(case: tuple[bytes, bytes]) -> None:
    """`X-Mendari-Shadow`, `X-Mendari-After` and their query values, as a caller sends them."""
    request = request_with([(b"x-mendari-shadow", case[0]), (b"x-mendari-after", case[0])], case[1])
    assert isinstance(shared.links(request), list)
    assert shared.shadow_mode(request) in (True, False)


@fuzz(
    header_bytes,
    HTTPException,
    examples=(b"wait=5", b"respond-async, wait=2;x=1", b"wait=0x1", b"wait=" + b"9" * 400, b"\xff"),
)
def test_log_headers(value: bytes) -> None:
    """`Prefer: wait` and `Mendari-Answer-Salt` as a caller sends them (ADR-0039): a wait of 1
    to 5 seconds or none, and a salt of 32 bytes or `400`."""
    request = request_with([(b"prefer", value), (b"mendari-answer-salt", value)])
    assert log_routes.preferred_wait(request) in (None, 1, 2, 3, 4, 5)
    assert len(log_routes.answering_of(request, outputs=False).salt) == 32


@fuzz(
    wild_text,
    examples=("000.p/5", "x001/x234/067", "x000/005", "005.p/256", "000.p/0", "1", "x1/005"),
)
def test_tile_named(path: str) -> None:
    """A tile's `<N>[.p/<W>]` in a log route's path: its number and a width of 1 to 256, or none."""
    named = log_receipts.tile_named(path)
    assert named is None or (named[0] >= 0 and 1 <= named[1] <= 256)
    assert log_receipts.checked_hash(path) in (True, False)


@fuzz(url_like, examples=URL_FORMS)
def test_safe_next(target: str) -> None:
    assert auth.safe_next(target).startswith("/")


@fuzz(jwt_like | wild_text, examples=JWT_FORMS)
def test_jwt_credential(header: str) -> None:
    found = auth.jwt_credential(header)
    assert found is None or isinstance(found, str)


segments = jwt_like | st.integers(1, 100_000).map(
    lambda n: base64.urlsafe_b64encode(b"[" * n).decode()
)


@fuzz(segments, examples=JWT_FORMS)
def test_token_segment(segment: str) -> None:
    """A JWS segment read before its signature: a JSON object, or nothing."""
    for found in (backend_services._segment(segment), cds_clients._json_segment(segment)):
        assert found is None or isinstance(found, dict)


JWK = {**Signer("ES384", "k1", ec.generate_private_key(ec.SECP384R1())).jwk, "use": "sig"}
key_set_like = (
    anything
    | st.fixed_dictionaries({"keys": st.lists(shaped(JWK) | json_values, max_size=4)})
    | keyed("keys", "kty", "kid")
)


@fuzz(
    key_set_like,
    ClientError,
    examples=(*JSON_FORMS, {"keys": [JWK, JWK]}, {"keys": [{"d": "x", **JWK}]}),
)
def test_check_jwks(jwks: Any) -> None:
    """A client's key set, as the person who registers it sends it."""
    backend_services.check_jwks(jwks)


form_like = st.binary(max_size=200) | joined(
    *("a=b", "&", "=", "client_assertion=", "scope=", "%ff", "%", "+", "access_token=x", "a" * 300)
).map(str.encode)
content_types = (
    st.sampled_from(["application/x-www-form-urlencoded", "", "text/plain", "\xff"]) | plain_text
)


@fuzz(
    st.tuples(content_types, form_like),
    backend_services.OAuthError,
    examples=(("application/x-www-form-urlencoded", b"a=1&a=2"), ("", b""), ("\ud800", b"%ff=%ff")),
)
def test_read_form(case: tuple[str, bytes]) -> None:
    backend_services.read_form(*case)


scope_like = st.one_of(
    wild_text,
    joined(
        *("system/", "user/", "patient/", "*", "Task", "Patient", ".", "read", "rs", "cruds", "c"),
        *("?", "=", "&", " ", "\t", "\n", "openid", "launch", "decide", "review", "\x00", "é"),
        most=14,
    ),
)
SCOPE_FORMS: tuple[str, ...] = (
    "",
    " ",
    "system/*.rs",
    "system/*.",
    "system/.rs",
    "system/Task.rs?status=x",
    "*" * 500,
)
SCOPE_FORMS += ("system/Task.cruds system/Task.cruds", LONE, "decide\tdecide", "system/Task.rs\x00")


@fuzz(scope_like, ScopeError, examples=SCOPE_FORMS)
def test_scopes(scope: str) -> None:
    scopes.parse_lenient(scope)
    scopes.parse(scope)


@fuzz(url_like, examples=URL_FORMS)
def test_origin_of(value: str) -> None:
    found = server_origin.origin_of(value)
    assert found is None or isinstance(found, str)


@fuzz(url_like, MendariError, examples=URL_FORMS)
def test_public_url(value: str) -> None:
    server_origin.checked_public_url(value)


rate_like = st.one_of(
    wild_text,
    joined(
        "600",
        "0",
        "-1",
        "/",
        "min",
        "s",
        "h",
        "d",
        "10",
        ":",
        "100",
        " ",
        "٣",
        "9" * 400,
        "e9",
        ".",
        most=8,
    ),
)
RATE_FORMS: tuple[str, ...] = (
    "",
    "/",
    "600/min",
    "600/min:100",
    "600/min:",
    "0/min",
    "-1/s",
    "1/0min",
    "1/min:0",
)
RATE_FORMS += (
    "9" * 400 + "/s",
    "1/" + "9" * 400 + "h",
    "1e9/s",
    "٣/min",
    "600 / min",
    "600/min:100:1",
)


@fuzz(rate_like, MendariError, examples=RATE_FORMS)
def test_parse_rate(value: str) -> None:
    limits.parse_rate(value, "decide")


clients = (
    st.none()
    | st.tuples(wild_text, st.integers())
    | st.sampled_from([("::1", 1), ("999.1.1.1", 1)])
)


@fuzz(st.tuples(header_bytes, clients, st.booleans()))
def test_client_ip(case: tuple[bytes, Any, bool]) -> None:
    """`X-Forwarded-For` and the connection's address: an address as text, whatever came."""
    request = request_with([(b"x-forwarded-for", case[0])], client=case[1])
    assert isinstance(limits.client_ip(request), str)


@fuzz(st.tuples(header_bytes, st.booleans()), examples=((b"\xff" * 40, True), (b"a" * 500, False)))
def test_request_id(case: tuple[bytes, bool]) -> None:
    scope = {"type": "http", "headers": [(b"x-request-id", case[0]), (b"x-vercel-id", case[0])]}
    assert security_log.new_request_id(scope, on_vercel=case[1])


cursor_like = st.one_of(
    st.none(),
    wild_text,
    json_values.map(b64),
    keyed("subject", "hash").map(b64),
    st.integers(1, 800).map(lambda n: base64.urlsafe_b64encode(b"[" * n).decode()),
)


@fuzz(cursor_like, HTTPException, examples=(None, "", b64({"subject": LONE, "hash": "1" * 64})))
def test_administrative_cursor(value: str | None) -> None:
    audit_routes.administrative_cursor(value)


cookie_like = joined(
    *(
        "mendari_session=",
        "__Host-mendari_session=",
        "a",
        ";",
        " ",
        "=",
        '"',
        ",",
        "\\",
        "é",
        "\x00",
    ),
    *("mendari_session", "a=b; ", "%ff", "x" * 300),
)


@fuzz(
    st.tuples(
        cookie_like | plain_text,
        st.sampled_from(["mendari.test", "localhost", "", "[::1]:80", "\xff"]),
    ),
    examples=(("mendari_session=a; mendari_session=b", "localhost"), ('a="', "mendari.test")),
)
def test_session_cookie(case: tuple[str, str]) -> None:
    """A `Cookie` header and a `Host`, as a browser, or anything else, sends them."""
    headers = [
        (b"cookie", case[0].encode("latin-1", "replace")),
        (b"host", case[1].encode("latin-1")),
    ]
    found = sessions.read(request_with(headers), "mendari_session")
    assert found is None or isinstance(found, str)


@fuzz(
    st.lists(url_like | st.sampled_from(["null", "https://ehr.example.test"]), max_size=3),
    examples=([],),
)
def test_cors_origin(origins: list[str]) -> None:
    """A request's `Origin` lines against the origins CDS clients registered."""
    lines = [(b"origin", value.encode("utf-8", "replace")) for value in origins]
    registered = cors.Cors(lambda *_: None, origins={"https://ehr.example.test"})  # type: ignore[arg-type]
    found = registered.registered(Headers(raw=lines))
    assert found in (None, "https://ehr.example.test")


# -- a provider's answer --------------------------------------------------------------------------

QUESTIONS = dict(agents.load_agent(TRIAGE_DIR).manifest.questions)
REPLY = {
    "answers": {
        key: {"value": next(iter(question.criteria)), "confidence": 0.9}
        for key, question in QUESTIONS.items()
    },
    "service_version": "1",
    "actions": [{"name": "send_reply", "arguments": {"message": "A synthetic reply."}}],
}
reply_like = (
    anything
    | shaped(REPLY)
    | keyed("destination", "urgency", "abusive", "label", "confidence", "answers", "usage", "model")
    | keyed("version", "outputs", "actions", "choices", "message", "content", "name", "arguments")
)


@fuzz(reply_like, ProviderError, examples=JSON_FORMS)
def test_agent_response(raw: Any) -> None:
    """An agent service's answer: its answers, its written outputs and the actions it proposes."""
    agent_provider.validate_response(raw, QUESTIONS, actions=True)


llm_like = (
    reply_like
    | json_values.map(lambda v: {"choices": [{"message": {"content": json.dumps(v)}}], "usage": v})
    | st.fixed_dictionaries({"choices": json_values})
)


@fuzz(
    llm_like, ProviderError, examples=(*JSON_FORMS, {"choices": [{"message": {"content": LONE}}]})
)
def test_llm_response(raw: Any) -> None:
    llm.parse_response(raw, QUESTIONS)


@fuzz(url_like, ProviderError, examples=URL_FORMS)
def test_require_https(endpoint: str) -> None:
    provider_http.require_https(endpoint, "the service")


@fuzz(
    st.tuples(header_text, header_text),
    examples=tuple((form, form) for form in DATE_FORMS if form.isascii()),
)
def test_retry_after(case: tuple[str, str]) -> None:
    """A provider's `Retry-After` and `retry-after-ms`: seconds to wait, or none named."""
    lines = [(b"retry-after", case[0].encode("latin-1", "replace"))]
    lines.append((b"retry-after-ms", case[1].encode("latin-1", "replace")))
    found = provider_http._retry_after(httpx.Headers(lines))
    assert found is None or found >= 0


CALIBRATION = {
    "format": agent_calibration.FORMAT,
    "service": {"id": "a-service", "version": "1"},
    "temperatures": {"destination": 1.5},
    "fitted_on": {"dataset": "calibration", "date": "2030-01-01", "cases": 100},
}


calibration_bytes = json_bytes | (shaped(CALIBRATION) | keyed(*CALIBRATION)).map(encoded)
CALIBRATION_FORMS = tuple(
    encoded({**CALIBRATION, "temperatures": {"q": form}}) for form in JSON_FORMS[:13]
)


@fuzz(calibration_bytes, AgentValidationError, examples=(*JSON_BYTES_FORMS, *CALIBRATION_FORMS))
def test_calibration_file(data: bytes) -> None:
    """A calibration file of an agent's folder, which a registry or a store may have brought:
    read as every file of an agent is (refused there, or a JSON value), then why it is not a
    calibration, or nothing."""
    found = agents.parse_json(data, "calibration.json", "the agent")
    assert isinstance(agent_calibration.shape_problems("calibration.json", found), list)


# -- a registry: archives, signed records, its feed ------------------------------------------------


def tar_of(members: list[tuple[str, bytes, int]]) -> bytes:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as bundle:
        for name, payload, kind in members:
            item = tarfile.TarInfo(name or "x")
            item.size = len(payload) if kind == 0 else 0
            item.type = [tarfile.REGTYPE, tarfile.SYMTYPE, tarfile.DIRTYPE, tarfile.LNKTYPE][kind]
            item.linkname = "../../etc/passwd" if kind in (1, 3) else ""
            bundle.addfile(item, io.BytesIO(payload) if kind == 0 else None)
    return data.getvalue()


names = st.sampled_from(
    ["manifest.json", "signature.json", "agent/agent.yaml", "../x", "/abs", "a/../../b"]
)
names |= st.sampled_from(["agent/", ".", "", "é", "a" * 200]) | st.text(max_size=20)
members = st.lists(st.tuples(names, json_bytes, st.integers(0, 3)), max_size=5)
archives = (
    st.binary(max_size=300)
    | members.map(tar_of)
    | members.map(tar_of).flatmap(lambda b: st.integers(0, max(len(b) - 1, 0)).map(lambda i: b[:i]))
)
ARCHIVE_FORMS: tuple[bytes, ...] = (
    b"",
    b"\x1f\x8b",
    tar_of([("manifest.json", b"{}", 0), ("signature.json", b"[]", 0)]),
)
ARCHIVE_FORMS += (tar_of([("../x", b"x", 0)]), tar_of([("agent/agent.yaml", b"", 1)]), tar_of([]))


@fuzz(archives, HubError, examples=ARCHIVE_FORMS)
def test_archive(data: bytes) -> None:
    """An agent's archive as a registry, or an upload, brings it: verified whole, or refused."""
    archive.verify(data, {})


pems = st.binary(max_size=200) | wild_text.map(
    lambda t: ("-----BEGIN PUBLIC KEY-----\n" + t + "\n-----END PUBLIC KEY-----").encode(
        "utf-8", "replace"
    )
)


@fuzz(pems, HubError, examples=(b"", b"-----BEGIN PUBLIC KEY-----\n-----END PUBLIC KEY-----\n"))
def test_public_key(pem: bytes) -> None:
    archive.load_public_key(pem)


RECORD_NAMES: tuple[str, ...] = (
    "format",
    "site",
    "nonce",
    "at",
    "signature",
    "key_id",
    "agent",
    "digest",
    "version",
)
RECORD_NAMES += (
    "archive_sha256",
    "reason",
    "signer",
    "created_at",
    "result",
    "configuration",
    "ticket",
)
RECORD_NAMES += ("report", "dataset", "commitment", "namespace", "name", "date", "head")
record_like = anything | keyed(*RECORD_NAMES)
YANK = yank.sign(
    agent="mendari-test/triage",
    version="1.0.0",
    digest="sha256:" + "a" * 64,
    archive_sha256="b" * 64,
    reason="a synthetic recall",
    severity="high",
    signer="publisher",
    key=SIGNER,
    key_id="k1",
    at="2030-01-01T00:00:00Z",
)
STATEMENT = hub_checkpoint.sign("a" * 64, datetime.date(2030, 1, 1), SIGNER)


@fuzz(record_like | shaped(YANK), examples=JSON_FORMS)
def test_signed_records(record: Any) -> None:
    """A signed record of each kind, as a registry serves it: why it is not one, or nothing."""
    for found in (
        site_signing.shape_problem(record, "mendari.site-submission/1"),
        acceptance.shape_problem(record),
        acceptance.problem(record, PUBLIC, "k1"),
        yank.shape_problem(record),
        yank.problem(record, PUBLIC, "k1"),
        hub_checkpoint.problem(record, PUBLIC),
    ):
        assert found is None or isinstance(found, str)
    if isinstance(record, dict):
        assert site_signing.signature_holds(record, PUBLIC) in (True, False)


@fuzz(record_like | shaped(STATEMENT), examples=JSON_FORMS)
def test_registry_checkpoint(statement: Any) -> None:
    found = hub_checkpoint.problem(statement, PUBLIC)
    assert found is None or isinstance(found, str)


@fuzz(record_like, ValidationError, examples=JSON_FORMS)
def test_site_submission(record: Any) -> None:
    site_reports.Submission.model_validate(record)


evaluation_like = record_like | json_values.map(
    lambda v: {"format": evaluations.FORMAT, **(v if isinstance(v, dict) else {})}
)


@fuzz(evaluation_like, HubError, examples=(*JSON_FORMS, {"format": evaluations.FORMAT}))
def test_evaluation_record(record: Any) -> None:
    evaluations.parse(record)


LISTED = {"agent": "mendari-test/triage", "version": "1.0.0", "yank": YANK, "deleted": None}
feed_like = anything | st.lists(
    shaped(LISTED) | keyed("agent", "version", "yank", "deleted"), max_size=4
)


@fuzz(feed_like, ValueError, examples=(*JSON_FORMS, [LISTED], [LISTED, None]))
def test_recall_feed(listed: Any) -> None:
    """A registry's feed of recalled versions: read whole, or refused whole."""
    assert isinstance(recalls._recalls(listed), dict)


# -- MCP ------------------------------------------------------------------------------------------

SERVER = mcp.McpServer(AuditStore(":memory:"), recalls=recalls.RecallWatch((), background=False))
rpc = keyed("jsonrpc", "id", "method", "params", "name", "arguments")
methods = st.sampled_from(
    ["initialize", "tools/list", "tools/call", "ping", "notifications/initialized", "nope"]
)
calls = st.tuples(methods, json_values, json_values).map(
    lambda t: {
        "jsonrpc": "2.0",
        "id": t[1] if isinstance(t[1], (str, int)) else 1,
        "method": t[0],
        "params": t[2],
    }
)
TOOLS = ("list_agents", "decide", "authorize_action", "review_queue", "verify_audit", "nope")
tools = st.sampled_from(TOOLS)
tool_calls = st.tuples(
    tools, keyed("agent", "input", "decision", "action", "arguments", "after")
).map(
    lambda t: {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": t[0], "arguments": t[1]},
    }
)


def called(tool: str, arguments: Any) -> str:
    call = {"name": tool, "arguments": arguments}
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})


MCP_FORMS: tuple[str, ...] = ("NaN", "[" * 5000, "{}", "[]", "1", '"x"', "\x00", "")
MCP_FORMS += ('{"jsonrpc": "2.0", "id": 1}', '{"jsonrpc": "2.0", "id": {}, "method": "ping"}')
# Each tool with arguments that are no object, an object of keys it does not take (one that is
# not ASCII among them), and each of its own keys under a value of the wrong kind.
NOT_ARGUMENTS: tuple[Any, ...] = ([], "x", {"\u00e9": 1}, {"": []})
NOT_A_VALUE: tuple[Any, ...] = (None, [], {}, 5, "x" * 300)
MCP_FORMS += tuple(called(tool, form) for tool in TOOLS for form in NOT_ARGUMENTS)
MCP_FORMS += tuple(
    called(tool, {key: form})
    for tool in TOOLS
    for key in ("agent", "input", "decision", "action", "arguments", "after", "shadow", "limit")
    for form in NOT_A_VALUE
)


# A message as a line of the stdio transport, half a character in it included (`"\\ud800"`:
# an argument's key that holds one once ended the session).
lines = (rpc | calls | tool_calls).map(json.dumps)
lines |= plain_text.filter(lambda s: "\n" not in s) | st.sampled_from(MCP_FORMS)
INTERNAL_ERROR = -32603  # what the transport answers when the server raised: a fault of its own


@fuzz(st.lists(lines, max_size=4), examples=tuple([form] for form in MCP_FORMS))
def test_mcp_session(sent: list[str]) -> None:
    """A session over standard input and output, as its transport encodes it: every line is
    answered or passed over, the answers are JSON, none of them says the server itself failed,
    and the session goes on to its end."""
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8", newline="\n")
    mcp.serve(SERVER, io.StringIO("".join(line + "\n" for line in sent)), out)
    out.flush()
    for line in raw.getvalue().decode("utf-8").split("\n")[:-1]:  # a line ends at "\n" only
        answer = json.loads(line)
        assert answer["jsonrpc"] == "2.0"
        assert answer.get("error", {}).get("code") != INTERNAL_ERROR, line


# -- the agent kit: what an agent's service reads --------------------------------------------------

CASE = {
    "agent_id": "mendari-test/triage",
    "questions": [{"key": "destination", "choices": ["nurse", "front_desk"]}],
    "input": {"message": {"body": "hello"}},
    "instructions": "Route the message.",
}
case_like = (
    anything
    | shaped(CASE)
    | keyed("input", "questions", "actions", "outputs", "instructions", "agent_id")
    | st.fixed_dictionaries({"input": anything}).map(lambda found: {**CASE, **found})
    | st.fixed_dictionaries({"questions": json_values}).map(lambda found: {**CASE, **found})
    | st.fixed_dictionaries({"actions": json_values, "outputs": json_values}).map(
        lambda f: {**CASE, **f}
    )
)


@fuzz(
    case_like,
    agent_kit.AgentError,
    examples=(*JSON_FORMS, CASE, *({**CASE, "input": {"more": form}} for form in JSON_FORMS)),
)
def test_agent_kit_case(body: Any) -> None:
    """A request body as the kit's service receives it, from Mendari or from anyone else."""
    agent_kit.Case.parse(body)
