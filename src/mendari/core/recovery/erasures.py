# SPDX-License-Identifier: Apache-2.0
"""Which erasures a restored store lacks, read from the database a restore kept (ADR-0042, the
first of its three sources), and their re-application.

A backup made before an erasure brings the item back, and its chain verifies: it is a prefix of
the one it was taken from. The evidence is in the part the restore removed, so this reads it
where that part still is. What is erased again is what the two databases' **rows** say: an item
kept in the restored one and gone from the other. The kept chain's events, after the point both
share, say which of them were erased and how, whether their rows are still there or were lost
since, so that each is chained again with the same kind, reason and retention days. An item the
kept database lacks and no event there explains is never guessed at: it was erased by other means
than Mendari's, or it was lost there, which may be why somebody restored. It is kept, and listed
for a person to say which (`Comparison.unexplained`).

A damaged database is another reason to restore. Where its rows cannot be read, its events alone
say what was erased (`Comparison.damaged`). Where its chain cannot, it says nothing
(`KeptSaysNothing`), as a database of another store.

The kept database is only read. Nothing here logs or returns a text: ids, kinds and counts."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from mendari.core.clock import UncomparableTime, _instant
from mendari.core.recovery.records import (
    ENROLMENT,
    ERASURE_KINDS,
    INPUT_ERASED,
    INPUT_PURGED,
    NOTE_ERASED,
    RESTORE_ID,
    RESTORED,
    ROUND_CLOSED,
    WITHHELD,
    WRITTEN_ERASED,
    Erasure,
    What,
)
from mendari.errors import ErasuresUnproven

if TYPE_CHECKING:
    from mendari.core.audit import AuditStore
    from mendari.core.db import Session

PAGE = 500  # rows of either database read at a time, and erasures made again in one write
_ANCHOR = re.compile(r"0:-|[1-9][0-9]{0,18}:[0-9a-f]{64}")
_DAYS_MOST = 1 << 31

History = Literal["went_on", "ended", "put_back"]
_Event = tuple[int, str, dict[str, Any]]  # an erasure's place, kind and payload


class KeptSaysNothing(ErasuresUnproven):
    """The kept database is of another store, or its chain cannot be read."""


@dataclass(frozen=True)
class Comparison:
    """What a restored store lacks: the last event both chains hold (`SEQ:HASH`, `0:-` for an
    empty chain), the erasures to make again, and the items the kept database lacks for no reason
    an event there gives."""

    anchor: str
    lost: tuple[Erasure, ...]
    unexplained: tuple[tuple[What, str], ...]
    # The rounds whose close was tried again and refused (`WITHHELD`): their items stay in
    # `lost`, and no grader is shown one.
    withheld: frozenset[str] = frozenset()
    # Whether the kept database went on from there. One that ends there had nothing erased since, or
    # is a copy made of the same backup. One put back since lacks what its own restore removed: what
    # was erased after the backup can then be in neither.
    history: History = "went_on"
    # The rounds the kept chain says had texts erased since, and not which: their rows are gone.
    uncounted: tuple[str, ...] = ()
    # Whether rows of the kept database could not be read: what it lacks with no event is not known.
    damaged: bool = False

    @property
    def pending(self) -> tuple[Erasure, ...]:
        """What is still to erase again here."""
        return tuple(
            one
            for one in self.lost
            if not (one.kind == ROUND_CLOSED and one.round_id in self.withheld)
        )

    def counts(self) -> dict[str, int]:
        found = dict.fromkeys(("input", "note", "written_item"), 0)
        for one in self.pending:
            found[one.what] += 1
        return found


# -- a kept database that is damaged ------------------------------------------------------------


_PASSING = ("40", "53", "72")  # SQLSTATE's classes: rolled back, out of resources, snapshot too old


def _damage(error: Exception) -> str | None:
    """The database's own code where an error says that what was asked for cannot be read, now or
    later: a damaged page, a table that is gone. None for one that asking again can end."""
    import sqlite3

    from mendari.core.db import _busy, _unanswered

    local = isinstance(error, sqlite3.Error)
    if not local and not type(error).__module__.startswith("psycopg"):
        return None
    code = getattr(error, "sqlite_errorname" if local else "sqlstate", None)
    if _busy(error) is not None or (
        not local and (_unanswered(error) or str(code).startswith(_PASSING))
    ):
        return None
    return str(code or type(error).__name__)


class _Kept:
    """The kept database's session. What its chain's reads cannot be given is a `KeptSaysNothing`.
    A row that cannot be read ends its transaction, and no other is asked for (`damaged`)."""

    def __init__(self, db: Session):
        self._db, self.damaged = db, False

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        try:
            return self._db.all(sql, params)
        except Exception as error:
            code = _damage(error)
            if code is None:
                raise
            raise KeptSaysNothing(
                f"the database that was kept cannot be read ({code}): it does not say what was "
                "erased. With --anchor, the backup's last event, less of it has to be read"
            ) from None

    def one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        return next(iter(self.all(sql, params)), None)

    def rows(self, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        if self.damaged:
            return []
        try:
            return self.all(sql, params)
        except KeptSaysNothing:
            self.damaged = True
            return []

    def among(self, sql: str, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """`sql`'s rows of these ids: it ends at the column they are looked up by."""
        marks = ", ".join("?" for _ in ids)
        return {str(row["id"]): row for row in self.rows(f"{sql} IN ({marks})", tuple(ids))}


# -- the point both chains share --------------------------------------------------------------


def _hash_at(db: Session | _Kept, seq: int) -> str | None:
    row = db.one("SELECT hash FROM audit_events WHERE seq = ?", (seq,))
    return None if row is None else str(row["hash"])


def _head(db: Session | _Kept, until: int | None = None) -> tuple[int, str]:
    """The last event at or before `until` (the last of all, if None); `(0, "-")` for none."""
    bound, params = ("", ()) if until is None else ("WHERE seq <= ? ", (until,))
    row = db.one(f"SELECT seq, hash FROM audit_events {bound}ORDER BY seq DESC LIMIT 1", params)
    return (0, "-") if row is None else (int(row["seq"]), str(row["hash"]))


def placed(anchor: str) -> tuple[int, str]:
    """An event a person names, `SEQ:HASH`."""
    if not _ANCHOR.fullmatch(anchor):
        raise ErasuresUnproven("the anchor is an event's SEQ:HASH, as restore says")
    position, digest = anchor.split(":")
    return int(position), digest


def shared(kept: Session | _Kept, restored: Session, anchor: str | None = None) -> tuple[int, str]:
    """The last event both chains hold. Given (`anchor`, the backup's own last event), it is that
    one where the kept chain has it, and no other event of it is read: the page of any other can be
    damaged. Otherwise, and where that chain was put back to before it, it is searched for: an
    event's hash covers every one before it, so each probe says on which side the two part. An
    `ErasuresUnproven` where they share none (another store's database) or where the restored one
    lacks the anchor."""
    if anchor is not None:
        seq, digest = placed(anchor)
        if seq and _hash_at(restored, seq) != digest:
            raise ErasuresUnproven("the anchor is not an event of the restored database")
        if not seq or _hash_at(kept, seq) == digest:
            return seq, digest
    last, digest = _head(restored)
    if last == 0:
        return 0, "-"
    if _hash_at(kept, last) == digest:
        return last, digest
    low, high = 0, last  # the two agree up to `low`, and part by `high`
    found = (0, "-")
    while high - low > 1:
        middle = (low + high) // 2
        seq, digest = _head(restored, middle)
        if seq <= low:
            low = middle
        elif _hash_at(kept, seq) == digest:
            low, found = middle, (seq, digest)
        else:
            high = seq
    if found[0] == 0:
        raise KeptSaysNothing(
            "the two databases share no event: this is not the store that was restored"
        )
    return found


# -- the events that erased, after it ----------------------------------------------------------


def _payload(text: Any) -> dict[str, Any]:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        payload = None
    return payload if isinstance(payload, dict) else {}


def _erasing(db: Session | _Kept, after: int) -> Iterator[tuple[int, str, str, dict[str, Any]]]:
    """Each erasure's event after `after`: its place, kind, subject and payload, each kind in
    order."""
    for kind in ERASURE_KINDS:
        seq = after
        while True:
            rows = db.all(
                "SELECT seq, decision_id, payload FROM audit_events "
                "WHERE event = ? AND seq > ? ORDER BY seq LIMIT ?",
                (kind, seq, PAGE),
            )
            for row in rows:
                yield int(row["seq"]), kind, str(row["decision_id"]), _payload(row["payload"])
            if len(rows) < PAGE:
                break
            seq = int(rows[-1]["seq"])


def _facts(kind: str, payload: dict[str, Any]) -> tuple[str | None, int | None] | None:
    """An event's reason, or its retention days; None where it holds neither as this engine
    writes them. A round's close has neither."""
    if kind == ROUND_CLOSED:
        return None, None
    days, reason = payload.get("retention_days"), payload.get("reason")
    aged = kind in (INPUT_PURGED, WRITTEN_ERASED) or (kind == NOTE_ERASED and reason == "retention")
    if aged:
        return (None, days) if type(days) is int and 0 <= days < _DAYS_MOST else None
    return (reason, None) if reason in ("request", "error") else None


# -- what is kept here and erased there --------------------------------------------------------


def live_rows(db: Session, sql: str, key: str = "id") -> Iterator[list[dict[str, Any]]]:
    """Pages of `sql`'s rows, by `key` (read as `id`): it ends where the key's condition goes."""
    last = ""
    while True:
        rows = db.all(f"{sql} {key} > ? ORDER BY {key} LIMIT ?", (last, PAGE))
        if rows:
            yield rows
        if len(rows) < PAGE:
            return
        last = str(rows[-1]["id"])


def _since(db: Session, subject: str, after: int, holding: str = "") -> bool:
    """Whether the restored store made this after the point both share, so that the kept one
    never had it: every event on `subject` is after it, or (`holding`) one after it names it."""
    if holding:
        rows = db.all(
            "SELECT payload FROM audit_events WHERE decision_id = ? AND seq > ?", (subject, after)
        )
        return any(holding in str(row["payload"]) for row in rows)
    row = db.one("SELECT MIN(seq) AS first FROM audit_events WHERE decision_id = ?", (subject,))
    return row is not None and row["first"] is not None and int(row["first"]) > after


def _history(db: _Kept, after: int) -> History:
    """What became of a chain after this event: `ended` there, `put_back` where it has an event of
    a restore's (its hold, its sign-out, the log it begins anew, an erasure made again), or else
    it `went_on`."""
    if _head(db)[0] <= after:
        return "ended"
    rows = db.all(
        "SELECT event, payload FROM audit_events WHERE seq > ? "
        "AND event IN ('automation.held', 'sessions.ended', 'log.reopened')",
        (after,),
    )
    if any(
        row["event"] == "log.reopened" or _payload(row["payload"]).get("reason") == RESTORED
        for row in rows
    ):
        return "put_back"
    again = any(
        RESTORE_ID in (payload.get("erased_by"), payload.get("by"))
        for _, _, _, payload in _erasing(db, after)
    )
    return "put_back" if again else "went_on"


def compare(replaced: Session, restored: Session, anchor: str | None = None) -> Comparison:
    """Every item kept in `restored` and erased in `replaced`, the database that was kept, each
    with how that one says it was erased, read in one snapshot of each. `KeptSaysNothing` where
    its chain cannot be read."""
    kept = _Kept(replaced)
    lost: list[Erasure] = []
    unexplained: list[tuple[What, str]] = []
    inputs: dict[str, tuple[str, dict[str, Any]]] = {}
    notes: dict[str, dict[str, Any]] = {}
    rounds: dict[str, list[_Event]] = defaultdict(list)
    seq, digest = shared(kept, restored, anchor)
    for at, kind, subject, payload in _erasing(kept, seq):
        if kind in (INPUT_ERASED, INPUT_PURGED):
            inputs[subject] = kind, payload
        elif kind == NOTE_ERASED:
            notes[str(payload.get("note_id"))] = payload
        else:
            rounds[subject].append((at, kind, payload))
    history = _history(kept, seq)
    if anchor is not None and placed(anchor)[0] != seq:
        history = "put_back"  # it never had the backup's last event, or no longer

    def add(what: What, key: str, subject: str, kind: str, payload: dict[str, Any] | None) -> None:
        facts = None if payload is None else _facts(kind, payload)
        if facts is not None:
            lost.append(Erasure(what, key, subject, kind, *facts))
        elif payload is not None or not kept.damaged:
            unexplained.append((what, key))

    for page in live_rows(
        restored, "SELECT decision_id AS id FROM decision_inputs WHERE", "decision_id"
    ):
        ids = [str(row["id"]) for row in page]
        held = kept.among("SELECT decision_id AS id FROM decision_inputs WHERE decision_id", ids)
        made = kept.among("SELECT id FROM decisions WHERE id", ids)
        for key in ids:
            if key in held or (key not in made and _since(restored, key, seq)):
                continue
            add("input", key, key, *inputs.get(key, (INPUT_ERASED, None)))
    for page in live_rows(
        restored, "SELECT id, decision_id FROM notes WHERE sealed IS NOT NULL AND"
    ):
        found = kept.among(
            "SELECT id, sealed IS NOT NULL AS live FROM notes WHERE id",
            [str(row["id"]) for row in page],
        )
        for row in page:
            key, subject = str(row["id"]), str(row["decision_id"])
            if key in found and found[key]["live"]:
                continue
            if key not in found and _since(restored, subject, seq, holding=key):
                continue
            add("note", key, subject, NOTE_ERASED, notes.get(key))
    uncounted = _written(kept, restored, seq, rounds, add)
    closing = restored.all("SELECT id FROM written_rounds WHERE state = ?", ("closing",))
    marked = {str(row["id"]) for row in closing if _marked(restored, WITHHELD + str(row["id"]))}
    return Comparison(
        f"{seq}:{digest}",
        tuple(lost),
        tuple(unexplained),
        frozenset(marked),
        history,
        tuple(uncounted),
        kept.damaged,
    )


def _marked(db: Session, name: str) -> bool:
    return db.one("SELECT name FROM settings WHERE name = ?", (name,)) is not None


def _written(
    kept: _Kept,
    restored: Session,
    seq: int,
    since: dict[str, list[_Event]],
    add: Callable[[What, str, str, str, dict[str, Any] | None], None],
) -> list[str]:
    """The grading items, a round at a time. Their events name a round and a count, so a round's
    items, in the order they were erased, are shared out among its events in theirs. Where some of
    its rows are gone, one still there goes by when it was erased; one that is not, or that cannot
    be read, only by an event that took the whole round: its close, or the last of as many texts
    erased since as the round had then. The rounds of which the events say less than that are
    returned."""
    rounds: dict[str, list[str]] = defaultdict(list)
    for page in live_rows(
        restored, "SELECT id, round_id FROM written_items WHERE body IS NOT NULL AND"
    ):
        held = kept.among(
            "SELECT id, body IS NOT NULL AS live FROM written_items WHERE id",
            [str(row["id"]) for row in page],
        )
        for row in page:
            key, round_id = str(row["id"]), str(row["round_id"])
            if key in held and held[key]["live"]:
                continue
            if key not in held and _since(restored, f"written:{round_id}", seq):
                continue
            rounds[round_id].append(key)
    uncounted = []
    for round_id, keys in rounds.items():
        subject = f"written:{round_id}"
        here = [
            (int(row["seq"]), str(row["event"]), _payload(row["payload"]))
            for row in restored.all(
                "SELECT seq, event, payload FROM audit_events WHERE decision_id = ? "
                "AND event = ? ORDER BY seq",
                (subject, WRITTEN_ERASED),
            )
        ]
        later = sorted(since.get(subject, ()), key=lambda event: event[0])
        events = [event for event in here if event[0] <= seq] + later  # the kept chain's
        counts = [_count(payload) for _, _, payload in events]
        gone = kept.rows(
            "SELECT id, erased_at FROM written_items WHERE round_id = ? AND body IS NULL "
            "ORDER BY erased_at, id",
            (round_id,),
        )
        by_item: dict[str, _Event] = {}
        if sum(counts) == len(gone):
            told = [event for event, n in zip(events, counts, strict=True) for _ in range(n)]
            by_item = {str(row["id"]): event for row, event in zip(gone, told, strict=True)}
        live = restored.all(
            "SELECT id FROM written_items WHERE round_id = ? AND body IS NOT NULL", (round_id,)
        )
        held_then = len(live) + sum(_count(event[2]) for event in here if event[0] > seq)
        whole = next((event for event in later if event[1] == ROUND_CLOSED), None)
        if whole is None and later and sum(_count(event[2]) for event in later) >= held_then:
            whole = later[-1]
        there = {str(row["id"]): str(row["erased_at"]) for row in gone}
        if whole is None and later and sum(counts) != len(gone) and not there.keys() >= {*keys}:
            uncounted.append(round_id)
        for key in keys:
            event = by_item.get(key)
            if event is None or event[0] <= seq:
                event = whole
            if event is None and later and key in there:  # live here, so it was erased since
                event = _by_then(kept, later, there[key])
            add(
                "written_item",
                key,
                subject,
                *((WRITTEN_ERASED, None) if event is None else event[1:]),
            )
    return uncounted


def _by_then(kept: _Kept, later: Sequence[_Event], erased_at: str) -> _Event | None:
    """The event of a text erased at this time: the nearest, since the engine's clock and the
    chain's can be of two machines. None where a time cannot be read: a row that somebody emptied
    by hand can have none, or one with no offset, and no event is known to be its own."""
    if len(later) == 1:
        return later[0]
    marks = ", ".join("?" for _ in later)
    rows = kept.all(
        f"SELECT seq, created_at FROM audit_events WHERE seq IN ({marks})",
        tuple(event[0] for event in later),
    )
    try:
        then = _instant(erased_at)
        apart = {int(row["seq"]): abs(_instant(row["created_at"]) - then) for row in rows}
    except UncomparableTime:
        return None
    return min(later, key=lambda event: apart[event[0]])


def _count(payload: dict[str, Any]) -> int:
    """How many texts an event says it erased."""
    count = payload.get("erased")
    return count if type(count) is int and count > 0 else 0


# -- what a restore may add ---------------------------------------------------------------------


def only_these(
    replaced: Session | None, restored: Session, since: int, anchor: str | None = None
) -> tuple[int, str]:
    """That every event the restored chain holds after `since` is an erasure the kept one chained
    too, made again as `mendari:restore`. A store in a recovery journal also holds what the journal
    alone knew of, made again under that name, which no person can give: what a person erases by
    hand waits for the restore's end. `replaced`: None where no kept database is of this store's
    history; `anchor`: as `shared`'s. Returns the restored chain's last event. An
    `ErasuresUnproven` for anything else."""
    enrolled = restored.one("SELECT value FROM settings WHERE name = ?", (ENROLMENT,)) is not None

    def name(kind: str, subject: str, payload: dict[str, Any]) -> tuple[str, str, str]:
        return kind, subject, str(payload.get("note_id")) if kind == NOTE_ERASED else ""

    told = set()
    if replaced is not None:
        kept = _Kept(replaced)
        seq, _ = shared(kept, restored, anchor)
        told = {name(kind, subject, payload) for _, kind, subject, payload in _erasing(kept, seq)}
    while True:
        rows = restored.all(
            "SELECT seq, decision_id, event, payload FROM audit_events WHERE seq > ? "
            "ORDER BY seq LIMIT ?",
            (since, PAGE),
        )
        for row in rows:
            kind, subject = str(row["event"]), str(row["decision_id"])
            payload = _payload(row["payload"])
            one = name(kind, subject, payload)
            by = payload.get("erased_by", payload.get("by", RESTORE_ID))
            if by != RESTORE_ID or kind not in ERASURE_KINDS or not (one in told or enrolled):
                raise ErasuresUnproven("unexpected event after the restore point")
        if len(rows) < PAGE:
            break
        since = int(rows[-1]["seq"])
    return _head(restored)


# -- making them again -------------------------------------------------------------------------


@dataclass(frozen=True)
class Applied:
    erased: int
    closed: tuple[str, ...]  # rounds closed again
    withheld: tuple[str, ...]  # rounds whose close was refused: no grader is shown their texts


def _parts(items: Sequence[Erasure]) -> Iterable[Sequence[Erasure]]:
    """At most `PAGE` at a time, a decision's items kept together where they fit."""
    part: list[Erasure] = []
    group: list[Erasure] = []
    for one in [*items, None]:
        if group and (one is None or one.subject != group[0].subject):
            if len(part) + len(group) > PAGE:
                yield part
                part = []
            part += group
            group = []
        if one is not None:
            group.append(one)
        if len(group) == PAGE:
            if part:
                yield part
            yield group
            part, group = [], []
    if part:
        yield part


def apply(store: AuditStore, lost: Sequence[Erasure], *, recorded: bool = False) -> Applied:
    """Erase again what `compare` found, a part at a time, each part one write, then close again
    each round whose close was undone. Cut anywhere, the next run finds what is left: it chains
    nothing for what is done. `recorded`: a recovery journal holds these erasures already
    (`lane.py`), and is not told of them anew."""
    from mendari.core.written import WrittenStore

    closing = sorted({one.round_id for one in lost if one.kind == ROUND_CLOSED})
    items = sorted((one for one in lost if one.kind != ROUND_CLOSED), key=lambda one: one.subject)
    erased = sum(store.erase_again(part, recorded=recorded) for part in _parts(items))
    rounds = WrittenStore(store)
    ended = {one: rounds.close_again(one, recorded=recorded) for one in closing}
    store.truncate_wal(wait=True)
    return Applied(
        erased,
        tuple(one for one, how in ended.items() if how == "closed"),
        tuple(one for one, how in ended.items() if how == "withheld"),
    )


__all__ = [
    "PAGE",
    "RESTORE_ID",
    "Applied",
    "Comparison",
    "KeptSaysNothing",
    "apply",
    "compare",
    "live_rows",
    "only_these",
    "placed",
    "shared",
]
