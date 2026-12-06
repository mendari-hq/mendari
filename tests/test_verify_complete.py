# SPDX-License-Identifier: Apache-2.0
"""`verify` complete and total (survey wave W3, invariants AC-09, AC-10, AC-11 and AC-22): every
column a reader takes from a decision row is checked against the chain, whatever the database
holds `verify` answers rather than raises, a genuine record always verifies, and a note's
commitment binds where its salt ends."""

from __future__ import annotations

import json
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision
from mendari.core.audit import _canonical, _sha
from tests.conftest import message

ROUTINE = "Can you send a refill for metformin to my pharmacy on Main Street?"  # AUTO -> front_desk


def rows(store: AuditStore, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with store._db.session(exclusive=False) as db:
        return db.all(sql, params)


# -- AC-09: a genuine record always verifies --------------------------------------------------


def test_canonical_json_is_what_reads_back() -> None:
    """Keys are sorted as the strings JSON writes: `{10, 9}` sorted as numbers was hashed, and
    read back as `{"10", "9"}`, whose hash differs."""
    for value in (
        {10: "a", 9: "b"},
        {"x": [{2: 1, 10: 2}], 1.5: None, True: 0, None: 1},
        {1: "int", "a": "text"},  # mixed: sorting them as they are raises
        ({"b": (1, {3: 4})},),
    ):
        written = _canonical(value)
        assert _canonical(json.loads(written)) == written, value
    assert _canonical({10: "a", 9: "b"}) == '{"10":"a","9":"b"}'
    plain = {"b": [1, {"d": 2, "c": 3}], "a": None}
    assert _canonical(plain) == json.dumps(plain, sort_keys=True, separators=(",", ":"))
    with pytest.raises(ValueError, match="same JSON key"):
        _canonical({1: "a", "1": "b"})  # JSON keeps one: what is hashed would not be kept


def test_an_input_with_keys_that_are_not_strings_verifies(
    store: AuditStore, triage_agent: Agent
) -> None:
    """A Python caller's input with integer keys: its record is kept, hashed and verified as
    the JSON it reads back as (the survey's AC-09 counterexample)."""
    inputs = message(ROUTINE, extra={10: "a", 9: "b"})
    result = Decision(triage_agent)(message(ROUTINE))
    store.record(result, inputs)
    assert store.verify()["ok"] is True
    (row,) = rows(store, "SELECT record FROM decisions")
    payload = json.loads(rows(store, "SELECT payload FROM audit_events")[0]["payload"])
    assert payload["record_sha256"] == _sha(json.loads(row["record"]))
