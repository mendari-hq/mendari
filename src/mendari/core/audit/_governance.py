# SPDX-License-Identifier: Apache-2.0
"""Governance: an organization's approval for an agent to automate, its approval of an
agent pulled from a registry, holds on automation, and a person's acknowledgement of a
notice."""

from __future__ import annotations

from typing import Any

from mendari.core import ids, tenancy
from mendari.core.audit._base import _instant, _now
from mendari.core.audit._replay import _Replays
from mendari.core.audit._schema import NOTICE_EVENT
from mendari.core.db import GUARD, Insert, Read, Update, read_back, unique_violation, wrote
from mendari.core.db import Session as _Session
from mendari.errors import ReviewError, Unavailable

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


class _Governance(_Replays):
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
        claim = self.keyed("approval")
        with self._db.session(exclusive=True, reads=self.key_reads(claim)) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            (event,) = self._append_many(
                db, "governance.approved", [(f"governance:{approval['id']}", approval)]
            )
            row = (tuple(approval.values()),)
            written = Insert(
                "governance_approvals",
                tuple(approval),
                row,
            )
            self.commit_event(db, claim, event, [written])
        return approval

    def acknowledge_notice(
        self, chain_id: str | None, *, version: str, actor: str, required: bool = False
    ) -> bool:
        """A person's acknowledgement of a notice version (`mendari.notices`), chained once under
        `chain_id` (`notice:<version>:<principal id>`). False: already acknowledged."""
        claim = self.keyed("notice")
        if claim is None and (chain_id is None or self.notice_acknowledged(chain_id)):
            return False
        given = Read(
            "SELECT seq FROM audit_events WHERE decision_id = ? AND event = ?",
            (chain_id, NOTICE_EVENT),
        )
        with self._db.session(exclusive=True, reads=[self.key_lookup(claim, given)]) as db:
            if claim is not None:
                claim.check_opening(db.found[0][0])
            made = False
            if chain_id is not None and (not db.found[0] or db.found[0][0]["seq"] is None):
                payload = {"version": version, "actor": actor, "org": tenancy.current()}
                self._append(db, chain_id, "notice.acknowledged", payload)
                made = True
            if claim is not None:
                # Even a cached acknowledgement has a version. A later notice must
                # never be accepted on the strength of a resend of this request.
                mode = "none" if chain_id is None else "required" if required else "optional"
                claim.committed_kind = f"notice/1/{mode}"
                answered = (version,)
                db.commit_with(self.key_written(db, claim, answered), "")
                self.key_settled(db, claim, answered)
            return made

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
        hold_id: str | None = None,
    ) -> dict[str, Any]:
        """Stop automation (AUTO becomes HUMAN_REVIEW) for every decision a hold covers: an
        organization (None: every one), an agent (None: every agent) and a digest (None: every
        version). Chained as `automation.held`; it lasts until lifted. A busy store refuses it
        as it refuses any write (`StoreBusy`): its callers try it again for `HOLD_TRIES_S`.

        `hold_id` is the hold's id, drawn once by a caller that tries it again (ADR-0037): a try
        that meets the hold an earlier try committed (its answer lost) is answered with that
        hold, so one request makes one hold; the same id for another hold is a `ReviewError`.
        None: drawn here."""
        reason = " ".join(reason.split())
        if not reason or len(reason) > 200:
            raise ReviewError("a hold needs a reason of at most 200 characters")
        if agent_digest is not None and agent_id is None:
            raise ReviewError("a hold on a digest names its agent")
        hold = {
            "id": hold_id or ids.token_hex(8),
            "org": org,
            "agent_id": agent_id,
            "agent_digest": agent_digest,
            "reason": reason,
            "set_by": set_by,
            "set_at": _now(),
        }
        # Its key, if sent (ADR-0037), reserved by the write's guard: the hold, its event and
        # the key in one write sent with its COMMIT (ADR-0038).
        claim, answered = self.keyed("hold"), (str(hold["id"]),)
        # A try that meets the hold an earlier try of its request committed (its answer lost)
        # finds it in the opening, and is answered with it, nothing written.
        earlier = [] if hold_id is None else [Read(_HOLD_BY_ID, (hold_id,))]
        try:
            with self._db.session(exclusive=True, reads=[*earlier, *self.key_reads(claim)]) as db:
                if claim is not None:
                    claim.check_opening(db.found[-1][0])
                if earlier and db.found[0]:
                    before = _made_before(dict(db.found[0][0]), hold)
                    wrote()  # an earlier try's commit, found: the request made this hold
                    return before
                self._append(db, f"hold:{hold['id']}", "automation.held", hold)
                when = None if claim is None else GUARD
                kept = Insert("automation_holds", tuple(hold), (tuple(hold.values()),), when=when)
                db.commit_with([*self.key_written(db, claim, answered), kept], "")
                self.key_settled(db, claim, answered)
        except Exception as error:
            if hold_id is None or not unique_violation(error, "automation_holds"):
                raise
            made = self._hold_made(hold)
            if made is None:
                raise
            wrote()  # an earlier try's commit, found: the request made this hold
            return made
        return hold

    def _hold_made(self, hold: dict[str, Any]) -> dict[str, Any] | None:
        """The hold an earlier try of the same request committed under `hold`'s id, as it was
        answered then; a `ReviewError` where that id holds another hold; None where it cannot
        be read back (the refusal stands)."""

        def read() -> dict[str, Any] | None:
            with self._db.session(exclusive=False) as db:
                return db.one(_HOLD_BY_ID, (hold["id"],))

        try:
            found = read_back(read)
        except Unavailable:
            return None
        return None if found is None else _made_before(found, hold)

    def lift_hold(self, hold_id: str, *, lifted_by: str, org: str | None) -> bool:
        """Lift an active hold; `org` limits it to that organization's own holds (None: any,
        the command line's). False: none such."""
        scope = "" if org is None else " AND org = ?"
        active = Read(
            f"SELECT id, org FROM automation_holds WHERE id = ? AND lifted_at IS NULL{scope}",
            (hold_id,) if org is None else (hold_id, org),
        )
        claim, answered = self.keyed("lift"), (hold_id,)
        with self._db.session(exclusive=True, reads=[active, *self.key_reads(claim)]) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            if not db.found[0]:
                return False
            row = db.found[0][0]
            lifted = {"id": hold_id, "lifted_by": lifted_by, "lifted_at": _now()}
            chained = self._bound(lifted, row["org"])  # NULL: every one's
            self._append(db, f"hold:{hold_id}", "automation.lifted", chained)
            ended = Update(
                "automation_holds",
                ("id",),
                ("lifted_by", "lifted_at"),
                ((hold_id, lifted["lifted_by"], lifted["lifted_at"]),),
                where="lifted_at IS NULL",
                when=None if claim is None else GUARD,
            )
            # Its key, if sent (ADR-0037), reserved by the write's guard.
            db.commit_with([*self.key_written(db, claim, answered), ended], "")
            self.key_settled(db, claim, answered)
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
        live = Read(
            "SELECT id FROM governance_approvals WHERE id = ? AND org = ? AND revoked_at IS NULL",
            (approval_id, org),
        )
        claim = self.keyed("revoke_approval")
        with self._db.session(exclusive=True, reads=[self.key_lookup(claim, live)]) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            if not db.found[0] or db.found[0][0]["id"] is None:
                return False
            revoked = Update(
                "governance_approvals",
                ("id",),
                ("revoked_at", "revoked_by"),
                ((approval_id, _now(), revoked_by),),
                where="revoked_at IS NULL",
            )
            payload = self._bound({"id": approval_id, "revoked_by": revoked_by}, org)
            (event,) = self._append_many(
                db, "governance.revoked", [(f"governance:{approval_id}", payload)]
            )
            self.commit_event(db, claim, event, [revoked])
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
        live = Read(
            "SELECT id FROM registry_approvals WHERE org = ? AND agent_id = ? "
            "AND agent_digest = ? AND revoked_at IS NULL",
            (approval["org"], agent_id, agent_digest),
        )
        claim = self.keyed("registry_approval")
        with self._db.session(exclusive=True, reads=[self.key_lookup(claim, live)]) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            if db.found[0] and db.found[0][0]["id"] is not None:
                # One live approval a digest, so revoking it stops automation at once.
                raise ReviewError("this digest is approved already: revoke that approval first")
            (event,) = self._append_many(
                db, "registry_agent.approved", [(f"registry_approval:{approval['id']}", approval)]
            )
            row = (tuple(approval.values()),)
            written = Insert(
                "registry_approvals",
                tuple(approval),
                row,
            )
            self.commit_event(db, claim, event, [written])
        return approval

    def revoke_registry_approval(self, approval_id: str, *, revoked_by: str) -> bool:
        """Revoke this organization's approval of a pulled agent: it stops automating at once."""
        org = tenancy.current() or tenancy.DEFAULT_ORG
        live = Read(
            "SELECT id FROM registry_approvals WHERE id = ? AND org = ? AND revoked_at IS NULL",
            (approval_id, org),
        )
        claim = self.keyed("revoke_registry_approval")
        with self._db.session(exclusive=True, reads=[self.key_lookup(claim, live)]) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            if not db.found[0] or db.found[0][0]["id"] is None:
                return False
            revoked = Update(
                "registry_approvals",
                ("id",),
                ("revoked_at", "revoked_by"),
                ((approval_id, _now(), revoked_by),),
                where="revoked_at IS NULL",
            )
            payload = self._bound({"id": approval_id, "revoked_by": revoked_by}, org)
            (event,) = self._append_many(
                db, "registry_agent.revoked", [(f"registry_approval:{approval_id}", payload)]
            )
            self.commit_event(db, claim, event, [revoked])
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
        """The approval in force for exactly this agent, for this request's organization: of
        two, the one that expires last, as a decision's write reads it under the chain's lock
        (`_write.Stops`, ADR-0037)."""
        org = tenancy.current() or tenancy.DEFAULT_ORG
        rows = self._db.select(
            Read(
                "SELECT * FROM governance_approvals WHERE org = ? AND agent_id = ? "
                "AND agent_digest = ? AND revoked_at IS NULL "
                "ORDER BY expires_at DESC, id LIMIT 1",
                (org, agent_id, agent_digest),
            )
        )
        # Select exactly the row that stop_reads will check at publication.
        # Text order against a UTC cutoff can reject a still-current offset
        # time or admit its equivalent once it has already expired.
        return rows[0] if rows and _instant(rows[0]["expires_at"]) > _instant(_now()) else None

    def governance_approval(self, approval_id: str) -> dict[str, Any] | None:
        """One of this request's organization's risk approvals, by its id, in force or not: what
        a decision rebuilt under the approval its write found in force reads (ADR-0037)."""
        org = tenancy.current() or tenancy.DEFAULT_ORG
        with self._db.session(exclusive=False) as db:
            return db.one(
                "SELECT * FROM governance_approvals WHERE id = ? AND org = ?", (approval_id, org)
            )


# A hold by its id: what a try of a hold's request reads of an earlier try's.
_HOLD_BY_ID = "SELECT * FROM automation_holds WHERE id = ?"


def _made_before(found: dict[str, Any], hold: dict[str, Any]) -> dict[str, Any]:
    """The hold an earlier try of a request committed under `hold`'s id (`found`), as it was
    answered then; a `ReviewError` where that id holds another hold."""
    made = {key: found[key] for key in hold}
    if any(made[key] != hold[key] for key in hold if key != "set_at"):
        raise ReviewError("this hold id names another hold")
    return made
