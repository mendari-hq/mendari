# SPDX-License-Identifier: Apache-2.0
"""Batch 3b (notes/plans/e3-completion.md, section 2.5, release N+1) and batch 3c (release N+2):
the ten sites that chain nothing leave the chain's lock. `AgentStore.begin_upload`, `add_part`
and `finish_upload`, `OrgPins.write`, `JobStore.advance`, `_keep`, `_release` and `_fail`,
`rotate_phi`'s target and `record_checkpoint`'s day each run in one unchained transaction
(`Backend.unchained`): on SQLite one `BEGIN IMMEDIATE`, on Postgres one transaction on the
unchained pool that takes no lock of the chain's, its rows locked in its opening and waited for.
`begin_upload` and `record_checkpoint` kept the chain's lock in 0.4.1, alone with a name they
only tried there, so that no 0.4.0 beside them counted an organization's uploads at once or
waited, holding the chain's lock, for a day's row; in this release (N+2, which runs beside 0.4.1
only) each is alone with the same name outside the chain's lock, waited for (`unchained`'s
`alone`): `store_uploads:<org>`, `checkpoint_statements:<day>`.

- **No lock of the chain's.** Each of the ten opens no exclusive session, and an unchained one.
- **Their predicates hold**, on both databases: two slices of one job at once (one keeping its
  cases, one giving its claim back), whichever holds the row first, never keep a slice after
  its claim was given back; two uploads begun at once by one organization never pass its bound
  of uploads under way; two signers of a new day both sign it. On Postgres the second waits, as
  the server says (`pg_locks`), for the first's row or name, never the chain's lock. Two parts
  of one upload at once are `tests/test_no_wait_under_lock.py`'s.
- **A name held outside the chain's lock is waited for, outside it**: `begin_upload` and
  `record_checkpoint`, their name held by another session (0.4.1's, under the chain's lock, or
  another of this release's), wait for it within the lock's bound, holding no lock of the
  chain's, while another organization's chained write runs as with nothing held.
- **One transaction on SQLite.** A part sent again that dies between its write and its
  `COMMIT` leaves the part as it was.

What each case guards: on SQLite, which has one writer, the two-thread cases and the planted
crash pass whether or not the ten took the chain's lock (an exclusive session there is one
`BEGIN IMMEDIATE` too): they guard the invariant, not the switch. On SQLite only
`test_none_of_the_ten_takes_the_chains_lock` shows the switch; on Postgres the two-thread cases
show it as well (the server's word that the second waits for a row or a name, not the chain's
lock).

0.4.0 and 0.4.1 ran beside the releases that moved these sites out of the lock: since
`mendari-engine/5` neither opens a database this tree does (`tests/test_migrate.py`)."""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import AuditStore
from mendari.core import clock, failpoints, upload_lease
from mendari.core import db as db_module
from mendari.core.agent_store import (
    MAX_PARTS,
    MAX_PENDING_UPLOADS,
    STALE_BATCH,
    AgentStore,
    OrgPins,
    StoreError,
)
from mendari.core.phi import key_id
from mendari.errors import StoreBusy
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.providers.base import Metered
from tests.test_rotation import NEW, OLD, ring

ORG = "org-unchained"
LINE: dict[str, Any] = {"case_sha256": "1" * 64, "outcome": "AUTO"}
ONE = store_jobs._Whole([LINE], {"ledger": 1}, [1], ["case"])
# How long a held session may wait to be let go, and a waiting one to be seen waiting.
HOLD_S = 30.0


def postgres(target: str) -> bool:
    return target.startswith(("postgres://", "postgresql://"))


def a_claimed_job(
    store: AuditStore, claim: str | None, *, state: str = "running", org: str = ORG
) -> str:
    """A job under way, its slice held by `claim`: a row as `create` and `advance` leave it
    (no agent is run: its slices are kept and given back by hand)."""
    job_id = str(uuid.uuid4())
    until = None if claim is None else (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    with store._db.session(exclusive=True) as db:
        db.all(
            "INSERT INTO store_jobs (id, org, target, dataset, dataset_sha256, dataset_cases, "
            "config, state, done, total, lines, claim, claimed_until, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, 2, '{\"variants\":{}}', ?, 0, 2, '[]', ?, ?, 'user:a', ?)",
            (job_id, org, '{"digest": "d"}', '{"name": "examples"}', "0" * 64, state, claim,
             until, datetime.now(UTC).isoformat()),
        )  # fmt: skip
    return job_id


def job_row(store: AuditStore, job_id: str) -> dict[str, Any]:
    with store._db.session(exclusive=False) as db:
        row = db.one("SELECT done, lines, claim FROM store_jobs WHERE id = ?", (job_id,))
    assert row is not None
    return dict(row)


def jobs_of(store: AuditStore) -> JobStore:
    return JobStore(AgentStore(store), served=dict, decision_for=lambda *_: None)  # type: ignore[arg-type]


@contextmanager
def sessions_opened(store: AuditStore) -> Iterator[dict[str, int]]:
    """How many exclusive and unchained sessions the store opens in the block."""
    backend = store._db
    counted = {"exclusive": 0, "unchained": 0}
    session, unchained = backend.session, backend.unchained

    def a_session(*args: Any, **kwargs: Any) -> Any:
        counted["exclusive"] += bool(kwargs.get("exclusive"))
        return session(*args, **kwargs)

    def an_unchained(*args: Any, **kwargs: Any) -> Any:
        counted["unchained"] += 1
        return unchained(*args, **kwargs)

    backend.session, backend.unchained = a_session, an_unchained  # type: ignore[method-assign]
    try:
        yield counted
    finally:
        del backend.session, backend.unchained  # the class's own again


def test_none_of_the_ten_takes_the_chains_lock(db_target: str) -> None:
    """Each of the ten opens an unchained transaction and no exclusive session: in 0.4.1
    `begin_upload` and `record_checkpoint`'s day each opened an exclusive one (batch 3c)."""
    seen: dict[str, dict[str, int]] = {}

    def run(name: str, store: AuditStore, work: Callable[[], Any]) -> Any:
        with sessions_opened(store) as counted:
            answer = work()
        seen[name] = counted
        return answer

    # Under `encrypt`, with a read key: what `rotate_phi` needs; nothing sealed under the old
    # key, so its parts (chained `phi.rotated`, under the lock, as before) have nothing to do.
    with AuditStore(db_target, phi=ring(NEW, OLD)) as store:
        store.hold_automation(org=ORG, agent_id=None, agent_digest=None, reason="r", set_by="t")
        agents, jobs = AgentStore(store), jobs_of(store)
        data = b"part"
        sha = hashlib.sha256(data).hexdigest()
        made = run(
            "begin_upload",
            store,
            lambda: agents.begin_upload(ORG, by="user:a", size=len(data), sha256=sha),
        )
        run("add_part", store, lambda: agents.add_part(ORG, made["upload"], 0, data))
        run("finish_upload", store, lambda: agents.finish_upload(ORG, made["upload"]))
        pins = OrgPins(store, ORG, "user:a")
        run("OrgPins.write", store, lambda: pins.write({"hub": {"acme": ["k1"]}}))
        done = a_claimed_job(store, None, state="done")
        run("advance", store, lambda: jobs.advance(ORG, done))
        job = a_claimed_job(store, "c")
        run("_fail", store, lambda: jobs._fail(ORG, job, "another", "why"))
        run("_keep", store, lambda: jobs._keep(ORG, job, "c", 0, ONE, {}))
        run("_release", store, lambda: jobs._release(ORG, job, "c"))
        run("rotate_phi", store, lambda: store.rotate_phi(to=key_id(NEW)))
        store.record_checkpoint()  # the verification's own sessions, before the day's
        signed = run(
            "record_checkpoint",
            store,
            lambda: store.record_checkpoint(signer=Ed25519PrivateKey.generate()),
        )
    assert signed["signed"] is not None, signed
    assert len(seen) == 10
    assert {name: c["exclusive"] for name, c in seen.items()} == dict.fromkeys(seen, 0), seen
    assert all(c["unchained"] == 1 for c in seen.values()), seen


# A lock of this test's own database (`pg_locks.database`): each xdist worker has a database of
# its own and runs one test at a time, but the server is shared, and the chain's key and a
# name's (a day's checkpoint) are the same in every database, so a count without it would see
# another worker's waiters.
THIS_DATABASE = "database = (SELECT oid FROM pg_database WHERE datname = current_database())"


def waiters(url: str, table: str) -> int:
    """Backends waiting for a lock (`pg_locks`, not granted) that hold one on `table` of the
    url's schema: a session of this test waiting for a row of it."""
    with psycopg.connect(url, autocommit=True) as connection:
        row = connection.execute(
            "SELECT count(DISTINCT w.pid) FROM pg_locks w WHERE NOT w.granted AND w.pid IN "
            f"(SELECT pid FROM pg_locks WHERE {THIS_DATABASE} AND relation = to_regclass(%s))",
            (table,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def chain_waiters(url: str, lock_key: int) -> int:
    """Backends waiting for the chain's lock (`pg_advisory_xact_lock(lock_key)`, one key) of the
    url's database."""
    with psycopg.connect(url, autocommit=True) as connection:
        row = connection.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            f"AND {THIS_DATABASE} "
            "AND classid::bigint = %s AND objid::bigint = %s AND objsubid = 1",
            ((lock_key >> 32) & 0xFFFFFFFF, lock_key & 0xFFFFFFFF),
        ).fetchone()
    assert row is not None
    return int(row[0])


@contextmanager
def name_held(url: str, lock_key: int, name: str) -> Iterator[None]:
    """The advisory lock of `name` (`_alone_keys`) held by a session of its own, as 0.4.1's
    session holds it beside this release (under the chain's lock there, which this one never
    takes), or another of this release's unchained transactions."""
    first, second = db_module._alone_keys(lock_key, name)
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute("SELECT pg_advisory_lock(%s, %s)", (first, second))
        try:
            yield
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s, %s)", (first, second))


def advisory_waiters(url: str, lock_key: int, name: str) -> int:
    """Backends waiting for the advisory lock an unchained session takes to be alone with
    `name` (`Backend.unchained`'s `alone`)."""
    first, second = (key & 0xFFFFFFFF for key in db_module._alone_keys(lock_key, name))
    with psycopg.connect(url, autocommit=True) as connection:
        row = connection.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            f"AND {THIS_DATABASE} "
            "AND classid::bigint = %s AND objid::bigint = %s AND objsubid = 2",
            (first, second),
        ).fetchone()
    assert row is not None
    return int(row[0])


@contextmanager
def held_at_commit(work: Callable[[], Any]) -> Iterator[list[Any]]:
    """`work` on a thread of its own, held where its write and its `COMMIT` are about to leave
    (the fail point `db.commit.before`, in that thread's context only): what its opening locked
    is held for the block (on SQLite, the database's write lock). Let go as the block ends;
    what it answered (or raised) is in the list then."""
    reached, go = threading.Event(), threading.Event()
    ended: list[Any] = []

    def hold(name: str, context: Any) -> None:
        reached.set()
        assert go.wait(HOLD_S), "never let go"

    def run() -> None:
        with failpoints.install({"db.commit.before": hold}):
            try:
                ended.append(work())
            except Exception as error:
                ended.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert reached.wait(HOLD_S), ended
        yield ended
    finally:
        go.set()
        thread.join(HOLD_S)
    assert ended, "the held work never ended"


def started_behind(
    work: Callable[[], Any], waiting: Callable[[], bool] | None
) -> tuple[threading.Thread, list[Any]]:
    """`work` on a thread of its own, returned once it waits behind a held session (`waiting`,
    the server's word on Postgres; on SQLite, where nothing says it, once it started: it then
    waits for the database's write lock, or has not asked yet, and runs after the held one
    either way)."""
    ended: list[Any] = []

    def run() -> None:
        try:
            ended.append(work())
        except Exception as error:
            ended.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + HOLD_S
    while waiting is not None and not waiting():
        assert time.monotonic() < deadline and thread.is_alive(), ended
        time.sleep(0.01)
    return thread, ended


def test_a_slice_kept_and_its_claim_given_back_at_once_keep_nothing_after_the_claim_left(
    db_target: str,
) -> None:
    """`_keep` and `_release` of one claim, at once, each holding the job's row first: the one
    that holds it commits, the other waits for it (on Postgres, as the server says), then reads
    the row as it was left. A slice kept first is kept and the claim given back after finds
    nothing to give back; a claim given back first leaves the slice unkept (its predicate on the
    claim), the job as it was. On SQLite it guards the invariant only: it passes as well with
    both sessions exclusive (one writer)."""
    on_postgres = postgres(db_target)
    with AuditStore(db_target) as store:
        jobs = jobs_of(store)

        def blocked() -> bool:
            return waiters(db_target, "store_jobs") > 0

        job = a_claimed_job(store, "c1")
        with held_at_commit(lambda: jobs._keep(ORG, job, "c1", 0, ONE, {})) as kept:
            thread, released = started_behind(
                lambda: jobs._release(ORG, job, "c1"), blocked if on_postgres else None
            )
            assert not released
        thread.join(HOLD_S)
        assert kept[0][0] is True and released == [None], (kept, released)
        row = job_row(store, job)
        assert row["done"] == 1 and row["claim"] is None, row

        job = a_claimed_job(store, "c2")
        with held_at_commit(lambda: jobs._release(ORG, job, "c2")) as given:
            thread, keeping = started_behind(
                lambda: jobs._keep(ORG, job, "c2", 0, ONE, {}), blocked if on_postgres else None
            )
            assert not keeping
        thread.join(HOLD_S)
        assert given == [None] and keeping[0][0] is False, (given, keeping)
        assert job_row(store, job) == {"done": 0, "lines": "[]", "claim": None}


def test_two_uploads_begun_at_once_never_pass_the_organizations_bound(db_target: str) -> None:
    """With one upload short of `MAX_PENDING_UPLOADS` under way, two begun at once: the first
    holds the organization's name to its commit, outside the chain's lock, and the second waits
    for it (on Postgres, as the server says: the name's advisory lock, not the chain's), then
    counts the first's upload and is refused (429). Without a lock both hold the second would
    count the uploads as they were, and both would begin. On SQLite it guards the invariant
    only (one writer)."""
    with AuditStore(db_target) as store:
        agents = AgentStore(store)
        org = f"{ORG}-{uuid.uuid4().hex[:8]}"  # its own name: advisory locks are database-wide

        def begin() -> dict[str, Any]:
            return agents.begin_upload(org, by="user:a", size=4, sha256="a" * 64)

        for _ in range(MAX_PENDING_UPLOADS - 1):
            begin()
        name = f"store_uploads:{org}"

        def blocked() -> bool:
            return advisory_waiters(db_target, store._db.lock_key, name) > 0  # type: ignore[attr-defined]

        with held_at_commit(begin) as first:
            thread, second = started_behind(begin, blocked if postgres(db_target) else None)
            assert not second
        thread.join(HOLD_S)
        assert isinstance(first[0], dict), first
        (refused,) = second
        assert isinstance(refused, StoreError) and refused.status == 429, refused
        with store._db.session(exclusive=False) as db:
            row = db.one("SELECT COUNT(*) AS n FROM store_uploads WHERE org = ?", (org,))
        assert row is not None and int(row["n"]) == MAX_PENDING_UPLOADS


def test_a_part_that_dies_between_its_write_and_its_commit_leaves_the_part_as_it_was(
    tmp_path: Path,
) -> None:
    """On SQLite `add_part` is one `BEGIN IMMEDIATE` transaction: a part sent again, its new
    bytes written in it (the upsert that replaces the part) and the process dead before its
    `COMMIT` (`db.commit.before`, a crash), leaves the part as it was, and the upload takes the
    part again after. It guards the invariant, not the switch: an exclusive session on SQLite
    is one `BEGIN IMMEDIATE` too, so it passes as well with `add_part` under the chain's lock
    (`test_none_of_the_eight_takes_the_chains_lock` shows the switch)."""
    with AuditStore(str(tmp_path / "parts.db")) as store:
        agents = AgentStore(store)
        upload = agents.begin_upload(ORG, by="user:a", size=4, sha256="a" * 64)["upload"]
        agents.add_part(ORG, upload, 0, b"old!")
        written: list[str] = []

        def crash_after_the_write(name: str, context: Any) -> None:
            if not written:  # what another connection reads meanwhile: nothing committed yet
                written.append("reading")
                with store._db.snapshot() as db:
                    row = db.one(
                        "SELECT data FROM store_upload_parts WHERE upload_id = ?", (upload,)
                    )
                written[0] = bytes(row["data"]).decode() if row else ""
                raise failpoints.Crash(name)

        with (
            failpoints.install({"db.commit.before": crash_after_the_write}),
            pytest.raises(failpoints.Crash),
        ):
            agents.add_part(ORG, upload, 0, b"new!")
        assert written == ["old!"]
        with store._db.session(exclusive=False) as db:
            row = db.one("SELECT data FROM store_upload_parts WHERE upload_id = ?", (upload,))
        assert row is not None and bytes(row["data"]) == b"old!"
        assert agents.add_part(ORG, upload, 0, b"new!")["received"] == 4


def test_an_interrupted_upload_sweep_retries_the_whole_batch(db_target: str) -> None:
    """The bytes and parent disappear in the same transaction, independently of the chain."""
    with AuditStore(db_target) as store:
        agents = AgentStore(store)
        upload = agents.begin_upload(ORG, by="user:a", size=6, sha256="b" * 64)["upload"]
        agents.add_part(ORG, upload, 0, b"one")
        agents.add_part(ORG, upload, 1, b"two")
        with store._db.session(exclusive=False, counter=True) as db:
            db.all("UPDATE store_uploads SET created_at = '2000-01-01T00:00:00+00:00'")

        def before_commit(name: str, context: Any) -> None:
            raise failpoints.Crash(name)

        with (
            failpoints.install({"db.commit.before": before_commit}),
            pytest.raises(failpoints.Crash),
        ):
            agents.purge_uploads()
        with store._db.snapshot() as db:
            assert db.all("SELECT id FROM store_uploads") == [{"id": upload}]
            assert db.all("SELECT data FROM store_upload_parts ORDER BY n") == [
                {"data": b"one"},
                {"data": b"two"},
            ]
        with sessions_opened(store) as sessions:
            assert agents.purge_uploads() == 1
        assert sessions == {"exclusive": 0, "unchained": 1}
        with store._db.snapshot() as db:
            assert not db.all("SELECT id FROM store_uploads")
            assert not db.all("SELECT n FROM store_upload_parts")
        assert store.verify()["ok"]


def test_a_full_sweep_fits_every_part_and_continues_in_another_transaction(db_target: str) -> None:
    """Exercise both databases' statement limits with a full page and one more parent."""
    uploads = [upload_lease.new_id() for _ in range(STALE_BATCH + 1)]
    digest = hashlib.sha256(b"x" * MAX_PARTS).hexdigest()
    expired = "2000-01-01T00:00:00+00:00"
    parents = db_module.Insert(
        "store_uploads",
        ("id", "org", "created_by", "size", "sha256", "created_at"),
        tuple(
            (uid, f"org-{i}", "user:a", MAX_PARTS, digest, expired) for i, uid in enumerate(uploads)
        ),
    )
    parts = db_module.Insert(
        "store_upload_parts",
        ("upload_id", "n", "data"),
        tuple((uid, n, b"x") for uid in uploads for n in range(MAX_PARTS)),
    )
    with AuditStore(db_target) as store:
        with store._db.unchained() as db:
            db.commit_with([parents, parts], "")
        with sessions_opened(store) as sessions:
            assert AgentStore(store).purge_uploads() == len(uploads)
        assert sessions == {"exclusive": 0, "unchained": 3}  # the last: from the start again
        with store._db.snapshot() as db:
            assert not db.all("SELECT id FROM store_uploads")
            assert not db.all("SELECT n FROM store_upload_parts")
        assert store.verify()["ok"]


def test_an_upload_sweep_skips_the_locked_parent_and_reclaims_it_later(db_target: str) -> None:
    if not postgres(db_target):
        pytest.skip("Postgres row locks")
    with AuditStore(db_target) as store:
        agents = AgentStore(store)
        left, right = [
            agents.begin_upload(ORG, by="user:a", size=3, sha256="c" * 64)["upload"]
            for _ in range(2)
        ]
        agents.add_part(ORG, left, 0, b"one")
        agents.add_part(ORG, right, 0, b"two")
        with store._db.session(exclusive=False, counter=True) as db:
            db.all("UPDATE store_uploads SET created_at = '2000-01-01T00:00:00+00:00'")
        with psycopg.connect(db_target) as owner:
            owner.execute("SELECT id FROM store_uploads WHERE id = %s FOR UPDATE", (left,))
            assert agents.purge_uploads() == 1
            assert owner.execute("SELECT id FROM store_uploads").fetchall() == [(left,)]
            assert owner.execute("SELECT upload_id FROM store_upload_parts").fetchall() == [(left,)]
        assert agents.purge_uploads() == 1
        assert agents.purge_uploads() == 0


def test_two_keys_keeping_a_new_days_statement_at_once_both_sign_it(db_target: str) -> None:
    """Two `record_checkpoint`s with different keys on a day with no row yet (a checkpoint key
    rotated while the cron and `mendari checkpoint` run at once): the first held at its insert,
    alone with the day outside the chain's lock (batch 3c, N+2), the second waits for the day's
    name (on Postgres, as the server says), then finds the first's row, locks it, and replaces
    it with its own key's statement (section 2.5: insert, read locked, update where the key
    differs). Neither is refused, so neither says the chain was broken, and the row is signed
    by the one that ran second."""
    with AuditStore(db_target) as store:
        store.hold_automation(org=ORG, agent_id=None, agent_digest=None, reason="r", set_by="t")
        first, second = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        reached, go = threading.Event(), threading.Event()
        ended: list[Any] = []

        def hold(name: str, context: Any) -> None:
            if "checkpoint_statements" in str(context) and not reached.is_set():
                reached.set()
                assert go.wait(HOLD_S), "never let go"

        def run() -> None:
            with failpoints.install({"db.statement.before": hold}):
                try:
                    ended.append(store.record_checkpoint(signer=first))
                except Exception as error:
                    ended.append(error)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        name = f"checkpoint_statements:{clock.today().isoformat()}"

        def blocked() -> bool:
            return advisory_waiters(db_target, store._db.lock_key, name) > 0  # type: ignore[attr-defined]

        try:
            assert reached.wait(HOLD_S), ended
            behind, waited = started_behind(
                lambda: store.record_checkpoint(signer=second),
                blocked if postgres(db_target) else None,
            )
            assert not waited
        finally:
            go.set()
            thread.join(HOLD_S)
        behind.join(HOLD_S)
        (ours,) = ended
        (theirs,) = waited
        assert isinstance(ours, dict) and isinstance(theirs, dict), (ours, theirs)
        assert "statement_refused" not in theirs and theirs["signed"] is not None, theirs
        assert "statement_refused" not in ours and ours["signed"] is not None, ours
        (row,) = store.statements(until="9999-12-31", limit=1)
        assert row["statement"] == theirs["signed"], (row, theirs)


def test_a_name_held_elsewhere_is_waited_for_outside_the_chains_lock(db_target: str) -> None:
    """Batch 3c, N+2: `begin_upload` and `record_checkpoint` take their name's lock waiting,
    outside the chain's lock (`unchained`'s `alone`). With the name held by another session
    (0.4.1's under the chain's lock, or another of this release's), each waits for it, as the
    server says, holding no lock of the chain's: another organization's chained write runs
    meanwhile as with nothing held, and, let go, the work runs. Held past the lock's bound, the
    work is refused then (`StoreBusy("lock")`), never a wait with the chain's lock held. In
    0.4.1 each took the chain's lock and only tried the name: refused at once
    (`StoreBusy("row")`), never seen waiting for it."""
    if not postgres(db_target):
        pytest.skip("an advisory lock: Postgres")
    with AuditStore(db_target) as store:
        store.hold_automation(org=ORG, agent_id=None, agent_digest=None, reason="r", set_by="t")
        agents = AgentStore(store)
        signer = Ed25519PrivateKey.generate()
        day = store.record_checkpoint(signer=signer)["signed"]["date"]
        org = f"{ORG}-{uuid.uuid4().hex[:8]}"
        lock_key: int = store._db.lock_key  # type: ignore[attr-defined]
        lock_s = store._db.bounds.lock_s
        works: dict[str, tuple[str, Callable[[], Any]]] = {
            "begin_upload": (
                f"store_uploads:{org}",
                lambda: agents.begin_upload(org, by="user:a", size=4, sha256="a" * 64),
            ),
            "record_checkpoint": (
                f"checkpoint_statements:{day}",
                lambda: store.record_checkpoint(signer=signer),
            ),
        }

        def other_org() -> float:
            started = time.monotonic()
            store.hold_automation(
                org="org-other", agent_id=None, agent_digest=None, reason="r", set_by="t"
            )
            return time.monotonic() - started

        for site, (name, work) in works.items():

            def waiting(name: str = name) -> bool:
                return advisory_waiters(db_target, lock_key, name) > 0

            # Held a while, then let go: the work waits for it, and runs.
            with name_held(db_target, lock_key, name):
                thread, ended = started_behind(work, waiting)
                assert chain_waiters(db_target, lock_key) == 0, site
                assert other_org() < lock_s / 2, site
                assert not ended, (site, ended)  # still waiting for the name
            thread.join(HOLD_S)
            (answer,) = ended
            assert isinstance(answer, dict), (site, answer)
            # Held throughout: refused once the lock's bound has passed, never before.
            with name_held(db_target, lock_key, name):
                started = time.monotonic()
                with pytest.raises(StoreBusy) as refused:
                    work()
                took = time.monotonic() - started
            assert refused.value.wait == "lock", (site, refused.value)
            assert lock_s * 0.9 <= took < lock_s + HOLD_S, (site, took)
        with store._db.session(exclusive=False) as db:
            row = db.one("SELECT COUNT(*) AS n FROM store_uploads WHERE org = ?", (org,))
        assert row is not None and int(row["n"]) == 1  # once let go; never while held throughout


def test_two_pulls_accepting_new_keys_at_once_lose_neither(db_target: str) -> None:
    """Two pulls for one organization and namespace at once, each accepting a publisher's new
    key (`hub/client.py` reads the whole pins, adds its key, writes them whole): each read
    `[k1]`. The first holds the organization's pins to its commit and the second waits for them
    (on Postgres, as the server says), then finds them changed since it read and is refused
    (`StoreBusy`, nothing written), never overwriting the first's key. Sent again, it reads the
    first's pins and adds its own: both accepted keys are kept. Without the compare-and-set the
    second would write `[k1, k3]` over `[k1, k2]`, and `k2` would be refused later as a changed
    key: on both databases it holds the compare-and-set, which one writer at a time does not
    give (each read its pins before either wrote)."""
    registry = "https://hub.example"
    with AuditStore(db_target) as store:
        OrgPins(store, ORG, "user:a").write({registry: {"acme": ["k1"]}})
        first, second = OrgPins(store, ORG, "user:a"), OrgPins(store, ORG, "user:b")
        assert first.read() == second.read() == {registry: {"acme": ["k1"]}}
        name = f"store_pins:{first.org}"

        def blocked() -> bool:
            return advisory_waiters(db_target, store._db.lock_key, name) > 0  # type: ignore[attr-defined]

        with held_at_commit(lambda: first.write({registry: {"acme": ["k1", "k2"]}})) as kept:
            thread, refused = started_behind(
                lambda: second.write({registry: {"acme": ["k1", "k3"]}}),
                blocked if postgres(db_target) else None,
            )
            assert not refused
        thread.join(HOLD_S)
        assert kept == [None], kept
        (error,) = refused
        assert isinstance(error, StoreBusy) and error.wait == "row", error
        assert OrgPins(store, ORG, "user:c").read() == {registry: {"acme": ["k1", "k2"]}}
        again = second.read()[registry]["acme"]
        second.write({registry: {"acme": sorted({*again, "k3"})}})
        assert OrgPins(store, ORG, "user:c").read() == {registry: {"acme": ["k1", "k2", "k3"]}}


def test_an_unchained_sessions_waits_together_end_by_its_instant(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unchained session may wait for several locks one after another: `finish_upload` for
    its upload and its parts; `OrgPins.write` for the organization's name and its pins; `_keep`
    for the job's row and, in its COMMIT trip, the organization's `usage_ledger` rows (`after`:
    one a provider type its calls used, an upsert behind another writer of it); `begin_upload`
    (batch 3c, N+2) for the organization's name and, after its opening, its stale uploads'
    parts (`after`), not for the stale uploads themselves, which it passes over when held
    (`SKIP LOCKED`, no share of the time); `record_checkpoint` for the day's name and, after its
    opening, its insert's and its read's row (`after`). Each is given
    its share of what its work has left (`within`, a stop's drain), so that all of them run to
    their bound still end by then, never each with the whole of it: `lock_timeout` times the
    waits is at most what was left."""
    if not postgres(db_target):
        pytest.skip("SQLite's unchained session waits once, for the database's write lock")
    left_s = 0.9
    sent: list[list[tuple[str, str, tuple[Any, ...]]]] = []
    pipelined = db_module._pipelined

    def recorded(connection: Any, statements: Any, *args: Any) -> Any:
        sent.append(list(statements))
        return pipelined(connection, statements, *args)

    monkeypatch.setattr(db_module, "_pipelined", recorded)

    def shares(work: Callable[[], Any], after: int = 0) -> tuple[int, int]:
        """The lock's bound (ms) its unchained opening set, and the locks it may wait for (a
        read that passes over held rows waits for none): of the unchained openings it sent (no
        chain's head read), the one of most waits."""
        sent.clear()
        with db_module.within(time.monotonic() + left_s):
            work()
        found: list[tuple[int, int]] = []
        for opening in sent:
            if any(role == "head" for role, _, _ in opening):
                continue  # an exclusive session's, under the chain's lock
            (timeout,) = [int(sql.split("= ")[1]) for _, sql, _ in opening if "lock_timeout" in sql]
            waits = sum(
                role in ("locked", "lock") and not sql.endswith(" SKIP LOCKED")
                for role, sql, _ in opening
            )
            found.append((timeout, waits + after))
        return max(found, key=lambda pair: pair[1])

    with AuditStore(db_target) as store:
        store.hold_automation(org=ORG, agent_id=None, agent_digest=None, reason="r", set_by="t")
        agents = AgentStore(store)
        data = b"part"
        sha = hashlib.sha256(data).hexdigest()
        made = agents.begin_upload(ORG, by="user:a", size=len(data), sha256=sha)
        agents.add_part(ORG, made["upload"], 0, data)
        finished = shares(lambda: agents.finish_upload(ORG, made["upload"]))
        pinned = shares(lambda: OrgPins(store, ORG, "user:a").write({"hub": {"acme": ["k1"]}}))
        job = a_claimed_job(store, "c")
        # Two provider types made calls: two `usage_ledger` rows its COMMIT trip may wait for.
        two = {"anthropic": Metered(calls=1), "openai": Metered(calls=2)}
        kept = shares(lambda: jobs_of(store)._keep(ORG, job, "c", 0, ONE, two), after=2)
        begun = shares(
            lambda: agents.begin_upload(ORG, by="user:a", size=4, sha256="a" * 64), after=1
        )
        store.record_checkpoint()  # the verification's own sessions, before the day's
        signer = Ed25519PrivateKey.generate()
        day = shares(lambda: store.record_checkpoint(signer=signer), after=2)
    named = {"finish": finished, "pins": pinned, "keep": kept, "begin": begun, "day": day}
    for name, (timeout, waits) in named.items():
        assert waits >= 2, (name, waits)
        assert timeout * waits <= left_s * 1000, (name, timeout, waits)
        # And no wait it never makes takes a share: what is left is shared by the waits it may
        # make only (a third of it each for `begin_upload`, were its `SKIP LOCKED` read counted).
        assert timeout * waits > left_s * 1000 * 2 / 3, (name, timeout, waits)
    assert (named["begin"][1], named["day"][1]) == (2, 3), named
