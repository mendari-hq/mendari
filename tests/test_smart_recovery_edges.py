# SPDX-License-Identifier: Apache-2.0
"""SMART failure boundaries with synthetic, entirely local EHR and provider transports."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import AuditStore
from mendari.core import idempotency
from mendari.core.idempotency import IdempotencyKeys
from mendari.core.turns import Turn
from mendari.providers import RulesProvider, deadline
from mendari.providers.agent import AgentProvider
from mendari.retrying import READ_WITHIN
from mendari.standards import smart
from tests.conftest import CHART_DIR, encrypted_store
from tests.test_fhir_decision_replay import REPLAYED, forbidden
from tests.test_idempotency import decided, rows, set_row
from tests.test_log_answer_commitment import tokens_on
from tests.test_no_text_in_fhir_answers import DEMO, MARK, MESSAGES, communication, marked_agents
from tests.test_replay_matrix import phi_env
from tests.test_smart import (
    DECIDE_BODY,
    PATIENT,
    REGISTERED,
    TENANT_A,
    TENANT_B,
    FakeEhr,
    signed_site,
    tenant,
)
from tests.test_smart_decision_replay import (
    KEY,
    MESSAGE,
    PATH,
    PIN,
    TEXT,
    interrupted,
    opened,
    refused,
)
from tests.test_smart_sealing import SMART_COOKIE, smart_app


@pytest.mark.parametrize("mode", ["off", "hash", "encrypt"])
def test_the_smart_answer_never_acquires_a_draft_secret_or_release(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    phi_env(monkeypatch, mode)
    tokens_on(monkeypatch)
    ehr = FakeEhr()
    body = MESSAGES["HUMAN_REVIEW"]
    ehr.resources.append(communication(body, "synthetic-focus", PATIENT))
    agents = [CHART_DIR, marked_agents(tmp_path / "agents")]
    with smart_app(db_target, ehr, monkeypatch, agents_paths=agents, fhir_validation="off") as app:
        opened(app, ehr)
        ask = {**MESSAGE, "agent_id": DEMO}
        first = app.post(PATH, json=ask, headers=KEY)
        assert first.status_code == 200, first.text
        ehr.requests.clear()
        again = app.post(PATH, json=ask, headers=KEY)
        assert again.headers[REPLAYED] == "true" and not ehr.requests
        for marker in (MARK, '"release":', '"outputs"', body):
            assert marker not in first.text + again.text
        kept = again.json()
        assert kept["decision"]["written"] == {"acknowledgement": {"state": "held"}}
        if mode == "off":
            assert kept["decision"] == first.json()["decision"] and kept["replay"]["complete"]
        else:
            why = "sealed" if mode == "encrypt" else "not_kept"
            assert kept["replay"]["unavailable"] == {
                "decision.actions.arguments": why,
                "decision.evidence": why,
            }
            assert all(a["arguments"] == {} for a in kept["decision"]["actions"])


def test_same_key_is_scoped_to_the_registered_user_and_replay_spends_no_daily_unit(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", "1")
    a, b = tenant(TENANT_A), tenant(TENANT_B)
    with (
        signed_site(db_target, monkeypatch, REGISTERED, a, b) as app,
        encrypted_store(db_target) as store,
    ):
        identities = set()
        for ehr, user in ((a, "one"), (a, "two"), (b, "one")):
            ehr.claims = {"sub": user}
            pin = opened(app, ehr)
            headers = {**KEY, PIN: pin}
            first = app.post(PATH, json=DECIDE_BODY, headers=headers)
            assert first.status_code == 200 and REPLAYED not in first.headers, first.text
            ident = first.json()["decision"]["id"]
            identities.add(ident)
            ehr.requests.clear()
            again = app.post(PATH, json=DECIDE_BODY, headers=headers)
            assert again.headers[REPLAYED] == "true" and again.json()["decision"]["id"] == ident
            capped = app.post(PATH, json=DECIDE_BODY, headers={"Idempotency-Key": "new"})
            assert capped.status_code == 429 and not ehr.requests
        assert len(identities) == len(rows(store)) == decided(store) == 3
        assert {r["org"] for r in rows(store)} == {"clinic-a", "clinic-b"}
        assert store.verify()["ok"]


@pytest.mark.parametrize("change", ["level", "patient", "session"])
def test_registration_and_session_are_still_checked_when_the_key_read_finishes(
    db_target: str, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    ehr = tenant(TENANT_A)
    with (
        signed_site(db_target, monkeypatch, REGISTERED, ehr) as app,
        encrypted_store(db_target) as store,
    ):
        opened(app, ehr)
        assert app.post(PATH, json=DECIDE_BODY, headers=KEY).status_code == 200
        cookie = app.cookies[SMART_COOKIE]
        session = store.smart_read(cookie, "session")
        assert session
        data, until = session
        ehr.requests.clear()
        lookup = IdempotencyKeys.look_up
        registration = smart.registration

        def changed(*args: Any, **kwargs: Any) -> Any:
            row = lookup(*args, **kwargs)
            if change == "level":

                def view_only(*args: Any) -> smart.Registration:
                    found = registration(*args)
                    assert found is not None
                    return replace(found, level="view")

                monkeypatch.setattr(smart, "registration", view_only)
            else:
                changed = (
                    {"patient": "another"} if change == "patient" else {"launch_id": "another"}
                )
                assert store.smart_replace(cookie, "session", {**data, **changed}, until)
            return row

        monkeypatch.setattr(IdempotencyKeys, "look_up", changed)
        monkeypatch.setattr(AuditStore, "replay_decision", forbidden)
        refused(app.post(PATH, json=DECIDE_BODY, headers=KEY), 403 if change == "level" else 409)
        assert not ehr.requests


def test_logout_during_ehr_access_prevents_a_decision_and_retains_the_reservation(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app, AuditStore(db_target) as store:
        opened(app, ehr)
        cookie = app.cookies[SMART_COOKIE]
        first = ehr.fhir

        def ended(request: httpx.Request) -> httpx.Response:
            claim = idempotency.claimed("decision")
            assert claim is not None
            [row] = rows(store)
            assert row["state"] == "reserved" and row["ids"] == claim.ids[0]
            assert row["fingerprint"] == claim.fingerprint and PATH in row["route"]
            if len(ehr.requests) == 1:
                store.smart_delete(cookie, "session")
            return first(request)

        monkeypatch.setattr(ehr, "fhir", ended)
        monkeypatch.setattr(RulesProvider, "answer", forbidden)
        refused(app.post(PATH, json=DECIDE_BODY, headers=KEY), 401)
        assert decided(store) == 0
        [released] = rows(store)
        assert released["state"] == "released"
        opened(app, ehr)
        refused(app.post(PATH, json=DECIDE_BODY, headers=KEY), 422)
        assert not ehr.requests


def test_a_session_lost_while_taking_over_forbids_the_first_ehr_read(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app, AuditStore(db_target) as store:
        opened(app, ehr)
        interrupted(app, DECIDE_BODY)
        ehr.requests.clear()
        take = IdempotencyKeys.take_over

        def after(*args: Any, **kwargs: Any) -> Any:
            owner = take(*args, **kwargs)
            assert owner is not None
            store.smart_delete(app.cookies[SMART_COOKIE], "session")
            return owner

        monkeypatch.setattr(IdempotencyKeys, "take_over", after)
        refused(app.post(PATH, json=DECIDE_BODY, headers=KEY), 401)
        assert not ehr.requests and decided(store) == 0
        assert rows(store)[0]["state"] == "released"


def test_the_focus_and_prefetch_share_one_remote_deadline(
    db_target: str, monkeypatch: pytest.MonkeyPatch, clock_override: Callable[..., None]
) -> None:
    monkeypatch.setenv("MENDARI_DECISION_DEADLINE_S", "10")
    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app:
        opened(app, ehr)
        now = 100.0
        clock_override(monotonic=lambda: now)
        reads: list[float] = []
        original = ehr.fhir

        def slow(request: httpx.Request) -> httpx.Response:
            nonlocal now
            reads.append(request.extensions[READ_WITHIN])
            now += 6
            return original(request)

        monkeypatch.setattr(ehr, "fhir", slow)
        first = app.post(PATH, json=DECIDE_BODY, headers=KEY)
        assert first.status_code == 200, first.text
        assert reads == [10, 4]
        assert first.json()["decision"]["outcome"] == "ABSTAIN"
        replay = app.post(PATH, json=DECIDE_BODY, headers=KEY)
        assert replay.headers[REPLAYED] == "true" and reads == [10, 4]
        assert replay.json()["task"] == first.json()["task"]


def test_a_wait_for_a_turn_after_an_ehr_read_is_not_taken_from_a_keyed_decision(
    db_target: str, monkeypatch: pytest.MonkeyPatch, clock_override: Callable[..., None]
) -> None:
    """The deadline of a keyed decision is fixed as its key is reserved, before the EHR's reads:
    the 3 s waited for a turn after each read are not its providers' (`core/turns.py`)."""
    monkeypatch.setenv("MENDARI_DECISION_DEADLINE_S", "10")
    monkeypatch.setenv("MENDARI_DECISIONS_AT_WORK", "1")
    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app:
        opened(app, ehr)
        now = 100.0
        clock_override(monotonic=lambda: now)
        turns = app.app.state.turns  # type: ignore[attr-defined]
        others: list[Turn] = []
        reads: list[str] = []
        left: list[float | None] = []
        original, answer = ehr.fhir, AgentProvider.answer

        def slow(request: httpx.Request) -> httpx.Response:
            nonlocal now
            now += 1
            reads.append(request.url.path)
            if not others:  # the decision is out, and another piece takes the one place
                others.append(asyncio.run(turns.start("another")))
            return original(request)

        def ran_out(_: Turn) -> float:
            nonlocal now
            now += 3
            return 0.0

        def timed(self: AgentProvider, inputs: Any) -> Any:
            left.append(deadline.remaining())
            return answer(self, inputs)

        monkeypatch.setattr(ehr, "fhir", slow)
        monkeypatch.setattr(turns, "_patience", ran_out)
        monkeypatch.setattr(AgentProvider, "answer", timed)
        first = app.post(PATH, json=DECIDE_BODY, headers=KEY)
        assert first.status_code == 200, first.text
        assert len(reads) > 1 and now == 100 + 4 * len(reads)
        assert left and set(left) == {10 - len(reads)}
        others[0].end()


@pytest.mark.parametrize("mismatch", ["patient", "resourceType", "id"])
def test_a_different_resource_cannot_be_decided_under_the_requested_focus(
    db_target: str, monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    ehr = FakeEhr()
    focus = communication(TEXT, "synthetic-focus", PATIENT)
    if mismatch == "patient":
        focus["subject"]["reference"] = "Patient/another"
    else:
        focus[mismatch] = "ServiceRequest" if mismatch == "resourceType" else "another"
    with smart_app(db_target, ehr, monkeypatch) as app, AuditStore(db_target) as store:
        opened(app, ehr)
        monkeypatch.setattr(ehr, "fhir", lambda request: httpx.Response(200, json=focus))
        refused(app.post(PATH, json=MESSAGE, headers=KEY), 403 if mismatch == "patient" else 422)
        assert decided(store) == 0 and len(ehr.requests) == 1


def test_a_broken_reference_and_a_late_body_fail_with_plain_json(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_MAX_BODY_BYTES", "65536")
    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app, AuditStore(db_target) as store:
        opened(app, ehr)
        a = app.post(PATH, headers=KEY, json=DECIDE_BODY)
        assert a.status_code == 200
        ehr.requests.clear()
        set_row(store, "result_kind = 'fhir/1/0/0'")
        refused(app.post(PATH, headers=KEY, json=DECIDE_BODY), 410)
        headers = {**KEY, "content-type": "application/json"}
        huge = iter([json.dumps({**DECIDE_BODY, "ignored": "x" * 70000}).encode()])
        refused(app.post(PATH, headers=headers, content=huge), 413)
        assert not ehr.requests and decided(store) == 1


@pytest.mark.parametrize("replay", [False, True])
def test_logout_while_building_an_answer_withholds_the_result_without_undoing_the_commit(
    db_target: str, monkeypatch: pytest.MonkeyPatch, replay: bool
) -> None:
    from mendari.server.log_routes import LogAnswers

    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app, AuditStore(db_target) as store:
        opened(app, ehr)
        cookie = app.cookies[SMART_COOKIE]
        if replay:
            assert app.post(PATH, json=DECIDE_BODY, headers=KEY).status_code == 200
            ehr.requests.clear()
            original = AuditStore.replay_decision

            def revoked(*args: Any, **kwargs: Any) -> Any:
                recovered = original(*args, **kwargs)
                store.smart_delete(cookie, "session")
                return recovered

            monkeypatch.setattr(AuditStore, "replay_decision", revoked)
        else:
            receipt = LogAnswers.receipt_member

            async def ended(*args: Any, **kwargs: Any) -> Any:
                member = await receipt(*args, **kwargs)
                store.smart_delete(cookie, "session")
                return member

            monkeypatch.setattr(LogAnswers, "receipt_member", ended)
        response = app.post(PATH, json=DECIDE_BODY, headers=KEY)
        refused(response, 401)
        assert "receipt" not in response.text and PATIENT not in response.text
        assert bool(ehr.requests) != replay
        assert decided(store) == 1 and rows(store)[0]["state"] == "committed"
        assert store.verify()["ok"]


def test_smart_recovery_uses_the_public_notice_seen_by_the_original_caller(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari import notices
    from mendari.server import fhir_replay

    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app:
        opened(app, ehr)
        first = app.post(PATH, json=DECIDE_BODY, headers=KEY)
        assert first.status_code == 200
        original = first.json()["notice"]
        ehr.requests.clear()
        # A new deployment has another public notice and still knows the old version.
        monkeypatch.setattr(notices, "VERSION", "2")
        monkeypatch.setattr(notices, "NOTICE", "synthetic updated notice")
        monkeypatch.setattr(fhir_replay, "NOTICE", {"notice": notices.notice()})
        replay = app.post(PATH, json=DECIDE_BODY, headers=KEY)
        assert replay.headers[REPLAYED] == "true"
        assert replay.json()["notice"] == original
        monkeypatch.delitem(notices.VERSIONS, original["version"])
        refused(app.post(PATH, json=DECIDE_BODY, headers=KEY), 410)
        assert not ehr.requests


def test_a_nonmatching_focus_filter_never_manufactures_a_task_target(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.chart_fixture import ORDERS_ID, order_sign
    from tests.test_smart_launch import _lab_order

    ehr = FakeEhr()
    ehr.resources.append(_lab_order("other-kind", f"Patient/{PATIENT}"))
    agent = order_sign(tmp_path, {"resources": {"ServiceRequest": {"required": False}}})
    body = {"agent_id": ORDERS_ID, "focus": "ServiceRequest/other-kind"}
    with smart_app(db_target, ehr, monkeypatch, agents_paths=[CHART_DIR, agent]) as app:
        opened(app, ehr)
        first = app.post(PATH, json=body, headers=KEY)
        assert first.status_code == 200 and "focus" not in first.json()["task"], first.text
        ehr.requests.clear()
        again = app.post(PATH, json=body, headers=KEY)
        assert again.headers[REPLAYED] == "true" and not ehr.requests
        assert (
            "task" not in again.json()
            and again.json()["replay"]["unavailable"]["task"] == "not_kept"
        )


def test_a_crashed_instance_leaves_the_same_launch_and_id_for_recovery_after_restart(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The actual reservation survives a crash. Never rely on a cleanup callback."""
    from mendari.core import failpoints
    from tests.conftest import TRIAGE_DIR

    ehr = FakeEhr()
    with AuditStore(db_target) as store:
        # The simulated process death also cancels a lifespan portal. Give the
        # first instance a separate portal per call, as in test_retry_contract.
        with closing(smart_app(db_target, ehr, monkeypatch)) as first:
            pin = opened(first, ehr)
            cookies = dict(first.cookies)
            headers = {**KEY, PIN: pin}
            with (
                failpoints.install({"decision.record.before": failpoints.crash()}),
                pytest.raises(failpoints.Crash),
            ):
                first.post(PATH, json=DECIDE_BODY, headers=headers)
        [old] = rows(store)
        assert old["state"] == "reserved" and decided(store) == 0
        ehr.requests.clear()
        with smart_app(db_target, ehr, monkeypatch) as second:
            second.cookies.update(cookies)
            held = second.post(PATH, json=DECIDE_BODY, headers=headers)
            assert held.status_code == 409 and held.headers["retry-after"] and not ehr.requests
            set_row(store, "lease_until = 0")
            won = second.post(PATH, json=DECIDE_BODY, headers=headers)
            assert won.status_code == 200 and REPLAYED not in won.headers
            ident = won.json()["decision"]["id"]
            assert ident == old["ids"].split()[0] and ehr.requests
        [new] = rows(store)
        assert new["state"] == "committed" and new["generation"] == 1
        assert new["ids"] == old["ids"] and new["claim"] != old["claim"]
        ehr.requests.clear()
        # A later instance has no copy of the original agent. The recorded
        # decision remains recoverable, but today's agent cannot word its Task.
        with smart_app(db_target, ehr, monkeypatch, agents_paths=[TRIAGE_DIR]) as third:
            third.cookies.update(cookies)
            answer = third.post(PATH, json=DECIDE_BODY, headers=headers)
            assert answer.headers[REPLAYED] == "true" and answer.json()["decision"]["id"] == ident
            assert (
                "task" not in answer.json()
                and answer.json()["replay"]["unavailable"]["task"] == "not_kept"
            )
            assert not ehr.requests and decided(store) == 1 and store.verify()["ok"]
