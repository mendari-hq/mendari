# SPDX-License-Identifier: Apache-2.0
"""A job's slice that another call holds (ADR-0029, point 4; re-check 6, R6-1).

A job advances a slice at a time, and a slice is one call's: claimed for the slice's own time
(`SLICE_REQUEST_S`, which no wait of the slice outlasts: `tests/test_job_claim.py`), given back
when the call ends. A second call that asks for the job meanwhile (the same job advanced from
two places, or the call whose answer never came while its slice still runs on the server) is
answered at once with the job as it is. It was
answered with nothing else, so a caller's loop sent its next advance at once, and the next: the
console spent a person's whole allowance of the agent store's writes in under a second, on a
slice that would have ended by itself, and with the limit off it gave the job up after 2,000
advances and started another, which paid for every case again.

So the call that took no step says why, and when to ask again:

- `JobStore.advance` answers how long the other call's claim still runs (`held_s`), wherever it
  leaves the job to another call: at its first look, when its own slice outlived its claim, and
  when it would have failed a job whose slice is another's now; and in the last two, what it
  did itself (`lost`: the cases it decided and could not keep), never "did nothing" (re-check
  7, n1).
- The route answers `held`, `held_s` (that claim's end, in whole seconds rounded up: a claim is
  never renewed, so the slice is free by then at the latest) and `retry_after` beside the job's
  progress, with the words for a person (`detail`). The seconds to wait are the time the
  `store` rate limit takes to give one write back: 15 s at its default (240 an hour, 60 at
  once), more where a deployment sets it lower, never less. A caller that waits what it is told
  then has one write's worth of its allowance in use at any moment, the advance it just sent,
  however long the slice is held: for the longest a call can hold one (`SLICE_REQUEST_S`) and
  beyond.

Each runs on SQLite and Postgres (`db_target`). The console's side is in
`tests/browser/test_agent_store.py`."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from mendari.core import tenancy
from mendari.core.agent_store import StoreError
from mendari.evals import store_jobs
from mendari.evals.store_jobs import SLICE_REQUEST_S, JobStore
from mendari.server import limits
from mendari.server.limits import DEFAULT_RATES
from mendari.server.store_routes import HELD_RETRY_S
from tests.test_job_steps import CASES, Counted
from tests.test_store_jobs import _author, _copy, _job, _run
from tests.test_store_uploads import ORG_A, Store, store_world

# The longest one call can hold a job's slice: its claim, which covers the slice's own time and
# is never renewed (a slice killed leaves that much to run out).
LONGEST_HELD_S = SLICE_REQUEST_S


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


@pytest.fixture
def limited_world(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Store]:
    """The same, with the rate limits as a deployment with sign-in has them by default."""
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on")
    yield from store_world(db_target, tmp_path, monkeypatch)


def held_by_another_call(world: Store, job_id: str, seconds: float = SLICE_REQUEST_S) -> None:
    """The job's slice, claimed as a call under way claims it (`JobStore.advance`): its claim
    on the job's row, ending `seconds` from now."""
    until = (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()
    with world.db._db.session(exclusive=True) as db:
        db.all(
            "UPDATE store_jobs SET state = 'running', claim = 'another-call', claimed_until = ? "
            "WHERE id = ?",
            (until, job_id),
        )


def given_back(world: Store, job_id: str) -> None:
    """That call's slice has ended: its claim is given back."""
    with world.db._db.session(exclusive=True) as db:
        db.all("UPDATE store_jobs SET claim = NULL, claimed_until = NULL WHERE id = ?", (job_id,))


# -- the job store ---------------------------------------------------------------------------------


def test_a_call_that_finds_the_slice_held_does_nothing_and_says_how_long_the_claim_runs(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    held_by_another_call(world, job_id, 90)
    built = made.built
    shown = made.advance(job_id)
    assert (shown["state"], shown["done"]) == ("running", 0) and made.built == built  # nothing done
    assert 80 < shown["held_s"] <= 90  # the other call's claim, as it runs now
    assert "held_s" not in made.jobs.job(ORG_A, job_id)  # said by the call, not kept with the job
    given_back(world, job_id)
    went_on = made.advance(job_id)
    assert went_on["done"] == 1 and "held_s" not in went_on  # the slice was free: a step taken


def test_a_slice_that_outlived_its_claim_says_the_call_that_has_it_now_holds_it(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that ran past its claim finds, as it saves its cases, that another call took the
    slice: nothing of its own is kept, and it answers the job as it is, with how many cases it
    decided and could not keep (`lost`: it did not do nothing, re-check 7, n1). Advanced again
    at once, the job is that other call's: the answer says so too."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    slice_ = JobStore._slice

    def outlived(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        part = slice_(self, *args, **kwargs)
        held_by_another_call(world, job_id, 100)  # while it decided, its claim ran out
        return part

    monkeypatch.setattr(JobStore, "_slice", outlived)
    shown = made.advance(job_id)
    assert (shown["state"], shown["done"]) == ("running", 0)  # its cases were the other call's
    assert 90 < shown["held_s"] <= 100 and shown["lost"] == 1


def test_a_slice_that_outlived_its_claim_names_no_wait_once_the_other_call_has_ended(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other call took the slice and has ended it by now, its cases kept and its claim
    given back: the job is free, so nothing is said to wait for, and the next advance takes
    the next slice at once."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    slice_ = JobStore._slice

    def outlived(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        part = slice_(self, *args, **kwargs)
        with world.db._db.session(exclusive=True) as db:  # another call's slice, begun and ended
            db.all(
                "UPDATE store_jobs SET claim = NULL, claimed_until = NULL WHERE id = ?", (job_id,)
            )
        return part

    monkeypatch.setattr(JobStore, "_slice", outlived)
    shown = made.advance(job_id)
    assert (shown["state"], shown["done"]) == ("running", 0) and "held_s" not in shown
    assert shown["lost"] == 1  # it decided a case, and the other call's slice has it now


def test_a_job_another_call_holds_is_not_failed_from_a_slice_that_lost_it_and_says_so(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that finds its job's dataset changed fails the job, unless the slice is another
    call's by then: the job is left to that call, and the answer says it holds the slice, and
    that this call decided no case (`lost` 0: it took the slice, re-check 7, n1)."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()

    def changed(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        held_by_another_call(world, job_id, 100)
        raise StoreError("the job's dataset changed since it was created")

    monkeypatch.setattr(JobStore, "_slice", changed)
    shown = made.advance(job_id)
    assert (shown["state"], shown["error"]) == ("running", None)
    assert 90 < shown["held_s"] <= 100 and shown["lost"] == 0


def test_the_instant_that_found_the_slice_held_is_the_one_its_answer_counts_from(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call decides that the slice is held at one instant, and says how long the claim runs
    from that same instant: read again a moment later, a claim that ended in between would
    leave the call saying nothing, having taken no step. The clock moves ten seconds between
    two reads here, and the claim ends five seconds after the first."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    began = datetime.now(UTC)
    held_by_another_call(world, job_id, 5 + (datetime.now(UTC) - began).total_seconds())
    reads: list[int] = []

    class Moving(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            reads.append(1)
            return began + timedelta(seconds=10 * (len(reads) - 1))

    monkeypatch.setattr(store_jobs.engine_clock, "utc_now", lambda: Moving.now(UTC))
    shown = made.advance(job_id)
    assert (shown["state"], shown["done"]) == ("running", 0)
    assert 4 < shown["held_s"] <= 6 and len(reads) == 1  # one look at the clock, and one answer


def test_a_job_that_has_ended_or_a_claim_that_has_run_out_is_never_said_to_be_held(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`held_s` says another call holds the slice now. A claim whose time has run out holds
    nothing (the next call takes the slice), and a job that has ended has no slice to hold,
    whatever its row still carries."""
    made = Counted(world, monkeypatch)
    running = made.a_job()
    assert made.advance(running)["done"] == 1
    held_by_another_call(world, running, -30)  # another call's claim, run out: nobody gave it back
    with tenancy.acting_for(ORG_A):
        left = made.jobs._fail(ORG_A, running, "a-slice-that-lost-it", "its dataset changed")
    assert (left["state"], left["done"]) == ("running", 1) and "held_s" not in left
    done = made.to_its_end(made.a_job())
    assert done["state"] == "done"
    until = (datetime.now(UTC) + timedelta(seconds=90)).isoformat()
    with world.db._db.session(exclusive=True) as db:  # a row no build writes: ended, and claimed
        db.all(
            "UPDATE store_jobs SET claim = 'left-behind', claimed_until = ? WHERE id = ?",
            (until, done["id"]),
        )
    with tenancy.acting_for(ORG_A):
        ended = made.jobs._fail(ORG_A, str(done["id"]), "a-slice-that-lost-it", "its agent is gone")
    assert ended["state"] == "done" and "held_s" not in ended


def test_a_last_slice_that_outlived_its_claim_writes_no_report_of_cases_it_did_not_keep(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that outlived its claim kept none of its cases: its call ends there, whatever
    it decided. Were it the job's last slice and its cases counted as kept, the call would go
    on to the report's step and write a report of the cases the job holds, one short."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    assert made.advance(job_id)["done"] == 1
    reports = made.reports()
    slice_ = JobStore._slice

    def outlived(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        part = slice_(self, *args, **kwargs)
        held_by_another_call(world, job_id, 100)  # while it decided, its claim ran out
        return part

    monkeypatch.setattr(JobStore, "_slice", outlived)
    shown = made.advance(job_id)  # the job's last case, decided and not kept
    assert (shown["state"], shown["done"], shown["report_id"]) == ("running", 1, None)
    assert shown["held_s"] > 0 and made.reports() == reports
    assert made.row(job_id)["state"] == "running"


# -- the route -------------------------------------------------------------------------------------


def test_the_route_answers_a_held_slice_with_the_seconds_to_wait_beside_the_progress(
    world: Store,
) -> None:
    """Through the route: `200` with the job's progress, `held`, `held_s` (the other call's
    claim's end, in whole seconds rounded up: never renewed, so the slice is free by then, and a
    caller waits no longer), `retry_after` and the words for a person. The job itself holds none
    of them: they are that call's answer."""
    job = _job(world, version=_copy(world), dataset={"name": "examples"})
    advance = f"/api/store/jobs/{job['id']}/advance"
    held_by_another_call(world, job["id"], 118)
    answer = world.client.post(advance, headers=_author(world))
    assert answer.status_code == 200, answer.text
    shown = answer.json()
    assert (shown["state"], shown["done"], shown["total"]) == ("running", 0, 12)
    assert shown["held"] is True and shown["retry_after"] == HELD_RETRY_S == 15
    assert 100 <= shown["held_s"] <= 118  # that claim, as it runs now: rounded up
    said = re.fullmatch(
        "Another call holds this job's slice, so this one did nothing: it is running the slice "
        r"now, or ended without giving it back, and its claim ends in (\d+) s at the latest\. "
        r"The job keeps the 0 of 12 cases it has decided\. Advance it again in 15 s: it goes on "
        r"once the slice is free\.",
        shown["detail"],
    )
    assert said is not None, shown["detail"]
    assert int(said[1]) == shown["held_s"]  # the words and the number say the same end
    read = world.client.get(advance.removesuffix("/advance"), headers=_author(world)).json()
    assert not {"held", "held_s", "retry_after", "detail"} & set(read)  # said by the call alone
    given_back(world, job["id"])
    done = _run(world, job["id"])
    said_by_a_call = {"held", "held_s", "retry_after", "detail", "lost"}
    assert done["state"] == "done" and not said_by_a_call & set(done)


def test_the_wait_is_the_time_the_store_s_rate_limit_takes_to_give_one_write_back() -> None:
    """The number, and why: at its default the `store` limit admits 240 writes an hour, one
    every 15 s, 60 at once. A caller that asks again every 15 s spends what the limit gives
    back meanwhile; one that asks sooner spends its allowance on a slice it cannot have."""
    rate = DEFAULT_RATES["store"]
    assert (rate.count, rate.seconds, rate.burst) == (240, 3600, 60)
    assert HELD_RETRY_S * 1000 == rate.interval_ms == 15_000
    # The longest a call can hold a slice is waited out in twenty such waits.
    assert -(-LONGEST_HELD_S // HELD_RETRY_S) == 20


@pytest.mark.parametrize(
    "setting, seconds",
    [("on,store=60/h", 60), ("on,store=100/h:10", 36), ("on,store=6000/h", 15), ("log", 15)],
    ids=["a-lower-limit", "a-lower-limit-rounded-up", "a-higher-limit", "log-mode"],
)
def test_a_deployment_s_own_store_limit_sets_the_wait_and_never_under_the_default_s(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str, seconds: int
) -> None:
    """A deployment that admits fewer of the agent store's writes an hour is told its own
    interval, so a caller that waits what it is told is within that limit too. One that admits
    more is told the default's 15 s all the same: each advance takes the chain's lock for its
    first look, and a held slice is not asked for more often because a limit is raised."""
    monkeypatch.setenv("MENDARI_RATE_LIMITS", setting)
    for world in store_world(db_target, tmp_path, monkeypatch):
        job = _job(world, version=_copy(world), dataset={"name": "examples"})
        held_by_another_call(world, job["id"])
        answer = world.client.post(f"/api/store/jobs/{job['id']}/advance", headers=_author(world))
        assert answer.status_code == 200, answer.text
        assert answer.json()["retry_after"] == seconds
        assert f"Advance it again in {seconds} s" in answer.json()["detail"]


def in_use(world: Store, now_ms: int) -> float:
    """How many of the agent store's writes the author's bucket has in use at `now_ms`, as the
    limiter counts them (GCRA: how far ahead of now the bucket runs, in requests)."""
    with world.db._db.session(exclusive=False) as db:
        rows = db.all("SELECT tat FROM rate_limits WHERE bucket LIKE ?", ("store|%",))
    assert len(rows) == 1, "one person's bucket"
    return max(0, int(rows[0]["tat"]) - now_ms) / DEFAULT_RATES["store"].interval_ms


def test_a_caller_that_waits_what_it_is_told_spends_none_of_its_allowance_on_a_held_slice(
    limited_world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rate limit on, at its default, and a slice held for the longest a call can hold one
    (`SLICE_REQUEST_S`). The caller advances the job, is told the slice is held, waits the
    seconds it is told and asks again, as the console does. No advance is refused, and after
    each the caller's bucket has one write in use: the advance it just sent, which the limit has
    given back by the time it sends the next. When the slice is free the job goes on, and the caller
    still has its whole allowance: 60 writes at once, less those it sends."""
    world = limited_world
    now = [int(time.time() * 1000)]  # the limiter's clock, moved by the waits a caller makes
    monkeypatch.setattr(limits, "_now_ms", lambda: now[0])
    author = _author(world)
    job = _job(world, version=_copy(world), dataset={"name": "examples"})
    advance = f"/api/store/jobs/{job['id']}/advance"
    now[0] += 3_600_000  # an hour on: whatever making the job spent has been given back
    held_by_another_call(world, job["id"], 86_400)  # held for as long as this test says
    sent, waited_s = 0, 0
    while waited_s < LONGEST_HELD_S:
        answer = world.client.post(advance, headers=author)
        sent += 1
        assert answer.status_code == 200, (sent, answer.text)  # never the limiter's 429
        shown = answer.json()
        assert shown["held"] is True and shown["done"] == 0
        assert in_use(world, now[0]) == 1, f"advance {sent}, {waited_s} s into the wait"
        now[0] += shown["retry_after"] * 1000  # it waits what it is told
        waited_s += shown["retry_after"]
    assert sent == 20 and waited_s == 300  # twenty waits of 15 s outlast the longest claim
    assert in_use(world, now[0]) == 0  # the wait gave back the write each advance took
    given_back(world, job["id"])
    went_on = world.client.post(advance, headers=author)
    assert went_on.status_code == 200 and went_on.json()["state"] == "done", went_on.text
    # Its allowance is whole: 59 more writes at once, and the next is the limiter's to refuse.
    burst = DEFAULT_RATES["store"].burst
    more = [world.client.post(advance, headers=author).status_code for _ in range(burst)]
    assert more == [200] * (burst - 1) + [429]


def test_asking_again_at_once_spends_the_allowance_where_waiting_does_not(
    limited_world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cost the wait is for, shown: a caller that does not wait is answered at once each
    time, and its sixty-first advance is refused by the limiter, as every write of the agent
    store it then makes."""
    world = limited_world
    now = [int(time.time() * 1000)]
    monkeypatch.setattr(limits, "_now_ms", lambda: now[0])
    author = _author(world)
    job = _job(world, version=_copy(world), dataset={"name": "examples"})
    advance = f"/api/store/jobs/{job['id']}/advance"
    now[0] += 3_600_000
    held_by_another_call(world, job["id"], 86_400)
    burst = DEFAULT_RATES["store"].burst
    answers = [world.client.post(advance, headers=author) for _ in range(burst + 1)]
    assert [answer.status_code for answer in answers] == [200] * burst + [429]
    assert all(answer.json()["retry_after"] == HELD_RETRY_S for answer in answers[:burst])
    assert in_use(world, now[0]) == burst


def test_a_job_s_slice_is_a_case_at_least_so_a_call_that_takes_one_never_leaves_the_job_as_it_was(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the console's rule rests on: a call that takes the slice keeps a case at least, or
    answers in words of its own why it did not and when to advance again: a refusal; another
    call that took the slice from it, with the cases it decided and could not keep (`lost`, n1);
    a slice that had not the time for one case (`short_s`). None of those is "did nothing",
    which a call says only where its first look found the slice held (re-check 7, n1: this
    sentence said that answer was the only one, and another call taking a live slice from it
    was one more). Here none of the others arises, and each call keeps a case."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    seen = []
    for _ in range(CASES):
        shown = made.advance(job_id)
        assert "held_s" not in shown
        seen.append((shown["state"], shown["done"]))
    assert seen == [("running", 1), ("done", 2)]
    assert store_jobs.SLICE_SECONDS == 0.0  # a case a slice, here: the least a slice decides


@pytest.mark.parametrize("claim_s", [119, 121, 149, 149.4, 150, 250])
def test_the_latest_a_held_slice_s_claim_ends_is_never_said_sooner_than_it_is(
    world: Store, claim_s: float
) -> None:
    """Re-check 7's n2 reproduction, kept: the words said the other call's claim "ends in X at
    the latest", X rounded to the nearest minute from two minutes on (149 s, 150 s: "2 min";
    250 s: "4 min"). A person who waits X and advances again finds the slice held still. Said
    now as it is, to the second, rounded up (`errors.span`; `tests/test_spans.py`), in the words
    and in `held_s` alike: a claim that ends in 149.4 s ends in 150 s at the latest, where the
    nearest second, 149 s, is sooner than it ends."""
    from tests.test_spans import read_back

    job = _job(world, version=_copy(world), dataset={"name": "examples"})
    held_by_another_call(world, job["id"], claim_s)
    answer = world.client.post(f"/api/store/jobs/{job['id']}/advance", headers=_author(world))
    assert answer.status_code == 200 and answer.json()["held"] is True, answer.text
    found = re.search(r"its claim ends in (.+?) at the latest", answer.json()["detail"])
    assert found is not None, answer.json()["detail"]
    said = read_back(found[1])
    whole = math.ceil(claim_s)  # the claim ends less than a second sooner: the call took that
    assert whole - 1 <= said <= whole, f"a claim that ends in {claim_s} s: {found[1]}"
    assert said == answer.json()["held_s"]  # the words and the number name the same end
