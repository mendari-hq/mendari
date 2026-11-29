# SPDX-License-Identifier: Apache-2.0
"""The engineering standard stays true to the repository (docs/engineering-standard.md): its
statements are numbered in order, every test file and CI job a row names under "Held by"
exists, a row with nothing held says what is still to hold, and the number of statements with
something still to hold only goes down (`STILL_TO_HOLD`). A check that was renamed or removed
fails here, and so does a statement that quietly lost what held it."""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

import yaml

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "docs" / "engineering-standard.md"
WORKFLOWS = ROOT / ".github" / "workflows"
STATEMENTS = 15
# How many statements still have something to hold. Lower it when a statement becomes fully
# held (its "Still to hold" cell is emptied). It is never raised: a statement that loses a
# check is a regression, not a new plan.
STILL_TO_HOLD = 14


class Row(NamedTuple):
    number: int
    statement: str
    held: str
    still: str


def rows() -> list[Row]:
    """The table's rows: a number, the statement, what holds it and what is still to hold."""
    found = []
    for line in STANDARD.read_text().splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[0].isdigit():
            found.append(Row(int(cells[0]), cells[1], cells[2], cells[3]))
    return found


def jobs() -> set[str]:
    names: set[str] = set()
    for path in WORKFLOWS.glob("*.yml"):
        names |= set(yaml.safe_load(path.read_text()).get("jobs", {}))
    return names


def test_the_statements_are_numbered_in_order() -> None:
    numbers = [row.number for row in rows()]
    assert numbers == list(range(1, STATEMENTS + 1)), "the table's shape or its count changed"
    for row in rows():
        assert row.statement.startswith("**"), f"statement {row.number} does not open in bold"


def test_every_check_a_statement_names_exists() -> None:
    files: set[str] = set()
    named_jobs: set[str] = set()
    for row in rows():
        files |= set(re.findall(r"`(tests/[\w/.-]+)`", row.held))
        for sentence in re.findall(r"\bjobs? ((?:`[\w-]+`(?:, | and )?)+)", row.held):
            named_jobs |= set(re.findall(r"`([\w-]+)`", sentence))
    assert files and named_jobs, "no test file or no job named: the table's shape changed"
    assert sorted(path for path in files if not (ROOT / path).is_file()) == []
    assert sorted(named_jobs - jobs()) == []


def test_a_statement_holds_something_or_says_what_is_still_to_hold() -> None:
    for row in rows():
        assert row.held or row.still, f"statement {row.number} names neither"


def test_what_is_still_to_hold_only_goes_down() -> None:
    still = [row.number for row in rows() if row.still]
    assert len(still) <= STILL_TO_HOLD, (
        f"statements {still} have something still to hold, more than {STILL_TO_HOLD}: "
        "a statement lost what held it"
    )
    assert len(still) == STILL_TO_HOLD, (
        f"{len(still)} statements have something still to hold: lower STILL_TO_HOLD to "
        f"{len(still)} in this file"
    )


def test_this_page_is_held_by_this_file() -> None:
    last = rows()[-1]
    assert "executable" in last.statement
    assert f"`tests/{Path(__file__).name}`" in last.held
    assert last.still == ""
