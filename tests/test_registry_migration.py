# SPDX-License-Identifier: Apache-2.0
"""Opening the registry's log under the new fence, with the old chain intact (ADR-0039)."""

from __future__ import annotations

import base64
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core.audit import GENESIS, _canonical, _chain_hash
from mendari.core.migration import migrate_database
from mendari.errors import HubError, MendariError, NotMigrated
from mendari.hub.registry import RegistryStore, _row_sha
from tests.conftest import Registry
from tests.support.log_tables import direct
from tests.support.released import BASELINES, catalog, contents, downgrade, mark_of
from tests.test_hub_client import SHIPPED
from tests.test_registry_chain import NAME, NAMESPACE, TRIAGE
from tests.test_registry_claims import Claimed
from tests.test_registry_statements import recall_of, source, statements

ORIGIN = "registry.example/test's-log"
SUBJECT = f"{TRIAGE.id}@{TRIAGE.version}"
OLD_KINDS = {"agent.submitted": "agent.published", "agent.recalled": "agent.yanked"}


def chain(target: str) -> list[tuple[Any, ...]]:
    with direct(target) as db:
        return db.all(
            "SELECT seq, subject, event, payload, created_at, prev_hash, hash FROM hub_events "
            "ORDER BY seq"
        )


def as_released(store: RegistryStore, target: str, mark: int = 3) -> None:
    """Give the test's synthetic records the pre-log event names and hashes, keeping seq gaps."""
    with store._db.session(exclusive=True) as db:
        db.all("DELETE FROM hub_events WHERE event IN ('agent.published', 'agent.yanked')")
        for new, old in OLD_KINDS.items():
            db.all("UPDATE hub_events SET event = ? WHERE event = ?", (old, new))
        # Move a time backwards before the bridge. Such an old event must never become a leaf.
        db.all("UPDATE hub_events SET created_at = '2025-01-01T00:00:00.000+00:00' WHERE seq = 2")
    rehash(target)
    downgrade(target, "registry", to=mark)
    assert store.verify()["ok"]


def rehash(target: str) -> None:
    previous = GENESIS
    with direct(target) as db:
        for seq, subject, kind, body, when, _, _ in chain(target):
            digest = _chain_hash(previous, subject, kind, body, when)
            db.all(
                "UPDATE hub_events SET prev_hash = ?, hash = ? WHERE seq = ?",
                (previous, digest, seq),
            )
            previous = digest


@pytest.mark.parametrize("fault", ["name", "seed", "missing", "acceptance"])
def test_invalid_signing_settings_are_refused_before_an_origin_is_committed(
    db_target: str, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    with RegistryStore(db_target) as store:
        as_released(store, db_target)
    before = catalog(db_target), contents(db_target)
    acceptance_seed = base64.b64encode(bytes([3]) * 32).decode()
    if fault != "acceptance":
        monkeypatch.setenv("MENDARI_REGISTRY_SIGNING_KEY", acceptance_seed)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "example.org/engine-log")
    monkeypatch.setenv("MENDARI_LOG_KEY", base64.b64encode(bytes([1]) * 32).decode())
    monkeypatch.setenv(
        "MENDARI_REGISTRY_LOG_ORIGIN", "example.org/engine-log" if fault == "name" else ORIGIN
    )
    seed = bytes([1 if fault == "seed" else 2]) * 32
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(seed).decode())
    if fault == "missing":
        monkeypatch.delenv("MENDARI_REGISTRY_LOG_ORIGIN")
    for check in (True, False):
        with pytest.raises(MendariError, match=r"different|requires"):
            migrate_database(db_target, check=check)
        assert (catalog(db_target), contents(db_target)) == before
    with pytest.raises(MendariError, match=r"different|requires"):
        RegistryStore(db_target, migrate=True).close()
    assert (catalog(db_target), contents(db_target)) == before
    monkeypatch.setenv("MENDARI_REGISTRY_SIGNING_KEY", acceptance_seed)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(bytes([2]) * 32).decode())
    assert any(state.due for state in migrate_database(db_target, check=True))
    migrate_database(db_target)
    with RegistryStore(db_target) as current:
        assert current.verify()["ok"]


@pytest.mark.parametrize("conflict", ["origin", "first", "rotated", "next"])
def test_registry_preflight_checks_the_engine_even_without_its_environment(
    db_target: str, monkeypatch: pytest.MonkeyPatch, conflict: str
) -> None:
    from mendari.core.log.integrator import Integrator

    engine = "example.org/engine-history"
    first, rotated = bytes([7]) * 32, bytes([8]) * 32
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", engine)
    with AuditStore(db_target) as store:
        writer = Integrator(store, first, rotated, origin=engine)
        assert writer.turn(heartbeat=True).signed
        assert writer.turn(introduce=True).signed
    with RegistryStore(db_target) as registry:
        as_released(registry, db_target)
    monkeypatch.delenv("MENDARI_LOG_ORIGIN")
    monkeypatch.setenv("MENDARI_REGISTRY_SIGNING_KEY", base64.b64encode(bytes([9]) * 32).decode())
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", engine if conflict == "origin" else ORIGIN)
    seed = {"first": first, "rotated": rotated}.get(conflict, bytes([5]) * 32)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(seed).decode())
    if conflict == "next":
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_NEXT_KEY", base64.b64encode(rotated).decode())
    before = catalog(db_target), contents(db_target)
    for check in (True, False):
        with pytest.raises(MendariError, match="different"):
            migrate_database(db_target, check=check)
        assert (catalog(db_target), contents(db_target)) == before
    with pytest.raises(MendariError, match="different"):
        RegistryStore(db_target, migrate=True).close()
    assert (catalog(db_target), contents(db_target)) == before
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(bytes([5]) * 32).decode())
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_NEXT_KEY", raising=False)
    assert any(state.due for state in migrate_database(db_target, check=True))
    assert any(state.migrated for state in migrate_database(db_target))


def test_a_fresh_registry_also_checks_the_engine_before_making_tables(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ORIGIN)
    AuditStore(db_target).close()
    monkeypatch.delenv("MENDARI_LOG_ORIGIN")
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match="different"):
        RegistryStore(db_target).close()
    assert (catalog(db_target), contents(db_target)) == before


def test_the_first_registry_signer_must_match_an_existing_shipped_root(
    db_target: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mendari import log_format as fmt
    from mendari.core.log.heads import verifier_key
    from mendari.hub import acceptance, yank

    with RegistryStore(db_target) as store:
        as_released(store, db_target)
    before = catalog(db_target), contents(db_target)
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(bytes([21]) * 32).decode())
    signer = yank.registry_key()
    assert signer is not None
    first = bytes([22]) * 32
    origin = "registry.example/installed"
    root = {"origin": origin, "keys": [fmt.key_text(verifier_key(origin, first))]}
    path = tmp_path / "keys.json"
    path.write_text(
        json.dumps(
            {
                "format": "mendari.registry-keys/2",
                "keys": [{**yank.registry_public(signer), "log": root}],
            }
        )
    )
    monkeypatch.setattr(acceptance, "KEYS_FILE", path)
    for name, seed in [(ORIGIN, first), (origin, bytes([23]) * 32)]:
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", name)
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(seed).decode())
        for check in (True, False):
            with pytest.raises(MendariError, match="shipped identity"):
                migrate_database(db_target, check=check)
            assert (catalog(db_target), contents(db_target)) == before
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(first).decode())
    assert any(state.migrated for state in migrate_database(db_target))


@pytest.mark.parametrize("broken", ["origin", "root", "introduction"])
def test_the_migration_refuses_incomplete_engine_identity_evidence(
    db_target: str, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    from mendari.core.log.integrator import Integrator

    with AuditStore(db_target) as engine:
        writer = Integrator(engine, bytes([31]) * 32, bytes([32]) * 32)
        assert writer.turn(heartbeat=True).signed and writer.turn(introduce=True).signed
    with RegistryStore(db_target) as store:
        as_released(store, db_target)
    with direct(db_target) as db:
        if broken == "introduction":
            db.all("UPDATE log_leaves SET introduction = 'invalid' WHERE seq IS NULL")
        else:
            db.all("DELETE FROM settings WHERE name = ?", (f"log.{broken}",))
    before = catalog(db_target), contents(db_target)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    monkeypatch.setenv("MENDARI_REGISTRY_SIGNING_KEY", base64.b64encode(bytes([33]) * 32).decode())
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(bytes([34]) * 32).decode())
    with pytest.raises(MendariError, match="stored engine"):
        migrate_database(db_target, check=True)
    with pytest.raises(MendariError, match="stored engine"):
        RegistryStore(db_target, migrate=True).close()
    assert (catalog(db_target), contents(db_target)) == before


def test_new_registry_has_a_separate_empty_bridge_and_fixed_origin(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    AuditStore(db_target).close()
    RegistryStore(db_target).close()
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "moved.example/log")
    RegistryStore(db_target, migrate=True).close()
    with direct(db_target) as db:
        assert db.all("SELECT key, value FROM hub_meta ORDER BY key") == [
            ("log.origin", ORIGIN),
            ("schema", "mendari-registry/4"),
        ]
        assert db.all("SELECT leaf, seq FROM hub_log_leaves") == [(0, 0)]
        assert db.all("SELECT leaf, seq FROM log_leaves") == [(0, 0)]
        assert db.all("SELECT value FROM settings WHERE name = 'log.origin'") != [(ORIGIN,)]
    made = catalog(db_target)
    for name in ("log_leaves", "log_tiles", "log_heads", "log_walked"):
        assert made["columns"][name] == made["columns"][f"hub_{name}"]


@pytest.mark.parametrize("mark", [1, 2, 3])
@pytest.mark.parametrize("withdrawal", ["none", "yank", "delete", "both"])
def test_opening_restates_listed_versions_once_after_the_real_head(
    registry: Registry, db_target: str, mark: int, withdrawal: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = registry.operator
    made = registry.publish()
    assert made.status_code == 201
    version = TRIAGE.version
    if withdrawal in ("yank", "both"):
        store.recall(NAMESPACE, NAME, version, recall_of(registry), by="publisher")
    if withdrawal in ("delete", "both"):
        store.delete(NAMESPACE, NAME, version, reason="removed", by="operator")
    store.create_namespace("after", "community", "After")
    expected = statements(store)
    if withdrawal in ("delete", "both"):
        expected = [e for e in expected if e[0] == "agent.yanked"]
    as_released(store, db_target, mark)
    before = chain(db_target)
    last, _, _, _, _, _, head = before[-1]
    assert last > len(before)
    old = catalog(db_target), contents(db_target)
    with RegistryStore(db_target) as reader:
        assert isinstance(reader.writes_refused, NotMigrated) and reader.verify()["ok"]
    assert (catalog(db_target), contents(db_target)) == old
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    ready = threading.Barrier(2)

    def upgrade() -> tuple[int, int] | None:
        ready.wait(timeout=10)
        with RegistryStore(db_target, migrate=True) as opened:
            return opened.migrated

    with ThreadPoolExecutor(max_workers=2) as pool:
        changes = [pool.submit(upgrade) for _ in range(2)]
        assert {f.result(timeout=30) for f in changes} == {(mark, 4), None}
    with RegistryStore(db_target, migrate=True) as opened:
        assert opened.migrated is None
        assert opened.verify(head=head)["after_checkpoint"] == len(expected)
        assert opened.verify()["ok"]
        with opened._db.snapshot() as db:
            assert db.all("SELECT leaf, seq FROM hub_log_leaves") == [{"leaf": 0, "seq": last}]
            assert db.one("SELECT value FROM hub_meta WHERE key = 'log.origin'") == {
                "value": ORIGIN
            }
            assert db.all("SELECT * FROM hub_log_heads") == []
            after = db.all("SELECT * FROM hub_events WHERE seq > ? ORDER BY seq", (last,))
        assert chain(db_target)[: len(before)] == before
        assert after[0]["prev_hash"] == head and all(row["writer"] == 4 for row in after)
        assert [(r["event"], r["subject"], json.loads(r["payload"])) for r in after] == expected


@pytest.mark.parametrize("approve", [True, False])
def test_opening_leaves_pending_and_refused_records_private_until_approval(
    registry: Registry, db_target: str, tmp_path: Path, approve: bool
) -> None:
    claim = Claimed(registry, db_target, tmp_path)
    claim.publish()
    claim.recall()
    if not approve:
        registry.operator.decide_claim("acme", approve=False, by="reviewer")
    as_released(registry.operator, db_target)
    before = chain(db_target)
    with RegistryStore(db_target, migrate=True) as store:
        assert chain(db_target) == before
        if approve:
            store.decide_claim("acme", approve=True, by="reviewer")
            assert [
                e[2]["source_sha256"] for e in statements(store) if "source_sha256" in e[2]
            ] == [source(store, "hub_versions", SHIPPED), source(store, "hub_yanks", SHIPPED)]
        assert store.verify()["ok"]


def renumber(store: RegistryStore, target: str, new: str) -> None:
    """A previously admitted version with a number outside the new grammar. Change the chained
    records too, so a check of their row hashes and identifiers must succeed."""
    with store._db.session(exclusive=True) as db:
        for kind, table in [("versions", "hub_versions"), ("deletions", "hub_deletions")]:
            db.all(f"UPDATE {table} SET version = ?", (new,))
            row = db.one(f"SELECT * FROM {table}")
            if row is None:
                continue
            subject = f"{row['namespace']}/{row['name']}@{new}"
            for event in db.all("SELECT * FROM hub_events"):
                payload = json.loads(event["payload"])
                if payload.get("row", {}).get("kind") == kind:
                    payload.update(version=new)
                    payload["row"].update(key=subject, sha256=_row_sha(row))
                    db.all(
                        "UPDATE hub_events SET subject = ?, payload = ? WHERE seq = ?",
                        (subject, _canonical(payload), event["seq"]),
                    )
    rehash(target)
    assert store.verify()["ok"]


@pytest.mark.parametrize("version", ["\u0661.0.0", "1.0.0\n\x1b[31m\u202e", "\u0661" * 60 + ".1.1"])
def test_an_invalid_live_version_prevents_migration_and_is_named_safely(
    registry: Registry, db_target: str, version: str
) -> None:
    assert registry.publish().status_code == 201
    as_released(registry.operator, db_target)
    renumber(registry.operator, db_target, version)
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError) as error:
        RegistryStore(db_target, migrate=True)
    msg = str(error.value)
    assert f"{TRIAGE.id}@" in msg and repr(version)[1:-1] in msg
    assert "mendari registry delete" in msg and len(msg.splitlines()) == 1
    assert "\x1b" not in msg and "\u202e" not in msg
    assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("damage", ["none", "version", "tombstone", "wrong-kind"])
def test_only_a_genuine_old_deletion_leaves_an_invalid_version_behind_the_bridge(
    registry: Registry, db_target: str, damage: str
) -> None:
    assert registry.publish().status_code == 201
    registry.operator.delete(NAMESPACE, NAME, TRIAGE.version, reason="removed", by="operator")
    as_released(registry.operator, db_target)
    renumber(registry.operator, db_target, "\u0661.2.3")
    with direct(db_target) as db:
        if damage == "version":
            db.all("UPDATE hub_versions SET metadata = '{}'")
        if damage == "tombstone":
            db.all("UPDATE hub_deletions SET reason = 'changed'")
        if damage == "wrong-kind":
            db.all("UPDATE hub_events SET event = 'agent.reviewed' WHERE event = 'agent.deleted'")
            rehash(db_target)
    before = catalog(db_target), contents(db_target)
    if damage != "none":
        with pytest.raises(MendariError):
            RegistryStore(db_target, migrate=True)
        assert (catalog(db_target), contents(db_target)) == before
    else:
        old = chain(db_target)
        with RegistryStore(db_target, migrate=True) as opened:
            assert opened.verify()["ok"] and chain(db_target) == old
            with pytest.raises(HubError, match="version"):
                opened.delete(NAMESPACE, NAME, "\u0661.2.3", by="operator", reason="again")
        assert mark_of(db_target, "registry") == "mendari-registry/4"


@pytest.mark.parametrize("stage", ["approve", "migrate"])
@pytest.mark.parametrize(
    "damage",
    [
        "version-row",
        "withdrawal-row",
        "missing-yank",
        "missing-event",
        "disconnected",
        "wrong-kind",
        "wrong-subject",
        "wrong-agent",
        "wrong-version",
        "wrong-digest",
        "wrong-archive",
        "wrong-key",
        "wrong-row-hash",
        "wrong-org",
        "wrong-listed",
        "broken-hash",
        "wrong-yank-kind",
        "wrong-yank-agent",
        "removed-claim",
    ],
)
def test_an_altered_source_never_becomes_a_public_statement(
    registry: Registry, db_target: str, tmp_path: Path, stage: str, damage: str
) -> None:
    claim = Claimed(registry, db_target, tmp_path)
    claim.publish()
    claim.recall()
    store = registry.operator
    if stage == "migrate":
        store.decide_claim("acme", approve=True, by="reviewer")
        as_released(store, db_target)
    with direct(db_target) as db:
        if damage == "version-row":
            db.all("UPDATE hub_versions SET created_at = 'changed'")
        elif damage == "withdrawal-row":
            db.all("UPDATE hub_yanks SET created_at = 'changed'")
        elif damage == "missing-yank":
            db.all("DELETE FROM hub_yanks")
        elif damage == "missing-event":
            db.all("DELETE FROM hub_events WHERE event IN ('agent.recalled', 'agent.yanked')")
            rehash(db_target)
        elif damage == "disconnected":
            db.all(
                "UPDATE hub_events SET prev_hash = ? "
                "WHERE event IN ('agent.recalled', 'agent.yanked')",
                ("3" * 64,),
            )
        elif damage == "removed-claim":
            db.all("DELETE FROM hub_claims")
        else:
            for seq, subject, kind, body, *_ in chain(db_target):
                payload = json.loads(body)
                wanted = "yanks" if damage.startswith("wrong-yank") else "versions"
                if payload.get("row", {}).get("kind") != wanted:
                    continue
                if damage in ("wrong-kind", "wrong-yank-kind"):
                    kind = "agent.reviewed"
                elif damage == "wrong-subject":
                    subject += "0"
                elif damage == "wrong-row-hash":
                    payload["row"]["sha256"] = "1" * 64
                else:
                    key = {
                        "wrong-yank-agent": "agent",
                        "wrong-archive": "archive_sha256",
                        "wrong-key": "key_id",
                    }.get(damage, damage.removeprefix("wrong-"))
                    payload[key] = "changed"
                db.all(
                    "UPDATE hub_events SET event = ?, subject = ?, payload = ? WHERE seq = ?",
                    (kind, subject, _canonical(payload), seq),
                )
                break
            else:
                pytest.fail("no source event")
            if damage != "broken-hash":
                rehash(db_target)
    before = catalog(db_target), contents(db_target)
    if stage == "approve":
        with pytest.raises(HubError):
            store.decide_claim("acme", approve=True, by="reviewer")
    else:
        with pytest.raises(MendariError):
            RegistryStore(db_target, migrate=True)
    assert (catalog(db_target), contents(db_target)) == before


def test_approval_cannot_lose_a_deletion_when_both_of_its_rows_disappear(
    registry: Registry, db_target: str, tmp_path: Path
) -> None:
    claim = Claimed(registry, db_target, tmp_path)
    claim.publish()
    claim.publish("2.0.0")
    store = registry.operator
    store.delete("acme", "inbox", SHIPPED, by="operator", reason="removed")
    with direct(db_target) as db:
        db.all("DELETE FROM hub_versions WHERE version = ?", (SHIPPED,))
        db.all("DELETE FROM hub_deletions")
    with pytest.raises(HubError):
        store.decide_claim("acme", approve=True, by="reviewer")
    assert not statements(store) and store.claims()[0]["status"] == "pending"


def test_failure_after_the_opening_insert_rolls_back_the_fence_and_every_statement(
    registry: Registry, db_target: str
) -> None:
    from mendari.core import failpoints

    assert registry.publish().status_code == 201
    store = registry.operator
    store.recall(NAMESPACE, NAME, TRIAGE.version, recall_of(registry), by="publisher")
    as_released(store, db_target)
    before = catalog(db_target), contents(db_target)

    def stop(name: str, context: Any) -> None:
        if context["sql"].startswith("INSERT INTO hub_events"):
            raise RuntimeError("failed after inserting a public statement")

    with (
        failpoints.install({"db.statement.after": stop}),
        pytest.raises(RuntimeError, match="failed after inserting"),
    ):
        RegistryStore(db_target, migrate=True)
    assert (catalog(db_target), contents(db_target)) == before
    with RegistryStore(db_target, migrate=True) as retried:
        assert retried.migrated == (3, 4) and retried.verify()["ok"]
        assert len([p for _, _, p in statements(retried) if "source_sha256" in p]) == 2


@pytest.mark.parametrize("deleted", [False, True], ids=["kept", "deleted"])
def test_a_version_the_log_cannot_name_stops_the_migration_unless_it_was_deleted(
    registry: Registry, db_target: str, deleted: bool
) -> None:
    """Up to 0.4.2 a registry took any script's digits in a version, and the log's grammar takes
    ASCII's alone. Kept, such a version is named and nothing changes. Deleted by the release that
    took it, it is the subject of no statement, and the migration leaves the chain as it was."""
    number = "\N{MATHEMATICAL DOUBLE-STRUCK DIGIT ONE}" * 60 + ".2.3"  # 64 characters
    subject, store = f"{TRIAGE.id}@{number}", registry.operator
    assert registry.publish().status_code == 201
    if deleted:
        store.delete(NAMESPACE, NAME, TRIAGE.version, reason="withdrawn", by="operator")
    # This release takes no such version, so one it took is given that number, row and event.
    with store._db.session(exclusive=True) as db:
        rows = {}
        for table in ("versions", "deletions"):
            db.all(f"UPDATE hub_{table} SET version = ?", (number,))
            for row in db.all(f"SELECT * FROM hub_{table}"):
                rows[table] = _row_sha(row)
        for event in db.all("SELECT seq, payload FROM hub_events WHERE subject = ?", (SUBJECT,)):
            payload = json.loads(event["payload"]) | {"version": number}
            if held := payload.get("row"):
                held.update(key=subject, sha256=rows[held["kind"]])
            db.all(
                "UPDATE hub_events SET subject = ?, payload = ? WHERE seq = ?",
                (subject, _canonical(payload), event["seq"]),
            )
    as_released(store, db_target)
    old_chain, before = chain(db_target), (catalog(db_target), contents(db_target))
    if not deleted:
        with pytest.raises(HubError, match="mendari registry delete") as refused:
            RegistryStore(db_target, migrate=True)
        assert repr(subject) in str(refused.value)
        assert (catalog(db_target), contents(db_target)) == before
        return
    with RegistryStore(db_target, migrate=True) as current:
        assert current.migrated == (3, 4)
        assert current.verify()["ok"] and chain(db_target) == old_chain


@pytest.mark.parametrize("damage", ["head-time", "bad-json", "list", "claim", "orphan"])
def test_migration_fails_closed_on_unusable_legacy_evidence(
    registry: Registry, db_target: str, tmp_path: Path, damage: str
) -> None:
    claim = Claimed(registry, db_target, tmp_path)
    claim.publish()
    claim.recall()
    as_released(registry.operator, db_target)
    with direct(db_target) as db:
        if damage == "head-time":
            db.all(
                "UPDATE hub_events SET created_at = 'invalid' "
                "WHERE seq = (SELECT MAX(seq) FROM hub_events)"
            )
        elif damage == "claim":
            db.all("UPDATE hub_claims SET status = 'approved'")
        elif damage == "orphan":
            db.all("DELETE FROM hub_versions")
        else:
            db.all(
                "UPDATE hub_events SET payload = ? WHERE event = 'agent.published'",
                ("{bad" if damage == "bad-json" else "[]",),
            )
    rehash(db_target)
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError):
        RegistryStore(db_target, migrate=True)
    assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("damage", ["row", "source", "digest", "cause", "ignored-recall"])
def test_a_public_statement_cannot_change_the_original_evidence_even_on_a_rehashed_chain(
    registry: Registry, db_target: str, damage: str
) -> None:
    """A public event cannot vouch for a change to the row its private record identifies."""
    assert registry.publish().status_code == 201
    store = registry.operator
    if damage == "ignored-recall":
        store.recall(NAMESPACE, NAME, TRIAGE.version, recall_of(registry), by="publisher")
    store.delete(NAMESPACE, NAME, TRIAGE.version, reason="removed", by="operator")
    with store._db.session(exclusive=True) as db:
        kind = "agent.yanked" if damage in ("cause", "ignored-recall") else "agent.published"
        event = db.one("SELECT seq, payload FROM hub_events WHERE event = ?", (kind,))
        assert event is not None
        payload = json.loads(event["payload"])
        if damage == "row":
            db.all("UPDATE hub_versions SET created_at = 'changed'")
            (changed,) = db.all("SELECT * FROM hub_versions")
            payload["row"] = {"kind": "versions", "key": SUBJECT, "sha256": _row_sha(changed)}
        elif damage == "cause":
            payload["cause"] = "yank"
        elif damage == "ignored-recall":
            (deletion,) = db.all("SELECT * FROM hub_deletions")
            payload.update(cause="delete", source_sha256=_row_sha(deletion))
        elif damage == "digest":
            payload["digest"] = "sha256:" + "0" * 64
        else:
            payload["source_sha256"] = "0" * 64
        # writer is not hashed. The bridge, not writer, distinguishes a public event.
        db.all(
            "UPDATE hub_events SET payload = ?, writer = 3 WHERE seq = ?",
            (_canonical(payload), event["seq"]),
        )
    rehash(db_target)
    checked = store.verify()
    assert not checked["ok"] and checked["seq"] == event["seq"]


def test_migrating_a_registry_beside_an_engine_preserves_the_signed_engine_log(
    registry: Registry, db_target: str
) -> None:
    import os

    from mendari.cli import main
    from mendari.core.log.integrator import Integrator
    from tests.support.log_tables import taken

    with AuditStore(db_target) as engine:
        engine.hold_automation(
            org="default", agent_id=None, agent_digest=None, reason="synthetic", set_by="tester"
        )
        signer = Integrator(engine, os.urandom(32))
        assert signer.turn().signed
        engine_log = taken(db_target)
        assert registry.publish().status_code == 201
        as_released(registry.operator, db_target)
        assert main(["migrate", "--db", db_target]) == 0
        assert mark_of(db_target, "engine") == BASELINES["engine"].mark
        assert mark_of(db_target, "registry") == "mendari-registry/4"
        assert taken(db_target) == engine_log and engine.verify()["ok"]
        with RegistryStore(db_target) as upgraded:
            assert upgraded.verify()["ok"]
            assert statements(upgraded)[-1][2]["digest"] == TRIAGE.digest
            with upgraded._db.snapshot() as db:
                assert db.one("SELECT value FROM hub_meta WHERE key = 'log.root'") is None


def test_approving_a_claim_with_an_old_deleted_invalid_version_never_reissues_it(
    registry: Registry, db_target: str, tmp_path: Path
) -> None:
    claim = Claimed(registry, db_target, tmp_path)
    claim.publish()
    registry.operator.delete("acme", "inbox", SHIPPED, reason="gone", by="reviewer")
    as_released(registry.operator, db_target)
    renumber(registry.operator, db_target, "\u0661.0.0")
    with RegistryStore(db_target, migrate=True) as store:
        assert store.verify()["ok"]
        before = chain(db_target)
        claim.publish("2.0.0")
        store.decide_claim("acme", approve=True, by="reviewer")
        assert [e[2] for e in chain(db_target)[len(before) :]] == [
            "agent.submitted",
            "namespace.approved",
            "agent.published",
        ]
        assert store.verify()["ok"]


def test_approval_and_verification_refuse_a_missing_bridge(
    registry: Registry, db_target: str, tmp_path: Path
) -> None:
    claim = Claimed(registry, db_target, tmp_path)
    claim.publish()
    with direct(db_target) as db:
        db.all("DELETE FROM hub_log_leaves WHERE leaf = 0")
    store = registry.operator
    with pytest.raises(HubError):
        store.decide_claim("acme", approve=True, by="reviewer")
    assert not statements(store)
    assert not store.verify()["ok"]


def test_approval_reads_the_namespace_through_the_subject_index(db_target: str) -> None:
    """A namespace's listing must not scan every other publisher's history under the lock."""
    from mendari.hub.opening import Opening
    from mendari.hub.publications import approval_reads

    with RegistryStore(db_target) as store, direct(db_target) as db:
        opening = Opening()
        approval_reads(opening, "acme-1", store.backend)
        read = opening.reads[opening.named["events"]]
        if db.postgres:
            # A representative distribution: each subject belongs to its own namespace.
            db.all(
                "INSERT INTO hub_events "
                "(subject, event, payload, created_at, prev_hash, hash, writer) "
                "SELECT 'acme-' || n || '/name@1.0.0', 'agent.submitted', '{}', "
                "'2026-11-01T00:00:00.000+00:00', 'prior' || n, 'hash' || n, 4 "
                "FROM generate_series(1, 12000) n"
            )
            db.all("ANALYZE hub_events")
            plan = db.all("EXPLAIN (COSTS OFF) " + read.sql, read.params)
        else:
            plan = db.all("EXPLAIN QUERY PLAN " + read.sql, read.params)
        assert any("hub_events_subject" in row[-1] for row in plan), plan


@pytest.mark.parametrize("table", ["versions", "yanks"])
def test_a_rehashed_row_still_needs_the_right_digest_and_a_recall_of_this_version(
    registry: Registry, db_target: str, table: str
) -> None:
    assert registry.publish().status_code == 201
    store = registry.operator
    store.recall(NAMESPACE, NAME, TRIAGE.version, recall_of(registry), by="publisher")
    as_released(store, db_target)
    column, event = (
        ("metadata", "agent.published") if table == "versions" else ("record", "agent.yanked")
    )
    with store._db.session(exclusive=True) as db:
        (row,) = db.all(f"SELECT * FROM hub_{table}")
        (entry,) = db.all("SELECT payload FROM hub_events WHERE event = ?", (event,))
        body = json.loads(entry["payload"])
        held = json.loads(row[column])
        if table == "versions":
            held["digest"] = body["digest"] = "not-a-digest"
        else:
            held["version"] = "9.9.9"
        row[column] = json.dumps(held, sort_keys=True)
        body["row"]["sha256"] = _row_sha(row)
        db.all(f"UPDATE hub_{table} SET {column} = ?", (row[column],))
        db.all("UPDATE hub_events SET payload = ? WHERE event = ?", (_canonical(body), event))
    rehash(db_target)
    assert store.verify()["ok"]  # the old chain's unkeyed hashes agree
    with pytest.raises(MendariError, match="original chained records"):
        RegistryStore(db_target, migrate=True)
    assert mark_of(db_target, "registry") == "mendari-registry/3"


def test_a_second_private_source_cannot_replace_the_original(
    registry: Registry, db_target: str, tmp_path: Path
) -> None:
    from mendari.hub.registry import record_event

    claim = Claimed(registry, db_target, tmp_path)
    claim.publish()
    store = registry.operator
    with store._db.session(exclusive=True) as db:
        (entry,) = db.all("SELECT * FROM hub_events WHERE event = 'agent.submitted'")
        record_event(
            db,
            "agent.submitted",
            entry["subject"],
            json.loads(entry["payload"]),
            row=("versions", "namespace = ?", ("acme",)),
        )
    assert not store.verify()["ok"]
    with pytest.raises(HubError, match="original chained records"):
        store.decide_claim("acme", approve=True, by="reviewer")
    assert not statements(store)


def test_future_migrations_do_not_reopen_the_registry_log(db_target: str) -> None:
    from mendari.hub.registry import _first_rows, _migrate

    with RegistryStore(db_target) as store, store._db.snapshot() as db:
        assert _migrate(db, 4) is None
        assert _first_rows(db, 4, None) == []
