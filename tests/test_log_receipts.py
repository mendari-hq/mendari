# SPDX-License-Identifier: Apache-2.0
"""A receipt with each decision (ADR-0039, point 5; docs/spec/log.md sections 9.1 and 9.2).

The routes that answer a decision are listed, and exactly the three plain-JSON ones carry a member
`receipt`: pending at first, full once a head covers the leaf, the full one naming the pending
one's event. `Prefer: wait` gives the full one when a head comes within the wait, which the
integrator's own batch brings, never an integration in the request; `202` before. An event of the
decision other than its `decision.created` (an E4 effect receipt's) is proved by `?event=`.
`POST /fhir/$decide` and CDS Hooks carry none, and their callers fetch one. Who may fetch: whoever
reads the decision's audit record, its organization's.

The integrator is driven here a turn at a time (`Integrator.turn`); the server's thread is the
next part's, and the seam it uses is the app's `log_signal`. Every agent and message is
synthetic."""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import Decision, log_format
from mendari.cli import main
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.log.integrator import Integrator
from mendari.server.app import create_app
from mendari.server.auth import permission_for
from mendari.server.shared import DECIDES
from tests.conftest import encrypt_mode, message
from tests.support.log_http import (
    ACTIONS,
    CHART,
    DECIDE,
    KEY,
    REFILL,
    created,
    integrated,
    minis,
    receipt_bytes,
)
from tests.support.log_tables import trusted
from tests.support.platform import COMMUNICATION, PATIENT
from tests.support.released import downgrade
from tests.test_decide_op import TRIAGE, load, parameters
from tests.test_effect_receipts import named, receipt, start

HOOK = "/cds-services/mendari-test.triage"


@pytest.fixture
def client(tmp_path: Path, db_target: str) -> Iterator[TestClient]:
    with TestClient(create_app(db_path=db_target, agents_paths=minis(tmp_path))) as opened:
        yield opened


def decided(client: TestClient, **headers: str) -> tuple[dict[str, Any], bytes]:
    answered = client.post(f"/api/agents/{ACTIONS}/decide", json=message(REFILL), headers=headers)
    assert answered.status_code == 200, answered.text
    document: dict[str, Any] = answered.json()
    return document, answered.content


def hook_body() -> dict[str, Any]:
    refill = {**COMMUNICATION, "payload": [{"contentString": "Can you send a refill?"}]}
    return {
        "hook": "mendari-message-received",
        "hookInstance": "c0a8f2e4-6d1b-4a57-9b3e-1f2d3c4b5a69",
        "context": {"communicationId": "msg-1", "patientId": "pat-1"},
        "prefetch": {"communication": refill, "patient": PATIENT},
    }


# -- which answers carry one ----------------------------------------------------------------------


def test_the_routes_that_answer_a_decision_are_listed_and_three_carry_a_receipt(
    client: TestClient,
) -> None:
    mounted = {
        (method, route.path)
        for route in client.app.router.routes  # type: ignore[attr-defined]
        for method in getattr(route, "methods", ())
    }
    answering = {f"{method} {path}" for method, path in DECIDES}
    assert set(DECIDES) <= mounted
    assert set(log_format.ROUTES) <= answering
    assert answering - set(log_format.ROUTES) == {
        "POST /fhir/$decide",
        "POST /cds-services/{service_id}",
    }
    document, _ = decided(client)
    assert document["receipt"]["status"] == "pending"
    fhir = client.post(f"/api/agents/{CHART}/fhir/decide", json=_chart())
    assert fhir.status_code == 200 and fhir.json()["receipt"]["status"] == "pending"


def _chart() -> dict[str, Any]:
    from tests.support.fixture_records import us_core_chart

    return us_core_chart()


def test_the_decide_operation_and_cds_hooks_carry_none_and_their_callers_fetch_one(
    tmp_path: Path, db_target: str
) -> None:
    app = create_app(db_path=db_target, providers={"screen": "agent"})
    with TestClient(app) as client, AuditStore(db_target) as store:
        operation = client.post("/fhir/$decide", json=parameters(TRIAGE, load("triage.json")))
        assert operation.status_code == 200, operation.text
        hooked = client.post(HOOK, json=hook_body())
        assert hooked.status_code == 200, hooked.text
        for answered in (operation, hooked):
            assert b'"receipt"' not in answered.content and "receipt" not in answered.json()
        ids = [row["id"] for row in store.query(limit=10)]
        assert len(ids) == 2
        for decision_id in ids:
            waiting = client.get(f"/api/log/receipts/{decision_id}")
            assert waiting.status_code == 202 and "answer" not in waiting.json()
        integrated(db_target)
        entry = trusted(db_target, KEY)
        for decision_id in ids:
            full = client.get(f"/api/log/receipts/{decision_id}")
            assert full.status_code == 200, full.text
            proved = log_format.verify_receipt(full.content, entry)
            assert proved.leaf.subject == decision_id
            assert proved.leaf.kind == log_format.DECISION_CREATED
            assert proved.payload is not None and "answer_sha256" in proved.payload


# -- pending, then full ---------------------------------------------------------------------------


def test_a_receipt_is_pending_then_full_and_the_full_one_names_the_pending_one_s_event(
    client: TestClient, db_target: str
) -> None:
    document, body = decided(client)
    pending = document["receipt"]
    assert set(pending) == {"format", "status", "origin", "subject", "event_hash", "answer", "url"}
    assert pending["subject"] == document["id"]
    assert pending["event_hash"] == created(client, document["id"])["hash"]
    waiting = client.get(pending["url"])
    assert waiting.status_code == 202
    assert waiting.json() == {k: v for k, v in pending.items() if k != "answer"}
    integrated(db_target)
    full = client.get(pending["url"])
    assert full.status_code == 200, full.text
    assert set(full.json()) == {"format", "origin", "index", "leaf", "proof", "head", "event"}
    assert len(full.content) <= log_format.MAX_RECEIPT_BYTES
    entry = trusted(db_target, KEY)
    proved = log_format.verify_receipt(
        full.content,
        entry,
        pending=receipt_bytes(pending),
        answer=log_format.Answer(DECIDE, body),
    )
    assert (proved.leaf.subject, proved.leaf.event_hash) == (document["id"], pending["event_hash"])
    assert proved.leaf.org == "default"
    # A receipt that names another event than the one the caller kept is refused.
    other, _ = decided(client)
    with pytest.raises(log_format.LogRefused) as refused:
        log_format.verify_receipt(full.content, entry, pending=receipt_bytes(other["receipt"]))
    assert refused.value.code == log_format.EVENT_HASH
    # Its head is the newest one the log serves, and its keys are the ones that signed it.
    head = client.get("/api/log/head").json()
    assert head["note"] == full.json()["head"] and head["origin"] == pending["origin"]
    keys = client.get("/api/log/keys")
    assert keys.status_code == 200
    assert log_format.checked_keys(keys.content, entry).introductions == ()


def test_an_unknown_decision_or_event_is_404(client: TestClient, db_target: str) -> None:
    document, _ = decided(client)
    assert client.get("/api/log/receipts/no-such-decision").status_code == 404
    unknown = client.get(f"/api/log/receipts/{document['id']}", params={"event": "0" * 64})
    assert unknown.status_code == 404
    malformed = client.get(f"/api/log/receipts/{document['id']}", params={"event": "XYZ"})
    assert malformed.status_code == 422


def test_an_effect_receipt_s_event_is_proved_by_its_hash(
    client: TestClient, db_target: str
) -> None:
    document, _ = decided(client)
    contact = named(document, "send_template")
    begun = start(client, document["id"], contact["id"]).json()["start_id"]
    done = receipt(client, document["id"], contact["id"], begun, "done")
    assert done.status_code == 200, done.text
    trail = client.get(f"/api/audit/{document['id']}").json()["events"]
    effected = next(e for e in trail if e["event"] == "action.effected")
    asked = {"event": effected["hash"]}
    assert client.get(f"/api/log/receipts/{document['id']}", params=asked).status_code == 202
    integrated(db_target)
    full = client.get(f"/api/log/receipts/{document['id']}", params=asked)
    assert full.status_code == 200, full.text
    proved = log_format.verify_receipt(full.content, trusted(db_target, KEY))
    assert (proved.leaf.kind, proved.leaf.event_hash) == ("action.effected", effected["hash"])
    assert proved.payload == effected["payload"]


# -- Prefer: wait ---------------------------------------------------------------------------------


def test_prefer_wait_gives_the_full_receipt_from_the_integrator_s_batch_never_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Prefer: wait=2` with the integrator turning every 200 ms on a thread of its own, which
    tells the app's signal (the seam the server's thread uses): the answer carries the full
    receipt, with the answer's salt, within the wait, and no turn ran on the request's thread."""
    target = tmp_path / "wait.db"
    ran_on: list[int] = []
    turn = Integrator.turn

    def watched(self: Integrator, **options: Any) -> Any:
        ran_on.append(threading.get_ident())
        return turn(self, **options)

    monkeypatch.setattr(Integrator, "turn", watched)
    app = create_app(db_path=target, agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        stop = threading.Event()

        def batches() -> None:
            with AuditStore(str(target)) as store:
                integrator = Integrator(store, KEY)
                while not stop.wait(0.2):
                    if integrator.turn().signed:
                        app.state.log_signal.notify()

        # Without an integrator the wait runs out and the receipt is pending.
        began = time.monotonic()
        alone, _ = decided(client, Prefer="wait=1")
        assert alone["receipt"]["status"] == "pending"
        assert time.monotonic() - began >= 1.0
        thread = threading.Thread(target=batches, daemon=True)
        thread.start()
        try:
            began = time.monotonic()
            document, body = decided(client, Prefer="respond-async, wait=2")
            waited = time.monotonic() - began
        finally:
            stop.set()
            thread.join(10)
    full = document["receipt"]
    assert "status" not in full and waited < 2.0, (full, waited)
    assert set(ran_on) == {thread.ident}
    salt = log_format.read_salt(full["answer"]["salt"])
    proved = log_format.verify_receipt(
        receipt_bytes(full),
        trusted(str(target), KEY),
        answer=log_format.Answer(DECIDE, body, salt),
    )
    assert proved.leaf.subject == document["id"]


@pytest.mark.parametrize("given", ["wait=0", "wait=6", "wait=two", "wait=", "handling=strict"])
def test_a_wait_out_of_its_range_is_no_wait(
    tmp_path: Path, given: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(db_path=tmp_path / "w.db", agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        began = time.monotonic()
        document, _ = decided(client, Prefer=given)
        assert document["receipt"]["status"] == "pending"
        assert time.monotonic() - began < 1.0  # a wait the page does not allow is not waited


# -- who may fetch one ----------------------------------------------------------------------------


def test_a_receipt_is_its_organization_s_readers_and_no_one_else_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    encrypt_mode(monkeypatch)
    db = tmp_path / "orgs.db"
    app = create_app(db_path=db, agents_paths=minis(tmp_path))
    for path in ("/api/log/receipts/d-1", "/api/log/stream", "/api/log/head", "/api/log/keys"):
        assert permission_for("GET", path) == "read"
    with TestClient(app) as client, AuditStore(db) as store:

        def key(role: str, org: str) -> dict[str, str]:
            made = store.create_api_key(org=org, name=f"{role}-{org}", role=role, created_by="t")
            return {"Authorization": f"Bearer {made['key']}"}

        service, reader, other = (
            key("service", "north"),
            key("viewer", "north"),
            key("viewer", "south"),
        )
        answered = client.post(
            f"/api/agents/{ACTIONS}/decide", json=message(REFILL), headers=service
        )
        assert answered.status_code == 200, answered.text
        url = answered.json()["receipt"]["url"]
        assert client.get(url, headers=reader).status_code == 202
        assert client.get(url, headers=other).status_code == 404
        assert client.get(url).status_code == 401
        integrated(db)
        full = client.get(url, headers=reader)
        assert full.status_code == 200, full.text
        assert json.loads(full.json()["event"]["payload"])["org"] == "north"
        assert client.get(url, headers=other).status_code == 404
        leaf = log_format.decoded(base64.b64decode(full.json()["leaf"]), log_format.ENGINE_LOG)
        assert isinstance(leaf, log_format.EventLeaf) and leaf.org == "north"


# -- before the log -------------------------------------------------------------------------------


def test_a_decision_chained_before_the_log_was_opened_has_no_receipt(
    db_target: str, triage_agent: Agent
) -> None:
    """The events before the bridge are never leaves (the bridge names their end, and `audit
    verify` their chain): no receipt is served for one, not even the last, whose `seq` the bridge
    holds; a decision made since has its own."""
    with AuditStore(db_target) as store:
        before = Decision(triage_agent, store=store)(message(REFILL)).id
    downgrade(db_target, "engine", to=4)
    assert main(["migrate", "--db", db_target]) == 0
    with AuditStore(db_target) as store:
        since = Decision(triage_agent, store=store)(message(REFILL)).id
    with TestClient(create_app(db_path=db_target)) as client:
        assert client.get(f"/api/log/receipts/{before}").status_code == 404
        assert client.get(f"/api/log/receipts/{since}").status_code == 202
        integrated(db_target)
        assert client.get(f"/api/log/receipts/{before}").status_code == 404
        full = client.get(f"/api/log/receipts/{since}")
        assert full.status_code == 200, full.text
        proved = log_format.verify_receipt(full.content, trusted(db_target, KEY))
        assert (proved.leaf.subject, proved.index) == (since, 1)
