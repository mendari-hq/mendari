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


def test_multipart_retry_reuses_only_the_key_and_bytes_of_the_current_part(
    site: Site, tmp_path: Path
) -> None:
    """Exercise two real part writes. Stop at the boundary before archive verification."""
    page = site.window(person(site, sub="author", org=CLINIC_B, roles=["agent_author"]))
    first = b"synthetic upload" * (3 * 1024 * 1024 // 16)
    last = b"second part"
    seen: list[tuple[str, str, bytes | None]] = []

    def interrupt(route: Route) -> None:
        request = route.request
        if request.url.endswith("/complete"):
            route.fulfill(status=422, json={"detail": "synthetic stop", "phi": {"findings": []}})
            return
        if request.method not in ("POST", "PUT"):
            route.continue_()
            return
        headers = request.headers
        assert headers["x-mendari-principal"] == person_id(IDP, "author")
        assert headers["x-mendari-org"] == CLINIC_B
        key = headers["idempotency-key"]
        assert UUID(key).version == 4
        seen.append((request.url, key, request.post_data_buffer))
        if request.method == "PUT":
            assert headers["content-type"] == "application/octet-stream"
            assert request.post_data_buffer == (first if request.url.endswith("/0") else last)
        result = route.fetch()
        assert result.status == (201 if request.method == "POST" else 200)
        if len(seen) % 2:
            route.abort("failed")
        else:
            assert seen[-2] == seen[-1]
            assert result.headers["idempotent-replayed"] == "true"
            route.fulfill(response=result)
        result.dispose()

    page.route("**/api/store/uploads**", interrupt)
    _upload(page, tmp_path, first + last)
    assert len(seen) == 6 and len({key for _, key, _ in seen}) == 3
    with site.store._db.snapshot() as db:
        assert len(db.all("SELECT id FROM store_uploads")) == 1
        assert [
            bytes(row["data"]) for row in db.all("SELECT data FROM store_upload_parts ORDER BY n")
        ] == [first, last]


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
    expect(page.locator("#upload-result")).to_contain_text("was originally saved as a draft")
    expect(page.locator("#upload-result")).to_contain_text(f"{CLINIC_B}/uploaded")
    assert len(sent) == 6 and len({key for _, key, _ in sent}) == 3
    with site.store._db.snapshot() as db:
        drafts = db.all("SELECT source, state FROM store_versions ORDER BY source")
        assert drafts == [
            {"source": source, "state": "draft"} for source in ("copy", "edit", "upload")
        ]
        assert db.one("SELECT SUM(uploads) AS n FROM store_usage") == {"n": 3}
    assert site.store.verify()["ok"]


def test_a_changed_session_cannot_turn_a_lost_copy_into_another_authors_write(site: Site) -> None:
    from tests.browser.conftest import TRIAGE
    from tests.browser.test_agent_store import store_tab

    roles = ["agent_author"]
    page = site.window(person(site, sub="first", org=CLINIC_B, roles=roles))
    replacement = person(site, sub="second", email="second@example.org", org=CLINIC_B, roles=roles)
    attempts: list[str] = []

    def replace_person(route: Route) -> None:
        headers = route.request.headers
        assert headers["x-mendari-principal"] == person_id(IDP, "first")
        attempts.append(headers["idempotency-key"])
        if len(attempts) > 1:
            route.continue_()
            return
        result = route.fetch()
        assert result.status == 201
        result.dispose()
        name, _, value = replacement["cookie"].partition("=")
        page.context.add_cookies(
            [{"name": name, "value": value, "url": site.base, "secure": True, "httpOnly": True}]
        )
        route.abort("failed")

    page.route("**/api/store/copies", replace_person)
    store_tab(page, "agents")
    page.get_by_label("Agent to copy", exact=True).fill(TRIAGE)
    page.get_by_label("Name of the copy").fill("mine")
    page.get_by_role("button", name="Copy", exact=True).click()
    expect(page.locator("#toast")).to_contain_text("signed-in person changed", timeout=15_000)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    with site.store._db.snapshot() as db:
        assert db.all("SELECT created_by FROM store_versions") == [
            {"created_by": person_id(IDP, "first")}
        ]
        assert db.one(
            "SELECT COUNT(*) AS n FROM idempotency_keys WHERE result_kind = 'store_version.created'"
        ) == {"n": 1}
