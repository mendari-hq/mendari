# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 8: a stop.

The site's compose file gives the engine `MENDARI_DRAIN_S` (30 s) and ten seconds more, and the
Kubernetes example a wait before the signal too (`tests/test_deploy.py`). At the stop signal
the server takes no new connection (uvicorn closes its listener at once: a balancer is to stop
sending before it), and the deadline of each decision in flight falls when the drain ends, so
that a decision ends as a recorded one with a provider that failed, not as a cut connection.
uvicorn waits for the work in flight, the drain and a few seconds more at most; what is still
running then is cut, and the security log says how many (`stop.cut`). A call already under way
keeps the timeout it started with, so `mendari serve` refuses a drain shorter than the longest
call an agent served there may make.

Each runs a real server: `mendari serve` in a process of its own, stopped with the signal a
container is stopped with, or uvicorn in a thread of this process where a service must stall
past every bound (a service only this process can hold).
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import cli
from mendari.core.audit import AuditStore
from mendari.providers import deadline
from mendari.providers.agent import AgentProvider
from mendari.server.app import create_app
from mendari.server.readiness import Stop
from mendari.server.serving import longest_call
from tests.conftest import CALM_ANSWERS, CALM_URL, ROOT, TRIAGE_DIR, message, security_lines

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


# -- a drain shorter than a call under way would cut it: refused at the start -----------------


def serving(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """`mendari serve`'s server, stood in for: it says it started and serves nothing. The list
    gets each server it was asked to run."""
    ran: list[Any] = []

    def serves(server: Any, *_: Any, **__: Any) -> None:
        ran.append(server)
        server.started = True

    monkeypatch.setattr("uvicorn.Server.run", serves)
    return ran


@pytest.mark.parametrize(
    ("drain", "provider", "starts"),
    [
        ("14", "screen=agent", False),  # its service: 15 s unless the manifest says more
        ("15", "screen=agent", True),
        ("29.5", "screen=llm", False),  # an LLM: 30 s
        ("30", "screen=llm", True),
        ("2", "screen=rules", True),  # no remote call
        ("0", "screen=llm", True),  # no drain: the work takes as long as it takes, as before
    ],
)
def test_mendari_serve_refuses_a_drain_shorter_than_the_longest_call_it_may_make(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    drain: str,
    provider: str,
    starts: bool,
) -> None:
    """A call already under way at the stop keeps the timeout it started with: with a drain
    shorter than the longest such call an agent served here may make (an `agent` variant's
    service, whether it answers from its fixture now or not: an organization's connection may
    reach a live one; an LLM's), a decision in flight would outlive the drain, and be cut
    unrecorded and unsaid. `mendari serve` refuses to start with one, naming the agent and the
    call."""
    monkeypatch.setenv("MENDARI_DRAIN_S", drain)
    monkeypatch.setenv("MENDARI_AGENTS", "mendari-test/triage")
    ran = serving(monkeypatch)
    db = str(tmp_path / "drain.db")
    said = cli.main(["serve", "--db", db, "--provider", provider])
    err = capsys.readouterr().err
    if starts:
        assert said == 0 and len(ran) == 1, err
        return
    assert said == 1 and ran == []
    longest = "15 s" if provider == "screen=agent" else "30 s"
    assert f"MENDARI_DRAIN_S ({drain} s) is shorter than the longest call" in err, err
    assert f"{longest} (mendari-test/triage, its `screen`" in err, err
    assert f"Set MENDARI_DRAIN_S to {longest.split()[0]} or more" in err and "or 0" in err, err


def test_the_longest_call_counts_every_variant_in_use_and_what_a_store_agent_may_make(
    tmp_path: Path,
) -> None:
    """The longest one remote call an agent served here may make, and whose: an `agent`
    variant's service (15 s unless its manifest says more), an LLM's (30 s), a composite's
    members; with the agent store on, what an agent an organization adds while the server runs
    may make, held to the caps of an agent the deployment does not own."""
    checked = create_app(
        db_path=tmp_path / "checked.db",
        agents_paths=[TRIAGE_DIR],
        providers={"router": "rules", "screen": "checked"},
    )
    assert checked.state.longest_call == (15.0, "mendari-test/triage, its `screen` service")
    paid = create_app(db_path=tmp_path / "paid.db", providers={"router": "llm"})
    assert paid.state.longest_call == (30.0, "mendari-test/triage, its `router` LLM")
    assert longest_call({}, store=False) is None
    assert longest_call({}, store=True) == (
        30.0,
        "an agent added from an organization's store, its LLM",
    )


# -- what is still running when the stop's time is up is cut, and said ------------------------


@contextmanager
def uvicorn_in_a_thread(server: Any) -> Iterator[str]:
    """`server` (`cli._server`'s) serving in a thread of this process; its address. Left, it
    has stopped."""
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 30
    while not server.started:
        assert thread.is_alive() and time.monotonic() < until, "the server did not start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(30)
        assert not thread.is_alive(), "the server did not stop"


def stalled_service(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    """Every `agent` variant's service has the request and does not answer until let go, past
    every bound of its own: a service only this process can hold (its client never times out).
    The events: it was asked; let it go."""
    asked, release = threading.Event(), threading.Event()

    def stalled(request: httpx.Request) -> httpx.Response:
        asked.set()
        release.wait(30)
        return httpx.Response(503)

    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(stalled))
        original(self, *args, **kwargs)

    monkeypatch.setenv("MENDARI_AGENT_URL", CALM_URL)
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    monkeypatch.setattr(AgentProvider, "__init__", init)
    return asked, release


def test_work_still_running_when_the_stop_is_over_is_cut_and_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A decision whose call never ends is still running when the drain and its margin are
    over: uvicorn cuts it, its caller gets no answer, and the security log says so
    (`stop.cut`, with how many requests were cut), where the stop used to end with uvicorn's own
    line only."""
    monkeypatch.setenv("MENDARI_DRAIN_S", "0.3")
    monkeypatch.setattr(cli, "DRAIN_MARGIN_S", 0.3)
    asked, release = stalled_service(monkeypatch)
    app = create_app(
        db_path=tmp_path / "cut.db",
        agents_paths=[TRIAGE_DIR],
        providers={"router": "rules", "screen": "agent"},
    )
    server = cli._server(app, "127.0.0.1", 0)
    answered: list[Any] = []
    try:
        with uvicorn_in_a_thread(server) as address:

            def ask() -> None:
                try:
                    answered.append(
                        httpx.post(f"{address}{DECIDE}", json=message("hi"), timeout=10)
                    )
                except httpx.HTTPError as error:
                    answered.append(error)

            asking = threading.Thread(target=ask)
            asking.start()
            assert asked.wait(10)
            capsys.readouterr()
            server.handle_exit(signal.SIGTERM, None)
            asking.join(15)
    finally:
        release.set()
    (cut,) = answered
    # No answer of Mendari's: uvicorn's own 500, or the connection cut.
    assert isinstance(cut, httpx.HTTPError) or (cut.status_code, cut.text) == (
        500,
        "Internal Server Error",
    ), cut
    said = [line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"]
    assert [(line["event"], line["outcome"], line["count"]) for line in said] == [
        ("stop.cut", "error", 1)
    ]


def a_triage_whose_screen_answers_in(seconds: float, where: Path) -> Path:
    """A copy of the triage fixture, its screen's `agent` variant given `seconds` for a call: a
    folder for MENDARI_AGENTS_PATH."""
    agent = where / "agents" / "triage"
    shutil.copytree(TRIAGE_DIR, agent)
    manifest = agent / "agent.yaml"
    text = manifest.read_text()
    variant = "      agent:\n        type: agent\n        service_id: triage-screen\n"
    assert text.count(variant) == 1
    manifest.write_text(text.replace(variant, f"{variant}        timeout_seconds: {seconds}\n"))
    return agent.parent


class _Stalled(http.server.BaseHTTPRequestHandler):
    """An agent's service that has the request and does not answer until let go."""

    asked: threading.Event
    release: threading.Event

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("content-length", "0")))
        self.asked.set()
        self.release.wait(30)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.mark.skipif(not hasattr(signal, "SIGTERM") or os.name == "nt", reason="a POSIX signal")
def test_a_server_stopped_with_the_signal_takes_no_new_connection_and_answers_the_one_in_flight(
    tmp_path: Path,
) -> None:
    """`mendari serve`, run as a site runs it and stopped as a container is (SIGTERM), with a
    decision in flight whose agent's service has its request and does not answer. From the
    signal it takes no new connection: readiness's neither, so nothing can ask it whether it is
    stopping, and a balancer is to stop sending to it first. The decision in flight is answered
    when its call's own timeout ends, inside the drain: recorded, that call failed. Then the
    server ends with the signal it was given (uvicorn raises it again once it has shut down, so
    its exit says why it ended)."""

    class Stalled(_Stalled):  # this test's own events
        asked = threading.Event()
        release = threading.Event()

    handler = Stalled
    service = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    port, db = free_port(), tmp_path / "signal.db"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "MENDARI_PHI_MODE": "off",
        "MENDARI_DRAIN_S": "3",
        "MENDARI_AGENTS_PATH": str(a_triage_whose_screen_answers_in(2.0, tmp_path)),
        "MENDARI_AGENTS": "mendari-test/triage",
        "MENDARI_AGENT_URL": f"http://127.0.0.1:{service.server_address[1]}/v1/decide",
    }
    env.pop("MENDARI_AGENT_TOKEN", None)
    said = tmp_path / "serve.log"
    base = f"http://127.0.0.1:{port}"
    with said.open("w") as log:
        served = subprocess.Popen(
            [sys.executable, "-m", "mendari.cli", "serve", "--port", str(port), "--db", str(db),
             "--provider", "screen=agent"],
            env=env,
            stdout=log,
            stderr=log,
        )  # fmt: skip
    answered: list[Any] = []
    try:
        until = time.monotonic() + 60
        while True:
            assert served.poll() is None, said.read_text()
            try:
                if httpx.get(f"{base}/api/health/live").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert time.monotonic() < until, "the server did not start"
            time.sleep(0.1)
        asking = threading.Thread(
            target=lambda: answered.append(
                httpx.post(f"{base}{DECIDE}", json=message("a refill please"), timeout=30)
            )
        )
        asking.start()
        assert handler.asked.wait(10)
        stopped = time.monotonic()
        served.send_signal(signal.SIGTERM)
        time.sleep(0.5)
        for path in ("/api/health/ready", "/api/health/live", DECIDE):
            with pytest.raises(httpx.ConnectError):
                httpx.get(f"{base}{path}", timeout=2)
        asking.join(15)
        assert served.wait(15) == -signal.SIGTERM
        assert time.monotonic() - stopped < 3 + 5
    finally:
        handler.release.set()
        service.shutdown()
        service.server_close()
        if served.poll() is None:
            served.kill()
            served.wait(10)
    (decided,) = answered
    assert decided.status_code == 200, decided.text
    body = decided.json()
    assert body["outcome"] != "AUTO" and set(body["errors"].values()) == {"timeout"}
    with AuditStore(str(db)) as store:
        assert [found["id"] for found in store.query(limit=5)] == [body["id"]]  # recorded
    log_text = said.read_text()
    assert "Shutting down" in log_text and "Finished server process" in log_text
