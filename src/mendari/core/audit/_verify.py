# SPDX-License-Identifier: Apache-2.0
"""Verification and checkpoints: recomputing the chain and checking the rows it accounts for
(`verify`), and recording its head, signed or not, for later verifications to start from."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from mendari.core import clock
from mendari.core.audit._base import (
    STORE_ONLY,
    _canonical,
    _commitment_salt,
    _now,
    _parsed,
    _sha,
)
from mendari.core.audit._chain import _chain_hash
from mendari.core.audit._notes import _commitment, _Notes
from mendari.core.audit._order import STOP_EVENTS, StopOrder
from mendari.core.audit._schema import (
    _REVIEWABLE,
    _WRITTEN_COMMITTED,
    ADMINISTRATIVE_KINDS,
    DECISION_KINDS,
    GENESIS,
    KNOWN,
    LOG_ORIGIN,
    LOG_ROOT,
    STORE_STATES,
    STORE_VERSION_COLUMNS,
    SUBJECT_TABLES,
)
from mendari.core.db import Session as _Session
from mendari.core.db import Update
from mendari.core.log.tiles import check_log
from mendari.core.nesting import MAX_DEPTH, loads
from mendari.core.phi import token_key
from mendari.errors import MendariError, Unavailable
from mendari.log_format import LogRefused

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


_NO_ROW = object()  # a subject `verify` did not find (a hold's organization may be None)


def _subject_orgs(db: _Session) -> dict[str, Any]:
    """Each administrative row's organization (`SUBJECT_TABLES`), by its chain id."""
    found: dict[str, Any] = {}
    for prefix, (table, column, org) in SUBJECT_TABLES.items():
        for row in db.all(f"SELECT {column} AS id, {org} AS org FROM {table}"):
            found[f"{prefix}:{row['id']}"] = row["org"]
    return found


def _attributed(
    event: Mapping[str, Any],
    payload: Mapping[str, Any],
    owners: Mapping[str, str],
    subjects: Mapping[str, Any],
) -> bool:
    """Whether an event names its row's organization, if it names one (`verify`): `payload`
    is the event's, read. By kind: on a decision, the decision's (`owners`); an administrative
    kind, its subject's, which must be there. The deployment's kinds, a person's
    (`PERSON_KINDS`) and kinds a later release added have no row to check, so a rollback never
    fails on them."""
    if "org" not in payload:
        return True
    kind, chain_id = event["event"], str(event["decision_id"])
    if kind in DECISION_KINDS:
        return owners.get(chain_id, _NO_ROW) == payload["org"]
    prefix = ADMINISTRATIVE_KINDS.get(kind)
    if prefix is None:
        return True
    return chain_id.startswith(f"{prefix}:") and subjects.get(chain_id, _NO_ROW) == payload["org"]


class _Verification(_Notes):
    def last_checkpoint(self) -> dict[str, Any] | None:
        """The newest recorded checkpoint (`record_checkpoint`): its event's place, its hash and
        when it was recorded; None without one."""
        with self._db.session(exclusive=False) as db:
            return db.one(
                "SELECT seq, hash, created_at FROM audit_checkpoints ORDER BY seq DESC LIMIT 1"
            )

    def verify(
        self,
        *,
        notes: bool = False,
        since_checkpoint: bool = False,
        head: str | None = None,
    ) -> dict[str, Any]:
        """Recompute the hash chain and each decision record's digest, and check that an event
        naming an organization names its row's (`_attributed`): a row moved to another
        organization, or gone, breaks verification at the first such event, with
        `reason: "organization"`. Each recorded checkpoint (`audit_checkpoints`, LP-21j) must
        still name its event: a chain rewritten from before one, or cut short of it, breaks
        verification there, with `reason: "checkpoint"`. Each decision row's unchanging columns
        and measures must be its chained record's (`_row_as_chained`), a reviewed row's label,
        override and reviewer its `review.resolved`'s (`_review_as_chained`), and a full
        verification also requires every decision row to have its `decision.created`, its
        review state and outcome label to be what its events say, and every decision taken off
        the review queue to have a chained review (`_unsettled`): `reason: "decision"`. A
        payload a check reads that is not the JSON object it must be, or an event column that
        is not text, fails with `reason: "payload"`, and a checkpoint row that names no place in
        the chain with `reason: "checkpoint"`: whatever the database holds, `verify` answers,
        and never raises (a text that is not UTF-8 reads as its bytes, `text_as_found`, and
        matches nothing). With `notes` (`mendari audit verify --notes`), also each kept note
        against the commitment its event chained: a note changed, moved to another decision, or
        missing without a chained `note.erased` breaks verification at that event
        (`_check_notes`).

        With `since_checkpoint`, only what came after the last checkpoint: its event must still
        be the one it recorded, and each later event is checked as above (`events` counts
        those; `checkpoint` says when it was recorded). What came before is not read again: a
        full verification covers it. Without a checkpoint it is a full one.

        With `head` (a signed checkpoint's, LP-21k), a full verification also requires an event
        with that hash: a chain rewritten from before the statement, or cut short of it, has
        none, and fails with `reason: "statement"`.

        A full verification also checks the grading rounds of written output (ADR-0025):
        each stored grade against the commitment its `written.graded` chained, and each closed
        round's stored report against the hash its `written.round_closed` chained; a grade or
        a report changed in the database, or one no event accounts for, breaks it with
        `reason: "written"` (`written`: what was checked, where there is any).

        Every verification also checks the stops' order (`core/audit/_order.py`, ADR-0037): an
        event past a hold, a registry approval's revocation or a risk approval no longer in
        force is listed under `order` (absent: none), each finding `legacy` where its event was
        written before `mendari-engine/4`; a finding never breaks the chain. From a checkpoint,
        the stops in force before it are read from their own events.

        Every verification also checks the log (ADR-0039): each leaf against its event, and the
        tiles against the leaves, from the first leaf past the checkpoint where there is one, and
        the newest head by the log's first key and the keys it introduced since
        (`core/log/tiles.py`, `check_log`): `reason: "log"`.

        Everything is read in one snapshot of the database (`db.Backend.snapshot`): what is
        written while it runs, an event and its rows alike, is not seen, and is the next
        verification's to check. Nothing is marked or written."""
        if since_checkpoint and (notes or head is not None):
            raise ValueError("notes and a signed head are checked by a full verification only")
        return self._verify(notes=notes, since_checkpoint=since_checkpoint, head=head)[0]

    def record_checkpoint(self, *, signer: Ed25519PrivateKey | None = None) -> dict[str, Any]:
        """Verify from the last checkpoint (from the start without one) and, when the chain
        holds, record its head as the next checkpoint (LP-21j): a row outside the chain, which
        later verifications start from, and every full one checks. The verification, with the
        checkpoint recorded (`recorded`: None when the chain is broken or has nothing new).

        With `signer` (`MENDARI_CHECKPOINT_KEY`, LP-21k), the day's statement too, once a local
        day: the head verified, signed (`core/checkpoint.py`), kept to publish (`signed`: the
        day's statement, the one signed earlier that day if any; None when the chain is broken
        or empty)."""
        status, last = self._verify(notes=False, since_checkpoint=True)
        previous = status.get("checkpoint")
        recorded = None
        if status["ok"] and last is not None and (previous is None or last != _at(previous)):
            recorded = {"seq": last["seq"], "hash": last["hash"], "created_at": _now()}
            with self._db.session(exclusive=False) as db:
                db.all(
                    "INSERT INTO audit_checkpoints (seq, hash, created_at) VALUES (?, ?, ?) "
                    "ON CONFLICT (seq) DO NOTHING",
                    (recorded["seq"], recorded["hash"], recorded["created_at"]),
                )
        if signer is None:
            return {**status, "recorded": recorded}
        signed: dict[str, Any] | None = None
        refused: str | None = None
        if status["ok"] and last is not None:
            from mendari.core import checkpoint

            statement = checkpoint.sign(last["hash"], clock.today(), signer)
            # An unchained transaction (ADR-0038, point 5, release N+2: notes/plans/
            # e3-completion.md, batch 3c), alone with the day (`alone`, its name's lock waited
            # for, taken before its insert, so that 0.4.1 beside it, which takes the chain's lock
            # and only tries the day's name, is refused at once and tried again, never waiting
            # with the chain's lock held for the row this one inserts): the day's row inserted
            # where it has none, then read locked, then replaced where another key signed it.
            # Two statements after its opening may wait for a lock (`after`): the insert's and
            # the read's.
            alone = f"checkpoint_statements:{statement['date']}"
            with self._db.unchained(alone=alone, after=2) as db:
                stored = _keep_statement(db, statement, int(last["seq"]))
            # What the day's row holds must be this key's statement for today: anything else
            # was put there by someone with the database, and is never published as signed.
            refused = checkpoint.problem(stored, signer.public_key())
            if refused is None and isinstance(stored, dict) and stored["date"] != statement["date"]:
                refused = "it is another day's statement"
            signed = dict(stored) if refused is None and isinstance(stored, dict) else None
        checked = {**status, "recorded": recorded, "signed": signed}
        return checked if refused is None else {**checked, "statement_refused": refused}

    def statements(self, *, until: str, limit: int = 7) -> list[dict[str, Any]]:
        """The newest signed checkpoint statements (LP-21k) of the days up to `until` (an ISO
        date), newest first, each with the day its row is filed under: for the published one,
        which the caller checks (`/api/audit/checkpoint`)."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT day, statement FROM checkpoint_statements WHERE day <= ? "
                "ORDER BY day DESC LIMIT ?",
                (until, limit),
            )
        return [{"day": row["day"], "statement": json.loads(row["statement"])} for row in rows]

    def checkpoints(self) -> list[dict[str, Any]]:
        """Every recorded checkpoint, oldest first."""
        with self._db.session(exclusive=False) as db:
            return _checkpoints(db)

    def _verify(
        self,
        *,
        notes: bool,
        since_checkpoint: bool,
        head: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """`verify`, and the last event checked (`seq`, `hash`; None for none)."""
        # Every read is of one snapshot: an event and the rows it is about are committed
        # together, so the rows read are those the events read account for, whatever is written
        # while the verification runs (the next one checks that). A named long read (ADR-0029):
        # it reads the whole chain, and hashes between its statements.
        with self._db.snapshot(long=True) as db, db.text_as_found():
            recorded = _checkpoints(db)
            if not all(_names_a_place(row) for row in recorded):
                # A checkpoint that names no event (a place that is no integer, a hash that is
                # no text) was altered: what it vouched for is unknown, from it or before it.
                return {"ok": False, "events": 0, "reason": "checkpoint"}, None
            start = recorded[-1] if since_checkpoint and recorded else None
            # The events checked are those up to the head (`top`), read a page at a time
            # (`_chain_pages`), so a long chain is never held whole.
            found_top = db.one("SELECT MAX(seq) AS top FROM audit_events")
            top = None if found_top is None or found_top["top"] is None else int(found_top["top"])
            first = None if start is None else int(start["seq"])
            counted = _chain_count(db, first, top)
            # `events` counts what is checked: from a checkpoint, not its own event.
            total = counted - 1 if start is not None and counted else counted
            has_runs = set(_WORKFLOW_RUN_COLUMNS) <= db.columns("decisions")
            extra = f", {', '.join(_WORKFLOW_RUN_COLUMNS)}" if has_runs else ""
            read = (*_DECISION_CHAINED, *_DECISION_MEASURED, *_DECISION_REVIEWED)
            columns = f"{', '.join(read)}, review_status, record, org{extra}"
            subjects = _subject_orgs(db)
            # The keys this database's deployments held (`_check_notes`), of the same snapshot.
            known = _known_keys(db) if notes else set()
            # An agent store's versions (LP-20e): each against its chained hash and newest state.
            stored = {str(row["id"]): row for row in db.all("SELECT * FROM store_versions")}
            # Grading rounds of written output (ADR-0025): each round's ledger and rubric, each
            # stored grade and each closed round's stored report, against what the chain
            # committed to (`core/written.py` `check_stored`).
            graded_rounds = self._written_rows(db) if start is None else None
            of_written: list[dict[str, Any]] = []
            states: dict[str, str] = {}
            prev = GENESIS
            expected = {row["seq"]: row["hash"] for row in recorded} if start is None else {}
            # An erasure can follow a reference by many pages. Only its ID
            # survives the first pass. Read the sealed bytes after the chain holds.
            erased: set[str] = set()
            noted = False
            seen_head = False
            last: dict[str, Any] | None = None
            # The stops' order (ADR-0037), from the stops in force at the start: none at the
            # chain's, those set before the checkpoint's from their own events.
            order = StopOrder()
            if start is not None:
                for stop_event in _stop_events(db, int(start["seq"])):
                    order.see(stop_event, None, None)
            for page in _chain_pages(db, first, top):
                if start is not None and last is None:
                    opening = page[0]
                    if opening["seq"] != start["seq"] or opening["hash"] != start["hash"]:
                        cut = {"ok": False, "events": 0, "broken_at": start["seq"]}
                        return {**cut, "reason": "checkpoint"}, None
                    prev, page = start["hash"], page[1:]
                    last = {"seq": start["seq"], "hash": start["hash"]}
                # Keep full records only for this event page. A direct parent can
                # also be named by another event on the page. Its earlier creation
                # must be checked independently of whether the row was loaded.
                records: dict[str, Any] = {}
                digests: dict[str, str | None] = {}
                rows_of: dict[str, dict[str, Any]] = {}
                owners: dict[str, str] = {}
                named = sorted({str(event["decision_id"]) for event in page})
                _load_decisions(db, columns, named, records, digests, rows_of, owners)
                created_at_seq: dict[str, int] = {}
                if page and has_runs:
                    parents = {
                        parent_id
                        for event in page
                        if event["event"] == "decision.created"
                        for parent_id in _after_ids(records.get(str(event["decision_id"])))
                        if _bindable(db, parent_id)
                    }
                    _parents(db, parents, rows_of)
                    if start is None:
                        created_at_seq = _earlier(db, parents, int(page[0]["seq"]))
                for event in page:
                    breaks = _chain_break(
                        event,
                        prev,
                        expected,
                        records,
                        digests,
                        rows_of,
                        stored,
                        states,
                        owners,
                        subjects,
                        has_runs=has_runs,
                        created=created_at_seq if start is None else None,
                        full=start is None,
                    )
                    if breaks is not None:
                        return {"ok": False, "events": total, **breaks}, None
                    kind = str(event["event"])
                    if start is None and kind == "decision.created":
                        created_at_seq.setdefault(str(event["decision_id"]), int(event["seq"]))
                    if notes and (kind == "note.erased" or '"note_ref":' in event["payload"]):
                        noted = True
                        if kind == "note.erased":
                            payload = _parsed(event["payload"])
                            if isinstance(payload, dict):
                                erased.add(str(payload.get("note_id")))
                    if graded_rounds is not None and kind in _WRITTEN_COMMITTED:
                        of_written.append(event)
                    if kind in _ORDERED:
                        ident = str(event["decision_id"])
                        decided_row = rows_of.get(ident)
                        its_record = _mapping(records.get(ident))
                        ordered = (
                            None if decided_row is None else _ordered_row(decided_row, its_record)
                        )
                        order.see(event, ordered, its_record)
                    seen_head = seen_head or event["hash"] == head
                    prev = event["hash"]
                    last = {"seq": event["seq"], "hash": event["hash"]}
                del records, digests, rows_of, owners, created_at_seq
            if start is not None and last is None:  # the checkpoint's event is gone
                cut = {"ok": False, "events": 0, "broken_at": start["seq"]}
                return {**cut, "reason": "checkpoint"}, None
            said = {
                row["name"]: str(row["value"])
                for row in db.all(
                    "SELECT name, value FROM settings WHERE name IN (?, ?)", (LOG_ORIGIN, LOG_ROOT)
                )
            }
            log_holds = True
            try:
                check_log(db, said.get(LOG_ORIGIN), said.get(LOG_ROOT), first)
            except LogRefused:
                log_holds = False
            # Every store version's state is its newest event's, and none is unchained.
            if start is None and any(states.get(i) != row["state"] for i, row in stored.items()):
                return {"ok": False, "events": total, "reason": "store"}, None
            if expected:  # a checkpoint's event is gone: the chain was cut short of it
                cut = {"ok": False, "events": total, "broken_at": min(expected)}
                return {**cut, "reason": "checkpoint"}, None
            if head is not None and not seen_head:
                return {"ok": False, "events": total, "reason": "statement"}, None
            # The rows themselves, once the chain holds: a chain cut short reads as cut first.
            if start is None:
                found = _unsettled(db)
                if found is not None:
                    return {"ok": False, "events": total, **found, "reason": "decision"}, None
            if not log_holds:
                return {"ok": False, "events": total, "reason": "log"}, None
            since = {} if start is None else {"checkpoint": start}
            checked: dict[str, Any] = {}
            if order.findings:
                checked["order"] = [finding.to_dict() for finding in order.findings]
            if graded_rounds is not None and (of_written or any(graded_rounds[:2])):
                from mendari.core.written import check_stored  # imports this module

                broken, counts = check_stored(of_written, *graded_rounds)
                if broken is not None:
                    failed = {"ok": False, "events": total, "reason": "written", "written": counts}
                    return ({**failed, "broken_at": broken} if broken else failed), None
                checked["written"] = counts
            if notes:
                broken, counts, unopenable = self._check_notes(
                    db, first, top if noted else None, erased, known
                )
                if broken is not None:
                    failed = {"ok": False, "events": total, "broken_at": broken}
                    return {**failed, "notes": counts}, None
                if unopenable:  # the chain holds; these notes cannot be checked with this ring
                    status = {"ok": False, "events": total, "notes": counts}
                    return {**status, "unopenable": unopenable}, None
                checked["notes"] = counts
            return {"ok": True, "events": total, "head": prev, **since, **checked}, last

    def _written_rows(
        self, db: _Session
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, str]]:
        """The grading rounds' rows a full verification checks (`core/written.py`
        `check_stored`): each round's state, ledger, rubric, header and stored report, each
        assignment's grader and grades, and each item row's item id."""
        rounds = {
            str(row["id"]): row
            for row in db.all(
                "SELECT id, state, rubric_sha256, header, ledger, report FROM written_rounds"
            )
        }
        assignments = {
            str(row["id"]): row
            for row in db.all(
                "SELECT id, round_id, item_id, user_id, grades FROM written_assignments"
            )
        }
        items = {
            str(row["id"]): str(row["item"]) for row in db.all("SELECT id, item FROM written_items")
        }
        return rounds, assignments, items

    def _check_notes(
        self,
        db: _Session,
        first: int | None,
        top: int | None,
        erased: set[str],
        known: set[str],
    ) -> tuple[int | None, dict[str, int], dict[str, int]]:
        """The `seq` of the first event whose note does not match its commitment (or None); how
        many notes were checked, found erased, or left unchecked (sealed, and this deployment not
        in mode `encrypt`); and, by the key each names, the notes no key of this deployment's
        ring opens. A note that fails under a key the ring has, by the id it names, was altered:
        that breaks verification. `known`: the keys the database's deployments held (`KNOWN`),
        read in the verification's snapshot (`_known_keys`).

        A note is its 32-byte salt and its text (`_keep_note`): a salt of another length was
        altered, as moving the boundary between salt and text keeps the commitment and changes
        the note shown (AC-10). A note row that is neither a note's JSON nor a sealed token, a
        note whose text is no text a note can hold (a lone surrogate, which has no UTF-8), or an
        event whose payload is not a JSON object, was altered too: never an exception."""
        counts = {"checked": 0, "erased": 0, "unchecked": 0}
        unopenable: Counter[str] = Counter()
        missing = known - self.phi.ring_ids  # keys this database held that this ring lacks
        for entries, kept in _note_pages(db, first, top):
            broken = self._note_batch(entries, kept, erased, missing, counts, unopenable)
            if broken is not None:
                return broken, counts, dict(unopenable)
            del entries, kept
        return None, counts, dict(unopenable)

    def _note_batch(
        self,
        entries: list[tuple[dict[str, Any], Any]],
        kept: dict[str, dict[str, Any]],
        erased: set[str],
        missing: set[str],
        counts: dict[str, int],
        unopenable: Counter[str],
    ) -> int | None:
        """Keep note rows local to this batch, including the last row on every exit."""
        for event, payload in entries:
            if not isinstance(payload, dict):
                return int(event["seq"])
            ref = payload.get("note_ref")
            if not isinstance(ref, Mapping):
                continue
            note_id = str(ref.get("id"))
            row = kept.get(note_id)
            if row is None or (row["decision_id"], row["event"]) != (
                event["decision_id"],
                event["event"],
            ):
                return int(event["seq"])
            if row["sealed"] is None:
                if note_id not in erased:
                    return int(event["seq"])
                counts["erased"] += 1
                continue
            if not isinstance(row["sealed"], str):
                return int(event["seq"])
            try:
                body = self._note_body(row)
            except Unavailable:
                raise
            except MendariError:
                # Unopenable only for want of a key this database held; anything else, a forged
                # key id included, was altered.
                named = token_key(row["sealed"])
                if named not in missing:
                    return int(event["seq"])
                unopenable[named] += 1
                continue
            except (ValueError, RecursionError):  # a note's JSON, altered past reading
                return int(event["seq"])
            if body is None:
                if token_key(row["sealed"]) == "invalid":  # neither a note nor a sealed one
                    return int(event["seq"])
                counts["unchecked"] += 1
                continue
            salt = _commitment_salt(body.get("salt")) if isinstance(body, Mapping) else None
            text = body.get("text") if isinstance(body, Mapping) else None
            if salt is None or not isinstance(text, str):
                return int(event["seq"])
            try:
                said = _commitment(salt, text)
            except UnicodeEncodeError:  # a lone surrogate, which no note `_keep_note` kept holds
                return int(event["seq"])
            if said != ref.get("sha256"):
                return int(event["seq"])
            counts["checked"] += 1
        return None


def _known_keys(db: _Session) -> set[str]:
    """The PHI keys this database's deployments held (`KNOWN`), by key id."""
    rows = db.all("SELECT name FROM settings WHERE name LIKE ?", (KNOWN + "%",))
    return {str(row["name"])[len(KNOWN) :] for row in rows}


def store_version_sha256(row: Mapping[str, Any]) -> str:
    """The hash an agent store version's `store_version.created` event chains of its row: the
    columns that never change (`STORE_VERSION_COLUMNS`, and `pulled` where a version has it), so
    a row changed past the store fails `verify` (LP-20e)."""
    hashed = {column: row[column] for column in STORE_VERSION_COLUMNS}
    if row.get("pulled") is not None:
        # A version pulled from a registry: where it came from is part of what never changes.
        # Every other version's hash is of those columns alone.
        hashed["pulled"] = row["pulled"]
    return _sha(hashed)


# Events a verification reads per query (`_chain_pages`): what it holds of the chain at once.
_VERIFY_PAGE = 2000


def _chain_bound(first: int | None, top: int) -> tuple[str, tuple[int, ...]]:
    """The events from `first` (None: the start) up to `top`, as a condition on `seq`."""
    if first is None:
        return "seq <= ?", (top,)
    return "seq >= ? AND seq <= ?", (first, top)


def _chain_count(db: _Session, first: int | None, top: int | None) -> int:
    """How many events `_chain_pages` gives."""
    if top is None:
        return 0
    bound, values = _chain_bound(first, top)
    row = db.one(f"SELECT COUNT(*) AS n FROM audit_events WHERE {bound}", values)
    return 0 if row is None else int(row["n"])


# What the stops' order reads of a chain (`_order.StopOrder.see`): the stops' own events, and the
# decisions' and actions' that a stop can cover, and an online action's start.
_ORDERED = STOP_EVENTS | {"decision.created", "action.proposed", "action.started"}


def _stop_events(db: _Session, through: int) -> list[dict[str, Any]]:
    """The stops' own events up to `through` (a checkpoint's place), in chain order, read by
    their kind (`audit_events_event_seq` serves it)."""
    marks = ", ".join("?" for _ in STOP_EVENTS)
    return db.all(
        "SELECT seq, decision_id, event, payload, created_at, writer FROM audit_events "
        f"WHERE event IN ({marks}) AND seq <= ? ORDER BY seq",
        (*sorted(STOP_EVENTS), through),
    )


def _mapping(record: Any) -> Mapping[str, Any] | None:
    return record if isinstance(record, Mapping) else None


def _ordered_row(row: Mapping[str, Any], record: Mapping[str, Any] | None) -> dict[str, Any]:
    """A decision's row as the stops' order reads it: its outcome, organization, agent and
    digest (the row's, or its record's where the row has no digest column)."""
    digest = row.get("agent_digest")
    if digest is None and record is not None:
        agent = record.get("agent")
        digest = agent.get("digest") if isinstance(agent, Mapping) else None
    return {
        "outcome": row.get("outcome"),
        "org": row.get("org"),
        "agent_id": row.get("agent_id"),
        "agent_digest": digest,
    }


def _chain_pages(
    db: _Session, first: int | None, top: int | None
) -> Iterator[list[dict[str, Any]]]:
    """The events from `first` (None: the start) up to `top` (None: there are none), in chain
    order, `_VERIFY_PAGE` at a time (keyset on `seq`)."""
    if top is None:
        return
    bound, values = _chain_bound(first, top)
    while True:
        page = db.all(
            f"SELECT * FROM audit_events WHERE {bound} ORDER BY seq LIMIT ?",
            (*values, _VERIFY_PAGE),
        )
        if page:
            yield page
        if len(page) < _VERIFY_PAGE:
            return
        bound, values = "seq > ? AND seq <= ?", (int(page[-1]["seq"]), top)


def _chain_break(
    event: Mapping[str, Any],
    prev: str,
    expected: dict[Any, Any],
    records: Mapping[str, Any],
    digests: Mapping[str, str | None],
    rows_of: Mapping[str, Any],
    stored: Mapping[str, Any],
    states: dict[str, str],
    owners: Mapping[str, str],
    subjects: Mapping[str, Any],
    *,
    has_runs: bool = False,
    created: Mapping[str, int] | None = None,
    full: bool = False,
) -> dict[str, Any] | None:
    """Where `event`, following `prev`, breaks the chain (`broken_at`, with a `reason` but for
    its hash's own), or None. `expected` loses its checkpoint, `states` takes its state, and
    a full verification checks every outcome label even when a later one replaces it.

    Total: an event with a column that is not text (`_EVENT_TEXTS`) has no hash to match, and a
    payload this check reads that is not a JSON object with the fields it reads breaks the
    chain at that event (`reason: "payload"`: an event it cannot read), never raises (AC-11).
    A `decision.created` whose decision row is gone, or whose record is not the one it chained
    (or no JSON at all), breaks it with `reason: "decision"`: the event holds, its row does not.
    What it chained is the hash of the record's text as the store wrote it (`digests`, by
    `_record_sha`): the same record in other text is not what was kept."""
    seq = event["seq"]
    if not all(isinstance(event[field], str) for field in _EVENT_TEXTS):
        return {"broken_at": seq, "reason": "payload"}
    chained = _chain_hash(
        prev, event["decision_id"], event["event"], event["payload"], event["created_at"]
    )
    if event["prev_hash"] != prev or event["hash"] != chained:
        return {"broken_at": seq}
    if expected.pop(seq, event["hash"]) != event["hash"]:
        return {"broken_at": seq, "reason": "checkpoint"}
    kind, decision_id = event["event"], event["decision_id"]
    if not _reads_payload(kind, full) and '"org":' not in event["payload"]:
        return None
    payload = _parsed(event["payload"])
    if not isinstance(payload, dict):
        return {"broken_at": seq, "reason": "payload"}
    if kind == "decision.created":
        record, digest = records.get(decision_id), payload.get("record_sha256")
        if not isinstance(digest, str):
            return {"broken_at": seq, "reason": "payload"}
        if record is None or digest != digests.get(decision_id):
            return {"broken_at": seq, "reason": "decision"}
        row = rows_of[decision_id]
        if not _row_as_chained(row, record):
            return {"broken_at": seq, "reason": "decision"}
        if has_runs and not _workflow_run_as_chained(row, record, rows_of, created):
            return {"broken_at": seq, "reason": "decision"}
    if kind == "review.resolved":
        reviewed = _reviewed(payload)
        if reviewed is None:
            return {"broken_at": seq, "reason": "payload"}
        row = rows_of.get(decision_id)
        if row is None or not _review_as_chained(row, reviewed):
            return {"broken_at": seq, "reason": "decision"}
    if kind == "outcome.recorded" and full:
        label = payload.get("final_label")
        if not isinstance(label, str):
            return {"broken_at": seq, "reason": "payload"}
    if kind in STORE_STATES:
        version_id = decision_id.partition(":")[2]
        row = stored.get(version_id)
        if kind == "store_version.created" and (
            row is None or payload.get("version_sha256") != store_version_sha256(row)
        ):
            return {"broken_at": seq, "reason": "store"}
        states[version_id] = STORE_STATES[kind]
    if not _attributed(event, payload, owners, subjects):
        return {"broken_at": seq, "reason": "organization"}
    return None


# An event's columns that are hashed, and the link's own: each is text (`_chain_break`).
_EVENT_TEXTS = ("decision_id", "event", "payload", "created_at", "prev_hash", "hash")
# The kinds whose payload a verification reads, besides one that names an organization.
_READ_KINDS = ("decision.created", "review.resolved", *STORE_STATES)


def _reads_payload(kind: str, full: bool) -> bool:
    """Whether `_chain_break` reads a `kind` event's payload (a full verification also reads
    each `outcome.recorded`)."""
    return kind in _READ_KINDS or (full and kind == "outcome.recorded")


def _reviewed(payload: Mapping[str, Any]) -> tuple[Any, Any, Any] | None:
    """What a `review.resolved` chained of its decision's row: the final label, whether it
    overrode the recommendation (None for an abstention, which made none) and the reviewer;
    None for a payload that does not hold them as `resolve_review` writes them."""
    label, override, reviewer = (payload.get(key) for key in _REVIEW_CHAINED)
    if not isinstance(label, str) or not isinstance(reviewer, str):
        return None
    if override is not None and not isinstance(override, bool):
        return None
    return label, override, reviewer


def _review_as_chained(row: Mapping[str, Any], reviewed: tuple[Any, Any, Any]) -> bool:
    """Whether a reviewed decision's row is resolved by the review its `review.resolved`
    chained (`_reviewed`): statistics and training labels read the row's label, override and
    reviewer, never the event, so a label rewritten past the store breaks `verify` there.

    Its `resolved_at` must be a time (`_is_instant`), and no more: it is the engine's clock
    (`resolve_review`), which nothing chains, while the event's own time is the database's
    (`clock.chain_timestamp`). The two differ by the skew between the engine's host and
    Postgres, and by any `clock.override`, so no bound between them holds for every genuine
    review; a forged review time that is a time goes unnoticed (threat model, T1)."""
    label, override, reviewer = reviewed
    return (
        row["review_status"] == "resolved"
        and _is_instant(row["resolved_at"])
        and row["final_label"] == label
        and row["human_override"] == (None if override is None else int(override))
        and row["reviewer"] == reviewer
    )


# Maximum decision, workflow parent or sealed note references per query.
_VERIFY_BATCH = 500
# A decision row's columns that never change once written, each as its chained record holds it
# (`_row_as_chained`): what lists, the review queue and statistics read instead of the record.
_DECISION_CHAINED = (
    "id", "created_at", "agent_id", "agent_version", "outcome", "recommendation", "priority",
)  # fmt: skip
# A decision row's measures, which the monitor and statistics read: each as its chained record
# holds it, rounded as the record rounds it (`_measured_as_chained`).
_DECISION_MEASURED = ("confidence", "latency_ms", "cost_usd", "refused", "provider_errors")
# The places `to_dict` rounds a measure to in the record (`core/decision.py`).
_ROUNDED = {"confidence": 6, "latency_ms": 3}
# What a review's `review.resolved` chains of its row (`_reviewed`).
_REVIEW_CHAINED = ("final_label", "human_override", "reviewer")
# A decision row's columns a review or an outcome sets, each against its chained event
# (`_review_as_chained`, `_unsettled`); `resolved_at` is not chained, only whether it is a time.
_DECISION_REVIEWED = (*_REVIEW_CHAINED, "resolved_at", "observed_label")
# The mark-3 workflow-run columns on `decisions` (`_workflow_run_as_chained`, ADR-0030).
_WORKFLOW_RUN_COLUMNS = ("workflow_run_id", "after_ids", "agent_digest", "held_from")
# The events that make a decision and settle its review (`_unsettled`): only a reviewer's, as an
# outcome waits for a pending review (`record_outcome`).
_DECISION_STATES = ("decision.created", "review.resolved")


def _bindable(db: _Session, name: str) -> bool:
    """A malformed reference in JSON cannot match a stored text identifier."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return db.kind == "sqlite" or "\0" not in name


def _batches(names: list[str]) -> Iterator[tuple[str, tuple[str, ...]]]:
    for at in range(0, len(names), _VERIFY_BATCH):
        group = tuple(names[at : at + _VERIFY_BATCH])
        yield ", ".join("?" for _ in group), group


def _parents(db: _Session, names: set[str], rows: dict[str, dict[str, Any]]) -> None:
    """Only the link columns are needed for a parent from outside this page."""
    for marks, batch in _batches(sorted(names - rows.keys())):
        for row in db.all(
            "SELECT id, agent_id, org, workflow_run_id, held_from "
            f"FROM decisions WHERE id IN ({marks})",
            batch,
        ):
            rows[row["id"]] = row


def _per_subject(
    db: _Session, marks: str, width: int, aggregates: str, *, earlier: bool = False
) -> str:
    """One batch request using the existing decision and sequence index.

    On a fresh Postgres catalog, a large IN list can cause one table
    scan per batch. A correlated aggregate gives each subject its own
    bounded lookup in the same request. SQLite benefits from an explicit
    index even with statistics when many links share the page.
    """
    bound = " AND seq < ?" if earlier else ""
    if db.kind == "postgres":
        values = ", ".join("(?::text)" for _ in range(width))
        return (
            f"SELECT wanted.decision_id, counts.* FROM (VALUES {values}) AS wanted(decision_id) "
            f"CROSS JOIN LATERAL (SELECT {aggregates} FROM audit_events "
            f"WHERE decision_id=wanted.decision_id{bound}) AS counts"
        )
    return (
        f"SELECT decision_id, {aggregates} FROM audit_events INDEXED BY audit_events_decision "
        f"WHERE decision_id IN ({marks}){bound} GROUP BY decision_id"
    )


def _earlier(db: _Session, names: set[str], before: int) -> dict[str, int]:
    """Full walks require a creation earlier in chain order, even on the same page.

    The caller adds the current page's creations as it validates them. Keep
    event kinds inside aggregates so the index by subject and sequence serves
    every batch instead of scanning all events of a given kind.
    """
    earlier = {}
    for marks, batch in _batches(sorted(names)):
        statement = _per_subject(
            db,
            marks,
            len(batch),
            "MIN(CASE WHEN event='decision.created' THEN seq END) AS first_seq",
            earlier=True,
        )
        found = db.all(statement, (*batch, before))
        for row in found:
            if row["first_seq"] is not None:
                earlier[row["decision_id"]] = row["first_seq"]
    return earlier


def _note_pages(
    db: _Session, first: int | None, top: int | None
) -> Iterator[tuple[list[tuple[dict[str, Any], Any]], dict[str, dict[str, Any]]]]:
    """Read note events in sequence order, each with only its batch of stored notes."""
    if top is None:
        return
    contains = "instr" if db.kind == "sqlite" else "strpos"
    bound, values = _chain_bound(first, top)
    while True:
        events = db.all(
            "SELECT seq, decision_id, event, payload FROM audit_events "
            f"WHERE {bound} AND (event='note.erased' OR {contains}(payload, ?) > 0) "
            "ORDER BY seq LIMIT ?",
            (*values, '"note_ref":', _VERIFY_BATCH),
        )
        payloads = [(event, _parsed(event["payload"])) for event in events]
        ids = set()
        for _, payload in payloads:
            ref = payload.get("note_ref") if isinstance(payload, dict) else None
            if isinstance(ref, Mapping):
                name = str(ref.get("id"))
                if _bindable(db, name):
                    ids.add(name)
        kept = {
            note["id"]: note
            for marks, batch in _batches(sorted(ids))
            for note in db.all(
                f"SELECT id, decision_id, event, sealed FROM notes WHERE id IN ({marks})", batch
            )
        }
        yield payloads, kept
        del payloads, kept
        if len(events) < _VERIFY_BATCH:
            return
        bound, values = "seq > ? AND seq <= ?", (int(events[-1]["seq"]), top)


def _load_decisions(
    db: _Session,
    columns: str,
    ids: list[str],
    records: dict[str, Any],
    digests: dict[str, str | None],
    rows_of: dict[str, dict[str, Any]],
    owners: dict[str, str],
) -> None:
    """Batch-load `ids` into `records`, `digests`, `rows_of` and `owners` (`_VERIFY_BATCH` per
    statement)."""
    for marks, batch in _batches(ids):
        for row in db.all(f"SELECT {columns} FROM decisions WHERE id IN ({marks})", batch):
            records[row["id"]] = _kept(row["record"])
            digests[row["id"]] = _record_sha(row["record"])
            rows_of[row["id"]] = row
            owners[row["id"]] = row["org"]


def _after_ids(record: Any) -> list[str]:
    """The decision ids a decision record names in `workflow_run.after`, if any."""
    if not isinstance(record, Mapping):
        return []
    workflow_run = record.get("workflow_run")
    if not isinstance(workflow_run, Mapping):
        return []
    after = workflow_run.get("after")
    if not isinstance(after, list):
        return []
    return [item for item in after if isinstance(item, str)]


def _workflow_run_as_chained(
    row: Mapping[str, Any],
    record: Any,
    rows_of: Mapping[str, Mapping[str, Any]],
    created: Mapping[str, int] | None,
) -> bool:
    """Whether a decision row's workflow-run columns (`_WORKFLOW_RUN_COLUMNS`) and link targets
    match its chained record (ADR-0030): `agent_digest` is the record's digest, or NULL only on
    rows without `workflow_run` or `shadow` (made before 0.3.0); `workflow_run_id` and `after_ids`
    are NULL exactly where the record has no `workflow_run`; `held_from` is NULL exactly where the
    record has no `shadow`; every id in `after` names a decision of the same organization, agent,
    workflow run and shadow-ness (never itself), and in a full verification (`created` given) one
    whose `decision.created` came earlier in the chain (`seq`), never judged by `created_at`."""
    if not isinstance(record, Mapping):
        return False
    agent = record.get("agent")
    digest = agent.get("digest") if isinstance(agent, Mapping) else None
    must_have_digest = record.get("workflow_run") is not None or record.get("shadow") is not None
    if row["agent_digest"] is None:
        if must_have_digest:
            return False
    elif row["agent_digest"] != digest:
        return False
    shadow = record.get("shadow")
    if shadow is None:
        if row["held_from"] is not None:
            return False
    else:
        if not isinstance(shadow, Mapping) or not isinstance(shadow.get("held_from"), str):
            return False
        if row["held_from"] != shadow["held_from"]:
            return False
    workflow_run = record.get("workflow_run")
    if workflow_run is None:
        return row["workflow_run_id"] is None and row["after_ids"] is None
    if not isinstance(workflow_run, Mapping):
        return False
    run_id = workflow_run.get("id")
    after = workflow_run.get("after")
    if not isinstance(run_id, str) or not isinstance(after, list) or not after:
        return False
    if not all(isinstance(parent_id, str) for parent_id in after):
        return False
    if row["workflow_run_id"] != run_id or not isinstance(row["after_ids"], str):
        return False
    if _parsed(row["after_ids"]) != after:
        return False
    for parent_id in after:
        if parent_id == row["id"]:
            return False
        parent = rows_of.get(parent_id)
        if parent is None:
            return False
        if parent["org"] != row["org"] or parent["agent_id"] != row["agent_id"]:
            return False
        if (parent["workflow_run_id"] or parent["id"]) != run_id:
            return False
        if (parent["held_from"] is not None) != (row["held_from"] is not None):
            return False
        if created is not None and parent_id not in created:
            return False
    return True


def _kept(text: Any) -> Any:
    """A decision's record for the chain's checks of its row, without what only the store reads
    (`STORE_ONLY`: its hash, `_record_sha`, accounts for those); None for one that is not JSON
    text, which no `decision.created` accounts for. A record this interpreter's parser cannot
    read whole (nested deeper than it reads: kept by another, before inputs were bounded in
    depth) is read down to the bound."""
    if not isinstance(text, str):
        return None
    try:
        record = json.loads(text)
    except ValueError:
        return None
    except RecursionError:
        try:
            record = loads(text, MAX_DEPTH + 1)
        except ValueError:  # deep and malformed past the bound
            return None
    if isinstance(record, dict):
        for key in STORE_ONLY:
            record.pop(key, None)
    return record


def _record_sha(text: Any) -> str | None:
    """The hash of a decision's record as it was kept, the text whole: what its
    `decision.created` chained, since the store keeps the canonical text it hashed (`record`).
    None for what is not text, or not text the store writes (a lone surrogate has no UTF-8)."""
    if not isinstance(text, str):
        return None
    try:
        return hashlib.sha256(text.encode()).hexdigest()
    except UnicodeEncodeError:
        return None


def _row_as_chained(row: Mapping[str, Any], record: Any) -> bool:
    """Whether a decision row's unchanging columns (`_DECISION_CHAINED`) are its chained
    record's: a row whose outcome, priority or agent was changed past the store (an escalated
    decision made to look automated, say) breaks `verify` at its `decision.created`."""
    if not isinstance(record, Mapping):
        return False
    found = record.get("agent")
    agent: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
    chained = {
        "id": record.get("id"),
        "created_at": record.get("created_at"),
        "agent_id": agent.get("id"),
        "agent_version": agent.get("version"),
        "outcome": record.get("outcome"),
        "recommendation": record.get("recommendation"),
        "priority": record.get("priority"),
    }
    return all(row[column] == chained[column] for column in _DECISION_CHAINED) and (
        _measured_as_chained(row, record)
    )


def _measured_as_chained(row: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    """Whether a decision row's measures (`_DECISION_MEASURED`) are its chained record's: the
    confidence and the latency as the record rounds them (`_ROUNDED`), the cost as it is, the
    refusal as the record's reasons say it (`_refused`), and the provider errors counted."""
    for column, places in _ROUNDED.items():
        if not _same_rounded(row[column], record.get(column), places):
            return False
    errors = record.get("errors")
    return (
        _same_number(row["cost_usd"], record.get("cost_usd"))
        and _is_count(row["refused"])
        and row["refused"] == int(_refused(record.get("reasons")))
        and isinstance(errors, Mapping)
        and _is_count(row["provider_errors"])
        and row["provider_errors"] == len(errors)
    )


def _refused(reasons: Any) -> bool:
    """Whether a record's reasons say its input was refused (`decide`: each such reason begins
    with `REJECTED`, and only those)."""
    from mendari.core.decision import REJECTED  # here: decision's imports load this module

    return isinstance(reasons, list) and any(
        isinstance(reason, str) and reason.startswith(REJECTED) for reason in reasons
    )


def _is_count(value: Any) -> bool:
    return type(value) is int


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_nan(value: Any) -> bool:
    """Whether `value` is a NaN: only a float is (an integer, however large, never is, and is
    never converted to one: a record's `10**400` has no float)."""
    return isinstance(value, float) and math.isnan(value)


def _same_number(stored: Any, chained: Any) -> bool:
    """Whether a stored measure is the chained one: both None, or the same number (a NaN,
    which SQLite keeps as NULL, as either). Numbers compare exactly, an integer too large for a
    float included, so no number makes this raise."""
    if _is_nan(chained):
        return stored is None or _is_nan(stored)
    if chained is None or stored is None:
        return stored is chained
    return _is_number(stored) and _is_number(chained) and stored == chained


def _same_rounded(stored: Any, chained: Any, places: int) -> bool:
    """`_same_number` for a measure the record keeps rounded to `places`: the row keeps it
    whole, so it must round to the record's (an integer is already whole)."""
    if isinstance(stored, float) and math.isfinite(stored):
        stored = round(stored, places)
    return _same_number(stored, chained)


def _is_instant(value: Any) -> bool:
    """Whether `value` is a time as the engine writes one: ISO-8601 text with an offset."""
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def _settlement(db: _Session, names: list[str]) -> dict[str, dict[str, Any]]:
    """The first creation, presence of a review, and only the last outcome's payload."""
    found = {}
    for marks, batch in _batches(names):
        grouped = _per_subject(
            db,
            marks,
            len(batch),
            "MIN(CASE WHEN event='decision.created' THEN seq END) AS created, "
            "MAX(CASE WHEN event='review.resolved' THEN seq END) AS reviewed, "
            "MAX(CASE WHEN event='outcome.recorded' THEN seq END) AS outcome_seq",
        )
        statements = db.all(
            "SELECT s.decision_id, s.created, s.reviewed, "
            "(SELECT payload FROM audit_events WHERE seq=s.outcome_seq) AS payload "
            f"FROM ({grouped}) s",
            batch,
        )
        for row in statements:
            found[row["decision_id"]] = row
    return found


def _unsettled(db: _Session) -> dict[str, Any] | None:
    """Compare decision rows with their already verified events in the same snapshot.

    The earliest inconsistent creation wins over any count of unchained rows,
    regardless of the order in which the index returns them. SQLite permits
    NULL in a text primary key. Use its rowid to visit even those rows and
    preserve the previous one-entry-per-id count.
    """
    position = "rowid" if db.kind == "sqlite" else "id"
    columns = ", ".join(("id", "outcome", "review_status", *_DECISION_REVIEWED))
    if db.kind == "sqlite":
        columns += ", typeof(id) AS id_type"
    where = ""
    bound: tuple[Any, ...] = ()
    first_broken: int | None = None
    unchained = 0
    missing_id = False
    while True:
        rows = db.all(
            f"SELECT {columns}, {position} AS position FROM decisions "
            f"{where} ORDER BY {position} LIMIT ?",
            (*bound, _VERIFY_BATCH),
        )
        evidence = _settlement(db, [row["id"] for row in rows if isinstance(row["id"], str)])
        # SQLite's byte-preserving reader gives the same Python ID to
        # malformed TEXT and the matching BLOB. Count just the BLOB, as
        # the former dictionary did. Ordinary rows need no extra query.
        aliases: set[bytes] = set()
        exceptional = [
            row["id"]
            for row in rows
            if isinstance(row["id"], bytes) and row.get("id_type") == "text"
        ]
        if exceptional:
            marks = ", ".join("?" for _ in exceptional)
            aliases = {
                match["id"]
                for match in db.all(
                    f"SELECT id FROM decisions WHERE id IN ({marks}) AND typeof(id)='blob'",
                    tuple(exceptional),
                )
            }
        for row in rows:
            proof = evidence.get(row["id"])
            if proof is None or proof["created"] is None:
                if row["id"] is None:
                    missing_id = True
                elif not aliases or row.get("id_type") != "text" or row["id"] not in aliases:
                    unchained += 1
                continue
            # Every outcome payload, including a superseded label, has already
            # been checked at its original position by _chain_break.
            payload = proof["payload"]
            label = None if payload is None else _parsed(payload)["final_label"]
            if not _settled_as_chained(row, proof["reviewed"] is not None, label):
                at = int(proof["created"])
                first_broken = at if first_broken is None else min(first_broken, at)
        if len(rows) < _VERIFY_BATCH:
            break
        where, bound = f"WHERE {position} > ?", (rows[-1]["position"],)
    if first_broken is not None:
        return {"broken_at": first_broken}
    unchained += int(missing_id)
    return {"unchained": unchained} if unchained else None


def _settled_as_chained(row: Mapping[str, Any], reviewed: bool, observed: str | None) -> bool:
    """Whether a chained decision's review and outcome columns are what its events say:
    `resolved` with a chained review (whose columns `_review_as_chained` checked at its event),
    else `pending` if it awaits review and `not_required` if not, with no reviewer's label,
    override, reviewer or time; and the outcome label its latest `outcome.recorded` chained,
    or none without one."""
    if row["observed_label"] != observed:
        return False
    if reviewed:
        return row["review_status"] == "resolved"
    waits = "pending" if row["outcome"] in _REVIEWABLE else "not_required"
    return row["review_status"] == waits and all(
        row[column] is None for column in (*_REVIEW_CHAINED, "resolved_at")
    )


def _at(checkpoint: Mapping[str, Any]) -> dict[str, Any]:
    """A checkpoint's place in the chain: its event's `seq` and `hash`."""
    return {"seq": checkpoint["seq"], "hash": checkpoint["hash"]}


def _names_a_place(checkpoint: Mapping[str, Any]) -> bool:
    """Whether a checkpoint row names a place in the chain: an integer `seq` and a text `hash`
    (SQLite keeps whatever is written in either)."""
    return type(checkpoint["seq"]) is int and isinstance(checkpoint["hash"], str)


def _checkpoints(db: _Session) -> list[dict[str, Any]]:
    """The recorded checkpoints, oldest first."""
    return db.all("SELECT seq, hash, created_at FROM audit_checkpoints ORDER BY seq")


def _keep_statement(db: _Session, statement: dict[str, Any], seq: int) -> Any:
    """Keep `statement` as its day's (LP-21k), in an unchained transaction alone with the day
    (ADR-0038, point 5; notes/plans/e3-completion.md, batch 3c), in three steps (section 2.5):
    the day's row inserted where the day has none (`ON CONFLICT (day) DO NOTHING`), then read
    locked (`FOR UPDATE` on Postgres, waited for the lock's bound: alone with the day, no other
    session of this release holds it, and 0.4.1's, under the chain's lock, ends without waiting
    for anything; SQLite's transaction holds the database already), then its statement replaced
    where it was signed that day with another key (the key was rotated since, or two signers
    kept the day one after the other: the one that runs second keeps it), sent with the
    `COMMIT`. What the day's row holds after it."""
    day, kept = statement["date"], _canonical(statement)
    db.all(
        "INSERT INTO checkpoint_statements (day, seq, statement) VALUES (?, ?, ?) "
        "ON CONFLICT (day) DO NOTHING",
        (day, seq, kept),
    )
    locked = " FOR UPDATE" if db.kind == "postgres" else ""
    row = db.one(f"SELECT statement FROM checkpoint_statements WHERE day = ?{locked}", (day,))
    stored = None if row is None else json.loads(row["statement"])
    if not isinstance(stored, dict) or stored.get("key_id") == statement["key_id"]:
        db.commit_with([], "")
        return stored
    update = Update("checkpoint_statements", ("day",), ("seq", "statement"), ((day, seq, kept),))
    db.commit_with([update], "")
    return statement
