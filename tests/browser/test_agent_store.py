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
import re
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from playwright.sync_api import Browser, Page, expect

from mendari.core.agent import load_agent
from mendari.core.registry import resolve_agent
from mendari.hub import archive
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
    model account's rate limit: `429` (its `Retry-After` the body's `retry_after`, when it has
    one), or `200` for a slice that kept cases and says the seconds beside its progress. Every
    later one reaches the server. The list gets the time of each `advance` the console sent."""
    sent: list[float] = []

    def answer(route: Any) -> None:
        sent.append(time.monotonic())
        if len(sent) > 1:
            route.continue_()
            return
        headers = {"content-type": "application/json", "cache-control": "no-store"}
        if status == 429 and "retry_after" in body:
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
    ],
    ids=["a case it paid for", "an hour's wait", "an hour's wait after cases kept"],
)
def test_a_job_s_refusal_that_is_a_person_s_to_decide_is_not_advanced_past(
    site: Site, status: int, refusal: dict[str, object] | None
) -> None:
    """Nothing advances the job again by itself: the console shows the server's words and stops,
    the job still to run when someone decides to."""
    page = a_job_to_run(site)
    refusal = refusal or kept_and_waiting(page, 3600)
    sent = refusing_the_first_advance(page, refusal, status=status)
    page.locator("button[data-advance]").click()
    expect(page.locator("#toast")).to_contain_text(str(refusal["detail"]))
    expect(page.locator("#toast")).to_have_class(re.compile(r"\berror\b"))
    page.wait_for_timeout(1500)  # long enough for a loop that went on to have asked again
    assert len(sent) == 1
    expect(page.locator("button[data-advance]")).to_have_count(1)  # still there, for a person


CASE_UNFINISHED = {
    "error": "JobCaseUnfinished",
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
        "3 of 12 cases decided. Waiting 2 s for the model account's rate limit…"
    )
    expect(page.locator("#toast")).to_contain_text("Evaluated: its report is kept", timeout=120_000)
    assert len(sent) >= 2 and sent[1] - sent[0] >= 2  # waited, then advanced again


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
