# SPDX-License-Identifier: Apache-2.0
"""Read-only catalog and connection evidence for an upgrade rehearsal (ADR-0040).

The observed set never supplies the expected deployment configuration. A plan
digest detects drift between observations. It confers no authority and is
never accepted as a substitute for the independent activation controller.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mendari import settings
from mendari.core import layout
from mendari.core.activation import Catalog, PairedPreflight, StorePlan
from mendari.core.db import (
    Baseline,
    SchemaRead,
    Session,
    _checked_layout,
    _read_schema,
    refuse_dropped,
)
from mendari.core.log.heads import verifier_key
from mendari.core.migration import DifferentTarget, _stores, check_opening, checked_targets
from mendari.errors import MendariError, Unavailable

FORMAT = "mendari.migration-check/1"
ENGINE, REGISTRY = "mendari-engine", "mendari-registry"
SETS = {"engine": (ENGINE,), "registry": (REGISTRY,), "both": (ENGINE, REGISTRY)}


def _digest(domain: str, value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(domain.encode() + b"\0" + payload).hexdigest()


def _coordinates(db: Session, target: str) -> tuple[str, str]:
    """Opaque local observations. No connection URLs, names, paths or secret material."""
    if db.kind == "sqlite":
        here = Path(target).stat()
        return _digest("sqlite-file", (here.st_dev, here.st_ino)), _digest(
            "sqlite-process", os.geteuid() if hasattr(os, "geteuid") else "unavailable"
        )
    row = db.one(
        "SELECT current_database() AS db_name, current_schema() AS schema_name, "
        "current_user AS role_name, session_user AS login_name, "
        "(SELECT oid FROM pg_catalog.pg_database WHERE datname=current_database()) AS db_oid, "
        "quote_ident(current_schema())::regnamespace::oid AS schema_oid, "
        "CASE WHEN has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE') "
        "THEN (SELECT system_identifier::text FROM pg_catalog.pg_control_system()) "
        "ELSE inet_server_addr()::text END AS cluster"
    )
    if not row or not row["schema_name"] or not row["cluster"]:
        raise MendariError("the database identity is unavailable")
    return _digest(
        "postgres-catalog",
        [row[k] for k in ("cluster", "db_name", "db_oid", "schema_name", "schema_oid")],
    ), _digest("postgres-role", (row["login_name"], row["role_name"]))


def _catalog(manifest: layout.Manifest) -> Catalog:
    return Catalog(manifest.writer, manifest.revision, manifest.digest)


@dataclass(frozen=True)
class StoreCheck:
    name: str
    observed: Catalog | None
    target: Catalog
    action: str
    missing: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    unexpected_count: int = 0
    identity: str | None = None

    def fields(self, *, expected: bool) -> dict[str, Any]:
        due = self.action == "migrate"
        return {
            **asdict(self),
            "ready": expected and self.action == "keep",
            "drain_required": due,
            "preconditions": ["drain_writers", "verified_backup", "restore_rehearsal"]
            if due
            else [],
            "rollback": (
                "verified_restore_before_admission"
                if due
                else "unchanged"
                if self.action == "keep"
                else "unavailable"
            ),
        }


@dataclass(frozen=True)
class Report:
    backend: str
    database_id: str
    serving_role: str
    migration_role: str
    direct: str
    expected_stores: tuple[str, ...] | None
    stores: tuple[StoreCheck, ...]
    blockers: tuple[str, ...]

    def fields(self, *, expected_plan: str | None = None) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "format": FORMAT,
            "backend": self.backend,
            "database_id": self.database_id,
            "serving_role": self.serving_role,
            "migration_role": self.migration_role,
            "direct": self.direct,
            "expected_stores": self.expected_stores,
            "stores": [
                s.fields(expected=s.name in (self.expected_stores or ())) for s in self.stores
            ],
            "drain_required": any(s.action == "migrate" for s in self.stores),
            "activation_allowed": False,
            "blockers": self.blockers,
        }
        plan = _digest(FORMAT, fields)
        problems = list(self.blockers)
        if expected_plan is not None and expected_plan != plan:
            problems.append("stale_plan")
        return {
            **fields,
            "ok": not problems,
            "blockers": problems,
            "ready": self.expected_stores is not None
            and not problems
            and not fields["drain_required"],
            "plan_sha256": plan,
        }

    def paired(self, *, deployment_id: str, predecessor: str, candidate: str) -> PairedPreflight:
        """Construct only rehearsal input. No live writer transition is installed."""
        if self.blockers or not self.expected_stores:
            raise MendariError("a complete, explicitly scoped preflight is required")
        return PairedPreflight(
            deployment_id,
            self.database_id,
            self.expected_stores,
            predecessor,
            candidate,
            tuple(StorePlan(s.name, s.observed, s.target) for s in self.stores if s.observed),
        )


def _identity(
    db: Session, baseline: Baseline, actual: layout.Manifest, *, require_signers: bool
) -> str:
    """Bind configured public values and stable stored log evidence to the plan."""
    from mendari.hub import yank

    check_opening(db, baseline, actual.version)
    engine = baseline.name == ENGINE
    config = settings.log_settings() if engine else settings.registry_log_settings()
    name = config.origin
    public = [
        verifier_key(name or "preflight", key).public.hex() if key is not None else None
        for key in (config.key, config.next_key)
    ]
    signer = None if engine else yank.registry_key()
    acceptance = None if signer is None else signer.public_key().public_bytes_raw()
    stored: dict[str, str] = {}
    if actual.version >= (5 if engine else 4):
        for row in db.all(
            f"SELECT {baseline.key} AS slot, value FROM {baseline.table} "
            f"WHERE {baseline.key} IN ('log.origin', 'log.root', 'log.expected', "
            "'log.root-introduction', 'log.acceptance')"
        ):
            stored[row["slot"]] = row["value"]
        if not stored.get("log.origin") or (name is not None and name != stored["log.origin"]):
            raise MendariError("inconsistent log identity")
        _check_log(db, engine, stored, config, acceptance, require_signers=require_signers)
    return _digest(
        baseline.name,
        [name, public, None if acceptance is None else acceptance.hex(), stored],
    )


def _check_log(
    db: Session,
    engine: bool,
    stored: dict[str, str],
    config: settings.LogSettings,
    acceptance: bytes | None,
    *,
    require_signers: bool,
) -> None:
    from mendari import log_format as fmt
    from mendari.core.log import ENGINE as ENGINE_LOG
    from mendari.core.log import REGISTRY as REGISTRY_LOG
    from mendari.core.log import identity
    from mendari.core.log.heads import Trusted

    log = ENGINE_LOG if engine else REGISTRY_LOG
    origin = stored["log.origin"]
    root = stored.get("log.root")
    if require_signers and config.key is None and (root is not None or "log.expected" in stored):
        raise MendariError("missing log signer")
    if not engine:
        pair = identity.bound(stored)
        accepted = identity.acceptance_key(stored) if pair is None else pair[1]
        if (
            accepted is not None
            and (require_signers or acceptance is not None)
            and acceptance != accepted
        ):
            raise MendariError("changed acceptance identity")
        if (
            pair is not None
            and root is None
            and config.key is not None
            and verifier_key(origin, config.key) != pair[0]
        ):
            raise MendariError("changed initial signing identity")
    newest = db.one(
        f"SELECT size, time, root, note FROM {log.heads} ORDER BY size DESC, time DESC LIMIT 1"
    )
    if (newest is None) != (root is None):
        raise MendariError("incomplete log identity")
    if root is not None and newest is not None:
        rows = db.all(
            f"SELECT leaf, introduction FROM {log.leaves} WHERE seq IS NULL AND leaf > 0 "
            "ORDER BY leaf LIMIT ?",
            (fmt.MAX_INTRODUCTIONS + 1,),
        )
        if len(rows) > fmt.MAX_INTRODUCTIONS:
            raise MendariError("too many introductions")
        trusted = Trusted.read(origin, root, rows, kind=log.kind)
        head = trusted.head(newest["note"])
        if (head.size, head.time, head.root) != (newest["size"], newest["time"], newest["root"]):
            raise MendariError("inconsistent signed head")
        if config.key is not None:
            trusted.signers([key for key in (config.key, config.next_key) if key is not None])
        stored["active"] = _digest("active", [fmt.key_text(k) for k in trusted.entry.keys])
    identity.separate(
        db,
        log,
        origin,
        (config.key, config.next_key),
        acceptance=acceptance,
    )


def _check_store(
    db: Session, baseline: Baseline, read: SchemaRead, problems: list[str], *, require_signers: bool
) -> StoreCheck:
    target = _catalog(layout.manifests()[db.kind, baseline.mark, 0])
    name = baseline.name
    try:
        # Both stores are checked independently on this exact snapshot.
        # A damaged peer cannot turn this absent store into a second blocker.
        actual = _checked_layout(db.kind, baseline, read, paired_inventory=True)
    except Unavailable:
        raise
    except MendariError:
        problems.append(f"layout:{name}")
        metadata = read.metadata.get(baseline.table, {})
        stamp = metadata.get("schema", "")
        expected = layout.declared(db.kind, stamp, metadata.get("layout"))
        if not expected or expected.writer.partition("/")[0] != name:
            return StoreCheck(name, None, target, "blocked")
        objects = layout._project(name, read.objects)
        known = expected.objects
        return StoreCheck(
            name,
            None,
            target,
            "blocked",
            tuple(sorted(known.keys() - objects.keys())),
            tuple(sorted(k for k in known.keys() & objects.keys() if objects[k] != known[k])),
            len(objects.keys() - known.keys()),
        )
    if actual is None:
        return StoreCheck(name, None, target, "absent")
    observed = _catalog(actual)
    if actual.writer == baseline.mark:
        # An ordinary migration never removes or installs a reviewed expansion.
        target = observed
    else:
        try:
            refuse_dropped(db.kind, baseline, actual)
        except layout.LayoutError:
            problems.append(f"layout:{name}")
            return StoreCheck(name, observed, target, "blocked")
    try:
        identity = _identity(db, baseline, actual, require_signers=require_signers)
    except Unavailable:
        raise
    except (MendariError, ValueError):
        problems.append(f"identity:{name}")
        return StoreCheck(name, observed, target, "blocked")
    return StoreCheck(
        name, observed, target, "keep" if observed == target else "migrate", identity=identity
    )


def inspect_database(
    target: str, *, expected: tuple[str, ...] | None = None, migrate_url: str | None = None
) -> Report:
    if expected is not None and expected not in SETS.values():
        raise MendariError("invalid expected stores")
    baselines = [s for s, _ in _stores()]
    problems: list[str] = []
    with checked_targets(target, migrate_url) as (serving, db):
        database_id, role = _coordinates(db, migrate_url or target)
        read = _read_schema(db, baselines)
        serving_role = role
        if serving is not db:
            _, serving_role = _coordinates(serving, target)
            if _read_schema(serving, baselines) != read:
                raise DifferentTarget("the direct and serving catalogs must have the same layout")
        checks = tuple(
            _check_store(db, s, read, problems, require_signers=expected is not None)
            for s in baselines
        )
        if all(s.action == "absent" for s in checks):
            problems.append("no_store")
        if expected is not None:
            for check in checks:
                if check.action == "absent" and check.name in expected:
                    problems.append(f"missing:{check.name}")
                elif check.action != "absent" and check.name not in expected:
                    problems.append(f"unexpected:{check.name}")
        return Report(
            db.kind,
            database_id,
            serving_role,
            role,
            "verified" if serving is not db else "single",
            expected,
            checks,
            tuple(problems),
        )


def command(
    target: str, *, expected: str | None, direct: bool, expected_plan: str | None
) -> dict[str, Any]:
    """Never render a driver exception, user-supplied mark, path, name or credential."""
    try:
        url = os.environ.get("DATABASE_URL_UNPOOLED", "").strip() if direct else None
        if direct and not url:
            raise DifferentTarget("no direct address")
        report = inspect_database(
            target, expected=SETS[expected] if expected else None, migrate_url=url
        )
        return report.fields(expected_plan=expected_plan)
    except DifferentTarget:
        problem = "different_target"
    except Exception:
        # As with the CLI's outer handler, driver messages can include the URL.
        # Any failed probe blocks all dependent actions.
        problem = "unavailable"
    return {
        "format": FORMAT,
        "ok": False,
        "ready": False,
        "activation_allowed": False,
        "blockers": [problem],
        "stores": [],
    }
