# SPDX-License-Identifier: Apache-2.0
"""A synthetic versioned archive. No AWS account, network or production database."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from threading import Lock

import pytest

from mendari import log_format as fmt
from mendari.core.audit import AuditStore
from mendari.core.log import hosted
from mendari.core.log.integrator import Integrator
from tests.support.log_tables import trusted
from tests.test_log_integrator import KEY, NEXT, chained


@dataclass(frozen=True)
class Version:
    data: bytes
    etag: str
    version: str


class Cut(BaseException):
    """The process stopped after the store accepted a write."""


class Bucket:
    def __init__(self, cut: int | None = None):
        self.objects: dict[str, list[Version]] = {}
        self.lock = Lock()
        self.cut = cut
        self.writes: list[str] = []
        self.checked = False

    def check(self) -> None:
        self.checked = True

    def get(self, path: str, *, limit: int) -> Version | None:
        assert self.checked
        with self.lock:
            value = self.objects.get(path, [None])[-1]
        if value is not None and len(value.data) > limit:
            raise ValueError("object too large")
        return value

    def list_heads(self, *, after: str | None = None, limit: int = 100) -> list[str]:
        assert self.checked
        with self.lock:
            return sorted(
                name for name in self.objects if name.startswith("heads/") and name > (after or "")
            )[:limit]

    def create(self, path: str, data: bytes) -> Version:
        return self._put(path, data, None)

    def replace(self, path: str, data: bytes, *, etag: str) -> Version:
        assert path in ("checkpoint", "log-keys.json")
        return self._put(path, data, etag)

    def _put(self, path: str, data: bytes, etag: str | None) -> Version:
        assert self.checked
        with self.lock:
            versions = self.objects.setdefault(path, [])
            if (versions[-1].etag if versions else None) != etag:
                raise FileExistsError(path)
            item = Version(data, hashlib.sha256(data).hexdigest(), str(len(versions) + 1))
            versions.append(item)
            self.writes.append(path)
            if len(self.writes) == self.cut:
                raise Cut
            return item

    def read(self, path: str) -> bytes:
        return self.objects[path][-1].data


def _made(target: str, store: AuditStore) -> fmt.TrustEntry:
    integrator = Integrator(store, KEY, NEXT)
    chained(store, 254, orgs=("private-a", "private-b", None))
    assert integrator.turn().signed
    chained(store, 2, orgs=("private-a", "private-b"))
    assert integrator.turn(introduce=True).introduced
    chained(store, 280, orgs=("private-a",))
    assert integrator.turn().signed
    return trusted(target, KEY)


def test_the_hosted_archive_is_a_complete_independently_verifiable_export(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = hosted.Archive(bucket, root)
    writer.bootstrap()
    result = writer.publish(store)
    assert result.heads == 3 and not result.more
    assert bucket.writes[-1] == "checkpoint"
    assert len(bucket.list_heads()) == 3
    assert not any("private-a" in name or "private-b" in name for name in bucket.objects)
    assert not any(name.startswith("tile/entries/") for name in bucket.objects)
    assert all(
        len(versions) == 1
        for name, versions in bucket.objects.items()
        if name not in ("checkpoint", "log-keys.json")
    )
    assert len(bucket.objects["checkpoint"]) == 3
    restored = writer.reconstruct()
    report = fmt.verify_log(restored, root)
    assert (report.leaves, report.heads, report.streams) == (538, 3, 2)
    assert writer.binding("private-a").count == 366
    assert writer.binding("private-b").count == 86
    assert writer.binding("unknown") is None
    wrote = len(bucket.writes)
    assert writer.publish(store).heads == 0
    assert len(bucket.writes) == wrote


def test_resume_after_every_durable_write_keeps_one_successor(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    complete = Bucket()
    writer = hosted.Archive(complete, root)
    writer.bootstrap()
    writer.publish(store)
    for end in range(1, len(complete.writes) + 1):
        bucket = Bucket(cut=end)
        first = hosted.Archive(bucket, root)
        with pytest.raises(Cut):
            first.bootstrap()
            first.publish(store)
        resumed = hosted.Archive(bucket, root)
        resumed.bootstrap()
        resumed.publish(store)
        assert bucket.list_heads() == complete.list_heads()
        assert bucket.read("checkpoint") == complete.read("checkpoint")
        assert fmt.verify_log(resumed.reconstruct(), root).heads == 3
        assert all(
            len(items) == 1
            for key, items in bucket.objects.items()
            if key not in ("checkpoint", "log-keys.json")
        )


def test_a_prepared_head_is_a_signing_floor_before_it_is_public(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = hosted.Archive(bucket, root)
    writer.bootstrap()
    bucket.cut = len(bucket.writes) + 1
    with pytest.raises(Cut):
        writer.publish(store)
    assert "checkpoint" not in bucket.objects
    assert bucket.writes[-1].startswith("private/next/")
    floor = hosted.Archive(bucket, root).floor()
    assert floor is not None and fmt.verify_head(floor.note, root).size == 255


def test_a_changed_unsigned_stream_index_never_reaches_a_private_bundle(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = hosted.Archive(bucket, root)
    writer.bootstrap()
    before = list(bucket.writes)
    with store._db.session(exclusive=False) as db:
        db.all("UPDATE log_leaves SET org_n = 99 WHERE leaf = 1")
    with pytest.raises(hosted.ArchiveRefused, match="org_walk"):
        writer.publish(store)
    assert bucket.writes == before
