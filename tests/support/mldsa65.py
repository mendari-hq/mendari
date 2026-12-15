# SPDX-License-Identifier: Apache-2.0
"""ML-DSA-65's deterministic signature (FIPS 204, section 3.4: `rnd` of 32 zero bytes), for the
test vectors of the log (`scripts/log_vectors.py`) and of the recovery journal
(`scripts/journal_vectors.py`) only.

pyca/cryptography signs with fresh randomness each time, as it should, and has no other way: the
vectors, regenerated and compared byte for byte, need one signature a text. This is FIPS 204's
algorithms as they are written, in plain Python: it takes tens of milliseconds a signature, holds
nothing back from a timing attacker, and signs with the vectors' published keys alone.
`tests/test_log_vectors.py` holds it to pyca: the same public key of a seed, and a signature pyca
verifies."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator

Q = 8_380_417
K, L = 6, 5
ETA, TAU, BETA, OMEGA, D = 4, 49, 196, 55, 13
GAMMA1, GAMMA2 = 1 << 19, (Q - 1) // 32
Poly = list[int]

ZETAS = [pow(1753, int(f"{k:08b}"[::-1], 2), Q) for k in range(256)]


def h(data: bytes, size: int) -> bytes:
    return hashlib.shake_256(data).digest(size)


def ntt(poly: Poly) -> Poly:
    w, at, length = list(poly), 0, 128
    while length >= 1:
        for start in range(0, 256, 2 * length):
            at += 1
            for j in range(start, start + length):
                t = ZETAS[at] * w[j + length] % Q
                w[j + length], w[j] = (w[j] - t) % Q, (w[j] + t) % Q
        length //= 2
    return w


def inverse_ntt(poly: Poly) -> Poly:
    w, at, length = list(poly), 256, 1
    while length < 256:
        for start in range(0, 256, 2 * length):
            at -= 1
            for j in range(start, start + length):
                t = w[j]
                w[j] = (t + w[j + length]) % Q
                w[j + length] = -ZETAS[at] * (t - w[j + length]) % Q
        length *= 2
    return [value * 8_347_681 % Q for value in w]


def times(a: Poly, b: Poly) -> Poly:
    return [x * y % Q for x, y in zip(a, b, strict=True)]


def plus(a: Poly, b: Poly) -> Poly:
    return [(x + y) % Q for x, y in zip(a, b, strict=True)]


def minus(a: Poly, b: Poly) -> Poly:
    return [(x - y) % Q for x, y in zip(a, b, strict=True)]


def centred(value: int, modulus: int) -> int:
    value %= modulus
    return value - modulus if value > modulus // 2 else value


def norm(polys: list[Poly]) -> int:
    return max(abs(centred(value, Q)) for poly in polys for value in poly)


def in_bits(values: Poly, bits: int) -> bytes:
    whole = sum(value << (bits * at) for at, value in enumerate(values))
    return whole.to_bytes(len(values) * bits // 8, "little")


def matrix(rho: bytes) -> list[list[Poly]]:
    def entry(seed: bytes) -> Poly:
        stream = hashlib.shake_128(seed).digest(1680)
        drawn = (int.from_bytes(stream[at : at + 3], "little") for at in range(0, 1680, 3))
        kept = [value & 0x7FFFFF for value in drawn if value & 0x7FFFFF < Q]
        assert len(kept) >= 256
        return kept[:256]

    return [[entry(rho + bytes([s, r])) for s in range(L)] for r in range(K)]


def short(seed: bytes) -> Poly:
    nibbles = (half for byte in h(seed, 680) for half in (byte & 15, byte >> 4))
    kept = [ETA - half for half in nibbles if half <= 2 * ETA]
    assert len(kept) >= 256
    return kept[:256]


def applied(a: list[list[Poly]], vector: list[Poly]) -> list[Poly]:
    """`A` times a vector given in the NTT's domain, back out of it."""
    rows = []
    for row in a:
        total = [0] * 256
        for held, poly in zip(row, vector, strict=True):
            total = plus(total, times(held, poly))
        rows.append(inverse_ntt(total))
    return rows


def decomposed(value: int) -> tuple[int, int]:
    value %= Q
    low = centred(value, 2 * GAMMA2)
    return (0, low - 1) if value - low == Q - 1 else ((value - low) // (2 * GAMMA2), low)


def challenge(seed: bytes) -> Poly:
    stream: Iterator[int] = iter(h(seed, 1088))
    signs = sum(next(stream) << (8 * at) for at in range(8))
    c = [0] * 256
    for i in range(256 - TAU, 256):
        j = next(value for value in stream if value <= i)
        c[i] = c[j]
        c[j] = -1 if signs >> (i + TAU - 256) & 1 else 1
    return c


class Signer:
    """The key pair of a 32-byte seed."""

    def __init__(self, seed: bytes):
        expanded = h(seed + bytes([K, L]), 128)
        rho, secret, self._key = expanded[:32], expanded[32:96], expanded[96:]
        self._a = matrix(rho)
        s1 = [short(secret + r.to_bytes(2, "little")) for r in range(L)]
        s2 = [short(secret + (r + L).to_bytes(2, "little")) for r in range(K)]
        self._s1, self._s2 = [ntt(poly) for poly in s1], [ntt(poly) for poly in s2]
        t = [plus(row, poly) for row, poly in zip(applied(self._a, self._s1), s2, strict=True)]
        low = [[centred(value, 1 << D) for value in poly] for poly in t]
        high = [
            [(value - rest) >> D for value, rest in zip(*pair, strict=True)]
            for pair in zip(t, low, strict=True)
        ]
        self._t0 = [ntt(poly) for poly in low]
        self.public = rho + b"".join(in_bits(poly, 10) for poly in high)

    def sign(self, message: bytes, context: bytes = b"") -> bytes:
        """The deterministic signature of `message`."""
        mu = h(h(self.public, 64) + bytes([0, len(context)]) + context + message, 64)
        masks = h(self._key + bytes(32) + mu, 64)
        kappa = 0
        while True:
            y = []
            for r in range(L):
                held = int.from_bytes(h(masks + (kappa + r).to_bytes(2, "little"), 640), "little")
                y.append([GAMMA1 - (held >> (20 * at) & 0xFFFFF) for at in range(256)])
            kappa += L
            w = applied(self._a, [ntt(poly) for poly in y])
            high = [[decomposed(value)[0] for value in poly] for poly in w]
            seed = h(mu + b"".join(in_bits(poly, 4) for poly in high), 48)
            c = ntt(challenge(seed))
            cs1, cs2, ct0 = (
                [inverse_ntt(times(c, poly)) for poly in held]
                for held in (self._s1, self._s2, self._t0)
            )
            z = [plus(a, b) for a, b in zip(y, cs1, strict=True)]
            rest = [minus(a, b) for a, b in zip(w, cs2, strict=True)]
            low = max(abs(decomposed(value)[1]) for poly in rest for value in poly)
            if norm(z) >= GAMMA1 - BETA or low >= GAMMA2 - BETA or norm(ct0) >= GAMMA2:
                continue
            hints = [
                [
                    at
                    for at in range(256)
                    if decomposed(rest[r][at])[0] != decomposed(rest[r][at] + ct0[r][at])[0]
                ]
                for r in range(K)
            ]
            places = [at for poly in hints for at in poly]
            if len(places) > OMEGA:
                continue
            ends = [sum(len(poly) for poly in hints[: r + 1]) for r in range(K)]
            return (
                seed
                + b"".join(in_bits([GAMMA1 - centred(v, Q) for v in poly], 20) for poly in z)
                + bytes(places).ljust(OMEGA, b"\0")
                + bytes(ends)
            )
