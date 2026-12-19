# SPDX-License-Identifier: Apache-2.0
"""A store's rows written at `mendari-engine/6`, held to a reference a `/5` writer wrote
(`tests/test_audit_store_rows.py`, `tests/test_store_rows.py`): every byte the same, but for what
`/6` changes, which each row must show exactly (ADR-0040, `notes/plans/e6-engine-6.md`, section 2):

- every chained row names writer 6, where the reference's names 5;
- a decision's record holds two keys more, `policy_replay` (a member, or a closed omission) and
  `record_format`; without them it is the reference's record, byte for byte;
- so the chain's `record_sha256` of that record is another, and the reference's is the digest of
  the record less the two keys; and so is every event's `hash` and `prev_hash` from the first such
  event on. Each is checked twice: the rows `/6` wrote chain, in `seq` order from GENESIS, by
  `_chain_hash` over what they hold, and the same chain over the settled rows is the reference's,
  hash for hash;
- the engine's mark.

Nothing else may differ."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from mendari.core.audit._base import _canonical
from mendari.core.audit._chain import _chain_hash
from mendari.core.audit._schema import GENESIS

RECORD_FORMAT = "mendari.decision-record/2"
MEMBER_FORMAT = "mendari.policy-replay/1"
MARKS = {"mendari-engine/5": "mendari-engine/6"}


def _record(text: str) -> str:
    """A `/6` record less its two keys, as the `/5` writer would have kept it."""
    record = json.loads(text)
    assert record.pop("record_format") == RECORD_FORMAT
    member = record.pop("policy_replay")
    assert isinstance(member, dict) and member["format"] == MEMBER_FORMAT
    return _canonical(record)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _rows(rows: list[str]) -> list[dict[str, Any]]:
    return [json.loads(row) for row in rows]


def records(rows: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    """Each decision's record as `/6` keeps it, and as `/5` would have, by its id."""
    return {
        row["id"]: (row["record"], _record(row["record"]))
        for row in rows
        if row.get("record") is not None
    }


def settle(table: str, found: dict[str, Any], kept: dict[str, tuple[str, str]]) -> None:
    """`found`, a row of `table` as the database holds it, as the `/5` writer wrote it, each
    difference checked on the way, but for an event's `hash` and `prev_hash` (`settle_table`)."""
    if "writer" in found:
        assert found["writer"] == 6, (table, found)
        found["writer"] = 5
    if table == "decisions" and found.get("record") is not None:
        found["record"] = _record(found["record"])
    if table == "settings" and found.get("value") in MARKS.values():
        found["value"] = next(old for old, new in MARKS.items() if new == found["value"])
    if table == "audit_events":
        payload = found.get("payload")
        if isinstance(payload, str) and payload.startswith("{"):
            body = json.loads(payload)
            if "record_sha256" in body and found["decision_id"] in kept:
                now, before = kept[found["decision_id"]]
                assert body["record_sha256"] == _digest(now), found
                body["record_sha256"] = _digest(before)
                found["payload"] = _canonical(body)


def _link(row: dict[str, Any], prev: str) -> str:
    return _chain_hash(prev, row["decision_id"], row["event"], row["payload"], row["created_at"])


def settle_table(table: str, rows: list[dict[str, Any]], kept: dict[str, tuple[str, str]]) -> None:
    """Every row of `table` settled (`settle`). The events, in `seq` order, must chain from
    GENESIS over what `/6` wrote, and are given the hashes the same chain gives over what they
    settle to: the `/5` writer's, which the reference must hold."""
    if table != "audit_events":
        for row in rows:
            settle(table, row, kept)
        return
    now = before = GENESIS
    for row in sorted(rows, key=lambda event: event["seq"]):
        assert (row["prev_hash"], row["hash"]) == (now, _link(row, now)), row
        now = row["hash"]
        settle(table, row, kept)
        row["prev_hash"], row["hash"] = before, _link(row, before)
        before = row["hash"]


def compare(found: dict[str, list[str]], expected: dict[str, list[str]]) -> None:
    """Hold `found`, written at `/6`, to `expected`, written at `/5`, table for table: each a
    table's rows, every row its canonical JSON."""
    assert sorted(found) == sorted(expected)
    kept = records(_rows(found.get("decisions", [])))
    for table in expected:
        now, before = _rows(found[table]), _rows(expected[table])
        settle_table(table, now, kept)
        # The reference's order is its rows' text, which a changed hash may change.
        assert sorted(map(_key, now)) == sorted(map(_key, before)), table


def _key(row: dict[str, Any]) -> str:
    return json.dumps(row, sort_keys=True)
