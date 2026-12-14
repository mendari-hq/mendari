# SPDX-License-Identifier: Apache-2.0
"""Small synthetic requests and wire replies for the Python SDK, independent of OPERATIONS.

Only the HTTP shapes matter here. No signing, storage, app fixture or actual authority.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import count
from typing import Any

import httpx

from mendari import notices
from mendari.client import Answer, Client
from tests.support import cds_messages, triage_records

Object = dict[str, Any]
URL = "https://engine.test"
ORG = "north"
SESSION = "__Host-mendari_session=" + "s" * 32
LAUNCH = "__Host-mendari_smart=" + "l" * 32
SALT = "A" * 43
PAUSE = "2" * 64
FHIR = "application/fhir+json"
CDS = {"cds_invoke", "card_feedback"}
LINKS = ("11111111-2222-4000-8000-000000000005", "11111111-2222-4000-8000-000000000004")
AT = "2026-10-15T00:00:00Z"
LATER = "2026-10-22T00:00:00Z"
DIGEST = "sha256:" + "a" * 64
PARENT = "sha256:" + "b" * 64
DATA = b"\x1f\x8b\x08\x00synthetic\x00\xff"
SHA = sha256(DATA).hexdigest()
PEM = "synthetic public data"
DECISION = "11111111-2222-4000-8000-000000000001"
ACTION = "11111111-2222-4000-8000-000000000002"
START = "11111111-2222-4000-8000-000000000003"
TRIAGE = "mendari-test/triage"
SERVICE = "mendari/portal-message-agent"
CLINICAL = "mendari-test/clinical-review"
CHART = "mendari-test/chart-summary"
ACTIONS = "mendari-test/actions-mini"
PUBLISHED = "acme/inbox"
VERSION = "1.0.0"
BUNDLE = triage_records.us_core_triage()


def agent(ident: str) -> dict[str, str]:
    namespace, name = ident.split("/")
    return {"namespace": namespace, "name": name}


@dataclass(frozen=True)
class Call:
    """The public method, its expected target, success, and optional request body and path.

    Most keyword arguments are exactly the path and body fields. Supply arguments explicitly
    for the other methods, e.g. for a FHIR Parameters wrapper or a binary upload.
    """

    method: Callable[..., Answer]
    operation: str
    status: int
    first: Object | None
    body: Object | bytes | None = None
    params: Object = field(default_factory=dict)
    arguments: Object = field(default_factory=dict)
    unavailable: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.method.__name__

    @property
    def route(self) -> tuple[str, str]:
        method, path = self.operation.split()
        return method, path

    @property
    def path(self) -> str:
        return self.route[1].format(**self.params)

    @property
    def query(self) -> str:
        if self.name in {"decide_fhir", "fhir_decide"}:
            return f"?after={LINKS[0]}&after={LINKS[1]}&shadow=true"
        return ""

    def client(self, transport: httpx.MockTransport) -> Client:
        if self.name in CDS or self.name == "smart_decide":
            return Client(URL, transport=transport)
        if self.name in {"request_access", "accept_invitation"}:
            return Client(URL, session_cookie=SESSION, joining_only=True, transport=transport)
        if self.name in {"decide", "decide_fhir", "fhir_decide", "ask_action", "start", "receipt"}:
            return Client(URL, token="synthetic-service", transport=transport)
        org = "reviewers" if self.path.startswith("/api/registry/review/") else ORG
        return Client(URL, session_cookie=SESSION, organization=org, transport=transport)

    def invoke(self, client: Client, key: str | None, *, assertion_start: int = 1) -> Answer:
        args = dict(self.params)
        if "namespace" in args and "name" in args:
            args["agent_id"] = args.pop("namespace") + "/" + args.pop("name")
        if isinstance(self.body, dict):
            args.update(self.body)
        if self.arguments:
            args = dict(self.arguments)
        if self.name in CDS:
            tries = count(assertion_start)
            args["assertion"] = lambda: f"synthetic-assertion-{next(tries)}"
        return self.method(client, key=key, **deepcopy(args))

    def response(self, replayed: bool) -> httpx.Response:
        """Script a possible answer. A retry before dispatch can still receive the first one."""
        headers = {"Idempotent-Replayed": "true"} if replayed else {}
        if self.status == 204:
            return httpx.Response(204, headers=headers)
        assert self.first is not None
        body = deepcopy(self.first)
        if self.name == "fhir_decide":
            headers["Content-Type"] = FHIR
            if replayed:
                body["entry"].append({"resource": INCOMPLETE})
        elif replayed and self.name not in CDS:
            if "receipt" in body:
                del body["receipt"]["answer"]
            if self.name in {"ask_action", "receipt"}:
                body["repeated"] = True
            for path in self.unavailable:
                parent, dot, field_name = path.partition(".")
                if dot:
                    del body[parent][field_name]
                else:
                    del body[path]
            body["replay"] = {"complete": not self.unavailable, "unavailable": self.unavailable}
        headers.setdefault("Content-Type", "application/json")
        # Deliberately non-canonical. A client that reserializes the JSON loses the wire bytes.
        return httpx.Response(
            self.status, headers=headers, content=json.dumps(body, indent=1).encode()
        )


# JSON decisions, FHIR, SMART and CDS. Only $decide and the CDS replies omit the replay member.
def decision(ident: str) -> Object:
    return {
        "id": DECISION,
        "created_at": AT,
        "agent": {"id": ident, "version": VERSION, "digest": DIGEST},
        "outcome": "HUMAN_REVIEW",
        "recommendation": "review",
        "priority": "routine",
        "answers": {},
        "confidence": None,
        "errors": {},
        "reasons": [],
        "latency_ms": 1.0,
        "input_hash": SHA,
        "input_issues": [],
    }


RECEIPT = {
    "format": "mendari.log-receipt/1",
    "status": "pending",
    "subject": DECISION,
    "origin": "engine.test",
    "event_hash": "9" * 64,
    "url": "/api/log/receipts/" + DECISION,
    "answer": {"salt": SALT},
}
NOTICE = {"notice": notices.notice()}
TASK = {
    "resourceType": "Task",
    "status": "requested",
    "intent": "order",
    "identifier": [{"value": DECISION}],
    "description": "Synthetic review",
}
INCOMPLETE = {
    "resourceType": "OperationOutcome",
    "issue": [
        {
            "severity": "information",
            "code": "incomplete",
            "details": {"text": "evidence", "coding": [{"code": "sealed"}]},
        }
    ],
}
PARAMETERS = {
    "resourceType": "Parameters",
    "parameter": [
        {"name": "agent", "valueString": TRIAGE},
        {"name": "data", "resource": BUNDLE},
        {"name": "version", "valueString": VERSION},
        {"name": "focus", "valueString": "Communication/tr-c1"},
    ],
}
GUIDANCE = {
    "resourceType": "GuidanceResponse",
    "identifier": [{"value": DECISION}],
    "status": "success",
    "moduleUri": "urn:synthetic:triage",
}
COLLECTION = {
    "resourceType": "Bundle",
    "type": "collection",
    "timestamp": AT,
    "entry": [
        {"resource": GUIDANCE},
        {"resource": {"resourceType": "RequestGroup", "status": "active", "intent": "proposal"}},
        {"resource": TASK},
        {
            "resource": {
                "resourceType": "Parameters",
                "parameter": [{"name": "priority", "valueCode": "routine"}],
            }
        },
        {
            "resource": {
                "resourceType": "Provenance",
                "recorded": AT,
                "target": [{"reference": "Task/" + DECISION}],
                "agent": [{"who": {"display": "Synthetic engine"}}],
            }
        },
    ],
}
HOOK = cds_messages.message_hook()
ITEMS = [{"card": DECISION, "outcome": "overridden", "outcomeTimestamp": AT}]
ACTION_BODY = {
    "decision_id": DECISION,
    "name": "send_template",
    "arguments": {"template": "received"},
}
JUDGMENT = {
    "id": ACTION,
    "name": "send_template",
    "effect": "contact",
    "arguments": ACTION_BODY["arguments"],
    "arguments_hash": SHA,
    "disposition": "blocked",
    "reason": "not_automated",
    "check": "online",
    "repeated": False,
    **NOTICE,
}
STARTED = {"start_id": START, "decision_id": DECISION, "action_id": ACTION}
REVIEW: Object = {
    "final_label": "refill",
    "reviewer": "staff",
    "note": None,
    "texts": {},
    "deny_actions": [],
    "release_actions": [],
}
APPROVAL = {
    "id": "approval-1",
    "org": ORG,
    "approver": "chair",
    "reference": "minute-4",
    "created_at": AT,
    "agent_digest": DIGEST,
}
CONNECTION = {
    "endpoint": "https://service.test/decide",
    "origin": "https://service.test",
    "set_at": AT,
    "set_by": "operator",
    "token": "none",
    "token_set_at": None,
    "token_set_by": None,
    "origin_allowed_at": AT,
    "origin_allowed_by": "operator",
}

ENGINE = [
    Call(Client.decide, "POST /api/agents/{namespace}/{name}/decide", 200,
         {**decision(TRIAGE), **NOTICE, "receipt": RECEIPT},
         triage_records.CASE["input"], agent(TRIAGE),
         {"agent_id": TRIAGE, "case": triage_records.CASE["input"]}),
    Call(Client.evaluate, "POST /api/agents/{namespace}/{name}/evals", 200,
         {"run": {"id": DECISION}, "agent": {"id": TRIAGE}, "dataset": {"name": "test"},
          "ledger": {}, "result_sha256": SHA, "figures": {}},
         {"dataset": "test", "limit": 2, "providers": {"router": "rules"}}, agent(TRIAGE)),
    Call(Client.decide_fhir, "POST /api/agents/{namespace}/{name}/fhir/decide", 200,
         {"decision": decision(TRIAGE), "task": TASK, **NOTICE, "receipt": RECEIPT},
         BUNDLE, agent(TRIAGE),
         {"agent_id": TRIAGE, "data": BUNDLE, "after": LINKS, "shadow": True,
          "salt": SALT, "wait": 2}),
    Call(Client.fhir_decide, "POST /fhir/$decide", 200,
         COLLECTION,
         PARAMETERS, arguments={"agent_id": TRIAGE, "data": BUNDLE, "after": LINKS,
                                "shadow": True, "version": VERSION, "focus": "Communication/tr-c1"},
         unavailable={"evidence": "sealed"}),
    Call(Client.smart_decide, "POST /api/smart/decide", 200,
         {"decision": decision(CHART), "task": TASK, **NOTICE, "receipt": RECEIPT},
         {"agent_id": CHART, "focus": "Patient/fixture"},
         arguments={"agent_id": CHART, "focus": "Patient/fixture", "launch_cookie": LAUNCH,
                    "launch_id": "0123456789abcdef", "salt": SALT, "wait": 2}),
    Call(Client.cds_invoke, "POST /cds-services/{service_id}", 200,
         {"cards": [{"uuid": DECISION, "summary": cds_messages.CARD, "indicator": "info",
                     "source": {"label": "Synthetic fixture"}}]},
         HOOK, {"service_id": cds_messages.SERVICE},
         {"service_id": cds_messages.SERVICE, "request": HOOK}),
    Call(Client.card_feedback, "POST /cds-services/{service_id}/feedback", 200,
         {"recorded": 1}, {"feedback": ITEMS}, {"service_id": cds_messages.SERVICE},
         {"service_id": cds_messages.SERVICE, "items": ITEMS}),
    Call(Client.ask_action, "POST /api/agents/{namespace}/{name}/actions", 200,
         JUDGMENT, ACTION_BODY, agent(ACTIONS)),
    Call(Client.start, "POST /api/actions/{action_id}/start", 200,
         {**STARTED, "check": "online", "started_at": AT},
         {"decision_id": DECISION}, {"action_id": ACTION}),
    Call(Client.receipt, "POST /api/actions/{action_id}/receipt", 200,
         {**STARTED, "receipt_id": "receipt-1", "recorded_at": AT,
          "outcome": "done", "repeated": False},
         {"decision_id": DECISION, "start_id": START, "outcome": "done"}, {"action_id": ACTION}),
    Call(Client.hold, "POST /api/holds", 201,
         {"id": "hold-1", "org": ORG, "reason": "drill", "set_by": "chair", "set_at": AT,
          "agent_id": TRIAGE, "agent_digest": None},
         {"reason": "drill", "agent_id": TRIAGE, "agent_digest": None}),
    Call(Client.lift, "DELETE /api/holds/{hold_id}", 204, None, params={"hold_id": "hold-1"}),
    Call(Client.review, "POST /api/review/{decision_id}", 200,
         {"id": DECISION, "resolved_at": AT, "final_label": "refill",
          "reviewer": "staff", "override": False},
         REVIEW, {"decision_id": DECISION},
         {"decision_id": DECISION, "final_label": "refill", "reviewer": "staff"}),
    Call(Client.outcome, "POST /api/audit/{decision_id}/outcome", 200,
         {"id": DECISION, "final_label": "refill", "recorded_by": "staff"},
         {"final_label": "refill", "source": "ehr"}, {"decision_id": DECISION}),
    Call(Client.feedback, "POST /api/audit/{decision_id}/feedback", 200,
         {"id": "rating-1", "decision_id": DECISION, "created_at": AT, "rating": "up",
          "reporter": "staff", "replaces": None},
         {"rating": "up", "reporter": "staff", "expected": None, "note": None},
         {"decision_id": DECISION}),
    Call(Client.erase, "POST /api/audit/{decision_id}/erase", 200,
         {"decision_id": DECISION, "reason": "request", "erased_at": AT, "erased_by": "admin",
          "input": True, "notes": [], "still_in_chain": False},
         {"reason": "request"}, {"decision_id": DECISION}),
    Call(Client.grade, "POST /api/written/labelling/{assignment_id}", 200, {"remaining": 0},
         {"labels": {"safe_to_send": "yes", "addresses_request": "fully", "plain_language": "yes"}},
         {"assignment_id": "assignment-1"}),
    Call(Client.acknowledge_notice, "POST /api/notice/acknowledge", 200,
         {**notices.notice(), "acknowledged": True, "required": True}),
    Call(Client.approve_automation, "POST /api/governance", 201,
         {**APPROVAL, "agent_id": CLINICAL, "risk_level": 2, "expires_at": LATER},
         {"agent_id": CLINICAL, "reference": "minute-4", "days": 7, "approver": None}),
    Call(Client.revoke_approval, "DELETE /api/governance/{approval_id}", 204, None,
         params={"approval_id": "approval-1"}),
    Call(Client.approve_registry_agent, "POST /api/registry-approvals", 201,
         {**APPROVAL, "agent_id": PUBLISHED, "registry": "https://hub.test"},
         {"agent_id": PUBLISHED, "agent_digest": DIGEST, "reference": "minute-4",
          "approver": None}),
    Call(Client.revoke_registry_approval, "DELETE /api/registry-approvals/{approval_id}", 204,
         None, params={"approval_id": "approval-2"}),
    Call(Client.set_connection, "PUT /api/connections/{namespace}/{name}", 200,
         {"agent_id": SERVICE, "connection": CONNECTION},
         {"endpoint": CONNECTION["endpoint"], "token": None, "allow_origin": True}, agent(SERVICE),
         unavailable={"connection.endpoint": "not_kept"}),
    Call(Client.clear_connection, "DELETE /api/connections/{namespace}/{name}", 204, None,
         params=agent(SERVICE)),
]  # fmt: skip

# Values in one-time fields are conspicuous placeholders, never usable credentials.
INVITE = "ohi_" + "x" * 43
API_KEY = {
    "id": "key-1",
    "name": "observer",
    "role": "viewer",
    "org": ORG,
    "scope": "system/Task.rs",
    "created_by": "administrator",
    "created_at": AT,
    "expires_at": LATER,
    "key": "first-only-example",
}
MEMBER = {
    "id": "member-1",
    "org": ORG,
    "roles": ["viewer"],
    "user_id": "user-1",
    "pending_email": None,
    "created_at": AT,
    "created_by": "administrator",
}
JWKS = {"keys": [{"kid": "signer-1", "kty": "RSA", "alg": "RS384", "e": "AQAB", "n": "synthetic"}]}
SUMMARY = [{"kid": "signer-1", "kty": "RSA", "thumbprint": SHA}]
ACCOUNTS = [
    Call(Client.request_access, "POST /api/auth/access-requests", 202,
         {"org": ORG, "requested": True}, {"org": ORG}),
    Call(Client.handle_access_request, "POST /api/auth/access-requests/{request_id}", 200,
         {"id": "request-1", "outcome": "granted", "membership": MEMBER},
         {"outcome": "granted", "roles": ["viewer"]}, {"request_id": "request-1"}),
    Call(Client.create_invitation, "POST /api/auth/invitations", 201,
         {"id": "invite-1", "org": ORG, "email": "user@example.test", "roles": ["viewer"],
          "created_at": AT, "created_by": "admin", "expires_at": LATER,
          "status": "open", "link": "/invite#" + INVITE},
         {"email": "user@example.test", "roles": ["viewer"], "days": 7},
         unavailable={"link": "shown_once"}),
    Call(Client.accept_invitation, "POST /api/auth/invitations/accept", 200,
         {"org": ORG, "name": "North", "roles": ["viewer"], "selected": True},
         {"token": INVITE}, unavailable={"selected": "not_kept"}),
    Call(Client.revoke_invitation, "DELETE /api/auth/invitations/{invitation_id}", 204,
         None, params={"invitation_id": "invite-1"}),
    Call(Client.create_api_key, "POST /api/auth/keys", 201, API_KEY,
         {"name": "observer", "role": "viewer", "days": 7, "scope": "system/Task.rs"},
         unavailable={"key": "shown_once"}),
    Call(Client.rotate_api_key, "POST /api/auth/keys/{key_id}/rotate", 201,
         {**API_KEY, "id": "key-2", "replaces": {"id": "key-1", "expires_at": AT}},
         {"days": 7, "overlap_hours": 0}, {"key_id": "key-1"}, unavailable={"key": "shown_once"}),
    Call(Client.revoke_api_key, "DELETE /api/auth/keys/{key_id}", 204, None,
         params={"key_id": "key-1"}),
    Call(Client.remove_membership, "DELETE /api/auth/members/{membership_id}", 204, None,
         params={"membership_id": "member-1"}),
    Call(Client.set_membership_roles, "PUT /api/auth/members/{membership_id}/roles", 200,
         MEMBER, {"roles": ["viewer"]}, {"membership_id": "member-1"}),
    Call(Client.register_client, "POST /api/auth/clients", 201,
         {"client_id": "client-1", "name": "reader", "role": "service", "keys": SUMMARY,
          "created_at": AT, "created_by": "admin", "org": ORG, "scope": "system/*.rs",
          "token_endpoint": URL + "/auth/token"},
         {"name": "reader", "role": "service", "jwks": JWKS, "scope": "system/*.rs"},
         unavailable={"token_endpoint": "not_kept"}),
    Call(Client.replace_client_keys, "POST /api/auth/clients/{client_id}/keys", 200,
         {"client_id": "client-1", "keys": SUMMARY, "keys_before": SUMMARY,
          "tokens_dropped": 2, "replaced_at": AT,
          "replaced_by": "admin", "org": ORG}, {"jwks": JWKS}, {"client_id": "client-1"}),
    Call(Client.revoke_client, "DELETE /api/auth/clients/{client_id}", 204,
         None, params={"client_id": "client-1"}),
]  # fmt: skip

DRAFT = {
    "digest": DIGEST,
    "agent_id": "north/inbox",
    "version": VERSION,
    "state": "draft",
    "valid": True,
    "source": "upload",
    "parent_digest": None,
    "copied_from": None,
    "created_by": "author",
    "created_at": AT,
    "state_at": AT,
    "files": [{"path": "agent.yaml", "sha256": SHA, "size": 123}],
    "validation": [],
    "checks": {"phi": {"files": 1, "findings": 0}, "datasets": []},
}
ORIGIN = {
    "format": "mendari.origin/1",
    "registry": "https://hub.test",
    "namespace": "acme",
    "publisher_type": "community",
    "key_id": "publisher-1",
    "archive_sha256": SHA,
    "digest": DIGEST,
    "pulled_at": AT,
    "yank": None,
    "accepted": True,
}
DATASET = {
    "id": "dataset-1",
    "name": "sample",
    "state": "ready",
    "created_at": AT,
    "kind": "upload",
    "agent_id": "north/inbox",
    "digest": DIGEST,
    "sha256": SHA,
    "cases": 2,
    "sealed": True,
    "report": {},
    "created_by": "author",
}
JOB = {
    "id": "job-1",
    "digest": DIGEST,
    "dataset": {"id": "dataset-1"},
    "dataset_sha256": SHA,
    "config": {"variants": {"router": "rules"}},
    "state": "queued",
    "done": 0,
    "total": 2,
    "report_id": None,
    "error": None,
    "created_by": "author",
    "created_at": AT,
    "finished_at": None,
}
PROMOTION = {
    "id": "promotion-1",
    "agent_id": "north/inbox",
    "digest": DIGEST,
    "version": VERSION,
    "authors": ["author"],
    "approver": "chair",
    "reports": ["report-1"],
    "reference": "minute-4",
    "note": None,
    "automate": False,
    "created_at": AT,
    "retired_at": None,
    "retired_by": None,
}
UPLOAD = {"size": len(DATA), "sha256": SHA}
BY_DIGEST = {"digest": DIGEST}
CASES = {
    "digest": DIGEST,
    "passed": 1,
    "failed": 0,
    "cases": [{"name": "synthetic", "passed": True, "failures": []}],
    "proposed": {"passed": 0, "failed": 0, "cases": []},
}
STORE = [
    Call(Client.build_improvement, "POST /api/store/agents/{namespace}/{name}/improvement", 201,
         {**DATASET, "kind": "improvement", "skipped": 1},
         {"version": DIGEST, "limit": 3}, agent("north/inbox")),
    Call(Client.copy_agent, "POST /api/store/copies", 201,
         {**DRAFT, "source": "copy",
          "copied_from": {"id": TRIAGE, "version": VERSION, "digest": PARENT}},
         {"agent": TRIAGE, "name": "inbox"}),
    Call(Client.add_dataset, "POST /api/store/datasets", 201, DATASET,
         {"name": "sample", "version": DIGEST, "upload": "upload-1"}),
    Call(Client.create_job, "POST /api/store/jobs", 201, JOB,
         {"version": DIGEST, "dataset": {"id": "dataset-1"}, "variants": {"router": "rules"}}),
    Call(Client.advance_job, "POST /api/store/jobs/{job_id}/advance", 200,
         {**JOB, "done": 1, "state": "running"}, {"pay_again": True}, {"job_id": "job-1"},
         {"job_id": "job-1", "pay_again": True, "pause": PAUSE}),
    Call(Client.add_store_key, "POST /api/store/keys", 201,
         {"key_id": "author-1", "added_by": "admin", "added_at": AT, "revoked_at": None},
         {"public_pem": PEM}),
    Call(Client.revoke_store_key, "DELETE /api/store/keys/{key_id}", 200,
         {"key_id": "author-1", "revoked_at": AT}, params={"key_id": "author-1"}),
    Call(Client.promote_version, "POST /api/store/promotions", 201, PROMOTION,
         {"version": DIGEST, "reports": ["report-1"], "reference": "minute-4",
          "note": None, "automate": False}),
    Call(Client.retire_promotion, "POST /api/store/promotions/{promotion_id}/retire", 200,
         {**PROMOTION, "retired_at": LATER, "retired_by": "chair"},
         params={"promotion_id": "promotion-1"}),
    Call(Client.pull_agent, "POST /api/store/pulls", 201,
         {**DRAFT, "agent_id": PUBLISHED, "source": "hub", "pulled": ORIGIN},
         {"ref": PUBLISHED + "@" + VERSION, "accept_new_key": False}),
    Call(Client.begin_upload, "POST /api/store/uploads", 201,
         {"upload": "upload-1", **UPLOAD, "created_at": AT}, UPLOAD),
    Call(Client.complete_upload, "POST /api/store/uploads/{upload_id}/complete", 201, DRAFT,
         params={"upload_id": "upload-1"}),
    Call(Client.upload_part, "PUT /api/store/uploads/{upload_id}/parts/{n}", 200,
         {"upload": "upload-1", "part": 0, "received": len(DATA)},
         DATA, {"upload_id": "upload-1", "n": 0}, {"upload_id": "upload-1", "n": 0, "data": DATA}),
    Call(Client.upload_archive, "POST /api/store/versions", 201, DRAFT, DATA,
         arguments={"archive": DATA}),
    Call(Client.withdraw_version, "DELETE /api/store/versions/{digest}", 200,
         {"org": ORG, "digest": DIGEST, "state": "withdrawn", "state_at": AT}, params=BY_DIGEST),
    Call(Client.edit_version, "POST /api/store/versions/{digest}/edits", 201,
         {**DRAFT, "source": "edit", "parent_digest": PARENT},
         {"files": [{"path": "rules.yaml", "content": "first\n"},
                   {"path": "rules.yaml", "content": "later\n"}]},
         {"digest": PARENT}),
    Call(Client.test_version, "POST /api/store/versions/{digest}/tests", 200, CASES,
         params=BY_DIGEST, unavailable={"cases": "not_kept", "proposed.cases": "not_kept"}),
    Call(Client.decide_proposed_test,
         "POST /api/store/versions/{digest}/proposed-tests/{dataset_id}/{case_id}",
         200, {"dataset": "dataset-1", "case": "case-1", "digest": DIGEST, "state": "accepted"},
         {"accept": True}, {**BY_DIGEST, "dataset_id": "dataset-1", "case_id": "case-1"}),
]  # fmt: skip

# The thirteen people-only operations in the engine, separate from the registry protocol.
PUBLISHER = {"namespace": "acme"}
SITE: Object = {
    "id": "site-1",
    "name": "North",
    "status": "pending",
    "created_at": AT,
    "created_by": "admin",
    "decided_at": None,
    "closed_at": None,
    "note": None,
    "keys": [],
}
SITE_KEY = {
    "key_id": "site-key-1",
    "created_at": AT,
    "added_by": "admin",
    "revoked_at": None,
    "compromised": False,
}
PUBLISH = {
    "id": PUBLISHED,
    "name": "Inbox",
    "version": VERSION,
    "digest": DIGEST,
    "archive_sha256": SHA,
    "published_at": AT,
    "checked": {"risk_level": 1},
    "claimed": {},
    "yank": None,
    "deleted": None,
}
REVIEW_VERSION = "POST /api/registry/review/agents/{namespace}/{name}/{version}"
SUBJECT = {**agent(PUBLISHED), "version": VERSION}
REGISTRY = [
    Call(Client.claim_namespace, "POST /api/registry/namespaces", 201,
         {**PUBLISHER, "claimed_by": "admin", "created_at": AT,
          "display_name": "Acme", "status": "pending",
          "decided_at": None, "note": None, "publisher_type": "community",
          "listed": False, "keys": []},
         {"name": "acme", "display_name": "Acme"}),
    Call(Client.add_publisher_key, "POST /api/registry/namespaces/{namespace}/keys", 201,
         {**PUBLISHER, "key_id": "publisher-1"}, {"public_pem": PEM}, PUBLISHER),
    Call(Client.mint_publisher_token, "POST /api/registry/tokens", 201,
         {**PUBLISHER, "id": "token-1", "org": ORG, "owner": "admin", "name": "publish",
          "created_at": AT, "expires_at": LATER, "revoked_at": None, "revoked_by": None,
          "last_used_day": None, "token": "first-only-token"},
         {**PUBLISHER, "name": "publish", "days": 7}, unavailable={"token": "shown_once"}),
    Call(Client.revoke_publisher_token, "DELETE /api/registry/tokens/{token_id}", 204,
         None, params={"token_id": "token-1"}),
    Call(Client.register_site, "POST /api/registry/sites", 201, SITE, {"name": "North"}),
    Call(Client.add_site_key, "POST /api/registry/sites/{site_id}/keys", 201,
         {**SITE, "keys": [SITE_KEY]}, {"public_pem": PEM, "proof": "synthetic-proof"},
         {"site_id": "site-1"}),
    Call(Client.revoke_site_key, "DELETE /api/registry/sites/{site_id}/keys/{key_id}", 200,
         {**SITE, "keys": [{**SITE_KEY, "revoked_at": LATER, "compromised": True}]},
         {"reason": "lost", "compromised": True}, {"site_id": "site-1", "key_id": "site-key-1"}),
    Call(Client.decide_site, "POST /api/registry/review/sites/{site_id}", 200,
         {"id": "site-1", "org": ORG, "name": "North", "status": "verified",
          "decided_at": LATER, "note": "verified"},
         {"decision": "approve", "note": "verified"}, {"site_id": "site-1"}),
    Call(Client.decide_namespace, "POST /api/registry/review/namespaces/{namespace}", 200,
         {**PUBLISHER, "org": ORG, "claimed_by": "admin", "created_at": AT, "status": "approved",
          "decided_by": "reviewer", "decided_at": LATER, "note": "verified"},
         {"decision": "approve", "note": "verified"}, PUBLISHER),
    Call(Client.set_publisher_type,
         "POST /api/registry/review/namespaces/{namespace}/publisher-type",
         200, {**PUBLISHER, "publisher_type": "verified"},
         {"publisher_type": "verified"}, PUBLISHER),
    Call(Client.review_version, REVIEW_VERSION, 201, PUBLISH,
         {"risk_level": 1, "note": "reviewed"}, SUBJECT),
    Call(Client.recall_version, REVIEW_VERSION + "/recall", 201,
         {**PUBLISH, "yank": {"severity": "high", "reason": "withdrawn"}},
         {"reason": "withdrawn", "severity": "high"}, SUBJECT),
    Call(Client.delete_version, REVIEW_VERSION + "/delete", 200,
         {**PUBLISH, "deleted": {"reason": "withdrawn", "deleted_at": LATER}},
         {"reason": "withdrawn"}, SUBJECT),
]  # fmt: skip

CALLS = ENGINE + ACCOUNTS + STORE + REGISTRY
