# SPDX-License-Identifier: Apache-2.0
"""The review queue: a person's final label on a decision that awaits one
(`resolve_review`), with the verdicts on its held texts and the release or denial of its
held actions; an action asked about after the decision; and a downstream outcome."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from mendari.core import actions, tenancy
from mendari.core.audit._base import _now, _record, _scope
from mendari.core.audit._decisions import (
    _decision,
    _Decisions,
    _events_of,
    _followed_by,
    _row,
    _texts,
    _with_actions,
    _with_outputs,
)
from mendari.core.audit._schema import SYSTEM_ID, TEXT_HELD, TEXT_RESOLVED, VERDICTS, QuestionLabels
from mendari.errors import AgentNotFoundError, ReviewError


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
        decision that holds none takes no `texts`.

        The decision's held actions (spec §13.8) are resolved with it too, one `action.resolved`
        each. A label that is not the recommendation denies them all. `deny_actions` names held
        actions (by id) the reviewer refuses while confirming the label, so refusing an action
        never takes a false override: each is denied (`reviewer_denied`) and `human_override`
        says what it always said. Confirming the label releases the others, but some only by
        name: a held action whose arguments can hold free text (its proposal's `free_text`),
        one a caller asked for after the decision was made (`source: request`: the reviewer
        may never have been shown it), and every held action once a text is withheld (a
        manifest does not say which action uses which text), is released only when
        `release_actions` names it, and denied otherwise (`not_named`). An id in
        `deny_actions` or `release_actions` that is no held action of this decision, or one in
        both, refuses the whole review.

        Every refusal comes before anything is written. The answer has `outputs` only when
        texts were held, and `actions` only when actions were."""
        if not reviewer.strip():
            raise ReviewError("a reviewer identity is required")
        note = self._may_keep(note)
        denied, named = set(deny_actions), set(release_actions)
        with self._db.session(exclusive=True) as db:
            scope, scoped = _scope()
            row = db.one(
                f"SELECT * FROM decisions d WHERE id = ? AND {scope}", (decision_id, *scoped)
            )
            if row is None:
                raise ReviewError(f"unknown decision {decision_id}")
            if row["review_status"] != "pending":
                raise ReviewError(f"decision {decision_id} is not awaiting review")
            _check_label(row["agent_id"], _record(row["record"]), final_label, labels)
            # Overriding means disagreeing with a recommendation; an abstention made none.
            recommendation = row["recommendation"]
            override = None if recommendation is None else recommendation != final_label
            events = _events_of(db, [decision_id])[decision_id]
            verdicts = _verdicts(decision_id, [text["name"] for text in _texts(events)], texts)
            held = actions.held(actions.state(events))
            holds = {action["id"] for action in held}
            if denied - holds:
                raise ReviewError("deny_actions names an action this decision does not hold")
            if named - holds:
                raise ReviewError("release_actions names an action this decision does not hold")
            if named & denied:
                raise ReviewError("an action is named in both release_actions and deny_actions")
            resolved_at = _now()
            db.all(
                "UPDATE decisions SET review_status = 'resolved', final_label = ?, "
                "human_override = ?, reviewer = ?, resolved_at = ? WHERE id = ?",
                (
                    final_label,
                    None if override is None else int(override),
                    reviewer,
                    resolved_at,
                    decision_id,
                ),
            )
            payload = {
                "final_label": final_label,
                "human_override": override,
                "reviewer": reviewer,
                "note": None,
                "note_ref": self._keep_note(db, decision_id, "review.resolved", note),
            }
            chained = self._bound(payload, row["org"])
            self._append(db, decision_id, "review.resolved", chained)
            # Each held text's verdict, and each held action's resolution, here and nowhere
            # else, so exactly once: a text or an action is held only on a decision that awaits
            # review, and this is the only way out of it.
            self._append_many(
                db,
                "output.resolved",
                [
                    (
                        decision_id,
                        self._bound(
                            {"output": name, "verdict": verdict, "reviewer": reviewer}, row["org"]
                        ),
                    )
                    for name, verdict in verdicts.items()
                ],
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
                        named=action["id"] in named,
                        by_name=withheld or actions.by_name(action),
                    ),
                    "reviewer": reviewer,
                }
                for action in held
            ]
            self._append_many(
                db,
                "action.resolved",
                [(decision_id, self._bound(item, row["org"])) for item in resolved],
            )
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

    def propose_action(
        self,
        decision_id: str,
        *,
        agent_id: str,
        arguments_hash: str,
        kept: str | None,
        ask: Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]]], actions.Asked],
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
        `AgentNotFoundError`, one answer for all three."""
        with self._db.session(exclusive=True) as db:
            item = _decision(db, decision_id)
            if item is None or item["agent_id"] != agent_id:
                raise AgentNotFoundError(f"no such decision of {agent_id}")
            events = _events_of(db, [decision_id])[decision_id]
            asked = ask(item, events)
            for action in actions.state(events):
                same = action["name"] == asked.name and action["arguments_hash"] == arguments_hash
                if same and (asked.name is not None or action["reason"] == asked.reason):
                    return {**_asked(decision_id, action), "repeated": True}
            epoch = self._mark_hash_epoch(db) if self.phi.hash_key else None
            payload: dict[str, Any] = {
                "action_id": actions.new_id(),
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
            keep = kept is not None and self.phi.mode != "hash"
            payload["note_ref"] = (
                self._keep_note(db, decision_id, "action.proposed", kept) if keep else None
            )
            self._append(
                db,
                decision_id,
                "action.proposed",
                self._bound(payload, item["org"]),
            )
        if epoch is not None:  # committed: this process need not look again
            self._hash_epoch = epoch
        shown = {**payload, "id": payload["action_id"]}
        return {**_asked(decision_id, shown), "repeated": False}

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
        with self._db.session(exclusive=True) as db:
            scope, scoped = _scope()
            row = db.one(
                f"SELECT review_status, agent_id, record, org FROM decisions d "
                f"WHERE id = ? AND {scope}",
                (decision_id, *scoped),
            )
            if row is None:
                raise ReviewError(f"unknown decision {decision_id}")
            if row["review_status"] == "pending":
                raise ReviewError("resolve the pending review instead of recording an outcome")
            _check_label(row["agent_id"], _record(row["record"]), final_label, labels)
            db.all(
                "UPDATE decisions SET observed_label = ? WHERE id = ?", (final_label, decision_id)
            )
            payload = {"final_label": final_label, "source": source, "recorded_by": recorded_by}
            chained = self._bound(payload, row["org"])
            self._append(db, decision_id, "outcome.recorded", chained)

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
        on. With `followers`, a workflow run's first decision carries `followed_by` when others
        joined it (ADR-0030), only where the store holds the column."""
        items = self.query(agent_id=agent_id, review_status="pending", limit=limit)
        if items:
            kinds = (actions.PROPOSED, actions.RESOLVED, TEXT_HELD, TEXT_RESOLVED)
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
        self.reveal_inputs(items, reader)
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
        names = ", ".join(f"'{name}'" for name in held)
        raise ReviewError(
            f"decision {decision_id} holds written output {names}: texts gives each a "
            "verdict, release or withhold, and names no other"
        )
    return {name: VERDICTS[given[name]] for name in held}


def _resolution(
    override: bool | None, *, denied: bool, named: bool, by_name: bool
) -> dict[str, str]:
    """How a review resolves one held action. A review that does not confirm the
    recommendation releases nothing (`overridden`; `override` None: there was none to
    confirm), and a reviewer may refuse an action while confirming it (`denied`:
    `reviewer_denied`). Otherwise the action is released (`confirmed`), unless it is one a
    review releases only by name (`by_name`: its arguments can hold free text, it was asked for
    after the decision was made, or a text of the decision is withheld) and this review did
    not name it (`not_named`)."""
    if override is not False:
        return {"disposition": "denied", "reason": "overridden"}
    if denied:
        return {"disposition": "denied", "reason": "reviewer_denied"}
    if by_name and not named:
        return {"disposition": "denied", "reason": "not_named"}
    return {"disposition": "released", "reason": "confirmed"}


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
