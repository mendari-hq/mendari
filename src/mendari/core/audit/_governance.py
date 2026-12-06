# SPDX-License-Identifier: Apache-2.0
"""Governance: an organization's approval for an agent to automate, its approval of an
agent pulled from a registry, holds on automation, and a person's acknowledgement of a
notice."""

from __future__ import annotations

from typing import Any

from mendari.core import ids, tenancy
from mendari.core.audit._base import _now
from mendari.core.audit._chain import _Chain
from mendari.core.audit._schema import NOTICE_EVENT
from mendari.core.db import Session as _Session
from mendari.errors import ReviewError

# How long a caller that sets a hold tries it again while the store is busy (ADR-0029): stopping
# automation is the one write that is never shed. The route that sets one
# (`server/governance_routes.py`) and `mendari automation hold`, the break-glass, both.
HOLD_TRIES_S = 60.0


def _holds(db: _Session, org: str | None, *, everyone: bool = False) -> list[dict[str, Any]]:
    """Active holds, read in the caller's session: `org`'s and the deployment's (org NULL), or
    every one (`everyone`)."""
    query = "SELECT * FROM automation_holds WHERE lifted_at IS NULL"
    params: tuple[Any, ...] = ()
    if not everyone:
        query += " AND (org IS NULL OR org = ?)"
        params = (org,)
    return [dict(row) for row in db.all(query + " ORDER BY set_at, id", params)]


class _Governance(_Chain):
    # -- governance approvals -------------------------------------------------------------------
    # A deploying organization's recorded decision to let a level 2-3 agent automate (ADR-0002):
    # bound to the agent's exact digest (a changed agent needs a new approval), with an expiry, per
    # organization, and chained like decisions ("governance:<id>" in the audit chain).

    def approve_automation(
        self,
        *,
        agent_id: str,
        agent_digest: str,
        risk_level: int,
        approver: str,
        reference: str,
        expires_at: str,
    ) -> dict[str, Any]:
        if risk_level not in (2, 3):
            reason = "is never automated" if risk_level >= 4 else "needs no approval"
            raise ReviewError(f"a risk level {risk_level} agent {reason}")
        if not approver.strip() or not reference.strip():
            raise ReviewError("an approval needs an approver and a reference")
        approval = {
            "id": ids.token_hex(8),
            "org": tenancy.current() or tenancy.DEFAULT_ORG,
            "agent_id": agent_id,
            "agent_digest": agent_digest,
            "risk_level": risk_level,
            "approver": approver.strip(),
            "reference": reference.strip(),
            "created_at": _now(),
            "expires_at": expires_at,
        }
        with self._db.session(exclusive=True) as db:
            db.all(
                "INSERT INTO governance_approvals (id, org, agent_id, agent_digest, risk_level, "
                "approver, reference, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(approval.values()),
            )
            self._append(db, f"governance:{approval['id']}", "governance.approved", approval)
        return approval

    def acknowledge_notice(self, chain_id: str, *, version: str, actor: str) -> bool:
        """A person's acknowledgement of a notice version (`mendari.notices`), chained once under
        `chain_id` (`notice:<version>:<principal id>`). False: already acknowledged."""
        if self.notice_acknowledged(chain_id):  # no chain lock for an answer already given
            return False
        with self._db.session(exclusive=True) as db:
            if db.one(
                "SELECT seq FROM audit_events WHERE decision_id = ? AND event = ?",
                (chain_id, NOTICE_EVENT),
            ):
                return False
            payload = {"version": version, "actor": actor, "org": tenancy.current()}
            self._append(db, chain_id, "notice.acknowledged", payload)
        return True

    def notice_acknowledged(self, chain_id: str) -> bool:
        with self._db.session(exclusive=False) as db:
            return (
                db.one(
                    "SELECT seq FROM audit_events WHERE decision_id = ? AND event = ?",
                    (chain_id, NOTICE_EVENT),
                )
                is not None
            )

    def hold_automation(
        self,
        *,
        org: str | None,
        agent_id: str | None,
        agent_digest: str | None,
        reason: str,
        set_by: str,
    ) -> dict[str, Any]:
        """Stop automation (AUTO becomes HUMAN_REVIEW) for every decision a hold covers: an
        organization (None: every one), an agent (None: every agent) and a digest (None: every
        version). Chained as `automation.held`; it lasts until lifted. A busy store refuses it
        as it refuses any write (`StoreBusy`): its callers try it again for `HOLD_TRIES_S`."""
        reason = " ".join(reason.split())
        if not reason or len(reason) > 200:
            raise ReviewError("a hold needs a reason of at most 200 characters")
        if agent_digest is not None and agent_id is None:
            raise ReviewError("a hold on a digest names its agent")
        hold = {
            "id": ids.token_hex(8),
            "org": org,
            "agent_id": agent_id,
            "agent_digest": agent_digest,
            "reason": reason,
            "set_by": set_by,
            "set_at": _now(),
        }
        with self._db.session(exclusive=True) as db:
            db.all(
                "INSERT INTO automation_holds (id, org, agent_id, agent_digest, reason, set_by, "
                "set_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                tuple(hold.values()),
            )
            self._append(db, f"hold:{hold['id']}", "automation.held", hold)
        return hold

    def lift_hold(self, hold_id: str, *, lifted_by: str, org: str | None) -> bool:
        """Lift an active hold; `org` limits it to that organization's own holds (None: any,
        the command line's). False: none such."""
        scope = "" if org is None else " AND org = ?"
        with self._db.session(exclusive=True) as db:
            row = db.one(
                f"SELECT id, org FROM automation_holds WHERE id = ? AND lifted_at IS NULL{scope}",
                (hold_id,) if org is None else (hold_id, org),
            )
            if row is None:
                return False
            lifted = {"id": hold_id, "lifted_by": lifted_by, "lifted_at": _now()}
            db.all(
                "UPDATE automation_holds SET lifted_by = ?, lifted_at = ? WHERE id = ?",
                (lifted["lifted_by"], lifted["lifted_at"], hold_id),
            )
            chained = self._bound(lifted, row["org"])  # NULL: every one's
            self._append(db, f"hold:{hold_id}", "automation.lifted", chained)
        return True

    def holds(self, org: str | None = None, *, everyone: bool = False) -> list[dict[str, Any]]:
        """Active holds: `org`'s and the deployment's (org NULL), or every one (`everyone`)."""
        with self._db.session(exclusive=False) as db:
            return _holds(db, org, everyone=everyone)

    def hold_for(self, agent_id: str, agent_digest: str, org: str) -> dict[str, Any] | None:
        """The first active hold that covers a decision of this agent, digest and organization."""
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT * FROM automation_holds WHERE lifted_at IS NULL "
                "AND (org IS NULL OR org = ?) AND (agent_id IS NULL OR agent_id = ?) "
                "AND (agent_digest IS NULL OR agent_digest = ?) ORDER BY set_at, id LIMIT 1",
                (org, agent_id, agent_digest),
            )
        return None if row is None else dict(row)

    def revoke_approval(self, approval_id: str, *, revoked_by: str) -> bool:
        org = tenancy.current() or tenancy.DEFAULT_ORG
        with self._db.session(exclusive=True) as db:
            row = db.one(
                "SELECT id FROM governance_approvals "
                "WHERE id = ? AND org = ? AND revoked_at IS NULL",
                (approval_id, org),
            )
            if row is None:
                return False
            db.all(
                "UPDATE governance_approvals SET revoked_at = ?, revoked_by = ? WHERE id = ?",
                (_now(), revoked_by, approval_id),
            )
            payload = self._bound({"id": approval_id, "revoked_by": revoked_by}, org)
            self._append(db, f"governance:{approval_id}", "governance.revoked", payload)
        return True

    def approvals(self, agent_id: str | None = None) -> list[dict[str, Any]]:
        org = tenancy.current() or tenancy.DEFAULT_ORG
        agents = ("AND agent_id = ?", (agent_id,)) if agent_id else ("", ())
        with self._db.session(exclusive=False) as db:
            return db.all(
                f"SELECT * FROM governance_approvals WHERE org = ? {agents[0]} "
                "ORDER BY created_at DESC",
                (org, *agents[1]),
            )

    # -- agents from a registry (LP-18d) ---------------------------------------------------------
    # A pulled agent never automates until its organization approves its exact digest here, at
    # any risk level (`core/decision.py`); a risk level 2 or 3 agent needs its governance approval
    # too. Each approval and revocation is chained under `registry_approval:<id>`.

    def approve_registry_agent(
        self, *, agent_id: str, agent_digest: str, registry: str, approver: str, reference: str
    ) -> dict[str, Any]:
        if not approver.strip() or not reference.strip():
            raise ReviewError("an approval needs an approver and a reference")
        approval = {
            "id": ids.token_hex(8),
            "org": tenancy.current() or tenancy.DEFAULT_ORG,
            "agent_id": agent_id,
            "agent_digest": agent_digest,
            "registry": registry,
            "approver": approver.strip(),
            "reference": reference.strip(),
            "created_at": _now(),
        }
        with self._db.session(exclusive=True) as db:
            if db.one(
                "SELECT id FROM registry_approvals WHERE org = ? AND agent_id = ? "
                "AND agent_digest = ? AND revoked_at IS NULL",
                (approval["org"], agent_id, agent_digest),
            ):
                # One live approval a digest, so revoking it stops automation at once.
                raise ReviewError("this digest is approved already: revoke that approval first")
            db.all(
                "INSERT INTO registry_approvals (id, org, agent_id, agent_digest, registry, "
                "approver, reference, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(approval.values()),
            )
            self._append(
                db, f"registry_approval:{approval['id']}", "registry_agent.approved", approval
            )
        return approval

    def revoke_registry_approval(self, approval_id: str, *, revoked_by: str) -> bool:
        """Revoke this organization's approval of a pulled agent: it stops automating at once."""
        org = tenancy.current() or tenancy.DEFAULT_ORG
        with self._db.session(exclusive=True) as db:
            row = db.one(
                "SELECT id FROM registry_approvals WHERE id = ? AND org = ? AND revoked_at IS NULL",
                (approval_id, org),
            )
            if row is None:
                return False
            db.all(
                "UPDATE registry_approvals SET revoked_at = ?, revoked_by = ? WHERE id = ?",
                (_now(), revoked_by, approval_id),
            )
            payload = self._bound({"id": approval_id, "revoked_by": revoked_by}, org)
            self._append(db, f"registry_approval:{approval_id}", "registry_agent.revoked", payload)
        return True

    def registry_approvals(self, agent_id: str | None = None) -> list[dict[str, Any]]:
        org = tenancy.current() or tenancy.DEFAULT_ORG
        agents = ("AND agent_id = ?", (agent_id,)) if agent_id else ("", ())
        with self._db.session(exclusive=False) as db:
            return db.all(
                f"SELECT * FROM registry_approvals WHERE org = ? {agents[0]} "
                "ORDER BY created_at DESC",
                (org, *agents[1]),
            )

    def registry_approval(
        self, agent_id: str, agent_digest: str, in_org: str | None = None
    ) -> dict[str, Any] | None:
        """The approval in force for exactly this pulled agent in one organization (`in_org`;
        None: this request's, never every one's), or None."""
        org = in_org or tenancy.current() or tenancy.DEFAULT_ORG
        with self._db.session(exclusive=False) as db:
            return db.one(
                "SELECT * FROM registry_approvals WHERE org = ? AND agent_id = ? "
                "AND agent_digest = ? AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1",
                (org, agent_id, agent_digest),
            )

    def active_approval(self, agent_id: str, agent_digest: str) -> dict[str, Any] | None:
        """The approval in force for exactly this agent, for this request's organization."""
        org = tenancy.current() or tenancy.DEFAULT_ORG
        with self._db.session(exclusive=False) as db:
            return db.one(
                "SELECT * FROM governance_approvals WHERE org = ? AND agent_id = ? "
                "AND agent_digest = ? AND revoked_at IS NULL AND expires_at > ? "
                "ORDER BY created_at DESC LIMIT 1",
                (org, agent_id, agent_digest, _now()),
            )
