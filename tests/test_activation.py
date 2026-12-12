# SPDX-License-Identifier: Apache-2.0
"""The E6 controller only. Fictional catalogs, disposable receivers, no application stores."""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from mendari.core.activation import (
    ActivationError,
    Catalog,
    Evidence,
    Goal,
    Observed,
    PairedPreflight,
    Step,
    StorePlan,
    Transition,
)
from mendari.core.activation_controller import Controller, reconcile
from tests.support.activation import Cut, Interrupted, Lab
from tests.support.child_env import measured

ENGINE = Catalog("mendari-engine/40", 0, "1" * 64)
NEW = Catalog("mendari-engine/41", 0, "2" * 64)
REGISTRY = Catalog("mendari-registry/4", 0, "3" * 64)
OLD_IMAGE, NEW_IMAGE, REPAIR_IMAGE = ("sha256:" + c * 64 for c in "abc")
PAIR = PairedPreflight(
    deployment_id="site-A",
    database_id="db-A",
    expected_stores=("mendari-engine", "mendari-registry"),
    predecessor=OLD_IMAGE,
    candidate=NEW_IMAGE,
    stores=(
        StorePlan("mendari-engine", ENGINE, NEW),
        StorePlan("mendari-registry", REGISTRY, REGISTRY),
    ),
)
PROOFS = Evidence(*[c * 64 for c in "456789"])
PLAN = Transition.from_preflight(
    PAIR,
    transition_id="upgrade-A",
    evidence=PROOFS,
    restore_database_id="db-B",
    repair_image=REPAIR_IMAGE,
)
INITIAL = Observed(
    transition_id="upgrade-A",
    deployment_id="site-A",
    database_id="db-A",
    serving_database_id="db-A",
    catalogs=(ENGINE, REGISTRY),
    image=OLD_IMAGE,
    candidate=NEW_IMAGE,
    evidence=PROOFS,
    excluded_stores=("mendari-engine", "mendari-registry"),
    frozen=False,
    drained=False,
    backup=None,
    work_since_backup=False,
    admitted=False,
    restored_database_id=None,
    restored_catalogs=(),
    receipts=(),
)
FORWARD = (
    Step.FREEZE,
    Step.DRAIN,
    Step.BACKUP,
    Step.ENGINE,
    Step.REGISTRY,
    Step.VERIFY,
    Step.ADMIT,
    Step.SERVE,
)
RESTORE = (Step.RESTORE, Step.VERIFY_RESTORE, Step.SERVE_RESTORED)
REPAIR = (Step.ISOLATE_REPAIR, Step.REPAIR, Step.VERIFY_REPAIR, Step.SERVE_REPAIRED)
RETURN = (Step.VERIFY_RETURN, Step.SERVE_PREDECESSOR)


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab.create(tmp_path, PLAN, INITIAL)


def test_preserve_the_report_and_pin_every_identity(lab: Lab) -> None:
    assert PLAN.report == PAIR
    assert PLAN.transition_id == "upgrade-A"
    substitutions = [
        replace(PLAN, report=replace(PAIR, deployment_id="site-B")),
        replace(PLAN, report=replace(PAIR, database_id="db-BB")),
        replace(PLAN, report=replace(PAIR, predecessor="sha256:" + "d" * 64)),
        replace(PLAN, report=replace(PAIR, candidate="sha256:" + "d" * 64)),
        replace(
            PLAN,
            report=replace(PAIR, expected_stores=PAIR.expected_stores[:1], stores=PAIR.stores[:1]),
        ),
        replace(
            PLAN,
            report=replace(
                PAIR,
                stores=(
                    replace(PAIR.stores[0], after=replace(NEW, digest="d" * 64)),
                    PAIR.stores[1],
                ),
            ),
        ),
        replace(PLAN, transition_id="upgrade-B"),
        replace(PLAN, restore_database_id="db-C"),
        replace(PLAN, repair_image="sha256:" + "d" * 64),
        replace(PLAN, evidence=replace(PROOFS, backup="d" * 64)),
    ]
    for other in substitutions:
        assert other.digest != PLAN.digest
        with pytest.raises(ActivationError):
            lab.acquire(plan=other)
    grant = lab.acquire()
    lab.advance(grant)
    for other in substitutions:
        with pytest.raises(ActivationError):
            Controller(lab.authority, lab.receivers).advance(other, grant)
    assert lab.effects == (Step.FREEZE,)


def test_unchanged_registry_is_a_required_fenced_receiver(lab: Lab) -> None:
    lease = lab.acquire()
    for i, step in enumerate(FORWARD):
        assert not lab.serving()
        run = lab.advance(lease)
        assert lab.effects == run.steps == FORWARD[: i + 1]
        if step == Step.ENGINE:
            assert lab.observed.catalogs == (NEW, REGISTRY)
        if step == Step.ADMIT:
            assert run.admitted
            assert not run.serving
    assert run.serving and run.lease.token > lease.token
    assert lab.serving() and lab.observed.catalogs == (NEW, REGISTRY)
    assert lab.observed.image == NEW_IMAGE
    assert lab.advance(run.lease) == run
    assert lab.effects == FORWARD
    lab.alter(catalogs=(NEW,))
    assert not lab.serving()
    with pytest.raises(ActivationError):
        lab.advance(run.lease)


# Every disruptive action, including each alternative exit. A crash after commit
# occurs before the controller can observe the result. Read the real result on restart.
PATHS = (
    (FORWARD, (), Goal.ACTIVATE),
    (RESTORE, FORWARD[:4], Goal.RESTORE),
    (REPAIR, FORWARD[:-1], Goal.REPAIR),
    (RETURN, FORWARD[:3], Goal.RETURN),
)
STAGES = [
    (stage, initial + path[:i], goal)
    for path, initial, goal in PATHS
    for i, stage in enumerate(path)
]


@pytest.mark.parametrize("cut", list(Cut))
@pytest.mark.parametrize(
    ("step", "prefix", "path", "goal"),
    [(step, prefix, path, goal) for path, prefix, goal in PATHS for step in path],
)
def test_restart_at_every_boundary(
    lab: Lab, cut: Cut, step: Step, prefix: tuple[Step, ...], path: tuple[Step, ...], goal: Goal
) -> None:
    lease = lab.acquire()
    for _ in prefix:
        lab.advance(lease)
    lab.cut = (cut, step)
    with pytest.raises(Interrupted):
        for _ in path:
            lab.advance(lease, goal)
    if cut == Cut.AFTER_CONFIRM and step == path[-1]:
        assert lab.serving()
    else:
        assert not lab.serving()
    before = prefix + path[: path.index(step)]
    committed = cut in {Cut.AFTER_COMMIT, Cut.BEFORE_CONFIRM, Cut.AFTER_CONFIRM}
    assert lab.effects == before + ((step,) if committed else ())
    resumed = Lab(lab.file)
    current = resumed.acquire()
    for _ in range(len(path) + 1):
        run = resumed.advance(current, goal)
        if run.serving:
            break
    assert resumed.serving()
    assert run.steps == resumed.effects == prefix + path


@pytest.mark.parametrize(("step", "prefix", "goal"), STAGES)
@pytest.mark.parametrize("committed", [False, True])
def test_old_receiver_is_fenced_at_every_step_even_before_new_owner_acts(
    lab: Lab, step: Step, prefix: tuple[Step, ...], goal: Goal, committed: bool
) -> None:
    lease = lab.acquire()
    for previous in prefix:
        lab.advance(lease, Goal.ACTIVATE if previous in FORWARD else goal)
    permit = lab.authority.issue(PLAN, lease, step)
    if committed:
        lab.receivers.consume(PLAN, step, permit)
    with pytest.raises(ActivationError):
        lab.acquire(owner="second")
    lab.expire()
    with pytest.raises(ActivationError):
        lab.receivers.consume(PLAN, step, permit)
    with pytest.raises(ActivationError):
        lab.advance(lease, goal)
    restarted = Lab(lab.file)
    new = restarted.acquire(owner="second")
    assert new.run_id == lease.run_id and new.token > lease.token
    assert not restarted.serving()
    with pytest.raises(ActivationError):
        lab.receivers.consume(PLAN, step, permit)
    with pytest.raises(ActivationError):
        lab.authority.confirm(PLAN, lease, permit)
    run = restarted.advance(new, goal)
    assert run.steps == restarted.effects == (*prefix, step)
    assert run.completed[-1].lease.token == (lease.token if committed else new.token)


def test_two_controllers_one_run_one_permit(lab: Lab) -> None:
    start = Barrier(2)

    def acquire(owner: str) -> bool:
        start.wait(timeout=10)
        try:
            Lab(lab.file).acquire(owner=owner)
        except ActivationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        won = list(pool.map(acquire, ["first", "second"]))
    assert sorted(won) == [False, True]
    lease = lab.acquire(owner="first" if won[0] else "second")
    permit = lab.authority.issue(PLAN, lease, Step.FREEZE)

    def consume(_: int) -> bool:
        start.wait(timeout=10)
        try:
            Lab(lab.file).receivers.consume(PLAN, Step.FREEZE, permit)
        except ActivationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(consume, range(2))) == [False, True]
    assert lab.effects == (Step.FREEZE,)
    lab.expire()
    with pytest.raises(ActivationError):
        lab.acquire(run_id="another-run")


def test_permit_is_for_this_operation_and_no_other(lab: Lab) -> None:
    lease = lab.acquire()
    with pytest.raises(ActivationError):
        lab.authority.issue(PLAN, lease, Step.REGISTRY)
    permit = lab.authority.issue(PLAN, lease, Step.FREEZE)
    with pytest.raises(ActivationError):
        lab.authority.confirm(PLAN, lease, permit)
    with pytest.raises(ActivationError):
        lab.receivers.consume(PLAN, Step.SERVE, permit)
    for forged in (
        replace(permit, step=Step.SERVE),
        replace(permit, nonce=permit.nonce + 1),
        replace(permit, lease=replace(lease, owner="another")),
        replace(permit, lease=replace(lease, token=lease.token + 1)),
        replace(permit, lease=replace(lease, expires=lease.expires + 1)),
        replace(permit, lease=replace(lease, run_id="another")),
    ):
        with pytest.raises(ActivationError):
            lab.receivers.consume(PLAN, forged.step, forged)
    assert not lab.effects
    lab.receivers.consume(PLAN, Step.FREEZE, permit)
    with pytest.raises(ActivationError):
        lab.receivers.consume(PLAN, Step.FREEZE, permit)
    assert lab.advance(lease).steps == (Step.FREEZE,)


@pytest.mark.parametrize("field", ["deployment_id", "database_id", "serving_database_id"])
def test_target_changed_after_issue_blocks_the_receiver(lab: Lab, field: str) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:3]:
        lab.advance(lease)
    permit = lab.authority.issue(PLAN, lease, Step.ENGINE)
    lab.alter(**{field: "elsewhere"})
    with pytest.raises(ActivationError):
        lab.receivers.consume(PLAN, Step.ENGINE, permit)
    assert lab.effects == FORWARD[:3] and not lab.serving()


def test_an_unacknowledged_commit_is_not_just_a_mark_or_a_receipt(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:3]:
        lab.advance(lease)
    permit = lab.authority.issue(PLAN, lease, Step.ENGINE)
    lab.alter(catalogs=(NEW, REGISTRY))
    with pytest.raises(ActivationError):
        lab.advance(lease)
    lab.alter(catalogs=(ENGINE, REGISTRY))
    lab.receivers.consume(PLAN, Step.ENGINE, permit)
    lab.alter(catalogs=(ENGINE, REGISTRY))
    with pytest.raises(ActivationError):
        lab.advance(lease)
    assert lab.effects == FORWARD[:4] and not lab.serving()


def test_crossed_mark_requires_an_isolated_copy_and_the_pinned_predecessor(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:4]:
        lab.advance(lease)
    with pytest.raises(ActivationError):
        lab.advance(lease, Goal.RETURN)
    assert lab.effects == FORWARD[:4]
    for _ in RESTORE:
        run = lab.advance(lease, Goal.RESTORE)
    assert run.serving and not run.admitted
    assert lab.observed.serving_database_id == PLAN.restore_database_id
    assert lab.observed.image == OLD_IMAGE
    assert lab.observed.catalogs == (NEW, REGISTRY)  # original incident copy stays intact
    assert lab.observed.restored_catalogs == (ENGINE, REGISTRY)


@pytest.mark.parametrize("cut", [Cut.AFTER_ISSUE, Cut.AFTER_COMMIT, Cut.AFTER_CONFIRM])
def test_uncertain_admission_precludes_any_rollback(lab: Lab, cut: Cut) -> None:
    lease = lab.acquire()
    lab.cut = (cut, Step.ADMIT)
    with pytest.raises(Interrupted):
        for _ in FORWARD:
            lab.advance(lease)
    resumed = Lab(lab.file)
    effects = resumed.effects
    for goal in (Goal.RESTORE, Goal.RETURN):
        with pytest.raises(ActivationError):
            resumed.advance(lease, goal)
        assert resumed.effects == effects and not resumed.serving()
    if cut != Cut.AFTER_CONFIRM:
        assert resumed.advance(lease).admitted
    for _ in REPAIR:
        run = resumed.advance(lease, Goal.REPAIR)
    assert run.serving and run.admitted and resumed.observed.image == REPAIR_IMAGE
    assert resumed.observed.serving_database_id == PAIR.database_id
    assert resumed.observed.catalogs == (NEW, REGISTRY)
    assert resumed.effects == FORWARD[:-1] + REPAIR


def test_forward_repair_takes_a_serving_generation_back_into_isolation(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD:
        run = lab.advance(lease)
    assert lab.serving()
    lab.alter(work_since_backup=True)
    for goal in (Goal.RETURN, Goal.RESTORE):
        with pytest.raises(ActivationError):
            lab.advance(run.lease, goal)
        assert lab.serving() and lab.effects == FORWARD
    serving = run.lease
    for stage in REPAIR:
        run = lab.advance(run.lease, Goal.REPAIR)
        assert lab.serving() == (stage == REPAIR[-1])
        assert run.lease.token > serving.token
    assert run.serving and run.admitted and lab.observed.image == REPAIR_IMAGE
    assert lab.observed.work_since_backup
    with pytest.raises(ActivationError):
        lab.advance(serving)
    lab.expire()
    assert not lab.serving()


@pytest.mark.parametrize(
    "field", ["predecessor_suite", "drain", "backup", "parity", "restore_probe", "repair_probe"]
)
def test_evidence_is_independently_checked_not_accepted_from_the_request(
    lab: Lab, field: str
) -> None:
    lease = lab.acquire()
    lab.alter(evidence=replace(PROOFS, **{field: "0" * 64}))
    with pytest.raises(ActivationError):
        lab.advance(lease)
    assert not lab.effects and not lab.serving()


def test_stale_backup_or_wrong_target_cannot_be_routed(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:5]:
        lab.advance(lease)
    lab.advance(lease, Goal.RESTORE)
    restored = lab.observed
    for change in (
        dict(restored_database_id=PAIR.database_id),
        dict(restored_database_id="db-C"),
        dict(restored_catalogs=(NEW, REGISTRY)),
        dict(restored_catalogs=(ENGINE,)),
        dict(backup="0" * 64),
    ):
        lab.alter(**change)
        with pytest.raises(ActivationError):
            lab.advance(lease, Goal.RESTORE)
        assert lab.observed.image == OLD_IMAGE and not lab.serving()
        lab.alter(**{k: getattr(restored, k) for k in change})
    lab.advance(lease, Goal.RESTORE)
    lab.alter(restored_database_id="db-C")
    with pytest.raises(ActivationError):
        lab.advance(lease, Goal.RESTORE)


def test_no_return_on_a_registry_only_incompatibility(tmp_path: Path) -> None:
    later = Catalog("mendari-registry/5", 0, "4" * 64)
    only = StorePlan("mendari-registry", REGISTRY, later)
    report = replace(PAIR, expected_stores=(only.name,), stores=(only,))
    plan = replace(PLAN, report=report)
    lab = Lab.create(
        tmp_path, plan, replace(INITIAL, catalogs=(REGISTRY,), excluded_stores=(only.name,))
    )
    lease = lab.acquire(plan=plan)
    control = Controller(lab.authority, lab.receivers)
    for _ in range(4):
        control.advance(plan, lease)
    assert lab.effects == (*FORWARD[:3], Step.REGISTRY)
    assert lab.observed.catalogs == (later,)
    with pytest.raises(ActivationError):
        control.advance(plan, lease, Goal.RETURN)
    assert not lab.serving()


def test_same_writer_return_retains_the_current_copy(tmp_path: Path) -> None:
    only = StorePlan("mendari-engine", ENGINE, ENGINE)
    plan = replace(PLAN, report=replace(PAIR, expected_stores=(only.name,), stores=(only,)))
    lab = Lab.create(
        tmp_path, plan, replace(INITIAL, catalogs=(ENGINE,), excluded_stores=(only.name,))
    )
    lease = lab.acquire(plan=plan)
    control = Controller(lab.authority, lab.receivers)
    for _ in range(len(FORWARD) - 1):
        run = control.advance(plan, lease)
    assert run.serving and lab.observed.image == NEW_IMAGE
    for _ in RETURN:
        run = control.advance(plan, run.lease, Goal.RETURN)
    assert run.serving and lab.observed.image == OLD_IMAGE
    assert lab.observed.catalogs == (ENGINE,) and lab.observed.serving_database_id == "db-A"
    assert not lab.observed.restored_catalogs
    assert Step.RESTORE not in lab.effects


def test_reject_malformed_plans_and_partial_store_sets() -> None:
    bad = "not-an-identity/with-private-data"
    for construct in (
        lambda: replace(PLAN, transition_id=""),
        lambda: replace(PLAN, restore_database_id=PAIR.database_id),
        lambda: replace(PLAN, repair_image=PAIR.predecessor),
        lambda: replace(PLAN, evidence=None),  # type: ignore[arg-type]
        lambda: replace(PAIR, deployment_id=bad),
        lambda: replace(PAIR, database_id=""),
        lambda: replace(PAIR, candidate="latest"),
        lambda: replace(PAIR, predecessor=PAIR.candidate),
        lambda: replace(PAIR, stores=PAIR.stores[:1]),
        lambda: replace(PAIR, stores=PAIR.stores[::-1]),
        lambda: replace(PAIR, stores=(), expected_stores=()),
        lambda: replace(PAIR, stores=PAIR.stores[:1] * 2, expected_stores=("mendari-engine",) * 2),
        lambda: replace(PAIR, stores=list(PAIR.stores)),  # type: ignore[arg-type]
        lambda: replace(PAIR.stores[0], before=REGISTRY),
        lambda: replace(PAIR.stores[0], after=replace(NEW, writer="mendari-engine/39")),
        lambda: replace(PAIR.stores[0], after=replace(ENGINE, digest=NEW.digest)),
        lambda: replace(ENGINE, layout=False),
        lambda: replace(ENGINE, writer="mendari-engine/040"),
        lambda: replace(ENGINE, digest=bad),
        lambda: replace(PROOFS, backup=""),
    ):
        with pytest.raises(ActivationError) as exc:
            construct()
        assert bad not in str(exc.value)


def test_missing_receipt_cannot_repeat_an_unchanged_registry_check(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:4]:
        lab.advance(lease)
    prior = lab.observed.receipts
    permit = lab.authority.issue(PLAN, lease, Step.REGISTRY)
    lab.receivers.consume(PLAN, Step.REGISTRY, permit)
    # Catalogs alone cannot distinguish a rolled-back operation from a committed one.
    lab.alter(receipts=prior)
    with pytest.raises(ActivationError):
        lab.advance(lease)
    assert lab.effects == FORWARD[:5] and not lab.serving()


def test_unchanged_registry_requires_its_own_drain_before_either_store(lab: Lab) -> None:
    lease = lab.acquire()
    lab.advance(lease)
    lab.alter(excluded_stores=("mendari-engine",))
    with pytest.raises(ActivationError):
        lab.advance(lease)
    assert lab.effects == (Step.FREEZE,) and not lab.serving()


@pytest.mark.parametrize(("step", "prefix", "goal"), STAGES)
@pytest.mark.parametrize("cut", [Cut.BEFORE_COMMIT, Cut.AFTER_COMMIT])
def test_abrupt_process_death_with_no_python_cleanup(
    lab: Lab, step: Step, prefix: tuple[Step, ...], goal: Goal, cut: Cut
) -> None:
    lease = lab.acquire()
    for previous in prefix:
        lab.advance(lease, Goal.ACTIVATE if previous in FORWARD else goal)
    code = """
import os, sys
from pathlib import Path
from mendari.core.activation import Goal
from tests.support.activation import Lab

class Crash(Lab):
    def interrupt(self, cut, step):
        if (cut.value, step.value) == tuple(sys.argv[2:4]):
            os._exit(81)

lab = Crash(Path(sys.argv[1]))
lab.advance(lab.acquire(), Goal(sys.argv[4]))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(lab.file), cut.value, step.value, goal.value],
        env=measured({}),
        timeout=30,
        check=False,
    )
    assert result.returncode == 81
    assert lab.effects == prefix + ((step,) if cut is Cut.AFTER_COMMIT else ())
    lab.expire()
    replacement = lab.acquire(owner="second")
    assert not lab.serving()
    assert lab.advance(replacement, goal).steps == lab.effects == (*prefix, step)


def test_receiver_reporting_success_without_committing_does_not_advance(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = lab.acquire()
    monkeypatch.setattr(lab.receivers, "consume", lambda *args: None)
    with pytest.raises(ActivationError, match="Missing activation result"):
        lab.advance(lease)
    assert not lab.authority.read(PLAN, lease).completed
    assert not lab.serving()


def test_ambiguous_or_conflicting_history_never_produces_a_grant(lab: Lab) -> None:
    lease = lab.acquire()
    first = lab.advance(lease)
    run = lab.advance(lease)
    actual = lab.observed
    freeze, drain = run.completed
    for invalid in (
        replace(run, lease=replace(lease, transition_id="different")),
        replace(run, lease=replace(lease, digest="e" * 64)),
        replace(run, serving=True),
        replace(run, completed=(drain, freeze)),
        replace(run, completed=(freeze, replace(drain, nonce=freeze.nonce))),
        replace(run, completed=(freeze, replace(drain, lease=replace(lease, owner="second")))),
        replace(run, completed=(freeze, replace(drain, lease=replace(lease, run_id="different")))),
        replace(run, completed=(freeze, replace(drain, lease=replace(lease, token=2)))),
        first,  # an extra receipt with no documented pending operation
    ):
        with pytest.raises(ActivationError):
            reconcile(PLAN, invalid, actual)
    with pytest.raises(ActivationError):
        lab.advance(lease, "activate")  # type: ignore[arg-type]
    lab.advance(lease, Goal.RETURN)
    with pytest.raises(ActivationError):
        lab.advance(lease)


def test_expired_serving_grant_does_not_reopen_on_takeover(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD:
        grant = lab.advance(lease)
    assert lab.serving()
    with pytest.raises(ActivationError):
        reconcile(PLAN, replace(grant, lease=lease), lab.observed)
    lab.expire()
    owner = lab.acquire(owner="second")
    assert owner.token > grant.lease.token > lease.token
    with pytest.raises(ActivationError):
        lab.advance(owner)
    assert not lab.serving() and lab.effects == FORWARD
    for _ in REPAIR:
        repaired = lab.advance(owner, Goal.REPAIR)
    assert repaired.serving and repaired.lease.token > owner.token


@pytest.mark.parametrize(
    "damage",
    ["backup=NULL", "backup=observed", "spare='db-A'", "spare='db-C'"],
)
def test_verify_the_actual_copy_and_destination_before_restoring(lab: Lab, damage: str) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:4]:
        lab.advance(lease)
    with lab.transaction() as db:
        db.execute("UPDATE targets SET " + damage)
    with pytest.raises(ActivationError):
        lab.advance(lease, Goal.RESTORE)
    assert lab.effects == FORWARD[:4]
    assert not lab.serving()


@pytest.mark.parametrize("change", ["transition_id", "intent", "run_id"])
def test_a_complete_copy_and_its_checksum_must_belong_to_this_run(
    lab: Lab, tmp_path: Path, change: str
) -> None:
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other_plan = PLAN
    if change == "transition_id":
        other_plan = replace(PLAN, transition_id="another-transition")
    elif change == "intent":
        other_plan = replace(PLAN, repair_image="sha256:" + "d" * 64)
    other = Lab.create(
        other_dir, other_plan, replace(INITIAL, transition_id=other_plan.transition_id)
    )
    here = lab.acquire()
    there = other.acquire(run_id="another-run") if change == "run_id" else other.acquire()
    for _ in FORWARD[:4]:
        lab.advance(here)
        other.advance(there)
    with other.transaction() as db:
        copied = db.execute("SELECT backup, digest FROM targets").fetchone()
    with lab.transaction() as db:
        db.execute("UPDATE targets SET backup=?, digest=?", copied)
    with pytest.raises(ActivationError):
        lab.advance(here, Goal.RESTORE)
    assert lab.effects == FORWARD[:4] and not lab.serving()


def test_missing_backup_before_first_store_blocks_the_mutation(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:3]:
        lab.advance(lease)
    permit = lab.authority.issue(PLAN, lease, Step.ENGINE)
    with lab.transaction() as db:
        db.execute("UPDATE targets SET backup=NULL")
    with pytest.raises(ActivationError):
        lab.receivers.consume(PLAN, Step.ENGINE, permit)
    assert lab.effects == FORWARD[:3] and not lab.serving()


def test_no_quiescent_rollback_if_work_is_reported_before_admission(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:4]:
        lab.advance(lease)
    lab.alter(work_since_backup=True)
    with pytest.raises(ActivationError):
        lab.advance(lease, Goal.RESTORE)
    assert lab.effects == FORWARD[:4] and not lab.serving()


@pytest.mark.parametrize(
    "change",
    [
        {"transition_id": "upgrade-B"},
        {"candidate": "sha256:" + "d" * 64},
        {"image": "sha256:" + "d" * 64},
        {"drained": False},
        {"frozen": False},
        {"excluded_stores": ("mendari-engine",)},
        {"admitted": True},
    ],
)
def test_recheck_the_release_and_authority_at_admission(
    lab: Lab, change: dict[str, object]
) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:6]:
        lab.advance(lease)
    permit = lab.authority.issue(PLAN, lease, Step.ADMIT)
    lab.alter(**change)
    with pytest.raises(ActivationError):
        lab.receivers.consume(PLAN, Step.ADMIT, permit)
    assert lab.effects == FORWARD[:6] and not lab.serving()


def test_lost_restore_target_after_probe_blocks_the_route(lab: Lab) -> None:
    lease = lab.acquire()
    for _ in FORWARD[:4]:
        lab.advance(lease)
    for _ in RESTORE[:2]:
        lab.advance(lease, Goal.RESTORE)
    permit = lab.authority.issue(PLAN, lease, Step.SERVE_RESTORED)
    with lab.transaction() as db:
        db.execute("UPDATE targets SET spare='db-C'")
    with pytest.raises(ActivationError):
        lab.receivers.consume(PLAN, Step.SERVE_RESTORED, permit)
    assert lab.effects == FORWARD[:4] + RESTORE[:2] and not lab.serving()


def test_takeover_cannot_conceal_two_owners_of_the_same_historical_token(lab: Lab) -> None:
    lease = lab.acquire()
    lab.advance(lease)
    second = lab.advance(lease)
    lab.expire()
    current = lab.acquire(owner="second")
    freeze, drain = second.completed
    conflicting = (freeze, replace(drain, lease=replace(lease, owner="other")))
    run = replace(second, lease=current, completed=conflicting)
    with pytest.raises(ActivationError):
        reconcile(PLAN, run, replace(lab.observed, receipts=conflicting))


def test_repeated_takeovers_never_reinstate_a_permit_for_the_same_owner(lab: Lab) -> None:
    first = lab.acquire()
    stale = lab.authority.issue(PLAN, first, Step.FREEZE)
    with lab.transaction() as db:
        db.execute("UPDATE authority SET tick=?", (first.expires - 1,))
    assert lab.acquire() == first  # reading a lost response cannot extend a grant
    lab.expire()
    second = lab.acquire(owner="second")
    other = lab.authority.issue(PLAN, second, Step.FREEZE)
    lab.expire()
    third = lab.acquire(owner=first.owner)
    assert first.token < second.token < third.token
    for permit in (stale, other):
        with pytest.raises(ActivationError):
            lab.receivers.consume(PLAN, Step.FREEZE, permit)
    run = lab.advance(third)
    assert stale.nonce < other.nonce < run.completed[0].nonce
    assert lab.effects == (Step.FREEZE,)
