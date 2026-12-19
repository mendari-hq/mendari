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

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import cli
from mendari.core import audit, clock
from mendari.core import decision as decision_module
from mendari.core.audit import AuditStore
from mendari.errors import StoreBusy
from mendari.providers import deadline
from mendari.server import auth as auth_module
from mendari.server import governance_routes, serving
from mendari.server.app import create_app
from mendari.standards import fhir_search
from mendari.standards.fhir_client import GuardedHttp
from tests.conftest import TRIAGE_DIR, message, security_lines
from tests.jwt_signers import PUBLIC_URL, assertion
from tests.support.cds_messages import message_hook
from tests.support.timing import time_bound
from tests.test_auth import FakeIdp
from tests.test_backend_services import RSA_KEY, ask
from tests.test_backend_services import Server as BackendServer
from tests.test_backend_services import on as backend_on
from tests.test_cds_clients import HOOK as CDS_HOOK
from tests.test_cds_clients import entry, register
from tests.test_cds_clients import token as client_token
from tests.test_cds_cors import APP, page_on
from tests.test_limits import service_key as limits_service_key
from tests.test_limits import sign_in_on
from tests.test_usage_ledger import LLM, completion, even, gateway

DECIDE = "/api/agents/mendari-test/triage/decide"


# How long a wait for the chain's lock is given in a test whose store is not busy: a bound a
# loaded machine does not reach.
UNHURRIED_S = 30


def server(
    target: str, monkeypatch: pytest.MonkeyPatch, *, lock_wait_s: float = 0.3, **options: Any
) -> TestClient:
    """An open-mode server on the triage fixture, its database's lock bound the test's: a third
    of a second, for a test of a busy store, which then waits no longer to be refused. A test
    whose store is not busy takes `unhurried`."""
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", f"{lock_wait_s:g}")
    return TestClient(create_app(db_path=target, agents_paths=[TRIAGE_DIR], **options))


def unhurried(target: str, monkeypatch: pytest.MonkeyPatch, **options: Any) -> TestClient:
    """The same server for a test whose store is not busy: a wait for the chain's lock has
    `UNHURRIED_S`. An evaluation's eight workers count each call's budget under that lock, and
    with a third of a second for it one count was refused on a machine at a load of 60 to 98
    (the whole suite run beside another): the call was not made, and the evaluation was
    answered `503` (`EvaluationUnrecorded`), as it must be on a busy store, in a test of
    something else."""
    return server(target, monkeypatch, lock_wait_s=UNHURRIED_S, **options)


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


@contextmanager
def time_passes_only_in_waits() -> Iterator[list[float]]:
    """The engine's clock (`mendari.core.clock`), in every thread, moved only by the waits made
    on it: it starts at 0, and a wait between two tries moves it by its length at once. So work
    tried again until an instant ends there by this clock, whatever the machine takes over each
    try; the list's one figure is the time now."""
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    with clock.override(
        utc=lambda: datetime.now(UTC), monotonic=lambda: now[0], sleep=sleep, process_wide=True
    ):
        yield now


def refused_first(
    monkeypatch: pytest.MonkeyPatch, method: str, release: threading.Event
) -> list[str]:
    """The store's `method` as it is, what holds the lock let go (`release`) once it was refused
    twice: the list gets each refusal's wait."""
    refused: list[str] = []
    real = getattr(AuditStore, method)

    def watched(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        try:
            return real(self, *args, **kwargs)
        except StoreBusy as busy:
            refused.append(busy.wait)
            if len(refused) == 2:
                release.set()
            raise

    monkeypatch.setattr(AuditStore, method, watched)
    return refused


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


@contextmanager
def write_lock_held(db: str) -> Iterator[None]:
    """Another instance's writer holds SQLite's write lock: every write the app makes meanwhile
    waits the lock's bound and is refused (`StoreBusy`), wherever it is made, in the guard or a
    route. Reads still answer (WAL)."""
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def retry_after(answer: Any) -> int:  # a TestClient's response
    """A busy store's `503`: when to try again, between 1 and 3 s, and never kept by a cache."""
    assert answer.status_code == 503, answer.text
    assert answer.headers["cache-control"] == "no-store"
    seconds = int(answer.headers["retry-after"])
    assert 1 <= seconds <= 3, seconds
    return seconds


@pytest.mark.parametrize("met", ["guard", "route"])
def test_the_token_endpoint_says_a_busy_store_in_oauth_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, met: str
) -> None:
    """A machine asking for a token meets a busy store as OAuth says (RFC 6749 5.2):
    `temporarily_unavailable`, JSON, with a `Retry-After`; never Mendari's own JSON or a page
    meant for a person. Met in the guard (the token rate limit's bucket, limits on) or in the
    route (the assertion's `jti`, claimed once; limits off)."""
    backend_on(monkeypatch)
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on" if met == "guard" else "off")
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.3")
    db = str(tmp_path / "token.db")
    with TestClient(create_app(db_path=db), base_url=PUBLIC_URL) as http:
        client_id = BackendServer(http, db).register()
        with write_lock_held(db):
            answer = ask(http, assertion(RSA_KEY, client_id), "system/*.rs")
        assert retry_after(answer) and answer.headers["content-type"] == "application/json"
        assert answer.json() == {
            "error": "temporarily_unavailable",
            "error_description": "the server cannot take the request now: try again later",
        }
        assert ask(http, assertion(RSA_KEY, client_id), "system/*.rs").status_code == 200


@pytest.mark.parametrize("path", ["/auth/login", "/smart/launch"])
@pytest.mark.parametrize("met", ["guard", "route"])
def test_a_browser_signing_in_or_launched_meets_a_busy_store_on_a_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, met: str
) -> None:
    """A person signing in, or launched from an EHR, meets a busy store on a page that says to
    try again, as every refusal there is (`error_page`), with a `Retry-After`: never JSON in a
    browser. Met in the guard (the sign-in rate limit's bucket, limits on) or in the route (the
    sign-in it begins, kept until the identity provider sends the browser back; limits off)."""
    if path == "/smart/launch" and met == "route":
        pytest.skip("a launch reaches the EHR before it writes: its route is covered by the page")
    sign_in_on(monkeypatch, "on" if met == "guard" else "off")
    monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", "mendari-app")
    monkeypatch.setenv("MENDARI_FHIR_ALLOWED_SERVERS", "https://ehr.example.org")
    monkeypatch.setenv("MENDARI_SMART_EHRS", "https://ehr.example.org/fhir=default:decide")
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.3")
    idp = FakeIdp()
    transport = httpx.MockTransport(idp)
    monkeypatch.setattr(
        auth_module, "GuardedHttp", lambda **kw: GuardedHttp(transport=transport, **kw)
    )
    db = str(tmp_path / "pages.db")
    asked = {"iss": "https://ehr.example.org/fhir", "launch": "x"} if "smart" in path else {}
    with TestClient(create_app(db_path=db), base_url=PUBLIC_URL) as http, write_lock_held(db):
        page = http.get(path, params=asked, follow_redirects=False)
    assert retry_after(page) and page.headers["content-type"].startswith("text/html")
    assert "busy" in page.text and "try again" in page.text


def test_fhir_and_cds_hooks_meet_a_busy_store_in_their_own_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FHIR route says it with an OperationOutcome (`transient`); a CDS hook, whose
    specification gives an error no body of its own, with Mendari's JSON. Each with a
    `Retry-After`, which a CDS client's page on its registered origin may read (CORS exposes it).
    Met in the guard: the decide rate limit's bucket, and a CDS client's token's `jti`."""
    sign_in_on(monkeypatch, "on")
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.3")
    register(monkeypatch, entry(origins=[APP]))
    db = str(tmp_path / "standards.db")
    with TestClient(create_app(db_path=db), base_url=PUBLIC_URL) as http:
        key = limits_service_key(db)
        with write_lock_held(db):
            fhir = http.post("/fhir/$decide", json={"resourceType": "Parameters"}, headers=key)
            hook = http.post(
                CDS_HOOK,
                json=message_hook(),
                headers={**page_on(APP), "authorization": f"Bearer {client_token(path=CDS_HOOK)}"},
            )
    assert retry_after(fhir) and fhir.headers["content-type"].startswith("application/fhir+json")
    assert fhir.json()["resourceType"] == "OperationOutcome"
    assert fhir.json()["issue"][0]["code"] == "transient"
    assert retry_after(hook) and hook.json()["error"] == "StoreBusy"
    assert hook.headers["access-control-allow-origin"] == APP
    exposed = {
        name.strip().lower() for name in hook.headers["access-control-expose-headers"].split(",")
    }
    assert "retry-after" in exposed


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
    """Another instance holds the chain's lock until the record was refused twice: the record
    waits the bound, is refused, and is tried again until the lock is free. The decision is
    answered and recorded once."""
    client = server(db_target, monkeypatch)
    # The agent's first decision in the process records its deployment, a chained write of its
    # own before any model is asked: made here, before the lock is taken.
    assert client.post(DECIDE, json=message("hello")).status_code == 200
    release = threading.Event()
    refused = refused_first(monkeypatch, "record", release)
    with chain_lock_held_until(db_target, release):
        decided = client.post(DECIDE, json=message("I need a refill of my lisinopril"))
    assert decided.status_code == 200, decided.text
    assert len(refused) >= 2 and set(refused) == {"lock"}, refused  # tried until it was let go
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
    monkeypatch.setattr(decision_module, "due", lambda _: clock.monotonic() + seconds)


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
    with time_passes_only_in_waits() as now:
        refused = client.post(DECIDE, json=message("I need a refill of my lisinopril"))
    assert refused.status_code == 503, refused.text
    body = refused.json()
    assert body["error"] == "DecisionUnrecorded"
    assert "could not be recorded" in body["detail"] and "has no effect" in body["detail"]
    # What it says of its usage is what was counted (re-check 2: it always said "is counted").
    counted = "What its model calls used is counted." in body["detail"]
    assert counted is (ledger == "kept"), body["detail"]
    assert ("could not be counted either (1 call)" in body["detail"]) is (ledger != "kept")
    assert set(body) == {"error", "detail", "request_id"}  # nothing of the decision
    assert 1 <= int(refused.headers["retry-after"]) <= 3
    assert len(calls) == 1  # paid for once
    assert len(tried) >= 3, tried  # tried again, with waits between
    assert now[0] <= 1.0, now  # until its deadline, no longer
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
    """Another instance takes the chain's lock and holds it until `release` is set, a minute at
    most (its own idle bound, Postgres's, is longer)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MENDARI_DB_IDLE_S", "90")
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
    begun before the deadline waited the lock's bound past it (20 s here, past a deadline of
    3 s), and the drain was never seen (the tries went on to the deadline, 30 s)."""
    monkeypatch.setattr(deadline, "_STOP", None)
    lock_s, until_s = ("20", 3.0) if ends == "deadline" else ("0.5", 30.0)
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", lock_s)
    monkeypatch.setenv("MENDARI_DRAIN_S", "2")
    app = create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])
    client = TestClient(app)
    assert client.post(DECIDE, json=message("hello")).status_code == 200  # its deployment
    # Timed from the decision's start, where its deadline is set, to its answer: not from the
    # asking thread's start, whose scheduling on a loaded machine is no wait of the record's.
    started: list[float] = []

    def due(_: object) -> float:
        started.append(time.monotonic())
        return started[-1] + until_s

    monkeypatch.setattr(decision_module, "due", due)
    answered: list[Any] = []
    ended: list[float] = []

    def ask() -> None:
        answered.append(client.post(DECIDE, json=message("a refill please")))
        ended.append(time.monotonic())

    with chain_lock_held_until(db_target, threading.Event()):
        asking = threading.Thread(target=ask)
        asking.start()
        if ends == "drain":
            waited = time.monotonic() + 10
            while not started and time.monotonic() < waited:  # the stop: 0.2 s into it
                time.sleep(0.005)
            assert started, "the decision never began"
            time.sleep(max(0.0, started[0] + 0.2 - time.monotonic()))
            app.state.stop.begin()
        asking.join(40)
    (refused,) = answered
    took = ended[0] - started[0]  # its first reading of the deadline: the decision's start
    assert refused.status_code == 503 and refused.json()["error"] == "DecisionUnrecorded"
    if ends == "deadline":
        assert 3.0 - 0.2 <= took < time_bound(10.0), took  # not the lock's 20 s
    else:  # the drain's end (2.2 s), and the try under way then, which keeps its bound (0.5 s)
        assert took < time_bound(15.0), took  # not the deadline's 30 s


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
    release = threading.Event()
    refused = refused_first(monkeypatch, "hold_automation", release)
    with chain_lock_held_until(db_target, release):
        held = client.post("/api/holds", json={"reason": "a recall in the news"})
    assert held.status_code == 201, held.text
    assert len(refused) >= 2 and set(refused) == {"lock"}, refused
    assert [hold["reason"] for hold in client.get("/api/holds").json()] == ["a recall in the news"]


def test_a_hold_that_never_holds_says_so_after_its_time(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(governance_routes, "HOLD_TRIES_S", 1.0)  # the test's, not 60 s
    client = server(db_target, monkeypatch)
    tried = refusing(monkeypatch, "hold_automation")
    with time_passes_only_in_waits() as now:
        refused = client.post("/api/holds", json={"reason": "a recall in the news"})
    assert refused.status_code == 503 and refused.json()["error"] == "StoreBusy"
    assert len(tried) >= 3 and now[0] <= 1.0, (len(tried), now)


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
    real = audit.AuditStore
    opened: list[float] = []

    def busy_once(*args: Any, **kwargs: Any) -> AuditStore:
        opened.append(time.monotonic())
        if len(opened) == 1:
            raise StoreBusy("lock")
        return real(*args, **kwargs)

    monkeypatch.setattr(audit, "AuditStore", busy_once)  # imported where it is used
    assert cli.main(["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target]) == 0
    assert len(opened) == 2
    assert "the database is busy: trying the hold again for up to 60 s" in capsys.readouterr().err
    with real(db_target) as store:
        assert [hold["reason"] for hold in store.holds(everyone=True)] == ["x"]


def test_the_break_glass_probe_is_tried_again_with_its_hold(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The break-glass first reads what the database holds (`_probe`): a busy store there is
    tried again with the hold, for the same minute, as the comment always said (re-check, N1).
    It ended the command at once, the hold never tried."""
    server(db_target, monkeypatch)  # the server's database
    real = cli._probe
    probed: list[float] = []

    def busy_once(*args: Any, **kwargs: Any) -> Any:
        probed.append(time.monotonic())
        if len(probed) == 1:
            raise StoreBusy("lock")
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "_probe", busy_once)
    assert cli.main(["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target]) == 0
    assert len(probed) == 2
    assert "the database is busy: trying the hold again for up to 60 s" in capsys.readouterr().err
    with AuditStore(db_target) as store:
        assert [hold["reason"] for hold in store.holds(everyone=True)] == ["x"]


def test_the_break_glass_behind_a_table_held_whole_holds_once_it_is_let_go(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another transaction holds `decisions` through a real probe refusal and for two
    seconds more. A slow start of the command cannot spend the entire lock interval.
    The client has to retry and write exactly one hold once the table is released."""
    if not db_target.startswith("postgres"):
        pytest.skip("a table held whole by another transaction: Postgres")
    server(db_target, monkeypatch)  # the server's database
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.3")
    import psycopg

    taken, retrying, done = threading.Event(), threading.Event(), threading.Event()
    probe = cli._probe
    refusals: list[str] = []

    def observe(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
        try:
            return probe(*args, **kwargs)
        except StoreBusy as busy:
            refusals.append(busy.wait)
            retrying.set()
            raise

    monkeypatch.setattr(cli, "_probe", observe)

    def hold_the_table() -> None:
        with psycopg.connect(db_target) as holder:
            holder.execute("LOCK TABLE decisions IN ACCESS EXCLUSIVE MODE")
            taken.set()
            retrying.wait(15.0)  # also release on a regression that never reports a refusal
            done.wait(2.0)
            holder.rollback()

    thread = threading.Thread(target=hold_the_table, daemon=True)
    thread.start()
    assert taken.wait(5)
    try:
        started = time.monotonic()
        said = cli.main(["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target])
        took = time.monotonic() - started
    finally:
        done.set()
        retrying.set()
        thread.join(5)
    assert not thread.is_alive() and "lock" in refusals
    assert said == 0 and took >= 1.5, (said, took)
    assert "trying the hold again" in capsys.readouterr().err
    with AuditStore(db_target) as store:
        assert [hold["reason"] for hold in store.holds(everyone=True)] == ["x"]


def tries_begun(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """When each of the break-glass's tries began, on the engine's clock: its first step, the probe
    of what the database holds. A try refused in its open never reaches the hold, so the tries
    are counted where they begin, not where they hold."""
    begun: list[float] = []
    real = cli._servers_database

    def probed(*args: Any, **kwargs: Any) -> Any:
        begun.append(clock.monotonic())
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "_servers_database", probed)
    return begun


def test_a_break_glass_try_waits_no_longer_than_the_hold_s_time(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another instance holds the chain's lock, which is the schema's: each try's open waited
    the schema's lock 60 s whatever was left of the hold's minute, so the command ran up to
    two minutes (re-check, N1). Every wait of a try ends by the hold's time now (1 s here): every
    try begins inside it, and the command ends with the last try's own work, seconds, never the
    schema lock's minute (a bound in wall time a loaded machine does not reach, re-check 3)."""
    monkeypatch.setattr(audit, "HOLD_TRIES_S", 1.0)  # the test's, not 60 s
    server(db_target, monkeypatch)
    begun = tries_begun(monkeypatch)
    release = threading.Event()
    with chain_lock_held_until(db_target, release):
        started = time.monotonic()
        said = cli.main(["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target])
        took = time.monotonic() - started
    assert said == 1 and took < time_bound(1.0 + 10.0), (said, took)
    assert begun and all(at - begun[0] < 1.0 for at in begun), [at - begun[0] for at in begun]
    assert "the database is busy" in capsys.readouterr().err


def test_a_break_glass_hold_that_never_holds_says_so_after_its_time(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every try is refused: it is tried again inside the hold's time (1 s here), at least
    twice, and then says so. Counted where each try begins, and held to the window by when each
    began, on a clock only the waits between them move: what a loaded machine takes over a try's
    open is no part of it (re-check 3)."""
    monkeypatch.setattr(audit, "HOLD_TRIES_S", 1.0)  # the test's, not 60 s
    server(db_target, monkeypatch)
    refusing(monkeypatch, "hold_automation")
    begun = tries_begun(monkeypatch)
    with time_passes_only_in_waits() as now:
        said_no = cli.main(["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target])
    assert said_no == 1
    assert len(begun) >= 2, begun
    assert all(at - begun[0] < 1.0 for at in begun), [at - begun[0] for at in begun]
    assert now[0] <= 1.0, now
    said = capsys.readouterr().err
    assert "trying the hold again for up to 1 s" in said and "the database is busy" in said
