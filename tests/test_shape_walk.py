# SPDX-License-Identifier: Apache-2.0
"""An input's shape is walked one value at a time (`core/origin.py`, `shape_problem`).

An agent on the bounded engine refuses an input of more than `MAX_BOUNDED_VALUES` values, or
nested deeper than `MAX_BOUNDED_DEPTH`. The walk used to put every value of a container on its
stack before it counted one: a list of two million values (a 4 MiB body, the default limit) was
copied whole, about 144 MiB, before it was refused at 10,001. It now keeps one place in each
container it is inside, and says what the old walk said, in the same order, for every input."""

from __future__ import annotations

import tracemalloc
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mendari.core import origin
from mendari.core.origin import MAX_BOUNDED_VALUES, shape_problem

READER = "an agent from a registry"


def walked_as_before(value: Any, reader: str) -> str | None:
    """The walk as it was before (0.2.1): every value of a container stacked at once."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if count > origin.MAX_BOUNDED_VALUES:
            return f"more than {origin.MAX_BOUNDED_VALUES:,} values, the most {reader} reads"
        if depth > origin.MAX_BOUNDED_DEPTH:
            return f"nested more than {origin.MAX_BOUNDED_DEPTH} deep, the most {reader} reads"
        if isinstance(item, Mapping):
            stack += [(child, depth + 1) for child in item.values()]
        elif isinstance(item, list | tuple):
            stack += [(child, depth + 1) for child in item]
    return None


SCALARS = st.none() | st.booleans() | st.integers() | st.text(max_size=3)
VALUES = st.recursive(
    SCALARS,
    lambda inner: (
        st.lists(inner, max_size=6)
        | st.dictionaries(st.text(max_size=3), inner, max_size=6)
        | st.tuples(inner, inner)
    ),
    max_leaves=60,
)


@settings(max_examples=400, deadline=None)
@given(value=VALUES, most=st.integers(1, 40), deepest=st.integers(1, 8))
def test_the_walk_says_what_it_said_before_for_every_input(
    value: Any, most: int, deepest: int
) -> None:
    """Small limits, so that both are met, alone and together, in every order."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(origin, "MAX_BOUNDED_VALUES", most)
        patch.setattr(origin, "MAX_BOUNDED_DEPTH", deepest)
        assert shape_problem(value, READER) == walked_as_before(value, READER)


def test_a_list_of_two_million_values_is_refused_in_the_memory_its_depth_takes() -> None:
    values = [1] * (2 * 1024 * 1024)  # `[1,1,...]` at the default 4 MiB body
    tracemalloc.start()
    try:
        said = shape_problem(values, READER)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert said == f"more than {MAX_BOUNDED_VALUES:,} values, the most {READER} reads"
    assert peak < 64 * 1024, f"{peak:,} bytes held to refuse it (the walk before: about 144 MiB)"


def test_a_mapping_of_any_kind_is_walked() -> None:
    nested = MappingProxyType({"a": MappingProxyType({"b": [1, (2, 3)]})})
    assert shape_problem(nested, READER) is None
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(origin, "MAX_BOUNDED_DEPTH", 3)
        assert shape_problem(nested, READER) == walked_as_before(nested, READER)
        assert shape_problem(nested, READER) == f"nested more than 3 deep, the most {READER} reads"
