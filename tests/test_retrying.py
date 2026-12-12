# SPDX-License-Identifier: Apache-2.0
"""The repository's own callers ask again a request a Mendari server refused for now (ADR-0029).

A `503` with a `Retry-After` says that nothing of the request was kept, a decision's included,
and when to ask again (1 to 3 s). `Retrying` (`src/mendari/retrying.py`), the transport of
every HTTP client the repository builds against a server of its own (the registry's client and
the sandbox's commands), asks again after those seconds, three tries in all. Nothing else is
asked again: not a `503` without a `Retry-After`, not another status, not a request whose
answer never came (it may have been done), not a body read once as it was sent. A request that
carries an idempotency key is asked again after a lost answer too, until its deadline
(ADR-0037, section 7; `tests/test_client_contract.py`): the registry's client gives each of its
writes one.
"""

from __future__ import annotations

import ast
import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from mendari import retrying
from mendari.hub.client import RegistryClient
from mendari.retrying import LONGEST_WAIT_S, TRIES, Retrying, retry_after_s
from tests.conftest import ROOT
from tests.support.timing import time_bound

PACKAGE = ROOT / "src" / "mendari"


@pytest.fixture
def waited(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pauses `Retrying` takes, in place of taking them."""
    pauses: list[float] = []
    monkeypatch.setattr(retrying, "_pause", pauses.append)
    return pauses


def answering(
    *answers: httpx.Response,
) -> tuple[Callable[[httpx.Request], httpx.Response], list[bytes]]:
    """A server that gives `answers` in turn, the last one again after them; and the bodies it
    was sent, one a request."""
    sent: list[bytes] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.read())
        return answers[min(len(sent), len(answers)) - 1]

    return answer, sent


def busy(seconds: str = "2") -> httpx.Response:
    return httpx.Response(503, headers={"retry-after": seconds}, json={"error": "StoreBusy"})


def client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=Retrying(httpx.MockTransport(handler)))


def test_a_503_that_says_when_is_asked_again_after_its_seconds_with_its_body(
    waited: list[float],
) -> None:
    handler, sent = answering(busy("2"), busy("1"), httpx.Response(200, json={"ok": True}))
    with client(handler) as http:
        answer = http.post("https://engine.test/api/agents/a/b/decide", json={"message": "hi"})
    assert answer.status_code == 200 and answer.json() == {"ok": True}
    assert waited == [2.0, 1.0]
    assert [json.loads(body) for body in sent] == [{"message": "hi"}] * 3  # the same, each time


def test_it_asks_three_times_in_all_and_then_the_answer_is_the_callers(
    waited: list[float],
) -> None:
    handler, sent = answering(busy("3"))
    with client(handler) as http:
        answer = http.get("https://engine.test/api/review")
    assert answer.status_code == 503 and answer.headers["retry-after"] == "3"
    assert len(sent) == TRIES == 3 and waited == [3.0, 3.0]


@pytest.mark.parametrize(
    "refused",
    [
        httpx.Response(503),  # not about load: a provider not set up, a store that writes nothing
        httpx.Response(503, headers={"retry-after": str(int(LONGEST_WAIT_S) + 1)}),
        httpx.Response(503, headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}),
        httpx.Response(503, headers={"retry-after": "1.5"}),
        httpx.Response(429, headers={"retry-after": "2"}),  # a limit: its time is the caller's
        httpx.Response(500),
        httpx.Response(502),
    ],
)
def test_nothing_else_is_asked_again(waited: list[float], refused: httpx.Response) -> None:
    handler, sent = answering(refused)
    with client(handler) as http:
        assert http.get("https://engine.test/api/review").status_code == refused.status_code
    assert len(sent) == 1 and waited == []


def test_a_request_whose_answer_never_came_is_not_asked_again(waited: list[float]) -> None:
    """It may have been done: without a key that makes asking twice safe, a decision asked
    again could be a second one."""
    sent: list[httpx.Request] = []

    def cut(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        raise httpx.ReadTimeout("no answer", request=request)

    with client(cut) as http, pytest.raises(httpx.ReadTimeout):
        http.post("https://engine.test/api/agents/a/b/decide", json={"message": "hi"})
    assert len(sent) == 1 and waited == []


def test_a_body_read_once_as_it_is_sent_is_not_sent_again(waited: list[float]) -> None:
    handler, sent = answering(busy())

    def parts() -> Iterator[bytes]:
        yield b"a body "
        yield b"read once"

    with client(handler) as http:
        assert http.post("https://engine.test/upload", content=parts()).status_code == 503
    assert sent == [b"a body read once"] and waited == []


def test_the_seconds_are_a_503s_whole_seconds_and_no_more_than_its_longest() -> None:
    assert retry_after_s(busy("1")) == 1.0
    assert retry_after_s(busy("30")) == LONGEST_WAIT_S
    assert retry_after_s(busy(" 2 ")) == 2.0
    assert retry_after_s(busy("-1")) is None
    assert retry_after_s(httpx.Response(200, headers={"retry-after": "2"})) is None


# -- the repository's own callers ----------------------------------------------------------------


def test_the_registry_client_asks_a_busy_registry_again(waited: list[float]) -> None:
    """The client the command line (`mendari pull`, `push`, `search`, ...) and the engine (the
    console's Hub view, an agent added from a registry) reach a registry with."""
    handler, sent = answering(busy("1"), httpx.Response(200, json={"status": "ok"}))
    with RegistryClient("https://registry.test", transport=httpx.MockTransport(handler)) as hub:
        assert hub.health() == {"status": "ok"}
    assert len(sent) == 2 and waited == [1.0]


# Where the repository builds an HTTP client against a server of its own: each is built on
# `Retrying`. A client listed here builds one that is not, and why.
CALLERS = ("hub/client.py", "sandbox/*.py")
NOT_MENDARIS = {
    ("sandbox/cds_client.py", "serve_jwks"): "the CDS client's own key server, not a client",
}


def _clients() -> Iterator[tuple[str, int, ast.Call]]:
    """Every `httpx.Client(...)` the callers build: (file under src/mendari, line, call)."""
    for pattern in CALLERS:
        for path in sorted(PACKAGE.glob(pattern)):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "Client"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "httpx"
                ):
                    yield path.relative_to(PACKAGE).as_posix(), node.lineno, node


def test_every_client_the_repository_builds_against_its_own_servers_asks_again() -> None:
    found = list(_clients())
    assert found, "no client found: the scan is broken"
    unretried = []
    for where, line, call in found:
        transport = next((k.value for k in call.keywords if k.arg == "transport"), None)
        retried = (
            isinstance(transport, ast.Call)
            and isinstance(transport.func, ast.Name)
            and transport.func.id == "Retrying"
        )
        if not retried:
            unretried.append(f"{where}:{line}")
    assert unretried == []


def test_the_rule_is_read_where_it_is_documented() -> None:
    """The callers' guide says when to ask again, and when not, as these callers do."""
    guide = (ROOT / "docs" / "guides" / "api.md").read_text()
    assert "Retry-After" in guide and "503" in guide and "idempotency" in guide.lower()
    text = Path(retrying.__file__).read_text()
    assert "ADR-0037" in text and "A request with a key" in text


def test_the_registry_client_gives_each_write_a_key_and_asks_a_lost_answer_again(
    waited: list[float],
) -> None:
    """Each write to a registry's API but a ticket's carries an idempotency key, kept across its
    tries: one whose answer was lost is asked again, and the registry, which keys its writes on
    what they carry, does it once. A read carries none, and a ticket, whose one-time secret only
    its first answer carries, none either: it is not asked again."""
    sent: list[tuple[str, str | None]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.headers.get("idempotency-key")))
        if request.method == "POST" and len(sent) == 2:
            raise httpx.ReadTimeout("the answer was lost", request=request)
        return httpx.Response(200, json={"key_id": "k-1", "ticket": "t-1", "status": "ok"})

    with RegistryClient("https://registry.test", transport=httpx.MockTransport(answer)) as hub:
        assert hub.health()["status"] == "ok"
        assert hub.add_key("site-a", b"a public key") == "k-1"
        assert hub.request_ticket({"synthetic": True})["ticket"] == "t-1"
    assert sent[0] == ("GET", None)
    writes = [key for method, key in sent if method == "POST"]
    assert len(writes) == 3 and writes[0] is not None and writes[0] == writes[1]
    assert writes[2] is None  # the ticket's
    assert len(waited) == 1  # one backoff, then the resend


@contextmanager
def answering_slowly(steps: list[tuple[float, bytes]]) -> Iterator[str]:
    """A server on this machine whose one connection is answered by `steps`, each sent after
    its pause, then nothing more until the test ends; its address."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(10)
    done = threading.Event()

    def serve() -> None:
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        with connection:
            try:
                connection.settimeout(10)
                connection.recv(65536)  # the request
                for pause, data in steps:
                    if done.wait(pause):
                        return
                    connection.sendall(data)
                done.wait(30)
            except OSError:
                return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        done.set()
        listener.close()
        thread.join(timeout=10)


def test_headers_trickled_a_byte_at_a_time_end_at_the_whole_answer_s_bound() -> None:
    """The bound holds from when a request is sent, its status line and headers included: a
    server that sends them a byte every 0.2 s, inside each read's timeout (10 s), is cut at the
    request's bound of 1 s, not read whole after 10 s."""
    head = b"HTTP/1.1 200 OK\r\nx-pad: " + b"x" * 20 + b"\r\ncontent-length: 2\r\n\r\n{}"
    with answering_slowly([(0.2, bytes([byte])) for byte in head]) as url:
        started = time.monotonic()
        with pytest.raises(httpx.ReadTimeout):
            retrying.get_within(url, timeout=10, extensions={retrying.READ_WITHIN: 1.0})
        took = time.monotonic() - started
    assert 1.0 <= took < time_bound(5.0), took


def test_a_read_still_waiting_ends_at_the_bound_not_at_its_own_timeout() -> None:
    """A read under way when the bound passes ends then: a server that sends its headers and a
    byte of its body, then nothing, is cut at the request's bound of 1 s, not at the read's own
    timeout (10 s)."""
    head = b"HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\n{"
    with answering_slowly([(0.0, head)]) as url:
        started = time.monotonic()
        with pytest.raises(httpx.ReadTimeout):
            retrying.get_within(url, timeout=10, extensions={retrying.READ_WITHIN: 1.0})
        took = time.monotonic() - started
    assert 1.0 <= took < time_bound(5.0), took


def test_each_try_begins_its_bound_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Retrying` begins the bound again at each try: a busy server's `Retry-After` is waited
    out, and the next try has its whole bound, from when it is sent. On a clock moved by hand
    (each pause moves it), the first try's bound ends at 10 s, the second's 2 s later."""
    now = [0.0]
    until: list[float] = []

    def pause(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(retrying, "_pause", pause)

    def answer(request: httpx.Request) -> httpx.Response:
        reading = retrying._READING.get()
        assert reading is not None
        until.append(reading.until)
        return busy("2") if len(until) == 1 else httpx.Response(200, json={})

    transport = Retrying(httpx.MockTransport(answer))
    with retrying.read_within(httpx.Client(transport=transport), 10, lambda: now[0]) as held:
        assert held.get("https://mendari.example.org/").status_code == 200
    assert until == [10.0, 12.0]
