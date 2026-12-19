# SPDX-License-Identifier: Apache-2.0
"""The one-machine site's read-only probe and local upgrade record.

Mounted into *each* image by mendari-site, including released images that have no
machine-readable migration command. Only the probe sees the deployment environment.
The file commands have no network and run as the owner of the site's files.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SITE = Path(__file__).resolve().parent
BACKUPS = SITE / "backups"
NOTE = BACKUPS / ".upgrade"
PENDING = BACKUPS / ".upgrade-pending"


class Refused(Exception):
    pass


def public(values: Mapping[str, str], name: str) -> bytes | None:
    """Read the same Ed25519 seeds in a release that predates either log."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    raw = values.get(name, "").strip()
    if not raw:
        return None
    try:
        key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(raw, validate=True))
    except ValueError:
        raise Refused(f"invalid key in {name}") from None
    return key.public_key().public_bytes_raw()


def commitment(role: str, *parts: bytes | str | None) -> str:
    """Domain and position separate current, next and acceptance public keys."""
    if not any(parts):
        return "-"
    fields = [p.hex() if isinstance(p, bytes) else p for p in parts]
    return hashlib.sha256(json.dumps([role, *fields]).encode()).hexdigest()


def commitments(values: Mapping[str, str]) -> tuple[str, str]:
    # An older installation may need the engine's key or name added. Bind
    # those independently so adding one cannot authorize changing the other.
    keys = commitment(
        "engine", public(values, "MENDARI_LOG_KEY"), public(values, "MENDARI_LOG_NEXT_KEY")
    )
    origin = commitment("origin", values.get("MENDARI_LOG_ORIGIN", "").strip())
    registry = commitment(
        "registry",
        values.get("MENDARI_REGISTRY_LOG_ORIGIN", "").strip(),
        public(values, "MENDARI_REGISTRY_LOG_KEY"),
        public(values, "MENDARI_REGISTRY_LOG_NEXT_KEY"),
        public(values, "MENDARI_REGISTRY_SIGNING_KEY"),
    )
    return f"{keys}.{origin}", registry


def request_identity(values: Mapping[str, str]) -> str:
    """A key change invalidates the fingerprints used to reconcile outstanding requests."""
    return commitment("input-hash", values.get("MENDARI_INPUT_HASH_KEY", "").strip())


def file_settings() -> dict[str, str]:
    from mendari.install import parse

    return parse((SITE / ".env").read_text(encoding="utf-8"))


def check_identities(db: Any, engine: int, registry: int) -> None:
    """Before a switch, compare the configured signers with the active public history.

    A released image checks only the log formats it understands. No signature
    is requested. A pending rotation may still have the active key in NEXT.
    """
    if engine >= 5:
        check_log(db, registry=False)
    if registry >= 4:
        check_log(db, registry=True)


def check_log(db: Any, *, registry: bool) -> None:
    from mendari import log_format as fmt
    from mendari.core.log.heads import Trusted

    prefix, table, key, log = (
        ("MENDARI_REGISTRY_LOG_", "hub_meta", "key", "hub_log")
        if registry
        else ("MENDARI_LOG_", "settings", "name", "log")
    )
    meta = {
        row["name"]: row["value"]
        for row in db.all(
            f"SELECT {key} AS name, value FROM {table} WHERE {key} IN "
            "('log.origin','log.root','log.expected','log.root-introduction','log.acceptance')"
        )
    }
    origin = meta.get("log.origin")
    named = os.environ.get(prefix + "ORIGIN", "").strip()
    current = public(os.environ, prefix + "KEY")
    following = public(os.environ, prefix + "NEXT_KEY")
    if not origin or ((named or current) and named != origin):
        raise Refused(f"{prefix}ORIGIN does not match the stored log")
    head = db.one(
        f"SELECT size, time, root, note FROM {log}_heads ORDER BY size DESC, time DESC LIMIT 1"
    )
    root = meta.get("log.root")
    if (root is None) != (head is None):
        raise Refused(f"incomplete {log} signing history")
    if registry:
        from mendari.core.log import identity

        acceptance = public(os.environ, "MENDARI_REGISTRY_SIGNING_KEY")
        pair = identity.bound(meta)
        if identity.acceptance_key(meta) not in (None, acceptance) or (
            pair and (pair[1] != acceptance or (root is None and pair[0].public != current))
        ):
            raise Refused("registry signing keys differ from the stored commitments")
    if head is None:
        return
    assert root is not None  # The paired presence check above already refused a missing root.
    rows = db.all(
        f"SELECT leaf, introduction FROM {log}_leaves WHERE seq IS NULL AND leaf > 0 "
        "ORDER BY leaf LIMIT ?",
        (fmt.MAX_INTRODUCTIONS + 1,),
    )
    if len(rows) > fmt.MAX_INTRODUCTIONS:
        raise Refused("too many log key introductions")
    # 0.5.0's Trusted.read has no kind argument.
    trusted = (
        Trusted.read(origin, root, rows, kind=fmt.REGISTRY_LOG)
        if registry
        else Trusted.read(origin, root, rows)
    )
    signed = trusted.head(head["note"])
    if (signed.size, signed.time, signed.root) != (head["size"], head["time"], head["root"]):
        raise Refused(f"inconsistent {log} signing history")
    if not current or not all(k.public in (current, following) for k in trusted.entry.keys):
        raise Refused(f"{prefix}KEY does not match the signed log")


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


def registry_history(db: Any, mark: int) -> str:
    """Only a positively unsigned history permits replacing a registry.

    Inspect evidence even on a site that no longer configures a signer. Older
    images can read these fixed columns without interpreting a newer log.
    """
    tables = ("hub_log_heads", "hub_log_leaves", "hub_log_tiles", "hub_log_walked")
    if mark < 4:
        if any(db.columns(table) for table in tables):
            return "unknown"
        if mark and db.one("SELECT 1 FROM hub_meta WHERE key LIKE ? LIMIT 1", ("log.%",)):
            return "unknown"
        return "unsigned"
    if mark != 4 or not all(db.columns(table) for table in tables):
        return "unknown"
    if (
        db.one("SELECT 1 FROM hub_log_heads LIMIT 1")
        or db.one("SELECT 1 FROM hub_meta WHERE key IN ('log.root','log.root-introduction')")
        or db.one("SELECT 1 FROM hub_log_leaves WHERE leaf > 0 AND seq IS NULL LIMIT 1")
    ):
        return "signed"
    # log.expected is a pre-signing commitment, never proof of a signed head.
    if not db.one("SELECT 1 FROM hub_meta WHERE key = 'log.origin' AND value <> ''") or not db.one(
        "SELECT 1 FROM hub_log_leaves WHERE leaf = 0 AND seq >= 0"
    ):
        return "unknown"
    return "unsigned"


@contextmanager
def snapshot(name: str = "") -> Iterator[tuple[Any, str, str, bool]]:
    """A bounded, read-only snapshot of the site's live database or its staged copy."""
    import psycopg
    from psycopg.rows import dict_row

    from mendari.core.db import PostgresSession

    target = os.environ["DATABASE_URL"]
    url = urlsplit(target)
    live = url.path.removeprefix("/")
    if url.scheme not in {"postgres", "postgresql"} or not live:
        raise Refused("not the site's database URL")
    if not name:
        name = live
    if name != live:
        if not re.fullmatch("mendari_(?:restore|before)_[0-9]+", name):
            raise Refused("invalid database name")
        target = url._replace(path="/" + name).geturl()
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
        yield db, key, target, name == live


def check_earlier_sources(db: Any, engine: int, registry: int, writes: tuple[int, int]) -> None:
    """Older migration checks may omit the one-time scan of the two source histories."""
    needs_engine = engine < 5 <= writes[0]
    needs_registry = 0 < registry < 4 <= writes[1]
    if not (needs_engine or needs_registry):
        return
    from mendari.core import migration
    from mendari.errors import MendariError

    if getattr(migration, "PREFLIGHT_LOG_SOURCES", False):
        return
    try:
        if needs_engine:
            from mendari.core.audit._schema import _refuse_unleafable

            _refuse_unleafable(db)
        if needs_registry:
            from mendari.hub.publications import at_opening

            at_opening(db)
    except MendariError as error:
        raise Refused(str(error)) from None


def probe(name: str = "") -> None:
    """Check the release's own migration preconditions too, without opening for write.
    Never treat a database error, or an exception in the release's check, as a verdict.
    """
    from mendari import __version__
    from mendari.core import audit
    from mendari.core.db import check_baseline
    from mendari.hub.registry import REGISTRY_SCHEMA

    schemas = (audit.ENGINE_SCHEMA, REGISTRY_SCHEMA)
    with snapshot(name) as (db, key, target, live):
        engine, registry = (observed(db, schema) for schema in schemas)
        if not engine:
            raise Refused("no engine store in the site's database")
        writes = (schemas[0].version, schemas[1].version)
        history = registry_history(db, registry)
        compatible = engine <= writes[0] and registry <= writes[1]
        if compatible:
            for schema in schemas:
                check_baseline(db, schema)
            if live:
                check_identities(db, engine, registry)
            elif registry >= 4:
                # The engine reopens under a fresh name. The registry keeps
                # its origin across a restore, even before the first signature.
                check_log(db, registry=True)
            check_earlier_sources(db, engine, registry, writes)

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
    print(
        "site/3",
        key,
        engine,
        registry,
        *writes,
        log,
        *commitments(os.environ),
        history,
        __version__,
        request_identity(os.environ),
    )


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


def read_record(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused("invalid site record")
        content = handle.read(8193)
    if not 0 < len(content) <= 8192:
        raise Refused("invalid site record size")
    return content


def publish(path: Path, content: bytes, *, replace: bool = False) -> None:
    """An exclusive, durable publication unless replacing a verified prior note."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    staged = Path(temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(staged, path)
        else:
            os.link(staged, path)
        sync(path.parent)
    finally:
        staged.unlink(missing_ok=True)


def prior_note(*, save: bool) -> str:
    try:
        previous = read_record(NOTE)
    except FileNotFoundError:
        return "-"
    key = hashlib.sha256(previous).hexdigest()
    archive = BACKUPS / (".upgrade-prior-" + key)
    if save and not archive.exists():
        publish(archive, previous)
    if read_record(archive) != previous:
        raise Refused("the prior upgrade note differs from its saved copy")
    return key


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
    engine_log: str,
    registry_log: str,
    seen: str,
    source_version: str,
    target_version: str,
    request: str,
    retry_cut: str = "",
) -> None:
    draining = backup == "-"
    if action == "drain" and (not draining or retry_cut != "forward"):
        raise Refused("invalid retry drain")
    if draining:
        if action not in {"drain", "check", "resume"} or seen != before:
            raise Refused("no stopped backup for this upgrade")
    elif not re.fullmatch(r"mendari-[0-9]{8}T[0-9]{6}Z\.dump", backup):
        raise Refused("invalid upgrade backup name")
    if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", value) for value in (source_id, target_id)):
        raise Refused("invalid image identity")
    if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9:./_@-]+", ref) for ref in (source, target)):
        raise Refused("invalid image reference")
    values = file_settings()
    if commitments(values) != (engine_log, registry_log) or request_identity(values) != request:
        raise Refused("the log or input key identities differ from the settings used by Compose")
    installed = values.get("MENDARI_IMAGE")
    if installed == target:
        if (
            draining
            or action in {"prepare", "renew"}
            or seen != after
            or values.get("MENDARI_IMAGE_PREVIOUS") != source
        ):
            raise Refused("the recorded image switch does not match this upgrade")
    elif installed != source or action == "finish":
        raise Refused("the installed image differs from the upgrade record")
    writing = action in {"drain", "prepare", "renew"}
    checksum = "-" if draining else digest(BACKUPS / backup, saving=writing)
    contents = b""
    if writing and seen != before:
        raise Refused("the database changed before the upgrade backup")
    if writing and action != "renew":
        prior = prior_note(save=True)
    else:
        # A renewal keeps the prior note of the record it replaces.
        contents = read_record(NOTE if action == "verify" else PENDING)
        tail = re.search(rb"\nprior=(-|[a-f0-9]{64})\n\Z", contents)
        if not tail:
            raise Refused("missing or invalid upgrade record")
        prior = tail[1].decode("ascii")
    # Format 2 was only ever published for a change of mark. It cannot
    # attest to a stopped backup on a same-mark retry cutover.
    legacy = before != after and b"\nformat=2\n" in contents

    def evidence(name: str, sha256: str, legacy: bool = legacy and not writing) -> bytes:
        versions = ""
        if not legacy:
            versions = f"from_version={source_version}\nto_version={target_version}\n"
            versions += f"input_hash={request}\n"
        # Keep the first three fields for operators and the jobs' retention rule.
        return (
            f"from={source}\nto={target}\nbackup={name}\nformat={2 if legacy else 3}\n"
            f"from_id={source_id}\nto_id={target_id}\ndatabase={database}\n"
            f"before={before}\nafter={after}\nsha256={sha256}\n"
            f"engine_log={engine_log}\nregistry_log={registry_log}\n{versions}prior={prior}\n"
        ).encode("ascii")

    def renewal_of(record: bytes) -> str | None:
        """The backup a record of this same upgrade names, verified, if not this one."""
        found = re.search(rb"\nbackup=(mendari-[0-9]{8}T[0-9]{6}Z\.dump)\n", record)
        if before == after or not found or found[1].decode("ascii") == backup:
            return None
        name = found[1].decode("ascii")
        try:
            sha256 = digest(BACKUPS / name, saving=False)
        except (OSError, Refused):
            return None
        return (
            name
            if record in (evidence(name, sha256, False), evidence(name, sha256, True))
            else None
        )

    expected = evidence(backup, checksum)
    if action == "renew":
        # A resume that finds the old marks never reuses a backup: anything may have written
        # since. The record it replaces must still verify against its own backup, which stays.
        if not renewal_of(contents) or read_record(NOTE) != contents:
            raise Refused("the pending upgrade record differs from its backup or note")
        sync(SITE / ".env")
        sync(SITE)
        # The note first: a cut before the pending record is replaced leaves the old one,
        # and the next resume renews again.
        publish(NOTE, expected, replace=True)
        publish(PENDING, expected, replace=True)
        return
    if writing:
        # A retry cut fences every ordinary start *before* the first stop.
        # Only the same operation may advance it to a pinned stopped dump.
        replace = action == "prepare" and retry_cut == "forward"
        if replace and read_record(PENDING) != evidence("-", "-"):
            raise Refused("the pending drain changed before the upgrade backup")
        sync(SITE / ".env")
        sync(SITE)
        publish(PENDING, expected, replace=replace)
        if prior_note(save=False) != prior:
            raise Refused("the previous upgrade note changed during preparation")
        if not draining:
            publish(NOTE, expected, replace=True)
        return
    if contents != expected:
        raise Refused("the releases, images, database, keys, marks or backup differ")
    if draining:
        if prior_note(save=False) != prior:
            raise Refused("the previous upgrade note changed during the drain")
        if action == "resume":
            sync(BACKUPS)
        return
    if action == "verify":
        return
    if not NOTE.exists() or read_record(NOTE) != expected:
        # Publication always precedes migration. Once a store advances, a
        # missing note cannot be explained by this interruption. Nor can a
        # renewal cut before it replaced the pending record (the note first).
        try:
            renewal = renewal_of(read_record(NOTE))
        except (OSError, Refused):
            renewal = None
        if (
            action not in {"resume", "check"}
            or installed != source
            or seen != before
            or (not renewal and prior_note(save=False) != prior)
        ):
            raise Refused("the upgrade note is missing or differs from the pending operation")
        if action == "resume":
            publish(NOTE, expected, replace=True)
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
        elif sys.argv[1] in {"drain", "prepare", "renew", "check", "resume", "verify", "finish"}:
            record(*sys.argv[1:])
            print("site-record/1", sys.argv[1])
        else:
            raise Refused("unknown upgrade operation")
    except Refused as error:
        sys.exit(f"site upgrade: {error}")
    except Exception as error:
        # A driver's exception may contain the connection string.
        sys.exit(f"site upgrade: check failed ({type(error).__name__})")
