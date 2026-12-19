# SPDX-License-Identifier: Apache-2.0
"""Export committed engine log heads to independent versioned storage (ADR-0039 §6).

A conditional create at the previous note's digest elects one successor. Its
verified note is a signing floor even if publishing the first tile fails.
Immutable page receipts let a later worker resume. The public checkpoint moves
last, by comparison with the version the worker actually checked.

Nothing follows a head this deployment has not verified. With a memory
(`archive_checks.Memory`) a run starts from the newest one it verified, checks
what came after it, and proves from the stored right edge that the archive still
holds it. `check` reads the whole history again, a slice a run. Where storage
gives it no answer for an object, nothing more is published until that object is
read. Without a memory, or where it cannot be read, or after a fault, the run
walks from the first head, and publishes nothing until that walk is done.
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

from mendari import log_format as fmt
from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.canonical import canonical
from mendari.core.log.archive_checks import (
    READS,
    START,
    Checks,
    Full,
    Mark,
    Memory,
    cursor_digest,
    now_ms,
)
from mendari.core.log.archive_stage import (
    DEPLOYMENT,
    INTERNAL,
    Cursor,
    Page,
    Stream,
    Target,
    stage,
)
from mendari.core.log.archive_store import (
    MAX_BUNDLE,
    MAX_TILE,
    ArchiveRefused,
    Bucket,
    Records,
    bundle_path,
    digest,
)
from mendari.core.log.heads import Anchor, Trusted
from mendari.core.log.s3 import ArchiveError, Object
from mendari.core.log.tiles import edge_from
from mendari.errors import MendariError
from mendari.parallel import parallel_map

_ROOT = "root.json"
_IDENTITY = "private/identity"
_CHECKPOINT = "checkpoint"
_KEYS = "log-keys.json"
_WIDTH = fmt.TILE_WIDTH
_KEEP_EVERY = 256  # reads of a walk between two writes of how far it came
_T = TypeVar("_T")
_U = TypeVar("_U")


@dataclass(frozen=True)
class Binding:
    bundle: str
    count: int
    size: int


@dataclass(frozen=True)
class Published:
    heads: int
    more: bool
    size: int
    time: int | None


@dataclass(frozen=True)
class Position:
    checkpoint: Object | None
    keys: Object | None
    previous: Target | None
    pending: Target | None
    cursor: Cursor


@dataclass(frozen=True)
class _Place:
    """A `Mark` opened: the last whole head walked, and the cursor after the last page."""

    follows: str = START
    previous: Target | None = None
    pages: int = 0
    receipt: str = ""
    cursor: Cursor = field(default_factory=Cursor)

    def mark(self) -> Mark:
        return Mark(
            self.follows,
            _id(self.previous),
            "" if self.previous is None else self.previous.path,
            self.pages,
            self.receipt,
            cursor_digest(self.cursor),
        )


@dataclass
class _Run:
    store: AuditStore
    remaining: int | None
    executor: ThreadPoolExecutor
    checks: Checks
    checked_suffix: Target | None = None

    def check_budget(self) -> None:
        if self.remaining is not None and self.remaining <= 0:
            raise _PageLimit

    def use_page(self) -> None:
        self.check_budget()
        if self.remaining is not None:
            self.remaining -= 1


class Unchecked(MendariError):
    """The checkpoint is not what this deployment last verified, so nothing is signed after it
    yet. It is no fault: another run may have published a moment ago. The next publication checks
    what came since, and says if anything is wrong."""

    def __init__(self) -> None:
        super().__init__("the hosted log archive has a head this deployment has not checked yet")


class _PageLimit(Exception):
    """The next fresh or reconstructed page belongs to another invocation."""


def _id(target: Target | None) -> str:
    return START if target is None else digest(target.note.encode())


def _prepared(previous: Target | None) -> str:
    return f"private/next/{_id(previous)}"


def _progress(target: Target, page: int) -> str:
    return f"private/progress/{_id(target)}/{page:020d}"


def _complete(target: Target) -> str:
    return f"private/complete/{_id(target)}"


def _intent(target: Target) -> dict[str, Any]:
    return {
        "note": target.note,
        "keys": target.trusted.document().decode(),
        "proof": [item.hex() for item in target.proof],
    }


def _cursor(value: dict[str, Any]) -> Cursor:
    return Cursor(
        value["through"],
        value["seq"],
        value["chained"],
        value["time"],
        value["newest"],
        {tag: Stream(**stream) for tag, stream in value["streams"].items()},
    )


def _covered(start: int, end: int, total: int) -> Iterator[tuple[int, int]]:
    """Objects of the requested width whose last record fell on this page.

    A full tile is always needed. Only the page reaching the exact right edge
    of this level or stream supplies a partial (log specification §8.2).
    """
    number, width = divmod(end, _WIDTH)
    for index in range(start // _WIDTH, number):
        yield index, _WIDTH
    if width and start < end == total:
        yield number, width


def _needed(before: Cursor, after: Cursor, size: int, live: Cursor | None) -> Iterator[str]:
    """Derive coverage from the cursor interval, independently of the receipt's object list."""
    level = 0
    start, end = before.through, after.through
    while start < end:
        for number, width in _covered(start, end, size):
            yield fmt.tile_path(level, number, width)
        level += 1
        start, end, size = start // _WIDTH, end // _WIDTH, size // _WIDTH
    for tag, stream in after.streams.items():
        old = before.streams.get(tag, Stream())
        if old == stream:
            continue
        final = stream if live is None else live.streams[tag]
        if not old.count < stream.count <= final.count or stream.bundle != final.bundle:
            raise ArchiveRefused(fmt.ORG_WALK)
        for number, width in _covered(old.count, stream.count, final.count):
            yield bundle_path(stream.bundle, number, width)


@contextmanager
def _checked() -> Iterator[None]:
    try:
        yield
    except fmt.LogRefused as error:
        raise ArchiveRefused(error.code) from None
    except (KeyError, TypeError, ValueError, UnicodeError, OverflowError, RecursionError):
        raise ArchiveRefused(fmt.MALFORMED) from None


class Archive:
    """One trusted deployment, current storage session and monotonic deadline."""

    def __init__(
        self,
        bucket: Bucket,
        root: fmt.TrustEntry,
        *,
        mapping_key: bytes,
        until: float | None = None,
        workers: int = 4,
        memory: Memory | None = None,
    ):
        if root.start != 1 or root.kind != fmt.ENGINE_LOG or len(root.keys) != 1:
            raise ArchiveRefused(fmt.KEYS)
        if not 1 <= workers <= 8:
            raise ValueError("expected between one and eight workers")
        self._workers = workers
        self._until = until
        self._verified = False
        self._memory = memory
        self.checks = Checks()  # as of the last publication or slice of a full check
        self.committed = Cursor()
        self._committed_time: int | None = None
        self.root = root
        self._bucket = bucket
        self._records = Records(bucket, root.origin, mapping_key, self._time)
        self._entry = canonical(
            {
                "origin": root.origin,
                "kind": root.kind,
                "from": 1,
                "keys": [fmt.key_text(root.keys[0])],
            }
        ).encode()

    def _time(self) -> None:
        if self._until is not None and clock.monotonic() >= self._until:
            raise ArchiveError("archive_deadline")

    def _map(self, fn: Callable[[_T], _U], tasks: list[_T], run: _Run | None = None) -> list[_U]:
        def bounded(value: _T) -> _U:
            # Recheck on the worker, including work queued before the deadline.
            # The storage transport uses the same absolute cutoff on every exchange.
            self._time()
            result = fn(value)
            self._time()
            return result

        # Preserve the caller's clock, cancel queued work on the first failure,
        # and finish in-flight calls before their credential session closes.
        return parallel_map(bounded, tasks, self._workers, executor=run.executor if run else None)

    def _check(self) -> None:
        if not self._verified:
            self._time()
            self._bucket.check()
            self._time()
            self._verified = True

    def _list(self, after: str | None, limit: int = 100) -> list[str]:
        self._time()
        self._records.counted()
        paths = self._bucket.list_heads(after=after, limit=limit)
        self._time()
        return paths

    def _identity(self, *, bootstrap: bool = False) -> None:
        self._check()
        records = self._records
        mark = records.seal(_IDENTITY, {"root": digest(self._entry)})
        identity = records.get(_IDENTITY, 1024)
        root = records.get(_ROOT, fmt.MAX_KEYS_BYTES)
        if not identity or not root:
            if (
                not bootstrap
                or (root and not identity)
                or self._list(None, 1)
                or records.get(_CHECKPOINT, fmt.MAX_NOTE_BYTES)
                or records.get(_KEYS, fmt.MAX_KEYS_BYTES)
                or records.private(_prepared(None))
            ):
                raise ArchiveRefused("missing_identity")
            if not identity:
                identity = records.keep(_IDENTITY, mark)
            if identity.data != mark:
                raise ArchiveRefused(fmt.KEYS)
            root = records.keep(_ROOT, self._entry)
        if identity.data != mark or root.data != self._entry:
            raise ArchiveRefused(fmt.KEYS)

    def bootstrap(self) -> None:
        """Reserve an unused prefix under the external root and the durable mapping key."""
        with _checked():
            self._identity(bootstrap=True)

    def _target(self, value: dict[str, Any]) -> Target:
        note = value["note"]
        keys = fmt.checked_keys(value["keys"].encode(), self.root)
        trusted = Trusted.first(self.root.keys[0])
        for intro in keys.introductions:
            trusted = trusted.then(intro)
        target = Target(
            note, trusted.head(note), trusted, tuple(bytes.fromhex(h) for h in value["proof"])
        )
        if _intent(target) != value:
            raise ArchiveRefused(fmt.KEYS)
        return target

    def _committed(self, head: str) -> tuple[Target, Cursor]:
        """A completed head by its note's digest, with the cursor its export ends at."""
        done = self._records.private("private/complete/" + head)
        if not done:
            raise ArchiveRefused("missing_receipt")
        target, cursor = self._target(done["target"]), _cursor(done["cursor"])
        note = self._records.required(target.path, fmt.MAX_NOTE_BYTES).data
        if _id(target) != head or cursor.through != target.head.size or digest(note) != head:
            raise ArchiveRefused(fmt.FORK)
        return target, cursor

    def _position(self) -> Position:
        """Snapshot the outside history. A concurrent advance may require a fresh read."""
        self._identity()
        records = self._records
        check = records.get(_CHECKPOINT, fmt.MAX_NOTE_BYTES)
        keys = records.get(_KEYS, fmt.MAX_KEYS_BYTES)
        previous = None
        cursor = Cursor()
        if check is not None:
            if keys is None:
                raise ArchiveRefused("missing_receipt")
            previous, cursor = self._committed(digest(check.data))
        intent = records.private(_prepared(previous))
        pending = None if intent is None else self._target(intent)
        if pending is not None:
            pending.follows(previous)
            # A later preparation implies a newer committed checkpoint. Never sign
            # against that stale view, even when its public head is no longer visible.
            if records.private(_prepared(pending)) is not None:
                raise ArchiveRefused(fmt.ROLLED_BACK)
        if keys is not None:
            allowed = [item.trusted.document() for item in (previous, pending) if item is not None]
            if keys.data not in allowed:
                raise ArchiveRefused(fmt.KEYS)
        newer = self._list(None if previous is None else previous.path, 2)
        if newer and (
            pending is None
            or newer != [pending.path]
            or keys is None
            or keys.data != pending.trusted.document()
            or records.required(pending.path, fmt.MAX_NOTE_BYTES).data != pending.note.encode()
            or not records.private(_complete(pending))
        ):
            raise ArchiveRefused(fmt.FORK)
        return Position(check, keys, previous, pending, cursor)

    def floor(self) -> Target | None:
        """Include any immutable preparation, even before the first public checkpoint."""
        with _checked():
            held = self._position()
            return held.pending or held.previous

    def anchor(self) -> Anchor:
        """What the next signature extends. With a memory, never a head nobody verified
        (`Unchecked`)."""
        with _checked():
            checks = self._recall()
            held = self._position()
            if self._outstanding(checks, held):
                raise Unchecked
            floor = held.pending or held.previous
        if floor is None:
            return Anchor(self.root)
        return Anchor(self.root, floor.trusted.introductions, floor.note)

    def awaiting_publication(self, store: AuditStore) -> bool:
        """Prioritize a pending export, even a heartbeat at the same tree size, and a check that
        has not reached the checkpoint or that storage stopped: nothing is signed before it."""
        with _checked():
            checks = self._recall()
            held = self._position()
            self.committed = held.cursor
            self._committed_time = held.previous.head.time if held.previous is not None else None
            if held.pending is not None:
                return True
            self._time()
            with store._db.snapshot() as db:
                latest = db.one("SELECT note FROM log_heads ORDER BY size DESC, time DESC LIMIT 1")
            self._time()
            if latest is None:
                if held.previous is not None:
                    raise ArchiveRefused(fmt.ROLLED_BACK)
                return False
            return (
                held.previous is None
                or latest["note"] != held.previous.note
                or self._outstanding(checks, held)
            )

    def binding(self, org: str) -> Binding | None:
        """The caller supplies the administrator's organization from the verified session."""
        with _checked():
            held = self._position()
            tag = self._records.tag(org)
            stream = held.cursor.streams.get(tag)
            if stream is None:
                return None
            bundle = self._records.mapping(tag, stream.bundle)
            return Binding(bundle, stream.count, held.cursor.through)

    def _confirm(self, expected: tuple[str, str, str]) -> None:
        path, checksum, version = expected
        limit = MAX_TILE if path.startswith("tile/") else MAX_BUNDLE
        item = self._records.required(path, limit)
        if item.version != version or digest(item.data) != checksum:
            raise ArchiveRefused("changed_object")

    def _resume(
        self,
        run: _Run,
        target: Target | None,
        cursor: Cursor,
        number: int = 0,
        *,
        live: Cursor | None = None,
    ) -> tuple[int, Cursor]:
        """A receipt identifies what to check. It cannot stand in for the objects.

        Check every pending page in full. For committed history, read just the
        objects the live checkpoint requires, including streams that stopped
        growing many heads ago. Keep one receipt at a time.
        """
        if target is None:
            return number, cursor
        while cursor.through < target.head.size:
            after = self._acknowledged(run, target, cursor, number + 1, live)
            if after is None:
                break
            cursor = after
            number += 1
        return number, cursor

    def _acknowledged(
        self, run: _Run, target: Target, cursor: Cursor, number: int, live: Cursor | None
    ) -> Cursor | None:
        """One page by its receipt, or nothing where the receipt is missing."""
        saved = self._records.private(_progress(target, number))
        if saved is None:
            return None
        after = _cursor(saved["cursor"])
        if saved["from"] != cursor.through or not cursor.through < after.through <= (
            target.head.size
        ):
            raise ArchiveRefused(fmt.FORK)
        size = target.head.size if live is None else live.through
        named = {path: (path, checksum, version) for path, checksum, version in saved["objects"]}
        needed = [named[path] for path in _needed(cursor, after, size, live)]
        # Only historical receipts can include superseded partials. A
        # duplicate must never let one version claim hide another.
        if len(named) != len(saved["objects"]) or (live is None and len(named) != len(needed)):
            raise ArchiveRefused(fmt.FORK)
        self._map(self._confirm, needed, run)
        changed = [
            (code, stream.bundle)
            for code, stream in after.streams.items()
            if stream != cursor.streams.get(code) and (live is None or stream == live.streams[code])
        ]
        self._map(lambda item: self._records.mapping(*item), changed, run)
        return after

    def _stage(
        self,
        run: _Run,
        previous: Target | None,
        pending: Target | None,
        cursor: Cursor,
        number: int,
        *,
        live: Cursor | None = None,
    ) -> tuple[Page | None, Cursor | None]:
        """Distinguish fresh work from a hole before a later acknowledgement.

        A following receipt, completion or committed cursor proves the page
        already existed. Rebuild only the receipt, using the existing bindings
        and protected bytes. Never issue a create for one of those objects.
        """
        run.check_budget()
        known, through = live, None
        trailing = 0
        if pending is not None and cursor.through < pending.head.size:
            following = self._records.private(_progress(pending, number + 1))
            if following is not None:
                through = following["from"]
                known = _cursor(following["cursor"])
            else:
                # The next page is absent too. A surviving receipt anywhere
                # beyond it means the old split is ambiguous. Never allow
                # a wider retry page to absorb its acknowledged versions.
                self._time()
                if self._bucket.later_progress(_progress(pending, number + 1)):
                    raise ArchiveRefused(fmt.FORK)
                self._time()
                done = self._records.private(_complete(pending))
                if done is not None:
                    if done["target"] != _intent(pending) or type(done["pages"]) is not int:
                        raise ArchiveRefused(fmt.FORK)
                    known = _cursor(done["cursor"])
                    trailing = done["pages"] - number
                    if not trailing:
                        through = pending.head.size
        self._time()
        page = stage(run.store, self.root, previous, pending, cursor, self._records.tag, through)
        self._time()
        if page is not None and page.cursor.through > cursor.through:
            # A completion may be the only surviving receipt for this
            # suffix. Keep enough leaves to reconstruct its exact page count.
            if not 0 <= trailing <= page.target.head.size - page.cursor.through:
                raise ArchiveRefused(fmt.FORK)
            if trailing and run.checked_suffix != page.target:
                assert known is not None
                self._check_suffix(run, previous, page, cursor, known, trailing)
                run.checked_suffix = page.target
            run.use_page()
        return page, known

    def _check_suffix(
        self,
        run: _Run,
        previous: Target | None,
        page: Page,
        before: Cursor,
        expected: Cursor,
        trailing: int,
    ) -> None:
        """Prove the entire missing suffix fits before creating its first immutable receipt.

        A smaller page or stream limit may leave more work than the completion's
        remaining pages can cover. Rehearse with one snapshot at a time, without
        creating any object. The page budget charges only actual repairs.
        """
        target = page.target
        cursor, _ = self._objects(run, page, before, expected)
        for left in range(trailing, 0, -1):
            self._time()
            later = stage(
                run.store,
                self.root,
                previous,
                target,
                cursor,
                self._records.tag,
                target.head.size if left == 1 else None,
            )
            self._time()
            if (
                later is None
                or not cursor.through < later.cursor.through <= target.head.size - left + 1
            ):
                raise ArchiveRefused(fmt.FORK)
            cursor, _ = self._objects(run, later, cursor, expected)
        if cursor != expected:
            raise ArchiveRefused(fmt.FORK)

    # -- what is verified, and how far the full check came ------------------------------------

    def _recall(self) -> Checks:
        """Read before the archive's position: the checkpoint is then never behind it."""
        self.checks = Checks() if self._memory is None else self._memory.load()
        return self.checks

    def _outstanding(self, checks: Checks, held: Position) -> bool:
        """Whether something is to be read before anything is built on the checkpoint."""
        return self._memory is not None and (
            checks.stopped or checks.front.head != _id(held.previous)
        )

    def _keep(self, run: _Run) -> None:
        self.checks = run.checks
        if self._memory is not None:
            self._memory.remember(run.checks)

    def _open(self, mark: Mark, held: Position) -> _Place:
        """Where a walk stopped. The mark names what to read again and its digests hold it: one
        the archive does not bear out is no place to start from, and the walk begins anew."""
        if held.previous is not None and mark.head == _id(held.previous) and not mark.pages:
            place = _Place(mark.follows, held.previous, 0, mark.receipt, held.cursor)
            return place if place.mark() == mark else _Place()
        try:
            with _checked():
                previous = None
                if mark.head != START:
                    intent = self._records.private(f"private/next/{mark.follows}")
                    previous = self._target(intent or {})
                read = self._records.private(mark.receipt) if mark.receipt else None
                cursor = Cursor() if read is None else _cursor(read["cursor"])
                place = _Place(mark.follows, previous, mark.pages, mark.receipt, cursor)
        except ArchiveRefused:
            return _Place()
        return place if place.mark() == mark else _Place()

    def _walk(
        self,
        run: _Run,
        place: _Place,
        upto: Target,
        live: Cursor,
        keep: Callable[[_Place, bool], None],
        reads: int | None = None,
    ) -> _Place:
        """Check every head after `place`, each with its pages, until the export of `upto` is
        covered or about `reads` objects were read. At least one page or head is."""
        first = kept = self._records.reads

        def stepped(now: _Place) -> bool:
            nonlocal kept
            read = self._records.reads
            over = reads is not None and read - first >= reads
            due = over or now.previous == upto or read - kept >= _KEEP_EVERY
            keep(now, due)
            kept = read if due else kept
            return over

        for target in self._targets(upto, place.previous):
            while place.cursor.through < target.head.size:
                number = place.pages + 1
                after = self._acknowledged(run, target, place.cursor, number, live)
                if after is None:
                    page, known = self._stage(
                        run, place.previous, target, place.cursor, number, live=live
                    )
                    assert page is not None and known is not None
                    after = self._page(run, page, place.cursor, number, known)
                receipt = _progress(target, number)
                place = replace(place, pages=number, receipt=receipt, cursor=after)
                if stepped(place):
                    return place
            place = _Place(_id(place.previous), target, 0, place.receipt, place.cursor)
            if target == upto and place.cursor != live:
                raise ArchiveRefused(fmt.FORK)
            if stepped(place):
                return place
        return place

    def _front(self, run: _Run, held: Position, place: _Place | None) -> _Place:
        """Bring what is verified up to the checkpoint, before anything is built on it.

        A run that published left it there. One whose last write was lost checks one head more.
        With nothing remembered this is a full check, which takes as many runs as it needs.
        """
        front = run.checks.front
        newest = "" if held.previous is None else held.previous.path
        if front.path > newest:
            # A head verified once is there no more. Only a memory outside the archive can tell.
            raise ArchiveRefused(fmt.ROLLED_BACK)
        if front.path == newest and front.head != _id(held.previous):
            raise ArchiveRefused(fmt.FORK)
        if place is None:
            place = self._open(front, held)
        if held.previous is None or place.previous == held.previous:
            return place
        if place == _Place():
            run.checks = replace(run.checks, since=now_ms())

        def keep(now: _Place, due: bool) -> None:
            run.checks = replace(run.checks, front=now.mark())
            if now.previous == held.previous and run.checks.since is not None:
                full = Full(run.checks.since, now_ms(), now.cursor.through)
                run.checks = replace(run.checks, since=None, full=full)
            if due:
                self._keep(run)

        return self._walk(run, place, held.previous, held.cursor, keep)

    def _edge(self, run: _Run, held: Position) -> None:
        """The partial tiles at the checkpoint's right edge give its signed root.

        The next head's proof and its first new tile both rest on them, so a run reads these, at
        most one a level, and not the full tiles below them.
        """
        if held.previous is None:
            return
        head = held.previous.head
        paths: list[str] = []
        level, count = 0, head.size
        while count:
            number, width = divmod(count, _WIDTH)
            paths.append(fmt.tile_path(level, number, width) if width else "")
            level, count = level + 1, count // _WIDTH
        edge = self._map(
            lambda path: self._records.required(path, MAX_TILE).data if path else b"", paths, run
        )
        if edge_from(head.size, edge).root() != head.root:
            raise ArchiveRefused(fmt.TILES)

    def check(self, store: AuditStore, *, reads: int = READS) -> Checks:
        """The next slice of the full check, which reads every object of the committed export
        again. It begins when the last one is a week old, and resumes where a run stopped.

        It finds what publication no longer reads: a fault in the history below the checkpoint.
        Then nothing is verified any more. The next run starts over, and publishes nothing until
        a check from the first head has passed. Where storage gives no answer, nobody can say
        whether there is a fault: the next run asks again first (`publish`).
        """
        with _checked(), ThreadPoolExecutor(max_workers=self._workers) as executor:
            run = _Run(store, None, executor, self._recall())
            try:
                held = self._position()
                if held.previous is None or run.checks.front.head != _id(held.previous):
                    return self.checks
                if run.checks.sweep is None:
                    if not run.checks.due(now_ms()):
                        return self.checks
                    run.checks = replace(
                        run.checks, sweep=Mark(), upto=_id(held.previous), began=now_ms()
                    )
                self._slice(run, held, reads)
            except ArchiveError as error:
                if str(error) != "archive_deadline":
                    raise
            return self.checks

    def _slice(self, run: _Run, held: Position, reads: int) -> None:
        try:
            with _checked():
                self._swept(run, held, reads)
        except ArchiveRefused:
            run.checks = self.checks = run.checks.doubted()
            if self._memory is not None:
                self._memory.doubt(self.checks)
            raise
        except ArchiveError as error:
            if str(error) != "archive_deadline":
                # From the last page or head it read, which the walk has noted in `run`.
                run.checks = replace(run.checks, stopped=True)
                self._keep(run)
            raise

    def _swept(self, run: _Run, held: Position, reads: int) -> None:
        upto, live = self._committed(run.checks.upto)
        assert run.checks.sweep is not None

        def keep(now: _Place, due: bool) -> None:
            run.checks = replace(run.checks, sweep=now.mark(), stopped=False)
            if now.previous == upto:
                full = Full(run.checks.began, now_ms(), now.cursor.through)
                run.checks = replace(run.checks, sweep=None, upto="", began=0, full=full)
            if due:
                self._keep(run)

        self._walk(run, self._open(run.checks.sweep, held), upto, live, keep, reads)

    def _bundle(
        self, code: str, before: Cursor, page: Page, known: Cursor | None
    ) -> tuple[Stream, dict[str, bytes]]:
        old = before.streams.get(code, Stream())
        expected = old.bundle if known is None else known.streams[code].bundle
        if known is not None and not expected:
            raise ArchiveRefused("missing_binding")
        bundle = self._records.mapping(code, expected)
        number, width = divmod(old.count, _WIDTH)
        entries: list[tuple[int, bytes]] = []
        if width:
            path = bundle_path(bundle, number, width)
            last = self._records.required(path, MAX_BUNDLE).data
            if digest(last) != old.tail:
                raise ArchiveRefused(fmt.ORG_WALK)
            entries = fmt.read_org_bundle(last, width)
        entries.extend(page.records[code])
        parts: dict[str, bytes] = {}
        tail = ""
        for offset, count in fmt.tile_spans(len(entries)):
            part = fmt.org_bundle(entries[offset * _WIDTH : offset * _WIDTH + count])
            parts[bundle_path(bundle, number + offset, count)] = part
            if count < _WIDTH:
                tail = digest(part)
        return replace(page.cursor.streams[code], bundle=bundle, tail=tail), parts

    def _objects(
        self, run: _Run, page: Page, before: Cursor, known: Cursor | None
    ) -> tuple[Cursor, list[tuple[str, str, str]]]:
        def verified(pair: tuple[str, bytes]) -> tuple[str, str, str]:
            path, data = pair
            if known is None:
                item = self._records.keep(path, data)
            else:
                item = self._records.required(path, len(data))
                if item.data != data:
                    raise ArchiveRefused("changed_object")
            return path, digest(data), item.version

        streams = dict(page.cursor.streams)
        # Group the changes of a whole signing batch before writing. These smaller
        # windows limit the number of old tails held in memory, without producing
        # another retained partial bundle at every change of organization.
        versions = self._map(verified, sorted(page.tiles.items()), run)
        codes = list(page.records)
        for start in range(0, len(codes), 16):
            window = codes[start : start + 16]
            results = self._map(lambda code: self._bundle(code, before, page, known), window, run)
            objects: dict[str, bytes] = {}
            for code, (stream, parts) in zip(window, results, strict=True):
                streams[code] = stream
                objects.update(parts)
            versions.extend(self._map(verified, sorted(objects.items()), run))
        cursor = replace(page.cursor, streams=streams)
        versions.sort()
        return cursor, versions

    def _page(
        self, run: _Run, page: Page, before: Cursor, number: int, known: Cursor | None
    ) -> Cursor:
        cursor, versions = self._objects(run, page, before, known)
        path = _progress(page.target, number)
        receipt = {"from": before.through, "cursor": asdict(cursor), "objects": versions}
        self._records.keep(path, self._records.seal(path, receipt))
        return cursor

    def _finish(
        self, run: _Run, held: Position, target: Target, cursor: Cursor, pages: int
    ) -> None:
        records = self._records
        # Read back the predecessor's right edge and all newly staged evidence
        # before making the head public. The rest of the predecessor was checked
        # when it was published or by the walk before this one, and is again by
        # the full check.
        self._edge(run, held)
        if not pages:
            # A heartbeat has no durable page of its own. Charging it before
            # repairs would starve a one-page invocation on every retry.
            run.use_page()
        if records.private(_prepared(held.previous)) != _intent(target):
            raise ArchiveRefused("missing_preparation")
        if self._resume(run, target, held.cursor) != (pages, cursor):
            raise ArchiveRefused("missing_receipt")
        path = _complete(target)
        receipt = {"target": _intent(target), "cursor": asdict(cursor), "pages": pages}
        complete = records.keep(path, records.seal(path, receipt))
        keys = records.advance(_KEYS, target.trusted.document(), held.keys)
        note = records.keep(target.path, target.note.encode())
        # A successful conditional write alone does not show that recovery
        # can list the next note and read the exact versions it will need.
        self._identity()
        after = None if held.previous is None else held.previous.path
        if self._list(after, 1) != [target.path]:
            raise ArchiveRefused("missing_head")
        for name, item in ((path, complete), (_KEYS, keys), (target.path, note)):
            if records.required(name, len(item.data)) != item:
                raise ArchiveRefused("changed_object")
        records.advance(_CHECKPOINT, target.note.encode(), held.checkpoint)

    def publish(self, store: AuditStore, *, max_pages: int | None = None) -> Published:
        """Finish earlier work first. Release each database snapshot before sending its page."""
        heads = 0
        size, time = self.committed.through, self._committed_time
        with _checked(), ThreadPoolExecutor(max_workers=self._workers) as executor:
            run = _Run(store, max_pages, executor, self._recall())
            place: _Place | None = None
            try:
                while True:
                    held = self._position()
                    self.committed = held.cursor
                    size = held.cursor.through
                    time = held.previous.head.time if held.previous is not None else None
                    self._committed_time = time
                    place = self._front(run, held, place)
                    if run.checks.stopped:
                        # The page or head the full check got no answer for, and no more of it.
                        self._slice(run, held, 1)
                    number, cursor = self._resume(run, held.pending, held.cursor)
                    pending = held.pending
                    while True:
                        page, known = self._stage(run, held.previous, pending, cursor, number + 1)
                        if page is None:
                            if not heads:
                                self._edge(run, held)
                            self._time()
                            return Published(heads, False, size, time)
                        if pending is None:
                            pending = page.target
                            path = _prepared(held.previous)
                            self._records.keep(path, self._records.seal(path, _intent(pending)))
                        if page.cursor.through > cursor.through:
                            number += 1
                            cursor = self._page(run, page, cursor, number, known)
                            # Consume surviving receipts even if rebuilding the
                            # gap just spent the last page in this invocation.
                            number, cursor = self._resume(run, pending, cursor, number)
                        if cursor.through == pending.head.size:
                            self._finish(run, held, pending, cursor, number)
                            self.committed = cursor
                            size, time = pending.head.size, pending.head.time
                            self._committed_time = time
                            heads += 1
                            receipt = _progress(pending, number) if number else place.receipt
                            place = _Place(_id(held.previous), pending, 0, receipt, cursor)
                            run.checks = replace(run.checks, front=place.mark())
                            self._keep(run)
                            break
            except _PageLimit:
                return Published(heads, True, size, time)
            except ArchiveError as error:
                if str(error) != "archive_deadline":
                    raise
                return Published(heads, True, size, time)

    def _targets(self, latest: Target, previous: Target | None = None) -> Iterator[Target]:
        """Recover the immutable notes after `previous` in order. Detect missing intermediate
        heads."""
        after = None if previous is None else previous.path
        while True:
            paths = self._list(after)
            if not paths:
                raise ArchiveRefused("missing_head")
            for path in paths:
                intent = self._records.private(_prepared(previous))
                if intent is None:
                    raise ArchiveRefused("missing_preparation")
                target = self._target(intent)
                target.follows(previous)
                if (
                    path != target.path
                    or path > latest.path
                    or self._records.required(path, fmt.MAX_NOTE_BYTES).data != target.note.encode()
                ):
                    raise ArchiveRefused(fmt.FORK)
                yield target
                if path == latest.path:
                    if target != latest:
                        raise ArchiveRefused(fmt.FORK)
                    return
                previous, after = target, path

    def _history(self, latest: Target) -> Iterator[bytes]:
        for target in self._targets(latest):
            yield canonical({"note": target.note}).encode() + b"\n"

    def _stream(self, tag: str, stream: Stream) -> Iterator[tuple[int, bytes]]:
        bundle = self._records.mapping(tag, stream.bundle)
        last = -1
        for number, width in fmt.tile_spans(stream.count):
            path = bundle_path(bundle, number, width)
            data = self._records.required(path, MAX_BUNDLE).data
            for index, entry in fmt.read_org_bundle(data, width):
                leaf = fmt.decoded(entry, fmt.ENGINE_LOG)
                code = INTERNAL
                if isinstance(leaf, fmt.EventLeaf):
                    code = self._records.tag(leaf.org) if leaf.org else DEPLOYMENT
                if code != tag or index <= last:
                    raise ArchiveRefused(fmt.ORG_WALK)
                last = index
                yield index, entry
        if last != stream.last:
            raise ArchiveRefused(fmt.ORG_WALK)

    def _files(self, held: Position) -> Iterator[tuple[str, bytes]]:
        """Combine private streams only for a custodian who can read the entire archive."""
        latest = held.previous
        if latest is None:
            raise ArchiveRefused("no_checkpoint")
        yield _CHECKPOINT, latest.note.encode()
        yield _KEYS, latest.trusted.document()
        level, count = 0, latest.head.size
        while count:
            for number, width in fmt.tile_spans(count):
                path = fmt.tile_path(level, number, width)
                yield path, self._records.required(path, MAX_TILE).data
            level, count = level + 1, count >> fmt.TILE_HEIGHT
        streams = [self._stream(tag, stream) for tag, stream in held.cursor.streams.items()]
        entries: list[bytes] = []
        consumed = 0
        for index, entry in heapq.merge(*streams):
            if index != consumed or index >= latest.head.size:
                raise ArchiveRefused(fmt.ORG_WALK)
            entries.append(entry)
            consumed += 1
            if len(entries) == _WIDTH or consumed == latest.head.size:
                yield fmt.entries_path(index // _WIDTH, len(entries)), fmt.entries_bundle(entries)
                entries = []
        if consumed != latest.head.size:
            raise ArchiveRefused(fmt.ORG_WALK)

    def reconstruct(self) -> dict[str, bytes]:
        """Small in-memory recovery drills. Use restore for a large log."""
        with _checked():
            held = self._position()
            files = dict(self._files(held))
            assert held.previous is not None
            files["heads.jsonl"] = b"".join(self._history(held.previous))
            self._time()
            fmt.verify_log(files, self.root)
            self._time()
            return files

    def restore(self, directory: Path) -> fmt.LogReport:
        """Write a new, private operator directory and verify it without the application DB."""

        def read(name: str) -> BinaryIO:
            self._time()
            return (directory / name).open("rb")

        with _checked():
            held = self._position()
            self._time()
            directory.mkdir(mode=0o700)
            for name, data in self._files(held):
                self._time()
                path = directory / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as out:
                    out.write(data)
            assert held.previous is not None
            self._time()
            with (directory / "heads.jsonl").open("xb") as history:
                history.writelines(self._history(held.previous))
            report = fmt.verify_log(read, self.root)
            self._time()
            return report
