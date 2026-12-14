# SPDX-License-Identifier: Apache-2.0
"""An effect has a receipt, and what has none is listed (ADR-0037, section 5).

An online action (a `contact`, an `order`: `check: online`) is started with Mendari right before
it runs (`POST /api/actions/{action_id}/start`, chained as `action.started`, once for each
action, its stops read under the chain's lock), and its runner reports what it did
(`POST /api/actions/{action_id}/receipt`, `action.effected`). An offline action takes neither.
Here: online only; who may; one start for each action; a start refused under a stop, and a
person's release standing; tokens off; receipts; the unresolved list; the outbound calls held to
`docs/security/effects.md`; and the planted fault PF-10. Every message is synthetic."""

from __future__ import annotations

import ast
import json
import re
import shutil
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import Decision, GovernanceOverride, load_agent
from mendari.core import actions, clock
from mendari.core.audit import ENGINE_SCHEMA, AuditStore, _order
from mendari.core.audit._order import check_stop_order
from mendari.core.decision import ApprovedOverride
from mendari.core.spec import Outcome
from mendari.errors import EffectRefused
from mendari.server.app import create_app
from mendari.server.auth import permission_for
from mendari.server.scopes import DECIDE, needed
from mendari.standards import audit_fhir
from tests.conftest import (
    ROOT,
    encrypt_mode,
    encrypted_store,
    message,
    releasing,
    signed_in,
)
from tests.sim.planted import START_FAULTS
from tests.test_action_decisions import (
    approve,
    approving,
    copy_of,
    hence,
    level_two,
    one_question,
    stopping,
    unblocked,
)

MINI = ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini"
AGENT = "mendari-test/actions-mini"
BASE = f"/api/agents/{AGENT}"
REFILL = "Could you refill my lisinopril?"  # AUTO: `send_template`, a contact, released
VISIT = "I need to move my appointment."  # HUMAN_REVIEW: its contact and its order wait


def agents(tmp_path: Path) -> list[Path]:
    base = tmp_path / "agents"
    shutil.copytree(MINI, base / "actions-mini")
    return [base]


@pytest.fixture
def client(tmp_path: Path, db_target: str) -> Iterator[TestClient]:
    """Open mode (no sign-in, tokens off), on SQLite and on Postgres."""
    app = create_app(db_path=db_target, agents_paths=agents(tmp_path))
    with TestClient(app) as opened:
        yield opened


def decide(client: TestClient, body: str, **options: Any) -> dict[str, Any]:
    answer = client.post(f"{BASE}/decide", json=message(body), **options)
    assert answer.status_code == 200, answer.text
    decided: dict[str, Any] = answer.json()
    return decided


def named(decided: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = next(a for a in decided["actions"] if a["name"] == name)
    return found


def start(client: TestClient, decision_id: str, action_id: str, **options: Any) -> Any:
    return client.post(
        f"/api/actions/{action_id}/start", json={"decision_id": decision_id}, **options
    )


def receipt(
    client: TestClient, decision_id: str, action_id: str, start_id: str, outcome: str, **o: Any
) -> Any:
    body = {"decision_id": decision_id, "start_id": start_id, "outcome": outcome}
    return client.post(f"/api/actions/{action_id}/receipt", json=body, **o)


def kinds(client: TestClient, decision_id: str, **options: Any) -> list[str]:
    trail = client.get(f"/api/audit/{decision_id}", **options).json()["events"]
    return [event["event"] for event in trail]


# -- online only ----------------------------------------------------------------------------------


def test_only_an_online_action_is_started_and_each_answer_says_how_it_is_checked(
    client: TestClient,
) -> None:
    decided = decide(client, REFILL)
    assert decided["outcome"] == "AUTO"
    checks = {(a["name"], a["effect"], a["check"]) for a in decided["actions"]}
    assert checks == {("draft_reply", "draft", "offline"), ("send_template", "contact", "online")}
    draft = named(decided, "draft_reply")
    refused = start(client, decided["id"], draft["id"])
    assert refused.status_code == 409
    assert (refused.json()["reason"], "start_id" in refused.json()) == ("offline", False)
    # A write released on the decision's own word is offline too: no start, no call back.
    asked = client.post(
        f"{BASE}/actions",
        json={
            "decision_id": decided["id"],
            "name": "assign_queue",
            "arguments": {"queue": "refill"},
        },
    ).json()
    assert (asked["disposition"], asked["check"]) == ("released", "offline")
    assert start(client, decided["id"], asked["id"]).json()["reason"] == "offline"
    # A contact waiting for its reviewer is not released: it is not started.
    waits = decide(client, VISIT)
    held = named(waits, "send_reply")
    assert (held["disposition"], held["check"]) == ("held", "online")
    assert start(client, waits["id"], held["id"]).json()["reason"] == "not_released"
    assert "action.started" not in kinds(client, decided["id"]) + kinds(client, waits["id"])


def test_the_start_and_the_receipt_need_what_deciding_needs() -> None:
    for path in ("/api/actions/a-1/start", "/api/actions/a-1/receipt"):
        assert permission_for("POST", path) == "decide"
        assert needed("POST", path) == DECIDE
    assert permission_for("GET", "/.well-known/mendari-release-keys") == "public"


# -- one start, tokens off ------------------------------------------------------------------------


def test_an_online_action_is_started_once_by_its_action_and_decision_with_tokens_off(
    client: TestClient,
) -> None:
    decided = decide(client, REFILL)
    contact = named(decided, "send_template")
    assert "release" not in contact  # tokens are off: no token, and the check still said
    first = start(client, decided["id"], contact["id"])
    assert first.status_code == 200, first.text
    begun = first.json()
    assert set(begun) == {"start_id", "action_id", "decision_id", "check", "started_at"}
    assert (begun["action_id"], begun["decision_id"], begun["check"]) == (
        contact["id"],
        decided["id"],
        "online",
    )
    again = start(client, decided["id"], contact["id"])
    assert again.status_code == 409
    assert (again.json()["reason"], again.json()["start_id"]) == ("started", begun["start_id"])
    trail = client.get(f"/api/audit/{decided['id']}").json()
    started = [e for e in trail["events"] if e["event"] == "action.started"]
    assert len(started) == 1
    chained = {k: v for k, v in started[0]["payload"].items() if k != "requested_by"}
    assert chained == {
        "action_id": contact["id"],
        "start_id": begun["start_id"],
        "runner": "open",
        "org": "default",
    }
    shown = next(a for a in trail["actions"] if a["id"] == contact["id"])
    assert (shown["state"], shown["start"]["start_id"]) == ("started", begun["start_id"])
    # An action this decision does not have, and a decision nobody knows: one 404.
    assert start(client, decided["id"], "no-such-action").status_code == 404
    assert start(client, "no-such-decision", contact["id"]).status_code == 404
    missing = client.post(f"/api/actions/{contact['id']}/start", json={})
    assert missing.status_code == 422
    assert client.get("/.well-known/mendari-release-keys").status_code == 404
    assert client.get("/api/audit/verify").json()["ok"]


def test_a_start_sent_again_with_its_key_is_answered_as_the_first(client: TestClient) -> None:
    decided = decide(client, REFILL)
    contact = named(decided, "send_template")
    key = {"Idempotency-Key": "synthetic-start-1"}
    first = start(client, decided["id"], contact["id"], headers=key)
    again = start(client, decided["id"], contact["id"], headers=key)
    assert first.status_code == again.status_code == 200, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert {k: v for k, v in again.json().items() if k != "replay"} == first.json()
    assert kinds(client, decided["id"]).count("action.started") == 1
    done = {"Idempotency-Key": "synthetic-receipt-1"}
    begun = first.json()["start_id"]
    once = receipt(client, decided["id"], contact["id"], begun, "done", headers=done)
    twice = receipt(client, decided["id"], contact["id"], begun, "done", headers=done)
    assert once.status_code == twice.status_code == 200, twice.text
    assert twice.headers["Idempotent-Replayed"] == "true"
    assert twice.json()["receipt_id"] == once.json()["receipt_id"]
    assert kinds(client, decided["id"]).count("action.effected") == 1


# -- refused under a stop -------------------------------------------------------------------------


def test_an_action_automation_released_is_not_started_while_a_hold_covers_it(
    client: TestClient,
) -> None:
    decided = decide(client, REFILL)
    contact = named(decided, "send_template")
    held = client.post("/api/holds", json={"agent_id": AGENT, "reason": "a drill"})
    assert held.status_code in (200, 201), held.text
    refused = start(client, decided["id"], contact["id"])
    assert (refused.status_code, refused.json()["reason"]) == (409, "not_automated")
    assert "action.started" not in kinds(client, decided["id"])
    lifted = client.delete(f"/api/holds/{held.json()['id']}")
    assert lifted.status_code in (200, 204), lifted.text
    assert start(client, decided["id"], contact["id"]).status_code == 200
    assert client.get("/api/audit/verify").json().get("order", []) == []


def test_a_persons_release_stands_under_a_hold(client: TestClient) -> None:
    decided = decide(client, VISIT)
    order = named(decided, "send_reply")  # a contact, released only by name
    resolved = client.post(
        f"/api/review/{decided['id']}",
        json={
            "final_label": "appointment",
            "reviewer": "rn-1",
            "release_actions": [order["id"]],
            "texts": releasing(client.get(f"/api/audit/{decided['id']}").json()),
        },
    )
    assert resolved.status_code == 200, resolved.text
    held = client.post("/api/holds", json={"agent_id": AGENT, "reason": "a drill"})
    assert held.status_code in (200, 201), held.text
    begun = start(client, decided["id"], order["id"])
    assert begun.status_code == 200, begun.text  # a stop stops automation, not a person
    assert client.get("/api/audit/verify").json().get("order", []) == []


def test_a_start_taken_is_answered_started_whatever_stop_came_after_it(
    client: TestClient,
) -> None:
    """A runner that retries a start it made (with no key) learns the first was taken, even
    once a hold covers the action: the store's `started` comes before the stops are judged."""
    decided = decide(client, REFILL)
    contact = named(decided, "send_template")
    first = start(client, decided["id"], contact["id"])
    assert first.status_code == 200, first.text
    held = client.post("/api/holds", json={"agent_id": AGENT, "reason": "a drill"})
    assert held.status_code in (200, 201), held.text
    again = start(client, decided["id"], contact["id"])
    assert again.status_code == 409
    assert (again.json()["reason"], again.json()["start_id"]) == (
        "started",
        first.json()["start_id"],
    )


# The start's stops at the Decision (`Decision.start_action`): each read the start makes is shown
# to matter. The read outside the lock is made stale on purpose where the read under the lock is
# the one that must stop it.


def contact_of(result: Any) -> Any:
    return next(a for a in result.actions if a.effect is not None and a.effect.value == "contact")


def started(decision: Decision, result: Any, action: Any | None = None) -> dict[str, Any]:
    """Start `action` (else the decision's released contact) with `decision`, as the route."""
    action = contact_of(result) if action is None else action
    made = decision.store.decision_agent(result.id)  # type: ignore[union-attr]
    assert made is not None
    return decision.start_action(
        result.id, action.id, digest=made[1], runner="runner-1", start_id=actions.new_id()
    )


def refused_as(decision: Decision, result: Any, action: Any | None = None) -> str:
    with pytest.raises(EffectRefused) as caught:
        started(decision, result, action)
    return caught.value.reason


def test_a_start_is_refused_once_the_registry_approval_of_its_digest_is_revoked(
    tmp_path: Path, db_target: str
) -> None:
    """An agent from a registry, released by automation while its organization vouched for its
    digest: once that approval is revoked, its start is refused, by the read before the lock
    and, where that read is stale (it still says approved), by the read under the lock."""
    folder = copy_of(tmp_path, manifest=unblocked, mock=one_question)
    pulled = load_agent(folder, origin="hub")
    with AuditStore(db_target) as store:
        approval = store.approve_registry_agent(
            agent_id=pulled.id,
            agent_digest=pulled.digest,
            registry="https://registry.test",
            approver="CMIO",
            reference="committee-1",
        )
        decision = stopping(store, pulled)
        result = decision(message(REFILL))
        assert result.outcome is Outcome.AUTO
        assert contact_of(result).reason == "automated"
        assert store.revoke_registry_approval(approval["id"], revoked_by="CMIO")
        assert refused_as(decision, result) == "not_automated"
        stale = Decision(pulled, store=store, origin_approval=lambda agent: True)
        assert stale.vouched()  # it still says approved: only the lock's read stops the start
        assert refused_as(stale, result) == "not_automated"
        assert store.get(result.id)["actions"][-1].get("start") is None  # type: ignore[index]


def test_a_start_is_refused_once_its_risk_approval_is_revoked_or_expired(
    tmp_path: Path, db_target: str
) -> None:
    agent = load_agent(copy_of(tmp_path, manifest=level_two))
    with AuditStore(db_target) as store:
        first = approve(store, agent, "X", "R1", hence(1))
        decision = approving(store, agent)
        result = decision(message(REFILL))
        assert result.outcome is Outcome.AUTO and contact_of(result).reason == "automated"
        # Expired: two hours on, the approval is no longer in force.
        ahead = clock.utc_now() + timedelta(hours=2)
        with clock.override(utc=lambda: ahead, monotonic=time.monotonic):
            assert refused_as(decision, result) == "not_automated"
        # Revoked: the read before the lock finds none in force.
        assert store.revoke_approval(first["id"], revoked_by="X")
        assert refused_as(decision, result) == "not_automated"

        # Stale: the read before the lock still names the revoked approval; the lock's does not.
        def stale_source(served: Any) -> ApprovedOverride:
            override = GovernanceOverride(approved_by="X", reference="R1")
            return ApprovedOverride(override=override, approval_id=str(first["id"]))

        stale = Decision(agent, store=store, governance_source=stale_source)
        assert stale.automation_stopped() is None
        assert refused_as(stale, result) == "not_automated"
        # A renewal in force: the start is taken.
        approve(store, agent, "Y", "R2", hence(24))
        assert started(decision, result)["check"] == "online"


def test_a_hold_placed_after_the_read_before_the_lock_still_refuses_the_start(
    db_target: str,
) -> None:
    """The hold is read again under the lock of the start's own session: a Decision whose own
    read finds none (a hold committed after it) is still refused."""
    agent = load_agent(MINI)
    with AuditStore(db_target) as store:
        result = stopping(store, agent)(message(REFILL))
        assert contact_of(result).reason == "automated"
        store.hold_automation(
            org=None, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="t"
        )
        blind = Decision(agent, store=store, hold_source=lambda served: None)
        assert blind.automation_stopped() is None  # its own read sees no hold
        assert refused_as(blind, result) == "not_automated"


def test_a_start_for_another_versions_decision_is_refused_and_a_persons_release_stands(
    tmp_path: Path, db_target: str
) -> None:
    """As an ask is: what automation released for a decision another version of the agent
    made is not started by this one (`agent_changed`), whose vouching and risk approval are
    its own. An action a person released still is."""

    def bumped(raw: dict[str, Any]) -> None:
        raw["version"] = "0.1.1"

    old, new = load_agent(MINI), load_agent(copy_of(tmp_path, manifest=bumped))
    assert old.id == new.id and old.digest != new.digest
    with AuditStore(db_target) as store:
        automated = stopping(store, old)(message(REFILL))
        waits = stopping(store, old)(message(VISIT))
        reply = next(a for a in waits.actions or () if a.name == "send_reply")
        store.resolve_review(
            waits.id,
            final_label="appointment",
            reviewer="rn-1",
            release_actions=[reply.id],
            texts=releasing(store.get(waits.id)),
        )
        later = stopping(store, new)
        assert refused_as(later, automated) == "agent_changed"
        assert started(later, waits, reply)["check"] == "online"


def test_a_start_past_its_stops_is_caught(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PF-10 (`tests/sim/planted.py`): the start no longer holds what the lock's read of the
    stops found. The route then starts an action a hold covers, and the chain's order check
    finds the start past the hold."""
    decided = decide(client, REFILL)
    contact = named(decided, "send_template")
    held = client.post("/api/holds", json={"agent_id": AGENT, "reason": "a drill"})
    assert held.status_code in (200, 201), held.text
    START_FAULTS["PF-10"](monkeypatch)
    passed = start(client, decided["id"], contact["id"])
    assert passed.status_code == 200  # the fault: unchanged code answers 409 (above)
    verified = client.get("/api/audit/verify").json()
    assert verified["ok"] is True  # an order finding is never a broken chain
    found = [f for f in verified["order"] if f["event"] == "action.started"]
    assert [(f["stop"], f["legacy"]) for f in found] == [("hold", False)]


def test_the_order_check_holds_a_start_to_what_its_release_was_held_to() -> None:
    rows = {"d1": {"outcome": "AUTO", "org": "a", "agent_id": "x/y", "agent_digest": "v1"}}
    hold = ("automation.held", "hold:h1", {"id": "h1", "org": "a"})
    lift = ("automation.lifted", "hold:h1", {"id": "h1"})

    def released(reason: str, effect: str = "contact") -> tuple[str, str, dict[str, Any]]:
        body = {"action_id": "a1", "disposition": "released", "reason": reason, "effect": effect}
        return "action.proposed", "d1", body

    begun = ("action.started", "d1", {"action_id": "a1", "start_id": "s1", "runner": "r"})

    def stops(*events: tuple[str, str, dict[str, Any]]) -> list[str]:
        chain = [{"event": k, "decision_id": d, "payload": p} for k, d, p in events]
        return [f.event for f in check_stop_order(chain, rows)]

    assert stops(released("automated"), begun) == []
    assert stops(released("automated"), hold, begun) == ["action.started"]
    assert stops(released("automated"), hold, lift, begun) == []
    # A person's release stands, and so does a start whose release this read never saw.
    assert stops(released("confirmed"), hold, begun) == []
    assert stops(hold, begun) == []
    # An offline action is never started; its release alone is what the check reads.
    assert stops(hold, released("automated", "write")) == ["action.proposed"]


# -- receipts -------------------------------------------------------------------------------------


def test_a_receipt_is_the_runners_and_the_truth_replaces_the_guess(client: TestClient) -> None:
    decided = decide(client, REFILL)
    contact = named(decided, "send_template")
    begun = start(client, decided["id"], contact["id"]).json()["start_id"]
    guessed = receipt(client, decided["id"], contact["id"], begun, "unknown")
    assert guessed.status_code == 200, guessed.text
    assert (guessed.json()["outcome"], guessed.json()["repeated"]) == ("unknown", False)
    done = receipt(client, decided["id"], contact["id"], begun, "done")
    assert (done.status_code, done.json()["outcome"]) == (200, "done")
    same = receipt(client, decided["id"], contact["id"], begun, "done")
    assert same.status_code == 200
    assert (same.json()["repeated"], same.json()["receipt_id"]) == (True, done.json()["receipt_id"])
    for other in ("failed", "unknown"):
        refused = receipt(client, decided["id"], contact["id"], begun, other)
        assert (refused.status_code, refused.json()["reason"]) == (409, "receipt_given")
    shown = next(
        a
        for a in client.get(f"/api/audit/{decided['id']}").json()["actions"]
        if a["id"] == contact["id"]
    )
    assert shown["state"] == "done"
    assert kinds(client, decided["id"]).count("action.effected") == 2
    # A start nobody made, or of another action: one 404. An outcome outside the three: 422.
    assert receipt(client, decided["id"], contact["id"], "no-such", "done").status_code == 404
    assert receipt(client, decided["id"], "other-action", begun, "done").status_code == 404
    assert receipt(client, decided["id"], contact["id"], begun, "sent").status_code == 422
    free = client.post(
        f"/api/actions/{contact['id']}/receipt",
        json={"decision_id": decided["id"], "start_id": begun, "outcome": "done", "note": "x"},
    )
    assert free.status_code in (200, 422)  # no free text is ever chained
    payloads = [
        e["payload"]
        for e in client.get(f"/api/audit/{decided['id']}").json()["events"]
        if e["event"] == "action.effected"
    ]
    assert all(set(p) <= {"action_id", "start_id", "receipt_id", "outcome", "reporter", "org",
                          "recorded_by"} for p in payloads)  # fmt: skip


def test_the_runner_reports_its_receipt_and_an_administrator_only_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari")
    encrypt_mode(monkeypatch)  # sign-in never runs PHI mode off
    db = tmp_path / "signed.db"
    app = create_app(db_path=db, agents_paths=agents(tmp_path))
    with TestClient(app, base_url="https://mendari.test") as client, encrypted_store(db) as store:

        def key(role: str, org: str = "default") -> dict[str, str]:
            made = store.create_api_key(name=role, role=role, org=org, created_by="ops")
            return {"authorization": f"Bearer {made['key']}"}

        runner, other, viewer = key("service"), key("service"), key("viewer")
        decided = decide(client, VISIT, headers=runner)
        order = named(decided, "send_reply")
        reviewer = signed_in(store, role="reviewer")
        trail = client.get(f"/api/audit/{decided['id']}", headers=reviewer).json()
        resolved = client.post(
            f"/api/review/{decided['id']}",
            json={
                "final_label": "appointment",
                "reviewer": "rn-1",
                "release_actions": [order["id"]],
                "texts": releasing(trail),
            },
            headers=reviewer,
        )
        assert resolved.status_code == 200, resolved.text
        assert start(client, decided["id"], order["id"], headers=viewer).status_code == 403
        assert start(client, decided["id"], order["id"]).status_code == 401
        theirs = start(client, decided["id"], order["id"], headers=key("service", "clinic-b"))
        assert theirs.status_code == 404  # another organization's action is unknown to it
        begun = start(client, decided["id"], order["id"], headers=runner)
        assert begun.status_code == 200, begun.text
        start_id = begun.json()["start_id"]
        for outcome in ("done", "unknown"):
            refused = receipt(client, decided["id"], order["id"], start_id, outcome, headers=other)
            assert refused.status_code == 403, outcome
        admin = signed_in(store, role="admin")
        by_admin = receipt(client, decided["id"], order["id"], start_id, "done", headers=admin)
        assert by_admin.status_code == 403  # an administrator records only `unknown`
        unknown = receipt(client, decided["id"], order["id"], start_id, "unknown", headers=admin)
        assert unknown.status_code == 200, unknown.text
        done = receipt(client, decided["id"], order["id"], start_id, "failed", headers=runner)
        assert (done.status_code, done.json()["outcome"]) == (200, "failed")
        events = client.get(f"/api/audit/{decided['id']}", headers=reviewer).json()["events"]
        effected = [e["payload"] for e in events if e["event"] == "action.effected"]
        assert [p["outcome"] for p in effected] == ["unknown", "failed"]
        started = next(e["payload"] for e in events if e["event"] == "action.started")
        assert started["runner"] != effected[0]["reporter"]
        assert started["runner"] == effected[1]["reporter"]


# -- the unresolved list --------------------------------------------------------------------------


def test_what_has_no_receipt_is_listed_never_invented(
    client: TestClient, tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    unstarted = decide(client, REFILL)
    waiting = decide(client, REFILL)
    reported = decide(client, REFILL)
    never = named(unstarted, "send_template")
    pending = named(waiting, "send_template")
    finished = named(reported, "send_template")
    begun = start(client, waiting["id"], pending["id"]).json()
    ended = start(client, reported["id"], finished["id"]).json()["start_id"]
    assert receipt(client, reported["id"], finished["id"], ended, "done").status_code == 200
    with AuditStore(db_target) as store:
        now = store.unresolved_effects(now=clock.utc_now())
        later = store.unresolved_effects(now=clock.utc_now() + timedelta(hours=2))
        # A release chained before starts existed (its `writer` before mendari-engine/4, as the
        # order check reads it; planted by moving where legacy ends) is never listed.
        monkeypatch.setattr(_order, "ORDERED_FROM", ENGINE_SCHEMA.version + 1)
        legacy = store.unresolved_effects(now=clock.utc_now() + timedelta(hours=2))
    # Under an hour: neither a start with no receipt nor a release with no start is listed
    # (its runner may be about to start it).
    assert now == {"started": [], "unstarted": []}
    assert [item["action_id"] for item in later["started"]] == [pending["id"]]
    assert later["started"][0]["start_id"] == begun["start_id"]
    assert [item["action_id"] for item in later["unstarted"]] == [never["id"]]
    assert legacy["unstarted"] == [] and legacy["started"] == later["started"]
    # Ids and times only.
    for item in (*later["started"], *later["unstarted"]):
        assert set(item) <= {"decision_id", "action_id", "start_id", "started_at", "released_at"}
    # The System view says so (its check reads the same list), and gives the administrator's
    # way out (an `unknown` receipt) only for a start: a release never started takes none.
    from mendari.server import system

    def shown(effects: dict[str, Any]) -> Any:
        return system._effects(
            system.Deployment(health={}, ready={}, now=clock.utc_now(), effects=effects)
        )

    both = shown(later)
    assert both.state == "attention" and never["id"] in both.detail
    assert "receipt" in str(both.action) and "takes no receipt" in str(both.action)
    only_unstarted = shown({"started": [], "unstarted": later["unstarted"]})
    assert "POST /api/actions" not in str(only_unstarted.action)
    assert shown(now).state == "ok"


# -- the trail and its export ---------------------------------------------------------------------


def test_a_start_and_its_receipt_are_exported_with_codes_and_ids_only(client: TestClient) -> None:
    decided = decide(client, REFILL)
    contact = named(decided, "send_template")
    begun = start(client, decided["id"], contact["id"]).json()["start_id"]
    assert receipt(client, decided["id"], contact["id"], begun, "done").status_code == 200
    exported = [
        json.loads(line)
        for line in client.get("/api/audit/export/fhir").text.splitlines()
        if line.strip()
    ]
    audit_events = [
        resource
        for resource in exported
        if resource["resourceType"] == "AuditEvent"
        and resource["subtype"][0]["code"] in (actions.STARTED, actions.EFFECTED)
    ]
    assert [(e["subtype"][0]["code"], e["action"]) for e in audit_events] == [
        (actions.STARTED, "E"),
        (actions.EFFECTED, "U"),
    ]
    assert audit_fhir._DETAILS[actions.EFFECTED] == (
        "action_id",
        "start_id",
        "receipt_id",
        "outcome",
    )
    for event in audit_events:
        assert event["agent"][0]["who"]["display"] == "open"


# -- what reaches outside -------------------------------------------------------------------------

EFFECTS = ROOT / "docs" / "security" / "effects.md"
PACKAGE = ROOT / "src" / "mendari"
# What constructs an httpx client or sends a request, and `urlopen` (ADR-0037, section 5); and
# `retrying`'s `get_within` and `post_within`, httpx's `get` and `post` with a bound on reading
# the answer, which make the call of the module that calls them.
_MADE = frozenset({"Client", "AsyncClient", "request", "get", "post", "stream"})
_MADE_WITHIN = frozenset({"get_within", "post_within"})


def outbound() -> set[str]:
    """The package's modules that construct an httpx client or request (themselves, or through
    `retrying`'s `get_within` or `post_within`), or call `urlopen`."""
    found = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            called = node.func
            if (
                isinstance(called, ast.Attribute)
                and isinstance(called.value, ast.Name)
                and called.value.id == "httpx"
                and called.attr in _MADE
            ) or (
                (isinstance(called, ast.Name) and called.id in _MADE_WITHIN)
                or (isinstance(called, ast.Name) and called.id == "urlopen")
                or (isinstance(called, ast.Attribute) and called.attr == "urlopen")
            ):
                found.add(path.relative_to(PACKAGE).as_posix())
    return found


def test_every_outbound_call_is_listed_with_what_records_it_or_excluded_with_why() -> None:
    text = EFFECTS.read_text()
    listed, excluded = text.split("## Excluded, and why")
    rows = re.compile(r"^\| `([a-z0-9_/]+\.py)` \|", re.MULTILINE)
    named_here, named_out = set(rows.findall(listed)), set(rows.findall(excluded))
    assert not named_here & named_out
    found = outbound()
    assert "core/log/s3.py" in found & named_here
    assert sorted(found - (named_here | named_out)) == []  # a new call fails until it is listed
    assert sorted((named_here | named_out) - found) == []  # a listed one still makes its call
    assert "effects.md" in (ROOT / "mkdocs.yml").read_text()


def test_each_store_replay_is_scoped_even_with_known_result_ids(
    client: TestClient, db_target: str
) -> None:
    from mendari.core import tenancy

    decided = decide(client, REFILL)
    decision_id = decided["id"]
    ident = named(decided, "send_template")["id"]
    begun = start(client, decision_id, ident).json()["start_id"]
    done = receipt(client, decision_id, ident, begun, "done").json()["receipt_id"]
    with AuditStore(db_target) as store:
        hold = store.hold_automation(
            org=tenancy.DEFAULT_ORG,
            agent_id=None,
            agent_digest=None,
            reason="synthetic drill",
            set_by="operator",
        )
        assert store.lift_hold(hold["id"], lifted_by="operator", org=tenancy.DEFAULT_ORG)

        def replayed() -> list[Any]:
            return [
                store.replay_decision(decision_id),
                store.replay_action(decision_id, ident),
                store.replay_effect(decision_id, actions.STARTED, begun),
                store.replay_effect(decision_id, actions.EFFECTED, done),
                store.replay_hold(hold["id"], lifted=False),
                store.replay_hold(hold["id"], lifted=True),
            ]

        assert all(replayed())
        with tenancy.acting_for(tenancy.DEFAULT_ORG):
            assert all(replayed())
        with tenancy.acting_for("other"):
            assert store.get(decision_id) is None
            assert replayed() == [None] * 6
        with tenancy.acting_for_nobody("unbound"), pytest.raises(tenancy.NoOrganization):
            store.replay_decision(decision_id)


@pytest.mark.parametrize("signing", [False, True])
def test_a_keyed_ask_keeps_its_own_judgment_after_a_hold_and_its_lift(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signing: bool
) -> None:
    if signing:
        from tests.test_release_tokens import seed

        monkeypatch.setenv("MENDARI_RELEASE_KEY", seed())
    with TestClient(create_app(db_path=db_target, agents_paths=agents(tmp_path))) as client:
        made = decide(client, REFILL)
        proposal = named(made, "send_template")
        assert proposal["disposition"] == "released"
        payload = {
            "decision_id": made["id"],
            "name": proposal["name"],
            "arguments": proposal["arguments"],
        }
        hold = client.post("/api/holds", json={"agent_id": AGENT, "reason": "synthetic"}).json()

        def ask(key: str) -> Any:
            return client.post(f"{BASE}/actions", json=payload, headers={"Idempotency-Key": key})

        once = ask("asked-before-lift")
        assert once.status_code == 200
        assert once.json()["disposition"] == "blocked" and once.json()["reason"] == "not_automated"
        assert client.delete(f"/api/holds/{hold['id']}").status_code == 204
        replay = ask("asked-before-lift")
        assert replay.headers["Idempotent-Replayed"] == "true"
        for name in ("id", "name", "effect", "check", "disposition", "reason", "arguments_hash"):
            assert replay.json()[name] == once.json()[name]
        assert not replay.json().get("release") and replay.json()["replay"]["complete"]
        assert ask("new-ask-after-lift").json()["disposition"] == "released"
        assert kinds(client, made["id"]).count("action.proposed") == len(made["actions"])


def test_keyed_equal_receipt_commits_the_reference_before_a_later_terminal_outcome(
    client: TestClient,
) -> None:
    result = decide(client, REFILL)
    contact = named(result, "send_template")
    decision_id, action_id = result["id"], contact["id"]
    begun = start(client, decision_id, action_id).json()["start_id"]
    earlier = receipt(client, decision_id, action_id, begun, "unknown")
    headers = {"Idempotency-Key": "known-receipt"}
    saved = receipt(client, decision_id, action_id, begun, "unknown", headers=headers)
    assert saved.json()["repeated"] and saved.json()["receipt_id"] == earlier.json()["receipt_id"]
    assert receipt(client, decision_id, action_id, begun, "done").status_code == 200
    replay = receipt(client, decision_id, action_id, begun, "unknown", headers=headers)
    assert replay.status_code == 200 and replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json()["receipt_id"] == earlier.json()["receipt_id"]
    assert replay.json()["outcome"] == "unknown"
    assert (
        receipt(client, decision_id, action_id, begun, "done", headers=headers).status_code == 422
    )
    assert kinds(client, decision_id).count("action.effected") == 2
