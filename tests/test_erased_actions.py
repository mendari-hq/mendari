# SPDX-License-Identifier: Apache-2.0
"""A held action whose kept text was erased before its review is never released (ADR-0027,
point 5): nobody can read what the release would let out.

Its text (the name and the arguments, the note of its `action.proposed`) goes on request, at
its own age, or with its decision's input, while the decision still waits. Confirming the label
then denies the action (`text_erased`); a review that names it to release is refused whole. The
fact is read from the chain, under the lock the review writes in. An action whose text was never
kept was not erased, and is reviewed as before. Every message is synthetic. SQLite and Postgres."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore, Decision
from mendari.cli import main
from mendari.core import tenancy
from mendari.core.audit import _review
from mendari.core.phi import PhiPolicy
from mendari.errors import ReviewError
from mendari.server.app import create_app
from mendari.standards import audit_fhir
from tests.conftest import message
from tests.test_held_text_routes import AGENT, decide, served
from tests.test_held_texts import (
    LETTER,
    MODES,
    PLAIN,
    RELEASE,
    chained,
    held,
    held_actions,
    of,
    resolved,
    shown,
    writing,
)

WAYS = ("by its note", "with its input", "by age")
CONFIRM: dict[str, Any] = {"final_label": "refill", "reviewer": "rn-1", "texts": dict(RELEASE)}


@pytest.fixture
def writer(tmp_path: Path) -> Path:
    return writing(tmp_path)


@pytest.fixture(params=["off", "encrypt"])
def store(db_target: str, request: pytest.FixtureRequest) -> Iterator[AuditStore]:
    """A store that keeps texts: plain, and sealed."""
    with AuditStore(db_target, phi=MODES[request.param]) as opened:
        yield opened


def note_of(store: AuditStore, decision_id: str, action_id: str) -> str:
    """The id of the note that keeps an action's text."""
    (event,) = (
        e
        for e in of(store, decision_id, "action.proposed")
        if e["payload"]["action_id"] == action_id
    )
    return str(event["payload"]["note_ref"]["id"])


def erase(store: AuditStore, decision_id: str, action_id: str, way: str = "by its note") -> None:
    if way == "by its note":
        note = note_of(store, decision_id, action_id)
        store.erase_note(note, erased_by="dpo@example.org", reason="request")
    elif way == "with its input":
        store.erase_input(decision_id, erased_by="dpo@example.org", reason="request")
    else:
        assert store.purge(0, source="command")["notes"] > 0


@pytest.mark.parametrize("way", WAYS)
def test_confirming_the_label_denies_an_action_whose_text_was_erased(
    store: AuditStore, writer: Path, way: str
) -> None:
    """However the text went, and whether or not its arguments could hold free text: the menu
    action that the label alone releases is denied too. It is no override. The chain holds a
    reason 0.6.0 knows, and beside it a key of its own that says which denial it was."""
    result = held(store, writer)(message(LETTER))
    queue, reply = held_actions(store, result.id)
    erase(store, result.id, queue["id"], way)
    if way == "by its note":  # one note at a time
        erase(store, result.id, reply["id"])
    answer = store.resolve_review(result.id, **CONFIRM)
    assert answer["human_override"] is False
    assert resolved(answer) == [
        ("assign_queue", "denied", "text_erased"),
        ("send_reply", "denied", "text_erased"),
    ]
    assert of(store, result.id, "action.resolved")[0]["payload"] == {
        "action_id": queue["id"],
        "name": "assign_queue",
        "effect": "write",
        "disposition": "denied",
        "reason": "not_named",
        "text_erased": True,
        "reviewer": "rn-1",
        "org": tenancy.DEFAULT_ORG,
    }
    stands = {a["id"]: (a["disposition"], a["reason"]) for a in shown(store, result.id)["actions"]}
    assert stands[queue["id"]] == stands[reply["id"]] == ("denied", "text_erased")
    assert store.verify(notes=True)["ok"]


@pytest.mark.parametrize("label", ["refill", "appointment"])
@pytest.mark.parametrize("way", WAYS)
def test_a_review_that_names_it_to_release_is_refused_whole(
    store: AuditStore, writer: Path, way: str, label: str
) -> None:
    """Whatever the label, before anything is written; the refusal says which action, why and
    what to do. The same review without the name is taken."""
    result = held(store, writer)(message(LETTER))
    queue, reply = held_actions(store, result.id)
    erase(store, result.id, reply["id"], way)
    before = chained(store)
    review = {**CONFIRM, "final_label": label}
    with pytest.raises(ReviewError) as refused:
        store.resolve_review(result.id, **review, release_actions=[reply["id"]])
    said = str(refused.value)
    assert reply["id"] in said and "erased before this review" in said
    assert "release_actions" in said and "text_erased" in said and "new decision" in said
    assert queue["id"] not in said
    assert chained(store) == before and shown(store, result.id)["review_status"] == "pending"
    assert store.resolve_review(result.id, **review)["final_label"] == label


def test_of_two_actions_the_one_whose_text_stays_is_released_as_before(
    store: AuditStore, writer: Path
) -> None:
    decision = held(store, writer)
    first, second = decision(message(LETTER)), decision(message(LETTER))
    queue, reply = held_actions(store, first.id)
    erase(store, first.id, reply["id"])
    assert resolved(store.resolve_review(first.id, **CONFIRM)) == [
        ("assign_queue", "released", "confirmed"),
        ("send_reply", "denied", "text_erased"),
    ]
    queue, reply = held_actions(store, second.id)
    erase(store, second.id, queue["id"])
    named = store.resolve_review(second.id, **CONFIRM, release_actions=[reply["id"]])
    assert resolved(named) == [
        ("assign_queue", "denied", "text_erased"),
        ("send_reply", "released", "confirmed"),
    ]


def test_an_override_and_a_reviewer_s_refusal_keep_their_own_reasons(
    store: AuditStore, writer: Path
) -> None:
    decision = held(store, writer)
    first, second = decision(message(LETTER)), decision(message(LETTER))
    for result in (first, second):
        erase(store, result.id, "", "with its input")
    other = store.resolve_review(first.id, **{**CONFIRM, "final_label": "appointment"})
    assert other["human_override"] is True
    assert {reason for _, _, reason in resolved(other)} == {"overridden"}
    queue, _ = held_actions(store, second.id)
    answer = store.resolve_review(second.id, **CONFIRM, deny_actions=[queue["id"]])
    assert resolved(answer) == [
        ("assign_queue", "denied", "reviewer_denied"),
        ("send_reply", "denied", "text_erased"),
    ]


def test_the_reason_comes_before_not_named_when_a_text_is_withheld(
    store: AuditStore, writer: Path
) -> None:
    result = held(store, writer)(message(LETTER))
    queue, _ = held_actions(store, result.id)
    erase(store, result.id, queue["id"])
    withheld = {"chart_note": "release", "reply_draft": "withhold"}
    assert resolved(store.resolve_review(result.id, **{**CONFIRM, "texts": withheld})) == [
        ("assign_queue", "denied", "text_erased"),
        ("send_reply", "denied", "not_named"),
    ]


@pytest.mark.parametrize("kept", ["hash mode", "an agent that keeps hashes"])
def test_a_text_that_was_never_kept_was_not_erased(
    db_target: str, tmp_path: Path, kept: str
) -> None:
    """Under PHI mode `hash`, or for an agent that keeps only hashes, there is no text to
    erase: the review releases as it did, after a purge of everything too."""
    folder = writing(tmp_path, store_input="full" if kept == "hash mode" else "hash")
    with AuditStore(db_target, phi=MODES["hash" if kept == "hash mode" else "off"]) as store:
        result = held(store, folder)(message(LETTER))
        queue, reply = held_actions(store, result.id)
        assert queue["arguments_status"] == reply["arguments_status"] == "not_kept"
        store.purge(0, source="command")
        answer = store.resolve_review(result.id, **CONFIRM, release_actions=[reply["id"]])
        assert resolved(answer) == [
            ("assign_queue", "released", "confirmed"),
            ("send_reply", "released", "confirmed"),
        ]


@pytest.mark.parametrize("opened_as", ["another key", "hash", "off"])
def test_a_kept_text_that_cannot_be_opened_here_is_reviewed_as_before(
    db_target: str, writer: Path, opened_as: str
) -> None:
    """The residual the threat model names (E23): nothing was erased, the text is there, and
    this deployment has no key to it. The review still releases both, each by its own rule.
    Whoever closes the gap changes this test, the threat model and ADR-0027 with it."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as first:
        result = held(first, writer)(message(LETTER))
        _, reply = held_actions(first, result.id)
    other = PhiPolicy(mode="encrypt", key=b"k" * 32, hash_key=MODES["encrypt"].hash_key)
    with AuditStore(db_target, phi=other if opened_as == "another key" else MODES[opened_as]) as s:
        if opened_as != "another key":  # the queue says it is sealed; it never says erased
            (item,) = s.pending_reviews(reader="rn-1")
            waiting = [a for a in item["actions"] if a["disposition"] == "held"]
            assert [a["arguments_status"] for a in waiting] == ["sealed", "sealed"]
        answer = s.resolve_review(result.id, **CONFIRM, release_actions=[reply["id"]])
        assert {outcome for _, outcome, _ in resolved(answer)} == {"released"}


@pytest.mark.parametrize("damage", ["emptied", "removed"])
def test_a_note_emptied_with_no_event_is_missing_and_not_erased(
    store: AuditStore, writer: Path, damage: str
) -> None:
    """The chain alone says erased, in the queue and the record as in the review, so neither
    calls unreleasable what the review releases. A note changed in the database is damage:
    `missing`, and `verify --notes` reports it."""
    result = held(store, writer)(message(LETTER))
    note = note_of(store, result.id, held_actions(store, result.id)[0]["id"])
    change = "UPDATE notes SET sealed = NULL" if damage == "emptied" else "DELETE FROM notes"
    with store._db.session(exclusive=True) as db:
        db.all(f"{change} WHERE id = ?", (note,))
    (item,) = store.pending_reviews(reader="rn-1")
    for seen in (item["actions"], shown(store, result.id)["actions"]):
        (queue,) = (a for a in seen if a["name"] == "assign_queue")
        assert queue["arguments_status"] == "missing"
    assert store.verify(notes=True)["ok"] is False
    assert resolved(store.resolve_review(result.id, **CONFIRM))[0] == (
        "assign_queue",
        "released",
        "confirmed",
    )


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("read", ["queue", "record"])
def test_an_erasure_while_the_queue_or_a_record_is_read_is_no_damage(
    store: AuditStore,
    db_target: str,
    writer: Path,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    way: str,
) -> None:
    """The events are read, then the notes. A text erased in between is `erased` in that very
    answer, with its event, and never `missing`, which tells the reader to look for damage."""
    result = held(store, writer)(message(LETTER))
    queue, _ = held_actions(store, result.id)
    before = len(of(store, result.id, "note.erased"))
    reveal = store.reveal_inputs

    def late(*args: Any, **options: Any) -> Any:
        monkeypatch.undo()
        with AuditStore(db_target, phi=store.phi) as other:
            erase(other, result.id, queue["id"], way)
        return reveal(*args, **options)

    monkeypatch.setattr(store, "reveal_inputs", late)
    if read == "queue":
        (item,) = store.pending_reviews(reader="rn-1")
    else:
        found = store.get(result.id, reader="rn-1")
        assert found is not None
        item = found
        seqs = [event["seq"] for event in item["events"]]
        assert seqs == sorted(set(seqs))
        gone = [e["payload"]["note_id"] for e in item["events"] if e["event"] == "note.erased"]
        assert len(gone) == len(set(gone)) == len(of(store, result.id, "note.erased")) - before
    stands = {a["id"]: a["arguments_status"] for a in item["actions"]}
    assert stands[queue["id"]] == "erased"
    assert "missing" not in stands.values()
    assert store.verify(notes=True)["ok"]


def test_another_note_s_erasure_stops_no_action(store: AuditStore, writer: Path) -> None:
    """Only its own text's erasure counts: a held text's, a rating's and another decision's
    leave the actions as they were."""
    decision = held(store, writer)
    result, other = decision(message(LETTER)), decision(message(LETTER))
    rating = store.record_feedback(result.id, rating="up", reporter="r", note="a synthetic note")
    texts = [e["payload"]["note_ref"]["id"] for e in of(store, result.id, "output.held")]
    for note in (rating["id"], *texts):
        store.erase_note(note, erased_by="dpo@example.org", reason="request")
    store.erase_input(other.id, erased_by="dpo@example.org", reason="request")
    _, reply = held_actions(store, result.id)
    # The held texts were erased unread, and take the verdict they are given, as before.
    answer = store.resolve_review(result.id, **CONFIRM, release_actions=[reply["id"]])
    assert {outcome for _, outcome, _ in resolved(answer)} == {"released"}
    assert [text["verdict"] for text in answer["outputs"]] == ["released", "released"]


def test_an_action_asked_for_after_the_input_went_keeps_a_text_of_its_own(
    store: AuditStore, writer: Path
) -> None:
    """The erasure of its decision's input took what was kept then. What is asked for later is
    kept, read and released by name. Asked again in the same words, an erased one answers as it
    stands and gets no text back."""
    decision = held(store, writer)
    result = decision(message(PLAIN))
    words = {"message": "A synthetic reply."}
    first = decision.authorize_action(result.id, "send_reply", words)
    store.erase_input(result.id, erased_by="dpo@example.org", reason="request")
    again = decision.authorize_action(result.id, "send_reply", words)
    assert again["repeated"] is True and again["id"] == first["id"]
    later = decision.authorize_action(result.id, "send_reply", {"message": "Another reply."})
    answer = store.resolve_review(
        result.id, final_label="other", reviewer="rn-1", release_actions=[later["id"]]
    )
    assert [(a["id"], a["reason"]) for a in answer["actions"]] == [
        (first["id"], "text_erased"),
        (later["id"], "confirmed"),
    ]


# -- beside another writer ------------------------------------------------------------------------


def test_an_erasure_just_before_the_review_s_lock_is_seen(
    store: AuditStore, db_target: str, writer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The text goes after the review began and before its transaction did: the last moment the
    review does not hold the chain's lock."""
    result = held(store, writer)(message(LETTER))
    queue, _ = held_actions(store, result.id)
    session = store._db.session

    def late(*args: Any, **options: Any) -> Any:
        monkeypatch.undo()
        with AuditStore(db_target, phi=store.phi) as other:
            erase(other, result.id, queue["id"])
        return session(*args, **options)

    monkeypatch.setattr(store._db, "session", late)
    answer = store.resolve_review(result.id, **CONFIRM)
    assert resolved(answer)[0] == ("assign_queue", "denied", "text_erased")


def test_an_erasure_just_after_the_review_s_lock_waits_for_it(
    store: AuditStore, db_target: str, writer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked for while the review holds the lock, the erasure is chained after the release: the
    text was there when the action was judged."""
    result = held(store, writer)(message(LETTER))
    queue, _ = held_actions(store, result.id)
    note = note_of(store, result.id, queue["id"])
    failed: list[BaseException] = []
    done = threading.Event()
    other = AuditStore(db_target, phi=store.phi)  # opened before: an open waits for the lock

    def erasing() -> None:
        try:
            other.erase_note(note, erased_by="dpo@example.org", reason="request")
        except BaseException as error:
            failed.append(error)
        finally:
            done.set()

    thread = threading.Thread(target=erasing)
    now = _review._now

    def judged() -> str:  # under the lock, once the actions were judged releasable
        monkeypatch.undo()
        thread.start()
        assert not done.wait(0.5)
        return now()

    monkeypatch.setattr(_review, "_now", judged)
    with other:
        answer = store.resolve_review(result.id, **CONFIRM)
        thread.join(30)
    assert done.is_set() and failed == []
    assert resolved(answer)[0] == ("assign_queue", "released", "confirmed")
    kinds = [event["event"] for event in of(store, result.id)]
    assert kinds.index("action.resolved") < kinds.index("note.erased")
    assert shown(store, result.id)["actions"][1]["disposition"] == "released"
    assert store.verify(notes=True)["ok"]


# -- a chain written before this rule -------------------------------------------------------------


def test_a_release_chained_before_this_rule_reads_and_verifies_as_it_did(
    store: AuditStore, writer: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An engine before this one released an action whose text was gone. The rule is for a
    review made now: that chain verifies, and its action stands released."""
    result = held(store, writer)(message(LETTER))
    erase(store, result.id, "", "with its input")
    monkeypatch.setattr(_review.actions, "erased", lambda action: False)
    assert resolved(store.resolve_review(result.id, **CONFIRM))[0][1:] == ("released", "confirmed")
    monkeypatch.undo()
    queue = shown(store, result.id)["actions"][1]
    assert (queue["disposition"], queue["reason"]) == ("released", "confirmed")
    assert queue["arguments_status"] == "erased"
    assert store.verify(notes=True)["ok"]


# -- over HTTP ------------------------------------------------------------------------------------


@pytest.fixture
def client(db_target: str, tmp_path: Path) -> Iterator[tuple[TestClient, AuditStore]]:
    app = create_app(db_path=db_target, agents_paths=served(tmp_path))
    with TestClient(app) as opened, AuditStore(db_target) as store:
        hold = opened.post("/api/holds", json={"agent_id": AGENT, "reason": "a drill"})
        assert hold.status_code == 201, hold.text
        yield opened, store


def test_the_queue_says_the_text_was_erased_and_the_review_is_held_to_it(
    client: tuple[TestClient, AuditStore],
) -> None:
    http, _ = client
    decided = decide(http, LETTER)
    gone = http.post(f"/api/audit/{decided['id']}/erase", json={"reason": "request"})
    assert gone.status_code == 200, gone.text
    (queued,) = (item for item in http.get("/api/review").json() if item["id"] == decided["id"])
    waiting = [a for a in queued["actions"] if a["disposition"] == "held"]
    assert [a["arguments_status"] for a in waiting] == ["erased", "erased"]
    url = f"/api/review/{decided['id']}"
    refused = http.post(url, json={**CONFIRM, "release_actions": [waiting[0]["id"]]})
    assert refused.status_code == 409 and "erased before this review" in refused.json()["detail"]
    answer = http.post(url, json=CONFIRM)
    assert answer.status_code == 200, answer.text
    assert {a["reason"] for a in answer.json()["actions"]} == {"text_erased"}
    assert http.get("/api/audit/verify").json()["ok"]


@pytest.mark.parametrize("first", ["the erasure", "the review"])
def test_a_review_repeated_by_its_key_answers_as_it_first_did(
    client: tuple[TestClient, AuditStore], first: str
) -> None:
    """The repeat is the answer that was chained: an action denied for its erased text stays
    so, and one released before its text went was released."""
    http, store = client
    decided = decide(http, LETTER)
    steps: list[Callable[[], Any]] = [
        lambda: store.erase_input(decided["id"], erased_by="dpo@example.org", reason="request"),
        lambda: http.post(
            f"/api/review/{decided['id']}",
            json=CONFIRM,
            headers={"Idempotency-Key": "a-synthetic-review"},
        ),
    ]
    if first == "the review":
        steps.reverse()
    done = [step() for step in steps]
    once = done[1] if first == "the erasure" else done[0]
    assert once.status_code == 200, once.text
    count = len(chained(store))
    again = steps[1 if first == "the erasure" else 0]()
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["actions"] == once.json()["actions"] and len(chained(store)) == count
    queue = resolved(again.json())[0]
    assert queue == (
        ("assign_queue", "denied", "text_erased")
        if first == "the erasure"
        else ("assign_queue", "released", "confirmed")
    )


def test_an_action_asked_for_again_by_key_is_replayed_with_its_reason(
    client: tuple[TestClient, AuditStore],
) -> None:
    """A key's row holds a reason 0.6.0 knows, so that a retry there is answered too; here the
    retry gives the reason the first answer gave, for each of the two denials."""
    http, store = client
    path = f"/api/agents/{AGENT}/actions"
    for way, reason in (("erased", "text_erased"), ("unnamed", "not_named")):
        decided = decide(http, LETTER)
        (reply,) = (a for a in decided["actions"] if a["name"] == "send_reply")
        if way == "erased":
            erase(store, decided["id"], reply["id"])
        store.resolve_review(decided["id"], **CONFIRM)
        ask = {"decision_id": decided["id"], "name": "send_reply", "arguments": reply["arguments"]}
        headers = {"Idempotency-Key": f"a-synthetic-ask-{way}"}
        first, again = (http.post(path, json=ask, headers=headers) for _ in range(2))
        assert first.status_code == again.status_code == 200, again.text
        assert again.headers["Idempotent-Replayed"] == "true"
        for answer in (first.json(), again.json()):
            assert (answer["id"], answer["disposition"], answer["reason"]) == (
                reply["id"],
                "denied",
                reason,
            )
    with store._db.session(exclusive=False) as db:
        kinds = {str(row["result_kind"]) for row in db.all("SELECT * FROM idempotency_keys")}
    assert {kind for kind in kinds if kind.startswith("action/")} == {
        "action/1/denied/not_named/online"
    }


def test_the_fhir_export_says_why_beside_the_chained_reason(
    store: AuditStore, writer: Path
) -> None:
    result = held(store, writer)(message(LETTER))
    queue, _ = held_actions(store, result.id)
    erase(store, result.id, queue["id"])
    store.resolve_review(result.id, **CONFIRM)
    exported = audit_fhir.resources(audit_fhir.joined(shown(store, result.id)))
    said = [
        {d["type"]: d["valueString"] for d in r["entity"][0]["detail"]}
        for r in exported
        if r["resourceType"] == "AuditEvent" and r["subtype"][0]["code"] == "action.resolved"
    ]
    assert [(d["reason"], d.get("text_erased")) for d in said] == [
        ("not_named", "true"),
        ("not_named", None),
    ]


def test_the_command_line_says_that_a_waiting_action_can_no_longer_be_released(
    tmp_path: Path,
    writer: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("MENDARI_PHI_MODE", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    db = tmp_path / "cli.db"
    with AuditStore(db) as store:
        result = held(store, writer)(message(LETTER))
    asked = ["--db", str(db), "--reason", "request", "--by", "dpo@example.org"]
    assert main(["phi", "erase", "--decision", result.id, *asked]) == 0
    assert "still waited for its review can no longer be released" in capsys.readouterr().out
    for command in ("phi", "notes"):
        with pytest.raises(SystemExit):
            main([command, "erase", "--help"])
        assert "can then never be released" in " ".join(capsys.readouterr().out.split())


def test_the_api_description_says_what_becomes_of_an_erased_action(
    client: tuple[TestClient, AuditStore],
) -> None:
    described = client[0].get("/openapi.json").json()
    field = described["components"]["schemas"]["ReviewRequest"]["properties"]["release_actions"]
    assert "text_erased" in field["description"]
    assert "text_erased" in described["paths"]["/api/review/{decision_id}"]["post"]["description"]
    assert "arguments_status" in described["paths"]["/api/review"]["get"]["description"]
    erasing = described["paths"]["/api/audit/{decision_id}/erase"]["post"]["description"]
    assert "can then never be released" in erasing and "text_erased" in erasing


def test_the_decision_s_own_agent_is_asked_again_as_a_new_decision(
    store: AuditStore, writer: Path
) -> None:
    """What the refusal says to do: a new decision proposes the action again, with its text."""
    decision: Decision = held(store, writer)
    first = decision(message(LETTER))
    erase(store, first.id, "", "with its input")
    store.resolve_review(first.id, **CONFIRM)
    second = decision(message(LETTER))
    _, reply = held_actions(store, second.id)
    answer = store.resolve_review(second.id, **CONFIRM, release_actions=[reply["id"]])
    assert {outcome for _, outcome, _ in resolved(answer)} == {"released"}


def test_the_spec_and_the_guide_say_how_the_chain_holds_the_denial() -> None:
    """Where each describes the events, not only where it describes the review."""
    docs = Path(__file__).parents[1] / "docs"
    for page, start, end in (
        ("spec/agent-manifest.md", "### 13.9 ", "### 13.10 "),
        ("guides/governing-actions.md", "## 7. ", "## 8. "),
    ):
        text = (docs / page).read_text(encoding="utf-8")
        section = text[text.index(f"\n{start}") :]
        section = section[: section.index(f"\n{end}")] if f"\n{end}" in section else section
        assert "`text_erased" in section and "`not_named`" in section, page


def test_the_guide_says_what_naming_an_erased_action_does() -> None:
    """Naming it refuses the whole review; it does not deny the action."""
    guide = Path(__file__).parents[1] / "docs" / "guides" / "governing-actions.md"
    said = " ".join(guide.read_text(encoding="utf-8").split())
    assert "denied whatever you send" not in said
    assert "or the whole review is refused (`409`) and the decision still waits" in said
