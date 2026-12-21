# SPDX-License-Identifier: Apache-2.0
"""Turns at a process's work (`core/turns.py`): at most 8 decisions at work at once unless set
(`MENDARI_DECISIONS_AT_WORK`), and between organizations (`MENDARI_TURNS`, off by default) a busy
one's wait for a lightly loaded one's, and for each other's. Nothing waits without end, loses a
decision, or leaves a count behind.

The rule is held on a clock moved by hand and an event loop of the test's own, so that each wait
is one the test made. What is served is held on a real server."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import socket
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mendari import Decision, load_agent, settings
from mendari.core import clock, telemetry
from mendari.core import turns as module
from mendari.core.audit import AuditStore, RecordAttempt
from mendari.core.db import Bounds, PostgresBackend, time_left
from mendari.core.turns import TURN, Turn, Turns, away, holding, step
from mendari.errors import MendariError, ProviderError, StoreBusy
from mendari.providers import deadline, http
from mendari.providers.base import METER
from mendari.server.app import create_app
from mendari.server.capacity import model_work, takes_turn
from mendari.server.guard import BodyCap
from mendari.server.idempotency import Idempotency
from mendari.server.readiness import Stop
from mendari.standards import fhir_client, linked
from tests.conftest import POSTGRES_URL, TRIAGE_DIR, message, postgres_target
from tests.support.otel_capture import Capture
from tests.test_capacity import (
    BOTH_ON_THE_SERVICE,
    DECIDE,
    HOOK,
    MODEL_WORK,
    hook_request,
    in_background,
    sample,
    serving,
    stalled_service,
)

AT_WORK = settings.DEFAULT_DECISIONS_AT_WORK
IDLE = {"heavy": 0, "light": 0, "waiting": 0, "pieces": 0}


def until(told: Callable[[], bool], why: str = "never came") -> None:
    ends = time.monotonic() + 20
    while not told():
        assert time.monotonic() < ends, why
        time.sleep(0.001)


class Desk:
    """`Turns` with an event loop of its own, and a clock the test moves."""

    def __init__(self, pair: int, alone: int) -> None:
        self.now = 1000.0
        self.turns = Turns(pair=pair, alone=alone)
        self.loop = asyncio.new_event_loop()
        self.threads: list[threading.Thread] = []

    def run(self, work: Coroutine[Any, Any, Any]) -> Future[Any]:
        return asyncio.run_coroutine_threadsafe(work, self.loop)

    def settle(self) -> None:
        """Whatever the loop was given has run."""
        for _ in range(3):
            self.run(asyncio.sleep(0)).result(10)

    def ask(self, org: str, *, kept: bool = False) -> Future[Turn]:
        asked: Future[Turn] = self.run(self.turns.start(org, kept=kept))
        self.settle()
        return asked

    def start(self, org: str, *, kept: bool = False) -> Turn:
        """A piece let in at once."""
        asked = self.ask(org, kept=kept)
        assert asked.done(), (org, self.turns.counts())
        return asked.result()

    def calm(self, *orgs: str) -> None:
        """`orgs` seen, then idle long enough to be light, and at work again a moment ago."""
        for org in orgs:
            self.start(org).end()
        self.now += 10
        for org in orgs:
            self.start(org).end()

    def on_thread(self, turn: Turn, work: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
        """`work` on a thread, for `turn`'s piece, and what it came to."""
        done: list[Any] = []

        def run() -> None:
            TURN.set(turn)
            try:
                done.append(work())
            except BaseException as error:  # the test reads it
                done.append(error)

        thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
        thread.start()
        self.threads.append(thread)
        return thread, done

    def waiting(self, count: int) -> None:
        until(lambda: self.turns.counts()["waiting"] == count, f"{count} never waited")


@contextmanager
def desk(pair: int = 1, alone: int = 0) -> Iterator[Desk]:
    one = Desk(pair, alone)
    running = threading.Thread(target=one.loop.run_forever, daemon=True)
    running.start()
    try:
        with clock.override(
            utc=lambda: datetime.now(UTC), monotonic=lambda: one.now, process_wide=True
        ):
            yield one
            for thread in one.threads:
                thread.join(20)
                assert not thread.is_alive()
        assert one.turns.counts() == IDLE  # whatever happened, nothing is left behind
        assert not any(org.running for org in one.turns._orgs.values())
        assert not one.turns._said
    finally:
        one.loop.call_soon_threadsafe(one.loop.stop)
        running.join(10)
        one.loop.close()


@pytest.fixture
def patient(monkeypatch: pytest.MonkeyPatch) -> None:
    """A wait long enough that none runs out in a test that does not mean one to."""
    monkeypatch.setattr(module, "WAIT_S", 30.0)
    monkeypatch.setattr(module, "PIECE_WAIT_S", 120.0)


# -- the setting -------------------------------------------------------------------------------


def test_with_both_settings_off_there_are_no_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_DECISIONS_AT_WORK", "0")
    for value in (None, "", "0"):
        monkeypatch.delenv("MENDARI_TURNS", raising=False)
        if value is not None:
            monkeypatch.setenv("MENDARI_TURNS", value)
        assert settings.turns(32, 40) == 0

    def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("turns are off")

    monkeypatch.setattr(Turns, "__init__", never)
    monkeypatch.setattr(module, "turn_waited", never)
    app = create_app(db_path=tmp_path / "off.db", agents_paths=[TRIAGE_DIR])
    assert app.state.turns is None
    with TestClient(app) as client:
        assert client.post(DECIDE, json=message("a refill please")).status_code == 200
    step()  # outside a request
    with away(), holding():
        assert TURN.get() is None


@pytest.mark.parametrize(
    ("value", "total", "threads", "most"),
    [("33", 32, 40, 32), ("5", 4, 40, 4), ("33", 0, 40, 32), ("-1", 32, 40, 32),
     ("1.5", 32, 40, 32), ("on", 32, 40, 32)],
)  # fmt: skip
def test_a_setting_out_of_range_is_refused_naming_itself(
    monkeypatch: pytest.MonkeyPatch, value: str, total: int, threads: int, most: int
) -> None:
    monkeypatch.setenv("MENDARI_TURNS", value)
    with pytest.raises(
        MendariError, match=rf"^MENDARI_TURNS is a whole number, 0 \(off\) to {most}"
    ):
        settings.turns(total, threads)
    monkeypatch.setenv("MENDARI_TURNS", str(most))
    assert settings.turns(total, threads) == most


def test_eight_decisions_are_at_work_unless_set_and_tied_to_the_pools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One piece for each connection the store's three pools of decisions hold: more could only
    # queue for one. The number its trial held (notes/plans/e3-trials/late-cure.md).
    bounds = Bounds()
    assert bounds.readers + bounds.writers + bounds.counters == AT_WORK == 8
    for unset in (None, "", " "):
        monkeypatch.delenv("MENDARI_DECISIONS_AT_WORK", raising=False)
        if unset is not None:
            monkeypatch.setenv("MENDARI_DECISIONS_AT_WORK", unset)
        assert settings.decisions_at_work(32, 40) == AT_WORK
        # Never more than the work at once, so that a small limit still starts a server.
        for total, threads, at_work in ((12, 20, 8), (8, 40, 8), (4, 40, 4), (1, 9, 1),
                                        (0, 40, 0), (0, 9, 0)):  # fmt: skip
            # With no slots, none: decisions coming back from their agents could hold every thread
            # while those with the places wait for one to start on.
            assert settings.decisions_at_work(total, threads) == at_work
    monkeypatch.setenv("MENDARI_DECISIONS_AT_WORK", "0")
    assert settings.decisions_at_work(32, 40) == 0
    monkeypatch.setenv("MENDARI_DECISIONS_AT_WORK", "3")
    assert settings.decisions_at_work(32, 40) == settings.decisions_at_work(0, 40) == 3
    for value, total, most in (("33", 32, 32), ("-1", 32, 32), ("1.5", 32, 32), ("5", 4, 4)):
        monkeypatch.setenv("MENDARI_DECISIONS_AT_WORK", value)
        with pytest.raises(
            MendariError, match=rf"^MENDARI_DECISIONS_AT_WORK .* 0 \(off\) to {most}"
        ):
            settings.decisions_at_work(total, 40)


@pytest.mark.parametrize(
    ("given", "alone", "pair"),
    [
        ({}, 8, 0),
        ({"MAX_DECISIONS": "4"}, 4, 0),
        ({"MAX_DECISIONS": "1", "THREADS": "9"}, 1, 0),
        ({"MAX_DECISIONS": "0"}, None, None),
        ({"MAX_DECISIONS": "0", "TURNS": "12"}, 0, 12),
        ({"MAX_DECISIONS": "0", "DECISIONS_AT_WORK": "8"}, 8, 0),
        ({"TURNS": "8"}, 8, 8),
        ({"DECISIONS_AT_WORK": "0", "TURNS": "12"}, 0, 12),
        ({"DECISIONS_AT_WORK": "0"}, None, None),
    ],
)
def test_a_server_starts_with_the_limit_its_settings_give(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    given: dict[str, str],
    alone: int | None,
    pair: int | None,
) -> None:
    for name in ("THREADS", "MAX_DECISIONS", "MAX_DECISIONS_PER_ORG", "TURNS", "DECISIONS_AT_WORK"):
        monkeypatch.delenv(f"MENDARI_{name}", raising=False)
    for name, value in given.items():
        monkeypatch.setenv(f"MENDARI_{name}", value)
    app = create_app(db_path=tmp_path / "starts.db", agents_paths=[TRIAGE_DIR])
    turns = app.state.turns
    assert (turns and turns.alone, turns and turns.pair) == (alone, pair)
    with TestClient(app) as client:
        assert client.post(DECIDE, json=message("a refill please")).status_code == 200
    assert turns is None or (turns.counts() == IDLE and not turns._said)


def test_turns_past_the_default_at_work_are_refused_by_the_setting_to_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MENDARI_DECISIONS_AT_WORK", raising=False)
    monkeypatch.setenv("MENDARI_TURNS", "12")
    with pytest.raises(MendariError, match=r"^MENDARI_TURNS .* to 8: .*MENDARI_DECISIONS_AT_WORK"):
        create_app(db_path=tmp_path / "never.db", agents_paths=[TRIAGE_DIR])


def test_slots_within_the_limit_wait_for_nothing(patient: None) -> None:
    """With as few slots as may be at work, hooks' kept ones included, no piece ever waits."""
    with desk(pair=0, alone=4) as d:
        pieces = [d.start("a", kept=True), *(d.start("a") for _ in range(3))]
        assert d.turns.counts()["waiting"] == 0
        for turn in pieces:
            turn.end()


def test_the_pieces_are_the_requests_for_a_decision() -> None:
    taking = {
        path
        for (method, path), _ in MODEL_WORK.items()
        if (kind := model_work(method, sample(path))) and takes_turn(kind, sample(path))
    }
    assert taking == {
        "/api/agents/{namespace}/{name}/decide",
        "/api/agents/{namespace}/{name}/fhir/decide",
        "/fhir/$decide",
        "/api/smart/decide",
        "/cds-services/{service_id}",
    }


def test_turns_are_of_one_piece_at_least() -> None:
    with pytest.raises(ValueError, match="one piece"):
        Turns()


# -- who runs ----------------------------------------------------------------------------------


def test_one_organization_alone_is_never_limited(patient: None) -> None:
    with desk() as d:
        mine = [d.start("a") for _ in range(16)]
        assert d.turns.counts() == {"heavy": 16, "light": 0, "waiting": 0, "pieces": 16}
        for turn in mine:
            turn.end()


def test_a_busy_organization_waits_while_a_light_one_runs(patient: None) -> None:
    with desk() as d:
        d.calm("b")
        first = d.start("a")
        second = d.ask("a")
        assert not second.done()
        light = d.start("b")  # at once, beside A's
        assert light.light and not first.light
        first.end()
        d.settle()
        assert not second.done()  # room, and B still runs
        light.end()
        second.result(10).end()


def test_two_busy_organizations_alternate(patient: None) -> None:
    with desk() as d:
        d.start("b").end()  # new, so busy
        running = d.start("a")
        asked = [(org, d.ask(org)) for org in ("a", "a", "a", "b", "b", "b")]
        order = []
        for _ in asked:
            running.end()
            d.settle()
            (got,) = [each for each in asked if each[1].done() and each not in order]
            order.append(got)
            running = got[1].result()
        running.end()
        assert [org for org, _ in order] == ["b", "a", "b", "a", "b", "a"]


def test_a_new_organization_is_busy_until_its_demand_is_seen_to_be_small(patient: None) -> None:
    with desk() as d:
        running = d.start("a")
        new = d.ask("b")
        assert not new.done()  # it waits its turn, and lets no burst in
        running.end()
        new.result(10).end()
        d.now += 10
        running = d.start("a")
        light = d.start("b")
        assert light.light
        running.end()
        light.end()


def test_ten_light_organizations_together_are_busy(patient: None) -> None:
    """Each asks for less than the whole, and all of them for more than there is."""
    with desk() as d:
        names = [f"o{n}" for n in range(10)]
        for name in names:
            d.start(name).end()
        d.now += 3  # each demand e^-1.5, 0.22: light beside one other, not as one of ten
        first = d.start(names[0])
        assert not first.light
        second = d.ask(names[1])
        assert not second.done()
        first.end()
        second.result(10).end()


def test_an_organization_not_seen_for_a_minute_is_forgotten(patient: None) -> None:
    with desk() as d:
        assert module.REMEMBER_S == 60.0
        d.calm("b")
        d.now += module.REMEMBER_S - 1
        d.start("a").end()
        assert set(d.turns._orgs) == {"a", "b"}
        d.now += 1
        mine = [d.start("a") for _ in range(3)]  # alone again
        for turn in mine:
            turn.end()
        assert list(d.turns._orgs) == ["a"]


def test_the_organizations_remembered_are_bounded_and_none_at_work_is_forgotten(
    patient: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "ORGS_MOST", 2)
    with desk(8) as d:
        working = d.start("a")
        d.start("b").end()
        d.now += 1
        d.start("c").end()
        assert set(d.turns._orgs) == {"a", "c"}
        other = d.start("c")
        third = d.start("d")  # more than the most, every one of them at work
        assert set(d.turns._orgs) == {"a", "c", "d"}
        for turn in (working, other, third):
            turn.end()


def test_more_turns_let_more_busy_pieces_run(patient: None) -> None:
    with desk(2) as d:
        d.start("b").end()
        mine = [d.start("a"), d.start("a")]
        third = d.ask("a")
        assert not third.done()
        mine[0].end()
        third.result(10).end()
        mine[1].end()


def test_a_kept_hook_never_waits_and_counts_as_running(patient: None) -> None:
    with desk() as d:
        d.calm("b")
        running = d.start("a")
        hook = d.start("a", kept=True)
        assert d.turns.counts()["heavy"] == 2
        light = d.start("b")
        thread, _ = d.on_thread(hook, step)  # it steps aside for nobody
        thread.join(10)

        def call() -> None:
            with away():
                until(lambda: d.turns.counts()["heavy"] == 1)

        thread, done = d.on_thread(hook, call)  # nor waits as it comes back
        thread.join(10)
        assert done == [None] and hook.state == "running"
        for turn in (running, hook, light):
            turn.end()


@pytest.mark.parametrize("pause", [1, 3, 7, 10, 30, 59])
def test_a_burst_after_a_pause_runs_no_more_at_once_than_the_turns(
    patient: None, pause: int
) -> None:
    """Light is what an organization has asked for lately, and a burst after a pause is not seen
    in it yet: its first piece alone starts as a light one's."""
    with desk() as d:
        d.calm("b")
        first = [d.ask("a") for _ in range(16)]
        d.now += 20  # busy all the while
        for _ in first:
            next(each for each in first if each.done() and not each.result().ended).result().end()
            d.settle()
        d.now += pause
        d.start("b").end()
        burst = [d.ask("a") for _ in range(16)]
        most = 0
        for _ in burst:
            running = [each for each in burst if each.done() and not each.result().ended]
            most = max(most, len(running))
            running[0].result().end()
            d.settle()
        assert most == 1


def test_a_burst_after_a_pause_puts_no_other_organization_last(patient: None) -> None:
    """A new organization's first piece is next, behind the one that runs; a light one's is
    beside it at once."""
    with desk() as d:
        d.calm("a", "b")
        burst = [d.ask("a") for _ in range(16)]
        assert [each.done() for each in burst] == [True] + [False] * 15
        light = d.start("b")
        assert light.light
        light.end()
        new = d.ask("c")
        assert not new.done()
        burst[0].result().end()
        new.result(10).end()
        for each in burst[1:]:
            each.result(10).end()


def test_a_light_organizations_own_overlap_goes_before_a_busy_ones(patient: None) -> None:
    with desk() as d:
        d.calm("b")
        busy = [d.ask("a") for _ in range(3)]
        mine = [d.ask("b") for _ in range(3)]
        assert [each.done() for each in mine] == [True, False, False]
        mine[0].result().end()
        busy[0].result(10).end()
        for each in mine[1:]:
            each.result(10).end()
            d.settle()
        assert [each.done() for each in busy] == [True, True, False]
        for each in busy[1:]:
            each.result(10).end()


def test_a_light_organizations_next_piece_does_not_pass_the_one_that_waits(patient: None) -> None:
    with desk() as d:
        d.calm("b")
        busy = d.start("a")
        mine = [d.ask("b"), d.ask("b")]
        mine[0].result(10).end()
        mine.append(d.ask("b"))  # A's still runs, so the second waits
        assert [each.done() for each in mine] == [True, False, False]
        busy.end()
        mine[1].result(10).end()
        mine[2].result(10).end()


def test_the_limit_ends_soon_after_the_other_organization_was_last_at_work(
    patient: None,
) -> None:
    """One request of another's holds a busy organization for `HOLD_S`, not for as long as its
    demand is remembered: nobody can throttle another with a request a minute."""
    assert module.HOLD_S == 2.0
    with desk() as d:
        d.calm("b")
        mine = [d.ask("a") for _ in range(4)]
        d.now += module.HOLD_S - 0.01
        mine[0].result().end()
        d.settle()
        assert [each.done() for each in mine] == [True, True, False, False]
        d.now += 0.01
        mine[1].result().end()  # nobody else at work: the rest go together
        rest = [each.result(10) for each in mine[2:]]
        rest += [d.start("a") for _ in range(12)]
        light = d.start("b")  # still remembered as light, so in at once
        assert light.light
        for turn in (*rest, light):
            turn.end()


# -- away, and back ----------------------------------------------------------------------------


def test_a_busy_piece_gives_its_turn_up_for_a_remote_call_and_resumes_first(patient: None) -> None:
    with desk() as d:
        d.start("b").end()
        first = d.start("a")
        second = d.ask("a")
        third = d.ask("a")
        answered = threading.Event()

        def call() -> str:
            with away():
                assert answered.wait(20)
            return "back"

        thread, done = d.on_thread(first, call)
        running = second.result(10)  # while the first is out
        answered.set()
        d.waiting(2)
        assert done == []
        running.end()
        thread.join(10)
        assert done == ["back"]  # before the third, which has not started
        assert not third.done()
        first.end()
        third.result(10).end()


def test_a_light_piece_keeps_its_turn_through_a_short_call_and_not_a_long_one(
    patient: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert module.KEEP_S == 0.010
    with desk() as d:
        d.calm("b")
        d.start("a").end()  # so that there is another to be light beside
        light = d.start("b")
        assert light.light
        waiting = d.ask("a")
        assert not waiting.done()
        monkeypatch.setattr(module, "KEEP_S", 30.0)
        out, back = threading.Event(), threading.Event()

        def call() -> None:
            with away():
                out.set()
                assert back.wait(20)

        thread, _ = d.on_thread(light, call)
        assert out.wait(10)
        d.settle()
        assert not waiting.done()  # kept
        back.set()
        thread.join(10)
        assert light.state == "running"
        monkeypatch.setattr(module, "KEEP_S", 0.001)
        back.clear()
        thread, _ = d.on_thread(light, call)
        busy = waiting.result(10)  # given up
        back.set()
        thread.join(10)  # light still: back at once, beside A's
        assert light.state == "running" and light.light
        busy.end()
        light.end()


def test_a_late_timer_never_takes_the_turn_of_a_piece_that_is_back(patient: None) -> None:
    """The race of the time kept with the return: the timer of an earlier trip does nothing, at
    home or on the next trip."""
    with desk() as d:
        d.calm("b")
        d.start("a").end()
        light = d.start("b")
        d.turns._out(light, keep=True)
        trip = light.trip
        assert not d.turns._in(light)  # back within the time kept, its turn with it
        d.turns._late(light, trip)
        assert light.state == "running"
        d.turns._out(light, keep=True)
        d.turns._late(light, trip)
        assert light.state == "running"
        d.turns._late(light, light.trip)  # this trip's own
        assert light.state == "out"
        assert d.turns._in(light)
        light.end()


def test_parallel_and_nested_calls_are_one_time_away(patient: None) -> None:
    with desk() as d:
        d.start("b").end()
        turn = d.start("a")
        gates = [threading.Event(), threading.Event()]

        def call(gate: threading.Event) -> None:
            with away(), away():
                assert gate.wait(20)

        one, _ = d.on_thread(turn, lambda: call(gates[0]))
        two, _ = d.on_thread(turn, lambda: call(gates[1]))
        until(lambda: turn.outs == 4)
        assert turn.state == "out"
        gates[0].set()
        one.join(10)
        assert turn.state == "out"  # its other call is out still
        gates[1].set()
        two.join(10)
        assert turn.state == "running" and turn.outs == 0
        turn.end()


def test_a_piece_waiting_to_resume_lets_its_thread_go_when_another_of_its_calls_goes_out(
    patient: None,
) -> None:
    with desk() as d:
        d.calm("b")
        turn = d.start("a")
        light = d.start("b")

        def call() -> None:
            with away():
                pass

        thread, _ = d.on_thread(turn, call)
        d.waiting(1)
        d.turns._out(turn, keep=False)
        thread.join(10)  # not left to wait for a turn the piece no longer asks for
        light.end()
        assert d.turns._in(turn)
        turn.end()


def test_the_error_of_a_remote_call_is_its_own(patient: None) -> None:
    with desk() as d:
        turn = d.start("a")

        def call() -> None:
            with away():
                raise ProviderError("timeout", "late")

        thread, done = d.on_thread(turn, call)
        thread.join(10)
        assert isinstance(done[0], ProviderError) and turn.state == "running"
        turn.end()


def test_post_json_is_away_for_the_call_alone(
    patient: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    with desk() as d:
        turn = d.start("a")
        seen = []

        def posted(*_: Any) -> dict[str, Any]:
            seen.append(turn.state)
            return {}

        monkeypatch.setattr(http, "_posted", posted)
        thread, done = d.on_thread(
            turn, lambda: http.post_json(None, "https://x.example", {}, headers={}, timeout_s=1)
        )
        thread.join(10)
        assert (seen, done, turn.state) == (["out"], [{}], "running")
        turn.end()


def test_a_read_from_a_fhir_server_is_away_until_its_body_is_in(patient: None) -> None:
    with desk() as d:
        turn = d.start("a")
        seen = []

        def body() -> Iterator[bytes]:
            seen.append(turn.state)
            yield b"{}"

        def handler(_: httpx.Request) -> httpx.Response:
            seen.append(turn.state)
            return httpx.Response(
                200, content=body(), headers={"content-type": "application/fhir+json"}
            )

        client = fhir_client.GuardedHttp(
            transport=httpx.MockTransport(handler), allowed={"https://ehr.example"}
        )
        thread, done = d.on_thread(
            turn, lambda: client.get_json("https://ehr.example/fhir/metadata")
        )
        thread.join(10)
        assert (seen, done, turn.state) == (["out", "out"], [{}], "running")
        turn.end()


def test_a_caller_slow_to_send_its_body_holds_no_turn(
    patient: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether its organization is busy or light: either would keep the others waiting."""
    monkeypatch.setattr(module, "KEEP_S", 0.001)
    with desk() as d:
        d.calm("b")
        for org in ("a", "b"):
            slow = d.start(org)
            other = d.ask("a")
            assert not other.done()
            arrived = d.run(_event()).result(10)
            sent = [
                {"type": "http.request", "body": b"1", "more_body": True},
                {"type": "http.request", "body": b"2"},
                {"type": "http.disconnect"},
            ]

            async def receive(sent: Any = sent, arrived: Any = arrived) -> Any:
                await arrived.wait()
                return sent.pop(0)

            received = d.turns.receiving(slow, receive)
            part = d.run(_awaited(received))
            running = other.result(10)
            d.loop.call_soon_threadsafe(arrived.set)
            running.end()
            assert part.result(10)["body"] == b"1" and slow.state == "running"
            assert d.run(_awaited(received)).result(10)["body"] == b"2"
            assert slow.state == "running"
            trip = slow.trip
            # The body is whole: a wait for the caller's going is beside the work, not for it.
            assert d.run(_awaited(received)).result(10)["type"] == "http.disconnect"
            assert slow.trip == trip and slow.outs == 0
            assert slow.light is (org == "b")
            slow.end()


def test_a_wait_for_a_turn_is_no_part_of_the_time_a_body_has_to_arrive(patient: None) -> None:
    """A body in two parts, each here in time, and a wait for a turn after each that is longer
    than all the time the body has: it is read whole, not refused as late."""
    with desk(pair=0, alone=1) as d:
        turn = d.start("a")
        others: list[Turn] = []
        read: list[bytes] = []

        async def receive() -> Any:
            d.now += 0.1
            others.append(await d.turns.start("b"))  # the piece is out: another has its place
            return {"type": "http.request", "body": b"x", "more_body": len(others) < 2}

        async def route(_: Any, receive: Any, __: Any) -> None:
            for _part in range(2):
                read.append((await receive())["body"])

        async def request() -> None:
            TURN.set(turn)
            scope = {"type": "http", "path": "/x", "headers": []}
            await BodyCap(route, limit=64, within_s=0.3)(scope, receive, _unsent)

        served = d.run(request())
        for part in range(2):
            until(lambda part=part: len(others) > part or served.done())  # type: ignore[misc]
            assert not served.done(), served.exception()
            d.waiting(1)
            d.now += 5.0
            time.sleep(0.5)  # `asyncio.timeout` reads the loop's own clock
            others[part].end()
        served.result(10)
        assert read == [b"x", b"x"] and turn.state == "running"
        turn.end()


async def _unsent(_: Any) -> None:
    raise AssertionError("nothing is answered here")


async def _event() -> asyncio.Event:
    return asyncio.Event()


async def _awaited(call: Callable[[], Any]) -> Any:
    return await call()


# -- stepping aside ----------------------------------------------------------------------------


def test_a_busy_piece_steps_aside_for_a_light_one_and_resumes_before_the_rest(
    patient: None,
) -> None:
    with desk() as d:
        d.calm("b")
        first = d.start("a")
        second = d.ask("a")
        thread, _ = d.on_thread(first, step)
        thread.join(10)
        assert first.state == "running"  # nobody to step aside for: a busy one waits already
        light = d.start("b")
        thread, done = d.on_thread(first, step)
        d.waiting(2)
        assert done == []
        light.end()
        thread.join(10)
        assert first.state == "running" and not second.done()
        first.end()
        second.result(10).end()


def test_pieces_let_in_before_a_second_organization_came_step_aside_down_to_the_turns(
    patient: None,
) -> None:
    with desk() as d:
        mine = [d.start("a") for _ in range(3)]
        other = d.ask("b")  # new, so busy: behind three
        threads = [d.on_thread(turn, step)[0] for turn in mine[:2]]
        d.waiting(3)
        threads.append(d.on_thread(mine[2], step)[0])
        threads[2].join(10)
        assert mine[2].state == "running"  # the last one is within the turns
        mine[2].end()
        other.result(10).end()
        until(lambda: sum(turn.state == "running" for turn in mine) == 1)
        for turn in mine[1::-1]:
            until(lambda turn=turn: turn.state == "running")  # type: ignore[misc]
            turn.end()


def test_no_piece_steps_aside_while_it_holds_a_session(patient: None) -> None:
    with desk() as d:
        d.calm("b")
        turn = d.start("a")
        light = d.start("b")

        def work() -> None:
            with holding():
                step()
                with holding():
                    step()
                step()

        thread, done = d.on_thread(turn, work)
        thread.join(10)
        assert done == [None] and turn.waited_s == 0 and turn.state == "running"
        light.end()
        turn.end()


def test_a_light_piece_steps_aside_for_nobody(patient: None) -> None:
    with desk() as d:
        d.calm("b", "c")
        lights = [d.start("b"), d.start("c")]
        waiting = d.ask("a")
        thread, done = d.on_thread(lights[0], step)
        thread.join(10)
        assert done == [None] and not waiting.done()
        for light in lights:
            light.end()
        waiting.result(10).end()


# -- every wait ends ---------------------------------------------------------------------------


def test_a_wait_that_runs_out_lets_the_piece_run_and_is_counted_naming_nobody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "WAIT_S", 0.01)
    heard = Capture()
    with telemetry.override(meter_provider=heard.meter_provider), desk() as d:
        d.calm("org-b")
        first = d.start("org-a")
        light = d.start("org-b")
        second = d.ask("org-a").result(10)  # forced
        assert d.turns.counts() == {"heavy": 2, "light": 1, "waiting": 0, "pieces": 3}

        def work() -> None:
            step()
            with away():
                pass

        thread, done = d.on_thread(first, work)
        thread.join(10)
        assert done == [None] and first.state == "running"
        for turn in (first, second, light):
            turn.end()
    # `clock.override` is of the test's clock; each is measured all the same.
    for name in ("mendari.turns.waited", "mendari.turns.forced", "mendari.turns.wait_ms"):
        assert [one.attributes for one in heard.measured(name)] == [
            {"mendari.turn.at": at} for at in ("start", "session", "return")
        ]
    assert "org-a" not in heard.text() and "org-b" not in heard.text()


def test_one_piece_waits_so_long_in_all_and_no_more_than_its_work_has_left(
    patient: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.db import within

    with desk() as d:
        turn = d.start("a")
        assert d.turns._patience(turn) == module.WAIT_S
        turn.waited_s = module.PIECE_WAIT_S - 0.25
        assert d.turns._patience(turn) == pytest.approx(0.25)
        turn.waited_s = module.PIECE_WAIT_S + 1
        assert d.turns._patience(turn) == 0
        turn.waited_s = 0
        with within(d.now + 0.5):
            assert d.turns._patience(turn) == pytest.approx(0.5)
        turn.end()
    assert module.WAIT_S > 1  # the fixture's; as shipped:
    monkeypatch.undo()
    assert (module.WAIT_S, module.PIECE_WAIT_S) == (1.0, 5.0)


def test_a_wait_takes_nothing_from_the_decisions_deadline(patient: None) -> None:
    """The time a decision waits for its turn is not time its remote calls had: a call still to
    come has what it would have had with turns off, so no turn turns a call into a `timeout`."""
    with desk() as d:
        d.calm("b")
        turn = d.start("a")
        light = d.start("b")
        left: list[float | None] = []

        def work() -> None:
            with deadline.decision_deadline(10.0):
                step()
                left.append(deadline.remaining())

        thread, done = d.on_thread(turn, work)
        d.waiting(1)
        d.now += 4.0
        light.end()
        thread.join(10)
        assert (done, left) == ([None], [10.0])
        assert turn.waited_s == 4.0
        turn.end()


def test_a_wait_after_the_agents_call_takes_nothing_from_the_time_to_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock_override: Callable[..., None]
) -> None:
    """An agent's 4 s of a deadline of 10, 4.5 s waited for a turn as it answers, then a store
    busy for 4 s: the decision is recorded, as with no limit, since 6 s were left for it."""
    now = [1000.0]
    clock_override(monotonic=lambda: now[0])
    monkeypatch.setattr("mendari.core.ids.jitter", lambda _: 0.0)
    turns = Turns(alone=1)
    others: list[Turn] = []

    def ran_out(_: Turn) -> float:
        now[0] += 4.5
        return 0.0

    monkeypatch.setattr(turns, "_patience", ran_out)
    with AuditStore(str(tmp_path / "busy.db")) as store:
        decision = Decision(load_agent(TRIAGE_DIR), store=store, deadline_s=10)
        provider = next(iter(decision.providers.values()))
        answer, record = provider.answer, store.record
        refused: list[float] = []

        def called(inputs: Any) -> Any:
            with away():  # the piece is out, and another takes the one place
                now[0] += 4.0
                others.append(asyncio.run(_held(turns)))
            return answer(inputs)

        def busy(*args: Any, **given: Any) -> Any:
            if len(refused) < 4:
                now[0] += 1.0
                refused.append(now[0])
                raise StoreBusy("lock")
            return record(*args, **given)

        monkeypatch.setattr(provider, "answer", called)
        monkeypatch.setattr(store, "record", busy)

        def work() -> Any:
            TURN.set(turn)
            return decision.decide(message("a refill please"))

        turn = asyncio.run(_held(turns))
        result = contextvars.copy_context().run(work)
        assert turn.waited_s == 4.5 and len(refused) == 4
        assert store.get(result.id) is not None
    for each in (turn, *others):
        each.end()
    assert turns.counts() == IDLE and not turns._said


@pytest.mark.parametrize("given", [False, True], ids=["its own deadline", "a deadline given"])
def test_each_wait_moves_the_time_to_record_and_to_keep_usage_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock_override: Callable[..., None],
    given: bool,
) -> None:
    """3 s waited for a turn before the providers, an agent's 4 s of a deadline of 10, and 2 s
    waited as it answers: 6 s are left to record the decision, as with no limit, and as many to
    keep what it used where the record fails."""
    now = [1000.0]
    clock_override(monotonic=lambda: now[0])

    def waits(seconds: float) -> None:
        now[0] += seconds
        deadline.waited_its_turn(seconds)

    left: dict[str, float | None] = {}
    with AuditStore(str(tmp_path / "failing.db")) as store:
        decision = Decision(load_agent(TRIAGE_DIR), store=store, deadline_s=10)
        provider = next(iter(decision.providers.values()))
        answer = provider.answer

        def called(inputs: Any) -> Any:
            meter = METER.get()
            assert meter is not None
            meter.call("agent")
            now[0] += 4.0
            waits(2.0)
            return answer(inputs)

        def fails(*args: Any, attempt: RecordAttempt, **rest: Any) -> Any:
            left["record"] = time_left()
            attempt.pending = True  # it failed before anything was sent
            raise RuntimeError("not prepared")

        def kept(kind: str, usage: Any) -> None:
            assert usage["agent"].calls == 1
            left["usage"] = time_left()

        monkeypatch.setattr(store, "check_writable", lambda: waits(3.0))
        monkeypatch.setattr(provider, "answer", called)
        monkeypatch.setattr(store, "record", fails)
        monkeypatch.setattr(store, "add_usage", kept)
        with pytest.raises(RuntimeError, match="not prepared"):
            decision.decide(message("a refill please"), due_at=now[0] + 10 if given else None)
    assert left == {"record": pytest.approx(6.0), "usage": pytest.approx(6.0)}


@pytest.mark.parametrize("bound", ["the decision's deadline", "the reads' seconds"])
def test_a_wait_after_a_linked_read_takes_nothing_from_what_follows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock_override: Callable[..., None],
    bound: str,
) -> None:
    """Three linked reads of 2 s, and 3 s waited for a turn after each: the providers, and the
    next reads, have what the reads left, as with no limit."""
    from tests.test_fhir_linked import Ehr, bundle, linked_agent, medication, request_for

    now = [1000.0]
    clock_override(monotonic=lambda: now[0])
    monkeypatch.setattr(linked, "LINK_SECONDS", 60.0 if bound.startswith("the d") else 7.0)
    turns = Turns(alone=1)
    others: list[Turn] = []

    def ran_out(_: Turn) -> float:
        now[0] += 3.0
        return 0.0

    monkeypatch.setattr(turns, "_patience", ran_out)

    class Slow(Ehr):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            now[0] += 2.0
            if not others:  # the piece is out, and another takes the one place
                others.append(asyncio.run(_held(turns)))
            return super().__call__(request)

    decision = Decision(load_agent(linked_agent(tmp_path / "agents")), deadline_s=10)
    provider = decision.providers["reader"]
    answer, left = provider.answer, []

    def timed(inputs: Any) -> Any:
        left.append(deadline.remaining())
        return answer(inputs)

    monkeypatch.setattr(provider, "answer", timed)
    drugs = [medication(f"m{n}", f"RX-{n}") for n in range(3)]
    asks = [request_for(f"r{n}", f"Medication/m{n}") for n in range(3)]
    ehr = Slow(*drugs)

    def work() -> Any:
        TURN.set(turn)
        return decision.decide_fhir(bundle(*asks), links=linked.Linker.of(ehr.client()))[0]

    turn = asyncio.run(_held(turns))
    result = contextvars.copy_context().run(work)
    assert turn.waited_s == 9.0 and len(ehr.reads()) == 3
    assert result.unreadable == () and left == [pytest.approx(4.0)]
    for each in (turn, *others):
        each.end()
    assert turns.counts() == IDLE and not turns._said


def test_a_piece_cancelled_while_it_waits_is_out_of_its_queue(patient: None) -> None:
    """Before it starts, and as it comes back with its body."""
    with desk() as d:
        d.calm("b")
        running = d.start("a")
        asked = d.ask("a")
        asked.cancel()
        d.waiting(0)
        assert d.turns.counts()["pieces"] == 1
        light = d.start("b")

        async def receive() -> Any:
            d.turns._late(running, running.trip)  # the time it keeps its turn, up already
            return {"type": "http.request", "body": b""}

        part = d.run(_awaited(d.turns.receiving(running, receive)))
        d.waiting(1)
        part.cancel()
        d.waiting(0)
        assert d.turns.counts()["pieces"] == 1 and running.state == "out"
        running.end()
        light.end()


def test_a_stop_lets_everyone_go(patient: None) -> None:
    with desk() as d:
        d.calm("b")
        running = d.start("a")
        light = d.start("b")
        waiting = [d.ask("a") for _ in range(4)]
        Stop(0, d.turns).begin()
        more = d.start("a")  # at once, from the stop on
        light.end()
        rest = [each.result(10) for each in waiting]
        for turn in (running, more, *rest):
            turn.end()


def test_a_stop_is_told_from_a_signal_while_the_lock_is_held(patient: None) -> None:
    """The handler runs on the loop's own thread, between two lines of whatever it was doing."""
    with desk() as d, d.turns._lock:
        Stop(0, d.turns).begin()


def test_ending_twice_does_nothing_and_an_ended_piece_waits_for_nobody(patient: None) -> None:
    with desk() as d:
        d.calm("b")
        turn = d.start("a")
        light = d.start("b")
        turn.end()
        turn.end()

        def work() -> None:
            step()
            with away():
                pass

        thread, done = d.on_thread(turn, work)
        thread.join(10)
        assert done == [None] and d.turns.counts()["heavy"] == 0
        light.end()


def test_an_error_in_turns_limits_nothing_and_fails_nothing(
    patient: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    turns = Turns(pair=1)

    def broken(*_: Any) -> bool:
        raise RuntimeError("org-a, a secret")

    monkeypatch.setattr(turns, "_paired", broken)

    async def both() -> None:
        with caplog.at_level(logging.ERROR, logger="mendari.turns"):
            for _ in range(2):
                (await turns.start("org-a")).end()

    asyncio.run(both())
    assert turns.opened
    assert [each.getMessage() for each in caplog.records] == [
        "turns failed and are off until a restart (RuntimeError)"
    ]


def test_many_pieces_of_many_organizations_at_once_leave_nothing_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every road at once, on the machine's own clock, with waits short enough to run out."""
    monkeypatch.setattr(module, "WAIT_S", 0.005)
    monkeypatch.setattr(module, "KEEP_S", 0.0005)
    turns = Turns(pair=2)

    async def piece(n: int) -> None:
        turn = await turns.start(f"o{n % 5}", kept=n % 11 == 0)
        TURN.set(turn)

        def work() -> None:
            for _ in range(3):
                step()
                with holding():
                    step()
                with away():
                    time.sleep(0.0003 * (n % 4))

        try:
            await asyncio.to_thread(work)
        finally:
            turn.end()

    async def all_of_them() -> None:
        tasks = [asyncio.create_task(piece(n)) for n in range(200)]
        await asyncio.sleep(0.02)
        for task in tasks[::7]:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(each is None or isinstance(each, asyncio.CancelledError) for each in results)

    asyncio.run(all_of_them())
    until(lambda: turns.counts() == IDLE, str(turns.counts()))
    assert not turns._said


# -- the three counterexamples of the admission note, as controls --------------------------------


def test_calls_that_never_overlap_never_wait(patient: None) -> None:
    """Four calls of A's every 204 ms, 5 ms apart and 40 ms each, B's the same 102 ms later: no
    two organizations' calls overlap, so B never waits for A nor A for B, and none is refused
    (nothing here refuses)."""
    with desk() as d:
        at: list[tuple[float, int, str, int]] = []
        for cycle in range(6):
            for org, offset in (("a", 0.0), ("b", 0.102)):
                for n in range(4):
                    starts = cycle * 0.204 + offset + n * 0.005
                    at += [(starts, 1, org, cycle * 4 + n), (starts + 0.040, 0, org, cycle * 4 + n)]
        began, asked = d.now, {}
        for when, kind, org, n in sorted(at):
            d.now = began + when
            if kind:
                asked[org, n] = d.ask(org)
                mine = [key for key in d.turns._orgs if d.turns._orgs[key].n]
                assert mine == [org]  # the other holds nothing: whoever waits, waits for its own
            else:
                asked.pop((org, n)).result(10).end()


def test_a_third_organization_waits_its_turn_and_no_longer(patient: None) -> None:
    """Two peers with work waiting all the time: a third, new or long idle, is let in as soon as
    the piece running ends, or the one after it."""
    with desk() as d:
        d.start("b").end()
        running = d.start("a")
        queued = [d.ask(org) for org in ("b", "a", "b", "a")]
        third = d.ask("c")
        for _ in (1, 2):
            running.end()
            d.settle()
            if third.done():
                break
            running = next(each for each in queued if each.done()).result()
            queued = [each for each in queued if not each.done()]
        assert third.done()
        third.result().end()
        for _ in range(len(queued)):
            d.settle()
            let_in = next(each for each in queued if each.done())
            queued.remove(let_in)
            let_in.result().end()


def test_the_busy_organization_keeps_the_time_the_light_one_leaves(patient: None) -> None:
    """A loses the light one's time and no more: one of its pieces runs whenever none of B's
    does."""
    with desk() as d:
        d.calm("b")
        queued = [d.ask("a") for _ in range(6)]
        for n in range(6):
            let_in = next(each for each in queued if each.done())
            queued.remove(let_in)
            light = d.start("b")
            let_in.result().end()
            assert d.turns.counts()["heavy"] == 0
            light.end()
            d.settle()
            assert d.turns.counts()["heavy"] == (n < 5)
            d.now += 1


# -- the most at work at once, whoever asks (`alone`) ------------------------------------------


def test_one_organization_alone_runs_no_more_at_once_than_are_let(patient: None) -> None:
    with desk(pair=0, alone=2) as d:
        running = [d.start("a"), d.start("a")]
        queued = [d.ask("a") for _ in range(3)]
        assert d.turns.counts() == {"heavy": 2, "light": 0, "waiting": 3, "pieces": 5}
        for turn in running:
            turn.end()
        d.settle()
        assert [each.done() for each in queued] == [True, True, False]
        for each in queued:
            each.result(10).end()


def test_with_no_pair_rule_nobody_is_light_and_nobody_steps_aside(patient: None) -> None:
    with desk(pair=0, alone=2) as d:
        d.calm("b")
        busy = d.start("a")
        other = d.start("b")
        assert d.turns.counts()["light"] == 0
        waits = d.ask("b")
        thread, done = d.on_thread(busy, step)
        thread.join(10)
        assert done == [None]
        for turn in (busy, other):
            turn.end()
        waits.result(10).end()


def test_the_organizations_that_wait_for_the_limit_alternate(patient: None) -> None:
    with desk(pair=0, alone=1) as d:
        first, order = d.start("a"), []
        queued = {d.ask(org): org for org in ("a", "a", "a", "b", "b", "b")}
        d.now += 60  # every demand is the pieces each has in hand
        first.end()
        while queued:
            d.settle()
            let_in = next(each for each in queued if each.done())
            order.append(queued.pop(let_in))
            let_in.result().end()
        assert order[0] == "b" and sorted(order[:4]) == ["a", "a", "b", "b"], order


def test_a_kept_hook_never_waits_for_the_limit(patient: None) -> None:
    with desk(pair=0, alone=1) as d:
        running = d.start("a")
        hooks = [d.start("a", kept=True) for _ in range(4)]
        assert d.turns.counts()["heavy"] == 5
        waits = d.ask("a")
        for turn in (running, *hooks[:3]):
            turn.end()
        d.settle()
        assert not waits.done()  # the hook still running has its place
        hooks[3].end()
        waits.result(10).end()


def test_the_pair_rule_is_in_force_only_while_two_are_at_work(patient: None) -> None:
    with desk(pair=1, alone=3) as d:
        d.calm("b")
        d.now += module.HOLD_S
        running = [d.start("a") for _ in range(3)]
        queued = [d.ask("a")]
        light = d.start("b")  # starts all the same, past the limit
        assert d.turns.counts() == {"heavy": 3, "light": 1, "waiting": 1, "pieces": 5}
        running[0].end()
        light.end()
        d.settle()
        assert not queued[0].done()  # two still run, and the limit is one
        d.now += module.HOLD_S
        running[1].end()
        queued[0].result(10).end()
        running[2].end()


def test_a_wait_for_the_limit_that_runs_out_runs_and_is_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    told: list[tuple[str, bool]] = []
    monkeypatch.setattr(module, "WAIT_S", 0.05)
    monkeypatch.setattr(module, "turn_waited", lambda at, _, *, forced: told.append((at, forced)))
    with desk(pair=0, alone=1) as d:
        running = d.start("a")
        waited = d.ask("a").result(10)
        assert told == [("start", True)] and d.turns.counts()["heavy"] == 2
        for turn in (running, waited):
            turn.end()


def test_a_stop_releases_whoever_waits_for_the_limit(patient: None) -> None:
    with desk(pair=0, alone=1) as d:
        running = d.start("a")
        queued = [d.ask("a") for _ in range(3)]
        d.turns.open()
        running.end()
        for each in queued:
            each.result(10)
        d.start("a").end()
        for each in queued:
            each.result().end()


def test_the_servers_own_stop_ends_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What `mendari serve` begins at the signal reaches the turns of the server it stops."""
    monkeypatch.delenv("MENDARI_DECISIONS_AT_WORK", raising=False)
    monkeypatch.setattr(deadline, "_STOP", None)  # the process's, given back after the test
    app = create_app(db_path=tmp_path / "stops.db", agents_paths=[TRIAGE_DIR])
    assert app.state.turns.alone == AT_WORK and not app.state.turns.opened
    app.state.stop.begin()
    assert app.state.turns.opened


# -- served ------------------------------------------------------------------------------------


def two_organizations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **given: str
) -> tuple[FastAPI, dict[str, dict[str, str]]]:
    from tests.test_limits import sign_in_on

    for name, value in {"MENDARI_TURNS": "1", **given}.items():
        monkeypatch.setenv(name, value)
    sign_in_on(monkeypatch, "off")
    tmp_path.mkdir(exist_ok=True)
    database = str(tmp_path / "two.db")
    app = create_app(db_path=database, agents_paths=[TRIAGE_DIR], providers=BOTH_ON_THE_SERVICE)
    with AuditStore(database) as store:
        keys = {
            org: store.create_api_key(name=org, role="service", org=org, created_by="t")["key"]
            for org in ("org-a", "org-b")
        }
    return app, {org: {"authorization": f"Bearer {key}"} for org, key in keys.items()}


def test_a_server_with_turns_decides_the_same_and_gives_every_turn_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two organizations' decisions, keyed and not, a first use of each key and known ones, a
    replay, a refusal at sign-in and one at the route: each answers as it does without turns, and
    no slot or turn is left held."""
    release = stalled_service(monkeypatch)
    release.set()
    app, headers = two_organizations(tmp_path, monkeypatch)
    with serving(app) as base, httpx.Client(base_url=base, timeout=60) as http:
        asked = [
            in_background(
                partial(http.post, DECIDE, json=message("a refill"), headers=headers[org])
            )
            for org in ("org-a", "org-b") * 12
        ]
        answers = []
        for thread, got in asked:
            thread.join(60)
            answers.append(got[0])
        assert [each.status_code for each in answers] == [200] * 24
        assert len({each.json()["outcome"] for each in answers}) == 1
        keyed = {**headers["org-a"], "idempotency-key": "k-" + "1" * 30}
        first = http.post(DECIDE, json=message("keyed"), headers=keyed)
        again = http.post(DECIDE, json=message("keyed"), headers=keyed)
        assert again.headers["Idempotent-Replayed"] == "true"
        assert first.json()["id"] == again.json()["id"]
        wrong = {"authorization": "Bearer ohk_" + "x" * 40}
        assert http.post(DECIDE, json=message("who"), headers=wrong).status_code == 401
        assert http.post(DECIDE, json=[1], headers=headers["org-a"]).status_code == 422
        assert app.state.turns.counts() == IDLE and app.state.model_work.held() == 0
        assert not app.state.turns._said


def test_a_served_request_holds_no_turn_while_its_body_is_on_its_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stalled_service(monkeypatch).set()
    app, headers = two_organizations(tmp_path, monkeypatch)
    body = json.dumps(message("a refill")).encode()
    with serving(app) as base:
        host = urlsplit(base)
        assert host.hostname and host.port
        lines = [f"POST {DECIDE} HTTP/1.1", "host: x", "connection: close"]
        lines += ["content-type: application/json", f"content-length: {len(body)}"]
        lines += [f"{name}: {value}" for name, value in headers["org-a"].items()]
        with socket.create_connection((host.hostname, host.port), timeout=30) as caller:
            caller.sendall("\r\n".join([*lines, "", ""]).encode() + body[:5])
            until(lambda: app.state.model_work.held() == 1)
            until(lambda: app.state.turns._given > 0 and app.state.turns.counts() == IDLE)
            assert app.state.model_work.held() == 1  # its slot, and no turn
            caller.sendall(body[5:])
            answered = b"".join(iter(partial(caller.recv, 65536), b""))
        assert answered.startswith(b"HTTP/1.1 200")
        until(lambda: app.state.model_work.held() == 0)
        assert app.state.turns.counts() == IDLE


def test_a_replay_gives_its_turn_back_with_its_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before its route, which may wait for the request that holds the key."""
    stalled_service(monkeypatch).set()
    app, headers = two_organizations(tmp_path, monkeypatch)
    keyed = {**headers["org-a"], "idempotency-key": "k-" + "2" * 30}
    with TestClient(app) as client:
        first = client.post(DECIDE, json=message("keyed"), headers=keyed)
        given, seen = app.state.turns._given, []
        call = Idempotency.__call__

        async def routed(self: Any, scope: Any, receive: Any, send: Any) -> None:
            seen.append(app.state.turns.counts())
            await call(self, scope, receive, send)

        monkeypatch.setattr(Idempotency, "__call__", routed)
        again = client.post(DECIDE, json=message("keyed"), headers=keyed)
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]
    assert app.state.turns._given > given  # it had one, by its key's hint
    assert seen == [IDLE]


def test_a_decision_waiting_on_its_agents_service_holds_no_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = stalled_service(monkeypatch)
    app, headers = two_organizations(tmp_path, monkeypatch)
    with serving(app) as base, httpx.Client(base_url=base, timeout=60) as http:
        asked = [
            in_background(
                partial(http.post, DECIDE, json=message("a refill"), headers=headers[org])
            )
            for org in ("org-a", "org-a", "org-b")
        ]
        until(lambda: app.state.model_work.held() == 3)
        until(lambda: app.state.turns.counts() == IDLE)  # three slots held, and no turn
        release.set()
        for thread, got in asked:
            thread.join(60)
            assert got[0].status_code == 200
        assert app.state.turns.counts() == IDLE


def test_a_wrong_hint_is_corrected_once_sign_in_says_whose_the_key_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.server.capacity import Seen

    stalled_service(monkeypatch).set()
    app, headers = two_organizations(tmp_path, monkeypatch)
    started: list[str] = []
    start = Turns.start

    async def told(self: Turns, org: str, *, kept: bool = False) -> Turn:
        started.append(org)
        return await start(self, org, kept=kept)

    monkeypatch.setattr(Turns, "start", told)
    with TestClient(app) as client:
        ask = {"json": message("a refill"), "headers": headers["org-a"]}
        assert client.post(DECIDE, **ask).status_code == 200  # type: ignore[arg-type]
        assert started == ["org-a"]  # no hint: after sign-in
        assert client.post(DECIDE, **ask).status_code == 200  # type: ignore[arg-type]
        assert started == ["org-a"] * 2  # hinted, and once
        monkeypatch.setattr(Seen, "of", lambda *_: "org-b")
        started.clear()
        assert client.post(DECIDE, **ask).status_code == 200  # type: ignore[arg-type]
        assert started == ["org-b", "org-a"]
    assert app.state.turns.counts() == IDLE and app.state.model_work.held() == 0


def test_a_hook_in_a_kept_slot_is_served_while_a_light_one_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stalled_service(monkeypatch).set()
    monkeypatch.setenv("MENDARI_TURNS", "1")
    kept: list[bool] = []
    start = Turns.start

    async def told(self: Turns, org: str, *, kept_: bool = False, **given: bool) -> Turn:
        kept.append(given["kept"])
        return await start(self, org, **given)

    monkeypatch.setattr(Turns, "start", told)
    app = create_app(
        db_path=tmp_path / "hook.db", agents_paths=[TRIAGE_DIR], providers=BOTH_ON_THE_SERVICE
    )
    with TestClient(app) as client:
        assert client.post(HOOK, json=hook_request()).status_code == 200
    assert kept == [True] and app.state.turns.counts() == IDLE


@pytest.mark.skipif(POSTGRES_URL is None, reason="needs MENDARI_TEST_DATABASE_URL")
def test_a_session_steps_aside_before_it_asks_for_a_connection(patient: None) -> None:
    """On Postgres, where a busy organization's sessions would queue a light one's: the piece
    waits with every connection of every pool free, and with one open it waits for nobody."""
    with postgres_target() as url, AuditStore(url) as store:
        backend = store._db
        assert isinstance(backend, PostgresBackend)
        pools = [backend._readers, backend._writers, backend._counters]

        def said() -> list[dict[str, int]]:
            return [pool.get_stats() for pool in pools if pool is not None]

        # A store just opened may have a connection still on its way: its pool counts it already.
        until(lambda: all(each["pool_available"] == each["pool_size"] for each in said()))
        asked = [each.get("requests_num", 0) for each in said()]
        assert len(asked) == 3
        with desk() as d:
            d.calm("b")
            turn = d.start("a")
            light = d.start("b")

            def read() -> int:
                with backend.session(exclusive=False) as db:
                    return int(db.all("SELECT 1 AS one")[0]["one"])

            thread, done = d.on_thread(turn, read)
            d.waiting(1)
            for each in said():
                assert each["pool_available"] == each["pool_size"]
                assert not each.get("requests_waiting")
            assert [each.get("requests_num", 0) for each in said()] == asked
            light.end()
            thread.join(10)
            assert done == [1]
            assert sum(each.get("requests_num", 0) for each in said()) == sum(asked) + 1
            between: list[Any] = []

            def two() -> None:
                with backend.session(exclusive=False) as db:
                    db.all("SELECT 1 AS one")
                    between.append(d.start("b"))
                    between.append(read())

            thread, done = d.on_thread(turn, two)
            thread.join(10)
            assert done == [None] and between[1] == 1
            between[0].end()
            turn.end()


def test_a_server_with_the_limit_decides_the_same_over_slow_agents_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More decisions than the limit are at their agent's service together, and what each comes
    to is what it comes to without the limit. Then a caller gone while its piece waits leaves no
    slot and no turn held."""

    release = stalled_service(monkeypatch)

    def served(at_work: str) -> list[Any]:
        release.clear()
        serving_app, headers = two_organizations(
            tmp_path / at_work,
            monkeypatch,
            MENDARI_TURNS="0",
            MENDARI_DECISIONS_AT_WORK=at_work,
            MENDARI_MAX_DECISIONS_PER_ORG="0",
        )
        work, turns = serving_app.state.model_work, serving_app.state.turns
        with serving(serving_app) as base, httpx.Client(base_url=base, timeout=60) as http:
            asked = [
                in_background(
                    partial(http.post, DECIDE, json=message("a refill"), headers=headers["org-a"])
                )
                for _ in range(20)
            ]
            until(lambda: work.held() == 20)
            if at_work == "2":
                until(lambda: turns.counts() == IDLE)  # all twenty are out together
            release.set()
            for thread, _ in asked:
                thread.join(60)
            answers = [got[0] for _, got in asked]
            assert [each.status_code for each in answers] == [200] * 20
            told = ("outcome", "priority", "reasons", "errors")
            come_to = [[each.json()[name] for name in told] for each in answers]
            assert work.held() == 0
            if at_work == "2":
                assert turns.counts() == IDLE and not turns._said
                held = [
                    asyncio.run(_held(turns)) for _ in range(2)
                ]  # the limit, taken by two pieces of the test's
                with pytest.raises(httpx.ReadTimeout):
                    http.post(DECIDE, json=message("gone"), headers=headers["org-a"], timeout=0.2)
                for turn in held:
                    turn.end()
                until(lambda: work.held() == 0)
                until(lambda: turns.counts() == IDLE)
        return come_to

    assert served("0") == served("2")


def test_only_a_decision_waits_for_a_turn_at_work_not_a_replay_or_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patient: None
) -> None:
    """While the limit is full, what sign-in and the checks after it answer is answered at once,
    though its key is one this process has seen: a replay, a caller over its day, a revoked key.
    A decision waits, and goes on as a turn is given back."""
    release = stalled_service(monkeypatch)
    release.set()
    app, headers = two_organizations(
        tmp_path,
        monkeypatch,
        MENDARI_TURNS="0",
        MENDARI_DECISIONS_AT_WORK="2",
        MENDARI_PRINCIPAL_DAILY_LIMIT="2",
    )
    work, turns = app.state.model_work, app.state.turns
    with serving(app) as base, httpx.Client(base_url=base, timeout=60) as http:
        keyed = {**headers["org-a"], "idempotency-key": "k-" + "1" * 30}
        first = http.post(DECIDE, json=message("keyed"), headers=keyed)
        assert first.status_code == 200
        assert http.post(DECIDE, json=message("b"), headers=headers["org-b"]).status_code == 200
        until(lambda: turns.counts() == IDLE)
        held = [asyncio.run(_held(turns)) for _ in range(2)]
        # Far less than a turn would be waited for here (`patient`), and far more than an answer.
        soon = partial(http.post, DECIDE, timeout=15)
        again = soon(json=message("keyed"), headers=keyed)
        assert again.headers["Idempotent-Replayed"] == "true"
        assert again.json()["id"] == first.json()["id"]
        thread, got = in_background(
            partial(http.post, DECIDE, json=message("waits"), headers=headers["org-a"])
        )
        until(lambda: turns.counts()["waiting"] == 1)
        assert soon(json=message("over"), headers=headers["org-a"]).status_code == 429
        with AuditStore(str(tmp_path / "two.db")) as store:
            (key,) = [each for each in store.api_keys("org-b") if each["name"] == "org-b"]
            assert store.revoke_api_key(key["id"], "org-b", revoked_by="t")
        assert soon(json=message("revoked"), headers=headers["org-b"]).status_code == 401
        assert not got and turns.counts()["waiting"] == 1
        for turn in held:
            turn.end()
        thread.join(60)
        assert got[0].status_code == 200
        until(lambda: work.held() == 0 and turns.counts() == IDLE)
        assert not turns._said


async def _held(turns: Turns) -> Turn:
    return await turns.start("org-a")


def test_the_wait_as_a_decision_starts_is_in_the_requests_time_and_not_in_the_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the guide says of the two (`test_the_pages_say_what_the_limit_does`)."""
    monkeypatch.setattr(module, "WAIT_S", 0.5)
    told: list[tuple[str, float]] = []
    monkeypatch.setattr(module, "turn_waited", lambda at, s, *, forced: told.append((at, s)))
    stalled_service(monkeypatch).set()
    app, headers = two_organizations(
        tmp_path, monkeypatch, MENDARI_TURNS="0", MENDARI_DECISIONS_AT_WORK="2"
    )
    turns = app.state.turns
    with serving(app) as base, httpx.Client(base_url=base, timeout=60) as http:
        held = [asyncio.run(_held(turns)) for _ in range(2)]
        began = time.monotonic()
        answer = http.post(DECIDE, json=message("a refill"), headers=headers["org-a"])
        took = time.monotonic() - began
        for turn in held:
            turn.end()
    assert answer.status_code == 200
    waits = {at: sum(s for where, s in told if where == at) for at in ("start", "return")}
    assert waits["start"] >= 0.5 and waits["return"] >= 0.5
    with AuditStore(str(tmp_path / "two.db")) as store:
        row = store.get(answer.json()["id"])
    assert row is not None
    recorded = row["latency_ms"] / 1000
    assert waits["return"] <= recorded <= took - waits["start"]


def test_the_pages_say_what_the_limit_does() -> None:
    root = Path(__file__).parents[1]

    def page(name: str) -> str:
        return " ".join((root / name).read_text(encoding="utf-8").split())

    guide = page("docs/deploying-with-phi.md")
    assert "One organization alone is never limited" not in guide
    assert "One organization alone meets `MENDARI_DECISIONS_AT_WORK` only." in guide
    assert "is in the request's latency and in `mendari.turns.wait_ms` only" in guide
    # Never waiting is not the same as not counted (`test_a_kept_hook_never_waits_for_the_limit`,
    # `test_a_wait_for_the_limit_that_runs_out_runs_and_is_counted`).
    assert "**Never waiting, but counted while they run:** a decision in a slot CDS Hooks keep" in (
        guide
    )
    assert "Where `MENDARI_MAX_DECISIONS` is 0 there is no limit here unless you set one" in guide
    # The trial's load was fixed: twice the benchmark's figure, not twice each machine's own.
    assert "At twice what the server can do" not in guide
    assert "Offered twice the rate our benchmark measures" in guide
    assert "2.2 to 5.3 times what these servers accepted without the limit" in guide
    record = page("docs/decisions/ADR-0029-every-wait-is-bounded.md")
    assert "A hook in a slot kept for it never waits, but counts while it runs" in record
    changes = page("CHANGELOG.md")
    assert "no organization waits for another's turn" not in changes
    assert "Unset, no organization is put before another: all share the next entry's limit" in (
        changes
    )
    assert "No decision's outcome changes, but for one case at `MENDARI_PROVIDER_DRAW_WIDTH=2`" in (
        changes
    )
    standard = page("docs/engineering-standard.md")
    assert "in 29 of the 42 jobs with every admitted decision at work" in standard
    assert "by one process in 3 of 126 runs" in standard
