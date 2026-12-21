# SPDX-License-Identifier: Apache-2.0
"""Resolve reviewed content rules against /6 and /4, independently of schema generation."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from tests.support import data_inventory

TESTS = Path(__file__).resolve().parents[1]
CONTRACTS = TESTS / "contracts"
LAYOUTS = {"engine": "mendari-engine/6", "registry": "mendari-registry/4"}
EVENTS = {"engine": "audit_events.payload", "registry": "hub_events.payload"}
Key = tuple[str, str]
Catalog = dict[Key, str]
Paths = dict[str, dict[str, list[str]]]


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # Reject collisions *before* the contract model can strip whitespace from keys.
    if len({name.strip() for name, _ in pairs}) != len(pairs):
        raise ValueError("duplicate member")
    return dict(pairs)


def _nonfinite(_: str) -> None:
    raise ValueError("nonfinite number")


def parse(raw: str | bytes) -> Any:
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_nonfinite)


def read() -> dict[str, Any]:
    return parse((CONTRACTS / "data_lifetime.json").read_bytes())


def paths() -> Paths:
    return parse((CONTRACTS / "data_lifetime_paths.json").read_bytes())


class _Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, str_min_length=1
    )


class Retention(_Contract):
    clock: str
    erasure: str
    residual: str


class Medium(_Contract):
    custodian: str
    expiry: str
    unknowns: str


class Observation(_Contract):
    status: Literal["covered", "retained", "unsupported"]
    fields: list[str] = Field(min_length=1)
    scope: str


class Column(_Contract):
    sql: Literal["TEXT", "BLOB", "INTEGER", "BIGINT", "REAL"]
    check: Literal["number", "identity", "scalar", "content"]
    # Opaque fields need a reviewed description beyond their SQLite storage class.
    encoding: str | None = None
    key: str | None = None
    max_bytes: str | None = None
    variants: dict[str, str] | None = None
    lifetime: str | None = None
    copies: list[str] | None = None
    # Destinations that receive only a reference or commitment from this field.
    references: dict[str, str] = Field(default_factory=dict)
    proofs: list[str] = Field(default_factory=list)


class Written(_Contract):
    """Where one marker of a write witness was ever sent, the copies cleared since included:
    `sources` by a caller, each on its own, the rest as a copy. An empty list says it was never
    sent to the database at all."""

    sources: list[str] = Field(min_length=1)
    written: list[str]


class Read(_Contract):
    """One column as it was when a person read its writers: the hash of the code the answer
    rests on (`data_lifetime_origin.rests_on`), its writers and the functions `through` names,
    where the value they are given comes from."""

    code: str = Field(pattern=r"^[0-9a-f]{12}$")
    through: list[str] = Field(default_factory=list)


class Shaped(_Contract):
    """Columns a person read the writers of, where the source reader
    (`data_lifetime_origin.py`) cannot prove it: what shape alone they hold, and why."""

    shape: Literal["time", "day", "digest", "id", "kind", "word", "bytes"]
    why: str
    fields: dict[str, Read] = Field(min_length=1)


class Text(_Contract):
    """Which columns hold a person's words, a name, an address or case content in ordinary use,
    and which cannot though the source reader does not prove it. Every other text or binary
    column that is not proved could hold text, and needs no entry to count as such."""

    holds: list[str] = Field(min_length=1)
    reviewed: list[Shaped]


class Table(_Contract):
    stores: list[str] = Field(min_length=1)
    purpose: str
    source: str
    writers: list[str] = Field(min_length=1)
    owner: str
    readers: str
    lifetime: str
    copies: list[str] = Field(min_length=1)
    unknowns: str
    columns: dict[str, Column] = Field(min_length=1)


class Inventory(_Contract):
    layouts: dict[str, str]
    revision: Literal[0]
    media: dict[str, Medium]
    common_copies: list[str] = Field(min_length=1)
    retention: dict[str, Retention]
    observations: dict[str, Observation]
    text: Text
    # By write witness (`tests/test_data_lifetime_writes.py`), then by its marker.
    writes: dict[str, dict[str, Written]]
    tables: dict[str, Table]


@dataclass(frozen=True)
class Rule:
    """One physical field. A proof concerns only the operation in its scope."""

    table: Table
    column: Column
    retention: Retention
    copies: tuple[str, ...]
    evidence: tuple[Observation, ...]
    paths: dict[str, list[str]]

    @property
    def check(self) -> str:
        return self.column.check

    @property
    def stores(self) -> list[str]:
        return self.table.stores

    @property
    def encoding(self) -> str:
        return (
            self.column.encoding
            or {
                "TEXT": "SQLite text",
                "BLOB": "Binary",
                "INTEGER": "Integer",
                "BIGINT": "Integer",
                "REAL": "Binary64",
            }[self.column.sql]
        )

    @property
    def max_bytes(self) -> str:
        if self.column.max_bytes:
            return self.column.max_bytes
        if self.check == "number":
            return "8 for the intended numeric value. SQLite affinity alone is insufficient"
        return "Unknown per-field bound. No length in this SQL declaration"

    @property
    def key(self) -> str:
        if self.column.key:
            return self.column.key
        if self.check == "identity":
            return "Restricted identity or attribution field. No separate cell seal assumed"
        return "No separate seal assumed for this scalar. Check the source or commitment"


@dataclass(frozen=True)
class Reader:
    """One read-only snapshot of a whole database, on a connection of the inspector's own."""

    kind: Literal["sqlite", "postgres"]
    rows: Callable[[str], list[dict[str, Any]]]


@contextmanager
def reading(target: str | Path) -> Iterator[Reader]:
    """Never through the store under test: its sessions, pools and readers are the subject."""
    if str(target).startswith(("postgresql://", "postgres://")):
        import psycopg
        from psycopg import IsolationLevel
        from psycopg.rows import dict_row

        with psycopg.connect(str(target), row_factory=dict_row) as remote:
            remote.isolation_level = IsolationLevel.REPEATABLE_READ
            remote.read_only = True
            yield Reader("postgres", lambda sql: remote.execute(sql.encode()).fetchall())
            remote.rollback()
        return
    uri = Path(target).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as local:
        local.row_factory = sqlite3.Row
        local.execute("BEGIN")  # one snapshot of the catalog and of every row
        yield Reader("sqlite", lambda sql: [dict(row) for row in local.execute(sql)])


# Anything that can hold rows, a view and a foreign table included: one that no store declares
# is unclassified. A column under a type of its own keeps that type's name, which matches none.
_POSTGRES_FIELDS = """
SELECT c.relname AS "table", a.attname AS "column", a.attidentity <> '' AS counted,
       format_type(a.atttypid, a.atttypmod) AS kind
FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
WHERE c.relnamespace = current_schema()::regnamespace AND c.relkind IN ('r', 'p', 'm', 'v', 'f')
  AND a.attnum > 0 AND NOT a.attisdropped
"""
_SQLITE_FIELDS = """
SELECT t.name AS "table", c.name AS "column", c.type AS kind, 0 AS counted
FROM sqlite_master t JOIN pragma_table_xinfo(t.name) c
WHERE t.type IN ('table', 'view') AND t.name NOT GLOB 'sqlite_*'
"""


def _reviewed_queue(reader: Reader) -> bool:
    """The engine's content rules are reviewed for its mark's catalog, whose two queue indexes
    have no fields of their own: each must be there, exactly as the mark defines it.

    Read the catalog in the same snapshot that supplies the columns and bodies to the
    inspector. Two matching names or a previous open cannot establish that the definitions
    still agree. A column, table or view is the inspector's to name.
    """
    from mendari.core import layout, layout_catalog
    from tests.support import queue_layout

    pair = {f"index decisions.{queue_layout.OWNER}", f"index decisions.{queue_layout.AGENT}"}
    defined = layout.manifests()[reader.kind, LAYOUTS["engine"], 0].objects
    query = (
        layout_catalog.SQLITE_CATALOG
        if reader.kind == "sqlite"
        else layout_catalog.POSTGRES_CATALOG
    )
    found = layout_catalog.census(reader.kind, reader.rows(query))
    return pair <= defined.keys() and all(found.get(name) == defined[name] for name in pair)


def fields(reader: Reader) -> Catalog:
    """Every physical column, as the inventory names its type, generated and hidden included."""
    found: Catalog = {}
    rows = reader.rows(_POSTGRES_FIELDS if reader.kind == "postgres" else _SQLITE_FIELDS)
    for row in rows:
        kind = row["kind"]
        if reader.kind == "postgres":
            kind = data_inventory.TYPES.get(kind, kind)
            # SQLite's INTEGER PRIMARY KEY is also a signed 64-bit sequence.
            if row["counted"] and (row["table"], row["column"]) in (
                ("audit_events", "seq"),
                ("hub_events", "seq"),
            ):
                kind = "INTEGER"
        found[row["table"], row["column"]] = kind
    for table, key, store in (("settings", "name", "engine"), ("hub_meta", "key", "registry")):
        if (table, key) in found:
            metadata = {
                row["name"]: row["value"]
                for row in reader.rows(
                    f"SELECT {key} AS name, value FROM {table} WHERE {key} IN ('schema', 'layout')"
                )
            }
            # The mark's migration deletes the layout row: a store that names one is not the
            # mark's only layout, the one reviewed here.
            if (
                metadata.get("schema") != LAYOUTS[store]
                or "layout" in metadata
                or (store == "engine" and not _reviewed_queue(reader))
            ):
                raise ValueError(f"unreviewed layout in {table}")
    return found


_POSTGRES_KEYS = """
SELECT c.relname AS "table", a.attname AS "column"
FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY(i.indkey)
WHERE c.relnamespace = current_schema()::regnamespace AND i.indisprimary
ORDER BY c.relname, array_position(i.indkey::int2[], a.attnum)
"""
_SQLITE_KEYS = """
SELECT t.name AS "table", c.name AS "column"
FROM sqlite_master t JOIN pragma_table_xinfo(t.name) c
WHERE t.type = 'table' AND t.name NOT GLOB 'sqlite_*' AND c.pk > 0 ORDER BY t.name, c.pk
"""


def keys(reader: Reader) -> dict[str, tuple[str, ...]]:
    """The columns that name a row of each table, in the primary key's order."""
    found: dict[str, tuple[str, ...]] = {}
    for row in reader.rows(_POSTGRES_KEYS if reader.kind == "postgres" else _SQLITE_KEYS):
        found[row["table"]] = (*found.get(row["table"], ()), row["column"])
    return found


def catalog(target: str | Path) -> Catalog:
    """Fresh real stores, closed by the caller. Include generated and hidden columns."""
    with reading(target) as reader:
        return fields(reader)


def compare(rules: dict[Key, Rule], stores: tuple[str, ...], actual: Catalog) -> None:
    if not stores or not set(stores) <= LAYOUTS.keys():
        raise ValueError("unknown store")
    expected = {key: r.column.sql for key, r in rules.items() if set(stores).intersection(r.stores)}
    for field, kind in actual.items():
        name = ".".join(field)
        if field not in expected:
            raise ValueError(f"unclassified column {name}")
        if kind != expected[field]:
            raise ValueError(f"unexpected type for {name}")
    if missing := expected.keys() - actual.keys():
        raise ValueError(f"missing column {'.'.join(min(missing))}")


def check_paths(reviewed: Paths) -> None:
    """No automatic adoption of new pin keys. Retain the pin's opaque and data-keyed notation."""
    expected: Paths = {}
    for store, mark in LAYOUTS.items():
        pin = parse((TESTS / "pins" / (mark.replace("/", "-") + ".json")).read_bytes())
        if pin["mark"] != mark:
            raise ValueError("wrong pin")
        expected[EVENTS[store]] = {kind: list(keys) for kind, keys in pin["kinds"].items()}
        for field, keys in pin["documents"].items():
            expected[field] = {"document": list(keys)}
        # A compatible key is optional in an individual write but mandatory in the
        # inventory of what this mark can write. Keep it local to its kind or document.
        for entry in pin["compatible"]:
            if ("kind" in entry) == ("document" in entry):
                raise ValueError(f"ambiguous compatible entry in {mark}")
            if "kind" in entry:
                field, variant = EVENTS[store], entry["kind"]
            else:
                field, variant = entry["document"], "document"
            expected.setdefault(field, {}).setdefault(variant, []).extend(entry.get("keys", ()))
    if reviewed.keys() != expected.keys():
        raise ValueError("unclassified document")
    for field, variants in expected.items():
        if reviewed[field].keys() != variants.keys():
            raise ValueError(f"unclassified variant in {field}")
        for variant, names in variants.items():
            seen = reviewed[field][variant]
            if not isinstance(seen, list) or len(set(seen)) != len(seen) or set(seen) != set(names):
                raise ValueError(f"unclassified or repeated path in {field} {variant}")


# The key's full spelling matters. A new suffix is not covered by an old prefix.
_DYNAMIC = {"settings": "value", "hub_meta": "value", "smart_sessions": "data"}
_VARIANTS = {
    "settings.value": {
        "schema",
        "layout",
        "log.origin",
        "log.root",
        "log.alive",
        "first_admin",
        "phi_protected",
        "phi_key_target",
        "phi_key_known:{id}",
        "phi_key_retired:{id}",
        "hash_epoch:{id}",
        "monitor_reported:{day}",
        "registry.log-pin.{sha}.{sha}",
        "recovery.enrolment",
        "recovery.round_withheld:{uuid}",
        "recovery.refused:{id}",
        "log.archive.{sha}.{sha}",
        "log.archive.{sha}.checks",
    },
    "hub_meta.value": {
        "schema",
        "layout",
        "log.origin",
        "log.root",
        "log.expected",
        "log.root-introduction",
        "log.acceptance",
    },
    "smart_sessions.data": {
        "pending",
        "session",
        "member",
        "user",
        "oidc-pending",
        "jti",
        "cds-jti",
    },
    "alert_deliveries.body": {"mendari", "slack"},
    "decisions.record": {"off/full", "encrypt/full", "hash"},
    "hub_archives.data": {"manifest", "files"},
    "hub_idempotency.ids": {"empty", "single", "multiple"},
    "idempotency_keys.ids": {"empty", "single", "multiple"},
    "notes.sealed": {
        "off",
        "encrypt",
        "erased",
        "review.resolved",
        "feedback.recorded",
        "output.held",
        "action.proposed",
    },
    "store_datasets.data": {
        "upload/plain",
        "upload/sealed",
        "improvement/plain",
        "improvement/sealed",
    },
    "store_files.data": {"manifest", "data", "other"},
    "store_jobs.target": {"agent", "digest"},
    "store_jobs.dataset": {"id", "name", "legacy"},
    "store_pins.value": {"namespace", "registry", "log"},
    "store_upload_parts.data": {"archive", "dataset"},
    "written_items.body": {"off", "encrypt", "erased"},
}


def variant(rules: dict[Key, Rule], table: str, key: str) -> str:
    variants = rules[table, _DYNAMIC[table]].column.variants
    assert variants
    matched = []
    for name in variants:
        pattern = re.escape(name)
        for tag, part in (
            ("id", "[a-f0-9]{16}"),
            ("sha", "[a-f0-9]{64}"),
            ("uuid", "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
            ("day", "[0-9]{4}-[0-9]{2}-[0-9]{2}"),
        ):
            pattern = pattern.replace(re.escape("{" + tag + "}"), part)
        if re.fullmatch(pattern, key):
            matched.append(name)
    if len(matched) != 1:
        raise ValueError(f"unclassified or ambiguous key in {table}")
    return matched[0]


def _check_writes(book: Inventory, rules: dict[Key, Rule]) -> None:
    """A field a marker reached is a source of it, or a declared copy of one it had reached."""
    for witness, markers in book.writes.items():
        if not markers:
            raise ValueError(f"no marker in {witness}")
        for marker, seen in markers.items():
            written = set(seen.written)
            known = {".".join(key) for key in rules}
            if not {*seen.sources, *written} <= known or len(written) != len(seen.written):
                raise ValueError(f"unknown or repeated field in {witness} {marker}")
            reached = written.intersection(seen.sources)
            while (
                more := {
                    target
                    for field in reached
                    for target in rules[tuple(field.split("."))].copies  # type: ignore[index]
                    if target in written
                }
                - reached
            ):
                reached |= more
            if reached != written:
                raise ValueError(f"undeclared copy in {witness} {marker}")


def checked(data: dict[str, Any]) -> dict[Key, Rule]:
    """A table supplies shared ownership and policy. Never classify by a name heuristic."""
    book = Inventory.model_validate(data)
    if book.layouts != LAYOUTS:
        raise ValueError("unclassified layout")
    first = data_inventory.checked(data_inventory.read())
    reviewed = paths()
    check_paths(reviewed)
    rules: dict[Key, Rule] = {}
    witnesses: dict[str, set[str]] = defaultdict(set)
    used_media: set[str] = set()
    for table, entry in book.tables.items():
        if len(set(entry.stores)) != len(entry.stores) or not set(entry.stores) <= LAYOUTS.keys():
            raise ValueError(f"wrong stores for {table}")
        for writer in entry.writers:
            path = Path(writer)
            if (
                path.is_absolute()
                or ".." in path.parts
                or path.suffix != ".py"
                or not (TESTS.parent / "src/mendari" / path).is_file()
            ):
                raise ValueError(f"unknown writer for {table}")
        for name, column in entry.columns.items():
            key = table, name
            field = ".".join(key)
            if first.get(key) != column.check:
                raise ValueError(f"unclassified or changed check for {field}")
            if column.check == "content" and not (
                column.encoding and column.key and column.max_bytes and column.variants
            ):
                raise ValueError(f"missing content disposition for {field}")
            if field in EVENTS.values():
                anchors = column.variants or {}
                if anchors.keys() != reviewed[field].keys() or any(
                    ref not in {"@deployment", "@person"} and tuple(ref.split(".")) not in first
                    for ref in anchors.values()
                ):
                    raise ValueError(f"missing event ownership in {field}")
            elif column.check == "content" and set(column.variants or {}) != _VARIANTS.get(
                field, {"value"}
            ):
                raise ValueError(f"unclassified variants in {field}")
            retention = book.retention.get(column.lifetime or entry.lifetime)
            if retention is None:
                raise ValueError(f"unknown lifetime for {field}")
            copies = tuple(
                book.common_copies + (entry.copies if column.copies is None else column.copies)
            )
            if not entry.copies or column.copies == [] or len(copies) != len(set(copies)):
                raise ValueError(f"missing or repeated destinations for {field}")
            if not column.references.keys() <= set(copies):
                raise ValueError(f"reference without a destination for {field}")
            for target in copies:
                if target.startswith("@") and target[1:] in book.media:
                    used_media.add(target[1:])
                elif tuple(target.split(".")) not in first:
                    raise ValueError(f"unknown destination for {field}")
            if (
                len(set(column.proofs)) != len(column.proofs)
                or not set(column.proofs) <= book.observations.keys()
            ):
                raise ValueError(f"invalid evidence for {field}")
            for proof in column.proofs:
                witnesses[proof].add(field)
            rules[key] = Rule(
                entry,
                column,
                retention,
                copies,
                tuple(book.observations[p] for p in column.proofs),
                reviewed.get(field, {}),
            )
    if not set(reviewed) <= {".".join(k) for k, r in rules.items() if r.check == "content"}:
        raise ValueError("document without a content disposition")
    if used_media != book.media.keys():
        raise ValueError("unreferenced medium")
    if witnesses.keys() != book.observations.keys():
        raise ValueError("unreferenced proof")
    for name, observation in book.observations.items():
        if sorted(witnesses[name]) != sorted(observation.fields):
            raise ValueError(f"unsupported proof scope for {name}")
    _check_writes(book, rules)
    for store in LAYOUTS:
        stock = data_inventory.expected((store,))
        compare(rules, (store,), {(t, c): k for t, cols in stock.items() for c, k in cols})
    return rules
