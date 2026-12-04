# SPDX-License-Identifier: Apache-2.0
"""A slice never throws away a case it decided whole, in the console (re-check 8, R8-2): the rule
of `tests/test_slice_ends.py`, every way a slice can end early, through a real server in a real
browser.

The person presses the job's own button once. The server ends the job's first slice the way the
case says (the same set-up as the route's test, in the server's own process), and the console
does with that answer what it does with any: a `503` with a `Retry-After` it sends again by
itself, a wait the server names it waits out and goes on, and every other refusal it shows in
the server's own words and stops. The rule holds there only if the server's answer says the
truth: no answer the console would send again by itself pays again for a call already paid. So,
for each way:

- the slice keeps the cases it decided whole, as the route's test finds;
- the console goes on by itself only after an answer that pays for nothing again (a `503` with
  a `Retry-After`, or a wait it is told: the slice's own time at a case's first call), and
  otherwise shows the server's words and sends nothing more;
- the person presses again where the console stopped, and the job ends with each case's calls
  paid for once, but those of a case dropped part-way (or cases a save could not keep), which
  that press paid for again: never one the console paid for again by itself.

Run with `uv run pytest -m browser`."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, expect

from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline
from tests.browser.access_site import memberships, person, running
from tests.browser.test_agent_store import OWN, copy, store_tab
from tests.test_account_pace import Clock
from tests.test_job_claim import minute  # noqa: F401 (a fixture)
from tests.test_slice_ends import (
    CALLS_A_CASE,
    CASES,
    WAYS,
    Account,
    Counts,
    Way,
    three_calls_a_case,
)
from tests.test_usage_ledger import gateway

pytestmark = pytest.mark.browser

CLINIC = "clinic-b"
HELD_S = 15  # the wait the server names a slice that had not the time for its next case


@pytest.fixture(autouse=True)
def serving(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(deadline, "_STOP", None)
    yield
    deadline._STOP = None


class Answers:
    """Every advance the page sends, passed to the server, with what it answered: its status,
    whether it carried a `Retry-After`, and its body. `then` runs once the first is answered, before
    the page has it: the way's set-up undone, as it is for the person's later presses."""

    def __init__(self, page: Page, then: Any) -> None:
        self.page, self.then = page, then
        self.seen: list[tuple[int, bool, dict[str, Any]]] = []
        page.route("**/api/store/jobs/*/advance", self._answered)

    def _answered(self, route: Any) -> None:
        answer = route.fetch(timeout=120_000)
        self.seen.append((answer.status, "retry-after" in answer.headers, dict(answer.json())))
        if len(self.seen) == 1:
            self.then()
        route.fulfill(response=answer)

    def settled(self) -> int:
        """Wait until the job's button is no longer running the job, and the advances it sent
        have been answered: how many it sent."""
        button = self.page.locator('#store-body button[data-advance][aria-busy="true"]')
        for _ in range(3000):
            if self.seen and button.count() == 0:
                break
            self.page.wait_for_timeout(50)
        self.page.wait_for_timeout(500)  # long enough for a loop that went on to ask again
        return len(self.seen)


def job_made(page: Page, digest: str, way: Way) -> str:
    """A job on the copy's `examples` (12 cases), with the way's variants, made as an author's
    page makes one."""
    body: dict[str, Any] = {"version": digest, "dataset": {"name": "examples"}}
    if way.variants is not None:
        body["variants"] = way.variants
    made = page.request.post("/api/store/jobs", data=body, headers={**OWN, "x-mendari-org": CLINIC})
    assert made.status == 201, made.text()
    return str(made.json()["id"])


def done_by(page: Page, job_id: str) -> dict[str, Any]:
    shown = page.request.get(f"/api/store/jobs/{job_id}", headers={**OWN, "x-mendari-org": CLINIC})
    return dict(shown.json())


@pytest.mark.parametrize("way", WAYS, ids=[way.name for way in WAYS])
def test_the_console_pays_for_no_call_twice_unasked_whatever_ended_a_slice(
    browser: Browser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
    way: Way,
) -> None:
    memberships(monkeypatch)
    monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "eval_llm=1000")
    way.set_up(monkeypatch)
    if way.on_its_clock:
        made = JobStore.__init__

        def on_the_test_s_clock(self: JobStore, *args: Any, **kwargs: Any) -> None:
            made(self, *args, **{**kwargs, "clock": minute})

        monkeypatch.setattr(JobStore, "__init__", on_the_test_s_clock)
    account = Account(minute, 1.0) if way.on_its_clock else Account()
    gateway(monkeypatch, account)
    three_calls_a_case(monkeypatch)
    counts = Counts(monkeypatch)
    with running(browser, tmp_path / "a.db") as site:
        page = site.window(person(site, sub="aria", org=CLINIC, roles=["agent_author"]))
        digest = copy(page)
        job_id = job_made(page, digest, way)
        way.account(account)
        way.counts(counts, site.store, CLINIC)
        saves = JobStore._keep
        if way.keep is not None:
            monkeypatch.setattr(JobStore, "_keep", way.keep)

        def undone() -> None:
            deadline._STOP = None  # the process serves again (another instance, after a stop)
            if way.keep is not None:
                monkeypatch.setattr(JobStore, "_keep", saves)
            way.after(monkeypatch)

        store_tab(page, "results")
        answers = Answers(page, undone)
        waits_its_time = way.on_its_clock and way.status == 200  # the server's 15 s, made here
        if waits_its_time:
            page.clock.install()
            page.clock.pause_at(datetime.now() + timedelta(seconds=1))
        page.locator(f'button[data-advance="{job_id}"]').click()
        if waits_its_time:
            for _ in range(600):
                if answers.seen:
                    break
                page.wait_for_timeout(50)
            expect(page.locator("#toast")).to_contain_text("asking again in 15 s")
            page.clock.run_for(HELD_S * 1000)
        sent = answers.settled()
        status, again, said = answers.seen[0]

        # The server answered the console as the route's test finds it answers.
        assert (status, again) == (way.status, way.again), answers.seen[0]
        by_itself = sent > 1  # the console advanced again with no press
        goes_on = (status == 503 and again) or (status == 200 and int(said["retry_after"]) <= 70)
        assert by_itself == goes_on, (sent, answers.seen)
        if not by_itself:  # stopped, in the server's own words
            expect(page.locator("#toast")).to_contain_text(str(said["detail"])[:120])
            assert done_by(page, job_id)["done"] == way.kept
        # A person presses again where the console stopped, until the job ends.
        for _ in range(5):
            if done_by(page, job_id)["state"] == "done":
                break
            store_tab(page, "results")
            page.locator(f'button[data-advance="{job_id}"]').click()
            answers.settled()
        assert done_by(page, job_id)["state"] == "done", answers.seen
        calls = CASES * CALLS_A_CASE if way.variants is not None else 0
        assert account.answered == calls + way.lost, (account.answered, calls, way.lost)
        assert way.lost == 0 or not by_itself  # nothing paid again but by a person's press
