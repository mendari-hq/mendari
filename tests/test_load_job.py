# SPDX-License-Identifier: Apache-2.0
"""The load job's own judgement (`tests/support/load_job.py`, CI's job `load`): each statement it
holds fails a run that breaks it, by the figure it names, and none fails one that keeps it. Fast:
no server and no database, only what the job reads from them, but for one test on Postgres that
starts the job's real server in each of its modes."""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml

from mendari.core.audit._schema import _CHAIN_LOCK
from tests import lock_ratchet
from tests.support import load_job, load_server, round_trips
from tests.support.load_job import (
    NOT_YET_HELD,
    SHAPES,
    Answer,
    PoolerWatch,
    budget_of,
    capacity,
    due_times,
    interleaved,
    isolation,
    judge_connections,
    judge_offered,
    judge_orgs,
    judge_overload,
    lock_share_by_second,
    misanswered,
    org_share,
    p99_answered,
)

ROOT = Path(__file__).resolve().parents[1]
POSTGRES = os.environ.get("MENDARI_TEST_DATABASE_URL", "")


@pytest.fixture(autouse=True)
def _bounds_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The job's bounds as written, even under coverage's tracer (which lifts them in a run it
    measures, `tests/support/timing.py`): these tests time nothing, they judge figures."""
    monkeypatch.setattr(load_job, "time_bound", lambda seconds: seconds)


def answer(status: int, took: float, retry_after: str | None = None) -> Answer:
    return Answer("default", 0.0, 0.0, took, status, retry_after)


def test_a_strangers_answer_is_a_401_or_a_quick_503_with_retry_after() -> None:
    told = [answer(401, 0.3), answer(503, 0.05, "1")]
    assert misanswered(told, expected=401) == []
    assert misanswered([answer(200, 0.01)], expected=401) == [answer(200, 0.01)]


def test_an_answer_is_a_success_or_a_quick_503_with_retry_after() -> None:
    fine = [answer(200, 3.0), answer(503, 0.099, "2"), answer(503, 0.1, "1")]
    assert misanswered(fine) == []
    slow, bare, failed, cut = (
        answer(503, 0.101, "2"),
        answer(503, 0.01),
        answer(500, 0.01),
        Answer("default", 0.0, 0.0, 0.01, 0, error="ReadTimeout"),
    )
    assert misanswered([*fine, slow, bare, failed, cut]) == [slow, bare, failed, cut]


def test_one_refusal_in_a_thousand_may_be_late_and_none_very_late() -> None:
    """One stall of a shared runner is not the server refusing slowly; the share before the wave
    (35 of 13,940) is, and so is one refusal past `SHED_MOST_S`. A late refusal is reported
    either way, and no other wrong answer is forgiven."""
    quick, late = answer(503, 0.01, "1"), answer(503, 0.108, "1")
    assert misanswered([quick] * 1999 + [late]) == []
    assert misanswered([quick] * 1998 + [late] * 2) == []
    assert misanswered([quick] * 1997 + [late] * 3) == [late] * 3
    assert misanswered([quick] * 998 + [late]) == [late]  # 1 of 999: over the share
    assert misanswered([answer(200, 0.01)] * 5000 + [late]) == [late]  # of the refusals only
    assert len(misanswered([quick] * 13_905 + [late] * 35)) == 35
    very_late, bare = answer(503, 0.251, "1"), answer(503, 0.01)
    assert misanswered([quick] * 5000 + [late, very_late, bare]) == [very_late, bare]
    said = load_job.misanswered_summary([quick] * 1999 + [late])
    assert (said["count"], said["late"], said["latest_ms"]) == (0, 1, 108.0)


BUDGET = {
    "per_process": 11,
    "total": 11,
    "direct": 1,
    "pools": {"readers": 4, "writers": 2, "counters": 2, "unchained": 2},
}
BY_POOL = {"mendari-engine-readers": 4, "mendari-engine-writers": 2, "direct": 1}


def overload_found(**changed: Any) -> dict[str, Any]:
    probe = {"count": 10, "p99_s": 0.2, "failed": 0, "why": []}
    found: dict[str, Any] = {
        "misanswered": {"count": 0, "examples": []},
        "probes": {
            "live": dict(probe),
            "queue": dict(probe),
            "hold": dict(probe),
            "lift": dict(probe),
        },
        "unrecorded": 0,
        "verified": True,
        "successes": 100,
        "offered_per_s": 391.1,
        "sent_per_s": 391.1,
        "client_lag_p99_ms": 2.5,
        "counter": {"sessions_by_process": [500], "holds_by_process": [100]},
        "connections": {
            "budget": BUDGET,
            "most_by_process": [8],
            "most_by_pool": [BY_POOL],
            "pooler": None,
        },
    }
    found.update(changed)
    return found


def test_every_overload_server_must_supply_the_requested_counter_and_real_lock_timings() -> None:
    for light in (False, True):
        evidence = {
            "cursor_analysis": not light,
            "sessions": {"queued": [0.0, 0.001], "held": [(1.0, 1.002, "commit")]},
        }
        assert load_job.counter_evidence([evidence, evidence], 2, light) == {
            "cursor_analysis": not light,
            "sessions_by_process": [2, 2],
            "holds_by_process": [1, 1],
        }
        for bad in (
            [evidence],
            [evidence, {"sessions": evidence["sessions"]}],
            [evidence, {**evidence, "cursor_analysis": light}],
        ):
            with pytest.raises(RuntimeError, match="overload counter"):
                load_job.counter_evidence(bad, 2, light)
        # A server that timed nothing fails the run by name, and its report is kept.
        nothing: dict[str, Any] = {"queued": [], "held": []}
        for empty, timed in ((nothing, (0, 0)), ({**nothing, "queued": [0.1]}, (1, 0))):
            counter = load_job.counter_evidence(
                [evidence, {**evidence, "sessions": empty}], 2, light
            )
            assert judge_overload(overload_found(counter=counter)) == [
                f"server 1 timed {timed[0]} session(s) and {timed[1]} hold(s) of the chain's "
                "lock: the lock's share was not measured"
            ]


def test_what_the_timed_overload_run_does_not_read_is_held_by_the_lock_ratchet() -> None:
    """The overload run reads no statement. The decision it offers, the hold its probe sets and
    its lift are each a site of the ratchet's baselines, and one statement, parameter or row more,
    or bytes past the room, fails there (CI's `test-run` and `coverage-run`, whose setting
    `tests/test_coverage_floors.py` holds)."""
    baselines = lock_ratchet.read_baselines(lock_ratchet.BASELINE)
    for name in (
        "mendari.core.audit._decisions:_Decisions.record",
        "mendari.core.audit._governance:_Governance.hold_automation",
        "mendari.core.audit._governance:_Governance.lift_hold",
    ):
        most = {
            "statements": baselines.statements[name],
            "bytes": lock_ratchet.bytes_allowed(baselines.bytes[name]),
            "parameters": baselines.parameters[name],
            "rows": baselines.rows[name],
        }

        for more in (None, *most):
            seen = lock_ratchet.Site()
            for figure, value in most.items():
                setattr(seen, figure, (value + (figure == more), "t"))
            assert lock_ratchet.judge({name: seen}, baselines).failed is (more is not None), more


def test_timed_overload_uses_the_same_server_and_preserves_the_full_diagnostic_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # `--tree` named: an arm of a comparison, observed as the other checkout's is.
    compared = []

    def measured(args: Any, *_: Any) -> dict[str, Any]:
        compared.append((args.tree, load_job.time_sessions_only(args.compared, args.diagnostics)))
        return {"failures": []}

    monkeypatch.setattr(load_job, "overload", measured)
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    for more in ([], ["--diagnostics"], ["--tree", str(ROOT)], ["--tree", str(tmp_path)]):
        assert load_job.main(["--part", "overload", *more]) == 0
    assert compared == [
        (ROOT, True),
        (ROOT, False),
        (ROOT, False),
        (tmp_path.resolve(), False),
    ]
    observed = []

    def serve(*args: str, lightweight: bool = False) -> None:
        observed.append((args, lightweight))

    monkeypatch.setattr(load_server, "_tree", lambda _: None)
    monkeypatch.setattr(load_server, "serve", serve)
    for command in ("serve", "serve-sessions"):
        load_server.main([str(ROOT), command, "port", "database"])
    assert observed == [(("port", "database"), False), (("port", "database"), True)]


def test_a_hold_begins_at_the_server_s_grant_and_keeps_the_opening_s_reads() -> None:
    """A converted session's opening waits for the lock and then reads, in one round trip. The
    wait is no hold and the reads are part of one. A counter that cannot time that round trip
    (an older `--tree`'s) is read as it was, and says so."""
    counter = round_trips.RoundTrips()
    sessions = load_server.Sessions(counter)
    session = round_trips.SessionTrips("exclusive", "unit", True, entered=True)
    session.lock_sent, session.lock_answered, session.released = 10.0, 12.0, 13.0
    session.stamps = {"arrived": 100.0, "granted": 101.25, "read": 101.75}
    assert load_server.time_openings(counter) is True
    sessions.session(session)
    session.stamps = {"arrived": 100.0, "granted": 101.25}  # an opening that stamps no read
    sessions.session(session)
    assert sessions.take()["held"] == [(11.5, 13.0, "unit"), (12.0, 13.0, "unit")]

    class Older:
        """A counter from before openings were timed."""

        def listen(self, _: Any) -> None: ...

    older = Older()
    assert load_server.time_openings(older) is False and not vars(older)
    sessions = load_server.Sessions(older)
    session.stamps = {"arrived": 100.0, "granted": 101.25, "read": 101.75}
    sessions.session(session)
    assert sessions.take()["held"] == [(12.0, 13.0, "unit")]


def test_a_report_says_whether_every_server_kept_lock_waits_out_of_its_holds() -> None:
    assert load_job.waits_apart([{"lock_waits_apart": True}, {"lock_waits_apart": True}])
    for other in ({"lock_waits_apart": False}, {}):
        assert not load_job.waits_apart([{"lock_waits_apart": True}, other])


@pytest.mark.skipif(not POSTGRES, reason="set MENDARI_TEST_DATABASE_URL for Postgres")
@pytest.mark.parametrize("light", [True, False], ids=["sessions", "full"])
def test_the_real_server_has_the_counter_asked_for_and_books_no_lock_wait_as_a_hold(
    tmp_path: Path, light: bool
) -> None:
    """The driver's own server process, in each mode, while another writer holds the chain's
    lock. A decision of the load and a probe's hold both wait for it, the first in one statement
    and the second in a pipeline: neither hold begins before that writer let go."""
    orgs = json.dumps({"orgs": [load_job.LOAD_ORG], "people": load_job.PROBES_ORG})
    with load_job.world(ROOT, POSTGRES, POSTGRES, 0, tmp_path, "counter") as run:
        run.lightweight = light
        made = load_job.run_in_tree(run, "setup", run.admin, orgs)

        def decide() -> bool:
            caller = http.client.HTTPConnection("127.0.0.1", run.ports[0], timeout=60)
            key = made["keys"][load_job.LOAD_ORG]
            headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
            body = load_job.bench._routine_message()
            with closing(caller):
                caller.request("POST", load_job.DECIDE, body=body, headers=headers)
                return caller.getresponse().status == 200

        def hold() -> bool:
            caller = http.client.HTTPConnection("127.0.0.1", run.ports[0], timeout=60)
            with closing(caller):
                return load_job._ask(caller, made["people"], "hold", {})[0]

        with load_job.servers(run, 1), psycopg.connect(run.admin) as writer:
            assert decide() and hold()  # each has been answered once
            writer.execute("SELECT pg_advisory_xact_lock(%s)", (_CHAIN_LOCK,))
            run.take()
            with ThreadPoolExecutor(2) as callers:
                asked = [callers.submit(decide), callers.submit(hold)]
                try:
                    deadline = time.monotonic() + 30
                    while _waiting_for_a_lock(writer) < 2:
                        assert time.monotonic() < deadline, "they never waited for the lock"
                        assert not any(each.done() for each in asked)
                        time.sleep(0.01)
                finally:
                    let_go = time.perf_counter()
                    writer.rollback()
                assert all(each.result(60) for each in asked)
            (server,) = run.take()
    assert server["cursor_analysis"] is not light and server["lock_waits_apart"] is True
    assert load_job.counter_evidence([server], 1, light)["holds_by_process"][0] >= 2
    granted = {
        site.rpartition(".")[2]: granted
        for granted, released, site in server["sessions"]["held"]
        if released > let_go
    }
    assert {"record", "hold_automation"} <= set(granted) and min(granted.values()) >= let_go


def _waiting_for_a_lock(connection: psycopg.Connection[Any]) -> int:
    found = connection.execute(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND database = "
        "(SELECT oid FROM pg_database WHERE datname = current_database())"
    ).fetchone()
    assert found is not None
    return int(found[0])


def test_an_overload_run_that_keeps_every_statement_passes() -> None:
    assert judge_overload(overload_found()) == []


@pytest.mark.parametrize(
    ("changed", "said"),
    [
        ({"misanswered": {"count": 2, "examples": ["503 in 140 ms"]}}, "2 answer(s) neither"),
        ({"unrecorded": 1}, "1 decision(s) answered and not recorded"),
        ({"verified": False}, "the chain does not verify"),
        ({"successes": 0}, "no decision succeeded"),
    ],
)
def test_an_overload_run_that_breaks_a_statement_fails_naming_it(
    changed: dict[str, Any], said: str
) -> None:
    failures = judge_overload(overload_found(**changed))
    assert len(failures) == 1 and said in failures[0]


@pytest.mark.parametrize("name", ["live", "queue", "hold", "lift"])
def test_a_probe_slower_than_half_a_second_or_failing_fails_the_run(name: str) -> None:
    found = overload_found()
    found["probes"][name]["p99_s"] = 0.501
    assert judge_overload(found) == [f"the probe {name}: p99 501 ms, over 500 ms"]
    found["probes"][name].update(p99_s=0.499, failed=1, why=["503"])
    assert judge_overload(found) == [f"the probe {name} failed 1 time(s): ['503']"]
    found["probes"][name].update(failed=0, count=0)
    assert judge_overload(found) == [f"the probe {name} never answered"]


def test_more_connections_than_the_budget_fail_the_run() -> None:
    budget = {**BUDGET, "total": 22}
    connections = {"budget": budget, "most_by_process": [11, 12]}
    assert judge_connections({**connections, "pooler": None}) == [
        "server 1 held 12 connections at once, over its budget of 11"
    ]
    read = {"reads": 40, "error": None}
    pooled = {**connections, "most_by_process": [11, 11], "pooler": {"most_clients": 23, **read}}
    assert judge_connections(pooled) == [
        "PgBouncer saw 23 client connections of the run's database, over the budget of 22"
    ]
    assert judge_connections({**pooled, "pooler": {"most_clients": 22, **read}}) == []


def test_each_opener_is_held_to_its_own_bound_inside_the_process_total() -> None:
    """Three connections leaked outside the pools fit a process's total (the open's slot and the
    unchained pool the load never uses leave that much slack): each opener's own bound finds
    them, as `tests/test_connection_budget.py` holds a store's open to one."""
    leaked = {**BY_POOL, "direct": 3}
    connections = {"budget": BUDGET, "most_by_process": [11], "pooler": None}
    assert judge_connections({**connections, "most_by_pool": [BY_POOL]}) == []
    assert judge_connections({**connections, "most_by_pool": [leaked]}) == [
        "server 0 held 3 connections by direct at once, over its bound of 1"
    ]
    wide = {**BY_POOL, "mendari-engine-writers": 3, "mendari-engine-cache": 1}
    assert judge_connections({**connections, "most_by_pool": [wide]}) == [
        "server 0 opened connections by mendari-engine-cache, no pool of the budget",
        "server 0 held 3 connections by mendari-engine-writers at once, over its bound of 2",
    ]


def test_a_pooler_never_read_fails_the_run_rather_than_counting_none() -> None:
    connections = {"budget": BUDGET, "most_by_process": [8], "most_by_pool": [BY_POOL]}
    unread = {"most_clients": 0, "reads": 0, "error": None}
    refused = {**unread, "error": "OperationalError: not allowed"}
    assert judge_connections({**connections, "pooler": unread}) == [
        "PgBouncer's clients were never read (no read): the pooler's count is unknown"
    ]
    assert judge_connections({**connections, "pooler": refused}) == [
        "PgBouncer's clients were never read (OperationalError: not allowed): the pooler's "
        "count is unknown"
    ]


def test_a_watch_that_cannot_reach_the_pooler_says_why() -> None:
    watch = PoolerWatch("postgresql://nobody:x@127.0.0.1:9/none?connect_timeout=1", "none")
    watch.start()
    watch._thread.join(10)
    stopped = watch.stop()
    assert stopped["reads"] == 0 and stopped["error"]
    connections = {"budget": BUDGET, "most_by_process": [8], "most_by_pool": [BY_POOL]}
    assert judge_connections({**connections, "pooler": stopped})[0].startswith(
        "PgBouncer's clients were never read ("
    )


def test_the_budget_follows_the_settings_the_servers_are_given() -> None:
    assert budget_of({}, 1) == BUDGET
    wider = budget_of({"MENDARI_DB_POOL": "6", "MENDARI_DB_UNCHAINED": "1"}, 2)
    assert wider["per_process"] == 6 + 2 + 2 + 1 + 1 and wider["total"] == 2 * 12
    assert wider["pools"]["readers"] == 6 and wider["pools"]["unchained"] == 1


@pytest.mark.parametrize(
    ("changed", "said"),
    [
        ({"sent_per_s": 371.0}, "the harness sent the load 371.0/s of the 391.1/s it offers"),
        ({"client_lag_p99_ms": 50.1}, "the harness sent the load 50.1 ms late at p99, over 50"),
    ],
)
def test_a_harness_that_offers_less_than_it_says_fails_as_the_harnesss(
    changed: dict[str, Any], said: str
) -> None:
    failures = judge_overload(overload_found(**changed))
    assert len(failures) == 1 and failures[0].startswith(said), failures
    assert "the harness's failure, not the server's" in failures[0]
    assert judge_offered("A", overload_found(sent_per_s=372.0)) == []  # 95.1%


def orgs_found(**changed: Any) -> dict[str, Any]:
    found: dict[str, Any] = {
        "b_p99_s": {"alone": 0.040, "strangers": 0.045, "beside": 0.047, "stopped": 0.050},
        "b_statuses": {
            "alone": {"200": 100},
            "strangers": {"200": 100},
            "beside": {"200": 100},
            "stopped": {"200": 100},
        },
        "strangers_misanswered": {"count": 0, "examples": []},
        "longest_hold_stopped_s": 0.03,
        "a_recorded_stopped": 500,
        "a_offered": {"offered_per_s": 223.5, "sent_per_s": 223.0, "client_lag_p99_ms": 3.0},
        "misanswered": {"count": 0, "examples": []},
        "unrecorded": 0,
        "verified": True,
        "connections": {
            "budget": BUDGET,
            "most_by_process": [9],
            "most_by_pool": [BY_POOL],
            "pooler": None,
        },
    }
    found.update(changed)
    return found


def test_organizations_that_keep_every_statement_pass() -> None:
    assert judge_orgs(orgs_found()) == []
    assert isolation(orgs_found()) == []


def test_isolation_and_stopped_limits_compare_before_display_rounding() -> None:
    times = {"alone": 0.012, "beside": 0.0144, "stopped": 0.2644}
    assert isolation(orgs_found(b_p99_s=times)) == []
    assert judge_orgs(orgs_found(b_p99_s=times)) == []
    assert isolation(orgs_found(b_p99_s={**times, "beside": 0.014400001}))
    assert judge_orgs(orgs_found(b_p99_s={**times, "stopped": 0.264400001}))
    before = {"alone": 0.016, "beside": 0.017401, "stopped": 0.267400}
    assert judge_orgs(orgs_found(b_p99_s=before)) == []


@pytest.mark.parametrize(
    ("changed", "said"),
    [
        (
            {"b_p99_s": {"alone": 0.040, "beside": 0.050, "stopped": 0.3001}},
            "B's p99 with A's ledger row's writer stopped 300.1 ms, over B's with A beside it "
            "50.0 ms by more than 20% or 250 ms",
        ),
        (
            {"b_p99_s": {"alone": 0.04, "beside": 1.4, "stopped": 1.6801}},
            "B's p99 with A's ledger row's writer stopped 1680.1 ms, over B's with A beside it "
            "1400.0 ms by more than 20% or 250 ms",
        ),
        ({"longest_hold_stopped_s": 1.2}, "the chain's lock was held 1.20 s while A's"),
        ({"a_recorded_stopped": 0}, "no decision of A's was recorded while"),
        (
            {"b_statuses": {"alone": {"200": 99, "503": 1}, "beside": {}, "stopped": {}}},
            "B was refused 1 time(s) alone",
        ),
        (
            {"b_statuses": {"alone": {}, "beside": {}, "stopped": {"200": 9, "503": 392}}},
            "B was refused 392 time(s) with A's ledger row's writer stopped",
        ),
        (
            {"b_statuses": {"alone": {}, "beside": {"503": 6}, "stopped": {}}},
            "B was refused 6 time(s) with A beside it",
        ),
        (
            {"b_statuses": {"strangers": {"200": 90, "503": 3}}},
            "B was refused 3 time(s) beside credentials no key's",
        ),
        (
            {"strangers_misanswered": {"count": 2, "examples": ["503 in 180 ms"]}},
            "2 answer(s) to credentials no key's neither a 401",
        ),
        (
            {"a_offered": {"offered_per_s": 223.5, "sent_per_s": 150.0, "client_lag_p99_ms": 1}},
            "the harness sent A 150.0/s of the 223.5/s it offers",
        ),
        ({"unrecorded": 3}, "3 decision(s) answered and not recorded"),
        ({"verified": False}, "the chain does not verify"),
    ],
)
def test_organizations_that_break_a_statement_fail_naming_it(
    changed: dict[str, Any], said: str
) -> None:
    failures = judge_orgs(orgs_found(**changed))
    assert len(failures) == 1 and failures[0].startswith(said)


def test_b_slowed_beside_a_is_isolation_reported_while_not_yet_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slowed = orgs_found(b_p99_s={"alone": 0.040, "beside": 0.0481, "stopped": 0.050})
    said = ["B's p99 with A beside it 48.1 ms, over B's alone 40.0 ms by more than 20%"]
    assert isolation(slowed) == said
    assert NOT_YET_HELD.get("isolation")
    assert judge_orgs(slowed) == []  # reported, not held, while it is on the list
    monkeypatch.setattr(load_job, "NOT_YET_HELD", {})
    assert judge_orgs(slowed) == said  # held the day it leaves the list


def test_b_refused_is_held_while_isolation_is_not() -> None:
    """The review's case: B turned away every time while A's writer is stopped, its p99 over
    the successes it had left looking fine. B refused fails the run whatever `NOT_YET_HELD`
    says, and its p99 counts each refusal as never served."""
    assert NOT_YET_HELD.get("isolation")
    refused = orgs_found(
        b_p99_s={"alone": 0.04, "beside": 0.047, "stopped": 0.0},
        b_statuses={"alone": {"200": 9}, "beside": {"200": 9}, "stopped": {"503": 392}},
    )
    assert judge_orgs(refused) == ["B was refused 392 time(s) with A's ledger row's writer stopped"]


def test_b_s_p99_counts_a_refusal_as_never_served() -> None:
    served = [answer(200, 0.01 * n) for n in range(1, 101)]
    assert p99_answered(served) == pytest.approx(1.0)
    assert p99_answered([*served[:98], answer(503, 0.002, "1"), answer(503, 0.002, "1")]) == (
        float("inf")
    )
    more = [answer(200, 0.01 * n) for n in range(1, 200)]  # one refusal in 200: not the p99
    assert p99_answered([*more, answer(503, 0.002, "1")]) == pytest.approx(1.99)


def test_a_stopped_writer_that_moved_nothing_passes_on_a_loaded_machine() -> None:
    """The review's run 2 (load 5.4 to 8.1): B's p99 195.9 ms with the writer stopped against
    141.9 ms beside A, the longest hold 0.03 s and B never refused; the noise of the 4th
    highest of 390 answers, not the writer. The floor passes it; the base's 15 s does not."""
    noisy = orgs_found(b_p99_s={"alone": 0.037, "beside": 0.1419, "stopped": 0.1959})
    assert judge_orgs(noisy) == []
    base = orgs_found(b_p99_s={"alone": 0.057, "beside": 0.146, "stopped": 14.958})
    assert judge_orgs(base)[0].startswith("B's p99 with A's ledger row's writer stopped 14958.0")


def test_the_locks_share_of_each_second_is_what_the_holds_covered() -> None:
    holds = [(10.0, 10.25), (10.5, 11.5), (12.9, 13.0), (9.0, 10.1)]
    assert lock_share_by_second(holds, 10.0, 3) == [0.85, 0.5, 0.1]
    assert lock_share_by_second([(10.0, 14.0)], 10.0, 2) == [1.0, 1.0]
    assert lock_share_by_second([], 10.0, 0.5) == [0.0]


def test_install_load_uses_two_allowed_cpus_and_checks_the_whole_mask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = {0: {11, 3, 7, 12}, 321: {3, 7}}
    monkeypatch.setattr(os, "sched_getaffinity", allowed.__getitem__, raising=False)
    monkeypatch.delenv("MENDARI_TEST_LOAD_CPUS", raising=False)
    assert load_job.install_cpus() == "3,7"
    assert load_job.checked_cpus() is None
    monkeypatch.setenv("MENDARI_TEST_LOAD_CPUS", "3,7")
    with pytest.raises(RuntimeError, match="affinity"):
        load_job.checked_cpus()  # the server inherited the entire runner
    allowed[0] = {7, 3}
    assert load_job.checked_cpus() == [3, 7]
    assert load_job.checked_cpus(321) == [3, 7]
    allowed[321] = {3, 11}
    with pytest.raises(RuntimeError, match="affinity"):
        load_job.checked_cpus(321)
    allowed[0] = {3}
    with pytest.raises(RuntimeError, match="two CPUs"):
        load_job.install_cpus()
    monkeypatch.setenv("MENDARI_TEST_LOAD_CPUS", "3")
    with pytest.raises(RuntimeError, match="affinity"):
        load_job.checked_cpus()


@pytest.mark.parametrize(
    "available,driver", [([3, 7, 11, 12], [11, 12]), ([3, 7, 9], [9]), ([3, 7], [3, 7])]
)
def test_install_placement_separates_load_clients_and_restores_the_driver_on_abort(
    available: list[int], driver: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    masks = {0: set(available)}
    monkeypatch.setattr(os, "sched_getaffinity", masks.__getitem__, raising=False)
    monkeypatch.setattr(
        os, "sched_setaffinity", lambda pid, mask: masks.update({pid: set(mask)}), raising=False
    )
    monkeypatch.setenv("MENDARI_TEST_LOAD_CPUS", "3,7")
    with (
        pytest.raises(ValueError, match="experiment interrupted"),
        load_job.placement("install") as cpus,
    ):
        assert cpus == {"site": [3, 7], "driver": driver}
        assert masks[0] == set(driver)
        raise ValueError("experiment interrupted")
    assert masks[0] == set(available)
    with pytest.raises(RuntimeError, match="affinity"), load_job.placement("two"):
        pytest.fail("the other load shapes must keep their own configuration")
    monkeypatch.setenv("MENDARI_TEST_LOAD_CPUS", "3,9")
    with pytest.raises(RuntimeError, match="affinity"), load_job.placement("install"):
        pytest.fail("the server selection must match the database")
    assert masks[0] == set(available)


def test_unbound_runs_need_no_linux_affinity_support(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MENDARI_TEST_LOAD_CPUS", raising=False)
    monkeypatch.delattr(os, "sched_getaffinity", raising=False)
    with load_job.placement("install") as cpus:
        assert cpus is None
    with pytest.raises(RuntimeError, match="Linux"):
        load_job.install_cpus()


def test_incomplete_driver_binding_never_counts_as_a_site_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MENDARI_TEST_LOAD_CPUS", "1,2")
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {1, 2, 8, 9}, raising=False)
    monkeypatch.setattr(os, "sched_setaffinity", lambda pid, cpus: None, raising=False)
    with pytest.raises(RuntimeError, match="driver CPU affinity"), load_job.placement("install"):
        pytest.fail("a request to restrict a driver is not proof of placement")


def test_install_report_prints_verified_placement_even_if_the_run_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = {0: {1, 2, 8, 9}, 123: {1, 2}}
    monkeypatch.setattr(os, "sched_getaffinity", allowed.__getitem__, raising=False)
    monkeypatch.setattr(
        os, "sched_setaffinity", lambda pid, cpus: allowed.update({pid: set(cpus)}), raising=False
    )
    monkeypatch.setenv("MENDARI_TEST_LOAD_CPUS", "1,2")
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(load_job, "_commit", lambda _: "unit")

    class Server:
        pid = 123

    def measured(*args: Any) -> dict[str, Any]:
        assert allowed[0] == {8, 9}
        job = load_job.Run(ROOT, "", "", "test", {}, tmp_path)
        servers: Any = [Server()]
        job.processes = servers
        assert job.take() == []
        allowed[123] = {1, 2, 8, 9}
        with pytest.raises(RuntimeError, match="server CPU affinity"):
            job.take()
        return {"shape": "install", "target": "direct", "failures": ["deliberate refusal"]}

    monkeypatch.setattr(load_job, "overload", measured)
    report = tmp_path / "result.json"
    assert load_job.main(["--part", "overload", "--json", str(report)]) == 1
    saved = json.loads(report.read_text())
    assert saved["cpu_affinity"] == {"site": [1, 2], "driver": [8, 9]}
    assert saved["failures"] == ["overload: deliberate refusal"]
    assert allowed[0] == {1, 2, 8, 9}


def test_install_workflow_binds_the_database_and_server_to_the_same_pair() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/load.yml").read_text())
    (script,) = [
        step["run"]
        for step in workflow["jobs"]["load"]["steps"]
        if "--part overload" in step.get("run", "")
    ]
    triggers = workflow.get("on", workflow.get(True))
    assert "runner_cpus" not in triggers["workflow_call"]["inputs"]
    assert triggers["workflow_dispatch"]["inputs"]["runner_cpus"]["default"] is False
    control = workflow["jobs"]["load"]["env"]["LOAD_RUNNER_CPUS"]
    assert "github.event_name == 'workflow_dispatch' && inputs.runner_cpus" in control
    assert 'if [ "$LOAD_SHAPE" = install ] && [ -z "$LOAD_RUNNER_CPUS" ]' in script
    assert "install_cpus()" in script
    assert 'docker update --cpuset-cpus="$cpus" mendari-pg mendari-pgbouncer' in script
    assert 'export MENDARI_TEST_LOAD_CPUS="$cpus"' in script
    assert "docker inspect" in script and ".HostConfig.CpusetCpus" in script
    assert script.index("docker update") < script.index("--part overload")
    assert "--part overload --part orgs" in script and "--factor" not in script
    assert "--setting" not in script and "--seconds" not in script


def test_the_capacity_is_the_benchs_row_for_the_shape() -> None:
    for name in ("bench_chain.json", "bench_chain_ci.json"):
        baseline = json.loads((ROOT / "tests" / "baselines" / name).read_text())
        for shape in SHAPES.values():
            assert capacity(baseline, shape, "direct") > 0
    local = json.loads((ROOT / "tests" / "baselines" / "bench_chain.json").read_text())
    assert capacity(local, SHAPES["install"], "direct") == pytest.approx(195.57)
    assert capacity(local, SHAPES["two"], "direct") == pytest.approx(218.54)
    with pytest.raises(SystemExit, match="no direct row"):
        capacity({"rows": []}, SHAPES["install"], "direct")


def test_an_organizations_share_is_its_slots_over_the_shared_ones() -> None:
    assert org_share(195.57, 32, 16, 4) == pytest.approx(195.57 * 16 / 28)
    assert org_share(100.0, 32, None, 4) == 100.0
    assert org_share(100.0, 32, 40, 4) == 100.0


def test_an_open_loop_schedule_is_due_at_each_segments_rate() -> None:
    due = list(due_times([(0.0, 4.0), (1.0, 0.0), (2.0, 2.0)], 3.0))
    assert due == [0.0, 0.25, 0.5, 0.75, 2.0, 2.5]


def test_a_stream_keys_every_other_decision_and_strangers_sign_in_as_nobody() -> None:
    """The callers send as `mendari.client` does every other decision (a fresh
    `Idempotency-Key`), the rest with none; a strangers' stream signs each request in with a
    key never made. Against a small local server that records what it was sent."""
    import http.server
    import threading
    import time

    from tests.support.load_job import _Stream

    seen: list[tuple[str | None, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["content-length"]))
            seen.append((self.headers.get("authorization"), self.headers.get("idempotency-key")))
            body = b'{"id": "d"}'
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        now = time.perf_counter()
        answers = _Stream([port], "ohk_known", "org", b"{}").run([(now, 100.0)], now + 0.1, 4)
        assert len(answers) == 10 and all(a.status == 200 for a in answers)
        assert sorted(a.keyed for a in answers) == [False] * 5 + [True] * 5
        keys = [key for _, key in seen if key is not None]
        assert len(keys) == 5 == len(set(keys))  # each keyed decision a key of its own
        assert {auth for auth, _ in seen} == {"Bearer ohk_known"}
        seen.clear()
        now = time.perf_counter()
        _Stream([port], "", "strangers", b"{}", strangers=True).run([(now, 100.0)], now + 0.1, 4)
        credentials = [auth for auth, _ in seen]
        assert len(credentials) == 10 == len(set(credentials))
        assert all(str(auth).startswith("Bearer ohk_") for auth in credentials)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("mode", ["callers", "clients", "broken"])
def test_idle_callers_keep_their_connections_until_the_last_full_read(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Both requests start. The quick caller retires before the slow one's body arrives."""
    ready = threading.Barrier(2, timeout=10)
    callers: dict[int, threading.Thread] = {}
    order: list[tuple[str, int]] = []

    class Connection:
        status = 200

        def __init__(self, host: str, port: int, timeout: int):
            self.port = port
            callers[port] = threading.current_thread()

        def request(self, *args: Any, **kwargs: Any) -> None:
            ready.wait()

        def getresponse(self) -> Connection:
            return self

        def read(self) -> bytes:
            if self.port == 11:
                callers[10].join(10)
                assert not callers[10].is_alive()
            order.append(("read", self.port))
            return b'{"id":"done"}'

        def getheader(self, name: str) -> None:
            return None

        def close(self) -> None:
            order.append(("close", self.port))

    monkeypatch.setattr(load_job.http.client, "HTTPConnection", Connection)
    schedule = [(0.0, 1.0)]
    drained = threading.Barrier(2, action=lambda: order.append(("drain", 0)), timeout=10)
    if mode == "clients":
        # One caller in each client. Both clients must reach the shared barrier before
        # either may close its connections.
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [
                pool.submit(
                    load_job._Stream([port], "synthetic", "org", b"{}").run,
                    schedule,
                    1.0,
                    1,
                    drained,
                )
                for port in (10, 11)
            ]
            answers = [a for task in tasks for a in task.result()]
        assert order.pop(2) == ("drain", 0)
    else:
        stream = load_job._Stream([10, 11], "synthetic", "org", b"{}")
        if mode == "broken":
            drained.abort()
            with pytest.raises(threading.BrokenBarrierError):
                stream.run(schedule, 2.0, 2, drained)
            answers = stream.answers
        else:
            answers = stream.run(schedule, 2.0, 2)
    assert len(answers) == 2 and all(a.status == 200 for a in answers)
    assert order[:2] == [("read", 10), ("read", 11)]
    assert sorted(order[2:]) == [("close", 10), ("close", 11)]


def test_each_client_process_interleaves_and_a_pause_ends_its_segment() -> None:
    """A stream's processes leave between each other's decisions, and a segment that offers
    nothing (the strangers' end) still ends the one before it in every process: shifted by a
    gap of a rate of 0, it once started never, and the second process offered for ever (the
    first run of the strangers' phase, its client process never done)."""
    share = [(0.0, 0.0), (10.0, 50.0), (20.0, 0.0)]
    assert interleaved(share, 0, 2) == share
    assert interleaved(share, 1, 2) == [(0.0, 0.0), (10.01, 50.0), (20.0, 0.0)]
    due = list(due_times(interleaved(share, 1, 2), 30.0))
    assert len(due) == 500 and due[-1] < 20.0


@pytest.mark.parametrize("set_as", [201, 503])
def test_a_hold_set_and_its_lift_are_two_answers(set_as: int) -> None:
    """Each is timed on its own, and a hold that was not set has no lift."""
    asked: list[str] = []

    class Server(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: Any) -> None: ...

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["content-length"]))
            asked.append("hold")
            time.sleep(0.05)
            body = b'{"id": "h1"}'
            self.send_response(set_as)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self) -> None:
            asked.append(self.path)
            time.sleep(0.05)
            self.send_response(204)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        people = {"governance": "a=b"}
        ends = time.perf_counter() + 0.7
        found = load_job._probe(server.server_address[1], people, "hold", ends)
        server.shutdown()
    (sets, unset), (lifts, unlifted) = found["hold"], found["lift"]
    assert set(found) == {"hold", "lift"} and sets and unlifted == []
    assert min(sets) >= 0.05
    if set_as == 201:
        assert asked == ["hold", "/api/holds/h1"] * len(sets)
        assert len(lifts) == len(sets) and unset == [] and min(lifts) >= 0.05
    else:
        assert asked == ["hold"] * len(sets) and lifts == [] and len(unset) == len(sets)


def test_the_ordinary_job_runs_what_ships(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its servers are given no limit of their own, whatever the shell has: each runs, and says it
    runs, the install's defaults. Only a trial's arm is given another (`TRIAL_SETTINGS`)."""
    limits = {f"MENDARI_{name}" for name in (
        "THREADS", "MAX_DECISIONS", "MAX_DECISIONS_PER_ORG", "TURNS", "DECISIONS_AT_WORK"
    )}  # fmt: skip
    for name in limits:
        monkeypatch.setenv(name, "1")
    given = load_job.child_env({**load_job.bench.server_settings(), **load_job.EXTRA_SETTINGS})
    assert not limits & set(given)
    workflow = yaml.safe_load((load_job.ROOT / ".github/workflows/load.yml").read_text())
    ordinary = json.dumps(workflow["jobs"]["load"])
    assert "--setting" not in ordinary and not any(name in ordinary for name in limits)
    for name in limits:
        monkeypatch.delenv(name)
    assert load_server.Turns(lambda *_: None).found() == {
        "each": 0,
        "waited": {},
        "forced": 0,
        "alone": 8,
    }
    assert load_job.TRIAL_SETTINGS == {"MENDARI_DECISIONS_AT_WORK": "0"}
