# SPDX-License-Identifier: Apache-2.0
"""An already queued consumer cannot turn a deleted source back into a usable case."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from mendari import Decision
from mendari.core import tenancy
from mendari.core.agent_store import AgentStore, CheckedDataset
from mendari.core.decision import DecisionResult
from mendari.errors import StoreBusy
from mendari.evals.store_jobs import JobStore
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
