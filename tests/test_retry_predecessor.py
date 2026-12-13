# SPDX-License-Identifier: Apache-2.0
"""E4 across v0.5.0. The same engine mark does not imply the same key protocol."""

from __future__ import annotations

import socket
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from scripts import contract_snapshot

from mendari import AuditStore
from mendari.server.app import create_app
from tests.support import older
from tests.support.log_tables import direct

pytestmark = pytest.mark.older
AGENT = "mendari-test/actions-mini"
BASE = f"/api/agents/{AGENT}"


@pytest.fixture(scope="module")
def tag(tmp_path_factory: pytest.TempPathFactory) -> older.Installed:
    """Use E6's pinned tag and its lock. No installation or download on collection."""
    assert contract_snapshot.identity()["version"] == "0.5.0"
    root = tmp_path_factory.mktemp("predecessor") / "source"
    contract_snapshot._extract(root)
    cache = subprocess.check_output(["uv", "cache", "dir"], text=True, timeout=15).strip()
    subprocess.run(
        [
            "uv",
            "sync",
            "--quiet",
            "--offline",
            "--frozen",
            "--no-python-downloads",
            "--no-install-project",
            "--no-dev",
            "--no-build",
            "--link-mode",
            "copy",
            "--python",
            sys.executable,
        ],
        cwd=root,
        env=older.child_environment(
            root.parent, UV_CACHE_DIR=cache, UV_PROJECT_ENVIRONMENT=str(root / "venv")
        ),
        check=True,
        timeout=older.INSTALL_SECONDS,
    )
    return older.Installed(older.RELEASES["0.5.0"], root)


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*args: Any, **kwargs: Any) -> None:
        pytest.fail("the predecessor trial attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "getaddrinfo", refused)
    # Reuse the candidate's bounded child transport with a retry-specific driver.
    monkeypatch.setattr(older, "DRIVER", older.DRIVER.with_name("retry_predecessor.py"))


def opened(tag: older.Installed, home: Path) -> TestClient:
    mini = tag.folder / "tests/fixtures/mini-agents/actions-mini"
    return TestClient(create_app(db_path=home / "trial.db", agents_paths=[mini]))


@dataclass(frozen=True)
class Call:
    key: str
    url: str
    body: dict[str, Any] | None = None

    def request(self) -> dict[str, Any]:
        return {
            "method": "DELETE" if self.body is None else "POST",
            "url": self.url,
            "headers": {"Idempotency-Key": self.key},
            "json": self.body,
        }

    def send(
        self, client: older.OlderEngine | TestClient, status: int = 200, *, replay: bool = False
    ) -> dict[str, Any]:
        if isinstance(client, older.OlderEngine):
            reply = client.step("request", request=self.request())
            assert reply.ok, reply.error
            code, replayed, body = reply.result
        else:
            response = client.request(**self.request())
            code, replayed = response.status_code, response.headers.get("Idempotent-Replayed")
            body = response.json() if response.content else None
            if code == 409:
                assert "Retry-After" not in response.headers
        assert (code, replayed) == (status, "true" if replay else None), self.key
        assert (body is None) == (status == 204)
        return body or {}


DECIDE = Call("decision", f"{BASE}/decide", {"message": {"body": "Synthetic refill request"}})


def test_committed_keys_after_restart(tag: older.Installed, tmp_path: Path) -> None:
    target = str(tmp_path / "trial.db")
    with older.older_engine(tag, tmp_path) as old:
        decision = DECIDE.send(old)
        did = decision["id"]
        contact = next(a for a in decision["actions"] if a["name"] == "send_template")
        path = f"/api/actions/{contact['id']}"
        start = Call("start", f"{path}/start", {"decision_id": did})
        started = start.send(old)
        receipt = Call(
            "receipt",
            f"{path}/receipt",
            {"decision_id": did, "start_id": started["start_id"], "outcome": "done"},
        )
        recorded = receipt.send(old)
        another = replace(receipt, key="same-receipt")
        original = older.snapshot(target)
        assert another.send(old)["receipt_id"] == recorded["receipt_id"]
        assert older.snapshot(target) == original  # even the second key was absent in 0.5.0
        hold = Call("stop", "/api/holds", {"agent_id": AGENT, "reason": "drill"})
        held = hold.send(old, 201)
        lift = Call("lift", f"/api/holds/{held['id']}")
        lift.send(old, 204)

    before = older.snapshot(target)
    assert before.marks["mendari-engine"] == "mendari-engine/5"
    assert before.rows["decisions"] == before.rows["automation_holds"] == 1
    with direct(target) as db:
        assert db.all(
            "SELECT result_kind, status FROM idempotency_keys "
            "WHERE state = 'committed' ORDER BY result_kind"
        ) == [("decision", 200), ("hold", 201), ("lift", 204), ("receipt", 200), ("start", 200)]
    with opened(tag, tmp_path) as new:
        again = DECIDE.send(new, replay=True)
        for field in ("id", "outcome", "recommendation", "agent", "actions"):
            assert again[field] == decision[field]
        for call, original_body, status in (
            (start, started, 200),
            (receipt, recorded, 200),
            (hold, held, 201),
        ):
            body = call.send(new, status, replay=True)
            for name, value in original_body.items():
                if name != "repeated":
                    assert body[name] == value
        lift.send(new, 204, replay=True)
        wrong = replace(DECIDE, body={"message": {"body": "different request"}})
        assert wrong.send(new, 422)["error"] == "KeyMismatch"
    assert older.snapshot(target) == before
    # A second key for an existing receipt now commits that key alone.
    with opened(tag, tmp_path) as new:
        assert another.send(new)["receipt_id"] == recorded["receipt_id"]
    after = older.snapshot(target)
    assert before.changed(after) == {"idempotency_keys": (5, 6)}
    with opened(tag, tmp_path) as new:
        assert another.send(new, replay=True)["receipt_id"] == recorded["receipt_id"]
    with AuditStore(target, read_only=True) as store:
        assert store.verify()["ok"]
    assert older.snapshot(target) == after


def test_an_old_action_key_cannot_prove_the_judgment_and_new_keys_need_a_new_reader(
    tag: older.Installed, tmp_path: Path
) -> None:
    target = str(tmp_path / "trial.db")
    with older.older_engine(tag, tmp_path) as old:
        did = DECIDE.send(old)["id"]
        ask = Call(
            "ask",
            f"{BASE}/actions",
            {"decision_id": did, "name": "assign_queue", "arguments": {"queue": "refill"}},
        )
        proposed = ask.send(old)
        assert proposed["disposition"] == "released"
        Call("stop", "/api/holds", {"agent_id": AGENT, "reason": "drill"}).send(old, 201)
        stopped = replace(ask, key="under-hold")
        refused = stopped.send(old)
        assert refused["id"] == proposed["id"]
        assert (refused["disposition"], refused["reason"]) == ("blocked", "not_automated")
        before = older.snapshot(target)
        # Control: the released reader reconstructs the proposal, losing the later refusal.
        assert stopped.send(old, replay=True)["disposition"] == "released"
        outcome = Call(
            "outcome", f"/api/audit/{did}/outcome", {"final_label": "refill", "source": "ehr"}
        )
        assert outcome.send(old, 400)["error"] == "KeyRefused"
    with direct(target) as db:
        assert (
            db.all("SELECT ids FROM idempotency_keys WHERE result_kind='action'")
            == [(f"{proposed['id']} {did}",)] * 2
        )
    fresh = replace(ask, key="fresh")
    with opened(tag, tmp_path) as new:
        for call in (ask, stopped):
            conflict = call.send(new, 409)
            assert conflict["error"] == "KeyConflict"
            assert not {"release", "disposition", "id"}.intersection(conflict)
        assert older.snapshot(target) == before
        # A cold first use by a new engine version records its deployment separately.
        prior = older.last_seq(target)
        assert new.get(BASE).status_code == 200
        assert [e["event"] for e in older.chained_after(target, prior)] == ["deployment.recorded"]
        warm = older.snapshot(target)
        judgment = fresh.send(new)
        assert (judgment["id"], judgment["disposition"]) == (proposed["id"], "blocked")
        assert warm.changed(older.snapshot(target)) == {"idempotency_keys": (4, 5)}
        assert outcome.send(new)["id"] == did
    committed = older.snapshot(target)
    assert committed.events == warm.events + 1 and committed.rows["idempotency_keys"] == 6
    with direct(target) as db:
        assert db.all("SELECT decision_id FROM audit_events WHERE event='outcome.recorded'") == [
            (did,)
        ]
        assert db.all(
            "SELECT result_kind FROM idempotency_keys WHERE result_kind LIKE 'action/%'"
        ) == [("action/1/blocked/not_automated/offline",)]
    with older.older_engine(tag, tmp_path) as rollback:
        assert fresh.send(rollback, 410)["error"] == "KeyGone"
        assert outcome.send(rollback, 400)["error"] == "KeyRefused"
    with opened(tag, tmp_path) as restarted:
        assert fresh.send(restarted, replay=True)["disposition"] == "blocked"
        assert outcome.send(restarted, replay=True)["final_label"] == "refill"
    with AuditStore(target, read_only=True) as store:
        assert store.verify()["ok"]
    assert older.snapshot(target) == committed
