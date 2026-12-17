# SPDX-License-Identifier: Apache-2.0
"""What capture costs is cut without a byte of the member changing (ADR-0040; the batch 0 limits,
`notes/plans/e6-engine-6.md`). Each shortcut stands in for a slower way that gives the same:

- a name's position looked up in a mapping (`replay_capture._positions`), for `list.index`;
- a number's bits written by `struct` (`_number`, `_numbers`), for `replay_arithmetic.bits`;
- the member written without walking it for odd keys (`canonical.text_keyed`), for `canonical`;
- the member read back whole from its text where that shows the checks before the tree hold
  (`replay_wire._parsed`), for those checks (`_checked`).

Capture is run both ways on the cases the batch 0 tool measures: the demo's 600 test decisions,
one question of 255 labels and the largest member the format holds."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

import pytest

from mendari.core import replay_arithmetic as math64
from mendari.core import replay_capture, replay_wire
from mendari.core.canonical import canonical, text_keyed
from mendari.core.replay_capture import from_attempt
from tests.support import engine_six_bench as bench


class _Indexed(dict[str, int]):
    """A name's position as `list.index` finds it, looked up each time."""

    def __init__(self, names: Sequence[str]) -> None:
        super().__init__()
        self.names = list(names)

    def __getitem__(self, name: str) -> int:
        return self.names.index(name)


def _bits(value: float | None) -> str | None:
    if value is None:
        return None
    replay_capture._require(type(value) in (int, float))
    return math64.bits(float(value))


def _each_bits(values: Iterable[float]) -> list[str]:
    return [math64.bits(float(value)) for value in values]


def _members(cases: dict[str, list[tuple[Any, Any]]]) -> dict[str, list[bytes]]:
    return {name: [from_attempt(*case) for case in made] for name, made in cases.items()}


def test_every_shortcut_writes_the_bytes_of_the_way_it_stands_in_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = bench.capture_cases(demo=600, largest=1)
    assert [len(made) for made in cases.values()] == [600, 50, 1]
    quick = _members(cases)
    for made in quick.values():
        for member in made:
            assert replay_wire._parsed(member) is not None  # read whole from its text
            replay_wire.read(member)  # a member each, never an omission
    with monkeypatch.context() as slow:
        slow.setattr(replay_capture, "_positions", _Indexed)
        slow.setattr(replay_capture, "_number", _bits)
        slow.setattr(replay_capture, "_numbers", _each_bits)
        slow.setattr(replay_capture, "text_keyed", canonical)
        slow.setattr(replay_wire, "_parsed", lambda data: None)
        assert _members(cases) == quick


def test_a_value_built_of_text_keys_is_written_as_canonical_writes_it() -> None:
    value = {"b": [1, 2.5, None, True, {"d": chr(0xE9), "c": float("nan")}], "a": ("x",)}
    assert text_keyed(value) == canonical(value)
    # Only of text keys: others are sorted as their own kind sorts, and canonical as text.
    assert text_keyed({10: 0, 9: 0}) == '{"9":0,"10":0}'
    assert canonical({10: 0, 9: 0}) == '{"10":0,"9":0}'
