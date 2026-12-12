# SPDX-License-Identifier: Apache-2.0
"""A lost dashboard reply never changes a copy, edit or signed archive into a second action."""

from __future__ import annotations

import re
from pathlib import Path
from uuid import UUID

import pytest
from playwright.sync_api import Route, expect

from mendari.server.auth import person_id
from tests.browser.access_site import Site, person
from tests.browser.test_agent_store import CLINIC_B, _signed, _upload, copy, digest_of
from tests.browser.test_agent_store import site as site
from tests.support.registry import ROUTER_RULES
from tests.test_auth import IDP

pytestmark = pytest.mark.browser


def test_the_browser_keeps_one_author_key_and_body_per_draft(site: Site, tmp_path: Path) -> None:
    archive = _signed(site, tmp_path, {"message": {"body": "Synthetic refill request"}})
    page = site.window(person(site, sub="author", org=CLINIC_B, roles=["agent_author"]))
    sent: list[tuple[str, str, bytes | None]] = []

    def interrupt(route: Route) -> None:
        request = route.request
        if request.method != "POST":
            route.continue_()
            return
        headers = request.headers
        key = headers.get("idempotency-key", "")
        sent.append((request.url, key, request.post_data_buffer))
        if not key:
            route.continue_()
            return
        assert UUID(key).version == 4
        assert headers["x-mendari-principal"] == person_id(IDP, "author")
        assert headers["x-mendari-org"] == CLINIC_B
        if request.url.endswith("/versions"):
            assert headers["content-type"] == "application/octet-stream"
            assert request.post_data_buffer == archive
        result = route.fetch()
        assert result.status == 201
        if len(sent) % 2:
            assert "idempotent-replayed" not in result.headers
            if request.url.endswith("/edits"):
                route.abort("failed")
            else:
                route.fulfill(status=201, content_type="application/json", body='{"digest":')
        else:
            assert sent[-1] == sent[-2]
            assert result.headers["idempotent-replayed"] == "true"
            route.fulfill(response=result)
        result.dispose()

    page.route("**/api/store/**", interrupt)
    parent = copy(page)
    page.get_by_label("File").select_option(ROUTER_RULES)
    content = page.get_by_label("Content")
    expect(content).not_to_have_value("")
    content.fill(content.input_value() + "\n# reviewed edit\n")
    page.get_by_role("button", name="Save as a new draft").click()
    expect(page).not_to_have_url(re.compile(re.escape(parent.replace(":", "%3A"))), timeout=20_000)
    assert digest_of(page) != parent
    _upload(page, tmp_path, archive)
    expect(page.locator("#upload-result")).to_contain_text(f"{CLINIC_B}/uploaded")
    assert len(sent) == 6 and len({key for _, key, _ in sent}) == 3
    with site.store._db.snapshot() as db:
        drafts = db.all("SELECT source, state FROM store_versions ORDER BY source")
        assert drafts == [
            {"source": source, "state": "draft"} for source in ("copy", "edit", "upload")
        ]
        assert db.one("SELECT SUM(uploads) AS n FROM store_usage") == {"n": 3}
    assert site.store.verify()["ok"]
