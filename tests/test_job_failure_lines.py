# SPDX-License-Identifier: Apache-2.0
"""A job that fails for good keeps none of its cases' ledger lines, and one that can still go on
keeps them all (`JobStore._fail`).

The lines hold each decided case's answers and its subgroup values in clear. A finished job moves
them to its report. A failed one has no reader for them: the write that ends it empties them, or
nothing does. Here is each reader of the row that could have missed them: the same request sent
again after its answer was lost, the report's step that another call failed meanwhile, a lease
taken over, two processes at once, and what a person is shown."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from mendari.core import failpoints
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.server.security_log import InternalError
from tests.conftest import INPUT_HASH_KEY, PHI_KEY, member, postgres_target
from tests.test_idempotency import pooled_database
from tests.test_job_advance_recovery import interrupt_at, prepare
from tests.test_job_advance_replay import advance, busy, job, keys, reports, same, stored
from tests.test_job_held import held_by_another_call
from tests.test_job_steps import Counted
from tests.test_record_write import cut
from tests.test_store_jobs import _author
from tests.test_store_uploads import ORG_A, Store, store_world
from tests.test_store_uploads import world as world
from tests.test_usage_counted_once import slow_commit

ROOT = Path(__file__).resolve().parents[1]
WHY = "synthetic job error"


def _partly(world: Store, monkeypatch: pytest.MonkeyPatch, n: int = 3, kept: int = 1) -> str:
    """A job of `n` cases with the lines of `kept` on its row."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)  # a case a slice
    ident = job(world, n)
    for done in range(1, kept + 1):
        assert advance(world, ident, f"slice-{done}").json()["done"] == done
    assert len(json.loads(stored(world, ident)["lines"])) == kept
    return ident


def _waiting_for_its_report(world: Store, monkeypatch: pytest.MonkeyPatch) -> str:
    """A job with both cases kept, whose last call met a busy store at the report. Its key
    (`KEY`) is left at the report's step."""
    ident = job(world)
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_finish", busy)
        assert advance(world, ident).status_code == 503
    row = stored(world, ident)
    assert (row["state"], row["done"]) == ("running", 2) and len(json.loads(row["lines"])) == 2
    assert "report" in keys(world)[0]["ids"].split()
    return ident


def _emptied(world: Store, ident: str, done: int) -> dict[str, Any]:
    """The failed row: no line, and all that says what the job was and how far it came."""
    row = stored(world, ident)
    assert (row["state"], row["done"], row["lines"]) == ("failed", done, "[]")
    assert row["error"] and row["finished_at"] and row["report_id"] is None
    assert row["claim"] is None and row["claimed_until"] is None
    assert reports(world) == 0 and world.db.verify(notes=True)["ok"]
    return row


def test_the_write_that_fails_a_job_empties_its_lines(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = _partly(world, monkeypatch)
    before = stored(world, ident)
    earlier = advance(world, ident, "slice-1").json()  # an earlier step's answer, read again
    prepare("fail", monkeypatch)
    failed = advance(world, ident, None)
    assert failed.status_code == 200 and failed.json()["error"] == WHY
    row = _emptied(world, ident, 1)
    changed = {name for name in row if row[name] != before[name]}
    assert changed == {"state", "error", "finished_at", "lines"}
    # What every reader is shown: the same as the call that failed it, with no line anywhere.
    who = _author(world)
    read = world.client.get(f"/api/store/jobs/{ident}", headers=who).json()
    listed = world.client.get("/api/store/jobs", headers=who).json()
    assert read in listed and "lines" not in read
    assert (read["state"], read["done"], read["total"], read["error"]) == ("failed", 1, 3, WHY)
    assert advance(world, ident, None).json() == failed.json()
    assert advance(world, ident, "slice-1").json() == earlier  # the step as it was, not the end


@pytest.mark.parametrize("fault", ["missing", "after"])
def test_a_failure_whose_answer_was_lost_is_answered_again_without_the_lines(
    world: Store, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    ident = _partly(world, monkeypatch)
    prepare("fail", monkeypatch)
    interrupted = interrupt_at(monkeypatch, world, "fail", fault)
    first = advance(world, ident)
    assert interrupted == ["fail"] and first.json()["state"] == "failed", first.text
    row = _emptied(world, ident, 1)
    same(first, advance(world, ident))
    assert stored(world, ident) == row


def test_a_failure_that_was_not_written_keeps_the_lines(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = _partly(world, monkeypatch)
    before = stored(world, ident)
    with monkeypatch.context() as patch:
        prepare("fail", patch)
        interrupted = interrupt_at(patch, world, "fail", "before")
        assert advance(world, ident).status_code == 503 and interrupted == ["fail"]
    assert stored(world, ident) == before  # whole again, its claim given back
    for done in (2, 3):
        assert advance(world, ident, f"on-{done}").json()["done"] == done
    assert reports(world) == 1


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("step", ["slice", "report"])
@pytest.mark.parametrize("key", ["the-failure", None])
def test_postgres_a_commit_with_no_answer_ends_the_job_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, step: str, key: str | None
) -> None:
    """The server's connection is cut after the database kept the failure and before it said so."""
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        if step == "slice":
            ident, done = _partly(site, monkeypatch), 1
        else:
            ident, done = _waiting_for_its_report(site, monkeypatch), 2
        prepare("fail", monkeypatch)
        lost: list[int] = []
        lose = cut(completed=True, url=url, pids=lost)

        def after_submit(name: str, context: Mapping[str, Any]) -> None:
            sql = context["session"].last_sql
            if not lost and "store_jobs" in sql and "error" in sql:
                lose(name, context)

        with failpoints.install({"db.commit.sent": after_submit}):
            first = advance(site, ident, key)
        assert len(lost) == 1
        row = _emptied(site, ident, done)
        if key is not None:
            assert first.json()["state"] == "failed", first.text
            same(first, advance(site, ident, key))
        else:
            assert first.status_code in (200, 503), first.text
            assert advance(site, ident, None).json()["error"] == WHY
        assert stored(site, ident) == row


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("key", ["the-failure", None])
def test_postgres_a_commit_cut_while_it_runs_keeps_the_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, key: str | None
) -> None:
    """The server's connection is cut while the database still commits the failure. The look-up
    ends that backend and finds nothing kept: the job goes on with each of its lines."""
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        ident = _partly(site, monkeypatch)
        before = stored(site, ident)
        cuts = 0
        with slow_commit(url, "store_jobs") as pids, monkeypatch.context() as patch:
            prepare("fail", patch)
            lose = cut(completed=False, url=url, pids=pids)

            def after_submit(name: str, context: Mapping[str, Any]) -> None:
                nonlocal cuts
                sql = context["session"].last_sql
                if not cuts and "store_jobs" in sql and "error" in sql:
                    cuts += 1
                    lose(name, context)

            with failpoints.install({"db.commit.sent": after_submit}):
                first = advance(site, ident, key)
        assert cuts == 1 and first.status_code == 503, first.text
        assert stored(site, ident) == before  # whole again, its claim given back
        for done in (2, 3):
            assert advance(site, ident, f"on-{done}").json()["done"] == done
        assert reports(site) == 1 and site.db.verify(notes=True)["ok"]


def test_a_report_step_sent_again_answers_the_failure_another_call_wrote(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key is bound to the row with its lines, which the failure emptied. Its answer is the
    job's end, as it is when the other call wrote the report."""
    ident = _waiting_for_its_report(world, monkeypatch)
    colleague = member(world.db, org=ORG_A, roles=["agent_author"], sub="another")
    prepare("fail", monkeypatch)
    other = advance(world, ident, "other-key", who=colleague)
    assert other.status_code == 200 and other.json()["state"] == "failed"
    _emptied(world, ident, 2)
    recovered = advance(world, ident)
    assert recovered.status_code == 200 and recovered.json() == other.json(), recovered.text
    same(recovered, advance(world, ident))
    same(other, advance(world, ident, "other-key", who=colleague))


@pytest.mark.parametrize("change", ["done=1", "total=3", "config='{\"variants\":{}} '"])
def test_a_report_step_does_not_take_another_job_s_failure_for_its_own(
    world: Store, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    ident = _waiting_for_its_report(world, monkeypatch)
    prepare("fail", monkeypatch)
    assert advance(world, ident, None).json()["state"] == "failed"
    with world.db._db.session(exclusive=False) as db:
        db.all(f"UPDATE store_jobs SET {change} WHERE id=?", (ident,))
    refused = advance(world, ident)
    assert refused.status_code in (409, 410) and "retry-after" not in refused.headers


@pytest.mark.parametrize("changed", [False, True])
def test_a_job_an_earlier_release_failed_is_still_held_to_its_lines(
    world: Store, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    """Where the lines are still there, the step is compared with them, as before."""
    ident = _waiting_for_its_report(world, monkeypatch)
    lines = stored(world, ident)["lines"]
    prepare("fail", monkeypatch)
    assert advance(world, ident, None).json()["state"] == "failed"
    kept = json.dumps(json.loads(lines)[:1]) if changed else lines
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET lines=? WHERE id=?", (kept, ident))
    answer = advance(world, ident)
    assert answer.status_code == (409 if changed else 200), answer.text


def test_a_call_whose_lease_was_taken_over_leaves_the_lines_to_the_next(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Counted(world, monkeypatch)
    ident = made.a_job()
    assert made.advance(ident)["done"] == 1
    held_by_another_call(world, ident)
    before = made.row(ident)
    answer = made.jobs._fail(ORG_A, ident, "a-lease-that-ran-out", WHY)
    assert answer["state"] == "running" and answer["held_s"] > 0
    assert made.row(ident) == before and len(json.loads(before["lines"])) == 1
    # The call that holds it now is the one whose failure counts.
    assert made.jobs._fail(ORG_A, ident, "another-call", WHY)["state"] == "failed"
    assert made.row(ident)["lines"] == "[]"


def test_a_job_that_can_go_on_keeps_its_lines_through_every_purge(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job nobody advances is failed by no purge but the idle job sweep, and not by that one
    before its thirtieth day (`tests/test_job_expiry.py`)."""
    ident = _partly(world, monkeypatch)
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET created_at='2000-01-01T00:00:00+00:00' WHERE id=?", (ident,))
    before = stored(world, ident)
    agents = AgentStore(world.db)
    assert world.db.purge(0, source="command")["inputs"] == 0
    agents.purge()
    agents.purge(orphans=True)
    world.db.purge_access()
    assert stored(world, ident) == before
    young = (datetime.now(UTC) - timedelta(days=29)).isoformat(timespec="milliseconds")
    _set(world, ident, created_at=young)
    before = stored(world, ident)
    agents.purge_uploads()
    assert agents.end_idle_jobs() == 0
    assert stored(world, ident) == before
    assert advance(world, ident, "two").json()["done"] == 2
    assert advance(world, ident, "three").json()["state"] == "done"


def test_the_upload_sweep_empties_the_lines_an_earlier_release_left(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed jobs alone, a batch a transaction, and the count stays the uploads'."""
    monkeypatch.setattr("mendari.core.agent_store.STALE_BATCH", 1)
    going = _partly(world, monkeypatch)
    lines = stored(world, going)["lines"]
    failed = [job(world, 3, name=f"router-{n}") for n in range(3)]
    with world.db._db.session(exclusive=False) as db:
        for ident in failed:
            db.all(
                "UPDATE store_jobs SET state='failed', error='x', finished_at='2026-01-01', "
                "done=1, lines=? WHERE id=?",
                (lines, ident),
            )
    before = {ident: stored(world, ident) for ident in [going, *failed]}
    assert AgentStore(world.db).purge_uploads() == 0
    for ident in failed:
        assert stored(world, ident) == {**before[ident], "lines": "[]"}
    assert stored(world, going) == before[going]
    assert AgentStore(world.db).purge_uploads() == 0


def _failed_by_an_earlier_release(world: Store, monkeypatch: pytest.MonkeyPatch, step: str) -> str:
    """A failed job with its lines still on it, `KEY` unused or left at the report's step."""
    waiting = step == "report"
    ident = (_waiting_for_its_report if waiting else _partly)(world, monkeypatch)
    lines = stored(world, ident)["lines"]
    with monkeypatch.context() as patch:
        prepare("fail", patch)
        assert advance(world, ident, None).json()["state"] == "failed"
    _set(world, ident, lines=lines)
    return ident


def _set(world: Store, ident: str, **values: str) -> None:
    with world.db._db.session(exclusive=False) as db:
        for name, value in values.items():
            db.all(f"UPDATE store_jobs SET {name}=? WHERE id=?", (value, ident))


@pytest.mark.parametrize("step", ["slice", "report"])
@pytest.mark.parametrize("window", ["before the call reads it", "before it settles the key"])
@pytest.mark.parametrize("change", [None, "error"])
def test_the_sweep_during_an_advance_does_not_refuse_the_job_s_end(
    world: Store, monkeypatch: pytest.MonkeyPatch, step: str, window: str, change: str | None
) -> None:
    """The sweep is the one write a failed job's row still takes, and it changes nothing an
    answer says. Any other change met in the same places is refused as before."""
    ident = _failed_by_an_earlier_release(world, monkeypatch, step)
    swept: list[str] = []

    def sweep() -> None:
        if not swept:
            swept.append(window)
            AgentStore(world.db).purge_uploads()
            assert stored(world, ident)["lines"] == "[]"
            if change is not None:
                _set(world, ident, **{change: "another reason"})

    run, verify = JobStore.advance, JobStore._verified_job

    def advanced(self: JobStore, *args: Any, **kw: Any) -> Any:
        sweep()
        return run(self, *args, **kw)

    def verified(self: JobStore, *args: Any, **kw: Any) -> Any:
        found = verify(self, *args, **kw)
        sweep()
        return found

    with monkeypatch.context() as patch:
        if window.startswith("before the call"):
            patch.setattr(JobStore, "advance", advanced)
        else:
            patch.setattr(JobStore, "_verified_job", verified)
        first = advance(world, ident)
    assert swept == [window]
    # A report's step is bound to the job as it ran: it learns the end, and its reason, here.
    learns = step == "report" and window.startswith("before the call")
    if change is not None and not learns:
        assert first.status_code == 409, first.text
        return
    assert first.status_code == 200, first.text
    assert first.json()["state"] == "failed"
    same(first, advance(world, ident))


def test_a_key_left_by_a_crash_on_a_failed_job_survives_the_sweep(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process died after it reserved the key and before it settled it. The sweep runs, and
    the key sent again once its lease ran out answers the job's end."""
    ident = _failed_by_an_earlier_release(world, monkeypatch, "slice")

    def crashed(*args: Any, **kw: Any) -> None:
        raise RuntimeError("synthetic interruption before settlement")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "advance", crashed)
        with pytest.raises(InternalError, match="RuntimeError"):
            advance(world, ident)
    (left,) = [row for row in keys(world) if row["state"] == "reserved"]
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET lease_until=0 WHERE state='reserved'")
    AgentStore(world.db).purge_uploads()
    first = advance(world, ident)
    assert first.status_code == 200 and first.json()["state"] == "failed", first.text
    assert [row["state"] for row in keys(world) if row["key_hash"] == left["key_hash"]] == [
        "committed"
    ]
    same(first, advance(world, ident))


# One process: the job's agent is gone, as each finds by itself, and both write its end.
PROCESS = """
import json
import sys

sys.path.insert(0, sys.argv[1])
from mendari import AuditStore
from mendari.core import tenancy
from mendari.core.agent_store import AgentStore
from mendari.core.phi import PhiPolicy
from mendari.evals.store_jobs import JobStore

_, _, url, scratch, org, job, key, hashed = sys.argv
phi = PhiPolicy(mode="encrypt", key=bytes.fromhex(key), hash_key=bytes.fromhex(hashed))
with AuditStore(url, phi=phi) as store, tenancy.acting_for(org):
    jobs = JobStore(AgentStore(store, scratch=scratch), served=dict, decision_for=None)
    fail = jobs._fail

    def together(*args, **kw):
        print("ready", flush=True)
        sys.stdin.readline()
        return fail(*args, **kw)

    jobs._fail = together
    print(json.dumps(jobs.advance(org, job)), flush=True)
"""


def test_two_processes_that_fail_a_job_at_once_end_it_once(
    db_target: str, world: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    made = Counted(world, monkeypatch)
    ident = made.a_job()
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_finish", busy)
        while made.row(ident)["done"] < made.row(ident)["total"]:
            try:
                made.advance(ident)
            except StoreBusy:
                assert made.row(ident)["done"] == made.row(ident)["total"]
    total = made.row(ident)["total"]
    assert len(json.loads(made.row(ident)["lines"])) == total
    assert world.client.delete(
        f"/api/store/versions/{made.digest}", headers=_author(world)
    ).is_success
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", PROCESS, str(ROOT / "src"), db_target, str(tmp_path / name),
             ORG_A, ident, PHI_KEY.hex(), INPUT_HASH_KEY.hex()],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        for name in ("one", "two")
    ]  # fmt: skip
    for process in processes:
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
    for process in processes:  # both found the agent gone: now both write
        assert process.stdin is not None
        process.stdin.write("go\n")
        process.stdin.flush()
    one, two = (json.loads(process.communicate(timeout=60)[0]) for process in processes)
    assert one == two and one["state"] == "failed" and "withdrawn" in one["error"]
    assert all(process.returncode == 0 for process in processes)
    _emptied(world, ident, total)
    assert made.advance(ident) == one


def test_only_the_failing_write_empties_the_lines(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paid pause, a lost lease and a busy store leave a job that can go on: each line stays."""
    ident = _partly(world, monkeypatch)
    lines = stored(world, ident)["lines"]
    with monkeypatch.context() as patch:
        prepare("release", patch)
        paused = advance(world, ident, "pause")
        assert paused.status_code == 503 and paused.json()["paid_again"]
    row = stored(world, ident)
    assert row["state"] == "running" and row["lines"] == lines
    assert row["claim"].startswith("paused:") and claimed() is None
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", busy)
        assert advance(world, ident, "busy", pay=True).status_code == 503
    assert stored(world, ident)["lines"] == lines
    with monkeypatch.context() as patch:

        def gone(*args: Any, **kw: Any) -> None:
            raise StoreError(WHY, 409)

        patch.setattr(JobStore, "_agent", gone)
        assert advance(world, ident, "gone", pay=True).json()["state"] == "failed"
    _emptied(world, ident, 1)
