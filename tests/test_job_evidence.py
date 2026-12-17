# SPDX-License-Identifier: Apache-2.0
"""A job may resume and report only the work its saved evidence describes."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, Decision
from mendari.core import audit
from mendari.core.agent_store import StoreError
from mendari.core.decision import DecisionResult
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore, compare_jobs
from tests.test_improvement_accounting import attempts, charged, library, meter, reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_improvement_references import _jobs, _reports, _version, _wait_for_report
from tests.test_store_improvement import BODIES, ORG_A
from tests.test_store_improvement import world as world


def _saved(sample: Sample, job: str) -> dict[str, Any]:
    with sample.world.db._db.snapshot() as db:
        row = db.one("SELECT * FROM store_jobs WHERE id = ?", (job,))
    assert row
    return row


def _set(sample: Sample, job: str, field: str, value: str | None) -> None:
    with sample.world.db._db.session(exclusive=False) as db:
        db.all(f"UPDATE store_jobs SET {field} = ? WHERE id = ?", (value, job))


@pytest.mark.parametrize("also_swap", [None, "config", "header"])
def test_two_variants_cannot_trade_reports_and_run_links(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, also_swap: str | None
) -> None:
    # Both jobs predate either report. Their target, dataset, size and latencies agree.
    original = Decision.decide

    def timed(self: Decision, *args: Any, **kwargs: Any) -> DecisionResult:
        return replace(original(self, *args, **kwargs), latency_ms=7)

    monkeypatch.setattr(Decision, "decide", timed)
    jobs = JobStore(
        sample.agents,
        served=dict,
        decision_for=lambda a, p: Decision(a, providers=p, origin_cap=False),
    )
    a, b = (
        jobs.create(
            ORG_A,
            by="author",
            digest=sample.version,
            dataset={"id": sample.dataset},
            variants=variants,
        )["id"]
        for variants in ({}, {"screen": "agent"})
    )
    for job in (a, b):
        assert jobs.advance(ORG_A, job, reader="reader")["state"] == "done"
    before = compare_jobs(jobs, ORG_A, a, b)
    assert before["changed"]
    left, right = _saved(sample, a), _saved(sample, b)
    assert left["latencies"] == right["latencies"]
    assert left["header"] != right["header"]
    for own, other in ((left, right), (right, left)):
        _set(sample, own["id"], "report_id", other["report_id"])
        if also_swap:
            _set(sample, own["id"], also_swap, other[also_swap])
    with sample.world.db._db.session(exclusive=False) as db:
        for saved in db.all("SELECT id, report FROM eval_reports"):
            report = json.loads(saved["report"])
            report["run"]["job"] = b if report["run"]["job"] == a else a
            db.all(
                "UPDATE eval_reports SET report=? WHERE id=?",
                (audit._canonical(report), saved["id"]),
            )
    assert sample.world.db.verify(notes=True)["ok"]
    historical = _reports(sample)
    for draft, current in ((a, b), (b, a)):
        with pytest.raises(StoreError) as refused:
            compare_jobs(jobs, ORG_A, draft, current)
        assert refused.value.status == 409
    assert _reports(sample) == historical


@pytest.mark.parametrize(
    ("field", "damage"),
    [
        ("lines", "{"),
        ("lines", "{}"),
        ("lines", "[]"),
        ("latencies", "{"),
        ("latencies", "{}"),
        ("latencies", "[]"),
        ("latencies", None),
        ("latencies", "[true]"),
        ("latencies", "[-1]"),
        ("latencies", "[1.5]"),
        ("latencies", "[1e999]"),
    ],
)
def test_bad_progress_stops_before_another_read_or_paid_call(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, field: str, damage: str | None
) -> None:
    jobs = library(sample)
    job = sample.create().json()["id"]
    sent = meter(monkeypatch)
    start = reads(sample)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    assert jobs.advance(ORG_A, job, reader="first")["done"] == 1
    _set(sample, job, field, damage)
    for _ in range(2):
        answer = jobs.advance(ORG_A, job, reader="next", pay_again=True)
        assert answer["state"] == "failed" and answer["done"] == 1
    saved = _saved(sample, job)
    assert saved["claim"] is None and saved["claimed_until"] is None
    # A job that failed keeps none of its lines, the unreadable ones included. Nothing else on
    # the row is repaired.
    assert saved["lines"] == "[]" and not _reports(sample)
    assert field == "lines" or saved[field] == damage
    with sample.world.db._db.snapshot() as db:
        usage = db.all(
            "SELECT calls, priced_calls, input_tokens FROM usage_ledger "
            "WHERE org=? AND purpose='evaluation'",
            (ORG_A,),
        )
    assert usage == [{"calls": 1, "priced_calls": 1, "input_tokens": 5}]
    assert len(sent) == charged(sample) == 1
    assert attempts(sample, start) == [(sample.cases[-1], "first")]
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("step", ["next-slice", "report"])
@pytest.mark.parametrize(
    "damage",
    [
        "outcome",
        "automation",
        "abstention",
        "truth",
        "entry",
        "question",
        "answer",
        "critical",
        "subgroup",
        "usage",
        "probabilities",
        "case",
        "duplicate",
        "header",
        "models",
        "variant",
    ],
)
def test_a_saved_prefix_must_be_a_ledger_of_the_actual_cases(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, step: str, damage: str
) -> None:
    jobs = library(sample)
    job = sample.create().json()["id"]
    sent = meter(monkeypatch)
    start = reads(sample)
    if step == "next-slice":
        monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
        assert jobs.advance(ORG_A, job, reader="first")["done"] == 1
    else:
        _wait_for_report(jobs, job, monkeypatch)
    original = _saved(sample, job)
    count = original["done"]
    assert count == len(sent) == charged(sample) == len(attempts(sample, start))
    lines = json.loads(original["lines"])
    case = lines[0]
    header = json.loads(original["header"])
    if damage == "outcome":
        case["o"] = "UNKNOWN"
    elif damage == "automation":
        case.update(o="AUTO", r=None)
    elif damage == "abstention":
        case.update(o="ABSTAIN", r="billing")
    elif damage == "truth":
        case["q"]["destination"][0] = None
    elif damage == "entry":
        del case["q"]["destination"]
    elif damage == "question":
        case["q"]["unknown"] = case["q"]["destination"]
    elif damage == "answer":
        case["q"]["destination"].append("extra")
    elif damage == "critical":
        case["k"] = [0]
    elif damage == "subgroup":
        case["a"]["unrecorded"] = BODIES[0]
    elif damage == "usage":
        case["u"][1] = True
    elif damage == "probabilities":
        entry = case["q"]["destination"]
        entry[3] = [0.0] * len(entry[3])
    elif damage == "case":
        case["c"] = "0" * 32
    elif damage == "header":
        header["policy"]["risk_level"] += 1
    elif damage == "models":
        header["models"].append("unseen")
    elif damage == "variant":
        header["providers"]["screen"]["variant"] = "agent"
    raw = audit._canonical(lines)
    if damage == "duplicate":
        raw = raw.replace('"o":', '"o":"UNKNOWN","o":', 1)
    _set(sample, job, "lines", raw)
    _set(sample, job, "header", audit._canonical(header))
    answer = jobs.advance(ORG_A, job, reader="next")
    assert answer["state"] == "failed" and answer["done"] == count
    assert not _reports(sample) and all(body not in str(answer) for body in BODIES)
    assert count == len(sent) == charged(sample) == len(attempts(sample, start))
    assert sample.world.db.verify(notes=True)["ok"]


def test_comparison_only_serves_figures_from_the_committed_result(sample: Sample) -> None:
    jobs = library(sample)
    a, b = (sample.run(sample.create().json()["id"]).json() for _ in range(2))
    expected = compare_jobs(jobs, ORG_A, a["id"], b["id"])
    for row in _reports(sample):
        report = json.loads(row["report"])
        invented = {"accuracy": 1.0, "n": 999}
        report["comparison"] = {"baseline": invented, "local": invented, "findings": []}
        report["figures"] = {"accuracy": invented}
        with sample.world.db._db.session(exclusive=False) as db:
            db.all(
                "UPDATE eval_reports SET report=? WHERE id=?", (audit._canonical(report), row["id"])
            )
    historical = _reports(sample)
    assert compare_jobs(jobs, ORG_A, a["id"], b["id"]) == expected
    assert _reports(sample) == historical
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("field", ["models", "model", "policy", "hash", "latencies", "config"])
def test_first_slice_and_run_evidence_must_agree_even_without_a_variant_change(
    sample: Sample, field: str
) -> None:
    job = sample.run(sample.create().json()["id"]).json()["id"]
    saved = _saved(sample, job)
    header = json.loads(saved["header"])
    if field == "latencies":
        _set(sample, job, field, audit._canonical([123456] * saved["done"]))
    elif field == "config":
        _set(sample, job, field, '{"variants":{"screen":"agent"},"variants":{}}')
    else:
        if field == "model":
            header["providers"]["screen"]["model"] = "other"
        elif field == "models":
            header["models"].reverse()
        elif field == "policy":
            header["policy"]["governance"] = {"allow_auto": True, "reference_sha256": "a" * 64}
        else:
            header["cases"]["hash"] = "other"
        _set(sample, job, "header", audit._canonical(header))
    historical = _reports(sample)
    reply = sample.world.client.get(
        "/api/store/comparisons", params={"draft": job, "current": job}, headers=sample.headers
    )
    assert reply.status_code == 409 and "figures_draft" not in reply.json()
    assert _reports(sample) == historical


def test_later_slices_can_add_models_and_unlabelled_cases(
    sample: Sample, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.evals.corrections import jsonl
    from mendari.evals.ledger import Ledger

    # The first case fails input validation before any provider. A later case is
    # unlabelled but still belongs in outcome counts, and introduces both models.
    data = jsonl(
        [
            {"id": "blocked", "input": {}, "labels": {"destination": "billing"}},
            {"id": "ordinary", "input": {"message": {"body": "synthetic example"}}},
        ]
    )
    agent = _version(tmp_path, data)
    jobs = _jobs(sample, agent)
    job = jobs.create(ORG_A, by="a", agent=agent.id, dataset={"name": "test"})["id"]
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    assert jobs.advance(ORG_A, job)["done"] == 1
    assert not json.loads(_saved(sample, job)["header"])["models"]
    _wait_for_report(jobs, job, monkeypatch)

    def no_dispatch(*args: Any, **kwargs: Any) -> None:
        pytest.fail("a saved result must not need a provider")

    monkeypatch.setattr(jobs, "decision_for", no_dispatch)
    assert jobs.advance(ORG_A, job)["state"] == "done"
    historical = _reports(sample)
    assert len(Ledger.loads(historical[0]["ledger"].encode()).header["models"]) == 2
    figures = compare_jobs(jobs, ORG_A, job, job)["figures_draft"]
    assert figures["outcomes"]["BLOCK"]["n"] == 2
    assert figures["accuracy"]["n"] == 1
    assert _reports(sample) == historical


def test_deployment_choice_is_historical_but_cannot_change_during_a_job(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An empty variants map lets the deployment override a manifest default.
    alternate = JobStore(
        sample.agents,
        served=dict,
        decision_for=lambda a, p: Decision(a, providers={"screen": "agent"}, origin_cap=False),
    )
    finished, partial = (
        alternate.create(ORG_A, by="a", digest=sample.version, dataset={"id": sample.dataset})["id"]
        for _ in range(2)
    )
    _wait_for_report(alternate, finished, monkeypatch)
    ordinary = library(sample)
    assert ordinary.advance(ORG_A, finished, reader="reader")["state"] == "done"
    assert (
        compare_jobs(ordinary, ORG_A, finished, finished)["a"]["providers"]["screen"]["variant"]
        == "agent"
    )
    historical = _reports(sample)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    sent = meter(monkeypatch)
    start = reads(sample)
    assert alternate.advance(ORG_A, partial, reader="first")["done"] == 1
    assert ordinary.advance(ORG_A, partial, reader="next")["state"] == "failed"
    assert len(sent) == charged(sample) == 1
    assert attempts(sample, start) == [(sample.cases[-1], "first")]
    assert _reports(sample) == historical


@pytest.mark.parametrize("step", ["queued", "report"])
def test_even_an_empty_or_complete_slice_requires_consistent_latency_evidence(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    jobs = library(sample)
    job = sample.create().json()["id"]
    if step == "report":
        _wait_for_report(jobs, job, monkeypatch)
    _set(sample, job, "latencies", "[1]")
    sent = meter(monkeypatch)
    start = reads(sample)
    assert jobs.advance(ORG_A, job, reader="reader")["state"] == "failed"
    assert not sent and not charged(sample) and not attempts(sample, start)
    assert not _reports(sample)


def test_invalid_configuration_cannot_escape_the_refusal_response(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = sample.create().json()["id"]
    _set(sample, job, "config", "{")
    sent = meter(monkeypatch)
    start = reads(sample)
    reply = sample.run(job)
    assert reply.status_code == 409
    # The route reads the configuration to show the job before it can claim a slice.
    assert _saved(sample, job)["state"] == "queued"
    assert not sent and not charged(sample) and not attempts(sample, start)
    assert not _reports(sample)


def test_even_finite_individual_costs_must_make_a_representable_total(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = library(sample)
    job = sample.create().json()["id"]
    _wait_for_report(jobs, job, monkeypatch)
    lines = json.loads(_saved(sample, job)["lines"])
    for case in lines:
        case["u"][0] = 1e308
    _set(sample, job, "lines", audit._canonical(lines))
    sent = meter(monkeypatch)
    start = reads(sample)
    assert jobs.advance(ORG_A, job, reader="reader")["state"] == "failed"
    assert not sent and not attempts(sample, start) and not _reports(sample)


def test_a_later_slice_cannot_use_another_agent_with_the_same_settings(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, triage_agent: Agent
) -> None:
    jobs = library(sample)
    job = sample.create().json()["id"]
    start = reads(sample)
    sent = meter(monkeypatch)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    assert jobs.advance(ORG_A, job, reader="first")["done"] == 1
    assert sample.version != triage_agent.digest
    jobs.decision_for = lambda a, p: Decision(triage_agent, origin_cap=False)
    answer = jobs.advance(ORG_A, job, reader="next")
    assert answer["state"] == "failed" and answer["done"] == 1
    assert len(sent) == charged(sample) == 1
    assert attempts(sample, start) == [(sample.cases[-1], "first")]
    assert not _reports(sample)


def test_an_incomplete_prefix_is_never_published_as_a_full_job(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = library(sample)
    job = sample.create().json()["id"]
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    assert jobs.advance(ORG_A, job, reader="reader")["done"] == 1
    saved = _saved(sample, job)
    target = sample.agents.load(ORG_A, sample.version)
    with pytest.raises(StoreError) as refused:
        jobs._finish(ORG_A, saved, list(target.manifest.questions))
    assert refused.value.status == 409
    assert _saved(sample, job) == saved and not _reports(sample)
