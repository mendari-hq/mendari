# SPDX-License-Identifier: Apache-2.0
"""The agent store in the dashboard (LP-20j): copy, edit, test, evaluate, compare and promote in
a second organization, the promoted version answering that organization alone; the author sees no
promote control and why; a refused upload shows kinds and places and no value; too few cases read
"insufficient evidence"; without the store the view is not there. The agent copied is the triage
test fixture.

A real server at `localhost` (tests/browser/access_site.py) in memberships mode with
`MENDARI_AGENT_STORE=on`. Run with `uv run pytest -m browser`."""

from __future__ import annotations

import json
import math
import re
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from playwright.sync_api import Browser, Locator, Page, expect

from mendari.core.agent import load_agent
from mendari.core.registry import resolve_agent
from mendari.evals.store_jobs import SLICE_REQUEST_S, JobStore
from mendari.hub import archive
from mendari.server import limits
from tests.browser.access_site import Site, dialog, memberships, person, running
from tests.browser.conftest import TRIAGE
from tests.browser.test_accessibility import violations
from tests.conftest import TRIAGE_DIR

pytestmark = pytest.mark.browser

CLINIC_A, CLINIC_B = "clinic-a", "clinic-b"
SECRET_PHONE = "617-555-2368"
OWN = {"x-mendari-request": "1"}


@pytest.fixture
def site(browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    memberships(monkeypatch)
    monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
    with running(browser, tmp_path / "a.db") as here:
        yield here


def store_tab(page: Page, tab: str) -> None:
    page.goto("about:blank")
    page.goto(f"/#store/{tab}")
    expect(page.locator("main h1")).to_have_text("Agent store")
    expect(page.locator(f'.tabs a[data-tab="{tab}"]')).to_have_attribute("aria-current", "page")
    expect(page.locator("#store-body")).not_to_have_attribute("aria-busy", "true")


def copy(page: Page, name: str = "triage-copy") -> str:
    store_tab(page, "agents")
    page.get_by_label("Agent to copy", exact=True).fill(TRIAGE)
    page.get_by_label("Name of the copy").fill(name)
    page.get_by_role("button", name="Copy", exact=True).click()
    expect(page).to_have_url(re.compile(r"#store/version/sha256"), timeout=20_000)
    expect(page.locator("main h1")).to_contain_text(name)
    return digest_of(page)


def digest_of(page: Page) -> str:
    return page.url.rsplit("/", 1)[-1].replace("%3A", ":")


def run_job(page: Page, *, version: str | None = None, agent: str | None = None) -> None:
    store_tab(page, "results")
    if agent:
        page.get_by_label("Or an agent served here (the current one)").fill(agent)
    else:
        page.get_by_label("Version").select_option(version)
    page.get_by_label("Dataset").select_option("name:test")
    page.get_by_role("button", name="Make the job").click()
    expect(page.locator('[data-table="store-jobs"] tbody tr')).not_to_have_count(0)
    run = page.locator("button[data-advance]").first
    run.click()
    expect(page.locator("button[data-advance]")).to_have_count(0, timeout=120_000)


def compare(page: Page) -> None:
    """The draft's job against the served agent's, on the same test set."""
    store_tab(page, "compare")
    options = page.locator("#compare-draft option")
    named = {o.inner_text(): str(o.get_attribute("value")) for o in options.all()}
    current = next(v for t, v in named.items() if t.startswith(TRIAGE))
    draft = next(v for t, v in named.items() if not t.startswith(TRIAGE))
    page.get_by_label("Draft", exact=True).select_option(draft)
    page.get_by_label("Current", exact=True).select_option(current)
    page.get_by_role("button", name="Compare").click()


def decide(site: Site, headers: dict[str, str], agent_id: str) -> dict[str, object]:
    with httpx.Client(base_url=site.base, headers={**headers, **OWN}) as client:
        client.post("/api/notice/acknowledge", json={})
        answer = client.post(
            f"/api/agents/{agent_id}/decide", json={"message": {"body": "Refill please"}}
        )
    assert answer.status_code == 200, answer.text
    return dict(answer.json())


def test_copy_edit_test_compare_and_promote_in_a_second_organization(site: Site) -> None:
    """In clinic-b an author copies the triage agent, edits a rule, runs the tests and two jobs,
    reads the comparison; a second person promotes; a decide request from clinic-b is answered by
    the promoted digest, and one from clinic-a by the served agent."""
    author = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=["agent_author"])
    )
    first = copy(author)
    author.get_by_label("File").select_option("logic/router_rules.yaml")
    content = author.get_by_label("Content")
    expect(content).not_to_have_value("")
    content.fill(content.input_value() + "\n# reviewed by the clinic\n")
    author.get_by_role("button", name="Save as a new draft").click()
    expect(author).not_to_have_url(re.compile(re.escape(first.replace(":", "%3A"))), timeout=20_000)
    expect(author.locator("main h1")).to_contain_text("triage-copy")
    draft = digest_of(author)
    author.get_by_role("button", name="Run the tests").click()
    expect(author.locator("#tests-result")).to_contain_text("passed", timeout=20_000)
    run_job(author, version=draft)
    run_job(author, agent=TRIAGE)
    compare(author)
    expect(author.locator("#compare-result")).to_contain_text("cases paired")

    approver = site.window(
        person(site, sub="gus", email="gus@example.org", org=CLINIC_B, roles=["governance"])
    )
    store_tab(approver, "promote")
    form = approver.locator(f'form[data-promote="{draft}"]')
    form.get_by_label("Reference (where the sign-off is recorded)").fill("CAB-2026-11")
    form.get_by_role("button", name="Promote…").click()
    dialog = approver.locator("dialog[open]")
    expect(dialog).to_contain_text("clinic-b")
    dialog.get_by_role("button", name="Promote").click()
    expect(approver.locator('[data-table="promotions"]')).to_contain_text(f"{CLINIC_B}/triage-copy")

    b = person(site, sub="rae", email="rae@example.org", org=CLINIC_B, roles=["reviewer"])
    assert decide(site, b, f"{CLINIC_B}/triage-copy")["agent"]["digest"] == draft  # type: ignore[index]
    a = person(site, sub="ana", email="ana@example.org", org=CLINIC_A, roles=["reviewer"])
    assert decide(site, a, TRIAGE)["agent"]["digest"] == resolve_agent(TRIAGE).digest  # type: ignore[index]
    with httpx.Client(base_url=site.base, headers={**a, **OWN}) as client:
        assert client.post(f"/api/agents/{CLINIC_B}/triage-copy/decide", json={}).status_code == 404


# -- a job at the model account's rate limit (ADR-0029, point 4) ---------------------------------


def a_job_to_run(site: Site) -> Page:
    """An author's Results tab with one job made and not yet run."""
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=["agent_author"])
    )
    digest = copy(page)
    store_tab(page, "results")
    page.get_by_label("Version").select_option(digest)
    page.get_by_label("Dataset").select_option("name:test")
    page.get_by_role("button", name="Make the job").click()
    expect(page.locator("button[data-advance]")).to_have_count(1)
    return page


def refusing_the_first_advance(
    page: Page, body: dict[str, object], *, status: int = 429
) -> list[float]:
    """The job's first `advance` is answered `status` with `body`, as the server answers at the
    model account's rate limit: a settled `429` with the body's `retry_after` if present,
    or `200` for a slice that kept cases and says the seconds beside its progress. Every
    later one reaches the server. The list gets the time of each `advance` the console sent."""
    sent: list[float] = []

    def answer(route: Any) -> None:
        sent.append(time.monotonic())
        if len(sent) > 1:
            route.continue_()
            return
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        if status == 429:
            headers["Mendari-Job-Step"] = "settled"
            if "retry_after" in body:
                headers["retry-after"] = str(body["retry_after"])
        route.fulfill(status=status, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", answer)
    return sent


def kept_and_waiting(page: Page, seconds: int) -> dict[str, object]:
    """What `advance` answers for a slice that kept cases and then met the limit: the job's
    progress, the seconds to wait, and the words `JobWaiting` says."""
    return {
        "id": page.locator("button[data-advance]").get_attribute("data-advance"),
        "state": "running",
        "done": 3,
        "total": 12,
        "retry_after": seconds,
        "detail": "This job is waiting: it keeps the 3 of 12 cases it has decided.",
    }


def test_a_job_waiting_at_the_model_account_s_rate_limit_is_waited_out_and_goes_on(
    site: Site,
) -> None:
    """`JobWaiting`: the provider turned a case's first call away, nothing was paid for, and the
    job keeps what it decided. The console says it is waiting, waits the seconds it is told, and
    advances the job again by itself, to its end."""
    page = a_job_to_run(site)
    sent = refusing_the_first_advance(
        page, {"error": "JobWaiting", "detail": "This job is waiting.", "retry_after": 1}
    )
    page.locator("button[data-advance]").click()
    expect(page.locator("#toast")).to_contain_text(
        "Waiting 1 s for the model account's rate limit: the job goes on after"
        ", while this view is open"
    )
    expect(page.locator("button[data-advance]")).to_have_count(0, timeout=120_000)
    expect(page.locator('[data-table="store-jobs"]')).to_contain_text("done")
    assert len(sent) >= 2  # refused once, then advanced again with nobody asking


def test_a_slice_that_kept_cases_and_met_the_limit_is_waited_out_before_the_next_advance(
    site: Site,
) -> None:
    """Re-check 5, R5-4. A slice that kept cases and then met the limit answers its progress
    with the seconds the provider asks for. The console says it is waiting and waits them
    before it advances the job again, where it advanced at once, and the job's next call was
    turned away again for nothing."""
    page = a_job_to_run(site)
    sent = refusing_the_first_advance(page, kept_and_waiting(page, 2), status=200)
    page.locator("button[data-advance]").click()
    expect(page.locator("#toast")).to_contain_text(
        "Waiting 2 s for the model account's rate limit: the job goes on after"
        ", while this view is open"
    )
    expect(page.locator("button[data-advance]")).to_have_count(0, timeout=120_000)
    expect(page.locator('[data-table="store-jobs"]')).to_contain_text("done")
    assert len(sent) >= 2 and sent[1] - sent[0] >= 2  # the seconds it was told, and no sooner


@pytest.mark.parametrize(
    "status, refusal",
    [
        # A case the job paid calls for and dropped: advanced again, it pays for them again.
        (429, {"error": "JobCaseUnfinished", "detail": "This job could not finish a case."}),
        # A wait no limit counted by the minute asks for: a person's to decide.
        (429, {"error": "JobWaiting", "detail": "This job is waiting.", "retry_after": 3600}),
        # The same wait, said beside the progress of a slice that kept cases.
        (200, None),
        # A slice another call holds, on a deployment whose own limit makes the wait two minutes:
        # its claim ends as late as a claim can (`held_s`, which the server says with `held`), so
        # the wait is refused for its length, a person's, and not for the claim's end.
        (
            200,
            {
                "held": True,
                "held_s": math.ceil(SLICE_REQUEST_S),
                "retry_after": 120,
                "detail": "Another call holds this job's slice.",
            },
        ),
    ],
    ids=[
        "a case it paid for",
        "an hour's wait",
        "an hour's wait after cases kept",
        "a held slice's two minutes",
    ],
)
def test_a_job_s_refusal_that_is_a_person_s_to_decide_is_not_advanced_past(
    site: Site, status: int, refusal: dict[str, object] | None
) -> None:
    """Nothing advances the job again by itself: the console shows the server's words and stops,
    the job still to run when someone decides to."""
    page = a_job_to_run(site)
    refusal = refusal or kept_and_waiting(page, 3600)
    if refusal.get("held"):
        refusal = {**kept_and_waiting(page, 120), **refusal, "done": 0}
    sent = refusing_the_first_advance(page, refusal, status=status)
    page.locator("button[data-advance]").click()
    expect(page.locator("#toast")).to_contain_text(str(refusal["detail"]))
    expect(page.locator("#toast")).to_have_class(re.compile(r"\berror\b"))
    page.wait_for_timeout(1500)  # long enough for a loop that went on to have asked again
    assert len(sent) == 1
    expect(page.locator("button[data-advance]")).to_have_count(1)  # still there, for a person


def test_a_job_that_waits_ten_times_in_a_row_is_the_person_s_at_the_eleventh(site: Site) -> None:
    """The console waits a job at its model account's rate limit out by itself ten times in a
    row, and no more: the eleventh `JobWaiting` is shown, the job still to run when someone
    decides to. (The count is the loop's own, which this round's rework of the loop touched.)"""
    page = a_job_to_run(site)
    sent: list[str] = []

    def waiting_again(route: Any) -> None:
        sent.append(route.request.headers["idempotency-key"])
        body = {"error": "JobWaiting", "detail": "This job is waiting.", "retry_after": 1}
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        headers["Mendari-Job-Step"] = "settled"
        headers["retry-after"] = "1"
        route.fulfill(status=429, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", waiting_again)
    paused(page, 1)
    page.locator("button[data-advance]").click()
    for wait in range(1, 11):
        waits_begun(page, wait)
        assert len(sent) == wait
        page.clock.run_for(1_000)
    expect(page.locator("#toast")).to_have_text("This job is waiting.")
    expect(page.locator("#toast")).to_have_class(re.compile(r"\berror\b"))
    page.wait_for_timeout(300)
    assert len(sent) == len(set(sent)) == 11 and page.evaluate("window.heldWaits") == 10
    expect(page.locator("button[data-advance]")).to_have_count(1)


CASE_UNFINISHED = {
    "error": "JobCaseUnfinished",
    "paid_again": True,
    "detail": (
        "This job could not finish a case at this deployment's model account's rate limit: the "
        "provider turned a call away part-way through it. The case is not kept. Advanced again, "
        "the job decides that case again from its first call and pays for those calls again, so "
        "nothing advances it by itself. The job keeps the 7 of 12 cases it has decided. Advance "
        "it again once the account's limit allows, or raise the limit."
    ),
}


def test_evaluate_pressed_again_after_a_job_s_refusal_goes_on_with_that_job(site: Site) -> None:
    """Re-check 5's reproduction, kept (R5-5). The Agents view's "Evaluate" dialog is where a
    person who added an agent is sent to evaluate it. It made a new job each time its button was
    pressed: after a refusal the job says to advance from ("the job keeps the 7 of 12 cases it
    has decided ... advance it again once the account's limit allows"), pressing the dialog's
    one action started another job from its first case, every case the first had kept was
    decided and paid for again, and the first job was left running with nothing in the view to
    advance it. The dialog keeps the job it made: its action reads as what it does, and
    advances that job."""
    roles = ["agent_author", "viewer"]  # an author who reads the Agents view
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=roles)
    )
    digest = copy(page)
    made: list[str] = []  # each job the console made
    advanced: list[str] = []  # each advance it sent, by the job's id
    held: list[Any] = []  # the second advance, until the test has read the button meanwhile

    def a_job_made(route: Any) -> None:
        if route.request.method == "POST":
            made.append(route.request.url)
        route.continue_()

    def refused_once(route: Any) -> None:
        advanced.append(route.request.url.split("/jobs/")[1].split("/")[0])
        if len(advanced) == 2:
            held.append(route)
        elif len(advanced) > 2:
            route.continue_()
        else:
            headers = {"content-type": "application/json", "cache-control": "no-store"}
            headers["Mendari-Job-Step"] = "settled"
            route.fulfill(status=429, headers=headers, body=json.dumps(CASE_UNFINISHED))

    page.route("**/api/store/jobs", a_job_made)
    page.route("**/api/store/jobs/*/advance", refused_once)
    page.goto("about:blank")
    page.goto("/#agents")
    expect(page.locator("#agents-body")).not_to_have_attribute("aria-busy", "true")
    card = page.locator(f'article[data-waiting="{digest}"]')
    card.get_by_role("button", name="Evaluate…").click()
    asked = dialog(page)
    asked.get_by_label("Dataset").select_option("test")
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    # The job's refusal, in the server's words, and the dialog still open on it.
    expect(asked.locator(".error")).to_contain_text("The job keeps the 7 of 12 cases")
    assert len(made) == 1 and len(advanced) == 1
    # Its one action says what it does now, on the dataset the job was made for.
    again = asked.get_by_role("button", name="Advance again", exact=True)
    expect(again).to_be_visible()
    expect(asked.get_by_role("button", name="Evaluate", exact=True)).to_have_count(0)
    expect(asked.get_by_label("Dataset")).to_be_disabled()
    again.click()
    # While it advances the job, the action says so in its own name, not in its first one.
    expect(asked.get_by_role("button", name="Advance again…", exact=True)).to_be_disabled()
    for _ in range(200):
        if held:
            break
        page.wait_for_timeout(25)
    held.pop().continue_()
    expect(page.locator("#toast")).to_contain_text("Evaluated: its report is kept", timeout=120_000)
    expect(dialog(page)).to_have_count(0)
    assert len(made) == 1, "pressed again, the dialog made a second job, which starts over"
    assert len(set(advanced)) == 1 and len(advanced) >= 2  # the one job, advanced again


def test_a_job_that_ended_failed_leaves_the_evaluate_dialog_to_start_another(site: Site) -> None:
    """The other end of R5-5. A job that ended failed is over, and nothing advances it: the
    dialog says why, its action reads "Evaluate" again, on a dataset that can be chosen again,
    and pressed, it makes a new job, which runs to its report."""
    roles = ["agent_author", "viewer"]
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=roles)
    )
    digest = copy(page)
    made: list[str] = []  # each job the console made
    advanced: list[str] = []  # each advance it sent, by the job's id

    def a_job_made(route: Any) -> None:
        if route.request.method == "POST":
            made.append(route.request.url)
        route.continue_()

    def failed_at_first(route: Any) -> None:
        job = route.request.url.split("/jobs/")[1].split("/")[0]
        advanced.append(job)
        if len(advanced) > 1:
            route.continue_()
            return
        ended = {"id": job, "state": "failed", "done": 0, "total": 12}
        ended["error"] = "its agent is no longer in the store"
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        route.fulfill(status=200, headers=headers, body=json.dumps(ended))

    page.route("**/api/store/jobs", a_job_made)
    page.route("**/api/store/jobs/*/advance", failed_at_first)
    page.goto("about:blank")
    page.goto("/#agents")
    expect(page.locator("#agents-body")).not_to_have_attribute("aria-busy", "true")
    card = page.locator(f'article[data-waiting="{digest}"]')
    card.get_by_role("button", name="Evaluate…").click()
    asked = dialog(page)
    asked.get_by_label("Dataset").select_option("test")
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    expect(asked.locator(".error")).to_contain_text(
        "The evaluation stopped: its agent is no longer in the store."
    )
    assert len(made) == 1 and len(advanced) == 1
    # The job is over: the action is to evaluate again, and the dataset can be chosen again.
    again = asked.get_by_role("button", name="Evaluate", exact=True)
    expect(again).to_be_visible()
    expect(asked.get_by_role("button", name="Advance again", exact=True)).to_have_count(0)
    expect(asked.get_by_label("Dataset")).to_be_enabled()
    again.click()
    expect(page.locator("#toast")).to_contain_text("Evaluated: its report is kept", timeout=120_000)
    expect(dialog(page)).to_have_count(0)
    assert len(made) == 2, "a job that had ended was advanced again, where a new one was due"
    assert len(set(advanced)) == 2  # the job that ended, and the new one


def test_the_evaluate_dialog_says_how_far_the_job_is_while_it_waits(site: Site) -> None:
    """A slice that kept cases and then met the limit: the dialog waits the seconds it is told,
    saying how far the job is now (what that slice kept), then advances the same job to its
    report."""
    roles = ["agent_author", "viewer"]
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=roles)
    )
    digest = copy(page)
    sent: list[float] = []

    def kept_then_waiting(route: Any) -> None:
        sent.append(time.monotonic())
        if len(sent) > 1:
            route.continue_()
            return
        job = route.request.url.split("/jobs/")[1].split("/")[0]
        body = {"id": job, "state": "running", "done": 3, "total": 12, "retry_after": 2}
        body["detail"] = "This job is waiting: it keeps the 3 of 12 cases it has decided."
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        route.fulfill(status=200, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", kept_then_waiting)
    page.goto("about:blank")
    page.goto("/#agents")
    expect(page.locator("#agents-body")).not_to_have_attribute("aria-busy", "true")
    page.locator(f'article[data-waiting="{digest}"]').get_by_role(
        "button", name="Evaluate…"
    ).click()
    asked = dialog(page)
    asked.get_by_label("Dataset").select_option("test")
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    expect(asked.locator("[data-progress]")).to_have_text(
        "3 of 12 cases decided. Waiting 2 s for the model account's rate limit"
        ", while this dialog is open. Cancel stops asking; the job keeps what it decided."
    )
    expect(page.locator("#toast")).to_contain_text("Evaluated: its report is kept", timeout=120_000)
    assert len(sent) >= 2 and sent[1] - sent[0] >= 2  # waited, then advanced again


# -- a job's slice another call holds (re-check 6, R6-1) -----------------------------------------

# What the server says to wait while another call holds a job's slice (`HELD_RETRY_S`), and how
# many such waits in a row the console makes before it gives the job back to the person: as
# long as the claim it found still runs at the most: a claim is never renewed, and covers its
# slice's own time (`SLICE_REQUEST_S`, the longest one call can hold a slice).
HELD_S = 15
HELD_WAITS = math.ceil(SLICE_REQUEST_S / HELD_S)
HELD_WORDS = "Another call holds this job's slice, so this one did nothing"


def claimed_by_another_call(site: Site, job_id: str, seconds: float = 120) -> None:
    """The job's slice, claimed as a call under way claims it (`JobStore.advance`): its claim on
    the job's row, ending `seconds` from now."""
    until = (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()
    with site.store._db.session(exclusive=True) as db:
        db.all(
            "UPDATE store_jobs SET state = 'running', claim = 'another-call', claimed_until = ? "
            "WHERE id = ?",
            (until, job_id),
        )


def claim_given_back(site: Site, job_id: str) -> None:
    """That call's slice has ended: its claim is given back."""
    with site.store._db.session(exclusive=True) as db:
        db.all("UPDATE store_jobs SET claim = NULL, claimed_until = NULL WHERE id = ?", (job_id,))


def job_row(site: Site, job_id: str) -> dict[str, Any]:
    with site.store._db.session(exclusive=False) as db:
        found = db.one("SELECT state, done, total FROM store_jobs WHERE id = ?", (job_id,))
    assert found is not None
    return dict(found)


def evaluate_dialog(site: Site) -> tuple[Page, Locator]:
    """An author's Agents view with the "Evaluate" dialog open on a copy they made, its dataset
    chosen and nothing pressed yet."""
    roles = ["agent_author", "viewer"]  # an author who reads the Agents view
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=roles)
    )
    digest = copy(page)
    page.goto("about:blank")
    page.goto("/#agents")
    expect(page.locator("#agents-body")).not_to_have_attribute("aria-busy", "true")
    page.locator(f'article[data-waiting="{digest}"]').get_by_role(
        "button", name="Evaluate…"
    ).click()
    asked = dialog(page)
    asked.get_by_label("Dataset").select_option("test")
    return page, asked


def jobs_made(page: Page, then: Callable[[str], None] = lambda job_id: None) -> list[str]:
    """Each job the page makes, by its id; `then` runs once the server has made it and before
    the page has its answer."""
    made: list[str] = []

    def a_job_made(route: Any) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        answer = route.fetch()
        made.append(str(answer.json()["id"]))
        then(made[-1])
        route.fulfill(response=answer)

    page.route("**/api/store/jobs", a_job_made)
    return made


class Advances:
    """Every `advance` a page sends, with what the server answered each: its status and body.
    `before(nth)` runs before the nth reaches the server."""

    def __init__(self, page: Page, before: Callable[[int], None] = lambda nth: None) -> None:
        self.page, self.before = page, before
        self.jobs: list[str] = []
        self.answers: list[tuple[int, dict[str, Any]]] = []
        page.route("**/api/store/jobs/*/advance", self._seen)

    def _seen(self, route: Any) -> None:
        self.before(len(self.answers) + 1)
        answer = route.fetch()
        self.jobs.append(route.request.url.split("/jobs/")[1].split("/")[0])
        self.answers.append((answer.status, dict(answer.json())))
        route.fulfill(response=answer)

    def answered(self, count: int) -> None:
        """Wait until the page has sent `count` advances and each was answered."""
        for _ in range(1000):
            if len(self.answers) >= count:
                return
            self.page.wait_for_timeout(20)
        raise AssertionError(f"{len(self.answers)} advances were sent, not {count}")

    def held(self) -> list[tuple[int, object]]:
        """Each answer's status, and whether it said another call holds the slice."""
        return [(status, body.get("held")) for status, body in self.answers]


def paused(page: Page, seconds: int = HELD_S) -> None:
    """The page's clock, stopped: a wait it begins ends when the test moves the clock
    (`page.clock.run_for`), so what the console waits for costs the test no time, and nothing
    it does "at once" can hide behind a wait. The waits of `seconds` it begins are counted
    (`waits_begun`)."""
    page.clock.install()
    page.clock.pause_at(datetime.now() + timedelta(seconds=1))
    page.evaluate(
        """(held) => {
          const set = window.setTimeout;
          window.heldWaits = 0;
          window.setTimeout = (run, ms, ...more) => {
            if (ms === held * 1000) window.heldWaits += 1;
            return set(run, ms, ...more);
          };
        }""",
        seconds,
    )


def waits_begun(page: Page, count: int) -> None:
    """Wait until the page has begun its `count`-th wait of the seconds `paused` counts."""
    for _ in range(1000):
        if page.evaluate("window.heldWaits") >= count:
            return
        page.wait_for_timeout(20)
    raise AssertionError(f"the page began {page.evaluate('window.heldWaits')} waits, not {count}")


def test_the_evaluate_dialog_keeps_a_job_that_is_still_running_when_it_gives_it_up(
    site: Site,
) -> None:
    """Re-check 6's reproduction, kept (R6-1). Another call holds the slice of the job the
    dialog made: its own first advance whose answer never came, or the job's button under
    Results pressed in another window. Each advance was answered at once with the job as it is,
    the dialog sent the next at once, and after 2,000 of them it said "The evaluation stopped:
    running.", forgot the job and read "Evaluate" again: pressed, it made a second job, which
    paid for every case again.

    The dialog waits the seconds the server says before it asks again, for as long as one call
    can hold a slice. Then it gives the job back to the person, in the job's own words, and
    keeps it: its action stays "Advance again", and pressed once the slice is free, it advances
    that job to its report."""
    page, asked = evaluate_dialog(site)
    made = jobs_made(page, then=lambda job: claimed_by_another_call(site, job, SLICE_REQUEST_S))
    sent = Advances(page)
    paused(page)
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    sent.answered(1)
    total = job_row(site, made[0])["total"]
    waiting = (
        f"Another call is running this job: asking again in {HELD_S} s, while this dialog is "
        "open. Cancel stops asking; the job keeps what it decided."
    )
    expect(asked.locator("[data-progress]")).to_have_text(f"0 of {total} cases decided. {waiting}")
    waits_begun(page, 1)
    page.wait_for_timeout(300)  # long enough for a loop that did not wait to have asked again
    assert sent.held() == [(200, True)], "the next advance followed at once"
    for wait in range(1, HELD_WAITS + 1):
        waits_begun(page, wait)
        page.clock.run_for(HELD_S * 1000)
        sent.answered(wait + 1)
    # As long as a call can hold a slice, and the slice is still another's: the person's now.
    expect(asked.locator(".error")).to_contain_text(HELD_WORDS)
    expect(asked.locator(".error")).to_contain_text(f"The job keeps the 0 of {total} cases")
    assert sent.held() == [(200, True)] * (HELD_WAITS + 1) and len(made) == 1
    assert job_row(site, made[0])["state"] == "running"  # not over: its slice is under way
    again = asked.get_by_role("button", name="Advance again", exact=True)
    expect(again).to_be_enabled()
    expect(asked.get_by_role("button", name="Evaluate", exact=True)).to_have_count(0)
    expect(asked.get_by_label("Dataset")).to_be_disabled()
    # The other call's slice ends, and the person presses the dialog's one action.
    claim_given_back(site, made[0])
    again.click()
    expect(page.locator("#toast")).to_contain_text("Evaluated: its report is kept", timeout=120_000)
    expect(dialog(page)).to_have_count(0)
    assert len(made) == 1, "the dialog forgot a job still running and made a second"
    assert set(sent.jobs) == {made[0]} and job_row(site, made[0])["state"] == "done"


def test_the_evaluate_dialog_goes_on_with_its_job_once_the_other_call_s_slice_has_ended(
    site: Site,
) -> None:
    """The usual end: the other call's slice ends while the dialog waits, and the dialog's next
    advance takes the job on to its report, with nobody pressing anything."""
    page, asked = evaluate_dialog(site)
    made = jobs_made(page, then=lambda job: claimed_by_another_call(site, job))
    sent = Advances(page)
    paused(page)
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    waits_begun(page, 1)
    claim_given_back(site, made[0])
    page.clock.run_for(HELD_S * 1000)
    expect(page.locator("#toast")).to_contain_text("Evaluated: its report is kept", timeout=120_000)
    assert sent.held()[0] == (200, True) and len(made) == 1
    assert all(held is None for _, held in sent.held()[1:])  # asked again once, and it went on
    assert sent.answers[-1][1]["state"] == "done" and set(sent.jobs) == {made[0]}


def test_the_evaluate_dialog_keeps_a_job_its_two_thousand_advances_did_not_end(
    site: Site,
) -> None:
    """The other way the dialog's loop ends on a job that has not: its 2,000 advances are
    spent, each having decided cases. A job still running is not over, whatever ended the
    loop: the dialog says how far it is, keeps it, and its action advances it again."""
    page, asked = evaluate_dialog(site)
    made = jobs_made(page)
    advanced: list[str] = []
    real = [False]

    def a_case_more(route: Any) -> None:
        job = route.request.url.split("/jobs/")[1].split("/")[0]
        advanced.append(job)
        if real[0]:
            route.continue_()
            return
        body = {"id": job, "state": "running", "done": len(advanced), "total": 5000}
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        route.fulfill(status=200, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", a_case_more)
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    expect(asked.locator(".error")).to_have_text(
        "The evaluation is still running: 2000 of 5000 cases decided. Advance it again to go on.",
        timeout=300_000,
    )
    assert len(advanced) == 2000 and len(made) == 1
    again = asked.get_by_role("button", name="Advance again", exact=True)
    expect(again).to_be_enabled()
    expect(asked.get_by_role("button", name="Evaluate", exact=True)).to_have_count(0)
    expect(asked.get_by_label("Dataset")).to_be_disabled()
    real[0] = True  # from here the job's own advances: the one it made, to its report
    again.click()
    expect(page.locator("#toast")).to_contain_text("Evaluated: its report is kept", timeout=120_000)
    assert len(made) == 1 and set(advanced) == {made[0]}


def test_the_job_s_own_button_waits_a_held_slice_out_and_then_says_the_job_s_words(
    site: Site,
) -> None:
    """The job's own button under Results is the same loop (R6-1): it waits what the server
    says while another call holds the slice, says so, and after as long as a call can hold one
    shows the job's words and stops, the job and its button still there."""
    page = a_job_to_run(site)
    job = str(page.locator("button[data-advance]").get_attribute("data-advance"))
    claimed_by_another_call(site, job, SLICE_REQUEST_S)
    sent = Advances(page)
    paused(page)
    page.locator("button[data-advance]").click()
    expect(page.locator("#toast")).to_have_text(
        f"Another call is running this job: asking again in {HELD_S} s, while this view is open"
    )
    waits_begun(page, 1)
    page.wait_for_timeout(300)
    assert sent.held() == [(200, True)], "the next advance followed at once"
    for wait in range(1, HELD_WAITS + 1):
        waits_begun(page, wait)
        page.clock.run_for(HELD_S * 1000)
        sent.answered(wait + 1)
    expect(page.locator("#toast")).to_contain_text(HELD_WORDS)
    expect(page.locator("#toast")).to_have_class(re.compile(r"\berror\b"))
    assert sent.held() == [(200, True)] * (HELD_WAITS + 1)
    expect(page.locator("button[data-advance]")).to_have_count(1)  # still there, for a person
    assert job_row(site, job)["state"] == "running"


def test_a_longer_wait_for_a_held_slice_is_made_for_as_long_not_as_often(site: Site) -> None:
    """A deployment that admits fewer of the agent store's writes an hour names a longer wait
    (a minute, at 60 an hour). The console's bound is the time the claim it found still runs,
    not a number of asks: it gives the job back after five such waits, where twenty would hold
    the person's window for twenty minutes."""
    page = a_job_to_run(site)
    job = str(page.locator("button[data-advance]").get_attribute("data-advance"))
    sent: list[int] = []

    def held_a_minute(route: Any) -> None:
        sent.append(1)
        body = {"id": job, "state": "running", "done": 0, "total": 12, "held": True}
        body |= {"held_s": int(SLICE_REQUEST_S)}
        body |= {"retry_after": 60, "detail": f"{HELD_WORDS}. Advance it again in 60 s."}
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        route.fulfill(status=200, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", held_a_minute)
    paused(page, 60)
    page.locator("button[data-advance]").click()
    expect(page.locator("#toast")).to_have_text(
        "Another call is running this job: asking again in 60 s, while this view is open"
    )
    for wait in range(1, 6):  # five minutes: the first such wait past the claim's end
        waits_begun(page, wait)
        assert len(sent) == wait
        page.clock.run_for(60_000)
    expect(page.locator("#toast")).to_contain_text(HELD_WORDS)
    expect(page.locator("#toast")).to_have_class(re.compile(r"\berror\b"))
    page.wait_for_timeout(300)
    assert len(sent) == 6 and page.evaluate("window.heldWaits") == 5


def test_a_job_advanced_from_two_browsers_is_waited_for_by_the_one_without_its_slice(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real second caller (R6-1): two people, two browsers, one job. The first evaluates
    from the Agents view, and her advance has the job's slice, under way on the server. A
    colleague sees the job under Results, where every job of the organization is listed, and
    runs it. His advance is answered at once: another call holds the slice. His console says
    so and waits; hers ends in the job's report; his next advance, after the wait, finds the job
    done. One job, each case decided once, and no advance sent at once after one that did
    nothing."""
    under_way, ends = threading.Event(), threading.Event()
    slice_ = JobStore._slice

    def held_open(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        under_way.set()
        assert ends.wait(120), "the test never let the slice end"
        return slice_(self, *args, **kwargs)

    monkeypatch.setattr(JobStore, "_slice", held_open)
    first, asked = evaluate_dialog(site)
    made = jobs_made(first)
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    for _ in range(600):  # her advance has claimed the slice and is deciding its cases
        if under_way.is_set():
            break
        first.wait_for_timeout(50)
    assert under_way.is_set() and len(made) == 1
    colleague = person(site, sub="bo", email="bo@example.org", org=CLINIC_B, roles=["agent_author"])
    second = site.window(colleague)
    store_tab(second, "results")
    sent = Advances(second)
    paused(second)
    second.locator(f'button[data-advance="{made[0]}"]').click()
    expect(second.locator("#toast")).to_have_text(
        f"Another call is running this job: asking again in {HELD_S} s, while this view is open"
    )
    waits_begun(second, 1)
    second.wait_for_timeout(300)
    assert sent.held() == [(200, True)], "the next advance followed at once"
    assert job_row(site, made[0])["done"] == 0  # and nothing of it was decided twice
    ends.set()
    expect(first.locator("#toast")).to_contain_text(
        "Evaluated: its report is kept", timeout=120_000
    )
    second.clock.run_for(HELD_S * 1000)
    expect(second.locator("#toast")).to_have_text("Job done: its report is kept")
    assert len(sent.answers) == 2 and sent.answers[1][1]["state"] == "done"
    assert len(made) == 1 and set(sent.jobs) == {made[0]}
    with site.store._db.session(exclusive=False) as db:
        assert db.one("SELECT COUNT(*) AS n FROM eval_reports")["n"] == 1


# -- the console asks for a job only while the person is still there (re-check 7, n3) ---------

# The waits a job's button and the Evaluate dialog make between two advances: another call's
# claim on the job's slice (the server's `held`), and the model account's rate limit
# (`JobWaiting`, a `429` with the provider's time).
WAITS = ["a held slice", "the account's limit"]


def waiting_once(page: Page, wait: str) -> list[int]:
    """The page's first advance is answered with `wait`, as the server answers it; every later
    one reaches the server. The list gets one entry for each advance the page sends."""
    sent: list[int] = []

    def answer(route: Any) -> None:
        sent.append(1)
        if len(sent) > 1:
            route.continue_()
            return
        job = route.request.url.split("/jobs/")[1].split("/")[0]
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        if wait == "a held slice":
            body = {"id": job, "state": "running", "done": 0, "total": 12, "held": True}
            body |= {"held_s": int(SLICE_REQUEST_S), "retry_after": HELD_S, "detail": HELD_WORDS}
            route.fulfill(status=200, headers=headers, body=json.dumps(body))
            return
        body = {"error": "JobWaiting", "detail": "This job is waiting.", "retry_after": HELD_S}
        headers["Mendari-Job-Step"] = "settled"
        headers["retry-after"] = str(HELD_S)
        route.fulfill(status=429, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", answer)
    return sent


@pytest.mark.parametrize("wait", WAITS)
def test_leaving_the_results_view_while_its_job_waits_stops_the_job_s_button(
    site: Site, wait: str
) -> None:
    """Re-check 7's n3, kept: the job's own button went on after its view was left, while it
    waited, and ran the job with nobody on the view (its check of the view was made between
    advances only). The console asks for a job only while the person is still there: the
    button while its view is shown. The person presses it, the console says it waits, the
    person goes to the Agents view, and the wait passes: nothing more is asked, and the job
    keeps what it had, its button there to advance it again. The person comes back to the view
    in the same page, where the console still holds what it ran (fix 11, N8-1: a job being run
    is shown running on every paint until its run ends): the run has ended, so the button is
    free, and pressing it takes the job on from what it kept."""
    roles = ["agent_author", "viewer"]  # an author who reads the Agents view too
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=roles)
    )
    digest = copy(page)
    store_tab(page, "results")
    page.get_by_label("Version").select_option(digest)
    page.get_by_label("Dataset").select_option("name:test")
    page.get_by_role("button", name="Make the job").click()
    expect(page.locator("button[data-advance]")).to_have_count(1)
    job = str(page.locator("button[data-advance]").get_attribute("data-advance"))
    sent = waiting_once(page, wait)
    paused(page)
    page.locator("button[data-advance]").click()
    said = {
        "a held slice": f"Another call is running this job: asking again in {HELD_S} s",
        "the account's limit": f"Waiting {HELD_S} s for the model account's rate limit",
    }[wait]
    expect(page.locator("#toast")).to_contain_text(f"{said}")
    expect(page.locator("#toast")).to_contain_text("while this view is open")
    waits_begun(page, 1)
    page.locator('.nav a[data-view="agents"]').click()
    expect(page.locator("main h1")).not_to_have_text("Agent store")
    for _ in range(4):
        page.clock.run_for(HELD_S * 1000)
        page.wait_for_timeout(200)
    assert len(sent) == 1, "the job's button went on asking with nobody on its view"
    assert (job_row(site, job)["state"], job_row(site, job)["done"]) == ("queued", 0)
    page.locator('.nav a[data-view="store"]').click()  # back, in the same page: no reload
    page.locator('.tabs a[data-tab="results"]').click()
    expect(page.locator('.tabs a[data-tab="results"]')).to_have_attribute("aria-current", "page")
    expect(page.locator("#store-body")).not_to_have_attribute("aria-busy", "true")
    again = page.locator(f'button[data-advance="{job}"]')
    expect(again).to_have_text("Run")  # its run ended when the view was left: nothing runs it
    expect(again).to_be_enabled()
    again.click()  # advanced again from there
    expect(page.locator('[data-table="store-jobs"]')).to_contain_text("done", timeout=60_000)
    assert job_row(site, job)["state"] == "done" and len(sent) > 1


@pytest.mark.parametrize("wait", WAITS)
def test_a_repaint_of_the_results_view_while_its_job_waits_keeps_the_job_s_button_asking(
    site: Site, wait: str
) -> None:
    """Re-check 8's N8-1, kept: the job's own button stopped asking when its own view was painted
    again with the person still on it (choosing another agent in the header paints the current
    view again), its check of the view being the element of the paint that showed it. It asks
    while its view is shown, the Agent store's Results tab, as the route says; and the job it
    runs is shown running where the view is painted again, its button busy, so that no second
    loop starts beside the first. After the wait, the console asks again."""
    roles = ["agent_author", "viewer"]
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=roles)
    )
    digest = copy(page)
    store_tab(page, "results")
    page.get_by_label("Version").select_option(digest)
    page.get_by_label("Dataset").select_option("name:test")
    page.get_by_role("button", name="Make the job").click()
    expect(page.locator("button[data-advance]")).to_have_count(1)
    job = str(page.locator("button[data-advance]").get_attribute("data-advance"))
    sent = waiting_once(page, wait)
    paused(page)
    page.locator("button[data-advance]").click()
    expect(page.locator("#toast")).to_contain_text("while this view is open")
    waits_begun(page, 1)
    picker = page.locator("#agent-select")
    values = picker.locator("option").evaluate_all("options => options.map((o) => o.value)")
    other = next(value for value in values if value and value != picker.input_value())
    before = page.locator("#store-body").element_handle()
    picker.select_option(other)
    for _ in range(500):  # until the view has been painted again: its old body out of the page
        if not before.evaluate("element => element.isConnected"):
            break
        page.wait_for_timeout(20)
    assert not before.evaluate("element => element.isConnected"), "not painted again"
    expect(page.locator("#store-body")).not_to_have_attribute("aria-busy", "true")
    expect(page.locator('.tabs a[data-tab="results"]')).to_have_attribute("aria-current", "page")
    # The job is shown running in the new paint: its button busy, and pressing it starts nothing.
    shown = page.locator(f'button[data-advance="{job}"]')
    expect(shown).to_have_attribute("aria-busy", "true")
    expect(shown).to_be_disabled()
    page.clock.run_for(HELD_S * 1000)
    for _ in range(500):
        if len(sent) > 1:
            break
        page.wait_for_timeout(20)
    assert len(sent) > 1, "the job's button stopped asking with the person still on its view"
    expect(page.locator('[data-table="store-jobs"]')).to_contain_text("done", timeout=60_000)
    assert job_row(site, job)["state"] == "done"
    expect(page.locator(f'button[data-advance="{job}"]')).to_have_count(0)


@pytest.mark.parametrize("wait", WAITS)
@pytest.mark.parametrize("closed_by", ["Cancel", "Escape", "leaving the view"])
def test_closing_the_evaluate_dialog_while_its_job_waits_cancels_the_waits(
    site: Site, wait: str, closed_by: str
) -> None:
    """The Evaluate dialog asks for its job while it is open, and closing it while the job
    waits is how its waits are cancelled (re-check 7, n3). While an advance is under way it
    cannot be closed (its answer is to come); while it waits it can: by Cancel or Escape, and
    then nothing more is asked. The job keeps what it had, and is listed under Results with its
    own button."""
    page, asked = evaluate_dialog(site)
    made = jobs_made(page)
    sent = waiting_once(page, wait)
    paused(page)
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    said = {
        "a held slice": f"Another call is running this job: asking again in {HELD_S} s",
        "the account's limit": f"Waiting {HELD_S} s for the model account's rate limit",
    }[wait]
    expect(asked.locator("[data-progress]")).to_contain_text(said)
    expect(asked.locator("[data-progress]")).to_contain_text("Cancel stops asking")
    waits_begun(page, 1)
    cancel = asked.get_by_role("button", name="Cancel", exact=True)
    expect(cancel).to_be_enabled()  # waiting, nothing under way: it may be closed
    if closed_by == "Cancel":
        cancel.click()
    elif closed_by == "Escape":
        page.keyboard.press("Escape")
    else:  # the Agent store, with the dialog open: the view's leaving closes what is not busy
        page.evaluate("location.hash = '#store/results'")
        expect(page.locator("main h1")).to_have_text("Agent store")
    expect(dialog(page)).to_have_count(0)
    for _ in range(4):
        page.clock.run_for(HELD_S * 1000)
        page.wait_for_timeout(200)
    assert len(sent) == 1 and len(made) == 1, "the dialog went on asking once it was closed"
    assert (job_row(site, made[0])["state"], job_row(site, made[0])["done"]) == ("queued", 0)
    store_tab(page, "results")
    expect(page.locator(f'button[data-advance="{made[0]}"]')).to_have_count(1)


def test_the_console_waits_for_the_claim_it_found_and_not_for_the_next_one(site: Site) -> None:
    """The console waits for the slice until the claim it first found has ended (`held_s`): a
    claim covers its slice's whole time, so the slice is free by then. Held still after that, it
    is another call's next slice (a colleague's console advancing the job slice after slice), and
    the person has the job back in its words; following each new claim instead, the console
    would wait for as long as the colleague goes on (R7-1)."""
    page = a_job_to_run(site)
    job = str(page.locator("button[data-advance]").get_attribute("data-advance"))
    sent: list[int] = []

    def claims(route: Any) -> None:
        sent.append(1)
        held_s = 20 if len(sent) == 1 else int(SLICE_REQUEST_S)  # then a new slice's claim
        body = {"id": job, "state": "running", "done": len(sent), "total": 300, "held": True}
        body |= {"held_s": held_s, "retry_after": HELD_S, "detail": HELD_WORDS}
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        route.fulfill(status=200, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", claims)
    paused(page)
    page.locator("button[data-advance]").click()
    for wait in range(1, 3):  # 30 s: past the end of the claim it found, 20 s
        waits_begun(page, wait)
        page.clock.run_for(HELD_S * 1000)
    expect(page.locator("#toast")).to_contain_text(HELD_WORDS)
    expect(page.locator("#toast")).to_have_class(re.compile(r"\berror\b"))
    page.wait_for_timeout(300)
    assert len(sent) == 3 and page.evaluate("window.heldWaits") == 2


@pytest.mark.parametrize("by", ["the job's own button", "the Evaluate dialog"])
def test_a_slice_that_had_not_the_time_for_a_case_is_waited_out_in_its_own_words(
    site: Site, by: str
) -> None:
    """A slice whose first reads left it no time for one case starts none and says so beside the
    job's progress, with the seconds to wait (`short_s`, `retry_after`): the console says it in
    those words, not the rate limit's, waits them out, and advances the job again (re-check 7,
    R7-1)."""
    if by == "the Evaluate dialog":
        page, asked = evaluate_dialog(site)
    else:
        page = a_job_to_run(site)
    sent: list[int] = []

    def short_once(route: Any) -> None:
        sent.append(1)
        if len(sent) > 1:
            route.continue_()
            return
        job = route.request.url.split("/jobs/")[1].split("/")[0]
        body = {"id": job, "state": "running", "done": 0, "total": 12, "short_s": 129}
        body |= {
            "retry_after": HELD_S,
            "detail": "This call took the job's slice and started no case.",
        }
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        route.fulfill(status=200, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", short_once)
    paused(page)
    said = f"The job's slice had not the time for a case: asking again in {HELD_S} s"
    if by == "the Evaluate dialog":
        asked.get_by_role("button", name="Evaluate", exact=True).click()
        expect(asked.locator("[data-progress]")).to_contain_text(said)
    else:
        page.locator("button[data-advance]").click()
        expect(page.locator("#toast")).to_contain_text(said)
    waits_begun(page, 1)
    page.wait_for_timeout(300)
    assert len(sent) == 1, "the next advance followed at once"
    page.clock.run_for(HELD_S * 1000)
    page.clock.resume()
    done = "Evaluated: its report is kept" if by == "the Evaluate dialog" else "Job done"
    expect(page.locator("#toast")).to_contain_text(done, timeout=120_000)
    assert len(sent) > 1


@pytest.mark.parametrize("after", ["its first advance", "a wait"])
def test_the_evaluate_dialog_is_not_closed_while_its_advance_is_under_way(
    site: Site, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    """The other half of the dialog's rule: while an advance is under way on the server, its
    answer is to come, and the dialog keeps Cancel off and stays open, as every action dialog
    does while its request runs (`data-busy`): its first advance, and one that follows a wait,
    once the wait has ended (the dialog may be closed during the wait, and not after it)."""
    under_way, ends = threading.Event(), threading.Event()
    slice_ = JobStore._slice

    def held_open(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        under_way.set()
        assert ends.wait(120), "the test never let the slice end"
        return slice_(self, *args, **kwargs)

    monkeypatch.setattr(JobStore, "_slice", held_open)
    page, asked = evaluate_dialog(site)
    if after == "a wait":
        waiting_once(page, "a held slice")
        paused(page)
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    if after == "a wait":
        waits_begun(page, 1)
        page.clock.run_for(HELD_S * 1000)  # the wait ends: the next advance goes to the server
    for _ in range(600):
        if under_way.is_set():
            break
        page.wait_for_timeout(50)
    try:
        assert under_way.is_set()
        expect(asked.get_by_role("button", name="Cancel", exact=True)).to_be_disabled()
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        expect(dialog(page)).to_have_count(1)
    finally:
        ends.set()
    expect(page.locator("#toast")).to_contain_text("Evaluated: its report is kept", timeout=120_000)


@pytest.mark.parametrize("by", ["the job's own button", "the Evaluate dialog"])
def test_an_advance_that_left_the_job_as_it_was_and_said_nothing_is_not_followed_at_once(
    site: Site, by: str
) -> None:
    """The console's own rule, whatever the server says: an advance answered with the job as
    it was (no case more, and no word of a wait) is not followed at once by another. Here the
    answers say nothing, as a server before this one answered a held slice. The dialog knows
    the job it made, so its first advance is compared with it; the job's button has nothing to
    compare its first answer with, and its second leaves the job as it was."""
    if by == "the Evaluate dialog":
        page, asked = evaluate_dialog(site)
        unanswered = 1
    else:
        page = a_job_to_run(site)
        unanswered = 2
    sent: list[float] = []

    def as_it_was(route: Any) -> None:
        sent.append(time.monotonic())
        if len(sent) > unanswered:
            route.continue_()
            return
        job = route.request.url.split("/jobs/")[1].split("/")[0]
        body = {"id": job, "state": "running", "done": 0, "total": 12}
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        route.fulfill(status=200, headers=headers, body=json.dumps(body))

    page.route("**/api/store/jobs/*/advance", as_it_was)
    paused(page)
    if by == "the Evaluate dialog":
        asked.get_by_role("button", name="Evaluate", exact=True).click()
    else:
        page.locator("button[data-advance]").click()
    waits_begun(page, 1)
    page.wait_for_timeout(300)
    assert len(sent) == unanswered, "an advance followed at once one that left the job as it was"
    page.clock.run_for(HELD_S * 1000)
    done = "Evaluated: its report is kept" if by == "the Evaluate dialog" else "Job done"
    expect(page.locator("#toast")).to_contain_text(done, timeout=120_000)
    assert len(sent) > unanswered


@pytest.fixture
def limited_site(
    browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Site]:
    """The same site with the rate limits as a deployment with sign-in has them by default
    (`store`: 240 an hour, 60 at once)."""
    memberships(monkeypatch)
    monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on")
    with running(browser, tmp_path / "a.db") as here:
        yield here


def store_writes_in_use(site: Site, now_ms: int) -> float:
    """How many of the agent store's writes the author's bucket has in use at `now_ms`, as the
    limiter counts them (GCRA: how far ahead of now the bucket runs, in requests)."""
    with site.store._db.session(exclusive=False) as db:
        rows = db.all("SELECT tat FROM rate_limits WHERE bucket LIKE ?", ("store|%",))
    assert len(rows) == 1, "one person's bucket"
    return max(0, int(rows[0]["tat"]) - now_ms) / limits.DEFAULT_RATES["store"].interval_ms


def test_the_console_waits_a_held_slice_out_within_the_store_s_rate_limit(
    limited_site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-check 6's second reproduction, kept, with the limit on (R6-1). The dialog sent 59
    advances in 0.7 s, each answered at once, and was then refused by the limiter: the person's
    whole allowance of the agent store's writes, spent on a slice that would have ended by
    itself, and every such write refused from then on but one each 15 s.

    The slice is held here for the longest one call can hold it (`SLICE_REQUEST_S`), the
    limiter's clock moving with the page's. The dialog asks every 15 s, the time the limit takes
    to give one write back: no advance is refused, and after each the person has one write in
    use, the advance just sent. When the dialog gives the job back, the allowance is as it was."""
    site = limited_site
    now = [int(time.time() * 1000)]  # the limiter's clock: moved with the page's, below
    monkeypatch.setattr(limits, "_now_ms", lambda: now[0])
    page, asked = evaluate_dialog(site)
    made = jobs_made(page, then=lambda job: claimed_by_another_call(site, job, SLICE_REQUEST_S))

    def an_hour_on(nth: int) -> None:
        if nth == 1:  # whatever the copy and the job's making spent has been given back
            now[0] += 3_600_000

    sent = Advances(page, before=an_hour_on)
    paused(page)
    asked.get_by_role("button", name="Evaluate", exact=True).click()
    sent.answered(1)
    in_use = [store_writes_in_use(site, now[0])]
    for wait in range(1, HELD_WAITS + 1):
        waits_begun(page, wait)
        now[0] += HELD_S * 1000
        page.clock.run_for(HELD_S * 1000)
        sent.answered(wait + 1)
        in_use.append(store_writes_in_use(site, now[0]))
    expect(asked.locator(".error")).to_contain_text(HELD_WORDS)
    assert HELD_WAITS * HELD_S >= SLICE_REQUEST_S  # as long as one call can hold a slice
    assert sent.held() == [(200, True)] * (HELD_WAITS + 1), "an advance was refused, or went on"
    assert in_use == [1] * (HELD_WAITS + 1), "the waits spent the person's allowance"
    assert len(made) == 1
    expect(asked.get_by_role("button", name="Advance again", exact=True)).to_be_enabled()


def test_the_author_sees_no_promote_control_and_why(site: Site) -> None:
    both = person(
        site,
        sub="dual",
        email="dual@example.org",
        org=CLINIC_B,
        roles=["governance", "agent_author"],
    )
    page = site.window(both)
    digest = copy(page)
    run_job(page, version=digest)
    store_tab(page, "promote")
    expect(page.locator(f'form[data-promote="{digest}"]')).to_have_count(0)
    expect(page.locator("#store-body")).to_contain_text("someone else signs it off")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_store_passes_axe(site: Site, scheme: str) -> None:
    both = person(
        site,
        sub="dual",
        email="dual@example.org",
        org=CLINIC_B,
        roles=["governance", "agent_author"],
    )
    page = site.window(both, bypass_csp=True, color_scheme=scheme)  # axe is injected
    found = {}
    digest = copy(page)
    found["a version"] = violations(page)
    page.get_by_role("button", name="Run the tests").click()
    expect(page.locator("#tests-result")).to_contain_text("passed", timeout=20_000)
    found["its tests"] = violations(page)
    run_job(page, version=digest)
    run_job(page, agent=TRIAGE)
    found["results"] = violations(page)
    compare(page)
    expect(page.locator("#compare-result")).to_contain_text("cases paired")
    found["a comparison"] = violations(page)
    store_tab(page, "promote")
    found["promote"] = violations(page)
    store_tab(page, "agents")
    found["agents"] = violations(page)
    assert found == {view: [] for view in found}


def _signed(site: Site, tmp_path: Path, extra_case: dict[str, object]) -> bytes:
    """A signed archive of the triage agent in clinic-b's namespace with one more test case, and
    clinic-b's author key registered by its administrator."""
    private, public = archive.generate_key()
    admin = person(site, sub="lead-b", email="lead-b@example.org", org=CLINIC_B, roles=["admin"])
    with httpx.Client(base_url=site.base, headers={**admin, **OWN}) as client:
        assert (
            client.post("/api/store/keys", json={"public_pem": public.decode()}).status_code == 201
        )
    root = tmp_path / "agent"
    shutil.copytree(TRIAGE_DIR, root)
    manifest = yaml.safe_load((root / "agent.yaml").read_text())
    manifest["id"] = f"{CLINIC_B}/uploaded"
    (root / "agent.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    cases = root / "tests" / "cases.yaml"
    case = {"name": "planted", "input": extra_case, "expect": {"not_outcome": "BLOCK"}}
    cases.write_text(cases.read_text() + "\n" + yaml.safe_dump([case], sort_keys=False))
    return archive.build(load_agent(root), archive.load_private_key(private))


def _upload(page: Page, tmp_path: Path, data: bytes) -> None:
    store_tab(page, "agents")
    path = tmp_path / f"upload{archive.EXTENSION}"  # named as `mendari archive build` names one
    path.write_bytes(data)
    page.get_by_label("Archive").set_input_files(str(path))
    page.get_by_role("button", name="Upload", exact=True).click()
    expect(page.locator("#upload-result")).not_to_be_empty(timeout=20_000)


def test_a_refused_upload_shows_kinds_and_places_and_no_value(site: Site, tmp_path: Path) -> None:
    data = _signed(site, tmp_path, {"message": {"body": f"call me at {SECRET_PHONE}"}})
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=["agent_author"])
    )
    _upload(page, tmp_path, data)
    result = page.locator("#upload-result")
    expect(result).to_contain_text("Refused")
    expect(result).to_contain_text("phone")
    expect(result).to_contain_text("tests/cases.yaml")
    assert SECRET_PHONE not in page.content()


def test_the_agents_tab_names_how_an_archive_is_built(site: Site) -> None:
    """The Agents tab (`#store/agents`) names the command that builds an archive, and offers an
    archive by the extension it is written with."""
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=["agent_author"])
    )
    page.goto("about:blank")
    page.goto("/#store/agents")
    expect(page.locator("main h1")).to_have_text("Agent store")
    expect(page.locator('.tabs a[data-tab="agents"]')).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("heading", name="Copy an agent")).to_be_visible()
    expect(page.locator("#upload-form")).to_contain_text("Built with mendari archive build")
    # The file chooser offers an archive by the extension it is written with
    # (`hub/archive.py` `EXTENSION`).
    offered = f"{archive.EXTENSION},application/gzip"
    expect(page.locator("#upload-file")).to_have_attribute("accept", offered)


def test_a_comparison_on_too_few_cases_says_insufficient_evidence(site: Site) -> None:
    page = site.window(
        person(site, sub="aria", email="aria@example.org", org=CLINIC_B, roles=["agent_author"])
    )
    digest = copy(page)
    run_job(page, version=digest)
    run_job(page, agent=TRIAGE)
    compare(page)
    expect(page.locator("#compare-result")).to_contain_text("Insufficient evidence")


def test_without_the_store_the_view_is_not_there(
    browser: Browser, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memberships(monkeypatch)
    monkeypatch.delenv("MENDARI_AGENT_STORE", raising=False)
    with running(browser, tmp_path / "b.db") as here:
        page = here.window(
            person(here, sub="lea", email="lea@example.org", org=CLINIC_A, roles=["admin"])
        )
        page.goto("/#store")
        expect(page.locator('.nav a[data-view="store"]')).to_be_hidden()
        expect(page.locator("main h1")).not_to_have_text("Agent store")
        author = here.window(
            person(here, sub="pia", email="pia@example.org", org=CLINIC_A, roles=["agent_author"])
        )
        author.goto("/#store")
        expect(author.locator("main h1")).to_have_text("Nothing to do here yet")
