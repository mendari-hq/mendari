# SPDX-License-Identifier: Apache-2.0
"""Conditional storage and authenticated private records for a hosted log.

The deployment keeps a mapping key across signing-key rotations. Private records
bind the log, the object name and the complete contents under that key. A storage
account sees opaque stream handles. Only the application can look one up by name.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable
from threading import Lock
from typing import Any, Protocol

from mendari import log_format as fmt
from mendari.core import ids
from mendari.core.canonical import canonical
from mendari.core.log.archive_stage import DEPLOYMENT, INTERNAL
from mendari.core.log.s3 import ArchiveError, Conflict, Damaged, Object
from mendari.errors import MendariError

MAX_PRIVATE = 16 * 1024 * 1024
MAX_BUNDLE = (fmt.MAX_KEY_LEAF_BYTES + 10) * fmt.TILE_WIDTH
MAX_TILE = fmt.TILE_WIDTH * fmt.HASH_BYTES
_LABEL = b"mendari.hosted-log/1\0"


def stream_tag(key: bytes, origin: str, org: str) -> str:
    if not org or not fmt.leaf_text(org):
        raise ArchiveRefused(fmt.ORG_WALK)
    return _tag(hmac.digest(key, _LABEL + origin.encode(), "sha256"), org)


def _tag(key: bytes, org: str) -> str:
    return hmac.digest(key, b"organization\0" + org.encode(), "sha256").hex()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bundle_path(bundle: str, number: int, width: int) -> str:
    path = fmt.org_path(bundle, number, width)
    if bundle in (INTERNAL, DEPLOYMENT):
        return "private/" + path.removeprefix("org/")
    if not re.fullmatch("[0-9a-f]{32}", bundle):
        raise ArchiveRefused(fmt.ORG_WALK)
    return path


class Bucket(Protocol):
    def check(self) -> None: ...
    def get(self, path: str, *, limit: int) -> Object | None: ...
    def create(self, path: str, data: bytes) -> Object: ...
    def replace(self, path: str, data: bytes, *, etag: str) -> Object: ...
    def list_heads(self, *, after: str | None = None, limit: int = 100) -> list[str]: ...
    def later_progress(self, after: str) -> bool: ...


class ArchiveRefused(MendariError):
    """A stable code, with no private object name or credential."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(f"hosted log archive refused ({code})")


class Records:
    def __init__(self, bucket: Bucket, origin: str, key: bytes, check_time: Callable[[], None]):
        if len(key) != 32:
            raise ArchiveRefused(fmt.KEYS)
        self.bucket = bucket
        self._key = hmac.digest(key, _LABEL + origin.encode(), "sha256")
        self._check_time = check_time
        self.reads = 0  # objects and listings asked for, which bound a slice of a full check
        self._counting = Lock()

    def counted(self) -> None:
        with self._counting:
            self.reads += 1

    def tag(self, org: str) -> str:
        if not org or not fmt.leaf_text(org):
            raise ArchiveRefused(fmt.ORG_WALK)
        return _tag(self._key, org)

    def _mac(self, path: str, data: bytes) -> bytes:
        return hmac.digest(self._key, b"object\0" + path.encode() + b"\0" + data, "sha256")

    def seal(self, path: str, value: dict[str, Any]) -> bytes:
        body = canonical(value).encode()
        data = self._mac(path, body) + body
        if len(data) > MAX_PRIVATE:
            raise ArchiveRefused(fmt.TOO_LARGE)
        return data

    def open(self, path: str, data: bytes) -> dict[str, Any]:
        if not hmac.compare_digest(data[:32], self._mac(path, data[32:])):
            raise ArchiveRefused(fmt.KEYS)
        result = json.loads(data[32:])
        if not isinstance(result, dict):
            raise ArchiveRefused(fmt.MALFORMED)
        return result

    def get(self, path: str, limit: int) -> Object | None:
        self._check_time()
        self.counted()
        try:
            found = self.bucket.get(path, limit=limit)
        except Damaged:
            # The archive's fault, not the connection's: as if the object had other bytes.
            raise ArchiveRefused("damaged_object") from None
        self._check_time()
        return found

    def required(self, path: str, limit: int) -> Object:
        item = self.get(path, limit)
        if item is None:
            raise ArchiveRefused("missing_object")
        return item

    def private(self, path: str) -> dict[str, Any] | None:
        found = self.get(path, MAX_PRIVATE)
        return None if found is None else self.open(path, found.data)

    def first(self, path: str, data: bytes) -> Object:
        """The winner of a create, including a race or a prior lost response."""
        self._check_time()
        try:
            created = self.bucket.create(path, data)
        except Conflict:
            return self.required(path, MAX_PRIVATE)
        self._check_time()
        return created

    def keep(self, path: str, data: bytes) -> Object:
        item = self.first(path, data)
        if item.data != data:
            raise ArchiveRefused(fmt.FORK)
        return item

    def advance(self, path: str, data: bytes, previous: Object | None) -> Object:
        """The caller has checked the *exact* version whose ETag it supplies."""
        if previous is None:
            return self.keep(path, data)
        if previous.data == data:
            return previous
        self._check_time()
        try:
            updated = self.bucket.replace(path, data, etag=previous.etag)
        except Conflict:
            latest = self.required(path, MAX_PRIVATE)
            if latest.data != data:
                raise ArchiveError("archive_conflict") from None
            return latest
        self._check_time()
        return updated

    def mapping(self, tag: str, expected: str = "") -> str:
        """Reserve a random ID before linking it to a stream. A losing ID stays reserved."""
        if tag in (DEPLOYMENT, INTERNAL):
            return tag
        path = f"private/bind/{tag}"
        held = self.private(path)
        if held is None:
            if expected:
                raise ArchiveRefused("missing_binding")
            for _ in range(8):
                bundle = ids.token_hex(16)
                reverse = f"private/id/{bundle}"
                data = self.seal(reverse, {"tag": tag})
                if self.first(reverse, data).data == data:
                    break
            else:
                raise ArchiveRefused("binding_collision")
            winner = self.first(path, self.seal(path, {"bundle": bundle}))
            held = self.open(path, winner.data)
        found = held.get("bundle")
        if (
            not isinstance(found, str)
            or not re.fullmatch("[0-9a-f]{32}", found)
            or (expected and found != expected)
            or self.private(f"private/id/{found}") != {"tag": tag}
        ):
            raise ArchiveRefused(fmt.ORG_WALK)
        return found
