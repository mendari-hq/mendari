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
from mendari.core.decision import Decision
from mendari.errors import EvaluationCut, EvaluationUnrecorded, StoreBusy, Unavailable
from mendari.evals import store_jobs
from mendari.evals.ledger import Ledger
from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline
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
        """A claim nobody gave back holds its slice for two minutes: said here by moving its end
        into the past, on the test's own connection, where a caller waits them."""
        with self.world.db._db.session(exclusive=True) as db:
            db.all(
                "UPDATE store_jobs SET claimed_until = ? WHERE id = ? AND claim IS NOT NULL",
                (LONG_AGO, job_id),
            )

    def to_its_end(self, job_id: str, after: Callable[[], None] = lambda: None) -> dict[str, Any]:
        """The job advanced as a caller advances it, until it ends: again after a call a busy
        store refused (a `503` with a `Retry-After`), and, where a claim nobody could give back
        holds its slice, once that claim has run out. `after` runs when each call ends."""
        for _ in range(20 * CASES):
            try:
                shown = self.advance(job_id)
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


# -- each step, by name --------------------------------------------------------------------------


def test_a_claim_a_busy_store_refused_takes_nothing_and_the_next_call_has_the_slice(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Counted(world, monkeypatch)
    wanted = _ledger(world, made.to_its_end(made.a_job())["report_id"])
    job_id = made.a_job()
    backend = made.jobs.store._db
    session, opened = backend.session, [0]

    def busy_first(*args: Any, **kwargs: Any) -> Any:
        opened[0] += 1
        if opened[0] == 1:  # the claim: the call's first session, under the chain's lock
            assert kwargs == {"exclusive": True}
            raise StoreBusy("lock")
        return session(*args, **kwargs)

    monkeypatch.setattr(backend, "session", busy_first)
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


def test_a_claim_that_could_not_be_given_back_holds_its_slice_until_it_runs_out(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store refuses the cases' save for the whole call and the claim's release after it:
    the claim stays, the next call finds the slice held and does nothing, and once the claim has
    run out the job goes on."""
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
    ended = made.to_its_end(job_id)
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
        ended = made.to_its_end(job_id, after=busy.calm)
        assert busy.refused, f"session {nth} of {sessions} was never opened"
        assert ended["state"] == "done", (nth, ended)
        assert _ledger(world, ended["report_id"]) == wanted, nth  # each case in it once
        assert made.reports() == reports + 1, nth  # and written once
    busy.begin()
    assert world.db.verify()["ok"]


# -- callers at once (re-check 6, n6) ---------------------------------------------------------------

CALLERS = 8
JOBS_AT_ONCE = 12


def test_callers_at_once_and_a_busy_store_still_leave_one_report_a_job(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-check 6's attack, kept (n6). The report's step holds no claim (`_report`), so several
    calls may reach it together, each having put the job's report together: what keeps them
    from each writing one is the check inside the report's own transaction (`_finish`: a job no
    longer running, or with its report named, is answered as it is). No test held that line:
    taken out, every test of a job's advance passed, and this one counted 54 reports for 12
    jobs.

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
        except BaseException as error:  # noqa: BLE001 - reported below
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
        if shown["state"] != "done":  # a claim left behind by a refused release: it runs out
            made.claim_runs_out(job_id)
            shown = made.to_its_end(job_id)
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
    slice says so, and what to do is to advance the job."""
    made = Counted(world, monkeypatch)
    job_id = made.a_job()
    assert made.advance(job_id)["done"] == 1
    monkeypatch.setattr(deadline, "_STOP", time.monotonic() + 30)  # told to stop
    with pytest.raises(EvaluationCut) as refused:
        made.advance(job_id)
    monkeypatch.setattr(deadline, "_STOP", None)
    assert made.row(job_id)["done"] == 1
    assert str(refused.value) == (
        "This slice of the job was cut short, so none of its cases was kept: its cases would "
        "count the calls it had left as answers that failed, which reads safer than the agent "
        "is. What its model calls used is counted. This server was told to stop while it ran: "
        "advance the job again, and another instance takes it, or this one once it is back. "
        "The job keeps the 1 of 2 cases it has decided: advanced again, it goes on from them."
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
    assert str(refused.value) == (
        "This slice of the job ran but could not be kept, so none of its cases was kept: the "
        "database was busy. What its model calls used is counted. Try again in a moment. The "
        "job keeps the 1 of 2 cases it has decided: advanced again, it goes on from them."
    )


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
    writes: list[str] = []
    backend = made.jobs.store._db
    session = backend.session

    @contextmanager
    def watched(*args: Any, **kwargs: Any) -> Iterator[Any]:
        with session(*args, **kwargs) as db:
            run = db.all

            def seen(sql: str, params: Any = ()) -> Any:
                if sql.lstrip().upper().startswith("UPDATE STORE_JOBS"):
                    writes.append(sql)
                return run(sql, params)

            db.all = seen
            yield db

    monkeypatch.setattr(backend, "session", watched)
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
