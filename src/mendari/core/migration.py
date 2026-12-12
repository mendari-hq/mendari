# SPDX-License-Identifier: Apache-2.0
"""The named step that migrates (ADR-0028): every Mendari store a database holds, brought up to
this release's schema, and what was done said store by store.

`mendari migrate --db` and the site's `python -m mendari.install migrate` run it. It reads each
store's mark and layout in one read-only snapshot (`core/db.py` `found_layouts`). Only a
store with an older writer mark is opened for migration, after both layouts pass.
Each store migrates in one transaction under its own schema lock. A concurrent run
finds it migrated. A failure leaves that store unchanged. With `check`, nothing is
opened to write.

Before it runs, stop every engine of an older release that serves the database: the fence
refuses their writes from then on (`core/db.py`), and they could not read the newer schema."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mendari.core.audit import ENGINE_SCHEMA, LOG_OPENED_AT, AuditStore
from mendari.core.db import Baseline, found_layouts, schema_snapshot
from mendari.core.log import identity
from mendari.errors import MendariError


@dataclass(frozen=True)
class StoreState:
    """One store of a database, as the step found and left it."""

    name: str  # its mark's name: mendari-engine, mendari-registry
    found: int | None  # the version the database held; None: no such store in it
    current: int  # this release's
    migrated: bool  # this run migrated it
    layout: int | None = None  # the verified revision as found, None for an absent store

    def said(self, *, check: bool = False) -> str:
        if self.found is None:
            return f"{self.name}: not in this database"
        if self.found == self.current:
            return f"{self.name}: /{self.current}, up to date"
        if check:
            return f"{self.name}: /{self.found}, would be migrated to /{self.current}"
        if not self.migrated:
            return f"{self.name}: /{self.current}, up to date (another process migrated it)"
        return f"{self.name}: migrated from /{self.found} to /{self.current}"

    @property
    def due(self) -> bool:
        return self.found is not None and self.found < self.current and not self.migrated


def _stores() -> list[tuple[Baseline, Callable[[str, str | None], Any]]]:
    """Each store a database may hold, with how it is opened told to migrate. The registry is
    imported only here: it brings the web framework with it."""
    from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore

    def engine(target: str, migrate_url: str | None) -> Any:
        # No mark of a PHI mode or key: migrating is no deployment's start.
        return AuditStore(target, migrate_url=migrate_url, marks=False, migrate=True)

    def registry(target: str, migrate_url: str | None) -> Any:
        return RegistryStore(target, migrate_url=migrate_url, migrate=True)

    return [(ENGINE_SCHEMA, engine), (REGISTRY_SCHEMA, registry)]


def migrate_database(
    target: str,
    *,
    check: bool = False,
    migrate_url: str | None = None,
    each: Callable[[StoreState], None] = lambda state: None,
) -> list[StoreState]:
    """Each store the database at `target` holds, brought up to this release's schema (with
    `check`: none, only read), in the order engine, registry. A SQLite file that is not there
    is refused, never made; a store this release cannot read (a pre-release one, a newer one)
    is refused before any store is migrated. Each store migrates in a transaction of its own,
    so a later store's refusal (a table another transaction held past the lock's bound,
    `MENDARI_DB_LOCK_WAIT_S`) leaves an earlier one migrated: `each` hears of every store as
    soon as it is done, so that the caller says what was done before the refusal. Nothing is
    said of a database that holds no store."""
    stores = _stores()
    with schema_snapshot(target) as db:
        found = found_layouts(db, [baseline for baseline, _ in stores])
        # Validate both halves before starting either migration. Repeat each
        # check under the opening lock before fixing its permanent identity.
        for (baseline, _), manifest in zip(stores, found, strict=True):
            if manifest is None:
                continue
            if baseline == ENGINE_SCHEMA and manifest.version < LOG_OPENED_AT:
                identity.engine_opening(db)
            if baseline.name == "mendari-registry" and manifest.version < 4:
                from mendari.hub.registry import registry_opening

                registry_opening(db)
    held = any(manifest is not None for manifest in found)
    states = []
    for (baseline, opener), manifest in zip(stores, found, strict=True):
        version = manifest.version if manifest is not None else None
        did = False
        if version is not None and version < baseline.version and not check:
            store = opener(target, migrate_url)
            try:
                did = store.migrated is not None
            finally:
                store.close()
        state = StoreState(
            baseline.name,
            version,
            baseline.version,
            migrated=did,
            layout=manifest.revision if manifest is not None else None,
        )
        states.append(state)
        if held:
            each(state)
    return states


def holds_a_store(states: list[StoreState]) -> bool:
    """Whether the database held any Mendari store."""
    return any(state.found is not None for state in states)


# What the command line says of a database that holds no store (the site's step says nothing:
# a new install's database is made by the engine's first start).
NO_STORE = (
    "no Mendari store in this database (neither the engine's nor the registry's): nothing to "
    "migrate. Give the database a deployment serves."
)


def refuse_empty(states: list[StoreState]) -> None:
    if not holds_a_store(states):
        raise MendariError(NO_STORE)
