# SPDX-License-Identifier: Apache-2.0
"""Paid work on reviewed data is accounted for even when no figure can be shown."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextvars import Context
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, Decision
from mendari.core import tenancy
from mendari.core.agent_store import AgentStore, CheckedDataset, StoreError
from mendari.core.decision import DecisionResult
from mendari.errors import EvaluationUnrecorded, JobPaused, StoreBusy
from mendari.evals.corrections import jsonl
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


def library(sample: Sample) -> JobStore:
    return JobStore(
        sample.agents, served=dict, decision_for=lambda a, p: Decision(a, origin_cap=False)
    )


def attempts(sample: Sample, before: int) -> list[tuple[str, str]]:
    with sample.world.db._db.snapshot() as db:
        rows = db.all(
            "SELECT decision_id,payload FROM audit_events WHERE event='input.read' ORDER BY seq"
        )
    return [(row["decision_id"], json.loads(row["payload"])["reader"]) for row in rows[before:]]


@pytest.mark.parametrize("reader", [None, "", "    ", "someone-else"])
def test_an_unattributed_or_misattributed_library_call_cannot_take_a_reviewed_slice(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, reader: str | None
) -> None:
    jobs = library(sample)
    job = sample.create().json()
    sent = meter(monkeypatch)
    before = reads(sample)
    actor = "reviewer" if reader == "someone-else" else None
    with tenancy.acting_for(ORG_A, requester=actor), pytest.raises(StoreError) as refused:
        jobs.advance(ORG_A, job["id"], reader=reader, pay_again=True)
    assert refused.value.status == 403
    assert jobs.job(ORG_A, job["id"]) == job
    assert not sent and not charged(sample) and not attempts(sample, before)
    assert jobs.advance(ORG_A, job["id"], reader="reviewer")["state"] == "done"
    assert {who for _, who in attempts(sample, before)} == {"reviewer"}


def test_a_scoped_library_run_without_reader_accounts_for_a_cut_attempt_and_pauses(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = sample.create().json()["id"]
    before = reads(sample)

    def cut(n: int) -> None:
        run = waiting_run()
        assert run
        run.mark(StoreBusy("lock"))

    sent = meter(monkeypatch, after=cut)
    with tenancy.acting_for(ORG_A, requester="library-reader"):
        with pytest.raises(EvaluationUnrecorded) as refused:
            library(sample).advance(ORG_A, job)
        assert refused.value.paid_again
        with pytest.raises(JobPaused):
            library(sample).advance(ORG_A, job)
    assert len(sent) == charged(sample) == 1
    assert attempts(sample, before) == [(sample.cases[-1], "library-reader")]


def test_reader_omitted_and_both_terminal_save_and_pause_lost_still_need_payment_consent(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = sample.create().json()["id"]
    before = reads(sample)
    sent = meter(monkeypatch)
    refresh = AgentStore.refresh_dataset

    def deny(self: AgentStore, org: str, ident: str, checked: CheckedDataset) -> CheckedDataset:
        if sent:
            raise StoreError("reviewed source unavailable", 409)
        return refresh(self, org, ident, checked)

    def busy(*args: Any, **kw: Any) -> None:
        raise StoreBusy("row")

    with tenancy.acting_for(ORG_A, requester="library-reader"):
        with monkeypatch.context() as patch:
            patch.setattr(AgentStore, "refresh_dataset", deny)
            patch.setattr(JobStore, "_fail", busy)
            patch.setattr(JobStore, "_release", lambda *a, **kw: None)
            with pytest.raises(EvaluationUnrecorded) as refused:
                library(sample).advance(ORG_A, job)
            assert refused.value.paid_again
        with sample.world.db._db.session(exclusive=False) as db:
            db.all(
                "UPDATE store_jobs SET claimed_until=? WHERE id=?",
                ("2021-01-01T00:00:00+00:00", job),
            )
        for _ in range(2):
            with pytest.raises(JobPaused):
                library(sample).advance(ORG_A, job)
        assert len(sent) == charged(sample) == 1
        assert attempts(sample, before) == [(sample.cases[-1], "library-reader")]
        assert library(sample).advance(ORG_A, job, pay_again=True)["state"] == "done"
    assert len(sent) == charged(sample) == 1 + len(sample.cases)
    assert len(attempts(sample, before)) == len(sent)
    assert sample.world.db.verify(notes=True)["ok"]


def test_ordinary_jobs_do_not_become_improvements_when_the_caller_supplies_a_reader(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An ordinary case id can be the same as a decision id without being its input.
    cases = [{"id": sample.cases[0], "input": {"message": {"body": "synthetic"}}}]
    ordinary = sample.agents.add_dataset(
        ORG_A, jsonl(cases), name="improvement", digest=sample.version, by="author"
    )
    jobs = library(sample)
    job = jobs.create(ORG_A, by="author", digest=sample.version, dataset={"id": ordinary["id"]})
    before = reads(sample)
    sent = meter(monkeypatch)
    assert jobs.advance(ORG_A, job["id"], reader="reader")["state"] == "done"
    assert len(sent) == charged(sample) == 1 and not attempts(sample, before)


@pytest.mark.parametrize("fault", ["after-first", "before-second", "after-second"])
def test_an_attempted_read_is_chained_once_across_late_replies_and_batch_retries(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from mendari.core.audit import _decisions

    job = sample.create().json()["id"]
    before = reads(sample)
    sent = meter(monkeypatch)
    monkeypatch.setattr(_decisions, "_APPEND_BATCH", 2)
    with sample.world.db._db.snapshot() as opened:
        kind = type(opened)
    complete = kind.commit_with
    batches: list[list[str]] = []

    def interrupt(self: Any, *args: Any, **kw: Any) -> Any:
        staged = self.staged.get("audit_events")
        if not staged or staged[2][0]["event"] != "input.read":
            return complete(self, *args, **kw)
        batches.append([item["decision_id"] for item in staged[2]])
        if fault == "before-second" and len(batches) == 2:
            raise StoreBusy("lock")
        result = complete(self, *args, **kw)
        if len(batches) == {"after-first": 1, "after-second": 2}.get(fault):
            assert self.committed
            raise StoreBusy("connection")
        return result

    monkeypatch.setattr(kind, "commit_with", interrupt)
    assert sample.run(job).json()["state"] == "done"
    expected = list(reversed(sample.cases))
    assert [key for key, _ in attempts(sample, before)] == expected
    assert batches == [expected[:2]] + [expected[2:]] * (2 if fault == "before-second" else 1)
    assert charged(sample) == len(sent) == len(sample.cases)
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("erase_at", [1, 3])
def test_proposal_denial_reports_the_exact_calls_the_usage_ledger_could_not_keep(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, erase_at: int, caplog: pytest.LogCaptureFixture
) -> None:
    before = reads(sample)
    # Erasure is a different request. Its commit must not make the evaluation
    # request look partly committed to the server's refusal handler.
    sent = meter(
        monkeypatch, after=lambda n: Context().run(sample.erase) if n == erase_at else None
    )
    writes = []

    def busy(*args: Any, **kwargs: Any) -> None:
        writes.append(1)
        raise StoreBusy("statement")

    monkeypatch.setattr(type(sample.world.db), "add_usage", busy)
    reply = sample.world.client.get(
        f"/api/store/versions/{sample.version}/proposed-tests",
        params={"dataset": sample.dataset},
        headers=sample.headers,
    )
    assert reply.status_code == 503 and reply.json()["error"] == "EvaluationUnrecorded"
    assert f"({erase_at} call" in reply.json()["detail"] and "cases" not in reply.json()
    errors = [r.__dict__["fields"] for r in caplog.records if r.message == "eval.unrecorded"]
    assert [(error["reason"], error["count"]) for error in errors] == [("statement", erase_at)]
    assert writes == [1] and charged(sample) == 0
    assert len(sent) == len(attempts(sample, before)) == erase_at
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("erase_at", [1, 3])
def test_denial_after_supersession_reports_every_whole_lost_case_and_only_its_own_usage(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, erase_at: int
) -> None:
    job = sample.create().json()["id"]
    before = reads(sample)

    def replace_claim(n: int) -> None:
        if n == erase_at:
            with sample.world.db._db.session(exclusive=False) as db:
                db.all("UPDATE store_jobs SET claim='successor' WHERE id=?", (job,))
            sample.erase()

    sent = meter(monkeypatch, after=replace_claim)
    answer = sample.run(job).json()
    assert answer["lost"] == erase_at and answer["held"] and answer["state"] == "running"
    assert sample.run(job).json()["held"]
    with sample.world.db._db.snapshot() as db:
        row = db.one("SELECT * FROM store_jobs WHERE id=?", (job,))
        assert row and row["claim"] == "successor" and row["claimed_until"]
        assert row["done"] == 0 and row["lines"] == "[]" and row["error"] is None
        assert not db.all("SELECT id FROM eval_reports")
    assert len(sent) == len(attempts(sample, before)) == charged(sample) == erase_at
    assert sample.world.db.verify(notes=True)["ok"]


def test_an_expired_old_reviewed_claim_needs_consent_even_without_a_prefix(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = sample.create().json()["id"]
    with sample.world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_jobs SET state='running', claim=?, claimed_until=? WHERE id=?",
            ("a" * 32, "2021-01-01T00:00:00+00:00", job),
        )
    sent = meter(monkeypatch)
    with pytest.raises(JobPaused):
        library(sample).advance(ORG_A, job, reader="reviewer")
    assert not sent
    assert library(sample).advance(ORG_A, job, reader="reviewer", pay_again=True)["state"] == "done"
    assert len(sent) == charged(sample) == len(sample.cases)


@pytest.mark.parametrize("change", ["route", "claim"])
def test_a_misclassified_reference_cannot_dispatch_a_reviewed_case(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    job = sample.create().json()["id"]
    sent = meter(monkeypatch)
    before = reads(sample)
    if change == "route":
        # A stale route lookup is not permission to use the signed-in person's name.
        monkeypatch.setattr(AgentStore, "dataset_kind", lambda *args: "upload")
        reply = sample.world.client.post(
            f"/api/store/jobs/{job}/advance", headers=sample.world.as_(ORG_A, "agent_author")
        )
        assert reply.status_code == 403 and library(sample).job(ORG_A, job)["state"] == "queued"
    else:
        # The locked lookup sees "upload", while the source snapshot sees the real kind.
        with sample.world.db._db.session(exclusive=False) as db:
            db.all("UPDATE store_datasets SET kind='upload' WHERE id=?", (sample.dataset,))
        decide = JobStore._slice

        def restore(self: JobStore, *args: Any, **kwargs: Any) -> Any:
            with self.store._db.session(exclusive=False) as db:
                db.all("UPDATE store_datasets SET kind='improvement' WHERE id=?", (sample.dataset,))
            return decide(self, *args, **kwargs)

        monkeypatch.setattr(JobStore, "_slice", restore)
        assert library(sample).advance(ORG_A, job)["state"] == "failed"
    assert not sent and not attempts(sample, before) and not charged(sample)
    assert sample.world.db.verify(notes=True)["ok"]


def test_a_permanently_refused_second_batch_leaves_only_the_first_and_pauses_the_job(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.audit import _decisions
    from mendari.evals import store_jobs

    job = sample.create().json()["id"]
    sent = meter(monkeypatch)
    before = reads(sample)
    monkeypatch.setattr(_decisions, "_APPEND_BATCH", 2)
    monkeypatch.setattr(store_jobs, "within_stop", lambda end: 0.0)
    with sample.world.db._db.snapshot() as opened:
        kind = type(opened)
    complete = kind.commit_with

    def refuse(self: Any, *args: Any, **kw: Any) -> Any:
        staged = self.staged.get("audit_events")
        if staged and staged[2][0]["event"] == "input.read" and len(staged[2]) == 1:
            raise StoreBusy("lock")
        return complete(self, *args, **kw)

    monkeypatch.setattr(kind, "commit_with", refuse)
    for _ in range(2):
        answer = sample.run(job)
        assert answer.status_code == 503 and answer.json()["paid_again"]
        assert "retry-after" not in answer.headers
    assert [key for key, _ in attempts(sample, before)] == sample.cases[::-1][:2]
    assert len(sent) == charged(sample) == len(sample.cases)
    assert library(sample).job(ORG_A, job)["done"] == 0
    assert sample.world.db.verify(notes=True)["ok"]


def test_postgres_losing_the_first_read_reply_after_commit_keeps_each_batch_once(
    triage_agent: Agent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cut only the temporary test connection once Postgres confirms the first batch."""
    from mendari.core import failpoints
    from mendari.core.audit import _decisions
    from tests.conftest import encrypted_store, postgres_target
    from tests.test_improvement_sources import reviewed
    from tests.test_record_write import cut

    with postgres_target() as url, encrypted_store(url) as store:
        data = reviewed(store, tmp_path, triage_agent)
        source = data.add()
        jobs = JobStore(data.agents, served=dict, decision_for=lambda a, p: Decision(a))
        job = jobs.create(ORG_A, by="author", digest=data.digest, dataset={"id": source["id"]})
        monkeypatch.setattr(_decisions, "_APPEND_BATCH", 1)
        sent = meter(monkeypatch)
        interrupted: list[int] = []

        def disconnect(name: str, context: Mapping[str, Any]) -> None:
            staged = context["session"].staged.get("audit_events")
            if staged and staged[2][0]["event"] == "input.read" and not interrupted:
                cut(completed=True, url=url, pids=interrupted)(name, context)

        with failpoints.install({"db.commit.sent": disconnect}):
            assert jobs.advance(ORG_A, job["id"], reader="second-reader")["state"] == "done"
        assert len(interrupted) == 1 and len(sent) == len(data.records)
        with store._db.snapshot() as db:
            events = db.all(
                "SELECT decision_id,payload FROM audit_events WHERE event='input.read' ORDER BY seq"
            )
            charges = db.all("SELECT calls FROM usage_ledger WHERE purpose='evaluation'")
        observed = [
            row["decision_id"]
            for row in events
            if json.loads(row["payload"])["reader"] == "second-reader"
        ]
        assert observed == [item["id"] for item in data.records]
        assert sum(row["calls"] for row in charges) == len(sent) and store.verify(notes=True)["ok"]


@pytest.mark.parametrize("work", ["job", "proposal"])
def test_incomplete_read_evidence_blocks_figures_but_keeps_measured_calls(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, work: str
) -> None:
    """An audit write can skip a decision it no longer finds for this owner."""
    before = reads(sample)
    sent = meter(monkeypatch)
    chain = type(sample.world.db).chain_input_reads

    def missing(self: Any, org: str, ids: list[str], *, reader: str, **kw: Any) -> int:
        return chain(self, org, ids[:-1], reader=reader, **kw)

    monkeypatch.setattr(type(sample.world.db), "chain_input_reads", missing)
    if work == "job":
        reply = sample.run(sample.create().json()["id"])
        assert reply.json()["state"] == "failed" and reply.json()["report_id"] is None
    else:
        reply = sample.world.client.get(
            f"/api/store/versions/{sample.version}/proposed-tests",
            params={"dataset": sample.dataset},
            headers=sample.headers,
        )
        assert reply.status_code == 409 and "cases" not in reply.json()
    assert len(attempts(sample, before)) == len(sample.cases) - 1
    assert len(sent) == charged(sample) == len(sample.cases)
    assert sample.world.db.verify(notes=True)["ok"]
