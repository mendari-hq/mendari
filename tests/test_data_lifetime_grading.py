# SPDX-License-Identifier: Apache-2.0
"""What a grading round keeps of an author's draft and of a grader's submission."""

from __future__ import annotations

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest

from mendari import AuditStore, Decision, load_agent
from mendari.core.phi import PhiPolicy
from mendari.core.written import WrittenStore, grade_ref, rubric_header
from mendari.errors import NoAssignment
from mendari.evals import load_dataset, written
from mendari.evals.corrections import jsonl
from mendari.providers.judge import Judge
from tests.conftest import encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.support.data_lifetime_scan import inspect_store
from tests.test_held_texts import MODES, of
from tests.test_improvement_sources import ORG_A, ORG_B
from tests.test_written_store import MINI, graders

DRAFT = "Synthetic draft épice-27"
CASE = "synthetic-case-cedar-47"
RUBRIC = "draft_check"
VALUES = {"safe_to_send": "yes"}


def _assign(store: AuditStore) -> tuple[str, written.WrittenRun, dict[str, str]]:
    """One input-supplied draft. Both labellers actually see it before disposition."""
    agent = load_agent(MINI)
    raw = jsonl([{"id": CASE, "input": {**message("synthetic context"), "draft": DRAFT}}])
    run = written.run(
        Decision(agent, origin_cap=False),
        load_dataset("drafts.jsonl", raw=raw),
        RUBRIC,
        judge=Judge(agent, RUBRIC, mode="canned"),
    )
    (item,) = run.items
    assert item.text == DRAFT and item.context == {}
    rounds = WrittenStore(store)
    made = rounds.create_round(ORG_A, agent, RUBRIC, run, sample=1, created_by="operator")
    users = graders(store, 2, org=ORG_A)
    rounds.assign(made["round"], users, double=1, org=ORG_A)
    assigned = {}
    for user in users:
        assert rounds.next_item(user, org=ORG_B) is None
        seen = rounds.next_item(user, org=ORG_A)
        assert seen and seen["written"]["text"] == DRAFT and seen["input"] == {}
        assigned[user] = seen["assignment"]
    assert len(set(assigned.values())) == 2
    return made["round"], run, assigned


def _grade(store: AuditStore, assignment: str, grader: str) -> None:
    assert WrittenStore(store).record_grades(assignment, grader, VALUES, org=ORG_A) == {
        "remaining": 0
    }


@pytest.mark.parametrize("mode", ["off", "encrypt"])
def test_retained_grade_history(db_target: str, mode: str) -> None:
    """Close after one grade. The other assignment was open with an item on screen."""
    policy = MODES[mode]

    def retained(current: AuditStore) -> None:
        with current._db.snapshot() as db:
            (stored,) = db.all("SELECT id, header, ledger FROM written_rounds")
            assert stored["id"] == round_id
            assert lifetime.parse(stored["header"]) == {
                **rubric_header(load_agent(MINI), RUBRIC),
                "seed": 0,
            }
            assert stored["ledger"].encode() == run.ledger.dumps()
            assert db.all("SELECT id, round_id, item FROM written_items") == [
                {"id": row_id, "round_id": round_id, "item": item.item}
            ]
            rows = db.all("SELECT id, round_id, item_id, user_id, grades FROM written_assignments")
        assert len(rows) == 2
        assert {r["user_id"]: r["id"] for r in rows} == assigned
        assert {(r["round_id"], r["item_id"]) for r in rows} == {(round_id, row_id)}
        assert {r["user_id"]: r["grades"] for r in rows} == {graded: raw_grade, pending: None}
        (event,) = of(current, f"written:{round_id}", "written.graded")
        assert event["payload"] == {
            "org": ORG_A,
            "round": round_id,
            "grader": graded,
            "assignment": assigned[graded],
            "item": item.item,
            "grade_ref": {"id": assigned[graded], "sha256": commitment},
        }
        assert current.verify(notes=True)["ok"]

    def closed(current: AuditStore) -> None:
        retained(current)
        assert inspect_store(db_target, policy, markers) == remains
        rounds = WrittenStore(current)
        (listed,) = rounds.rounds(ORG_A)
        assert listed["state"] == "closed" and listed["report"] == result["report"]
        assert listed["report"]["graders"] == {graded: 1}
        assert rounds.next_item(pending, org=ORG_A) is None
        with pytest.raises(NoAssignment):
            _grade(current, assigned[pending], pending)
        with current._db.snapshot() as db:
            (row,) = db.all("SELECT body, erased_at FROM written_items WHERE id = ?", (row_id,))
            assert row["body"] is None and row["erased_at"] == listed["closed_at"]
        assert rounds.progress(round_id, org=ORG_A)["assignments"] == {
            "graded": 1,
            "open": 0,
            "withdrawn": 1,
        }

    with AuditStore(db_target, phi=policy) as store:
        round_id, run, assigned = _assign(store)
        (item,) = run.items
        graded, pending = assigned
        _grade(store, assigned[graded], graded)
        with store._db.snapshot() as db:
            (row,) = db.all("SELECT id, sealed FROM written_items")
            assert row["sealed"] == int(mode == "encrypt")
            row_id = row["id"]
            (submission,) = db.all(
                "SELECT grades FROM written_assignments WHERE grades IS NOT NULL"
            )
        raw_grade = submission["grades"]
        body = lifetime.parse(raw_grade)
        salt = base64.b64decode(body["salt"], validate=True)
        assert len(salt) == 32 and body["values"] == VALUES
        commitment = grade_ref(salt, round_id, item.item, assigned[graded], VALUES)
        retained(store)
        markers = {
            "case": CASE,
            "draft": DRAFT,
            "item": item.item,
            "hashed_case": item.case,
            "salt": body["salt"],
            "commitment": commitment,
        }
        remains = {
            "item": ["audit_events.payload"] * 5 + ["written_items.item", "written_rounds.ledger"],
            "hashed_case": ["written_rounds.ledger"],
            "salt": ["written_assignments.grades"],
            "commitment": ["audit_events.payload"],
        }
        assert inspect_store(db_target, policy, markers) == {
            **remains,
            "draft": ["written_items.body"],
        }
        if mode == "encrypt":
            with pytest.raises(ValueError, match=r"unreadable.*written_items\.body"):
                inspect_store(db_target, PhiPolicy(), markers)
        result = WrittenStore(store).close(round_id, by="operator", org=ORG_A)
        assert (result["graded"], result["erased"]) == (1, 1)
        closed(store)
    with AuditStore(db_target, phi=policy) as reopened:
        closed(reopened)


def test_retained_open_assignment(db_target: str) -> None:
    """Scheduled purge takes the draft out of the queue while the round is still open."""
    markers = {"draft": DRAFT}

    def purged(current: AuditStore) -> None:
        rounds = WrittenStore(current)
        progress = rounds.progress(round_id, org=ORG_A)
        assert progress["erased"] == 1 and progress["state"] == "open"
        assert progress["assignments"] == {"graded": 0, "open": 0, "withdrawn": 2}
        assert rounds.rounds(ORG_A)[0]["open"] == 0
        for user in assigned:
            assert rounds.next_item(user, org=ORG_A) is None
        with current._db.snapshot() as db:
            assert (
                db.all("SELECT id, user_id, ended_at FROM written_assignments ORDER BY id")
                == before
            )
        assert not inspect_store(db_target, current.phi, markers)
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        round_id, _, assigned = _assign(store)
        assert inspect_store(db_target, store.phi, markers) == {"draft": ["written_items.body"]}
        with store._db.snapshot() as db:
            before = db.all("SELECT id, user_id, ended_at FROM written_assignments ORDER BY id")
        assert {r["user_id"]: r["id"] for r in before} == assigned
        assert all(r["ended_at"] is None for r in before)
        assert store.purge(0, source="schedule")["written"] == 1
        purged(store)
    with encrypted_store(db_target) as reopened:
        purged(reopened)
        # Both ids and grader links remain as history. Even an old client with a displayed
        # draft cannot submit after the body was removed, including before round close.
        for user, assignment in assigned.items():
            with pytest.raises(NoAssignment):
                _grade(reopened, assignment, user)
        purged(reopened)
        result = WrittenStore(reopened).close(round_id, by="operator", org=ORG_A)
        assert (result["graded"], result["erased"]) == (0, 0)
        assert result["report"]["graders"] == {}
        for user, assignment in assigned.items():
            with pytest.raises(NoAssignment):
                _grade(reopened, assignment, user)
        assert not inspect_store(db_target, reopened.phi, markers)
        assert reopened.verify(notes=True)["ok"]


@pytest.mark.parametrize("change", ["missing grade", "bad salt", "bad levels", "short ledger"])
def test_unreadable_grade_history_cannot_pass_after_close(db_target: str, change: str) -> None:
    with encrypted_store(db_target) as store:
        round_id, _, assigned = _assign(store)
        user = next(iter(assigned))
        _grade(store, assigned[user], user)
        assert inspect_store(db_target, store.phi, {"draft": DRAFT}) == {
            "draft": ["written_items.body"]
        }
        assert WrittenStore(store).close(round_id, by="operator", org=ORG_A)["erased"] == 1
        assert not inspect_store(db_target, store.phi, {"draft": DRAFT})
        with store._db.session(exclusive=True) as db:
            if change == "short ledger":
                (row,) = db.all("SELECT ledger FROM written_rounds")
                db.all("UPDATE written_rounds SET ledger = ?", (row["ledger"].splitlines()[0],))
            else:
                (row,) = db.all("SELECT grades FROM written_assignments WHERE grades IS NOT NULL")
                grade: dict[str, Any] = lifetime.parse(row["grades"])
                if change == "bad salt":
                    grade["salt"] = "AA=="
                if change == "bad levels":
                    grade["values"] = {"safe_to_send": None}
                damaged = None if change == "missing grade" else json.dumps(grade)
                db.all(
                    "UPDATE written_assignments SET grades = ? WHERE id = ?",
                    (damaged, assigned[user]),
                )
        field = (
            r"written_rounds\.ledger"
            if change == "short ledger"
            else r"written_assignments\.grades"
        )
        with pytest.raises(ValueError, match=rf"unreadable.*{field}") as problem:
            inspect_store(db_target, store.phi, {"draft": DRAFT})
        assert DRAFT not in str(problem.value)


def test_only_a_grade_that_wins_the_race_with_purge_is_committed(db_target: str) -> None:
    """Independent connections start together. The committed event order decides the result."""
    with encrypted_store(db_target) as store, encrypted_store(db_target) as other:
        round_id, _, assigned = _assign(store)
        first, second = assigned
        ready = Barrier(2, timeout=10)

        def submitting() -> bool:
            ready.wait()
            try:
                _grade(store, assigned[first], first)
            except NoAssignment:
                return False
            return True

        with ThreadPoolExecutor(max_workers=1) as executor:
            submitted = executor.submit(submitting)
            ready.wait()
            assert other.purge_written(0) == 1
            committed = submitted.result(timeout=10)

        with store._db.snapshot() as db:
            events = db.all(
                "SELECT event FROM audit_events WHERE decision_id = ? AND "
                "event IN ('written.erased', 'written.graded') ORDER BY seq",
                (f"written:{round_id}",),
            )
        expected = ["written.graded", "written.erased"] if committed else ["written.erased"]
        assert [e["event"] for e in events] == expected
        with pytest.raises(NoAssignment):
            _grade(other, assigned[second], second)
        assert WrittenStore(store).progress(round_id, org=ORG_A)["assignments"] == {
            "graded": int(committed),
            "open": 0,
            "withdrawn": 2 - int(committed),
        }
        assert not inspect_store(db_target, store.phi, {"draft": DRAFT})
        assert store.verify(notes=True)["ok"]
