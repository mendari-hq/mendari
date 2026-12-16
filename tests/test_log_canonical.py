# SPDX-License-Identifier: Apache-2.0
"""Canonical JSON as the log's verifier reads it (`docs/spec/log.md` §3): over every text
Mendari writes it is `core/canonical.py`'s, byte for byte, and over any other text it keeps each
number's lexeme as it was received, where a parser that reads a number and prints it again would
hash another text."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mendari import log_format as lf
from mendari.core import canonical as core
from mendari.core.audit import AuditStore
from mendari.sandbox import demo


def _values() -> st.SearchStrategy[Any]:
    # Limit the size of each draw up front. With unbounded branches, st.recursive
    # can discard a nearly complete tree and start over many times on one example.
    text = st.text(max_size=32)  # no lone surrogate in UTF-8
    value = st.one_of(
        st.none(),
        st.booleans(),
        st.integers(),
        st.floats(allow_nan=False, allow_infinity=False),
        text,
    )
    for _ in range(4):  # at most 3**4 leaves
        value = st.one_of(
            value, st.lists(value, max_size=3), st.dictionaries(text, value, max_size=3)
        )
    return value


def _check_encodings(value: Any) -> None:
    expected = core.canonical(value)
    for text in (
        expected,
        json.dumps(value, ensure_ascii=False),
        json.dumps(value, indent=2),
        json.dumps(value, ensure_ascii=False, separators=(" ,\t", "\r\n:")),
    ):
        assert lf.canonical(text.encode()) == expected


@given(_values())
def test_the_canonical_text_is_core_canonical_s(value: Any) -> None:
    """However the text was laid out, its keys ordered and its characters escaped."""
    _check_encodings(value)


def test_wide_deep_and_long_values_match_in_every_encoding() -> None:
    """Exercise the shapes beyond the random generator on every run."""
    _check_encodings({str(n): [n, -0.0, None, False] for n in reversed(range(128))})
    _check_encodings([{"n": n, "value": 10**100 + n} for n in range(128)])
    _check_encodings({"😀" * 128: '\n"\\\t\0\u2028\uffff' * 512})
    nested: Any = "leaf"
    for depth in range(lf.MAX_DEPTH):
        nested = [nested] if depth % 2 else {"x": nested}
    _check_encodings(nested)


@given(st.from_regex(r"\A-?(?:0|[1-9][0-9]{0,30})(?:\.[0-9]{1,20})?(?:[eE][-+]?[0-9]{1,5})?\Z"))
def test_a_number_is_kept_as_it_was_written(lexeme: str) -> None:
    assert lf.canonical(f' [ {lexeme} , {{"n": {lexeme}}}]'.encode()) == (
        f'[{lexeme},{{"n":{lexeme}}}]'
    )


@pytest.mark.parametrize(
    "lexeme", ["1E5", "1e5", "1.50", "-0", "0.10", "1e-07", "1E+2", "9" * 5000, "1e999"]
)
def test_a_lexeme_python_never_writes_is_kept_verbatim(lexeme: str) -> None:
    assert lf.canonical(lexeme.encode()) == lexeme


@pytest.mark.parametrize(
    "text",
    [
        b"", b" ", b"NaN", b"[Infinity]", b'{"a":-Infinity}', b"+1", b"01", b"-01", b".5", b"1.",
        b"1e", b"-", b"0x1", "\N{ARABIC-INDIC DIGIT ONE}".encode(), b'{"a":1,"a":1}',
        b'{"a":{"b":1,"b":2}}', b'{"\\u0061":1,"a":2}', b'"\\ud800"', b'["\\udc00\\ud800"]',
        b'{"\\ud800":1}', b'{"a":["\\udfff"]}', b"\xff", b'"\xed\xa0\x80"', b"\xef\xbb\xbf{}",
        b'"\x1f"', b'"\\x41"', b'"a', b"[1,]", b"{,}", b"1 2", b"tru", b"'a'", b"\x0c1", b"//",
    ],
)  # fmt: skip
def test_a_text_that_is_not_json_is_malformed(text: bytes) -> None:
    with pytest.raises(lf.LogRefused) as refused:
        lf.canonical(text)
    assert (refused.value.code, refused.value.at) == ("malformed", None)


def test_each_character_is_written_as_the_specification_says() -> None:
    named = {0x08: "\\b", 0x09: "\\t", 0x0A: "\\n", 0x0C: "\\f", 0x0D: "\\r"}
    named |= {ord('"'): '\\"', ord("\\"): "\\\\"}
    for code in [*range(0x100), 0x2028, 0xD7FF, 0xE000, 0xFFFF, 0x10000, 0x1F600, 0x10FFFF]:
        if 0x20 <= code <= 0x7E or code in named:
            written = named.get(code, chr(code))
        elif code > 0xFFFF:
            high, low = divmod(code - 0x10000, 0x400)
            written = f"\\u{0xD800 + high:04x}\\u{0xDC00 + low:04x}"
        else:
            written = f"\\u{code:04x}"
        assert lf.canonical(json.dumps(chr(code)).encode()) == f'"{written}"', hex(code)


def test_keys_sort_by_code_point_not_by_utf_16_unit() -> None:
    """U+1F600 is written with surrogates below U+FFFF's unit, and sorts after it."""
    text = '{"\U0001f600":1,"￿":2,"a":3,"":4,"B":5}'
    assert lf.canonical(text.encode()) == ('{"":4,"B":5,"a":3,"\\uffff":2,"\\ud83d\\ude00":1}')


@pytest.mark.parametrize(("opened", "closed"), [("[", "]"), ('{"a":', "}")])
def test_nesting_is_bounded_at_its_edge(opened: str, closed: str) -> None:
    def nested(depth: int) -> bytes:
        return (opened * depth + "1" + closed * depth).encode()

    assert lf.MAX_DEPTH == 256
    assert lf.canonical(nested(256)) == nested(256).decode()
    for depth in (257, 900, 100_000):
        with pytest.raises(lf.LogRefused) as refused:
            lf.canonical(nested(depth))
        assert refused.value.code == "malformed"


@pytest.mark.usefixtures("release_agents")
def test_every_record_and_payload_the_demo_writes_is_canonical_to_the_log_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The demo's run, kept in a file: each record and each chained payload is its own canonical
    text by the log's rules, and each event's hash, recomputed as a verifier does from what a
    receipt carries (§4), is the one the chain holds."""
    kept = tmp_path / "demo.db"
    monkeypatch.setattr(demo, "AuditStore", lambda _: AuditStore(str(kept)))
    demo.run_demo()
    capsys.readouterr()
    with sqlite3.connect(kept) as db:
        records = [row[0] for row in db.execute("SELECT record FROM decisions")]
        events = db.execute(
            "SELECT prev_hash, decision_id, event, payload, created_at, hash FROM audit_events "
            "ORDER BY seq"
        ).fetchall()
    db.close()
    assert len(records) > 100 and len(events) > 500
    for text in [*records, *(event[3] for event in events)]:
        assert lf.canonical(text.encode()) == text
    for prev_hash, subject, kind, payload, time, held in events:
        assert lf.event_hash(prev_hash, subject, kind, payload, time) == held
        assert lf.ms(time) > 0
