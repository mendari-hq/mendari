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
    # Ordered ids, the base, plan and their proof, then one immutable binding
    # per decision. Even identical chart values belong to different asks.
    refs = row["ids"].split()
    assert len(refs) == count + 3 + 3 * count
    assert len(set(refs[count + 3 :: 3])) == count
    assert all(len(value) == 64 and int(value, 16) >= 0 for value in refs[count:])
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


@pytest.mark.parametrize("instance", [None, "", "not-a-uuid", 42, " ", str(uuid.UUID(int=0))])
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


@pytest.mark.parametrize("count", [0, 3])
def test_the_warning_of_missing_orders_is_replayed_and_given_once(
    served: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    """Draft orders cut short: the warning comes last, once, on the first answer, one cut by a
    busy store, its completion and a replay."""
    client, store = served
    body = orders(count or 1)
    body["context"]["draftOrders"]["link"] = [{"relation": "next"}]
    if not count:
        body["context"]["draftOrders"]["entry"] = []
    before, calls = Decision.decide_fhir, []

    def stop(self: Decision, *args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["focus"]["id"])
        if len(calls) == 2:
            raise StoreBusy("connection")
        return before(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide_fhir", stop)
    more = cds_hooks.MORE_ORDERS_SUMMARY
    first = client.post(ORDERS_SERVICE, json=body, headers=KEY)
    said = [card["summary"] for card in first.json()["cards"]]
    assert said[-1] == more and said.count(more) == 1
    if count:
        assert said[-2] == cds_hooks.NOT_DECIDED_SUMMARY
        first = client.post(ORDERS_SERVICE, json=body, headers=KEY)
        said = [card["summary"] for card in first.json()["cards"]]
        assert len(said) == count + 1 and said[-1] == more and said.count(more) == 1
    replay = client.post(ORDERS_SERVICE, json=body, headers=KEY)
    assert replay.headers.get(REPLAYED) == "true" and replay.json() == first.json()
    assert decided(store) == count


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


def test_a_silent_order_counts_and_a_later_hold_applies_only_to_remaining_work(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from mendari.providers.agent import AgentProvider

    def show(manifest: dict[str, Any]) -> None:
        manifest["cds_hooks"]["card"]["show"] = ["routine"]

    before = AgentProvider.answer
    labels = iter(["routine", "none", "routine"])

    def canned(self: AgentProvider, inputs: Any) -> Any:
        result = before(self, inputs)
        primary = result.answers["follow_up"]
        label = next(labels)
        values = {name: float(name == label) for name in ("routine", "none", "soon")}
        return replace(
            result,
            answers={
                **result.answers,
                "follow_up": replace(primary, label=label, confidence=1.0, probabilities=values),
            },
        )

    original = Decision.decide_fhir

    def busy(self: Decision, *args: Any, **kwargs: Any) -> Any:
        if kwargs["focus"]["id"] == "draft-2":
            raise StoreBusy("lock")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "answer", canned)
    app = create_app(db_path=db_target, agents_paths=[order_sign(tmp_path, manifest=show)])
    with TestClient(app) as client, AuditStore(db_target) as store:
        body = orders(3)
        with monkeypatch.context() as paused:
            paused.setattr(Decision, "decide_fhir", busy)
            first = client.post(ORDERS_SERVICE, json=body)
        previous, warning = first.json()["cards"]
        assert "decided 2 of 3" in warning["detail"]
        assert previous["suggestions"][0]["actions"][0]["resource"]["status"] == "ready"
        [row] = rows(store)
        assert row["state"] == "partial" and decided(store) == 2
        names = row["ids"].split()[:3]
        store.hold_automation(
            org="default", agent_id=None, agent_digest=None, reason="synthetic hold", set_by="test"
        )
        resumed = client.post(ORDERS_SERVICE, json=body)
        kept, new = resumed.json()["cards"]
        assert kept == previous and [kept["uuid"], new["uuid"]] == [names[0], names[2]]
        assert new["suggestions"][0]["actions"][0]["resource"]["status"] == "requested"
        replay = client.post(ORDERS_SERVICE, json=body)
        assert replay.json() == resumed.json() and replay.headers[REPLAYED] == "true"
        assert decided(store) == 3 and store.verify()["ok"]


def test_a_missing_mapping_or_unprovable_reference_allows_no_suggestion(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    from tests.conftest import TRIAGE_DIR

    agent = tmp_path / "agent"
    shutil.copytree(TRIAGE_DIR, agent)
    with TestClient(create_app(db_path=db_target, agents_paths=[agent])) as client:
        body = message_hook()
        del body["context"]["communicationId"]
        first = client.post(HOOK, json=body)
        [card] = first.json()["cards"]
        assert card["suggestions"]
        monkeypatch.setattr(Decision, "decide_fhir", forbidden)
        for missing in ("reference", "mapping"):
            if missing == "reference":
                body["prefetch"] = message_hook(2)["prefetch"]
            else:
                body["prefetch"] = message_hook()["prefetch"]
                (agent / "fhir" / "mapping.yaml").unlink()
            replay = client.post(HOOK, json=body)
            [warning] = replay.json()["cards"]
            assert replay.headers[REPLAYED] == "true" and warning["uuid"] == card["uuid"]
            assert warning["indicator"] == "warning" and "suggestions" not in warning
            assert "triage-message" not in replay.text


def test_an_unidentified_order_or_another_patients_reference_is_never_actionable(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    order = draft(SHOWCASE)
    order.pop("id")
    other = {**order, "id": "draft-1", "subject": {"reference": "Patient/another-subject"}}
    body = order_hook(SHOWCASE, order, other)
    first = client.post(ORDERS_SERVICE, json=body)
    assert first.status_code == 200 and decided(store) == 2
    again = client.post(ORDERS_SERVICE, json=body)
    assert again.headers[REPLAYED] == "true" and again.json() == first.json()
    for card in first.json()["cards"]:
        assert card["indicator"] == "warning" and "suggestions" not in card
    assert "another-subject" not in first.text


def test_an_invalid_refreshed_token_or_a_workflow_link_cannot_be_hidden_by_a_hit(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store = served
    request, ehr = message_ehr()
    ehr.install(monkeypatch)
    first = client.post(HOOK, json=request)
    assert first.status_code == 200 and len(ehr.requests) == 2, first.text
    monkeypatch.setattr(Decision, "decide_fhir", forbidden)
    for headers in ({"X-Mendari-After": str(uuid.uuid4())}, {"X-Mendari-Shadow": "1"}):
        refused = client.post(HOOK, json=request, headers=headers)
        assert refused.status_code == 422 and REPLAYED not in refused.headers
    request["fhirAuthorization"]["access_token"] = "invalid token marker"
    refused = client.post(HOOK, json=request)
    assert refused.status_code == 422 and "marker" not in refused.text
    assert len(ehr.requests) == 2 and decided(store) == 1


@pytest.mark.parametrize("mode", ["off", "encrypt", "hash"])
def test_hook_replay_never_carries_text_evidence_salts_or_tokens(
    tmp_path: Path,
    db_target: str,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.test_no_text_in_fhir_answers import MARK, MESSAGES, SERVICE, marked_agents
    from tests.test_replay_matrix import MODES, phi_env

    phi_env(monkeypatch, mode)
    app = create_app(db_path=db_target, agents_paths=[marked_agents(tmp_path / "agents")])
    # The review is given on a store that opens what the server kept.
    with TestClient(app) as client, AuditStore(db_target, phi=MODES[mode]) as store:
        body = message_hook(1, MESSAGES["HUMAN_REVIEW"])
        body["fhirAuthorization"] = {"access_token": "synthetic-token-canary"}
        first = client.post(SERVICE, headers=KEY, json=body)
        assert first.status_code == 200 and first.json()["cards"]
        decision = first.json()["cards"][0]["uuid"]
        store.resolve_review(
            decision,
            final_label="other",
            reviewer="synthetic",
            texts={"acknowledgement": "withhold"},
        )
        replay = client.post(SERVICE, headers=KEY, json=body)
        assert replay.headers[REPLAYED] == "true" and replay.json() == first.json()
        [row] = rows(store)
        kept = json.dumps(row)
        logs = capsys.readouterr().out
        for marker in (
            MARK,
            MESSAGES["HUMAN_REVIEW"],
            "synthetic-token-canary",
            body["hookInstance"],
            *KEY.values(),
        ):
            assert marker not in first.text + replay.text + kept + logs
        for value in (row["key_hash"], row["fingerprint"], row["claim"]):
            assert value not in logs
        for word in ('"outputs"', '"release"', '"receipt"', '"evidence"', '"replay"'):
            assert word not in replay.text
        assert "input.read" not in {event["event"] for event in store.events()}
        assert store.verify()["ok"]


def test_site_code_selection_is_pinned_while_partial_and_does_not_drift_on_replay(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.fixture_records import site_code_map

    twin = order_sign(tmp_path)
    monkeypatch.setenv("MENDARI_SITE_CODES", json.dumps(site_code_map(orders=True)))
    local = draft(SHOWCASE, site="only")
    body = order_hook(SHOWCASE, local, {**local, "id": "second-local"})
    real = Decision.decide_fhir

    def busy(self: Decision, *args: Any, **kwargs: Any) -> Any:
        if kwargs["focus"]["id"] == "second-local":
            raise StoreBusy("connection")
        return real(self, *args, **kwargs)

    with TestClient(create_app(db_path=db_target, agents_paths=[twin])) as first:
        with monkeypatch.context() as patch:
            patch.setattr(Decision, "decide_fhir", busy)
            partial = first.post(ORDERS_SERVICE, json=body, headers=KEY)
        assert partial.json()["cards"][-1]["summary"] == cds_hooks.NOT_DECIDED_SUMMARY
        complete = first.post(ORDERS_SERVICE, json=body)
        assert len(complete.json()["cards"]) == 2
    monkeypatch.delenv("MENDARI_SITE_CODES")
    monkeypatch.setattr(Decision, "decide_fhir", forbidden)
    with TestClient(create_app(db_path=db_target, agents_paths=[twin])) as restarted:
        changed = restarted.post(ORDERS_SERVICE, json=body, headers=KEY)
        assert changed.status_code == 409 and "retry-after" not in changed.headers
        replay = restarted.post(ORDERS_SERVICE, json=body)
        assert replay.headers[REPLAYED] == "true"
        assert [c["uuid"] for c in replay.json()["cards"]] == [
            c["uuid"] for c in complete.json()["cards"]
        ]
        assert all("suggestions" not in c for c in replay.json()["cards"])


def test_a_corrupt_derived_fingerprint_is_not_a_genuine_mismatch(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    body = message_hook()
    first = client.post(HOOK, json=body)
    assert first.status_code == 200
    set_row(store, "fingerprint = ?", ("a" * 64,))
    damaged = client.post(HOOK, json=body)
    assert damaged.status_code == 410 and decided(store) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 409, 410, 412, 422, 503])
def test_caller_never_drops_a_key_or_retries_a_terminal_answer(status: int) -> None:
    import httpx

    from mendari.client import CallFailed, Client

    sent = []

    def refused(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["idempotency-key"])
        return httpx.Response(status, json={"detail": "refused"})

    with Client("https://engine.example", transport=httpx.MockTransport(refused)) as client:
        with pytest.raises(CallFailed) as error:
            client.cds_invoke("mendari-test.triage", message_hook(), key="one-operation")
        assert error.value.answer.status == status and sent == ["one-operation"]
        with pytest.raises(ValueError):
            client.cds_invoke("mendari-test.triage/feedback", message_hook())
        with pytest.raises(ValueError):
            client.cds_invoke("mendari-test.triage", message_hook(), key="")
        with pytest.raises(ValueError):
            client.cds_invoke("mendari-test.triage", message_hook(), assertion=lambda: "")
        assert len(sent) == 1


def test_zero_selected_orders_validate_refreshed_input_without_fetch_or_charge(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.server.limits import DailyCap

    client, store = served
    monkeypatch.setattr(DailyCap, "check", forbidden)
    monkeypatch.setattr(cds_hooks, "fetch", forbidden)
    request = orders(0)
    del request["prefetch"]
    initial = client.post(ORDERS_SERVICE, json=request)
    assert initial.status_code == 200 and initial.json() == {"cards": []}
    assert client.post(ORDERS_SERVICE, json=request).headers[REPLAYED] == "true"
    request["prefetch"] = {"patient": {"resourceType": "Patient", "id": "synthetic-wrong"}}
    refused = client.post(ORDERS_SERVICE, json=request)
    assert refused.status_code == 422 and "synthetic-wrong" not in refused.text
    assert decided(store) == 0 and len(rows(store)) == 1


def test_no_fetch_or_prior_work_at_the_daily_cap_for_a_new_key(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_limits import capped

    capped(monkeypatch, 0)
    app = create_app(db_path=db_target, agents_paths=[CHART_DIR.parent, order_sign(tmp_path)])
    with TestClient(app) as client, AuditStore(db_target) as store:
        request, ehr = message_ehr()
        ehr.install(monkeypatch)
        headers = {**service_key(db_target), **KEY}
        denied = client.post(HOOK, json=request, headers=headers)
        assert denied.status_code == 429 and "retry-after" in denied.headers
        assert not ehr.requests and not rows(store) and not decided(store)
        empty = client.post(ORDERS_SERVICE, json=orders(0), headers=headers)
        assert empty.status_code == 200 and empty.json() == {"cards": []}
        assert not decided(store) and rows(store)[0]["parts"] == 0


def test_an_explicit_key_does_not_need_a_hook_instance(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    body = message_hook()
    del body["hookInstance"]
    first = client.post(HOOK, json=body, headers=KEY)
    second = client.post(HOOK, json=body, headers=KEY)
    assert first.status_code == second.status_code == 200 and second.json() == first.json()
    assert second.headers[REPLAYED] == "true" and decided(store) == 1


def test_a_missing_binding_a_substituted_digest_and_a_stray_single_child_are_gone(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, store = served
    body = message_hook()
    first = client.post(HOOK, json=body)
    assert first.status_code == 200
    [original] = rows(store)
    refs = original["ids"].split()
    monkeypatch.setattr(Decision, "decide_fhir", forbidden)
    for changed in (refs[:-3], refs[:-1], [*refs[:-2], "0" * 64, refs[-1]]):
        set_row(store, "ids = ?", (" ".join(changed),))
        refused = client.post(HOOK, json=body)
        assert refused.status_code == 410 and REPLAYED not in refused.headers
    set_row(store, "ids = ?", (original["ids"],))
    with store._db.session(exclusive=False, counter=True) as db:
        db.all(
            "INSERT INTO idempotency_parts (org, principal, key_hash, part, id, state) "
            "VALUES (?, ?, ?, 0, ?, 'committed')",
            (original["org"], original["principal"], original["key_hash"], refs[0]),
        )
    assert client.post(HOOK, json=body).status_code == 410 and decided(store) == 1


def test_a_malformed_body_or_duplicate_protocol_header_has_no_effect(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    duplicate = [*KEY.items(), ("Content-Type", "application/json"), ("Content-Type", "text/plain")]
    assert client.post(HOOK, json=message_hook(), headers=duplicate).status_code == 400
    malformed = client.post(
        HOOK, content=b'{"hook":"\\ud800"}', headers={**KEY, "Content-Type": "application/json"}
    )
    assert malformed.status_code == 400 and not rows(store) and decided(store) == 0


def test_replay_preserves_the_ehr_declaration_but_checks_launch_links_again(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.chart_ehr import ChartEhr
    from tests.support.chart_fixture import SERVICE, hook
    from tests.support.fixture_records import BASE, ehr_declaration

    ehr = ChartEhr.of(SHOWCASE)
    ehr.install(monkeypatch)
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://mendari.test")
    monkeypatch.setenv("MENDARI_SMART_EHRS", f"{BASE}=default:decide")
    monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", "synthetic-app")
    monkeypatch.setenv("MENDARI_EHR_DECLARATIONS", json.dumps(ehr_declaration()))
    body = hook(SHOWCASE, fhir_server=BASE, prefetched=False)
    with TestClient(create_app(db_path=db_target)) as first:
        original = first.post(SERVICE, json=body)
        assert original.status_code == 200, original.text
        [card] = original.json()["cards"]
        assert "medications may be incomplete" in card["detail"]
        assert any(link["type"] == "smart" for link in card["links"])
        assert ehr.requests and not any(s.startswith("MedicationStatement") for s in ehr.searches())
        ehr.requests.clear()
    monkeypatch.delenv("MENDARI_SMART_CLIENT_ID")
    monkeypatch.delenv("MENDARI_EHR_DECLARATIONS")
    monkeypatch.setattr(Decision, "decide_fhir", forbidden)
    with TestClient(create_app(db_path=db_target)) as retry:
        replay = retry.post(SERVICE, json=body)
        assert replay.headers[REPLAYED] == "true" and not ehr.requests
        card["links"] = [link for link in card["links"] if link["type"] != "smart"]
        assert replay.json() == {"cards": [card]}


def test_a_refused_record_and_a_rule_outside_show_use_their_own_card_words(
    served: tuple[TestClient, AuditStore],
) -> None:
    from dataclasses import replace

    from tests.support.chart_fixture import SERVICE, hook

    client, store = served
    refused = hook(replace(SHOWCASE, id="younger-example", age=12))
    urgent = message_hook(4, "I have chest pain since this morning.")
    for route, body in ((HOOK, urgent), (SERVICE, refused)):
        first = client.post(route, json=body)
        again = client.post(route, json=body)
        assert first.status_code == 200 and len(first.json()["cards"]) == 1
        assert again.headers[REPLAYED] == "true" and again.json() == first.json()
        [card] = first.json()["cards"]
        if route == SERVICE:
            assert cds_hooks.REFUSED_DETAIL in card["detail"]
        else:
            assert card["indicator"] == "critical" and "emergency" in card["summary"].lower()
    assert decided(store) == 2 and store.verify()["ok"]


def test_profile_refusal_replays_without_resource_ids_in_reasons(db_target: str) -> None:
    from tests.support.chart_fixture import SERVICE
    from tests.test_cds_unreadable import patient_view
    from tests.test_decide_op import load

    given = [entry["resource"] for entry in load("invalid/chart.json")["entry"]]
    marker = "synthetic-finding-canary"
    next(r for r in given if r["resourceType"] == "Condition")["id"] = marker
    body = patient_view(given)
    app = create_app(db_path=db_target, agents_paths=[CHART_DIR], fhir_validation="enforce")
    with TestClient(app) as client:
        first = client.post(SERVICE, json=body, headers=KEY)
        assert first.status_code == 200, first.text
        replay = client.post(SERVICE, json=body, headers=KEY)
        assert replay.headers[REPLAYED] == "true"
        for response in (first, replay):
            [card] = response.json()["cards"]
            assert cds_hooks.REFUSED_DETAIL in card["detail"]
            task = card["suggestions"][0]["actions"][0]["resource"]
            assert marker not in json.dumps(task["note"]) + card["detail"]
        assert replay.json() == first.json()


def test_orders_replay_from_stable_targets_without_reindexing_the_chart_per_card(
    served: tuple[TestClient, AuditStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.standards.fhir import FhirAdapter

    client, _ = served
    request = orders(3)
    first = client.post(ORDERS_SERVICE, json=request)
    assert first.status_code == 200 and len(first.json()["cards"]) == 3
    monkeypatch.setattr(FhirAdapter, "index", forbidden)
    replay = client.post(ORDERS_SERVICE, json=request)
    assert replay.headers[REPLAYED] == "true" and replay.json() == first.json()
