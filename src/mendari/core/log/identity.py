# SPDX-License-Identifier: Apache-2.0
"""Public identity checks shared by the engine and registry (ADR-0039).

The migration process and each signer may have just one store's settings.
When the stores share a database, also check the other store's fixed name
and public history, including retired signing keys. No private key is read
from the database or used to sign a probe.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mendari import log_format as fmt
from mendari import settings
from mendari.core import layout as layout_catalogs
from mendari.core.db import SCHEMA_ROW, Initial, Session
from mendari.core.log import ENGINE, REGISTRY, Layout
from mendari.core.log.heads import Trusted, verifier_key
from mendari.errors import MendariError

EXPECTED = "log.expected"
INTRODUCTION = "log.root-introduction"
ACCEPTANCE = "log.acceptance"
_ORIGIN = "log.origin"
_ROOT = "log.root"
_LIMIT = fmt.MAX_INTRODUCTIONS + 1


class IdentityError(MendariError):
    """A proposed identity conflicts with the other store or cannot be checked."""


def opening_reads(peer: Layout) -> tuple[tuple[str, str], ...]:
    """Bounded public values in the Postgres opening. Only fixed schema names enter SQL."""
    return (
        (peer.events, "SELECT 'present' AS value"),
        (
            peer.settings,
            f"SELECT COALESCE(json_object_agg({peer.key}, value)::text, '{{}}') AS value "
            f"FROM {peer.settings} WHERE {peer.key} IN "
            f"('{SCHEMA_ROW}', '{_ORIGIN}', '{_ROOT}', '{EXPECTED}', '{INTRODUCTION}', "
            f"'{ACCEPTANCE}')",
        ),
        (
            peer.heads,
            f"SELECT note AS value FROM {peer.heads} ORDER BY size DESC, time DESC LIMIT 1",
        ),
        (
            peer.leaves,
            "SELECT COALESCE(json_agg(ordered)::text, '[]') AS value FROM "
            f"(SELECT leaf, introduction FROM {peer.leaves} WHERE seq IS NULL AND leaf > 0 "
            f"ORDER BY leaf LIMIT {_LIMIT}) AS ordered",
        ),
    )


def expected(key: fmt.VerifierKey, acceptance: bytes) -> str:
    """The two public keys selected at registry opening, before any head exists."""
    return json.dumps(
        [fmt.key_text(key), base64.b64encode(acceptance).decode()], separators=(",", ":")
    )


def registered(value: str) -> tuple[fmt.VerifierKey, bytes]:
    """Read a first-key commitment without treating it as a signed root."""
    if not isinstance(value, str) or len(value) > fmt.MAX_NOTE_BYTES:
        raise fmt.LogRefused(fmt.KEYS)
    try:
        named, signer = json.loads(value)
        key = fmt.read_key(named)
        acceptance = base64.b64decode(signer, validate=True)
        if len(acceptance) == 32 and value == expected(key, acceptance):
            return key, acceptance
    except (TypeError, ValueError, RecursionError):
        pass
    raise fmt.LogRefused(fmt.KEYS)


def acceptance_key(meta: Mapping[str, str]) -> bytes | None:
    """The public counter-signing key can predate log activation."""
    if ACCEPTANCE not in meta:
        return None
    value = meta[ACCEPTANCE]
    if not isinstance(value, str) or len(value) != 44:
        raise fmt.LogRefused(fmt.KEYS)
    try:
        raw = base64.b64decode(value, validate=True)
        if len(raw) == 32 and base64.b64encode(raw).decode() == value:
            return raw
    except (TypeError, ValueError):
        pass
    raise fmt.LogRefused(fmt.KEYS)


def bound(meta: Mapping[str, str]) -> tuple[fmt.VerifierKey, bytes] | None:
    """Validate the public pair and its signed introduction as one identity."""
    prior = acceptance_key(meta)
    if (_ROOT in meta) != (INTRODUCTION in meta):
        raise fmt.LogRefused(fmt.KEYS)
    if EXPECTED not in meta:
        if INTRODUCTION in meta:
            raise fmt.LogRefused(fmt.KEYS)
        return None
    first, signer = registered(meta[EXPECTED])
    if prior is not None and prior != signer:
        raise fmt.LogRefused(fmt.KEYS)
    if first.name != meta.get(_ORIGIN) or (_ROOT in meta and fmt.key_text(first) != meta[_ROOT]):
        raise fmt.LogRefused(fmt.KEYS)
    if INTRODUCTION in meta and (
        _ROOT not in meta or fmt.root_entry(meta[INTRODUCTION], signer).keys != (first,)
    ):
        raise fmt.LogRefused(fmt.KEYS)
    return first, signer


def engine_opening(db: Session, initial: Initial | None = None) -> str:
    """Check before the engine fixes its name, also on a dry run."""
    if not os.environ.get(settings.LOG_ORIGIN, "").strip():
        return settings.log_origin()
    config = settings.log_settings()
    assert config.origin is not None
    separate(db, ENGINE, config.origin, (config.key, config.next_key), initial=initial)
    return config.origin


@dataclass(frozen=True)
class _Peer:
    origin: str
    used: frozenset[bytes]


def _history(
    peer: Layout, meta: dict[str, str], newest: str | None, rows: list[dict[str, Any]]
) -> _Peer:
    origin, root = meta.get(_ORIGIN), meta.get(_ROOT)
    if not origin:
        raise IdentityError(f"the stored {peer.kind} log has no origin")
    if (root is None) != (newest is None) or (root is None and rows):
        raise IdentityError(f"the stored {peer.kind} log is missing its signing key or signed head")
    used: set[bytes] = set()
    try:
        if root is not None and newest is not None:
            if len(rows) > fmt.MAX_INTRODUCTIONS:
                raise fmt.LogRefused(fmt.TOO_LARGE)
            trusted = Trusted.read(origin, root, rows, kind=peer.kind)
            trusted.head(newest)
            used.update(key.public for key in trusted.root.keys)
            used.update(step.key.public for step in trusted.introductions)
        if peer is REGISTRY:
            prior = acceptance_key(meta)
            if prior is not None:
                used.add(prior)
            pair = bound(meta)
            if pair is not None:
                key, acceptance = pair
                used.update((key.public, acceptance))
    except fmt.LogRefused:
        raise IdentityError(
            f"the stored {peer.kind} log key history could not be verified"
        ) from None
    return _Peer(origin, frozenset(used))


def _peer(db: Session, peer: Layout, initial: Initial | None) -> _Peer | None:
    error = f"the stored {peer.kind} log metadata is incomplete"
    if initial is not None:
        anchor, metadata, newest, introductions = initial
        if not any(value is not None for value in initial):
            return None
        if not anchor or metadata is None:
            raise IdentityError(error)
        meta = json.loads(metadata)
    else:
        if not db.columns(peer.settings):
            if db.columns(peer.events) or db.columns(peer.heads) or db.columns(peer.leaves):
                raise IdentityError(error)
            return None
        if not db.columns(peer.events):
            raise IdentityError(error)
        meta = {
            row["name"]: row["value"]
            for row in db.all(
                f"SELECT {peer.key} AS name, value FROM {peer.settings} "
                f"WHERE {peer.key} IN (?, ?, ?, ?, ?, ?)",
                (SCHEMA_ROW, _ORIGIN, _ROOT, EXPECTED, INTRODUCTION, ACCEPTANCE),
            )
        }
    # The log came with engine /5 and registry /4, and each mark since keeps it. A mark this
    # release has no catalog of may keep it otherwise: refused.
    family, _, version = str(meta.get(SCHEMA_ROW)).partition("/")
    if family != f"mendari-{peer.kind}" or (db.kind, f"{family}/{version}", 0) not in (
        layout_catalogs.manifests()
    ):
        raise IdentityError(error)
    if int(version) < (5 if peer is ENGINE else 4):
        return None
    if initial is not None:
        if introductions is None:
            raise IdentityError(error)
        return _history(peer, meta, newest, json.loads(introductions))
    row = db.one(f"SELECT note FROM {peer.heads} ORDER BY size DESC, time DESC LIMIT 1")
    rows = db.all(
        f"SELECT leaf, introduction FROM {peer.leaves} WHERE seq IS NULL AND leaf > 0 "
        "ORDER BY leaf LIMIT ?",
        (_LIMIT,),
    )
    return _history(peer, meta, None if row is None else row["note"], rows)


def separate(
    db: Session,
    layout: Layout,
    origin: str,
    seeds: Sequence[bytes | None],
    *,
    initial: Initial | None = None,
    acceptance: bytes | None = None,
) -> None:
    """Refuse shared names or public keys in either order of setup and rotation."""
    peer = REGISTRY if layout is ENGINE else ENGINE
    other = _peer(db, peer, initial)
    if other is None:
        return
    if other.origin == origin:
        raise IdentityError(
            f"the {layout.kind} log needs a different origin from the stored {peer.kind} log"
        )
    keys = {verifier_key(origin, seed).public for seed in seeds if seed is not None}
    if acceptance is not None:
        keys.add(acceptance)
    if other.used & keys:
        raise IdentityError(
            f"the {layout.kind} log needs a different key from the stored {peer.kind} log"
        )
