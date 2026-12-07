# SPDX-License-Identifier: Apache-2.0
"""A decision's record in one statement (ADR-0033): what is made of it before the chain's lock
(`Prepared`), the read the lock carries (`opening_read`), and the rows its one statement writes
(`inserts`), every chained row in one list, in chain order.

Postgres runs the sibling statements of a data-modifying `WITH` in no order it promises, and
`verify` follows `seq`: so the chained rows are never split between two inserts, and the
`audit_events` insert is the last, the statement's main one (`Session.commit_with`)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from mendari.core.audit._schema import _APPEND_BATCH, HASH_EPOCH, PROTECTED, RETIRED
from mendari.core.audit._usage import USAGE_COLUMNS, USAGE_UPSERT
from mendari.core.db import Insert, head_read

# The columns of each table a decision's record writes, in the order its rows give them.
DECISION_COLUMNS = (
    "id",
    "created_at",
    "agent_id",
    "agent_version",
    "outcome",
    "recommendation",
    "priority",
    "confidence",
    "latency_ms",
    "cost_usd",
    "record",
    "review_status",
    "org",
    "refused",
    "provider_errors",
    "workflow_run_id",
    "after_ids",
    "agent_digest",
    "held_from",
)
NOTE_COLUMNS = ("id", "decision_id", "event", "org", "created_at", "sealed")
INPUT_COLUMNS = ("decision_id", "created_at", "ciphertext", "details")
SETTING_COLUMNS = ("name", "value")
EVENT_COLUMNS = ("decision_id", "event", "payload", "created_at", "prev_hash", "hash", "writer")

# A `settings` name as the opening read names it, inline: a mark's prefix and a key id
# (`phi.key_id`, hex), never a request's text.
_SETTING_NAME = re.compile(r"[a-z_]+:?[0-9a-f]*")


@dataclass(frozen=True)
class Prepared:
    """A decision's record, made before the chain's lock (`_Decisions._prepared`): everything
    that does not depend on the chain's head. Its id and its record's digest (the
    `record_sha256` its `decision.created` chains); its `decisions` row (`DECISION_COLUMNS`);
    its events, `(kind, body)` in the order they are chained, each body its payload made
    canonical (`_canonical`) and bound to its organization; its notes' rows (`NOTE_COLUMNS`),
    sealed where they are; its sealed input's row (`INPUT_COLUMNS`), if it keeps one; its
    usage ledger rows, each but its day (`_usage.usage_rows`); and which of the store's facts
    its write depends on: `plaintext`, an input kept in the clear under PHI mode `off` (the
    database's protection refuses it), and `sealing`, a value sealed under `encrypt` (the key's
    retirement refuses it)."""

    id: str
    digest: str
    decision: tuple[Any, ...]
    events: tuple[tuple[str, str], ...]
    notes: tuple[tuple[Any, ...], ...]
    sealed: tuple[Any, ...] | None
    usage: tuple[tuple[Any, ...], ...]
    plaintext: bool
    sealing: bool


@dataclass(frozen=True)
class Written:
    """What a record's write sent (`_Decisions._write`): its inserts, in order, the chained rows
    the last (the writer pin reads them, `tests/support/writer_pin.py`), and the input hash key
    whose epoch the write found marked or marked (None: none looked for), for the store to
    remember once committed."""

    inserts: tuple[Insert, ...]
    epoch: str | None


def literal(name: str) -> str:
    """A `settings` name as an SQL literal, for the opening read, which carries no parameters
    (it travels in `BEGIN`'s message). Only a mark's name, made of its prefix and a key id, is
    taken: anything else is a `ValueError`."""
    if not _SETTING_NAME.fullmatch(name):
        raise ValueError("the opening read names a mark of the store's own, never other text")
    return f"'{name}'"


def opening_read(kind: str, *, protected: bool, retired: str | None, epoch: str | None) -> str:
    """The read the record's lock carries (`Backend.session`'s `reads`, ADR-0033): the chain's
    head and the database's time (`head_read`), and each fact the write depends on, only where
    today's record reads it: the database's protection (`protected`: its mark's value, as
    `protected`), the retirement of the key whose id is `retired` (`retired`), and the epoch of
    the input hash key whose id is `epoch` (`epoch_marked`)."""
    columns, source = head_read(kind, "audit_events")
    facts = [columns]
    if protected:
        facts.append(f"(SELECT value FROM settings WHERE name = {literal(PROTECTED)}) AS protected")
    if retired is not None:
        facts.append(
            f"EXISTS (SELECT 1 FROM settings WHERE name = {literal(RETIRED + retired)}) AS retired"
        )
    if epoch is not None:
        facts.append(
            f"EXISTS (SELECT 1 FROM settings WHERE name = {literal(HASH_EPOCH + epoch)}) "
            "AS epoch_marked"
        )
    return f"SELECT {', '.join(facts)} {source}"


def inserts(
    prepared: Sequence[Prepared],
    chained: Sequence[tuple[str, str, str, str, str, str]],
    *,
    day: str,
    settings: Sequence[tuple[str, str]],
    writer: int,
) -> tuple[Insert, ...]:
    """The rows a write of `prepared` inserts, by table: `settings` (the epoch's mark, a plain
    insert: under the lock nothing else writes it, so a conflict is an error that rolls the
    record back), the decisions, their notes, their sealed inputs, their usage on `day` (summed
    by its key and in its key's order, so no ledger row is changed twice in one statement and
    their rows are locked in one order), and last every chained row (`chained`, as `_linked`
    gives them) in one list, in chain order, each naming `writer`."""
    if not chained or len(chained) > _APPEND_BATCH:
        raise ValueError(f"a record chains 1 to {_APPEND_BATCH} events in one statement")
    written: list[Insert] = []
    if settings:
        written.append(Insert("settings", SETTING_COLUMNS, tuple(settings)))
    written.append(Insert("decisions", DECISION_COLUMNS, tuple(p.decision for p in prepared)))
    notes = tuple(row for p in prepared for row in p.notes)
    if notes:
        written.append(Insert("notes", NOTE_COLUMNS, notes))
    sealed = tuple(p.sealed for p in prepared if p.sealed is not None)
    if sealed:
        written.append(Insert("decision_inputs", INPUT_COLUMNS, sealed))
    usage = _summed(row for p in prepared for row in p.usage)
    if usage:
        rows = tuple((day, *row) for row in usage)
        written.append(Insert("usage_ledger", USAGE_COLUMNS, rows, then=USAGE_UPSERT))
    written.append(Insert("audit_events", EVENT_COLUMNS, tuple((*row, writer) for row in chained)))
    return tuple(written)


def _summed(rows: Iterable[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """Usage ledger rows (each but its day: organization, provider type, purpose, then its
    counts and cost) summed by their key, in the key's order."""
    by_key: dict[tuple[Any, ...], list[Any]] = {}
    for org, provider_type, purpose, *counts in rows:
        kept = by_key.setdefault((org, provider_type, purpose), [0] * len(counts))
        for n, count in enumerate(counts):
            kept[n] += count
    return [(*key, *by_key[key]) for key in sorted(by_key)]
