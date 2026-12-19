# SPDX-License-Identifier: Apache-2.0
"""The application boundary of an archive. Only a job or an explicit operator supplies a token.

The user route reads a sealed projection in the application's own store. A missing
or rolled-back projection can at worst hide the binding or show an older signed
size. It can never assign a bundle, change one or give a different tenant access.
"""

from __future__ import annotations

import base64
import hmac
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from mendari import log_format as fmt
from mendari.core import ids
from mendari.core.audit import AuditStore
from mendari.core.canonical import canonical
from mendari.core.db import Insert
from mendari.core.log import s3
from mendari.core.log.archive_checks import Memory
from mendari.core.log.archive_stage import DEPLOYMENT, INTERNAL, Cursor
from mendari.core.log.archive_store import ArchiveRefused, digest, stream_tag
from mendari.core.log.hosted import Archive
from mendari.errors import MendariError
from mendari.settings import ArchiveSettings


@contextmanager
def session(
    config: ArchiveSettings, token: str, until: float, store: AuditStore | None = None
) -> Iterator[Archive]:
    """`store` keeps what is checked of the archive between runs. Without it, a publication
    checks the whole history first."""
    if not token or len(token) > 20_000:
        raise MendariError("the hosted log archive needs a fresh runtime identity")
    try:
        with s3.from_vercel(
            bucket=config.bucket,
            region=config.region,
            account=config.account,
            prefix=config.prefix,
            role_arn=config.role_arn,
            inspector_role_arn=config.inspector_role_arn,
            oidc_token=token,
            until=until,
        ) as bucket:
            memory = None if store is None else _memory(store, config)
            yield Archive(
                bucket, config.root, mapping_key=config.mapping_key, until=until, memory=memory
            )
    except s3.ArchiveError:
        raise MendariError("the hosted log archive could not be verified") from None


def _projection(config: ArchiveSettings) -> tuple[str, AESGCM]:
    # Bind a copy to one storage location as well as to one origin and public key.
    bound = canonical(
        [
            config.bucket,
            config.account,
            config.region,
            config.prefix,
            config.root.origin,
            fmt.key_text(config.root.keys[0]),
        ]
    ).encode()
    label = b"mendari.hosted-binding/1\0" + bound
    key = hmac.digest(config.mapping_key, label, "sha256")
    return "log.archive." + digest(label) + ".", AESGCM(key)


def _memory(store: AuditStore, config: ArchiveSettings) -> Memory:
    prefix, box = _projection(config)
    return Memory(store, prefix + "checks", box)


def project(store: AuditStore, config: ArchiveSettings, cursor: Cursor) -> None:
    """Show only bindings of a committed checkpoint. This copy is never an exporter input."""
    prefix, box = _projection(config)
    values: list[tuple[str, str]] = []
    for tag, item in cursor.streams.items():
        if tag in (INTERNAL, DEPLOYMENT):
            continue
        name = prefix + tag
        position = f"{cursor.through:020d}"
        body = canonical({"bundle_id": item.bundle, "count": item.count, "size": cursor.through})
        nonce = ids.token_bytes(12)
        sealed = box.encrypt(nonce, body.encode(), (name + position).encode())
        values.append((name, position + base64.b64encode(nonce + sealed).decode()))
    # A delayed invocation cannot replace a newer signed size. Use only unchained
    # writes, in bounded groups. A failed copy is repaired by the next successful run.
    upsert = (
        "ON CONFLICT (name) DO UPDATE SET value = CASE "
        "WHEN substr(settings.value, 1, 20) > substr(excluded.value, 1, 20) "
        "THEN settings.value ELSE excluded.value END"
    )
    for offset in range(0, len(values), 256):
        with store._db.unchained() as db:
            rows = tuple(values[offset : offset + 256])
            db.commit_with([Insert("settings", ("name", "value"), rows, upsert)], "")


def binding(store: AuditStore, config: ArchiveSettings, org: str) -> dict[str, Any] | None:
    prefix, box = _projection(config)
    name = prefix + stream_tag(config.mapping_key, config.root.origin, org)
    with store._db.snapshot() as db:
        record = db.one(
            "SELECT substr(value, 1, 513) AS value FROM settings WHERE name = ?", (name,)
        )
    if record is None:
        return None
    try:
        value = record["value"]
        if not isinstance(value, str) or len(value) > 512:
            raise ValueError
        raw = base64.b64decode(value[20:], validate=True)
        data = box.decrypt(raw[:12], raw[12:], (name + value[:20]).encode())
        item: dict[str, Any] = json.loads(data)
        return item
    except (ValueError, InvalidTag):
        raise ArchiveRefused(fmt.ORG_WALK) from None
