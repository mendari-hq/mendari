# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 4: a call that waits for one of Mendari's own connections is the deployment's
(re-check 3, F1).

Every remote call of a process goes out through a pool of connections the whole process shares:
the deployment's client (`providers/http.py`) or, for an organization's connection where the
deployment lists no origins, the client that opens public addresses only (`providers/reach.py`).
A call that found every connection lent waited for one, and gave up as `timeout`: the agent's
own failure, as if its service had run past its time, though the service was never asked. An
evaluation counts a call that failed as an answer that failed, and a case that does not automate
as no automated miss, so the run was kept reading safer than the agent is; and since the pools
are the whole process's, one organization's slow service could make another's evaluation read
so. Evaluations alone could hold 224 calls at once (28 slots, 8 calls each) against a pool of 64.

- **Each pool holds what the slots admit** (`server/capacity.py` `most_calls`): every slot that
  every route shares held by an evaluation, each with its eight calls under way, and each slot
  CDS Hooks keep held by a hook, with one; a command's, its workers. The re-check's
  reproduction, kept: other work holds 64 connections, all the pool had, and an evaluation run
  then is the agent's own.
- **A wait for one that runs out anyway is the deployment's**: the call is not made, and fails
  as `unavailable` (`providers.base.not_made`, as a busy store's call does). A live decision so
  failed goes to a person, recorded; a run is marked (`ConnectionsFull`), makes no other call
  and is never kept: a `503` with a `Retry-After`. The route, a job's slice and the connection
  check, on SQLite and Postgres.

The agent's service is real here, a server on this machine that answers at once, and so are the
pools: nothing is patched but the deadline, and the settings that size the slots."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import cli, settings
from mendari.core import tenancy
from mendari.core.decision import CallBudget, Decision
from mendari.errors import ConnectionsFull, EvaluationCut, ProviderError
from mendari.evals.store_jobs import JobStore
from mendari.providers import http, reach
from mendari.server import agent_routes, capacity, connection_routes
from tests.conftest import CALM_ANSWERS, CALM_VERSION, TRIAGE_DIR, security_lines
from tests.test_agent_connections import AT, serving_the_agent
from tests.test_cut_evaluations import AGENTS_OWN, CALM, DATASET, EVALS, finished, shown
from tests.test_hub_routes import ANSWERS as DEMO_ANSWERS
from tests.test_store_busy import server
from tests.test_store_jobs import _copy
from tests.test_store_uploads import ORG_A, Store, store_world

# The slots admit one piece of work, whose most calls at once are an evaluation's eight: the
# pools hold eight connections (`capacity.most_calls(1, 9)`).
ONE_SLOT = {"MENDARI_THREADS": "9", "MENDARI_MAX_DECISIONS": "1"}
EIGHT = 8


class Service:
    """An agent's service on this machine: `/agent` answers each question it is asked at once,
    as the calm agent does for the triage fixture's and confidently for the bundled agent's, and
    `/slow` is another service, which holds its caller until `release`."""

    def __init__(self) -> None:
        self.asked = 0  # calls `/agent` answered
        self.held = 0  # calls `/slow` holds now
        self._lock = threading.Lock()
        self._released = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/slow":
                    with outer._lock:
                        outer.held += 1
                    outer._released.wait(60)
                    with outer._lock:
                        outer.held -= 1
                    answer: dict[str, Any] = {}
                else:
                    with outer._lock:
                        outer.asked += 1
                    answer = outer.answered(body)
                data = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    @staticmethod
    def answered(body: dict[str, Any]) -> dict[str, Any]:
        given = {key: {"value": value, "confidence": 0.97} for key, value in DEMO_ANSWERS.items()}
        given.update(CALM_ANSWERS)
        asked = [question["key"] for question in body["questions"]]
        answers = {key: given[key] for key in asked}
        return {"model": "calm-agent", "service_version": CALM_VERSION, "answers": answers}

    def hold(self, calls: int) -> list[threading.Thread]:
        """`calls` remote calls of other work of this process to `/slow`, through the
        deployment's client: each holds one of its pool's connections until `release`."""

        def one() -> None:
            with suppress(ProviderError):
                http.post_json(None, f"{self.url}/slow", {}, headers={}, timeout_s=60)

        threads = [threading.Thread(target=one, daemon=True) for _ in range(calls)]
        for thread in threads:
            thread.start()
        waited = time.monotonic() + 10
        while self.held < calls and time.monotonic() < waited:
            time.sleep(0.01)
        assert self.held == calls, (self.held, calls)
        return threads

    def release(self, threads: list[threading.Thread]) -> None:
        self._released.set()
        for thread in threads:
            thread.join(10)

    def close(self) -> None:
        self._released.set()
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Iterator[Service]:
    """The service, as the deployment's own (`MENDARI_AGENT_URL`), each decision's deadline a
    second (a call that waits for a connection gives up then), and the deployment's client
    built afresh for the test and closed after it."""
    made = Service()
    monkeypatch.setenv("MENDARI_AGENT_URL", f"{made.url}/agent")
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    monkeypatch.setattr(settings, "decision_deadline_s", lambda: 1.0)
    http.close_shared_client()
    try:
        yield made
    finally:
        made.close()
        http.close_shared_client()


def one_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in ONE_SLOT.items():
        monkeypatch.setenv(name, value)


# -- the pools hold what the slots admit ---------------------------------------------------------


def test_the_pools_hold_a_connection_for_every_call_the_slots_admit() -> None:
    """28 slots that every route shares, each an evaluation's eight calls, and the 4 CDS Hooks
    keep, a hook's one each: 228 by default. With no bound on the slots, every thread an
    evaluation's."""
    assert capacity.EVAL_WORKERS == EIGHT
    assert capacity.most_calls(32, 40) == 28 * 8 + 4 == 228
    assert capacity.most_calls(16, 40) == 12 * 8 + 4
    assert capacity.most_calls(3, 40) == 3 * 8  # fewer than sixteen: a quarter kept, none here
    assert capacity.most_calls(1, 9) == EIGHT
    assert capacity.most_calls(0, 40) == 40 * 8  # no bound on the slots: every thread's


def test_a_server_sizes_every_pool_a_call_goes_through_to_its_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deployment's client, each proxy's pool beside it, and the client an organization's
    connection is called through: each holds what the server's slots admit, from the settings
    the server starts with."""
    from mendari.server.app import create_app

    def held(client: httpx.Client) -> set[int]:
        transports = [client._transport, *client._mounts.values()]
        pools = [getattr(t, "_pool", None) for t in transports]
        return {pool._max_connections for pool in pools if pool is not None}

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")  # a pool of its own
    http.close_shared_client()
    try:
        create_app(db_path=tmp_path / "audit.db", agents_paths=[TRIAGE_DIR])
        assert http.pool_size() == 228
        shared = http._shared_client()
        assert len(shared._mounts) >= 1 and held(shared) == {228}
        assert held(reach.public_client()) == {228}
        one_slot(monkeypatch)
        create_app(db_path=tmp_path / "audit.db", agents_paths=[TRIAGE_DIR])
        assert http.pool_size() == EIGHT
        assert held(http._shared_client()) == {EIGHT}  # built again, at its next use
        assert held(reach.public_client()) == {EIGHT}
    finally:
        http.close_shared_client()


def test_a_command_s_pools_hold_its_workers(tmp_path: Path) -> None:
    """A command asks for its workers' calls at once (`--workers`): more than the pools hold by
    default, and they hold that many."""
    out = tmp_path / "report.json"
    code = cli.main(
        ["eval", str(TRIAGE_DIR), "--dataset", "examples", "--workers", "100", "--out", str(out)]
    )
    assert code == 0
    assert http.pool_size() == 100


def test_other_work_holding_connections_leaves_an_evaluation_the_agent_s_own(
    db_target: str, monkeypatch: pytest.MonkeyPatch, service: Service
) -> None:
    """The re-check's reproduction, kept: other work of the process (64 calls to a slow
    service) holds as many connections as the pool had. The evaluation's calls waited for one
    until their deadline, the agent's service was never asked, and the run was kept, `200`, as
    AUTO 0 with 0 urgent misses where the agent's own are 12 and 4. The pool holds what the
    slots admit now (an evaluation's calls at once among them): the run is the agent's."""
    client = server(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    workers: list[int] = []
    real = agent_routes.evaluation

    def evaluation(*args: Any, **kwargs: Any) -> Any:
        workers.append(kwargs["workers"])
        return real(*args, **kwargs)

    monkeypatch.setattr(agent_routes, "evaluation", evaluation)
    others = service.hold(64)
    try:
        answer = client.post(EVALS, json=DATASET)
    finally:
        service.release(others)
    assert answer.status_code == 200, answer.text
    assert shown(answer.json()) == AGENTS_OWN and answer.json()["errors"] == {}
    assert service.asked == 24  # 12 cases, two calls each
    assert len(client.get("/api/evals").json()) == 1
    assert workers == [capacity.EVAL_WORKERS]  # what `most_calls` counts for an evaluation


# -- a wait for one that runs out anyway is the deployment's ------------------------------------


def test_an_evaluation_whose_calls_waited_for_a_connection_is_refused_and_never_kept(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    service: Service,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every connection is lent (other work holds the eight the pool has): the evaluation's
    calls wait for one until their deadline and are not made. It is refused, `503` with a
    `Retry-After`, nothing saved, and the security log says why; once a connection is free, the
    same evaluation is the agent's."""
    one_slot(monkeypatch)
    client = server(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    capsys.readouterr()
    others = service.hold(EIGHT)
    try:
        answer = client.post(EVALS, json=DATASET)
    finally:
        service.release(others)
    assert answer.status_code == 503, answer.text
    assert 1 <= int(answer.headers["retry-after"]) <= 3
    body = answer.json()
    assert body["error"] == EvaluationCut.__name__
    assert "connections to the services it calls were all in use" in body["detail"]
    said = [line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"]
    cut = [line for line in said if line["event"] == "eval.unrecorded"]
    assert [line["reason"] for line in cut] == ["connections"], said
    assert service.asked == 0  # the agent's service was never asked
    assert client.get("/api/evals").json() == []
    again = client.post(EVALS, json=DATASET)
    assert again.status_code == 200, again.text
    assert shown(again.json()) == AGENTS_OWN


def test_a_live_decision_whose_call_waited_for_a_connection_goes_to_a_person_as_unavailable(
    db_target: str, monkeypatch: pytest.MonkeyPatch, service: Service
) -> None:
    """The router's call waited for a connection until the decision's deadline: `unavailable`,
    a call not made, where it said `timeout`, the agent's own time. The screen's call came after
    the deadline, which the wait had used, and was not made either (`timeout`, as any call past
    it). The decision is recorded and goes to a person, as one whose budget a busy store could
    not count."""
    one_slot(monkeypatch)
    client = server(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    others = service.hold(EIGHT)
    try:
        decided = client.post(
            "/api/agents/mendari-test/triage/decide",
            json={"message": {"subject": "refill", "body": "a refill please"}},
        )
    finally:
        service.release(others)
    assert decided.status_code == 200, decided.text
    assert decided.json()["errors"] == {
        "destination": "unavailable",  # the router: it waited for a connection
        "urgency": "timeout",  # the screen: after the deadline
        "abusive": "timeout",
    }
    assert decided.json()["outcome"] != "AUTO"
    assert service.asked == 0


@pytest.fixture
def world(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: Service
) -> Iterator[Store]:
    """A memberships-mode server whose slots admit one piece of work (the pools hold eight)."""
    one_slot(monkeypatch)
    yield from store_world(db_target, tmp_path, monkeypatch)


def test_a_job_slice_whose_calls_waited_for_a_connection_keeps_nothing_and_runs_on(
    world: Store, service: Service
) -> None:
    """The slice decides no case after the wait, keeps none of its cases and gives its claim
    back: the next call takes it at once, and once a connection is free the job's report is the
    agent's."""
    budget = CallBudget(world.db, {"agent": 1000})
    jobs = JobStore(
        world.client.app.state.agent_store,  # type: ignore[attr-defined]
        served=lambda: {},
        decision_for=lambda agent, variants: Decision(
            agent,
            providers=dict(variants),
            budget=budget.for_evaluation(),
            deadline_s=1.0,
            origin_cap=False,
        ),
    )
    made = jobs.create(
        ORG_A, by="user-1", digest=_copy(world), dataset={"name": "examples"}, variants=CALM
    )
    job_id = str(made["id"])
    others = service.hold(EIGHT)
    try:
        with tenancy.acting_for(ORG_A), pytest.raises(EvaluationCut) as cut:
            jobs.advance(ORG_A, job_id)
    finally:
        service.release(others)
    assert isinstance(cut.value.cause, ConnectionsFull)
    assert (cut.value.reason, cut.value.status) == ("connections", 503)
    with jobs.store._db.session(exclusive=False) as db:
        row = db.one("SELECT state, done, claim, report_id FROM store_jobs WHERE id = ?", (job_id,))
    assert (row["state"], int(row["done"]), row["claim"], row["report_id"]) == (
        "running",
        0,
        None,
        None,
    )
    assert service.asked == 0
    assert shown(finished(jobs, job_id)) == AGENTS_OWN


@pytest.fixture
def site(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: Service
) -> Iterator[Store]:
    """A memberships-mode server serving the bundled agent, whose slots admit one piece of work,
    and whose connection check waits a second for its call."""
    one_slot(monkeypatch)
    monkeypatch.setattr(connection_routes, "CHECK_DEADLINE_S", 1.0)
    yield from serving_the_agent(db_target, tmp_path, monkeypatch)


def test_the_connection_check_whose_call_waited_for_a_connection_is_a_503_not_it_did_not_answer(
    site: Store, service: Service
) -> None:
    """The check said "It did not answer in time." of a service it never asked. It is refused,
    to send again, as when its store is busy; once a connection is free, it answers."""
    admin = site.as_(ORG_A, "admin")
    others = service.hold(EIGHT)
    try:
        checked = site.client.post(f"{AT}/check", headers=admin)
    finally:
        service.release(others)
    assert checked.status_code == 503, checked.text
    assert 1 <= int(checked.headers["retry-after"]) <= 3
    assert checked.json()["error"] == ConnectionsFull.__name__
    assert service.asked == 0
    again = site.client.post(f"{AT}/check", headers=admin)
    assert again.status_code == 200, again.text
    assert again.json()["ok"] is True and service.asked == 1
