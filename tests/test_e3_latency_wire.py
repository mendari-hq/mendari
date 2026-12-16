# SPDX-License-Identifier: Apache-2.0
"""Synthetic wire phases on one virtual clock. No connection or driver operation is executed."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.support import load_observer as spy
from tests.support import round_trips as trips

CREDENTIAL = "mendari.core.audit._machines:_Machines.api_key"
RECORD = "mendari.core.audit._decisions:_Decisions.record"


def test_counter_mode_is_explicit_and_does_not_change_under_a_shared_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The suite's own ratchet may already be installed. Exercise an isolated registry.
    monkeypatch.setattr(trips, "_installed", None)
    monkeypatch.setattr(trips, "_depth", 0)
    monkeypatch.setattr(trips, "_undo", [])
    monkeypatch.setattr(trips, "_wrap_wire", lambda _: None)
    monkeypatch.setattr(trips, "_wrap_backend", lambda _: None)
    for light in (False, True):
        counter = trips.install(lightweight=True) if light else trips.install()
        assert counter.lightweight is light
        assert trips.install(lightweight=light) is counter
        with pytest.raises(RuntimeError, match="lightweight"):
            trips.install(lightweight=not light)
        trips.uninstall()
        assert trips.installed() is counter
        trips.uninstall()
        assert trips.installed() is None


@pytest.mark.parametrize("lightweight", [False, True])
@pytest.mark.parametrize("wire", [False, True])
def test_pipeline_turns_and_lock_times_do_not_need_cursor_analysis(
    monkeypatch: pytest.MonkeyPatch, lightweight: bool, wire: bool
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    import psycopg

    from tests.support import e3_latency_server
    from tests.support.load_server import Sessions

    class Cursor:
        _conn = SimpleNamespace(pgconn=object(), _pipeline=True)

    cursor = Cursor()
    conn = cursor._conn
    times = iter([1, 4, 6, 7, 9, 10])
    monkeypatch.setattr(trips, "time", SimpleNamespace(perf_counter=lambda: next(times)))
    monkeypatch.setattr(trips, "_replace", monkeypatch.setattr)
    monkeypatch.setattr(psycopg.Connection, "pipeline", lambda _: nullcontext())
    monkeypatch.setattr(psycopg.Cursor, "execute", lambda *_: None)
    monkeypatch.setattr(psycopg.Cursor, "fetchone", lambda _: (1,))
    if lightweight:
        for fn in ("parameters_of", "shape", "written"):
            monkeypatch.setattr(trips, fn, lambda *_: pytest.fail("unexpected cursor analysis"))
    counter = trips.RoundTrips(lightweight=True) if lightweight else trips.RoundTrips()
    trips._wrap_wire(counter)
    sessions = Sessions(counter)
    events: list[tuple[str, float, float]] = []
    if wire:
        counter.listen_wire(lambda kind, sent, answered: events.append((kind, sent, answered)))
    else:
        monkeypatch.setattr(trips, "installed", lambda: counter)
        e3_latency_server.install("/unit", 0, "off", monkeypatch.setattr)
    execute: Any = psycopg.Cursor.execute
    fetch: Any = psycopg.Cursor.fetchone
    with counter.measure() as measured:
        s = counter._ask(trips.EXCLUSIVE, exclusive=True)
        counter._trip(conn.pgconn, 2, 3)  # checkout validation
        with psycopg.Connection.pipeline(conn):  # type: ignore[arg-type]
            execute(cursor, "BEGIN")
            execute(cursor, "SELECT 1")
        fetch(cursor)
        counter._enter(s, conn.pgconn)
        with psycopg.Connection.pipeline(conn):  # type: ignore[arg-type]
            execute(cursor, "INSERT INTO t VALUES (%s)", ("abc",))
            execute(Cursor(), "COMMIT")
        fetch(cursor)
        counter._leave(s)
        counter._done(s)
    assert events == ([("entry", 2, 3), ("entry", 4, 6), ("write_commit", 7, 9)] if wire else [])
    assert measured.round_trips == s.round_trips == 3 and measured.under_lock == [1]
    assert (s.asked, s.done, s.lock_wait_s, s.held_s) == (1, 10, 2, 3)
    assert sessions.take() == {"queued": [1], "held": [(6, 9, s.site)]}
    assert s.shapes == ({} if lightweight else {"INSERT t": 1})
    assert (s.parameters, s.param_bytes, s.rows_under_lock) == (
        (0, 0, 0) if lightweight else (1, 3, 2)
    )


def test_opening_statements_skip_statement_analysis_and_still_count_opening_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In full mode, opening statements never populate `shapes` or `parameters`, so they skip
    regex/parameter analysis and skip single-statement `BEGIN`/`SET LOCAL`, while still
    counting fetched rows for both standalone `SELECT` and multi-statement `BEGIN; SELECT`."""
    counter = trips.RoundTrips()
    conn = object()
    for fn in ("parameters_of", "shape", "written"):
        monkeypatch.setattr(trips, fn, lambda *_: pytest.fail("unexpected opening analysis"))

    class Cursor:
        pass

    session = counter._ask(trips.EXCLUSIVE, exclusive=True)
    begin_cursor, set_cursor, select_cursor, combined_cursor = (
        Cursor(),
        Cursor(),
        Cursor(),
        Cursor(),
    )
    counter._executed(conn, begin_cursor, "BEGIN ISOLATION LEVEL READ COMMITTED, READ ONLY", None)
    counter._executed(conn, set_cursor, "SET LOCAL statement_timeout = '5000ms'", None)
    counter._executed(conn, select_cursor, "SELECT 1", ("unused",))
    counter._executed(conn, combined_cursor, "BEGIN; SET LOCAL lock_timeout = '1s'; SELECT 1", None)
    assert begin_cursor not in counter._cursors and set_cursor not in counter._cursors
    counter._fetched(select_cursor, 2)
    counter._fetched(combined_cursor, 3)
    counter._done(session)
    assert session.opening_rows == 5 and session.rows_under_lock == 5
    assert session.shapes == {} and session.parameters == 0 and session.param_bytes == 0


def test_repeated_sql_keeps_separate_parameters_rows_and_cursor_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Cursor:
        pass

    counter = trips.RoundTrips()
    conn, first, second = object(), Cursor(), Cursor()
    session = counter._ask(trips.EXCLUSIVE, exclusive=True)
    counter._enter(session, conn)
    sql = "UPDATE examples SET label = %s WHERE kind = 'synthetic-literal' RETURNING id"
    analyzed = []
    shape = trips.shape

    def counted(text: str) -> str:
        analyzed.append(text)
        return shape(text)

    monkeypatch.setattr(trips, "shape", counted)
    counter._executed(conn, first, sql, ("x",))
    counter._executed(conn, second, sql, ("longer",))
    counter._fetched(second, 2)
    counter._fetched(first, 1)
    assert session.shapes == {"UPDATE examples": 2}
    assert (session.parameters, session.most_parameters, session.param_bytes, session.rows) == (
        2,
        1,
        7,
        3,
    )
    left, right = (counter._cursors[c][1] for c in (first, second))
    assert left is not None and right is not None and (left.rows, right.rows) == (1, 2)
    assert analyzed == [sql]
    assert "synthetic-literal" not in repr(counter._forms)
    assert "longer" not in repr(counter._forms)


def test_sql_analysis_is_bounded_and_keeps_every_write_to_the_same_table() -> None:
    from concurrent.futures import ThreadPoolExecutor

    counter = trips.RoundTrips()
    sql = "WITH a AS (INSERT INTO t VALUES (1) RETURNING x) UPDATE t SET x=2"
    text = [sql, "SELECT 1", *[f"SELECT x FROM t{i}" for i in range(400)], sql]
    with ThreadPoolExecutor(max_workers=4) as workers:
        observed = list(workers.map(counter._form, text))
    assert observed == [(trips.shape(q), trips.written(q)) for q in text]
    assert observed[-1][1] == ("INSERT t", "UPDATE t")
    assert 0 < len(counter._forms) <= 256
    assert all(isinstance(key, bytes) and len(key) == 32 for key in counter._forms)
    before = dict(counter._forms)
    oversized = "SELECT n FROM huge " + " " * 65536
    assert counter._form(oversized) == (trips.shape(oversized), trips.written(oversized))
    assert counter._forms == before


def test_a_read_only_opening_with_commit_is_one_complete_read_turn() -> None:
    import base64

    from tests.support import e3_latency_wire as wire
    from tests.support import load_diagnostics as diag
    from tests.support import load_job as job

    c = trips.RoundTrips()
    clock = Clock()
    meter = wire.Meter(clock.now)
    meter.stage = "admitted"
    c.listen_wire(meter.trip)
    c.listen(meter.session)
    conn = object()
    for site in (
        CREDENTIAL,
        "mendari.core.audit._base:_Base.ready_to_keep",
        "mendari.core.audit._governance:_Governance.active_approval",
    ):
        session = c._ask(trips.SHARED, exclusive=False)
        session.site = site
        with meter.section("transaction"):
            with meter.section("readers"), meter.section("check"):
                clock.advance(1)
                c._trip(conn, clock.now() / 1e9 - 0.001, clock.now() / 1e9)
            for sql in (
                "BEGIN ISOLATION LEVEL READ COMMITTED, READ ONLY",
                "SET LOCAL lock_timeout = 3000",
                "SET LOCAL statement_timeout = 5000",
                "SELECT value FROM t WHERE id = %s",
                "COMMIT",
            ):
                c._pipelined(conn, sql)
            sent = clock.now() / 1e9
            clock.advance(5)
            c._pipeline_trip(conn, clock.now() / 1e9, sent=sent)
            c._enter(session, conn)
            c._leave(session)
        c._done(session)
        assert session.round_trips == 2
    meter.begin("provider")
    clock.advance(1)
    meter.end("provider")
    clock.session(meter, RECORD, combined=True)
    header = meter.header()
    assert len(header.encode("ascii")) == spy.MAX_HEADER
    took = clock.now() / 1e9
    raw = base64.b64decode(header)
    assert raw[0] == 2
    assert wire.decode(base64.b64encode(raw[:-1]).decode(), took) is None
    assert wire.decode(base64.b64encode(raw[:-1] + b"\x01").decode(), took) is None
    assert wire.decode(base64.b64encode(b"\x02\xff" + raw[2:]).decode(), took) is None
    answer = job.Answer(job.ORG_B, 0, 0, took, 200, timing=header)
    trial = job.Trial("natural", observe=True, wire=True, score=True)
    sample = diag.observation(answer, trial)
    assert sample is not None
    sites = sample["wire"]["sites"]
    for name in ("credential", "retirement", "approval"):
        row = sites[name]
        assert row["trips"] == 2 and row["attempts"] == 1
        assert row["ms"]["read_transaction"] == 5 and row["ms"]["check"] == 1
        assert row["ms"]["write_commit"] == 0 and sum(row["ms"].values()) == 6
    assert sites["record"]["ms"]["write_commit"] == 6
    assert sample["ms"]["chain_held"] == 4
    summary = wire.summarize([sample["wire"]], [sample["wire"]])
    assert summary["sites"]["credential"]["tail_mean_ms"]["read_transaction"] == 5


def test_mixed_turns_fit_one_site_but_a_header_that_would_overflow_is_invalid() -> None:
    from tests.support import e3_latency_wire as wire

    clock = Clock()
    meter = wire.Meter(clock.now)
    for site in (*wire._CALLERS, "unknown"):
        with meter.section("transaction"):
            with meter.section("readers"):
                clock.advance(1)
                with meter.section("check"):
                    clock.trip(meter, "entry", 1)
            for name in wire.TURNS:
                clock.trip(meter, name, 2)
        meter.session(trips.SessionTrips("unit", site, False, opening=1 + len(wire.TURNS)))
        if site == CREDENTIAL:
            sample = wire.decode(meter.header(), clock.now() / 1e9)
            assert sample is not None
            times = sample["wire"]["sites"]["credential"]["ms"]
            assert times["write_commit"] == times["read_transaction"] == 2
    assert meter.header() == "invalid"


def test_rollback_of_an_unentered_session_is_a_finish_even_after_a_failed_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    counter = trips.RoundTrips()
    events: list[tuple[str, float, float]] = []
    counter.listen_wire(lambda kind, sent, answered: events.append((kind, sent, answered)))
    connection = SimpleNamespace(pgconn=object(), closed=False)
    monkeypatch.setattr(trips, "_replace", monkeypatch.setattr)
    monkeypatch.setattr(
        trips.db_module, "_roll_back", lambda conn: counter._trip(conn.pgconn, 0.006, 0.010)
    )
    trips._wrap_backend(counter)
    session = counter._ask(trips.SHARED, exclusive=False)
    counter._trip(connection.pgconn, 0, 0.006)
    trips.db_module._roll_back(connection)
    counter._done(session)
    retry = counter._ask(trips.SHARED, exclusive=False)
    counter._trip(connection.pgconn, 0.010, 0.012)
    counter._done(retry)
    assert events == [
        ("entry", 0, 0.006),
        ("finish", 0.006, 0.010),
        ("entry", 0.010, 0.012),
    ]
    assert counter.round_trips == 3


def test_wire_listener_does_not_change_counts_or_split_a_combined_commit() -> None:
    c = trips.RoundTrips()
    conn = object()
    events: list[tuple[str, float, float]] = []
    c.listen_wire(lambda kind, sent, answered: events.append((kind, sent, answered)))
    with c.measure() as found:
        session = c._ask(trips.EXCLUSIVE, exclusive=True)
        c._trip(conn, 1, 2)
        c._pipelined(conn, "unit-open")
        c._pipelined(conn, "unit-read")
        c._pipeline_trip(conn, 4, sent=2)
        c._enter(session, conn)
        c._pipelined(conn, "unit-write")
        c._pipelined(conn, "COMMIT")
        c._pipeline_trip(conn, 7, sent=5)
        c._leave(session)
        c._done(session)
        read = c._ask(trips.SHARED, exclusive=False)
        c._trip(conn, 8, 9)
        c._enter(read, conn)
        c._trip(conn, 10, 11)
        c._leave(read)
        c._trip(conn, 12, 13)
        c._done(read)
    assert events == [
        ("entry", 1, 2),
        ("entry", 2, 4),
        ("write_commit", 5, 7),
        ("entry", 8, 9),
        ("statement", 10, 11),
        ("finish", 12, 13),
    ]
    assert session.round_trips == read.round_trips == 3
    assert session.shared == 2 and session.held_trips == 1
    assert found.round_trips == len(events) == 6 and found.outside == 0
    assert found.under_lock == [1]


class Clock:
    def __init__(self) -> None:
        self.ns = 0

    def now(self) -> int:
        return self.ns

    def advance(self, ms: int) -> None:
        self.ns += ms * 1_000_000

    def trip(self, meter: Any, name: str, ms: int) -> None:
        sent = self.ns
        self.advance(ms)
        meter.trip(name, sent / 1e9, self.ns / 1e9)

    def session(self, meter: Any, site: str, *, combined: bool = False) -> None:
        with meter.section("transaction"):
            with meter.section("writers" if combined else "readers"):
                self.advance(1)
                with meter.section("check"):
                    self.trip(meter, "entry", 2)
            self.trip(meter, "entry", 3)
            self.advance(1)  # local transaction work, not a trip
            if combined:
                self.trip(meter, "write_commit", 6)
                meter.lock(0.001, 0.004)
            else:
                self.trip(meter, "statement", 4)
                self.trip(meter, "finish", 5)
        meter.session(
            trips.SessionTrips(
                "unit", site, combined, opening=2, statements=1, closing=1, shared=int(combined)
            )
        )


def sample() -> tuple[str, float]:
    from tests.support.e3_latency_wire import Meter

    clock = Clock()
    meter = Meter(clock.now)
    meter.stage = "admitted"
    with meter.section("auth"):
        clock.advance(3)
        clock.session(meter, CREDENTIAL)
    meter.guard_ns = clock.now()
    clock.session(meter, "private-caller-never-on-wire")
    clock.session(meter, RECORD, combined=True)
    meter.begin("provider")
    clock.advance(7)
    meter.end("provider")
    meter.begin("preparation")
    clock.advance(4)
    meter.end("preparation")
    meter.begin("thread_return")
    clock.advance(3)
    meter.end("thread_return")
    clock.advance(5)
    meter.cpu_ns = 2_000_000
    return meter.header(), clock.now() / 1e9 + 0.010


def test_each_disjoint_view_balances_with_chain_and_auth_and_no_identifiers() -> None:
    from tests.support import e3_latency_wire as wire

    header, took = sample()
    assert len(header.encode("ascii")) <= spy.MAX_HEADER
    found = wire.decode(header, took)
    assert found is not None
    assert "private" not in json.dumps(found, allow_nan=False)
    assert sum(found["ms"].values()) == pytest.approx(took * 1000)
    assert found["ms"]["chain_wait"] == 1 and found["ms"]["chain_held"] == 4
    assert found["auth_ms"] == 19 and found["ms"]["auth"] == 3
    details = found["wire"]
    sites = details["sites"]
    assert set(sites) == {"credential", "record", "other"}
    assert sites["credential"]["attempts"] == 1 and sites["credential"]["trips"] == 4
    assert sites["credential"]["ms"] == {
        "pool": 1,
        "check": 2,
        "entry": 3,
        "statement": 4,
        "finish": 5,
        "write_commit": 0,
    }
    assert sites["record"]["trips"] == 3
    assert sites["record"]["ms"]["write_commit"] == 6
    assert sites["record"]["ms"]["finish"] == sites["record"]["ms"]["statement"] == 0
    assert details["ms"]["db_other"] == 3
    assert details["ms"]["outside"] == 10 and details["ms"]["server_other"] == 5
    assert details["ms"]["provider"] == 7 and details["ms"]["preparation"] == 4
    assert details["ms"]["thread_return"] == 3
    assert details["provider_attempts"] == 1 and details["worker_cpu_ms"] == 2
    assert sum(sum(v["ms"].values()) for v in sites.values()) + sum(
        details["ms"].values()
    ) == pytest.approx(took * 1000)


def test_truncated_unknown_and_overflowed_samples_fail_closed() -> None:
    from tests.support import e3_latency_wire as wire

    header, took = sample()
    for invalid in (None, "?", "bad!", header[:-1], header + "a", "A" * 512):
        assert wire.decode(invalid, took) is None
    assert wire.decode(header, took / 2) is None
    for case in ("trips", "attempts", "duration", "overlap", "outside", "unfinished"):
        clock = Clock()
        meter = wire.Meter(clock.now)
        if case == "attempts":
            for _ in range(256):
                meter.session(trips.SessionTrips("unit", RECORD, True))
        elif case == "trips":
            with meter.section("transaction"):
                for _ in range(256):
                    clock.trip(meter, "statement", 1)
            meter.session(trips.SessionTrips("unit", RECORD, False, statements=256))
        elif case == "duration":
            meter.begin("provider")
            clock.advance(4_300_000)
            meter.end("provider")
        elif case == "overlap":
            with meter.section("transaction"):
                clock.advance(5)
                meter.trip("entry", 0.0, 0.003)
                meter.trip("statement", 0.002, 0.004)
            meter.session(trips.SessionTrips("unit", CREDENTIAL, False, opening=1, statements=1))
        elif case == "outside":
            clock.trip(meter, "entry", 1)
        else:
            with meter.section("transaction"):
                clock.trip(meter, "entry", 1)
        assert meter.header() == "invalid", case


def test_failed_checkout_and_retries_are_attempts_not_extra_wire_trips() -> None:
    from tests.support import e3_latency_wire as wire

    clock = Clock()
    meter = wire.Meter(clock.now)
    with meter.section("transaction"), meter.section("readers"):
        clock.advance(3)
    meter.session(trips.SessionTrips("unit", CREDENTIAL, False))
    clock.session(meter, CREDENTIAL)
    found = wire.decode(meter.header(), 0.020)
    assert found is not None
    row = found["wire"]["sites"]["credential"]
    assert row["attempts"] == 2 and row["trips"] == 4 and row["ms"]["pool"] == 4


def test_wired_request_follows_inline_dispatch_and_is_reset_after_each_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from collections.abc import Iterator
    from contextlib import contextmanager
    from types import SimpleNamespace

    import anyio.to_thread
    import psycopg_pool

    from mendari.core import db
    from mendari.core.audit._decisions import _Decisions
    from mendari.providers import http
    from mendari.server import auth, guard, security_log
    from tests.support import e3_latency_wire as wire

    clock = Clock()
    counter = trips.RoundTrips()
    connection = object()
    pool = SimpleNamespace(name="")
    current: list[trips.SessionTrips] = []

    def trip(ms: int) -> None:
        sent = clock.now()
        clock.advance(ms)
        counter._trip(connection, sent / 1e9, clock.now() / 1e9)

    def checkout(*_: Any) -> None:
        clock.advance(1)
        db._checked(None)

    @contextmanager
    def transaction(*_: Any) -> Iterator[None]:
        counted = current[0]
        psycopg_pool.ConnectionPool.getconn(pool)  # type: ignore[arg-type]
        trip(3)
        counter._enter(counted, connection)
        yield
        if counted.exclusive:
            counter._pipelined(connection, "unit-write")
            counter._pipelined(connection, "COMMIT")
            start = clock.now()
            clock.advance(6)
            counter._pipeline_trip(connection, clock.now() / 1e9, sent=start / 1e9)
            db._lock_timed("unit", 0.001, 0.003)
            counter._leave(counted)
        else:
            trip(4)
            counter._leave(counted)
            trip(5)

    def opened(site: str) -> None:
        exclusive = site == RECORD
        pool.name = "unit-writers" if exclusive else "unit-readers"
        counted = counter._ask("unit", exclusive=exclusive)
        counted.site = site
        current.append(counted)
        with db.PostgresBackend._transaction(None, pool, "unit"):  # type: ignore[arg-type]
            clock.advance(1)
        counter._done(current.pop())

    def sign_in(*_: Any) -> None:
        clock.advance(1)
        opened(CREDENTIAL)

    def decide() -> None:
        provider: Any = http._post_once
        prepare: Any = _Decisions._prepared
        provider()
        prepare()
        opened(RECORD)

    async def inline(fn: Any, *args: Any, **kwargs: Any) -> Any:
        clock.advance(2)
        result = fn(*args)
        clock.advance(3)
        return result

    async def admit() -> Any:
        return await anyio.to_thread.run_sync(auth.Auth.check, None, None)  # type: ignore[arg-type]

    async def request(status: Any, scope: Any, receive: Any, send: Any) -> None:
        if status == 200:
            check: Any = guard.run_in_threadpool
            await check()
            await anyio.to_thread.run_sync(decide)
        clock.advance(1)
        await send({"type": "http.response.start", "status": status})

    messages: list[dict[str, Any]] = []

    async def capture(message: dict[str, Any]) -> None:
        messages.append(message)

    monkeypatch.setattr(anyio.to_thread, "run_sync", inline)
    monkeypatch.setattr(guard, "run_in_threadpool", admit)
    monkeypatch.setattr(auth.Auth, "check", sign_in)
    monkeypatch.setattr(security_log.RequestLog, "__call__", request)
    monkeypatch.setattr(db.PostgresBackend, "_transaction", transaction)
    monkeypatch.setattr(db, "_checked", lambda _: trip(2))
    monkeypatch.setattr(db, "_lock_timed", lambda *_: None)
    monkeypatch.setattr(psycopg_pool.ConnectionPool, "getconn", checkout)
    monkeypatch.setattr(http, "_post_once", lambda: clock.advance(5))
    monkeypatch.setattr(_Decisions, "_prepared", lambda: clock.advance(4))
    wire.install("/unit", counter, monkeypatch.setattr, clock.now, lambda: clock.now() // 2)

    async def exercise() -> None:
        call: Any = security_log.RequestLog.__call__
        for path, status in [("/unit", 200), ("/unit", 503), ("/outside", 503)]:
            await call(status, {"type": "http", "path": path, "method": "POST"}, None, capture)
            # A background session must not leak into the next response.
            counter._done(counter._ask("other", exclusive=False))

    asyncio.run(exercise())
    assert "headers" not in messages[-1]
    first, refused = [wire.decode(row["headers"][0][1].decode(), 0.080) for row in messages[:2]]
    assert first is not None and refused is not None
    assert first["wire"]["ms"]["provider"] == 5 and first["wire"]["ms"]["preparation"] == 4
    assert first["wire"]["ms"]["thread_return"] == 6
    assert first["wire"]["worker_cpu_ms"] == 19.5
    assert first["wire"]["sites"]["credential"]["trips"] == 4
    assert first["wire"]["sites"]["record"]["trips"] == 3
    assert first["ms"]["guard_thread"] == first["ms"]["later_thread"] == 2
    assert first["ms"]["auth"] == 1
    assert refused["wire"]["sites"] == {} and refused["wire"]["provider_attempts"] == 0
    assert refused["wire"]["worker_cpu_ms"] == 0 and refused["stage"] == "pre_auth"


def test_wire_report_takes_the_same_responses_for_all_turns_in_each_tail() -> None:
    from tests.support import e3_latency_wire as wire
    from tests.support import load_diagnostics as diag
    from tests.support import load_job as job

    header, took = sample()
    slow = job.Answer(job.ORG_B, 0, 0, took, 200, timing=header)
    fast = job.Answer(job.ORG_B, 0.2, 0.2, 0.012, 200)
    clock = Clock()
    early = wire.Meter(clock.now)
    clock.advance(6)
    rows = [
        diag._Row(slow, wire.decode(header, took), True),
        diag._Row(fast, wire.decode(early.header(), fast.took), True),
    ]
    report = diag._timing(rows, detailed=True)
    assert report["tail_count"] == 1
    costs = report["wire"]
    assert costs["provider_attempts"] == 1 and costs["tail_worker_cpu_mean_ms"] == 2
    assert costs["sites"]["credential"]["responses"] == 1
    assert costs["sites"]["credential"]["tail_mean_ms"]["entry"] == 3
    assert costs["sites"]["record"]["tail_mean_ms"]["write_commit"] == 6
    assert costs["sites"]["other"]["attempts"] == 1 and costs["sites"]["other"]["trips"] == 4
    assert sum(costs["tail_mean_ms"].values()) + sum(
        sum(row["tail_mean_ms"].values()) for row in costs["sites"].values()
    ) == pytest.approx(report["tail_elapsed_mean_ms"])
    assert "private" not in json.dumps(report)


def test_wire_cli_is_explicit_and_keeps_the_basic_meter_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support import load_job as job

    trials = []

    def measure(args: Any, *_: Any) -> dict[str, Any]:
        trials.append(args.trial)
        return {"failures": []}

    monkeypatch.setattr(job, "orgs", measure)
    monkeypatch.setattr(job, "_commit", lambda _: "unit")
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    for flag in ("--observe", "--wire"):
        assert job.main(["--part", "orgs", "--shape", "two", "--routing", "skewed", flag]) == 0
    assert all(t.observe for t in trials) and [t.wire for t in trials] == [False, True]


@pytest.mark.parametrize("missing", ["retirement", "approval", None])
def test_success_needs_all_its_actual_reader_and_reservation_turns(missing: str | None) -> None:
    from tests.support import e3_latency_wire as wire
    from tests.support import load_diagnostics as diag
    from tests.support import load_job as job
    from tests.support.e3_latency_routing import Trial

    header, took = sample()
    a = job.Answer(job.ORG_B, 0, 0, took, 200, timing=header)
    trial = Trial("balanced", observe=True, wire=True)
    # This sample doesn't attribute either of the two mandatory reads.
    assert diag.observation(a, trial) is None
    a.keyed = True
    assert diag.observation(a, trial) is None
    clock = Clock()
    meter = wire.Meter(clock.now)
    meter.stage = "admitted"
    with meter.section("auth"):
        clock.session(meter, CREDENTIAL)
    meter.guard_ns = clock.now()
    for site, label in (
        ("mendari.core.audit._base:_Base.ready_to_keep", "retirement"),
        ("mendari.core.audit._governance:_Governance.active_approval", "approval"),
    ):
        clock.session(meter, "unattributed" if missing == label else site)
    meter.begin("provider")
    clock.advance(1)
    meter.end("provider")
    clock.session(meter, RECORD, combined=True)
    a.timing = meter.header()
    a.took = 0.2
    assert diag.observation(a, trial) is None
    a.keyed = False
    assert (diag.observation(a, trial) is not None) == (missing is None)
    clock.session(meter, "mendari.core.idempotency:IdempotencyKeys.look_up")
    clock.session(meter, "mendari.core.idempotency:IdempotencyKeys.reserve", combined=True)
    a.timing = meter.header()
    a.keyed = True
    assert (diag.observation(a, trial) is not None) == (missing is None)
    a.keyed = False
    assert diag.observation(a, trial) is None
    a.timing = json.dumps(["admitted", "other", 0, 0, *[0 for _ in spy.PARTS]])
    assert diag.observation(a, trial) is None
    assert diag.observation(a, Trial("balanced", observe=True)) is not None


def test_inconsistent_counts_and_disjoint_time_overlaps_do_not_decode() -> None:
    import base64
    import struct

    from tests.support import e3_latency_wire as wire

    header, took = sample()
    assert struct.calcsize(wire._HEADER) == 384
    fields = struct.unpack(wire._HEADER, base64.b64decode(header))
    offset = 5 + len(spy.PARTS)
    for index, value in (
        (1, 255),  # unknown stage
        (2, 255),  # unknown reason
        (offset, 0),  # trips without an attempt
        (offset + 1, 0),  # measured statement without a trip
        (offset + 2, 5000),  # site pool totals exceed the observed checkouts
        (offset + 3, 0),  # unaccounted validation
        (offset + 4, 100_000),  # turns longer than all transactions combined
        (-4, 100_000),  # separate provider timing longer than its enclosing clock
        (-5, 0),  # timed provider with no attempts
    ):
        changed = list(fields)
        changed[index] = value
        assert (
            wire.decode(base64.b64encode(struct.pack(wire._HEADER, *changed)).decode(), took)
            is None
        )
