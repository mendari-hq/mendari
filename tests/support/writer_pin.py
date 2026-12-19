# SPDX-License-Identifier: Apache-2.0
"""The pin of what a writer writes (ADR-0028, point 6): for each mark this release writes, the
schema, the kinds of chained event, the keys of each kind's payload, the keys of the documents a
reader concludes from beside the chain (a decision's record first), and the values of the closed
vocabularies a reader branches on (`tests/pins/`).

A change of any of them under an unchanged mark fails, unless the pin records it as compatible,
with a reason: a new optional key an older reader of the same mark can ignore is; a key whose
absence changes what a reader concludes (as `free_text` was in 0.2.0), or a value it does not
know where it branches (a new `disposition`), is not, and needs a new mark. What a released
mark's pin held at the last tag cannot change (`tests/test_writer_pin.py`).

The schema and the kinds are read where they are listed (a new store's catalog; the FHIR audit
code systems, which list every kind the engine chains, and the registry's `REGISTRY_EVENTS`):
`tests/test_writer_pin.py` holds them. The rest is built in many places, so it is collected from
what the suite really writes: every insert and update a store's session runs (`record`, wrapped
around the sessions here), and every row a write sent with its `COMMIT` takes
(`Session.commit_with`, ADR-0033: a decision's record, whose one statement is a data-modifying
`WITH` on Postgres, which `written` does not read, so each of its inserts is read as the insert
it is, on both databases alike), merged across pytest-xdist's workers (`pytest_testnodedown`)
and compared at the end of the run (`pytest_sessionfinish`):

- **payloads**: each chained event's, by its kind;
- **documents** (`DOCUMENTS`): each JSON column a reader concludes from, by `<table>.<column>`,
  as its writer inserts it (and updates it, where it does: an update of a document its writer
  never updates is a test tampering with it, and not a writer's): a decision's record, an
  evaluation's report, a grading round's rubric and report, a grader's grades, an agent store
  version's checks, files, origin and problems, a promotion's authors and reports, a dataset's
  checks and an evaluation job's definition, a member's and an invitation's roles, a
  deployment's providers; and the registry's version metadata and its signed acceptances and
  recalls;
- **values** (`vocabularies`): where a reader branches on a value it reads there (a held
  action, an action a review releases only by name, a held text's verdict, a confirmed review,
  an outcome, a role, a recall's severity), the values written. Where the code declares the
  vocabulary (a `Literal`, an enum, a tuple), the pin holds the declaration, and
  `tests/test_writer_pin.py` holds the two equal; elsewhere, what the run saw.

In any run, a key, a kind, a document or a value the pin does not hold, nor its compatible
entries, fails the run (of a kind its store lists: one no list holds is a test's own, said and
not compared, since every kind the code chains is listed, `tests/test_audit_fhir.py`). On a
whole run (`uv run pytest` with no selection), a key the pin holds that nothing written carried
fails too: a key a writer stopped writing is a change as well. A kind or a document nothing
wrote is said, not failed: nothing was seen of it. CI runs the suite in parts, none of them a
whole run: each leaves what it saw, and the job `test (3.12)` asks the same of them together
(`tests/support/part_runs.py`).

A key is a payload's or a document's own key, and the keys of what it holds, at every depth,
joined by a dot (`agent.id`, `answers.*.provider.variant`): an object keyed by data (answers by
question, texts by output name, counts by label; a confusion matrix, keyed twice) is pinned as
`<key>.*`, with the keys of its values under that; a list as `<key>[]`, with the keys of the
objects in it (`input_issues[].code`). A list or an object of scalars adds no key, and what is
the agent's own content (a decision's kept input) is pinned by its key alone (`OPAQUE`).

How complete: the suite chains every kind each store lists and writes every listed document; a
key only a path no test takes would write is not seen. Every selection compares (the browser's,
the older releases', the slow one), and the pin is written from the default run: a shape only
another selection writes needs a twin in the default run, as the evaluation report the browser's
operating point test saves has (`tests/test_operating_point.py`).

Not collected, with why: what is sealed, whose plaintext no statement holds (a decision's kept
input and evidence, a note, a held text, a session); what is written whole and only sent or
verified as it was (an alert's body, a signed checkpoint statement, a client's JWK Set, which
RFC 7517 defines); an evaluation job's ledger and a grading round's (`mendari.ledger/1`,
`mendari.written-ledger/1`: formats of their own, checked where they are read); a dataset's
cases (the agent's own content); a body a client signed and the registry keeps as sent (a shared
report); one value a row (`settings`, `hub_meta`); and the values of the tables' own columns (a
row's state, a namespace's publisher type), which the schema pins by name only.

The same rows are kept for the stored contracts (`tests/support/stored_contracts.py`), which hold
each event and record the product wrote to its schema at the end of the run: a value's type, a
key that must be there, the subject an event is under, none of which a pin holds.

`MENDARI_WRITE_PIN=1` on a whole run writes the pins of the marks no release has shipped yet
from what was seen (the declared vocabularies from their declarations), and fails a run that
would change a released one. `MENDARI_PIN_SEEN=<file>` writes what the run saw to the file, for a
person to read."""

from __future__ import annotations

import functools
import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args

import pytest

from tests.support import stored_contracts

ROOT = Path(__file__).resolve().parents[2]
PINS = ROOT / "tests" / "pins"
STORES = ("engine", "registry")
# The chain tables, by store, and the columns a chained insert names its kind and payload in.
CHAINS = {"audit_events": "engine", "hub_events": "registry"}


@dataclass(frozen=True)
class Document:
    """A JSON column a reader concludes from beside the chain's payloads: the store it is in;
    whether its writer updates it as well as inserting it (where it does not, an update is a
    test tampering with it, as an integrity test does, and is not a writer's); and whether it
    is keyed by data at its root (a deployment's providers, by slot)."""

    store: str
    updated: bool = False
    keyed: bool = False


# Each is collected from every insert (and update, where its writer updates it) that writes it,
# under `<table>.<column>`.
DOCUMENTS: dict[tuple[str, str], Document] = {
    # The engine's.
    ("decisions", "record"): Document("engine"),  # a decision: a review, the export, statistics
    ("eval_reports", "report"): Document("engine"),  # an evaluation: comparisons, promotions
    ("written_rounds", "header"): Document("engine"),  # a grading round's rubric, as graded
    ("written_rounds", "report"): Document("engine", updated=True),  # its report, once closed
    ("written_assignments", "grades"): Document("engine", updated=True),  # a grader's grades
    ("store_versions", "validation"): Document("engine"),  # an agent store version's problems
    ("store_versions", "checks"): Document("engine"),  # what was checked of its datasets
    ("store_versions", "files"): Document("engine"),  # its files, by SHA-256
    ("store_versions", "pulled"): Document("engine"),  # the registry it was pulled from
    ("store_promotions", "authors"): Document("engine"),  # who wrote a promoted version
    ("store_promotions", "reports"): Document("engine"),  # the evaluations it was promoted on
    ("store_datasets", "report"): Document("engine"),  # a dataset's checks
    ("store_jobs", "config"): Document("engine"),  # what an evaluation job runs
    ("store_jobs", "target"): Document("engine"),  # the version it evaluates
    ("store_jobs", "dataset"): Document("engine"),  # on which dataset
    ("memberships", "roles"): Document("engine", updated=True),  # what a member may do
    ("invitations", "roles"): Document("engine"),  # what an invitation gives
    ("deployments", "providers"): Document("engine", keyed=True),  # the variants it ran
    # The registry's.
    ("hub_versions", "metadata"): Document("registry"),  # a version as the registry serves it
    ("hub_acceptances", "record"): Document("registry"),  # an acceptance, signed
    ("hub_yanks", "record"): Document("registry"),  # a recall, signed
}
# What the default run excludes (pyproject.toml): a run with this selection and no other is whole.
DEFAULT_MARKS = "not browser and not slow and not older"
# The objects whose keys are data, not schema, wherever they are (answers by question, counts by
# key id, labels and texts by name, a list's fields by the agent's names), pinned as `<key>.*`
# with the keys of their values under that: those named here, and any whose keys are not all
# lower-case words. Those named in TWO_LEVELS are keyed by data twice (a confusion matrix, by
# true label then by predicted one: `confusion.*.*`).
DATA_KEYED = re.compile(
    r"^(answers|labels|texts|verdicts|outputs|questions|counts|from|configuration|providers"
    r"|errors|written|probabilities|per_label|outcome_counts|outcome_rates|outcomes|criteria"
    r"|values|levels|variants|duplicates|training_overlap|fields|lists|prefetch|codings"
    r"|sources|unread_formats|unreadable|resources|statuses|by_.+)$"
)
TWO_LEVELS = re.compile(r"^(confusion|subgroups|models|slots|members|member_types)$")
# What a document holds that is no schema of Mendari's, pinned by its key alone: a decision's
# kept input, in the agent's own shape.
OPAQUE = re.compile(r"^(input)$")
_WORD = re.compile(r"^[a-z][a-z0-9_]*$")
_HEX = re.compile(r"^[0-9a-f]{8,}$")


@functools.cache
def vocabularies() -> dict[str, dict[str, dict[str, tuple[Any, ...] | None]]]:
    """The closed vocabularies a reader branches on, pinned by value: by store, then the kind or
    document, then the key (as `keys_of` names it), where the code declares its values (or None:
    what the run saw). The engine reads a held action (`core/actions.py` `state`, `held`: its
    `disposition`), whether a review releases it only by name (`by_name`: `free_text`, `source`),
    which proposal a review answers (`reason`, `effect`), a held text's verdict (`_texts`), a
    confirmed review and a proposal made with the answer (`standards/audit_fhir.py`), a
    decision's outcome and priority and where its texts stand, what its record's format and
    replay member say they are (mendari-engine/6: the replay scan branches on the format, the
    branch and an omission's code, `core/replay_wire.py`), and what a member's roles allow
    (`core/accounts.py`)."""
    from mendari.core import replay_wire
    from mendari.core.accounts import MEMBERSHIP_ROLES
    from mendari.core.actions import Disposition, Reason, Source
    from mendari.core.audit import VERDICTS
    from mendari.core.spec import Effect, Outcome, Priority
    from mendari.core.workflow_runs import BLOCKED, OTHER, SAME, SETTLED, WAITS
    from mendari.hub.publications import Cause
    from mendari.hub.yank import SEVERITIES

    effects = (*(effect.value for effect in Effect), None)  # None: an undeclared action's
    booleans = (False, True)
    return {
        "engine": {
            "action.proposed": {
                "disposition": get_args(Disposition),
                "effect": effects,
                "free_text": booleans,
                "reason": get_args(Reason),
                "source": get_args(Source),
            },
            "action.resolved": {
                "disposition": get_args(Disposition),
                "effect": effects,
                "reason": get_args(Reason),
            },
            "output.resolved": {"verdict": tuple(VERDICTS.values())},
            # None: a review of an abstention, which made no recommendation to override.
            "review.resolved": {"human_override": (*booleans, None)},
            "decisions.record": {
                "outcome": tuple(outcome.value for outcome in Outcome),
                "priority": tuple(priority.value for priority in Priority),
                "shadow.held_from": tuple(outcome.value for outcome in Outcome),
                "workflow_run.upstream[].state": (SETTLED, WAITS, BLOCKED),
                "workflow_run.upstream[].version": (SAME, OTHER),
                "written.*.state": None,
                "record_format": (replay_wire.RECORD,),
                "policy_replay.format": (replay_wire.FORMAT,),
                "policy_replay.branch": (
                    *get_args(replay_wire.Branch),
                    *get_args(replay_wire.Omitted.model_fields["branch"].annotation),
                ),
                "policy_replay.code": get_args(replay_wire.Omitted.model_fields["code"].annotation),
            },
            "memberships.roles": {"[]": MEMBERSHIP_ROLES},
            "invitations.roles": {"[]": MEMBERSHIP_ROLES},
        },
        "registry": {
            # How grave a recall is: an engine that pulled the version branches on it.
            "agent.recalled": {"severity": SEVERITIES},
            "agent.yanked": {"cause": get_args(Cause)},
            "hub_yanks.record": {"severity": SEVERITIES},
        },
    }


# What the run saw, by store: the keys of each kind's payloads and of each document, and the
# values (as JSON) of each vocabulary's key.
Sections = dict[str, dict[str, set[str]]]
Vocabularies = dict[str, dict[str, set[str]]]


def nothing_seen() -> tuple[dict[str, Sections], dict[str, Vocabularies]]:
    """What a run has seen before it starts, as `_seen` and `_values` hold it."""
    return {store: {"kinds": {}, "documents": {}} for store in STORES}, {s: {} for s in STORES}


_seen, _values = nothing_seen()


def pin_path(mark: str) -> Path:
    return PINS / (mark.replace("/", "-") + ".json")


def keyed_by_data(key: str | None, value: Mapping[str, Any]) -> bool:
    if key is not None and (DATA_KEYED.match(key) or TWO_LEVELS.match(key)):
        return True
    return not all(_WORD.match(str(inner)) and not _HEX.match(str(inner)) for inner in value)


def keys_of(document: Any, prefix: str = "") -> set[str]:
    """A payload's or a document's keys, at every depth (see the module)."""
    found: set[str] = set()
    if not isinstance(document, Mapping):
        return found
    for key, value in document.items():
        path = f"{prefix}{key}"
        found.add(path)
        if not OPAQUE.match(str(key)):
            found.update(_held(value, str(key), path))
    return found


def _held(value: Any, key: str | None, path: str, *, twice: bool = False) -> set[str]:
    """The keys of what `value`, held at `path` (under `key`, if it has one), holds. `twice`:
    it is a value of an object keyed by data twice, itself keyed by data."""
    if isinstance(value, Mapping):
        if not twice and not keyed_by_data(key, value):
            return keys_of(value, f"{path}.")
        found = {f"{path}.*"}
        again = not twice and key is not None and TWO_LEVELS.match(key) is not None
        for inner in value.values():
            found.update(_held(inner, None, f"{path}.*", twice=again))
        return found
    if isinstance(value, list):
        return {key for item in value for key in _held(item, None, f"{path}[]")}
    return set()


def document_keys(name: str, document: Any) -> set[str]:
    """A document's keys: those of its root's values, keyed by data, for a document that is
    (`Document.keyed`)."""
    table, _, column = name.partition(".")
    if DOCUMENTS[(table, column)].keyed and isinstance(document, Mapping):
        return {"*"} | {key for inner in document.values() for key in _held(inner, None, "*")}
    if isinstance(document, list):
        return {key for item in document for key in _held(item, None, "[]")}
    return keys_of(document)


def values_at(document: Any, path: str) -> Iterator[Any]:
    """The values a document holds at a key (`written.*.state`, `[]` for a list's items)."""
    steps = [step for step in re.split(r"\.|(?=\[\])", path) if step]
    yield from _walk(document, steps)


def _walk(value: Any, steps: list[str]) -> Iterator[Any]:
    if not steps:
        if not isinstance(value, Mapping | list):
            yield value
        return
    step, rest = steps[0], steps[1:]
    if step == "[]":
        if isinstance(value, list):
            for item in value:
                yield from _walk(item, rest)
    elif step == "*":
        if isinstance(value, Mapping):
            for inner in value.values():
                yield from _walk(inner, rest)
    elif isinstance(value, Mapping) and step in value:
        yield from _walk(value[step], rest)


# -- reading what a statement writes ----------------------------------------------------------

_STATEMENT = re.compile(r"^\s*(INSERT\s+INTO|UPDATE)\s+([A-Za-z_][A-Za-z0-9_]*)\s*", re.I)


def _outside_quotes(text: str) -> Iterator[tuple[int, str, int]]:
    """Each character of `text` outside single-quoted literals, with its position and the depth
    of parentheses it is at."""
    depth, quoted = 0, False
    for at, char in enumerate(text):
        if char == "'":
            quoted = not quoted  # a doubled quote toggles twice
            continue
        if quoted:
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        yield at, char, depth


def _split(text: str) -> list[str]:
    """`text` cut at its commas outside literals and parentheses."""
    parts, start = [], 0
    for at, char, depth in _outside_quotes(text):
        if char == "," and depth == 0:
            parts.append(text[start:at])
            start = at + 1
    parts.append(text[start:])
    return [part.strip() for part in parts]


def _marks(text: str) -> int:
    return sum(1 for _, char, _ in _outside_quotes(text) if char == "?")


def _group(text: str, start: int) -> tuple[str, int] | None:
    """The parenthesised group that opens at or after `start`, and where it ends."""
    opened = text.find("(", start)
    if opened < 0 or text[start:opened].strip():
        return None
    for at, char, depth in _outside_quotes(text[opened:]):
        if char == ")" and depth == 0:
            return text[opened + 1 : opened + at], opened + at + 1
    return None


def _top_level_word(text: str, word: str, start: int = 0) -> int:
    """Where `word` (a keyword) first stands in `text` from `start`, outside literals and
    parentheses; -1 when it does not."""
    pattern = re.compile(rf"\b{word}\b", re.I)
    depths = {at: depth for at, _, depth in _outside_quotes(text)}
    for found in pattern.finditer(text, start):
        if depths.get(found.start()) == 0:
            return found.start()
    return -1


def _taken(expressions: list[str], params: Sequence[Any], at: int) -> tuple[list[Any], int]:
    """Each expression's value when it is a lone parameter (else `_LITERAL`), and the index of the
    next parameter."""
    values = []
    for expression in expressions:
        if expression == "?":
            values.append(params[at] if at < len(params) else _LITERAL)
            at += 1
        else:
            values.append(_LITERAL)
            at += _marks(expression)
    return values, at


_LITERAL = object()  # a column given a literal or an expression, not a parameter


def written(sql: str, params: Sequence[Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """The rows a statement writes, as (`insert` or `update`, table, {column: the parameter given
    for it}): each row of an insert's VALUES, an update's one row. A column given a literal or
    an expression, rather than a lone parameter, is left out; a statement it cannot read says
    nothing."""
    matched = _STATEMENT.match(sql)
    if matched is None:
        return []
    table, rest = matched.group(2).lower(), matched.end()
    if matched.group(1).upper().startswith("INSERT"):
        named = _group(sql, rest)
        if named is None:
            return []
        columns = [column.strip().lower() for column in named[0].split(",")]
        values = _top_level_word(sql, "VALUES", named[1])
        if values < 0:
            return []
        rows, at, cursor = [], 0, values + len("VALUES")
        while (group := _group(sql, cursor)) is not None:
            expressions = _split(group[0])
            if len(expressions) != len(columns):
                return []
            taken, at = _taken(expressions, params, at)
            given = {c: v for c, v in zip(columns, taken, strict=True) if v is not _LITERAL}
            rows.append(("insert", table, given))
            cursor = group[1]
            following = sql[cursor:].lstrip()
            if not following.startswith(","):
                break
            cursor = len(sql) - len(following) + 1
        return rows
    setting = _top_level_word(sql, "SET", rest)
    if setting < 0:
        return []
    start = setting + len("SET")
    ends = [_top_level_word(sql, word, start) for word in ("WHERE", "RETURNING")]
    end = min((at for at in ends if at >= 0), default=len(sql))
    columns, expressions = [], []
    for assignment in _split(sql[start:end]):
        column, equals, expression = assignment.partition("=")
        if not equals:
            return []
        columns.append(column.strip().lower())
        expressions.append(expression.strip())
    taken, _ = _taken(expressions, params, _marks(sql[:start]))
    given = {c: v for c, v in zip(columns, taken, strict=True) if v is not _LITERAL}
    return [("update", table, given)]


def _json(value: Any) -> Any:
    if not isinstance(value, str | bytes):
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def note(store: str, section: str, source: str, document: Any) -> None:
    """What one payload or document a writer wrote holds: its keys, and its vocabularies'
    values."""
    keys = keys_of(document) if section == "kinds" else document_keys(source, document)
    _seen[store][section].setdefault(source, set()).update(keys)
    for path in vocabularies()[store].get(source, {}):
        found = {json.dumps(value) for value in values_at(document, path)}
        if found:
            _values[store].setdefault(source, {}).setdefault(path, set()).update(found)


def record(sql: str, params: Sequence[Any]) -> None:
    """One statement a store's session ran, which succeeded: what a chained insert and a
    document's insert or update wrote is noted. A chained insert whose kind or payload is not a
    parameter (a test's own) is not a writer's."""
    record_rows(written(sql, params))


def record_rows(rows: Sequence[tuple[str, str, dict[str, Any]]]) -> None:
    """Rows a store wrote (`insert` or `update`, table, {column: value}), as `record` notes
    them: a statement's (`written`), or a write's of a list sent with its `COMMIT`
    (`db.Insert.pinned`, `db.Update.pinned`: read from the write itself, whatever statement
    carries it, a data-modifying `WITH` of updates and deletes included)."""
    for verb, table, row in rows:
        store = CHAINS.get(table)
        if store is not None:
            if verb == "insert" and "event" in row and "payload" in row:
                payload = _json(row["payload"])
                if payload is not None:
                    note(store, "kinds", str(row["event"]), payload)
            continue
        for column, value in row.items():
            kept = DOCUMENTS.get((table, column))
            if kept is None or (verb == "update" and not kept.updated):
                continue
            document = _json(value)
            if document is not None:
                note(kept.store, "documents", f"{table}.{column}", document)


def install() -> None:
    """Wrap the two sessions' `all`, so that every statement the suite's stores run is seen,
    and their `commit_with`, so that every row a write sent with its `COMMIT` takes is: from
    the writes it was given (`db.Insert`, `db.Update`) and what its session laid out to chain
    (`db.Session.stage`), each write's rows as the write gives them (`pinned`), once it
    committed, and only a write that wrote a row (a write a short guard fenced wrote none)."""
    from mendari.core import db

    for session in (db.SqliteSession, db.PostgresSession):
        original = session.all
        if not getattr(original, "_pinned", False):

            def all_(
                self: Any, sql: str, params: Sequence[Any] = (), _original: Any = original
            ) -> list[dict[str, Any]]:
                rows = _original(self, sql, params)
                wrote = written(sql, tuple(params))
                record_rows(wrote)
                stored_contracts.observe(wrote, test=_test())
                return list(rows)

            all_._pinned = True  # type: ignore[attr-defined]
            session.all = all_  # type: ignore[method-assign]
        committing = session.commit_with
        if not getattr(committing, "_pinned", False):

            def commit_with(
                self: Any, writes: Any, returning: str, _original: Any = committing
            ) -> list[dict[str, Any]]:
                planned, _ = self._planned(writes, returning)
                rows = _original(self, writes, returning)
                # Counts unknown (an answer cut, its commit looked up): each as written.
                counts = self.counts if self.counts is not None else [1] * len(planned.writes)
                for write, count in zip(planned.writes, counts, strict=True):
                    if count:
                        record_rows(write.pinned())
                        stored_contracts.observe(write.pinned(), test=_test(), staged=True)
                return list(rows)

            commit_with._pinned = True  # type: ignore[attr-defined]
            session.commit_with = commit_with  # type: ignore[method-assign,assignment]
    staging = db.Session.stage
    if not getattr(staging, "_pinned", False):

        @functools.wraps(staging)
        def stage(self: Any, table: Any, columns: Any, rows: Any, laid: Any) -> None:
            stored_contracts.laid_out(columns, rows)
            staging(self, table, columns, rows, laid)

        stage._pinned = True  # type: ignore[attr-defined]
        db.Session.stage = stage  # type: ignore[method-assign]


def _test() -> str:
    """The test running now, for a line that says where a row was written."""
    return os.environ.get("PYTEST_CURRENT_TEST", "").rpartition(" ")[0]


def seen_as_json() -> str:
    return json.dumps(
        {
            store: {
                **{
                    section: {source: sorted(keys) for source, keys in found.items()}
                    for section, found in _seen[store].items()
                },
                "values": {
                    source: {path: sorted(values) for path, values in paths.items()}
                    for source, paths in _values[store].items()
                },
            }
            for store in STORES
        }
    )


def merge(
    text: str,
    seen: dict[str, Sections] = _seen,
    seen_values: dict[str, Vocabularies] = _values,
) -> None:
    """What another process saw (`seen_as_json`), added to what this run saw, or to what is
    given: the parts of one run (`tests/support/part_runs.py`)."""
    for store, sections in json.loads(text).items():
        for section, found in sections.items():
            if section == "values":
                for source, paths in found.items():
                    for path, values in paths.items():
                        held = seen_values[store].setdefault(source, {}).setdefault(path, set())
                        held.update(values)
                continue
            for source, keys in found.items():
                seen[store][section].setdefault(source, set()).update(keys)


def whole_run(config: pytest.Config) -> bool:
    """Whether every test of the default run was selected: the keys a pin holds can then be
    asked for as well as those it does not. A part of the suite (`--suite-part`,
    `tests/support/suite_parts.py`) is a selection; the parts of one run are asked together
    (`tests/support/part_runs.py`)."""
    return default_run(config) and not getattr(config.option, "suite_part", None)


def default_run(config: pytest.Config) -> bool:
    """Whether nothing was selected but, perhaps, a part of the suite."""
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


# What a pin's section holds, as its lines name it.
_NAMED = {"kinds": "kind", "documents": "document"}


def compare(
    pin: Mapping[str, Any], seen: Mapping[str, set[str]], *, whole: bool, section: str = "kinds"
) -> list[str]:
    """What the run saw of a section (`kinds` or `documents`) that the pin does not hold (and, on
    a whole run, what the pin holds that it did not see), as lines; nothing when they agree."""
    named = _NAMED[section]
    pinned = {source: set(keys or ()) for source, keys in pin.get(section, {}).items()}
    compatible: dict[str, set[str]] = {}
    for entry in pin.get("compatible", ()):
        if named in entry:
            compatible.setdefault(entry[named], set()).update(entry.get("keys", ()))
    problems = []
    for source, keys in sorted(seen.items()):
        if source not in pinned and source not in compatible:
            problems.append(f"{source}: a {named} the pin of {pin['mark']} does not hold")
            continue
        new = keys - pinned.get(source, set()) - compatible.get(source, set())
        if new:
            problems.append(f"{source}: keys the pin of {pin['mark']} does not hold: {sorted(new)}")
    if whole:
        for source, keys in sorted(pinned.items()):
            if source in seen and keys - seen[source]:
                gone = sorted(keys - seen[source])
                problems.append(f"{source}: keys the pin holds and nothing written carried: {gone}")
    return problems


def compare_values(pin: Mapping[str, Any], seen: Mapping[str, Mapping[str, set[str]]]) -> list[str]:
    """The values the run saw of a vocabulary that the pin does not hold, nor its compatible
    entries, as lines (values as JSON)."""
    compatible: dict[tuple[str, str], set[str]] = {}
    for entry in pin.get("compatible", ()):
        source = entry.get("kind") or entry.get("document")
        for path, values in (entry.get("values") or {}).items():
            compatible.setdefault((source, path), set()).update(json.dumps(v) for v in values)
    problems = []
    for source, paths in sorted(seen.items()):
        for path, values in sorted(paths.items()):
            held = {json.dumps(v) for v in pin.get("values", {}).get(source, {}).get(path, ())}
            new = values - held - compatible.get((source, path), set())
            if new:
                problems.append(
                    f"{source}: values of {path} the pin of {pin['mark']} does not hold: "
                    f"{sorted(new)}"
                )
    return problems


def unseen(pin: Mapping[str, Any], seen: Iterable[str], section: str = "kinds") -> list[str]:
    """The pinned kinds (or documents) nothing wrote: nothing of their keys was checked."""
    return sorted(set(pin.get(section, {})) - set(seen))


def listed_kinds() -> dict[str, list[str]]:
    """Every kind each store chains, where it is listed: the engine's FHIR audit code systems
    (a decision's events and the others), the registry's `REGISTRY_EVENTS`."""
    from mendari.hub.registry import REGISTRY_EVENTS
    from mendari.standards import audit_fhir

    engine = {*audit_fhir._EVENTS, *audit_fhir._ADMINISTRATIVE}
    return {"engine": sorted(engine), "registry": sorted(REGISTRY_EVENTS)}


def listed_documents() -> dict[str, list[str]]:
    """The documents each store's pin holds the keys of (`DOCUMENTS`)."""
    return {
        store: sorted(
            f"{table}.{column}" for (table, column), at in DOCUMENTS.items() if at.store == store
        )
        for store in STORES
    }


def pinned_values(store: str) -> dict[str, dict[str, list[Any]]]:
    """A pin's values as `MENDARI_WRITE_PIN=1` writes them: a declared vocabulary's declaration,
    and what the run saw of the others."""
    held: dict[str, dict[str, list[Any]]] = {}
    for source, paths in vocabularies()[store].items():
        for path, declared in paths.items():
            if declared is not None:
                values = [json.loads(json.dumps(value)) for value in declared]
            else:
                values = [json.loads(v) for v in _values[store].get(source, {}).get(path, ())]
            held.setdefault(source, {})[path] = sorted(values, key=json.dumps)
    return held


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


def mark_versions() -> dict[str, int]:
    """The number of each mark, as a chained row names its writer."""
    return {store: int(mark.rpartition("/")[2]) for store, mark in marks().items()}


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


def against_pin(
    store: str, mark: str, seen: Sections, values: Vocabularies, *, whole: bool, passed: bool
) -> tuple[bool, list[str]]:
    """What a run saw a store write, held to its mark's pin: whether the run fails, and the lines
    to say. `whole`: the run was of every test (`whole_run`), or it is what every part of one saw
    (`tests/support/part_runs.py`); once it `passed`, the keys the pin holds are asked for too."""
    path = pin_path(mark)
    lines: list[str] = []
    if not path.is_file():
        return True, [f"{mark} has no pin ({path.relative_to(ROOT)}): write it, see its module"]
    pin = json.loads(path.read_text())
    # The kinds the code chains are those listed (the engine's are each a literal the source
    # holds, `tests/test_audit_fhir.py`; the registry's writer refuses another): a kind no
    # list holds was a test's own, made to see what a reader does with it.
    known = set(listed_kinds()[store]) | {
        entry["kind"] for entry in pin.get("compatible", ()) if "kind" in entry
    }
    strays = sorted(set(seen["kinds"]) - known)
    if strays and whole and passed:
        lines.append(f"{mark}: kinds only a test chained, not compared: {strays}")
    kinds = {kind: keys for kind, keys in seen["kinds"].items() if kind in known}
    complete = whole and passed
    problems = compare(pin, kinds, whole=complete)
    problems += compare(pin, seen["documents"], whole=complete, section="documents")
    written_values = {
        source: paths
        for source, paths in values.items()
        if source in known or source in seen["documents"]
    }
    problems += compare_values(pin, written_values)
    if problems:
        lines.append(
            f"what a writer of {mark} writes changed under its mark (ADR-0028): raise the "
            "mark, or record the change in its pin as compatible, with a reason"
        )
        lines.extend(f"  {problem}" for problem in problems)
    elif complete:
        quiet = unseen(pin, kinds)
        if quiet:
            lines.append(f"{mark}: kinds no test chained, whose keys nothing checked: {quiet}")
        quiet = unseen(pin, seen["documents"], "documents")
        if quiet:
            lines.append(f"{mark}: documents no test wrote, whose keys nothing checked: {quiet}")
    return bool(problems), lines


def finish(config: pytest.Config, exitstatus: int, folder: Path) -> tuple[bool, list[str]]:
    """At the end of the run, in the process that saw every worker's writes: whether the run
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
                pin = {
                    "mark": mark,
                    "schema": schema_of_new_store(store, folder),
                    "kinds": {
                        kind: sorted(seen["kinds"][kind]) if kind in seen["kinds"] else None
                        for kind in listed_kinds()[store]
                    },
                    "documents": {
                        name: sorted(seen["documents"][name]) if name in seen["documents"] else None
                        for name in listed_documents()[store]
                    },
                    "values": pinned_values(store),
                    "compatible": [],
                }
                path.write_text(json.dumps(pin, indent=1, sort_keys=True) + "\n")
                lines.append(f"wrote {path.relative_to(ROOT)}")
                continue
        wrong, said = against_pin(
            store, mark, seen, _values[store], whole=whole, passed=exitstatus == 0
        )
        failed = failed or wrong
        lines.extend(said)
    return failed, lines
