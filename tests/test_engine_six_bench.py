# SPDX-License-Identifier: Apache-2.0
"""The tools of batch 0 of `mendari-engine/6` (notes/plans/e6-engine-6.md): the rows they write,
what they compare, what they refuse and how a figure is held to its limit. Nothing here times
anything: the figures are taken by one command on a quiet machine."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import db, replay, replay_wire
from mendari.core.canonical import canonical
from tests.conftest import POSTGRES_URL, ROOT, postgres_target
from tests.support import engine_six_bench as bench
from tests.support import stored_contracts, writer_pin
from tests.support.bench_scale_limits import Stopped
from tests.support.child_env import measured
from tests.support.queue_layout import AGENT, OWNER
from tests.support.released import execute, postgres

PLAN = ROOT / "notes/plans/e6-engine-6.md"
BASE = "2026-11-17T12:00:00.000+00:00"
TINY = bench.Sizes(
    reads=240, indexes=240, rounds=2, verify_rounds=1, locks=2, inserts=2, builds=2, capture=3,
    largest=1, chain_runs=1, chain_seconds=0.5, chain_delays=(0.0,),
)  # fmt: skip


@pytest.fixture(autouse=True)
def no_writer_wrote_the_other_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite holds every record its stores are given to what `mendari-engine/5` writes
    (`writer_pin`, `stored_contracts`). A record of the other shape is this tool's, in a
    database of the test's own: it alone is left out, here alone."""

    def others(rows: list[tuple[str, str, dict[str, Any]]]) -> list[tuple[str, str, Any]]:
        return [row for row in rows if '"record_format"' not in str(row[2].get("record"))]

    pinned, observed = writer_pin.record_rows, stored_contracts.observe
    monkeypatch.setattr(writer_pin, "record_rows", lambda rows: pinned(others(rows)))
    monkeypatch.setattr(
        stored_contracts, "observe", lambda rows, **kw: observed(others(rows), **kw)
    )


@pytest.fixture(scope="module")
def templates() -> bench.Templates:
    return bench.templates(run=6)


@pytest.fixture(params=["sqlite", "postgres"])
def pair(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[str, str]]:
    """Two empty databases of the test's own."""
    if request.param == "sqlite":
        yield str(tmp_path / "one.db"), str(tmp_path / "two.db")
        return
    with postgres_target() as one, postgres_target() as two:
        yield one, two


def rows(target: str, sql: str) -> list[dict[str, Any]]:
    with (
        closing(AuditStore(target, phi=bench.PHI, read_only=True)) as store,
        store._db.snapshot() as db,
    ):
        return db.all(sql)


# -- the limits -----------------------------------------------------------------------------


def test_the_plan_and_the_tool_hold_the_same_limits() -> None:
    written = {
        name: float(value)
        for name, value in re.findall(
            r"^\| `([a-z0-9_.]+)` \| ([0-9.]+) \|", PLAN.read_text(encoding="utf-8"), re.MULTILINE
        )
    }
    assert written == {name: float(value) for name, value in bench.LIMITS.items()}


def _lat(p50: float, p95: float) -> dict[str, float]:
    return {"p50_ms": p50, "p95_ms": p95}


def _arms(one: str, two: str, p50: float = 10.0, p95: float = 12.0, **more: Any) -> dict[str, Any]:
    return {one: _lat(p50, p95), two: _lat(p50, p95), **more}


def _fall(figure: str, fall: float, allowed: float | None, limit: str) -> dict[str, Any]:
    return {"figure": figure, "fall": fall, "allowed": allowed, "limit": limit}


def report() -> dict[str, Any]:
    """A run in which every figure is well inside its limit."""
    reads = {
        name: _arms("five", "six", extra_bytes_per_record=0 if name == "stats" else 2107.0)
        for name in bench.READS
    }
    reads["stats"]["extra_bytes"] = 0
    reads["workflow_last"]["links"] = 199
    reads["workflow_last"]["extra_bytes_per_record"] = 11_825.0
    backend = {"reads": reads, "locks": {op: _arms("five", "six", 1.0, 2.0) for op in bench.LOCKS}}
    indexed = {
        "build_s": [2.0, 3.0, 2.5],
        "bytes_per_pending": 180.0,
        "page": _arms("plain", "indexed", same=True),
        "insert": _arms("plain", "indexed", 1.0, 2.0),
    }
    return {
        "capture": {
            "demo": _lat(0.1, 0.2),
            "many": _lat(1.0, 2.0),
            "largest": _lat(100.0, 200.0),
        },
        "reads": {name: copy.deepcopy(backend) for name in bench.BACKENDS},
        "indexes": {
            "sqlite": copy.deepcopy(indexed),
            "postgres": {**copy.deepcopy(indexed), "longest_ids": {"inserted": True}},
        },
        "rates": {
            "automated": [
                _fall("direct, 0 ms, 1 proc, 8", 0.01, 0.05, "rates.fall"),
                _fall("direct, 1 ms, 1 proc, 1", 0.30, None, "rates.fall"),
            ],
            "waiting": [_fall("waiting, 8", 0.01, 0.05, "rates.waiting_fall")],
        },
    }


def _over(measured: dict[str, Any]) -> list[str]:
    return [line["figure"] for line in bench.judge(measured) if not line["holds"]]


def test_a_run_inside_every_limit_holds_and_names_each_limit() -> None:
    lines = bench.judge(report())
    assert all(line["holds"] for line in lines)
    used = {name for line in lines for name in line["limits"]}
    assert used == set(bench.LIMITS)


@pytest.mark.parametrize(
    ("path", "value", "figure"),
    [
        ("capture.demo.p50_ms", 0.2501, "capture.demo.p50_ms"),
        ("capture.largest.p95_ms", 501.0, "capture.largest.p95_ms"),
        ("reads.sqlite.reads.page.extra_bytes_per_record", 2305.0, "sqlite page bytes"),
        ("reads.postgres.reads.stats.extra_bytes", 1, "postgres stats bytes"),
        ("reads.sqlite.reads.page.six.p50_ms", 35.1, "sqlite page p50 rise"),
        ("reads.sqlite.reads.verify.six.p50_ms", 12.6, "sqlite verify p50 rise"),
        ("reads.postgres.reads.summary.six.p95_ms", 2000.5, "postgres summary p95"),
        ("reads.sqlite.locks.erasure.six.p50_ms", 1.21, "sqlite erasure lock p50 rise"),
        ("reads.sqlite.locks.review.six.p95_ms", 3.1, "sqlite review lock p95 rise"),
        ("indexes.sqlite.build_s", [2.0, 120.1, 3.0], "sqlite index builds"),
        ("indexes.postgres.bytes_per_pending", 401.0, "postgres index size"),
        ("indexes.postgres.page.indexed.p50_ms", 35.1, "postgres 500-row page p50 rise"),
        ("indexes.postgres.page.same", False, "postgres 500-row page content"),
        ("indexes.sqlite.insert.indexed.p50_ms", 1.21, "sqlite pending insert p50 rise"),
        ("indexes.postgres.longest_ids.inserted", False, "postgres longest ids"),
        ("rates.automated.0.fall", 0.051, "rates direct, 0 ms, 1 proc, 8"),
        ("rates.waiting.0.fall", 0.051, "rates waiting, 8"),
        # 2,304 for one record and 56 for each of the 199 decisions the last one follows.
        (
            "reads.sqlite.reads.workflow_last.extra_bytes_per_record",
            13_449.0,
            "sqlite workflow_last bytes",
        ),
    ],
)
def test_each_figure_past_its_limit_is_named(path: str, value: Any, figure: str) -> None:
    measured = report()
    at: Any = measured
    *parents, last = path.split(".")
    for name in parents:
        at = at[int(name)] if isinstance(at, list) else at[name]
    assert last in at
    at[last] = value
    assert _over(measured) == [figure]


def test_a_figure_that_was_not_measured_is_no_pass() -> None:
    measured = report()
    del measured["reads"]["postgres"]["locks"]["outcome"]
    with pytest.raises(KeyError):
        bench.judge(measured)


def test_the_larger_of_a_share_and_a_floor_bounds_a_lock() -> None:
    measured = report()
    held = measured["reads"]["sqlite"]["locks"]["review"]
    held["five"]["p50_ms"], held["six"]["p50_ms"] = 10.0, 10.9  # past 0.2 ms, inside 10%
    held["five"]["p95_ms"], held["six"]["p95_ms"] = 20.0, 23.9  # past 1 ms, inside 20%
    assert _over(measured) == []


def test_zero_distance_rates_allow_the_larger_of_five_percent_and_the_plain_runs_spread() -> None:
    def taken(per_s: dict[str, list[float]], delay: float) -> dict[str, Any]:
        callers = {
            n: {"decisions_per_s": sorted(runs)[len(runs) // 2], "decisions_per_s_runs": runs}
            for n, runs in per_s.items()
        }
        row = {"target": "direct", "delay_ms": delay, "processes": 1, "callers": callers}
        return {"runs": 3, "rows": [row]}

    kept = {"runs": 5, "rows": taken({"8": [1.0]}, 1.0)["rows"]}
    kept["rows"][0]["callers"]["8"]["tolerance"] = 0.09
    plain = taken({"1": [50, 50, 50], "8": [90, 100, 110], "28": [99, 100, 101]}, 0.0)
    after = taken({"1": [20, 20, 20], "8": [85, 85, 85], "28": [94, 94, 94]}, 0.0)
    judged = {line["figure"]: line for line in bench.falls(plain, after, kept)}
    assert judged["direct, 0 ms, 1 proc, 1"]["allowed"] is None
    assert judged["direct, 0 ms, 1 proc, 8"] == {
        "figure": "direct, 0 ms, 1 proc, 8", "plain": 100, "indexed": 85,
        "fall": pytest.approx(0.15), "allowed": pytest.approx(0.2), "limit": "rates.fall",
    }  # fmt: skip
    assert judged["direct, 0 ms, 1 proc, 28"]["allowed"] == 0.05
    waiting = bench.falls(plain, after, kept, waiting=True)
    assert [line["figure"] for line in waiting] == [f"waiting, {name}" for name in judged]
    assert {line["limit"] for line in waiting} == {"rates.waiting_fall"}
    assert {line["limit"] for line in judged.values()} == {"rates.fall"}
    near = bench.falls(taken({"8": [100]}, 1.0), taken({"8": [90]}, 1.0), kept)
    assert near[0]["allowed"] == 0.09 and near[0]["fall"] == pytest.approx(0.1)


# -- what it refuses ------------------------------------------------------------------------


def test_a_busy_full_or_changed_machine_is_refused() -> None:
    ready: dict[str, Any] = {
        "load": (1.0, 2.0, 9.0),
        "cpus": 10,
        "free": 61 * 1024**3,
        "dirty": False,
    }
    assert bench.refusals(**ready) == []
    assert "load" in bench.refusals(**{**ready, "load": (3.1, 1.0, 1.0)})[0]
    assert "load" in bench.refusals(**{**ready, "load": (1.0, 3.1, 1.0)})[0]
    assert "load" in bench.refusals(**{**ready, "cpus": 4})[0]
    assert "60 GiB" in bench.refusals(**{**ready, "free": 60 * 1024**3 - 1})[0]
    assert "commit" in bench.refusals(**{**ready, "dirty": True})[0]


def test_the_command_refuses_before_it_makes_anything(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(bench, "refusals", lambda **_: ["the load is 9.0"])
    monkeypatch.setattr(bench, "run", lambda *_, **__: pytest.fail("it ran"))
    out = tmp_path / "report.json"
    assert bench.main(["--out", str(out)]) == 2
    assert bench.main(["--check-machine"]) == 2
    assert not out.exists() and "the load is 9.0" in capsys.readouterr().err


def test_a_git_that_does_not_answer_is_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def silent(*_: str) -> str:
        raise subprocess.CalledProcessError(69, ["git"], stderr="no licence")

    monkeypatch.setattr(bench, "_git", silent)
    assert bench.main(["--check-machine"]) == 2
    assert "no licence" in capsys.readouterr().err


@pytest.mark.parametrize("events", ["199", "20001"])
def test_a_smoke_run_is_small_and_never_the_evidence(events: str) -> None:
    with pytest.raises(SystemExit):
        bench.main(["--smoke", events])
    assert bench.smoke(2_000).indexes == 2_000 < bench.REAL.indexes == 1_000_000
    assert bench.REAL.reads == 100_000


def test_a_smoke_report_judges_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bench, "_stages", lambda *_: iter([("capture", report()["capture"], True)]))
    # The real run's room on disk is no question here, and a runner has less of it than a Mac.
    monkeypatch.setattr(
        bench, "WORKER_LIMITS", replace(bench.WORKER_LIMITS, scratch_mib=1, reserve_mib=1)
    )
    made = bench.run(TINY, evidence=False, out=tmp_path / "r.json", borrowed=None)
    assert made["evidence"] is False and "judged" not in made
    assert json.loads((tmp_path / "r.json").read_bytes()) == made


def test_each_stage_has_databases_of_its_own_and_leaves_none(tmp_path: Path) -> None:
    limits = replace(bench.WORKER_LIMITS, scratch_mib=1, reserve_mib=1)
    run = bench._Run(TINY, False, bench.Guard(tmp_path, limits), None, BASE)
    for _ in range(2):
        with run.databases("sqlite") as made:
            assert Path(made("seed")).parent.parent == tmp_path
        assert list(tmp_path.iterdir()) == []


def test_runs_alternate_so_that_neither_arm_is_always_first() -> None:
    assert list(bench.turns(("a", "b"), 4)) == [("a", "b"), ("b", "a"), ("a", "b"), ("b", "a")]


# -- the capture's three agents -------------------------------------------------------------


def test_the_capture_cases_are_real_members_up_to_the_formats_limits() -> None:
    cases = bench.capture_cases(demo=3, largest=1)
    for name, made in cases.items():
        for agent, result in made:
            member = bench.from_attempt(agent, result)
            read = replay_wire.read(member)  # an omission raises: a limit must not be past
            assert read.facts.evaluation is not None, name
            assert bench.added_ms(agent, result) > 0
    (agent, result), *_ = cases["many"]
    assert len(result.answers[result.primary].probabilities) == 255
    (agent, result), *_ = cases["largest"]
    member = bench.from_attempt(agent, result)
    values = bench.values(json.loads(member))
    assert 0.9 * replay_wire.MAX_VALUES < values <= replay_wire.MAX_VALUES
    assert 0.7 * replay_wire.MAX_BYTES < len(member) <= replay_wire.MAX_BYTES


# -- the rows -------------------------------------------------------------------------------


def test_both_shapes_are_the_same_decisions_and_verify(
    pair: tuple[str, str], templates: bench.Templates
) -> None:
    five, six = pair
    made = [bench.fill(t, arm, templates, 240, BASE) for t, arm in ((five, "five"), (six, "six"))]
    assert made[0] == made[1] and made[0]["events"] >= 240
    assert 0.15 < made[0]["pending"] / made[0]["decisions"] < 0.3
    query = "SELECT id, org, agent_id, review_status, created_at, record FROM decisions ORDER BY id"
    before, after = rows(five, query), rows(six, query)
    assert len(before) == made[0]["decisions"]
    for old, new in zip(before, after, strict=True):
        record = json.loads(new["record"])
        assert new["record"] == canonical(record)
        report = replay.document(new["record"].encode(), candidate=True)
        # An input refused before any policy ran has none to replay.
        status = "no_policy" if record["outcome"] == "BLOCK" else "same"
        assert (report.status, report.exit_code) == (status, 0)
        assert record.pop("record_format") == replay_wire.RECORD and record.pop("policy_replay")
        assert {**new, "record": canonical(record)} == old
        assert replay.document(old["record"].encode()).status == "legacy"
    mark = "SELECT value FROM settings WHERE name = 'schema'"
    assert rows(six, mark) == [{"value": "mendari-engine/5"}]
    assert {r["writer"] for r in rows(six, "SELECT DISTINCT writer FROM audit_events")} == {5}
    for target in pair:
        with AuditStore(target, phi=bench.PHI, read_only=True) as store:
            checked = store.verify(notes=True)
        assert checked["ok"] and checked["events"] == made[0]["events"]
        assert not checked.get("order") and checked["notes"]["unchecked"] == 0


def test_each_process_writes_the_same_rows(tmp_path: Path, templates: bench.Templates) -> None:
    """The arms are filled by two processes, each with decisions it made: what a clock put in
    them (`latency_ms`) would count as bytes one shape adds."""
    query = "SELECT id, org, latency_ms, created_at, record FROM decisions ORDER BY id"
    found = []
    for name, made in (("one.db", templates), ("two.db", bench.templates(run=6))):
        bench.fill(str(tmp_path / name), "six", made, 240, BASE)
        found.append(rows(str(tmp_path / name), query))
    assert found[0] == found[1]


def test_only_an_empty_database_is_filled(tmp_path: Path, templates: bench.Templates) -> None:
    target = str(tmp_path / "used.db")
    bench.fill(target, "five", templates, 40, BASE)
    with pytest.raises(ValueError, match="empty"):
        bench.fill(target, "six", templates, 40, BASE)


def test_every_read_and_lock_is_taken_on_both_shapes(
    pair: tuple[str, str], templates: bench.Templates
) -> None:
    for target, arm in zip(pair, ("five", "six"), strict=True):
        bench.fill(target, arm, templates, 240, BASE)
    made = bench.compare_shapes(*pair, TINY)
    assert set(made["reads"]) == set(bench.READS) and set(made["locks"]) == set(bench.LOCKS)
    for name, figures in made["reads"].items():
        assert figures["five"]["samples"] == (1 if name == "verify" else 2)
        if name == "stats":
            assert figures["extra_bytes"] == 0
        else:
            assert 1_700 < figures["extra_bytes_per_record"] < 2_600, name
    first, last = made["reads"]["workflow"], made["reads"]["workflow_last"]
    # The run's last decision follows the five before it: each is an entry of its member.
    assert last["links"] == 5 and "links" not in first
    assert 200 < last["extra_bytes"] - first["extra_bytes"] < 5 * 56 + 200
    for figures in made["locks"].values():
        assert figures["five"]["samples"] == figures["six"]["samples"] == 2
        assert figures["six"]["max_ms"] > 0
    for target in pair:  # the sessions timed were real ones, chained
        kinds = {r["event"] for r in rows(target, "SELECT DISTINCT event FROM audit_events")}
        assert kinds >= {"review.resolved", "action.started", "outcome.recorded", "input.erased"}
        with AuditStore(target, phi=bench.PHI, read_only=True) as store:
            assert store.verify(notes=True)["ok"]


def test_the_indexes_are_built_compared_and_left_as_the_layout_the_engine_reads(
    pair: tuple[str, str], templates: bench.Templates
) -> None:
    plain, indexed = pair
    for target in pair:  # the tool clones one store: the same rows either way
        bench.fill(target, "six", templates, 240, BASE)
    made = bench.compare_indexes(plain, indexed, templates, TINY, BASE)
    assert len(made["build_s"]) == 2 and all(s > 0 for s in made["build_s"])
    assert set(made["bytes"]) == {OWNER, AGENT} and made["bytes_per_pending"] > 0
    assert made["page"]["same"] is True
    assert made["page"]["plain"]["samples"] == made["insert"]["indexed"]["samples"] == 2
    for target, revision in ((plain, 0), (indexed, 1)):
        with AuditStore(target, phi=bench.PHI, read_only=True) as store:
            assert store._db.layout_revision == revision
            assert store.verify()["ok"]


@pytest.mark.skipif(not POSTGRES_URL, reason="Postgres's bound on an index entry")
def test_the_longest_ids_fit_both_indexes(templates: bench.Templates) -> None:
    with postgres_target() as target:
        made = bench.longest_ids(target, templates)
        assert made["inserted"] is True and made["found"] is True
        assert made["organization_bytes"] == 255 and made["agent_chars"] > 2_000
        with AuditStore(target, phi=bench.PHI) as store:
            assert store._db.layout_revision == 1


def test_a_page_that_changed_is_not_the_same_page(
    tmp_path: Path, templates: bench.Templates
) -> None:
    targets = [str(tmp_path / name) for name in ("plain.db", "indexed.db")]
    for target in targets:
        bench.fill(target, "six", templates, 80, BASE)
        assert not postgres(target)
    execute(targets[1], "UPDATE decisions SET latency_ms = latency_ms + 1")
    made = bench.compare_indexes(targets[0], targets[1], templates, TINY, BASE)
    assert made["page"]["same"] is False


def test_the_benchmark_serves_an_indexed_database_only_when_asked(tmp_path: Path) -> None:
    from tests.test_bench_chain import bench as chain

    env = chain.server_settings()
    for indexed in (False, True):
        with (
            chain._setting("sqlite", "", "", 0.0, env, tmp_path, indexed=indexed) as setting,
            setting.store(setting.straight) as store,
        ):
            assert store._db.layout_revision == int(indexed)


# -- what each figure is taken of ------------------------------------------------------------
# A clock that only moves when a stand-in spends time, and stand-ins whose cost is known and
# follows what the store they are given really holds. A figure taken of the wrong store, of one
# store twice, or with its work outside the timer shows another number.


class Clock:
    def __init__(self) -> None:
        self.ns = 0

    def spend(self, ms: float) -> None:
        self.ns += round(ms * 1_000_000)

    def sleep(self, seconds: float) -> None:
        self.spend(seconds * 1_000)

    def perf_counter_ns(self) -> int:
        return self.ns

    thread_time_ns = perf_counter_ns

    def perf_counter(self) -> float:
        return self.ns / 1_000_000_000

    monotonic = perf_counter


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    made = Clock()
    monkeypatch.setattr(bench, "time", made)
    return made


def _shape(store: AuditStore) -> str:
    (row,) = store._db.select(db.Read("SELECT record FROM decisions LIMIT 1"))
    return "six" if '"record_format"' in row["record"] else "five"


def test_the_capture_s_time_is_the_member_and_the_longer_record(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    (case, *_) = bench.capture_cases(demo=1, largest=1)["demo"]
    captured, text, digest = bench.from_attempt, bench.canonical, bench._sha_of_canonical

    def spending(work: Callable[..., Any], ms: Callable[[Any], float]) -> Callable[..., Any]:
        def spent(*args: Any) -> Any:
            found = work(*args)
            clock.spend(ms(found))
            return found

        return spent

    monkeypatch.setattr(bench, "from_attempt", spending(captured, lambda _: 5))
    long = replay_wire.RECORD
    monkeypatch.setattr(bench, "canonical", spending(text, lambda t: 3 if long in t else 1))
    monkeypatch.setattr(bench, "_sha_of_canonical", spending(digest, lambda _: 0.5))
    assert bench.added_ms(*case) == pytest.approx(5 + (3 + 0.5) - (1 + 0.5))


def test_a_lock_s_figure_is_its_hold_and_never_its_wait() -> None:
    def hold(wait_s: float) -> None:
        db._lock_timed("postgres", wait_s, 0.002)

    assert bench._held_ms(lambda: hold(0.007)) == pytest.approx(2)
    with pytest.raises(ValueError, match="one session"):
        bench._held_ms(lambda: None)
    with pytest.raises(ValueError, match="one session"):
        bench._held_ms(lambda: [held(0.001) for held in (hold, hold)])


def test_each_read_and_lock_is_timed_on_the_arm_it_names(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, tmp_path: Path, templates: bench.Templates
) -> None:
    pair = str(tmp_path / "five.db"), str(tmp_path / "six.db")
    for target, arm in zip(pair, ("five", "six"), strict=True):
        bench.fill(target, arm, templates, 240, BASE)
    cost, asked = {"five": 3.0, "six": 7.0}, []

    def reads(store: AuditStore, *_: str) -> dict[str, Callable[[], int]]:
        shape = _shape(store)

        def read() -> int:
            asked.append(shape)
            clock.spend(cost[shape])
            return 1

        return dict.fromkeys(bench.READS, read)

    class Desk:
        def __init__(self, store: AuditStore, _: Any) -> None:
            self.held = 10 * cost[_shape(store)]

        def __getattr__(self, name: str) -> Callable[[str], float]:
            if name not in bench.LOCKS:
                raise AttributeError(name)
            return lambda _: self.held

    monkeypatch.setattr(bench, "_reads", reads)
    monkeypatch.setattr(bench, "_Desk", Desk)
    made = bench.compare_shapes(*pair, TINY)
    for name in bench.READS:
        found = {arm: made["reads"][name][arm]["p50_ms"] for arm in ("five", "six")}
        assert found == pytest.approx(cost), name
    for name in bench.LOCKS:
        found = {arm: made["locks"][name][arm]["p50_ms"] for arm in ("five", "six")}
        assert found == pytest.approx({"five": 30.0, "six": 70.0}), name
    # One unrecorded round, then 5, 6, 6, 5.
    assert asked[:6] == ["five", "six", "five", "six", "six", "five"]


def test_each_page_and_insert_is_timed_on_the_layout_it_names(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, tmp_path: Path, templates: bench.Templates
) -> None:
    pair = str(tmp_path / "plain.db"), str(tmp_path / "indexed.db")
    for target in pair:
        bench.fill(target, "six", templates, 240, BASE)
    page, record = bench._page, AuditStore.record
    held = [0.0]

    def paged(store: AuditStore) -> list[dict[str, Any]]:
        clock.spend(3 + 4 * store._db.layout_revision)
        return page(store)

    def recorded(store: AuditStore, *args: Any, **more: Any) -> Any:
        held[0] = 1.0 + store._db.layout_revision
        clock.spend(5 * held[0])
        return record(store, *args, **more)

    def holding(work: Callable[[], object]) -> float:
        work()
        return held[0]

    monkeypatch.setattr(bench, "_page", paged)
    monkeypatch.setattr(AuditStore, "record", recorded)
    monkeypatch.setattr(bench, "_held_ms", holding)
    made = bench.compare_indexes(*pair, templates, TINY, BASE)
    for name, cost in {"page": (3, 7), "insert": (1, 2), "insert_whole": (5, 10)}.items():
        found = made[name]["plain"]["p50_ms"], made[name]["indexed"]["p50_ms"]
        assert found == pytest.approx(cost), name


@pytest.mark.skipif(not POSTGRES_URL, reason="Postgres's statistics")
def test_both_stores_have_fresh_statistics_before_the_first_sample(
    monkeypatch: pytest.MonkeyPatch, templates: bench.Templates
) -> None:
    """Autovacuum had reached the first store filled and not the second, whose samples it then
    ran beside."""
    with postgres_target() as five, postgres_target() as six:
        for target, arm in ((five, "five"), (six, "six")):
            bench.fill(target, arm, templates, 240, BASE)
        seen: list[dict[str, Any]] = []
        elapsed = bench._elapsed_ms

        def first(work: Callable[[], object]) -> float:
            if not seen:
                for target in (five, six):
                    seen.extend(
                        rows(
                            target,
                            "SELECT c.relname AS name, c.reltuples AS kept, s.last_analyze, "
                            "s.last_vacuum, CASE c.relname WHEN 'decisions' THEN (SELECT COUNT(*) "
                            "FROM decisions) ELSE (SELECT COUNT(*) FROM audit_events) END AS n "
                            "FROM pg_class c JOIN pg_stat_user_tables s ON s.relid = c.oid WHERE "
                            "c.oid IN ('decisions'::regclass, 'audit_events'::regclass)",
                        )
                    )
            return elapsed(work)

        monkeypatch.setattr(bench, "_elapsed_ms", first)
        made = bench.compare_shapes(five, six, TINY)
    assert made["autovacuum"] in ("on", "off")  # the server's: this run's own has it off
    assert len(seen) == 4
    for row in seen:
        assert row["last_vacuum"] and row["last_analyze"] and row["kept"] == row["n"] > 0, row


# -- the stages ------------------------------------------------------------------------------


class Worked:
    """Stands in for the guard: what it was asked to run, and what each run answers."""

    def __init__(self, root: Path, answer: Callable[[Sequence[str]], bytes]) -> None:
        self.root, self.answer = root, answer
        self.asked: list[tuple[list[str], dict[str, str], bytes]] = []
        self.postgres: Callable[[], tuple[int, int]] | None = None
        self.checked = 0
        self.rss: list[int] = []

    def run(self, args: Sequence[str], *, cwd: Path, env: dict[str, str], request: bytes) -> bytes:
        assert cwd == ROOT
        self.asked.append((list(args), env, request))
        return self.answer(args)

    def check(self, *, reserving: int = 0) -> None:
        self.checked += 1

    def check_rss(self, peak: int) -> None:
        self.rss.append(peak)


def _run(guard: Any, *, evidence: bool = False) -> bench._Run:
    return bench._Run(TINY, evidence, guard, None, BASE)


def _databases(monkeypatch: pytest.MonkeyPatch, asked: list[Any]) -> None:
    @contextmanager
    def databases(_: bench._Run, backend: str, **more: Any) -> Iterator[Any]:
        asked.append(("open", backend, more))
        yield bench._Targets(
            lambda job: f"{backend}:{job}", lambda job: asked.append(("drop", job))
        )
        asked.append(("closed", backend))

    monkeypatch.setattr(bench._Run, "databases", databases)


@pytest.mark.parametrize("backend", bench.BACKENDS)
def test_the_stages_fill_each_arm_with_its_own_rows(
    backend: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: list[Any] = []
    _databases(monkeypatch, asked)

    def job(_: bench._Run, name: str, *targets: str, **more: Any) -> dict[str, Any]:
        asked.append((name, *targets, more))
        return {name: len(asked)}

    monkeypatch.setattr(bench._Run, "job", job)
    run = _run(Worked(tmp_path, lambda _: b""))
    seed, rebuild, queue = (f"{backend}:{name}" for name in ("seed", "rebuild", "queue"))
    quiet = ("open", backend, {"autovacuum": False})
    run.reads(backend)
    assert asked == [
        quiet,
        ("fill", seed, {"arm": "five", "events": TINY.reads}),
        ("fill", rebuild, {"arm": "six", "events": TINY.reads}),
        ("shapes", seed, rebuild, {}),
        ("closed", backend),
    ]
    asked.clear()
    run.indexes(backend)
    longest: list[Any] = [("longest", rebuild, {}), ("drop", "rebuild")]
    longest = longest if backend == "postgres" else []
    assert asked == [
        quiet,
        ("fill", seed, {"arm": "six", "events": TINY.indexes}),
        ("indexes", seed, queue, {}),
        ("drop", "queue"),
        *longest,
        ("closed", backend),
    ]


def _chain_report(
    args: Sequence[str], *, lies: str = "", entries: int | None = None
) -> dict[str, Any]:
    """What `bench_chain.py` writes for a command line: 100 decisions a second, or 90 indexed."""
    indexed, waiting = "--queue-indexes" in args, "--waiting" in args
    rate = 90.0 if indexed else 100.0
    callers = {n: {"decisions_per_s": rate} for n in ("1", "8", "28")}
    pending = 530 if waiting else 0
    queue = {"pending": pending}
    if indexed:
        queue |= dict.fromkeys((OWNER, AGENT), pending if entries is None else entries)
    row = {
        "target": "direct", "delay_ms": 0.0, "processes": 1, "callers": callers,
        "metered": 30, "queue": queue,
    }  # fmt: skip
    made = {
        "format": "mendari-bench-chain/1", "runs": 1, "load": [[1.0, 1.0]], "rows": [row],
        "queue_indexes": indexed, "waiting": waiting,
    }  # fmt: skip
    if lies:
        made[lies] = not made[lies]
    return made


def _writing(**more: Any) -> Callable[[Sequence[str]], bytes]:
    def answer(args: Sequence[str]) -> bytes:
        out = next(arg for arg in args if arg.startswith("--json=")).removeprefix("--json=")
        Path(out).write_text(json.dumps(_chain_report(args, **more)), encoding="utf-8")
        return b""

    return answer


def _rated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **more: Any
) -> tuple[Worked, list[Any], Callable[[], Any]]:
    asked: list[Any] = []
    _databases(monkeypatch, asked)
    monkeypatch.setattr(bench, "settle", lambda target: asked.append(("settle", target)))

    def job(_: bench._Run, name: str, *targets: str, **kw: Any) -> dict[str, Any]:
        asked.append((name, *targets, kw))
        return {"pending": 500, "decisions": 2_500}

    monkeypatch.setattr(bench._Run, "job", job)
    guard = Worked(tmp_path, _writing(**more))
    run = replace(_run(guard), sizes=replace(TINY, chain_runs=2, chain_delays=(0.0, 1.0)))
    return guard, asked, run.rates


def test_the_rates_are_of_automated_decisions_and_of_ones_that_wait_on_a_filled_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    guard, asked, rates = _rated(monkeypatch, tmp_path)
    made = rates()
    commands = [args for args, _, _ in guard.asked]
    flags = [[f for f in ("--waiting", "--queue-indexes") if f in args] for args in commands]
    indexes, waits = ["--queue-indexes"], ["--waiting"]
    assert flags == [[], indexes, indexes, [], waits, waits + indexes, waits + indexes, waits]
    assert all("--delays=0,1" in args for args in commands[:4])
    # Every run with waiting decisions starts on a copy of one store of the index stage's size.
    assert all("--delays=0" in args and "--template=seed" in args for args in commands[4:])
    assert not any(arg.startswith("--template") for args in commands[:4] for arg in args)
    assert ("fill", "postgres:seed", {"arm": "six", "events": TINY.indexes}) in asked
    assert [entry[2] for entry in asked if entry[0] == "open"] == [{}, {"autovacuum": False}]
    for name in ("automated", "waiting"):
        falls = {line["figure"].rpartition(" ")[2]: line for line in made[name]}
        assert falls["8"]["fall"] == falls["28"]["fall"] == pytest.approx(0.1)
        assert falls["8"]["allowed"] == 0.05 and falls["1"]["allowed"] is None
    assert made["queues"]["waiting"]["indexed"][0] == [{"pending": 530, OWNER: 530, AGENT: 530}]
    assert made["filled"]["pending"] == 500


@pytest.mark.parametrize("lies", ["queue_indexes", "waiting"])
def test_a_rate_of_another_layout_or_decision_than_asked_for_is_refused(
    lies: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, rates = _rated(monkeypatch, tmp_path, lies=lies)
    with pytest.raises(ValueError, match="not the decisions or the layout asked for"):
        rates()


def test_a_rate_whose_indexes_do_not_hold_every_waiting_decision_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, _, rates = _rated(monkeypatch, tmp_path, entries=529)
    with pytest.raises(ValueError, match="an index does not hold"):
        rates()


def test_each_job_runs_the_measurement_it_names(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    made = object()
    monkeypatch.setattr(bench, "templates", lambda **_: made)
    monkeypatch.setattr(sys, "addaudithook", lambda _: None)  # it could never be taken back
    for name in ("measure_capture", "compare_shapes", "fill", "compare_indexes", "longest_ids"):
        monkeypatch.setattr(bench, name, lambda *args, name=name: {"did": name, "with": args})
    kept = {
        "capture": ("measure_capture", (TINY,)),
        "shapes": ("compare_shapes", ("one", "two", TINY)),
        "fill": ("fill", ("one", "six", made, 7, BASE)),
        "indexes": ("compare_indexes", ("one", "two", made, TINY, BASE)),
        "longest": ("longest_ids", ("one", made)),
    }
    printed: list[Any] = []
    monkeypatch.setattr(bench.json, "dumps", printed.append)
    for job, (name, args) in kept.items():
        monkeypatch.setattr(sys, "stdin", io.StringIO(_request(job)))
        bench._worker()
        found = printed.pop()
        assert found["did"] == name and found["with"] == args and found["peak_rss_bytes"] > 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(_request("other")))
    bench._worker()
    assert "unknown job" in printed.pop()["worker_failed"]
    capsys.readouterr()


def _request(job: str) -> str:
    made = {"job": job, "targets": ["one", "two"], "base": BASE, "arm": "six", "events": 7}
    return json.JSONEncoder().encode({**made, "sizes": asdict(TINY)})


def test_a_worker_s_failure_is_the_run_s(tmp_path: Path) -> None:
    guard = Worked(tmp_path, lambda _: b'said\n{"p50_ms": 1, "peak_rss_bytes": 5}\n')
    assert _run(guard).job("shapes", "a", "b")["p50_ms"] == 1
    assert guard.rss == [5] and json.loads(guard.asked[0][2])["targets"] == ["a", "b"]
    failed = Worked(tmp_path, lambda _: b'{"worker_failed": "ValueError: no"}\n')
    with pytest.raises(RuntimeError, match="ValueError: no"):
        _run(failed).job("shapes")


def test_the_server_s_disk_is_inspected_around_the_timed_work_and_seldom_during_it(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, tmp_path: Path
) -> None:
    looked: list[float] = []
    given: list[dict[str, Any]] = []

    def usage() -> tuple[int, int]:
        looked.append(clock.perf_counter())
        return 1, 10**12

    @contextmanager
    def server(guard: bench.Guard, **more: Any) -> Iterator[bench._Targets]:
        given.append(more)
        guard.postgres = usage
        yield bench._Targets(str, lambda _: None)
        guard.postgres = None

    monkeypatch.setattr(bench, "_postgres", server)
    limits = replace(bench.WORKER_LIMITS, scratch_mib=1, reserve_mib=1)
    guard = bench.Guard(tmp_path, limits)

    def worked(*_: Any, **__: Any) -> bytes:
        for _half in range(200):  # 100 seconds, a look each half second
            clock.sleep(0.5)
            guard.check()
        return b"{}"

    monkeypatch.setattr(guard, "run", worked)
    with _run(guard).databases("postgres", autovacuum=False):
        _run(guard).watched([], env={}, request=b"")
        assert looked == [0.0, 30.0, 60.0, 90.0, 100.0]
        guard.check()  # nothing is timed now: a copy about to be made needs today's figure
        guard.check()
        assert len(looked) == 7
    assert bench.USAGE_SECONDS == 30
    assert given[0]["settings"] == ("autovacuum=off",)
    with _run(guard).databases("postgres"):
        assert given[1]["settings"] == ()


def test_a_stage_waits_for_the_last_one_s_load_and_the_rates_come_last(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked: list[Any] = []
    monkeypatch.setattr(bench, "_quiet", lambda stage: asked.append(("quiet", stage)))

    def noting(name: str) -> Callable[..., str]:
        def noted(_: bench._Run, *args: str) -> str:
            asked.append((name, *args))
            return name

        return noted

    for name in ("job", "reads", "indexes", "rates"):
        monkeypatch.setattr(bench._Run, name, noting(name))
    stages = list(bench._stages(_run(Worked(tmp_path, lambda _: b""), evidence=True), bench.STAGES))
    assert asked == [
        ("job", "capture"),
        ("quiet", "reads, sqlite"), ("reads", "sqlite"),
        ("quiet", "reads, postgres"), ("reads", "postgres"),
        ("quiet", "indexes, sqlite"), ("indexes", "sqlite"),
        ("quiet", "indexes, postgres"), ("indexes", "postgres"),
        ("quiet", "rates"), ("rates",),
    ]  # fmt: skip
    assert [(stage, whole) for stage, _, whole in stages] == [
        ("capture", True), ("reads", False), ("reads", True),
        ("indexes", False), ("indexes", True), ("rates", True),
    ]  # fmt: skip
    asked.clear()
    list(bench._stages(_run(Worked(tmp_path, lambda _: b"")), ("rates",)))
    assert asked == [("rates",)]


def _ready(free_gib: float = 90, load: float = 0.5) -> dict[str, Any]:
    return {
        "load": (load, load, load),
        "cpus": 10,
        "free": int(free_gib * 1024**3),
        "dirty": False,
    }


def test_a_stage_never_starts_beside_other_work(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    loads = iter([9.0, 5.0, 2.0])
    monkeypatch.setattr(bench, "_machine", lambda: _ready(load=next(loads)))
    bench._quiet("reads, sqlite")
    assert next(loads, None) is None and clock.perf_counter() == 20
    monkeypatch.setattr(bench, "_machine", lambda: _ready(load=9.0))
    with pytest.raises(RuntimeError, match=r"reads, postgres: the load is 9\.0"):
        bench._quiet("reads, postgres")
    assert bench.SETTLE_S < clock.perf_counter() - 20 < bench.SETTLE_S + 30


# -- the command -----------------------------------------------------------------------------


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bench, "_machine", _ready)
    monkeypatch.setattr(bench, "_git", lambda *_: "c" * 40)
    monkeypatch.setattr(bench.signal, "signal", lambda *_: None)


def _taking(monkeypatch: pytest.MonkeyPatch, measured: dict[str, Any]) -> None:
    def stages(_: bench._Run, names: Sequence[str]) -> Iterator[tuple[str, Any, bool]]:
        for name in names:
            yield name, measured[name], True

    monkeypatch.setattr(bench, "_stages", stages)
    monkeypatch.setattr(bench.Guard, "preflight", lambda _: None)


@pytest.mark.usefixtures("ready")
def test_the_run_needs_room_for_itself_beside_what_must_stay_free(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert bench.main(["--check-machine"]) == 0
    monkeypatch.setattr(bench, "_machine", lambda: _ready(83.9))
    assert bench.main(["--check-machine"]) == 2
    assert "84 GiB" in capsys.readouterr().err
    monkeypatch.setattr(bench, "_machine", lambda: _ready(84))
    assert bench.main(["--check-machine"]) == 0


@pytest.mark.usefixtures("ready")
def test_the_exit_code_says_whether_every_figure_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _taking(monkeypatch, report())
    assert bench.main(["--out", str(tmp_path / "held.json")]) == 0
    over = report()
    over["capture"]["many"]["p50_ms"] = 2.6
    _taking(monkeypatch, over)
    assert bench.main(["--out", str(tmp_path / "over.json")]) == 1
    said = capsys.readouterr()
    assert "OVER: capture.many.p50_ms: 2.6, limit 2.5" in said.out
    kept = json.loads((tmp_path / "over.json").read_bytes())
    assert [line["figure"] for line in kept["judged"] if not line["holds"]] == [
        "capture.many.p50_ms"
    ]
    assert kept["stages"] == list(bench.STAGES)

    def failing(*_: Any) -> Iterator[tuple[str, Any, bool]]:
        yield "capture", over["capture"], True
        raise Stopped("scratch-limit")

    monkeypatch.setattr(bench, "_stages", failing)
    assert bench.main(["--out", str(tmp_path / "cut.json")]) == 2
    cut = json.loads((tmp_path / "cut.json").read_bytes())
    # What was measured and judged before it stopped is kept, and so is why it stopped.
    assert cut["stopped"] == "Stopped: scratch-limit" and cut["capture"] == over["capture"]
    assert any(not line["holds"] for line in cut["judged"])


@pytest.mark.usefixtures("ready")
def test_a_report_is_never_written_over(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _taking(monkeypatch, report())
    out = tmp_path / "evidence.json"
    assert bench.main(["--out", str(out)]) == 0
    first = out.read_bytes()
    assert bench.main(["--out", str(out)]) == 2
    assert bench.main(["--smoke", "200", "--out", str(out)]) == 2
    assert out.read_bytes() == first and "exists" in capsys.readouterr().err
    with pytest.raises(FileExistsError):
        bench.run(TINY, evidence=False, out=out, borrowed=None)


@pytest.mark.usefixtures("ready")
def test_one_stage_is_taken_again_once_beside_the_report_it_repeats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    measured = report()
    measured["indexes"]["sqlite"]["build_s"] = [130.0]
    _taking(monkeypatch, measured)
    out = tmp_path / "evidence.json"
    assert bench.main(["--out", str(out)]) == 1
    _taking(monkeypatch, {"indexes": report()["indexes"]})
    again = ["--stage", "indexes", "--repeats", str(out)]
    assert bench.main(again) == 0
    kept = json.loads((tmp_path / "evidence.indexes-again.json").read_bytes())
    digest = "sha256:" + hashlib.sha256(out.read_bytes()).hexdigest()
    assert kept["repeats"] == {"report": "evidence.json", "digest": digest}
    assert kept["stages"] == ["indexes"] and "capture" not in kept
    assert {line["figure"].split()[0] for line in kept["judged"]} == {"sqlite", "postgres"}
    capsys.readouterr()
    assert bench.main(again) == 2  # once
    second = ["--stage", "indexes", "--repeats", str(tmp_path / "evidence.indexes-again.json")]
    assert bench.main(second) == 2  # and not by way of the second
    monkeypatch.setattr(bench, "_git", lambda *_: "d" * 40)
    assert bench.main(["--stage", "reads", "--repeats", str(out)]) == 2
    said = capsys.readouterr().err
    assert "exists" in said and "itself" in said and "another commit" in said
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "evidence.indexes-again.json",
        "evidence.json",
    ]


@pytest.mark.usefixtures("ready")
@pytest.mark.parametrize(
    "arguments",
    [
        ["--repeats", "one.json"],
        ["--stage", "reads", "--stage", "rates", "--repeats", "one.json"],
        ["--stage", "reads", "--repeats", "one.json", "--out", "two.json"],
        ["--stage", "reads", "--repeats", "one.json", "--smoke", "200"],
        ["--stage", "other", "--out", "two.json"],
    ],
)
def test_a_repeat_is_of_one_stage_and_names_its_own_file(arguments: list[str]) -> None:
    with pytest.raises(SystemExit):
        bench.main(arguments)


# -- the benchmark's waiting decisions ---------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_URL, reason="the benchmark's own databases, on Postgres")
def test_waiting_decisions_are_recorded_on_a_copy_and_counted_in_both_indexes(
    tmp_path: Path, templates: bench.Templates
) -> None:
    """The command itself, on the smallest grid. It fails of its own where an index does not hold
    as many entries as decisions wait, or where fewer wait than were answered."""
    from tests.test_bench_chain import bench as chain

    small = (
        "import sys; sys.path.insert(0, 'scripts'); import bench_chain as bench; "
        "bench.PROCESSES = (1,); bench.callers_of = lambda *_: (2,); "
        "raise SystemExit(bench.main())"
    )
    with chain._database(POSTGRES_URL) as name:
        seed = chain._with_database(POSTGRES_URL, name)
        filled = bench.fill(seed, "six", templates, 240, BASE)
        for indexed in (False, True):
            out = tmp_path / f"{indexed}.json"
            ran = subprocess.run(
                [
                    sys.executable, "-c", small, "--database-url", POSTGRES_URL, "--pooler-url", "",
                    "--delays", "0", "--seconds", "0.3", "--waiting", "--template", name,
                    "--json", str(out), *(["--queue-indexes"] if indexed else []),
                ],
                cwd=ROOT,
                env=measured(
                    {k: os.environ[k] for k in ("HOME", "PATH")} | {"TMPDIR": str(tmp_path)}
                ),
                capture_output=True,
                text=True,
            )  # fmt: skip
            assert ran.returncode == 0, ran.stdout + ran.stderr
            made = json.loads(out.read_bytes())
            assert made["waiting"] is True and made["queue_indexes"] is indexed
            (row,) = made["rows"]
            pending = filled["pending"] + row["metered"]
            assert row["metered"] > 2
            entries = {OWNER: pending, AGENT: pending} if indexed else {}
            assert row["queue"] == {"pending": pending, **entries}
        assert len(rows(seed, "SELECT id FROM decisions")) == filled["decisions"]  # only copied


@pytest.mark.parametrize(
    "arguments",
    [
        ["--waiting", "--check", "tests/baselines/bench_chain.json"],
        ["--waiting", "--keyed"],
        ["--waiting", "--sqlite"],
        ["--template", "seed", "--sqlite"],
        ["--template", 'seed"; DROP DATABASE x'],
    ],
)
def test_waiting_decisions_are_held_to_no_baseline_and_only_on_postgres(
    arguments: list[str],
) -> None:
    from tests.test_bench_chain import bench as chain

    with pytest.raises(SystemExit) as refused:
        chain.main(["--database-url", "postgresql://postgres@127.0.0.1:1/x", *arguments])
    assert refused.value.code == 2
