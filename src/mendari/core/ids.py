# SPDX-License-Identifier: Apache-2.0
"""What the engine draws at random where a record keeps it: ids, salts and nonces, and the
wait before a refused write is tried again (ADR-0031).

Each is the operating system's randomness, as it was: `uuid.uuid4`, `secrets.token_hex`,
`secrets.token_bytes`, and a wait drawn evenly. Under `seeded` (a block: a simulation's, a
test's) every one is drawn from one source the seed fixes, so the same work writes the same
bytes each time it runs: the same decision ids, the same note salts and their commitments, the
same nonces under each sealed value, and so the same chain. A seed holds in the context that
set it and in its copies, never in another thread's.

Only what a record keeps is drawn here. A credential (an API key, a session's or a machine's
token) keeps its own source, which no seed reaches.
"""

from __future__ import annotations

import random
import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_SEEDED: ContextVar[random.Random | None] = ContextVar("mendari_ids", default=None)


@contextmanager
def seeded(seed: int) -> Iterator[None]:
    """Every draw of the block, in this context and its copies, comes from one source that
    `seed` fixes, in the order the draws are made. Never outside a test or a simulation: what
    a seed fixes can be found again by whoever knows it."""
    token = _SEEDED.set(random.Random(seed))
    try:
        yield
    finally:
        _SEEDED.reset(token)


def uuid4() -> uuid.UUID:
    """A random UUID (version 4)."""
    source = _SEEDED.get()
    if source is None:
        return uuid.uuid4()
    return uuid.UUID(int=source.getrandbits(128), version=4)


def token_bytes(nbytes: int) -> bytes:
    """`nbytes` random bytes: a salt, a nonce."""
    source = _SEEDED.get()
    return secrets.token_bytes(nbytes) if source is None else source.randbytes(nbytes)


def token_hex(nbytes: int) -> str:
    """`nbytes` random bytes, as hexadecimal text: a short id."""
    return token_bytes(nbytes).hex()


def jitter(most: float) -> float:
    """A wait drawn evenly from 0 to `most` seconds: work refused together does not come back
    together."""
    source = _SEEDED.get()
    return random.uniform(0.0, most) if source is None else source.uniform(0.0, most)
