# SPDX-License-Identifier: Apache-2.0
"""The stops' order on a chain (ADR-0037, section 1, point 8): no decision is automated, and no
action released on a decision's own word, past a stop that covers it, between that stop's
setting and its end. `audit verify` runs it on every chain it checks (`_verify`), the daily
checkpoint job with it, and the simulator imports the same function (`check_stop_order`).

Three stops, each a window on the chain:

- a **hold** (`automation.held` to `automation.lifted`), on the organization, agent and digest it
  names (None: every one): it stops a decision automated (`AUTO`) and an action released
  `automated`; a read or a draft released with the decision, and a person's release, are not
  automation;
- a **registry approval's revocation** (`registry_agent.revoked` to the next
  `registry_agent.approved` of the same organization, agent and digest): nobody vouches for the
  agent, so it stops an automated decision, any action released, and a BLOCK by the agent's own
  rule (which goes to a person when nobody vouches for the agent);
- a **risk approval no longer in force** (`governance.revoked`, or its `expires_at` past the
  time an event chains): it stops a decision automated under the override it gave (the
  record's `governance`, its approver and reference, for the same organization, agent and
  digest) where no approval that gives the same override is in force. An override fixed in a
  deployment's configuration names no stored approval, and is never read as one. An action
  asked for after its decision is judged under the approval in force when it is asked for, as
  its release is: any approval for the scope in force then will do (a renewal by another
  approver included).

An online action's start (`action.started`, ADR-0037, section 5) is held to the same three
stops as its release by automation was: an action released `automated` is not started while
a hold covers it, nobody vouches for its agent, or no risk approval for it is in force (any for
the scope will do, as for an action asked for later). A person's release stands: its start is
never a finding. A start whose release the chain read does not hold (a verification from a
checkpoint after it) is not judged.

A finding is information of its own class (`order`), never a broken chain: `verify` still
answers `ok`. One on an event written before `mendari-engine/4` (its `writer`) is `legacy`: a
chain written before ADR-0037 can hold real races, and says so without alarm."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

# The first engine mark whose writes are held to their stops under the chain's lock: a finding
# on an event written by an earlier one is `legacy`.
ORDERED_FROM = 4
# A writer's mark: a whole number in ASCII, of a length `int` always reads.
_MARK = re.compile(r"[0-9]{1,9}")
# The effects an action released on a decision's own word can have (what a hold stops).
GATED = ("write", "contact", "order")
# The effects whose action is started with Mendari before it runs (`policy.ONLINE_EFFECTS`).
STARTED_EFFECTS = ("contact", "order")

Stop = Literal["hold", "registry", "approval"]


@dataclass(frozen=True)
class OrderFinding:
    """An event past a stop: its place (`seq`, None where the events give none), its kind, its
    decision, which stop (`hold`, `registry`, `approval`) and that stop's id, and whether it is
    `legacy` (written before `ORDERED_FROM`)."""

    seq: int | None
    event: str
    decision_id: str
    stop: Stop
    stop_id: str
    legacy: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StopOrder:
    """The stops in force as a chain is read in order (`see`), and what was found past them."""

    holds: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    # approval id -> its scope (organization, agent, digest)
    registry: dict[str, tuple[Any, Any, Any]] = field(default_factory=dict)
    # scope -> the approval revoked
    unvouched: dict[tuple[Any, Any, Any], str] = field(default_factory=dict)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)  # risk approvals by id
    # The online actions released by automation, by id: what a start of one is held to.
    automated_online: set[str] = field(default_factory=set)
    findings: list[OrderFinding] = field(default_factory=list)

    def see(
        self,
        event: Mapping[str, Any],
        row: Mapping[str, Any] | None,
        record: Mapping[str, Any] | None,
    ) -> None:
        """Read one event, in chain order: a stop's own changes what is in force; a decision's
        or an action's is held to what is (`row`: its decision's `outcome`, `org`, `agent_id`
        and `agent_digest`; `record`: its decision's record, for its rule and its governance,
        None where it is not read)."""
        kind = str(event["event"])
        if kind in STOP_EVENTS:
            self._stop(kind, _payload(event))
            return
        if kind not in _READ or row is None:
            return
        payload = {} if kind == "decision.created" else _payload(event)
        if _automated_online(kind, payload):
            self.automated_online.add(str(payload.get("action_id")))
        started = kind == "action.started"
        if started and str(payload.get("action_id")) not in self.automated_online:
            return  # a person's release stands (or one this read does not hold)
        if not (self.holds or self.unvouched or self.approvals):
            return  # no stop in force, nor one that ever gave an override: nothing to find
        scope = (row.get("org"), row.get("agent_id"), row.get("agent_digest"))
        if started:
            automated = released = True
            rule_block = False
        elif kind == "decision.created":
            automated = row.get("outcome") == "AUTO"
            released = False
            rule_block = row.get("outcome") == "BLOCK" and bool(
                isinstance(record, Mapping) and record.get("rule")
            )
        else:
            released = payload.get("disposition") == "released"
            reason = payload.get("reason")
            automated = released and (
                reason == "automated" if reason is not None else payload.get("effect") in GATED
            )
            rule_block = False
        if automated:
            for hold in self.holds.values():
                if all(hold.get(k) in (None, v) for k, v in zip(_KEYS, scope, strict=True)):
                    self._found(event, "hold", str(hold["id"]))
                    break
        revoked = self.unvouched.get(scope)
        if revoked is not None and (automated or released or rule_block):
            self._found(event, "registry", revoked)
        if automated and isinstance(record, Mapping):
            lapsed = self._lapsed(
                record.get("governance"),
                scope,
                event.get("created_at"),
                renewed=started or payload.get("source") == "request",
            )
            if lapsed is not None:
                self._found(event, "approval", lapsed)

    def _stop(self, kind: str, payload: Mapping[str, Any]) -> None:
        ident = str(payload.get("id"))
        if kind == "automation.held":
            self.holds[ident] = payload
        elif kind == "automation.lifted":
            self.holds.pop(ident, None)
        elif kind == "registry_agent.approved":
            scope = (payload.get("org"), payload.get("agent_id"), payload.get("agent_digest"))
            self.registry[ident] = scope
            self.unvouched.pop(scope, None)  # approved again: the revocation's window ends
        elif kind == "registry_agent.revoked":
            known = self.registry.get(ident)
            if known is not None:
                self.unvouched[known] = ident
        elif kind == "governance.approved":
            self.approvals[ident] = {**payload, "revoked": False}
        elif ident in self.approvals:  # governance.revoked
            self.approvals[ident]["revoked"] = True

    def _lapsed(
        self, governance: Any, scope: tuple[Any, Any, Any], at: Any, *, renewed: bool
    ) -> str | None:
        """The id of the stored approval that gave `governance` and is no longer in force at
        `at` (None: one that gives it is in force, or none ever did: a configured override).

        `renewed` (an action asked for after its decision): any approval in force for the
        scope at `at` will do, whoever gave it, as `Decision.authorize_action` judges it under
        the lock (ADR-0037, section 1, point 6): the risk approval in force when it is asked
        for, which a renewal may have replaced since the decision was made. A decision's own
        event is held to the override its record names."""
        if not isinstance(governance, Mapping):
            return None
        for_scope = [
            approval
            for approval in self.approvals.values()
            if (approval.get("org"), approval.get("agent_id"), approval.get("agent_digest"))
            == scope
        ]
        giving = [
            approval
            for approval in for_scope
            if approval.get("approver") == governance.get("approved_by")
            and approval.get("reference") == governance.get("reference")
        ]
        if not giving:
            return None
        when = _instant(at)
        for approval in for_scope if renewed else giving:
            expires = _instant(approval.get("expires_at"))
            if not approval["revoked"] and (when is None or expires is None or expires > when):
                return None
        return str(giving[-1]["id"])

    def _found(self, event: Mapping[str, Any], stop: Stop, stop_id: str) -> None:
        seq = event.get("seq")
        self.findings.append(
            OrderFinding(
                seq=None if seq is None else int(seq),
                event=str(event["event"]),
                decision_id=str(event["decision_id"]),
                stop=stop,
                stop_id=stop_id,
                legacy=_legacy(event.get("writer")),
            )
        )


def check_stop_order(
    events: Sequence[Mapping[str, Any]], rows: Mapping[str, Mapping[str, Any]]
) -> list[OrderFinding]:
    """Each event of `events` (a chain's, in order: `event`, `decision_id`, `payload`, and where
    given `seq`, `created_at` and `writer`) past a stop that covered it, in order (empty: none).
    `rows` are the decisions by id (`outcome`, `org`, `agent_id`, `agent_digest`, and `record`
    where given, its text or parsed)."""
    order = StopOrder()
    for event in events:
        row = rows.get(str(event["decision_id"]))
        order.see(event, row, None if row is None else _record_of(row.get("record")))
    return order.findings


_KEYS = ("org", "agent_id", "agent_digest")
# The stops' own events: what a verification from a checkpoint reads before it, to know the
# stops in force there (`_verify`).
STOP_EVENTS = frozenset(
    {
        "automation.held",
        "automation.lifted",
        "registry_agent.approved",
        "registry_agent.revoked",
        "governance.approved",
        "governance.revoked",
    }
)
_READ = STOP_EVENTS | {"decision.created", "action.proposed", "action.started"}


def _automated_online(kind: str, payload: Mapping[str, Any]) -> bool:
    """Whether an event releases an online action by automation (what its start is held to)."""
    return (
        kind == "action.proposed"
        and payload.get("effect") in STARTED_EFFECTS
        and payload.get("disposition") == "released"
        and payload.get("reason") == "automated"
    )


def _payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    payload = event.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, Mapping) else {}


def _record_of(record: Any) -> Mapping[str, Any] | None:
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except (ValueError, RecursionError):
            return None
    return record if isinstance(record, Mapping) else None


def _legacy(writer: Any) -> bool:
    """Whether an event's `writer` is before `ORDERED_FROM`: its mark (`3`, or `name/3`); none
    or one that is not a mark is legacy."""
    mark = str(writer).rpartition("/")[2]
    return _MARK.fullmatch(mark) is None or int(mark) < ORDERED_FROM


def _instant(stored: Any) -> datetime | None:
    if not isinstance(stored, str):
        return None
    try:
        instant = datetime.fromisoformat(stored)
    except ValueError:
        return None
    return instant if instant.utcoffset() is not None else instant.replace(tzinfo=UTC)
