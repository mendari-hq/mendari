# SPDX-License-Identifier: Apache-2.0
"""Incomplete historical receipts cannot stand in for a successful write.

Use the real creation paths. Simulate an incomplete read on the returned
copy only, then check the intact original still replays without further work.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore, notices
from mendari.core import store_admin, tenancy
from mendari.core.audit import _feedback
from mendari.core.idempotency import IdempotencyKeys, KeyRow, KeyScope
from mendari.errors import ReviewError, StoreBusy, UnknownCard
from mendari.log_format import event_hash
from mendari.server.app import create_app
from mendari.server.idempotency import approval_replay, notice_replay
from tests import test_cds_feedback_replay
from tests.conftest import signed_in
from tests.test_cds_feedback import AT_UTC, SERVICE, overridden
from tests.test_cds_feedback_replay import World as Cards
from tests.test_dataset_replay import build, counts
from tests.test_governance import CLINICAL
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_notice import signed_in_app as signed_in_app
from tests.test_queued_job_replay import post, queued
from tests.test_store_admin_retry import HEADER, KEY, REPLAY, agents
from tests.test_store_jobs import SERVED, _copy
from tests.test_store_part_replay import headers
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world
from tests.test_upload_completion import DATASETS, RAW

cards = test_cds_feedback_replay.world


def receipt(store: AuditStore, kind: str) -> KeyRow:
    with store._db.snapshot() as db:
        (row,) = db.all(
            "SELECT org, principal, key_hash FROM idempotency_keys WHERE result_kind=?",
            (kind,),
        )
    key = store.idempotency.look_up(KeyScope(row["org"], row["principal"]), row["key_hash"])
    assert key is not None and key.state == "committed"
    return key


def without_reference(
    patch: pytest.MonkeyPatch, original: KeyRow, operation: Callable[[], Any]
) -> None:
    """The public reply for a lost identifier must not cause a second write."""
    lookup = IdempotencyKeys.look_up

    def short(keys: IdempotencyKeys, scope: KeyScope, hashed: str) -> KeyRow | None:
        result = lookup(keys, scope, hashed)
        if result and result.key_hash == original.key_hash:
            return replace(result, ids=original.ids[:-1])
        return result

    with patch.context() as changed:
        changed.setattr(IdempotencyKeys, "look_up", short)
        refused = operation()
    assert refused.status_code == 410 and "retry-after" not in refused.headers
    assert operation().headers[REPLAY] == "true"


def test_queued_receipt_requires_the_exact_job_mode_and_creation(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def submit() -> Any:
        return post(world, {"agent": SERVED, "dataset": {"name": "test"}})

    assert submit().status_code == 201
    before = queued(world)
    key = receipt(world.db, store_admin.JOB)
    ident, prior, event, mode, proof = key.ids
    assert mode == "ordinary"
    replay = agents(world).replay_admin
    with tenancy.acting_for(ORG_A):
        assert replay(key) is not None
        for fields in (
            (ident, prior, event, "unknown", proof),
            (ident, prior, event, mode, "short"),
            (ident, "0" * 64, event, mode, proof),
            (ident, prior, "0" * 64, mode, proof),
            (ident, prior, event, "reviewed", proof),
        ):
            assert replay(replace(key, ids=fields)) is None
    without_reference(monkeypatch, key, submit)
    assert queued(world) == before and world.db.verify()["ok"]


@pytest.mark.parametrize("incomplete", ["target", "config", "dataset_sha256"])
def test_an_unreadable_job_summary_returns_gone_without_requeueing(
    world: Store, incomplete: str
) -> None:
    body = {"agent": SERVED, "dataset": {"name": "test"}}
    first = post(world, body)
    assert first.status_code == 201
    changes = {
        "target": "UPDATE store_jobs SET target='{}' WHERE id=?",
        "config": "UPDATE store_jobs SET config='{' WHERE id=?",
        "dataset_sha256": "UPDATE store_jobs SET dataset_sha256='missing' WHERE id=?",
    }
    with world.db._db.session(exclusive=False) as db:
        db.all(changes[incomplete], (first.json()["id"],))
    refused = post(world, body)
    assert refused.status_code == 410
    assert len(queued(world)) == 1


def test_upload_receipt_requires_unambiguous_metadata_and_a_creation_event(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"name": "cases", "version": _copy(world), "content": RAW.decode()}

    def submit() -> Any:
        return world.client.post(DATASETS, json=body, headers=headers(world, KEY))

    assert submit().status_code == 201
    before = counts(world)
    key = receipt(world.db, store_admin.DATASET)
    ident, prior, event, skipped, proof = key.ids
    assert skipped == "-"
    replay = agents(world).replay_admin
    with tenancy.acting_for(ORG_A):
        assert replay(key) is not None
        for fields in (
            (ident, prior, event, skipped, "incomplete"),
            (ident, prior, event, "0", proof),
            (ident, prior, "0" * 64, skipped, proof),
        ):
            assert replay(replace(key, ids=fields)) is None

        def unreadable(org: str, dataset: str) -> dict[str, Any]:
            assert (org, dataset) == (ORG_A, ident)
            raise ValueError("missing metadata")

        assert store_admin.dataset_receipt(world.db, key, unreadable) is None
    without_reference(monkeypatch, key, submit)
    assert counts(world) == before and world.db.verify()["ok"]


def test_improvement_skips_are_canonical_counts_and_require_no_case_reads(sample: Sample) -> None:
    assert build(sample).status_code == 201
    world = sample.world
    key = receipt(world.db, store_admin.IMPROVEMENT)
    before = counts(world)
    assert key.ids[3] == "0"
    replay = agents(world).replay_admin
    with tenancy.acting_for(ORG_A):
        for number in ("-", "-1", "00", "0.0", "100000", "1"):
            assert replay(replace(key, ids=(*key.ids[:3], number, key.ids[4]))) is None
    assert build(sample).headers[REPLAY] == "true"
    assert counts(world) == before


def test_a_notice_receipt_needs_the_stored_version_and_its_acknowledgment(
    signed_in_app: tuple[TestClient, AuditStore],
) -> None:
    client, store = signed_in_app
    person = signed_in(store, role="reviewer")
    response = client.post("/api/notice/acknowledge", headers={**person, HEADER: KEY})
    assert response.status_code == 200
    key = receipt(store, "notice/1/required")
    replay = notice_replay(store)
    assert replay(replace(key, ids=())) is None
    assert replay(replace(key, ids=("unpublished",))) is None
    assert replay(replace(key, principal="another-reviewer")) is None
    original = replay(key)
    assert original is not None and original.body["version"] == notices.VERSION
    assert original.body["acknowledged"] and store.verify()["ok"]


def test_approval_receipt_needs_both_the_event_and_its_original_subject(db_target: str) -> None:
    with TestClient(create_app(db_path=db_target)) as client, AuditStore(db_target) as store:
        approval = client.post(
            "/api/governance",
            json={"agent_id": CLINICAL, "reference": "synthetic", "approver": "reviewer"},
            headers={HEADER: KEY},
        )
        assert approval.status_code == 201
        key = receipt(store, "approval")
        replay = approval_replay(store, "governance.approved", "governance")
        assert replay(replace(key, ids=())) is None
        other = approval_replay(store, "governance.approved", "registry_approval")
        assert other(key) is None
        original = replay(key)
        assert original is not None and original.body == approval.json()
        assert store.verify()["ok"]


def test_feedback_receipt_requires_the_selected_observation_for_every_card(cards: Cards) -> None:
    first, second, _ = cards.cards
    batch = overridden(first), overridden(second)
    assert cards.send(*batch, key=KEY).status_code == 200
    key = receipt(cards.store, "card_feedback")
    before = cards.events()
    with cards.store._db.snapshot() as db:
        row = db.one("SELECT agent_id FROM decisions WHERE id=?", (first,))
        assert row is not None
    agent = row["agent_id"]
    items = [
        {"card": card, "outcome": "overridden", "outcome_timestamp": AT_UTC}
        for card in (first, second)
    ]
    a, b, proof = key.ids
    replay = cards.store.replay_card_feedback
    assert replay(key, agent, SERVICE, items) is not None
    for incomplete in (
        replace(key, org="elsewhere"),
        replace(key, ids=(a, a, proof)),
        replace(key, ids=(a, "missing", proof)),
        replace(key, ids=(b, a, proof)),
        replace(key, ids=(a, b, "missing")),
    ):
        assert replay(incomplete, agent, SERVICE, items) is None
    assert replay(key, agent, SERVICE, [items[0], {**items[1], "outcome": "accepted"}]) is None
    assert cards.send(*batch, key=KEY).headers[REPLAY] == "true"
    assert cards.events() == before and cards.store.verify()["ok"]


def test_library_feedback_has_the_same_batch_and_deadline_limits(
    cards: Cards, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = cards.cards[0]
    with cards.store._db.snapshot() as db:
        row = db.one("SELECT agent_id FROM decisions WHERE id=?", (card,))
        assert row is not None
    agent = row["agent_id"]
    item = {"card": card, "outcome": "overridden", "outcome_timestamp": AT_UTC}
    record = cards.store.record_card_feedback
    assert record(agent, SERVICE, []) == []
    with pytest.raises(ReviewError, match="distinct"):
        record(agent, SERVICE, [item, item])
    with pytest.raises(ReviewError, match="at most 50"):
        record(agent, SERVICE, [{**item, "card": str(i)} for i in range(51)])
    with monkeypatch.context() as patch:
        # Advance the feedback budget only after the read completes.
        read = _feedback._previous_feedback
        now = _feedback.clock.monotonic

        def late(*args: Any) -> Any:
            result = read(*args)
            patch.setattr(_feedback.clock, "monotonic", lambda: now() + 10)
            return result

        patch.setattr(_feedback, "_previous_feedback", late)
        with pytest.raises(StoreBusy):
            record(agent, SERVICE, [item])
    assert not cards.events()
    assert len(record(agent, SERVICE, [item])) == 1 and cards.store.verify()["ok"]


def test_a_feedback_match_requires_a_dated_observation_and_readable_creation() -> None:
    item = {"outcome": "overridden", "outcome_timestamp": AT_UTC}
    card = {"agent_id": "a", "event": "decision.created", "org": "org", "id": "one"}
    for creation in ("{", "null", '{"org":"other"}'):
        with pytest.raises(UnknownCard):
            _feedback._authorized([{**card, "payload": creation}], "a", ["one"])
    for missing in (None, "not-a-date", "2026-10-18T16:00:00"):
        with pytest.raises(ReviewError):
            _feedback._feedback_time(missing)
    for content in ("{", "null", '{"org":"other"}'):
        prior = "0" * 64
        observed = {
            "event": "card.feedback",
            "decision_id": "one",
            "payload": content,
            "prev_hash": prior,
            "created_at": AT_UTC,
            "hash": event_hash(prior, "one", "card.feedback", content, AT_UTC),
        }
        for partial in (observed, {**observed, "payload": None}):
            with pytest.raises(ReviewError):
                _feedback._observation(partial, card, SERVICE, item)
