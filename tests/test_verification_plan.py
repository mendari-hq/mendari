# SPDX-License-Identifier: Apache-2.0
"""Functional SQL-plan checks for paged /5 verification."""

from __future__ import annotations

from pathlib import Path

import pytest

from mendari import Agent, AuditStore, Decision
from tests.conftest import message
from tests.test_verify_complete import ROUTINE, SCREENED


def test_both_full_and_tail_checks_count_real_reads(tmp_path: Path, triage_agent: Agent) -> None:
    from tests.support.verification_plan import measure

    with AuditStore(tmp_path / "new.db") as store:
        engine = Decision(triage_agent, providers=SCREENED, store=store)
        first = engine(message(ROUTINE))
        assert store.record_checkpoint()["ok"]
        for _ in range(8):
            child = engine.decide(message(ROUTINE), after=[first.id])
            store.record_feedback(child.id, rating="up", reporter="author", note="synthetic")
        result = measure(store)
    assert result["full"]["checked"] == 17 and result["tail"]["checked"] == 16
    assert result["full"]["notes"] == {"checked": 8, "erased": 0, "unchecked": 0}
    assert result["full"]["queries"]["settlement"] == 1
    assert result["full"]["queries"]["ancestors"] == 1
    assert result["full"]["queries"]["notes"] == 1
    assert not set(result["tail"]["queries"]) & {"ancestors", "settlement", "notes"}
    assert set(result["plans"]) == {"ancestors", "settlement"}
    for plan in result["plans"].values():
        assert plan["index"] and not plan["scan_history"] and not plan["spill"]
    assert "synthetic" not in str(result) and first.id not in str(result)


@pytest.mark.parametrize("ids", [1, 3, 500])
def test_decision_batches_use_the_subject_index_at_every_width(ids: int) -> None:
    from tests.support.verification_plan import plans

    with AuditStore(":memory:") as store, store._db.snapshot(long=True) as db:
        found = plans(db, [f"subject-{n}" for n in range(ids)], 1000000)
    assert all(row["index"] and not row["scan_history"] for row in found.values())
    assert all(row["subjects"] == ids for row in found.values())


def test_a_plan_is_for_one_nonempty_batch_of_distinct_subjects() -> None:
    from tests.support.verification_plan import plans

    with AuditStore(":memory:") as store, store._db.snapshot(long=True) as db:
        for sample in ([], ["same", "same"], [f"subject-{n}" for n in range(501)]):
            with pytest.raises(ValueError, match="batch"):
                plans(db, sample, 1000000)


def test_measurement_requires_a_nonempty_checkpoint_and_suffix(triage_agent: Agent) -> None:
    from tests.support.verification_plan import measure

    with AuditStore(":memory:") as store:
        Decision(triage_agent, providers=SCREENED, store=store)(message(ROUTINE))
        with pytest.raises(RuntimeError, match="checkpoint"):
            measure(store)
        assert store.record_checkpoint()["ok"]
        with pytest.raises(RuntimeError, match="checkpoint"):
            measure(store)


def test_a_wide_parent_set_still_uses_the_subject_index_after_statistics(
    tmp_path: Path, triage_agent: Agent
) -> None:
    import sqlite3

    from tests.support.verification_plan import plans

    path = tmp_path / "fanout.db"
    with AuditStore(path) as store:
        engine = Decision(triage_agent, providers=SCREENED, store=store)
        root = engine(message(ROUTINE))
        ids = [root.id]
        for _ in range(95):
            ids.append(engine.decide(message(ROUTINE), after=[root.id]).id)
        for i in range(60):
            offset = (i % 6) * 16
            engine.decide(message(ROUTINE), after=ids[offset : offset + 16])
        assert store.verify()["events"] == 156
        with sqlite3.connect(path) as conn:
            conn.execute("ANALYZE audit_events")
        conn.close()
        with store._db.snapshot(long=True) as db:
            for before in range(97, 157, 6):
                ancestry = plans(db, ids, before)["ancestors"]
                assert ancestry["index"] and not ancestry["spill"] and not ancestry["scan_history"]


def test_postgres_plans_do_not_rescan_history_per_batch() -> None:
    from tests.conftest import postgres_target
    from tests.support.verification_plan import plans

    # Only a plan control, separate from the scale fixture. A broad subject
    # sample on a freshly written table used to scan every event in each batch.
    with postgres_target() as url, AuditStore(url) as store:
        for n in range(20):
            entries = [
                (f"subject-{i}", {"version": "trial", "org": "synthetic"})
                for i in range(n * 500, (n + 1) * 500)
            ]
            with store._db.session(exclusive=True) as writer:
                store._append_many(writer, "notice.acknowledged", entries)
        with store._db.snapshot(long=True) as db:
            observed = plans(db, [f"subject-{i}" for i in range(500)], 10_001)
        for item in observed.values():
            assert item["index"] and not item["scan_history"] and not item["spill"], item
            assert item["rows_touched"] <= 1000
