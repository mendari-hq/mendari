# SPDX-License-Identifier: Apache-2.0
"""The reserved FHIR and SMART decisions (ADR-0037 §2, ADR-0039 §5).

The decision id is drawn at reservation. Before any provider runs, bind the mapped
input and configuration to that reservation, plus the ranges of input findings.
The SMART form also identifies the proven target shape and public notice version.
The record holds the answers, refusal flag and full precision of Task.confidence.

Reconstruct only from the scoped immutable decision and a matching request. The
Task is a proposal from the original mapping, never today's Task from FHIR search.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from functools import partial
from typing import Any, Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from mendari import log_format, notices
from mendari.core import idempotency
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.audit import AuditStore, DecisionReplay
from mendari.core.canonical import canonical
from mendari.core.connections import ConnectionRefused, ConnectionStore
from mendari.core.decision import Decision, DecisionResult, kept_as_json
from mendari.core.idempotency import Claim, ClaimFenced, KeyRefused, KeyRow, Replay
from mendari.core.log.receipts import Receipts
from mendari.core.site_codes import SiteCodeMap, SiteCodeMaps
from mendari.core.spec import Outcome, Priority
from mendari.core.text import well_formed
from mendari.errors import AgentNotFoundError, AgentValidationError, FhirError, SmartError
from mendari.providers import ENDPOINT_ENVS, Answer, ProviderInfo
from mendari.providers.deadline import due
from mendari.server.errors import error_response, operation_outcome
from mendari.server.idempotency import REPLAYED_HEADER, KeyGone, replayed_receipt
from mendari.server.log_routes import SALT_HEADER
from mendari.server.shared import NOTICE
from mendari.server.smart_replay import SMART_DECIDE, session_of, smart_work
from mendari.standards import audit_fhir, decide_op
from mendari.standards.fhir import FhirAdapter, iter_entries

JSON_ROUTE = "/api/agents/{namespace}/{name}/fhir/decide"
OPERATION = "/fhir/$decide"
MEDIA = "application/fhir+json"
# Decision.decide puts the standards findings first, followed by the schema
# findings. Each list is capped at ten. These positions refer only to reasons
# already in the decision record, including its redactions.
_KIND = re.compile(r"fhir/1/([0-9]|10)/([0-9]|10)")
_SMART_KIND = re.compile(
    r"smart/1/([0-9]|10)/([0-9]|10)/(relative|absolute|omit)/[A-Za-z0-9._-]{1,64}"
)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_CHANGED = (
    "The reserved decision's inputs or configuration changed. "
    "Reconcile the earlier request before deciding again."
)


def configuration(
    decision: Decision, site: SiteCodeMap | None, connection: Mapping[str, Any] | None
) -> tuple[str, ...]:
    """The resolved decision configuration in the original FHIR binding order."""
    agent = decision.agent
    return (
        agent.id,
        agent.version,
        agent.digest,
        decision.promotion or "",
        decision.fhir_validation,
        canonical(None if site is None else site.stamp()),
        canonical([asdict(i) for i in decision.provider_info.values()]),
        canonical([os.environ.get(name, "") for name in ENDPOINT_ENVS]),
        canonical(connection),
    )


@contextmanager
def original_work() -> Iterator[bool]:
    """A previously bound request must still resolve its agent, version and mapping."""
    claim = idempotency.claimed("decision")
    resuming = claim is not None and len(claim.ids) > 1
    try:
        yield claim is not None
    except (AgentNotFoundError, AgentValidationError, FhirError):
        if resuming:
            raise HTTPException(409, _CHANGED) from None
        raise


def _request_object(body: bytes) -> dict[str, Any]:
    """The JSON object both JSON and FHIR replay envelopes carry."""
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        raise KeyRefused("expected a JSON request") from None
    if not isinstance(parsed, dict):
        raise KeyRefused("expected a JSON object")
    return parsed


@dataclass(frozen=True)
class FhirDecisions:
    store: AuditStore
    installed_by_digest: Mapping[str, Agent]
    maps: SiteCodeMaps | None
    connections: ConnectionStore | None
    receipts: Receipts
    deadline_s: float

    def original_agent(
        self, versions: AgentStore | None, org: str, record: Mapping[str, Any]
    ) -> Agent | None:
        """A retired version is still retrievable by organization and exact digest."""
        ref = record["agent"]
        agent = self.installed_by_digest.get(ref["digest"])
        if record.get("promotion"):
            if versions is None:
                return None
            try:
                agent = versions.load(org, ref["digest"])
            except (StoreError, AgentValidationError, OSError):
                return None
        if agent is None or (agent.id, agent.version, agent.digest) != (
            ref["id"],
            ref["version"],
            ref["digest"],
        ):
            return None
        return agent

    def request(
        self,
        request: Request,
        template: str,
        params: Mapping[str, Any],
        body: bytes,
        secret: bytes,
    ) -> FhirRequest:
        """Check protocol fields not covered by the ordinary JSON fingerprint."""
        if len(request.headers.getlist("idempotency-key")) != 1:
            raise KeyRefused("send exactly one Idempotency-Key")
        if len(request.headers.getlist("content-type")) > 1:
            raise KeyRefused("send only one Content-Type")
        if template != OPERATION:
            salts = request.headers.getlist(SALT_HEADER)
            if salts:
                try:
                    if len(salts) != 1:
                        raise KeyRefused("send only one answer salt")
                    log_format.read_salt(salts[0])
                except log_format.LogRefused:
                    raise KeyRefused("invalid answer salt") from None
        parsed = _request_object(body)
        agent_id = None
        if template == JSON_ROUTE:
            agent_id = f"{params['namespace']}/{params['name']}"
        elif template == SMART_DECIDE:
            agent_id = parsed.get("agent_id")
        return FhirRequest(
            self,
            getattr(request.app.state, "agent_store", None),
            secret,
            "bundle" if template == OPERATION else "json",
            agent_id,
            parsed,
            request if template == SMART_DECIDE else None,
        )


@dataclass(frozen=True)
class FhirRequest:
    routes: FhirDecisions
    versions: AgentStore | None
    secret: bytes = field(repr=False)
    form: Literal["json", "bundle"]
    agent_id: str | None = field(repr=False)
    body: dict[str, Any] = field(repr=False)
    smart: Request | None = field(repr=False)

    def launch_refusal(self) -> Response | None:
        """A lost launch outside the route still gets a normal SMART refusal."""
        if self.smart is not None:
            try:
                session_of(self.smart, smart_work(self.smart).auth, fresh=True)
            except SmartError as error:
                return error_response(SMART_DECIDE, error.status, error)
        return None

    def fingerprint(
        self,
        method: str,
        template: str,
        params: Mapping[str, Any],
        query: Sequence[tuple[str, str]],
        body: bytes,
    ) -> str:
        """Keep the effective order of repeated links and of a prefetch's resources.

        FHIR resources are canonical JSON objects. A prefetch is also traversed
        in insertion order, so a different first Patient must never match.
        """
        after = [v for k, v in query if k == "after"]
        other = [(k, v) for k, v in query if k != "after"]
        ordered = dict(params)
        if after:
            ordered["after"] = canonical(after)
        if self.smart is not None:
            ordered["launch"] = smart_work(self.smart).context
        elif self.form == "json" and "resourceType" not in self.body:
            # Let the normal structural check give its own OperationOutcome.
            with suppress(FhirError):
                ordered["prefetch"] = canonical(list(iter_entries(self.body)))
        try:
            return idempotency.fingerprint(self.secret, method, template, ordered, other, body)
        except (UnicodeError, RecursionError):
            raise KeyRefused("the body is not valid JSON text") from None

    def _reference(self, row: KeyRow, kind: str, work: str) -> str:
        """Detect a substituted subject, even another decision by the same caller."""
        return idempotency._keyed(
            self.secret,
            "fhir-decision/1",
            row.org,
            row.principal,
            row.key_hash,
            row.route,
            row.fingerprint,
            row.ids[0],
            kind,
            work,
        )

    def valid(self, row: KeyRow) -> bool:
        """Only one reserved engine id, with the two digests once bound."""
        if row.parts != 1 or not row.ids:
            return False
        try:
            if str(uuid.UUID(row.ids[0])) != row.ids[0]:
                return False
        except ValueError:
            return False
        if row.state == "committed":
            if row.status != 200:
                return False
        elif row.state not in ("reserved", "released") or row.status is not None:
            return False
        elif row.result_kind == "decision":
            return len(row.ids) == 1
        pattern = _SMART_KIND if self.smart is not None else _KIND
        return (
            len(row.ids) == 3
            and pattern.fullmatch(row.result_kind) is not None
            and _DIGEST.fullmatch(row.ids[1]) is not None
            and row.ids[2] == self._reference(row, row.result_kind, row.ids[1])
        )

    def prepare(self, claim: Claim, row: KeyRow) -> None:
        """The route still runs under the ordinary decision claim (including its guard)."""
        # A previous SMART owner may have reached the EHR before mapping the input.
        claim.upstream = len(row.ids) > 1 or (self.smart is not None and row.generation > 0)
        claim.decision_deadline = due(self.routes.deadline_s)
        claim.before_decision = partial(self._bind, row)

    def _bind(
        self,
        row: KeyRow,
        claim: Claim,
        decision: Decision,
        mapped: Mapping[str, Any],
        standards: int,
        schema: int,
    ) -> None:
        agent = decision.agent
        site = decision.site_map()
        connections = self.routes.connections
        connection = None
        if connections is not None and decision.agent_providers():
            try:
                connection, claim.connection_for = connections.for_decision(row.org, agent.id)
            except ConnectionRefused:
                raise HTTPException(409, _CHANGED) from None
        kind = f"fhir/1/{standards}/{schema}"
        extra: tuple[str, ...] = ()
        if self.smart is not None:
            launch = smart_work(self.smart)
            session_of(self.smart, launch.auth, fresh=True)  # the EHR reads can outlive the launch
            kind = f"smart/1/{standards}/{schema}/{launch.target}/{notices.VERSION}"
            extra = (launch.declaration,)
        work = idempotency._keyed(
            self.secret,
            "fhir-work/1",
            row.ids[0],
            row.fingerprint,
            *configuration(decision, site, connection),
            canonical(kept_as_json(mapped)),
            *extra,
        )
        if len(row.ids) > 1:
            if row.result_kind != kind or row.ids[1] != work:
                raise HTTPException(409, _CHANGED)
            claim.committed_kind = kind
            return
        references = (work, self._reference(row, kind, work))
        if not claim.keys.bind_decision(row, kind, references):
            claim.fenced = True
            raise ClaimFenced("this request's decision reservation changed")
        claim.committed_kind = kind
        claim.answered_ids = (*row.ids, *references)

    def replay(self, row: KeyRow) -> Response:
        """Choose the matched route's wire format, including a terminal FHIR error."""
        answer = self._original(row)
        if isinstance(answer, Response):
            return answer
        if answer is None or answer.gone:
            message = (
                "the original decision cannot be verified"
                if answer is None
                else "the request's content was erased, and its answer will not be rebuilt"
            )
            if self.smart is not None:
                return error_response(SMART_DECIDE, 410, KeyGone(message))
            return operation_outcome(410, [{"code": "deleted", "diagnostics": message}])
        return JSONResponse(answer.replayed(), headers={REPLAYED_HEADER: "true"})

    def _original(self, row: KeyRow) -> Replay | Response | None:
        """An OperationOutcome when even a safely targeted proposal is unavailable."""
        try:
            history = self.routes.store.replay_decision(row.ids[0], fhir=self.form)
        except (ValueError, KeyError, TypeError, RecursionError):
            return None  # malformed reference or damaged immutable history
        if history is None or history.gone:
            return history
        if history.creation is None or history.created is None:
            return None
        record = history.body
        _, _, start, length, *details = row.result_kind.split("/")
        notice = NOTICE
        target = "omit"
        if self.smart is not None:
            target, version = details
            text = notices.NOTICE if version == notices.VERSION else notices.VERSIONS.get(version)
            if text is None:
                return None
            notice = {"notice": {"version": version, "text": text}}
        end = int(start) + int(length)
        if bool(end) != history.refused or end > len(record["reasons"]):
            return None
        ref = record["agent"]
        focus = None
        data = self.body
        if self.form == "bundle":
            try:
                asked = decide_op.parse(self.body)
                if asked.agent != ref["id"] or asked.version not in (None, ref["version"]):
                    return None
                data = asked.data
                focus = decide_op.focus_in(data, asked.focus)
            except FhirError:
                return _no_proposal(row.ids[0])
        elif self.agent_id != ref["id"]:
            return None

        agent = self.routes.original_agent(self.versions, row.org, record)
        if self.form == "json" and "actions" not in record:
            if agent is None:
                history.unavailable["actions"] = "not_kept"
            elif agent.manifest.actions:
                record["actions"] = []
        maps = self.routes.maps
        site = maps.for_org(row.org) if maps and record.get("site_codes") else None
        task = None
        if agent is not None and (site.stamp() if site else None) == record.get("site_codes"):
            try:
                adapter = FhirAdapter.for_agent(agent)
                indexed: Mapping[str, Any]
                if self.smart is not None:
                    indexed = smart_work(self.smart).references(
                        self.smart, adapter.mapping.focus, self.body["focus"], target
                    )
                else:
                    indexed = adapter.index(
                        well_formed(data),
                        focus=well_formed(focus),
                        site_codes=None if site is None else site.sets,
                    )
                result = for_rendering(agent, history)
                proposed = adapter.to_task(result, indexed)
                if "for" in proposed or "focus" in proposed:
                    task = proposed
            except (FhirError, AgentValidationError, OSError):
                # A missing original mapping can never justify a new work item.
                pass
        if self.form == "json":
            receipt = replayed_receipt(self.routes.receipts, row.ids[0], history.created)
            answer = Replay(body={"decision": record, **notice, "receipt": receipt})
            answer.unavailable = {f"decision.{k}": v for k, v in history.unavailable.items()}
            if task is None:
                answer.unavailable["task"] = "not_kept"
            else:
                answer.body["task"] = task
                if "reasons" in history.unavailable:
                    answer.unavailable["task.note"] = "not_kept"
            return answer

        if task is None or agent is None:
            return _no_proposal(row.ids[0])
        bundle = decide_op.response(
            result,
            task,
            agent,
            audit_fhir.provenance(history.creation),
            data,
            schema_findings=result.reasons[int(start) : end],
            unavailable=history.unavailable,
        )
        return JSONResponse(bundle, media_type=MEDIA, headers={REPLAYED_HEADER: "true"})


def _no_proposal(decision_id: str) -> Response:
    """A committed operation whose original Task cannot be bound safely."""
    message = f"Decision {decision_id} was recorded. Its original proposed Task is unavailable."
    return operation_outcome(
        409, [{"code": "incomplete", "diagnostics": message}], {REPLAYED_HEADER: "true"}
    )


def for_rendering(agent: Agent, history: DecisionReplay) -> DecisionResult:
    """Only the inputs of the two renderers. No policy, providers, outputs or actions.

    The record has sorted JSON keys. Restore declaration order for FHIR arrays.
    The Task rounds the original primary confidence to four places, which can
    differ from rounding the record's already rounded six-place number.
    """
    record = history.body
    answers = {}
    for provider in agent.manifest.providers.values():
        for key in provider.answers:
            item = record["answers"].get(key)
            if item is None:
                continue
            confidence = history.confidence if key == record["primary"] else item["confidence"]
            if confidence is None:
                raise FhirError("the recorded answer has no confidence")
            answers[key] = Answer(
                question=key,
                label=item["label"],
                confidence=confidence,
                probabilities={
                    label: item["probabilities"][label]
                    for label in agent.manifest.questions[key].labels
                    if label in item["probabilities"]
                },
                provider=ProviderInfo(**item["provider"]),
                evidence=tuple(item["evidence"]),
                value=item.get("value"),
            )
    return DecisionResult(
        id=record["id"],
        created_at=record["created_at"],
        agent_id=agent.id,
        agent_version=agent.version,
        agent_digest=agent.digest,
        primary=record["primary"],
        outcome=Outcome(record["outcome"]),
        recommendation=record["recommendation"],
        priority=Priority(record["priority"]),
        answers=answers,
        reasons=tuple(record["reasons"]),
        fallback=record["fallback"],
        errors=record["errors"],
        rule=record["rule"],
        latency_ms=record["latency_ms"],
        cost_usd=record["cost_usd"],
        input_tokens=record["usage"]["input_tokens"],
        output_tokens=record["usage"]["output_tokens"],
        input_hash=record["input_hash"],
        input_issues=tuple(record["input_issues"]),
        rejected=history.refused,
    )
