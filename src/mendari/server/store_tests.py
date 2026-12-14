# SPDX-License-Identifier: Apache-2.0
"""A signed-in author's reserved behaviour tests (ADR-0037 and ADR-0041).

Only the key row can publish a result. Its work commitment fixes one ordered
measurement across retries. Its receipt keeps the totals and no case material.
Every attempt owns its provider meter and the reads it actually made.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from typing import Any, NoReturn

from mendari import __version__
from mendari.core import idempotency, store_admin, tenancy
from mendari.core.agent_store import DRAFT, AgentStore, CheckedDataset, DatasetMoved, StoreError
from mendari.core.canonical import canonical
from mendari.core.db import Read, Session, repeatable, within
from mendari.core.decision import CallBudget, Decision, DecisionResult
from mendari.core.idempotency import Claim, ClaimFenced, KeyRow, Replay
from mendari.errors import (
    Cut,
    EvaluationDeadline,
    MendariError,
    PartlyDone,
    StoreBusy,
    Unavailable,
    cut_refusal,
    usage_said,
)
from mendari.evals import behaviour_tests
from mendari.evals.behaviour_tests import CaseOutcome
from mendari.evals.harness import REQUEST_PATIENCE_S, counted
from mendari.providers import deadline, upstream
from mendari.providers.agent import ENDPOINT_ENV, AgentProvider
from mendari.providers.base import Meter, Run, measuring
from mendari.providers.http import ALLOWED_ORIGINS_ENV
from mendari.providers.llm import BASE_URL_ENV, LlmProvider
from mendari.server.auth import Principal
from mendari.server.evaluation_replay import SAVE_S

PATH = "/api/store/versions/{digest}/tests"
_CHANGED = (
    "The version, tests, accepted corrections or provider settings changed. "
    "Review earlier calls before starting a new measurement."
)
_DENIED = "The original author and input permissions are required to finish these tests."
PAID_WARNING = "Review usage before starting over. Model calls may be paid for again."


class TestReservationLost(MendariError):
    """A losing attempt has no verified answer to return."""

    def __init__(self, paid: bool) -> None:
        self.paid_again = paid
        super().__init__(
            "The tests lost their reservation. "
            + (PAID_WARNING if paid else "Check the earlier request before running them again.")
        )


def replay(store: AgentStore, key: KeyRow, principal: Principal, membership: str) -> Replay | None:
    """A losing worker can arrive here long after its request was authenticated."""
    held = store.store.membership_in_force(key.principal, key.org)
    if held is None or held["id"] != membership:
        raise StoreError(_DENIED, 403)
    current = replace(principal, roles=frozenset(held["roles"]))
    if not current.may("author"):
        raise StoreError(_DENIED, 403)
    return store_admin.replay_tests(
        store.store, key, reader=principal.may("read_input") and current.may("read_input")
    )


@dataclass(frozen=True, repr=False)
class _Group:
    """Keep only identities between groups, even for a run over many sealed datasets."""

    dataset: str
    cases: tuple[str, ...]
    content: str
    created: int
    name: str
    # Reuse one preflight check for the common single-dataset run. Never
    # accumulate the opened bodies for a long list of accepted datasets.
    prepared: CheckedDataset | None = field(default=None, compare=False)

    @classmethod
    def selected(cls, checked: CheckedDataset, accepted: set[str]) -> _Group:
        if checked.kind != "improvement" or not checked.head:
            raise StoreError(_CHANGED, 409)
        ordered = tuple(r["id"] for r in checked.records if r["id"] in accepted)
        if len(ordered) != len(accepted):
            raise StoreError(_CHANGED, 409)
        return cls(
            checked.dataset_id,
            ordered,
            hashlib.sha256(checked.raw).hexdigest(),
            checked.created_seq,
            checked.name,
        )

    def open(self, store: AgentStore, org: str) -> CheckedDataset:
        checked = store.checked_dataset(org, self.dataset)
        if self.selected(checked, set(self.cases)) != self:
            raise StoreError(_CHANGED, 409)
        return checked


def _selection(store: AgentStore, org: str, digest: str) -> list[_Group]:
    """Verify every source, including unselected siblings, before even the first own case."""
    accepted: dict[str, set[str]] = {}
    for (dataset, case), state in store.proposals(org, digest).items():
        if state == "accepted":
            accepted.setdefault(dataset, set()).add(case)
    groups: list[_Group] = []
    for dataset, cases in sorted(accepted.items()):
        checked = store.checked_dataset(org, dataset)
        group = _Group.selected(checked, cases)
        groups.append(replace(group, prepared=checked) if len(accepted) == 1 else group)
    return groups


def _head(store: AgentStore, org: str, groups: list[_Group]) -> str | None:
    """The audits advanced the chain. Reopen each whole dataset at a common verified head."""
    head = None
    for group in groups:
        current = group.open(store, org).head
        if head is not None and current != head:
            raise DatasetMoved(_CHANGED, 409)
        head = current
    return head


def _binding(
    store: AgentStore,
    claim: Claim,
    decision: Decision,
    cases: list[tuple[str, int, dict[str, Any]]],
    groups: list[_Group],
    reader: bool,
) -> tuple[str, ...]:
    agent = decision.agent
    leaves = [leaf for provider in decision.providers.values() for leaf in provider.leaves()]
    # Store tests, like the command, run the version's own variants. They do
    # not resolve a promotion or substitute a deployment's served variants.
    settings = [ALLOWED_ORIGINS_ENV] if decision.is_remote else []
    if decision.agent_providers():
        settings.append(ENDPOINT_ENV)
    if any(isinstance(leaf, LlmProvider) for leaf in leaves):
        settings.append(BASE_URL_ENV)

    def endpoints() -> list[str]:
        return [os.environ.get(name, "").strip() for name in settings]

    selected = endpoints()
    claim.evaluation_current = lambda: endpoints() == selected
    commitment = idempotency._keyed(
        idempotency.derived_key(store.store.phi.hash_key),
        "store-test-work/1",
        claim.scope.org,
        claim.scope.principal,
        claim.key_hash,
        claim.route,
        claim.fingerprint,
        claim.ids[0],
        __version__,
        agent.id,
        agent.version,
        agent.digest,
        agent.origin,
        canonical([asdict(info) for info in decision.provider_info.values()]),
        canonical(
            [
                (
                    asdict(leaf.info),
                    leaf.settings.model_dump(mode="json")
                    if isinstance(leaf, AgentProvider | LlmProvider)
                    else leaf.config,
                )
                for leaf in leaves
            ]
        ),
        canonical(
            [decision.deadline_s, decision.origin_cap, decision.canned_cap, selected, reader]
        ),
        canonical(cases),
        canonical([(g.dataset, g.content, g.created, g.name, g.cases) for g in groups]),
    )
    return store_admin.test_selection(claim, commitment)


def _fenced(claim: Claim) -> NoReturn:
    claim.fenced = True
    raise ClaimFenced("this test run lost its reservation")


@dataclass(frozen=True, repr=False)
class _Access:
    principal: Principal
    membership: str
    reader: str | None

    def membership_read(self) -> Read:
        return Read(
            "SELECT roles FROM memberships WHERE id = ? AND org = ? AND user_id = ? "
            "AND removed_at IS NULL",
            (self.membership, self.principal.org, self.principal.id),
        )

    def require(self, roles: str | None) -> None:
        held = frozenset(json.loads(roles)) if roles is not None else frozenset()
        current = replace(self.principal, roles=held)
        if not current.may("author") or current.may("read_input") != (self.reader is not None):
            raise StoreError(_DENIED, 403)

    def admit(self, claim: Claim) -> None:
        """One indexed read checks the reservation and current roles before another effect."""
        assert claim.bound is not None
        member = self.membership_read()
        with claim.keys._db.session(exclusive=False) as db:
            row = db.one(
                f"SELECT ({member.sql}) AS roles FROM idempotency_keys "
                f"WHERE org = ? AND principal = ? AND key_hash = ? AND {claim.owns()}",
                (
                    *member.params,
                    claim.scope.org,
                    claim.scope.principal,
                    claim.key_hash,
                    *claim.identity(),
                ),
            )
        if row is None:
            _fenced(claim)
        self.require(row["roles"])


def _write(
    store: AgentStore,
    claim: Claim,
    access: _Access,
    refs: tuple[str, ...],
    *,
    finished: bool,
    head: str | None = None,
) -> None:
    """Bind once or publish once. A protected receipt serializes with erasure.

    Only an indexed role lookup and the chain head are read in the opening.
    The conditional key update travels with COMMIT. Its witness, if needed,
    is read after returning the writer connection.
    """
    assert claim.bound is not None
    member = access.membership_read()
    protected = head is not None
    session: Session | None = None
    try:
        with (
            repeatable(),
            store.store._db.session(
                exclusive=protected, counter=not protected, reads=[member]
            ) as session,
        ):
            access.require(session.found[0][0]["roles"] if session.found[0] else None)
            if deadline.work_past():
                raise EvaluationDeadline()
            store.check_dataset_head(session, head)
            if finished:
                claim.answered_ids = refs
            session.commit_with([claim.bound_guard(refs, finished=finished)], "")
    except StoreBusy:
        if session is None or not session.committed:
            raise
    except BaseException:
        claim.unconfirmed = session is not None and session.commit_started
        raise
    expected = replace(claim.bound, ids=refs)
    if finished:
        expected = replace(expected, state="committed", status=claim.status)
    if session.fenced:
        _fenced(claim)
    if session.counts is None:
        claim.unconfirmed = True
        try:
            read = claim.keys.look_up(claim.scope, claim.key_hash)
        except Unavailable:
            raise PartlyDone("connection") from None
        if read is None:
            raise PartlyDone("connection")
        if not expected.confirmed_by(read):
            _fenced(claim)
        claim.unconfirmed = False
    claim.bound = expected
    claim.ids = refs
    claim.committed = finished


def proposed_case(case: str, state: str, wanted: Any, result: DecisionResult) -> dict[str, Any]:
    """A proposal's original public fields. None of these go in the receipt."""
    got = result.recommendation
    passed = got == wanted
    return {
        "case": case,
        "expect": {"recommendation": wanted},
        "passed": passed,
        "failures": [] if passed else [f"recommendation: expected {wanted!r}, got {got!r}"],
        "state": state,
    }


def results_body(
    digest: str, outcomes: list[CaseOutcome], accepted: list[dict[str, Any]] | None
) -> dict[str, Any]:
    return {
        "digest": digest,
        "passed": sum(o.passed for o in outcomes),
        "failed": sum(not o.passed for o in outcomes),
        "cases": [
            {"name": o.name, "passed": o.passed, "failures": list(o.failures)} for o in outcomes
        ],
        "proposed": None
        if accepted is None
        else {
            "passed": sum(item["passed"] for item in accepted),
            "failed": sum(not item["passed"] for item in accepted),
            "cases": accepted,
        },
    }


def _check(run: Run) -> None:
    if cause := run.cut_short():
        raise cause


def _execute(
    store: AgentStore,
    claim: Claim,
    decision: Decision,
    run: Run,
    cases: list[tuple[str, int, dict[str, Any]]],
    groups: list[_Group],
    access: _Access,
) -> dict[str, Any]:
    """One draw sequence across the agent's files and all reviewed datasets."""
    org, run_id, reader = claim.scope.org, claim.ids[0], access.reader
    outcomes: list[CaseOutcome] = []
    accepted: list[dict[str, Any]] = []
    for index, (_, _, case) in enumerate(cases):
        if index == 0 or decision.is_remote:
            access.admit(claim)
        _check(run)
        with upstream.scoped(upstream.case_scope(run_id, index)):
            result = decision.decide(case["input"])
        _check(run)
        outcomes.append(behaviour_tests._outcome(decision, case, result))
    for group in groups:
        assert reader is not None
        _check(run)
        access.admit(claim)
        checked = group.prepared or group.open(store, org)
        selected = set(group.cases)
        attempted: list[str] = []
        try:
            for record in checked.records:
                ident = record["id"]
                if ident not in selected:
                    continue
                checked = store.refresh_dataset(org, group.dataset, checked)
                access.admit(claim)
                _check(run)
                attempted.append(ident)
                with upstream.scoped(upstream.case_scope(run_id, len(cases) + len(accepted))):
                    result = decision.decide(record["input"])
                _check(run)
                wanted = (record.get("labels") or {}).get(decision.agent.manifest.policy.primary)
                accepted.append(proposed_case(ident, "accepted", wanted, result))
        finally:
            if attempted:
                # A cut case is a real read too. Give the audit the save margin,
                # without extending the deadline of the next case.
                assert claim.evaluation_deadline is not None
                with repeatable(), within(claim.evaluation_deadline + SAVE_S):
                    number = store.store.chain_input_reads(org, attempted, reader=reader)
                if number != len(attempted):
                    raise StoreError("The proposed tests' input reads could not be verified.", 409)
    return results_body(decision.agent.digest, outcomes, accepted if reader is not None else None)


def _resolve(
    store: AgentStore,
    claim: Claim,
    digest: str,
    reader: bool,
    deadline_s: float | None,
    budget: CallBudget | None,
    limit: int,
) -> tuple[Decision, list[tuple[str, int, dict[str, Any]]], list[_Group]]:
    org = claim.scope.org
    try:
        version = store.version(org, digest)
        if version["state"] not in (DRAFT, "promoted", "retired"):
            raise StoreError(_CHANGED, 409)
        agent = store.load(org, digest)
        if (agent.id, agent.version, agent.digest) != (
            version["agent_id"],
            version["version"],
            digest,
        ):
            raise StoreError(_CHANGED, 409)
        cases = behaviour_tests.every_case(agent)
        if len(cases) > limit:
            raise StoreError(f"a version has at most {limit} tests here")
        decision = Decision(agent, origin_cap=False, deadline_s=deadline_s, budget=budget)
        groups = _selection(store, org, digest) if reader else []
        return decision, cases, groups
    except Unavailable:
        raise
    except (MendariError, OSError) as error:
        if len(claim.ids) == 3:
            raise StoreError(_CHANGED, 409) from None
        if isinstance(error, StoreError):
            raise
        raise StoreError("The version's tests cannot run.") from None


def run(
    store: AgentStore,
    claim: Claim,
    digest: str,
    principal: Principal,
    membership: str,
    *,
    deadline_s: float | None,
    budget: CallBudget | None,
    limit: int,
) -> dict[str, Any]:
    """A test run has no report transaction. Settle sends once before publishing even counts."""
    assert claim.bound is not None and claim.evaluation_deadline is not None
    org, until = claim.scope.org, claim.evaluation_deadline
    if (tenancy.current(), principal.org, principal.id) != (org, org, claim.scope.principal):
        raise StoreError(_DENIED, 403)
    reader = principal.actor if principal.may("read_input") else None
    access = _Access(principal, membership, reader)
    unkept = 0
    with measuring(waits=True, patience_s=REQUEST_PATIENCE_S) as measuring_run:
        meter = measuring_run.measured = Meter()
        try:
            with (
                deadline.work_deadline(until),
                within(partial(deadline.within_stop, until), own=True),
            ):
                _check(measuring_run)
                decision, cases, groups = _resolve(
                    store, claim, digest, reader is not None, deadline_s, budget, limit
                )
                work = _binding(store, claim, decision, cases, groups, reader is not None)
                measuring_run.current = claim.evaluation_current
                if len(claim.ids) == 2:
                    _write(store, claim, access, work, finished=False)
                elif claim.ids != work:
                    raise StoreError(_CHANGED, 409)
                claim.upstream = True
                try:
                    result = _execute(store, claim, decision, measuring_run, cases, groups, access)
                    _check(measuring_run)
                finally:
                    # Decision puts each case's meter here even if it never returns
                    # a result. Charging is independent of the publication guard.
                    usage = meter.totals()
                    claim.evaluation_paid = measuring_run.paid_calls(usage) > 0
                    unkept = counted(store.store, usage)
                    if unkept:
                        raise measuring_run.cut or StoreBusy("statement")
            with (
                deadline.work_deadline(until + SAVE_S),
                within(partial(deadline.within_stop, until + SAVE_S), own=True),
            ):
                proposed = result["proposed"]
                receipt = store_admin.TestReceipt(
                    digest,
                    result["passed"],
                    result["failed"],
                    None if proposed is None else (proposed["passed"], proposed["failed"]),
                )
                refs = receipt.references(store.store, claim.bound)

                # An unrelated append can move the head. Repeat only source
                # validation, once, with the same deadline, counts and owner.
                def publish() -> None:
                    _check(measuring_run)
                    head = _head(store, org, groups)
                    _check(measuring_run)
                    _write(store, claim, access, refs, finished=True, head=head)

                try:
                    publish()
                except DatasetMoved:
                    publish()
                return result
        except (StoreBusy, Cut) as error:
            said = None
            if isinstance(error, EvaluationDeadline):
                said = (
                    "The tests reached the time limit. No counts were published. "
                    + usage_said(unkept, "their")
                    + (" " + PAID_WARNING if claim.evaluation_paid else "")
                )
            raise cut_refusal(
                error,
                work="tests",
                calls_unkept=unkept,
                said=said,
                paid_again=claim.evaluation_paid,
                kept=PAID_WARNING if claim.evaluation_paid else None,
            ) from None
