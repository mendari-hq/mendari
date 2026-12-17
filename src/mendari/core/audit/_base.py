# SPDX-License-Identifier: Apache-2.0
"""What every part of the audit store stands on: opening and closing the database, the marks
a protected database carries (and what they refuse), and the small helpers the parts share
(the clock, canonical JSON, a request's organization)."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from mendari.core import clock, tenancy
from mendari.core.audit._schema import (
    _CHAIN_LOCK,
    _TABLES,
    BREAK_GLASS_REASON,
    ENGINE_SCHEMA,
    KNOWN,
    PROTECTED,
    RETIRED,
    _first_rows,
    _migrate,
)
from mendari.core.canonical import canonical
from mendari.core.db import Backend as _Backend
from mendari.core.db import Read, connect, repeatable
from mendari.core.db import Session as _Session
from mendari.core.nesting import MAX_DEPTH, shallow_text, shown
from mendari.core.phi import PhiPolicy, key_id
from mendari.core.rate_buckets import RateBuckets
from mendari.errors import MendariError, WriterFenced, WritesRefused


def _now() -> str:
    return clock.utc_iso()


def _instant(stored: str) -> datetime:
    """Compare approval times as instants. Historical offsetless approvals use UTC."""
    instant = datetime.fromisoformat(stored)
    return instant if instant.utcoffset() is not None else instant.replace(tzinfo=UTC)


def break_glass_reason(reason: str) -> str:
    """Why an operator acted from the command line, on one line (`BREAK_GLASS_REASON` at most);
    a `ValueError` for none or a longer one."""
    reason = " ".join(reason.split())
    if not reason or len(reason) > BREAK_GLASS_REASON:
        raise ValueError(f"give a reason of at most {BREAK_GLASS_REASON} characters")
    return reason


def _mark(db: _Session, name: str, value: str) -> None:
    """Set a `settings` row unless it is set: the first value stays."""
    db.all(
        "INSERT INTO settings (name, value) VALUES (?, ?) ON CONFLICT (name) DO NOTHING",
        (name, value),
    )


def _later(delta: timedelta) -> str:
    """A time `delta` from now, formatted as `_now()` is (so the two compare as text)."""
    return (clock.utc_now() + delta).isoformat(timespec="milliseconds")


def _just_after(stamp: str) -> str:
    """The first time after `stamp` (a `_now()` text) that `_now()` can write: 1 ms later."""
    later = datetime.fromisoformat(stamp) + timedelta(milliseconds=1)
    return later.isoformat(timespec="milliseconds")


def _canonical(value: Any) -> str:
    """`value` as canonical JSON (`core/canonical.py`): keys sorted as the strings JSON writes,
    so what is hashed is what is kept and reads back, and a genuine record always verifies
    (AC-09)."""
    return canonical(value)


# A commitment's salt, in bytes: a note's (`_keep_note`) and a grade's (`core/written.py`).
# `verify` refuses one of any other length: moving the boundary between salt and what follows
# it keeps the commitment and changes what is shown (AC-10).
SALT_BYTES = 32


def _commitment_salt(value: Any) -> bytes | None:
    """A kept commitment's salt, None unless it is base64 of exactly `SALT_BYTES`."""
    if not isinstance(value, str):
        return None
    try:
        salt = base64.b64decode(value, validate=True)
    except ValueError:  # binascii.Error is one
        return None
    return salt if len(salt) == SALT_BYTES else None


def _parsed(text: Any) -> Any:
    """A JSON text the store kept, read for a check of it (`verify`): None, as JSON's `null`,
    for a value that is not text, is not JSON, or is nested deeper than the parser reads. A
    check that reads an object or an array finds none there, and fails: what it cannot read,
    it never accounts for."""
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


# The keys at the root of a decision's record that only the store reads (ADR-0040): the facts an
# offline replay takes and the format that says they are there. They are hashed with the record
# and never shown: `_record` drops them, and a check of the kept bytes reads the text itself.
STORE_ONLY = ("policy_replay", "record_format")


def _record(text: str) -> Any:
    """A decision's record as its row keeps it, for everything that reads one to show it or to
    decide by it: a record kept before inputs were bounded in depth (`core/nesting.py`) may
    hold an input no renderer takes, and reads with that input down to the bound (one level
    more for the record around it: an input within the bound reads whole), whatever its depth
    (as `nesting.loads` reads it, with one whole parse: a text the parser gives up on is then
    cut as a text, `shallow_text`). What only the store reads (`STORE_ONLY`) is left out, so the
    value read does not hash to the digest its event chained. The chain's own check parses the
    row itself (`_verify.py`): a record's hash is of what was kept.

    The keys are dropped before the bound is looked for, so its walk never meets the member,
    which is the record's largest part; the walk works on each part apart, so what is shown is
    what reading the record whole and then dropping the keys shows."""
    brackets = text.count("[") + text.count("{")
    try:
        record = json.loads(text)
    except RecursionError:
        record = json.loads(shallow_text(text, MAX_DEPTH + 1))
    if isinstance(record, dict):
        for key in STORE_ONLY:
            record.pop(key, None)
    return shown(record, MAX_DEPTH + 1) if brackets > MAX_DEPTH + 1 else record


class _Base(RateBuckets):
    def __init__(
        self,
        target: str | Path,
        *,
        migrate_url: str | None = None,
        phi: PhiPolicy | None = None,
        marks: bool = True,
        read_only: bool = False,
        migrate: bool = False,
    ):
        """`target` is a SQLite path (or ":memory:") or a postgres:// / postgresql:// URL.

        `migrate_url` is an optional direct (unpooled) Postgres URL used only for schema setup.
        `phi` is how inputs are kept (`core/phi.py`; default: as the agent says). `marks`
        (default): opening marks the database with this store's PHI mode and keys (`_protected`);
        a read-only tool passes False and only reads the marks. `read_only` opens an existing
        Mendari database and writes nothing to it, not even a mark (`core/db.py`). Every open
        checks the schema's baseline first (`ENGINE_SCHEMA`): a database a pre-release or a
        newer Mendari made is refused before anything is read. Every event names its
        organization, whoever opens the database (`_bound`).

        `migrate` brings a store an older release made up to this one's schema (ADR-0028: only
        a named step does, `mendari migrate` or the site's, never a server). Without it such
        a store is opened to read only: nothing is written to it, not even a mark, and every
        write raises `NotMigrated` (`writes_refused`).
        """
        self.phi = phi or PhiPolicy()
        self.read_only = read_only
        self._db: _Backend = connect(
            str(target),
            schema=_TABLES,
            migration=_migrate,
            lock_key=_CHAIN_LOCK,
            baseline=ENGINE_SCHEMA,
            migrate_url=migrate_url,
            read_only=read_only,
            migrate=migrate,
            first_rows=_first_rows,
            times_lock=True,  # the chain's lock: the access line's and the histogram's
        )
        self.path = str(target) if self._db.kind == "sqlite" else None
        if read_only or self._db.refusal is not None:
            marks = False
        # environment -> (the CapabilityStatement version served, since when): capability_since
        self._capability_since: dict[str, tuple[str, str]] = {}
        self._hash_epoch: str | None = None  # the hash key id this process last recorded under
        self.protected = self._protected(marks)

    def _protected_on(self, db: _Session, marks: bool = True) -> str | None:
        if marks and self.phi.mode != "off":
            _mark(db, PROTECTED, self.phi.mode)
        if marks and self.phi.mode == "encrypt":
            for known in sorted(self.phi.ring_ids):
                _mark(db, KNOWN + known, _now())
        found = db.one("SELECT value FROM settings WHERE name = ?", (PROTECTED,))
        return None if found is None else str(found["value"])

    def _protected(self, marks: bool = True) -> str | None:
        """The PHI mode that first protected this database (`hash` or `encrypt`), marking it now
        (with `marks`) if this store's mode is one; None while only mode `off` has opened it. A
        store under `encrypt` also marks each key it holds as known."""
        with repeatable(), self._db.session(exclusive=False) as db:
            return self._protected_on(db, marks=marks)

    def ready_to_keep(self) -> None:
        """Whether this store may keep what a decision brings: not under `off` in a protected
        database (`refuse_plaintext`), nor under `encrypt` with a key a rotation retired
        (`_refuse_retired`). The server checks at startup; a decision before any provider runs;
        each write again, in its own transaction."""
        self.refuse_plaintext()
        if self.phi.mode == "encrypt" and self._db.select(self._retirement_read()):
            raise self._retired()

    def _retirement_read(self) -> Read:
        return Read("SELECT name FROM settings WHERE name = ?", (RETIRED + key_id(self.phi.key),))

    def _refuse_retired(self, db: _Session) -> None:
        """Under `encrypt`, nothing is sealed with a key a rotation moved values off: a deployment
        still on the previous key, once the rotation began, refuses instead of sealing what the
        rotation would leave behind."""
        if self.phi.mode != "encrypt":
            return
        read = self._retirement_read()
        if db.one(read.sql, read.params):
            raise self._retired()

    def _retired(self) -> MendariError:
        """The refusal of a write that would seal under this deployment's key, which a rotation
        retired (`_refuse_retired`)."""
        return MendariError(
            f"This deployment's PHI key {key_id(self.phi.key)} was retired by a key rotation: "
            "deploy the current MENDARI_PHI_KEY (the retired one belongs in "
            "MENDARI_PHI_READ_KEYS)."
        )

    def _refuse_plaintext(self, db: _Session) -> None:
        """`refuse_plaintext` in the caller's transaction: the database's mark read there, never
        written (under `off` nothing marks it), so a session under the chain's lock writes no
        `settings` row of the open's (`PROTECTED`, `KNOWN`)."""
        if self.phi.mode != "off":
            return
        if self.protected is None:
            found = db.one("SELECT value FROM settings WHERE name = ?", (PROTECTED,))
            self._refuse_marked(None if found is None else str(found["value"]))
        else:
            self._refuse_marked(None)

    def _refuse_marked(self, protected: str | None) -> None:
        """`_refuse_plaintext` with the database's mark already read in the caller's transaction
        (`protected`: its value, None for none): remembered while none was, and a write under
        mode `off` refused once one is."""
        if self.phi.mode != "off":
            return
        if self.protected is None:
            self.protected = protected
        if self.protected:
            raise MendariError(
                f"This database is protected (first kept under PHI mode {self.protected}): run "
                "with the deployment's PHI mode, hash or encrypt, and its keys. A protected "
                "database never takes plaintext again."
            )

    def refuse_plaintext(self) -> None:
        """Mode `off` keeps no input text (an input in its record, a note) in a database a
        protected mode kept: the server refuses to start so, and a decision or a write here
        refuses before it begins. Until the mark is set, each check reads it again (another
        process may set it)."""
        if self.phi.mode != "off":
            return
        self._refuse_marked(self._protected() if self.protected is None else None)

    @property
    def backend(self) -> str:
        return self._db.kind

    @property
    def store_name(self) -> str:
        """The store's name as its mark gives it (`mendari-engine`)."""
        return self._db.baseline.name

    @property
    def writes_refused(self) -> WritesRefused | None:
        """Why this store writes nothing (ADR-0028), None while it may: an older schema this
        process was not told to migrate (`NotMigrated`), or a newer release's fence met since
        (`WriterFenced`)."""
        return self._db.refusal

    @property
    def migrated(self) -> tuple[int, int] | None:
        """The versions this open migrated the store from and to, None when it migrated none."""
        return self._db.migrated

    def on_fenced(self, callback: Callable[[WriterFenced], None]) -> None:
        """Call `callback` once, when the database first fences this store (the server's
        security log line, `writer.fenced`)."""
        self._db.on_fenced = callback

    def check_writable(self) -> None:
        """Raise the refusal this store writes nothing under, if any: for work that would be
        spent before a write it could not make (a decision, before any provider sees the case)."""
        if self.read_only:
            raise MendariError("this database was opened read-only: nothing is written to it")
        if self._db.refusal is not None:
            raise self._db.refusal

    def ping(self, timeout_s: float) -> None:
        """One read of the schema's mark, bounded by `timeout_s` (the readiness route, LP-21):
        it proves this store's schema answers, where `SELECT 1` would pass on an empty file or
        another database, and that it is still this release's (ADR-0028): a store under a
        refusal, or marked by another version since it opened, raises the refusal (readiness
        says which). Raises whatever the database raised; creates and writes nothing."""
        self._db.check_mark(timeout_s)

    def close(self) -> None:
        self._db.close()


def _scope() -> tuple[str, tuple[str, ...]]:
    """The SQL condition (on the table aliased `d`) that keeps a query to the organization this
    request acts for; nothing in open mode."""
    org = tenancy.current()
    if org is None:
        return "1 = 1", ()
    return "d.org = ?", (org,)


def _key(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _sha(value: Any) -> str:
    return _sha_of_canonical(_canonical(value))


def _sha_of_canonical(text: str) -> str:
    """`_sha` of a value whose canonical text (`_canonical`) the caller already has: a record
    serialised once, for its row and its hash alike."""
    return hashlib.sha256(text.encode()).hexdigest()
