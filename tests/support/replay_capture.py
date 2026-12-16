# SPDX-License-Identifier: Apache-2.0
"""Observe each synthetic attempt outside the writer. Used only with one local decision."""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from mendari import AuditStore, Decision
from mendari.core import decision
from mendari.core.audit import StopsMoved
from mendari.core.decision import DecisionResult
from mendari.core.replay_capture import Basis, capture


@dataclass(frozen=True)
class Attempt:
    ids: tuple[str, ...] = field(repr=False)
    member: bytes = field(repr=False)
    salt: bytes = field(repr=False)


@contextmanager
def attempts(engine: Decision) -> Iterator[list[Attempt]]:
    """Keep the actual checked proposals and stop inputs briefly for each trial write.

    The observer never consults the store to infer what happened. The writer sees its original
    result, store inputs and salt. The detached member is test evidence only.
    """
    assert engine.store is not None
    original = engine.store.record
    policed = decision._policed
    pre = decision.pre_policy
    move = decision.Basis.moved
    verified = None
    unread = False
    operator = False
    seen: list[Attempt] = []
    last: dict[str, Any] = {}

    def observe(*args: Any, **kwargs: Any) -> Any:
        nonlocal last
        last = dict(inspect.signature(policed).bind(*args, **kwargs).arguments)
        return policed(*args, **kwargs)

    def before(*args: Any, **kwargs: Any) -> Any:
        nonlocal last
        last = dict(inspect.signature(pre).bind(*args, **kwargs).arguments)
        return pre(*args, **kwargs)

    def observe_move(basis: decision.Basis, moved: StopsMoved, store: AuditStore) -> None:
        nonlocal verified, operator
        move(basis, moved, store)
        if moved.approval_moved:
            # Only the effective override returned by the scoped store lookup is verified.
            # A callback returning a plausible id does not supply that proof.
            verified = basis.governance
        if moved.hold is not None:
            operator = True

    def record(result: DecisionResult, *args: Any, **kwargs: Any) -> str:
        nonlocal unread, operator
        assert last
        hold = last.get("hold_read")
        if not seen:
            unread = hold == decision.HOLD_UNREAD
            operator = bool(hold) and not unread
        override = last.get("governance")
        basis = Basis(
            shadow=last.get("shadow", result.held_from is not None),
            holds=(*(("unavailable",) if unread else ()), *(("operator",) if operator else ())),
            origin=tuple(
                dict.fromkeys(
                    "unapproved"
                    if value == decision.UNAPPROVED
                    else "unavailable"
                    if value == decision.APPROVAL_UNREAD
                    else "unknown"
                    for value in last.get("origin_holds", ())
                )
            ),
            rejections=len(last.get("problems", ())),
            governance=None
            if override is None
            else "stored"
            if verified is override
            else "fixed"
            if engine.governance is not None
            else "external",
            quota=last.get("over_quota", False),
        )
        data = capture(engine.agent, result, basis=basis, checked=last.get("checked", ()))
        seen.append(
            Attempt((result.id, *(a.id for a in result.actions or ())), data, kwargs["answer"].salt)
        )
        return original(result, *args, **kwargs)

    with (
        patch.object(decision, "_policed", observe),
        patch.object(decision, "pre_policy", before),
        patch.object(decision.Basis, "moved", observe_move),
        patch.object(engine.store, "record", record),
    ):
        yield seen
