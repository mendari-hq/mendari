# SPDX-License-Identifier: Apache-2.0
"""HTTP for remote providers: HTTPS only, bounded responses, audit-safe error codes.

Remote error bodies are never surfaced (they can echo inputs or credentials); a failure is
one of `rate_limited`, `credential_unavailable`, `insufficient_credit`,
`provider_unavailable`, `timeout` or `invalid_response`, and a request JSON cannot carry is
`invalid_input`, sent nowhere.

Inside a decision, every attempt waits at most what remains of its deadline
(`providers/deadline.py`): its timeout is clamped to it, and no retry is waited past it
(`timeout`). Inside a decision or not, an attempt ends at its own timeout as a whole, never only
at each step's: httpx bounds each step (connecting, the TLS handshake, each write and each read)
by a timeout of its own, so on the clients Mendari calls with each step waits at most what
remains of the attempt (`Budgeted`), and on any client a response read in chunks stops at its
end. A name is looked up with what remains of it too (`looked_up`: the system's resolver cannot
be ended from outside, so the lookup runs on a thread of its own, left to end on its own), and
each address a name has is tried with what remains.

Every call carries the trace it was made in, where there is one (W3C `traceparent`,
`core/telemetry.py` `inject_trace_headers`): ids, never anything of the request's own.

Every call of the process goes out through a pool of connections the whole process shares (the
deployment's client here, and `reach.public_client`). Each holds a connection for every call
the process may make at once (`size_pools`: a server's slots, `server/capacity.py`
`most_calls`; a command's workers), so no call waits for one, and none does: a call that finds
every connection lent fails at once (`ConnectionsFull`, the deployment's). Its own time, its
timeout, begins when it has its connection (`_Attempt`), so no time of Mendari's own is ever its
service's; the decision's deadline, and a stop's drain, bound the whole.

**Whose failure it is** (ADR-0029, point 4), by a rule: one Mendari knows for certain arose on
its own side is the deployment's, and marks the run the call belongs to (`providers.base.Run`);
one it cannot tell from the service's own is the agent's. `_failed` places each exception httpx
raises, and `post_json` each status: `tests/test_failure_sides.py` holds every one to a table.
The deployment's, where nothing the service does can make it: its pools with every connection,
or every lookup, in use (`ConnectionsFull`), its host short of what a connection needs at every
address of the name (`OutOfResources`: an errno of `LOCAL_ERRNOS`, each with why no service can
lead the host to give it), its own way out (`OutboundFailed`: its egress proxy out of reach,
before the destination is named to it; outbound settings that make no client), each a call not
made (`not_made`, `unavailable`); and, for a call on its own account at a party that is not the
agent under evaluation (`account`: an `llm` variant's model provider), that account's refusal
(`account_refused`). The agent's, as a live decision of the same case would meet it: every
answer of the agent's own service, whatever its status and whoever holds its token, every answer
of an egress proxy to the tunnel, whatever its status (its verdict on where the call was going,
and where that is the service's DNS says at that moment: re-check 4, R4-2), an address this host
cannot route to (IPv6 switched off), every other failure of the connection, and its time.

A deployment may also list the origins its remote providers may be called at
(`MENDARI_PROVIDER_ALLOWED_ORIGINS`, comma-separated, read as `MENDARI_FHIR_ALLOWED_SERVERS` is).
Unset, nothing more is checked than before: every endpoint comes only from the deployment's own
variables (`core/spec.py` `DEPLOYMENT_ENV_KEYS`). Set, a request to any other origin (the AI
Gateway's default included) is refused before a connection is opened (`invalid_endpoint`), and a
server whose `LLM_BASE_URL` or `MENDARI_AGENT_URL` names one does not start
(`providers.provider_allow_list`).
"""

from __future__ import annotations

import atexit
import email.utils
import errno
import http.cookiejar
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx

from mendari.core import clock, failpoints, patterns, turns
from mendari.core.telemetry import inject_trace_headers
from mendari.core.text import well_formed
from mendari.errors import (
    ConnectionsFull,
    MendariError,
    OutboundFailed,
    OutOfResources,
    ProviderError,
    ProviderErrorCode,
    Unavailable,
)
from mendari.providers import availability, deadline, pace
from mendari.providers.base import account_refused, not_made, store_busy
from mendari.standards.fhir_client import allowed_servers, origin_of

MAX_RESPONSE_BYTES = 65_536
_LOCAL_HOST = re.compile(r"^(localhost|127\.0\.0\.1|\[::1\]|::1)\Z")
ALLOWED_ORIGINS_ENV = "MENDARI_PROVIDER_ALLOWED_ORIGINS"
# Why a call was not made when the store was too busy to say where it may go (`store_busy`).
ALLOW_LIST_BUSY = "the provider allow-list could not be read now: the database was busy"
# Why a call was not made, for a reason of the deployment's own (`not_made`).
CONNECTIONS_FULL = "every connection to the services this server calls was in use"
OUT_OF_RESOURCES = "this server's host refused it what a connection needs"
OUTBOUND_FAILED = "this deployment's egress proxy or outbound settings failed the call"
# The errors a host's kernel gives a connection it has not the resources for: Mendari's own side,
# never the service's (`_failed`), where every address of the name met one (`connect_failure`).
# Of each: can anything a service chooses (its DNS records, its addresses, its answers, its
# timing) lead this host to give it? No:
LOCAL_ERRNOS = frozenset(
    {
        # This process's open files, or the host's. A service's timing can hold at most what the
        # work at once may: a connection for each call (`size_pools`), and a lookup for each name
        # (`looked_up`), each sized by Mendari; a process past its limit has one below that.
        errno.EMFILE,
        errno.ENFILE,
        # The kernel's memory for a socket: a socket's buffers are bounded by the kernel, the
        # sockets by the same sizes, and an answer is read to `max_bytes` at most.
        errno.ENOBUFS,
        errno.ENOMEM,
        # A thread for a lookup that could not be started: Mendari raises it itself
        # (`looked_up`), and the lookups are as many names as calls at most. Linux gives a TCP
        # connect EAGAIN only for its routing cache, which it has not had since 3.6.
        errno.EAGAIN,
    }
)
# Not EADDRNOTAVAIL: Linux gives it a connect to any IPv6 address where IPv6 is switched off
# (`net.ipv6.conf.all.disable_ipv6=1`), and the address is the one the service's DNS gave
# (re-check 4, R4-1). Running out of local ports, its other meaning, takes tens of thousands of
# connections to one address, and a pool holds a few hundred.
#
# What a connect gives where this host cannot route to an address at all: no source address of
# its family (IPv6 switched off), no route, a family it does not speak. No verdict of the
# service's: where another address of the name gave one, that one stands for the call
# (`connect_failure`).
UNROUTED_ERRNOS = frozenset(
    {errno.EADDRNOTAVAIL, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EAFNOSUPPORT}
)
# What a lookup made outside a call waits at most (a connection's address checked as it is set):
# within a call, what remains of it.
LOOKUP_S = 5.0
# The connections each pool holds where the process said nothing (`size_pools`): a command's
# default workers, eight, and room to spare.
DEFAULT_POOL_SIZE = 64
_ORIGINAL_CLIENT = httpx.Client
_POOL_LOCK = threading.Lock()
_POOLED_CLIENT: httpx.Client | None = None
_POOL_SIZE = DEFAULT_POOL_SIZE  # what each pool is to hold (`size_pools`)
_POOLED_SIZE = 0  # what the deployment's client was built with


class _Attempt:
    """One attempt's own time (`_post_once`): its `timeout_s`, from the moment it has its
    connection, which `Budgeted` sees as the first step after its pool (connecting, or the first
    write on a connection kept alive): never from when it asked its pool, so that no time of
    Mendari's own is its service's. The decision's deadline and a stop's drain bound the whole
    (`_within`)."""

    def __init__(self, timeout_s: float) -> None:
        self.timeout_s = timeout_s
        self.began: float | None = None  # when it had its connection (`time.monotonic`)
        self.instrumented = False
        self.wire_timeout: tuple[httpcore.TimeoutException, float] | None = None

    def ends(self) -> float:
        """When its own time is up; it begins at the first time this is asked."""
        if self.began is None:
            self.began = clock.monotonic()
        return self.began + self.timeout_s


# The attempt under way, whose steps wait at most what remains of it (`Budgeted`); None outside
# one. Per thread: one attempt per connection at a time.
_ATTEMPT: ContextVar[_Attempt | None] = ContextVar("attempt", default=None)


def _wire_timeout(error: httpcore.TimeoutException) -> None:
    """HTTP Core can close a connection before translating an operation's exception."""
    attempt = _ATTEMPT.get()
    if attempt is not None and availability.observing() is not None:
        # The address selector can raise the first timeout after trying
        # later addresses. Preserve when that first failure happened.
        if isinstance(error, httpcore.ConnectTimeout) and attempt.wire_timeout is not None:
            return
        attempt.wire_timeout = error, clock.monotonic()


def _within(timeout: float | None, late: type[Exception]) -> float | None:
    """`timeout`, or what remains of the attempt under way when that is less (its own time,
    begun when it had its connection, and the decision's deadline); `late` (httpcore's timeout of
    the step) once nothing remains, so that no step starts after the attempt ends. A process
    told to stop ends each attempt with its drain (`deadline.within_stop`): a step started
    after the stop waits what is left of the drain at most."""
    attempt = _ATTEMPT.get()
    if attempt is None:
        return timeout
    attempt.instrumented = True
    left = deadline.within_stop(attempt.ends()) - clock.monotonic()
    remaining = deadline.remaining()  # the decision's deadline (the drain's, past a stop)
    if remaining is not None:
        left = min(left, remaining)
    if left <= 0:
        raise late("the attempt's time is up")
    return left if timeout is None else min(timeout, left)


class NoLookup(Exception):
    """No lookup of a name could be begun: as many names are being looked up, each with a caller
    waiting on it, as its table may (`_Lookups`: the calls' own, as many as calls may be made;
    an address being set, `SETTING_LOOKUPS`), or as many threads are still at it, those left to
    end among them, as it may hold. Mendari's own state, as a pool with every connection lent is
    (`_failed`: `ConnectionsFull`)."""


class _Lookup:
    """One name's lookup under way, on a thread of its own, which every call for the name waits
    on (`looked_up`): a name whose resolver does not answer holds one thread, not one a call.
    `waiting` counts its callers waiting on it now."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.found: list[str] | Exception | None = None
        self.waiting = 0


class _Lookups:
    """A table of the lookups under way, by (name, port). As many names at once as `names()` with
    a caller waiting on them, so that no call waits for a lookup to be begun; and as many threads
    in all as `LOOKUP_THREADS` times that, those left to end among them: a lookup nobody waits on
    any more (its callers' time ran out) is left to end on its own, holds its thread until its
    resolver gives up, and counts there, never against the names calls may begin, while calls
    for its name still share it (re-check 4, R4-4)."""

    def __init__(self, names: Callable[[], int]) -> None:
        self.under_way: dict[tuple[str, int], _Lookup] = {}
        self.lock = threading.Lock()
        self.names = names

    def full(self) -> str | None:
        """Why no other lookup may be begun now (under `lock`), or None."""
        names = self.names()
        waited_on = sum(1 for lookup in self.under_way.values() if lookup.waiting)
        if waited_on >= names:
            return f"{waited_on} names are being looked up, as many as it may"
        if len(self.under_way) >= names * LOOKUP_THREADS:
            return f"{len(self.under_way)} lookups are still at it, as many threads as it may hold"
        return None


# The threads a table's lookups may hold in all, for each name it may begin. A resolver that does
# not answer holds one 10 s with glibc's defaults (30 s with three nameservers), and a call waits
# on its lookup for what remains of its own time: what is left to end is a share of what calls
# begin, which this bounds.
LOOKUP_THREADS = 4
# The calls' lookups: as many names at once as calls may be made (`pool_size()`), so that none
# waits for one to be begun.
_CALLS = _Lookups(lambda: pool_size())
# An address being set looks its name up apart (`setting_an_address`, `reach.check_public`): a
# person's act, at a person's pace (the route's rate limit), which never takes the lookups calls
# need (re-check 4, R4-4).
SETTING_LOOKUPS = 8
_SETTINGS = _Lookups(lambda: SETTING_LOOKUPS)
_SETTING: ContextVar[bool] = ContextVar("setting_an_address", default=False)


@contextmanager
def setting_an_address() -> Iterator[None]:
    """The names looked up in the block are an address's being set (`_SETTINGS`), not a call's."""
    token = _SETTING.set(True)
    try:
        yield
    finally:
        _SETTING.reset(token)


def looked_up(host: str, port: int, seconds: float) -> list[str]:
    """Every address `host` resolves to (the system's resolver), in its order, once `seconds`
    at most have passed: `TimeoutError` past them, whatever the resolver raised when it fails
    (its own `OSError`; `UnicodeError` for a name it cannot encode). The resolver cannot be ended
    from outside, so the lookup runs on a thread of its own, which is left to end on its own when
    the time is up (a resolver that does not answer holds it 10 s with glibc's defaults: its
    `timeout` of 5 s, twice), and every call for the same name waits on the one lookup under way.
    No call waits for a lookup to be begun: a table holds as many as it may (`_Lookups`), and past
    them, or with no thread to be had, the call fails at once, Mendari's own (`NoLookup`;
    `EAGAIN`). A lookup that was begun and did not answer in time is the name's, as far as anyone
    can tell: its resolver cannot be told from the name's own servers. An IP address is its own,
    at once."""
    try:
        return [str(ipaddress.ip_address(host.strip("[]")))]
    except ValueError:
        pass
    table = _SETTINGS if _SETTING.get() else _CALLS
    key = (host, port)
    with table.lock:
        lookup = table.under_way.get(key)
        if lookup is None:
            full = table.full()
            if full is not None:
                raise NoLookup(full)
            lookup = _Lookup()
            begun = lookup

            def look() -> None:
                try:
                    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                    begun.found = list(dict.fromkeys(str(item[4][0]) for item in answers))
                except Exception as error:  # whatever the resolver raised reaches its callers
                    begun.found = error
                finally:
                    with table.lock:
                        if table.under_way.get(key) is begun:
                            del table.under_way[key]
                    begun.done.set()

            try:
                threading.Thread(target=look, name="mendari-lookup", daemon=True).start()
            except RuntimeError:  # no thread left: pthread_create's own EAGAIN
                raise OSError(
                    errno.EAGAIN, "no thread could be started to look the name up"
                ) from None
            table.under_way[key] = lookup
        lookup.waiting += 1
    try:
        answered = lookup.done.wait(max(seconds, 0.0))
    finally:
        with table.lock:
            lookup.waiting -= 1
    if not answered:
        raise TimeoutError(f"the name was not looked up within {seconds:.1f} s")
    found = lookup.found
    if isinstance(found, Exception):
        raise found  # the resolver's own `OSError`, or a name it cannot encode (`UnicodeError`)
    if found is None:  # its thread ended with no answer and no error: no lookup was had
        raise OSError(errno.EAGAIN, "the name's lookup ended with no answer")
    return found


def unanswered(error: OSError) -> bool:
    """Whether a lookup failed for want of an answer, not with one: its time ran out
    (`TimeoutError`), or its resolver said to try again (`EAI_AGAIN`). The name's, or the
    resolver's, which cannot be told apart."""
    return isinstance(error, TimeoutError) or (
        isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN
    )


def lookup(host: str, port: int) -> list[str]:
    """Every address `host` resolves to (`looked_up`), the wait held to what remains of the call
    under way, or to `LOOKUP_S` outside one."""
    left = _within(None, TimeoutError)
    return looked_up(host, port, LOOKUP_S if left is None else left)


class ProxyUnreachable(httpcore.ConnectError):
    """A connection to the deployment's own egress proxy that could not be made, or its TLS
    handshake with the proxy (`Budgeted`, of a proxy's pool): Mendari's own side (`_failed`)."""


class Budgeted(httpcore.SyncBackend):
    """httpcore's network backend, each step of a connection held to the attempt under way
    (`_post_once`): looking its name up (`looked_up`), connecting to each of its addresses in
    turn, the TLS handshake, each write and each read wait at most what remains of it, and none
    starts after it. httpx's timeout bounds each step on its own, so a server that answers a
    little inside each wait (its headers, then its body) could otherwise hold an attempt for as
    many timeouts as it takes steps. The clients Mendari calls with connect through it: the
    shared one (`_shared_client`) and `reach.public_client`. A proxy's pool connects through one
    made with `proxy=True`: what fails before its tunnel is open, connecting to the proxy or its
    TLS, fails as `ProxyUnreachable`, the deployment's own."""

    def __init__(self, *, proxy: bool = False) -> None:
        self.proxy = proxy

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        try:
            stream = self._connected(host, port, timeout, local_address, socket_options)
        except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
            if self.proxy:
                raise ProxyUnreachable(str(error)) from error
            raise
        return _BudgetedStream(stream, host if self.proxy else None)

    def _connected(
        self,
        host: str,
        port: int,
        timeout: float | None,
        local_address: str | None,
        socket_options: Iterable[Any] | None,
    ) -> httpcore.NetworkStream:
        """A connection to the first of `host`'s addresses that takes one, each tried with what
        remains of the attempt, the lookup too."""
        left = _within(timeout, httpcore.ConnectTimeout)
        try:
            addresses = looked_up(host, port, LOOKUP_S if left is None else left)
        except NoLookup as error:
            raise httpcore.ConnectError(str(error)) from error
        except UnicodeError as error:  # a host the resolver cannot encode: no name, as EAI_NONAME
            raise httpcore.ConnectError(str(error)) from error
        except OSError as error:  # as httpcore maps the resolver's own failure
            if unanswered(error):
                raise httpcore.ConnectTimeout(str(error)) from error
            raise httpcore.ConnectError(str(error)) from error
        failures: list[Exception] = []
        for address in addresses:
            try:
                return super().connect_tcp(
                    address,
                    port,
                    timeout=_within(timeout, httpcore.ConnectTimeout),
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                if not self.proxy and isinstance(error, httpcore.ConnectTimeout):
                    _wire_timeout(error)
                failures.append(error)
        if not failures:
            raise httpcore.ConnectError(f"{host} has no address")
        raise connect_failure(failures)


class _BudgetedStream(httpcore.NetworkStream):
    """A connection's stream, each step held to the attempt under way (`Budgeted`). `proxy` is
    the proxy's name on a stream to a proxy, whose TLS handshake with it is the proxy's own."""

    def __init__(self, stream: httpcore.NetworkStream, proxy: str | None = None):
        self._stream = stream
        self._proxy = proxy

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            return self._stream.read(max_bytes, _within(timeout, httpcore.ReadTimeout))
        except httpcore.ReadTimeout as error:
            _wire_timeout(error)
            raise

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        try:
            self._stream.write(buffer, _within(timeout, httpcore.WriteTimeout))
        except httpcore.WriteTimeout as error:
            _wire_timeout(error)
            raise

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        timeout = _within(timeout, httpcore.ConnectTimeout)
        try:
            return _BudgetedStream(self._stream.start_tls(ssl_context, server_hostname, timeout))
        except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
            if self._proxy is not None and server_hostname == self._proxy:  # TLS with the proxy
                raise ProxyUnreachable(str(error)) from error
            # HTTP Core closes the socket before reporting a failed TLS
            # handshake. We cannot separate those intervals here.
            raise

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


def pool_size() -> int:
    """The connections each pool the providers call through holds (`size_pools`)."""
    return _POOL_SIZE


def size_pools(calls: int) -> None:
    """Give each pool the providers call through (the deployment's client, each proxy's pool
    beside it, and `reach.public_client`) a connection for every one of `calls` remote calls the
    process may make at once, so that no call waits for one (ADR-0029, point 4): a server's is
    what its slots admit (`server/capacity.py` `most_calls`), a command's its workers. Set
    before the first call; a pool built with another size is built again, empty, at its next
    use."""
    global _POOL_SIZE
    with _POOL_LOCK:
        _POOL_SIZE = calls


def _shared_client() -> httpx.Client:
    """Thread-safe pooled HTTP client for production calls (reuses TCP/TLS sessions). It reads
    a proxy from the environment as httpx does, and every pool it connects through, its own and
    a proxy's, holds `pool_size()` connections and each attempt to its time (`Budgeted`): httpx
    takes no network backend, so each pool is given one after it is built (`reach` builds its
    own transport's pool). It keeps no cookie (`keeps_no_cookie`)."""
    global _POOLED_CLIENT, _POOLED_SIZE
    with _POOL_LOCK:
        if _POOLED_CLIENT is not None and _POOLED_SIZE != _POOL_SIZE:
            _POOLED_CLIENT.close()  # sized for another count of calls: built again
        if _POOLED_CLIENT is None or _POOLED_CLIENT.is_closed:
            _POOLED_SIZE = _POOL_SIZE
            _POOLED_CLIENT = _ORIGINAL_CLIENT(
                follow_redirects=False,
                limits=httpx.Limits(max_connections=_POOLED_SIZE, max_keepalive_connections=32),
            )
            direct = _POOLED_CLIENT._transport
            for transport in (direct, *_POOLED_CLIENT._mounts.values()):
                pool = getattr(transport, "_pool", None)  # None: a pattern with no proxy
                if pool is not None:
                    pool._network_backend = Budgeted(proxy=transport is not direct)
            keeps_no_cookie(_POOLED_CLIENT)
        return _POOLED_CLIENT


def keeps_no_cookie(client: httpx.Client) -> None:
    """`client`, one the whole process shares, keeps no cookie an answer sets, and so sends none
    with a later call (re-check 4, R4-8): one organization's session at a service would ride on
    another's call to it, beside that one's own bearer token. The agent contract is a stateless
    call with a bearer token; nothing in it asks for cookies."""
    client.cookies.jar.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))


def close_shared_client() -> None:
    global _POOLED_CLIENT
    with _POOL_LOCK:
        if _POOLED_CLIENT is not None and not _POOLED_CLIENT.is_closed:
            _POOLED_CLIENT.close()
        _POOLED_CLIENT = None


atexit.register(close_shared_client)


def require_secure(endpoint: str, service: str) -> None:
    """https, or plain http to this machine only (local model servers), and, when the
    deployment lists the origins its providers may be called at, one of them
    (`require_allowed`)."""
    require_https(endpoint, service)
    require_allowed(endpoint, service)


def require_https(endpoint: str, service: str) -> None:
    """https, or plain http to this machine only (local model servers)."""
    try:
        parsed = urlparse(endpoint)
        host = parsed.hostname or ""
    except ValueError:
        raise ProviderError("invalid_endpoint", f"{service} endpoint is not a valid URL") from None
    if parsed.username or parsed.password:
        raise ProviderError(
            "invalid_endpoint", f"{service} endpoint must not carry credentials in its address"
        )
    if (parsed.scheme == "https" and host) or (
        parsed.scheme == "http" and _LOCAL_HOST.fullmatch(host)
    ):
        return
    raise ProviderError(
        "invalid_endpoint", f"{service} endpoints must use https (http only for localhost)"
    )


def allowed_origins() -> frozenset[str] | None:
    """The origins remote providers may be called at (`MENDARI_PROVIDER_ALLOWED_ORIGINS`), or
    None when it is unset or blank: no allow-list, as before. A value that is not a list of
    origins is a `MendariError` naming the variable; one that lists none allows none."""
    if not os.environ.get(ALLOWED_ORIGINS_ENV, "").strip():
        return None
    return allowed_servers(ALLOWED_ORIGINS_ENV)


def require_allowed(url: str, service: str) -> None:
    """Nothing when the deployment lists no origins, or lists `url`'s; `invalid_endpoint`
    otherwise, before any credential is read or connection opened. A malformed list, which
    stops a server at start-up, refuses every call (a command reads it only when it calls)."""
    with deadline.ours():  # the deployment's own list, read
        try:
            allowed = allowed_origins()
        except Unavailable as busy:
            raise store_busy(busy, ALLOW_LIST_BUSY) from None
        except MendariError:
            raise ProviderError("invalid_endpoint", f"{ALLOWED_ORIGINS_ENV} is malformed") from None
    if allowed is not None and origin_of(url) not in allowed:
        problem = f"{service} endpoint is not on this deployment's provider allow-list"
        raise ProviderError("invalid_endpoint", problem)


def require_listed(variable: str, allowed: frozenset[str]) -> None:
    """At start-up: a `MendariError` naming `variable`, an endpoint variable of the deployment,
    when it is set and its origin is not in `allowed`. Its value is never shown."""
    value = os.environ.get(variable, "").strip()
    if value and origin_of(value) not in allowed:
        raise MendariError(
            f"{variable} is not on {ALLOWED_ORIGINS_ENV}: list its origin there, or unset it"
        )


# A key or token a header carries: visible ASCII, no space, as an organization's token is held to
# (`core/connections.py`), so that it can never break its header line.
_SENDABLE = re.compile(r"[\x21-\x7e]+\Z")


def sendable(credential: str, setting: str) -> str:
    """`credential`, a key or token the deployment set (`setting` names where), when a header can
    carry it; else `credential_unavailable`, before any connection is opened, whose words name the
    setting and never its value."""
    if not _SENDABLE.fullmatch(credential):
        raise ProviderError(
            "credential_unavailable", f"{setting} holds a character a header cannot carry"
        )
    return credential


def is_local(endpoint: str) -> bool:
    try:
        return bool(_LOCAL_HOST.fullmatch(urlparse(endpoint).hostname or ""))
    except ValueError:
        return False


def post_json(
    client: httpx.Client | None,
    endpoint: str,
    body: Mapping[str, Any],
    *,
    headers: Mapping[str, str],
    timeout_s: float,
    max_bytes: int = MAX_RESPONSE_BYTES,
    retries: int = 0,
    allowed: bool = False,
    account: str | None = None,
    counted: object = None,
) -> Any:
    """POST `body` and return the parsed JSON response, or raise an audit-safe ProviderError.

    `retries` extra attempts are made after `429 Too Many Requests` or `529 Overloaded`, after
    the server's `Retry-After` when it is short, else a brief exponential backoff. A longer
    `Retry-After` is not waited out: a decision fails safely instead of stalling. Nor is one
    that would end at or after the decision's deadline, whose remaining time also bounds each
    attempt's timeout (`timeout` once it has passed). Off the deployment's provider allow-list,
    when it has one, nothing is opened (`invalid_endpoint`; each caller checks before its key).
    `allowed` is the one exception, an agent's connection whose origin an operator allowed for
    it (`providers/agent.py` `_secure`, which read the list and gives the client that opens
    public addresses only): the list is not asked again here. A `body` JSON cannot carry (NaN
    or an infinity, a string that is not UTF-8) is not sent either (`invalid_input`).

    `account` names the setting that holds the deployment's own credential, for a call made on
    the deployment's own account at a party that is not the agent under evaluation (an `llm`
    variant's model provider): that account's refusal (`credential_unavailable`,
    `insufficient_credit`, `rate_limited`) is then the deployment's, and marks the run the call
    belongs to (`account_refused`, ADR-0029, point 4). None for a call to the agent's own
    service, whoever holds its token (an organization's connection, its own endpoint,
    `MENDARI_AGENT_URL`): every answer of the agent's service is the agent's, else the service
    could void the runs it does badly in. `counted` is what the deployment's budget counted for
    the call (`Provider.charge`), which a run that gives the call up at that account's rate
    limit says with its refusal (`TurnedAway.counted`).
    """
    try:
        with turns.away():  # waiting for another server is no part of the process's work
            return _posted(
                client,
                endpoint,
                body,
                headers,
                timeout_s,
                max_bytes,
                retries,
                allowed,
                account,
                counted,
            )
    except ProviderError as failed:
        if account is not None:
            raise account_refused(failed, account) from None
        raise


def _posted(
    client: httpx.Client | None,
    endpoint: str,
    body: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout_s: float,
    max_bytes: int,
    retries: int,
    allowed: bool,
    account: str | None,
    counted: object,
) -> Any:
    """`post_json`'s call, on any account. In a run that waits (`providers.base.Run.waits`), a
    call on the deployment's own account (`account`) that the account's rate limit turns away
    waits the account's own time out and asks again, in turn, as often as it takes within its
    bounds (`providers/pace.py`), where any other call asks once more after 2 s at most
    (`retries`, `MAX_RETRY_WAIT_S`): a live decision's, a call to the agent's own service
    whatever the run, and the provider's own overload (`529`).

    A try the deployment's own account turned away at its rate limit is the account's, never
    the agent's, wherever it is met: what it took of the deciding thread's CPU is given back to
    a bounded agent's second (`core/patterns.py`), in a run and in a live decision alike, the
    try asked again and the last one too (`deadline.not_the_agents`; re-check 6, n1: a live
    decision's was counted). Its time is taken off the deadline in a run that waits only: a
    live decision's deadline is one clock."""
    buildable(endpoint)
    if not allowed:
        require_allowed(endpoint, "Provider")
    content = _encoded(body)
    timeout = httpx.Timeout(deadline.clamp(timeout_s))  # past the deadline: nothing is opened
    use_pool = client is None and httpx.Client is _ORIGINAL_CLIENT
    own = client is None and not use_pool
    try:
        session = (
            client
            if client is not None
            else (
                _shared_client()
                if use_pool
                else httpx.Client(timeout=timeout, follow_redirects=False)
            )
        )
    except (ValueError, ImportError, OSError):
        # The client reads the deployment's outbound settings as it is built (a proxy whose
        # address it does not speak, a CA bundle it cannot read): no call can go out.
        raise not_made(OutboundFailed(), OUTBOUND_FAILED) from None
    try:
        with pace.asking(account, counted) or nullcontext() as asking:
            tried = 0  # the tries asked again that were not the account's to wait out
            while True:
                if asking is not None:
                    asking.wait()
                began = deadline.now()
                cpu = patterns.cpu() if account is not None else 0.0
                try:
                    answer = _post_once(session, endpoint, content, headers, timeout_s, max_bytes)
                except _Retryable as retry:
                    if account is not None and retry.error.code == "rate_limited":
                        took, cpu_s = deadline.now() - began, patterns.cpu() - cpu
                        if asking is not None:
                            asking.turned_away(retry.delay, took, cpu_s)
                            continue
                        deadline.not_the_agents(took, cpu_s)  # one clock: its CPU alone
                    delay = retry.delay if retry.delay is not None else BACKOFF_S * 2**tried
                    left = deadline.remaining()
                    if (
                        tried == retries
                        or delay > MAX_RETRY_WAIT_S
                        or (left is not None and delay >= left)
                    ):
                        raise retry.error from None
                    _sleep(delay)
                    tried += 1
                    continue
                if asking is not None:
                    asking.answered()
                return answer
    finally:
        if own:
            session.close()


def buildable(url: str) -> None:
    """`invalid_endpoint` for an address httpx cannot build a request for, before any call
    (re-check 4, R4-6): a port that is not a number (`httpx.InvalidURL`, no `HTTPError`), a host
    whose punycode does not decode (the `idna` package's own error, a `UnicodeError`), which
    httpx would raise raw as it sends. How the agent is set up here: its run is not marked."""
    try:
        httpx.URL(url).host  # noqa: B018 - decoding the host is the check
    except (httpx.InvalidURL, UnicodeError):
        raise ProviderError(
            "invalid_endpoint", "its address is not one a request can be made to"
        ) from None


def _encoded(body: Mapping[str, Any]) -> bytes:
    """`body` as the JSON a request carries, encoded as httpx encodes `json=`, or
    `invalid_input` when it holds what JSON cannot carry (NaN or an infinity, a string that is
    not UTF-8 text, values nested too deep), which httpx would refuse with a raw error. Never
    the value in the message: it can be anything the input held."""
    try:
        text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return text.encode("utf-8")
    except (ValueError, RecursionError):  # UnicodeEncodeError is a ValueError
        raise ProviderError(
            "invalid_input", "the request holds a value JSON cannot carry"
        ) from None


RETRYABLE: dict[int, ProviderErrorCode] = {429: "rate_limited", 529: "provider_unavailable"}
BACKOFF_S = 0.5
MAX_RETRY_WAIT_S = 2.0
_sleep = time.sleep


class _Retryable(Exception):
    def __init__(self, error: ProviderError, delay: float | None):
        self.error, self.delay = error, delay


def _retry_after(headers: httpx.Headers) -> float | None:
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        raw = headers.get(name)
        if raw is None:
            continue
        try:
            value = float(raw) * scale
        except ValueError:
            if name == "retry-after":
                try:
                    parsed_dt = email.utils.parsedate_to_datetime(raw)
                except (TypeError, ValueError, OverflowError):  # no date: as if it were absent
                    continue
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=UTC)
                value = (parsed_dt - clock.utc_now()).total_seconds()
            else:
                continue
        if math.isfinite(value):
            return max(0.0, value)
    return None


def _post_once(
    session: httpx.Client,
    endpoint: str,
    content: bytes,
    headers: Mapping[str, str],
    timeout_s: float,
    max_bytes: int,
) -> Any:
    """One attempt, which ends at its timeout (or what remains of the deadline) as a whole:
    httpx's timeout bounds each step on its own, so an answer arriving a little inside each wait
    would otherwise hold the caller as long as the server likes. Each step of a connection the
    attempt makes through `Budgeted` waits at most until its end, and each chunk of the answer
    is checked against it, on any client. Its time begins when it has its connection
    (`_Attempt`), and it waits for none: a pool with every connection lent fails it at once
    (`pool=0`, `ConnectionsFull`), since each pool holds one for every call the process may make
    at once (`size_pools`). A status is placed here, an exception by `_failed`."""
    allowed = deadline.clamp(timeout_s)
    timeout = httpx.Timeout(allowed, pool=0.0)
    own = _Attempt(timeout_s)
    observation = availability.starting_attempt()
    limit = deadline.bound() if observation is not None else None
    entered = False
    failure_at: tuple[Exception, float] | None = None
    timed_out_at = None
    reported = None
    asked = clock.monotonic()
    attempt = _ATTEMPT.set(own)
    try:
        if failpoints.ENABLED:
            failpoints.hit("upstream.provider.before")
        with session.stream(
            "POST",
            endpoint,
            content=content,
            headers=inject_trace_headers({**headers, "content-type": "application/json"}),
            timeout=timeout,
        ) as response:
            entered = True
            if own.began is None:
                # A client that does not connect through `Budgeted` (one handed to a provider,
                # as the tests' are) shows no connection to begin the clock at: its attempt is
                # held to its timeout from the request on, whole (re-check 4, n-b).
                own.began = asked
            status = response.status_code
            if status in RETRYABLE:
                error = ProviderError(RETRYABLE[status], f"HTTP {status}")
                raise _Retryable(error, _retry_after(response.headers))
            if status in (401, 403):
                raise ProviderError("credential_unavailable", f"HTTP {status}")
            if status == 402:  # e.g. the AI Gateway's credit balance is empty
                raise ProviderError("insufficient_credit")
            if not response.is_success:
                raise ProviderError("provider_unavailable", f"HTTP {status}")
            chunks, size = [], 0
            try:
                for chunk in response.iter_bytes():
                    deadline.refuse_if_past()  # a slow answer stops at the decision's deadline
                    if (now := clock.monotonic()) > own.ends():  # and at its own timeout
                        failure_at = (
                            ProviderError("timeout", "the answer took longer than its timeout"),
                            now,
                        )
                        raise failure_at[0]
                    size += len(chunk)
                    if size > max_bytes:
                        raise ProviderError("invalid_response", "response too large")
                    chunks.append(chunk)
            except httpx.TimeoutException as timeout_error:
                # Timestamp the read itself. A response's final close may
                # take time or fail and supersede the read failure.
                if observation is not None and not response.is_closed:
                    failure_at = timeout_error, clock.monotonic()
                raise
        if failpoints.ENABLED:
            failpoints.hit("upstream.provider.after")
    except ProviderError as error:
        if failure_at is not None and error is failure_at[0]:
            timed_out_at = failure_at[1]
            reported = error
        raise
    except httpx.HTTPError as error:
        if not entered and observation is not None:
            failure_at = error, clock.monotonic()
        failure = _failed(error)
        if failure.code == "timeout" and failure_at is not None and error is failure_at[0]:
            # Only HTTPX's explicit translation of this very failure counts.
            # A replacement error raised by cleanup can retain the original
            # as its implicit context, which cannot prove timing.
            if not own.instrumented:
                # An injected transport with no backend instrumentation.
                timed_out_at = failure_at[1]
            elif own.wire_timeout is not None and error.__cause__ is own.wire_timeout[0]:
                timed_out_at = own.wire_timeout[1]
            reported = failure
        raise failure from None
    except UnicodeEncodeError:
        # A header HTTP cannot carry (a key or token that is not ASCII): every one is checked
        # where it is read, so it is the request Mendari formed, never the service's answer.
        raise not_made(OutboundFailed(), OUTBOUND_FAILED) from None
    finally:
        _ATTEMPT.reset(attempt)
        own.wire_timeout = None
        failure_at = None
        if observation is not None:
            observation.finish(own.began, timeout_s, limit, timed_out_at, reported)
    try:
        # Half a character in an answer (a text cut mid-emoji) is read as U+FFFD: every
        # provider's answer is text a record can keep and a response can carry.
        return well_formed(json.loads(b"".join(chunks)))
    except (ValueError, RecursionError):
        raise ProviderError("invalid_response", "body is not JSON") from None


def _failed(error: httpx.HTTPError) -> ProviderError:
    """The failure of an attempt that raised `error`, placed on the side it arose on (ADR-0029,
    point 4; `tests/test_failure_sides.py` places every class httpx defines). The deployment's
    where Mendari knows for certain it arose on its own side, and nothing the service does can
    make it: a call not made (`not_made`, which marks its run), for every connection of its pool,
    or every lookup it may make at once, in use (`ConnectionsFull`: each holds one for every call
    the slots admit); its host short of what a connection needs (`OutOfResources`: an errno of
    `LOCAL_ERRNOS` behind it, which a name's connection raises only where every address met one,
    `connect_failure`); its own way out (`OutboundFailed`): its egress proxy out of reach, before
    the destination is named to it (`ProxyUnreachable`: connecting to it, or its TLS), a scheme
    the client does not speak, which only a URL Mendari asks can be. Else the agent's, which
    cannot be told from its service's own: `timeout` for a wait that ran out (a lookup begun and
    not answered in time among them), `provider_unavailable` for the rest (a connection refused,
    reset or cut, an address this host cannot route to, a name that does not resolve, an
    exchange that broke HTTP, from either side, since every header Mendari forms is checked
    before the call, and every answer of a proxy to the tunnel, whatever its status: a proxy
    answers for the destination, which the service's DNS chose, and a guard that refuses a
    destination answers `403` or `407` alike, re-check 4, R4-2)."""
    if isinstance(error, httpx.PoolTimeout) or _behind(error, NoLookup):
        # Every connection of the process's pool was in use, or every lookup it may make at
        # once: the call was never sent, which says nothing of the service it was for.
        return not_made(ConnectionsFull(), CONNECTIONS_FULL)
    if _errno_in(error, LOCAL_ERRNOS) is not None:
        return not_made(OutOfResources(), OUT_OF_RESOURCES)
    if _behind(error, ProxyUnreachable) or isinstance(error, httpx.UnsupportedProtocol):
        return not_made(OutboundFailed(), OUTBOUND_FAILED)
    if isinstance(error, httpx.TimeoutException):
        return ProviderError("timeout")
    return ProviderError("provider_unavailable", type(error).__name__)


def _causes(error: BaseException) -> Iterable[BaseException]:
    """`error` and what it was raised from, or during, in turn (httpx raises its own error from
    httpcore's, and httpcore its own from the socket's `OSError`)."""
    seen: set[int] = set()
    found: BaseException | None = error
    while found is not None and id(found) not in seen:
        seen.add(id(found))
        yield found
        found = found.__cause__ or found.__context__


def _errno_in(error: BaseException, numbers: frozenset[int]) -> int | None:
    """The errno of `numbers` behind `error`, if one is. A number of another space is never read:
    a failed lookup's (`socket.gaierror`, an `EAI_*` code) or a TLS error's (`ssl.SSLError`, an
    `SSL_ERROR_*` code, from what the service's TLS answered)."""
    for cause in _causes(error):
        if (
            isinstance(cause, OSError)
            and not isinstance(cause, socket.gaierror | ssl.SSLError)
            and cause.errno in numbers
        ):
            return cause.errno
    return None


def connect_failure(failures: list[Exception]) -> Exception:
    """What a connection to a name raises once every one of its addresses failed (`failures`, in
    the order they were tried; `Budgeted`, `reach.PublicOnly`): the host's own (an errno of
    `LOCAL_ERRNOS`, the deployment's) only where every address failed so; else the first failure
    that is not, and of those the first from an address this host could route to
    (`UNROUTED_ERRNOS`), whose verdict is the service's. A later address's failure never stands
    for an earlier one's verdict: a service that refuses a connection at its IPv4 address has
    refused, whatever its IPv6 address gives a host with IPv6 switched off (re-check 4, R4-1)."""
    theirs = [failure for failure in failures if _errno_in(failure, LOCAL_ERRNOS) is None]
    if not theirs:
        return failures[0]
    routed = [failure for failure in theirs if _errno_in(failure, UNROUTED_ERRNOS) is None]
    return (routed or theirs)[0]


def _behind(error: BaseException, kind: type[BaseException]) -> bool:
    return any(isinstance(cause, kind) for cause in _causes(error))
