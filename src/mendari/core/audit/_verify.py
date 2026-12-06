# SPDX-License-Identifier: Apache-2.0
"""Verification and checkpoints: recomputing the chain and checking the rows it accounts for
(`verify`), and recording its head, signed or not, for later verifications to start from."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections import Counter
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from mendari.core import clock
from mendari.core.audit._base import _canonical, _now, _record, _sha
from mendari.core.audit._chain import _chain_hash
from mendari.core.audit._notes import _commitment, _Notes
from mendari.core.audit._schema import (
    _REVIEWABLE,
    _WRITTEN_COMMITTED,
    ADMINISTRATIVE_KINDS,
    DECISION_KINDS,
    GENESIS,
    KNOWN,
    STORE_STATES,
    STORE_VERSION_COLUMNS,
    SUBJECT_TABLES,
)
from mendari.core.db import Session as _Session
from mendari.core.phi import token_key
from mendari.errors import MendariError, Unavailable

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
    event: Mapping[str, Any], owners: Mapping[str, str], subjects: Mapping[str, Any]
) -> bool:
    """Whether an event names its row's organization, if it names one (`verify`). By kind: on a
    decision, the decision's (`owners`); an administrative kind, its subject's, which must be
    there. The deployment's kinds, a person's (`PERSON_KINDS`) and kinds a later release added
    have no row to check, so a rollback never fails on them."""
    payload = json.loads(event["payload"])
    if not isinstance(payload, dict) or "org" not in payload:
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
        must be its chained record's, and a full verification also requires every decision row
        to have its `decision.created` and every decision taken off the review queue to have a
        chained review or outcome (`_row_as_chained`, `_unsettled`): `reason: "decision"`. With
        `notes` (`mendari audit verify
        --notes`), also each kept note against the commitment its event chained: a note
        changed, moved to another decision, or missing without a chained `note.erased` breaks
        verification at that event (`_check_notes`).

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
            with self._db.session(exclusive=True) as db:
                db.all(
                    "INSERT INTO checkpoint_statements (day, seq, statement) VALUES (?, ?, ?) "
                    "ON CONFLICT (day) DO NOTHING",
                    (statement["date"], last["seq"], _canonical(statement)),
                )
                row = db.one(
                    "SELECT statement FROM checkpoint_statements WHERE day = ?",
                    (statement["date"],),
                )
                stored = None if row is None else json.loads(row["statement"])
                if isinstance(stored, dict) and stored.get("key_id") != statement["key_id"]:
                    # Signed earlier today with another key (the key was rotated since): this
                    # key's statement for the day replaces it.
                    db.all(
                        "UPDATE checkpoint_statements SET seq = ?, statement = ? WHERE day = ?",
                        (last["seq"], _canonical(statement), statement["date"]),
                    )
                    stored = statement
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
        with self._db.snapshot(long=True) as db:
            recorded = _checkpoints(db)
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
            columns = f"{', '.join(_DECISION_CHAINED)}, review_status, record, org{extra}"
            # From a checkpoint, only the decisions the events read name (page by page, below).
            decided = db.all(f"SELECT {columns} FROM decisions") if start is None else []
            records = {row["id"]: _kept(row["record"]) for row in decided}
            rows_of = {row["id"]: row for row in decided}
            owners = {row["id"]: row["org"] for row in decided}
            subjects = _subject_orgs(db)
            kept = db.all("SELECT id, decision_id, event, sealed FROM notes") if notes else []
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
            # Each decision's events that make or settle it (`_DECISION_STATES`), and the `seq`
            # of its `decision.created`, for the rows' own check after the chain's.
            settled: dict[str, set[str]] = {}
            created_at_seq: dict[str, int] = {}
            # Kept for the checks after the chain's, and only what they read: the events with a
            # note and the erasures (`_check_notes`).
            noted: list[dict[str, Any]] = []
            seen_head = False
            last: dict[str, Any] | None = None
            for page in _chain_pages(db, first, top):
                if start is not None and last is None:
                    opening = page[0]
                    if opening["seq"] != start["seq"] or opening["hash"] != start["hash"]:
                        cut = {"ok": False, "events": 0, "broken_at": start["seq"]}
                        return {**cut, "reason": "checkpoint"}, None
                    prev, page = start["hash"], page[1:]
                    last = {"seq": start["seq"], "hash": start["hash"]}
                if start is not None:
                    named = sorted({str(event["decision_id"]) for event in page} - rows_of.keys())
                    _load_decisions(db, columns, named, records, rows_of, owners)
                    if has_runs:
                        parents = sorted(
                            {
                                parent_id
                                for event in page
                                if event["event"] == "decision.created"
                                for parent_id in _after_ids(records.get(str(event["decision_id"])))
                            }
                            - rows_of.keys()
                        )
                        _load_decisions(db, columns, parents, records, rows_of, owners)
                for event in page:
                    breaks = _chain_break(
                        event,
                        prev,
                        expected,
                        records,
                        rows_of,
                        stored,
                        states,
                        owners,
                        subjects,
                        has_runs=has_runs,
                        created=created_at_seq if start is None else None,
                    )
                    if breaks is not None:
                        return {"ok": False, "events": total, **breaks}, None
                    kind = str(event["event"])
                    if kind in _DECISION_STATES:
                        settled.setdefault(str(event["decision_id"]), set()).add(kind)
                        if kind == "decision.created":
                            created_at_seq.setdefault(str(event["decision_id"]), int(event["seq"]))
                    if notes and (kind == "note.erased" or '"note_ref":' in event["payload"]):
                        noted.append(event)
                    if graded_rounds is not None and kind in _WRITTEN_COMMITTED:
                        of_written.append(event)
                    seen_head = seen_head or event["hash"] == head
                    prev = event["hash"]
                    last = {"seq": event["seq"], "hash": event["hash"]}
            if start is not None and last is None:  # the checkpoint's event is gone
                cut = {"ok": False, "events": 0, "broken_at": start["seq"]}
                return {**cut, "reason": "checkpoint"}, None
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
            found = _unsettled(rows_of, settled, created_at_seq)
            if found is not None:
                return {"ok": False, "events": total, **found, "reason": "decision"}, None
        since = {} if start is None else {"checkpoint": start}
        checked: dict[str, Any] = {}
        if graded_rounds is not None and (of_written or any(graded_rounds[:2])):
            from mendari.core.written import check_stored  # imports this module

            broken, counts = check_stored(of_written, *graded_rounds)
            if broken is not None:
                failed = {"ok": False, "events": total, "reason": "written", "written": counts}
                return ({**failed, "broken_at": broken} if broken else failed), None
            checked["written"] = counts
        if notes:
            broken, counts, unopenable = self._check_notes(noted, {row["id"]: row for row in kept})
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
        self, events: list[dict[str, Any]], kept: Mapping[str, Mapping[str, Any]]
    ) -> tuple[int | None, dict[str, int], dict[str, int]]:
        """The `seq` of the first event whose note does not match its commitment (or None); how
        many notes were checked, found erased, or left unchecked (sealed, and this deployment not
        in mode `encrypt`); and, by the key each names, the notes no key of this deployment's
        ring opens. A note that fails under a key the ring has, by the id it names, was altered:
        that breaks verification."""
        counts = {"checked": 0, "erased": 0, "unchecked": 0}
        unopenable: Counter[str] = Counter()
        with self._db.session(exclusive=False) as db:
            known = {
                str(row["name"])[len(KNOWN) :]
                for row in db.all("SELECT name FROM settings WHERE name LIKE ?", (KNOWN + "%",))
            }
        missing = known - self.phi.ring_ids  # keys this database held that this ring lacks
        payloads = [(event, json.loads(event["payload"])) for event in events]
        erased = {p.get("note_id") for e, p in payloads if e["event"] == "note.erased"}
        for event, payload in payloads:
            ref = payload.get("note_ref") if isinstance(payload, dict) else None
            if not isinstance(ref, Mapping):
                continue
            row = kept.get(str(ref.get("id")))
            if row is None or (row["decision_id"], row["event"]) != (
                event["decision_id"],
                event["event"],
            ):
                return event["seq"], counts, dict(unopenable)
            if row["sealed"] is None:
                if ref["id"] not in erased:
                    return event["seq"], counts, dict(unopenable)
                counts["erased"] += 1
                continue
            try:
                body = self._note_body(row)
            except Unavailable:
                raise
            except MendariError:
                # Unopenable only for want of a key this database held; anything else, a forged
                # key id included, was altered.
                named = token_key(str(row["sealed"]))
                if named not in missing:
                    return event["seq"], counts, dict(unopenable)
                unopenable[named] += 1
                continue
            if body is None:
                counts["unchecked"] += 1
                continue
            try:
                salt = base64.b64decode(str(body.get("salt", "")), validate=True)
            except (binascii.Error, ValueError):
                return event["seq"], counts, dict(unopenable)
            if _commitment(salt, str(body.get("text"))) != ref.get("sha256"):
                return event["seq"], counts, dict(unopenable)
            counts["checked"] += 1
        return None, counts, dict(unopenable)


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
    rows_of: Mapping[str, Any],
    stored: Mapping[str, Any],
    states: dict[str, str],
    owners: Mapping[str, str],
    subjects: Mapping[str, Any],
    *,
    has_runs: bool = False,
    created: Mapping[str, int] | None = None,
) -> dict[str, Any] | None:
    """Where `event`, following `prev`, breaks the chain (`broken_at`, with a `reason` but for
    its hash's own), or None. `expected` loses its checkpoint and `states` takes its state."""
    chained = _chain_hash(
        prev, event["decision_id"], event["event"], event["payload"], event["created_at"]
    )
    if event["prev_hash"] != prev or event["hash"] != chained:
        return {"broken_at": event["seq"]}
    if expected.pop(event["seq"], event["hash"]) != event["hash"]:
        return {"broken_at": event["seq"], "reason": "checkpoint"}
    if event["event"] == "decision.created":
        record = records.get(event["decision_id"])
        if record is None or json.loads(event["payload"])["record_sha256"] != _kept_sha(record):
            return {"broken_at": event["seq"]}
        row = rows_of[event["decision_id"]]
        if not _row_as_chained(row, record):
            return {"broken_at": event["seq"], "reason": "decision"}
        if has_runs and not _workflow_run_as_chained(row, record, rows_of, created):
            return {"broken_at": event["seq"], "reason": "decision"}
    if event["event"] in STORE_STATES:
        version_id = str(event["decision_id"]).partition(":")[2]
        row = stored.get(version_id)
        if event["event"] == "store_version.created" and (
            row is None
            or json.loads(event["payload"]).get("version_sha256") != store_version_sha256(row)
        ):
            return {"broken_at": event["seq"], "reason": "store"}
        states[version_id] = STORE_STATES[event["event"]]
    if '"org":' in event["payload"] and not _attributed(event, owners, subjects):
        return {"broken_at": event["seq"], "reason": "organization"}
    return None


# Decisions a verification from a checkpoint reads per query (`_verify`).
_VERIFY_BATCH = 500
# A decision row's columns that never change once written, each as its chained record holds it
# (`_row_as_chained`): what lists, the review queue and statistics read instead of the record.
_DECISION_CHAINED = (
    "id", "created_at", "agent_id", "agent_version", "outcome", "recommendation", "priority",
)  # fmt: skip
# The mark-3 workflow-run columns on `decisions` (`_workflow_run_as_chained`, ADR-0030).
_WORKFLOW_RUN_COLUMNS = ("workflow_run_id", "after_ids", "agent_digest", "held_from")
# The events that make a decision and settle its review (`_unsettled`): only a reviewer's, as an
# outcome waits for a pending review (`record_outcome`).
_DECISION_STATES = ("decision.created", "review.resolved")


def _load_decisions(
    db: _Session,
    columns: str,
    ids: list[str],
    records: dict[str, Any],
    rows_of: dict[str, dict[str, Any]],
    owners: dict[str, str],
) -> None:
    """Batch-load `ids` into `records`, `rows_of` and `owners` (`_VERIFY_BATCH` per statement)."""
    for at in range(0, len(ids), _VERIFY_BATCH):
        batch = ids[at : at + _VERIFY_BATCH]
        marks = ", ".join("?" for _ in batch)
        for row in db.all(f"SELECT {columns} FROM decisions WHERE id IN ({marks})", tuple(batch)):
            records[row["id"]] = _kept(row["record"])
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
    try:
        stored_after = json.loads(row["after_ids"])
    except ValueError:
        return False
    if stored_after != after:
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


class _ReadAsText(dict[str, Any]):
    """A decision's record this interpreter's parser cannot read whole (nested deeper than it
    reads: kept by another, before inputs were bounded in depth), read down to the bound, with
    the hash of its text. What `record` writes is the canonical form its hash is taken of, so
    the text's hash is the record's, and a changed row still fails."""

    kept_sha256 = ""


def _kept(text: str) -> Any:
    """A decision's record for the chain's check: whole, as its hash is of all that was kept."""
    try:
        return json.loads(text)
    except RecursionError:
        cut = _ReadAsText(_record(text))
        cut.kept_sha256 = hashlib.sha256(text.encode()).hexdigest()
        return cut


def _kept_sha(record: Any) -> str:
    return record.kept_sha256 if isinstance(record, _ReadAsText) else _sha(record)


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
    return all(row[column] == chained[column] for column in _DECISION_CHAINED)


def _unsettled(
    rows: Mapping[str, Mapping[str, Any]],
    settled: Mapping[str, set[str]],
    created: Mapping[str, int],
) -> dict[str, Any] | None:
    """What a full `verify` finds wrong with the decision rows themselves (None: nothing): a
    decision that awaits review (HUMAN_REVIEW or ABSTAIN) taken off the queue with no chained
    review (`broken_at` its `decision.created`, the earliest such), or rows that no
    `decision.created` chained (`unchained`, how many: a decision added past the store). Each
    row's events are those read (`settled`), of the same snapshot as the rows, so a decision
    made or resolved beside the verification is not read at all."""
    unchained = 0
    dropped: list[int] = []
    for decision_id, row in rows.items():
        events = settled.get(decision_id, set())
        if "decision.created" not in events:
            unchained += 1
            continue
        if (
            row["outcome"] in _REVIEWABLE
            and row["review_status"] != "pending"
            and "review.resolved" not in events
            and decision_id in created
        ):
            dropped.append(created[decision_id])
    if dropped:
        return {"broken_at": min(dropped)}
    return {"unchained": unchained} if unchained else None


def _at(checkpoint: Mapping[str, Any]) -> dict[str, Any]:
    """A checkpoint's place in the chain: its event's `seq` and `hash`."""
    return {"seq": checkpoint["seq"], "hash": checkpoint["hash"]}


def _checkpoints(db: _Session) -> list[dict[str, Any]]:
    """The recorded checkpoints, oldest first."""
    return db.all("SELECT seq, hash, created_at FROM audit_checkpoints ORDER BY seq")
