# SPDX-License-Identifier: Apache-2.0
"""Hostile input into the recovery journal's verifier (`core/recovery/journal.py`): what is
trusted, a cut, a lane, a generation still open, and the same once the right key signed them, so
that what is behind the signature is reached too. Each is refused with a code of the page, or
verifies (`tests/support/parser_cases.py` `fuzz`)."""

from __future__ import annotations

import io
import json
from typing import Any

from hypothesis import strategies as st
from scripts import journal_vectors as writer
from scripts.journal_vectors import EMERGENCY, HOLD, ORDINARY, Journal

from mendari.core.recovery import journal as rj
from tests.support.parser_cases import (
    JSON_BYTES_FORMS,
    JSON_FORMS,
    encoded,
    fuzz,
    json_bytes,
    json_values,
    shaped,
)

MADE = writer.two_keys().seal()
GIVEN = {name: (text or "").encode() for name, text in MADE.given().items()}
BATCH = json.loads(MADE.lanes[ORDINARY].lines[0])
CUT = json.loads(GIVEN["cut"])


def verify(**members: bytes) -> rj.Verified:
    held = {**GIVEN, **members}
    lanes = {lane: io.BytesIO(held[lane]) for lane in rj.LANES}
    return rj.verify(held["cut"], lanes, held["trusted"])


def near(text: bytes) -> st.SearchStrategy[bytes]:
    """Near-valid bytes: cut, grown, or with one byte another."""
    places = st.integers(0, len(text) - 1)
    return (
        places.map(lambda at: text[:at])
        | st.binary(max_size=9).map(lambda more: text + more)
        | st.tuples(places, st.integers(0, 255)).map(
            lambda t: text[: t[0]] + bytes([t[1]]) + text[t[0] + 1 :]
        )
    )


def document(text: bytes) -> st.SearchStrategy[bytes]:
    return json_bytes | shaped(json.loads(text)).map(encoded) | near(text)


def unchanged_or_refused(name: str, value: bytes) -> None:
    """Only the file itself verifies. What the custodian said is not signed, and may say less."""
    verify(**{name: value})
    assert value == GIVEN[name]


@fuzz(document(GIVEN["trusted"]), rj.JournalRefused, examples=JSON_BYTES_FORMS)
def test_trusted(value: bytes) -> None:
    assert isinstance(rj.read_trusted(value), rj.Trusted)
    verify(trusted=value)


@fuzz(document(GIVEN["cut"]), rj.JournalRefused, examples=(GIVEN["cut"], *JSON_BYTES_FORMS))
def test_cut(value: bytes) -> None:
    unchanged_or_refused("cut", value)


@fuzz(
    near(GIVEN[ORDINARY]) | document(encoded(BATCH)).map(lambda data: data + b"\n"),
    rj.JournalRefused,
    examples=(GIVEN[ORDINARY], b"", b"\n", *(form + b"\n" for form in JSON_BYTES_FORMS)),
)
def test_lane(value: bytes) -> None:
    unchanged_or_refused(ORDINARY, value)


OPEN = Journal().batch(EMERGENCY, HOLD)
OPEN.batch(ORDINARY, writer.start_entry(), writer.A, writer.committed(writer.A))
OPENED = OPEN.lanes[ORDINARY].text.encode()


@fuzz(near(OPENED) | document(OPENED[:-1]).map(lambda data: data + b"\n"), rj.JournalRefused,
      examples=(OPENED, b"", b"\n"))  # fmt: skip
def test_open_generation(value: bytes) -> None:
    lanes = {EMERGENCY: OPEN.lanes[EMERGENCY].text.encode(), ORDINARY: value}
    rj.follow({name: io.BytesIO(text) for name, text in lanes.items()}, OPEN.trusted().encode())
    assert value == OPENED


LINES = OPENED.splitlines(keepends=True)


@fuzz(near(LINES[0]) | document(LINES[0][:-1]).map(lambda data: data + b"\n"), rj.JournalRefused,
      examples=(LINES[0], b"", b"\n"))  # fmt: skip
def test_batch_sent_to_a_custodian(value: bytes) -> None:
    taken = rj.check_batch(value, rj.read_trusted(OPEN.trusted().encode()))
    assert value == LINES[0] and taken.lane == ORDINARY


def signed_lane(statement: Any) -> bytes:
    signatures = writer.FIRST.sign(statement, rj.JOURNAL)
    return encoded({"statement": statement, "signatures": signatures}) + b"\n"


@fuzz(shaped(BATCH["statement"]), rj.JournalRefused, examples=JSON_FORMS)
def test_signed_batch(statement: Any) -> None:
    verify(ordinary=signed_lane(statement))
    raise AssertionError("a lane with no seal verified")


@fuzz(shaped(CUT["statement"]), rj.JournalRefused, examples=JSON_FORMS)
def test_signed_cut(statement: Any) -> None:
    signatures = writer.ROTATED.sign(statement, rj.CUT)
    verify(cut=encoded({"statement": statement, "signatures": signatures}))
    assert statement == CUT["statement"]


ENTRIES = [
    writer.A,
    writer.committed(writer.A),
    writer.seal(ORDINARY),
    writer.aborted(writer.A),
    writer.start_entry(),
    writer.acknowledged(),
]
entry_like = (
    st.sampled_from(ENTRIES).flatmap(shaped)
    | st.sampled_from(ENTRIES).flatmap(
        lambda entry: shaped(entry["payload"]).map(lambda payload: {**entry, "payload": payload})
    )
    | json_values
)


@fuzz(st.lists(entry_like, max_size=3), rj.JournalRefused, examples=([], ENTRIES, [[]], [None]))
def test_signed_entries(entries: Any) -> None:
    journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, writer.B)
    journal.batch(ORDINARY, *entries).seal()
    members = {name: (text or "").encode() for name, text in journal.given().items()}
    verify(**members)
    allowed = ("intent", "committed", "aborted", "acknowledged")
    assert all(entry["type"] in allowed for entry in entries)
