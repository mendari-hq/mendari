# SPDX-License-Identifier: Apache-2.0
"""A retry of a connection PUT reports its original set, without restoring credentials."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest

from mendari.client import Client
from mendari.core import connections
from mendari.core.connections import ConnectionStore
from mendari.core.phi import PhiPolicy
from tests.test_agent_connections import AT, DEMO, ELSEWHERE, ORG_A, ORG_B, TOKEN, Store, put, read
from tests.test_agent_connections import looked_up as looked_up
from tests.test_agent_connections import outside as outside
from tests.test_agent_connections import site as site
from tests.test_client_contract import Dropping
from tests.test_written_routes import HTTPS

PATH = "/api/connections/{namespace}/{name}"
ENDPOINT = "https://agents.example.org/synthetic-private-path"
KEY = "original-set-1"
BODY = {"endpoint": ENDPOINT, "token": TOKEN}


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
            "WHERE event LIKE 'agent_connection.%' ORDER BY seq"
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
