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
- **No call waits for one, and no time of Mendari's own is its service's** (the lead's F): a
  call that waited for a connection and then had one was left its timeout less the wait, and
  timed out as the agent's. A call now finds a connection or fails at once (`pool=0`), and its
  own time begins when it has one (`http._Attempt`); the decision's deadline bounds the whole.
- **A pool found full anyway is the deployment's**: the call is not made, and fails as
  `unavailable` (`providers.base.not_made`, as a busy store's call does). A live decision so
  failed goes to a person, recorded; a run is marked (`ConnectionsFull`), makes no other call
  and is never kept: a `503` with a `Retry-After`. The route, a job's slice and the connection
  check, on SQLite and Postgres.

The agent's service is real here, a server on this machine, and so are the pools: nothing is
patched but the deadline, and the settings that size the slots."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import cli, settings
from mendari.core import tenancy
from mendari.core.decision import CallBudget, Decision
from mendari.errors import ConnectionsFull, EvaluationCut, ProviderError
from mendari.evals.store_jobs import JobStore
from mendari.providers import http, reach
from mendari.providers.base import measuring
from mendari.server import agent_routes, capacity, connection_routes
from mendari.server.app import create_app
from tests.conftest import CALM_ANSWERS, CALM_VERSION, TRIAGE_DIR, security_lines
from tests.support.timing import time_bound
from tests.test_agent_connections import AT, serving_the_agent
from tests.test_cut_evaluations import AGENTS_OWN, CALM, DATASET, EVALS, finished, shown
from tests.test_hub_routes import ANSWERS as DEMO_ANSWERS
from tests.test_store_jobs import _copy
from tests.test_store_uploads import ORG_A, Store, store_world

# The slots admit one piece of work, whose most calls at once are an evaluation's eight: the
# pools hold eight connections (`capacity.most_calls(1, 9)`).
ONE_SLOT = {"MENDARI_THREADS": "9", "MENDARI_MAX_DECISIONS": "1"}
EIGHT = 8


class Listening(ThreadingHTTPServer):
    """A server whose listening socket queues as many connections as the tests open at once:
    socketserver's default backlog of 5 drops the rest on Linux, which the kernel then retries
    seconds later (CI held 62 of 64 after 10 s)."""

    request_queue_size = 256


class Service:
    """An agent's service on this machine: `/agent` answers each question it is asked, after
    `delay` (at once, unless a test says), as the calm agent does for the triage fixture's and
    confidently for the bundled agent's, and `/slow` is another service, which holds its caller
    until `release`."""

    def __init__(self) -> None:
        self.asked = 0  # calls `/agent` answered
        self.held = 0  # calls `/slow` holds now
        self.delay = 0.0  # what `/agent` takes to answer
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
                    time.sleep(outer.delay)
                    answer = outer.answered(body)
                data = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = Listening(("127.0.0.1", 0), Handler)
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
        deployment's client: each holds one of its pool's connections until `release`. One that
        fails fails the test, by what it failed with."""
        failed: list[str] = []

        def one() -> None:
            try:
                http.post_json(None, f"{self.url}/slow", {}, headers={}, timeout_s=60)
            except ProviderError as error:
                failed.append(str(error))

        threads = [threading.Thread(target=one, daemon=True) for _ in range(calls)]
        for thread in threads:
            thread.start()
        waited = time.monotonic() + 30
        while self.held < calls and not failed and time.monotonic() < waited:
            time.sleep(0.01)
        assert not failed and self.held == calls, (self.held, calls, failed)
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
    """The service, as the deployment's own (`MENDARI_AGENT_URL`), each decision's deadline five
    seconds (well under `/slow`'s 60 s hold, with room for a 12-case run under parallel CI load
    or coverage tracing), and the deployment's client built afresh for the test and closed after
    it."""
    made = Service()
    monkeypatch.setenv("MENDARI_AGENT_URL", f"{made.url}/agent")
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    monkeypatch.setattr(settings, "decision_deadline_s", lambda: 5.0)
    http.close_shared_client()
    try:
        yield made
    finally:
        made.close()
        http.close_shared_client()


def one_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in ONE_SLOT.items():
        monkeypatch.setenv(name, value)


def server(db_target: str, **options: Any) -> TestClient:
    """An open-mode server on the triage fixture, the database's bounds its defaults: these
    tests are about connections, and a busy store under the load of a whole suite is not."""
    return TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR], **options))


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


@pytest.mark.parametrize(("width", "expected"), [(1, 228), (2, 232)])
def test_a_server_sizes_every_pool_a_call_goes_through_to_its_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int, expected: int
) -> None:
    """The deployment's client, each proxy's pool beside it, and the client an organization's
    connection is called through: each holds what the server's slots admit, from the settings
    the server starts with."""

    def held(client: httpx.Client) -> set[int]:
        transports = [client._transport, *client._mounts.values()]
        pools = [getattr(t, "_pool", None) for t in transports]
        return {pool._max_connections for pool in pools if pool is not None}

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")  # a pool of its own
    monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", str(width))
    http.close_shared_client()
    try:
        create_app(db_path=tmp_path / "audit.db", agents_paths=[TRIAGE_DIR])
        assert http.pool_size() == expected
        shared = http._shared_client()
        assert len(shared._mounts) >= 1 and held(shared) == {expected}
        assert held(reach.public_client()) == {expected}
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
    client = server(db_target, providers=CALM, budget_limits={"agent": 1000})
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
    calls find none, and are not made. It is refused, `503` with a `Retry-After`, nothing saved,
    and the security log says why; once a connection is free, the same evaluation is the
    agent's."""
    one_slot(monkeypatch)
    client = server(db_target, providers=CALM, budget_limits={"agent": 1000})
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
    assert "connections to the services it calls, or its lookups of their names," in body["detail"]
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
    """Its calls found no connection: `unavailable`, a call not made, where the router's said
    `timeout`, the agent's own time, once it had waited the decision's deadline (and the
    screen's call, after the deadline the wait had used, `timeout` too). The decision is
    recorded and goes to a person, as one whose budget a busy store could not count."""
    one_slot(monkeypatch)
    client = server(db_target, providers=CALM, budget_limits={"agent": 1000})
    others = service.hold(EIGHT)
    try:
        decided = client.post(
            "/api/agents/mendari-test/triage/decide",
            json={"message": {"subject": "refill", "body": "a refill please"}},
        )
    finally:
        service.release(others)
    assert decided.status_code == 200, decided.text
    assert set(decided.json()["errors"].values()) == {"unavailable"}, decided.json()["errors"]
    assert decided.json()["outcome"] != "AUTO"
    assert service.asked == 0


def test_a_call_that_finds_its_pool_full_fails_at_once_and_no_service_is_charged_the_wait(
    service: Service,
) -> None:
    """The lead's reproduction (F), on the real pool sized to one connection: A holds it 1.5 s;
    B's service answers in 1 s, inside B's 2 s. B waited for A's connection, had it with 0.8 s
    of its 2 s left, and timed out, the agent's: its service had been charged Mendari's queue.
    B fails at once now, as a call the deployment did not make, its service never asked; alone,
    it answers. (B has 30 s here, so that the machine's own time is never taken for a wait.)"""
    http.size_pools(1)
    url = f"{service.url}/agent"
    asked = {"questions": [{"key": "urgency"}]}

    def call(timeout_s: float) -> tuple[str, float]:
        began = time.monotonic()
        try:
            http.post_json(None, url, asked, headers={}, timeout_s=timeout_s)
            return "answered", time.monotonic() - began
        except ProviderError as failed:
            return failed.code, time.monotonic() - began

    service.delay = 1.0
    assert call(30.0)[0] == "answered"  # B alone
    held = service.hold(1)  # A
    try:
        with measuring() as run:
            outcome, took = call(30.0)
    finally:
        service.release(held)
    assert outcome == "unavailable" and took < time_bound(10.0), (outcome, took)
    assert isinstance(run.cut, ConnectionsFull)
    assert service.asked == 1  # B alone; never again


def test_a_call_s_own_time_begins_when_it_has_its_connection(
    service: Service, clock_override: Callable[..., None]
) -> None:
    """Mendari's own work before a call is out (here a request hook that takes a minute of the
    engine's clock, standing in for any) is not its service's time: a service that answers at
    once, inside its 30 s, is answered. It timed out, the agent's, when the call's time began as
    it asked its pool."""
    worked = [0.0]
    clock_override(monotonic=lambda: time.monotonic() + worked[0])

    def a_minute_s_work(request: httpx.Request) -> None:
        worked[0] += 60.0

    client = http._shared_client()
    client.event_hooks["request"] = [a_minute_s_work]
    try:
        answered = http.post_json(
            None, f"{service.url}/agent", {"questions": [{"key": "urgency"}]}, headers={},
            timeout_s=30.0,
        )  # fmt: skip
    finally:
        client.event_hooks["request"] = []
    assert worked == [60.0]
    assert answered["answers"]["urgency"] == CALM_ANSWERS["urgency"]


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
    """The slice's first call finds every connection in use: it decides no case after it, and,
    having decided none before it, keeps none and gives its claim back: the next call takes it
    at once, and once a connection is free the job's report is the agent's."""
    budget = CallBudget(world.db, {"agent": 1000})
    jobs = JobStore(
        world.client.app.state.agent_store,  # type: ignore[attr-defined]
        served=lambda: {},
        decision_for=lambda agent, variants: Decision(
            agent,
            providers=dict(variants),
            budget=budget.for_evaluation(),
            deadline_s=5.0,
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
    # Its first call was counted as sent and never made: nothing of the case was paid for, so
    # the refusal may be sent again as it is (re-check 8, R8-2: `Provider.sending` says which
    # call the cut stopped).
    assert not cut.value.paid_again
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
    and whose connection check waits five seconds for its call."""
    one_slot(monkeypatch)
    monkeypatch.setattr(connection_routes, "CHECK_DEADLINE_S", 5.0)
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
