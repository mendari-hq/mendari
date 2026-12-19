# SPDX-License-Identifier: Apache-2.0
"""The finite set of catalogs this release can read (ADR-0040).

A writer mark names a family, a layout revision names an exact physical catalog within it.
No lookup by path, discovery from the live schema, or DDL. Released catalog definitions
are stored once with deltas across writer versions. Each complete catalog has its own hash.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
from types import MappingProxyType

from mendari.errors import MendariError

_FILE_SHA256 = "ed9b46233fe7e04c5e99ae0dcfa404dbcc9ce9a50f1c4794baaa1359e14fdbf0"
_REVISION = re.compile(r"0|[1-9][0-9]{0,8}")
Key = tuple[str, str, int]  # backend, full writer mark, layout


class LayoutError(MendariError):
    """No store may be created, opened or migrated on the strength of this catalog."""


class UnownedCatalog(LayoutError):
    """There is no recognized store. Creating one could change unrelated objects."""


@dataclass(frozen=True)
class Manifest:
    writer: str
    revision: int
    objects: Mapping[str, str]
    predecessor: int | None = None

    @property
    def digest(self) -> str:
        canonical = json.dumps(dict(self.objects), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    @property
    def version(self) -> int:
        return int(self.writer.split("/")[1])

    def extended(self, additions: Mapping[str, str]) -> Manifest:
        """Describe an additive successor without installing or registering it."""
        if not additions or additions.keys() & self.objects.keys():
            raise ValueError("a layout addition must name only new objects")
        return Manifest(
            self.writer,
            self.revision + 1,
            MappingProxyType({**self.objects, **additions}),
            self.revision,
        )


@cache
def manifests() -> Mapping[Key, Manifest]:
    """Only installed, reviewed data. No test pins or writable configuration are read."""
    try:
        content = files("mendari.core").joinpath("layouts.json").read_bytes()
    except OSError:
        raise LayoutError("The installed database layout manifests are missing.") from None
    if hashlib.sha256(content).hexdigest() != _FILE_SHA256:
        raise LayoutError("The installed database layout manifests have changed.")
    known: dict[Key, Manifest] = {}
    for mark, spec in json.loads(content).items():
        family, number = mark.split("/")
        for backend in ("sqlite", "postgres"):
            previous = known.get((backend, f"{family}/{int(number) - 1}", 0))
            definitions = dict(previous.objects) if previous else {}
            definitions.update(spec[backend]["definitions"])
            manifest = Manifest(mark, spec["revision"], MappingProxyType(definitions))
            if manifest.digest != spec[backend]["sha256"]:
                raise LayoutError("An installed database layout has an invalid catalog digest.")
            known[backend, mark, manifest.revision] = manifest
            # Revisions extend only this writer. A later writer's layout zero
            # inherits the previous zero, never these optional objects.
            for addition in spec.get("additions", ()):
                data = addition[backend]
                try:
                    manifest = manifest.extended(data["definitions"])
                except ValueError:
                    raise LayoutError(
                        "An installed database layout has invalid additions."
                    ) from None
                if manifest.revision != addition["revision"] or manifest.digest != data["sha256"]:
                    raise LayoutError("An installed database layout has an invalid successor.")
                known[backend, mark, manifest.revision] = manifest
    return MappingProxyType(known)


def _compare(mark: str, expected: Mapping[str, str], actual: Mapping[str, str]) -> None:
    """Name known objects only. An unexpected name or definition can contain private text."""
    if expected == actual:
        return
    missing = expected.keys() - actual.keys()
    changed = {k for k in expected.keys() & actual.keys() if expected[k] != actual[k]}
    unexpected = actual.keys() - expected.keys()
    problems = []
    for problem, keys in [("missing", missing), ("changed", changed)]:
        if keys:
            problems.append(f"{problem} {', '.join(sorted(keys)[:4])} ({len(keys)})")
    if unexpected:
        problems.append(f"unexpected objects ({len(unexpected)})")
    raise LayoutError(f"{mark} layout mismatch: {', '.join(problems)}.")


def _object_name(key: str) -> str:
    """A table, or the name of a dependent object after its table's name."""
    return key.partition(" ")[2].rsplit(".", 1)[-1]


def _shared(key: str) -> bool:
    return key.partition(" ")[2].partition(".")[0] == "rate_limits"


def _project(store: str, catalog: Mapping[str, str]) -> dict[str, str]:
    """A mounted registry owns the hub_ tables and their dependent objects. Both stores
    require rate_limits. With no peer, unexpected objects cannot hide behind its prefix."""
    registry = store == "mendari-registry"
    peer = ("audit_events", "settings") if registry else ("hub_events", "hub_meta")
    if not any(f"table {name}" in catalog for name in peer):
        return dict(catalog)
    return {
        k: v
        for k, v in catalog.items()
        if _shared(k) or k.partition(" ")[2].startswith("hub_") == registry
    }


def check_absent(
    backend: str, current: str, catalog: Mapping[str, str], *, peer_marked: bool
) -> None:
    """Distinguish the absence of one store from an incomplete store. Even a first
    open of the other store would otherwise run CREATE IF NOT EXISTS on shared objects."""
    expected = manifests()[backend, current, 0].objects
    # CREATE IF NOT EXISTS can silently accept the wrong kind of object. SQLite
    # additionally resolves unquoted names without regard to ASCII case.
    reserved = {_object_name(k) for k in expected if not _shared(k)}
    if any(_object_name(k).lower() in reserved for k in catalog):
        raise LayoutError(f"{current} layout is incomplete: store objects without a schema mark.")
    shared = {k: v for k, v in catalog.items() if _shared(k)}
    if shared and "table audit_events" not in catalog and "table hub_events" not in catalog:
        raise LayoutError(f"{current} layout is incomplete: shared objects without either store.")
    if catalog and not peer_marked:
        raise UnownedCatalog(f"{current} layout has unexpected objects and no verified peer.")
    if shared or peer_marked:
        _compare(current, {k: v for k, v in expected.items() if _shared(k)}, shared)


def declared(backend: str, mark: str, marker: str | None) -> Manifest | None:
    """The catalog to compare, never evidence that the store matches it."""
    value = "0" if marker is None else marker
    return manifests().get((backend, mark, int(value))) if _REVISION.fullmatch(value) else None


def recognize(backend: str, mark: str, marker: str | None, catalog: Mapping[str, str]) -> Manifest:
    """Infer zero only after exact verification. Never guess a revision from a partial match."""
    manifest = declared(backend, mark, marker)
    if manifest is None:
        raise LayoutError(f"{mark} layout is unknown or malformed.")
    _compare(mark, manifest.objects, _project(mark.partition("/")[0], catalog))
    return manifest
