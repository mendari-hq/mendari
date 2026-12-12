# SPDX-License-Identifier: Apache-2.0
"""Deterministic E6 double. One private SQLite file serializes the test authority,
its clock and the synthetic receivers. It has no application tables, real writer,
external verifier, independent failure domain or production fencing properties.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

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
from mendari.core.activation_controller import HANDOFF, Controller, goal_of, next_step, reconcile

_PLAN = TypeAdapter(Transition)
_RUN = TypeAdapter(Run)
_STATE = TypeAdapter(Observed)
_TTL = 10  # logical ticks, advanced only by the fixture


class Cut(StrEnum):
    BEFORE_ISSUE = "before-issue"
    AFTER_ISSUE = "after-issue"
    BEFORE_CONSUME = "before-consume"
    BEFORE_COMMIT = "before-commit"
    AFTER_COMMIT = "after-commit"
    BEFORE_CONFIRM = "before-confirm"
    AFTER_CONFIRM = "after-confirm"


class Interrupted(Exception):
    """Discard the controller, reopen the file and resume."""


class Lab:
    def __init__(self, file: Path):
        self.file = file
        self.cut: tuple[Cut, Step] | None = None
        self.authority = SyntheticAuthority(self)
        self.receivers = SyntheticReceivers(self)

    @classmethod
    def create(cls, directory: Path, approved: Transition, initial: Observed) -> Lab:
        lab = cls(directory / "activation.sqlite")
        lab.file.touch(mode=0o600, exist_ok=False)
        with lab.transaction() as db:
            db.execute(
                "CREATE TABLE authority (approved BLOB, run BLOB, tick INTEGER, nonce INTEGER)"
            )
            db.execute("INSERT INTO authority VALUES (?, NULL, 0, 0)", (_PLAN.dump_json(approved),))
            db.execute("CREATE TABLE targets (observed BLOB, backup BLOB, digest BLOB, spare TEXT)")
            db.execute(
                "INSERT INTO targets VALUES (?, NULL, NULL, 'db-B')", (_STATE.dump_json(initial),)
            )
            db.execute(
                "CREATE TABLE effects (step TEXT PRIMARY KEY, token INTEGER, nonce INTEGER UNIQUE)"
            )
        return lab

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        # Acquisition, takeover and all receivers share the same serialization point.
        # A lost file must never silently create a fresh authority.
        with closing(sqlite3.connect(self.file.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def interrupt(self, cut: Cut, step: Step) -> None:
        if self.cut == (cut, step):
            raise Interrupted

    @property
    def plan(self) -> Transition:
        with self.transaction() as db:
            return _PLAN.validate_json(
                db.execute("SELECT approved FROM authority").fetchone()[0], strict=True
            )

    @property
    def observed(self) -> Observed:
        with self.transaction() as db:
            return _raw(db)

    def alter(self, **values: Any) -> None:
        """Model drift or lost evidence independently of the authority record."""
        with self.transaction() as db:
            _save_observed(db, replace(_raw(db), **values))

    @property
    def effects(self) -> tuple[Step, ...]:
        with self.transaction() as db:
            return tuple(
                Step(row[0]) for row in db.execute("SELECT step FROM effects ORDER BY rowid")
            )

    def expire(self) -> None:
        with self.transaction() as db:
            db.execute("UPDATE authority SET tick=tick+?", (_TTL,))

    def acquire(
        self, owner: str = "first", run_id: str = "run-A", plan: Transition | None = None
    ) -> Lease:
        return self.authority.acquire(plan or self.plan, run_id, owner)

    def advance(self, lease: Lease, goal: Goal = Goal.ACTIVATE) -> Run:
        return Controller(self.authority, self.receivers).advance(self.plan, lease, goal)

    def serving(self) -> bool:
        plan = self.plan
        with self.transaction() as db:
            run, tick = _read(db, plan)
            if not run or not run.serving or tick >= run.lease.expires:
                return False
            try:
                reconcile(plan, run, _observed(db))
            except ActivationError:
                return False
            return True


def _read(db: sqlite3.Connection, plan: Transition) -> tuple[Run | None, int]:
    approved, run, tick = db.execute("SELECT approved, run, tick FROM authority").fetchone()
    if _PLAN.validate_json(approved, strict=True) != plan:
        raise ActivationError("Different transition from the approved rehearsal.")
    return (_RUN.validate_json(run, strict=True) if run is not None else None), tick


def _current(db: sqlite3.Connection, plan: Transition, lease: Lease) -> Run:
    run, tick = _read(db, plan)
    if run is None or run.lease != lease or tick >= lease.expires:
        raise ActivationError("Activation lease is no longer current.")
    return run


def _save(db: sqlite3.Connection, run: Run) -> None:
    db.execute("UPDATE authority SET run=?", (_RUN.dump_json(run),))


def _raw(db: sqlite3.Connection) -> Observed:
    return _STATE.validate_json(
        db.execute("SELECT observed FROM targets").fetchone()[0], strict=True
    )


def _observed(db: sqlite3.Connection) -> Observed:
    state = _raw(db)
    backup, digest, spare = db.execute("SELECT backup, digest, spare FROM targets").fetchone()
    if state.restored_database_id is not None and state.restored_database_id != spare:
        raise ActivationError("Restore destination changed.")
    if state.backup is not None and (backup is None or hashlib.sha256(backup).digest() != digest):
        raise ActivationError("Missing or changed quiescent copy.")
    if state.backup is not None:
        # A matching checksum establishes the bytes alone. The two receipts
        # before backup bind them to the authority's actual freeze and drain,
        # including the immutable plan digest, run id and fenced lease.
        saved = _STATE.validate_json(backup, strict=True)
        if (
            saved.transition_id != state.transition_id
            or saved.evidence != state.evidence
            or saved.candidate != state.candidate
            or tuple(p.step for p in saved.receipts) != (Step.FREEZE, Step.DRAIN)
            or saved.receipts != state.receipts[:2]
        ):
            raise ActivationError("Backup belongs to another activation run.")
    consumed = db.execute("SELECT step, token, nonce FROM effects ORDER BY rowid").fetchall()
    if consumed != [(p.step.value, p.lease.token, p.nonce) for p in state.receipts]:
        raise ActivationError("Indeterminate receiver result.")
    return state


def _save_observed(db: sqlite3.Connection, observed: Observed) -> None:
    db.execute("UPDATE targets SET observed=?", (_STATE.dump_json(observed),))


class SyntheticAuthority:
    def __init__(self, lab: Lab):
        self.lab = lab

    def acquire(self, plan: Transition, run_id: str, owner: str) -> Lease:
        with self.lab.transaction() as db:
            run, tick = _read(db, plan)
            if run is None:
                lease = Lease(plan.transition_id, plan.digest, run_id, owner, 1, tick + _TTL)
                _save(db, Run(lease))
                return lease
            if run_id != run.lease.run_id:
                raise ActivationError("A run already owns this transition.")
            if tick < run.lease.expires:
                if owner != run.lease.owner:
                    raise ActivationError("Another owner has an active lease.")
                return run.lease
            lease = replace(run.lease, owner=owner, token=run.lease.token + 1, expires=tick + _TTL)
            # Preserve a pending envelope until a read establishes its actual result.
            _save(db, replace(run, lease=lease, serving=False))
            return lease

    def read(self, plan: Transition, lease: Lease) -> Run:
        with self.lab.transaction() as db:
            return _current(db, plan, lease)

    def issue(self, plan: Transition, lease: Lease, step: Step) -> Permit:
        self.lab.interrupt(Cut.BEFORE_ISSUE, step)
        with self.lab.transaction() as db:
            run = _current(db, plan, lease)
            if (
                reconcile(plan, run, _observed(db))
                or next_step(plan, run.steps, goal_of(step)) is not step
            ):
                raise ActivationError("Step is committed or out of order.")
            if run.pending:
                if run.pending.step is not step:
                    raise ActivationError("An issued step must be resolved.")
                if run.pending.lease == lease:
                    return run.pending
            if run.serving:
                lease = replace(lease, token=lease.token + 1)
            nonce = db.execute("UPDATE authority SET nonce=nonce+1 RETURNING nonce").fetchone()[0]
            permit = Permit(lease, step, nonce)
            _save(db, replace(run, lease=lease, serving=False, pending=permit))
        self.lab.interrupt(Cut.AFTER_ISSUE, step)
        return permit

    def confirm(self, plan: Transition, lease: Lease, permit: Permit) -> Run:
        self.lab.interrupt(Cut.BEFORE_CONFIRM, permit.step)
        with self.lab.transaction() as db:
            run = _current(db, plan, lease)
            if reconcile(plan, run, _observed(db)) != permit:
                raise ActivationError("No matching committed result.")
            handoff = permit.step in HANDOFF
            if handoff:
                lease = replace(lease, token=lease.token + 1)
            run = Run(lease, (*run.completed, permit), serving=handoff)
            _save(db, run)
        self.lab.interrupt(Cut.AFTER_CONFIRM, permit.step)
        return run


class SyntheticReceivers:
    def __init__(self, lab: Lab):
        self.lab = lab

    def inspect(self, plan: Transition) -> Observed:
        with self.lab.transaction() as db:
            _read(db, plan)
            return _observed(db)

    def consume(self, plan: Transition, step: Step, permit: Permit) -> None:
        self.lab.interrupt(Cut.BEFORE_CONSUME, step)
        with self.lab.transaction() as db:
            run = _current(db, plan, permit.lease)
            state = _observed(db)
            if step is not permit.step or run.pending != permit or reconcile(plan, run, state):
                raise ActivationError("Misrouted, stale or consumed activation permit.")
            result = _apply(db, state, plan, step)
            _save_observed(db, replace(result, receipts=(*state.receipts, permit)))
            db.execute(
                "INSERT INTO effects VALUES (?, ?, ?)",
                (step.value, permit.lease.token, permit.nonce),
            )
            self.lab.interrupt(Cut.BEFORE_COMMIT, step)
        self.lab.interrupt(Cut.AFTER_COMMIT, step)


def _apply(db: sqlite3.Connection, state: Observed, plan: Transition, step: Step) -> Observed:
    """Only move synthetic descriptors. Verification steps leave a receipt alone."""
    if step is Step.FREEZE:
        return replace(state, frozen=True)
    if step is Step.DRAIN:
        return replace(state, drained=True)
    if step is Step.BACKUP:
        raw = _STATE.dump_json(state)
        db.execute("UPDATE targets SET backup=?, digest=?", (raw, hashlib.sha256(raw).digest()))
        return replace(state, backup=state.evidence.backup)
    if step in (Step.ENGINE, Step.REGISTRY):
        index = plan.report.expected_stores.index(step.value)
        catalogs = list(state.catalogs)
        catalogs[index] = plan.report.stores[index].after
        return replace(state, catalogs=tuple(catalogs))
    if step is Step.ADMIT:
        return replace(state, admitted=True)
    if step is Step.SERVE:
        return replace(state, image=plan.report.candidate)
    if step is Step.RESTORE:
        raw, spare = db.execute("SELECT backup, spare FROM targets").fetchone()
        if raw is None or spare != plan.restore_database_id:
            raise ActivationError("Missing copy or wrong restore target.")
        saved = _STATE.validate_json(raw, strict=True)
        if (
            saved.deployment_id != state.deployment_id
            or saved.database_id != state.database_id
            or saved.evidence.backup != state.backup
            or saved.image != plan.report.predecessor
            or saved.catalogs != tuple(s.before for s in plan.report.stores)
            or not saved.frozen
            or not saved.drained
            or saved.admitted
        ):
            raise ActivationError("Different quiescent copy.")
        return replace(
            state,
            restored_database_id=spare,
            restored_catalogs=saved.catalogs,
        )
    if step is Step.SERVE_RESTORED:
        assert state.restored_database_id is not None
        return replace(state, serving_database_id=state.restored_database_id)
    if step is Step.SERVE_PREDECESSOR:
        return replace(state, image=plan.report.predecessor)
    if step is Step.REPAIR:
        return replace(state, image=plan.repair_image)
    assert step in (
        Step.VERIFY,
        Step.VERIFY_RETURN,
        Step.VERIFY_RESTORE,
        Step.ISOLATE_REPAIR,
        Step.VERIFY_REPAIR,
        Step.SERVE_REPAIRED,
    )
    return state
