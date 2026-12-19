# SPDX-License-Identifier: Apache-2.0
"""A fictional release that writes a later mark (ADR-0040), for the rules a raise of the mark must
keep before any release raises one.

`describe` measures, in an empty database, the catalog such a release would install: this
release's, with the fence at the next mark and, for the engine, one index more (`LATER`), and the
two queue indexes in its revision 0 (this release's `/6` holds them already; `queue=False` is a
later mark that dropped them). `released` makes this process that release: every
module's baseline, the engine's schema and the installed manifests. What it writes there is that
release's, whose schemas do not exist, so the run's check of what this one writes
(`stored_contracts.observe`) does not read it. Nothing is written to the tree or registered
beyond the block. A process of its own takes the description as a JSON file (`saved`,
`loaded`)."""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

from mendari.core import db, layout
from tests.support import round_trips, stored_contracts
from tests.support.queue_layout import AGENT, OWNER, indexes
from tests.support.released import BASELINES, execute, postgres, raise_rule

# Every module that binds a baseline, the engine's schema or a store at its import: imported before
# the patch, so that none keeps the fictional mark after it.
MODULES = (
    "mendari.cli",
    "mendari.core.audit",
    "mendari.core.migration",
    "mendari.core.preflight",
    "mendari.hub.registry",
    "mendari.install",
    "mendari.server.app",
)
# kind -> the catalog its later mark installs, and the statements it adds to the schema.
Described = dict[str, dict[str, Any]]
# The index the later engine adds, so that its step makes an object as `/6`'s made the queue's.
LATER = "decisions_later_outcome"


def later(kind: str) -> db.Baseline:
    baseline = BASELINES[kind]
    return replace(baseline, version=baseline.version + 1)


def describe(empty: Mapping[str, str], *, queue: bool = True) -> Described:
    """Each kind's later catalog, measured in the empty database `empty` gives for it. `queue`:
    whether the engine's holds the two queue indexes."""
    from mendari import AuditStore
    from mendari.hub.registry import RegistryStore

    described: Described = {}
    for kind, target in empty.items():
        (AuditStore if kind == "engine" else RegistryStore)(target).close()
        backend = "postgres" if postgres(target) else "sqlite"
        here = layout.manifests()[backend, BASELINES[kind].mark, 0].objects
        held = f"index decisions.{OWNER}" in here
        added, dropped = [], []
        if kind == "engine":
            added += list(indexes(target)) if queue and not held else []
            added.append(f"CREATE INDEX {LATER} ON decisions (outcome, created_at, id)")
            if held and not queue:
                dropped += [f"DROP INDEX {name}" for name in (OWNER, AGENT)]
        execute(target, *dropped, *added)
        raise_rule(target, kind, later(kind).version)
        with db.schema_snapshot(target) as session:
            objects = dict(db._read_schema(session, [BASELINES[kind]]).objects)
        described[kind] = {
            "backend": backend,
            "objects": objects,
            "added": [sql.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ") for sql in added],
        }
    return described


def saved(described: Described, path: Path) -> Path:
    path.write_text(json.dumps(described), encoding="utf-8")
    return path


def loaded(path: Path) -> Described:
    described: Described = json.loads(path.read_text(encoding="utf-8"))
    return described


def _bound(value: object) -> Iterator[tuple[Any, str]]:
    """Every name of the package's modules bound to this very object."""
    for name, module in list(sys.modules.items()):
        if name.partition(".")[0] == "mendari" and module is not None:
            yield from ((module, attribute) for attribute, v in vars(module).items() if v is value)


@contextmanager
def released(described: Described) -> Iterator[None]:
    """This process as the release that writes the later marks of `described`."""
    for name in MODULES:
        importlib.import_module(name)
    from mendari.core.audit import _TABLES

    known = dict(layout.manifests())
    with ExitStack() as patches:
        for kind, found in described.items():
            baseline, raised = BASELINES[kind], later(kind)
            manifest = layout.Manifest(raised.mark, 0, MappingProxyType(found["objects"]))
            known[found["backend"], raised.mark, 0] = manifest
            changed: list[tuple[object, object]] = [(baseline, raised)]
            if found["added"]:
                changed.append((_TABLES, ";\n".join([_TABLES.rstrip(" ;\n"), *found["added"]])))
            for value, new in changed:
                places = list(_bound(value))
                assert places, kind
                for module, attribute in places:
                    patches.enter_context(patch.object(module, attribute, new))
        patches.enter_context(patch.object(stored_contracts, "observe", lambda *_, **__: None))
        patches.enter_context(patch.object(layout, "manifests", lambda: MappingProxyType(known)))
        patches.enter_context(round_trips.another_release())
        yield
