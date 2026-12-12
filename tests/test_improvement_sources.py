# SPDX-License-Identifier: Apache-2.0
"""A correction stays usable only while its reviewed input is still available (ADR-0041)."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision
from mendari.core import tenancy
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.phi import PhiPolicy, key_id
from mendari.evals.corrections import corrections_dataset, jsonl
from tests.conftest import INPUT_HASH_KEY, PHI_KEY, encrypted_store, message
from tests.test_agent_store import ORG_A, ORG_B, files_of, renamed

MARKER = "synthetic-amber"
REVIEWER = "reviewer@example.invalid"


@dataclass
class Cases:
    agents: AgentStore
    org: str
    digest: str
    records: list[dict[str, Any]]

    @property
    def store(self) -> AuditStore:
        return self.agents.store

    def add(self, raw: bytes | None = None, *, kind: str = "improvement") -> dict[str, Any]:
        return self.agents.add_dataset(
            self.org,
            jsonl(self.records) if raw is None else raw,
            by="author",
            name="sample",
            digest=self.digest,
            kind=kind,
        )


def reviewed(store: AuditStore, tmp_path: Path, agent: Agent, org: str = ORG_A) -> Cases:
    agents = AgentStore(store, scratch=tmp_path / "scratch")
    version = agents.put(
        org,
        files_of(renamed(tmp_path, f"{org}/router")),
        by="author",
        source="copy",
        copied_from={"id": agent.id, "digest": agent.digest, "version": agent.version},
    )
    with tenancy.acting_for(org):
        decide = Decision(agent, store=store)
        for body, label in (("hello?", "front_desk"), ("an appointment", "billing")):
            result = decide(message(f"{body} {MARKER} {org}"))
            store.resolve_review(result.id, final_label=label, reviewer=REVIEWER, note="checked")
    records, skipped = corrections_dataset(store, org=org, agent_ids=[agent.id], reader="author")
    assert len(records) == 2 and not skipped
    return Cases(agents, org, version.digest, records)


@pytest.fixture
def cases(db_target: str, tmp_path: Path, triage_agent: Agent) -> Iterator[Cases]:
    with encrypted_store(db_target) as store:
        yield reviewed(store, tmp_path, triage_agent)


@contextmanager
def refused() -> Iterator[None]:
    with pytest.raises(StoreError) as error:
        yield
    assert error.value.status == 409
    assert MARKER not in str(error.value) and REVIEWER not in str(error.value)


def test_a_single_erase_disables_the_whole_copy_and_recreation_but_only_for_its_owner(
    cases: Cases, tmp_path: Path, triage_agent: Agent
) -> None:
    agents, store = cases.agents, cases.store
    made = cases.add()
    other = reviewed(store, tmp_path, triage_agent, ORG_B)
    kept = other.add()
    assert agents.dataset_records(ORG_A, made["id"]) == cases.records
    assert agents.dataset_records(ORG_B, kept["id"]) == other.records
    first, second = cases.records
    with tenancy.acting_for(ORG_A):
        assert store.erase_input(second["id"], erased_by="operator", reason="request")["input"]
    with refused():
        agents.dataset_records(ORG_A, made["id"])
    with refused():
        agents.dataset_bytes(ORG_A, made["id"])
    with refused():
        cases.add()
    assert agents.dataset(ORG_A, made["id"]) == made
    replacement = cases.add(jsonl([first]))
    assert replacement["sha256"] != made["sha256"]
    assert agents.dataset_records(ORG_A, replacement["id"]) == [first]
    assert agents.dataset_records(ORG_B, kept["id"]) == other.records
    assert store.verify(notes=True)["ok"]


def test_one_note_erased_does_not_remove_a_case_but_purge_does(cases: Cases) -> None:
    made = cases.add()
    with cases.store._db.session(exclusive=False) as db:
        note = db.one("SELECT id FROM notes WHERE decision_id = ?", (cases.records[0]["id"],))
    assert note
    cases.store.erase_note(note["id"], erased_by="operator", reason="request")
    assert cases.agents.dataset_records(ORG_A, made["id"]) == cases.records
    summary = cases.store.purge(0, source="command")
    assert (summary["inputs"], summary["notes"]) == (2, 1)
    with refused():
        cases.agents.dataset_bytes(ORG_A, made["id"])
    with refused():
        cases.add()
    assert cases.store.verify(notes=True)["ok"]


def test_exact_bytes_and_review_projection_survive_rotation(
    db_target: str, tmp_path: Path, triage_agent: Agent
) -> None:
    with encrypted_store(db_target) as store:
        cases = reviewed(store, tmp_path, triage_agent)
        # Different JSON whitespace, CRLFs and no final newline must not change on the read.
        raw = b"\r\n".join(json.dumps(r, separators=(",", ":")).encode() for r in cases.records)
        made = cases.add(raw)
        assert made["sealed"] and made["sha256"] == hashlib.sha256(raw).hexdigest()
        assert cases.agents.dataset_bytes(ORG_A, made["id"]) == (raw, "sample")
        assert cases.agents.dataset_records(ORG_A, made["id"]) == cases.records
        evidence = [r["provenance"]["destination"] for r in cases.records]
        assert {p["overrode"] for p in evidence} == {False, True}
        assert all(p["reviewer"].startswith("reviewer:") for p in evidence)
        with store._db.session(exclusive=False) as db:
            assert db.one("SELECT id FROM decisions WHERE human_override IS NULL")
            assert MARKER not in str(db.all("SELECT data, report FROM store_datasets"))
            assert MARKER not in str(db.all("SELECT payload FROM audit_events"))
    new = secrets.token_bytes(32)
    ring = PhiPolicy("encrypt", new, INPUT_HASH_KEY, (PHI_KEY,))
    with AuditStore(db_target, phi=ring) as store:
        assert AgentStore(store).dataset_bytes(ORG_A, made["id"]) == (raw, "sample")
        rotated = store.rotate_phi(to=key_id(new))
        assert rotated["inputs"] == 2 and rotated["datasets"] == 1
    with AuditStore(db_target, phi=ring.current_only()) as store:
        assert AgentStore(store).dataset_bytes(ORG_A, made["id"]) == (raw, "sample")
        assert store.verify(notes=True)["ok"]


def test_a_stale_builder_cannot_commit_after_an_erase(
    cases: Cases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commit the erase between the builder's last read and its transaction taking the lock."""
    backend = cases.store._db
    session = backend.session
    raced = False

    def erase_first(*args: Any, **kwargs: Any) -> Any:
        nonlocal raced
        if kwargs.get("exclusive") and not raced:
            raced = True
            cases.store.erase_input(cases.records[0]["id"], erased_by="operator", reason="error")
        return session(*args, **kwargs)

    with cases.store._db.session(exclusive=False) as db:
        before = db.all("SELECT * FROM store_usage")
    monkeypatch.setattr(backend, "session", erase_first)
    with refused():
        cases.add()
    assert raced
    with cases.store._db.session(exclusive=False) as db:
        assert not db.all("SELECT id FROM store_datasets")
        assert not db.all("SELECT seq FROM audit_events WHERE event = 'store_dataset.created'")
        assert db.all("SELECT * FROM store_usage") == before
    assert cases.store.verify(notes=True)["ok"]


def test_a_snapshot_head_is_reusable_only_until_another_write(cases: Cases) -> None:
    agents, store = cases.agents, cases.store
    made = cases.add()
    checked = agents.checked_dataset(ORG_A, made["id"])
    assert checked.name == "sample" and checked.kind == "improvement"
    assert MARKER not in repr(checked)
    assert checked.raw == jsonl(cases.records) and checked.records == cases.records
    assert checked.head and checked.head == store.verify()["head"]
    with store._db.session(exclusive=True, reads=[]) as db:
        agents.check_dataset_head(db, checked.head)
    with store._db.session(exclusive=False) as db, refused():
        agents.check_dataset_head(db, checked.head)
    store.chain_input_reads(ORG_A, [cases.records[0]["id"]], reader="author")
    with store._db.session(exclusive=True, reads=[]) as db, refused():
        agents.check_dataset_head(db, checked.head)
    current = agents.checked_dataset(ORG_A, made["id"])
    assert current.head != checked.head and current.raw == checked.raw
    with store._db.session(exclusive=True, reads=[]) as db:
        agents.check_dataset_head(db, current.head)
    ordinary = cases.add(jsonl([{"input": message("ordinary")}]), kind="upload")
    assert agents.checked_dataset(ORG_A, ordinary["id"]).head is None


def test_erase_during_source_validation_cannot_be_combined_with_a_later_head(
    cases: Cases, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The snapshot takes its cut before any source opens. A second session erases it
    during validation. Reading a fresh head after the snapshot would let a stale copy in."""
    decrypt = PhiPolicy.decrypt
    erased = False

    def raced(policy: PhiPolicy, decision_id: str, token: str) -> Any:
        nonlocal erased
        value = decrypt(policy, decision_id, token)
        if not erased:
            erased = True
            cases.store.erase_input(decision_id, erased_by="operator", reason="request")
        return value

    monkeypatch.setattr(PhiPolicy, "decrypt", raced)
    with refused():
        cases.add()
    assert erased and not cases.agents.datasets(ORG_A)
    assert cases.store.verify(notes=True)["ok"]


def test_the_drafts_own_review_with_a_named_reviewer_and_a_confirmed_label(cases: Cases) -> None:
    agents, store = cases.agents, cases.store
    draft = agents.load(ORG_A, cases.digest)
    assert agents.improvement_agent_ids(ORG_A, cases.digest)[0] == draft.id
    with tenancy.acting_for(ORG_A):
        decided = Decision(draft, store=store)(message("a bill"))
        assert decided.recommendation == "billing"
        store.resolve_review(decided.id, final_label="billing", reviewer="user:reviewer")
    records, skipped = corrections_dataset(store, org=ORG_A, agent_ids=[draft.id], reader="author")
    assert len(records) == 1 and not skipped
    source = records[0]["provenance"]["destination"]
    assert source["reviewer"] == "user:reviewer" and source["overrode"] is False
    mixed = cases.add(jsonl([*records, *cases.records]))
    assert agents.dataset_records(ORG_A, mixed["id"]) == [*records, *cases.records]


def test_read_keys_do_not_stand_in_for_the_input_hash_or_a_missing_source_key(
    db_target: str, tmp_path: Path, triage_agent: Agent
) -> None:
    with encrypted_store(db_target) as store:
        cases = reviewed(store, tmp_path, triage_agent)
    # New copy under a fresh key, original input still under the old one.
    new = secrets.token_bytes(32)
    ring = PhiPolicy("encrypt", new, INPUT_HASH_KEY, (PHI_KEY,))
    with AuditStore(db_target, phi=ring) as store:
        cases.agents = AgentStore(store, scratch=tmp_path / "loaded")
        made = cases.add()
        assert cases.agents.dataset_records(ORG_A, made["id"]) == cases.records
    wrong_hash = PhiPolicy("encrypt", new, secrets.token_bytes(32), (PHI_KEY,))
    for policy in (ring.current_only(), wrong_hash):
        with AuditStore(db_target, phi=policy) as store:
            agents = AgentStore(store, scratch=tmp_path / "reopened")
            with refused():
                agents.dataset_bytes(ORG_A, made["id"])


def test_only_the_original_storage_policy_supplies_a_body(cases: Cases) -> None:
    made = cases.add()
    raw = jsonl(cases.records)
    # Replacing an encrypted copy by plaintext with exactly the right digest cannot turn an
    # encrypted decision into a plaintext one, even while the original seal is still live.
    with cases.store._db.session(exclusive=True) as db:
        db.all(
            "UPDATE store_datasets SET data = ?, size = ?, sealed = 0 WHERE id = ?",
            (raw.decode(), len(raw), made["id"]),
        )
    with refused():
        cases.agents.dataset_bytes(ORG_A, made["id"])


def test_quota_is_still_checked_under_lock_before_a_stale_head(
    cases: Cases, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_datasets=1")
    backend = cases.store._db
    session = backend.session
    raced = False

    def upload_first(*args: Any, **kwargs: Any) -> Any:
        nonlocal raced
        if kwargs.get("exclusive") and not raced:
            raced = True
            cases.add(jsonl([{"input": message("ordinary")}]), kind="upload")
        return session(*args, **kwargs)

    monkeypatch.setattr(backend, "session", upload_first)
    with pytest.raises(StoreError) as error:
        cases.add()
    assert raced and error.value.status == 429
    assert [r["kind"] for r in cases.agents.datasets(ORG_A)] == ["upload"]
    assert cases.store.verify(notes=True)["ok"]
