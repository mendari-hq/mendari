# SPDX-License-Identifier: Apache-2.0
"""A read-only replay scan of a store (ADR-0040, section 1): each decision's original record
bytes, tied to the digest its `decision.created` chained and to a verified chain prefix, then
checked by the offline reader (`core/replay.py`).

The scan is scoped at its first read of a decision: the decision joined to its creation event, the
organization matched in that event's payload and in the row. One that only one of the two gives to
the organization is counted, never shown. It pages by the creation event's place in the chain up to
a pinned end, at most `PAGE_ROWS` rows or `PAGE_BYTES` of records a page, with gaps allowed, and
reads each record alone in bounded byte ranges, hashing as it reads. It writes nothing: no DDL, no
mark, no chained read, no setting, ledger or key row. It opens no note, no sealed input and no
provider. A row is reported by its decision's id and closed codes only, never its content or an
exception's text.

A record is tagged once it names its format (`record_format`, at its root), and every engine that
tags one tags all it writes. So, in the chain's order, an untagged record after a tagged one was
not written by the release its place says: it is `invalid`, evidence `order`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from mendari.core.audit._base import _Base
from mendari.core.audit._chain import _chain_hash
from mendari.core.audit._schema import _REVIEWABLE, GENESIS
from mendari.core.audit._verify import _chain_pages
from mendari.core.canonical import canonical
from mendari.core.db import SCHEMA_ROW, _busy, _unanswered
from mendari.core.db import Session as _Session
from mendari.errors import NotMigrated, StoreBusy

# The detached reader's own bounds (`core/replay_wire.py`), held equal to them by
# `tests/test_replay_scan.py`: importing that module here would load every provider with the store.
MAX_BYTES = 1_048_576
MAX_RECORD = 32 * MAX_BYTES

# A page of the scan: whichever bound it reaches first (ADR-0040, the limits table).
PAGE_ROWS = 128
PAGE_BYTES = 8 * MAX_BYTES
# The most of a record read in one statement. A record past `MAX_RECORD` (the detached
# reader's own bound) is hashed in the same ranges and never held whole.
CHUNK_BYTES = MAX_BYTES

# Why a row's evidence could not be confirmed, or, for `envelope`, why a record whose digest is
# the chain's is not replayed (it is past a limit of the reader's): closed codes only.
EVIDENCE = ("chain", "digest", "envelope", "missing", "order", "organization", "source")

# What finds the root's `record_format` in canonical JSON without parsing it: an escape, the key
# as it is written, a quote, a bracket.
_TOKEN = re.compile(rb'\\[\s\S]|"record_format":|["\[\]{}]')
_LONGEST = len(b'"record_format":')

# The statuses of a row whose policy was looked at again, or that says it had none.
_REPLAYED = ("same", "changed", "no_policy")

_SIZE = {
    "sqlite": "length(CAST(d.record AS BLOB))",
    "postgres": "octet_length(d.record)",
}
_PART = {
    "sqlite": "SELECT substr(CAST(record AS BLOB), ?, ?) AS part FROM decisions WHERE id = ?",
    "postgres": (
        "SELECT substr(convert_to(record, 'UTF8'), ?, ?) AS part FROM decisions WHERE id = ?"
    ),
}
_FOUND = {"sqlite": "instr(e.payload, ?) > 0", "postgres": "strpos(e.payload, ?) > 0"}

# The classes of SQLSTATE in which the server gave up a transaction that another can repeat: a
# rollback (a serialization failure, a deadlock) and a snapshot too old.
_GAVE_UP = ("40", "72")


class ScanRefused(Exception):
    """A scan that cannot start: `code` is closed (`end`, `position`, `tagged`)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ScanRow:
    decision: str
    report: Any  # replay.Report
    evidence: str | None = None
    # Whether these are the bytes the chain holds and they name their format: never reported.
    tagged: bool = False

    def public(self) -> dict[str, Any]:
        return {"decision": self.decision, "evidence": self.evidence, **self.report.public()}


class _ReplayScan(_Base):
    def replay_scan(
        self,
        *,
        org: str | None,
        all_orgs: bool = False,
        candidate: bool = False,
        resume: int | None = None,
        end: str | None = None,
        budget: int | None = None,
        accept_legacy: bool = False,
        first_tagged: int | None = None,
        emit: Callable[[ScanRow], None] = lambda row: None,
    ) -> dict[str, Any]:
        """Scan the decisions of `org` (or, with `all_orgs`, every organization's), each
        handed to `emit` as it is checked, and return the summary: `rows`, `counts` by status,
        `authenticated`, the last place checked (`position`) and the pinned `end` hash.

        Without `end` the scan pins the chain's head as it finds it; with it (a resumed scan,
        or a head held elsewhere such as a signed checkpoint's) that event must still be in
        the chain, or the scan is refused (`ScanRefused("end")`). `resume` is a previous
        summary's `position`, which must name an event before the end. The chain is checked
        from its start to the end each time: a break is `broken_at`, whosever event it is, and a
        row from there on is `invalid` with evidence `chain`. `mismatched` counts the decisions
        that only their row or only their creation event gives to `org`: either may be one of its
        own, so neither is left out unsaid, and none is named.

        `first_tagged` in the summary is the place of the first record that names its format,
        None while none does: an untagged one after it, of those the scan covers, is `invalid`
        with evidence `order`. A resumed scan is given it, 0 for none, and reads it again (for
        none, the row it resumes after) before it relies on it: `ScanRefused("tagged")` where
        that is not so. Not given, or where the chain breaks before that place, the summary says
        `order: "not_checked"`, and the scan is not agreement.

        `accept_legacy` keeps the untagged records before that place from raising the exit code.
        The scan still exits 2 where it replayed nothing.

        A scan that ends early is `incomplete`, with the position to resume from and why it
        `stopped`: its `budget` of rows, a lost `snapshot`, or a `database` fault that running
        again does not cure (`error`: the database's own code for it)."""
        if all_orgs == (org is not None):
            raise ValueError("a scan names one organization or, explicitly, every organization")
        if first_tagged is not None and resume is None:
            raise ValueError("only a resumed scan is given the first tagged place")
        counts: Counter[str] = Counter()
        candidates: Counter[str] = Counter()
        summary: dict[str, Any] = {"rows": 0, "counts": counts, "authenticated": 0}
        worst = 0
        if candidate:
            summary.update(candidates=candidates, policy_changes=0, runtime_changes=0)
        position, broken, tagged = resume, None, None
        summary["end"] = end  # as given, until it is found in the chain
        try:
            with self._db.snapshot(long=True) as db, db.text_as_found():
                self._current_mark(db)
                end_seq, end_hash, broken = _pinned(db, end)
                summary["end"] = end_hash
                if resume is not None and (
                    end_seq is None or resume > end_seq or not _is_event(db, resume)
                ):
                    raise ScanRefused("position")
                if resume is not None:
                    tagged, known = _given(db, org, resume, first_tagged, broken)
                    if not known:
                        summary["order"] = "not_checked"
                for row in _rows(db, org, position or 0, end_seq):
                    if org is not None and not _agreed(row, org):
                        summary["mismatched"] = summary.get("mismatched", 0) + 1
                        position = int(row["seq"])
                        continue
                    if budget is not None and summary["rows"] >= budget:
                        summary.update(incomplete=True, stopped="budget")
                        break
                    checked = _checked(db, row, broken, candidate)
                    if tagged is not None and checked.report.status == "legacy":
                        checked = _unconfirmed(checked.decision, "order")
                    if tagged is None and checked.tagged:
                        tagged = int(row["seq"])
                    emit(checked)
                    position = int(row["seq"])
                    summary["rows"] += 1
                    counts[checked.report.status] += 1
                    if not (accept_legacy and checked.report.status == "legacy"):
                        worst = max(worst, checked.report.exit_code)
                    summary["authenticated"] += checked.report.authenticated
                    if candidate:
                        candidates[checked.report.candidate or "not_run"] += 1
                        summary["policy_changes"] += bool(checked.report.candidate_differences)
                        summary["runtime_changes"] += bool(checked.report.runtime_differences)
        except (ScanRefused, NotMigrated):
            raise
        except Exception as error:
            stopped = _stopped_by(error)
            if stopped is None:
                raise
            reason, code = stopped
            summary.update(incomplete=True, stopped=reason)
            if code is not None:
                summary["error"] = code
        if broken is not None:
            summary["broken_at"] = broken
        summary["position"] = position
        summary["first_tagged"] = tagged
        summary["counts"] = dict(counts)
        if candidate:
            summary["candidates"] = dict(candidates)
        # A skipped or unread row is never agreement: an empty or cut scan exits 2, as does one
        # of a chain that does not hold, of rows it could only count, of an order it could not
        # tell, or one that replayed none of its rows.
        partial = {"incomplete", "broken_at", "mismatched", "order"} & summary.keys()
        replayed = any(counts[status] for status in _REPLAYED)
        summary["exit"] = worst if replayed and not partial else 2
        return summary

    def _current_mark(self, db: _Session) -> None:
        """A store an older release made, not migrated, is refused: its records are read by the
        release that wrote them until `mendari migrate` runs."""
        baseline = self._db.baseline
        found = db.one(
            f"SELECT value FROM {baseline.table} WHERE {baseline.key} = ?", (SCHEMA_ROW,)
        )
        mark = None if found is None else str(found["value"])
        if mark != baseline.mark:
            version = mark.rpartition("/")[2] if mark else ""
            raise NotMigrated(
                baseline.name, int(version) if version.isdigit() else 0, baseline.version
            )


def _stopped_by(error: Exception) -> tuple[str, str | None] | None:
    """Why a database's error ended the scan: `snapshot` for a busy store, a connection lost or
    a transaction the server gave up, where a later run can go on; `database`, with the
    database's own code, for any other (a damaged file, a statement it refuses). None where the
    error is not a database's."""
    import sqlite3

    local = isinstance(error, sqlite3.Error)
    if isinstance(error, StoreBusy):
        return "snapshot", None
    if not local and not type(error).__module__.startswith("psycopg"):
        return None
    state = getattr(error, "sqlite_errorname" if local else "sqlstate", None)
    if _busy(error) is not None or (
        not local and (_unanswered(error) or str(state).startswith(_GAVE_UP))
    ):
        return "snapshot", None
    return "database", str(state or type(error).__name__)


def _pinned(db: _Session, end: str | None) -> tuple[int | None, str | None, int | None]:
    """The end's place and hash, and where the chain first breaks before it (None: it holds).
    Every link from the start is recomputed, as `verify` does, up to the end."""
    found = db.one("SELECT MAX(seq) AS top FROM audit_events")
    top = None if found is None or found["top"] is None else int(found["top"])
    if top is None:
        if end is not None:
            raise ScanRefused("end")
        return None, None, None
    prev, broken = GENESIS, None
    last: tuple[int, str] | None = None
    for page in _chain_pages(db, None, top):
        for event in page:
            seq, link = int(event["seq"]), event["hash"]
            texts = (event[k] for k in ("decision_id", "event", "payload", "created_at"))
            if broken is None and (
                not all(isinstance(text, str) for text in texts)
                or event["prev_hash"] != prev
                or link
                != _chain_hash(
                    prev,
                    event["decision_id"],
                    event["event"],
                    event["payload"],
                    event["created_at"],
                )
            ):
                broken = seq
            prev = link if isinstance(link, str) else ""
            last = (seq, prev)
            if end is not None and link == end:
                return seq, end, broken
    if end is not None or last is None:
        raise ScanRefused("end")
    return last[0], last[1], broken


def _given(
    db: _Session, org: str | None, resume: int, first: int | None, broken: int | None
) -> tuple[int | None, bool]:
    """The first tagged place a resumed scan was given (0: none up to `resume`), and whether it
    is known. The place is read again, as a row of the scan's own is: it must be a tagged record
    of the same scope, or, for none, the row the scan resumes after must not be one."""
    place = first or resume
    if first is None or (broken is not None and place >= broken):
        return None, False
    found = place <= resume and any(
        _checked(db, row, broken, False).tagged
        for row in _rows(db, org, place - 1, place)
        if org is None or _agreed(row, org)
    )
    if found != bool(first):
        raise ScanRefused("tagged")
    return first or None, True


def _is_event(db: _Session, seq: int) -> bool:
    return db.one("SELECT 1 AS found FROM audit_events WHERE seq = ?", (seq,)) is not None


def _rows(db: _Session, org: str | None, after: int, end: int | None) -> Iterator[Any]:
    """Each decision's creation, in chain order after `after` up to `end`, a bounded page at a
    time: its place, id, payload, its row's id and organization, and its record's size in
    bytes. An organization's scan reads only the decisions whose payload or row names it, and
    parses each payload to be sure before the row is seen."""
    if end is None:
        return
    size = _SIZE[db.kind]
    scope: str = ""
    scoped: tuple[str, ...] = ()
    if org is not None:
        named = '"org":' + canonical(org)
        found = _FOUND[db.kind]
        scope = f" AND ({found} OR {found} OR d.org = ?)"
        scoped = (named + ",", named + "}", org)
    while True:
        page = db.all(
            "SELECT e.seq AS seq, e.decision_id AS decision_id, e.payload AS payload, "
            f"d.id AS row_id, d.org AS org, {size} AS size "
            "FROM audit_events e LEFT JOIN decisions d ON d.id = e.decision_id "
            f"WHERE e.event = 'decision.created' AND e.seq > ? AND e.seq <= ?{scope} "
            "ORDER BY e.seq LIMIT ?",
            (after, end, *scoped, PAGE_ROWS),
        )
        held = 0
        full = len(page) == PAGE_ROWS
        for row in page:
            # At least one row a page, however large; the rest within the page's bytes.
            held += min(int(row["size"] or 0), MAX_RECORD + 1)
            if held > PAGE_BYTES and row is not page[0]:
                full = True
                break
            after = int(row["seq"])
            if org is None or org in (row["org"], _payload_org(row["payload"])):
                yield {**row, "end_seq": end}
        if not full:
            return


def _agreed(row: Mapping[str, Any], org: str) -> bool:
    """Whether a decision is `org`'s by its creation event and, where it has one, by its row."""
    return _payload_org(row["payload"]) == org and (row["row_id"] is None or row["org"] == org)


def _payload_org(payload: Any) -> Any:
    try:
        parsed = json.loads(payload)
    except (ValueError, TypeError, RecursionError):
        return None
    return parsed.get("org") if isinstance(parsed, dict) else None


def _unconfirmed(decision: str, evidence: str, *, tagged: bool = False) -> ScanRow:
    from mendari.core import replay

    return ScanRow(decision, replay.Report("invalid"), evidence, tagged)


def _checked(db: _Session, row: Mapping[str, Any], broken: int | None, candidate: bool) -> ScanRow:
    from mendari.core import replay

    decision = str(row["decision_id"])
    payload_org = _payload_org(row["payload"])
    if broken is not None and int(row["seq"]) >= broken:
        return _unconfirmed(decision, "chain")
    if row["row_id"] is None or row["size"] is None:
        return _unconfirmed(decision, "missing")
    if row["org"] != payload_org:
        return _unconfirmed(decision, "organization")
    data, digest, tagged = _record_bytes(db, decision, int(row["size"]))
    if digest is None or digest != json.loads(row["payload"]).get("record_sha256"):
        return _unconfirmed(decision, "digest")
    report = None if data is None else replay.document(data, candidate=candidate)
    if data is None or report is None or (report.status == "invalid" and _outside(data)):
        return ScanRow(
            decision, replay.Report("unavailable", authenticated=True), "envelope", tagged
        )
    if report.status in _REPLAYED and not _original(db, row, data, broken):
        return _unconfirmed(decision, "source", tagged=tagged)
    return ScanRow(decision, replace(report, authenticated=True), None, tagged)


def _outside(data: bytes) -> bool:
    """Whether the reader refused a record only for a limit on the whole of it: the bytes are
    the chain's, and a reader with room could still read them."""
    from mendari.core import replay_wire

    try:
        replay_wire.bounds(data.decode(), member=False)
    except replay_wire.Outside:
        return True
    except ValueError:
        return False
    return False


def _original(db: _Session, row: Mapping[str, Any], data: bytes, broken: int | None) -> bool:
    """A detached member alone cannot authenticate a database row. The reader has checked
    the record and member against one another. Compare their common fields with the immutable
    columns and creation-time events in the same pinned snapshot, never today's review.
    """
    from mendari.core.replay_wire import RECORD

    record = json.loads(data)
    if record.get("record_format") != RECORD or record["id"] != row["decision_id"]:
        return False
    found = db.one(
        "SELECT created_at, agent_id, agent_version, agent_digest, outcome, priority, "
        "recommendation, confidence, refused, provider_errors, held_from, workflow_run_id, "
        "after_ids FROM decisions WHERE id = ? AND org = ?",
        (row["decision_id"], row["org"]),
    )
    if found is None:
        return False
    member = record["policy_replay"]
    agent, link = record["agent"], record.get("workflow_run")
    review = "pending" if found["outcome"] in _REVIEWABLE else "not_required"
    if (
        any(found[k] != record[k] for k in ("created_at", "outcome", "priority", "recommendation"))
        or any(found[f"agent_{k}"] != agent[k] for k in ("id", "version", "digest"))
        or (found["confidence"] is not None and type(found["confidence"]) not in (int, float))
        or (None if found["confidence"] is None else round(found["confidence"], 6))
        != record["confidence"]
        or found["refused"] != int(bool(member["facts"]["rejections"]))
        or found["provider_errors"] != len(record["errors"])
        or found["held_from"] != record.get("shadow", {}).get("held_from")
        or found["workflow_run_id"] != (link["id"] if link else None)
        or found["after_ids"] != (canonical(link["after"]) if link else None)
        or member["observed"]["review"] != review
    ):
        return False
    return _original_events(db, row, record, broken)


def _events(db: _Session, row: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """Bound both the number of events and the size of each payload read in a page."""
    size = "octet_length(payload)" if db.kind == "postgres" else "length(CAST(payload AS BLOB))"
    limit = max(1, min(PAGE_ROWS, PAGE_BYTES // MAX_BYTES))
    after = 0
    while True:
        page = db.all(
            f"SELECT seq, event, CASE WHEN {size} <= ? THEN payload END AS payload "
            "FROM audit_events WHERE decision_id = ? AND seq > ? AND seq <= ? "
            "AND event IN ('decision.created', 'action.proposed', 'output.held') "
            "ORDER BY seq LIMIT ?",
            (MAX_BYTES, row["decision_id"], after, row["end_seq"], limit),
        )
        yield from page
        if len(page) < limit:
            return
        after = int(page[-1]["seq"])


def _original_events(
    db: _Session, row: Mapping[str, Any], record: Mapping[str, Any], broken: int | None
) -> bool:
    """Outputs first in name order, then the answer's proposals in their original order.
    Later request proposals, resolutions and starts do not describe this decision's creation.
    """
    from mendari.core.workflow_runs import DECISION_ID

    member = record["policy_replay"]
    held = sorted(k for k, v in record.get("written", {}).items() if v["state"] == "held")
    actions = member["observed"]["actions"] or []
    proposals = (member["facts"]["evaluation"] or {}).get("proposals", [])
    if len(actions) != len(proposals):
        return False
    outputs = proposed = 0
    notes: dict[str, str] = {}
    ids: set[str] = set()
    for event in _events(db, row):
        if broken is not None and event["seq"] >= broken:
            return False
        kind = event["event"]
        if kind == "decision.created":
            if event["seq"] != row["seq"]:
                return False
            continue
        try:
            detail = json.loads(event["payload"])
        except (TypeError, ValueError, RecursionError):
            return False
        if (
            not isinstance(detail, dict)
            or detail.get("org") != row["org"]
            or event["seq"] <= row["seq"]
        ):
            return False
        if kind == "output.held":
            if proposed or outputs >= len(held) or detail.get("output") != held[outputs]:
                return False
            outputs += 1
        else:
            if detail.get("source") == "request":
                if proposed != len(actions) or outputs != len(held):
                    return False
                continue
            if outputs != len(held) or proposed >= len(actions):
                return False
            action, proposal = actions[proposed], proposals[proposed]
            identity = detail.get("action_id")
            if (
                detail.get("source") != "answer"
                or not isinstance(identity, str)
                or not DECISION_ID.fullmatch(identity)
                or identity in ids
                or any(detail.get(k) != action[k] for k in ("disposition", "reason"))
                or detail.get("effect") != proposal["effect"]
                or detail.get("free_text", False) is not proposal["free_text"]
                or (detail.get("name") is None) != (proposal["action"] is None)
            ):
                return False
            ids.add(identity)
            proposed += 1
        reference = detail.get("note_ref")
        if reference is not None:
            if not isinstance(reference, dict) or set(reference) != {"id", "sha256"}:
                return False
            note, commitment = reference["id"], reference["sha256"]
            if (
                not isinstance(note, str)
                or not DECISION_ID.fullmatch(note)
                or note in notes
                or not isinstance(commitment, str)
                or not re.fullmatch(r"[0-9a-f]{64}", commitment)
            ):
                return False
            notes[note] = kind
    if outputs != len(held) or proposed != len(actions):
        return False
    if not notes:
        return True
    # At most 8 held outputs and 512 proposals. Erasure keeps these links. No body is read.
    marks = ", ".join("?" for _ in notes)
    linked = db.all(
        f"SELECT id, event FROM notes WHERE decision_id = ? AND org = ? AND id IN ({marks})",
        (row["decision_id"], row["org"], *notes),
    )
    return {item["id"]: item["event"] for item in linked} == notes


class _Tag:
    """Whether a canonical record names its format at its root, told from its bytes as they
    arrive, whatever its size and wherever a range cuts the key: nothing is parsed or kept."""

    def __init__(self) -> None:
        self.found = False
        self._held = b""
        self._depth = 0
        self._quoted = False

    def feed(self, chunk: bytes, *, last: bool) -> None:
        if self.found:
            return
        text = self._held + chunk
        # A token that starts here is whole, whatever it is; what is past it waits for the rest.
        sure = len(text) if last else len(text) - _LONGEST + 1
        read = 0
        for token in _TOKEN.finditer(text):
            if token.start() >= sure:
                break
            read = token.end()
            word = token.group()
            if word == b'"':
                self._quoted = not self._quoted
            elif self._quoted or word.startswith(b"\\"):
                continue
            elif len(word) == _LONGEST:
                if self._depth == 1:
                    self.found = True
                    return
            else:
                self._depth += 1 if word in b"[{" else -1
        self._held = text[max(read, sure, 0) :]


def _record_bytes(db: _Session, decision: str, size: int) -> tuple[bytes | None, str | None, bool]:
    """A record read alone in ranges of `CHUNK_BYTES`: its bytes, None past `MAX_RECORD`; their
    SHA-256, computed as they arrive, None where the row no longer holds `size` bytes; and
    whether it is tagged."""
    digest, tag = hashlib.sha256(), _Tag()
    parts: list[bytes] = []
    read = 0
    while read < size:
        found = db.one(_PART[db.kind], (read + 1, min(CHUNK_BYTES, size - read), decision))
        part = None if found is None else found["part"]
        if not isinstance(part, bytes | bytearray | memoryview) or not part:
            return None, None, False
        chunk = bytes(part)
        digest.update(chunk)
        read += len(chunk)
        tag.feed(chunk, last=read >= size)
        if size <= MAX_RECORD:
            parts.append(chunk)
    if read != size:
        return None, None, False
    return (b"".join(parts) if size <= MAX_RECORD else None), digest.hexdigest(), tag.found
