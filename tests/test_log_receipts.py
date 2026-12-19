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
from mendari.core.log.integrator import Integrator, Turn
from mendari.core.log.receipts import Receipts
from mendari.core.log.runner import THREAD
from mendari.errors import StoreBusy
from mendari.providers import deadline
from mendari.server import log_routes, scopes
from mendari.server.app import create_app
from mendari.server.auth import permission_for
from mendari.server.shared import DECIDES
from tests.conftest import encrypt_mode, message
from tests.conftest import hosted as as_hosted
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
    signing,
)
from tests.support.log_tables import direct, put_back, taken, trusted
from tests.support.platform import COMMUNICATION, PATIENT
from tests.support.released import downgrade
from tests.support.timing import time_bound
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
    missing = client.get("/api/log/receipts/no-such-decision")
    assert missing.status_code == 404 and missing.json()["detail"] == NO_SUCH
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


def the_waits(monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, float]]:
    """When each wait for a receipt began and ended: the wait alone, whatever the decision
    before it took (a loaded runner took 1.4 s to decide here). None begun, none listed."""
    waits: list[tuple[float, float]] = []
    wait_for = log_routes.wait_for

    async def timed(*args: Any) -> Any:
        began = time.monotonic()
        try:
            return await wait_for(*args)
        finally:
            waits.append((began, time.monotonic()))

    monkeypatch.setattr(log_routes, "wait_for", timed)
    return waits


def test_prefer_wait_gives_the_full_receipt_from_the_integrator_s_batch_never_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Prefer: wait=5` with the server's integrator turning every 200 ms on its thread, which
    tells the app's signal: the answer carries the full receipt, with the answer's salt, within
    the wait, and no turn ran on the request's thread."""
    signing(monkeypatch)
    monkeypatch.setenv("MENDARI_LOG_BATCH_MS", "200")
    target = tmp_path / "wait.db"
    ran_on: set[str] = set()
    turn = Integrator.turn

    def watched(self: Integrator, **options: Any) -> Any:
        ran_on.add(threading.current_thread().name)
        return turn(self, **options)

    monkeypatch.setattr(Integrator, "turn", watched)
    waits = the_waits(monkeypatch)
    app = create_app(db_path=target, agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        assert app.state.log_runner.running
        document, body = decided(client, Prefer="respond-async, wait=5")
    full = document["receipt"]
    ((began, ended),) = waits
    # The signal woke it at a batch (0.2 s): it did not sit the 5 s out.
    assert "status" not in full and ended - began < time_bound(2.5), (full, ended - began)
    assert ran_on == {THREAD}
    salt = log_format.read_salt(full["answer"]["salt"])
    proved = log_format.verify_receipt(
        receipt_bytes(full),
        trusted(str(target), KEY),
        answer=log_format.Answer(DECIDE, body, salt),
    )
    assert proved.leaf.subject == document["id"]


@pytest.mark.parametrize("where", ["no key", "vercel", "draining"])
def test_a_wait_where_nothing_signs_here_is_not_waited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Where this process runs no integrator (no `MENDARI_LOG_KEY`; the hosted service, whose
    scheduled job integrates; a drain under way, which stopped it), nothing would sign a head
    within the wait: the pending receipt is answered at once, as RFC 7240 lets a server ignore a
    preference, and the caller is not held for 5 s that end in it anyway."""
    if where != "no key":
        signing(monkeypatch)
    if where == "vercel":
        as_hosted(monkeypatch)
    monkeypatch.setattr(deadline, "_STOP", None)  # the drain's stop is the process's
    waits = the_waits(monkeypatch)
    app = create_app(db_path=tmp_path / "nothing.db", agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        if where == "draining":
            app.state.stop.begin()
        document, _ = decided(client, Prefer="wait=5")
    assert document["receipt"]["status"] == "pending"
    assert "salt" in document["receipt"]["answer"]
    assert waits == []  # no wait was begun at all, whatever the machine's speed


def test_a_wait_under_way_when_the_drain_begins_is_answered_within_a_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller already waiting when the drain begins is not held for the rest of its 5 s: the
    runner stops at its next batch and wakes the waits under way, each of which finds that a
    wait no longer ends in a full receipt here and answers the pending one."""
    signing(monkeypatch)
    monkeypatch.setenv("MENDARI_LOG_BATCH_MS", "200")
    monkeypatch.setattr(deadline, "_STOP", None)  # the drain's stop is the process's
    monkeypatch.setattr(Integrator, "turn", lambda self, **options: Turn())  # signs nothing
    waits = the_waits(monkeypatch)
    app = create_app(db_path=tmp_path / "drained.db", agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        answered: dict[str, Any] = {}

        def waiter() -> None:
            answered["receipt"] = decided(client, Prefer="wait=5")[0]["receipt"]

        thread = threading.Thread(target=waiter)
        thread.start()
        ends = time.monotonic() + 30
        while not app.state.log_signal._waiting and time.monotonic() < ends:
            time.sleep(0.01)
        assert app.state.log_signal._waiting  # the wait is under way
        began = time.monotonic()
        app.state.stop.begin()
        thread.join(30)
    assert answered["receipt"]["status"] == "pending"
    ((_, ended),) = waits
    assert ended - began < time_bound(2.5), ended - began  # a batch (0.2 s), not 5 s


def test_waits_for_receipts_hold_no_slot_from_a_decision_sent_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two callers wait 5 s for their receipts with every slot of the model's work theirs
    (`MENDARI_MAX_DECISIONS=2`) and no head coming: each gave its slot back once its decision was
    recorded, so a third decision, sent without a wait, is decided, not shed (`Overloaded`)."""
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "2")
    signing(monkeypatch)
    monkeypatch.setattr(Integrator, "turn", lambda self, **options: Turn())  # signs nothing
    app = create_app(db_path=tmp_path / "slots.db", agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        assert app.state.log_runner.running
        answers: list[int] = []

        def waiter() -> None:
            answers.append(decided(client, Prefer="wait=5")[0]["receipt"]["status"] == "pending")

        waiters = [threading.Thread(target=waiter) for _ in range(2)]
        for thread in waiters:
            thread.start()
        try:
            ends = time.monotonic() + 10
            while app.state.model_work.held() or len(app.state.log_signal._waiting) < 2:
                assert time.monotonic() < ends, "the two never waited with their slots back"
                time.sleep(0.02)
            plain = client.post(f"/api/agents/{ACTIONS}/decide", json=message(REFILL))
            assert plain.status_code == 200, plain.text
        finally:
            for thread in waiters:
                thread.join(15)
    assert answers == [True, True]


def test_a_wait_whose_read_the_database_does_not_answer_answers_the_pending_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decision is recorded before the wait: a read of the log that the database does not
    answer (`StoreBusy`) leaves the pending receipt, with its salt, and never turns the recorded
    decision's answer into a `503` (an answer is never held back for the log, section 9.2)."""
    signing(monkeypatch)
    target = tmp_path / "busy.db"
    app = create_app(db_path=target, agents_paths=minis(tmp_path))

    def busy(self: Receipts, decision_id: str, event: str | None = None, **_: Any) -> None:
        raise StoreBusy("connection")

    with TestClient(app) as client:
        monkeypatch.setattr(Receipts, "find", busy)
        answered = client.post(
            f"/api/agents/{ACTIONS}/decide", json=message(REFILL), headers={"Prefer": "wait=1"}
        )
        assert answered.status_code == 200, answered.text
        pending = answered.json()["receipt"]
        assert pending["status"] == "pending" and pending["answer"]["salt"]
        assert pending["origin"] == client.get("/api/log/head").json().get(
            "origin", pending["origin"]
        )


def test_the_log_s_name_is_read_once_when_the_app_is_made_never_by_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending receipt names the log: read when the app is made, so that no answer reads the
    database for it (a read there that failed would hold a recorded decision's answer back)."""
    app = create_app(db_path=tmp_path / "named.db", agents_paths=minis(tmp_path))
    with TestClient(app) as client:

        def unread(self: Any, *args: Any, **kwargs: Any) -> None:
            raise StoreBusy("connection")

        monkeypatch.setattr(Receipts, "_newest", unread)
        monkeypatch.setattr(Receipts, "prime", unread)
        answered = client.post(f"/api/agents/{ACTIONS}/decide", json=message(REFILL))
        assert answered.status_code == 200, answered.text
        assert answered.json()["receipt"]["origin"].startswith("localhost/mendari/log/")


def test_a_receipt_names_the_log_the_database_holds_after_a_reopening(
    tmp_path: Path,
) -> None:
    """The name read when the app was made is not kept past a reopening: each read of the log
    refreshes it, so a pending receipt names the new log, never the one it replaced."""
    db = tmp_path / "renamed.db"
    app = create_app(db_path=db, agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        first, _ = decided(client)
        before = first["receipt"]["origin"]
        with AuditStore(db) as store:
            store.reopen_log("restored.example/mendari/log", by="someone", engines_stopped=True)
        assert client.get("/api/log/head").status_code in (200, 404)  # a read of the log
        again, _ = decided(client)
        assert before != "restored.example/mendari/log"
        assert again["receipt"]["origin"] == "restored.example/mendari/log"


@pytest.mark.parametrize("given", ["wait=0", "wait=6", "wait=two", "wait=", "handling=strict"])
def test_a_wait_out_of_its_range_is_no_wait(
    tmp_path: Path, given: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where a wait in its range is waited (this process integrates, and signs nothing here),
    one the page does not allow is not begun."""
    signing(monkeypatch)
    monkeypatch.setattr(Integrator, "turn", lambda self, **options: Turn())  # signs nothing
    waits = the_waits(monkeypatch)
    app = create_app(db_path=tmp_path / "w.db", agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        assert app.state.log_runner.running
        document, _ = decided(client, Prefer=given)
        assert document["receipt"]["status"] == "pending"
    assert waits == []


# -- who may fetch one ----------------------------------------------------------------------------


def test_a_receipt_is_its_organization_s_readers_and_no_one_else_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    encrypt_mode(monkeypatch)
    db = tmp_path / "orgs.db"
    app = create_app(db_path=db, agents_paths=minis(tmp_path))
    assert permission_for("GET", "/api/log/receipts/d-1") == "receipt"
    assert permission_for("GET", "/api/log/stream") == "admin"
    for path in ("/api/log/head", "/api/log/keys"):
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


def test_a_decide_scoped_key_fetches_the_receipts_of_its_own_decisions_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key scoped to deciding reads no audit trail, but its decisions' receipts are its own to
    fetch (`receipt`, matched on the `requested_by` its decisions chained): each one's
    `decision.created`, and nothing else, not another caller's decision, nor another event."""
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    encrypt_mode(monkeypatch)
    db = tmp_path / "scoped.db"
    app = create_app(db_path=db, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db) as store:

        def key(name: str, **options: Any) -> dict[str, str]:
            made = store.create_api_key(
                org="north", name=name, role="service", created_by="t", **options
            )
            return {"Authorization": f"Bearer {made['key']}"}

        decider = key("decider", scopes=scopes.DECIDE)
        another = key("another", scopes=scopes.DECIDE)
        # Deciding and reading a FHIR type gives `read`, yet no scope reaches the trail: an asker.
        mixed = key("mixed", scopes=f"{scopes.DECIDE} system/Task.rs")
        service = key("service")
        ids = {}
        for name, headers in (("decider", decider), ("service", service)):
            answered = client.post(
                f"/api/agents/{ACTIONS}/decide", json=message(REFILL), headers=headers
            )
            assert answered.status_code == 200, answered.text
            ids[name] = answered.json()["id"]
        own = f"/api/log/receipts/{ids['decider']}"
        assert client.get(own, headers=decider).status_code == 202
        integrated(db)
        full = client.get(own, headers=decider)
        assert full.status_code == 200, full.text
        assert (
            log_format.verify_receipt(full.content, trusted(str(db), KEY)).leaf.subject
            == (ids["decider"])
        )
        # Another caller's decision, and the same decision for another scoped key: not its own.
        assert client.get(f"/api/log/receipts/{ids['service']}", headers=decider).status_code == (
            404
        )
        assert client.get(own, headers=another).status_code == 404
        assert client.get(own, headers=mixed).status_code == 404
        # Another event of its own decision: the trail's, which it does not read.
        trail = client.get(f"/api/audit/{ids['decider']}", headers=service).json()["events"]
        other = next(e for e in trail if e["event"] != log_format.DECISION_CREATED)
        assert client.get(own, params={"event": other["hash"]}, headers=decider).status_code == (
            404
        )
        assert client.get(own, params={"event": other["hash"]}, headers=mixed).status_code == 404
        assert client.get(own, params={"event": other["hash"]}, headers=service).status_code == 200
        # Nothing else of the log, nor the trail.
        for path in ("/api/log/head", "/api/log/stream", f"/api/audit/{ids['decider']}"):
            assert client.get(path, headers=decider).status_code == 403
            assert client.get(path, headers=mixed).status_code == 403


NO_SUCH = "no receipt: no such decision or event"
BEFORE_LOG = (
    "no receipt: chained before this log was opened (see log.reopened and mendari audit verify)"
)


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
        refused = client.get(f"/api/log/receipts/{before}")
        # The decision is there: chained before this log, which `audit verify` proves; not gone.
        assert refused.status_code == 404
        assert refused.json()["detail"] == BEFORE_LOG, refused.text
        assert client.get(f"/api/log/receipts/{since}").status_code == 202
        integrated(db_target)
        assert client.get(f"/api/log/receipts/{before}").json()["detail"] == BEFORE_LOG
        full = client.get(f"/api/log/receipts/{since}")
        assert full.status_code == 200, full.text
        proved = log_format.verify_receipt(full.content, trusted(db_target, KEY))
        assert (proved.leaf.subject, proved.index) == (since, 1)


# -- a log whose rows do not hold -----------------------------------------------------------------


def test_a_log_whose_rows_do_not_hold_serves_nothing_of_them(
    client: TestClient, db_target: str
) -> None:
    """Each read of the log that rests on rows that do not hold is `503`, naming the code and `audit
    verify`, and serves none of them: a tile gone, a tile cut short, an organization's leaves not
    at the places they say, the first key not one of the log's. A pair of trees not under the
    newest head, a width no tile has and a kind of tile there is none of are `404`."""
    assert client.get("/api/log/tile/org/000.p/1").status_code == 404  # no head yet
    document, _ = decided(client)
    integrated(db_target)
    size = int(client.get("/api/log/head").json()["note"].split("\n")[1])
    assert size > 2
    consistency = "/api/log/proof/consistency"
    assert client.get(consistency, params={"from": 1, "to": size}).status_code == 200
    assert client.get(consistency, params={"from": 2, "to": 1}).status_code == 404
    assert client.get(consistency, params={"from": 1, "to": size + 1}).status_code == 404
    assert client.get(f"/api/log/tile/entries/000.p/{size + 1}").status_code == 404
    assert client.get(f"/api/log/tile/x/000.p/{size}").status_code == 404
    stream = client.get("/api/log/stream").json()
    reads = {
        "receipt": f"/api/log/receipts/{document['id']}",
        "consistency": f"{consistency}?from=1&to={size}",
        "stream": "/api/log/stream",
        "tile": f"/api/log/tile/0/000.p/{size}",
        "organization's": "/api/log/tile/org/000.p/" + str(len(stream["leaves"])),
    }
    assert all(client.get(path).status_code == 200 for path in reads.values())
    held = taken(db_target)
    hashes = next(row[3] for row in held["log_tiles"] if (row[0], row[1]) == (0, 0))
    for altered, params, refused in (
        ("DELETE FROM log_tiles", (), ["receipt", "consistency", "stream", "tile"]),
        ("UPDATE log_tiles SET hashes = ? WHERE level = 0", (bytes(hashes)[:-32],), ["tile"]),
        ("UPDATE log_leaves SET org_n = NULL WHERE org_n = 0", (), ["organization's"]),
    ):
        with direct(db_target) as db:
            db.all(altered, params)
        for name in refused:
            said = client.get(reads[name])
            assert said.status_code == 503, (altered, name, said.text)
            assert said.json()["detail"].startswith("the log does not hold here (tiles)")
        put_back(db_target, held)
    for root in ("x", other_root(db_target)):
        with direct(db_target) as db:
            db.all("UPDATE settings SET value = ? WHERE name = 'log.root'", (root,))
        said = client.get("/api/log/keys")
        assert said.status_code == 503 and "see audit verify" in said.json()["detail"]
        put_back(db_target, held)
    assert all(client.get(path).status_code == 200 for path in reads.values())


def other_root(target: str) -> str:
    """The log's first key as another log, of another name, would hold it."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    with direct(target) as db:
        origin = str(db.all("SELECT value FROM settings WHERE name = 'log.origin'")[0][0])
    key = Ed25519PrivateKey.from_private_bytes(KEY)
    return log_format.key_text(log_format.public_of(origin + "/other", key))
