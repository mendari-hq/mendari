# SPDX-License-Identifier: Apache-2.0
"""A staged upload has one consumer, even when callers send distinct keys."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from mendari.client import Client
from mendari.core import agent_store, db, failpoints, upload_lease
from mendari.core.agent import load_agent
from mendari.core.agent_store import AgentStore
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from mendari.hub import archive
from tests.conftest import postgres_target
from tests.support.registry import HTTPS
from tests.test_client_contract import JSON_DROPS, Dropping
from tests.test_idempotency import pooled_database
from tests.test_record_write import cut
from tests.test_store_admin_retry import COMPLETE, KEY, REPLAY, agents
from tests.test_store_jobs import CASES, _author, _copy
from tests.test_store_part_replay import UPLOADS, begin, headers, part
from tests.test_store_uploads import ORG_A, ORG_B, Store, agent_dir, store_world
from tests.test_store_uploads import world as world

FINISH = UPLOADS + "/{upload_id}/complete"
DATASETS = "/api/store/datasets"
RAW = ("\n".join(CASES[:4]) + "\n").encode()


def signed(site: Store) -> bytes:
    return archive.build(load_agent(agent_dir(site.tmp)), site.key)


def stage(site: Store, data: bytes) -> str:
    send = begin(site, None, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    assert send.status_code == 201
    upload = str(send.json()["upload"])
    half = len(data) // 2
    for n, value in enumerate([data[:half], data[half:]]):
        assert part(site, upload, None, value, n).status_code == 200
    return upload


def consume(
    site: Store, upload: str, *, key: str | None = KEY, version: str | None = None, org: str = ORG_A
) -> Any:
    if version is not None:
        return site.client.post(
            DATASETS,
            json={"version": version, "upload": upload, "name": "cases"},
            headers=headers(site, key, org),
        )
    return site.client.post(FINISH.format(upload_id=upload), headers=headers(site, key, org))


def objects(site: Store, table: str) -> int:
    with site.db._db.snapshot() as db:
        return len(db.all(f"SELECT * FROM {table}"))


@pytest.mark.parametrize("dataset", [False, True])
def test_signed_archive_and_dataset_completion_each_recover_after_cleanup(
    world: Store, dataset: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = _copy(world) if dataset else None
    upload = stage(world, RAW if dataset else signed(world))
    first = consume(world, upload, version=version)
    assert first.status_code == 201, first.text
    assert objects(world, "store_uploads") == objects(world, "store_upload_parts") == 0
    assert consume(world, upload, version=version, key="different").status_code == 404
    assert consume(world, upload, version=version, org=ORG_B).status_code == 404

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("a committed receipt reassembled an upload or repeated its checks")

    for method in ("uploaded", "add_dataset", "admit", "finish_upload"):
        monkeypatch.setattr(AgentStore, method, forbidden)
    replay = consume(world, upload, version=version)
    assert replay.status_code == 201 and replay.headers[REPLAY] == "true"
    assert replay.json() == {**first.json(), "replay": COMPLETE}
    assert objects(world, "store_datasets" if dataset else "store_versions") == 1
    assert world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("dataset", [False, True])
@pytest.mark.parametrize("keyed", [False, True])
def test_parts_and_other_consumers_cannot_change_a_claimed_upload(
    world: Store, dataset: bool, keyed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = _copy(world, name="evaluation-target")
    upload = stage(world, RAW if dataset else signed(world))
    joined, proceed = Event(), Event()
    original = AgentStore.uploaded

    def slow(self: AgentStore, *args: Any, **kw: Any) -> bytes:
        data = original(self, *args, **kw)
        if not joined.is_set():
            joined.set()
            assert proceed.wait(30)
        return data

    monkeypatch.setattr(AgentStore, "uploaded", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(
            consume, world, upload, key=KEY if keyed else None, version=version if dataset else None
        )
        try:
            assert joined.wait(20)
            for other in (None, "concurrent"):
                for target in (None, version):
                    paired = f"{other}-{target is not None}" if other else None
                    refused = consume(world, upload, key=paired, version=target)
                    assert refused.status_code in (409, 503) and "retry-after" in refused.headers
                assert part(world, upload, other, b"x").status_code in (409, 503)
            assert (
                objects(world, "store_uploads") == 1 and objects(world, "store_upload_parts") == 2
            )
        finally:
            proceed.set()
        reply = request.result()
    assert reply.status_code == 201, reply.text
    assert objects(world, "store_uploads") == objects(world, "store_upload_parts") == 0
    assert world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("bad", [True, False])
def test_the_terminal_disposition_survives_failed_cleanup(
    world: Store, bad: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = stage(world, b"not a valid archive" if bad else signed(world))

    def busy(*a: Any, **kw: Any) -> None:
        raise StoreBusy("statement")

    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, "finish_upload", busy)
        first = consume(world, upload)
    assert first.status_code == (422 if bad else 201), first.text
    assert objects(world, "store_uploads") == 1
    assert part(world, upload, None, b"other").status_code == 404
    assert consume(world, upload, key=None).status_code == 404
    assert consume(world, upload, key="other").status_code == 404
    retried = consume(world, upload)
    assert retried.status_code == first.status_code and retried.headers[REPLAY] == "true"
    if bad:
        assert "phi" not in retried.json() and "retry-after" not in retried.headers
    agents(world).finish_upload(ORG_A, upload)
    assert consume(world, upload).status_code == first.status_code
    assert objects(world, "store_versions") == int(not bad)
    assert objects(world, "store_upload_parts") == 0


def test_retryable_interruption_preserves_the_staged_bytes(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = stage(world, signed(world))

    def busy(*a: Any, **kw: Any) -> None:
        raise StoreBusy("statement")

    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, "admit", busy)
        refused = consume(world, upload)
    assert refused.status_code == 503 and "retry-after" in refused.headers
    assert objects(world, "store_upload_parts") == 2
    assert consume(world, upload).status_code == 201
    assert objects(world, "store_versions") == 1


def test_a_new_key_can_create_a_distinct_inline_dataset(world: Store) -> None:
    version = _copy(world)
    target = {"name": "cases", "version": version, "content": RAW.decode()}
    first = world.client.post(DATASETS, json=target, headers=headers(world, KEY))
    assert first.status_code == 201, first.text
    same = world.client.post(DATASETS, json=target, headers=headers(world, KEY))
    assert same.headers[REPLAY] == "true" and same.json() == {**first.json(), "replay": COMPLETE}
    changed = {**target, "name": "other"}
    assert world.client.post(DATASETS, json=changed, headers=headers(world, KEY)).status_code == 422
    next_one = world.client.post(DATASETS, json=target, headers=headers(world, "later"))
    assert next_one.status_code == 201 and next_one.json()["id"] != first.json()["id"]
    assert objects(world, "store_datasets") == 2


@pytest.mark.parametrize("cut", JSON_DROPS)
def test_both_client_methods_recover_a_lost_final_answer(world: Store, cut: str) -> None:
    version = _copy(world, name="evaluation-target")
    upload = stage(world, signed(world))
    data = stage(world, RAW)
    transport = Dropping(world.client, {("POST", FINISH): [cut]})
    with Client(
        HTTPS, session_cookie=_author(world)["cookie"], organization=ORG_A, transport=transport
    ) as client:
        draft = client.complete_upload(upload, key="draft")
        assert draft.replayed == (cut != "before") and draft.body["state"] == "draft"
        for key, arguments in (("joined", {"upload": data}), ("inline", {"content": RAW.decode()})):
            transport.plan[("POST", DATASETS)] = [cut]
            result = client.add_dataset("cases", version, key=key, **arguments)
            assert result.replayed == (cut != "before") and result.body["cases"] == 4
        with pytest.raises(ValueError):
            client.add_dataset("cases", version, upload=data, content=RAW.decode())
    assert objects(world, "store_datasets") == 2
    assert objects(world, "store_uploads") == objects(world, "store_upload_parts") == 0


def test_an_abandoned_owner_cannot_consume_or_release_the_successors_bytes(world: Store) -> None:
    version = _copy(world)
    upload = stage(world, RAW)
    store = agents(world)
    first = store.claim_upload(ORG_A, upload, None)
    with world.db._db.session(exclusive=False) as conn:
        conn.all(
            "UPDATE idempotency_keys SET lease_until=0 WHERE result_kind='store_upload.consume'"
        )
    second = store.claim_upload(ORG_A, upload, None)
    assert second.owner != first.owner and second.generation == first.generation + 1
    first.release()
    with pytest.raises(StoreBusy):
        store.finish_upload(ORG_A, upload)
    with pytest.raises(StoreBusy):
        store.add_dataset(ORG_A, RAW, by="author", name="sample", digest=version, lease=first)
    assert objects(world, "store_datasets") == 0
    made = store.add_dataset(ORG_A, RAW, by="author", name="sample", digest=version, lease=second)
    assert made["cases"] == 4 and objects(world, "store_datasets") == 1
    assert consume(world, upload, key=None, version=version).status_code == 404
    with world.db._db.snapshot() as conn:
        assert (
            sum(
                row["datasets"]
                for row in conn.all("SELECT datasets FROM store_usage WHERE org=?", (ORG_A,))
            )
            == 1
        )
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("legacy", [False, True])
def test_an_expired_or_legacy_leftover_never_gives_a_second_result(
    world: Store, legacy: bool
) -> None:
    version = _copy(world)
    upload = stage(world, RAW)
    assert upload_lease.issued(upload)
    with world.db._db.session(exclusive=False) as conn:
        if legacy:
            old = str(uuid.uuid4())
            conn.all("UPDATE store_upload_parts SET upload_id=? WHERE upload_id=?", (old, upload))
            conn.all("UPDATE store_uploads SET id=? WHERE id=?", (old, upload))
            upload = old
        else:
            conn.all(
                "UPDATE store_uploads SET created_at=? WHERE id=?",
                ("2000-01-01T00:00:00.000+00:00", upload),
            )
    assert part(world, upload, None).status_code == 404
    assert consume(world, upload, version=version).status_code == 404
    assert objects(world, "store_datasets") == 0
    if not legacy:
        assert begin(world, None).status_code == 201
        assert objects(world, "store_upload_parts") == 0


def test_pending_capacity_is_available_after_consumption_even_if_cleanup_failed(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("row")

    monkeypatch.setattr(AgentStore, "finish_upload", busy)
    for index in range(agent_store.MAX_PENDING_UPLOADS + 1):
        upload = stage(world, b"bad archive")
        assert consume(world, upload, key=f"bad-{index}").status_code == 422
    assert begin(world, None).status_code == 201
    assert objects(world, "store_uploads") == 1 and objects(world, "store_upload_parts") == 0


def test_full_dataset_write_includes_the_seal_event_and_both_guards(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = _copy(world)
    observed: list[int] = []
    measured = db.Session.planned_bytes

    def capture(self: db.Session, writes: Any) -> int:
        count = measured(self, writes)
        observed.append(count)
        return count

    monkeypatch.setattr(db.Session, "planned_bytes", capture)
    upload = stage(world, RAW)
    assert consume(world, upload, version=version).status_code == 201
    [size] = observed
    assert size > len(RAW)
    monkeypatch.setattr(agent_store, "_dataset_bytes", lambda: size - 1)
    another = stage(world, RAW)
    result = consume(world, another, key="overflow", version=version)
    assert result.status_code == 413 and observed == [size, size]
    retry = consume(world, another, key="overflow", version=version)
    assert retry.status_code == 413 and retry.headers[REPLAY] == "true"
    assert objects(world, "store_datasets") == 1 and objects(world, "store_upload_parts") == 0
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("phase", ["lease", "publish", "unkeyed", "refuse"])
def test_a_lost_postgres_count_needs_the_exact_finalization_witness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, phase: str
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        version = _copy(site)
        upload = stage(site, b"invalid" if phase == "refuse" else RAW)
        key = None if phase == "unkeyed" else KEY
        pids: list[int] = []
        lose = cut(completed=True, url=url, pids=pids)
        unchained: list[str] = []

        def interrupted(name: str, info: Mapping[str, Any]) -> None:
            if pids:
                return
            if info["session"].exclusive:
                if phase in ("publish", "unkeyed"):
                    lose(name, info)
            elif claimed("store_dataset.created") is not None:
                unchained.append(name)
                if (phase == "lease" and len(unchained) == 1) or (
                    phase == "refuse" and len(unchained) == 2
                ):
                    lose(name, info)

        with failpoints.install({"db.commit.sent": interrupted}):
            response = consume(site, upload, key=key, version=version)
        assert len(pids) == 1
        assert response.status_code == (422 if phase == "refuse" else 201), response.text
        if key is not None:
            again = consume(site, upload, key=key, version=version)
            assert again.headers[REPLAY] == "true" and again.status_code == response.status_code
        assert objects(site, "store_datasets") == int(phase != "refuse")
        assert objects(site, "store_upload_parts") == 0 and site.db.verify(notes=True)["ok"]
