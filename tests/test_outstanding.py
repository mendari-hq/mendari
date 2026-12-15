# SPDX-License-Identifier: Apache-2.0
"""What an operator reconciles before a retry cutover or after a rollback's restore
(`core/outstanding.py`, `mendari system outstanding`): each category seeded through the
application's own paths shows its ids under its own organization, what is settled is not
listed, `--strict` exits 1 only when something is, and the read changes nothing, an older
release's store included. Synthetic data only. SQLite, Postgres (`MENDARI_TEST_DATABASE_URL`)
and Postgres through PgBouncer (`MENDARI_TEST_POOLER_URL`)."""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari.cli import main
from mendari.core import clock, failpoints, outstanding, upload_lease
from mendari.core.audit import AuditStore
from mendari.core.audit._review import UNRESOLVED_AFTER
from mendari.core.idempotency import IdempotencyKeys
from mendari.errors import StoreBusy
from mendari.server.app import create_app
from tests.conftest import ROOT, encrypt_mode, encrypted_store
from tests.support.released import catalog, contents, downgrade, mark_of
from tests.test_idempotency import pooled_database
from tests.test_store_jobs import _copy, _dataset, _job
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
    assert code == 1 and now["outstanding"] is True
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
    assert code == 1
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
    assert code == 1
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


def test_the_report_is_the_modules_and_counts_no_observation(target: str) -> None:
    with encrypted_store(target) as store:
        found = outstanding.inventory(store, now=clock.utc_now())
    assert found["format"] == outstanding.FORMAT and outstanding.empty(found)
    backends = found["engine"]["backends"]
    if target.startswith("postgres"):
        assert backends["note"] in (outstanding.OBSERVATION, outstanding.UNNAMED)
        assert backends["others"] is None or backends["others"] >= 0
    else:
        assert backends is None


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


# -- the registry ---------------------------------------------------------------------------------


def test_a_registry_in_the_same_database_is_read_and_a_named_one_must_be_there(
    db_target: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mendari.hub.registry import RegistryStore

    AuditStore(db_target).close()
    RegistryStore(db_target).close()
    code, found = report(db_target, capsys, "--strict")
    assert code == 0 and found["registry"]["keys"] == []
    other = tmp_path / "engine-only.db"
    AuditStore(other).close()
    assert main(["system", "outstanding", "--db", db_target, "--registry-db", str(other)]) == 1
    assert "not a Mendari registry" in capsys.readouterr().err
