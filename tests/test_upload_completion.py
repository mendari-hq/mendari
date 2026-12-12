# SPDX-License-Identifier: Apache-2.0
"""A staged upload has one consumer, even when callers send distinct keys."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any

import pytest

from mendari.client import Client
from mendari.core.agent import load_agent
from mendari.core.agent_store import AgentStore
from mendari.errors import StoreBusy
from mendari.hub import archive
from tests.support.registry import HTTPS
from tests.test_client_contract import Dropping
from tests.test_store_admin_retry import COMPLETE, KEY, REPLAY, agents
from tests.test_store_jobs import CASES, _author, _copy
from tests.test_store_part_replay import UPLOADS, begin, headers, part
from tests.test_store_uploads import ORG_A, ORG_B, Store, agent_dir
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
                    refused = consume(world, upload, key=other, version=target)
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


def test_both_client_methods_recover_a_lost_final_answer(world: Store) -> None:
    version = _copy(world, name="evaluation-target")
    upload = stage(world, signed(world))
    data = stage(world, RAW)
    transport = Dropping(
        world.client, {("POST", FINISH): ["after"], ("POST", DATASETS): ["after", "after"]}
    )
    with Client(
        HTTPS, session_cookie=_author(world)["cookie"], organization=ORG_A, transport=transport
    ) as client:
        draft = client.complete_upload(upload, key="draft")
        assert draft.replayed and draft.body["state"] == "draft"
        for key, arguments in (("joined", {"upload": data}), ("inline", {"content": RAW.decode()})):
            result = client.add_dataset("cases", version, key=key, **arguments)
            assert result.replayed and result.body["cases"] == 4
        with pytest.raises(ValueError):
            client.add_dataset("cases", version, upload=data, content=RAW.decode())
    assert objects(world, "store_datasets") == 2
    assert objects(world, "store_uploads") == objects(world, "store_upload_parts") == 0
