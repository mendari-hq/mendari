# SPDX-License-Identifier: Apache-2.0
"""Both job controls recover the current step and choose a fresh key for the next one."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from playwright.sync_api import Route, expect

from mendari.errors import OutOfTime
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.server.auth import person_id
from tests.browser.access_site import Site, dialog, person
from tests.browser.test_agent_store import CLINIC_A, copy, store_tab
from tests.browser.test_agent_store import site as site
from tests.browser.test_agents import agents
from tests.test_auth import IDP
from tests.test_job_advance_replay import PAID

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("view", ["results", "dialog"])
def test_cut_progress_and_final_replies_send_one_key_per_step(
    site: Site, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=["agent_author", "viewer"]))
    digest = copy(page)
    sent: list[tuple[str, int, bool]] = []
    monkeypatch.setattr(store_jobs, "MAX_CASES", 2)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0)

    def intercept(route: Route) -> None:
        headers = route.request.headers
        assert headers["x-mendari-org"] == CLINIC_A
        assert headers["x-mendari-principal"] == person_id(IDP, "author")
        key = headers["idempotency-key"]
        assert UUID(key).version == 4 and route.request.post_data_json == {}
        reply = route.fetch(timeout=60_000)
        assert reply.status == 200
        sent.append((key, reply.json()["done"], reply.headers.get("idempotent-replayed") == "true"))
        if len(sent) == 1:
            route.abort("failed")
        elif len(sent) == 3:
            route.fulfill(status=200, content_type="application/json", body='{"state":')
        else:
            route.fulfill(response=reply)
        reply.dispose()

    page.route("**/api/store/jobs/*/advance", intercept)
    if view == "results":
        store_tab(page, "results")
        page.get_by_label("Version").select_option(digest)
        page.get_by_label("Dataset").select_option("name:test")
        page.get_by_role("button", name="Make the job").click()
        page.locator("button[data-advance]").click()
        expect(page.locator("button[data-advance]")).to_have_count(0, timeout=30_000)
    else:
        agents(page)
        page.locator(f'article[data-waiting="{digest}"]').get_by_role(
            "button", name="Evaluate…"
        ).click()
        ask = dialog(page)
        ask.get_by_label("Dataset").select_option("examples")
        ask.get_by_role("button", name="Evaluate", exact=True).click()
        expect(ask).to_have_count(0, timeout=30_000)
    assert sent == [
        (sent[0][0], 1, False),
        (sent[0][0], 1, True),
        (sent[2][0], 2, False),
        (sent[2][0], 2, True),
    ]
    assert sent[0][0] != sent[2][0]
    with site.store._db.snapshot() as db:
        assert len(db.all("SELECT id FROM eval_reports")) == 1


def test_paid_refusals_never_arm_an_automatic_step_or_change_a_keyed_body(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_jobs, "MAX_CASES", 2)
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=["agent_author"]))
    digest = copy(page)
    store_tab(page, "results")
    page.get_by_label("Version").select_option(digest)
    page.get_by_label("Dataset").select_option("name:test")
    page.get_by_role("button", name="Make the job").click()
    sent: list[tuple[str, str]] = []
    original = JobStore._slice
    calls: list[bool] = []
    pauses: list[str] = []

    def interrupted(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        calls.append(True)
        if len(calls) < 3:
            return store_jobs._Slice(
                None, PAID, 30, ended=OutOfTime("row"), paid=True, under_way=True
            )
        return original(self, *args, **kwargs)

    monkeypatch.setattr(JobStore, "_slice", interrupted)

    def intercept(route: Route) -> None:
        headers = route.request.headers
        sent.append((headers["idempotency-key"], str(route.request.post_data)))
        if len(sent) > 2:
            assert headers["x-mendari-job-pause"] == pauses[0 if len(sent) < 5 else 2]
        answer = route.fetch()
        if answer.status == 503:
            pauses.append(answer.json()["pause"])
        if len(sent) in (1, 3):
            assert answer.status == 503 and answer.json()["paid_again"]
            route.abort("failed")
        else:
            route.fulfill(response=answer)
        answer.dispose()

    page.route("**/api/store/jobs/*/advance", intercept)
    button = page.locator("button[data-advance]")
    button.click()
    expect(page.locator("#toast")).to_contain_text("pays for those calls again")
    expect(button).to_be_enabled()
    assert len(calls) == 1 and len(sent) == 2 and sent[0] == sent[1] and sent[0][1] == "{}"
    button.click()
    expect(button).to_be_enabled()
    assert len(calls) == 2 and len(sent) == 4 and sent[2] == sent[3]
    button.click()
    expect(button).to_have_count(0, timeout=20_000)
    assert len(calls) == 3 and len(set(k for k, _ in sent)) == 3
    assert pauses[0] == pauses[1] != pauses[2] == pauses[3]
    assert [body for _, body in sent[2:]] == ['{"pay_again":true}'] * 3


def test_pending_retries_keep_their_key_but_a_provider_wait_starts_a_new_step(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_jobs, "MAX_CASES", 1)
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=["agent_author"]))
    digest = copy(page)
    store_tab(page, "results")
    page.get_by_label("Version").select_option(digest)
    page.get_by_role("button", name="Make the job").click()
    sent: list[str] = []

    def intercept(route: Route) -> None:
        key = route.request.headers["idempotency-key"]
        assert route.request.post_data_json == {}
        sent.append(key)
        if len(sent) == 1:
            route.fulfill(status=409, headers={"retry-after": "1"}, json={"detail": "under way"})
        elif len(sent) == 2:
            route.fulfill(
                status=429,
                headers={"retry-after": "1", "Mendari-Job-Step": "settled"},
                json={"error": "JobWaiting", "retry_after": 1, "detail": "wait"},
            )
        else:
            route.continue_()

    page.route("**/api/store/jobs/*/advance", intercept)
    button = page.locator("button[data-advance]")
    button.click()
    expect(button).to_have_count(0, timeout=20_000)
    assert len(sent) == 3 and sent[0] == sent[1] != sent[2]


@pytest.mark.parametrize("view", ["results", "dialog"])
def test_a_failed_pause_save_never_authorizes_payment_and_only_a_pinned_pause_retries(
    site: Site, view: str
) -> None:
    page = site.window(person(site, sub="author", org=CLINIC_A, roles=["viewer", "agent_author"]))
    digest = copy(page)
    jobs: list[str] = []
    attempts: list[tuple[str, str, str | None]] = []
    pause = "1" * 64

    def created(route: Route) -> None:
        if route.request.method == "POST":
            jobs.append(route.request.headers.get("idempotency-key", ""))
        route.continue_()

    def asked(route: Route) -> None:
        headers = route.request.headers
        attempts.append(
            (
                headers["idempotency-key"],
                str(route.request.post_data),
                headers.get("x-mendari-job-pause"),
            )
        )
        n = len(attempts)
        if n == 1:
            route.fulfill(
                status=503,
                json={
                    "error": "EvaluationUnrecorded",
                    "detail": "Check whether work was counted.",
                    "paid_again": True,
                },
            )
        elif n == 2:
            route.fulfill(
                status=503,
                headers={"Mendari-Job-Step": "settled"},
                json={
                    "error": "JobPaused",
                    "detail": "Confirm the specific pause.",
                    "paid_again": True,
                    "pause": pause,
                },
            )
        elif n in (3, 4):
            route.fulfill(
                status=429 if n == 3 else 503,
                headers={"Retry-After": "1"},
                json={"detail": "Try this step again."},
            )
        else:
            route.fulfill(status=409, json={"detail": "The job has moved."})

    page.route("**/api/store/jobs", created)
    page.route("**/api/store/jobs/*/advance", asked)
    if view == "results":
        store_tab(page, "results")
        page.get_by_label("Version").select_option(digest)
        page.get_by_role("button", name="Make the job").click()
        button = page.locator("button[data-advance]")
        message = page.locator("#toast")
    else:
        agents(page)
        page.locator(f'article[data-waiting="{digest}"]').get_by_role(
            "button", name="Evaluate…"
        ).click()
        prompt = dialog(page)
        prompt.get_by_label("Dataset").select_option("examples")
        button = prompt.locator("button.primary")
        message = prompt.locator(".error")
    for text in (
        "Check whether work was counted.",
        "Confirm the specific pause.",
        "The job has moved.",
    ):
        button.click()
        expect(message).to_contain_text(text, timeout=12_000)
        expect(button).to_be_enabled()
    assert len(jobs) == 1 and UUID(jobs[0]).version == 4
    assert [a[1:] for a in attempts[:2]] == [("{}", None)] * 2
    assert len(set(a[0] for a in attempts)) == 3 and len(attempts) == 5
    assert attempts[2:] == [(attempts[2][0], '{"pay_again":true}', pause)] * 3
