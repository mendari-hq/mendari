# SPDX-License-Identifier: Apache-2.0
"""A store whose decisions carry replay members, made by hand (ADR-0040): the two store-only keys
put into each stored record past the store, its digest chained again and the whole chain linked
again, so that every check of the chain holds. No release writes such a record yet."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from typing import Any

from mendari.core import replay_wire
from mendari.core.audit._chain import _chain_hash
from mendari.core.audit._schema import GENESIS
from mendari.core.canonical import canonical
from tests.support.released import execute, postgres


def query(target: str, sql: str) -> list[tuple[Any, ...]]:
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            return [tuple(row) for row in connection.execute(sql).fetchall()]
    with closing(sqlite3.connect(target)) as connection:
        return [tuple(row) for row in connection.execute(sql).fetchall()]


def created(decision: str) -> str:
    """The place of a decision's creation event, as a subquery."""
    return (
        f"(SELECT seq FROM audit_events WHERE decision_id = '{decision}' "
        "AND event = 'decision.created')"
    )


def seq(target: str, decision: str) -> int:
    return int(query(target, f"SELECT {created(decision)}")[0][0])


def text(value: str) -> str:
    """A value as an SQL literal."""
    return "'" + value.replace("'", "''") + "'"


def payload(target: str, decision: str) -> dict[str, Any]:
    found = query(target, f"SELECT payload FROM audit_events WHERE seq = {created(decision)}")
    kept: dict[str, Any] = json.loads(found[0][0])
    return kept


def record_text(target: str, decision: str) -> str:
    return str(query(target, f"SELECT record FROM decisions WHERE id = '{decision}'")[0][0])


def rechain(target: str, *, payloads: Mapping[int, dict[str, Any]]) -> dict[str, str]:
    """Give the events at these places these payloads, and link the whole chain again: a
    synthetic store whose chain holds, with rows this release cannot write. Each event's old
    hash, with its new one."""
    prev, statements, moved = GENESIS, [], {}
    for place, decision, event, body, created_at, old in query(
        target,
        "SELECT seq, decision_id, event, payload, created_at, hash FROM audit_events ORDER BY seq",
    ):
        if place in payloads:
            body = canonical(payloads[place])
        link = _chain_hash(prev, decision, event, body, created_at)
        statements.append(
            f"UPDATE audit_events SET payload = {text(body)}, prev_hash = '{prev}', "
            f"hash = '{link}' WHERE seq = {place}"
        )
        prev = moved[old] = link
    execute(target, *statements)
    return moved


def keep(target: str, records: Mapping[str, str]) -> dict[str, str]:
    """Keep these texts as these decisions' records, each with its own digest chained. Each hash
    or digest that moved, with what it is now."""
    payloads, moved = {}, {}
    for decision, kept in records.items():
        execute(target, f"UPDATE decisions SET record = {text(kept)} WHERE id = '{decision}'")
        held = payload(target, decision)
        digest = hashlib.sha256(kept.encode()).hexdigest()
        moved[held["record_sha256"]] = digest
        payloads[seq(target, decision)] = {**held, "record_sha256": digest}
    return {**moved, **rechain(target, payloads=payloads)}


def tagged(target: str, decisions: Sequence[str], member: Mapping[str, Any]) -> dict[str, str]:
    """Put the two store-only keys into these decisions' records (`keep`)."""
    return keep(
        target,
        {
            decision: canonical(
                {
                    **json.loads(record_text(target, decision)),
                    "record_format": replay_wire.RECORD,
                    "policy_replay": dict(member),
                }
            )
            for decision in decisions
        },
    )
