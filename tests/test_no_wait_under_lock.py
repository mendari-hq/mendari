# SPDX-License-Identifier: Apache-2.0
"""Invariant W (notes/plans/e3-completion.md, section 2.7; ADR-0038): once the chain's lock is
granted, no statement of the session waits for a lock that a session without the chain's lock
holds. Each table the inventory (`tests/test_lock_tables.py`) lists as written both ways has its
case here, on Postgres, synchronized on the server's own word (`pg_locks`,
`pg_blocking_pids`) and on a process stopped where its write was sent, never on a sleep:

- **(d), sent with its COMMIT.** A process writing the table outside the lock is stopped
  (`SIGSTOP`) at the fail point after its write left: `usage_ledger` through `add_usage` (an
  unrecorded decision's calls, D3) and through a job's slice (`_keep`, batch 3b), `store_files`
  through a version's files kept before the lock and `hub_archives` through a publish's archive
  kept before the registry's lock, and
  `idempotency_keys` through a request's reservation of its key (batch 4). The server
  commits the write without the stopped client, and organization B's chained write and A's next
  decision's record finish within one statement's bound. Before batch 3, `add_usage` sent its
  `COMMIT` in a round trip of its own: the stopped process held A's row uncommitted, and A's
  record waited under the chain's lock for the lock's bound, with B's write behind it (seen
  failing on 6b326afe, the batch's base: the child run on that tree's source).
- **(b), locked `NOWAIT` in the opening** (section 2.5): a row another transaction holds ends
  the session at once (`StoreBusy("row")`), never after the lock's bound, and another
  organization's chained write runs as it does with nothing held: a job's row (`store_jobs`),
  which its report locks (batch 5), a SMART session's (`smart_sessions`), which the break-glass
  locks, and a client's access token (`oauth_tokens`), which a revocation locks (batch 4); and
  the log's tables (`log_*`), whose own lock an integrator's turn holds and `mendari log
  reopen` tries (ADR-0039), refused at once with a `MendariError`.
- **Outside the lock, waited for** (release N+1, batch 3b; N+2, batch 3c): a job's slice, an
  upload's part and an upload's start (the stale uploads' parts) are unchained transactions
  that lock their rows and wait for them, holding no lock of the chain's, while another
  organization's chained write runs as with nothing held.

A table listed `known` in the inventory waits for the batch it names (4), and has no case yet.
"""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import Agent, AuditStore, Decision
from mendari.core import tenancy
from mendari.core.agent_store import AgentStore
from mendari.core.db import Delete, Insert, Read, _alone_keys
from mendari.core.decision import DecisionResult
from mendari.core.idempotency import Claim, KeyRaced, KeyScope, claiming
from mendari.core.phi import key_id
from mendari.core.registry import resolve_agent
from mendari.errors import MendariError, StoreBusy
from mendari.hub import archive
from mendari.hub.registry import RegistryStore
from mendari.providers.base import Metered
from tests.conftest import ROOT, postgres_target
from tests.support.timing import time_bound
from tests.test_bounds import waiting_behind
from tests.test_job_steps import Counted, refused_once
from tests.test_lock_tables import BOTH_WAYS
from tests.test_record_write import TEXT, message
from tests.test_rotation import NEW, OLD, keep_inputs, ring
from tests.test_store_jobs import _author, _copy, _dataset, _job, _run
from tests.test_store_uploads import ORG_A as JOB_ORG
from tests.test_store_uploads import Store, store_world
from tests.test_unchained_sites import a_claimed_job

pytestmark = pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="SIGSTOP stops a process")

# The source a stopped writer runs: this tree's. The look on the batch's base ran it on that
# tree's `src` (the module's docstring).
CHILD_SRC = ROOT / "src"
WRITER = ROOT / "tests" / "support" / "stopped_writer.py"
# The lock's bound in these tests: what a session waits where W is broken, and no other waits it
# here. Under a statement's own bound (30 s), so that it is the lock's that ends the wait.
LOCK_WAIT_S = 20
# What ends within this did not sit that wait out: half of it, which a statement, its round trip
# and its chained write do not reach on a loaded machine (they take milliseconds).
STATEMENT_S = time_bound(LOCK_WAIT_S / 2)
# The bound where a test does sit the wait out.
SHORT_LOCK_S = 1
ORG_A, ORG_B = "org-a", "org-b"
CALLS = Metered(calls=1, priced=1, input_tokens=7, output_tokens=3, cost_usd=0.0013)

# Each table the inventory lists as written both ways, and the test that holds W for it.
CASES = {
    "usage_ledger": "test_a_stopped_unrecorded_decisions_usage_holds_no_row_a_record_waits_for",
    "store_files": "test_a_write_stopped_after_its_commit_left_holds_nothing_under_the_lock",
    "hub_archives": "test_a_write_stopped_after_its_commit_left_holds_nothing_under_the_lock",
    "idempotency_keys": "test_a_stopped_reservation_holds_no_key_row_a_keyed_write_waits_for",
    "idempotency_parts": "test_a_stopped_hook_reservation_holds_no_child_a_decision_waits_for",
    "hub_idempotency": "test_a_stopped_registry_sweep_holds_no_key_a_writer_waits_for",
    "smart_sessions": "test_a_held_session_row_refuses_the_break_glass_at_once",
    "oauth_tokens": "test_a_held_token_refuses_its_client_s_revocation_at_once",
    "users": "test_a_stopped_sign_in_holds_no_person_a_write_under_the_lock_waits_for",
    "settings": "test_a_stopped_open_holds_no_mark_a_write_under_the_lock_waits_for",
    "store_jobs": "test_a_jobs_held_row_refuses_its_report_at_once_and_b_writes_as_ever",
    "hub_site_nonces": "test_a_stopped_forgetting_of_nonces_holds_no_key_a_spent_nonce_waits_for",
    **dict.fromkeys(
        ("log_leaves", "log_tiles", "log_heads", "log_walked"),
        "test_a_turn_holding_the_log_refuses_a_reopening_at_once",
    ),
}


@contextmanager
def stopped_writer(target: str, table: str, data: bytes = b"") -> Iterator[subprocess.Popen[str]]:
    """A process that writes `table` outside the lock (`tests/support/stopped_writer.py`, on
    `CHILD_SRC`), stopped (`SIGSTOP`) at the fail point after its write's statement left
    (`db.statement.after`: a statement of its own) or after its write and its `COMMIT` left
    together (`db.commit.sent`). Ended and reaped after."""
    # What it holds it holds for the whole of a wait: the server's bound on an idle transaction
    # (15 s) would free it sooner.
    env = {
        **os.environ,
        "MENDARI_DB_LOCK_WAIT_S": str(LOCK_WAIT_S),
        "MENDARI_DB_IDLE_S": str(LOCK_WAIT_S * 3),
    }
    child = subprocess.Popen(
        # -P: its own folder is not put on its path, where a module would shadow a library's.
        [sys.executable, "-P", str(WRITER), str(CHILD_SRC), target, table, data.hex()],
        stdout=subprocess.PIPE,
        env=env,
        text=True,
    )
    try:
        assert child.stdout is not None
        line = child.stdout.readline().strip()
        assert line == "stopping", (line, child.poll())
        yield child
    finally:
        if child.poll() is None:
            os.kill(child.pid, signal.SIGCONT)
            child.kill()
        child.wait(10)
        if child.stdout is not None:
            child.stdout.close()


def timed(work: Callable[[], Any]) -> float:
    started = time.monotonic()
    work()
    return time.monotonic() - started


def b_writes(store: AuditStore) -> float:
    """Organization B's chained write, timed."""
    return timed(
        lambda: store.hold_automation(
            org=ORG_B, agent_id=None, agent_digest=None, reason="b's own", set_by="t"
        )
    )


@pytest.fixture
def pg_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", str(LOCK_WAIT_S))
    with postgres_target() as url:
        yield url


@pytest.fixture(scope="module")
def made(triage_agent: Agent) -> DecisionResult:
    return Decision(triage_agent)(message(TEXT))


def test_every_table_written_both_ways_has_its_case() -> None:
    """Since batch 4, W holds for every table written both ways: none is `known` any more, and
    each has the case that shows it."""
    assert not [table for table, (how, _, _) in BOTH_WAYS.items() if how == "known"]
    assert set(BOTH_WAYS) == set(CASES)
    assert all(BOTH_WAYS[table][0] in ("a", "b", "d") for table in CASES)
    assert all(name in globals() for name in CASES.values())


def test_a_stopped_unrecorded_decisions_usage_holds_no_row_a_record_waits_for(
    pg_url: str, made: DecisionResult
) -> None:
    """D3: an unrecorded decision's calls (`add_usage`, A's row of today's ledger for the
    `agent` provider type and `decision`) written by a process stopped as soon as its write
    left. A's next decision, which upserts that row under the chain's lock, and B's chained
    write each finish within a statement's bound, not the lock's; the row holds both counts."""
    with AuditStore(pg_url) as store:
        store.hold_automation(org=ORG_B, agent_id=None, agent_digest=None, reason="o", set_by="t")
        with stopped_writer(pg_url, "usage_ledger") as child:
            assert waiting_behind(pg_url, child.pid) == 0
            result = replace(made, usage={"agent": CALLS})
            with tenancy.acting_for(ORG_A):
                took = timed(lambda: store.record(result, message(TEXT)))
            assert took < STATEMENT_S, took
            assert b_writes(store) < STATEMENT_S
        (row,) = [r for r in store.usage_ledger(ORG_A) if r["provider_type"] == "agent"]
        assert row["calls"] == 2 and row["purpose"] == "decision", row
        assert store.verify()["ok"] is True


def test_a_stopped_slices_usage_holds_no_row_a_report_waits_for(pg_url: str) -> None:
    """Section 2.7, item 3, (d) for `_keep` (release N+1, batch 3b): a job's slice keeps its
    cases and upserts A's row of today's ledger for the `agent` provider type and `evaluation`,
    outside the chain's lock, in its last round trip with its `COMMIT`, by a process stopped as
    soon as that left. A's evaluation report, which upserts that row under the chain's lock
    (`save_report`, `eval.recorded`), and B's chained write each finish within a statement's
    bound, not the lock's; the row holds both counts, and the slice was kept. Seen failing with
    `_keep`'s usage sent in a round trip of its own before its `COMMIT` (the stopped process then
    holds the row uncommitted, and the report waits under the chain's lock for its bound)."""
    with AuditStore(pg_url) as store:
        store.hold_automation(org=ORG_B, agent_id=None, agent_digest=None, reason="o", set_by="t")
        job = a_claimed_job(store, "c", org=ORG_A)
        with stopped_writer(pg_url, "job_keep", job.encode()) as child:
            assert waiting_behind(pg_url, child.pid) == 0
            run = {"id": "r-stopped", "created_at": "2026-10-01T00:00:00+00:00"}
            agent, dataset = {"id": "mendari-test/triage"}, {"name": "local"}
            report = {"run": run, "agent": agent, "dataset": dataset}
            with tenancy.acting_for(ORG_A):
                took = timed(lambda: store.save_report(report, usage={"agent": CALLS}))
            assert took < STATEMENT_S, took
            assert b_writes(store) < STATEMENT_S
        (row,) = [r for r in store.usage_ledger(ORG_A) if r["provider_type"] == "agent"]
        assert row["calls"] == 2 and row["purpose"] == "evaluation", row
        with store._db.session(exclusive=False) as db:
            kept = db.one("SELECT done, claim FROM store_jobs WHERE id = ?", (job,))
        assert kept is not None and (kept["done"], kept["claim"]) == (1, None), kept
        assert store.verify()["ok"] is True


@pytest.mark.parametrize("table", ["store_files", "hub_archives"])
def test_a_write_stopped_after_its_commit_left_holds_nothing_under_the_lock(
    pg_url: str, table: str
) -> None:
    """Section 2.6's bytes before the lock, under (d): a file or an archive kept outside the
    lock by a process stopped once its insert and its `COMMIT` left together. The server
    committed it without the client, and the deletes under the lock that order against it (an
    orphan's purge, `purge_archives`) run within a statement's bound, as does B's chained
    write; the removed blob is the stopped process's own."""
    data = b"synthetic bytes kept before the lock"
    if table == "hub_archives":  # an archive, as a publish keeps one once it has verified it
        data = archive.build(resolve_agent("mendari-test/triage"), Ed25519PrivateKey.generate())
    sha = hashlib.sha256(data).hexdigest()
    if table == "store_files":
        audit = AuditStore(pg_url)
        purge: Callable[[], Any] = lambda: AgentStore(audit).purge(orphans=True)  # noqa: E731
        registry = None
    else:
        audit = AuditStore(pg_url)
        registry = RegistryStore(pg_url)
        purge = lambda: registry.purge_archives()  # noqa: E731
    key = "sha256" if table == "store_files" else "archive_sha256"
    try:
        with stopped_writer(pg_url, table, data) as child:
            assert waiting_behind(pg_url, child.pid) == 0
            with psycopg.connect(pg_url, autocommit=True) as connection:
                # The writer stopped once its bytes left: the server may still be at its commit.
                until = time.monotonic() + STATEMENT_S
                while True:
                    row = connection.execute(
                        f"SELECT count(*) FROM {table} WHERE {key} = %s", (sha,)
                    ).fetchone()
                    if row == (1,) or time.monotonic() >= until:
                        break
                    time.sleep(0.01)
            assert row == (1,)  # committed by the server, its client stopped
            assert timed(purge) < STATEMENT_S
            assert b_writes(audit) < STATEMENT_S
        with psycopg.connect(pg_url, autocommit=True) as connection:
            row = connection.execute(
                f"SELECT count(*) FROM {table} WHERE {key} = %s", (sha,)
            ).fetchone()
        assert row == (0,)  # named by no version: removed
    finally:
        audit.close()
        if registry is not None:
            registry.close()


def test_a_stopped_forgetting_of_nonces_holds_no_key_a_spent_nonce_waits_for(pg_url: str) -> None:
    """Batch 6, W's (d) for a site record's nonces: the old ones forgotten outside the
    registry's lock (`_forget_nonces`) by a process stopped once its keyed delete and its
    `COMMIT` left together. The server committed the delete without the client: a session
    under the lock that spends the same key (as `accept_submission`, `request_ticket` and
    `withdraw_ticket` insert a nonce in their one write) finishes within a statement's bound,
    never the lock's, and B's chained write runs as ever."""
    old = "2026-01-01T00:00:00.000Z"
    with psycopg.connect(pg_url, autocommit=True) as connection:
        RegistryStore(pg_url).close()  # the registry's tables
        connection.execute(
            "INSERT INTO hub_site_nonces (site, nonce, created_at) VALUES (%s, %s, %s)",
            ("site-1", "n" * 32, old),
        )
    with AuditStore(pg_url) as audit, RegistryStore(pg_url) as registry:
        audit.hold_automation(org=ORG_B, agent_id=None, agent_digest=None, reason="o", set_by="t")
        with stopped_writer(pg_url, "hub_site_nonces") as child:
            assert waiting_behind(pg_url, child.pid) == 0

            def spent() -> None:
                now = "2026-12-09T09:00:00.000Z"
                with registry._db.session(exclusive=True, reads=[Read("SELECT 1 AS one")]) as db:
                    columns = ("site", "nonce", "created_at")
                    insert = Insert("hub_site_nonces", columns, (("site-1", "n" * 32, now),))
                    db.commit_with([insert], "")

            assert timed(spent) < STATEMENT_S
            assert b_writes(audit) < STATEMENT_S
        with psycopg.connect(pg_url, autocommit=True) as connection:
            rows = connection.execute("SELECT created_at FROM hub_site_nonces").fetchall()
        assert rows == [("2026-12-09T09:00:00.000Z",)]  # the old one forgotten, the new kept
        assert registry.verify()["ok"] is True


def test_a_forgetting_of_nonces_stopped_after_its_opening_holds_no_row_a_delete_waits_for(
    pg_url: str,
) -> None:
    """Batch 6, W's (d) for a site record's nonces, the other place a forgetting process stops:
    once its opening read the old keys, before its delete left. The opening locks no row (its
    delete takes them `SKIP LOCKED` in the one statement sent with its `COMMIT`), so a session
    under the registry's lock that deletes the same old nonce, as 0.4.1's site record does in
    its session, finishes within a statement's bound, never the lock's, and B's chained write
    runs as ever (seen failing with the opening's `FOR UPDATE SKIP LOCKED`: the delete under
    the lock waited for the stopped process)."""
    old = "2026-01-01T00:00:00.000Z"
    with psycopg.connect(pg_url, autocommit=True) as connection:
        RegistryStore(pg_url).close()  # the registry's tables
        connection.execute(
            "INSERT INTO hub_site_nonces (site, nonce, created_at) VALUES (%s, %s, %s)",
            ("site-1", "n" * 32, old),
        )
    with AuditStore(pg_url) as audit, RegistryStore(pg_url) as registry:
        audit.hold_automation(org=ORG_B, agent_id=None, agent_digest=None, reason="o", set_by="t")
        with stopped_writer(pg_url, "hub_site_nonces_opened") as child:
            assert waiting_behind(pg_url, child.pid) == 0

            def forgotten_under_the_lock() -> None:
                with registry._db.session(exclusive=True, reads=[Read("SELECT 1 AS one")]) as db:
                    gone = Delete(
                        "hub_site_nonces",
                        where="created_at < ?",
                        where_params=(old + "1",),
                        expected=1,
                    )
                    db.commit_with([gone], "")

            assert timed(forgotten_under_the_lock) < STATEMENT_S
            assert b_writes(audit) < STATEMENT_S
        with psycopg.connect(pg_url, autocommit=True) as connection:
            rows = connection.execute("SELECT created_at FROM hub_site_nonces").fetchall()
        assert rows == []
        assert registry.verify()["ok"] is True


def test_a_stopped_registry_sweep_holds_no_key_a_writer_waits_for(pg_url: str) -> None:
    """The registry sweep's delete and COMMIT left together. A keyed site writer
    can reuse the expired key even if the sweeping process never reads its answer."""
    scope = KeyScope(ORG_A, "principal-a")
    with RegistryStore(pg_url) as registry:
        key = Claim(
            keys=registry.idempotency,
            scope=scope,
            key_hash="a" * 64,
            fingerprint="b" * 64,
            route="POST /api/registry/sites",
            result_kind="registry.register_site",
            in_write=True,
            status=201,
        )
        with claiming(key):
            registry.register_site(org=ORG_A, name="Before", by=scope.principal, most=5)
        with psycopg.connect(pg_url, autocommit=True) as connection:
            connection.execute("UPDATE hub_idempotency SET expires_at = 0")
        with stopped_writer(pg_url, "hub_idempotency") as child:
            assert waiting_behind(pg_url, child.pid) == 0
            again = replace(key, committed=False, answered_ids=None)
            with claiming(again):
                took = timed(
                    lambda: registry.register_site(
                        org=ORG_A, name="After", by=scope.principal, most=5
                    )
                )
            assert took < STATEMENT_S and again.committed, took
            assert (
                timed(lambda: registry.register_site(org=ORG_B, name="Other", by="test"))
                < STATEMENT_S
            )
        assert len(registry.sites(org=ORG_A)) == 2
        assert registry.verify()["ok"]


def test_a_stopped_hook_reservation_holds_no_child_a_decision_waits_for(
    pg_url: str,
    made: DecisionResult,
) -> None:
    """The key and all ordinals travel with COMMIT even if the caller stops reading."""
    scope = KeyScope(ORG_A, "principal-a")
    with AuditStore(pg_url) as store, stopped_writer(pg_url, "idempotency_parts") as child:
        assert waiting_behind(pg_url, child.pid) == 0
        keys = store.idempotency
        row = keys.look_up(scope, "k" * 64)
        assert row and len(row.uncommitted_parts()) == 2
        claim = Claim(
            keys,
            scope,
            row.key_hash,
            row.fingerprint,
            row.route,
            "decision",
            generation=row.generation,
            owner=row.claim,
            bound=row,
            ids=(row.ids[0],),
            parts=row.uncommitted_parts(),
        )
        with tenancy.acting_for(ORG_A), claiming(claim):
            assert (
                timed(lambda: store.record(replace(made, id=row.ids[0]), message(TEXT)))
                < STATEMENT_S
            )
        current = keys.look_up(scope, row.key_hash)
        assert current and current.live and current.uncommitted_parts() == {1: row.ids[1]}
        assert b_writes(store) < STATEMENT_S and store.verify()["ok"]


def test_a_stopped_reservation_holds_no_key_row_a_keyed_write_waits_for(pg_url: str) -> None:
    """Batch 4, W's (d) for the keys: a request's reservation of its key (`reserve`, outside
    the lock) by a process stopped once its insert and its `COMMIT` left together. The server
    committed the row without the client: a keyed hold with the same key, whose one chained
    write reserves the key under the lock (its guard, `reservation`), meets the committed row
    and is raced within a statement's bound, never the lock's; B's chained write runs as ever.
    Before the batch, the reservation's `COMMIT` went in a round trip of its own: the stopped
    process held the row's uncommitted insert, and the keyed write waited under the chain's
    lock for it."""
    scope = KeyScope(ORG_A, "principal-a")
    with AuditStore(pg_url) as store:
        store.hold_automation(org=ORG_B, agent_id=None, agent_digest=None, reason="o", set_by="t")
        with stopped_writer(pg_url, "idempotency_keys") as child:
            assert waiting_behind(pg_url, child.pid) == 0
            claim = Claim(
                keys=store.idempotency,
                scope=scope,
                key_hash="k" * 64,
                fingerprint="f" * 64,
                route="POST /api/holds",
                result_kind="hold",
                in_write=True,
            )

            def keyed() -> None:
                with claiming(claim), pytest.raises(KeyRaced):
                    store.hold_automation(
                        org=ORG_A, agent_id=None, agent_digest=None, reason="k", set_by="t"
                    )

            assert timed(keyed) < STATEMENT_S
            assert b_writes(store) < STATEMENT_S
        found = store.idempotency.look_up(scope, "k" * 64)
        assert found is not None and found.state == "reserved", found
        assert store.verify()["ok"] is True


# -- (b): row locks, `NOWAIT` under the chain's lock, waited for outside it -----------------------


@contextmanager
def held_row(url: str, sql: str, params: tuple[Any, ...]) -> Iterator[int]:
    """A row locked `FOR UPDATE` by a transaction outside the chain's lock, held open for the
    block; its backend's id."""
    with psycopg.connect(url) as connection:
        connection.execute(sql + " FOR UPDATE", params).fetchall()
        pid = connection.info.backend_pid
        yield pid
        connection.rollback()


def refused_at_once(work: Callable[[], Any]) -> float:
    started = time.monotonic()
    with pytest.raises(StoreBusy) as busy:
        work()
    took = time.monotonic() - started
    assert busy.value.wait == "row", busy.value.wait
    return took


def waits_behind(url: str, pid: int, work: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    """`work` started on a thread of its own, once the server says it waits for the lock `pid`
    holds (`pg_blocking_pids`): its thread, and what it returned or raised, once it ends."""
    ended: list[Any] = []

    def run() -> None:
        try:
            ended.append(work())
        except Exception as error:
            ended.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + LOCK_WAIT_S
    while waiting_behind(url, pid) == 0:
        assert time.monotonic() < deadline and thread.is_alive(), ended
        time.sleep(0.01)
    return thread, ended


def test_an_uploads_held_row_makes_its_part_wait_outside_the_lock_and_b_writes_as_ever(
    pg_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`add_part` is an unchained transaction (release N+1, batch 3b): it locks its upload's row
    in its opening and, holding no lock of the chain's, waits for it. Held outside, the part
    waits behind the holder while B's chained write runs as with nothing held; let go, the part
    is kept. Held past the lock's bound, the part is refused then (`StoreBusy("row")`)."""
    data = b"part"
    held = "SELECT id FROM store_uploads WHERE id = %s"
    with AuditStore(pg_url) as audit:
        store = AgentStore(audit)
        upload = store.begin_upload(
            ORG_A, by="user:a", size=len(data), sha256=hashlib.sha256(data).hexdigest()
        )["upload"]
        with held_row(pg_url, held, (upload,)) as pid:
            thread, ended = waits_behind(
                pg_url, pid, lambda: store.add_part(ORG_A, upload, 0, data)
            )
            assert b_writes(audit) < STATEMENT_S
            assert not ended  # still waiting for the row
        thread.join(LOCK_WAIT_S)
        (kept,) = ended
        assert isinstance(kept, dict) and kept["received"] == len(data), kept
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", str(SHORT_LOCK_S))
    with AuditStore(pg_url) as audit, held_row(pg_url, held, (upload,)):
        started = time.monotonic()
        with pytest.raises(StoreBusy) as busy:
            AgentStore(audit).add_part(ORG_A, upload, 0, data)
        took = time.monotonic() - started
    assert busy.value.wait == "row", busy.value.wait
    assert took >= SHORT_LOCK_S * 0.9, took  # waited for the lock's bound, then refused


def test_a_stale_uploads_held_rows_are_passed_over_or_waited_for_outside_the_lock(
    pg_url: str,
) -> None:
    """`begin_upload` leaves the chain's lock in the release after 0.4.1 (batch 3c, N+2): an
    unchained transaction alone with the organization's name, which removes the uploads left a
    day with their parts. The uploads are locked `SKIP LOCKED` in its opening: one another
    transaction holds (a client still sending parts to it, whose unchained `add_part` holds the
    row) is passed over, so the new upload begins at once and the stale one is left for a later
    call. A part held on its own (no writer holds a part without its upload, so only an outside
    session) is waited for, holding no lock of the chain's, while B's chained write runs as with
    nothing held; let go, the upload begins and the stale one goes with its parts. Neither table
    is written under the chain's lock any more (`tests/test_lock_tables.py`'s `BOTH_WAYS`)."""
    old = "2000-01-01T00:00:00+00:00"
    with AuditStore(pg_url) as audit:
        store = AgentStore(audit)
        stale = store.begin_upload(ORG_A, by="user:a", size=4, sha256="a" * 64)["upload"]
        store.add_part(ORG_A, stale, 0, b"part")
        with psycopg.connect(pg_url, autocommit=True) as connection:
            connection.execute(
                "UPDATE store_uploads SET created_at = %s WHERE id = %s", (old, stale)
            )

        def begin() -> Any:
            return store.begin_upload(ORG_B, by="user:b", size=4, sha256="b" * 64)

        def left() -> Any:
            with psycopg.connect(pg_url, autocommit=True) as connection:
                return connection.execute(
                    "SELECT (SELECT count(*) FROM store_uploads WHERE id = %s) + "
                    "(SELECT count(*) FROM store_upload_parts WHERE upload_id = %s)",
                    (stale, stale),
                ).fetchone()

        with held_row(pg_url, "SELECT id FROM store_uploads WHERE id = %s", (stale,)) as pid:
            started = time.monotonic()
            begun = begin()
            took = time.monotonic() - started
            assert begun["upload"] != stale
            assert took < min(STATEMENT_S, LOCK_WAIT_S), took
            assert waiting_behind(pg_url, pid) == 0
            assert b_writes(audit) < STATEMENT_S
        assert left() == (2,), "a held stale upload is passed over, not removed"
        with held_row(
            pg_url, "SELECT n FROM store_upload_parts WHERE upload_id = %s", (stale,)
        ) as pid:
            thread, ended = waits_behind(pg_url, pid, begin)
            assert b_writes(audit) < STATEMENT_S
            assert not ended  # still waiting for the part, outside the chain's lock
        thread.join(LOCK_WAIT_S * 4)
        (begun,) = ended
        assert isinstance(begun, dict) and begun["upload"] != stale, begun
        assert left() == (0,), left()


def test_a_held_session_row_refuses_the_break_glass_at_once(pg_url: str) -> None:
    """Batch 4, (b): `end_sessions` locks its kinds' rows in its opening `NOWAIT`. A session's
    row held by a transaction outside (a sign-in replacing it) refuses the break-glass at once,
    never after the lock's bound, and B's chained write runs as with nothing held; let go, the
    kind's rows are deleted and the event chained."""
    with AuditStore(pg_url) as store:
        store.smart_put("k1", "session", {"n": 1}, 2**31 - 1)
        store.smart_put("k2", "session", {"n": 2}, 2**31 - 1)
        with held_row(
            pg_url, "SELECT key_sha256 FROM smart_sessions WHERE kind = %s LIMIT 1", ("session",)
        ) as pid:
            ending = lambda: store.end_sessions("launches", ended_by="t", reason="a test")  # noqa: E731
            took = refused_at_once(ending)
            assert took < min(STATEMENT_S, LOCK_WAIT_S), took
            assert waiting_behind(pg_url, pid) == 0
            assert b_writes(store) < STATEMENT_S
        assert store.end_sessions("launches", ended_by="t", reason="a test")["ended"] == 2
        assert store.smart_read("k1", "session") is None
        assert store.verify()["ok"] is True


def test_a_stopped_sign_in_holds_no_person_a_write_under_the_lock_waits_for(
    pg_url: str,
) -> None:
    """Batch 4, (a) for `users`: under the chain's lock a person's row is only ever inserted
    (a first record), and a sign-in keeps a recorded one current outside it. A sign-in stopped
    holding the person's row (its update left, its `COMMIT` not) holds nothing an invitation's
    acceptance by that person waits for under the lock, and B's chained write runs as ever."""
    person = {"issuer": "https://idp.example.org", "subject": "p", "email": "p@example.org"}
    with AuditStore(pg_url) as store:
        recorded = store.record_user(**person, name="P")
        store._organization(org=ORG_A, name="A", created_by="t")
        made = store.create_invitation(
            org=ORG_A, email="p@example.org", roles=["viewer"], created_by="t"
        )
        with stopped_writer(pg_url, "users") as child:
            assert waiting_behind(pg_url, child.pid) == 0
            accepting = lambda: store.accept_invitation(  # noqa: E731
                made["token"],
                user_id=recorded["id"],
                verified_email="p@example.org",
                asker={**person, "name": "P"},
            )
            took = timed(accepting)
            assert took < STATEMENT_S, took
            assert b_writes(store) < STATEMENT_S
        assert store.membership_in_force(recorded["id"], ORG_A) is not None
        assert store.verify()["ok"] is True


def test_a_stopped_open_holds_no_mark_a_write_under_the_lock_waits_for(pg_url: str) -> None:
    """Batch 4, (a) for `settings`: the names written under the chain's lock (an epoch's, a
    retired key's, the rotation's target, the first administrator's) are apart from those
    written outside it (the database's protection, a known key, the monitor's days), as
    `tests/test_lock_tables.py` holds. An open under `encrypt` stopped holding its uncommitted
    mark of the database holds nothing the first administrator's mark, written under the lock,
    waits for, and B's chained write runs as ever."""
    with AuditStore(pg_url) as store:
        with stopped_writer(pg_url, "settings") as child:
            assert waiting_behind(pg_url, child.pid) == 0
            making = lambda: store.first_administrator(  # noqa: E731
                issuer="https://idp.example.org",
                subject="p",
                email="p@example.org",
                name="P",
                org=ORG_A,
                org_name="A",
            )
            took = timed(making)
            assert took < STATEMENT_S, took
            assert b_writes(store) < STATEMENT_S
        assert store.first_admin() is not None
        assert store.verify()["ok"] is True


def test_a_turn_holding_the_log_refuses_a_reopening_at_once(pg_url: str) -> None:
    """(b) for the log's tables: a turn of an integrator writes them outside the chain's lock,
    holding the log's own lock from its opening to its COMMIT; `mendari log reopen`, under the
    chain's lock, tries that lock in its opening and is refused at once, never after the lock's
    bound, changing nothing, and B's chained write runs as ever. Let go, it reopens."""
    with AuditStore(pg_url) as store:
        keys = _alone_keys(store._db.lock_key, "log")  # type: ignore[attr-defined]
        with psycopg.connect(pg_url) as turn:
            held = turn.execute("SELECT pg_try_advisory_xact_lock(%s::int, %s::int)", keys)
            assert held.fetchone() == (True,)
            started = time.monotonic()
            with pytest.raises(MendariError, match="integrator is writing the log"):
                store.reopen_log("example.org/mendari/log/reopened", by="t")
            took = time.monotonic() - started
            assert took < min(STATEMENT_S, LOCK_WAIT_S), took
            assert waiting_behind(pg_url, turn.info.backend_pid) == 0
            assert b_writes(store) < STATEMENT_S
            turn.rollback()
        said = store.reopen_log("example.org/mendari/log/reopened", by="t")
        assert said["origin"] == "example.org/mendari/log/reopened"
        assert store.verify()["ok"] is True


def test_a_held_input_refuses_its_rotation_at_once(pg_url: str) -> None:
    """Batch 4 (section 2.3): a rotation's part locks its rows in its opening `NOWAIT`, so its
    write sends the new values alone. A kept input held by a transaction outside refuses the
    part at once, never after the lock's bound, and B's chained write runs as ever; let go, the
    rotation runs again and re-seals every input."""
    with AuditStore(pg_url, phi=ring(OLD)) as store:
        keep_inputs(store, 2)
    with AuditStore(pg_url, phi=ring(NEW, OLD)) as store:
        held = "SELECT decision_id FROM decision_inputs WHERE decision_id = %s"
        with held_row(pg_url, held, ("d-00001",)) as pid:
            took = refused_at_once(lambda: store.rotate_phi(to=key_id(NEW)))
            assert took < min(STATEMENT_S, LOCK_WAIT_S), took
            assert waiting_behind(pg_url, pid) == 0
            assert b_writes(store) < STATEMENT_S
        assert store.rotate_phi(to=key_id(NEW))["inputs"] == 2
        assert store.phi_check()["ready"] and store.verify()["ok"]


def test_a_held_token_refuses_its_client_s_revocation_at_once(pg_url: str) -> None:
    """Batch 4, (b): `revoke_client` (and `replace_client_keys`) lock the client's tokens in
    the opening `NOWAIT`. A token held by a transaction outside (an issue purging expired
    ones) refuses the revocation at once, and B's chained write runs as ever; let go, the
    client is revoked and its tokens dropped."""
    jwk = {"kty": "EC", "crv": "P-256", "kid": "k1", "x": "x", "y": "y"}
    with AuditStore(pg_url) as store:
        client = store.register_client(
            name="ehr",
            role="service",
            org=ORG_A,
            created_by="t",
            scopes="system/*.read",
            jwks=[jwk],
        )["client_id"]
        store.issue_token(client, "system/*.read", 300)
        held = "SELECT token_sha256 FROM oauth_tokens WHERE client_id = %s"
        with held_row(pg_url, held, (client,)) as pid:
            revoking = lambda: store.revoke_client(client, ORG_A, revoked_by="t")  # noqa: E731
            took = refused_at_once(revoking)
            assert took < min(STATEMENT_S, LOCK_WAIT_S), took
            assert waiting_behind(pg_url, pid) == 0
            assert b_writes(store) < STATEMENT_S
        assert store.revoke_client(client, ORG_A, revoked_by="t") is True
        with psycopg.connect(pg_url, autocommit=True) as connection:
            left = connection.execute(held.replace("token_sha256", "count(*)"), (client,))
            assert left.fetchone() == (0,)
        assert store.verify()["ok"] is True


@pytest.fixture
def world(pg_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(pg_url, tmp_path, monkeypatch)


def test_a_jobs_held_row_makes_its_slice_wait_outside_the_lock_and_b_writes_as_ever(
    pg_url: str, world: Store
) -> None:
    """A job's slice (`advance`, `_keep`, `_release`, `_fail`) is an unchained transaction
    (release N+1, batch 3b) that locks the job's row in its opening and waits for it, holding no
    lock of the chain's: held outside, the slice waits behind the holder while B's chained write
    runs as with nothing held; let go, the slice runs, and the job advances to its end."""
    digest = _copy(world)
    dataset = _dataset(world, digest).json()
    job = _job(world, version=digest, dataset={"id": dataset["id"]})
    advance = f"/api/store/jobs/{job['id']}/advance"
    with held_row(pg_url, "SELECT id FROM store_jobs WHERE id = %s", (job["id"],)) as pid:
        thread, ended = waits_behind(
            pg_url, pid, lambda: world.client.post(advance, headers=_author(world))
        )
        assert b_writes(world.db) < STATEMENT_S
        assert not ended  # still waiting for the row
    thread.join(LOCK_WAIT_S)
    (answer,) = ended
    assert answer.status_code == 200, answer.text
    assert _run(world, job["id"])["state"] == "done"


def test_a_jobs_held_row_refuses_its_report_at_once_and_b_writes_as_ever(
    pg_url: str, world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job's report (`_finish`, batch 5) locks the job's row in its opening `NOWAIT` too:
    with every case kept and the row held outside, the report is refused at once and B's
    chained write runs as with nothing held; let go, the report is written and the job done."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    refused_once(monkeypatch, AuditStore, "_insert_report")
    made.advance(job_id)
    with pytest.raises(StoreBusy):
        made.advance(job_id)  # every case kept, and the report not written
    row = made.row(job_id)
    assert row["state"] == "running" and row["report_id"] is None
    with tenancy.acting_for(JOB_ORG):
        order = list(made.jobs._agent(JOB_ORG, row).manifest.questions)
    finish = lambda: made.jobs._finish(JOB_ORG, row, order)  # noqa: E731
    with held_row(pg_url, "SELECT id FROM store_jobs WHERE id = %s", (job_id,)) as pid:
        took = refused_at_once(finish)
        assert took < min(STATEMENT_S, LOCK_WAIT_S), took
        assert waiting_behind(pg_url, pid) == 0
        assert b_writes(world.db) < STATEMENT_S
    assert made.reports() == 0
    done = finish()
    assert done["state"] == "done" and done["report_id"] and made.reports() == 1


def test_two_threads_adding_parts_to_one_upload_never_pass_its_declared_size(
    db_target: str,
) -> None:
    """`add_part`'s size predicate: two parts of one upload whose sum passes its declared size,
    sent at once from two threads, many times: one is kept and the other refused (413), and the
    parts kept never pass the size, on either database."""
    with AuditStore(db_target) as audit:
        store = AgentStore(audit)
        for attempt in range(8):
            whole = bytes([attempt]) * 10
            upload = store.begin_upload(
                ORG_A, by="user:a", size=len(whole), sha256=hashlib.sha256(whole).hexdigest()
            )["upload"]
            outcomes: list[Any] = []
            together = threading.Barrier(2)

            def send(
                n: int,
                upload: str = upload,
                outcomes: list[Any] = outcomes,
                together: threading.Barrier = together,
            ) -> None:
                together.wait(5)
                for _ in range(20):
                    try:
                        outcomes.append(store.add_part(ORG_A, upload, n, b"x" * 6))
                        return
                    except StoreBusy:
                        time.sleep(0.01)  # the other holds the row: sent again, as a client does
                    except Exception as error:  # the refusal past the size
                        outcomes.append(error)
                        return

            threads = [threading.Thread(target=send, args=(n,)) for n in (0, 1)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            kept = [o for o in outcomes if isinstance(o, dict)]
            refused = [o for o in outcomes if not isinstance(o, dict)]
            assert len(kept) == 1 and len(refused) == 1, outcomes
            assert getattr(refused[0], "status", None) == 413, refused
            with audit._db.session(exclusive=False) as db:
                row = db.one(
                    "SELECT COALESCE(SUM(LENGTH(data)), 0) AS n FROM store_upload_parts "
                    "WHERE upload_id = ?",
                    (upload,),
                )
            assert row is not None and int(row["n"]) == 6 <= len(whole)
            store.finish_upload(ORG_A, upload)
