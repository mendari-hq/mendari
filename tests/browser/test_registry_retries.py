# SPDX-License-Identifier: Apache-2.0
"""Lost dashboard replies against the local synthetic registry."""

from __future__ import annotations

from uuid import UUID

import pytest
from playwright.sync_api import Route, expect

from tests.browser.access_site import Site, access, dialog, lead, row
from tests.browser.test_registry_accounts import claim
from tests.browser.test_registry_accounts import site as site
from tests.browser.test_registry_sites import register

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("cut", ["lost", "body", "busy"])
def test_a_lost_mint_reply_identifies_one_token_to_revoke(site: Site, cut: str) -> None:
    page = site.window(lead(site))
    claim(page)
    access(page, "publisher-tokens")
    sent: list[str] = []
    issued: list[str] = []

    def intercept(route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        sent.append(route.request.headers.get("idempotency-key", ""))
        assert route.request.headers["x-mendari-org"] == "clinic-a"
        if len(sent) == 1:
            first = route.fetch()
            assert first.status == 201
            issued.append(first.json()["id"])
            first.dispose()
            if cut == "busy":
                route.fulfill(status=503, headers={"retry-after": "0"}, json={"detail": "busy"})
            elif cut == "body":
                route.fulfill(status=201, content_type="application/json", body='{"token":')
            else:
                route.abort("failed")
        else:
            route.continue_()

    page.route("**/api/registry/tokens", intercept)
    page.get_by_label("Name", exact=True).fill("synthetic")
    page.get_by_label("Namespace").select_option("acme")
    page.get_by_role("button", name="Mint token").click()
    expect(row(page, "publisher-tokens", "synthetic")).to_have_count(1)
    assert len(sent) == 2 and sent[0] == sent[1] and UUID(sent[0]).version == 4
    expect(dialog(page)).to_have_count(0)
    expect(page.locator("#toast")).to_contain_text(issued[0])
    expect(page.locator("#toast")).to_contain_text("Revoke")
    assert "ohr_" not in page.locator("main").inner_text()
    with site.store._db.snapshot() as db:
        assert db.all("SELECT id FROM hub_publisher_tokens") == [{"id": issued[0]}]


def test_a_new_site_submission_gets_a_fresh_key_after_retry(site: Site) -> None:
    page = site.window(lead(site))
    sent: list[str] = []

    def intercept(route: Route) -> None:
        if route.request.method == "POST":
            sent.append(route.request.headers.get("idempotency-key", ""))
            if len(sent) == 1:
                route.abort("failed")
                return
        route.continue_()

    page.route("**/api/registry/sites", intercept)
    assert register(page, "Synthetic One") != register(page, "Synthetic Two")
    assert len(sent) == 3 and sent[0] == sent[1] != sent[2]


def test_registry_retry_stops_when_another_admin_signs_in(site: Site) -> None:
    """A session cookie can change outside this window. The first caller's
    retry must not be a fresh logical action by the replacement principal."""
    from mendari.server.auth import person_id
    from tests.browser.access_site import person
    from tests.test_registry_mount import IDP

    page = site.window(lead(site))
    access(page, "sites")
    replacement = person(site, sub="next", org="clinic-a", roles=["admin"])
    name, _, value = replacement["cookie"].partition("=")
    statuses: list[int] = []
    principals: list[str] = []

    def changed(route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        principals.append(route.request.headers.get("x-mendari-principal", ""))
        response = route.fetch()
        statuses.append(response.status)
        if len(statuses) == 1:
            page.context.add_cookies(
                [
                    {
                        "name": name,
                        "value": value,
                        "url": site.base,
                        "httpOnly": True,
                        "secure": True,
                        "sameSite": "Lax",
                    }
                ]
            )
            route.abort("failed")
        else:
            route.fulfill(response=response)

    page.route("**/api/registry/sites", changed)
    page.get_by_label("Name", exact=True).fill("Only once")
    page.get_by_role("button", name="Register", exact=True).click()
    expect(page.locator("#site-error")).to_contain_text("signed-in person changed")
    assert statuses == [201, 409]
    assert principals == [person_id(IDP, "lead")] * 2
    with site.store._db.snapshot() as db:
        assert db.all("SELECT name FROM hub_sites") == [{"name": "Only once"}]
