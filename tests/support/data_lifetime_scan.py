# SPDX-License-Identifier: Apache-2.0
"""Read-only canary checks for small synthetic SQLite fixtures, never an erasure certificate."""

from __future__ import annotations

import base64
import math
import sqlite3
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from mendari.core.phi import PhiPolicy
from mendari.errors import MendariError
from tests.support import data_lifetime as lifetime
from tests.support import writer_pin

# A bound for these tiny witnesses, not a product size limit. Fail rather than skip a cell.
_CELL = 2 * 1024 * 1024


def _json_lines(text: str) -> list[Any]:
    rows = [lifetime.parse(line) for line in text.splitlines()]
    if not rows or any(not isinstance(row, dict) for row in rows):
        raise ValueError("missing or invalid JSON Lines")
    return rows


def _strings(value: Any, depth: int = 0) -> Iterable[str]:
    """Include data keys, escaped Unicode and nested members, also in opened opaque bodies."""
    if depth > 48:
        raise ValueError("fixture nesting limit")
    if isinstance(value, str):
        yield unicodedata.normalize("NFC", value)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key, depth + 1)
            yield from _strings(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("nonfinite value")
    elif value is not None and not isinstance(value, int | float):
        raise ValueError("unsupported fixture value")


def locations(
    cells: Mapping[str, Iterable[Any]], markers: Mapping[str, str]
) -> dict[str, list[str]]:
    """Count matching cells, not distinct columns. Diagnostics contain aliases and locations."""
    needles = {name: unicodedata.normalize("NFC", value) for name, value in markers.items()}
    if not needles or not all(needles.values()) or len(set(needles.values())) != len(needles):
        raise ValueError("markers must be nonempty and distinct")
    hits: dict[str, list[str]] = defaultdict(list)
    for field, values in cells.items():
        for value in values:
            try:
                if isinstance(value, str | bytes) and len(value) > _CELL:
                    raise ValueError
                # Binary files are searched literally too. Textual JSON Lines may escape a
                # marker or put it under a key that the writer pin treats as opaque.
                if isinstance(value, bytes):
                    value = value.decode("utf-8", errors="surrogateescape")
                if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
                    try:
                        value = lifetime.parse(value)
                    except ValueError:
                        value = _json_lines(value)
                found = {
                    name
                    for text in _strings(value)
                    for name, mark in needles.items()
                    if mark in text
                }
            except (ValueError, RecursionError):
                raise ValueError(f"unreadable content in {field}") from None
            for name in found:
                hits[name].append(field)
    return {name: sorted(fields) for name, fields in hits.items()}


def _open(field: str, row: sqlite3.Row, phi: PhiPolicy, value: Any) -> Any:
    """Use stored format indicators, never infer absence from the current deployment mode."""
    if field == "decision_inputs.ciphertext":
        return phi.decrypt(row["decision_id"], value)
    if field == "decision_inputs.details":
        return phi.open_details(row["decision_id"], value)
    if field == "notes.sealed":
        note = (
            lifetime.parse(value)
            if value.startswith("{")
            else phi.open_note(row["id"], row["decision_id"], value)
        )
        if (
            set(note) != {"text", "salt"}
            or len(base64.b64decode(note["salt"], validate=True)) != 32
        ):
            raise ValueError
        return note
    if field == "agent_connections.token":
        return phi.open("connection", value, row["id"], row["org"], row["agent_id"])[0]
    if field in {"written_items.body", "store_datasets.data"}:
        if row["sealed"] not in (0, 1):
            raise ValueError
        if field == "written_items.body":
            body = (
                phi.open("written", value, row["id"])[0] if row["sealed"] else lifetime.parse(value)
            )
            if set(body) != {"written", "context"}:
                raise ValueError
            return body
        text = phi.open("dataset", value, row["id"])[0] if row["sealed"] else value
        cases = _json_lines(text)
        if row["kind"] not in {"improvement", "upload"} or len(cases) != row["cases"]:
            raise ValueError
        return cases
    if field in {"eval_reports.ledger", "written_rounds.ledger"}:
        return _json_lines(value)
    if field in {"hub_archives.data", "store_upload_parts.data"}:
        # Partial uploads and compressed archives need their own assembly and decoding.
        raise ValueError
    return value


def inspect_store(path: Path, phi: PhiPolicy, markers: Mapping[str, str]) -> dict[str, list[str]]:
    """Inspect every non-null logical cell, including surviving seals, without a service read."""
    rules = lifetime.checked(lifetime.read())
    paths = lifetime.paths()
    lifetime.check_paths(paths)
    catalog = lifetime.catalog(path)
    stores = tuple(
        s for s, t in (("engine", "settings"), ("registry", "hub_meta")) if (t, "value") in catalog
    )
    lifetime.compare(rules, stores, catalog)
    cells: dict[str, list[Any]] = defaultdict(list)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        for table in sorted({t for t, _ in catalog}):
            # Table names already matched the closed inventory and pin above.
            for row in db.execute(f'SELECT * FROM "{table}"'):
                if table in {"settings", "hub_meta", "smart_sessions"}:
                    tag = {"settings": "name", "hub_meta": "key", "smart_sessions": "kind"}[table]
                    case = lifetime.variant(rules, table, row[tag])
                    if case in {"pending", "member", "session", "log.archive.{sha}.{sha}"}:
                        raise ValueError(f"unreadable fixture envelope in {table}")
                for column, value in dict(row).items():
                    if value is None:
                        continue
                    field = f"{table}.{column}"
                    rule = rules[table, column]
                    try:
                        if isinstance(value, str | bytes) and len(value) > _CELL:
                            raise ValueError
                        if rule.check == "number" and not isinstance(value, int | float):
                            raise ValueError
                        opened = _open(field, row, phi, value)
                        if field in paths:
                            document = lifetime.parse(opened)
                            if field in lifetime.EVENTS.values():
                                variant = row["event"]
                                keys = writer_pin.keys_of(document)
                            else:
                                variant = "document"
                                keys = writer_pin.document_keys(field, document)
                            if variant not in paths[field] or not keys <= set(
                                paths[field][variant]
                            ):
                                raise ValueError
                            opened = document
                    except (ValueError, TypeError, RecursionError, MendariError):
                        raise ValueError(f"unreadable or unclassified content in {field}") from None
                    cells[field].append(opened)
    return locations(cells, markers)
