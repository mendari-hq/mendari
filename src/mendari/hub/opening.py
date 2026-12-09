# SPDX-License-Identifier: Apache-2.0
"""The reads of a registry session's opening, by name, and the rows its write lays out
(notes/plans/e3-completion.md, sections 2.1 and 2.4; ADR-0038).

A registry's exclusive session reads what it decides on in its opening (`Opening`, its `Read`s
handed to `Backend.session(reads=...)`), checks it in Python, and writes what it changes in one
list sent with its `COMMIT`. The same reads run on a reader where a check is made before the
lock too (`Found` runs each when it is first asked for there), so one check reads one set of
rows wherever it runs.

The registry's chain holds the SHA-256 of each row as it is stored (`hub/registry.py`,
`record_event`): a converted session hashes the row it lays out (`laid`), every column of it, as
`SELECT *` gives it back after the commit, which `tests/test_registry_row_projection.py` holds on
both databases."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from mendari.core.db import Read, Session


@dataclass
class Opening:
    """The reads of one session's opening, each by a name of its own, in the order added."""

    reads: list[Read] = field(default_factory=list)
    named: dict[str, int] = field(default_factory=dict)

    def read(self, name: str, sql: str, params: Sequence[Any] = ()) -> Opening:
        """Add a read named `name` (once): `sql`, keyed, with its `params`."""
        if name in self.named:
            raise ValueError(f"an opening reads {name!r} once")
        self.named[name] = len(self.reads)
        self.reads.append(Read(sql, tuple(params)))
        return self


def found_in(db: Session, opening: Opening) -> Found:
    """What `opening`'s reads found in `db`: a converted session's opening read them already; in
    any other session each runs when it is first asked for. A converted session is asked only
    with the opening it read (`RuntimeError` for any other): another's read, at the same place
    in its list, would find this one's rows."""
    if db.converted and tuple(opening.reads) != db.reads:
        raise RuntimeError("a converted session is asked only what its own opening read")
    return Found(opening, db)


class Found:
    """The rows each read of an `Opening` found, by its name (none for a read not added)."""

    def __init__(self, opening: Opening, db: Session) -> None:
        self._opening, self._db = opening, db
        self._ran: dict[str, list[dict[str, Any]]] = {}

    def rows(self, name: str) -> list[dict[str, Any]]:
        at = self._opening.named.get(name)
        if at is None:
            return []
        if self._db.converted:
            return self._db.found[at]
        if name not in self._ran:
            read = self._opening.reads[at]
            self._ran[name] = self._db.all(read.sql, read.params)
        return self._ran[name]

    def row(self, name: str) -> dict[str, Any] | None:
        rows = self.rows(name)
        return rows[0] if rows else None


def laid(*rows: Mapping[str, Any]) -> tuple[tuple[str, ...], tuple[tuple[Any, ...], ...]]:
    """The columns and the values of `rows` (each a whole row of one table, its columns in one
    order), as an `Insert` takes them after its table: `Insert("t", *laid(row))`."""
    columns = tuple(rows[0])
    if any(tuple(row) != columns for row in rows):
        raise ValueError("the rows an insert lays out name one list of columns, in one order")
    return columns, tuple(tuple(row.values()) for row in rows)
