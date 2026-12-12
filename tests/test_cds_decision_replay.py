# SPDX-License-Identifier: Apache-2.0
"""CDS decisions under a caller's key and a stable hook instance (ADR-0037 §6).

All orders, messages, identities and EHRs are synthetic. No network service is used.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore, Decision
from mendari.core import idempotency
from mendari.core.idempotency import IdempotencyKeys
from mendari.errors import StoreBusy
from mendari.server.app import create_app
from mendari.standards import cds_hooks
from tests.conftest import CHART_DIR
from tests.support.cds_messages import HOOK, PATIENT_ID, TOKEN, message_ehr, message_hook
from tests.support.chart_fixture import ORDERS_SERVICE, draft, order_hook, order_sign
from tests.support.fixture_records import SHOWCASE
from tests.test_idempotency import decided, rows, set_row
from tests.test_limits import service_key, sign_in_on
from tests.test_order_sign import lab

KEY = {"Idempotency-Key": "synthetic-cds-hook-key"}
REPLAYED = "Idempotent-Replayed"
ROUTE = "/cds-services/{service_id}"


def orders(count: int) -> dict[str, Any]:
    order = draft(SHOWCASE)
    return (
        order_hook(SHOWCASE, *({**order, "id": f"draft-{i}"} for i in range(count)))
        if count
        else order_hook(SHOWCASE, lab("unrelated"))
    )


def parts(store: AuditStore) -> list[tuple[int, str, str]]:
    with store._db.session(exclusive=False) as db:
        found = db.all("SELECT * FROM idempotency_parts ORDER BY part")
    return [(row["part"], row["id"], row["state"]) for row in found]


@pytest.fixture
def served(tmp_path: Path, db_target: str) -> Iterator[tuple[TestClient, AuditStore]]:
    twin = order_sign(tmp_path / "agents")
    app = create_app(db_path=db_target, agents_paths=[CHART_DIR.parent, twin])
    with TestClient(app) as client, AuditStore(db_target) as store:
        yield client, store


def forbidden(*args: Any, **kwargs: Any) -> None:
    raise AssertionError("a replay fetched a record, read privileged input or made a decision")


@pytest.mark.parametrize("count", [0, 1, 2, 50])
@pytest.mark.parametrize("headers", [KEY, {}], ids=["explicit", "derived"])
def test_ordered_decisions_share_one_commit_with_each_part_and_the_last_with_the_parent(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    headers: dict[str, str],
) -> None:
    client, store = served
    request = orders(count)
    before = Decision.decide_fhir
    seen = []

    def observe(self: Decision, *args: Any, **kwargs: Any) -> Any:
        result, task = before(self, *args, **kwargs)
        [row] = rows(store)
        seen.append(result.id)
        done = len(seen) == count
        assert row["state"] == ("committed" if done else "reserved")
        assert row["status"] == (200 if done else None)
        ids = row["ids"].split()[:count]
        assert ids[: len(seen)] == seen
        assert parts(store) == (
            [(i, name, "committed" if i < len(seen) else "reserved") for i, name in enumerate(ids)]
            if count > 1
            else []
        )
        return result, task

    monkeypatch.setattr(Decision, "decide_fhir", observe)
    first = client.post(ORDERS_SERVICE, json=request, headers=headers)
    assert first.status_code == 200 and REPLAYED not in first.headers, first.text
    cards = first.json()["cards"]
    assert [card["uuid"] for card in cards] == seen
    assert len(set(seen)) == count == decided(store)
    [row] = rows(store)
    assert row["parts"] == count and row["state"] == "committed" and row["status"] == 200
    for i, card in enumerate(cards):
        [suggestion] = card["suggestions"]
        assert suggestion["uuid"] == cds_hooks.suggestion_id(seen[i])
        task = suggestion["actions"][0]["resource"]
        assert task["focus"] == {"reference": f"ServiceRequest/draft-{i}"}
    monkeypatch.setattr(Decision, "decide_fhir", forbidden)
    monkeypatch.setattr(AuditStore, "get", forbidden)
    monkeypatch.setattr(AuditStore, "reveal_inputs", forbidden)
    monkeypatch.setattr(cds_hooks, "fetch", forbidden)
    again = client.post(ORDERS_SERVICE, json=dict(reversed(request.items())), headers=headers)
    assert again.status_code == 200 and again.headers.get(REPLAYED) == "true", again.text
    assert again.json() == first.json() and set(again.json()) == {"cards"}
    assert rows(store) == [row] and decided(store) == count and store.verify()["ok"]


def test_derived_hit_ignores_new_prefetch_and_token_without_retargeting_a_task(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store = served
    request, ehr = message_ehr()
    ehr.install(monkeypatch)
    first = client.post(HOOK, json=request)
    assert first.status_code == 200 and len(ehr.requests) == 2, first.text
    [row] = rows(store)
    request["fhirAuthorization"]["access_token"] = "refreshed-token"
    request["prefetch"] = message_hook(2, "sentinel-changed-text")["prefetch"]
    replay = client.post(HOOK, json=request)
    assert replay.headers.get(REPLAYED) == "true" and replay.json() == first.json()
    assert len(ehr.requests) == 2 and decided(store) == 1
    assert rows(store) == [row]
    for private in (PATIENT_ID, TOKEN, request["hookInstance"], "triage-message", "example.org"):
        assert private not in json.dumps(row)
    # A reused instance for another context is an ordinary unkeyed request.
    request["context"]["communicationId"] = "triage-message-2"
    for _ in range(2):
        changed = client.post(HOOK, json=request)
        assert changed.status_code == 200 and REPLAYED not in changed.headers
    assert rows(store) == [row] and decided(store) == 3


def test_explicit_key_wins_and_binds_the_whole_request(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    body = message_hook()
    first = client.post(HOOK, json=body, headers=KEY)
    assert first.status_code == 200
    same = client.post(HOOK, json=body, headers={"Idempotency-Key": '"synthetic-cds-hook-key"'})
    assert same.json() == first.json() and same.headers[REPLAYED] == "true"
    for path, sent in (
        (HOOK, message_hook(1, "replaced")),
        (HOOK + "?x=2", body),
        (ORDERS_SERVICE, orders(1)),
        (HOOK, {**body, "fhirAuthorization": {}}),
    ):
        changed = client.post(path, json=sent, headers=KEY)
        assert changed.status_code == 422 and changed.json()["error"] == "KeyMismatch"
        assert REPLAYED not in changed.headers
    for headers in (
        [*KEY.items(), ("Idempotency-Key", "second")],
        {"Idempotency-Key": '"bad-sentinel'},
    ):
        refused = client.post(HOOK, json=body, headers=headers)
        assert refused.status_code == 400 and "sentinel" not in refused.text
    assert decided(store) == 1
    for headers in ({"Idempotency-Key": "second"}, {}):
        fresh = client.post(HOOK, json=body, headers=headers)
        assert fresh.status_code == 200 and REPLAYED not in fresh.headers
    assert decided(store) == len(rows(store)) == 3


@pytest.mark.parametrize("instance", [None, "", "not-a-uuid", 42, " "])
def test_no_usable_instance_preserves_the_unkeyed_path(
    served: tuple[TestClient, AuditStore],
    instance: Any,
) -> None:
    client, store = served
    body = message_hook()
    if instance is None:
        del body["hookInstance"]
    else:
        body["hookInstance"] = instance
    for _ in range(2):
        fresh = client.post(HOOK, json=body)
        assert fresh.status_code == 200 and REPLAYED not in fresh.headers
    assert decided(store) == 2 and not rows(store)


@pytest.mark.parametrize("headers", [KEY, {}], ids=["explicit", "derived"])
def test_partial_hook_takes_over_only_remaining_work_with_the_original_ids(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    client, store = served
    body = orders(3)
    before = Decision.decide_fhir
    calls: list[str] = []

    def stop(self: Decision, *args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["focus"]["id"])
        if len(calls) == 2:
            raise StoreBusy("connection")
        return before(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide_fhir", stop)
    partial = client.post(ORDERS_SERVICE, json=body, headers=headers)
    assert partial.status_code == 200 and REPLAYED not in partial.headers, partial.text
    first, warning = partial.json()["cards"]
    assert warning["summary"] == cds_hooks.NOT_DECIDED_SUMMARY and "suggestions" not in warning
    [row] = rows(store)
    assert row["state"] == "partial" and row["status"] is None
    ids = row["ids"].split()[:3]
    assert ids[0] == first["uuid"] and decided(store) == 1
    assert [p[2] for p in parts(store)] == ["committed", "reserved", "reserved"]
    complete = client.post(ORDERS_SERVICE, json=body, headers=headers)
    assert complete.status_code == 200 and REPLAYED not in complete.headers, complete.text
    assert [c["uuid"] for c in complete.json()["cards"]] == ids
    assert complete.json()["cards"][0] == first
    replay = client.post(ORDERS_SERVICE, json=body, headers=headers)
    assert replay.headers.get(REPLAYED) == "true" and replay.json() == complete.json()
    assert calls == ["draft-0", "draft-1", "draft-1", "draft-2"]
    assert decided(store) == 3 and rows(store)[0]["generation"] == 1 and store.verify()["ok"]


def test_a_replay_costs_no_order_and_an_explicit_hit_no_guard_rate_unit(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sign_in_on(monkeypatch, "on,decide=2/h")
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", "2")
    with TestClient(create_app(db_path=db_target, agents_paths=[order_sign(tmp_path)])) as client:
        headers = {**service_key(db_target), **KEY}
        body = orders(2)
        first = client.post(ORDERS_SERVICE, json=body, headers=headers)
        assert first.status_code == 200, first.text
        replay = client.post(ORDERS_SERVICE, json=body, headers=headers)
        assert replay.status_code == 200 and replay.json() == first.json(), replay.text
        assert replay.headers.get(REPLAYED) == "true"
        assert (
            client.post(ORDERS_SERVICE, json=body, headers=service_key(db_target)).status_code
            == 200
        )
        assert (
            client.post(
                ORDERS_SERVICE, json=body, headers={**headers, "Idempotency-Key": "new"}
            ).status_code
            == 429
        )


def test_expiry_can_change_between_one_and_many_without_leaving_stray_children(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    for count in (3, 1, 2, 0, 4, 2):
        answer = client.post(ORDERS_SERVICE, json=orders(count), headers=KEY)
        assert answer.status_code == 200 and REPLAYED not in answer.headers
        assert len(parts(store)) == (count if count > 1 else 0)
        set_row(store, "expires_at = 0")
    assert store.idempotency.purge() == 1 and not parts(store)


@pytest.mark.parametrize("n", [0, 1])
def test_a_cut_after_a_call_keeps_its_input_and_upstream_scope_across_owners(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
    n: int,
) -> None:
    from mendari.providers import upstream
    from mendari.providers.agent import AgentProvider

    client, store = served
    body = orders(2)
    sent: list[str] = []
    answer, record = AgentProvider.answer, Decision._record

    def called(self: AgentProvider, inputs: Any) -> Any:
        sent.append(upstream.upstream_key("reader"))
        return answer(self, inputs)

    def interrupt(self: Decision, *args: Any, **kwargs: Any) -> Any:
        if len(sent) == n + 1:
            raise StoreBusy("lock")
        return record(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "answer", called)
    monkeypatch.setattr(Decision, "_record", interrupt)
    cut = client.post(ORDERS_SERVICE, json=body)
    assert cut.status_code == (503 if n == 0 else 200)
    [reservation] = rows(store)
    assert reservation["state"] == ("released" if n == 0 else "partial")
    assert len(sent) == n + 1 and decided(store) == n
    ids = reservation["ids"].split()[:2]
    assert sent == [upstream.derive(i, "reader", "answer", 0, 0) for i in ids[: n + 1]]
    assert len(set(sent)) == len(sent)
    # A refreshed chart with a different mapped value cannot reuse this ask.
    patient = body["prefetch"]["patient"]
    initial = patient["birthDate"]
    patient["birthDate"] = "1955-01-01" if initial != "1955-01-01" else "1965-01-01"
    conflict = client.post(ORDERS_SERVICE, json=body)
    assert conflict.status_code == 409 and "retry-after" not in conflict.headers, conflict.text
    assert len(sent) == n + 1 and decided(store) == n
    assert rows(store)[0]["ids"] == reservation["ids"]
    patient["birthDate"] = initial
    success = client.post(ORDERS_SERVICE, json=body)
    assert success.status_code == 200 and [c["uuid"] for c in success.json()["cards"]] == ids
    assert len(sent) == 3 and sent[n] == sent[n + 1] and len(set(sent)) == 2
    assert decided(store) == 2 and store.verify()["ok"]


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("purge", [False, True])
def test_a_missing_order_is_never_remade_or_skipped(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
    purge: bool,
) -> None:
    from tests.conftest import encrypt_mode

    encrypt_mode(monkeypatch)
    app = create_app(db_path=db_target, agents_paths=[order_sign(tmp_path)])
    with TestClient(app) as client, AuditStore(db_target) as store:
        body = orders(2)
        if partial:
            real = Decision.decide_fhir

            def stop(self: Decision, *args: Any, **kwargs: Any) -> Any:
                if kwargs["focus"]["id"] == "draft-1":
                    raise StoreBusy("connection")
                return real(self, *args, **kwargs)

            monkeypatch.setattr(Decision, "decide_fhir", stop)
        first = client.post(ORDERS_SERVICE, json=body)
        assert first.status_code == 200, first.text
        subject = first.json()["cards"][0]["uuid"]
        if purge:
            assert store.purge_inputs(0) == (1 if partial else 2)
        else:
            store.erase_input(subject, erased_by="test", reason="request")
        monkeypatch.setattr(Decision, "decide_fhir", forbidden)
        gone = client.post(ORDERS_SERVICE, json=body)
        assert gone.status_code == 410 and gone.json()["error"] == "KeyGone", gone.text
        assert REPLAYED not in gone.headers and "retry-after" not in gone.headers
        assert decided(store) == (1 if partial else 2) and store.verify()["ok"]


def test_the_prior_owner_cannot_publish_a_card_when_replaced_during_a_decision(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store = served
    body = orders(2)
    real = Decision._record

    def replaced(self: Decision, *args: Any, **kwargs: Any) -> Any:
        claim = idempotency.claimed("decision")
        assert claim is not None
        set_row(store, "lease_until = 0")
        assert store.idempotency.take_over(claim.scope, claim.key_hash, lease_s=40)
        return real(self, *args, **kwargs)

    with monkeypatch.context() as owner:
        owner.setattr(Decision, "_record", replaced)
        lost = client.post(ORDERS_SERVICE, headers=KEY, json=body)
        assert lost.status_code == 409 and 0 < int(lost.headers["retry-after"]) <= 30
    assert decided(store) == 0 and all(state == "reserved" for _, _, state in parts(store))
    [row] = rows(store)
    assert row["generation"] == 1 and row["state"] == "reserved"
    assert client.post(ORDERS_SERVICE, headers=KEY, json=body).status_code == 409
    set_row(store, "lease_until = 0")
    answer = client.post(ORDERS_SERVICE, headers=KEY, json=body)
    assert [card["uuid"] for card in answer.json()["cards"]] == row["ids"].split()[:2]
    assert store.verify()["ok"]


def test_selection_preserves_first_match_and_distinguishes_orders_without_ids(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    checked = draft(SHOWCASE)
    unnamed = {k: v for k, v in checked.items() if k != "id"}
    # A real id "1" cannot occupy an unnamed order's position.
    named = {**checked, "id": "1"}
    body = order_hook(SHOWCASE, lab("other"), named, named, unnamed, unnamed)
    first = client.post(ORDERS_SERVICE, json=body)
    assert first.status_code == 200 and decided(store) == 3, first.text
    [row] = rows(store)
    assert row["parts"] == 3 and len(parts(store)) == 3
    assert len({card["uuid"] for card in first.json()["cards"]}) == 3
    replay = client.post(ORDERS_SERVICE, json=body)
    assert replay.headers[REPLAYED] == "true"
    assert [c["uuid"] for c in replay.json()["cards"]] == row["ids"].split()[:3]
    for card in replay.json()["cards"][1:]:
        assert card["indicator"] == "warning" and "suggestions" not in card
    body["context"]["draftOrders"]["entry"].reverse()
    assert client.post(ORDERS_SERVICE, json=body).status_code == 200
    assert decided(store) == 6 and rows(store) == [row]


def test_committed_silent_and_unreadable_cards_replay_in_the_original_view(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.chart_fixture import SERVICE, hook
    from tests.test_chart_fixture import case_where, plainly_none

    client, store = served
    quiet = hook(case_where(plainly_none))
    unread = hook(SHOWCASE)
    unread["prefetch"]["conditions"] = {
        "resourceType": "OperationOutcome",
        "issue": [{"severity": "error", "code": "forbidden"}],
    }
    first = client.post(SERVICE, json=quiet)
    second = client.post(SERVICE, json=unread)
    assert first.json() == {"cards": []}
    assert second.json()["cards"][0]["summary"] == cds_hooks.UNREADABLE_SUMMARY
    assert len(rows(store)) == decided(store) == 2
    monkeypatch.setattr(Decision, "decide", forbidden)
    for body, response in ((quiet, first), (unread, second)):
        replay = client.post(SERVICE, json=body)
        assert replay.headers[REPLAYED] == "true" and replay.json() == response.json()


@pytest.mark.parametrize("headers", [KEY, {}], ids=["explicit", "derived"])
def test_busy_lookup_and_damaged_references_are_not_misses(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    client, store = served
    body = orders(2)
    answer = client.post(ORDERS_SERVICE, json=body, headers=headers)
    assert answer.status_code == 200
    monkeypatch.setattr(Decision, "decide", forbidden)

    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("connection")

    with monkeypatch.context() as paused:
        paused.setattr(IdempotencyKeys, "look_up", busy)
        unavailable = client.post(ORDERS_SERVICE, json=body, headers=headers)
        assert unavailable.status_code == 503 and int(unavailable.headers["retry-after"]) >= 1
    with monkeypatch.context() as stale:
        stale.setattr(IdempotencyKeys, "look_up", lambda *args: None)
        assert client.post(ORDERS_SERVICE, json=body, headers=headers).json() == answer.json()
    [row] = rows(store)
    for change in ("result_kind = 'decision'", "status = 204", "ids = 'damaged'", "parts = 1"):
        set_row(store, change)
        unavailable = client.post(ORDERS_SERVICE, json=body, headers=headers)
        assert unavailable.status_code == 410 and "retry-after" not in unavailable.headers
        set_row(
            store,
            "result_kind = ?, ids = ?, status = ?, parts = 2",
            (row["result_kind"], row["ids"], 200),
        )
    with store._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_parts SET id = ? WHERE part = 1", (str(uuid.uuid4()),))
    assert client.post(ORDERS_SERVICE, json=body, headers=headers).status_code == 410
    assert decided(store) == 2


def test_authentication_base_and_origin_are_checked_again_before_replay(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.jwt_signers import PUBLIC_URL
    from tests.test_cds_clients import BASE, entry, register, token
    from tests.test_cds_cors import APP, EVIL, bearer, page_on, preflight, sign_in_on

    other = BASE + "-2"
    sign_in_on(monkeypatch)
    register(monkeypatch, entry(origins=[APP], fhir_servers=[BASE, other]))
    with (
        TestClient(create_app(db_path=db_target), base_url=PUBLIC_URL) as client,
        AuditStore(db_target) as store,
    ):

        def signed() -> dict[str, str]:
            return {**page_on(APP), **bearer(token(path=HOOK))}

        request = {**message_hook(), "fhirServer": BASE}
        same = signed()
        first = client.post(HOOK, json=request, headers=same)
        assert first.status_code == 200, first.text
        assert client.post(HOOK, json=request, headers=same).status_code == 401
        assert (
            client.post(HOOK, json=request, headers={**signed(), **page_on(EVIL)}).status_code
            == 403
        )
        assert (
            client.post(
                HOOK, json={**request, "fhirServer": BASE + "-3"}, headers=signed()
            ).status_code
            == 403
        )
        moved = client.post(HOOK, json={**request, "fhirServer": other}, headers=signed())
        assert moved.status_code == 409 and "retry-after" not in moved.headers
        replay = client.post(HOOK, json=request, headers=signed())
        assert replay.headers[REPLAYED] == "true" and replay.json() == first.json()
        assert "access-control-allow-credentials" not in replay.headers
        assert "idempotent-replayed" in replay.headers["access-control-expose-headers"].lower()
        allowed = client.options(
            HOOK,
            headers={
                **preflight(APP),
                "access-control-request-headers": "authorization,idempotency-key",
            },
        )
        assert "idempotency-key" in allowed.headers["access-control-allow-headers"].lower()
        assert decided(store) == 1


def test_openapi_names_the_key_statuses_and_card_shape(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, _ = served
    op = client.get("/openapi.json").json()["paths"][ROUTE]["post"]
    assert any(p["name"] == "Idempotency-Key" for p in op["parameters"])
    assert "hookInstance" in op["description"]
    responses = op["responses"]
    assert {"200", "400", "409", "410", "412", "422", "503"} <= responses.keys()
    assert REPLAYED in responses["200"]["headers"]
    assert "Retry-After" in responses["409"]["headers"]
    assert "cards" in json.dumps(responses["200"])


def test_client_retries_a_lost_reply_with_a_new_assertion_for_the_same_operation(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from mendari import retrying
    from mendari.client import Client
    from tests.jwt_signers import PUBLIC_URL
    from tests.test_cds_clients import entry, register, token
    from tests.test_cds_cors import sign_in_on

    sign_in_on(monkeypatch)
    register(monkeypatch, entry())
    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)
    seen: list[tuple[str, str, bytes]] = []

    class Interrupted(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            yield b'{"cards":['
            raise httpx.ReadError("reply cut")

    with (
        TestClient(create_app(db_path=db_target), base_url=PUBLIC_URL) as app,
        AuditStore(db_target) as store,
    ):

        def cut(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    request.headers["authorization"],
                    request.headers["idempotency-key"],
                    request.content,
                )
            )
            if len(seen) == 1:
                raise httpx.ConnectError("not sent")
            if len(seen) == 2:
                return httpx.Response(429, headers={"retry-after": "1"})
            answer = app.post(
                request.url.path, content=request.content, headers=dict(request.headers)
            )
            if len(seen) == 3:
                assert answer.status_code == 200
                raise httpx.ReadTimeout("reply lost")
            if len(seen) == 4:
                assert answer.status_code == 200
                return httpx.Response(200, stream=Interrupted())
            return httpx.Response(
                answer.status_code, headers=answer.headers, content=answer.content
            )

        with Client(PUBLIC_URL, transport=httpx.MockTransport(cut)) as caller:
            reply = caller.cds_invoke(
                "mendari-test.triage", message_hook(), assertion=lambda: token(path=HOOK)
            )
        assert reply.replayed and reply.status == 200 and len(reply.body["cards"]) == 1
        assert len(seen) == len({item[0] for item in seen}) == 5
        assert {item[1] for item in seen} == {reply.key}
        assert len({item[2] for item in seen}) == 1 and decided(store) == 1
