# SPDX-License-Identifier: Apache-2.0
"""Recover a version's aggregate test result without reopening any cases (ADR-0037/41)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from uuid import UUID

import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator

from mendari import Decision, retrying
from mendari.client import OPERATIONS, CallFailed, Client
from mendari.core.agent_store import AgentStore
from mendari.core.audit import AuditStore
from mendari.core.idempotency import claimed
from mendari.providers import upstream
from mendari.providers.base import Patience, waiting_run
from mendari.server.auth import person_id
from tests.conftest import TRIAGE_DIR, member
from tests.support.registry import HTTPS
from tests.test_auth import IDP
from tests.test_evaluation_replay import USAGE, forbidden
from tests.test_evaluation_replay import calls as calls
from tests.test_idempotency import rows, set_row
from tests.test_idempotency_routes import offline
from tests.test_improvement_accounting import attempts, charged, reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_store_admin_retry import HEADER, KEY, REPLAY
from tests.test_store_improvement import BODIES, _build
from tests.test_store_uploads import ORG_A, ORG_B
from tests.test_store_uploads import world as world

PATH = "/api/store/versions/{digest}/tests"
PRIVATE = "synthetic-behaviour-name-never-retained"


@pytest.fixture(autouse=True)
def local(monkeypatch: pytest.MonkeyPatch) -> None:
    offline(monkeypatch, allow_test_db=True)
    monkeypatch.setattr(retrying, "_pause", lambda _: None)


def send(data: Sample, key: str | None = KEY, **options: Any) -> Any:
    who = options.pop("headers", data.headers)
    return data.world.client.post(
        PATH.format(digest=data.version),
        headers=who if key is None else {**who, HEADER: key},
        **options,
    )


def accept(data: Sample, case: str) -> None:
    response = data.world.client.post(
        f"/api/store/versions/{data.version}/proposed-tests/{data.dataset}/{case}",
        headers=data.headers,
        json={"accept": True},
    )
    assert response.status_code == 200, response.text


def remote(data: Sample) -> Sample:
    """One real engine case and a repeated service slot. HTTP ends at MockTransport."""
    manifest = yaml.safe_load((TRIAGE_DIR / "agent.yaml").read_text())
    manifest["id"] = f"{ORG_A}/inbox-router"
    manifest["providers"]["router"]["use"] = "agent"
    manifest["providers"]["screen"]["use"] = "repeated"
    case = {
        "name": PRIVATE,
        "input": {"message": {"body": "Synthetic request to move an appointment"}},
        "expect": {"recommendation": "billing"},
    }
    changed = data.world.client.post(
        f"/api/store/versions/{data.version}/edits",
        headers=data.headers,
        json={
            "files": [
                {"path": "agent.yaml", "content": yaml.safe_dump(manifest, sort_keys=False)},
                {"path": "tests/cases.yaml", "content": yaml.safe_dump([case])},
            ]
        },
    )
    assert changed.status_code == 201, changed.text
    return replace(data, version=changed.json()["digest"])


def totals(body: dict[str, Any]) -> dict[str, int]:
    return {field: body[field] for field in ("passed", "failed")}


def receipt(first: dict[str, Any], *, allowed: bool = True) -> dict[str, Any]:
    proposed = first["proposed"] if allowed else None
    unavailable = {"cases": "not_kept"}
    if proposed is not None:
        unavailable["proposed.cases"] = "not_kept"
    return {
        "digest": first["digest"],
        **totals(first),
        "proposed": None if proposed is None else totals(proposed),
        "replay": {"complete": False, "unavailable": unavailable},
    }


def role(data: Sample, roles: list[str]) -> None:
    store = data.world.db
    membership = store.membership_in_force(person_id(IDP, f"reader-{ORG_A}"), ORG_A)
    assert membership
    store.set_membership_roles(membership["id"], roles, org=ORG_A, changed_by="operator")


def spent(data: Sample, sent: list[httpx.Request]) -> None:
    assert len(sent) == charged(data)
    [usage] = data.world.db.usage_ledger(ORG_A)
    assert usage["purpose"] == "evaluation" and usage["provider_type"] == "agent"
    assert usage["calls"] == usage["priced_calls"] == len(sent)
    for name, amount in USAGE.items():
        assert usage[name] == len(sent) * amount
    assert data.world.db.verify(notes=True)["ok"]


def test_one_run_spans_own_and_accepted_groups_and_keeps_no_cases(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data = remote(sample)
    another = replace(data, dataset=_build(data.world, data.headers, data.version).json()["id"])
    for group in (data, another):
        accept(group, data.cases[0])
    accept(data, data.cases[1])
    expected: list[str] = []
    for group in sorted((data, another), key=lambda g: g.dataset):
        accepted = data.cases[:2] if group == data else data.cases[:1]
        expected.extend(
            r["id"]
            for r in group.agents.dataset_records(ORG_A, group.dataset)
            if r["id"] in accepted
        )
    before = reads(data)
    seen: list[Patience] = []
    decide = Decision.decide

    def check(self: Decision, *a: Any, **kw: Any) -> Any:
        current, run = claimed(), waiting_run()
        assert current and run and run.patience
        [reserved] = rows(data.world.db)
        assert reserved["state"] == "reserved" and len(current.ids) >= 3
        assert reserved["ids"].split() == list(current.ids)
        seen.append(run.patience)
        return decide(self, *a, **kw)

    monkeypatch.setattr(Decision, "decide", check)
    caplog.clear()
    first = send(data)
    assert first.status_code == 200 and REPLAY not in first.headers, first.text
    answer = first.json()
    assert len({id(p) for p in seen}) == 1 and len(seen) == 4
    assert [case["name"] for case in answer["cases"]] == [PRIVATE]
    assert [case["case"] for case in answer["proposed"]["cases"]] == expected
    assert [case for case, _ in attempts(data, before)] == expected
    [key] = rows(data.world.db)
    run_id = key["ids"].split()[0]
    assert UUID(run_id).version == 4
    assert key["state"] == "committed" and key["status"] == 200
    assert key["lease_until"] - key["created_at"] == 287000
    assert len(key["ids"]) < 512
    diagnostics = json.dumps([vars(record) for record in caplog.records], default=str)
    assert caplog.records
    for text in [
        PRIVATE,
        KEY,
        "billing",
        "expected",
        *BODIES,
        *data.cases,
        data.dataset,
        another.dataset,
        "Synthetic request",
        "agent.test",
        data.headers["cookie"],
    ]:
        assert text not in json.dumps(key) and text not in diagnostics
    for hidden in (key["claim"], key["key_hash"], key["fingerprint"], *key["ids"].split()[:2]):
        assert hidden not in diagnostics
    assert [r.headers[HEADER] for r in calls] == [
        upstream.derive(upstream.case_scope(run_id, i), slot, "answer", draw, 0)
        for i in range(4)
        for slot, n in (("router", 1), ("screen", 3))
        for draw in range(n)
    ]
    assert len(set(r.headers[HEADER] for r in calls)) == len(calls) == 16
    spent(data, calls)
    assert data.decide(accept=False).status_code == 200
    data.erase()
    monkeypatch.setattr(Decision, "decide", forbidden)
    for method in ("checked_dataset", "proposals", "load", "version"):
        monkeypatch.setattr(AgentStore, method, forbidden)
    monkeypatch.setattr(AuditStore, "chain_input_reads", forbidden)
    replay = send(data, f'"{KEY}"')
    assert replay.headers[REPLAY] == "true" and replay.json() == receipt(answer)
    role(data, ["agent_author"])
    assert send(data).json() == receipt(answer, allowed=False)
    role(data, ["reviewer"])
    assert send(data).status_code == 403
    assert rows(data.world.db) == [key] and reads(data) == before + 3
    assert len(calls) == 16
    spent(data, calls)


def test_authorship_never_gains_reviewed_results_retroactively(
    sample: Sample,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accept(sample, sample.cases[0])
    role(sample, ["agent_author"])
    before = reads(sample)
    plain = send(sample, None)
    assert plain.status_code == 200 and not rows(sample.world.db)
    assert plain.json()["proposed"] is None
    monkeypatch.setattr(AgentStore, "proposals", forbidden)
    first = send(sample)
    assert first.json() == plain.json()
    role(sample, ["agent_author", "reviewer"])
    retry = send(sample)
    assert retry.json() == receipt(first.json()) and reads(sample) == before


def test_fingerprint_scope_expiry_and_header_errors(sample: Sample) -> None:
    who = sample.headers
    post = sample.world.client.post
    path = PATH.format(digest=sample.version)
    for headers in (
        [(HEADER, KEY), (HEADER, KEY)],
        [(HEADER, '"bad')],
        [(HEADER, KEY), ("X-Mendari-Org", ORG_A), ("X-Mendari-Org", ORG_A)],
    ):
        refused = post(path, headers=[*who.items(), *headers])
        assert refused.status_code == 400 and KEY not in refused.text
    assert send(sample, headers={**who, "X-Mendari-Principal": "other"}).status_code == 409
    assert not rows(sample.world.db)
    first = send(sample)
    assert first.status_code == 200, first.text
    [original] = rows(sample.world.db)
    for changed in (
        path + "?other=1",
        PATH.format(digest="other"),
        path.removesuffix("/tests") + "/edits",
    ):
        assert post(changed, headers={**who, HEADER: KEY}).status_code == 422
    assert send(sample, json={"changed": True}).status_code == 422
    assert (
        send(sample, headers=member(sample.world.db, org=ORG_B, roles=["agent_author"])).status_code
        == 404
    )
    other = send(sample, headers=sample.world.as_(ORG_A, "agent_author"))
    assert other.status_code == 200 and REPLAY not in other.headers
    assert other.json()["proposed"] is None
    fresh = send(sample, "another-measurement")
    assert fresh.status_code == 200 and REPLAY not in fresh.headers
    set_row(sample.world.db, "expires_at = 0")
    renewed = send(sample)
    assert renewed.status_code == 200 and REPLAY not in renewed.headers
    [new] = [r for r in rows(sample.world.db) if r["key_hash"] == original["key_hash"]]
    assert new["ids"].split()[0] != original["ids"].split()[0]


def test_lost_first_and_cut_replay_use_one_client_key_and_the_documented_shapes(
    sample: Sample,
) -> None:
    accept(sample, sample.cases[0])
    before = reads(sample)
    sent: list[str] = []
    first: list[dict[str, Any]] = []

    def transport(request: httpx.Request) -> httpx.Response:
        assert request.url.path == PATH.format(digest=sample.version)
        assert request.headers["cookie"] == sample.headers["cookie"]
        assert request.headers["x-mendari-org"] == ORG_A
        assert request.extensions[retrying.KEYED_DEADLINE_S] == 600
        sent.append(request.headers[HEADER])
        if len(sent) == 1:
            raise httpx.ConnectError("before dispatch", request=request)
        backend: Any = sample.world.client._transport
        response = backend.handle_request(request)
        raw = response.read()
        assert response.status_code == 200, response.text
        if len(sent) == 2:
            first.append(response.json())
            raise httpx.ReadError("lost", request=request)
        assert response.headers[REPLAY] == "true"
        if len(sent) == 3:

            def broken() -> Iterator[bytes]:
                yield raw[: len(raw) // 2]
                raise httpx.ReadError("cut", request=request)

            return httpx.Response(200, headers=response.headers, content=broken())
        return httpx.Response(200, headers=response.headers, content=raw)

    with Client(
        HTTPS,
        session_cookie=sample.headers["cookie"],
        organization=ORG_A,
        transport=httpx.MockTransport(transport),
    ) as client:
        result = client.test_version(sample.version)
    assert result.replayed and result.body == receipt(first[0])
    assert result.unavailable == {"cases": "not_kept", "proposed.cases": "not_kept"}
    assert sent == [result.key] * 4 and UUID(sent[0]).version == 4
    assert reads(sample) == before + 1
    server: Any = sample.world.client.app
    assert OPERATIONS["POST", PATH] == "test_version"
    operation = server.openapi()["paths"][PATH]["post"]
    assert operation["security"] == [{"session": []}]
    assert {HEADER, "X-Mendari-Principal", "X-Mendari-Org"} <= {
        p["name"] for p in operation["parameters"]
    }
    responses = operation["responses"]
    assert {"400", "403", "409", "410", "422", "429", "503"} <= responses.keys()
    assert REPLAY in responses["200"]["headers"]
    schema = responses["200"]["content"]["application/json"]["schema"]
    Draft202012Validator.check_schema(schema)
    validate = Draft202012Validator(schema)
    for answer in (first[0], result.body, receipt(first[0], allowed=False)):
        validate.validate(answer)
    assert not validate.is_valid({**result.body, "cases": []})
    assert not validate.is_valid({**result.body, "proposed": first[0]["proposed"]})
    assert not validate.is_valid({**result.body, "replay": {"complete": True, "unavailable": {}}})


def test_changed_receipts_fail_closed_before_cases_are_loaded(
    sample: Sample,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert send(sample).status_code == 200
    [key] = rows(sample.world.db)
    monkeypatch.setattr(AgentStore, "load", forbidden)
    ids = key["ids"].split()
    for at in range(len(ids)):
        altered = ids.copy()
        altered[at] = "1" if altered[at] != "1" else "0"
        set_row(sample.world.db, "ids = ?", (" ".join(altered),))
        refused = send(sample)
        assert refused.status_code == 410 and REPLAY not in refused.headers
    set_row(sample.world.db, "ids = ?", (key["ids"],))
    for col, value in (
        ("status", 201),
        ("parts", 2),
        ("generation", 200),
        ("claim", "other"),
        ("result_kind", "other"),
        ("route", "POST elsewhere"),
    ):
        set_row(sample.world.db, f"{col} = ?", (value,))
        assert send(sample).status_code == 410
        set_row(sample.world.db, f"{col} = ?", (key[col],))
    assert send(sample).headers[REPLAY] == "true"


@pytest.mark.parametrize("status", [400, 409, 429, 503])
def test_client_stops_at_an_unsupported_key_or_paid_refusal(status: int) -> None:
    attempts: list[str] = []

    def decline(request: httpx.Request) -> httpx.Response:
        attempts.append(request.headers[HEADER])
        return httpx.Response(status, json={"detail": "stopped", "paid_again": status != 400})

    with (
        Client(
            HTTPS,
            session_cookie="__Host-mendari_session=" + "X" * 32,
            organization=ORG_A,
            transport=httpx.MockTransport(decline),
        ) as client,
        pytest.raises(CallFailed) as error,
    ):
        client.test_version("sha256:" + "1" * 64, key=KEY)
    assert attempts == [KEY] and error.value.answer.status == status
