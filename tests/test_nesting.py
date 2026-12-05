# SPDX-License-Identifier: Apache-2.0
"""How deep JSON from outside may nest, and what is shown of what was kept deeper
(core/nesting.py): the walk of a value, the count of a text's brackets, and the cut of a kept
value, each without recursion and each saying the same of the same value."""

from __future__ import annotations

import json
import time
import tracemalloc
from types import MappingProxyType
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mendari.core import nesting
from mendari.core.nesting import MAX_DEPTH, NOT_SHOWN, loads, shallow_text, shown, text_too_deep
from mendari.core.nesting import too_deep as value_too_deep
from tests.support.timing import time_bound


def nested(depth: int, kind: str = "list", inside: Any = "x") -> Any:
    """A value of `depth` objects or lists inside each other, around `inside`."""
    value = inside
    for level in range(depth):
        as_list = kind == "list" or (kind == "mixed" and level % 2 == 1)
        value = [value] if as_list else {"a": value}
    return value


def depth_of(value: Any) -> int:
    """How deep objects and lists sit inside each other, walked the plain way."""
    deepest, pending = 0, [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, dict | list | tuple):
            deepest = max(deepest, depth)
            children = item.values() if isinstance(item, dict) else item
            pending += [(child, depth + 1) for child in children]
    return deepest


def test_the_bound_is_sixty_four_objects_and_lists_inside_each_other() -> None:
    assert MAX_DEPTH == 64
    assert nesting.TOO_DEEP == "nests more than 64 deep (objects and lists inside each other)"
    assert NOT_SHOWN == "(nested more than 64 deep: not shown)"


@pytest.mark.parametrize("kind", ["list", "object", "mixed"])
def test_a_value_is_too_deep_from_the_sixty_fifth_level(kind: str) -> None:
    assert not value_too_deep(nested(MAX_DEPTH, kind))
    assert value_too_deep(nested(MAX_DEPTH + 1, kind))
    assert not value_too_deep(nested(MAX_DEPTH, kind, inside=[]) if MAX_DEPTH < 1 else "x")
    # What a level holds beside the deep one changes nothing; an empty object or list is a level.
    wide = {"first": list(range(50)), "deep": nested(MAX_DEPTH - 1, kind), "last": {"b": 1}}
    assert not value_too_deep(wide)
    assert value_too_deep({"first": 1, "deep": nested(MAX_DEPTH - 1, kind, inside={})})
    assert value_too_deep([1, nested(MAX_DEPTH - 1, kind, inside=[]), 2])
    for text in (json.dumps(wide), json.dumps(wide, indent=2)):
        assert not text_too_deep(text) and not text_too_deep(text.encode())


@pytest.mark.parametrize(
    "value", [None, True, 7, 1.5, "x" * 100, "[[[[", [], {}, (), [[]], {"a": {}}]
)
def test_a_text_a_number_and_an_empty_object_are_not_deep(value: Any) -> None:
    assert not value_too_deep(value) and not value_too_deep(value, 2)
    assert value_too_deep(value, 1) is (value in ([[]], {"a": {}}))
    assert shown(value) is value


def test_what_python_takes_for_an_object_or_a_list_counts_as_one() -> None:
    """A decision's input is any mapping, and a caller of the library may hand a tuple."""
    value: Any = "x"
    for level in range(MAX_DEPTH + 1):
        value = MappingProxyType({"a": value}) if level % 2 else (value,)
    assert value_too_deep(value)
    assert not value_too_deep(value[0])
    cut = shown(value)
    assert depth_of(cut) == MAX_DEPTH and isinstance(cut, list) and isinstance(cut[0], dict)


def test_a_level_past_the_limit_ends_the_walk() -> None:
    """Two million values beside a deep one: found at the level past the limit, in the time and
    the memory of the levels before it, never of a copy of the whole."""
    wide: list[Any] = [0] * 2_000_000
    value = nested(MAX_DEPTH, inside=[wide, wide, [1]])
    tracemalloc.start()
    try:
        began = time.perf_counter()
        assert value_too_deep(value)
        took = time.perf_counter() - began
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert took < time_bound(1.0) and peak < 1_000_000


# -- a text's brackets say what its parsed value says ----------------------------------------------

# What a JSON string may hold that a count of brackets could trip on: the brackets themselves,
# quotes and backslashes, and what is written as more than one byte or one UTF-16 unit.
IN_A_TEXT = [
    "[",
    "]",
    "{",
    "}",
    '"',
    "\\",
    " ",
    ",",
    ":",
    "a",
    "\n",
    "\u00e9",
    "\u2028",
    "\U0001f600",
]
texts_in_json = st.text(alphabet=st.sampled_from(IN_A_TEXT), max_size=12)
values = st.recursive(
    st.none() | st.booleans() | st.integers(-9, 9) | texts_in_json,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(texts_in_json, inner, max_size=3),
    max_leaves=12,
)
towers = st.builds(
    nested,
    st.integers(0, 12),
    st.sampled_from(["list", "object", "mixed"]),
    values,
)


@settings(max_examples=300, deadline=None)
@given(towers, st.integers(1, 12), st.sampled_from([None, 0, 2]), st.booleans())
def test_a_texts_brackets_are_counted_as_its_parser_opens_them(
    value: Any, limit: int, indent: int | None, ascii_only: bool
) -> None:
    """Whatever its strings hold (brackets, quotes, backslashes), however it is spaced and
    whatever encoding Python's parser reads it in."""
    text = json.dumps(value, indent=indent, ensure_ascii=ascii_only)
    expected = depth_of(value) > limit
    assert value_too_deep(value, limit) is expected
    assert text_too_deep(text, limit) is expected
    for encoding in ("utf-8", "utf-16", "utf-16-le", "utf-32-be"):
        raw = text.encode(encoding, "surrogatepass")
        assert json.loads(raw) == value
        assert text_too_deep(raw, limit) is expected


@pytest.mark.parametrize(
    "text",
    [
        b"\xff\xfe" + b"[" * 100,  # a byte order mark, then what is not UTF-16
        b"\x1f\x8b" + b"[{" * 100,  # an archive
        b"[" * 100 + b"\xff",
        # A part of an archive sent raw, which happens to begin as a list does: bytes, not text.
        b"[" + bytes(range(256)) * 40 + b"[{" * 100,
    ],
    ids=["not-utf-16", "an-archive", "ends-as-no-text", "a-part-of-an-archive"],
)
def test_bytes_that_are_no_text_are_not_json_and_not_too_deep(text: bytes) -> None:
    with pytest.raises(ValueError, match=r"\w"):  # whatever Python's parser says of it
        json.loads(text)
    assert not text_too_deep(text)


def test_a_text_is_counted_in_a_few_passes_whatever_it_holds() -> None:
    """Four megabytes that are looked into (each begins as a list does and holds more opening
    brackets than the bound), made of what could cost a count the most: brackets that close at
    once, strings of a bracket, quotes after a backslash, backslashes in pairs, a string that
    never ends. Each is told right, within a bound of time, and with no more than twice the text
    beside it: nothing is made of each quote or each bracket of the whole text at once."""
    size = 4 * 1024 * 1024
    within = "[" * (MAX_DEPTH - 1)
    texts = [
        (within + "[]," * (size // 3), False),  # at the bound and back, again and again
        (within + '"[",' * (size // 4), False),  # every other bracket inside a string
        (within + '"\\"[",' * (size // 6), False),  # a quote after a backslash ends no string
        (within + '"\\\\",' * (size // 6 | 1) + "[[", True),  # a quote after two of them does
        (within + '"[","[","' + "\\\\" * (size // 2) + '"', False),  # one string of backslashes
        (within + '"' + "[" * size, False),  # one string that never ends
        ("[]," * (size // 3) + "[" * (MAX_DEPTH + 1), True),  # too deep at its very end
        ("[" * 40 + "[]," * (size // 3) + "[" * 30, True),  # by what it opened long before
        ("[" * (MAX_DEPTH + 1) + "1" * size, True),  # too deep at its start
    ]
    for text, expected in texts:
        body = text.encode()
        began = time.perf_counter()
        assert text_too_deep(text) is expected
        assert text_too_deep(body) is expected
        assert time.perf_counter() - began < time_bound(2.0)
        tracemalloc.start()
        try:
            text_too_deep(body)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 2 * len(body) + 4_000_000


def test_a_text_with_few_brackets_is_answered_without_a_look_inside(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision's input is a few fields: its body costs the gate two counts."""

    def never(*args: object) -> None:
        raise AssertionError("looked inside")

    body = json.dumps({"message": {"body": "refill, please", "subject": "x"}, "tags": [[1], [2]]})
    inside_a_text = json.dumps({"message": {"body": "[" * 5_000}})
    assert not text_too_deep(inside_a_text) and not text_too_deep(inside_a_text.encode())
    monkeypatch.setattr(nesting, "accumulate", never)
    assert not text_too_deep(body) and not text_too_deep(body.encode())
    for text in (inside_a_text, "[" * 65):
        with pytest.raises(AssertionError):
            text_too_deep(text)


# -- what is shown of a value kept deeper ----------------------------------------------------------


def test_a_value_within_the_bound_is_shown_as_it_is() -> None:
    value = {"a": nested(MAX_DEPTH - 1), "b": [1, {"c": None}]}
    assert shown(value) is value
    text = json.dumps(value)
    assert shallow_text(text) is text and loads(text) == value


@pytest.mark.parametrize("kind", ["list", "object", "mixed"])
def test_a_value_past_the_bound_is_shown_down_to_it(kind: str) -> None:
    deep = nested(400, kind)
    value = {"message": {"body": "hello", "more": deep}, "kept": [1, 2, {"x": "y"}]}
    cut = shown(value)
    assert depth_of(cut) == MAX_DEPTH and cut is not value
    assert cut["message"]["body"] == "hello" and cut["kept"] == [1, 2, {"x": "y"}]
    assert depth_of(value) == 402  # the value itself is as it was
    # Down the deep side: what was kept, level by level, then the words in place of the rest.
    at, was = cut["message"]["more"], deep
    for _ in range(MAX_DEPTH - 2):
        assert type(at) is type(was) and len(at) == 1
        at = at[0] if isinstance(at, list) else at["a"]
        was = was[0] if isinstance(was, list) else was["a"]
    assert at == NOT_SHOWN
    assert json.loads(shallow_text(json.dumps(value))) == cut
    assert loads(json.dumps(value)) == cut


@settings(max_examples=200, deadline=None)
@given(towers, st.integers(1, 8))
def test_a_text_is_cut_to_what_its_value_is_shown_as(value: Any, limit: int) -> None:
    text = json.dumps(value, ensure_ascii=False)
    cut = shown(value, limit)
    assert json.loads(shallow_text(text, limit)) == cut
    assert depth_of(cut) <= limit
    assert (cut is value) is (depth_of(value) <= limit)
    assert shown(cut, limit) is cut  # what is shown is itself within the bound


def test_a_kept_text_deeper_than_the_parser_reads_is_still_shown() -> None:
    """A record another interpreter kept: Python's parser reads some thousand levels on one
    and ten thousand on another, and gives up past that. The text is cut as a text."""
    depth = 100_000
    text = '{"input":' + "[" * depth + '"x"' + "]" * depth + ',"outcome":"BLOCK"}'
    with pytest.raises(RecursionError):
        json.loads(text)
    began = time.perf_counter()
    kept = loads(text)
    assert time.perf_counter() - began < time_bound(2.0)
    assert kept["outcome"] == "BLOCK" and depth_of(kept) == MAX_DEPTH
    assert kept == shown(
        json.loads('{"input":' + "[" * 70 + '"x"' + "]" * 70 + ',"outcome":"BLOCK"}')
    )


def test_a_cut_text_keeps_every_other_character_of_it() -> None:
    """Strings that hold brackets and quotes, spacing, and the order of its members."""
    inner = "[" * 3 + '{"k": "]}[{\\"\\\\"}' + "]" * 3
    text = '{ "a" : "[[[[" , "b" : [ ' + inner + ' , 1 ] , "c\\"]" : [[2]] }'
    assert shallow_text(text, 4) == (
        '{ "a" : "[[[[" , "b" : [ [["(nested more than 64 deep: not shown)"]] , 1 ] , '
        '"c\\"]" : [[2]] }'
    )
    assert json.loads(shallow_text(text, 4)) == shown(json.loads(text), 4)
