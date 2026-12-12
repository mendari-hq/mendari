# SPDX-License-Identifier: Apache-2.0
"""Paid work on reviewed data is accounted for even when no figure can be shown."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from mendari import Decision
from mendari.core.agent_store import AgentStore, CheckedDataset, StoreError
from mendari.core.decision import DecisionResult
from mendari.errors import StoreBusy
from mendari.evals.store_jobs import JobStore
from mendari.providers.base import Metered, waiting_run
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_store_improvement import ORG_A
from tests.test_store_improvement import world as world


def charged(data: Sample) -> int:
    with data.world.db._db.snapshot() as db:
        rows = db.all(
            "SELECT calls FROM usage_ledger WHERE org=? AND purpose='evaluation'", (ORG_A,)
        )
    return sum(int(r["calls"]) for r in rows)


def reads(data: Sample) -> int:
    with data.world.db._db.snapshot() as db:
        rows = db.all("SELECT decision_id FROM audit_events WHERE event='input.read'")
    return len(rows)


def meter(monkeypatch: pytest.MonkeyPatch, *, after: Any = None) -> list[str]:
    original = Decision.decide
    sent: list[str] = []

    def answer(self: Decision, *a: Any, **kw: Any) -> DecisionResult:
        result = original(self, *a, **kw)
        sent.append(result.id)
        if after:
            after(len(sent))
        return replace(result, usage={"llm": Metered(calls=1, priced=1, input_tokens=5)})

    monkeypatch.setattr(Decision, "decide", answer)
    return sent


@pytest.mark.parametrize("erase", [True, False])
def test_every_proposal_call_counts_even_when_publication_is_refused(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, erase: bool
) -> None:
    sent = meter(monkeypatch, after=lambda n: sample.erase() if erase and n == 1 else None)
    before = reads(sample)
    reply = sample.world.client.get(
        f"/api/store/versions/{sample.version}/proposed-tests",
        params={"dataset": sample.dataset},
        headers=sample.headers,
    )
    assert reply.status_code == (409 if erase else 200)
    assert charged(sample) == len(sent) == (1 if erase else len(sample.cases))
    assert reads(sample) - before == len(sent)
    assert sample.world.db.verify(notes=True)["ok"]


def test_a_paid_interrupted_case_is_audited_even_with_no_whole_result(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cut(n: int) -> None:
        run = waiting_run()
        assert run
        run.mark(StoreBusy("lock"))

    job = sample.create().json()["id"]
    sent = meter(monkeypatch, after=cut)
    before = reads(sample)
    answer = sample.run(job)
    assert answer.status_code == 503 and answer.json()["paid_again"]
    assert charged(sample) == len(sent) == 1
    assert reads(sample) - before == 1
    assert sample.run(job).status_code == 503 and len(sent) == 1


@pytest.mark.parametrize("pause_busy", [False, True])
def test_lost_terminal_save_cannot_silently_repeat_paid_cases(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, pause_busy: bool
) -> None:
    job = sample.create().json()["id"]
    sent = meter(monkeypatch)
    refresh = AgentStore.refresh_dataset

    def deny(self: AgentStore, org: str, ident: str, checked: CheckedDataset) -> CheckedDataset:
        if sent:
            raise StoreError("the reviewed source cannot be verified", 409)
        return refresh(self, org, ident, checked)

    def busy(*a: Any, **kw: Any) -> None:
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, "refresh_dataset", deny)
        patch.setattr(JobStore, "_fail", busy)
        if pause_busy:
            patch.setattr(JobStore, "_release", lambda *a, **kw: None)
        first = sample.run(job)
        assert first.status_code == 503 and first.json().get("paid_again")
        assert "retry-after" not in first.headers
    with sample.world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_jobs SET claimed_until=? WHERE id=? AND claimed_until IS NOT NULL",
            ("2021-01-01T00:00:00+00:00", job),
        )
    for _ in range(2):
        paused = sample.run(job)
        assert paused.status_code == 503 and paused.json()["paid_again"]
    assert len(sent) == charged(sample) == 1
    completed = sample.world.client.post(
        f"/api/store/jobs/{job}/advance", json={"pay_again": True}, headers=sample.headers
    )
    assert completed.json()["state"] == "done"
    assert len(sent) == charged(sample) == 1 + len(sample.cases)
    assert sample.world.db.verify(notes=True)["ok"]


def test_oversize_progress_is_rejected_before_taking_the_lock(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core import db
    from mendari.evals import store_jobs

    job = sample.create().json()["id"]
    sent = meter(monkeypatch)
    original = store_jobs._lines

    def large(built: Any) -> list[dict[str, Any]]:
        lines = original(built)
        lines[-1]["extra"] = "x" * (db.LOCK_WRITE_BYTES + 1)
        return lines

    monkeypatch.setattr(store_jobs, "_lines", large)
    before = dict(db.BYTES_OVER)
    reply = sample.run(job)
    assert reply.status_code == 200 and reply.json()["state"] == "failed"
    assert reply.json()["done"] == 0 and charged(sample) == len(sent) == len(sample.cases)
    assert before == db.BYTES_OVER
    with sample.world.db._db.snapshot() as conn:
        assert not conn.all("SELECT id FROM eval_reports")


@pytest.mark.parametrize("denied", [True, False])
def test_an_acknowledged_write_followed_by_busy_cannot_count_the_same_usage_again(
    sample: Sample, denied: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = sample.create().json()["id"]
    sent = meter(monkeypatch, after=lambda n: sample.erase() if denied and n == 1 else None)
    with sample.world.db._db.snapshot() as opened:
        kind = type(opened)
    complete = kind.commit_with
    cut: list[bool] = []

    def late(self: Any, writes: Any, *args: Any, **kwargs: Any) -> Any:
        answer = complete(self, writes, *args, **kwargs)
        tables = {item.table for item in getattr(writes, "writes", writes)}
        if "usage_ledger" in tables and "store_jobs" in tables and not cut:
            assert self.committed
            cut.append(True)
            raise StoreBusy("connection")
        return answer

    monkeypatch.setattr(kind, "commit_with", late)
    reply = sample.run(job)
    assert cut and reply.status_code == 200
    assert reply.json()["state"] == ("failed" if denied else "done")
    assert len(sent) == charged(sample) == (1 if denied else len(sample.cases))
