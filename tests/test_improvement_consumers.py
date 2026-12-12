# SPDX-License-Identifier: Apache-2.0
"""An already queued consumer cannot turn a deleted source back into a usable case."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import pytest

from mendari import Decision
from mendari.core import tenancy
from mendari.core.agent_store import AgentStore, CheckedDataset, StoreError
from mendari.core.decision import DecisionResult
from mendari.errors import NoOrganization, StoreBusy
from mendari.evals.store_jobs import JobStore
from mendari.providers.base import Metered
from tests.test_store_improvement import (
    BODIES,
    ORG_A,
    Store,
    _author_reader,
    _build,
    _corrected,
    _draft,
)
from tests.test_store_improvement import world as world


@dataclass(frozen=True)
class Sample:
    world: Store
    headers: dict[str, str]
    dataset: str
    version: str
    cases: list[str]

    @property
    def agents(self) -> AgentStore:
        found: AgentStore = self.world.client.app.state.agent_store  # type: ignore[attr-defined]
        return found

    def erase(self) -> None:
        with tenancy.acting_for(ORG_A):
            removed = self.world.db.erase_input(
                self.cases[-1], erased_by="reader", reason="request"
            )
        assert removed["input"]

    def create(self) -> Any:
        return self.world.client.post(
            "/api/store/jobs",
            json={"version": self.version, "dataset": {"id": self.dataset}},
            headers=self.headers,
        )

    def run(self, job: str) -> Any:
        return self.world.client.post(f"/api/store/jobs/{job}/advance", headers=self.headers)

    def decide(self, *, accept: bool) -> Any:
        return self.world.client.post(
            f"/api/store/versions/{self.version}/proposed-tests/{self.dataset}/{self.cases[0]}",
            json={"accept": accept},
            headers=self.headers,
        )


@pytest.fixture
def sample(world: Store) -> Sample:
    ids = _corrected(world)
    headers = _author_reader(world)
    version = _draft(world, headers)
    dataset = _build(world, headers, version).json()["id"]
    return Sample(world, headers, dataset, version, ids)


@pytest.mark.parametrize("operation", ["approve", "dismiss", "job"])
def test_source_removal_between_read_and_commit_refuses_every_consumer(
    sample: Sample, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = AgentStore.checked_dataset
    erased = False

    def changing(self: AgentStore, org: str, dataset_id: str) -> CheckedDataset:
        nonlocal erased
        checked = original(self, org, dataset_id)
        if not erased:
            erased = True
            sample.erase()
        return checked

    monkeypatch.setattr(AgentStore, "checked_dataset", changing)
    result = sample.create() if operation == "job" else sample.decide(accept=operation == "approve")
    assert erased and result.status_code == 409, result.text
    assert not any(text in result.text for text in BODIES)
    assert sample.agents.proposals(ORG_A, sample.version) == {}
    with sample.world.db._db.snapshot() as db:
        assert not db.all("SELECT id FROM store_jobs")
    assert sample.world.db.verify(notes=True)["ok"]


def test_rerun_of_an_accepted_subset_checks_the_other_cases_first(sample: Sample) -> None:
    assert sample.decide(accept=True).status_code == 200
    sample.erase()
    reply = sample.world.client.post(
        f"/api/store/versions/{sample.version}/tests", headers=sample.headers
    )
    assert reply.status_code == 409 and "cases" not in reply.json() and "passed" not in reply.json()
    assert sample.decide(accept=False).status_code == 409
    assert sample.agents.proposals(ORG_A, sample.version) == {
        (sample.dataset, sample.cases[0]): "accepted"
    }
    assert sample.create().status_code == 409


@pytest.mark.parametrize("path", ["proposals", "job"])
def test_stop_before_the_next_case_and_before_saving_figures(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    job = sample.create().json()["id"]
    original = Decision.decide
    calls = []

    def erase_after(self: Decision, *args: Any, **kw: Any) -> DecisionResult:
        result = original(self, *args, **kw)
        calls.append(result.id)
        if len(calls) == 1:
            sample.erase()
        return result

    monkeypatch.setattr(Decision, "decide", erase_after)
    if path == "proposals":
        response = sample.world.client.get(
            f"/api/store/versions/{sample.version}/proposed-tests",
            params={"dataset": sample.dataset},
            headers=sample.headers,
        )
        assert response.status_code == 409 and "cases" not in response.json()
    else:
        response = sample.run(job)
        assert response.json()["state"] == "failed" and response.json()["done"] == 0
    assert len(calls) == 1
    assert all(body not in response.text for body in BODIES)
    with sample.world.db._db.snapshot() as db:
        assert not db.all("SELECT id FROM eval_reports")
    assert sample.world.db.verify(notes=True)["ok"]


def test_a_job_waiting_only_for_its_report_rechecks_sources(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = sample.create().json()["id"]

    def interrupted(*args: Any, **kw: Any) -> None:
        raise StoreBusy("lock")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_finish", interrupted)
        assert sample.run(job).status_code == 503
    sample.erase()
    response = sample.run(job)
    assert response.json()["state"] == "failed" and response.json()["done"] == len(sample.cases)
    with sample.world.db._db.snapshot() as db:
        assert not db.all("SELECT id FROM eval_reports")
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("step", ["_keep", "_finish"])
@pytest.mark.parametrize("change", ["erase", "replace"])
def test_job_publication_is_bound_to_the_prepared_cases(
    sample: Sample, step: str, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Move the source or job after validation, just before the write's opening."""
    job = sample.create().json()["id"]
    save = getattr(JobStore, step)
    backend = sample.world.db._db
    session = type(backend).session
    changed = False
    decide = Decision.decide
    calls = []

    def metered(self: Decision, *args: Any, **kw: Any) -> DecisionResult:
        result = decide(self, *args, **kw)
        calls.append(result.id)
        return replace(result, usage={"llm": Metered(calls=1, priced=1, input_tokens=11)})

    def intervening(self: Any, *args: Any, **kw: Any) -> Any:
        nonlocal changed
        if not changed and kw.get("exclusive"):
            changed = True
            if change == "erase":
                sample.erase()
            else:
                with session(backend, exclusive=False) as db:
                    db.all("UPDATE store_jobs SET dataset_sha256 = ? WHERE id = ?", ("c" * 64, job))
        return session(self, *args, **kw)

    def interrupted(*args: Any, **kw: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(type(backend), "session", intervening)
            return save(*args, **kw)

    monkeypatch.setattr(Decision, "decide", metered)
    monkeypatch.setattr(JobStore, step, interrupted)
    reply = sample.run(job)
    assert changed
    if reply.status_code == 503:
        reply = sample.run(job)
    assert reply.json()["state"] == "failed", reply.text
    assert reply.json()["done"] == (0 if step == "_keep" else len(sample.cases))
    assert len(calls) == len(sample.cases)
    assert not any(body in reply.text for body in BODIES)
    with backend.snapshot() as db:
        assert not db.all("SELECT id FROM eval_reports")
        rows = db.all(
            "SELECT calls, input_tokens FROM usage_ledger WHERE org = ? AND purpose = 'evaluation'",
            (ORG_A,),
        )
    assert [(r["calls"], r["input_tokens"]) for r in rows] == [(len(calls), 11 * len(calls))]
    if change == "erase":
        assert sample.world.db.verify(notes=True)["ok"]


def test_superseded_paid_improvement_saves_only_its_usage(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = sample.create().json()["id"]
    save = JobStore._keep
    decide = Decision.decide

    def metered(self: Decision, *args: Any, **kw: Any) -> DecisionResult:
        result = decide(self, *args, **kw)
        return replace(result, usage={"llm": Metered(calls=1, priced=1, output_tokens=7)})

    def superseded(self: JobStore, *args: Any, **kw: Any) -> Any:
        with self.store._db.session(exclusive=False) as db:
            db.all("UPDATE store_jobs SET claim='successor' WHERE id = ?", (job,))
        return save(self, *args, **kw)

    monkeypatch.setattr(Decision, "decide", metered)
    monkeypatch.setattr(JobStore, "_keep", superseded)
    answer = sample.run(job).json()
    assert answer["lost"] == len(sample.cases) and answer["held"]
    assert sample.run(job).json()["held"]
    with sample.world.db._db.snapshot() as db:
        row = db.one("SELECT * FROM store_jobs WHERE id = ?", (job,))
        assert row and row["done"] == 0 and row["lines"] == "[]" and row["claim"] == "successor"
        rows = db.all(
            "SELECT calls, output_tokens FROM usage_ledger "
            "WHERE org = ? AND purpose = 'evaluation'",
            (ORG_A,),
        )
    n = len(sample.cases)
    assert [(r["calls"], r["output_tokens"]) for r in rows] == [(n, n * 7)]
    assert sample.world.db.verify(notes=True)["ok"]


def test_finished_reports_survive_erasure_but_their_cases_cannot_be_compared(
    sample: Sample,
) -> None:
    first = sample.create().json()["id"]
    second = sample.create().json()["id"]
    done = [sample.run(job).json() for job in (first, second)]
    assert all(job["state"] == "done" for job in done)

    def compare() -> Any:
        return sample.world.client.get(
            "/api/store/comparisons",
            params={"draft": first, "current": second},
            headers=sample.headers,
        )

    assert compare().status_code == 200
    with sample.world.db._db.snapshot() as db:
        reports = db.all("SELECT * FROM eval_reports ORDER BY id")
    assert len(reports) == 2
    sample.erase()
    refused = compare()
    assert refused.status_code == 409 and "changed" not in refused.json()
    assert [sample.run(job).json() for job in (first, second)] == done
    with sample.world.db._db.snapshot() as db:
        assert db.all("SELECT * FROM eval_reports ORDER BY id") == reports
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("scoped", [True, False])
def test_a_missing_or_different_scope_cannot_even_claim_the_job(
    sample: Sample, scoped: bool
) -> None:
    original = sample.create().json()
    job = original["id"]
    jobs = JobStore(sample.agents, served=lambda: {}, decision_for=lambda a, p: Decision(a))
    authority = tenancy.acting_for("other") if scoped else tenancy.acting_for_nobody("operator")
    with authority:
        for access in (
            lambda: jobs.advance(ORG_A, job),
            lambda: jobs.job(ORG_A, job),
            lambda: jobs.jobs(ORG_A),
        ):
            with pytest.raises((NoOrganization, StoreError)):
                access()
    assert jobs.job(ORG_A, job) == original
    assert sample.run(job).json()["state"] == "done"


@pytest.mark.parametrize("stage", ["report", "draft", "current"])
def test_the_declared_name_of_a_different_dataset_cannot_replace_an_erased_reference(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    first = sample.create().json()["id"]
    second = sample.create().json()["id"]
    if stage == "report":

        def interrupted(*args: Any, **kw: Any) -> None:
            raise StoreBusy("lock")

        with monkeypatch.context() as patch:
            patch.setattr(JobStore, "_finish", interrupted)
            assert sample.run(first).status_code == 503
    else:
        assert sample.run(first).json()["state"] == sample.run(second).json()["state"] == "done"
    sample.erase()
    with sample.world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET dataset = ? WHERE id = ?", ('{"name":"test"}', first))
    if stage == "report":
        assert sample.run(first).json()["state"] == "failed"
        with sample.world.db._db.snapshot() as db:
            assert not db.all("SELECT id FROM eval_reports")
    else:
        params = {"draft": first, "current": second}
        if stage == "current":
            params = {"draft": second, "current": first}
        reply = sample.world.client.get(
            "/api/store/comparisons", params=params, headers=sample.headers
        )
        assert reply.status_code == 409 and "changed" not in reply.json()
    assert sample.world.db.verify(notes=True)["ok"]
