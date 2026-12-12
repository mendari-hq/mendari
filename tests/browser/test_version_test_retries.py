# SPDX-License-Identifier: Apache-2.0
"""A test measurement is one dashboard click, including recovery of a lost response."""

from __future__ import annotations

from uuid import UUID

import pytest
from playwright.sync_api import Route, expect

from mendari.server.auth import person_id
from tests.browser.access_site import Site, person
from tests.browser.test_agent_store import CLINIC_A, copy
from tests.browser.test_agent_store import site as site
from tests.test_auth import IDP

pytestmark = pytest.mark.browser


def test_lost_run_renders_the_aggregate_and_a_fresh_click_starts_a_new_one(site: Site) -> None:
    user = person(site, sub="reader", org=CLINIC_A, roles=["agent_author", "reviewer"])
    page = site.window(user)
    copy(page)
    sent: list[str] = []
    messages: list[str] = []
    page.on("pageerror", lambda error: messages.append(str(error)))

    def intercept(route: Route) -> None:
        headers = route.request.headers
        assert headers["x-mendari-principal"] == person_id(IDP, "reader")
        assert headers["x-mendari-org"] == CLINIC_A
        sent.append(headers["idempotency-key"])
        assert UUID(sent[-1]).version == 4
        if len(sent) in (2, 3, 4):
            route.fulfill(status=409, headers={"Retry-After": "1"}, json={"detail": "running"})
            return
        if len(sent) == 7:
            route.fulfill(
                status=503,
                json={"detail": "Review charges before another run.", "paid_again": True},
            )
            return
        response = route.fetch()
        assert response.ok
        if len(sent) == 1:
            assert response.json()["cases"]
            route.fulfill(status=200, content_type="application/json", body='{"digest":')
        else:
            assert ("idempotent-replayed" in response.headers) == (len(sent) == 5)
            route.fulfill(response=response)
        response.dispose()

    page.route("**/api/store/versions/*/tests", intercept)
    button = page.get_by_role("button", name="Run the tests")
    box = page.locator("#tests-result")
    button.click()
    expect(box).to_contain_text("Case details were not kept", timeout=15_000)
    expect(box).to_contain_text("passed")
    expect(box).to_contain_text("0 passed, 0 failed")
    expect(box.locator("table")).to_have_count(0)
    assert len(sent) == 5 and len(set(sent)) == 1
    button.click()
    expect(box.locator('[data-table="tests-own"]')).to_be_visible()
    expect(box).not_to_contain_text("Case details were not kept")
    button.click()
    expect(page.get_by_text("Review charges before another run.").first).to_be_visible()
    expect(button).to_be_enabled()
    assert len(sent) == 7 and len(set(sent)) == 3
    assert not messages
    with site.store._db.snapshot() as db:
        keys = db.all("SELECT state FROM idempotency_keys WHERE route LIKE ?", ("%/tests",))
    assert keys == [{"state": "committed"}] * 2


def test_a_hung_test_run_has_one_absolute_dashboard_deadline(site: Site) -> None:
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=["agent_author"]))
    copy(page)
    page.clock.install()
    page.evaluate("""() => {
        const actual = window.fetch;
        window.attempts = 0;
        window.fetch = (path, options) => {
            if (!String(path).endsWith("/tests")) return actual(path, options);
            window.attempts++;
            return new Promise((resolve, reject) => {
                options.signal?.addEventListener("abort", () => {
                    window.aborted = true;
                    reject(new DOMException("aborted", "AbortError"));
                });
            });
        };
    }""")
    button = page.get_by_role("button", name="Run the tests")
    button.click()
    page.wait_for_function("window.attempts === 1")
    page.clock.fast_forward(300_001)
    expect(button).to_be_enabled()
    expect(page.get_by_text("The test reply was lost.", exact=False).first).to_be_visible()
    assert page.evaluate("[window.attempts, window.aborted]") == [1, True]
