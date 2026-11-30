# SPDX-License-Identifier: Apache-2.0
"""The routes the re-check found answering `503` with a `Retry-After` after their work was kept
(ADR-0029, re-check R2), each sent through the repository's own retrying transport
(`mendari/retrying.py`), as the sandbox's CDS client, `mendari push` and the console send them:

- **A CDS order hook** decides and records each draft order in turn. Busy once it has recorded
  some, it answers `200` with their cards and a card that names the orders it did not decide,
  which nothing sends again: it answered `503`, was sent again, and recorded the first order
  twice (three decisions for two orders). Busy before it recorded any, it is a `503` to send
  again, and nothing was kept.
- **A store's new version** (an upload, an upload in parts, a copy, an edit, an agent added
  from a registry) is answered from what its transaction wrote: it read the version back, and
  a busy store there answered `503` for a version kept, so that the upload sent again was told
  `409`. **An upload in parts** keeps its parts until its archive is kept or refused, so that a
  busy store that keeps the version from being made leaves it whole, to be finished again; so
  does **a dataset uploaded in parts**.
- **The registry's publish, review, recall and deletion** are answered from what their
  transaction wrote, with no read after the commit: a publish read back busy was answered `503`,
  sent again and refused `409` ("versions are immutable") while the version was published.

The machine that holds every other route to it is `tests/test_kept_work.py`."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari.core import decision as decision_module
from mendari.core.agent import load_agent
from mendari.core.agent_store import AgentStore
from mendari.core.audit import AuditStore
from mendari.core.db import PostgresBackend, SqliteBackend, keeping, kept
from mendari.core.decision import Decision
from mendari.core.registry import resolve_agent
from mendari.errors import DecisionUnrecorded, StoreBusy, WriterFenced
from mendari.hub import archive, yank
from mendari.hub.registry import REVIEWER, RegistryStore
from mendari.retrying import Retrying
from mendari.server.app import create_app
from mendari.server.store_routes import _detail
from mendari.standards import cds_hooks
from tests.conftest import CHART_DIR, Registry, security_lines
from tests.support.chart_fixture import ORDERS_SERVICE, draft, order_hook, order_sign
from tests.support.fixture_records import SHOWCASE
from tests.test_store_uploads import ORG_A, Store, agent_dir, store_world


class Seen(httpx.BaseTransport):
    """A test client's own transport, each answer it gives noted: what a retrying caller saw."""

    def __init__(self, inner: Any) -> None:  # the test client's (Starlette's own httpx)
        self.inner = inner
        self.answers: list[tuple[int, str]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        got = self.inner.handle_request(request)
        body = got.read()
        self.answers.append((got.status_code, got.headers.get("retry-after", "")))
        return httpx.Response(got.status_code, headers=got.headers, content=body)


def retrying(client: TestClient, **headers: str) -> tuple[httpx.Client, Seen]:
    """An httpx client on `client`'s app through `Retrying`, as Mendari's own callers are."""
    seen = Seen(client._transport)
    http = httpx.Client(
        base_url=str(client.base_url), transport=Retrying(seen), headers=headers or None
    )
    return http, seen


def busy_once_kept(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every session a request opens once its work kept a write (`core/db.py` `kept`) meets a
    busy store, on both databases: the case the re-check found, a store that becomes busy after
    the commit. The list gets the name of each session refused."""
    refused: list[str] = []
    for backend in (SqliteBackend, PostgresBackend):
        for name in ("session", "atomic", "snapshot"):
            real = getattr(backend, name)

            def method(
                self: Any, *args: Any, _real: Any = real, _name: str = name, **kw: Any
            ) -> Any:
                if kept():
                    refused.append(_name)
                    raise StoreBusy("statement")
                return _real(self, *args, **kw)

            monkeypatch.setattr(backend, name, method)
    return refused


def busy_at(monkeypatch: pytest.MonkeyPatch, owner: type, name: str, calls: set[int]) -> list[int]:
    """`owner.name` meets a busy store at the calls numbered in `calls` (from 1)."""
    real = getattr(owner, name)
    made: list[int] = []

    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        made.append(1)
        if len(made) in calls:
            raise StoreBusy("statement")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(owner, name, method)
    return made


# -- a CDS order hook ------------------------------------------------------------------------


@pytest.fixture
def orders_app(db_target: str, tmp_path: Path) -> Iterator[TestClient]:
    order_sign(tmp_path / "agents")
    served = [CHART_DIR.parent, tmp_path / "agents"]
    with TestClient(create_app(db_path=db_target, agents_paths=served)) as client:
        yield client


def two_orders() -> dict[str, Any]:
    return order_hook(SHOWCASE, {**draft(SHOWCASE), "id": "sr0"}, {**draft(SHOWCASE), "id": "sr1"})


@pytest.mark.parametrize("busy", ["unrecorded", "store"])
def test_an_order_hook_busy_after_recording_an_order_answers_its_cards_and_names_the_rest(
    busy: str,
    orders_app: TestClient,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Its second order's decision is not recorded (the store stayed busy until its deadline),
    or the store is busy before it is made (its quota's count): the hook answers once, `200`,
    with the first order's card and a card naming the order not decided, and one decision is
    recorded for it. It answered `503`, was sent again, and recorded the first order twice."""
    real = Decision.decide_fhir
    calls: list[int] = []

    def decide_fhir(self: Decision, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            if busy == "unrecorded":
                raise DecisionUnrecorded("a-decision", "lock")
            raise StoreBusy("connection")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide_fhir", decide_fhir)
    http, seen = retrying(orders_app)
    with http:
        answer = http.post(ORDERS_SERVICE, json=two_orders())
    assert [status for status, _ in seen.answers] == [200], seen.answers
    cards = answer.json()["cards"]
    assert [card["summary"] for card in cards][-1] == cds_hooks.NOT_DECIDED_SUMMARY
    rest = cards[-1]
    assert rest["indicator"] == "warning" and "suggestions" not in rest
    assert "decided 1 of 2" in rest["detail"] and "- ServiceRequest/sr1" in rest["detail"]
    assert len(cards) == 2 and cards[0]["uuid"]  # the first order's own card
    with AuditStore(db_target) as store:
        assert len(store.query(limit=10)) == 1
    said = [line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"]
    events = [line["event"] for line in said]
    assert "store.partial" in events
    if busy == "unrecorded":
        assert "decide.unrecorded" in events


def test_an_order_hook_fenced_after_recording_an_order_says_so_and_logs_it(
    orders_app: TestClient,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A newer release migrates the database between the two orders (`WriterFenced`): the hook
    answers once, `200`, with the first order's card and a card naming the second. A fenced
    engine is not a busy one: the card says this Mendari may not write to its database, not that
    it was busy (re-check 2, N3), and the security log says the answer kept part of its work and
    why (`store.partial`, `fenced`), where it said nothing."""
    real = Decision.decide_fhir
    calls: list[int] = []

    def decide_fhir(self: Decision, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise WriterFenced("engine")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide_fhir", decide_fhir)
    capsys.readouterr()
    http, seen = retrying(orders_app)
    with http:
        answer = http.post(ORDERS_SERVICE, json=two_orders())
    assert [status for status, _ in seen.answers] == [200], seen.answers
    cards = answer.json()["cards"]
    rest = cards[-1]
    assert rest["summary"] == cds_hooks.NOT_WRITTEN_SUMMARY != cds_hooks.NOT_DECIDED_SUMMARY
    assert "busy" not in rest["summary"] + rest["detail"]
    assert rest["indicator"] == "warning" and "suggestions" not in rest
    assert "decided 1 of 2" in rest["detail"] and "- ServiceRequest/sr1" in rest["detail"]
    with AuditStore(db_target) as store:
        assert len(store.query(limit=10)) == 1
    said = [line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"]
    assert ("store.partial", "fenced") in [(line["event"], line["reason"]) for line in said], said


def test_an_order_hook_whose_store_turns_busy_after_its_first_record_answers_what_it_made(
    orders_app: TestClient,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing mocked but the store: every session after the first order's record meets a busy
    store, so the second order is not decided (a record that would be tried is tried until its
    deadline, half a second here). The hook answers `200` once, with the first order's card and
    the card naming the second, and the security log says why (`store.busy`, or
    `decide.unrecorded`) and that the answer kept part of its work (`store.partial`)."""
    monkeypatch.setattr(decision_module, "due", lambda seconds: time.monotonic() + 0.5)
    with monkeypatch.context() as busy:
        refused = busy_once_kept(busy)
        http, seen = retrying(orders_app)
        with http:
            answer = http.post(ORDERS_SERVICE, json=two_orders())
    assert refused, "the store was busy after the first record"
    assert [status for status, _ in seen.answers] == [200], seen.answers
    cards = answer.json()["cards"]
    assert [card["summary"] for card in cards][-1] == cds_hooks.NOT_DECIDED_SUMMARY
    assert "- ServiceRequest/sr1" in cards[-1]["detail"]
    with AuditStore(db_target) as store:
        assert len(store.query(limit=10)) == 1
    events = [line["event"] for line in security_lines(capsys.readouterr().out)]
    assert "store.partial" in events, events
    assert {"store.busy", "decide.unrecorded"} & set(events), events


def test_an_order_hook_busy_before_it_recorded_any_is_a_503_to_send_again(
    orders_app: TestClient, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing of it was kept: the `503` says when to send it again, and sent again it decides
    both orders, once each."""
    real = Decision.decide_fhir
    calls: list[int] = []

    def decide_fhir(self: Decision, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise StoreBusy("connection")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide_fhir", decide_fhir)
    monkeypatch.setattr("mendari.retrying._pause", lambda seconds: None)
    http, seen = retrying(orders_app)
    with http:
        answer = http.post(ORDERS_SERVICE, json=two_orders())
    assert [status for status, _ in seen.answers] == [503, 200], seen.answers
    assert seen.answers[0][1] != ""  # its Retry-After
    assert len(answer.json()["cards"]) == 2
    with AuditStore(db_target) as store:
        assert len(store.query(limit=10)) == 2


# -- a store's new version -------------------------------------------------------------------


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


def versions(world: Store) -> int:
    listed = world.client.get("/api/store/agents", headers=world.as_(ORG_A, "agent_author"))
    return sum(len(agent.get("versions", [])) for agent in listed.json())


def test_an_upload_kept_is_answered_from_what_its_transaction_wrote(
    world: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The re-check's reproduction: the store is busy at the first read of a version after the
    upload's commit. The upload is answered `201` once, from what its transaction wrote, as a
    read of it answers. It was answered `503`, sent again, and told `409`."""
    busy_at(monkeypatch, AgentStore, "version", {1})
    data = archive.build(load_agent(agent_dir(tmp_path)), world.key)
    http, seen = retrying(world.client, **world.as_(ORG_A, "agent_author"))
    with http:
        answer = http.post("/api/store/versions", content=data)
    assert [status for status, _ in seen.answers] == [201], seen.answers
    monkeypatch.undo()
    agents: AgentStore = world.client.app.state.agent_store  # type: ignore[attr-defined]
    read = json.loads(json.dumps(_detail(agents.version(ORG_A, answer.json()["digest"]))))
    assert answer.json() == read  # what the route answered with its read, before
    assert versions(world) == 1


def test_an_upload_the_store_was_too_busy_to_keep_is_a_503_and_sent_again_kept_once(
    world: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    busy_at(monkeypatch, AgentStore, "_insert", {1})
    monkeypatch.setattr("mendari.retrying._pause", lambda seconds: None)
    data = archive.build(load_agent(agent_dir(tmp_path)), world.key)
    http, seen = retrying(world.client, **world.as_(ORG_A, "agent_author"))
    with http:
        answer = http.post("/api/store/versions", content=data)
    assert [status for status, _ in seen.answers] == [503, 201], seen.answers
    assert answer.status_code == 201 and versions(world) == 1


def parts(world: Store, data: bytes) -> str:
    """An upload begun and its one part sent: its id."""
    import hashlib

    author = world.as_(ORG_A, "agent_author")
    begun = world.client.post(
        "/api/store/uploads",
        json={"size": len(data), "sha256": hashlib.sha256(data).hexdigest()},
        headers=author,
    )
    assert begun.status_code == 201, begun.text
    upload = str(begun.json()["upload"])
    sent = world.client.put(f"/api/store/uploads/{upload}/parts/0", content=data, headers=author)
    assert sent.status_code == 200, sent.text
    return upload


def test_an_upload_in_parts_keeps_its_parts_until_its_version_is_kept(
    world: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The store is busy as the version is made: nothing was kept, the parts are all there,
    and the same request finishes it. The parts were gone before the version was made, and
    the request sent again found no upload (`404`)."""
    data = archive.build(load_agent(agent_dir(tmp_path)), world.key)
    upload = parts(world, data)
    busy_at(monkeypatch, AgentStore, "_insert", {1})
    monkeypatch.setattr("mendari.retrying._pause", lambda seconds: None)
    http, seen = retrying(world.client, **world.as_(ORG_A, "agent_author"))
    with http:
        answer = http.post(f"/api/store/uploads/{upload}/complete")
    assert [status for status, _ in seen.answers] == [503, 201], seen.answers
    assert answer.status_code == 201 and versions(world) == 1
    again = world.client.post(
        f"/api/store/uploads/{upload}/complete", headers=world.as_(ORG_A, "agent_author")
    )
    assert again.status_code == 404  # finished: gone


def test_an_upload_in_parts_refused_is_gone(
    world: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An archive its checks refuse is removed with its parts, as before."""
    agent = load_agent(agent_dir(tmp_path))
    other_key = archive.load_private_key(archive.generate_key()[0])  # no author key of clinic-a's
    upload = parts(world, archive.build(agent, other_key))
    author = world.as_(ORG_A, "agent_author")
    refused = world.client.post(f"/api/store/uploads/{upload}/complete", headers=author)
    assert refused.status_code == 422, refused.text
    gone = world.client.post(f"/api/store/uploads/{upload}/complete", headers=author)
    assert gone.status_code == 404


# -- the registry ----------------------------------------------------------------------------


def test_a_publish_kept_is_answered_from_what_its_transaction_wrote(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-check's reproduction: the store is busy at the read after the publish's commit.
    The publish is answered once, as a read of the version answers. It was answered `503`, sent
    again (`mendari push`), and refused `409` while the version was published."""
    busy_at(monkeypatch, RegistryStore, "version", {1})
    agent = resolve_agent("mendari-test/triage")
    token, key = registry.fixture_publisher()
    http, seen = retrying(registry.client, authorization=f"Bearer {token}")
    with http:
        answer = http.put(
            f"/v1/agents/mendari-test/triage/{agent.version}", content=archive.build(agent, key)
        )
    assert [status for status, _ in seen.answers] == [201], seen.answers
    monkeypatch.undo()
    read = registry.operator.version("mendari-test", "triage", agent.version, REVIEWER)
    assert answer.json() == json.loads(json.dumps(read))  # what it answered with its read


def published(registry: Registry) -> tuple[str, str, str]:
    agent = resolve_agent("mendari-test/triage")
    assert registry.publish(agent).status_code == 201
    return "mendari-test", "triage", agent.version


def test_a_review_recall_and_deletion_kept_are_answered_from_what_they_wrote(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each reads the version, then writes, then read it again to answer: a store busy after the
    commit made a write kept look refused (`StoreBusy`). Each is answered from what it wrote now,
    as a read of the version serves it once it is written, whatever the store does after."""
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(b"r" * 32).decode())  # it recalls
    namespace, name, version = published(registry)
    operator = registry.operator

    def read() -> dict[str, Any]:
        return operator.version(namespace, name, version, REVIEWER)

    with monkeypatch.context() as busy, keeping():
        refused = busy_once_kept(busy)
        reviewed = operator.review(
            namespace, name, version, risk_level=1, note="looked at", reviewer="ops"
        )
    assert refused == [] and reviewed == read()
    with monkeypatch.context() as busy, keeping():
        refused = busy_once_kept(busy)
        recalled = operator.recall_as_registry(
            namespace, name, version, reason="a recall", severity="high", by="ops"
        )
    assert refused == [] and recalled == read() and recalled["yank"] is not None
    with monkeypatch.context() as busy, keeping():
        refused = busy_once_kept(busy)
        deleted = operator.delete(namespace, name, version, reason="not to be served", by="ops")
    assert refused == [] and deleted == read()
    assert deleted["deleted"]["reason"] == "not to be served"
