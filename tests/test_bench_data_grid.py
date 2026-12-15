# SPDX-License-Identifier: Apache-2.0
"""The populated grid: its cells, how a cell offers work and accounts for it, and the cells that
need a Postgres. Every grid cell of a SQLite store runs in `tests/test_bench_data.py`'s report.
Nothing here judges a rate or a latency."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.support import bench_data as bench
from tests.support import bench_data_http as http
from tests.support.bench_data_engine import HOT
from tests.support.metered import PROVIDER_TYPE

POSTGRES = os.environ.get("MENDARI_TEST_DATABASE_URL", "")
POOLER = os.environ.get("MENDARI_TEST_POOLER_URL", "")


def test_the_grid_is_every_caller_process_distance_and_path() -> None:
    whole = bench.grid("postgres", 100_000, bench.PATHS)
    assert {cell.label for cell in whole} == {
        f"{path}/{delay}ms/{processes}p/{callers}c"
        for path in ("direct", "pooled")
        for delay in (0, 1, 5)
        for processes in (1, 2)
        for callers in (1, 8)
    }
    assert len(whole) == 24 and whole[:12] == bench.grid("postgres", 100_000, ["direct"])
    # The smallest cut proves the wiring: 0 and 1 ms. A file is 0 ms away and has no pooler.
    assert {c.added_delay_ms for c in bench.grid("postgres", 200, ["direct"])} == {0, 1}
    for events in (200, 10_000, 100_000):
        assert len(bench.grid("sqlite", events, ["direct"])) == 4
    for backend, paths in (("sqlite", bench.PATHS), ("postgres", ["pooled"]), ("postgres", [])):
        with pytest.raises(ValueError):
            bench.grid(backend, 200, paths)


class Engines:
    """`bench_chain`'s callers and servers, without any: each request answered by `answer`."""

    DECIDE, AGENT, WARM = "/decide", "an/agent", 6

    def __init__(self, answer: Any) -> None:
        self.answer, self.made, self.ports = answer, 0, []  # type: ignore[var-annotated]
        self.guard = threading.Lock()
        chain = self

        class Caller:
            def __init__(self, port: int, key: str, body: bytes) -> None:
                self.port = port

            def send(self) -> Any:
                with chain.guard:
                    chain.made += 1
                    n = chain.made
                    chain.ports.append(self.port)
                status, decision = chain.answer(n)
                return SimpleNamespace(status=status, replayed=False, id=decision)

            @staticmethod
            def automated(reply: Any) -> dict[str, Any]:
                assert reply.status == 200, "a decision was refused"
                return {"id": reply.id}

            def close(self) -> None:
                pass

        self.Caller = Caller

    @staticmethod
    def _routine_message() -> bytes:
        return b"{}"


def servers(count: int) -> list[Any]:
    nothing: dict[str, Any] = {"round_trips": 0, "connections": 0, "sessions": 0, "held": []}
    return [SimpleNamespace(port=n, take=lambda: dict(nothing)) for n in range(count)]


def test_a_cell_counts_every_request_it_scheduled_refused_ones_too() -> None:
    cell, seen = bench.Cell(8, 2, 0, "direct"), set[str]()
    warm = 2 * 16
    engines = Engines(lambda n: (503, None) if n in (3, warm + 1, warm + 4) else (200, f"d{n}"))
    got = http._benchmark(engines, servers(2), "key", cell, 20, seen)
    assert (got["warmup"], got["warmup_refused"]) == (warm - 1, 1)
    assert (got["offered"], got["admitted"], got["refused"]) == (20, 18, 2)
    assert got["completed"] == got["created"] == got["samples"] == len(got["values_ms"]) == 18
    assert len(seen) == warm - 1 + 18 and set(engines.ports) == {0, 1}
    assert all(got[key] == value for key, value in bench.asdict(cell).items())


def test_a_latency_counts_the_wait_for_a_free_caller() -> None:
    """One caller, three requests due at once: the third waited for the two before it. Only
    lower bounds, which a slow machine cannot miss."""

    def answer(n: int) -> tuple[int, str]:
        time.sleep(0.02)  # at least this long, on any machine
        return 200, f"d{n}"

    callers = http._Callers(Engines(answer), servers(1), "key", bench.Cell(1, 1, 0, "direct"))
    answers, whole = callers.together([0.0, 0.0, 0.0])
    waited = [took for took, _ in answers]
    assert waited[0] >= 20 and waited[1] >= 40 and waited[2] >= 60 and whole >= 0.06


@pytest.mark.parametrize("failure", ["again", "status", "lost"])
def test_a_cell_stops_at_a_duplicate_an_unknown_answer_or_none(failure: str) -> None:
    def answer(n: int) -> tuple[int, str]:
        if n == 9 and failure == "lost":
            raise TimeoutError("no answer")
        return (500 if n == 9 and failure == "status" else 200), f"d{min(n, 8)}" if (
            failure == "again"
        ) else f"d{n}"

    with pytest.raises((ValueError, TimeoutError, AssertionError)):
        http._benchmark(Engines(answer), servers(1), "key", bench.Cell(1, 1, 0, "direct"), 8, set())


class Store:
    """What `_reconcile` reads of a store: the decisions, how many in all, and the ledger."""

    def __init__(self, ids: Sequence[str], whole: int, calls: int, priced: int) -> None:
        self.ids, self.whole = ids, whole
        self.calls, self.priced = calls, priced
        self._db = self

    @contextmanager
    def snapshot(self) -> Iterator[Store]:
        yield self

    def all(self, statement: str, params: Any) -> list[dict[str, Any]]:
        return [{"id": each} for each in self.ids]

    def one(self, statement: str, params: Any) -> dict[str, int]:
        return {"n": self.whole}

    def usage_ledger(self) -> list[dict[str, Any]]:
        return [
            {
                "org": HOT,
                "provider_type": PROVIDER_TYPE,
                "purpose": "decision",
                "calls": self.calls,
                "priced_calls": self.priced,
            }
        ]


def test_a_lost_a_duplicate_or_an_unmetered_decision_is_no_cell() -> None:
    fixture = {"rows": {"decisions": 100}}

    def reconcile(ids: Sequence[str], whole: int, calls: int, priced: int, refused: int) -> None:
        store: Any = Store(ids, whole, calls, priced)
        http._reconcile(store, fixture, Engines(None), {"a", "b"}, refused)

    reconcile("ab", 102, 2, 2, 0)
    reconcile("ab", 102, 3, 3, 1)  # the refused request's provider had answered
    for wrong in (
        ("a", 101, 2, 2, 0),  # answered, and not in the store
        ("abc", 103, 3, 3, 0),  # in the store, and never answered
        ("ab", 103, 2, 2, 0),  # another organization's or agent's, from nowhere
        ("ab", 102, 1, 1, 0),  # made without its usage
        ("ab", 102, 3, 3, 0),  # metered twice
        ("ab", 102, 2, 1, 0),  # not priced
    ):
        with pytest.raises(ValueError):
            reconcile(*wrong)


@pytest.mark.skipif(not POSTGRES, reason="set MENDARI_TEST_DATABASE_URL to run on Postgres")
def test_every_cell_runs_and_reconciles_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 200-event cut in databases of this test's own on the test server: directly at 0 and
    1 ms, and through PgBouncer where `MENDARI_TEST_POOLER_URL` names one. The worker reconciles
    each cell, then verifies the whole chain and every note."""
    import psycopg

    for name in list(os.environ):
        if name.startswith(bench.SETTINGS):
            monkeypatch.delenv(name)
    recipe = bench.Recipe("engine", 200, 41)
    borrowed = bench.Borrowed(POSTGRES, POOLER)
    report: bench.JSON = {
        "backend": "postgres",
        "paths": list(borrowed.paths),
        "measurements": {},
    }
    made: list[str] = []
    with bench._databases(tmp_path, "postgres", None, borrowed) as targets:
        create = targets.create

        def recorded(job: str) -> str:
            made.append(create(job))
            return made[-1]

        targets.create = recorded
        seeded = bench._measure(recipe, report, "seed", tmp_path, targets, None, borrowed)
        report["measurements"]["seed"] = seeded
        # `_measure` refuses a grid with a cell missing or unreconciled (`_check_grid`).
        job = bench._measure(recipe, report, "benchmark", tmp_path, targets, None, borrowed)
        assert targets.owned == {"seed"}
    paths = ("direct", "pooled") if POOLER else ("direct",)
    assert set(job["grid"]) == {
        f"{path}/{delay}ms/{processes}p/{callers}c"
        for path in paths
        for delay in (0, 1)
        for processes in (1, 2)
        for callers in (1, 8)
    }
    for cell in job["grid"].values():
        assert cell["postgres"]["max_statements_under_lock"] == 1
        assert cell["round_trip_ms"] > cell["added_delay_ms"]
    broken = {**job, "grid": {k: dict(v) for k, v in job["grid"].items()}}
    del broken["grid"]["direct/1ms/1p/8c"]["postgres"]
    with pytest.raises(ValueError, match="grid cell"):
        bench._check_grid(recipe, "postgres", borrowed.paths, broken)
    # Both databases were this run's own, and neither is left there.
    ours = {urlsplit(target).path.removeprefix("/") for target in made}
    with psycopg.connect(POSTGRES) as connection:
        left = {row[0] for row in connection.execute("SELECT datname FROM pg_database")}
    assert len(ours) == 2 and not ours & left
