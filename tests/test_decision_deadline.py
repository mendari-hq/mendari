# SPDX-License-Identifier: Apache-2.0
"""One wall-clock deadline across a decision's remote calls (LP-16b, `providers/deadline.py`).

Past it a remote call is not made, before any credential is fetched or any budget charged; a
call under way waits at most what remains of it; either is the provider error `timeout`, so the
decision is held for a person. Local providers always answer: a possible emergency is still
flagged, and what an agent decides offline never changes. A live agent service, the LLM and Vercel
Connect answer here through `httpx.MockTransport`s: nothing leaves the machine.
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
from typing import Any

import httpcore
import httpx
import pytest

from mendari import Agent, Decision, load_agent
from mendari.core import decision as decision_module
from mendari.core import patterns
from mendari.core.decision import CallBudget, DecisionResult
from mendari.core.spec import Outcome, Priority
from mendari.errors import MendariError, ProviderError
from mendari.evals.behaviour_tests import load_cases
from mendari.parallel import parallel_map
from mendari.providers import deadline, http, pace, reach
from mendari.providers.agent import AgentProvider
from mendari.providers.llm import LlmProvider
from mendari.server.app import create_app
from mendari.settings import decision_deadline_s
from tests.conftest import FIXTURE_AGENTS, message
from tests.support.engine import pulled, sorter
from tests.support.timing import time_bound
from tests.test_account_pace import Clock

URL = "https://remote.test/v1"
# A deadline that has passed before the first remote call (0, not a tiny positive number, so a
# coarse clock cannot leave it in the future).
EXPIRED = 0.0
SETTING = "MENDARI_DECISION_DEADLINE_S"
# Every question of the triage fixture, both of whose slots time out.
TIMED_OUT = {"destination": "timeout", "urgency": "timeout", "abusive": "timeout"}


def distribution(labels: list[str], chosen: str) -> dict[str, float]:
    rest = [label for label in labels if label != chosen]
    return {chosen: 0.97, **{label: 0.03 / len(rest) for label in rest}}


class Remote:
    """A live agent service (`MENDARI_AGENT_URL`) and an LLM behind mock transports. `calls`
    lists each call made, in order; `delay` says how long a call waits before it answers (by
    provider type and request text); `labels` is what each question is answered, with
    confidence 0.97."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.labels = {
            "destination": "nurse",
            "urgency": "no",
            "abusive": "no",
            "topic": "other",
            "upset": "no",
        }
        self.delay: Callable[[str, str], float] = lambda kind, text: 0.0

    def answer(self, kind: str, request: httpx.Request) -> httpx.Response:
        self.calls.append(kind)
        time.sleep(self.delay(kind, request.content.decode()))
        body = json.loads(request.content)
        if kind == "agent":
            answers = {
                question["key"]: {"value": self.labels[question["key"]], "confidence": 0.97}
                for question in body["questions"]
            }
            return httpx.Response(
                200,
                json={"model": "agent-test-model", "service_version": "2.0.0", "answers": answers},
            )
        schema = body["response_format"]["json_schema"]["schema"]["properties"]
        content = {
            key: distribution(list(question["properties"]), self.labels[key])
            for key, question in schema.items()
        }
        choice = {"finish_reason": "stop", "message": {"content": json.dumps(content)}}
        usage = {"prompt_tokens": 10, "completion_tokens": 5}
        return httpx.Response(200, json={"choices": [choice], "usage": usage})


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> Remote:
    """A live agent service and the LLM set up, every client of theirs answering through
    `Remote`."""
    monkeypatch.setenv("MENDARI_AGENT_URL", "https://agent.test/v1/decide")
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-120b")  # no built-in default model (LP-10c-ii)
    fake = Remote()
    agent_init, llm_init = AgentProvider.__init__, LlmProvider.__init__

    def client(kind: str) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(lambda r: fake.answer(kind, r)))

    def agent(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        agent_init(self, *args, **{**kwargs, "client": client("agent")})

    def llm(self: LlmProvider, *args: Any, **kwargs: Any) -> None:
        llm_init(self, *args, **{**kwargs, "client": client("llm")})

    monkeypatch.setattr(AgentProvider, "__init__", agent)
    monkeypatch.setattr(LlmProvider, "__init__", llm)
    return fake


class Counted(CallBudget):
    """A budget that records each charge, with no store and no limit."""

    def __init__(self) -> None:
        super().__init__(None, {})  # type: ignore[arg-type]
        self.acquired: list[str] = []

    def acquire(self, provider_type: str) -> None:
        self.acquired.append(provider_type)


def mock_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


# -- the decision ------------------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """The deadlines' clock, the test's own: no time passes but what a call here takes of it, so
    a machine's own slowness spends none of a deadline."""
    made = Clock()
    monkeypatch.setattr(deadline, "_now", made)
    return made


def test_a_remote_call_after_the_deadline_is_not_made_and_uses_no_budget(
    remote: Remote, triage_agent: Agent, clock: Clock
) -> None:
    """The agent service, asked for the router (the triage fixture's first slot), answers after
    the whole deadline, so its answer is cut too; the screen's LLM call would start after it, so
    it is not made, and nothing is charged for it."""

    def after_the_deadline(kind: str, text: str) -> float:
        clock.sleep(2.5 if kind == "agent" else 0.0)
        return 0.0

    remote.delay = after_the_deadline
    budget = Counted()
    decision = Decision(
        triage_agent,
        providers={"router": "agent", "screen": "llm"},
        budget=budget,
        deadline_s=2.0,
    )
    result = decision.decide(message("A rash on my arm since Tuesday."))
    assert remote.calls == ["agent"]
    assert budget.acquired == ["agent"]
    assert result.errors == TIMED_OUT
    assert result.outcome is Outcome.ABSTAIN  # no answer for the primary: a person decides


def test_local_providers_answer_after_the_deadline(remote: Remote, triage_agent: Agent) -> None:
    """The deadline only ever fails remote calls: the screen's keyword rules still read the
    message while the router's agent service is never called, so the possible-emergency rule
    still sends it to a nurse now."""
    decision = Decision(triage_agent, providers={"router": "agent"}, deadline_s=EXPIRED)
    result = decision.decide(message("I have had chest pain since this morning."))
    assert remote.calls == []
    assert result.errors == {"destination": "timeout"}
    assert result.answers["urgency"].label == "yes"
    assert result.answers["urgency"].provider.type == "rules"  # local: answered
    assert (result.rule, result.outcome, result.priority, result.recommendation) == (
        "possible-emergency",
        Outcome.HUMAN_REVIEW,
        Priority.STAT,
        "nurse",
    )


def test_a_deadline_never_automates(remote: Remote, triage_agent: Agent) -> None:
    """A case that automates with the agent service's answers in time is held for a person once
    the deadline has passed, with `timeout` recorded."""
    remote.labels["destination"] = "pharmacy"
    providers = {"router": "agent", "screen": "agent"}
    case = message("Can you refill my lisinopril prescription? I have two days left.")
    in_time = Decision(triage_agent, providers=providers, deadline_s=30).decide(case)
    assert in_time.outcome is Outcome.AUTO and in_time.errors == {}
    assert remote.calls == ["agent", "agent"]  # one call for each slot
    late = Decision(triage_agent, providers=providers, deadline_s=EXPIRED).decide(case)
    assert remote.calls == ["agent", "agent"]  # no call past the deadline
    assert late.outcome in (Outcome.HUMAN_REVIEW, Outcome.ABSTAIN)
    assert late.errors == TIMED_OUT


def test_the_deadline_belongs_to_one_decision(
    remote: Remote, triage_agent: Agent, clock: Clock
) -> None:
    """One Decision serves every thread, as on the server. The slow decision's deadline passes
    during its agent call, so that answer is cut and its LLM call is not made; the quick one
    starts after that deadline, during that call, and keeps its own."""
    passed, quick_done = threading.Event(), threading.Event()

    def slow_call(kind: str, text: str) -> float:
        if kind == "agent" and "slow" in text:
            clock.sleep(2.2)  # past the slow decision's deadline, and its call is not over
            passed.set()
            assert quick_done.wait(60), "the quick decision never ended"
        return 0.0

    remote.delay = slow_call
    providers = {"router": "agent", "screen": "llm"}
    shared = Decision(triage_agent, providers=providers, deadline_s=2.0)

    def decide(text: str) -> DecisionResult:
        if not text.startswith("quick"):
            return shared.decide(message(text))
        try:
            assert passed.wait(60), "the slow decision never made its call"
            return shared.decide(message(text))
        finally:
            quick_done.set()

    slow, quick = parallel_map(decide, ["slow: a rash on my arm", "quick: a rash on my arm"], 2)
    assert slow.errors == TIMED_OUT
    assert quick.errors == {} and quick.answers["destination"].label == "nurse"
    assert sorted(remote.calls) == ["agent", "agent", "llm"]
    assert deadline.remaining() is None  # none outside a decision


def test_reference_decisions_never_see_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every agent of the test fixtures' folder, on its default providers (local, or canned
    answers while no agent service is set), decides each of its behaviour tests exactly as
    before, with a deadline that passed before it started."""
    monkeypatch.delenv(SETTING, raising=False)
    agents = [
        load_agent(root)
        for root in sorted(FIXTURE_AGENTS.iterdir())
        if (root / "agent.yaml").exists()
    ]
    assert agents

    def comparable(result: DecisionResult) -> dict[str, Any]:
        shown = result.to_dict()
        return {k: v for k, v in shown.items() if k not in ("id", "created_at", "latency_ms")}

    for agent in agents:
        default, expired = Decision(agent), Decision(agent, deadline_s=EXPIRED)
        assert default.deadline_s == 120
        for case in load_cases(agent):
            assert comparable(expired.decide(case["input"])) == comparable(
                default.decide(case["input"])
            ), (agent.id, case.get("name"))


def test_the_cpu_budget_is_not_the_deadline(
    remote: Remote, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The patterns of an agent the deployment does not own share a budget of CPU time
    (`core/patterns.py`); waiting for a remote slot asked before its rules costs it nothing, and
    a passed deadline leaves it untouched."""

    def llm_first(manifest: dict[str, Any]) -> None:
        manifest["questions"]["upset"] = {
            "type": "boolean",
            "instructions": "Does the message sound upset?",
            "criteria": {"yes": "It does.", "no": "It does not."},
        }
        screen = {
            "answers": ["upset"],
            "use": "llm",
            "variants": {"llm": {"type": "llm", "state_fields": ["message"]}},
        }
        manifest["providers"] = {"screen": screen, **manifest["providers"]}  # asked first

    agent = pulled(sorter(tmp_path, manifest=llm_first))
    assert agent.bounded
    monkeypatch.setattr(decision_module, "time_budget", lambda: patterns.time_budget(0.2))
    remote.delay = lambda kind, text: 0.5  # waited for, longer than the budget
    case = {"message": "A question about my bill"}

    waited = Decision(agent, deadline_s=30).decide(case)
    assert remote.calls == ["llm"]
    assert waited.errors == {}  # no `time_budget`: the rules ran after the wait
    assert waited.answers["topic"].label == "billing"

    late = Decision(agent, deadline_s=EXPIRED).decide(case)
    assert remote.calls == ["llm"]
    assert late.errors == {"upset": "timeout"}
    assert late.answers["topic"].label == "billing"


# -- one clock -----------------------------------------------------------------------------------


def clock_imports(module: Any) -> list[tuple[str, str | None]]:
    """Each name `module` imports from `time`, with the name it is held under, anywhere in its
    source: `("time", None)` for the module itself."""
    found: list[tuple[str, str | None]] = []
    for node in ast.walk(ast.parse(Path(module.__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [("time", name.asname) for name in node.names if name.name == "time"]
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            found += [(name.name, name.asname) for name in node.names]
    return found


def clock_reads(module: Any) -> list[tuple[str, str]]:
    """Each use of the engine's clock in `module`'s source: the function that holds it, and what
    it reads there (`("_now", "clock.monotonic")`)."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    found = []
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(function):
                if isinstance(node, ast.Attribute) and ast.unparse(node.value) == "clock":
                    found.append((function.name, ast.unparse(node)))
    names = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "clock"]
    assert len(names) == len(found), "the clock is used outside a function, or passed whole"
    return found


def test_the_deadlines_clock_has_one_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every deadline is read on one clock, which `providers/deadline.py` holds under one name,
    `_now`, and every other module reads it through `deadline.now()`. `_now` asks the engine's
    clock when it is called (`clock.monotonic()`), not when the module is imported: whatever
    moves that clock moves the deadlines with every other reader, `clock.override` and a test
    that replaces `clock.monotonic` alike. Bound at import, `_now` kept the function it was
    given, and a test that replaced the clock's moved every reader but the deadlines (the
    review of wave E2's first phase, F12). The module holds no other way to the time: it does
    not import `time`, and `_now` is its one use of the clock. A test that replaces another
    name fails where it patches instead of moving nothing. One moved nothing while the module
    held both: it replaced the module's `time`, the deadline it meant to move was read on the
    real clock through `_now`, and its linked reads never met it
    (`tests/test_epic_data_fit.py`, the suite's one failure at `24423170`). What waits on the
    deadlines' behalf, a run's pace on its model account (`providers/pace.py`), holds one name
    the same way, for its sleep, and reads the time on the deadlines' clock only."""
    from datetime import UTC, datetime

    from mendari.core import clock

    assert clock_imports(deadline) == [] and not hasattr(deadline, "time")
    assert clock_reads(deadline) == [("_now", "clock.monotonic")]
    assert clock_imports(pace) == [("sleep", "_sleep")]
    assert pace._sleep is time.sleep and not hasattr(pace, "time")
    assert clock_reads(pace) == []
    real = time.monotonic
    with deadline.decision_deadline(5):
        left = deadline.remaining()
        assert left is not None and 4 < left <= 5
        with clock.override(utc=lambda: datetime.now(UTC), monotonic=lambda: real() + 7):
            assert deadline.past() and deadline.now() == pytest.approx(real() + 7, abs=1)
        assert not deadline.past()
        with monkeypatch.context() as patched:  # the clock's own function, replaced
            patched.setattr(clock, "monotonic", lambda: real() + 7)
            assert deadline.past() and deadline.now() == pytest.approx(real() + 7, abs=1)
        assert not deadline.past()
        monkeypatch.setattr(deadline, "_now", lambda: real() + 7)  # seven seconds on
        assert deadline.past() and deadline.now() == pytest.approx(real() + 7, abs=1)


# -- HTTP --------------------------------------------------------------------------------------


def test_post_json_clamps_its_timeout_to_what_remains() -> None:
    seen: list[dict[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={})

    client = mock_client(handler)
    http.post_json(client, URL, {}, headers={}, timeout_s=30)
    with deadline.decision_deadline(5):
        http.post_json(client, URL, {}, headers={}, timeout_s=30)
        http.post_json(client, URL, {}, headers={}, timeout_s=2)
    # Connect, read and write; a pooled connection is never waited for (ADR-0029, point 4: each
    # pool holds one for every call the process may make at once), so its own wait is none.
    steps = [{k: v for k, v in timeout.items() if k != "pool"} for timeout in seen]
    assert {timeout["pool"] for timeout in seen} == {0.0}
    assert set(steps[0].values()) == {30}  # outside a decision, as before
    assert all(0 < step <= 5 for step in steps[1].values())
    assert set(steps[2].values()) == {2}
    with deadline.decision_deadline(EXPIRED), pytest.raises(ProviderError) as error:
        http.post_json(client, URL, {}, headers={}, timeout_s=30)
    assert error.value.code == "timeout" and len(seen) == 3  # no request


def test_no_retry_is_waited_past_the_deadline(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(http, "_sleep", waits.append)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, headers={"retry-after": "2"})  # http.MAX_RETRY_WAIT_S

    client = mock_client(handler)
    with deadline.decision_deadline(1.5), pytest.raises(ProviderError) as error:
        http.post_json(client, URL, {}, headers={}, timeout_s=5, retries=1)
    assert error.value.code == "rate_limited"
    assert waits == [] and len(calls) == 1
    # With time left, or outside a decision, a short Retry-After is waited out, as before.
    with deadline.decision_deadline(30), pytest.raises(ProviderError):
        http.post_json(client, URL, {}, headers={}, timeout_s=5, retries=1)
    assert waits == [2.0] and len(calls) == 3


@pytest.mark.parametrize(
    "retry_after",
    [
        "Mon, 01 Jan 99999999999999999999 00:00:00 GMT",  # a year past any date
        "Mon, 01 Jan 2020 00:00:00 +99999999999999999999",  # an offset past any
        "Mon, 99999999999999999999 Jan 2020 00:00:00 GMT",
        "not a date",
    ],
)
def test_a_retry_after_that_cannot_be_read_is_as_if_absent(
    retry_after: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `Retry-After` that is not a number of seconds nor a date Python can hold is no wait the
    server asked for: the retry waits the usual backoff, and a refusal is the provider error
    the status says (`rate_limited`), never a raw error, with or without a retry left."""
    waits: list[float] = []
    monkeypatch.setattr(http, "_sleep", waits.append)
    client = mock_client(lambda request: httpx.Response(429, headers={"retry-after": retry_after}))
    for retries in (0, 1):
        with pytest.raises(ProviderError) as error:
            http.post_json(client, URL, {}, headers={}, timeout_s=5, retries=retries)
        assert error.value.code == "rate_limited"
    assert waits == [http.BACKOFF_S]


class Dripping(httpx.SyncByteStream):
    """An answer that arrives a byte every 50 ms, for 5 s."""

    def __iter__(self) -> Iterator[bytes]:
        for _ in range(100):
            time.sleep(0.05)
            yield b" "


def test_a_slow_response_stops_at_the_deadline() -> None:
    client = mock_client(lambda request: httpx.Response(200, stream=Dripping()))
    started = time.monotonic()
    with deadline.decision_deadline(0.3), pytest.raises(ProviderError) as error:
        http.post_json(client, URL, {}, headers={}, timeout_s=5)
    took = time.monotonic() - started
    assert error.value.code == "timeout"
    assert took < time_bound(2.5)  # the deadline, one chunk, and room for a busy runner; not 5 s


def test_a_slow_response_stops_at_its_own_timeout_outside_a_decision() -> None:
    """httpx's timeout is per read, so an answer that drips a byte inside each wait held the
    caller (a calibration, `mendari calibrate`) for as long as the server liked: each attempt
    now ends at its timeout, whole."""
    client = mock_client(lambda request: httpx.Response(200, stream=Dripping()))
    started = time.monotonic()
    with pytest.raises(ProviderError) as error:
        http.post_json(client, URL, {}, headers={}, timeout_s=0.3)
    took = time.monotonic() - started
    assert error.value.code == "timeout"
    assert took < time_bound(2.5)  # the timeout, one chunk, and room for a busy runner; not 5 s


# Each wait of `pausing`: under the one second an attempt below has, so that no single step of
# it times out on its own.
PAUSE = 0.9


@contextmanager
def pausing(port: list[int]) -> Iterator[None]:
    """A server on this machine, on a raw socket, that waits `PAUSE` before its answer's
    headers and again before its body: each wait inside one step's timeout. Its port is put in
    `port`. On leaving, its waits end, its sockets close and its thread is joined."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(10)  # a client that never comes cannot keep the thread
    port.append(listener.getsockname()[1])
    stop = threading.Event()

    def serve() -> None:
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        with connection:
            try:
                connection.recv(65_536)
                head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                if not stop.wait(PAUSE):
                    connection.sendall(head + b"Content-Length: 2\r\n\r\n")
                if not stop.wait(PAUSE):
                    connection.sendall(b"{}")
            except OSError:  # the client hung up, as it should once its time is up
                pass

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
        listener.close()


@pytest.mark.parametrize(
    ("client", "in_decision"),
    [("shared", True), ("shared", False), ("public", True)],
)
def test_an_attempt_ends_at_its_time_whatever_the_server_waits_before_each_part(
    client: str, in_decision: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """httpx bounds each step of a request by its timeout on its own (connecting, each write,
    each read): a server that waits a little inside each, before its headers and again before
    its body, held an attempt for two timeouts, so a decision's deadline let it run past the
    platform's limit, before the audit is written. Through the clients Mendari calls with (the
    deployment's shared one, and the one an organization's connection is called through), on a
    real socket, an attempt ends at its time, whole: the deadline's in a decision, its own
    timeout outside one. Nothing is left open.

    What each read of the socket may wait is what is held here, not how long the attempt took:
    the server's first wait takes `PAUSE` of the attempt's second, so the read of the body is
    given the tenth of it that is left, where a read with a timeout of its own was given the
    whole second again. A machine's slowness leaves that read less, never more."""
    given: list[float | None] = []
    connect = httpcore.SyncBackend.connect_tcp

    def connected(self: httpcore.SyncBackend, *args: Any, **kwargs: Any) -> Any:
        stream = connect(self, *args, **kwargs)
        read = stream.read

        def kept(max_bytes: int, timeout: float | None = None) -> bytes:
            given.append(timeout)
            return read(max_bytes, timeout)

        monkeypatch.setattr(stream, "read", kept)
        return stream

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connected)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    http.close_shared_client()  # built afresh, with no proxy
    port: list[int] = []
    session: httpx.Client | None = None
    host = "127.0.0.1"
    if client == "public":
        # The connection's name looks up to this machine, which the test lets pass as public.
        monkeypatch.setattr(reach, "resolve", lambda name, at: ["127.0.0.1"])
        monkeypatch.setattr(reach, "is_public", lambda address: True)
        monkeypatch.setattr(reach, "_CLIENT", None)
        session, host = reach.public_client(), "agents.example.org"
    threads = threading.active_count()
    try:
        with pausing(port):
            url = f"http://{host}:{port[0]}/v1"
            with pytest.raises(ProviderError) as error:
                if in_decision:
                    with deadline.decision_deadline(1.0):
                        http.post_json(session, url, {}, headers={}, timeout_s=15)
                else:
                    http.post_json(session, url, {}, headers={}, timeout_s=1.0)
    finally:
        if session is not None:
            session.close()
        http.close_shared_client()
    assert error.value.code == "timeout"
    assert given and all(wait is not None for wait in given), given
    first, *later = given
    assert first is not None and first <= 1.0, given
    assert all(wait is not None and wait <= 1.0 - PAUSE + 0.01 for wait in later), given
    assert threading.active_count() == threads


# -- the setting -------------------------------------------------------------------------------


# Too short, too long, not a number, not whole, and digits `int` reads or refuses that are not
# ASCII (full-width 120, a superscript 2).
NOT_ASCII = ["".join(map(chr, (0xFF11, 0xFF12, 0xFF10))), chr(0xB2)]
REFUSED = ["5", "9", "271", "300", "abc", "60s", "1.5", "-20", *NOT_ASCII]


@pytest.mark.parametrize("value", REFUSED)
def test_the_deadline_setting_is_validated(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SETTING, value)
    with pytest.raises(MendariError, match=f"{SETTING} must be a whole number of seconds, 10 to"):
        decision_deadline_s()


def test_a_bad_deadline_setting_stops_the_server_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SETTING, "300")
    with pytest.raises(MendariError, match=SETTING):
        create_app(db_path=tmp_path / "a.db")
    assert not (tmp_path / "a.db").exists()  # before anything is opened


def test_the_deadline_setting_is_120_seconds_unless_set(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(SETTING, raising=False)
    assert decision_deadline_s() == 120 and Decision(triage_agent).deadline_s == 120
    for value in ("10", "270", " 60 "):
        monkeypatch.setenv(SETTING, value)
        assert decision_deadline_s() == int(value)
    assert Decision(triage_agent).deadline_s == 60
    assert Decision(triage_agent, deadline_s=5).deadline_s == 5  # a caller's own, e.g. a test
