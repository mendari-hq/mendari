# SPDX-License-Identifier: Apache-2.0
"""The tools of batch 0 of `mendari-engine/6` (notes/plans/e6-engine-6.md): the rows they write,
what they compare, what they refuse and how a figure is held to its limit. Nothing here times
anything: the figures are taken by one command on a quiet machine."""

from __future__ import annotations

import copy
import json
import re
import subprocess
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import replay, replay_wire
from mendari.core.canonical import canonical
from tests.conftest import POSTGRES_URL, ROOT, postgres_target
from tests.support import engine_six_bench as bench
from tests.support import stored_contracts, writer_pin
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


def report() -> dict[str, Any]:
    """A run in which every figure is well inside its limit."""
    reads = {
        name: _arms("five", "six", extra_bytes_per_record=0 if name == "stats" else 2107.0)
        for name in bench.READS
    }
    reads["stats"]["extra_bytes"] = 0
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
        "rates": [
            {"figure": "direct, 0 ms, 1 proc, 8", "fall": 0.01, "allowed": 0.05},
            {"figure": "direct, 1 ms, 1 proc, 1", "fall": 0.30, "allowed": None},
        ],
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
        ("rates.0.fall", 0.051, "rates direct, 0 ms, 1 proc, 8"),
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
        "fall": pytest.approx(0.15), "allowed": pytest.approx(0.2),
    }  # fmt: skip
    assert judged["direct, 0 ms, 1 proc, 28"]["allowed"] == 0.05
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
    monkeypatch.setattr(bench, "_stages", lambda *_: iter([("capture", report()["capture"])]))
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
