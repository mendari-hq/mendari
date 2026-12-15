# SPDX-License-Identifier: Apache-2.0
"""ADR-0032. The deployment may opt in for served caller decisions only."""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import Agent, AuditStore, CallBudget, Decision, settings
from mendari.core import telemetry, tenancy
from mendari.errors import MendariError
from mendari.providers import availability, http, upstream
from mendari.providers.availability import CircuitTable, Window
from mendari.providers.base import Metered, measuring
from mendari.providers.draws import Dispatcher
from mendari.server import app as server
from mendari.server.serving import Serving
from mendari.server.shared import DECIDES, NOT_CALLERS
from tests.support.confidence_agents import AGENT_URL, REFILL, answer
from tests.support.otel_capture import Capture
from tests.test_capacity import MODEL_WORK
from tests.test_provider_adapter_trial import Watched, configured
from tests.test_provider_availability import Body, Time
from tests.test_provider_circuits import tick as tick

SWITCH = "MENDARI_PROVIDER_BREAKER"
DECIDE = "/api/agents/clinic/agent/decide"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*args: Any, **kwargs: Any) -> None:
        pytest.fail("only in-process requests are allowed")

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)


def test_only_a_deployment_can_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not settings.provider_breaker() and settings.provider_draw_width() == 1
    for value in ("", "off", " OFF ", "on", "ON"):
        monkeypatch.setenv(SWITCH, value)
        assert settings.provider_breaker() is (value.lower() == "on")
        assert settings.provider_draw_width() == 1
    for value in ("1", "yes", "on,off", "invalid-private-value"):
        monkeypatch.setenv(SWITCH, value)
        with pytest.raises(MendariError, match=f"^{SWITCH} is on or off$"):
            server.create_app(db_path=tmp_path / "refused.db")
    assert not (tmp_path / "refused.db").exists()


@pytest.fixture
def observed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[CircuitTable, str, Window]]:
    """Which real decision windows were entered, including those with no provider calls."""
    seen: list[tuple[CircuitTable, str, Window]] = []
    original = CircuitTable.decision

    @contextmanager
    def record(table: CircuitTable, identifier: str) -> Iterator[Window]:
        with original(table, identifier) as window:
            seen.append((table, identifier, window))
            yield window

    monkeypatch.setattr(CircuitTable, "decision", record)
    return seen


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[Serving]:
    instances: list[Serving] = []
    original = server.start_serving

    def capture(**kwargs: Any) -> Serving:
        result = original(**kwargs)
        instances.append(result)
        return result

    monkeypatch.setattr(server, "start_serving", capture)
    return instances


@pytest.mark.parametrize("width", ["1", "2"])
def test_apps_own_their_history_and_replays_do_not_observe_or_send(
    tmp_path: Path,
    tick: Time,
    monkeypatch: pytest.MonkeyPatch,
    observed: list[tuple[CircuitTable, str, Window]],
    served: list[Serving],
    width: str,
) -> None:
    built = configured(tmp_path)
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=20")
    monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", width)
    sent: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["idempotency-key"])
        if len(sent) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    def start(name: str) -> TestClient:
        return TestClient(
            server.create_app(
                db_path=tmp_path / f"{name}.db",
                agents_paths=[built.root.parent],
                budget_limits={"agent": 30},
            )
        )

    with httpx.Client(transport=httpx.MockTransport(fake)) as remote:
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        plain = start("plain")
        monkeypatch.setenv(SWITCH, "on")
        with plain, start("one") as one, start("two") as two:
            # All three policies were fixed at startup.
            monkeypatch.setenv(SWITCH, "off")
            for i in range(3):
                headers = {"Idempotency-Key": f"controlled-decision-{i}"}
                response = one.post(DECIDE, json=REFILL, headers=headers)
                assert response.status_code == 200
                assert set(response.json()["errors"].values()) == {"timeout"}
                identifier = response.json()["id"]
                assert sorted(sent[-2:]) == sorted(
                    upstream.derive(identifier, "reader", "answer", n, 0) for n in (0, 1)
                )
                again = one.post(DECIDE, json=REFILL, headers=headers)
                assert again.headers["idempotent-replayed"] == "true"
                assert len(observed) == i + 1 and observed[i][1] == identifier
                assert observed[i][2].events == ({"open": 1} if i == 2 else {})
            assert len(sent) == 6 and len({id(item[0]) for item in observed}) == 1
            barred = one.post(DECIDE, json=REFILL)
            assert set(barred.json()["errors"].values()) == {"provider_unavailable"}
            assert observed[-1][2].events == {"refused": 1} and len(sent) == 6
            assert not plain.post(DECIDE, json=REFILL).json()["errors"]
            assert not one.post(DECIDE + "?shadow=1", json=REFILL).json()["errors"]
            # Even directly borrowing the installed Decision outside its route is excluded.
            assert served[1].built[built.id](REFILL).usage["agent"].calls == 2
            assert len(observed) == 4 and len(sent) == 12
            assert not two.post(DECIDE, json=REFILL).json()["errors"]
            assert len(observed) == 5 and observed[4][0] is not observed[0][0]
            tick.wait(10)
            assert one.post(DECIDE, json=REFILL).json()["outcome"] != "AUTO"
            assert observed[-1][2].events == {"probe": 1, "close": 1}
            assert len(sent) == 15 and one.app.state.model_work.held() == 0  # type: ignore[attr-defined]
    with AuditStore(tmp_path / "one.db") as audit:
        assert audit.usage("agent") == 11
        assert audit.org_usage("default")["decisions"] == 7
        assert sum(row["calls"] for row in audit.usage_ledger()) == 11
        assert audit.verify(notes=True)["ok"]


@pytest.mark.parametrize("width", ["1", "2"])
def test_a_local_header_refusal_leaves_the_next_probe_available(
    tmp_path: Path,
    tick: Time,
    monkeypatch: pytest.MonkeyPatch,
    observed: list[tuple[CircuitTable, str, Window]],
    width: str,
) -> None:
    from mendari.providers.agent import TOKEN_ENV

    built = configured(tmp_path)
    path = tmp_path / "trial.db"
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", width)
    monkeypatch.setenv(SWITCH, "on")
    sends = 0

    def fake(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        sends += 1
        if sends <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as remote:
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        app = server.create_app(
            db_path=path, agents_paths=[built.root.parent], budget_limits={"agent": 20}
        )
        with TestClient(app) as client:
            for _ in range(3):
                assert set(client.post(DECIDE, json=REFILL).json()["errors"].values()) == {
                    "timeout"
                }
            assert observed[-1][2].events == {"open": 1}
            tick.wait(10)
            with monkeypatch.context() as local:
                local.setenv(TOKEN_ENV, "not a header")
                assert client.post(DECIDE, json=REFILL).json()["errors"]
            assert sends == 6 and observed[-1][2].events == {"probe": 1}
            # Retry immediately. Only one draw may probe even at width two.
            assert client.post(DECIDE, json=REFILL).status_code == 200
            assert sends == 7 and observed[-1][2].events == {"probe": 1, "close": 1}
    with AuditStore(path) as store:
        # The local refusal retains historical budget and ledger accounting.
        assert store.usage("agent") == sum(row["calls"] for row in store.usage_ledger()) == 8
        assert store.verify()["ok"]


@pytest.mark.parametrize("excluded", ["default", "shadow", "status", "evaluation", "connection"])
def test_no_table_or_helper_access_outside_an_eligible_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, excluded: str
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("excluded work touched a serving control")

    if excluded == "default":
        monkeypatch.setattr(CircuitTable, "__init__", forbidden)
    else:
        monkeypatch.setenv(SWITCH, "on")
        monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", "2")
    monkeypatch.setattr(CircuitTable, "decision", forbidden)
    monkeypatch.setattr(Dispatcher, "pair", forbidden)
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    if excluded == "status":
        monkeypatch.setenv("MENDARI_STATUS_ORG", "default")
    built = configured(tmp_path)
    sent = []

    def fake(request: httpx.Request) -> httpx.Response:
        assert availability.observing() is None
        sent.append(request.url)
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as remote:
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        if excluded in {"evaluation", "connection"}:
            # The connection check borrows a leaf, and even a non-waiting run is excluded.
            with measuring(waits=excluded == "evaluation"):
                engine = Decision(built, _circuits=CircuitTable())
                if excluded == "connection":
                    engine.agent_providers()[0].answer(REFILL)
                else:
                    assert engine(REFILL).usage["agent"].calls == 2
        else:
            app = server.create_app(
                db_path=tmp_path / "served.db", agents_paths=[built.root.parent]
            )
            with TestClient(app) as client:
                response = client.post(
                    DECIDE, params={"shadow": int(excluded == "shadow")}, json=REFILL
                )
                assert response.status_code == 200 and not response.json()["errors"]
        assert len(sent) == 2


def test_evaluation_budget_masks_an_existing_table_without_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = Watched()
    built = configured(tmp_path)
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)

    def fake(request: httpx.Request) -> httpx.Response:
        assert availability.observing() is None
        return httpx.Response(200, json=answer())

    with (
        AuditStore(":memory:") as store,
        httpx.Client(transport=httpx.MockTransport(fake)) as remote,
    ):
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        budget = CallBudget(store, {"agent": 2}, org_limits={"eval_agent": 2}, evaluation=True)
        engine = Decision(built, budget=budget, _circuits=table)
        assert engine(REFILL).usage == {"agent": Metered(2, 2, 20, 10, 0.002)}
        assert store.usage("agent") == store.org_usage("default")["eval_agent"] == 2
        assert not table.ids and len(table) == 0


def test_only_caller_routes_enable_installed_and_promoted_decisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    served: list[Serving],
    observed: list[tuple[CircuitTable, str, Window]],
) -> None:
    """Even if a new handler borrows a served Decision, it needs an explicit caller route."""
    from mendari.server import security_log

    built = configured(tmp_path)
    monkeypatch.setenv(SWITCH, "on")
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    monkeypatch.setenv("MENDARI_STATUS_ORG", "synthetic")
    server.create_app(db_path=tmp_path / "served.db", agents_paths=[built.root.parent])
    (service,) = served
    active: list[bool] = []

    def fake(request: httpx.Request) -> httpx.Response:
        active.append(availability.observing() is not None)
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as remote:
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        assert set(DECIDES) == set(MODEL_WORK) - NOT_CALLERS
        for route in [*MODEL_WORK, ("GET", DECIDE), None]:
            monkeypatch.setattr(security_log, "request_route", lambda route=route: route)
            with tenancy.acting_for("ordinary"):
                installed = service.decision_for(built.id)
                promoted = service.store_decision(built, str(uuid4()), True)
                results = [engine(REFILL) for engine in (installed, promoted)]
                assert active[-4:] == [route in DECIDES] * 4
                if route in DECIDES:
                    assert [entry[1] for entry in observed[-2:]] == [r.id for r in results]
            with tenancy.acting_for("synthetic"):
                promoted(REFILL)
                assert active[-2:] == [False, False]
        assert len(observed) == len(DECIDES) * 2
        assert len({id(entry[0]) for entry in observed}) == 1


def test_fhir_and_each_cds_order_have_their_own_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    observed: list[tuple[CircuitTable, str, Window]],
) -> None:
    from tests.conftest import TRIAGE_DIR, calm_agent
    from tests.support.chart_fixture import ORDERS_SERVICE, order_sign
    from tests.test_cds_decision_replay import orders
    from tests.test_decide_op import TRIAGE, load, parameters
    from tests.test_workflow_run_routes import DECIDE_OP, FHIR_DECIDE, fhir_bundle

    monkeypatch.setenv(SWITCH, "on")
    twin = order_sign(tmp_path / "agents")
    app = server.create_app(
        db_path=tmp_path / "served.db",
        agents_paths=[TRIAGE_DIR.parent, twin],
        providers={f"{TRIAGE}:{k}": v for k, v in calm_agent(monkeypatch).items()},
    )
    with TestClient(app) as client:
        asked = [(FHIR_DECIDE, fhir_bundle()), (DECIDE_OP, parameters(TRIAGE, load("triage.json")))]
        for i, (path, body) in enumerate(asked, start=1):
            assert client.post(path, json=body).status_code == 200
            assert client.post(path + "?shadow=1", json=body).status_code == 200
            assert len(observed) == i
        body = orders(3)
        first = client.post(ORDERS_SERVICE, json=body)
        assert first.status_code == 200
        assert client.post(ORDERS_SERVICE, json=body).headers["idempotent-replayed"] == "true"
        assert [step[1] for step in observed[2:]] == [
            item["uuid"] for item in first.json()["cards"]
        ]
        assert len(observed) == len({entry[1] for entry in observed}) == 5
        assert len({id(entry[2]) for entry in observed}) == 5


@pytest.mark.parametrize("mode", ["off", "hash", "encrypt"])
def test_draws_attempts_and_transitions_are_distinct_closed_measurements(
    tmp_path: Path, tick: Time, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from tests.test_telemetry_canary import CANARY, METRIC_ATTRIBUTES, SPAN_ATTRIBUTES, phi_mode

    phi_mode(monkeypatch, mode)
    built = configured(tmp_path)
    monkeypatch.setenv(SWITCH, "on")
    monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", "2")
    monkeypatch.setenv("MENDARI_AGENT_URL", f"https://{CANARY}.invalid/service")
    monkeypatch.setenv("MENDARI_AGENT_TOKEN", CANARY)
    captured = Capture()
    threads: set[int] = set()
    requests: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        threads.add(threading.get_ident())
        assert request.headers["traceparent"]
        requests.append(request.headers["idempotency-key"])
        if len(requests) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        if len(requests) == 7:
            return httpx.Response(529, headers={"Retry-After": "0"}, text=CANARY)
        return httpx.Response(200, json={**answer(), "model": CANARY})

    with (
        telemetry.override(
            tracer_provider=captured.tracer_provider, meter_provider=captured.meter_provider
        ),
        httpx.Client(transport=httpx.MockTransport(fake)) as remote,
    ):
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        app = server.create_app(db_path=tmp_path / "telemetry.db", agents_paths=[built.root.parent])
        with TestClient(app) as client:
            for i in range(5):
                if i == 4:
                    tick.wait(10)
                result = client.post(DECIDE, json={"message": {"body": CANARY}})
                assert result.status_code == 200
    assert len(threads) >= 2
    assert len(requests) == 8 and len(set(requests)) == 7
    assert captured.total("mendari.provider.calls") == len(captured.named("mendari.provider")) == 5
    assert captured.total("mendari.provider.attempts") == 8
    draws = "mendari.provider.draws"
    assert captured.total(draws) == 10
    for outcome, total in {"timeout": 6, "refused": 3, "ok": 1}.items():
        assert captured.total(draws, **{"mendari.provider.outcome": outcome}) == total
    events = captured.measured("mendari.provider.breaker")
    assert [item.attributes["mendari.provider.event"] for item in events] == [
        "open",
        "refused",
        "probe",
        "close",
    ]
    assert captured.problems(frozenset(SPAN_ATTRIBUTES), frozenset(METRIC_ATTRIBUTES)) == []
    assert CANARY not in captured.text()
    for sent in requests:
        assert sent not in captured.text()


def test_smart_enters_only_for_the_decision_and_never_on_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    observed: list[tuple[CircuitTable, str, Window]],
) -> None:
    from tests.test_smart import DECIDE_BODY, FakeEhr
    from tests.test_smart_decision_replay import KEY, PATH, PIN, opened
    from tests.test_smart_sealing import smart_app

    monkeypatch.setenv(SWITCH, "on")
    ehr = FakeEhr()
    with smart_app(str(tmp_path / "launch.db"), ehr, monkeypatch) as client:
        headers = {**KEY, PIN: opened(client, ehr)}
        assert not observed
        first = client.post(PATH, json=DECIDE_BODY, headers=headers)
        assert first.status_code == 200 and ehr.requests
        calls = len(ehr.requests)
        again = client.post(PATH, json=DECIDE_BODY, headers=headers)
        assert again.headers["idempotent-replayed"] == "true"
        assert len(ehr.requests) == calls
        assert [step[1] for step in observed] == [first.json()["decision"]["id"]]


def test_untracked_batch_still_counts_one_attempt_and_a_cached_share(
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_provider_accounting import reply
    from tests.test_usage_ledger import LLM, gateway

    gateway(monkeypatch, reply)
    table = CircuitTable(limit=1)
    captured = Capture()
    with (
        telemetry.override(meter_provider=captured.meter_provider),
        table.decision("other") as occupied,
    ):
        assert occupied.admit(table.subject("another", "llm", "https://test.invalid", ("a",), 1))
        result = Decision(triage_agent, providers=LLM, _circuits=table)(REFILL)
        assert result.usage == {"llm": Metered(1, 1, 10, 5, 0.001)}
    assert captured.total("mendari.provider.calls") == 2
    assert captured.total("mendari.provider.draws") == 2
    assert captured.total("mendari.provider.draws", **{"mendari.provider.outcome": "cached"}) == 1
    assert captured.total("mendari.provider.attempts") == 1
    assert (
        captured.total("mendari.provider.breaker", **{"mendari.provider.event": "untracked"}) == 1
    )


def test_unknown_metric_values_never_leave_the_closed_vocabulary() -> None:
    captured = Capture()
    with telemetry.override(meter_provider=captured.meter_provider):
        telemetry.count_breaker("private-upstream")
        telemetry.count_provider_draw("a/b", "reader", "remote", "private-error", 1)
    assert "private-" not in captured.text()


@pytest.mark.parametrize("waits", [False, True])
def test_measurement_entered_within_a_served_slot_cannot_borrow_its_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits: bool
) -> None:
    """The connection check can use the exact same leaf as the served decision."""

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("measurement touched a serving control")

    def fake(request: httpx.Request) -> httpx.Response:
        assert availability.observing() is None
        return httpx.Response(200, json=answer())

    table = Watched()
    pool = Dispatcher(1, status_org=None)
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    monkeypatch.setattr(pool, "pair", forbidden)
    monkeypatch.setattr(table, "subject", forbidden)
    engine = Decision(configured(tmp_path), _draws=pool, _circuits=table)
    [leaf] = engine.agent_providers()
    ask = leaf.answer

    def measured(inputs: Any) -> Any:
        with measuring(waits=waits):
            return ask(inputs)

    monkeypatch.setattr(leaf, "answer", measured)
    try:
        with httpx.Client(transport=httpx.MockTransport(fake)) as remote:
            leaf._client = remote
            result = engine(REFILL)
            assert not result.errors and not table.events
            assert table.ids == [result.id] and len(table) == 0
    finally:
        pool.close()


def test_deadline_expiring_at_admission_precedes_the_daily_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tick: Time
) -> None:
    take = Window.admit

    def delayed(window: Window, key: bytes) -> availability.Permit | None:
        result = take(window, key)
        tick.wait(1)
        return result

    monkeypatch.setattr(Window, "admit", delayed)
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    with AuditStore(":memory:") as store:
        budget = CallBudget(store, {"agent": 10}, org_limits={"agent": 10})
        engine = Decision(
            configured(tmp_path), budget=budget, deadline_s=1, _circuits=CircuitTable()
        )
        result = engine(REFILL)
        assert set(result.errors.values()) == {"timeout"} and not result.usage
        assert store.usage("agent") == store.org_usage("default").get("agent", 0) == 0


def test_nested_standalone_http_and_library_calls_cannot_feed_a_serving_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = configured(tmp_path)
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    table = Watched()
    captured = Capture()
    nested = Decision(built)
    direct = []

    def inside(request: httpx.Request) -> httpx.Response:
        direct.append(request.url)
        return httpx.Response(200, json=answer())

    def outer(request: httpx.Request) -> httpx.Response:
        assert availability.observing() is not None
        with upstream.scoped("nested"):
            assert nested(REFILL).usage["agent"].calls == 2
        assert http.post_json(inner, AGENT_URL, {}, headers={}, timeout_s=2) == answer()
        return httpx.Response(200, json=answer())

    with (
        telemetry.override(meter_provider=captured.meter_provider),
        httpx.Client(transport=httpx.MockTransport(inside)) as inner,
        httpx.Client(transport=httpx.MockTransport(outer)) as remote,
    ):
        engine = Decision(built, _circuits=table)
        nested.agent_providers()[0]._client = inner
        engine.agent_providers()[0]._client = remote
        result = engine(REFILL)
    assert len(direct) == 6 and table.ids == [result.id]
    assert captured.total("mendari.provider.draws") == 2
    assert captured.total("mendari.provider.attempts") == 2
    assert availability.observing() is None


def test_open_circuit_does_not_filter_a_real_evaluation_or_connection_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tick: Time,
    observed: list[tuple[CircuitTable, str, Window]],
) -> None:
    from mendari.providers.base import RUN

    built = configured(tmp_path)
    monkeypatch.setenv(SWITCH, "on")
    monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", "2")
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    runs: list[bool | None] = []

    def fake(request: httpx.Request) -> httpx.Response:
        run = RUN.get()
        runs.append(None if run is None else run.waits)
        if run is None:
            return httpx.Response(200, stream=Body(tick, 1))
        assert availability.observing() is None
        return httpx.Response(200, json=answer())

    target = tmp_path / "checks.db"
    with httpx.Client(transport=httpx.MockTransport(fake)) as remote:
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        app = server.create_app(
            db_path=target, agents_paths=[built.root.parent], budget_limits={"agent": 20}
        )
        with TestClient(app) as api:
            for _ in range(3):
                assert api.post(DECIDE, json=REFILL).status_code == 200
            assert observed[-1][2].events == {"open": 1}
            check = api.post("/api/connections/clinic/agent/check")
            assert check.status_code == 200 and check.json()["ok"]
            measured = api.post(
                "/api/agents/clinic/agent/evals", json={"dataset": "examples", "limit": 1}
            )
            assert measured.status_code == 200
            assert len(observed) == 3
            blocked = api.post(DECIDE, json=REFILL)
            assert set(blocked.json()["errors"].values()) == {"provider_unavailable"}
            assert observed[-1][2].events == {"refused": 1}
    assert runs == [None] * 6 + [False, False, True, True]
    with AuditStore(target) as store:
        assert store.usage("agent") == 10
        assert store.verify(notes=True)["ok"]
