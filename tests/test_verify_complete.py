# SPDX-License-Identifier: Apache-2.0
"""`verify` complete and total (survey wave W3, invariants AC-09, AC-10, AC-11 and AC-22): every
column a reader takes from a decision row is checked against the chain, whatever the database
holds `verify` answers rather than raises, a genuine record always verifies, and a note's
commitment binds where its salt ends."""

from __future__ import annotations

import base64
import json
import math
import shutil
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mendari import Agent, AuditStore, Decision, DecisionResult
from mendari.core.audit import _canonical, _chain_hash, _sha
from mendari.core.audit._schema import GENESIS
from mendari.core.audit._verify import _same_number, _same_rounded
from tests.conftest import message

Decide = Callable[[dict[str, Any]], DecisionResult]

SCREENED = {"screen": "agent"}  # the triage fixture's canned screen, without which nothing is AUTO
ROUTINE = "Can you send a refill for metformin to my pharmacy on Main Street?"  # AUTO -> front_desk
EMERGENCY = "Crushing chest pain and my left arm is numb"  # HUMAN_REVIEW -> nurse
REVIEW = "hello?"  # ABSTAIN: no recommendation
REFUSED = {"message": {"body": "refill", "extra": True}}  # the schema refuses it: BLOCK
SALT = base64.b64encode(bytes(32)).decode()  # a grade's salt, as long as one is


def tamper(store: AuditStore, sql: str, params: tuple[Any, ...] = ()) -> None:
    """Edit the database behind the store's back, as someone with the database could."""
    with store._db.session(exclusive=True) as db:
        db.all(sql, params)


def rows(store: AuditStore, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with store._db.session(exclusive=False) as db:
        return db.all(sql, params)


def seq_of(store: AuditStore, decision_id: str, event: str) -> int:
    (row,) = rows(
        store,
        "SELECT seq FROM audit_events WHERE decision_id = ? AND event = ?",
        (decision_id, event),
    )
    return int(row["seq"])


def rehash(store: AuditStore, seq: int, payload: str) -> None:
    """Replace one event's payload and recompute every hash from the start: a chain rewritten
    whole, so only what `verify` reads of the payload can tell."""
    events = rows(store, "SELECT * FROM audit_events ORDER BY seq")
    tamper(store, "DROP INDEX audit_events_prev_hash")
    prev = GENESIS
    for event in events:
        body = payload if event["seq"] == seq else event["payload"]
        digest = _chain_hash(prev, event["decision_id"], event["event"], body, event["created_at"])
        tamper(
            store,
            "UPDATE audit_events SET payload = ?, prev_hash = ?, hash = ? WHERE seq = ?",
            (body, prev, digest, event["seq"]),
        )
        prev = digest


@pytest.fixture
def decide(triage_agent: Agent, store: AuditStore) -> Decide:
    return Decision(triage_agent, providers=SCREENED, store=store)


# -- a reviewer's columns against the review that chained them (survey §4, Medium) -------------


@pytest.mark.parametrize(
    ("column", "value"),
    [("final_label", "billing"), ("human_override", 1), ("reviewer", "someone-else")],
)
def test_a_reviewed_rows_label_override_or_reviewer_rewritten_breaks_verification(
    store: AuditStore, decide: Decide, column: str, value: Any
) -> None:
    """Statistics and training labels read the row's review, never its event: a label,
    override or reviewer rewritten past the store breaks `verify` at the `review.resolved`."""
    reviewed = decide(message(EMERGENCY))
    assert store.record_checkpoint()["recorded"] is not None  # the decision, before its review
    store.resolve_review(reviewed.id, final_label="nurse", reviewer="rn-1")
    assert store.verify()["ok"] is True
    tamper(store, f"UPDATE decisions SET {column} = ? WHERE id = ?", (value, reviewed.id))
    at = seq_of(store, reviewed.id, "review.resolved")
    broken = {"ok": False, "events": 2, "broken_at": at, "reason": "decision"}
    assert store.verify() == broken
    # From the checkpoint: the review's event is read, and its row with it.
    assert store.verify(since_checkpoint=True) == {**broken, "events": 1}


def test_a_review_put_back_on_the_queue_breaks_verification(
    store: AuditStore, decide: Decide
) -> None:
    """A resolved decision made pending again could be reviewed a second time."""
    reviewed = decide(message(EMERGENCY))
    store.resolve_review(reviewed.id, final_label="nurse", reviewer="rn-1")
    tamper(store, "UPDATE decisions SET review_status = 'pending' WHERE id = ?", (reviewed.id,))
    assert store.verify()["reason"] == "decision"


def test_an_automated_decision_put_on_the_queue_or_labelled_breaks_verification(
    store: AuditStore, decide: Decide
) -> None:
    automated = decide(message(ROUTINE))
    for change in (
        "review_status = 'pending'",
        "final_label = 'nurse'",
        "reviewer = 'rn-1'",
        "human_override = 0",
        "resolved_at = created_at",
        "observed_label = 'nurse'",
    ):
        with keeping(store):
            tamper(store, f"UPDATE decisions SET {change} WHERE id = ?", (automated.id,))
            assert store.verify() == {
                "ok": False,
                "events": 1,
                "broken_at": 1,
                "reason": "decision",
            }, change


def test_an_outcome_label_rewritten_breaks_verification(store: AuditStore, decide: Decide) -> None:
    automated = decide(message(ROUTINE))
    store.record_outcome(automated.id, final_label="nurse", source="ehr", recorded_by="rn-1")
    store.record_outcome(automated.id, final_label="billing", source="ehr", recorded_by="rn-1")
    assert store.verify()["ok"] is True  # the latest outcome is the row's
    tamper(store, "UPDATE decisions SET observed_label = 'nurse' WHERE id = ?", (automated.id,))
    assert store.verify()["reason"] == "decision"


@contextmanager
def keeping(store: AuditStore) -> Iterator[None]:
    """Put every decision row back as it was afterwards."""
    before = rows(store, "SELECT * FROM decisions")
    yield
    tamper(store, "DELETE FROM decisions")
    for row in before:
        marks = ", ".join("?" for _ in row)
        tamper(
            store, f"INSERT INTO decisions ({', '.join(row)}) VALUES ({marks})", tuple(row.values())
        )
    assert store.verify()["ok"] is True


# -- the measures against the record (survey §4, Low) -----------------------------------------


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("confidence", 0.01),
        ("latency_ms", 99999.0),
        ("cost_usd", 1000.0),
        ("provider_errors", 5),
        ("refused", 1),
    ],
)
def test_each_measure_is_checked_against_the_record(
    store: AuditStore, decide: Decide, column: str, value: Any
) -> None:
    """The monitor and statistics read these columns: each is the chained record's."""
    automated = decide(message(ROUTINE))
    decide(message(EMERGENCY))
    tamper(store, f"UPDATE decisions SET {column} = ? WHERE id = ?", (value, automated.id))
    assert store.verify() == {"ok": False, "events": 2, "broken_at": 1, "reason": "decision"}
    assert store.verify(since_checkpoint=True)["reason"] == "decision"


def test_a_refused_decision_verifies_and_its_refusal_is_checked(
    store: AuditStore, decide: Decide
) -> None:
    refused = decide(REFUSED)
    assert refused.rejected and refused.confidence is None
    assert store.verify()["ok"] is True
    tamper(store, "UPDATE decisions SET refused = 0 WHERE id = ?", (refused.id,))
    assert store.verify()["reason"] == "decision"


def test_a_measure_is_compared_as_the_record_rounds_it(store: AuditStore, decide: Decide) -> None:
    """The record keeps the confidence to 6 places and the latency to 3, the row whole: a row
    within the record's rounding is the record's, one past it is not."""
    automated = decide(message(ROUTINE))
    (row,) = rows(store, "SELECT confidence, latency_ms FROM decisions")
    record = json.loads(rows(store, "SELECT record FROM decisions")[0]["record"])
    assert round(row["confidence"], 6) == record["confidence"]
    for column, places in (("confidence", 6), ("latency_ms", 3)):
        within = record[column] + 0.4 * 10**-places
        tamper(store, f"UPDATE decisions SET {column} = ? WHERE id = ?", (within, automated.id))
        assert store.verify()["ok"] is True, column
        past = record[column] + 0.6 * 10**-places
        tamper(store, f"UPDATE decisions SET {column} = ? WHERE id = ?", (past, automated.id))
        assert store.verify()["reason"] == "decision", column
        tamper(
            store, f"UPDATE decisions SET {column} = ? WHERE id = ?", (row[column], automated.id)
        )


# -- AC-09: a genuine record always verifies --------------------------------------------------


def test_canonical_json_is_what_reads_back() -> None:
    """Keys are sorted as the strings JSON writes: `{10, 9}` sorted as numbers was hashed, and
    read back as `{"10", "9"}`, whose hash differs."""
    for value in (
        {10: "a", 9: "b"},
        {"x": [{2: 1, 10: 2}], 1.5: None, True: 0, None: 1},
        {1: "int", "a": "text"},  # mixed: sorting them as they are raises
        ({"b": (1, {3: 4})},),
    ):
        written = _canonical(value)
        assert _canonical(json.loads(written)) == written, value
    assert _canonical({10: "a", 9: "b"}) == '{"10":"a","9":"b"}'
    plain = {"b": [1, {"d": 2, "c": 3}], "a": None}
    assert _canonical(plain) == json.dumps(plain, sort_keys=True, separators=(",", ":"))
    with pytest.raises(ValueError, match="same JSON key"):
        _canonical({1: "a", "1": "b"})  # JSON keeps one: what is hashed would not be kept


def test_an_input_with_keys_that_are_not_strings_verifies(
    store: AuditStore, triage_agent: Agent
) -> None:
    """A Python caller's input with integer keys: its record is kept, hashed and verified as
    the JSON it reads back as (the survey's AC-09 counterexample)."""
    inputs = message(ROUTINE, extra={10: "a", 9: "b"})
    result = Decision(triage_agent)(message(ROUTINE))
    store.record(result, inputs)
    assert store.verify()["ok"] is True
    (row,) = rows(store, "SELECT record FROM decisions")
    payload = json.loads(rows(store, "SELECT payload FROM audit_events")[0]["payload"])
    assert payload["record_sha256"] == _sha(json.loads(row["record"]))


def test_a_record_rewritten_as_equal_json_in_other_text_breaks_verification(
    store: AuditStore, decide: Decide
) -> None:
    """The chained digest is of the text kept, as the store wrote it (canonical JSON): the same
    record in other text (spaces, keys in another order) is not what was chained, and breaks
    `verify` at its `decision.created`."""
    automated = decide(message(ROUTINE))
    seq = seq_of(store, automated.id, "decision.created")
    (row,) = rows(store, "SELECT record FROM decisions WHERE id = ?", (automated.id,))
    record = json.loads(row["record"])
    assert _canonical(record) == row["record"]
    for other in (json.dumps(record), json.dumps(dict(reversed(record.items())))):
        assert other != row["record"] and json.loads(other) == record
        tamper(store, "UPDATE decisions SET record = ? WHERE id = ?", (other, automated.id))
        broken = {"ok": False, "events": 1, "broken_at": seq, "reason": "decision"}
        assert store.verify() == broken
    tamper(store, "UPDATE decisions SET record = ? WHERE id = ?", (row["record"], automated.id))
    assert store.verify()["ok"] is True


@pytest.mark.parametrize("digest", ["of the record", "of the text"])
def test_a_record_in_other_text_with_its_chain_rehashed_is_judged_by_the_text_chained(
    store: AuditStore, decide: Decide, digest: str
) -> None:
    """The same record kept in other text (keys in another order) and the chain rewritten whole,
    and `verify` raises nothing. Chaining the record's digest (of its canonical JSON), which is
    not the text kept, fails at its `decision.created`. Chaining the digest of the new text
    passes: the chain holds that text, and the record in it is the one decided, as the row's
    columns say. A chain rewritten whole could as well hold a canonical text of another record,
    which no check of the row alone tells either (a checkpoint does)."""
    import hashlib

    automated = decide(message(ROUTINE))
    (row,) = rows(store, "SELECT record FROM decisions WHERE id = ?", (automated.id,))
    record = json.loads(row["record"])
    other = json.dumps(dict(reversed(record.items())))
    assert other != row["record"] and json.loads(other) == record
    tamper(store, "UPDATE decisions SET record = ? WHERE id = ?", (other, automated.id))
    seq = seq_of(store, automated.id, "decision.created")
    (event,) = rows(store, "SELECT payload FROM audit_events WHERE seq = ?", (seq,))
    of_text = hashlib.sha256(other.encode()).hexdigest()
    chained = _sha(record) if digest == "of the record" else of_text
    rehash(store, seq, json.dumps({**json.loads(event["payload"]), "record_sha256": chained}))
    found = store.verify()
    assert found == store.verify(since_checkpoint=True)
    if digest == "of the record":
        assert found == {"ok": False, "events": 1, "broken_at": seq, "reason": "decision"}
    else:
        assert found["ok"] is True


def test_verification_hashes_a_records_text_and_never_writes_it_again(
    store: AuditStore, decide: Decide, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record's digest is taken of its kept text: no record is written out again as
    canonical JSON to be hashed (its key walk, `_odd_keys`, never meets one)."""
    from mendari.core import canonical

    for body in (ROUTINE, EMERGENCY, REVIEW):
        decide(message(body))
    records = [json.loads(row["record"]) for row in rows(store, "SELECT record FROM decisions")]
    met: list[bool] = []  # whether each value walked was a record, when it was walked
    real = canonical._odd_keys

    def spy(value: Any) -> bool:
        met.append(any(value == record for record in records))
        return real(value)

    monkeypatch.setattr(canonical, "_odd_keys", spy)
    assert store.verify()["ok"] is True
    assert not any(met)


# -- AC-10: a note's salt is 32 bytes ---------------------------------------------------------


def test_moving_the_boundary_between_a_notes_salt_and_text_breaks_verification(
    store: AuditStore, decide: Decide
) -> None:
    """The commitment hashes salt and text joined: moving the note's first words into its salt
    keeps the commitment and would change the note shown. Only a 32-byte salt is a note's, so
    the forgery is shown to nobody and the check reports it."""
    reviewed = decide(message(EMERGENCY))
    note = "Do not escalate further; patient seen."
    store.resolve_review(reviewed.id, final_label="nurse", reviewer="rn-1", note=note)
    assert store.verify(notes=True)["ok"] is True
    (kept,) = rows(store, "SELECT id, sealed FROM notes")
    body = json.loads(kept["sealed"])
    moved = "Do not "
    salt = base64.b64decode(body["salt"]) + moved.encode()
    forged = {"salt": base64.b64encode(salt).decode(), "text": body["text"][len(moved) :]}
    tamper(store, "UPDATE notes SET sealed = ? WHERE id = ?", (_canonical(forged), kept["id"]))
    item = store.get(reviewed.id)
    assert item is not None
    shown = [(e["note_status"], e["note"]) for e in item["events"] if "note_status" in e]
    assert shown == [("unreadable", None)]
    at = seq_of(store, reviewed.id, "review.resolved")
    assert store.verify(notes=True) == {
        "ok": False,
        "events": 2,
        "broken_at": at,
        "notes": {"checked": 0, "erased": 0, "unchecked": 0},
    }


@pytest.mark.parametrize(
    "sealed",
    [
        "{not json",
        "[1]",
        '{"salt": 5, "text": "x"}',
        '{"salt": "", "text": "x"}',
        '{"salt": "!!", "text": "x"}',
        "plain",
        b"{}",
        json.dumps({"salt": SALT, "text": "\ud800"}),  # a lone surrogate: text with no UTF-8
    ],
)
def test_a_note_row_no_check_can_read_breaks_verification(
    store: AuditStore, decide: Decide, sealed: str | bytes
) -> None:
    if isinstance(sealed, bytes) and store.backend != "sqlite":
        pytest.skip("only SQLite keeps bytes in a text column")
    reviewed = decide(message(EMERGENCY))
    store.resolve_review(reviewed.id, final_label="nurse", reviewer="rn-1", note="seen")
    tamper(store, "UPDATE notes SET sealed = ?", (sealed,))
    found = store.verify(notes=True)
    assert found["ok"] is False and found["broken_at"] == seq_of(
        store, reviewed.id, "review.resolved"
    )


# -- AC-11: verify never raises --------------------------------------------------------------


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (lambda p: json.dumps({"org": p["org"]}), "payload"),  # no record_sha256: a KeyError
        (lambda p: "[]", "payload"),
        (lambda p: '"x"', "payload"),
        (lambda p: "{", "payload"),
        (lambda p: "[" * 100_000 + "]" * 100_000, "payload"),  # deeper than the parser reads
        (lambda p: json.dumps({**p, "record_sha256": 5}), "payload"),
        # Read, and not the record's hash: the row is not the record the event chained.
        (lambda p: json.dumps({**p, "record_sha256": "0" * 64}), "decision"),
    ],
)
def test_a_decision_created_payload_verify_cannot_read_fails_it(
    store: AuditStore, decide: Decide, make: Callable[[dict[str, Any]], str], reason: str
) -> None:
    """A chain rewritten whole around a payload no `decision.created` holds (the survey's
    AC-11 counterexample: a KeyError, the route's 500, and no alert)."""
    decide(message(ROUTINE))
    decide(message(ROUTINE))
    (first,) = rows(store, "SELECT seq, payload FROM audit_events ORDER BY seq LIMIT 1")
    rehash(store, first["seq"], make(json.loads(first["payload"])))
    expected = {"ok": False, "events": 2, "broken_at": first["seq"]}
    assert store.verify() == {**expected, "reason": reason}


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("review.resolved", '{"org":"default","final_label":5,"reviewer":"rn-1"}'),
        (
            "review.resolved",
            '{"org":"default","final_label":"nurse","human_override":"no","reviewer":"rn-1"}',
        ),
        ("review.resolved", '{"org":"default","final_label":"nurse",'),  # not JSON
        ("outcome.recorded", '{"org":"default","source":"ehr"}'),  # no label
        ("input.read", '[{"org":"default"}]'),  # it names an organization, in no object
    ],
)
def test_any_payload_shape_verify_reads_fails_it_with_a_reason(
    store: AuditStore, decide: Decide, event: str, payload: str
) -> None:
    held = decide(message(EMERGENCY))
    store.resolve_review(held.id, final_label="nurse", reviewer="rn-1")
    automated = decide(message(ROUTINE))
    store.record_outcome(automated.id, final_label="nurse", source="ehr", recorded_by="rn-1")
    assert store.verify()["ok"] is True
    if event == "review.resolved":
        target = seq_of(store, held.id, event)
    else:  # the outcome's event, as itself or as another kind that names an organization
        target = seq_of(store, automated.id, "outcome.recorded")
        tamper(store, "UPDATE audit_events SET event = ? WHERE seq = ?", (event, target))
    rehash(store, target, payload)
    assert store.verify() == {"ok": False, "events": 4, "broken_at": target, "reason": "payload"}


def test_a_row_verify_cannot_read_fails_it(store: AuditStore, decide: Decide) -> None:
    automated = decide(message(ROUTINE))
    unreadable: list[str | bytes] = ["{", "[" * 100_000 + "]" * 100_000, "[]"]
    if store.backend == "sqlite":  # which keeps bytes in a text column
        unreadable.append(b"{}")
    for record in unreadable:
        tamper(store, "UPDATE decisions SET record = ? WHERE id = ?", (record, automated.id))
        assert store.verify() == {
            "ok": False,
            "events": 1,
            "broken_at": 1,
            "reason": "decision",
        }, record[:5]


def test_an_event_column_that_is_not_text_fails_it_with_a_reason(
    store: AuditStore, decide: Decide
) -> None:
    """An event whose columns are not text has no hash to recompute: it fails as an event
    `verify` cannot read, with a reason, rather than as no reason at all."""
    if store.backend != "sqlite":
        pytest.skip("only SQLite keeps bytes in a text column")
    decide(message(ROUTINE))
    for column, value in (("payload", b"{}"), ("decision_id", b"d")):
        with keeping_events(store):
            tamper(store, f"UPDATE audit_events SET {column} = ?", (value,))
            assert store.verify() == {
                "ok": False,
                "events": 1,
                "broken_at": 1,
                "reason": "payload",
            }, column


@contextmanager
def keeping_events(store: AuditStore) -> Iterator[None]:
    """Put every event back as it was afterwards."""
    before = rows(store, "SELECT * FROM audit_events")
    yield
    for row in before:
        tamper(
            store,
            "UPDATE audit_events SET decision_id = ?, payload = ? WHERE seq = ?",
            (row["decision_id"], row["payload"], row["seq"]),
        )
    assert store.verify()["ok"] is True


def test_a_note_s_event_no_check_can_read_breaks_verification(store: AuditStore) -> None:
    """An event of a kind the chain's own check does not read (a deployment's, which names no
    organization), naming a note in no object: the notes' check reads it, and fails."""
    with store._db.session(exclusive=True) as db:
        store._append(db, "deployment:x", "deployment.recorded", [{"note_ref": {"id": "x"}}])
    assert store.verify()["ok"] is True
    assert store.verify(notes=True) == {
        "ok": False,
        "events": 1,
        "broken_at": 1,
        "notes": {"checked": 0, "erased": 0, "unchecked": 0},
    }


def test_a_measure_is_the_records_as_it_rounds_and_keeps_it() -> None:
    """A NaN, which SQLite keeps as NULL, is the record's NaN; nothing else is a number."""
    nan = float("nan")
    assert _same_number(None, nan) and _same_number(nan, nan) and not _same_number(0.5, nan)
    assert _same_number(None, None) and not _same_number(0, None) and not _same_number(None, 0)
    assert _same_number(1, 1.0) and not _same_number(True, 1) and not _same_number("1", 1)
    assert _same_rounded(0.12345649, 0.123456, 6) and not _same_rounded(0.1234566, 0.123456, 6)
    assert _same_rounded(float("inf"), float("inf"), 3) and not _same_rounded("x", 1.0, 3)
    # An integer no float holds is compared as it is, never converted (an `OverflowError`).
    huge = 10**400
    assert not _same_number(1.0, huge) and not _same_number(None, huge) and _same_number(huge, huge)
    assert not _same_rounded(0.5, huge, 6) and _same_rounded(huge, huge, 6)
    assert not _same_number(huge, nan) and not _same_rounded(huge, 0.5, 3)


@pytest.mark.parametrize("measure", ["confidence", "latency_ms", "cost_usd"])
def test_a_record_measure_no_float_holds_fails_verification(
    store: AuditStore, decide: Decide, measure: str
) -> None:
    """A record rewritten with a measure of `10**400`, its digest chained anew and the chain
    rehashed whole (the review's counterexample: an `OverflowError` out of `verify`, the route's
    500, no alert). The row's measure is not the record's: it fails, with its reason."""
    automated = decide(message(ROUTINE))
    at = rehash_record(store, automated.id, {measure: 10**400})
    broken = {"ok": False, "events": 1, "broken_at": at, "reason": "decision"}
    assert store.verify() == broken
    assert store.verify(since_checkpoint=True) == broken


def rehash_record(store: AuditStore, decision_id: str, fields: dict[str, Any]) -> int:
    """Rewrite fields of a decision's record, chain its new digest in its `decision.created`
    and rehash the chain whole: only the row's own check can tell. That event's `seq`."""
    (row,) = rows(store, "SELECT record FROM decisions WHERE id = ?", (decision_id,))
    record = {**json.loads(row["record"]), **fields}
    kept = _canonical(record)  # as the store writes it: its digest is of this text
    tamper(store, "UPDATE decisions SET record = ? WHERE id = ?", (kept, decision_id))
    seq = seq_of(store, decision_id, "decision.created")
    (event,) = rows(store, "SELECT payload FROM audit_events WHERE seq = ?", (seq,))
    payload = {**json.loads(event["payload"]), "record_sha256": _sha(record)}
    rehash(store, seq, json.dumps(payload))
    return seq


# -- a checkpoint that names no place (review, AC-11) ------------------------------------------


@pytest.mark.parametrize(
    ("column", "value"),
    [("seq", "x"), ("seq", 2.5), ("seq", b"\x01"), ("hash", b"h")],
)
def test_a_checkpoint_that_names_no_place_fails_verification(
    store: AuditStore, decide: Decide, column: str, value: Any
) -> None:
    """A checkpoint's place that is no integer (beside one that is: sorting the two raised a
    `TypeError`; reading it from a checkpoint, a `ValueError`) or a hash that is no text: the
    checkpoint was altered, and every verification fails, with its reason, and records none."""
    if store.backend != "sqlite":
        pytest.skip("only SQLite keeps text or bytes in a BIGINT column")
    decide(message(ROUTINE))
    assert store.record_checkpoint()["recorded"] is not None
    decide(message(ROUTINE))
    assert store.record_checkpoint()["recorded"] is not None
    first, second = store.checkpoints()
    tamper(store, f"UPDATE audit_checkpoints SET {column} = ? WHERE seq = ?", (value, first["seq"]))
    tamper(store, "UPDATE audit_checkpoints SET seq = 999 WHERE seq = ?", (second["seq"],))
    broken = {"ok": False, "events": 0, "reason": "checkpoint"}
    assert store.verify() == broken
    assert store.verify(since_checkpoint=True) == broken
    decide(message(ROUTINE))
    assert store.record_checkpoint()["recorded"] is None


# -- text that is not UTF-8 (review, AC-11) ----------------------------------------------------


@pytest.mark.parametrize(
    ("table", "column", "reason"),
    [
        ("audit_events", "payload", "payload"),
        ("audit_events", "decision_id", "payload"),
        ("decisions", "record", "decision"),
        ("decisions", "reviewer", "decision"),
        ("notes", "sealed", None),
    ],
)
def test_text_that_is_not_utf8_fails_verification(
    store: AuditStore, decide: Decide, table: str, column: str, reason: str | None
) -> None:
    """SQLite keeps whatever bytes a text column is given, and its driver raised reading bytes
    that are not UTF-8 (`OperationalError`, the route's 500). `verify` reads them as the bytes
    they are, which match nothing, and fails there; every other read is as it was."""
    if store.backend != "sqlite":
        pytest.skip("Postgres keeps only UTF-8 text")
    reviewed = decide(message(EMERGENCY))
    store.resolve_review(reviewed.id, final_label="nurse", reviewer="rn-1", note="seen")
    first = f"(SELECT MIN(rowid) FROM {table})"
    tamper(
        store, f"UPDATE {table} SET {column} = CAST(? AS TEXT) WHERE rowid = {first}", (b"{\xff}",)
    )
    noted = store.verify(notes=True)
    assert noted["ok"] is False
    if reason is not None:
        at = seq_of(store, reviewed.id, "review.resolved") if column == "reviewer" else 1
        found = store.verify()
        assert (found["ok"], found["broken_at"], found["reason"]) == (False, at, reason)
        assert store.verify(since_checkpoint=True) == found
    else:  # a note is read by `--notes` only
        assert store.verify()["ok"] is True
        assert noted["broken_at"] == seq_of(store, reviewed.id, "review.resolved")
    with pytest.raises(sqlite3.OperationalError, match="UTF-8"):  # the reads outside, as before
        rows(store, f"SELECT {column} FROM {table}")


# -- AC-09 through a decision (review) ---------------------------------------------------------


def test_a_decision_on_an_input_whose_keys_are_not_strings_verifies(
    store: AuditStore, decide: Decide
) -> None:
    """Through `Decision`, not the store alone: its input hash sorted the keys as they are and
    raised a bare `TypeError` on `{1: ..., "b": ...}` before anything was recorded. Two keys
    that write alike are refused there, and nothing is recorded."""
    decide(message(ROUTINE, extra={1: "a", "b": 2}))
    assert store.verify()["ok"] is True
    with pytest.raises(ValueError, match="same JSON key"):
        decide(message(ROUTINE, extra={1: "a", "1": "b"}))
    assert store.verify() == {**store.verify(), "ok": True, "events": 1}


def test_an_input_hash_is_the_one_of_the_input_read_back(
    tmp_path: Path, triage_agent: Agent
) -> None:
    """Under `encrypt` with a hash key, `{10: ..., 9: ...}` was hashed over its keys sorted as
    numbers and reads back as `{"10", "9"}`: `phi_check` reported a genuine record's
    `input_hash`. It is taken over the text it reads back as."""
    from mendari.core.phi import PhiPolicy
    from tests.conftest import INPUT_HASH_KEY, PHI_KEY

    with AuditStore(
        str(tmp_path / "audit.db"),
        phi=PhiPolicy(mode="encrypt", key=PHI_KEY, hash_key=INPUT_HASH_KEY),
    ) as store:
        Decision(triage_agent, providers=SCREENED, store=store)(
            message(ROUTINE, extra={10: "a", 9: "b"})
        )
        checked = store.phi_check()
        assert checked["ready"] is True, checked
        assert store.verify()["ok"] is True


# -- a review's time (review) -----------------------------------------------------------------


def test_a_reviewed_rows_time_that_is_no_time_breaks_verification(
    store: AuditStore, decide: Decide
) -> None:
    reviewed = decide(message(EMERGENCY))
    store.resolve_review(reviewed.id, final_label="nurse", reviewer="rn-1")
    for forged in ("yesterday", "2020-01-01T00:00:00", 5):  # no time, no offset, a number
        with keeping(store):
            tamper(
                store, "UPDATE decisions SET resolved_at = ? WHERE id = ?", (forged, reviewed.id)
            )
            assert store.verify()["reason"] == "decision", forged


def test_a_review_time_is_the_engines_clock_which_no_bound_on_the_chains_holds(
    store: AuditStore, decide: Decide
) -> None:
    """Why `resolved_at` is held to being a time and no more: it is the engine's clock, the
    review's event the database's. A genuine review under an engine clock a day ahead of the
    database (a skewed host, a simulation) has a time after its event's, and before its
    decision's under one a day behind: a bound on either would fail a genuine record."""
    import time
    from datetime import UTC, datetime, timedelta

    from mendari.core import clock

    for shift in (timedelta(days=1), timedelta(days=-1)):
        reviewed = decide(message(EMERGENCY))

        def shifted(by: timedelta = shift) -> datetime:
            return datetime.now(UTC) + by

        with clock.override(utc=shifted, monotonic=time.monotonic):
            store.resolve_review(reviewed.id, final_label="nurse", reviewer="rn-1")
        (row,) = rows(
            store, "SELECT created_at, resolved_at FROM decisions WHERE id = ?", (reviewed.id,)
        )
        (event,) = rows(
            store,
            "SELECT created_at FROM audit_events WHERE decision_id = ? AND event = ?",
            (reviewed.id, "review.resolved"),
        )
        resolved = datetime.fromisoformat(row["resolved_at"])
        if shift > timedelta(0):
            assert resolved > datetime.fromisoformat(event["created_at"])
        else:
            assert resolved < datetime.fromisoformat(row["created_at"])
        assert store.verify()["ok"] is True


@pytest.mark.parametrize(
    ("payload", "grades"),
    [
        ("[", None),  # the event's payload is no JSON
        ('{"assignment":"a"}', None),  # no stored grades
        ('{"assignment":"a"}', "{"),  # grades that are no JSON
        ('{"assignment":"a","grade_ref":[1]}', '{"salt":"AA=="}'),  # a reference in no object
        ('{"assignment":"a","grade_ref":{}}', '{"salt":5}'),
        ('{"assignment":"a","grade_ref":{}}', '{"salt":"!!"}'),
        ('{"assignment":"a","grade_ref":{}}', '{"salt":"AA=="}'),  # 1 byte, not 32
        ('{"assignment":"a","grade_ref":{}}', json.dumps({"salt": SALT, "values": [1]})),
    ],
)
def test_a_stored_grade_no_check_can_read_fails_it(payload: str, grades: str | None) -> None:
    from mendari.core.written import check_stored

    event = {"seq": 7, "event": "written.graded", "payload": payload}
    row = {"round_id": "r", "item_id": "i", "user_id": "u", "grades": grades}
    assert check_stored([event], {}, {"a": row}, {"i": "item"}) == (7, {"rounds": 0, "grades": 0})


def test_a_closed_rounds_report_no_check_can_read_fails_it() -> None:
    from mendari.core.written import check_stored

    # A report no check reads, and an event that chains no hash of one: an unread report's hash
    # (None) never matches an event's missing one.
    for payload in ('{"round":"r","report_sha256":"' + "0" * 64 + '"}', '{"round":"r"}'):
        event = {"seq": 3, "event": "written.round_closed", "payload": payload}
        for report in ("{", b"{}", "[" * 100_000):
            row = {"state": "closed", "report": report}
            assert check_stored([event], {"r": row}, {}, {}) == (3, {"rounds": 0, "grades": 0})


# -- AC-22: one snapshot ----------------------------------------------------------------------


def test_the_notes_keys_are_read_in_the_verifications_snapshot(
    store: AuditStore, decide: Decide, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`verify --notes` read the keys this database's deployments held after its snapshot
    closed: a deployment opening between would change what the verification said of the
    notes it had read. Nothing is read after the snapshot."""
    reviewed = decide(message(EMERGENCY))
    store.resolve_review(reviewed.id, final_label="nurse", reviewer="rn-1", note="seen")
    opened = store._db.snapshot
    within = {"open": False}

    @contextmanager
    def snapshot(*, long: bool = False) -> Iterator[Any]:
        with opened(long=long) as db:
            within["open"] = True
            yield db
        within["open"] = False

    session = store._db.session

    @contextmanager
    def outside(*, exclusive: bool) -> Iterator[Any]:
        assert within["open"], "read outside the verification's snapshot"
        with session(exclusive=exclusive) as db:
            yield db

    monkeypatch.setattr(store._db, "snapshot", snapshot)
    monkeypatch.setattr(store._db, "session", outside)
    assert store.verify(notes=True)["ok"] is True


# -- family K: any single-field change to a chained column -----------------------------------

# Every column of the tables the chain accounts for, with what is not chained left out:
# `audit_events.seq` (its order is checked by the links, its number is no one's word) and
# `writer` (never hashed, ADR-0028); of a note, its id, decision, event and what it keeps; of a
# checkpoint, its place and hash. `decisions.resolved_at` is checked to be a time only (the
# engine's clock, which nothing chains: `_review_as_chained`), and an `agent_digest` set to NULL
# reads as a row made before 0.3.0 had the column (`_workflow_run_as_chained`): both are kept
# to that in `changed`.
EVENT_COLUMNS = ("decision_id", "event", "payload", "created_at", "prev_hash", "hash")
NOTE_COLUMNS = ("id", "decision_id", "event", "sealed")
CHECKPOINT_COLUMNS = ("seq", "hash")


def changed(column: str, before: Any, after: Any) -> bool:
    """Whether a column now reads as something else than it did, to what reads it."""
    if column in ("confidence", "latency_ms"):
        places = 6 if column == "confidence" else 3

        def shown(value: Any) -> Any:
            if isinstance(value, float) and math.isnan(value):
                return ("nan",)
            if type(value) in (int, float) and math.isfinite(value):
                return ("number", round(value, places))
            return (type(value).__name__, value)

        return shown(before) != shown(after)
    if column == "resolved_at":
        return (before is None) != (after is None) or (after is not None and not a_time(after))
    if column == "agent_digest" and after is None:
        return False
    if column in ("record", "sealed") and isinstance(before, str) and isinstance(after, str):
        try:
            return bool(json.loads(before) != json.loads(after))
        except ValueError:
            return True
    return type(before) is not type(after) or before != after


def a_time(value: Any) -> bool:
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except (TypeError, ValueError):
        return False


class NotUtf8(bytes):
    """Bytes written to a column as text (`CAST(? AS TEXT)`): what SQLite keeps, and its driver
    raised reading where they are not UTF-8."""


def as_found(raw: bytes) -> str | bytes:
    """A text value as `verify` reads it (`Session.text_as_found`)."""
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw


TEXT = st.text(st.characters(codec="utf-8"), max_size=24)
ANY_VALUE = st.one_of(
    st.none(),
    st.integers(min_value=-(2**63), max_value=2**63 - 1),
    st.floats(),
    TEXT,
    st.binary(max_size=16),
    st.binary(min_size=1, max_size=8).map(NotUtf8),
)


def near(value: Any) -> st.SearchStrategy[Any]:
    """Values a single edit away from `value`: what a forger who wants to go unnoticed writes."""
    if isinstance(value, str):
        return st.one_of(
            st.builds(lambda extra: value + extra, TEXT.filter(bool)),
            st.just(value[:-1]),
            st.just(value.upper()),
            st.just(value.replace('"', "'", 1)),
            st.just(value.replace(",", ", ", 1)),
            st.just(NotUtf8(value.encode() + b"\xff")),
        )
    if isinstance(value, bool | int):
        return st.sampled_from([value + 1, value - 1, -value, float(value)])
    if isinstance(value, float):
        return st.sampled_from([value * 1.01, value + 1e-3, value + 1e-6, -value, int(value)])
    return ANY_VALUE


@pytest.fixture(scope="module")
def chained_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A database holding each kind of decision row: automated with an outcome recorded,
    reviewed with an override and a note, waiting with no recommendation, refused; and two
    checkpoints, one in the chain's middle and one at its head."""
    from mendari import load_agent
    from tests.conftest import TRIAGE_DIR

    path = tmp_path_factory.mktemp("chained") / "audit.db"
    with AuditStore(str(path)) as store:
        decide = Decision(load_agent(TRIAGE_DIR), providers=SCREENED, store=store)
        automated = decide(message(ROUTINE))
        store.record_outcome(automated.id, final_label="nurse", source="ehr", recorded_by="rn-1")
        assert store.record_checkpoint()["recorded"] is not None
        overridden = decide(message(EMERGENCY))
        store.resolve_review(overridden.id, final_label="billing", reviewer="rn-1", note="seen")
        decide(message(REVIEW))
        decide(REFUSED)
        assert store.record_checkpoint()["recorded"] is not None
        assert store.verify(notes=True)["ok"] is True
    return path


def verified(store: AuditStore) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Every verification there is, of what the database holds now: none may raise."""
    return store.verify(), store.verify(notes=True), store.verify(since_checkpoint=True)


def test_any_single_field_change_to_a_chained_column_fails_verification(
    chained_database: Path, tmp_path: Path
) -> None:
    """Family K: change one field of one row of `decisions`, `audit_events`, `notes` or
    `audit_checkpoints`, to anything at all (text that is not UTF-8 included) or to something
    one edit away. A full `verify` is never ok, and no verification raises."""
    path = tmp_path / "audit.db"
    shutil.copy(chained_database, path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.text_factory = as_found
    decision_columns = [
        str(row[1]) for row in connection.execute("PRAGMA table_info(decisions)").fetchall()
    ]

    def of(table: str, columns: Sequence[str]) -> list[tuple[str, int, str]]:
        found = connection.execute(f"SELECT rowid FROM {table}").fetchall()
        assert found, table
        return [(table, rowid, column) for (rowid,) in found for column in columns]

    targets = [
        *of("decisions", decision_columns),
        *of("audit_events", EVENT_COLUMNS),
        *of("notes", NOTE_COLUMNS),
        *of("audit_checkpoints", CHECKPOINT_COLUMNS),
    ]
    store = AuditStore(str(path))

    def attempt(table: str, rowid: int, column: str, value: Any) -> None:
        where = f"FROM {table} WHERE rowid = ?"
        (before,) = connection.execute(f"SELECT {column} {where}", (rowid,)).fetchone()
        written = "CAST(? AS TEXT)" if isinstance(value, NotUtf8) else "?"
        if isinstance(value, NotUtf8):
            value = bytes(value)
        try:
            connection.execute(
                f"UPDATE {table} SET {column} = {written} WHERE rowid = ?", (value, rowid)
            )
        except (sqlite3.IntegrityError, OverflowError):  # NOT NULL, a unique link, too large
            return
        try:
            (after,) = connection.execute(f"SELECT {column} {where}", (rowid,)).fetchone()
            full, noted, _ = verified(store)
            if changed(column, before, after):
                assert noted["ok"] is False, (table, column, before, after)
                if table != "notes":  # read by `--notes` only
                    assert full["ok"] is False, (table, column, before, after)
        finally:
            connection.execute(f"UPDATE {table} SET {column} = ? WHERE rowid = ?", (before, rowid))

    @settings(
        max_examples=200,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(data=st.data())
    def check(data: st.DataObject) -> None:
        table, rowid, column = data.draw(st.sampled_from(targets), label="field")
        (before,) = connection.execute(
            f"SELECT {column} FROM {table} WHERE rowid = ?", (rowid,)
        ).fetchone()
        attempt(table, rowid, column, data.draw(st.one_of(ANY_VALUE, near(before)), label="value"))

    try:
        # The review's counterexamples first, each of which raised: the newest checkpoint's
        # place as text (`int()` of it, from a checkpoint), and text that is not UTF-8.
        (last,) = connection.execute("SELECT MAX(rowid) FROM audit_checkpoints").fetchone()
        attempt("audit_checkpoints", last, "seq", "x")
        for table, column in (("audit_events", "payload"), ("notes", "sealed")):
            (first,) = connection.execute(f"SELECT MIN(rowid) FROM {table}").fetchone()
            attempt(table, first, column, NotUtf8(b"{\xff}"))
        check()
        assert store.verify(notes=True)["ok"] is True  # each change was undone
    finally:
        store.close()
        connection.close()


# JSON a forger could chain: any number (one no float holds), any text (a lone surrogate, which
# has no UTF-8, included), nested.
JSON_TEXT = st.text(
    st.one_of(st.characters(codec="utf-8"), st.sampled_from(["\ud800", "\udfff"])), max_size=12
)
JSON_VALUE = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(),
        st.sampled_from([10**400, -(10**400)]),
        st.floats(),
        JSON_TEXT,
    ),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3), st.dictionaries(JSON_TEXT, inner, max_size=3)
    ),
    max_leaves=6,
)
DELETED = object()  # a key taken out


def test_any_change_rehashed_into_the_chain_never_makes_verify_raise(
    chained_database: Path, tmp_path: Path
) -> None:
    """Family K, past the hashes: change one field of a decision's record (and chain its new
    digest), of an event's payload, or of a note, to any JSON at all, and rehash the chain whole,
    so every reader behind the hash check runs on it. No verification raises."""
    with AuditStore(str(chained_database)) as store:
        events = rows(store, "SELECT seq, event, decision_id, payload FROM audit_events")
        records = rows(store, "SELECT id, record FROM decisions")
        notes = rows(store, "SELECT id, sealed FROM notes")
    created = {
        event["decision_id"]: event["seq"]
        for event in events
        if event["event"] == "decision.created"
    }
    targets = [
        *(("record", row["id"], key) for row in records for key in json.loads(row["record"])),
        *(
            ("payload", event["seq"], key)
            for event in events
            for key in json.loads(event["payload"])
        ),
        *(("note", row["id"], key) for row in notes for key in ("salt", "text")),
    ]

    def rewrite(kind: str, where: Any, key: str, value: Any) -> None:
        path = tmp_path / "audit.db"
        shutil.copy(chained_database, path)
        with AuditStore(str(path)) as store:
            if kind == "note":
                (row,) = rows(store, "SELECT sealed FROM notes WHERE id = ?", (where,))
                body = edited(json.loads(row["sealed"]), key, value)
                tamper(store, "UPDATE notes SET sealed = ? WHERE id = ?", (json.dumps(body), where))
            elif kind == "record":
                (row,) = rows(store, "SELECT record FROM decisions WHERE id = ?", (where,))
                record = edited(json.loads(row["record"]), key, value)
                tamper(
                    store,
                    "UPDATE decisions SET record = ? WHERE id = ?",
                    (_canonical(record), where),
                )
                seq = created[where]
                (event,) = rows(store, "SELECT payload FROM audit_events WHERE seq = ?", (seq,))
                payload = {**json.loads(event["payload"]), "record_sha256": _sha(record)}
                rehash(store, seq, json.dumps(payload))
            else:
                (event,) = rows(store, "SELECT payload FROM audit_events WHERE seq = ?", (where,))
                rehash(store, where, json.dumps(edited(json.loads(event["payload"]), key, value)))
            verified(store)

    @settings(
        max_examples=60,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(data=st.data())
    def check(data: st.DataObject) -> None:
        kind, where, key = data.draw(st.sampled_from(targets), label="field")
        rewrite(kind, where, key, data.draw(st.one_of(st.just(DELETED), JSON_VALUE), label="value"))

    # The review's counterexamples first, each of which raised: a measure no float holds, and a
    # note whose text has no UTF-8.
    for measure in ("confidence", "latency_ms", "cost_usd"):
        rewrite("record", records[0]["id"], measure, 10**400)
    rewrite("note", notes[0]["id"], "text", "\ud800")
    check()


def edited(found: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    if value is DELETED:
        return {name: kept for name, kept in found.items() if name != key}
    return {**found, key: value}
