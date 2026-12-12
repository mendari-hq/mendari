# SPDX-License-Identifier: Apache-2.0
"""Opening and actually signing must keep the two stores' permanent identities separate."""

from __future__ import annotations

import base64
import os
from dataclasses import replace

import pytest

from mendari import AuditStore
from mendari.core.log.integrator import Integrator
from mendari.core.migration import migrate_database
from mendari.errors import MendariError, NotMigrated
from mendari.hub import registry, yank
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore
from tests.support.log_tables import direct
from tests.support.released import catalog, contents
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
