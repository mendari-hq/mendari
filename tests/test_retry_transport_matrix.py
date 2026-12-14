# SPDX-License-Identifier: Apache-2.0
"""SDK transport observations only. No app, database, credential check or effect."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic import BaseModel

from mendari import log_format, retrying
from mendari.client import OPERATIONS, Answer, CallFailed, Client
from mendari.core import workflow_runs
from mendari.core.log import export as log_export
from mendari.errors import HubError
from mendari.hub.client import RegistryClient
from mendari.server import api_docs, fhir_contract, registry_contract
from mendari.server.auth import PEOPLE_ONLY, permission_for
from mendari.server.feedback_routes import OutcomeRecorded
from mendari.server.idempotency import READS_THAT_CHAIN, ROUTES
from mendari.server.shared import DecisionAnswer
from mendari.server.written_routes import LabelRecorded
from tests.support.retry_transport_matrix import (
    CALLS,
    CDS,
    DATA,
    DECISION,
    FHIR,
    JUDGMENT,
    LAUNCH,
    LINKS,
    ORG,
    PAUSE,
    PEM,
    PUBLISH,
    REGISTRY,
    SALT,
    SESSION,
    STORE,
    SUBJECT,
    URL,
    Call,
)

KEY = "caller-kept-key"
WITH_BODY = [case for case in CALLS if case.status != 204]


@pytest.fixture(autouse=True)
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    def no_network(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        pytest.fail("a matrix call escaped MockTransport")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    waits: list[float] = []
    monkeypatch.setattr(retrying, "_pause", waits.append)
    return waits


def test_the_public_calls_cover_exactly_the_keyed_routes() -> None:
    keyed = {
        path: rule.status
        for path, rule in ROUTES.items()
        if rule.policy in ("keyed", "in_write", "derived")
    }
    assert len({case.name for case in CALLS}) == len(CALLS) == len(OPERATIONS) == 68
    assert {case.route: case.name for case in CALLS} == OPERATIONS
    assert all(getattr(Client, case.name) is case.method for case in CALLS)
    assert {case.route: case.status for case in CALLS} == keyed
    assert {OPERATIONS[k] for k in keyed if ROUTES[k].policy == "derived"} == {"cds_invoke"}
    assert {OPERATIONS[k] for k in keyed if ROUTES[k].policy == "keyed"} == {
        "decide", "decide_fhir", "fhir_decide", "smart_decide", "evaluate", "request_access",
        "build_improvement", "copy_agent", "add_dataset", "create_job", "advance_job",
        "pull_agent", "complete_upload", "upload_archive", "edit_version", "test_version",
    }  # fmt: skip
    assert all((case.first is None) == (case.status == 204) for case in CALLS)
    assert len(WITH_BODY) == 59


def test_scripted_replies_fit_the_existing_response_models() -> None:
    """Check the examples themselves without building an app or using a deployment."""
    models: dict[str, type[BaseModel]] = {
        "decide": DecisionAnswer,
        "grade": LabelRecorded,
        "outcome": OutcomeRecorded,
    }
    for case in WITH_BODY:
        first = case.response(False).json()
        replay = case.response(True).json()
        if case.name in {"decide_fhir", "smart_decide"}:
            fhir_contract.FhirDecision.model_validate(first)
            fhir_contract.FhirDecisionReplay.model_validate(replay)
        elif case.name == "fhir_decide":
            fhir_contract.FhirParameters.model_validate(case.body)
            fhir_contract.FhirCollection.model_validate(first)
            fhir_contract.FhirCollection.model_validate(replay)
        elif case.name in models:
            models[case.name].model_validate(first)
            models[case.name].model_validate(replay)
        else:
            # These contract builders supply the JSON schema for an otherwise free-form
            # success. Reuse them instead of copying the schema into this test.
            rule = ROUTES[case.route]
            if not (
                rule.store_write
                or rule.registry
                or case.name in CDS | {"set_connection", "evaluate"}
            ):
                continue
            method, path = case.route
            media: dict[str, Any] = {"schema": {}}
            success = {"content": {"application/json": media}}
            op = {"description": "", "responses": {str(case.status): success}}
            schema = {"paths": {path: {method.lower(): op}}}
            api_docs.document(schema, agents={}, default_agent=None, permission_for=permission_for)
            registry_contract.describe(schema)
            assert media["schema"], case.name
            validator = Draft202012Validator(media["schema"])
            validator.validate(first)
            validator.validate(replay)


def test_representative_inputs_and_withheld_fields() -> None:
    """Catch invalid examples and accidentally weakened replays, independently of Call.response."""
    assert workflow_runs.named(LINKS) == LINKS
    calls = {case.name: case for case in CALLS}
    part = calls["upload_part"]
    assert part.first and part.first["received"] == len(DATA)
    assert {
        case.name: field
        for case in CALLS
        for field, reason in case.unavailable.items()
        if reason == "shown_once"
    } == {
        "create_api_key": "key",
        "rotate_api_key": "key",
        "create_invitation": "link",
        "mint_publisher_token": "token",
    }
    assert "selected" not in calls["accept_invitation"].response(True).json()
    assert "endpoint" not in calls["set_connection"].response(True).json()["connection"]
    assert "token_endpoint" not in calls["register_client"].response(True).json()
    counts = calls["test_version"].response(True).json()
    assert "cases" not in counts and "cases" not in counts["proposed"]


@dataclass(frozen=True)
class Sent:
    """Freeze at dispatch. In particular Retrying refreshes CDS on the *same* request."""

    method: str
    url: httpx.URL
    headers: httpx.Headers
    body: bytes


Step = httpx.Response | Callable[[httpx.Request], httpx.Response]


class Wire:
    """A finite script. A stray send fails immediately, even with a frozen retry clock."""

    def __init__(self, *steps: Step):
        self.steps = list(steps)
        self.sent: list[Sent] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(
            Sent(request.method, request.url, httpx.Headers(request.headers), request.content)
        )
        assert self.steps, "unexpected extra attempt"
        step = self.steps.pop(0)
        return step(request) if callable(step) else step

    def check(self, case: Call, key: str | None) -> None:
        assert not self.steps, "the SDK stopped before receiving the scripted answer"
        assert key
        first = self.sent[0]
        assert first.method == case.route[0]
        assert str(first.url) == URL + case.path + case.query
        if case.name in CDS:
            # Only this single-use proof can change.
            for index, sent in enumerate(self.sent, start=1):
                expected = httpx.Headers(first.headers)
                expected["authorization"] = f"Bearer synthetic-assertion-{index}"
                assert sent == replace(first, headers=expected)
        else:
            assert self.sent == [first] * len(self.sent)
        headers = first.headers
        assert headers.get_list("idempotency-key") == [key]
        assert "idempotent-replayed" not in headers
        assert headers["accept"] == (FHIR if case.name == "fhir_decide" else "application/json")
        if case.body is None:
            assert first.body == b"" and "content-type" not in headers
        elif isinstance(case.body, bytes):
            assert first.body == case.body and headers["content-type"] == "application/octet-stream"
        else:
            media = FHIR if case.name in {"decide_fhir", "fhir_decide"} else "application/json"
            assert headers["content-type"] == media
            assert json.loads(first.body) == case.body
        permission = permission_for(first.method, first.url.path)
        if case.name in CDS:
            assert permission == "decide" and "cookie" not in headers
        elif case.name == "smart_decide":
            assert permission == "launch_decide"
            assert headers["cookie"] == LAUNCH and "authorization" not in headers
            assert headers["x-mendari-launch"] == case.arguments["launch_id"]
        elif case.name in {
            "decide",
            "decide_fhir",
            "fhir_decide",
            "ask_action",
            "start",
            "receipt",
        }:
            assert permission == "decide"
            assert headers["authorization"] == "Bearer synthetic-service"
            assert "cookie" not in headers
        else:
            assert headers["cookie"] == SESSION and "authorization" not in headers
        if "cookie" in headers:
            assert headers["x-mendari-request"] == "1"
        if permission in PEOPLE_ONLY:
            assert headers["cookie"] == SESSION
        if headers.get("cookie") == SESSION and permission != "person":
            assert headers["x-mendari-org"] == (
                "reviewers" if permission == "registry_review" else ORG
            )
        else:
            assert "x-mendari-org" not in headers
        wants_receipt = case.name in {"decide_fhir", "smart_decide"}
        assert headers.get("mendari-answer-salt") == (SALT if wants_receipt else None)
        assert headers.get("prefer") == ("wait=2" if wants_receipt else None)
        consent = case.name == "advance_job" and case.body == {"pay_again": True}
        assert headers.get("x-mendari-job-pause") == (PAUSE if consent else None)


def interrupt(at: str, original: httpx.Response) -> Callable[[httpx.Request], httpx.Response]:
    """Lose a reply before any answer, after receiving all of it, or inside its stream."""

    def step(request: httpx.Request) -> httpx.Response:
        if at == "before":
            raise httpx.ConnectError("before dispatch", request=request)
        data = original.read()
        original.close()
        if at == "after":
            raise httpx.ReadTimeout("complete answer lost", request=request)
        assert at in {"middle", "eof"} and len(data) >= 2

        def partial() -> Iterator[bytes]:
            yield data[: len(data) // 2]
            if at == "middle":
                raise httpx.ReadError("cut during response", request=request)

        headers = httpx.Headers(original.headers)
        if at == "eof":
            # A stream can end without a transport error, before the closing JSON token.
            del headers["content-length"]
        return httpx.Response(original.status_code, headers=headers, content=partial())

    return step


def check_answer(case: Call, answer: Answer, expected: httpx.Response, *, replayed: bool) -> None:
    assert answer.status == case.status and answer.replayed is replayed
    assert answer.content == expected.content
    assert answer.unavailable == (case.unavailable if replayed else {})
    assert answer.claims is None
    if answer.status == 204:
        assert answer.content == b"" and answer.body is None
        return
    assert answer.body == expected.json()
    if case.operation in log_format.ROUTES:
        assert answer.log_route == case.operation
        assert ("answer" in answer.body["receipt"]) is not replayed
    if case.name in CDS or case.name == "fhir_decide":
        assert "replay" not in answer.body and "receipt" not in answer.body
    elif replayed:
        assert answer.body["replay"]["complete"] is (not case.unavailable)
        for field, why in case.unavailable.items():
            if why == "shown_once":
                assert field not in answer.body and case.first is not None
                assert case.first[field].encode() not in answer.content


@pytest.mark.parametrize("case", CALLS, ids=lambda case: case.name)
@pytest.mark.parametrize("at", ["before", "after"])
def test_lost_reply(case: Call, at: str, pauses: list[float]) -> None:
    replayed = at == "after"
    expected = case.response(replayed)
    wire = Wire(interrupt(at, case.response(False)), expected)
    with case.client(httpx.MockTransport(wire)) as client:
        answer = case.invoke(client, KEY if replayed else None)
    if replayed:
        assert answer.key == KEY
    else:
        assert answer.key and UUID(answer.key).version == 4
    wire.check(case, answer.key)
    assert len(pauses) == 1
    check_answer(case, answer, expected, replayed=replayed)


@pytest.mark.parametrize("case", CALLS, ids=lambda case: case.name)
def test_wrong_success_body_kind_is_recovered_with_the_original_key(
    case: Call, pauses: list[float]
) -> None:
    wrong = httpx.Response(200, json={}) if case.status == 204 else httpx.Response(204)
    expected = case.response(True)
    wire = Wire(wrong, expected)
    with case.client(httpx.MockTransport(wire)) as client:
        answer = case.invoke(client, KEY)
    wire.check(case, KEY)
    assert len(pauses) == 1
    check_answer(case, answer, expected, replayed=True)


@pytest.mark.parametrize("case", WITH_BODY, ids=lambda case: case.name)
@pytest.mark.parametrize("at", ["middle", "eof"])
def test_automatic_retry_during_a_successful_body(case: Call, at: str, pauses: list[float]) -> None:
    expected = case.response(True)
    wire = Wire(interrupt(at, case.response(False)), expected)
    with case.client(httpx.MockTransport(wire)) as client:
        answer = case.invoke(client, KEY)
    wire.check(case, KEY)
    assert answer.key == KEY and len(pauses) == 1
    check_answer(case, answer, expected, replayed=True)


@pytest.mark.parametrize("case", WITH_BODY, ids=lambda case: case.name)
def test_the_replay_body_can_itself_be_cut(case: Call, pauses: list[float]) -> None:
    expected = case.response(True)
    wire = Wire(
        interrupt("middle", case.response(False)),
        interrupt("eof", case.response(True)),
        expected,
    )
    with case.client(httpx.MockTransport(wire)) as client:
        answer = case.invoke(client, None)
    assert answer.key and UUID(answer.key).version == 4 and len(pauses) == 2
    wire.check(case, answer.key)
    check_answer(case, answer, expected, replayed=True)


@pytest.mark.parametrize("case", WITH_BODY, ids=lambda case: case.name)
@pytest.mark.parametrize("at", ["middle", "eof"])
def test_expired_retry_budget_requires_an_explicit_resend_with_the_saved_key(
    case: Call, at: str, pauses: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exhaust the operation's retry budget during the first attempt. The
    # bounded response reader has its own clock and still sees the cut.
    now = [0.0]
    monkeypatch.setattr(retrying, "_now", lambda: now[0])
    original = case.response(False)
    expected = case.response(True)

    def overdue(request: httpx.Request) -> httpx.Response:
        now[0] += 3 * retrying.DEADLINE_S
        return interrupt(at, original)(request)

    wire = Wire(overdue, expected)
    with case.client(httpx.MockTransport(wire)) as client:
        error = httpx.ReadError if at == "middle" else httpx.RemoteProtocolError
        with pytest.raises(error):
            case.invoke(client, KEY)
        assert len(wire.sent) == 1 and not pauses
        answer = case.invoke(client, KEY, assertion_start=2)
    wire.check(case, KEY)
    assert answer.key == KEY and not pauses
    check_answer(case, answer, expected, replayed=True)


@pytest.mark.parametrize("case", CALLS, ids=lambda case: case.name)
def test_a_supplied_blank_key_cannot_turn_into_a_new_operation(case: Call) -> None:
    wire = Wire()
    with case.client(httpx.MockTransport(wire)) as client:
        for blank in ("", " "):
            with pytest.raises(ValueError, match="cannot be empty"):
                case.invoke(client, blank)
    assert not wire.sent


def refusal(case: Call, wire: Wire) -> Answer:
    with case.client(httpx.MockTransport(wire)) as client:
        if case.name == "start":  # The runner consumes start refusals directly.
            return case.invoke(client, KEY)
        with pytest.raises(CallFailed) as failed:
            case.invoke(client, KEY)
        return failed.value.answer


@pytest.mark.parametrize("case", CALLS, ids=lambda case: case.name)
def test_waits_then_stops_without_an_unkeyed_fallback(case: Call, pauses: list[float]) -> None:
    # A proxy can return a non-JSON refusal. Its bytes are still part of Answer.
    refused = httpx.Response(400, text="unsupported request")
    wire = Wire(
        httpx.Response(409, headers={"Retry-After": "2"}),
        httpx.Response(429, headers={"Retry-After": "3"}),
        httpx.Response(503, headers={"Retry-After": "1"}),
        refused,
    )
    answer = refusal(case, wire)
    wire.check(case, KEY)
    assert pauses == [2, 3, 1]
    assert answer.status == 400 and answer.key == KEY and not answer.replayed
    assert answer.content == refused.content and answer.body is None and not answer.unavailable


@pytest.mark.parametrize("case", CALLS, ids=lambda case: case.name)
def test_permission_denied_is_final(case: Call, pauses: list[float]) -> None:
    # An actual denial still needs evidence from the guard. Here the SDK must stop on it.
    if case.name in {"decide_fhir", "fhir_decide"}:
        body = {
            "resourceType": "OperationOutcome",
            "issue": [{"severity": "error", "code": "forbidden"}],
        }
        media = FHIR
    else:
        body = {"detail": "denied"}
        media = "application/json"
    wire = Wire(httpx.Response(403, json=body, headers={"Content-Type": media}))
    answer = refusal(case, wire)
    wire.check(case, KEY)
    assert answer.key == KEY and answer.status == 403 and answer.body == body
    assert not answer.replayed and not pauses


@pytest.mark.parametrize("case", STORE + REGISTRY, ids=lambda case: case.name)
def test_store_and_registry_admin_methods_require_a_pinned_session(case: Call) -> None:
    wire = Wire()
    with (
        Client(URL, token="synthetic-service", transport=httpx.MockTransport(wire)) as client,
        pytest.raises(ValueError, match="session"),
    ):
        case.invoke(client, KEY)
    assert not wire.sent


def test_released_ask_without_its_one_time_proof_needs_a_fresh_judgment(
    pauses: list[float],
) -> None:
    case = next(call for call in CALLS if call.name == "ask_action")
    replay = {
        **JUDGMENT,
        "disposition": "released",
        "reason": "automated",
        "repeated": True,
        "replay": {"complete": False, "unavailable": {"release": "not_replayed"}},
    }
    wire = Wire(
        httpx.Response(200, json=replay, headers={"Idempotent-Replayed": "true"}),
        interrupt("before", case.response(False)),
        case.response(False),
    )
    with case.client(httpx.MockTransport(wire)) as client:
        answer = case.invoke(client, KEY)
    first, fresh, retry = wire.sent
    assert first.headers["idempotency-key"] == KEY
    assert fresh == retry and fresh.body == first.body and fresh.url == first.url
    assert answer.key == fresh.headers["idempotency-key"] != KEY
    assert answer.body["disposition"] == "blocked" and not answer.replayed and len(pauses) == 1


@pytest.mark.parametrize("paid", [True, False])
def test_settled_step_wait_or_payment_is_for_another_call(paid: bool, pauses: list[float]) -> None:
    case = next(call for call in STORE if call.name == "advance_job")
    headers = {"Mendari-Job-Step": "settled", "Idempotent-Replayed": "true"}
    body: dict[str, Any] = {"detail": "stopped", "replay": {"complete": True, "unavailable": {}}}
    if paid:
        body.update(paid_again=True, pause="3" * 64)
    else:
        headers["Retry-After"] = "75"
        body["retry_after"] = 75
    status = 503 if paid else 429
    stopped = httpx.Response(status, json=body, headers=headers)
    wire = Wire(interrupt("middle", stopped), httpx.Response(status, json=body, headers=headers))
    answer = refusal(case, wire)
    wire.check(case, KEY)
    assert len(pauses) == 1 and answer.key == KEY and answer.status == status
    assert answer.job_step_settled and answer.replayed and answer.body == body
    assert answer.retry_after_s == (None if paid else 75)


def test_a_new_job_step_gets_a_new_key_and_no_implicit_consent(pauses: list[float]) -> None:
    paid = next(call for call in STORE if call.name == "advance_job")
    plain = replace(paid, arguments={}, body={})
    saved = plain.response(True)
    wire = Wire(interrupt("after", plain.response(False)), saved, plain.response(False))
    with plain.client(httpx.MockTransport(wire)) as client:
        recovered = plain.invoke(client, None)
        later = plain.invoke(client, None)
    first, retry, next_step = wire.sent
    assert first == retry and first.headers["idempotency-key"] == recovered.key
    assert next_step.headers["idempotency-key"] == later.key != recovered.key
    assert first.body == next_step.body == b"{}"
    assert all("x-mendari-job-pause" not in sent.headers for sent in wire.sent)
    check_answer(plain, recovered, saved, replayed=True)
    assert not later.replayed and len(pauses) == 1


# The remaining routes are outside Client.OPERATIONS. Check the method, template and
# guard classification independently. "public" in the engine does not waive another
# protocol's authentication, including cron, registry or SMART.
NATURAL = {
    ("POST", "/api/internal/backup"): "public",
    ("GET", "/api/internal/checkpoint"): "public",
    ("GET", "/api/internal/retention"): "public",
    ("GET", "/api/internal/monitor"): "public",
    ("GET", "/api/internal/log"): "public",
    ("POST", "/api/internal/log/export"): "public",
    ("GET", "/api/agents/{namespace}/{name}"): "read",
    ("GET", "/fhir/metadata"): "public",
}
AUDITED_READS = {
    ("GET", "/api/audit/{decision_id}"): "read",
    ("GET", "/api/review"): "read",
    ("GET", "/api/feedback"): "read",
    ("GET", "/api/agents/{namespace}/{name}/feedback/export"): "admin",
    ("GET", "/api/store/comparisons"): "author",
    ("GET", "/api/store/versions/{digest}/proposed-tests"): "author",
}
EXCLUDED = {
    **AUDITED_READS,
    ("POST", "/fhir/AuditEvent/_search"): "read",
    ("POST", "/fhir/CodeSystem/_search"): "read",
    ("POST", "/fhir/Provenance/_search"): "read",
    ("POST", "/fhir/Task/_search"): "read",
    ("POST", "/api/connections/{namespace}/{name}/check"): "keys",
    ("POST", "/api/system/audit/verify"): "operate",
    ("POST", "/api/system/alerts/test"): "operate",
    ("POST", "/api/system/ehr-check"): "operate",
    ("POST", "/api/auth/organization"): "person",
    ("POST", "/auth/logout"): "public",
    ("POST", "/api/smart/logout"): "public",
    ("POST", "/auth/token"): "public",
    ("GET", "/auth/login"): "public",
    ("GET", "/auth/callback"): "public",
    ("GET", "/smart/launch"): "public",
    ("GET", "/smart/callback"): "public",
}
HUB_VERSION = "/registry/v1/agents/{namespace}/{name}/{version}"
TICKET = "/registry/v1/tickets"
HUB = {
    ("PUT", HUB_VERSION): PUBLISH,
    ("POST", HUB_VERSION + "/evaluations"): {"id": "evaluation-1", "status": "live"},
    ("POST", HUB_VERSION + "/reports"): {"id": "report-1", "ticket": "ticket-1", "verified": True},
    ("POST", HUB_VERSION + "/yank"): {**PUBLISH, "yank": {"reason": "withdrawn"}},
    ("POST", "/registry/v1/namespaces/{namespace}/keys"): {"namespace": "acme", "key_id": "key-1"},
    ("POST", TICKET): {"ticket": {"id": "ticket-1"}, "submit_secret": "first-only-example"},
    ("POST", TICKET + "/{ticket_id}/withdraw"): {"id": "ticket-1", "status": "withdrawn"},
}


def test_every_other_route_has_an_explicit_policy_and_caller_boundary() -> None:
    natural = NATURAL | dict.fromkeys(HUB, "public")
    assert {route for route, rule in ROUTES.items() if rule.policy == "natural"} == natural.keys()
    assert {route for route, rule in ROUTES.items() if rule.policy == "excluded"} == EXCLUDED.keys()
    assert {("GET", path) for path in READS_THAT_CHAIN} == AUDITED_READS.keys()
    assert len(natural) == 15 and len(EXCLUDED) == 22
    assert ROUTES.keys() == OPERATIONS.keys() | natural.keys() | EXCLUDED.keys()
    for route, expected in (natural | EXCLUDED).items():
        assert route not in OPERATIONS and ROUTES[route].reason.strip(), route
        assert permission_for(*route) == expected, route


def test_the_api_guide_accounts_for_every_operation_outside_keyed_replay() -> None:
    guide = (Path(__file__).resolve().parents[1] / "docs/guides/api.md").read_text()
    section = guide.partition("### Operations without keyed replay\n")[2].split("\n##", 1)[0]
    documented: list[tuple[str, str, str]] = []
    for line in section.splitlines():
        if line.startswith(("| Natural |", "| Excluded |")):
            _, policy, routes, advice, _ = (cell.strip() for cell in line.split("|"))
            calls = re.findall(r"`([A-Z]+) (/[^\s`]+)`", routes)
            assert calls and advice, line
            documented.extend((method, path, policy.lower()) for method, path in calls)
    expected = [
        (method, path, rule.policy)
        for (method, path), rule in ROUTES.items()
        if rule.policy in ("natural", "excluded")
    ]
    assert sorted(documented) == sorted(expected)
    for sign_in in (True, False):
        reference = api_docs.description(sign_in=sign_in, default_agent=None)
        assert "Only keyed operations" in reference
        assert "takes no key yet" not in reference


def registry_call(client: RegistryClient, method: str, path: str) -> Any:
    """Exercise the real registry transport even for records requiring a separate signer.

    Ticket issue and key addition have public calls that need no signing setup. For the other
    five, start at the registry client's HTTP boundary with synthetic bytes. No signed record
    is made or validated here. A withdrawal has no public method on this client.
    """
    if path == "/v1/tickets":
        return client.request_ticket({"nonce": "synthetic"})
    if path.endswith("/keys"):
        return client.add_key("acme", PEM.encode())
    if method == "PUT":
        response = client._http.put(
            path, content=DATA, headers={"Content-Type": "application/octet-stream"}
        )
    else:
        record = {"nonce": "synthetic", "signature": "placeholder"}
        response = client._http.post(
            path, json={"record": record} if path.endswith(("/yank", "/withdraw")) else record
        )
    return client._json(response)


@pytest.mark.parametrize("mount", ["", "/registry"], ids=["standalone", "mounted"])
@pytest.mark.parametrize("at", ["before", "after", "middle"])
@pytest.mark.parametrize("route", HUB, ids=lambda route: " ".join(route))
def test_natural_registry_write_policy(
    route: tuple[str, str], at: str, mount: str, pauses: list[float]
) -> None:
    method, template = route
    path = template.removeprefix("/registry").format(**SUBJECT, ticket_id="ticket-1")
    ticket = template == TICKET
    status = 200 if path.endswith("/withdraw") else 201
    # A refusal after a lost answer leaves the outcome unknown. It is not proof of a
    # successful earlier write. The ticket's one-time output cannot be requested again.
    steps: list[Step] = [interrupt(at, httpx.Response(status, json=HUB[route]))]
    if not ticket and at == "before":
        steps.append(httpx.Response(status, json=HUB[route]))
    if not ticket and at == "after":
        steps.append(httpx.Response(409, json={"detail": "conflict"}))
    wire = Wire(*steps)
    token = "synthetic-publisher"
    if path.endswith("/reports"):
        token = "synthetic-submission"
    with RegistryClient(
        URL + mount,
        token=None if template.startswith(TICKET) else token,
        transport=httpx.MockTransport(wire),
    ) as hub:
        if at == "middle":
            with pytest.raises(httpx.ReadError, match="cut during response"):
                registry_call(hub, method, path)
        elif ticket:
            with pytest.raises(httpx.ConnectError if at == "before" else httpx.ReadTimeout):
                registry_call(hub, method, path)
        elif at == "after":
            with pytest.raises(HubError, match="may already be done"):
                registry_call(hub, method, path)
        else:
            result = registry_call(hub, method, path)
            assert result == ("key-1" if path.endswith("/keys") else HUB[route])
    first = wire.sent[0]
    assert first.method == method and str(first.url) == URL + mount + path
    assert wire.sent == [first] * len(steps) and len(pauses) == len(steps) - 1
    assert first.headers.get("authorization") == (
        None if template.startswith(TICKET) else "Bearer " + token
    )
    if ticket:
        assert "idempotency-key" not in first.headers
    else:
        assert UUID(first.headers["idempotency-key"]).version == 4


@pytest.mark.parametrize("route", NATURAL | EXCLUDED, ids=lambda route: " ".join(route))
def test_unkeyed_transport_does_not_resend_after_loss(
    route: tuple[str, str], pauses: list[float]
) -> None:
    """A transport control, not a browser, scheduled job, guard or route execution."""
    method, template = route
    path = template.format(**SUBJECT, decision_id=DECISION, digest=PUBLISH["digest"])

    def lost(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer", request=request)

    wire = Wire(lost)
    with (
        httpx.Client(transport=retrying.Retrying(httpx.MockTransport(wire))) as client,
        pytest.raises(httpx.ReadTimeout, match="no answer"),
    ):
        client.request(method, URL + path)
    (sent,) = wire.sent
    assert "idempotency-key" not in sent.headers and not pauses


@pytest.mark.parametrize("cut", [False, True])
def test_unkeyed_exports_preserve_non_json_and_propagate_stream_cuts(
    cut: bool, pauses: list[float]
) -> None:
    # The export builder for an empty log needs no database. This short tar stays in memory.
    with log_export._alone(log_export.NONE).archive as archive:
        tar = archive.read()
    for method, path, media, data in (
        ("POST", "/api/internal/log/export", "application/x-tar", tar),
        (
            "GET",
            "/api/agents/acme/inbox/feedback/export",
            "application/x-ndjson",
            b'{"id":"first"}\n{"id":"second"}\n',
        ),
    ):
        response = httpx.Response(200, headers={"Content-Type": media}, content=data)
        wire = Wire(interrupt("middle", response) if cut else response)
        with httpx.Client(transport=retrying.Retrying(httpx.MockTransport(wire))) as client:
            if cut:
                with pytest.raises(httpx.ReadError, match="cut during response"):
                    client.request(method, URL + path)
            else:
                received = client.request(method, URL + path)
                assert received.content == data and received.headers["content-type"] == media
        (sent,) = wire.sent
        assert "idempotency-key" not in sent.headers and not pauses
