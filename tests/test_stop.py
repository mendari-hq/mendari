# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 8: a stop.

The site's compose file gives the engine `MENDARI_DRAIN_S` (30 s) and ten seconds more, and the
Kubernetes example a wait before the signal too (`tests/test_deploy.py`). At the stop signal
the server takes no new connection (uvicorn closes its listener at once: a balancer is to stop
sending before it), and the deadline of each decision in flight falls when the drain ends, so
that a decision ends as a recorded one with a provider that failed, not as a cut connection.
uvicorn waits for the work in flight, the drain and a few seconds more at most; what is still
running then is cut, and the security log says how many (`stop.cut`). Every wait on the
database that begins after the stop ends with the drain, a hold's tries included. A call already
under way keeps its timeout (at most its decision's deadline), and a wait on the database under
way its bound, so `mendari serve` refuses a drain the operator set shorter than the longest of
them, and says so of the default drain, which still starts (re-check, R3 and R6).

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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import cli
from mendari.core.audit import AuditStore
from mendari.core.db import Bounds
from mendari.errors import StoreBusy
from mendari.providers import deadline
from mendari.providers.agent import AgentProvider
from mendari.server import governance_routes
from mendari.server.app import create_app
from mendari.server.readiness import Stop
from mendari.server.serving import longest_call, longest_wait, unbounded_waits
from tests.conftest import CALM_ANSWERS, CALM_URL, ROOT, TRIAGE_DIR, message, security_lines
from tests.support.timing import time_bound
from tests.test_store_busy import chain_lock_held_until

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
    assert server.config.timeout_graceful_shutdown == 36  # the drain and six seconds more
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
        ("5", "screen=rules", True),  # no remote call: a lock's wait, 5 s (SQLite's)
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
    assert f"Set MENDARI_DRAIN_S to {longest.split()[0]} or more" in err, err
    assert "or MENDARI_DRAIN_S to 0 to wait as long as the work takes" in err, err
    seconds = int(longest.split()[0])
    assert f"give the container {seconds + 10} s to stop ({seconds + 15} s on the Kubernetes" in err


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
        self.release.wait(60)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.mark.skipif(not hasattr(signal, "SIGTERM") or os.name == "nt", reason="a POSIX signal")
def test_a_server_stopped_with_the_signal_takes_no_new_connection_and_answers_the_one_in_flight(
    tmp_path: Path,
    prepare_child_store: Callable[[str | Path], None],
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
    prepare_child_store(db)
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "MENDARI_PHI_MODE": "off",
        "MENDARI_DRAIN_S": "40",  # far past the call's 2 s: a server that sat it out is told apart
        "MENDARI_DB_LOCK_WAIT_S": "2",  # a lock's wait under way at the stop: inside the drain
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
        asking.join(60)
        assert served.wait(60) == -signal.SIGTERM
        assert time.monotonic() - stopped < time_bound(20)  # with the call's end, not the drain's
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


# -- the drain counts what really bounds the work under way (re-check, R3 and R6) ------------


def test_a_call_counts_no_longer_than_the_decision_s_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every attempt of a call is held to what is left of its decision's deadline
    (`providers/deadline.py` `clamp`): with a deadline of 10 s, no call outlives 10 s, whatever
    its own timeout, so a drain of 12 s covers the triage fixture's 15 s service. It was
    refused, naming those 15 s."""
    monkeypatch.setenv("MENDARI_DECISION_DEADLINE_S", "10")
    monkeypatch.setenv("MENDARI_DRAIN_S", "12")
    monkeypatch.setenv("MENDARI_AGENTS", "mendari-test/triage")
    ran = serving(monkeypatch)
    said = cli.main(["serve", "--db", str(tmp_path / "d.db"), "--provider", "screen=agent"])
    assert said == 0 and len(ran) == 1, capsys.readouterr().err
    app = create_app(db_path=tmp_path / "d.db", providers={"screen": "agent"})
    assert app.state.longest_call == (10.0, "mendari-test/triage, its `screen` service")


def test_an_upgrade_whose_call_is_longer_than_the_default_drain_starts_and_says_what_to_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A deployment that started on 0.2.1 starts on 0.2.2 (re-check, R3): an agent whose call may
    take 60 s, and no drain set (no release before 0.2.2 had one), is served with the default
    drain, and `mendari serve` says what to set for its stop. A drain the operator set shorter
    than that call is refused, as before (`test_mendari_serve_refuses_...`)."""
    monkeypatch.delenv("MENDARI_DRAIN_S", raising=False)
    monkeypatch.setenv("MENDARI_AGENTS_PATH", str(a_triage_whose_screen_answers_in(60, tmp_path)))
    monkeypatch.setenv("MENDARI_AGENTS", "mendari-test/triage")
    ran = serving(monkeypatch)
    said = cli.main(["serve", "--db", str(tmp_path / "u.db"), "--provider", "screen=agent"])
    err = capsys.readouterr().err
    assert said == 0 and len(ran) == 1, err
    assert "the drain (MENDARI_DRAIN_S, unset: 30 s) is shorter than" in err, err
    assert "60 s (mendari-test/triage, its `screen` service)" in err, err
    assert "set MENDARI_DRAIN_S to 60 and give the container 70 s to stop" in err, err
    # The Kubernetes example's wait before the signal (`preStop`, 5 s) is inside its grace period
    # too: the drain, that wait and ten seconds (re-check 2, N6: it said the drain and ten).
    assert "75 s on the Kubernetes example, whose preStop waits 5 s first" in err, err
    assert ran[0].config.timeout_graceful_shutdown == 36  # the default drain, as said


@pytest.mark.parametrize(("drain", "starts"), [("4", False), ("5", True)])
def test_a_drain_set_shorter_than_a_wait_on_the_database_under_way_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    drain: str,
    starts: bool,
) -> None:
    """A wait on the database already under way when the stop comes keeps the bound it began
    with (re-check, R6): on SQLite a lock's, 5 s. With no remote call at all, a drain set
    shorter than that is refused, naming the wait and its setting."""
    monkeypatch.setenv("MENDARI_DRAIN_S", drain)
    monkeypatch.setenv("MENDARI_AGENTS", "mendari-test/triage")
    ran = serving(monkeypatch)
    said = cli.main(["serve", "--db", str(tmp_path / "w.db"), "--provider", "screen=rules"])
    err = capsys.readouterr().err
    if starts:
        assert said == 0 and len(ran) == 1, err
        return
    assert said == 1 and ran == []
    assert f"MENDARI_DRAIN_S ({drain} s) is shorter than the longest wait" in err, err
    assert "5 s (a lock another transaction holds, MENDARI_DB_LOCK_WAIT_S)" in err, err


def test_the_longest_wait_under_way_is_each_database_s_own() -> None:
    """What a wait under way at the stop may still take: on Postgres a free connection's, a
    statement's or a lock's bound, whichever is longest (a statement's lock is the lock's); on
    SQLite a lock's (its busy timeout). A bound that is off is the database's own, and not
    counted."""
    bounds = Bounds(lock_s=5, statement_s=30, connect_s=20)
    assert longest_wait(bounds, "postgres") == (
        30.0,
        "a statement that runs long, MENDARI_DB_STATEMENT_S",
    )
    assert longest_wait(Bounds(connect_s=45), "postgres") == (
        45.0,
        "a free connection to the database, MENDARI_DB_CONNECT_WAIT_S",
    )
    assert longest_wait(bounds, "sqlite") == (
        5.0,
        "a lock another transaction holds, MENDARI_DB_LOCK_WAIT_S",
    )
    assert longest_wait(Bounds(lock_s=0), "sqlite") is None
    assert longest_wait(Bounds(lock_s=0, statement_s=0, connect_s=0), "postgres") is None


def test_a_bound_that_is_off_is_named_at_start_and_said_to_outlast_any_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A wait whose bound is off (0) is the database's own, which may have none: a decision under
    way in it when the server is told to stop can outlast any drain, and nothing counted it.
    `mendari serve` names each such bound at start and says that no drain covers it (re-check
    2's round, C). It starts all the same, a drain set or not: off is the lever for a bound that
    proves wrong in production, which a refusal would turn into a server that does not start,
    and the database may bound the wait itself (a role's `lock_timeout`)."""
    monkeypatch.setenv("MENDARI_DRAIN_S", "20")
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0")
    monkeypatch.setenv("MENDARI_AGENTS", "mendari-test/triage")
    ran = serving(monkeypatch)
    said = cli.main(["serve", "--db", str(tmp_path / "off.db"), "--provider", "screen=rules"])
    err = capsys.readouterr().err
    assert said == 0 and len(ran) == 1, err
    assert "MENDARI_DB_LOCK_WAIT_S is 0 (off)" in err, err
    assert "a lock another transaction holds" in err and "no drain covers it" in err, err


def test_the_bounds_that_are_off_are_each_database_s_own() -> None:
    """What a decision may wait for with no bound of Mendari's: on Postgres a free connection
    (the pool's own wait, without end), a statement and a lock (the database's own settings);
    on SQLite a lock (its longest busy timeout)."""
    off = Bounds(lock_s=0, statement_s=0, connect_s=0)
    assert [setting for setting, _ in unbounded_waits(off, "postgres")] == [
        "MENDARI_DB_CONNECT_WAIT_S",
        "MENDARI_DB_STATEMENT_S",
        "MENDARI_DB_LOCK_WAIT_S",
    ]
    assert [setting for setting, _ in unbounded_waits(off, "sqlite")] == ["MENDARI_DB_LOCK_WAIT_S"]
    assert unbounded_waits(Bounds(), "postgres") == []
    assert unbounded_waits(Bounds(idle_s=0), "postgres") == []  # no decision waits for it


def test_a_wait_on_the_database_that_begins_after_the_stop_ends_with_the_drain(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every wait on the database that begins once the server was told to stop ends when the
    drain does, not only a decision's record's (re-check, R6): another instance holds the
    chain's lock, the lock's bound is 8 s, and a write begun after a stop with a drain of 0.5 s
    is refused as busy then. It waited its 8 s (20 s here)."""
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "20")
    with AuditStore(db_target) as store:
        release = threading.Event()
        with chain_lock_held_until(db_target, release):
            Stop(0.5).begin()
            started = time.monotonic()
            with pytest.raises(StoreBusy):
                store.hold_automation(
                    org="default", agent_id=None, agent_digest=None, reason="x", set_by="t"
                )
            took = time.monotonic() - started
    assert took < time_bound(10.0), took  # the drain's half a second, not the lock's 20 s


def test_a_hold_tried_when_the_server_is_told_to_stop_ends_with_the_drain(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold route tries a hold that meets a busy store again for a minute: at a stop, its
    tries end when the drain does, answered `503` before the server is cut (re-check, R6). They
    went on for the minute, past the stop."""
    # The test's tries, not 60 s: far enough past the drain's end and the bound below that a
    # route that tried for all of them is told from one the drain ended, and inside the minute
    # the lock is held.
    monkeypatch.setattr(governance_routes, "HOLD_TRIES_S", 40.0)
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.3")
    monkeypatch.setenv("MENDARI_DRAIN_S", "0.8")
    app = create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])
    client = TestClient(app)
    release = threading.Event()
    with chain_lock_held_until(db_target, release):
        app.state.stop.begin()
        started = time.monotonic()
        refused = client.post("/api/holds", json={"reason": "a recall in the news"})
        took = time.monotonic() - started
    assert refused.status_code == 503, refused.text
    # The drain (0.8 s) and the rest, not the tries' 40 s: under a second here, 2.02 s once on a
    # runner of the release's suite, one process (2026-12-07), where 1.8 s was the bound.
    assert took < time_bound(15.0), took


def test_the_server_names_its_event_loop(tmp_path: Path) -> None:
    """uvicorn's own choice is uvloop wherever another dependency installs it."""
    server = cli._server(create_app(db_path=tmp_path / "named.db"), "127.0.0.1", 0)
    assert server.config.loop == "asyncio"
