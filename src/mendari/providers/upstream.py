# SPDX-License-Identifier: Apache-2.0
"""The key sent to an agent's service (ADR-0037, section 3): derived from the decision, never a
new UUID, so a retry of the same call, a retry of the decision's record and a takeover of its
idempotency key all send the same key, and a service that deduplicates by it does the work
once.

`mendari-up1-` + base64url(SHA-256(`mendari-upstream-key/1`, then the length-prefixed fields:
scope, slot, purpose, run, draw)), cut to 43 characters:

- A decision uses its id as its **scope** (`scoped`). A stored evaluation job uses
  `eval:<job id>:<case>` and a keyed synchronous run uses `eval:<run id>:<case>`.
  Each case's position in the bound dataset stays fixed across attempts. Unkeyed
  evaluations use the cases' decision ids. A connection check uses `check:<id>`
  with a fresh id per check.
- **slot:** the provider's;
- **purpose:** `answer`, or `check` for a second signal (`checking`);
- **run:** the repeat's index, from 0 (`running`);
- **draw:** a counter for any further ask of the same slot, purpose and run within one scope,
  from 0.

The key is no secret: deterministic and opaque. Each run of `repeat` and each draw has its own,
so independent answers stay independent. A call made outside any scope (a probe) gets a scope
of its own, drawn at random: a new key, as before.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

PREFIX = "mendari-up1-"
LABEL = "mendari-upstream-key/1"
KEY_CHARS = 43


@dataclass
class _Scope:
    name: str
    draws: dict[tuple[str, str, int], int] = field(default_factory=dict)


_SCOPE: ContextVar[_Scope | None] = ContextVar("mendari_upstream_scope", default=None)
_RUN: ContextVar[int] = ContextVar("mendari_upstream_run", default=0)
_PURPOSE: ContextVar[str] = ContextVar("mendari_upstream_purpose", default="answer")


@contextmanager
def scoped(name: str, *, inner: bool = False) -> Iterator[None]:
    """The calls of the block are the scope `name`'s (a decision's id, an evaluation's case, a
    check), each draw counted from 0. `inner`: only where no scope is open already, so that a
    decision made for an evaluation's case keeps the case's scope."""
    if inner and _SCOPE.get() is not None:
        yield
        return
    token = _SCOPE.set(_Scope(name))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def case_scope(job_id: str, case: int) -> str:
    """One case of a stored job or a reserved evaluation, in dataset order."""
    return f"eval:{job_id}:{case}"


def check_scope(check_id: str) -> str:
    """The scope of a connection's check."""
    return f"check:{check_id}"


@contextmanager
def running(run: int) -> Iterator[None]:
    """The calls of the block are run `run` of a repeated slot (`providers/repeat.py`)."""
    token = _RUN.set(run)
    try:
        yield
    finally:
        _RUN.reset(token)


@contextmanager
def checking() -> Iterator[None]:
    """The calls of the block are a second signal's (`providers/check.py`): purpose `check`."""
    token = _PURPOSE.set("check")
    try:
        yield
    finally:
        _PURPOSE.reset(token)


def _framed(*fields: str) -> bytes:
    out = bytearray()
    for part in fields:
        raw = part.encode()
        out += len(raw).to_bytes(8, "big") + raw
    return bytes(out)


def derive(scope: str, slot: str, purpose: str, run: int, draw: int) -> str:
    """The key for one ask, from its fields."""
    digest = hashlib.sha256(_framed(LABEL, scope, slot, purpose, str(run), str(draw))).digest()
    return PREFIX + base64.urlsafe_b64encode(digest).decode().rstrip("=")[:KEY_CHARS]


def upstream_key(slot: str) -> str:
    """The key for the next ask of `slot` in this context's scope, its draw counted."""
    found = _SCOPE.get()
    if found is None:
        found = _Scope("call:" + secrets.token_hex(16))
    purpose, run = _PURPOSE.get(), _RUN.get()
    draw = found.draws.get((slot, purpose, run), 0)
    found.draws[(slot, purpose, run)] = draw + 1
    return derive(found.name, slot, purpose, run, draw)
