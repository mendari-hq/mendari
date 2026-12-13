# SPDX-License-Identifier: Apache-2.0
"""An explicit, serial scratch fixture for the two known synthetic SQLite catalogs.

Never installed by the test suite or the application. The source is a small,
closed local fixture. The caller supplies its digest and the expected catalog
independently. Product manifests and predecessor installations stay unchanged.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

from mendari.core import db, layout
from tests.support.e6_fixture_observer import WRITERS, _actual, _installed
from tests.test_layout_manifests import INERT


@contextmanager
def reader(revision: int) -> Iterator[None]:
    """Give this test process the single additive index used by the existing wheel test."""
    if type(revision) is not int or revision not in (0, 1):
        raise ValueError("unknown trial reader")
    if revision == 0:
        yield
        return
    known = layout.manifests()
    writer = WRITERS["engine"]
    extra = known["sqlite", writer, 0].extended({"index decisions.e6_inert": INERT["sqlite"]})
    reviewed = MappingProxyType({**known, ("sqlite", writer, 1): extra})
    with patch.object(layout, "manifests", lambda: reviewed):
        yield


def _no_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("expected a closed SQLite fixture")


def _image(connection: sqlite3.Connection, revision: int) -> bytes:
    """Check both stores, then compare their contents without exporting any rows."""
    previous = connection.row_factory
    try:
        connection.row_factory = sqlite3.Row
        if _actual(db.SqliteSession(connection)) != _installed(set(WRITERS), revision):
            raise ValueError("unexpected fixture catalog")
        connection.row_factory = None
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("invalid trial image")
        result = hashlib.sha256()
        for row in connection.iterdump():
            data = row.encode()
            result.update(len(data).to_bytes(8, "big"))
            result.update(data)
        return result.digest()
    finally:
        connection.row_factory = previous


@dataclass(frozen=True)
class Template:
    path: Path
    sha256: str
    revision: int

    def _verify(self) -> None:
        _no_sidecars(self.path)
        if (
            self.path.is_symlink()
            or not self.path.is_file()
            or self.path.stat().st_nlink != 1
            or self.path.stat().st_size > 16 << 20
            or hashlib.sha256(self.path.read_bytes()).hexdigest() != self.sha256
        ):
            raise ValueError("wrong trial image")

    def _copy(self, destination: sqlite3.Connection) -> None:
        self._verify()
        url = self.path.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(url, uri=True, timeout=2)) as source:
            expected = _image(source, self.revision)
            source.backup(destination)
        if _image(destination, self.revision) != expected:
            raise ValueError("private copy differs")
        self._verify()

    def file(self, target: Path) -> None:
        """Create a private copy before the application's file constructor runs."""
        _no_sidecars(target)
        target.touch(mode=0o600, exist_ok=False)
        try:
            with closing(sqlite3.connect(target, timeout=2, isolation_level=None)) as connection:
                self._copy(connection)
        except BaseException:
            target.unlink(missing_ok=True)
            raise

    @contextmanager
    def memory(self, kind: str) -> Iterator[None]:
        """Seed exactly one memory handle before BEGIN and the first catalog read."""
        if kind not in WRITERS:
            raise ValueError("unknown trial store")
        opening = db.SqliteBackend._open
        attempts = 0
        complete = False

        def seed(backend: db.SqliteBackend, *args: Any, **kwargs: Any) -> None:
            nonlocal attempts, complete
            attempts += 1
            if attempts != 1 or backend._memory is None or backend.baseline.mark != WRITERS[kind]:
                raise ValueError("unexpected fixture open")
            self._copy(backend._memory)
            opening(backend, *args, **kwargs)
            complete = True

        with patch.object(db.SqliteBackend, "_open", seed):
            yield
        if attempts != 1 or not complete:
            raise ValueError("missing prepared open")
