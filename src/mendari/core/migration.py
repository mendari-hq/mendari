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

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mendari.core.audit import ENGINE_SCHEMA, LOG_OPENED_AT, AuditStore, check_engine_opening
from mendari.core.db import Baseline, Session, found_layouts, schema_snapshot
from mendari.errors import MendariError

# The site helper also runs inside older images. Advertise the two checks
# below so it only needs to supply them on images that lack them.
PREFLIGHT_LOG_SOURCES = True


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


class DifferentTarget(MendariError):
    """The direct and serving transactions did not observe the same database."""


@contextmanager
def checked_targets(target: str, migrate_url: str | None) -> Iterator[tuple[Session, Session]]:
    """Hold both reads while demonstrating one live Postgres database and schema.

    Names and catalog hashes can agree on two copies. The direct transaction
    must see the exact temporary advisory lock of the serving transaction.
    It is transaction-scoped so the read-only rollback releases it even on
    failure or in transaction pooling. No persistent objects or rows change.
    """
    import secrets

    with schema_snapshot(target) as serving:
        if not migrate_url:
            yield serving, serving
            return
        message = "the serving and migration targets must be the same database and schema"
        if serving.kind != "postgres" or not migrate_url.startswith(
            ("postgres://", "postgresql://")
        ):
            raise DifferentTarget(message)
        with schema_snapshot(migrate_url) as direct:
            first, second = secrets.randbits(31), secrets.randbits(31)
            witness = serving.one(
                "SELECT pg_backend_pid() AS pid, current_schema() AS scope, "
                "pg_try_advisory_xact_lock(?::int, ?::int) AS held",
                (first, second),
            )
            if not witness or not witness["held"] or not witness["scope"]:
                raise DifferentTarget(message)
            shared = direct.one(
                "SELECT 1 AS seen FROM pg_catalog.pg_locks WHERE locktype = 'advisory' "
                "AND database = (SELECT oid FROM pg_catalog.pg_database "
                "WHERE datname = current_database()) AND current_schema() = ? "
                "AND pid = ? AND classid = ?::oid AND objid = ?::oid AND objsubid = 2 "
                "AND mode = 'ExclusiveLock' AND granted",
                (witness["scope"], witness["pid"], first, second),
            )
            if not shared:
                raise DifferentTarget(message)
            yield serving, direct


def check_opening(db: Session, baseline: Baseline, version: int) -> None:
    """Validate the opening before either store commits. The writer checks again under lock."""
    if baseline == ENGINE_SCHEMA and version < LOG_OPENED_AT:
        check_engine_opening(db)
    if baseline.name == "mendari-registry" and version < 4:
        from mendari.hub.publications import at_opening
        from mendari.hub.registry import registry_opening

        registry_opening(db)
        at_opening(db)


def check_mounted_start(target: str, *, migrate_url: str | None) -> None:
    """Inspect the paired catalog before the first store can migrate or write settings.

    An empty installation has no prior catalog to read. Each store repeats
    its own check under its opening lock, including on first creation.
    """
    if target.startswith(("postgres://", "postgresql://")):
        migrate_database(target, migrate_url=migrate_url, check=True)
    elif target != ":memory:" and Path(target).exists():
        migrate_database(target, check=True)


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
    with checked_targets(target, migrate_url) as (serving, db):
        found = found_layouts(db, [baseline for baseline, _ in stores])
        if serving is not db and found_layouts(serving, [s for s, _ in stores]) != found:
            raise DifferentTarget("the direct and serving catalogs must have the same layout")
        # Validate both halves before starting either migration. Repeat each
        # check under the opening lock before fixing its permanent identity.
        for (baseline, _), manifest in zip(stores, found, strict=True):
            if manifest is None:
                continue
            check_opening(db, baseline, manifest.version)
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
