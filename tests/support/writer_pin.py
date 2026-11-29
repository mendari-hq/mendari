# SPDX-License-Identifier: Apache-2.0
"""The pin of what a writer writes (ADR-0028, point 6): for each mark this release writes, the
schema, the kinds of chained event and the keys of each kind's payload (`tests/pins/`).

A change of any of them under an unchanged mark fails, unless the pin records it as compatible,
with a reason: a new optional key an older reader of the same mark can ignore is; a key whose
absence changes what a reader concludes (as `free_text` was in 0.2.0) is not, and needs a new
mark. What a released mark's pin held at the last tag cannot change (`tests/test_writer_pin.py`).

The schema and the kinds are read where they are listed (a new store's catalog; the FHIR audit
code systems, which list every kind the engine chains, and the registry's `REGISTRY_EVENTS`):
`tests/test_writer_pin.py` holds them. The payloads' keys are built in many places, so they are
collected from the events the suite really chains: every chained insert a test makes through a
store's session (`record`, wrapped around the sessions here), merged across pytest-xdist's
workers (`pytest_testnodedown`) and compared at the end of the run (`pytest_sessionfinish`):

- a key no event of the pinned mark held, nor its compatible entries, fails the run in any run
  (of a kind its store lists: one no list holds is a test's own, said and not compared, since
  every kind the code chains is listed, `tests/test_audit_fhir.py`);
- on a whole run (`uv run pytest` with no selection), a key the pin holds that no event of its
  kind carried fails too: a key a writer stopped writing is a change as well. A kind no test
  chained is said, not failed: nothing was seen of it.

`MENDARI_WRITE_PIN=1` on a whole run writes the pins of the marks no release has shipped yet
from what was seen, and fails a run that would change a released one. `MENDARI_PIN_SEEN=<file>`
writes what the run saw to the file, for a person to read.

A key is a payload's own key, and the key of an object held in one, joined by a dot (`agent.id`),
once: a payload's objects that are keyed by data (labels by question, texts by output name) are
pinned by their key alone (`*`)."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
PINS = ROOT / "tests" / "pins"
# The chain tables, by store, and the columns a chained insert names its kind and payload in.
CHAINS = {"audit_events": "engine", "hub_events": "registry"}
# What the default run excludes (pyproject.toml): a run with this selection and no other is whole.
DEFAULT_MARKS = "not browser and not slow and not older"
# A payload's objects whose keys are data, not schema (labels by question, counts by key id),
# pinned as `<key>.*`: those named here, and any whose keys are not all lower-case words.
DATA_KEYED = re.compile(
    r"^(answers|labels|texts|verdicts|outputs|questions|counts|from|configuration|providers"
    r"|by_.+)$"
)
_WORD = re.compile(r"^[a-z][a-z0-9_]*$")
_HEX = re.compile(r"^[0-9a-f]{8,}$")

_seen: dict[str, dict[str, set[str]]] = {"engine": {}, "registry": {}}
_INSERT = re.compile(r"^\s*INSERT INTO (audit_events|hub_events)\s*\(([^)]*)\)\s*VALUES", re.I)


def pin_path(mark: str) -> Path:
    return PINS / (mark.replace("/", "-") + ".json")


def keys_of(payload: Any, prefix: str = "") -> set[str]:
    """A payload's keys: its own, and those of the objects it holds, one level down."""
    found: set[str] = set()
    if not isinstance(payload, Mapping):
        return found
    for key, value in payload.items():
        path = f"{prefix}{key}"
        found.add(path)
        if prefix or not isinstance(value, Mapping):
            continue
        words = all(_WORD.match(str(inner)) and not _HEX.match(str(inner)) for inner in value)
        if DATA_KEYED.match(str(key)) or not words:
            found.add(f"{path}.*")
            continue
        found.update(keys_of(value, f"{path}."))
    return found


def record(sql: str, params: Sequence[Any]) -> None:
    """One statement a store's session ran, which succeeded: a chained insert's kinds and keys
    are noted. An insert whose values are not all parameters (a test's own) is not a writer's."""
    matched = _INSERT.match(sql)
    if matched is None:
        return
    store = CHAINS[matched.group(1).lower()]
    columns = [column.strip() for column in matched.group(2).split(",")]
    if "event" not in columns or "payload" not in columns or not params:
        return
    width = len(columns)
    if len(params) % width:
        return
    kind_at, payload_at = columns.index("event"), columns.index("payload")
    for start in range(0, len(params), width):
        kind, body = params[start + kind_at], params[start + payload_at]
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            continue
        _seen[store].setdefault(str(kind), set()).update(keys_of(payload))


def install() -> None:
    """Wrap the two sessions' `all`, so that every statement the suite's stores run is seen."""
    from mendari.core import db

    for session in (db.SqliteSession, db.PostgresSession):
        original = session.all
        if getattr(original, "_pinned", False):
            continue

        def all_(
            self: Any, sql: str, params: Sequence[Any] = (), _original: Any = original
        ) -> list[dict[str, Any]]:
            rows = _original(self, sql, params)
            record(sql, tuple(params))
            return list(rows)

        all_._pinned = True  # type: ignore[attr-defined]
        session.all = all_  # type: ignore[method-assign]


def seen_as_json() -> str:
    return json.dumps(
        {
            store: {kind: sorted(keys) for kind, keys in kinds.items()}
            for store, kinds in _seen.items()
        }
    )


def merge(text: str) -> None:
    for store, kinds in json.loads(text).items():
        for kind, keys in kinds.items():
            _seen[store].setdefault(kind, set()).update(keys)


def whole_run(config: pytest.Config) -> bool:
    """Whether every test of the default run was selected: the keys a pin holds can then be
    asked for as well as those it does not."""
    option = config.option
    places = {str(Path(arg).resolve()) for arg in config.args} - {str(ROOT / "tests"), str(ROOT)}
    marks = " ".join(str(getattr(option, "markexpr", "") or "").split())
    return (
        not places
        and not getattr(option, "keyword", "")
        and marks in ("", DEFAULT_MARKS)
        and not getattr(option, "lf", False)
        and not getattr(option, "failedfirst", False)
        and not getattr(option, "deselect", None)
    )


def compare(pin: Mapping[str, Any], seen: Mapping[str, set[str]], *, whole: bool) -> list[str]:
    """What the run saw that the pin does not hold (and, on a whole run, what the pin holds that
    it did not see), as lines; nothing when they agree."""
    pinned = {kind: set(keys or ()) for kind, keys in pin["kinds"].items()}
    compatible: dict[str, set[str]] = {}
    for entry in pin.get("compatible", ()):
        if "kind" in entry:
            compatible.setdefault(entry["kind"], set()).update(entry.get("keys", ()))
    problems = []
    for kind, keys in sorted(seen.items()):
        if kind not in pinned and kind not in compatible:
            problems.append(f"{kind}: a kind the pin of {pin['mark']} does not hold")
            continue
        new = keys - pinned.get(kind, set()) - compatible.get(kind, set())
        if new:
            problems.append(f"{kind}: keys the pin of {pin['mark']} does not hold: {sorted(new)}")
    if whole:
        for kind, keys in sorted(pinned.items()):
            if kind in seen and keys - seen[kind]:
                gone = sorted(keys - seen[kind])
                problems.append(f"{kind}: keys the pin holds and no event carried: {gone}")
    return problems


def unseen(pin: Mapping[str, Any], seen: Iterable[str]) -> list[str]:
    """The pinned kinds no test chained: nothing of their payloads was checked."""
    return sorted(set(pin["kinds"]) - set(seen))


def listed_kinds() -> dict[str, list[str]]:
    """Every kind each store chains, where it is listed: the engine's FHIR audit code systems
    (a decision's events and the others), the registry's `REGISTRY_EVENTS`."""
    from mendari.hub.registry import REGISTRY_EVENTS
    from mendari.standards import audit_fhir

    engine = {*audit_fhir._EVENTS, *audit_fhir._ADMINISTRATIVE}
    return {"engine": sorted(engine), "registry": sorted(REGISTRY_EVENTS)}


def schema_of_new_store(store: str, folder: Path) -> dict[str, Any]:
    """The schema a new store of this release has, as a SQLite catalog (`released.catalog`),
    in a form JSON keeps (lists, not tuples)."""
    from mendari.core.audit import AuditStore
    from mendari.hub.registry import RegistryStore
    from tests.support.released import catalog

    target = str(folder / f"{store}.db")
    (AuditStore if store == "engine" else RegistryStore)(target).close()
    return json.loads(json.dumps(catalog(target)))


def marks() -> dict[str, str]:
    from mendari.core.audit import ENGINE_SCHEMA
    from mendari.hub.registry import REGISTRY_SCHEMA

    return {"engine": ENGINE_SCHEMA.mark, "registry": REGISTRY_SCHEMA.mark}


def released_text(mark: str) -> str | None:
    """The pin of `mark` as the last tag holds it; None when no tag holds it (the mark is not
    released yet), or no tag can be read here (no git, a shallow clone without tags)."""
    import subprocess

    try:
        tag = subprocess.run(
            ["git", "describe", "--tags", "--abbrev=0", "--match", "v*"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        shown = subprocess.run(
            ["git", "show", f"{tag}:{pin_path(mark).relative_to(ROOT).as_posix()}"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return shown.stdout if shown.returncode == 0 else None


def finish(config: pytest.Config, exitstatus: int, folder: Path) -> tuple[bool, list[str]]:
    """At the end of the run, in the process that saw every worker's events: whether the run
    fails, and the lines to say. Writes the unreleased marks' pins under `MENDARI_WRITE_PIN=1`."""
    whole = whole_run(config)
    lines: list[str] = []
    failed = False
    writing = os.environ.get("MENDARI_WRITE_PIN", "").strip() == "1"
    shown = os.environ.get("MENDARI_PIN_SEEN", "").strip()
    if shown:  # what the run saw, for a person reading it (`MENDARI_PIN_SEEN=<file>`)
        Path(shown).write_text(seen_as_json())
    for store, mark in marks().items():
        path = pin_path(mark)
        seen = _seen[store]
        if writing:
            if not whole:  # a run within the run (a test's own pytest), or a selection
                return False, []
            if exitstatus != 0:
                return True, ["MENDARI_WRITE_PIN=1 writes the pins from a whole run that passed"]
            if released_text(mark) is not None:
                lines.append(f"{mark} is released: its pin is not written, only compared")
            else:
                listed = listed_kinds()[store]
                pin = {
                    "mark": mark,
                    "schema": schema_of_new_store(store, folder),
                    "kinds": {
                        kind: sorted(seen[kind]) if kind in seen else None for kind in listed
                    },
                    "compatible": [],
                }
                path.write_text(json.dumps(pin, indent=1, sort_keys=True) + "\n")
                lines.append(f"wrote {path.relative_to(ROOT)}")
                continue
        if not path.is_file():
            failed = True
            lines.append(f"{mark} has no pin ({path.relative_to(ROOT)}): write it, see its module")
            continue
        pin = json.loads(path.read_text())
        # The kinds the code chains are those listed (the engine's are each a literal the source
        # holds, `tests/test_audit_fhir.py`; the registry's writer refuses another): a kind no
        # list holds was a test's own, made to see what a reader does with it.
        listed = set(listed_kinds()[store]) | {
            entry["kind"] for entry in pin.get("compatible", ()) if "kind" in entry
        }
        strays = sorted(set(seen) - listed)
        if strays and whole and exitstatus == 0:
            lines.append(f"{mark}: kinds only a test chained, not compared: {strays}")
        seen = {kind: keys for kind, keys in seen.items() if kind in listed}
        problems = compare(pin, seen, whole=whole and exitstatus == 0)
        if problems:
            failed = True
            lines.append(
                f"what a writer of {mark} writes changed under its mark (ADR-0028): raise the "
                "mark, or record the change in its pin as compatible, with a reason"
            )
            lines.extend(f"  {problem}" for problem in problems)
        elif whole and exitstatus == 0:
            quiet = unseen(pin, seen)
            if quiet:
                lines.append(f"{mark}: kinds no test chained, whose keys nothing checked: {quiet}")
    return failed, lines
