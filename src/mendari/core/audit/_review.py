# SPDX-License-Identifier: Apache-2.0
"""The review queue: a person's final label on a decision that awaits one
(`resolve_review`), with the verdicts on its held texts and the release or denial of its
held actions; an action asked about after the decision; and a downstream outcome."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from mendari.core import actions, tenancy
from mendari.core.audit._base import _now, _record, _scope
from mendari.core.audit._decisions import (
    _decision_found,
    _decision_read,
    _Decisions,
    _events_found,
    _events_of,
    _events_read,
    _followed_by,
    _row,
    _texts,
    _with_actions,
    _with_outputs,
)
from mendari.core.audit._order import _legacy
from mendari.core.audit._replay import action_kind, effect_answer
from mendari.core.audit._schema import SYSTEM_ID, TEXT_HELD, TEXT_RESOLVED, VERDICTS, QuestionLabels
from mendari.core.audit._write import Stops
from mendari.core.db import GUARD, Read, Update, When, Write
from mendari.errors import AgentNotFoundError, AuthError, EffectRefused, ReviewError

# A start with no receipt this long after it is listed as unresolved (ADR-0037, section 5), and
# how many of the most recent events of each kind the list reads.
UNRESOLVED_AFTER = timedelta(hours=1)
UNRESOLVED_READ = 500


class _Review(_Decisions):
    def resolve_review(
        self,
        decision_id: str,
        *,
        final_label: str,
        reviewer: str,
        note: str | None = None,
        labels: QuestionLabels | None = None,
        deny_actions: Sequence[str] = (),
        texts: Mapping[str, str] | None = None,
        release_actions: Sequence[str] = (),
    ) -> dict[str, Any]:
        """A human confirms or corrects a HUMAN_REVIEW / ABSTAIN decision with one of the labels
        of its primary question (`_check_label`). A note is kept apart from the chain (`notes`);
        the answer repeats it to whoever wrote it.

        The decision's held texts (ADR-0027) each get a verdict with it, in the same
        transaction, one `output.resolved` each: `texts` names exactly the held texts, each
        `release` or `withhold`, whether or not the text was kept. One left out, a name the
        decision does not hold or another value refuses the whole review (`_verdicts`); a
        decision that holds none takes no `texts`. A kept text nobody can read is not released:
        one erased before this review, or one this deployment cannot open (`actions.unopened`).
        `release` for it refuses the whole review (`_unread_refused`); `withhold` is taken. A
        text that was never kept takes either: its reviewer reads it where the caller shows it.

        The decision's held actions (spec §13.8) are resolved with it too, one `action.resolved`
        each. A label that is not the recommendation denies them all. `deny_actions` names held
        actions (by id) the reviewer refuses while confirming the label, so refusing an action
        never takes a false override: each is denied (`reviewer_denied`) and `human_override`
        says what it always said. Confirming the label releases the others, but some only by
        name: a held action whose arguments can hold free text (its proposal's `free_text`),
        one a caller asked for after the decision was made (`source: request`: the reviewer
        may never have been shown it), and every held action once a text is withheld (a
        manifest does not say which action uses which text), is released only when
        `release_actions` names it, and denied otherwise (`not_named`). A held action whose
        kept name and arguments were erased while it waited (its `note.erased` is among the
        events read under the lock) is never released: confirming the label denies it
        (`text_erased`, chained beside a reason 0.6.0 knows: `actions.stored_reason`). One
        whose kept text this deployment cannot open is not released either, and a review is
        final while the text may be opened again: confirming the label without naming it in
        `deny_actions` refuses the whole review, so nothing is denied unsaid. An id in
        `deny_actions` or `release_actions` that is no held action of this decision, one in
        both, or one in `release_actions` whose text was erased or cannot be opened, refuses
        the whole review.

        Whether each note opens is found before the chain's lock (`_notes_opened`), and the
        erasures are read under it: one that committed first is never missed.

        Every refusal comes before anything is written. The answer has `outputs` only when
        texts were held, and `actions` only when actions were."""
        if not reviewer.strip():
            raise ReviewError("a reviewer identity is required")
        note = self._may_keep(note)
        denied, named = set(deny_actions), set(release_actions)
        claim = self.keyed("review")
        seen, opened = self._notes_opened(decision_id)
        reads = [
            _decision_read(self._db.kind, decision_id),
            _events_read([decision_id]),
            *self._note_reads(),
            *self.key_reads(claim),
        ]
        # The decision, its events and the facts a note needs, in the opening; its resolution,
        # the note and every event of the review in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            found, events_found, *noted = db.found[:4]
            if not found:
                raise ReviewError(f"unknown decision {decision_id}")
            row = _row(found[0])
            if row["review_status"] != "pending":
                raise ReviewError(f"decision {decision_id} is not awaiting review")
            _check_label(row["agent_id"], row["record"], final_label, labels)
            # Overriding means disagreeing with a recommendation; an abstention made none.
            recommendation = row["recommendation"]
            override = None if recommendation is None else recommendation != final_label
            events = _events_found(events_found, [decision_id])[decision_id]
            late = _noted(events, seen, opened)
            written = _texts(events)
            verdicts = _verdicts(decision_id, [text["name"] for text in written], texts)
            _unread_refused(written, verdicts)
            held = actions.held(actions.state(events))
            holds = {action["id"] for action in held}
            if denied - holds:
                raise ReviewError("deny_actions names an action this decision does not hold")
            if named - holds:
                raise ReviewError("release_actions names an action this decision does not hold")
            if named & denied:
                raise ReviewError("an action is named in both release_actions and deny_actions")
            erased = {action["id"] for action in held if actions.erased(action)}
            if named & erased:
                raise ReviewError(
                    "release_actions names an action whose text was erased before this review "
                    f"({', '.join(sorted(named & erased))}), so nobody can read what it would "
                    "release. Leave it out of release_actions: confirming the label then denies "
                    "it (text_erased). If it is still needed, ask the agent for a new decision"
                )
            # One asked for since the notes were read is denied unless named, as one the
            # reviewer was not shown: nothing is said of its text.
            closed = {a["id"] for a in held if actions.unopened(a["arguments_status"])}
            silent = closed - denied - late if override is False else set()
            if unread := (closed & named) | silent:
                raise ReviewError(
                    "this decision holds an action whose text was kept and cannot be opened here "
                    f"({', '.join(sorted(unread))}), so nobody can read what it would release. "
                    f"{_PUT_BACK}, or name it in deny_actions and leave it out of "
                    "release_actions. Nothing was recorded"
                )
            resolved_at = _now()
            resolution = (
                (
                    decision_id,
                    "resolved",
                    final_label,
                    None if override is None else int(override),
                    reviewer,
                    resolved_at,
                ),
            )
            settled = Update("decisions", ("id",), _RESOLVED, resolution)
            note_ref, kept = self._note_kept(noted, decision_id, "review.resolved", note)
            payload = {
                "final_label": final_label,
                "human_override": override,
                "reviewer": reviewer,
                "note": None,
                "note_ref": note_ref,
            }
            chained = self._bound(payload, row["org"])
            events_written = self._append_many(db, "review.resolved", [(decision_id, chained)])
            # Each held text's verdict, and each held action's resolution, here and nowhere
            # else, so exactly once: a text or an action is held only on a decision that awaits
            # review, and this is the only way out of it.
            events_written.extend(
                self._append_many(
                    db,
                    "output.resolved",
                    [
                        (
                            decision_id,
                            self._bound(
                                {"output": name, "verdict": verdict, "reviewer": reviewer},
                                row["org"],
                            ),
                        )
                        for name, verdict in verdicts.items()
                    ],
                )
            )
            # Once a text is withheld, no held action is released unless the review names it.
            withheld = "withheld" in verdicts.values()
            resolved = [
                {
                    "action_id": action["id"],
                    "name": action["name"],
                    "effect": action["effect"],
                    **_resolution(
                        override,
                        denied=action["id"] in denied,
                        erased=action["id"] in erased,
                        named=action["id"] in named,
                        by_name=withheld or actions.by_name(action),
                    ),
                    "reviewer": reviewer,
                }
                for action in held
            ]
            events_written.extend(
                self._append_many(
                    db,
                    "action.resolved",
                    [(decision_id, self._bound(_chained(item), row["org"])) for item in resolved],
                )
            )
            answered = (decision_id, events_written[0]["prev_hash"], events_written[-1]["hash"])
            when = None if claim is None else GUARD
            changes = [_guarded(write, when) for write in (settled, *kept)]
            db.commit_with([*self.key_written(db, claim, answered), *changes], "")
            self.key_settled(db, claim, answered)
        answer = {"id": decision_id, "resolved_at": resolved_at, **payload, "note": note}
        if verdicts:
            answer["outputs"] = [
                {"name": name, "verdict": verdict} for name, verdict in verdicts.items()
            ]
        if resolved:
            answer["actions"] = [
                {
                    "id": item["action_id"],
                    **{key: item[key] for key in ("name", "effect", "disposition", "reason")},
                }
                for item in resolved
            ]
        return answer

    def _notes_opened(self, decision_id: str) -> tuple[int, dict[str, str | None]]:
        """Which notes of a decision this deployment opens, read and opened in no lock before
        its review takes the chain's (ADR-0033): the last event the decision had then, and for
        each note the commitment its text makes, or None for one that does not open or is
        empty. Nothing of a text leaves here, and no reading is chained: nobody is shown it."""
        scope, scoped = _scope()
        rows = self._db.select(
            Read(
                "SELECT (SELECT MAX(e.seq) FROM audit_events e WHERE e.decision_id = d.id) "
                "AS seen, n.id, n.decision_id, n.sealed FROM decisions d "
                f"LEFT JOIN notes n ON n.decision_id = d.id WHERE d.id = ? AND {scope}",
                (decision_id, *scoped),
            )
        )
        opened: dict[str, str | None] = {}
        for row in rows:
            if row["id"] is not None:
                found = None if row["sealed"] is None else self._note_opened(row)
                opened[row["id"]] = None if found is None else found[1]
        return max((int(row["seen"] or 0) for row in rows), default=0), opened

    def propose_action(
        self,
        decision_id: str,
        *,
        agent_id: str,
        arguments_hash: str,
        kept: str | None,
        ask: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], actions.Asked],
        stops: Stops | None = None,
        again: Callable[[Mapping[str, Any], Mapping[str, Any]], tuple[str, str] | None]
        | None = None,
        action_id: str | None = None,
    ) -> dict[str, Any]:
        """Record that a caller asked whether one action may be run for a decision of agent
        `agent_id` (`Decision.authorize_action`, spec section 13.8), and answer how the action
        stands. In one exclusive session: `ask` judges it from the decision's row (its record
        parsed) and its events; an action already proposed on the decision (the same chained
        name, the same arguments' hash; for an action with no chained name, also the same
        reason) is answered as it stands now with `repeated: True`, and nothing is chained; a new
        one is chained as `action.proposed` (`source: request`, with who asked), its name and
        arguments (`kept`) apart as the event's note, as the decision's input is kept (never
        under PHI mode `hash`; `kept` is None for an agent that keeps only hashes).

        A decision that is unknown, another organization's or another agent's is
        `AgentNotFoundError`, one answer for all three.

        The stops (`stops`, ADR-0037) are read with the decision's row, under the chain's lock,
        and `ask` judges from them: a hold or an approval committed after the caller's own read
        is never passed. A repeat is judged again under them (`again`: the disposition and
        reason it has now, or None for as it stands), and answered so, still with nothing
        chained. `action_id` is a new action's id, drawn once by the caller (None: here)."""
        claim = self.keyed("action")
        keep = kept is not None and self.phi.mode != "hash"
        reads = [
            _decision_read(self._db.kind, decision_id, stops=stops),
            _events_read([decision_id]),
            *self._epoch_reads(),
            *(self._note_reads() if keep else ()),
            *self.key_reads(claim),
        ]
        epochs = len(reads) - 2 - (2 if keep else 0) - (1 if claim is not None else 0)
        # The decision with its stops, its events, the epoch's mark and the facts a note needs,
        # in the opening; the action's event, its note, the mark and its key (ADR-0037) in one
        # write sent with its COMMIT (ADR-0038). A repeat writes its key alone.
        with self._db.session(exclusive=True, reads=reads) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            item = _decision_found(db, db.found[0], stops=stops)
            if item is None or item["agent_id"] != agent_id:
                raise AgentNotFoundError(f"no such decision of {agent_id}")
            events = _events_found(db.found[1], [decision_id])[decision_id]
            marked = db.found[2 : 2 + epochs]
            noted = db.found[2 + epochs : 4 + epochs] if keep else []
            asked = ask(item, events)
            for action in actions.state(events):
                same = action["name"] == asked.name and action["arguments_hash"] == arguments_hash
                if same and (asked.name is not None or action["reason"] == asked.reason):
                    answer = {**_asked(decision_id, action), "repeated": True}
                    judged = None if again is None else again(item, action)
                    if judged is not None:
                        answer["disposition"], answer["reason"] = judged
                    # Its key, if sent (ADR-0037): a repeat chains nothing, and its key's row
                    # names the action it answered.
                    answered = (str(action["id"]), decision_id)
                    if claim is not None:
                        claim.committed_kind = action_kind(answer)
                        db.commit_with(self.key_written(db, claim, answered), "")
                        self.key_settled(db, claim, answered)
                    if answer["disposition"] == "released":
                        # Where it was released, for its token: the stops were read now, under
                        # the lock, after that event (ADR-0037, section 4, point 4).
                        answer["_release"] = _releasing(events, str(action["id"]), _now())
                    return answer
            epoch, mark = self._epoch_marked(db, marked)
            action_id = action_id or actions.new_id()
            answered = (action_id, decision_id)  # its key (ADR-0037)
            payload: dict[str, Any] = {
                "action_id": action_id,
                "name": asked.name,
                "effect": asked.effect,
                "disposition": asked.disposition,
                "reason": asked.reason,
                "arguments_hash": arguments_hash,
                "source": "request",
                "slot": None,
            }
            if asked.name is not None:  # as `ActionResult.chained`: a declared action says
                payload["free_text"] = asked.free_text
            requester = tenancy.requester()
            if requester is not None:
                payload["requested_by"] = requester
            note_ref, note = (
                self._note_kept(noted, decision_id, "action.proposed", kept) if keep else (None, [])
            )
            payload["note_ref"] = note_ref
            (chained,) = self._append_many(
                db, "action.proposed", [(decision_id, self._bound(payload, item["org"]))]
            )
            when = None if claim is None else GUARD
            others = [_guarded(write, when) for write in (*mark, *note)]
            if claim is not None:
                claim.committed_kind = action_kind(payload)
            db.commit_with([*self.key_written(db, claim, answered), *others], "")
            self.key_settled(db, claim, answered)
        if epoch is not None:  # committed: this process need not look again
            self._hash_epoch = epoch
        shown = {**payload, "id": payload["action_id"]}
        answer = {**_asked(decision_id, shown), "repeated": False}
        if asked.disposition == "released":  # its releasing event, for its token
            answer["_release"] = _place(chained, chained["created_at"])
        return answer

    def decision_agent(self, decision_id: str) -> tuple[str, str] | None:
        """The agent and the digest a decision this request's organization may see was made
        by; None for one that is unknown or another organization's."""
        scope, scoped = _scope()
        with self._db.session(exclusive=False) as db:
            row = db.one(
                f"SELECT d.agent_id, d.agent_digest FROM decisions d WHERE d.id = ? AND {scope}",
                (decision_id, *scoped),
            )
        return None if row is None else (str(row["agent_id"]), str(row["agent_digest"]))

    def release_points(self, decision_id: str) -> dict[str, dict[str, Any]]:
        """Where each action of a decision was proposed on the chain, by its id (`seq`, `hash`,
        `at`): what a first answer's release tokens name (ADR-0037, section 4, point 4). Read
        once its record committed, on the readers' pool."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT seq, hash, created_at, payload FROM audit_events "
                "WHERE decision_id = ? AND event = ? ORDER BY seq",
                (decision_id, actions.PROPOSED),
            )
        found: dict[str, dict[str, Any]] = {}
        for row in rows:
            action_id = json.loads(row["payload"]).get("action_id")
            if isinstance(action_id, str):
                found[action_id] = _place(row, row["created_at"])
        return found

    def start_action(
        self,
        decision_id: str,
        action_id: str,
        *,
        agent_id: str,
        stops: Stops | None,
        may_start: Callable[[Mapping[str, Any], Mapping[str, Any]], EffectRefused | None],
        runner: str,
        start_id: str,
    ) -> dict[str, Any]:
        """Take the one start of an online action (ADR-0037, section 5), in one exclusive
        session: its opening reads the decision with the stops (`stops`) as scalar subqueries
        and the action's chained state, and `may_start` judges it under them (an
        `EffectRefused`, or None); then `action.started` is chained (`runner`, the caller's
        `Principal.id`, and who asked, bound to the decision's organization) with its key in
        one write sent with its `COMMIT` (ADR-0038). A second start is
        `EffectRefused` naming the first, before `may_start` judges it: a runner that retries
        learns its first start was taken, whatever stop came after it. A decision that is
        unknown, another organization's or another agent's, or an action it does not have, is
        `AgentNotFoundError`."""
        claim = self.keyed("start")
        reads = [
            _decision_read(self._db.kind, decision_id, stops=stops),
            _events_read([decision_id]),
            *self.key_reads(claim),
        ]
        # The decision with its stops and its events in the opening; the start's event and its
        # key (ADR-0037) in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            item = _decision_found(db, db.found[0], stops=stops)
            if item is None or item["agent_id"] != agent_id:
                raise AgentNotFoundError(f"no such action of {agent_id}")
            events = _events_found(db.found[1], [decision_id])[decision_id]
            action = next((a for a in actions.state(events) if a["id"] == action_id), None)
            if action is None:
                raise AgentNotFoundError(f"no such action of {agent_id}")
            if action.get("start") is not None:  # whatever the stops say now: it was taken
                first = str(action["start"]["start_id"])
                raise EffectRefused("this action was started already", "started", start_id=first)
            refused = may_start(item, action)
            if refused is not None:
                raise refused
            answered = (start_id, decision_id)  # its key, if sent
            payload: dict[str, Any] = {
                "action_id": action_id,
                "start_id": start_id,
                "runner": runner,
            }
            requester = tenancy.requester()
            if requester is not None:
                payload["requested_by"] = requester
            (chained,) = self._append_many(
                db, "action.started", [(decision_id, self._bound(payload, item["org"]))]
            )
            db.commit_with(self.key_written(db, claim, answered), "")
            self.key_settled(db, claim, answered)
        return effect_answer(decision_id, actions.STARTED, payload, chained["created_at"])

    def record_receipt(
        self,
        decision_id: str,
        action_id: str,
        *,
        start_id: str,
        outcome: str,
        reporter: str,
        administrator: bool,
        receipt_id: str,
    ) -> dict[str, Any]:
        """Record what a started action did (ADR-0037, section 5): `done`, `failed` or
        `unknown`, chained as `action.effected`, in one exclusive session. Its runner reports it
        (`reporter`, the caller's `Principal.id`, is the start's `runner`); an administrator of
        the decision's organization may record `unknown` for a start whose runner never did.
        The same receipt again is answered as the first (`repeated`). After a runner's `done` or
        `failed`, another outcome is `EffectRefused` (`receipt_given`); after an `unknown`, the
        runner's `done` or `failed` is still taken: the truth replaces the guess. A start that
        is unknown, another organization's or another action's is `AgentNotFoundError`; a
        caller who may not report it, `AuthError` (403)."""
        if outcome not in actions.EFFECT_OUTCOMES:
            raise ValueError("an outcome is done, failed or unknown")
        claim = self.keyed("receipt")
        scope, scoped = _scope()
        reads = [
            # The event lookup already needs this join for tenant scope. Keep
            # the owner from it too, without a second row under the lock.
            Read(
                "SELECT d.org, e.decision_id, e.event, e.created_at, e.payload "
                "FROM audit_events e JOIN decisions d ON d.id = e.decision_id "
                f"WHERE e.decision_id = ? AND e.event IN (?, ?) AND {scope} ORDER BY e.seq",
                (decision_id, actions.STARTED, actions.EFFECTED, *scoped),
            ),
            *self.key_reads(claim),
        ]
        # The decision's organization and its starts and receipts in the opening; the receipt's
        # event and its key (ADR-0037) in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            if not db.found[0]:
                raise AgentNotFoundError("no such start")
            row = db.found[0][0]
            events = _events_found(db.found[0], [decision_id])[decision_id]
            start = next(
                (
                    e
                    for e in events
                    if e["event"] == actions.STARTED
                    and e["payload"].get("start_id") == start_id
                    and e["payload"].get("action_id") == action_id
                ),
                None,
            )
            if start is None:
                raise AgentNotFoundError("no such start")
            runner = start["payload"].get("runner")
            if reporter != runner and not (administrator and outcome == "unknown"):
                raise AuthError(
                    "only the start's runner reports its receipt, or an administrator its "
                    "outcome unknown",
                    403,
                )
            receipts = [
                e
                for e in events
                if e["event"] == actions.EFFECTED and e["payload"].get("start_id") == start_id
            ]
            final = next(
                (e for e in receipts if e["payload"].get("outcome") in actions.FINAL_OUTCOMES),
                None,
            )
            same = next((e for e in receipts if e["payload"].get("outcome") == outcome), None)
            if final is not None and final is not same:
                raise EffectRefused("this start's outcome was reported already", "receipt_given")
            if same is not None:
                answer = effect_answer(
                    decision_id, actions.EFFECTED, same["payload"], same["created_at"]
                )
                if claim is not None:
                    answered = (str(answer["receipt_id"]), decision_id)
                    db.commit_with(self.key_written(db, claim, answered), "")
                    self.key_settled(db, claim, answered)
                return {**answer, "repeated": True}
            answered = (receipt_id, decision_id)  # its key, if sent
            payload: dict[str, Any] = {
                "action_id": action_id,
                "start_id": start_id,
                "receipt_id": receipt_id,
                "outcome": outcome,
                "reporter": reporter,
            }
            requester = tenancy.requester()
            if requester is not None:
                payload["recorded_by"] = requester
            (chained,) = self._append_many(
                db, "action.effected", [(decision_id, self._bound(payload, row["org"]))]
            )
            db.commit_with(self.key_written(db, claim, answered), "")
            self.key_settled(db, claim, answered)
        answer = effect_answer(decision_id, actions.EFFECTED, payload, chained["created_at"])
        return {**answer, "repeated": False}

    def unresolved_effects(self, *, now: datetime, limit: int = UNRESOLVED_READ) -> dict[str, Any]:
        """What has no receipt (ADR-0037, section 5), among this organization's most recent
        `limit` events of each kind: the starts older than `UNRESOLVED_AFTER` with no receipt,
        and the online actions released more than `UNRESOLVED_AFTER` ago with no start (a
        runner starts one right before it runs it, within its token's minute where tokens are
        on). A release chained before starts existed (its event's `writer` before
        `mendari-engine/4`, as the order check reads it) is never listed: nothing then asked
        for a start. Ids and times only, never invented: a runner that never reports leaves
        its start here, and a release nobody ran stays listed until it leaves the events read
        (nothing records that a runner chose not to run an action)."""
        scope, scoped = _scope()
        with self._db.session(exclusive=False) as db:
            found = _unresolved(db, scope, scoped, now=now, limit=limit)
        for item in (*found["started"], *found["unstarted"]):
            del item["name"]
        return found

    def unresolved_in(
        self, db: Any, org: str, *, now: datetime, limit: int = UNRESOLVED_READ
    ) -> dict[str, Any]:
        """`unresolved_effects` for the organization `org`, read in the session `db` the caller
        holds, with the same dashboard window and each action's `name` besides."""
        return _unresolved(db, "d.org = ?", (org,), now=now, limit=limit)

    def record_outcome(
        self,
        decision_id: str,
        *,
        final_label: str,
        source: str,
        recorded_by: str,
        labels: QuestionLabels | None = None,
    ) -> None:
        """What really happened downstream (e.g. staff re-routed an AUTO message, or where a
        reviewed message was finally handled), kept as the decision's `observed_label`: a
        reviewer's `final_label`, `human_override`, `reviewer` and `resolved_at` never change
        after the review. A later outcome replaces an earlier one; the chain keeps every one.
        Observed accuracy (`stats`, monitoring) measures the recommendation against the outcome
        when there is one, else against the reviewer's label. A decision still awaiting review
        is refused (`ReviewError`): its review is resolved first.

        `final_label` is one of the labels of the decision's primary question (`_check_label`),
        `source` the reporting system as an identifier (`SYSTEM_ID`), and `recorded_by` who
        recorded it (the signed-in person or API key; "open mode" without sign-in)."""
        if not SYSTEM_ID.fullmatch(source):
            raise ReviewError("the source must be a system identifier, such as 'ehr'")
        if not recorded_by.strip():
            raise ReviewError("who records an outcome is required")
        scope, scoped = _scope()
        read = Read(
            f"SELECT review_status, agent_id, record, org AS decision_org FROM decisions d "
            f"WHERE id = ? AND {scope}",
            (decision_id, *scoped),
        )
        # The decision in the opening; its outcome and the event in one write sent with its
        # COMMIT (ADR-0038).
        claim = self.keyed("outcome")
        with self._db.session(exclusive=True, reads=[self.key_lookup(claim, read)]) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            if not db.found[0] or db.found[0][0]["decision_org"] is None:
                raise ReviewError(f"unknown decision {decision_id}")
            row = db.found[0][0]
            if row["review_status"] == "pending":
                raise ReviewError("resolve the pending review instead of recording an outcome")
            _check_label(row["agent_id"], _record(row["record"]), final_label, labels)
            observed = Update(
                "decisions", ("id",), ("observed_label",), ((decision_id, final_label),)
            )
            payload = {"final_label": final_label, "source": source, "recorded_by": recorded_by}
            chained = self._bound(payload, row["decision_org"])
            (event,) = self._append_many(db, "outcome.recorded", [(decision_id, chained)])
            # A correction may have replaced the label by the time a retry arrives.
            # The unique predecessor identifies this event before its sequence is known.
            self.commit_event(db, claim, event, [observed])

    def pending_reviews(
        self,
        agent_id: str | None = None,
        limit: int = 50,
        *,
        reader: str | None = None,
        followers: bool = False,
    ) -> list[dict[str, Any]]:
        """The queue, most urgent first; under PHI mode `encrypt`, with inputs for a `reader`.
        A decision with proposed actions (spec §13.7) has `actions`, each as it stands, so a
        reviewer sees what confirming the decision releases; their arguments are shown as
        inputs are (to a `reader`, the read chained). One with held texts (ADR-0027) has
        `outputs`, each with its text shown the same way: what the reviewer gives a verdict
        on. An input this deployment cannot open is said so (`input_status`) and hides no other
        decision. With `followers`, a workflow run's first decision carries `followed_by` when
        others joined it (ADR-0030), only where the store holds the column."""
        items = self.query(agent_id=agent_id, review_status="pending", limit=limit)
        if items:
            kinds = (
                *(actions.PROPOSED, actions.RESOLVED, actions.NOTE_ERASED),
                *(TEXT_HELD, TEXT_RESOLVED),
            )
            first_ids = (
                [
                    str(item["id"])
                    for item in items
                    if "workflow_run_id" in item and item["workflow_run_id"] is None
                ]
                if followers
                else []
            )
            with self._db.session(exclusive=False) as db:
                found = _events_of(db, [item["id"] for item in items], kinds=kinds)
                counts = _followed_by(db, first_ids) if first_ids else {}
            for item in items:
                # Only a decision with actions or held texts: every other is as it was.
                if found[item["id"]]:
                    item["events"] = found[item["id"]]
                if count := counts.get(str(item["id"]), 0):
                    item["followed_by"] = count
        self.reveal_inputs(items, reader, unopened=True)
        for item in items:
            if "events" in item:
                _with_actions(item)
                _with_outputs(item)
                del item["events"]
        return items

    def labelled(
        self, *, agent_id: str, limit: int = 1000, reader: str | None = None, long: bool = False
    ) -> list[dict[str, Any]]:
        """An agent's decisions that someone has labelled, newest first: a reviewer's
        `final_label` (a resolved review), a downstream outcome's `observed_label`, or both
        (`truth_label` says which one counts). Each as `query` gives a decision; under PHI mode
        `encrypt`, with inputs for a `reader`, each such read chained (`reveal_inputs`).
        `long`: an export, a named long read (ADR-0029)."""
        scope, scoped = _scope()
        with self._db.session(exclusive=False, long=long) as db:
            rows = db.all(
                f"SELECT d.* FROM decisions d WHERE {scope} AND d.agent_id = ? "
                "AND (d.final_label IS NOT NULL OR d.observed_label IS NOT NULL) "
                "ORDER BY d.created_at DESC, d.id LIMIT ?",
                (*scoped, agent_id, limit),
            )
        items = [_row(row) for row in rows]
        # A database binds only so many values in one statement: inputs are opened a part at a
        # time (each part's reads chained together).
        for start in range(0, len(items), _REVEALED_AT_ONCE):
            self.reveal_inputs(items[start : start + _REVEALED_AT_ONCE], reader)
        return items


# What a review's resolution sets on its decision (`decisions`), in order after its id.
_RESOLVED = ("review_status", "final_label", "human_override", "reviewer", "resolved_at")


def _guarded(write: Write, when: When) -> Write:
    """A write of a keyed site's list, conditioned on its guard (`when`; None: no key)."""
    return write if when is None else replace(write, when=when)


# What a review is told of a kept text this deployment cannot open.
_PUT_BACK = (
    "Put back the PHI key or the PHI mode it was kept under, or its note where that is gone or "
    "damaged (mendari audit verify --notes reports it), and review then"
)


def _noted(
    events: Sequence[dict[str, Any]], seen: int, opened: Mapping[str, str | None]
) -> set[str]:
    """Give each event its note's status as a review judges it, from the notes opened before the
    lock (`_notes_opened`): `open` where the note's text is the one the event committed to,
    `unreadable` where it is not or did not open, `missing` where there was no note. The actions
    proposed since (`seen`), whose notes were not read then."""
    late = set()
    for event in events:
        if not isinstance(ref := event["payload"].get("note_ref"), Mapping):
            continue
        if ref.get("id") not in opened:
            event["note_status"] = "missing"
        else:
            same = opened[ref["id"]] == ref.get("sha256")
            event["note_status"] = "open" if same else "unreadable"
        if event["event"] == actions.PROPOSED and int(event["seq"]) > seen:
            late.add(str(event["payload"].get("action_id")))
    return late


def _unread_refused(written: Sequence[Mapping[str, Any]], verdicts: Mapping[str, str]) -> None:
    """Refuse a review that releases a kept text nobody can read (ADR-0027): one erased before
    this review, or one that cannot be opened here. The refusal names the outputs, which the
    agent's manifest declares."""
    released = [text for text in written if verdicts[text["name"]] == "released"]
    if gone := [text["name"] for text in released if text["text_status"] == "erased"]:
        raise ReviewError(
            f"texts releases written output {_named(gone)}, whose text was erased before this "
            "review, so nobody can read what it would release. Withhold it. If the text is "
            "still needed, ask the agent for a new decision"
        )
    if closed := [text["name"] for text in released if actions.unopened(text["text_status"])]:
        raise ReviewError(
            f"texts releases written output {_named(closed)}, whose text was kept and cannot be "
            f"opened here, so nobody can read what it would release. {_PUT_BACK}, or withhold "
            "it, and ask the agent for a new decision if the text is still needed. Nothing was "
            "recorded"
        )


def _named(names: Sequence[str]) -> str:
    return ", ".join(f"'{name}'" for name in names)


def _verdicts(decision_id: str, held: Sequence[str], texts: Any) -> dict[str, str]:
    """The verdict a review gives each held text (`released` or `withheld`), by the output's
    name, in the order held. `ReviewError` unless `texts` names exactly the held texts, each
    `release` or `withhold`; and, for a decision that holds none, unless it names none. The
    refusal names the outputs the decision holds, which its manifest declares: never what the
    caller sent, which may be a text."""
    given = texts if isinstance(texts, Mapping) else {}
    if not held:
        if texts:
            raise ReviewError(f"decision {decision_id} holds no written output: send no texts")
        return {}
    if set(given) != set(held) or any(given[name] not in tuple(VERDICTS) for name in held):
        raise ReviewError(
            f"decision {decision_id} holds written output {_named(held)}: texts gives each a "
            "verdict, release or withhold, and names no other"
        )
    return {name: VERDICTS[given[name]] for name in held}


def _resolution(
    override: bool | None, *, denied: bool, erased: bool, named: bool, by_name: bool
) -> dict[str, str]:
    """How a review resolves one held action. A review that does not confirm the
    recommendation releases nothing (`overridden`; `override` None: there was none to
    confirm), and a reviewer may refuse an action while confirming it (`denied`:
    `reviewer_denied`). An action whose kept text was erased while it waited is not released
    either (`erased`: `text_erased`), whatever its arguments could hold: nobody can read what
    it would let out. Otherwise the action is released (`confirmed`), unless it is one a
    review releases only by name (`by_name`: its arguments can hold free text, it was asked for
    after the decision was made, or a text of the decision is withheld) and this review did
    not name it (`not_named`)."""
    if override is not False:
        return {"disposition": "denied", "reason": "overridden"}
    if denied:
        return {"disposition": "denied", "reason": "reviewer_denied"}
    if erased:
        return {"disposition": "denied", "reason": actions.TEXT_ERASED}
    if by_name and not named:
        return {"disposition": "denied", "reason": "not_named"}
    return {"disposition": "released", "reason": "confirmed"}


def _chained(resolved: Mapping[str, Any]) -> dict[str, Any]:
    """A held action's resolution as its `action.resolved` says it: as the answer does, but for
    `text_erased`, a key of its own beside a reason 0.6.0 knows (`actions.stored_reason`)."""
    reason = resolved["reason"]
    said = {actions.TEXT_ERASED: True} if reason == actions.TEXT_ERASED else {}
    return {**resolved, "reason": actions.stored_reason(reason), **said}


def _asked(decision_id: str, action: Mapping[str, Any]) -> dict[str, Any]:
    """An action as a caller that asks about it is answered: ids, the declared name, the effect,
    the disposition, the reason and the arguments' hash. Never the arguments."""
    return {
        "id": action["id"],
        "decision_id": decision_id,
        **{
            key: action.get(key)
            for key in ("name", "effect", "disposition", "reason", "arguments_hash")
        },
    }


def _place(event: Mapping[str, Any], at: Any) -> dict[str, Any]:
    """An event's place on the chain as a release token names it (`rel`), and its time."""
    return {"seq": int(event["seq"]), "hash": str(event["hash"]), "at": str(at)}


def _unresolved(
    db: Any, scope: str, scoped: tuple[str, ...], *, now: datetime, limit: int
) -> dict[str, Any]:
    """What `unresolved_effects` lists, read in `db` under the condition `scope` (on the
    decisions aliased `d`), each item with its action's `name`."""
    kinds = (actions.PROPOSED, actions.RESOLVED, actions.STARTED, actions.EFFECTED)
    found: list[dict[str, Any]] = []
    for kind in kinds:
        found.extend(
            db.all(
                "SELECT e.seq, e.decision_id, e.event, e.payload, e.created_at, e.writer "
                "FROM audit_events e JOIN decisions d ON d.id = e.decision_id "
                f"WHERE e.event = ? AND {scope} ORDER BY e.seq DESC LIMIT ?",
                (kind, *scoped, limit),
            )
        )
    found.sort(key=lambda event: int(event["seq"]))
    by_decision: dict[str, list[dict[str, Any]]] = {}
    for event in found:
        parsed = {**event, "payload": json.loads(event["payload"])}
        by_decision.setdefault(str(event["decision_id"]), []).append(parsed)
    older = (now - UNRESOLVED_AFTER).isoformat()
    unresolved: dict[str, list[dict[str, Any]]] = {"started": [], "unstarted": []}
    for decision_id, events in by_decision.items():
        for category, item in unresolved_actions(decision_id, events, before=older):
            unresolved[category].append(item)
    return unresolved


def unresolved_actions(
    decision_id: str, events: Sequence[Mapping[str, Any]], *, before: str | None
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Classify one decision in chain order. A drained cutover has no age grace."""
    from mendari.core.policy import ONLINE_EFFECTS

    releases = _releases(events)
    for action in actions.state(events):
        online = action.get("effect") in ONLINE_EFFECTS
        if before is None and action.get("state") == "unknown":
            yield "unknown", {"decision_id": decision_id, "name": action.get("name")}
        elif action.get("state") == "started" and (
            before is None or str(action["start"]["started_at"]) < before
        ):
            yield (
                "started",
                {
                    "decision_id": decision_id,
                    "action_id": action["id"],
                    "name": action.get("name"),
                    "start_id": action["start"]["start_id"],
                    "started_at": action["start"]["started_at"],
                },
            )
        elif online and action.get("disposition") == "released" and "start" not in action:
            release = releases.get(str(action["id"]))
            if release is None or _legacy(release["writer"]):
                continue
            if before is None or str(release["created_at"]) < before:
                yield (
                    "unstarted",
                    {
                        "decision_id": decision_id,
                        "action_id": action["id"],
                        "name": action.get("name"),
                        "released_at": release["created_at"],
                    },
                )


def _releases(events: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """The event that released each action of a decision (its proposal, or the review that
    released it), by the action's id: the last one, as `_releasing` reads it."""
    found: dict[str, Mapping[str, Any]] = {}
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, Mapping) or event.get("event") not in (
            actions.PROPOSED,
            actions.RESOLVED,
        ):
            continue
        if payload.get("disposition") == "released" and isinstance(payload.get("action_id"), str):
            found[payload["action_id"]] = event
    return found


def _releasing(events: Sequence[Mapping[str, Any]], action_id: str, now: str) -> dict[str, Any]:
    """The event that released an action (its proposal, or the review that released it), at
    `now`: a repeated ask's token is made from the time its stops were read under the lock."""
    found = None
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, Mapping) or payload.get("action_id") != action_id:
            continue
        kind = event.get("event")
        if kind in (actions.PROPOSED, actions.RESOLVED) and payload.get("disposition") == (
            "released"
        ):
            found = event
    assert found is not None, "a released action has the event that released it"
    return _place(found, now)


_REVEALED_AT_ONCE = 500  # the decisions `labelled` opens the inputs of in one statement


def _check_label(
    agent_id: str, record: Mapping[str, Any], label: str, labels: QuestionLabels | None
) -> None:
    """A final label must be one of the labels of the decision's primary question: those its
    answer gave probabilities for (the agent version that decided), or else, for a decision with
    no answer (refused before any provider ran, or its provider failed), the installed agent's.
    With neither, no label can be checked, so none is accepted."""
    primary = record.get("primary")
    answer = (record.get("answers") or {}).get(primary) or {}
    known = list(answer.get("probabilities") or ())
    if not known and labels is not None and isinstance(primary, str):
        known = list(labels(agent_id, primary) or ())
    if not known:
        raise ReviewError("this decision's labels are unknown here, so no label can be recorded")
    if label not in known:
        # The label is not echoed: a caller could have put anything there.
        raise ReviewError(f"not one of the labels of this decision's question ({sorted(known)})")
