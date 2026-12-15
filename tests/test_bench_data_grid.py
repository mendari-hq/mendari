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

    def reconcile(ids: Sequence[str], whole: int, calls: int, priced: int, refused: int) -> int:
        store: Any = Store(ids, whole, calls, priced)
        return http._reconcile(store, fixture, Engines(None), {"a", "b"}, 2, refused)

    assert reconcile("ab", 102, 2, 2, 0) == 2
    assert reconcile("ab", 102, 3, 3, 1) == 3  # the refused request's provider had answered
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


class Counted(Store):
    """A SQLite store as `_populated` meets it: what its engines decided, and what was metered."""

    backend = "sqlite"

    def __init__(self) -> None:
        self.made: list[str] = []
        super().__init__(self.made, 0, 0, 0)

    def one(self, statement: str, params: Any) -> dict[str, int]:
        return {"n": 100 + len(self.made)}

    def decide(self, decision: str, calls: int = 1) -> None:
        self.made.append(decision)
        self.meter(calls)

    def meter(self, calls: int) -> None:
        self.calls += calls
        self.priced += calls


class Populated(Engines):
    """`Engines` with the two processes `_populated` starts: the agent service and the servers."""

    @contextmanager
    def _agent_service(self, logs: Path) -> Iterator[dict[str, str]]:
        yield {}

    @contextmanager
    def _servers(self, count: int, *_: Any) -> Iterator[list[Any]]:
        yield servers(count)


# The requests of each cell of the SQLite grid at 200 events, its warm-up's and 8 scheduled, and
# how many had been sent by its end.
ENDS = (6 + 8, 14 + 16 + 8, 38 + 12 + 8, 58 + 32 + 8)


def populated(answer: Any, tmp_path: Path) -> tuple[bench.JSON | None, int]:
    """The grid on `Counted`, or None where it was refused, and how many requests it sent."""
    store: Any = Counted()
    engines = Populated(lambda n: answer(store, n))
    fixture = {"events": 200, "rows": {"decisions": 100}}
    try:
        cells = http._populated(store, "cut.db", None, fixture, engines, "key", set(), tmp_path)
    except ValueError:
        return None, engines.made
    return cells, engines.made


def test_every_cell_is_reconciled_before_the_next_begins(tmp_path: Path) -> None:
    def decided(store: Counted, n: int) -> tuple[int, str]:
        store.decide(f"d{n}")
        return 200, f"d{n}"

    cells, sent = populated(decided, tmp_path)
    assert cells is not None and sent == ENDS[-1]
    assert [cell["metered"] for cell in cells.values()] == [14, 24, 20, 40]
    for end in ENDS:
        for wrong in ("lost", "unmetered", "twice"):

            def answer(store: Counted, n: int, end: int = end, wrong: str = wrong) -> Any:
                if n != end:
                    return decided(store, n)
                if wrong != "lost":
                    store.decide(f"d{n}", calls=2 if wrong == "twice" else 0)
                return 200, f"d{n}"

            assert populated(answer, tmp_path) == (None, end), wrong


def test_a_refusal_excuses_no_usage_of_a_later_cell(tmp_path: Path) -> None:
    """A request refused after its provider answered leaves one call, in the cell it was in."""

    def answers(refused: int, calls: int, twice: int) -> Any:
        def answer(store: Counted, n: int) -> tuple[int, str | None]:
            if n == refused:
                store.meter(calls)
                return 503, None
            store.decide(f"d{n}", calls=2 if n == twice else 1)
            return 200, f"d{n}"

        return answer

    for calls in (0, 1):
        cells, _ = populated(answers(ENDS[0], calls, 0), tmp_path)
        assert cells is not None
        assert [cell["metered"] for cell in cells.values()] == [13 + calls, 24, 20, 40]
        assert populated(answers(ENDS[0], calls, ENDS[0] + 1), tmp_path) == (None, ENDS[1])


def test_the_path_is_read_from_the_backends_the_engines_hold() -> None:
    """Postgres knows a direct connection by the process number it gave it. PgBouncer gives its
    clients numbers of its own making, which no process of the server has."""
    assert http._path_of([[11, 12], [13]], {11, 12, 13, 14}) == "direct"
    assert http._path_of([[2_000_000_011], [2_000_000_012]], {11, 12}) == "pooled"
    # An engine with no connection says nothing, and one of each is neither path.
    for held in ([], [[11], []], [[11], [2_000_000_012]], [[11, 2_000_000_012]]):
        with pytest.raises(ValueError):
            http._path_of(held, {11, 12})


def postgres_grid() -> bench.JSON:
    """The grid of a pooled 200-event run as a worker reports it, every figure made up."""
    timings = [1.0] * 8
    return {
        cell.label: {
            **bench.asdict(cell),
            "warmup": 6,
            "warmup_refused": 0,
            "offered": 8,
            "admitted": 8,
            "completed": 8,
            "refused": 0,
            "created": 8,
            "metered": 14,
            "offered_per_s": 1.0,
            "completed_per_s": 1.0,
            **bench.latencies(timings),
            "values_ms": timings,
            "postgres": {"locks": 8, "max_statements_under_lock": 1},
            "round_trip_ms": cell.added_delay_ms + 0.5,
            "observed_path": cell.path,
        }
        for cell in bench.grid("postgres", 200, bench.PATHS)
    }


def test_a_cell_that_took_another_path_or_says_no_metering_is_refused() -> None:
    recipe = bench.Recipe("engine", 200, 41)

    def check(label: str = "pooled/1ms/2p/8c", **changed: Any) -> None:
        cells = postgres_grid()
        cells[label] |= changed
        cells[label] = {k: v for k, v in cells[label].items() if v is not None}
        bench._check_grid(recipe, "postgres", bench.PATHS, {"grid": cells})

    check()
    check(metered=15, offered=8, warmup_refused=1)
    for wrong in (
        {"observed_path": "direct"},
        {"observed_path": None},
        {"metered": None},
        {"metered": 13},
        {"metered": 15},  # nothing was refused
        {"metered": 14.0},
    ):
        with pytest.raises(ValueError, match=r"grid cell|Postgres measurements"):
            check(**wrong)
    with pytest.raises(ValueError):
        check("direct/0ms/1p/1c", observed_path="pooled")


@pytest.mark.skipif(not POSTGRES, reason="set MENDARI_TEST_DATABASE_URL to run on Postgres")
def test_every_cell_runs_and_reconciles_on_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 200-event cut in databases of this test's own on the test server: directly at 0 and
    1 ms, and through PgBouncer where `MENDARI_TEST_POOLER_URL` names one. Each cell says the
    path Postgres saw its engines' connections take, and what reconciling it found metered. Then
    the worker verifies the whole chain and every note."""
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
        # `_measure` refuses a grid with a cell missing, on another path than its own or
        # without its metering (`_check_grid`).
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
    for label, cell in job["grid"].items():
        assert label.startswith(f"{cell['observed_path']}/")
        assert cell["metered"] == cell["warmup"] + cell["created"]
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
