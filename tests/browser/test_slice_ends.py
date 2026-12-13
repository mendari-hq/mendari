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

import json
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline
from tests.browser.access_site import memberships, person, running
from tests.browser.test_agent_store import OWN, copy, dialog, store_tab
from tests.test_account_pace import Clock
from tests.test_job_claim import minute  # noqa: F401 (a fixture)
from tests.test_slice_ends import (
    CALLS_A_CASE,
    CASES,
    PART_WAY,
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
        self.sent: list[dict[str, Any] | None] = []
        page.route("**/api/store/jobs/*/advance", self._answered)

    def _answered(self, route: Any) -> None:
        self.sent.append(route.request.post_data_json)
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
        assert bool(said.get("paid_again")) == (way.lost > 0), (way.lost, said)
        assert answers.sent[0] == {}, answers.sent
        by_itself = sent > 1  # the console advanced again with no press
        goes_on = (status == 503 and again) or (status == 200 and int(said["retry_after"]) <= 70)
        assert by_itself == goes_on, (sent, answers.seen)
        if not by_itself:  # stopped, in the server's own words
            expect(page.locator("#toast")).to_contain_text(str(said["detail"])[:120])
            assert done_by(page, job_id)["done"] == way.kept
        # A person presses again on the same page where the console stopped: one press after
        # reading the refusal sends `{"pay_again": true}` once (when `way.lost > 0`) and finishes.
        if not by_itself and done_by(page, job_id)["state"] != "done":
            before_click = len(answers.sent)
            page.locator(f'button[data-advance="{job_id}"]').click()
            answers.settled()
            expected_first = {"pay_again": True} if way.lost > 0 else {}
            assert answers.sent[before_click] == expected_first, answers.sent[before_click:]
            assert all(body == {} for body in answers.sent[before_click + 1 :]), answers.sent
        assert done_by(page, job_id)["state"] == "done", answers.seen
        calls = CASES * CALLS_A_CASE if way.variants is not None else 0
        assert account.answered == calls + way.lost, (account.answered, calls, way.lost)
        assert way.lost == 0 or not by_itself  # nothing paid again but by a person's press


# -- two windows, reload, held-after-confirm, dialog, and 503 retry (re-check 9, R9-1) -----------


def _setup_remote(monkeypatch: pytest.MonkeyPatch) -> tuple[Account, Counts]:
    memberships(monkeypatch)
    monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "eval_llm=1000")
    account = Account()
    gateway(monkeypatch, account)
    three_calls_a_case(monkeypatch)
    return account, Counts(monkeypatch)


def _wait_for_answers(page: Page, answers: Answers, count: int) -> None:
    for _ in range(600):
        if len(answers.seen) >= count:
            return
        page.wait_for_timeout(50)
    raise AssertionError(
        f"expected {count} advance answers, saw {len(answers.seen)}: {answers.seen}"
    )


@pytest.mark.parametrize("cut", ["account-limit", "connections"])
def test_held_console_is_refused_and_stops_when_other_window_drops_a_paid_case(
    browser: Browser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
) -> None:
    """Re-check 9's browser reproduction, fixed: two windows of one author on one job. Window B
    presses while Window A's slice runs and gets `held` (15 s). A's slice then drops case 3
    part-way. When B's 15 s pass, B's automatic ask sends `{}` -> server refuses with A's exact
    words and stops (zero extra calls paid). B's next explicit press sends `{"pay_again": true}`
    once and finishes the job paying once (37 calls for 36 + 1)."""
    (way,) = [w for w in WAYS if w.name == "the account's limit part-way through a case"]
    account, _ = _setup_remote(monkeypatch)
    b_held = threading.Event()
    at_the_cut = threading.Event()

    def the_cut(request: httpx.Request) -> httpx.Response:
        at_the_cut.set()
        assert b_held.wait(60), "window B was never answered `held`"
        if cut == "connections":
            raise httpx.PoolTimeout("all in use")
        return httpx.Response(429, headers={"retry-after": "3600"})

    with running(browser, tmp_path / "a.db") as site:
        signed_in = person(site, sub="aria", org=CLINIC, roles=["agent_author"])
        a_page = site.window(signed_in)
        b_page = site.window(signed_in)
        digest = copy(a_page)
        job_id = job_made(a_page, digest, way)
        account.at[PART_WAY] = the_cut
        store_tab(a_page, "results")
        store_tab(b_page, "results")
        b_page.clock.install()
        b_page.clock.pause_at(datetime.now() + timedelta(seconds=1))
        a_answers = Answers(a_page, lambda: None)
        b_answers = Answers(b_page, lambda: None)

        a_page.locator(f'button[data-advance="{job_id}"]').click()
        assert at_the_cut.wait(60)
        b_page.locator(f'button[data-advance="{job_id}"]').click()
        _wait_for_answers(b_page, b_answers, 1)
        expect(b_page.locator("#toast")).to_contain_text("Another call is running this job")
        b_held.set()

        a_answers.settled()
        a_status, a_again, a_said = a_answers.seen[0]
        assert not a_again and a_said["paid_again"] is True
        expect(a_page.locator("#toast")).to_contain_text(str(a_said["detail"])[:80])
        paid_at_cut = account.answered
        assert paid_at_cut == 7 and done_by(a_page, job_id)["done"] == 2

        # Nobody presses: B's 15 s wait passes. B's automatic ask sends `{}` and is refused.
        b_page.clock.run_for(16_000)
        _wait_for_answers(b_page, b_answers, 2)
        b_answers.settled()
        assert len(b_answers.seen) == 2, b_answers.seen
        assert b_answers.sent == [{}, {}], b_answers.sent
        b_status, b_again, b_said = b_answers.seen[1]
        assert (b_status, b_again) == (a_status, False)
        assert b_said["error"] == a_said["error"] and b_said["detail"] == a_said["detail"]
        assert b_said["paid_again"] is True
        expect(b_page.locator("#toast")).to_contain_text(str(a_said["detail"])[:80])
        assert account.answered == paid_at_cut
        assert done_by(b_page, job_id)["done"] == 2

        # Now B's user reads the words and clicks Run explicitly: sends `{"pay_again": true}` once.
        b_page.locator(f'button[data-advance="{job_id}"]').click()
        b_answers.settled()
        assert b_answers.sent[2] == {"pay_again": True}, b_answers.sent
        assert all(body == {} for body in b_answers.sent[3:]), b_answers.sent
        assert done_by(b_page, job_id)["state"] == "done"
        assert account.answered == CASES * CALLS_A_CASE + 1


def test_fresh_window_or_reload_after_paid_drop_must_show_words_before_confirming(
    browser: Browser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a paid drop, a reloaded page (or fresh window) has not shown the refusal yet: its
    first press sends `{}`, gets refused with the words (zero extra calls), and its second press
    sends `{"pay_again": true}` ONLY on the first slice and `{}` on subsequent slices."""
    (way,) = [w for w in WAYS if w.name == "the account's limit part-way through a case"]
    account, _ = _setup_remote(monkeypatch)
    with running(browser, tmp_path / "a.db") as site:
        signed_in = person(site, sub="aria", org=CLINIC, roles=["agent_author"])
        page = site.window(signed_in)
        digest = copy(page)
        job_id = job_made(page, digest, way)
        way.account(account)
        store_tab(page, "results")
        answers = Answers(page, lambda: None)
        page.locator(f'button[data-advance="{job_id}"]').click()
        answers.settled()
        assert answers.seen[0][0] == 429 and answers.seen[0][2]["paid_again"] is True
        paid_at_cut = account.answered

        # Reload Results tab: fresh module state has not shown the refusal yet.
        store_tab(page, "results")
        reloaded = Answers(page, lambda: None)
        page.locator(f'button[data-advance="{job_id}"]').click()
        reloaded.settled()
        assert reloaded.sent == [{}], reloaded.sent
        assert reloaded.seen[0][0] == 429 and reloaded.seen[0][2]["paid_again"] is True
        expect(page.locator("#toast")).to_contain_text(str(reloaded.seen[0][2]["detail"])[:80])
        assert account.answered == paid_at_cut

        # Force multiple slices so `runJob`'s loop runs `i = 0, 1, ...`: ONLY `i === 0` sends
        # `{"pay_again": true}`, every later slice sends `{}`.
        monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
        page.locator(f'button[data-advance="{job_id}"]').click()
        reloaded.settled()
        assert reloaded.sent[1] == {"pay_again": True}, reloaded.sent
        assert len(reloaded.sent) > 3 and all(body == {} for body in reloaded.sent[2:]), (
            reloaded.sent
        )
        assert done_by(page, job_id)["state"] == "done"
        assert account.answered == CASES * CALLS_A_CASE + 1


def test_confirmed_click_that_meets_held_does_not_carry_pay_again_into_automatic_retry(
    browser: Browser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User A saw Drop #1, clicks Run (POST #1 sends `{"pay_again": true}`), gets `held` because
    User C is already running slice #2, and C's slice drops part-way (Drop #2). User A's
    automatic 15 s follow-up MUST send `{}` (NOT `pay_again: true`) and stop with Drop #2's
    words, paying zero extra calls."""
    (way,) = [w for w in WAYS if w.name == "the account's limit part-way through a case"]
    account, _ = _setup_remote(monkeypatch)
    with running(browser, tmp_path / "a.db") as site:
        signed_in = person(site, sub="aria", org=CLINIC, roles=["agent_author"])
        a_page = site.window(signed_in)
        c_page = site.window(signed_in)
        digest = copy(a_page)
        job_id = job_made(a_page, digest, way)
        # Drop #1 on A.
        account.at[PART_WAY] = lambda req: httpx.Response(429, headers={"retry-after": "3600"})
        store_tab(a_page, "results")
        a_page.clock.install()
        a_page.clock.pause_at(datetime.now() + timedelta(seconds=1))
        a_answers = Answers(a_page, lambda: None)
        a_page.locator(f'button[data-advance="{job_id}"]').click()
        a_answers.settled()
        assert a_answers.seen[0][0] == 429 and a_answers.seen[0][2]["paid_again"] is True

        # User C confirms Drop #1 via API and hits connections-full (Drop #2) while A clicks Run.
        c_at_cut = threading.Event()
        a_got_held = threading.Event()

        def c_drops_after_a_held(request: httpx.Request) -> httpx.Response:
            c_at_cut.set()
            assert a_got_held.wait(60)
            raise httpx.PoolTimeout("all in use")

        account.at[account.calls + 8] = c_drops_after_a_held

        c_cookies = {
            c["name"]: c["value"] for c in c_page.context.cookies() if c["name"].endswith("session")
        }
        c_done = threading.Event()
        c_status: list[int] = []

        def run_c() -> None:
            r = httpx.post(
                f"{site.base}/api/store/jobs/{job_id}/advance",
                json={"pay_again": True},
                headers={**OWN, "x-mendari-org": CLINIC},
                cookies=c_cookies,
                timeout=60,
            )
            c_status.append(r.status_code)
            c_done.set()

        c_thread = threading.Thread(target=run_c)
        c_thread.start()
        assert c_at_cut.wait(60)

        # User A clicks Run after reading Drop #1: POST #1 sends `pay_again: true`, gets `held`.
        a_page.locator(f'button[data-advance="{job_id}"]').click()
        _wait_for_answers(a_page, a_answers, 2)
        assert a_answers.sent[1] == {"pay_again": True}, a_answers.sent
        assert a_answers.seen[1][0] == 200 and a_answers.seen[1][2].get("held") is True
        a_got_held.set()
        assert c_done.wait(60)
        assert c_status == [503]
        paid_after_drop2 = account.answered

        # 15 s later, A's automatic follow-up MUST send `{}` and be refused with Drop #2 (503).
        a_page.clock.run_for(16_000)
        _wait_for_answers(a_page, a_answers, 3)
        a_answers.settled()
        assert len(a_answers.sent) == 3, a_answers.sent
        assert a_answers.sent[2] == {}, a_answers.sent
        assert a_answers.seen[2][0] == 503 and a_answers.seen[2][2]["error"] == "EvaluationCut"
        assert a_answers.seen[2][2]["paid_again"] is True
        assert account.answered == paid_after_drop2

        # A's explicit click after reading Drop #2 sends `pay_again: true` and finishes.
        a_page.locator(f'button[data-advance="{job_id}"]').click()
        a_answers.settled()
        assert a_answers.sent[3] == {"pay_again": True}, a_answers.sent
        assert done_by(a_page, job_id)["state"] == "done"
        assert account.answered == CASES * CALLS_A_CASE + 2


def test_evaluate_dialog_confirms_only_on_explicit_press_and_never_on_held_retry(
    browser: Browser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the Agents view's Evaluate dialog (`agents.js`):
    1. A paid drop shows the words inside `.error` and keeps the dialog open.
    2. Clicking "Advance again" sends `{"pay_again": true}` ONLY on the first POST, and `{}` on
       subsequent slices (here forced into multiple slices via `SLICE_SECONDS = 0.0`).
    3. If a confirmed press meets `held` while another slice runs and drops part-way, the
       dialog's automatic 15 s retry sends `{}` and stops on the new refusal."""
    account, _ = _setup_remote(monkeypatch)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    with running(browser, tmp_path / "a.db") as site:
        signed_in = person(site, sub="aria", org=CLINIC, roles=["agent_author", "viewer"])
        page = site.window(signed_in)
        digest = copy(page)
        page.goto("about:blank")
        page.goto("/#agents")
        expect(page.locator("#agents-body")).not_to_have_attribute("aria-busy", "true")

        # Drop #1 on call 2 (first case part-way).
        account.at[2] = lambda req: httpx.Response(429, headers={"retry-after": "3600"})
        sent: list[dict[str, Any] | None] = []
        seen: list[tuple[int, dict[str, Any]]] = []
        fake_held = [False]
        pause_after_held: list[str] = []

        def intercept(route: Any) -> None:
            sent.append(route.request.post_data_json)
            if fake_held[0]:
                fake_held[0] = False
                job_id = route.request.url.split("/jobs/")[1].split("/")[0]
                # Simulate another caller holding the slice, then dropping a case part-way.
                with site.store._db.session(exclusive=True) as db:
                    db.all(
                        "UPDATE store_jobs SET claim = ?, claimed_until = NULL WHERE id = ?",
                        (
                            'paused:{"detail":"Another slice dropped a case part-way.",'
                            '"error":"EvaluationCut","status":503}',
                            job_id,
                        ),
                    )
                pause_after_held.append(job_id)
                body = {
                    "id": job_id,
                    "state": "running",
                    "done": 0,
                    "total": 12,
                    "held": True,
                    "held_s": 290,
                    "retry_after": 15,
                    "detail": "Another call holds this job's slice.",
                }
                seen.append((200, body))
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(body),
                )
                return
            answer = route.fetch(timeout=120_000)
            body = dict(answer.json())
            seen.append((answer.status, body))
            route.fulfill(response=answer)

        page.route("**/api/store/jobs/*/advance", intercept)
        page.clock.install()
        page.clock.pause_at(datetime.now() + timedelta(seconds=1))

        card = page.locator(f'article[data-waiting="{digest}"]')
        card.get_by_role("button", name="Evaluate…").click()
        asked = dialog(page)

        # Pick the dataset that uses LLM (create job with remote variants? No: the triage copy's
        # `examples` dataset defaults to local rules unless variants are set; force LLM via the
        # job's POST body).
        def with_llm(route: Any) -> None:
            if route.request.method == "POST":
                data = dict(route.request.post_data_json)
                data["variants"] = {"router": "llm", "screen": "llm"}
                route.continue_(post_data=json.dumps(data))
                return
            route.continue_()

        page.route("**/api/store/jobs", with_llm)
        asked.get_by_label("Dataset").select_option("examples")
        asked.get_by_role("button", name="Evaluate", exact=True).click()

        expect(asked.locator(".error")).to_contain_text("pays for those calls again")
        assert sent == [{}], sent
        assert seen[0][0] == 429 and seen[0][1]["paid_again"] is True

        # Click "Advance again": POST #1 sends `pay_again: true`, meets `held` while another slice
        # drops part-way -> 15 s later automatic retry MUST send `{}` and show Drop #2's words!
        fake_held[0] = True
        asked.get_by_role("button", name="Advance again", exact=True).click()
        for _ in range(600):
            if len(seen) >= 2:
                break
            page.wait_for_timeout(50)
        assert sent[1] == {"pay_again": True}, sent
        expect(asked.locator("[data-progress]")).to_contain_text("Another call is running this job")
        paid_before_retry = account.answered
        page.clock.run_for(16_000)
        expect(asked.locator(".error")).to_contain_text("Another slice dropped a case part-way.")
        assert len(sent) == 3 and sent[2] == {}, sent
        assert seen[2][0] == 503 and seen[2][1]["paid_again"] is True
        assert account.answered == paid_before_retry

        # Final explicit click after reading Drop #2: POST #1 sends `pay_again: true`, and all
        # remaining slices in the dialog's loop (`SLICE_SECONDS = 0.0`) send `{}`!
        asked.get_by_role("button", name="Advance again", exact=True).click()
        expect(page.locator("#toast")).to_contain_text(
            "Evaluated: its report is kept", timeout=120_000
        )
        assert sent[3] == {"pay_again": True}, sent
        assert len(sent) > 5 and all(body == {} for body in sent[4:]), sent
        assert account.answered == CASES * CALLS_A_CASE + 1


def test_503_retry_after_on_confirmed_click_never_resends_pay_again(
    browser: Browser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a user clicks Run after Drop #1 (POST #1 sends `{"pay_again": true}`) and gets a `503`
    with `Retry-After` (which `ui.js` `answered()` retries automatically), that automatic `503`
    retry MUST send `{}` — never `{"pay_again": true}` — so a drop created meanwhile cannot be
    paid for unasked."""
    (way,) = [w for w in WAYS if w.name == "the account's limit part-way through a case"]
    account, _ = _setup_remote(monkeypatch)
    with running(browser, tmp_path / "a.db") as site:
        signed_in = person(site, sub="aria", org=CLINIC, roles=["agent_author"])
        page = site.window(signed_in)
        digest = copy(page)
        job_id = job_made(page, digest, way)
        way.account(account)
        store_tab(page, "results")

        sent: list[dict[str, Any] | None] = []
        seen: list[int] = []
        return_503_once = [False]

        def intercept(route: Any) -> None:
            sent.append(route.request.post_data_json)
            if return_503_once[0]:
                return_503_once[0] = False
                seen.append(503)
                route.fulfill(
                    status=503,
                    headers={"content-type": "application/json", "retry-after": "1"},
                    body=json.dumps({"error": "Overloaded", "detail": "Busy now."}),
                )
                return
            answer = route.fetch(timeout=120_000)
            seen.append(answer.status)
            route.fulfill(response=answer)

        page.route("**/api/store/jobs/*/advance", intercept)
        btn = page.locator(f'button[data-advance="{job_id}"]')
        btn.click()
        for _ in range(600):
            if len(seen) >= 1:
                break
            page.wait_for_timeout(50)
        expect(btn).to_be_enabled()
        expect(page.locator("#toast")).to_contain_text("pays for those calls again")
        paid_at_cut = account.answered

        # Next click sends `pay_again: true`, hits 503 Retry-After: 1 -> automatic retry MUST send
        # `{}` and therefore be refused with 429 (leaving account.answered unchanged).
        return_503_once[0] = True
        btn.click()
        for _ in range(600):
            if len(seen) >= 3:
                break
            page.wait_for_timeout(50)
        expect(page.locator('#store-body button[data-advance][aria-busy="true"]')).to_have_count(0)
        expect(page.locator("#toast")).to_contain_text("pays for those calls again")
        assert sent == [{}, {"pay_again": True}, {}], sent
        assert seen == [429, 503, 429], seen
        assert account.answered == paid_at_cut


def test_non_paid_refusal_never_arms_pay_again_and_confirm_is_consumed_once(
    browser: Browser,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In both the Results button (`store.js`) and the Evaluate dialog (`agents.js`):
    - a non-`paid_again` refusal (e.g. `JobWaiting` 3600 s) MUST NOT arm `pay_again`;
    - after a `paid_again` refusal arms it, the next click consumes it immediately so that if
      that click meets a non-`paid_again` refusal, the click after THAT sends `{}`."""
    (way,) = [w for w in WAYS if w.name == "the account's limit part-way through a case"]
    _setup_remote(monkeypatch)
    with running(browser, tmp_path / "a.db") as site:
        signed_in = person(site, sub="aria", org=CLINIC, roles=["agent_author", "viewer"])
        page = site.window(signed_in)
        digest = copy(page)
        job_id = job_made(page, digest, way)

        # 1. Results button (`store.js`)
        store_tab(page, "results")
        responses = [
            (429, {"error": "JobWaiting", "detail": "Waiting an hour.", "retry_after": 3600}),
            (
                429,
                {
                    "error": "JobCaseUnfinished",
                    "detail": "Paid drop.",
                    "paid_again": True,
                    "pause": "a" * 64,
                },
            ),
            (429, {"error": "JobWaiting", "detail": "Waiting again.", "retry_after": 3600}),
            (429, {"error": "JobWaiting", "detail": "Still waiting.", "retry_after": 3600}),
        ]
        sent_store: list[dict[str, Any] | None] = []

        def mock_store(route: Any) -> None:
            sent_store.append(route.request.post_data_json)
            st, body = responses.pop(0)
            route.fulfill(
                status=st,
                headers={"content-type": "application/json"},
                body=json.dumps(body),
            )

        page.route("**/api/store/jobs/*/advance", mock_store)
        btn = page.locator(f'button[data-advance="{job_id}"]')
        for expected_toast in (
            "Waiting an hour.",
            "Paid drop.",
            "Waiting again.",
            "Still waiting.",
        ):
            btn.click()
            expect(page.locator("#toast")).to_contain_text(expected_toast)
            expect(btn).to_be_enabled()
        assert sent_store == [{}, {}, {"pay_again": True}, {}], sent_store

        # 2. Evaluate dialog (`agents.js`)
        page.unroute("**/api/store/jobs/*/advance")
        page.goto("about:blank")
        page.goto("/#agents")
        expect(page.locator("#agents-body")).not_to_have_attribute("aria-busy", "true")
        dialog_responses = [
            (429, {"error": "JobWaiting", "detail": "Dialog wait 1.", "retry_after": 3600}),
            (
                429,
                {
                    "error": "JobCaseUnfinished",
                    "detail": "Dialog drop.",
                    "paid_again": True,
                    "pause": "b" * 64,
                },
            ),
            (429, {"error": "JobWaiting", "detail": "Dialog wait 2.", "retry_after": 3600}),
            (429, {"error": "JobWaiting", "detail": "Dialog wait 3.", "retry_after": 3600}),
        ]
        sent_dialog: list[dict[str, Any] | None] = []

        def mock_dialog(route: Any) -> None:
            sent_dialog.append(route.request.post_data_json)
            st, body = dialog_responses.pop(0)
            route.fulfill(
                status=st,
                headers={"content-type": "application/json"},
                body=json.dumps(body),
            )

        page.route("**/api/store/jobs/*/advance", mock_dialog)
        page.locator(f'article[data-waiting="{digest}"]').get_by_role(
            "button", name="Evaluate…"
        ).click()
        asked = dialog(page)
        asked.get_by_label("Dataset").select_option("examples")
        asked.get_by_role("button", name="Evaluate", exact=True).click()
        expect(asked.locator(".error")).to_contain_text("Dialog wait 1.")
        again = asked.get_by_role("button", name="Advance again", exact=True)
        expect(again).to_be_enabled()
        for expected_err in ("Dialog drop.", "Dialog wait 2.", "Dialog wait 3."):
            again.click()
            expect(asked.locator(".error")).to_contain_text(expected_err)
            expect(again).to_be_enabled()
        assert sent_dialog == [{}, {}, {"pay_again": True}, {}], sent_dialog
