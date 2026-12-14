# SPDX-License-Identifier: Apache-2.0
"""One explicit step at a time. No live authority, receiver or path from startup.

The controller can stop anywhere. Checks here detect conflicts, but only an authority
and receivers enforcing them atomically can fence a paused controller. A partition,
unknown result or incomplete read must raise, never return an empty observation.
"""

from __future__ import annotations

from typing import Protocol

from mendari.core.activation import (
    ActivationError,
    Goal,
    Lease,
    Observed,
    Permit,
    Run,
    Step,
    Transition,
)

_EXITS = {
    Goal.RETURN: (Step.VERIFY_RETURN, Step.SERVE_PREDECESSOR),
    Goal.RESTORE: (Step.RESTORE, Step.VERIFY_RESTORE, Step.SERVE_RESTORED),
    Goal.REPAIR: (Step.ISOLATE_REPAIR, Step.REPAIR, Step.VERIFY_REPAIR, Step.SERVE_REPAIRED),
}
HANDOFF = frozenset({Step.SERVE, *(path[-1] for path in _EXITS.values())})


def goal_of(step: Step) -> Goal:
    for goal, path in _EXITS.items():
        if step in path:
            return goal
    return Goal.ACTIVATE


def next_step(plan: Transition, steps: tuple[Step, ...], goal: Goal) -> Step | None:
    """Reconstruct the only allowed prefix. Choosing an exit commits to that exit."""
    stores = tuple(Step(s.name) for s in plan.report.stores)
    forward = (Step.FREEZE, Step.DRAIN, Step.BACKUP, *stores, Step.VERIFY, Step.ADMIT, Step.SERVE)
    if type(goal) is not Goal:
        raise ActivationError("Unknown activation goal.")
    path = forward
    if goal is not Goal.ACTIVATE:
        # The unchanged peer still needs its own receiver receipt. Only a changed
        # writer tells us the original catalog can no longer run the predecessor.
        prefix = tuple(step for step in steps if step in forward)
        crossed = any(
            Step(store.name) in prefix and store.before != store.after
            for store in plan.report.stores
        )
        allowed = {
            Goal.RETURN: bool(prefix) and not crossed and prefix[-1] != Step.ADMIT,
            Goal.RESTORE: crossed and Step.ADMIT not in prefix,
            Goal.REPAIR: Step.ADMIT in prefix,
        }
        if not allowed[goal] or prefix != forward[: len(prefix)]:
            raise ActivationError("This exit is unavailable at the current activation boundary.")
        path = prefix + _EXITS[goal]
    if steps != path[: len(steps)]:
        raise ActivationError("Conflicting activation history.")
    return path[len(steps)] if len(steps) < len(path) else None


def _history(plan: Transition, run: Run) -> tuple[Permit, ...]:
    """Each token names exactly one grant, including the tokens before takeover."""
    lease = run.lease
    if lease.transition_id != plan.transition_id or lease.digest != plan.digest:
        raise ActivationError("Different activation intent.")
    issued = run.completed + ((run.pending,) if run.pending else ())
    previous: tuple[Step, ...] = ()
    grants = {lease.token: lease}
    token = nonce = 0
    for permit in issued:
        origin = permit.lease
        if (
            origin.transition_id != lease.transition_id
            or origin.digest != lease.digest
            or origin.run_id != lease.run_id
            or not token <= origin.token <= lease.token
            or grants.get(origin.token, origin) != origin
            or (previous and previous[-1] in HANDOFF and origin.token == token)
            or permit.nonce <= nonce
            or next_step(plan, previous, goal_of(permit.step)) is not permit.step
        ):
            raise ActivationError("Invalid activation progress.")
        token, nonce = origin.token, permit.nonce
        grants[token] = origin
        previous += (permit.step,)
    if run.serving and (
        run.pending or not previous or previous[-1] not in HANDOFF or token >= lease.token
    ):
        raise ActivationError("Premature serving grant.")
    return issued


def reconcile(plan: Transition, run: Run, actual: Observed) -> Permit | None:
    """Return the one committed but unacknowledged operation, if any. A changed mark
    alone proves nothing, especially where both versions have the same registry.
    """
    issued = _history(plan, run)
    if actual.receipts not in (run.completed, issued):
        raise ActivationError("Unresolved activation receipt.")
    steps = tuple(p.step for p in actual.receipts)
    report = plan.report
    restored = Step.RESTORE in steps
    routed = Step.SERVE_RESTORED in steps
    image = report.predecessor
    if Step.REPAIR in steps:
        image = plan.repair_image
    elif Step.SERVE in steps and Step.SERVE_PREDECESSOR not in steps:
        image = report.candidate
    if (
        actual.transition_id != plan.transition_id
        or actual.deployment_id != report.deployment_id
        or actual.database_id != report.database_id
        or actual.serving_database_id
        != (plan.restore_database_id if routed else report.database_id)
        or actual.evidence != plan.evidence
        or actual.candidate != report.candidate
        or actual.excluded_stores != report.expected_stores
        or actual.catalogs
        != tuple(s.after if Step(s.name) in steps else s.before for s in report.stores)
        or actual.image != image
        or actual.frozen is not (Step.FREEZE in steps)
        or actual.drained is not (Step.DRAIN in steps)
        or actual.backup != (plan.evidence.backup if Step.BACKUP in steps else None)
        or (
            actual.work_since_backup is not False
            and Step.ADMIT not in steps
            and Step.SERVE_PREDECESSOR not in steps
        )
        or actual.admitted is not (Step.ADMIT in steps)
        or actual.restored_database_id != (plan.restore_database_id if restored else None)
        or actual.restored_catalogs != (tuple(s.before for s in report.stores) if restored else ())
    ):
        raise ActivationError("Activation readback differs from the authorized state.")
    return run.pending if actual.receipts == issued else None


class Authority(Protocol):
    """Durable, exclusive run and clock. Pin the independently approved plan first.
    Each operation rejects a different plan, expired lease or superseded owner under
    serialization. Acquisition and every handoff use a strictly higher token.
    """

    def acquire(self, plan: Transition, run_id: str, owner: str) -> Lease: ...

    def read(self, plan: Transition, lease: Lease) -> Run: ...

    def issue(self, plan: Transition, lease: Lease, step: Step) -> Permit:
        """Check the actual prefix and step again. Persist intent before dispatch,
        including irreversible admission. Reissue only on proven absence after
        fencing the prior token. Close any serving grant before changing mode.
        """
        ...

    def confirm(self, plan: Transition, lease: Lease, permit: Permit) -> Run:
        """Compare the exact receipt and current result before advancing. A final
        route needs a fresh serving grant. No intermediate state confers access.
        """
        ...


class Receivers(Protocol):
    """Implement each step at its own receiver or a serializing durable gateway."""

    def inspect(self, plan: Transition) -> Observed:
        """Return complete, current results including the actual direct and serving
        identities. A missing result must mean definitively absent and safe to issue.
        """
        ...

    def consume(self, plan: Transition, step: Step, permit: Permit) -> None:
        """Check the bound receiver, step, current token, expiry, evidence and prior
        results atomically with consuming the nonce, mutation and durable receipt.
        A receiver unable to guarantee this must refuse the operation.
        """
        ...


class Controller:
    def __init__(self, authority: Authority, receivers: Receivers):
        self.authority = authority
        self.receivers = receivers

    def advance(self, plan: Transition, lease: Lease, goal: Goal = Goal.ACTIVATE) -> Run:
        """Perform or reconcile at most one stage. Never infer an abort on failure.
        Resume with the same intent. A new owner must first obtain a fenced lease.
        """
        run = self.authority.read(plan, lease)
        committed = reconcile(plan, run, self.receivers.inspect(plan))
        step = next_step(plan, run.steps, goal)
        if run.pending and run.pending.step is not step:
            raise ActivationError("Resolve the pending activation step first.")
        if step is None:
            if not run.serving:
                raise ActivationError("No current serving grant.")
            return run
        if committed:
            return self.authority.confirm(plan, lease, committed)

        permit = self.authority.issue(plan, lease, step)
        self.receivers.consume(plan, step, permit)
        current = self.authority.read(plan, permit.lease)
        if reconcile(plan, current, self.receivers.inspect(plan)) != permit:
            raise ActivationError("Missing activation result.")
        return self.authority.confirm(plan, permit.lease, permit)
