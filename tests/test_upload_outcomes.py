# SPDX-License-Identifier: Apache-2.0
"""Recover the exact disposition of the staged bytes after an interrupted commit."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from mendari.core import agent_store, db, failpoints, upload_lease
from mendari.errors import StoreBusy
from tests.test_store_admin_retry import KEY, REPLAY
from tests.test_store_jobs import _copy
from tests.test_store_part_replay import begin, part
from tests.test_store_uploads import Store
from tests.test_store_uploads import world as world
from tests.test_upload_completion import RAW, consume, objects, signed, stage


def status(world: Store) -> str:
    with world.db._db.snapshot() as conn:
        row = conn.one(
            "SELECT state FROM idempotency_keys WHERE result_kind='store_upload.consume'"
        )
        assert row is not None
        return str(row["state"])


@pytest.mark.parametrize("dataset", [True, False])
@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("fault", ["after", "confirmation"])
def test_unkeyed_completion_never_invites_a_repeat_after_it_consumed_the_upload(
    world: Store, monkeypatch: pytest.MonkeyPatch, dataset: bool, valid: bool, fault: str
) -> None:
    version = _copy(world) if dataset else None
    upload = stage(world, (RAW if dataset else signed(world)) if valid else b"invalid")
    original = upload_lease.Lease.settle
    settled = []

    def interrupt(
        lease: upload_lease.Lease, session: db.Session, *args: Any, **kwargs: Any
    ) -> None:
        settled.append(lease.generation)
        if fault == "after":
            with failpoints.install({"db.commit.after": failpoints.fail(StoreBusy("connection"))}):
                original(lease, session, *args, **kwargs)
        else:
            commit = session.commit_with

            def missing(*a: Any, **kw: Any) -> Any:
                result = commit(*a, **kw)
                session.counts = None
                return result

            def busy(*a: Any, **kw: Any) -> None:
                raise StoreBusy("connection")

            with monkeypatch.context() as patch:
                patch.setattr(session, "commit_with", missing)
                patch.setattr(upload_lease.Lease, "_confirmed", busy)
                original(lease, session, *args, **kwargs)

    monkeypatch.setattr(upload_lease.Lease, "settle", interrupt)
    answer = consume(world, upload, version=version, key=None)
    assert settled == [0] and status(world) == "committed"
    assert "retry-after" not in answer.headers
    if fault == "after":
        assert answer.status_code == (201 if valid else 422)
        assert objects(world, "store_upload_parts") == 0
    else:
        assert answer.status_code == 503 and answer.json()["error"] == "PartlyDone"
    assert consume(world, upload, version=version, key=None).status_code == 404
    assert objects(world, "store_datasets" if dataset else "store_versions") == int(valid)
    assert world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("key", [None, KEY])
@pytest.mark.parametrize("dataset", [True, False])
def test_a_rolled_back_refusal_releases_the_exact_owner(
    world: Store, monkeypatch: pytest.MonkeyPatch, key: str | None, dataset: bool
) -> None:
    version = _copy(world) if dataset else None
    upload = stage(world, b"invalid")
    reject = upload_lease.Lease.reject

    def abort(*args: Any, **kwargs: Any) -> None:
        with failpoints.install({"db.commit.before": failpoints.fail(StoreBusy("statement"))}):
            reject(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(upload_lease.Lease, "reject", abort)
        result = consume(world, upload, version=version, key=key)
    assert result.status_code == 503 and "retry-after" in result.headers
    assert status(world) == "released"
    assert objects(world, "store_upload_parts") == 2
    assert consume(world, upload, version=version, key=key).status_code == 422
    assert status(world) == "committed"
    assert objects(world, "store_upload_parts") == 0


@pytest.mark.parametrize("key", [None, KEY])
@pytest.mark.parametrize("dataset", [True, False])
def test_room_can_be_made_for_the_same_staged_bytes_after_a_quota_refusal(
    world: Store, monkeypatch: pytest.MonkeyPatch, key: str | None, dataset: bool
) -> None:
    version = _copy(world) if dataset else None
    upload = stage(world, RAW if dataset else signed(world))
    with monkeypatch.context() as patch:
        patch.setenv("MENDARI_STORE_ORG_BYTES", "1")
        refused = consume(world, upload, version=version, key=key)
    assert refused.status_code == 413 and REPLAY not in refused.headers
    assert objects(world, "store_upload_parts") == 2 and status(world) == "released"
    assert consume(world, upload, version=version, key=key).status_code == 201
    assert status(world) == "committed"
    assert objects(world, "store_upload_parts") == 0
    assert world.db.verify(notes=True)["ok"]


def test_legacy_parts_can_expire_without_occupying_any_current_upload_slot(world: Store) -> None:
    stale = []
    for _ in range(agent_store.MAX_PENDING_UPLOADS):
        upload = stage(world, RAW)
        ident = str(uuid.uuid4())
        stale.append(ident)
        with world.db._db.session(exclusive=False) as conn:
            conn.all("UPDATE store_upload_parts SET upload_id=? WHERE upload_id=?", (ident, upload))
            conn.all("UPDATE store_uploads SET id=? WHERE id=?", (ident, upload))
    for _ in stale:
        assert begin(world, None).status_code == 201
    assert begin(world, None).status_code == 429
    for ident in stale:
        assert part(world, ident, None).status_code == 404
        assert consume(world, ident, key=None).status_code == 404
    assert objects(world, "store_upload_parts") == len(stale) * 2


@pytest.mark.parametrize("key", [None, KEY])
@pytest.mark.parametrize("dataset", [True, False])
def test_completion_rechecks_the_last_daily_place_in_the_same_opening(
    world: Store, monkeypatch: pytest.MonkeyPatch, key: str | None, dataset: bool
) -> None:
    from tests.test_store_jobs import _dataset

    target = _copy(world, name="target")
    if dataset:
        assert _dataset(world, target, n=2).status_code == 201
    version = target if dataset else None
    upload = stage(world, RAW if dataset else signed(world))
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_uploads=2,store_datasets=2")
    answer = consume(world, upload, version=version, key=key)
    assert answer.status_code == 201
    if key is not None:
        again = consume(world, upload, version=version, key=key)
        assert again.status_code == 201 and again.headers[REPLAY] == "true"
    assert objects(world, "store_datasets" if dataset else "store_versions") == 2
    assert world.db.verify(notes=True)["ok"]
