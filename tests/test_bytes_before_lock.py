# SPDX-License-Identifier: Apache-2.0
"""Bytes before the lock (notes/plans/e3-completion.md, section 2.6; ADR-0038, point 6): a
version's files (`store_files`) and a publish's archive (`hub_archives`) are written before the
chain's lock, in an unchained transaction of their own, after every check that can refuse them
ran on a reader; the exclusive session finds them by their keys, and writes again those a purge
removed between (a version's, while each try loses files no earlier one did: a purge's parts).
The trial T4's cases, kept, on both databases:

- a purge between a version's files and its version: the version written, its files there, the
  chain verified; and the same for `purge-archives` against a publish; and two parts of one
  purge each taking another of the version's files between its sessions: still written;
- an organization over its bytes: its refused uploads leave no bytes, however often sent;
- a refused publish leaves no archive: refused on the reader, nothing written; refused under the
  lock (its key revoked meanwhile), its archive removed by its own session;
- a deleted version published again leaves its archive deleted, and so does a republish that
  passed the reader's check before the takedown: its own refused session removes the bytes;
- a refused publish's removal against a concurrent publish of the same archive, in both orders:
  the committed version's archive is there after, and the other's session tried once more.

The orders are forced where the code runs them (each store's write before the lock is wrapped
to run the other side there), on one thread: what each session reads is what the other left."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari.cli import main
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.audit import AuditStore
from mendari.core.registry import resolve_agent
from mendari.errors import HubError
from mendari.hub import archive
from mendari.hub.opening import found_in
from mendari.hub.registry import RegistryStore, _drop_refused_archive, _publish_reads
from tests.conftest import Registry
from tests.test_agent_store import ORG_A, a_dataset, files_of, renamed

TRIAGE_ID = "mendari-test/triage"


def count(store: Any, table: str) -> int:
    with store._db.session(exclusive=False) as db:
        row = db.one(f"SELECT COUNT(*) AS n FROM {table}")
    return int(row["n"])


@pytest.fixture
def agents(store: AuditStore, tmp_path: Path) -> Iterator[AgentStore]:
    yield AgentStore(store, scratch=tmp_path / "scratch")


def wrapped(
    monkeypatch: pytest.MonkeyPatch, cls: type, name: str, after: Callable[[int], None]
) -> list[int]:
    """`cls.name` (a write before the lock) run as ever, then `after(n)`, its `n`th call's;
    the calls, counted."""
    original = getattr(cls, name)
    calls: list[int] = []

    def run(self: Any, *args: Any) -> None:
        original(self, *args)
        calls.append(len(calls))
        after(calls[-1])

    monkeypatch.setattr(cls, name, run)
    return calls


# -- the agent store ------------------------------------------------------------------------------


def test_a_purge_between_a_versions_files_and_its_version_is_met_by_keeping_them_again(
    agents: AgentStore, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = files_of(renamed(tmp_path))
    purged: list[int] = []

    def purge(n: int) -> None:
        if n == 0:  # the files no version names yet: the scheduled job's part
            purged.append(agents.purge(orphans=True))

    calls = wrapped(monkeypatch, AgentStore, "_keep_files", purge)
    stored = agents.put(ORG_A, files, by="user-1", source="upload")
    assert purged == [count(store, "store_files")]  # every file it kept, and only those
    assert calls == [0, 1]  # kept, removed, kept again: the version's session tried once more
    assert agents.version(ORG_A, stored.digest)["digest"] == stored.digest
    assert agents.verify()["ok"] and store.verify()["ok"]


def test_two_parts_of_a_purge_each_taking_one_of_a_versions_files_leave_it_stored(
    agents: AgentStore, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge removes its files in parts, one session each, and a file is in one part: two
    parts can take two of a version's files between its sessions (one before each). Each try
    loses only files no earlier try lost, so the version is tried again and stored."""
    files = files_of(renamed(tmp_path))
    candidates = AgentStore._purge_candidates

    def part(n: int) -> int:
        """One part of the orphans' purge: its candidates' `n`th (sorted) alone, as a part
        holds it; the version's files are the only ones kept, so each `n` another of them."""

        def one(self: AgentStore, cutoff: datetime, orphans: bool) -> tuple[list[str], int]:
            found, seen = candidates(self, cutoff, orphans)
            assert len(found) >= 2
            return found[n : n + 1], seen

        with monkeypatch.context() as patch:
            patch.setattr(AgentStore, "_purge_candidates", one)
            return agents.purge(orphans=True)

    taken: list[int] = []

    def purge(n: int) -> None:
        if n < 2:  # before the first session one file goes, before the second another
            taken.append(part(n))

    calls = wrapped(monkeypatch, AgentStore, "_keep_files", purge)
    stored = agents.put(ORG_A, files, by="user-1", source="upload")
    assert taken == [1, 1]  # each part removed its one file
    assert calls == [0, 1, 2]  # kept, then each lost file kept again: three sessions
    listed = agents.version(ORG_A, stored.digest)["files"]
    assert len(agents.files(ORG_A, stored.digest)) == len(listed)  # each there, its hash checked
    assert agents.verify()["ok"] and store.verify()["ok"]


def test_a_purge_every_time_is_store_busy_and_leaves_no_version(
    agents: AgentStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = files_of(renamed(tmp_path))

    def purge(n: int) -> None:
        agents.purge(orphans=True)

    wrapped(monkeypatch, AgentStore, "_keep_files", purge)
    with pytest.raises(Exception) as busy:
        agents.put(ORG_A, files, by="user-1", source="upload")
    assert type(busy.value).__name__ == "StoreBusy"
    assert agents.versions(ORG_A) == []


def test_an_organization_over_its_bytes_leaves_no_bytes_however_often_refused(
    agents: AgentStore, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = files_of(renamed(tmp_path))
    monkeypatch.setenv("MENDARI_STORE_ORG_BYTES", "1000")
    for _ in range(3):
        with pytest.raises(StoreError) as refused:
            agents.put(ORG_A, files, by="user-1", source="upload")
        assert refused.value.status == 413
    assert count(store, "store_files") == 0


def test_datasets_in_flight_together_pass_the_byte_quota_by_at_most_one_dataset_each(
    agents: AgentStore, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dataset's byte quota is read on a reader before the lock, as a version's is: two
    datasets of one organization in flight together each pass it on the bytes kept before them,
    so the store passes it by at most the other's size as kept, (k - 1) datasets for k in flight
    (docs/operations/agent-store.md); once they are kept, the next is refused (413)."""
    stored = agents.put(ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload")
    raw = a_dataset(3)
    agents.add_dataset(ORG_A, raw, by="user-1", name="sized", digest=stored.digest)
    with store._db.session(exclusive=False) as db:
        size = int(db.one("SELECT SUM(size) AS n FROM store_datasets")["n"])
        files = int(db.one("SELECT SUM(size) AS n FROM store_files")["n"])
    monkeypatch.setenv("MENDARI_STORE_ORG_BYTES", str(files + 2 * size))  # room for one more

    def second(n: int) -> None:
        # The first dataset's checks are its quotas' before the costly work (0) and the reader's
        # before the lock (1): past that one, the second is checked and kept before it commits.
        if n == 1:
            agents.add_dataset(ORG_A, raw, by="user-1", name="second", digest=stored.digest)

    calls = wrapped(monkeypatch, AgentStore, "_refuse_over_bytes", second)
    agents.add_dataset(ORG_A, raw, by="user-1", name="first", digest=stored.digest)
    assert calls == [0, 1, 2, 3]  # two checks each, every one passed
    with store._db.session(exclusive=False) as db:
        held = int(db.one("SELECT SUM(size) AS n FROM store_datasets")["n"])
    assert held == 3 * size  # both kept: the quota passed by one dataset's size as kept
    assert files + held - (files + 2 * size) <= size
    monkeypatch.undo()
    monkeypatch.setenv("MENDARI_STORE_ORG_BYTES", str(files + 2 * size))
    with pytest.raises(StoreError) as refused:
        agents.add_dataset(ORG_A, raw, by="user-1", name="third", digest=stored.digest)
    assert refused.value.status == 413


def test_a_version_refused_as_kept_already_writes_no_bytes(
    agents: AgentStore, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = files_of(renamed(tmp_path))
    agents.put(ORG_A, files, by="user-1", source="upload")
    kept = count(store, "store_files")
    calls = wrapped(monkeypatch, AgentStore, "_keep_files", lambda n: None)
    with pytest.raises(StoreError) as again:
        agents.put(ORG_A, files, by="user-1", source="upload")
    assert again.value.status == 409 and calls == [] and count(store, "store_files") == kept


def test_the_orphans_purge_never_takes_a_withdrawn_versions_files(
    agents: AgentStore, store: AuditStore, tmp_path: Path
) -> None:
    files = files_of(renamed(tmp_path))
    stored = agents.put(ORG_A, files, by="user-1", source="upload")
    kept = count(store, "store_files")
    agents.withdraw(ORG_A, stored.digest, by="user-1")
    assert kept > 0 and agents.purge(orphans=True) == 0
    assert count(store, "store_files") == kept


# -- the registry ---------------------------------------------------------------------------------


def archived(registry: Registry) -> tuple[str, str, str, bytes]:
    """The triage fixture's archive, signed by its namespace's key: namespace, name, version and
    bytes."""
    agent = resolve_agent(TRIAGE_ID)
    _, key = registry.fixture_publisher()
    namespace, name = agent.id.split("/")
    return namespace, name, agent.version, archive.build(agent, key)


def archives(registry: Registry) -> int:
    return count(registry.operator, "hub_archives")


def test_a_publish_refused_on_the_reader_writes_no_archive(registry: Registry) -> None:
    assert registry.publish().status_code == 201
    assert archives(registry) == 1
    assert registry.publish().status_code == 409  # immutable: refused before any byte
    assert archives(registry) == 1
    namespace, name, _, data = archived(registry)
    with pytest.raises(HubError):  # another version, signed by a key nobody registered
        registry.operator.publish(namespace, name, "9.9.9", data)
    assert archives(registry) == 1


def test_a_publish_refused_under_the_lock_removes_the_archive_it_kept(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its key revoked between the reader's check and the registry's lock: refused there, and
    its archive removed as its own session's write."""
    namespace, name, version, data = archived(registry)
    key_id = archive.key_id(registry.fixture_publisher()[1].public_key())

    def revoke(n: int) -> None:
        registry.operator.revoke_key(namespace, key_id, reason="lost", by="operator")

    wrapped(monkeypatch, RegistryStore, "_keep_archive", revoke)
    with pytest.raises(HubError, match="not trusted"):
        registry.operator.publish(namespace, name, version, data)
    assert archives(registry) == 0
    assert registry.operator.verify()["ok"]


def test_a_deleted_version_published_again_leaves_its_archive_deleted(
    registry: Registry, db_target: str
) -> None:
    """Deleted, then published again: refused on the reader (its tombstone names it). And a
    republish whose reader's check passed before the version was published and taken down:
    its archive is written again before the lock, its session refuses it (published) and
    removes the bytes, which no version that is not deleted needs."""
    namespace, name, version, data = archived(registry)
    assert registry.publish().status_code == 201
    registry.operator.delete(namespace, name, version, reason="must not carry", by="operator")
    assert archives(registry) == 0
    assert registry.publish().status_code == 409
    assert archives(registry) == 0

    with RegistryStore(db_target) as other, pytest.raises(HubError, match="immutable"):
        _publish_past_reader(other, namespace, name, version, data)
    assert archives(registry) == 0
    assert registry.operator.verify()["ok"]


def _publish_past_reader(
    store: RegistryStore, namespace: str, name: str, version: str, data: bytes
) -> None:
    """A publish whose reader's checks all passed (they ran before the version was published
    and taken down): its archive kept before the lock, then its locked session, which reads
    the version again and refuses it."""
    sha = hashlib.sha256(data).hexdigest()
    store._keep_archive(sha, data)
    opening = _publish_reads(None, namespace, name, version, "", sha)
    with store._db.session(exclusive=True, reads=opening.reads) as db:
        found = found_in(db, opening)
        if found.rows("version"):
            _drop_refused_archive(db, found, namespace, name, version, sha)
            raise HubError(f"{namespace}/{name}@{version} is published; versions are immutable")


@pytest.mark.parametrize("first", ["refused", "published"])
def test_a_refused_publishs_removal_and_a_publish_of_the_same_archive_in_either_order(
    registry: Registry, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Two publishes of one archive: one refused under the lock, whose session removes the
    archive where no live version needs it, and one that commits. Refused first: the other's
    session finds the archive gone, keeps it again and is published, with its archive. Published
    first: the refused one's removal finds the version live and keeps the archive."""
    namespace, name, version, data = archived(registry)
    sha = hashlib.sha256(data).hexdigest()

    def refused_session_removes() -> None:
        opening = _publish_reads(None, namespace, name, version, "", sha)
        with registry.operator._db.session(exclusive=True, reads=opening.reads) as db:
            _drop_refused_archive(db, found_in(db, opening), namespace, name, version, sha)

    if first == "refused":

        def between(n: int) -> None:
            if n == 0:  # after the publish kept its archive, before its lock
                refused_session_removes()

        calls = wrapped(monkeypatch, RegistryStore, "_keep_archive", between)
        assert registry.publish().status_code == 201
        assert calls == [0, 1]  # kept again once, by the publish that met it gone
    else:
        assert registry.publish().status_code == 201
        refused_session_removes()
    assert archives(registry) == 1
    assert registry.client.get(f"/v1/agents/{TRIAGE_ID}/{version}/archive").status_code == 200
    assert registry.operator.verify()["ok"]


def test_purge_archives_against_a_publish_never_leaves_a_version_without_its_archive(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`purge-archives` runs between a publish's archive and its version: it removes the
    archive no version names yet; the publish's session finds it gone, keeps it again and is
    published with it. Then nothing is left to purge."""
    purged: list[dict[str, list[str]]] = []

    def purge(n: int) -> None:
        if n == 0:
            purged.append(registry.operator.purge_archives())

    calls = wrapped(monkeypatch, RegistryStore, "_keep_archive", purge)
    assert registry.publish().status_code == 201
    assert len(purged[0]["removed"]) == 1 and calls == [0, 1]
    assert registry.operator.purge_archives(dry_run=True) == {"found": [], "removed": []}
    assert registry.operator.verify()["ok"]


def test_purge_archives_lists_then_removes_only_what_no_live_version_needs(
    registry: Registry,
) -> None:
    """An archive a publish that died left, of the very agent and version published (signed by
    another key: other bytes), is keyed by the version row its manifest names and removed, as
    that row names another archive; the published one stays. Bytes that are no archive (never
    kept by a publish, which verifies first) are listed and left."""
    assert registry.publish().status_code == 201
    left = archive.build(resolve_agent(TRIAGE_ID), Ed25519PrivateKey.generate())
    junk = b"bytes that are no archive"
    for data in (left, junk):
        registry.operator._keep_archive(hashlib.sha256(data).hexdigest(), data)
    dry = registry.operator.purge_archives(dry_run=True)
    shas = sorted(hashlib.sha256(data).hexdigest() for data in (left, junk))
    assert dry == {"found": shas, "removed": []}
    assert archives(registry) == 3
    assert registry.operator.purge_archives()["removed"] == [hashlib.sha256(left).hexdigest()]
    assert archives(registry) == 2 and registry.operator.verify()["ok"]
    version = archived(registry)[2]
    assert registry.client.get(f"/v1/agents/{TRIAGE_ID}/{version}/archive").status_code == 200


def test_the_purge_archives_command_lists_then_removes_on_the_registrys_database(
    registry: Registry, db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """`mendari registry purge-archives --db` on the registry's database (a file, or a Postgres
    URL): with `--dry-run` it prints the orphan found and removes nothing; without, it removes
    it and prints both lists, and the chain still verifies."""
    assert registry.publish().status_code == 201
    left = archive.build(resolve_agent(TRIAGE_ID), Ed25519PrivateKey.generate())
    sha = hashlib.sha256(left).hexdigest()
    registry.operator._keep_archive(sha, left)
    capsys.readouterr()
    assert main(["registry", "purge-archives", "--db", db_target, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out) == {"found": [sha], "removed": []}
    assert archives(registry) == 2
    assert main(["registry", "purge-archives", "--db", db_target]) == 0
    assert json.loads(capsys.readouterr().out) == {"found": [sha], "removed": [sha]}
    assert archives(registry) == 1 and registry.operator.verify()["ok"]
