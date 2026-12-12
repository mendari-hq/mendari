# SPDX-License-Identifier: Apache-2.0
"""Opening and actually signing must keep the two stores' permanent identities separate."""

from __future__ import annotations

import base64
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from mendari import AuditStore
from mendari import log_format as fmt
from mendari.core.log.integrator import Integrator
from mendari.core.migration import migrate_database
from mendari.errors import MendariError, NotMigrated, StoreBusy
from mendari.hub import registry, yank
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore
from tests.support.log_tables import direct
from tests.support.released import catalog, contents, downgrade
from tests.test_registry_migration import as_released

HUB = "example.org/registry"
ENGINE = "example.org/engine"


def _set(monkeypatch: pytest.MonkeyPatch, name: str, key: bytes) -> None:
    monkeypatch.setenv(name, base64.b64encode(key).decode())


@pytest.fixture
def signer(monkeypatch: pytest.MonkeyPatch) -> bytes:
    seed = os.urandom(32)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", HUB)
    _set(monkeypatch, "MENDARI_REGISTRY_LOG_KEY", seed)
    _set(monkeypatch, yank.KEY_ENV, os.urandom(32))
    return seed


@pytest.mark.parametrize("setting", ["MENDARI_REGISTRY_LOG_KEY", yank.KEY_ENV])
def test_the_first_registry_signature_must_use_the_identity_chosen_at_opening(
    db_target: str, monkeypatch: pytest.MonkeyPatch, signer: bytes, setting: str
) -> None:
    with RegistryStore(db_target) as store:
        as_released(store, db_target)
    migrate_database(db_target)
    with RegistryStore(db_target) as store:
        before = contents(db_target)
        with monkeypatch.context() as changed:
            _set(changed, setting, os.urandom(32))
            turn = RegistryLog(store).integrator().turn(heartbeat=True)
            assert not turn.signed and turn.alert == "log.untrusted"
            assert contents(db_target) == before
        assert RegistryLog(store).integrator().turn().signed
        _set(monkeypatch, "MENDARI_REGISTRY_LOG_NEXT_KEY", os.urandom(32))
        assert RegistryLog(store).integrator().turn(introduce=True).introduced
        assert store.verify()["ok"]


@pytest.mark.parametrize("issue", ["origin", "key", "next"])
def test_an_engine_created_after_the_registry_also_checks_its_identity(
    db_target: str, monkeypatch: pytest.MonkeyPatch, signer: bytes, issue: str
) -> None:
    with RegistryStore(db_target) as store:
        assert RegistryLog(store).integrator().turn().signed
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_KEY")
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_ORIGIN")
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", HUB if issue == "origin" else ENGINE)
    _set(monkeypatch, "MENDARI_LOG_KEY", signer if issue == "key" else os.urandom(32))
    if issue == "next":
        _set(monkeypatch, "MENDARI_LOG_NEXT_KEY", signer)
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match="different"):
        AuditStore(db_target).close()
    assert (catalog(db_target), contents(db_target)) == before


def test_engine_preflight_cannot_open_over_an_existing_registry_identity(
    db_target: str, signer: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    AuditStore(db_target).close()
    downgrade(db_target, "engine", to=4)
    with RegistryStore(db_target) as store:
        assert RegistryLog(store).integrator().turn().signed
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_ORIGIN")
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_KEY")
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ENGINE)
    _set(monkeypatch, "MENDARI_LOG_KEY", signer)
    before = catalog(db_target), contents(db_target)
    for check in (True, False):
        with pytest.raises(MendariError, match="different"):
            migrate_database(db_target, check=check)
        assert (catalog(db_target), contents(db_target)) == before


def test_an_already_signed_registry_still_requires_its_own_acceptance_key(
    db_target: str, signer: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RegistryStore(db_target) as store:
        assert RegistryLog(store).integrator().turn().signed
        store.create_namespace("active", "community", "Active")
        before = contents(db_target)
        with monkeypatch.context() as changed:
            _set(changed, yank.KEY_ENV, os.urandom(32))
            other = RegistryLog(store)
            assert other.integrator().turn().alert == "log.untrusted"
            with pytest.raises(fmt.LogRefused), other.snapshot():
                pytest.fail("a different signer served an existing head")
        assert contents(db_target) == before
        assert RegistryLog(store).integrator().turn().signed


def test_an_unreadable_first_key_commitment_never_signs_or_serves(
    db_target: str, signer: bytes
) -> None:
    with RegistryStore(db_target) as store:
        with direct(db_target) as db:
            db.all("UPDATE hub_meta SET value = 'bad' WHERE key = 'log.expected'")
        assert RegistryLog(store).integrator().turn().alert == "log.untrusted"
        assert not store.verify()["ok"]


@pytest.mark.parametrize("engine_first", [True, False])
def test_two_signers_cannot_rotate_to_each_others_keys(
    db_target: str, signer: bytes, monkeypatch: pytest.MonkeyPatch, engine_first: bool
) -> None:
    seed = os.urandom(32)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ENGINE)
    with AuditStore(db_target) as engine, RegistryStore(db_target) as store:
        writer = Integrator(engine, seed)
        hub = RegistryLog(store).integrator()
        if engine_first:
            assert writer.turn().signed and hub.turn().signed
        else:
            assert hub.turn().signed and writer.turn().signed
        before = contents(db_target)
        _set(monkeypatch, "MENDARI_REGISTRY_LOG_NEXT_KEY", seed)
        turn = RegistryLog(store).integrator().turn(introduce=True)
        assert turn.alert == "log.untrusted" and not turn.introduced
        turn = Integrator(engine, seed, signer).turn(introduce=True)
        assert turn.alert == "log.untrusted" and not turn.introduced
        assert before == contents(db_target)


def test_an_old_registry_opened_without_migration_reads_no_engine_tables(
    db_target: str, monkeypatch: pytest.MonkeyPatch, signer: bytes
) -> None:
    if not db_target.startswith(("postgres://", "postgresql://")):
        pytest.skip("Postgres pipelines only")
    AuditStore(db_target).close()
    with RegistryStore(db_target) as store:
        as_released(store, db_target)
    # A deliberately invalid partner query would stop the open if executed.
    wrong = (("settings", "SELECT no_such_column AS value FROM settings"),)
    monkeypatch.setattr(
        registry, "REGISTRY_SCHEMA", replace(registry.REGISTRY_SCHEMA, initial_reads=wrong)
    )
    with RegistryStore(db_target) as store:
        assert isinstance(store.writes_refused, NotMigrated)


@pytest.mark.parametrize("older", [False, True])
def test_missing_engine_settings_do_not_make_a_signed_engine_disappear(
    db_target: str, signer: bytes, older: bool
) -> None:
    with AuditStore(db_target) as engine:
        assert Integrator(engine, os.urandom(32)).turn().signed
    if older:
        with RegistryStore(db_target) as store:
            as_released(store, db_target)
    with direct(db_target) as db:
        db.all("DROP TABLE settings")
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError):
        RegistryStore(db_target, migrate=True).close()
    assert (catalog(db_target), contents(db_target)) == before


def test_a_busy_identity_check_defers_creation_but_never_stops_a_current_open(
    db_target: str, signer: bytes
) -> None:
    if not db_target.startswith(("postgres://", "postgresql://")):
        pytest.skip("only Postgres uses a separate identity lock")
    from mendari.core.db import _alone_keys

    AuditStore(db_target).close()
    with direct(db_target) as locker:
        locker.all("BEGIN")
        locker.all(
            "SELECT pg_advisory_xact_lock(?::int, ?::int)",
            _alone_keys(0, "mendari.log.identities"),
        )
        with AuditStore(db_target) as existing:
            assert existing.verify()["ok"]
        with pytest.raises(StoreBusy):
            RegistryStore(db_target).close()
        locker.all("ROLLBACK")
    with RegistryStore(db_target) as store:
        assert RegistryLog(store).integrator().turn().signed


def test_racing_first_signatures_cannot_accept_the_same_key(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.log.integrator import Turn

    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", HUB)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ENGINE)
    seed = os.urandom(32)
    start = threading.Barrier(2)

    def sign(writer: Integrator) -> Turn:
        start.wait(timeout=10)
        return writer.turn(heartbeat=True)

    with (
        AuditStore(db_target) as engine,
        RegistryStore(db_target) as store,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        _set(monkeypatch, "MENDARI_REGISTRY_LOG_KEY", seed)
        _set(monkeypatch, yank.KEY_ENV, os.urandom(32))
        writers = (Integrator(engine, seed), RegistryLog(store).integrator())
        turns = list(pool.map(sign, writers))
        assert sum(turn.signed for turn in turns) == 1
        loser = writers[next(i for i, turn in enumerate(turns) if not turn.signed)]
        assert loser.turn(heartbeat=True).alert == "log.untrusted"
        assert store.verify()["ok"] and engine.verify()["ok"]


def test_an_unrelated_postgres_schema_can_open_while_a_peer_selects_its_identity(
    signer: bytes,
) -> None:
    from mendari.core.db import LOG_IDENTITY_LOCK
    from tests.conftest import postgres_target

    with postgres_target() as first, postgres_target() as other, direct(first) as holder:
        holder.all("BEGIN")
        holder.all("SELECT pg_advisory_xact_lock(?::int, ?::int)", LOG_IDENTITY_LOCK)
        # A fresh store in another schema is an independent deployment,
        # even when both schemas share one physical Postgres database.
        with AuditStore(other) as audit, RegistryStore(other) as registry:
            assert RegistryLog(registry).integrator().turn().signed
            assert audit.verify()["ok"] and registry.verify()["ok"]
        holder.all("ROLLBACK")


def test_enabling_signing_later_anchors_both_public_keys_on_the_first_turn(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", HUB)
    first, acceptance = os.urandom(32), os.urandom(32)
    with RegistryStore(db_target) as store:
        store.create_namespace("before", "community", "Before")
        assert not RegistryLog(store).integrator().turn().signed
    _set(monkeypatch, yank.KEY_ENV, acceptance)
    _set(monkeypatch, "MENDARI_REGISTRY_LOG_KEY", first)
    with RegistryStore(db_target) as store:
        assert RegistryLog(store).integrator().turn(heartbeat=True).signed
        with direct(db_target) as db:
            rows = db.all("SELECT value FROM hub_meta WHERE key = 'log.expected'")
            assert len(rows) == 1
            for secret in (first, acceptance):
                assert base64.b64encode(secret).decode() not in rows[0][0]
        store.create_namespace("later", "community", "Later")
        with monkeypatch.context() as changed:
            _set(changed, yank.KEY_ENV, os.urandom(32))
            assert RegistryLog(store).integrator().turn().alert == "log.untrusted"
        assert RegistryLog(store).integrator().turn().signed
    monkeypatch.delenv(yank.KEY_ENV)
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_KEY")
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ENGINE)
    with AuditStore(db_target) as engine:
        seed = os.urandom(32)
        assert Integrator(engine, seed).turn().signed
        assert Integrator(engine, seed, acceptance).turn(introduce=True).alert == "log.untrusted"
        assert engine.verify()["ok"]


@pytest.mark.parametrize("collision", ["MENDARI_LOG_KEY", "MENDARI_LOG_NEXT_KEY"])
@pytest.mark.parametrize("logging", [True, False])
def test_combined_upgrade_checks_the_registry_acceptance_before_either_store_changes(
    db_target: str, monkeypatch: pytest.MonkeyPatch, collision: str, logging: bool
) -> None:
    AuditStore(db_target).close()
    with RegistryStore(db_target) as store:
        as_released(store, db_target)
    downgrade(db_target, "engine", to=4)
    before = catalog(db_target), contents(db_target)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ENGINE)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", HUB)
    _set(monkeypatch, "MENDARI_LOG_KEY", os.urandom(32))
    if logging:
        _set(monkeypatch, "MENDARI_REGISTRY_LOG_KEY", os.urandom(32))
    acceptance = os.urandom(32)
    _set(monkeypatch, yank.KEY_ENV, acceptance)
    _set(monkeypatch, collision, acceptance)
    for check in (True, False):
        with pytest.raises(MendariError, match="different") as refused:
            migrate_database(db_target, check=check)
        assert base64.b64encode(acceptance).decode() not in str(refused.value)
        assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("damage", ["missing", "introduction", "signer", "both", "missing-note"])
def test_a_missing_or_inconsistent_public_pair_is_never_silently_replaced(
    db_target: str, signer: bytes, damage: str
) -> None:
    from mendari.core.log import identity
    from mendari.core.log.heads import verifier_key

    with RegistryStore(db_target) as store:
        assert RegistryLog(store).integrator().turn().signed
        store.create_namespace("other", "community", "Other")
        with direct(db_target) as db:
            if damage == "both":
                db.all(
                    "DELETE FROM hub_meta WHERE key IN ('log.expected', 'log.root-introduction')"
                )
            elif damage == "missing-note":
                db.all("DELETE FROM hub_meta WHERE key = 'log.root-introduction'")
            elif damage == "missing":
                db.all("DELETE FROM hub_meta WHERE key = 'log.expected'")
            elif damage == "introduction":
                db.all("UPDATE hub_meta SET value = 'bad' WHERE key = 'log.root-introduction'")
            else:
                changed = identity.expected(verifier_key(HUB, signer), os.urandom(32))
                db.all("UPDATE hub_meta SET value = ? WHERE key = 'log.expected'", (changed,))
        before = contents(db_target)
        log = RegistryLog(store)
        assert log.integrator().turn().alert == "log.untrusted"
        with pytest.raises(fmt.LogRefused), log.snapshot():
            pytest.fail("served an inconsistent registry signing identity")
        assert not store.verify()["ok"]
        assert contents(db_target) == before


def test_an_unsigned_registry_keeps_its_acceptance_identity_apart_from_the_engine(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = os.urandom(32)
    _set(monkeypatch, yank.KEY_ENV, seed)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", HUB)
    with RegistryStore(db_target) as store:
        assert not RegistryLog(store).integrator().turn().signed
        before = contents(db_target)
        with monkeypatch.context() as changing:
            _set(changing, yank.KEY_ENV, os.urandom(32))
            _set(changing, "MENDARI_REGISTRY_LOG_KEY", os.urandom(32))
            assert RegistryLog(store).integrator().turn().alert == "log.untrusted"
        assert contents(db_target) == before
    monkeypatch.delenv(yank.KEY_ENV)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ENGINE)
    _set(monkeypatch, "MENDARI_LOG_KEY", seed)
    with pytest.raises(MendariError, match="different key"):
        AuditStore(db_target).close()
    monkeypatch.delenv("MENDARI_LOG_KEY")
    _set(monkeypatch, yank.KEY_ENV, seed)
    _set(monkeypatch, "MENDARI_REGISTRY_LOG_KEY", os.urandom(32))
    with RegistryStore(db_target) as store:
        assert RegistryLog(store).integrator().turn().signed
        assert store.verify()["ok"]


@pytest.mark.parametrize("damage", ["log.expected", "log.root-introduction", "signer"])
def test_rotation_retry_requires_the_same_evidence_as_a_new_signature(
    db_target: str,
    signer: bytes,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damage: str,
) -> None:
    from mendari.cli import main

    command = ["log", "rotate-key", "--registry", "--db", db_target]
    with RegistryStore(db_target) as store:
        assert RegistryLog(store).integrator().turn().signed
        _set(monkeypatch, "MENDARI_REGISTRY_LOG_NEXT_KEY", os.urandom(32))
        assert main(command) == 0
        assert main(command) == 0
        assert "in force already" in capsys.readouterr().out
        if damage == "signer":
            _set(monkeypatch, yank.KEY_ENV, os.urandom(32))
        else:
            with direct(db_target) as db:
                db.all("DELETE FROM hub_meta WHERE key = ?", (damage,))
        before = contents(db_target)
        assert main(command) == 1
        shown = capsys.readouterr()
        assert "log.untrusted" in shown.err and "Step 3" not in shown.out
        assert RegistryLog(store).integrator().turn().alert == "log.untrusted"
        assert contents(db_target) == before
