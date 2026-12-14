# SPDX-License-Identifier: Apache-2.0
"""How Mendari's own callers answer a server that cannot do the work now (ADR-0029), and ask
again a request that carries an idempotency key (ADR-0037, section 7).

A Mendari server that cannot take a request now answers `503` with a `Retry-After`: its
database was too busy (`StoreBusy`), it runs as much work that calls a model as it may
(`Overloaded`), a decision it made could not be recorded (`DecisionUnrecorded`), or it was told
to stop while it evaluated an agent (`EvaluationCut`). Nothing of the request was kept that
asking again would do twice (what it spends is counted again; a job takes up its next step), a
decision's included, so asking again is safe, and the server's own
`Retry-After` (1 to 3 s, drawn at random so that callers refused together do not come back
together) says when. The server holds that to be true: it records what each request's work
commits, and a request that kept something is never answered so (`core/db.py` `kept`,
`server/errors.py` `answered`). `Retrying`, the transport each of Mendari's own HTTP clients is
built on (the registry's client, `hub/client.py`, the sandbox's commands against an engine, and
`mendari.client`), asks again after those seconds.

**A request without a key** is asked again `TRIES` times in all at most, and only after a `503`
with a `Retry-After`. Not asked again:

- **a `503` with no `Retry-After`**: it is not about load (a provider that is not set up, an
  instance whose store writes nothing), and asking again soon would change nothing; or the
  request changed something before the database became busy (`PartlyDone`), and sent again it
  could do twice what was kept;
- **a `Retry-After` longer than `LONGEST_WAIT_S`**, or one that is a date: waiting it out is
  the caller's choice, not a client's;
- **a request whose answer never came** (a connection cut, a client's timeout): it may have
  been done, and asked again without a key it could make a second decision;
- **a body that cannot be sent twice** (a stream read as it is sent).

**A request with a key** (`Idempotency-Key`, `HEADER`) is one the server does once whatever
the number of times it is sent: a resend is answered from the first (a replay, `Idempotent-
Replayed: true`), or `409` with a `Retry-After` while another request holds the key (ADR-0037,
section 2). So it is asked again, until its deadline (`deadline_s`, `DEADLINE_S` by default:
overridden by `KEYED_DEADLINE_S` for evaluations and job steps), and not `TRIES` times:

- after **a connection error or a timeout** (its answer never came), with jittered exponential
  backoff (`BACKOFF_FIRST_S` doubling to `LONGEST_WAIT_S`, each drawn from its upper half);
- after **a `503`, a `429` or a `409` with a `Retry-After`** of whole seconds, after those
  seconds (at most `LONGEST_WAIT_S` at a time: a longer one is asked again sooner, which a key
  makes harmless);
- never after any other answer: a `409` without a `Retry-After` (another request under the key,
  or a conflict of the route's own), a `422` (the key used for another request), a `410`.

The key is the caller's, kept across every try (the request is sent again as it is). `keys`
gives a fresh one (`new_key`) to each mutating request a client sends without one, where the
route takes one (`mendari.client` sends its own; the registry's client gives each of its writes
one).

With `READ_KEYED_BYTES`, the transport consumes a complete bounded JSON reply
or a 204 within the retry budget, including the end of the stream. A zero
retry budget permits one attempt with its ordinary timeout. A fresh action
judgment uses a new key and shares the initial deadline through `KEYED_UNTIL`.

**An answer is read within a time in all** (`read_within`, ADR-0029): httpx's timeout bounds
each step of a request, a read of its answer among them, never the whole, so a host that sends
a byte a little inside it (of its status line and headers, or of its body) holds the caller for
as long as it likes. Each of Mendari's own clients is built through `read_within`, which holds
each try of a request, from when it is sent to the last byte of its answer, to its bound (a
request's own, `READ_WITHIN`): every step its connection takes (connecting, the TLS handshake,
each write and each read, the headers' included) waits no longer than what is left of it, and
past it the read ends (`httpx.ReadTimeout`; a connect or a write, its own timeout), a read still
waiting included. `Retrying` begins the bound again at each try. `get_within` and `post_within`
are `httpx.get` and `httpx.post` on such a client. `tests/test_bounded_waits.py` holds every
client the package builds to it.
"""

from __future__ import annotations

import json
import random
import ssl
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from typing import Any, cast

import httpcore
import httpx

# Tries in all for a request without a key, the first included.
TRIES = 3
# The longest `Retry-After` waited out at a time, in seconds: Mendari's `503`s say 1 to 3 s, and
# a `409` for a key in progress at most 30.
LONGEST_WAIT_S = 30.0
# The ordinary keyed deadline covers a decision's lease (at most 287 s).
# Longer operations such as job advances choose their own budget below.
DEADLINE_S = 300.0
# The first pause after a keyed request's answer never came; each next one doubles.
BACKOFF_FIRST_S = 0.5
HEADER = "Idempotency-Key"
MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# What a keyed request is asked again after, with a `Retry-After` (ADR-0037, section 7).
_KEYED_STATUSES = frozenset({409, 429, 503})
# A request's own bound on reading its answer, in seconds (`read_within`), where the client's
# would end a longer one too soon (a registry's archive, a Bulk file).
READ_WITHIN = "mendari.read_within_s"
# Opt in to receiving a complete, bounded JSON object (or HTTP 204) inside
# a keyed try. Streaming callers without this limit keep the normal contract.
READ_KEYED_BYTES = "mendari.read_keyed_bytes"
# An SDK operation declares whether success is an empty 204 or a JSON object.
KEYED_EMPTY = "mendari.keyed_empty"
# A synchronous evaluation or job step can need time for a lease to lapse and recovery.
KEYED_DEADLINE_S = "mendari.keyed_deadline_s"
# A later action judgment can need a new key within the original time limit.
KEYED_UNTIL = "mendari.keyed_until"
# An advance refusal can itself be a settled result. Its wait is for a new step.
JOB_STEP = "mendari.job_step"
# A registered CDS client signs a new, single-use assertion for every wire
# attempt, including one after a connection cut or a partial response body.
CDS_ASSERTION = "mendari.cds_assertion"
# Bound a decision reply (including any held text), for the client and sandbox.
MAX_ANSWER_BYTES = 16 * 2**20


class AnswerTooLarge(Exception):
    """Stop reading a successful answer as soon as it exceeds the client's byte limit."""


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _now() -> float:
    return time.monotonic()


def new_key() -> str:
    """A fresh idempotency key: a random UUID, one for each logical call."""
    return str(uuid.uuid4())


def _seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after", "").strip()
    if not raw.isascii() or not raw.isdigit():
        return None
    return float(raw)


def retry_after_s(response: httpx.Response) -> float | None:
    """The seconds a `503` asks to be waited before the request is sent again (its
    `Retry-After`, a whole number of seconds), or None: not a `503`, no `Retry-After`, a date,
    or longer than `LONGEST_WAIT_S`."""
    if response.status_code != 503:
        return None
    seconds = _seconds(response)
    return seconds if seconds is not None and seconds <= LONGEST_WAIT_S else None


def keyed_wait_s(response: httpx.Response) -> float | None:
    """The seconds to wait before a keyed request is sent again after `response`: a `503`, a
    `429` or a `409` with a `Retry-After` of whole seconds, at most `LONGEST_WAIT_S`. None for
    any other answer: it is the caller's as it came."""
    if response.status_code not in _KEYED_STATUSES:
        return None
    seconds = _seconds(response)
    return None if seconds is None else min(seconds, LONGEST_WAIT_S)


def backoff_s(attempt: int) -> float:
    """The pause before try `attempt + 2` of a keyed request whose answer never came: jittered
    exponential backoff, from `BACKOFF_FIRST_S` doubling to `LONGEST_WAIT_S`, drawn from the
    upper half of each so that callers cut together do not come back together."""
    ceiling = min(LONGEST_WAIT_S, BACKOFF_FIRST_S * 2 ** min(attempt, 16))
    return random.uniform(ceiling / 2, ceiling)


class Retrying(httpx.BaseTransport):
    """`transport` (by default httpx's own), asking a request again as the module says: a
    request without a key after a `503` with a `Retry-After`, `tries` times in all at most; a
    request with a key (`HEADER`) until `deadline_s` has passed. `keys`, given a mutating
    request sent without a key, says whether to give it one (`new_key`). Every other answer, and
    the last, is the caller's as it came."""

    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        *,
        tries: int = TRIES,
        deadline_s: float = DEADLINE_S,
        keys: Callable[[httpx.Request], bool] | None = None,
    ):
        self._transport = transport if transport is not None else httpx.HTTPTransport()
        self._tries = tries
        self._deadline_s = deadline_s
        self._keys = keys

    def keyed_deadline(self) -> float | None:
        """Share this transport's retry clock across a series of related requests."""
        return _now() + self._deadline_s if self._deadline_s > 0 else None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # A body held whole can be sent again; one read from a stream as it goes cannot (asked
        # before the first send, which a stream's reader may turn into one held whole).
        sendable = isinstance(request.stream, httpx.ByteStream)
        if (
            self._keys is not None
            and sendable
            and request.method in MUTATING
            and HEADER not in request.headers
            and self._keys(request)
        ):
            request.headers[HEADER] = new_key()
        if sendable and HEADER in request.headers:
            return self._keyed(request)
        tried = 1
        while True:
            _begin(request)
            response = self._transport.handle_request(request)
            wait = retry_after_s(response)
            if wait is None or tried >= self._tries or not sendable:
                return response
            response.close()  # its connection back to the pool, its body unread
            _pause(wait)
            tried += 1

    def _keyed(self, request: httpx.Request) -> httpx.Response:
        """A request with a key, asked again until its deadline."""
        seconds = request.extensions.get(KEYED_DEADLINE_S, self._deadline_s)
        until = _now() + seconds
        if KEYED_UNTIL in request.extensions:
            until = min(until, request.extensions[KEYED_UNTIL])
        once = seconds <= 0
        attempt = 0
        limit = request.extensions.get(READ_KEYED_BYTES)
        while True:
            if not once and limit is not None and _now() >= until:
                raise httpx.ReadTimeout("the retry deadline has passed", request=request)
            try:
                _begin(request)
                if limit is not None:
                    held = request.extensions.get(_HELD)
                    reading = (
                        held
                        if isinstance(held, _Reading)
                        else _Reading(
                            request, self._deadline_s if self._deadline_s > 0 else DEADLINE_S, _now
                        )
                    )
                    # A zero retry budget still allows one ordinary, bounded read.
                    if not once:
                        remaining = until - _now()
                        if remaining <= 0:
                            raise reading.late()
                        reading.until = min(reading.until, reading.monotonic() + remaining)
                response = self._transport.handle_request(request)
                settled = (
                    request.extensions.get(JOB_STEP)
                    and response.headers.get("Mendari-Job-Step") == "settled"
                )
                if limit is not None and (response.is_success or settled):
                    return _received(
                        response, reading, int(limit), request.extensions.get(KEYED_EMPTY)
                    )
            except httpx.TransportError:  # its answer never came: the key makes asking safe
                wait = backoff_s(attempt)
                attempt += 1
                if once or _now() + wait > until:
                    raise
                _pause(wait)
                continue
            # httpx can hand us a fully buffered refusal. It need never
            # enter the response stream, and it still owes the same deadline.
            if limit is not None and reading.monotonic() > reading.until:
                response.close()
                raise reading.late()
            if once or settled:
                return response
            wait_s = keyed_wait_s(response)
            if wait_s is None or _now() + wait_s > until:
                return response
            response.close()
            _pause(wait_s)

    def close(self) -> None:
        self._transport.close()


def _received(
    response: httpx.Response, reading: _Reading, limit: int, empty: bool | None
) -> httpx.Response:
    """Consume a bounded success or final step refusal while a cut is retryable.

    Keep the original status and media type. httpx has already decoded these bytes,
    so never ask the outer client to decompress the answer a second time.
    """
    data = bytearray()
    try:
        for block in response.iter_bytes():
            if len(data) + len(block) > limit:
                raise AnswerTooLarge(f"an answer is {limit} bytes at most")
            if reading.monotonic() > reading.until:
                raise reading.late()
            data.extend(block)
        # There may be no block at all (204), or the peer may take its
        # remaining time between the last complete JSON token and EOF.
        if reading.monotonic() > reading.until:
            raise reading.late()
    finally:
        response.close()
    # Preserve the size and time ceilings even for a mismatched success.
    # An oversized body is terminal, so it cannot trigger another large read.
    if response.is_success and empty is not None and empty != (response.status_code == 204):
        raise httpx.RemoteProtocolError("wrong response kind for this operation")
    headers = httpx.Headers(response.headers)
    declared = headers.get("content-length")
    if (
        declared is not None
        and "content-encoding" not in headers
        and (declared.strip().lstrip("0") or "0") != str(len(data))
    ):
        raise httpx.RemoteProtocolError("the answer ended at a different length")
    # A streamed reply can end cleanly before the last JSON token without
    # providing a declared length. A transport success alone proves nothing
    # about the body. Keep this check inside the same keyed deadline.
    if response.status_code == 204:
        if data:
            raise httpx.RemoteProtocolError("a 204 answer must be empty")
    else:
        try:
            complete = isinstance(json.loads(data), dict)
        except (ValueError, RecursionError):
            complete = False
        if not complete:
            raise httpx.RemoteProtocolError("the answer was not a complete JSON object")
    for name in ("content-encoding", "content-length", "transfer-encoding"):
        headers.pop(name, None)
    return httpx.Response(
        response.status_code, headers=headers, content=bytes(data), extensions=response.extensions
    )


class _Reading:
    """One try of a request held to `bound_s` in all, on `clock`: from when it is sent (`begin`,
    again at each try, `Retrying`) to the last byte of its answer."""

    def __init__(self, request: httpx.Request, bound_s: float, clock: Callable[[], float]) -> None:
        self.request, self.bound_s, self.monotonic = request, bound_s, clock
        self.until = clock() + bound_s

    def begin(self) -> None:
        self.until = self.monotonic() + self.bound_s

    def late(self) -> httpx.ReadTimeout:
        return httpx.ReadTimeout(
            f"the answer took longer than {self.bound_s:g} s in all", request=self.request
        )

    def left(self, timeout: float | None, late: type[Exception]) -> float:
        """What is left of the bound, or `timeout` if that is less; `late` (httpcore's timeout of
        the step) once nothing is left, so that no step starts after the bound."""
        left = self.until - self.monotonic()
        if left <= 0:
            raise late(f"the answer took longer than {self.bound_s:g} s in all")
        return left if timeout is None else min(timeout, left)


# The try under way on this thread, whose every step waits at most what is left of it (`_Held`);
# set only while a client built with `read_within` sends a request or reads its answer.
_READING: ContextVar[_Reading | None] = ContextVar("mendari_reading", default=None)
# Where a request carries its `_Reading`.
_HELD = "mendari.reading"


def _left(timeout: float | None, late: type[Exception]) -> float | None:
    reading = _READING.get()
    return timeout if reading is None else reading.left(timeout, late)


def _begin(request: httpx.Request) -> None:
    """A try of `request` begins: its bound, if it has one, from now."""
    reading = request.extensions.get(_HELD)
    if isinstance(reading, _Reading):
        reading.begin()
    assertion = request.extensions.get(CDS_ASSERTION)
    if assertion is not None:
        token = assertion()
        if (
            not isinstance(token, str)
            or not token.isascii()
            or not token.isprintable()
            or not token.strip()
        ):
            raise ValueError("expected a fresh CDS assertion")
        request.headers["authorization"] = f"Bearer {token}"


class _Held(httpcore.SyncBackend):
    """httpcore's network backend, each step of a connection held to the try under way
    (`_READING`): connecting, the TLS handshake, each write and each read wait no longer than
    what is left of it, so a host that sends its headers, or its body, a byte a little inside
    each read's timeout, or stops, is cut at the bound."""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        timeout = _left(timeout, httpcore.ConnectTimeout)
        return _HeldStream(super().connect_tcp(host, port, timeout, local_address, socket_options))

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        timeout = _left(timeout, httpcore.ConnectTimeout)
        return _HeldStream(super().connect_unix_socket(path, timeout, socket_options))


class _HeldStream(httpcore.NetworkStream):
    """A connection's stream, each step held to the try under way (`_Held`)."""

    def __init__(self, stream: httpcore.NetworkStream) -> None:
        self._stream = stream

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, _left(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, _left(timeout, httpcore.WriteTimeout))

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        timeout = _left(timeout, httpcore.ConnectTimeout)
        return _HeldStream(self._stream.start_tls(ssl_context, server_hostname, timeout))

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _Sent(httpx.BaseTransport):
    """`transport`, with the request's `_Reading` the try under way while it is sent and its
    answer's headers read (`_READING`)."""

    def __init__(self, transport: httpx.BaseTransport) -> None:
        self._transport = transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        reading = request.extensions.get(_HELD)
        token = _READING.set(reading if isinstance(reading, _Reading) else None)
        try:
            return self._transport.handle_request(request)
        finally:
            _READING.reset(token)

    def close(self) -> None:
        self._transport.close()


def _held(transport: httpx.BaseTransport) -> httpx.BaseTransport:
    """`transport`, the first connection pool under it (through `Retrying` and the like, by
    their `_transport`) connecting through `_Held`, and the try under way set while it sends."""
    inner: Any = transport
    while inner is not None:
        pool = getattr(inner, "_pool", None)
        if pool is not None:
            pool._network_backend = _Held()
            break
        inner = getattr(inner, "_transport", None)
    return _Sent(transport)


class _Within(httpx.SyncByteStream):
    """An answer's body, read with its try's `_Reading` under way (each read waits no longer
    than what is left of it) and ended once the bound has passed. The clock is read as each
    part has been taken, so a caller that checks a deadline of its own as each part arrives
    (`hub/client.py` `archive`) meets its own first."""

    def __init__(self, stream: httpx.SyncByteStream, reading: _Reading) -> None:
        self._stream, self._reading = stream, reading

    def __iter__(self) -> Iterator[bytes]:
        parts = iter(self._stream)
        while True:
            token = _READING.set(self._reading)
            try:
                part = next(parts)
            except StopIteration:
                # A terminal refusal is streamed to the caller. Its last
                # read can exceed the same bound without yielding a block.
                if self._reading.monotonic() > self._reading.until:
                    raise self._reading.late() from None
                return
            finally:
                _READING.reset(token)
            yield part
            if self._reading.monotonic() > self._reading.until:
                raise self._reading.late()

    def close(self) -> None:
        self._stream.close()


def read_within(
    client: httpx.Client, bound_s: float, now: Callable[[], float] | None = None
) -> httpx.Client:
    """`client`, each try of its every request held to `bound_s` in all (or the request's own
    `READ_WITHIN`), from when it is sent to the last byte of its answer, on `now` (by default
    the operating system's monotonic clock; the engine passes its own, `core.clock.monotonic`):
    its connection pools, the proxies' too, connect through `_Held`, and its hooks give each
    request its `_Reading` and read each answer within it."""

    def clock() -> float:
        return now() if now is not None else _now()

    def sent(request: httpx.Request) -> None:
        given = request.extensions.get(READ_WITHIN, bound_s)
        request.extensions[_HELD] = _Reading(request, float(given), clock)

    def answered(response: httpx.Response) -> None:
        reading = response.request.extensions.get(_HELD)
        if not isinstance(reading, _Reading):  # pragma: no cover - every request is given one
            reading = _Reading(response.request, bound_s, clock)
        stream = cast(httpx.SyncByteStream, response.stream)
        response.stream = _Within(stream, reading)

    hooks = client.event_hooks
    client.event_hooks = {
        "request": [*hooks.get("request", []), sent],
        "response": [*hooks.get("response", []), answered],
    }
    client._transport = _held(client._transport)
    client._mounts = {
        pattern: None if transport is None else _held(transport)
        for pattern, transport in client._mounts.items()
    }
    return client


def _whole(
    method: str,
    url: str,
    *,
    timeout: float,
    now: Callable[[], float] | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """`httpx.request` on a client whose answer is read within `timeout` in all, on `now`."""
    follow = bool(kwargs.pop("follow_redirects", False))
    with read_within(
        httpx.Client(timeout=timeout, follow_redirects=follow), timeout, now
    ) as client:
        return client.request(method, url, **kwargs)


def get_within(
    url: str, *, timeout: float, now: Callable[[], float] | None = None, **kwargs: Any
) -> httpx.Response:
    """`httpx.get`, its answer read within `timeout` in all (`read_within`), on `now`."""
    return _whole("GET", url, timeout=timeout, now=now, **kwargs)


def post_within(
    url: str, *, timeout: float, now: Callable[[], float] | None = None, **kwargs: Any
) -> httpx.Response:
    """`httpx.post`, its answer read within `timeout` in all (`read_within`), on `now`."""
    return _whole("POST", url, timeout=timeout, now=now, **kwargs)
