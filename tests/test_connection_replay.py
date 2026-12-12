# SPDX-License-Identifier: Apache-2.0
"""A retry of a connection PUT reports its original set, without restoring credentials."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from mendari.client import Client
from mendari.core import connections
from mendari.core.connections import ConnectionStore
from mendari.core.phi import PhiPolicy
from tests.test_agent_connections import (
    AT,
    DEMO,
    ELSEWHERE,
    ORG_A,
    ORG_B,
    TOKEN,
    Store,
    put,
    read,
    serving_the_agent,
)
from tests.test_agent_connections import looked_up as looked_up
from tests.test_agent_connections import outside as outside
from tests.test_agent_connections import site as site
from tests.test_client_contract import Dropping
from tests.test_written_routes import HTTPS

PATH = "/api/connections/{namespace}/{name}"
ENDPOINT = "https://agents.example.org/synthetic-private-path"
KEY = "original-set-1"
BODY = {"endpoint": ENDPOINT, "token": TOKEN}


@pytest.fixture
def operated(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    monkeypatch.setenv("MENDARI_OPERATOR_ORG", ORG_A)
    monkeypatch.setenv("MENDARI_PROVIDER_ALLOWED_ORIGINS", "https://listed.example.org")
    yield from serving_the_agent(db_target, tmp_path, monkeypatch)


def send(site: Store, key: str = KEY, **body: Any) -> Any:
    return site.client.put(
        AT,
        headers={**site.as_(ORG_A, "admin"), "Idempotency-Key": key},
        json=body or BODY,
    )


def saved(site: Store) -> tuple[list[Any], list[Any]]:
    with site.db._db.snapshot() as db:
        events = db.all(
            "SELECT event, payload FROM audit_events "
            "WHERE event IN ('agent_connection.set', 'agent_connection.cleared', "
            "'agent_connection.origin_allowed') ORDER BY seq"
        )
        keys = db.all("SELECT * FROM idempotency_keys WHERE org = ?", (ORG_A,))
    assert all(s not in str(keys) for s in (TOKEN, "synthetic-private-path", "example.org", KEY))
    return events, keys


@pytest.mark.parametrize("drop", ["before", "after"])
def test_client_retries_the_same_set_then_never_revives_a_replacement(
    site: Store, drop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = Dropping(site.client, {("PUT", PATH): [drop]})
    with Client(
        HTTPS,
        session_cookie=site.as_(ORG_A, "admin")["cookie"],
        organization=ORG_A,
        transport=transport,
    ) as client:
        answer = client.set_connection(DEMO, ENDPOINT, token=TOKEN, key=KEY)
        assert answer.status == 200 and answer.replayed == (drop == "after")
        original = answer.body["connection"]
        assert original["token"] == "set" and original["endpoint"] == ENDPOINT
        assert TOKEN not in str(answer.body)
        assert put(site, endpoint=ELSEWHERE, token="replacement").status_code == 200
        changed = read(site)["connection"]

        def unexpected(*a: Any, **kw: Any) -> None:
            pytest.fail("a retry admitted an endpoint, opened a token or sealed another one")

        with monkeypatch.context() as patch:
            patch.setattr(connections, "admitted", unexpected)
            patch.setattr(PhiPolicy, "seal", unexpected)
            patch.setattr(ConnectionStore, "_resolved", unexpected)
            again = client.set_connection(DEMO, ENDPOINT, token=TOKEN, key=KEY)
        assert again.replayed and again.unavailable == {"connection.endpoint": "not_kept"}
        assert again.body["connection"] == {k: v for k, v in original.items() if k != "endpoint"}
        assert all(s not in str(again.body) for s in (TOKEN, ENDPOINT, ELSEWHERE, "replacement"))
        assert read(site)["connection"] == changed
        assert [key for _, _, key in transport.sent] == [KEY] * 3
    events, keys = saved(site)
    assert len(keys) == 1 and len(events) == 2 and site.db.verify()["ok"]


def test_omitted_keep_commits_a_replay_without_another_set_and_null_is_new_intent(
    site: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = put(site, endpoint=ENDPOINT, token=TOKEN)
    assert first.status_code == 200, first.text
    made = send(site, endpoint=ENDPOINT)
    assert made.status_code == 200 and made.json() == first.json()
    events, keys = saved(site)
    assert len(events) == len(keys) == 1
    assert send(site, endpoint=ENDPOINT, token=None).status_code == 422
    assert send(site, endpoint=ENDPOINT, token=TOKEN).status_code == 422
    assert send(site, endpoint=ENDPOINT, allow_origin=True).status_code == 422
    replay = send(site, endpoint=ENDPOINT)
    assert replay.headers["Idempotent-Replayed"] == "true"
    result = replay.json()
    assert result.pop("replay") == {"complete": True, "unavailable": {}}
    assert result == first.json()
    assert saved(site) == (events, keys)
    removed = send(site, "remove-token", endpoint=ENDPOINT, token=None)
    assert removed.status_code == 200 and removed.json()["connection"]["token"] == "none"
    assert site.client.delete(AT, headers=site.as_(ORG_A, "admin")).status_code == 204
    old = send(site, endpoint=ENDPOINT)
    assert old.status_code == 200 and old.json()["connection"]["token"] == "set"
    assert "endpoint" not in old.json()["connection"]
    assert read(site)["connection"] is None
    assert site.db.verify()["ok"]


def test_authority_and_exact_event_are_checked_before_replaying_a_set(site: Store) -> None:
    assert send(site).status_code == 200
    for org, role in ((ORG_A, "viewer"), (ORG_B, "viewer")):
        reply = site.client.put(
            AT, headers={**site.as_(org, role), "Idempotency-Key": KEY}, json=BODY
        )
        assert reply.status_code == 403
    assert (
        site.client.put(
            AT, headers={**site.as_(ORG_B, "admin"), "Idempotency-Key": KEY}, json=BODY
        ).status_code
        == 200
    )
    with site.db._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET ids = 'bad' WHERE org = ?", (ORG_A,))
    reply = send(site)
    assert reply.status_code == 410 and ENDPOINT not in reply.text and TOKEN not in reply.text
    assert len(saved(site)[0]) == 2


def test_a_later_set_at_the_same_path_is_another_revision(site: Store) -> None:
    first = send(site)
    assert first.status_code == 200
    assert put(site, endpoint=ENDPOINT, token="two").status_code == 200
    again = send(site)
    assert "endpoint" not in again.json()["connection"]
    assert again.json()["connection"]["set_at"] == first.json()["connection"]["set_at"]
    assert len(saved(site)[0]) == 2


def test_a_replay_checks_operator_authority_and_never_grants_an_origin_again(
    operated: Store,
    db_target: str,
    looked_up: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from mendari.server.app import create_app
    from tests.test_store_uploads import DASHBOARD

    original = send(operated, **BODY, allow_origin=True)
    assert original.status_code == 200
    chosen = original.json()["connection"]
    assert chosen["origin_allowed_at"] and chosen["token_set_by"] == chosen["set_by"]
    assert operated.client.delete(AT, headers=operated.as_(ORG_A, "admin")).status_code == 204
    looked_up["agents.example.org"] = []
    again = send(operated, **BODY, allow_origin=True)
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
    with monkeypatch.context() as patch:
        patch.setenv("MENDARI_OPERATOR_ORG", ORG_B)
        with TestClient(
            create_app(db_path=db_target), base_url=HTTPS, headers=DASHBOARD
        ) as restarted:
            refused = restarted.put(
                AT,
                headers={**operated.as_(ORG_A, "admin"), "Idempotency-Key": KEY},
                json={**BODY, "allow_origin": True},
            )
            assert refused.status_code == 403 and "connection" not in refused.json()
    assert again.json()["connection"] == {k: v for k, v in chosen.items() if k != "endpoint"}
    assert read(operated)["connection"] is None
    assert [row["event"] for row in saved(operated)[0]] == [
        "agent_connection.origin_allowed",
        "agent_connection.set",
        "agent_connection.cleared",
    ]


def test_a_kept_origin_granted_by_someone_else_is_never_credited_to_the_later_actor(
    operated: Store,
) -> None:
    connections_ = ConnectionStore(operated.db)
    connections_.set(ORG_A, DEMO, endpoint=ELSEWHERE, by="first-operator", allow_origin=True)
    original = send(operated)
    assert original.json()["connection"]["origin_allowed_by"] == "first-operator"
    assert send(operated).json()["replay"]["complete"]
    connections_.clear(ORG_A, DEMO, by="another-operator")
    reply = send(operated).json()
    assert reply["replay"]["unavailable"] == {
        "connection.endpoint": "not_kept",
        "connection.origin_allowed_by": "not_kept",
    }
    assert "origin_allowed_by" not in reply["connection"]
    assert (
        reply["connection"]["origin_allowed_at"]
        == original.json()["connection"]["origin_allowed_at"]
    )


@pytest.mark.parametrize("field", ["revision", "timestamp", "flags", "origin", "token"])
def test_an_inconsistent_revision_never_returns_an_endpoint(site: Store, field: str) -> None:
    assert send(site).status_code == 200
    with site.db._db.session(exclusive=False) as db:
        if field == "token":
            db.all("UPDATE agent_connections SET token = NULL WHERE org = ?", (ORG_A,))
        elif field == "origin":
            db.all("UPDATE agent_connections SET endpoint = ? WHERE org = ?", (ELSEWHERE, ORG_A))
        else:
            saved_key = db.one("SELECT ids FROM idempotency_keys WHERE org = ?", (ORG_A,))
            assert saved_key
            values = saved_key["ids"].split(" ")
            at = {"revision": 2, "timestamp": 3, "flags": 6}[field]
            values[at] = "absent"
            db.all("UPDATE idempotency_keys SET ids = ? WHERE org = ?", (" ".join(values), ORG_A))
    reply = send(site)
    assert reply.status_code == 410
    assert TOKEN not in reply.text and ENDPOINT not in reply.text and ELSEWHERE not in reply.text


def test_one_set_wins_when_two_requests_reach_the_same_opening(
    site: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = Barrier(2, timeout=20)
    admit = connections.admitted
    site.as_(ORG_A, "admin")

    def together(*args: Any, **kwargs: Any) -> Any:
        answer = admit(*args, **kwargs)
        barrier.wait()
        return answer

    monkeypatch.setattr(connections, "admitted", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda _: send(site), range(2)))
    assert [r.status_code for r in answers] == [200, 200]
    assert sum("Idempotent-Replayed" in r.headers for r in answers) == 1
    assert answers[0].json()["connection"] == answers[1].json()["connection"]
    assert len(saved(site)[0]) == 1 and site.db.verify()["ok"]
