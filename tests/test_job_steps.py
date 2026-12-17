# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 3, for an evaluation job: "A job's step is all it writes (its claim, a
slice's cases and their usage, its report and its state): sent again, a job takes up its next
step, and nothing it kept is done twice" (re-check 5, R5-1).

`JobStore.advance` works in transactions of its own, each of which a busy store may refuse: its
claim, what a slice reads (its agent, its dataset), its cases' save, its claim given back, its
report, the read that answers. A refusal costs the call that met it and never the job: advanced
again, the job goes on from what it kept, and ends in the one report a job nothing refused
writes, each case in it once.

Held three ways:

- the case the re-check found, through the routes: the report's write refused once, after which
  every later call was a `500` (`KeyError: 'questions'`), for good;
- each step by name, with what is kept after the call that met the refusal;
- the rule itself, over every session an `advance` opens: whichever one is refused (once, twice
  running, or with every session after it until the call ends), the job reaches that report.

And two more members of the family "an `advance` with nothing to decide": a job with every case
kept goes straight to its report (no slice, no claim, no agent built to decide), and one whose
agent is gone by then is failed, saying why, never left running for good.

Each runs on SQLite and Postgres (`db_target`)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mendari.core import tenancy
from mendari.core.audit import AuditStore
from mendari.core.db import Update
from mendari.core.decision import Decision
from mendari.errors import EvaluationCut, EvaluationUnrecorded, JobPaused, StoreBusy, Unavailable
from mendari.evals import store_jobs
from mendari.evals.ledger import Ledger
from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline, upstream
from tests.test_store_jobs import _author, _copy, _dataset, _job, _ledger
from tests.test_store_uploads import ORG_A, Store, store_world

CASES = 2
# How long a slice's cases' save is tried (the deadline its decisions ran under): short, so that
# a store busy for a whole call ends the call in a moment.
SAVE_S = 0.2
LONG_AGO = "2000-01-01T00:00:00+00:00"


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


class Counted:
    """Jobs over the server's own agent store, deciding with local variants (no call, no cost),
    a case a slice, on a dataset of `CASES` cases of clinic-a's; and how often they built an
    agent to decide with (`built`)."""

    def __init__(self, world: Store, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)  # a case a slice: each step, twice
        self.world = world
        self.digest = _copy(world)
        self.dataset = str(_dataset(world, self.digest, n=CASES).json()["id"])
        self.built = 0

        def decision_for(agent: Any, variants: Any) -> Decision:
            self.built += 1
            return Decision(agent, providers=dict(variants), origin_cap=False, deadline_s=SAVE_S)

        self.jobs = JobStore(
            world.client.app.state.agent_store,  # type: ignore[attr-defined]
            served=lambda: {},
            decision_for=decision_for,
        )

    def a_job(self) -> str:
        made = self.jobs.create(
            ORG_A, by="user-1", digest=self.digest, dataset={"id": self.dataset}
        )
        return str(made["id"])

    def advance(self, job_id: str) -> dict[str, Any]:
        with tenancy.acting_for(ORG_A):
            return self.jobs.advance(ORG_A, job_id)

    def row(self, job_id: str) -> dict[str, Any]:
        """The job's own row, read on the test's connection."""
        with self.world.db._db.session(exclusive=False) as db:
            found = db.one("SELECT * FROM store_jobs WHERE id = ?", (job_id,))
        assert found is not None
        return found

    def reports(self) -> int:
        with self.world.db._db.session(exclusive=False) as db:
            return int(db.one("SELECT COUNT(*) AS n FROM eval_reports")["n"])

    def claim_runs_out(self, job_id: str) -> None:
        """Move only an active claim's end into the past on the test's own connection."""
        with self.world.db._db.session(exclusive=True) as db:
            db.all(
                "UPDATE store_jobs SET claimed_until = ? "
                "WHERE id = ? AND claimed_until IS NOT NULL",
                (LONG_AGO, job_id),
            )

    def resume_after_confirmation(self, job_id: str) -> dict[str, Any]:
        """A test author consents only after an expired claim refuses ordinary progress."""
        before = self.row(job_id)
        built = self.built
        try:
            return self.advance(job_id)
        except JobPaused as pause:
            assert pause.paid_again and "without confirmation" in str(pause)
            assert before["claimed_until"] == LONG_AGO and before["claim"].startswith("step:")
            assert self.row(job_id) == before and self.built == built
        with tenancy.acting_for(ORG_A):
            return self.jobs.advance(ORG_A, job_id, pay_again=True)

    def to_its_end(
        self,
        job_id: str,
        after: Callable[[], None] = lambda: None,
        *,
        confirm_expired: bool = False,
    ) -> dict[str, Any]:
        """The job advanced as a caller advances it, until it ends: again after a call a busy
        store refused (a `503` with a `Retry-After`), and, where a claim nobody could give back
        holds its slice, once that claim has run out. `after` runs when each call ends."""
        run = self.resume_after_confirmation if confirm_expired else self.advance
        for _ in range(20 * CASES):
            try:
                shown = run(job_id)
            except JobPaused:
                raise
            except Unavailable:
                shown = {"state": "refused"}
            finally:
                after()
            if shown["state"] in ("done", "failed"):
                return shown
            self.claim_runs_out(job_id)
        raise AssertionError("the job never ended")


def refused_once(
    monkeypatch: pytest.MonkeyPatch, owner: type, method: str, *, times: int = 1
) -> list[int]:
    """`owner.method` meets a busy store its first `times` calls (a wait for the chain's lock
    that ran out: nothing of it was done), then runs as it is. The list counts each call."""
    real = getattr(owner, method)
    calls: list[int] = []

    def busy(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) <= times:
            raise StoreBusy("lock")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, busy)
    return calls


def always_busy(*args: Any, **kwargs: Any) -> Any:
    """A step that meets a busy store each time it is tried."""
    raise StoreBusy("lock")


# -- the case the re-check found, through the routes -------------------------------------------


def test_a_job_whose_report_met_a_busy_store_is_finished_by_the_next_advance(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last cases are kept, and the report's write is refused: a `503` to send again, the
    job `running` with every case decided and no report. Sent again, as it says, the job writes
    its report: where a slice with no case left returned no header, and every later call asked
    that empty header for its questions."""
    job = _job(world, version=_copy(world), dataset={"name": "examples"})
    refused = refused_once(monkeypatch, AuditStore, "_insert_report")
    advance = f"/api/store/jobs/{job['id']}/advance"
    answer = world.client.post(advance, headers=_author(world))
    for _ in range(100):
        if answer.status_code != 200 or answer.json()["state"] != "running":
            break
        answer = world.client.post(advance, headers=_author(world))
    assert refused and answer.status_code == 503, answer.text
    assert answer.json()["error"] == "StoreBusy" and "retry-after" in answer.headers
    # In the job's own words (re-check 6, n4): this call kept cases, so "Nothing was changed",
    # which a busy store says to any request, was false of it.
    assert answer.json()["detail"] == (
        "The job keeps the 12 of 12 cases it has decided, and this call did not write its "
        "report: the database was busy. Advanced again, it writes its report, or answers the "
        "one another call wrote meanwhile."
    )
    shown = world.client.get("/api/store/jobs", headers=_author(world)).json()[0]
    assert (shown["state"], shown["done"], shown["report_id"]) == ("running", shown["total"], None)
    again = world.client.post(advance, headers=_author(world))
    assert again.status_code == 200, again.text
    assert again.json()["state"] == "done" and again.json()["report_id"]
    ledger = Ledger.loads(_ledger(world, again.json()["report_id"]))
    assert len({case["c"] for case in ledger.cases}) == len(ledger.cases) == shown["total"]
    # And once more changes nothing: the report is written once.
    once_more = world.client.post(advance, headers=_author(world))
    assert once_more.json()["report_id"] == again.json()["report_id"]
    assert world.db.verify()["ok"]


def test_a_job_whose_report_is_written_is_answered_whatever_a_later_read_would_meet(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-check 6's second case, through the routes (n4). The call that wrote the report read
    the job once more to answer, and a busy store at that read told a caller whose job was
    done, its report written, "Nothing was changed: try again in a moment". The call answers the
    job as its own write left it: the store is busy for every read of a job from the report's
    write on, and the caller has its report all the same."""
    job = _job(world, version=_copy(world), dataset={"name": "examples"})
    advance = f"/api/store/jobs/{job['id']}/advance"
    finish, read = JobStore._finish, JobStore.job
    refused: list[int] = []

    def busy(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        refused.append(1)
        raise StoreBusy("connection")

    def busy_reads_from_the_report_on(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(JobStore, "job", busy)
        return finish(self, *args, **kwargs)

    monkeypatch.setattr(JobStore, "_finish", busy_reads_from_the_report_on)
    answer = world.client.post(advance, headers=_author(world))
    for _ in range(100):
        if answer.status_code != 200 or answer.json()["state"] != "running":
            break
        answer = world.client.post(advance, headers=_author(world))
    assert answer.status_code == 200, answer.text
    done = answer.json()
    assert (done["state"], done["done"], done["total"]) == ("done", 12, 12) and done["report_id"]
    assert not refused  # no read stood between the report's write and its answer
    monkeypatch.setattr(JobStore, "job", read)
    assert world.client.get(advance.removesuffix("/advance"), headers=_author(world)).json() == done


# -- each step, by name --------------------------------------------------------------------------


def test_a_claim_a_busy_store_refused_takes_nothing_and_the_next_call_has_the_slice(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Counted(world, monkeypatch)
    wanted = _ledger(world, made.to_its_end(made.a_job())["report_id"])
    job_id = made.a_job()
    backend = made.jobs.store._db
    unchained, opened = backend.unchained, [0]

    def busy_first(*args: Any, **kwargs: Any) -> Any:
        opened[0] += 1
        if opened[0] == 1:  # the claim: the call's first unchained transaction (batch 3b)
            (reads,) = args
            assert [read.lock for read in reads] == [True]  # its row, locked
            raise StoreBusy("lock")
        return unchained(*args, **kwargs)

    monkeypatch.setattr(backend, "unchained", busy_first)
    with pytest.raises(StoreBusy):
        made.advance(job_id)
    row = made.row(job_id)
    assert (row["state"], row["done"], row["claim"]) == ("queued", 0, None)  # nothing taken
    ended = made.to_its_end(job_id)
    assert ended["state"] == "done" and _ledger(world, ended["report_id"]) == wanted


def test_a_save_of_cases_refused_once_is_tried_again_in_the_same_call(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Counted(world, monkeypatch)
    wanted = _ledger(world, made.to_its_end(made.a_job())["report_id"])
    job_id = made.a_job()
    tried = refused_once(monkeypatch, JobStore, "_keep")
    shown = made.advance(job_id)
    assert len(tried) == 2 and (shown["state"], shown["done"]) == ("running", 1)  # kept
    ended = made.to_its_end(job_id)
    assert ended["state"] == "done" and _ledger(world, ended["report_id"]) == wanted


def test_a_save_of_cases_refused_for_a_whole_call_keeps_none_and_they_are_decided_again(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Counted(world, monkeypatch)
    wanted = _ledger(world, made.to_its_end(made.a_job())["report_id"])
    job_id = made.a_job()
    keep = JobStore._keep
    monkeypatch.setattr(JobStore, "_keep", always_busy)
    with pytest.raises(EvaluationUnrecorded):
        made.advance(job_id)
    row = made.row(job_id)
    assert (row["state"], row["done"], row["claim"]) == ("running", 0, None)  # given back
    monkeypatch.setattr(JobStore, "_keep", keep)
    ended = made.to_its_end(job_id)
    assert ended["state"] == "done" and _ledger(world, ended["report_id"]) == wanted


def test_a_case_decided_again_asks_under_the_upstream_scope_it_asked_under(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job's case is scoped `eval:<job id>:<case>` (ADR-0037, section 3): decided again after
    its save was refused, it is asked under the same scope, and so sends an agent's service the
    keys it sent (its decisions' ids differ)."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    scopes: list[str | None] = []
    decide = Decision.decide

    def seen(self: Decision, *args: Any, **kwargs: Any) -> Any:
        found = upstream._SCOPE.get()
        scopes.append(None if found is None else found.name)
        return decide(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide", seen)
    keep = JobStore._keep
    monkeypatch.setattr(JobStore, "_keep", always_busy)
    with pytest.raises(EvaluationUnrecorded):
        made.advance(job_id)
    monkeypatch.setattr(JobStore, "_keep", keep)
    assert made.to_its_end(job_id)["state"] == "done"
    case = [upstream.case_scope(job_id, n) for n in range(CASES)]
    assert scopes == [case[0], *case]


def test_a_claim_that_could_not_be_given_back_holds_its_slice_until_it_runs_out(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store refuses the cases' save for the whole call and the claim's release after it:
    the claim stays, the next call finds the slice held and does nothing, and once the claim has
    run out the next call needs confirmation even for this synthetic local job."""
    made = Counted(world, monkeypatch)
    wanted = _ledger(world, made.to_its_end(made.a_job())["report_id"])
    job_id = made.a_job()
    keep, release = JobStore._keep, JobStore._release
    released: list[int] = []

    def not_released(self: JobStore, *args: Any, **kwargs: Any) -> None:
        released.append(1)  # its session refused: `_release` lets the claim expire instead

    monkeypatch.setattr(JobStore, "_keep", always_busy)
    monkeypatch.setattr(JobStore, "_release", not_released)
    with pytest.raises(EvaluationUnrecorded):
        made.advance(job_id)
    monkeypatch.setattr(JobStore, "_keep", keep)
    monkeypatch.setattr(JobStore, "_release", release)
    assert released and made.row(job_id)["claim"] is not None
    built = made.built
    held = made.advance(job_id)  # another call's slice, as far as this one can tell
    assert (held["state"], held["done"]) == ("running", 0) and made.built == built
    made.claim_runs_out(job_id)
    with pytest.raises(JobPaused, match="without confirmation"):
        made.advance(job_id)
    assert made.built == built and made.row(job_id)["done"] == 0
    ended = made.to_its_end(job_id, confirm_expired=True)
    assert ended["state"] == "done" and _ledger(world, ended["report_id"]) == wanted


def test_a_slice_whose_read_and_release_were_refused_waits_for_confirmation(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the busy store of the callers-at-once test met in CI: a slice's read of its dataset
    refused (before any call), then its claim's release refused in its own session. The claim
    was written before any call could be sent and nothing could say otherwise, so once it runs
    out the job asks for confirmation; confirmed, it ends in the report a free store writes."""
    made = Counted(world, monkeypatch)
    wanted = _ledger(world, made.to_its_end(made.a_job())["report_id"])
    job_id = made.a_job()
    backend = made.jobs.store._db
    release = JobStore._release
    released: list[int] = []

    def refused_release(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        released.append(1)
        with monkeypatch.context() as inside:  # the release's own session meets a busy store
            inside.setattr(backend, "unchained", always_busy)
            return release(self, *args, **kwargs)

    read = refused_once(monkeypatch, JobStore, "_job_dataset")
    monkeypatch.setattr(JobStore, "_release", refused_release)
    with pytest.raises(StoreBusy):
        made.advance(job_id)
    monkeypatch.setattr(JobStore, "_release", release)
    row = made.row(job_id)
    assert read == [1] and released == [1]
    assert (row["done"], row["claimed_until"] is not None) == (0, True)
    assert row["claim"].startswith("step:")
    built = made.built
    made.claim_runs_out(job_id)
    with pytest.raises(JobPaused, match="without confirmation"):
        made.advance(job_id)
    assert made.built == built and made.row(job_id)["done"] == 0
    ended = made.to_its_end(job_id, confirm_expired=True)
    assert ended["state"] == "done" and _ledger(world, ended["report_id"]) == wanted


def test_a_report_s_write_refused_once_is_written_by_the_next_call_and_once(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Counted(world, monkeypatch)
    wanted = _ledger(world, made.to_its_end(made.a_job())["report_id"])
    job_id = made.a_job()
    reports = made.reports()
    refused_once(monkeypatch, AuditStore, "_insert_report")
    assert made.advance(job_id)["done"] == 1
    with pytest.raises(StoreBusy):
        made.advance(job_id)  # its last case kept, its report refused
    row = made.row(job_id)
    assert (row["state"], row["done"], row["report_id"], row["claim"]) == ("running", 2, None, None)
    done = made.advance(job_id)
    assert done["state"] == "done" and _ledger(world, done["report_id"]) == wanted
    assert made.advance(job_id) == done and made.reports() == reports + 1


# -- the rule, over every session an `advance` opens ---------------------------------------------


class Busy:
    """A job store's database as a busy one refuses it. Every session it opens is numbered
    (`session`, `atomic`, `snapshot`), and one whose number is in `refuse`, or any from
    `stays_from` on until `calm`, is refused before it begins: `StoreBusy`, a wait for the
    chain's lock, or for a connection, that ran out, with nothing of the session done."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, backend: Any) -> None:
        self.opened = self.refused = 0
        self.refuse: set[int] = set()
        self.stays_from: int | None = None
        for name in ("session", "atomic", "snapshot"):
            monkeypatch.setattr(backend, name, self._numbered(getattr(backend, name)))

    def _numbered(self, real: Any) -> Any:
        @contextmanager
        def opened(*args: Any, **kwargs: Any) -> Iterator[Any]:
            self.opened += 1
            stays = self.stays_from is not None and self.opened >= self.stays_from
            if self.opened in self.refuse or stays:
                self.refused += 1
                raise StoreBusy("lock")
            with real(*args, **kwargs) as db:
                yield db

        return opened

    def begin(self, nth: int | None = None, running: int | None = 1) -> None:
        """From here, session `nth` is refused, and the `running - 1` after it (None: every
        session after it until `calm`, the store busy for the rest of that call)."""
        self.opened = self.refused = 0
        self.refuse, self.stays_from = set(), None
        if nth is None:
            return
        if running is None:
            self.stays_from = nth
        else:
            self.refuse = set(range(nth, nth + running))

    def calm(self) -> None:
        """A call has ended: if it is the one the store was busy for, the store answers again."""
        if self.refused:
            self.stays_from = None


@pytest.mark.parametrize(
    "running", [1, 2, None], ids=["once", "twice-running", "for-the-rest-of-the-call"]
)
def test_whichever_session_a_busy_store_refuses_the_job_reaches_its_one_report(
    world: Store, monkeypatch: pytest.MonkeyPatch, running: int | None
) -> None:
    """Every session a job's calls open, refused in turn: its claims, what its slices read, its
    cases' saves (tried again while the call lasts), its claims given back, its report's read
    and write, the reads that answer. Each time the job, advanced again as a caller does, ends
    `done`, in the report a job nothing refused writes, byte for byte, written once."""
    made = Counted(world, monkeypatch)
    busy = Busy(monkeypatch, made.jobs.store._db)
    made.to_its_end(made.a_job())  # what a process reads once (its agent) is read
    job_id = made.a_job()
    busy.begin()
    free = made.to_its_end(job_id)
    sessions, wanted = busy.opened, _ledger(world, free["report_id"])
    assert free["state"] == "done" and sessions >= 3 * CASES + 2  # claims, reads, saves, a report
    for nth in range(1, sessions + 1):
        job_id, reports = made.a_job(), made.reports()
        busy.begin(nth, running)
        ended = made.to_its_end(job_id, after=busy.calm, confirm_expired=True)
        assert busy.refused, f"session {nth} of {sessions} was never opened"
        assert ended["state"] == "done", (nth, ended)
        assert _ledger(world, ended["report_id"]) == wanted, nth  # each case in it once
        assert made.reports() == reports + 1, nth  # and written once
    busy.begin()
    assert world.db.verify()["ok"]


# -- callers at once (re-check 6, n6) --------------------------------------------------------------

CALLERS = 8
JOBS_AT_ONCE = 12


def test_callers_at_once_and_a_busy_store_still_leave_one_report_a_job(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-check 6's attack, kept (n6). The report's step holds no claim (`_report`), so several
    calls may reach it together, each having put the job's report together: what keeps them
    from each writing one is the check inside the report's own transaction (`_finish`: a job no
    longer running, or with its report named, is answered as it is). No test held that line:
    taken out, every test of a job's advance passed, and this one counted more than fifty
    reports where its twelve jobs owed twelve.

    Eight callers advance one job at once, again and again, while a busy store refuses every
    sixth session: each job still ends in one report, the report a job advanced by one caller
    on a free store writes, each case in it once."""
    made = Counted(world, monkeypatch)
    wanted = _ledger(world, made.to_its_end(made.a_job())["report_id"])
    backend = made.jobs.store._db
    opened = [0]
    count = threading.Lock()
    busy = threading.Event()

    def sometimes_busy(real: Any) -> Any:
        @contextmanager
        def session(*args: Any, **kwargs: Any) -> Iterator[Any]:
            with count:
                opened[0] += 1
                refused = busy.is_set() and opened[0] % 6 == 0
            if refused:
                raise StoreBusy("lock")
            with real(*args, **kwargs) as db:
                yield db

        return session

    for name in ("session", "atomic", "snapshot"):
        monkeypatch.setattr(backend, name, sometimes_busy(getattr(backend, name)))
    reports_before = made.reports()
    jobs = [made.a_job() for _ in range(JOBS_AT_ONCE)]
    failures: list[BaseException] = []

    def caller(job_id: str) -> None:
        try:
            with tenancy.acting_for(ORG_A):
                for _ in range(400):
                    try:
                        shown = made.jobs.advance(ORG_A, job_id)
                    except Unavailable:
                        continue
                    if shown["state"] in ("done", "failed"):
                        return
        except BaseException as error:  # reported below, on the test's own thread
            failures.append(error)

    busy.set()
    for job_id in jobs:
        threads = [threading.Thread(target=caller, args=(job_id,)) for _ in range(CALLERS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(120)
        assert not any(thread.is_alive() for thread in threads)
    busy.clear()
    assert not failures, failures
    for job_id in jobs:
        shown = made.jobs.job(ORG_A, job_id)
        if shown["state"] != "done":
            # A claim left behind by a refused release (a slice's read refused, then its claim
            # given back refused too): the claim was written before any call, so once it runs
            # out nothing says whether that slice paid, and the job waits for a person to
            # confirm (`JobPaused`) rather than risk paying twice. Confirmed, it goes on.
            made.claim_runs_out(job_id)
            shown = made.to_its_end(job_id, confirm_expired=True)
        assert shown["state"] == "done" and shown["done"] == CASES, shown
        assert _ledger(world, shown["report_id"]) == wanted
    assert made.reports() == reports_before + JOBS_AT_ONCE  # one report a job, however many call
    assert world.db.verify()["ok"]


def test_two_calls_that_reach_the_report_s_step_together_write_one_report(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same line, held without a race: two calls find every case kept and no report, each
    reads the job's row and puts the report together, and one writes it. The other meets, in
    its own transaction, a job that is done with its report named, and answers that job."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    refused_once(monkeypatch, AuditStore, "_insert_report")
    made.advance(job_id)
    with pytest.raises(StoreBusy):
        made.advance(job_id)  # every case kept, and no report: the report's step is next
    row, reports = made.row(job_id), made.reports()
    assert (row["state"], row["done"], row["report_id"]) == ("running", CASES, None)
    order = list(made.jobs._agent(ORG_A, row).manifest.questions)
    with tenancy.acting_for(ORG_A):
        first = made.jobs._finish(ORG_A, row, order)
        second = made.jobs._finish(ORG_A, row, order)  # the row as it read it before the first
    assert first["state"] == "done" and first["report_id"]
    assert second == first and made.reports() == reports + 1
    assert world.db.verify()["ok"]


# -- a slice the deployment cut short speaks the job's words (re-check 5, n4) ----------------------


def test_a_slice_cut_short_says_what_the_job_keeps_never_that_nothing_was_saved(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal's words belong to the road. A job's slice that the deployment cut short (a
    stop here; a quota, a full pool the same) was refused in the evaluation route's words: "The
    evaluation was cut short, so nothing of it was saved", and to "send it again". The job
    keeps every case its earlier slices decided, and advanced again it goes on from them: the
    slice says so, and what to do is to advance the job. Told to stop before its first case, it
    says it was cut short before its next case (re-check 8, R8-2: a slice cut keeps the cases it
    decided whole before, and says which case it was cut at)."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    assert made.advance(job_id)["done"] == 1
    monkeypatch.setattr(deadline, "_STOP", time.monotonic() + 30)  # told to stop
    with pytest.raises(EvaluationCut) as refused:
        made.advance(job_id)
    monkeypatch.setattr(deadline, "_STOP", None)
    assert made.row(job_id)["done"] == 1
    assert str(refused.value) == (
        "This slice of the job was cut short before its next case. What its model calls used is "
        "counted. This server was told to stop while it ran: advance the job again, and another "
        "instance takes it, or this one once it is back. The job keeps the 1 of 2 cases it has "
        "decided: advanced again, it goes on from them."
    )
    assert (refused.value.work, refused.value.reason, refused.value.status) == (
        "slice",
        "stop",
        503,
    )


def test_a_slice_a_busy_store_would_not_keep_says_what_the_job_keeps_too(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    assert made.advance(job_id)["done"] == 1
    monkeypatch.setattr(JobStore, "_keep", always_busy)
    with pytest.raises(EvaluationUnrecorded) as refused:
        made.advance(job_id)
    # Its one case decided with local variants: nothing of it was paid for, so the refusal may
    # be sent again as it is (re-check 8, R8-2).
    assert str(refused.value) == (
        "This slice of the job decided 1 case and could not keep it: the database was busy while "
        "it saved it, for as long as its time allowed. What its model calls used is counted. "
        "Nothing of it was paid for: advance the job again in a moment. The job keeps the 1 of "
        "2 cases it has decided: advanced again, it goes on from them."
    )
    assert not refused.value.paid_again


# -- a busy store met after something was kept speaks the job's words (re-check 6, n4) -------------

REPORT_NEXT = (
    "The job keeps the 2 of 2 cases it has decided, and this call did not write its report: "
    "the database was busy. Advanced again, it writes its report, or answers the one another "
    "call wrote meanwhile."
)


def busy_from(monkeypatch: pytest.MonkeyPatch, owner: type, method: str) -> list[int]:
    """`owner.method` meets a busy store each time it is called from here on. The list counts
    the calls."""
    calls: list[int] = []

    def busy(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        raise StoreBusy("lock")

    monkeypatch.setattr(owner, method, busy)
    return calls


def test_a_call_that_kept_its_last_cases_and_met_a_busy_store_at_the_report_says_so(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy store's refusal says "Nothing was changed: try again in a moment", which is any
    request's word and false of this one: the call kept the job's last case, and then its
    report's write was refused. The job road says what the job keeps and what advancing it
    again does. A call that finds every case kept and meets the same says the same, which is
    true of it too."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    refused_once(monkeypatch, AuditStore, "_insert_report", times=2)
    assert made.advance(job_id)["done"] == 1
    with pytest.raises(StoreBusy) as kept_then_busy:
        made.advance(job_id)  # its last case kept, its report refused
    assert made.row(job_id)["done"] == CASES and made.row(job_id)["report_id"] is None
    assert str(kept_then_busy.value) == REPORT_NEXT
    assert type(kept_then_busy.value) is StoreBusy and kept_then_busy.value.wait == "lock"
    with pytest.raises(StoreBusy) as nothing_to_decide:
        made.advance(job_id)  # nothing to decide: its step is the report, refused again
    assert str(nothing_to_decide.value) == REPORT_NEXT
    done = made.advance(job_id)
    assert done["state"] == "done" and done["report_id"]


@pytest.mark.parametrize("step", ["the report's read", "the agent's read", "the report's write"])
def test_whatever_of_the_report_s_step_a_busy_store_refuses_the_job_says_what_it_keeps(
    world: Store, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Each wait of the report's step, refused in the call that kept the last case: the row's
    read, the read of the job's agent, the report's write."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    assert made.advance(job_id)["done"] == 1
    if step == "the report's read":
        row = JobStore._row
        looked: list[int] = []

        def busy_at_the_report(self: JobStore, db: Any, org: str, job: str) -> Any:
            looked.append(1)
            # The report's own: the claim's and the save's look are their sessions'
            # opening reads (ADR-0038, point 5), not `_row`.
            if len(looked) == 1:
                raise StoreBusy("connection")
            return row(self, db, org, job)

        monkeypatch.setattr(JobStore, "_row", busy_at_the_report)
    elif step == "the agent's read":
        agent = JobStore._agent
        loaded: list[int] = []

        def busy_at_the_agent(self: JobStore, org: str, row: Any) -> Any:
            loaded.append(1)
            if len(loaded) == 2:  # the slice's own, then the report's
                raise StoreBusy("statement")
            return agent(self, org, row)

        monkeypatch.setattr(JobStore, "_agent", busy_at_the_agent)
    else:
        refused_once(monkeypatch, AuditStore, "_insert_report")
    with pytest.raises(StoreBusy) as refused:
        made.advance(job_id)
    assert made.row(job_id)["done"] == CASES  # this very call kept the job's last case
    assert str(refused.value) == REPORT_NEXT
    # The wait that ran out is the one the store met, as the security log says it.
    waits = {"the report's read": "connection", "the agent's read": "statement"}
    assert refused.value.wait == waits.get(step, "lock")
    monkeypatch.undo()
    assert Counted.advance(made, job_id)["state"] == "done"


def test_a_slice_s_cases_are_answered_from_their_own_save_whatever_a_later_read_would_meet(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that kept its cases answered from a read made after the save, which a busy store
    could refuse: the call then said nothing was changed, having kept cases. It answers the job
    as its own save left it, so no read stands between kept cases and their answer."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    read = busy_from(monkeypatch, JobStore, "job")
    shown = made.advance(job_id)
    assert (shown["state"], shown["done"], shown["total"]) == ("running", 1, CASES)
    assert shown["id"] == job_id and shown["report_id"] is None and not read
    monkeypatch.undo()
    assert made.jobs.job(ORG_A, job_id) == shown  # what a read of the job answers


def test_a_report_s_write_is_answered_from_itself_whatever_a_later_read_would_meet(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same for the report: the call that wrote it answered from a read made after, and a
    busy store there told a caller whose job was done, its report written, that nothing was
    changed. It answers the job as that write left it."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    assert made.advance(job_id)["done"] == 1
    read = busy_from(monkeypatch, JobStore, "job")
    done = made.advance(job_id)
    assert (done["state"], done["done"]) == ("done", CASES) and done["report_id"] and not read
    assert done["finished_at"]
    monkeypatch.undo()
    assert made.jobs.job(ORG_A, job_id) == done  # every later read answers the same


def test_a_job_that_could_not_be_ended_for_a_busy_store_says_so_and_is_ended_by_the_next_call(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every case kept, the job's agent gone before its report, and the write that ends the job
    refused: the job is not reported by the next call either, so the refusal says what that
    call does, never that it writes a report."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    refused_once(monkeypatch, AuditStore, "_insert_report")
    made.advance(job_id)
    with pytest.raises(StoreBusy):
        made.advance(job_id)
    withdrawn = world.client.delete(f"/api/store/versions/{made.digest}", headers=_author(world))
    assert withdrawn.status_code == 200, withdrawn.text
    refused_once(monkeypatch, JobStore, "_fail")
    with pytest.raises(StoreBusy) as refused:
        made.advance(job_id)
    said = str(refused.value)
    assert said.startswith(
        "The job keeps the 2 of 2 cases it has decided and cannot be reported (version sha256:"
    )
    assert said.endswith(
        " is withdrawn), and the database was too busy to end it. Advanced again, it is ended, "
        "with that reason."
    )
    assert made.row(job_id)["state"] == "running"
    failed = made.advance(job_id)
    assert failed["state"] == "failed" and "withdrawn" in failed["error"]


def test_a_slice_that_could_not_write_its_job_failed_gives_its_claim_back(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that finds its job's agent gone fails the job. Where that write meets a busy
    store, the call says what the job keeps and what advancing it again does (it is ended:
    never that it goes on), and its claim is given back, as that of any slice of which nothing
    was kept, so the next call ends the job at once. It was left on the job, which then read
    as another call's for two minutes."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    assert made.advance(job_id)["done"] == 1
    withdrawn = world.client.delete(f"/api/store/versions/{made.digest}", headers=_author(world))
    assert withdrawn.status_code == 200, withdrawn.text
    refused_once(monkeypatch, JobStore, "_fail")
    with pytest.raises(StoreBusy) as refused:
        made.advance(job_id)
    said = str(refused.value)
    assert said.startswith(
        "The job keeps the 1 of 2 cases it has decided and cannot go on (version sha256:"
    )
    assert said.endswith(
        " is withdrawn), and the database was too busy to end it. Advanced again, it is ended, "
        "with that reason."
    )
    row = made.row(job_id)
    assert (row["state"], row["done"], row["claim"]) == ("running", 1, None)
    failed = made.advance(job_id)
    assert failed["state"] == "failed" and "withdrawn" in failed["error"]
    assert "held_s" not in failed


def test_a_slice_that_could_not_read_what_it_runs_says_what_the_job_keeps(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy store met as a slice reads what it runs (its agent, its dataset): the slice is
    claimed by then, and on its first slice the job has gone from queued to running, so "nothing
    was changed" is not the job's word for it either. The call says that the slice did not run
    and what the job keeps, with the wait the store met; its claim is given back."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    agent = JobStore._agent

    def busy_once(self: JobStore, org: str, row: Any) -> Any:
        monkeypatch.setattr(JobStore, "_agent", agent)
        raise StoreBusy("statement")

    monkeypatch.setattr(JobStore, "_agent", busy_once)
    with pytest.raises(StoreBusy) as refused:
        made.advance(job_id)
    assert str(refused.value) == (
        "The database was busy, so this slice of the job did not run. The job keeps the 0 of 2 "
        "cases it has decided: advanced again, it goes on from them."
    )
    assert type(refused.value) is StoreBusy and refused.value.wait == "statement"
    row = made.row(job_id)
    assert (row["state"], row["done"], row["claim"]) == ("running", 0, None)
    assert made.advance(job_id)["done"] == 1


@pytest.mark.parametrize(
    "running", [1, 2, None], ids=["once", "twice-running", "for-the-rest-of-the-call"]
)
def test_whichever_session_is_refused_no_call_that_changed_the_job_is_told_nothing_was_changed(
    world: Store, monkeypatch: pytest.MonkeyPatch, running: int | None
) -> None:
    """The rule that holds the family (n4): every session a job's calls open is refused in
    turn (once, twice running, or with every session after it until the call ends), and
    whatever call met the refusal is told the truth of itself. "Nothing was changed" is said
    only of a call that left the job's row as it found it. One that changed anything of it (a
    slice claimed, the job begun, cases kept, a claim it could not give back) is told what the
    job keeps, in the job's own words."""
    made = Counted(world, monkeypatch)
    busy = Busy(monkeypatch, made.jobs.store._db)
    made.to_its_end(made.a_job())  # what a process reads once (its agent) is read
    job_id = made.a_job()
    busy.begin()
    free = made.to_its_end(job_id)
    sessions = busy.opened
    assert free["state"] == "done"
    told: set[str] = set()  # the refusals of calls that had changed their job, the counts out
    unchanged = 0  # the calls refused that had changed nothing
    for nth in range(1, sessions + 1):
        job_id = made.a_job()
        busy.begin(nth, running)
        for _ in range(20 * CASES):
            before = made.row(job_id)
            ended = False
            try:
                ended = made.resume_after_confirmation(job_id)["state"] in ("done", "failed")
            except Unavailable as refused:
                after, said = made.row(job_id), str(refused)
                if after == before:
                    unchanged += 1
                else:
                    assert "Nothing was changed" not in said, (nth, said)
                    assert f"The job keeps the {after['done']} of {CASES} cases" in said, said
                    told.add(said.replace(f"the {after['done']} of", "the N of"))
            busy.calm()
            if ended:
                break
            made.claim_runs_out(job_id)
        assert busy.refused, f"session {nth} of {sessions} was never opened"
        assert made.row(job_id)["state"] == "done", nth
    busy.begin()
    # Both kinds there are: calls whose claim itself was refused, and calls refused after it,
    # among them a slice that did not run and the report's step of a call that kept cases.
    did_not_run = "The database was busy, so this slice of the job did not run. " + (
        "The job keeps the N of 2 cases it has decided: advanced again, it goes on from them."
    )
    assert unchanged and {did_not_run, REPORT_NEXT.replace("the 2 of", "the N of")} <= told


# -- an `advance` with nothing to decide -----------------------------------------------------------


def test_a_job_with_every_case_kept_goes_straight_to_its_report(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call that finds every case kept decides nothing, so it runs no slice: no claim is
    taken, no agent is built to decide with, and the report's question order is the job's own
    agent's, never what a slice happened to decide."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    refused_once(monkeypatch, AuditStore, "_insert_report")
    made.advance(job_id)
    with pytest.raises(StoreBusy):
        made.advance(job_id)
    built = made.built
    sliced: list[int] = []
    monkeypatch.setattr(JobStore, "_slice", lambda *args, **kwargs: sliced.append(1))
    writes: list[tuple[str, ...]] = []
    backend = made.jobs.store._db

    @contextmanager
    def watching(opened: Any) -> Iterator[Any]:
        with opened as db:
            run, send = db.all, db.commit_with

            def seen(sql: str, params: Any = ()) -> Any:
                if sql.lstrip().upper().startswith("UPDATE STORE_JOBS"):
                    writes.append((sql,))
                return run(sql, params)

            def sent(listed: Any, returning: str) -> Any:
                writes.extend(
                    write.columns
                    for write in listed
                    if isinstance(write, Update) and write.table == "store_jobs"
                )
                return send(listed, returning)

            db.all, db.commit_with = seen, sent
            yield db

    # A job's claim is an unchained transaction (batch 3b), its report an exclusive session.
    session, unchained = backend.session, backend.unchained
    monkeypatch.setattr(backend, "session", lambda *a, **k: watching(session(*a, **k)))
    monkeypatch.setattr(backend, "unchained", lambda *a, **k: watching(unchained(*a, **k)))
    done = made.advance(job_id)
    assert done["state"] == "done" and done["report_id"]
    assert not sliced and made.built == built  # no slice, and nothing built to decide with
    assert len(writes) == 1 and "report_id" in writes[0]  # the report's own write: no claim


@pytest.mark.parametrize("stale_claim", [False, True], ids=["no-claim", "a-claim-left-behind"])
def test_a_job_whose_agent_is_gone_before_its_report_is_failed_and_says_why(
    world: Store, monkeypatch: pytest.MonkeyPatch, stale_claim: bool
) -> None:
    """Every case is kept, the report's write is refused, and before the next call the draft
    the job runs is withdrawn: the job cannot be reported as what it was made for. It is failed,
    with the reason, as a slice that finds its agent changed fails it: answered for good, never
    left `running` behind a refusal every later call would meet."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    refused_once(monkeypatch, AuditStore, "_insert_report")
    made.advance(job_id)
    with pytest.raises(StoreBusy):
        made.advance(job_id)
    withdrawn = world.client.delete(f"/api/store/versions/{made.digest}", headers=_author(world))
    assert withdrawn.status_code == 200, withdrawn.text
    reports = made.reports()
    if stale_claim:
        # A claim nobody gave back, and long run out (a build before this one claimed a slice
        # for such a job, and its process ended there): no call's work, so it holds nothing.
        with world.db._db.session(exclusive=True) as db:
            db.all(
                "UPDATE store_jobs SET claim = 'left', claimed_until = ? WHERE id = ?",
                (LONG_AGO, job_id),
            )
    failed = made.advance(job_id)
    assert failed["state"] == "failed" and "withdrawn" in failed["error"], failed
    assert failed["report_id"] is None and made.reports() == reports
    assert failed["finished_at"] and len(failed["error"]) <= 300
    # What it answered is the job as its row holds it: every later read answers the same.
    assert made.jobs.job(ORG_A, job_id) == failed
    assert made.advance(job_id) == failed  # and it stays so
    assert made.row(job_id)["claim"] is None


def test_a_job_another_call_ended_meanwhile_is_not_written_failed_over_it(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report's step holds no claim, so what keeps its failure from being written over a
    job another call ended meanwhile is the job's own state: one instance finds the job's agent
    gone while another, which still serves it, writes the report. A job that is done stays
    done, its report named."""
    made = Counted(world, monkeypatch)
    done = made.to_its_end(made.a_job())
    assert done["state"] == "done" and done["report_id"]
    shown = made.jobs._fail(ORG_A, str(done["id"]), None, "its agent is gone")
    assert shown == done and made.row(str(done["id"]))["state"] == "done"
    # Nor is a job with cases still to decide failed from the report's step, which is not its.
    running = made.a_job()
    assert made.advance(running)["done"] == 1
    untouched = made.jobs._fail(ORG_A, running, None, "its agent is gone")
    assert (untouched["state"], untouched["done"]) == ("running", 1)
