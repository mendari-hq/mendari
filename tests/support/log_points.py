# SPDX-License-Identifier: Apache-2.0
"""Ed25519 by plain integer arithmetic, for the signatures no library makes (`docs/spec/log.md`
§7.2): under a key, or with an `R`, that is a point of small order or has a part of one, in an
encoding that is not the canonical one, or with an `S` past the group's order. From RFC 8032
section 5.1, and nothing of `mendari.log_format`.

Slow, and not constant in time: it signs test vectors only, with keys made from their names."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

P = 2**255 - 19  # the field
L = 2**252 + 27742317777372353535851937790883648493  # the order of the base point
D = -121665 * pow(121666, -1, P) % P

Point = tuple[int, int]
ZERO: Point = (0, 1)


def add(one: Point, other: Point) -> Point:
    (x1, y1), (x2, y2) = one, other
    product = D * x1 * x2 * y1 * y2 % P
    x = (x1 * y2 + x2 * y1) * pow(1 + product, -1, P) % P
    y = (y1 * y2 + x1 * x2) * pow(1 - product, -1, P) % P
    return x, y


def times(scalar: int, point: Point) -> Point:
    made = ZERO
    while scalar:
        if scalar & 1:
            made = add(made, point)
        point, scalar = add(point, point), scalar >> 1
    return made


def encoded(point: Point) -> bytes:
    """The canonical encoding: `y` in 255 bits, then the low bit of `x`."""
    x, y = point
    return (y | (x & 1) << 255).to_bytes(32, "little")


def decoded(data: bytes) -> Point | None:
    """The point any encoding leads to, the ones that are not canonical too: `y` reduced, and the
    sign bit of an `x` of 0 left out of account. `None` where there is no such point."""
    whole = int.from_bytes(data, "little")
    y, odd = whole % 2**255 % P, whole >> 255
    square = (y * y - 1) * pow(D * y * y + 1, -1, P) % P
    x = pow(square, (P + 3) // 8, P)
    if x * x % P != square:
        x = x * pow(2, (P - 1) // 4, P) % P
    if x * x % P != square:
        return None
    return (P - x if x and x & 1 != odd else x), y


def _point_of(y: int) -> Point:
    point = decoded(y.to_bytes(32, "little"))
    assert point is not None
    return point


BASE = _point_of(4 * pow(5, -1, P) % P)


def _of_order_eight() -> Point:
    """A point times the base point's order is of an order that divides 8: the first that is of 8
    itself."""
    for y in range(2, 100):
        point = decoded(y.to_bytes(32, "little"))
        if point is not None and times(4, times(L, point)) != ZERO:
            return times(L, point)
    raise AssertionError


EIGHTH = _of_order_eight()
SMALL = tuple(times(n, EIGHTH) for n in range(8))  # every point whose order divides 8


def _encodings(point: Point) -> list[bytes]:
    """Every 32 bytes that lead to the point, its canonical encoding first."""
    x, y = point
    signs = (0, 1) if x == 0 else (x & 1,)
    return [
        (held | sign << 255).to_bytes(32, "little")
        for held in range(y, 2**255, P)
        for sign in signs
    ]


SMALL_ENCODINGS = {data: point for point in SMALL for data in _encodings(point)}


@dataclass(frozen=True)
class Scalar:
    """A signer of the scalar `a`, its public key `[a]B` plus a point of small order."""

    a: int
    small: Point = ZERO

    @property
    def public(self) -> bytes:
        return encoded(add(times(self.a, BASE), self.small))


def scalar_of(seed: bytes, small: Point = ZERO) -> Scalar:
    """The signer RFC 8032 makes of a seed, with a point of small order added to its key."""
    held = int.from_bytes(hashlib.sha512(seed).digest()[:32], "little")
    return Scalar(held & (2**254 - 8) | 2**254, small)


def challenge(r: bytes, public: bytes, text: str) -> int:
    """`h`, reduced modulo `L`: the same for a multiple of the base point, and another for a point
    of small order, for which what is left modulo 8 counts (`docs/spec/log.md` §7.2)."""
    return int.from_bytes(hashlib.sha512(r + public + text.encode()).digest(), "little") % L


def signature(r: bytes, s: int) -> bytes:
    return r + s.to_bytes(32, "little")


def fitted(signer: Scalar, public: bytes, text: str, nonce: int = 1) -> bytes:
    """A signature that holds without the cofactor, `[S]B = R + [h]A`, under a key with a part of
    small order, or that is all of one (`a` 0), in the encoding `public`: each `R` tried takes one
    multiple of that part away, until `h` is the one it took."""
    for n in range(1000):
        r, part = nonce + n // 8, n % 8
        point = encoded(add(times(r, BASE), times(8 - part, signer.small)))
        h = challenge(point, public, text)
        if h % 8 == part:
            return signature(point, (r + h * signer.a) % L)
    raise AssertionError


def with_small_r(signer: Scalar, r: bytes, text: str) -> bytes | None:
    """The signature whose `R` is the point of small order `r` encodes, or `None` where the
    equation does not hold for this text: `R` must be what `[h]` of the key's own part takes
    away."""
    h = challenge(r, signer.public, text)
    if add(SMALL_ENCODINGS[r], times(h % 8, signer.small)) != ZERO:
        return None
    return signature(r, h * signer.a % L)


def with_part(signer: Scalar, text: str, nonce: int, part: Point) -> bytes:
    """A signature made as RFC 8032 makes one, a point of small order added to its `R`: it holds
    only where both sides are multiplied by the cofactor, 8."""
    point = encoded(add(times(nonce, BASE), part))
    return signature(point, (nonce + challenge(point, signer.public, text) * signer.a) % L)
