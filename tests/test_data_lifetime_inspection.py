# SPDX-License-Identifier: Apache-2.0
"""Negative controls only. Damage a disposable fixture after first finding its marker."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core.agent_store import AgentStore
from mendari.core.written import WrittenStore
from mendari.evals import load_dataset, written
from mendari.evals.corrections import jsonl
from mendari.providers.judge import Judge
from tests.conftest import encrypted_store, message
from tests.support.data_lifetime_scan import inspect_store
from tests.test_improvement_sources import ORG_A
from tests.test_written_store import MINI, RUBRIC

MARK = "synthetic-étude-27"
NEEDLES = {"text": MARK}


@pytest.mark.parametrize("change", ["missing type", "bad base64", "bad UTF-8", "bad JSON"])
def test_an_unreadable_inline_attachment_blocks_a_result(tmp_path: Path, change: str) -> None:
    path = tmp_path / "attachment.sqlite"
    attachment = {"contentType": "text/plain", "data": base64.b64encode(MARK.encode()).decode()}
    with AuditStore(path) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")

        def stage() -> str:
            raw = jsonl([{"input": {"nested": [{"attachment": attachment}]}}])
            made = agents.begin_upload(
                ORG_A, by="author", size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
            )
            agents.add_part(ORG_A, made["upload"], 0, raw)
            return str(made["upload"])

        original = stage()
        assert inspect_store(path, store.phi, NEEDLES) == {"text": ["store_upload_parts.data"]}
        agents.finish_upload(ORG_A, original)
        if change == "missing type":
            del attachment["contentType"]
        elif change == "bad base64":
            attachment["data"] = "!invalid!"
        elif change == "bad UTF-8":
            attachment["data"] = base64.b64encode(b"\xff").decode()
        else:
            attachment["contentType"] = "application/json"  # the encoded text is not JSON
        stage()  # a complete upload with a correct digest and an unreadable child
        with pytest.raises(ValueError, match=r"unreadable.*store_upload_parts\.data") as problem:
            inspect_store(path, store.phi, NEEDLES)
        assert MARK not in str(problem.value) and attachment["data"] not in str(problem.value)


def test_a_changed_staged_file_cannot_count_as_removal(tmp_path: Path) -> None:
    path = tmp_path / "file.sqlite"
    with AuditStore(path) as store:
        data = MARK.encode()
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        agents._keep_files({hashlib.sha256(data).hexdigest(): data})
        assert inspect_store(path, store.phi, NEEDLES) == {"text": ["store_files.data"]}
        with store._db.session(exclusive=True) as db:
            db.all("UPDATE store_files SET data = ?", (b"x" * len(data),))
        with pytest.raises(ValueError, match=r"unreadable.*store_files\.data"):
            inspect_store(path, store.phi, NEEDLES)


@pytest.mark.parametrize("change", ["body missing", "actor missing", "live with stamp"])
def test_an_inconsistent_note_is_not_an_erasure(
    tmp_path: Path, triage_agent: Agent, change: str
) -> None:
    path = tmp_path / "note.sqlite"
    with encrypted_store(path) as store:
        case = Decision(triage_agent, store=store)(message("synthetic note test"))
        note = store.record_feedback(case.id, rating="up", reporter="author", note=MARK)
        assert inspect_store(path, store.phi, NEEDLES) == {"text": ["notes.sealed"]}
        if change == "actor missing":
            store.erase_note(note["id"], erased_by="operator", reason="request")
        with store._db.session(exclusive=True) as db:
            if change == "body missing":
                db.all("UPDATE notes SET sealed = NULL")
            elif change == "actor missing":
                db.all("UPDATE notes SET erased_by = NULL")
            else:
                db.all("UPDATE notes SET erased_at = created_at, erased_by = 'operator'")
        with pytest.raises(ValueError, match=r"unreadable.*notes\.sealed"):
            inspect_store(path, store.phi, NEEDLES)


@pytest.mark.parametrize("mode", ["off", "encrypt"])
@pytest.mark.parametrize("change", ["missing", "array", "text", "context", "stamp"])
def test_an_unreadable_grading_item_is_not_an_erasure(
    tmp_path: Path, mode: str, change: str
) -> None:
    path = tmp_path / "written.sqlite"
    agent = load_agent(MINI)
    run = written.run(
        Decision(agent, origin_cap=False),
        load_dataset("grading.jsonl", raw=jsonl([{"input": message(f"refill {MARK}")}])),
        RUBRIC,
        judge=Judge(agent, RUBRIC, mode="canned"),
    )
    with encrypted_store(path) if mode == "encrypt" else AuditStore(path) as store:
        WrittenStore(store).create_round(ORG_A, agent, RUBRIC, run, sample=1, created_by="author")
        assert inspect_store(path, store.phi, NEEDLES) == {"text": ["written_items.body"]}
        with store._db.session(exclusive=True) as db:
            (row,) = db.all("SELECT id FROM written_items")
            if change == "missing":
                db.all("UPDATE written_items SET body = NULL")
            elif change == "stamp":
                db.all("UPDATE written_items SET erased_at = created_at")
            else:
                damaged: Any = {
                    "array": ["written", "context"],
                    "text": {"written": None, "context": {}},
                    "context": {"written": "draft", "context": "unreadable"},
                }[change]
                body = (
                    store.phi.seal("written", damaged, row["id"])
                    if mode == "encrypt"
                    else json.dumps(damaged)
                )
                db.all("UPDATE written_items SET body = ?", (body,))
        with pytest.raises(ValueError, match=r"unreadable.*written_items\.body"):
            inspect_store(path, store.phi, NEEDLES)
