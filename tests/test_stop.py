# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 8: a stop.

The site's compose file gives the engine `MENDARI_DRAIN_S` (30 s) and ten seconds more
(`tests/test_deploy.py`). At the stop signal the server reports not ready, and the deadline of
each decision in flight falls when the drain ends, so that a decision ends as a recorded one
with a provider that failed, not as a cut connection. uvicorn takes no new connection from the
signal on and waits for the work in flight, the drain and a few seconds more at most.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import cli
from mendari.providers import deadline
from mendari.providers.agent import AgentProvider
from mendari.server.app import create_app
from mendari.server.readiness import Readiness, Stop
from tests.conftest import CALM_ANSWERS, CALM_URL, ROOT, TRIAGE_DIR, message

DECIDE = "/api/agents/mendari-test/triage/decide"


@pytest.fixture(autouse=True)
def serving_again(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A stop is the process's: each test's is undone after it."""
    monkeypatch.setattr(deadline, "_STOP", None)
    yield


def test_a_stop_brings_every_deadline_in_flight_to_the_end_of_the_drain() -> None:
    with deadline.decision_deadline(120.0):
        left = deadline.remaining()
        assert left is not None and left > 119
        Stop(0.5).begin()
        left = deadline.remaining()
        assert left is not None and left <= 0.5
    with deadline.decision_deadline(120.0):  # and every one opened after it
        left = deadline.remaining()
        assert left is not None and left <= 0.5


def test_a_stop_with_no_drain_waits_as_long_as_the_work_takes() -> None:
    stop = Stop(0.0)
    stop.begin()
    assert stop.stopping and not deadline.stopping()
    with deadline.decision_deadline(120.0):
        left = deadline.remaining()
        assert left is not None and left > 119


def test_readiness_says_stopping_at_once_and_reads_nothing() -> None:
    reads: list[float] = []
    stop = Stop(30.0)
    check = Readiness(lambda timeout: reads.append(timeout), "ok", stopping=lambda: stop.stopping)
    assert check.answer().status_code == 200 and len(reads) == 1
    stop.begin()
    answer = check.answer()
    assert answer.status_code == 503
    assert answer.body["status"] == "unready"
    assert answer.body["checks"] == {"database": "ok", "agents": "ok", "server": "stopping"}
    assert len(reads) == 1


def test_a_server_told_to_stop_is_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = TestClient(create_app(db_path=tmp_path / "stop.db"))
    assert client.get("/api/health/ready").status_code == 200
    client.app.state.stop.begin()  # type: ignore[attr-defined]
    ready = client.get("/api/health/ready")
    assert ready.status_code == 503 and ready.json()["checks"]["server"] == "stopping"
    assert client.get("/api/health/live").status_code == 200  # alive while it drains


def test_a_decision_in_flight_at_the_stop_ends_recorded_with_a_provider_that_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The triage fixture asks its service twice, its router then its screen. The stop comes
    while the router's call waits (its service stalled); the drain ends before that call
    answers, so its screen's call is never made: the decision is recorded, its screen failed
    with `timeout`, for a person, where its connection would otherwise have been cut."""
    monkeypatch.setenv("MENDARI_DRAIN_S", "0.2")
    monkeypatch.setenv("MENDARI_AGENT_URL", CALM_URL)
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    asked, release = [], threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        release.wait(30)
        questions = [question["key"] for question in json.loads(request.content)["questions"]]
        answers = {key: CALM_ANSWERS[key] for key in questions}
        body = {"model": "calm", "service_version": "2.0.0", "answers": answers}
        return httpx.Response(200, json=body)

    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(handler))
        original(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", init)
    app = create_app(
        db_path=tmp_path / "drain.db",
        agents_paths=[TRIAGE_DIR],
        providers={"router": "agent", "screen": "agent"},
    )
    client = TestClient(app)
    answered: list[Any] = []
    thread = threading.Thread(
        target=lambda: answered.append(client.post(DECIDE, json=message("a refill please")))
    )
    thread.start()
    deadline_at = time.monotonic() + 10
    while not asked:
        assert time.monotonic() < deadline_at
        time.sleep(0.01)
    app.state.stop.begin()
    time.sleep(0.4)  # the drain ends while the router's call waits
    release.set()
    thread.join(10)
    (decided,) = answered
    assert decided.status_code == 200, decided.text
    body = decided.json()
    assert len(asked) == 1  # the screen's call was never made
    assert body["outcome"] != "AUTO"
    assert set(body["errors"].values()) == {"timeout"}
    assert client.get(f"/api/audit/{body['id']}").status_code == 200  # recorded


def test_mendari_serve_begins_the_stop_at_the_signal_and_waits_the_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_DRAIN_S", "30")
    app = create_app(db_path=tmp_path / "serve.db")
    server = cli._server(app, "127.0.0.1", 0)
    assert server.config.timeout_graceful_shutdown == 35  # the drain and a few seconds more
    assert not app.state.stop.stopping
    server.handle_exit(signal.SIGTERM, None)
    assert app.state.stop.stopping and server.should_exit
    monkeypatch.setenv("MENDARI_DRAIN_S", "0")
    unbounded = cli._server(create_app(db_path=tmp_path / "forever.db"), "127.0.0.1", 0)
    assert unbounded.config.timeout_graceful_shutdown is None


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.mark.skipif(not hasattr(signal, "SIGTERM") or os.name == "nt", reason="a POSIX signal")
def test_a_server_stopped_with_the_signal_exits_well(tmp_path: Path) -> None:
    """`mendari serve`, run as a site runs it, stopped as a container is (SIGTERM): it shuts
    down in its drain, then ends with the signal it was given (uvicorn raises it again once it
    has shut down, so its exit says why it ended)."""
    port = free_port()
    env = {**os.environ, "MENDARI_DRAIN_S": "2", "PYTHONPATH": str(ROOT / "src")}
    said = tmp_path / "serve.log"
    with said.open("w") as log:
        served = subprocess.Popen(
            [sys.executable, "-m", "mendari.cli", "serve", "--port", str(port), "--db",
             str(tmp_path / "signal.db")],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=log,
        )  # fmt: skip
    try:
        until = time.monotonic() + 60
        while True:
            assert served.poll() is None, "the server stopped before it served"
            try:
                if httpx.get(f"http://127.0.0.1:{port}/api/health/live").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert time.monotonic() < until, "the server did not start"
            time.sleep(0.1)
        started = time.monotonic()
        served.send_signal(signal.SIGTERM)
        assert served.wait(15) == -signal.SIGTERM
        assert time.monotonic() - started < 2 + 5
        log_text = said.read_text()
        assert "Shutting down" in log_text and "Finished server process" in log_text
    finally:
        if served.poll() is None:
            served.kill()
            served.wait(10)
