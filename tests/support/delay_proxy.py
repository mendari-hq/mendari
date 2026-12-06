# SPDX-License-Identifier: Apache-2.0
"""A TCP proxy to put between Mendari and Postgres, or a pooler in front of it: it counts the
client's turns and can hold each one back, so that the database can be put "1 ms away".

A **turn** is what the client sends between two answers of the server: one request, however
many packets carry it. A **round trip** is a turn that asks for something and is answered:
every turn but a connection's handshake (its startup packet and each authentication message)
and its goodbye (`Terminate`, which nothing answers). Those are told apart by the first byte of
the turn, which is all of the protocol this reads; a connection under TLS cannot be read, so
connect through the proxy with `sslmode=disable`. A pipeline's request ends with a Sync, then a
Flush (psycopg's `Pipeline.__exit__`), and the Sync's answer can come back before the Flush is
sent, which then asks for nothing more: a bare Flush sent after an answer is no turn.

**The delay** is added once a turn, before its first bytes go upstream, as a network that far
away adds it to a request and its answer together. A turn is due at the time its first bytes
arrived plus the delay. A timer alone is not accurate enough for that: `time.sleep(0.001)`
returned after 1.26 ms, and `time.sleep(0.005)` after 6.26 ms, on the machine this was written
on (macOS, whose timers run late in proportion to the wait); Linux's run late by their slack,
0.05 ms unless set. So the loop waits a part of the time left, looks again, and polls the last
stretch (`SPIN_S`). No loop keeps time on a machine with no processor to spare, so what was
really added is measured for every turn (`ProxyCounts.added`) and belongs beside the nominal
figure in anything that reports one.

One thread runs every connection, so no connection waits for another's lock or timer. Run it
in a process of its own where the delay must be accurate (`proxy(process=True)`): in a thread
it shares the interpreter with whatever else runs there.
"""

from __future__ import annotations

import heapq
import multiprocessing
import selectors
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from multiprocessing.connection import Connection
from typing import Any

# How close to a turn's due time the loop stops waiting and polls instead.
SPIN_S = 0.0001
# The part of the time left that one wait asks for: a timer that returns 30% late still lands
# before the turn is due.
WAIT_PART = 0.6
_CHUNK = 1 << 16
_HANDSHAKE = (0, ord("p"))  # a startup, TLS or cancel packet's length; an authentication message
_TERMINATE = ord("X")
_FLUSH = b"H\x00\x00\x00\x04"  # a Flush message, whole: it asks the server for nothing new


@dataclass
class Added:
    """What the proxy really added to the turns it held back, in seconds."""

    n: int = 0
    min: float = 0.0
    mean: float = 0.0
    p50: float = 0.0
    p95: float = 0.0
    max: float = 0.0


@dataclass
class ProxyCounts:
    connections: int = 0  # connections accepted
    turns: int = 0  # client turns in all
    round_trips: int = 0  # of those, requests that are answered
    handshake: int = 0  # startup packets and authentication messages
    terminates: int = 0
    added: Added = field(default_factory=Added)


class _Link:
    """One client connection and its connection upstream."""

    def __init__(self, client: socket.socket, upstream: socket.socket) -> None:
        self.client, self.upstream = client, upstream
        # The server has answered since the client's last turn (or nothing was sent yet): what
        # the client sends next starts a turn.
        self.answered = True
        self.held: bytearray | None = None  # a turn held back, with what followed it
        self.received = 0.0
        self.closed = False


class DelayProxy:
    """The proxy itself: `serve` runs it until told to stop."""

    def __init__(self, upstream: tuple[str, int], delay_s: float = 0.0) -> None:
        self.upstream, self.delay_s = upstream, delay_s
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self._counts = ProxyCounts()
        self._added: list[float] = []
        self._due: list[tuple[float, int, _Link]] = []
        self._turn = 0
        self._selector = selectors.SelectSelector()  # microsecond timeouts (epoll and poll: ms)

    def serve(self, control: Connection) -> None:
        """Run until `control` says `stop` (or closes), answering `counts` and `reset` there."""
        selector = self._selector
        selector.register(self._listener, selectors.EVENT_READ, None)
        selector.register(control, selectors.EVENT_READ, control)
        links: list[_Link] = []
        try:
            while True:
                timeout = None
                if self._due:
                    left = self._due[0][0] - time.perf_counter()
                    timeout = 0.0 if left <= SPIN_S else left * WAIT_PART
                for key, _ in selector.select(timeout):
                    if key.data is None:
                        links.append(self._accept())
                    elif key.data is control:
                        if not self._command(control):
                            return
                    else:
                        link, from_client = key.data
                        if not link.closed:
                            self._forward(link, from_client)
                now = time.perf_counter()
                while self._due and self._due[0][0] <= now:
                    self._release(heapq.heappop(self._due)[2])
                    now = time.perf_counter()
        finally:
            for link in links:
                self._close(link)
            selector.close()
            self._listener.close()

    def _accept(self) -> _Link:
        client, _ = self._listener.accept()
        upstream = socket.create_connection(self.upstream)
        for sock in (client, upstream):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        link = _Link(client, upstream)
        self._selector.register(client, selectors.EVENT_READ, (link, True))
        self._selector.register(upstream, selectors.EVENT_READ, (link, False))
        self._counts.connections += 1
        return link

    def _forward(self, link: _Link, from_client: bool) -> None:
        source, target = (
            (link.client, link.upstream) if from_client else (link.upstream, link.client)
        )
        try:
            data = source.recv(_CHUNK)
            if not data:
                if from_client and link.held is not None:
                    link.upstream.sendall(link.held)  # what it said before it left
                self._close(link)
            elif not from_client:
                link.answered = True
                target.sendall(data)
            elif link.held is not None:
                link.held += data  # the rest of a turn that is still held back
            elif link.answered and data == _FLUSH:
                target.sendall(data)  # the end of a pipeline's request, already answered
            elif link.answered:
                link.answered = False
                self._begin_turn(link, data)
            else:
                target.sendall(data)  # the rest of a turn already on its way
        except OSError:
            self._close(link)

    def _begin_turn(self, link: _Link, data: bytes) -> None:
        counts = self._counts
        counts.turns += 1
        first = data[0]
        if first == _TERMINATE:
            counts.terminates += 1
        elif first in _HANDSHAKE:
            counts.handshake += 1
        else:
            counts.round_trips += 1
        if self.delay_s <= 0 or first == _TERMINATE:
            link.upstream.sendall(data)
            return
        link.held, link.received = bytearray(data), time.perf_counter()
        self._turn += 1
        heapq.heappush(self._due, (link.received + self.delay_s, self._turn, link))

    def _release(self, link: _Link) -> None:
        if link.closed or link.held is None:
            return
        held, link.held = link.held, None
        link.answered = False
        try:
            link.upstream.sendall(held)
        except OSError:
            self._close(link)
            return
        self._added.append(time.perf_counter() - link.received)

    def _close(self, link: _Link) -> None:
        if link.closed:
            return
        link.closed = True
        for sock in (link.client, link.upstream):
            with suppress(KeyError, ValueError):
                self._selector.unregister(sock)
            with suppress(OSError):
                sock.close()

    def _command(self, control: Connection) -> bool:
        try:
            command = control.recv()
        except (EOFError, OSError):
            return False
        if command == "stop":
            return False
        if command == "counts":
            control.send(asdict(self.counts()))
        elif command == "reset":
            self._counts, self._added = ProxyCounts(), []
            control.send(None)
        return True

    def counts(self) -> ProxyCounts:
        counts, added = self._counts, sorted(self._added)
        if added:
            counts.added = Added(
                n=len(added),
                min=added[0],
                mean=sum(added) / len(added),
                p50=added[len(added) // 2],
                p95=added[min(len(added) - 1, int(len(added) * 0.95))],
                max=added[-1],
            )
        return counts


class Proxy:
    """A running proxy, in a thread or a process of its own: where it listens, and what it
    has counted."""

    def __init__(self, port: int, control: Connection) -> None:
        self.port, self._control = port, control
        self._guard = threading.Lock()

    def counts(self) -> ProxyCounts:
        with self._guard:
            self._control.send("counts")
            got: dict[str, Any] = self._control.recv()
        return ProxyCounts(**{**got, "added": Added(**got["added"])})

    def reset(self) -> None:
        with self._guard:
            self._control.send("reset")
            self._control.recv()


def _serve_in_process(upstream: tuple[str, int], delay_s: float, control: Connection) -> None:
    served = DelayProxy(upstream, delay_s)
    control.send(served.port)
    served.serve(control)


@contextmanager
def proxy(
    upstream: tuple[str, int], delay_s: float = 0.0, *, process: bool = False
) -> Iterator[Proxy]:
    """A proxy in front of `upstream` (host, port) while the block runs, holding each turn back
    `delay_s`. `process=True` runs it in a process of its own, for a delay that must be
    accurate; otherwise in a thread of this one."""
    ours, theirs = multiprocessing.Pipe()
    runner: threading.Thread | multiprocessing.process.BaseProcess
    if process:
        runner = multiprocessing.get_context("spawn").Process(
            target=_serve_in_process, args=(upstream, delay_s, theirs), daemon=True
        )
        runner.start()
        theirs.close()
        port = ours.recv()
    else:
        served = DelayProxy(upstream, delay_s)
        port = served.port
        runner = threading.Thread(target=served.serve, args=(theirs,), daemon=True)
        runner.start()
    try:
        yield Proxy(port, ours)
    finally:
        with suppress(OSError):
            ours.send("stop")
        runner.join(timeout=10)
        ours.close()
        if not process:
            theirs.close()
