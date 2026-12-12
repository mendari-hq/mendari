# SPDX-License-Identifier: Apache-2.0
"""The one-machine site's read-only probe and local upgrade record.

Mounted into *each* image by mendari-site, including released images that have no
machine-readable migration command. Only the probe sees the deployment environment.
The file commands have no network and run as the owner of the site's files.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SITE = Path(__file__).resolve().parent
BACKUPS = SITE / "backups"
NOTE = BACKUPS / ".upgrade"
PENDING = BACKUPS / ".upgrade-pending"


class Refused(Exception):
    pass


def observed(db: Any, schema: Any) -> int:
    """A mark newer than this image is a definite refusal, distinct from a failed probe."""
    anchor = db.columns(schema.anchor)
    meta = db.columns(schema.table)
    if not anchor and not meta:
        return 0
    if anchor and meta:
        row = db.one(f"SELECT value FROM {schema.table} WHERE {schema.key} = ?", ("schema",))
        if row and re.fullmatch(rf"{schema.name}/[1-9][0-9]{{0,8}}", str(row["value"])):
            return int(row["value"].split("/")[1])
    raise Refused(f"incomplete or invalid {schema.name} store")


def probe(name: str = "") -> None:
    """Read the actual Compose target in one bounded, read-only snapshot.

    Check the release's own migration preconditions too, without opening for write.
    Never treat a database error, or an exception in the release's check, as a verdict.
    """
    import psycopg
    from psycopg.rows import dict_row

    from mendari import __version__
    from mendari.core import audit
    from mendari.core.db import PostgresSession, check_baseline
    from mendari.hub.registry import REGISTRY_SCHEMA

    target = os.environ["DATABASE_URL"]
    url = urlsplit(target)
    live = url.path.removeprefix("/")
    if url.scheme not in {"postgres", "postgresql"} or not live:
        raise Refused("not the site's database URL")
    if not name:
        name = live
    if name != live:
        if not re.fullmatch("mendari_restore_[0-9]+", name):
            raise Refused("invalid database name")
        target = url._replace(path="/" + name).geturl()
    schemas = (audit.ENGINE_SCHEMA, REGISTRY_SCHEMA)
    with psycopg.connect(
        target, row_factory=dict_row, connect_timeout=15, prepare_threshold=None
    ) as connection:
        connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        connection.read_only = True
        connection.execute("SET LOCAL statement_timeout = '30s'")
        connection.execute("SET LOCAL lock_timeout = '5s'")
        db = PostgresSession(connection)
        identity = db.one(
            "SELECT system_identifier, oid FROM pg_control_system(), pg_database "
            "WHERE datname = current_database() AND datname = ? AND NOT pg_is_in_recovery()",
            (name,),
        )
        if not identity:
            raise Refused("cannot establish the database identity")
        key = f"{identity['system_identifier']}-{identity['oid']}"
        engine, registry = (observed(db, schema) for schema in schemas)
        if not engine:
            raise Refused("no engine store in the site's database")
        writes = (schemas[0].version, schemas[1].version)
        compatible = engine <= writes[0] and registry <= writes[1]
        if compatible:
            for schema in schemas:
                check_baseline(db, schema)

    # 0.2.0 and earlier predate the named migration. Their own check_baseline
    # above validates both stores and they only know the first marks.
    if compatible and __version__ not in {"0.1.0", "0.1.1", "0.1.2", "0.2.0"}:
        from mendari.core.migration import migrate_database
        from mendari.errors import MendariError

        try:
            states = migrate_database(target, check=True)
        except MendariError as error:
            raise Refused(str(error)) from None
        if [(s.name, s.found, s.current, s.migrated) for s in states] != [
            (schemas[0].name, engine, writes[0], False),
            (schemas[1].name, registry or None, writes[1], False),
        ]:
            raise Refused("the stores changed during the check")
    # Only releases before engine /5 have no log. An error asking a modern
    # image to reopen its log must never allow a restore to forget its name.
    log = "none"
    if writes[0] >= 5:
        log = "fresh" if engine < audit.LOG_OPENED_AT else "keep"
    # Fixed fields only. 0 denotes an absent optional registry, never a writer mark.
    print("site/1", key, engine, registry, *writes, log)


def sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def digest(path: Path, *, saving: bool) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise Refused("the upgrade backup is empty or not a regular file")
        if saving:
            os.fsync(fd)
        return hashlib.file_digest(handle, "sha256").hexdigest()


def record(
    action: str,
    source: str,
    source_id: str,
    target: str,
    target_id: str,
    database: str,
    before: str,
    after: str,
    backup: str,
) -> None:
    if not re.fullmatch(r"mendari-[0-9]{8}T[0-9]{6}Z\.dump", backup):
        raise Refused("invalid upgrade backup name")
    if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", value) for value in (source_id, target_id)):
        raise Refused("invalid image identity")
    if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9:./_@-]+", ref) for ref in (source, target)):
        raise Refused("invalid image reference")
    checksum = digest(BACKUPS / backup, saving=action == "prepare")
    # Keep the three original fields for operators and the jobs' retention rule.
    expected = (
        f"from={source}\nto={target}\nbackup={backup}\nformat=1\n"
        f"from_id={source_id}\nto_id={target_id}\ndatabase={database}\n"
        f"before={before}\nafter={after}\nsha256={checksum}\n"
    ).encode("ascii")
    if action == "prepare":
        # Flush the dump and the settings the migration will use, then publish
        # the note atomically. A pending link also prevents another prepare.
        sync(SITE / ".env")
        sync(SITE)
        fd, temp = tempfile.mkstemp(dir=BACKUPS, prefix=".upgrade.")
        staged = Path(temp)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(expected)
                handle.flush()
                os.fsync(handle.fileno())
            os.link(staged, PENDING)
            os.replace(staged, NOTE)
            sync(BACKUPS)
        finally:
            staged.unlink(missing_ok=True)
        return
    for path in (NOTE, PENDING) if action in {"resume", "finish"} else (NOTE,):
        if path.is_symlink() or not path.is_file() or path.stat().st_size != len(expected):
            raise Refused("missing or invalid upgrade record")
        if path.read_bytes() != expected:
            raise Refused("the images, database, marks or backup differ from the upgrade record")
    if action == "resume":
        # A prior attempt might have been interrupted at the directory sync.
        sync(BACKUPS)
    if action == "finish":
        # .env must name the new image durably before a normal start is allowed.
        sync(SITE / ".env")
        sync(SITE)
        PENDING.unlink()
        sync(BACKUPS)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "probe":
            probe(*sys.argv[2:])
        elif sys.argv[1] in {"prepare", "resume", "verify", "finish"}:
            record(*sys.argv[1:])
            print("site-record/1", sys.argv[1])
        else:
            raise Refused("unknown upgrade operation")
    except Refused as error:
        sys.exit(f"site upgrade: {error}")
    except Exception as error:
        # A driver's exception may contain the connection string.
        sys.exit(f"site upgrade: check failed ({type(error).__name__})")
