# SPDX-License-Identifier: Apache-2.0
"""A NUL byte in a file the agent digest covers (ADR-0034): refused where a version comes in, and
counted, read only, where one is held already.

- **Where a version comes in.** A store's upload, copy and edit, and a pull into a store
  (`core/agent_store.py` `_prepare`), and a registry's publish, before it extracts: refused,
  naming the file, with nothing written. The PHI check of an upload still answers first. A file
  the digest leaves out (the top-level `evals/`, a `DECISION_CARD.md`, a hidden entry) names
  nothing and may hold one.
- **What is held already.** `mendari store verify` lists each version a covered file of which
  holds one (organization, agent, version, digest, the file) and each approval in force under
  its digest, and reports it intact: `ok` and the exit status stay about integrity alone.
  `mendari registry verify` lists each version whose archive holds one.

Rows that hold one are made here as releases up to 0.3.1 admitted them
(`tests/support/collisions.py`). Everything is synthetic."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mendari.cli import main
from mendari.core import tenancy
from mendari.core.agent import load_agent
from mendari.core.agent_store import AgentStore, PhiRejected, StoreError
from mendari.core.audit import AuditStore
from mendari.hub import archive, yank
from mendari.hub.registry import RegistryStore
from tests.conftest import Registry
from tests.support.collisions import (
    FIRST,
    MINI_ID,
    as_released_before_the_refusal,
    mini,
    two_manifests,
    write,
)
from tests.test_phi_detect import _WIDE_LINE

ORG_A, ORG_B = "clinic-a", "clinic-b"
HELD = {"notes/build.txt": b"made\0here"}  # a covered file that holds a NUL byte
REFUSED = r"notes/build\.txt: holds a NUL byte"


@pytest.fixture
def agents(store: AuditStore, tmp_path: Path) -> Iterator[AgentStore]:
    yield AgentStore(store, scratch=tmp_path / "scratch")


def test_a_store_refuses_a_version_whose_covered_file_holds_a_nul_byte(
    agents: AgentStore, store: AuditStore
) -> None:
    """An upload, a copy and an edit (`put`), and an upload that passes every check of the
    console (`admit`): each refused naming the file, and nothing written."""
    clean = mini(f"{ORG_A}/inbox")
    first = agents.put(ORG_A, clean, by="ada", source="upload")
    held = {**clean, **HELD}
    events = store.verify()["events"]
    for source, parent in (("upload", None), ("copy", None), ("edit", first.digest)):
        with pytest.raises(StoreError, match=REFUSED):
            agents.put(ORG_A, held, by="ada", source=source, parent=parent)
    with pytest.raises(StoreError, match=REFUSED):
        agents.admit(ORG_A, held, by="ada", source="upload")
    assert store.verify()["events"] == events
    assert [version["digest"] for version in agents.versions(ORG_A)] == [first.digest]


def test_a_file_the_digest_leaves_out_may_hold_a_nul_byte(agents: AgentStore) -> None:
    """An attestation about the agent (its evaluation reports, its card) and a hidden entry are
    not part of what the digest names, and the store keeps none of them."""
    clean = mini(f"{ORG_A}/inbox")
    left_out = {"evals/report.bin": b"\0", "DECISION_CARD.md": b"a\0b", ".cache/x": b"\0"}
    stored = agents.put(ORG_A, {**clean, **left_out}, by="ada", source="upload")
    assert stored.digest == agents.put(ORG_B, clean, by="bo", source="upload").digest
    assert sorted(item["path"] for item in agents.version(ORG_A, stored.digest)["files"]) == sorted(
        clean
    )


def test_the_phi_check_answers_first_for_an_upload_that_holds_both(agents: AgentStore) -> None:
    """A UTF-16 file without a mark holds NUL bytes: refused for what reads as a person's details,
    as before (`tests/test_phi_detect.py`), never for the byte."""
    wide = _WIDE_LINE.encode("utf-16-le")
    assert b"\0" in wide
    files = {**mini(f"{ORG_A}/inbox"), "notes.txt": wide}
    with pytest.raises(PhiRejected):
        agents.admit(ORG_A, files, by="ada", source="upload")


def test_store_verify_lists_a_version_held_already_with_its_approvals_and_calls_it_intact(
    agents: AgentStore, store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version a release up to 0.3.1 admitted with a NUL byte: listed with the file, and each
    approval in force under its digest (a registry approval at any risk level, a governance
    approval at 2 or 3), never one revoked or expired, nor one of another digest. Its files
    hash to its digest, so nothing is reported corrupt."""
    v1, _ = two_manifests(f"{ORG_A}/inbox", f"{ORG_B}/inbox")
    with as_released_before_the_refusal(monkeypatch):
        held = agents.put(ORG_A, v1, by="ada", source="upload")
    clean = agents.put(ORG_B, mini(f"{ORG_B}/other"), by="bo", source="upload")
    later = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    earlier = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with tenancy.acting_for(ORG_A):
        in_force = store.approve_registry_agent(
            agent_id=held.agent_id,
            agent_digest=held.digest,
            registry="https://registry.example",
            approver="rn",
            reference="CAB-1",
        )
        governed = store.approve_automation(
            agent_id=held.agent_id,
            agent_digest=held.digest,
            risk_level=2,
            approver="rn",
            reference="CAB-2",
            expires_at=later,
        )
        store.approve_automation(
            agent_id=held.agent_id,
            agent_digest=held.digest,
            risk_level=3,
            approver="rn",
            reference="CAB-3",
            expires_at=earlier,
        )
        revoked = store.approve_registry_agent(
            agent_id="clinic-a/elsewhere",
            agent_digest=held.digest,
            registry="https://registry.example",
            approver="rn",
            reference="CAB-4",
        )
        assert store.revoke_registry_approval(revoked["id"], revoked_by="rn")
    with tenancy.acting_for(ORG_B):
        store.approve_registry_agent(
            agent_id=clean.agent_id,
            agent_digest=clean.digest,
            registry="https://registry.example",
            approver="rn",
            reference="CAB-5",
        )
    found = agents.verify()
    assert found["ok"] and found["problems"] == [] and found["versions"] == 2
    assert found["nul_bytes"]["versions"] == [
        {
            "org": ORG_A,
            "agent_id": f"{ORG_A}/inbox",
            "version": "0.1.0",
            "digest": held.digest,
            "path": FIRST,
        }
    ]
    assert found["nul_bytes"]["approvals"] == sorted(
        [
            {
                "kind": "governance",
                "id": governed["id"],
                "org": ORG_A,
                "agent_id": held.agent_id,
                "digest": held.digest,
            },
            {
                "kind": "registry",
                "id": in_force["id"],
                "org": ORG_A,
                "agent_id": held.agent_id,
                "digest": held.digest,
            },
        ],
        key=lambda approval: (approval["kind"], approval["id"]),
    )


def test_store_verify_on_the_command_line_exits_on_integrity_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = str(tmp_path / "audit.db")
    v1, _ = two_manifests(f"{ORG_A}/inbox", f"{ORG_B}/inbox")
    with AuditStore(target) as audit, as_released_before_the_refusal(monkeypatch):
        held = AgentStore(audit, scratch=tmp_path / "scratch").put(
            ORG_A, v1, by="ada", source="upload"
        )
    assert main(["store", "verify", "--db", target]) == 0
    captured = capsys.readouterr()
    found = json.loads(captured.out)
    assert found["ok"] and [v["digest"] for v in found["nul_bytes"]["versions"]] == [held.digest]
    assert "1 version holds a NUL byte" in captured.err and "ADR-0034" in captured.err


def test_registry_publish_refuses_a_covered_nul_byte_and_verify_lists_one_held_already(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A publish of V1 or V2 is refused naming its file, before the archive is extracted; a
    version a registry up to 0.3.1 accepted with one is listed by `verify`, which still calls
    the chain intact. A NUL byte in a file the digest leaves out is published, and not listed."""
    v1, v2 = two_manifests()
    with as_released_before_the_refusal(monkeypatch):
        agents = [load_agent(write(tmp_path / name, f)) for name, f in (("v1", v1), ("v2", v2))]
    assert agents[0].digest == agents[1].digest
    for agent, named in zip(agents, (FIRST, "zz.bin"), strict=True):
        refused = registry.publish(agent)
        assert refused.status_code == 422, refused.text
        assert f"{named}: holds a NUL byte" in refused.json()["detail"]
    reported = mini(version="0.3.0")
    attested = load_agent(write(tmp_path / "attested", {**reported, "evals/run.bin": b"\0"}))
    assert registry.publish(attested).status_code == 201
    with as_released_before_the_refusal(monkeypatch):
        assert registry.publish(agents[0]).status_code == 201
    found = registry.operator.verify(nul_bytes=True)
    assert found["ok"], found
    assert found["nul_bytes"] == [
        {"agent": MINI_ID, "version": "0.1.0", "digest": agents[0].digest, "path": FIRST}
    ]


def test_registry_verify_on_the_command_line_lists_them(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    v1, _ = two_manifests()
    with as_released_before_the_refusal(monkeypatch):
        held = load_agent(write(tmp_path / "v1", v1))
        assert registry.publish(held).status_code == 201
    assert main(["registry", "verify", "--db", db_target]) == 0
    out = capsys.readouterr().out
    assert "registry chain verified" in out
    assert f"{MINI_ID}@0.1.0 {held.digest}: {FIRST} holds a NUL byte" in out


def test_registry_verify_on_the_command_line_shows_no_word_of_the_database_raw(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A version that holds one, whose row a writer of the database changed since: its version
    and digest given escape sequences a terminal acts on. The chain no longer verifies (exit 1),
    and the listing still names the version, every word of it escaped as the rest of the
    command line prints a registry's words, none sent to the terminal as it is."""
    v1, _ = two_manifests()
    with as_released_before_the_refusal(monkeypatch):
        assert registry.publish(load_agent(write(tmp_path / "v1", v1))).status_code == 201
    namespace, name = MINI_ID.split("/")
    with RegistryStore(db_target) as operator, operator._db.session(exclusive=True) as db:
        (row,) = db.all("SELECT metadata FROM hub_versions WHERE namespace = ?", (namespace,))
        metadata = {**json.loads(row["metadata"]), "digest": "sha256:\x1b]0;planted\x07"}
        db.all(
            "UPDATE hub_versions SET version = ?, metadata = ? WHERE namespace = ? AND name = ?",
            ("0.1.0\x1b[2J", json.dumps(metadata), namespace, name),
        )
    capsys.readouterr()
    assert main(["registry", "verify", "--db", db_target]) == 1
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out, out
    assert f"{MINI_ID}@0.1.0\\x1b[2J sha256:\\x1b]0;planted\\x07: {FIRST} holds a NUL byte" in out


def test_only_the_count_reads_the_files_of_every_archive(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`mendari registry verify` asks for the count of the versions that hold one, which reads
    the files of every archive the registry holds. A checkpoint and a counter-signature verify
    the chain first and ask for none: they read no archive's files for a listing nobody
    reads."""
    v1, _ = two_manifests()
    with as_released_before_the_refusal(monkeypatch):
        assert registry.publish(load_agent(write(tmp_path / "v1", v1))).status_code == 201
    read: list[int] = []
    files_in = archive.files_in

    def counted(data: bytes) -> dict[str, bytes]:
        read.append(len(data))
        return files_in(data)

    monkeypatch.setattr(archive, "files_in", counted)
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(bytes(range(32))).decode())
    with RegistryStore(db_target) as operator:
        assert "nul_bytes" not in operator.verify()
        operator.checkpoint()
        operator.countersign(by="operator")
    assert read == []
    assert main(["registry", "verify", "--db", db_target]) == 0
    assert len(read) == 1 and f"{FIRST} holds a NUL byte" in capsys.readouterr().out
