# SPDX-License-Identifier: Apache-2.0
"""A run of the hosted archive that reads what is new, and the full check behind it.

Nothing is published after a head this deployment has not verified, and every object is read again
within the stated interval. Synthetic data, a bucket in memory, no network."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mendari import log_format as fmt
from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.log import archive_checks as checking
from mendari.core.log import hosted
from mendari.core.log.archive_checks import Checks, Mark, Memory
from mendari.core.log.integrator import Integrator
from mendari.core.log.s3 import ArchiveError
from mendari.core.log.s3 import Object as Version
from tests.support.archive_growth import BOX, ROW, grown, memory
from tests.support.archive_trial import Metered
from tests.test_hosted_archive import MAPPING_KEY, Bucket, _made
from tests.test_log_integrator import NEXT, chained


class Watched(Metered):
    """The paths asked for, and a run whose time is up after a number of them."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []
        self.left: int | None = None

    def get(self, path: str, *, limit: int) -> Version | None:
        with self.lock:
            self.asked.append(path)
            if self.left is not None:
                self.left -= 1
                if self.left < 0:
                    raise ArchiveError("archive_deadline")
        return super().get(path, limit=limit)


def _cold(bucket: Bucket, root: fmt.TrustEntry, store: AuditStore) -> hosted.Archive:
    """A run on a process that holds nothing, with what the store remembers."""
    return hosted.Archive(bucket, root, mapping_key=MAPPING_KEY, memory=memory(store))


def _exported(
    store: AuditStore, db_target: str, bucket: Bucket, *, check: bool = True
) -> fmt.TrustEntry:
    root = _made(db_target, store)
    writer = _cold(bucket, root, store)
    writer.bootstrap()
    assert writer.publish(store).heads == 3
    if check:
        assert writer.check(store).full is not None
    return root


def _signed(store: AuditStore, *, orgs: tuple[str, ...] = ("private-a",)) -> None:
    chained(store, 1, orgs=orgs)
    assert Integrator(store, NEXT).turn().signed


def _later(days: float) -> Any:
    now = clock.utc_now() + timedelta(days=days)
    return clock.override(utc=lambda: now, monotonic=time.monotonic)


def _heads(store: AuditStore, bucket: Bucket) -> tuple[int, str]:
    return len(bucket.list_heads()), bucket.read("checkpoint").decode()


# -- the work of a run -----------------------------------------------------------------------------


def test_without_a_memory_the_requests_of_a_run_grow_with_the_history(
    store: AuditStore, db_target: str
) -> None:
    """The defect (2026-12-19): each run read the whole archive again. It is still what a run does
    where nothing is remembered."""
    runs = dict(grown(store, db_target, [40, 80, 160], 2, kept=False))
    asked = [runs[past]["gets"] for past in (40, 80, 160)]
    assert asked[1] - asked[0] >= 3 * 40 and asked[2] - asked[1] >= 3 * 80


def test_a_run_asks_for_no_more_after_two_thousand_heads(store: AuditStore, db_target: str) -> None:
    runs = dict(grown(store, db_target, [50, 200, 800, 2000], 2))
    asked = [run["gets"] + run["lists"] for run in runs.values()]
    # One level of the tree more is at most one partial tile more to read, and to write and read
    # back. Everything else is the same at every size.
    assert max(asked) <= min(asked) + 8 and max(asked) < 100
    assert max(run["puts"] for run in runs.values()) < 20
    assert runs[2000]["read_bytes"] < 1_000_000


def test_the_full_check_is_bounded_a_run_and_reads_every_object_in_the_end(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    bucket = Watched()
    root = _exported(store, db_target, bucket)
    for _ in range(40):
        _signed(store)
    assert _cold(bucket, root, store).publish(store).heads == 40
    first = memory(store).load().full
    assert first is not None and first.size == 538
    # Not due yet: only the position is read.
    before = bucket.counts()
    assert _cold(bucket, root, store).check(store).full == first
    assert bucket.since(before)["gets"] < 10

    bucket.asked.clear()
    with _later(7):
        began = checking.now_ms()
        slices = 0
        while True:
            before = bucket.counts()
            checks = _cold(bucket, root, store).check(store, reads=30)
            slices += 1
            spent = bucket.since(before)
            # The position, where the last slice stopped, and at most one page past the limit.
            assert spent["gets"] + spent["lists"] < 30 + 45 and not spent["puts"]
            if checks.sweep is None:
                break
            assert checks.full == first
            # Heads published meanwhile are the next check's, and do not move this one's end.
            if slices == 2:
                _signed(store)
                assert _cold(bucket, root, store).publish(store).heads == 1
    assert slices > 4 and checks.full is not None
    assert checks.full.size == 578 and checks.full.began == began
    needed = {
        name for name in bucket.objects if name.startswith(("heads/", "private/next/"))
    } - set(bucket.list_heads()[-1:])
    live = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY)
    live.bootstrap()
    upto = fmt.tile_spans(578)
    needed |= {fmt.tile_path(0, number, width) for number, width in upto}
    needed |= {name for name in bucket.objects if name.startswith(("private/bind", "private/id"))}
    assert needed - set(bucket.asked) == set()


# -- what each finds -------------------------------------------------------------------------------

Fault = Callable[[Bucket, hosted.Archive], None]


def _without(path: str) -> Fault:
    def fault(bucket: Bucket, archive: hosted.Archive) -> None:
        del bucket.objects[path]

    return fault


def _version(path: str) -> Fault:
    def fault(bucket: Bucket, archive: hosted.Archive) -> None:
        bucket.objects[path] = [replace(bucket.objects[path][-1], version="another")]

    return fault


def _content(path: str) -> Fault:
    def fault(bucket: Bucket, archive: hosted.Archive) -> None:
        item = bucket.objects[path][-1]
        bucket.objects[path] = [*bucket.objects[path], replace(item, data=b"\1" * len(item.data))]

    return fault


def _of_the_other(kind: str) -> Fault:
    def fault(bucket: Bucket, archive: hosted.Archive) -> None:
        other = archive.binding("private-b")
        assert other is not None
        del bucket.objects[
            {
                "bundle": fmt.org_path(other.bundle, 0, other.count),
                "binding": "private/bind/" + archive._records.tag("private-b"),
                "reverse": "private/id/" + other.bundle,
            }[kind]
        ]

    return fault


def _head(at: int, change: str) -> Fault:
    def fault(bucket: Bucket, archive: hosted.Archive) -> None:
        path = bucket.list_heads()[at]
        if change == "lost":
            del bucket.objects[path]
        elif change == "forked":
            bucket.objects[path] = bucket.objects[bucket.list_heads()[at - 1]]
        else:
            size, when = path.removeprefix("heads/").split("-")
            extra = f"heads/{size}-{int(when) + 1:020d}"
            bucket.objects[extra] = bucket.objects[path]

    return fault


def _older(path: str) -> Fault:
    def fault(bucket: Bucket, archive: hosted.Archive) -> None:
        bucket.objects[path] = bucket.objects[path][:1]

    return fault


AT_ONCE: dict[str, Fault] = {
    "edge tile lost": _without(fmt.tile_path(0, 2, 26)),
    "edge tile replaced": _content(fmt.tile_path(0, 2, 26)),
    "upper edge tile replaced": _content(fmt.tile_path(1, 0, 2)),
    "newest head lost": _head(-1, "lost"),
    "newest head forked": _head(-1, "forked"),
    "unknown later head": _head(-1, "extra"),
    "identity lost": _without("private/identity"),
    "root replaced": _content("root.json"),
    "older checkpoint": _older("checkpoint"),
    "older keys": _older("log-keys.json"),
    "keys lost": _without("log-keys.json"),
}
BY_THE_CHECK: dict[str, Fault] = {
    "full tile lost": _without(fmt.tile_path(0, 0, 256)),
    "full tile replaced": _content(fmt.tile_path(0, 0, 256)),
    "same bytes, another version": _version(fmt.tile_path(0, 1, 256)),
    "operator's bundle lost": _without("private/internal/000.p/2"),
    "another organization's bundle lost": _of_the_other("bundle"),
    "another organization's binding lost": _of_the_other("binding"),
    "another organization's reservation lost": _of_the_other("reverse"),
    "earlier head lost": _head(0, "lost"),
    "earlier head forked": _head(1, "forked"),
    "unknown earlier head": _head(0, "extra"),
    "earlier preparation lost": _without("private/next/start"),
}


@pytest.mark.parametrize("fault", AT_ONCE.values(), ids=AT_ONCE.keys())
def test_a_fault_at_the_checkpoint_stops_the_next_publication(
    store: AuditStore, db_target: str, fault: Fault
) -> None:
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    _signed(store)
    good = {name: list(held) for name, held in bucket.objects.items()}
    fault(bucket, _cold(bucket, root, store))
    heads = bucket.list_heads()
    with pytest.raises(hosted.ArchiveRefused):
        _cold(bucket, root, store).publish(store)
    assert bucket.list_heads() == heads
    assert len(bucket.objects["checkpoint"]) <= 3
    # It is read again by every run, so once it is right again nothing else has to be.
    written = {k: v for k, v in bucket.objects.items() if k not in good and "heads/" not in k}
    bucket.objects = good | written
    assert _cold(bucket, root, store).publish(store).heads == 1


@pytest.mark.parametrize("fault", BY_THE_CHECK.values(), ids=BY_THE_CHECK.keys())
def test_a_fault_below_the_checkpoint_is_found_by_the_full_check_and_stops_publication(
    store: AuditStore, db_target: str, fault: Fault
) -> None:
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    good = {name: list(held) for name, held in bucket.objects.items()}
    fault(bucket, _cold(bucket, root, store))
    added = set(bucket.objects) - set(good)
    # What the shorter run gives up: it publishes over a fault it does not read.
    _signed(store)
    assert _cold(bucket, root, store).publish(store).heads == 1
    checked = memory(store).load().full
    with _later(8):
        with pytest.raises(hosted.ArchiveRefused):
            _cold(bucket, root, store).check(store)
        # Nothing is verified any more. The last complete check keeps its date.
        assert memory(store).load() == Checks(full=checked)
        _signed(store)
        before = _heads(store, bucket)
        again = _cold(bucket, root, store)
        assert again.awaiting_publication(store)  # so nothing is signed either
        for _ in range(2):
            with pytest.raises(hosted.ArchiveRefused):
                _cold(bucket, root, store).publish(store)
        assert _heads(store, bucket) == before
        for name in added:
            del bucket.objects[name]
        moved = ("checkpoint", "log-keys.json")
        bucket.objects |= {name: held for name, held in good.items() if name not in moved}
        assert _cold(bucket, root, store).publish(store).heads == 1
        full = memory(store).load().full
        assert full is not None and checked is not None and full.began > checked.began


def test_a_torn_page_is_read_back_before_its_head_is_public(
    store: AuditStore, db_target: str
) -> None:
    class Torn(Bucket):
        torn = False

        def create(self, path: str, data: bytes) -> Version:
            item = super().create(path, data)
            if self.torn and path.startswith("tile/0/"):
                self.objects[path] = [replace(item, data=data[:-1])]
            return item

    bucket = Torn()
    root = _exported(store, db_target, bucket)
    before = _heads(store, bucket)
    _signed(store)
    bucket.torn = True
    with pytest.raises(hosted.ArchiveRefused, match="changed_object"):
        _cold(bucket, root, store).publish(store)
    assert _heads(store, bucket) == before


def test_an_archive_older_than_what_was_verified_is_refused(
    store: AuditStore, db_target: str
) -> None:
    """The whole archive put back to an earlier, consistent state. Only what is kept outside it
    can tell: without a memory the run republishes over it."""
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    earlier = {name: list(held) for name, held in bucket.objects.items()}
    _signed(store)
    assert _cold(bucket, root, store).publish(store).heads == 1
    bucket.objects = {name: list(held) for name, held in earlier.items()}
    for ask in ("publish", "awaiting_publication"):
        archive = _cold(bucket, root, store)
        if ask == "awaiting_publication":
            assert archive.awaiting_publication(store)
        else:
            with pytest.raises(hosted.ArchiveRefused, match=fmt.ROLLED_BACK):
                archive.publish(store)
    bucket.objects = {}
    fresh = _cold(bucket, root, store)
    fresh.bootstrap()
    with pytest.raises(hosted.ArchiveRefused, match=fmt.ROLLED_BACK):
        fresh.publish(store)
    assert not bucket.list_heads()


# -- what is remembered ----------------------------------------------------------------------------


def _row(store: AuditStore) -> str:
    with store._db.snapshot() as db:
        row = db.one("SELECT value FROM settings WHERE name = ?", (ROW,))
    assert row is not None
    return str(row["value"])


def _write(store: AuditStore, value: str) -> None:
    with store._db.session(exclusive=False) as db:
        db.all("UPDATE settings SET value = ? WHERE name = ?", (value, ROW))


@pytest.mark.parametrize(
    "lost", ["deleted", "altered", "another key", "another name", "not ours", "no flag"]
)
def test_without_a_row_of_its_own_a_run_checks_everything_before_it_publishes(
    store: AuditStore, db_target: str, lost: str
) -> None:
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    kept = memory(store).load()
    _signed(store)
    if lost == "deleted":
        with store._db.session(exclusive=False) as db:
            db.all("DELETE FROM settings WHERE name = ?", (ROW,))
    elif lost == "altered":
        raw = bytearray(base64.b64decode(_row(store)))
        raw[-1] ^= 1
        _write(store, base64.b64encode(raw).decode())
    elif lost == "another key":
        _write(store, Memory(store, ROW, AESGCM(bytes([1] * 32)))._sealed(kept))
    elif lost == "another name":
        _write(store, Memory(store, ROW + "x", BOX)._sealed(kept))
    else:
        nonce = bytes(12)
        wrong = {"front": {"pages": -1}} if lost == "not ours" else {"front": {}, "stopped": 1}
        body = json.dumps({"format": checking.FORMAT, **wrong}).encode()
        _write(store, base64.b64encode(nonce + BOX.encrypt(nonce, body, ROW.encode())).decode())
    assert memory(store).load() == Checks()
    tile = bucket.objects.pop(fmt.tile_path(0, 0, 256))
    before = _heads(store, bucket)
    with pytest.raises(hosted.ArchiveRefused):
        _cold(bucket, root, store).publish(store)
    assert _heads(store, bucket) == before
    bucket.objects[fmt.tile_path(0, 0, 256)] = tile
    assert _cold(bucket, root, store).publish(store).heads == 1
    again = memory(store).load()
    assert again.full is not None and again.full.size == 538 and again.since is None


def test_an_older_row_put_back_only_checks_more(store: AuditStore, db_target: str) -> None:
    bucket = Watched()
    root = _exported(store, db_target, bucket)
    old = _row(store)
    for _ in range(3):
        _signed(store)
        assert _cold(bucket, root, store).publish(store).heads == 1
    newest = memory(store).load()
    _write(store, old)
    bucket.asked.clear()
    _signed(store)
    assert _cold(bucket, root, store).publish(store).heads == 1
    walked = [path for path in bucket.list_heads() if path in bucket.asked]
    assert len(walked) == 4  # the three after the one it had verified, and the new one
    assert memory(store).load().full == newest.full


def test_a_mark_the_archive_does_not_bear_out_is_no_place_to_start_from(
    store: AuditStore, db_target: str
) -> None:
    bucket = Watched()
    root = _exported(store, db_target, bucket)
    kept = memory(store).load()
    _signed(store)
    early = bucket.list_heads()[0]
    for front in (
        replace(kept.front, cursor="0" * 64),
        replace(kept.front, head="0" * 64, path=early),
        Mark(follows="0" * 64, head="1" * 64, path=early),
    ):
        _write(store, Memory(store, ROW, BOX)._sealed(replace(kept, front=front)))
        bucket.asked.clear()
        bucket.left = None
        archive = _cold(bucket, root, store)
        assert archive.publish(store, max_pages=0).more
        assert bucket.list_heads()[0] in bucket.asked  # from the first head


def test_a_first_run_on_an_old_archive_checks_it_in_slices_and_publishes_after(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upgrade, or a lost row: a run cut short resumes, and nothing is prepared before the
    walk has reached the checkpoint."""
    monkeypatch.setattr(hosted, "_KEEP_EVERY", 5)
    bucket = Watched()
    root = _made(db_target, store)
    old = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY)
    old.bootstrap()
    assert old.publish(store).heads == 3
    for _ in range(20):
        _signed(store)
    assert old.publish(store).heads == 20
    _signed(store)
    writes = len(bucket.writes)
    marks: list[Mark] = []
    newest = hosted.digest(bucket.read("checkpoint"))
    while not marks or marks[-1].head != newest:
        bucket.left = 35
        ran = _cold(bucket, root, store).publish(store)
        bucket.left = None
        checks = memory(store).load()
        marks.append(checks.front)
        if checks.front.head == newest:
            break
        assert ran.more and not ran.heads and len(bucket.writes) == writes
        assert checks.since is not None and checks.full is None
        # A check of the whole has no meaning while the front itself is on its way.
        assert _cold(bucket, root, store).check(store).sweep is None
        assert _cold(bucket, root, store).awaiting_publication(store)
        with pytest.raises(hosted.Unchecked):
            _cold(bucket, root, store).anchor()
    assert _cold(bucket, root, store).anchor().note is not None
    assert len(marks) > 3 and len(set(marks)) == len(marks)
    ran = _cold(bucket, root, store).publish(store)
    assert ran.heads == 1 and not ran.more
    full = memory(store).load().full
    assert full is not None and full.size == 558


@pytest.mark.parametrize("path", ["", "heads/x"])
def test_a_row_naming_another_head_at_the_checkpoint_is_a_fork(
    store: AuditStore, db_target: str, path: str
) -> None:
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    kept = memory(store).load()
    front = replace(kept.front, head="0" * 64, path=path or kept.front.path)
    _write(store, memory(store)._sealed(replace(kept, front=front)))
    _signed(store)
    with pytest.raises(hosted.ArchiveRefused, match=fmt.ROLLED_BACK if path else fmt.FORK):
        _cold(bucket, root, store).publish(store)


def test_a_run_that_lost_its_last_write_checks_one_head_more(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    bucket = Watched()
    root = _exported(store, db_target, bucket)
    _signed(store)
    with monkeypatch.context() as cut:
        cut.setattr(Memory, "remember", lambda self, checks: None)
        assert _cold(bucket, root, store).publish(store).heads == 1
    _signed(store)
    bucket.asked.clear()
    assert _cold(bucket, root, store).publish(store).heads == 1
    assert bucket.list_heads()[0] not in bucket.asked
    assert memory(store).load().front.head == hosted.digest(bucket.read("checkpoint"))


def test_two_runs_never_merge_their_rows_and_a_fault_is_written_over_either(
    store: AuditStore, db_target: str
) -> None:
    one, two = memory(store), memory(store)
    assert one.load() == two.load() == Checks()
    first = Checks(began=1)
    one.remember(first)
    two.remember(Checks(began=2))
    assert memory(store).load() == first
    two.remember(Checks(began=3))
    assert memory(store).load() == first
    one.remember(Checks(began=4))
    assert memory(store).load().began == 4
    two.doubt(Checks())
    one.remember(Checks(began=5))
    assert memory(store).load() == Checks()


def test_a_check_is_due_after_its_interval_and_never_believes_a_later_clock() -> None:
    full = checking.Full(1_000_000, 2_000_000, 5)
    week = checking.EVERY_S * 1000
    assert Checks().due(1)
    assert not Checks(full=full).due(1_000_000)
    assert not Checks(full=full).due(1_000_000 + week - 1)
    assert Checks(full=full).due(1_000_000 + week)
    assert Checks(full=full).due(999_000)


def test_the_row_names_no_organization_and_stays_small(store: AuditStore, db_target: str) -> None:
    root = _made(db_target, store)
    bucket = Bucket()
    writer = _cold(bucket, root, store)
    writer.bootstrap()
    writer.publish(store)
    with_one = writer.check(store, reads=1)
    assert with_one.sweep is not None
    raw = base64.b64decode(_row(store))
    said = BOX.decrypt(raw[:12], raw[12:], ROW.encode()).decode()
    assert "private-a" not in said and len(raw) < 2_000
    binding = writer.binding("private-a")
    assert binding is not None and binding.bundle not in said


def test_the_copy_a_custodian_restores_is_whole_after_incremental_runs(
    store: AuditStore, db_target: str, tmp_path: Path
) -> None:
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    for n in range(12):
        _signed(store, orgs=("private-b",) if n % 3 else ("new-tenant",))
        assert _cold(bucket, root, store).publish(store).heads == 1
    report = hosted.Archive(bucket, root, mapping_key=MAPPING_KEY).restore(tmp_path / "copy")
    assert (report.leaves, report.heads, report.streams) == (550, 15, 3)


# -- storage that does not answer, and runs that overlap -------------------------------------------


class Silent(Watched):
    """Storage that gives no answer for some names, whatever the reason."""

    def __init__(self) -> None:
        super().__init__()
        self.silent: set[str] = set()

    def get(self, path: str, *, limit: int) -> Version | None:
        if path in self.silent:
            raise ArchiveError("archive_unavailable")
        return super().get(path, limit=limit)

    def list_heads(self, *, after: str | None = None, limit: int = 100) -> list[str]:
        if (after or "") in self.silent:
            raise ArchiveError("archive_invalid")
        return super().list_heads(after=after, limit=limit)


UNANSWERED: dict[str, Callable[[Bucket], str]] = {
    "head": lambda bucket: bucket.list_heads()[0],
    "full tile": lambda bucket: fmt.tile_path(0, 0, 256),
    "preparation": lambda bucket: "private/next/start",
    "page receipt": lambda bucket: min(p for p in bucket.objects if "/progress/" in p),
    "listing": lambda bucket: "",
}


@pytest.mark.parametrize("what", UNANSWERED.values(), ids=UNANSWERED.keys())
def test_a_check_storage_does_not_answer_stops_publication_until_it_does(
    store: AuditStore, db_target: str, what: Callable[[Bucket], str]
) -> None:
    """Nobody can say whether the object is there. So no head is published above it but the ones of
    the run that met it, however often the next runs try."""
    bucket = Silent()
    root = _exported(store, db_target, bucket)
    checked = memory(store).load().full
    with _later(8):
        bucket.silent = {what(bucket)}
        _signed(store)
        assert _cold(bucket, root, store).publish(store).heads == 1
        with pytest.raises(ArchiveError):
            _cold(bucket, root, store).check(store)
        kept = memory(store).load()
        assert kept.stopped and kept.sweep is not None and kept.full == checked
        _signed(store)
        writes = len(bucket.writes)
        for _ in range(4):
            run = _cold(bucket, root, store)
            assert run.awaiting_publication(store)
            with pytest.raises(hosted.Unchecked):
                run.anchor()
            with pytest.raises(ArchiveError):
                run.publish(store)
        assert len(bucket.writes) == writes
        assert memory(store).load() == kept
        bucket.silent = set()
        # What it got no answer for is read first, and then the run goes on as any other.
        run = _cold(bucket, root, store)
        assert run.publish(store).heads == 1
        assert not memory(store).load().stopped and run.anchor().note is not None
        full = run.check(store).full
        assert full is not None and checked is not None and full.began > checked.began


def test_a_fault_where_storage_gave_no_answer_is_a_fault(store: AuditStore, db_target: str) -> None:
    bucket = Silent()
    root = _exported(store, db_target, bucket)
    checked = memory(store).load().full
    with _later(8):
        bucket.silent = {first := bucket.list_heads()[0]}
        with pytest.raises(ArchiveError):
            _cold(bucket, root, store).check(store)
        bucket.silent = set()
        del bucket.objects[first]
        _signed(store)
        with pytest.raises(hosted.ArchiveRefused):
            _cold(bucket, root, store).publish(store)
    assert memory(store).load() == Checks(full=checked)
    assert len(bucket.list_heads()) == 2


def test_after_an_outage_a_check_goes_on_from_where_it_was(
    store: AuditStore, db_target: str
) -> None:
    """One page or head is read before the next publication, not the slice or the whole again."""
    bucket = Silent()
    root = _exported(store, db_target, bucket)
    for _ in range(12):
        _signed(store)
    assert _cold(bucket, root, store).publish(store).heads == 12
    with _later(8):
        heads = bucket.list_heads()
        bucket.silent = {heads[8]}
        with pytest.raises(ArchiveError):
            _cold(bucket, root, store).check(store)
        kept = memory(store).load()
        assert kept.sweep is not None and kept.sweep.path == heads[7]
        bucket.silent = set()
        _signed(store)
        bucket.asked.clear()
        assert _cold(bucket, root, store).publish(store).heads == 1
        assert heads[8] in bucket.asked and not {*heads[:7], *heads[9:-1]} & set(bucket.asked)
        # A run whose time is up has met nothing: the next one publishes first.
        bucket.left = 20
        cut = _cold(bucket, root, store).check(store)
        assert bucket.left < 0 and cut.sweep is not None
        assert not cut.stopped and not memory(store).load().stopped


def test_the_age_of_a_check_counts_from_before_its_first_read(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of the check in slices and of the one that brings a run up to the checkpoint."""
    bucket = Bucket()
    root = _exported(store, db_target, bucket, check=False)
    ticks = [1_900_000_000_000]

    def now() -> int:
        ticks.append(ticks[-1] + 60_000)
        return ticks[-1]

    monkeypatch.setattr(hosted, "now_ms", now)
    with store._db.session(exclusive=False) as db:
        db.all("DELETE FROM settings WHERE name = ?", (ROW,))
    front, first = _cold(bucket, root, store), len(ticks)
    front.publish(store)
    full = memory(store).load().full
    assert full is not None and full.began == ticks[first]
    assert full.ended == ticks[-1] > full.began

    monkeypatch.setattr(checking, "EVERY_S", 0)
    ticks.append(ticks[-1] + 86_400_000)
    checks = _cold(bucket, root, store).check(store, reads=1)
    began, slices = checks.began, 1
    while checks.sweep is not None:
        checks = _cold(bucket, root, store).check(store, reads=1)
        slices += 1
    assert 2 < slices < 50 and checks.full is not None and began
    assert checks.full.began == began and checks.full.ended == ticks[-1] > began


def test_a_fault_is_written_over_what_another_run_wrote_meanwhile(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    checked = memory(store).load().full
    del bucket.objects[bucket.list_heads()[0]]
    swept = hosted.Archive._swept

    def overtaken(self: hosted.Archive, *args: Any) -> None:
        other = memory(store)
        other.remember(replace(other.load(), began=7))
        swept(self, *args)

    monkeypatch.setattr(hosted.Archive, "_swept", overtaken)
    with _later(8), pytest.raises(hosted.ArchiveRefused):
        _cold(bucket, root, store).check(store)
    assert memory(store).load() == Checks(full=checked)


@pytest.mark.parametrize("fault", ["edge tile lost", "upper edge tile replaced"])
def test_a_run_with_nothing_to_publish_reads_the_right_edge_too(
    store: AuditStore, db_target: str, fault: str
) -> None:
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    idle = _cold(bucket, root, store).publish(store)
    assert (idle.heads, idle.more, idle.size) == (0, False, 538)
    AT_ONCE[fault](bucket, _cold(bucket, root, store))
    with pytest.raises(hosted.ArchiveRefused):
        _cold(bucket, root, store).publish(store)


@pytest.mark.parametrize("where", ["_recall", "_position"])
@pytest.mark.parametrize("ask", ["publish", "check", "anchor", "awaiting_publication"])
def test_a_run_another_publishes_under_never_calls_it_a_fault(
    store: AuditStore, db_target: str, monkeypatch: pytest.MonkeyPatch, ask: str, where: str
) -> None:
    """The other run publishes after this one read the row, or the archive's position."""
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    _signed(store)
    run, other = _cold(bucket, root, store), _cold(bucket, root, store)
    read = getattr(run, where)

    def overtaken() -> Any:
        said = read()
        monkeypatch.setattr(run, where, read)
        assert other.publish(store).heads == 1
        return said

    monkeypatch.setattr(run, where, overtaken)
    if ask == "anchor" and where == "_recall":
        with pytest.raises(hosted.Unchecked):
            run.anchor()
    elif ask == "anchor":
        run.anchor()  # read whole before the other published
    else:
        getattr(run, ask)(store)
    assert _cold(bucket, root, store).anchor().note is not None
    assert memory(store).load().full is not None


def test_an_older_row_put_back_undoes_a_fault_until_the_check_comes_to_it_again(
    store: AuditStore, db_target: str
) -> None:
    """The limit of a row in the database, as the module says it."""
    bucket = Bucket()
    root = _exported(store, db_target, bucket)
    old = _row(store)
    del bucket.objects[fmt.tile_path(0, 0, 256)]
    _signed(store)
    with _later(8):
        with pytest.raises(hosted.ArchiveRefused):
            _cold(bucket, root, store).check(store)
        with pytest.raises(hosted.ArchiveRefused):
            _cold(bucket, root, store).publish(store)
        _write(store, old)
        assert _cold(bucket, root, store).publish(store).heads == 1
        with pytest.raises(hosted.ArchiveRefused):
            _cold(bucket, root, store).check(store)
        with pytest.raises(hosted.ArchiveRefused):
            _cold(bucket, root, store).publish(store)
