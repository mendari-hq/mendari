# SPDX-License-Identifier: Apache-2.0
"""What people say of a decision once it is made: a rating, with the right answer on a
thumbs-down, and what a clinician did with a CDS Hooks card."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from mendari.core import clock, ids, tenancy
from mendari.core.audit._base import _now, _record, _scope, _sha
from mendari.core.audit._decisions import _Decisions
from mendari.core.audit._schema import Rating
from mendari.core.db import Insert, Read, Session, Update, Write, within
from mendari.core.idempotency import KeyRow, Replay
from mendari.errors import ReviewError, StoreBusy, UnknownCard
from mendari.log_format import event_hash

# A rating's row (`feedback`), its columns in order.
FEEDBACK_COLUMNS = (
    "id",
    "decision_id",
    "created_at",
    "agent_id",
    "rating",
    "reporter",
    "expected_question",
    "expected_label",
)


# Use the per-decision sequence index for both ends of a card's history.
# Filtering the endpoints by event kind can force a scan of all cards.
_FEEDBACK_PAGE = 128
_FEEDBACK_SECONDS = 5.0
_FEEDBACK_FIELDS = (
    "SELECT seq, decision_id, event, created_at, prev_hash, hash, "
    "CASE WHEN event='card.feedback' AND length(payload)<=16384 THEN payload END AS payload "
)
_INVALID_FEEDBACK = "the recorded card feedback cannot be verified"


def _card_read(cards: Sequence[str]) -> Read:
    scope, scoped = _scope()
    marks = ", ".join("?" for _ in cards)
    return Read(
        "SELECT d.id, d.org, d.agent_id, e.seq, e.event, e.payload, "
        "(SELECT h.seq FROM audit_events h WHERE h.decision_id=d.id "
        "ORDER BY h.seq DESC LIMIT 1) AS latest FROM decisions d "
        "LEFT JOIN audit_events e ON e.seq = (SELECT f.seq FROM audit_events f "
        "WHERE f.decision_id=d.id ORDER BY f.seq LIMIT 1) "
        f"WHERE d.id IN ({marks}) AND {scope}",
        (*cards, *scoped),
    )


def _authorized(
    rows: Sequence[Mapping[str, Any]], agent_id: str, cards: Sequence[str]
) -> dict[str, Mapping[str, Any]]:
    requester = tenancy.requester()
    allowed = {}
    for row in rows:
        if row["agent_id"] != agent_id or row["event"] != "decision.created":
            continue
        try:
            created = json.loads(row["payload"])
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(created, dict) or created.get("org", row["org"]) != row["org"]:
            continue
        if requester is None or created.get("requested_by") == requester:
            allowed[row["id"]] = row
    unknown = [f"feedback[{at}]" for at, card in enumerate(cards) if card not in allowed]
    if unknown:
        raise UnknownCard(f"no card of this service: {', '.join(unknown)}")
    return allowed


def _feedback_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ReviewError(_INVALID_FEEDBACK)
    try:
        when = datetime.fromisoformat(value)
        if when.tzinfo is not None:
            return when.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise ReviewError(_INVALID_FEEDBACK)


def _observation(
    entry: Mapping[str, Any], row: Mapping[str, Any], service: str, item: Mapping[str, Any]
) -> dict[str, Any] | None:
    """A match is one recorded observation, including historical UTC spellings.
    An old disagreement is ambiguous and leaves the entire batch unchanged."""
    payload = entry["payload"]
    if (
        entry["event"] != "card.feedback"
        or entry["decision_id"] != row["id"]
        or not isinstance(payload, str)
        or not isinstance(entry["prev_hash"], str)
        or not isinstance(entry["created_at"], str)
        or event_hash(entry["prev_hash"], row["id"], "card.feedback", payload, entry["created_at"])
        != entry["hash"]
    ):
        raise ReviewError(_INVALID_FEEDBACK)
    try:
        kept = json.loads(payload)
    except (ValueError, RecursionError):
        raise ReviewError(_INVALID_FEEDBACK) from None
    if not isinstance(kept, dict) or kept.get("org") != row["org"]:
        raise ReviewError(_INVALID_FEEDBACK)
    if (
        kept.get("service") != service
        or kept.get("outcome") != item["outcome"]
        or _feedback_time(kept.get("outcome_timestamp"))
        != _feedback_time(item["outcome_timestamp"])
    ):
        return None
    if kept.get("accepted_suggestions") != list(item.get("accepted_suggestions") or []) or kept.get(
        "override_reason"
    ) != item.get("override_reason"):
        raise ReviewError("the same card outcome and time have conflicting feedback codes")
    return {**entry, "payload": kept}


def _previous_feedback(
    db: Session,
    rows: Mapping[str, Mapping[str, Any]],
    service: str,
    items: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Read bounded pages for these cards only. Never keep an unrelated event payload."""
    wanted = {str(item["card"]): item for item in items}
    ids = [card for card, row in rows.items() if row["latest"] != row["seq"]]
    if not ids:
        return {}
    matches: dict[str, dict[str, Any]] = {}
    marks = ", ".join("?" for _ in ids)
    after: tuple[str, int] | None = None
    while True:
        more = "" if after is None else " AND (decision_id, seq) > (?, ?)"
        page = db.all(
            _FEEDBACK_FIELDS + f"FROM audit_events WHERE decision_id IN ({marks}){more} "
            "ORDER BY decision_id, seq LIMIT ?",
            (*ids, *(after or ()), _FEEDBACK_PAGE),
        )
        for event in page:
            if event["event"] != "card.feedback":
                continue
            card = event["decision_id"]
            found = _observation(event, rows[card], service, wanted[card])
            if found is not None:
                matches.setdefault(card, found)
        if len(page) < _FEEDBACK_PAGE:
            return matches
        after = page[-1]["decision_id"], page[-1]["seq"]


def _card_references(events: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    return (
        *(e["prev_hash"] for e in events),
        _sha(["card.feedback/1", *[e["hash"] for e in events]]),
    )


class _Feedback(_Decisions):
    def record_card_feedback(
        self, agent_id: str, service: str, items: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """What clinicians did with CDS Hooks cards (`POST /cds-services/{id}/feedback`, LP-23f),
        one `card.feedback` event per distinct observation. All new events and an optional
        request key commit together. An item is its card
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
        if len(cards) > 50 or len(set(cards)) != len(cards):
            raise ReviewError("send at most 50 distinct cards")
        read = _card_read(cards)
        claim = self.keyed("card_feedback")
        # History may be long. On overlap only the selected cards' own
        # sequence witnesses cause a reread. Never wait on a peer's history
        # while holding the writer, or start a fresh timeout on each pass.
        ends = clock.monotonic() + _FEEDBACK_SECONDS
        with within(ends):
            for _ in range(4):
                with self._db.snapshot() as db:
                    checked = _authorized(db.all(read.sql, read.params), agent_id, cards)
                    prior = _previous_feedback(db, checked, service, items)
                if clock.monotonic() >= ends:
                    break
                with self._db.session(exclusive=True, reads=[read, *self.key_reads(claim)]) as db:
                    if claim is not None:
                        claim.check_opening(db.found[-1][0])
                    rows = _authorized(db.found[0], agent_id, cards)
                    if checked != rows:
                        continue
                    entries = []
                    for item in items:
                        card = str(item["card"])
                        if card in prior:
                            continue
                        payload = {
                            "service": service,
                            "outcome": item["outcome"],
                            "accepted_suggestions": list(item.get("accepted_suggestions") or []),
                            "override_reason": item.get("override_reason"),
                            "outcome_timestamp": item["outcome_timestamp"],
                            "reporter": tenancy.requester(),
                        }
                        entries.append((card, self._bound(payload, rows[card]["org"])))
                    fresh = self._append_many(db, "card.feedback", entries)
                    prior.update({e["decision_id"]: e for e in fresh})
                    events = [prior[card] for card in cards]
                    if claim is not None:
                        ids = _card_references(events)
                        db.commit_with(self.key_written(db, claim, ids), "")
                        self.key_settled(db, claim, ids)
                    return events
        raise StoreBusy("row", "the card feedback changed while it was being checked")

    def replay_card_feedback(
        self, key: KeyRow, agent_id: str, service: str, items: Sequence[Mapping[str, Any]]
    ) -> Replay | None:
        """Use the ordered indexed predecessors and check every original observation."""
        cards = [str(item["card"]) for item in items]
        prior = key.ids[:-1]
        if not cards or len(prior) != len(cards) or len(set(prior)) != len(cards):
            return None
        read = _card_read(cards)
        with self._db.snapshot() as db:
            rows = _authorized(db.all(read.sql, read.params), agent_id, cards)
            if any(row["org"] != key.org for row in rows.values()):
                return None
            marks = ", ".join("?" for _ in prior)
            held = db.all(
                _FEEDBACK_FIELDS + f"FROM audit_events WHERE prev_hash IN ({marks}) "
                f"AND decision_id IN ({marks})",
                (*prior, *cards),
            )
        by_before = {e["prev_hash"]: e for e in held}
        if len(held) != len(cards) or by_before.keys() != set(prior):
            return None
        events = [by_before[locator] for locator in prior]
        if _card_references(events) != key.ids:
            return None
        for item, card, event in zip(items, cards, events, strict=True):
            if _observation(event, rows[card], service, item) is None:
                return None
        return Replay({"recorded": len(items)})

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
        feedback_id = str(ids.uuid4())
        created_at = _now()
        scope, scoped = _scope()
        claim = self.keyed("feedback")
        decision = Read(
            f"SELECT agent_id, record, org AS decision_org FROM decisions d "
            f"WHERE id = ? AND {scope}",
            (decision_id, *scoped),
        )
        reads = [
            Read(
                "SELECT id FROM feedback WHERE decision_id = ? AND COALESCE(reporter, '') = ? "
                "AND superseded_by IS NULL",
                (decision_id, reporter or ""),
            ),
            *self._note_reads(),
            self.key_lookup(claim, decision),
        ]
        # The decision, the rating it replaces and the facts a note needs, in the opening; the
        # rating, the replaced one's supersession, the note and the event in one write sent with
        # its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            earlier, *noted, found = db.found
            if not found or found[0]["decision_org"] is None:
                raise ReviewError(f"unknown decision {decision_id}")
            row = found[0]
            answer = None if expected is None else _right_answer(_record(row["record"]), expected)
            previous = earlier[0] if earlier else None
            rated = (
                feedback_id,
                decision_id,
                created_at,
                row["agent_id"],
                rating,
                reporter,
                answer and answer["question"],
                answer and answer["label"],
            )
            writes: list[Write] = [Insert("feedback", FEEDBACK_COLUMNS, (rated,))]
            if previous:
                superseded = ((previous["id"], feedback_id),)
                writes.append(Update("feedback", ("id",), ("superseded_by",), superseded))
            note_ref, kept = self._note_kept(
                noted, decision_id, "feedback.recorded", note, note_id=feedback_id
            )
            payload = {
                "feedback_id": feedback_id,
                "rating": rating,
                "reporter": reporter,
                "note": None,
                "note_ref": note_ref,
                "expected": answer,
                "replaces": previous["id"] if previous else None,
            }
            chained = self._bound(payload, row["decision_org"])
            (event,) = self._append_many(db, "feedback.recorded", [(decision_id, chained)])
            writes.extend(kept)
            self.commit_event(db, claim, event, writes)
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
    item["record"] = _record(row["record"])
    item["expected"] = (
        {"question": row["expected_question"], "label": row["expected_label"]}
        if row["expected_label"] is not None
        else None
    )
    return item
