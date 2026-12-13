# SPDX-License-Identifier: Apache-2.0
"""Relate a public replay to the specific durable result, even if no first reply arrived."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from mendari import notices
from mendari.client import Answer
from mendari.core.db import Session
from mendari.standards import cds_hooks
from tests.support.retry_effects import KEY, Case
from tests.test_version_test_replay import receipt

if TYPE_CHECKING:
    from tests.support.retry_effects_app import Application

Body = dict[str, Any]
ONCE = {
    "create_api_key": "key",
    "rotate_api_key": "key",
    "create_invitation": "link",
    "mint_publisher_token": "token",
}
PROTOCOL = {"cds_invoke", "card_feedback", "fhir_decide"}
DECISIONS = {"decide", "decide_fhir", "smart_decide", "fhir_decide"}


def _same(body: Body, source: Body, *names: str) -> None:
    for name in names:
        assert body[name] == source[name], name


def _decision(db: Session, name: str, body: Body, ids: list[str], *, replay: bool) -> None:
    (record,) = db.all(
        "SELECT d.id, d.agent_id, d.outcome, d.recommendation, e.hash FROM decisions d "
        "JOIN audit_events e ON d.id=e.decision_id WHERE e.event='decision.created'"
    )
    assert ids[0] == record["id"]
    if name == "fhir_decide":
        assert body["resourceType"] == "Bundle" and body["type"] == "collection"
        guidance = body["entry"][0]["resource"]
        assert guidance["resourceType"] == "GuidanceResponse"
        assert guidance["identifier"][0]["value"] == record["id"]
        assert any(e["resource"]["resourceType"] == "Provenance" for e in body["entry"])
    else:
        decision = body if name == "decide" else body["decision"]
        assert decision["id"] == record["id"], "wrong decision identity"
        assert decision["agent"]["id"] == record["agent_id"]
        _same(decision, record, "outcome", "recommendation")
        assert body["receipt"]["subject"] == record["id"]
        assert body["receipt"]["event_hash"] == record["hash"]
        if replay:
            assert "answer" not in body["receipt"]


def _hook(db: Session, body: Body, ids: list[str]) -> None:
    decisions = db.all(
        "SELECT d.id FROM audit_events e JOIN decisions d ON d.id=e.decision_id "
        "WHERE e.event='decision.created' ORDER BY e.seq"
    )
    assert [c["uuid"] for c in body["cards"]] == [d["id"] for d in decisions] == ids[:2]
    assert len(set(ids[:2])) == 2
    for i, card in enumerate(body["cards"]):
        (suggestion,) = card["suggestions"]
        assert suggestion["uuid"] == cds_hooks.suggestion_id(ids[i])
        task = suggestion["actions"][0]["resource"]
        assert task["focus"]["reference"] == f"ServiceRequest/draft-{i}"


def _registry(name: str, row: Body, body: Body, args: Body) -> None:
    if name in ("claim_namespace", "decide_namespace"):
        _same(body, row, "namespace", "status", "claimed_by")
        assert body["namespace"] == args.get("namespace", args.get("name"))
    elif name == "set_publisher_type":
        assert body == {"namespace": row["name"], "publisher_type": row["publisher_type"]}
    elif name == "add_publisher_key":
        _same(body, row, "namespace", "key_id")
    elif name == "mint_publisher_token":
        _same(body, row, "id", "name", "namespace", "owner", "expires_at")
    elif name in ("register_site", "decide_site"):
        _same(body, row, "id", "name", "status", "decided_at")
    elif name in ("add_site_key", "revoke_site_key"):
        assert body["id"] == row["site"] == args["site_id"]
        (shown,) = body["keys"]
        _same(shown, row, "key_id", "revoked_at")
        assert shown["compromised"] is bool(row["compromised"])
    else:
        assert body["id"] == args["agent_id"] == f"{row['namespace']}/{row['name']}"
        assert body["version"] == args["version"] == row["version"]
        if name == "review_version":
            _same(body["checked"]["review"], row, "note", "risk_level")
            assert body["digest"] == row["digest"]
        elif name == "recall_version":
            _same(body["yank"], json.loads(row["record"]), "reason", "severity")
        else:
            assert name == "delete_version"
            _same(body["deleted"], row, "reason")


def _store(name: str, row: Body, body: Body, args: Body, ids: list[str]) -> None:
    if name in ("upload_archive", "copy_agent", "edit_version", "complete_upload", "pull_agent"):
        _same(body, row, "agent_id", "digest", "state", "version", "source", "created_at")
        assert row["id"] == ids[0] and body["state"] == "draft"
        if name == "pull_agent":
            assert body["pulled"] == json.loads(row["pulled"])
            assert body["agent_id"] == args["ref"]
        if name == "edit_version":
            assert body["parent_digest"] == args["digest"]
    elif name == "begin_upload":
        _same(body, row, "size", "sha256", "created_at")
        assert body["upload"] == row["id"] == ids[0]
    elif name == "upload_part":
        assert body["upload"] == args["upload_id"] == row["upload_id"]
        assert body["part"] == args["n"] == row["n"]
        assert body["received"] == len(args["data"]) and row["data"] == args["data"]
    elif name in ("add_dataset", "build_improvement"):
        _same(body, row, "id", "digest", "cases", "sha256", "kind")
        assert body["digest"] == args["version"]
        if name == "build_improvement":
            assert body["skipped"] == 0 and body["cases"] == 3
    elif name in ("create_job", "advance_job"):
        _same(body, row, "id", "state", "done", "total", "report_id")
        assert row["report_id"] is None and row["total"] > 1
        if name == "advance_job":
            assert row["id"] == args["job_id"] and row["state"] == "running"
            assert row["done"] == 1 and row["lines"] and row["claim"] is None
        else:
            assert row["done"] == 0 and row["state"] == "queued"
    elif name == "decide_proposed_test":
        _same(body, row, "digest", "state")
        assert body["dataset"] == row["dataset_id"] and body["case"] == row["case_id"]
    elif name in ("add_store_key", "revoke_store_key"):
        _same(body, row, "key_id", "revoked_at")
    elif name in ("promote_version", "retire_promotion"):
        _same(body, row, "id", "digest", "created_at", "retired_at")
    else:
        assert name == "withdraw_version"
        _same(body, row, "org", "digest", "state", "state_at")


def _business(case: Case, db: Session, args: Body, body: Body, key: Body) -> None:
    name = case.name
    ids = key["ids"].split()
    if name == "cds_invoke":
        _hook(db, body, ids)
        return
    if name == "card_feedback":
        (card,) = db.all("SELECT decision_id FROM audit_events WHERE event='card.feedback'")
        assert card["decision_id"] == args["items"][0]["card"]
        assert body == {"recorded": 1}
        return
    if name in ("ask_action", "start", "receipt"):
        (event,) = db.all(
            "SELECT decision_id, payload FROM audit_events WHERE event=? ORDER BY seq DESC LIMIT 1",
            case.events,
        )
        payload = json.loads(event["payload"])
        assert event["decision_id"] == ids[1]
        if name == "ask_action":
            assert body["id"] == payload["action_id"] == ids[0]
            _same(body, payload, "name", "reason", "disposition", "arguments_hash")
            assert "release" not in body
        else:
            assert body["action_id"] == payload["action_id"] == args["action_id"]
            assert body["start_id"] == payload["start_id"]
            if name == "receipt":
                assert body["receipt_id"] == payload["receipt_id"] == ids[0]
                assert body["outcome"] == args["outcome"] == "done"
        return
    if name == "acknowledge_notice":
        assert body == {**notices.notice(), "acknowledged": True, "required": False}
        assert ids == [body["version"]]
        (event,) = db.all("SELECT decision_id FROM audit_events WHERE event='notice.acknowledged'")
        assert event["decision_id"] == notices.chain_id(key["principal"])
        return
    if name == "erase":
        assert body["decision_id"] == args["decision_id"] and body["input"] is True
        notes = db.all(
            "SELECT id, erased_at FROM notes WHERE decision_id=?", (body["decision_id"],)
        )
        assert set(body["notes"]) == {n["id"] for n in notes} and len(notes) == 5
        assert {n["erased_at"] for n in notes} == {body["erased_at"]}
        return

    assert case.count
    rows = db.all(f"SELECT * FROM {case.count}")
    if name == "edit_version":
        rows = [r for r in rows if r["parent_digest"] == args["digest"]]
    (row,) = rows
    if case.registry:
        _registry(name, row, body, args)
    elif case.call.route[1].startswith("/api/store/"):
        _store(name, row, body, args, ids)
        if name in ("advance_job", "create_job"):
            assert not db.all("SELECT 1 FROM eval_reports")
    elif name == "evaluate":
        assert body["run"]["id"] == row["id"] == ids[0]
        assert row["ledger"] and body["agent"]["id"] == row["agent_id"]
    elif name == "hold":
        _same(body, row, "id", "agent_id", "reason", "set_at")
    elif name == "grade":
        assert body == {"remaining": 0} and row["id"] == args["assignment_id"]
        assert row["grades"] and key["result_kind"] == "grade/1/0"
    elif name in ("review", "outcome"):
        assert body["id"] == args["decision_id"] == row["id"]
        label = "final_label" if name == "review" else "observed_label"
        assert body["final_label"] == args["final_label"] == row[label]
    elif name == "feedback":
        _same(body, row, "id", "decision_id", "rating", "created_at")
    elif name in ("approve_automation", "approve_registry_agent"):
        _same(body, row, "id", "agent_id", "agent_digest", "reference")
    elif name == "set_connection":
        assert body["agent_id"] == row["agent_id"]
        assert body["connection"]["endpoint"] == args["endpoint"] == row["endpoint"]
    elif name == "request_access":
        assert body == {"org": row["org"], "requested": True}
        assert row["user_id"] == key["principal"]
    elif name == "handle_access_request":
        _same(body, row, "id", "outcome")
        (member,) = db.all("SELECT id, roles FROM memberships WHERE user_id=?", (row["user_id"],))
        assert body["membership"]["id"] == member["id"]
        assert body["membership"]["roles"] == json.loads(member["roles"])
    elif name in ("accept_invitation", "create_invitation", "set_membership_roles"):
        assert body["org"] == row["org"] and body["roles"] == json.loads(row["roles"])
        if name != "accept_invitation":
            assert body["id"] == row["id"]
        else:
            assert row["accepted_by"] == key["principal"]
    elif name in ("create_api_key", "rotate_api_key"):
        if name == "rotate_api_key":
            assert body["replaces"]["id"] == row["id"] == args["key_id"]
            assert body["id"] == row["replaced_by"]
            (row,) = db.all("SELECT * FROM api_keys WHERE id=?", (body["id"],))
        _same(body, row, "id", "role", "name", "created_at")
    else:
        assert name in ("register_client", "replace_client_keys"), name
        assert body["client_id"] == row["client_id"]
        assert [k["kid"] for k in body["keys"]] == [args["jwks"]["keys"][0]["kid"]]
        if name == "replace_client_keys":
            assert body["tokens_dropped"] == 1 and not db.all("SELECT 1 FROM oauth_tokens")


def check_reply(case: Case, app: Application, key: Body, answer: Answer, again: Answer) -> None:
    """Even two identical replays can both cite the wrong effect. Read the result directly."""
    assert answer.key == again.key == KEY
    if case.call.status == 204:
        assert answer.body is again.body is None and not answer.content and not again.content
        if case.name == "revoke_client":
            with app.store._db.snapshot() as db:
                assert not db.all("SELECT 1 FROM oauth_tokens")
        return
    assert again.replayed and isinstance(again.body, dict)
    if answer.replayed:
        assert answer.body == again.body
    name = case.name
    body = dict(again.body)
    if name not in PROTOCOL:
        assert body.pop("replay") == {
            "complete": not again.unavailable,
            "unavailable": again.unavailable,
        }
    if name == "test_version":
        measured = app.measured[-1]
        digest, passed, failed = key["ids"].split()[2:5]
        assert digest == measured["digest"] == app.args["digest"]
        assert (int(passed), int(failed)) == (measured["passed"], measured["failed"])
        assert measured["passed"] + measured["failed"] == len(measured["cases"]) > 0
        assert again.body == receipt(measured)
        if not answer.replayed:
            assert answer.body == measured
        return
    if name in ONCE:
        assert again.unavailable == {ONCE[name]: "shown_once"} and ONCE[name] not in body
    elif name == "accept_invitation":
        assert again.unavailable == {"selected": "not_kept"} and "selected" not in body
    elif name in ("feedback", "review"):
        assert again.unavailable == {"note": "sealed"} and body.get("note") is None
    elif name in ("decide", "decide_fhir", "fhir_decide"):
        path = "decision.evidence" if name == "decide_fhir" else "evidence"
        assert again.unavailable == {path: "sealed"}
    else:
        assert not again.unavailable, (name, tuple(again.unavailable))
    if name in DECISIONS:
        with app.store._db.snapshot() as db:
            ids = key["ids"].split()
            _decision(db, name, body, ids, replay=True)
            if not answer.replayed:
                _decision(db, name, answer.body, ids, replay=False)
                if name in ("decide_fhir", "smart_decide"):
                    assert answer.body["task"] == body["task"]
        return
    if not answer.replayed:
        expected = dict(answer.body)
        if name in ONCE:
            assert expected.pop(ONCE[name])
        elif name == "accept_invitation":
            assert expected.pop("selected") is True
        elif name in ("feedback", "review"):
            expected["note"] = None
        elif name in ("receipt", "ask_action"):
            expected["repeated"] = True
        assert expected == body, name
    with app.store._db.snapshot() as db:
        _business(case, db, app.args, body, key)
