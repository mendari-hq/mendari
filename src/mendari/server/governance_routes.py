# SPDX-License-Identifier: Apache-2.0
"""Governance: an organization's approvals for automation, its approvals of agents pulled from
a registry, and its automation holds (`/api/governance`, `/api/registry-approvals`,
`/api/holds`).

An approval or a hold only ever changes what `core/policy.py` allows: policy only lowers
automation, and nothing here loosens a gate. Whoever wrote a version of an organization's
store does not approve it (`refuse_own_version`).

A hold is tried until it holds (ADR-0029): it is a chained write, and meets the bounds every
write meets, but stopping automation is the one write that must not be shed, so a hold that
meets a busy store is tried again for `HOLD_TRIES_S` before the route answers that it could not.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from mendari.core import clock, idempotency, ids
from mendari.core.agent import Agent
from mendari.core.audit import HOLD_TRIES_S, AuditStore
from mendari.core.db import retried
from mendari.errors import HubError, ReviewError
from mendari.providers.deadline import within_stop
from mendari.server.auth import Auth, org_of
from mendari.server.shared import AgentFilter, acting_as, log_event, operators_hold, principal_of


class RegistryApprovalRequest(BaseModel):
    agent_id: str = Field(min_length=3, max_length=200, title="Agent id")
    # The digest the approver reviewed: the approval names exactly it.
    agent_digest: str = Field(min_length=8, max_length=100, title="Agent digest")
    reference: str = Field(min_length=3, max_length=300, description="e.g. committee minutes")
    approver: str | None = Field(
        default=None,
        max_length=200,
        description="open mode only, an identifier (no spaces, at most 100 characters); with "
        "sign-in on, the approval is recorded for whoever is signed in",
    )


class ApprovalRequest(BaseModel):
    agent_id: str = Field(min_length=3, max_length=200, title="Agent id")
    reference: str = Field(min_length=3, max_length=300, description="e.g. committee minutes")
    days: int = Field(default=180, ge=1, le=365, description="how long the approval lasts")
    approver: str | None = Field(
        default=None,
        max_length=200,
        description="open mode only, an identifier (no spaces, at most 100 characters); with "
        "sign-in on, the approval is recorded for whoever is signed in",
    )


class HoldRequest(BaseModel):
    agent_id: str | None = Field(default=None, max_length=200, title="Agent id")
    agent_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$", title="Agent digest"
    )
    reason: str = Field(min_length=1, max_length=200)


def add_governance_routes(
    app: FastAPI,
    auth: Auth,
    store: AuditStore,
    *,
    agents: dict[str, Agent],
    agent_or_404: Callable[[str], Agent],
    promoted_here: Callable[[], dict[str, tuple[Agent, str, bool]]],
    forget_holds: Callable[[], None],
) -> None:
    """Mount the governance routes. `agents` are those served from disk and `promoted_here`
    the caller's organization's promoted store versions (`server/serving.py`); `forget_holds`
    makes a hold set or lifted here take effect at once on this instance."""

    def refuse_own_version(request: Request, agent: Agent) -> None:
        """Separation of duties reaches the automation approvals too (LP-20h review): whoever
        wrote a version of an organization's store, or added it from a registry, or made a
        version it was made from, does not approve it for automation; someone else does."""
        principal = principal_of(request)
        if principal.kind == "open" or agent.id in agents or agent.id not in promoted_here():
            return  # not a version of this organization's store
        if principal.id in app.state.agent_store.authors(org_of(principal), agent.digest):
            raise HTTPException(
                403,
                "the author of a store version, or whoever added it from a registry, does not "
                "approve it: someone else does",
            )

    @app.get(
        "/api/governance",
        tags=["Governance"],
        summary="List automation approvals",
    )
    def governance(agent_id: AgentFilter = None) -> dict[str, Any]:
        """Approvals for this organization, and what an agent's risk level allows."""
        found = store.approvals(agent_id)
        if agent_id is None:
            return {"approvals": found}
        agent = agent_or_404(agent_id)
        level = int(agent.manifest.risk.level)
        active = store.active_approval(agent.id, agent.digest)
        return {
            "agent_id": agent.id,
            "risk_level": level,
            "digest": agent.digest,
            "approvable": level in (2, 3),
            "active": active,
            "approvals": found,
        }

    @app.post(
        "/api/governance",
        status_code=201,
        tags=["Governance"],
        summary="Approve automation",
    )
    def approve(request: Request, body: ApprovalRequest) -> dict[str, Any]:
        """Record an organization's approval for a risk level 2 or 3 agent to automate (ADR-0002): a
        reference (e.g. committee minutes) and how long it lasts. It applies to exactly this
        agent version (its digest)."""
        agent = agent_or_404(body.agent_id)
        approver = acting_as(request, body.approver, "approver")
        refuse_own_version(request, agent)
        expires = clock.utc_now() + timedelta(days=body.days)
        approval = store.approve_automation(
            agent_id=agent.id,
            agent_digest=agent.digest,
            risk_level=int(agent.manifest.risk.level),
            approver=approver or "",
            reference=body.reference,
            expires_at=expires.isoformat(timespec="seconds"),
        )
        log_event(request, "governance.approved", ids=[str(approval["id"])])
        return approval

    @app.delete(
        "/api/governance/{approval_id}",
        status_code=204,
        tags=["Governance"],
        summary="Revoke an approval",
    )
    def revoke(request: Request, approval_id: str) -> Response:
        """Revoke an approval; the agent's automation falls back to its risk-level cap."""
        if not store.revoke_approval(approval_id, revoked_by=principal_of(request).actor):
            raise HTTPException(404, "no such approval")
        log_event(request, "governance.revoked", ids=[approval_id])
        return Response(status_code=204)

    @app.get(
        "/api/registry-approvals",
        tags=["Governance"],
        summary="List approvals of agents from a registry",
    )
    def registry_approvals(agent_id: AgentFilter = None) -> dict[str, Any]:
        """An agent pulled from a registry never automates until your organization approves its
        exact digest, at every risk level (a risk level 2 or 3 agent needs its governance
        approval too). Your organization's approvals, and for `agent_id` where it came from."""
        found = store.registry_approvals(agent_id)
        if agent_id is None:
            return {"approvals": found}
        agent = agent_or_404(agent_id)
        from mendari.hub.client import withdrawn

        pulled = agent.pulled
        try:
            recalled = pulled.get("yank") is not None or (
                agent.origin == "hub" and withdrawn(agent, pulled)
            )
        except HubError:
            raise HTTPException(
                503, "the registry's withdrawal state could not be verified"
            ) from None
        return {
            "agent_id": agent.id,
            "digest": agent.digest,
            "origin": agent.origin,
            "pulled": {k: v for k, v in pulled.items() if k != "yank"},
            "recalled": recalled,
            "active": store.registry_approval(agent.id, agent.digest),
            "approvals": found,
        }

    @app.post(
        "/api/registry-approvals",
        status_code=201,
        tags=["Governance"],
        summary="Approve an agent from a registry",
        name="approve_registry_agent",
    )
    def approve_registry_agent(request: Request, body: RegistryApprovalRequest) -> dict[str, Any]:
        """Record that your organization approves exactly this pulled agent (its digest) to
        automate under its policy: chained `registry_agent.approved`. It applies to the digest
        served now, a reference (e.g. the review's minutes) names why, and it lasts until
        revoked. It never lifts a recall, a hold or a risk level's cap."""
        agent = agent_or_404(body.agent_id)
        if agent.origin != "hub":
            raise HTTPException(422, "only an agent pulled from a registry needs this approval")
        if body.agent_digest != agent.digest:
            raise HTTPException(422, "agent_digest is not the digest this deployment serves")
        approver = acting_as(request, body.approver, "approver")
        refuse_own_version(request, agent)
        approval = store.approve_registry_agent(
            agent_id=agent.id,
            agent_digest=agent.digest,
            registry=str(agent.pulled.get("registry") or "unknown"),
            approver=approver or "",
            reference=body.reference,
        )
        log_event(request, "registry_agent.approved", ids=[str(approval["id"])])
        return approval

    @app.delete(
        "/api/registry-approvals/{approval_id}",
        status_code=204,
        tags=["Governance"],
        summary="Revoke an approval of an agent from a registry",
        name="revoke_registry_agent",
    )
    def revoke_registry_agent(request: Request, approval_id: str) -> Response:
        """Revoke it: the pulled agent stops automating at once."""
        if not store.revoke_registry_approval(approval_id, revoked_by=principal_of(request).actor):
            raise HTTPException(404, "no such approval")
        log_event(request, "registry_agent.revoked", ids=[approval_id])
        return Response(status_code=204)

    @app.get("/api/holds", tags=["Governance"], summary="Automation holds in force")
    def list_holds(request: Request) -> list[dict[str, Any]]:
        """The automation holds in force for your organization: its own and the deployment's
        (set from the command line). While one covers a decision, AUTO becomes HUMAN_REVIEW.
        In memberships mode a hold of the deployment's shows what it covers and since when, not
        the operator's reason or name (ADR-0008)."""
        held = store.holds(org_of(auth.acting(request)))
        if not auth.memberships:
            return held
        return [hold if hold["org"] is not None else operators_hold(hold) for hold in held]

    @app.post(
        "/api/holds",
        status_code=201,
        tags=["Governance"],
        summary="Hold automation",
    )
    def hold_automation(request: Request, body: HoldRequest) -> dict[str, Any]:
        """Stop automation for your organization: every agent, one agent (`agent_id`), or one
        version of it (`agent_digest`). Decisions still run and are recorded; any that would be
        `AUTO` goes to a person instead, with the same recommendation and priority. Chained as
        `automation.held`; it lasts until lifted (`DELETE /api/holds/{id}`).

        A hold that meets a busy database is tried again for up to a minute before this answers
        `503`: stopping automation is the one write that is never shed."""
        if body.agent_id is not None:
            served = agent_or_404(body.agent_id)
            if body.agent_digest is not None and body.agent_digest != served.digest:
                raise HTTPException(422, "agent_digest is not the digest this deployment serves")
        elif body.agent_digest is not None:
            raise HTTPException(422, "a hold on a digest names its agent")
        principal = auth.acting(request)
        # Its id drawn once, outside the tries (ADR-0037): a try that meets the hold an earlier
        # one committed, its answer lost, answers that hold, so the request makes one.
        # With an idempotency key, the id its claim holds (ADR-0037, section 2, point 4).
        claim = idempotency.claimed("hold")
        hold_id = claim.ids[0] if claim is not None and claim.ids else ids.token_hex(8)
        try:
            hold = retried(
                lambda: store.hold_automation(
                    org=org_of(principal),
                    agent_id=body.agent_id,
                    agent_digest=body.agent_digest,
                    reason=body.reason,
                    set_by=principal.actor,
                    hold_id=hold_id,
                ),
                # A stop ends the tries with its drain: the hold is then a 503 to try again
                # elsewhere, not a request cut with the server (ADR-0029).
                until=partial(within_stop, clock.monotonic() + HOLD_TRIES_S),
            )
        except ReviewError as error:
            raise HTTPException(422, str(error)) from None
        forget_holds()
        log_event(request, "automation.held", ids=[hold["id"]])
        return hold

    @app.delete(
        "/api/holds/{hold_id}",
        status_code=204,
        tags=["Governance"],
        summary="Lift an automation hold",
    )
    def lift_hold(request: Request, hold_id: str) -> Response:
        """Lift your organization's hold. A deployment's hold (set from the command line, for
        every organization) is lifted there too: `mendari automation lift`."""
        principal = auth.acting(request)
        if not store.lift_hold(hold_id, lifted_by=principal.actor, org=org_of(principal)):
            raise HTTPException(404, "no such hold in force for your organization")
        forget_holds()
        log_event(request, "automation.lifted", ids=[hold_id])
        return Response(status_code=204)
