# SPDX-License-Identifier: Apache-2.0
"""Follow real multipart bytes through the two store consumers on disposable SQLite."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from mendari import AuditStore, Decision, load_agent
from mendari.cli import main
from mendari.core import agent_store, clock, tenancy
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.phi import PhiPolicy
from mendari.errors import HubError
from mendari.evals import ledger
from mendari.evals.corrections import jsonl
from mendari.evals.store_jobs import JobStore
from mendari.hub import archive
from mendari.hub.registry import RegistryStore
from mendari.server.app import create_app
from tests.conftest import encrypt_mode, encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.support.data_lifetime_scan import inspect_store
from tests.test_agent_store import ORG_A, ORG_B, files_of, renamed
from tests.test_held_texts import MODES, of

AUTHOR = "synthetic-uploader-43"
NAME = "synthetic-lavender-53"
TEXT = "synthetic-pêche-28"
ATTACHED = "synthetic-thé-79"
IDS = ["synthetic-id-amethyst", "synthetic-id-topaz"]
GROUP = "synthetic-échantillon-".ljust(64, "x")
TAIL = "-synthetic-tail"


def _version(agents: AgentStore, base: Path) -> str:
    return agents.admit(ORG_A, files_of(renamed(base)), by="developer", source="upload").digest


def _stage(agents: AgentStore, raw: bytes, split: int) -> str:
    digest = hashlib.sha256(raw).hexdigest()
    made = agents.begin_upload(ORG_A, by=AUTHOR, size=len(raw), sha256=digest)
    upload = str(made["upload"])
    pieces = [raw[:split], raw[split:]]
    for n in (1, 0):  # physical arrival order differs from assembly order
        agents.add_part(ORG_A, upload, n, pieces[n])
    assert agents.uploaded(ORG_A, upload) == raw
    with pytest.raises(StoreError) as wrong:
        agents.uploaded(ORG_B, upload)
    assert wrong.value.status == 404
    with agents.store._db.snapshot() as db:
        assert db.all(
            "SELECT id, org, created_by, size, sha256 FROM store_uploads WHERE id = ?", (upload,)
        ) == [
            {"id": upload, "org": ORG_A, "created_by": AUTHOR, "size": len(raw), "sha256": digest}
        ]
        assert db.all(
            "SELECT upload_id, n, data FROM store_upload_parts WHERE upload_id = ? ORDER BY n",
            (upload,),
        ) == [{"upload_id": upload, "n": n, "data": part} for n, part in enumerate(pieces)]
    return upload


def _gone(agents: AgentStore, upload: str, status: int) -> None:
    with agents.store._db.snapshot() as db:
        assert not db.all("SELECT * FROM store_uploads WHERE id = ?", (upload,))
        assert not db.all("SELECT * FROM store_upload_parts WHERE upload_id = ?", (upload,))
        assert db.all("SELECT principal, state, status FROM idempotency_keys") == [
            {"principal": f"internal:upload:{upload}", "state": "committed", "status": status}
        ]
    with pytest.raises(StoreError) as missing:
        agents.uploaded(ORG_A, upload)
    assert missing.value.status == 404


@pytest.mark.parametrize("via", ["schedule", "command"])
def test_covered_expired_upload(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], via: str
) -> None:
    """The last uploader can leave. Retention still removes expired bytes, in batches."""
    from tests.test_hosted_data import CRON, sign_in_env

    encrypt_mode(monkeypatch)
    monkeypatch.setattr(agent_store, "STALE_BATCH", 1)
    old = "2000-01-01T00:00:00.000+00:00"
    raw = jsonl([{"input": message(TEXT)}])
    control = jsonl([{"input": message("another-synthetic-upload")}])
    marker = hashlib.sha256(raw).hexdigest()

    def purge() -> str:
        if via == "command":
            capsys.readouterr()
            assert main(["phi", "purge", "--days", "30", "--db", db_target]) == 0
            return capsys.readouterr().out
        sign_in_env(monkeypatch)
        monkeypatch.setenv("CRON_SECRET", CRON)
        with TestClient(create_app(db_path=db_target), base_url="https://mendari.test") as client:
            reply = client.get(
                "/api/internal/retention", headers={"authorization": f"Bearer {CRON}"}
            )
        assert reply.status_code == 200, reply.text
        return reply.text

    with encrypted_store(db_target) as store:
        agents = AgentStore(store)
        expired = _stage(agents, raw, 5)
        fresh = _stage(agents, control, 3)
        owned = _stage(agents, jsonl([{"input": message("owned-synthetic")}]), 3)
        other = agents.begin_upload(ORG_B, by=AUTHOR, size=len(raw), sha256=marker)["upload"]
        agents.add_part(ORG_B, other, 0, raw)
        lease = agents.claim_upload(ORG_A, owned, None)
        # Move just these uploads beyond their lifetime while a consumer still owns one.
        with store._db.session(exclusive=False, counter=True) as db:
            db.all(
                "UPDATE store_uploads SET created_at = ? WHERE id IN (?, ?, ?)",
                (old, expired, owned, other),
            )
            assert db.all("SELECT * FROM store_uploads WHERE id = ?", (expired,)) == [
                {
                    "id": expired,
                    "org": ORG_A,
                    "created_at": old,
                    "created_by": AUTHOR,
                    "sha256": marker,
                    "size": len(raw),
                }
            ]
            assert db.all(
                "SELECT upload_id, n, data FROM store_upload_parts WHERE upload_id = ? ORDER BY n",
                (expired,),
            ) == [
                {"upload_id": expired, "n": n, "data": value}
                for n, value in enumerate((raw[:5], raw[5:]))
            ]
        answer = purge()
        with store._db.snapshot() as db:
            assert {r["id"] for r in db.all("SELECT id FROM store_uploads")} == {fresh, owned}
            assert {r["upload_id"] for r in db.all("SELECT upload_id FROM store_upload_parts")} == {
                fresh,
                owned,
            }
        assert all(word not in answer for word in (expired, marker, AUTHOR, TEXT))
        if via == "schedule":
            assert json.loads(answer)["store_uploads"] == 2
        else:
            assert "2 temporary upload" in answer
        lease.release()
        purge()
        assert agents.uploaded(ORG_A, fresh) == control
    with encrypted_store(db_target) as current:
        with current._db.snapshot() as db:
            assert db.all("SELECT id FROM store_uploads") == [{"id": fresh}]
            assert db.all("SELECT upload_id FROM store_upload_parts") == [{"upload_id": fresh}] * 2
        assert not inspect_store(
            db_target, current.phi, {"text": TEXT, "digest": marker, "id": expired}
        )
        assert current.verify(notes=True)["ok"]


@pytest.mark.parametrize("cleanup", ["finish", "next_begin"])
def test_covered_rejected_upload(tmp_path: Path, db_target: str, cleanup: str) -> None:
    """A real schema refusal spends the upload. Its bytes still need a separate cleanup."""
    raw = jsonl([{"input": {"unknown": TEXT}}])
    control = jsonl([{"input": message("synthetic-sibling-90")}])

    def check(current: AuditStore) -> None:
        reader = AgentStore(current, scratch=tmp_path / "read")
        _gone(reader, upload, 422)
        assert reader.datasets(ORG_A) == []
        assert reader.uploaded(ORG_A, sibling) == control
        assert inspect_store(db_target, current.phi, marks) == {
            "id": ["idempotency_keys.principal"]
        }
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        version = _version(agents, tmp_path)
        upload = _stage(agents, raw, len(raw) // 2)
        if cleanup == "finish":
            sibling = _stage(agents, control, len(control) // 2)
        lease = agents.claim_upload(ORG_A, upload, None)
        with pytest.raises(StoreError, match="does not fit") as refused:
            agents.add_dataset(
                ORG_A,
                agents.uploaded(ORG_A, upload),
                by=AUTHOR,
                name=NAME,
                digest=version,
                lease=lease,
            )
        assert refused.value.status == 422
        lease.reject(None, refused.value.status)
        marks = {"text": TEXT, "id": upload, "sha": hashlib.sha256(raw).hexdigest()}
        assert inspect_store(db_target, store.phi, marks) == {
            "text": ["store_upload_parts.data"],
            "id": [
                "idempotency_keys.principal",
                "store_upload_parts.upload_id",
                "store_upload_parts.upload_id",
                "store_uploads.id",
            ],
            "sha": ["store_uploads.sha256"],
        }
        if cleanup == "finish":
            agents.finish_upload(ORG_A, upload)
        else:
            sibling = _stage(agents, control, len(control) // 2)
        check(store)
    with encrypted_store(db_target) as reopened:
        check(reopened)


@pytest.mark.parametrize("mode", ["off", "encrypt"])
def test_retained_uploaded_cases(tmp_path: Path, db_target: str, mode: str) -> None:
    """Duplicate inputs expose both case ids in the check report even when the body is sealed."""
    policy = MODES[mode]
    attachment = {
        "contentType": "application/json",
        "data": base64.b64encode(json.dumps({"text": ATTACHED}).encode()).decode(),
    }
    # A raw Unicode line separator is legal inside a string. Only LF ends an input record.
    comment = "synthetic\u2028annotation"
    cases = [
        {
            "id": key,
            "input": message(TEXT),
            "attributes": {"attachment": attachment, "comment": comment},
        }
        for key in IDS
    ]
    raw = "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases).encode()
    digest = hashlib.sha256(raw).hexdigest()
    original = {
        "text": TEXT,
        "child": ATTACHED,
        "first": IDS[0],
        "second": IDS[1],
        "comment": comment,
    }
    remains = {
        "text": ["store_datasets.data"],
        "child": ["store_datasets.data"],
        "comment": ["store_datasets.data"],
        "first": ["store_datasets.data", "store_datasets.report"],
        "second": ["store_datasets.data", "store_datasets.report"],
        "name": ["store_datasets.name", "store_datasets.report"],
        "digest": ["audit_events.payload", "store_datasets.report", "store_datasets.sha256"],
        "upload": ["idempotency_keys.principal"],
        "dataset": ["audit_events.decision_id", "audit_events.payload", "store_datasets.id"],
    }

    def retained(reader: AgentStore) -> None:
        assert reader.dataset_bytes(ORG_A, dataset) == (raw, NAME)
        assert reader.dataset_records(ORG_A, dataset) == cases
        assert reader.dataset(ORG_A, dataset) == made
        assert made["sealed"] == (mode == "encrypt") and made["sha256"] == digest
        report = made["report"]
        assert (report["dataset"], report["sha256"]) == (NAME, digest)
        assert report["duplicates"]["exact"] == {"count": 1, "listed": [IDS]}
        with pytest.raises(StoreError) as wrong:
            reader.dataset_records(ORG_B, dataset)
        assert wrong.value.status == 404
        (event,) = of(reader.store, f"store_dataset:{dataset}", "store_dataset.created")
        assert event["payload"]["dataset"] == dataset and event["payload"]["sha256"] == digest
        assert reader.store.verify(notes=True)["ok"]

    def cleaned(current: AuditStore) -> None:
        reader = AgentStore(current, scratch=tmp_path / "read")
        _gone(reader, upload, 201)
        retained(reader)
        assert inspect_store(db_target, current.phi, marks) == remains
        if mode == "encrypt":
            # A readable report still cannot answer for the retained cases.
            with pytest.raises(ValueError, match=r"unreadable.*store_datasets\.data"):
                inspect_store(db_target, PhiPolicy(), marks)

    with AuditStore(db_target, phi=policy) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        version = _version(agents, tmp_path)
        upload = _stage(agents, raw, raw.index("ê".encode()) + 1)
        assert inspect_store(db_target, policy, original) == {
            key: ["store_upload_parts.data"] for key in original
        }
        lease = agents.claim_upload(ORG_A, upload, None)
        made = agents.add_dataset(
            ORG_A, agents.uploaded(ORG_A, upload), by=AUTHOR, name=NAME, digest=version, lease=lease
        )
        dataset = made["id"]
        marks = {**original, "name": NAME, "digest": digest, "upload": upload, "dataset": dataset}
        retained(agents)
        both = {k: list(v) for k, v in remains.items()}
        for key in original:
            both[key].append("store_upload_parts.data")
        both["digest"].append("store_uploads.sha256")
        both["upload"].extend(["store_upload_parts.upload_id"] * 2 + ["store_uploads.id"])
        assert inspect_store(db_target, policy, marks) == both
        agents.finish_upload(ORG_A, upload)
        cleaned(store)
    with AuditStore(db_target, phi=policy) as reopened:
        cleaned(reopened)


def _jobs(agents: AgentStore) -> JobStore:
    return JobStore(
        agents,
        served=dict,
        decision_for=lambda agent, variants: Decision(agent, providers=dict(variants)),
    )


def _evaluate(agents: AgentStore, base: Path) -> tuple[str, str, str, bytes]:
    """Evaluate an uploaded dataset with the fixture's declared channel subgroup, offline."""
    version = _version(agents, base)
    raw = jsonl(
        [
            {
                "id": IDS[0],
                "input": message(TEXT),
                "labels": {"destination": "nurse"},
                "attributes": {"channel": GROUP + TAIL},
            },
            {
                "id": IDS[1],
                "input": message("synthetic sibling"),
                "attributes": {"channel": "portal"},
            },
        ]
    )
    upload = _stage(agents, raw, len(raw) // 2)
    lease = agents.claim_upload(ORG_A, upload, None)
    made = agents.add_dataset(
        ORG_A, agents.uploaded(ORG_A, upload), by=AUTHOR, name=NAME, digest=version, lease=lease
    )
    agents.finish_upload(ORG_A, upload)
    assert made["sealed"] and agents.dataset_bytes(ORG_A, made["id"]) == (raw, NAME)
    jobs = _jobs(agents)
    state = jobs.create(ORG_A, by=AUTHOR, digest=version, dataset={"id": made["id"]})
    assert state["state"] == "queued"
    for _ in range(2):
        state = jobs.advance(ORG_A, state["id"], reader="reader")
        if state["state"] == "done":
            break
    assert state["state"] == "done" and state["done"] == 2 and state["report_id"]
    return version, made["id"], state["id"], raw


def test_retained_subgroup(tmp_path: Path, db_target: str) -> None:
    """A subgroup is copied to plain JSON, including a dynamic report key."""

    def history(current: AuditStore) -> None:
        agents = AgentStore(current, scratch=tmp_path / "read")
        job = _jobs(agents).job(ORG_A, job_id)
        assert job["id"] == job_id and job["digest"] == version
        assert job["dataset"] == {"id": dataset} and job["dataset_sha256"] == digest
        assert job["report_id"] == saved["id"]
        with current._db.snapshot() as db:
            assert db.all("SELECT id, dataset, report, ledger FROM eval_reports") == [saved]
            (row,) = db.all("SELECT header FROM store_jobs WHERE id = ?", (job_id,))
        header = lifetime.parse(row["header"])
        assert header["dataset"]["name"] == NAME and header["dataset"]["sha256"] == digest
        with tenancy.acting_for(ORG_B):
            assert not current.reports()
        with tenancy.acting_for(ORG_A):
            (report,) = current.reports()
        assert saved["dataset"] == NAME and lifetime.parse(saved["report"]) == report
        assert report["run"]["id"] == saved["id"] and report["run"]["job"] == job_id
        assert report["subgroups"]["channel"][GROUP]["n"] == 1
        assert [miss["case"] for miss in report["misclassified"]] == [hashed]
        kept = ledger.Ledger.loads(saved["ledger"].encode())
        assert kept.cases[0]["c"] == hashed and kept.cases[0]["a"] == {"channel": GROUP}
        assert report["ledger"]["id"] == kept.id
        assert inspect_store(db_target, current.phi, markers) == {
            "prefix": ["eval_reports.ledger", "eval_reports.report", "store_datasets.data"],
            "suffix": ["store_datasets.data"],
            "input": ["store_datasets.data"],
            "id": ["store_datasets.data"],
            "hashed": ["eval_reports.ledger", "eval_reports.report"],
            "name": [
                "eval_reports.dataset",
                "eval_reports.ledger",
                "eval_reports.report",
                "store_datasets.name",
                "store_datasets.report",
                "store_jobs.header",
            ],
        }
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        version, dataset, job_id, raw = _evaluate(agents, tmp_path)
        digest = hashlib.sha256(raw).hexdigest()
        hashed = ledger.case_hash(ledger.case_key(raw), IDS[0])
        markers = {
            "prefix": GROUP,
            "suffix": TAIL,
            "input": TEXT,
            "id": IDS[0],
            "hashed": hashed,
            "name": NAME,
        }
        with store._db.snapshot() as db:
            (saved,) = db.all("SELECT id, dataset, report, ledger FROM eval_reports")
        history(store)
        withdrawn = agents.withdraw(ORG_A, version, by="author")
        assert (
            agents.purge(now=datetime.fromisoformat(withdrawn["state_at"]) + timedelta(days=31)) > 0
        )
        assert agents.verify()["files"] == 0
        history(store)
    with encrypted_store(db_target) as reopened:
        assert AgentStore(reopened, scratch=tmp_path / "read").verify()["files"] == 0
        history(reopened)


def test_a_truncated_evaluation_ledger_cannot_pass_as_clear(tmp_path: Path, db_target: str) -> None:
    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        _evaluate(agents, tmp_path)
        assert (
            "eval_reports.ledger"
            in inspect_store(db_target, store.phi, {"prefix": GROUP})["prefix"]
        )
        with store._db.session(exclusive=True) as db:
            (row,) = db.all("SELECT ledger FROM eval_reports")
            db.all("UPDATE eval_reports SET ledger = ?", (row["ledger"].splitlines()[0],))
        with pytest.raises(ValueError, match=r"unreadable.*eval_reports\.ledger"):
            inspect_store(db_target, store.phi, {"prefix": GROUP})


@pytest.mark.parametrize("mode", ["off", "encrypt"])
def test_a_substituted_dataset_is_not_proof_of_absence(
    tmp_path: Path, db_target: str, mode: str
) -> None:
    policy = MODES[mode]
    with AuditStore(db_target, phi=policy) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        version = _version(agents, tmp_path)
        raw = jsonl([{"input": message(TEXT)}])
        made = agents.add_dataset(ORG_A, raw, by=AUTHOR, name=NAME, digest=version)
        assert inspect_store(db_target, policy, {"text": TEXT}) == {"text": ["store_datasets.data"]}
        # Valid JSON Lines, same row count and length, even an authentic seal.
        alternate = raw.decode().replace("synthetic", "different")
        damaged = policy.seal("dataset", alternate, made["id"]) if made["sealed"] else alternate
        with store._db.session(exclusive=True) as db:
            db.all("UPDATE store_datasets SET data = ?", (damaged,))
        with pytest.raises(ValueError, match=r"unreadable.*store_datasets\.data"):
            inspect_store(db_target, policy, {"text": TEXT})


@pytest.mark.parametrize("millisecond", [0, 123])
def test_retained_withdrawal(tmp_path: Path, db_target: str, millisecond: int) -> None:
    """An admitted archive becomes files. Another owner still needs one of those files."""
    root = renamed(tmp_path)
    filename = "synthetic-private-file.md"
    private = "synthetic-private-content-65"
    shared = "synthetic-common-content-82"
    (root / filename).write_text(private)
    (root / "common.md").write_text(shared)
    (root / "CHANGELOG.md").unlink()  # no more files than the suite's largest agent has
    agent = load_agent(root)
    key = Ed25519PrivateKey.generate()
    raw = archive.build(agent, key)
    private_sha = hashlib.sha256(private.encode()).hexdigest()
    shared_sha = hashlib.sha256(shared.encode()).hexdigest()
    reason = "synthetic withdrawal message"
    marks = {
        "private": private,
        "shared": shared,
        "path": filename,
        "reason": reason,
        "private_sha": private_sha,
        "shared_sha": shared_sha,
    }

    def history(reader: AgentStore) -> None:
        version = reader.version(ORG_A, made.digest)
        assert version["state"] == "withdrawn" and version["id"] == made.id
        assert version["state_at"] == stamp.isoformat(timespec="milliseconds")
        assert version["digest"] == made.digest and version["files"] == made.row["files"]
        (withdrawn,) = of(reader.store, f"store_version:{made.id}", "store_version.withdrawn")
        assert withdrawn["payload"]["reason"] == reason
        assert withdrawn["payload"]["digest"] == made.digest

    def at_boundary(current: AuditStore) -> None:
        reader = AgentStore(current, scratch=tmp_path / "read")
        history(reader)
        assert reader.files(ORG_A, made.digest)[filename] == private.encode()
        assert inspect_store(db_target, current.phi, marks) == {
            **before,
            "reason": ["audit_events.payload"],
        }
        assert current.verify(notes=True)["ok"] and reader.verify()["ok"]

    def purged(current: AuditStore) -> None:
        reader = AgentStore(current, scratch=tmp_path / "read")
        history(reader)
        _gone(reader, upload, 201)
        assert inspect_store(db_target, current.phi, marks) == {
            "path": ["store_versions.files"],
            "private_sha": ["store_versions.files"],
            "shared": ["store_files.data"],
            "shared_sha": ["store_files.sha256", "store_versions.files", "store_versions.files"],
            "reason": ["audit_events.payload"],
        }
        with pytest.raises(StoreError) as gone:
            reader.files(ORG_A, made.digest)
        assert gone.value.status == 410
        assert reader.files(ORG_B, other.digest)["common.md"] == shared.encode()
        with current._db.snapshot() as db:
            assert db.all(
                "SELECT sha256, data FROM store_files WHERE sha256 IN (?, ?)",
                (private_sha, shared_sha),
            ) == [{"sha256": shared_sha, "data": shared.encode()}]
        verified = reader.verify()
        assert verified["ok"] and verified["freed"] == verified["versions"] == 1
        assert current.verify(notes=True)["ok"]

    stamp = datetime(2026, 7, 10, 12, 0, 0, millisecond * 1000, UTC)
    with (
        clock.override(utc=lambda: stamp, monotonic=time.monotonic, chain_uses_clock=True),
        encrypted_store(db_target) as store,
    ):
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        agents.add_key(ORG_A, archive.public_pem(key.public_key()).decode(), by=AUTHOR)
        upload = _stage(agents, raw, len(raw) // 2)
        assert inspect_store(db_target, store.phi, marks) == {
            name: ["store_upload_parts.data"] for name in marks if name != "reason"
        }
        lease = agents.claim_upload(ORG_A, upload, None)
        verified = archive.verify(agents.uploaded(ORG_A, upload), agents.trusted(ORG_A))
        made = agents.admit(
            ORG_A,
            verified.files,
            by=AUTHOR,
            source="upload",
            author_key=verified.key_id,
            expect_digest=verified.manifest["digest"],
            lease=lease,
        )
        agents.finish_upload(ORG_A, upload)
        _gone(agents, upload, 201)
        assert agents.files(ORG_A, made.digest)[filename] == private.encode()
        other_files = files_of(renamed(tmp_path, f"{ORG_B}/inbox-router"))
        other_files["common.md"] = shared.encode()
        other = agents.admit(ORG_B, other_files, by="other", source="upload")
        assert agents.files(ORG_B, other.digest)["common.md"] == shared.encode()
        before = {
            "private": ["store_files.data"],
            "path": ["store_versions.files"],
            "private_sha": ["store_files.sha256", "store_versions.files"],
            "shared": ["store_files.data"],
            "shared_sha": ["store_files.sha256", "store_versions.files", "store_versions.files"],
        }
        assert inspect_store(db_target, store.phi, marks) == before
        answer = agents.withdraw(ORG_A, made.digest, by="operator", reason=reason)
        history(agents)
        at = datetime.fromisoformat(answer["state_at"])
        assert at == stamp
        assert agents.purge(now=at + timedelta(days=29)) == 0
        boundary = at + timedelta(days=30)
        assert agents.purge(now=boundary - timedelta(milliseconds=1)) == 0
        assert inspect_store(db_target, store.phi, marks) == {
            **before,
            "reason": ["audit_events.payload"],
        }
        assert agents.purge(now=boundary) == 0
        at_boundary(store)
    with encrypted_store(db_target) as later:
        at_boundary(later)
        agents = AgentStore(later, scratch=tmp_path / "read")
        # By the following tick both the private file and manifest have gone.
        assert agents.purge(now=boundary + timedelta(milliseconds=1)) == 2
        purged(later)
        assert agents.purge(now=at + timedelta(days=31)) == 0
    with encrypted_store(db_target) as reopened:
        purged(reopened)


def test_retained_registry_deletion(tmp_path: Path, db_target: str) -> None:
    """A registry has a separate deletion path for its version archive and public metadata."""
    summary = "Synthetic summary apricot"
    member = "synthetic-archive-only-35"
    note = "synthetic review note indigo"
    reason = "synthetic removal reason amber"
    reviewer = "synthetic-reviewer-copper"
    root = renamed(tmp_path, "synthetic-publisher/router", {"summary": summary})
    (root / "CHANGELOG.md").write_text(member)
    agent = load_agent(root)
    key = Ed25519PrivateKey.generate()
    raw = archive.build(agent, key)
    digest = hashlib.sha256(raw).hexdigest()
    version = ("synthetic-publisher", "router", agent.version)
    subject = f"{agent.id}@{agent.version}"
    markers = {
        "summary": summary,
        "member": member,
        "note": note,
        "reviewer": reviewer,
        "reason": reason,
    }

    def history(current: RegistryStore) -> None:
        shown = current.version(*version)
        assert shown["summary"] == summary and shown["archive_sha256"] == digest
        assert shown["checked"]["review"]["note"] == note
        assert shown["checked"]["review"]["reviewer"] == reviewer
        with current._db.snapshot() as db:
            assert db.all("SELECT metadata, archive_sha256 FROM hub_versions") == [original]
            assert db.all("SELECT id, reviewer, note FROM hub_reviews") == [review]
            rows = db.all(
                "SELECT event, subject, payload FROM hub_events WHERE event = 'agent.reviewed'"
            )
        (event,) = rows
        assert event["subject"] == subject
        assert lifetime.parse(event["payload"])["review_id"] == review["id"]
        assert current.verify()["ok"]

    def deleted(current: RegistryStore) -> None:
        history(current)
        with pytest.raises(HubError) as refused:
            current.archive(digest)
        assert refused.value.status == 404
        assert current.version(*version)["deleted"]["reason"] == reason
        with current._db.snapshot() as db:
            assert not db.all("SELECT * FROM hub_archives")
            (row,) = db.all("SELECT payload FROM hub_events WHERE event = 'agent.deleted'")
            event = lifetime.parse(row["payload"])
        assert event["archive_removed"] and event["archive_sha256"] == digest
        assert inspect_store(db_target, PhiPolicy(), markers) == {
            "summary": ["hub_versions.metadata"],
            "note": ["hub_events.payload", "hub_reviews.note"],
            "reviewer": ["hub_events.payload", "hub_reviews.reviewer"],
            "reason": ["hub_deletions.reason", "hub_events.payload"],
        }

    with RegistryStore(db_target) as registry:
        registry.claim(version[0], org=ORG_A, by=AUTHOR)
        registry.add_key(version[0], archive.public_pem(key.public_key()).decode(), by=AUTHOR)
        registry.publish(*version, raw, by=AUTHOR)
        registry.decide_claim(version[0], approve=True, by="operator")
        registry.review(*version, risk_level=1, reviewer=reviewer, note=note)
        assert registry.archive(digest) == raw
        with registry._db.snapshot() as db:
            (original,) = db.all("SELECT metadata, archive_sha256 FROM hub_versions")
            (review,) = db.all("SELECT id, reviewer, note FROM hub_reviews")
        assert original["archive_sha256"] == digest
        assert lifetime.parse(original["metadata"])["summary"] == summary
        assert review["note"] == note and review["reviewer"] == reviewer
        history(registry)
        assert inspect_store(db_target, PhiPolicy(), markers) == {
            "member": ["hub_archives.data"],
            "summary": ["hub_archives.data", "hub_versions.metadata"],
            "note": ["hub_events.payload", "hub_reviews.note"],
            "reviewer": ["hub_events.payload", "hub_reviews.reviewer"],
        }
        registry.delete(*version, reason=reason, by="operator")
        deleted(registry)
    with RegistryStore(db_target) as reopened:
        deleted(reopened)
