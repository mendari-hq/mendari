# SPDX-License-Identifier: Apache-2.0
"""The agent store as a library (LP-20e, `core/agent_store.py`, ADR-0016): versions keyed by the
digest the loader hashed, never changed, on the bounded engine, each organization's own, kept
once per file and loaded from the database alone; `audit verify` holds after every event."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from mendari.cli import main
from mendari.core import clock
from mendari.core.agent import agent_digest, load_agent
from mendari.core.agent_store import PURGE_BATCH, AgentStore, StoreError
from mendari.core.audit import AuditStore
from mendari.core.db import Delete
from mendari.core.decision import Decision
from mendari.core.origin import ORIGIN_LABELS, deployment_config
from mendari.core.spec import Outcome
from mendari.hub.archive import agent_files
from mendari.providers import build_provider
from mendari.settings import providers_for
from tests.conftest import TRIAGE_DIR, cpu_time
from tests.support.registry import (
    BOUND_S,
    EMOJI,
    ROUTER_RULES,
    long_message,
    slow_rules,
    triage_copy,
)

ORG_A, ORG_B = "clinic-a", "clinic-b"
# What `verify` lists apart when no version holds a NUL byte in a covered file (ADR-0034).
NONE_HELD: dict[str, list[Any]] = {"versions": [], "approvals": []}


def files_of(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in agent_files(root)}


def renamed(
    base: Path, agent_id: str = "clinic-a/inbox-router", changes: dict[str, Any] | None = None
) -> Path:
    """The triage fixture under an organization's id (so not a reference agent), its manifest
    changed by `changes` (a dotted key -> value)."""
    root = base / agent_id.replace("/", "-")
    shutil.copytree(TRIAGE_DIR, root)
    manifest = yaml.safe_load((root / "agent.yaml").read_text())
    manifest["id"] = agent_id
    for dotted, value in (changes or {}).items():
        *path, last = dotted.split(".")
        target = manifest
        for key in path:
            target = target[key]
        target[last] = value
    (root / "agent.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    return root


@pytest.fixture
def agents(store: AuditStore, tmp_path: Path) -> Iterator[AgentStore]:
    yield AgentStore(store, scratch=tmp_path / "scratch")


def test_a_version_is_keyed_by_the_digest_the_loader_hashed_and_never_one_it_is_told(
    agents: AgentStore, tmp_path: Path
) -> None:
    root = renamed(tmp_path)
    files = files_of(root)
    stored = agents.put(ORG_A, files, by="user-1", source="upload")
    assert stored.digest == agent_digest(root) == load_agent(root).digest
    assert stored.state == "draft" and stored.valid
    # One byte more is another version, under its own digest.
    files[ROUTER_RULES] += b"\n# a comment\n"
    other = agents.put(ORG_A, files, by="user-1", source="upload")
    assert other.digest != stored.digest
    assert [v["digest"] for v in agents.versions(ORG_A)] == [other.digest, stored.digest]


@pytest.mark.parametrize(
    "extra",
    [
        {"docs": b"a file", "docs/notes.md": b"and a file in it"},
        {"docs/notes.md": b"a file in a directory", "docs": b"and a file of that name"},
        {"docs/" + "n" * 300 + ".md": b"a name longer than a filesystem takes"},
    ],
    ids=["file-then-directory", "directory-then-file", "name-too-long"],
)
def test_files_that_cannot_be_written_are_refused_never_a_crash(
    agents: AgentStore, tmp_path: Path, extra: dict[str, bytes]
) -> None:
    """A path that cannot be a file on disk is a `StoreError` (a route's 422), as the archive's
    own extraction refuses one, never an `OSError` (a 500); nothing is stored."""
    files = {**files_of(renamed(tmp_path)), **extra}
    with pytest.raises(StoreError, match="cannot be written") as refused:
        agents.put(ORG_A, files, by="user-1", source="upload")
    assert refused.value.status == 422
    assert agents.versions(ORG_A) == []


def test_a_stored_version_never_changes(
    agents: AgentStore, store: AuditStore, tmp_path: Path
) -> None:
    """A second put of the same agent is refused, and a row changed past the store (its files,
    its id, its state) fails `audit verify`."""
    files = files_of(renamed(tmp_path))
    stored = agents.put(ORG_A, files, by="user-1", source="upload")
    with pytest.raises(StoreError) as error:
        agents.put(ORG_A, files, by="user-2", source="upload")
    assert error.value.status == 409 and "never changes" in str(error.value)
    assert store.verify()["ok"]
    for column, value in (("files", "[]"), ("agent_id", "clinic-a/other"), ("state", "promoted")):
        with store._db.session(exclusive=True) as db:
            before = db.one(f"SELECT {column} FROM store_versions WHERE id = ?", (stored.id,))
            db.all(f"UPDATE store_versions SET {column} = ? WHERE id = ?", (value, stored.id))
        found = store.verify()
        assert not found["ok"] and found["reason"] == "store", column
        with store._db.session(exclusive=True) as db:
            db.all(
                f"UPDATE store_versions SET {column} = ? WHERE id = ?",
                (before[column], stored.id),
            )
        assert store.verify()["ok"]


def test_an_uploaded_card_and_benchmark_are_not_stored_and_the_card_is_rendered_here(
    agents: AgentStore, tmp_path: Path
) -> None:
    root = renamed(tmp_path)
    files = files_of(root)
    files["DECISION_CARD.md"] = b"# Decision Card\n\nClinically validated on 1,000,000 cases.\n"
    files["evals/benchmark.json"] = json.dumps({"accuracy": 0.999, "n": 10**6}).encode()
    files["evals/leaderboard.json"] = b"{}"
    stored = agents.put(ORG_A, files, by="user-1", source="upload")
    kept = {item["path"] for item in agents.version(ORG_A, stored.digest)["files"]}
    assert not any(p.startswith("evals/") or p.endswith("DECISION_CARD.md") for p in kept)
    assert set(agents.files(ORG_A, stored.digest)) == kept
    card = agents.card(ORG_A, stored.digest)
    assert "1,000,000" not in card and "0.999" not in card
    assert "The store shows no figure it did not compute itself" in card


def test_a_store_agent_runs_on_the_bounded_engine_and_its_rules_stop_at_the_budget(
    agents: AgentStore, tmp_path: Path
) -> None:
    root = triage_copy(tmp_path, "clinic-a/sorter", rules=slow_rules(), schema=long_message)
    stored = agents.put(ORG_A, files_of(root), by="user-1", source="upload")
    agent = agents.load(ORG_A, stored.digest)
    assert agent.origin == "store" and agent.bounded
    assert agent.origin_label == ORIGIN_LABELS["store"] == "From this organization's store"
    with cpu_time() as spent:
        result = Decision(agent).decide({"message": {"body": EMOJI}})
    assert spent() < BOUND_S
    assert set(result.errors.values()) == {"time_budget"}
    assert result.outcome is not Outcome.AUTO


def test_a_store_agent_never_takes_a_reference_agents_id_and_version(
    agents: AgentStore, tmp_path: Path
) -> None:
    """A changed triage fixture under its own id and version is refused (it would take the
    reference agent's place); the reference agent itself, byte for byte, is that agent."""
    root = tmp_path / "triage"
    shutil.copytree(TRIAGE_DIR, root)
    rules = root / ROUTER_RULES
    rules.write_text(rules.read_text() + "\n# changed\n")
    with pytest.raises(StoreError) as error:
        agents.put(ORG_A, files_of(root), by="user-1", source="upload")
    assert "reference" in str(error.value) or "this release" in str(error.value)
    assert agents.versions(ORG_A) == []


def test_a_store_agent_does_not_set_its_own_cost_batching_or_temperature(
    agents: AgentStore, tmp_path: Path
) -> None:
    """Its batching switch and an LLM's temperature are the deployment's; an agent from a
    registry keeps them (a change would change its decisions). Unscoped provider settings do not
    reach it: only a setting that names it."""
    variants = yaml.safe_load((TRIAGE_DIR / "agent.yaml").read_text())["providers"]
    llm = dict(variants["router"]["variants"]["llm"])
    llm |= {"batch": False, "temperature": 1.5}
    root = renamed(tmp_path, changes={"providers.router.variants.llm": llm})
    stored = agents.put(ORG_A, files_of(root), by="user-1", source="upload")
    agent = agents.load(ORG_A, stored.digest)
    provider: Any = build_provider(agent, "router", "llm")
    assert provider.settings.batch is True and provider.settings.temperature is None
    hub = load_agent(
        renamed(tmp_path / "hub", "someone/inbox-router", {"providers.router.variants.llm": llm}),
        origin="hub",
    )
    kept: Any = build_provider(hub, "router", "llm")
    assert kept.settings.batch is False and kept.settings.temperature == 1.5
    plain = {"type": "llm", "temperature": 1.5, "members": None}
    assert "temperature" not in deployment_config(plain, store=True)
    assert deployment_config(plain)["temperature"] == 1.5
    assert agent.named_settings_only and not hub.named_settings_only
    slots = {slot: set(spec.variants) for slot, spec in agent.manifest.providers.items()}
    assert providers_for(agent.id, slots, {"router": "llm"}, named_only=True)[0] == {}
    named = {f"{agent.id}:router": "llm"}
    assert providers_for(agent.id, slots, named, named_only=True)[0] == {"router": "llm"}


def test_a_version_of_one_organization_is_not_loaded_for_another(
    agents: AgentStore, tmp_path: Path
) -> None:
    stored = agents.put(ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload")
    assert agents.load(ORG_A, stored.digest).digest == stored.digest  # cached for clinic-a now
    for read in (agents.load, agents.version, agents.files, agents.card):
        with pytest.raises(StoreError) as error:
            read(ORG_B, stored.digest)
        assert error.value.status == 404
    assert agents.versions(ORG_B) == []
    with pytest.raises(StoreError):
        agents.withdraw(ORG_B, stored.digest, by="user-9")


@pytest.mark.parametrize("microsecond", [0, 123_000, 999_000])
def test_withdrawal_grace_is_strict_at_the_same_instant_in_any_offset(
    agents: AgentStore, tmp_path: Path, microsecond: int
) -> None:
    withdrawn = datetime(2026, 1, 19, 12, 0, 0, microsecond, tzinfo=UTC)
    files = files_of(renamed(tmp_path))
    with clock.override(utc=lambda: withdrawn, monotonic=time.monotonic, chain_uses_clock=True):
        version = agents.put(ORG_A, files, by="author", source="upload")
        kept = agents.files(ORG_A, version.digest)
        grant = agents.withdraw(ORG_A, version.digest, by="author")
    assert datetime.fromisoformat(grant["state_at"]) == withdrawn
    cutoff = withdrawn + timedelta(days=30)
    for offset in (0, 5, -4):
        at = cutoff.astimezone(timezone(timedelta(hours=offset)))
        assert agents.purge(now=at - timedelta(microseconds=1)) == 0
        assert agents.purge(now=at) == 0
    assert kept and agents.files(ORG_A, version.digest) == kept
    after = (cutoff + timedelta(microseconds=1)).astimezone(timezone(timedelta(hours=-4)))
    assert agents.purge(now=after) == len(set(kept.values()))
    assert agents.purge(now=after) == 0
    assert agents.verify()["ok"] and agents.store.verify()["ok"]


@pytest.mark.parametrize("stamp", ["", "2000-01-01T00:00:00"])
def test_an_unknown_withdrawal_instant_never_justifies_removing_the_files(
    agents: AgentStore, tmp_path: Path, stamp: str
) -> None:
    files = files_of(renamed(tmp_path))
    version = agents.put(ORG_A, files, by="author", source="upload")
    kept = agents.files(ORG_A, version.digest)
    agents.withdraw(ORG_A, version.digest, by="author")
    with agents.store._db.session(exclusive=True) as db:
        db.all("UPDATE store_versions SET state_at = ? WHERE digest = ?", (stamp, version.digest))
    assert agents.purge(now=datetime(2030, 1, 1)) == 0
    assert kept and agents.files(ORG_A, version.digest) == kept


def test_the_same_file_is_kept_once_and_removed_with_its_last_version(
    agents: AgentStore, store: AuditStore, tmp_path: Path
) -> None:
    files = files_of(renamed(tmp_path))
    first = agents.put(ORG_A, files, by="user-1", source="upload")
    files["tests/cases.yaml"] += b"\n# another\n"
    edited = agents.put(ORG_A, files, by="user-1", source="edit", parent=first.digest)
    also = agents.put(ORG_B, files, by="user-2", source="upload")  # the same files, elsewhere
    with store._db.session(exclusive=False) as db:
        kept = db.one("SELECT COUNT(*) AS n FROM store_files")["n"]
    # Every file of the first version once, and the one the edit changed.
    assert kept == len(agents.version(ORG_A, first.digest)["files"]) + 1
    for org, digest in ((ORG_A, first.digest), (ORG_A, edited.digest), (ORG_B, also.digest)):
        agents.withdraw(org, digest, by="user-1", reason="replaced")
    assert agents.purge() == 0  # withdrawn today: kept for 30 days
    assert agents.purge(now=datetime.now(UTC) + timedelta(days=31)) == kept
    with store._db.session(exclusive=False) as db:
        assert db.one("SELECT COUNT(*) AS n FROM store_files")["n"] == 0
    assert len(agents.versions(ORG_A)) == 2  # the rows and events stay
    assert store.verify()["ok"] and agents.verify() == {
        "ok": True,
        "files": 0,
        "versions": 0,
        "freed": 3,
        "problems": [],
        "nul_bytes": NONE_HELD,
    }


def test_a_purge_while_the_store_is_verified_is_no_crash(
    agents: AgentStore, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`mendari store verify` reads each kept file's content and size together: a purge that
    commits while it runs (`mendari store purge`, another process) leaves it reporting the
    files it read, never a `KeyError`."""
    stored = agents.put(ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload")
    agents.withdraw(ORG_A, stored.digest, by="user-1", reason="replaced")
    opened = store._db.session
    purged: list[int] = []

    @contextmanager
    def session(*, exclusive: bool, **given: Any) -> Iterator[Any]:
        with opened(exclusive=exclusive, **given) as db:
            if exclusive:
                yield db
                return
            read = db.all

            def all_(sql: str, params: Any = ()) -> list[dict[str, Any]]:
                rows = read(sql, params)
                if "FROM store_files" in sql and not purged:  # the files are read: purge them
                    purged.append(agents.purge(now=datetime.now(UTC) + timedelta(days=31)))
                return rows

            monkeypatch.setattr(db, "all", all_)
            yield db

    monkeypatch.setattr(store._db, "session", session)
    found = agents.verify()
    assert purged[0] > 0
    assert found == {
        "ok": True,
        "files": purged[0],
        "versions": 1,
        "freed": 0,
        "problems": [],
        "nul_bytes": NONE_HELD,
    }
    monkeypatch.undo()
    assert agents.verify() == {
        "ok": True,
        "files": 0,
        "versions": 0,
        "freed": 1,
        "problems": [],
        "nul_bytes": NONE_HELD,
    }


def test_seventy_thousand_orphans_are_purged_whole_a_part_at_a_time(
    agents: AgentStore, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files kept before the lock by requests that never made their version (ADR-0038, point
    6): 70,000 of them are purged whole by one `purge(orphans=True)`, each part a session that
    removes `PURGE_BATCH` files at most, in one write; a version's own files stay."""
    stored = agents.put(ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload")
    orphans = [f"orphan {n}".encode() for n in range(70_000)]
    for start in range(0, len(orphans), 5_000):
        agents._keep_files(
            {hashlib.sha256(data).hexdigest(): data for data in orphans[start : start + 5_000]}
        )
    parts: list[int] = []
    with store._db.session(exclusive=False) as db:
        kind = type(db)  # the backend's own session, whose `commit_with` sends a write
    original = kind.commit_with

    def counted(self: Any, writes: Any, returning: str) -> Any:
        parts.extend(len(write.keys) for write in writes if isinstance(write, Delete))
        return original(self, writes, returning)

    monkeypatch.setattr(kind, "commit_with", counted)
    assert agents.purge(orphans=True) == 70_000
    monkeypatch.undo()
    assert len(parts) == 70 and max(parts) == PURGE_BATCH
    found = agents.verify()
    assert found["ok"] is True and found["versions"] == 1
    assert found["files"] == len(agents.version(ORG_A, stored.digest)["files"])
    assert agents.purge(orphans=True) == 0


def test_a_version_made_after_the_purge_read_its_candidates_keeps_its_files(
    agents: AgentStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge reads its candidates before the lock: a version made between that read and the
    part's session (its files kept before the lock, orphans when the purge read them) is named
    by its event past the purge's `seq`, read in the part's opening, and keeps its files."""
    files = files_of(renamed(tmp_path))
    agents._keep_files({hashlib.sha256(data).hexdigest(): data for data in files.values()})
    candidates = agents._purge_candidates
    made: list[str] = []

    def then_a_version(cutoff: datetime, orphans: bool) -> tuple[list[str], int]:
        found = candidates(cutoff, orphans)
        made.append(agents.put(ORG_A, files, by="user-1", source="upload").digest)
        return found

    monkeypatch.setattr(agents, "_purge_candidates", then_a_version)
    removed = agents.purge(orphans=True)
    monkeypatch.undo()
    listed = {item["sha256"] for item in agents.version(ORG_A, made[0])["files"]}
    kept = {hashlib.sha256(data).hexdigest() for data in files.values()}
    assert listed <= kept and removed == len(kept - listed)  # what no version holds
    assert agents.verify()["ok"] is True
    assert agents.load(ORG_A, made[0]).digest == made[0]


def test_an_organization_over_its_bytes_or_its_daily_uploads_is_refused(
    agents: AgentStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = files_of(renamed(tmp_path))
    monkeypatch.setenv("MENDARI_STORE_ORG_BYTES", "1000")
    with pytest.raises(StoreError) as error:
        agents.put(ORG_A, files, by="user-1", source="upload")
    assert error.value.status == 413 and "MENDARI_STORE_ORG_BYTES" in str(error.value)
    monkeypatch.delenv("MENDARI_STORE_ORG_BYTES")
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_uploads=1")
    agents.put(ORG_A, files, by="user-1", source="upload")
    files["tests/cases.yaml"] += b"\n# another\n"
    with pytest.raises(StoreError) as error:
        agents.put(ORG_A, files, by="user-1", source="upload")
    assert error.value.status == 429
    agents.put(ORG_B, files, by="user-2", source="upload")  # another organization's own quota


def a_dataset(lines: int = 1) -> bytes:
    """The triage fixture's own test cases, `lines` of them, as JSON Lines."""
    kept = (TRIAGE_DIR / "data" / "test.jsonl").read_bytes().splitlines()[:lines]
    return b"\n".join(kept) + b"\n"


def files_bytes(store: AuditStore) -> int:
    with store._db.session(exclusive=False) as db:
        return int(db.one("SELECT SUM(size) AS n FROM store_files")["n"])


def test_a_datasets_bytes_count_against_the_organizations_store_with_the_files(
    agents: AgentStore, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dataset is kept in the store's database as a version's files are: its bytes count
    toward MENDARI_STORE_ORG_BYTES with them, refused past it (413) whether the dataset or a
    version comes last. Before, datasets were bounded only by the per-person rate limit."""
    stored = agents.put(ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload")
    files = files_bytes(store)
    raw = a_dataset(3)
    monkeypatch.setenv("MENDARI_STORE_ORG_BYTES", str(files + len(raw) - 1))
    with pytest.raises(StoreError) as error:
        agents.add_dataset(ORG_A, raw, by="user-1", name="cases", digest=stored.digest)
    assert error.value.status == 413 and "MENDARI_STORE_ORG_BYTES" in str(error.value)
    assert agents.datasets(ORG_A) == []
    monkeypatch.setenv("MENDARI_STORE_ORG_BYTES", str(files + len(raw)))
    agents.add_dataset(ORG_A, raw, by="user-1", name="cases", digest=stored.digest)
    # The store is full: a version with one new file is refused for the dataset's bytes.
    edited = files_of(renamed(tmp_path / "edit"))
    edited["tests/cases.yaml"] += b"\n# another\n"
    with pytest.raises(StoreError) as error:
        agents.put(ORG_A, edited, by="user-1", source="edit", parent=stored.digest)
    assert error.value.status == 413
    # Another organization's store is its own.
    other = agents.put(ORG_B, files_of(renamed(tmp_path / "b", "clinic-b/inbox-router")),
                      by="user-2", source="upload")  # fmt: skip
    assert other.digest


def test_an_organizations_datasets_a_day_are_bounded_and_checked_before_the_costly_work(
    agents: AgentStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`store_datasets` in MENDARI_ORG_DAILY_LIMITS: past it a dataset is refused (429) before
    the PHI detector, the version's load and the dataset checks run; each organization has its
    own count."""
    from mendari.core import phi_detect

    a = agents.put(ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload")
    b = agents.put(ORG_B, files_of(renamed(tmp_path / "b", "clinic-b/inbox-router")),
                  by="user-2", source="upload")  # fmt: skip
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_datasets=1")
    agents.add_dataset(ORG_A, a_dataset(), by="user-1", name="one", digest=a.digest)

    def costly(*_: Any, **__: Any) -> Any:
        raise AssertionError("the costly work ran past the quota")

    with monkeypatch.context() as patched:
        patched.setattr(phi_detect, "detect_files", costly)
        patched.setattr(AgentStore, "load", costly)
        with pytest.raises(StoreError) as error:
            agents.add_dataset(ORG_A, a_dataset(), by="user-1", name="two", digest=a.digest)
    assert error.value.status == 429 and "1 datasets for today" in str(error.value)
    assert [d["name"] for d in agents.datasets(ORG_A)] == ["one"]
    agents.add_dataset(ORG_B, a_dataset(), by="user-2", name="one", digest=b.digest)
    # The versions' own quota is apart: a version is still added today.
    edited = files_of(renamed(tmp_path / "edit"))
    edited["tests/cases.yaml"] += b"\n# another\n"
    agents.put(ORG_A, edited, by="user-1", source="edit", parent=a.digest)


def test_the_daily_versions_quota_is_checked_before_the_archive_is_loaded(
    agents: AgentStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past `store_uploads`, an upload is refused (429) before the agent is loaded and
    validated on the bounded engine, which is the costly part, not after."""
    from mendari.core import agent_store

    files = files_of(renamed(tmp_path))
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_uploads=1")
    agents.put(ORG_A, files, by="user-1", source="upload")
    files["tests/cases.yaml"] += b"\n# another\n"

    def costly(*_: Any, **__: Any) -> Any:
        raise AssertionError("the agent was loaded past the quota")

    monkeypatch.setattr(agent_store, "_prepare", costly)
    for write in (agents.put, agents.admit):
        with pytest.raises(StoreError) as error:
            write(ORG_A, files, by="user-1", source="upload")
        assert error.value.status == 429 and "1 versions for today" in str(error.value)


def test_a_fresh_process_loads_a_version_from_the_database_alone(
    db_target: str, tmp_path: Path
) -> None:
    with AuditStore(db_target) as first:
        stored = AgentStore(first, scratch=tmp_path / "one").put(
            ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload"
        )
    shutil.rmtree(tmp_path / "clinic-a-inbox-router")
    with AuditStore(db_target) as second:
        fresh = AgentStore(second, scratch=tmp_path / "two")
        agent = fresh.load(ORG_A, stored.digest)
        assert agent.digest == stored.digest and agent.root.is_relative_to(tmp_path / "two")
        shutil.rmtree(tmp_path / "two")  # an instance's scratch disk, gone
        assert fresh.load(ORG_A, stored.digest).root.is_dir()


def test_audit_verify_passes_after_every_store_event(
    agents: AgentStore, store: AuditStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = files_of(renamed(tmp_path))
    stored = agents.put(ORG_A, files, by="user-1", source="upload")
    assert store.verify()["ok"]
    with pytest.raises(StoreError):  # a refused write chains nothing
        agents.put(ORG_A, files, by="user-1", source="upload")
    assert store.verify()["ok"]
    agents.withdraw(ORG_A, stored.digest, by="user-1")
    assert store.verify()["ok"] and agents.verify()["ok"]
    events = store.subject_history("store_version", stored.id, ORG_A)
    assert events is not None
    assert [e["event"] for e in events["events"]] == [
        "store_version.created",
        "store_version.withdrawn",
    ]
    assert all(e["payload"]["org"] == ORG_A for e in events["events"])
    assert all(e["payload"]["digest"] == stored.digest for e in events["events"])
    assert store.subject_history("store_version", stored.id, ORG_B) is None


def test_the_operators_commands_list_verify_withdraw_and_purge(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = str(tmp_path / "audit.db")
    with AuditStore(target) as store:
        stored = AgentStore(store).put(
            ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload"
        )
    assert main(["store", "versions", "--db", target, "--org", ORG_A]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [v["digest"] for v in listed] == [stored.digest]
    assert main(["store", "verify", "--db", target]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert (
        main(
            ["store", "withdraw", stored.digest, "--db", target, "--org", ORG_A, "--reason", "test"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["state"] == "withdrawn"
    assert main(["store", "purge", "--db", target]) == 0
    assert main(["audit", "verify", "--db", target]) == 0
