# SPDX-License-Identifier: Apache-2.0
"""A bounded agent's second is its patterns', never Mendari's own waiting (`core/patterns.py`;
ADR-0029, point 4; re-check 5, R5-3).

A decision of an agent the deployment does not own (one from a registry or the agent store) has
one second of its own thread's CPU for its patterns and schema checks, which `Decision.decide`
opens around the whole provider loop. Past it the agent's rules stop and the decision abstains,
for a person, which an evaluation counts as a case not automated. The budget counts what the
thread does between two instants, so "the same input decides the same way on a busy server"
holds only where nothing the server does for itself on that thread is counted.

A run that waits steps its waits on the deciding thread (`providers/pace.py`: a look for a stop
or a mark, a look at the clock, a sleep, every 0.05 s): 0.1 to 1.2 ms of CPU a second waited, up
to a quarter of the second for one call's waits in all, and a call's time waiting for its turn
has no bound but the run's length. The agent's rules then stopped for nothing the agent did, in
a run that was kept. So what a decision's deadline does not count in a run, its second does not
count either, in a run and in a live decision alike: the CPU of a block of Mendari's own
(`deadline.ours`) and of a try its own account turned away (`deadline.not_the_agents`) moves the
budget's instant. A live decision's deadline is one clock and stays so; its second is its
agent's patterns' all the same, so a try its account turned away, the one asked once more after
2 s and the last one alike, gives its CPU back there too (re-check 6, n1: it did not).

The CPU here is spent on purpose (`burn`): a wait whose steps cost the thread more than its
whole second in a moment of real time, where the real ones take half an hour to, so what is
measured is far above its noise whatever the machine's load. The collector is off while a
decision is measured: its work on the deciding thread is counted in the second too, which is
left as it is (a decision for after 0.2.2, `core/patterns.py`), and is not what these measure.
Nor does anything here sleep: a thread that has just slept runs its next milliseconds several
times slower, which the second counts like any of its work (`core/patterns.py`), so a trial on
the real clock passes or fails with the machine."""

from __future__ import annotations

import gc
import time
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import Decision
from mendari.core import patterns
from mendari.core.decision import DecisionResult
from mendari.providers import deadline, http, llm, pace
from mendari.providers.base import measuring
from mendari.providers.rules import RulesProvider
from tests.support.engine import pulled, sorter
from tests.support.timing import time_bound
from tests.test_account_pace import Clock
from tests.test_usage_ledger import completion, even, gateway

# What a block's own bookkeeping, and a measure's own reads of the clock, may come to: far under
# anything spent here on purpose, far over two reads of a clock.
NOTHING_S = time_bound(0.02)
MESSAGE = {"message": "I have a question about my last bill."}


def burn(seconds: float) -> None:
    """Use `seconds` of this thread's CPU."""
    until = time.thread_time() + seconds
    while time.thread_time() < until:
        pass


def left() -> float:
    """What is left of the bounded second, here."""
    budget = patterns._DEADLINE.get()
    assert budget is not None, "no budget holds here"
    return budget - time.thread_time()


@pytest.fixture(autouse=True)
def no_collector() -> Iterator[None]:
    """No collection falls inside a measure (the module's docstring)."""
    was = gc.isenabled()
    gc.disable()
    yield
    if was:
        gc.enable()


# -- the block, and the span ---------------------------------------------------------------------


@pytest.mark.parametrize("in_a_run", [True, False], ids=["in-a-run", "live"])
def test_the_cpu_of_a_block_of_mendari_s_own_is_not_the_patterns(in_a_run: bool) -> None:
    with deadline.agents_side_only() if in_a_run else nullcontext(), patterns.time_budget():
        before = left()
        with deadline.ours():
            burn(0.3)  # the store asked, the account waited for: on this thread
            with deadline.ours():  # a block inside another is the outer one's: given back once
                burn(0.1)
        after_the_block = left()
        burn(0.1)  # what the thread does outside one is counted, as before
        after_its_own = left()
    assert before - after_the_block < NOTHING_S, "a block of Mendari's own spent the second"
    assert 0.1 <= after_the_block - after_its_own < 0.1 + NOTHING_S


def test_a_block_s_own_reads_of_the_clock_are_the_block_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A block of Mendari's own reads the deadline's clock at its two ends, to take its time off
    the deadline: that bookkeeping is the block's too, inside the two reads of the thread's CPU,
    so a block costs the agent's patterns nothing whatever its own reads cost the thread (a
    thread just woken runs them many times slower: a slower core, nothing of it cached)."""
    clock = Clock()

    def slow_read() -> float:
        burn(0.1)  # the deadline's clock, read: the block's own bookkeeping
        return clock()

    with deadline.agents_side_only(), patterns.time_budget():
        before = left()
        monkeypatch.setattr(deadline, "_now", slow_read)
        with deadline.ours():
            pass
        monkeypatch.setattr(deadline, "_now", clock)
        assert before - left() < NOTHING_S, "a block's own bookkeeping spent the second"


def test_the_cpu_of_a_try_the_account_turned_away_is_not_the_patterns() -> None:
    """A try its own account turned away is known for one only once it ends: its time is taken
    off the deadline then, and its CPU off the second (`deadline.not_the_agents`)."""
    with deadline.agents_side_only(), patterns.time_budget():
        before = left()
        began, cpu = deadline.now(), patterns.cpu()
        burn(0.2)  # the try: the request made, the refusal read
        deadline.not_the_agents(deadline.now() - began, patterns.cpu() - cpu)
        assert before - left() < NOTHING_S
        with deadline.ours():  # inside a block, the block gives it back: never twice
            cpu = patterns.cpu()
            burn(0.1)
            deadline.not_the_agents(0.1, patterns.cpu() - cpu)
        assert before - left() < NOTHING_S


def test_without_a_budget_nothing_is_moved_and_no_clock_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent the deployment owns has no budget: a block of Mendari's own costs its decisions
    one look for a budget and no read of the thread's CPU clock."""
    reads: list[int] = []
    real = time.thread_time

    def read() -> float:
        reads.append(1)
        return real()

    monkeypatch.setattr(patterns.time, "thread_time", read)
    with deadline.ours():
        pass
    deadline.not_the_agents(1.0, 0.5)
    assert reads == [] and not patterns.budget_active()


def test_what_the_patterns_themselves_take_is_counted_and_stops_them_as_before() -> None:
    with patterns.time_budget():
        with deadline.ours():
            burn(1.1)  # Mendari's own: more than the whole second, and none of it
        patterns.check_time()
        burn(1.05)  # the agent's patterns' own
        with pytest.raises(patterns.OutOfTime):
            patterns.check_time()


# -- a decision ----------------------------------------------------------------------------------


def asks_a_model_first(manifest: dict[str, Any]) -> None:
    """The visit sorter with a model's slot before its rules: the model is asked, then the
    agent's own patterns read the message."""
    manifest["questions"]["kind"] = {
        "instructions": "Is the message a question?",
        "criteria": {"yes": "It asks something.", "no": "Anything else."},
    }
    reader = manifest["providers"].pop("reader")
    reader["variants"].pop("llm")
    manifest["providers"]["asker"] = {
        "answers": ["kind"],
        "use": "llm",
        "variants": {"llm": {"type": "llm", "state_fields": ["message"]}},
    }
    manifest["providers"]["reader"] = reader  # after the model's slot, as the manifest lists it


class Account:
    """The deployment's model account: it answers at once, or turns a decision's first tries
    away (`turns_away` of them, with `status`: 429, the account's rate limit, or 529, the
    provider's own overload) naming `turns_away_for` seconds, each refused try costing the
    deciding thread `try_cpu_s`."""

    def __init__(self) -> None:
        self.turns_away_for: float | None = None
        self.turns_away, self.status = 1, 429
        self.try_cpu_s = 0.0
        self.tries = 0
        self.lefts: list[float] = []  # what was left of the second as each try began

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.tries += 1
        self.lefts.append(left())
        if self.turns_away_for is not None and self.tries <= self.turns_away:
            burn(self.try_cpu_s)
            wait = str(self.turns_away_for)
            return httpx.Response(self.status, headers={"retry-after": wait}, json={})
        return httpx.Response(200, json=completion(even(request)))


class Measured:
    """A decision of the bounded agent on a clock of the test's own, whose waits cost the
    deciding thread `step_cpu_s` of CPU a step; what was left of its second when its rules
    began."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.folder, self.account, self.clock = folder, Account(), Clock()
        self.step_cpu_s, self.steps, self.left = 0.0, 0, 0.0
        self.agents = 0
        gateway(monkeypatch, self.account)
        monkeypatch.setattr(deadline, "_STOP", None)
        monkeypatch.setattr(deadline, "_now", self.clock)
        monkeypatch.setattr(http, "_sleep", self.clock.sleep)
        monkeypatch.setattr(pace, "_sleep", self.step)
        answer = RulesProvider.answer
        measured = self

        def begins(self: RulesProvider, inputs: Any) -> Any:
            measured.left = left()
            return answer(self, inputs)

        monkeypatch.setattr(RulesProvider, "answer", begins)

    def step(self, seconds: float) -> None:
        """One step of a wait: what it costs the thread, and its time on the test's clock."""
        self.steps += 1
        burn(self.step_cpu_s)
        self.clock.sleep(seconds)

    def decide(
        self,
        *,
        in_a_run: bool,
        turns_away_for: float | None = None,
        try_cpu_s: float = 0.0,
        step_cpu_s: float = 0.0,
        turns_away: int = 1,
        status: int = 429,
    ) -> DecisionResult:
        account = self.account
        account.turns_away_for, account.try_cpu_s, account.tries = turns_away_for, try_cpu_s, 0
        account.lefts = []
        account.turns_away, account.status = turns_away, status
        self.step_cpu_s, self.steps, self.agents = step_cpu_s, 0, self.agents + 1
        agent = pulled(sorter(self.folder / str(self.agents), manifest=asks_a_model_first))
        assert agent.bounded and list(agent.manifest.providers) == ["asker", "reader"]
        with measuring(waits=True) if in_a_run else nullcontext():
            return Decision(agent).decide(MESSAGE)


def test_a_wait_for_the_account_costs_a_bounded_agent_s_patterns_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-check's reproduction: an agent from a registry asks a model in its first slot and
    reads the message with its own patterns in its second. Its account turns the first try away
    for a minute, in a run. The refused try costs the thread 0.2 s and the wait's 1,200 steps
    1.2 s: more than the whole second. The rules begin with what they have when the model
    answers at once, and decide the same: the wait was Mendari's own."""
    made = Measured(tmp_path, monkeypatch)
    made.decide(in_a_run=True)  # what a process loads once (the engine) is loaded
    at_once = made.decide(in_a_run=True)
    left_at_once = made.left
    assert at_once.errors == {} and made.account.tries == 1 and made.steps == 0
    waited = made.decide(in_a_run=True, turns_away_for=60, try_cpu_s=0.2, step_cpu_s=0.001)
    assert made.account.tries == 2 and made.steps >= 1200  # it did wait, a step at a time
    cost = left_at_once - made.left
    assert cost < NOTHING_S, f"the wait cost the agent's patterns {cost * 1000:.0f} ms of 1,000"
    assert waited.errors == {}, "the agent's rules stopped for what Mendari's own waiting took"
    assert (waited.outcome, waited.recommendation) == (at_once.outcome, at_once.recommendation)
    assert {name: answer.label for name, answer in waited.answers.items()} == {
        name: answer.label for name, answer in at_once.answers.items()
    }


def test_a_live_decision_s_second_is_its_patterns_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live decision does not wait for its account: it is asked once more after 2 s at most,
    inside its one clock. What it does for the deployment before a call (its key read, its
    budget counted: blocks of Mendari's own) costs its agent's patterns nothing either."""
    made = Measured(tmp_path, monkeypatch)
    made.decide(in_a_run=False)
    made.decide(in_a_run=False)
    left_at_once = made.left
    read = llm.bearer_token

    def slow_key(base_url: str) -> str | None:
        burn(0.3)  # the deployment's own key, read: a credential fetch
        return read(base_url)

    monkeypatch.setattr(llm, "bearer_token", slow_key)
    decided = made.decide(in_a_run=False)
    assert decided.errors == {} and left_at_once - made.left < NOTHING_S


# -- a try the account turned away, in a run and live (re-check 6, n1) ---------------------------

TRY_CPU_S = 0.2


@pytest.mark.parametrize("in_a_run", [True, False], ids=["in-a-run-that-waits", "live"])
def test_a_try_the_account_turned_away_costs_the_patterns_nothing_in_a_run_and_live_alike(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_a_run: bool
) -> None:
    """Re-check 6's trial, kept. The deployment's model account turns a decision's first try
    away, the refused try costing the deciding thread 0.2 s of CPU on purpose, and names one
    second: a run waits it out, a live decision asks once more after it. Either way the agent's
    rules begin with the second they have when the model answers at once. In a live decision
    the refused try cost them 201 ms of 1,000: the CPU clock was read only for a run's call."""
    made = Measured(tmp_path, monkeypatch)
    made.decide(in_a_run=in_a_run)  # what a process loads once
    at_once = made.decide(in_a_run=in_a_run)
    left_at_once = made.left
    assert at_once.errors == {} and made.account.tries == 1
    turned = made.decide(in_a_run=in_a_run, turns_away_for=1, try_cpu_s=TRY_CPU_S)
    assert turned.errors == {} and made.account.tries == 2  # asked again, and answered
    cost = left_at_once - made.left
    # Given back, and no more than it took: neither spent from the second nor added to it.
    assert -NOTHING_S < cost < NOTHING_S, (
        f"the refused try cost the agent's patterns {cost * 1000:.0f} ms of 1,000"
    )


def test_a_live_decision_whose_every_try_was_turned_away_has_its_second_whole_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last try is the account's as much as the first: a live decision asked once more and
    turned away again fails its model's slot (`rate_limited`, the deployment's), and its agent's
    own rules still read the message, with the second they have when the model answers at
    once. Neither refused try, 0.2 s of the thread's CPU each, is counted in it."""
    made = Measured(tmp_path, monkeypatch)
    made.decide(in_a_run=False)
    made.decide(in_a_run=False)
    left_at_once = made.left
    refused = made.decide(in_a_run=False, turns_away_for=1, try_cpu_s=TRY_CPU_S, turns_away=2)
    assert made.account.tries == 2 and refused.errors == {"kind": "rate_limited"}
    cost = left_at_once - made.left
    assert -NOTHING_S < cost < NOTHING_S, (
        f"two refused tries cost the agent's patterns {cost * 1000:.0f} ms of 1,000"
    )


NOISE_S = 0.001  # what a thread may spend that another's does not: a miss, a collection


@pytest.mark.parametrize("noise", ["none", "an-earlier-decision", "this-decision-before-its-try"])
@pytest.mark.parametrize("in_a_run", [True, False], ids=["in-a-run-that-waits", "live"])
def test_a_try_the_provider_s_own_overload_refused_is_counted_as_any_try_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_a_run: bool, noise: str
) -> None:
    """The line the give-back is drawn on: only what the deployment's own account turned away
    (`429`). A provider's own overload (`529`) is no refusal of the account, and a run counts
    such a call as the agent's, like a live decision does: its try is the deciding thread's
    work for the agent's call, counted in the second as an answered try's is.

    Measured inside the one decision, around the try: what was left of the second as the
    overloaded try began, less what was left as the next began, which holds the try's CPU and
    nothing of another decision's (re-check 8, N8-3: the difference of two decisions read a
    collection or a cache miss in the first as a give-back, 0.15 ms short of 0.2 s)."""
    made = Measured(tmp_path, monkeypatch)
    answer = Account.__call__
    noisy = {"earlier": noise == "an-earlier-decision", "before": noise.startswith("this")}

    def with_a_millisecond(self: Account, request: httpx.Request) -> httpx.Response:
        if noisy["earlier"] or (noisy["before"] and self.turns_away_for is not None):
            noisy["earlier"] = noisy["before"] = False
            burn(NOISE_S)  # on the deciding thread, outside the try measured
        return answer(self, request)

    monkeypatch.setattr(Account, "__call__", with_a_millisecond)
    made.decide(in_a_run=in_a_run)  # what a process loads once
    overloaded = made.decide(in_a_run=in_a_run, turns_away_for=1, try_cpu_s=TRY_CPU_S, status=529)
    assert overloaded.errors == {} and made.account.tries == 2  # asked once more, and answered
    cost = made.account.lefts[0] - made.account.lefts[1]
    assert TRY_CPU_S <= cost < TRY_CPU_S + NOTHING_S, f"the try cost {cost * 1000:.1f} ms"


def refused_then_answered(status: int = 429) -> httpx.Client:
    """A service that turns its first try away with `status`, the try costing the calling
    thread `TRY_CPU_S`, names no wait, and answers the next."""
    tries: list[int] = []

    def service(request: httpx.Request) -> httpx.Response:
        tries.append(1)
        if len(tries) == 1:
            burn(TRY_CPU_S)
            return httpx.Response(status, headers={"retry-after": "0"}, json={})
        return httpx.Response(200, json={})

    return httpx.Client(transport=httpx.MockTransport(service))


@pytest.mark.parametrize(
    "account, counted",
    [("LLM_API_KEY", False), (None, True)],
    ids=["the-deployment-s-own-account", "the-agent-s-own-service"],
)
def test_whose_try_was_turned_away_decides_whether_its_cpu_is_the_agent_s(
    account: str | None, counted: bool
) -> None:
    """The line, at the call itself, live. A `429` of the deployment's own account at a party
    that is not the agent (`account` names its key) is the deployment's: the try's CPU is given
    back, and no more than it took. A `429` of the agent's own service (no `account`) is the
    agent's, as every answer of its service is: counted in its second like any of its work,
    and nothing is given back that it did not take."""
    client = refused_then_answered()
    with patterns.time_budget():
        before = left()
        answered = http.post_json(
            client,
            "https://service.example.org/v1",
            {},
            headers={},
            timeout_s=5,
            retries=1,
            allowed=True,
            account=account,
        )
        cost = before - left()
    assert answered == {}
    if counted:
        assert TRY_CPU_S <= cost < TRY_CPU_S + NOTHING_S
    else:
        assert -NOTHING_S < cost < NOTHING_S
