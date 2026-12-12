# SPDX-License-Identifier: Apache-2.0
"""Cross-instance recovery of synthetic CDS orders on the real reservation stores."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore, Decision
from mendari.core import failpoints, idempotency
from mendari.errors import StoreBusy
from mendari.server.app import create_app
from tests.conftest import postgres_target
from tests.support.chart_fixture import ORDERS_SERVICE, order_sign
from tests.test_cds_decision_replay import KEY, REPLAYED, orders, parts
from tests.test_idempotency import decided, pooled_database, rows, set_row
from tests.test_limits import key_id, service_key, sign_in_on
from tests.test_record_write import cut
from tests.test_store_uploads import ORG_A, ORG_B, Store, store_world
from tests.test_usage_counted_once import once


@pytest.mark.parametrize("place", [0, 1])
@pytest.mark.parametrize("phase", ["before", "after"])
def test_a_restart_before_and_after_each_decision_never_replaces_an_id(
    tmp_path: Path,
    db_target: str,
    place: int,
    phase: str,
) -> None:
    class Lost(Exception):
        pass

    seen = 0

    def stop(name: str, context: Any) -> None:
        nonlocal seen
        seen += 1
        if seen == place + 1:
            raise Lost

    body = orders(2)
    twin = order_sign(tmp_path)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[twin])) as client,
        AuditStore(db_target) as store,
    ):
        with failpoints.install({f"decision.record.{phase}": stop}), pytest.raises(Lost):
            client.post(ORDERS_SERVICE, json=body)
        [row] = rows(store)
        expected = place + int(phase == "after")
        assert decided(store) == expected
        names = row["ids"].split()[:2]
        assert parts(store) == [
            (i, name, "committed" if i < expected else "reserved") for i, name in enumerate(names)
        ]
        if expected == 2:
            assert row["status"] == 200 and row["state"] == "committed"
        else:
            assert row["state"] == "reserved" and row["status"] is None
            refused = client.post(ORDERS_SERVICE, json=body)
            assert refused.status_code == 409 and int(refused.headers["retry-after"]) > 0
            set_row(store, "lease_until = 0")
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[twin])) as restarted,
        AuditStore(db_target) as store,
    ):
        answer = restarted.post(ORDERS_SERVICE, json=body)
        assert answer.status_code == 200 and (REPLAYED in answer.headers) == (expected == 2)
        assert [card["uuid"] for card in answer.json()["cards"]] == names
        assert decided(store) == 2 and store.verify()["ok"]
        assert rows(store)[0]["generation"] == int(expected != 2)


@pytest.mark.parametrize("pooled", [False, True], ids=["direct", "pooled"])
@pytest.mark.parametrize("ordinal", [0, 1])
@pytest.mark.parametrize("displaced", [False, True])
def test_commit_sent_recovers_the_exact_child_or_refuses_the_stale_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pooled: bool,
    ordinal: int,
    displaced: bool,
) -> None:
    target = pooled_database if pooled else postgres_target
    before = AuditStore.record
    pids: list[int] = []
    with (
        target() as url,
        AuditStore(url) as store,
        TestClient(create_app(db_path=url, agents_paths=[order_sign(tmp_path)])) as client,
    ):

        def interrupted(self: AuditStore, *args: Any, **kwargs: Any) -> str:
            claim = idempotency.claimed("decision")
            assert claim is not None and min(claim.parts) in (0, 1)
            if min(claim.parts) != ordinal:
                return before(self, *args, **kwargs)
            if displaced:
                set_row(store, "lease_until = 0")
                assert store.idempotency.take_over(claim.scope, claim.key_hash, lease_s=60)
            with failpoints.install(
                {"db.commit.sent": once(cut(completed=True, url=url, pids=pids))}
            ):
                return before(self, *args, **kwargs)

        body = orders(2)
        with monkeypatch.context() as interrupted_writer:
            interrupted_writer.setattr(AuditStore, "record", interrupted)
            result = client.post(ORDERS_SERVICE, json=body, headers=KEY)
        assert len(pids) == 1
        [row] = rows(store)
        names = row["ids"].split()[:2]
        if displaced:
            assert result.status_code == 409 and int(result.headers["retry-after"]) > 0
            assert decided(store) == ordinal and row["state"] == "reserved"
            assert parts(store)[ordinal] == (ordinal, names[ordinal], "reserved")
            set_row(store, "lease_until = 0")
            result = client.post(ORDERS_SERVICE, json=body, headers=KEY)
        assert result.status_code == 200 and REPLAYED not in result.headers, result.text
        assert [card["uuid"] for card in result.json()["cards"]] == names
        again = client.post(ORDERS_SERVICE, json=body, headers=KEY)
        assert again.json() == result.json() and again.headers[REPLAYED] == "true"
        assert decided(store) == 2 and store.verify()["ok"]


def test_two_instances_contend_on_a_partial_parent_even_while_the_old_call_pauses(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, resume = threading.Event(), threading.Event()
    before = AuditStore.record
    twin = order_sign(tmp_path)

    def pause(self: AuditStore, *args: Any, **kwargs: Any) -> str:
        claim = idempotency.claimed("decision")
        assert claim is not None
        if min(claim.parts) == 1 and not started.is_set():
            started.set()
            assert resume.wait(30)
        return before(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "record", pause)
    body = orders(3)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[twin])) as a,
        TestClient(create_app(db_path=db_target, agents_paths=[twin])) as b,
        AuditStore(db_target) as store,
        ThreadPoolExecutor(max_workers=1) as thread,
    ):
        old = thread.submit(a.post, ORDERS_SERVICE, json=body)
        try:
            assert started.wait(30)
            [row] = rows(store)
            assert decided(store) == 1 and row["state"] == "reserved"
            conflict = b.post(ORDERS_SERVICE, json=body)
            assert conflict.status_code == 409 and 0 < int(conflict.headers["retry-after"]) <= 30
            set_row(store, "lease_until = 0")
            winner = b.post(ORDERS_SERVICE, json=body)
            assert winner.status_code == 200 and REPLAYED not in winner.headers, winner.text
        finally:
            resume.set()
        stale = old.result(timeout=30)
        assert stale.headers[REPLAYED] == "true" and stale.json() == winner.json()
        assert [card["uuid"] for card in stale.json()["cards"]] == row["ids"].split()[:3]
        assert rows(store)[0]["generation"] == 1 and decided(store) == 3 and store.verify()["ok"]


@pytest.mark.parametrize("headers", [KEY, {}], ids=["explicit", "derived"])
def test_resume_charges_only_undecided_orders_once_and_before_fetch(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    sign_in_on(monkeypatch, "on,decide=6/h")
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", "5")
    body = orders(3)
    before = Decision.decide_fhir

    def busy(self: Decision, *args: Any, **kwargs: Any) -> Any:
        if kwargs["focus"]["id"] == "draft-1":
            raise StoreBusy("connection")
        return before(self, *args, **kwargs)

    with (
        TestClient(create_app(db_path=db_target, agents_paths=[order_sign(tmp_path)])) as client,
        AuditStore(db_target) as store,
    ):
        api_key = service_key(db_target)
        who = key_id(api_key, db_target)
        sent = {**api_key, **headers}
        with monkeypatch.context() as patch:
            patch.setattr(Decision, "decide_fhir", busy)
            first = client.post(ORDERS_SERVICE, json=body, headers=sent)
        assert first.status_code == 200 and decided(store) == 1
        assert store.principal_usage(who) == 3
        resumed = client.post(ORDERS_SERVICE, json=body, headers=sent)
        assert resumed.status_code == 200 and decided(store) == 3
        assert store.principal_usage(who) == 5
        replay = client.post(ORDERS_SERVICE, json=body, headers=sent)
        assert replay.status_code == 200 and replay.headers[REPLAYED] == "true"
        assert store.principal_usage(who) == 5
        over = client.post(ORDERS_SERVICE, json=body, headers=sent)
        assert over.status_code == (200 if headers else 429)
        assert decided(store) == 3 and store.verify()["ok"]


@pytest.mark.parametrize("pooled", [False, True], ids=["direct", "pooled"])
def test_only_new_decisions_write_under_the_lock_even_at_the_maximum(
    tmp_path: Path,
    pooled: bool,
    request: pytest.FixtureRequest,
) -> None:
    """One held statement per new order. Replay and empty selection take no chain lock."""
    from tests.support import round_trips

    target = pooled_database if pooled else postgres_target
    trips = round_trips.install()
    try:
        with (
            target() as url,
            TestClient(create_app(db_path=url, agents_paths=[order_sign(tmp_path)])) as client,
        ):
            warm = orders(1)
            del warm["hookInstance"]
            assert client.post(ORDERS_SERVICE, json=warm).status_code == 200
            for count in (0, 1, 2, 50):
                body = orders(count)
                unkeyed = dict(body)
                del unkeyed["hookInstance"]
                with trips.measure() as plain:
                    unreserved = client.post(ORDERS_SERVICE, json=unkeyed)
                assert unreserved.status_code == 200 and plain.under_lock == [1] * count
                headers = {"Idempotency-Key": f"cds-cost-{count}"}
                with trips.measure() as new:
                    first = client.post(ORDERS_SERVICE, json=body, headers=headers)
                assert first.status_code == 200 and len(first.json()["cards"]) == count
                assert new.under_lock == [1] * count, new.lines()
                assert all(s.held_trips == 1 for s in new.exclusive)
                with trips.measure() as replay:
                    second = client.post(ORDERS_SERVICE, json=body, headers=headers)
                assert second.headers[REPLAYED] == "true" and second.json() == first.json()
                assert not replay.exclusive, replay.lines()
                assert not any(s.writes for s in replay.sessions)
                request.node.user_properties.append(
                    (
                        f"cds_{count}_round_trips",
                        (plain.round_trips, new.round_trips, replay.round_trips),
                    )
                )
    finally:
        round_trips.uninstall()


def test_real_attempt_accounting_uses_an_in_memory_transport_and_reuses_the_bound_key(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a synthetic HTTP transport observes the wire body and upstream key."""
    import httpx

    from mendari.providers.agent import AgentProvider
    from tests.conftest import DEMO_AGENT_DIR
    from tests.support.cds_messages import message_hook
    from tests.support.metered import ledger_counts, metered
    from tests.test_no_text_in_fhir_answers import MESSAGES, SERVICE
    from tests.test_round_trips import LIVE_ANSWER, LIVE_URL

    received: list[tuple[str, bytes]] = []

    def stub(request: httpx.Request) -> httpx.Response:
        received.append((request.headers["idempotency-key"], request.content))
        return httpx.Response(200, json=metered(LIVE_ANSWER))

    init = AgentProvider.__init__

    def synthetic(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(stub))
        init(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", synthetic)
    monkeypatch.setenv("MENDARI_AGENT_URL", LIVE_URL)
    body = message_hook(1, MESSAGES["AUTO"])
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client,
        AuditStore(db_target) as store,
        failpoints.install({"decision.record.before": failpoints.fail(lambda: StoreBusy("lock"))}),
    ):
        busy = client.post(SERVICE, json=body)
        assert busy.status_code == 503 and int(busy.headers["retry-after"]) >= 1
        [held] = rows(store)
        assert held["state"] == "released" and decided(store) == 0 and len(received) == 1
        assert ledger_counts(store.usage_ledger()) == (1, 1)
        assert received[0][0] not in str(held)
    monkeypatch.setenv("MENDARI_AGENT_URL", "https://changed.example.test/agent")
    with TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as changed:
        refused = changed.post(SERVICE, json=body)
        assert refused.status_code == 409 and "retry-after" not in refused.headers
        assert len(received) == 1
    monkeypatch.setenv("MENDARI_AGENT_URL", LIVE_URL)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as retry,
        AuditStore(db_target) as store,
    ):
        success = retry.post(SERVICE, json=body)
        assert success.status_code == 200 and REPLAYED not in success.headers
        assert success.json()["cards"][0]["uuid"] == held["ids"].split()[0]
        replay = retry.post(SERVICE, json=body)
        assert replay.json() == success.json() and replay.headers[REPLAYED] == "true"
        assert len(received) == 2 and received[0] == received[1]
        assert received[0][0].startswith("mendari-up1-")
        assert ledger_counts(store.usage_ledger()) == (2, 2)
        assert decided(store) == 1 and store.verify()["ok"]


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


def test_store_promotion_never_rewords_a_card_or_resumes_under_the_replacement(
    world: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the retired version for replays and refuse new work under its old reservation."""
    from tests.support.cds_messages import message_hook
    from tests.test_cds_decision_replay import forbidden
    from tests.test_store_jobs import _author
    from tests.test_store_promotion import _promote, _promoted, _report

    digest, _, _ = _promoted(world)
    path = f"/cds-services/{ORG_A}.inbox-router"
    headers = {**world.as_(ORG_A, "reviewer"), **KEY}
    body = message_hook()
    original = world.client.post(path, json=body, headers=headers)
    assert original.status_code == 200, original.text
    assert "Route a synthetic patient message" in original.text
    incomplete = {**headers, "Idempotency-Key": "pending-reservation"}
    with failpoints.install({"decision.record.before": failpoints.fail(lambda: StoreBusy("row"))}):
        assert world.client.post(path, json=body, headers=incomplete).status_code == 503

    app: Any = world.client.app
    versions = app.state.agent_store
    mapping = "fhir/mapping.yaml"
    text = versions.files(ORG_A, digest)[mapping].decode()
    changed = text.replace("Route a synthetic patient message", "Replacement only")
    edited = world.client.post(
        f"/api/store/versions/{digest}/edits",
        json={"files": [{"path": mapping, "content": changed}]},
        headers=_author(world),
    )
    assert edited.status_code == 201, edited.text
    new = edited.json()["digest"]
    assert _promote(world, new, [_report(world, new)]).status_code == 201
    assert versions.version(ORG_A, digest)["state"] == "retired"
    fresh = world.client.post(path, json=body, headers={**headers, "Idempotency-Key": "new"})
    assert "Replacement only" in fresh.text
    monkeypatch.setattr(Decision, "decide_fhir", forbidden)
    replay = world.client.post(path, json=body, headers=headers)
    assert replay.headers[REPLAYED] == "true" and replay.json() == original.json()
    conflict = world.client.post(path, json=body, headers=incomplete)
    assert conflict.status_code == 409 and "retry-after" not in conflict.headers
    for org, role, expected in ((ORG_A, "viewer", 403), (ORG_B, "reviewer", 404)):
        other = world.client.post(path, json=body, headers={**world.as_(org, role), **KEY})
        assert other.status_code == expected and REPLAYED not in other.headers
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("headers", [KEY, {}], ids=["explicit", "derived"])
def test_same_scoped_request_has_separate_keys_per_principal_and_per_organization(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    from tests.support.cds_messages import HOOK, message_hook

    sign_in_on(monkeypatch, "off")
    with TestClient(create_app(db_path=db_target)) as client, AuditStore(db_target) as store:
        decisions = set()
        body = message_hook()
        for organization in ("default", "default", "another"):
            access = store.create_api_key(
                name="test", role="service", org=organization, created_by="test"
            )
            sent = {"authorization": f"Bearer {access['key']}", **headers}
            first = client.post(HOOK, json=body, headers=sent)
            assert first.status_code == 200 and REPLAYED not in first.headers
            decisions.add(first.json()["cards"][0]["uuid"])
            again = client.post(HOOK, json=body, headers=sent)
            assert again.json() == first.json() and again.headers[REPLAYED] == "true"
            assert store.revoke_api_key(access["id"], revoked_by="test")
            denied = client.post(HOOK, json=body, headers=sent)
            assert denied.status_code == 401 and REPLAYED not in denied.headers
        assert len(decisions) == decided(store) == len(rows(store)) == 3 and store.verify()["ok"]


def test_an_interruption_after_the_record_is_not_a_refusal_of_that_order(
    tmp_path: Path,
    db_target: str,
) -> None:
    body = orders(2)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[order_sign(tmp_path)])) as client,
        AuditStore(db_target) as store,
    ):
        with failpoints.install(
            {"decision.record.after": once(failpoints.fail(lambda: StoreBusy("row")))}
        ):
            result = client.post(ORDERS_SERVICE, json=body)
        assert result.status_code == 503 and result.json()["error"] == "PartlyDone"
        assert "retry-after" not in result.headers
        [held] = rows(store)
        assert held["state"] == "reserved" and decided(store) == 1
        set_row(store, "lease_until = 0")
        recovered = client.post(ORDERS_SERVICE, json=body)
        assert [c["uuid"] for c in recovered.json()["cards"]] == held["ids"].split()[:2]
        assert decided(store) == 2 and store.verify()["ok"]


def test_bad_current_ordinal_after_binding_cannot_publish_a_different_result(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wrong sibling detected inside the final guard prevents the second effect."""
    before = AuditStore.record
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[order_sign(tmp_path)])) as client,
        AuditStore(db_target) as store,
    ):

        def swapped(self: AuditStore, *args: Any, **kwargs: Any) -> str:
            claim = idempotency.claimed("decision")
            assert claim
            if min(claim.parts) == 1:
                with store._db.session(exclusive=False, counter=True) as db:
                    db.all("UPDATE idempotency_parts SET id = ? WHERE part = 0", (claim.ids[0],))
            return before(self, *args, **kwargs)

        monkeypatch.setattr(AuditStore, "record", swapped)
        blocked = client.post(ORDERS_SERVICE, json=orders(2), headers=KEY)
        assert blocked.status_code == 410 and "retry-after" not in blocked.headers
        assert (
            decided(store) == 1 and rows(store)[0]["state"] == "reserved" and store.verify()["ok"]
        )


def test_a_loser_cannot_publish_a_partial_warning_after_the_winner_finished(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The conditional partial marker can lose a race too, before the next binding."""
    twin = order_sign(tmp_path)
    body = orders(2)
    original = Decision.decide_fhir
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[twin])) as a,
        TestClient(create_app(db_path=db_target, agents_paths=[twin])) as b,
        AuditStore(db_target) as store,
    ):
        winner = []

        def before_second(self: Decision, *args: Any, **kwargs: Any) -> Any:
            claim = idempotency.claimed("decision")
            assert claim
            if not claim.generation and min(claim.parts) == 1:
                set_row(store, "lease_until = 0")
                result = b.post(ORDERS_SERVICE, json=body, headers=KEY)
                assert result.status_code == 200 and len(result.json()["cards"]) == 2
                winner.append(result.json())
                raise StoreBusy("row")
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Decision, "decide_fhir", before_second)
        stale = a.post(ORDERS_SERVICE, json=body, headers=KEY)
        assert winner == [stale.json()] and stale.headers.get(REPLAYED) == "true"
        assert (
            rows(store)[0]["state"] == "committed" and decided(store) == 2 and store.verify()["ok"]
        )


def test_a_takeover_before_binding_never_contacts_the_service(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.providers.agent import AgentProvider
    from tests.test_cds_decision_replay import forbidden

    before = idempotency.IdempotencyKeys.bind_part
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[order_sign(tmp_path)])) as client,
        AuditStore(db_target) as store,
    ):

        def taken(
            self: idempotency.IdempotencyKeys, claim: idempotency.Claim, *args: Any, **kwargs: Any
        ) -> Any:
            set_row(store, "lease_until = 0")
            assert self.take_over(claim.scope, claim.key_hash, observed=claim.bound, lease_s=60)
            return before(self, claim, *args, **kwargs)

        with monkeypatch.context() as interrupted:
            interrupted.setattr(idempotency.IdempotencyKeys, "bind_part", taken)
            interrupted.setattr(AgentProvider, "answer", forbidden)
            stale = client.post(ORDERS_SERVICE, json=orders(2))
            assert stale.status_code == 409 and int(stale.headers["retry-after"]) > 0
        assert len(rows(store)[0]["ids"].split()) == 5 and decided(store) == 0
        set_row(store, "lease_until = 0")
        success = client.post(ORDERS_SERVICE, json=orders(2))
        assert success.status_code == 200 and decided(store) == 2 and store.verify()["ok"]


def test_a_busy_partial_marker_leaves_the_lease_and_original_committed_prefix(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = Decision.decide_fhir

    def paused(self: Decision, *args: Any, **kwargs: Any) -> Any:
        if kwargs["focus"]["id"] == "draft-1":
            raise StoreBusy("connection")
        return original(self, *args, **kwargs)

    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("row")

    with (
        TestClient(create_app(db_path=db_target, agents_paths=[order_sign(tmp_path)])) as client,
        AuditStore(db_target) as store,
    ):
        body = orders(2)
        with monkeypatch.context() as patch:
            patch.setattr(Decision, "decide_fhir", paused)
            patch.setattr(idempotency.IdempotencyKeys, "partial", busy)
            partial = client.post(ORDERS_SERVICE, json=body)
        assert partial.status_code == 200 and "suggestions" not in partial.json()["cards"][-1]
        assert rows(store)[0]["state"] == "reserved" and decided(store) == 1
        assert client.post(ORDERS_SERVICE, json=body).status_code == 409
        set_row(store, "lease_until=0")
        complete = client.post(ORDERS_SERVICE, json=body)
        assert complete.json()["cards"][0] == partial.json()["cards"][0]
        assert decided(store) == 2 and store.verify()["ok"]


@pytest.mark.parametrize(
    "operation",
    ["reserve", "bind_part", "acknowledge", "partial", "release", "forget", "take_over"],
)
@pytest.mark.parametrize("boundary", ["before", "after"])
def test_a_crash_at_counter_commit_keeps_only_its_durable_progress(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    boundary: str,
) -> None:
    """Cut the selected counters transaction, independently of every decision commit."""

    class Lost(Exception):
        pass

    count = 0 if operation == "acknowledge" else 2
    body = orders(count)
    before = getattr(idempotency.IdempotencyKeys, operation)

    def cut_here(self: idempotency.IdempotencyKeys, *args: Any, **kwargs: Any) -> Any:
        with failpoints.install({f"db.commit.{boundary}": once(failpoints.fail(Lost))}):
            return before(self, *args, **kwargs)

    original = Decision.decide_fhir

    def interrupted(self: Decision, *args: Any, **kwargs: Any) -> Any:
        if operation == "forget" or kwargs["focus"]["id"] == "draft-1":
            raise StoreBusy("row")
        return original(self, *args, **kwargs)

    with (
        TestClient(create_app(db_path=db_target, agents_paths=[order_sign(tmp_path)])) as client,
        AuditStore(db_target) as store,
    ):
        if operation == "take_over":
            with monkeypatch.context() as patch:
                patch.setattr(Decision, "decide_fhir", interrupted)
                assert client.post(ORDERS_SERVICE, json=body, headers=KEY).status_code == 200
        with monkeypatch.context() as patch:
            patch.setattr(idempotency.IdempotencyKeys, operation, cut_here)
            if operation in ("partial", "forget"):
                patch.setattr(Decision, "decide_fhir", interrupted)
            if operation == "release":
                point = {"decision.record.before": failpoints.fail(lambda: StoreBusy("row"))}
            else:
                point = {}
            with failpoints.install(point), pytest.raises(Lost):
                client.post(ORDERS_SERVICE, json=body, headers=KEY)
        held = rows(store)
        assert decided(store) == int(operation in ("partial", "take_over"))
        if not held:
            assert (operation, boundary) in (("reserve", "before"), ("forget", "after"))
        elif held[0]["state"] == "reserved":
            pending = client.post(ORDERS_SERVICE, json=body, headers=KEY)
            assert pending.status_code == 409 and int(pending.headers["retry-after"]) > 0
            set_row(store, "lease_until = 0")
        recovered = client.post(ORDERS_SERVICE, json=body, headers=KEY)
        assert recovered.status_code == 200, recovered.text
        assert (REPLAYED in recovered.headers) == (
            operation == "acknowledge" and boundary == "after"
        )
        made = [card["uuid"] for card in recovered.json()["cards"]]
        assert decided(store) == len(made) == count
        if held:
            assert made == held[0]["ids"].split()[:count]
        assert rows(store)[0]["state"] == "committed" and store.verify()["ok"]


@pytest.mark.parametrize("pooled", [False, True], ids=["direct", "pooled"])
@pytest.mark.parametrize(
    "operation",
    ["reserve", "bind_part", "acknowledge", "partial", "release", "forget", "take_over"],
)
def test_a_confirmed_counter_commit_cut_settles_the_exact_owner_and_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pooled: bool,
    operation: str,
) -> None:
    """Keep the handler's status even if the counters write lost its row counts."""
    target = pooled_database if pooled else postgres_target
    original = Decision.decide_fhir
    counter = getattr(idempotency.IdempotencyKeys, operation)
    count = 0 if operation == "acknowledge" else 2
    body = orders(count)
    pids: list[int] = []
    with (
        target() as url,
        TestClient(create_app(db_path=url, agents_paths=[order_sign(tmp_path)])) as client,
        AuditStore(url) as store,
    ):

        def stopped(self: Decision, *args: Any, **kwargs: Any) -> Any:
            if kwargs["focus"]["id"] == "draft-1":
                raise StoreBusy("connection")
            return original(self, *args, **kwargs)

        interrupt = once(cut(completed=True, url=url, pids=pids))

        def interrupted(self: idempotency.IdempotencyKeys, *args: Any, **kwargs: Any) -> Any:
            with failpoints.install({"db.commit.sent": interrupt}):
                return counter(self, *args, **kwargs)

        if operation == "take_over":
            with monkeypatch.context() as patch:
                patch.setattr(Decision, "decide_fhir", stopped)
                assert client.post(ORDERS_SERVICE, json=body).status_code == 200
        with monkeypatch.context() as patch:
            if operation == "partial":
                patch.setattr(Decision, "decide_fhir", stopped)
            if operation == "forget":
                del body["prefetch"]
            patch.setattr(idempotency.IdempotencyKeys, operation, interrupted)
            if operation == "release":
                point = {"decision.record.before": failpoints.fail(lambda: StoreBusy("row"))}
            else:
                point = {}
            with failpoints.install(point):
                first = client.post(ORDERS_SERVICE, json=body)
        assert len(pids) == 1
        if operation == "forget":
            assert first.status_code == 412 and not rows(store) and not decided(store)
            return
        [row] = rows(store)
        if operation == "release":
            assert first.status_code == 503 and "retry-after" in first.headers
            assert row["state"] == "released" and not decided(store)
        else:
            assert first.status_code == 200, first.text
            if operation == "partial":
                assert row["state"] == "partial" and decided(store) == 1
                previous, warning = first.json()["cards"]
                assert "decided 1 of 2" in warning["detail"] and "suggestions" not in warning
                assert previous["uuid"] == row["ids"].split()[0]
            else:
                assert row["state"] == "committed" and decided(store) == count
        resumed = client.post(ORDERS_SERVICE, json=body)
        assert [c["uuid"] for c in resumed.json()["cards"]] == row["ids"].split()[:count]
        assert decided(store) == count and store.verify()["ok"]


def test_counter_recovery_requires_the_whole_owner_and_exact_child_vector(
    store: AuditStore,
) -> None:
    from dataclasses import replace

    scope = idempotency.KeyScope("default", "open")
    expected, _ = store.idempotency.reserve(
        scope,
        "x" * 64,
        fingerprint="f" * 64,
        route="POST /cds-services/{service_id}",
        result_kind="cds/1",
        ids=("first", "second"),
        part_ids=("first", "second"),
        lease_s=60,
    )
    assert expected.confirmed_by(replace(expected, now=expected.now + 1))
    for wrong in (
        None,
        replace(expected, claim="other"),
        replace(expected, generation=expected.generation + 1),
        replace(expected, now=expected.lease_until),
        replace(expected, now=expected.expires_at),
        replace(expected, lease_until=expected.lease_until + 1),
        replace(expected, part_rows={1: ("second", "reserved")}),
        replace(expected, part_rows={0: ("first", "committed"), 1: ("second", "reserved")}),
        replace(expected, ids=("second", "first")),
        replace(expected, principal="other"),
        replace(expected, org="other"),
        replace(expected, state="partial"),
    ):
        assert not expected.confirmed_by(wrong)
