# SPDX-License-Identifier: Apache-2.0
"""The security log of a served Mendari, one write for each turn of the event loop
(`server/security_log.py`): the same lines in the same order, none left unwritten by a stop.
Counted, never timed."""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import cli
from mendari.server import security_log
from mendari.server.app import create_app
from tests.conftest import ROOT, TRIAGE_DIR, message
from tests.test_capacity import DECIDE
from tests.test_limits import service_key, sign_in_on
from tests.test_stop import free_port, uvicorn_in_a_thread


class Written(io.StringIO):
    """A stdout that keeps each write that reached it, and whether it was flushed after."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[str] = []
        self.unflushed = 0

    def write(self, text: str) -> int:
        self.writes.append(text)
        self.unflushed += 1
        return len(text)

    def flush(self) -> None:
        self.unflushed = 0

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in "".join(self.writes).splitlines()]


@pytest.fixture
def out(monkeypatch: pytest.MonkeyPatch) -> Iterator[Written]:
    written = Written()
    # Not `sys.stdout`, which pytest's capture sets again as each test starts.
    stream = property(lambda _: written, lambda _, value: None)
    monkeypatch.setattr(security_log._Stdout, "stream", stream)
    yield written
    security_log.one_write_a_turn(None)


def in_a_loop(work: Callable[[], Any]) -> None:
    """`work`, a coroutine function, on a loop whose turns the log is written by."""

    async def served() -> None:
        security_log.one_write_a_turn(asyncio.get_running_loop())
        await work()

    asyncio.run(served())


def ids(out: Written) -> list[int]:
    return [line["count"] for line in out.lines()]


def test_the_refusals_of_one_turn_are_one_write(out: Written) -> None:
    """Twenty refusals ready in one turn, two lines each as a shed decision has (`decide.shed`
    and its access line): one write, not forty."""

    async def refused(n: int) -> None:
        security_log.event("decide.shed", outcome="refused", reason="slots", count=2 * n)
        security_log.event("request", outcome="error", status=503, count=2 * n + 1)

    async def burst() -> None:
        await asyncio.gather(*(refused(n) for n in range(20)))
        await asyncio.sleep(0)
        assert len(out.writes) == 1 and not out.unflushed

    in_a_loop(burst)
    assert ids(out) == list(range(40))


def test_decisions_the_server_sheds_in_one_turn_are_one_write(
    tmp_path: Path, out: Written, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal itself: a key the process has seen, every slot taken, through the whole app."""
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "1")
    sign_in_on(monkeypatch, "off")
    db = str(tmp_path / "shed.db")
    app = create_app(db_path=db, agents_paths=[TRIAGE_DIR])
    headers = service_key(db)

    async def burst() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

            async def decide() -> httpx.Response:
                return await client.post(DECIDE, json=message("a refill"), headers=headers)

            assert (await decide()).status_code == 200
            app.state.model_work.take("default", kind="work")
            await asyncio.sleep(0)
            out.writes.clear()
            refused = await asyncio.gather(*(decide() for _ in range(10)))
            await asyncio.sleep(0)
        assert {(each.status_code, each.headers["retry-after"] != "") for each in refused} == {
            (503, True)
        }

    in_a_loop(burst)
    events = [line["event"] for line in out.lines()]
    assert events == ["decide.shed", "request"] * 10 and len(out.writes) == 1


def test_a_turn_s_lines_are_written_by_the_next(out: Written) -> None:
    async def two_turns() -> None:
        security_log.event("auth.logout", count=1)
        assert out.writes == []
        await asyncio.sleep(0)
        assert ids(out) == [1]
        security_log.event("auth.logout", count=2)
        await asyncio.sleep(0)
        assert ids(out) == [1, 2] and len(out.writes) == 2

    in_a_loop(two_turns)


def test_a_line_of_another_thread_is_written_at_once_after_those_held(out: Written) -> None:
    """A route's thread waits for nothing, and the lines keep the order they were made in."""

    async def both() -> None:
        security_log.event("auth.logout", count=1)
        thread = threading.Thread(target=lambda: security_log.event("auth.logout", count=2))
        thread.start()
        thread.join()
        assert ids(out) == [1, 2] and not out.unflushed
        security_log.event("auth.logout", count=3)

    in_a_loop(both)
    security_log.one_write_a_turn(None)
    assert ids(out) == [1, 2, 3]


def test_without_a_server_each_line_is_written_at_once(out: Written) -> None:
    """An app a host serves itself (Vercel's runtime, which may stop the process between two
    requests), a command, a test."""

    async def unserved() -> None:
        security_log.event("auth.logout", count=1)
        assert ids(out) == [1] and not out.unflushed

    asyncio.run(unserved())


def test_a_server_that_ended_without_its_stop_holds_no_later_line(out: Written) -> None:
    async def nothing() -> None:
        pass

    in_a_loop(nothing)
    security_log.event("auth.logout", count=1)
    assert ids(out) == [1] and not out.unflushed


@pytest.mark.parametrize("ends", [security_log.one_write_a_turn, None])
def test_what_is_held_is_written_when_the_turns_end_and_when_the_process_does(
    out: Written, ends: Callable[[None], None] | None
) -> None:
    """`logging.shutdown`, which the interpreter runs as it exits, flushes every handler."""
    (handler,) = [h for h in security_log.logger.handlers if isinstance(h, security_log._Stdout)]

    async def last() -> None:
        security_log.event("auth.logout", count=1)
        assert out.writes == []
        ends(None) if ends else handler.flush()
        assert ids(out) == [1] and not out.unflushed

    in_a_loop(last)
    assert ids(out) == [1]  # and not twice


def test_a_stdout_that_fails_stops_no_request_and_no_later_line(
    out: Written, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """As a line written at once does: said on stderr by `logging`, raised to nobody."""
    raised: list[Any] = []
    write = out.write

    def full(text: str) -> int:
        raise OSError("no space left")

    async def failing() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, context: raised.append(context))
        monkeypatch.setattr(out, "write", full)
        security_log.event("auth.logout", count=1)
        await asyncio.sleep(0)
        monkeypatch.setattr(out, "write", write)
        security_log.event("auth.logout", count=2)

    in_a_loop(failing)
    security_log.one_write_a_turn(None)
    assert not raised and ids(out) == [2]
    assert "no space left" in capsys.readouterr().err


def test_the_turns_end_while_stdout_fails_and_raise_to_nobody(
    out: Written, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With a line held, and with none: the end of the stop writes nothing then."""

    def full(*_: str) -> int:
        raise OSError("no space left")

    async def last() -> None:
        security_log.event("auth.logout", count=1)
        monkeypatch.setattr(out, "write", full)
        monkeypatch.setattr(out, "flush", full)
        security_log.one_write_a_turn(None)
        assert "no space left" in capsys.readouterr().err
        security_log.one_write_a_turn(None)
        assert capsys.readouterr().err == ""

    in_a_loop(last)


@pytest.mark.skipif(os.name == "nt", reason="a POSIX signal")
def test_a_server_whose_stdout_is_closed_still_stops_cleanly(
    tmp_path: Path, prepare_child_store: Callable[[str | Path], None]
) -> None:
    """`mendari serve` in a process of its own, its log's reader gone, then SIGTERM: it ends with
    the signal after uvicorn's own last line, as it did when each line was written at once."""
    port, db, said = free_port(), tmp_path / "closed.db", tmp_path / "stderr"
    prepare_child_store(db)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "MENDARI_PHI_MODE": "off"}
    command = [sys.executable, "-m", "mendari.cli", "serve", "--port", str(port), "--db", str(db)]
    with said.open("w") as err:
        served = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=err)
    try:
        until = time.monotonic() + 60
        while True:
            assert served.poll() is None and time.monotonic() < until, said.read_text()
            try:
                httpx.get(f"http://127.0.0.1:{port}/api/health/live")
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        assert served.stdout is not None
        served.stdout.close()
        for _ in range(2):
            assert httpx.get(f"http://127.0.0.1:{port}/api/agents").status_code == 200
        served.send_signal(signal.SIGTERM)
        assert served.wait(60) == -signal.SIGTERM, said.read_text()
    finally:
        served.kill()
        served.wait(30)
    assert "Finished server process" in said.read_text()
    assert "BrokenPipeError" in said.read_text()  # the lines it could not write, said


def test_mendari_serve_writes_by_turns_and_stops_with_every_line_written(
    tmp_path: Path, out: Written, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From the server's start to the end of its stop, with the line its stop writes last."""
    app = create_app(db_path=tmp_path / "served.db")
    server = cli._server(app, "127.0.0.1", 0)
    turns: list[Any] = []
    held = security_log.one_write_a_turn

    def noted(loop: Any) -> None:
        if loop is None:
            security_log.event("stop.cut", outcome="error", count=1)
        turns.append(loop)
        held(loop)

    monkeypatch.setattr(security_log, "one_write_a_turn", noted)
    with uvicorn_in_a_thread(server) as address:
        for _ in range(3):
            assert httpx.get(f"{address}/api/agents").status_code == 200
    assert [loop is None for loop in turns] == [False, True]
    said = [line["event"] for line in out.lines()]
    assert said.count("request") == 3 and said[-1] == "stop.cut"
    assert not out.unflushed
