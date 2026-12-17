# SPDX-License-Identifier: Apache-2.0
"""Decision-policy operands with exact bits and the original summation order (ADR-0040)."""

from __future__ import annotations

import math
import random
import struct
import sys
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from mendari.core import replay_arithmetic as math64
from mendari.core.policy import matches
from mendari.core.spec import Condition
from mendari.providers.base import Answer, ProviderInfo


@pytest.mark.parametrize(
    ("runtime", "version", "expected"),
    [
        ("cpython", (3, 10), "native"),
        ("cpython", (3, 11), "left64/1"),
        ("cpython", (3, 12), "compensated64/1"),
        ("cpython", (3, 13), "compensated64/1"),
        ("cpython", (3, 14), "native"),
        ("other", (3, 12), "native"),
    ],
)
def test_a_runtime_profile_requires_a_reviewed_interpreter(
    monkeypatch: pytest.MonkeyPatch, runtime: str, version: tuple[int, int], expected: str
) -> None:
    target = SimpleNamespace(
        implementation=SimpleNamespace(name=runtime), version_info=(*version, 0)
    )
    monkeypatch.setattr(math64, "sys", target)
    assert math64.native_profile() == expected


def test_display_precision_is_not_a_replay_source() -> None:
    p = math.nextafter(0.9, 0.0)
    a = Answer(
        "q",
        "a",
        p,
        {"a": p, "b": 1 - p},
        ProviderInfo("s", "v", "rules"),
        value=math.nextafter(2.0, 0.0),
    )
    shown = a.to_dict()
    rounded = replace(
        a,
        confidence=shown["confidence"],
        value=shown["value"],
        probabilities=shown["probabilities"],
    )
    assert a.value is not None
    actual = replace(
        a,
        confidence=math64.real(math64.bits(a.confidence)),
        value=math64.real(math64.bits(a.value)),
        probabilities={k: math64.real(math64.bits(v)) for k, v in a.probabilities.items()},
    )
    for rule in (
        Condition(question="q", labels=["a"], min_confidence=0.9),
        Condition(question="q", labels=["a"], min_probability=0.9),
        Condition(question="q", min_score=2.0),
    ):
        assert not matches(rule, a) and matches(rule, rounded)
        assert not matches(rule, actual)


@pytest.mark.parametrize(
    "value",
    [
        0.0,
        -0.0,
        math.ulp(0.0),
        sys.float_info.min,
        -1.0,
        sys.float_info.max,
        math.nextafter(0.9, 0.0),
        0.9,
    ],
)
def test_preserves_every_bit_and_signed_zero(value: float) -> None:
    encoded = struct.pack(">d", value).hex()
    assert math64.bits(value) == encoded
    assert math64.real(encoded).hex() == value.hex()


@pytest.mark.parametrize(
    "value",
    [
        True,
        None,
        -1,
        "0",
        "+000000000000000",
        "A" * 16,
        " " * 16,
        "fff0000000000000",
        "7ff0000000000000",
        "7ff8000000000000",
        "0" * 16 + "\n",
        ["0" * 16],
        b"0" * 16,
    ],
)
def test_numbers_do_not_coerce_or_round(value: Any) -> None:
    with pytest.raises(ValueError, match=r"^binary64$"):
        math64.real(value)


@pytest.mark.parametrize("value", [True, None, 1, "0", math.nan, -math.inf, math.inf])
def test_only_finite_binary64_inputs_are_encoded(value: Any) -> None:
    with pytest.raises(ValueError, match=r"^binary64$"):
        math64.bits(value)


@pytest.mark.parametrize("value", [-0.1, math.nextafter(1, 2)])
def test_probability_range_is_checked_before_evaluation(value: float) -> None:
    assert math64.real(math64.bits(value)) == value
    with pytest.raises(ValueError, match=r"^probability$"):
        math64.probability(math64.bits(value))


def test_actual_permutation_is_preserved_even_with_repeated_labels() -> None:
    p = {0: 0.1, 1: 0.2, 2: 0.3, 3: 0.4}
    labels = (0, 1, 2, 0)
    first, second = (0, 1, 2), (2, 1, 0)
    assert math64.mass(labels, first, p, math64.LEFT) == 0.6000000000000001
    assert math64.mass(labels, second, p, math64.LEFT) == 0.6
    assert math64.mass(labels, first, p, math64.COMPENSATED) == 0.6
    assert math64.mass(labels, second, p, math64.COMPENSATED) == 0.6
    assert math64.mass(labels, second, {0: 0.2}, math64.COMPENSATED) == 0.2
    assert math64.mass(labels, first, p, math64.NATIVE) == sum(p[k] for k in first)
    for bad in ((0, 1, 1), (0, 1), (0, 1, 2, 3), (0, 2, False)):
        with pytest.raises(ValueError, match=r"^probability traversal$"):
            math64.mass(labels, bad, p, math64.LEFT)
    with pytest.raises(ValueError, match=r"^unknown arithmetic revision$"):
        math64.mass(labels, first, p, "future")


def test_every_probability_boundary_is_inclusive_and_preserves_signed_zero() -> None:
    for v in (-0.0, 0.0, math.nextafter(1.0, 0.0), 1.0):
        assert math64.probability(math64.bits(v)).hex() == v.hex()
    for sequence in ([-0.0], [0.0, -0.0], [-0.0, -0.0]):
        assert math64.total(sequence, math64.COMPENSATED).hex() == float(0).hex()


def test_each_traversal_limit_is_checked_before_the_permutation() -> None:
    order = list(range(255))
    values = dict.fromkeys(order, 0.0)
    values[254] = 1.0
    assert math64.mass(order, order, values, math64.LEFT) == 1.0
    assert math64.mass([0] * 8192, [0], {0: 0.25}, math64.LEFT) == 0.25
    with pytest.raises(ValueError, match=r"^condition label count$"):
        math64.mass([0] * 8193, [0], values, math64.LEFT)
    with pytest.raises(ValueError, match=r"^traversal length$"):
        math64.mass(order, [*order, 0], values, math64.LEFT)
    with pytest.raises(ValueError, match=r"^probability count$"):
        math64.mass(order, order, {**values, 255: 0.0}, math64.LEFT)
    wrongs: tuple[Any, ...] = (-1, 255, True, False, 1.0, "1", None, (1,))
    for wrong in wrongs:
        with pytest.raises(ValueError, match=r"^probability traversal$"):
            math64.mass([wrong], [wrong], {wrong: 0.5}, math64.LEFT)
        # Each position is checked, the answer's too: here only it is wrong.
        with pytest.raises(ValueError, match=r"^probability traversal$"):
            math64.mass([2], [2], {2: 0.5, wrong: 0.0}, math64.LEFT)


def test_ten_thousand_synthetic_traversals_agree_bit_for_bit_with_this_runtime() -> None:
    rand = random.Random(40617)
    profile = math64.LEFT if sys.version_info[:2] == (3, 11) else math64.COMPENSATED
    for i in range(10_000):
        count = rand.randint(2, 255)
        values = [rand.random() for _ in range(count)]
        if i % 3 == 0:
            values[0] = math.ulp(0.0)
        if i % 4 == 0 and count > 2:
            values[1] = -0.0
        scale = math.fsum(values)
        normalized = [v / scale for v in values]
        assert math64.total(normalized, profile).hex() == float(sum(normalized)).hex()


@pytest.mark.parametrize(
    "terms", [[], [0.0] * 256, [True], [0], [-0.4], [math.nan], [math.inf], [1.01]]
)
def test_invalid_reductions_are_never_attempted(terms: list[Any]) -> None:
    with pytest.raises(ValueError, match=r"^terms$"):
        math64.total(terms, math64.LEFT)
