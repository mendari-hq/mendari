# SPDX-License-Identifier: Apache-2.0
"""The versioned schemas of what a store keeps for good (ADR-0040, section 2): every kind of
chained event, by store, kind and revision, and a decision's stored record
(`tests/contracts/stored/`). They are the tests' evidence and are published nowhere.

The writer pin (`tests/support/writer_pin.py`) holds the keys each writer's mark writes. A
schema holds what the pin cannot: each value's type, whether it may be null, which keys must be
there, the shape of what a list or an object holds, and the event around a payload: its store,
its subject's grammar, and that the subject and the row an event names are the payload's own.

**An event** is checked as one document (`event`): its `store`, its `subject` (the engine's
`decision_id`), its `event`, its parsed `payload`, and the rest of its row. Every schema is
closed, so a key it does not name is refused.

**A revision.** A kind whose payload changed has one schema a revision, each naming the marks
whose writers wrote it (`x-mendari`, `marks`). The current one is `<kind>.schema.json`, an older
one `<kind>.r<n>.schema.json`. A caller says which mark wrote an event, and an event is held to
that revision alone: one that fits another is refused, never matched to whichever schema takes
it. The registry's `agent.published` and `agent.yanked` are why: before its log's bridge they
were private records, and since then they are public statements.

**What a run writes** (`observe`, from the writer pin's collector) is kept as written and checked
once, at the end of the run in each of its processes (`verdict`). An event is the product's when
the code that laid it out is (`by_the_product`). A test that chains a payload of its own
through the store's inner methods, or inserts a row with its own SQL, is no writer, and its row
is not checked. `MADE_TO_BREAK` names the few tests that have the product itself write a kind
wrong."""

from __future__ import annotations

import functools
import json
import re
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any

import jsonschema
from jsonschema.protocols import Validator

from mendari.core.canonical import canonical

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "tests" / "contracts" / "stored"
COMMON = "common.schema.json"
NAMED = "x-mendari"  # a schema's own place: its store, kind, revision, marks and equalities
RECORD = "decisions.record"
CHAINS = {"audit_events": "engine", "hub_events": "registry"}
SHOWN = 40  # violations a run says in full

# The tests that have the product's own code write what no schema takes, on purpose: the kinds
# each may break, and why. A row of theirs of another kind is checked as any other.
MADE_TO_BREAK: Mapping[str, tuple[frozenset[str], str]] = {
    "tests/test_audit_store_rows.py::test_every_site_writes_what_it_wrote_before_batch_4": (
        frozenset({"automation.held", "automation.lifted", "deployment.recorded", "eval.recorded"}),
        "its ids, version and result hash are its own, and its rows are kept as the tree before "
        "batch 4 wrote them",
    ),
    "tests/test_held_texts.py::test_a_proposal_that_does_not_say_whether_it_holds_free_text_is_"
    "released_only_by_name": (
        frozenset({"action.proposed"}),
        "it leaves `free_text` out, as 0.1.2 did",
    ),
    "tests/test_record_write.py::test_a_slip_in_what_only_the_new_write_runs_is_caught": (
        frozenset({"action.proposed", "decision.created", "input_hash.epoch", "output.held"}),
        "it breaks the row's time to see the break caught",
    ),
    "tests/test_record_write.py::test_the_write_leaves_every_table_as_main_s_path_does": (
        frozenset({RECORD}),
        "it draws results no decision comes to, such as a shadow one that is AUTO",
    ),
}


@dataclass(frozen=True)
class Contract:
    """One schema: what it is of, the marks whose writers wrote it, and its file."""

    store: str
    name: str  # the kind of event, or the document
    revision: int
    marks: tuple[int, ...]
    equal: Mapping[str, str]  # a place in the event, and the payload's keys it is made of
    unpinned: tuple[str, ...]  # the keys the code can write that no pin has seen written
    path: Path
    schema: Mapping[str, Any]
    validator: Validator

    def problems(self, document: Any) -> list[str]:
        """What is wrong with a document, each as `<where>: <rule>`, never a value."""
        found = [
            f"{_where(error.absolute_path)}: {_rule(error)}"
            for error in self.validator.iter_errors(document)
        ]
        if found:
            return sorted(set(found))
        return [
            f"{at}: is not {template}"
            for at, template in self.equal.items()
            if _at(document, at) != _filled(template, document["payload"])
        ]


def _where(path: Any) -> str:
    return ".".join(str(step) for step in path) or "the whole"


def _rule(error: Any) -> str:
    """The rule an instance breaks, in the schema's words alone. A missing or an unknown key is
    the schema's or Mendari's word too, and is named."""
    if error.validator == "required":
        missing = [key for key in error.validator_value if key not in error.instance]
        return f"lacks {', '.join(missing)}"
    if error.validator == "additionalProperties":
        known = error.schema.get("properties", {})
        return f"holds keys the schema does not name: {sorted(set(error.instance) - set(known))}"
    if error.validator in ("type", "const", "enum", "pattern", "minLength", "minimum", "maximum"):
        return f"{error.validator} {json.dumps(error.validator_value)}"
    return str(error.validator or "is refused here")


def _at(document: Mapping[str, Any], path: str) -> Any:
    """The value an equality is about: the event's `subject`, or a place in its payload."""
    if path == "subject":
        return document["subject"]
    value: Any = document["payload"]
    for step in path.split("."):
        value = value[step]
    return value


def _filled(template: str, payload: Mapping[str, Any]) -> str:
    return re.sub(r"\{([a-z_]+)\}", lambda named: str(payload[named[1]]), template)


def _pattern(validator: Any, pattern: str, instance: Any, schema: Any) -> Iterator[Any]:
    """A pattern's last `$` is the end of the text, as JSON Schema's dialect has it. Python's own
    also matches before a last line feed."""
    ends = re.sub(r"(?<!\\)\$$", r"\\Z", pattern)
    if isinstance(instance, str) and re.search(ends, instance) is None:
        yield jsonschema.ValidationError("does not match")


def _integer(checker: Any, value: Any) -> bool:
    """An integer as Mendari writes one: `1.0` is a number a hash tells from `1`."""
    return isinstance(value, int) and not isinstance(value, bool)


_VALIDATOR = jsonschema.validators.extend(
    jsonschema.Draft202012Validator,
    {"pattern": _pattern},
    type_checker=jsonschema.Draft202012Validator.TYPE_CHECKER.redefine("integer", _integer),
)


def validator(schema: Mapping[str, Any]) -> Validator:
    """What checks a document against a schema with no reference left in it (`closed`)."""
    return _VALIDATOR(schema)


def schema_files() -> list[Path]:
    return sorted(path for path in SCHEMAS.rglob("*.schema.json") if path.name != COMMON)


def closed(schema: Any, definitions: Mapping[str, Mapping[str, Any]]) -> Any:
    """A schema with each reference replaced by what it names: the common schema's definitions
    or the schema's own, by the document they are in. Any other reference is a `KeyError`, so a
    schema needs nothing fetched, and checking one resolves nothing."""
    if isinstance(schema, list):
        return [closed(item, definitions) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        document, _, name = schema["$ref"].partition("#/$defs/")
        return closed(definitions[document][name], definitions)
    return {key: closed(value, definitions) for key, value in schema.items() if key != "$defs"}


@functools.cache
def contracts() -> tuple[Contract, ...]:
    """Every schema, ready to check with."""
    common = json.loads((SCHEMAS / COMMON).read_text())
    found = []
    for path in schema_files():
        schema = json.loads(path.read_text())
        named = schema[NAMED]
        whole = closed(schema, {common["$id"]: common["$defs"], "": schema.get("$defs", {})})
        found.append(
            Contract(
                store=named["store"],
                name=named.get("kind") or named["document"],
                revision=named["revision"],
                marks=tuple(named["marks"]),
                equal=named.get("equal", {}),
                unpinned=tuple(named.get("unpinned", {}).get("keys", ())),
                path=path,
                schema=whole,
                validator=validator(whole),
            )
        )
    return tuple(found)


@functools.cache
def _by_mark() -> dict[tuple[str, str, int], Contract]:
    return {(c.store, c.name, mark): c for c in contracts() for mark in c.marks}


def contract(store: str, name: str, mark: int) -> Contract | None:
    """The schema of a kind of event, or of a document, as the writer of `mark` wrote it."""
    return _by_mark().get((store, name, mark))


def event(store: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """A chained event as its schema reads it: the row of its store's chain table, the subject
    under one name in both stores and the payload parsed."""
    subject = "decision_id" if store == "engine" else "subject"
    kept = {name: value for name, value in row.items() if name not in ("seq", subject, "payload")}
    return {
        "store": store,
        **kept,
        "subject": row.get(subject),
        "payload": json.loads(row["payload"]),
    }


def event_problems(found: Mapping[str, Any], *, store: str, mark: int) -> list[str]:
    """What is wrong with an event read from `store`'s chain, written by the writer of `mark`."""
    kind = str(found.get("event"))
    held = contract(store, kind, mark)
    if held is None:
        return [f"event: mendari-{store}/{mark} chains no {kind}"]
    return held.problems(found)


def record_problems(record: Any, *, mark: int) -> list[str]:
    """What is wrong with a decision's stored record, written by the writer of `mark`."""
    held = contract("engine", RECORD, mark)
    return ["no schema"] if held is None else held.problems(record)


# -- what a run writes --------------------------------------------------------------------------

# Where a row passes on its way to the database: the code that laid it out is the first that is
# none of these. The two stores' own appends are told from their callers by name.
_PRODUCT = str(ROOT / "src" / "mendari")
_PASSES = (
    str(ROOT / "tests" / "support" / "writer_pin.py"),
    str(ROOT / "tests" / "support" / "stored_contracts.py"),
    str(ROOT / "src" / "mendari" / "core" / "db.py"),
    str(ROOT / "src" / "mendari" / "core" / "audit" / "_chain.py"),
)
_REGISTRY = str(ROOT / "src" / "mendari" / "hub" / "registry.py")

# The rows the product wrote, as written: (store, kind or document, the row, the test).
_observed: list[tuple[str, str, Mapping[str, Any], str]] = []
_by_tests: set[str] = set()  # the hashes of the events a test laid out


def by_the_product() -> bool:
    """Whether the product's code laid out the row being written, not a test's."""
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        file, name = frame.f_code.co_filename, frame.f_code.co_name
        if file not in _PASSES and not (file == _REGISTRY and name == "record_event"):
            return file.startswith(_PRODUCT)
        frame = frame.f_back
    return False


def laid_out(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    """Events laid out to be chained by their session's write (`Session.stage`), whose own
    caller no longer says who laid them out."""
    if not by_the_product():
        at = columns.index("hash")
        _by_tests.update(str(row[at]) for row in rows)


_earlier = 0  # how many `earlier_records` are open in this process


@contextmanager
def earlier_records() -> Iterator[None]:
    """Decisions' records kept as a writer before mendari-engine/6 kept them, with no replay
    member and no format (`_decisions._with_member`, where the writer adds both, made to add
    nothing): a store an earlier release wrote, as a test lays it out. The records written
    meanwhile are the test's, not the product's, and no schema of this mark is asked of them;
    their events are the product's, and are checked."""
    from unittest.mock import patch

    from mendari.core.audit import _decisions

    global _earlier
    _earlier += 1
    try:
        with patch.object(_decisions, "_with_member", lambda record, replay: record):
            yield
    finally:
        _earlier -= 1


def observe(
    rows: Sequence[tuple[str, str, dict[str, Any]]], *, test: str, staged: bool = False
) -> None:
    """Keep the events and records a write wrote, to check at the end of the run. `staged`: the
    write was sent with its `COMMIT`, and its events were laid out before it."""
    kept = [
        (verb, table, row)
        for verb, table, row in rows
        if verb == "insert" and (table in CHAINS or (table == "decisions" and "record" in row))
    ]
    if not kept:
        return
    product = by_the_product()
    for _, table, row in kept:
        if table == "decisions":
            if product and not _earlier:
                _observed.append(("engine", RECORD, {"record": row["record"]}, test))
        elif product or staged:
            _observed.append((CHAINS[table], str(row.get("event")), row, test))


def text_problems(text: str) -> list[str]:
    """Whether a kept document is the canonical text its hash is of: one way to write it, each
    key once, sorted, with no space."""
    return [] if canonical(json.loads(text)) == text else ["the whole: is not canonical JSON"]


def _is_json(text: Any) -> bool:
    try:
        json.loads(text)
    except (TypeError, ValueError):
        return False
    return True


# What is wrong, how many rows have it, and the first test that wrote one: plain values, which a
# pytest-xdist worker hands to the run.
Problem = tuple[str, int, str]


def verdict(marks: Mapping[str, int]) -> list[Problem]:
    """Each row the product wrote in this process, held to the schema of the mark it writes: what
    is wrong. Forgets the rows."""
    problems: dict[str, tuple[int, str]] = {}
    for store, name, row, test in _observed:
        if name != RECORD and str(row.get("hash")) in _by_tests:
            continue
        if not _is_json(row["record" if name == RECORD else "payload"]):
            found = ["the whole: is not JSON"]
        elif name == RECORD:
            found = record_problems(json.loads(row["record"]), mark=marks[store])
            found += text_problems(row["record"])
        else:
            found = event_problems(event(store, row), store=store, mark=marks[store])
            found += text_problems(row["payload"])
            if row.get("writer") != marks[store]:
                found.append("writer: is not the mark's")
        if name in MADE_TO_BREAK.get(test.partition("[")[0], (frozenset(), ""))[0]:
            continue
        for problem in found:
            line = f"{store} {name}: {problem}"
            count, first = problems.get(line, (0, test))
            problems[line] = (count + 1, first)
    _observed.clear()
    _by_tests.clear()
    return [(line, count, first) for line, (count, first) in sorted(problems.items())]


_found: list[Problem] = []  # what the run's other processes found wrong


def merge(problems: Iterable[Problem]) -> None:
    """What another process of the run (a pytest-xdist worker) found wrong."""
    _found.extend(problems)


def finish(marks: Mapping[str, int]) -> list[str]:
    """At the end of the run, in the process that heard from every worker: the lines to say, none
    when everything the product wrote is as its schema says. What several processes found is one
    line, with every row counted."""
    problems: dict[str, tuple[int, str]] = {}
    for line, count, test in [*_found, *verdict(marks)]:
        before, first = problems.get(line, (0, test))
        problems[line] = (before + count, first)
    _found.clear()
    if not problems:
        return []
    said = [
        f"  {line} ({count} written, first in {first or 'no test'})"
        for line, (count, first) in sorted(problems.items())
    ]
    return [
        "what a writer wrote breaks its schema (tests/contracts/stored, ADR-0040): the schema is "
        "wrong, or what is written is",
        *said[:SHOWN],
        *([f"  and {len(said) - SHOWN} more"] if len(said) > SHOWN else []),
    ]
