# SPDX-License-Identifier: Apache-2.0
"""Branch coverage, held to floors that only rise, and the lines a change touched.

    uv run coverage combine && uv run coverage json      # the run's data, as one report
    uv run python scripts/check_coverage.py [--report var/coverage/coverage.json]
        [--base REF ...] [--pull-request] [--summary FILE] [--update] [--history N]

The suite runs under coverage.py with branch measurement (`[tool.coverage.run]` in
pyproject.toml), its subprocesses too (the command line and the servers tests start), in CI's
job `coverage-run`: the 3.12 suite on SQLite and Postgres, in three parts side by side
(`--suite-part`, tests/support/suite_parts.py); the job `coverage` puts each process's data
together. This reads the JSON report of that data and holds it to
`tests/baselines/coverage.json`:

- **Floors.** For the package as a whole and for each part of it (each subpackage of
  `mendari`, `core`, `server` and the rest, and the modules directly under it together, as the
  part `mendari`: `cli`, `install` and the rest), two figures: the share of statements run
  (`lines`) and the share of branches taken (`branches`, each way a condition can go). A
  figure under its floor fails. A part with no floor fails, and so does a floor of a part that
  is gone. Each module's figure is in the report and nowhere else: splitting a module moves no
  floor. The suite runs the same lines from one run to the next, on a developer's macOS as on
  CI's Linux, whole or in parts (2026-11-29: whole on a Mac, whole on CI, and in CI's three
  parts, not one line or branch apart), so `margin`, the room a floor leaves under what was
  measured, is for a change that rightly lowers a figure a little (a well-tested feature
  removed), not for chance: `margin.points`, or `margin.count` statements (or branches) more
  left unrun, whichever is more room, so that a small part's floor leaves room for a statement
  or two and a large one's for a tenth of a point.
- **A floor that could rise.** A floor more than `slack` points under the one `--update` would
  write fails, and says what to raise it to, so that a floor never sits far under what the suite
  runs; nearer than that it is only said. On a pull request (`--pull-request`) it is a notice
  and does not fail: main's protection is not strict (its ruleset, read 2026-12-03), so two pull
  requests measured apart, each within `slack`, can together put main over it, and no later pull
  request is to fail for that. A push to main fails, and the floors are raised by a change of
  their own. Raising `slack` or `margin` would switch that off without lowering a floor, so each
  is held to the merge base as a floor is.
- **Every file is measured.** A file of the package the report does not hold fails: a folder
  without `__init__.py` is not walked, and its code would be measured by nothing. So does each
  symlink in the package, whatever it links to: git's diff writes the link, not the code, and
  coverage.py names the code by where it really is (the seventh re-check's finding 3; the package
  holds none). Paths are compared in Unicode's composed form (`nfc`), the report's, git's and the
  disk's alike. A name the disk holds decomposed, on a filesystem that tells the two forms apart
  (Linux's), is then no file of the checkout by its composed name, and is refused, exit status 2,
  as a file the report holds and the checkout does not (a limit; on 2026-12-04 every name in the
  package was ASCII).
- **The gate code is complete.** Every statement and branch of the files `changed.complete`
  names (`core/policy.py`, `core/spec.py`, `core/workflow_runs.py`, `log_format.py`) runs, and
  coverage excludes none of their lines.
- **Every statement can run.** Code that cannot be reached where it stands (after a `return`, a
  `raise`, a `continue` or a `break` of its block, under a condition that is always false) is no
  statement to coverage.py, since Python's compiler drops it, so neither a floor nor the lines a
  change touched would measure any of it, however much there is (the sixth re-check's finding 2:
  a definition moved to after a `return`, and a `return` moved above one). Each statement of the
  package that is code and that coverage.py neither counts nor excludes fails, wherever it is and
  whatever wrote it, named by its file and line (`unreachable`); what coverage.py may leave
  uncounted wherever it stands is none (a constant on its own, as a docstring is; a name's
  annotation with no value; `global`, `nonlocal`). Of main's 177 changes of the package's Python
  (2026-12-04), none would have failed, and the package held none. Neither mypy as the project
  configures it nor ruff refuses such code (tried). What the compiler drops on purpose in one
  idiom is not named (`_kept`): a statement `yield` or `yield None`, which makes its function a
  generator and does nothing else (an abstract generator's, an empty one's, `collections.abc`'s
  `while False: yield None`; the seventh re-check's finding 5). Nor, by one rule, is code only
  `python -O` runs: a statement the compiler drops without its optimizations and keeps with them
  (`_compiled`, which compiles each file both ways: the `else` of `if __debug__:`, the body of `if
  not __debug__:`, code after an `assert False`; the eighth re-check's finding 6), though what it
  holds that the compiler drops even so is named. Nothing measures either: the suite runs neither,
  and runs without `-O`. A function named `__annotate__` is named too, in its own words:
  coverage.py skips each by its name, as Python 3.14 makes them for annotations, so nothing
  measures one (the package holds none). A line meant never to run is kept with `# pragma: no
  cover` and the reason in a comment, as each failure says. The check refuses to run with
  Python's optimizations on (`python -O`, `PYTHONOPTIMIZE`), exit status 2: its compiler then
  drops every `assert`, which coverage.py's reading in the check's process would count no more,
  and each would be named.
- **The lines a change touched.** The statements and branches in `src/` that a change adds or
  modifies, against its merge base with `--base`, as git's own defaults write the change, whatever
  this machine's git settings, the repository's attributes or this machine's environment say
  (`diff_arguments`, which answers each setting git has for a diff today: git still reads the
  repository's own configuration, and a setting it adds later, set there, is not asked for; git runs
  in an environment built from nothing, `git_environment`, and its output is read as bytes; what it
  writes otherwise than asked, a path it would still quote, a line it does not write so, a carriage
  return no newline follows, a symlink's or a submodule's mode, is refused, exit status 2), with
  the package's Python on disk as HEAD holds it, byte for byte (`as_committed`: each `.py` file on
  disk hashed as git hashes a blob, with no filter, and held to HEAD's tree, whatever git's index,
  configuration or ignore rules say; a file changed, added, renamed, deleted or ignored and not
  committed is refused, exit status 2, since the check reads the change from git and the code
  from the disk; the eighth re-check's finding 7, and the ninth's finding 4: `git status`, read
  until the eleventh fix round, says nothing of a file the index marks `--assume-unchanged` or
  `--skip-worktree`): their share run must reach `changed.threshold`, and in the files
  `changed.complete` names, every one of them must run. Given more than one base (CI gives a pull
  request's base and main, since a pull request retargeted runs nothing again: GitHub's documented
  behaviour, not tried), the change must hold against each. A change to any line of a statement
  changes the statement (coverage.py counts it, and the branches out of it, by its first line). A
  file the change touched that the report does not hold fails. What coverage does not measure of
  them is named and not counted: a statement it excludes (`# pragma: no cover`, `exclude_also`),
  whichever of its lines changed, and one marked `# pragma: no branch`, whose branches it does not
  measure; in the gate code each fails. Code a move
  brought is not counted, and each move is named: a whole definition (a function or a class, its
  decorators included), or the whole body of one whose header changed, that the change removed in
  one place and added in another, the same code on both sides as `ast` reads it (re-indented whole,
  its docstrings as Python 3.13 compiles them), a body under a header of the same kind of
  definition; either holding 20 letters and digits or more of code the two share as `ast` reads
  it (`MOVED_CHARACTERS`, `_shared`: no comment, no layout, no docstring; the whole definition, or
  the body and its `def` or `class` line and its decorators where each is unchanged), since fewer
  (a `return None`, a `pass`) tells no move from new code written alike (the ninth re-check's
  finding 1: the tenth fix round dropped this floor without a word, and three new definitions
  whose short bodies equalled those of definitions the change deleted passed as moved), and code
  of 20 or more that a change deletes and writes elsewhere under another name is taken as moved,
  however it came to be written (a limit: a `raise NotImplementedError` holds 24); either only
  where its old definition is gone (no definition of its own name, the last
  part of its name in its file, `parse` of `DoseParser.parse`, stands after the change in the file
  the old one became, nor anywhere the change writes one, whatever the change made of that file, of
  the class or the function it was defined in, or of a block around it: renamed, as git reads a
  rename or past it, removed, added, rewritten or moved; so that one rewritten in place, under its
  class's new name too, is not moved, nor one whose twin of its name stays, and a definition added
  twice is new in both places; and a definition of its own name that the change leaves standing
  there, another class's `parse`, makes the move new code as well, and so does one the change writes
  anywhere, another class's `parse` edited or moved in the same change, or a method of a class the
  change moves, since a class moved whole writes every line of it: both halves fail closed. On
  2026-12-04, 146 of the package's 3,957 definitions share their own name with another in their
  file, 55 of them `__init__`, and 1,216 with another somewhere in the package, 86 of them
  `__init__`; four refactors that only move code count as new code so (the sixth re-check's
  `moves/probe_honest6.py`: two classes' methods of one name, each moved to a mixin; a method moved
  to a base class, beside an edit to another class's method of its name; a function moved apart from
  a class moved whole that holds a method of its name; a function moved out of a file in which a
  class keeps a method of its name), and none of main's 177 changes of the package's Python paid
  it), and where it sits in no block it did not sit in, each part of a block held by what decides
  whether it runs (`_HEADERS`: an `if`'s body or its `else`, by its condition; a loop's body, by
  what it loops over, and its `else` by its body too; a `try`'s handlers and its `else`, by its
  body; a handler, by its exception and those of the handlers before it; a `with`, by what it
  enters; a `case`, by its pattern and guard and those of the cases before it), and in no more
  functions than it did, since code moved under a new `def` or `if` runs later, or never; into a
  class, or out of a function or a block, it runs as soon as it did (`moves`), so that splitting a
  file is not new code. Which definition a moved one was is told from what the change takes out and
  writes, never from the order of the diff's files, which git gives by their names (the seventh
  re-check's finding 1: a body taken out of one function and given to two, the copy nothing ran
  passed as moved where its file came first, and renaming a file changed the verdict): code whose
  body the change takes out of as many definitions as it writes it in moved, and code copied too
  (taken out of one, written in two) or that could have come from either of two (taken out of two,
  written in one) is new code in each place; of several definitions of one body, each is paired with
  the one of its own name, or is new code (`_paired`; `tests/test_coverage_floors.py` holds every
  order of each change it makes, draws changes whose verdict no order and no naming of their files
  changes, and draws changes whose verdict it holds to the one this record gives). The check
  decides every change twice, in git's order of its files and in the reverse with the files named
  so that their names sort the other way, and two verdicts end it in words, exit status 2, a
  defect of the check and not of the change (`decided_twice`; the eighth re-check's finding 2: on
  CI the property test draws one fixed set). A move is found by its code, each definition the
  change writes paired with the one it takes out of the same body, not by how git's diff lines
  its lines up (until the tenth fix round, a move was a run of lines one hunk adds equal to a run
  another takes out: of two definitions moved together whose order the change swapped, one
  counted as new code, and so did a definition git cut where it aligned a line of it with an
  unchanged one, a decorator two classes share, 14 of #388's moves in part). Two moves found in one
  file are said by how they relate: of the same lines, one (the whole one, then the one from the
  first file and line); one strictly inside another, the other; partly over each other or apart,
  each. Every line of every move found is excused (`_said_once`; the eighth re-check's finding 1:
  a class whose body is one definition, moved under a header that changed, was two moves of the
  same lines, which dropped each other). What stays a move though it may never run where it lands
  (`tests/test_coverage_floors.py` holds each): whether anything calls a moved definition is not
  read, so a function moved to a module nothing imports stays a move, though its callers now call
  another of a new name, or what its name is bound to in its place otherwise than by a definition
  (`parse_dose = float`): only a definition of its own name is read as standing there, since an
  import of the moved code back into its old file binds its name too, and is a move and its
  re-export; a function counts by its kind, not its name, so a definition moved from one function's
  body into another's stays a move, though nothing may call the new function, since #388's split of
  `server/app.py` moved its handlers so, from `create_app` into the `add_*_routes` it calls (held to
  the function's name, 2,064 of the 7,473 lines below would have counted as new); a block is the
  same where its kind, its part and its header read the same, wherever it is, so a definition moved
  under the `if ENABLED:` of another module stays a move, though `ENABLED` is bound otherwise there;
  and where in a body it sits is not read, so one moved to after a `return` of the function it lands
  in is taken as moved, and fails as code that cannot run (above). What the other limits let
  through, which can run and may never, is measured by the floors of its part of the package, as
  statements coverage.py counts that the suite did not run, and by nothing else: a floor leaves
  under what the suite runs `margin`, and at most `slack` more (on 2026-12-03, 2 to 11 statements a
  part, 7 of `server`'s 7,152: the fourth re-check). Code a change leaves unrun without writing a
  line of it is no line it touched: the floors measure it where it can run, and where the change
  left it unable to run at all (a `return` moved above a function: git's diff moves the one line),
  it fails as code that cannot run. Nothing else is a move, so new code cannot pass as moved because
  the change removed its twin elsewhere (the re-check: an `except ValueError:` and its `return
  None`; the ninth re-check: a new function or property whose one statement, a `return None` or
  a `return self._name`, is the body of a definition the change deletes, under any name, or a new
  method named as a deleted class's `close` and doing nothing as it did), nor because its lines,
  each stripped, are an old definition's (the second re-check: a line
  re-nested into an `if` on the way, a string's text re-indented, a class's body under a function's
  header, a rewritten function's old body given to a new one), nor because a definition moved whole,
  under a new `def`, `if`, `try`, `with` or loop, or with its old definition left in its file,
  rewritten (the third re-check: a class moved into a function, a function under a false `if`, a
  rewritten function's old definition added whole elsewhere, a body under a nested function's
  header), nor because the one that took its place is in its file under the file's new name (the
  fourth re-check: the file renamed in the same change), in a file renamed past what git reads as a
  rename (to git, one removed and another added), or in another file the change writes it in, nor
  because it is there under its class's or its function's new name, or in none, or its twin is (the
  fifth re-check: the class around it renamed in the same change; its family, each shape in
  `tests/test_coverage_floors.py`'s `NOT_MOVED`: the class or the function around it renamed,
  removed, added, made the other kind, rewritten, or moved to another file under a new name, with
  its file renamed or not, and a block around it rewritten, taken away or added). On main's last 60
  changes (2026-11-30) this kept the moves of the two refactors that only moved code, 4,721 of the
  5,489 lines matched by content alone in `core/audit.py`'s split into a package (#387) and 2,524 of
  2,910 in `server/app.py`'s into route modules (#388), the rest code at module level, which runs on
  import, and functions edited as they moved; and of the 614 lines content alone matched in 17 other
  changes, feature work, it kept 11, the rest lines of functions those changes wrote or edited,
  matched to lines removed elsewhere (twins, and code reworked as it moved), and code at module
  level: each now counted where it lands. Held to the same code on both sides (the second re-check's
  finding 3), it excuses the same 7,473 of the 76,090 lines those 60 changes added, and the same 11
  of them fail; and held to where the code sits, each block by its header, and to its old definition
  being gone (the third re-check's finding 1), the same again, 342 whole definitions and 16 bodies
  moved, none of them deeper, under another block or left behind (2026-12-03, the third re-check's
  `cost_whole_rule.py`); and with what is left behind looked for in the file the old one became and
  in all that the change writes (the fourth re-check's finding 1), the same again on main's last 60
  changes of 2026-12-03 (74,194 lines added; the same script); and with it looked for by its own
  name, and a handler or a case held by those before it too (the fifth re-check's findings 1 and 2),
  the same again, the same 342 whole definitions and 16 bodies (the seventh fix round's
  `rules_compared.py`, move by move against the rule before it). Read from every run whatever the
  order of the diff's files (the seventh re-check's finding 1), it excuses 8,060 lines, 382 whole
  definitions and 16 bodies, and the same 11 of the 60 fail (2026-12-04, the same script): the 40
  more are each a definition the two refactors moved unchanged (a class of `server/app.py` moved to
  `agent_routes.py`; `_Retention`'s methods moved to `_retention.py`), which the rule before missed,
  since a run it refused kept the lines from any other run. On all 177 of main's changes of the
  package's Python, 8,175 lines, 393 whole definitions and 16 bodies, where the rule before took
  7,579, 352 and 16 (the sixth re-check's `moves_all_history.py`). With moves found by their code,
  and those of the same lines said once (2026-12-04, the tenth fix round, the same two scripts),
  8,208 lines, 401 whole definitions and 2 bodies on the 60, the same 11 failing, and 8,323, 412
  and 2 on the 177, every difference in #388: 5 functions it moved with others whose order it
  swapped (`newest_signed`, `_takes_json`, `_media_type`, `_refuse`, `require_cron`), and 14
  taken whole where the rule before took their bodies, git's diff having aligned a decorator line
  of each with an unchanged one; every line excused before is excused still, and none of main's
  177 changes holds a definition the rule's own conditions take as moved by its code and it does
  not (the tenth fix round's `missed_by_runs_177.py`: the runs missed those 14, 99 lines). With
  the least size restored on the code a move's two definitions share (2026-12-04, the eleventh
  fix round, the same scripts), the same again, move for move: 8,323 lines, 412 whole definitions
  and 2 bodies on the 177, the fewest letters and digits a move taken holds 27 (the ninth
  re-check's `small_moves_177.py`), and the same 15 of the 149 changes whose lines still stand
  failing. The
  threshold is set from evidence that `--history N` reproduces: what the suite runs of the
  statements and branches each of main's last N changes left standing (`git blame`, each line of
  a statement counted with it), the package on disk held to HEAD as above (`as_committed`: blame
  gives HEAD's lines, and the report the disk's; the ninth re-check's finding 4). On
  2026-11-30, of the last 60 (the newest this change's own move of the validators): the median ran
  95.74%, a tenth under 86.34%; 11 under 90% (most of them feature work of October and early
  November), 2 under 85%, and each of the last 15 at 95.26% or more. 90% holds a change to what the
  suite does now and fails one that leaves a tenth of its code unrun, as those 11 did; 85% would
  have failed 2.

`--update` writes the floors from this report: each figure less its margin, rounded down, and
never under the floor already there. A floor only rises: `tests/test_coverage_floors.py` fails
one lower than the merge base held (with the branch the change merges into), unless the file
names it under `lowered` with the reason a reviewer accepted (as a writer's pin records a
compatible change); `--update` clears `lowered`, whose work is done once the change is merged,
and until then a reason the merge base already held excuses no further lowering. Run it on the
JSON report the job `coverage` keeps as its artifact, so that floors are CI's figures.
`--summary` writes the report as Markdown (CI gives it the job's summary).

Each file of the package is read as Python and git both read it (`source_text`): a file of the
package that begins with a byte order mark, that holds a carriage return no newline follows
(which ends a line to Python and not to git), or that is not UTF-8, is refused, exit status 2,
whether a change touches it or not; and so is a file the report holds that the checkout does not.
The package holds none of these (2026-12-04), nor did any file of main's 177 changes of its Python.

**The checks' threat model.** The checks are for honest contributors, who make mistakes, and
CI's clean checkout of a change is the authority: what a check finds there is its verdict. An
honest change that gets a wrong verdict is a defect of the check, and is fixed. A change
written on purpose to get around a check is a matter for code review, not for the check. So the
rules above are measured on honest changes (main's history, and each rule's tests), each limit
is stated where it is, and a change shaped to pass one of them is for its reviewer to see.

Exit status: 0 when every figure holds, 1 when one does not, 2 when the report, the baseline, the
change or a file of the package cannot be read so, when the package's Python on disk is not
HEAD's, when the move rule gives a change two verdicts, or when Python's optimizations are on.
"""

from __future__ import annotations

import argparse
import ast
import bisect
import copy
import functools
import inspect
import json
import math
import os
import re
import subprocess
import sys
import types
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "tests" / "baselines" / "coverage.json"
REPORT = ROOT / "var" / "coverage" / "coverage.json"
FORMAT = "mendari-coverage/1"
PACKAGE = PurePosixPath("src/mendari")
TOTAL = "total"
KINDS = ("lines", "branches")
ABOUT = (
    "Branch coverage of the package and of each part of it, as floors that only rise "
    "(scripts/check_coverage.py): `lines` is the share of statements the suite runs, "
    "`branches` the share of branches it takes, measured in CI's job `coverage-run` (the 3.12 "
    "suite on SQLite and Postgres, in parts), the subprocesses its tests start included. "
    "`margin` is the room `--update` leaves under a figure: `points`, or `count` statements "
    "(or branches) more unrun, whichever is more. `--update` writes the floors from CI's "
    "report; `changed` holds the lines a change touches."
)
_HUNK = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old>\d+))? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@"
)
# The fewest letters and digits the code a definition the change writes shares with the one it
# was must hold for a move, as `git diff --color-moved` counts a moved block's (`_shared`, as
# `ast` reads the code: no comment, no layout, no docstring): fewer (a `return None`, a `pass`)
# tells no move from new code written alike, and is new code (the ninth re-check's finding 1: the
# tenth fix round dropped this floor, which the runs of lines held, without a word).
MOVED_CHARACTERS = 20
# How a file of the checkout is read, by its path relative to the repository; None if none.
Reader = Callable[[str], str | None]
# A carriage return that ends a line to Python (and to coverage.py) and not to git: one that no
# newline follows.
_LONE_RETURN = re.compile(rb"\r(?!\n)")


def checkout(path: str) -> str | None:
    """A file of the checkout, by its path relative to the repository (`source_text`); None if
    none."""
    file = ROOT / path
    return source_text(file.read_bytes(), path) if file.is_file() else None


def source_text(data: bytes, path: str) -> str:
    """A module's source, from its bytes, as the check reads it: UTF-8, each line where git and
    Python both end it. Refused (`ValueError`, naming the file), never read otherwise, is a file
    that begins with a byte order mark (Python reads one, and coverage.py's parser does not: the
    check ended in a traceback, the seventh re-check's finding 9), one with a carriage return no
    newline follows, which ends a line to Python and not to git, so that a line of git's diff is
    another line to Python (the seventh re-check's finding 2), and one that is not UTF-8. A
    carriage return before a newline is read as Python and coverage.py read it, the one line
    end."""
    if data.startswith(b"\xef\xbb\xbf"):
        raise ValueError(
            f"`{path}` begins with a byte order mark, which the check does not read (`ruff "
            "format` takes it out)"
        )
    if (lone := _LONE_RETURN.search(data)) is not None:
        line = data.count(b"\n", 0, lone.start()) + 1
        raise ValueError(
            f"`{path}`: line {line} to git holds a carriage return that ends a line to Python "
            "and not to git"
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"`{path}` is not UTF-8: {error}") from None
    return text.replace("\r\n", "\n")


def git_environment() -> dict[str, str]:
    """The environment every git command of the check runs in, built from nothing (the seventh
    re-check's finding 4: `GIT_LITERAL_PATHSPECS`, set where the check ran, made git read the
    package's pathspecs as names and write no change, and unrun code passed): `PATH`, to find
    git; a UTF-8 locale; and no configuration but the repository's own and the `-c` flags
    (`GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL` the null device, `GIT_ATTR_NOSYSTEM`; with no
    `HOME`, no global attributes either), whose settings `diff_arguments` answers. git finds the
    repository from the folder it runs in (`ROOT`). No other variable of this machine's reaches
    it, whatever it is named."""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
    }


def run_git(*arguments: str, given: bytes | None = None) -> bytes:
    """What git writes for `arguments` (`given` on its standard input), run in the repository with
    `git_environment`, as bytes: read as text, Python's universal newlines would end a line at a
    carriage return, where git does not. `subprocess.CalledProcessError` where git fails."""
    return subprocess.run(
        ["git", *arguments],
        cwd=ROOT,
        env=git_environment(),
        input=given,
        capture_output=True,
        check=True,
    ).stdout


@dataclass
class Figure:
    """What the suite ran of some code: its statements and its branches, and how many of each."""

    statements: int = 0
    run: int = 0
    branches: int = 0
    taken: int = 0

    def add(self, other: Figure) -> None:
        self.statements += other.statements
        self.run += other.run
        self.branches += other.branches
        self.taken += other.taken

    def counts(self, kind: str) -> tuple[int, int]:
        """How many statements there are and ran (`lines`), or branches and were taken."""
        return (self.statements, self.run) if kind == "lines" else (self.branches, self.taken)

    def percent(self, kind: str) -> float | None:
        """The share run (`lines`) or taken (`branches`), in percent; None for code with none."""
        whole, part = self.counts(kind)
        return 100.0 * part / whole if whole else None

    @property
    def combined(self) -> float | None:
        """coverage.py's own figure: statements run and branches taken, over both."""
        whole = self.statements + self.branches
        return 100.0 * (self.run + self.taken) / whole if whole else None


def part_of(path: str) -> str | None:
    """The part of the package a file belongs to: its subpackage (`core`), or, for a module
    directly under the package (`cli.py`), the package's own part (`mendari`). None for a file
    outside the package."""
    parts = PurePosixPath(path).parts
    root = PACKAGE.parts
    if parts[: len(root)] != root or len(parts) <= len(root):
        return None
    rest = parts[len(root) :]
    return rest[0] if len(rest) > 1 else PACKAGE.name


def figure_of(file: Mapping[str, Any]) -> Figure:
    summary = file["summary"]
    return Figure(
        statements=summary["num_statements"],
        run=summary["covered_lines"],
        branches=summary.get("num_branches", 0),
        taken=summary.get("covered_branches", 0),
    )


def files_of(report: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The report's files that belong to the package, by path relative to the repository, in
    Unicode's composed form (`nfc`)."""
    if not report.get("meta", {}).get("branch_coverage"):
        raise ValueError("the report was not measured with branches ([tool.coverage.run] branch)")
    found = {}
    for name, file in report["files"].items():
        path = Path(name)
        if path.is_absolute():
            try:
                path = path.resolve().relative_to(ROOT)
            except ValueError:
                continue  # not this checkout's
        if part_of(path.as_posix()) is not None:
            found[nfc(path.as_posix())] = file
    return found


def nfc(path: str) -> str:
    """A path in Unicode's composed form, as git holds one on macOS (`core.precomposeUnicode`,
    its default there), where the disk, and so coverage.py, may give the same name decomposed
    (the seventh re-check's finding 4: `dosé.py` named so failed as not measured). Every path
    the check compares is read so: the report's, git's and the disk's."""
    return unicodedata.normalize("NFC", path)


def parts(files: Mapping[str, Mapping[str, Any]]) -> dict[str, Figure]:
    """The figure of the whole package (`total`) and of each of its parts."""
    found: dict[str, Figure] = {TOTAL: Figure()}
    for path, file in files.items():
        figure = figure_of(file)
        found[TOTAL].add(figure)
        found.setdefault(part_of(path) or TOTAL, Figure()).add(figure)
    return found


def modules(files: Mapping[str, Mapping[str, Any]]) -> dict[str, Figure]:
    return {path: figure_of(file) for path, file in sorted(files.items())}


def unmeasured(files: Mapping[str, Mapping[str, Any]], root: Path | None = None) -> list[str]:
    """Each Python file of the package in the checkout (`root`, the repository's by default)
    that the report does not hold: coverage walks a package's folders for files no process
    imported, but not a folder without `__init__.py`, whose code nothing would then measure. And
    each symlink in the package, whatever it links to (the seventh re-check's finding 3: a folder
    of the package that linked to one outside it was measured by nothing, since `Path.rglob` does
    not follow a link to a folder, coverage.py names a file by where it really is, and git's diff
    writes the link, not the code; the package holds none)."""
    root = ROOT if root is None else root
    walked = sorted((root / PACKAGE).rglob("*"))
    links = [nfc(path.relative_to(root).as_posix()) for path in walked if path.is_symlink()]
    on_disk = [
        nfc(path.relative_to(root).as_posix())
        for path in walked
        if path.suffix == ".py" and not path.is_symlink()
    ]
    return [
        f"{path}: a symlink in the package, which nothing measures: git's diff writes the link, "
        "not the code, and coverage.py names the code by where it is"
        for path in links
    ] + [
        f"{path}: a file of the package that coverage did not measure (a folder without "
        "`__init__.py` is not walked)"
        for path in on_disk
        if path not in files
    ]


# -- the floors ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Margin:
    """The room `--update` leaves under a figure: `points`, or `count` statements (or
    branches) more left unrun, whichever is more."""

    points: float
    count: int


@dataclass
class Baseline:
    floors: dict[str, dict[str, float]]
    margin: Margin
    slack: float
    threshold: float
    complete: list[str]
    # A floor this change lowers on purpose, as `<part> <kind>`, and why (`tests/
    # test_coverage_floors.py` accepts no other lowered floor).
    lowered: dict[str, str] = field(default_factory=dict)

    @classmethod
    def read(cls, path: Path) -> Baseline:
        return cls.parse(path.read_text(encoding="utf-8"), str(path))

    @classmethod
    def parse(cls, text: str, name: str = "the baseline") -> Baseline:
        held = json.loads(text)
        if held.get("format") != FORMAT:
            raise ValueError(f"{name} is not a {FORMAT} file")
        changed, margin = held["changed"], held["margin"]
        return cls(
            floors={part: dict(floor) for part, floor in held["floors"].items()},
            margin=Margin(points=float(margin["points"]), count=int(margin["count"])),
            slack=float(held["slack"]),
            threshold=float(changed["threshold"]),
            complete=list(changed["complete"]),
            lowered=dict(held.get("lowered", {})),
        )

    def write(self, path: Path) -> None:
        """One part a line, so that a floor raised is a line changed."""
        lines = [
            f"    {json.dumps(part)}: {json.dumps(self.floors[part])}"
            for part in sorted(self.floors, key=lambda name: (name != TOTAL, name))
        ]
        head = {
            "format": FORMAT,
            "about": ABOUT,
            "margin": {"points": self.margin.points, "count": self.margin.count},
            "slack": self.slack,
            "changed": {"threshold": self.threshold, "complete": self.complete},
            "lowered": self.lowered,
        }
        text = json.dumps(head, indent=2)[:-2]
        path.write_text(text + ',\n  "floors": {\n' + ",\n".join(lines) + "\n  }\n}\n", "utf-8")


def floor_of(figure: Figure, kind: str, margin: Margin) -> float | None:
    """The floor `--update` writes for a figure: what was measured less the larger room of
    `margin.points` and `margin.count` statements (or branches) more unrun, rounded down to a
    hundredth and never under 0. None for code with no statement (or branch)."""
    whole, part = figure.counts(kind)
    if not whole:
        return None
    room = max(margin.points, 100.0 * margin.count / whole)
    return max(0.0, math.floor((100.0 * part / whole - room) * 100 + 1e-9) / 100)


@dataclass
class Verdict:
    """The figures against their floors. Each line names the part, the figure and the floor."""

    below: list[str] = field(default_factory=list)  # under the floor: fails
    above: list[str] = field(default_factory=list)  # could rise more than `slack`: fails on main
    raisable: list[str] = field(default_factory=list)  # could rise, within `slack`: said
    new: list[str] = field(default_factory=list)  # a part with no floor: fails
    gone: list[str] = field(default_factory=list)  # a floor of a part that is gone: fails

    def failed(self, pull_request: bool = False) -> bool:
        """Whether a figure fails: on a pull request, a floor that could rise is a notice."""
        return bool(self.below or self.new or self.gone or (self.above and not pull_request))


def judge(figures: Mapping[str, Figure], baseline: Baseline) -> Verdict:
    verdict = Verdict()
    for part in sorted(figures, key=lambda name: (name != TOTAL, name)):
        floors = baseline.floors.get(part)
        if floors is None:
            verdict.new.append(f"{part}: no floor (`--update` writes one)")
            continue
        for kind in KINDS:
            value = figures[part].percent(kind)
            raised = floor_of(figures[part], kind, baseline.margin)
            if value is None or raised is None or kind not in floors:
                continue
            floor = floors[kind]
            if value < floor:
                verdict.below.append(f"{part} {kind}: {value:.2f}% under its floor {floor:.2f}%")
            elif raised - floor > baseline.slack:
                verdict.above.append(
                    f"{part} {kind}: {value:.2f}%, and its floor {floor:.2f}% could rise to "
                    f"{raised:.2f}, more than {baseline.slack:g} points: raise it (`--update "
                    "--report` on this job's coverage.json)"
                )
            elif raised > floor:
                verdict.raisable.append(
                    f"{part} {kind}: {value:.2f}%, its floor {floor:.2f}% could be {raised:.2f}"
                )
    verdict.gone = [
        f"{part}: a floor, and no such part" for part in sorted(set(baseline.floors) - set(figures))
    ]
    return verdict


def updated(figures: Mapping[str, Figure], baseline: Baseline) -> Baseline:
    """The floors this report gives: each figure less its margin, never under the floor there,
    for the parts there are (a part gone loses its floor)."""
    floors: dict[str, dict[str, float]] = {}
    for part, figure in figures.items():
        held = baseline.floors.get(part, {})
        floors[part] = {}
        for kind in KINDS:
            raised = floor_of(figure, kind, baseline.margin)
            if raised is not None:
                floors[part][kind] = max(held.get(kind, 0.0), raised)
    return Baseline(floors, baseline.margin, baseline.slack, baseline.threshold, baseline.complete)


def fallen(before: Baseline, now: Baseline, parts_now: set[str]) -> list[str]:
    """What `now` lowered of what `before` held, with no reason given: a floor, or the rule
    that a floor far under what the suite runs fails, loosened (`slack`, and either side of
    `margin`, raised), unless `lowered` names it (`<part> <kind>`, `slack`, `margin points`,
    `margin count`) with a reason of a sentence that `before` did not hold: a reason left there
    by an earlier change excuses only that change. Then, with no excuse, the threshold for the
    lines a change touches, and a file that must be complete (unless it is gone). A part no
    longer in the package takes its floors with it."""
    said = []

    def unexcused(key: str, was: object, held: object) -> None:
        reason = now.lowered.get(key, "").strip()
        if len(reason) < 20:
            said.append(f"{key}: {was} -> {held}, and `lowered` gives no reason")
        elif reason == before.lowered.get(key, "").strip():
            said.append(
                f"{key}: {was} -> {held}, and the reason `lowered` gives is an earlier "
                "change's, which the merge base held already"
            )

    for part, floors in before.floors.items():
        if part not in parts_now:
            continue
        for kind, floor in floors.items():
            held = now.floors.get(part, {}).get(kind)
            if held is None or held < floor:
                unexcused(f"{part} {kind}", floor, held)
    loosened = [
        ("slack", before.slack, now.slack),
        ("margin points", before.margin.points, now.margin.points),
        ("margin count", before.margin.count, now.margin.count),
    ]
    for key, was, held in loosened:
        if held > was:
            unexcused(key, was, held)
    if now.threshold < before.threshold:
        said.append(f"changed.threshold: {before.threshold} -> {now.threshold}")
    for path in before.complete:
        if path not in now.complete and (ROOT / path).is_file():
            said.append(f"changed.complete: {path} is no longer held complete")
    return said


def incomplete(files: Mapping[str, Mapping[str, Any]], complete: Iterable[str]) -> list[str]:
    """What fails of the files that must be complete (the gate code), over each whole file:
    one the report does not hold, a statement or a branch that did not run, and a line coverage
    excludes from measuring (all of it is to be measured)."""
    said = []
    for path in complete:
        file = files.get(path)
        if file is None:
            said.append(f"{path}: the gate code, and coverage did not measure it")
            continue
        item = Touched(
            path,
            figure_of(file),
            sorted(file.get("missing_lines", [])),
            sorted((a, b) for a, b in file.get("missing_branches", [])),
        )
        if item.missing or item.partial:
            said.append(
                f"{path}: every line and branch of the gate code runs, and {describe(item)} did not"
            )
        if file.get("excluded_lines"):
            excluded = ", ".join(map(str, sorted(file["excluded_lines"])))
            said.append(
                f"{path}: coverage excludes lines {excluded} of the gate code, all of which is "
                "to be measured"
            )
    return said


def _no_code(node: ast.stmt) -> bool:
    """Whether a statement is one coverage.py may leave uncounted wherever it stands, which is no
    code that cannot run: a constant on its own (coverage.py counts no docstring, and a constant
    elsewhere does nothing), a name's annotation with no value (Python makes no instruction of
    one in a function), `global` and `nonlocal`. On 2026-12-04 the package held 2,841 docstrings,
    3 such annotations, 3 `global` and 2 `nonlocal` uncounted, and no other statement coverage.py
    neither counts nor excludes."""
    return (
        (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
        or (isinstance(node, ast.AnnAssign) and node.value is None)
        or isinstance(node, ast.Global | ast.Nonlocal)
    )


def dropped(source: str | None, excluded: Iterable[int] = ()) -> list[tuple[ast.stmt, bool]]:
    """The statements of `source` that are code and that coverage.py neither counts nor excludes,
    each the outermost of the code it drops, with whether it is in a function named
    `__annotate__`: what it counts is its own reading of the source (`_parsed`: each line Python
    compiles to an instruction, by a statement's first line, a definition's by its own or its
    first decorator's), what it excludes the lines `excluded` names (the report's). Such code is
    code Python's compiler drops, since it cannot be reached where it stands (after a `return`, a
    `raise`, a `continue` or a `break` of its block, under a condition that is always false); or
    the body of a function named `__annotate__`, which coverage.py skips by its name (`coverage/
    bytecode.py`: Python 3.14 names so the functions it makes for annotations), and does not trace
    either (`coverage/sysmon.py`), so nothing measures it. Not named: what the compiler drops on
    purpose in a generator's idiom (`_kept`); and code only `python -O` runs, which the compiler
    drops without its optimizations and keeps with them (`_compiled`: the `else` of `if
    __debug__:`, the body of `if not __debug__:`, code after an `assert False`), though nothing
    measures it either; what such code holds that the compiler drops even so is named. None for a
    source that is not there or does not compile."""
    from coverage.exceptions import NotPython

    if source is None or not source.strip():
        return []
    try:
        tree = ast.parse(source)
        held = _parsed(source).statements | set(excluded)
        plain, optimized = _compiled(source, 0), _compiled(source, 1)
    except (SyntaxError, ValueError, NotPython):
        return []
    found: list[tuple[ast.stmt, bool]] = []

    def walk(node: ast.AST, annotating: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if _kept(node, child):
                continue  # and what it holds
            if (
                isinstance(child, ast.stmt)
                and not _no_code(child)
                and not {child.lineno, _first_line(child)} & held
            ):
                span = set(range(_first_line(child), (child.end_lineno or child.lineno) + 1))
                if span & optimized and not span & plain:
                    walk(child, annotating)  # it runs under `python -O`; what it holds may not
                    continue
                found.append((child, annotating))  # and none of what it holds: dropped with it
            else:
                named = isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) and (
                    child.name == "__annotate__"
                )
                walk(child, annotating or named)

    walk(tree, False)
    return found


def _kept(parent: ast.AST, child: ast.AST) -> bool:
    """Code the compiler drops that is written so on purpose, in the one idiom the check takes as
    such (the seventh re-check's finding 5), and no other: a statement `yield` or `yield None`,
    which makes its function a generator and does nothing else (an abstract generator's `raise
    NotImplementedError` and `yield`, an empty generator's `return` and `yield`, `collections.
    abc`'s `while False: yield None`). It is not measured: the suite runs none of it. (The `else`
    of `if __debug__:` passes by the rule of code only `python -O` runs: `_compiled`.)"""
    if isinstance(child, ast.Expr) and isinstance(child.value, ast.Yield):
        value = child.value.value
        return value is None or (isinstance(value, ast.Constant) and value.value is None)
    return False


def _compiled(source: str, optimize: int) -> set[int]:
    """The lines of `source` on which Python's compiler keeps an instruction, without its
    optimizations (`optimize=0`) or with them, as `python -O` compiles it (`optimize=1`), in every
    code object it makes, at any depth, as coverage.py reads a file's lines. A statement it drops
    without them and keeps with them runs only under `python -O` (the eighth re-check's finding 6:
    the `else` of `if __debug__:`, the body of `if not __debug__:`, code after an `assert False`):
    it passes, by one rule, and nothing measures it, since the suite runs without `-O`. One the
    compiler keeps either way and coverage.py does not count (a function named `__annotate__`) is
    no such code. Read on 2026-12-04, by hand, alike by Python 3.11, 3.12 and 3.13 (CI runs the
    check and its tests on 3.12): code after a `return` is dropped either way, a definition's or
    a comprehension's code with it."""
    code = compile(source, "<compiled>", "exec", optimize=optimize, dont_inherit=True)
    lines: set[int] = set()
    todo = [code]
    while todo:
        each = todo.pop()
        lines |= {line for _, _, line in each.co_lines() if line is not None}
        todo += [const for const in each.co_consts if isinstance(const, types.CodeType)]
    return lines


# How a line nothing measures is kept on purpose, as a failure says it.
KEEP = "`# pragma: no cover` and the reason in a comment"


def unreachable(files: Mapping[str, Mapping[str, Any]], read: Reader = checkout) -> list[str]:
    """Each piece of code in the package that cannot run where it stands, or that nothing would
    measure where it does (`dropped`, each file as it is in the checkout, with the lines the
    report says coverage excludes), wherever it is and whatever wrote it: coverage.py counts no
    statement of it, so neither a floor nor the lines a change touched would measure it (the
    sixth re-check's finding 2: a definition moved to after a `return`, a `return` moved above
    one). Each failure says how to keep such a line on purpose (`KEEP`).

    Under the checks' threat model (the module's docstring), an honest change that gets a wrong
    verdict here is in scope, a defect to fix; a change crafted on purpose to evade it is not, and
    is a matter for code review."""
    said = []
    for path, file in sorted(files.items()):
        source = read(path)
        if source is None:  # a report of another tree, or a name the disk holds otherwise
            raise ValueError(f"`{path}`: the report holds it, and the checkout holds no such file")
        for node, annotating in dropped(source, file.get("excluded_lines", [])):
            if annotating:
                said.append(
                    f"{path}: line {_first_line(node)} is in a function named `__annotate__`, "
                    "which coverage.py skips by its name (as the ones Python 3.14 makes for "
                    "annotations), so nothing would measure it: name it otherwise, or keep it "
                    "with " + KEEP
                )
                continue
            said.append(
                f"{path}: line {_first_line(node)} is code that cannot run where it stands (after "
                "a `return`, a `raise`, a `continue` or a `break`, or under a condition always "
                "false): Python's compiler drops it, so coverage.py counts no statement of it, "
                "and nothing would measure it; a line meant never to run is kept with " + KEEP
            )
    return said


# -- the lines a change touched --------------------------------------------------------------------


@dataclass
class Hunk:
    """What one hunk of a `git diff --unified=0` takes out and puts in: the lines it removes,
    with their numbers in the file before the change, and the lines it adds, with their numbers
    in the file after it."""

    path: str | None  # the file after the change; None for a file the change deletes
    old_path: str | None = None  # the file before it; None for a file the change adds
    removed: list[tuple[int, str]] = field(default_factory=list)
    added: list[tuple[int, str]] = field(default_factory=list)


def hunks_of(diff: str) -> list[Hunk]:
    """The hunks of a `git diff --unified=0`, as `diff_arguments` asks git for it, in order. A
    hunk is read by the counts its header gives (with no context, its removed lines and then its
    added ones), so that a line of code that begins `++ ` or `-- ` is never taken for a file's
    header. A line is what git ends at a newline, and nowhere else: a form feed, U+0085 or U+2028
    in a string or a comment ends no line of git's, nor of Python's (`str.splitlines` would end
    one there, the sixth re-check's finding 6). What git did not write as `diff_arguments` asks
    is refused (`ValueError`, naming the file), never read otherwise: a carriage return that no
    newline follows, which ends a line to Python and not to git (the seventh re-check's finding
    2: a module of them was one line to git, and the check read none of it); between hunks, any
    line but those git writes of a file (`_FILE_LINES`); a symlink or a submodule, which is no
    file of code (`_FILE_MODES`); and `\\ No newline at end of file` anywhere but after a hunk's
    line."""
    found: list[Hunk] = []
    path: str | None = None
    old_path: str | None = None
    current = Hunk(None)
    removing = adding = number = old_number = 0
    lines = diff.split("\n")
    in_hunk = False
    for at, line in enumerate(lines):
        where = path or old_path
        if "\r" in line.removesuffix("\r"):
            raise ValueError(
                f"`{where}`: a carriage return that ends a line to Python and not to git: "
                f"{line[:60]!r}"
            )
        if line == "\\ No newline at end of file" and in_hunk:
            continue
        if removing and line.startswith("-"):
            current.removed.append((old_number, line[1:]))
            old_number += 1
            removing -= 1
        elif adding and line.startswith("+") and not removing:
            current.added.append((number, line[1:]))
            number += 1
            adding -= 1
        elif removing or adding:
            raise ValueError(f"`{where}`: a hunk git did not write: {line!r}")
        elif line.startswith("--- "):
            old_path, in_hunk = _path_of(line[4:], "a/"), False
        elif line.startswith("+++ "):
            path = _path_of(line[4:], "b/")
        elif line.startswith("@@"):
            hunk = _HUNK.match(line)
            if hunk is None:
                raise ValueError(f"`{where}`: a hunk header git did not write: {line!r}")
            removing = 1 if hunk["old"] is None else int(hunk["old"])
            adding = 1 if hunk["count"] is None else int(hunk["count"])
            old_number = int(hunk["old_start"])
            number = int(hunk["start"])
            current = Hunk(path, old_path)
            found.append(current)
            in_hunk = True
        elif line.startswith(_FILE_LINES):
            if line.startswith("diff --git "):
                path = old_path = None
                in_hunk = False
            if _mode_of(line) not in (None, *_FILE_MODES):
                raise ValueError(
                    f"`{where}`: {line!r}, a symlink or a submodule, which is no file of code: "
                    "the check does not read it"
                )
        elif not (line == "" and at == len(lines) - 1):  # after git's last newline
            raise ValueError(f"`{where}`: a line git did not write as asked: {line[:60]!r}")
    return found


# What git writes of a file between its hunks, with `diff_arguments`: its header, an index of its
# blobs, a mode changed, made or gone, and a rename (`-M`). Nothing else (no "Binary files", which
# `--text` leaves out, nor a copy, which is not asked for).
_FILE_LINES = (
    "diff --git ", "index ", "old mode ", "new mode ", "deleted file mode ", "new file mode ",
    "similarity index ", "rename from ", "rename to ",
)  # fmt: skip
# The modes of a file of code: a file's and an executable's (not a symlink's, 120000, nor a
# submodule's, 160000).
_FILE_MODES = ("100644", "100755")


def _mode_of(line: str) -> str | None:
    """The mode a line of git's between hunks gives, where it gives one: the last word of a mode
    made, changed or gone, the third of an index line (`index 83db48f..bf269f4 100644`)."""
    words = line.split(" ")
    if line.startswith(("old mode ", "new mode ", "deleted file mode ", "new file mode ")):
        return words[-1]
    return words[2] if line.startswith("index ") and len(words) == 3 else None


def _path_of(name: str, prefix: str) -> str | None:
    """A file's path, as a header line of git's diff gives it (`--- a/...`, `+++ b/...`, with
    the prefixes `diff_arguments` asks for); None for `/dev/null`. git ends the line with a tab
    where the name holds a space. A name it still quotes with `core.quotePath` off (one that
    holds a quote, a backslash or a control character), and one without its prefix, are refused:
    read so, their lines would be held under a name that is no file of the package, which
    `touched` passes over (the sixth re-check's finding 1: `dosé.py`, quoted, was held by
    nothing)."""
    if name == "/dev/null":
        return None
    name = name.removesuffix("\t")
    if name.startswith('"') or not name.startswith(prefix):
        raise ValueError(f"a path git wrote otherwise than `diff_arguments` asks: {name}")
    return nfc(name.removeprefix(prefix))


@dataclass(frozen=True)
class Suite:
    """A function's or a class's lines in a file: from its first line (its first decorator's)
    to its last, and the first line of its body (None where the body shares the header's
    line); what kind of definition it is (`FunctionDef`, `AsyncFunctionDef`, `ClassDef`), its
    name in the file (`create_app.health`, `Gates.held`), what it and its body are
    (`_meaning`), and what it sits in (`within`)."""

    first: int
    last: int
    body: int | None
    kind: str = ""
    name: str = ""
    whole: str = ""
    inner: str = ""
    # The functions and blocks it sits in, outermost first: `function` for each function, and
    # each block by its kind, its part and what decides whether that part runs (`_HEADERS`:
    # `If.body` and `If.orelse` with the condition, `For.body` with what it loops over and
    # `For.orelse` with its body too, `Try.handlers` and `Try.orelse` with the `try`'s body,
    # `ExceptHandler.body` with the exception and those of the handlers before it, `With.body`
    # with what it enters, `match_case.body` with the pattern and guard and those of the cases
    # before it; `Try.body` and `Try.finalbody` with nothing, since they run as the `try` is
    # reached). A class is none of them: a class's body runs where the class statement does.
    within: tuple[str, ...] = ()
    # The source it is read from, the text the cache of parses is keyed by (no copy), so that the
    # code a pair shares is counted where the rule weighs the pair (`_shared`), not for every
    # definition of every file. No part of what it is or of its equality.
    source: str = field(default="", compare=False, repr=False)

    @property
    def own(self) -> str:
        """Its own name: the last part of its name in the file (`parse` of `DoseParser.parse`),
        which no renaming of its file, of the class or function it is defined in, or of a block
        around it changes."""
        return self.name.rpartition(".")[2]


# The parts of a statement whose code runs only on a condition, in a loop, under a handler or a
# context: code moved into one runs later than it did, or never.
_BLOCKS = ("body", "orelse", "finalbody", "handlers", "cases")
# What decides whether each part of a block runs, by the block's kind and the part (its header,
# for most): an `if`'s condition, for its body and its `else`; a loop's condition, or its target
# and what it loops over, and for its `else` its body too (a `break` there skips the `else`); a
# `try`'s body for its handlers and its `else` (they run as it raises, or does not: the fourth
# re-check's finding 4, a function moved from one `try`'s `else` into another's whose body
# raises); a `with`'s items; a handler's exception, and those of the handlers before it, since a
# handler runs only for what they let through; a `match`'s subject, and a `case`'s pattern and
# guard, and those of the cases before it, since a case is tried only where they did not match
# (`_header`: the fifth re-check's finding 2, a function moved into a handler behind an `except
# Exception:`, or into a case behind a `case str():`). A `try`'s body and its `finally` run as
# the `try` is reached: nothing decides them.
_HEADERS: dict[tuple[str, str], tuple[str, ...]] = {
    ("If", "body"): ("test",),
    ("If", "orelse"): ("test",),
    ("While", "body"): ("test",),
    ("While", "orelse"): ("test", "body"),
    ("For", "body"): ("target", "iter"),
    ("For", "orelse"): ("target", "iter", "body"),
    ("AsyncFor", "body"): ("target", "iter"),
    ("AsyncFor", "orelse"): ("target", "iter", "body"),
    ("With", "body"): ("items",),
    ("AsyncWith", "body"): ("items",),
    ("Try", "handlers"): ("body",),
    ("Try", "orelse"): ("body",),
    ("TryStar", "handlers"): ("body",),
    ("TryStar", "orelse"): ("body",),
    ("ExceptHandler", "body"): ("type",),
    ("Match", "cases"): ("subject",),
    ("match_case", "body"): ("pattern", "guard"),
}


def _header(node: ast.AST, part: str, before: Sequence[ast.AST] = ()) -> str:
    """What decides whether `part` of a block runs, as `ast` reads it (`_HEADERS`): an `if`'s
    condition, what a loop takes and over what (and its body, for its `else`), a `try`'s body (for
    its handlers and its `else`), what a `with` enters, a handler's exception and those of the
    handlers before it in its `try` (`before`), a `case`'s pattern and guard and those of the
    cases before it in its `match`."""
    names = _HEADERS.get((type(node).__name__, part), ())
    header = [_shape_of(getattr(node, name, None)) for name in names]
    if before:
        header.append(
            [[_shape_of(getattr(earlier, name, None)) for name in names] for earlier in before]
        )
    return repr(header)


def _shape_of(value: object) -> object:
    if isinstance(value, ast.AST):
        return ast.dump(value)
    if isinstance(value, list):
        return [_shape_of(item) for item in value]
    return value


def _deeper(now: Sequence[str], was: Sequence[str]) -> list[str]:
    """What `now` sits in that `was` did not: a function more than before, or a block it did not
    sit in, by its part and what decides whether that part runs (`_HEADERS`: another `if`'s body
    is another block, though both are an `if`'s; so is the `else` of a `try` whose body is
    another). Nothing for code moved into a class, or out of a function or a block, which runs
    as soon as it did. A function counts by its kind, not its name: from one function's body
    into another's is no deeper. A block counts by its kind, its part and its header as written,
    wherever it is: the same words in another module are the same block, whatever their names
    are bound to there. Where in a body the code sits is not read."""
    return sorted((Counter(now) - Counter(was)).elements())


def _meaning(node: ast.AST | Sequence[ast.AST]) -> str:
    """What code is, as `ast` reads it: no positions, no comments, no layout. Code moved and
    re-indented whole reads the same; code whose nesting changed on the way (a line now under
    another `if`, an `else` now another `if`'s), or a string's text, does not."""
    if not isinstance(node, ast.AST):
        return "[" + ", ".join(ast.dump(item) for item in node) + "]"
    return ast.dump(node)


def _docstrings_cleaned(tree: ast.Module) -> ast.Module:
    """`tree`, each docstring as `inspect.cleandoc` reads it, as Python 3.13 compiles it: a
    function's docstring re-indented with the function reads the same."""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Module):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                first.value.value = inspect.cleandoc(first.value.value)
    return tree


def _first_line(node: ast.stmt) -> int:
    """A statement's first line: a decorated definition's is its first decorator's, whether it
    is a definition moved whole or the first statement of a body (the sixth re-check's finding
    5: a body that began with a property was taken from its `def`, one line in)."""
    decorators = getattr(node, "decorator_list", [])
    return min([node.lineno, *(item.lineno for item in decorators)])


@functools.lru_cache(maxsize=4096)
def suites(source: str | None) -> tuple[Suite, ...]:
    """Each function and class `source` defines, at any depth, each before what it holds, with
    the functions and blocks it sits in; none for a source that is not there or does not
    parse. Read once for each text (`decided_twice` reads every file of a change twice, and a
    pull request's run against two bases reads them again): on the largest of main's changes, a
    file's parse is nearly all the time the move rule takes."""
    if source is None:
        return ()
    try:
        tree = _docstrings_cleaned(ast.parse(source))
    except (SyntaxError, ValueError):
        return ()
    found = []

    def walk(
        node: ast.AST, prefix: str, within: tuple[str, ...], before: Sequence[ast.AST] = ()
    ) -> None:
        # `before`: for a handler, the handlers of its `try` before it; for a case, the cases of
        # its `match` before it.
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            within = (*within, "function")
        block = isinstance(node, ast.stmt | ast.ExceptHandler | ast.match_case) and not isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        )
        for field_name, value in ast.iter_fields(node):
            inside = within
            if block and field_name in _BLOCKS:  # its body, its `else`, its handlers...
                inside = (
                    *within,
                    f"{type(node).__name__}.{field_name} {_header(node, field_name, before)}",
                )
            children = value if isinstance(value, list) else [value]
            for at, child in enumerate(children):
                if not isinstance(child, ast.AST):
                    continue
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    first = _first_line(child)
                    body = _first_line(child.body[0])
                    found.append(
                        Suite(
                            first,
                            child.end_lineno or child.lineno,
                            body if body > child.lineno else None,
                            type(child).__name__,
                            f"{prefix}{child.name}",
                            _meaning(child),
                            _meaning(child.body),
                            inside,
                            source,
                        )
                    )
                    walk(child, f"{prefix}{child.name}.", inside)
                else:
                    earlier = children[:at] if field_name in ("handlers", "cases") else []
                    walk(child, prefix, inside, earlier)

    walk(tree, "", ())
    return tuple(sorted(found, key=lambda suite: (suite.first, -suite.last)))


Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


@functools.lru_cache(maxsize=64)
def _definitions(source: str) -> dict[tuple[int, int, str], Definition]:
    """Each function and class `source` defines, at any depth, by its first line (its first
    decorator's), its last and its name: the file read again where the move rule weighs a pair
    (`_shared`), a few at a time, so that the cache of parses keeps no tree (on the package, its
    trees hold four times the memory its definitions do, and counting the code of every
    definition as it is parsed took half as long again as the parse)."""
    return {
        (_first_line(node), node.end_lineno or node.lineno, node.name): node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }


def _letters(code: ast.stmt | ast.expr) -> int:
    """The letters and digits of a statement or an expression as `ast` reads it, as `ast.unparse`
    writes it: no comment, no layout, and no docstring at any depth (each string standing alone as
    a statement, which runs nothing, is counted as an empty one)."""
    statement = copy.deepcopy(ast.Expr(code) if isinstance(code, ast.expr) else code)
    for each in ast.walk(statement):
        if (
            isinstance(each, ast.Expr)
            and isinstance(each.value, ast.Constant)
            and isinstance(each.value.value, str)
        ):
            each.value = ast.Constant("")
    text = ast.unparse(ast.Module(body=[statement], type_ignores=[]))
    return sum(character.isalnum() for character in text)


def _header_of(node: Definition) -> Definition:
    """A definition's `def` or `class` line as `ast` reads it: no body and no decorator."""
    header = copy.copy(node)
    header.body, header.decorator_list = [], []
    return header


def _shared(suite: Suite, was: Suite, whole: bool) -> int:
    """The letters and digits (`_letters`) of the code a definition the change writes (`suite`)
    shares with the one it was (`was`), which `MOVED_CHARACTERS` holds a move to: moved whole, the
    whole definition; its body moved under a header that changed, its body, and its `def` or
    `class` line and its decorators where each is unchanged (a route's body of 14, moved under a
    new decorator, its `def health():` unchanged, shares 23). Counted a statement at a time, its
    `def` or `class` line and its decorators first, and only until it reaches
    `MOVED_CHARACTERS`: the floor asks no more, and a class moved whole is not copied and
    written out whole for it."""
    now = _definitions(suite.source)[(suite.first, suite.last, suite.own)]
    header = _header_of(now)
    parts: list[Sequence[ast.stmt] | Sequence[ast.expr]] = [[header], now.decorator_list]
    if not whole:
        then = _definitions(was.source)[(was.first, was.last, was.own)]
        parts = [
            [header] if _meaning(header) == _meaning(_header_of(then)) else [],
            now.decorator_list
            if _meaning(now.decorator_list) == _meaning(then.decorator_list)
            else [],
        ]
    shared = 0
    for part in [*parts, now.body]:
        for node in part:
            shared += _letters(node)
            if shared >= MOVED_CHARACTERS:
                return shared
    return shared


@dataclass(frozen=True)
class Move:
    """What a change moved, which is not new code: a whole definition, or the whole body of one
    whose header changed (a function now registered otherwise, a class given another base),
    where it is after the change, its first and last line, and where it was before."""

    path: str
    first: int
    last: int
    old_path: str
    old_first: int
    old_last: int
    whole: bool  # the whole definition, decorators and header included; else its body

    def numbers(self) -> range:
        return range(self.first, self.last + 1)

    def said(self) -> str:
        what = "" if self.whole else ", a body moved under a header that changed"
        return (
            f"`{self.path}` {_span(self.first, self.last)}{what}, from `{self.old_path}` "
            f"{_span(self.old_first, self.old_last)}"
        )


def _span(first: int, last: int) -> str:
    return f"line {first}" if first == last else f"lines {first}-{last}"


def _where_moved(
    suite: Suite, was: Suite, path: str, standing: Sequence[tuple[str, Suite]]
) -> bool:
    """Whether `suite` (in `path` after the change), which was `was` before it, is where a move
    leaves it: its old definition gone, no definition of its own name (`Suite.own`: `parse` of
    `DoseParser.parse`) among those that could stand in its place after the change (`standing`,
    each with its file) but `suite` itself, whatever the change made of the file, the class or
    the function `was` was defined in, or of a block around it (one rewritten in place, its old
    code now another's, is not moved, nor one whose twin of its name stays), and in no function
    or block more than it was, kind by kind (one moved under a new `def` or `if` runs later, or
    never)."""
    stays = [
        held
        for where, held in standing
        if held.own == was.own and (where, held.first) != (path, suite.first)
    ]
    return not stays and not _deeper(suite.within, was.within)


def moves(hunks: Sequence[Hunk], read: Reader, read_before: Reader) -> list[Move]:
    """What a change moved: a whole definition (a function or a class, its decorators included),
    or the whole body of one whose header changed, that the change removed in one place and
    added in another, and that is the same code there as it was. Found by its code, not by how
    git's diff lines its lines up: each definition of the file after the change (`read`) of
    which the change writes a line is paired with the definition of the file before it
    (`read_before`) of which the change takes a line out, that holds the same body (`_paired`, by
    `Suite.inner`), and is moved whole where it is the same code whole, or as its body where only
    its header changed, as `ast` reads it (`_meaning`): re-indented whole, it is the same; with a
    line now under another `if`, an `else` now another `if`'s, a string's text changed, it is
    not. (The rule found a move as `git diff --color-moved` finds a moved block, a run of lines
    one hunk adds equal to a run another takes out, until the tenth fix round: a matcher's runs
    keep both sides' order, so of two definitions moved together whose order the change swapped
    one counted as new code; and where git's diff aligns a line of a moved definition with an
    unchanged line, a decorator two classes share, no run holds it whole, so 14 definitions
    #388 moved whole counted in part as new code, 99 lines.) A body moved is one of the same
    kind of definition (a class's body under a function's header runs on a call, not on
    import). Either, a whole definition or a body, is moved only where its old
    definition is gone (`_where_moved`): no definition of its own name (`Suite.own`) stands after
    the change in the file the old one became (the removed lines' file: renamed, by its new name;
    none where the change deletes it), nor anywhere the change writes one (a function rewritten in
    place, its old code now another's, is not moved, whether the file keeps its name, is renamed,
    is renamed past what git reads as a rename, or the rewritten one is written in another file,
    and whatever the class or the function around it is now called, or whether there is one), and
    where it sits in no block it did not sit in, each part by what decides whether it runs, and in
    no more functions than it did (`Suite.within`, `_deeper`): a class moved into a function, or
    a function under another `if`, runs later, or never, and is new code there. Nothing but a
    definition is a move: a statement or a clause equal to one removed elsewhere (an `except
    ValueError:` and its `return None`) is new code where it is added. Nor is a definition whose
    code shared with the one it was holds fewer than `MOVED_CHARACTERS` (20) letters and digits as
    `ast` reads it (`_shared`: no comment, no layout, no docstring; moved whole, the definition;
    its body moved, the body, and its `def` or `class` line and its decorators where each is
    unchanged): a function whose one statement is a `return None` or a `pass` equal to the body of
    one the change deletes, whatever its name, tells no move from new code written alike, and is
    new code (the ninth re-check's finding 1: the tenth fix round dropped this floor, which the
    runs of lines held, without a word, and three such new definitions passed as moved). So a
    change cannot pass new code as moved by removing its twin, but code of 20 letters and digits
    or more that a change deletes and writes elsewhere under another name is taken as moved,
    however it came to be written (a limit: a `raise NotImplementedError` holds 24). A definition
    re-indented, or whose header the change rewrote, where it stood, one hunk writing a line of it
    and taking a line of what it was out, is not a move (`_in_place`).

    Which definition a moved one was is decided by what the change takes out and writes, never by
    the order of the diff's files, which is their names' (the seventh re-check's finding 1: a body
    taken out of one function and given to two, the copy nothing ran passed as moved where its
    file came first, and renaming a file changed the verdict): `_paired`, from the definitions
    the change touches, each read whatever the others hold. Code whose body (`Suite.inner`) the
    change takes out of as many definitions as it writes it in moved; taken out of one and
    written in two, it was copied too, and written in one from two, either could be where it came
    from, so none of it is moved, since the one taken as moved could be the one nothing runs.
    Where several definitions the change takes out hold one body, each the change writes is
    paired with the one of its own name, and is new code where no one of its name, or more than
    one, is there to pair it with. Two moves found are said by how they relate, and every line of
    each is excused (`_said_once`). A file that cannot be read, or does not parse, has no move.

    Under the checks' threat model (the module's docstring), an honest change that gets a wrong
    verdict here is in scope, a defect to fix; a change crafted on purpose to evade it is not, and
    is a matter for code review."""
    after: dict[str, Sequence[Suite]] = {}
    before: dict[str, Sequence[Suite]] = {}

    def suites_after(path: str) -> Sequence[Suite]:
        if path not in after:
            after[path] = suites(read(path))
        return after[path]

    def suites_before(path: str) -> Sequence[Suite]:
        if path not in before:
            before[path] = suites(read_before(path))
        return before[path]

    # Each definition, in any file, of which the change writes a line (one may stand in the place
    # of a definition the change removed, under its name: `_where_moved`), and each of which it
    # takes a line out, as it was.
    wrote = _touching(hunks, "added", lambda hunk: hunk.path, suites_after)
    took = _touching(hunks, "removed", lambda hunk: hunk.old_path, suites_before)
    # What each file the change takes lines out of became: renamed, its new name; deleted, none.
    became_of = {hunk.old_path: hunk.path for hunk in hunks if hunk.old_path is not None}
    # Each body, and the definitions the change writes and takes out that hold it: `_paired` reads
    # only those of a written definition's body, so pairing costs one lookup a definition.
    holding: dict[str, tuple[list[tuple[str, Suite]], list[tuple[str, Suite]]]] = {}
    for side, touched in enumerate((wrote, took)):
        for each in touched:
            holding.setdefault(each[1].inner, ([], []))[side].append(each)
    found: list[Move] = []
    for path, suite in wrote:
        paired = _paired(suite, *holding[suite.inner])
        if paired is None:
            continue
        old_path, was = paired
        if was.whole == suite.whole:
            move = Move(path, suite.first, suite.last, old_path, was.first, was.last, True)
        elif suite.body is not None and was.body is not None and was.kind == suite.kind:
            move = Move(path, suite.body, suite.last, old_path, was.body, was.last, False)
        else:
            continue  # a body under the header of another kind of definition
        if _in_place(hunks, path, suite, old_path, was):
            continue  # re-indented where it stood, or its header rewritten there: no move
        new_path = became_of.get(old_path)
        held_now = [] if new_path is None else [(new_path, held) for held in suites_after(new_path)]
        if not _where_moved(suite, was, path, [*held_now, *wrote]):
            continue
        if _shared(suite, was, move.whole) >= MOVED_CHARACTERS:  # weighed last: it reads again
            found.append(move)  # fewer: too little code to tell a move from new code written alike
    return _said_once(found)


def _in_place(hunks: Sequence[Hunk], path: str, suite: Suite, old_path: str, was: Suite) -> bool:
    """Whether one hunk both writes a line of a definition (`suite`, in `path`) and takes a line of
    what it was (`was`, in `old_path`) out: a definition re-indented where it stood (taken out of
    an `if` there, say), or one whose header the change rewrote there, its body left as it was,
    is no move, and each line of it the change writes is new code."""
    return any(
        hunk.path == path
        and hunk.old_path == old_path
        and any(suite.first <= number <= suite.last for number, _ in hunk.added)
        and any(was.first <= number <= was.last for number, _ in hunk.removed)
        for hunk in hunks
    )


def _said_once(found: Iterable[Move]) -> list[Move]:
    """The moves of a change as they are said, each once, from all it found (the eighth
    re-check's finding 1: two moves of the same lines each dropped the other, and an honest move
    counted as new code). How two moves in one file relate decides it, and no order does:

    - **the same lines** (a class whose body is one definition, moved under a header that
      changed: its body moved, and the definition moved whole, are the same lines): one is said,
      by a total key, the whole one first, then the one from the first file and line;
    - **one strictly inside the other** (a method of a class moved whole): it is part of the
      other, which is said;
    - **partly over each other** (none is found today, since definitions nest, and a body is
      inside its definition), or **apart**: each is said.

    Which are said excuses no line more or less: each move found is held by one said, so the
    lines `lines_left` excuses are those of every move found."""
    said: list[Move] = []
    for move in sorted(
        found,
        key=lambda move: (
            move.path,
            move.first,
            -move.last,
            not move.whole,
            move.old_path,
            move.old_first,
            move.old_last,
        ),
    ):
        if not any(
            other.path == move.path and other.first <= move.first and move.last <= other.last
            for other in said
        ):
            said.append(move)
    return said


def _touching(
    hunks: Sequence[Hunk],
    side: str,
    path_of: Callable[[Hunk], str | None],
    suites_of: Callable[[str], Sequence[Suite]],
) -> list[tuple[str, Suite]]:
    """Each definition, with its file, of which the change adds a line (`side` "added", in the
    file after it) or takes one out ("removed", in the file before it)."""
    numbers_of: dict[str, list[int]] = {}
    for hunk in hunks:
        path = path_of(hunk)
        if path is not None:
            numbers_of.setdefault(path, []).extend(number for number, _ in getattr(hunk, side))
    found = []
    for path, numbers in sorted(numbers_of.items()):
        numbers.sort()
        for suite in suites_of(path):
            at = bisect.bisect_left(numbers, suite.first)
            if at < len(numbers) and numbers[at] <= suite.last:
                found.append((path, suite))
    return found


def _paired(
    suite: Suite, wrote: Sequence[tuple[str, Suite]], took: Sequence[tuple[str, Suite]]
) -> tuple[str, Suite] | None:
    """The definition the change took out that `suite`, which it writes, may have been, with its
    file; None where none can be told. Of the definitions holding its body (`Suite.inner`), the
    change must take out as many as it writes: more written is code copied, more taken out is code
    that could have come from either. One taken out is the one; of several, the one of its own
    name (`Suite.own`), where exactly one taken out and one written bear it."""
    taken = [(path, held) for path, held in took if held.inner == suite.inner]
    written = [held for _, held in wrote if held.inner == suite.inner]
    if len(taken) != len(written):
        return None
    if len(taken) == 1:
        return taken[0]
    named = [(path, held) for path, held in taken if held.own == suite.own]
    alike = [held for held in written if held.own == suite.own]
    return named[0] if len(named) == 1 and len(alike) == 1 else None


def lines_left(hunks: Sequence[Hunk], found: Iterable[Move]) -> dict[str, set[int]]:
    """The lines each file has after a change that the change added or modified, but those a
    move brought (`moves`)."""
    brought = {(move.path, number) for move in found for number in move.numbers()}
    lines: dict[str, set[int]] = {}
    for hunk in hunks:
        if hunk.path is None:
            continue
        added = {number for number, _ in hunk.added if (hunk.path, number) not in brought}
        lines.setdefault(hunk.path, set()).update(added)
    return {name: numbers for name, numbers in lines.items() if numbers}


def changed_lines(diff: str, read: Reader, read_before: Reader) -> dict[str, set[int]]:
    """The lines each file has after a change that the change added or modified, from a
    `git diff --unified=0` of it and the files as it leaves them (`read`) and found them
    (`read_before`); a line a move brought is not one (`moves`)."""
    hunks = hunks_of(diff)
    return lines_left(hunks, decided_twice(hunks, read, read_before))


class OrderBound(ValueError):
    """The move rule gave a change two verdicts, one in each order of its files
    (`decided_twice`)."""


def decided_twice(hunks: Sequence[Hunk], read: Reader, read_before: Reader) -> list[Move]:
    """What a change moved (`moves`), decided twice: with the diff's files in git's order and
    named as they are, and with every hunk in the reverse order and each file named otherwise, so
    that the names sort the other way (`000003`, `000002`...), its moves named back. Two verdicts
    end the check in words (`OrderBound`), exit status 2: the rule reads no order and no name, so
    a difference is a defect of the check, never of the change. The eighth re-check's finding 2:
    on CI the property test that holds this draws one fixed set of changes (Hypothesis's `ci`
    profile), so it is held here as well, on every change the check reads. A rule bound to the
    first or the last of an order (the rule of afbafa40 took the first pair) gives another
    verdict in one of the two wherever that matters; one bound to a place in the middle of an
    order could give the same in both (a limit).

    Under the checks' threat model (the module's docstring), an honest change that gets a wrong
    verdict here is in scope, a defect to fix; a change crafted on purpose to evade it is not, and
    is a matter for code review."""
    found = moves(hunks, read, read_before)
    names = sorted({path for hunk in hunks for path in (hunk.path, hunk.old_path) if path})
    called = {name: f"{len(names) - at:06d}" for at, name in enumerate(names)}
    real = {other: name for name, other in called.items()}

    def renamed(path: str | None) -> str | None:
        return None if path is None else called[path]

    again = moves(
        [
            Hunk(renamed(hunk.path), renamed(hunk.old_path), hunk.removed, hunk.added)
            for hunk in reversed(hunks)
        ],
        lambda path: read(real[path]),
        lambda path: read_before(real[path]),
    )
    back = {
        Move(
            real[move.path],
            move.first,
            move.last,
            real[move.old_path],
            move.old_first,
            move.old_last,
            move.whole,
        )
        for move in again
    }
    if back != set(found):
        only = sorted(
            [f"{move.said()}, in git's order" for move in set(found) - back]
            + [f"{move.said()}, in the reverse" for move in back - set(found)]
        )
        raise OrderBound(
            "the move rule gave this change two verdicts, one in git's order of the diff's files "
            "and another in the reverse with the files named otherwise, which no rule of the "
            "check may: a defect of scripts/check_coverage.py, not of the change. Taken in one "
            "order only: " + "; ".join(only)
        )
    return found


def merge_base_of(base: str) -> str:
    """The merge base of `base` and HEAD."""
    return run_git("merge-base", base, "HEAD").decode("ascii").strip()


def shown(commit: str, path: str) -> str | None:
    """A file as `commit` holds it, by its path relative to the repository, read as `checkout`
    reads one (`source_text`); None if none."""
    try:
        return source_text(run_git("show", f"{commit}:{path}"), path)
    except subprocess.CalledProcessError:
        return None


def diff_arguments(merge_base: str) -> list[str]:
    """git's arguments (after `git`) for the change from `merge_base` to HEAD in the package's
    Python files, as `hunks_of` reads it, whatever this machine's git settings or the
    repository's attributes say, each of which can make git write otherwise (the sixth
    re-check's finding 1 and its family): a path as it is, not quoted (`core.quotePath`), under
    `a/` and `b/` (`diff.noprefix`, `diff.mnemonicPrefix`, `diff.srcPrefix`, `diff.dstPrefix`); no
    line of context, however close two hunks are (`diff.context`, `diff.interHunkContext`); every
    file as text and as it is (a `-diff` or `binary` attribute, which a `.gitattributes` the
    change itself brings can give, or `core.bigFileThreshold`, would leave a file's lines
    unwritten, "Binary files differ"; a `textconv` driver or an external diff would write other
    lines); git's own default reading of what changed (`diff.algorithm`, `diff.indentHeuristic`:
    another algorithm takes other lines as added); and files moved followed, however many
    (`diff.renames`, `diff.renameLimit`): a file moved and not changed adds no line."""
    return [
        "-c", "core.quotePath=false", "diff",
        "--unified=0", "--inter-hunk-context=0",
        "--text", "--no-textconv", "--no-ext-diff", "--no-color",
        "--diff-algorithm=myers", "--indent-heuristic",
        "-M", "-l0", "--src-prefix=a/", "--dst-prefix=b/",
        merge_base, "HEAD", "--", f"{PACKAGE}/*.py", f"{PACKAGE}/**/*.py",
    ]  # fmt: skip


def git_diff(merge_base: str) -> str:
    """The change from `merge_base` to HEAD (`diff_arguments`), in `git_environment`, read as
    bytes and decoded as UTF-8 whatever the locale: with `core.quotePath` off, git writes a
    path's bytes as they are; and no newline is made of a carriage return (`hunks_of` refuses
    one that ends a line to Python and not to git). `GIT_DIFF_OPTS`, which git lets override
    `--unified` (its documented behaviour, and tried: lines of context came back), and every
    other variable of git's, reach it no more than any other of this machine's."""
    try:
        return run_git(*diff_arguments(merge_base)).decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"git wrote the change otherwise than as UTF-8: {error}") from None


def statements_of(source: str, lines: Iterable[int]) -> set[int]:
    """The statements `lines` are in, each by its first line: coverage.py counts a statement,
    and the branches out of it, by its first line, and a change to any line of a statement (the
    third of a call written on five) changes it. A line in no statement (a blank, a comment, code
    Python's compiler drops as unreachable) is none."""
    parsed = _parsed(source)
    return set(parsed.first_lines(lines)) & parsed.statements


@functools.lru_cache(maxsize=1024)
def _parsed(source: str) -> Any:
    """coverage.py's own reading of a module's source, kept: `--history` asks of every file of
    the package once for each change."""
    from coverage.parser import PythonParser

    parser = PythonParser(text=source)
    parser.parse_source()
    return parser


def no_branch(source: str, lines: Iterable[int]) -> set[int]:
    """The statements of `lines` (each by its first line) marked `# pragma: no branch` on any of
    their lines: coverage.py measures none of their branches (its `partial_list`, which
    `tests/test_coverage_floors.py` holds to coverage.py's own)."""
    from coverage.config import DEFAULT_PARTIAL

    marked = _parsed(source).lines_matching("|".join(f"(?:{p})" for p in DEFAULT_PARTIAL))
    return marked & set(lines)


@dataclass
class Touched:
    """What the suite ran of the lines a change touched in one file."""

    path: str
    figure: Figure
    missing: list[int]  # statements the change touched that did not run
    partial: list[tuple[int, int]]  # branches it touched that were not taken: (from, to)
    excluded: list[int] = field(default_factory=list)  # statements it touched coverage excludes
    measured: bool = True  # whether the report holds the file at all
    unbranched: list[int] = field(default_factory=list)  # ones it touched marked `no branch`


def touched(
    files: Mapping[str, Mapping[str, Any]],
    changed: Mapping[str, set[int]],
    read: Reader = checkout,
) -> list[Touched]:
    """For each file of the package a change touched, the statements it touched (any of their
    lines: `statements_of`) and the branches out of them, and what of them ran; and what of
    them coverage does not measure, which is not counted and is named: a statement it excludes
    (by its first line, whichever of its lines the change touched) and one marked
    `# pragma: no branch`, whose branches it does not measure. A line coverage.py does not
    count (a comment, a blank) is not counted here either. A file the report does not hold is
    said."""
    found = []
    for path in sorted(changed):
        if part_of(path) is None:
            continue
        file = files.get(path)
        if file is None:
            found.append(Touched(path, Figure(), [], [], measured=False))
            continue
        source = read(path)
        lines = statements_of(source, changed[path]) if source is not None else set(changed[path])
        ran = set(file["executed_lines"]) & lines
        missing = sorted(set(file["missing_lines"]) & lines)
        excluded = sorted(set(file.get("excluded_lines", [])) & (lines | changed[path]))
        unbranched = sorted(no_branch(source, ran | set(missing))) if source is not None else []
        taken = [(a, b) for a, b in file.get("executed_branches", []) if a in lines]
        partial = sorted((a, b) for a, b in file.get("missing_branches", []) if a in lines)
        figure = Figure(len(ran) + len(missing), len(ran), len(taken) + len(partial), len(taken))
        if figure.statements or figure.branches or excluded:
            found.append(Touched(path, figure, missing, partial, excluded, True, unbranched))
    return found


def judge_touched(found: Sequence[Touched], baseline: Baseline) -> list[str]:
    """What fails of the lines a change touched: a file the report does not hold, their share
    under the threshold, and any line of a file that must be complete left out or excluded."""
    failures = []
    whole = Figure()
    for item in found:
        if not item.measured:
            failures.append(
                f"{item.path}: this change touched it, and coverage did not measure it (a "
                "folder without `__init__.py` is not walked)"
            )
            continue
        whole.add(item.figure)
        unmeasured_here = item.missing or item.partial or item.excluded or item.unbranched
        if item.path in baseline.complete and unmeasured_here:
            failures.append(
                f"{item.path}: every line a change touches in the gate code runs, and "
                f"{describe(item)} did not"
            )
    share = whole.combined
    if share is not None and share < baseline.threshold:
        failures.append(
            f"the lines this change touched: {share:.2f}% run, under {baseline.threshold:g}%"
        )
    return failures


def describe(item: Touched) -> str:
    said = []
    if item.missing:
        said.append("lines " + ", ".join(map(str, item.missing)))
    if item.partial:
        said.append(
            "branches " + ", ".join(f"{a}->{'exit' if b < 0 else b}" for a, b in item.partial)
        )
    if item.excluded:
        said.append("lines coverage excludes " + ", ".join(map(str, item.excluded)))
    if item.unbranched:
        said.append("lines marked `no branch` " + ", ".join(map(str, item.unbranched)))
    return " and ".join(said)


def unmeasured_of(item: Touched) -> str:
    """What coverage does not measure of the lines a change touched in one file, as the
    summary's table names it."""
    said = []
    if item.excluded:
        said.append("excluded " + ", ".join(map(str, item.excluded)))
    if item.unbranched:
        said.append("no branch " + ", ".join(map(str, item.unbranched)))
    return "; ".join(said) or "-"


@dataclass
class Against:
    """The lines a change touched, read against one of the branches it is to merge into: the
    refs given for it, their merge base with HEAD, what the change moved and what it touched
    from there."""

    refs: list[str]
    merge_base: str
    moves: list[Move]
    touched: list[Touched]

    def said(self) -> str:
        return f"{', '.join(self.refs)} (merge base {self.merge_base[:8]})"


def as_committed() -> None:
    """Refuses (`ValueError`, in words) a package whose Python on disk is not HEAD's, byte for
    byte. The check reads the change from git, between the merge base and HEAD, and the code from
    the disk, as coverage.py measured it; where the two differ, a line of git's diff is another
    line on disk (the eighth re-check's finding 7: nine lines not committed, above a committed
    change, moved git's line numbers onto code that ran, and a function nothing ran passed). So
    each `.py` file under `src/mendari` on disk, at any depth (in a folder git ignores, `build/`,
    or does not track, too), is hashed as git hashes a blob, from its bytes as they are (`git
    hash-object --no-filters --stdin-paths`: no clean filter and no conversion of line ends that
    the repository's configuration or attributes would apply), and held to HEAD's tree (`git
    ls-tree -r HEAD`): a file on disk that the tree does not hold, a file of the tree that is not
    on disk or is no file, one whose bytes differ, a name with a line break (which `--stdin-paths`
    cannot read), a folder the walk cannot read, and every symbolic link in the package, whatever
    it links to (whose bytes are another file's; `unmeasured` fails each too), are each refused,
    whatever git's index, its configuration or its ignore rules say. The ninth re-check's finding 4:
    the tenth fix round read `git status`, which reports nothing of a file whose index entry is
    marked `--assume-unchanged` or `--skip-worktree` (git's documented behaviour), so the eighth's
    nine lines passed again so marked; a clean filter the repository sets passes them to `git
    status` as well. Of what `git status` named, what holds no Python (`__pycache__/`, a template)
    moves no line of the check's and is read past, as before (a limit), and so is a Python file's
    executable bit, which moves none. A checkout whose line ends git converted (`core.autocrlf`) is
    refused; CI's converts none. CI's checkout is HEAD; a developer commits or stashes first. Read
    in `git_environment`, as every git command of the check, wherever the check reads git against
    the disk: the change against a base (`against`), and `git blame` of HEAD for the threshold's
    evidence (`history`).

    Under the checks' threat model (the module's docstring), an honest change that gets a wrong
    verdict here is in scope, a defect to fix; a change crafted on purpose to evade it is not, and
    is a matter for code review."""
    tree: dict[str, tuple[str, str]] = {}  # each `.py` file HEAD holds: its mode and its blob
    for entry in run_git("ls-tree", "-r", "-z", "HEAD", "--", str(PACKAGE)).split(b"\0"):
        meta, _, listed = entry.partition(b"\t")
        path = nfc(listed.decode("utf-8", errors="surrogateescape"))
        if path.endswith(".py"):
            mode, _, blob = meta.decode("ascii").split()
            tree[path] = (mode, blob)
    differs: list[str] = []
    disk: dict[str, str] = {}  # each `.py` file on disk, by its name as compared and as it is
    unreadable = functools.partial(_unreadable, differs)
    for folder, folders, names in os.walk(ROOT / PACKAGE, onerror=unreadable):
        for name in sorted([*folders, *names]):
            whole = Path(folder, name)
            path = whole.relative_to(ROOT).as_posix()
            if whole.is_symlink():
                differs.append(f"`{nfc(path)}`, a symbolic link")
            elif name.endswith(".py") and name in names:
                disk[nfc(path)] = path
    differs += [f"`{path}`, which HEAD does not hold" for path in sorted(set(disk) - set(tree))]
    differs += [f"`{path}`, which is not on disk" for path in sorted(set(tree) - set(disk))]
    differs += [
        f"`{path}`, which HEAD holds as no file (mode {mode})"
        for path, (mode, _) in sorted(tree.items())
        if mode not in _FILE_MODES
    ]
    both = sorted(path for path in set(disk) & set(tree) if tree[path][0] in _FILE_MODES)
    differs += [
        f"`{path}`, a name with a line break" for path in both if "\n" in path or "\r" in path
    ]
    both = [path for path in both if "\n" not in path and "\r" not in path]
    given = b"".join(os.fsencode(disk[path]) + b"\n" for path in both)
    hashed = run_git("hash-object", "--no-filters", "--stdin-paths", given=given).split()
    differs += [
        f"`{path}`, whose bytes differ from HEAD's"
        for path, blob in zip(both, hashed, strict=True)
        if blob.decode("ascii") != tree[path][1]
    ]
    if differs:
        raise ValueError(
            f"the package on disk is not HEAD ({', '.join(differs[:5])}"
            f"{', ...' if len(differs) > 5 else ''}): the check reads the change from git's HEAD "
            "and the code from the disk, which would then be read against each other; commit "
            "or stash first"
        )


def _unreadable(differs: list[str], error: OSError) -> None:
    """A folder of the package the walk of `as_committed` cannot read, said and refused."""
    folder = Path(str(error.filename))
    named = folder.relative_to(ROOT).as_posix() if folder.is_relative_to(ROOT) else str(folder)
    differs.append(f"`{nfc(named)}`, a folder that cannot be read")


def against(refs: Sequence[str], files: Mapping[str, Mapping[str, Any]]) -> list[Against]:
    """The change read against each of `refs` (`--base`), once for each merge base they give, the
    package on disk as HEAD holds it (`as_committed`)."""
    as_committed()
    by_merge: dict[str, list[str]] = {}
    for ref in refs:
        by_merge.setdefault(merge_base_of(ref), []).append(ref)
    found = []
    for merge, named in by_merge.items():
        hunks = hunks_of(git_diff(merge))
        moved = decided_twice(hunks, checkout, functools.partial(shown, merge))
        found.append(Against(named, merge, moved, touched(files, lines_left(hunks, moved))))
    return found


# -- the evidence for the threshold ----------------------------------------------------------------

_BLAME = re.compile(r"^(?P<commit>[0-9a-f]{40}) \d+ (?P<line>\d+)")


def blamed(porcelain: str) -> dict[str, set[int]]:
    """The lines of one file each commit last changed, from `git blame --line-porcelain`: each
    line's entry opens with the commit, its line in that commit and its line now."""
    found: dict[str, set[int]] = {}
    for row in porcelain.split("\n"):  # git's lines, as `hunks_of` reads them
        head = _BLAME.match(row)
        if head:
            found.setdefault(head["commit"], set()).add(int(head["line"]))
    return found


def history(files: Mapping[str, Mapping[str, Any]], count: int) -> list[tuple[str, Figure]]:
    """What `changed.threshold` is set from: the last `count` changes on HEAD's first-parent
    line (on main, each pull request merged) that left statements or branches of the package
    standing (`git blame`), each with what of those ran, by the report of HEAD's tree, the
    package on disk held to it (`as_committed`: blame's line numbers are HEAD's, and the report's
    the disk's; the ninth re-check's finding 4). Newest first; a change none of whose lines stand
    (one to the tests or the notes) is passed over."""
    as_committed()

    def git(*arguments: str) -> str:
        return run_git(*arguments).decode("utf-8", errors="replace")  # bytes: no "\r" is a newline

    lines_of: dict[str, dict[str, set[int]]] = {}
    for path in files:
        porcelain = git("blame", "--line-porcelain", "--first-parent", "HEAD", "--", path)
        for commit, lines in blamed(porcelain).items():
            lines_of.setdefault(commit, {})[path] = lines
    found: list[tuple[str, Figure]] = []
    for change in git("log", "--first-parent", "--format=%H%x09%s", "HEAD").split("\n"):
        commit, _, subject = change.partition("\t")
        whole = Figure()
        for item in touched(files, lines_of.get(commit, {})):
            whole.add(item.figure)
        if whole.statements or whole.branches:
            found.append((f"{commit[:8]} {subject}", whole))
            if len(found) == count:
                break
    return found


def history_summary(found: Sequence[tuple[str, Figure]], threshold: float) -> str:
    """Each change's share run, lowest first, then their percentiles and how many fall under
    the threshold (nearest rank, rounded down: the share that many changes reached)."""
    ranked = sorted(found, key=lambda item: item[1].combined or 0.0)
    out = [
        f"{_pc(figure.combined):>8}  {figure.run + figure.taken:>5,} of "
        f"{figure.statements + figure.branches:>5,}  {name}"
        for name, figure in ranked
    ]
    shares = [figure.combined or 0.0 for _, figure in ranked]
    if not shares:
        return "No change left a statement or a branch that stands."
    at = {q: shares[int(q * (len(shares) - 1) / 100)] for q in (5, 10, 20, 25, 50)}
    under = sum(1 for share in shares if share < threshold)
    out += [
        "",
        f"{len(shares)} changes, by the share of their statements and branches still standing "
        "that ran: " + ", ".join(f"p{q:02d} {value:.2f}%" for q, value in at.items()) + ".",
        f"Under the threshold, {threshold:g}%: {under} of {len(shares)}.",
    ]
    return "\n".join(out)


# -- the report ------------------------------------------------------------------------------------


def _pc(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}%"


def summary(
    figures: Mapping[str, Figure],
    each: Mapping[str, Figure],
    baseline: Baseline,
    verdict: Verdict,
    found: Sequence[Touched] | None,
    failures: Sequence[str],
    pull_request: bool = False,
    found_moves: Sequence[Move] = (),
    others: Sequence[Against] = (),
    first: str = "",
) -> str:
    """The report, as Markdown: the lines this change touched as `found` and `found_moves` say,
    read against `first` where `others` holds the same read against each other base."""
    total = figures[TOTAL]
    out = [
        "## Coverage",
        "",
        f"**{_pc(total.percent('lines'))}** of statements and **{_pc(total.percent('branches'))}** "
        f"of branches run ({_pc(total.combined)} together, as coverage.py counts them): "
        f"{total.run:,} of {total.statements:,} statements and {total.taken:,} of "
        f"{total.branches:,} branches.",
        "",
    ]
    raise_now = [] if pull_request else verdict.above
    problems = [*verdict.below, *raise_now, *verdict.new, *verdict.gone, *failures]
    if problems:
        out += ["### Failed", ""] + [f"- {line}" for line in problems] + [""]
    if pull_request and verdict.above:
        out += ["### Floors to raise (a notice on a pull request; a failure on main)", ""]
        out += [f"- {line}" for line in verdict.above] + [""]
    out += ["| Part | Lines | Floor | Branches | Floor |", "|---|---:|---:|---:|---:|"]
    for part in sorted(figures, key=lambda name: (name != TOTAL, name)):
        floors = baseline.floors.get(part, {})
        out.append(
            f"| {part} | {_pc(figures[part].percent('lines'))} | {_pc(floors.get('lines'))} "
            f"| {_pc(figures[part].percent('branches'))} | {_pc(floors.get('branches'))} |"
        )
    if verdict.raisable:
        out += ["", "Floors that could rise (`--update` raises them):", ""]
        out += [f"- {line}" for line in verdict.raisable]
    sections = [(first, found, found_moves)]
    sections += [(other.said(), other.touched, other.moves) for other in others]
    for name, its_found, its_moves in sections:
        heading = f", against {name}" if others else ""
        out += ["", f"### The lines this change touched{heading}", ""]
        out += _touched_lines(its_found, its_moves, baseline)
    out += ["", "<details><summary>Each module</summary>", ""]
    out += ["| Module | Lines | Branches |", "|---|---:|---:|"]
    for path, figure in each.items():
        out.append(
            f"| `{path}` | {_pc(figure.percent('lines'))} | {_pc(figure.percent('branches'))} |"
        )
    out += ["", "</details>", ""]
    return "\n".join(out)


def _touched_lines(
    found: Sequence[Touched] | None, found_moves: Sequence[Move], baseline: Baseline
) -> list[str]:
    """The report's part on the lines a change touched, read against one base."""
    out: list[str] = []
    if found is None:
        out.append("Not measured: no base to compare with.")
    elif not found:
        out.append("No statement or branch in `src/` changed.")
    else:
        whole = Figure()
        for item in found:
            whole.add(item.figure)
        complete = ", ".join(f"`{path}`" for path in baseline.complete)
        out += [
            f"**{_pc(whole.combined)}** of the {whole.statements} statements and "
            f"{whole.branches} branches this change touched ran (threshold "
            f"{baseline.threshold:g}%; every one, in {complete}).",
            "",
            "| File | Statements | Branches | Not run | Not measured |",
            "|---|---:|---:|---|---|",
        ]
        for item in found:
            if not item.measured:
                out.append(f"| `{item.path}` | - | - | not measured | - |")
                continue
            missed = describe(Touched(item.path, item.figure, item.missing, item.partial))
            out.append(
                f"| `{item.path}` | {item.figure.run}/{item.figure.statements} "
                f"| {item.figure.taken}/{item.figure.branches} | {missed or '-'} "
                f"| {unmeasured_of(item)} |"
            )
    if found_moves:
        out += [
            "",
            "Moved, and not counted: each a whole definition, or a body under a header that "
            "changed, this change removed in one place and added in another, the same code there, "
            "its old definition gone, in no block it was not in, and in no more functions.",
            "",
        ]
        out += [f"- {move.said()}" for move in found_moves]
    return out


def _said(error: Exception) -> str:
    """What a refusal says: git's own words where git failed, else the error's."""
    if isinstance(error, subprocess.CalledProcessError):
        return bytes(error.stderr or b"").decode("utf-8", errors="replace").strip()
    return str(error)


def main(argv: Sequence[str] | None = None) -> int:
    if sys.flags.optimize:  # first: `-OO` drops the docstring the arguments' help is read from
        print(
            "check_coverage: run with Python's optimizations on (`python -O`, or PYTHONOPTIMIZE "
            "set), under which its compiler drops every `assert`: coverage.py's reading in this "
            "process would count none of them, which the suite ran, and the check would name "
            "each as code that cannot run. Run it without them.",
            file=sys.stderr,
        )
        return 2
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--report", type=Path, default=REPORT, help="coverage.py's JSON report")
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument(
        "--base",
        action="append",
        default=[],
        help="a ref a change is measured against (its merge base with it); given more than once "
        "(a pull request's base, and main), the change must hold against each",
    )
    parser.add_argument(
        "--pull-request",
        action="store_true",
        help="a pull request's run: a floor that could rise is a notice, not a failure",
    )
    parser.add_argument("--summary", type=Path, help="also write the report here, as Markdown")
    parser.add_argument("--update", action="store_true", help="write the floors from the report")
    parser.add_argument(
        "--history",
        type=int,
        metavar="N",
        help="the evidence for the threshold: what ran of each of the last N changes",
    )
    args = parser.parse_args(argv)
    try:
        files = files_of(json.loads(args.report.read_text(encoding="utf-8")))
        baseline = Baseline.read(args.baseline)
    except (OSError, ValueError, KeyError) as error:
        print(f"check_coverage: {error}", file=sys.stderr)
        return 2
    if args.history:
        try:
            found = history(files, args.history)
        except (subprocess.CalledProcessError, ValueError) as error:
            print(f"check_coverage: the history cannot be read: {_said(error)}", file=sys.stderr)
            return 2
        print(history_summary(found, baseline.threshold))
        return 0
    figures = parts(files)
    if args.update:
        updated(figures, baseline).write(args.baseline)
        print(f"wrote {args.baseline}")
        return 0
    verdict = judge(figures, baseline)
    measured: list[Against] = []
    if args.base:
        try:
            measured = against(args.base, files)
        except subprocess.CalledProcessError as error:
            print(
                f"check_coverage: no change can be read against {', '.join(args.base)}: "
                f"{_said(error)}",
                file=sys.stderr,
            )
            return 2
        except OrderBound as error:  # the move rule's verdict, bound to an order
            print(f"check_coverage: {error}", file=sys.stderr)
            return 2
        except ValueError as error:  # what git wrote, or the checkout holds, that is refused
            print(f"check_coverage: the change cannot be read: {error}", file=sys.stderr)
            return 2
    try:
        failures = [*unmeasured(files), *incomplete(files, baseline.complete), *unreachable(files)]
    except ValueError as error:  # a file of the package the check refuses to read otherwise
        print(f"check_coverage: the checkout cannot be read: {error}", file=sys.stderr)
        return 2
    for each in measured:
        said = judge_touched(each.touched, baseline)
        failures += [f"against {each.said()}: {line}" for line in said] if measured[1:] else said
    head = measured[0] if measured else None
    text = summary(
        figures,
        modules(files),
        baseline,
        verdict,
        None if head is None else head.touched,
        failures,
        args.pull_request,
        [] if head is None else head.moves,
        measured[1:],
        "" if head is None else head.said(),
    )
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as out:
            out.write(text)
    print(text)
    if args.pull_request:
        for line in verdict.above:  # a GitHub annotation, on the pull request's checks
            print(f"::notice title=A coverage floor to raise::{line}")
    return 1 if verdict.failed(args.pull_request) or failures else 0


if __name__ == "__main__":
    sys.exit(main())
