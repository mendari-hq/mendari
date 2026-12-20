# SPDX-License-Identifier: Apache-2.0
"""Which erasures a restored store lacks, read from the database a restore kept (ADR-0042, the
first of its three sources), and their re-application.

A backup made before an erasure brings the item back, and its chain verifies: it is a prefix of
the one it was taken from. The evidence is in the part the restore removed, so this reads it
where that part still is. What is erased again is what the two databases' **rows** say: an item
kept in the restored one and erased in the other. The kept chain's events, after the point both
share, say only how each was erased, so that it is chained again with the same kind, reason and
retention days. An item the kept database erased and no event there explains is never guessed at:
the two disagree, and the command refuses.

The kept database is only read. Nothing here logs or returns a text: ids, kinds and counts."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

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


@dataclass(frozen=True)
class Comparison:
    """What a restored store lacks: the last event both chains hold (`SEQ:HASH`, `0:-` for an
    empty chain), the erasures to make again, and the ids the two databases disagree on."""

    anchor: str
    lost: tuple[Erasure, ...]
    unexplained: tuple[tuple[What, str], ...]
    # The rounds whose close was tried again and refused (`WITHHELD`): their items stay in
    # `lost`, and no grader is shown one.
    withheld: frozenset[str] = frozenset()
    # Whether the kept database is the one that went on from there. One that ends there can be a
    # copy made of the same backup, and one put back since lacks what its own restore removed:
    # what was erased after the backup can then be in neither.
    whole: bool = True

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


# -- the point both chains share --------------------------------------------------------------


def _hash_at(db: Session, seq: int) -> str | None:
    row = db.one("SELECT hash FROM audit_events WHERE seq = ?", (seq,))
    return None if row is None else str(row["hash"])


def _head(db: Session, until: int | None = None) -> tuple[int, str]:
    """The last event at or before `until` (the last of all, if None); `(0, "-")` for none."""
    bound, params = ("", ()) if until is None else ("WHERE seq <= ? ", (until,))
    row = db.one(f"SELECT seq, hash FROM audit_events {bound}ORDER BY seq DESC LIMIT 1", params)
    return (0, "-") if row is None else (int(row["seq"]), str(row["hash"]))


def placed(anchor: str) -> tuple[int, str]:
    """An event a person names, `SEQ:HASH`."""
    if not _ANCHOR.fullmatch(anchor):
        raise ErasuresUnproven("unknown", "the anchor is an event's SEQ:HASH, as restore says")
    position, digest = anchor.split(":")
    return int(position), digest


def shared(kept: Session, restored: Session, anchor: str | None = None) -> tuple[int, str]:
    """The last event both chains hold. Given (`anchor`, the restore's own record of it), it is
    looked up in both. Otherwise it is searched for: an event's hash covers every one before it,
    so each probe says on which side the two part. An `ErasuresUnproven` where they share none
    (another store's database) or where either lacks the anchor."""
    if anchor is not None:
        seq, digest = placed(anchor)
        if seq and not (_hash_at(kept, seq) == digest == _hash_at(restored, seq)):
            raise ErasuresUnproven(
                "unknown", "the restore's anchor is not in both databases: they are not one store's"
            )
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
        raise ErasuresUnproven(
            "unknown", "the two databases share no event: this is not the store that was restored"
        )
    return found


# -- the events that erased, after it ----------------------------------------------------------


def _payload(text: Any) -> dict[str, Any]:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        payload = None
    return payload if isinstance(payload, dict) else {}


def _erasing(db: Session, after: int) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """Each erasure's event after `after`: its kind, subject and payload, each kind in order."""
    for kind in ERASURE_KINDS:
        seq = after
        while True:
            rows = db.all(
                "SELECT seq, decision_id, payload FROM audit_events "
                "WHERE event = ? AND seq > ? ORDER BY seq LIMIT ?",
                (kind, seq, PAGE),
            )
            for row in rows:
                yield kind, str(row["decision_id"]), _payload(row["payload"])
            if len(rows) < PAGE:
                break
            seq = int(rows[-1]["seq"])


def _facts(kind: str, payload: dict[str, Any]) -> tuple[str | None, int | None] | None:
    """An event's reason, or its retention days; None where it holds neither as this engine
    writes them."""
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


def _among(db: Session, sql: str, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """`sql`'s rows of these ids: it ends at the column they are looked up by."""
    marks = ", ".join("?" for _ in ids)
    return {str(row["id"]): row for row in db.all(f"{sql} IN ({marks})", tuple(ids))}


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


def _went_on(db: Session, after: int) -> bool:
    """Whether a chain has events after this one, and none of a restore's: its hold, its sign-out,
    the log it begins anew, an erasure made again."""
    if _head(db)[0] <= after:
        return False
    rows = db.all(
        "SELECT event, payload FROM audit_events WHERE seq > ? "
        "AND event IN ('automation.held', 'sessions.ended', 'log.reopened')",
        (after,),
    )
    if any(
        row["event"] == "log.reopened" or _payload(row["payload"]).get("reason") == RESTORED
        for row in rows
    ):
        return False
    return not any(
        RESTORE_ID in (payload.get("erased_by"), payload.get("by"))
        for _, _, payload in _erasing(db, after)
    )


def compare(kept: Session, restored: Session, anchor: str | None = None) -> Comparison:
    """Every item kept in `restored` and erased in `kept`, each with how `kept` says it was
    erased, read in one snapshot of each."""
    seq, digest = shared(kept, restored, anchor)
    lost: list[Erasure] = []
    unexplained: list[tuple[What, str]] = []
    inputs: dict[str, tuple[str, dict[str, Any]]] = {}
    notes: dict[str, dict[str, Any]] = {}
    for kind, subject, payload in _erasing(kept, seq):
        if kind in (INPUT_ERASED, INPUT_PURGED):
            inputs[subject] = kind, payload
        elif kind == NOTE_ERASED:
            notes[str(payload.get("note_id"))] = payload

    def add(what: What, key: str, subject: str, kind: str, payload: dict[str, Any] | None) -> None:
        facts = None if payload is None else _facts(kind, payload)
        if facts is None:
            unexplained.append((what, key))
        else:
            lost.append(Erasure(what, key, subject, kind, *facts))

    for page in live_rows(
        restored, "SELECT decision_id AS id FROM decision_inputs WHERE", "decision_id"
    ):
        ids = [str(row["id"]) for row in page]
        held = _among(kept, "SELECT decision_id AS id FROM decision_inputs WHERE decision_id", ids)
        made = _among(kept, "SELECT id FROM decisions WHERE id", ids)
        for key in ids:
            if key in held or (key not in made and _since(restored, key, seq)):
                continue
            told = inputs.get(key)
            if told is None:
                unexplained.append(("input", key))
            else:
                add("input", key, key, *told)
    for page in live_rows(
        restored, "SELECT id, decision_id FROM notes WHERE sealed IS NOT NULL AND"
    ):
        found = _among(
            kept,
            "SELECT id, sealed IS NOT NULL AS live FROM notes WHERE id",
            [str(row["id"]) for row in page],
        )
        for row in page:
            key, subject = str(row["id"]), str(row["decision_id"])
            if key in found and found[key]["live"]:
                continue
            if key not in found and _since(restored, subject, seq, holding=key):
                continue
            add("note", key, subject, NOTE_ERASED, notes.get(key) if key in found else None)
    _written(kept, restored, seq, lost, unexplained)
    closing = restored.all("SELECT id FROM written_rounds WHERE state = ?", ("closing",))
    marked = {str(row["id"]) for row in closing if _marked(restored, WITHHELD + str(row["id"]))}
    return Comparison(
        f"{seq}:{digest}",
        tuple(lost),
        tuple(unexplained),
        frozenset(marked),
        _went_on(kept, seq),
    )


def _marked(db: Session, name: str) -> bool:
    return db.one("SELECT name FROM settings WHERE name = ?", (name,)) is not None


def _written(
    kept: Session,
    restored: Session,
    seq: int,
    lost: list[Erasure],
    unexplained: list[tuple[What, str]],
) -> None:
    """The grading items, a round at a time. Their events name a round and a count, so a round's
    items, in the order they were erased, are shared out among its events in theirs."""
    rounds: dict[str, list[str]] = defaultdict(list)
    for page in live_rows(
        restored, "SELECT id, round_id FROM written_items WHERE body IS NOT NULL AND"
    ):
        held = _among(
            kept,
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
    for round_id, keys in rounds.items():
        subject = f"written:{round_id}"
        events = kept.all(
            "SELECT seq, event, payload FROM audit_events WHERE decision_id = ? "
            "AND event IN (?, ?) ORDER BY seq",
            (subject, WRITTEN_ERASED, ROUND_CLOSED),
        )
        gone = kept.all(
            "SELECT id FROM written_items WHERE round_id = ? AND body IS NULL "
            "ORDER BY erased_at, id",
            (round_id,),
        )
        told: list[tuple[int, str, dict[str, Any]]] = []
        for event in events:
            payload = _payload(event["payload"])
            count = payload.get("erased")
            if type(count) is int and 0 <= count <= len(gone) - len(told):
                told += [(int(event["seq"]), str(event["event"]), payload)] * count
        by_item = (
            {str(row["id"]): one for row, one in zip(gone, told, strict=True)}
            if len(told) == len(gone)
            else {}
        )
        for key in keys:
            at, kind, payload = by_item.get(key, (0, "", {}))
            facts = (None, None) if kind == ROUND_CLOSED else _facts(kind, payload)
            if at <= seq or facts is None:
                unexplained.append(("written_item", key))
            else:
                lost.append(Erasure("written_item", key, subject, kind, *facts))


# -- what a restore may add ---------------------------------------------------------------------


def _told_gone(kept: Session, kind: str, subject: str, note_id: str) -> bool:
    """Whether the kept rows say that what this event erased is erased there."""
    if kind == INPUT_ERASED:
        made = kept.one("SELECT id FROM decisions WHERE id = ?", (subject,))
        held = kept.one("SELECT decision_id FROM decision_inputs WHERE decision_id = ?", (subject,))
        return made is not None and held is None
    if kind == NOTE_ERASED:
        row = kept.one(
            "SELECT id FROM notes WHERE id = ? AND decision_id = ? AND sealed IS NULL",
            (note_id, subject),
        )
        return row is not None
    row = kept.one(
        "SELECT id FROM written_items WHERE round_id = ? AND body IS NULL LIMIT 1",
        (subject.removeprefix("written:"),),
    )
    return kind == ROUND_CLOSED and row is not None


def only_these(kept: Session | None, restored: Session, since: int) -> tuple[int, str]:
    """That every event the restored chain holds after `since` is an erasure the kept one implies:
    one it chained too, made again as `mendari:restore`, or one a person made by hand of an item
    the kept rows say is erased and no event there explains. A store in a recovery journal also
    holds what the journal alone knew of, made again under that name, which no person can give.
    `kept`: None where no kept database is of this store's history. Returns the restored
    chain's last event. An `ErasuresUnproven` for anything else."""
    enrolled = restored.one("SELECT value FROM settings WHERE name = ?", (ENROLMENT,)) is not None

    def name(kind: str, subject: str, payload: dict[str, Any]) -> tuple[str, str, str]:
        return kind, subject, str(payload.get("note_id")) if kind == NOTE_ERASED else ""

    told = set()
    if kept is not None:
        seq, _ = shared(kept, restored)
        told = {name(kind, subject, payload) for kind, subject, payload in _erasing(kept, seq)}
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
            if by == RESTORE_ID:
                expected = kind in ERASURE_KINDS and (one in told or enrolled)
            else:
                expected = (
                    kept is not None and one not in told and _told_gone(kept, kind, subject, one[2])
                )
            if not expected:
                raise ErasuresUnproven("unknown", "unexpected event after the restore point")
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
    "apply",
    "compare",
    "live_rows",
    "only_these",
    "placed",
    "shared",
]
