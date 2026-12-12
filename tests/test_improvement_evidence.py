# SPDX-License-Identifier: Apache-2.0
"""A stored improvement dataset needs the original corrections and their live evidence."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from mendari import Agent, AuditStore, Decision
from mendari.core import tenancy
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.phi import PhiPolicy
from mendari.evals.corrections import corrections_dataset, jsonl
from tests.conftest import INPUT_HASH_KEY, encrypted_store, message
from tests.support.registry import ROUTER_RULES
from tests.test_agent_store import ORG_A, ORG_B, files_of, renamed
from tests.test_improvement_sources import MARKER, Cases, refused, reviewed


@pytest.fixture
def sample(db_target: str, tmp_path: Path, triage_agent: Agent) -> Iterator[Cases]:
    with encrypted_store(db_target) as store:
        yield reviewed(store, tmp_path, triage_agent)


def test_no_partial_or_altered_correction_is_ever_saved(sample: Cases) -> None:
    first, second = sample.records
    for records in ([], [first, first], [first, {"input": second["input"]}]):
        with refused():
            sample.add(jsonl(records))
    for path, value in (
        ("id", 1),
        ("id", ""),
        ("id", "missing"),
        ("labels.destination", "nurse"),
        ("labels.urgency", "yes"),
        ("input.message.body", MARKER),
        ("extra", "uncommitted"),
        ("provenance", None),
        ("provenance.destination.decision", first["id"]),
        ("provenance.destination.reviewer", MARKER),
        ("provenance.destination.at", "2030-01-01T00:00:00+00:00"),
        ("provenance.destination.digest", sample.digest),
        ("provenance.destination.overrode", True),
        ("provenance.destination.overrode", 0),  # a JSON number is not false
        ("provenance.destination.extra", MARKER),
    ):
        record = deepcopy(second)
        fields, key = record, path.split(".")
        for field in key[:-1]:
            fields = fields[field]
        fields[key[-1]] = value
        with refused():
            sample.add(jsonl([first, record]))
    for key in second["provenance"]["destination"]:
        record = deepcopy(second)
        del record["provenance"]["destination"][key]
        with refused():
            sample.add(jsonl([record]))
    # Duplicate members must not disappear in a last-value-wins JSON parser.
    ambiguous = jsonl([second]).replace(b'{"id":', b'{"id":"other","id":', 1)
    with refused():
        sample.add(ambiguous)
    assert not sample.agents.datasets(ORG_A)


def test_ordinary_uploads_stay_ordinary_but_corrections_cannot_be_uploaded(sample: Cases) -> None:
    usual = {"input": message("test"), "provenance": {"source": "synthetic"}}
    raw = jsonl([usual])
    made = sample.add(raw, kind="upload")
    assert made["kind"] == "upload" and made["cases"] == 1
    assert sample.agents.dataset_bytes(ORG_A, made["id"]) == (raw, "sample")
    assert sample.agents.dataset_records(ORG_A, made["id"]) == [usual]
    with refused():
        sample.add(jsonl([usual, *sample.records]), kind="upload")
    with refused():
        sample.add(kind="upload")


def test_case_ownership_is_required_even_if_the_caller_knows_the_id(
    sample: Cases, tmp_path: Path, triage_agent: Agent
) -> None:
    made = sample.add()
    other = reviewed(sample.store, tmp_path, triage_agent, ORG_B)
    with refused():
        other.add(jsonl(sample.records))
    with tenancy.acting_for(ORG_B):
        with pytest.raises(StoreError):
            sample.agents.dataset_bytes(ORG_A, made["id"])
        with pytest.raises(StoreError):
            sample.add()
    with sample.store._db.session(exclusive=True) as db:
        db.all("UPDATE decisions SET org = ? WHERE org = ?", (ORG_B, ORG_A))
    # A forged row owner disagrees with both the decision and review events.
    with refused():
        other.add(jsonl(sample.records))


def test_copied_from_is_checked_through_edits_and_is_not_implicit(
    sample: Cases, tmp_path: Path
) -> None:
    agents = sample.agents
    unrelated = agents.put(
        ORG_A, files_of(renamed(tmp_path, f"{ORG_A}/other")), source="upload", by="author"
    )
    with refused():
        Cases(agents, ORG_A, unrelated.digest, sample.records).add()
    parent = sample.digest
    files = agents.files(ORG_A, parent)
    files[ROUTER_RULES] += b"\n# another draft\n"
    edit = agents.put(ORG_A, files, source="edit", by="author", parent=parent)
    sample.digest = edit.digest
    made = sample.add()
    assert agents.dataset_records(ORG_A, made["id"]) == sample.records
    with sample.store._db.session(exclusive=True) as db:
        db.all("UPDATE store_versions SET copied_from = NULL WHERE digest = ?", (parent,))
    with refused():
        agents.dataset_records(ORG_A, made["id"])
    with refused():
        sample.add()


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM decision_inputs WHERE decision_id = ?",
        "UPDATE decision_inputs SET ciphertext = 'damaged' WHERE decision_id = ?",
        "UPDATE decisions SET agent_digest = 'wrong' WHERE id = ?",
        "UPDATE decisions SET review_status = 'pending' WHERE id = ?",
        "UPDATE decisions SET reviewer = 'wrong' WHERE id = ?",
        "UPDATE decisions SET record = '{}' WHERE id = ?",
        "DELETE FROM audit_events WHERE event = 'review.resolved' AND decision_id = ?",
        "UPDATE audit_events SET hash = 'wrong' WHERE event = 'decision.created' "
        "AND decision_id = ?",
    ],
)
def test_missing_or_damaged_sources_fail_closed(sample: Cases, change: str) -> None:
    made = sample.add()
    with sample.store._db.session(exclusive=True) as db:
        db.all(change, (sample.records[0]["id"],))
    with refused():
        sample.agents.dataset_bytes(ORG_A, made["id"])
    with refused():
        sample.add()


def test_input_must_match_both_the_copy_and_the_recorded_hash(sample: Cases) -> None:
    made = sample.add()
    row = sample.records[0]
    row["input"] = message("a different input")
    new = sample.store.phi.encrypt(row["id"], row["input"])
    with sample.store._db.session(exclusive=True) as db:
        db.all("UPDATE decision_inputs SET ciphertext = ? WHERE decision_id = ?", (new, row["id"]))
    with refused():
        sample.agents.dataset_records(ORG_A, made["id"])
    with refused():
        sample.add()  # even the replacement input with a valid seal lacks the right HMAC


def test_restoring_a_deleted_ciphertext_does_not_restore_permission(sample: Cases) -> None:
    made = sample.add()
    case = sample.records[0]["id"]
    with sample.store._db.session(exclusive=False) as db:
        kept = db.one("SELECT * FROM decision_inputs WHERE decision_id = ?", (case,))
    assert kept
    sample.store.erase_input(case, erased_by="operator", reason="request")
    with sample.store._db.session(exclusive=True) as db:
        db.all(
            "INSERT INTO decision_inputs (decision_id, created_at, ciphertext, details) "
            "VALUES (?, ?, ?, ?)",
            (case, kept["created_at"], kept["ciphertext"], kept["details"]),
        )
    with refused():
        sample.agents.dataset_bytes(ORG_A, made["id"])
    with refused():
        sample.add()
    with refused():
        corrections_dataset(
            sample.store,
            org=ORG_A,
            agent_ids=[sample.agents.improvement_agent_ids(ORG_A, sample.digest)[-1]],
            reader="author",
        )


def test_an_actual_site_review_export_cannot_be_reclassified_as_an_upload(
    sample: Cases, triage_agent: Agent
) -> None:
    from mendari.evals.feedback import reviewed_dataset

    with tenancy.acting_for(ORG_A):
        exported, skipped = reviewed_dataset(
            sample.store, agent_id=triage_agent.id, reader="author"
        )
        assert len(exported) == 2 and not skipped
        sample.store.erase_input(sample.records[0]["id"], erased_by="operator", reason="request")
    with refused():
        sample.add(jsonl(exported), kind="upload")
    with refused():
        sample.add(jsonl([{"input": message("example")}, *exported]), kind="upload")


def test_legacy_missing_digest_uses_the_exact_committed_decision_record(
    sample: Cases, triage_agent: Agent
) -> None:
    made = sample.add()
    with sample.store._db.session(exclusive=True) as db:
        db.all("UPDATE decisions SET agent_digest = NULL WHERE org = ?", (ORG_A,))
    assert sample.store.verify()["ok"]
    assert sample.agents.dataset_records(ORG_A, made["id"]) == sample.records
    raw, skipped = corrections_dataset(
        sample.store, org=ORG_A, agent_ids=[triage_agent.id], reader="author"
    )
    assert not skipped and raw == sample.records
    assert sample.add(jsonl(raw))["sha256"] == made["sha256"]
    with sample.store._db.session(exclusive=True) as db:
        db.all("UPDATE decisions SET agent_digest = ? WHERE org = ?", ("sha256:" + "1" * 64, ORG_A))
    with refused():
        sample.agents.dataset_bytes(ORG_A, made["id"])


@pytest.mark.parametrize("damage", ["kind", "cases", "body", "sha256", "event", "hash"])
def test_the_stored_byte_count_and_creation_event_are_checked(sample: Cases, damage: str) -> None:
    made = sample.add()
    subject = f"store_dataset:{made['id']}"
    with sample.store._db.session(exclusive=True) as db:
        if damage == "event":
            db.all("DELETE FROM audit_events WHERE decision_id = ?", (subject,))
        elif damage == "hash":
            db.all("UPDATE audit_events SET hash = 'wrong' WHERE decision_id = ?", (subject,))
        elif damage in ("kind", "cases"):
            value = "upload" if damage == "kind" else 1
            db.all(f"UPDATE store_datasets SET {damage} = ? WHERE id = ?", (value, made["id"]))
        else:
            raw = jsonl(list(reversed(sample.records)))
            token = sample.store.phi.seal("dataset", raw.decode(), made["id"])
            digest = made["sha256"] if damage == "body" else hashlib.sha256(raw).hexdigest()
            db.all(
                "UPDATE store_datasets SET data = ?, size = ?, sha256 = ? WHERE id = ?",
                (token, len(token), digest, made["id"]),
            )
    with refused():
        sample.agents.dataset_bytes(ORG_A, made["id"])


def test_hash_only_has_no_source_even_with_a_matching_digest(
    sample: Cases, triage_agent: Agent
) -> None:
    original = sample.records[0]
    with tenancy.acting_for(ORG_A):
        result = Decision(triage_agent)(original["input"])
        result = replace(result, input_hash=sample.store.phi.input_hash(original["input"]))
        sample.store.record(result, original["input"], store_input="hash")
        resolution = sample.store.resolve_review(
            result.id, final_label="billing", reviewer="user:x"
        )
    _records, skipped = corrections_dataset(
        sample.store, org=ORG_A, agent_ids=[triage_agent.id], reader="author"
    )
    assert skipped == 1
    record = deepcopy(original)
    record["id"] = result.id
    record["provenance"]["destination"].update(
        decision=result.id, reviewer="user:x", at=resolution["resolved_at"]
    )
    with refused():
        sample.add(jsonl([record]))


def test_a_plain_source_and_a_later_encrypted_copy_use_the_original_hash(
    db_target: str, tmp_path: Path, triage_agent: Agent
) -> None:
    with AuditStore(db_target) as store:
        sample = reviewed(store, tmp_path, triage_agent)
        plain = sample.add()
        assert not plain["sealed"]
        assert sample.agents.dataset_records(ORG_A, plain["id"]) == sample.records
    with encrypted_store(db_target) as store:
        sample.agents = AgentStore(store, scratch=tmp_path / "again")
        sealed = sample.add()
        assert sealed["sealed"]
        assert sample.agents.dataset_records(ORG_A, sealed["id"]) == sample.records
    with AuditStore(db_target, phi=PhiPolicy("hash", hash_key=INPUT_HASH_KEY)) as store, refused():
        AgentStore(store).dataset_bytes(ORG_A, plain["id"])
    wrong = PhiPolicy("encrypt", b"x" * 32, INPUT_HASH_KEY)
    with AuditStore(db_target, phi=wrong) as store, refused():
        AgentStore(store).dataset_bytes(ORG_A, sealed["id"])


def test_explicit_source_organization_cannot_override_authenticated_scope(
    sample: Cases, triage_agent: Agent
) -> None:
    from mendari.errors import NoOrganization

    with tenancy.acting_for(ORG_B), pytest.raises(NoOrganization):
        corrections_dataset(sample.store, org=ORG_A, agent_ids=[triage_agent.id], reader="author")
    with tenancy.acting_for_nobody("guest"), pytest.raises(NoOrganization):
        corrections_dataset(sample.store, org=ORG_A, agent_ids=[triage_agent.id], reader="guest")


def test_changing_the_row_and_case_together_still_needs_the_original_review(sample: Cases) -> None:
    row = sample.records[0]
    with sample.store._db.session(exclusive=True) as db:
        db.all("UPDATE decisions SET final_label = 'nurse' WHERE id = ?", (row["id"],))
    row["labels"]["destination"] = "nurse"
    with refused():
        sample.add()


def test_an_ambiguous_original_record_is_not_evidence(
    sample: Cases,
) -> None:
    made = sample.add()
    key = sample.records[0]["id"]
    with sample.store._db.session(exclusive=True) as db:
        row = db.one("SELECT record FROM decisions WHERE id = ?", (key,))
        assert row
        ambiguous = '{"primary":"other",' + row["record"][1:]
        db.all("UPDATE decisions SET record = ? WHERE id = ?", (ambiguous, key))
    with refused():
        sample.agents.dataset_bytes(ORG_A, made["id"])


def test_source_reads_are_batched_by_id_and_size_before_materializing(
    sample: Cases, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core import _improvement

    made = sample.add()
    ids = [r["id"] for r in sample.records]
    with sample.store._db.snapshot() as db:
        (one,) = list(_improvement._parts(db, ORG_A, ids))
        assert set(one) == set(ids)
        with monkeypatch.context() as patch:
            patch.setattr(_improvement, "_BATCH", 1)
            assert list(_improvement._parts(db, ORG_A, ids)) == [[key] for key in ids]
        # Enough room for either row, not both. Unrelated columns do not need to be kept.
        rows = db.all(
            "SELECT d.*, i.ciphertext FROM decisions d "
            "JOIN decision_inputs i ON d.id = i.decision_id"
        )
        limit = max(sum(len(str(value).encode()) for value in row.values()) + 64 for row in rows)
        monkeypatch.setattr(_improvement, "_record_bytes", lambda: limit)
        assert sorted(list(_improvement._parts(db, ORG_A, ids))) == sorted([[key] for key in ids])
    assert sample.agents.dataset_records(ORG_A, made["id"]) == sample.records
    monkeypatch.setattr(_improvement, "_record_bytes", lambda: 1)
    with refused():
        sample.agents.dataset_records(ORG_A, made["id"])


def test_depth_case_and_byte_limits_refuse_the_whole_dataset(
    sample: Cases, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core import _improvement, agent_store

    agents = sample.agents
    made = sample.add()
    with monkeypatch.context() as patch:
        patch.setattr(_improvement, "MAX_CASES", 1)
        with refused():
            agents.dataset_bytes(ORG_A, made["id"])
        with refused():
            sample.add()
    with monkeypatch.context() as patch:
        patch.setattr(_improvement, "_dataset_bytes", lambda: 1)
        with refused():
            agents.dataset_bytes(ORG_A, made["id"])
    for size in (1, len(jsonl(sample.records))):
        monkeypatch.setattr(agent_store, "_dataset_bytes", lambda size=size: size)
        with pytest.raises(StoreError) as over:
            sample.add()
        assert over.value.status == 413
    assert agents.datasets(ORG_A) == [made]
    with sample.store._db.session(exclusive=True) as db:
        db.all(
            "UPDATE store_versions SET parent_digest = digest WHERE digest = ?", (sample.digest,)
        )
    with refused():
        agents.improvement_agent_ids(ORG_A, sample.digest)
    with refused():
        agents.dataset_bytes(ORG_A, made["id"])


def test_an_unreadable_head_cannot_authorize_another_write(sample: Cases) -> None:
    made = sample.add()
    sample.store.chain_input_reads(ORG_A, [sample.records[0]["id"]], reader="author")
    with sample.store._db.session(exclusive=True) as db:
        db.all(
            "UPDATE audit_events SET hash = 'broken' "
            "WHERE seq = (SELECT max(seq) FROM audit_events)"
        )
    with refused():
        sample.agents.checked_dataset(ORG_A, made["id"])
    with refused():
        sample.add()


def test_an_upload_cannot_hide_the_provenance_behind_a_second_key(sample: Cases) -> None:
    raw = jsonl(sample.records[:1]).rstrip()
    with refused():
        sample.add(raw[:-1] + b', "provenance": {}}', kind="upload")


@pytest.mark.parametrize("change", ["count", "kind"])
def test_a_preexisting_commitment_does_not_prove_case_count_or_an_upload(
    sample: Cases, change: str
) -> None:
    """Model an earlier writer that committed the wrong count or admitted corrections as
    an upload. Even a genuine commitment to its row and exact bytes cannot permit their use."""
    import json

    from mendari.core import audit

    made = sample.add()
    subject = f"store_dataset:{made['id']}"
    field, value = ("cases", 1) if change == "count" else ("kind", "upload")
    with sample.store._db.session(exclusive=True) as db:
        event = db.one("SELECT * FROM audit_events ORDER BY seq DESC LIMIT 1")
        assert event and event["decision_id"] == subject
        payload = audit._canonical({**json.loads(event["payload"]), field: value})
        digest = audit._chain_hash(
            event["prev_hash"], subject, event["event"], payload, event["created_at"]
        )
        db.all(f"UPDATE store_datasets SET {field} = ? WHERE id = ?", (value, made["id"]))
        db.all(
            "UPDATE audit_events SET payload = ?, hash = ? WHERE seq = ?",
            (payload, digest, event["seq"]),
        )
    assert sample.store.verify()["ok"]
    with refused():
        sample.agents.checked_dataset(ORG_A, made["id"])


def test_missing_and_unreadable_dataset_errors_are_content_free(sample: Cases) -> None:
    made = sample.add()
    with pytest.raises(StoreError) as missing:
        sample.agents.dataset_bytes(ORG_B, made["id"])
    assert missing.value.status == 404
    for field, value in (("state", MARKER), ("state", "ready"), ("sealed", 2)):
        with sample.store._db.session(exclusive=True) as db:
            db.all(f"UPDATE store_datasets SET {field} = ? WHERE id = ?", (value, made["id"]))
            if value == "ready":
                token = sample.store.phi.seal("dataset", {"broken": MARKER}, made["id"])
                db.all("UPDATE store_datasets SET data = ? WHERE id = ?", (token, made["id"]))
        with refused():
            sample.agents.dataset_bytes(ORG_A, made["id"])
