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


def test_recover_a_queued_job_without_making_another_one(site: Site) -> None:
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=["agent_author"]))
    digest = copy(page)
    store_tab(page, "results")
    sent: list[str] = []

    def send(route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        key = route.request.headers["idempotency-key"]
        assert UUID(key).version == 4
        sent.append(key)
        result = route.fetch()
        assert result.status == 201
        if len(sent) == 1:
            route.abort("failed")
        else:
            assert result.headers["idempotent-replayed"] == "true"
            route.fulfill(response=result)
        result.dispose()

    page.route("**/api/store/jobs", send)
    page.get_by_label("Version").select_option(digest)
    page.get_by_label("Dataset").select_option("name:test")
    page.get_by_role("button", name="Make the job").click()
    expect(page.locator("button[data-advance]")).to_have_count(1, timeout=20_000)
    assert len(sent) == 2 and sent[0] == sent[1]
    with site.store._db.snapshot() as db:
        assert len(db.all("SELECT id FROM store_jobs")) == 1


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


@pytest.mark.parametrize("fault", ["changed-person", "busy", "limited", "old-server"])
def test_a_store_retry_cannot_change_person_or_drop_its_key(site: Site, fault: str) -> None:
    roles = ["agent_author", "viewer"]
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=roles))
    digest = copy(page)
    agents(page)
    replacement = person(site, sub="other", email="other@example.org", org=CLINIC_A, roles=roles)
    seen: list[str] = []

    def intercept(route: Route) -> None:
        request = route.request
        assert request.method == "DELETE"
        assert request.headers["x-mendari-principal"] == person_id(IDP, "author")
        seen.append(request.headers["idempotency-key"])
        if fault == "old-server":
            route.fulfill(status=400, json={"detail": "Unsupported key"})
        elif len(seen) > 1:
            route.continue_()
        elif fault == "changed-person":
            name, _, value = replacement["cookie"].partition("=")
            page.context.add_cookies(
                [{"name": name, "value": value, "url": site.base, "secure": True, "httpOnly": True}]
            )
            route.abort("failed")
        else:
            route.fulfill(
                status=409 if fault == "busy" else 429,
                headers={"retry-after": "0"},
                json={"detail": "Retry later"},
            )

    page.route("**/api/store/versions/*", intercept)
    page.locator(f'[data-withdraw="{digest}"]').click()
    dialog(page).get_by_role("button", name="Withdraw", exact=True).click()
    if fault in ("changed-person", "old-server"):
        failure = "signed-in person changed" if fault == "changed-person" else "Unsupported key"
        expect(dialog(page).get_by_role("alert")).to_contain_text(failure)
        expected = "draft"
    else:
        expect(dialog(page)).to_have_count(0)
        expected = "withdrawn"
    assert len(seen) == (1 if fault == "old-server" else 2) and len(set(seen)) == 1
    with site.store._db.snapshot() as db:
        assert db.one("SELECT state FROM store_versions WHERE digest = ?", (digest,)) == {
            "state": expected
        }


def test_job_creation_waits_out_the_original_lease_without_a_second_click(site: Site) -> None:
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=["agent_author"]))
    digest = copy(page)
    store_tab(page, "results")
    sent: list[str] = []
    # Two long reservation waits and one last short wait. Record the actual
    # delays requested by the console, but do not spend 61 s of wall time.
    page.evaluate("""() => {
        const delay = window.setTimeout.bind(window);
        window.waits = [];
        window.setTimeout = (fn, ms, ...args) => {
            if (ms === 30000 || ms === 1000) {
                window.waits.push(ms);
                return delay(fn, 0, ...args);
            }
            return delay(fn, ms, ...args);
        };
    }""")

    def send(route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        sent.append(route.request.headers["idempotency-key"])
        if len(sent) <= 3:
            route.fulfill(
                status=409,
                headers={"Retry-After": "30" if len(sent) < 3 else "1"},
                json={"detail": "working"},
            )
        else:
            route.continue_()

    page.route("**/api/store/jobs", send)
    page.get_by_label("Version").select_option(digest)
    page.get_by_label("Dataset").select_option("name:test")
    page.get_by_role("button", name="Make the job").click()
    expect(page.locator("button[data-advance]")).to_have_count(1, timeout=8_000)
    assert len(sent) == 4 and len(set(sent)) == 1
    assert page.evaluate("window.waits.filter(ms => ms === 30000).length") == 2
    with site.store._db.snapshot() as db:
        assert len(db.all("SELECT id FROM store_jobs")) == 1
