# SPDX-License-Identifier: Apache-2.0
"""The integrator as the server runs it (ADR-0039, point 4, "When it runs"; notes/plans/e5-log.md,
phase 2): a thread of the app's (`core/log/runner.py`, `LogRunner`) that turns every batch, again at
once while a turn says `more`, tells the app's signal after a turn that signed, signs a heartbeat
when no head was signed for an hour, alerts each of `log.order`, `log.untrusted`, `log.clock` and
`log.lagging` once an episode, and stops with the drain and with the app. A turn that raises never
ends it; a crash at each fail point leaves nothing half written, and the next runner integrates it.

Most of it is driven a batch at a time (`LogRunner.step`) on the test's own thread, its clock the
test's; the thread itself is started by the app, as `mendari serve` starts it. Every event and key
is synthetic."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import settings
from mendari.core import clock, failpoints
from mendari.core.audit import LOG_ORIGIN, AuditStore
from mendari.core.audit._log import ALIVE_S
from mendari.core.log import runner as runner_module
from mendari.core.log.integrator import Integrator, Turn
from mendari.core.log.receipts import Signal
from mendari.core.log.runner import HEARTBEAT_S, LAG_READ_S, LogRunner
from mendari.errors import MendariError, StoreBusy
from mendari.providers import deadline
from mendari.server.app import create_app
from tests.conftest import hosted as as_hosted
from tests.conftest import message
from tests.support.log_http import ACTIONS, KEY, REFILL, minis, signing
from tests.support.log_tables import direct, notes, taken, verified
from tests.test_log_integrator import Hands, chained, every_event_is_a_leaf, hands, store, target

__all__ = ["hands", "store", "target"]  # fixtures, used by name

LOG = settings.LogSettings(key=KEY, next_key=None, batch_ms=50, lag_alert_s=300)


class Said:
    """The alerts a runner sent: (kind, why)."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def __call__(self, kind: str, why: str) -> None:
        self.sent.append((kind, why))

    @property
    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.sent]


def named(store: AuditStore, log: settings.LogSettings = LOG) -> settings.LogSettings:
    """`log` with the name of the log `store` opened as its MENDARI_LOG_ORIGIN, as an install
    sets it, unless it names one."""
    if log.origin is not None:
        return log
    with store._db.snapshot() as db:
        row = db.one("SELECT value FROM settings WHERE name = ?", (LOG_ORIGIN,))
    assert row is not None
    return replace(log, origin=str(row["value"]))


def runner_of(
    store: AuditStore, log: settings.LogSettings = LOG, **options: Any
) -> tuple[LogRunner, Said, Signal]:
    said, signal = Said(), Signal()
    log = named(store, log)
    return LogRunner(store, log, signal=signal, alert=said, **options), said, signal


class Scripted:
    """An integrator whose turns are the test's."""

    def __init__(self, *turns: Turn) -> None:
        self.turns = list(turns)
        self.asked: list[dict[str, bool]] = []

    def turn(self, **options: bool) -> Turn:
        self.asked.append(options)
        return self.turns.pop(0) if self.turns else Turn()


# -- a batch --------------------------------------------------------------------------------------


def test_a_batch_turns_while_a_turn_says_more_and_tells_the_signal_once_it_signed(
    store: AuditStore,
) -> None:
    script = Scripted(Turn(more=True), Turn(leaves=3, more=True), Turn(leaves=1, signed=True))
    runner, said, signal = runner_of(store, integrator=script)
    seen = signal.seen()
    turns = runner.step()
    assert [turn.leaves for turn in turns] == [0, 3, 1]
    assert signal.seen() == seen + 1  # once, after the turn that signed
    assert said.sent == []


def test_a_batch_that_signed_nothing_tells_no_one(store: AuditStore) -> None:
    runner, _, signal = runner_of(store, integrator=Scripted(Turn(leaves=2)))
    seen = signal.seen()
    runner.step()
    assert signal.seen() == seen


def test_the_runner_integrates_what_was_chained_and_the_log_verifies(
    store: AuditStore, target: str
) -> None:
    runner, said, _ = runner_of(store)
    chained(store, 5_000)  # past one turn's events
    runner.step()
    every_event_is_a_leaf(target)
    assert verified(target, KEY).leaves == 5_001
    assert said.sent == []


def test_a_heartbeat_is_signed_once_no_head_was_signed_for_an_hour(
    store: AuditStore, target: str, hands: Hands
) -> None:
    runner, _, _ = runner_of(store)
    chained(store, 2)
    runner.step()
    assert len(notes(target)) == 1
    hands.ahead(seconds=HEARTBEAT_S - 1)
    runner.step()
    assert len(notes(target)) == 1
    hands.ahead(seconds=1)
    runner.step()
    assert len(notes(target)) == 2  # the same size, a later time
    runner.step()
    assert len(notes(target)) == 2  # the hour starts again from it
    verified(target, KEY)


# -- alerts ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["log.order", "log.untrusted", "log.clock"])
def test_an_alert_a_turn_says_is_sent_once_an_episode(store: AuditStore, kind: str) -> None:
    script = Scripted(
        Turn(alert=kind, why="first"),
        Turn(alert=kind, why="again"),
        Turn(ran=False),  # lost a race: says nothing of the log
        Turn(alert=kind, why="still"),
        Turn(leaves=1, signed=True),  # it is over
        Turn(alert=kind, why="anew"),
    )
    runner, said, _ = runner_of(store, integrator=script)
    for _ in range(6):
        runner.step()
    assert said.sent == [(kind, "first"), (kind, "anew")]


def test_a_log_altered_in_the_database_alerts_untrusted_once(
    store: AuditStore, target: str
) -> None:
    runner, said, _ = runner_of(store)
    chained(store, 3)
    runner.step()
    with direct(target) as db:
        db.all("UPDATE log_tiles SET hashes = ? WHERE level = 0", (bytes(32 * 4),))
    chained(store, 1)
    for _ in range(3):
        runner.step()
    assert said.kinds == ["log.untrusted"]
    assert len(notes(target)) == 1  # nothing signed over it


def test_a_lag_past_its_bound_alerts_lagging_once_until_it_falls(
    store: AuditStore, target: str, hands: Hands
) -> None:
    """With the key set and the heads not following (the signer's clock held back here), the oldest
    event no head covers ages past `MENDARI_LOG_LAG_ALERT_S`: one `log.lagging`, read at most once
    a minute; once a head covers it, the next episode alerts again."""
    runner, said, _ = runner_of(store, replace(LOG, lag_alert_s=60))
    chained(store, 1)
    runner.step()  # signed: nothing is behind
    held = Scripted(*[Turn() for _ in range(10)])
    stuck, said, _ = runner_of(store, replace(LOG, lag_alert_s=60), integrator=held)
    chained(store, 2)
    stuck.step()
    assert said.kinds == []
    hands.ahead(seconds=LAG_READ_S + 1)
    stuck.step()
    assert [kind for kind, _ in said.sent] == ["log.lagging"]
    assert "2 events" in said.sent[0][1]
    hands.ahead(seconds=LAG_READ_S + 1)
    stuck.step()
    assert said.kinds == ["log.lagging"]  # once an episode
    Integrator(store, KEY).turn()  # a head covers them
    hands.ahead(seconds=LAG_READ_S + 1)
    stuck.step()
    chained(store, 1)
    hands.ahead(seconds=LAG_READ_S + 1)
    stuck.step()
    assert said.kinds == ["log.lagging", "log.lagging"]
    assert runner.lag()["behind"] == 1


def test_without_a_key_nothing_is_lagging(store: AuditStore, hands: Hands) -> None:
    """Heads are not signed by design: the lag is shown, never alerted."""
    runner, said, _ = runner_of(store, replace(LOG, key=None, lag_alert_s=60))
    chained(store, 3)
    runner.step()
    hands.ahead(hours=2)
    runner.step()
    assert said.sent == []
    assert runner.lag()["behind"] == 3


# -- the log's name, held outside the database (ADR-0039, point 12) ------------------------------


def test_a_key_with_no_log_name_set_signs_nothing_and_says_so(
    store: AuditStore, target: str
) -> None:
    """A runner given a key and no log's name (the settings refuse that pair,
    `settings.log_settings`; this is the integrator's own refusal, for a caller that builds one
    without them): the key signs no log whose name only the database holds. Decisions go on;
    `log.untrusted` is said once, naming the setting."""
    said, signal = Said(), Signal()
    runner = LogRunner(store, replace(LOG, origin=None), signal=signal, alert=said)
    chained(store, 2)
    for _ in range(3):
        runner.step()
    assert said.kinds == ["log.untrusted"]
    assert "MENDARI_LOG_ORIGIN" in said.sent[0][1]
    assert notes(target) == []


def test_a_log_named_in_the_database_alone_is_never_signed(store: AuditStore, target: str) -> None:
    """Whoever writes the database alone renames its log (as `mendari log reopen` does) and
    restarts the engines: the key signs nothing of it, before or after the restart, until the
    settings name it, as the person who ran the reopening sets them."""
    named_before = named(store).origin
    runner, said, _ = runner_of(store)
    chained(store, 2)
    runner.step()
    assert len(notes(target)) == 1
    store.reopen_log("elsewhere.example/mendari/log", by="someone", engines_stopped=True)
    chained(store, 1)
    restarted, said, _ = runner_of(store, replace(LOG, origin=named_before))
    for _ in range(3):
        restarted.step()
    assert said.kinds == ["log.untrusted"]
    assert notes(target) == []  # the new log is not signed on
    set_by_them, said, _ = runner_of(store, replace(LOG, origin="elsewhere.example/mendari/log"))
    set_by_them.step()
    assert said.sent == [] and len(notes(target)) == 1


def test_a_running_engine_says_so_and_a_reopening_beside_it_is_refused(
    store: AuditStore, hands: Hands
) -> None:
    """The runner writes `log.alive` with its lag, once a minute: a reopening within `ALIVE_S` of
    it is refused, unless told every engine is stopped, and allowed once it is old."""
    runner, _, _ = runner_of(store)
    chained(store, 1)
    runner.step()
    with pytest.raises(MendariError, match="--engines-stopped"):
        store.reopen_log("restored.example/mendari/log", by="someone")
    hands.ahead(seconds=ALIVE_S + 1)
    said = store.reopen_log("restored.example/mendari/log", by="someone")
    assert said["origin"] == "restored.example/mendari/log"


def skewed(seconds: float) -> Any:
    """The engine's clock `seconds` from the database's, the chain still stamped by the
    database's (no `chain_uses_clock`): two machines' clocks that disagree."""
    return clock.override(
        utc=lambda: datetime.now(UTC) + timedelta(seconds=seconds), monotonic=time.monotonic
    )


@pytest.mark.parametrize("ahead", [1000, -1000])
def test_the_lag_is_read_on_the_clock_the_chain_is_stamped_with(
    store: AuditStore, ahead: int
) -> None:
    """The chain's times are the database's: the lag is the database's time now less the oldest
    event's, never an engine's clock against them (an engine whose clock is off by minutes would
    say the log is minutes behind, or never behind)."""
    chained(store, 2)
    with skewed(ahead):
        said = store.log_lag()
    assert said["behind"] == 2
    assert said["behind_s"] < 60


@pytest.mark.parametrize(("writer", "reader"), [(1000, 0), (0, 1000), (-1000, 0)])
def test_an_engine_s_word_that_it_runs_is_read_on_one_clock(
    store: AuditStore, writer: int, reader: int
) -> None:
    """`log.alive` is stamped and compared on the database's clock: an engine whose clock is off
    by minutes still refuses a reopening beside it, and one run on such a machine still
    refuses."""
    with skewed(writer):
        store.log_alive()
    with skewed(reader), pytest.raises(MendariError, match="--engines-stopped"):
        store.reopen_log("restored.example/mendari/log", by="someone")


# -- what goes wrong ------------------------------------------------------------------------------


def test_a_turn_that_raises_never_ends_the_runner(store: AuditStore, target: str) -> None:
    runner, said, _ = runner_of(store)
    chained(store, 2)
    with failpoints.install({"log.integrate.read": failpoints.fail(MendariError("synthetic"))}):
        assert runner.step() == []
    assert taken(target)["log_heads"] == []
    runner.step()
    every_event_is_a_leaf(target)
    assert said.sent == []


def test_a_lag_read_that_raises_never_ends_the_thread(
    store: AuditStore, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lag read the database does not answer once (a dropped connection) is read again in a
    minute; the thread goes on, and signs the events chained after it."""
    runner, said, _ = runner_of(store)
    real, calls = store.log_lag, []

    def once() -> dict[str, int]:
        calls.append(1)
        if len(calls) == 1:
            raise StoreBusy("connection")
        return real()

    monkeypatch.setattr(store, "log_lag", once)
    runner.start()
    try:
        wait_for(lambda: calls)
        chained(store, 3)
        wait_for(lambda: len(notes(target)) >= 1 and runner.lag()["behind"] == 0)
        assert runner.running
    finally:
        runner.stop()
    every_event_is_a_leaf(target)
    assert said.sent == []


def test_a_batch_that_raises_whole_never_ends_the_thread(
    store: AuditStore, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever a batch raises, the stop alone ends the thread (ADR-0039, point 4)."""
    runner, _, _ = runner_of(store)
    real, calls = runner.step, []

    def step() -> list[Turn]:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("synthetic")
        return real()

    monkeypatch.setattr(runner, "step", step)
    runner.start()
    try:
        chained(store, 2)
        wait_for(lambda: len(calls) > 1 and len(notes(target)) >= 1)
        assert runner.running
    finally:
        runner.stop()


def test_turns_that_always_raise_are_alerted_as_lagging(
    store: AuditStore, target: str, hands: Hands
) -> None:
    """An integrator whose every turn raises (an error that is no `LogRefused`) signs nothing: the
    lag is read after each batch all the same, so `log.lagging`, the runbook's backstop for an
    integrator that stopped, fires once its bound is passed."""
    runner, said, _ = runner_of(store, replace(LOG, lag_alert_s=60))
    chained(store, 1)
    runner.step()
    chained(store, 5)
    with failpoints.install({"log.integrate.read": failpoints.fail(MendariError("synthetic"))}):
        for _ in range(3):
            hands.ahead(seconds=LAG_READ_S + 1)
            assert runner.step() == []
    assert said.kinds == ["log.lagging"]
    assert "5 events" in said.sent[0][1]


def test_a_head_another_engine_signed_tells_the_signal(store: AuditStore, target: str) -> None:
    """Two engines on one database: the other wins the log's lock and signs. This runner's next
    turn signs nothing, and sees that newer head: it tells the signal, so that a request here
    waiting for its receipt reads it now, not when its wait runs out."""
    runner, _, signal = runner_of(store)
    chained(store, 1)
    runner.step()
    told = signal.seen()
    chained(store, 2)
    assert Integrator(store, KEY).turn().signed  # the other engine
    turns = runner.step()
    assert not any(turn.signed for turn in turns)
    assert signal.seen() == told + 1
    runner.step()
    assert signal.seen() == told + 1  # once a head: nothing newer since


def test_two_engines_a_wait_for_a_receipt_ends_within_a_few_batches(
    tmp_path: Path, db_target: str, keyed: None
) -> None:
    """Two engines on one database, each with its thread: whichever signs, a wait on either ends
    once a head covers its leaf."""
    first = create_app(db_path=db_target, agents_paths=minis(tmp_path / "a"))
    second = create_app(db_path=db_target, agents_paths=minis(tmp_path / "b"))
    with TestClient(first) as one, TestClient(second):
        took = []
        for _ in range(8):
            began = time.monotonic()
            answered = one.post(
                f"/api/agents/{ACTIONS}/decide", json=message(REFILL), headers={"Prefer": "wait=5"}
            )
            took.append(time.monotonic() - began)
            assert "status" not in answered.json()["receipt"], answered.text
    assert max(took) < 4.0, took  # a few batches of 50 ms, under a loaded machine


@pytest.mark.parametrize("point", ["log.integrate.read", "log.sign", "log.integrate.write"])
def test_a_crash_at_each_fail_point_leaves_nothing_half_written(
    store: AuditStore, target: str, point: str
) -> None:
    """The process dies at the point: what the turn built is gone, and the next process's runner
    integrates it all."""
    runner, _, _ = runner_of(store)
    chained(store, 300)
    runner.step()
    chained(store, 5)
    before = taken(target)
    dying, _, _ = runner_of(store)
    with failpoints.install({point: failpoints.crash()}), pytest.raises(failpoints.Crash):
        dying.step()
    assert taken(target) == before
    after, _, _ = runner_of(store)
    assert [turn.leaves for turn in after.step()] == [5]
    every_event_is_a_leaf(target)
    verified(target, KEY)


# -- the thread -----------------------------------------------------------------------------------


@pytest.fixture
def keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    signing(monkeypatch)
    monkeypatch.setenv("MENDARI_LOG_BATCH_MS", "50")


def wait_for(condition: Any, seconds: float = 10.0) -> None:
    ends = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < ends, "not within the time"
        time.sleep(0.02)


def test_the_server_integrates_on_a_thread_of_its_own(
    tmp_path: Path, db_target: str, keyed: None
) -> None:
    """Started with the app, as `mendari serve` starts it: a decision's receipt is full within a
    few batches, and no turn ran on a request's thread."""
    ran_on: set[str] = set()
    turn = Integrator.turn

    def watched(self: Integrator, **options: Any) -> Turn:
        ran_on.add(threading.current_thread().name)
        return turn(self, **options)

    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Integrator, "turn", watched)
        with TestClient(app) as client:
            assert app.state.log_runner.running
            answered = client.post(f"/api/agents/{ACTIONS}/decide", json=message(REFILL))
            assert answered.status_code == 200, answered.text
            decision = answered.json()["id"]
            wait_for(lambda: client.get(f"/api/log/receipts/{decision}").status_code == 200)
            waited = client.post(
                f"/api/agents/{ACTIONS}/decide", json=message(REFILL), headers={"Prefer": "wait=5"}
            )
            assert "status" not in waited.json()["receipt"]  # full, within the wait
        assert not app.state.log_runner.running  # stopped with the app
    assert ran_on == {runner_module.THREAD}


def test_the_thread_stops_when_the_drain_begins(
    tmp_path: Path, keyed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The drain's stop is the process's (`deadline.stop_by`): undone with this test.
    monkeypatch.setattr(deadline, "_STOP", None)
    app = create_app(db_path=tmp_path / "drain.db", agents_paths=minis(tmp_path))
    with TestClient(app):
        assert app.state.log_runner.running
        app.state.stop.begin()
        wait_for(lambda: not app.state.log_runner.running, 5.0)


def test_no_thread_is_started_on_vercel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A function there lives for its request: the scheduled job integrates instead."""
    as_hosted(monkeypatch)
    app = create_app(db_path=tmp_path / "hosted.db", agents_paths=minis(tmp_path))
    with TestClient(app):
        assert not app.state.log_runner.running
    assert not [t for t in threading.enumerate() if t.name == runner_module.THREAD]


def test_a_malformed_log_setting_stops_the_server_at_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_LOG_KEY", "not a key")
    with pytest.raises(MendariError, match="MENDARI_LOG_KEY"):
        create_app(db_path=tmp_path / "bad.db", agents_paths=minis(tmp_path))


def test_a_signal_wakes_each_wait_and_passes_over_a_loop_that_closed() -> None:
    """A wait in a thread and one on an event loop each see a head signed since `seen`, at once
    where one already was; `wake` ends a wait on a loop with no head (it looks again), and a wait
    whose loop closed under it keeps neither `notify` nor `wake` from the others."""
    signal = Signal()
    seen = signal.seen()
    assert signal.wait(seen, 0) is False
    closed = asyncio.new_event_loop()
    closed.close()
    signal._waiting.add((closed, asyncio.Event()))  # a wait whose loop is gone

    async def waited(tell: Any) -> bool:
        waiting = asyncio.ensure_future(signal.changed(seen, 60))
        await asyncio.sleep(0)  # the wait is under way
        tell()
        return await asyncio.wait_for(waiting, 5)

    assert asyncio.run(waited(signal.wake)) is False
    assert asyncio.run(waited(signal.notify)) is True
    assert signal.seen() == seen + 1
    assert signal.wait(seen, 0) is True
    assert asyncio.run(signal.changed(seen, 60)) is True  # already signed: no wait
