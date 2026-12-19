# SPDX-License-Identifier: Apache-2.0
"""Read-only canary checks for small synthetic fixtures, never an erasure certificate."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from mendari.core import actions, session_seal
from mendari.core.audit._schema import SEALED_KINDS
from mendari.core.phi import PhiPolicy
from mendari.errors import MendariError
from mendari.evals.ledger import Ledger
from mendari.evals.written import WrittenLedger
from mendari.hub import archive
from tests.support import data_lifetime as lifetime
from tests.support import writer_pin
from tests.support.data_lifetime_text import check_shape, literal

# A bound for these tiny witnesses, not a product size limit. Fail rather than skip a cell.
_CELL = 2 * 1024 * 1024


def _json_lines(text: str) -> list[Any]:
    # Match the dataset loader's LF delimiter. splitlines() can cut a JSON string
    # in half at a valid U+2028, U+2029 or U+0085 inside authored text.
    rows = [lifetime.parse(line) for line in text.split("\n") if line.strip()]
    if not rows or any(not isinstance(row, dict) for row in rows):
        raise ValueError("missing or invalid JSON Lines")
    return rows


def _decoded(text: str) -> Any:
    if not text.lstrip().startswith(("{", "[")):
        return text
    try:
        return lifetime.parse(text)
    except ValueError:
        return _json_lines(text)


def _archive(data: bytes) -> dict[str, Any]:
    # Read names, manifest and signature too. No extraction to the filesystem.
    # This tests disposition, not signature verification. Use the bounded archive reader.
    members = archive._read(data)
    if (
        not {archive.MANIFEST, archive.SIGNATURE} <= members.keys()
        or sum(len(value) for value in members.values()) > _CELL
    ):
        raise ValueError
    return {name: _decoded(value.decode()) for name, value in members.items()}


def uploads(
    parents: Iterable[Mapping[str, Any]], children: Iterable[Mapping[str, Any]]
) -> Iterable[Any]:
    """Each upload assembled from its parts: a compressed member, or even one UTF-8 character,
    may span several."""
    parts: dict[str, list[tuple[int, bytes]]] = defaultdict(list)
    for part in children:
        parts[part["upload_id"]].append((part["n"], part["data"]))
    for parent in parents:
        size, digest = parent["size"], parent["sha256"]
        ordered = sorted(parts.pop(parent["id"], []))
        if (
            not ordered
            or size > _CELL
            or [index for index, _ in ordered] != list(range(len(ordered)))
            or sum(len(data) for _, data in ordered) != size
        ):
            raise ValueError("incomplete upload")
        body = b"".join(data for _, data in ordered)
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("unreadable upload")
        try:
            yield _archive(body) if body.startswith(b"\x1f\x8b") else _json_lines(body.decode())
        except (MendariError, ValueError, RecursionError):
            raise ValueError("unreadable upload") from None
    if parts:
        raise ValueError("incomplete upload without a parent")


def _strings(value: Any, depth: int = 0) -> Iterable[str]:
    """Include data keys, escaped Unicode and nested members, also in opened opaque bodies."""
    if depth > 48:
        raise ValueError("fixture nesting limit")
    if isinstance(value, str):
        yield unicodedata.normalize("NFC", value)
    elif isinstance(value, dict):
        # Bare "data" is also an ordinary application key. An inline attachment
        # without its type, however, must not pass as an opaque base64 string.
        attachment = value.get("attachment")
        if (
            isinstance(attachment, dict)
            and "data" in attachment
            and "contentType" not in attachment
        ):
            raise ValueError("missing fixture attachment type")
        if "contentType" in value and "data" in value:
            if value["contentType"] not in ("text/plain", "application/json"):
                raise ValueError("unsupported fixture attachment type")
            text = base64.b64decode(value["data"], validate=True).decode()
            yield from _strings(
                lifetime.parse(text) if value["contentType"] == "application/json" else text,
                depth + 1,
            )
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
                if isinstance(value, str) and not literal(field):
                    value = _decoded(value)
                found = {
                    name
                    for text in _strings(value)
                    for name, mark in needles.items()
                    if mark in text
                }
            except (TypeError, ValueError, RecursionError):
                raise ValueError(f"unreadable content in {field}") from None
            for name in found:
                hits[name].append(field)
    return {name: sorted(fields) for name, fields in hits.items()}


def _valid_salt(value: Any) -> bool:
    return isinstance(value, str) and len(base64.b64decode(value, validate=True)) == 32


def _open(
    field: str, row: Mapping[str, Any], phi: PhiPolicy, value: Any, secrets: Mapping[str, str]
) -> Any:
    """Use stored format indicators, never infer absence from the current deployment mode."""
    if field == "smart_sessions.data" and row["kind"] in SEALED_KINDS:
        key = row["key_sha256"]
        return json.dumps(
            session_seal.unseal(
                lifetime.parse(value), secret=secrets[key], kind=row["kind"], row_key=key
            )
        )
    if field == "decision_inputs.ciphertext":
        return phi.decrypt(row["decision_id"], value)
    if field == "decision_inputs.details":
        return phi.open_details(row["decision_id"], value)
    if field == "notes.sealed":
        if not isinstance(value, str):
            raise ValueError
        note = (
            lifetime.parse(value)
            if value.startswith("{")
            else phi.open_note(row["id"], row["decision_id"], value)
        )
        if (
            not isinstance(note, dict)
            or set(note) != {"text", "salt"}
            or not isinstance(note["text"], str)
            or not _valid_salt(note["salt"])
        ):
            raise ValueError
        # Both proposal writers serialize the name and arguments inside the note's
        # text. Open this second JSON layer before searching for Unicode or attachments.
        if row["event"] == actions.PROPOSED:
            proposal = lifetime.parse(note["text"])
            if (
                not isinstance(proposal, dict)
                or set(proposal) != {"name", "arguments"}
                or actions.shape_problem(proposal["name"], proposal["arguments"]) is not None
            ):
                raise ValueError
            return {**note, "text": proposal}
        if row["event"] not in {"review.resolved", "feedback.recorded", "output.held"}:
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
            if (
                not isinstance(body, dict)
                or set(body) != {"written", "context"}
                or not isinstance(body["written"], str)
                or not isinstance(body["context"], dict)
            ):
                raise ValueError
            return body
        if row["state"] == "erased":  # its body went with a source's input: nothing is left
            if (value, row["sealed"], row["size"], row["kind"]) != ("", 0, 0, "improvement"):
                raise ValueError
            return []
        text = phi.open("dataset", value, row["id"])[0] if row["sealed"] else value
        if not isinstance(text, str) or hashlib.sha256(text.encode()).hexdigest() != row["sha256"]:
            raise ValueError
        cases = _json_lines(text)
        if row["kind"] not in {"improvement", "upload"} or len(cases) != row["cases"]:
            raise ValueError
        return cases
    if field in {"eval_reports.ledger", "written_rounds.ledger"}:
        if not isinstance(value, str):
            raise ValueError
        # A syntactically valid prefix can be missing the very cases we are seeking.
        reader = WrittenLedger if field == "written_rounds.ledger" else Ledger
        reader.loads(value.encode())
        return _json_lines(value)
    if field == "store_files.data" and (
        len(value) != row["size"] or hashlib.sha256(value).hexdigest() != row["sha256"]
    ):
        raise ValueError
    if field == "hub_archives.data":
        if hashlib.sha256(value).hexdigest() != row["archive_sha256"]:
            raise ValueError
        return _archive(value)
    return value


def _check_erasure(table: str, row: Mapping[str, Any]) -> None:
    """Check nullable bodies before skipping SQL NULL. Verification checks the chain separately."""
    column = "sealed" if table == "notes" else "body"
    stamps = ("erased_at", "erased_by") if table == "notes" else ("erased_at",)
    if row[column] is None:
        consistent = all(isinstance(row[key], str) and row[key].strip() for key in stamps)
    else:
        consistent = all(row[key] is None for key in stamps)
    if not consistent:
        raise ValueError(f"unreadable erasure state in {table}.{column}")


def check_document(rule: lifetime.Rule, field: str, variant: str, document: Any) -> None:
    """Use the pin's path notation on actual values. This is an allowlist, not a schema."""
    if field == "written_assignments.grades" and (
        not isinstance(document, dict)
        or set(document) != {"salt", "values"}
        or not _valid_salt(document["salt"])
        or not isinstance(document["values"], dict)
        or not document["values"]
        or not all(isinstance(level, str) and level for level in document["values"].values())
    ):
        raise ValueError("invalid grade")
    if field in lifetime.EVENTS.values():
        keys = writer_pin.keys_of(document)
    else:
        keys = writer_pin.document_keys(field, document)
    if variant not in rule.paths or not keys <= set(rule.paths[variant]):
        raise ValueError(f"unclassified event or nested path in {field}")


def opened(
    rules: Mapping[lifetime.Key, lifetime.Rule],
    table: str,
    column: str,
    row: Mapping[str, Any],
    phi: PhiPolicy,
    secrets: Mapping[str, str],
) -> Any:
    """One non-null cell as its reader sees it, checked against its rule. `row` holds the
    columns that say how the cell is stored."""
    field = f"{table}.{column}"
    rule = rules.get((table, column))
    if rule is None:
        raise ValueError(f"unclassified column {field}")
    value = row[column]
    try:
        if isinstance(value, str | bytes) and len(value) > _CELL:
            raise ValueError
        if rule.check == "number" and not isinstance(value, int | float):
            raise ValueError
        found = _open(field, row, phi, value, secrets)
        if rule.encoding == "JSON":
            found = lifetime.parse(found)
        if rule.paths:
            kind = row["event"] if field in lifetime.EVENTS.values() else "document"
            check_document(rule, field, kind, found)
    except (ValueError, TypeError, KeyError, RecursionError, MendariError, session_seal.SealError):
        raise ValueError(f"unreadable or unclassified content in {field}") from None
    return found


def check_key(
    rules: dict[lifetime.Key, lifetime.Rule],
    table: str,
    row: Mapping[str, Any],
    secrets: Mapping[str, str],
) -> None:
    """A row whose kind or name says what its value is: a known one, and one that opens here."""
    case = lifetime.variant(rules, table, row[_TAGS[table]])
    if case in ("log.archive.{sha}.{sha}", "log.archive.{sha}.checks") or (
        case in SEALED_KINDS and table == "smart_sessions" and row["key_sha256"] not in secrets
    ):
        raise ValueError(f"unreadable fixture envelope in {table}")


_TAGS = {"settings": "name", "hub_meta": "key", "smart_sessions": "kind"}


def inspect_store(
    target: str | Path,
    phi: PhiPolicy,
    markers: Mapping[str, str],
    *,
    secrets: Mapping[str, str] | None = None,
) -> dict[str, list[str]]:
    """Inspect every non-null logical cell, including surviving seals, without a service read.

    `secrets` gives the cookie that opens a sealed session row, by the row's `key_sha256`. A
    sealed row without one stops the inspection: it is never reported as clear."""
    rules = lifetime.checked(lifetime.read())
    secrets = secrets or {}
    cells: dict[str, list[Any]] = defaultdict(list)
    with lifetime.reading(target) as reader:
        catalog = lifetime.fields(reader)
        stores = tuple(
            s
            for s, t in (("engine", "settings"), ("registry", "hub_meta"))
            if (t, "value") in catalog
        )
        lifetime.compare(rules, stores, catalog)
        if "engine" in stores:
            cells["store_upload_parts.data"].extend(
                uploads(
                    reader.rows("SELECT id, size, sha256 FROM store_uploads"),
                    reader.rows("SELECT upload_id, n, data FROM store_upload_parts"),
                )
            )
        for table in sorted({t for t, _ in catalog}):
            # Table names already matched the closed inventory and pin above.
            for row in reader.rows(f'SELECT * FROM "{table}"'):
                if table in {"notes", "written_items"}:
                    _check_erasure(table, row)
                if table == "written_assignments" and (
                    (row["grades"] is None) != (row["graded_at"] is None)
                    or (row["grades"] is not None and row["ended_at"] is None)
                ):
                    raise ValueError("unreadable submission in written_assignments.grades")
                if table in _TAGS:
                    check_key(rules, table, row, secrets)
                for column, value in row.items():
                    # An upload's parts are inspected above as one body, once per upload.
                    if value is None or (table, column) == ("store_upload_parts", "data"):
                        continue
                    check_shape(table, column, value)
                    cells[f"{table}.{column}"].append(
                        opened(rules, table, column, row, phi, secrets)
                    )
    return locations(cells, markers)
