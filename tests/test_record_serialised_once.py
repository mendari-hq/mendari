# SPDX-License-Identifier: Apache-2.0
"""A decision's record is serialised once (`AuditStore.record`): the row keeps those bytes, and
the chained `record_sha256` is the SHA-256 of them, as it always was of the record's canonical
text. It used to be serialised twice, once for the row and once again for its digest."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision
from mendari.core.audit import _base, _decisions
from tests.conftest import message


def test_a_record_is_serialised_once_and_its_digest_is_of_the_kept_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, triage_agent: Agent
) -> None:
    canonical = _decisions._canonical
    records: list[str] = []

    def counted(value: Any) -> str:
        text = canonical(value)
        if isinstance(value, dict) and {"outcome", "input"} <= set(value):
            records.append(text)
        return text

    for module in (_base, _decisions):  # each module reads its own global
        monkeypatch.setattr(module, "_canonical", counted)
    with AuditStore(tmp_path / "a.db") as store:
        result = Decision(triage_agent, store=store)(message("a refill of my lisinopril please"))
        assert len(records) == 1
        with store._db.session(exclusive=False) as db:
            (row,) = db.all("SELECT record FROM decisions WHERE id = ?", (result.id,))
        assert row["record"] == records[0]
        kept = store.get(result.id)
        assert kept is not None
        (created,) = [e for e in kept["events"] if e["event"] == "decision.created"]
        payload = created["payload"]
        digest = (json.loads(payload) if isinstance(payload, str) else payload)["record_sha256"]
        assert digest == hashlib.sha256(records[0].encode()).hexdigest()
        assert store.verify()["ok"]
