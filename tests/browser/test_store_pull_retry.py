# SPDX-License-Identifier: Apache-2.0
"""A recovered Hub addition describes its draft at creation, even after withdrawal."""

from __future__ import annotations

import json
from uuid import UUID

import pytest
from playwright.sync_api import Route, expect

from mendari.core.agent_store import AgentStore
from mendari.server.auth import person_id
from tests.browser.test_agents import CLINIC_A, Adopting, add
from tests.browser.test_agents import world as world
from tests.test_auth import IDP
from tests.test_hub_client import hub as hub

pytestmark = pytest.mark.browser


def test_losing_the_reply_after_a_pull_shows_the_original_draft_only(world: Adopting) -> None:
    page = world.window("author", "agent_author", "viewer")
    sent: list[tuple[str, bytes | None]] = []

    def interrupt(route: Route) -> None:
        headers = route.request.headers
        assert headers["x-mendari-org"] == CLINIC_A
        assert headers["x-mendari-principal"] == person_id(IDP, "author")
        key = headers["idempotency-key"]
        assert UUID(key).version == 4
        sent.append((key, route.request.post_data_buffer))
        assert json.loads(route.request.post_data or "") == {
            "ref": world.agent.ref,
            "accept_new_key": False,
        }
        response = route.fetch()
        assert response.status == 201
        if len(sent) == 1:
            assert "idempotent-replayed" not in response.headers
            AgentStore(world.site.store).withdraw(CLINIC_A, world.agent.digest, by="author")
            route.fulfill(status=201, content_type="application/json", body='{"digest":')
        else:
            assert sent[1] == sent[0] and response.headers["idempotent-replayed"] == "true"
            route.fulfill(response=response)
        response.dispose()

    page.route("**/api/store/pulls", interrupt)
    add(page)
    result = page.locator("#hub-add-result")
    expect(result).to_contain_text("was originally saved as a draft", timeout=30_000)
    expect(result).not_to_contain_text("Added and verified")
    expect(result).not_to_contain_text("not in use yet")
    expect(result.get_by_role("link")).to_have_attribute("href", "#agents")
    assert len(sent) == 2
    with world.site.store._db.snapshot() as db:
        assert db.all("SELECT state FROM store_versions") == [{"state": "withdrawn"}]
        assert db.one("SELECT SUM(uploads) AS n FROM store_usage") == {"n": 1}
    assert world.site.store.verify()["ok"]


def test_confirming_a_rotated_signer_gets_a_new_key_kept_across_a_lost_reply(
    world: Adopting,
) -> None:
    from mendari.hub import archive

    page = world.window("author", "agent_author", "viewer")
    add(page)
    result = page.locator("#hub-add-result")
    expect(result).to_contain_text("Added and verified.", timeout=30_000)
    private, public = archive.generate_key()
    world.hub.client(world.token).add_key("acme", public)
    signer = archive.load_private_key(private)
    agent = world.publish("2.0.0", signer)
    sent: list[tuple[str, str | None]] = []

    def interrupt(route: Route) -> None:
        request = route.request
        sent.append((request.headers["idempotency-key"], request.post_data))
        body = json.loads(request.post_data or "")
        assert body["ref"] == agent.ref
        response = route.fetch()
        if len(sent) == 1:
            assert response.status == 409 and not body["accept_new_key"]
            assert "retry-after" not in response.headers
            route.fulfill(response=response)
        elif len(sent) == 2:
            assert sent[1][0] != sent[0][0] and body["accept_new_key"] is True
            assert response.status == 201
            route.abort("failed")
        else:
            assert sent[1] == sent[2] and response.headers["idempotent-replayed"] == "true"
            route.fulfill(response=response)
        response.dispose()

    page.route("**/api/store/pulls", interrupt)
    add(page)
    confirmation = page.get_by_role("dialog")
    expect(confirmation).to_contain_text(archive.key_id(signer.public_key()))
    confirmation.get_by_role("button", name="Accept the key and add").click()
    expect(result).to_contain_text("was originally saved as a draft", timeout=30_000)
    assert len(sent) == 3
    with world.site.store._db.snapshot() as db:
        assert db.one("SELECT SUM(uploads) AS n FROM store_usage") == {"n": 2}
    assert world.site.store.verify()["ok"]
