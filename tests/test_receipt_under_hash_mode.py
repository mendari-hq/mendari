# SPDX-License-Identifier: Apache-2.0
"""A receipt and an answer under PHI mode `hash` (ADR-0039, points 5 and 8; docs/spec/log.md
sections 9 and 10.2), checked by both verifiers: Mendari's own (`log_format.verify_receipt`) and
the one written apart from it in TypeScript (`verifiers/log`, its command line run on files, as a
caller would). Under `hash` the chained payload holds digests and ids only, and the answer's
commitment still proves the answer the caller holds, with the salt it sent.

The TypeScript verifier is built (`npm ci && npm run build` in `verifiers/log`) where Node is;
without the build those checks are skipped, and Mendari's own still run. Every agent and message
is synthetic."""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import log_format
from mendari.server.app import create_app
from tests.conftest import HASH_KEY_B64, ROOT, message
from tests.support.log_http import (
    ABROAD,
    ACTIONS,
    DECIDE,
    KEY,
    REFILL,
    VISIT,
    WRITTEN,
    integrated,
    minis,
    salt_text,
)
from tests.support.log_tables import trusted, written_to

CLI = ROOT / "verifiers" / "log" / "dist" / "src" / "cli.js"
NODE = shutil.which("node")
VALID, REFUSED = 0, 20


def node_verdict(folder: Path, receipt: bytes, pending: bytes, answer: bytes, salt: bytes) -> int:
    """The TypeScript verifier's exit code on the receipt, the pending one, and the answer."""
    assert NODE is not None
    paths = {
        name: folder / name for name in ("receipt.json", "pending.json", "answer.json", "salt")
    }
    paths["receipt.json"].write_bytes(receipt)
    paths["pending.json"].write_bytes(pending)
    paths["answer.json"].write_bytes(answer)
    paths["salt"].write_text(salt_text(salt) + "\n")
    command = [NODE, str(CLI), "verify-receipt", str(paths["receipt.json"])]
    command += ["--entry", str(folder / "export.entry.json")]
    command += ["--pending", str(paths["pending.json"])]
    command += ["--answer", str(paths["answer.json"]), "--route", DECIDE]
    command += ["--salt-file", str(paths["salt"])]
    ran = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    # It prints a verdict and a place, never what it read: no salt, no payload.
    assert salt_text(salt) not in ran.stdout + ran.stderr
    return ran.returncode


@pytest.mark.parametrize(
    ("agent", "body", "tokens"),
    [(ACTIONS, message(REFILL), True), (WRITTEN, {**message(VISIT), "draft": ABROAD}, False)],
    ids=["actions-released", "a-reply-held"],
)
def test_a_hash_mode_receipt_proves_the_answer_to_both_verifiers(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    body: dict[str, Any],
    tokens: bool,
) -> None:
    monkeypatch.setenv("MENDARI_PHI_MODE", "hash")
    monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    if tokens:
        monkeypatch.setenv("MENDARI_RELEASE_KEY", "A" * 43 + "=")
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    salt = secrets.token_bytes(log_format.SALT_BYTES)
    with TestClient(app) as client:
        if agent == WRITTEN:
            hold = {"agent_id": WRITTEN, "reason": "a synthetic hold"}
            assert client.post("/api/holds", json=hold).status_code == 201
        answered = client.post(
            f"/api/agents/{agent}/decide",
            json=body,
            headers={"Mendari-Answer-Salt": salt_text(salt)},
        )
        assert answered.status_code == 200, answered.text
        held: dict[str, Any] = answered.json()
        pending = json.dumps(held["receipt"]).encode()
        assert held["receipt"]["answer"] == {"salt": salt_text(salt)}
        integrated(db_target)
        served = client.get(held["receipt"]["url"])
        assert served.status_code == 200, served.text
        receipt = served.content
        payload = json.loads(served.json()["event"]["payload"])
        # Under hash, the payload is digests and ids, no case text.
        assert set(payload) <= {"record_sha256", "answer_sha256", "org", "requested_by"}
        assert body["message"]["body"] not in served.text
    proved = log_format.verify_receipt(
        receipt,
        trusted(db_target, KEY),
        pending=pending,
        answer=log_format.Answer(DECIDE, answered.content, salt),
    )
    assert proved.index >= 1
    # Another answer than the one served: the commitment does not hold.
    other = answered.content.replace(b'"decision_id"', b'"decision_id" ', 1)
    tampered = json.loads(answered.content)
    tampered["confidence"] = 0.5 if tampered.get("confidence") != 0.5 else 0.25
    tampered_bytes = json.dumps(tampered).encode()
    with pytest.raises(log_format.LogRefused) as refused:
        log_format.verify_receipt(
            receipt,
            trusted(db_target, KEY),
            pending=pending,
            answer=log_format.Answer(DECIDE, tampered_bytes, salt),
        )
    assert refused.value.code == log_format.ANSWER
    if NODE is None or not CLI.exists():
        pytest.skip("verifiers/log is not built here (npm ci && npm run build)")
    written_to(tmp_path / "export", db_target, KEY)
    verdict = node_verdict(tmp_path, receipt, pending, answered.content, salt)
    assert verdict == VALID
    assert node_verdict(tmp_path, receipt, pending, other, salt) == VALID  # same JSON
    assert node_verdict(tmp_path, receipt, pending, tampered_bytes, salt) == REFUSED
    assert node_verdict(tmp_path, receipt, pending, answered.content, bytes(32)) == REFUSED
