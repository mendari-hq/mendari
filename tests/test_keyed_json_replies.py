# SPDX-License-Identifier: Apache-2.0
"""A lost JSON suffix can look like a normal EOF to the transport."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from mendari import retrying
from mendari.client import Answer, Client, ReleaseRefused
from mendari.client import _client as client_module
from mendari.server.sessions import cookie_name

BASE = "https://engine.example"
AGENT = "mendari-test/triage"
KEY = "synthetic-operation"


@pytest.fixture
def timer(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [5.0]
    monkeypatch.setattr(retrying, "_now", lambda: now[0])
    monkeypatch.setattr(client_module, "_monotonic", lambda: now[0])
    monkeypatch.setattr(retrying, "_pause", lambda _: pytest.fail("retry budget exhausted"))
    return now


@pytest.mark.parametrize("status", [200, 204])
def test_eof_must_arrive_within_the_call_budget_even_without_a_final_block(
    timer: list[float], status: int
) -> None:
    closed: list[bool] = []

    class Body(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            if status == 200:
                yield b'{"ok":true}'
            timer[0] += 1.25

        def close(self) -> None:
            closed.append(True)

    transport = httpx.MockTransport(lambda _: httpx.Response(status, stream=Body()))
    with (
        Client(BASE, transport=transport, deadline_s=1) as client,
        pytest.raises(httpx.ReadTimeout),
    ):
        if status == 204:
            client.lift("one")
        else:
            client.hold("a drill", agent_id=AGENT)
    assert closed == [True]


def test_fresh_action_judgments_share_the_initial_budget(timer: list[float]) -> None:
    keys: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotency-key"])
        if len(keys) == 1:
            timer[0] += 0.75
            return httpx.Response(
                200,
                json={
                    "disposition": "released",
                    "replay": {"unavailable": {"release": "not_replayed"}},
                },
                headers={"Idempotent-Replayed": "true"},
            )
        timer[0] += 0.80
        return httpx.Response(200, json={"disposition": "released", "check": "offline"})

    with (
        Client(BASE, transport=httpx.MockTransport(answer), deadline_s=1) as client,
        pytest.raises(httpx.ReadTimeout),
    ):
        client.ask_action(AGENT, "decision", "test", key=KEY)
    assert len(keys) == 2 and keys[0] == KEY != keys[1]


@pytest.mark.parametrize("status", [403, 409, 429, 503])
@pytest.mark.parametrize("delay", ["headers", "eof"])
def test_final_refusal_must_finish_within_the_original_deadline(
    timer: list[float], status: int, delay: str
) -> None:
    sends: list[int] = []
    closed: list[bool] = []

    class Body(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            yield b"try later"
            if delay == "eof":
                timer[0] += 1.25

        def close(self) -> None:
            closed.append(True)

    def refused(request: httpx.Request) -> httpx.Response:
        sends.append(status)
        if delay == "headers":
            timer[0] += 1.25
        return httpx.Response(status, stream=Body(), headers={"Retry-After": "20"})

    with (
        Client(BASE, transport=httpx.MockTransport(refused), deadline_s=1) as client,
        pytest.raises(httpx.ReadTimeout),
    ):
        client.start("action", decision_id="decision", key=KEY)
    assert sends == [status] and closed == [True]


@pytest.mark.parametrize("status", [403, 409, 429, 503])
@pytest.mark.parametrize("empty", [True, False])
def test_a_buffered_refusal_received_after_the_deadline_is_not_returned(
    timer: list[float], status: int, empty: bool
) -> None:
    sends = []

    def refused(request: httpx.Request) -> httpx.Response:
        sends.append(status)
        timer[0] += 1.25
        return httpx.Response(status, content=b"" if empty else b"refused")

    with (
        Client(BASE, transport=httpx.MockTransport(refused), deadline_s=1) as client,
        pytest.raises(httpx.ReadTimeout),
    ):
        client.start("action", decision_id="decision", key=KEY)
    assert sends == [status]


@pytest.mark.parametrize("streamed", [False, True])
def test_a_204_with_bytes_must_recover_an_empty_reply_with_the_original_key(
    streamed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys: list[str] = []
    monkeypatch.setattr(retrying, "_pause", lambda _: None)

    def answer(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotency-key"])
        if len(keys) == 1:
            bad = b'{"ok":true}'
            return httpx.Response(204, content=iter([bad]) if streamed else bad)
        return httpx.Response(204, headers={"Idempotent-Replayed": "true"})

    with Client(BASE, transport=httpx.MockTransport(answer), deadline_s=3) as client:
        found = client.lift("one", key=KEY)
    assert keys == [KEY, KEY] and found.replayed and found.content == b""


def test_a_terminal_non_json_error_stays_terminal(timer: list[float]) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=iter([b"not available"]))

    with Client(BASE, transport=httpx.MockTransport(answer), deadline_s=1) as client:
        refusal = client.start("action", decision_id="decision", key=KEY)
    assert refusal.status == 403 and refusal.content == b"not available"


@pytest.mark.parametrize("marker", ["header", "body"])
def test_an_explicit_historical_answer_is_never_executable(
    monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    item: dict[str, object] = {"id": "action", "disposition": "released", "check": "offline"}
    if marker == "body":
        item["replay"] = {}
    history = Answer(200, item, KEY, replayed=marker == "header")
    with Client(
        BASE, transport=httpx.MockTransport(lambda _: pytest.fail("unexpected send"))
    ) as client:
        monkeypatch.setattr(client, "ask_action", lambda *args: history)
        with pytest.raises(ReleaseRefused) as refused:
            client.run_action(
                {"id": "decision", "agent_id": AGENT},
                "test",
                lambda **kw: pytest.fail("effect"),
                arguments={},
            )
    assert refused.value.code == "replayed"


def test_a_one_try_runner_does_not_ask_again_when_the_first_answer_was_historical(
    timer: list[float],
) -> None:
    keys: list[str] = []

    def historical(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotency-key"])
        return httpx.Response(
            200, json={"disposition": "released"}, headers={"Idempotent-Replayed": "true"}
        )

    with (
        Client(BASE, transport=httpx.MockTransport(historical), deadline_s=0) as client,
        pytest.raises(ReleaseRefused) as refused,
    ):
        client.ask_action(AGENT, "decision", "test")
    assert refused.value.code == "replayed" and len(keys) == 1


@pytest.mark.parametrize("status", [200, 204, 503, None])
def test_zero_retry_budget_allows_one_bounded_try(timer: list[float], status: int | None) -> None:
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request.headers["idempotency-key"])
        timer[0] += 0.1
        if status is None:
            raise httpx.ReadTimeout("no answer", request=request)
        if status == 204:
            return httpx.Response(204)
        return httpx.Response(status, headers={"Retry-After": "0"}, json={"ok": True})

    with Client(BASE, transport=httpx.MockTransport(answer), deadline_s=0) as client:
        if status == 204:
            assert client.lift("one", key=KEY).status == 204
        elif status is None:
            with pytest.raises(httpx.ReadTimeout):
                client.hold("a drill", key=KEY)
        elif status == 503:
            response = client.start("action", decision_id="decision", key=KEY)
            assert response.status == 503
        else:
            assert client.hold("a drill", key=KEY).body == {"ok": True}
    assert requests == [KEY]


@pytest.mark.parametrize("operation", ["smart", "evaluation", "store", "connection"])
@pytest.mark.parametrize("suffix", [b'{"a":', b"", b"null", b"[]"])
def test_a_keyed_json_call_does_not_accept_an_incomplete_or_non_object_success(
    monkeypatch: pytest.MonkeyPatch, operation: str, suffix: bytes
) -> None:
    seen: list[tuple[str, bytes]] = []
    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers["idempotency-key"], request.content))
        if len(seen) == 1:
            reply = httpx.Response(200, content=iter([suffix]))
            assert "content-length" not in reply.headers
            return reply
        return httpx.Response(200, json={"ok": True}, headers={"Idempotent-Replayed": "true"})

    with Client(
        BASE,
        transport=httpx.MockTransport(answer),
        session_cookie="__Host-mendari_session=" + "x" * 32 if operation == "store" else None,
        organization="synthetic" if operation == "store" else None,
    ) as client:
        if operation == "smart":
            result = client.smart_decide(
                AGENT,
                "Communication/1",
                launch_cookie="__Host-mendari_smart=" + "x" * 32,
                launch_id="1" * 16,
                key=KEY,
            )
        elif operation == "evaluation":
            result = client.evaluate(AGENT, "small", key=KEY)
        elif operation == "store":
            result = client.add_store_key("synthetic", key=KEY)
        else:
            result = client.set_connection(AGENT, "https://agent.example", key=KEY)
    assert len(seen) == 2 and seen[0] == seen[1] and seen[0][0] == KEY
    assert result.replayed and result.body == {"ok": True}


def test_a_missing_json_suffix_exhausts_the_callers_deadline(
    timer: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the test's own clock, which only the pauses move: a slow machine cannot end the
    deadline while an answer is read, which is another error (`ReadTimeout`)."""
    began = timer[0]
    sent: list[float] = []

    def missing(request: httpx.Request) -> httpx.Response:
        sent.append(timer[0] - began)
        return httpx.Response(200, content=iter([b'{"a":']))

    def wait(seconds: float) -> None:
        timer[0] += seconds

    monkeypatch.setattr(retrying, "_pause", wait)
    with (
        Client(BASE, transport=httpx.MockTransport(missing), deadline_s=5) as client,
        pytest.raises(httpx.RemoteProtocolError, match="not a complete JSON object"),
    ):
        client.set_connection(AGENT, "https://agent.example", key=KEY)
    assert len(sent) > 1 and sent[-1] <= 5  # asked again, and never past the deadline


def test_an_empty_204_is_a_complete_success() -> None:
    transport = retrying.Retrying(httpx.MockTransport(lambda r: httpx.Response(204)))
    with httpx.Client(transport=transport) as client:
        result = client.request(
            "DELETE",
            BASE,
            headers={"Idempotency-Key": KEY},
            extensions={retrying.READ_KEYED_BYTES: 1024},
        )
        assert result.status_code == 204 and result.content == b""


@pytest.mark.parametrize("host", ["mendari", "clinic.localhost", "example.org", "[::1]"])
def test_https_cookie_names_match_the_host_rule_for_sessions_and_launches(host: str) -> None:
    url = "https://" + host
    seen: list[str] = []

    def synthetic(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["cookie"])
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(synthetic)

    def issued(kind: str) -> str:
        return cookie_name("mendari_" + kind, httpx.URL(url).host) + "=" + "x" * 32

    with Client(
        url, session_cookie=issued("session"), organization="test", transport=transport
    ) as client:
        client.add_store_key("sample", key=KEY)
    with Client(url, transport=transport) as client:
        client.smart_decide(
            AGENT, "Communication/1", launch_cookie=issued("smart"), launch_id="0" * 16, key=KEY
        )
    assert seen == [issued("session"), issued("smart")]


@pytest.mark.parametrize("host", ["mendari", "clinic.localhost"])
def test_plain_cookie_names_do_not_permit_http_on_additional_hosts(host: str) -> None:
    with pytest.raises(ValueError):
        Client("http://" + host, session_cookie="mendari_session=" + "x" * 32, organization="test")
