# SPDX-License-Identifier: Apache-2.0
"""Build and check one quiescent, synthetic pair in the mounted runner's private worker."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

from mendari import AuditStore, __version__, settings
from mendari.core import checkpoint
from mendari.core.audit._schema import LOG_ORIGIN, LOG_ROOT
from mendari.core.db import Session
from mendari.core.log import ENGINE, REGISTRY, Layout
from mendari.core.log.heads import Trusted, verifier_key
from mendari.hub import yank
from mendari.hub.registry import RegistryStore
from tests.support import bench_data_engine, bench_data_registry, data_inventory
from tests.support import bench_data_fixture as base
from tests.support.bench_data import JSON, PROFILES, check_notes, digest, elapsed, encoded
from tests.support.bench_data_fixture import START, Scenario, Store, count, cut, groups, require
from tests.support.bench_data_stream import sorted_hashes, stream

if TYPE_CHECKING:
    from tests.support.bench_mounted import Recipe

LAYOUTS = {"engine": ENGINE, "registry": REGISTRY}
BUCKET = "e7-mounted"
NOW_MS = int(START.timestamp() * 1000)


def settings_for(engine: Scenario, registry: Scenario, *, initial: bool = False) -> dict[str, str]:
    """Synthetic worker settings. The registry's acceptance key never comes from the engine."""
    values = {
        "MENDARI_TIMEZONE": "UTC",
        "MENDARI_REGISTRY_REGRESSION": "off",
        settings.LOG_ORIGIN: engine.origin,
        settings.REGISTRY_LOG_ORIGIN: registry.origin,
        yank.KEY_ENV: base64.b64encode(registry.key("registry")).decode(),
        settings.REGISTRY_LOG_KEY: base64.b64encode(
            registry.key("log" if initial else "log-next")
        ).decode(),
    }
    if initial:
        values[settings.REGISTRY_LOG_NEXT_KEY] = base64.b64encode(registry.key("log-next")).decode()
    else:
        values.update(
            {
                settings.LOG_KEY: base64.b64encode(engine.key("log-next")).decode(),
                checkpoint.KEY_ENV: base64.b64encode(engine.key("checkpoint")).decode(),
                "MENDARI_PHI_MODE": "encrypt",
                "MENDARI_PHI_KEY": base64.b64encode(engine.phi.key).decode(),
                "MENDARI_INPUT_HASH_KEY": base64.b64encode(engine.phi.hash_key).decode(),
            }
        )
    return values


def signers(scenario: Scenario) -> dict[str, str]:
    signing = "registry" if scenario.recipe.profile == "registry" else "checkpoint"
    return {
        name: checkpoint.key_id(scenario.signer(key).public_key())
        for name, key in (("checkpoint", signing), ("log", "log"), ("log_next", "log-next"))
    }


def _seed(scenario: Scenario, target: str, folder: Path, *, first: bool) -> tuple[JSON, JSON]:
    # Enter the draw stream exactly once for this store. Include opening, the old engine
    # writer, rotation, integration and the checkpoint. Leave before touching its peer.
    start = time.perf_counter_ns()
    with scenario.draws(), scenario.open(target, seeding=True) as store:
        opened = elapsed(start)
        start = time.perf_counter_ns()
        if first:
            require(store.rate_take(BUCKET, 1, 1, NOW_MS) is None, "nonempty limiter")
        else:
            require(store.rate_peek(BUCKET, 1, 1, NOW_MS) == 1, "separate limiters")
        if isinstance(store, AuditStore):
            manifest = bench_data_engine.seed(store, scenario, folder, target)
        else:
            manifest = bench_data_registry.seed(store, scenario, folder)
        written = elapsed(start)
        events, head = cut(store)
        require(events == scenario.recipe.events, "incorrect number of committed events")
        log = base.integrate(store, scenario, rotate=True)
        if isinstance(store, RegistryStore):
            manifest["checkpoint"] = store.checkpoint()
        manifest.update(
            engine_version=__version__,
            mark=store._db.baseline.version,
            seed=scenario.recipe.seed,
            events=events,
            head=head,
            leaves=log["leaves"],
            start_utc=START.isoformat(),
            cut_utc=scenario.now.isoformat(),
            signers=signers(scenario),
        )
    return manifest, {"open_ms": opened, "write_ms": written, **log}


def _signed(db: Session, scenario: Scenario, layout: Layout) -> int:
    """Tie each signed cut to the two expected public keys, independent of the database."""
    meta = {
        row[layout.key]: row["value"]
        for row in db.all(
            f"SELECT {layout.key}, value FROM {layout.settings} WHERE {layout.key} IN (?, ?)",
            (LOG_ORIGIN, LOG_ROOT),
        )
    }
    introductions = db.all(
        f"SELECT leaf, introduction FROM {layout.leaves} WHERE seq IS NULL AND leaf > 0"
    )
    require(meta[LOG_ORIGIN] == scenario.origin and len(introductions) == 1, "wrong log")
    trusted = Trusted.read(scenario.origin, meta[LOG_ROOT], introductions, kind=layout.kind)
    require(
        trusted.root.keys == (verifier_key(scenario.origin, scenario.key("log")),)
        and trusted.entry.keys == (verifier_key(scenario.origin, scenario.key("log-next")),),
        "unexpected log signer",
    )
    newest = db.one(layout.newest)
    if not newest:
        raise ValueError("missing signed head")
    signed = trusted.head(newest["note"])
    require(
        signed.size == newest["size"] == count(db, layout.leaves) == scenario.recipe.events + 2,
        "incomplete signed cut",
    )
    return signed.size


def _images(db: Session, folder: Path, catalog: data_inventory.Catalog) -> JSON:
    """One snapshot, one bounded scan of each physical table, three disjoint digests.

    The single-store _image hashes the whole database, including the other store when
    mounted. Use its exact row encoding and external sort, partitioned by the writer pins.
    """
    private = {p: set(data_inventory.expected((p,))) for p in PROFILES}
    shared = private["engine"] & private["registry"]
    require(shared == {"rate_limits"}, "unexpected shared catalog")
    references = 0

    def hashes(table: str) -> Iterator[str]:
        nonlocal references
        for row in stream(db, f'SELECT * FROM "{table}"'):
            if table == ENGINE.events and '"note_ref"' in row["payload"]:
                references += isinstance(json.loads(row["payload"]).get("note_ref"), dict)
            yield base._row_digest(row)

    images: JSON = {}
    for profile, tables in (*private.items(), ("shared", shared)):
        rows: dict[str, int] = {}
        fingerprints: dict[str, str] = {}
        for table in sorted(tables if profile == "shared" else tables - shared):
            rows[table], fingerprints[table] = sorted_hashes(hashes(table), folder)
        images[profile] = {"rows": rows, "rows_sha256": digest(encoded(fingerprints))}
        if profile != "shared":
            images[profile]["by_event"] = groups(db, LAYOUTS[profile].events, "event")
    require(sum(len(image["rows"]) for image in images.values()) == len(catalog), "missing table")
    require(references == images["engine"]["rows"]["notes"], "wrong note population")
    return images


def _verified(store: Store, scenario: Scenario, manifest: JSON) -> JSON:
    start = time.perf_counter_ns()
    starting = cut(store)
    require(starting == (manifest["events"], manifest["head"]), "changed starting cut")
    checked = base._checked(store, scenario, manifest, starting=starting)
    if isinstance(store, AuditStore):
        check_notes(manifest, "verify", checked)
        require(store.phi_check()["ready"], "unreadable sealed row")
    else:
        require(manifest["checkpoint"]["head"] == starting[1], "wrong registry checkpoint")
    with store._db.snapshot() as db:
        signed = _signed(db, scenario, LAYOUTS[scenario.recipe.profile])
    return {
        "ok": checked["ok"],
        "validation_ms": elapsed(start),
        "starting_events": starting[0],
        "starting_head": starting[1],
        "signed_leaves": signed,
        "sha256": manifest["sha256"],
        **base._verification(checked),
    }


def _exercise(
    recipe: Recipe, order: list[str], target: str, folder: Path, expected: JSON | None
) -> JSON:
    """No writer or deterministic draws remain active when either chain is checked."""
    from tests.support.bench_data_http import _ExpectedQueue

    started = time.perf_counter_ns()
    scenarios = {p: Scenario(recipe.store(p)) for p in PROFILES}
    engine, registry = scenarios["engine"], scenarios["registry"]
    manifests: JSON = {}
    stats: JSON = {"order": order}
    if expected is None:
        with patch.dict(os.environ, settings_for(engine, registry, initial=True)):
            for i, profile in enumerate(order):
                manifests[profile], stats[profile] = _seed(
                    scenarios[profile], target, folder, first=i == 0
                )
    else:
        for profile in order:
            manifests[profile] = dict(expected[profile])
            del manifests[profile]["sha256"]
            stats[profile] = {}

    # Direct catalog inspection after both writers closed. Reopen both against the very
    # same target. A snapshot on just one connection must see both full row families.
    catalog = data_inventory.actual(target)
    require(catalog == data_inventory.expected(PROFILES), "mounted catalog mismatch")
    with patch.dict(os.environ, settings_for(engine, registry)), ExitStack() as stack:
        stores: dict[str, Store] = {}
        for profile in order:
            opened = scenarios[profile].open(target, read_only=True)
            stack.enter_context(opened)
            stores[profile] = opened
        stats["backend"] = stores["engine"].backend
        require(stats["backend"] == stores["registry"].backend, "different backends")
        require(all(s.rate_peek(BUCKET, 1, 1, NOW_MS) == 1 for s in stores.values()), "limiter")
        with stores["engine"]._db.snapshot(long=True) as db:
            images = _images(db, folder, catalog)
        shared = images["shared"]
        shared["sha256"] = digest(encoded(shared))
        fixture: JSON = {
            "tables": len(catalog),
            "columns": sum(map(len, catalog.values())),
            "catalog_sha256": digest(encoded(catalog)),
            "shared": shared,
        }
        for profile, store in stores.items():
            manifest = {**manifests[profile], **images[profile]}
            manifest["sha256"] = digest(encoded(manifest))
            stats[profile].update(_verified(store, scenarios[profile], manifest))
            fixture[profile] = manifest
        stats["storage"] = base._storage(stores["engine"], target)
    if stores["engine"].backend == "sqlite":
        # A last mode=ro close leaves even an empty WAL and -shm behind. Have SQLite
        # finish the checkpoint itself. The parent still refuses any remaining journal.
        with closing(sqlite3.connect(Path(target).as_uri() + "?mode=rw", uri=True)) as local:
            result = local.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            require(result == (0, 0, 0), "incomplete checkpoint")
    _ExpectedQueue(folder / "queue.jsonl", fixture["engine"])
    fixture["sha256"] = digest(encoded(fixture))
    require(expected is None or fixture == expected, "copy differs from starting cut")
    return {
        **stats,
        "fixture": fixture,
        "fixture_sha256": fixture["sha256"],
        "shared_sha256": shared["sha256"],
        "elapsed_ms": elapsed(started),
    }
