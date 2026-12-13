# SPDX-License-Identifier: Apache-2.0
"""E4 across v0.5.0. The same engine mark does not imply the same key protocol."""

from __future__ import annotations

import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from scripts import contract_snapshot

from mendari import AuditStore
from mendari.core import failpoints
from mendari.core.idempotency import KeyRow, KeyScope, claimed, key_hash
from mendari.core.migration import migrate_database
from mendari.errors import NotMigrated
from mendari.hub.registry import RegistryStore
from mendari.server.app import create_app
from tests.support import older
from tests.support.log_tables import direct

pytestmark = pytest.mark.older
AGENT = "mendari-test/actions-mini"
BASE = f"/api/agents/{AGENT}"


@pytest.fixture(scope="module")
def tag(tmp_path_factory: pytest.TempPathFactory) -> older.Installed:
    """Use E6's pinned tag and its lock. No installation or download on collection."""
    root = tmp_path_factory.mktemp("predecessor") / "source"
    with pytest.MonkeyPatch.context() as env:
        env.setenv("GIT_NO_LAZY_FETCH", "1")  # a partial clone must not fetch missing blobs
        release = contract_snapshot.identity()
        assert release["version"] == "0.5.0"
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
    monkeypatch.delenv("MENDARI_REGISTRY", raising=False)
    monkeypatch.delenv("MENDARI_MIGRATE", raising=False)
    # Reuse the candidate's bounded child transport with a retry-specific driver.
    monkeypatch.setattr(older, "DRIVER", older.DRIVER.with_name("retry_predecessor.py"))


@contextmanager
def opened(tag: older.Installed, home: Path) -> Iterator[TestClient]:
    mini = tag.folder / "tests/fixtures/mini-agents/actions-mini"
    app = create_app(db_path=home / "trial.db", agents_paths=[mini])
    with getattr(app.state, "registry_store", nullcontext()), TestClient(app) as client:
        yield client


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
    with older.older_engine(tag, tmp_path) as rollback:
        assert another.send(rollback, replay=True)["receipt_id"] == recorded["receipt_id"]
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
        stop = Call("stop", "/api/holds", {"agent_id": AGENT, "reason": "drill"})
        held = stop.send(old, 201)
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
        Call("lift", f"/api/holds/{held['id']}").send(new, 204)
        assert outcome.send(new)["id"] == did
    committed = older.snapshot(target)
    assert committed.events == warm.events + 2 and committed.rows["idempotency_keys"] == 7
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
        replayed = fresh.send(restarted, replay=True)
        assert (replayed["disposition"], replayed["reason"]) == ("blocked", "not_automated")
        assert "release" not in replayed
        assert outcome.send(restarted, replay=True)["final_label"] == "refill"
    with AuditStore(target, read_only=True) as store:
        assert store.verify()["ok"]
    assert older.snapshot(target) == committed


OPEN = KeyScope("default", "open")
HASH = key_hash(b"", OPEN.org, OPEN.principal, DECIDE.key)


def pause(old: older.OlderEngine, target: str) -> KeyRow:
    """Observe the tagged HTTP request after reserve, before recording its decision."""
    reply = old.step("pause", request=DECIDE.request())
    assert reply.ok and reply.result == "decision.record.before", reply
    with AuditStore(target, read_only=True) as reader:
        row = reader.idempotency.look_up(OPEN, HASH)
    assert row and row.live and row.generation == 0 and row.claim
    assert len(row.ids) == 1 and row.result_kind == "decision" and row.status is None
    assert older.snapshot(target).rows["decisions"] == 0
    return row


def test_killed_predecessor_leaves_one_live_reservation_for_takeover(
    tag: older.Installed, tmp_path: Path
) -> None:
    target = str(tmp_path / "trial.db")
    with older.older_engine(tag, tmp_path) as old:
        first = pause(old, target)
        old.process.kill()  # no stack unwinding or middleware cleanup
        old.process.wait(timeout=older.GRACE_SECONDS)
    before = older.snapshot(target)
    for _ in range(2):  # even a second cold open must respect the same live lease
        with opened(tag, tmp_path) as new:
            held = new.request(**DECIDE.request())
            assert held.status_code == 409 and held.json()["error"] == "KeyConflict"
            assert int(held.headers["Retry-After"]) > 0
            assert "Idempotent-Replayed" not in held.headers
        assert older.snapshot(target) == before
    # Advance only the lease, leaving the original request, lifetime and owner intact.
    with direct(target) as db:
        db.all("UPDATE idempotency_keys SET lease_until=0 WHERE claim=?", (first.claim,))
    with opened(tag, tmp_path) as restarted:
        assert DECIDE.send(restarted)["id"] == first.ids[0]
    after = older.snapshot(target)
    assert after.rows["decisions"] == after.rows["idempotency_keys"] == 1
    with direct(target) as db:
        assert db.all("SELECT decision_id FROM audit_events WHERE event='decision.created'") == [
            first.ids
        ]
    with AuditStore(target, read_only=True) as reader:
        kept = reader.idempotency.look_up(OPEN, HASH)
        assert kept and kept.claim and kept.claim != first.claim
        assert kept == replace(
            first,
            state="committed",
            generation=1,
            claim=kept.claim,
            lease_until=kept.lease_until,
            status=200,
            now=kept.now,
        )
        assert reader.verify()["ok"]
    with opened(tag, tmp_path) as restarted:
        assert DECIDE.send(restarted, replay=True)["id"] == first.ids[0]
    assert older.snapshot(target) == after


def test_a_paused_predecessor_can_release_a_reused_generation(
    tag: older.Installed, tmp_path: Path
) -> None:
    """Hold the exact request fixed so only ownership and the reserved id distinguish it."""
    target = str(tmp_path / "trial.db")
    with older.older_engine(tag, tmp_path) as old:
        first = pause(old, target)
        # Model expiry of the whole retention period. Purge and reserve are real statements.
        with direct(target) as db:
            db.all(
                "UPDATE idempotency_keys SET lease_until=0, expires_at=0 WHERE claim=?",
                (first.claim,),
            )
        with AuditStore(target) as store:
            assert store.idempotency.purge() == 1
        attempts: list[KeyRow] = []

        def overlap(name: str, context: Any) -> None:
            current = claimed("decision")
            assert current and not attempts
            fresh = current.keys.look_up(OPEN, HASH)
            assert fresh and fresh.live and fresh.generation == first.generation
            assert fresh.route == first.route and fresh.fingerprint == first.fingerprint
            assert fresh.claim != first.claim and fresh.ids != first.ids
            assert (fresh.claim, fresh.ids) == (current.owner, current.ids)
            attempts.append(fresh)
            before = older.snapshot(target)
            stale = replace(current, owner=first.claim, ids=first.ids)
            assert not current.keys.release(stale)
            assert older.snapshot(target) == before
            # The old middleware handles a busy record by releasing its claim.
            reply = old.step("busy")
            assert reply.ok and reply.result[0] == 503, reply
            assert before.changed(older.snapshot(target)) == {"idempotency_keys": (1, 1)}
            left = current.keys.look_up(OPEN, HASH)
            assert left and fresh.created_at <= left.lease_until <= left.now < fresh.lease_until
            assert left == replace(
                fresh, state="released", lease_until=left.lease_until, now=left.now
            )

        with opened(tag, tmp_path) as new, failpoints.install({"decision.record.before": overlap}):
            refused = new.request(**DECIDE.request())
            assert refused.status_code == 503 and int(refused.headers["Retry-After"]) > 0
    (replacement,) = attempts
    assert older.snapshot(target).rows["decisions"] == 0
    with opened(tag, tmp_path) as restarted:
        assert DECIDE.send(restarted)["id"] == replacement.ids[0]
    after = older.snapshot(target)
    assert after.rows["decisions"] == after.rows["idempotency_keys"] == 1
    with AuditStore(target, read_only=True) as reader:
        kept = reader.idempotency.look_up(OPEN, HASH)
        assert kept and kept.generation == 1 and kept.ids == replacement.ids
        assert kept.state == "committed" and reader.verify()["ok"]


def test_only_the_registry_moves_and_fences_its_old_writer(
    tag: older.Installed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two independent old stores. The candidate mounts both on the same synthetic database."""
    target = str(tmp_path / "trial.db")
    restore = tmp_path / "restored"
    restore.mkdir()
    backup = str(restore / "trial.db")
    ready = "/api/health/ready"
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    with older.older_engine(tag, tmp_path) as old:
        assert old.step("registry", create="synthetic").result is True
        did = DECIDE.send(old)["id"]
        original = older.snapshot(target)
        assert original.marks == {
            "mendari-engine": "mendari-engine/5",
            "mendari-registry": "mendari-registry/3",
        }
        assert original.rows["hub_events"] == 1 and original.rows["hub_idempotency"] == 0
        with RegistryStore(target) as hub, pytest.raises(NotMigrated):
            hub.create_namespace("early", "community", "Too early")
        with opened(tag, tmp_path) as waiting:
            probe = waiting.get(ready)
            assert probe.status_code == 503 and probe.json()["checks"]["registry"] == "not_migrated"
            assert replace(DECIDE, key="early").send(waiting, 503)["error"] == "NotMigrated"
        assert [s.due for s in migrate_database(target, check=True)] == [False, True]
        assert older.snapshot(target) == original
        with direct(target) as src, direct(backup) as copy:
            src.connection.backup(copy.connection)
        assert older.snapshot(backup) == original

        assert [(s.found, s.current, s.migrated) for s in migrate_database(target)] == [
            (5, 5, False),
            (3, 4, True),
        ]
        moved = older.snapshot(target)
        assert moved.marks == {
            "mendari-engine": "mendari-engine/5",
            "mendari-registry": "mendari-registry/4",
        }
        for table in ("audit_events", "idempotency_keys", "hub_events"):
            assert moved.digests[table] == original.digests[table]
        with direct(target) as db:
            assert db.all("SELECT leaf, seq FROM hub_log_leaves") == [(0, 1)]
        stale = old.step("registry", create="stale")
        assert not stale.ok and stale.error_type == "WriterFenced", stale
        assert not any(s.migrated for s in migrate_database(target))
        assert older.snapshot(target) == moved

        # The engine still writes /5. This hold would be missing after restoring the copy.
        hold = Call("later", "/api/holds", {"agent_id": AGENT, "reason": "after backup"})
        held = hold.send(old, 201)
    live = older.snapshot(target)
    assert live.events == moved.events + 1 and live.rows["idempotency_keys"] == 2
    with older.older_engine(tag, tmp_path) as cold:
        refused = cold.step("registry")
        assert not refused.ok and "newer Mendari" in refused.error
    with opened(tag, tmp_path) as new:
        probe = new.get(ready)
        assert probe.status_code == 200 and probe.json()["checks"]["registry"] == "ok"
        assert DECIDE.send(new, replay=True)["id"] == did
        assert hold.send(new, 201, replay=True)["id"] == held["id"]
    with RegistryStore(target, read_only=True) as hub, AuditStore(target, read_only=True) as audit:
        assert hub.verify()["ok"] and audit.verify()["ok"]
    assert older.snapshot(target) == live
    with older.older_engine(tag, restore) as restored:
        assert restored.step("registry").result is True
        assert DECIDE.send(restored, replay=True)["id"] == did
    assert older.snapshot(backup) == original and original.rows["automation_holds"] == 0
