# SPDX-License-Identifier: Apache-2.0
"""Where an endpoint a person set in the console may lead (ADR-0021).

A deployment's own endpoints come from its environment (`MENDARI_AGENT_URL`, `LLM_BASE_URL`):
whoever sets them runs the server, and may point it at a service on its own
network. An agent's connection is set by an organization's administrator through the web
(`core/connections.py`), so the server must not become a way to reach what only the server can
reach: this machine, its private network, a cloud's metadata address.

Two rules, and which applies is the deployment's choice:

- **With `MENDARI_PROVIDER_ALLOWED_ORIGINS` set**, an endpoint's origin is on that list or it is
  refused (`providers/http.py` `require_allowed`). The list is the operator's statement of what
  the server may call, so an origin on it may be anywhere, the site's own network included, and
  is called through the deployment's shared client (which follows its proxy settings).
- **Without a list**, an endpoint leads to the public internet only (`check_public`): its host
  is not this machine, a single-label name or a number that is not a plain IP address
  (`name_problem`), and every address it resolves to is a public one (not loopback, private,
  link-local, shared, multicast or reserved, nor an IPv4 address of those kinds wrapped in
  IPv6). It is called through `public_client`, whose every connection is
  opened to an address that passed that check at the moment of connecting (`PublicOnly`), with
  no proxy in between: a name that answers with a public address when it is set and a private
  one when it is called connects to nothing. TLS is still checked against the name.

Either way: https (plain http to this machine only, which the second rule then refuses),
no redirect is followed, and an answer is read as the agent contract or not at all
(`providers/http.py`).
"""

from __future__ import annotations

import ipaddress
import socket
import threading
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from mendari.core.https_only import is_local_host
from mendari.errors import LookupUnavailable, OutboundFailed, ProviderError
from mendari.providers.base import not_made
from mendari.providers.http import (
    LOCAL_ERRNOS,
    OUTBOUND_FAILED,
    Budgeted,
    NoLookup,
    buildable,
    connect_failure,
    keeps_no_cookie,
    lookup,
    pool_size,
    setting_an_address,
    unanswered,
)

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
# The NAT64 well-known prefix (RFC 6052): its last 32 bits are an IPv4 address.
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
# 6to4 (RFC 3056): bits 16 to 48 are an IPv4 address.
_6TO4 = ipaddress.IPv6Network("2002::/16")
HOW_TO_ALLOW = (
    "a connection set here leads to the public internet only; for a service on your own "
    "network, whoever runs this deployment lists its origin in MENDARI_PROVIDER_ALLOWED_ORIGINS"
)


class NotPublic(Exception):
    """A host that is not on the public internet, or that cannot be looked up: `why` says
    which, in words a person reads; never an address a name resolved to."""

    def __init__(self, why: str):
        self.why = why
        super().__init__(why)


class NotLookedUp(Exception):
    """A name this server could not look up now, which is no verdict on the name: every lookup
    it may make at once under way (`http.NoLookup`), its own resolver out of time or saying to
    try again (`http.unanswered`), or its host short of a thread for it. Raised from the cause,
    which `http._failed` reads to place a call's failure."""


def _literal(host: str) -> Address | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _embedded(address: Address) -> Address:
    """The IPv4 address an IPv6 address stands for, if it wraps one (IPv4-mapped, NAT64, 6to4):
    a private IPv4 address is as private in any of those forms."""
    if isinstance(address, ipaddress.IPv4Address):
        return address
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address in _NAT64:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if address in _6TO4:
        return ipaddress.IPv4Address((int(address) >> 80) & 0xFFFFFFFF)
    return address


def is_public(address: Address) -> bool:
    """Whether an address is one on the public internet: global and not multicast, read as the
    IPv4 address it stands for when it wraps one."""
    candidate = _embedded(address)
    return candidate.is_global and not (
        candidate.is_multicast
        or candidate.is_unspecified
        or candidate.is_reserved
        or candidate.is_link_local
        or candidate.is_loopback
        # fec0::/10, site-local addresses, retired but still routed inside a site.
        or (isinstance(candidate, ipaddress.IPv6Address) and candidate.is_site_local)
    )


def name_problem(host: str) -> str | None:
    """Why a host is refused without looking it up, or None: this machine, a single-label name
    (a service on the server's own network), an address that is not public, or a number that
    is not an address in its plain form (`127.1`, `0x7f.0.0.1`, `0177.0.0.1`, `2130706433`:
    resolvers read those as addresses, and not all the same way, so none is looked up)."""
    literal = _literal(host)
    if literal is not None:
        return None if is_public(literal) else "its address is not one on the public internet"
    if is_local_host(host):
        return "it is this machine"
    labels = host.rstrip(".").split(".")
    if labels[-1].isdigit() or labels[-1].lower().startswith("0x"):
        return "its address is a number that is not written as a plain IP address"
    if len(labels) < 2:
        return "a name without a dot is one on this server's own network"
    return None


# What looks a name up: the system's resolver, its wait held to what remains of the call under
# way, or to a few seconds outside one (`http.lookup`); a test gives its own.
resolve = lookup


def public_addresses(host: str, port: int) -> list[str]:
    """The addresses to connect to for `host`: every one it resolves to, all of them public, or
    `NotPublic`. A name that resolves to a public address and a private one is refused whole: a
    connection could go to either."""
    problem = name_problem(host)
    if problem is not None:
        raise NotPublic(problem)
    literal = _literal(host)
    if literal is not None:
        return [str(literal)]
    try:
        found = resolve(host, port)
    except NoLookup as error:
        raise NotLookedUp(str(error)) from error
    except OSError as error:
        local = not isinstance(error, socket.gaierror) and error.errno in LOCAL_ERRNOS
        if unanswered(error) or local:
            raise NotLookedUp("its name could not be looked up from this server now") from error
        raise NotPublic("its name could not be looked up from this server") from None
    except UnicodeError:
        raise NotPublic("its name could not be looked up from this server") from None
    addresses = [address for address in map(_literal, found) if address is not None]
    if not addresses:
        raise NotPublic("its name could not be looked up from this server")
    if not all(is_public(address) for address in addresses):
        raise NotPublic("its name leads to an address that is not on the public internet")
    return [str(address) for address in addresses]


def _host_and_port(url: str) -> tuple[str, int]:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ProviderError("invalid_endpoint", "Agent endpoint is not a valid URL") from None
    host = parts.hostname or ""
    return host, port or (443 if parts.scheme == "https" else 80)


def check_name(url: str) -> None:
    """`invalid_endpoint` when `url`'s host is refused without a look-up (`name_problem`):
    checked before every call to a connection set in the console, where the look-up itself is
    the connection's (`PublicOnly`)."""
    host, _ = _host_and_port(url)
    problem = name_problem(host)
    if problem is not None:
        raise ProviderError("invalid_endpoint", f"{problem}: {HOW_TO_ALLOW}")


def check_public(url: str) -> None:
    """`invalid_endpoint` unless `url` leads to the public internet now (`public_addresses`):
    checked when a connection is set. A name this server could not look up now is no verdict on
    it: `LookupUnavailable`, a `503` to send again. An address no request can be made to is
    refused too (`http.buildable`), once it is known to lead to the public internet: this machine
    written another way is refused as such."""
    host, port = _host_and_port(url)
    try:
        with setting_an_address():  # apart from the calls' lookups (re-check 4, R4-4)
            public_addresses(host, port)
    except NotLookedUp:
        raise LookupUnavailable() from None
    except NotPublic as error:
        raise ProviderError("invalid_endpoint", f"{error.why}: {HOW_TO_ALLOW}") from None
    buildable(url)


class PublicOnly(Budgeted):
    """A network backend that opens a connection only to a public address: it looks the host up
    itself, refuses unless every address is public, and connects to the address it checked,
    never to the name again. TLS is negotiated above this, for the name. Each address it tries,
    and each step of the connection, waits at most what remains of the attempt (`Budgeted`)."""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        try:
            addresses = public_addresses(host, port)
        except NotLookedUp as error:  # read through by `http._failed`: the deployment's, or time
            raise httpcore.ConnectTimeout(str(error)) from error
        except NotPublic as error:
            raise httpcore.ConnectError(error.why) from error
        failures: list[Exception] = []
        for address in addresses:
            try:
                return super().connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                failures.append(error)
        raise connect_failure(failures)  # `addresses` is never empty: the first verdict


class _PublicTransport(httpx.HTTPTransport):
    """httpx's transport over a pool that connects through `PublicOnly`, and never through a
    proxy: the check is of the address the connection is opened to. It holds `connections`, a
    connection for every call the process may make at once (`http.size_pools`)."""

    def __init__(self, connections: int) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=connections,
            max_keepalive_connections=16,
            keepalive_expiry=5.0,
            network_backend=PublicOnly(),
        )


_LOCK = threading.Lock()
_CLIENT: httpx.Client | None = None
_SIZE = 0  # the connections `_CLIENT` was built to hold


def public_client() -> httpx.Client:
    """The one client connections set in the console are called through where the deployment
    lists no origins: no redirect, no proxy, public addresses only (`PublicOnly`), holding as
    many connections as the deployment's own client (`http.pool_size`). Built under the guard
    the deployment's client is (`http._posted`): outbound settings that make no client (a CA
    bundle that cannot be read, `SSL_CERT_FILE`) are a call not made, the deployment's own
    (re-check 4, R4-7), never a raw error out of a provider."""
    global _CLIENT, _SIZE
    with _LOCK:
        if _CLIENT is not None and pool_size() != _SIZE:
            _CLIENT.close()  # sized for another count of calls: built again
        if _CLIENT is None or _CLIENT.is_closed:
            try:
                transport = _PublicTransport(pool_size())
            except (ValueError, ImportError, OSError):
                raise not_made(OutboundFailed(), OUTBOUND_FAILED) from None
            _SIZE = pool_size()
            _CLIENT = httpx.Client(transport=transport, follow_redirects=False, trust_env=False)
            keeps_no_cookie(_CLIENT)  # one organization's session never rides on another's call
        return _CLIENT


def close_public_client() -> None:
    """Close the public client (a test, or settings that changed): the next call builds it."""
    global _CLIENT
    with _LOCK:
        if _CLIENT is not None:
            _CLIENT.close()
        _CLIENT = None
