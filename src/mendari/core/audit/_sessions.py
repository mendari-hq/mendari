# SPDX-License-Identifier: Apache-2.0
"""The session table: sign-ins, SMART launches, sessions and one-time claims, each row
keyed by a hash of what its holder brings, outside the chain."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from mendari.core import clock
from mendari.core.audit._base import _canonical, _now, break_glass_reason
from mendari.core.audit._chain import _Chain
from mendari.core.audit._schema import (
    SEALED_KINDS,
    SESSION_GROUPS,
    SESSION_PURGE_BATCH,
    SESSIONS_CHAIN,
)
from mendari.core.db import Delete, Read
from mendari.core.session_seal import SealError, seal, unseal


class _Sessions(_Chain):
    # -- the session table: sign-ins, SMART launches, sessions, one-time claims ----------------
    # Each row is keyed by sha256(kind || 0x00 || value), the value being the state, session id
    # or claim the caller holds: the table alone cannot be replayed, and a value of one kind can
    # never name a row of another (a kind is a short name without NUL). Every read, take and
    # delete is scoped to its kind. Rows expire; each put and each claim purges up to 100 expired
    # ones. Not part of the audit chain, so no operation here takes the chain's lock: a take is
    # one `DELETE ... RETURNING`, a claim one `INSERT ... ON CONFLICT`, each atomic on its own.
    # Rows of `SEALED_KINDS` are sealed under `secret` (by default the row's own value): a row
    # that does not open (another row's data, a changed byte, a row that is not sealed) is
    # deleted and read as absent, and a take of one raises `SealError` (the row is gone too).

    def smart_put(
        self,
        key: str,
        kind: str,
        data: Mapping[str, Any],
        expires_at: int,
        *,
        secret: str | None = None,
    ) -> None:
        row = _session_key(kind, key)
        stored = _sealed(row, kind, key, data, secret)
        now = int(clock.epoch_s())
        with self._db.session(exclusive=False) as db:
            # A bounded purge on the expiry index: a flood of anonymous sign-ins (each leaves a
            # ten-minute pending row) costs every later put at most this many deletes, and
            # puts still outpace the rows they add.
            db.all(
                "DELETE FROM smart_sessions WHERE key_sha256 IN (SELECT key_sha256 FROM "
                "smart_sessions WHERE expires_at <= ? ORDER BY expires_at LIMIT ?)",
                (now, SESSION_PURGE_BATCH),
            )
            db.all(
                "INSERT INTO smart_sessions (key_sha256, kind, expires_at, data) "
                "VALUES (?, ?, ?, ?)",
                (row, kind, expires_at, _canonical(stored)),
            )

    def smart_read(
        self, key: str, kind: str, *, secret: str | None = None
    ) -> tuple[dict[str, Any], int] | None:
        """A live row's data and its `expires_at` (a session's idle expiry, server/sessions.py).
        A sealed row that does not open is deleted: None, as for no row."""
        row_key = _session_key(kind, key)
        opener = _opener(kind, key, secret)
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT data, expires_at FROM smart_sessions WHERE key_sha256 = ? AND kind = ? "
                "AND expires_at > ?",
                (row_key, kind, int(clock.epoch_s())),
            )
            if row is None:
                return None
            try:
                return _opened(row_key, kind, row["data"], opener), int(row["expires_at"])
            except SealError:
                db.all(
                    "DELETE FROM smart_sessions WHERE key_sha256 = ? AND kind = ?",
                    (row_key, kind),
                )
                return None

    def smart_touch(self, key: str, kind: str, until: int) -> bool:
        """Push a live row's expiry forward to `until`, never back: concurrent touches through
        any number of instances leave the latest, and an ended row stays ended. True if moved."""
        row_key = _session_key(kind, key)
        with self._db.session(exclusive=False) as db:
            moved = db.all(
                "UPDATE smart_sessions SET expires_at = ? WHERE key_sha256 = ? AND kind = ? "
                "AND expires_at > ? AND expires_at < ? RETURNING key_sha256",
                (until, row_key, kind, int(clock.epoch_s()), until),
            )
        return bool(moved)

    def smart_replace(
        self,
        key: str,
        kind: str,
        data: Mapping[str, Any],
        expires_at: int,
        *,
        secret: str | None = None,
    ) -> bool:
        """Replace a live row's data and expiry (a person's session that now acts for another
        organization); an ended row stays ended. True if replaced."""
        row_key = _session_key(kind, key)
        stored = _sealed(row_key, kind, key, data, secret)
        with self._db.session(exclusive=False) as db:
            replaced = db.all(
                "UPDATE smart_sessions SET data = ?, expires_at = ? WHERE key_sha256 = ? "
                "AND kind = ? AND expires_at > ? RETURNING key_sha256",
                (_canonical(stored), expires_at, row_key, kind, int(clock.epoch_s())),
            )
        return bool(replaced)

    def smart_take(
        self, key: str, kind: str, *, secret: str | None = None
    ) -> dict[str, Any] | None:
        """Read and delete in one statement: a launch's or a sign-in's state works once. None
        for no live row; `SealError` for a sealed row that does not open under `secret` (a
        launch's state brought back by another browser), which is deleted all the same."""
        row_key = _session_key(kind, key)
        opener = _opener(kind, key, secret)
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "DELETE FROM smart_sessions WHERE key_sha256 = ? AND kind = ? "
                "RETURNING data, expires_at",
                (row_key, kind),
            )
        if row is None or row["expires_at"] <= int(clock.epoch_s()):
            return None
        return _opened(row_key, kind, row["data"], opener)

    def smart_delete(self, key: str, kind: str) -> None:
        """Delete this kind's row for `key` (a logout ends its own kind of session only)."""
        row_key = _session_key(kind, key)
        with self._db.session(exclusive=False) as db:
            db.all("DELETE FROM smart_sessions WHERE key_sha256 = ? AND kind = ?", (row_key, kind))

    def end_sessions(self, group: str, *, ended_by: str, reason: str) -> dict[str, Any]:
        """The break-glass (`mendari access end-sessions`): delete every row of a group's kinds
        (`SESSION_GROUPS`, or `all` of them), so the next request with one of their cookies, on
        any instance, finds none and is signed out (nothing is cached in memory). Chained in the
        same transaction as `sessions.ended` (the kinds, how many live ones ended, who and why)
        under `SESSIONS_CHAIN`. Claims (`jti`, `cds-jti`) are never touched. A member's and a
        launch's rows are sealed under their cookie, so whose they are cannot be read here: a
        whole kind."""
        if group != "all" and group not in SESSION_GROUPS:
            raise ValueError(f"end the sessions of one of {sorted(SESSION_GROUPS)} or all")
        why = break_glass_reason(reason)
        chosen = SESSION_GROUPS.values() if group == "all" else [SESSION_GROUPS[group]]
        kinds = sorted({kind for kinds in chosen for kind in kinds})
        marks = ", ".join("?" for _ in kinds)
        # The kinds' rows, locked in the opening (W's (b), ADR-0038): one a sign-in or a launch
        # holds outside the lock is `StoreBusy("row")` at once, never waited for under it. Then
        # deleted by key with the chained event, in one write sent with its COMMIT.
        reads = [
            Read(
                f"SELECT key_sha256, expires_at FROM smart_sessions WHERE kind IN ({marks})",
                tuple(kinds),
                lock=True,
            )
        ]
        with self._db.session(exclusive=True, reads=reads) as db:
            gone = db.found[0]
            now = int(clock.epoch_s())
            ended = {
                "kinds": kinds,
                "ended": sum(1 for row in gone if int(row["expires_at"]) > now),
                "ended_by": ended_by,
                "ended_at": _now(),
                "reason": why,
            }
            self._append(db, SESSIONS_CHAIN, "sessions.ended", ended)
            keys = tuple((row["key_sha256"],) for row in gone)
            db.commit_with([Delete("smart_sessions", ("key_sha256",), keys)] if keys else [], "")
        return ended

    def smart_claim(self, kind: str, value: str, expires_at: int) -> bool:
        """Claim `value` once until `expires_at` (e.g. an assertion's `jti`, or a CDS client's
        token's): True for the first claim, False while that claim lasts; an expired claim can be
        made again. One statement, so concurrent claims through any number of connections or
        instances have one winner. Each claim first deletes up to `SESSION_PURGE_BATCH` expired
        rows, as each put does: a CDS client's every call leaves a claim, which would otherwise
        stay in the table for good."""
        row_key = _session_key(kind, value)
        now = int(clock.epoch_s())
        if expires_at <= now:
            raise ValueError("a claim must expire in the future")
        with self._db.session(exclusive=False) as db:
            db.all(
                "DELETE FROM smart_sessions WHERE key_sha256 IN (SELECT key_sha256 FROM "
                "smart_sessions WHERE expires_at <= ? ORDER BY expires_at LIMIT ?)",
                (now, SESSION_PURGE_BATCH),
            )
            won = db.all(
                "INSERT INTO smart_sessions (key_sha256, kind, expires_at, data) "
                "VALUES (?, ?, ?, '{}') "
                "ON CONFLICT (key_sha256) DO UPDATE SET kind = excluded.kind, "
                "expires_at = excluded.expires_at, data = excluded.data "
                "WHERE smart_sessions.expires_at <= ? "
                "RETURNING key_sha256",
                (row_key, kind, expires_at, now),
            )
        return bool(won)


_SESSION_KIND = re.compile(r"[a-z][a-z0-9-]{0,39}")


# A bucket's start for the next request: its `tat`, or now if that has passed (GCRA's max).
def _session_key(kind: str, value: str) -> str:
    """A session-table row's key: sha256(kind || 0x00 || value). Kinds are short lowercase names
    (never a NUL), so two (kind, value) pairs share a preimage only if they are equal. A value
    is any string: one decoded from JSON (a token's `jti`) may hold a lone surrogate, which
    `surrogatepass` encodes as no valid string encodes, so the bytes of every other value, and
    so every key made before, are unchanged."""
    if not _SESSION_KIND.fullmatch(kind):
        raise ValueError(f"not a session kind: {kind!r}")
    raw = value.encode("utf-8", "surrogatepass")
    return hashlib.sha256(kind.encode() + b"\x00" + raw).hexdigest()


def _opener(kind: str, key: str, secret: str | None) -> str | None:
    """The secret a row of `kind` is sealed under (None: not a sealed kind)."""
    if kind not in SEALED_KINDS:
        return None
    if secret is None and kind == "pending":
        raise ValueError("a pending launch is sealed under its binding cookie: pass its secret")
    return key if secret is None else secret


def _sealed(
    row_key: str, kind: str, key: str, data: Mapping[str, Any], secret: str | None
) -> Mapping[str, Any]:
    """What a row stores: `data`, sealed when its kind is."""
    opener = _opener(kind, key, secret)
    if opener is None:
        return data
    return seal(data, secret=opener, kind=kind, row_key=row_key)


def _opened(row_key: str, kind: str, stored: str, opener: str | None) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(stored)
    if opener is None:
        return data
    return unseal(data, secret=opener, kind=kind, row_key=row_key)
