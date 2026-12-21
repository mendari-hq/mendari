# SPDX-License-Identifier: Apache-2.0
"""A synthetic versioned archive. No AWS account, network or production database."""

from __future__ import annotations

import hashlib
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Lock
from typing import Any

import pytest

from mendari import log_format as fmt
from mendari.core import clock, ids
from mendari.core.audit import AuditStore
from mendari.core.log import archive_stage, hosted
from mendari.core.log.integrator import Integrator
from mendari.core.log.s3 import Conflict, Damaged
from mendari.core.log.s3 import Object as Version
from tests.support.log_tables import trusted
from tests.test_log_export import CLI, NODE, entry_file
from tests.test_log_integrator import KEY, NEXT, chained

MAPPING_KEY = os.urandom(32)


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
            value = self.objects[path][-1] if path in self.objects else None
        if value is not None and len(value.data) > limit:
            raise Damaged("archive_limit")
        return value

    def list_heads(self, *, after: str | None = None, limit: int = 100) -> list[str]:
        assert self.checked
        with self.lock:
            return sorted(
                name for name in self.objects if name.startswith("heads/") and name > (after or "")
            )[:limit]

    def later_progress(self, after: str) -> bool:
        assert self.checked
        folder = after.rsplit("/", 1)[0] + "/"
        with self.lock:
            return any(name.startswith(folder) and name > after for name in self.objects)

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
                raise Conflict("archive_conflict")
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


def test_a_publication_reuses_one_bounded_worker_pool_and_drains_it(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    root = _made(db_target, store)
    bucket = Bucket()
    writer = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, workers=2)
    writer.bootstrap()
    monkeypatch.setattr(archive_stage, "PAGE", 64)
    workers: set[threading.Thread] = set()
    main = threading.current_thread()
    confirm = writer._confirm
    lock = Lock()

    def observed(item: tuple[str, str, str]) -> None:
        with lock:
            if threading.current_thread() is not main:
                workers.add(threading.current_thread())
        confirm(item)

    monkeypatch.setattr(writer, "_confirm", observed)
    assert writer.publish(store).heads == 3
    assert 1 <= len(workers) <= 2
    assert all(not worker.is_alive() for worker in workers)


def test_the_hosted_archive_is_a_complete_independently_verifiable_export(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY)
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
    a, b = writer.binding("private-a"), writer.binding("private-b")
    assert a and a.count == 366
    assert b and b.count == 86 and a.bundle != b.bundle
    assert writer.binding("unknown") is None

    def no_write(*args: Any, **kwargs: Any) -> None:
        pytest.fail("an idle healthy call attempted a conditional write")

    monkeypatch.setattr(bucket, "create", no_write)
    monkeypatch.setattr(bucket, "replace", no_write)
    wrote = len(bucket.writes)
    assert _archive(bucket, root).publish(store) == hosted.Published(0, False, 538, result.time)
    assert len(bucket.writes) == wrote


def test_resume_after_every_durable_write_keeps_one_successor(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    complete = Bucket()
    writer = hosted.Archive(complete, root, mapping_key=MAPPING_KEY)
    writer.bootstrap()
    writer.publish(store)
    for end in range(1, len(complete.writes) + 1):
        bucket = Bucket(cut=end)
        first = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, workers=1)
        with pytest.raises(Cut):
            first.bootstrap()
            first.publish(store)
        resumed = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY)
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
    writer = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY)
    writer.bootstrap()
    bucket.cut = len(bucket.writes) + 1
    with pytest.raises(Cut):
        writer.publish(store)
    assert "checkpoint" not in bucket.objects
    assert bucket.writes[-1].startswith("private/next/")
    floor = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY).floor()
    assert floor is not None and fmt.verify_head(floor.note, root).size == 255
    before = bucket.writes.copy()
    assert _archive(bucket, root).awaiting_publication(store)
    assert before == bucket.writes


def test_scheduler_distinguishes_an_empty_log_from_a_missing_signed_history(
    store: AuditStore, db_target: str
) -> None:
    root = trusted(db_target, KEY)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    assert not writer.awaiting_publication(store)
    chained(store, 3)
    assert Integrator(store, KEY).turn().signed
    assert writer.publish(store).heads == 1
    before = bucket.writes.copy()
    with store._db.session(exclusive=False) as db:
        db.all("DELETE FROM log_heads")
    with pytest.raises(hosted.ArchiveRefused, match=fmt.ROLLED_BACK):
        _archive(bucket, root).awaiting_publication(store)
    assert before == bucket.writes
    assert fmt.verify_log(_archive(bucket, root).reconstruct(), root).heads == 1


def test_a_changed_unsigned_stream_index_never_reaches_a_private_bundle(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY)
    writer.bootstrap()
    before = list(bucket.writes)
    with store._db.session(exclusive=False) as db:
        db.all("UPDATE log_leaves SET org_n = 99 WHERE leaf = 1")
    with pytest.raises(hosted.ArchiveRefused, match="org_walk"):
        writer.publish(store)
    assert bucket.writes == before


def _archive(bucket: Bucket, root: fmt.TrustEntry) -> hosted.Archive:
    return hosted.Archive(bucket, root, mapping_key=MAPPING_KEY)


def test_recovery_reads_each_history_page_and_requires_the_committed_head(
    store: AuditStore, db_target: str
) -> None:
    class Paged(Bucket):
        stop_after: str | None = None

        def list_heads(self, *, after: str | None = None, limit: int = 100) -> list[str]:
            if self.stop_after is not None and self.stop_after == after:
                return []
            # Return short pages to the history reader. Leave publication probes intact.
            return super().list_heads(after=after, limit=1 if limit == 100 else limit)

    root = _made(db_target, store)
    bucket = Paged()
    writer = _archive(bucket, root)
    writer.bootstrap()
    assert writer.publish(store).heads == 3
    store.close()
    before = bucket.writes.copy()
    recovered = _archive(bucket, root).reconstruct()
    assert fmt.verify_log(recovered, root).heads == 3
    bucket.stop_after = bucket.list_heads()[0]
    with pytest.raises(hosted.ArchiveRefused, match="missing_head"):
        _archive(bucket, root).reconstruct()
    bucket.stop_after = None
    assert _archive(bucket, root).reconstruct() == recovered
    assert bucket.writes == before


def test_private_reconstruction_after_cold_pages_and_heartbeats(
    store: AuditStore, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    _archive(bucket, root).bootstrap()
    monkeypatch.setattr(archive_stage, "PAGE", 23)
    monkeypatch.setattr(archive_stage, "TOUCHED", 2)
    # One page per invocation, including across a key introduction and partial tiles.
    for _ in range(300):
        ran = _archive(bucket, root).publish(store, max_pages=1)
        if not ran.more:
            break
    assert not ran.more and ran.size == 538
    assert len(bucket.list_heads()) == 3
    assert Integrator(store, NEXT).turn(heartbeat=True).signed
    assert _archive(bucket, root).publish(store).heads == 1
    copy = tmp_path / "recovered"
    entry = entry_file(db_target, tmp_path)
    store.close()
    report = _archive(bucket, root).restore(copy)
    assert (report.leaves, report.heads, report.streams) == (538, 4, 2)
    assert not copy.stat().st_mode & 0o077
    with pytest.raises(FileExistsError):
        _archive(bucket, root).restore(copy)
    if NODE is None or not CLI.exists():
        pytest.skip("build verifiers/log to check the offline copy with Node")
    process = subprocess.run(
        [NODE, str(CLI), "verify-dir", str(copy), "--entry", str(entry)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert "valid: 538 leaves, 4 heads, 2 organizations' streams" in process.stdout


def test_a_cut_before_the_first_public_key_cannot_undo_a_rotation(
    store: AuditStore, db_target: str
) -> None:
    chained(store, 2)
    assert Integrator(store, KEY, NEXT).turn(introduce=True).introduced
    root = trusted(db_target, KEY)
    bucket = Bucket()
    archive = _archive(bucket, root)
    archive.bootstrap()
    bucket.cut = len(bucket.writes) + 1
    with pytest.raises(Cut):
        archive.publish(store)
    assert "log-keys.json" not in bucket.objects
    floor = _archive(bucket, root).floor()
    assert floor and floor.trusted.introductions
    with store._db.session(exclusive=False) as db:
        db.all("DELETE FROM log_heads")
    with pytest.raises(hosted.ArchiveRefused):
        _archive(bucket, root).publish(store)
    assert "checkpoint" not in bucket.objects


@pytest.mark.parametrize(
    "corrupt",
    [
        "missing-root",
        "wrong-root",
        "wrong-binding-key",
        "missing-binding",
        "missing-reverse",
        "stale-checkpoint",
        "hidden-checkpoint",
        "changed-keys",
        "changed-head",
        "bad-receipt",
        "unexpected-head",
        "missing-preparation",
        "wrong-tenant",
        "lost-tile",
        "missing-head",
    ],
)
def test_an_incomplete_archive_never_passes_as_a_whole_copy(
    store: AuditStore, db_target: str, corrupt: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    archive = _archive(bucket, root)
    archive.bootstrap()
    archive.publish(store)
    a, b = archive.binding("private-a"), archive.binding("private-b")
    assert a and b
    paths = bucket.objects
    if corrupt == "missing-root":
        del paths["root.json"]
    elif corrupt == "wrong-root":
        paths["root.json"] = paths["checkpoint"]
    elif corrupt == "wrong-binding-key":
        archive = hosted.Archive(bucket, root, mapping_key=os.urandom(32))
    elif corrupt == "missing-binding":
        del paths[next(path for path in paths if path.startswith("private/bind/"))]
    elif corrupt == "missing-reverse":
        del paths["private/id/" + a.bundle]
    elif corrupt == "stale-checkpoint":
        paths["checkpoint"] = paths["checkpoint"][:1]
    elif corrupt == "hidden-checkpoint":
        del paths["checkpoint"]
    elif corrupt == "changed-keys":
        paths["log-keys.json"] = paths["log-keys.json"][:1]
    elif corrupt == "changed-head":
        paths[bucket.list_heads()[-1]] = paths[bucket.list_heads()[0]]
    elif corrupt == "bad-receipt":
        done = "private/complete/" + hashlib.sha256(bucket.read("checkpoint")).hexdigest()
        paths[done] = [replace(paths[done][0], data=bytes(42))]
    elif corrupt == "unexpected-head":
        paths["heads/" + "9" * 20 + "-" + "9" * 20] = paths["checkpoint"]
    elif corrupt == "missing-preparation":
        del paths["private/next/start"]
    elif corrupt == "wrong-tenant":
        paths[fmt.org_path(a.bundle, 0, 256)] = paths[fmt.org_path(b.bundle, 0, b.count)]
    elif corrupt == "lost-tile":
        del paths[fmt.tile_path(0, 0, 256)]
    else:
        del paths[bucket.list_heads()[1]]
    with pytest.raises(hosted.ArchiveRefused):
        archive.reconstruct()


def test_reservation_collision_never_shares_a_bundle(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    archive = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, workers=1)
    archive.bootstrap()
    choices = iter(["a" * 32, "a" * 32, "b" * 32])
    monkeypatch.setattr(ids, "token_hex", lambda n: next(choices))
    archive.publish(store)
    a, b = archive.binding("private-a"), archive.binding("private-b")
    assert a and b and {a.bundle, b.bundle} == {"a" * 32, "b" * 32}
    with pytest.raises(hosted.ArchiveRefused):
        archive.binding("")
    assert fmt.verify_log(archive.reconstruct(), root).streams == 2


def test_concurrent_exporters_finish_the_same_preparation(
    store: AuditStore, db_target: str
) -> None:
    ready = Barrier(2)

    class Race(Bucket):
        def create(self, path: str, data: bytes) -> Version:
            if path == "private/next/start":
                ready.wait(timeout=20)
            return super().create(path, data)

    chained(store, 250)
    assert Integrator(store, KEY).turn().signed
    root = trusted(db_target, KEY)
    bucket = Race()
    _archive(bucket, root).bootstrap()
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(_archive(bucket, root).publish, store) for _ in range(2)]
        assert all(not job.result().more for job in jobs)
    assert all(len(items) == 1 for items in bucket.objects.values())
    assert fmt.verify_log(_archive(bucket, root).reconstruct(), root).heads == 1


def test_deadline_prevents_all_new_operations(store: AuditStore, db_target: str) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    archive = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, until=clock.monotonic() - 1)
    result = archive.publish(store)
    assert result.more and result.heads == 0 and not bucket.checked


def test_a_deadline_in_the_predecessor_walk_reports_only_confirmed_progress(
    store: AuditStore, db_target: str
) -> None:
    now = [1.0]

    class Slow(Bucket):
        delaying = True

        def get(self, path: str, *, limit: int) -> Version | None:
            assert not self.delaying or now[0] < 2
            item = super().get(path, limit=limit)
            if path == fmt.tile_path(0, 0, 255) and "checkpoint" in self.objects:
                now[0] = 2.0
            return item

    root = _made(db_target, store)
    bucket = Slow()
    writer = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, until=2, workers=1)
    utc = clock.utc_now()
    with clock.override(utc=lambda: utc, monotonic=lambda: now[0]):
        writer.bootstrap()
        ran = writer.publish(store)
    first = fmt.verify_head(bucket.objects["checkpoint"][0].data.decode(), root)
    assert ran == hosted.Published(1, True, 255, first.time)
    assert writer.committed.through == 255 and len(bucket.list_heads()) == 1
    bucket.delaying = False
    assert _archive(bucket, root).publish(store).heads == 2


def test_the_last_database_read_cannot_report_success_after_timeout(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    done = writer.publish(store)
    writes = list(bucket.writes)
    now = [1.0]

    def slow(*args: Any) -> None:
        assert archive_stage.stage(*args) is None
        now[0] = 2.0

    monkeypatch.setattr(hosted, "stage", slow)
    utc = clock.utc_now()
    with clock.override(utc=lambda: utc, monotonic=lambda: now[0]):
        cold = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, until=2)
        assert cold.publish(store) == hosted.Published(0, True, done.size, done.time)
    assert cold.committed == writer.committed and bucket.writes == writes


@pytest.mark.parametrize("late", ["public-note", "checkpoint-ack"])
def test_a_late_commit_response_is_resolved_only_by_a_fresh_read(
    store: AuditStore, db_target: str, late: str
) -> None:
    now = [1.0]

    class Delayed(Bucket):
        def get(self, path: str, *, limit: int) -> Version | None:
            assert now[0] < 2
            item = super().get(path, limit=limit)
            if path.startswith("heads/") and late == "public-note":
                now[0] = 2.0
            return item

        def create(self, path: str, data: bytes) -> Version:
            assert now[0] < 2
            item = super().create(path, data)
            if path == "checkpoint" and late == "checkpoint-ack":
                now[0] = 2.0
            return item

    root = _made(db_target, store)
    bucket = Delayed()
    utc = clock.utc_now()
    with clock.override(utc=lambda: utc, monotonic=lambda: now[0]):
        writer = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, until=2)
        writer.bootstrap()
        assert writer.publish(store) == hosted.Published(0, True, 0, None)
        assert writer.committed.through == 0
    assert ("checkpoint" in bucket.objects) == (late == "checkpoint-ack")
    # A late response can hide a durable write. A cold resume must discover
    # it without publishing another version of the same checkpoint.
    resumed = Bucket()
    resumed.objects = bucket.objects
    assert _archive(resumed, root).publish(store).heads == (2 if late == "checkpoint-ack" else 3)
    assert len(resumed.objects["checkpoint"]) == 3


@pytest.mark.parametrize("directory", [False, True])
def test_the_offline_verification_must_finish_before_the_archive_deadline(
    store: AuditStore,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    directory: bool,
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    writer.publish(store)
    now = [1.0]
    verify = fmt.verify_log

    def late(*args: Any) -> fmt.LogReport:
        result = verify(*args)
        now[0] = 2.0
        return result

    monkeypatch.setattr(fmt, "verify_log", late)
    utc = clock.utc_now()
    reader = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, until=2)
    with (
        clock.override(utc=lambda: utc, monotonic=lambda: now[0]),
        pytest.raises(hosted.ArchiveError, match="archive_deadline"),
    ):
        if directory:
            reader.restore(tmp_path / "late")
        else:
            reader.reconstruct()


@pytest.mark.parametrize("workers", [1, 2])
def test_the_shared_deadline_stops_queued_work_and_drains_the_active_page(
    store: AuditStore, db_target: str, workers: int
) -> None:
    root = _made(db_target, store)
    archive = hosted.Archive(Bucket(), root, mapping_key=MAPPING_KEY, until=2, workers=workers)
    started: list[int] = []
    finished: list[int] = []
    together = Barrier(workers)
    now = [1.0]
    utc = clock.utc_now()

    def work(index: int) -> int:
        started.append(index)
        if index < workers:
            together.wait(timeout=10)
            now[0] = 2.0
        finished.append(index)
        return index

    with (
        clock.override(utc=lambda: utc, monotonic=lambda: now[0]),
        pytest.raises(hosted.ArchiveError, match="archive_deadline"),
    ):
        archive._map(work, list(range(8)))
    assert sorted(started) == sorted(finished) == list(range(workers))


def test_a_missing_mapping_is_not_reassigned_on_the_next_export(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    archive = _archive(bucket, root)
    archive.bootstrap()
    archive.publish(store)
    checkpoint = bucket.read("checkpoint")
    for path in list(bucket.objects):
        if path.startswith("private/bind/"):
            del bucket.objects[path]
    with pytest.raises(hosted.ArchiveRefused, match="missing_binding"):
        archive.binding("private-b")
    chained(store, 1, orgs=("private-b",))
    assert Integrator(store, NEXT).turn().signed
    with pytest.raises(hosted.ArchiveRefused, match="missing_binding"):
        archive.publish(store)
    assert bucket.read("checkpoint") == checkpoint


def test_a_signer_checks_the_outside_root_before_the_first_head(
    store: AuditStore, db_target: str
) -> None:
    root = trusted(db_target, KEY)
    bucket = Bucket()
    archive = _archive(bucket, root)
    archive.bootstrap()
    assert archive.floor() is None
    wrong = Integrator(store, NEXT, anchor=archive.anchor).turn()
    assert not wrong.signed and wrong.alert == "log.untrusted"
    right = Integrator(store, KEY, anchor=archive.anchor)
    assert right.turn().signed
    del bucket.objects["root.json"]
    with pytest.raises(hosted.ArchiveRefused, match="missing_identity"):
        right.turn(heartbeat=True)


@pytest.mark.parametrize("remove", ["prepared", "committed"])
def test_signing_and_rotation_refuse_a_lost_note_even_under_a_later_head(
    store: AuditStore, db_target: str, remove: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    archive = _archive(bucket, root)
    archive.bootstrap()
    if remove == "prepared":
        bucket.cut = len(bucket.writes) + 1
        with pytest.raises(Cut):
            archive.publish(store)
    else:
        archive.publish(store, max_pages=1)
    floor = archive.floor()
    assert floor is not None
    with store._db.session(exclusive=False) as db:
        db.all("DELETE FROM log_heads WHERE note = ?", (floor.note,))
    signer = Integrator(store, NEXT, os.urandom(32), anchor=archive.anchor)
    turn = signer.turn(introduce=True)
    assert turn.alert == "log.untrusted" and not turn.signed and not turn.introduced


@pytest.mark.parametrize(
    "fault", ["tile/", "org/", "private/bind/", "private/id/", "version", "data"]
)
def test_a_page_receipt_cannot_replace_the_objects_it_names(
    store: AuditStore, db_target: str, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a durable page acknowledgement, lose one item, then start a new worker."""

    class Crash(Bucket):
        def create(self, path: str, data: bytes) -> Version:
            value = super().create(path, data)
            if path.startswith("private/progress/") and path.endswith("02"):
                raise Cut
            return value

    monkeypatch.setattr(archive_stage, "PAGE", 256)
    chained(store, 511, orgs=("first", "second"))
    assert Integrator(store, KEY).turn().signed
    root = trusted(db_target, KEY)
    bucket = Crash()
    writer = _archive(bucket, root)
    writer.bootstrap()
    with pytest.raises(Cut):
        writer.publish(store)
    names = bucket.objects
    assert len([p for p in names if p.startswith("private/progress/")]) == 2
    # The damaged object belongs to the first page, not the last.
    if fault in ("version", "data"):
        key = fmt.tile_path(0, 0, 256)
        item = names[key][0]
        names[key][0] = (
            replace(item, version="another") if fault == "version" else replace(item, data=b"bad")
        )
    else:
        del names[next(p for p in names if p.startswith(fault))]
    with pytest.raises(hosted.ArchiveRefused):
        _archive(bucket, root).publish(store)
    assert not bucket.list_heads() and "checkpoint" not in names


@pytest.mark.parametrize("budget", [1, None])
@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "later-tile",
        "later-bundle",
        "later-version",
        "extra-version",
        "later-content",
        "later-receipt",
        "later-binding",
        "first-tile",
        "first-content",
        "first-binding",
    ],
)
def test_a_receipt_gap_never_allows_rewriting_a_later_page(
    store: AuditStore,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    budget: int | None,
    fault: str,
) -> None:
    class Interrupted(Bucket):
        def create(self, path: str, data: bytes) -> Version:
            item = super().create(path, data)
            if path.startswith("private/progress/") and path.endswith("02"):
                raise Cut
            return item

    monkeypatch.setattr(archive_stage, "PAGE", 256)
    chained(store, 255, orgs=("earlier",))
    chained(store, 256, orgs=("later",))
    assert Integrator(store, KEY).turn().signed
    root = trusted(db_target, KEY)
    bucket = Interrupted()
    writer = _archive(bucket, root)
    writer.bootstrap()
    with pytest.raises(Cut):
        writer.publish(store)
    paths = bucket.objects
    first, second = sorted(p for p in paths if p.startswith("private/progress/"))
    original = paths.pop(first)
    later = fmt.tile_path(0, 1, 256)
    earlier = fmt.tile_path(0, 0, 256)
    if fault == "later-tile":
        del paths[later]
    elif fault == "later-bundle":
        del paths[next(p for p in paths if p.startswith("org/") and p.endswith("/000"))]
    elif fault == "later-version":
        paths[later][0] = replace(paths[later][0], version="different")
    elif fault == "extra-version":
        item = paths[second][0]
        saved = writer._records.open(second, item.data)
        saved["objects"].append([earlier, hosted.digest(bucket.read(earlier)), "different"])
        paths[second][0] = replace(item, data=writer._records.seal(second, saved))
    elif fault in ("later-content", "first-content", "later-receipt"):
        key = {"later-content": later, "first-content": earlier, "later-receipt": second}[fault]
        paths[key][0] = replace(paths[key][0], data=b"bad")
    elif fault in ("first-binding", "later-binding"):
        org = "earlier" if fault == "first-binding" else "later"
        del paths["private/bind/" + writer._records.tag(org)]
    elif fault == "first-tile":
        del paths[earlier]

    cold = _archive(bucket, root)
    writes = len(bucket.writes)
    if fault != "none":
        with pytest.raises(hosted.ArchiveRefused):
            cold.publish(store, max_pages=budget)
        assert not bucket.list_heads() and "checkpoint" not in paths
        assert cold.committed == hosted.Cursor()
        assert set(bucket.writes[writes:]) <= {first}
        return

    result = cold.publish(store, max_pages=budget)
    assert result.heads == 1 and result.size == 512
    assert bucket.read(first) == original[0].data
    assert bucket.writes[writes:].count(first) == 1
    assert second not in bucket.writes[writes:]
    assert fmt.verify_log(cold.reconstruct(), root).leaves == 512


def test_a_rebuilt_page_stops_at_the_next_receipt_and_consumes_one_page(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    done = writer.publish(store)
    chained(store, 768, orgs=("private-a",))
    assert Integrator(store, NEXT).turn().signed
    start = len(bucket.writes)
    partial = hosted.Published(0, True, done.size, done.time)
    with monkeypatch.context() as smaller:
        smaller.setattr(archive_stage, "PAGE", 256)
        assert writer.publish(store, max_pages=2) == partial
    first, second = [p for p in bucket.writes[start:] if p.startswith("private/progress/")]
    original = bucket.objects.pop(first)
    writes = len(bucket.writes)
    cold = _archive(bucket, root)
    assert cold.publish(store, max_pages=1) == partial
    assert cold.committed == writer.committed
    assert bucket.writes[writes:] == [first]
    assert bucket.read(first) == original[0].data
    assert _archive(bucket, root).publish(store).heads == 1
    assert second not in bucket.writes[writes:]
    assert fmt.verify_log(cold.reconstruct(), root).leaves == done.size + 768


@pytest.mark.parametrize("lost_data", [False, True])
@pytest.mark.parametrize("pages", [1, 2])
def test_a_completion_proves_the_unpublished_last_page_already_existed(
    store: AuditStore,
    db_target: str,
    lost_data: bool,
    pages: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Completed(Bucket):
        def create(self, path: str, data: bytes) -> Version:
            item = super().create(path, data)
            if path.startswith("private/complete/"):
                raise Cut
            return item

    root = _made(db_target, store)
    bucket = Completed()
    if pages == 2:
        monkeypatch.setattr(archive_stage, "PAGE", 128)
    writer = _archive(bucket, root)
    writer.bootstrap()
    with pytest.raises(Cut):
        writer.publish(store)
    missing = [p for p in bucket.writes if p.startswith("private/progress/")]
    assert len(missing) == pages
    originals = {key: bucket.objects.pop(key)[0].data for key in missing}
    if lost_data:
        del bucket.objects[fmt.tile_path(0, 0, 255)]
        writes = len(bucket.writes)
        with pytest.raises(hosted.ArchiveRefused):
            _archive(bucket, root).publish(store, max_pages=pages)
        # With only a final completion, verify the whole missing suffix
        # before restoring its first immutable receipt.
        assert bucket.writes[writes:] == []
        assert all(key not in bucket.objects for key in missing)
    else:
        assert _archive(bucket, root).publish(store, max_pages=pages).heads == 1
        assert {key: bucket.read(key) for key in missing} == originals


def test_a_committed_receipt_alone_can_be_rebuilt_from_the_checked_page(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    done = writer.publish(store)
    first = next(p for p in bucket.writes if p.startswith("private/progress/"))
    original = bucket.objects.pop(first)
    writes = len(bucket.writes)
    assert writer.publish(store) == hosted.Published(0, False, done.size, done.time)
    assert bucket.read(first) == original[0].data
    assert bucket.writes[writes:] == [first]
    assert _archive(bucket, root).publish(store).heads == 0
    assert bucket.writes[writes:] == [first]


def test_a_one_page_budget_can_repair_history_before_a_heartbeat(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    before = writer.publish(store)
    assert Integrator(store, NEXT).turn(heartbeat=True).signed
    first = next(p for p in bucket.writes if p.startswith("private/progress/"))
    del bucket.objects[first]
    partial = _archive(bucket, root).publish(store, max_pages=1)
    assert partial == hosted.Published(0, True, before.size, before.time)
    assert len(bucket.list_heads()) == 3
    result = _archive(bucket, root).publish(store, max_pages=1)
    assert result.heads == 1 and result.size == before.size and result.time != before.time
    assert first in bucket.objects and fmt.verify_log(writer.reconstruct(), root).heads == 4


@pytest.mark.parametrize("budget", [1, None])
@pytest.mark.parametrize("missing", [2, 3])
def test_several_missing_receipts_cannot_hide_a_surviving_boundary(
    store: AuditStore,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    budget: int | None,
    missing: int,
) -> None:
    class CutBeforeFinishing(Bucket):
        def create(self, path: str, data: bytes) -> Version:
            item = super().create(path, data)
            if path.startswith("private/progress/") and path.endswith(f"{missing + 1:020d}"):
                raise Cut
            return item

    chained(store, 256 * (missing + 1) - 1, orgs=("only",))
    assert Integrator(store, KEY).turn().signed
    root = trusted(db_target, KEY)
    bucket = CutBeforeFinishing()
    writer = _archive(bucket, root)
    writer.bootstrap()
    monkeypatch.setattr(archive_stage, "PAGE", 256)
    with pytest.raises(Cut):
        writer.publish(store)
    paths = sorted(name for name in bucket.objects if name.startswith("private/progress/"))
    assert len(paths) == missing + 1
    for name in paths[:-1]:
        del bucket.objects[name]
    before = list(bucket.writes)
    monkeypatch.setattr(archive_stage, "PAGE", 4096)
    with pytest.raises(hosted.ArchiveRefused, match=fmt.FORK):
        _archive(bucket, root).publish(store, max_pages=budget)
    assert bucket.writes == before and "checkpoint" not in bucket.objects


@pytest.mark.parametrize("limit", ["leaves", "streams"])
def test_rebuilding_a_gap_never_raises_the_current_page_limits(
    store: AuditStore, db_target: str, limit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    with monkeypatch.context() as split:
        split.setattr(archive_stage, "PAGE", 100)
        assert writer.publish(store, max_pages=2).more
    first = next(p for p in bucket.writes if p.startswith("private/progress/"))
    del bucket.objects[first]
    if limit == "leaves":
        monkeypatch.setattr(archive_stage, "PAGE", 99)
    else:
        monkeypatch.setattr(archive_stage, "TOUCHED", 1)
    writes = len(bucket.writes)
    with pytest.raises(hosted.ArchiveRefused, match=fmt.FORK):
        _archive(bucket, root).publish(store)
    assert len(bucket.writes) == writes


@pytest.mark.parametrize(("old", "new"), [(4096, 257), (257, 4096)])
def test_a_repair_cannot_repartition_the_pages_of_a_completion(
    store: AuditStore, db_target: str, old: int, new: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both splits use only full tenant bundles that really exist. The
    # authenticated page count distinguishes them even with all receipts lost.
    chained(store, 512, orgs=("only",))
    assert Integrator(store, KEY).turn().signed
    root = trusted(db_target, KEY)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    monkeypatch.setattr(archive_stage, "PAGE", old)
    assert writer.publish(store).heads == 1
    for path in bucket.writes:
        if path.startswith("private/progress/"):
            del bucket.objects[path]
    writes = len(bucket.writes)
    monkeypatch.setattr(archive_stage, "PAGE", new)
    with pytest.raises(hosted.ArchiveRefused, match=fmt.FORK):
        _archive(bucket, root).publish(store)
    assert len(bucket.writes) == writes


@pytest.mark.parametrize("heartbeat", [False, True])
@pytest.mark.parametrize(
    "fault",
    [
        "full-tile",
        "partial-tile",
        "upper-tile",
        "version",
        "content",
        "other-bundle",
        "other-version",
        "operator",
        "deployment",
        "binding",
        "reverse",
        "earlier-head",
        "preparation",
    ],
)
def test_a_new_checkpoint_requires_the_whole_predecessor(
    store: AuditStore, db_target: str, heartbeat: bool, fault: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    before = writer.publish(store)
    checkpoint = bucket.read("checkpoint")
    heads = bucket.list_heads()
    other = writer.binding("private-b")
    assert other is not None
    if not heartbeat:
        chained(store, 1, orgs=("private-a",))
    assert Integrator(store, NEXT).turn(heartbeat=heartbeat).signed

    # Neither successor writes the other tenant's stream. Growth will use a
    # wider tile, but the exact old partial must still work until commit.
    full = fmt.tile_path(0, 0, 256)
    bundle = fmt.org_path(other.bundle, 0, other.count)
    key = {
        "full-tile": full,
        "partial-tile": fmt.tile_path(0, 2, 26),
        "upper-tile": fmt.tile_path(1, 0, 2),
        "version": full,
        "content": bundle,
        "other-bundle": bundle,
        "other-version": bundle,
        "operator": "private/internal/000.p/2",
        "deployment": "private/deployment/000.p/84",
        "binding": "private/bind/" + writer._records.tag("private-b"),
        "reverse": "private/id/" + other.bundle,
        "earlier-head": heads[0],
        "preparation": "private/next/start",
    }[fault]
    original = bucket.objects.pop(key)
    if fault in ("version", "other-version"):
        bucket.objects[key] = [replace(original[0], version="different")]
    elif fault == "content":
        data = original[0].data
        bucket.objects[key] = [replace(original[0], data=data[:-1] + bytes([data[-1] ^ 1]))]
    cold = _archive(bucket, root)
    with pytest.raises(hosted.ArchiveRefused):
        cold.publish(store)
    bucket.objects[key] = original
    assert bucket.read("checkpoint") == checkpoint and bucket.list_heads() == heads
    assert cold.committed == writer.committed

    resumed = _archive(bucket, root)
    result = resumed.publish(store)
    assert result.heads == 1 and not result.more and result.size == before.size + int(not heartbeat)
    assert fmt.verify_log(resumed.reconstruct(), root).heads == 4


def test_an_obsolete_partial_is_not_part_of_either_export(
    store: AuditStore, db_target: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    writer.publish(store)
    other = writer.binding("private-b")
    assert other is not None
    del bucket.objects[fmt.tile_path(0, 0, 255)]
    del bucket.objects[fmt.org_path(other.bundle, 0, other.count - 1)]
    chained(store, 1, orgs=("private-a",))
    assert Integrator(store, NEXT).turn().signed
    assert _archive(bucket, root).publish(store).heads == 1
    assert fmt.verify_log(writer.reconstruct(), root).heads == 4


@pytest.mark.parametrize(
    "fault", ["tile", "bundle", "version", "preparation", "binding", "receipt"]
)
def test_the_last_page_is_read_back_before_its_head_is_public(
    store: AuditStore, db_target: str, fault: str
) -> None:
    class LostAfterWrite(Bucket):
        def create(self, path: str, data: bytes) -> Version:
            item = super().create(path, data)
            if path.startswith("private/progress/"):
                if fault == "version":
                    key = fmt.tile_path(0, 0, 255)
                    self.objects[key][0] = replace(self.objects[key][0], version="different")
                else:
                    prefix = {
                        "tile": "tile/",
                        "bundle": "org/",
                        "preparation": "private/next/",
                        "binding": "private/bind/",
                        "receipt": "private/progress/",
                    }[fault]
                    del self.objects[next(k for k in self.objects if k.startswith(prefix))]
            return item

    root = _made(db_target, store)
    bucket = LostAfterWrite()
    writer = _archive(bucket, root)
    writer.bootstrap()
    with pytest.raises(hosted.ArchiveRefused):
        writer.publish(store, max_pages=1)
    assert not bucket.list_heads() and "checkpoint" not in bucket.objects
    assert writer.committed == hosted.Cursor()


@pytest.mark.parametrize(
    "fault", ["heads/", "log-keys.json", "private/complete/", "listing", "version"]
)
def test_checkpoint_waits_for_readable_publication_records(
    store: AuditStore, db_target: str, fault: str
) -> None:
    class Unavailable(Bucket):
        blocked = True

        def get(self, path: str, *, limit: int) -> Version | None:
            if self.blocked and path.startswith(fault) and path in self.objects:
                return None
            item = super().get(path, limit=limit)
            if self.blocked and fault == "version" and path.startswith("heads/") and item:
                return replace(item, version="unexpected")
            return item

        def list_heads(self, *, after: str | None = None, limit: int = 100) -> list[str]:
            if self.blocked and fault == "listing":
                return []
            return super().list_heads(after=after, limit=limit)

    root = _made(db_target, store)
    bucket = Unavailable()
    writer = _archive(bucket, root)
    writer.bootstrap()
    with pytest.raises(hosted.ArchiveRefused):
        writer.publish(store, max_pages=1)
    assert "checkpoint" not in bucket.objects and writer.committed.through == 0
    bucket.blocked = False
    assert _archive(bucket, root).publish(store).heads == 3
    assert fmt.verify_log(writer.reconstruct(), root).heads == 3


@pytest.mark.parametrize("change", ["empty-list", "duplicate", "bundle", "cursor", "from"])
def test_progress_must_cover_the_exact_objects_and_end_at_the_committed_cursor(
    store: AuditStore, db_target: str, change: str
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    writer.publish(store)
    path = next(p for p in reversed(bucket.writes) if p.startswith("private/progress/"))
    item = bucket.objects[path][0]
    # Simulate a writer sealing an internally inconsistent record. Merely
    # authenticating each object it happens to list cannot establish coverage.
    body = writer._records.open(path, item.data)
    if change == "empty-list":
        body["objects"] = []
    elif change == "duplicate":
        body["objects"].insert(0, [*body["objects"][0][:2], "different"])
    elif change == "bundle":
        body["cursor"]["streams"][writer._records.tag("private-a")]["bundle"] = "0" * 32
    elif change == "cursor":
        body["cursor"]["seq"] += 1
    else:
        body["from"] += 1
    bucket.objects[path][0] = replace(item, data=writer._records.seal(path, body))
    writes = len(bucket.writes)
    with pytest.raises(hosted.ArchiveRefused):
        _archive(bucket, root).publish(store)
    assert len(bucket.writes) == writes


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("origin", fmt.ORIGIN),
        ("root", fmt.KEYS),
        ("late", fmt.TIME),
        ("metadata", fmt.FORK),
        ("tiles", fmt.TILES),
        ("nonce", fmt.TILES),
        ("first", fmt.LEAF),
        ("last", fmt.LEAF),
        ("bridge-count", fmt.ORG_WALK),
        ("no-head", fmt.ROLLED_BACK),
        ("size", fmt.MALFORMED),
    ],
)
def test_no_archive_object_is_published_for_an_invalid_database(
    store: AuditStore,
    db_target: str,
    change: str,
    reason: str,
) -> None:
    chained(store, 3)
    assert Integrator(store, KEY).turn().signed
    root = trusted(db_target, KEY)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    before = list(bucket.writes)
    with store._db.session(exclusive=False) as db:
        if change in ("origin", "root"):
            db.all("UPDATE settings SET value = ? WHERE name = ?", ("another", "log." + change))
        elif change == "late":
            from mendari.core.log.heads import Trusted

            row = db.one("SELECT note FROM log_heads")
            assert row
            h = fmt.verify_head(row["note"], root)
            event = db.one("SELECT created_at FROM audit_events ORDER BY seq DESC LIMIT 1")
            assert event
            h = replace(h, time=fmt.ms(event["created_at"]) - 1)
            note = Trusted.first(root.keys[0]).signed(h, [KEY])
            db.all("UPDATE log_heads SET time = ?, note = ?", (h.time, note))
        elif change == "metadata":
            db.all("UPDATE log_heads SET time = time - 1")
        elif change == "tiles":
            db.all("UPDATE log_tiles SET hashes = ?", (bytes(128),))
        elif change == "nonce":
            db.all("UPDATE log_leaves SET nonce = ? WHERE leaf = 1", (bytes(fmt.NONCE_BYTES),))
        elif change == "first":
            db.all("DELETE FROM log_leaves WHERE leaf = 1")
        elif change == "last":
            db.all("DELETE FROM log_leaves WHERE leaf = 3")
        elif change == "bridge-count":
            db.all("UPDATE log_leaves SET org_n = 2 WHERE leaf = 0")
        elif change == "size":
            db.all("UPDATE log_heads SET size = 0")
        else:
            db.all("DELETE FROM log_heads")
    with pytest.raises(hosted.ArchiveRefused) as caught:
        writer.publish(store)
    assert caught.value.code == reason and bucket.writes == before


def test_an_empty_prefix_and_bootstrap_interruption_do_not_grant_an_identity(
    store: AuditStore, db_target: str
) -> None:
    root = trusted(db_target, KEY)
    bucket = Bucket(cut=1)
    with pytest.raises(Cut):
        _archive(bucket, root).bootstrap()
    with pytest.raises(hosted.ArchiveRefused, match=fmt.KEYS):
        hosted.Archive(bucket, root, mapping_key=os.urandom(32)).bootstrap()
    with pytest.raises(hosted.ArchiveRefused, match=fmt.KEYS):
        hosted.Archive(bucket, root, mapping_key=b"")
    with pytest.raises(hosted.ArchiveRefused, match=fmt.KEYS):
        _archive(bucket, replace(root, start=2))
    with pytest.raises(ValueError):
        hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, workers=0)
    archive = _archive(bucket, root)
    archive.bootstrap()
    assert archive.publish(store).heads == 0
    with pytest.raises(hosted.ArchiveRefused, match="no_checkpoint"):
        archive.reconstruct()


def test_only_an_identical_winner_counts_as_a_successful_conditional_write() -> None:
    from mendari.core.log import archive_store
    from mendari.core.log.s3 import ArchiveError

    bucket = Bucket()
    bucket.check()
    records = archive_store.Records(bucket, "local.example/test", MAPPING_KEY, lambda: None)
    first = records.advance("checkpoint", b"first", None)
    second = records.advance("checkpoint", b"second", first)
    assert records.advance("checkpoint", b"second", first) == second
    with pytest.raises(ArchiveError, match="archive_conflict"):
        records.advance("checkpoint", b"other", first)
    with pytest.raises(hosted.ArchiveRefused, match=fmt.FORK):
        records.keep("checkpoint", b"other")
    with pytest.raises(hosted.ArchiveRefused, match=fmt.ORG_WALK):
        archive_store.bundle_path("../public", 3, 3)
    with pytest.raises(hosted.ArchiveRefused, match=fmt.ORG_WALK):
        archive_store.stream_tag(MAPPING_KEY, "local.example/test", "")
    assert bucket.read("checkpoint") == b"second"


def test_a_lost_earlier_head_or_changed_pending_head_stops_a_resume(
    store: AuditStore,
    db_target: str,
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    assert writer.publish(store, max_pages=1).heads == 1
    bucket.cut = len(bucket.writes) + 1
    with pytest.raises(Cut):
        writer.publish(store)
    with store._db.session(exclusive=False) as db:
        db.all("DELETE FROM log_heads WHERE size = 258")
    with pytest.raises(hosted.ArchiveRefused, match=fmt.FORK):
        writer.publish(store)
    with store._db.session(exclusive=False) as db:
        db.all("DELETE FROM log_heads WHERE size > 255")
    with pytest.raises(hosted.ArchiveRefused, match=fmt.ROLLED_BACK):
        writer.publish(store)
    with store._db.session(exclusive=False) as db:
        db.all("DELETE FROM log_heads")
    with pytest.raises(hosted.ArchiveRefused, match=fmt.ROLLED_BACK):
        writer.publish(store)
    assert len(bucket.list_heads()) == 1


def test_a_bundle_identifier_never_reuses_a_foreign_reservation(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    archive = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, workers=1)
    archive.bootstrap()
    monkeypatch.setattr(ids, "token_hex", lambda n: "c" * 32)
    with pytest.raises(hosted.ArchiveRefused, match="binding_collision"):
        archive.publish(store)
    assert not bucket.list_heads()


def test_interleaved_organizations_get_one_tail_per_head_not_per_reader_page(
    store: AuditStore,
    db_target: str,
) -> None:
    parties = tuple(f"org-{n}" for n in range(64))
    chained(store, 1024, orgs=parties)
    assert Integrator(store, KEY).turn().signed
    root = trusted(db_target, KEY)
    bucket = Bucket()
    archive = _archive(bucket, root)
    archive.bootstrap()
    assert archive.publish(store).heads == 1
    paths = [path for path in bucket.objects if path.startswith("org/")]
    assert len(paths) == len(parties)
    assert all(path.endswith("/000.p/16") for path in paths)
    assert fmt.verify_log(archive.reconstruct(), root).streams == len(parties)


@pytest.mark.parametrize("limit", ["PAGE", "TOUCHED"])
@pytest.mark.parametrize("budget", [None, 1])
@pytest.mark.parametrize("published", [True, False])
def test_a_narrow_retry_never_strands_a_missing_receipt_suffix(
    store: AuditStore,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    budget: int | None,
    published: bool,
) -> None:
    class Interrupted(Bucket):
        def create(self, path: str, data: bytes) -> Version:
            item = super().create(path, data)
            if path.startswith("private/complete/") and not published:
                raise Cut
            return item

    # The internal leaf and three organizations fill two original pages.
    # The first, internal bundle alone still exists. A narrower retry can
    # reconstruct that much but cannot finish in the one remaining page.
    chained(store, 3, orgs=("a", "b", "c"))
    assert Integrator(store, KEY).turn().signed
    root = trusted(db_target, KEY)
    bucket = Interrupted()
    writer = _archive(bucket, root)
    writer.bootstrap()
    monkeypatch.setattr(archive_stage, limit, 2)
    if published:
        assert writer.publish(store).heads == 1
    else:
        with pytest.raises(Cut):
            writer.publish(store)
    receipts = {
        name: bucket.read(name) for name in bucket.objects if name.startswith("private/progress/")
    }
    assert len(receipts) == 2
    for name in receipts:
        del bucket.objects[name]
    before = list(bucket.writes)
    with monkeypatch.context() as narrow:
        narrow.setattr(archive_stage, limit, 1)
        with pytest.raises(hosted.ArchiveRefused, match=fmt.FORK):
            _archive(bucket, root).publish(store, max_pages=budget)
        assert bucket.writes == before
    for _ in range(4):
        complete = _archive(bucket, root).publish(store, max_pages=budget)
        if not complete.more:
            break
    assert not complete.more and complete.size == 4
    assert {name: bucket.read(name) for name in receipts} == receipts
    assert fmt.verify_log(writer.reconstruct(), root).heads == 1


@pytest.mark.parametrize("outstanding", [False, True])
def test_early_expiry_keeps_the_time_confirmed_by_the_scheduler_probe(
    store: AuditStore,
    db_target: str,
    outstanding: bool,
) -> None:
    chained(store, 7)
    signer = Integrator(store, KEY)
    assert signer.turn().signed
    root = trusted(db_target, KEY)
    bucket = Bucket()
    writer = _archive(bucket, root)
    writer.bootstrap()
    original = writer.publish(store)
    assert original.time is not None
    if outstanding:
        chained(store, 2)
        assert signer.turn().signed
    now = [1.0]
    utc = clock.utc_now()
    with clock.override(utc=lambda: utc, monotonic=lambda: now[0]):
        overdue = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, until=2)
        overdue.bootstrap()
        assert overdue.awaiting_publication(store) is outstanding
        now[0] = 2.0
        assert overdue.publish(store) == hosted.Published(0, True, 8, original.time)


@pytest.mark.parametrize("late", [1, 2])
def test_trial_accounts_for_a_committed_head_after_a_late_reply(
    store: AuditStore,
    db_target: str,
    late: int,
) -> None:
    from tests.support.archive_trial import Metered, catch_up

    class Delayed(Metered):
        def _put(self, path: str, data: bytes, etag: str | None) -> Version:
            item = super()._put(path, data, etag)
            if path == "checkpoint" and len(self.objects[path]) == late:
                raise hosted.ArchiveError("archive_deadline")
            return item

    signer = Integrator(store, KEY)
    for _ in range(2):
        chained(store, 2)
        assert signer.turn().signed
    root = trusted(db_target, KEY)
    bucket = Delayed()
    result, turns = catch_up(store, bucket, root, 30)
    assert len(turns) == 2 and sum(t["heads"] for t in turns) == 1
    assert result.heads == len(bucket.list_heads()) == 2
    assert fmt.verify_log(_archive(bucket, root).reconstruct(), root).heads == result.heads
