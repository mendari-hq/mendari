# SPDX-License-Identifier: Apache-2.0
"""What stays provable after an erasure, a purge or a key made unreadable (ADR-0039, point 7).

The claims: (C1) an event's leaf is in a head; (C2) heads are consistent; (C3) an event's payload is
what was chained; (C4) a caller's answer is what was committed; (C5) a record is what its digest
says; (C6) an organization's stream is complete; (C7) the order of events. Each of the five cases
of the record's table is made after a head, then the log integrated again, and every claim checked
after it, with what a caller and an organization hold: no claim needs what went.

PHI mode `encrypt` (the inputs and the notes sealed apart from the chain), open mode. Every agent,
message and key here is synthetic."""

from __future__ import annotations

import base64
import json
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import log_format
from mendari.core.audit import AuditStore
from mendari.server.app import create_app
from tests.conftest import encrypt_mode, encrypted_store, message
from tests.support.log_http import (
    ACTIONS,
    DECIDE,
    KEY,
    REFILL,
    VISIT,
    WRITTEN,
    integrated,
    minis,
    receipt_bytes,
    salt_text,
)
from tests.support.log_tables import direct, heads, trusted, verified


class Held:
    """What the caller and the organization hold before the case: two decisions' answers, their
    salts and pending receipts, and the head they saw."""

    def __init__(self) -> None:
        self.answers: list[tuple[str, bytes, bytes, dict[str, Any]]] = []
        self.head: log_format.Head | None = None


def erase_input(target: str, held: Held) -> None:
    with encrypted_store(target) as store:
        for decision_id, *_ in held.answers:
            store.erase_input(decision_id, erased_by="t", reason="request")


def purge(target: str, held: Held) -> None:
    with encrypted_store(target) as store:
        summary = store.purge(0, source="command")
    assert summary["inputs"] >= 1 and summary["notes"] >= 1


def key_unreadable(target: str, held: Held) -> None:
    """What a destroyed key leaves: every sealed value is there, and opens to nothing."""
    with direct(target) as db:
        db.all("UPDATE decision_inputs SET ciphertext = 'v1:gone', details = NULL")
        db.all("UPDATE notes SET sealed = 'v1:gone' WHERE sealed IS NOT NULL")


def erase_note(target: str, held: Held) -> None:
    with encrypted_store(target) as store:
        for decision_id, *_ in held.answers:
            for note in notes_of(store, decision_id):
                store.erase_note(note, erased_by="t", reason="request")


def hold_reason(target: str, held: Held) -> None:
    """A hold's reason, which names a person: in the chained payload, where nothing can go."""


CASES: dict[str, Callable[[str, Held], None]] = {
    "an input erased": erase_input,
    "a retention purge": purge,
    "a key made unreadable": key_unreadable,
    "a note erased": erase_note,
    "a hold's reason": hold_reason,
}


def notes_of(store: AuditStore, decision_id: str) -> list[str]:
    with store._db.session(exclusive=False) as db:
        rows = db.all("SELECT id FROM notes WHERE decision_id = ? ORDER BY id", (decision_id,))
    return [str(row["id"]) for row in rows]


@pytest.fixture
def client(tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    encrypt_mode(monkeypatch)
    with TestClient(create_app(db_path=db_target, agents_paths=minis(tmp_path))) as opened:
        yield opened


@pytest.mark.parametrize("case", list(CASES))
def test_every_claim_holds_after_each_case(client: TestClient, db_target: str, case: str) -> None:
    held = Held()
    hold = client.post("/api/holds", json={"agent_id": WRITTEN, "reason": "Dr. Synthetic asked"})
    assert hold.status_code == 201, hold.text
    for agent, body in ((WRITTEN, message(VISIT)), (ACTIONS, message(REFILL))):
        salt = secrets.token_bytes(32)
        answered = client.post(
            f"/api/agents/{agent}/decide",
            json=body,
            headers={"Mendari-Answer-Salt": salt_text(salt)},
        )
        assert answered.status_code == 200, answered.text
        held.answers.append((answered.json()["id"], answered.content, salt, answered.json()))
    with encrypted_store(db_target) as store:
        assert all(notes_of(store, decision_id) for decision_id, *_ in held.answers)
    integrated(db_target)
    held.head = heads(db_target)[-1]
    CASES[case](db_target, held)
    integrated(db_target)
    entry = trusted(db_target, KEY)
    newest = heads(db_target)[-1]
    # C1, C3, C4: each decision's leaf is in the newest head, its payload is the one chained, and
    # the caller's answer, with its salt, the one committed to.
    for decision_id, served, salt, document in held.answers:
        full = client.get(f"/api/log/receipts/{decision_id}")
        assert full.status_code == 200, full.text
        proved = log_format.verify_receipt(
            full.content,
            entry,
            pending=receipt_bytes(document["receipt"]),
            answer=log_format.Answer(DECIDE, served, salt),
        )
        assert proved.head.size == newest.size and proved.payload is not None
    # C2: the head the organization saw before the case and the newest are one history.
    assert held.head is not None
    asked = {"from": held.head.size, "to": newest.size}
    proof = client.get("/api/log/proof/consistency", params=asked)
    assert proof.status_code == 200, proof.text
    hashes = [base64.b64decode(item) for item in proof.json()["proof"]]
    log_format.verify_consistency(held.head.size, newest.size, hashes, held.head.root, newest.root)
    # C5: every record is what its digest says, and the chain holds.
    with AuditStore(db_target) as store:
        assert store.verify()["ok"] is True
    # C6: the organization's stream, every event of it with its payload, complete.
    stream = client.get("/api/log/stream", params={"org": "default"})
    assert stream.status_code == 200, stream.text
    served = stream.json()
    leaves = [
        log_format.StreamLeaf(
            leaf["index"],
            base64.b64decode(leaf["leaf"]),
            leaf["payload"],
            tuple(base64.b64decode(item) for item in leaf["proof"]),
        )
        for leaf in served["leaves"]
    ]
    count = log_format.verify_stream(served["head"], entry, "default", leaves)
    payloads = [json.loads(leaf.payload) for leaf in leaves]
    assert count == len(leaves) >= 2 * 2 + 1
    # The hold's reason is in the stream as it was chained: nothing in the log made it erasable.
    assert any(payload.get("reason") == "Dr. Synthetic asked" for payload in payloads)
    # C7: the whole log, from files alone: every event once, in order, the chain unbroken.
    report = verified(db_target, KEY)
    assert report.leaves == newest.size
