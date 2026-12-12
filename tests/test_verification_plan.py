# SPDX-License-Identifier: Apache-2.0
"""Functional SQL-plan checks for paged /5 verification."""

from __future__ import annotations

from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision
from tests.conftest import message
from tests.test_verify_complete import ROUTINE, SCREENED


def test_both_full_and_tail_checks_count_real_reads(tmp_path: Any, triage_agent: Agent) -> None:
    from tests.support.verification_plan import measure

    with AuditStore(tmp_path / "new.db") as store:
        engine = Decision(triage_agent, providers=SCREENED, store=store)
        first = engine(message(ROUTINE))
        assert store.record_checkpoint()["ok"]
        for i in range(8):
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

    with AuditStore(":memory:") as store:
        with store._db.snapshot(long=True) as db:
            found = plans(db, [f"subject-{n}" for n in range(ids)], 1000000)
    assert all(row["index"] and not row["scan_history"] for row in found.values())
    assert all(row["subjects"] == ids for row in found.values())
