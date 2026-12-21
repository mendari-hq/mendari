# SPDX-License-Identifier: Apache-2.0
"""Replays (ADR-0037, section 2, point 7): an answer rebuilt from what the store keeps, for a
request sent again with its idempotency key, saying what it cannot rebuild and why.

No answer is stored: storing it would keep the drafts, the arguments, the evidence and the
secrets shown once, against the PHI mode and against erasure. So a replay reads the request's
results as they were first recorded: a decision from its record, its actions from their
`action.proposed` events (as first answered, not as they stand now), its held texts from their
notes while a person still awaits them. A replay never opens sealed material (opening is a
reader's chained read), and a plain note an earlier `off` period left is not opened outside
`off`. Where something is not rebuilt, `unavailable` names it with one of `NOT_REPLAYED`'s
reasons.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, Literal, get_args

from mendari.core import actions, tenancy
from mendari.core.audit._base import _commitment_salt, _parsed, _record, _scope
from mendari.core.audit._fhir_replay import DecisionReplay, original, proposal_note
from mendari.core.audit._notes import _commitment, _Notes
from mendari.core.audit._schema import TEXT_HELD
from mendari.core.db import GUARD, MAX_WRITE_PARAMETERS, Read, Session, Write
from mendari.core.idempotency import Claim, Created, IdempotencyKeys, Replay, Why, claimed
from mendari.core.log.tiles import before_log
from mendari.core.spec import Effect
from mendari.log_format import DECISION_CREATED, event_hash


class _Replays(_Notes):
    @property
    def idempotency(self) -> IdempotencyKeys:
        """The store's idempotency keys (`core/idempotency.py`), on its database."""
        return IdempotencyKeys(self._db)

    def keyed(self, result_kind: str) -> Claim | None:
        """The request's key, if it has one for a result of `result_kind` reserved in its one
        chained write: what a converted site reserves in its list (`key_written`), its opening
        reading the database's time for it (`IdempotencyKeys.now_read`, its last read)."""
        claim = claimed(result_kind)
        return claim if claim is not None and claim.in_write else None

    def key_reads(self, claim: Claim | None) -> list[Read]:
        """The read a keyed converted site's opening ends with: the database's time."""
        return [] if claim is None else [self.idempotency.now_read(claim)]

    def key_lookup(self, claim: Claim | None, read: Read) -> Read:
        """Read a single unlocked result with its key in one opening row.

        The result columns must have distinct names from those of a key. For
        keyed requests they are NULL if the result row no longer exists.
        """
        if claim is None:
            return read
        if read.lock:
            raise ValueError("a locked read cannot be joined to a key lookup")
        lookup = self.idempotency.now_read(claim)
        return Read(
            f"SELECT k.*, d.* FROM ({lookup.sql}) k LEFT JOIN ({read.sql}) d ON 1 = 1",
            (*lookup.params, *read.params),
        )

    def key_written(
        self, db: Any, claim: Claim | None, answered: Sequence[str], *, read: int = -1
    ) -> list[Write]:
        """The reservation a keyed converted site's list starts with (its guard), stamped with
        the time its opening read, last unless `read` says which; none without a key."""
        if claim is None:
            return []
        return [self.idempotency.reservation(claim, answered, int(db.found[read][0]["now"]))]

    def key_settled(self, db: Any, claim: Claim | None, answered: Sequence[str]) -> None:
        """Once a keyed converted site committed: `KeyRaced` where its reservation was short
        (nothing of it written), else its key committed with it."""
        if claim is not None:
            claim.unconfirmed = db.counts is None
            IdempotencyKeys.settled(claim, answered, fenced=db.fenced or claim.unconfirmed)

    def commit_event(
        self,
        db: Any,
        claim: Claim | None,
        event: Mapping[str, Any],
        changes: Sequence[Write],
        *,
        digests: tuple[str, ...] = (),
    ) -> None:
        """Commit a result's immutable event reference in the same transaction as its rows."""
        if any(
            len(value) != 64 or any(c not in "0123456789abcdef" for c in value) for value in digests
        ):
            raise ValueError("a replay reference must be a SHA-256 digest")
        answered = (event["decision_id"], event["prev_hash"], event["hash"], *digests)
        if claim is not None:
            changes = [replace(change, when=GUARD) for change in changes]
        db.commit_with([*self.key_written(db, claim, answered), *changes], "")
        self.key_settled(db, claim, answered)

    def replay_removal(self, ids: Sequence[str], org: str, kind: str) -> Replay | None:
        """A successful 204 is a fact about one event, not the current state of its row."""
        event = self.replay_event(ids, kind, org, administrative=True)
        return Replay({}) if event is not None else None

    def replay_hook(self, ids: Sequence[str], org: str) -> list[DecisionReplay] | None:
        """The complete ordered prefix, or none if any decision is gone.

        Read all subjects, original creation events and erasures in one snapshot.
        Cards need neither receipts, notes, review state nor any retained evidence.
        """
        if not ids:
            return []
        marks = ", ".join("?" for _ in ids)
        with self._db.snapshot() as db:
            rows = db.all(
                "SELECT d.id, d.org, d.record, d.refused, d.confidence, d.agent_id, "
                "d.agent_version, d.agent_digest, e.event, e.payload, e.hash, e.prev_hash, "
                "e.created_at FROM decisions d JOIN audit_events e ON e.decision_id = d.id "
                f"WHERE d.org = ? AND d.id IN ({marks}) AND e.event = ? "
                "AND NOT EXISTS (SELECT 1 FROM audit_events x WHERE x.decision_id = d.id "
                "AND x.event IN ('input.erased', 'input.purged'))",
                (org, *ids, DECISION_CREATED),
            )
        by_id = {row["id"]: row for row in rows}
        if len(rows) != len(ids) or set(by_id) != set(ids):
            return None
        histories = []
        for subject in ids:
            row = by_id[subject]
            record = _record(row["record"])
            event = {k: row[k] for k in ("event", "hash", "prev_hash", "created_at")}
            event["payload"] = json.loads(row["payload"])
            if not isinstance(event["payload"], dict):
                return None
            history = original(row, record, [event])
            if history is None:
                return None
            record.pop("input", None)
            for answer in record["answers"].values():
                answer["evidence"] = []
            history.body = record
            histories.append(history)
        return histories

    def replay_decision(
        self,
        decision_id: str,
        *,
        tokens: bool = False,
        fhir: Literal["json", "bundle"] | None = None,
    ) -> DecisionReplay | None:
        """A decision's answer as `/decide` first gave it, rebuilt from its record, its events
        and its notes (ADR-0037, section 2, point 7). None: no such decision (another
        organization's included). `tokens`: the deployment signs release tokens, which a replay
        never carries. FHIR never carries drafts or tokens, and the operation's Bundle
        also has no action arguments. Read the original creation history in this same snapshot."""
        scope, scoped = _scope()
        with self._db.snapshot() as db:
            row = db.one(
                "SELECT id, org, record, review_status, refused, confidence, agent_id, "
                "agent_version, agent_digest FROM decisions d "
                f"WHERE d.id = ? AND {scope}",
                (decision_id, *scoped),
            )
            if row is None:
                return None
            events = [
                {**event, "payload": json.loads(event["payload"])}
                for event in db.all(
                    # Each with its leaf in the log, where it has one (ADR-0039): the replay's
                    # receipt, pending or full, from this read (`created`).
                    "SELECT e.seq, e.event, e.payload, e.hash, e.prev_hash, e.created_at, l.leaf, "
                    "(SELECT b.seq FROM log_leaves b WHERE b.leaf = 0) AS opened "
                    "FROM audit_events e LEFT JOIN log_leaves l ON l.seq = e.seq AND l.leaf > 0 "
                    "WHERE e.decision_id = ? ORDER BY e.seq",
                    (decision_id,),
                )
            ]
            if fhir and any(not isinstance(event["payload"], dict) for event in events):
                return None
            refs = [
                str(event["payload"]["note_ref"]["id"])
                for event in events
                if (
                    fhir is None
                    or (
                        fhir == "json"
                        and event["event"] == actions.PROPOSED
                        and event["payload"].get("source") == "answer"
                    )
                )
                and isinstance(event["payload"].get("note_ref"), Mapping)
            ]
            marks = ", ".join("?" for _ in refs)
            notes = (
                {
                    str(note["id"]): note
                    for note in db.all(
                        "SELECT id, decision_id, org, event, sealed FROM notes "
                        f"WHERE decision_id = ? AND org = ? AND id IN ({marks})",
                        (decision_id, row["org"], *refs),
                    )
                }
                if refs
                else {}
            )
            sealed_details = db.one(
                "SELECT details IS NOT NULL AS has_evidence FROM decision_inputs "
                "WHERE decision_id = ?",
                (decision_id,),
            )
        record: dict[str, Any] = _record(row["record"])
        replay = DecisionReplay(body={}) if fhir is None else original(row, record, events)
        if replay is None:
            return None
        created = next((e for e in events if e["event"] == DECISION_CREATED), None)
        # Not one chained before the log was opened: that has no receipt (`before_log`).
        if created is not None and not before_log(
            created["seq"], created["leaf"], created["opened"]
        ):
            replay.created = Created(str(created["hash"]), created["leaf"] is not None)
        if any(
            event["event"] == "input.erased" or (fhir and event["event"] == "input.purged")
            for event in events
        ):
            replay.gone = True
            return replay
        held_input = record.pop("input", None) is not None
        if not held_input and any(
            (answer or {}).get("evidence") == []
            for answer in (record.get("answers") or {}).values()
        ):
            if sealed_details is not None and sealed_details["has_evidence"]:
                replay.unavailable["evidence"] = "sealed"
            elif not fhir or sealed_details is None:
                replay.unavailable["evidence"] = "not_kept"
        if fhir and held_input and self.phi.mode != "off":
            for answer in record["answers"].values():
                if answer.get("evidence"):
                    replay.unavailable["evidence"] = "not_kept"
                    answer["evidence"] = []
        if record.get("input_issues"):
            replay.unavailable["input_issues.resource"] = "not_kept"
            if fhir and replay.refused:
                replay.unavailable["reasons"] = "not_kept"
        reviewed = row["review_status"] not in ("pending", "not_required")
        proposed = [e for e in events if e["event"] == actions.PROPOSED]
        answered = [e for e in proposed if e["payload"].get("source") != "request"]
        if answered and fhir != "bundle":
            shown, why = [], None
            for event in answered:
                payload = event["payload"]
                # An action's arguments are carried as its drafts are while a person awaits
                # the decision, and after its review are what the mode keeps of them
                # (`not_kept` where a plain note held them: ADR-0037, section 2, point 7).
                if fhir:
                    proposal = proposal_note(
                        payload.get("note_ref"),
                        notes,
                        row["org"],
                        allow_plain=self.phi.mode == "off" and not reviewed,
                    )
                    if proposal is None:
                        return None
                    text, why_not = proposal
                else:
                    text, why_not = self._replayed_note(payload.get("note_ref"), notes, False)
                    if reviewed and text is not None:
                        text, why_not = None, "not_kept"
                item = _action(payload)
                if fhir and item["reason"] == "invalid_arguments":
                    replay.unavailable["actions.problems"] = "not_kept"
                if fhir and item["name"] is None:
                    if text is None:
                        replay.unavailable["actions.name"] = why_not
                    else:
                        item["name"] = json.loads(text)["name"]
                if text is not None:
                    item["arguments"] = json.loads(text).get("arguments", {})
                else:
                    why = why or why_not
                shown.append(item)
            record["actions"] = shown
            if why is not None:
                replay.unavailable["actions.arguments"] = why
            if tokens and any(
                item["disposition"] == "released" and "check" in item for item in shown
            ):
                # A release token is never replayed (ADR-0037, section 4, point 4): asking for
                # the action again judges the stops now and makes a fresh one.
                replay.unavailable["actions.release"] = "not_replayed"
        held = [e for e in events if e["event"] == TEXT_HELD]
        if held and not fhir:
            drafts: dict[str, str] = {}
            why = None
            for event in held:
                payload = event["payload"]
                text, why_not = self._replayed_note(payload.get("note_ref"), notes, reviewed)
                if text is not None:
                    drafts[str(payload["output"])] = text
                else:
                    why = why or why_not
            if drafts:
                record["outputs"] = drafts
            if why is not None:
                replay.unavailable["outputs"] = why
        replay.body = record
        return replay

    def _replayed_note(
        self, ref: Any, notes: Mapping[str, Mapping[str, Any]], reviewed: bool
    ) -> tuple[str | None, Why]:
        """A note's text a replay may carry, or why not: once a person gave the decision their
        verdict (`reviewed`); erased; sealed under `encrypt` (never opened by a replay); kept
        plain by an earlier `off` period and read outside `off`, or never kept (`not_kept`)."""
        if reviewed:
            return None, "reviewed"
        if not isinstance(ref, Mapping):
            return None, "not_kept"
        note = notes.get(str(ref.get("id")))
        if note is None:
            return None, "not_kept"
        if note["sealed"] is None:
            return None, "erased"
        sealed = str(note["sealed"])
        if not sealed.startswith("{"):
            return None, "sealed"
        if self.phi.mode != "off":
            return None, "not_kept"
        body = _parsed(sealed)
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            return None, "not_kept"
        salt = _commitment_salt(body.get("salt"))
        if salt is None or _commitment(salt, body["text"]) != ref.get("sha256"):
            return None, "not_kept"
        return str(body["text"]), "not_kept"

    def replay_event(
        self, ids: Sequence[str], kind: str, org: str, *, administrative: bool = False
    ) -> dict[str, Any] | None:
        """Find an exact decision event using its unique predecessor and verify its binding."""
        if len(ids) != 3:
            return None
        decision_id, before, expected = ids
        scope, scoped = _scope()
        if administrative and tenancy.current() not in (None, org):
            return None
        with self._db.snapshot() as db:
            if administrative:
                row = db.one(
                    "SELECT payload, created_at, hash FROM audit_events "
                    "WHERE prev_hash = ? AND decision_id = ? AND event = ?",
                    (before, decision_id, kind),
                )
            else:
                row = db.one(
                    "SELECT e.payload, e.created_at, e.hash FROM audit_events e "
                    "JOIN decisions d ON e.decision_id = d.id "
                    "WHERE e.prev_hash = ? AND e.decision_id = ? AND e.event = ? "
                    f"AND d.org = ? AND {scope}",
                    (before, decision_id, kind, org, *scoped),
                )
        if not row or row["hash"] != expected:
            return None
        if event_hash(before, decision_id, kind, row["payload"], row["created_at"]) != expected:
            return None
        try:
            payload = json.loads(row["payload"])
        except (ValueError, RecursionError):
            return None
        if not isinstance(payload, dict) or payload.get("org") != org:
            return None
        return {"payload": payload, "created_at": row["created_at"]}

    def _with_note(
        self, db: Session, reply: Replay, decision_id: str, org: str, kind: str
    ) -> Replay:
        ref = reply.body.get("note_ref")
        if not isinstance(ref, dict):
            return reply
        note_id = ref["id"]
        row = db.one(
            "SELECT id,decision_id,sealed FROM notes WHERE id = ? AND decision_id = ? "
            "AND org = ? AND event = ?",
            (note_id, decision_id, org, kind),
        )
        text, why = self._replayed_note(ref, {note_id: row} if row else {}, False)
        reply.body["note"] = text
        if text is None:
            reply.unavailable["note"] = why
        return reply

    def replay_feedback(self, ids: Sequence[str], org: str) -> Replay | None:
        """Keep the original rating and recorder, regardless of a later correction."""
        event = self.replay_event(ids, "feedback.recorded", org)
        if event is None:
            return None
        payload = dict(event["payload"])
        payload.pop("org")
        decision = ids[0]
        given = payload["feedback_id"]
        with self._db.snapshot() as db:
            row = db.one(
                "SELECT f.created_at FROM feedback f JOIN decisions d ON d.id = f.decision_id "
                "WHERE f.id = ? AND f.decision_id = ? AND d.org = ?",
                (given, decision, org),
            )
            if not row:
                return None
            reply = Replay(
                {"id": given, "decision_id": decision, "created_at": row["created_at"], **payload}
            )
            return self._with_note(db, reply, decision, org, "feedback.recorded")

    def replay_erasure(self, ids: Sequence[str], org: str) -> Replay | None:
        """Only the original, contiguous erasure group. No reads of kept notes or input."""
        if len(ids) != 4:
            return None
        decision, before, last, expected = ids
        scope, scoped = _scope()
        limit = MAX_WRITE_PARAMETERS // 7
        with self._db.snapshot() as db:
            source = db.one(
                f"SELECT record FROM decisions d WHERE d.id = ? AND d.org = ? AND {scope}",
                (decision, org, *scoped),
            )
            if source is None:
                return None
            # Both boundaries use the unique predecessor index. A later note and a
            # second erasure have no bearing on this answer.
            rows = db.all(
                "SELECT prev_hash, hash, event, payload, created_at FROM audit_events "
                "WHERE decision_id = ? AND seq BETWEEN "
                "(SELECT seq FROM audit_events WHERE prev_hash = ?) AND "
                "(SELECT seq FROM audit_events WHERE prev_hash = ?) ORDER BY seq LIMIT ?",
                (decision, before, last, limit + 1),
            )
        try:
            record = _record(source["record"])
        except (ValueError, TypeError, AttributeError):  # malformed, or not text
            return None
        if not isinstance(record, dict) or not rows or len(rows) > limit:
            return None
        if rows[-1]["hash"] != expected or rows[-1]["prev_hash"] != last:
            return None
        notes: list[str] = []
        erased_input = False
        who = None
        for row in rows:
            kind = row["event"]
            if (
                erased_input
                or row["prev_hash"] != before
                or row["hash"]
                != event_hash(before, decision, kind, row["payload"], row["created_at"])
            ):
                return None
            before = row["hash"]
            payload = _parsed(row["payload"])
            if not isinstance(payload, dict) or payload.pop("org", None) != org:
                return None
            if kind == "note.erased" and isinstance(payload.get("note_id"), str):
                notes.append(payload.pop("note_id"))
            elif kind == "input.erased":
                erased_input = True
            else:
                return None
            if set(payload) != {"reason", "erased_by"} or (who is not None and who != payload):
                return None
            who = payload
        assert who is not None
        return Replay(
            {
                "decision_id": decision,
                "input": erased_input,
                "notes": notes,
                **who,
                "erased_at": rows[0]["created_at"],
                "still_in_chain": record.get("input") is not None,
            }
        )

    def replay_review(self, ids: Sequence[str], org: str) -> Replay | None:
        """An entire review group, bounded by the original transaction and its two hashes."""
        if len(ids) != 3:
            return None
        decision, before, expected = ids
        scope, scoped = _scope()
        # A single review commits seven bound columns per chained event.
        limit = MAX_WRITE_PARAMETERS // 7
        with self._db.snapshot() as db:
            rows = db.all(
                "SELECT e.prev_hash,e.hash,e.event,e.payload,e.created_at,d.resolved_at "
                "FROM audit_events e JOIN decisions d ON d.id=e.decision_id "
                "WHERE e.decision_id=? AND e.event IN "
                "('review.resolved','output.resolved','action.resolved') "
                f"AND d.org=? AND {scope} ORDER BY e.seq LIMIT ?",
                (decision, org, *scoped, limit + 1),
            )
            if not rows or len(rows) > limit or rows[-1]["hash"] != expected:
                return None
            answer: dict[str, Any] = {}
            for i, row in enumerate(rows):
                kind = row["event"]
                if (kind == "review.resolved") != (i == 0) or row["prev_hash"] != before:
                    return None
                if row["hash"] != event_hash(
                    before, decision, kind, row["payload"], row["created_at"]
                ):
                    return None
                before = row["hash"]
                payload = _parsed(row["payload"])
                if not isinstance(payload, dict) or payload.pop("org", None) != org:
                    return None
                if i == 0:
                    answer = {"id": decision, "resolved_at": row["resolved_at"], **payload}
                elif kind == "output.resolved":
                    answer.setdefault("outputs", []).append(
                        {"name": payload["output"], "verdict": payload["verdict"]}
                    )
                else:
                    answer.setdefault("actions", []).append(
                        {
                            "id": payload["action_id"],
                            **{key: payload[key] for key in ("name", "effect", "disposition")},
                            "reason": actions.shown_reason(payload),
                        }
                    )
            return self._with_note(db, Replay(answer), decision, org, "review.resolved")

    def replay_action(
        self,
        decision_id: str,
        action_id: str,
        *,
        tokens: bool = False,
        judged: tuple[str, str] | None = None,
    ) -> Replay | None:
        """An action's answer as `/actions` first gave it (its `action.proposed`), never as it
        stands now: its id, disposition and reason. None: no such action. `tokens`: the
        deployment signs release tokens, which a replay never carries. `judged`: the disposition
        and the reason its key's row holds, which the answer gave when they are not the
        proposal's; `text_erased` is stored as `not_named` (`actions.stored_reason`), and the
        action's own resolution, which is final, says which it was."""
        scope, scoped = _scope()
        with self._db.session(exclusive=False) as db:
            found = db.all(
                "SELECT e.event, e.payload FROM audit_events e "
                "JOIN decisions d ON d.id = e.decision_id "
                f"WHERE e.decision_id = ? AND e.event IN (?, ?) AND {scope} ORDER BY e.seq",
                (decision_id, actions.PROPOSED, actions.RESOLVED, *scoped),
            )
        said = [(event["event"], json.loads(event["payload"])) for event in found]
        mine = [(kind, payload) for kind, payload in said if payload.get("action_id") == action_id]
        for kind, payload in mine:
            if kind == actions.PROPOSED:
                body = {
                    "id": action_id,
                    "decision_id": decision_id,
                    **{
                        key: payload.get(key)
                        for key in ("name", "effect", "disposition", "reason", "arguments_hash")
                    },
                    **_checked(payload),
                }
                if judged is not None:
                    body["disposition"], body["reason"] = judged
                    shown = {actions.shown_reason(p) for k, p in mine if k == actions.RESOLVED}
                    if judged[1] == "not_named" and actions.TEXT_ERASED in shown:
                        body["reason"] = actions.TEXT_ERASED
                replay = Replay(body=body)
                if tokens and body["disposition"] == "released" and "check" in body:
                    replay.unavailable["release"] = "not_replayed"  # ask again for a fresh one
                return replay
        return None

    def replay_effect(self, decision_id: str, kind: str, ident: str) -> Replay | None:
        """An online action's start (`kind` `action.started`, by its `start_id`) or receipt
        (`action.effected`, by its `receipt_id`) as its route first answered it, from its
        event (ADR-0037, section 5). None: no such event."""
        field = "start_id" if kind == actions.STARTED else "receipt_id"
        scope, scoped = _scope()
        with self._db.session(exclusive=False) as db:
            found = db.all(
                "SELECT e.payload, e.created_at FROM audit_events e "
                "JOIN decisions d ON d.id = e.decision_id "
                f"WHERE e.decision_id = ? AND e.event = ? AND {scope} ORDER BY e.seq",
                (decision_id, kind, *scoped),
            )
        for event in found:
            payload = json.loads(event["payload"])
            if payload.get(field) == ident:
                return Replay(body=effect_answer(decision_id, kind, payload, event["created_at"]))
        return None

    def replay_hold(self, hold_id: str, *, lifted: bool) -> Replay | None:
        """A hold as it was set (or, `lifted`, as it was lifted): its row."""
        scope, scoped = _scope()
        with self._db.session(exclusive=False) as db:
            row = db.one(
                f"SELECT d.* FROM automation_holds d WHERE d.id = ? AND {scope}",
                (hold_id, *scoped),
            )
        if row is None:
            return None
        hold = dict(row)
        if not lifted:
            for key in ("lifted_at", "lifted_by"):
                hold.pop(key, None)
        return Replay(body=hold)


def action_kind(answer: Mapping[str, Any]) -> str:
    """The finite result of this ask. No arguments or display text in a key row."""
    disposition, reason = answer["disposition"], actions.stored_reason(answer["reason"])
    if disposition not in get_args(actions.Disposition) or reason not in get_args(actions.Reason):
        raise ValueError("unrecognized action judgment")
    check = _checked(answer).get("check", "none")
    return f"action/1/{disposition}/{reason}/{check}"


def _action(payload: Mapping[str, Any]) -> dict[str, Any]:
    """An action proposed with an answer, as that answer showed it (`ActionResult.to_dict`),
    from its chained payload: its arguments are put back where a replay may carry them."""
    return {
        "id": payload.get("action_id"),
        "name": payload.get("name"),
        "effect": payload.get("effect"),
        "disposition": payload.get("disposition"),
        "reason": payload.get("reason"),
        "arguments": {},
        "arguments_hash": payload.get("arguments_hash"),
        **_checked(payload),
    }


def _checked(payload: Mapping[str, Any]) -> dict[str, Any]:
    """A declared action's `check`, as its answer gave it (`policy.check_of` of its effect)."""
    from mendari.core.policy import check_of  # here: the store loads no provider

    effect = payload.get("effect")
    if payload.get("name") is None or effect not in tuple(Effect):
        return {}
    return {"check": check_of(Effect(effect))}


def replays_of(found: Sequence[Replay | None]) -> list[Replay]:
    """The replays found, in order (a request of several parts)."""
    return [replay for replay in found if replay is not None]


def effect_answer(
    decision_id: str, kind: str, payload: Mapping[str, Any], at: Any
) -> dict[str, Any]:
    """A start's or a receipt's answer, from its chained payload: ids, codes and when."""
    if kind == actions.STARTED:
        return {
            "start_id": payload.get("start_id"),
            "action_id": payload.get("action_id"),
            "decision_id": decision_id,
            "check": "online",
            "started_at": at,
        }
    return {
        "receipt_id": payload.get("receipt_id"),
        "start_id": payload.get("start_id"),
        "action_id": payload.get("action_id"),
        "decision_id": decision_id,
        "outcome": payload.get("outcome"),
        "recorded_at": at,
    }
