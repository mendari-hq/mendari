# SPDX-License-Identifier: Apache-2.0
"""A review releases no kept text that nobody can read (ADR-0027, point 5), beside
tests/test_erased_actions.py.

What a deployment kept of a held action or a held draft may not open any more: sealed under a
key it lacks, served under PHI mode `hash` or `off`, or damaged in the database (its note
removed, emptied with no event, garbled or changed). It may open again once that is put back,
and a review is final, so a review never releases it and never denies the action unsaid: it is
refused whole, and says what to do. A draft erased unread is withheld. What was never kept is
read in the site's own system and reviewed as before. Every message is synthetic. SQLite and
Postgres."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.core import tenancy
from mendari.core.phi import PhiPolicy
from mendari.errors import MendariError, ReviewError, StoreBusy
from mendari.evals.feedback import feedback_dataset
from mendari.server.app import create_app
from tests.conftest import HASH_KEY_B64, message, signed_in
from tests.test_erased_actions import CONFIRM, WITHHOLD, erase, note_of
from tests.test_held_text_routes import AGENT, decide, served
from tests.test_held_texts import (
    ARGUMENT,
    LETTER,
    MODES,
    PLAIN,
    RELEASE,
    REPLY,
    chained,
    held,
    held_actions,
    of,
    resolved,
    shown,
    writing,
)

OTHER_KEY = PhiPolicy(mode="encrypt", key=b"k" * 32, hash_key=MODES["encrypt"].hash_key)
SERVED = {"another key": OTHER_KEY, "hash": MODES["hash"], "off": MODES["off"]}
DAMAGE = ("removed", "emptied", "garbled", "changed")
WAYS = (*SERVED, *DAMAGE)


@pytest.fixture
def writer(tmp_path: Path) -> Path:
    return writing(tmp_path)


def notes_of(store: AuditStore, decision_id: str, kind: str) -> list[str]:
    return [str(e["payload"]["note_ref"]["id"]) for e in of(store, decision_id, kind)]


def damage(store: AuditStore, note: str, how: str) -> None:
    """Change a kept note in the database, as no Mendari does."""
    with store._db.session(exclusive=True) as db:
        if how == "removed":
            db.all("DELETE FROM notes WHERE id = ?", (note,))
            return
        row = db.one("SELECT sealed, decision_id FROM notes WHERE id = ?", (note,))
        assert row is not None
        if how == "changed":  # it opens, and is not what was chained
            body = store._note_body({"id": note, **row})
            assert body is not None
            body["text"] += " "
            sealed: str | None = store.phi.seal_note(note, row["decision_id"], body)
            if store.phi.mode == "off":
                sealed = json.dumps(body)
        else:
            sealed = None if how == "emptied" else "{not a note"
        db.all("UPDATE notes SET sealed = ? WHERE id = ?", (sealed, note))


@contextmanager
def closed(db_target: str, writer: Path, way: str) -> Iterator[tuple[AuditStore, str]]:
    """A decision that waits, and the store it is reviewed on, which cannot open what was kept
    of its drafts and its actions."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, writer)(message(LETTER))
        if way in DAMAGE:
            for kind in ("output.held", "action.proposed"):
                for note in notes_of(store, result.id, kind):
                    damage(store, note, way)
            yield store, result.id
    if way in SERVED:
        with AuditStore(db_target, phi=SERVED[way]) as store:
            yield store, result.id


def status(way: str) -> str:
    return "missing" if way in ("removed", "emptied") else "unreadable"


def refused(store: AuditStore, decision_id: str, **review: Any) -> str:
    """The words a review is refused with, before anything is written."""
    before = chained(store)
    with pytest.raises(ReviewError) as error:
        store.resolve_review(decision_id, **review)
    assert chained(store) == before
    assert shown(store, decision_id)["review_status"] == "pending"
    return str(error.value)


# -- a held action --------------------------------------------------------------------------------


@pytest.mark.parametrize("way", WAYS)
def test_an_action_that_cannot_be_opened_is_neither_released_nor_denied_unsaid(
    db_target: str, writer: Path, way: str
) -> None:
    """Both held actions, a menu's and one that can hold free text: named, or passed over by a
    confirmation, the review is refused whole. The words give both ways on. Denied by name, or
    under another label, the review is taken as it was, and chains nothing new."""
    with closed(db_target, writer, way) as (store, decision_id):
        queue, reply = held_actions(store, decision_id)
        for names in (
            {},
            {"release_actions": [queue["id"]]},
            {"release_actions": [queue["id"], reply["id"]]},
            {"release_actions": [queue["id"]], "deny_actions": [reply["id"]]},
        ):
            said = refused(store, decision_id, **{**WITHHOLD, **names})
            assert queue["id"] in said and "cannot be opened here" in said
            for words in ("PHI key", "PHI mode", "deny_actions", "Nothing was recorded"):
                assert words in said
        said = refused(store, decision_id, **WITHHOLD, deny_actions=[queue["id"]])
        assert reply["id"] in said and queue["id"] not in said
        override = {**WITHHOLD, "final_label": "appointment"}
        assert queue["id"] in refused(store, decision_id, **override, release_actions=[queue["id"]])
        answer = store.resolve_review(
            decision_id, **WITHHOLD, deny_actions=[queue["id"], reply["id"]]
        )
        assert answer["human_override"] is False
        assert resolved(answer) == [
            ("assign_queue", "denied", "reviewer_denied"),
            ("send_reply", "denied", "reviewer_denied"),
        ]
        for event in of(store, decision_id, "action.resolved"):
            assert event["payload"]["reason"] == "reviewer_denied"
            assert "text_erased" not in event["payload"]


@pytest.mark.parametrize("way", WAYS)
def test_an_override_denies_what_cannot_be_opened_as_before(
    db_target: str, writer: Path, way: str
) -> None:
    with closed(db_target, writer, way) as (store, decision_id):
        answer = store.resolve_review(decision_id, **{**WITHHOLD, "final_label": "appointment"})
        assert {reason for _, _, reason in resolved(answer)} == {"overridden"}


def test_once_the_key_is_back_the_same_review_is_taken(db_target: str, writer: Path) -> None:
    """What was refused was not denied: with the key in the ring again, even only to read, the
    reviewer reads and releases."""
    with closed(db_target, writer, "another key") as (store, decision_id):
        _, reply = held_actions(store, decision_id)
        refused(store, decision_id, **CONFIRM, release_actions=[reply["id"]])
    ring = PhiPolicy(
        mode="encrypt",
        key=OTHER_KEY.key,
        hash_key=OTHER_KEY.hash_key,
        read_keys=(MODES["encrypt"].key,),
    )
    with AuditStore(db_target, phi=ring) as store:
        (item,) = store.pending_reviews(reader="rn-1")
        assert {text["text_status"] for text in item["outputs"]} == {"open"}
        answer = store.resolve_review(decision_id, **CONFIRM, release_actions=[reply["id"]])
        assert {outcome for _, outcome, _ in resolved(answer)} == {"released"}
        assert {text["verdict"] for text in answer["outputs"]} == {"released"}


def test_of_two_actions_the_one_that_opens_is_released(db_target: str, writer: Path) -> None:
    """Only the one that does not open is named in the refusal, and denying it frees the other."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, writer)(message(LETTER))
        queue, reply = held_actions(store, result.id)
        damage(store, note_of(store, result.id, reply["id"]), "changed")
        said = refused(store, result.id, **CONFIRM)
        assert reply["id"] in said and queue["id"] not in said
        answer = store.resolve_review(result.id, **CONFIRM, deny_actions=[reply["id"]])
        assert resolved(answer) == [
            ("assign_queue", "released", "confirmed"),
            ("send_reply", "denied", "reviewer_denied"),
        ]


def test_an_erasure_the_chain_records_stands_over_a_lost_key(db_target: str, writer: Path) -> None:
    """Erased is final: the action is denied by confirming, as tests/test_erased_actions.py
    says, whatever key the deployment has."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as first:
        result = held(first, writer)(message(LETTER))
        erase(first, result.id, "", "with its input")
    with AuditStore(db_target, phi=OTHER_KEY) as store:
        answer = store.resolve_review(result.id, **WITHHOLD)
        assert {reason for _, _, reason in resolved(answer)} == {"text_erased"}


def test_an_action_asked_for_while_the_review_is_sent_is_not_named_as_before(
    db_target: str, writer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked for after the review opened the notes and before its lock: its note was not read,
    which is no loss of a key. The reviewer was not shown it, so it is denied by its own rule."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        decision = held(store, writer)
        result = decision(message(PLAIN))
        session = store._db.session

        def late(*args: Any, **options: Any) -> Any:
            if options.get("exclusive"):
                monkeypatch.undo()
                decision.authorize_action(result.id, "assign_queue", {"queue": "refill"})
            return session(*args, **options)

        monkeypatch.setattr(store._db, "session", late)
        answer = store.resolve_review(result.id, final_label="other", reviewer="rn-1")
        assert resolved(answer) == [("assign_queue", "denied", "not_named")]


# -- a held draft ---------------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["refill", "appointment"])
@pytest.mark.parametrize("way", WAYS)
def test_a_draft_that_cannot_be_opened_is_not_released(
    db_target: str, writer: Path, way: str, label: str
) -> None:
    """Whatever the label; one of the two released is enough. The words give both ways on."""
    with closed(db_target, writer, way) as (store, decision_id):
        ids = [action["id"] for action in held_actions(store, decision_id)]
        review: dict[str, Any] = {"final_label": label, "reviewer": "rn-1", "deny_actions": ids}
        one = {"chart_note": "withhold", "reply_draft": "release"}
        for texts in (dict(RELEASE), one):
            said = refused(store, decision_id, **review, texts=texts)
            assert "'reply_draft'" in said and ("'chart_note'" in said) is (texts != one)
            for words in ("cannot be opened here", "PHI key", "withhold it", "new decision"):
                assert words in said
        answer = store.resolve_review(decision_id, **review, texts=WITHHOLD["texts"])
        assert {text["verdict"] for text in answer["outputs"]} == {"withheld"}


@pytest.mark.parametrize("mode", ["off", "encrypt"])
@pytest.mark.parametrize("way", ["by its note", "with its input", "by age"])
def test_a_draft_erased_before_its_review_is_not_released(
    db_target: str, writer: Path, mode: str, way: str
) -> None:
    with AuditStore(db_target, phi=MODES[mode]) as store:
        result = held(store, writer)(message(LETTER))
        if way == "by its note":
            note = notes_of(store, result.id, "output.held")[1]
            store.erase_note(note, erased_by="dpo@example.org", reason="request")
        else:
            erase(store, result.id, "", way)
        said = refused(store, result.id, **CONFIRM)
        assert "'reply_draft'" in said and "erased before this review" in said
        assert "Withhold it" in said and "new decision" in said and "PHI key" not in said
        one = {"chart_note": "release", "reply_draft": "withhold"}
        if way == "by its note":  # the draft that stays is released, and its actions by name
            answer = store.resolve_review(result.id, **{**CONFIRM, "texts": one})
            assert [t["verdict"] for t in answer["outputs"]] == ["released", "withheld"]
        else:
            assert "'chart_note'" in refused(store, result.id, **{**CONFIRM, "texts": one})
            store.resolve_review(result.id, **WITHHOLD)
        assert store.verify(notes=True)["ok"]


def test_a_draft_erased_just_before_the_review_s_lock_is_seen(
    db_target: str, writer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, writer)(message(LETTER))
        session = store._db.session

        def late(*args: Any, **options: Any) -> Any:
            if options.get("exclusive"):
                monkeypatch.undo()
                with AuditStore(db_target, phi=store.phi) as other:
                    note = notes_of(other, result.id, "output.held")[0]
                    other.erase_note(note, erased_by="dpo@example.org", reason="request")
            return session(*args, **options)

        monkeypatch.setattr(store._db, "session", late)
        with pytest.raises(ReviewError, match="'chart_note', whose text was erased"):
            store.resolve_review(result.id, **CONFIRM)
        assert shown(store, result.id)["review_status"] == "pending"


@pytest.mark.parametrize("kept", ["hash mode", "an agent that keeps hashes"])
def test_what_was_never_kept_is_reviewed_as_before(
    db_target: str, tmp_path: Path, kept: str
) -> None:
    """Its reviewer reads it where the site shows it, whatever this deployment opens now."""
    folder = writing(tmp_path, store_input="full" if kept == "hash mode" else "hash")
    with AuditStore(db_target, phi=MODES["hash" if kept == "hash mode" else "encrypt"]) as store:
        result = held(store, folder)(message(LETTER))
        _, reply = held_actions(store, result.id)
    with AuditStore(db_target, phi=OTHER_KEY) as store:
        answer = store.resolve_review(result.id, **CONFIRM, release_actions=[reply["id"]])
        assert {outcome for _, outcome, _ in resolved(answer)} == {"released"}
        assert {text["verdict"] for text in answer["outputs"]} == {"released"}


# -- what the queue and the record say -----------------------------------------------------------


@pytest.mark.parametrize("way", WAYS)
def test_the_queue_and_the_record_say_what_the_review_will_hold_to(
    db_target: str, writer: Path, way: str
) -> None:
    """To whoever asks, a reader of inputs or not, and nothing of the texts. Where the
    decision's input does not open either, they say that too, and chain no reading of it."""
    with closed(db_target, writer, way) as (store, decision_id):
        for reader in (None, "rn-1"):
            (queued,) = store.pending_reviews(reader=reader)
            for item in (queued, shown(store, decision_id, reader=reader)):
                waiting = [a for a in item["actions"] if a["disposition"] == "held"]
                assert {a["arguments_status"] for a in waiting} == {status(way)}
                assert all(a["arguments"] is None for a in waiting)
                assert {t["text_status"] for t in item["outputs"]} == {status(way)}
                said = json.dumps({"o": item["outputs"], "a": item["actions"]})
                assert ARGUMENT not in said and REPLY not in said
                assert item.get("input_status") == ("unreadable" if way in SERVED else None)
                if way in SERVED:
                    assert item["input_restricted"] is True
                    assert item["record"]["input"] is None and "input_read" not in item
        assert len(of(store, decision_id, "input.read")) == (2 if way in DAMAGE else 0)


@pytest.mark.parametrize("column", ["ciphertext", "details"])
@pytest.mark.parametrize("reader", [None, "rn-1"])
def test_an_input_that_does_not_open_hides_no_other_decision(
    db_target: str, writer: Path, reader: str | None, column: str
) -> None:
    """Its evidence, sealed beside it, opens with it or neither is shown. A list made to be
    exported still fails, naming why: it would leave a case out unsaid."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        decision = held(store, writer)
        lost, stays = decision(message(LETTER)), decision(message(LETTER))
        for result in (lost, stays):
            store.record_feedback(result.id, rating="up", reporter="r")
        with store._db.session(exclusive=True) as db:
            db.all(
                f"UPDATE decision_inputs SET {column} = ? WHERE decision_id = ?",
                (store.phi.seal_note("n", lost.id, {}), lost.id),
            )
        items = {item["id"]: item for item in store.pending_reviews(reader=reader)}
        assert items[lost.id]["input_status"] == "unreadable"
        assert items[lost.id]["record"]["input"] is None
        assert "input_status" not in items[stays.id]
        assert (items[stays.id]["record"]["input"] is not None) is bool(reader)
        if reader:
            with pytest.raises(MendariError, match="does not decrypt"):
                store.feedback(reader=reader)
        else:
            assert len(store.feedback()) == 2


@pytest.mark.parametrize("reader", [None, "rn-1"])
def test_an_input_shown_to_nobody_is_not_parsed_to_say_whether_it_opens(
    db_target: str, writer: Path, reader: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue and the record say whether it opens to whoever asks. An input can be long, and
    a queue holds many: one that nobody is shown is decrypted, never parsed."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, writer)(message(LETTER))
        with store._db.session(exclusive=True) as db:  # evidence, sealed beside the input
            beside = store.phi.seal_details(result.id, {"evidence": {}})
            db.all("UPDATE decision_inputs SET details = ?", (beside,))
        parsed: list[str] = []
        opening = PhiPolicy.open

        def seen(self: PhiPolicy, kind: Any, token: str, *ids: str) -> tuple[Any, str]:
            parsed.append(kind)
            return opening(self, kind, token, *ids)

        monkeypatch.setattr(PhiPolicy, "open", seen)
        (queued,) = store.pending_reviews(reader=reader)
        for item in (queued, shown(store, result.id, reader=reader)):
            assert "input_status" not in item
            assert (item["record"]["input"] is not None) is bool(reader)
        assert "note" in parsed
        assert parsed.count("input") == parsed.count("details") == (2 if reader else 0)


def test_evidence_too_deep_to_read_is_unreadable_and_a_store_that_cannot_answer_is_not(
    db_target: str, writer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As for a note, below: an input is not called damaged because the store, or a key
    service, cannot answer now."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, writer)(message(LETTER))
        with monkeypatch.context() as patched:
            patched.setattr("mendari.core.phi._canonical", lambda value: "[" * 200_000)
            deep = store.phi.seal_details(result.id, None)
        with store._db.session(exclusive=True) as db:
            db.all(
                "UPDATE decision_inputs SET details = ? WHERE decision_id = ?", (deep, result.id)
            )
        (item,) = store.pending_reviews(reader="rn-1")
        assert (item["input_status"], item["record"]["input"]) == ("unreadable", None)

        def busy(row: Any) -> Any:
            raise StoreBusy("lock")

        monkeypatch.setattr(store, "_opened", busy)
        with pytest.raises(StoreBusy):
            store.pending_reviews(reader="rn-1")


@pytest.mark.parametrize("salt", [None, "", "c2hvcnQ=", 7])
def test_a_note_whose_salt_is_not_one_is_unreadable(
    db_target: str, writer: Path, salt: Any
) -> None:
    """Its text is there, and nothing can hold it against what was chained."""
    with AuditStore(db_target, phi=MODES["off"]) as store:
        result = held(store, writer)(message(LETTER))
        queue, _ = held_actions(store, result.id)
        note = note_of(store, result.id, queue["id"])
        with store._db.session(exclusive=True) as db:
            row = db.one("SELECT sealed FROM notes WHERE id = ?", (note,))
            assert row is not None
            body = json.dumps({**json.loads(row["sealed"]), "salt": salt})
            db.all("UPDATE notes SET sealed = ? WHERE id = ?", (body, note))
        stands = {a["id"]: a["arguments_status"] for a in shown(store, result.id)["actions"]}
        assert stands[queue["id"]] == "unreadable"
        assert queue["id"] in refused(store, result.id, **CONFIRM)


def test_a_review_opens_no_note_of_another_organization(db_target: str, writer: Path) -> None:
    """The notes a review reads before its lock are its own organization's, as the decision it
    then reads under the lock is."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, writer)(message(LETTER))
        seen, opened = store._notes_opened(result.id)
        assert seen and len(opened) == 5 and None not in opened.values()
        with tenancy.acting_for("clinic-a"):
            assert store._notes_opened(result.id) == (0, {})
            with pytest.raises(ReviewError, match="unknown decision"):
                store.resolve_review(result.id, **CONFIRM)


def test_a_note_too_deep_to_read_is_unreadable_and_a_store_that_cannot_answer_is_not(
    db_target: str, writer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever is wrong with a note is said of the note. A store that cannot answer now says
    nothing of it: that is not to be read as damage."""
    with AuditStore(db_target, phi=MODES["off"]) as store:
        result = held(store, writer)(message(LETTER))
        note = notes_of(store, result.id, "output.held")[0]
        with store._db.session(exclusive=True) as db:
            deep = '{"text":' + "[" * 200_000
            db.all("UPDATE notes SET sealed = ? WHERE id = ?", (deep, note))
        stands = [t["text_status"] for t in shown(store, result.id)["outputs"]]
        assert stands == ["unreadable", "open"]

        def busy(row: Any) -> Any:
            raise StoreBusy("lock")

        monkeypatch.setattr(store, "_note_body", busy)
        with pytest.raises(StoreBusy):
            shown(store, result.id)


def test_a_note_moved_to_another_decision_is_missing_from_its_own(
    db_target: str, writer: Path
) -> None:
    """Its own decision's review finds none there, so its queue and record say so too."""
    with AuditStore(db_target, phi=MODES["off"]) as store:
        decision = held(store, writer)
        first, second = decision(message(LETTER)), decision(message(LETTER))
        queue, _ = held_actions(store, first.id)
        with store._db.session(exclusive=True) as db:
            note = note_of(store, first.id, queue["id"])
            db.all("UPDATE notes SET decision_id = ? WHERE id = ?", (second.id, note))
        stands = {a["id"]: a["arguments_status"] for a in shown(store, first.id)["actions"]}
        assert stands[queue["id"]] == "missing"
        assert queue["id"] in refused(store, first.id, **CONFIRM)


def test_a_rating_s_note_that_cannot_be_opened_says_so(db_target: str, writer: Path) -> None:
    """The rest of the list is still read: one lost note is no longer an error for them all."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as first:
        result = held(first, writer)(message(LETTER))
        first.record_feedback(result.id, rating="up", reporter="r", note="a synthetic note")
    with AuditStore(db_target, phi=MODES["off"]) as store:
        (rating,) = store.feedback()
        assert (rating["note_status"], rating["note"]) == ("unreadable", None)


@pytest.mark.parametrize("way", ["another key", "garbled", "erased", None])
def test_an_export_of_ratings_says_which_note_it_could_not_give(
    db_target: str, writer: Path, way: str | None
) -> None:
    """The decision's input opens, so its case is exported. A note the rater wrote and nobody
    can read is not told as no note."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, writer)(message(LETTER))
        rating = store.record_feedback(result.id, rating="down", reporter="r", note="a note")
        store.record_feedback(result.id, rating="down", reporter="another")
        if way == "garbled":
            damage(store, rating["id"], way)
        elif way == "erased":
            store.erase_note(rating["id"], erased_by="operator", reason="request")
        elif way:
            sealed = OTHER_KEY.seal_note(rating["id"], result.id, {"text": "a note"})
            with store._db.session(exclusive=True) as db:
                db.all("UPDATE notes SET sealed = ? WHERE id = ?", (sealed, rating["id"]))
        (record,), skipped = feedback_dataset(store, agent_id=result.agent_id, reader="rn-1")
        assert skipped == 0 and record["input"] == message(LETTER)
        said = {f["reporter"]: (f["note_status"], f["note"]) for f in record["feedback"]}
        stands = {None: ("open", "a note"), "erased": ("erased", None)}
        assert said == {"r": stands.get(way, ("unreadable", None)), "another": (None, None)}


def test_whether_a_note_opens_is_found_before_the_chain_s_lock(
    db_target: str, writer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No note is opened while the review holds the lock every chained write waits for."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, writer)(message(LETTER))
        steps: list[str] = []
        session, opened = store._db.session, store._note_opened

        def taken(*args: Any, **options: Any) -> Any:
            steps.append("lock" if options.get("exclusive") else "read")
            return session(*args, **options)

        def opening(row: Any) -> Any:
            steps.append("open")
            return opened(row)

        monkeypatch.setattr(store._db, "session", taken)
        monkeypatch.setattr(store, "_note_opened", opening)
        store.resolve_review(result.id, **CONFIRM)
        assert steps == ["read", *["open"] * 5, "lock"]
        assert of(store, result.id, "input.read") == []  # shown to nobody: no reading


# -- over HTTP ------------------------------------------------------------------------------------


def test_the_api_refuses_it_and_says_so_in_the_queue_and_in_its_description(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server under PHI mode `hash` over what an encrypted one sealed."""
    monkeypatch.setenv("MENDARI_PHI_MODE", "hash")
    monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    paths = served(tmp_path)
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        result = held(store, paths[0] / "writes-and-acts-full")(message(LETTER))
    with TestClient(create_app(db_path=db_target, agents_paths=paths)) as http:
        (queued,) = http.get("/api/review").json()
        waiting = [a for a in queued["actions"] if a["disposition"] == "held"]
        assert {a["arguments_status"] for a in waiting} == {"unreadable"}
        assert {t["text_status"] for t in queued["outputs"]} == {"unreadable"}
        url = f"/api/review/{result.id}"
        for body, word in ((CONFIRM, "'reply_draft'"), (WITHHOLD, waiting[0]["id"])):
            answer = http.post(url, json=body, headers={"Idempotency-Key": "a-synthetic-review"})
            assert answer.status_code == 409 and word in answer.json()["detail"], answer.text
            assert REPLY not in answer.text
        ids = [a["id"] for a in waiting]
        # Nothing was recorded, under the same key either.
        answer = http.post(
            url,
            json={**WITHHOLD, "deny_actions": ids},
            headers={"Idempotency-Key": "a-synthetic-review"},
        )
        assert answer.status_code == 200, answer.text
        described = http.get("/openapi.json").json()
    fields = described["components"]["schemas"]["ReviewRequest"]["properties"]
    for name in ("texts", "release_actions", "deny_actions"):
        assert "unreadable" in fields[name]["description"], name
    review = described["paths"]["/api/review/{decision_id}"]["post"]["description"]
    for words in (fields["release_actions"]["description"], review):
        assert "PHI key or the PHI mode" in " ".join(words.split())
    for path, method in (
        ("/api/review", "get"),
        ("/api/review/{decision_id}", "post"),
        ("/api/audit/{decision_id}", "get"),
    ):
        assert "unreadable" in described["paths"][path][method]["description"], path
    erasing = described["paths"]["/api/audit/{decision_id}/erase"]["post"]["description"]
    assert "the drafts it holds can then never be released" in erasing


def test_with_the_key_gone_a_signed_in_reviewer_reaches_every_way_on(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue and the record say what does not open, and hold the ids the review names; a
    decision kept under the present key is read beside it."""
    paths = served(tmp_path)
    for policy in (MODES["encrypt"], OTHER_KEY):
        with AuditStore(db_target, phi=policy) as store:
            result = held(store, paths[0] / "writes-and-acts-full")(message(LETTER))
            if policy is not OTHER_KEY:
                lost = result.id
    monkeypatch.setenv("MENDARI_PHI_MODE", "encrypt")
    monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", base64.b64encode(OTHER_KEY.hash_key).decode())
    monkeypatch.setenv("MENDARI_PHI_KEY", base64.b64encode(OTHER_KEY.key).decode())
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari")
    with AuditStore(db_target, phi=OTHER_KEY) as store:
        reviewer = signed_in(store, role="reviewer")
    app = create_app(db_path=db_target, agents_paths=paths)
    with TestClient(app, base_url="https://mendari.test", headers=reviewer) as http:
        queue = http.get("/api/review")
        assert queue.status_code == 200, queue.text
        items = {item["id"]: item for item in queue.json()}
        assert items[result.id]["record"]["input"] == message(LETTER)
        assert {t["text_status"] for t in items[result.id]["outputs"]} == {"open"}
        one = http.get(f"/api/audit/{lost}")
        assert one.status_code == 200, one.text
        for item in (items[lost], one.json()):
            assert item["input_status"] == "unreadable" and item["record"]["input"] is None
            assert {t["text_status"] for t in item["outputs"]} == {"unreadable"}
        ids = [a["id"] for a in items[lost]["actions"] if a["disposition"] == "held"]
        answer = http.post(f"/api/review/{lost}", json={**WITHHOLD, "deny_actions": ids})
        assert answer.status_code == 200, answer.text


def test_without_sign_in_what_opens_and_is_shown_to_nobody_is_still_released(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The residual that ADR-0027 (point 5) and the threat model's E23 name: with nobody to log
    a reading against, `encrypt` shows a kept text to no one, and a review judges only whether
    it opens. Its reviewer reads it where the caller shows it."""
    monkeypatch.setenv("MENDARI_PHI_MODE", "encrypt")
    monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    monkeypatch.setenv("MENDARI_PHI_KEY", base64.b64encode(OTHER_KEY.key).decode())
    app = create_app(db_path=db_target, agents_paths=served(tmp_path))
    with TestClient(app) as http:
        hold = http.post("/api/holds", json={"agent_id": AGENT, "reason": "a drill"})
        assert hold.status_code == 201, hold.text
        decided = decide(http, LETTER)
        (queued,) = http.get("/api/review").json()
        waiting = [a for a in queued["actions"] if a["disposition"] == "held"]
        assert {a["arguments_status"] for a in waiting} == {"sealed"}
        assert {t["text_status"] for t in queued["outputs"]} == {"sealed"}
        body = {**CONFIRM, "release_actions": [a["id"] for a in waiting]}
        answer = http.post(f"/api/review/{decided['id']}", json=body)
        assert answer.status_code == 200, answer.text
        assert {t["verdict"] for t in answer.json()["outputs"]} == {"released"}
        assert {a["disposition"] for a in answer.json()["actions"]} == {"released"}


def test_an_erased_draft_is_refused_over_http(db_target: str, tmp_path: Path) -> None:
    app = create_app(db_path=db_target, agents_paths=served(tmp_path))
    with TestClient(app) as http:
        hold = http.post("/api/holds", json={"agent_id": AGENT, "reason": "a drill"})
        assert hold.status_code == 201, hold.text
        decided = decide(http, LETTER)
        gone = http.post(f"/api/audit/{decided['id']}/erase", json={"reason": "request"})
        assert gone.status_code == 200, gone.text
        answer = http.post(f"/api/review/{decided['id']}", json=CONFIRM)
        assert answer.status_code == 409
        assert "whose text was erased before this review" in answer.json()["detail"]
