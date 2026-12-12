# SPDX-License-Identifier: Apache-2.0
"""Replay the agent store's five administrative writes against disposable stores."""

from __future__ import annotations

import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Barrier, Event
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari.core import agent_store, failpoints
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore
from mendari.core.idempotency import Claim, IdempotencyKeys, KeyRow, KeyScope, claimed
from mendari.errors import StoreBusy
from mendari.hub import archive
from mendari.server.app import create_app
from mendari.server.auth import person_id
from tests.conftest import DASHBOARD, member
from tests.support.registry import HTTPS, ROUTER_RULES
from tests.test_auth import IDP
from tests.test_store_jobs import _author, _copy
from tests.test_store_promotion import _promoted, _report
from tests.test_store_uploads import ORG_A, ORG_B, Store
from tests.test_store_uploads import world as world

KEYS = "/api/store/keys"
PROMOTIONS = "/api/store/promotions"
VERSIONS = "/api/store/versions"
KEY = "synthetic-store-key-never-echo"
HEADER = "Idempotency-Key"
REPLAY = "Idempotent-Replayed"
COMPLETE = {"complete": True, "unavailable": {}}
SUB = "store-operator"
ROLES = ["admin", "agent_author"]
NOTE = "synthetic private sign-off"
REFERENCE = "synthetic  committee  minutes"
# The promotion case replaces an earlier version of the same agent.
CASES = {
    "add_store_key": ("POST", KEYS, 201, ["store_key.added"]),
    "revoke_store_key": ("DELETE", KEYS + "/{key_id}", 200, ["store_key.revoked"]),
    "promote_version": (
        "POST",
        PROMOTIONS,
        201,
        ["store_version.retired", "store_version.promoted"],
    ),
    "retire_promotion": (
        "POST",
        PROMOTIONS + "/{promotion_id}/retire",
        200,
        ["store_version.retired"],
    ),
    "withdraw_version": ("DELETE", VERSIONS + "/{digest}", 200, ["store_version.withdrawn"]),
}


@dataclass
class Call:
    operation: str
    headers: dict[str, str]
    params: dict[str, str] = field(default_factory=dict)
    body: dict[str, Any] | None = None

    @property
    def path(self) -> str:
        return CASES[self.operation][1].format(**self.params)

    def send(self, client: TestClient, key: str | None = KEY, **changes: Any) -> Any:
        headers = {**self.headers, HEADER: key} if key is not None else self.headers
        request = {
            "method": CASES[self.operation][0],
            "url": self.path,
            "json": self.body,
            "headers": headers,
        }
        return client.request(**{**request, **changes})


def agents(world: Store) -> AgentStore:
    server: Any = world.client.app
    store: AgentStore = server.state.agent_store
    return store


def operator(world: Store, org: str = ORG_A) -> dict[str, str]:
    return member(world.db, org=org, roles=ROLES, sub=SUB)


def promote(world: Store, who: dict[str, str], digest: str) -> Call:
    report = _report(world, digest)
    return Call(
        "promote_version",
        who,
        body={
            "version": digest,
            "reports": [report, report],
            "reference": REFERENCE,
            "note": NOTE,
            "automate": True,
        },
    )


def edit(world: Store, digest: str) -> str:
    rules = agents(world).files(ORG_A, digest)[ROUTER_RULES].decode()
    made = world.client.post(
        f"{VERSIONS}/{digest}/edits",
        json={"files": [{"path": ROUTER_RULES, "content": rules + "\n# edited\n"}]},
        headers=_author(world),
    )
    assert made.status_code == 201, made.text
    return str(made.json()["digest"])


def prepare(world: Store, operation: str) -> Call:
    who = operator(world)
    if operation == "add_store_key":
        return Call(operation, who, body={"public_pem": archive.generate_key()[1].decode()})
    if operation == "revoke_store_key":
        return Call(operation, who, {"key_id": archive.key_id(world.key.public_key())})
    if operation == "withdraw_version":
        return Call(operation, who, {"digest": _copy(world)})
    first, _, promotion = _promoted(world)
    if operation == "promote_version":
        return promote(world, who, edit(world, first))
    assert operation == "retire_promotion"
    return Call(operation, who, {"promotion_id": promotion})


def business(world: Store) -> dict[str, list[dict[str, Any]]]:
    with world.db._db.snapshot() as db:
        return {
            table: db.all(f"SELECT * FROM {table} ORDER BY 1")
            for table in (
                "store_keys",
                "store_promotions",
                "store_versions",
                "audit_events",
                "idempotency_keys",
            )
        }


def same(first: Any, again: Any, status: int) -> None:
    assert first.status_code == again.status_code == status, (first.text, again.text)
    assert REPLAY not in first.headers and again.headers[REPLAY] == "true"
    assert first.headers["content-type"] == again.headers["content-type"] == "application/json"
    assert "replay" not in first.json()
    assert again.json() == {**first.json(), "replay": COMPLETE}


def committed(world: Store, before: int, operation: str) -> None:
    method, path, status, events = CASES[operation]
    data = business(world)
    assert [e["event"] for e in data["audit_events"][before:]] == events
    (row,) = data["idempotency_keys"]
    assert row["org"] == ORG_A and row["principal"] == person_id(IDP, SUB)
    assert row["route"] == f"{method} {path}" and row["state"] == "committed"
    assert row["status"] == status and row["parts"] == 1
    for sentinel in (KEY, NOTE, "committee", "BEGIN PUBLIC KEY", "session="):
        assert sentinel not in json.dumps(row)
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("operation", CASES)
def test_replays_require_the_original_request_and_current_membership(
    world: Store, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = prepare(world, operation)
    authority = world.db.membership_in_force(person_id(IDP, SUB), ORG_A)
    assert authority
    client = world.client
    before = len(business(world)["audit_events"])
    _, _, status, _ = CASES[operation]
    for invalid in ([(HEADER, 'bad"key')], [(HEADER, KEY), (HEADER, "also")]):
        denied = call.send(client, headers=[*call.headers.items(), *invalid])
        assert denied.status_code == 400 and KEY not in denied.text
    first = call.send(client)
    assert first.status_code == status, first.text
    same(first, call.send(client, f'"{KEY}"'), status)
    kept = business(world)
    assert call.send(client, params={"different": "1"}).status_code == 422
    assert call.send(client, json={**(call.body or {}), "extra": True}).status_code == 422
    if call.params:
        assert (
            call.send(
                client, url=call.path.replace(next(iter(call.params.values())), "other")
            ).status_code
            == 422
        )
    other = ("DELETE", VERSIONS + "/absent") if not call.params else ("POST", KEYS)
    assert call.send(client, method=other[0], url=other[1]).status_code == 422
    # Both another key and a plain request face the ordinary mutable precondition.
    for key in ("fresh", None):
        refused = call.send(client, key)
        assert refused.status_code == 409 and REPLAY not in refused.headers
    assert business(world) == kept

    # Two requests passed admission before either committed. The second now
    # sees a revoked key, changed draft state or existing promotion.
    lookup = IdempotencyKeys.look_up
    seen: list[str] = []

    def missed(keys: IdempotencyKeys, scope: KeyScope, hashed: str) -> KeyRow | None:
        seen.append(hashed)
        return None if len(seen) == 1 else lookup(keys, scope, hashed)

    monkeypatch.setattr(IdempotencyKeys, "look_up", missed)
    same(first, call.send(client), status)
    assert len(seen) >= 2 and business(world) == kept
    committed(world, before, operation)

    other_person = member(world.db, org=ORG_A, roles=ROLES, sub="another")
    assert call.send(client, headers={**other_person, HEADER: KEY}).status_code == 409
    another = call.send(client, headers={**operator(world, ORG_B), HEADER: KEY})
    assert another.status_code == (201 if operation == "add_store_key" else 404)
    assert REPLAY not in another.headers
    world.db.set_membership_roles(authority["id"], ["viewer"], org=ORG_A, changed_by="test")
    refused = call.send(client)
    assert refused.status_code == 403 and REPLAY not in refused.headers and NOTE not in refused.text


@pytest.mark.parametrize("operation", CASES)
def test_two_callers_commit_one_effect_and_one_key(world: Store, operation: str) -> None:
    call = prepare(world, operation)
    before = len(business(world)["audit_events"])
    gate = Barrier(2)

    def together() -> Any:
        gate.wait(timeout=10)
        return call.send(world.client)

    with ThreadPoolExecutor(max_workers=2) as pool:
        work = [pool.submit(together) for _ in range(2)]
        first, second = sorted([f.result() for f in work], key=lambda r: REPLAY in r.headers)
    same(first, second, CASES[operation][2])
    committed(world, before, operation)


@pytest.mark.parametrize("operation", CASES)
def test_loss_either_side_of_the_effect_commit_then_restart(
    world: Store, operation: str, db_target: str
) -> None:
    call = prepare(world, operation)
    before = business(world)
    hits: list[str] = []
    backend = agents(world).store._db

    def opened(name: str, info: Mapping[str, Any]) -> None:
        if info["backend"] is backend and info["lock"] and claimed() is not None:
            hits.append(name)

    def cut(name: str, info: Mapping[str, Any]) -> None:
        if hits == ["db.session.open"]:
            hits.append(name)
            raise StoreBusy("statement")

    for point in ("db.commit.before", "db.commit.after"):
        hits.clear()
        with failpoints.install({"db.session.open": opened, point: cut}):
            lost = call.send(world.client)
        assert hits == ["db.session.open", point]
        assert lost.status_code == 503 or lost.headers.get(REPLAY) == "true", lost.text
        if point.endswith("before"):
            assert business(world) == before
    kept = business(world)
    with TestClient(create_app(db_path=db_target), base_url=HTTPS, headers=DASHBOARD) as restarted:
        replay = call.send(restarted)
        assert replay.status_code == CASES[operation][2] and replay.headers[REPLAY] == "true"
        assert replay.json()["replay"] == COMPLETE
    assert business(world) == kept
    committed(world, len(before["audit_events"]), operation)


@pytest.mark.parametrize("operation", CASES)
def test_losing_the_final_guard_discards_all_tentative_changes(
    world: Store, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate a conflicting key arriving after admission and the locked opening."""
    call = prepare(world, operation)
    winner = Call(
        "add_store_key", call.headers, body={"public_pem": archive.generate_key()[1].decode()}
    )
    assert winner.send(world.client).status_code == 201
    before = business(world)
    lookup = IdempotencyKeys.look_up
    steps: list[str] = []

    def missed(keys: IdempotencyKeys, scope: KeyScope, hashed: str) -> KeyRow | None:
        if not steps:
            steps.append("admission")
            return None
        return lookup(keys, scope, hashed)

    def late(claim: Claim, row: Mapping[str, Any]) -> None:
        assert row["key_hash"] == claim.key_hash
        steps.append("opening")

    monkeypatch.setattr(IdempotencyKeys, "look_up", missed)
    monkeypatch.setattr(Claim, "check_opening", late)
    refused = call.send(world.client)
    assert refused.status_code == 422 and refused.json()["error"] == "KeyMismatch", refused.text
    assert steps == ["admission", "opening"]
    assert business(world) == before and world.db.verify()["ok"]


def test_registration_at_the_limit_then_revocation_does_not_change_the_answer(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_store, "MAX_KEYS", 2)
    add = prepare(world, "add_store_key")
    first = add.send(world.client)
    assert first.status_code == 201
    same(first, add.send(world.client), 201)
    overflow = add.send(
        world.client, "new", json={"public_pem": archive.generate_key()[1].decode()}
    )
    assert overflow.status_code == 409 and "at most" in overflow.text
    revoke = Call("revoke_store_key", add.headers, {"key_id": first.json()["key_id"]})
    end = revoke.send(world.client, "end")
    assert end.status_code == 200
    same(first, add.send(world.client), 201)
    assert first.json()["revoked_at"] is None
    same(end, revoke.send(world.client, "end"), 200)
    registered = {item["key_id"]: item for item in agents(world).keys(ORG_A)}
    assert registered[first.json()["key_id"]]["revoked_at"] == end.json()["revoked_at"]
    assert world.db.verify()["ok"]


def test_promotions_are_as_first_reported_after_replacement_and_repromotion(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = operator(world)
    store = agents(world)
    digest = _copy(world)
    original = promote(world, who, digest)
    replacement = promote(world, who, edit(world, digest))
    # A later read of a promotion could return a retirement that followed this commit.
    monkeypatch.setattr(store, "promotion", lambda *_: pytest.fail("read after commit"))
    first = original.send(world.client)
    second = replacement.send(world.client, "replace")
    assert first.status_code == second.status_code == 201, (first.text, second.text)
    assert first.json()["retired_at"] is first.json()["retired_by"] is None
    assert first.json()["reference"] == "synthetic committee minutes"
    assert first.json()["note"] == NOTE and len(first.json()["reports"]) == 1
    same(first, original.send(world.client), 201)
    assert store.promoted(ORG_A)[first.json()["agent_id"]][1] == second.json()["id"]
    retire = Call("retire_promotion", who, {"promotion_id": second.json()["id"]})
    end = retire.send(world.client, "end")
    assert end.status_code == 200
    again = replacement.send(world.client, "fresh")
    assert again.status_code == 201 and again.json()["id"] != second.json()["id"]
    before = business(world)
    monkeypatch.setattr(store, "_forget", lambda *_: pytest.fail("cache changed on replay"))
    monkeypatch.setattr(store, "load", lambda *_: pytest.fail("agent loaded on replay"))
    for call, key, started in (
        (original, KEY, first),
        (replacement, "replace", second),
        (retire, "end", end),
    ):
        same(started, call.send(world.client, key), started.status_code)
    assert store.promoted(ORG_A)[first.json()["agent_id"]][1] == again.json()["id"]
    assert business(world) == before and world.db.verify()["ok"]
    live = [p for p in store.promotions(ORG_A) if p["retired_at"] is None]
    assert live == [again.json()]


def gone(response: Any) -> None:
    assert response.status_code == 410 and response.json()["error"] == "KeyGone", response.text
    assert "Retry-After" not in response.headers and REPLAY not in response.headers


def test_unknown_result_and_changed_person_are_never_an_authorized_replay(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = prepare(world, "add_store_key")
    client = world.client
    first = call.send(client)
    assert first.status_code == 201
    pinned = [*call.headers.items(), (HEADER, KEY)]
    for name, value, status in (
        ("x-mendari-org", "elsewhere", 409),
        ("x-mendari-principal", "changed", 409),
        ("content-type", "text/plain", 422),
    ):
        blocked = call.send(client, headers=[*pinned, (name, value)])
        assert blocked.status_code == status and REPLAY not in blocked.headers
    assert call.send(client, headers=pinned + [("x-mendari-org", ORG_A)] * 2).status_code == 400
    original = business(world)
    (row,) = original["idempotency_keys"]
    subject, _, digest, binding = row["ids"].split()
    for column, wrong in (
        ("route", "POST /api/holds"),
        ("result_kind", "decision"),
        ("parts", 2),
        ("status", 204),
        ("ids", "invalid"),
        ("ids", row["ids"].replace(subject, "store_key:malformed")),
        ("ids", row["ids"].replace(digest, "0" * 64)),
        ("ids", row["ids"].replace(binding, "0" * 64)),
    ):
        with world.db._db.session(exclusive=False, counter=True) as db:
            db.all(f"UPDATE idempotency_keys SET {column} = ?", (wrong,))
        gone(call.send(client))
        with world.db._db.session(exclusive=False, counter=True) as db:
            db.all(f"UPDATE idempotency_keys SET {column} = ?", (row[column],))
    with world.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET state = 'released'")
    unsettled = call.send(client)
    assert unsettled.status_code == 503 and "Retry-After" in unsettled.headers
    with world.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET state = 'committed'")
    same(first, call.send(client), 201)

    def busy(*args: Any) -> None:
        raise StoreBusy("row")

    monkeypatch.setattr(IdempotencyKeys, "look_up", busy)
    blocked = call.send(client)
    assert blocked.status_code == 503 and "Retry-After" in blocked.headers
    assert business(world) == original


@pytest.mark.parametrize(
    "operation, table, column",
    [
        ("add_store_key", "store_keys", "added_at"),
        ("revoke_store_key", "store_keys", "revoked_at"),
        ("withdraw_version", "store_versions", "state_at"),
        ("promote_version", "store_promotions", "note"),
        ("retire_promotion", "store_promotions", "retired_by"),
    ],
)
def test_replay_requires_both_original_business_fields_and_every_event(
    world: Store, operation: str, table: str, column: str
) -> None:
    call = prepare(world, operation)
    start = len(business(world)["audit_events"])
    first = call.send(world.client)
    assert first.status_code == CASES[operation][2]
    saved = business(world)
    for event in saved["audit_events"][start:]:
        with world.db._db.session(exclusive=True) as db:
            db.all("UPDATE audit_events SET payload = '{}' WHERE seq = ?", (event["seq"],))
        gone(call.send(world.client))
        with world.db._db.session(exclusive=True) as db:
            db.all(
                "UPDATE audit_events SET payload = ? WHERE seq = ?",
                (event["payload"], event["seq"]),
            )
    with world.db._db.session(exclusive=True) as db:
        db.all(f"UPDATE {table} SET org = ?", (ORG_B,))
    gone(call.send(world.client))
    with world.db._db.session(exclusive=True) as db:
        db.all(f"UPDATE {table} SET org = ?", (ORG_A,))
        db.all(f"UPDATE {table} SET {column} = 'substitute'")
    damaged = call.send(world.client)
    gone(damaged)
    assert "substitute" not in damaged.text
    if table == "store_promotions":
        with world.db._db.session(exclusive=True) as db:
            db.all("UPDATE store_promotions SET authors = 'invalid-json'")
        gone(call.send(world.client))
    assert business(world)["audit_events"] == saved["audit_events"]


def test_swapped_references_even_for_the_same_approver_and_request_are_refused(
    world: Store,
) -> None:
    call = promote(world, operator(world), _copy(world))
    original = call.send(world.client)
    assert original.status_code == 201
    (saved,) = business(world)["idempotency_keys"]
    agents(world).retire(ORG_A, original.json()["id"], by="another")
    replacement = call.send(world.client, "new")
    assert replacement.status_code == 201 and replacement.json()["id"] != original.json()["id"]
    with world.db._db.session(exclusive=False, counter=True) as db:
        db.all(
            "UPDATE idempotency_keys SET ids = (SELECT ids FROM idempotency_keys "
            "WHERE key_hash <> ?) WHERE key_hash = ?",
            (saved["key_hash"], saved["key_hash"]),
        )
    before = business(world)
    gone(call.send(world.client))
    same(replacement, call.send(world.client, "new"), 201)
    assert business(world) == before and world.db.verify()["ok"]


def test_keyed_promotion_still_checks_authorship_and_reports_before_any_claim(world: Store) -> None:
    who = operator(world)
    digest = _copy(world)
    call = promote(world, who, digest)
    assert call.body
    own = world.client.post(
        "/api/store/copies", headers=who, json={"agent": "mendari-test/triage", "name": "mine"}
    ).json()["digest"]
    assert call.send(world.client, json={**call.body, "version": own}).status_code == 403
    assert call.send(world.client, json={**call.body, "reports": ["absent"]}).status_code == 422
    assert not business(world)["idempotency_keys"]
    same(call.send(world.client), call.send(world.client), 201)


@pytest.mark.parametrize("operation", ["promote_version", "retire_promotion"])
def test_recovering_our_own_commit_refreshes_serving_once(
    world: Store, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """The process that made a change must serve it even if the store's reply was lost."""
    from mendari.server import serving

    call = prepare(world, operation)
    store = agents(world)
    monkeypatch.setattr(serving, "HOLD_SECONDS", 3600)
    viewer = world.as_(ORG_A, "viewer")
    agent_id = f"{ORG_A}/inbox-router"

    def served() -> str | None:
        listed = world.client.get("/api/agents", headers=viewer).json()
        return next((a["digest"] for a in listed if a["id"] == agent_id), None)

    assert served() is not None
    lost: list[str] = []

    def opened(name: str, info: Mapping[str, Any]) -> None:
        if info["backend"] is store.store._db and info["lock"] and claimed() is not None:
            lost.append(name)

    def cut(name: str, info: Mapping[str, Any]) -> None:
        if lost == ["db.session.open"]:
            lost.append(name)
            raise StoreBusy("statement")

    with failpoints.install({"db.session.open": opened, "db.commit.after": cut}):
        result = call.send(world.client)
    assert lost == ["db.session.open", "db.commit.after"]
    assert result.headers.get(REPLAY) == "true", result.text
    current = result.json()["digest"] if operation == "promote_version" else None
    assert served() == current
    monkeypatch.setattr(store, "promoted", lambda *_: pytest.fail("replay evicted serving cache"))
    assert call.send(world.client).json() == result.json()
    assert served() == current


def test_a_concurrent_unkeyed_withdrawal_still_blocks_promotion(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hold a promotion between its initial check and its locked state check."""
    digest = _copy(world)
    call = promote(world, operator(world), digest)
    store = agents(world)
    load = store.load
    ready, resume = Event(), Event()

    def waiting(org: str, target: str) -> Agent:
        agent = load(org, target)
        ready.set()
        assert resume.wait(30)
        return agent

    monkeypatch.setattr(store, "load", waiting)
    with ThreadPoolExecutor(max_workers=1) as pool:
        promotion = pool.submit(call.send, world.client)
        try:
            assert ready.wait(30)
            withdrawal = world.client.delete(f"{VERSIONS}/{digest}", headers=_author(world))
            assert withdrawal.status_code == 200
        finally:
            resume.set()
        refused = promotion.result()
    assert refused.status_code == 409 and "Retry-After" not in refused.headers
    assert store.version(ORG_A, digest)["state"] == "withdrawn"
    assert not store.promotions(ORG_A) and not business(world)["idempotency_keys"]
    assert world.db.verify()["ok"]


@pytest.mark.parametrize(
    "operation, missing",
    [
        ("add_store_key", "key_id"),
        ("withdraw_version", "digest"),
        ("retire_promotion", "promotion"),
    ],
)
def test_an_incomplete_event_cannot_be_used_as_a_result_locator(
    world: Store, operation: str, missing: str
) -> None:
    """Even a matching event hash cannot supply an absent result reference."""
    from mendari.log_format import event_hash

    call = prepare(world, operation)
    assert call.send(world.client).is_success
    before = business(world)
    event = before["audit_events"][-1]
    (key,) = before["idempotency_keys"]
    payload = json.loads(event["payload"])
    del payload[missing]
    text = json.dumps(payload, sort_keys=True)
    changed = event_hash(
        event["prev_hash"], event["decision_id"], event["event"], text, event["created_at"]
    )
    with world.db._db.session(exclusive=True) as db:
        db.all(
            "UPDATE audit_events SET payload = ?, hash = ? WHERE seq = ?",
            (text, changed, event["seq"]),
        )
        db.all("UPDATE idempotency_keys SET ids = ?", (key["ids"].replace(event["hash"], changed),))
    incomplete = business(world)
    gone(call.send(world.client))
    assert business(world) == incomplete


def test_retry_values_and_sign_off_text_stay_out_of_logs_and_key_rows(
    world: Store, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from mendari.core import telemetry
    from tests.support.otel_capture import Capture

    call = prepare(world, "promote_version")
    pem = archive.generate_key()[1].decode()
    add = Call("add_store_key", call.headers, body={"public_pem": pem})
    capture = Capture()
    caplog.set_level(logging.DEBUG)
    capsys.readouterr()
    with telemetry.override(
        tracer_provider=capture.tracer_provider, meter_provider=capture.meter_provider
    ):
        same(call.send(world.client), call.send(world.client), 201)
        same(add.send(world.client, "author-key"), add.send(world.client, "author-key"), 201)
        mismatch = call.send(world.client, json={"note": NOTE})
        assert mismatch.status_code == 422
    printed = capsys.readouterr()
    traces = capture.text()
    assert capture.spans and "mendari.idempotency" in traces
    logged = " ".join((printed.out, printed.err, caplog.text, traces, mismatch.text))
    keys = business(world)["idempotency_keys"]
    for secret in (
        NOTE,
        KEY,
        "committee",
        pem.splitlines()[1],
        call.headers["cookie"].split("=")[1],
    ):
        assert secret not in logged and secret not in json.dumps(keys)
    for key in keys:
        for column in ("claim", "key_hash", "fingerprint", "ids"):
            assert key[column] not in logged


def test_a_replacement_replay_requires_both_events_in_the_original_order(world: Store) -> None:
    call = prepare(world, "promote_version")
    first = call.send(world.client)
    assert first.status_code == 201
    retired, promoted = business(world)["audit_events"][-2:]
    assert retired["hash"] == promoted["prev_hash"]
    # The event hashes alone do not bind sequence numbers. A reordered
    # replacement must not pass simply because both hashes can be found.
    with world.db._db.session(exclusive=True) as db:
        if db.kind == "postgres":
            # PostgreSQL generates the sequence and only accepts DEFAULT.
            db.all("UPDATE audit_events SET seq = DEFAULT WHERE seq = ?", (retired["seq"],))
        else:
            db.all(
                "UPDATE audit_events SET seq = ? WHERE seq = ?",
                (promoted["seq"] + 1, retired["seq"]),
            )
    before = business(world)
    assert before["audit_events"][-1]["hash"] == retired["hash"]
    gone(call.send(world.client))
    assert business(world) == before
