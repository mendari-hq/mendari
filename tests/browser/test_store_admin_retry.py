# SPDX-License-Identifier: Apache-2.0
"""A lost administrative answer in either agent view keeps the same click and person."""

from __future__ import annotations

from uuid import UUID

import pytest
from playwright.sync_api import Page, Route, expect

from mendari.server.auth import person_id
from tests.browser.access_site import Site, dialog, person
from tests.browser.test_agent_store import CLINIC_A, copy, run_job, store_tab
from tests.browser.test_agent_store import site as site
from tests.browser.test_agents import agents
from tests.test_auth import IDP

pytestmark = pytest.mark.browser


def lose_first(page: Page, sub: str, seen: list[str]) -> None:
    """Deliver the first request, then cut its response before the page can read it."""

    def intercept(route: Route) -> None:
        request = route.request
        if request.method == "GET":
            route.continue_()
            return
        headers = request.headers
        assert headers.get("x-mendari-org") == CLINIC_A
        assert headers.get("x-mendari-principal") == person_id(IDP, sub)
        key = headers.get("idempotency-key", "")
        assert UUID(key).version == 4
        seen.append(key)
        result = route.fetch()
        if len(seen) % 2:
            assert key not in seen[:-1]
            assert result.ok and "idempotent-replayed" not in result.headers
            if request.method == "DELETE":
                route.abort("failed")
            elif request.url.endswith("/retire"):
                route.fulfill(status=503, json={"detail": "busy"}, headers={"retry-after": "0"})
            else:
                route.fulfill(status=201, content_type="application/json", body='{"id":')
        else:
            assert key == seen[-2] and result.headers.get("idempotent-replayed") == "true"
            route.fulfill(response=result)
        result.dispose()

    page.route("**/api/store/**", intercept)


def test_start_stop_restart_and_retire_keep_their_own_keys(site: Site) -> None:
    author = site.window(person(site, sub="author", org=CLINIC_A, roles=["agent_author", "viewer"]))
    digest = copy(author)
    run_job(author, version=digest)
    page = site.window(person(site, sub="signer", org=CLINIC_A, roles=["governance"]))
    sent: list[str] = []
    lose_first(page, "signer", sent)
    store_tab(page, "promote")
    form = page.locator(f'form[data-promote="{digest}"]')
    form.get_by_label("Reference").fill("Synthetic first")
    form.get_by_role("button", name="Promote…").click()
    dialog(page).get_by_role("button", name="Promote").click()
    page.locator("[data-retire]").click()
    dialog(page).get_by_role("button", name="Stop serving").click()
    expect(form).to_be_visible()

    agents(page)
    page.locator(f'[data-serve="{digest}"]').click()
    dialog(page).get_by_label("Reference").fill("Synthetic second")
    dialog(page).get_by_role("button", name="Start serving", exact=True).click()
    page.locator("[data-stop]").click()
    dialog(page).get_by_role("button", name="Stop serving").click()
    expect(page.locator(f'[data-serve="{digest}"]')).to_be_visible()
    assert len(sent) == 8 and len(set(sent)) == 4
    with site.store._db.snapshot() as db:
        rows = db.all("SELECT reference, retired_at FROM store_promotions ORDER BY created_at")
        assert [row["reference"] for row in rows] == ["Synthetic first", "Synthetic second"]
        assert all(row["retired_at"] for row in rows)
    assert site.store.verify()["ok"]


def test_lost_withdrawal_reply_does_not_strand_the_dialog(site: Site) -> None:
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=["agent_author", "viewer"]))
    digest = copy(page)
    agents(page)
    sent: list[str] = []
    lose_first(page, "author", sent)
    page.locator(f'[data-withdraw="{digest}"]').click()
    dialog(page).get_by_role("button", name="Withdraw", exact=True).click()
    expect(dialog(page)).to_have_count(0)
    expect(page.locator("#agents-body")).to_contain_text("Nothing is waiting.")
    assert len(sent) == 2 and site.store.verify()["ok"]
