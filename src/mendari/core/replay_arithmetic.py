# SPDX-License-Identifier: Apache-2.0
"""Exact numbers in a detached policy replay (ADR-0040).

The live engine keeps its interpreter's sum. A replay can also use either of
the two historical reduction orders and must check the recorded bits exactly.
"""

from __future__ import annotations

import math
import re
import struct
import sys
from collections.abc import Mapping, Sequence

LEFT = "left64/1"
COMPENSATED = "compensated64/1"
NATIVE = "native"
_BITS = re.compile(r"[0-9a-f]{16}")
_POSITIONS = frozenset(range(255))  # every position a label may hold


def native_profile() -> str:
    """Name only a reducer covered by the release's cross-interpreter comparisons.
    A different runtime still uses its actual sum in the candidate pass."""
    if sys.implementation.name == "cpython":
        if sys.version_info[:2] == (3, 11):
            return LEFT
        if sys.version_info[:2] in {(3, 12), (3, 13)}:
            return COMPENSATED
    return NATIVE


def bits(value: float) -> str:
    if type(value) is not float or not math.isfinite(value):
        raise ValueError("binary64")
    return struct.pack(">d", value).hex()


def real(value: object) -> float:
    if not isinstance(value, str) or not _BITS.fullmatch(value):
        raise ValueError("binary64")
    number: float = struct.unpack(">d", bytes.fromhex(value))[0]
    if not math.isfinite(number):
        raise ValueError("binary64")
    return number


def probability(value: object) -> float:
    number = real(value)
    if not 0.0 <= number <= 1.0:
        raise ValueError("probability")
    return number


def total(terms: Sequence[float], profile: str) -> float:
    """Sum finite nonnegative terms without any display rounding."""
    if not 1 <= len(terms) <= 255 or any(
        type(x) is not float or not 0.0 <= x <= 1.0 for x in terms
    ):
        raise ValueError("terms")
    if profile == NATIVE:
        return sum(terms)
    hi = lo = 0.0
    if profile == LEFT:
        for x in terms:
            hi += x
        return hi
    if profile != COMPENSATED:
        raise ValueError("unknown arithmetic revision")
    for x in terms:
        combined = hi + x
        # Both operands are nonnegative probabilities or their partial sum.
        # Subtract from the larger one first to retain the rounding residual.
        lo += (max(hi, x) - combined) + min(hi, x)
        hi = combined
    return hi + lo


def mass(
    labels: Sequence[int],
    order: Sequence[int],
    vector: Mapping[int, float],
    profile: str,
) -> float:
    """Use a permutation of the distinct labels, including terms absent from the answer."""
    if len(labels) > 8192:
        raise ValueError("condition label count")
    if len(order) > 255:
        raise ValueError("traversal length")
    if len(vector) > 255:
        raise ValueError("probability count")
    positions = (*labels, *order, *vector)
    if (
        {*map(type, positions)} - {int}  # each an int, and no bool (told at once: 255 a rule)
        or not _POSITIONS.issuperset(positions)
        or len(order) != len(set(order))
        or set(labels) != set(order)
    ):
        raise ValueError("probability traversal")
    return total([vector.get(i, 0.0) for i in order], profile)
