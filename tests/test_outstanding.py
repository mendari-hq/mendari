# SPDX-License-Identifier: Apache-2.0
"""What an operator reconciles before a retry cutover or after a rollback's restore
(`core/outstanding.py`, `mendari system outstanding`): each category seeded through the
application's own paths shows its ids under its own organization, what is settled is not
listed, `--strict` exits 3 only when something is (1 on an error), the command's own
connections are never counted as another's, and the read changes nothing, an older release's
store included. Synthetic data only. SQLite, Postgres (`MENDARI_TEST_DATABASE_URL`)
and Postgres through PgBouncer (`MENDARI_TEST_POOLER_URL`)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import Decision
from mendari.cli import main
from mendari.core import clock, failpoints, outstanding, upload_lease
from mendari.core.agent_store import AgentStore
from mendari.core.audit import UNRESOLVED_AFTER, UNRESOLVED_READ, AuditStore
from mendari.core.idempotency import IdempotencyKeys, KeyScope
from mendari.errors import MendariError, StoreBusy
from mendari.hub.registry import RegistryStore
from mendari.server.app import create_app
from tests.conftest import (
    _WORKER_DB_LOCK,
    POSTGRES_URL,
    ROOT,
    encrypt_mode,
    encrypted_store,
    message,
)
from tests.support.released import catalog, contents, downgrade, mark_of
from tests.test_idempotency import POOLER_URL, pooled_database
from tests.test_store_jobs import CASES, _copy, _dataset, _job
from tests.test_store_part_replay import UPLOADS, headers
from tests.test_store_uploads import ORG_A, ORG_B, Store, store_world

MINI = ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini"
AGENT = "mendari-test/actions-mini"
DECIDE = f"/api/agents/{AGENT}/decide"
# AUTO: its contact, `send_template`, released (`tests/test_effect_receipts.py`).
REFILL = "Could you refill my lisinopril?"
# A synthetic marker put in every input: it must never reach the report.
SENTINEL = "SYNTHETIC-SENTINEL-Q7X2"
LATER = UNRESOLVED_AFTER + timedelta(hours=1)
PART = UPLOADS + "/{upload_id}/parts/{n}"
# `--strict`'s exit when something is outstanding: apart from an error's 1.
OUTSTANDING = 3


@pytest.fixture(params=["direct", "pooled"])
def target(request: pytest.FixtureRequest, db_target: str) -> Iterator[str]:
    """The database, and on Postgres the same through the pooler as well."""
    if request.param == "direct":
        yield db_target
        return
    if not db_target.startswith("postgres"):
        pytest.skip("the pooler is Postgres's")
    with pooled_database() as url:
        yield url


def cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    capsys.readouterr()  # what the servers logged before
    code = main(["system", "outstanding", *argv])
    return code, capsys.readouterr().out


def report(target: str, capsys: pytest.CaptureFixture[str], *more: str) -> tuple[int, Any]:
    code, out = cli(["--db", target, "--json", *more], capsys)
    return code, json.loads(out)


def head(target: str) -> Any:
    with AuditStore(target, read_only=True) as store, store._db.session(exclusive=False) as db:
        return db.one("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1")


def secrets_of(target: str) -> set[str]:
    """Every key hash, principal and fingerprint the key tables hold."""
    found: set[str] = set()
    with AuditStore(target, read_only=True) as store, store._db.session(exclusive=False) as db:
        for row in db.all("SELECT key_hash, principal, fingerprint FROM idempotency_keys"):
            found.update(str(value) for value in row.values() if value)
    return found


def test_an_empty_store_lists_nothing_and_strict_exits_0(
    target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    AuditStore(target).close()
    code, found = report(target, capsys, "--strict")
    assert code == 0 and found["outstanding"] is False
    engine = found["engine"]
    assert engine["keys"] == engine["effects"] == engine["jobs"] == []
    assert engine["uploads"] == {"issued": [], "pre_cutover": []}
    assert found["registry"] is None
    code, text = cli(["--db", target, "--strict"], capsys)
    assert code == 0 and text.rstrip().endswith("outstanding: nothing")


def test_no_database_is_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["system", "outstanding", "--db", str(tmp_path / "none.db")]) == 1
    assert not (tmp_path / "none.db").exists()


# -- keys and effects (the actions mini agent, open mode) ------------------------------------------


@pytest.fixture
def mini(
    tmp_path: Path, target: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, str]]:
    encrypt_mode(monkeypatch)
    base = tmp_path / "agents"
    shutil.copytree(MINI, base / "actions-mini")
    # A request stopped at its decision's record whose giving back was lost too (a busy store):
    # its reservation stays, its lease live.
    busy = failpoints.fail(lambda: StoreBusy("lock"))
    with TestClient(create_app(db_path=target, agents_paths=[base])) as stopping:
        with monkeypatch.context() as lost:
            for give_back in ("release", "forget"):
                lost.setattr(IdempotencyKeys, give_back, busy_release)
            with failpoints.install({"decision.record.before": busy}):
                stopped = stopping.post(
                    DECIDE,
                    json={"message": {"body": f"{REFILL} {SENTINEL}"}},
                    headers={"Idempotency-Key": f"stopped-{SENTINEL}"},
                )
        assert stopped.status_code == 503, stopped.text
    with TestClient(create_app(db_path=target, agents_paths=[base])) as client:
        yield client, target


def busy_release(*args: Any, **kwargs: Any) -> bool:
    raise StoreBusy("row")


def decide(client: TestClient, key: str | None = None) -> dict[str, Any]:
    body = {"message": {"body": f"{REFILL} {SENTINEL}"}}
    answer = client.post(DECIDE, json=body, headers={"Idempotency-Key": key} if key else {})
    assert answer.status_code == 200, answer.text
    decided: dict[str, Any] = answer.json()
    return decided


def contact(decided: dict[str, Any]) -> str:
    return str(next(a["id"] for a in decided["actions"] if a["name"] == "send_template"))


def started(client: TestClient, decided: dict[str, Any]) -> str:
    action = contact(decided)
    begun = client.post(f"/api/actions/{action}/start", json={"decision_id": decided["id"]})
    assert begun.status_code == 200, begun.text
    return str(begun.json()["start_id"])


def test_operator_scan_cannot_lose_a_start_beyond_the_dashboard_window(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], clock_override: Callable[..., None]
) -> None:
    from tests import test_effect_receipts as effects

    target = str(tmp_path / "older-effect.db")
    with AuditStore(target) as store:
        engine = Decision.from_path(MINI, store=store)
        old = engine.decide(message(REFILL))
        effects.started(engine, old)
        # Later proposals need no online start. Only the first decision is unsettled.
        count = 0
        while count <= UNRESOLVED_READ:
            later = engine.decide(message(effects.VISIT))
            assert later.actions
            count += len(later.actions)
        ahead = clock.utc_now() + LATER
        assert not store.unresolved_effects(now=ahead)["started"]
        assert store.verify()["ok"]
    clock_override(utc=lambda: ahead)
    before = head(target)
    code, data = report(target, capsys, "--strict")
    assert code == OUTSTANDING
    (org,) = data["engine"]["effects"]
    assert org["started"] == [{"decision_id": old.id, "action": "send_template"}]
    assert org["unstarted"] == []
    assert head(target) == before


def test_cutover_counts_fresh_work_and_waits_for_the_real_receipt(
    target: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    encrypt_mode(monkeypatch)
    # The proposal, start, uncertain receipt and definitive receipt are on different pages.
    monkeypatch.setattr(outstanding, "_PAGE", 1)
    base = tmp_path / "agents"
    shutil.copytree(MINI, base / "actions-mini")
    with TestClient(create_app(db_path=target, agents_paths=[base])) as client:
        first = decide(client)
        assert report(target, capsys, "--strict")[0] == 0  # the routine one-hour grace
        code, data = report(target, capsys, "--cutover")
        assert code == OUTSTANDING and data["outstanding"]
        assert data["effect_window"] == "all"
        entry = {"decision_id": first["id"], "action": "send_template"}
        assert data["engine"]["effects"] == [
            {"org": "default", "started": [], "unstarted": [entry]}
        ]
        start_id = started(client, first)
        before = head(target)
        code, data = report(target, capsys, "--cutover")
        assert code == OUTSTANDING and data["engine"]["effects"] == [
            {"org": "default", "started": [entry], "unstarted": []}
        ]
        assert head(target) == before and SENTINEL not in json.dumps(data)
        receipt = {"decision_id": first["id"], "start_id": start_id, "outcome": "unknown"}
        url = f"/api/actions/{contact(first)}/receipt"
        assert client.post(url, json=receipt).status_code == 200
        code, data = report(target, capsys, "--cutover")
        assert code == OUTSTANDING and data["engine"]["effects"] == [
            {"org": "default", "started": [], "unstarted": [], "unknown": [entry]}
        ]
        code, text = cli(["--db", target, "--cutover"], capsys)
        assert code == OUTSTANDING and "outcome unknown" in text
        assert SENTINEL not in text and start_id not in text
        receipt["outcome"] = "done"
        assert (
            client.post(f"/api/actions/{contact(first)}/receipt", json=receipt).status_code == 200
        )
        code, data = report(target, capsys, "--cutover")
        assert code == 0 and data["outstanding"] is False


def test_cutover_counts_only_the_action_released_by_review(
    target: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import test_effect_receipts as effects
    from tests.conftest import releasing

    monkeypatch.setattr(outstanding, "_PAGE", 1)
    with TestClient(create_app(db_path=target, agents_paths=effects.agents(tmp_path))) as client:
        first = effects.decide(client, effects.VISIT)
        assert report(target, capsys, "--cutover")[0] == 0
        action = effects.named(first, "send_reply")
        resolved = client.post(
            f"/api/review/{first['id']}",
            json={
                "final_label": "appointment",
                "reviewer": "rn-1",
                "release_actions": [action["id"]],
                "texts": releasing(client.get(f"/api/audit/{first['id']}").json()),
            },
        )
        assert resolved.status_code == 200, resolved.text
        code, data = report(target, capsys, "--cutover")
        assert code == OUTSTANDING
        (org,) = data["engine"]["effects"]
        assert org["unstarted"] == [{"decision_id": first["id"], "action": "send_reply"}]
        assert org["started"] == []


def test_a_receipt_between_pages_waits_for_the_next_snapshot(
    target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    encrypt_mode(monkeypatch)
    monkeypatch.setattr(outstanding, "_PAGE", 1)
    base = tmp_path / "agents"
    shutil.copytree(MINI, base / "actions-mini")
    with TestClient(create_app(db_path=target, agents_paths=[base])) as client:
        first = decide(client)
        receipt = {
            "decision_id": first["id"],
            "start_id": started(client, first),
            "outcome": "failed",
        }
        original = outstanding._action_events

        def interleave(db: Any) -> Iterator[dict[str, Any]]:
            rows = original(db)
            yield next(rows)
            answer = client.post(f"/api/actions/{contact(first)}/receipt", json=receipt)
            assert answer.status_code == 200, answer.text
            yield from rows

        with AuditStore(target, read_only=True) as store:
            with monkeypatch.context() as patch:
                patch.setattr(outstanding, "_action_events", interleave)
                during = outstanding.inventory(store, now=clock.utc_now(), cutover=True)
            assert during["outstanding"]
            (effect,) = during["engine"]["effects"]
            assert effect["started"] == [{"decision_id": first["id"], "action": "send_template"}]
            assert not outstanding.inventory(store, now=clock.utc_now(), cutover=True)[
                "outstanding"
            ]


@pytest.mark.parametrize(
    "problem",
    [
        "orphan",
        "wrong_org",
        "missing_id",
        "json",
        "no_proposal",
        "receipt",
        "bad_outcome",
        "second_start",
        "second_proposal",
        "second_final",
        "missing_start_id",
    ],
)
def test_an_incomplete_action_history_cannot_clear_a_cutover(problem: str) -> None:
    from types import SimpleNamespace

    row: dict[str, Any] = {
        "seq": 1,
        "decision_id": "decision",
        "org": "a",
        "event": "action.proposed",
        "payload": json.dumps(
            {
                "org": "a",
                "action_id": "one",
                "name": "action",
                "disposition": "released",
                "effect": "contact",
            }
        ),
        "writer": 5,
        "created_at": clock.utc_now().isoformat(),
    }
    start = {
        **row,
        "seq": 2,
        "event": "action.started",
        "payload": json.dumps({"org": "a", "action_id": "one", "start_id": "start"}),
    }
    rows = [row, start]
    if problem == "orphan":
        row["org"] = None
    elif problem == "wrong_org":
        row["org"] = "b"
        start["org"] = "b"
    elif problem == "json":
        row["payload"] = SENTINEL
    elif problem == "missing_id":
        row["payload"] = json.dumps({"details": SENTINEL})
    elif problem == "no_proposal":
        rows.pop(0)
    elif problem == "second_start":
        rows.append({**start, "seq": 3})
    elif problem == "second_proposal":
        rows.append({**row, "seq": 3})
    elif problem == "missing_start_id":
        start["payload"] = json.dumps({"org": "a", "action_id": "one"})
    else:
        receipt = {
            "org": "a",
            "action_id": "one",
            "start_id": SENTINEL if problem == "receipt" else "start",
            "outcome": SENTINEL if problem == "bad_outcome" else "done",
        }
        rows.append({**row, "seq": 3, "event": "action.effected", "payload": json.dumps(receipt)})
        if problem == "second_final":
            rows.append(
                {**rows[-1], "seq": 4, "payload": json.dumps({**receipt, "outcome": "failed"})}
            )
    db = SimpleNamespace(all=lambda *args: rows)
    with pytest.raises(MendariError) as caught:
        outstanding._effects(db, clock.utc_now(), cutover=True)
    assert SENTINEL not in str(caught.value)


def test_keys_and_effects_are_listed_by_id_and_settled_ones_are_not(
    mini: tuple[TestClient, str],
    capsys: pytest.CaptureFixture[str],
    clock_override: Callable[..., None],
) -> None:
    client, target = mini
    # Settled: a committed key and an effect with its receipt.
    done = decide(client, key=f"committed-{SENTINEL}")
    start_id = started(client, done)
    receipt = {"decision_id": done["id"], "start_id": start_id, "outcome": "done"}
    assert client.post(f"/api/actions/{contact(done)}/receipt", json=receipt).status_code == 200
    # Outstanding: the reservation stopped at its record (`mini`), a start with no receipt, a
    # release with no start.
    waiting = decide(client)
    started(client, waiting)
    unstarted = decide(client)

    code, now = report(target, capsys, "--strict")
    assert code == OUTSTANDING and now["outstanding"] is True
    (key,) = now["engine"]["keys"]
    assert (key["org"], key["state"], key["live"], key["lapsed"]) == ("default", "reserved", 1, 0)
    assert now["engine"]["effects"] == []  # under an hour: its runner may be about to act

    with AuditStore(target) as store, store._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET lease_until = 0 WHERE state = 'reserved'")
    ahead = clock.utc_now() + LATER
    clock_override(utc=lambda: ahead)
    before = (catalog(target), contents(target), head(target))
    code, later = report(target, capsys, "--strict")
    assert (catalog(target), contents(target), head(target)) == before  # nothing written
    assert code == OUTSTANDING
    (key,) = later["engine"]["keys"]
    assert (key["state"], key["live"], key["lapsed"]) == ("reserved", 0, 1)
    (effects,) = later["engine"]["effects"]
    assert effects == {
        "org": "default",
        "started": [{"decision_id": waiting["id"], "action": "send_template"}],
        "unstarted": [{"decision_id": unstarted["id"], "action": "send_template"}],
    }
    listed = json.dumps(later)
    assert done["id"] not in listed
    code, text = cli(["--db", target], capsys)
    assert code == 0 and waiting["id"] in text and "outstanding: yes" in text
    for shown in (listed, text):
        assert SENTINEL not in shown
        for secret in secrets_of(target):
            assert secret not in shown


# -- jobs and uploads (the agent store, memberships mode, PHI mode encrypt) ------------------------


@pytest.fixture
def world(target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(target, tmp_path, monkeypatch)


def upload(world: Store, org: str, data: bytes, key: str) -> str:
    body = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    made = world.client.post(UPLOADS, headers=headers(world, key, org), json=body)
    assert made.status_code == 201, made.text
    ident = str(made.json()["upload"])
    half = len(data) // 2
    for n, value in enumerate([data[:half], data[half:]]):
        sent = world.client.put(
            PART.format(upload_id=ident, n=n),
            content=value,
            headers={**headers(world, None, org), "content-type": "application/octet-stream"},
        )
        assert sent.status_code == 200, sent.text
    return ident


def test_jobs_and_uploads_are_listed_under_their_own_organization(
    world: Store, target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    digest = _copy(world)
    dataset = _dataset(world, digest).json()
    job = _job(world, version=digest, dataset={"id": dataset["id"]})
    with world.db._db.session(exclusive=True) as db:  # a slice whose call ended: its claim lapsed
        db.all(
            "UPDATE store_jobs SET claim = 'synthetic', claimed_until = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", job["id"]),
        )
    data = f'{{"synthetic": "{SENTINEL}"}}\n'.encode()
    current = upload(world, ORG_A, data, key=f"upload-a-{SENTINEL}")
    earlier = upload(world, ORG_B, data, key=f"upload-b-{SENTINEL}")
    assert upload_lease.issued(current) and upload_lease.issued(earlier)
    legacy = str(uuid.uuid4())  # as a release before upload leases issued it
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_upload_parts SET upload_id=? WHERE upload_id=?", (legacy, earlier))
        db.all("UPDATE store_uploads SET id=? WHERE id=?", (legacy, earlier))

    before = (catalog(target), contents(target), head(target))
    code, found = report(target, capsys, "--strict")
    assert (catalog(target), contents(target), head(target)) == before
    assert code == OUTSTANDING
    engine = found["engine"]
    assert engine["jobs"] == [
        {
            "org": ORG_A,
            "id": job["id"],
            "state": job["state"],
            "done": 0,
            "total": job["total"],
            "paused": False,
            "expired": True,
        }
    ]
    assert engine["uploads"] == {
        "issued": [{"org": ORG_A, "id": current, "parts": 2, "live": True, "consumed": False}],
        "pre_cutover": [{"org": ORG_B, "id": legacy, "parts": 2, "live": True, "consumed": False}],
    }
    code, text = cli(["--db", target], capsys)
    assert f"org {ORG_B} {legacy}" in text and f"org {ORG_A} {current}" in text
    for shown in (json.dumps(found), text):
        assert SENTINEL not in shown
        for secret in secrets_of(target):
            assert secret not in shown


def test_uploads_consumed_or_past_their_lifetime_are_listed_but_not_outstanding(
    world: Store, target: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = _copy(world)
    data = ("\n".join(CASES[:4]) + "\n").encode()
    consumed = upload(world, ORG_A, data, key=f"consumed-{SENTINEL}")
    expired = upload(world, ORG_B, data, key=f"expired-{SENTINEL}")
    # The dataset is made of the upload, and its removal after fails (a busy store): the
    # consumption is committed and the upload stays, for the sweep.
    with monkeypatch.context() as cleanup:
        cleanup.setattr(AgentStore, "finish_upload", failed_cleanup)
        body = {"name": "parts", "version": digest, "upload": consumed}
        made = world.client.post(
            "/api/store/datasets", json=body, headers=headers(world, f"dataset-{SENTINEL}", ORG_A)
        )
    assert made.status_code == 201, made.text
    with world.db._db.session(exclusive=False) as db:  # issued a day and more ago
        db.all(
            "UPDATE store_uploads SET created_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", expired),
        )

    code, found = report(target, capsys, "--strict")
    assert code == 0 and found["outstanding"] is False
    assert found["engine"]["uploads"] == {
        "issued": [
            {"org": ORG_A, "id": consumed, "parts": 2, "live": True, "consumed": True},
            {"org": ORG_B, "id": expired, "parts": 2, "live": False, "consumed": False},
        ],
        "pre_cutover": [],
    }
    code, text = cli(["--db", target], capsys)
    assert f"org {ORG_A} {consumed} 2 parts, consumed" in text
    assert f"org {ORG_B} {expired} 2 parts, expired" in text
    assert text.rstrip().endswith("outstanding: nothing")
    # The last completed request's answer remains available after the idle sweep.
    assert AgentStore(world.db).purge_uploads() == 2
    assert AgentStore(world.db).purge_uploads() == 0
    assert report(target, capsys, "--strict")[1]["engine"]["uploads"] == {
        "issued": [],
        "pre_cutover": [],
    }
    again = world.client.post(
        "/api/store/datasets", json=body, headers=headers(world, f"dataset-{SENTINEL}", ORG_A)
    )
    assert again.status_code == made.status_code
    assert again.json() == {**made.json(), "replay": {"complete": True, "unavailable": {}}}


def failed_cleanup(*args: Any, **kwargs: Any) -> None:
    raise StoreBusy("row")


def test_the_report_is_the_modules_and_counts_no_observation(target: str) -> None:
    with encrypted_store(target) as store:
        found = outstanding.inventory(store, now=clock.utc_now())
    assert found["format"] == outstanding.FORMAT and outstanding.empty(found)
    backends = found["engine"]["backends"]
    if target.startswith("postgres"):
        # A store opened as a server opens one: its connections are not told from the others.
        assert backends == {"others": None, "note": outstanding.UNNAMED}
    else:
        assert backends is None


# -- other connections (Postgres) -----------------------------------------------------------------


@contextmanager
def own_database(*, pooled: bool) -> Iterator[tuple[str, str]]:
    """A database no other test uses: the URL that makes its stores, directly, and the one the
    command reads it through (the pooler's, with `pooled`)."""
    if not POSTGRES_URL or (pooled and not POOLER_URL):
        pytest.skip("set MENDARI_TEST_DATABASE_URL (and MENDARI_TEST_POOLER_URL) for this test")
    import psycopg

    name = f"outstanding_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        connection.execute("SELECT pg_advisory_lock(%s)", (_WORKER_DB_LOCK,))
        try:
            connection.execute(f'CREATE DATABASE "{name}"')
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_WORKER_DB_LOCK,))

    def at(url: str) -> str:
        return re.sub(r"/[^/?]+(\?|$)", f"/{name}\\1", url, count=1)

    try:
        yield at(POSTGRES_URL), at(POOLER_URL if pooled else POSTGRES_URL)
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def named_mendari(url: str) -> int:
    import psycopg

    with psycopg.connect(url, autocommit=True, application_name="outstanding-test") as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND application_name = %s",
            (outstanding.APPLICATION_NAME,),
        ).fetchone()
    assert row is not None
    return int(row[0])


@pytest.mark.parametrize("pooled", [False, True], ids=["direct", "pooled"])
def test_the_commands_own_connections_are_never_counted_as_others(
    pooled: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    with own_database(pooled=pooled) as (made, read):
        AuditStore(made).close()
        RegistryStore(made).close()
        assert named_mendari(made) == 0  # nothing of Mendari's is open on it
        code, found = report(read, capsys, "--strict")
        assert code == 0 and found["outstanding"] is False
        for store in (found["engine"], found["registry"]):
            assert store["backends"] == {"others": 0, "note": outstanding.OBSERVATION}
        code, text = cli(["--db", read], capsys)
        assert "engine other connections: 0 (" in text
        assert "registry other connections: 0 (" in text
        with AuditStore(made):  # a server's store, still open: its connections are others
            # Its pools open and add connections in the background, so the figure is held
            # between counts taken just before and just after the report, never above them.
            before = named_mendari(made)
            assert before >= 1
            code, found = report(read, capsys)
            after = named_mendari(made)
        for store in (found["engine"], found["registry"]):
            assert before <= store["backends"]["others"] <= after


# -- an older release's store ---------------------------------------------------------------------


@pytest.mark.parametrize("mark", [1, 3, 4])
def test_an_older_store_is_read_without_ddl_or_any_write(
    db_target: str, mark: int, capsys: pytest.CaptureFixture[str]
) -> None:
    AuditStore(db_target).close()
    downgrade(db_target, "engine", to=mark)
    before = (catalog(db_target), contents(db_target), mark_of(db_target, "engine"))
    code, found = report(db_target, capsys, "--strict")
    assert code == 0 and found["outstanding"] is False
    assert (catalog(db_target), contents(db_target), mark_of(db_target, "engine")) == before
    assert before[2] == f"mendari-engine/{mark}"


@pytest.mark.parametrize("mark", [1, 3, 4])
def test_an_older_store_holding_keys_and_actions_is_read_as_it_is(
    mini: tuple[TestClient, str],
    mark: int,
    capsys: pytest.CaptureFixture[str],
    clock_override: Callable[..., None],
) -> None:
    """Keys are `/4`'s (ADR-0037); a release chained before `/4` asked for no start, so is
    never listed as unstarted; and before `/2` the chain named no writer, so no action was ever
    started: a `/1` store holding action events is read with no effect listed, and no error
    over the column it lacks."""
    client, target = mini
    waiting = decide(client)
    started(client, waiting)
    unstarted = decide(client)
    downgrade(target, "engine", to=mark)
    ahead = clock.utc_now() + LATER
    clock_override(utc=lambda: ahead)
    before = (catalog(target), contents(target), mark_of(target, "engine"))
    code, found = report(target, capsys, "--strict")
    assert (catalog(target), contents(target), mark_of(target, "engine")) == before
    engine = found["engine"]
    assert [key["state"] for key in engine["keys"]] == (["reserved"] if mark >= 4 else [])
    released = [{"decision_id": unstarted["id"], "action": "send_template"}]
    effects = [
        {
            "org": "default",
            "started": [{"decision_id": waiting["id"], "action": "send_template"}],
            "unstarted": released if mark >= 4 else [],
        }
    ]
    assert engine["effects"] == (effects if mark >= 2 else [])
    assert code == (OUTSTANDING if mark >= 2 else 0)


@pytest.mark.parametrize("mark", [1, 3, 4])
def test_an_older_store_holding_jobs_and_uploads_is_read_as_it_is(
    world: Store, target: str, mark: int, capsys: pytest.CaptureFixture[str]
) -> None:
    digest = _copy(world)
    dataset = _dataset(world, digest).json()
    job = _job(world, version=digest, dataset={"id": dataset["id"]})
    with world.db._db.session(exclusive=True) as db:
        db.all(
            "UPDATE store_jobs SET claim = 'synthetic', claimed_until = NULL WHERE id = ?",
            (job["id"],),
        )
    current = upload(world, ORG_A, b'{"synthetic": true}\n', key=f"older-{SENTINEL}")
    downgrade(target, "engine", to=mark)
    before = (catalog(target), contents(target), mark_of(target, "engine"))
    code, found = report(target, capsys, "--strict")
    assert (catalog(target), contents(target), mark_of(target, "engine")) == before
    assert code == OUTSTANDING
    (listed,) = found["engine"]["jobs"]
    assert (listed["id"], listed["paused"], listed["expired"]) == (job["id"], True, False)
    assert found["engine"]["uploads"]["issued"] == [
        {"org": ORG_A, "id": current, "parts": 2, "live": True, "consumed": False}
    ]


# -- the registry, and keys past their lifetime ---------------------------------------------------


def reserve(keys: IdempotencyKeys, name: str, *, ttl_s: float = 3600.0) -> None:
    """A synthetic reservation, its lease live: `ttl_s=0` puts it past its lifetime at once."""
    _, ours = keys.reserve(
        KeyScope("org-synthetic", "principal-synthetic"),
        hashlib.sha256(f"{name}-{SENTINEL}".encode()).hexdigest(),
        fingerprint="f" * 64,
        route="POST /synthetic",
        result_kind="decision",
        ids=(f"d-{name}",),
        lease_s=600.0,
        ttl_s=ttl_s,
    )
    assert ours


def test_registry_keys_are_listed_and_keys_past_their_lifetime_are_not(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with AuditStore(db_target) as store, RegistryStore(db_target) as registry:
        reserve(store.idempotency, "engine-expired", ttl_s=0.0)
        reserve(registry.idempotency, "registry-expired", ttl_s=0.0)
    code, found = report(db_target, capsys, "--strict")
    assert code == 0 and found["outstanding"] is False
    assert found["engine"]["keys"] == found["registry"]["keys"] == []

    with RegistryStore(db_target) as registry:
        reserve(registry.idempotency, "registry-live")
    code, found = report(db_target, capsys, "--strict")
    assert code == OUTSTANDING and found["outstanding"] is True
    assert found["engine"]["keys"] == []
    assert found["registry"]["keys"] == [
        {
            "org": "org-synthetic",
            "route": "POST /synthetic",
            "state": "reserved",
            "live": 1,
            "lapsed": 0,
        }
    ]
    code, text = cli(["--db", db_target], capsys)
    assert code == 0 and "registry key: org org-synthetic route POST /synthetic reserved" in text
    assert SENTINEL not in json.dumps(found) + text


def test_a_registry_in_the_same_database_is_read_and_a_named_one_must_be_there(
    db_target: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    AuditStore(db_target).close()
    RegistryStore(db_target).close()
    code, found = report(db_target, capsys, "--strict")
    assert code == 0 and found["registry"]["keys"] == []
    other = tmp_path / "engine-only.db"
    AuditStore(other).close()
    assert main(["system", "outstanding", "--db", db_target, "--registry-db", str(other)]) == 1
    assert "not a Mendari registry" in capsys.readouterr().err


def test_an_unreadable_registry_is_one_line_and_exit_1_not_outstandings_3(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    AuditStore(db_target).close()
    unreachable = "postgresql://synthetic:secret-synthetic@127.0.0.1:1/none?connect_timeout=2"
    argv = ["--db", db_target, "--registry-db", unreachable, "--strict"]
    assert main(["system", "outstanding", *argv]) == 1
    err = capsys.readouterr().err
    assert "cannot read the database" in err and "secret-synthetic" not in err
