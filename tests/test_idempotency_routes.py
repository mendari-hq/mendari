# SPDX-License-Identifier: Apache-2.0
"""The inventory of keyed routes (ADR-0037, section 2, point 2): every route that changes
anything is keyed, keyed by its natural key, or excluded with a reason, in
`server/idempotency.py` `ROUTES`; and a `GET` that writes is found by measuring it, every
documented `GET` of the contract worlds asked once and the database read before and after, not
by a list kept by hand. Every request is synthetic."""

from __future__ import annotations

import hashlib
import socket
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.routing import BaseRoute, Mount

from mendari.server.idempotency import MUTATING, ROUTES
from tests.support.contract_world import MODES, World
from tests.test_openapi_contract import request_for

# Tables a read may change without changing anything a request is answered from: the
# limiters' buckets and a signed-in session's last use. Named, so that anything else is found.
BOOKKEEPING = frozenset({"rate_buckets", "registry_rate_buckets"})


def walk(routes: list[BaseRoute], prefix: str = "") -> Iterator[tuple[str, str]]:
    for route in routes:
        if isinstance(route, Mount):
            yield from walk(list(route.routes), prefix + route.path)
            continue
        for method in sorted(getattr(route, "methods", None) or ()):
            yield method, prefix + str(getattr(route, "path", ""))


def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("the inventory attempted a network connection")

    monkeypatch.setattr(socket, "create_connection", refused)
    monkeypatch.setattr(socket, "getaddrinfo", refused)


@pytest.mark.parametrize("mode", MODES)
def test_every_mutating_route_is_keyed_or_excluded_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    offline(monkeypatch)
    world = World(mode, tmp_path, monkeypatch)
    mutating = {(m, p) for m, p in walk(list(world.app.router.routes)) if m in MUTATING}
    assert mutating, mode
    missing = sorted(mutating - ROUTES.keys())
    assert not missing, "not in ROUTES:\n" + "\n".join(f"{m} {p}" for m, p in missing)
    for found in mutating:
        assert ROUTES[found].reason.strip(), found
    for route in ROUTES.values():
        assert route.policy in {"keyed", "in_write", "derived", "natural", "excluded"}, route
        assert route.policy != "keyed" or route.result_kind != "record", route


def contents(db: Path) -> dict[str, str]:
    """Each table's rows, as a digest: what a request changed shows as a table whose digest
    moved."""
    with sqlite3.connect(db) as connection:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        said: dict[str, str] = {}
        for table in tables:
            digest = hashlib.sha256()
            for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY 1'):
                digest.update(repr(row).encode())
            said[table] = digest.hexdigest()
    return said


def databases(world: World) -> list[Path]:
    return sorted({path for path in world.tmp_path.rglob("*.db") if path.is_file()})


@pytest.mark.parametrize("mode", ["open", "memberships"])
def test_a_get_that_writes_is_listed_with_its_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    offline(monkeypatch)
    world = World(mode, tmp_path, monkeypatch)
    doc = world.doc
    writes: dict[str, set[str]] = {}
    with world:
        gets = [
            (path, operations["get"])
            for path, operations in doc["paths"].items()
            if "get" in operations
        ]
        assert gets
        for path, declared in gets:
            operation = f"GET {path}"
            sent = request_for(world, operation, declared)  # what it needs made, made first
            before = {db: contents(db) for db in databases(world)}
            world.client.request("GET", sent["url"], **sent["call"])
            for db in databases(world):
                after = contents(db)
                moved = {
                    table
                    for table, digest in after.items()
                    if before.get(db, {}).get(table) != digest and table not in BOOKKEEPING
                }
                if moved:
                    writes.setdefault(path, set()).update(moved)
    unlisted = sorted(path for path in writes if ("GET", path) not in ROUTES)
    assert not unlisted, "GETs that write, not in ROUTES:\n" + "\n".join(
        f"{path}: {sorted(writes[path])}" for path in unlisted
    )
