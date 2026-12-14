# SPDX-License-Identifier: Apache-2.0
"""A clinician's repeated CDS feedback and an explicit retry are each applied once."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.client import Client
from mendari.core.audit import _feedback
from mendari.server.app import create_app
from tests.test_cds_feedback import (
    AT_UTC,
    COMMENT,
    FEEDBACK,
    SERVICE,
    accepted,
    card_feedback,
    feedback,
    hooked,
    overridden,
)
from tests.test_client_contract import JSON_DROPS, URL, Dropping

TEMPLATE = "/cds-services/{service_id}/feedback"
KEY = "feedback-from-synthetic-hook"


@dataclass
class World:
    client: TestClient
    store: AuditStore
    cards: list[str]

    def send(self, *items: dict[str, Any], key: str | None = None) -> Any:
        headers = {} if key is None else {"Idempotency-Key": key}
        return self.client.post(FEEDBACK, json=feedback(*items), headers=headers)

    def events(self) -> list[dict[str, Any]]:
        events = card_feedback(self.store)
        assert COMMENT not in str(events)
        return events


@pytest.fixture
def world(db_target: str) -> Iterator[World]:
    with TestClient(create_app(db_path=db_target)) as client, AuditStore(db_target) as store:
        yield World(client, store, hooked(client, 3))


def test_natural_repeat_preserves_the_answer_across_normalized_times_and_comments(
    world: World,
) -> None:
    a, b, c = world.cards
    original = overridden(a, "not-relevant", COMMENT)
    first = world.send(original, accepted(b))
    assert first.status_code == 200 and first.json() == {"recorded": 2}
    before = world.events()
    update = overridden(a, "not-relevant", "a different synthetic comment")
    update["outcomeTimestamp"] = AT_UTC
    for _ in range(2):
        duplicate = world.send(accepted(b), update)
        assert duplicate.status_code == 200 and duplicate.json() == first.json()
        assert world.events() == before
    mixed = world.send(update, overridden(c))
    assert mixed.json() == {"recorded": 2}
    assert [e["decision_id"] for e in world.events()] == [a, b, c]
    later = {**original, "outcomeTimestamp": "2026-10-18T16:00:00.000001Z"}
    assert world.send(later).status_code == world.send(accepted(a)).status_code == 200
    assert len(world.events()) == 5 and world.store.verify()["ok"]


def test_one_conflict_refuses_an_entire_overlapping_batch_without_writing_a_key(
    world: World,
) -> None:
    a, b, c = world.cards
    assert world.send(overridden(a, "not-relevant")).status_code == 200
    before = world.events()
    for key in [None, KEY]:
        rejected = world.send(accepted(b), overridden(a, "already-addressed"), key=key)
        assert rejected.status_code == 409 and a not in rejected.text
        assert world.events() == before
        assert (
            world.send(
                overridden(a, "already-addressed"), overridden("unknown"), key=key
            ).status_code
            == 404
        )
    assert world.send(overridden(c), key=KEY).status_code == 200
    assert len(world.events()) == 2


@pytest.mark.parametrize("cut", JSON_DROPS)
def test_a_lost_explicit_reply_proves_all_ordered_items_without_keeping_comments(
    world: World, cut: str
) -> None:
    a, b, c = world.cards
    original = [accepted(a), overridden(b, "already-addressed", COMMENT)]
    transport = Dropping(world.client, {("POST", TEMPLATE): [cut]})
    with Client(URL, transport=transport) as client:
        reply = client.card_feedback(SERVICE, original, key=KEY)
        assert reply.body == {"recorded": 2} and reply.replayed == (cut != "before")
        assert world.send(accepted(c)).status_code == 200
        again = client.card_feedback(SERVICE, original, key=KEY)
        assert again.body == reply.body and again.replayed
        assert [key for _, _, key in transport.sent] == [KEY] * 3
    assert world.send(*reversed(original), key=KEY).status_code == 422
    assert world.send(*original, key="another-key").status_code == 200
    recorded = world.events()
    assert len(recorded) == 3
    with world.store._db.snapshot() as db:
        keys = db.all("SELECT * FROM idempotency_keys WHERE result_kind='card_feedback'")
    assert len(keys) == 2 and all(key["state"] == "committed" for key in keys)
    assert all(token not in str(keys) for token in (KEY, COMMENT, a, b, c))
    assert world.store.verify()["ok"]


@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
def test_simultaneous_overlapping_batches_keep_the_union_once(
    world: World, db_target: str, monkeypatch: pytest.MonkeyPatch, keyed: bool, conflict: bool
) -> None:
    a, b, c = world.cards
    start = Barrier(2, timeout=20)
    old = _feedback._previous_feedback
    snapshots: list[int] = []

    def overlap(*args: Any) -> Any:
        result = old(*args)
        snapshots.append(len(result))
        if len(snapshots) <= 2:
            start.wait()
        return result

    monkeypatch.setattr(_feedback, "_previous_feedback", overlap)
    with TestClient(create_app(db_path=db_target)) as second:

        def send(client: TestClient, side: str, *items: dict[str, Any]) -> int:
            headers = {"Idempotency-Key": KEY + side} if keyed else {}
            return client.post(FEEDBACK, json=feedback(*items), headers=headers).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(send, world.client, "a", accepted(a), overridden(b))
            other = overridden(b, "already-addressed") if conflict else overridden(b)
            two = pool.submit(send, second, "b", other, accepted(c))
            statuses = one.result(), two.result()
    assert snapshots[:2] == [0, 0]
    if conflict:
        assert sorted(statuses) == [200, 409]
        expected = [a, b] if statuses[0] == 200 else [b, c]
    else:
        assert statuses == (200, 200) and snapshots == [0, 0, 1]
        expected = world.cards
    assert sorted(e["decision_id"] for e in world.events()) == sorted(expected)
    assert world.store.verify()["ok"]


def test_sustained_drift_refuses_the_batch_without_retaining_the_key(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = world.cards[0]
    batch = accepted(card)
    before = world.events()
    original = _feedback._previous_feedback
    snapshots: list[int] = []

    def stale(db: Any, rows: Any, *rest: Any) -> Any:
        result = original(db, rows, *rest)
        snapshots.append(rows[card]["latest"])
        rows[card] = {**rows[card], "latest": rows[card]["latest"] - 1}
        return result

    with monkeypatch.context() as patch:
        patch.setattr(_feedback, "_previous_feedback", stale)
        answer = world.send(batch, key=KEY)
        assert answer.status_code == 503 and int(answer.headers["Retry-After"]) > 0
        assert len(snapshots) == 4 and world.events() == before
    assert world.send(overridden(card), key=KEY).status_code == 200
    assert len(world.events()) == 1


def test_legacy_history_is_checked_to_the_last_page_and_pins_the_first_match(
    world: World,
) -> None:
    first, second, third = world.cards
    assert world.send(overridden(first), overridden(second)).status_code == 200
    a, b = world.events()
    old = {**a["payload"], "outcome_timestamp": "2026-10-18T16:00:00Z"}
    # The previous writer could keep the same observation repeatedly.
    with world.store._db.session(exclusive=True) as db:
        world.store._append_many(db, "card.feedback", [(first, old)] * 130)
    batch = overridden(second), overridden(first)
    assert world.send(*batch, key=KEY).json() == {"recorded": 2}
    with world.store._db.snapshot() as db:
        (row,) = db.all("SELECT ids FROM idempotency_keys WHERE result_kind='card_feedback'")
        assert row["ids"].split()[:-1] == [b["prev_hash"], a["prev_hash"]]
    # A later disagreement in the same history defeats a new claim, but
    # the original committed key continues to name its exact two events.
    conflicting = dict(old, override_reason={"system": "urn:synthetic", "code": "other"})
    with world.store._db.session(exclusive=True) as db:
        world.store._append_many(db, "card.feedback", [(first, conflicting)])
    assert world.send(*batch, key=KEY).headers["Idempotent-Replayed"] == "true"
    for other_key in (None, "next-feedback"):
        assert world.send(accepted(third), *batch, key=other_key).status_code == 409
    assert len(world.events()) == 133 and world.store.verify()["ok"]


def test_expiry_cannot_duplicate_a_natural_observation(world: World) -> None:
    item = overridden(world.cards[0])
    assert world.send(item, key=KEY).status_code == 200
    with world.store._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET expires_at = 0 WHERE result_kind='card_feedback'")
    again = world.send(item, key=KEY)
    assert again.status_code == 200 and "Idempotent-Replayed" not in again.headers
    assert world.send(item, key=KEY).headers["Idempotent-Replayed"] == "true"
    assert len(world.events()) == 1 and world.store.verify()["ok"]


def test_maximum_batch_retains_one_ordered_reference_per_card(world: World) -> None:
    # The first three hook instances were already sent by the fixture.
    cards = hooked(world.client, 50)
    assert cards[:3] == world.cards and len(set(cards)) == 50
    batch = [accepted(card) for card in cards]
    assert world.send(*batch, key=KEY).json() == {"recorded": 50}
    assert world.send(*batch, key=KEY).headers["Idempotent-Replayed"] == "true"
    assert world.send(*reversed(batch), key="all-duplicates").json() == {"recorded": 50}
    assert [row["decision_id"] for row in world.events()] == cards
    assert world.store.verify()["ok"]


def test_a_stale_feedback_reference_cannot_start_again(world: World) -> None:
    item = accepted(world.cards[0])
    assert world.send(item, key=KEY).status_code == 200
    with world.store._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET ids = 'incomplete' WHERE result_kind='card_feedback'")
    refused = world.send(item, key=KEY)
    assert refused.status_code == 410 and world.cards[0] not in refused.text
    assert len(world.events()) == 1


def test_registered_page_can_replay_feedback_with_a_fresh_credential(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.jwt_signers import PUBLIC_URL
    from tests.support.cds_messages import message_hook
    from tests.test_cds_clients import HOOK, entry, register, token
    from tests.test_cds_cors import APP, bearer, page_on, preflight, sign_in_on

    sign_in_on(monkeypatch)
    register(monkeypatch, entry(origins=[APP]))
    with TestClient(create_app(db_path=db_target), base_url=PUBLIC_URL) as http:
        options = preflight(APP)
        options["access-control-request-headers"] += ",idempotency-key"
        allowed = http.options(FEEDBACK, headers=options)
        assert allowed.status_code == 204
        assert "idempotency-key" in allowed.headers["access-control-allow-headers"].lower()
        result = http.post(
            HOOK, json=message_hook(), headers={**page_on(APP), **bearer(token(path=HOOK))}
        )
        body = feedback(accepted(result.json()["cards"][0]["uuid"]))
        for repeated in (False, True):
            headers = {**page_on(APP), **bearer(token(path=FEEDBACK)), "Idempotency-Key": KEY}
            sent = http.post(FEEDBACK, json=body, headers=headers)
            assert sent.status_code == 200 and sent.json() == {"recorded": 1}
            assert "idempotent-replayed" in sent.headers["access-control-expose-headers"].lower()
            assert ("Idempotent-Replayed" in sent.headers) == repeated
        assert (
            http.post(
                FEEDBACK, json=body, headers={**page_on(APP), "Idempotency-Key": KEY}
            ).status_code
            == 401
        )
        signed: list[str] = []

        def issue() -> str:
            signed.append(token(path=FEEDBACK))
            return signed[-1]

        transport = Dropping(http, {("POST", TEMPLATE): ["after"]})
        with Client(PUBLIC_URL, transport=transport) as caller:
            replay = caller.card_feedback(SERVICE, body["feedback"], key="fresh", assertion=issue)
            assert replay.replayed and replay.body == {"recorded": 1}
        assert len(set(signed)) == 2
    with AuditStore(db_target) as store:
        assert len(card_feedback(store)) == 1 and store.verify()["ok"]
