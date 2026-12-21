# SPDX-License-Identifier: Apache-2.0
"""Decisions: keeping one with its chained digest (`record`), reading one or a page of them
with their events, opening what was kept of their inputs (`reveal_inputs`), and the
searches of `core/query.py`."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

from mendari import log_format
from mendari.core import actions, clock, idempotency, telemetry, tenancy
from mendari.core import ids as engine_ids
from mendari.core.audit._base import _canonical, _instant, _now, _record, _scope, _sha_of_canonical
from mendari.core.audit._chain import _chainable, _hashed, _held
from mendari.core.audit._replay import _Replays
from mendari.core.audit._schema import (
    _APPEND_BATCH,
    _PRIORITY_ORDER,
    _REVIEWABLE,
    ENGINE_SCHEMA,
    HASH_EPOCH,
    KEYS_CHAIN,
    NO_BASIS,
    RECORD_FORMAT,
    RESULT_EVENTS,
    TEXT_HELD,
    TEXT_RESOLVED,
)
from mendari.core.audit._usage import usage_rows
from mendari.core.audit._write import (
    DECISION_COLUMNS,
    Answering,
    Prepared,
    RecordAttempt,
    Stops,
    StopsMoved,
    Written,
    inserts,
    opening_read,
    stop_reads,
)
from mendari.core.db import (
    GUARD,
    Read,
    Write,
    WriteAttempt,
    chain_head,
    head_of,
    keep_head,
    read_back,
    repeatable,
    unique_violation,
    wrote,
)
from mendari.core.db import Session as _Session
from mendari.core.nesting import NOT_SHOWN, TOO_DEEP, shown, too_deep
from mendari.core.phi import key_id
from mendari.core.query import Atom, Page, Query, Within
from mendari.errors import InputRefused, MendariError, PartlyDone, StoreBusy, Unavailable

if TYPE_CHECKING:
    from mendari.core.decision import DecisionResult
    from mendari.core.replay_capture import Kept


class _Decisions(_Replays):
    @staticmethod
    def input_read_batches(decision_ids: Sequence[str]) -> Iterator[list[str]]:
        """The unit of commit, also the largest unit a caller may retry."""
        ids = list(dict.fromkeys(str(decision_id) for decision_id in decision_ids))
        for start in range(0, len(ids), _APPEND_BATCH):
            yield ids[start : start + _APPEND_BATCH]

    def chain_input_reads(
        self,
        org: str,
        decision_ids: Sequence[str],
        *,
        reader: str,
        _attempt: WriteAttempt | None = None,
    ) -> int:
        """One `input.read` by `reader` for each of `org`'s decisions whose input a run of a
        sealed copy opened: a version decided over the improvement dataset (LP-20i), whose cases
        are those decisions' inputs. What the version decides of each is a function of its input
        that the version's author chose, so the run is a read of every input, chained as one
        (I2) with the payload a read of the decision's own input has. A decision of another
        organization, or no longer kept, is skipped. Returns how many were chained."""
        chained = 0
        # A part at a time (`_APPEND_BATCH`): which are kept, in the opening; their reads in one
        # write sent with its COMMIT (ADR-0038).
        for part in self.input_read_batches(decision_ids):
            marks = ", ".join("?" for _ in part)
            read = Read(f"SELECT id FROM decisions WHERE org = ? AND id IN ({marks})", (org, *part))
            db: _Session | None = None
            try:
                with self._db.session(exclusive=True, reads=[read]) as db:
                    if _attempt is not None:
                        _attempt.writer = db
                    kept = {row["id"] for row in db.found[0]}
                    entries = [
                        (decision_id, self._bound({"reader": reader}, org))
                        for decision_id in part
                        if decision_id in kept
                    ]
                    self._append_many(db, "input.read", entries)
            except StoreBusy:
                # A late refusal after this batch's confirmed COMMIT cannot
                # make it safe to append its evidence again.
                if db is None or not db.committed:
                    raise
            chained += len(entries)
        return chained

    # -- writes ---------------------------------------------------------------------------

    def record(
        self,
        result: DecisionResult,
        inputs: Mapping[str, Any],
        *,
        store_input: Literal["full", "hash"] = "full",
        stops: Stops | None = None,
        answer: Answering | None = None,
        attempt: RecordAttempt | None = None,
        replay: Kept | None = None,
    ) -> str:
        """Keep a decision and chain its digest, and return the hash its `decision.created` was
        chained with: the event that committed, where this try met an earlier try's commit (read
        back with it, `_recorded_already`), never this try's own.

        The input, and each answer's evidence (which can quote it: a lab value and its date),
        stay in the record only under PHI mode `off` with an agent that keeps inputs; under
        `encrypt` with such an agent both are sealed apart (`decision_inputs`), so retention can
        delete them; otherwise neither is kept. The caller's own answer (`/decide`) is
        unchanged. With sign-in on (and, in open mode, for a
        CDS client's verified token), the chained event also names who asked (`requested_by`,
        the principal's chain name, `tenancy.requester`). The actions the agent proposed are
        chained after it, one `action.proposed` each, their arguments kept as the input is: as
        the event's note, sealed under `encrypt`, and not at all where the input is not kept.

        The texts the agent wrote (`result.outputs`) are kept the same way, and only for a
        decision that awaits review (ADR-0027): one `output.held` each, before the actions, by
        the output's name in sorted order, the text its note. A decision that waits for nobody
        (AUTO, BLOCK) chains and keeps nothing of its texts.

        Written in two round trips (ADR-0033): what does not depend on the chain's head is made
        before its lock (`_prepared`); the lock's own message reads the head and the facts the
        write depends on (`_opening_read`); and one statement writes every row, sent with
        `COMMIT` (`_write`), so the lock is held for that round trip. A try that meets the
        decision an earlier try recorded (a unique key's refusal of its `decisions` row, the
        stored record the same) is answered as recorded (`_recorded_already`); any other
        refusal, or one whose record cannot be read back, is raised as it is.

        `stops` (ADR-0037, section 1) are what the decision was decided under that its write
        reads again under the lock, each where it can change what is written (`Stops`): one
        found moved writes nothing and raises `StopsMoved`, for the decision to be rebuilt
        under it, unless this try meets its own earlier commit first (a cut `COMMIT` that
        committed): then it is answered as recorded, as it was decided before the stop.

        `answer` (ADR-0039, point 5) is what the answer is committed to: its salt and whether it
        carries outputs. The `decision.created` payload holds `answer_sha256`, made from the
        result's view (`answer_commitment`) before the lock. None: a salt is drawn here, served
        to nobody (a decision whose answer has no view, docs/spec/log.md section 9.3).

        `replay` (mendari-engine/6, record /2) is the decision's replay member as
        `replay_capture.recorded` made it (`Kept`, and nothing else: a TypeError before any
        write), kept whole as the record's `policy_replay`, with why it is the omission `bounds`
        if it is. None, a direct call with no basis captured: the record keeps the omission
        `no_basis`, and nothing is counted. A decision's member is counted once, when its record
        commits: omitted (by its cause), kept where a reader cannot hold the record whole
        (`envelope`), or kept."""
        cause = None if replay is None else _sealed(replay)
        if attempt is not None:
            attempt.pending = True  # still preparing: no write can have left yet
        if answer is None:
            answer = Answering(engine_ids.token_bytes(log_format.SALT_BYTES))
        prepared = self._prepared(
            result,
            inputs,
            store_input=store_input,
            answer=answer,
            replay=None if replay is None else replay.data,
        )
        if replay is not None and cause is None and _outside(prepared.decision[10]):
            cause = "envelope"
        epoch = self._unremembered_epoch()
        marking = self._marking(epoch)
        reads = self._opening_read([prepared], epoch, stops)
        try:
            with self._db.session(exclusive=True, reads=reads) as db:
                written = self._write(
                    db, [prepared], epoch=epoch, marking=marking, stops=stops, attempt=attempt
                )
        except StopsMoved:
            if attempt is not None:
                attempt.pending = False  # the next read may find an earlier commit
            committed = self._recorded_already(prepared)
            if not committed:
                raise
            wrote()  # its own earlier commit, found first: it was recorded before the stop
            _counted(replay, cause)
            return committed
        except Exception as error:
            if not unique_violation(error, "decisions"):
                if attempt is not None and attempt.confirmed is not None:
                    # Busy after its own confirmed commit: the caller answers with it
                    # (`Decision._record`) and never tries again, so it is counted here.
                    _counted(replay, cause)
                raise
            committed = self._recorded_already(prepared)
            if not committed:
                raise
            wrote()  # an earlier try's commit, found: the request kept it
            _counted(replay, cause)
            return committed
        if written.epoch is not None:  # committed: this process need not look again
            self._hash_epoch = written.epoch
        assert written.created is not None  # a decision's write chains its `decision.created`
        _counted(replay, cause)
        return written.created

    def _prepared(
        self,
        result: DecisionResult,
        inputs: Mapping[str, Any],
        *,
        store_input: Literal["full", "hash"],
        answer: Answering,
        replay: bytes | None = None,
    ) -> Prepared:
        """What a decision's record writes that does not depend on the chain's head, made
        before its lock, in the caller's thread and context (ADR-0033): its row, its record's
        canonical text and digest, its events' canonical payloads in the order they are
        chained, its notes (ids, salts, sealed bodies), its sealed input, its usage, and which
        of the store's facts its write depends on. Refused here, before anything is written,
        as today: an input nested too deep, plaintext a protected database would keep, and an
        event that may not be chained (`_chainable`)."""
        from mendari.core.decision import kept_as_json  # here: decision's imports load this module

        if too_deep(inputs):  # the last place before a record is written, whoever calls it
            raise InputRefused(f"the input {TOO_DEEP}: nothing of it is kept")
        inputs = kept_as_json(inputs)  # as a decision keeps a refused NaN: null, so JSON
        record = result.to_record()
        keep = store_input == "full" and self.phi.mode != "hash"
        in_record = keep and self.phi.mode == "off"
        if in_record:
            self.refuse_plaintext()
        record["input"] = dict(inputs) if in_record else None
        evidence = {} if in_record else _take_evidence(record)
        status = "pending" if result.outcome.value in _REVIEWABLE else "not_required"
        org = tenancy.current() or tenancy.DEFAULT_ORG  # the row's, and its events' when bound
        record = _with_member(record, replay)
        # Serialised once: the row keeps these bytes and the chained digest is of them (`verify`
        # hashes the row's text the same way).
        kept_record = _canonical(record)
        digest = _sha_of_canonical(kept_record)
        workflow_run_id = None if result.workflow_run is None else result.workflow_run.id
        after_ids = (
            None if result.workflow_run is None else _canonical(list(result.workflow_run.after))
        )
        held_from = None if result.held_from is None else result.held_from.value
        decision = (
            result.id,
            result.created_at,
            result.agent_id,
            result.agent_version,
            result.outcome.value,
            result.recommendation,
            result.priority.value,
            result.confidence,
            result.latency_ms,
            result.cost_usd,
            kept_record,
            status,
            org,
            int(result.rejected),
            len(result.errors),
            workflow_run_id,
            after_ids,
            result.agent_digest,
            held_from,
        )
        created: dict[str, Any] = {
            "record_sha256": digest,
            "answer_sha256": answer_commitment(result, answer),
        }
        requester = tenancy.requester()
        # Who asked: with sign-in on, and in open mode for a CDS client's verified token
        # (`cds <id>`, LP-23b); never anyone else in open mode.
        if requester is not None:
            created["requested_by"] = requester
        events: list[tuple[str, dict[str, Any]]] = [
            self._chained("decision.created", self._bound(created, org))
        ]
        notes: list[tuple[Any, ...]] = []

        def kept_note(event: str, text: str | None) -> dict[str, str] | None:
            # A text or arguments apart from the chain, as a note, exactly when the decision's
            # input is kept (`_keep_note`'s, made before the lock).
            if not keep or text is None:
                return None
            row, note_ref = self._made_note(result.id, event, text)
            notes.append(row)
            return note_ref

        # Each text the agent wrote, for the person this decision waits for (ADR-0027): its
        # output's name, and the text apart. Nobody reads a text of a decision that waits for
        # nobody, so none is kept.
        for name, text in sorted(result.outputs.items()) if status == "pending" else []:
            note_ref = kept_note("output.held", text)
            held = self._bound({"output": name, "note_ref": note_ref}, org)
            events.append(self._chained("output.held", held))
        # Each action proposed with the answer (spec §13.9): what the chain keeps of it
        # (`ActionResult.chained`), and its arguments apart.
        for action in result.actions or ():
            note_ref = kept_note("action.proposed", action.kept())
            proposed = self._bound({**action.chained(), "note_ref": note_ref}, org)
            events.append(self._chained("action.proposed", proposed))
        sealed = None
        if keep and self.phi.mode == "encrypt":  # apart from the chained record
            details = {"evidence": evidence}
            sealed = (
                result.id,
                result.created_at,
                self.phi.encrypt(result.id, dict(inputs)),
                self.phi.seal_details(result.id, details) if evidence else None,
            )
        _chainable([(result.id, kind, payload) for kind, payload in events])
        return Prepared(
            id=result.id,
            digest=digest,
            decision=decision,
            events=tuple((kind, _canonical(payload)) for kind, payload in events),
            notes=tuple(notes),
            sealed=sealed,
            usage=tuple(usage_rows(org, "decision", result.usage)),
            plaintext=in_record,
            sealing=keep and self.phi.mode == "encrypt",
        )

    def _unremembered_epoch(self) -> str | None:
        """The input hash key's id, while this process has not seen its epoch marked
        (`_epoch_marked`); None without a key, or once it has."""
        if not self.phi.hash_key:
            return None
        current = key_id(self.phi.hash_key)
        return None if self._hash_epoch == current else current

    def _marking(self, epoch: str | None) -> tuple[str, str] | None:
        """The event that marks the epoch of the input hash key whose id is `epoch`, made
        before the chain's lock as a record's own events are (`_prepared`): its kind and
        canonical payload, chained only where the lock's read finds the epoch unmarked
        (`_write`). None with no epoch to look for."""
        if epoch is None:
            return None
        kind, payload = self._chained("input_hash.epoch", {"key_id": epoch})
        _chainable([(KEYS_CHAIN, kind, payload)])
        return kind, _canonical(payload)

    def _opening_read(
        self, prepared: Sequence[Prepared], epoch: str | None, stops: Stops | None = None
    ) -> str:
        """The read the lock of a write of `prepared` carries (`_write`, ADR-0033): the chain's
        head, and each fact the write depends on, only where today's record reads it, its
        stops among them (ADR-0037)."""
        return opening_read(
            self._db.kind,
            protected=self.protected is None and any(p.plaintext for p in prepared),
            retired=key_id(self.phi.key) if any(p.sealing for p in prepared) else None,
            epoch=epoch,
            stops=stops if stops is not None and stops.read else None,
        )

    def _write(
        self,
        db: _Session,
        prepared: Sequence[Prepared],
        *,
        epoch: str | None,
        marking: tuple[str, str] | None,
        stops: Stops | None = None,
        attempt: RecordAttempt | None = None,
    ) -> Written:
        """Write `prepared` as the session's last step (ADR-0033), from what its opening read
        found (`_opening_read`), with no other round trip: a fact that refuses the write raises
        what it raises today (the database's protection, the key's retirement); the input hash
        key's epoch (`epoch`), unmarked, is marked and its event (`marking`) chained first;
        every event is hashed in order after the head, from the canonical payloads made before
        the lock; and one statement writes every row, the chained ones in one list in chain
        order, sent with `COMMIT` (`Session.commit_with`). A list of one for now: a later form
        changes how it is sent and how many it takes, never what it writes. A stop the opening
        read found moved (`_stops_moved`, compared with the time the write chains) raises
        `StopsMoved` before anything is sent."""
        opened = db.opened
        if opened is None:
            raise RuntimeError("a record is written in a session whose lock carried its read")
        if any(p.plaintext for p in prepared):
            self._refuse_marked(opened.get("protected") if self.protected is None else None)
        if any(p.sealing for p in prepared) and opened.get("retired"):
            raise self._retired()
        head, created_at = head_of(opened, "audit_events")
        if stops is not None and stops.read:
            moved = _stops_moved(opened, stops, created_at)
            if moved is not None:
                raise moved
        listed: list[tuple[str, str, Any]] = []
        settings: list[tuple[str, str]] = []
        if epoch is not None and marking is not None and not opened.get("epoch_marked"):
            # Under the lock nothing else writes this row (`_epoch_marked` alone does): a
            # plain insert, whose conflict would be an error that rolls the record back.
            settings.append((HASH_EPOCH + epoch, _now()))
            listed.append((KEYS_CHAIN, *marking))
        for each in prepared:
            listed.extend((each.id, kind, body) for kind, body in each.events)
        _held(db)
        chained = _hashed(listed, head, created_at)
        # The usage's day, read under the lock as `usage_insert` reads it.
        day = clock.today().isoformat()
        written: tuple[Write, ...] = inserts(
            prepared, chained, day=day, settings=settings, writer=ENGINE_SCHEMA.version
        )
        # A decision made under an idempotency key commits its key with it (ADR-0037, section
        # 2, point 5): the key's row, set `committed` where this claimant's generation still
        # holds, is the list's guard, and every row but the usage is conditioned on it. A
        # claimant taken over writes nothing but what it used, and is answered as the key's row
        # stands (`ClaimFenced`).
        claim = idempotency.claimed("decision") if len(prepared) == 1 else None
        if claim is not None and not claim.in_write:
            guarded = tuple(
                write if write.table == "usage_ledger" else replace(write, when=GUARD)
                for write in written
            )
            written = (*claim.guard(), *guarded)
        if attempt is not None:
            attempt.pending = False  # the store now owns usage, including on ClaimFenced
        try:
            db.commit_with(written, "")
        except Exception as error:
            if attempt is not None and db.failed_before_commit(error):
                attempt.pending = True
            # A busy error *after* a confirmed commit cannot give its usage back to the
            # caller, even on its last try. Finish the same guard and hash handling below.
            if attempt is None or not db.committed or not isinstance(error, StoreBusy):
                raise
        created = next(
            (row[5] for row in chained if row[0] == prepared[0].id and row[1] == CREATED), None
        )
        if claim is not None and not claim.in_write:
            claim.finish_reserved(fenced=db.fenced, missing_counts=db.counts is None)
            if db.counts is None and (
                not created or self._recorded_already(prepared[0]) != created
            ):
                # A lost reply requires the exact event as well as the key.
                # Neither an absent witness nor a busy read proves rollback.
                raise PartlyDone("connection")
        keep_head(db, "audit_events", chained[-1][5], created_at)
        if attempt is not None:
            attempt.confirmed = created
        return Written(inserts=written, epoch=epoch, created=created)

    def _recorded_already(self, prepared: Prepared) -> str | None:
        """The hash of the committed `decision.created` of the decision `prepared` is for, where
        it is recorded with the same record: a try that met it (a unique key's refusal) was
        answered by an earlier try's commit, whose event names the decision, never this try's
        (ADR-0039, point 5; its answer's commitment is the same, the decision's salt being drawn
        once for every try, `Decision._record`). None: not so. Read back, the record with its
        event, in the one read this always made, as work that was kept is (`read_back`); a store
        that cannot answer within that leaves it not to be told, so the refusal stands (never
        `StoreBusy`, which a decision's record takes for nothing kept: `core/decision.py`,
        `DecisionUnrecorded`)."""

        def read() -> dict[str, Any] | None:
            with self._db.session(exclusive=False) as db:
                return db.one(
                    "SELECT d.record, e.hash FROM decisions d LEFT JOIN audit_events e "
                    "ON e.decision_id = d.id AND e.event = ? WHERE d.id = ? AND d.org = ?",
                    (CREATED, prepared.id, prepared.decision[DECISION_COLUMNS.index("org")]),
                )

        try:
            found = read_back(read)
        except Unavailable:
            return None
        if found is None or _sha_of_canonical(str(found["record"])) != prepared.digest:
            return None
        return found["hash"] if isinstance(found["hash"], str) else None

    # -- reads ----------------------------------------------------------------------------

    def get(
        self, decision_id: str, *, reader: str | None = None, followers: bool = False
    ) -> dict[str, Any] | None:
        """A decision with its events; under PHI mode `encrypt`, its input only for a `reader`,
        and its events' notes as `reveal_inputs` shows them (the read it chains is the last
        event). A decision with proposed actions (spec §13.7) has `actions`: each as it stands
        (`actions.state`), its arguments as its event's note is shown. One with held texts
        (ADR-0027) has `outputs`: each as it stands (`_texts`), its text shown the same way.
        An input this deployment cannot open is said so (`input_status`), not an error.
        With `followers`, a workflow run's first decision carries `followed_by` when others
        joined it (ADR-0030), only where the store holds the column."""
        with self._db.session(exclusive=False) as db:
            item = _decision(db, decision_id)
            if item is not None:
                item["events"] = _events_of(db, [decision_id])[decision_id]
                if followers and "workflow_run_id" in item and item["workflow_run_id"] is None:
                    count = _followed_by(db, [decision_id]).get(decision_id, 0)
                    if count:
                        item["followed_by"] = count
        if item is None:
            return None
        self.reveal_inputs([item], reader, unopened=True)
        _with_actions(item)
        _with_outputs(item)
        return item

    def item(self, decision_id: str) -> dict[str, Any] | None:
        """A decision with its events, shaped like `get()` without a reader, for renderings that
        never show the input (the FHIR Task). Never writes: no `input.read` is chained, whatever
        the PHI mode, and the input is neither decrypted nor marked restricted. Another
        organization's decision is None, as an unknown one is."""
        with self._db.session(exclusive=False) as db:
            item = _decision(db, decision_id)
            if item is not None:
                item["events"] = _events_of(db, [decision_id])[decision_id]
        return item

    def decision_events(self, decision_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Each decision's events in chain order (as `get()` lists them), in one query for a page
        of decisions, so a page of N costs one round trip instead of N. Decisions of another
        organization, and unknown ones, get an empty list."""
        if not decision_ids:
            return {}
        with self._db.session(exclusive=False) as db:
            return _events_of(db, decision_ids)

    def event(self, decision_id: str, seq: int) -> dict[str, Any] | None:
        """One chained event of a decision, with its decision's agent and record (as `events()`
        returns them), or None: unknown, another decision's, or another organization's."""
        scope, scoped = _scope()
        with self._db.session(exclusive=False) as db:
            row = db.one(
                f"SELECT {_JOINED} WHERE e.decision_id = ? AND e.seq = ? AND {scope}",
                (decision_id, seq, *scoped),
            )
        return None if row is None else _joined(row)

    def reveal_inputs(
        self,
        items: list[dict[str, Any]],
        reader: str | None,
        *,
        id_key: str = "id",
        own_notes: bool = False,
        unopened: bool = False,
    ) -> list[dict[str, Any]]:
        """PHI mode `encrypt` keeps inputs apart from the records. Each item (a record under
        `record`) whose input was kept gets it back for a `reader`, someone who may see inputs,
        with its answers' evidence (sealed beside it), and every such read is written to the hash
        chain. Anyone else gets `input_restricted`.

        A kept input this deployment cannot open (its key is gone, another mode is served, or
        it is damaged) is an error for a `reader`, naming the key: a list made to be exported
        never leaves one out unsaid. With `unopened` (the review queue, one decision), the item
        is given all the same, its input withheld and `input_status` "unreadable", whoever
        asks, as a note's status is.

        Notes follow inputs (see "notes"): those of the item's `events` (`get`) and, with
        `own_notes`, the item's own (a rating's note has the rating's id). Each such event or
        item gets `note` (the text, or None) and `note_status` ("open", "sealed", "erased",
        "missing", or "unreadable" for one this deployment cannot open, whoever asks).
        A decision whose input or notes a `reader` opened gets one `input.read` (naming the
        notes), all chained with one append and added to the item's `events`; each item of such
        a decision gets `input_read: true`. Outside mode `off`, what a record holds itself
        (`_held_input`) is shown as a kept input is.

        The `events` were read before the notes are. A note erased in between is empty here, and
        its `note.erased` is read again and added to its item's `events`: what is shown says
        `erased` together with the event that did it, and only damage goes without one."""
        ids = list(dict.fromkeys(str(item[id_key]) for item in items))
        if not ids:
            return items
        # Each note the events name, with the decision and the commitment its event gives it.
        refs = {
            ref["id"]: (str(item[id_key]), ref.get("sha256"))
            for item in items
            for event in item.get("events") or ()
            if isinstance(ref := event["payload"].get("note_ref"), Mapping)
        }
        own = [str(item["id"]) for item in items] if own_notes else []
        note_ids = list(dict.fromkeys([*refs, *own]))
        marks = ", ".join("?" for _ in ids)
        with repeatable(), self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT decision_id, ciphertext, details FROM decision_inputs "
                f"WHERE decision_id IN ({marks})",
                tuple(ids),
            )
            notes = (
                db.all(
                    "SELECT id, decision_id, sealed FROM notes "
                    f"WHERE id IN ({', '.join('?' for _ in note_ids)})",
                    tuple(note_ids),
                )
                if note_ids
                else []
            )
            unsaid = _unsaid_erasures(items, {r["id"] for r in notes if r["sealed"] is None})
            if unsaid:
                torn = list(dict.fromkeys(str(item[id_key]) for item, _ in unsaid))
                since = _events_of(db, torn, kinds=(actions.NOTE_ERASED,))
                for item, missed in unsaid:
                    item["events"] += [
                        event
                        for event in since[str(item[id_key])]
                        if event["payload"].get("note_id") in missed
                    ]
        sealed = {row["decision_id"]: row["ciphertext"] for row in rows}
        readable = bool(reader) and self.phi.mode == "encrypt"
        opened: dict[str, tuple[Any, Mapping[str, Any]]] = {}
        closed: set[str] = set()
        for row in rows if readable or unopened else ():
            try:
                if readable:
                    opened[row["decision_id"]] = self._opened(row)
                else:  # shown to nobody: whether it opens is all that is asked
                    self._opens(row)
            except Unavailable:
                raise
            except (MendariError, RecursionError):
                if not unopened:
                    raise
                closed.add(row["decision_id"])
        # Who read what: inputs, then notes; outside mode off a note opens for a reader only.
        reads: dict[str, list[str]] = {decision_id: [] for decision_id in opened}
        gated = self.phi.mode != "off"
        views: dict[str, tuple[str, str | None]] = {}
        kept = {row["id"]: row for row in notes}
        for row in (kept[note_id] for note_id in note_ids if note_id in kept):  # chain order
            decision_id, said = refs.get(row["id"], (row["decision_id"], None))
            if row["decision_id"] != decision_id:
                continue  # moved to another decision: this one's is missing
            views[row["id"]] = view = self._note_view(row, reader, said)
            if gated and view[0] == "open":
                reads.setdefault(row["decision_id"], []).append(row["id"])
        # A record that holds its input itself (kept under mode `off`, with its answers'
        # evidence): outside `off`, only a reader sees it (and the read is chained), as with a
        # sealed input.
        held = {
            str(item[id_key])
            for item in items
            if gated and str(item[id_key]) not in opened and _held_input(item)
        }
        if reader:
            for decision_id in held:
                reads.setdefault(decision_id, [])
        chained: list[dict[str, Any]] = []
        listed = list(reads)
        # A part at a time (`_APPEND_BATCH`): their organizations in the opening; the reads in
        # one write sent with its COMMIT (ADR-0038).
        for start in range(0, len(listed), _APPEND_BATCH):
            part = listed[start : start + _APPEND_BATCH]
            marks = ", ".join("?" for _ in part)
            read = Read(f"SELECT id, org FROM decisions WHERE id IN ({marks})", tuple(part))
            with repeatable(), self._db.session(exclusive=True, reads=[read]) as db:
                orgs = {row["id"]: row["org"] for row in db.found[0]}
                entries = [
                    (
                        decision_id,
                        self._bound(
                            {
                                "reader": reader,
                                **({"notes": reads[decision_id]} if reads[decision_id] else {}),
                            },
                            orgs.get(decision_id),
                        ),
                    )
                    for decision_id in part
                ]
                chained += self._append_many(db, "input.read", entries)
        for item in items:
            decision_id = str(item[id_key])
            if decision_id in reads:  # shown to a reader, and chained (`input.read`)
                item["input_read"] = True
            if decision_id in opened:
                item["record"]["input"], details = opened[decision_id]
                item["input_restricted"] = False
                _give_evidence(item["record"], details.get("evidence", {}))
            elif decision_id in sealed or decision_id in held:
                # A sealed input not opened stays sealed; what the record holds itself is shown
                # to a reader (the read chained above) and to no one else.
                item["input_restricted"] = decision_id in sealed or not reader
                if decision_id in closed:
                    item["input_status"] = "unreadable"
                if decision_id in held and not reader:
                    _withhold(item["record"])
            for event in item.get("events") or ():
                _show_note(event, views)
            if own_notes:
                _show_own_note(item, views)
            if "events" in item:
                item["events"] += [
                    {k: v for k, v in event.items() if k != "decision_id"}
                    for event in chained
                    if event["decision_id"] == decision_id
                ]
        return items

    def _opened(self, row: Mapping[str, Any]) -> tuple[Any, Mapping[str, Any]]:
        """A sealed input and what was sealed beside it (its answers' evidence), opened
        together or not at all. The input is shown as a record's own is (`_record`): one kept
        before inputs were bounded in depth, down to the bound; one nested deeper than this
        interpreter's parser reads (kept by another), as the words alone."""
        decision_id = row["decision_id"]
        try:
            value = shown(self.phi.decrypt(decision_id, row["ciphertext"]))
        except RecursionError:
            value = NOT_SHOWN
        details = row["details"]
        return value, self.phi.open_details(decision_id, details) if details else {}

    def _opens(self, row: Mapping[str, Any]) -> None:
        """Refuse what `_opened` cannot decrypt, reading none of it: an input can be long, and
        parsing it is most of what opening it costs. (Evidence that decrypts and is nested
        deeper than this interpreter reads, kept by another, is told to a reader alone.)"""
        self.phi.check("input", row["ciphertext"], row["decision_id"])
        if row["details"]:
            self.phi.check("details", row["details"], row["decision_id"])

    def withhold_inputs(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Lists show no input. Outside mode `off`, a record that holds input values itself (its
        input, or its answers' evidence) has them withheld: a reader opens one decision
        (`get`), and that read is chained."""
        if self.phi.mode == "off":
            return items
        for item in items:
            if _held_input(item):
                _withhold(item["record"])
                item["input_restricted"] = True
        return items

    def query(
        self,
        *,
        agent_id: str | None = None,
        outcome: str | None = None,
        review_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        scope, scoped = _scope()
        by_org = bool(scoped) and review_status == "pending" and self._db.holds(*_PENDING_INDEXES)
        clauses, params = [scope], list(scoped)
        for column, value in (
            ("agent_id", agent_id),
            ("outcome", outcome),
            ("review_status", review_status),
        ):
            if column == "review_status" and by_org:
                # Both backends must see the partial index predicate when planning.
                clauses.append("review_status = 'pending'")
            elif value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
                if by_org and column == "agent_id" and self._db.kind == "postgres":
                    # Bound the B-tree key even for long historical identifiers.
                    # The full predicate above distinguishes equal prefixes.
                    clauses.append("left(agent_id, 256) = ?")
                    params.append(value[:256])
        where = f"WHERE {' AND '.join(clauses)}"
        order = (
            f"{_PRIORITY_ORDER}, created_at, id"
            if review_status == "pending"
            else "created_at DESC, id DESC"
        )
        if (
            not by_org
            and self._db.kind == "sqlite"
            and review_status == "pending"
            and 0 < limit <= 500
        ):
            with self._db.snapshot() as db:
                rows = _pending_page(
                    db, where, params, limit, offset, order, filtered=agent_id is not None
                )
        else:
            source = _WITH_RATINGS
            if by_org and self._db.kind == "sqlite":
                index = (
                    "decisions_pending_org_agent"
                    if agent_id is not None
                    else "decisions_pending_org"
                )
                source += f" INDEXED BY {index}"
            with self._db.session(exclusive=False) as db:
                rows = db.all(
                    f"{source} {where} ORDER BY {order} LIMIT ? OFFSET ?",
                    (*params, limit, offset),
                )
        return [_row(row) for row in rows]

    def events(
        self,
        *,
        agent_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
        after_seq: int = 0,
        limit: int = 500,
        long: bool = False,
    ) -> list[dict[str, Any]]:
        """Chained events in order, each with its decision's agent and record, for exports. Pages
        by `after_seq` (the last `seq` returned); `since` / `until` bound `created_at` (ISO).
        `long`: an export's page, a named long read (ADR-0029)."""
        scope, scoped = _scope()
        clauses: list[str] = ["e.seq > ?", scope]
        params: list[Any] = [after_seq, *scoped]
        for clause, value in (
            ("d.agent_id = ?", agent_id),
            ("e.created_at >= ?", since),
            ("e.created_at < ?", until),
        ):
            if value is not None:
                clauses.append(clause)
                params.append(value)
        with self._db.session(exclusive=False, long=long) as db:
            rows = db.all(
                f"SELECT {_JOINED} WHERE {' AND '.join(clauses)} ORDER BY e.seq LIMIT ?",
                (*params, limit),
            )
        return [_joined(row) for row in rows]

    def search_decisions(self, query: Query) -> Page:
        """Decisions matching a query (`core/query.py`), newest first (by `created_at`, then
        `id`, both descending), each with all its events as `item()` gives them: one query for
        the page and one for its events, however long the page. Keyset paging: `query.after` is
        the `(created_at, id)` of the last decision already returned."""
        scope, scoped = _scope()
        keyset = "" if query.after is None else " AND (d.created_at, d.id) < (?, ?)"
        needs_run = any(
            atom.field == "workflow_run" for condition in query.where for atom in condition
        )
        with self._db.session(exclusive=False) as db:
            fields: Mapping[str, _Field] = _DECISION_SQL
            if (
                needs_run
                and (self._db.refusal is not None or self.read_only)
                and "workflow_run_id" not in db.columns("decisions")
            ):
                fields = {**_DECISION_SQL, "workflow_run": "d.id"}
            conditions, params = _conditions(query.where, fields)
            where = " AND ".join([scope, *conditions])
            rows = _page(
                db,
                f"SELECT d.* FROM decisions d WHERE {where}{keyset} "
                "ORDER BY d.created_at DESC, d.id DESC LIMIT ?",
                (*scoped, *params, *(query.after or ())),
                query.limit,
            )
            items = [_row(row) for row in rows[: query.limit]]
            trails = _events_of(db, [item["id"] for item in items]) if items else {}
            counted = f"SELECT COUNT(*) AS n FROM decisions d WHERE {where}"
            total = _total(db, counted, (*scoped, *params)) if query.count else None
        for item in items:
            item["events"] = trails[item["id"]]
        more = len(rows) > query.limit
        return Page(items, (items[-1]["created_at"], items[-1]["id"]) if more else None, total)

    def search_events(self, query: Query) -> Page:
        """Chained decision events matching a query (`core/query.py`), in chain order, each
        joined with its decision as `events()` gives them. Keyset paging: `query.after` is the
        `(seq,)` of the last event already returned. Appends are serialised by the chain lock,
        so `seq` order is commit order: a walk neither repeats nor skips an event, even while
        events are added."""
        conditions, params = _conditions(query.where, _EVENT_SQL)
        scope, scoped = _scope()
        where = " AND ".join([scope, *conditions])
        keyset = "" if query.after is None else " AND e.seq > ?"
        with self._db.session(exclusive=False) as db:
            rows = _page(
                db,
                f"SELECT {_JOINED} WHERE {where}{keyset} ORDER BY e.seq LIMIT ?",
                (*scoped, *params, *(query.after or ())),
                query.limit,
            )
            counted = (
                "SELECT COUNT(*) AS n FROM audit_events e JOIN decisions d "
                f"ON d.id = e.decision_id WHERE {where}"
            )
            total = _total(db, counted, (*scoped, *params)) if query.count else None
        events = [_joined(row) for row in rows[: query.limit]]
        more = len(rows) > query.limit
        return Page(events, (events[-1]["seq"],) if more else None, total)

    def iter_events(self, **filters: Any) -> Iterator[dict[str, Any]]:
        """Every event `events()` matches, page by page, without loading the whole chain: an
        export, each page a named long read (ADR-0029)."""
        after = 0
        while page := self.events(**filters, after_seq=after, long=True):
            yield from page
            after = page[-1]["seq"]


CREATED = log_format.DECISION_CREATED


def answer_commitment(result: DecisionResult, answer: Answering) -> str:
    """`answer_sha256` (docs/spec/log.md section 9.3) of the answer a route serves of `result`:
    its view made by the format's own rule from the JSON text the route writes (FastAPI's, every
    number as Python prints it), so the caller recomputes it from the bytes it received. A route
    whose answer carries outputs (`answer.outputs`) holds the decision's drafts beside it; every
    other answer's view holds the decision alone (its `release` tokens, signed after the record,
    are never in a view)."""
    if answer.outputs:
        drafts = result.drafts()
        body: dict[str, Any] = {**result.to_dict(), **({"outputs": drafts} if drafts else {})}
        route = log_format.ROUTES[0]
    else:
        body, route = {"decision": result.to_dict()}, log_format.ROUTES[1]
    text = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    view = log_format.answer_view(route, text.encode())
    return log_format.answer_commitment(answer.salt, view)


def _stops_moved(opened: Mapping[str, Any], stops: Stops, created_at: str) -> StopsMoved | None:
    """What the opening read found of `stops` that the decision was not decided under, or None
    (ADR-0037, section 1): a hold in force that covers it; its registry approval no longer in
    force; its risk approval no longer the one in force (revoked, replaced, or expired by
    `created_at`, the very time the write chains, `clock.chain_timestamp`, not the
    database's)."""
    hold = opened.get("stop_hold") if stops.hold else None
    unvouched = stops.registry and not opened.get("stop_registry")
    approval_moved, approval_id = False, None
    if stops.approval:
        found, expires = opened.get("stop_approval"), opened.get("stop_approval_expires")
        if found is not None and _instant(str(expires)) <= _instant(created_at):
            found = None  # the one that expires last has: none is in force when it chains
        approval_id = None if found is None else str(found)
        approval_moved = approval_id != stops.approval_id
    if hold is None and not unvouched and not approval_moved:
        return None
    return StopsMoved(
        hold=None if hold is None else str(hold),
        unvouched=unvouched,
        approval_moved=approval_moved,
        approval_id=approval_id,
    )


def _decision(db: _Session, decision_id: str) -> dict[str, Any] | None:
    """One decision row (parsed), if this request's organization may see it, read in `db`."""
    read = _decision_read(db.kind, decision_id)
    return _decision_found(db, db.all(read.sql, read.params))


def _decision_read(kind: str, decision_id: str, *, stops: Stops | None = None) -> Read:
    """One decision's read, scoped to this request's organization, as a converted session's
    opening carries it (ADR-0038), on a database of `kind`: the row, with the stops in force
    where asked for; the chain's head is the opening's own. Its rows go to `_decision_found`."""
    scope, scoped = _scope()
    reads = stop_reads(stops, kind) if stops is not None else []
    facts = "".join(f", {read}" for read in reads)
    return Read(
        f"SELECT d.*{facts} FROM decisions d WHERE d.id = ? AND {scope}", (decision_id, *scoped)
    )


def _decision_found(
    db: _Session, rows: Sequence[Mapping[str, Any]], *, stops: Stops | None = None
) -> dict[str, Any] | None:
    """The decision `_decision_read` read (`rows`), parsed (`_row`); None where this request's
    organization may not see it. Where a risk approval is read, its expiry is judged against
    the very time the session's next event chains (ADR-0037, section 1, point 1:
    `stop_chained_at`), from the head its opening read (`chain_head`), not the engine's
    clock."""
    if not rows:
        return None
    item = _row(rows[0])
    if stops is not None and stops.approval:
        item["stop_chained_at"] = chain_head(db, "audit_events")[1]
    return item


_log = logging.getLogger(__name__)


def _with_member(record: dict[str, Any], replay: bytes | None) -> dict[str, Any]:
    """A decision's record as mendari-engine/6 keeps it (record /2): its replay member whole,
    as `policy_replay` (the omission `no_basis` where none was captured), and its format, added
    before the record is serialised and hashed. Nothing else of the record changes."""
    record["policy_replay"] = json.loads(NO_BASIS if replay is None else replay)
    record["record_format"] = RECORD_FORMAT
    return record


# A surrogate escaped alone in canonical JSON (which writes each character past the BMP as an
# escaped pair, in lowercase): a high one not followed by a low one, or a low one not after a high.
_LONE_SURROGATE = re.compile(
    r"\\ud[89ab][0-9a-f]{2}(?!\\ud[c-f])|(?<!\\ud[89ab][0-9a-f]{2})\\ud[c-f][0-9a-f]{2}"
)


def _outside(text: str) -> bool:
    """Whether a reader of replay members cannot hold this record whole (`replay_wire.bounds`'s
    `Outside`, or past `MAX_RECORD`): its member is kept, but a scan reports it `unavailable`
    with the evidence `envelope`. Only a record past 2,000,000 characters can hold more values
    than the reader's, and only one holding a lone surrogate (not a pair, a patient's emoji) one
    the reader refuses: other records are not read again (an input nests 64 deep at most, so a
    record 65)."""
    if len(text) <= 2_000_000 and ("\\ud" not in text or not _LONE_SURROGATE.search(text)):
        return False
    from mendari.core import replay_wire  # here: only a record this large or escaped needs it

    if len(text.encode()) > replay_wire.MAX_RECORD:
        return True
    try:
        replay_wire.bounds(text, member=False)
    except replay_wire.Outside:
        return True
    return False


def _sealed(replay: Kept) -> str | None:
    """The cause a capture's member carries, once it is one (`replay_capture.Kept`, which only
    `replay_capture.recorded` makes): the store keeps no other bytes as a member."""
    from mendari.core import replay_capture  # loaded already: `Decision._record` made `replay`

    if not isinstance(replay, replay_capture.Kept):
        raise TypeError("replay: a replay_capture.Kept, as Decision._record passes one")
    return replay.cause


def _counted(replay: Kept | None, cause: str | None) -> None:
    """A committed decision's member, counted once (`telemetry.count_replay`), and a log line
    for one a scan will report `unavailable` that says its cause and nothing else: no id, no
    exception's words."""
    if replay is None:
        return
    telemetry.count_replay(cause)
    if cause == "envelope":
        _log.warning("policy replay kept in a record a reader cannot hold whole: envelope")
    elif cause is not None:
        _log.warning("policy replay omitted from a decision's record: %s", cause)


# Each decision's current ratings (each person's latest), for a rating column.
# The pending queue's two partial indexes, as a catalog names them: `query` reads an organization's
# page by them only where the store's verified catalog holds both (never by a revision's number,
# which each mark counts anew).
_PENDING_INDEXES = (
    "index decisions.decisions_pending_org",
    "index decisions.decisions_pending_org_agent",
)
_WITH_RATINGS = (
    "SELECT d.*, "
    "(SELECT COUNT(*) FROM feedback f WHERE f.decision_id = d.id "
    "AND f.superseded_by IS NULL AND f.rating = 'up') AS feedback_up, "
    "(SELECT COUNT(*) FROM feedback f WHERE f.decision_id = d.id "
    "AND f.superseded_by IS NULL AND f.rating = 'down') AS feedback_down FROM decisions d"
)


def _pending_page(
    db: _Session,
    where: str,
    params: Sequence[str],
    limit: int,
    offset: int,
    order: str,
    *,
    filtered: bool,
) -> list[dict[str, Any]]:
    """SQLite only. Sort row ids before fetching the record and looking up feedback.

    A deep page needs the whole priority ordering. For the first page, walk
    the equality prefixes of decisions_queue in the order of _PRIORITY_ORDER,
    stopping once full. Rows tied on time still sort by decision id. The
    final group includes every other priority, as the CASE expression does.
    The caller holds a single read snapshot over all groups.
    """
    # An absent agent can be ruled out by one indexed lookup. Otherwise
    # each priority would inspect a queue full of unrelated work.
    if filtered and not db.one(
        f"SELECT 1 AS found FROM decisions d INDEXED BY decisions_agent {where} LIMIT 1", params
    ):
        return []
    if offset:
        return db.all(
            f"{_WITH_RATINGS} WHERE d.rowid IN (SELECT d.rowid FROM decisions d "
            f"{where} ORDER BY {order} LIMIT ? OFFSET ?) ORDER BY {order}",
            (*params, limit, offset),
        )
    rows: list[dict[str, Any]] = []
    for condition in (
        "priority = 'stat'",
        "priority = 'asap'",
        "priority = 'urgent'",
        "priority NOT IN ('stat', 'asap', 'urgent')",
    ):
        rows.extend(
            db.all(
                f"{_WITH_RATINGS} WHERE d.rowid IN (SELECT d.rowid FROM decisions d "
                f"{where} AND {condition} ORDER BY created_at, id LIMIT ?) ORDER BY created_at, id",
                (*params, limit - len(rows)),
            )
        )
        if len(rows) == limit:
            break
    return rows


def _events_read(
    decision_ids: Sequence[str], *, kinds: Sequence[str] | None = None, by_decision: bool = False
) -> Read:
    """`_events_of`'s read, for an opening to carry (ADR-0038); its rows go to
    `_events_found`."""
    scope, scoped = _scope()
    marks = ", ".join("?" for _ in decision_ids)
    only = f" AND e.event IN ({', '.join('?' for _ in kinds)})" if kinds else ""
    # At 50 and 500 ids SQLite otherwise walks all events of those kinds.
    index = " INDEXED BY audit_events_decision" if by_decision else ""
    return Read(
        "SELECT e.seq, e.decision_id, e.event, e.payload, e.created_at, e.prev_hash, e.hash "
        f"FROM audit_events e{index} JOIN decisions d ON d.id = e.decision_id "
        f"WHERE e.decision_id IN ({marks}){only} AND {scope} ORDER BY e.seq",
        (*decision_ids, *(kinds or ()), *scoped),
    )


def _events_of(
    db: _Session, decision_ids: list[str], *, kinds: Sequence[str] | None = None
) -> dict[str, list[dict[str, Any]]]:
    """The events of these decisions, by decision, in chain order; scoped through the decision,
    so another organization's decisions come back empty. With `kinds`, only events of those."""
    read = _events_read(decision_ids, kinds=kinds, by_decision=db.kind == "sqlite" and bool(kinds))
    return _events_found(db.all(read.sql, read.params), decision_ids)


def _events_found(
    rows: Sequence[Mapping[str, Any]], decision_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """The events `_events_read` read (`rows`), by decision, in chain order."""
    found: dict[str, list[dict[str, Any]]] = {decision_id: [] for decision_id in decision_ids}
    for row in rows:
        event = {k: v for k, v in row.items() if k != "decision_id"}
        found[row["decision_id"]].append({**event, "payload": json.loads(row["payload"])})
    return found


def _with_actions(item: dict[str, Any]) -> None:
    """Give a decision its `actions` (`actions.state` of its events, after `reveal_inputs`
    showed their notes), when it has any: a decision without is as it always was."""
    found = actions.state(item.get("events") or ())
    if found:
        item["actions"] = found


def _texts(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A decision's held texts as they stand (ADR-0027), read from its events in chain order:
    one item for each `output.held`, by the output's name. `state` is `held` until the review's
    `output.resolved` says `released` or `withheld`. `text_status` is the event's note as
    `reveal_inputs` showed it (`open`, `sealed`, `unreadable`, `erased` or `missing`; `not_kept`
    where nothing was kept), and the chain alone says `erased`, as it does of an action
    (`actions.state`); `text` only when it is open."""
    found: dict[str, dict[str, Any]] = {}
    noted: dict[Any, str] = {}  # the output each kept note is of
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue
        if event.get("event") == actions.NOTE_ERASED and payload.get("note_id") in noted:
            found[noted[payload["note_id"]]]["text_status"] = "erased"
        if not isinstance(payload.get("output"), str):
            continue
        name = payload["output"]
        if event.get("event") == TEXT_HELD:
            item: dict[str, Any] = {"name": name, "state": "held", "text_status": "not_kept"}
            if isinstance(ref := payload.get("note_ref"), Mapping):
                noted[ref.get("id")] = name
                status = event.get("note_status") or "sealed"
                item["text_status"] = "missing" if status == "erased" else status
                if item["text_status"] == "open" and isinstance(event.get("note"), str):
                    item["text"] = event["note"]
            found[name] = item
        elif event.get("event") == TEXT_RESOLVED and name in found:
            found[name]["state"] = payload.get("verdict")
    return list(found.values())


def _with_outputs(item: dict[str, Any]) -> None:
    """Give a decision its `outputs` (`_texts` of its events, after `reveal_inputs` showed
    their notes), when it holds or held a text: a decision without is as it always was."""
    found = _texts(item.get("events") or ())
    if found:
        item["outputs"] = found


# A chained event joined with its decision's agent and record (`events()`, `event()`).
_JOINED = (
    "e.seq, e.decision_id, e.event, e.payload, e.created_at, e.prev_hash, e.hash, d.agent_id, "
    "d.agent_version, d.record FROM audit_events e JOIN decisions d ON d.id = e.decision_id"
)


def _joined(row: Mapping[str, Any]) -> dict[str, Any]:
    return {**row, "payload": json.loads(row["payload"]), "record": _record(row["record"])}


# -- searches (core/query.py) ----------------------------------------------------------------
# A refused input: the stored `refused` flag. The same predicate on the same column as
# `task_fhir.task_status`, so that what a FHIR Task renders and what a search on its status finds
# cannot disagree (a test checks both on every kind).
_REFUSED = "(d.refused = 1)"
_STATES = {
    "refused": _REFUSED,
    "pending": f"(d.review_status = 'pending' AND NOT {_REFUSED})",
    "final": f"(d.review_status <> 'pending' AND NOT {_REFUSED})",
}
# When the last event that changed a decision's result was chained: its Task's lastUpdated.
_UPDATED = (
    "(SELECT v.created_at FROM audit_events v WHERE v.decision_id = d.id AND v.event IN ("
    + ", ".join(f"'{kind}'" for kind in RESULT_EVENTS)
    + ") ORDER BY v.seq DESC LIMIT 1)"
)


def _workflow_run_sql(values: list[Any]) -> tuple[str, list[Any]]:
    """A decision's workflow run: `workflow_run_id` when linked, else its own `id` (never
    `COALESCE`, so Postgres uses the partial index on `workflow_run_id` and the primary key on
    `id`)."""
    if len(values) == 1:
        return "(d.workflow_run_id = ? OR (d.workflow_run_id IS NULL AND d.id = ?))", [
            values[0],
            values[0],
        ]
    marks = ", ".join("?" for _ in values)
    return (
        f"(d.workflow_run_id IN ({marks}) OR (d.workflow_run_id IS NULL AND d.id IN ({marks})))",
        [*values, *values],
    )


# What each field a query may name is in SQL: a column (or expression), a pair of columns,
# one predicate per value (the states), or a builder for a predicate binding each value twice.
_Field = str | tuple[str, str] | Mapping[str, str] | Callable[[list[Any]], tuple[str, list[Any]]]
_DECISION_SQL: dict[str, _Field] = {
    "id": "d.id",
    "workflow_run": _workflow_run_sql,
    "outcome": "d.outcome",
    "priority": "d.priority",
    "agent": ("d.agent_id", "d.agent_version"),
    "state": _STATES,
    "created": "d.created_at",
    "updated": _UPDATED,
}
_EVENT_SQL: dict[str, _Field] = {
    "event": ("e.decision_id", "e.seq"),
    "decision": "e.decision_id",
    "kind": "e.event",
    "recorded": "e.created_at",
}


def _conditions(
    where: Sequence[Sequence[Atom]], fields: Mapping[str, _Field]
) -> tuple[list[str], list[Any]]:
    """A query's conditions as SQL (ANDed by the caller), with their parameters."""
    clauses: list[str] = []
    params: list[Any] = []
    for condition in where:
        parts = []
        for atom in condition:
            sql, values = _atom(atom, fields[atom.field])
            parts.append(sql)
            params += values
        clauses.append(f"({' OR '.join(parts)})" if parts else "1 = 0")
    return clauses, params


def _atom(atom: Atom, target: _Field) -> tuple[str, list[Any]]:
    if isinstance(atom, Within):
        assert isinstance(target, str), atom.field
        sides = [(f"{target} >= ?", atom.low), (f"{target} < ?", atom.high)]
        present = [(sql, value) for sql, value in sides if value is not None]
        inside = " AND ".join(sql for sql, _ in present) or "1 = 1"
        return (f"NOT ({inside})" if atom.outside else f"({inside})"), [v for _, v in present]
    values = sorted(atom.values, key=repr)  # a stable statement for a given query
    if not values:
        return "1 = 0", []
    if callable(target):
        return target(values)
    if isinstance(target, str):
        return f"{target} IN ({', '.join('?' for _ in values)})", values
    if isinstance(target, tuple):
        pairs = " OR ".join(f"({target[0]} = ? AND {target[1]} = ?)" for _ in values)
        return f"({pairs})", [part for pair in values for part in _pair(pair)]
    return f"({' OR '.join(target[str(value)] for value in values)})", []


def _pair(value: Hashable) -> tuple[Any, Any]:
    if not (isinstance(value, tuple) and len(value) == 2):
        raise ValueError(f"expected a pair, got {value!r}")
    return value[0], value[1]


def _page(db: _Session, sql: str, params: Sequence[Any], limit: int) -> list[dict[str, Any]]:
    """Up to `limit` rows and one more (whether there is a next page), or none for 0."""
    return db.all(sql, (*params, limit + 1)) if limit > 0 else []


def _total(db: _Session, sql: str, params: Sequence[Any]) -> int:
    row = db.one(sql, params)
    return int(row["n"]) if row else 0


def _followed_by(db: _Session, decision_ids: Sequence[str]) -> dict[str, int]:
    """How many decisions joined the workflow run each id in `decision_ids` began (ADR-0030):
    only ids with at least one follower, scoped to this request's organization."""
    if not decision_ids:
        return {}
    scope, scoped = _scope()
    marks = ", ".join("?" for _ in decision_ids)
    rows = db.all(
        f"SELECT d.workflow_run_id, COUNT(*) AS n FROM decisions d "
        f"WHERE d.workflow_run_id IN ({marks}) AND {scope} GROUP BY d.workflow_run_id",
        (*decision_ids, *scoped),
    )
    return {str(row["workflow_run_id"]): int(row["n"]) for row in rows}


def _row(row: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["record"] = _record(item["record"])
    if item["human_override"] is not None:
        item["human_override"] = bool(item["human_override"])
    if item.get("after_ids") is not None:
        item["after_ids"] = json.loads(item["after_ids"])
    return item


def _take_evidence(record: dict[str, Any]) -> dict[str, list[str]]:
    """Empty each answer's evidence in a record about to be stored; what there was, by question
    (only questions that had some)."""
    taken: dict[str, list[str]] = {}
    for question, answer in record["answers"].items():
        if answer.get("evidence"):
            taken[question] = answer["evidence"]
        answer["evidence"] = []
    return taken


def _give_evidence(record: dict[str, Any], evidence: Mapping[str, list[str]]) -> None:
    """Put sealed evidence back into the record it was taken from, for a reader."""
    for question, given in evidence.items():
        if question in record["answers"]:
            record["answers"][question]["evidence"] = given


def _held_input(item: Mapping[str, Any]) -> bool:
    """Whether an item's record holds its input itself: kept under PHI mode `off`, with its
    answers' evidence, which can quote it (`record`)."""
    record = item.get("record")
    return isinstance(record, dict) and record.get("input") is not None


def _withhold(record: dict[str, Any]) -> None:
    """A record without its input and its answers' evidence, which can quote it."""
    record["input"] = None
    for answer in (record.get("answers") or {}).values():
        if isinstance(answer, dict) and answer.get("evidence"):
            answer["evidence"] = []


def _unsaid_erasures(
    items: Sequence[dict[str, Any]], emptied: set[str]
) -> list[tuple[dict[str, Any], set[str]]]:
    """Each item with `events` that hold a note now empty (`emptied`) and no `note.erased` for
    it, with those notes: erased since the events were read, or emptied with no event."""
    found = []
    for item in items:
        noted, said = set(), set()
        for event in item.get("events") or ():
            if isinstance(ref := event["payload"].get("note_ref"), Mapping):
                noted.add(str(ref.get("id")))
            elif event["event"] == actions.NOTE_ERASED:
                said.add(str(event["payload"].get("note_id")))
        if missed := (noted & emptied) - said:
            found.append((item, missed))
    return found


def _show_note(event: dict[str, Any], views: Mapping[str, tuple[str, str | None]]) -> None:
    """An event's note as `reveal_inputs` shows it (`note`, `note_status`), if it has one."""
    ref = event["payload"].get("note_ref")
    if isinstance(ref, Mapping):
        # A missing row (never deleted, only emptied) is for `verify --notes` to report.
        event["note_status"], event["note"] = views.get(str(ref.get("id")), ("missing", None))


def _show_own_note(item: dict[str, Any], views: Mapping[str, tuple[str, str | None]]) -> None:
    """A rating's note (kept under the rating's id), as `reveal_inputs` shows it."""
    item["note_status"], item["note"] = views.get(str(item["id"]), (None, None))
