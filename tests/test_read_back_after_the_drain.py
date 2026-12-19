# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, points 3 and 8: what a request reads back once its work was kept is given time,
past a stop's drain too (re-check 2, S2).

Every wait on the database that begins after a stop's drain has ended is given what is left of
it, a millisecond. `mendari serve` waits six seconds past the drain so that the last steps of
work kept then still run: a decision's record is given 2 s for its first try
(`RECORD_FIRST_S`). The read that answers it (`read_back`: FHIR `$decide` reads its decision
back to answer with the audit trail's Provenance, a job's creation its job, a registry's write
what it wrote) was given the millisecond: with the readers' pool lent for a moment, or a
statement over a millisecond, a decision recorded there was answered `503 PartlyDone`. Its first
try is given the record's 2 s now.

The margin is the arithmetic of those steps (re-check 3, n2): two at most for a request, each 2 s
and the pool's check of a connection half a second more at worst (`CHECK_FLOOR_S`), 5 s, and a
second to answer. It was five seconds, which the two filled with none to answer in.

Each runs on SQLite and Postgres (`db_target`); on SQLite a session opens a connection of its
own, so its reads wait for no pool."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari.core.audit import AuditStore
from mendari.core.db import CHECK_FLOOR_S, FIRST_TRY_S, read_back, within
from mendari.core.decision import RECORD_FIRST_S, Decision
from mendari.core.registry import resolve_agent
from mendari.errors import StoreBusy
from mendari.providers import deadline
from mendari.server.app import create_app
from tests.conftest import TRIAGE_DIR
from tests.test_decide_op import TRIAGE, load, parameters


def test_the_margin_past_the_drain_holds_two_last_steps_at_their_worst_and_an_answer() -> None:
    from mendari import cli

    two_steps = 2 * (FIRST_TRY_S + CHECK_FLOOR_S)
    assert two_steps + 1.0 <= cli.DRAIN_MARGIN_S, (cli.DRAIN_MARGIN_S, two_steps)
    assert RECORD_FIRST_S == FIRST_TRY_S  # a decision's record is one of the two


@pytest.fixture(autouse=True)
def serving_again(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A stop is the process's: each test's is undone after it."""
    monkeypatch.setattr(deadline, "_STOP", None)
    yield
    deadline._STOP = None


def test_reads_back_past_the_drain_answer_as_while_serving(db_target: str) -> None:
    """Re-check 2's reproduction, kept: sixteen read-backs at once, ten times, once the drain
    has ended. 120 of 160 were refused for want of a free connection (four readers, a
    millisecond each to wait for one); every one answers now, as while serving.

    A first try is promised `FIRST_TRY_S`, not an answer from a database that stopped for longer
    (a runner that paused its server once refused ten reads of one wave, after their 2 s). So a
    refusal fails the test unless its read was given that time, and a wave that refused one is
    run again, three more at most: ten waves must answer whole."""
    with AuditStore(db_target) as store:
        decision = Decision(resolve_agent(str(TRIAGE_DIR)), store=store)
        ids = [decision.decide({"message": {"body": f"refill {n}"}}).id for n in range(8)]
        lock = threading.Lock()

        def wave() -> list[tuple[str, float]]:
            """What each of sixteen reads at once was told, and after how many seconds."""
            said: list[tuple[str, float]] = []
            barrier = threading.Barrier(16)

            def one(n: int) -> None:
                barrier.wait()
                began = time.monotonic()
                try:
                    found = read_back(lambda: store.get(ids[n % len(ids)]))
                    key = "answered" if found is not None else "none"
                except StoreBusy as busy:
                    key = f"StoreBusy({busy.wait})"
                with lock:
                    said.append((key, time.monotonic() - began))

            deadline.stop_by(time.monotonic() - 0.01)  # the drain ended a moment ago
            threads = [threading.Thread(target=one, args=(n,)) for n in range(16)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            deadline._STOP = None
            return said

        whole = 0
        refused: list[tuple[str, float]] = []
        for _ in range(13):
            said = wave()
            assert len(said) == 16, said
            assert "none" not in [key for key, _ in said], said
            late = [(key, seconds) for key, seconds in said if key != "answered"]
            # A bound is sent in whole milliseconds, rounded: one may end half of one early.
            assert all(seconds >= FIRST_TRY_S - 0.001 for _, seconds in late), late
            refused += late
            whole += not late
            if whole == 10:
                break
    assert whole == 10, (whole, refused)


def lend_every_reader(store: AuditStore, seconds: float) -> None:
    """Every connection of `store`'s readers' pool lent to another thread for `seconds` (on
    Postgres; SQLite's sessions open connections of their own), once lent."""
    held = threading.Event()

    def lend() -> None:
        # Its own waits for them have time (another request's, begun before the drain ended).
        with within(time.monotonic() + 5), ExitStack() as sessions:
            if store._db.kind == "postgres":
                for _ in range(store._db.bounds.readers):
                    sessions.enter_context(store._db.session(exclusive=False))
            held.set()
            time.sleep(seconds)

    threading.Thread(target=lend, daemon=True).start()
    assert held.wait(10)


def test_a_decision_recorded_past_the_drain_is_answered_with_its_provenance(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FHIR `$decide`, its decision recorded as the drain ends (the record is given 2 s for its
    first try), every reader's connection then lent for half a second: its read-back waits for
    a reader, and the decision is answered with its Provenance. It was `503 PartlyDone`: the
    read-back was given a millisecond, the decision kept."""
    client = TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR]))
    asked = parameters(TRIAGE, load("triage.json"))
    assert client.post("/fhir/$decide", json=asked).status_code == 200  # its deployment record
    real = AuditStore.record

    def recorded_as_the_drain_ends(self: AuditStore, *args: Any, **kwargs: Any) -> str:
        committed = real(self, *args, **kwargs)
        deadline.stop_by(time.monotonic() - 0.01)  # the drain ended as it was recorded
        lend_every_reader(self, 0.5)
        return committed

    monkeypatch.setattr(AuditStore, "record", recorded_as_the_drain_ends)
    answer = client.post("/fhir/$decide", json=asked)
    assert answer.status_code == 200, answer.text
    kinds = [entry["resource"]["resourceType"] for entry in answer.json()["entry"]]
    assert kinds[-1] == "Provenance", kinds
