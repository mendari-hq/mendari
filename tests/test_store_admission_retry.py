# SPDX-License-Identifier: Apache-2.0
"""An author's signed archive, copy and edit each admit exactly one original draft."""

from __future__ import annotations

import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from mendari.core import failpoints
from mendari.core.agent import load_agent
from mendari.core.db import repeatable
from mendari.core.idempotency import IdempotencyKeys, KeyRow, claimed
from mendari.errors import StoreBusy
from mendari.hub import archive
from mendari.server.app import create_app
from mendari.server.auth import person_id
from tests.conftest import DASHBOARD, TRIAGE_DIR, member
from tests.support.registry import HTTPS, ROUTER_RULES
from tests.test_auth import IDP
from tests.test_store_admin_retry import (
    HEADER,
    KEY,
    REPLAY,
    SUB,
    VERSIONS,
    agents,
    business,
    gone,
    operator,
    same,
)
from tests.test_store_jobs import _copy
from tests.test_store_uploads import ORG_A, ORG_B, TRIAGE, Store, agent_dir, store_world
from tests.test_store_uploads import world as world

CASES = {
    "upload_archive": (VERSIONS, "upload"),
    "copy_agent": ("/api/store/copies", "copy"),
    "edit_version": (VERSIONS + "/{digest}/edits", "edit"),
}
MARKER = "synthetic-replacement-never-in-key"


@dataclass
class Admission:
    operation: str
    headers: dict[str, str]
    args: dict[str, Any]

    @property
    def path(self) -> str:
        return CASES[self.operation][0].format(**self.args)

    def send(self, client: TestClient, key: str | None = KEY, **changes: Any) -> Any:
        headers = dict(self.headers)
        if key is not None:
            headers[HEADER] = key
        request: dict[str, Any] = {"url": self.path, "headers": headers}
        if self.operation == "upload_archive":
            request["content"] = self.args["archive"]
        else:
            request["json"] = {k: v for k, v in self.args.items() if k != "digest"}
        return client.post(**{**request, **changes})


def admission(world: Store, operation: str) -> Admission:
    who = operator(world)
    if operation == "upload_archive":
        data = archive.build(load_agent(agent_dir(world.tmp)), world.key)
        return Admission(operation, who, {"archive": data})
    if operation == "copy_agent":
        return Admission(operation, who, {"agent": TRIAGE.id, "name": "fresh-copy"})
    assert operation == "edit_version"
    parent = _copy(world)
    rules = (TRIAGE_DIR / ROUTER_RULES).read_text()
    files = [
        {"path": ROUTER_RULES, "content": rules + "\n# first\n"},
        {"path": ROUTER_RULES, "content": rules + f"\n# {MARKER}\n"},
    ]
    return Admission(operation, who, {"digest": parent, "files": files})


def usage(world: Store) -> dict[str, int]:
    with world.db._db.snapshot() as db:
        row = db.one(
            "SELECT SUM(uploads) AS uploads, SUM(bytes) AS bytes FROM store_usage WHERE org = ?",
            (ORG_A,),
        )
        assert row
        return {k: int(v or 0) for k, v in row.items()}


def only_key(world: Store) -> dict[str, Any]:
    (row,) = business(world)["idempotency_keys"]
    return row


def one_draft(world: Store, call: Admission, before: int, response: Any) -> None:
    assert response.status_code == 201, response.text
    body = response.json()
    saved = business(world)
    row = only_key(world)
    template, source = CASES[call.operation]
    assert row["state"] == "committed" and row["status"] == 201
    assert row["route"] == "POST " + template and row["parts"] == 1
    assert row["org"] == ORG_A and row["principal"] == person_id(IDP, SUB)
    ident = row["ids"].split()[0]
    assert UUID(ident).version == 4
    (version,) = [v for v in saved["store_versions"] if v["digest"] == body["digest"]]
    assert version["id"] == ident
    (event,) = saved["audit_events"][before:]
    assert event["event"] == "store_version.created"
    assert event["decision_id"] == f"store_version:{ident}"
    assert body["source"] == source and body["state"] == "draft"
    assert body["created_at"] == body["state_at"] == version["created_at"]
    assert body["created_by"] == row["principal"]
    assert body["parent_digest"] == call.args.get("digest")
    assert usage(world)["uploads"] == len(saved["store_versions"])
    assert all(
        value not in json.dumps(row)
        for value in (KEY, MARKER, "session=", "fresh-copy", ROUTER_RULES, TRIAGE.id)
    )
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("operation", CASES)
def test_only_the_same_request_gets_the_original_detail_after_withdrawal_and_purge(
    world: Store, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, operation)
    before = len(business(world)["audit_events"])
    first = call.send(world.client)
    one_draft(world, call, before, first)
    body = first.json()
    store = agents(world)
    if operation == "edit_version":
        assert MARKER.encode() in store.files(ORG_A, body["digest"])[ROUTER_RULES]
        assert MARKER.encode() not in store.files(ORG_A, call.args["digest"])[ROUTER_RULES]
        different = call.send(world.client, json={"files": call.args["files"][::-1]})
        assert call.send(world.client, url=f"{VERSIONS}/other/edits").status_code == 422
    elif operation == "upload_archive":
        different = call.send(world.client, content=call.args["archive"] + b"\0")
    else:
        assert body["copied_from"] == {
            "id": TRIAGE.id,
            "version": TRIAGE.version,
            "digest": TRIAGE.digest,
        }
        different = call.send(world.client, json={**call.args, "name": "other"})
    assert different.status_code == 422 and different.json()["error"] == "KeyMismatch"
    assert call.send(world.client, params={"extra": "value"}).status_code == 422
    for key in (None, "fresh"):
        duplicate = call.send(world.client, key)
        assert duplicate.status_code == 409 and "retry-after" not in duplicate.headers
        assert REPLAY not in duplicate.headers
    if operation == "upload_archive":
        store.revoke_key(ORG_A, archive.key_id(world.key.public_key()), by="operator")
    if operation == "edit_version":
        store.withdraw(ORG_A, call.args["digest"], by="author")
    store.withdraw(ORG_A, body["digest"], by="author")
    assert store.purge(now=datetime.now(UTC) + timedelta(days=31)) > 0
    saved, totals = business(world), usage(world)

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("a committed retry touched files, authorization to sign or admission")

    for name in ("load", "files", "admit", "trusted", "_keep_files"):
        monkeypatch.setattr(store, name, unexpected)
    monkeypatch.setattr(archive, "verify", unexpected)
    monkeypatch.setattr(archive, "agent_files", unexpected)
    same(first, call.send(world.client, f'"{KEY}"'), 201)
    assert business(world) == saved and usage(world) == totals
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("operation", CASES)
def test_permission_person_organization_and_request_headers_still_apply(
    world: Store, operation: str
) -> None:
    call = admission(world, operation)
    authority = world.db.membership_in_force(person_id(IDP, SUB), ORG_A)
    assert authority
    first = call.send(world.client)
    assert first.status_code == 201, first.text
    base = [*call.headers.items(), (HEADER, KEY)]
    for headers, status in (
        ([*call.headers.items(), (HEADER, 'bad"key')], 400),
        ([*base, (HEADER, "second")], 400),
        (base + [("x-mendari-org", ORG_A)] * 2, 400),
        ([*base, ("x-mendari-org", ORG_B)], 409),
        ([*base, ("x-mendari-principal", "changed")], 409),
        (base + [("x-mendari-principal", person_id(IDP, SUB))] * 2, 409),
        ([*base, ("content-type", "text/plain")], 422),
    ):
        denied = call.send(world.client, headers=headers)
        assert denied.status_code == status and KEY not in denied.text
        assert REPLAY not in denied.headers
    another = member(world.db, org=ORG_A, roles=["agent_author"], sub="another")
    assert call.send(world.client, headers={**another, HEADER: KEY}).status_code == 409
    other = call.send(world.client, headers={**operator(world, ORG_B), HEADER: KEY})
    assert (
        other.status_code
        == {"copy_agent": 201, "upload_archive": 422, "edit_version": 404}[operation]
    )
    assert REPLAY not in other.headers
    world.db.set_membership_roles(authority["id"], ["viewer"], org=ORG_A, changed_by="test")
    denied = call.send(world.client)
    assert denied.status_code == 403 and REPLAY not in denied.headers
    assert first.json()["digest"] not in denied.text


@pytest.mark.parametrize("operation", CASES)
def test_two_keys_cannot_admit_the_same_version_twice(world: Store, operation: str) -> None:
    call = admission(world, operation)
    before = usage(world)["uploads"]
    start = Barrier(2)

    def competing(key: str) -> Any:
        start.wait(timeout=15)
        return call.send(world.client, key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = sorted(pool.map(competing, (KEY, "other")), key=lambda r: r.status_code)
    assert [r.status_code for r in replies] == [201, 409]
    assert all(REPLAY not in r.headers and "retry-after" not in r.headers for r in replies)
    assert usage(world)["uploads"] == before + 1
    rows = business(world)["idempotency_keys"]
    assert sum(r["state"] == "committed" for r in rows) == 1
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("operation", CASES)
def test_reservation_precedes_staging_and_takeover_reuses_the_original_id(
    world: Store, operation: str, monkeypatch: pytest.MonkeyPatch, db_target: str
) -> None:
    call = admission(world, operation)
    store = agents(world)
    before = len(business(world)["audit_events"])
    staged, resume = Event(), Event()
    keep = store._keep_files

    def wait_after_files(files: Mapping[str, bytes]) -> None:
        keep(files)
        staged.set()
        assert resume.wait(20)

    monkeypatch.setattr(store, "_keep_files", wait_after_files)
    with (
        TestClient(create_app(db_path=db_target), base_url=HTTPS, headers=DASHBOARD) as second,
        ThreadPoolExecutor(max_workers=1) as thread,
    ):
        stale = thread.submit(call.send, world.client)
        try:
            assert staged.wait(20)
            reserved = only_key(world)
            assert reserved["state"] == "reserved"
            conflict = call.send(second)
            assert conflict.status_code == 409 and 1 <= int(conflict.headers["retry-after"]) <= 30
            with world.db._db.session(exclusive=False, counter=True) as db:
                db.all("UPDATE idempotency_keys SET lease_until = 0")
            winner = call.send(second)
            assert winner.status_code == 201, winner.text
        finally:
            resume.set()
        same(winner, stale.result(timeout=20), 201)
    committed = only_key(world)
    assert committed["generation"] == 1 and committed["claim"] != reserved["claim"]
    assert committed["ids"].split()[0] == reserved["ids"].split()[0]
    one_draft(world, call, before, winner)


def test_copy_pins_the_served_source_before_reading_files_and_across_a_restart(
    world: Store, monkeypatch: pytest.MonkeyPatch, db_target: str
) -> None:
    root = agent_dir(world.tmp, "local/copy-source")
    source = load_agent(root)
    call = Admission("copy_agent", operator(world), {"agent": source.id, "name": "target"})

    def server() -> TestClient:
        return TestClient(
            create_app(db_path=db_target, agents_paths=[root]), base_url=HTTPS, headers=DASHBOARD
        )

    def busy(*args: Any) -> None:
        assert only_key(world)["state"] == "reserved"
        raise StoreBusy("row")

    with server() as first, monkeypatch.context() as patch:
        patch.setattr(archive, "agent_files", busy)
        refused = call.send(first)
        assert refused.status_code == 503 and "retry-after" in refused.headers
    reservation = only_key(world)
    assert reservation["state"] == "released"
    rules = root / ROUTER_RULES
    original = rules.read_bytes()
    rules.write_bytes(original + b"\n# new deployment\n")
    with server() as changed, monkeypatch.context() as patch:
        patch.setattr(archive, "agent_files", lambda *_: pytest.fail("copied a new source"))
        for _ in range(2):
            refused = call.send(changed)
            assert refused.status_code == 409 and "retry-after" not in refused.headers
            assert not business(world)["store_versions"]
    rules.write_bytes(original)
    with server() as restored:
        first_answer = call.send(restored)
        assert first_answer.status_code == 201, first_answer.text
        assert first_answer.json()["copied_from"]["digest"] == source.digest
    assert only_key(world)["ids"].split()[0] == reservation["ids"].split()[0]
    rules.write_bytes(original + b"\n# subsequent deployment\n")
    with server() as later:
        same(first_answer, call.send(later), 201)


def test_withdrawn_author_key_is_rechecked_after_file_staging(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, "upload_archive")
    store = agents(world)
    keep = store._keep_files

    def revoke(files: Mapping[str, bytes]) -> None:
        keep(files)
        store.revoke_key(ORG_A, archive.key_id(world.key.public_key()), by="operator")

    monkeypatch.setattr(store, "_keep_files", revoke)
    denied = call.send(world.client)
    assert denied.status_code == 422 and "key" in denied.text
    assert not business(world)["store_versions"] and usage(world)["uploads"] == 0
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("operation", CASES)
def test_before_and_after_the_effect_commit_and_a_process_restart(
    world: Store, operation: str, db_target: str
) -> None:
    call = admission(world, operation)
    before = len(business(world)["audit_events"])
    attempted: list[str] = []

    def writing(name: str, info: Mapping[str, Any]) -> None:
        # SQLite takes the same writer lock to stage unchained file bytes.
        if claimed() is not None and "INSERT INTO audit_events" in info["sql"]:
            attempted.append(name)

    def cut(name: str, info: Mapping[str, Any]) -> None:
        if attempted == ["db.statement.before"]:
            attempted.append(name)
            raise StoreBusy("statement")

    for point in ("db.commit.before", "db.commit.after"):
        attempted.clear()
        with failpoints.install({"db.statement.before": writing, point: cut}):
            lost = call.send(world.client)
        assert attempted == ["db.statement.before", point]
        assert lost.status_code == 503 or lost.headers.get(REPLAY) == "true", lost.text
        if point.endswith("before"):
            assert "retry-after" in lost.headers
            assert len(business(world)["audit_events"]) == before
            reservation = only_key(world)
            assert reservation["state"] == "released"
    with TestClient(create_app(db_path=db_target), base_url=HTTPS, headers=DASHBOARD) as restarted:
        replay = call.send(restarted)
        assert replay.headers.get(REPLAY) == "true", replay.text
        one_draft(world, call, before, replay)


def test_a_missing_or_substituted_result_never_causes_a_new_admission(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, "copy_agent")
    assert call.send(world.client).status_code == 201
    key = only_key(world)
    other = call.send(world.client, "two", json={**call.args, "name": "second-copy"})
    assert other.status_code == 201
    alternative = next(
        row for row in business(world)["idempotency_keys"] if row["key_hash"] != key["key_hash"]
    )
    monkeypatch.setattr(agents(world), "admit", lambda *a, **k: pytest.fail("repeated admission"))
    for column, value in (
        ("ids", "bad"),
        ("ids", alternative["ids"]),
        ("route", "POST /api/store/keys"),
        ("result_kind", "store_key.added"),
        ("status", 200),
        ("parts", 2),
    ):
        with world.db._db.session(exclusive=False, counter=True) as db:
            db.all(
                f"UPDATE idempotency_keys SET {column} = ? WHERE key_hash = ?",
                (value, key["key_hash"]),
            )
        gone(call.send(world.client))
        with world.db._db.session(exclusive=False, counter=True) as db:
            db.all(
                f"UPDATE idempotency_keys SET {column} = ? WHERE key_hash = ?",
                (key[column], key["key_hash"]),
            )
    with world.db._db.session(exclusive=True) as db:
        db.all(
            "UPDATE store_versions SET validation = '[] ' WHERE id = ?", (key["ids"].split()[0],)
        )
    gone(call.send(world.client))


def test_a_key_on_an_incomplete_store_request_commits_nothing(world: Store) -> None:
    who = operator(world)
    before = business(world)
    for path, status in (("uploads/missing/complete", 404), ("datasets", 422)):
        target = "/api/store/" + path
        assert world.client.post(target, headers=who, json={}).status_code == status
        for _ in range(2):
            reply = world.client.post(target, headers={**who, HEADER: KEY + path[:3]}, json={})
            assert reply.status_code == status
            assert REPLAY not in reply.headers
    # The last route without a replay still refuses a supplied key before dispatch.
    pending = world.client.post(
        "/api/store/jobs/missing/advance", headers={**who, HEADER: KEY}, json={}
    )
    assert pending.status_code == 400
    after = business(world)
    assert all(row["state"] == "released" for row in after.pop("idempotency_keys"))
    assert before.pop("idempotency_keys") == []
    assert after == before


def test_copy_never_labels_replaced_disk_files_with_the_installed_digest(
    world: Store, db_target: str
) -> None:
    root = agent_dir(world.tmp, "local/source")
    call = Admission("copy_agent", operator(world), {"agent": "local/source", "name": "target"})
    with TestClient(
        create_app(db_path=db_target, agents_paths=[root]), base_url=HTTPS, headers=DASHBOARD
    ) as client:
        rules = root / ROUTER_RULES
        original = rules.read_bytes()
        for changed in (original + b"\n# changed\n", original + b"\0"):
            rules.write_bytes(changed)
            refused = call.send(client)
            assert refused.status_code == 409 and "retry-after" not in refused.headers
        (root / "agent.yaml").unlink()
        assert call.send(client).status_code == 409
    assert not business(world)["store_versions"] and usage(world)["uploads"] == 0


def test_purge_between_staging_and_admission_keeps_the_reserved_id_and_charges_once(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, "upload_archive")
    store = agents(world)
    before = len(business(world)["audit_events"])
    keep = store._keep_files
    versions: list[str] = []

    def purge_once(files: Mapping[str, bytes]) -> None:
        keep(files)
        versions.append(only_key(world)["ids"].split()[0])
        if len(versions) == 1:
            assert store.purge(orphans=True) == len(files) > 0

    monkeypatch.setattr(store, "_keep_files", purge_once)
    first = call.send(world.client)
    one_draft(world, call, before, first)
    assert versions == [only_key(world)["ids"].split()[0]] * 2
    files = store.files(ORG_A, first.json()["digest"])
    assert usage(world)["bytes"] == sum(map(len, set(files.values())))
    same(first, call.send(world.client), 201)


@pytest.mark.parametrize("move", ["parent", "quota"])
def test_the_last_opening_still_rejects_a_changed_parent_or_exhausted_quota(
    world: Store, move: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, "edit_version")
    store = agents(world)
    keep = store._keep_files
    before = usage(world)
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_uploads=2")

    def change(files: Mapping[str, bytes]) -> None:
        keep(files)
        if move == "parent":
            store.withdraw(ORG_A, call.args["digest"], by="another")
        else:
            monkeypatch.setattr(store, "_keep_files", keep)
            # This competing author has a separate request and claim context.
            with ThreadPoolExecutor(max_workers=1) as thread:
                thread.submit(_copy, world, name="last-slot").result(timeout=15)

    monkeypatch.setattr(store, "_keep_files", change)
    stopped = call.send(world.client)
    assert stopped.status_code == (422 if move == "parent" else 429), stopped.text
    assert all(v["source"] != "edit" for v in business(world)["store_versions"])
    assert usage(world)["uploads"] == before["uploads"] + int(move == "quota")
    assert only_key(world)["state"] == "released" and world.db.verify()["ok"]


def test_replay_costs_no_rate_or_quota_unit_even_at_the_limit(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on, store=1/h:1")
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_uploads=1")
    with contextmanager(store_world)(db_target, tmp_path, monkeypatch) as world:
        call = admission(world, "copy_agent")
        original = call.send(world.client)
        assert original.status_code == 201, original.text
        same(original, call.send(world.client), 201)
        assert call.send(world.client, "new").status_code == 429

        def busy(*args: Any) -> None:
            raise StoreBusy("row")

        monkeypatch.setattr(IdempotencyKeys, "look_up", busy)
        refused = call.send(world.client)
        assert refused.status_code == 503 and "retry-after" in refused.headers
        assert usage(world)["uploads"] == 1


def test_admission_orders_repeated_values_and_canonicalizes_only_json(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core import idempotency

    call = admission(world, "copy_agent")
    query = (("a", "1"), ("a", "2"))
    first = call.send(world.client, params=query)
    reversed_json = json.dumps(dict(reversed(call.args.items())), indent=1)
    again = world.client.post(
        call.path,
        params=query,
        content=reversed_json,
        headers={**call.headers, HEADER: KEY, "content-type": "application/json"},
    )
    same(first, again, 201)
    assert call.send(world.client, params=query[::-1]).status_code == 422
    for invalid in ({}, {"agent": "unknown", "name": "x"}):
        refused = call.send(world.client, str(len(invalid)), json=invalid)
        assert refused.status_code == (404 if invalid else 422)

    data = admission(world, "upload_archive")
    monkeypatch.setattr(idempotency, "canonical_body", lambda _: pytest.fail("parsed an archive"))
    archive_headers = {**data.headers, HEADER: "bytes", "content-type": "application/octet-stream"}
    written = data.send(world.client, headers=archive_headers)
    same(written, data.send(world.client, "bytes"), 201)
    assert data.send(world.client, "bytes", content=b"{}").status_code == 422


def test_unsettled_or_unverifiable_version_references_never_resume_work(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, "copy_agent")
    store = agents(world)
    with monkeypatch.context() as patch:

        def busy(*args: Any, **kwargs: Any) -> None:
            raise StoreBusy("row")

        patch.setattr(store, "admit", busy)
        assert call.send(world.client).status_code == 503
    key = only_key(world)
    assert key["state"] == "released"
    with world.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET ids = ?", (" ".join(key["ids"].split()[:-1]),))
    gone(call.send(world.client))
    assert not business(world)["store_versions"]
    with world.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET ids = ?", (key["ids"],))
    assert call.send(world.client).status_code == 201
    with world.db._db.session(exclusive=True) as db:
        db.all("UPDATE audit_events SET payload = '{}' WHERE event = 'store_version.created'")
    gone(call.send(world.client))
    assert usage(world)["uploads"] == 1


def test_an_interrupted_attempt_keeps_its_live_reservation_until_a_verified_takeover(
    db_target: str, world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, "upload_archive")

    def stop(name: str, info: Mapping[str, Any]) -> None:
        owner = claimed()
        if owner is not None and owner.answered_ids:
            raise RuntimeError("synthetic interruption")

    with (
        TestClient(
            create_app(db_path=db_target),
            base_url=HTTPS,
            headers=DASHBOARD,
            raise_server_exceptions=False,
        ) as another,
        failpoints.install({"db.commit.before": stop}),
    ):
        assert call.send(another).status_code == 500
    pending = only_key(world)
    assert pending["state"] == "reserved"
    live = call.send(world.client)
    assert live.status_code == 409 and "retry-after" in live.headers
    with world.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET lease_until = 0")

    take = IdempotencyKeys.take_over

    def displace(*args: Any, **kwargs: Any) -> KeyRow:
        taken = take(*args, **kwargs)
        assert taken
        return replace(taken, ids=("unexpected",))

    with monkeypatch.context() as patch:
        patch.setattr(IdempotencyKeys, "take_over", displace)
        patch.setattr(
            archive, "verify", lambda *_: pytest.fail("verified under another owner's id")
        )
        refused = call.send(world.client)
        assert refused.status_code == 409 and "retry-after" in refused.headers
    assert usage(world)["uploads"] == 0
    with world.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET lease_until = 0")
    made = call.send(world.client)
    assert made.status_code == 201
    assert only_key(world)["ids"].split()[0] == pending["ids"].split()[0]


def test_an_expired_lease_cannot_admit_files_even_without_a_successor(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, "copy_agent")
    store = agents(world)
    keep = store._keep_files
    start = business(world)
    staged: list[int] = []

    def expire(files: Mapping[str, bytes]) -> None:
        keep(files)
        staged.append(len(files))
        # Simulated clock advance is not a write made by this request.
        with repeatable(), world.db._db.session(exclusive=False, counter=True) as db:
            db.all("UPDATE idempotency_keys SET lease_until = 0")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_keep_files", expire)
        denied = call.send(world.client)
        assert denied.status_code == 503 and "retry-after" in denied.headers
    assert len(staged) == 1 and usage(world)["uploads"] == 0
    assert business(world)["audit_events"] == start["audit_events"]
    original = only_key(world)
    first = call.send(world.client)
    one_draft(world, call, len(start["audit_events"]), first)
    assert only_key(world)["ids"].split()[0] == original["ids"].split()[0]


def test_a_replay_during_and_after_serving_leaves_the_promotion_alone(world: Store) -> None:
    from tests.test_store_promotion import _promote, _report

    copy = admission(world, "copy_agent")
    made = copy.send(world.client)
    assert made.status_code == 201
    digest = made.json()["digest"]
    promotion = _promote(world, digest, [_report(world, digest)])
    assert promotion.status_code == 201, promotion.text
    store = agents(world)
    for state in ("promoted", "retired"):
        if state == "retired":
            store.retire(ORG_A, promotion.json()["id"], by="governance")
        assert store.version(ORG_A, digest)["state"] == state
        before = business(world)
        same(made, copy.send(world.client), 201)
        assert business(world) == before
    assert world.db.verify()["ok"]


def test_a_key_cannot_select_another_operation_or_an_unrelated_creation(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, "copy_agent")
    first = call.send(world.client)
    assert first.status_code == 201
    who = {**call.headers, HEADER: KEY}
    for wrong in (
        world.client.post(VERSIONS, headers=who, content=b"changed"),
        world.client.delete(f"{VERSIONS}/{first.json()['digest']}", headers=who),
    ):
        assert wrong.status_code == 422 and wrong.json()["error"] == "KeyMismatch"
    assert agents(world).version(ORG_A, first.json()["digest"])["state"] == "draft"
    lookup = IdempotencyKeys.look_up
    seen: list[str] = []

    def miss(keys: IdempotencyKeys, *args: Any) -> KeyRow | None:
        seen.append("lookup")
        return None if len(seen) == 1 else lookup(keys, *args)

    monkeypatch.setattr(IdempotencyKeys, "look_up", miss)
    monkeypatch.setattr(archive, "agent_files", lambda *_: pytest.fail("copied again"))
    same(first, call.send(world.client), 201)
    assert seen and usage(world)["uploads"] == 1
    with world.db._db.session(exclusive=True) as db:
        db.all("DELETE FROM audit_events WHERE event = 'store_version.created'")
    gone(call.send(world.client))


def test_a_reserved_version_can_only_be_used_for_the_original_author(world: Store) -> None:
    from mendari.core.agent_store import StoreError
    from mendari.core.idempotency import Claim, KeyScope, claiming

    owner = Claim(
        world.db.idempotency,
        KeyScope(ORG_A, "alice"),
        "0" * 64,
        "1" * 64,
        "POST /api/store/versions",
        "store_version.created",
    )
    with claiming(owner), pytest.raises(StoreError) as refusal:
        agents(world).admit(ORG_A, {}, by="bob", source="upload")
    assert refusal.value.status == 403
    assert not business(world)["store_versions"]


def test_authoring_keeps_raw_keys_edits_and_detector_matches_out_of_diagnostics(
    world: Store, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    import logging

    from mendari.core import telemetry
    from tests.support.otel_capture import Capture
    from tests.test_store_uploads import SECRET_PHONE

    call = admission(world, "edit_version")
    bad = agent_dir(world.tmp, case={"message": {"body": f"phone {SECRET_PHONE}"}})
    signed = archive.build(load_agent(bad), world.key)
    capture = Capture()
    caplog.set_level(logging.DEBUG)
    capsys.readouterr()
    with telemetry.override(
        tracer_provider=capture.tracer_provider, meter_provider=capture.meter_provider
    ):
        same(call.send(world.client), call.send(world.client), 201)
        refused = world.client.post(
            VERSIONS, headers={**call.headers, HEADER: "private-archive-key"}, content=signed
        )
        assert refused.status_code == 422
        assert refused.json()["phi"]["counts"] == {"phone": 1}
        assert refused.json()["request_id"] == refused.headers["x-request-id"]
    output = capsys.readouterr()
    assert capture.spans and "mendari.idempotency" in capture.text()
    observed = " ".join((output.out, output.err, caplog.text, capture.text(), refused.text))
    keys = business(world)["idempotency_keys"]
    assert {row["state"] for row in keys} == {"released", "committed"}
    for private in (
        KEY,
        "private-archive-key",
        MARKER,
        SECRET_PHONE,
        call.headers["cookie"].split("=")[1],
    ):
        assert private not in observed and private not in json.dumps(keys)
    for row in keys:
        for field in ("claim", "key_hash", "fingerprint", "ids"):
            assert row[field] not in observed


def test_a_lost_signer_revocation_reply_does_not_reopen_uploads_or_hide_a_saved_draft(
    world: Store, db_target: str
) -> None:
    call = admission(world, "upload_archive")
    saved = call.send(world.client)
    assert saved.status_code == 201
    revoke = "/api/store/keys/" + archive.key_id(world.key.public_key())
    who = {**call.headers, HEADER: "revoke-signer"}

    def lose_admin_reply(name: str, info: Mapping[str, Any]) -> None:
        if claimed("store_key.revoked") is not None:
            raise RuntimeError("synthetic lost revocation reply")

    with (
        TestClient(
            create_app(db_path=db_target),
            base_url=HTTPS,
            headers=DASHBOARD,
            raise_server_exceptions=False,
        ) as other,
        failpoints.install({"db.commit.after": lose_admin_reply}),
    ):
        assert other.delete(revoke, headers=who).status_code == 500
    assert not agents(world).trusted(ORG_A)
    previous = world.client.delete(revoke, headers=who)
    assert previous.status_code == 200 and previous.headers[REPLAY] == "true"
    same(saved, call.send(world.client), 201)
    fresh = call.send(world.client, "new-archive")
    assert fresh.status_code == 422 and "author key" in fresh.text
    assert usage(world)["uploads"] == 1 and world.db.verify()["ok"]
