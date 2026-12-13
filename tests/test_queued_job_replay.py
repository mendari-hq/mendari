# SPDX-License-Identifier: Apache-2.0
"""Job creation is an immutable queued answer. Progress belongs to the job resource."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest

from mendari.client import Client
from mendari.core import failpoints
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from mendari.evals.store_jobs import JobStore
from mendari.server.auth import Principal
from tests.support.registry import HTTPS
from tests.test_client_contract import JSON_DROPS, Dropping
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY
from tests.test_store_jobs import SERVED, _author, _copy, _dataset, _run
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world

JOBS = "/api/store/jobs"


def post(world: Store, body: dict[str, Any], key: str = KEY) -> Any:
    return world.client.post(JOBS, json=body, headers={**_author(world), HEADER: key})


def queued(world: Store) -> list[dict[str, Any]]:
    with world.db._db.snapshot() as db:
        jobs = db.all("SELECT id,state,done FROM store_jobs WHERE org=?", (ORG_A,))
        made = db.all("SELECT seq FROM audit_events WHERE event = 'store_job.created'")
        quota = db.all("SELECT jobs FROM store_usage WHERE org=?", (ORG_A,))
        assert len(made) == len(jobs) == sum(int(row["jobs"]) for row in quota)
        return jobs


@pytest.mark.parametrize("named", [False, True])
def test_job_creation_replays_original_queue_position_after_the_report(
    world: Store, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    if named:
        body: dict[str, Any] = {"agent": SERVED, "dataset": {"name": "test"}}
    else:
        version = _copy(world)
        dataset = _dataset(world, version, n=3).json()
        body = {"version": version, "dataset": {"id": dataset["id"]}}
    a = post(world, body)
    assert a.status_code == 201, a.text
    original = a.json()
    assert original["state"] == "queued" and original["done"] == 0
    assert original["report_id"] is original["finished_at"] is original["error"] is None
    finished = _run(world, original["id"])
    assert finished["state"] == "done" and finished["done"] == original["total"]
    before = queued(world)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("replay reloaded a version or dataset")

    monkeypatch.setattr(JobStore, "_target", unexpected)
    monkeypatch.setattr(JobStore, "_dataset", unexpected)
    retry = post(world, body)
    assert retry.status_code == 201 and retry.headers[REPLAY] == "true"
    assert retry.json() == {**original, "replay": COMPLETE}
    assert post(world, {**body, "variants": {"new": "value"}}).status_code == 422
    assert queued(world) == before and len(before) == 1 and world.db.verify()["ok"]


def test_original_job_answer_requires_unchanged_creation_evidence(world: Store) -> None:
    body = {"agent": SERVED, "dataset": {"name": "test"}}
    result = post(world, body)
    assert result.status_code == 201, result.text
    with world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_jobs SET dataset_cases=dataset_cases+1 WHERE id=?", (result.json()["id"],)
        )
    assert post(world, body).status_code == 410
    assert len(queued(world)) == 1


def test_an_improvement_job_rechecks_permission_without_reading_inputs(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = {**sample.headers, HEADER: KEY}
    body = {"version": sample.version, "dataset": {"id": sample.dataset}}
    request = sample.world.client.post
    first = request(JOBS, json=body, headers=headers)
    assert first.status_code == 201, first.text
    sample.erase()
    again = request(JOBS, json=body, headers=headers)
    assert again.status_code == 201 and again.json() == {**first.json(), "replay": COMPLETE}
    allowed = Principal.may
    monkeypatch.setattr(
        Principal,
        "may",
        lambda self, permission: permission != "read_input" and allowed(self, permission),
    )
    assert request(JOBS, json=body, headers=headers).status_code == 403
    assert len(queued(sample.world)) == 1


@pytest.mark.parametrize("before", [True, False])
def test_an_interrupted_queue_commit_recovers_the_same_job_id(world: Store, before: bool) -> None:
    body = {"agent": SERVED, "dataset": {"name": "test"}}
    point = "db.commit.before" if before else "db.commit.after"
    identifiers: list[str] = []

    def opened(name: str, info: Mapping[str, Any]) -> None:
        claim = claimed("store_job.created")
        if claim and info["lock"]:
            identifiers.append(claim.ids[0])

    def cut(name: str, info: Mapping[str, Any]) -> None:
        if len(identifiers) == 1:
            identifiers.append("cut")
            raise StoreBusy("statement")

    with failpoints.install({"db.session.open": opened, point: cut}):
        first = post(world, body)
    assert len(identifiers) == 2
    if before:
        assert first.status_code == 503 and not queued(world)
    else:
        assert first.status_code == 201 and first.headers[REPLAY] == "true"
    answered = post(world, body)
    assert answered.status_code == 201 and answered.json()["id"] == identifiers[0]
    assert len(queued(world)) == 1


def test_two_concurrent_creations_keep_one_quota_unit(world: Store) -> None:
    _author(world)
    gate = Barrier(2, timeout=20)
    body = {"agent": SERVED, "dataset": {"name": "test"}}

    def run(i: int) -> Any:
        gate.wait()
        return post(world, body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(run, range(2)))
    assert 201 in [r.status_code for r in answers]
    for response in answers:
        assert response.status_code == 201 or (
            response.status_code == 409 and response.headers["retry-after"]
        )
    reply = post(world, body)
    assert reply.status_code == 201 and reply.headers[REPLAY] == "true"
    assert queued(world) == [{"id": reply.json()["id"], "state": "queued", "done": 0}]


@pytest.mark.parametrize("cut", JSON_DROPS)
def test_a_python_client_recovers_after_an_unread_queue_receipt(world: Store, cut: str) -> None:
    transport = Dropping(world.client, {("POST", JOBS): [cut]})
    with Client(
        HTTPS, session_cookie=_author(world)["cookie"], organization=ORG_A, transport=transport
    ) as client:
        answer = client.create_job({"name": "test"}, agent=SERVED, key=KEY)
    assert answer.replayed == (cut != "before") and answer.body["state"] == "queued"
    assert len(queued(world)) == 1


def test_an_expired_queue_owner_writes_nothing_and_a_retry_uses_the_reserved_id(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = JobStore._target
    reserved: list[str] = []

    def expired(self: JobStore, *args: Any, **kw: Any) -> Any:
        selected = target(self, *args, **kw)
        claim = claimed("store_job.created")
        assert claim is not None
        reserved.append(claim.ids[0])
        with world.db._db.session(exclusive=False) as db:
            db.all(
                "UPDATE idempotency_keys SET lease_until=0 WHERE result_kind='store_job.created'"
            )
        return selected

    body = {"agent": SERVED, "dataset": {"name": "test"}}
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_target", expired)
        stale = post(world, body)
    assert stale.status_code == 503 and not queued(world)
    answer = post(world, body)
    assert answer.status_code == 201 and reserved == [answer.json()["id"]]
    assert len(queued(world)) == 1


def test_new_job_cannot_substitute_a_different_served_version_after_reservation(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = JobStore._target

    def changed(self: JobStore, *args: Any, **kw: Any) -> Any:
        agent, named = target(self, *args, **kw)
        return agent, {**named, "digest": "sha256:" + "7" * 64}

    body = {"agent": SERVED, "dataset": {"name": "test"}}
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_target", changed)
        result = post(world, body)
    assert result.status_code == 409 and "retry-after" not in result.headers
    assert not queued(world)
    assert post(world, body).status_code == 201
    assert len(queued(world)) == 1


@pytest.mark.parametrize("pooled", [False, True])
def test_an_unknown_postgres_guard_count_recovers_the_queued_job(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, pooled: bool
) -> None:
    from contextlib import contextmanager

    from tests.conftest import postgres_target
    from tests.test_idempotency import pooled_database
    from tests.test_record_write import cut
    from tests.test_store_uploads import store_world

    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        body = {"agent": SERVED, "dataset": {"name": "test"}}
        pids: list[int] = []
        lose = cut(completed=True, url=url, pids=pids)

        def interrupted(name: str, info: Mapping[str, Any]) -> None:
            if claimed("store_job.created") and info["session"].exclusive:
                lose(name, info)

        with failpoints.install({"db.commit.sent": interrupted}):
            reply = post(site, body)
        assert len(pids) == 1 and reply.status_code == 201
        assert post(site, body).json()["id"] == reply.json()["id"]
        assert len(queued(site)) == 1
