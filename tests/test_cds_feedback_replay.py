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
from tests.test_client_contract import URL, Dropping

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


@pytest.mark.parametrize("cut", ["before", "after"])
def test_a_lost_explicit_reply_proves_all_ordered_items_without_keeping_comments(
    world: World, cut: str
) -> None:
    a, b, c = world.cards
    original = [accepted(a), overridden(b, "already-addressed", COMMENT)]
    transport = Dropping(world.client, {("POST", TEMPLATE): [cut]})
    with Client(URL, transport=transport) as client:
        reply = client.card_feedback(SERVICE, original, key=KEY)
        assert reply.body == {"recorded": 2} and reply.replayed == (cut == "after")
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


def test_simultaneous_overlapping_batches_keep_the_union_once(world: World, db_target: str) -> None:
    a, b, c = world.cards
    start = Barrier(2, timeout=20)
    with TestClient(create_app(db_path=db_target)) as second:

        def send(client: TestClient, batch: list[str]) -> int:
            start.wait()
            return client.post(
                FEEDBACK, json=feedback(*(accepted(card) for card in batch))
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(send, world.client, [a, b])
            two = pool.submit(send, second, [b, c])
            assert (one.result(), two.result()) == (200, 200)
    assert sorted(e["decision_id"] for e in world.events()) == sorted(world.cards)
    assert world.store.verify()["ok"]


def test_a_stale_feedback_reference_cannot_start_again(world: World) -> None:
    item = accepted(world.cards[0])
    assert world.send(item, key=KEY).status_code == 200
    with world.store._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET ids = 'incomplete' WHERE result_kind='card_feedback'")
    refused = world.send(item, key=KEY)
    assert refused.status_code == 410 and world.cards[0] not in refused.text
    assert len(world.events()) == 1
