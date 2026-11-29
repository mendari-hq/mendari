# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, points 3 to 5, through the server.

- **A wait that runs out is one error, `StoreBusy`,** which a route answers with `503` and a
  `Retry-After` drawn between 1 and 3 s (a fixed time would bring back together the callers
  that failed together), and the security log says `store.busy` with the wait that ran out.
- **A decision that was paid for is not thrown away.** A record that meets a busy store is
  tried again, after a wait drawn at random, for as long as the decision's deadline allows. If
  it is still refused, what the decision used is written to the usage ledger anyway, the answer
  is a `503` that says the decision was not recorded, and the security log says
  `decide.unrecorded`. A remote call whose budget cannot be counted is not made: the decision
  goes to a person, recorded.
- **A hold is tried until it holds:** the route that sets one tries again for up to a minute.

Each runs on SQLite and Postgres (`db_target`). A busy store is made two ways: a real one,
another instance holding the chain's lock past the lock's bound (the test's: a fraction of a
second), and a store method that refuses, where what is tested is what the server does with the
refusal.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import cli
from mendari.core import decision as decision_module
from mendari.core.audit import AuditStore
from mendari.errors import StoreBusy
from mendari.providers import deadline
from mendari.server import governance_routes, serving
from mendari.server.app import create_app
from mendari.standards import fhir_search
from tests.conftest import TRIAGE_DIR, message, security_lines
from tests.test_usage_ledger import LLM, completion, even, gateway

DECIDE = "/api/agents/mendari-test/triage/decide"


def server(target: str, monkeypatch: pytest.MonkeyPatch, **options: Any) -> TestClient:
    """An open-mode server on the triage fixture, its database's lock bound the test's."""
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.3")
    return TestClient(create_app(db_path=target, agents_paths=[TRIAGE_DIR], **options))


@contextmanager
def chain_lock_held(target: str, seconds: float) -> Iterator[None]:
    """Another instance takes the chain's lock and holds it `seconds`, then lets it go."""
    other = AuditStore(target)
    holding = threading.Event()

    def hold() -> None:
        with other._db.session(exclusive=True):
            holding.set()
            time.sleep(seconds)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    try:
        assert holding.wait(5)
        yield
    finally:
        thread.join(seconds + 5)
        other.close()


def refusing(monkeypatch: pytest.MonkeyPatch, method: str, wait: str = "lock") -> list[float]:
    """Every call of the store's `method` meets a busy store; the list gets each call's time."""
    tried: list[float] = []

    def busy(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        tried.append(time.monotonic())
        raise StoreBusy(wait)  # type: ignore[arg-type]

    monkeypatch.setattr(AuditStore, method, busy)
    return tried


# -- point 3: a 503 with a time to retry that varies -------------------------------------------


def test_a_busy_store_is_a_503_with_a_time_to_retry_that_varies(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = server(db_target, monkeypatch)
    refusing(monkeypatch, "pending_reviews", "connection")
    after = set()
    for _ in range(30):
        refused = client.get("/api/review")
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"] == "StoreBusy"
        assert "try again" in refused.json()["detail"]
        assert refused.headers["cache-control"] == "no-store"
        after.add(int(refused.headers["retry-after"]))
    assert after <= {1, 2, 3} and len(after) > 1, after
    lines = [line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"]
    assert [(line["event"], line["reason"], line["outcome"]) for line in lines] == [
        ("store.busy", "connection", "error")
    ] * 30


def test_a_fhir_route_says_a_busy_store_is_transient(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = server(db_target, monkeypatch)

    def busy(*args: Any, **kwargs: Any) -> Any:
        raise StoreBusy("statement")

    monkeypatch.setattr(fhir_search, "task", busy)
    refused = client.get("/fhir/Task/no-such-task")
    assert refused.status_code == 503
    assert refused.headers["content-type"].startswith("application/fhir+json")
    assert refused.json()["issue"][0]["code"] == "transient"
    assert 1 <= int(refused.headers["retry-after"]) <= 3


def test_a_busy_store_in_admission_is_a_503_not_an_error(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The guard's own work before a route (a credential's look-up, a rate limit's bucket) meets
    a busy store as a route does: a `503` with a time to retry, never a `500`."""
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on")
    client = server(db_target, monkeypatch)
    refusing(monkeypatch, "rate_take")
    refused = client.post(DECIDE, json=message("I need a refill of my lisinopril"))
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"] == "StoreBusy"
    assert 1 <= int(refused.headers["retry-after"]) <= 3
    events = [line["event"] for line in security_lines(capsys.readouterr().out)]
    assert "store.busy" in events and "error.unhandled" not in events


# -- point 4: a decision that was paid for is not thrown away ----------------------------------


def test_a_record_that_meets_a_busy_store_is_tried_again_and_recorded(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another instance holds the chain's lock four times the lock's bound: the record waits the
    bound, is refused, and is tried again until the lock is free. The decision is answered and
    recorded once."""
    client = server(db_target, monkeypatch)
    # The agent's first decision in the process records its deployment, a chained write of its
    # own before any model is asked: made here, before the lock is taken.
    assert client.post(DECIDE, json=message("hello")).status_code == 200
    with chain_lock_held(db_target, 1.2):
        started = time.monotonic()
        decided = client.post(DECIDE, json=message("I need a refill of my lisinopril"))
        took = time.monotonic() - started
    assert decided.status_code == 200, decided.text
    assert took >= 1.0, took  # it waited for the lock to be let go
    found = client.get(f"/api/audit/{decided.json()['id']}")
    assert found.status_code == 200
    assert found.json()["events"][0]["event"] == "decision.created"
    assert len(client.get("/api/audit").json()) == 2


def paid_server(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> TestClient:
    """The triage fixture on its `llm` variants, answered by a fake AI Gateway that counts its
    calls: each decision makes one remote call, priced."""

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=completion(even(request)))

    gateway(monkeypatch, answer)
    return server(db_target, monkeypatch, providers=LLM)


def short_deadline(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Each decision's deadline `seconds` from its start (the setting's least is 10 s)."""
    monkeypatch.setattr(decision_module, "due", lambda _: time.monotonic() + seconds)


@pytest.mark.parametrize("ledger", ["kept", "busy too"])
def test_a_decision_never_recorded_is_a_503_its_usage_kept_and_said(
    ledger: str,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[httpx.Request] = []
    client = paid_server(db_target, monkeypatch, calls)
    short_deadline(monkeypatch, 1.0)
    tried = refusing(monkeypatch, "record")
    if ledger == "busy too":
        refusing(monkeypatch, "add_usage")
    started = time.monotonic()
    refused = client.post(DECIDE, json=message("I need a refill of my lisinopril"))
    took = time.monotonic() - started
    assert refused.status_code == 503, refused.text
    body = refused.json()
    assert body["error"] == "DecisionUnrecorded"
    assert "could not be recorded" in body["detail"] and "has no effect" in body["detail"]
    assert set(body) == {"error", "detail", "request_id"}  # nothing of the decision
    assert 1 <= int(refused.headers["retry-after"]) <= 3
    assert len(calls) == 1  # paid for once
    assert len(tried) >= 3, tried  # tried again, with waits between
    assert took < 1.0 + 1.5, took  # until its deadline, no longer
    assert client.get("/api/audit").json() == []  # no decision was kept
    store = AuditStore(db_target)
    try:
        ledgered = [(row["org"], row["purpose"], row["calls"]) for row in store.usage_ledger()]
    finally:
        store.close()
    assert ledgered == ([("default", "decision", 1)] if ledger == "kept" else [])
    (line,) = [
        line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"
    ]
    assert (line["event"], line["outcome"], line["reason"]) == (
        "decide.unrecorded",
        "error",
        "lock",
    )
    assert line["count"] == (0 if ledger == "kept" else 1)
    assert len(line["ids"]) == 1


@contextmanager
def chain_lock_held_until(target: str, release: threading.Event) -> Iterator[None]:
    """Another instance takes the chain's lock and holds it until `release` is set (or its idle
    bound, Postgres's, ends it first)."""
    other = AuditStore(target)
    holding = threading.Event()

    def hold() -> None:
        with suppress(StoreBusy), other._db.session(exclusive=True):
            holding.set()
            release.wait(60)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    try:
        assert holding.wait(5)
        yield
    finally:
        release.set()
        thread.join(10)
        other.close()


@pytest.mark.parametrize("ends", ["deadline", "drain"])
def test_a_record_s_tries_end_when_the_decision_s_time_does(
    ends: str, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another instance holds the chain's lock throughout. The record's every wait ends by the
    decision's deadline, read again before each try: a stop that comes while it is tried brings
    it to the end of the drain (`MENDARI_DRAIN_S`, 2 s here, begun 0.2 s in). Before, the
    instant was read once, before the first try, and each try waited its own bounds: a try
    begun before the deadline waited the lock's bound past it (8 s here, past a deadline of
    3 s), and the drain was never seen (the tries went on to the deadline, 30 s)."""
    monkeypatch.setattr(deadline, "_STOP", None)
    lock_s, until_s = ("8", 3.0) if ends == "deadline" else ("0.5", 30.0)
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", lock_s)
    monkeypatch.setenv("MENDARI_DRAIN_S", "2")
    app = create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])
    client = TestClient(app)
    assert client.post(DECIDE, json=message("hello")).status_code == 200  # its deployment
    short_deadline(monkeypatch, until_s)
    answered: list[Any] = []
    with chain_lock_held_until(db_target, threading.Event()):
        started = time.monotonic()
        asking = threading.Thread(
            target=lambda: answered.append(client.post(DECIDE, json=message("a refill please")))
        )
        asking.start()
        if ends == "drain":
            time.sleep(0.2)
            app.state.stop.begin()
        asking.join(40)
        took = time.monotonic() - started
    (refused,) = answered
    assert refused.status_code == 503 and refused.json()["error"] == "DecisionUnrecorded"
    if ends == "deadline":
        assert 3.0 - 0.2 <= took < 3.0 + 1.0, took
    else:  # the drain's end, and the try under way then, which keeps its bound (0.5 s)
        assert took < 2.2 + 0.5 + 1.0, took


def test_a_hold_unread_once_the_models_answered_is_assumed_and_the_decision_kept(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold is read once the models have answered, and been paid for: a store too busy to
    say then is taken as a hold, so the decision, recorded, goes to a person. Before, the busy
    store's `503` threw the decision away with nothing of its calls kept."""
    from tests.test_hold import REFILL, SCREENED

    client = server(db_target, monkeypatch, providers=SCREENED)
    assert client.post(DECIDE, json=message(REFILL)).json()["outcome"] == "AUTO"
    monkeypatch.setattr(serving, "HOLD_SECONDS", 0.0)  # read again for each decision
    tried = refusing(monkeypatch, "hold_for")
    decided = client.post(DECIDE, json=message(REFILL))
    assert decided.status_code == 200, decided.text
    body = decided.json()
    assert tried and body["outcome"] == "HUMAN_REVIEW"
    assert f"automation is on hold: {decision_module.HOLD_UNREAD}" in body["reasons"]
    assert client.get(f"/api/audit/{body['id']}").status_code == 200  # recorded


def test_a_call_whose_budget_meets_a_busy_store_is_not_made(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote call is counted against its daily budget before it is made. When the store is
    too busy to count it, the call is not made: the provider fails as one that cannot answer
    does, and the decision goes to a person, recorded, where the calls already made for it
    would otherwise be thrown away."""
    calls: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=completion(even(request)))

    gateway(monkeypatch, answer)
    client = server(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 100})
    refusing(monkeypatch, "consume_call")
    decided = client.post(DECIDE, json=message("I need a refill of my lisinopril"))
    assert decided.status_code == 200, decided.text
    body = decided.json()
    assert calls == []
    assert body["outcome"] != "AUTO"
    assert set(body["errors"].values()) == {"unavailable"}
    assert client.get(f"/api/audit/{body['id']}").status_code == 200


# -- point 5: a hold is tried until it holds ---------------------------------------------------


def test_a_hold_is_tried_until_it_holds(db_target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    client = server(db_target, monkeypatch)
    with chain_lock_held(db_target, 1.5):
        started = time.monotonic()
        held = client.post("/api/holds", json={"reason": "a recall in the news"})
        took = time.monotonic() - started
    assert held.status_code == 201, held.text
    assert took >= 1.2, took
    assert [hold["reason"] for hold in client.get("/api/holds").json()] == ["a recall in the news"]


def test_a_hold_that_never_holds_says_so_after_its_time(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_routes, "HOLD_TRIES_S", 1.0)  # the test's, not 60 s
    client = server(db_target, monkeypatch)
    tried = refusing(monkeypatch, "hold_automation")
    started = time.monotonic()
    refused = client.post("/api/holds", json={"reason": "a recall in the news"})
    took = time.monotonic() - started
    assert refused.status_code == 503 and refused.json()["error"] == "StoreBusy"
    assert len(tried) >= 3 and took < 1.0 + 1.5, (len(tried), took)


def test_the_break_glass_hold_is_tried_until_it_holds(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`mendari automation hold`, the incident runbook's first move, is the hold an overload
    most needs: it is tried again as the route's is, and says so while it waits. (Its open
    waits for the schema's lock, which is the chain's, 60 s at most: what is tried again is a
    hold that met a busy chain after that, here its first two tries.)"""
    server(db_target, monkeypatch)  # the server's database
    real = AuditStore.hold_automation
    tried: list[float] = []

    def busy_twice(self: AuditStore, **kwargs: Any) -> Any:
        tried.append(time.monotonic())
        if len(tried) <= 2:
            raise StoreBusy("lock")
        return real(self, **kwargs)

    monkeypatch.setattr(AuditStore, "hold_automation", busy_twice)
    assert cli.main(["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target]) == 0
    assert len(tried) == 3
    assert "the database is busy: trying the hold again for up to 60 s" in capsys.readouterr().err
    with AuditStore(db_target) as store:
        assert [hold["reason"] for hold in store.holds(everyone=True)] == ["x"]


def test_the_break_glass_open_is_tried_again_with_its_hold(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The break-glass opens the store, then holds: an open that meets a busy store (its
    schema's lock, a connection) is tried again with the hold, for the same minute, rather than
    ending the command before the hold was ever tried."""
    server(db_target, monkeypatch)  # the server's database
    real = cli.AuditStore
    opened: list[float] = []

    def busy_once(*args: Any, **kwargs: Any) -> AuditStore:
        opened.append(time.monotonic())
        if len(opened) == 1:
            raise StoreBusy("lock")
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "AuditStore", busy_once)
    assert cli.main(["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target]) == 0
    assert len(opened) == 2
    assert "the database is busy: trying the hold again for up to 60 s" in capsys.readouterr().err
    with real(db_target) as store:
        assert [hold["reason"] for hold in store.holds(everyone=True)] == ["x"]


def test_a_break_glass_hold_that_never_holds_says_so_after_its_time(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "HOLD_TRIES_S", 1.0)  # the test's, not 60 s
    server(db_target, monkeypatch)
    tried = refusing(monkeypatch, "hold_automation")
    started = time.monotonic()
    assert cli.main(["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target]) == 1
    took = time.monotonic() - started
    assert len(tried) >= 3 and took < 1.0 + 1.5, (len(tried), took)
    said = capsys.readouterr().err
    assert "trying the hold again for up to 1 s" in said and "the database is busy" in said
