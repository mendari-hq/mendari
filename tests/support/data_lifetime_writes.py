# SPDX-License-Identifier: Apache-2.0
"""Every value the stores send to their database, recorded as it is sent.

The inspector (`data_lifetime_scan.py`) reads what a database holds. A value written and then
cleared, replaced or deleted is gone before it looks. Here the two ways a store writes
(`Session.all`, and `Session.commit_with`, whose list is read as `db.Writes` gives it) are
wrapped for one test, and each value is kept with its table, column, operation and row key. A
value counts once it is sent, whether or not its transaction is then kept.

A statement that writes and is not read here, a text the database would compute or copy for
itself, a value the inspector's decoders do not open, an upload part sent other bytes than it
first had and a stored value no recorded write to its row explains are each a coverage failure
(`check_complete` says what the last cannot tell). A field may be declared opaque, with a
reason: it is then searched as the bytes it is, not decoded."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pytest

from mendari.core import db
from mendari.core.phi import PhiPolicy
from tests.support import data_lifetime as lifetime
from tests.support import writer_pin
from tests.support.data_lifetime_scan import check_key, locations, opened, uploads

Operation = Literal["insert", "update", "delete"]
Key = tuple[Any, ...]
Row = dict[str, Any]
_PARTS = "store_upload_parts"


@dataclass(frozen=True)
class Sent:
    """One row of one statement. `given` holds each column's values, usually one, two where a
    conflict sets another, and `named` the columns its predicate names the row by."""

    operation: Operation
    table: str
    given: dict[str, tuple[Any, ...]]
    named: Row


@dataclass(frozen=True)
class Write:
    """One value sent to one cell. `key` is None where the database numbers the row itself."""

    table: str
    column: str
    operation: Operation
    key: Key | None
    value: Any


class Unread(ValueError):
    """A statement that writes and that this reader does not follow."""


# -- one statement --------------------------------------------------------------------------

_WRITES = re.compile(
    r"^\s*(INSERT|UPDATE|DELETE|REPLACE|MERGE)\b"
    r"|\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|REPLACE\s+INTO|MERGE\s+INTO)\b",
    re.I,
)
_DEFINES = re.compile(r"^\s*(CREATE|DROP|ALTER)\b", re.I)
_DELETE = re.compile(r"^\s*DELETE\s+FROM\s+(\w+)\b(?:\s+WHERE\s+(.*))?$", re.I | re.S)
_TEXT = re.compile(r"'(?:[^']|'')*'")
_NUMBER = re.compile(r"-?\d+")
_EQUAL = re.compile(r"^\s*(?:\w+\.)?(\w+)\s*=\s*\?\s*$", re.S)


def _values(
    column: str, expression: str, params: Iterator[Any], *, number: bool = False
) -> tuple[Any, ...]:
    """What an expression brings into a column: a lone parameter, a lone literal, or the value
    an insert already gave the same column. Any other is computed by the database, from cells
    or halves this reader does not see, and only a number column may be (`number`): it then
    gives the parameters it takes."""
    taken = tuple(next(params) for _ in range(writer_pin._marks(expression)))
    if expression == "?" or (taken and number):
        return taken
    if expression.upper() == "NULL":
        return (None,)
    if expression.lower() == f"excluded.{column}":
        return ()
    if _TEXT.fullmatch(expression):
        return (expression[1:-1].replace("''", "'"),)
    if _NUMBER.fullmatch(expression):
        return (int(expression),)
    raise Unread(f"computed value for {column}")


def _assigned(
    text: str, params: Iterator[Any], counted: frozenset[str]
) -> dict[str, tuple[Any, ...]]:
    found = {}
    for assignment in writer_pin._split(text):
        column, _, expression = assignment.partition("=")
        name = column.strip().lower()
        try:
            found[name] = _values(name, expression.strip(), params, number=name in counted)
        except Unread:
            if name not in counted:  # a number moved by the database holds no text
                raise
    return found


def _predicate(text: str, params: Iterator[Any]) -> Row:
    """The columns a predicate holds equal to a parameter, all of them required (`AND`). Each
    other clause is stepped over with its parameters."""
    named, start = {}, 0
    if writer_pin._top_level_word(text, "OR") >= 0:
        return {}
    while start <= len(text):
        end = writer_pin._top_level_word(text, "AND", start)
        clause = text[start : end if end >= 0 else len(text)]
        values = [next(params) for _ in range(writer_pin._marks(clause))]
        if (equal := _EQUAL.match(clause)) is not None:
            named[equal.group(1).lower()] = values[0]
        if end < 0:
            break
        start = end + len("AND")
    return named


def _before(text: str, *words: str) -> tuple[str, str]:
    """`text` up to the first of `words` at its top level, and what follows that word."""
    found = [(at, word) for word in words if (at := writer_pin._top_level_word(text, word)) >= 0]
    if not found:
        return text, ""
    at, word = min(found)
    return text[:at], text[at + len(word) :]


def statement(
    sql: str, params: Sequence[Any], counted: Callable[[str], frozenset[str]]
) -> list[Sent]:
    """The rows one statement sends, none for a read. `counted` names a table's number columns,
    the only ones a database may compute for itself here. Any other write raises `Unread`."""
    if _DEFINES.match(sql) or not _WRITES.search(_TEXT.sub("''", sql)):
        return []
    sql = sql.strip().rstrip(";")
    given = iter(tuple(params))
    if (deleted := _DELETE.match(sql)) is not None:
        predicate, _ = _before(deleted.group(2) or "", "RETURNING")
        return [Sent("delete", deleted.group(1).lower(), {}, _predicate(predicate, given))]
    matched = writer_pin._STATEMENT.match(sql)
    if matched is None:
        raise Unread("a write that is not one INSERT, UPDATE or DELETE")
    table, rest = matched.group(2).lower(), sql[matched.end() :]
    if not matched.group(1).upper().startswith("INSERT"):
        setting, predicate = _before(rest[rest.upper().index("SET") + 3 :], "WHERE")
        values = _assigned(setting, given, counted(table))
        return [
            Sent("update", table, values, _predicate(_before(predicate, "RETURNING")[0], given))
        ]
    group = writer_pin._group(rest, 0)
    if group is None:
        raise Unread("an insert that names no columns")
    columns = [column.strip().lower() for column in group[0].split(",")]
    head, body = _before(rest[group[1] :], "VALUES")
    if head.strip():
        if set(columns) <= counted(table):
            return []  # numbers alone, selected by the database
        raise Unread("an insert of selected rows")
    rows = []
    while (group := writer_pin._group(body, 0)) is not None:
        expressions = writer_pin._split(group[0])
        if len(expressions) != len(columns):
            raise Unread("an insert of another width than its columns")
        numbers = counted(table)
        rows.append(
            {
                c: _values(c, e, given, number=c in numbers)
                for c, e in zip(columns, expressions, strict=True)
            }
        )
        body = body[group[1] :].lstrip().removeprefix(",")
    if not rows:
        raise Unread("an insert of no row read here")
    _, conflict = _before(body, "UPDATE")
    return _met(table, rows, conflict, given, counted)


def _met(
    table: str,
    rows: list[dict[str, tuple[Any, ...]]],
    conflict: str,
    given: Iterator[Any],
    counted: Callable[[str], frozenset[str]],
) -> list[Sent]:
    """An insert's rows, each with what its conflict would set instead (what follows `UPDATE`)."""
    if conflict:
        setting, _ = _before(conflict[conflict.upper().index("SET") + 3 :], "WHERE", "RETURNING")
        for column, extra in _assigned(setting, given, counted(table)).items():
            for row in rows:
                row[column] = (*row.get(column, ()), *extra)
    return [Sent("insert", table, row, {}) for row in rows]


def listed(write: db.Write, counted: Callable[[str], frozenset[str]]) -> list[Sent]:
    """The rows of one write of a `commit_with` list, as its own class holds them."""
    if isinstance(write, db.Delete):
        if not write.keys:
            return [Sent("delete", write.table, {}, {})]
        return [
            Sent("delete", write.table, {}, dict(zip(write.key, key, strict=True)))
            for key in write.keys
        ]
    if isinstance(write, db.Update):
        width, end = len(write.key), len(write.key) + len(write.columns)
        return [
            Sent(
                "update",
                write.table,
                {c: (v,) for c, v in zip(write.columns, row[width:end], strict=True)},
                dict(zip(write.key, row[:width], strict=True)),
            )
            for row in write.rows
        ]
    rows: list[dict[str, tuple[Any, ...]]] = [
        {c: (v,) for c, v in zip(write.columns, row, strict=True)} for row in write.rows
    ]
    _, conflict = _before(write.then, "UPDATE")
    if conflict and "?" in conflict:
        raise Unread("a listed insert whose conflict takes a parameter")
    return _met(write.table, rows, conflict, iter(()), counted)


# -- one test -------------------------------------------------------------------------------


@dataclass
class Recorder:
    """What one open store was sent since `begin`. Read it once its writers are done."""

    target: str | Path
    opaque: Mapping[str, str] = field(default_factory=dict)
    sent: list[Sent] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)
    _rules: dict[lifetime.Key, lifetime.Rule] = field(default_factory=dict)
    _keys: dict[str, tuple[str, ...]] = field(default_factory=dict)
    _opening: dict[str, list[Row]] = field(default_factory=dict)

    def begin(self) -> None:
        """What opening the store wrote (its marks, its log's origin) is there already."""
        if any(not reason.strip() for reason in self.opaque.values()):
            raise ValueError("an opaque field needs a reason")
        self._rules = lifetime.checked(lifetime.read())
        with lifetime.reading(self.target) as reader:
            self._keys = lifetime.keys(reader)
            self._opening = _tables(reader)

    def take(self, read: Callable[[], Iterable[Sent]]) -> None:
        try:
            self.sent.extend(read())
        except Unread as why:
            self.unread.append(str(why))

    def counted(self, table: str) -> frozenset[str]:
        return frozenset(
            c for (t, c), r in self._rules.items() if t == table and r.check == "number"
        )

    def _key(self, table: str, row: Mapping[str, Any]) -> Key | None:
        columns = self._keys.get(table, ())
        return tuple(row[c] for c in columns) if columns and set(columns) <= row.keys() else None

    def _told(self) -> Iterator[tuple[Sent, Key | None, Row]]:
        """Each row sent, with its key and the row as the store then had it: an update names only
        what it changes, and a seal opens only beside the ids it is bound to."""
        state: dict[tuple[str, Key], Row] = {}
        for table, rows in self._opening.items():
            for row in rows:
                if (key := self._key(table, row)) is not None:
                    state[table, key] = dict(row)
        for sent in self.sent:
            row = {**sent.named, **{c: v[-1] for c, v in sent.given.items() if v}}
            if sent.operation != "insert":
                key = self._key(sent.table, sent.named)
                row = {**(state.get((sent.table, key), {}) if key else {}), **row}
            else:
                key = self._key(sent.table, row)
            if key is not None:
                state[sent.table, key] = row
            yield sent, key, row

    def writes(self) -> list[Write]:
        """Each value sent, in order, the ones cleared since included."""
        if self.unread:
            raise ValueError(f"unread writes: {sorted(set(self.unread))}")
        found = []
        for sent, key, _ in self._told():
            if sent.operation == "delete":
                found.append(Write(sent.table, "*", "delete", key, None))
            for column, values in sent.given.items():
                found += [Write(sent.table, column, sent.operation, key, v) for v in values]
        return found

    def locations(
        self,
        phi: PhiPolicy,
        markers: Mapping[str, str],
        *,
        secrets: Mapping[str, str] | None = None,
    ) -> dict[str, set[str]]:
        """Every field each marker was ever sent to, opened as the inspector opens it."""
        self.writes()  # no answer while a statement is unread
        secrets = secrets or {}
        # A row with an opaque field cannot be opened to check the key it is kept under.
        hidden_in = {name.split(".")[0] for name in self.opaque}
        cells: dict[str, list[Any]] = defaultdict(list)
        plain: dict[str, set[str]] = defaultdict(set)  # what an opaque field shows as it is
        for sent, _, row in self._told():
            table = sent.table
            for column, values in sent.given.items():
                name = f"{table}.{column}"
                if name == f"{_PARTS}.data":
                    continue  # below, as one body
                for value in values:
                    if value is None:
                        continue
                    if name in self.opaque:
                        hidden = value if isinstance(value, bytes) else str(value).encode()
                        for marker, text in markers.items():
                            if text.encode() in hidden or json.dumps(text)[1:-1].encode() in hidden:
                                plain[marker].add(name)
                        continue
                    if table in {"settings", "hub_meta", "smart_sessions"} - hidden_in:
                        check_key(self._rules, table, row, secrets)
                    cells[name].append(
                        opened(self._rules, table, column, {**row, column: value}, phi, secrets)
                    )
        cells[f"{_PARTS}.data"].extend(uploads(self._ever("store_uploads"), self._parts()))
        hits = locations(cells, markers)
        return {name: plain[name] | set(hits.get(name, ())) for name in markers}

    def _ever(self, table: str) -> list[Row]:
        """Every row a table was sent or had, deleted since or not, each once."""
        rows: dict[Key | None, Row] = {}
        for row in self._opening.get(table, ()):
            rows[self._key(table, row)] = row
        for sent, key, row in self._told():
            if sent.table == table and sent.operation == "insert":
                rows[key] = row
        return list(rows.values())

    def _parts(self) -> list[Row]:
        """Every upload part ever there, once each. One sent other bytes than it had is refused:
        only one of the two bodies can be the upload its digest names, and the other, which no
        reader can open, might hold anything."""
        had = {self._key(_PARTS, row): row["data"] for row in self._opening.get(_PARTS, ())}
        for sent, key, _ in self._told():
            if sent.table != _PARTS or sent.operation == "delete":
                continue
            if sent.operation == "update" or key is None:
                raise ValueError("an upload part changed in place")
            if any(data != had.setdefault(key, data) for data in sent.given["data"]):
                raise ValueError("an upload part sent again with other bytes")
        return self._ever(_PARTS)

    def check_complete(self) -> None:
        """Every value stored now was seen being written to its row, or was there at the start: a
        write that reached the database some other way would be missing here. A write that does
        not give its row's whole key explains its values in any row of the table. What this
        cannot tell: a number column (the database numbers its rows and moves its counters), a
        NULL, a deletion, and a value put back where it was once seen."""
        known: dict[tuple[str, str, Key | None], set[Any]] = defaultdict(set)
        for table, rows in self._opening.items():
            for row in rows:
                for column, value in row.items():
                    known[table, column, self._key(table, row)].add(value)
        for write in self.writes():
            known[write.table, write.column, write.key].add(write.value)
        with lifetime.reading(self.target) as reader:
            for table, rows in _tables(reader).items():
                for row in rows:
                    key = self._key(table, row)
                    for column, value in row.items():
                        if column in self.counted(table) or value is None:
                            continue
                        if not any(value in known[table, column, k] for k in (key, None)):
                            raise ValueError(f"unrecorded write to {table}.{column}")


def _tables(reader: lifetime.Reader) -> dict[str, list[Row]]:
    return {
        table: reader.rows(f'SELECT * FROM "{table}"')
        for table in sorted({table for table, _ in lifetime.fields(reader)})
    }


Start = Callable[..., Recorder]


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> Start:
    """Record every write from here to the test's end: `recorded(target)`, after the store that
    made the database has opened. One target a test, however many stores write to it."""

    def start(target: str | Path, *, opaque: Mapping[str, str] | None = None) -> Recorder:
        recorder = Recorder(target, opaque or {})
        recorder.begin()
        for session in (db.SqliteSession, db.PostgresSession):
            _wrap(monkeypatch, session, recorder)
        return recorder

    return start


def _wrap(monkeypatch: pytest.MonkeyPatch, session: Any, recorder: Recorder) -> None:
    running, committing = session.all, session.commit_with

    def all_(self: Any, sql: str, params: Sequence[Any] = ()) -> list[Row]:
        recorder.take(lambda: statement(sql, params, recorder.counted))
        return list(running(self, sql, params))

    def commit_with(self: Any, writes: Any, returning: str) -> list[Row]:
        planned, _ = self._planned(writes, returning)
        recorder.take(
            lambda: [sent for write in planned.writes for sent in listed(write, recorder.counted)]
        )
        return list(committing(self, writes, returning))

    monkeypatch.setattr(session, "all", all_)
    monkeypatch.setattr(session, "commit_with", commit_with)
