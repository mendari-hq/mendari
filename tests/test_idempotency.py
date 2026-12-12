# SPDX-License-Identifier: Apache-2.0
"""Idempotency keys (ADR-0037, section 2; phase 2): the key, its reservation in its own row,
the generation fence the guard write carries, takeover, release, replays and the guard's
look-up before the limits. Every message is synthetic."""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.responses import Response
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.core import idempotency
from mendari.core.idempotency import (
    Claim,
    IdempotencyKeys,
    KeyRefused,
    KeyRow,
    KeyScope,
    claiming,
    derived_key,
    fingerprint,
    key_hash,
    parse_key,
)
from mendari.core.phi import PhiPolicy
from mendari.server.app import create_app
from tests.conftest import (
    _WORKER_DB_LOCK,
    DEMO_AGENT_DIR,
    HASH_KEY_B64,
    POSTGRES_URL,
    message,
)
from tests.test_retry_contract import opened

AGENT = "mendari/portal-message-agent"
DECIDE = f"/api/agents/{AGENT}/decide"
SCOPE = KeyScope("default", "user:synthetic")
OPEN_SCOPE = KeyScope("default", "open")  # open mode's principal
LETTER = "Synthetic: could you refill my lisinopril, please? I have a few days left."


# A pooler in front of the test server (PgBouncer, transaction mode), any database name passed on:
# the store's statements are run through it too, the fresh read after an empty reservation
# among them (ADR-0037, section 2, point 4).
POOLER_URL = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()


@contextmanager
def pooled_database() -> Iterator[str]:
    """An empty database of its own, served through the pooler (`tests/test_round_trips.py`
    says why a schema will not do there)."""
    if not (POSTGRES_URL and POOLER_URL):
        pytest.skip("set MENDARI_TEST_POOLER_URL to run through a pooler (PgBouncer)")
    import psycopg

    name = f"idempotency_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        connection.execute("SELECT pg_advisory_lock(%s)", (_WORKER_DB_LOCK,))
        try:
            connection.execute(f'CREATE DATABASE "{name}"')
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_WORKER_DB_LOCK,))
    try:
        yield re.sub(r"/[^/?]+(\?|$)", f"/{name}\\1", POOLER_URL, count=1)
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(params=["direct", "pooled"])
def keys(request: pytest.FixtureRequest, db_target: str) -> Iterator[IdempotencyKeys]:
    """The store's keys on each database, and on Postgres through the pooler as well."""
    if request.param == "direct":
        with AuditStore(db_target) as store:
            yield store.idempotency
        return
    if not db_target.startswith("postgres"):
        pytest.skip("the pooler is Postgres's")
    with pooled_database() as url, AuditStore(url) as store:
        yield store.idempotency


def hashed(name: str) -> str:
    return key_hash(b"", SCOPE.org, SCOPE.principal, name)


def reserved(keys: IdempotencyKeys, name: str, *, lease_s: float = 60.0) -> tuple[KeyRow, bool]:
    return keys.reserve(
        SCOPE,
        hashed(name),
        fingerprint="f" * 64,
        route="POST /api/test",
        result_kind="decision",
        ids=(f"id-{name}",),
        lease_s=lease_s,
    )


def claim_of(keys: IdempotencyKeys, row: KeyRow) -> Claim:
    return Claim(
        keys=keys,
        scope=SCOPE,
        key_hash=row.key_hash,
        fingerprint=row.fingerprint,
        route=row.route,
        result_kind=row.result_kind,
        generation=row.generation,
        owner=row.claim,
        ids=row.ids,
        parts=row.uncommitted_parts(),
    )


def rows(store: AuditStore) -> list[dict[str, Any]]:
    with store._db.session(exclusive=False) as db:
        return db.all("SELECT * FROM idempotency_keys ORDER BY created_at")


def decided(store: AuditStore) -> int:
    with store._db.session(exclusive=False) as db:
        found = db.one("SELECT COUNT(*) AS n FROM decisions")
    return int(found["n"]) if found else 0


def set_row(store: AuditStore, sql: str, params: tuple[Any, ...] = ()) -> None:
    with store._db.session(exclusive=False, counter=True) as db:
        db.all(f"UPDATE idempotency_keys SET {sql}", params)


# The key itself ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "key"),
    [("abc-123", "abc-123"), ('"abc 123"', "abc 123"), ('"a\\"b"', 'a"b'), ("x" * 255, "x" * 255)],
)
def test_a_key_is_a_token_or_a_structured_string(header: str, key: str) -> None:
    assert parse_key(header) == key


@pytest.mark.parametrize(
    "header", ["", '""', "x" * 256, "café", "a\tb", '"open', '"a"b"', r'"a\qb"', '"a\\"']
)
def test_any_other_key_is_refused_without_repeating_it(header: str) -> None:
    with pytest.raises(KeyRefused) as refused:
        parse_key(header)
    assert header not in str(refused.value) or not header


def test_a_key_is_hashed_under_the_input_hash_key_when_there_is_one() -> None:
    plain = key_hash(b"", "default", "open", "k-1")
    secret = derived_key(HASH_KEY_B64.encode())
    keyed = key_hash(secret, "default", "open", "k-1")
    assert len(plain) == len(keyed) == 64 and plain != keyed
    assert key_hash(secret, "default", "open", "k-1") == keyed
    assert key_hash(secret, "default", "open", "k-2") != keyed
    assert key_hash(secret, "default", "someone", "k-1") != keyed  # a principal's own
    assert key_hash(secret, "north", "open", "k-1") != keyed  # an organization's own
    assert derived_key(b"") == b""


def test_a_fingerprint_covers_method_route_parameters_query_and_canonical_body() -> None:
    def of(params: str = "1", query: str = "1", body: bytes = b'{"a":2,"b":1}') -> str:
        return fingerprint(b"", "POST", "/a/{x}", {"x": params}, [("q", query)], body)

    assert of(body=b'{"b": 1, "a": 2}') == of()
    assert of(params="2") != of()
    assert of(query="2") != of()
    assert of(body=b'{"a":2,"b":2}') != of()
    assert fingerprint(b"", "PUT", "/a/{x}", {"x": "1"}, [("q", "1")], b'{"a":2,"b":1}') != of()


# Reservation, in its own row --------------------------------------------------------------


def test_a_reservation_is_one_row_the_second_finds(keys: IdempotencyKeys) -> None:
    first, ours = reserved(keys, "one")
    assert ours and first.state == "reserved" and first.generation == 0
    assert first.ids == ("id-one",) and first.live
    second, again = reserved(keys, "one")
    assert not again and second.claim == first.claim and second.ids == ("id-one",)
    found = keys.look_up(SCOPE, hashed("one"))
    assert found is not None and found.claim == first.claim
    assert 1 <= found.remaining_s <= idempotency.MOST_RETRY_AFTER_S


def test_racing_reservations_hand_the_key_to_exactly_one(keys: IdempotencyKeys) -> None:
    found: list[tuple[KeyRow, bool]] = []
    gate = threading.Barrier(6)

    def race() -> None:
        gate.wait()
        found.append(reserved(keys, "raced"))

    threads = [threading.Thread(target=race) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(found) == 6
    assert sum(ours for _, ours in found) == 1
    assert len({row.claim for row, _ in found}) == 1


def test_a_lapsed_released_or_partial_row_is_taken_over_with_its_ids(
    keys: IdempotencyKeys,
) -> None:
    lapsed, _ = reserved(keys, "lapsed", lease_s=-1.0)
    taken = keys.take_over(SCOPE, lapsed.key_hash, lease_s=60.0)
    assert taken is not None and taken.generation == 1 and taken.ids == lapsed.ids
    assert taken.claim != lapsed.claim and taken.state == "reserved"
    live, _ = reserved(keys, "live")
    assert keys.take_over(SCOPE, live.key_hash, lease_s=60.0) is None  # its lease runs
    released, _ = reserved(keys, "released")
    assert keys.release(claim_of(keys, released))
    again = keys.take_over(SCOPE, released.key_hash, lease_s=60.0)
    assert again is not None and again.ids == ("id-released",) and again.generation == 1
    partial, _ = reserved(keys, "partial")
    assert keys.partial(claim_of(keys, partial))
    left = keys.take_over(SCOPE, partial.key_hash, lease_s=60.0)
    assert left is not None and left.state == "reserved" and left.live


def test_only_the_claimant_s_generation_gives_a_row_back(keys: IdempotencyKeys) -> None:
    row, _ = reserved(keys, "fenced", lease_s=-1.0)
    old = claim_of(keys, row)
    assert keys.take_over(SCOPE, row.key_hash, lease_s=60.0) is not None
    assert not keys.release(old) and not keys.forget(old) and not keys.partial(old)
    found = keys.look_up(SCOPE, row.key_hash)
    assert found is not None and found.state == "reserved" and found.generation == 1


def test_a_forgotten_reservation_leaves_no_row(keys: IdempotencyKeys) -> None:
    row, _ = reserved(keys, "forgotten")
    assert keys.forget(claim_of(keys, row))
    assert keys.look_up(SCOPE, row.key_hash) is None


def test_expired_keys_are_purged_and_an_expired_row_counts_as_none(keys: IdempotencyKeys) -> None:
    reserved(keys, "kept")
    keys.reserve(
        SCOPE,
        hashed("old"),
        fingerprint="f" * 64,
        route="POST /api/test",
        result_kind="decision",
        ids=("id-old",),
        lease_s=1.0,
        ttl_s=-1.0,
    )
    assert keys.look_up(SCOPE, hashed("old")) is None
    again, ours = reserved(keys, "old")  # an expired row is deleted, and the key reserved anew
    assert ours and again.ids == ("id-old",)
    keys.reserve(
        SCOPE,
        hashed("older"),
        fingerprint="f" * 64,
        route="POST /api/test",
        result_kind="decision",
        ids=("id-older",),
        lease_s=1.0,
        ttl_s=-1.0,
    )
    assert keys.purge(batch=10) == 1
    assert keys.purge(batch=10) == 0
    assert keys.look_up(SCOPE, hashed("kept")) is not None


def test_a_purge_deletes_the_parts_of_the_rows_it_deletes_and_no_others(
    keys: IdempotencyKeys,
) -> None:
    """The purge deletes a batch's parts in one statement and then its rows in another, each in
    a transaction of its own on the unchained pool (never the counters'): a row within its day
    keeps its parts; a key reused past its day takes its row over with parts of its own."""

    def parted(name: str, ttl_s: float) -> KeyRow:
        row, ours = keys.reserve(
            SCOPE,
            hashed(name),
            fingerprint="f" * 64,
            route="POST /api/test",
            result_kind="decisions",
            ids=(f"id-{name}",),
            lease_s=60.0,
            ttl_s=ttl_s,
            part_ids=(f"{name}-0", f"{name}-1"),
        )
        assert ours and row.parts == 2
        return row

    def parts_of(name: str) -> list[str]:
        with keys._db.session(exclusive=False) as db:
            found = db.all(
                "SELECT id FROM idempotency_parts WHERE key_hash = ? ORDER BY part",
                (hashed(name),),
            )
        return [str(part["id"]) for part in found]

    parted("parts-kept", 3600.0)
    parted("parts-old", -1.0)
    again = parted("parts-old", -1.0)  # past its day: taken over, with parts of its own
    assert again.generation == 1 and parts_of("parts-old") == ["parts-old-0", "parts-old-1"]
    assert keys.purge(batch=10) == 1
    assert parts_of("parts-old") == [] and parts_of("parts-kept") == [
        "parts-kept-0",
        "parts-kept-1",
    ]
    assert keys.purge(batch=10) == 0


def test_a_row_past_its_day_taken_over_with_fewer_or_more_parts_keeps_only_the_new_ones(
    keys: IdempotencyKeys,
) -> None:
    """A key's row past its day reserved again by a new request with another count of parts
    (`_parts_written`): the parts it shares with the old row's are set to the new ids, those past
    the new count deleted, those past the old count inserted, so a replay or a resume never
    reads an old request's id or a stray part. Compared before any purge."""

    def parted(ids: tuple[str, ...], ttl_s: float) -> KeyRow:
        row, ours = keys.reserve(
            SCOPE,
            hashed("parts-moved"),
            fingerprint="f" * 64,
            route="POST /api/test",
            result_kind="decisions",
            ids=("id-moved",),
            lease_s=60.0,
            ttl_s=ttl_s,
            part_ids=ids,
        )
        assert ours and row.parts == len(ids)
        return row

    def parts() -> list[tuple[int, str, str]]:
        with keys._db.session(exclusive=False) as db:
            found = db.all(
                "SELECT part, id, state FROM idempotency_parts WHERE key_hash = ? ORDER BY part",
                (hashed("parts-moved"),),
            )
        return [(int(part["part"]), str(part["id"]), str(part["state"])) for part in found]

    parted(("a-0", "a-1", "a-2"), -1.0)
    assert parts() == [(0, "a-0", "reserved"), (1, "a-1", "reserved"), (2, "a-2", "reserved")]
    fewer = parted(("b-0", "b-1"), -1.0)  # three to two: two set anew, the third deleted
    assert fewer.generation == 1
    assert parts() == [(0, "b-0", "reserved"), (1, "b-1", "reserved")]
    more = parted(("c-0", "c-1", "c-2"), 3600.0)  # two to three: two set anew, one inserted
    assert more.generation == 2
    assert parts() == [(0, "c-0", "reserved"), (1, "c-1", "reserved"), (2, "c-2", "reserved")]
    assert keys.purge(batch=10) == 0  # within its day: its row and parts stay
    assert len(parts()) == 3


def test_the_guard_write_is_fenced_by_a_takeover(db_target: str) -> None:
    """A claimant whose row was taken over commits nothing: its guard write meets the generation
    the takeover raised, and the decision is rolled back with it."""
    instance = opened(db_target, PhiPolicy(mode="off"), "fenced")
    with instance.store as store:
        keys = store.idempotency
        row, _ = keys.reserve(
            SCOPE,
            hashed("fenced"),
            fingerprint="f" * 64,
            route="POST /api/test",
            result_kind="decision",
            ids=(str(uuid.uuid4()),),
            lease_s=-1.0,
        )
        claim = claim_of(keys, row)
        assert keys.take_over(SCOPE, row.key_hash, lease_s=60.0) is not None
        with claiming(claim), pytest.raises(idempotency.ClaimFenced):
            instance.decide(LETTER)
        assert claim.fenced and not claim.committed
        assert store.get(row.ids[0]) is None
        # The claimant at the generation that holds commits, its decision under the row's id.
        taken = keys.look_up(SCOPE, row.key_hash)
        assert taken is not None
        current = claim_of(keys, taken)
        with claiming(current):
            answer = instance.decide(LETTER)
        assert current.committed and answer.id == row.ids[0]
        done = keys.look_up(SCOPE, row.key_hash)
        assert done is not None and done.state == "committed" and done.status == 200
        assert store.verify()["ok"] is True


# Through the server ----------------------------------------------------------------------


@pytest.fixture
def served(db_target: str) -> Iterator[tuple[TestClient, AuditStore]]:
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client,
        AuditStore(db_target, phi=PhiPolicy(mode="off")) as store,
    ):
        yield client, store


def test_a_keyed_decision_sent_twice_is_one_decision_replayed(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    body = message(LETTER)
    key = {"Idempotency-Key": "synthetic-key-1"}
    once = client.post(DECIDE, json=body, headers=key)
    again = client.post(DECIDE, json=body, headers=key)
    assert once.status_code == again.status_code == 200, again.text
    assert again.json()["id"] == once.json()["id"]
    assert again.headers["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in once.headers
    assert again.json()["outcome"] == once.json()["outcome"]
    assert again.json()["replay"] == {"complete": True, "unavailable": {}}
    assert decided(store) == 1
    other = client.post(DECIDE, json=body, headers={"Idempotency-Key": "synthetic-key-2"})
    assert other.json()["id"] != once.json()["id"]
    unkeyed = client.post(DECIDE, json=body)
    assert unkeyed.json()["id"] not in {once.json()["id"], other.json()["id"]}
    assert decided(store) == 3
    kept = rows(store)
    assert [(r["state"], r["status"]) for r in kept] == [("committed", 200)] * 2
    assert all("synthetic-key" not in str(value) for r in kept for value in r.values())


def test_a_key_sent_with_another_body_is_422(served: tuple[TestClient, AuditStore]) -> None:
    client, store = served
    key = {"Idempotency-Key": "synthetic-key-3"}
    assert client.post(DECIDE, json=message(LETTER), headers=key).status_code == 200
    mismatched = client.post(DECIDE, json=message(LETTER + " Thanks."), headers=key)
    assert mismatched.status_code == 422
    assert mismatched.json()["error"] == "KeyMismatch"
    assert decided(store) == 1


def test_a_bad_key_is_400_and_decides_nothing(served: tuple[TestClient, AuditStore]) -> None:
    client, store = served
    refused = client.post(DECIDE, json=message(LETTER), headers={"Idempotency-Key": "x" * 256})
    assert refused.status_code == 400
    assert refused.json()["error"] == "KeyRefused"
    assert decided(store) == 0


def test_a_key_another_request_holds_is_409_with_its_lease_s_retry_after(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    key = {"Idempotency-Key": "synthetic-key-4"}
    first = client.post(DECIDE, json=message(LETTER), headers=key).json()
    now = rows(store)[0]["created_at"]
    set_row(store, "state = 'reserved', lease_until = ?", (int(now) + 10_000_000,))
    held = client.post(DECIDE, json=message(LETTER), headers=key)
    assert held.status_code == 409
    assert held.headers["Retry-After"] == str(idempotency.MOST_RETRY_AFTER_S)
    assert held.json()["error"] == "KeyConflict"
    assert decided(store) == 1 and first["id"]


@pytest.mark.parametrize("state", ["released", "lapsed"])
def test_a_released_or_lapsed_key_is_taken_over_and_decides_under_its_kept_id(
    served: tuple[TestClient, AuditStore], state: str
) -> None:
    """A resend after its first went unanswered: the row's ids are the decision's, so a
    decision whose first try reached an agent's service is made again under the same id (and
    so the same upstream keys)."""
    client, store = served
    key = {"Idempotency-Key": f"synthetic-key-{state}"}
    first = client.post(DECIDE, json=message(LETTER), headers=key).json()
    # As if the first had never committed: its row given back (or its lease passed), with a
    # new id to decide under.
    kept_id = str(uuid.uuid4())
    if state == "released":
        set_row(store, "state = 'released', ids = ?, lease_until = 0", (kept_id,))
    else:
        set_row(store, "state = 'reserved', ids = ?, lease_until = 0", (kept_id,))
    again = client.post(DECIDE, json=message(LETTER), headers=key)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == kept_id != first["id"]
    assert "Idempotent-Replayed" not in again.headers
    [row] = rows(store)
    assert row["state"] == "committed" and int(row["generation"]) == 1


def test_keyed_evaluation_validates_the_body_before_binding_work(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    refused = client.post(
        f"/api/agents/{AGENT}/evals", json={}, headers={"Idempotency-Key": "synthetic-key-5"}
    )
    assert refused.status_code == 422
    assert "dataset" in refused.text
    assert not rows(store)


def test_fhir_validation_still_refuses_the_same_input_with_or_without_a_key(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    path = f"/api/agents/{AGENT}/fhir/decide"
    for data, status in (({}, 422), ({"resourceType": "Patient", "gender": 1}, 400)):
        unkeyed = client.post(path, json=data)
        keyed = client.post(path, json=data, headers={"Idempotency-Key": "synthetic-key-5"})
        assert unkeyed.status_code == keyed.status_code == status
        assert keyed.json()["resourceType"] == "OperationOutcome"
        assert keyed.json() == unkeyed.json()
        assert not rows(store) and decided(store) == 0


def test_a_replay_is_not_charged_against_the_rate_limit(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on, decide=1/min:1")
    with TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client:
        key = {"Idempotency-Key": "synthetic-key-capped"}
        once = client.post(DECIDE, json=message(LETTER), headers=key)
        assert once.status_code == 200, once.text
        again = client.post(DECIDE, json=message(LETTER), headers=key)
        assert again.status_code == 200, again.text
        assert again.headers["Idempotent-Replayed"] == "true"
        other = client.post(DECIDE, json=message(LETTER), headers={"Idempotency-Key": "other"})
        assert other.status_code == 429


def test_a_replay_at_the_daily_cap_s_edge_is_answered_and_not_charged(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A credential at its daily cap (`MENDARI_PRINCIPAL_DAILY_LIMIT`) still has its keyed
    decision replayed: the guard looks the key up before the cap and lets the replay through
    uncharged; new work is refused."""
    from tests.test_limits import service_key, sign_in_on

    sign_in_on(monkeypatch, "off")
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", "1")
    app = create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])
    headers = service_key(db_target)
    with TestClient(app) as client:
        key = {**headers, "Idempotency-Key": "synthetic-key-day"}
        once = client.post(DECIDE, json=message(LETTER), headers=key)
        assert once.status_code == 200, once.text
        for _ in range(2):
            again = client.post(DECIDE, json=message(LETTER), headers=key)
            assert again.status_code == 200, again.text
            assert again.headers["Idempotent-Replayed"] == "true"
            assert again.json()["id"] == once.json()["id"]
        other = {**headers, "Idempotency-Key": "synthetic-key-day-2"}
        refused = client.post(DECIDE, json=message(LETTER), headers=other)
        assert refused.status_code == 429, refused.text
        assert client.post(DECIDE, json=message(LETTER), headers=headers).status_code == 429


def test_a_keyed_decision_that_meets_a_busy_store_at_its_record_is_503_and_resent_with_its_ids(
    served: tuple[TestClient, AuditStore],
) -> None:
    """ADR-0037, section 2, point 7: a keyed decision that reserved and then met a busy store at
    its record is answered `503`, never `PartlyDone`; its row is given back with its ids
    (`released`: its agent's service was asked), and the resend takes it over and does the
    work under the same id, and so the same upstream keys."""
    from mendari.core import failpoints
    from mendari.errors import StoreBusy

    client, store = served
    key = {"Idempotency-Key": "synthetic-busy-1"}
    busy = failpoints.fail(lambda: StoreBusy("lock"))
    with failpoints.install({"decision.record.before": busy}):
        refused = client.post(DECIDE, json=message(LETTER), headers=key)
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"] != "PartlyDone"
    [row] = rows(store)
    assert row["state"] == "released" and decided(store) == 0
    again = client.post(DECIDE, json=message(LETTER), headers=key)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == str(row["ids"])
    assert "Idempotent-Replayed" not in again.headers
    [done] = rows(store)
    assert done["state"] == "committed" and int(done["generation"]) == 1


def test_a_takeover_sends_the_agent_s_service_byte_identical_upstream_keys(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0037, section 3: a keyed decision whose service was asked, then met a busy store at
    its record, gives its row back with its ids; the resend takes it over and asks the service
    with the same key, byte for byte, so a service that deduplicates by it does the work once."""
    import httpx

    from mendari.core import failpoints
    from mendari.errors import StoreBusy
    from mendari.providers.agent import AgentProvider
    from tests.test_round_trips import LIVE_ANSWER, LIVE_URL

    monkeypatch.setenv("MENDARI_AGENT_URL", LIVE_URL)
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["idempotency-key"])
        return httpx.Response(200, json=LIVE_ANSWER)

    client_ = httpx.Client(transport=httpx.MockTransport(answer))
    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = client_
        original(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", init)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client,
        AuditStore(db_target, phi=PhiPolicy(mode="off")) as store,
    ):
        key = {"Idempotency-Key": "synthetic-upstream"}
        busy = failpoints.fail(lambda: StoreBusy("lock"))
        with failpoints.install({"decision.record.before": busy}):
            refused = client.post(DECIDE, json=message(LETTER), headers=key)
        assert refused.status_code == 503, refused.text
        [row] = rows(store)
        assert row["state"] == "released"
        again = client.post(DECIDE, json=message(LETTER), headers=key)
        assert again.status_code == 200, again.text
        assert again.json()["id"] == str(row["ids"])
        unkeyed = client.post(DECIDE, json=message(LETTER))
        assert unkeyed.status_code == 200
    assert len(sent) == 3 and sent[0] == sent[1] != sent[2]
    assert sent[0].startswith("mendari-up1-")


def test_an_action_asked_twice_with_one_key_is_one_action(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    decision = client.post(DECIDE, json=message(LETTER)).json()
    path = f"/api/agents/{AGENT}/actions"
    body = {
        "decision_id": decision["id"],
        "name": "assign_queue",
        "arguments": {"queue": "front_desk"},
    }
    key = {"Idempotency-Key": "synthetic-action-1"}

    def proposed() -> int:
        with store._db.session(exclusive=False) as db:
            found = db.one(
                "SELECT COUNT(*) AS n FROM audit_events "
                "WHERE decision_id = ? AND event = 'action.proposed'",
                (decision["id"],),
            )
        return int(found["n"]) if found else 0

    before = proposed()
    once = client.post(path, json=body, headers=key)
    assert once.status_code == 200, once.text
    assert proposed() == before + 1
    again = client.post(path, json=body, headers=key)
    assert again.status_code == 200, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == once.json()["id"]
    assert again.json()["disposition"] == once.json()["disposition"]
    assert proposed() == before + 1
    other = client.post(path, json={**body, "arguments": {"queue": "scheduling"}}, headers=key)
    assert other.status_code == 422


def test_a_hold_set_twice_with_one_key_is_one_hold(served: tuple[TestClient, AuditStore]) -> None:
    client, store = served
    path = "/api/holds"
    key = {"Idempotency-Key": "synthetic-hold-1"}
    body = {"reason": "a drill", "agent_id": AGENT}
    once = client.post(path, json=body, headers=key)
    assert once.status_code == 201, once.text
    again = client.post(path, json=body, headers=key)
    assert again.status_code == 201, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == once.json()["id"]
    assert len(store.holds(everyone=True)) == 1
    lifted_key = {"Idempotency-Key": "synthetic-lift-1"}
    lift = client.delete(f"{path}/{once.json()['id']}", headers=lifted_key)
    assert lift.status_code == 204, lift.text
    lift_again = client.delete(f"{path}/{once.json()['id']}", headers=lifted_key)
    assert lift_again.status_code == 204
    assert lift_again.headers["Idempotent-Replayed"] == "true"


# A key past its day, a write that met its key taken -----------------------------------------


def expire_every_key(store: AuditStore) -> None:
    """Every key row past its day, as 24 hours and no retention run leave it."""
    set_row(store, "expires_at = 0")


def test_a_key_past_its_day_is_a_new_request_on_each_in_write_route(
    served: tuple[TestClient, AuditStore],
) -> None:
    """ADR-0037, section 2, point 6: a key past its lifetime is a new request. A route that
    reserves its key in its one chained write takes the expired row over in that write, so a
    key reused after its day is never refused for a row retention has not purged yet: a hold, a
    lift and an action, each with the key it was sent with a day before."""
    client, store = served
    holds = "/api/holds"
    body = {"reason": "a drill", "agent_id": AGENT}
    hold_key = {"Idempotency-Key": "synthetic-expired-hold"}
    lift_key = {"Idempotency-Key": "synthetic-expired-lift"}
    first = client.post(holds, json=body, headers=hold_key)
    assert first.status_code == 201, first.text
    assert client.delete(f"{holds}/{first.json()['id']}", headers=lift_key).status_code == 204
    decision = client.post(DECIDE, json=message(LETTER)).json()
    actions = f"/api/agents/{AGENT}/actions"
    asked = {
        "decision_id": decision["id"],
        "name": "assign_queue",
        "arguments": {"queue": "front_desk"},
    }
    action_key = {"Idempotency-Key": "synthetic-expired-action"}
    once = client.post(actions, json=asked, headers=action_key)
    assert once.status_code == 200, once.text
    expire_every_key(store)

    for _ in range(2):  # the same key, again and again, each a new request
        again = client.post(holds, json=body, headers=hold_key)
        assert again.status_code == 201, again.text
        assert "Idempotent-Replayed" not in again.headers
        assert again.json()["id"] != first.json()["id"]
        lifted = client.delete(f"{holds}/{again.json()['id']}", headers=lift_key)
        assert lifted.status_code == 204, lifted.text
        assert "Idempotent-Replayed" not in lifted.headers
        expire_every_key(store)
    assert store.holds(everyone=True) == []  # each set, each lifted
    anew = client.post(actions, json=asked, headers=action_key)
    assert anew.status_code == 200, anew.text
    # Not a replay: the route answers it itself, as the same action asked again (`repeated`).
    assert "Idempotent-Replayed" not in anew.headers and anew.json()["id"] == once.json()["id"]
    # Its row is the new request's, within its day again: a resend now is its replay.
    replayed = client.post(actions, json=asked, headers=action_key)
    assert replayed.headers["Idempotent-Replayed"] == "true"
    assert replayed.json()["id"] == anew.json()["id"]
    assert all(int(row["expires_at"]) > 0 for row in rows(store) if row["result_kind"] == "action")


def test_a_keyed_decision_s_key_past_its_day_is_a_new_decision(
    served: tuple[TestClient, AuditStore],
) -> None:
    client, store = served
    key = {"Idempotency-Key": "synthetic-expired-decision"}
    first = client.post(DECIDE, json=message(LETTER), headers=key).json()
    expire_every_key(store)
    again = client.post(DECIDE, json=message(LETTER), headers=key)
    assert again.status_code == 200, again.text
    assert "Idempotent-Replayed" not in again.headers and again.json()["id"] != first["id"]
    [row] = rows(store)
    assert row["state"] == "committed" and int(row["generation"]) == 1


def settled_as(monkeypatch: pytest.MonkeyPatch, steps: list[str]) -> list[bool]:
    """`_Keyed.settle` made to answer as a race would leave it, a step a call: `none` (the
    look-up saw no row: a claim to reserve in the write), `gone` (the row deleted, then settled
    as it is), `claim` (settled again, a claim: nobody holds the key), `real`. The list says
    each call's `again`."""
    from mendari.server import idempotency as served_keys

    real = served_keys._Keyed.settle
    calls: list[bool] = []

    def settle(self: Any, found: Any, again: bool = False, looked: bool = False) -> Any:
        calls.append(again)
        step = steps[len(calls) - 1] if len(calls) <= len(steps) else "real"
        if step == "none":
            return self._claim(None, in_write=self.route.policy == "in_write")
        if step == "claim":
            return self._claim(None)
        if step == "gone":
            with self.owner.keys._db.session(exclusive=False, counter=True) as db:
                db.all("DELETE FROM idempotency_keys")
        if step == "gone":
            return real(self, None, again)
        return real(self, found, again, looked)

    monkeypatch.setattr(served_keys._Keyed, "settle", settle)
    return calls


def test_a_hold_whose_write_met_its_key_committed_is_answered_as_a_replay(
    served: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold's commit answered ambiguously, and the resend's look-up missed the row (a race):
    its write meets the key committed (`KeyRaced`), is rolled back, and the request is answered
    from the row, a replay of the one hold."""
    client, store = served
    key = {"Idempotency-Key": "synthetic-raced-hold"}
    body = {"reason": "a drill", "agent_id": AGENT}
    first = client.post("/api/holds", json=body, headers=key)
    assert first.status_code == 201, first.text
    calls = settled_as(monkeypatch, ["none"])
    again = client.post("/api/holds", json=body, headers=key)
    assert again.status_code == 201, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]
    assert calls == [False, True]
    assert len(store.holds(everyone=True)) == 1


def test_a_write_that_met_its_key_and_then_found_it_gone_is_settled_as_new(
    served: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raced write whose blocking row has gone by the time it settles again (purged, given
    back): nobody holds the key, so the request is settled once more as a new one, never a `409`
    without a time to wait."""
    client, store = served
    key = {"Idempotency-Key": "synthetic-raced-gone"}
    body = {"reason": "a drill", "agent_id": AGENT}
    assert client.post("/api/holds", json=body, headers=key).status_code == 201
    calls = settled_as(monkeypatch, ["none", "gone"])
    again = client.post("/api/holds", json=body, headers=key)
    assert again.status_code == 201, again.text
    assert "Idempotent-Replayed" not in again.headers
    assert calls == [False, True, False]
    [row] = rows(store)
    assert row["state"] == "committed"


def test_a_write_that_met_its_key_twice_is_503_with_retry_after(
    served: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settled anew and met its key again: a busy key, `503` with `Retry-After`, never a `409`
    that says another request holds it when none does."""
    client, _ = served
    decision = client.post(DECIDE, json=message(LETTER)).json()
    path = f"/api/agents/{AGENT}/actions"
    body = {
        "decision_id": decision["id"],
        "name": "assign_queue",
        "arguments": {"queue": "front_desk"},
    }
    key = {"Idempotency-Key": "synthetic-raced-twice"}
    assert client.post(path, json=body, headers=key).status_code == 200
    settled_as(monkeypatch, ["none", "claim", "none", "claim"])
    busy = client.post(path, json=body, headers=key)
    assert busy.status_code == 503, busy.text
    assert int(busy.headers["Retry-After"]) >= 1
    assert "Idempotent-Replayed" not in busy.headers


def test_an_expired_owner_cannot_commit_or_start_a_second_decision_in_the_same_call(
    served: tuple[TestClient, AuditStore],
) -> None:
    from mendari.core import failpoints
    from mendari.core.db import keeping

    client, store = served
    attempts: list[str] = []

    def lapse(name: str, context: Any) -> None:
        attempts.append(name)
        with keeping():  # the clock advance is separate from the request's own writes
            set_row(store, "lease_until = 0")

    key = {"Idempotency-Key": "decision-past-lease"}
    with failpoints.install({"decision.record.before": lapse}):
        refused = client.post(DECIDE, json=message(LETTER), headers=key)
    assert len(attempts) == 1 and decided(store) == 0
    assert refused.status_code == 503 and int(refused.headers["retry-after"]) >= 1
    [old] = rows(store)
    assert old["state"] == "reserved" and old["lease_until"] == 0
    retry = client.post(DECIDE, json=message(LETTER), headers=key)
    assert retry.status_code == 200 and retry.json()["id"] == old["ids"]
    assert decided(store) == 1 and store.verify()["ok"]


def test_a_decision_taken_over_mid_record_writes_nothing_and_is_409_with_retry_after(
    served: tuple[TestClient, AuditStore],
) -> None:
    """A keyed decision whose row another request took over before its record (`ClaimFenced`):
    its guard write is short, nothing is chained, and it is answered from the row as it stands,
    held by the other: `409` with that lease's `Retry-After`."""
    from mendari.core import failpoints

    client, store = served
    key = {"Idempotency-Key": "synthetic-fenced"}

    def taken_over(name: str, context: Any) -> None:
        set_row(
            store,
            "generation = generation + 1, lease_until = lease_until + 10000000, claim = 'other'",
        )

    with failpoints.install({"decision.record.before": taken_over}):
        fenced = client.post(DECIDE, json=message(LETTER), headers=key)
    assert fenced.status_code == 409, fenced.text
    assert fenced.json()["error"] == "KeyConflict"
    assert fenced.headers["Retry-After"] == str(idempotency.MOST_RETRY_AFTER_S)
    assert decided(store) == 0
    [row] = rows(store)
    assert row["state"] == "reserved" and int(row["generation"]) == 1


def test_the_shadow_and_after_headers_are_part_of_the_fingerprint(
    served: tuple[TestClient, AuditStore],
) -> None:
    """`X-Mendari-Shadow` and `X-Mendari-After` change what `/decide` does as `?shadow=` and
    `?after=` do: a key sent with one and then without it is another request (`422`), never a
    replay of the shadow decision."""
    client, store = served
    key = {"Idempotency-Key": "synthetic-shadow"}
    shadowed = client.post(DECIDE, json=message(LETTER), headers={**key, "X-Mendari-Shadow": "1"})
    assert shadowed.status_code == 200, shadowed.text
    live = client.post(DECIDE, json=message(LETTER), headers=key)
    assert live.status_code == 422 and live.json()["error"] == "KeyMismatch"
    again = client.post(DECIDE, json=message(LETTER), headers={**key, "X-Mendari-Shadow": " 1"})
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == shadowed.json()["id"]
    linked = {"Idempotency-Key": "synthetic-after"}
    earlier = client.post(DECIDE, json=message(LETTER)).json()["id"]  # a live run's
    after = {**linked, "X-Mendari-After": earlier}
    assert client.post(DECIDE, json=message(LETTER), headers=after).status_code == 200
    assert client.post(DECIDE, json=message(LETTER), headers=linked).status_code == 422
    assert decided(store) == 3


@pytest.mark.parametrize("order", ["takeover-commits-first", "stale-writes-first"])
def test_a_stale_claimant_interleaving_with_a_takeover_commits_nothing(
    db_target: str, order: str
) -> None:
    """ADR-0037, section 2: a claimant whose lease lapsed mid-decision, run beside the request
    that took its key over, in two threads. Stopped before its record, it goes on either after
    the takeover's decision committed or before it; either way its write meets the generation
    the takeover raised (`ClaimFenced`) and keeps nothing, and the key ends with one decision,
    the takeover's, under the row's id."""
    from mendari.core import failpoints

    instance = opened(db_target, PhiPolicy(mode="off"), "stale")
    with instance.store as store:
        keys = store.idempotency
        row, _ = keys.reserve(
            SCOPE,
            hashed(f"stale-{order}"),
            fingerprint="f" * 64,
            route="POST /api/test",
            result_kind="decision",
            ids=(str(uuid.uuid4()),),
            lease_s=-1.0,  # lapsed from the start: the takeover may come at any moment
        )
        stale = claim_of(keys, row)
        at_record, go_on = threading.Event(), threading.Event()
        found: dict[str, Any] = {}

        def stop_once(name: str, context: Any) -> None:
            if not at_record.is_set():
                at_record.set()
                assert go_on.wait(30), "the takeover never let the stale claimant go on"

        def stale_claimant() -> None:
            with failpoints.install({"decision.record.before": stop_once}), claiming(stale):
                try:
                    found["stale"] = instance.decide(LETTER)
                except idempotency.ClaimFenced as fenced:
                    found["fenced"] = fenced

        def taker() -> None:
            assert at_record.wait(30)
            taken = keys.take_over(SCOPE, row.key_hash, lease_s=60.0)
            assert taken is not None and taken.generation == row.generation + 1
            current = claim_of(keys, taken)
            if order == "stale-writes-first":
                go_on.set()
                first.join(30)  # the stale claimant's write meets the raised generation
            with claiming(current):
                found["taken"] = instance.decide(LETTER)
            found["current"] = current
            go_on.set()

        first = threading.Thread(target=stale_claimant)
        second = threading.Thread(target=taker)
        first.start()
        second.start()
        first.join(60)
        second.join(60)
        assert not first.is_alive() and not second.is_alive()
        assert "fenced" in found and "stale" not in found, found
        assert stale.fenced and not stale.committed
        assert found["current"].committed and found["taken"].id == row.ids[0]
        done = keys.look_up(SCOPE, row.key_hash)
        assert done is not None and done.state == "committed"
        assert done.generation == row.generation + 1
        assert decided(store) == 1 and store.verify()["ok"] is True


# The middleware's own steps, each where a race or a short row would leave it ---------------


def keyed_for(
    store: AuditStore, print_: str, *, kind: str = "decision", replays: dict[str, Any] | None = None
) -> Any:
    """A keyed request's dealings with its row (`_Keyed`), on `store`'s keys, under the key
    `hashed("raced")` with the fingerprint `print_`."""
    from types import SimpleNamespace

    from mendari.server.idempotency import Route, _Keyed

    owner: Any = SimpleNamespace(
        keys=store.idempotency,
        lease_s=lambda name: 60.0,
        ids=lambda result_kind: (str(uuid.uuid4()),),
        replays=replays or {},
    )
    route = Route("keyed", "a test's", kind)
    return _Keyed(owner, route, SCOPE, hashed("raced"), print_, "POST /api/test", "/api/test", {})


def test_a_reservation_that_lost_its_race_answers_from_the_winners_row(db_target: str) -> None:
    """The guard looked and found no row; by its reservation another request had made one
    (`reserve` answers it, not ours): another body is a `422`, the same body while the winner
    works a `409` with its lease's `Retry-After`. Neither writes a row of its own."""
    with AuditStore(db_target) as store:
        winner, ours = reserved(store.idempotency, "raced")
        assert ours
        other = keyed_for(store, "e" * 64).settle(None, looked=True)
        assert isinstance(other, Response) and other.status_code == 422
        assert json.loads(bytes(other.body))["error"] == "KeyMismatch"
        same = keyed_for(store, winner.fingerprint).settle(None, looked=True)
        assert isinstance(same, Response) and same.status_code == 409
        assert same.headers["Retry-After"] == str(idempotency.MOST_RETRY_AFTER_S)
        [row] = rows(store)
        assert row["state"] == "reserved" and int(row["generation"]) == winner.generation


def test_a_write_that_met_a_given_back_key_works_under_its_row_and_its_ids(
    db_target: str,
) -> None:
    """Settled again (`again`) after its write met the key, a row given back (`released`) is
    worked under as it stands: its generation and its ids, so an upstream already asked is
    asked under the same keys. No takeover is made for it."""
    with AuditStore(db_target) as store:
        keys = store.idempotency
        row, _ = reserved(keys, "raced")
        keys.release(claim_of(keys, row))
        claim = keyed_for(store, row.fingerprint).settle(None, True)
        assert isinstance(claim, Claim)
        assert (claim.generation, claim.ids) == (row.generation, row.ids)
        [kept] = rows(store)
        assert kept["state"] == "released" and int(kept["generation"]) == row.generation


def test_a_key_whose_takeover_keeps_being_lost_is_a_busy_store_not_a_409(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lapsed row each takeover of which another request wins first, `SETTLE_TRIES` times:
    the request is answered as a busy store (`StoreBusy`: a `503` with `Retry-After`), never a
    `409` that says another holds the key, nor a claim on a row it does not hold."""
    from mendari.errors import StoreBusy
    from mendari.server import idempotency as served_keys

    with AuditStore(db_target) as store:
        keys = store.idempotency
        row, _ = reserved(keys, "raced", lease_s=-1.0)  # lapsed: nobody holds it
        lost: list[str] = []

        def taken_first(*args: Any, **kwargs: Any) -> None:
            lost.append("take_over")

        monkeypatch.setattr(IdempotencyKeys, "take_over", taken_first)
        with pytest.raises(StoreBusy):
            keyed_for(store, row.fingerprint).settle(None, looked=True)
        assert len(lost) == served_keys.SETTLE_TRIES
        [kept] = rows(store)
        assert int(kept["generation"]) == row.generation


@pytest.mark.parametrize("kind", ["action", "start", "receipt"])
def test_a_committed_key_whose_row_cannot_name_its_answer_is_410(db_target: str, kind: str) -> None:
    """An action's, a start's or a receipt's row names two ids (the decision's, then its own):
    one that names fewer, or ids the chain does not hold, is answered `410` (`KeyGone`), never
    with another request's answer or a `500`."""
    from dataclasses import replace

    from mendari.server.idempotency import action_replay, effect_replay

    with AuditStore(db_target) as store:
        replays = {
            "action": action_replay(store, {}),
            "start": effect_replay(store, "action.started"),
            "receipt": effect_replay(store, "action.effected"),
        }
        row, _ = reserved(store.idempotency, "raced")
        keyed = keyed_for(store, row.fingerprint, kind=kind, replays=replays)
        for ids in (("d-1",), ("d-1", "a-1", "x-1"), ("d-unknown", "a-unknown")):
            short = replace(row, state="committed", result_kind=kind, ids=ids)
            answered = keyed._replay(short)
            assert answered.status_code == 410, (kind, ids)
            assert json.loads(bytes(answered.body))["error"] == "KeyGone"
            assert keyed.state["idempotency"] == "erased"


def test_a_key_sent_to_a_path_no_route_serves_is_passed_on_unread(
    served: tuple[TestClient, AuditStore],
) -> None:
    """No route's template matches: the middleware reads no key and keeps no row, and the app
    answers as it would without one."""
    client, store = served
    key = {"Idempotency-Key": "synthetic-nowhere"}
    for path in ("/api/no-such-route", f"/api/agents/{AGENT}/no-such-step"):
        missing = client.post(path, json={}, headers=key)
        assert missing.status_code in (404, 405), path
        assert "Idempotent-Replayed" not in missing.headers
    assert rows(store) == []


def test_a_route_matched_by_host_alone_names_no_template() -> None:
    """A route matched in full that has no path (a `Host`) names no template: the first route
    that does is the request's."""
    from starlette.routing import Host, Route, Router

    from mendari.server.idempotency import _route_of

    async def endpoint(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("never run")

    routes = [
        Host("mendari.test", app=Router()),
        Route("/api/items/{item_id}", endpoint, methods=["POST"]),
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/items/i-1",
        "root_path": "",
        "headers": [(b"host", b"mendari.test")],
    }
    assert _route_of(routes, scope) == ("/api/items/{item_id}", {"item_id": "i-1"})
    assert _route_of(routes[:1], scope) is None


def test_a_body_is_read_whole_across_its_parts_and_given_once() -> None:
    """The middleware reads a body sent in parts as one, stops at a disconnect with what came,
    and hands the route the body once: a second read is the client gone, never the body twice
    or a wait for more."""
    import asyncio

    from mendari.server.idempotency import _body, _replayed

    def sending(*messages: dict[str, Any]) -> Any:
        queue = list(messages)

        async def receive() -> dict[str, Any]:
            return queue.pop(0)

        return receive

    parts = sending(
        {"type": "http.request", "body": b'{"a": ', "more_body": True},
        {"type": "http.request", "more_body": True},  # a part with no bytes
        {"type": "http.request", "body": b"1}", "more_body": False},
    )
    assert asyncio.run(_body(parts)) == b'{"a": 1}'
    cut = sending(
        {"type": "http.request", "body": b'{"a": ', "more_body": True},
        {"type": "http.disconnect"},
    )
    assert asyncio.run(_body(cut)) == b'{"a": '

    async def twice() -> list[dict[str, Any]]:
        receive = _replayed(b'{"a": 1}')
        return [dict(await receive()), dict(await receive()), dict(await receive())]

    first, second, third = asyncio.run(twice())
    assert first == {"type": "http.request", "body": b'{"a": 1}', "more_body": False}
    assert second == third == {"type": "http.disconnect"}


@pytest.mark.parametrize("persistently", [False, True])
def test_a_busy_lookup_never_turns_a_keyed_hold_into_an_unkeyed_hold(
    served: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch, persistently: bool
) -> None:
    from mendari.errors import StoreBusy

    client, store = served
    key = {"Idempotency-Key": "same-hold-through-contention"}
    body = {"reason": "synthetic"}
    first = client.post("/api/holds", json=body, headers=key)
    assert first.status_code == 201
    lookup = IdempotencyKeys.look_up
    remaining = 2

    def busy(self: IdempotencyKeys, scope: KeyScope, hashed: str) -> KeyRow | None:
        nonlocal remaining
        if persistently or remaining:
            remaining -= 1
            raise StoreBusy("connection", "synthetic")
        return lookup(self, scope, hashed)

    monkeypatch.setattr(IdempotencyKeys, "look_up", busy)
    replay = client.post("/api/holds", json=body, headers=key)
    assert replay.status_code == 201 and replay.json()["id"] == first.json()["id"]
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert len(store.holds(everyone=True)) == 1
    assert client.post("/api/holds", json={"reason": "other"}, headers=key).status_code == 422
    assert client.delete(f"/api/holds/{first.json()['id']}").status_code == 204
    assert not store.holds(everyone=True)


@pytest.mark.parametrize("method", ["release", "partial", "forget"])
def test_a_recycled_generation_never_authorizes_an_old_claim(
    keys: IdempotencyKeys, method: str
) -> None:
    original, _ = reserved(keys, "recycled")
    stale = claim_of(keys, original)
    assert keys.forget(stale)
    fresh, ours = reserved(keys, "recycled")
    assert ours and fresh.generation == original.generation and fresh.claim != original.claim
    assert not getattr(keys, method)(stale)
    kept = keys.look_up(SCOPE, fresh.key_hash)
    assert kept and kept.state == "reserved" and kept.claim == fresh.claim


def test_one_takeover_of_a_yielded_partial_has_exclusive_ownership(keys: IdempotencyKeys) -> None:
    row, _ = reserved(keys, "one-owner")
    assert keys.partial(claim_of(keys, row))
    taken = keys.take_over(SCOPE, row.key_hash, lease_s=60)
    assert taken and taken.live
    assert keys.take_over(SCOPE, row.key_hash, lease_s=60) is None


@pytest.mark.parametrize(
    "prior_kind",
    [
        "action",
        "action/1/released",
        "action/1/released/other/online",
        "action/1/no/confirmed/online",
        "action/1/released/confirmed/bad",
    ],
)
def test_an_unprovable_historical_action_never_invents_release_authority(
    served: tuple[TestClient, AuditStore], prior_kind: str
) -> None:
    client, store = served
    decided = client.post(DECIDE, json=message(LETTER)).json()
    path = f"/api/agents/{AGENT}/actions"
    body = {
        "decision_id": decided["id"],
        "name": "assign_queue",
        "arguments": {"queue": "front_desk"},
    }
    headers = {"Idempotency-Key": "historical"}
    assert client.post(path, json=body, headers=headers).status_code == 200
    with store._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET result_kind = ?", (prior_kind,))
    replay = client.post(path, json=body, headers=headers)
    assert replay.status_code == (409 if prior_kind == "action" else 410)
    assert "retry-after" not in replay.headers and "release" not in replay.json()


def test_a_recycled_generation_fences_the_commit_and_preserves_the_new_owner(
    db_target: str,
) -> None:
    instance = opened(db_target, PhiPolicy(mode="off"), "reused-generation")
    with instance.store as store:
        keys = store.idempotency

        def reserve() -> Claim:
            row, ours = keys.reserve(
                SCOPE,
                hashed("same"),
                fingerprint="c" * 64,
                route="POST /api/test",
                result_kind="decision",
                ids=(str(uuid.uuid4()),),
                lease_s=60,
            )
            assert ours
            return claim_of(keys, row)

        stale = reserve()
        assert keys.forget(stale)
        current = reserve()
        assert current.generation == stale.generation and stale.owner != current.owner
        with claiming(stale), pytest.raises(idempotency.ClaimFenced):
            instance.decide(LETTER)
        assert store.get(stale.ids[0]) is None
        with claiming(current):
            instance.decide(LETTER)
        assert store.get(current.ids[0]) is not None and store.verify()["ok"]


def test_a_takeover_losing_its_observed_owner_cannot_claim_a_reinserted_request(
    keys: IdempotencyKeys,
) -> None:
    old, _ = reserved(keys, "previous", lease_s=-1)
    assert keys.forget(claim_of(keys, old))
    current, _ = reserved(keys, "previous", lease_s=-1)
    assert keys.take_over(SCOPE, old.key_hash, lease_s=60, observed=old) is None
    assert keys.take_over(SCOPE, current.key_hash, lease_s=60, observed=current) is not None


def test_a_premature_last_part_a_repeated_part_or_a_changed_id_is_fenced(
    keys: IdempotencyKeys,
) -> None:
    row, _ = keys.reserve(
        SCOPE,
        hashed("orders"),
        fingerprint="a" * 64,
        route="POST /cds-services/{service_id}",
        result_kind="decisions",
        ids=("a", "b", "c"),
        part_ids=("a", "b", "c"),
        lease_s=60,
    )
    claim = claim_of(keys, row)

    def write(ordinal: int | None, last: bool) -> bool:
        with keys._db.session(exclusive=True, reads=[]) as db:
            db.commit_with(claim.guard(part=ordinal, last=last), "")
            return not db.fenced

    assert not write(None, True)
    assert not write(2, True)
    assert not write(0, True)
    assert write(0, False) and not write(0, False)
    claim.parts[1] = "wrong"
    assert not write(1, False)
    still = keys.look_up(SCOPE, row.key_hash)
    assert still and still.live and still.uncommitted_parts() == {1: "b", 2: "c"}


def test_a_committed_part_is_preserved_during_takeover_and_cannot_be_written_twice(
    keys: IdempotencyKeys,
) -> None:
    row, _ = keys.reserve(
        SCOPE,
        hashed("parts"),
        fingerprint="b" * 64,
        route="POST /api/test",
        result_kind="decisions",
        ids=("first",),
        lease_s=60,
        part_ids=("a", "b"),
    )

    def commit(held: Claim, number: int) -> bool:
        with keys._db.session(exclusive=True, reads=[]) as db:
            db.commit_with(held.guard(part=number, last=number == 1), "")
            return not db.fenced

    old = claim_of(keys, row)
    assert commit(old, 0) and keys.partial(old)
    current = keys.take_over(SCOPE, row.key_hash, lease_s=60)
    assert current and current.live and current.uncommitted_parts() == {1: "b"}
    assert not commit(old, 1)
    assert commit(claim_of(keys, current), 1)
    assert not commit(claim_of(keys, current), 1)
    final = keys.look_up(SCOPE, row.key_hash)
    assert final and final.state == "committed" and not final.uncommitted_parts()


def test_a_key_whose_lifetime_ended_cannot_be_claimed_while_awaiting_purge(
    keys: IdempotencyKeys,
) -> None:
    old, _ = keys.reserve(
        SCOPE,
        hashed("expired"),
        fingerprint="f" * 64,
        route="POST /api/test",
        result_kind="decision",
        ids=("id",),
        lease_s=-5,
        ttl_s=-1,
    )
    claim = claim_of(keys, old)
    assert keys.take_over(SCOPE, old.key_hash, lease_s=60) is None
    assert not keys.release(claim) and not keys.forget(claim) and not keys.partial(claim)


def test_multipart_cleanup_bounds_each_child_delete_and_preserves_live_work(
    keys: IdempotencyKeys,
) -> None:
    """164 times 50 children require more than 32,766 SQL parameters in one statement."""
    for n in range(165):
        key = f"many-{n}"
        row, ours = keys.reserve(
            SCOPE,
            hashed(key),
            fingerprint="d" * 64,
            route="POST /api/test",
            result_kind="decisions",
            ids=(f"request-{n}",),
            part_ids=tuple(f"{n}-{i}" for i in range(50)),
            lease_s=60,
            ttl_s=-1 if n < 164 else 3600,
        )
        assert ours and row.parts == 50
    assert keys.purge(batch=164) == 164
    assert keys.purge(batch=164) == 0
    live = keys.look_up(SCOPE, hashed("many-164"))
    assert live and live.live and len(live.uncommitted_parts()) == 50
    with keys._db.snapshot() as db:
        assert db.one("SELECT COUNT(*) AS n FROM idempotency_parts") == {"n": 50}
        assert db.one("SELECT COUNT(*) AS n FROM idempotency_keys") == {"n": 1}


def test_a_purge_does_not_switch_parents_when_the_first_expired_key_is_reused(
    keys: IdempotencyKeys,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After deleting children, only this batch's still-expired parents may be deleted."""
    from mendari.core.db import PostgresSession, SqliteSession

    def reserve(name: str, ttl: float, children: tuple[str, ...]) -> KeyRow:
        row, ours = keys.reserve(
            SCOPE,
            hashed(name),
            fingerprint="d" * 64,
            route="POST /cds-services/{service_id}",
            result_kind="decisions",
            ids=children,
            part_ids=children,
            lease_s=60,
            ttl_s=ttl,
        )
        assert ours
        return row

    first = reserve("renewed", -100, ("a", "b"))
    second = reserve("next", -1, ("c",))
    session = PostgresSession if keys._db.kind == "postgres" else SqliteSession
    write = session.commit_with
    renewed: list[bool] = []

    def interleave(self: Any, writes: Any, returning: str) -> Any:
        result = write(self, writes, returning)
        if writes[0].table == "idempotency_parts" and not renewed:
            renewed.append(True)
            reserve("renewed", 60, ("d", "e"))
        return result

    monkeypatch.setattr(session, "commit_with", interleave)
    assert keys.purge(batch=1) == 0
    active = keys.look_up(SCOPE, first.key_hash)
    assert active and active.uncommitted_parts() == {0: "d", 1: "e"}
    with keys._db.snapshot() as db:
        assert db.one(
            "SELECT ids FROM idempotency_keys WHERE key_hash = ?", (second.key_hash,)
        ) == {"ids": "c"}
    assert keys.purge(batch=1) == 1
