# SPDX-License-Identifier: Apache-2.0
"""What a caller of the engine's log holds, over HTTP (ADR-0039, points 5 and 7; docs/spec/log.md
section 9): the agents whose answers a receipt is checked against, the log's key, the decision's
committed `decision.created` read from the trail, and the log integrated by a turn the test drives
(`Integrator.turn`), as the server's thread will.

Every agent, message and key here is synthetic."""

from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import log_format
from mendari.core.audit import AuditStore
from mendari.core.log.integrator import Integrator, Turn
from tests.conftest import CHART_DIR, ROOT

KEY = bytes(range(32))  # the log's key: an Ed25519 seed, the test's own
ORIGIN = "decide.example.org/mendari/log"  # the log's name, as the settings hold it
DECIDE, FHIR_DECIDE, SMART_DECIDE = log_format.ROUTES
MINIS = ROOT / "tests" / "fixtures" / "mini-agents"
ACTIONS = "mendari-test/actions-mini"
WRITTEN = "mendari-test/written-mini"
CHART = "mendari-test/chart-summary"
REFILL = "Could you refill my lisinopril?"  # actions-mini: AUTO, two actions released
VISIT = "I need to move my appointment."  # written-mini: a reply drafted
# Not ASCII: a JSON text Mendari writes keeps it as it is, and the canonical text escapes it.
ABROAD = "Könnten Sie mein Rezept für Lisinopril erneuern? 处方续药 \U0001f48a refill"


def signing(monkeypatch: pytest.MonkeyPatch, key: bytes = KEY) -> None:
    """The settings an engine signs its log with, as an install writes them: the key, and the
    log's name (MENDARI_LOG_ORIGIN), set before the database is made so that the log it opens
    is the one they name (ADR-0039, point 12)."""
    monkeypatch.setenv("MENDARI_LOG_KEY", base64.b64encode(key).decode())
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ORIGIN)


def minis(tmp_path: Path) -> list[Path]:
    """The two mini agents, copied: one that proposes actions, one that writes a reply (to
    `ABROAD`, a reply that is not ASCII); and the chart-summary fixture, which decides from a
    FHIR record."""
    base = tmp_path / "agents"
    for name in ("actions-mini", "written-mini"):
        shutil.copytree(MINIS / name, base / name)
    shutil.copytree(CHART_DIR, base / "chart-summary")
    # The copy's agent drafts a reply that is not ASCII to a message that is not (`ABROAD`).
    mock = base / "written-mini" / "fixtures" / "mock_agent.json"
    canned = json.loads(mock.read_text())
    answer = {"request": {"value": "refill", "confidence": 0.95}}
    reply = {"match": "Rezept", "response": {"answers": answer, "outputs": {"reply_draft": ABROAD}}}
    canned["cases"].insert(0, reply)
    mock.write_text(json.dumps(canned))
    return [base]


def salt_text(salt: bytes) -> str:
    return base64.urlsafe_b64encode(salt).rstrip(b"=").decode()


def created(client: TestClient, decision_id: str, **options: Any) -> dict[str, Any]:
    """The decision's committed `decision.created` event, as the trail shows it."""
    trail = client.get(f"/api/audit/{decision_id}", **options)
    assert trail.status_code == 200, trail.text
    found: dict[str, Any] = next(
        e for e in trail.json()["events"] if e["event"] == log_format.DECISION_CREATED
    )
    return found


def committed_to(route: str, body: bytes, salt: bytes) -> str:
    """`answer_sha256` recomputed from the bytes served (section 9.3)."""
    return log_format.answer_commitment(salt, log_format.answer_view(route, body))


def integrated(target: str | Path, key: bytes | None = KEY) -> list[Turn]:
    """The log integrated to its end, a turn at a time, as the server's thread does."""
    with AuditStore(str(target)) as store:
        integrator = Integrator(store, key)
        turns = [integrator.turn()]
        while turns[-1].more:
            turns.append(integrator.turn())
    return turns


def receipt_bytes(document: dict[str, Any]) -> bytes:
    return json.dumps(document).encode()
