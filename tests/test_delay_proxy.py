# SPDX-License-Identifier: Apache-2.0
"""The delay proxy (`tests/support/delay_proxy.py`) on a small server of its own: what it
counts as a turn, which turns are round trips, and that a turn it holds back is never let
through early."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from tests.support.delay_proxy import Proxy, proxy
from tests.support.timing import time_bound

TERMINATE = b"X\x00\x00\x00\x04"


@contextmanager
def answering() -> Iterator[tuple[str, int]]:
    """A server that answers each line it is sent with `ok:` and the line, and says nothing
    to a goodbye."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.2)
    stop = threading.Event()

    def serve(connection: socket.socket) -> None:
        pending = b""
        with connection:
            while data := connection.recv(1 << 16):
                pending += data
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    connection.sendall(b"ok:" + line + b"\n")

    def accept() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            threading.Thread(target=serve, args=(connection,), daemon=True).start()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", listener.getsockname()[1]
    finally:
        stop.set()
        thread.join()
        listener.close()


def ask(client: socket.socket, request: bytes) -> bytes:
    client.sendall(request)
    answer = b""
    while not answer.endswith(b"\n"):
        answer += client.recv(1 << 16)
    return answer


def settled(wire: Proxy, turns: int) -> None:
    """Wait until the proxy has seen `turns` turns: a goodbye is not answered, so nothing
    else says it arrived."""
    deadline = time.monotonic() + 5
    while wire.counts().turns < turns and time.monotonic() < deadline:
        time.sleep(0.01)


def test_a_turn_is_what_the_client_sends_between_two_answers() -> None:
    with answering() as upstream, proxy(upstream) as wire:
        with socket.create_connection(("127.0.0.1", wire.port)) as client:
            assert ask(client, b"\x00startup\n") == b"ok:\x00startup\n"  # a startup packet
            assert ask(client, b"password\n") == b"ok:password\n"  # an authentication message
            assert ask(client, b"Query one\n") == b"ok:Query one\n"
            # One request in two packets is one turn, and so is a script of two statements.
            client.sendall(b"Parse and ")
            time.sleep(0.05)
            assert ask(client, b"bind\n") == b"ok:Parse and bind\n"
            assert ask(client, b"Query two\n") == b"ok:Query two\n"
            client.sendall(TERMINATE)
            settled(wire, 6)
        seen = wire.counts()
    assert (seen.connections, seen.turns) == (1, 6)
    assert (seen.round_trips, seen.handshake, seen.terminates) == (3, 2, 1)
    assert seen.added.n == 0  # no delay: nothing was held back


def test_counts_start_again_when_reset() -> None:
    with (
        answering() as upstream,
        proxy(upstream) as wire,
        socket.create_connection(("127.0.0.1", wire.port)) as client,
    ):
        ask(client, b"Query one\n")
        assert wire.counts().round_trips == 1
        wire.reset()
        assert wire.counts().turns == 0
        ask(client, b"Query two\n")
        ask(client, b"Query three\n")
        assert wire.counts().round_trips == 2


@pytest.mark.parametrize("process", [False, True], ids=["thread", "process"])
def test_a_turn_held_back_is_never_early(process: bool) -> None:
    delay = 0.02
    with answering() as upstream, proxy(upstream, delay, process=process) as wire:
        with socket.create_connection(("127.0.0.1", wire.port)) as client:
            took = []
            for number in range(10):
                started = time.perf_counter()
                assert ask(client, b"Query %d\n" % number) == b"ok:Query %d\n" % number
                took.append(time.perf_counter() - started)
            # A request in two packets is held back once: its second packet waits with it.
            started = time.perf_counter()
            client.sendall(b"Parse and ")
            assert ask(client, b"bind\n") == b"ok:Parse and bind\n"
            took.append(time.perf_counter() - started)
            client.sendall(TERMINATE)  # a goodbye is passed on at once
            settled(wire, 12)
        seen = wire.counts()
    assert min(took) >= delay
    assert (seen.round_trips, seen.terminates) == (11, 1)
    # What the proxy really added, turn by turn: the delay, never less, and little more. How much
    # more is the machine's too (a thread or a process to wake), and one short of CPU wakes most
    # of them late: the proxy's own is the least of the eleven, and the half of them is held only
    # to less than a wait of another kind.
    assert seen.added.n == 11 and seen.added.min >= delay
    assert seen.added.min < delay + time_bound(0.05), seen.added
    assert seen.added.p50 < delay + time_bound(1.0), seen.added
