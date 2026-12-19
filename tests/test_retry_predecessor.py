# SPDX-License-Identifier: Apache-2.0
"""E4 across the latest published release, whose tag writes the retry records as this tree does
and the engine's mark before this tree's (`mendari-engine/5`; this tree's is `/6`): the keys it
committed are answered here once the named step has migrated the store, a paused request of it is
fenced by that step and releases nothing, and started again it is refused the newer mark.

Each trial runs on a private SQLite file, on Postgres (`MENDARI_TEST_DATABASE_URL`) and on Postgres
through PgBouncer in transaction mode (`MENDARI_TEST_POOLER_URL`), a database of its own each time,
which the released process and this tree both open. A path whose variable is unset is skipped."""

from __future__ import annotations

import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from scripts import contract_snapshot

from mendari import AuditStore
from mendari.core import failpoints
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.db import PostgresBackend
from mendari.core.idempotency import KeyRow, KeyScope, claimed, key_hash
from mendari.core.migration import migrate_database
from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore
from mendari.server.app import create_app
from tests.conftest import _BASE_POSTGRES_URL, _WORKER_DB_LOCK, POSTGRES_URL
from tests.support import log_tables, older
from tests.support.log_tables import Direct, direct
from tests.support.retry_effects_app import _loopback
from tests.test_idempotency import POOLER_URL
from tests.test_record_write import cut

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
        contract_snapshot._extract(root, release["commit"])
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
    return older.Installed(older.LATEST, root)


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


@dataclass(frozen=True)
class Database:
    """One trial's empty database. `target` is what both engines serve; `unpooled` is the same
    database without the pooler, where an operator migrates it and dumps it."""

    path: str
    target: str
    unpooled: str


@contextmanager
def fresh(path: str, home: Path) -> Iterator[Database]:
    """An empty database on the path, dropped afterwards: whole, not a schema, since a pooler in
    transaction mode keeps no `search_path`."""
    if path == "sqlite":
        yield Database(path, str(home / "trial.db"), str(home / "trial.db"))
        return
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the trials on Postgres")
    if path == "pooler" and not POOLER_URL:
        pytest.skip("set MENDARI_TEST_POOLER_URL to run the trials through PgBouncer")
    name = f"predecessor_{uuid.uuid4().hex[:12]}"

    def named(base: str) -> str:
        return _loopback(re.sub(r"/[^/?]+(\?|$)", f"/{name}\\1", base, count=1))

    # One at a time: two CREATE DATABASE at once can each find the template in use. The lock is
    # its database's alone, so it is taken where every pytest-xdist worker takes it (`conftest`).
    server = _loopback(_BASE_POSTGRES_URL)
    with direct(server) as admin:
        admin.all("SELECT pg_advisory_lock(?)", (_WORKER_DB_LOCK,))
        try:
            admin.all(f'CREATE DATABASE "{name}"')
        finally:
            admin.all("SELECT pg_advisory_unlock(?)", (_WORKER_DB_LOCK,))
    try:
        served = named(POOLER_URL if path == "pooler" else POSTGRES_URL)
        yield Database(path, served, named(POSTGRES_URL))
    finally:
        with direct(server) as admin:
            admin.all(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(params=["sqlite", "postgres", "pooler"])
def db(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    with fresh(request.param, tmp_path) as made:
        yield made


@pytest.fixture
def restored(db: Database, tmp_path: Path) -> Iterator[Database]:
    """Another empty database on the same path, for the trial's backup."""
    if db.path != "sqlite":
        client_tools()  # before the trial begins
    home = tmp_path / "restored"
    home.mkdir()
    with fresh(db.path, home) as made:
        yield made


def client_tools() -> tuple[str, str]:
    """`pg_dump` and `pg_restore`. Without them CI fails and another machine skips the trial, as
    `tests/test_restore.py` does."""
    dump, restore = shutil.which("pg_dump"), shutil.which("pg_restore")
    if dump is None or restore is None:
        if os.environ.get("CI"):
            pytest.fail("CI runs the registry trial: pg_dump and pg_restore must be installed")
        pytest.skip("pg_dump and pg_restore are not installed")
    return dump, restore


def back_up(live: Database, into: Database, archive: Path) -> None:
    """The runbook's backup of a database in use, restored into an empty one (as
    `tests/test_restore.py`): SQLite's online backup, or `pg_dump` and `pg_restore`."""
    if live.path == "sqlite":
        with (
            closing(sqlite3.connect(live.target)) as src,
            closing(sqlite3.connect(into.target)) as to,
        ):
            src.backup(to)
        return
    dump, restore = client_tools()
    subprocess.run([dump, "--format=custom", f"--file={archive}", live.unpooled], check=True)
    subprocess.run([restore, "--no-owner", f"--dbname={into.unpooled}", str(archive)], check=True)


def test_databases_are_made_under_the_lock_every_worker_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An advisory lock is its database's alone, and a pytest-xdist worker's tests have a database
    of their own: one made from there is made under the lock of the one every worker shares."""
    held: list[int] = []

    class Watched(Direct):
        def all(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
            if sql.startswith("CREATE DATABASE"):
                locks = super().all(
                    "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
                    "WHERE l.locktype = 'advisory' AND l.granted AND l.pid = pg_backend_pid() "
                    "AND l.objid::bigint = ? AND d.datname = ?",
                    (_WORKER_DB_LOCK, urlsplit(_BASE_POSTGRES_URL).path.lstrip("/")),
                )
                held.append(locks[0][0])
            return super().all(sql, params)

    with fresh("postgres", tmp_path) as worker:
        monkeypatch.setattr(sys.modules[__name__], "POSTGRES_URL", worker.unpooled)
        monkeypatch.setattr(log_tables, "Direct", Watched)
        with fresh("postgres", tmp_path) as made:
            assert made.unpooled != worker.unpooled
    assert held == [1]


@pytest.mark.parametrize(
    ("ci", "outcome"), [("", pytest.skip.Exception), ("true", pytest.fail.Exception)]
)
def test_missing_client_tools_skip_here_and_fail_in_ci(
    ci: str, outcome: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", ci)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(outcome, match="pg_dump and pg_restore"):
        client_tools()


@contextmanager
def predecessor(tag: older.Installed, home: Path, db: Database) -> Iterator[older.OlderEngine]:
    """The tagged engine, told its database as its deployments are."""
    told = {"DATABASE_URL": db.target, "MENDARI_PREDECESSOR": tag.version}
    with older.older_engine(tag, home, told) as old:
        yield old


def with_registry(old: older.OlderEngine) -> None:
    """A registry of the release's beside its engine: one namespace, one chained event."""
    assert old.step("registry", create="synthetic").result is True


def verify_chains(db: Database, *, registry_events: int = 1) -> None:
    """The engine's chain and the registry's, whole, each with its events."""
    with AuditStore(db.target, read_only=True) as audit:
        assert audit.verify()["ok"]
    with RegistryStore(db.target, read_only=True) as hub:
        assert hub.verify()["ok"]
    after = older.snapshot(db.target)
    assert after.events > 0 and after.rows["hub_events"] == registry_events


def migrated(db: Database) -> older.Snapshot:
    """The named step, as a deployment takes it (over its direct URL behind a pooler): the
    engine's store migrates to this tree's mark, the registry's is current. What it left."""
    direct_url = db.unpooled if db.path == "pooler" else None
    states = migrate_database(db.target, migrate_url=direct_url)
    assert [(s.name, s.found, s.migrated) for s in states] == [
        ("mendari-engine", ENGINE_SCHEMA.version - 1, True),
        ("mendari-registry", REGISTRY_SCHEMA.version, False),
    ]
    after = older.snapshot(db.target)
    assert after.marks == {
        "mendari-engine": ENGINE_SCHEMA.mark,
        "mendari-registry": REGISTRY_SCHEMA.mark,
    }
    return after


def refused_cold(tag: older.Installed, home: Path, db: Database) -> None:
    """The release, started again on the migrated store, is refused it at its open: it answers
    nothing, and writes nothing."""
    before = older.snapshot(db.target)
    with predecessor(tag, home, db) as cold:
        with pytest.raises(AssertionError, match="exited") as stopped:
            cold.step("request", request=DECIDE.request())
        assert "made by a newer Mendari" in cold.stderr(), cold.stderr()
    assert "exited" in str(stopped.value)
    assert older.snapshot(db.target) == before


@contextmanager
def opened(tag: older.Installed, db: Database) -> Iterator[TestClient]:
    mini = tag.folder / "tests/fixtures/mini-agents/actions-mini"
    app = create_app(db_path=db.target, agents_paths=[mini])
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


def test_committed_keys_after_restart(tag: older.Installed, tmp_path: Path, db: Database) -> None:
    """Every kind of key the release committed replays here once the store has migrated, and a
    key this tree committed after it replays here too, with nothing written by a replay. The
    release, started again, is refused the store."""
    target = db.target
    with predecessor(tag, tmp_path, db) as old:
        with_registry(old)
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
        # A second key for a receipt already there commits that key alone.
        assert original.changed(older.snapshot(target)) == {"idempotency_keys": (3, 4)}
        hold = Call("stop", "/api/holds", {"agent_id": AGENT, "reason": "drill"})
        held = hold.send(old, 201)
        lift = Call("lift", f"/api/holds/{held['id']}")
        lift.send(old, 204)

    theirs = older.snapshot(target)
    assert theirs.marks["mendari-engine"] == older.LATEST.mark
    assert theirs.rows["decisions"] == theirs.rows["automation_holds"] == 1
    before = migrated(db)
    assert set(theirs.changed(before)) <= {"settings"}  # the mark, and nothing the release wrote
    with direct(target) as rows:
        assert rows.all(
            "SELECT result_kind, status FROM idempotency_keys "
            "WHERE state = 'committed' ORDER BY result_kind"
        ) == [
            ("decision", 200),
            ("hold", 201),
            ("lift", 204),
            ("receipt", 200),
            ("receipt", 200),
            ("start", 200),
        ]
    with opened(tag, db) as new:
        again = DECIDE.send(new, replay=True)
        for field in ("id", "outcome", "recommendation", "agent", "actions"):
            assert again[field] == decision[field]
        for call, original_body, status in (
            (start, started, 200),
            (receipt, recorded, 200),
            (another, recorded, 200),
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
    # A third key for that receipt, committed here, is the release's to replay.
    third = replace(receipt, key="same-receipt-here")
    with opened(tag, db) as new:
        assert third.send(new)["receipt_id"] == recorded["receipt_id"]
    after = older.snapshot(target)
    assert before.changed(after) == {"idempotency_keys": (6, 7)}
    refused_cold(tag, tmp_path / "again", db)
    with opened(tag, db) as new:
        for call in (another, third):
            assert call.send(new, replay=True)["receipt_id"] == recorded["receipt_id"]
        assert DECIDE.send(new, replay=True)["id"] == did
        assert third.send(new, replay=True)["receipt_id"] == recorded["receipt_id"]
    verify_chains(db)
    assert older.snapshot(target) == after


def test_an_action_s_judgment_and_an_outcome_replay_both_ways(
    tag: older.Installed, tmp_path: Path, db: Database
) -> None:
    """A key on an asked action keeps the judgment it was given, a hold's refusal included, for
    this tree once the store has migrated; and so does a key on an outcome. The release, started
    again, is refused the store."""
    target = db.target

    def judged(body: dict[str, Any]) -> tuple[Any, ...]:
        return body["id"], body["disposition"], body.get("reason")

    with predecessor(tag, tmp_path, db) as old:
        with_registry(old)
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
        assert judged(refused) == (proposed["id"], "blocked", "not_automated")
        outcome = Call(
            "outcome", f"/api/audit/{did}/outcome", {"final_label": "refill", "source": "ehr"}
        )
        assert outcome.send(old)["id"] == did
        theirs = older.snapshot(target)
        assert judged(stopped.send(old, replay=True)) == judged(refused)
        under_hold = judged(ask.send(old, replay=True))
        assert older.snapshot(target) == theirs
    theirs = migrated(db)
    fresh = replace(ask, key="fresh")
    with opened(tag, db) as new:
        assert judged(stopped.send(new, replay=True)) == judged(refused)
        assert judged(ask.send(new, replay=True)) == under_hold
        assert outcome.send(new, replay=True)["final_label"] == "refill"
        assert older.snapshot(target) == theirs
        # A cold first use by a new engine version records its deployment separately.
        assert new.get(BASE).status_code == 200
        warm = older.snapshot(target)
        assert judged(fresh.send(new)) == judged(refused)
        assert warm.changed(older.snapshot(target)) == {"idempotency_keys": (5, 6)}
        Call("lift", f"/api/holds/{held['id']}").send(new, 204)
    committed = older.snapshot(target)
    with direct(target) as rows:
        assert (
            rows.all(
                "SELECT result_kind FROM idempotency_keys WHERE result_kind LIKE ?", ("action/%",)
            ).count(("action/1/blocked/not_automated/offline",))
            == 2
        )
    refused_cold(tag, tmp_path / "again", db)
    with opened(tag, db) as new:
        for call in (stopped, fresh):
            again = call.send(new, replay=True)
            assert judged(again) == judged(refused) and "release" not in again
        assert outcome.send(new, replay=True)["final_label"] == "refill"
    verify_chains(db)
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


def recycle(target: str, first: KeyRow) -> None:
    """Model expiry of the whole retention period, so that the next request reserves generation
    zero again. Purge and reserve are real statements."""
    with direct(target) as rows:
        rows.all(
            "UPDATE idempotency_keys SET lease_until=0, expires_at=0 WHERE claim=?",
            (first.claim,),
        )
    with AuditStore(target) as store:
        assert store.idempotency.purge() == 1


def test_killed_predecessor_leaves_one_live_reservation_for_takeover(
    tag: older.Installed, tmp_path: Path, db: Database
) -> None:
    target = db.target
    with predecessor(tag, tmp_path, db) as old:
        with_registry(old)
        first = pause(old, target)
        old.process.kill()  # no stack unwinding or middleware cleanup
        old.process.wait(timeout=older.GRACE_SECONDS)
    # The named step migrates the store under the reservation it left, which stays live.
    before = migrated(db)
    for _ in range(2):  # even a second cold open must respect the same live lease
        with opened(tag, db) as new:
            held = new.request(**DECIDE.request())
            assert held.status_code == 409 and held.json()["error"] == "KeyConflict"
            assert int(held.headers["Retry-After"]) > 0
            assert "Idempotent-Replayed" not in held.headers
        assert older.snapshot(target) == before
    # Advance only the lease, leaving the original request, lifetime and owner intact.
    with direct(target) as rows:
        rows.all("UPDATE idempotency_keys SET lease_until=0 WHERE claim=?", (first.claim,))
    with opened(tag, db) as restarted:
        assert DECIDE.send(restarted)["id"] == first.ids[0]
    after = older.snapshot(target)
    assert after.rows["decisions"] == after.rows["idempotency_keys"] == 1
    with direct(target) as rows:
        assert rows.all("SELECT decision_id FROM audit_events WHERE event='decision.created'") == [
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
    with opened(tag, db) as restarted:
        assert DECIDE.send(restarted, replay=True)["id"] == first.ids[0]
    verify_chains(db)
    assert older.snapshot(target) == after
    refused_cold(tag, tmp_path / "again", db)


def test_a_paused_predecessor_releases_nothing_of_a_reused_generation(
    tag: older.Installed, tmp_path: Path, db: Database
) -> None:
    """Hold the exact request fixed so only ownership and the reserved id distinguish it: the
    named step migrates the store under the release's paused request, whose reservation then
    expires and is taken again at the same generation; the paused request, fenced, unwinds while
    this tree's is live, and lets go of nothing."""
    target = db.target
    with predecessor(tag, tmp_path, db) as old:
        with_registry(old)
        first = pause(old, target)
        migrated(db)
        recycle(target, first)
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
            # The old middleware handles a busy record by releasing its claim, which is gone.
            reply = old.step("busy")
            assert reply.ok and reply.result[0] == 503, reply
            assert older.snapshot(target) == before

        with opened(tag, db) as new, failpoints.install({"decision.record.before": overlap}):
            decision = DECIDE.send(new)
        (reservation,) = attempts
        assert decision["id"] == reservation.ids[0]
        after = older.snapshot(target)
        assert after.rows["decisions"] == after.rows["idempotency_keys"] == 1
        assert DECIDE.send(old, replay=True)["id"] == decision["id"]
    with AuditStore(target, read_only=True) as reader:
        kept = reader.idempotency.look_up(OPEN, HASH)
    assert kept and kept == replace(
        reservation, state="committed", status=200, lease_until=kept.lease_until, now=kept.now
    )
    verify_chains(db)
    assert older.snapshot(target) == after


@pytest.mark.parametrize("db", ["postgres", "pooler"], indirect=True)
def test_a_cut_commit_is_looked_up_and_a_paused_predecessor_releases_nothing(
    tag: older.Installed, tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The candidate's reply is lost after the server committed its keyed decision. SQLite has no
    such reply to lose: its `COMMIT` is a call in the process."""
    target = db.target
    outcomes: list[str | None] = []
    look_up = PostgresBackend.outcome

    def observed(self: PostgresBackend, xid: str, pid: int) -> Any:
        outcomes.append(look_up(self, xid, pid))
        return outcomes[-1]

    monkeypatch.setattr(PostgresBackend, "outcome", observed)
    with predecessor(tag, tmp_path, db) as old:
        with_registry(old)
        first = pause(old, target)
        migrated(db)
        recycle(target, first)
        attempts: list[KeyRow] = []
        pids: list[int] = []
        lose = cut(completed=True, url=target, pids=pids)

        def reserved(name: str, context: Any) -> None:
            current = claimed("decision")
            assert current and not attempts
            row = current.keys.look_up(OPEN, HASH)
            assert row and row.live and row.generation == first.generation
            assert row.claim != first.claim and row.ids != first.ids
            attempts.append(row)

        def sent(name: str, context: Any) -> None:
            if attempts and not pids:  # the decision's own commit, the first after its reservation
                lose(name, context)

        points = {"decision.record.before": reserved, "db.commit.sent": sent}
        with opened(tag, db) as new:
            with failpoints.install(points):
                decision = DECIDE.send(new)
            (reservation,) = attempts
            assert len(pids) == 1 and outcomes == ["committed"]
            assert decision["id"] == reservation.ids[0]
            settled = older.snapshot(target)
            assert settled.rows["decisions"] == settled.rows["idempotency_keys"] == 1
            # The old request, paused since before the newer reservation, now unwinds.
            reply = old.step("busy")
            assert reply.ok and reply.result[0] == 503, reply
            assert older.snapshot(target) == settled
            assert DECIDE.send(new, replay=True)["id"] == decision["id"]
        assert DECIDE.send(old, replay=True)["id"] == decision["id"]
    with AuditStore(target, read_only=True) as reader:
        kept = reader.idempotency.look_up(OPEN, HASH)
    assert kept and kept == replace(
        reservation, state="committed", status=200, lease_until=kept.lease_until, now=kept.now
    )
    with direct(target) as rows:
        assert rows.all("SELECT decision_id FROM audit_events WHERE event='decision.created'") == [
            reservation.ids
        ]
    verify_chains(db)
    assert older.snapshot(target) == settled


def test_both_stores_are_shared_and_a_backup_of_them_is_the_release_s_too(
    tag: older.Installed,
    tmp_path: Path,
    db: Database,
    restored: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two independent stores the release made, mounted by this tree on the same synthetic
    database. The engine's store is due, and the backup taken before the named step is the way
    back: restored elsewhere, it serves the release as it was when it was taken. After the step
    the registry is shared still, and the release's engine, running or started again, writes
    nothing."""
    target = db.target
    # As a deployment behind a pooler migrates: over its direct URL, the served one compared.
    direct_url = db.unpooled if db.path == "pooler" else None
    check = partial(migrate_database, target, migrate_url=direct_url, check=True)
    ready = "/api/health/ready"
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    with predecessor(tag, tmp_path, db) as old:
        with_registry(old)
        did = DECIDE.send(old)["id"]
        original = older.snapshot(target)
        assert original.marks == {
            "mendari-engine": older.LATEST.mark,
            "mendari-registry": REGISTRY_SCHEMA.mark,
        }
        assert original.rows["hub_events"] == 1 and original.rows["hub_idempotency"] == 0
        assert [s.due for s in check()] == [True, False]
        back_up(db, restored, tmp_path / "trial.dump")
        assert older.snapshot(restored.target) == original
        assert older.snapshot(target) == original
        moved = migrated(db)
        assert [s.due for s in check()] == [False, False]
        with opened(tag, db) as new:
            probe = new.get(ready)
            assert probe.status_code == 200 and probe.json()["checks"]["registry"] == "ok"
            assert DECIDE.send(new, replay=True)["id"] == did
        assert older.snapshot(target) == moved
        # The release's registry goes on writing; its engine is fenced; this tree's registry too.
        assert old.step("registry", create="beside").result is True
        hold = Call("later", "/api/holds", {"agent_id": AGENT, "reason": "after backup"})
        held = old.step("request", request=hold.request())
        assert held.ok and held.result[0] == 503, held
        with RegistryStore(target) as hub:
            hub.create_namespace("here", "community", "Synthetic")
    live = older.snapshot(target)
    assert live.rows["hub_events"] == 3 and live.rows["idempotency_keys"] == 1
    # Only the registry's tables were written after the step: nothing of the release's engine.
    assert moved.changed(live) and all(name.startswith("hub_") for name in moved.changed(live))
    refused_cold(tag, tmp_path / "again", db)
    assert older.snapshot(target) == live
    verify_chains(db, registry_events=3)
    with predecessor(tag, tmp_path / "rollback", restored) as rollback:
        assert rollback.step("registry").result is True
        assert DECIDE.send(rollback, replay=True)["id"] == did
    assert older.snapshot(restored.target) == original and original.rows["automation_holds"] == 0
