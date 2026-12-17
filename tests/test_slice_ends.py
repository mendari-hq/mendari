# SPDX-License-Identifier: Apache-2.0
"""A slice never throws away a case it decided whole (re-check 8, R8-1 and R8-2; ADR-0029, point
4), held over every way a slice can end early, through the route, on both databases.

A job's slice decides cases one after another and keeps their figures with the job. Something
may end it before its time: its model account's rate limit, its own time (a wait on its
database that what is left of the slice cannot hold), a store busy past its own bound, a stop's
drain, every connection to the services it calls in use, its host short of what a connection
needs, a daily count it keeps run out, its own way out failing, its own account refused, or the
save of its cases. Before, every way but the account's limit threw away every case the slice had
decided whole and paid for, and answered a `503` with a `Retry-After`, which the console sends
again by itself: the next slice decided those cases again and paid for their calls again,
unasked (R8-2). And the case a slice began at the edge of its time had no room for its own first
wait on the database, so another count holding the day's row for 20 ms cut the slice as a busy
store's (R8-1).

The rule, for every way:

- the cases the slice decided whole before the one under way are kept, and only that case is
  dropped, what its calls used counted (a save that cannot complete keeps none: that is what
  it is);
- no answer invites a resend that would pay again: where advancing again pays again for calls
  already paid (a case under way part-way through, cases a save could not keep), the answer
  carries no `Retry-After`, and its words say what advancing again pays for; a slice ended early
  that paid for nothing it cannot keep keeps its `Retry-After` where its cause has one;
- the slice's own time is not a busy store: at a case's first call it ends the slice with a
  wait to ask again (a `200` with `short_s`), part-way through `JobCaseUnfinished`, never
  "the database was busy".

Each way is set up as it happens (a real lock held on the day's rows past the store's own bound,
or past what the slice's time leaves; a stop begun as a count is made; the account's or its
transport's own failure), on a job of the triage fixture's 12 examples, each case three model
calls (the router asked twice, `repeat`, and the screen once), so that a case can be cut at its
first call or part-way through. Then a person advances the job to its end: the account is paid
for each case's calls once, but for the calls of a case dropped part-way, which that person's
own advance pays for again."""

from __future__ import annotations

import ast
import errno
import math
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import settings
from mendari.core import clock as day_clock
from mendari.core import decision as decision_module
from mendari.core.audit import AuditStore
from mendari.core.db import WAIT_ROOM_S
from mendari.core.decision import CallBudget
from mendari.errors import StoreBusy
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline
from mendari.providers.llm import LlmProvider
from tests.conftest import ROOT, security_lines
from tests.test_account_pace import Clock
from tests.test_job_claim import minute  # noqa: F401 (a fixture)
from tests.test_job_steps import always_busy
from tests.test_rate_limit_cost import LLM, ledger, unhurried_patterns
from tests.test_store_jobs import _copy
from tests.test_store_uploads import ORG_A, Store, store_world
from tests.test_usage_ledger import completion, even, gateway

CASES = 12
CALLS_A_CASE = 3  # the router asked twice (`repeat`), and the screen once
ADVANCE = "/api/store/jobs/{}/advance"


@pytest.fixture(autouse=True)
def serving(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The process serves before and after each test (a stop is the test's own). And a store
    version's checks have the processor time `tests/test_rate_limit_cost.py` gives them, so that
    a garbage collection on the deciding thread decides no case without its calls."""
    monkeypatch.setattr(deadline, "_STOP", None)
    monkeypatch.setattr(decision_module, "time_budget", unhurried_patterns)
    yield
    deadline._STOP = None


class Account:
    """The deployment's model account: it answers each call, priced, each taking `seconds` of
    `clock` where one is given; the `n`th first does what `at[n]` says (an answer of its own, a
    refusal, or a transport's failure raised). `answered` counts the calls it answered, which
    it bills."""

    def __init__(self, clock: Clock | None = None, seconds: float = 0.0) -> None:
        self.clock, self.seconds = clock, seconds
        self.lock = threading.Lock()
        self.calls = 0
        self.answered = 0
        self.at: dict[int, Callable[[httpx.Request], httpx.Response | None]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.calls += 1
            act = self.at.pop(self.calls, None)
        if act is not None:
            answer = act(request)
            if answer is not None:
                return answer
        if self.clock is not None:
            self.clock.sleep(self.seconds)
        with self.lock:
            self.answered += 1
        return httpx.Response(200, json=completion(even(request)))


class Counts:
    """Each count of a call's budget and quota (`AuditStore.consume_call`), the `n`th made as
    `at[n]` says (`count` makes the count itself)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made = 0
        self.at: dict[int, Callable[[Callable[[], Any]], Any]] = {}
        real = AuditStore.consume_call

        def count(store: AuditStore, *args: Any, **kwargs: Any) -> Any:
            self.made += 1
            act = self.at.pop(self.made, None)
            if act is None:
                return real(store, *args, **kwargs)
            return act(lambda: real(store, *args, **kwargs))

        monkeypatch.setattr(AuditStore, "consume_call", count)


def held_for(
    store: AuditStore, seconds: float, org: str = ORG_A
) -> Callable[[Callable[[], Any]], Any]:
    """A count made while another transaction holds the day's rows of the deployment's `llm`
    budget and of `org`'s `eval_llm` quota for `seconds`: another decision's count of its own
    call, on the deployment's one row for the day."""

    def act(count: Callable[[], Any]) -> Any:
        holding = threading.Event()

        def another_count() -> None:
            day = day_clock.today().isoformat()
            with store._db.atomic() as db:
                db.all(
                    "INSERT INTO org_usage (day, org, metric, count) VALUES (?, ?, ?, 0) "
                    "ON CONFLICT (day, org, metric) DO UPDATE SET count = org_usage.count",
                    (day, org, "eval_llm"),
                )
                db.all(
                    "INSERT INTO provider_usage (day, provider, calls) VALUES (?, ?, 0) "
                    "ON CONFLICT (day, provider) DO UPDATE SET calls = provider_usage.calls",
                    (day, "llm"),
                )
                holding.set()
                time.sleep(seconds)

        other = threading.Thread(target=another_count)
        other.start()
        assert holding.wait(10)
        try:
            return count()
        finally:
            other.join(seconds + 10)

    return act


def stopped_as_counted(drain_s: float) -> Callable[[Callable[[], Any]], Any]:
    """A count made as the process is told to stop, its drain ending `drain_s` from then: the
    call is not made (`refuse_if_cut`, after the count)."""

    def act(count: Callable[[], Any]) -> Any:
        deadline.stop_by(time.monotonic() + drain_s)
        return count()

    return act


def stopped_as_answered(drain_s: float) -> Callable[[httpx.Request], None]:
    """A call answered as the process is told to stop, its drain ending `drain_s` from then (a
    drain that ended already, where `drain_s` is less than nothing)."""

    def act(request: httpx.Request) -> None:
        deadline.stop_by(time.monotonic() + drain_s)

    return act


def raised(error: Exception) -> Callable[[httpx.Request], None]:
    def act(request: httpx.Request) -> None:
        raise error

    return act


def host_short() -> Callable[[httpx.Request], None]:
    """The host refused the call a file descriptor, as a connection's every address met it."""

    def act(request: httpx.Request) -> None:
        raise httpx.ConnectError("too many open files") from OSError(errno.EMFILE, "EMFILE")

    return act


def answered(status: int, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(status, headers=headers)


@dataclass
class Way:
    """One way a slice ends early, and what the rule makes of it. The case cut is the third
    (`case`, calls 7 to 9), at its `first` call or its second (part-way: its first answered and
    paid for), unless the way says otherwise. `kept`: the cases the slice keeps; `status`, its
    answer's; `again`: whether that answer carries a `Retry-After`; `error`: its error code
    (None: a `200`); `lost`: the calls answered and paid for that the next advance pays for
    again (a case dropped part-way: 1; none at a first call); `said`: what its words say."""

    name: str
    status: int
    again: bool
    error: str | None
    lost: int
    said: tuple[str, ...]
    kept: int = 2
    set_up: Callable[[pytest.MonkeyPatch], None] = lambda monkeypatch: None
    account: Callable[[Account], None] = lambda account: None
    counts: Callable[[Counts, AuditStore, str], None] = lambda counts, store, org: None
    on_its_clock: bool = False  # the slice's own time: a job's clock the test moves
    keep: Any = None  # the slice's save, where the way replaces it
    variants: dict[str, str] | None = field(default_factory=lambda: dict(LLM))
    after: Callable[[pytest.MonkeyPatch], None] = lambda monkeypatch: None  # once it is answered


KEPT_2 = "The 2 cases it decided before that one are kept."
PAYS_AGAIN = (
    "That case had calls paid for: advanced again, the job decides it again from its first call "
    "and pays for those calls again, so nothing advances it by itself."
)
NOTHING_PAID = "Nothing of that case was paid for."
BUSY_AGAIN = "Advance the job again in a moment."
JOB_KEEPS_2 = (
    "The job keeps the 2 of 12 cases it has decided: advanced again, it goes on from them."
)
FIRST, PART_WAY = 7, 8  # the third case's first call, and its second


def short_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store's own bound on a lock's wait, 0.2 s: a row held 2 s is a store busy past it."""
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.2")


def quota(calls: int) -> Callable[[pytest.MonkeyPatch], None]:
    def set_up(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", f"eval_llm={calls}")

    return set_up


def quota_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its organization's `eval_llm` quota raised, as an administrator raises it: each slice's
    decisions count against it from their next slice on (`CallBudget.for_evaluation`)."""
    evaluating = CallBudget.for_evaluation

    def raised_quota(self: CallBudget) -> CallBudget:
        made = evaluating(self)
        made.org_limits["eval_llm"] = 1000
        return made

    monkeypatch.setattr(CallBudget, "for_evaluation", raised_quota)


def at_the_edge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The longest decision deadline a deployment may set (270 s): a slice begins cases in its
    first 9 s only, each case here 3 s of the test's clock, so the fourth begins at 9 s, its own
    first waits left a first try's room, 2.5 s."""
    monkeypatch.setattr(settings, "decision_deadline_s", lambda: 270.0)


def no_room_but_the_first_case_s(deadline_s: float) -> Callable[[pytest.MonkeyPatch], None]:
    """A decision deadline that leaves a slice's first case no more than a first try's room for
    its own waits (at 279 s: 290 less 8.5 and 279, 2.5 s)."""

    def set_up(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "decision_deadline_s", lambda: deadline_s)

    return set_up


def a_second(monkeypatch: pytest.MonkeyPatch) -> None:
    """A decision deadline of a second, so that a save refused every time is tried for a second
    and not two minutes (it is tried while its decisions' deadline allows)."""
    monkeypatch.setattr(settings, "decision_deadline_s", lambda: 1.0)


WAYS = [
    Way(
        "the account's limit at a case's first call",
        status=200,
        again=False,
        error=None,
        lost=0,
        said=("keeps the 2 of 12 cases", "turned its next case's first call away"),
        account=lambda account: account.at.update(
            {FIRST: answered(429, **{"retry-after": "3600"})}
        ),
    ),
    Way(
        "the account's limit part-way through a case",
        status=429,
        again=False,
        error="JobCaseUnfinished",
        lost=1,
        said=("pays for those calls again, so nothing advances it by itself", "keeps the 2 of 12"),
        account=lambda account: account.at.update(
            {PART_WAY: answered(429, **{"retry-after": "3600"})}
        ),
    ),
    Way(
        "the slice's own time at a case's first call",
        status=200,
        again=False,
        error=None,
        lost=0,
        kept=3,
        said=("kept 3 cases, and its time ran out while its next case waited for the database",),
        set_up=at_the_edge,
        counts=lambda counts, store, org: counts.at.update({10: held_for(store, 3.0, org)}),
        on_its_clock=True,
    ),
    Way(
        "the slice's own time part-way through a case",
        status=503,
        again=False,
        error="JobCaseUnfinished",
        lost=1,
        kept=3,
        said=(
            "the slice's own time ran out while the case waited for the database part-way",
            "The 3 cases this slice decided before it are kept.",
            "pays for those calls again, so nothing advances it by itself",
        ),
        set_up=at_the_edge,
        counts=lambda counts, store, org: counts.at.update({11: held_for(store, 3.0, org)}),
        on_its_clock=True,
    ),
    Way(
        "the slice's own time at its first case's first call",
        # The deadline leaves the first case a first try's room, 2.5 s, and the count of its
        # first call is held 3 s: the slice decided no case, and nothing of this one was paid.
        status=200,
        again=False,
        error=None,
        lost=0,
        kept=0,
        said=("This call took the job's slice, and its time ran out while its next case",),
        set_up=no_room_but_the_first_case_s(279.0),
        counts=lambda counts, store, org: counts.at.update({1: held_for(store, 3.0, org)}),
        on_its_clock=True,
    ),
    Way(
        "the slice's own time part-way through its first case",
        status=503,
        again=False,
        error="JobCaseUnfinished",
        lost=1,
        kept=0,
        said=(
            "the slice's own time ran out while the case waited for the database part-way",
            "This slice had decided no case before it.",
        ),
        set_up=no_room_but_the_first_case_s(279.0),
        counts=lambda counts, store, org: counts.at.update({2: held_for(store, 3.0, org)}),
        on_its_clock=True,
    ),
    Way(
        "a store busy past its own bound at a case's first call",
        status=503,
        again=True,
        error="EvaluationUnrecorded",
        lost=0,
        said=("the database was busy", KEPT_2, NOTHING_PAID, BUSY_AGAIN, JOB_KEEPS_2),
        set_up=short_lock,
        counts=lambda counts, store, org: counts.at.update({FIRST: held_for(store, 2.0, org)}),
    ),
    Way(
        "a store busy past its own bound part-way through a case",
        status=503,
        again=False,
        error="EvaluationUnrecorded",
        lost=1,
        said=("the database was busy", KEPT_2, PAYS_AGAIN, BUSY_AGAIN, JOB_KEEPS_2),
        set_up=short_lock,
        counts=lambda counts, store, org: counts.at.update({PART_WAY: held_for(store, 2.0, org)}),
    ),
    Way(
        "a stop at a case's first call",
        status=503,
        again=True,
        error="EvaluationCut",
        lost=0,
        said=("told to stop", KEPT_2, NOTHING_PAID, JOB_KEEPS_2),
        counts=lambda counts, store, org: counts.at.update({FIRST: stopped_as_counted(30)}),
    ),
    Way(
        "a stop part-way through a case",
        status=503,
        again=False,
        error="EvaluationCut",
        lost=1,
        said=("told to stop", KEPT_2, PAYS_AGAIN, JOB_KEEPS_2),
        counts=lambda counts, store, org: counts.at.update({PART_WAY: stopped_as_counted(30)}),
    ),
    Way(
        "a stop whose drain the case under way ends inside",
        # The second case's last call is answered as the stop begins, and the case returns
        # before the drain ends: it is whole, and the slice ends before its next case.
        status=503,
        again=True,
        error="EvaluationCut",
        lost=0,
        said=("cut short before its next case", "The 2 cases it decided are kept.", JOB_KEEPS_2),
        account=lambda account: account.at.update({6: stopped_as_answered(30)}),
    ),
    Way(
        "a stop whose drain ends before the case under way returns",
        # The drain had ended when the second case's last call returned: that case's calls may
        # have been cut at the drain's end, so it is not kept; its three calls were paid for.
        status=503,
        again=False,
        error="EvaluationCut",
        lost=3,
        kept=1,
        said=("The 1 case it decided before that one is kept.", PAYS_AGAIN),
        account=lambda account: account.at.update({6: stopped_as_answered(-1)}),
    ),
    Way(
        "connections all in use at a case's first call",
        status=503,
        again=True,
        error="EvaluationCut",
        lost=0,
        said=("connections", KEPT_2, NOTHING_PAID, JOB_KEEPS_2),
        account=lambda account: account.at.update({FIRST: raised(httpx.PoolTimeout("all in use"))}),
    ),
    Way(
        "connections all in use part-way through a case",
        status=503,
        again=False,
        error="EvaluationCut",
        lost=1,
        said=("connections", KEPT_2, PAYS_AGAIN, JOB_KEEPS_2),
        account=lambda account: account.at.update(
            {PART_WAY: raised(httpx.PoolTimeout("all in use"))}
        ),
    ),
    Way(
        "a host short of resources at a case's first call",
        status=503,
        again=True,
        error="EvaluationCut",
        lost=0,
        said=("open files", KEPT_2, NOTHING_PAID, JOB_KEEPS_2),
        account=lambda account: account.at.update({FIRST: host_short()}),
    ),
    Way(
        "a host short of resources part-way through a case",
        status=503,
        again=False,
        error="EvaluationCut",
        lost=1,
        said=("open files", KEPT_2, PAYS_AGAIN, JOB_KEEPS_2),
        account=lambda account: account.at.update({PART_WAY: host_short()}),
    ),
    Way(
        "a daily count run out at a case's first call",
        status=429,
        again=True,
        error="EvaluationCut",
        lost=0,
        said=("daily eval_llm quota", KEPT_2, NOTHING_PAID, JOB_KEEPS_2),
        set_up=quota(FIRST - 1),
        after=quota_raised,
    ),
    Way(
        "a daily count run out part-way through a case",
        status=429,
        again=False,
        error="EvaluationCut",
        lost=1,
        said=("daily eval_llm quota", KEPT_2, PAYS_AGAIN, JOB_KEEPS_2),
        set_up=quota(PART_WAY - 1),
        after=quota_raised,
    ),
    Way(
        "its way out failing at a case's first call",
        status=503,
        again=False,  # asked again soon, it fails the same until someone sets it right
        error="EvaluationCut",
        lost=0,
        said=("way out", KEPT_2, NOTHING_PAID, JOB_KEEPS_2),
        account=lambda account: account.at.update(
            {FIRST: raised(httpx.UnsupportedProtocol("no such scheme"))}
        ),
    ),
    Way(
        "its own account refused part-way through a case",
        status=503,
        again=False,
        error="EvaluationCut",
        lost=1,
        said=("key or token", KEPT_2, PAYS_AGAIN, JOB_KEEPS_2),
        account=lambda account: account.at.update({PART_WAY: answered(401)}),
    ),
    Way(
        "a save that cannot complete",
        # Every case of the slice decided, and its save refused each time it is tried: none of
        # them is kept, and the person's next advance pays for all their calls again.
        status=503,
        again=False,
        error="EvaluationUnrecorded",
        lost=CASES * CALLS_A_CASE,
        kept=0,
        said=(
            "decided 12 cases and could not keep them",
            "Their calls were paid for: advanced again, the job decides those cases again",
            "The job keeps the 0 of 12 cases",
        ),
        set_up=a_second,
        keep=always_busy,
    ),
    Way(
        "a save that cannot complete, nothing paid for",
        # The version's own variants are rules: nothing was paid for, so the refusal may be
        # sent again by itself, and that pays for nothing.
        status=503,
        again=True,
        error="EvaluationUnrecorded",
        lost=0,
        kept=0,
        said=("decided 12 cases and could not keep them", "Nothing of them was paid for"),
        set_up=a_second,
        keep=always_busy,
        variants=None,
    ),
]


def three_calls_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each case is three model calls: the router asked twice (`repeat`), then the screen."""
    made = LlmProvider.__init__

    def repeated(self: LlmProvider, *args: Any, **kwargs: Any) -> None:
        made(self, *args, **kwargs)
        if self.info.slot == "router":
            self.settings = self.settings.model_copy(update={"repeat": 2})

    monkeypatch.setattr(LlmProvider, "__init__", repeated)


@contextmanager
def the_world(
    way: Way, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> Iterator[tuple[Store, Account, Counts]]:
    """A server whose organizations may run jobs on a model, set up as `way` needs it."""
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "eval_llm=1000")
    way.set_up(monkeypatch)
    if way.on_its_clock:
        made = JobStore.__init__

        def on_the_test_s_clock(self: JobStore, *args: Any, **kwargs: Any) -> None:
            made(self, *args, **{**kwargs, "clock": clock})

        monkeypatch.setattr(JobStore, "__init__", on_the_test_s_clock)
    account = Account(clock, 1.0) if way.on_its_clock else Account()
    gateway(monkeypatch, account)
    three_calls_a_case(monkeypatch)
    counts = Counts(monkeypatch)
    with contextmanager(store_world)(db_target, tmp_path, monkeypatch) as world:
        yield world, account, counts


@pytest.mark.parametrize("way", WAYS, ids=[way.name for way in WAYS])
def test_a_slice_never_throws_away_a_case_it_decided_whole(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    way: Way,
) -> None:
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, account, counts):
        author = world.as_(ORG_A, "agent_author")
        body: dict[str, Any] = {"version": _copy(world), "dataset": {"name": "examples"}}
        if way.variants is not None:
            body["variants"] = way.variants
        made = world.client.post("/api/store/jobs", json=body, headers=author)
        assert made.status_code == 201, made.text
        job_id = made.json()["id"]
        way.account(account)
        way.counts(counts, world.db, ORG_A)
        saves = JobStore._keep
        if way.keep is not None:
            monkeypatch.setattr(JobStore, "_keep", way.keep)

        first = world.client.post(ADVANCE.format(job_id), headers=author)
        deadline._STOP = None  # the process serves again (another instance, after a stop)
        if way.keep is not None:
            monkeypatch.setattr(JobStore, "_keep", saves)  # the store takes the save again
        way.after(monkeypatch)
        said = first.json()
        detail = str(said.get("detail", ""))
        shown = world.client.get(f"/api/store/jobs/{job_id}", headers=author).json()
        paid_first, sent_first = account.answered, ledger(world.db)[0]

        # The cases decided whole before the case under way are kept, and only that case is not.
        assert shown["done"] == way.kept, (shown, said)
        assert "claim" not in shown and "claimed_until" not in shown
        # The answer says what is true: its status and words, and a `Retry-After` only where
        # sending it again pays for nothing already paid.
        assert first.status_code == way.status, first.text
        assert ("retry-after" in first.headers) == way.again, (first.headers, said)
        assert bool(said.get("paid_again")) == (way.lost > 0), (way.lost, said)
        if way.error is None:
            assert said.get("error") is None and int(said["retry_after"]) > 0, said
            assert "ran_out" not in said and "kept_now" not in said  # the store's, not the API's
        else:
            assert said["error"] == way.error, said
        if way.on_its_clock and way.status == 200:  # what a case may take, as a short slice says
            took = settings.decision_deadline_s() + WAIT_ROOM_S + store_jobs.SAVE_ROOM_S
            assert said["short_s"] == math.ceil(took) and said["state"] == "running", said
        for words in way.said:
            assert words in detail, (words, detail)
        assert "none of its cases was kept" not in detail
        if way.on_its_clock:  # the slice's own time is not a busy store
            assert "database was busy" not in detail and "Busy" not in (said.get("error") or "")
        # What every call made used is counted: the calls the account answered, and at most the
        # one the deployment stopped (counted as sent by its case's meter, and not made).
        assert paid_first <= sent_first <= paid_first + 1, (paid_first, sent_first)

        # Where advancing again pays for calls already paid (re-check 9, R9-1), an unconfirmed
        # advance is refused with the same refusal and decides nothing (and emits no second
        # `eval.unrecorded` event); only an advance with `{"pay_again": true}` goes on.
        if way.lost > 0:
            with world.db._db.session(exclusive=False) as db:
                row = db.one("SELECT claim, claimed_until FROM store_jobs WHERE id = ?", (job_id,))
            assert row is not None
            assert row["claimed_until"] is None and str(row["claim"]).startswith("paused:"), row
            capsys.readouterr()
            for payload in (None, {}, {"pay_again": False}):
                unconfirmed = (
                    world.client.post(ADVANCE.format(job_id), headers=author)
                    if payload is None
                    else world.client.post(ADVANCE.format(job_id), json=payload, headers=author)
                )
                assert unconfirmed.status_code == way.status, unconfirmed.text
                assert "retry-after" not in unconfirmed.headers
                refused = unconfirmed.json()
                assert refused["error"] == way.error, refused
                assert refused["detail"] == detail, (refused["detail"], detail)
                assert refused["paid_again"] is True, refused
                assert account.answered == paid_first
            logged = [
                line
                for line in security_lines(capsys.readouterr().out)
                if line["event"] == "eval.unrecorded"
            ]
            assert logged == [], logged

        # Then a person advances the job to its end (confirming `pay_again` once where needed):
        # every case's calls are paid for once, but those of a case dropped part-way, which that
        # person's own confirmed advance pays for again.
        confirm = way.lost > 0
        for _ in range(60):
            again = (
                world.client.post(ADVANCE.format(job_id), json={"pay_again": True}, headers=author)
                if confirm
                else world.client.post(ADVANCE.format(job_id), headers=author)
            )
            confirm = False
            assert again.status_code == 200, again.text
            if again.json()["state"] == "done":
                break
        assert again.json()["state"] == "done", again.json()
        calls = CASES * CALLS_A_CASE if way.variants is not None else 0
        assert account.answered == calls + way.lost, (account.answered, calls, way.lost)
        assert way.lost == 0 or not way.again  # no paid call is sent again unasked


def test_the_slice_s_own_time_is_said_as_such_in_the_security_log(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A slice whose own time ran out part-way through a case says so in the security log
    (`eval.unrecorded`, `time`), never as a busy store's wait or the account's rate limit."""
    (way,) = [way for way in WAYS if way.name == "the slice's own time part-way through a case"]
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, _, counts):
        author = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}, "variants": LLM}
        made = world.client.post("/api/store/jobs", json=body, headers=author)
        way.counts(counts, world.db, ORG_A)
        capsys.readouterr()
        first = world.client.post(ADVANCE.format(made.json()["id"]), headers=author)
        assert first.status_code == 503 and first.json()["error"] == "JobCaseUnfinished"
        said = [
            line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"
        ]
        assert [(line["event"], line["reason"]) for line in said] == [("eval.unrecorded", "time")]


def test_a_case_its_slice_s_time_ended_says_the_calls_it_could_not_count(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The slice's own time ran out part-way through its first case, and the usage ledger then
    refused what that case's calls used, as a store that slow may: the refusal says how many
    calls could not be counted, in its words and in the security log's count, as every refusal
    of a case whose usage was not kept says it."""
    (way,) = [w for w in WAYS if w.name == "the slice's own time part-way through its first case"]
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, account, counts):
        author = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}, "variants": LLM}
        made = world.client.post("/api/store/jobs", json=body, headers=author)
        way.counts(counts, world.db, ORG_A)
        writes = AuditStore.add_usage

        def refused(store: AuditStore, *args: Any, **kwargs: Any) -> None:
            raise StoreBusy("lock")

        monkeypatch.setattr(AuditStore, "add_usage", refused)
        capsys.readouterr()
        first = world.client.post(ADVANCE.format(made.json()["id"]), headers=author)
        monkeypatch.setattr(AuditStore, "add_usage", writes)
        assert first.status_code == 503 and first.json()["error"] == "JobCaseUnfinished"
        assert account.answered == 1  # the case's first call, answered and paid for
        assert "could not be counted either (1 call)" in first.json()["detail"]
        said = [
            line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"
        ]
        assert [(line["event"], line["reason"], line["count"]) for line in said] == [
            ("eval.unrecorded", "time", 1)
        ]
        # The pause marker stored by `_release` must reflect the `unkept` count computed BEFORE
        # releasing the claim (not 0).
        follow = world.client.post(ADVANCE.format(made.json()["id"]), json={}, headers=author)
        assert follow.status_code == 503 and follow.json()["detail"] == first.json()["detail"]
        assert "could not be counted either (1 call)" in follow.json()["detail"]


REFUSALS = {"cut_refusal", "EvaluationUnrecorded", "EvaluationCut"}


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ("store_jobs", ["EvaluationUnrecorded", "EvaluationUnrecorded", "cut_refusal"]),
        ("_job_steps", ["EvaluationUnrecorded", "cut_refusal"]),
    ],
)
def test_every_refusal_of_a_slice_says_it_in_the_job_s_own_words(
    module: str, expected: list[str]
) -> None:
    """Every first or replayed refusal of a slice (`cut_refusal`,
    `EvaluationUnrecorded`, `EvaluationCut` with `work="slice"`) is given its words (`said`:
    `errors.slice_cut`, `slice_unkept`): the words a refusal of the work in general would have
    ("none of its cases was kept", once) are never a slice's."""
    tree = ast.parse((ROOT / "src" / "mendari" / "evals" / f"{module}.py").read_text())
    made = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in REFUSALS
    ]
    assert sorted(getattr(node.func, "id", "") for node in made) == expected
    for node in made:
        named = {keyword.arg: keyword.value for keyword in node.keywords}
        work = named.get("work")
        assert isinstance(work, ast.Constant) and work.value == "slice"
        assert "said" in named and "paid_again" in named


def test_a_stop_after_a_slice_s_last_case_writes_the_job_s_report(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
) -> None:
    """A stop that came as the job's last case was answered, its decision returning before the
    drain ended: every case was decided whole, so nothing was cut, and the report, the job's
    next step, is written then, where the slice said it was "cut short before its next case"
    (there was none) and left the report to the next call."""
    way = Way("a stop as the job's last case is answered", status=200, again=False, error=None,
              lost=0, said=())  # fmt: skip
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, account, _):
        author = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}, "variants": LLM}
        made = world.client.post("/api/store/jobs", json=body, headers=author)
        account.at.update({CASES * CALLS_A_CASE: stopped_as_answered(30)})
        first = world.client.post(ADVANCE.format(made.json()["id"]), headers=author)
        deadline._STOP = None
        assert first.status_code == 200, first.text
        job = first.json()
        assert (job["state"], job["done"]) == ("done", CASES) and job["report_id"], job
        assert account.answered == CASES * CALLS_A_CASE  # each call paid for once


# -- two callers, confirmation, and pause-marker invariants (re-check 9, R9-1) --------------------


@pytest.mark.parametrize(
    "cut",
    ["account-limit", "connections", "save-busy", "slice-time"],
)
def test_a_held_caller_is_refused_after_the_other_slice_drops_a_paid_case(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    cut: str,
) -> None:
    """Re-check 9's R9-1, through the route on both databases. Caller A advances a job; while A's
    slice runs, caller B (a second window, a colleague, or a second press after a lost response)
    advances it too and is answered `held` (15 s). A's slice then drops a case with paid calls
    (or cannot save its paid cases). B's automatic follow-up (`{}`) is refused with the exact
    same refusal, no `Retry-After`, `paid_again: true`, zero extra calls, and no duplicate
    `eval.unrecorded` event; only an explicit `{"pay_again": true}` goes on and finishes paying
    once."""
    way_name = {
        "account-limit": "the account's limit part-way through a case",
        "connections": "connections all in use part-way through a case",
        "save-busy": "a save that cannot complete",
        "slice-time": "the slice's own time part-way through a case",
    }[cut]
    (way,) = [w for w in WAYS if w.name == way_name]
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, account, counts):
        author = world.as_(ORG_A, "agent_author")
        colleague = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}, "variants": way.variants}
        made = world.client.post("/api/store/jobs", json=body, headers=author)
        assert made.status_code == 201, made.text
        job_id = made.json()["id"]
        b_first: dict[str, Any] = {}

        def press_b() -> None:
            answer = world.client.post(ADVANCE.format(job_id), json={}, headers=colleague)
            b_first["status"] = answer.status_code
            b_first["body"] = answer.json()

        def b_while_a_runs(then: Callable[[], Any]) -> Any:
            pressing = threading.Thread(target=press_b)
            pressing.start()
            pressing.join(60)
            return then()

        if cut == "account-limit":
            account.at[PART_WAY] = lambda req: b_while_a_runs(
                lambda: httpx.Response(429, headers={"retry-after": "3600"})
            )
        elif cut == "connections":
            account.at[PART_WAY] = lambda req: b_while_a_runs(
                lambda: (_ for _ in ()).throw(httpx.PoolTimeout("all in use"))
            )
        elif cut == "save-busy":
            saves = JobStore._keep

            def busy_save(self: JobStore, *args: Any, **kwargs: Any) -> Any:
                if not b_first:
                    b_while_a_runs(lambda: None)
                raise StoreBusy("lock")

            monkeypatch.setattr(JobStore, "_keep", busy_save)
        else:
            counts.at[11] = lambda count: b_while_a_runs(
                lambda: held_for(world.db, 3.0, ORG_A)(count)
            )

        a = world.client.post(ADVANCE.format(job_id), json={}, headers=author)
        if cut == "save-busy":
            monkeypatch.setattr(JobStore, "_keep", saves)
        paid_after_a = account.answered

        assert b_first["status"] == 200 and b_first["body"]["held"] is True, b_first
        assert int(b_first["body"]["retry_after"]) == 15
        assert a.status_code == way.status, a.text
        assert "retry-after" not in a.headers
        a_body = a.json()
        assert a_body["error"] == way.error and a_body["paid_again"] is True, a_body
        assert (
            world.client.get(f"/api/store/jobs/{job_id}", headers=author).json()["done"] == way.kept
        )

        # B's automatic 15 s follow-up (no `pay_again`) is refused with A's exact refusal and
        # decides nothing, even if sent twice.
        capsys.readouterr()
        for _ in range(2):
            follow_up = world.client.post(ADVANCE.format(job_id), json={}, headers=colleague)
            assert follow_up.status_code == way.status, follow_up.text
            assert "retry-after" not in follow_up.headers
            f_body = follow_up.json()
            assert f_body["error"] == a_body["error"]
            assert f_body["detail"] == a_body["detail"]
            assert f_body["paid_again"] is True
            assert account.answered == paid_after_a
        assert [
            line
            for line in security_lines(capsys.readouterr().out)
            if line["event"] == "eval.unrecorded"
        ] == []

        # B's next explicit press confirms `pay_again: true` once; later slices send `{}`.
        confirmed = world.client.post(
            ADVANCE.format(job_id), json={"pay_again": True}, headers=colleague
        )
        assert confirmed.status_code == 200, confirmed.text
        last = confirmed
        for _ in range(60):
            if last.json()["state"] == "done":
                break
            last = world.client.post(ADVANCE.format(job_id), json={}, headers=colleague)
            assert last.status_code == 200, last.text
        assert last.json()["state"] == "done", last.json()
        assert account.answered == CASES * CALLS_A_CASE + way.lost


def test_confirming_pay_again_while_held_does_not_bypass_a_later_drop(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
) -> None:
    """User A saw Drop #1, sends `{"pay_again": true}`, and meets `held` because User C already
    started slice #2. User C's slice then drops a later case part-way (Drop #2). User A's
    automatic follow-up (`{}`) is refused with Drop #2's exact refusal and pays zero calls; only
    an explicit `{"pay_again": true}` after Drop #2 finishes the job."""
    (way,) = [w for w in WAYS if w.name == "the account's limit part-way through a case"]
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, account, _):
        user_a = world.as_(ORG_A, "agent_author")
        user_c = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}, "variants": way.variants}
        job_id = world.client.post("/api/store/jobs", json=body, headers=user_a).json()["id"]

        # Drop #1: account limit part-way through case 3 (call 8).
        account.at[PART_WAY] = answered(429, **{"retry-after": "3600"})
        drop1 = world.client.post(ADVANCE.format(job_id), json={}, headers=user_a)
        assert drop1.status_code == 429 and drop1.json()["error"] == "JobCaseUnfinished"
        assert drop1.json()["paid_again"] is True

        # User C confirms Drop #1 and runs slice #2. At case 5's second call (call 8 of slice 2,
        # which is call 16 overall: 7 answered + 1 refused in slice 1 = 8, then cases 3 & 4 = 6
        # calls -> 14, case 5 call 1 = 15, case 5 call 2 = 16), User A sends `pay_again: true`
        # while C holds the claim, and then C hits connections-full (Drop #2, 503 EvaluationCut).
        a_held: dict[str, Any] = {}

        def a_tries_pay_again_then_c_drops(request: httpx.Request) -> httpx.Response:
            def press_a() -> None:
                res = world.client.post(
                    ADVANCE.format(job_id), json={"pay_again": True}, headers=user_a
                )
                a_held["status"] = res.status_code
                a_held["body"] = res.json()

            t = threading.Thread(target=press_a)
            t.start()
            t.join(60)
            raise httpx.PoolTimeout("all in use")

        account.at[account.calls + 8] = a_tries_pay_again_then_c_drops
        drop2 = world.client.post(ADVANCE.format(job_id), json={"pay_again": True}, headers=user_c)
        assert a_held["status"] == 200 and a_held["body"]["held"] is True, a_held
        assert drop2.status_code == 503 and drop2.json()["error"] == "EvaluationCut"
        assert drop2.json()["paid_again"] is True
        paid_after_drop2 = account.answered

        # A's automatic 15 s retry sends `{}` (NOT `pay_again: true`) -> refused with Drop #2.
        auto_retry = world.client.post(ADVANCE.format(job_id), json={}, headers=user_a)
        assert auto_retry.status_code == 503
        assert "retry-after" not in auto_retry.headers
        assert auto_retry.json()["error"] == "EvaluationCut"
        assert auto_retry.json()["detail"] == drop2.json()["detail"]
        assert auto_retry.json()["paid_again"] is True
        assert account.answered == paid_after_drop2

        # A's explicit confirmation after reading Drop #2 finishes the job.
        res = world.client.post(ADVANCE.format(job_id), json={"pay_again": True}, headers=user_a)
        assert res.status_code == 200 and res.json()["state"] == "done", res.text
        assert account.answered == CASES * CALLS_A_CASE + 2


@pytest.mark.parametrize(
    "bad_body",
    [
        {"pay_again": "true"},
        {"pay_again": 1},
        {"pay_again": 0},
        {"pay_again": None},
        {"pay_again": True, "extra": 1},
        {"payAgain": True},
    ],
)
def test_advance_validates_pay_again_strictly(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
    bad_body: dict[str, Any],
) -> None:
    """Strict validation on `POST /api/store/jobs/{id}/advance`: non-bool `pay_again` and unknown
    fields are rejected with `422`, leaving the job paused and paying zero calls."""
    (way,) = [w for w in WAYS if w.name == "the account's limit part-way through a case"]
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, account, _):
        author = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}, "variants": way.variants}
        job_id = world.client.post("/api/store/jobs", json=body, headers=author).json()["id"]
        way.account(account)
        drop = world.client.post(ADVANCE.format(job_id), headers=author)
        assert drop.status_code == 429
        paid_before = account.answered

        bad = world.client.post(ADVANCE.format(job_id), json=bad_body, headers=author)
        assert bad.status_code == 422, (bad_body, bad.text)
        assert account.answered == paid_before
        still = world.client.post(ADVANCE.format(job_id), json={}, headers=author)
        assert still.status_code == 429 and still.json()["paid_again"] is True


@pytest.mark.parametrize("kept_any", [True, False], ids=["keep-path", "release-path"])
def test_a_slice_that_lost_its_claim_never_overwrites_the_new_owner_with_a_pause_marker(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
    kept_any: bool,
) -> None:
    """If a slice lost its claim to another owner before dropping a case with paid calls (whether
    via `_keep` or via `_release`), it MUST NOT overwrite the new owner's active `claim` or
    `claimed_until` with a pause marker."""
    (way,) = [w for w in WAYS if w.name == "the account's limit part-way through a case"]
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, account, _):
        author = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}, "variants": way.variants}
        job_id = world.client.post("/api/store/jobs", json=body, headers=author).json()["id"]
        other_claim = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        other_until = "2099-01-01T00:00:00+00:00"

        def steal_and_drop(request: httpx.Request) -> httpx.Response:
            with world.db._db.session(exclusive=True) as db:
                db.all(
                    "UPDATE store_jobs SET claim = ?, claimed_until = ? WHERE id = ?",
                    (other_claim, other_until, job_id),
                )
            return httpx.Response(429, headers={"retry-after": "3600"})

        # Call 8 (case 3, call 2) keeps 2 (`_keep`); call 2 (case 1, call 2) keeps 0 (`_release`).
        account.at[PART_WAY if kept_any else 2] = steal_and_drop
        res = world.client.post(ADVANCE.format(job_id), headers=author)
        if kept_any:
            assert res.status_code == 200 and res.json()["lost"] == 2 and res.json()["held"] is True
        else:
            assert res.status_code == 429 and res.json()["error"] == "JobCaseUnfinished"
        with world.db._db.session(exclusive=False) as db:
            row = db.one("SELECT claim, claimed_until FROM store_jobs WHERE id = ?", (job_id,))
        assert row is not None
        assert (row["claim"], row["claimed_until"]) == (other_claim, other_until)


def test_report_step_is_never_blocked_by_a_pause_marker_and_finish_clears_claim(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
) -> None:
    """When `done >= total`, `_report()` is never blocked by a pause marker in `claim`, and
    `_finish()` clears `claim = NULL, claimed_until = NULL`."""
    (way,) = [w for w in WAYS if w.name == "the account's limit at a case's first call"]
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, _, _):
        author = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}}
        job_id = world.client.post("/api/store/jobs", json=body, headers=author).json()["id"]
        finish = JobStore._finish
        monkeypatch.setattr(JobStore, "_finish", always_busy)
        first = world.client.post(ADVANCE.format(job_id), headers=author)
        assert first.status_code == 503
        monkeypatch.setattr(JobStore, "_finish", finish)
        # Put a pause marker on the row while `done == total` (all cases already kept).
        with world.db._db.session(exclusive=True) as db:
            db.all(
                "UPDATE store_jobs SET claim = ?, claimed_until = NULL WHERE id = ?",
                ('paused:{"detail":"x","error":"JobCaseUnfinished","status":429}', job_id),
            )
        done = world.client.post(ADVANCE.format(job_id), json={}, headers=author)
        assert done.status_code == 200 and done.json()["state"] == "done", done.text
        with world.db._db.session(exclusive=False) as db:
            row = db.one("SELECT claim, claimed_until FROM store_jobs WHERE id = ?", (job_id,))
        assert row is not None and (row["claim"], row["claimed_until"]) == (None, None)


def test_save_busy_with_unkept_usage_records_exact_unkept_count_in_pause_marker(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minute: Clock,  # noqa: F811
) -> None:
    """When `_keep` raises `StoreBusy` AND `add_usage` also raises `StoreBusy`, `unkept` must be
    counted BEFORE `_release` writes the pause marker so any follow-up unconfirmed advance sees
    the exact unkept call count in the stored refusal."""
    (way,) = [w for w in WAYS if w.name == "a save that cannot complete"]
    with the_world(way, db_target, tmp_path, monkeypatch, minute) as (world, _, _):
        author = world.as_(ORG_A, "agent_author")
        body = {"version": _copy(world), "dataset": {"name": "examples"}, "variants": way.variants}
        job_id = world.client.post("/api/store/jobs", json=body, headers=author).json()["id"]
        saves, writes = JobStore._keep, AuditStore.add_usage
        monkeypatch.setattr(JobStore, "_keep", always_busy)
        monkeypatch.setattr(AuditStore, "add_usage", always_busy)
        first = world.client.post(ADVANCE.format(job_id), headers=author)
        monkeypatch.setattr(JobStore, "_keep", saves)
        monkeypatch.setattr(AuditStore, "add_usage", writes)
        assert first.status_code == 503 and first.json()["error"] == "EvaluationUnrecorded"
        assert "could not be counted either (36 calls)" in first.json()["detail"]
        follow = world.client.post(ADVANCE.format(job_id), json={}, headers=author)
        assert follow.status_code == 503
        assert follow.json()["detail"] == first.json()["detail"]
        assert "could not be counted either (36 calls)" in follow.json()["detail"]


def test_slice_time_unfinished_words_mention_account_waits() -> None:
    """N9-2: `JobCaseUnfinished` for `OutOfTime` (`turned is None`) does not imply only the
    decision deadline and database caused it — waits for the model account part-way through a
    case use up a slice's time too."""
    from mendari.errors import JobCaseUnfinished

    dropped = JobCaseUnfinished(
        None,
        done=0,
        total=12,
        kept=0,
        why="time",
        patience_s=130.0,
        slice_s=290.0,
    )
    said = str(dropped)
    assert "model account" in said and "MENDARI_DECISION_DEADLINE_S" in said
