# SPDX-License-Identifier: Apache-2.0
"""A SMART decision belongs to one actual launch. All EHRs and records are synthetic."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.core import failpoints
from mendari.core.decision import Decision
from mendari.core.idempotency import IdempotencyKeys
from mendari.errors import StoreBusy
from mendari.server.auth import ehr_id
from tests.conftest import encrypted_store
from tests.support.log_http import SMART_DECIDE, committed_to, created, integrated, salt_text
from tests.test_client_contract import kinds
from tests.test_fhir_decision_replay import REPLAYED, forbidden
from tests.test_idempotency import decided, pooled_database, rows, set_row
from tests.test_no_text_in_fhir_answers import communication
from tests.test_replay_matrix import phi_env
from tests.test_smart import (
    DECIDE_BODY,
    ISS,
    PATIENT,
    REGISTERED,
    TENANT_A,
    TENANT_B,
    TRIAGE,
    FakeEhr,
    full_launch,
    signed_site,
    tenant,
)
from tests.test_smart_sealing import SMART_COOKIE, smart_app

PATH = "/api/smart/decide"
KEY = {"Idempotency-Key": "synthetic-launch-key"}
PIN = "X-Mendari-Launch"
SALT = "Mendari-Answer-Salt"
MESSAGE = {"agent_id": TRIAGE, "focus": "Communication/synthetic-focus"}
TEXT = "Could I refill my prescription? Synthetic message."


def opened(app: TestClient, ehr: FakeEhr) -> str:
    assert full_launch(app, ehr).status_code == 302
    session = app.get("/api/smart/session").json()
    assert session["active"]
    ehr.requests.clear()
    return str(session["launch_id"])


def refused(response: Any, status: int) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/json"
    assert "detail" in response.json() and "decision" not in response.json()
    assert REPLAYED not in response.headers and "retry-after" not in response.headers


@pytest.fixture
def launched(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, FakeEhr, str]]:
    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app:
        yield app, ehr, opened(app, ehr)


def test_smart_lease_expiry_before_record_keeps_the_decision_for_an_explicit_retry(
    launched: tuple[TestClient, FakeEhr, str], db_target: str
) -> None:
    from mendari.core.db import keeping

    app, _, pin = launched
    with AuditStore(db_target) as store:
        attempts: list[str] = []

        def expire(name: str, facts: Any) -> None:
            attempts.append(name)
            with keeping():  # only the test clock advanced
                set_row(store, "lease_until = 0")

        headers = {**KEY, PIN: pin}
        with failpoints.install({"decision.record.before": expire}):
            stale = app.post(PATH, headers=headers, json=DECIDE_BODY)
        assert len(attempts) == 1
        assert stale.status_code == 503 and int(stale.headers["retry-after"]) >= 1
        assert decided(store) == 0
        [old] = rows(store)
        assert old["state"] == "reserved" and old["lease_until"] == 0
        again = app.post(PATH, headers=headers, json=DECIDE_BODY)
        assert again.status_code == 200 and again.json()["decision"]["id"] == old["ids"].split()[0]
        assert decided(store) == 1 and store.verify()["ok"]


def test_replay_for_the_same_launch_without_a_pin_returns_the_committed_view(
    launched: tuple[TestClient, FakeEhr, str],
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app, ehr, pin = launched
    salt = bytes(range(32))
    headers = {**KEY, PIN: pin, SALT: salt_text(salt)}
    with AuditStore(db_target) as store:
        first = app.post(PATH, headers=headers, json=DECIDE_BODY)
        assert first.status_code == 200 and REPLAYED not in first.headers, first.text
        sent = first.json()
        assert sent.keys() == {"decision", "task", "notice", "receipt"}
        ident = sent["decision"]["id"]
        event = created(app, ident)
        assert committed_to(SMART_DECIDE, first.content, salt) == event["payload"]["answer_sha256"]
        [row] = rows(store)
        assert row["state"] == "committed" and row["ids"].split()[0] == ident
        assert row["principal"] == "open" and row["org"] == "default"
        assert row["route"] == SMART_DECIDE and row["status"] == 200
        assert row["lease_until"] - row["created_at"] > 120_000
        assert ehr.requests
        assert all("idempotency-key" not in call.headers for call in ehr.requests)
        ehr.requests.clear()
        monkeypatch.setattr(Decision, "decide_fhir", forbidden)
        monkeypatch.setattr(AuditStore, "get", forbidden)
        monkeypatch.setattr(AuditStore, "reveal_inputs", forbidden)
        replay = app.post(PATH, headers=KEY, json=dict(reversed(DECIDE_BODY.items())))
        assert replay.status_code == 200 and replay.headers[REPLAYED] == "true", replay.text
        assert replay.headers["content-type"] == "application/json"
        actual = replay.json()
        sent["receipt"].pop("answer")
        assert actual.pop("replay") == {"complete": True, "unavailable": {}}
        assert actual == sent
        assert committed_to(SMART_DECIDE, replay.content, salt) == event["payload"]["answer_sha256"]
        integrated(db_target)
        full = app.post(PATH, headers={**headers, "Prefer": "wait=1"}, json=DECIDE_BODY)
        assert full.headers[REPLAYED] == "true"
        assert "status" not in full.json()["receipt"] and "answer" not in full.json()["receipt"]
        assert full.json()["decision"] == sent["decision"] and full.json()["task"] == sent["task"]
        assert not ehr.requests and rows(store) == [row]
        assert decided(store) == 1 and kinds(store, ident) == ["decision.created"]
        assert store.verify()["ok"]
        diagnostics = json.dumps(row) + capsys.readouterr().out
        for private in (
            app.cookies[SMART_COOKIE],
            pin,
            *KEY.values(),
            salt_text(salt),
            ISS,
            PATIENT,
            *ehr.tokens,
        ):
            assert private not in diagnostics


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("new_patient", [False, True])
def test_a_different_launch_never_recovers_a_decision_even_for_the_same_user_and_patient(
    db_target: str, monkeypatch: pytest.MonkeyPatch, signed: bool, new_patient: bool
) -> None:
    ehr = tenant(TENANT_A)
    with signed_site(db_target, monkeypatch, REGISTERED if signed else None, ehr) as app:
        pin = opened(app, ehr)
        first = app.post(PATH, headers=KEY, json=DECIDE_BODY)
        assert first.status_code == 200, first.text
        again = app.post(PATH, headers={**KEY, PIN: pin}, json=DECIDE_BODY)
        assert again.headers[REPLAYED] == "true"
        cookie = app.cookies[SMART_COOKIE]
        if new_patient:
            ehr.patient = "synthetic-another-patient"
        new = opened(app, ehr)
        assert pin != new
        for headers, status in (({PIN: pin}, 409), ({}, 422), ({PIN: new}, 422)):
            no = app.post(PATH, headers={**KEY, **headers}, json=DECIDE_BODY)
            refused(no, status)
            assert pin not in no.text and PATIENT not in no.text
        app.cookies.clear()
        app.cookies.set(SMART_COOKIE, cookie)
        refused(app.post(PATH, headers=KEY, json=DECIDE_BODY), 401)
        assert not ehr.requests
        with AuditStore(db_target) as store:
            assert decided(store) == 1
            [row] = rows(store)
            assert row["principal"] == (ehr_id(TENANT_A, "clinician-1") if signed else "open")
            assert row["org"] == ("clinic-a" if signed else "default")


@pytest.mark.parametrize("changed", ["patient", "iss", "encounter", "launch_id"])
def test_the_actual_launch_context_is_bound_even_when_the_cookie_and_user_stay_the_same(
    launched: tuple[TestClient, FakeEhr, str], db_target: str, changed: str
) -> None:
    app, ehr, _ = launched
    assert app.post(PATH, headers=KEY, json=DECIDE_BODY).status_code == 200
    cookie = app.cookies[SMART_COOKIE]
    with AuditStore(db_target) as store:
        row = store.smart_read(cookie, "session")
        assert row is not None
        data, until = row
        different = TENANT_B if changed == "iss" else "synthetic-changed"
        assert store.smart_replace(cookie, "session", {**data, changed: different}, until)
        ehr.requests.clear()
        refused(app.post(PATH, headers=KEY, json=DECIDE_BODY), 422)
        assert not ehr.requests and decided(store) == 1


@pytest.mark.parametrize("signed", [False, True])
def test_a_pin_and_a_live_session_are_checked_before_the_key_lookup(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    clock_override: Callable[..., None],
    signed: bool,
) -> None:
    ehr = tenant(TENANT_A)
    with signed_site(db_target, monkeypatch, REGISTERED if signed else None, ehr) as app:
        pin = opened(app, ehr)
        first = app.post(PATH, headers=KEY, json=DECIDE_BODY)
        assert first.status_code == 200, first.text
        ehr.requests.clear()
        monkeypatch.setattr(IdempotencyKeys, "look_up", forbidden)
        refused(app.post(PATH, headers={**KEY, PIN: "stale"}, json=DECIDE_BODY), 409)
        twice = [*KEY.items(), (PIN, pin), (PIN, "another-pin")]
        refused(app.post(PATH, headers=twice, json=DECIDE_BODY), 400)
        clock_override(utc=lambda: datetime.now(UTC) + timedelta(hours=2))
        refused(app.post(PATH, headers=KEY, json=DECIDE_BODY), 401)
        assert not ehr.requests


def test_a_changed_registration_or_bearer_never_reaches_the_key(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ehr = tenant(TENANT_A)
    with signed_site(db_target, monkeypatch, REGISTERED, ehr) as app:
        pin = opened(app, ehr)
        headers = {**KEY, PIN: pin}
        first = app.post(PATH, headers=headers, json=DECIDE_BODY)
        assert first.status_code == 200, first.text
        cookies = dict(app.cookies)
        ehr.requests.clear()
        monkeypatch.setattr(IdempotencyKeys, "look_up", forbidden)
        with encrypted_store(db_target) as store:
            key = store.create_api_key(
                name="synthetic", role="service", org="clinic-a", created_by="synthetic"
            )
        refused(
            app.post(
                PATH, headers={**headers, "Authorization": f"Bearer {key['key']}"}, json=DECIDE_BODY
            ),
            403,
        )
        for registration, status in (
            (f"{TENANT_A}=clinic-a:view", 403),
            (f"{TENANT_B}=clinic-b:decide", 401),
        ):
            with signed_site(db_target, monkeypatch, registration, ehr) as now:
                now.cookies.update(cookies)
                refused(now.post(PATH, headers=headers, json=DECIDE_BODY), status)
        assert not ehr.requests


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("stale_miss", [False, True])
def test_logout_during_the_guard_lookup_cannot_leave_a_cached_launch_authorized(
    db_target: str, monkeypatch: pytest.MonkeyPatch, signed: bool, stale_miss: bool
) -> None:
    ehr = tenant(TENANT_A)
    with (
        signed_site(db_target, monkeypatch, REGISTERED if signed else None, ehr) as app,
        AuditStore(db_target) as store,
    ):
        opened(app, ehr)
        first = app.post(PATH, headers=KEY, json=DECIDE_BODY)
        assert first.status_code == 200, first.text
        cookie = app.cookies[SMART_COOKIE]
        ehr.requests.clear()
        lookup = IdempotencyKeys.look_up

        def logout(*args: Any, **kwargs: Any) -> Any:
            found = lookup(*args, **kwargs)
            store.smart_delete(cookie, "session")
            return None if stale_miss else found

        monkeypatch.setattr(IdempotencyKeys, "look_up", logout)
        monkeypatch.setattr(AuditStore, "replay_decision", forbidden)
        refused(app.post(PATH, headers=KEY, json=DECIDE_BODY), 401)
        assert not ehr.requests and decided(store) == 1


def test_a_live_owner_then_a_winner_then_logout_before_the_old_owner_settles(
    launched: tuple[TestClient, FakeEhr, str], db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, ehr, _ = launched
    waiting, resume = threading.Event(), threading.Event()
    record = AuditStore.record

    def pause(self: AuditStore, *args: Any, **kwargs: Any) -> str:
        if not waiting.is_set():
            waiting.set()
            assert resume.wait(30)
        return record(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "record", pause)
    with AuditStore(db_target) as store, ThreadPoolExecutor(max_workers=1) as thread:
        old = thread.submit(app.post, PATH, headers=KEY, json=DECIDE_BODY)
        try:
            assert waiting.wait(30)
            [reserved] = rows(store)
            assert reserved["state"] == "reserved"
            ehr.requests.clear()
            busy = app.post(PATH, headers=KEY, json=DECIDE_BODY)
            assert busy.status_code == 409 and 1 <= int(busy.headers["retry-after"]) <= 30
            assert not ehr.requests
            set_row(store, "lease_until = 0")
            winner = app.post(PATH, headers=KEY, json=DECIDE_BODY)
            assert winner.status_code == 200 and REPLAYED not in winner.headers
            assert winner.json()["decision"]["id"] == reserved["ids"].split()[0]
            assert app.post("/api/smart/logout").status_code == 204
            ehr.requests.clear()
        finally:
            resume.set()
        refused(old.result(timeout=30), 401)
        assert not ehr.requests and decided(store) == 1 and store.verify()["ok"]


def test_protocol_refusals_never_drive_a_new_request_or_echo_context(
    launched: tuple[TestClient, FakeEhr, str], db_target: str
) -> None:
    app, ehr, pin = launched
    first = app.post(PATH, headers=KEY, json=DECIDE_BODY)
    assert first.status_code == 200, first.text
    ehr.requests.clear()
    for headers, status in (
        ({"Idempotency-Key": '"secret-"key"'}, 400),
        ([*KEY.items(), *KEY.items()], 400),
        ({**KEY, SALT: "synthetic-bad-salt"}, 400),
        ([*KEY.items(), (SALT, salt_text(bytes(range(32)))), (SALT, "secret")], 400),
        ({**KEY, PIN: "stale-pin"}, 409),
        ({**KEY, "X-Mendari-After": "secret"}, 422),
        ({**KEY, "X-Mendari-Shadow": "1"}, 422),
        ({**KEY, "content-type": "text/plain"}, 422),
    ):
        answer = app.post(PATH, headers=headers, json=DECIDE_BODY)
        refused(answer, status)
        assert not any(
            value in answer.text for value in ("secret", pin, "stale-pin", "bad-salt", PATIENT)
        )
    for body in ({**DECIDE_BODY, "focus": "Patient/secret"}, {**DECIDE_BODY, "agent_id": TRIAGE}):
        refused(app.post(PATH, headers=KEY, json=body), 422)
    assert not ehr.requests
    other = app.post(PATH, headers={"Idempotency-Key": "other"}, json=DECIDE_BODY)
    assert other.status_code == 200 and REPLAYED not in other.headers and ehr.requests
    assert other.json()["decision"]["id"] != first.json()["decision"]["id"]
    with AuditStore(db_target) as store:
        assert decided(store) == len(rows(store)) == 2


@pytest.mark.parametrize("mode", ["off", "hash", "encrypt"])
@pytest.mark.parametrize("base", ["", ISS, "https://synthetic-elsewhere.test"])
def test_only_provable_task_references_return_after_review(
    db_target: str, monkeypatch: pytest.MonkeyPatch, mode: str, base: str
) -> None:
    phi_env(monkeypatch, mode)
    monkeypatch.setenv("MENDARI_FHIR_VALIDATION", "off")
    ehr = FakeEhr()
    focus = communication(TEXT, rid="synthetic-focus", patient=PATIENT)
    if base:
        focus["subject"]["reference"] = f"{base}/Patient/{PATIENT}"
    ehr.resources.append(focus)
    with smart_app(db_target, ehr, monkeypatch) as app, AuditStore(db_target) as store:
        opened(app, ehr)
        first = app.post(PATH, headers=KEY, json=MESSAGE)
        assert first.status_code == 200, first.text
        original = first.json()
        ident = original["decision"]["id"]
        assert original["task"]["focus"] == {"reference": MESSAGE["focus"]}
        assert original["task"]["for"] == focus["subject"]
        store.resolve_review(ident, final_label="nurse", reviewer="synthetic")
        before = kinds(store, ident)
        ehr.requests.clear()
        replay = app.post(PATH, headers=KEY, json=MESSAGE)
        assert replay.status_code == 200 and replay.headers[REPLAYED] == "true", replay.text
        kept = replay.json()
        assert kept["decision"]["id"] == ident and kept["notice"] == original["notice"]
        if base in ("", ISS):
            assert kept["task"] == original["task"]
        else:
            assert "task" not in kept and kept["replay"]["unavailable"]["task"] == "not_kept"
            assert base not in replay.text
        if mode != "off":
            assert TEXT not in replay.text
            assert all(not answer["evidence"] for answer in kept["decision"]["answers"].values())
        assert not ehr.requests and kinds(store, ident) == before
        assert "input.read" not in before
        for marker in (TEXT, ISS, PATIENT, "synthetic-focus", "synthetic-elsewhere"):
            assert marker not in json.dumps(rows(store))
        if mode == "encrypt":
            store.erase_input(ident, erased_by="synthetic", reason="request")
            refused(app.post(PATH, headers=KEY, json=MESSAGE), 410)
            assert not ehr.requests
        assert decided(store) == 1 and store.verify()["ok"]


def interrupted(app: TestClient, body: dict[str, str]) -> None:
    with failpoints.install({"decision.record.before": failpoints.fail(lambda: StoreBusy("lock"))}):
        answer = app.post(PATH, headers=KEY, json=body)
    assert answer.status_code == 503 and answer.headers["retry-after"], answer.text


def test_a_changed_ehr_record_on_takeover_never_reuses_the_upstream_key(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.providers.agent import AgentProvider
    from tests.conftest import calm_agent

    providers = calm_agent(monkeypatch)
    ehr = FakeEhr()
    focus = communication(TEXT, rid="synthetic-focus", patient=PATIENT)
    ehr.resources.append(focus)
    sent: list[tuple[str, bytes]] = []
    post = httpx.Client.send

    def tracked(self: httpx.Client, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.headers.get("idempotency-key", "").startswith("mendari-up1-"):
            sent.append((request.headers["idempotency-key"], request.content))
        return post(self, request, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", tracked)
    with (
        smart_app(db_target, ehr, monkeypatch, default_providers={TRIAGE: providers}) as app,
        AuditStore(db_target) as store,
    ):
        opened(app, ehr)
        interrupted(app, MESSAGE)
        [prior] = rows(store)
        assert prior["state"] == "released" and sent and decided(store) == 0
        one = list(sent)
        focus["payload"][0]["contentString"] = "Different synthetic input"
        refused(app.post(PATH, headers=KEY, json=MESSAGE), 409)
        assert sent == one and decided(store) == 0 and rows(store)[0]["ids"] == prior["ids"]
        focus["payload"][0]["contentString"] = TEXT
        win = app.post(PATH, headers=KEY, json=MESSAGE)
        assert win.status_code == 200 and win.json()["decision"]["id"] == prior["ids"].split()[0]
        assert sent == one * 2
        usage = store.usage_ledger()
        ehr.requests.clear()
        monkeypatch.setattr(AgentProvider, "live", forbidden)
        reply = app.post(PATH, headers=KEY, json=MESSAGE)
        assert (
            reply.headers[REPLAYED] == "true" and reply.json()["decision"] == win.json()["decision"]
        )
        assert not ehr.requests and sent == one * 2 and store.usage_ledger() == usage
        assert decided(store) == 1 and store.verify()["ok"]


def test_same_millisecond_connection_replacement_on_smart_takeover(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.connections import ConnectionStore
    from tests.conftest import CALM_URL, calm_agent, encrypt_mode

    providers = calm_agent(monkeypatch)
    encrypt_mode(monkeypatch)
    monkeypatch.setenv("MENDARI_PROVIDER_ALLOWED_ORIGINS", "https://agent.test")
    monkeypatch.setattr("mendari.core.connections._now", lambda: "2026-10-18T16:00:00.456+00:00")
    ehr = FakeEhr()
    ehr.resources.append(communication(TEXT, rid="synthetic-focus", patient=PATIENT))
    sent: list[str] = []
    original = httpx.Client.send

    def tracked(self: httpx.Client, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if str(request.url) == CALM_URL:
            sent.append(request.headers["idempotency-key"])
        return original(self, request, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", tracked)
    with (
        smart_app(db_target, ehr, monkeypatch, default_providers={TRIAGE: providers}) as app,
        encrypted_store(db_target) as store,
    ):
        service = ConnectionStore(store)
        opened(app, ehr)
        first = service.set("default", TRIAGE, endpoint=CALM_URL, token="synthetic-a", by="test")
        interrupted(app, MESSAGE)
        before = sent.copy()
        assert before and decided(store) == 0
        other = service.set("default", TRIAGE, endpoint=CALM_URL, token="synthetic-b", by="test")
        assert first == other
        refused(app.post(PATH, headers=KEY, json=MESSAGE), 409)
        assert sent == before and decided(store) == 0 and store.verify()["ok"]


def test_an_ehr_401_ends_the_launch_and_cannot_become_a_replay(
    launched: tuple[TestClient, FakeEhr, str], db_target: str
) -> None:
    app, ehr, _ = launched
    assert app.post(PATH, headers=KEY, json=DECIDE_BODY).status_code == 200
    ehr.tokens.clear()
    refused(app.post(PATH, headers={"Idempotency-Key": "other"}, json=DECIDE_BODY), 401)
    ehr.requests.clear()
    refused(app.post(PATH, headers=KEY, json=DECIDE_BODY), 401)
    assert not ehr.requests
    with AuditStore(db_target) as store:
        assert decided(store) == 1
        assert sorted(row["state"] for row in rows(store)) == ["committed", "released"]


def test_a_busy_smart_lookup_sheds_before_any_work(
    launched: tuple[TestClient, FakeEhr, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, ehr, _ = launched

    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("connection")

    monkeypatch.setattr(IdempotencyKeys, "look_up", busy)
    response = app.post(PATH, headers=KEY, json=DECIDE_BODY)
    assert response.status_code == 503 and response.headers["retry-after"]
    assert not ehr.requests


def test_pooled_launch_recovery_rebuilds_the_proposal_without_an_ehr_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ehr = FakeEhr()
    with pooled_database() as db, smart_app(db, ehr, monkeypatch) as app, AuditStore(db) as store:
        opened(app, ehr)
        interrupted(app, DECIDE_BODY)
        [before] = rows(store)
        first = app.post(PATH, headers=KEY, json=DECIDE_BODY)
        assert (
            first.status_code == 200 and first.json()["decision"]["id"] == before["ids"].split()[0]
        )
        ehr.requests.clear()
        second = app.post(PATH, headers=KEY, json=DECIDE_BODY)
        assert second.headers[REPLAYED] == "true" and second.json()["task"] == first.json()["task"]
        assert decided(store) == 1 and not ehr.requests and store.verify()["ok"]
