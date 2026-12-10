# SPDX-License-Identifier: Apache-2.0
"""The translation of a statement's `?` to psycopg's `%s` (`core/db.py`, `_pg_sql`), which every
statement on Postgres passes: one expression since 0.4.2, held to the character-by-character
reading it replaced, on every short text of the characters it looks at."""

from __future__ import annotations

from itertools import product

import pytest

from mendari.core.db import _pg_sql


def _read_by_character(sql: str, has_params: bool) -> str:
    """The reading `_pg_sql` made up to 0.4.2, kept as its reference."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        j = i + 1
        if sql[i] == "'":
            while j < n:
                if sql[j] == "'":
                    if sql[j + 1 : j + 2] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i + 2) + 1 or n
        elif sql.startswith("/*", i):
            closed = sql.find("*/", i + 2)
            j = n if closed == -1 else closed + 2
        elif sql[i] == "?":
            out.append("%s")
            i = j
            continue
        out.append(sql[i:j].replace("%", "%%") if has_params else sql[i:j])
        i = j
    return "".join(out)


@pytest.mark.parametrize("has_params", [True, False])
def test_every_short_statement_is_translated_as_it_was(has_params: bool) -> None:
    for length in range(6):
        for characters in product("'?%-/*\na", repeat=length):
            sql = "".join(characters)
            assert _pg_sql(sql, has_params) == _read_by_character(sql, has_params), repr(sql)


@pytest.mark.parametrize(
    ("sql", "sent"),
    [
        ("SELECT a FROM t WHERE b = ? AND c = ?", "SELECT a FROM t WHERE b = %s AND c = %s"),
        ("SELECT '?' , 'it''s ?', ?", "SELECT '?' , 'it''s ?', %s"),
        ("SELECT ? -- why?\n, ?", "SELECT %s -- why?\n, %s"),
        ("SELECT /* ? \n ? */ ?", "SELECT /* ? \n ? */ %s"),
        ("SELECT a LIKE 'x%' AND b % ? = 0", "SELECT a LIKE 'x%%' AND b %% %s = 0"),
    ],
)
def test_only_a_placeholder_is_translated(sql: str, sent: str) -> None:
    assert _pg_sql(sql, True) == sent
