# SPDX-License-Identifier: Apache-2.0
"""Retried upload creation and replacement recover their own metadata without retaining bytes."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest

from mendari.client import Client
from mendari.core import failpoints
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from tests.support.registry import HTTPS
from tests.test_client_contract import Dropping
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY, agents
from tests.test_store_uploads import ORG_A, ORG_B, Store
from tests.test_store_uploads import world as world

UPLOADS = "/api/store/uploads"
PART = UPLOADS + "/{upload_id}/parts/{n}"
DATA = b'{"synthetic":1}'
BODY = {"size": len(DATA) + 20, "sha256": hashlib.sha256(DATA).hexdigest()}


def headers(world: Store, key: str | None, org: str = ORG_A) -> dict[str, str]:
    person = world.as_(org, "agent_author")
    return {**person, **({HEADER: key} if key else {})}


def begin(world: Store, key: str | None = KEY, **body: Any) -> Any:
    return world.client.post(UPLOADS, headers=headers(world, key), json={**BODY, **body})


def part(world: Store, upload: str, key: str | None, data: bytes = DATA, n: int = 0) -> Any:
    return world.client.put(
        PART.format(upload_id=upload, n=n),
        content=data,
        headers={**headers(world, key), "content-type": "application/octet-stream"},
    )


def again(first: Any, later: Any) -> None:
    assert first.status_code in (200, 201) and later.status_code == first.status_code
    assert later.headers[REPLAY] == "true"
    assert later.json() == {**first.json(), "replay": COMPLETE}


def test_delayed_part_retries_cannot_replace_later_bytes_or_totals(world: Store) -> None:
    first = begin(world)
    assert first.status_code == 201, first.text
    upload = first.json()["upload"]
    answer = part(world, upload, "first-part")
    assert answer.json() == {"upload": upload, "part": 0, "received": len(DATA)}
    assert part(world, upload, "second-part", b"next", 1).json()["received"] == len(DATA) + 4
    assert part(world, upload, None, b"new").json()["received"] == 7
    again(first, begin(world))
    again(answer, part(world, upload, "first-part"))
    # These are different bytes even though both parse to the same JSON value.
    assert part(world, upload, "first-part", DATA + b" ").status_code == 422
    assert part(world, upload, "first-part", n=1).status_code == 422
    assert begin(world, size=BODY["size"] + 1).status_code == 422
    with world.db._db.snapshot() as db:
        held = db.all("SELECT data FROM store_upload_parts WHERE upload_id=? ORDER BY n", (upload,))
        assert [bytes(row["data"]) for row in held] == [b"new", b"next"]
        rows = db.all("SELECT * FROM idempotency_keys WHERE org=?", (ORG_A,))
        assert len(rows) == 3 and all(
            secret not in str(rows) for secret in ('"synthetic":1', KEY, "first-part")
        )
    agents(world).finish_upload(ORG_A, upload)
    again(answer, part(world, upload, "first-part"))
    again(first, begin(world))
    assert part(world, upload, "fresh").status_code == 404
    assert world.db.verify()["ok"]


def test_upload_replay_precedes_the_capacity_check_and_stays_scoped(world: Store) -> None:
    from mendari.core.agent_store import MAX_PENDING_UPLOADS

    first = begin(world)
    assert first.status_code == 201, first.text
    upload = first.json()["upload"]
    for i in range(MAX_PENDING_UPLOADS - 1):
        assert begin(world, f"another-{i}").status_code == 201
    assert begin(world, "beyond").status_code == 429
    again(first, begin(world))
    path = PART.format(upload_id=upload, n=0)
    assert part(world, upload, "saved").status_code == 200
    assert (
        world.client.put(path, content=DATA, headers=headers(world, "saved", ORG_B)).status_code
        == 404
    )
    viewer = {**world.as_(ORG_A, "viewer"), HEADER: KEY}
    assert world.client.post(UPLOADS, json=BODY, headers=viewer).status_code == 403
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET ids='bad' WHERE org=?", (ORG_A,))
    for answer in (begin(world), part(world, upload, "saved")):
        assert answer.status_code == 410 and upload not in answer.text


@pytest.mark.parametrize("stage", ["begin", "part"])
def test_concurrent_upload_writers_replay_one_result(world: Store, stage: str) -> None:
    headers(world, None)
    upload = begin(world, None).json()["upload"] if stage == "part" else ""
    barrier = Barrier(2, timeout=15)

    def send(i: int) -> Any:
        barrier.wait()
        return begin(world) if stage == "begin" else part(world, upload, KEY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, range(2)))
    first, second = sorted(results, key=lambda answer: REPLAY in answer.headers)
    again(first, second)
    with world.db._db.snapshot() as db:
        assert len(db.all("SELECT id FROM store_uploads")) == 1
        assert len(db.all("SELECT n FROM store_upload_parts")) == int(stage == "part")


@pytest.mark.parametrize("stage", ["begin", "part"])
@pytest.mark.parametrize("point", ["db.commit.before", "db.commit.after"])
def test_an_interrupted_upload_transaction_resolves_as_one_request(
    world: Store, stage: str, point: str
) -> None:
    upload = begin(world, None).json()["upload"] if stage == "part" else ""
    calls: list[str] = []

    def attempt() -> Any:
        return begin(world) if stage == "begin" else part(world, upload, KEY)

    def cut(name: str, info: Mapping[str, Any]) -> None:
        claim = claimed()
        if claim is not None and not calls and claim.result_kind.startswith("store_upload."):
            calls.append(name)
            raise StoreBusy("statement")

    with failpoints.install({point: cut}):
        first = attempt()
    assert calls == [point]
    second = attempt()
    assert second.status_code == (201 if stage == "begin" else 200), second.text
    if point.endswith("before"):
        assert first.status_code == 503 and REPLAY not in second.headers
    else:
        assert first.status_code == second.status_code and first.headers[REPLAY] == "true"
        assert first.json() == second.json()
    again(second, attempt())


def test_the_client_repeats_the_exact_bytes_and_uses_one_key_per_part(world: Store) -> None:
    transport = Dropping(world.client, {("POST", UPLOADS): ["after"], ("PUT", PART): ["after"]})
    with Client(
        HTTPS,
        session_cookie=headers(world, None)["cookie"],
        organization=ORG_A,
        transport=transport,
    ) as client:
        started = client.begin_upload(
            len(DATA), hashlib.sha256(DATA).hexdigest(), key="open-upload"
        )
        assert started.replayed
        sent = client.upload_part(started.body["upload"], 0, DATA, key="part-zero")
        assert sent.replayed and sent.body["received"] == len(DATA)
    assert [item[2] for item in transport.sent] == ["open-upload"] * 2 + ["part-zero"] * 2
