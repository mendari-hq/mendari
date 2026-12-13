# SPDX-License-Identifier: Apache-2.0
"""One advance key names one observed step, even across a later writer or a lost reply."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from dataclasses import replace
from threading import Event
from typing import Any
from uuid import UUID

import pytest

from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.idempotency import claimed
from mendari.errors import AccountRefused, Exhausted, OutOfTime, Stopping, StoreBusy, TurnedAway
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.providers.base import Metered
from mendari.server.auth import Principal
from tests.conftest import member
from tests.test_improvement_accounting import attempts, charged, meter, reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_job_held import given_back, held_by_another_call
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY
from tests.test_store_improvement import BODIES
from tests.test_store_jobs import SERVED, _author, _copy, _dataset, _job, _run
from tests.test_store_uploads import ORG_A, ORG_B, Store
from tests.test_store_uploads import world as world

PATH = "/api/store/jobs/{job_id}/advance"
PAID = {"llm": Metered(calls=1, priced=1, input_tokens=7)}
WAIT = TurnedAway("run", 0, 17.4, 1, 2.0)


def job(world: Store, n: int = 2, *, name: str = "router") -> str:
    version = _copy(world, name=name)
    source = _dataset(world, version, n=n).json()
    return str(_job(world, version=version, dataset={"id": source["id"]})["id"])


def advance(
    world: Store,
    ident: str,
    key: str | None = KEY,
    *,
    who: dict[str, str] | None = None,
    pay: bool = False,
) -> Any:
    headers = dict(who or _author(world))
    if key is not None:
        headers[HEADER] = key
    return world.client.post(
        PATH.format(job_id=ident), headers=headers, json={"pay_again": True} if pay else {}
    )


def stored(world: Store, ident: str) -> dict[str, Any]:
    with world.db._db.snapshot() as db:
        row = db.one("SELECT * FROM store_jobs WHERE id=?", (ident,))
    assert row
    return row


def keys(world: Store) -> list[dict[str, Any]]:
    with world.db._db.snapshot() as db:
        return db.all("SELECT * FROM idempotency_keys WHERE route=?", ("POST " + PATH,))


def usage(world: Store) -> int:
    with world.db._db.snapshot() as db:
        return sum(
            int(r["calls"])
            for r in db.all(
                "SELECT calls FROM usage_ledger WHERE purpose='evaluation' AND org=?", (ORG_A,)
            )
        )


def reports(world: Store) -> int:
    with world.db._db.snapshot() as db:
        saved = db.all("SELECT id FROM eval_reports")
        events = db.all("SELECT seq FROM audit_events WHERE event='eval.recorded'")
    assert len(saved) == len(events)
    return len(saved)


def same(first: Any, again: Any, status: int = 200) -> None:
    assert first.status_code == again.status_code == status, (first.text, again.text)
    assert REPLAY not in first.headers and again.headers[REPLAY] == "true"
    assert first.headers.get("retry-after") == again.headers.get("retry-after")
    original, replay = first.json(), again.json()
    for body in (original, replay):
        body.pop("request_id", None)
    assert replay == {**original, "replay": COMPLETE}


def test_a_lost_intermediate_reply_is_not_the_next_step_or_the_finished_job(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0)
    ident = job(world, 3)
    other = member(world.db, org=ORG_A, roles=["agent_author"], sub="colleague")
    sent = meter(monkeypatch)
    one = advance(world, ident)
    assert one.status_code == 200 and one.json()["done"] == 1, one.text
    assert advance(world, ident, pay=True).status_code == 422
    two = advance(world, ident, who=other)
    assert two.json()["done"] == 2
    done = advance(world, ident, None)
    assert done.json()["state"] == "done"
    terminal = advance(world, ident, "observe")
    assert terminal.json() == done.json()

    def unexpected(*args: Any, **kw: Any) -> None:
        pytest.fail("a historical receipt dispatched another slice")

    monkeypatch.setattr(JobStore, "_slice", unexpected)
    same(one, advance(world, ident))
    same(two, advance(world, ident, who=other))
    same(terminal, advance(world, ident, "observe"))
    assert advance(world, ident, who=_author(world, ORG_B)).status_code == 404
    assert advance(world, ident, who=world.as_(ORG_A, "viewer")).status_code == 403
    assert reports(world) == 1 and len(sent) == usage(world) == 3
    assert world.db.verify()["ok"]


def test_an_older_named_dataset_and_a_second_author_can_complete_the_job(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = _job(world, agent=SERVED, dataset={"name": "examples"})["id"]
    with world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_jobs SET dataset=? WHERE id=?",
            (json.dumps({"name": "examples", "extra": "older selector metadata"}), ident),
        )
    colleague = member(world.db, org=ORG_A, roles=["agent_author"], sub="another")
    answer = advance(world, ident, who=colleague)
    assert answer.status_code == 200 and answer.json()["state"] == "done", answer.text
    assert "older selector metadata" not in keys(world)[0]["ids"]
    same(answer, advance(world, ident, who=colleague))
    assert reports(world) == 1


def test_a_held_observation_and_identical_concurrent_request_are_different(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    start, finish = Event(), Event()
    run = JobStore._slice

    def blocking(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        start.set()
        assert finish.wait(15)
        return run(self, *args, **kwargs)

    monkeypatch.setattr(JobStore, "_slice", blocking)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(advance, world, ident)
        try:
            assert start.wait(15)
            busy = advance(world, ident)
            assert busy.status_code == 409 and 1 <= int(busy.headers["retry-after"]) <= 30
            (row,) = keys(world)
            assert UUID(row["ids"].split()[0]).version == 4
            assert row["lease_until"] - row["created_at"] > 290_000
            assert ident in row["ids"] and row["state"] == "reserved"
            held = advance(world, ident, "observation", pay=True)
            assert held.json()["held"] and held.json()["done"] == 0
            assert advance(world, ident, None).json()["held"]
        finally:
            finish.set()
        completed = first.result(timeout=15)
    assert completed.json()["state"] == "done"
    same(held, advance(world, ident, "observation", pay=True))
    same(completed, advance(world, ident))
    assert reports(world) == 1


@pytest.mark.parametrize("reason", ["short", "out-of-time", "lost", "held", "turned", "deadline"])
def test_waits_and_losses_replay_with_the_original_progress(
    world: Store, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    ident = job(world, 2)
    run = JobStore._slice

    def partial(self: JobStore, *a: Any, **kw: Any) -> Any:
        if reason == "short":
            return store_jobs._Slice(None, {}, 120, short_s=135.1)
        if reason == "out-of-time":
            return store_jobs._Slice(None, {}, 12, ended=OutOfTime("row"), under_way=True)
        result = run(self, *a, **kw)
        if reason == "lost":
            held_by_another_call(world, ident)
            return replace(result, usage=PAID)
        stop = (
            AccountRefused("rate_limited", turned=WAIT) if reason == "turned" else OutOfTime("row")
        )
        return replace(result, ended=stop, under_way=True)

    with monkeypatch.context() as patch:
        patch.setattr(store_jobs, "SLICE_SECONDS", 0)
        if reason == "held":
            held_by_another_call(world, ident)
        patch.setattr(JobStore, "_slice", partial)
        first = advance(world, ident)
    assert first.status_code == 200, first.text
    observed = first.json()
    assert observed["done"] == int(reason in ("turned", "deadline"))
    assert observed["retry_after"] == (18 if reason == "turned" else 15)
    if reason == "short":
        assert observed["short_s"] == 136
    if reason in ("lost", "held"):
        assert observed["held"]
        given_back(world, ident)
    if reason == "lost":
        assert observed["lost"] == 1 and usage(world) == 1
    assert _run(world, ident)["state"] == "done"
    same(first, advance(world, ident))
    assert usage(world) == int(reason == "lost")


@pytest.mark.parametrize("kept", [False, True])
@pytest.mark.parametrize("why", ["account", "time", "cut", "unsaved"])
def test_a_confirmation_does_not_pay_for_another_pause_at_the_same_offset(
    world: Store, monkeypatch: pytest.MonkeyPatch, why: str, kept: bool
) -> None:
    ident = job(world, 3)
    run = JobStore._slice
    paid = []

    def stop(self: JobStore, *a: Any, **kw: Any) -> Any:
        result = run(self, *a, **kw)
        paid.append(1)
        stop = {
            "account": AccountRefused("rate_limited", turned=WAIT),
            "time": OutOfTime("row"),
            "cut": Stopping(),
            "unsaved": StoreBusy("row"),
        }[why]
        return replace(
            result,
            whole=result.whole if kept else None,
            ended=stop,
            under_way=True,
            paid=True,
            usage=PAID,
        )

    with monkeypatch.context() as patch:
        patch.setattr(store_jobs, "SLICE_SECONDS", 0)
        patch.setattr(JobStore, "_slice", stop)
        first = advance(world, ident)
        expected = 429 if why == "account" else 503
        assert first.status_code == expected and first.json()["paid_again"], first.text
        assert "retry-after" not in first.headers
        paused = advance(world, ident, "paused")
        assert paused.json()["detail"] == first.json()["detail"] and len(paid) == 1
        second = advance(world, ident, "consent", pay=True)
        assert len(paid) == usage(world) == 2
        same(second, advance(world, ident, "consent", pay=True), expected)
        assert advance(world, ident, "consent").status_code == 422
        assert advance(world, ident, None).json()["paid_again"]
    done = advance(world, ident, "consent-2", pay=True)
    assert done.json()["state"] == "done" and reports(world) == 1
    same(first, advance(world, ident), expected)
    same(paused, advance(world, ident, "paused"), expected)
    same(second, advance(world, ident, "consent", pay=True), expected)
    assert usage(world) == 2
    for row in keys(world):
        assert not any(value in row["ids"] for value in ("paid for", "calls again", KEY, "{"))


@pytest.mark.parametrize("why", ["waiting", "spent", "busy", "stopped"])
def test_a_refusal_belongs_to_the_step_that_was_cut(
    world: Store, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    ident = job(world, 2)
    run = JobStore._slice

    def stopped(self: JobStore, *a: Any, **kw: Any) -> Any:
        if why == "waiting":
            return store_jobs._Slice(
                None, {}, 120, ended=AccountRefused("rate_limited", turned=WAIT)
            )
        part = run(self, *a, **kw)
        cause = {
            "spent": Exhausted("quota_exhausted", "eval_llm"),
            "busy": StoreBusy("row"),
            "stopped": Stopping(),
        }[why]
        return replace(part, usage=PAID, ended=cause, under_way=True)

    with monkeypatch.context() as patch:
        patch.setattr(store_jobs, "SLICE_SECONDS", 0)
        patch.setattr(JobStore, "_slice", stopped)
        first = advance(world, ident)
    status = 429 if why in ("waiting", "spent") else 503
    assert first.status_code == status and "retry-after" in first.headers, first.text
    assert not first.json().get("paid_again")
    assert stored(world, ident)["done"] == int(why != "waiting")
    assert _run(world, ident)["state"] == "done"
    replay = advance(world, ident)
    same(first, replay, status)
    assert first.headers["Mendari-Job-Step"] == replay.headers["Mendari-Job-Step"] == "settled"
    if why == "waiting":
        assert first.json()["error"] == "JobWaiting"
        assert int(first.headers["Retry-After"]) == first.json()["retry_after"]
    assert usage(world) == int(why != "waiting")


def test_the_job_and_step_are_bound_before_dispatch_and_do_not_retain_any_input(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = sample.create().json()["id"]
    other = member(sample.world.db, org=ORG_A, roles=["agent_author", "reviewer"], sub="colleague")
    run = JobStore._slice
    before = reads(sample)

    def running(self: JobStore, *args: Any, **kw: Any) -> Any:
        (key,) = keys(sample.world)
        row = stored(sample.world, ident)
        assert key["state"] == "reserved" and key["status"] is None
        assert ident in key["ids"] and row["claim"] and row["claimed_until"]
        assert key["ids"].split()[0] == claim_id()
        return run(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", running)
        completed = advance(sample.world, ident, who=other)
    assert completed.status_code == 200 and completed.json()["state"] == "done", completed.text
    observed = attempts(sample, before)
    assert [case for case, _ in observed] == sample.cases[::-1]
    assert len({actor for _, actor in observed}) == 1
    same(completed, advance(sample.world, ident, who=other))
    assert attempts(sample, before) == observed
    (key,) = keys(sample.world)
    assert all(text not in str(key) for text in [*sample.cases, *BODIES, KEY])
    allowed = Principal.may
    with monkeypatch.context() as patch:
        patch.setattr(Principal, "may", lambda p, name: name != "read_input" and allowed(p, name))
        assert advance(sample.world, ident, who=other).status_code == 403
        assert advance(sample.world, ident, "another", who=other).status_code == 403
    sample.erase()
    assert advance(sample.world, ident, who=other).status_code == 410
    assert reports(sample.world) == 1


def claim_id() -> str:
    claim = claimed()
    assert claim is not None
    return claim.ids[0]


@pytest.mark.parametrize("when", ["slice", "save", "report"])
def test_denial_at_each_publication_counts_real_sends_and_never_publishes_a_report(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    ident = sample.create().json()["id"]
    before = reads(sample)
    sent = meter(
        monkeypatch, after=lambda n: sample.erase() if when == "slice" and n == 1 else None
    )
    if when != "slice":
        name = "_keep" if when == "save" else "_finish"
        original = getattr(JobStore, name)

        def erase(self: JobStore, *args: Any, **kw: Any) -> Any:
            sample.erase()
            return original(self, *args, **kw)

        monkeypatch.setattr(JobStore, name, erase)
    result = advance(sample.world, ident, who=sample.headers)
    assert result.status_code == 200 and result.json()["state"] == "failed", result.text
    assert result.json()["done"] == (len(sample.cases) if when == "report" else 0)
    assert len(sent) == charged(sample) == reads(sample) - before
    assert len(sent) == (1 if when == "slice" else len(sample.cases))
    assert reports(sample.world) == 0
    assert sample.world.db.verify(notes=True)["ok"]


def test_a_protected_save_accounts_for_the_guard_bytes_before_taking_the_lock(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.db import BYTES_OVER, Writes

    ident = sample.create().json()["id"]
    before = dict(BYTES_OVER)
    sent = meter(monkeypatch)
    save = JobStore._keep

    def at_limit(
        self: JobStore,
        org: str,
        job_id: str,
        token: str,
        done: int,
        whole: Any,
        usage: Any,
        **kw: Any,
    ) -> Any:
        progress = store_jobs._save_cases(
            job_id, done + len(whole.lines), whole.prepared.progress, None, token
        )
        charges = store_jobs.usage_insert(org, "evaluation", usage)
        assert charges
        monkeypatch.setattr(store_jobs, "LOCK_WRITE_BYTES", Writes((charges, progress)).bytes + 1)
        return save(self, org, job_id, token, done, whole, usage, **kw)

    monkeypatch.setattr(JobStore, "_keep", at_limit)
    result = advance(sample.world, ident, who=sample.headers)
    assert result.status_code == 200 and result.json()["state"] == "failed", result.text
    assert "storage limit" in result.json()["error"] and result.json()["done"] == 0
    assert charged(sample) == len(sent) == len(sample.cases)
    assert before == BYTES_OVER and not reports(sample.world)
    same(result, advance(sample.world, ident, who=sample.headers))


@pytest.mark.parametrize("other", [None, "other-key"])
def test_final_slice_has_only_a_report_to_retry_even_when_another_author_finishes(
    world: Store, monkeypatch: pytest.MonkeyPatch, other: str | None
) -> None:
    ident = job(world)
    sent = meter(monkeypatch)
    colleague = member(world.db, org=ORG_A, roles=["agent_author"], sub="another")
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_finish", busy)
        interrupted = advance(world, ident)
    assert interrupted.status_code == 503
    ongoing = stored(world, ident)
    assert ongoing["done"] == ongoing["total"] and not ongoing["report_id"]
    (row,) = keys(world)
    assert row["state"] == "released" and "report" in row["ids"].split()
    assert advance(world, ident, pay=True).status_code == 422
    winner = advance(world, ident, other, who=colleague)
    assert winner.status_code == 200 and winner.json()["state"] == "done"
    recovered = advance(world, ident)
    assert (
        recovered.status_code == 200 and recovered.json()["report_id"] == winner.json()["report_id"]
    )
    same(recovered, advance(world, ident))
    assert len(sent) == usage(world) == 2 and reports(world) == 1
    assert world.db.verify()["ok"]


def busy(*args: Any, **kwargs: Any) -> Any:
    raise StoreBusy("lock")


@pytest.mark.parametrize("change", ["prior", "owner", "lease", "generation"])
def test_the_displaced_worker_keeps_only_the_synthetic_charge(
    world: Store, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    ident = job(world)
    sent = meter(monkeypatch)
    save = JobStore._keep

    def lost(self: JobStore, *args: Any, **kw: Any) -> Any:
        modifier = {
            "prior": "ids=ids || ' x'",
            "owner": "claim='replaced'",
            "lease": "lease_until=0",
            "generation": "generation=generation+1",
        }[change]
        with self.store._db.session(exclusive=False) as db:
            db.all(f"UPDATE idempotency_keys SET {modifier}")
        return save(self, *args, **kw)

    monkeypatch.setattr(JobStore, "_keep", lost)
    answer = advance(world, ident)
    assert answer.status_code in (409, 410, 503), answer.text
    assert REPLAY not in answer.headers
    assert len(sent) == usage(world) == 2 and reports(world) == 0
    row = stored(world, ident)
    assert row["done"] == 0 and row["lines"] == "[]" and row["claimed_until"]
    assert keys(world)[0]["state"] == "reserved"


def test_the_same_job_claim_cannot_authorize_overwriting_a_changed_prefix(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world)
    sent = meter(monkeypatch)
    save = JobStore._keep

    def moved(self: JobStore, *args: Any, **kw: Any) -> Any:
        with self.store._db.session(exclusive=False) as db:
            db.all("UPDATE store_jobs SET done=1,lines='[{}]' WHERE id=?", (ident,))
        return save(self, *args, **kw)

    monkeypatch.setattr(JobStore, "_keep", moved)
    result = advance(world, ident)
    assert result.status_code in (200, 409, 410), result.text
    row = stored(world, ident)
    assert row["done"] == 1 and row["lines"] == "[{}]" and row["state"] == "running"
    assert len(sent) == usage(world) == 2 and not reports(world)


@pytest.mark.parametrize("change", ["ledger", "run", "report", "event", "job", "result", "key"])
def test_terminal_replay_requires_the_exact_typed_report_and_creation_evidence(
    world: Store, change: str
) -> None:
    ident = job(world, 1)
    done = advance(world, ident)
    assert done.status_code == 200 and done.json()["report_id"]
    saved = done.json()["report_id"]
    with world.db._db.session(exclusive=False) as db:
        row = db.one("SELECT * FROM eval_reports WHERE id=?", (saved,))
        assert row
        if change in ("run", "result", "report"):
            value = json.loads(row["report"])
            if change == "run":
                value["run"]["job"] = "another-job"
            elif change == "result":
                value["ledger"]["cases"] = True
            else:
                value["run"]["engine"] = "another-engine"
            db.all("UPDATE eval_reports SET report=? WHERE id=?", (json.dumps(value), saved))
        elif change == "ledger":
            db.all("UPDATE eval_reports SET ledger='{}' WHERE id=?", (saved,))
        elif change == "event":
            db.all("UPDATE audit_events SET payload='{}' WHERE decision_id=?", ("eval:" + saved,))
        elif change == "job":
            db.all("UPDATE store_jobs SET config='{}' WHERE id=?", (ident,))
        else:
            db.all("UPDATE idempotency_keys SET ids=ids || ' x'")
    answer = advance(world, ident)
    assert answer.status_code == 410 and REPLAY not in answer.headers, answer.text
    assert len(keys(world)) == 1


def test_a_failed_job_replays_its_terminal_error_without_copying_words_into_the_key(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world)
    text = "synthetic failure whose free text must not be in the key"

    def failed(*a: Any, **kw: Any) -> None:
        raise StoreError(text, 409)

    monkeypatch.setattr(JobStore, "_agent", failed)
    answer = advance(world, ident)
    assert answer.status_code == 200 and answer.json()["error"] == text
    assert text not in keys(world)[0]["ids"]
    same(answer, advance(world, ident))
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET error='changed' WHERE id=?", (ident,))
    assert advance(world, ident).status_code == 410


@pytest.mark.parametrize("at", ["claim", "progress", "report"])
def test_a_membership_change_cannot_publish_progress_or_a_report(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    ident = sample.create().json()["id"]
    sent = meter(monkeypatch)
    name = {"claim": "advance", "progress": "_keep", "report": "_finish"}[at]
    original = getattr(JobStore, name)

    def revoked(self: JobStore, *a: Any, **kw: Any) -> Any:
        claim = claimed()
        assert claim
        with self.store._db.session(exclusive=False) as db:
            db.all(
                "UPDATE memberships SET roles=? WHERE user_id=? AND org=?",
                (json.dumps(["agent_author"]), claim.scope.principal, ORG_A),
            )
        return original(self, *a, **kw)

    monkeypatch.setattr(JobStore, name, revoked)
    answer = advance(sample.world, ident, who=sample.headers)
    assert answer.status_code == 403, answer.text
    assert REPLAY not in answer.headers
    after = stored(sample.world, ident)
    assert after["done"] == (len(sample.cases) if at == "report" else 0)
    assert after["report_id"] is None and reports(sample.world) == 0
    assert charged(sample) == len(sent) == (0 if at == "claim" else len(sample.cases))
    assert advance(sample.world, ident, who=sample.headers).status_code == 403


def test_an_unkeyed_pause_replayed_by_key_survives_a_new_consent(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)

    def refused(*args: Any, **kwargs: Any) -> Any:
        return store_jobs._Slice(None, PAID, 9, ended=OutOfTime("row"), under_way=True, paid=True)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", refused)
        plain = advance(world, ident, None)
    assert plain.status_code == 503 and plain.json()["paid_again"]
    recorded = advance(world, ident)
    assert recorded.json()["detail"] == plain.json()["detail"]
    assert advance(world, ident, None, pay=True).json()["state"] == "done"
    same(recorded, advance(world, ident), 503)
    assert usage(world) == 1


@pytest.mark.parametrize("fault", ["skipped", "busy"])
def test_a_confirmation_interrupted_before_claim_never_consumes_a_later_pause(
    world: Store, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    ident = job(world, 1)
    entered = []

    def refused(*args: Any, **kwargs: Any) -> Any:
        entered.append(True)
        return store_jobs._Slice(None, PAID, 9, ended=OutOfTime("row"), under_way=True, paid=True)

    monkeypatch.setattr(JobStore, "_slice", refused)
    assert advance(world, ident, None).json()["paid_again"]
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "advance", busy)
        retryable = advance(world, ident, "confirmation", pay=True)
    assert retryable.status_code == 503
    if fault == "busy":
        assert advance(world, ident, None, pay=True).json()["paid_again"]
    else:
        with world.db._db.session(exclusive=False) as db:
            db.all("UPDATE store_jobs SET claim=NULL WHERE id=?", (ident,))
    paid = len(entered)
    second = advance(world, ident, "confirmation", pay=True)
    assert len(entered) == usage(world) == paid
    assert second.status_code in (200, 409, 410, 503) and "retry-after" not in second.headers


def test_a_report_only_retry_never_runs_models_after_erasure(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = sample.create().json()["id"]
    sent = meter(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_finish", busy)
        first = advance(sample.world, ident, who=sample.headers)
    assert first.status_code == 503
    sample.erase()
    result = advance(sample.world, ident, who=sample.headers)
    assert result.status_code == 200 and result.json()["state"] == "failed", result.text
    assert len(sent) == charged(sample) == len(sample.cases)
    assert reports(sample.world) == 0


def test_a_late_receipt_requires_the_other_authors_exact_report(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_finish", busy)
        assert advance(world, ident).status_code == 503
    done = advance(world, ident, None)
    assert done.json()["report_id"]
    with world.db._db.session(exclusive=False) as db:
        data = db.one("SELECT report FROM eval_reports WHERE id=?", (done.json()["report_id"],))
        assert data
        report = json.loads(data["report"])
        report["ledger"]["cases"] = True
        db.all("UPDATE eval_reports SET report=?", (json.dumps(report),))
    for key in (KEY, "observed"):
        refusal = advance(world, ident, key)
        assert refusal.status_code in (409, 410) and REPLAY not in refusal.headers, refusal.text
    assert reports(world) == 1


def test_the_original_read_requirement_cannot_be_downgraded_when_the_dataset_changes(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = sample.create().json()["id"]
    with monkeypatch.context() as patch:
        patch.setattr(store_jobs, "SLICE_SECONDS", 0)
        result = advance(sample.world, ident, who=sample.headers)
    assert result.status_code == 200 and result.json()["done"] == 1
    with sample.world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_datasets SET kind='upload' WHERE id=?", (sample.dataset,))
    assert advance(sample.world, ident, who=sample.headers).status_code == 410
    allowed = Principal.may
    monkeypatch.setattr(Principal, "may", lambda p, name: name != "read_input" and allowed(p, name))
    assert advance(sample.world, ident, who=sample.headers).status_code == 403


def test_an_unrelated_append_revalidates_evidence_without_a_second_case_dispatch(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = sample.create().json()["id"]
    calls = meter(monkeypatch)
    before = reads(sample)
    refresh = AgentStore.refresh_dataset
    moved: list[bool] = []

    def race(self: AgentStore, *a: Any, **kw: Any) -> Any:
        answer = refresh(self, *a, **kw)
        if len(calls) == len(sample.cases) and not moved:
            moved.append(True)
            Context().run(member, sample.world.db, org=ORG_A, roles=["viewer"], sub="unrelated")
        return answer

    monkeypatch.setattr(AgentStore, "refresh_dataset", race)
    result = advance(sample.world, ident, who=sample.headers)
    assert moved and result.status_code == 200 and result.json()["state"] == "done", result.text
    assert charged(sample) == len(calls) == len(sample.cases) == reads(sample) - before
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("fault", ["principal", "media", "key", "org", "body"])
def test_an_invalid_request_cannot_answer_an_old_key_or_take_the_next_step(
    world: Store, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    ident = job(world)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    assert advance(world, ident).json()["done"] == 1
    headers = [*_author(world).items(), (HEADER, KEY), ("Content-Type", "application/json")]
    body = "{}"
    if fault == "body":
        body = '{"pay_again": 1}'
    elif fault == "key":
        headers.append((HEADER, "another-key"))
    elif fault == "org":
        headers.extend([("X-Mendari-Org", ORG_A)] * 2)
    elif fault == "media":
        headers[-1] = ("Content-Type", "text/plain")
    else:
        headers.append(("X-Mendari-Principal", "someone-else"))
    bad = world.client.post(PATH.format(job_id=ident), headers=headers, content=body)
    assert (
        bad.status_code
        == {"key": 400, "org": 400, "principal": 409, "media": 422, "body": 422}[fault]
    )
    assert REPLAY not in bad.headers and KEY not in bad.text
    assert stored(world, ident)["done"] == 1 and reports(world) == 0


def test_a_late_click_on_an_old_pause_cannot_pay_for_the_next_one(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A colleague can confirm and drop again between seeing a pause and pressing Run."""
    ident = job(world, 1)
    sent = []

    def stopped(*args: Any, **kwargs: Any) -> Any:
        sent.append(True)
        return store_jobs._Slice(None, PAID, 30, ended=OutOfTime("row"), paid=True, under_way=True)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", stopped)
        first = advance(world, ident)
        original = first.json()["pause"]
        other = member(world.db, org=ORG_A, roles=["agent_author"], sub="next-author")
        second = advance(world, ident, "colleague", who=other, pay=True)
        later = second.json()["pause"]
        assert first.json()["detail"] == second.json()["detail"] and original != later
        assert len(sent) == usage(world) == 2
    same(first, advance(world, ident), 503)
    old = {**_author(world), "X-Mendari-Job-Pause": original}
    new = {**_author(world), "X-Mendari-Job-Pause": later}
    stale = advance(world, ident, "stale", pay=True, who=old)
    assert stale.status_code == 409 and "retry-after" not in stale.headers
    assert usage(world) == 2 and stored(world, ident)["done"] == 0
    assert advance(world, ident, "stale", pay=True, who=new).status_code == 422
    assert advance(world, ident, "explicit", pay=True, who=new).json()["state"] == "done"
    same(second, advance(world, ident, "colleague", who=other, pay=True), 503)


@pytest.mark.parametrize("transition", ["keep", "release", "fail"])
def test_ownership_lost_to_an_already_finished_job_is_a_replayable_observation(
    world: Store, monkeypatch: pytest.MonkeyPatch, transition: str
) -> None:
    """Only the other caller publishes. The loser retains its actual charges and lost count."""
    ident = job(world, 1)
    sent = meter(monkeypatch)
    sliced = JobStore._slice
    winner = []

    def interrupted(self: JobStore, *a: Any, **kw: Any) -> Any:
        if not claimed():
            return sliced(self, *a, **kw)
        if transition == "fail":
            raise StoreError("stale error", 409)
        if transition == "release":
            return store_jobs._Slice(None, {}, 30, short_s=60)
        return sliced(self, *a, **kw)

    setattr_name = "_" + transition
    original = getattr(JobStore, setattr_name)

    def finish_elsewhere(self: JobStore, *a: Any, **kw: Any) -> Any:
        if claimed():
            given_back(world, ident)
            winner.append(Context().run(advance, world, ident, None))
        return original(self, *a, **kw)

    monkeypatch.setattr(JobStore, "_slice", interrupted)
    monkeypatch.setattr(JobStore, setattr_name, finish_elsewhere)
    lost = advance(world, ident)
    assert lost.status_code == 200 and lost.json() == {
        **winner[0].json(),
        "lost": int(transition == "keep"),
    }
    same(lost, advance(world, ident))
    assert reports(world) == 1 and usage(world) == len(sent) == 1 + int(transition == "keep")


def test_an_old_pause_can_be_observed_but_its_text_is_not_copied_to_the_key(world: Store) -> None:
    ident = job(world)
    marker = "paused:" + json.dumps(
        {"status": 503, "error": "EvaluationUnrecorded", "detail": "synthetic legacy pause"}
    )
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET state='running', claim=? WHERE id=?", (marker, ident))
    first = advance(world, ident)
    assert first.status_code == 503 and first.json()["detail"] == "synthetic legacy pause"
    same(first, advance(world, ident), 503)
    assert "legacy pause" not in str(keys(world))
    assert advance(world, ident, "continue", pay=True).json()["state"] == "done"
    assert advance(world, ident).status_code == 410


@pytest.mark.parametrize("named", [0.0, None])
def test_a_provider_that_names_no_wait_replays_the_default_without_another_dispatch(
    world: Store, monkeypatch: pytest.MonkeyPatch, named: float | None
) -> None:
    ident = job(world)
    sliced = JobStore._slice

    def refused(self: JobStore, *args: Any, **kw: Any) -> Any:
        part = sliced(self, *args, **kw)
        return replace(
            part,
            ended=AccountRefused("rate_limited", turned=replace(WAIT, named_s=named)),
            under_way=True,
        )

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", refused)
        patch.setattr(store_jobs, "SLICE_SECONDS", 0)
        result = advance(world, ident)
    assert result.json()["retry_after"] == 60
    same(result, advance(world, ident))


@pytest.mark.parametrize("changed", ["membership", "key", "job"])
def test_a_displaced_reviewed_worker_stops_before_opening_the_next_case(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    ident = sample.create().json()["id"]
    before = reads(sample)

    def displace(number: int) -> None:
        if number != 1:
            return
        operation = claimed()
        assert operation
        with sample.world.db._db.session(exclusive=False) as db:
            if changed == "membership":
                db.all(
                    "UPDATE memberships SET roles=? WHERE org=? AND user_id=?",
                    (json.dumps(["agent_author"]), ORG_A, operation.scope.principal),
                )
            elif changed == "key":
                db.all("UPDATE idempotency_keys SET lease_until=0")
            else:
                db.all("UPDATE store_jobs SET claim='successor' WHERE id=?", (ident,))

    sent = meter(monkeypatch, after=displace)
    result = advance(sample.world, ident, who=sample.headers)
    assert len(sent) == reads(sample) - before == charged(sample) == 1
    assert reports(sample.world) == 0
    assert stored(sample.world, ident)["done"] == 0
    if changed == "job":
        assert result.json()["lost"] == 1 and result.json()["held"]
        same(result, advance(sample.world, ident, who=sample.headers))
    elif changed == "membership":
        assert result.status_code == 403
    else:
        assert result.status_code in (409, 503)


@pytest.mark.parametrize(
    "failure",
    [
        AccountRefused("credential_unavailable", "LLM_API_KEY"),
        AccountRefused("insufficient_credit"),
        AccountRefused("unreadable"),
        AccountRefused("rate_limited"),
        Exhausted("budget_exhausted", "llm"),
        Stopping(),
    ],
)
def test_fixed_deployment_refusals_reconstruct_the_original_advice_and_status(
    world: Store, monkeypatch: pytest.MonkeyPatch, failure: Any
) -> None:
    ident = job(world, 1)
    with monkeypatch.context() as patch:

        def stop(*args: Any, **kw: Any) -> Any:
            return store_jobs._Slice(None, {}, 21, ended=failure, under_way=True)

        patch.setattr(JobStore, "_slice", stop)
        refused = advance(world, ident)
    assert refused.status_code == failure.status and "paid_again" not in refused.json()
    assert advance(world, ident, None).json()["state"] == "done"
    same(refused, advance(world, ident), failure.status)
    assert "LLM_API_KEY" not in str(keys(world)) and usage(world) == 0


@pytest.mark.parametrize("change", ["status", "principal", "parts", "claim", "generation", "route"])
def test_an_unverifiable_job_key_never_answers_or_dispatches(
    world: Store, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from mendari.core.idempotency import IdempotencyKeys

    ident = job(world)
    sent = meter(monkeypatch)
    assert advance(world, ident).json()["state"] == "done"
    lookup = IdempotencyKeys.look_up
    changed: dict[str, Any] = {
        "status": 429,
        "principal": "another",
        "parts": 2,
        "claim": "new",
        "generation": 1,
        "route": "POST /api/store/jobs",
    }

    def wrong(self: IdempotencyKeys, *args: Any) -> Any:
        key = lookup(self, *args)
        assert key
        return replace(key, **{change: changed[change]})

    monkeypatch.setattr(IdempotencyKeys, "look_up", wrong)
    observed = advance(world, ident)
    assert observed.status_code == 410 and REPLAY not in observed.headers
    assert reports(world) == 1 and len(sent) == usage(world) == 2


def test_invalid_or_repeated_pause_headers_never_take_a_slice(world: Store) -> None:
    ident = job(world, 1)
    valid = ("X-Mendari-Job-Pause", "1" * 64)
    for headers, pay, code in (
        ([valid, valid], True, 400),
        ([("X-Mendari-Job-Pause", "synthetic-untrusted")], True, 400),
        ([valid], False, 422),
    ):
        result = world.client.post(
            PATH.format(job_id=ident),
            json={"pay_again": pay},
            headers=[*_author(world).items(), (HEADER, KEY), *headers],
        )
        assert result.status_code == code and "synthetic-untrusted" not in result.text
    assert stored(world, ident)["state"] == "queued" and not reports(world)


@pytest.mark.parametrize("ending", ["short", "waiting"])
def test_confirming_a_pause_without_reaching_the_case_cannot_arm_an_unconfirmed_poll(
    world: Store, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    ident = job(world, 1)
    called = []

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        called.append(True)
        if len(called) == 1:
            return store_jobs._Slice(
                None, PAID, 30, ended=OutOfTime("lock"), paid=True, under_way=True
            )
        if ending == "short":
            return store_jobs._Slice(None, {}, 30, short_s=44)
        return store_jobs._Slice(None, {}, 30, ended=AccountRefused("rate_limited", turned=WAIT))

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", interrupted)
        paid = advance(world, ident)
        expected = {"X-Mendari-Job-Pause": paid.json()["pause"], **_author(world)}
        attempt = advance(world, ident, "confirm", pay=True, who=expected)
        status = 200 if ending == "short" else 429
        assert attempt.status_code == status
        same(attempt, advance(world, ident, "confirm", pay=True, who=expected), status)
    new_poll = advance(world, ident, "automatic")
    assert new_poll.status_code == 503 and new_poll.json()["paid_again"]
    assert new_poll.json()["pause"] == paid.json()["pause"]
    assert len(called) == 2 and usage(world) == 1 and not reports(world)


@pytest.mark.parametrize("failure", ["missing", "unfinished", "timings", "extra"])
def test_a_fresh_terminal_observation_cannot_attest_to_an_incomplete_finish(
    world: Store, failure: str
) -> None:
    from mendari.core.audit import _canonical

    ident = job(world, 1)
    finished = advance(world, ident, None).json()
    assert finished["state"] == "done"
    with world.db._db.session(exclusive=False) as db:
        if failure == "missing":
            db.all("DELETE FROM eval_reports WHERE id=?", (finished["report_id"],))
        elif failure == "unfinished":
            db.all("UPDATE store_jobs SET finished_at=NULL WHERE id=?", (ident,))
        else:
            saved = db.one("SELECT report FROM eval_reports WHERE id=?", (finished["report_id"],))
            assert saved
            report = json.loads(saved["report"])
            if failure == "timings":
                report["run"]["latency_ms"] = {"p50": True}
            else:
                report["comparison"] = {"synthetic": 1}
            db.all("UPDATE eval_reports SET report=?", (_canonical(report),))
    result = advance(world, ident)
    assert result.status_code in (409, 410) and REPLAY not in result.headers
    assert all(row["state"] != "committed" for row in keys(world))


@pytest.mark.parametrize("corruption", ["status", "count", "code", "words"])
def test_a_damaged_pause_cannot_become_a_new_receipt_or_lose_its_interlock(
    world: Store, monkeypatch: pytest.MonkeyPatch, corruption: str
) -> None:
    ident = job(world, 1)

    def stopped(*a: Any, **kw: Any) -> Any:
        return store_jobs._Slice(None, PAID, 30, ended=OutOfTime("row"), paid=True, under_way=True)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", stopped)
        original = advance(world, ident)
    marker = json.loads(stored(world, ident)["claim"].removeprefix("paused:"))
    if corruption == "count":
        marker["facts"][1] = "1.0"
    elif corruption == "code":
        marker["facts"][0] = "arbitrary-marker-text"
    elif corruption == "words":
        marker["detail"] = "arbitrary-marker-text"
    else:
        marker["status"] = 200
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET claim=? WHERE id=?", ("paused:" + json.dumps(marker), ident))
    blocked = advance(world, ident, "new-observation")
    assert blocked.status_code == 409 and "arbitrary-marker-text" not in blocked.text
    same(original, advance(world, ident), 503)
    assert "arbitrary-marker-text" not in str(keys(world)) and usage(world) == 1
    assert not reports(world)


def test_a_receipt_requires_its_exact_recorded_link_even_for_the_same_report(world: Store) -> None:
    from mendari.log_format import event_hash

    ident = job(world, 1)
    reply = advance(world, ident)
    assert reply.json()["state"] == "done"
    subject = "eval:" + reply.json()["report_id"]
    with world.db._db.session(exclusive=False) as db:
        record = db.one("SELECT * FROM audit_events WHERE decision_id=?", (subject,))
        assert record
        # A different, internally consistent final link still cannot witness this key.
        stamp = "2040-01-01T00:00:00.000000+00:00"
        digest = event_hash(record["prev_hash"], subject, "eval.recorded", record["payload"], stamp)
        db.all(
            "UPDATE audit_events SET created_at=?,hash=? WHERE decision_id=?",
            (stamp, digest, subject),
        )
    assert advance(world, ident).status_code == 410
    assert reports(world) == 1


def test_a_loser_cannot_return_metadata_from_a_substituted_job(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world)
    sent = meter(monkeypatch)
    keep = JobStore._keep

    def substituted(self: JobStore, *a: Any, **kw: Any) -> Any:
        with self.store._db.session(exclusive=False) as db:
            db.all(
                "UPDATE store_jobs SET claim='other',dataset=? WHERE id=?",
                (json.dumps({"name": "changed-private-name"}), ident),
            )
        return keep(self, *a, **kw)

    monkeypatch.setattr(JobStore, "_keep", substituted)
    rejected = advance(world, ident)
    assert rejected.status_code == 409 and "changed-private-name" not in rejected.text
    assert len(sent) == usage(world) == 2
    assert stored(world, ident)["done"] == 0 and not reports(world)
    assert keys(world)[0]["state"] == "reserved"
