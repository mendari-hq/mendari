# SPDX-License-Identifier: Apache-2.0
"""Shared development fixture. The deterministic adapters are scoped to seeding in a worker."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import secrets
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import AuditStore, __version__, log_format
from mendari.core import checkpoint, clock, ids
from mendari.core.audit._schema import LOG_ORIGIN, LOG_ROOT
from mendari.core.log import tiles
from mendari.core.log.integrator import CHECKED_A_TURN, MAX_EVENTS, Integrator
from mendari.core.phi import PhiPolicy
from mendari.hub import yank
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore, stated_head
from tests.support.bench_data import (
    JSON,
    Recipe,
    check_notes,
    digest,
    elapsed,
    encoded,
    peak_bytes,
    rss_bytes,
)
from tests.support.bench_data_stream import sorted_hashes, stream

START = datetime(2026, 1, 1, 12, tzinfo=UTC)
Store = AuditStore | RegistryStore


def require(condition: object, why: str) -> None:
    if not condition:
        raise ValueError(why)


@dataclass
class Scenario:
    recipe: Recipe
    now: datetime = START

    def step(self, **delta: int) -> None:
        self.now += timedelta(**delta)

    def key(self, name: str) -> bytes:
        return hashlib.sha256(f"synthetic/{self.recipe.seed}/{name}".encode()).digest()

    def signer(self, name: str) -> Ed25519PrivateKey:
        return Ed25519PrivateKey.from_private_bytes(self.key(name))

    @property
    def origin(self) -> str:
        return f"e7.example.org/{self.recipe.profile}/log"

    @property
    def phi(self) -> PhiPolicy:
        return PhiPolicy(mode="encrypt", key=self.key("sealed"), hash_key=self.key("hash"))

    @contextmanager
    def draws(self) -> Iterator[None]:
        # Separate credentials from ids / sealing / log nonces. Never use these draws for
        # provisioning, requests, or credentials outside this synthetic generator.
        source = random.Random(self.key("credentials"))

        def token(n: int = 32) -> str:
            return base64.urlsafe_b64encode(source.randbytes(n)).rstrip(b"=").decode()

        with (
            patch.object(secrets, "token_bytes", source.randbytes),
            patch.object(secrets, "token_urlsafe", token),
            patch.object(secrets, "token_hex", lambda n=32: source.randbytes(n).hex()),
            patch.object(uuid, "uuid4", lambda: uuid.UUID(bytes=source.randbytes(16), version=4)),
            ids.seeded(self.recipe.seed),
            clock.override(
                utc=lambda: self.now, monotonic=lambda: self.now.timestamp(), chain_uses_clock=True
            ),
        ):
            yield

    def open(self, target: str, *, read_only: bool = False, seeding: bool = False) -> Store:
        if self.recipe.profile == "engine":
            policy = replace(self.phi, read_keys=(self.key("previous"),)) if seeding else self.phi
            return AuditStore(target, phi=policy, read_only=read_only)
        return RegistryStore(target, read_only=read_only)


def count(db: Any, table: str, where: str = "", params: tuple[Any, ...] = ()) -> int:
    return int(db.one(f"SELECT COUNT(*) AS n FROM {table} {where}", params)["n"])


def groups(db: Any, table: str, column: str) -> dict[str, int]:
    rows = db.all(f"SELECT {column}, COUNT(*) AS n FROM {table} GROUP BY {column}")
    return {str(r[column]): int(r["n"]) for r in rows}


def cut(store: Store) -> tuple[int, str]:
    table = store._db.baseline.anchor
    with store._db.snapshot() as db:
        last = db.one(f"SELECT hash FROM {table} ORDER BY seq DESC LIMIT 1")
        return count(db, table), str(last["hash"]) if last else ""


def drain(signer: Any, *, rotate: bool, events: int | None = None) -> int:
    """The engine can introduce on the first of several turns. The registry waits
    for a complete prefix. In both cases check all turns and exactly one introduction."""
    introductions = 0
    # A cold signer can first walk the old leaves and then integrate the new suffix.
    # An exact multiple of MAX_EVENTS needs a final turn to finish signing.
    limit = 100 if events is None else (events + 2) // CHECKED_A_TURN + events // MAX_EVENTS + 2
    for number in range(1, limit + 1):
        turn = signer.turn(introduce=rotate and not introductions)
        require(turn.ran and turn.alert is None, "log turn failed")
        introductions += int(turn.introduced)
        if not turn.more:
            require(introductions == int(rotate), "missing or duplicate introduction")
            return number
    raise ValueError("log did not catch up")


def integrate(store: Store, scenario: Scenario, *, rotate: bool = False) -> JSON:
    budget = cut(store)[0] if scenario.recipe.engineering else None
    start = time.perf_counter_ns()
    current = scenario.key("log-next")
    signer = (
        RegistryLog(store).integrator()
        if isinstance(store, RegistryStore)
        else Integrator(
            store,
            scenario.key("log") if rotate else current,
            current if rotate else None,
            origin=scenario.origin,
        )
    )
    turns = drain(signer, rotate=rotate, events=budget)
    took = elapsed(start)
    prefix = "hub_" if isinstance(store, RegistryStore) else ""
    with store._db.snapshot() as db:
        leaves = count(db, f"{prefix}log_leaves")
        signed = db.one(f"SELECT size, note FROM {prefix}log_heads ORDER BY size DESC LIMIT 1")
        events = count(db, store._db.baseline.anchor)
        require(signed and signed["size"] == leaves == events + 2, "incomplete signed cut")
    return {"turns": turns, "leaves": leaves, "integrate_ms": took}


def _storage(store: Store, target: str) -> JSON:
    """Physical evidence, kept separate from the deterministic logical manifest."""
    with store._db.snapshot() as db:
        if store.backend == "postgres":
            row = db.one(
                "SELECT pg_database_size(current_database()) AS database_bytes, "
                "SUM(pg_indexes_size(relid))::bigint AS index_bytes FROM pg_stat_user_tables"
            )
            require(row, "missing Postgres sizes")
            return dict(row)
        pages = db.one("PRAGMA page_count")["page_count"]
        page_size = db.one("PRAGMA page_size")["page_size"]
        wal = Path(target + "-wal")
        result = {
            "database_bytes": pages * page_size,
            "wal_bytes": wal.stat().st_size if wal.is_file() else 0,
        }
        if db.one("SELECT sqlite_compileoption_used('ENABLE_DBSTAT_VTAB') AS available")[
            "available"
        ]:
            result["index_bytes"] = db.one(
                "SELECT SUM(pgsize) AS n FROM dbstat WHERE name IN "
                "(SELECT name FROM sqlite_master WHERE type='index')"
            )["n"]
        return result


def _row_digest(row: JSON) -> str:
    return digest(
        encoded(
            {
                key: {"binary": digest(bytes(value))}
                if isinstance(value, bytes | memoryview)
                else value
                for key, value in row.items()
            }
        )
    )


def _image(store: Store, folder: Path) -> JSON:
    """Digest every table including sealed bytes, log tiles and unchained rows, ignoring
    only physical row order. The two backends may serialize values differently."""
    with store._db.snapshot(long=True) as db:
        names = db.all(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            if store.backend == "sqlite"
            else "SELECT table_name AS name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
        )
        references = 0

        def row_hashes(name: str) -> Iterator[str]:
            nonlocal references
            for row in stream(db, f'SELECT * FROM "{name}"'):
                if name == "audit_events" and '"note_ref"' in row["payload"]:
                    references += isinstance(json.loads(row["payload"]).get("note_ref"), dict)
                yield _row_digest(row)

        sizes: dict[str, int] = {}
        hashes: dict[str, str] = {}
        for table in sorted(r["name"] for r in names):
            sizes[table], hashes[table] = sorted_hashes(row_hashes(table), folder)
        if isinstance(store, AuditStore):
            require(references == sizes["notes"], "wrong number of note references")
        events = groups(db, store._db.baseline.anchor, "event")
    return {"rows": sizes, "by_event": events, "rows_sha256": digest(encoded(hashes))}


def _late_stream(store: Store) -> JSON:
    """Diagnose the native refusal without weakening the measurement or changing the cut.
    Only classify the exact gap reproduced by the three-event witness."""
    after = store.checkpoints()[-1]["seq"] if isinstance(store, AuditStore) else None
    with store._db.snapshot(long=True) as db:
        settings = {
            r["name"]: r["value"]
            for r in db.all(
                "SELECT name, value FROM settings WHERE name IN (?, ?)", (LOG_ORIGIN, LOG_ROOT)
            )
        }
        try:
            tiles.check_log(db, settings[LOG_ORIGIN], settings[LOG_ROOT], after)
        except log_format.LogRefused as error:
            require(error.code == log_format.ORG_WALK and error.at is not None, "other log failure")
            leaf = error.at
        else:
            raise ValueError("tail refusal did not reproduce")
        row = db.one(
            "SELECT seq, org_prev, (SELECT MIN(leaf) FROM log_leaves WHERE seq > ?) AS first "
            "FROM log_leaves WHERE leaf = ?",
            (after, leaf),
        )
        require(
            row
            and row["org_prev"]
            and row["org_prev"] < row["first"]
            and leaf >= row["first"] + tiles.PAGE,
            "wrong stream predecessor",
        )
        return {
            "reason": "log",
            "code": "org_walk",
            "leaf": leaf,
            "sequence": row["seq"],
            "previous_leaf": row["org_prev"],
            "first_tail_leaf": row["first"],
            "page_size": tiles.PAGE,
        }


def _checked(
    store: Store,
    scenario: Scenario,
    fixture: JSON,
    *,
    tail: bool = False,
    starting: tuple[int, str] | None = None,
) -> JSON:
    # A read-only verifier already counted its private cut on entry. A writer must
    # count the changed chain independently, outside the interval timed below.
    expected, head = cut(store) if starting is None else starting
    statement = fixture["checkpoint"]
    start = time.perf_counter_ns()
    if isinstance(store, AuditStore):
        public = scenario.signer("checkpoint").public_key()
        require(checkpoint.problem(statement, public) is None, "engine checkpoint failed")
        if tail:
            checked = store.verify(since_checkpoint=True)
            expected -= fixture["checkpoint_events"]
        else:
            checked = store.verify(notes=True, head=statement["head"])
    else:
        named = stated_head(statement, scenario.signer("registry").public_key())
        checked = store.verify(head=named)
    took = elapsed(start)
    if tail and checked == {"ok": False, "events": expected, "reason": "log"}:
        return {
            "ok": False,
            "attempted_events": expected,
            "elapsed_ms": took,
            "failure": _late_stream(store),
        }
    require(checked["ok"] and not checked.get("order"), "chain, rows or stop order failed")
    require(checked["events"] == expected and checked["head"] == head, "wrong verified cut")
    return {
        "ok": True,
        "verified_events": expected,
        "elapsed_ms": took,
        "order_findings": 0,
        **({"notes": checked["notes"]} if "notes" in checked else {}),
    }


def _verification(checked: JSON) -> JSON:
    return {
        "verified_events": checked["verified_events"],
        "order_findings": checked["order_findings"],
        "verify_ms": checked["elapsed_ms"],
        **({"notes": checked["notes"]} if "notes" in checked else {}),
    }


def _seed(scenario: Scenario, target: str, folder: Path) -> JSON:
    from tests.support import bench_data_engine, bench_data_registry

    start = time.perf_counter_ns()
    with scenario.draws(), scenario.open(target, seeding=True) as store:
        opened = elapsed(start)
        filling = time.perf_counter_ns()
        if isinstance(store, AuditStore):
            manifest = bench_data_engine.seed(store, scenario, folder, target)
        else:
            manifest = bench_data_registry.seed(store, scenario, folder)
        written = elapsed(filling)
        events, head = cut(store)
        require(events == scenario.recipe.events, "incorrect number of committed events")
        integrated = integrate(store, scenario, rotate=True)
        measuring = time.perf_counter_ns()
        if isinstance(store, RegistryStore):
            manifest["checkpoint"] = store.checkpoint()
        fixture = {
            "engine_version": __version__,
            "mark": store._db.baseline.version,
            "events": events,
            "head": head,
            "leaves": integrated["leaves"],
            "start_utc": START.isoformat(),
            "cut_utc": scenario.now.isoformat(),
            **manifest,
            **_image(store, folder),
        }
        checked = _checked(store, scenario, fixture)
        if isinstance(store, AuditStore):
            check_notes(fixture, "seed", checked)
        fixture["sha256"] = digest(encoded(fixture))
        verification = elapsed(measuring)
        storage = _storage(store, target)
    return {
        "fixture": fixture,
        "elapsed_ms": elapsed(start),
        "open_ms": opened,
        "write_ms": written,
        "validation_ms": verification,
        "storage": storage,
        **integrated,
        **_verification(checked),
    }


def _typescript(
    folder: Path, entry: JSON, leaves: int, heads: int, streams: int, timeout: int
) -> JSON:
    """The only subprocess this fresh worker starts. Report its OS peak separately."""
    import resource

    build = folder.parent / "typescript"
    trust = folder / "entry.json"
    trust.write_bytes(encoded(entry))
    start = time.perf_counter_ns()
    done = subprocess.run(
        [
            build / "node",
            build / "dist/src/cli.js",
            "verify-dir",
            folder / "export",
            "--entry",
            trust,
        ],
        text=True,
        capture_output=True,
        check=True,
        timeout=timeout,
        env={"HOME": str(folder), "TZ": "UTC"},
    )
    took = elapsed(start)
    peak = rss_bytes(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, sys.platform)
    require(
        done.stdout.strip()
        == f"valid: {leaves} leaves, {heads} heads, {streams} organizations' streams",
        "second verifier disagreed",
    )
    return {"verified_leaves": leaves, "elapsed_ms": took, "peak_rss_bytes": peak}


def _export(
    store: AuditStore, scenario: Scenario, folder: Path, leaves: int, verifier_seconds: int
) -> JSON:
    from mendari.cli import _ExportFolder
    from mendari.core.log import export

    start = time.perf_counter_ns()
    copy = folder / "export"
    made = export.export(store, copy, origin=scenario.origin)
    require(made and made.size == leaves, "wrong exported cut")
    # Trust the externally fixed key, not a replacement root in the store under test.
    public = log_format.public_of(scenario.origin, scenario.signer("log"))
    entry = {
        "origin": scenario.origin,
        "kind": log_format.ENGINE_LOG,
        "from": 1,
        "keys": [log_format.key_text(public)],
    }
    require(entry == export.root_entry(store), "unexpected root key")
    root = log_format.trust_entry(
        scenario.origin, log_format.ENGINE_LOG, 1, [log_format.key_text(public)]
    )
    wrote = elapsed(start)
    start = time.perf_counter_ns()
    checked = log_format.verify_log(_ExportFolder(copy), root)
    took = elapsed(start)
    require(checked.leaves == leaves, "wrong verified export")
    extra = {}
    if (folder.parent / "typescript").is_dir():
        extra["typescript"] = _typescript(
            folder, entry, leaves, checked.heads, checked.streams, verifier_seconds
        )
    return {
        **extra,
        "elapsed_ms": took,
        "write_ms": wrote,
        "verified_leaves": checked.leaves,
        "streams": checked.streams,
        "bytes": sum(f.stat().st_size for f in copy.rglob("*") if f.is_file()),
        "sha256": digest(
            encoded(
                {
                    str(f.relative_to(copy)): digest(f.read_bytes())
                    for f in copy.rglob("*")
                    if f.is_file()
                }
            )
        ),
    }


def exercise(
    recipe: Recipe,
    job: str,
    target: str,
    folder: Path,
    fixture: JSON,
    *,
    verifier_seconds: int = 120,
    pooler: str | None = None,
) -> JSON:
    scenario = Scenario(recipe)
    os.environ.update(
        {
            "MENDARI_TIMEZONE": "UTC",
            "MENDARI_LOG_ORIGIN": "e7.example.org/engine/log",
            "MENDARI_REGISTRY_LOG_ORIGIN": "e7.example.org/registry/log",
            "MENDARI_REGISTRY_REGRESSION": "off",
            yank.KEY_ENV: base64.b64encode(scenario.key("registry")).decode(),
        }
    )
    if recipe.profile == "registry":
        initial = job in ("seed", "rebuild")
        os.environ["MENDARI_REGISTRY_LOG_KEY"] = base64.b64encode(
            scenario.key("log" if initial else "log-next")
        ).decode()
        if initial:
            os.environ["MENDARI_REGISTRY_LOG_NEXT_KEY"] = base64.b64encode(
                scenario.key("log-next")
            ).decode()
        else:
            os.environ.pop("MENDARI_REGISTRY_LOG_NEXT_KEY", None)
    if job in ("seed", "rebuild"):
        return _seed(scenario, target, folder)
    scenario.now = datetime.fromisoformat(fixture["cut_utc"])
    with scenario.open(target, read_only=job in ("verify", "tail", "export")) as store:
        events, head = cut(store)
        require((events, head) == (fixture["events"], fixture["head"]), "wrong starting cut")
        if job in ("verify", "tail"):
            result = _checked(store, scenario, fixture, tail=job == "tail", starting=(events, head))
        elif job in ("purge", "resume"):
            from tests.support import bench_data_engine, bench_data_registry

            with clock.override(
                utc=lambda: scenario.now, monotonic=time.monotonic, chain_uses_clock=True
            ):
                if isinstance(store, AuditStore):
                    result = bench_data_engine.purge(
                        store, scenario, fixture, resume=job == "resume"
                    )
                    result.update(integrate(store, scenario))
                else:
                    result = bench_data_registry.purge(store, fixture)
                result.update(_verification(_checked(store, scenario, fixture)))
        elif isinstance(store, AuditStore) and job == "export":
            result = _export(store, scenario, folder, fixture["leaves"], verifier_seconds)
        elif isinstance(store, AuditStore) and job in ("queue", "benchmark"):
            from tests.support.bench_data_http import requests

            result = requests(job, store, target, scenario, fixture, folder, pooler=pooler)
            result["peak_at_requests_bytes"] = peak_bytes()
            result.update(integrate(store, scenario))
            result.update(_verification(_checked(store, scenario, fixture)))
        else:
            raise ValueError("invalid job")
        if isinstance(store, AuditStore) and job not in ("tail", "export"):
            check_notes(fixture, job, result)
    return {"starting_events": events, "starting_head": head, **result}
