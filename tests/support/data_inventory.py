# SPDX-License-Identifier: Apache-2.0
"""An explicit first check for every column. The database catalog and pins are independent."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

TESTS = Path(__file__).resolve().parents[1]
MARKS = {"engine": 6, "registry": 4}
GROUPS = {"content", "identity", "scalar", "number"}
TYPES = {
    "text": "TEXT",
    "bytea": "BLOB",
    "integer": "INTEGER",
    "double precision": "REAL",
    "bigint": "BIGINT",
}
Catalog = dict[str, list[tuple[str, str]]]
Manifest = dict[str, dict[str, dict[str, list[str]]]]


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate entry")
    return dict(pairs)


def read() -> Manifest:
    content: Manifest = json.loads(
        (TESTS / "fixtures/data-inventory.json").read_bytes(), object_pairs_hook=_unique
    )
    return content


def expected(stores: tuple[str, ...]) -> Catalog:
    tables: Catalog = {}
    for store in stores:
        path = TESTS / "pins" / f"mendari-{store}-{MARKS[store]}.json"
        definitions = json.loads(path.read_bytes())["schema"]["columns"]
        for table, raw in definitions.items():
            columns = [(item[0], item[1]) for item in raw]
            if table in tables and (table != "rate_limits" or tables[table] != columns):
                raise ValueError("inconsistent shared definition")
            tables[table] = columns
    return tables


def checked(inventory: Manifest) -> dict[tuple[str, str], str]:
    if inventory.keys() != MARKS.keys():
        raise ValueError("unclassified store")
    groups: dict[tuple[str, str], str] = {}
    for name, stock in inventory.items():
        catalog = expected((name,))
        if name == "registry":
            del catalog["rate_limits"]  # one physical definition, already checked on the engine
        if set(stock) != set(catalog):
            raise ValueError("unclassified table")
        for table, columns in catalog.items():
            fields = stock[table]
            if fields.keys() != GROUPS:
                raise ValueError("unrecognized class")
            for kind, items in fields.items():
                for column in items:
                    key = table, column
                    if key in groups:
                        raise ValueError("duplicate classification")
                    groups[key] = kind
            if {col for owner, col in groups if owner == table} != {col for col, _ in columns}:
                raise ValueError("unclassified column")
            for column, datatype in columns:
                if (datatype in {"INTEGER", "REAL", "BIGINT"}) != (
                    groups[table, column] == "number"
                ):
                    raise ValueError("wrong type")
    return groups


def actual(target: str) -> Catalog:
    """Read only the catalog of a disposable test database after both stores close."""
    tables: Catalog = {}
    if target.startswith(("postgresql://", "postgres://")):
        import psycopg

        with psycopg.connect(target) as db:
            db.execute("SET TRANSACTION READ ONLY")
            for table, column, datatype, identity in db.execute(
                "SELECT table_name, column_name, data_type, is_identity "
                "FROM information_schema.columns WHERE table_schema=current_schema() "
                "ORDER BY table_name, ordinal_position"
            ):
                kind = TYPES.get(str(datatype), str(datatype))
                # SQLite's INTEGER PRIMARY KEY is also a signed 64-bit sequence.
                if (
                    identity == "YES"
                    and column == "seq"
                    and table in ("audit_events", "hub_events")
                ):
                    kind = "INTEGER"
                tables.setdefault(table, []).append((column, kind))
        return tables
    with closing(sqlite3.connect(Path(target).as_uri() + "?mode=ro", uri=True)) as local:
        for (table,) in local.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        ):
            rows = local.execute(
                "SELECT name,type FROM pragma_table_info(?) ORDER BY cid", (table,)
            )
            tables[table] = [(str(name), str(kind)) for name, kind in rows]
    return tables
