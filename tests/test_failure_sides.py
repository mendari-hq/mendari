# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 4: whose failure each failure of a remote call is, by a rule (re-check 3: the
design question and n3; the lead's A, D, F and H).

**The rule.** A failure Mendari knows for certain arose on its own side, and that nothing the
service does can make, is the deployment's: it marks the run the call belongs to
(`providers.base.Run`: an evaluation, a job's slice, a connection's check), which is refused
with what to do and never kept. One Mendari cannot tell from the service's own is the agent's,
as a live decision of the same case would meet it, and a run counts it. Each run's figures count
a failed call as an answer that failed and a case that does not automate as no automated miss,
so a failure of the deployment's counted there reads safer than the agent is; and an answer of
the agent's own service taken for the deployment's would let the service void the runs it does
badly in (the lead's H2).

- **Every exception httpx raises, and every status, is placed** (`EXCEPTIONS`, `STATUSES`): an
  httpx that adds a class fails here until someone places it.
- **No answer of the agent's own service marks a run**, whatever its status and whoever holds
  its token: an organization's connection, the agent's own endpoint, the deployment's
  `MENDARI_AGENT_URL` with `MENDARI_AGENT_TOKEN` (H2).
- **The deployment's own account, at a party that is not the agent**: an `llm` variant's model
  provider refusing its key (`401`, `403`), finding its credit spent (`402`) or its rate limit
  reached (`429`); and, told apart before any call, a key it has not, a token of its settings
  no header can carry, an organization's saved token its own keys cannot open (n3).
- **The deployment's way out**: its egress proxy out of reach, before the destination is named
  to it (every answer of a proxy to the tunnel, `407` and `403` among them, is its verdict on
  where the call was going, which the service's DNS chooses: the agent's, re-check 4, R4-2), and
  its host short of what a connection needs (a real `EMFILE`, in a process of its own) at every
  address of the name: an address this host cannot route to (IPv6 off) is no verdict of the
  host's own (R4-1).
- **A name's lookup is held to the call's time, and never waited for** (D, H1): a resolver that
  does not answer holds the system's lookup 10 s with glibc's defaults (measured in the
  release's image); calls for one name share one lookup, and one that cannot be begun fails at
  once, the deployment's. A lookup begun and not answered in time is the agent's: its resolver
  cannot be told from the name's own servers.
- **A live decision is unchanged by all of it**: it records the failure and goes to a person.

The route tests run on SQLite and Postgres (`db_target`)."""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import Any

import httpcore
import httpx
import pytest

from mendari.core.agent import Agent
from mendari.errors import (
    AccountRefused,
    ConnectionsFull,
    EvaluationCut,
    LookupUnavailable,
    OutboundFailed,
    OutOfResources,
    ProviderError,
)
from mendari.providers import deadline, http, reach
from mendari.providers.agent import ENDPOINT_ENV, TOKEN_ENV, AgentProvider, Connection
from mendari.providers.base import measuring
from tests.conftest import CALM_ANSWERS, CALM_VERSION, ROOT, message, security_lines
from tests.support.timing import time_bound
from tests.test_agent_connections import (  # noqa: F401 - fixtures
    DEMO,
    ELSEWHERE,
    PUBLIC,
    TOKEN,
    Outside,
    agent,
    lite,
    put,
)
from tests.test_agent_provider import make_agent_provider
from tests.test_cut_evaluations import CALM, DATASET, EVALS, shown
from tests.test_store_busy import unhurried
from tests.test_store_uploads import ORG_A, Store
from tests.test_usage_ledger import completion, even, gateway

DEPLOYMENT, AGENT = "deployment", "agent"
LLM = {"router": "llm", "screen": "llm"}

# Every exception class httpx raises, where `_failed` places it, and why: the deployment's only
# where nothing the service does can make it. A `ConnectError`, a `ReadError` or a `WriteError`
# that the host's own refusal is behind, one connecting to the deployment's proxy, one for want of
# a lookup, and a `ProxyError` that is the proxy's own refusal of the tunnel, are the deployment's
# too (`test_a_connection_s_failure_is_the_...`, `test_the_deployment_s_proxy_...`).
EXCEPTIONS: dict[type[httpx.HTTPError], tuple[str, str]] = {
    httpx.PoolTimeout: (DEPLOYMENT, "every connection of the process's own pool was in use"),
    httpx.UnsupportedProtocol: (DEPLOYMENT, "only the URL Mendari asks can be one: no redirect"),
    httpx.LocalProtocolError: (
        AGENT,
        "an exchange that broke HTTP, from either side, since "
        "every header Mendari forms is checked before the call",
    ),
    httpx.ConnectTimeout: (
        AGENT,
        "the service, or the way to it, took no connection in time; "
        "a lookup begun and not answered in time",
    ),
    httpx.ReadTimeout: (AGENT, "the service's own time"),
    httpx.WriteTimeout: (AGENT, "the service took no more of the request in time"),
    httpx.TimeoutException: (AGENT, "as its kinds are"),
    httpx.ConnectError: (AGENT, "refused, unreachable, its name not found: the service's"),
    httpx.ReadError: (AGENT, "the service's connection broke"),
    httpx.WriteError: (AGENT, "the service's connection broke"),
    httpx.CloseError: (AGENT, "the service's connection broke"),
    httpx.NetworkError: (AGENT, "as its kinds are"),
    httpx.RemoteProtocolError: (AGENT, "the service's answer broke HTTP's rules"),
    httpx.ProtocolError: (AGENT, "as the service's answer"),
    httpx.ProxyError: (AGENT, "the proxy could not reach the service (a 502, a 504)"),
    httpx.TransportError: (AGENT, "as its kinds are"),
    httpx.DecodingError: (AGENT, "the service's answer could not be decoded"),
    httpx.TooManyRedirects: (AGENT, "the service's redirects (none is followed)"),
    httpx.RequestError: (AGENT, "as its kinds are"),
    httpx.HTTPStatusError: (AGENT, "a status (none is raised so: `STATUSES`)"),
    httpx.HTTPError: (AGENT, "as its kinds are"),
}
# Every status `post_json` reads, its code, and its side for a call on the deployment's own
# account at a party that is not the agent (`account`: an `llm` variant's model provider) and for
# a call to the agent's own service (no `account`: an organization's connection, the agent's own
# endpoint, `MENDARI_AGENT_URL`). Any status not named is placed as `OTHER` is.
STATUSES: dict[int, tuple[str, str, str]] = {
    401: ("credential_unavailable", DEPLOYMENT, AGENT),
    403: ("credential_unavailable", DEPLOYMENT, AGENT),
    402: ("insufficient_credit", DEPLOYMENT, AGENT),
    429: ("rate_limited", DEPLOYMENT, AGENT),
    407: ("provider_unavailable", AGENT, AGENT),  # in an answer: the service's own (H2)
    529: ("provider_unavailable", AGENT, AGENT),  # the service overloaded, whoever's account
    500: ("provider_unavailable", AGENT, AGENT),
    503: ("provider_unavailable", AGENT, AGENT),
    404: ("provider_unavailable", AGENT, AGENT),
}
OTHER = 418


def subclasses(kind: type[httpx.HTTPError]) -> set[type[httpx.HTTPError]]:
    found = {kind}
    for sub in kind.__subclasses__():
        found |= subclasses(sub)
    return found


def made(kind: type[httpx.HTTPError], message: str = "zq-the-failure") -> httpx.HTTPError:
    if issubclass(kind, httpx.HTTPStatusError):
        request = httpx.Request("POST", "https://agent.test/decide")
        return kind(message, request=request, response=httpx.Response(500, request=request))
    return kind(message)


def side_of(error: httpx.HTTPError) -> tuple[str, str]:
    """(side, code) `_failed` gives `error`, in a run."""
    with measuring() as run:
        failed = http._failed(error)
    return (DEPLOYMENT if run.cut is not None else AGENT), failed.code


def caused(kind: type[httpx.HTTPError], cause: BaseException) -> httpx.HTTPError:
    """`kind` as httpx raises it from httpcore's error, raised from `cause` (httpcore maps a
    socket's `OSError` so)."""
    core = httpcore.ConnectError(str(cause))
    core.__cause__ = cause
    error = made(kind, str(core))
    error.__cause__ = core
    return error


def test_every_exception_httpx_raises_is_placed_on_one_side() -> None:
    raised = subclasses(httpx.HTTPError)
    assert raised == set(EXCEPTIONS), (
        f"place these in EXCEPTIONS (and in `http._failed`): {raised ^ set(EXCEPTIONS)}"
    )
    placed = {kind: side_of(made(kind))[0] for kind in raised}
    assert placed == {kind: side for kind, (side, _) in EXCEPTIONS.items()}
    assert side_of(made(httpx.PoolTimeout)) == (DEPLOYMENT, "unavailable")
    assert side_of(made(httpx.ReadTimeout)) == (AGENT, "timeout")
    assert side_of(made(httpx.RemoteProtocolError)) == (AGENT, "provider_unavailable")


@pytest.mark.parametrize(
    ("symbol", "side"),
    [
        ("EMFILE", DEPLOYMENT),  # this process's descriptors
        ("ENFILE", DEPLOYMENT),  # the host's
        ("ENOBUFS", DEPLOYMENT),
        ("ENOMEM", DEPLOYMENT),
        ("EAGAIN", DEPLOYMENT),  # a lookup's thread not started (Mendari raises it)
        # A connect to any IPv6 address where IPv6 is switched off, as well as no local port
        # left: the address is the service's DNS's choice (re-check 4, R4-1).
        ("EADDRNOTAVAIL", AGENT),
        ("EAFNOSUPPORT", AGENT),
        ("ECONNREFUSED", AGENT),
        ("ECONNRESET", AGENT),
        ("EHOSTUNREACH", AGENT),
        ("ENETUNREACH", AGENT),
        ("ETIMEDOUT", AGENT),
    ],
)
def test_a_connection_s_failure_is_the_deployment_s_where_its_own_host_refused_it(
    symbol: str, side: str
) -> None:
    # Collect the same node IDs on Linux and macOS while raising the native error.
    number: int = getattr(errno, symbol)
    for kind in (httpx.ConnectError, httpx.ReadError, httpx.WriteError):
        found, code = side_of(caused(kind, OSError(number, "zq")))
        assert found == side, (kind, errno.errorcode[number])
        assert code == ("unavailable" if side == DEPLOYMENT else "provider_unavailable")
    with measuring() as run:
        http._failed(caused(httpx.ConnectError, OSError(errno.EMFILE, "zq")))
    if side == DEPLOYMENT:
        assert isinstance(run.cut, OutOfResources)
    found, _ = side_of(caused(httpx.ConnectError, socket.gaierror(socket.EAI_NONAME, "zq")))
    assert found == AGENT  # a name that does not resolve: the service's, or cannot be told
    # A failed lookup's number is an `EAI_*` code, of another space: never read as an errno (H3).
    found, _ = side_of(caused(httpx.ConnectError, socket.gaierror(number, "zq")))
    assert found == AGENT
    # Nor a TLS error's, an `SSL_ERROR_*` code: what the service's TLS answers (R4-1, 3).
    found, _ = side_of(caused(httpx.ConnectError, ssl.SSLError(number, "zq")))
    assert found == AGENT


# -- a name's addresses, tried in turn (re-check 4, R4-1) ---------------------------------------

V4, V6 = "93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"  # public; never connected to
TIMED_OUT = 0  # an address that took no connection in time, which has no errno
# The failures of a name's two addresses, in the order they are tried, and where the call is
# placed: the deployment's only where every address failed for a reason of the host's own.
ADDRESSES: dict[str, tuple[tuple[int, int], str, str]] = {
    "refused, then IPv6 off": (
        (errno.ECONNREFUSED, errno.EADDRNOTAVAIL),
        AGENT,
        "provider_unavailable",
    ),
    "IPv6 off, then refused": (
        (errno.EADDRNOTAVAIL, errno.ECONNREFUSED),
        AGENT,
        "provider_unavailable",
    ),
    "timed out, then IPv6 off": ((TIMED_OUT, errno.EADDRNOTAVAIL), AGENT, "timeout"),
    "unreachable at each": (
        (errno.EADDRNOTAVAIL, errno.ENETUNREACH),
        AGENT,
        "provider_unavailable",
    ),
    "refused, then the host's own": (
        (errno.ECONNREFUSED, errno.EMFILE),
        AGENT,
        "provider_unavailable",
    ),
    "the host's own, then refused": (
        (errno.EMFILE, errno.ECONNREFUSED),
        AGENT,
        "provider_unavailable",
    ),
    "the host's own, then IPv6 off": (
        (errno.EMFILE, errno.EADDRNOTAVAIL),
        AGENT,
        "provider_unavailable",
    ),
    "the host's own at each": ((errno.EMFILE, errno.ENFILE), DEPLOYMENT, "unavailable"),
}


@pytest.fixture
def two_addresses(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[tuple[int, int]], None]]:
    """Every name resolves to `V4` and then `V6`, and a connection to each fails as `failures`
    says, as the kernel's answer reaches httpcore: an `OSError` its `ConnectError` is raised
    from, or a `ConnectTimeout`."""

    def give(failures: tuple[int, int]) -> None:
        by_address = dict(zip((V4, V6), failures, strict=True))

        def looked_up(host: str, port: int, seconds: float) -> list[str]:
            with suppress(ValueError):
                return [str(ipaddress.ip_address(host))]
            return [V4, V6]

        def connect(_: Any, host: str, port: int, *args: Any, **kwargs: Any) -> Any:
            number = by_address[host]
            if number == TIMED_OUT:
                raise httpcore.ConnectTimeout("timed out")
            try:  # as httpcore's `map_exceptions` raises it: from the socket's error, and in it
                raise OSError(number, os.strerror(number))
            except OSError as cause:
                raise httpcore.ConnectError(str(cause)) from cause

        monkeypatch.setattr(http, "looked_up", looked_up)
        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)
        http.close_shared_client()

    yield give
    http.close_shared_client()


@pytest.mark.parametrize("pair", list(ADDRESSES))
@pytest.mark.parametrize("through", ["the deployment's client", "the public client"])
def test_a_name_s_addresses_are_placed_together_never_by_the_last_tried(
    two_addresses: Callable[[tuple[int, int]], None], pair: str, through: str
) -> None:
    """Re-check 4's R4-1. A host with IPv6 switched off (`net.ipv6.conf.all.disable_ipv6=1`, as
    hardened hosts and containers given the sysctl are) gives `EADDRNOTAVAIL` for a connect to
    any IPv6 address, and the resolver gives a name's AAAA record after its A record. Each
    address was tried in turn and the last one's failure raised, read as no local port left: a
    service with both records that refused one connection at its IPv4 address voided its own
    run. A later address's failure never stands for an earlier one's verdict now, and the call is
    the deployment's only where every address failed for a reason of the host's own."""
    failures, side, code = ADDRESSES[pair]
    two_addresses(failures)
    client = None if through == "the deployment's client" else reach.public_client()
    with measuring() as run, pytest.raises(ProviderError) as failed:
        http.post_json(
            client, "https://live.example/decide", {}, headers={}, timeout_s=3,
            allowed=client is not None,
        )  # fmt: skip
    assert ((DEPLOYMENT if run.cut is not None else AGENT), failed.value.code) == (side, code)


def test_the_failure_a_name_s_connection_raises_is_its_first_verdict(
    two_addresses: Callable[[tuple[int, int]], None],
) -> None:
    """The refusal at the first address, not the second address's `EADDRNOTAVAIL`, through
    both network backends (the deployment's client's and the public client's)."""
    two_addresses((errno.ECONNREFUSED, errno.EADDRNOTAVAIL))
    for backend in (http.Budgeted(), reach.PublicOnly()):
        with pytest.raises(httpcore.ConnectError) as failed:
            backend.connect_tcp("live.example", 443, timeout=3)
        cause = failed.value.__cause__
        assert isinstance(cause, OSError) and cause.errno == errno.ECONNREFUSED, backend


def test_the_deployment_s_proxy_is_the_deployment_s_and_what_it_cannot_reach_the_agent_s() -> None:
    unreachable = caused(httpx.ConnectError, http.ProxyUnreachable("zq: refused"))
    assert side_of(unreachable) == (DEPLOYMENT, "unavailable")
    no_lookup = caused(httpx.ConnectError, http.NoLookup("zq: as many as it may"))
    assert side_of(no_lookup) == (DEPLOYMENT, "unavailable")
    for said, side in (
        # Every answer of a proxy to the tunnel is its verdict on the destination, which the
        # service's DNS chose: a guard answers a destination it denies `403` or `407` (R4-2).
        ("407 Proxy Authentication Required", AGENT),
        ("403 Forbidden", AGENT),
        ("502 Bad Gateway", AGENT),  # the service out of the proxy's reach
        ("504 Gateway Timeout", AGENT),
        ("SOCKS handshake failed", AGENT),
    ):
        assert side_of(made(httpx.ProxyError, said))[0] == side, said
    with measuring() as run:
        http._failed(unreachable)
    assert isinstance(run.cut, OutboundFailed)


@pytest.mark.parametrize("status", [*STATUSES, OTHER])
def test_every_status_is_placed_by_whose_account_the_call_is_on(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, deployment_s, another_s = STATUSES.get(status, STATUSES[500])
    monkeypatch.setattr(http, "_sleep", lambda seconds: None)  # 429 and 529 are tried twice
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status)))
    for account, side in (("AI_GATEWAY_API_KEY", deployment_s), (None, another_s)):
        with measuring() as run, pytest.raises(ProviderError) as failed:
            http.post_json(
                client, "https://agent.test/decide", {}, headers={}, timeout_s=5, retries=1,
                account=account,
            )  # fmt: skip
        assert failed.value.code == code, (status, account)
        assert (DEPLOYMENT if run.cut is not None else AGENT) == side, (status, account)
        if run.cut is not None and code != "unavailable":
            assert isinstance(run.cut, AccountRefused) and run.cut.setting == account


# -- the deployment's own account, through the evaluation route -------------------------------


def answering(statuses: Callable[[int], int]) -> tuple[list[int], Callable[[httpx.Request], Any]]:
    """A model endpoint that answers its `n`th call (from 1) with `statuses(n)`: a priced answer
    for 200, an empty refusal otherwise (a rate limit's `Retry-After` an hour: too long for a
    run to wait out, `providers/pace.py`, as for a live decision)."""
    calls: list[int] = []
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            calls.append(1)
            status = statuses(len(calls))
        if status == 200:
            return httpx.Response(200, json=completion(even(request)))
        return httpx.Response(status, headers={"retry-after": "3600"})

    return calls, handler


def cut_said(capsys: pytest.CaptureFixture[str]) -> list[str]:
    said = security_lines(capsys.readouterr().out)
    return [line["reason"] for line in said if line["event"] == "eval.unrecorded"]


def test_an_evaluation_its_model_s_rate_limit_cut_is_refused_with_its_time_and_never_kept(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The deployment's model account answers its first four calls, then turns the rest away
    (`429`) for an hour, a time no run waits out (a limit counted by the minute is waited for:
    `tests/test_rate_limit_cost.py`). The cases turned away would read as answers that failed:
    refused, a `429` with the provider's own time, nothing kept; no call made after the refusal
    but those already under way."""
    calls, handler = answering(lambda n: 200 if n <= 4 else 429)
    gateway(monkeypatch, handler)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 1000})
    capsys.readouterr()
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 429, answer.text
    assert answer.headers["retry-after"] == "3600"
    body = answer.json()
    assert body["error"] == EvaluationCut.__name__
    assert "rate limit" in body["detail"] and "said to ask again in 60 min" in body["detail"]
    assert cut_said(capsys) == ["rate_limited"]
    assert client.get("/api/evals").json() == []
    assert len(calls) <= 4 + 8  # those it answered, and at most one under way on each worker


@pytest.mark.parametrize(
    ("status", "said"),
    [
        (402, "out of credit"),
        (401, "AI_GATEWAY_API_KEY"),
        (403, "AI_GATEWAY_API_KEY"),
    ],
)
def test_an_evaluation_its_model_account_refused_is_refused_with_what_to_do(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    said: str,
) -> None:
    """Out of credit, or its key refused: a `503` with no `Retry-After` (asked again soon, it
    fails the same), whose words say who acts and on what. Nothing is kept."""
    _, handler = answering(lambda n: status)
    gateway(monkeypatch, handler)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 1000})
    capsys.readouterr()
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 503, answer.text
    assert "retry-after" not in answer.headers
    assert answer.json()["error"] == EvaluationCut.__name__
    assert (
        said in answer.json()["detail"]
        and "whoever runs this deployment" in (answer.json()["detail"])
    )
    reason = "insufficient_credit" if status == 402 else "credential_unavailable"
    assert cut_said(capsys) == [reason]
    assert client.get("/api/evals").json() == []


def test_an_evaluation_whose_model_key_is_missing_makes_no_call_and_says_which(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model endpoint of the deployment's own (`LLM_BASE_URL`) and no `LLM_API_KEY`: every
    case failed as `credential_unavailable`, and the report was kept with no case automated."""
    calls, handler = answering(lambda n: 200)
    gateway(monkeypatch, handler)
    monkeypatch.delenv("AI_GATEWAY_API_KEY")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.test/v1")
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 1000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 503, answer.text
    assert "LLM_API_KEY" in answer.json()["detail"]
    assert calls == [] and client.get("/api/evals").json() == []


def test_a_live_decision_is_unchanged_by_its_model_account_s_refusal(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a run is cut: a live decision records the failure and goes to a person, as before."""
    _, handler = answering(lambda n: 429)
    gateway(monkeypatch, handler)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 1000})
    decided = client.post(
        "/api/agents/mendari-test/triage/decide",
        json={"message": {"subject": "refill", "body": "a refill please"}},
    )
    assert decided.status_code == 200, decided.text
    assert set(decided.json()["errors"].values()) == {"rate_limited"}
    assert decided.json()["outcome"] != "AUTO"


def deployment_agent(monkeypatch: pytest.MonkeyPatch, status: int) -> list[str | None]:
    """The deployment's own agent service (`MENDARI_AGENT_URL`, with `MENDARI_AGENT_TOKEN`),
    answering `status`: the list gets each call's `Authorization`."""
    monkeypatch.setenv("MENDARI_AGENT_URL", "https://agent.test/v1/decide")
    monkeypatch.setenv("MENDARI_AGENT_TOKEN", "zq-deployment-token")
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        if status != 200:
            return httpx.Response(status, headers={"retry-after": "3600"})
        asked = [question["key"] for question in json.loads(request.content)["questions"]]
        answers = {key: CALM_ANSWERS[key] for key in asked}
        body = {"model": "calm-agent", "service_version": CALM_VERSION, "answers": answers}
        return httpx.Response(200, json=body)

    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(handler))
        original(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", init)
    return seen


# Every status an agent's service may answer with, and an answer that is not the contract's.
SERVICE_STATUSES = (200, 400, 401, 402, 403, 404, 407, 418, 429, 500, 502, 503, 504, 529)


@pytest.mark.parametrize("source", ["organization", "agent", "deployment"])
def test_no_answer_of_the_agent_s_own_service_marks_its_run(
    agent: Agent,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    """The principle (the lead's H2): the agent's own service is the subject of every run, so
    nothing it answers is the deployment's, whatever the status and whoever holds its token, else
    it could void the runs it does badly in by answering `407`, or, on the deployment's own
    `MENDARI_AGENT_URL`, `401` or `429`. Its own endpoint, an organization's connection, the
    deployment's: every answer fails the call as the agent's, and the run goes on to be kept."""
    monkeypatch.setattr(http, "_sleep", lambda seconds: None)  # 429 and 529 are tried twice
    answer = {"status": 200}
    asked: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers.get("authorization"))
        if answer["status"] == 200:
            return httpx.Response(200, json={"answers": {}})  # not the contract's
        return httpx.Response(answer["status"], headers={"retry-after": "1"})

    if source == "deployment":
        monkeypatch.setenv(ENDPOINT_ENV, "https://agent.test/v1/decide")
        monkeypatch.setenv(TOKEN_ENV, "zq-deployment-token")
        provider = make_agent_provider(agent, handler)
    elif source == "agent":
        provider = make_agent_provider(agent, handler, endpoint="https://agent.test/v1/decide")
    else:
        provider = make_agent_provider(agent, handler)
        provider.use_connection(lambda agent_id: Connection(ELSEWHERE, TOKEN))
    assert provider.live() is not None and provider.live().source == source  # type: ignore[union-attr]
    for status in SERVICE_STATUSES:
        answer["status"] = status
        with measuring() as run, pytest.raises(ProviderError) as failed:
            provider.answer(message("a refill please"))
        assert run.cut is None, (source, status, run.cut)
        assert failed.value.code != "unavailable", (source, status)
    assert len(asked) >= len(SERVICE_STATUSES)  # every one was asked


@pytest.mark.parametrize("status", [401, 403, 429])
def test_the_deployment_s_own_agent_service_refusing_its_token_is_the_agent_s(
    db_target: str, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """`MENDARI_AGENT_URL` is the agent's service, the subject of the evaluation, whoever holds
    its token: its refusal is counted as a live decision would meet it, and the run is kept."""
    seen = deployment_agent(monkeypatch, status)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 200, answer.text
    code = "rate_limited" if status == 429 else "credential_unavailable"
    assert set(answer.json()["errors"]) == {code}
    assert seen and set(seen) == {"Bearer zq-deployment-token"}
    assert len(client.get("/api/evals").json()) == 1


def test_a_deployment_token_a_header_cannot_carry_is_refused_before_any_call(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token holding what no header can (a line break, a letter outside ASCII) was sent as it
    was: httpx refused the request, a raw error, or the service an unreadable one."""
    seen = deployment_agent(monkeypatch, 200)
    monkeypatch.setenv("MENDARI_AGENT_TOKEN", "zq-token\nX-Other: 1")
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 503, answer.text
    assert answer.json()["error"] == EvaluationCut.__name__
    assert "MENDARI_AGENT_TOKEN" in answer.json()["detail"]
    assert seen == []


# -- the agent's own account: an organization's connection ------------------------------------


@pytest.fixture
def elsewhere(monkeypatch: pytest.MonkeyPatch) -> Outside:
    """An organization's agent service, in place of `reach.public_client`: nothing leaves the
    test (as `tests/test_agent_connections.py`'s own, which this module does not take whole:
    the lookup tests below need the real client)."""
    made = Outside()
    monkeypatch.setattr(reach, "public_client", lambda: made.client)
    monkeypatch.setattr(reach, "resolve", lambda host, port: [PUBLIC])
    return made


@pytest.mark.parametrize(
    ("status", "code"), [(401, "credential_unavailable"), (429, "rate_limited")]
)
def test_an_organization_s_service_refusing_its_own_token_is_the_agent_s(
    lite: Store,  # noqa: F811
    elsewhere: Outside,
    status: int,
    code: str,
) -> None:
    """The organization's connection is the agent's service as it runs it, on its own account: its
    refusal is what a live decision of that organization meets, and the run counts it."""
    assert put(lite, token=TOKEN).status_code == 200
    elsewhere.status = status
    answer = lite.client.post(
        f"/api/agents/{DEMO}/evals",
        json={"dataset": "examples", "limit": 3},
        headers=lite.as_(ORG_A, "admin"),
    )
    assert answer.status_code == 200, answer.text
    assert set(answer.json()["errors"]) == {code}
    assert elsewhere.seen  # asked, and refused


def test_a_token_this_deployment_s_keys_cannot_open_is_the_deployment_s(
    lite: Store,  # noqa: F811
    elsewhere: Outside,
) -> None:
    """n3: Mendari's own keys cannot open the token an organization saved, which is known before
    any call. The report was kept with every case failed."""
    assert put(lite, token=TOKEN).status_code == 200
    with lite.db._db.session(exclusive=True) as db:
        row = db.one("SELECT id, org, agent_id FROM agent_connections WHERE org = ?", (ORG_A,))
        forged = lite.db.phi.seal("connection", TOKEN, "another-row", row["org"], row["agent_id"])
        db.all("UPDATE agent_connections SET token = ? WHERE id = ?", (forged, row["id"]))
    answer = lite.client.post(
        f"/api/agents/{DEMO}/evals",
        json={"dataset": "examples", "limit": 3},
        headers=lite.as_(ORG_A, "admin"),
    )
    assert answer.status_code == 503, answer.text
    assert "retry-after" not in answer.headers
    assert "an administrator sets it again" in answer.json()["detail"]
    assert lite.client.get("/api/evals", headers=lite.as_(ORG_A, "admin")).json() == []
    assert elsewhere.seen == []  # known before any call


# -- the deployment's way out: its proxy, its host ----------------------------------------------


class Proxy(socketserver.ThreadingTCPServer):
    """An egress proxy on this machine that answers every tunnel with `answer`."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64  # socketserver's 5 drops what is past it on Linux

    def __init__(self, answer: bytes) -> None:
        outer = self
        self.asked = 0

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                outer.asked += 1
                while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                self.wfile.write(answer)

        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


@pytest.fixture
def proxied(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """The deployment's client built afresh behind `HTTPS_PROXY` (a URL of the test's)."""

    def behind(url: str) -> None:
        monkeypatch.setenv("HTTPS_PROXY", url)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        http.close_shared_client()

    yield behind
    http.close_shared_client()


def through_the_proxy() -> tuple[str, str]:
    """(side, code) of one call through the deployment's client, in a run."""
    with measuring() as run, pytest.raises(ProviderError) as failed:
        http.post_json(None, "https://agent.test/decide", {}, headers={}, timeout_s=5)
    return (DEPLOYMENT if run.cut is not None else AGENT), failed.value.code


def test_every_answer_of_a_proxy_to_the_tunnel_is_the_agent_s(
    proxied: Callable[[str], None],
) -> None:
    """A proxy's answer to `CONNECT` is its verdict on the destination, and where that is the
    service's DNS says at that moment: an egress proxy that guards against server-side request
    forgery refuses a name that resolves to loopback or a link-local address (stock Squid does,
    with `403`), and a guard such as Smokescreen answers a destination it denies `407`. So a
    service could void its own run by pointing its name there (re-check 4, R4-2): every answer
    is the agent's, as a `502` is, and the deployment's is what fails before the destination is
    named (the proxy out of reach, below)."""
    for status, side in (
        (b"407 Proxy Authentication Required", AGENT),
        (b"403 Forbidden", AGENT),
        (b"502 Bad Gateway", AGENT),  # it could not reach the service
    ):
        proxy = Proxy(b"HTTP/1.1 " + status + b"\r\ncontent-length: 0\r\n\r\n")
        try:
            proxied(proxy.url)
            assert through_the_proxy()[0] == side, status
            assert proxy.asked == 1
        finally:
            proxy.shutdown()
            proxy.server_close()


def test_a_proxy_out_of_reach_is_the_deployment_s(proxied: Callable[[str], None]) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]  # nothing listens here once it is closed
    proxied(f"http://127.0.0.1:{port}")
    assert through_the_proxy() == (DEPLOYMENT, "unavailable")


def test_an_evaluation_whose_proxy_is_out_of_reach_is_refused_with_what_to_do(
    db_target: str, monkeypatch: pytest.MonkeyPatch, proxied: Callable[[str], None]
) -> None:
    monkeypatch.setenv("MENDARI_AGENT_URL", "https://agent.test/v1/decide")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]  # nothing listens here once it is closed
    proxied(f"http://127.0.0.1:{port}")
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 503, answer.text
    assert "retry-after" not in answer.headers
    assert "egress proxy" in answer.json()["detail"]
    assert client.get("/api/evals").json() == []


def test_an_evaluation_whose_proxy_answers_every_tunnel_407_is_kept_plainly_broken(
    db_target: str, monkeypatch: pytest.MonkeyPatch, proxied: Callable[[str], None]
) -> None:
    """What reading every answer of a proxy as the agent's leaves (R4-2): a deployment whose
    proxy credentials are wrong has every call of its evaluation fail, the agent's. The report
    shows it whole: no case answered, each one's call failed, nothing automated."""
    monkeypatch.setenv("MENDARI_AGENT_URL", "https://agent.test/v1/decide")
    proxy = Proxy(b"HTTP/1.1 407 Proxy Authentication Required\r\ncontent-length: 0\r\n\r\n")
    try:
        proxied(proxy.url)
        client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
        answer = client.post(EVALS, json=DATASET)
    finally:
        proxy.shutdown()
        proxy.server_close()
    assert answer.status_code == 200, answer.text
    report = answer.json()
    assert set(report["errors"]) == {"provider_unavailable"}, report["errors"]
    assert shown(report)["AUTO"] == 0
    assert len(client.get("/api/evals").json()) == 1  # kept, as the agent's


def test_a_settings_proxy_the_client_cannot_speak_is_the_deployment_s(
    proxied: Callable[[str], None],
) -> None:
    """A proxy whose address is of a kind httpx does not speak stopped the client being built,
    a raw error out of the provider."""
    proxied("ftp://proxy.test:21")
    assert through_the_proxy() == (DEPLOYMENT, "unavailable")


# A real `EMFILE`: in a process of its own, whose descriptors are made to run out.
EMFILE_RUN = """
import os, resource, errno
from mendari.errors import ProviderError
from mendari.providers import http
from mendari.providers.base import measuring
http._shared_client()  # built while descriptors are left: it reads its CA bundle
open_now = len(os.listdir("/dev/fd"))
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (open_now + 8, hard))
held = []
try:
    while True:
        held.append(os.open(os.devnull, os.O_RDONLY))
except OSError as error:
    assert error.errno == errno.EMFILE, error
with measuring() as run:
    try:
        http.post_json(None, "http://127.0.0.1:9/decide", {}, headers={}, timeout_s=2)
    except ProviderError as failed:
        print(failed.code, type(run.cut).__name__)
"""


def test_a_host_out_of_descriptors_is_the_deployment_s_for_real() -> None:
    ran = subprocess.run(
        [sys.executable, "-c", EMFILE_RUN],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr[-2000:]
    assert ran.stdout.split() == ["unavailable", OutOfResources.__name__], ran.stdout


# -- a name's lookup is held to the call's time ------------------------------------------------


def no_lookup_left() -> None:
    """Every lookup begun so far has ended and left its table. A lookup nobody waits on any more
    is left to end on a thread of its own, and still counts in its table until that thread has
    run: on a loaded machine it had not when the next test began, which then found the table it
    had just made small already full of another test's lookups (seen once, the whole suite run
    beside another, at a load of 60 to 84). The tests of lookups begin and end here."""
    until = time.monotonic() + 60
    while (
        http._CALLS.under_way
        or http._SETTINGS.under_way
        or any(thread.name == "mendari-lookup" for thread in threading.enumerate())
    ):
        assert time.monotonic() < until, "a lookup left to end never did"
        time.sleep(0.01)


def under_way(table: Any, name: str, *, port: int = 443, waiting: int = 1) -> None:
    """Wait until `name`'s lookup is under way in `table` with `waiting` callers on it at the
    least: what a sleep of a third of a second stood for, on a machine that had the time."""
    until = time.monotonic() + 60
    while True:
        with table.lock:
            lookup = table.under_way.get((name, port))
            if lookup is not None and lookup.waiting >= waiting:
                return
        assert time.monotonic() < until, f"no lookup of {name} got under way"
        time.sleep(0.01)


@pytest.fixture
def unanswered(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """The system's resolver never answers for `unanswered.test` (until the test ends); every
    other name resolves as it does. No lookup of another test's is under way when it begins,
    and none of its own when it ends (`no_lookup_left`)."""
    released = threading.Event()
    real = socket.getaddrinfo

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "unanswered.test":
            released.wait(30)
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return real(host, *args, **kwargs)

    no_lookup_left()
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    http.close_shared_client()
    yield released
    released.set()
    no_lookup_left()
    http.close_shared_client()


def test_a_lookup_the_resolver_never_answers_ends_with_the_call_s_time(
    unanswered: threading.Event,
) -> None:
    """It waited as long as the resolver did (10 s with glibc's defaults, measured), past the
    call's own timeout and its decision's deadline."""
    started = time.monotonic()
    with pytest.raises(ProviderError) as failed:
        http.post_json(None, "https://unanswered.test/decide", {}, headers={}, timeout_s=0.5)
    took = time.monotonic() - started
    assert failed.value.code == "timeout" and took < time_bound(5), took


def test_a_lookup_ends_with_a_stop_s_drain(
    unanswered: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deadline, "_STOP", None)
    deadline.stop_by(time.monotonic() + 0.3)
    try:
        started = time.monotonic()
        with pytest.raises(ProviderError):
            http.post_json(None, "https://unanswered.test/decide", {}, headers={}, timeout_s=20)
        took = time.monotonic() - started
    finally:
        deadline._STOP = None
    assert took < time_bound(5), took


def test_calls_for_one_name_share_its_lookup_and_another_name_waits_for_none(
    unanswered: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lead's reproduction (H1): 32 calls of other work look a name up whose resolver does not
    answer. They held every one of the 32 lookup threads, and a call for a healthy name waited for
    one on its service's own time, then failed as `timeout`, the agent's, its service never asked.
    The 32 share one lookup now, and the healthy name is looked up at once."""
    others = [
        threading.Thread(target=lambda: suppress_os(http.looked_up, "unanswered.test", 443, 5.0))
        for _ in range(32)
    ]
    for thread in others:
        thread.start()
    under_way(http._CALLS, "unanswered.test", waiting=32)  # each has asked
    lookups = [t for t in threading.enumerate() if t.name == "mendari-lookup"]
    assert len(lookups) == 1  # one lookup for the one name
    started = time.monotonic()
    assert http.looked_up("localhost", 443, 3.0)  # another name: looked up at once
    assert time.monotonic() - started < time_bound(3)
    unanswered.set()
    for thread in others:
        thread.join(10)


def test_a_lookup_that_cannot_be_begun_fails_at_once_as_the_deployment_s(
    unanswered: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As many names are looked up at once as the process may make calls (`pool_size()`), so no
    call waits for one to be begun. Past them (here one, every one held by a resolver that does
    not answer), a call fails at once, a call the deployment did not make: never its service's
    time, nor the agent's failure."""
    monkeypatch.setattr(http, "_POOL_SIZE", 1)
    held = threading.Thread(target=lambda: suppress_os(http.looked_up, "unanswered.test", 443, 5.0))
    held.start()
    under_way(http._CALLS, "unanswered.test")
    started = time.monotonic()
    with measuring() as run, pytest.raises(ProviderError) as failed:
        http.post_json(None, "https://other.test/decide", {}, headers={}, timeout_s=5.0)
    assert time.monotonic() - started < time_bound(3)
    assert failed.value.code == "unavailable" and isinstance(run.cut, ConnectionsFull)
    unanswered.set()
    held.join(10)
    assert http.looked_up("192.0.2.7", 443, 0.0) == ["192.0.2.7"]  # an address is its own


@pytest.fixture
def dead_names(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """The system's resolver never answers for a name under `dead.example` (until the test
    ends), as one organization's own DNS may not; `localhost` resolves as it does. No lookup of
    another test's is under way when it begins, and none of its own when it ends
    (`no_lookup_left`)."""
    released = threading.Event()
    real = socket.getaddrinfo

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if str(host).endswith(".dead.example"):
            released.wait(30)
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return real(host, *args, **kwargs)

    no_lookup_left()
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    http.close_shared_client()
    yield released
    released.set()
    no_lookup_left()
    http.close_shared_client()


def another_organization_s_call() -> tuple[str, str]:
    """(side, code) of a call for a healthy name, whose service refuses the connection."""
    with measuring() as run, pytest.raises(ProviderError) as failed:
        http.post_json(None, "http://localhost:9/decide", {}, headers={}, timeout_s=3)
    return (DEPLOYMENT if run.cut is not None else AGENT), failed.value.code


def test_addresses_being_set_never_take_the_lookups_calls_need(
    dead_names: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-check 4's R4-4 (its `lookup_table_shared.py`). The lookups were one table for every
    organization, and setting an address began one with no slot and no rate limit: an
    administrator who set addresses their own DNS does not answer for filled it, and every other
    organization's call that needed a lookup failed at once as the deployment's. Setting an
    address looks its name up apart now, under a small cap of its own (`LookupUnavailable` past
    it, a `503` to send again), and a call still begins its own."""
    monkeypatch.setattr(http, "_POOL_SIZE", 4)  # the calls' lookups: four names at once
    monkeypatch.setattr(http, "LOOKUP_S", 0.2)  # an address being set waits that long
    stop = threading.Event()
    refused = {"lookups busy": 0}
    count = iter(range(10**6))

    def administrator() -> None:
        while not stop.is_set():
            try:
                reach.check_public(f"https://n{next(count)}.dead.example/decide")
            except LookupUnavailable:
                refused["lookups busy"] += 1

    admins = [threading.Thread(target=administrator, daemon=True) for _ in range(8)]
    for admin in admins:
        admin.start()
    try:
        # Each set address's lookup is left to end, as many as it may: then the setting's own
        # cap holds them (however long the machine takes to get there).
        until = time.monotonic() + 60
        while not refused["lookups busy"]:
            assert time.monotonic() < until, "the setting's own cap never refused an address"
            time.sleep(0.01)
        assert another_organization_s_call() == (AGENT, "provider_unavailable")
    finally:
        stop.set()
        for admin in admins:
            admin.join(10)


def test_a_lookup_nobody_waits_for_any_more_never_takes_a_call_s_place(
    dead_names: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lookup whose callers all stopped waiting (their call's time ran out) is left to end on
    its own thread, and counts against the threads left to end (`LOOKUP_THREADS` for each name
    calls may begin), not against the names calls may begin: a call for another name begins its
    own at once, and a call for the same name shares the one under way."""
    monkeypatch.setattr(http, "_POOL_SIZE", 2)
    for name in ("a", "b"):  # two calls whose time runs out: their lookups are left behind
        with measuring(), pytest.raises(ProviderError) as failed:
            http.post_json(None, f"http://{name}.dead.example/x", {}, headers={}, timeout_s=0.2)
        assert failed.value.code == "timeout"
    assert another_organization_s_call() == (AGENT, "provider_unavailable")
    with pytest.raises(TimeoutError):  # the same name again: it waits on the lookup under way
        http.looked_up("a.dead.example", 80, 0.1)
    lookups = [t for t in threading.enumerate() if t.name == "mendari-lookup"]
    assert len(lookups) == 2, lookups
    for name in "cdefgh":  # every thread left to end it may hold (two names a call, four times)
        with suppress(TimeoutError, http.NoLookup):
            http.looked_up(f"{name}.dead.example", 80, 0.05)
    with pytest.raises(http.NoLookup):  # past them, none is begun: the deployment's own
        http.looked_up("i.dead.example", 80, 0.05)


def test_no_lookup_to_begin_is_the_deployment_s_through_either_client_and_a_503_where_set(
    unanswered: threading.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lead's reproduction (I1): pools sized to one, one lookup of a dead name under way. The
    public client (an organization's connection) and the check of an address being set let
    `NoLookup` out raw, which no provider may raise: a live decision would have been a `500`. Each
    meets it as the deployment's client does now: a call not made, its run marked; and the
    address being set is refused as busy, with a time to send it again, never as a name that
    could not be looked up."""
    monkeypatch.setattr(http, "_POOL_SIZE", 1)
    held = threading.Thread(target=lambda: suppress_os(http.looked_up, "unanswered.test", 443, 5.0))
    held.start()
    under_way(http._CALLS, "unanswered.test")
    try:
        for client, allowed in ((None, False), (reach.public_client(), True)):
            with measuring() as run, pytest.raises(ProviderError) as failed:
                http.post_json(
                    client, "https://live.example/decide", {}, headers={}, timeout_s=3,
                    allowed=allowed,
                )  # fmt: skip
            assert failed.value.code == "unavailable", client
            assert isinstance(run.cut, ConnectionsFull), client
        # An address being set looks its name up apart (R4-4): a full table of the calls'
        # lookups does not refuse it, and its own cap does (above).
        monkeypatch.setattr(http, "SETTING_LOOKUPS", 1)
        settings = threading.Thread(
            target=lambda: suppress_lookup(reach.check_public, "https://unanswered.test/x")
        )
        settings.start()
        under_way(http._SETTINGS, "unanswered.test")  # its own table full
        with pytest.raises(LookupUnavailable) as busy:
            reach.check_public("https://live.example/decide")
        assert busy.value.status == 503
        settings.join(10)
    finally:
        unanswered.set()
        held.join(10)


# What Mendari's own code raises where a connection to a name is begun, as the lookup's outcome,
# and how the table places it through either client.
OWN_FAILURES: dict[str, tuple[Callable[[], BaseException], str, str]] = {
    "every lookup under way": (lambda: http.NoLookup("zq"), DEPLOYMENT, "unavailable"),
    "no thread for a lookup": (lambda: OSError(errno.EAGAIN, "zq"), DEPLOYMENT, "unavailable"),
    "a lookup out of its time": (lambda: TimeoutError("zq"), AGENT, "timeout"),
    "a resolver saying to try again": (
        lambda: socket.gaierror(socket.EAI_AGAIN, "zq"),
        AGENT,
        "timeout",
    ),
    "a name that is not one": (
        lambda: socket.gaierror(socket.EAI_NONAME, "zq"),
        AGENT,
        "provider_unavailable",
    ),
}


@pytest.mark.parametrize("failure", list(OWN_FAILURES))
@pytest.mark.parametrize("through", ["the deployment's client", "the public client"])
def test_what_mendari_s_own_code_raises_is_placed_through_either_client(
    monkeypatch: pytest.MonkeyPatch, failure: str, through: str
) -> None:
    """Beneath the table of what httpx raises: what Mendari's own connecting raises (the lead's
    I1). Every one reaches a provider as a `ProviderError` on the side the table gives it, through
    the deployment's client and through the one an organization's connection goes out by."""
    made, side, code = OWN_FAILURES[failure]

    def looked_up(host: str, port: int, seconds: float) -> list[str]:
        raise made()

    monkeypatch.setattr(http, "looked_up", looked_up)
    http.close_shared_client()
    client = None if through == "the deployment's client" else reach.public_client()
    try:
        with measuring() as run, pytest.raises(ProviderError) as failed:
            http.post_json(
                client, "https://live.example/decide", {}, headers={}, timeout_s=3,
                allowed=client is not None,
            )  # fmt: skip
    finally:
        http.close_shared_client()
    assert ((DEPLOYMENT if run.cut is not None else AGENT), failed.value.code) == (side, code)


@pytest.mark.parametrize("failure", list(OWN_FAILURES))
def test_an_address_being_set_whose_name_cannot_be_looked_up_now_is_a_503_not_a_bad_name(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Where a connection is set: a name this server could not look up now is no verdict on it
    (`LookupUnavailable`, a `503` to send again); a name that is not one is the address's
    (`invalid_endpoint`, said to the person who typed it)."""
    made = OWN_FAILURES[failure][0]

    def looked_up(host: str, port: int, seconds: float) -> list[str]:
        raise made()

    monkeypatch.setattr(http, "looked_up", looked_up)
    if failure == "a name that is not one":
        with pytest.raises(ProviderError) as refused:
            reach.check_public("https://live.example/decide")
        assert refused.value.code == "invalid_endpoint"
    else:
        with pytest.raises(LookupUnavailable):
            reach.check_public("https://live.example/decide")


def suppress_os(looked: Callable[..., Any], *args: Any) -> None:
    with suppress(OSError):
        looked(*args)


def suppress_lookup(check: Callable[..., Any], *args: Any) -> None:
    with suppress(LookupUnavailable, ProviderError):
        check(*args)


# -- names and addresses no request can be made to (re-check 4, R4-5, R4-6) ---------------------

# A host the system's resolver refuses to encode: `socket.getaddrinfo` raises `UnicodeError`, no
# `OSError`, before any question is asked (no network).
NOT_NAMES = {
    "a label of 64 characters": "a" * 64 + ".example.com",
    "an empty label": "agent..example.com",
}
# An address httpx cannot build a request for: a malformed punycode label, a port not a number.
NOT_ADDRESSES = {
    "a malformed punycode label": "https://xn--a.example.com/decide",
    "a port that is not a number": "https://agent.example.com:80a/decide",
}


@pytest.mark.parametrize("name", list(NOT_NAMES))
def test_a_name_the_resolver_cannot_encode_is_the_agent_s_and_refused_where_set(
    name: str,
) -> None:
    """R4-5. The lookup runs on a thread of its own, which kept only an `OSError`: a host the
    resolver refuses to encode raised `UnicodeError` there, the thread died, and the caller met
    an `assert`, a raw error out of the provider (a `500` for a live decision) and where an
    address is set. Every failure of a lookup reaches its caller now: a name that is not one,
    the agent's, as `EAI_NONAME` is, and refused in words where it is set."""
    url = f"https://{NOT_NAMES[name]}/decide"
    http.close_shared_client()
    try:
        for client in (None, reach.public_client()):
            with measuring() as run, pytest.raises(ProviderError) as failed:
                http.post_json(client, url, {}, headers={}, timeout_s=3, allowed=client is not None)
            assert (failed.value.code, run.cut) == ("provider_unavailable", None), client
    finally:
        http.close_shared_client()
    with pytest.raises(ProviderError) as refused:
        reach.check_public(url)
    assert refused.value.code == "invalid_endpoint"


@pytest.mark.parametrize("address", list(NOT_ADDRESSES))
def test_an_address_httpx_cannot_build_is_invalid_before_any_call_and_where_set(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4-6. httpx builds a request's URL as it sends it, and what it cannot build raised a raw
    error out of `post_json` (`httpx.InvalidURL`, no `HTTPError`; the `idna` package's own, as
    it decodes the host): a live decision was a `500`, not recorded. It is `invalid_endpoint`
    now, how the agent is set up here, before any call and with no run marked, and an address
    that is one is refused where it is set."""
    url = NOT_ADDRESSES[address]
    # Under a domain that resolves, publicly (the re-check's): never asked of the resolver here.
    monkeypatch.setattr(http, "looked_up", lambda host, port, seconds: [V4])
    for client in (None, reach.public_client()):
        with measuring() as run, pytest.raises(ProviderError) as failed:
            http.post_json(client, url, {}, headers={}, timeout_s=3, allowed=client is not None)
        assert (failed.value.code, run.cut) == ("invalid_endpoint", None), client
    with pytest.raises(ProviderError) as refused:
        reach.check_public(url)
    assert refused.value.code == "invalid_endpoint"
    with pytest.raises(httpx.InvalidURL):  # what httpx itself raises: no `HTTPError`
        httpx.URL("https://agent.example.com:80a/decide")
    assert not issubclass(httpx.InvalidURL, httpx.HTTPError)


def test_outbound_settings_that_build_no_client_are_the_deployment_s_through_either_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4-7. A CA bundle that cannot be read (`SSL_CERT_FILE` naming no file) stops a client
    being built. The deployment's client was built under a guard that places it as the
    deployment's own; the one an organization's connection is called with was built outside
    any, and raised a raw `FileNotFoundError`. Each is a call not made now, its run marked."""
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca.pem")
    http.close_shared_client()
    reach.close_public_client()
    try:
        with measuring() as run, pytest.raises(ProviderError) as failed:
            http.post_json(None, "https://agent.example.com/decide", {}, headers={}, timeout_s=3)
        assert failed.value.code == "unavailable" and isinstance(run.cut, OutboundFailed)
        with measuring() as run, pytest.raises(ProviderError) as failed:
            reach.public_client()
        assert failed.value.code == "unavailable" and isinstance(run.cut, OutboundFailed)
    finally:
        monkeypatch.delenv("SSL_CERT_FILE")
        http.close_shared_client()
        reach.close_public_client()


# -- what the shared clients carry from one call to the next (re-check 4, R4-8; n-b) ---------------


class Vendor(socketserver.ThreadingTCPServer):
    """A service on this machine that sets a session cookie in each answer, and keeps the
    `Cookie` header each request brought."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        outer = self
        self.cookies: list[str | None] = []

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                head = []
                while (line := self.rfile.readline()) not in (b"\r\n", b"\n", b""):
                    head.append(line.decode("latin-1"))
                fields = dict(h.split(":", 1) for h in head[1:] if ":" in h)
                fields = {k.strip().lower(): v.strip() for k, v in fields.items()}
                self.rfile.read(int(fields.get("content-length", "0")))
                outer.cookies.append(fields.get("cookie"))
                bearer = fields.get("authorization", "").removeprefix("Bearer ")
                body = b"{}"
                self.wfile.write(
                    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                    + f"set-cookie: session={bearer}; Path=/\r\n".encode()
                    + f"content-length: {len(body)}\r\nconnection: close\r\n\r\n".encode()
                    + body
                )

        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


@pytest.mark.parametrize("through", ["the deployment's client", "the public client"])
def test_the_shared_clients_keep_no_cookie_from_one_call_for_the_next(
    monkeypatch: pytest.MonkeyPatch, through: str
) -> None:
    """R4-8. Each shared client is one `httpx.Client` for the whole process, which keeps the
    cookies an answer sets and sends them back to that host: one organization's session at a
    vendor's service rode on another's call, beside its own bearer token. Neither keeps one
    now: the agent contract is a stateless call with a bearer token."""
    vendor = Vendor()
    port = vendor.server_address[1]
    monkeypatch.setattr(reach, "public_addresses", lambda host, port: ["127.0.0.1"])
    http.close_shared_client()
    reach.close_public_client()
    try:
        for org in ("organization-A", "organization-B"):
            client = None if through == "the deployment's client" else reach.public_client()
            host = "127.0.0.1" if client is None else "agent.test"  # no resolver is asked
            http.post_json(
                client, f"http://{host}:{port}/decide", {}, timeout_s=3,
                headers={"authorization": f"Bearer {org}"}, allowed=client is not None,
            )  # fmt: skip
    finally:
        vendor.shutdown()
        vendor.server_close()
        http.close_shared_client()
        reach.close_public_client()
    assert vendor.cookies == [None, None]


def test_a_client_that_is_not_budgeted_holds_an_attempt_to_its_timeout_whole() -> None:
    """n-b. A client that does not connect through `Budgeted` (one handed to a provider, as the
    tests' are) never began the attempt's clock at its connection, which it does not show: the
    clock began at the first piece of the answer, so a 1 s call whose service sent its headers
    0.7 s in and then a byte each 0.2 s ended after 1.7 s. Its clock is the request's whole now."""

    def serve(conn: socket.socket) -> None:
        with suppress(OSError):
            conn.recv(65536)
            time.sleep(0.7)
            conn.sendall(
                b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                b"transfer-encoding: chunked\r\n\r\n"
            )
            while True:
                conn.sendall(b"1\r\n \r\n")
                time.sleep(0.2)
        conn.close()

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)

    def accept() -> None:
        with suppress(OSError):
            while True:
                conn, _ = listener.accept()
                threading.Thread(target=serve, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    url = f"http://127.0.0.1:{listener.getsockname()[1]}/decide"
    try:
        with httpx.Client() as handed:
            began = time.monotonic()
            with pytest.raises(ProviderError) as failed:
                http.post_json(handed, url, {}, headers={}, timeout_s=1.0)
            took = time.monotonic() - began
    finally:
        listener.close()
    assert failed.value.code == "timeout"
    # Its timeout, not the headers' wait and its timeout after them.
    assert took < time_bound(1.5), took


def test_every_new_kind_of_cut_is_one_the_server_answers() -> None:
    """Each cause has the status, the reason and the words a refusal is made from."""
    for cause in (
        ConnectionsFull(),
        OutOfResources(),
        OutboundFailed(),
        AccountRefused("rate_limited", "LLM_API_KEY"),
        AccountRefused("credential_unavailable", "LLM_API_KEY"),
        AccountRefused("insufficient_credit", "LLM_API_KEY"),
        AccountRefused("unreadable"),
    ):
        refused = EvaluationCut(cause)
        assert refused.status == (429 if cause.reason == "rate_limited" else 503)
        assert refused.reason == cause.reason
        assert cause.advice[1:] in str(refused)  # its words, the first letter a capital
