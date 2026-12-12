# SPDX-License-Identifier: Apache-2.0
"""A declared dataset may not contain a correction. A report needs its own original evidence."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, Decision, load_agent
from mendari.core import audit, site_cases
from mendari.core.agent_store import StoreError
from mendari.errors import StoreBusy
from mendari.evals import store_jobs
from mendari.evals.corrections import FORMAT, jsonl
from mendari.evals.store_jobs import JobStore, compare_jobs
from tests.test_agent_store import files_of, renamed
from tests.test_improvement_accounting import meter
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_store_improvement import BODIES, ORG_A
from tests.test_store_improvement import world as world


def _version(tmp_path: Path, raw: bytes) -> Agent:
    root = renamed(
        tmp_path, f"{ORG_A}/legacy", {"evaluation.datasets.improvement": "data/test.jsonl"}
    )
    (root / "data/test.jsonl").write_bytes(raw)
    return load_agent(root)


def _jobs(sample: Sample, agent: Agent) -> JobStore:
    return JobStore(
        sample.agents,
        served=lambda: {agent.id: agent},
        decision_for=lambda a, p: Decision(a, origin_cap=False),
    )


def _original(sample: Sample) -> bytes:
    return sample.agents.dataset_bytes(ORG_A, sample.dataset)[0]


def _reports(sample: Sample) -> list[dict[str, Any]]:
    with sample.world.db._db.snapshot() as db:
        return db.all("SELECT * FROM eval_reports ORDER BY id")


def _wait_for_report(jobs: JobStore, job: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("lock")

    with monkeypatch.context() as patch, pytest.raises(StoreBusy):
        patch.setattr(JobStore, "_finish", busy)
        jobs.advance(ORG_A, job, reader="reviewer")
    kept = jobs.job(ORG_A, job)
    assert kept["done"] == kept["total"] > 0 and kept["report_id"] is None


@pytest.mark.parametrize("marker", ["correction", "feedback", "format", "duplicate"])
def test_version_admission_edits_and_job_creation_refuse_a_marked_case_among_ordinary_ones(
    sample: Sample, tmp_path: Path, marker: str
) -> None:
    ordinary = {"input": {"message": {"body": "synthetic"}}, "provenance": {"source": "lab"}}
    marked = _original(sample)
    if marker == "feedback":
        marked = jsonl([{**ordinary, "attributes": {site_cases.EXPORTED_BY: site_cases.EXPORT}}])
        marked = marked.replace(b"exported_by", b"exported_\\u0062y")
    if marker == "format":
        marked = jsonl([{**ordinary, "format": FORMAT}])
    if marker == "duplicate":
        marked = marked.split(b"\n", 1)[0][:-1] + b', "provenance": {}}\n'
    raw = jsonl([ordinary]) + marked
    agent = _version(tmp_path, raw)
    files = files_of(agent.root)
    with sample.world.db._db.snapshot() as db:
        before = db.all("SELECT sha256 FROM store_files ORDER BY sha256")
    for write in (sample.agents.put, sample.agents.admit):
        with pytest.raises(StoreError) as refused:
            write(ORG_A, files, by="author", source="upload")
        assert all(body not in str(refused.value) for body in BODIES)
    reply = sample.world.client.post(
        f"/api/store/versions/{sample.version}/edits",
        headers=sample.headers,
        json={"files": [{"path": "data/test.jsonl", "content": raw.decode()}]},
    )
    assert reply.status_code in (409, 422) and all(body not in reply.text for body in BODIES)
    with pytest.raises(StoreError):
        _jobs(sample, agent).create(
            ORG_A, by="author", agent=agent.id, dataset={"name": "improvement"}
        )
    with sample.world.db._db.snapshot() as db:
        assert not db.all("SELECT id FROM store_jobs")
        assert db.all("SELECT sha256 FROM store_files ORDER BY sha256") == before
    assert [v["digest"] for v in sample.agents.versions(ORG_A)] == [sample.version]


def test_a_legacy_stored_declaration_is_checked_again_before_read_or_dispatch(
    sample: Sample, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate the old admission boundary, keeping the genuine version row, files and event.
    agent = _version(tmp_path, _original(sample))
    files = files_of(agent.root)
    listed = [
        {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for path, data in sorted(files.items())
    ]
    old = sample.agents._insert(
        ORG_A,
        agent,
        files,
        listed,
        [],
        by="author",
        source="upload",
        parent=None,
        copied_from=None,
    )
    sample.erase()
    sent = meter(monkeypatch)
    for read in (sample.agents.files, sample.agents.load):
        with pytest.raises(StoreError):
            read(ORG_A, old.digest)
    response = sample.world.client.get(
        f"/api/store/versions/{old.digest}/file",
        params={"path": "data/test.jsonl"},
        headers=sample.headers,
    )
    assert response.status_code == 409 and all(body not in response.text for body in BODIES)
    with pytest.raises(StoreError):
        _jobs(sample, agent).create(ORG_A, by="author", digest=old.digest, dataset={"name": "test"})
    assert not sent and sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("step", ["slice", "report", "comparison"])
def test_the_same_name_bytes_and_count_cannot_replace_a_reviewed_reference(
    sample: Sample, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    raw = _original(sample)
    target = _version(tmp_path, raw)
    jobs = _jobs(sample, target)
    job = jobs.create(ORG_A, by="author", agent=target.id, dataset={"id": sample.dataset})["id"]
    if step == "report":
        _wait_for_report(jobs, job, monkeypatch)
    elif step == "comparison":
        assert jobs.advance(ORG_A, job, reader="reader")["state"] == "done"
        control = sample.run(sample.create().json()["id"]).json()["id"]
        assert compare_jobs(jobs, ORG_A, job, control)["dataset"]["paired"] == len(sample.cases)
    if step != "comparison":
        sample.erase()
    reports = _reports(sample)
    sent = meter(monkeypatch)
    with sample.world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET dataset=? WHERE id=?", ('{"name":"improvement"}', job))
    if step == "comparison":
        # One genuine, live id on the opposite side must not conceal the substitution.
        for first, second in ((job, control), (control, job), (job, job)):
            with pytest.raises(StoreError) as refused:
                compare_jobs(jobs, ORG_A, first, second)
            assert refused.value.status == 409
        sample.erase()
        with pytest.raises(StoreError):
            compare_jobs(jobs, ORG_A, job, job)
    else:
        assert jobs.advance(ORG_A, job)["state"] == "failed"
    assert not sent and _reports(sample) == reports
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("total", [2, 3])
def test_legitimate_named_evaluation_and_an_old_extra_key_still_work(
    sample: Sample, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, total: int
) -> None:
    monkeypatch.setattr(store_jobs, "MAX_CASES", total)
    records = [
        {
            "id": str(i),
            "input": {"message": {"body": "synthetic"}},
            "provenance": {"destination": {"source": "synthetic"}},
        }
        for i in range(3)
    ]
    agent = _version(tmp_path, jsonl(records))
    files = files_of(agent.root)
    # The file check must leave unrelated text, non-case JSON and ordinary
    # validation errors alone even when a file mentions a marker's key.
    files["notes.txt"] = b'notes\n{"format":"example"}\n{incomplete\n'
    stored = sample.agents.admit(ORG_A, files, source="upload", by="author")
    jobs = _jobs(sample, agent)
    with pytest.raises(StoreError, match="declares no dataset"):
        jobs.create(ORG_A, by="author", digest=stored.digest, dataset={"name": "missing"})
    job = jobs.create(ORG_A, by="author", digest=stored.digest, dataset={"name": "improvement"})
    with sample.world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_jobs SET dataset=? WHERE id=?",
            ('{"name":"improvement","label":"nightly"}', job["id"]),
        )
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    for n in range(1, total + 1):
        assert jobs.advance(ORG_A, job["id"])["done"] == n
    report = json.loads(_reports(sample)[0]["report"])
    assert report["dataset"]["n"] == 3
    assert report["dataset"]["limit"] == (2 if total == 2 else None)
    assert compare_jobs(jobs, ORG_A, job["id"], job["id"])["dataset"]["paired"] == total
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("change", ["too-many", "too-few", "later-copy", "order", "check"])
def test_report_retry_needs_the_original_count_and_a_source_older_than_the_job(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    jobs = _jobs(sample, sample.agents.load(ORG_A, sample.version))
    job = sample.create().json()["id"]
    _wait_for_report(jobs, job, monkeypatch)
    if change == "later-copy":
        newer = sample.agents.add_dataset(
            ORG_A,
            _original(sample),
            name="improvement",
            by="author",
            digest=sample.version,
            kind="improvement",
        )
        with sample.world.db._db.session(exclusive=False) as db:
            db.all(
                "UPDATE store_jobs SET dataset=? WHERE id=?", (json.dumps({"id": newer["id"]}), job)
            )
    elif change == "order":
        with sample.world.db._db.session(exclusive=False) as db:
            saved = db.one("SELECT lines FROM store_jobs WHERE id=?", (job,))
            assert saved
            lines = json.loads(saved["lines"])
            db.all("UPDATE store_jobs SET lines=? WHERE id=?", (audit._canonical(lines[::-1]), job))
    elif change == "check":
        _damage_check(sample)
    else:
        n = len(sample.cases) + (1 if change == "too-many" else -1)
        with sample.world.db._db.session(exclusive=False) as db:
            db.all("UPDATE store_jobs SET dataset_cases=? WHERE id=?", (n, job))
    assert jobs.advance(ORG_A, job, reader="reader")["state"] == "failed"
    assert not _reports(sample)


def _damage_check(sample: Sample) -> None:
    report = sample.agents.dataset(ORG_A, sample.dataset)["report"]
    report["cases"] += 1
    with sample.world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_datasets SET report=? WHERE id=?",
            (audit._canonical(report), sample.dataset),
        )


@pytest.mark.parametrize(
    "change",
    [
        "job-count",
        "job-header",
        "job-author",
        "check",
        "duplicate",
        "result",
        "result-digest",
        "ledger-digest",
        "ledger-count",
        "dataset-count",
        "dataset-digest",
        "dataset-name",
        "report-id",
        "report-event",
        "row-name",
        "ledger-line",
        "ledger-header",
        "rewritten-pair",
    ],
)
def test_each_compared_side_must_agree_with_its_own_recorded_evidence(
    sample: Sample, change: str
) -> None:
    first, other = (sample.run(sample.create().json()["id"]).json() for _ in range(2))
    key = first["report_id"]
    with sample.world.db._db.session(exclusive=False) as db:
        row = db.one("SELECT report, ledger FROM eval_reports WHERE id=?", (key,))
        assert row
        report = json.loads(row["report"])
        if change == "job-count":
            db.all("UPDATE store_jobs SET dataset_cases=dataset_cases+1 WHERE id=?", (first["id"],))
        elif change == "job-author":
            db.all("UPDATE store_jobs SET created_by='different' WHERE id=?", (first["id"],))
        elif change == "check":
            _damage_check(sample)
        elif change == "duplicate":
            duplicate = '{"id":"wrong","id":' + json.dumps(sample.dataset) + "}"
            db.all("UPDATE store_jobs SET dataset=? WHERE id=?", (duplicate, first["id"]))
        elif change == "job-header":
            db.all("UPDATE store_jobs SET header='{}' WHERE id=?", (first["id"],))
        elif change == "result":
            report["decisions"]["automation"]["n"] += 1
        elif change == "result-digest":
            report["result_sha256"] = "sha256:" + "0" * 64
        elif change == "ledger-digest":
            report["ledger"]["id"] = "sha256:" + "0" * 64
        elif change == "ledger-count":
            report["ledger"]["cases"] += 1
        elif change == "dataset-count":
            report["dataset"]["n"] += 1
        elif change == "dataset-digest":
            report["dataset"]["sha256"] = "0" * 64
        elif change == "dataset-name":
            report["dataset"]["name"] = "test"
        elif change == "report-id":
            report["run"]["id"] = other["report_id"]
        elif change == "report-event":
            db.all("UPDATE audit_events SET payload='{}' WHERE decision_id=?", (f"eval:{key}",))
        elif change == "row-name":
            db.all("UPDATE eval_reports SET dataset='test' WHERE id=?", (key,))
        else:
            from mendari.evals.ledger import Ledger
            from mendari.evals.result import result_from_ledger, result_sha256

            ledger = Ledger.loads(row["ledger"].encode())
            if change == "ledger-header":
                ledger.header["dataset"]["n"] += 1
            else:
                ledger.cases[0]["u"][1] += 1
            db.all("UPDATE eval_reports SET ledger=? WHERE id=?", (ledger.dumps().decode(), key))
            if change == "rewritten-pair":
                result = result_from_ledger(ledger)
                report = {**result, "run": report["run"], "result_sha256": result_sha256(result)}
        db.all("UPDATE eval_reports SET report=? WHERE id=?", (audit._canonical(report), key))
    before = _reports(sample)
    for draft, current in ((first, other), (other, first)):
        reply = sample.world.client.get(
            "/api/store/comparisons",
            params={"draft": draft["id"], "current": current["id"]},
            headers=sample.headers,
        )
        assert reply.status_code == 409, (change, reply.status_code)
        assert "changed" not in reply.json() and "figures_draft" not in reply.json()
        assert all(body not in reply.text for body in BODIES)
    assert _reports(sample) == before


def test_a_conflicting_old_reference_cannot_choose_a_name_over_a_reviewed_id(
    sample: Sample, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _version(tmp_path, jsonl([{"input": {"message": {"body": "ordinary"}}}]))
    jobs = _jobs(sample, agent)
    job = jobs.create(ORG_A, by="author", agent=agent.id, dataset={"name": "test"})
    with sample.world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_jobs SET dataset=? WHERE id=?",
            (json.dumps({"name": "test", "id": sample.dataset}), job["id"]),
        )
    sent = meter(monkeypatch)
    assert jobs.advance(ORG_A, job["id"], reader="reviewer")["state"] == "failed"
    assert not sent and not _reports(sample)


@pytest.mark.parametrize("damage", ["broken-check", "truncated-answer", "invalid-first-count"])
def test_an_unreadable_report_retry_is_refused_without_rerunning_cases(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    jobs = _jobs(sample, sample.agents.load(ORG_A, sample.version))
    job = sample.create().json()["id"]
    _wait_for_report(jobs, job, monkeypatch)
    sent = meter(monkeypatch)
    with sample.world.db._db.session(exclusive=False) as db:
        if damage == "broken-check":
            db.all("UPDATE store_datasets SET report='{' WHERE id=?", (sample.dataset,))
        else:
            saved = db.one("SELECT header, lines FROM store_jobs WHERE id=?", (job,))
            assert saved
            if damage == "invalid-first-count":
                header = json.loads(saved["header"])
                header["cases"]["n"] = False
                db.all("UPDATE store_jobs SET header=? WHERE id=?", (audit._canonical(header), job))
            else:
                lines = json.loads(saved["lines"])
                lines[0]["q"]["destination"] = []
                db.all("UPDATE store_jobs SET lines=? WHERE id=?", (audit._canonical(lines), job))
    reply = sample.run(job)
    assert reply.status_code == 200 and reply.json()["state"] == "failed"
    assert not sent and not _reports(sample)
    assert all(body not in reply.text for body in BODIES)


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("target", '{"digest":"changed","id":"another"}'),
        ("dataset", '{"id":[]}'),
        ("header", "[]"),
        ("header", '{"cases":{"n":1},"dataset":{},"agent":{}}'),
    ],
)
def test_invalid_reference_types_and_headers_never_display_compared_figures(
    sample: Sample, field: str, invalid: str
) -> None:
    job = sample.run(sample.create().json()["id"]).json()["id"]
    with sample.world.db._db.session(exclusive=False) as db:
        db.all(f"UPDATE store_jobs SET {field}=? WHERE id=?", (invalid, job))
    reply = sample.world.client.get(
        "/api/store/comparisons", params={"draft": job, "current": job}, headers=sample.headers
    )
    assert reply.status_code == 409 and "changed" not in reply.json()


def test_a_missing_or_unreadable_ledger_is_never_replaced_with_the_report(
    sample: Sample,
) -> None:
    job = sample.run(sample.create().json()["id"]).json()
    # SQLite permits a non-text value even in a TEXT column.
    damaged: list[bytes | None] = [None]
    if sample.world.db.backend == "sqlite":
        damaged.append(b"damaged")
    for value in damaged:
        with sample.world.db._db.session(exclusive=False) as db:
            db.all("UPDATE eval_reports SET ledger=? WHERE id=?", (value, job["report_id"]))
        reply = sample.world.client.get(
            "/api/store/comparisons",
            params={"draft": job["id"], "current": job["id"]},
            headers=sample.headers,
        )
        assert reply.status_code == 409 and "figures_current" not in reply.json()


def test_an_ordinary_upload_needs_finished_jobs_and_never_supplies_proposals(
    sample: Sample,
) -> None:
    raw = b"\n" + jsonl([{"input": {"message": {"body": "ordinary"}}}]) + b" \r\n"
    upload = sample.agents.add_dataset(
        ORG_A, raw, name="improvement", by="author", digest=sample.version
    )
    assert upload["cases"] == 1 and upload["kind"] == "upload"
    rejected = sample.world.client.get(
        f"/api/store/versions/{sample.version}/proposed-tests",
        params={"dataset": upload["id"]},
        headers=sample.headers,
    )
    assert rejected.status_code == 422 and "cases" not in rejected.json()
    jobs = _jobs(sample, sample.agents.load(ORG_A, sample.version))
    first, pending = (
        jobs.create(ORG_A, by="author", digest=sample.version, dataset={"id": upload["id"]})
        for _ in range(2)
    )
    done = jobs.advance(ORG_A, first["id"])
    assert done["state"] == "done"
    for a, b in ((done, pending), (pending, done)):
        with pytest.raises(StoreError, match="has not finished") as refused:
            compare_jobs(jobs, ORG_A, a["id"], b["id"])
        assert refused.value.status == 409
    assert jobs.job(ORG_A, pending["id"]) == pending
    assert sample.agents.dataset_bytes(ORG_A, upload["id"]) == (raw, "improvement")
