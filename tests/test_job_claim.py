# SPDX-License-Identifier: Apache-2.0
"""A job's slice and its claim: the claim covers the slice, always (re-check 7, R7-1; ADR-0029,
point 4).

A job advances a slice at a time, each slice one request's: the call claims the job's slice and
decides cases, and another call that asks meanwhile does nothing. The claim held for two minutes
and was renewed only for a wait part-way through a case, while a slice decides cases for 20 s and
then the case under way, whose decision may take the deployment's whole deadline (120 s unless
set, up to 270), and Mendari's own waits besides, which a run's deadline does not count. A slice
alive and well ran past its claim, a second caller (who asks every 15 s since re-check 6) took the
slice and decided the same cases, and the job paid for their calls twice.

Now a slice has a time of its own, `SLICE_REQUEST_S`: one request's on the platform
(`settings.REQUEST_LIMIT_S`, Vercel's `maxDuration`) less what the request does around the
slice. Its claim holds the job for exactly that and is never renewed, and every wait of the
slice ends inside it, leaving the case under way its agent's whole deadline and the slice's last
steps their room (`SAVE_ROOM_S`): a case is started only where that fits; the database's waits
end by what is left (`within`); a wait for the model account is made only where it fits; and a
quota's alert posted on a call's path waits no longer. So the longest one call can hold a job is
that one figure, which the record and the console take from the code.

Each runs on SQLite and Postgres (`db_target`)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari.alerts import AlertSettings
from mendari.core import clock, tenancy
from mendari.core import db as db_module
from mendari.core.agent_store import StoreError
from mendari.core.audit import AuditStore
from mendari.core.decision import Decision
from mendari.errors import JobCaseUnfinished, span
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline
from mendari.server import app as app_module
from tests.test_account_pace import Clock, steadied
from tests.test_rate_limit_cost import (  # noqa: F401 (`as_it_comes`: the file's own setting)
    CASES,
    LLM,
    Account,
    ByTheMinute,
    a_job,
    as_it_comes,
    counts,
    jobs_on,
    ledger,
)
from tests.test_store_jobs import _author, _copy, _job
from tests.test_store_uploads import ORG_A, Store, store_world
from tests.test_usage_ledger import completion, even, gateway

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


@pytest.fixture
def minute(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Time that passes only where it is slept (`tests/test_rate_limit_cost.py`'s): the
    deadlines' clock, the pace's sleep and a job's own clock (`jobs_on(clock=)`), each case
    decided under way on it."""
    made = steadied(monkeypatch)
    decide = Decision.decide

    def a_case(self: Decision, *args: Any, **kwargs: Any) -> Any:
        with made.under_way():
            return decide(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide", a_case)
    return made


def slice_time() -> float:
    """A slice's own time, and so the longest one call can hold a job, as the code makes it."""
    return float(store_jobs.SLICE_REQUEST_S)


class FirstHeld:
    """A model account that answers every call, the first once the test lets it go: the slice
    that sent it is alive, deciding its case, for as long as the test says."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls = 0
        self.answered = 0
        self.arrived = threading.Event()
        self.go = threading.Event()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.calls += 1
            first = self.calls == 1
        if first:
            self.arrived.set()
            assert self.go.wait(30), "the test never let the first call be answered"
        with self.lock:
            self.answered += 1
        return httpx.Response(200, json=completion(even(request)))


# -- the reviewer's reproduction ------------------------------------------------------------------


def test_a_live_slice_whose_case_runs_past_a_short_claim_is_not_decided_again(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-check 7's reproduction (R7-1), kept, scaled so that it takes seconds: the claim a
    slice took was one second (`CLAIM_SECONDS`, set here where it is: on the code before the fix
    the slice's case outlived it and the second call decided the case again, paying for its call
    twice), a slice of one case, a model call that lasts until the second call has its answer,
    and that second call, as a console asks, 1.1 s into it, once that claim has run out. A claim
    is no figure of its own any more: it is the slice's time, which no case outlasts, so the
    second call finds the slice held and the case is paid for once."""
    monkeypatch.setattr(store_jobs, "CLAIM_SECONDS", 1, raising=False)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    account = FirstHeld()
    gateway(monkeypatch, account)
    jobs = jobs_on(world, deadline_s=15)
    job_id = a_job(jobs, world)
    answers: dict[str, Any] = {}

    def advance(who: str) -> None:
        with tenancy.acting_for(ORG_A):
            answers[who] = jobs.advance(ORG_A, job_id)

    first = threading.Thread(target=advance, args=("first",))
    first.start()
    try:
        assert account.arrived.wait(30), "the first slice never sent its case's call"
        time.sleep(1.1)  # past the claim a slice took before; its case is still being decided
        advance("second")
    finally:
        account.go.set()
        first.join(30)
    job = jobs.job(ORG_A, job_id)
    assert answers["second"]["done"] == 0 and answers["second"]["held_s"] > 0  # held: nothing done
    assert answers["first"]["done"] == job["done"] == 1
    assert account.answered == job["done"], (
        f"the job paid for {account.answered} calls to keep {job['done']} case of one call: a "
        "live slice past its claim was decided again"
    )
    assert counts(world) == (1, 1)  # counted once against the day's budget and the quota


# -- the brief's test, at the real figures --------------------------------------------------------


def local_midnight_in(seconds: float, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment's local midnight `seconds` from now: its zone (`clock.zone`) made a fixed
    offset that puts it there, the clocks themselves untouched. What a run met in CI at 05:00
    UTC, US Eastern's midnight, the deployment's default zone (`settings.DEFAULT_TIMEZONE`)."""
    now = clock.utc_now()
    since = now - now.replace(hour=0, minute=0, second=0, microsecond=0)
    offset = timedelta(days=1) - timedelta(seconds=seconds) - since
    zone = timezone(offset if offset < timedelta(hours=12) else offset - timedelta(days=1))
    monkeypatch.setattr(clock, "zone", lambda: zone)


@pytest.mark.parametrize("midnight_in", [12 * 3600.0, 60.0], ids=["midday", "across-midnight"])
def test_a_slice_whose_last_case_outlasts_two_minutes_is_held_and_each_case_paid_for_once(
    world: Store,
    monkeypatch: pytest.MonkeyPatch,
    clock_override: Callable[..., None],
    midnight_in: float,
) -> None:
    """A slice whose last case (its only one: a slice of one case) is still being decided two
    minutes and a half after its call's first look, the claim's old length and then some, with
    a second caller asking every 15 s, as the console asks. The claims' clock is the test's
    here, moved by the second caller's waits (the first call's own time is real, and short): the
    second caller finds the slice held each time, the first slice keeps its case, and the job,
    advanced to its end, pays for each of its 12 cases' calls once and counts each once.

    Run at the deployment's local midday, and a minute before its local midnight, which the
    150 s the claims' clock moves cross: the first call is counted on the day it was made, the
    eleven others on the next, and each once (`counts`, every day's)."""
    local_midnight_in(midnight_in, monkeypatch)
    began = clock.today()
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)  # its first case is its last
    account = FirstHeld()
    gateway(monkeypatch, account)
    ahead = [timedelta(0)]
    # The claims' clock: real time, and the waits the second caller has made.
    clock_override(utc=lambda: datetime.now(UTC) + ahead[0])
    jobs = jobs_on(world, deadline_s=15)
    job_id = a_job(jobs, world)
    answers: list[dict[str, Any]] = []

    def first_call() -> None:
        with tenancy.acting_for(ORG_A):
            answers.append(jobs.advance(ORG_A, job_id))

    first = threading.Thread(target=first_call)
    first.start()
    asked: list[tuple[float, int, bool]] = []
    try:
        assert account.arrived.wait(30), "the first slice never sent its case's call"
        with tenancy.acting_for(ORG_A):
            for _ in range(10):  # 150 s of the claims' clock, past the two minutes
                ahead[0] += timedelta(seconds=15)
                shown = jobs.advance(ORG_A, job_id)
                asked.append((ahead[0].total_seconds(), shown["done"], "held_s" in shown))
    finally:
        account.go.set()
        first.join(30)
    assert asked == [(15.0 * (k + 1), 0, True) for k in range(10)], (
        f"the second caller's asks, (seconds after the first look, cases kept, held): {asked}"
    )
    (kept,) = answers
    assert kept["done"] == 1 and "lost" not in kept  # the first slice kept its case
    with tenancy.acting_for(ORG_A):
        for _ in range(4 * CASES):
            shown = jobs.advance(ORG_A, job_id)
            if shown["state"] == "done":
                break
    assert shown["state"] == "done" and shown["done"] == CASES
    assert account.answered == CASES, f"{account.answered} calls paid for {CASES} cases"
    sent, priced = ledger(world.db)
    assert (sent, priced) == (CASES, CASES)  # the usage ledger: each call once
    assert counts(world) == (CASES, CASES)  # the day's budget and the quota: each call once
    assert (clock.today() > began) == (midnight_in < 150)  # the day turned, or did not


# -- one figure ----------------------------------------------------------------------------------


def test_the_longest_a_job_is_held_is_one_figure_the_record_and_the_console_take_from_it() -> None:
    """The claim is the slice's own time, never renewed: so the longest one call can hold a
    job's slice is one figure, made in one place from the platform's limit on a request, and
    nothing restates it. The console keeps no constant of its own for it (it was 255 s,
    `JOB_HELD_MOST_S`, beside the record's 250 s): it waits until the claim the server names has
    ended (`held_s`). The record names the figure where it says it, and no other number for it."""
    from mendari import settings

    dashboard = ROOT / "src" / "mendari" / "dashboard"
    for name in ("ui.js", "store.js", "agents.js"):
        assert "JOB_HELD_MOST" not in (dashboard / name).read_text(), name
    assert slice_time() == settings.REQUEST_LIMIT_S - 10.0
    vercel = json.loads((ROOT / "vercel.json").read_text())
    assert vercel["functions"]["app.py"]["maxDuration"] == settings.REQUEST_LIMIT_S
    for name in ("ui.js", "store.js", "agents.js"):
        text = (dashboard / name).read_text()
        for figure in {int(slice_time()), 255, 250}:
            assert not re.search(rf"(?<![\w.]){figure}(?![\w.])", text), (name, figure)
    said = f"{int(slice_time())} s (`SLICE_REQUEST_S`"
    records = {
        "ADR-0029": ROOT / "docs" / "decisions" / "ADR-0029-every-wait-is-bounded.md",
        "the changelog": ROOT / "CHANGELOG.md",
        "the API guide": ROOT / "docs" / "guides" / "api.md",
        "the deployment guide": ROOT / "docs" / "deploying-with-phi.md",
    }
    for which, path in records.items():
        text = path.read_text()
        if which == "the changelog":
            sections = text.split("\n## ")[1:]
            text = next(section for section in sections if section.startswith("0.2.2\n"))
        assert said in text, f"{which} does not name the figure as the code makes it"
        for each in re.finditer(r"`SLICE_REQUEST_S`", text):
            before = text[max(0, each.start() - 30) : each.start()]
            assert before.endswith(f"{int(slice_time())} s ("), (which, before)
        for old in ("250 s", "255 s"):
            assert old not in text or which == "ADR-0029", (which, old)
    adr = records["ADR-0029"].read_text()
    left = adr.split("\nLeft as they are:\n")[1].split("\nThe numbers after the fixes")[0]
    assert "250 s" not in left and "255 s" not in left


def test_a_slice_s_time_follows_the_platform_s_limit_on_a_request() -> None:
    """A slice's time is made from the platform's limit on a request (`settings.REQUEST_LIMIT_S`),
    never written beside it: on a platform that let a request run 500 s longer, a slice, and the
    claim that covers it, would have 500 s more. Read in a process of its own, the limit set
    there before the job store is imported, so that nothing here is imported again."""
    from mendari import settings

    longer = settings.REQUEST_LIMIT_S + 500.0
    code = (
        "import mendari.settings as settings\n"
        f"settings.REQUEST_LIMIT_S = {longer!r}\n"
        "from mendari.evals import store_jobs\n"
        "print(repr(store_jobs.SLICE_REQUEST_S))\n"
    )
    ran = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )
    assert ran.returncode == 0, ran.stderr
    assert float(ran.stdout) - slice_time() == longer - settings.REQUEST_LIMIT_S


# -- every wait of a slice ends inside its time ---------------------------------------------------


def test_what_a_decision_owes_its_agent_counts_a_block_of_mendari_s_own_as_mendari_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What a slice holds its own waits by (`deadline.agents_left`): the agent's side still owed
    in the decision under way. In a run, a block of Mendari's own under way is Mendari's from its
    start, since the deadline's instant moves by its whole time once it ends: inside one, what is
    owed is what was left as it began, however long it has run, and after it, the same. In a
    live decision the deadline is one clock: a block's time is the agent's lost."""
    clock = Clock()
    monkeypatch.setattr(deadline, "_now", clock)
    assert deadline.agents_left() is None  # outside a decision
    with deadline.agents_side_only(), deadline.decision_deadline(100):
        clock.sleep(10)  # the agent's side
        assert deadline.agents_left() == 90
        with deadline.ours():
            clock.sleep(30)  # Mendari's own, under way
            assert deadline.agents_left() == 90
        assert deadline.agents_left() == 90  # the block has moved the instant by its 30 s
    with deadline.decision_deadline(100):  # a live decision: one clock
        clock.sleep(10)
        with deadline.ours():
            clock.sleep(30)
            assert deadline.agents_left() == 60
        assert deadline.agents_left() == 60


class Timed:
    """A model account whose every call takes `seconds` of the test's clock (`minute`): the
    agent's side of a case, under its deadline."""

    def __init__(self, clock: Clock, seconds: float) -> None:
        self.clock, self.seconds = clock, seconds
        self.answered = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.clock.sleep(self.seconds)
        self.answered += 1
        return httpx.Response(200, json=completion(even(request)))


def test_a_case_whose_whole_deadline_would_end_past_the_slice_s_time_is_not_started(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """A slice starts a case only where the case's agent may take its whole deadline, the case
    keeps a first try of a wait for its own first waits (re-check 8, R8-1) and the slice still
    keeps its last steps' room inside its time. With the longest deadline a deployment may set
    (270 s), a slice of 290 s has 9 s in which to start cases: each case takes 2 s here, on the
    test's clock, so it starts five (at 0, 2, 4, 6 and 8 s), where it started eleven (until
    20 s) and its last could run 270 s past them, and then six, the last with no room for its
    own first count."""
    gateway(monkeypatch, Timed(minute, 2.0))
    jobs = jobs_on(world, deadline_s=270, clock=minute)
    job_id = a_job(jobs, world)
    with tenancy.acting_for(ORG_A):
        first = jobs.advance(ORG_A, job_id)
    assert first["done"] == 5, first
    room = slice_time() - store_jobs.SAVE_ROOM_S - db_module.WAIT_ROOM_S - 270
    assert room == 9.0 and first["done"] == int(room // 2) + 1


def test_a_wait_the_slice_s_time_cannot_hold_part_way_through_a_case_is_not_made(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """The deadline at 270 s and two calls a case, one call a minute: the case's second call is
    turned away for a minute, a wait the slice's time cannot hold with the case's agent still
    owed its deadline. It is not made: the case is dropped, its call counted, and the answer
    says why and what to do. The code before the fix renewed the claim and waited."""
    account = ByTheMinute(minute, 1)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=2, deadline_s=270, clock=minute)
    job_id = a_job(jobs, world)
    began = minute()
    with tenancy.acting_for(ORG_A), pytest.raises(JobCaseUnfinished) as dropped:
        jobs.advance(ORG_A, job_id)
    assert dropped.value.why == "time" and dropped.value.kept == 0
    assert minute.since(began) < 60  # the minute was not waited
    said = str(dropped.value)
    assert f"a slice is one request, of {span(slice_time())}, and the case" in said
    assert "would have run past it with its agent's deadline still to come" in said
    assert "or set a shorter decision deadline (`MENDARI_DECISION_DEADLINE_S`)" in said
    assert account.answered == 1  # the case's first call, paid for once
    sent, priced = ledger(world.db)
    assert (sent, priced) == (2, 1)  # and counted: the call answered, the call turned away


class SecondCallTurnedAway:
    """A model account that turns away the second call it is asked, naming `seconds`, and
    answers every other call at once."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.calls = self.answered = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.calls == 2:
            return httpx.Response(429, headers={"retry-after": f"{self.seconds:g}"})
        self.answered += 1
        return httpx.Response(200, json=completion(even(request)))


def test_a_wait_for_the_account_leaves_the_case_a_first_try_of_a_wait_after_it(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """Re-check 8, R8-1's family: a wait for the account that the slice's time held with no
    room to spare left the case's next waits on the database nothing. The deadline here
    (278.5 s) leaves the first case 3 s of the slice's time for its own waits, and its second
    call is turned away for a second: waited, the case would have 2 s left for its next waits,
    less than a first try of a wait (2.5 s). It is not made: the case is dropped, its first
    call counted, and the answer says the slice's time (`time`). The code before the fix waited
    the second out, and the case's next count had what that wait left it."""
    account = SecondCallTurnedAway(1.0)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=2, deadline_s=278.5, clock=minute)
    job_id = a_job(jobs, world)
    room = slice_time() - store_jobs.SAVE_ROOM_S - 278.5
    assert room == 3.0 and 1.0 <= room < 1.0 + db_module.WAIT_ROOM_S
    with tenancy.acting_for(ORG_A), pytest.raises(JobCaseUnfinished) as dropped:
        jobs.advance(ORG_A, job_id)
    assert dropped.value.why == "time" and dropped.value.kept == 0
    assert account.calls == 2 and account.answered == 1  # its first call, paid for once


def test_every_wait_of_a_slice_on_its_database_ends_inside_its_time(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """Each wait of a slice on its database is given what the slice's time leaves after the
    case under way's agent side and its last steps' room: its reads before its first case, and
    each count of a call's budget, made before the call, with the agent's whole deadline still
    owed. A store too slow for that ends the slice at the case under way: the slice's time ran
    out (`OutOfTime`; `tests/test_slice_ends.py`). The code before the fix gave each its own
    bound only. A slice of one case here, so that the job's report, a step of its own that
    holds no claim, is not due."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    gateway(monkeypatch, Timed(minute, 1.0))  # each call a second of the agent's side
    given: dict[str, list[float | None]] = {"read": [], "count": []}
    version = type(world.client.app.state.agent_store).version  # type: ignore[attr-defined]
    consume_call = AuditStore.consume_call

    def read(self: Any, *args: Any, **kwargs: Any) -> Any:
        given["read"].append(db_module._left())
        return version(self, *args, **kwargs)

    def count(self: Any, *args: Any, **kwargs: Any) -> Any:
        given["count"].append(db_module._left())
        return consume_call(self, *args, **kwargs)

    jobs = jobs_on(world, deadline_s=270, calls_a_case=2, clock=minute)
    job_id = a_job(jobs, world)
    monkeypatch.setattr(type(jobs.agents), "version", read)
    monkeypatch.setattr(AuditStore, "consume_call", count)
    with tenancy.acting_for(ORG_A):
        shown = jobs.advance(ORG_A, job_id)
    assert shown["done"] >= 1
    # Before any case: what the slice's time leaves its last steps (290 s less 8.5 s).
    assert given["read"] and all(left is not None for left in given["read"]), given
    assert all(0 < left <= slice_time() - store_jobs.SAVE_ROOM_S for left in given["read"])  # type: ignore[operator]
    # Before each call: what is left once its agent's whole deadline is set aside (270 s).
    assert given["count"] and all(left is not None for left in given["count"]), given
    room = slice_time() - store_jobs.SAVE_ROOM_S - 270
    assert all(0 < left <= room for left in given["count"]), (given["count"], room)  # type: ignore[operator]
    # The case's second call comes after a second of the agent's side: what the agent is owed is
    # a second less, so the store's waits are given what they were (that second was not theirs).
    # On the test's clock, which the machine's own slowness between the two does not move.
    first, second = given["count"]
    assert abs(first - second) < 0.5, given["count"]  # type: ignore[operator]


def test_a_quota_alert_posted_from_a_slice_waits_no_longer_than_its_time_leaves(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """A call of a slice that reaches its organization's quota posts the quota's alert on its
    path (`server/app.py` `quota_alert`), a wait of Mendari's own. A webhook that says nothing
    held the call for the post's own timeout, which a slice's time did not hold, and a name that
    does not resolve for longer: the call waits for the post no longer than the slice's time
    leaves it, less a first try of a wait that its own waits after the post keep (re-check 8,
    R8-1: here, with a deadline of 277 s, 4.5 s left, and so 2 s), and the post goes on, on a
    thread of its own, and is recorded when it ends. The slice keeps its case."""
    from mendari import alerts as alerts_module

    gateway(monkeypatch, Timed(minute, 1.0))  # so that the slice's time is past after its case
    posted = threading.Event()
    let_go = threading.Event()

    def silent(url: str, **kwargs: Any) -> httpx.Response:
        posted.set()
        let_go.wait(30)
        raise httpx.ReadTimeout("said nothing")

    waited: list[float | None] = []  # how long the call is ready to wait for the post
    join = threading.Thread.join

    def joined(self: threading.Thread, timeout: float | None = None) -> None:
        if self.name == "mendari-quota-alert":
            waited.append(timeout)
        join(self, timeout)

    monkeypatch.setattr(threading.Thread, "join", joined)
    monkeypatch.setattr(alerts_module, "post_within", silent)
    alert = app_module.quota_alert(AlertSettings("https://alerts.example.org/hook"), world.db)
    jobs = jobs_on(world, deadline_s=277, quota=1, on_quota=alert, clock=minute)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)  # one case: the quota's one call
    job_id = a_job(jobs, world)
    try:
        with tenancy.acting_for(ORG_A):
            shown = jobs.advance(ORG_A, job_id)
    finally:
        let_go.set()
    assert posted.is_set() and shown["done"] == 1
    # The slice's time, 290 s, less its last steps' room, 8.5 s, less the deadline, 277 s: 4.5 s,
    # of which the post is waited for 2 s, a first try of a wait (2.5 s) kept after it. What the
    # call was ready to wait, on the test's clock: the slice's own work, however slow, is not it.
    assert len(waited) == 1 and waited[0] is not None, waited
    assert waited[0] == pytest.approx(2.0, abs=0.25)
    assert slice_time() - store_jobs.SAVE_ROOM_S - 277 - db_module.WAIT_ROOM_S == 2.0
    for _ in range(200):  # the post, let go, ends on its thread and is recorded
        if world.db.alert_deliveries():
            break
        time.sleep(0.05)
    (recorded,) = world.db.alert_deliveries()
    assert (recorded["event"], recorded["status"], recorded["last_error"]) == (
        "quota.reached",
        "pending",
        "ReadTimeout",
    )


def test_a_slice_that_has_not_the_time_for_one_case_starts_none_and_says_so(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where what a slice reads first leaves less of its time than one case may take with its
    last steps, it starts no case: nothing is decided or paid for, its claim is given back at
    once, and the call says so beside the job's progress, with the seconds to wait before
    advancing again (`retry_after`), as a call that found the slice held does. Here a slice's
    time is made 100 s, under the deadline of 120 s a case may take (on the code before the fix
    a slice decided one case at least, whatever its time)."""
    monkeypatch.setattr(store_jobs, "SLICE_REQUEST_S", 100.0, raising=False)
    job = _job(world, version=_copy(world), dataset={"name": "examples"})
    advance = f"/api/store/jobs/{job['id']}/advance"
    answer = world.client.post(advance, headers=_author(world))
    assert answer.status_code == 200, answer.text
    shown = answer.json()
    assert (shown["state"], shown["done"]) == ("running", 0), shown
    # A case's whole deadline, a first try of a wait for its own first waits (re-check 8,
    # R8-1), and the slice's last steps.
    case_s = 120 + db_module.WAIT_ROOM_S + store_jobs.SAVE_ROOM_S
    assert case_s == 131.0
    assert shown["short_s"] == int(-(-case_s // 1)) and shown["retry_after"] == 15
    assert "held" not in shown
    assert shown["detail"] == (
        "This call took the job's slice and started no case: a case may take 2 min 11 s with "
        "its first waits and the slice's last steps, and what the slice read first had left it "
        "less of its time than that (the server, or its database, was slow to answer). Nothing "
        "was decided or paid for, and the slice is free again. The job keeps the 0 of 12 cases "
        "it has decided. Advance it again in 15 s: it goes on from them."
    )
    with world.db._db.session(exclusive=False) as session:
        row = session.one("SELECT claim, claimed_until FROM store_jobs WHERE id = ?", (job["id"],))
    assert (row["claim"], row["claimed_until"]) == (None, None)  # given back: taken at once


# -- what a call that lost the slice says (re-check 7, n1) ----------------------------------------


@pytest.fixture
def model_world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    """A server whose organizations may run jobs on a model: 100 evaluation calls a day."""
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "eval_llm=100")
    yield from store_world(db_target, tmp_path, monkeypatch)


def test_a_call_whose_slice_decided_nothing_and_lost_the_job_says_so(
    model_world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that would have failed its job (its dataset changed since it was made) finds that
    another call holds the slice by then, and leaves the job to it: the call took the slice and
    decided no case, and says that, never that it did nothing (re-check 7, n1)."""
    world = model_world
    author = world.as_(ORG_A, "agent_author")
    made = world.client.post(
        "/api/store/jobs",
        json={"version": _copy(world), "dataset": {"name": "examples"}},
        headers=author,
    )
    job_id = made.json()["id"]

    def changed(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        until = (datetime.now(UTC) + timedelta(seconds=100)).isoformat()
        with world.db._db.session(exclusive=True) as db:
            db.all(
                "UPDATE store_jobs SET claim = 'another-call', claimed_until = ? WHERE id = ?",
                (until, job_id),
            )
        raise StoreError("the job's dataset changed since it was created")

    monkeypatch.setattr(JobStore, "_slice", changed)
    answer = world.client.post(f"/api/store/jobs/{job_id}/advance", headers=author)
    assert answer.status_code == 200, answer.text
    shown = answer.json()
    assert (shown["state"], shown["done"], shown["lost"], shown["held"]) == ("running", 0, 0, True)
    assert shown["detail"] == (
        "This call took the job's slice and decided no case: another call took the slice "
        f"meanwhile, and that call's claim ends in {shown['held_s']} s at the latest. The job "
        "keeps the 0 of 12 cases it has decided. Advance it again in 15 s: it goes on once the "
        "slice is free."
    )


def test_a_call_whose_slice_lost_a_job_that_has_ended_names_no_wait(
    model_world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the call that took the slice has ended the job by then, the job's end is the answer:
    `lost` says what this call decided and could not keep, and no words of a wait or of advancing
    again are said of a job that is over."""
    world = model_world
    gateway(monkeypatch, Account(1000))
    author = world.as_(ORG_A, "agent_author")
    made = world.client.post(
        "/api/store/jobs",
        json={"version": _copy(world), "dataset": {"name": "examples"}, "variants": LLM},
        headers=author,
    )
    job_id = made.json()["id"]
    real = JobStore._slice

    def outlived(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        part = real(self, *args, **kwargs)
        with world.db._db.session(exclusive=True) as db:  # another call ended the job meanwhile
            db.all(
                "UPDATE store_jobs SET state = 'failed', error = 'ended elsewhere', claim = NULL, "
                "claimed_until = NULL WHERE id = ?",
                (job_id,),
            )
        return part

    monkeypatch.setattr(JobStore, "_slice", outlived)
    answer = world.client.post(f"/api/store/jobs/{job_id}/advance", headers=author)
    assert answer.status_code == 200, answer.text
    shown = answer.json()
    assert (shown["state"], shown["lost"]) == ("failed", CASES)
    assert not {"held", "held_s", "retry_after", "detail"} & set(shown)


@pytest.mark.parametrize("the_other_call", ["holds it", "has ended it"])
def test_a_call_whose_slice_lost_the_job_says_what_it_decided_and_that_its_calls_count(
    model_world: Store, monkeypatch: pytest.MonkeyPatch, the_other_call: str
) -> None:
    """Re-check 7's n1, through the route, on a model. A call whose own slice ran past its claim
    (which its claim's time now holds every wait of, so only a machine too loaded to run it gets
    here: made so by hand) finds, as it saves its cases, that another call took the slice. It
    decided cases, and their calls were made, paid for and counted; it kept none. It was told
    "Another call holds this job's slice, so this one did nothing". It says what it did, that
    what its calls used is counted and those cases will be paid for again, who holds the slice
    and until when, or that it is free now. "Did nothing" is said only from a first look."""
    world = model_world
    account = Account(1000)
    gateway(monkeypatch, account)
    author = world.as_(ORG_A, "agent_author")
    made = world.client.post(
        "/api/store/jobs",
        json={"version": _copy(world), "dataset": {"name": "examples"}, "variants": LLM},
        headers=author,
    )
    assert made.status_code == 201, made.text
    job_id = made.json()["id"]
    real = JobStore._slice

    def outlived(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        part = real(self, *args, **kwargs)
        until = None
        if the_other_call == "holds it":
            until = (datetime.now(UTC) + timedelta(seconds=100)).isoformat()
        with world.db._db.session(exclusive=True) as db:
            db.all(
                "UPDATE store_jobs SET claim = ?, claimed_until = ? WHERE id = ?",
                ("another-call" if until else None, until, job_id),
            )
        return part

    monkeypatch.setattr(JobStore, "_slice", outlived)
    answer = world.client.post(f"/api/store/jobs/{job_id}/advance", headers=author)
    assert answer.status_code == 200, answer.text
    shown = answer.json()
    assert "did nothing" not in str(shown.get("detail")), shown.get("detail")
    assert (shown["done"], shown["lost"]) == (0, CASES) and account.answered == CASES
    assert world.db.org_usage(ORG_A)["eval_llm"] == CASES and ledger(world.db) == (CASES, CASES)
    lost = (
        f"This call decided {CASES} cases of the job and could not keep them: its slice ran past "
        "its claim, and another call took the slice meanwhile, and "
    )
    paid = (
        "What their calls used is counted, and those cases are decided again, their calls paid "
        f"for again, as the job goes on. The job keeps the 0 of {CASES} cases it has decided. "
    )
    if the_other_call == "holds it":
        assert shown["held"] is True and 90 <= shown["held_s"] <= 100
        assert shown["retry_after"] == 15
        assert shown["detail"] == (
            f"{lost}that call's claim ends in {shown['held_s']} s at the latest. {paid}"
            "Advance it again in 15 s: it goes on once the slice is free."
        )
    else:
        assert not {"held", "held_s", "retry_after"} & set(shown)
        free = "Advance it again: the slice is free."
        assert shown["detail"] == f"{lost}has ended it since. {paid}{free}"
