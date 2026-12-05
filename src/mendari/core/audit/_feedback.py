# SPDX-License-Identifier: Apache-2.0
"""What people say of a decision once it is made: a rating, with the right answer on a
thumbs-down, and what a clinician did with a CDS Hooks card."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from mendari.core import tenancy
from mendari.core.audit._base import _now, _scope
from mendari.core.audit._decisions import _Decisions
from mendari.core.audit._schema import Rating
from mendari.errors import ReviewError, UnknownCard


class _Feedback(_Decisions):
    def record_card_feedback(
        self, agent_id: str, service: str, items: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """What clinicians did with CDS Hooks cards (`POST /cds-services/{id}/feedback`, LP-23f),
        one `card.feedback` event per item, all or none, in one transaction. An item is its card
        (the card's uuid is its decision's id) and what the feedback says, as codes and ids:
        `outcome`, `accepted_suggestions`, `override_reason` (`{system, code}` or None) and
        `outcome_timestamp`. Each chained event also names the `service` and who sent the
        feedback (`reporter`, `tenancy.requester`, None in open mode), never a comment.

        Every card must be a decision of `agent_id` in the organization this request acts for
        and, when the request names who asks (`tenancy.requester`: sign-in on, or a CDS client's
        verified token), one that same caller asked for (its chained `requested_by`). Otherwise
        `UnknownCard`, one refusal whichever it is, naming the cards as sent, and nothing is
        chained. The events, as chained."""
        cards = [str(item["card"]) for item in items]
        if not cards:
            return []
        unique_cards = list(dict.fromkeys(cards))
        requester = tenancy.requester()
        with self._db.session(exclusive=True) as db:
            scope, scoped = _scope()
            marks = ", ".join("?" for _ in unique_cards)
            rows = {
                row["id"]: row
                for row in db.all(
                    f"SELECT id, org, agent_id FROM decisions d WHERE id IN ({marks}) AND {scope}",
                    (*unique_cards, *scoped),
                )
                if row["agent_id"] == agent_id
            }
            if requester is not None and rows:
                asked = {
                    row["decision_id"]: json.loads(row["payload"]).get("requested_by")
                    for row in db.all(
                        "SELECT decision_id, payload FROM audit_events "
                        f"WHERE event = 'decision.created' AND decision_id IN ({marks})",
                        tuple(unique_cards),
                    )
                }
                rows = {id_: row for id_, row in rows.items() if asked.get(id_) == requester}
            unknown = [f"feedback[{at}]" for at, card in enumerate(cards) if card not in rows]
            if unknown:  # by where each is in the request: an error does not repeat a value
                raise UnknownCard(f"no card of this service: {', '.join(unknown)}")
            entries = []
            for item in items:
                card = str(item["card"])
                payload = {
                    "service": service,
                    "outcome": item["outcome"],
                    "accepted_suggestions": list(item.get("accepted_suggestions") or []),
                    "override_reason": item.get("override_reason"),
                    "outcome_timestamp": item["outcome_timestamp"],
                    "reporter": requester,
                }
                entries.append((card, self._bound(payload, rows[card]["org"])))
            return self._append_many(db, "card.feedback", entries)

    def record_feedback(
        self,
        decision_id: str,
        *,
        rating: Rating,
        reporter: str | None = None,
        note: str | None = None,
        expected: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """A person's thumbs up / thumbs down on any decision (AUTO included), with an optional
        note and, on a thumbs-down, the right answer to one of the decision's questions
        (`{"question": ..., "label": ...}`): a ready-made test case.

        A person can change their rating: the new one replaces their earlier one in counts, lists
        and exports, and both stay in the hash chain. People are told apart by `reporter`; unnamed
        ratings of a decision count as one person, so a mis-click can always be put right. The
        note is kept apart from the chain (`notes`, under the rating's id)."""
        if rating not in ("up", "down"):
            raise ReviewError("rating must be 'up' or 'down'")
        if expected is not None and rating != "down":
            raise ReviewError("only a thumbs-down carries the right answer")
        reporter = (reporter or "").strip() or None
        note = self._may_keep(note)
        feedback_id = str(uuid.uuid4())
        created_at = _now()
        with self._db.session(exclusive=True) as db:
            scope, scoped = _scope()
            row = db.one(
                f"SELECT agent_id, record, org FROM decisions d WHERE id = ? AND {scope}",
                (decision_id, *scoped),
            )
            if row is None:
                raise ReviewError(f"unknown decision {decision_id}")
            answer = (
                None if expected is None else _right_answer(json.loads(row["record"]), expected)
            )
            previous = db.one(
                "SELECT id FROM feedback WHERE decision_id = ? AND COALESCE(reporter, '') = ? "
                "AND superseded_by IS NULL",
                (decision_id, reporter or ""),
            )
            db.all(
                "INSERT INTO feedback (id, decision_id, created_at, agent_id, rating, reporter, "
                "expected_question, expected_label) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    feedback_id,
                    decision_id,
                    created_at,
                    row["agent_id"],
                    rating,
                    reporter,
                    answer and answer["question"],
                    answer and answer["label"],
                ),
            )
            if previous:
                db.all(
                    "UPDATE feedback SET superseded_by = ? WHERE id = ?",
                    (feedback_id, previous["id"]),
                )
            payload = {
                "feedback_id": feedback_id,
                "rating": rating,
                "reporter": reporter,
                "note": None,
                "note_ref": self._keep_note(
                    db, decision_id, "feedback.recorded", note, note_id=feedback_id
                ),
                "expected": answer,
                "replaces": previous["id"] if previous else None,
            }
            chained = self._bound(payload, row["org"])
            self._append(db, decision_id, "feedback.recorded", chained)
        return {
            "id": feedback_id,
            "decision_id": decision_id,
            "created_at": created_at,
            **payload,
            "note": note,
        }

    def feedback(
        self,
        *,
        agent_id: str | None = None,
        rating: Rating | None = None,
        limit: int = 100,
        reader: str | None = None,
        long: bool = False,
    ) -> list[dict[str, Any]]:
        """Current feedback (each person's latest rating of a decision), newest first, each with
        the decision it rates and the right answer if the rating gave one; under PHI mode
        `encrypt`, with inputs for a `reader`. Notes as `reveal_inputs` shows them. `long`: an
        export, a named long read (ADR-0029)."""
        scope, scoped = _scope()
        clauses, params = ["f.superseded_by IS NULL", scope], list(scoped)
        for column, value in (("f.agent_id", agent_id), ("f.rating", rating)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}"
        with self._db.session(exclusive=False, long=long) as db:
            rows = db.all(
                "SELECT f.id, f.decision_id, f.created_at, f.agent_id, f.rating, f.reporter, "
                "f.expected_question, f.expected_label, d.record FROM feedback f "
                f"JOIN decisions d ON d.id = f.decision_id {where} "
                "ORDER BY f.created_at DESC LIMIT ?",
                (*params, limit),
            )
        items = [_feedback_item(r) for r in rows]
        return self.reveal_inputs(items, reader, id_key="decision_id", own_notes=True)


def _right_answer(record: Mapping[str, Any], expected: Mapping[str, str]) -> dict[str, str]:
    """A thumbs-down's right answer, checked against what the decision answered: one of its
    questions, one of that question's labels, and not the answer it already gave."""
    question, label = expected.get("question", ""), expected.get("label", "")
    answers = record["answers"]
    if question not in answers:
        raise ReviewError(f"not a question this decision answered ({sorted(answers)})")
    labels = sorted(answers[question].get("probabilities") or {})
    if label not in labels:
        raise ReviewError(f"not a label of {question} ({labels})")
    if label == answers[question].get("label"):
        raise ReviewError(f"the decision already answered {question} = {label}")
    return {"question": question, "label": label}


def _feedback_item(row: Mapping[str, Any]) -> dict[str, Any]:
    item = {k: v for k, v in row.items() if k not in ("expected_question", "expected_label")}
    item["record"] = json.loads(row["record"])
    item["expected"] = (
        {"question": row["expected_question"], "label": row["expected_label"]}
        if row["expected_label"] is not None
        else None
    )
    return item
