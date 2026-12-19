# SPDX-License-Identifier: Apache-2.0
"""Observe the private snapshot received by each synthetic writer attempt."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from mendari import Decision
from mendari.core.decision import DecisionResult
from mendari.core.replay_capture import from_attempt


@dataclass(frozen=True)
class Attempt:
    ids: tuple[str, ...] = field(repr=False)
    member: bytes = field(repr=False)
    salt: bytes = field(repr=False)
    # What the writer sent the store for this try: the member its record keeps.
    sent: bytes | None = field(repr=False, default=None)


@contextmanager
def attempts(engine: Decision) -> Iterator[list[Attempt]]:
    """Observe only the store boundary. Never patch policy, provenance or the rebuild. Each try
    is seen with the member the attempt projects (`from_attempt`) and the one the writer sent
    the store with it (`replay`), which must be the same."""
    assert engine.store is not None
    original = engine.store.record
    seen: list[Attempt] = []

    def record(result: DecisionResult, *args: Any, **kwargs: Any) -> str:
        data = from_attempt(engine.agent, result)
        seen.append(
            Attempt(
                (result.id, *(a.id for a in result.actions or ())),
                data,
                kwargs["answer"].salt,
                kwargs.get("replay"),
            )
        )
        return original(result, *args, **kwargs)

    with patch.object(engine.store, "record", record):
        yield seen
