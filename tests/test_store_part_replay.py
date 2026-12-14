# SPDX-License-Identifier: Apache-2.0
"""Retried upload creation and replacement recover their own metadata without retaining bytes."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from mendari.client import Client
from mendari.core import failpoints
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from tests.conftest import postgres_target
from tests.support.registry import HTTPS
from tests.test_client_contract import JSON_DROPS, Dropping
from tests.test_idempotency import pooled_database
from tests.test_record_write import cut
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY, agents
from tests.test_store_uploads import ORG_A, ORG_B, Store, store_world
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
    assert begin(world, size=len(DATA) + 21).status_code == 422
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


@pytest.mark.parametrize("cut", JSON_DROPS)
def test_the_client_repeats_the_exact_bytes_and_uses_one_key_per_part(
    world: Store, cut: str
) -> None:
    transport = Dropping(world.client, {("POST", UPLOADS): [cut], ("PUT", PART): [cut]})
    with Client(
        HTTPS,
        session_cookie=headers(world, None)["cookie"],
        organization=ORG_A,
        transport=transport,
    ) as client:
        started = client.begin_upload(
            len(DATA), hashlib.sha256(DATA).hexdigest(), key="open-upload"
        )
        assert started.replayed == (cut != "before")
        sent = client.upload_part(started.body["upload"], 0, DATA, key="part-zero")
        assert sent.replayed == (cut != "before") and sent.body["received"] == len(DATA)
    assert [item[2] for item in transport.sent] == ["open-upload"] * 2 + ["part-zero"] * 2


@pytest.mark.parametrize("stage", ["begin", "part"])
@pytest.mark.parametrize("pooled", [False, True])
def test_lost_unchained_commit_receipt_resolves_from_the_original_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, stage: str
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as world:
        upload = begin(world, None).json()["upload"] if stage == "part" else ""
        pids: list[int] = []
        lose = cut(completed=True, url=url, pids=pids)

        def lost(name: str, info: Mapping[str, Any]) -> None:
            if claimed() is not None and not info["session"].exclusive and not pids:
                lose(name, info)

        def attempt() -> Any:
            return begin(world) if stage == "begin" else part(world, upload, KEY)

        with failpoints.install({"db.commit.sent": lost}):
            answer = attempt()
        assert len(pids) == 1
        assert answer.status_code == (201 if stage == "begin" else 200)
        assert answer.headers[REPLAY] == "true"
        assert attempt().json() == answer.json()
        with world.db._db.snapshot() as db:
            assert len(db.all("SELECT id FROM store_uploads")) == 1
            assert len(db.all("SELECT n FROM store_upload_parts")) == int(stage == "part")


@pytest.mark.parametrize("change", ["size", "digest", "date", "zone", "owner", "number", "total"])
def test_result_evidence_is_required_even_after_the_upload_is_gone(
    world: Store, change: str
) -> None:
    made = begin(world)
    upload = made.json()["upload"]
    is_part = change in ("number", "total")
    if is_part:
        assert part(world, upload, "piece").status_code == 200
    agents(world).finish_upload(ORG_A, upload)
    kind = "store_upload.part" if is_part else "store_upload.begun"
    with world.db._db.session(exclusive=False) as db:
        (row,) = db.all("SELECT ids FROM idempotency_keys WHERE result_kind=?", (kind,))
        refs = row["ids"].split()
        if change == "owner":
            db.all("UPDATE idempotency_keys SET claim='unrelated' WHERE result_kind=?", (kind,))
        else:
            index, value = {
                "size": (1, "0"),
                "digest": (2, "incomplete"),
                "date": (3, "unknown"),
                "zone": (3, "2026-10-12T16:00:00"),
                "number": (1, "-3"),
                "total": (2, "0"),
            }[change]
            refs[index] = value
            db.all("UPDATE idempotency_keys SET ids=? WHERE result_kind=?", (" ".join(refs), kind))
    answer = part(world, upload, "piece") if is_part else begin(world)
    assert answer.status_code == 410 and upload not in answer.text
    with world.db._db.snapshot() as db:
        assert not db.all("SELECT id FROM store_uploads")
