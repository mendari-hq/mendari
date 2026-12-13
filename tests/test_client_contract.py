# SPDX-License-Identifier: Apache-2.0
"""`mendari.client` against the retry contract (ADR-0037, section 7; phase 4).

Every keyed operation of the API, through a transport that drops answers: before the request
reaches the server (a connection cut), after the server answered (the answer lost on its way
back), and around the server's own commit (`db.commit.before`: a commit that failed;
`db.commit.after`: a commit whose answer the server itself lost). Each is done once whatever the
number of sends, with release tokens on and off, on SQLite and on Postgres. A keyed call is
bounded by its deadline, not by `TRIES`; a `409` for a key in progress is waited out; a replay's
`not_replayed` token is followed by a fresh ask, never refused as a downgrade, while a token
stripped from a fresh answer is; and `run_action` runs each action at most once, an online one
only under its start, with its receipt. Every message is synthetic."""

from __future__ import annotations

import ast
import base64
import json
import secrets
import shutil
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.routing import compile_path

from mendari import retrying
from mendari.client import (
    OPERATIONS,
    Answer,
    AnswerTooLarge,
    CallFailed,
    Client,
    ReleaseDowngraded,
    ReleaseRefused,
    _releases,
)
from mendari.client import _client as client_module
from mendari.core import failpoints, idempotency
from mendari.core.audit import AuditStore
from mendari.core.idempotency import KeyScope
from mendari.errors import StoreBusy
from mendari.retrying import DEADLINE_S, TRIES, Retrying
from mendari.server.app import create_app
from mendari.server.idempotency import ROUTES
from tests.conftest import ROOT, message

MINI = ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini"
AGENT = "mendari-test/actions-mini"
REFILL = "Could you refill my lisinopril?"  # AUTO: `send_template` (online) and a draft
VISIT = "I need to move my appointment."  # HUMAN_REVIEW: its contact waits for a person
ISSUER = "https://mendari.test"
URL = "http://testserver"
JSON_DROPS = ("before", "after", "middle", "eof")


# -- the transport that drops answers --------------------------------------------------------------


@dataclass
class Dropping(httpx.BaseTransport):
    """The app behind `app`, each request's answer dropped as `plan` says, once for each of its
    entries: `before` the server receives the request, `after` the server answers, or inside
    a successful JSON reply with a read error (`middle`) or a short stream (`eof`).
    `sent` is every send, with its key."""

    app: TestClient
    plan: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    sent: list[tuple[str, str, str | None]] = field(default_factory=list)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.sent.append((request.method, request.url.path, request.headers.get("idempotency-key")))
        planned = self.plan.get(_operation(request.method, request.url.path))
        drop = planned.pop(0) if planned else None
        if drop == "before":
            raise httpx.ConnectError("the connection was cut", request=request)
        transport: Any = self.app._transport  # Starlette's, typed on its own httpx
        served = transport.handle_request(request)
        served.read()
        if drop == "after":
            raise httpx.ReadTimeout("the answer was lost", request=request)
        if drop in ("middle", "eof"):
            assert served.is_success and len(served.content) > 1
            headers = httpx.Headers(served.headers)
            if drop == "eof":
                headers.pop("content-length", None)

            def prefix() -> Iterator[bytes]:
                yield served.content[: len(served.content) // 2]
                if drop == "middle":
                    raise httpx.ReadError("the answer stopped midstream", request=request)

            return httpx.Response(served.status_code, headers=headers, content=prefix())
        return httpx.Response(served.status_code, headers=served.headers, content=served.content)


_PATHS = {route: compile_path(route[1])[0] for route in OPERATIONS}


def _operation(method: str, path: str) -> tuple[str, str]:
    """A cut attaches to the actual method and template, including overlapping paths."""
    matches = [
        route for route, pattern in _PATHS.items() if method == route[0] and pattern.fullmatch(path)
    ]
    if not matches:
        return (method, path)
    if (method, path) in matches:
        return (method, path)
    assert len(matches) == 1, matches
    return matches[0]


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pauses `Retrying` takes, recorded in place of being taken."""
    pauses: list[float] = []
    monkeypatch.setattr(retrying, "_pause", pauses.append)
    return pauses


def agents(tmp_path: Path) -> list[Path]:
    base = tmp_path / "agents"
    shutil.copytree(MINI, base / "actions-mini")
    return [base]


@pytest.fixture(params=["tokens-off", "tokens-on"])
def served(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, AuditStore]]:
    """Open mode on each database, release tokens off and on."""
    if request.param == "tokens-on":
        monkeypatch.setenv(
            "MENDARI_RELEASE_KEY", base64.b64encode(secrets.token_bytes(32)).decode()
        )
        monkeypatch.setenv("MENDARI_PUBLIC_URL", ISSUER)
    app = create_app(db_path=db_target, agents_paths=agents(tmp_path))
    with TestClient(app) as app_client, AuditStore(db_target) as store:
        yield app_client, store


def kinds(store: AuditStore, decision_id: str) -> list[str]:
    with store._db.session(exclusive=False) as db:
        rows = db.all(
            "SELECT event FROM audit_events WHERE decision_id = ? ORDER BY seq", (decision_id,)
        )
    return [str(row["event"]) for row in rows]


def count(store: AuditStore, sql: str, params: tuple[Any, ...] = ()) -> int:
    with store._db.session(exclusive=False) as db:
        found = db.one(sql, params)
    return int(found["n"]) if found else 0


def events_of(store: AuditStore, event: str) -> int:
    return count(store, "SELECT COUNT(*) AS n FROM audit_events WHERE event = ?", (event,))


def through(app: TestClient, **plan: list[str]) -> tuple[Client, Dropping]:
    """A client of `app`, its answers dropped by `plan` (`decide=["after"]`: the operation of
    that name, as `OPERATIONS` names it)."""
    by_name = {name: key for key, name in OPERATIONS.items()}
    dropping = Dropping(app, {by_name[name]: list(drops) for name, drops in plan.items()})
    return Client(URL, transport=dropping), dropping


# -- every keyed operation -------------------------------------------------------------------------


def test_every_keyed_operation_of_the_api_is_a_call_of_the_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_registry_mount import served as registry_served
    from tests.test_registry_mount import sign_in_on
    from tests.test_registry_review import REVIEW_ORG, review_org
    from tests.test_written_routes import memberships

    keyed = {
        route for route, rule in ROUTES.items() if rule.policy in ("keyed", "in_write", "derived")
    }
    assert set(OPERATIONS) == keyed
    assert all(callable(getattr(Client, name)) for name in OPERATIONS.values())
    with TestClient(create_app(db_path=tmp_path / "a.db", agents_paths=agents(tmp_path))) as app:
        documented = app.get("/openapi.json").json()["paths"]
    # Blind grading is mounted only for an encrypted membership deployment.
    memberships(monkeypatch)
    monkeypatch.setenv("MENDARI_BACKEND_SERVICES", "on")
    monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
    monkeypatch.setenv("MENDARI_REGISTRY_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://mendari.test")
    with TestClient(create_app(db_path=tmp_path / "members.db")) as members:
        member_app: Any = members.app
        documented.update(member_app.openapi()["paths"])
    with monkeypatch.context() as registry_env:
        sign_in_on(registry_env)
        registry_env.setenv("MENDARI_REGISTRY", "on")
        registry_env.setenv("MENDARI_REGISTRY_REVIEW_ORG", REVIEW_ORG)
        db = str(tmp_path / "registry.db")
        review_org(db)
        with registry_served(db, tmp_path) as registry:
            documented.update(registry.app.openapi()["paths"])
    for method, template in keyed:
        assert method.lower() in documented[template], (method, template)
        op = documented[template][method.lower()]
        assert any(p["name"] == "Idempotency-Key" for p in op.get("parameters", [])), template


DROPS = [*JSON_DROPS, "before,after,after", "middle,eof"]


@pytest.mark.parametrize("drops", DROPS)
def test_a_decision_whose_answers_are_lost_is_one_decision(
    served: tuple[TestClient, AuditStore], drops: str
) -> None:
    app, store = served
    client, dropping = through(app, decide=drops.split(","))
    with client:
        answer = client.decide(AGENT, message(REFILL), key="synthetic-decide-lost")
    assert answer.status == 200 and answer.body["outcome"] == "AUTO"
    assert count(store, "SELECT COUNT(*) AS n FROM decisions") == 1
    assert kinds(store, answer.body["id"]).count("decision.created") == 1
    sends = [sent for sent in dropping.sent if sent[0] == "POST"]
    assert len(sends) == len(drops.split(",")) + 1
    assert {key for _, _, key in sends} == {"synthetic-decide-lost"}  # one key, every try
    # Whatever answer came last, a replay or the first, it is the decision's.
    assert answer.replayed is (drops != "before")


@pytest.mark.parametrize(
    ("operation", "drops"),
    [
        (op, drops)
        for op in ("ask_action", "start", "receipt", "hold", "lift")
        for drops in DROPS
        if op != "lift" or ("middle" not in drops and "eof" not in drops)
    ],
)
def test_each_keyed_write_whose_answers_are_lost_is_done_once(
    served: tuple[TestClient, AuditStore], operation: str, drops: str
) -> None:
    app, store = served
    plain = Client(URL, transport=Dropping(app))
    decided = plain.decide(AGENT, message(REFILL)).body
    contact = next(a for a in decided["actions"] if a["name"] == "send_template")
    client, _ = through(app, **{operation: drops.split(",")})
    with client, plain:
        if operation == "ask_action":
            asked = client.ask_action(AGENT, decided["id"], "assign_queue", {"queue": "refill"})
            assert asked.body["disposition"] == "released"
            proposed = [e for e in kinds(store, decided["id"]) if e == "action.proposed"]
            assert len(proposed) == 3  # the decision's two, and this one once
        elif operation == "start":
            begun = client.start(
                contact["id"],
                token=contact.get("release"),
                decision_id=None if "release" in contact else decided["id"],
            )
            assert begun.status == 200, begun.body
            assert kinds(store, decided["id"]).count("action.started") == 1
        elif operation == "receipt":
            begun = plain.start(
                contact["id"],
                token=contact.get("release"),
                decision_id=None if "release" in contact else decided["id"],
            )
            done = client.receipt(
                contact["id"],
                decision_id=decided["id"],
                start_id=begun.body["start_id"],
                outcome="done",
            )
            assert done.status == 200
            assert kinds(store, decided["id"]).count("action.effected") == 1
        elif operation == "hold":
            held = client.hold("a drill", agent_id=AGENT)
            assert held.status == 201
            assert events_of(store, "automation.held") == 1
        else:
            held = plain.hold("a drill", agent_id=AGENT)
            lifted = client.lift(held.body["id"])
            assert lifted.status == 204
            assert events_of(store, "automation.lifted") == 1


@pytest.mark.parametrize("point", ["db.commit.before", "db.commit.after"])
@pytest.mark.parametrize("operation", ["decide", "ask_action", "start", "hold"])
def test_a_keyed_write_cut_at_its_commit_is_done_once(
    served: tuple[TestClient, AuditStore], operation: str, point: str
) -> None:
    """The server's own commit cut once: before it (nothing kept, `503`, asked again) or after
    it (kept, its answer lost inside the server: looked up, or replayed when asked again)."""
    app, store = served
    reserved: list[str] = []

    class AcrossLease(Dropping):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            reply = super().handle_request(request)
            if reply.status_code == 409:
                # A cut after the reservation leaves its lease live. The test
                # skips sleeps, so advance that lease after verifying the
                # actual pending response instead of polling for minutes.
                assert operation == "decide" and point == "db.commit.after"
                assert not reserved and int(reply.headers["Retry-After"]) > 0
                assert reply.json()["error"] == "KeyConflict"
                with store._db.session(exclusive=False, counter=True) as db:
                    (owner,) = db.all(
                        "SELECT ids, generation, lease_until FROM idempotency_keys "
                        "WHERE state='reserved' AND result_kind='decision'"
                    )
                    assert owner["generation"] == 0 and owner["lease_until"] > 0
                    reserved.append(owner["ids"].split(" ")[0])
                    db.all(
                        "UPDATE idempotency_keys SET lease_until=0 "
                        "WHERE state='reserved' AND result_kind='decision'"
                    )
            return reply

    client = Client(URL, transport=AcrossLease(app))
    decided = client.decide(AGENT, message(REFILL)).body
    contact = next(a for a in decided["actions"] if a["name"] == "send_template")
    cut: list[str] = []

    def once(name: str, context: Mapping[str, Any]) -> None:
        if not cut:
            cut.append(name)
            raise StoreBusy("statement")

    calls: dict[str, Callable[[], Answer]] = {
        "decide": lambda: client.decide(AGENT, message(VISIT)),
        "ask_action": lambda: client.ask_action(
            AGENT, decided["id"], "assign_queue", {"queue": "refill"}
        ),
        "start": lambda: client.start(
            contact["id"],
            token=contact.get("release"),
            decision_id=None if "release" in contact else decided["id"],
        ),
        "hold": lambda: client.hold("a drill", agent_id=AGENT),
    }
    before = count(store, "SELECT COUNT(*) AS n FROM audit_events")
    with client, failpoints.install({point: once}):
        answer = calls[operation]()
    assert cut == [point]
    assert answer.status in (200, 201), answer.body
    added = count(store, "SELECT COUNT(*) AS n FROM audit_events") - before
    # One write's events, once: a decision's record (`decision.created`, its proposals and the
    # texts it holds), an action's proposal, a start, a hold.
    if operation == "decide":
        assert count(store, "SELECT COUNT(*) AS n FROM decisions") == 2
        if reserved:
            assert reserved == [answer.body["id"]]
    else:
        assert added == 1, (operation, point, added)
    assert store.verify()["ok"] is True


# -- the deadline, and a key in progress -----------------------------------------------------------


def test_a_keyed_call_is_asked_again_past_tries_until_its_deadline(
    monkeypatch: pytest.MonkeyPatch, no_waits: list[float]
) -> None:
    clock = [0.0]
    monkeypatch.setattr(retrying, "_now", lambda: clock[0])

    def wait(seconds: float) -> None:
        no_waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(retrying, "_pause", wait)
    answers = [httpx.Response(503, headers={"retry-after": "2"})] * 5 + [
        httpx.Response(409, headers={"retry-after": "30"}, json={"error": "KeyConflict"}),
        httpx.Response(429, headers={"retry-after": "1"}),
        httpx.Response(200, json={"ok": True}),
    ]
    sent: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("idempotency-key"))
        return answers[min(len(sent), len(answers)) - 1]

    transport = Retrying(httpx.MockTransport(answer))
    with httpx.Client(transport=transport) as http:
        done = http.post("https://engine.test/api/holds", json={}, headers={"Idempotency-Key": "k"})
    assert done.status_code == 200 and len(sent) == 8 > TRIES
    assert set(sent) == {"k"} and no_waits == [2.0] * 5 + [30.0, 1.0]
    # Without a key: three tries, as before.
    sent.clear()
    with httpx.Client(transport=Retrying(httpx.MockTransport(answer))) as http:
        answers[:] = [httpx.Response(503, headers={"retry-after": "1"})] * 9
        assert http.post("https://engine.test/api/holds", json={}).status_code == 503
    assert len(sent) == TRIES
    # A keyed call that never succeeds stops at its deadline with the last answer.
    sent.clear()
    clock[0] = 0.0
    with httpx.Client(transport=Retrying(httpx.MockTransport(answer), deadline_s=20)) as http:
        last = http.post("https://engine.test/x", json={}, headers={"Idempotency-Key": "k"})
    assert last.status_code == 503 and clock[0] == 20 and len(sent) == 21  # 1 s apart


def test_a_keyed_call_whose_answer_never_comes_backs_off_until_its_deadline(
    monkeypatch: pytest.MonkeyPatch, no_waits: list[float]
) -> None:
    clock = [0.0]
    monkeypatch.setattr(retrying, "_now", lambda: clock[0])

    def wait(seconds: float) -> None:
        no_waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(retrying, "_pause", wait)
    sent: list[str | None] = []

    def cut(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("idempotency-key"))
        raise httpx.ReadTimeout("no answer", request=request)

    transport = Retrying(httpx.MockTransport(cut), deadline_s=DEADLINE_S)
    with httpx.Client(transport=transport) as http, pytest.raises(httpx.ReadTimeout):
        http.post("https://engine.test/x", json={}, headers={"Idempotency-Key": "k"})
    assert clock[0] <= DEADLINE_S and set(sent) == {"k"} and len(sent) > TRIES
    # Each pause is drawn from the upper half of its ceiling, doubling to the longest wait.
    for attempt, pause in enumerate(no_waits):
        ceiling = min(retrying.LONGEST_WAIT_S, retrying.BACKOFF_FIRST_S * 2**attempt)
        assert ceiling / 2 <= pause <= ceiling


def test_a_409_for_a_key_in_progress_is_waited_out_and_the_key_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another claimant (a crashed instance) holds the key, its lease short: the client is
    answered `409` with `Retry-After`, waits, and is answered by the takeover's work."""
    import time

    monkeypatch.setattr(retrying, "_pause", lambda seconds: time.sleep(min(seconds, 0.2)))
    db = tmp_path / "keys.db"
    app = create_app(db_path=db, agents_paths=agents(tmp_path))
    key = "synthetic-key-in-progress"
    body = {"reason": "a drill", "agent_id": AGENT, "agent_digest": None}
    scope = KeyScope("default", "open")
    secret = idempotency.derived_key(b"")
    with TestClient(app) as served_app, AuditStore(db) as store:
        print_ = idempotency.fingerprint(
            secret, "POST", "/api/holds", {}, [], json.dumps(body).encode()
        )
        row, ours = store.idempotency.reserve(
            scope,
            idempotency.key_hash(secret, "default", "open", key),
            fingerprint=print_,
            route="POST /api/holds",
            result_kind="hold",
            ids=(),
            lease_s=1.5,
        )
        assert ours and row.live
        dropping = Dropping(served_app)
        with Client(URL, transport=dropping) as client:
            held = client.hold("a drill", agent_id=AGENT, key=key)
        assert held.status == 201
        answered = [path for method, path, _ in dropping.sent if method == "POST"]
        assert len(answered) >= 2  # a 409, waited out, then the work
        assert events_of(store, "automation.held") == 1


# -- release tokens --------------------------------------------------------------------------------


@pytest.fixture
def signing(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, AuditStore]]:
    monkeypatch.setenv("MENDARI_RELEASE_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    monkeypatch.setenv("MENDARI_PUBLIC_URL", ISSUER)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=agents(tmp_path))) as app,
        AuditStore(db_target) as store,
    ):
        yield app, store


def test_a_replay_without_its_token_is_followed_by_a_fresh_ask_not_refused(
    signing: tuple[TestClient, AuditStore],
) -> None:
    app, _store = signing
    with Client(URL, transport=Dropping(app)) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        args = {"queue": "refill"}
        first = client.ask_action(AGENT, decided["id"], "assign_queue", args, key="k-ask")
        assert first.claims is not None and not first.replayed
        again = client.ask_action(AGENT, decided["id"], "assign_queue", args, key="k-ask")
        # The replay carried no token (`not_replayed`): asked again under a new key, judged now.
        assert again.claims is not None and again.key != "k-ask" and not again.replayed
        assert again.body["repeated"] is True and again.claims["salt"] != first.claims["salt"]
        assert again.claims["rel"] == first.claims["rel"]


def test_a_fresh_ask_whose_answer_was_lost_is_asked_afresh_again_not_refused(
    signing: tuple[TestClient, AuditStore],
) -> None:
    # The fresh ask after a replay loses its answer; its resend, under its own key, is a replay
    # again (`not_replayed`): the client asks afresh once more and gets its token (CI's retries
    # job met this at a tenth of answers dropped).
    app, _store = signing
    route = ("POST", "/api/agents/{namespace}/{name}/actions")
    dropping = Dropping(app)
    with Client(URL, transport=dropping) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        args = {"queue": "refill"}
        first = client.ask_action(AGENT, decided["id"], "assign_queue", args, key="k-lost")
        assert first.claims is not None
        dropping.plan[route] = ["pass", "after"]  # the replay passes, the fresh ask's answer lost
        again = client.ask_action(AGENT, decided["id"], "assign_queue", args, key="k-lost")
        assert again.claims is not None and not again.replayed
        keys = [key for method, path, key in dropping.sent if path.endswith("/actions")]
        assert len(set(keys)) == 3  # k-lost, the lost fresh ask's (sent twice), the last fresh ask


def test_a_replay_marked_not_replayed_without_end_is_refused_after_the_fresh_asks(
    signing: tuple[TestClient, AuditStore],
) -> None:
    # A party on the path that strips every token and marks every answer a replay gets the
    # client to ask afresh a bounded number of times, then the answer is refused.
    app, _ = signing

    def as_replay(body: dict[str, Any]) -> None:
        body.pop("release", None)
        body["replay"] = {"unavailable": {"release": "not_replayed"}}

    tampering = Tampering(app)
    with Client(URL, transport=tampering) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        args = {"queue": "refill"}
        assert client.ask_action(AGENT, decided["id"], "assign_queue", args).claims
        tampering.answer = as_replay
        with pytest.raises(ReleaseDowngraded):
            client.ask_action(AGENT, decided["id"], "assign_queue", args)
    asks = [path for method, path, _ in tampering.sent if path.endswith("/actions")]
    assert len(asks) == 1 + 1 + client_module.FRESH_ASKS


@dataclass
class Tampering(Dropping):
    """`Dropping`, with each `/actions` request's body passed through `ask` and each answer's
    through `answer` on the way (a party on the path), where they are set."""

    ask: Callable[[dict[str, Any]], None] | None = None
    answer: Callable[[dict[str, Any]], None] | None = None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/actions"):
            return super().handle_request(request)
        if self.ask is not None:
            sent = json.loads(request.read())
            self.ask(sent)
            headers = {k: v for k, v in request.headers.items() if k != "content-length"}
            request = httpx.Request(request.method, request.url, headers=headers, json=sent)
        response = super().handle_request(request)
        if self.answer is None:
            return response
        body = json.loads(response.read())
        self.answer(body)
        return httpx.Response(response.status_code, json=body)


def _strip(*fields: str) -> Callable[[dict[str, Any]], None]:
    def strip(body: dict[str, Any]) -> None:
        for name in fields:
            body.pop(name, None)

    return strip


def test_a_released_answer_stripped_of_its_token_is_refused_once_tokens_were_seen(
    signing: tuple[TestClient, AuditStore],
) -> None:
    app, _ = signing
    ran: list[str] = []
    tampering = Tampering(app)
    with Client(URL, transport=tampering) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        args = {"queue": "refill"}
        assert client.ask_action(AGENT, decided["id"], "assign_queue", args).claims
        for fields in (("release",), ("release", "check")):
            tampering.answer = _strip(*fields)
            with pytest.raises(ReleaseDowngraded):
                client.ask_action(AGENT, decided["id"], "assign_queue", args)
            # Nor is an online action run on such an answer: no start taken, no effect called.
            with pytest.raises(ReleaseDowngraded):
                client.run_action(decided, "send_template", ran.append)
    assert ran == []
    assert not [path for _, path, _ in tampering.sent if path.endswith("/start")]
    # A client that never saw a token takes the answer for tokens off, but runs nothing whose
    # answer does not say how it is checked.
    tampering.answer = _strip("release")
    with Client(URL, transport=tampering) as fresh:
        asked = fresh.ask_action(AGENT, decided["id"], "assign_queue", args)
        assert asked.claims is None and asked.body["disposition"] == "released"
        tampering.answer = _strip("release", "check")
        with pytest.raises(ReleaseRefused) as refused:
            fresh.run_action(decided, "send_template", ran.append)
        assert refused.value.code == "check"

        def unheld(body: dict[str, Any]) -> None:
            body.update(disposition="released", reason="automated")
            body.pop("check", None)

        waits = fresh.decide(AGENT, message(VISIT)).body
        tampering.answer = unheld
        with pytest.raises(ReleaseRefused):
            fresh.run_action(waits, "send_reply", ran.append)
    assert ran == []


def test_a_pinned_key_expects_a_token_from_the_first_released_answer(
    signing: tuple[TestClient, AuditStore],
) -> None:
    """A key given by hand says tokens are on there: the first answer stripped is refused."""
    app, _ = signing
    with Client(URL, transport=Dropping(app)) as other:
        published = other._key_set()
    assert published is not None
    tampering = Tampering(app, answer=_strip("release"))
    with Client(URL, transport=tampering, pinned=_releases.entry_of(published)) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        with pytest.raises(ReleaseDowngraded):
            client.ask_action(AGENT, decided["id"], "assign_queue", {"queue": "refill"})


def test_an_online_action_rewritten_offline_on_the_way_is_refused_by_its_token(
    signing: tuple[TestClient, AuditStore],
) -> None:
    """How an action is checked is read from its token (`chk`), not from the answer's `check`:
    an online action made to look offline takes no start and is not run."""
    app, _ = signing
    ran: list[str] = []

    def offline(body: dict[str, Any]) -> None:
        if body.get("check") == "online":
            body["check"] = "offline"

    tampering = Tampering(app, answer=offline)
    with Client(URL, transport=tampering) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        with pytest.raises(ReleaseRefused) as refused:
            client.run_action(decided, "send_template", ran.append)
    assert refused.value.code == "other_check" and ran == []
    assert not [path for _, path, _ in tampering.sent if path.endswith("/start")]


def test_a_token_is_checked_against_the_arguments_asked_with_not_an_echo(
    signing: tuple[TestClient, AuditStore],
) -> None:
    """The request's arguments changed on the way: the token is for the changed ones, and an
    echo of them in the answer does not make it the runner's."""
    app, _ = signing

    def refill(sent: dict[str, Any]) -> None:
        sent["arguments"] = {"queue": "refill"}

    for echo in (None, {"queue": "refill"}):
        answer = None if echo is None else (lambda body, e=echo: body.update(arguments=e))
        with Client(URL, transport=Tampering(app, ask=refill, answer=answer)) as client:
            decided = client.decide(AGENT, message(REFILL)).body
            with pytest.raises(ReleaseRefused) as refused:
                client.ask_action(AGENT, decided["id"], "assign_queue", {"queue": "scheduling"})
        assert refused.value.code == "other_arguments"
    # Untouched, the arguments the answer may echo are the ones asked with.
    with Client(URL, transport=Dropping(app)) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        asked = client.ask_action(AGENT, decided["id"], "assign_queue", {"queue": "refill"})
        assert asked.claims is not None


def test_a_token_from_a_key_the_pin_does_not_hold_is_refused_and_the_set_read_once_a_minute(
    signing: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = signing
    other = Client(URL, transport=Dropping(app))
    published = other._key_set()
    assert published is not None
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from mendari import release_format as rf

    stranger = Ed25519PrivateKey.generate().public_key()
    pinned = rf.Trusted(ISSUER, {rf.key_id(stranger): stranger})
    clock = [1000.0]
    monkeypatch.setattr(_releases, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(client_module, "_monotonic", lambda: clock[0])
    dropping = Dropping(app)
    with Client(URL, transport=dropping, pinned=pinned) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        for _ in range(2):
            with pytest.raises(ReleaseRefused) as refused:
                client.ask_action(AGENT, decided["id"], "assign_queue", {"queue": "refill"})
            assert refused.value.code == "unknown_key"
        reads = [path for _, path, _ in dropping.sent if path.endswith("mendari-release-keys")]
        assert len(reads) == 1  # read again for the unknown key once, not on the second
        clock[0] += _releases.REFETCH_S
        with pytest.raises(ReleaseRefused):
            client.ask_action(AGENT, decided["id"], "assign_queue", {"queue": "refill"})
        reads = [path for _, path, _ in dropping.sent if path.endswith("mendari-release-keys")]
        assert len(reads) == 2
    other.close()


def test_an_offline_action_is_not_run_once_its_token_is_older_than_its_lifetime(
    signing: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token's age is judged on the runner's monotonic clock as well as on its wall clock:
    a runner that stalls past the lifetime does not run the action."""
    app, _ = signing
    clock = [1000.0]
    monkeypatch.setattr(_releases, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(client_module, "_monotonic", lambda: clock[0])
    ran: list[str] = []

    def stalls(effect_key: str) -> None:
        ran.append(effect_key)

    with Client(URL, transport=Dropping(app)) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        original = client.ask_action

        def ask_then_stall(*args: Any, **kwargs: Any) -> Answer:
            asked = original(*args, **kwargs)
            clock[0] += 61
            return asked

        monkeypatch.setattr(client, "ask_action", ask_then_stall)
        with pytest.raises(ReleaseRefused) as refused:
            client.run_action(decided, "draft_reply", stalls)
    assert refused.value.code == "expired" and ran == []


# -- running an action -----------------------------------------------------------------------------


@pytest.mark.parametrize("drop", ["after", "middle", "eof"])
def test_a_recovered_release_requires_a_new_judgment_after_a_hold(
    served: tuple[TestClient, AuditStore], drop: str
) -> None:
    app, store = served
    effects: list[str] = []
    holds: list[str] = []

    def effect(effect_key: str) -> None:
        effects.append(effect_key)

    class HoldAfterFirst(Dropping):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            try:
                return super().handle_request(request)
            finally:
                if not holds and request.url.path.endswith("/actions"):
                    with Client(URL, transport=Dropping(app)) as owner:
                        holds.append(owner.hold("a drill", agent_id=AGENT).body["id"])

    route = ("POST", "/api/agents/{namespace}/{name}/actions")
    transport = HoldAfterFirst(app, {route: [drop]})
    with Client(URL, transport=transport) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        result = client.run_action(decided, "assign_queue", effect, arguments={"queue": "refill"})
    assert not effects and not result.ran
    assert (result.disposition, result.reason) == ("blocked", "not_automated")
    keys = [key for _, path, key in transport.sent if path.endswith("/actions")]
    assert len(keys) == 3 and keys[0] == keys[1] != keys[2]
    assert len(holds) == 1 and store.verify()["ok"]


def test_a_first_use_runner_never_executes_an_exhausted_series_of_replayed_releases(
    served: tuple[TestClient, AuditStore],
) -> None:
    app, store = served
    attempts = client_module.FRESH_ASKS + 1
    client, transport = through(app, ask_action=["after", "pass"] * attempts)
    effects: list[str] = []

    def effect(effect_key: str) -> None:
        effects.append(effect_key)

    with client:
        decided = client.decide(AGENT, message(REFILL)).body
        with pytest.raises(ReleaseRefused) as refused:
            client.run_action(decided, "assign_queue", effect, arguments={"queue": "refill"})
    assert refused.value.code == "replayed" and not effects
    keys = [key for _, path, key in transport.sent if path.endswith("/actions")]
    assert len(keys) == 2 * attempts and len(set(keys)) == attempts
    assert keys[::2] == keys[1::2]
    assert store.verify()["ok"]


def test_a_caller_can_still_read_an_explicit_historical_unsigned_action(
    db_target: str, tmp_path: Path
) -> None:
    with (
        TestClient(create_app(db_path=db_target, agents_paths=agents(tmp_path))) as app,
        Client(URL, transport=Dropping(app)) as client,
    ):
        decision = client.decide(AGENT, message(REFILL)).body
        args = {"queue": "refill"}
        first = client.ask_action(AGENT, decision["id"], "assign_queue", args, key="history")
        client.hold("a drill", agent_id=AGENT)
        history = client.ask_action(AGENT, decision["id"], "assign_queue", args, key="history")
        assert history.replayed and history.key == first.key and not history.claims
        assert history.body["disposition"] == first.body["disposition"] == "released"
        assert history.body["id"] == first.body["id"]


def test_run_action_runs_each_action_once_an_online_one_under_its_start_with_its_receipt(
    served: tuple[TestClient, AuditStore],
) -> None:
    app, store = served
    client, dropping = through(
        app, ask_action=["after"], start=["after"], receipt=["before", "after"]
    )
    effects: dict[str, int] = {}

    def effect(effect_key: str) -> str:
        effects[effect_key] = effects.get(effect_key, 0) + 1
        return "done"

    with client:
        decided = client.decide(AGENT, message(REFILL)).body
        contact = client.run_action(decided, "send_template", effect)
        draft = client.run_action(decided, "draft_reply", effect)
        # Asked to run again, the online action is not: its start was taken.
        again = client.run_action(decided, "send_template", effect)
    assert (contact.ran, contact.check, contact.outcome) == (True, "online", "done")
    assert contact.start_id is not None
    assert (draft.ran, draft.check, draft.start_id) == (True, "offline", None)
    assert (again.ran, again.disposition, again.reason) == (False, "not_started", "started")
    assert effects == {contact.action_id: 1, draft.action_id: 1}
    trail = kinds(store, decided["id"])
    assert trail.count("action.started") == 1 and trail.count("action.effected") == 1
    starts = [path for method, path, _ in dropping.sent if path.endswith("/start")]
    assert len(starts) == 3  # the first and its resend after the lost answer, then the repeat


def test_run_action_runs_nothing_not_released_and_reports_an_effect_that_failed(
    served: tuple[TestClient, AuditStore],
) -> None:
    app, store = served
    ran: list[str] = []
    with Client(URL, transport=Dropping(app)) as client:
        waits = client.decide(AGENT, message(VISIT)).body
        held = client.run_action(waits, "send_reply", ran.append)
        assert (held.ran, held.disposition) == (False, "held") and ran == []
        decided = client.decide(AGENT, message(REFILL)).body

        def breaks(effect_key: str) -> None:
            raise RuntimeError("the runner's system was down")

        with pytest.raises(RuntimeError):
            client.run_action(decided, "send_template", breaks)
    with store._db.session(exclusive=False) as db:
        rows = db.all(
            "SELECT payload FROM audit_events WHERE event = 'action.effected' AND decision_id = ?",
            (decided["id"],),
        )
    assert [json.loads(row["payload"])["outcome"] for row in rows] == ["unknown"]


def test_a_start_refused_under_a_stop_runs_nothing(
    served: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold set between the ask and the start: the start is refused, the effect never runs."""
    app, _ = served
    ran: list[str] = []
    with Client(URL, transport=Dropping(app)) as client:
        decided = client.decide(AGENT, message(REFILL)).body
        original = client.ask_action

        def ask_then_hold(*args: Any, **kwargs: Any) -> Answer:
            asked = original(*args, **kwargs)
            client.hold("a drill", agent_id=AGENT)
            return asked

        monkeypatch.setattr(client, "ask_action", ask_then_hold)
        stopped = client.run_action(decided, "send_template", ran.append)
    assert (stopped.ran, stopped.disposition, stopped.reason) == (
        False,
        "not_started",
        "not_automated",
    )
    assert ran == []


def test_a_failed_call_is_an_error_naming_its_status_and_reason(
    served: tuple[TestClient, AuditStore],
) -> None:
    app, _ = served
    with Client(URL, transport=Dropping(app)) as client, pytest.raises(CallFailed) as failed:
        client.lift("no-such-hold")
    assert failed.value.answer.status == 404


# -- what the client stands on ---------------------------------------------------------------------


def test_the_client_imports_only_the_retry_policy_and_the_release_and_log_formats() -> None:
    import sys

    allowed = {"mendari.retrying", "mendari.release_format", "mendari.log_format", "mendari.client"}
    for path in sorted((ROOT / "src" / "mendari" / "client").glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module == "mendari":
                names = [f"mendari.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if name.split(".")[0] == "mendari":
                    assert any(name == a or name.startswith(a + ".") for a in allowed), name
                else:
                    root = name.split(".")[0]
                    assert root in sys.stdlib_module_names | {"__future__", "httpx"}, name


def test_an_answer_past_its_cap_is_refused_as_it_comes_never_held_whole() -> None:
    """Whatever answers at the engine's address cannot fill the runner's memory within the
    timeout: an answer is read as it comes and no further than `MAX_ANSWER_BYTES` (16 MiB, far
    above any of the engine's), past it `AnswerTooLarge`. Of 64 parts of 1 MiB, the 17th is
    the last taken."""
    taken: list[int] = []

    def endless() -> Iterator[bytes]:
        for _ in range(64):
            taken.append(1)
            yield b" " * 2**20

    def huge(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=endless())

    with (
        Client(URL, transport=httpx.MockTransport(huge)) as client,
        pytest.raises(AnswerTooLarge, match="16777216 bytes at most"),
    ):
        client.lift("h-1")
    assert len(taken) == 17
    assert client_module.MAX_ANSWER_BYTES == 16 * 2**20


@pytest.mark.parametrize(("budget", "tries"), [(60, 1), (130, 2)])
def test_an_answer_trickled_a_byte_at_a_time_ends_at_the_client_s_timeout(
    monkeypatch: pytest.MonkeyPatch, budget: int, tries: int
) -> None:
    """httpx's timeout bounds each read, never the whole answer: an engine (or what answers at
    its address) that sends a byte a little inside it is cut off once the body has taken longer
    than the client's timeout (60 s) in all. On the client's clock moved by hand, a byte every
    5 s: the answer of 100 bytes would take 500 s. Each try ends at the 13th byte.
    A second try must fit the caller's total budget and keep the same request key."""
    now = [0.0]
    sent: list[int] = []
    keys: list[str] = []
    monkeypatch.setattr(client_module, "_monotonic", lambda: now[0])
    monkeypatch.setattr(retrying, "_now", lambda: now[0])

    def wait(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(retrying, "_pause", wait)

    def trickle() -> Iterator[bytes]:
        for byte in b"{}".ljust(100):
            now[0] += 5.0
            sent.append(1)
            yield bytes([byte])

    def slow(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotency-key"])
        return httpx.Response(200, content=trickle())

    with (
        Client(URL, transport=httpx.MockTransport(slow), deadline_s=budget) as client,
        pytest.raises(httpx.ReadTimeout, match="took longer than 60 s"),
    ):
        client.lift("h-1")
    assert len(sent) == 13 * tries
    assert len(keys) == tries and len(set(keys)) == 1


@pytest.mark.parametrize("lost", DROPS)
def test_outcome_retry_reconstructs_the_event_and_preserves_a_later_correction(
    served: tuple[TestClient, AuditStore], lost: str
) -> None:
    app, store = served
    client, transport = through(app, outcome=lost.split(","))
    with client:
        decision = client.decide(AGENT, message(REFILL)).body["id"]
        first = client.outcome(decision, "refill", source="ehr", key="first-outcome")
        assert first.status == 200 and first.body["final_label"] == "refill"
        later = client.outcome(decision, "appointment", source="ehr", key="correction")
        assert later.status == 200
        again = client.outcome(decision, "refill", source="ehr", key="first-outcome")
        assert again.replayed and again.body["final_label"] == "refill"
        assert again.body["id"] == decision and again.body["recorded_by"] == "open mode"
        assert again.body["replay"] == {"complete": True, "unavailable": {}}
    assert events_of(store, "outcome.recorded") == 2
    last = store.get(decision)
    assert last and last["observed_label"] == "appointment" and store.verify()["ok"]
    assert sum(key == "first-outcome" for _, _, key in transport.sent) == len(lost.split(",")) + 2


def test_keyed_outcome_binds_the_right_request_and_scoped_event(
    served: tuple[TestClient, AuditStore],
) -> None:
    app, store = served
    first = app.post(f"/api/agents/{AGENT}/decide", json=message(REFILL)).json()
    second = app.post(f"/api/agents/{AGENT}/decide", json=message(REFILL)).json()
    path = f"/api/audit/{first['id']}/outcome"
    one = {"final_label": "refill", "source": "ehr"}
    headers = {"Idempotency-Key": "one-outcome"}
    assert app.post(path, json=one, headers=headers).status_code == 200
    assert app.post(path, json={**one, "source": "other"}, headers=headers).status_code == 422
    assert (
        app.post(f"/api/audit/{second['id']}/outcome", json=one, headers=headers).status_code == 422
    )
    assert app.post(path, json=one, headers=headers).headers["Idempotent-Replayed"] == "true"
    assert events_of(store, "outcome.recorded") == 1
    with store._db.session(exclusive=False) as db:
        row = db.one("SELECT ids FROM idempotency_keys WHERE result_kind = 'outcome'")
        assert row and len(row["ids"].split()) == 3 and "refill" not in row["ids"]
        db.all(
            "UPDATE idempotency_keys SET ids = ? WHERE result_kind = 'outcome'",
            (row["ids"][:-64] + "0" * 64,),
        )
    assert app.post(path, json=one, headers=headers).status_code == 410
    assert events_of(store, "outcome.recorded") == 1


@pytest.mark.parametrize("lost", DROPS)
def test_retries_an_erasure_with_one_original_verdict(
    served: tuple[TestClient, AuditStore], lost: str
) -> None:
    app, store = served
    client, transport = through(app, erase=lost.split(","))
    with client:
        decision = client.decide(AGENT, message(VISIT)).body["id"]
        client.feedback(decision, "down", reporter="staff", note="first note")
        first = client.erase(decision, reason="request", key="first-erasure")
        assert first.replayed == (lost != "before")
        assert first.body["notes"] and first.body["still_in_chain"]
        client.feedback(decision, "up", reporter="staff", note="second note")
        again = client.erase(decision, reason="request", key="first-erasure")
        assert again.replayed and again.body["notes"] == first.body["notes"]
        assert again.body["erased_at"] == first.body["erased_at"]
    assert sum(key == "first-erasure" for _, _, key in transport.sent) == len(lost.split(",")) + 2
    assert kinds(store, decision).count("note.erased") == len(first.body["notes"])
    assert store.verify(notes=True)["ok"]


@pytest.mark.parametrize("lost", DROPS)
def test_feedback_and_review_retry_lost_responses_with_one_verdict(
    served: tuple[TestClient, AuditStore], lost: str
) -> None:
    app, store = served
    client, transport = through(app, review=lost.split(","), feedback=lost.split(","))
    with client:
        result = client.decide(AGENT, message(VISIT)).body
        decision = result["id"]
        assert result["outcome"] == "HUMAN_REVIEW"
        prior = client.feedback(decision, "up", reporter="staff", key="rating-before")
        assert prior.body["rating"] == "up"
        rating = client.feedback(
            decision, "down", reporter="staff", key="rating-after", note="changed my mind"
        )
        assert rating.body["replaces"] == prior.body["id"]
        reviewed = client.review(decision, "appointment", reviewer="staff", key="verdict")
        assert reviewed.replayed == (lost != "before")
        assert len(reviewed.body["actions"]) >= 1
        again = client.review(decision, "appointment", reviewer="staff", key="verdict")
        assert again.replayed and again.body["actions"] == reviewed.body["actions"]
        assert all("release" not in item for item in again.body["actions"])
        assert sum(k == "verdict" for _, _, k in transport.sent) == len(lost.split(",")) + 2
    assert kinds(store, decision).count("feedback.recorded") == 2
    assert kinds(store, decision).count("review.resolved") == 1
    assert store.verify()["ok"]
