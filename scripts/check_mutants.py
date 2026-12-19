# SPDX-License-Identifier: Apache-2.0
"""The gate code's mutation score, held to a floor that only rises; every mutant that survives
is killed by a test or recorded as equivalent, and every function with no mutant is recorded.

    uv run python scripts/run_mutmut.py      # writes mutants/ ([tool.mutmut]); not `mutmut run`
    uv run python scripts/check_mutants.py [--base origin/main ...] [--budget SECONDS]
        [--summary FILE]

mutmut (`[tool.mutmut]` in pyproject.toml) makes one small change at a time to the gate code,
including the policy, its replay views and arithmetic, the manifest and workflow
gates and the log verifier. A mutant can change an operator like `>` to `>=`, alter
a constant or drop an argument. The tests that reach the changed function run for
each mutant. A failing test kills it. A surviving mutant identifies a change the
tests did not notice.

**Where a verdict comes from.** mutmut reads a mutant's verdict from the exit code of the process
it forks for the mutant's tests, and its own code raising in that process before any test runs
exits 1, as a failing test does (the second re-check: under a CPU-time limit lower than the one
mutmut asks for, a survivor read as killed with no test run). So each session under a mutant
writes, as it ends, what pytest says of it (`tests/support/mutant_sessions.py`: its exit status,
how many tests failed and were collected, how long it ran), and a code mutmut took from a
session is a verdict only as that report confirms it (`confirms`): a report of this run of
mutmut, the same exit status, a test failed for a kill (1, or pytest's internal error, 3), and
none for a survivor. A report is tied to its run by a name, never by a time: mutmut's
forced-fail session names the run before mutmut forks a process for any mutant, each such
process inherits the name, and its report carries it, so that the report of an earlier run of
the same mutant, left in a `mutants/` mutmut reused, confirms nothing. mutmut's own "no tests"
(33, no session) must agree with its own record of the tests that reach the function. Anything
else is unconfirmed, and is run again alone, as a stop is (below), and judged by the report of
that run. A `mutants/` whose run left no name fails as a whole.

**What the score covers.** The body of every function and method of the gate modules that mutmut
mutates. All that mutmut 3.8.1 (pinned) never mutates, and what holds each instead:

- the code at module and class level. `tests/test_gate_constants.py` holds it, outside the
  score: each constant and table, each class whole (each field's type, bounds and default, a
  model's settings, the enumerations), each value at module level as plain data of exactly its
  kind, each bound at its edge. The shape rule (`tests/test_mutation_score.py`) keeps the gate
  modules' levels to what that reads: no `if`, `try` or `with`, no unpacking, no class in a
  class, and no lambda outside a function's body;
- a decorated function (but one with a bare `@staticmethod` or `@classmethod`), `__new__`,
  `__getattribute__`, `__setattr__`, and an enumeration's `__init__` and
  `_generate_next_value_`. Such a function has no mutant, and fails unless it is recorded as
  `unmutated`, with why: one that only hands what it is given to a function mutmut mutates (a
  model's validators and properties hand their work so), or one in which none of mutmut's
  operators changes anything;
- every decorator, every annotation, and a parameter's default that is more than a name, a
  number or a string. At a module's or a class's level each decorator and each default is held
  as written (`DECORATORS`, `PARAMETER_DEFAULTS`), and each field's type with its class; no
  function's annotation runs, since the gate modules import `annotations` from `__future__` (the
  shape rule holds it), and nothing in the package reads one, since what reads a function's
  annotations must be handed it, and the package hands no function of the gate code on but to
  the builtin `sorted`, as its key, however a module names it (`tests/test_mutation_score.py`,
  `handed_on`, which reads a module's names scope by scope, as Python does: a `nonlocal` name
  where the nearest function around that binds it binds it, at any depth, and `sorted` only where
  no scope binds the name and no star import could; imported from its module or from any module
  that binds it, by name or by a star; reached on its module, on any module that binds it or
  binds a gate module, under any name, or on any package on the way; by its whole name; by
  `getattr` with its name written), nor hands on as a value a module through which one is reached
  (a gate module, a package on the way to one, or a module that binds one of these or a gate
  function: bound to another name, a parameter's default, a loop's iterable, an argument, to
  `getattr` with a name it computes or to `vars`, or its `__dict__` read: the sixth re-check's
  finding 3), and holds no relative import, which ruff refuses (TID252) and the test names. What
  `handed_on` does not follow it names, fail closed (the seventh re-check's finding 6): an import
  in a class's body that binds a gate function or a module through which one is reached, since a
  class's attributes are not followed; and wherever it is in the package, a namespace read at run
  time, by its kind and not by a list of names (the eighth re-check's finding 5: a function's
  `__globals__`, a frame's `f_globals` and `f_locals`, and `eval` reached a gate function, and
  nothing named them): `globals()`, `locals()` and `vars()` with no argument; a name of Python's
  own form (`__x__`) read as an attribute, a name or a string, and a `__getattr__` or
  `__getattribute__` defined, but the names that reach no function and no namespace
  (`DUNDERS_READ`: `__name__`, `__module__`, `__file__`, `__version__`, `__main__`,
  `__pycache__`, `__args__`, and `__traceback__`, whose frames only a frame's attribute reaches)
  and an initializer or a constructor called where it is read; what reaches a frame (`FRAMES`:
  `sys._getframe`, `inspect`'s and `traceback`'s ways to one, a traceback's, a generator's and a
  coroutine's frame, a frame's namespaces and its caller); and a builtin that runs code or imports
  a module by its name (`eval`, `exec`, `compile` and `__import__`, where the name is the
  builtin's) and the module of the builtins, imported. Each is allowed only by its place, with
  why (`NAMESPACES_READ`: on 2026-12-04 the package held five, an exception's attributes copied
  in `server/serving.py`, an agent's handler's `__call__` read in `agent_kit.py`, and `re`'s own
  three modules imported by name in `core/re2_syntax.py`; and no import in a class's body). The
  test also finds none of a list of readers by name (`get_type_hints`, `inspect.signature`,
  `__annotations__`, pydantic's `validate_call`, FastAPI's `Depends`), but no list is whole:
  FastAPI's route decorators read every handler's annotations, and the package names them, so
  what holds is that no gate function is handed on. Not held, and a reading of 2026-12-04: that
  no method of a gate class is handed on bound (to FastAPI as a route's handler, say); that no
  gate function is reached by a name made at run time, a module looked up by a string otherwise
  than by `__import__` (`importlib`, `sys.modules`, or another of the standard library's lookups
  by name), which `handed_on` neither follows nor names, and the package does to no gate module;
  and that pydantic reads a model's validators for their parameters alone, not what their
  annotations say;
- in a function's body, anything in the arguments of `len(...)` and `isinstance(...)`: 176
  mutants of the gate code, one a survivor no test of the whole suite noticed (the third
  re-check's finding 3);
- in a function, the words of an f-string: mutmut's operator for a string takes a plain string only
  (`operator_string`: "XX" around its text, its text in lower case, in upper case). 375 mutants of
  the gate code, 45 of them survivors, which changed the wording of 17 f-strings, each now pinned
  whole by a test (the fourth re-check's finding 2); and 5 more of an f-string with no words
  (`f"{reason}{PERSON_DECIDES}"`), "XX" around it, as mutmut makes "XXXX" of an empty plain string.
  A format's letters (`.2f` in `{x:.2f}`) are no words and are not changed: the gate code formats
  with `.2f` and `,` only (`tests/test_mutation_score.py` holds it), and `.2F` gives the same digits
  for every finite number, `NAN` or `INF` only for one that is not, which no confidence or threshold
  the gate is given is (a reading, not a test: a provider's probabilities are numbers from 0 to 1 or
  its answer is refused, `providers/agent.py` and `softmax`, and a manifest allows no NaN); nor are
  the words an expression's `=` writes before its value (`f"{c = }"` writes `c = 0.42`, as
  `f"c = {c!r}"` does), which are no run of an f-string's words and which no operator changes: the
  gate code holds none, and the literal test names one (the fifth re-check's finding 4);
- the job's mutmut makes both: `scripts/run_mutmut.py` runs `mutmut run` with that set emptied
  and an operator for an f-string's words added (`unskipped`; `fstring_words`, which makes of an
  f-string's words the texts `operator_string` makes of a plain string's, held by a test for each
  run of words of the gate code's f-strings, and for each of its plain strings that could be such
  words; on 2026-12-03 2,134 mutants where `mutmut run` alone made 1,578), and a `mutants/` that is
  not what it makes of this checkout as it is now fails (`made_otherwise`: each mutated file whole,
  and each file mutmut copies beside it, the tests among them, byte for byte);
- a triple-quoted string, which mutmut takes for a docstring (its operator returns at once):
  the shape rule refuses one in a function, in its body or its signature, that is not its
  docstring (none is in the gate code); at module and class level it is held as written;
- a number whose value plus one is the same (`1e999`, infinite): no mutant can be made of it,
  and the gate code holds none;
- in a function's body, a function or a class defined there (a decorated one, its decorators,
  its defaults) and a lambda's default: the shape rule refuses each, so a function's body holds
  none (none does today);
- what a `# pragma: no mutate`, `do_not_mutate` or its patterns, a type checker, or
  `mutate_only_covered_lines` would leave out: `tests/test_mutation_score.py` refuses the first
  two and pins the others off, and the gate code holds no line coverage excludes
  (`scripts/check_coverage.py`).

Each run of a string's words (and each f-string with none), each number and each truth value in a
function of the gate code is changed by a mutant the job's mutmut makes, and the gate code writes
no words by an expression's `=`, which none changes (`tests/test_mutation_score.py`,
`unchanged_literals`, names each): a kind of literal mutmut never mutates, wherever it sits in the
gate code, fails there, named, as the two strings above and the `=` would have. What none of
mutmut's operators changes anywhere (`MUTMUT_OPERATORS`, and the job's `fstring_words`), in this
code or any other, no mutant changes here either: a handler's exception (`except ValueError:`), or
an f-string's conversion (`!r`), say. The score measures what those operators change; the list
above is of the places in the gate code where they would change something and mutmut makes no
mutant, and what holds each instead.

**The checks' threat model.** The checks are for honest contributors, who make mistakes, and
CI's clean checkout of a change is the authority: what a check finds there is its verdict. An
honest change that gets a wrong verdict is a defect of the check, and is fixed. A change
written on purpose to get around a check is a matter for code review, not for the check. So what
holds each place above is held on the gate code as honest changes write it; code written to
hide from those rules (a gate function reached by a name made at run time, say) is for its
reviewer to see.

A mutant is named here by what it changes, never by mutmut's running number: the function
(`module.function`, or `module.Class.method`) and the mutation, the lines it takes out and the
lines it puts in, so that an edit elsewhere renames nothing. `tests/baselines/mutation.json`
records the equivalent ones (the change cannot be observed by any caller), each with a
one-line reason a reviewer checks, the code that reason rests on beyond the mutant's own function
(`rests_on`), and the hash of all of that code as it was when the reason was checked (`hash`,
`code_hash`: its syntax, docstrings and positions left out). A record of an unmutated function
holds the function's hash too. Then:

- a survivor not recorded as equivalent fails, named by its function and its mutation: kill it
  with a test that pins the behaviour, or record it, with its reason;
- a mutant recorded as equivalent that a test kills fails (it was not equivalent), and so does
  a record that matches no mutant (the code it named changed): remove the record;
- a record whose code changed since its hash was taken fails (`stale`), and says the hash the
  code has now: check the reason again, against the code as it is, and record that hash. A
  reason outlives no change to what it rests on;
- a record that rests on code its function neither reaches nor is reached by fails
  (`unrelated`): a reason rests on the code it is about, which is what the function names,
  directly or through what that names (a callee, a table, the class it takes, a class with
  its methods and validators), or what names it (a caller). A record cannot name other code to
  look founded. A reason about what its caller does with a value rests on code the function
  itself never meets (the policy that never reads a placeholder): a record names it apart, in
  `through`, whose code is hashed with the rest, so that a change to it reopens the reason
  (`stale`), and which must be code a caller of the function reaches (`unreached`). It founds
  nothing: `unfounded` never reads it, so a change to it makes no record new. The rule is loose
  where code is knit together: 79 of the 81 functions of `core/spec.py` reach the manifest's
  model or are reached by it (the second re-check), so there a record can rest on almost any of
  the module's code, and what holds it is its reviewer, who sees it listed whole;
- a function with no mutant that is not recorded as unmutated fails, and so does a record of a
  function mutmut mutates or the gate code does not define;
- a mutant whose tests mutmut stopped at its limits (15 times what they take on the code as it
  is, plus 15 seconds, of wall-clock time, and twice that of CPU time) has no verdict yet: a
  busy machine stops a survivor's tests first, since they all run, where a killed mutant's stop
  at the first that fails (the re-check: three survivors, stopped so, passed at 100%). Each,
  and each unconfirmed one, is run again alone, in a session of its own as mutmut runs it,
  after the same tests on the code as it is, whose time on this machine as it is now sets its
  limit, 5 times that (`rerun`): what its session's report then says is its verdict, and one
  that confirms nothing gives none, which fails. Stopped at that limit too, while the tests on the
  code as it is, run once more, take at most half as much again as before, the mutant hangs: a
  loop it made endless, perhaps, or a machine that stalled that session alone, which no check
  can tell apart. So a hang fails unless `hangs` in the file names it, with the loop it makes
  endless (none of today's mutants hangs), as an equivalent is recorded, its record tied to its
  code the same way; so recorded, it is detected, as PIT and Stryker count a timeout, and
  named. No kill rests on time alone, and a record of a hang whose tests end, or that no mutant
  matches, fails. The runs again share a budget of time (`--budget`; CI's job gives what is
  left of its own), and a mutant whose run again it did not hold fails, named, with why; more
  than `MOST_RUN_AGAIN` to run again in one run fail it, each named and none run again:
  mutmut's limits or the machine were wrong, or `mutants/` holds verdicts no session's report
  confirms. A run that crashed (mutmut's own runner, 255), a session that gave no verdict,
  mutmut's "skipped" (34, which mutmut 3.8.1 never gives), a mutant mutmut did not run, and any
  code this check does not know, fail, each in the score and not killed;
- the score, killed over the mutants not recorded as equivalent, under the file's `floor` fails.
  The floor only rises, and a record the merge base (with the branch the change merges into) did
  not hold must rest on code this change made, or be of a function in a module the merge base did
  not mutate, where no mutant was made to kill (`unfounded`, `newly_gated`; in the check
  `test (3.12)`, one of whose suite's parts holds `tests/test_mutation_score.py`, which
  `test (3.11)` and `test (3.13)` do not run: they run the core tests). With `--base` (a pull
  request's run, given its base and main:
  a pull request retargeted runs nothing again, as GitHub documents it, not tried), each record
  the change adds against any of them is listed in the summary, whole, for its reviewer, who
  checks its reason against the code, and each must rest on code changed since each: no machine
  can tell that a reason is true, only that it rests on code that changed and that its function
  reaches. Unless the mutmut `uv.lock` holds is another there, read as a version, never as the
  pin is spelled: another makes other mutants, so the records added are then not held to their
  code, and the summary says so, against which merge base, and why. Only another mutmut excuses
  a record so: a change that makes new mutants of the same code otherwise (mutmut's settings, or
  what `scripts/run_mutmut.py` makes) must kill each of them, since a record of one would rest
  on code no change made.

The tests a mutant runs are those `[tool.mutmut]` selects that reach its function, with
Hypothesis's examples fixed, no test failed for its time, and none that reads the machine's clock
(`tests/conftest.py`; the one that did, a decision's deadline, reads a clock of its own). mutmut
runs them fastest first, by what each took on the code as it is, and stops at the first that
fails (`-x`): which test that is can change with the machine, the verdict cannot. A mutant is
killed when any of its tests fails, whichever ran first; the tests share no state (pytest-xdist
runs them in any order). `PYTHONHASHSEED=0` fixes the rest: the order of tests that took the
same time, and of every set a test walks. Each mutant's session keeps its temporary files in a
folder of its own (`tests/conftest.py`): hundreds of sessions side by side once cleaned pytest's
shared folder at once, and a walk of it left unclosed failed a session whose tests all passed,
so that a mutant no test kills read as killed (2 fresh runs in 12; none of 4,734 sessions
since). A session stopped before its end leaves its folder, which the next session removes.

Exit status: 0 when the score holds, 1 when it does not, 2 when mutmut's results cannot be read.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import copy
import functools
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
BASELINE_FILE = "tests/baselines/mutation.json"  # in the repository, at any commit of it
BASELINE = ROOT / BASELINE_FILE
FORMAT = "mendari-mutation/1"
# mutmut's exit codes for a mutant's run (mutmut/stats.py), as the verdicts this check knows.
# Those it takes from a session of pytest's, the integer `pytest.main` returned in the process it
# forked for the mutant, are a verdict only as the session's own report confirms them
# (`confirms`): its own code raising in that process exits 1 too, with no test run.
KILLED = {1, 3}  # the tests failed; 3 is pytest's internal error, a kill if a test failed first
SURVIVED = {0}
NONE_COLLECTED = {5}  # pytest collected no test: a survivor too
FROM_A_SESSION = KILLED | SURVIVED | NONE_COLLECTED
NO_TESTS = {33}  # mutmut's own: no selected test reaches the function, and no session ran
# Where each session under a mutant reports what pytest says of it, in mutmut's folder, in what
# form, and where the name of the run of mutmut that wrote them is (tests/support/
# mutant_sessions.py, whose own constants a test holds these to).
REPORTS = "mendari-sessions"
REPORT_FORMAT = "mendari-mutant-session/1"
REPORTS_RUN = "run.json"
# mutmut's "skipped": mutmut 3.8.1 never gives it (its source holds only a wish to mark a skipped
# line so), and nothing legitimate makes one, so it fails as every verdict but killed or survived.
SKIPPED = {34}
# mutmut stopped the mutant's tests at its limits (15 times what they take on the code as it is,
# plus 15 seconds, of wall-clock time; twice that of CPU time) with SIGXCPU: -24 is what its
# runner reads, and its table names the forms other runners give it. That is not the tests'
# verdict: a busy machine stops a survivor's tests first, since they all run while a killed
# mutant's stop at the first that fails. Each is run again, alone (`rerun`), and judged by that.
TIMED_OUT = {-24, 24, 36, 152}
# mutmut's own runner crashed: its fork server turns an exception of its own into this exit,
# which its table calls a timeout. No verdict of the tests.
CRASHED = {255}
# The verdicts of a run that ended: only of such a mutant can it be said that its tests end. One
# mutmut stopped and not run again, or whose run again gave no verdict, ran to no end at all.
ENDED = ("killed", "survived", "no tests")
# A mutant's tests, run again alone, may take ALONE_TIMES what the same tests took on the code as
# it is just before, alone too, and ALONE_FLOOR_S seconds at least (a fresh session's start and
# collection on a busy machine); past that they are stopped. mutmut has already given them 15
# times what they take: still stopped alone at 5 times, their mutant hangs, or slows its tests
# five times over, and either is held only by a record (`hangs`). The tests on the code as it is
# must end in CLEAN_LIMIT_S, or nothing can be judged.
ALONE_TIMES = 5
ALONE_FLOOR_S = 60.0
CLEAN_LIMIT_S = 900.0
# After a mutant stopped alone, the same tests on the code as it is run once more: taking at most
# HANG_TOLERANCE times what they took just before it, the machine is taken as no slower. Two runs
# of the same tests one after the other differ by a tenth or so (14 s, give or take a tenth, on CI:
# the second re-check), and with no tolerance a run a fiftieth slower sent a mutant that hangs
# round again, and three in a row left it with no verdict.
HANG_TOLERANCE = 1.5
# How many times a mutant is run again while the machine keeps slowing, before it has no verdict.
ATTEMPTS = 3
# The time all the runs again of one check may take: ten minutes, by hand; CI's job `mutation`
# gives what is left of its own time (`--budget`), so that what was not run again is named before
# the job is cancelled without a word. On CI a mutant's tests take about 14 s alone (the second
# re-check), so a mutant run again takes about 28 s, and one that hangs about 100 (14, then 70
# stopped, then 14).
RERUN_BUDGET_S = 600.0
# The most mutants one check runs again; more, and it runs none: mutmut's limits or the machine
# were wrong. Each mutant mutmut stops holds one of its workers before the check and is run again
# in it; so many as this, added to the longest job recorded in which none stopped, end before the
# minute the check's budget ends at, and within mutmut's step's limit from the longest of its
# steps: `tests/test_mutation_score.py` holds both sums to the runs recorded in
# `tests/baselines/mutation_job.json` (with what one stopped mutant adds, measured) and to the
# workflow's limits; on 2026-12-03, at the times recorded then, 15 would not.
MOST_RUN_AGAIN = 14
# A mutant's name here: its function, the lines it takes out, the lines it puts in, and which of
# the identical mutations of that function it is.
Key = tuple[str, str, str, int]
# How a record's code is read: a file of the repository, by its path relative to it, or None.
Reader = Callable[[str], str | None]


@dataclass(frozen=True)
class Report:
    """What pytest said of one session of a mutant's tests, as the session wrote it as it ended
    (`tests/support/mutant_sessions.py`): its exit status, how many of its tests failed (an
    error in a test's setup or teardown is a failure) and were collected, and how long the
    session ran, from its start to its end."""

    exitstatus: int
    failed: int
    collected: int
    seconds: float


def read_report(path: Path, mutant: str, run: str | None = None) -> Report | None:
    """The report a session under `mutant` ("" for the code as it is) wrote at `path`, of the run
    of mutmut named `run` where one is given; None where there is none, or none of that form,
    that mutant or that run."""
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(held, dict) or held.get("format") != REPORT_FORMAT:
        return None
    if held.get("mutant") != mutant or (run is not None and held.get("run") != run):
        return None
    counts: list[int] = []
    for key in ("exitstatus", "failed", "collected"):
        count = held.get(key)
        if not isinstance(count, int) or isinstance(count, bool):
            return None
        counts.append(count)
    seconds = held.get("seconds")
    if not isinstance(seconds, int | float) or isinstance(seconds, bool) or seconds < 0:
        return None
    exitstatus, failed, collected = counts
    return Report(exitstatus, failed, collected, float(seconds))


def read_run(root: Path = ROOT) -> str | None:
    """The name of the run of mutmut whose reports `mutants/` holds (`REPORTS_RUN`, which its
    forced-fail session writes, before it forks a process for any mutant); None where there is
    none."""
    try:
        held = json.loads((root / "mutants" / REPORTS / REPORTS_RUN).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    run = held.get("run") if isinstance(held, dict) else None
    return run if isinstance(run, str) and run else None


def confirms(report: Report | None, code: int | None) -> bool:
    """Whether a session's report (of the run that gave the code) confirms the exit code taken
    from the process it ran in: the same exit status, and what the code says, a test failed
    for a kill, none for a survivor (and some ran), none collected for 5."""
    if report is None or code is None or report.exitstatus != code:
        return False
    if code in KILLED:
        return report.failed > 0
    if code in SURVIVED:
        return report.failed == 0 and report.collected > 0
    return code in NONE_COLLECTED and report.collected == 0


@dataclass(frozen=True)
class Mutant:
    """One of mutmut's mutants, named by what it changes."""

    name: str  # mutmut's own, which its numbering can change
    function: str  # module.function or module.Class.method
    before: str  # the lines it takes out, each stripped, one per line
    after: str  # the lines it puts in
    code: int | None  # mutmut's exit code for its run
    # The same mutation of the same text can be made at several places of one function (an
    # `outcome = ...` written three times): which of them this is, in the function's order, and
    # how many there are.
    occurrence: int = 1
    of: int = 1
    # How its tests ran again alone, after mutmut stopped them at its limits or its session's
    # report did not confirm mutmut's code (`rerun`): `again` says its code and report are then
    # that run's, and `hangs` that they ran past their limit there too.
    alone: str = ""
    hangs: bool = False
    # The report of the session its code was taken from, of the run that gave the code (None
    # where there is none).
    report: Report | None = None
    # How many tests mutmut's own record says reach its function (None where it was not read).
    tests: int | None = None
    again: bool = False

    @property
    def key(self) -> Key:
        return (self.function, self.before, self.after, self.occurrence)

    @property
    def verdict(self) -> str:
        if self.hangs:
            return "hangs"
        if self.code in NO_TESTS and self.tests:
            return "unconfirmed"  # mutmut's record of tests, read now, lists some
        return verdict_of(self.code, self.report)

    def said(self) -> str:
        where = f" ({self.occurrence} of {self.of})" if self.of > 1 else ""
        return f"{self.function}: {one_line(self.before)} -> {one_line(self.after)}{where}"


def verdict_of(code: int | None, report: Report | None = None) -> str:
    """What an exit code of a mutant's run says: one taken from a session of pytest's only as the
    session's report confirms it (`confirms`), "unconfirmed" otherwise; mutmut's own as its
    table names them (`mutmut/stats.py`), 255 apart."""
    if code in FROM_A_SESSION:
        if not confirms(report, code):
            return "unconfirmed"
        if code in KILLED:
            return "killed"
        return "survived" if code in SURVIVED else "no tests"
    if code in NO_TESTS:
        return "no tests"
    if code in SKIPPED:
        return "skipped"
    if code in TIMED_OUT:
        return "timed out"
    if code in CRASHED:
        return "crashed"
    return "not run" if code is None else f"exit code {code}"


def one_line(text: str) -> str:
    return " / ".join(text.splitlines()) or "(nothing)"


def mutation_of(diff: str) -> tuple[str, str]:
    """The lines a unified diff takes out and puts in, each stripped of its indentation, so that
    re-indenting a function changes no mutant's name. A line is what mutmut ends at a newline
    (`get_diff_for_mutant` splits and joins its lines at "\n"), and nowhere else: a form feed or
    U+0085 in a string ends none (`str.splitlines` would)."""
    before, after = [], []
    for line in diff.split("\n"):
        if line.startswith(("---", "+++", "@@")):
            continue
        if line.startswith("-"):
            before.append(line[1:].strip())
        elif line.startswith("+"):
            after.append(line[1:].strip())
    return "\n".join(before), "\n".join(after)


def function_of(name: str) -> str:
    """A mutant's function from mutmut's name for it: `module.x_function__mutmut_3` names
    `module.function`, and a method's, which mutmut writes with the class between two U+01C1
    characters (LATIN LETTER LATERAL CLICK), names `module.Class.method`."""
    mangled = name.partition("__mutmut_")[0]
    module, _, local = mangled.rpartition(".")
    if "\N{LATIN LETTER LATERAL CLICK}" in local:
        _, owner, method = local.split("\N{LATIN LETTER LATERAL CLICK}")
        return f"{module}.{owner}.{method}"
    return f"{module}.{local.removeprefix('x_')}"


def number_of(name: str) -> int:
    """mutmut's running number of a mutant within its function (`...__mutmut_17` -> 17)."""
    return int(name.rpartition("__mutmut_")[2])


def counted(mutants: Iterable[Mutant]) -> list[Mutant]:
    """The mutants, each told which of the identical mutations of its function it is, in the
    order mutmut numbers them, which is the order of the function's text."""
    ordered = sorted(mutants, key=lambda mutant: (mutant.function, number_of(mutant.name)))
    total = Counter((m.function, m.before, m.after) for m in ordered)
    seen: Counter[tuple[str, str, str]] = Counter()
    found = []
    for mutant in ordered:
        same = (mutant.function, mutant.before, mutant.after)
        seen[same] += 1
        found.append(replace(mutant, occurrence=seen[same], of=total[same]))
    return found


def mutated_files(pyproject: Path = ROOT / "pyproject.toml") -> list[str]:
    config = tomllib.loads(pyproject.read_text(encoding="utf-8"))["tool"]["mutmut"]
    return list(config["only_mutate"])


def read_mutants(files: Iterable[str], root: Path = ROOT) -> list[Mutant]:
    """mutmut's mutants of `files` and their verdicts, from its folder `mutants/`: each with the
    report its session wrote there (`REPORTS`), where that report is of the run named there
    (`read_run`; no report is, where none is named). Their diffs are mutmut's own (`mutmut
    show`), read in this process."""
    from mutmut.mutation.diff_apply import get_diff_for_mutant

    found = []
    run = read_run(root)
    here = Path.cwd()
    os.chdir(root)  # mutmut reads its folder relative to the working directory
    try:
        for path in files:
            meta = json.loads((root / "mutants" / f"{path}.meta").read_text(encoding="utf-8"))
            for name, code in meta["exit_code_by_key"].items():
                before, after = mutation_of(get_diff_for_mutant(name, path=path))
                held = root / "mutants" / REPORTS / f"{name}.json"
                report = read_report(held, name, run) if run else None
                found.append(Mutant(name, function_of(name), before, after, code, report=report))
    finally:
        os.chdir(here)
    return counted(found)


# -- what mutmut makes -----------------------------------------------------------------------------

# mutmut 3.8.1 makes no mutant of anything in the arguments of a call to `len` or `isinstance`
# (`NEVER_MUTATE_FUNCTION_CALLS`, `mutmut/mutation/file_mutation.py`), so the code there was
# mutated by nothing: 176 mutants of the gate code, one of them a survivor no test of the whole
# suite noticed (the third re-check's finding 3: `_keyword_problems`, `isinstance(count, bool)`
# made `isinstance(None, bool)`). The job's mutmut runs with that set emptied
# (`scripts/run_mutmut.py`, `unskipped`), and `made_otherwise` refuses a `mutants/` made
# otherwise, or of other code.
SKIPPED_CALLS = frozenset({"len", "isinstance"})
# mutmut 3.8.1's operators (`mutation_operators`, `mutmut/mutation/mutators.py`), each by the kind
# of node it takes and its name, in its order. Its operator for a string takes a plain string only
# (`operator_string`: "XX" around its text, its text in lower case, in upper case), so the words of
# an f-string were mutated by nothing: 389 such changes of the gate code, 51 of them survivors, 45
# of which changed the wording of 17 f-strings (the fourth re-check's finding 2). The job's mutmut
# makes those changes to an f-string's words too (`fstring_words`, added by `unskipped`), and a
# list other than this one is refused, so that another version's operators are never added to
# unseen.
MUTMUT_OPERATORS = (
    ("BaseNumber", "operator_number"),
    ("BaseString", "operator_string"),
    ("Name", "operator_name"),
    ("Assign", "operator_assignment"),
    ("AnnAssign", "operator_assignment"),
    ("AugAssign", "operator_augmented_assignment"),
    ("UnaryOperation", "operator_remove_unary_ops"),
    ("Call", "operator_dict_arguments"),
    ("Call", "operator_arg_removal"),
    ("Call", "operator_symmetric_string_methods_swap"),
    ("Call", "operator_unsymmetrical_string_methods_swap"),
    ("Lambda", "operator_lambda"),
    ("CSTNode", "operator_keywords"),
    ("CSTNode", "operator_swap_op"),
    ("Match", "operator_match"),
    ("IfExp", "operator_if_exp"),
)


def fstring_words(node: Any) -> Iterator[Any]:
    """mutmut's own changes of a plain string's text (`operator_string`: "XX" around it, then
    its letters in lower case, then in upper case, each only where it changes the text, escapes
    kept as mutmut keeps them, a raw string's as a raw string's), made to each run of words of an
    f-string (`libcst.FormattedString`), one mutant for each change: the text between its
    expressions, which mutmut mutates already; and "XX" around one with no words, as mutmut makes
    "XXXX" of an empty plain string. Not a format's letters (`.2f` in `{x:.2f}`, a
    part of an expression, not of the f-string): upper case gives the same digits for every
    finite number (`tests/test_mutation_score.py` holds the gate code's to `.2f` and `,`; "What
    the score covers", above, says why no other number reaches them)."""
    import libcst as cst
    from mutmut.mutation.mutators import NON_ESCAPE_SEQUENCE

    raw = "r" in node.prefix.lower()
    runs = re.compile(r"((?<!\\)[^\\]+)") if raw else NON_ESCAPE_SEQUENCE
    words = 1 if raw else 2  # the group of a run of text, not an escape

    def cased(text: str, case: Callable[[str], str]) -> str:
        return runs.sub(lambda m: case(m.group(words)) if m.group(words) else m.group(0), text)

    if not any(isinstance(part, cst.FormattedStringText) for part in node.parts):
        # No words (`f"{reason}{PERSON_DECIDES}"`): its text is empty, as an empty plain string's
        # is, of which mutmut makes "XXXX"; so "XX" around it.
        xx = cst.FormattedStringText("XX")
        yield node.with_changes(parts=[xx, *node.parts, xx])
        return
    for at, part in enumerate(node.parts):
        if not isinstance(part, cst.FormattedStringText):
            continue
        text = part.value
        for changed in ("XX" + text + "XX", cased(text, str.lower), cased(text, str.upper)):
            if changed != text:
                parts = [*node.parts[:at], part.with_changes(value=changed), *node.parts[at + 1 :]]
                yield node.with_changes(parts=parts)


@contextlib.contextmanager
def unskipped() -> Iterator[None]:
    """mutmut, in this process and in those it forks to make the mutants, making the ones it
    skips in the arguments of `len(...)` and `isinstance(...)` (its set of such calls emptied),
    and the changes of an f-string's words it never makes (`fstring_words`, an operator added
    to its own); both as they were after. Raises RuntimeError where the set or the operators are
    not those mutmut 3.8.1 ships, so that another version's are never changed, or left as they
    are, unseen."""
    import libcst as cst
    from mutmut.mutation import file_mutation, mutators

    calls = file_mutation.NEVER_MUTATE_FUNCTION_CALLS
    if calls != SKIPPED_CALLS:
        raise RuntimeError(
            f"mutmut skips the arguments of calls to {sorted(calls)}, not of "
            f"{sorted(SKIPPED_CALLS)}: read what this mutmut leaves out, and say it here"
        )
    operators = mutators.mutation_operators
    shipped = tuple((kind.__name__, operator.__name__) for kind, operator in operators)
    if shipped != MUTMUT_OPERATORS or operators is not file_mutation.mutation_operators:
        raise RuntimeError(
            "mutmut's operators are not those of mutmut 3.8.1: read what this mutmut leaves "
            "out, and say it here"
        )
    added = (cst.FormattedString, fstring_words)
    calls.clear()
    operators.append(added)  # type: ignore[attr-defined]  # a list, typed as a sequence
    try:
        yield
    finally:
        calls.update(SKIPPED_CALLS)
        operators.remove(added)  # type: ignore[attr-defined]


@dataclass(frozen=True)
class Made:
    """What mutmut makes of one file: its mutants, by mutmut's own names (`module.x_f__mutmut_3`:
    a function's mutants numbered in order), the hash of each function it mutates, of its code
    as `ast` reads it, by which mutmut itself tells that a function changed, and the mutated
    file's text, which mutmut writes to `mutants/` (all of the file's code, its mutants with
    it)."""

    names: frozenset[str]
    hashes: dict[str, str]
    code: str = ""


def made_now(files: Iterable[str], root: Path = ROOT) -> dict[str, Made]:
    """What mutmut, run as the job runs it (`unskipped`), makes of each of `files` as it is now,
    by its own code for that (`mutate_file_contents`), in this process."""
    from mutmut.mutation.file_mutation import mutate_file_contents
    from mutmut.utils.format_utils import get_mutant_name

    found = {}
    here = Path.cwd()
    os.chdir(root)  # mutmut reads its settings from the working directory
    try:
        with unskipped():
            for path in files:
                made = mutate_file_contents(path, (root / path).read_text(encoding="utf-8"))
                names = frozenset(get_mutant_name(Path(path), name) for name in made.mutant_names)
                found[path] = Made(names, dict(made.hash_by_function_name), made.code)
    finally:
        os.chdir(here)
    return found


def made_otherwise(files: Iterable[str], root: Path = ROOT) -> list[str]:
    """What in `mutants/` is not what the job's mutmut makes of this checkout as it is now, each
    said. A mutated file whose mutants (by mutmut's own names), functions (by mutmut's hash of
    each it mutates) or text are not what it makes of the file now (`made_now`): a `mutants/`
    made by `mutmut run` alone lacks the mutants it skips (the arguments of `len` and
    `isinstance`, an f-string's words), and one made before the code changed holds the code it
    was, wherever it changed (the text is all of it: comparing the functions mutmut mutates alone
    let a change at module or class level, or to a decorated function, pass, the fourth
    re-check's finding 3). And each file mutmut copies there beside them (`copied_otherwise`): one
    made before a test changed ran that test as it was. Either fails, whatever its verdicts: its
    score is not this checkout's."""
    said = []
    now = made_now(files, root)
    for path in files:
        meta = json.loads((root / "mutants" / f"{path}.meta").read_text(encoding="utf-8"))
        names = frozenset(meta["exit_code_by_key"])
        hashes = meta.get("hash_by_function_name", {})
        made = now[path]
        try:
            text: str | None = (root / "mutants" / path).read_text(encoding="utf-8")
        except OSError:
            text = None
        changed = sorted(
            name
            for name in made.hashes.keys() | hashes.keys()
            if made.hashes.get(name) != hashes.get(name)
        )
        if names == made.names and not changed and text == made.code:
            continue
        missing, extra = len(made.names - names), len(names - made.names)
        functions = ""
        if changed:
            functions = f"; the code of {len(changed)} functions is not what was mutated"
        if text is None:
            functions += ", and it holds no mutated file"
        elif text != made.code:
            functions += ", and its mutated text is not what it makes now"
        said.append(
            f"`mutants/` holds what mutmut makes of {path} otherwise than the job's mutmut "
            f"(`scripts/run_mutmut.py`) makes of it as it is: {missing} of its mutants are not "
            f"there and {extra} there it does not make{functions}: make `mutants/` afresh with it "
            "(`mutmut run` alone skips the arguments of `len` and `isinstance`, and an "
            "f-string's words)"
        )
    copies = copied_otherwise(files, root)
    return [*said, copies] if copies else said


# What mutmut 3.8.1 copies to `mutants/` beside what `[tool.mutmut]` names in its `source_paths`
# and `also_copy` (`mutmut/configuration.py`, `Config.also_copy`): the tests, and the files that
# say how the package is installed and run, and `test*.py` beside them. A test holds this to
# mutmut's own list.
MUTMUT_COPIES = (
    "tests",
    "test",
    "setup.cfg",
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "pdm.lock",
)
# Python's caches of compiled code, which an import writes into a folder of this name on either
# side: no copy is compared by them.
CACHES = "__pycache__"


def copied(root: Path, places: Iterable[str], left_out: set[str]) -> dict[str, Path]:
    """Each file under `root` at one of `places` (a file, or a folder and all it holds), by its
    path relative to `root`; Python's caches (`CACHES`) and the paths `left_out` apart. A link is
    followed, as mutmut's copy follows it (`shutil.copytree`, which copies what it points to)."""
    found = {}
    for place in places:
        start = root / place
        if start.is_file():
            found[start.relative_to(root).as_posix()] = start
            continue
        for folder, folders, names in os.walk(start, followlinks=True):
            folders[:] = sorted(name for name in folders if name != CACHES)
            for name in names:
                file = Path(folder) / name
                found[file.relative_to(root).as_posix()] = file
    return {name: file for name, file in found.items() if name not in left_out}


def copied_otherwise(files: Iterable[str], root: Path = ROOT) -> str | None:
    """Where mutmut's copy in `mutants/` of what it runs the tests on, beside the mutated
    `files`, is not this checkout's: each file of `[tool.mutmut]`'s `source_paths` and
    `also_copy` and of mutmut's own (`MUTMUT_COPIES`), compared byte for byte on both sides, one
    that differs, one not there and one there that the checkout does not hold each named (five of
    each at most). The mutated files and mutmut's records of them (`made_otherwise` reads those)
    and Python's caches apart. None where all is the checkout's. A checkout with no
    `pyproject.toml` names nothing, and mutmut's own copies alone are compared. What is installed
    is not compared: `uv.lock`, which is, says what `uv sync --locked` installs, and a virtual
    environment installed otherwise than its lock is not seen."""
    settings = root / "pyproject.toml"  # with none, mutmut's own copies alone
    held = tomllib.loads(settings.read_text(encoding="utf-8")) if settings.is_file() else {}
    config = held.get("tool", {}).get("mutmut", {})
    places = [*config.get("source_paths", []), *config.get("also_copy", []), *MUTMUT_COPIES]
    places += sorted(
        {path.name for base in (root, root / "mutants") for path in base.glob("test*.py")}
    )
    left_out = {name for path in files for name in (path, f"{path}.meta", f"{path}.spans")}
    here = copied(root, places, left_out)
    there = copied(root / "mutants", places, left_out)
    kinds = (
        (
            "files that differ",
            sorted(
                n
                for n in here.keys() & there.keys()
                if here[n].read_bytes() != there[n].read_bytes()
            ),
        ),
        ("not there", sorted(here.keys() - there.keys())),
        ("there, and not in this checkout", sorted(there.keys() - here.keys())),
    )
    said = []
    for kind, names in kinds:
        if names:
            more = f", and {len(names) - 5} more" if len(names) > 5 else ""
            said.append(f"{kind}: {', '.join(names[:5])}{more}")
    if not said:
        return None
    return (
        "`mutants/` holds a copy of the code and the tests mutmut ran that is not this "
        f"checkout's ({'; '.join(said)}): make `mutants/` afresh"
    )


# -- the code a record names -----------------------------------------------------------------------


def checkout(path: str) -> str | None:
    """A file of this checkout, by its path relative to the repository; None if there is none."""
    file = ROOT / path
    return file.read_text(encoding="utf-8") if file.is_file() else None


def module_file(module: str) -> str:
    """A module's file, relative to the repository: `mendari.core.spec` is
    `src/mendari/core/spec.py`."""
    return "src/" + module.replace(".", "/") + ".py"


def module_name(path: str) -> str:
    """A file's module: `src/mendari/core/spec.py` is `mendari.core.spec`."""
    return ".".join(Path(path).with_suffix("").parts[1:])


def at_level(body: Iterable[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements at one level of a module or a class, wherever they sit: those of a block
    at that level too (an `if`, a `try` and its handlers, a `with`, a loop, a `match`), whose
    definitions and names are as much the module's or the class's as those at its top. Not
    those of a function's or a class's own body, which is a level of its own."""
    for node in body:
        yield node
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        for name in ("body", "orelse", "finalbody"):
            inner = getattr(node, name, None)
            if isinstance(inner, list):
                yield from at_level(inner)
        for handler in getattr(node, "handlers", ()):
            yield from at_level(handler.body)
        for case in getattr(node, "cases", ()):
            yield from at_level(case.body)


def bound(target: ast.expr) -> Iterator[str]:
    """The names an assignment's target binds: a name, or each name an unpacking binds."""
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, ast.Tuple | ast.List):
        for element in target.elts:
            yield from bound(element)
    elif isinstance(target, ast.Starred):
        yield from bound(target.value)


Part = tuple[str, ast.AST | list[ast.AST]]


def parts_of(text: str, module: str) -> dict[str, Part]:
    """What a record may name in a module's source, each with its kind and its node (its nodes,
    for a name bound more than once), wherever it sits at its level (`at_level`): every
    function and method by the name a mutant's function has (`module.function`,
    `module.Class.method`: "function"), every class (`module.Class`: "class"), and every name
    bound at module level, by an assignment or an unpacking (`module.NAME`: "name")."""
    found: dict[str, Part] = {}

    def add(name: str, kind: str, node: ast.AST) -> None:
        held = found.get(name)
        if held is None:
            found[name] = (kind, node)
        else:
            nodes = held[1] if isinstance(held[1], list) else [held[1]]
            found[name] = (held[0], [*nodes, node])

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in at_level(body):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                add(f"{prefix}.{node.name}", "function", node)
            elif isinstance(node, ast.ClassDef):
                add(f"{prefix}.{node.name}", "class", node)
                walk(node.body, f"{prefix}.{node.name}")
            elif prefix == module and isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    for name in bound(target):
                        add(f"{prefix}.{name}", "name", node)

    walk(ast.parse(text).body, module)
    return found


def functions_of(files: Iterable[str], read: Reader = checkout) -> set[str]:
    """Every function and method the gate modules define, as a mutant's function names it."""
    found = set()
    for path in files:
        text = read(path)
        if text is None:
            raise OSError(f"{path} cannot be read")
        found |= {
            name
            for name, (kind, _) in parts_of(text, module_name(path)).items()
            if kind == "function"
        }
    return found


def _shape(node: Any) -> Any:
    """A node as plain data: its type and each field that says something. A field that is None
    or empty is left out, so that a Python version that adds one (`type_params`) reads the same
    code the same; positions are not fields, so code moved reads the same too."""
    if isinstance(node, ast.AST):
        fields = [
            [name, _shape(value)]
            for name, value in ast.iter_fields(node)
            if value is not None and value != []
        ]
        return [type(node).__name__, fields]
    if isinstance(node, list):
        return [_shape(item) for item in node]
    return repr(node)


def _without_docstrings(node: ast.AST) -> ast.AST:
    """A copy of `node` without the docstring of any function, class or module in it."""
    copied = copy.deepcopy(node)
    for inner in ast.walk(copied):
        body = getattr(inner, "body", None)
        if (
            isinstance(inner, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Module)
            and body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            inner.body = body[1:] or [ast.Pass()]
    return copied


def code_hash(names: Iterable[str], read: Reader = checkout) -> str | None:
    """A short hash of the code `names` name (`parts_of`), together, as `ast` reads it: its
    docstrings, comments, formatting and positions left out, so that only a change to what the
    code does changes it. None when one of them is not there."""
    digest = hashlib.sha256()
    sources: dict[str, dict[str, Part] | None] = {}
    for name in sorted(set(names)):
        found = None
        module = name
        while "." in module:
            module = module.rpartition(".")[0]
            if module not in sources:
                text = read(module_file(module))
                sources[module] = None if text is None else parts_of(text, module)
            parts = sources[module]
            if parts is not None:
                found = parts.get(name)
                break
        if found is None:
            return None
        node = found[1]
        nodes = node if isinstance(node, list) else [node]
        shapes = [_shape(_without_docstrings(item)) for item in nodes]
        shape = shapes[0] if len(shapes) == 1 else shapes  # a name bound once hashes as before
        digest.update(json.dumps([name, shape], separators=(",", ":")).encode())
    return digest.hexdigest()[:12]


@dataclass
class Graph:
    """What the gate code's parts name, as a reason may rest on it: for each function at a
    module's level, each class (its methods, validators, fields and bases with it), and each
    name bound at module level, the others its code names, by name, through an import of the
    other gate module, or as `module.NAME`. A method is its class's: what a method or a
    validator does is the class's, and a function that takes the class (its annotation names
    it) reaches all of it."""

    owner: dict[str, str] = field(default_factory=dict)  # a part's node: a method's class
    names: dict[str, set[str]] = field(default_factory=dict)  # a node, and the nodes it names

    def reached(self, start: str) -> set[str]:
        """Every node `start` names, and every node those name, and so on; `start` with them."""
        seen, todo = {start}, [start]
        while todo:
            for other in self.names.get(todo.pop(), ()):
                if other not in seen:
                    seen.add(other)
                    todo.append(other)
        return seen

    def related(self, one: str, other: str) -> bool:
        """Whether either of two parts reaches the other: the code a function names, directly
        or through what that names (a callee, a table, the class it takes), and the code that
        names it (a caller, its class's validators)."""
        a, b = self.owner.get(one), self.owner.get(other)
        if a is None or b is None:
            return False
        return b in self.reached(a) or a in self.reached(b)


def graph_of(files: Iterable[str], read: Reader = checkout) -> Graph:
    """The gate code's graph (`Graph`), from the modules `files` names."""
    modules = {module_name(path): read(path) or "" for path in files}
    parts = {module: parts_of(text, module) for module, text in modules.items()}
    every = {name for found in parts.values() for name in found}
    graph = Graph()
    for module, found in parts.items():
        for name in found:
            parent = name.rpartition(".")[0]
            in_class = parent != module and found.get(parent, ("",))[0] == "class"
            graph.owner[name] = parent if in_class else name
    for module, text in modules.items():
        local = {name.removeprefix(f"{module}."): name for name in parts[module]}
        aliases: dict[str, str] = {}  # a name bound to another gate module
        for node in ast.parse(text).body:
            if isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    imported = f"{node.module}.{alias.name}"
                    if imported in every:
                        local[alias.asname or alias.name] = imported
                    elif imported in parts:
                        aliases[alias.asname or alias.name] = imported
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in parts and alias.asname:
                        aliases[alias.asname] = alias.name
        for name, (_, held) in parts[module].items():
            node_of = graph.owner[name]
            named = graph.names.setdefault(node_of, set())
            for item in held if isinstance(held, list) else [held]:
                for inner in ast.walk(item):
                    target = None
                    if isinstance(inner, ast.Name):
                        target = local.get(inner.id)
                    elif isinstance(inner, ast.Attribute) and isinstance(inner.value, ast.Name):
                        other = aliases.get(inner.value.id)
                        target = f"{other}.{inner.attr}" if other else None
                    if target is not None and target in graph.owner:
                        named.add(graph.owner[target])
            named.discard(node_of)
    return graph


# -- the records -----------------------------------------------------------------------------------


@dataclass
class Recorded:
    """A mutant a reviewer agreed to record, why, the code that reason rests on beyond the
    mutant's own function (`rests_on`, and `through` a caller of it), and the hash of all of it
    when the reason was checked."""

    function: str
    before: str
    after: str
    reason: str
    occurrence: int = 1
    rests_on: list[str] = field(default_factory=list)
    through: list[str] = field(default_factory=list)
    hash: str = ""

    @property
    def key(self) -> Key:
        return (self.function, self.before, self.after, self.occurrence)

    def founding(self) -> list[str]:
        """The code a change must have made for the record to be new: its function, and what
        `rests_on` names. Never `through`'s, which is other code than the function's own."""
        return sorted({self.function, *self.rests_on})

    def names(self) -> list[str]:
        """The code its reason rests on, all of it hashed: `founding`'s, and `through`'s."""
        return sorted({*self.founding(), *self.through})

    def said(self) -> str:
        where = f" ({self.occurrence})" if self.occurrence > 1 else ""
        return f"{self.function}: {one_line(self.before)} -> {one_line(self.after)}{where}"


class Equivalent(Recorded):
    """A mutant that changes nothing a caller can observe: no test can kill it."""


class Hang(Recorded):
    """A mutant whose tests never end, alone, on a machine no slower: its reason names the loop
    it makes endless. Detected, as a kill is, but on its record, never on timing alone."""


@dataclass
class Unmutated:
    """A function of the gate code mutmut makes no mutant of, why, and its hash when the reason
    was checked."""

    function: str
    reason: str
    hash: str = ""

    def founding(self) -> list[str]:
        return [self.function]

    def names(self) -> list[str]:
        return self.founding()

    def said(self) -> str:
        return self.function


@dataclass
class Baseline:
    floor: float
    equivalent: list[Equivalent]
    unmutated: list[Unmutated] = field(default_factory=list)
    hangs: list[Hang] = field(default_factory=list)

    def records(self) -> list[tuple[str, Recorded]]:
        """Each record of a mutant, with what it records: `equivalent`, or `hanging`."""
        return [
            *(("equivalent", record) for record in self.equivalent),
            *(("hanging", record) for record in self.hangs),
        ]

    @classmethod
    def read(cls, path: Path) -> Baseline:
        return cls.parse(path.read_text(encoding="utf-8"), str(path))

    @classmethod
    def parse(cls, text: str, name: str = "the baseline") -> Baseline:
        held = json.loads(text)
        if held.get("format") != FORMAT:
            raise ValueError(f"{name} is not a {FORMAT} file")
        return cls(
            floor=float(held["floor"]),
            equivalent=[Equivalent(**entry) for entry in held["equivalent"]],
            unmutated=[Unmutated(**entry) for entry in held.get("unmutated", [])],
            hangs=[Hang(**entry) for entry in held.get("hangs", [])],
        )


def stale(baseline: Baseline, read: Reader = checkout) -> list[str]:
    """Each record whose code is not what it was when its reason was checked: its hash is not
    the code's now, or it names code that is not there. Each says the hash the code has now."""
    said = []
    records: list[tuple[str, Recorded | Unmutated]] = [
        *((f"recorded as {kind}", record) for kind, record in baseline.records()),
        *(("recorded as unmutated", record) for record in baseline.unmutated),
    ]
    for kind, record in records:
        now = code_hash(record.names(), read)
        if now is None:
            missing = [name for name in record.names() if code_hash([name], read) is None]
            said.append(
                f"{kind}, and it rests on code that is not there: {record.said()} "
                f"({', '.join(missing)})"
            )
        elif now != record.hash:
            said.append(
                f"{kind}, and the code its reason rests on changed since it was checked: "
                f"{record.said()} (rests on {', '.join(record.names())}): check the reason "
                f"against the code as it is, then record its hash, {now}"
            )
    return said


def unfounded(
    before: Baseline,
    now: Baseline,
    then: Reader,
    read: Reader = checkout,
    newly: Iterable[str] = (),
) -> list[str]:
    """Each record `now` holds that `before` did not, whose code is what it was where `before`
    was held (`then`, a reader of that tree): a record is new only for code that changed. A
    mutant of code as it was there was a mutant there too, and there a test killed it or a
    record held it (the check holds the branch a change merges into to that): a new record for
    it would stand for a test that got weaker, or for a record dropped. A function with no
    mutant there had a record there too. Not so for a function of a module mutated only since
    (`newly`, the files `newly_gated` gives): no mutant of it was made there, so its record is
    new however old the code. The record's own function says which it is, never what it rests on:
    a record of a module mutated there is held as any other, whatever new module it names.
    (mutmut's own version is the exception: another can make other mutants of the same code, as
    `uv.lock` holds it, and the caller leaves this out then.)"""
    said = []
    held = {(kind, record.key) for kind, record in before.records()}
    unmutated_then = {record.function for record in before.unmutated}
    added: list[tuple[str, Recorded | Unmutated]] = [
        *((kind, r) for kind, r in now.records() if (kind, r.key) not in held),
        *(("unmutated", r) for r in now.unmutated if r.function not in unmutated_then),
    ]
    new = tuple(f"{module_name(path)}." for path in newly)
    for kind, record in added:
        if record.function.startswith(new):
            continue
        if code_hash(record.founding(), then) == code_hash(record.founding(), read):
            said.append(
                f"recorded as {kind} since the merge base, and the code it rests on is as the "
                f"merge base holds it: {record.said()} (rests on {', '.join(record.founding())})"
            )
    return said


def unrelated(baseline: Baseline, graph: Graph) -> list[str]:
    """Each name a record rests on that is not code its function reaches or is reached by
    (`Graph.related`): a reason rests on the code it is about. A record may not name other code
    to look founded: the re-check added a record for a `_caps` mutant resting on
    `threshold_reason`, which only the change touched, and `unfounded` took it as new. A name
    that is not there is `stale`'s to say."""
    said = []
    for kind, record in baseline.records():
        far = [
            name
            for name in record.rests_on
            if name in graph.owner and not graph.related(record.function, name)
        ]
        if far:
            said.append(
                f"recorded as {kind}, and it rests on code its function neither reaches nor "
                f"is reached by: {record.said()} ({', '.join(far)})"
            )
    return said


def unreached(baseline: Baseline, files: Iterable[str], read: Reader = checkout) -> list[str]:
    """Each name a record rests on `through` a caller that no caller of its function reaches.
    The graph holds the gate code (`files`) and each module such a name is of, gated or not:
    what hands a value on (`decision._policed`) need not be mutated for a reason to rest on it.
    A name that is not there is `stale`'s to say."""
    records = [(kind, record) for kind, record in baseline.records() if record.through]
    named = {module_file(name.rpartition(".")[0]) for _, r in records for name in r.through}
    graph = graph_of(sorted({*files, *(path for path in named if read(path) is not None)}), read)
    said = []
    for kind, record in records:
        function = graph.owner.get(record.function)
        reached: set[str] = set()
        for node in graph.names:
            if function in (found := graph.reached(node)) and node != function:
                reached |= found
        far = [n for n in record.through if n in graph.owner and graph.owner[n] not in reached]
        if far:
            said.append(
                f"recorded as {kind}, and it rests, through a caller, on code no caller of its "
                f"function reaches: {record.said()} ({', '.join(far)})"
            )
    return said


def added_records(before: Baseline | None, now: Baseline) -> list[str]:
    """Each record `now` holds that `before` (the merge base's) did not, said whole for the
    reviewer of the change, who checks its reason against the code: its function, its
    mutation, its reason and what it rests on. Every record, where the merge base has none."""
    then = set() if before is None else {(kind, record.key) for kind, record in before.records()}
    unmutated_then = set() if before is None else {record.function for record in before.unmutated}
    said = []
    for kind, record in now.records():
        if (kind, record.key) not in then:
            rests = ", ".join(f"`{name}`" for name in record.rests_on) or "its function alone"
            if record.through:
                rests += ", and through a caller on "
                rests += ", ".join(f"`{name}`" for name in record.through)
            said.append(f"{kind}, `{record.said()}`: {record.reason} (rests on {rests})")
    for unmutated in now.unmutated:
        if unmutated.function not in unmutated_then:
            said.append(f"unmutated, `{unmutated.function}`: {unmutated.reason}")
    return said


def mutmut_versions(lock: str | None) -> frozenset[Version]:
    """The versions of mutmut a `uv.lock` holds (one, unless markers split it), as PEP 440
    reads them (`3.8.1.0` is `3.8.1`): the mutmut `uv sync --locked` installs, which makes the
    mutants, however pyproject.toml spells its pin (the third re-check's finding 2: one space
    in the pin's entry read as another mutmut). Empty where there is no lock, or it holds no
    mutmut. Raises ValueError for a lock that cannot be read, or a version that is none."""
    if lock is None:
        return frozenset()
    packages = tomllib.loads(lock).get("package", [])
    return frozenset(
        Version(str(package.get("version")))
        for package in packages
        if isinstance(package, dict) and canonicalize_name(str(package.get("name"))) == "mutmut"
    )


def _versions(versions: frozenset[Version]) -> str:
    return " and ".join(sorted(map(str, versions))) or "none"


def git(*arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def shown(commit: str, path: str) -> str | None:
    """A file as `commit` holds it, by its path relative to the repository; None if none."""
    found = subprocess.run(
        ["git", "show", f"{commit}:{path}"], cwd=ROOT, capture_output=True, text=True
    )
    return found.stdout if found.returncode == 0 else None


def gated(pyproject: str | None) -> set[str]:
    """The files `[tool.mutmut]` mutates (`only_mutate`), as the text of a `pyproject.toml`
    holds them: none where there is no such file or no such table."""
    if pyproject is None:
        return set()
    config = tomllib.loads(pyproject).get("tool", {}).get("mutmut", {})
    return set(config.get("only_mutate", []))


def newly_gated(commit: str) -> set[str]:
    """The files this checkout mutates that `commit` did not (`unfounded`'s `newly`). No mutant
    of their code was made there, so none was killed or recorded, and a record of one stands for
    no test that got weaker: it is new however old the code, as for code this change made."""
    return gated(checkout("pyproject.toml")) - gated(shown(commit, "pyproject.toml"))


def held_against(refs: Sequence[str], baseline: Baseline) -> tuple[list[str], list[str], list[str]]:
    """`baseline` against each of `refs` (`--base`), once for each merge base they give: the
    records it adds against any of them, each listed once (`added_records`); those that do not
    rest on code changed since each (`unfounded`); and each merge base against which they were
    not so held, because the mutmut `uv.lock` holds is another there (`mutmut_versions`), whose
    mutants are other ones, said with why. Raises what git, or reading a merge base's records
    or a lock, raises; ValueError where this checkout's `uv.lock` holds no mutmut."""
    merges: dict[str, list[str]] = {}
    for ref in refs:
        merges.setdefault(git("merge-base", ref, "HEAD").strip(), []).append(ref)
    here = mutmut_versions(checkout("uv.lock"))
    if not here:
        raise ValueError("uv.lock holds no mutmut, so no record can be held to a merge base's")
    befores = []
    for merge, named in merges.items():
        held = shown(merge, BASELINE_FILE)
        before = None if held is None else Baseline.parse(held, "the merge base's records")
        befores.append((merge, named, before))
    added: list[str] = []
    failures: list[str] = []
    uncompared: list[str] = []
    for merge, named, before in befores:
        added += [line for line in added_records(before, baseline) if line not in added]
        if before is None:
            continue
        where = f"against {', '.join(named)} (merge base {merge[:8]})"
        there = mutmut_versions(shown(merge, "uv.lock"))
        if there != here:
            uncompared.append(
                f"{where}: `uv.lock` holds mutmut {_versions(here)} here and {_versions(there)} "
                "there, and another mutmut makes other mutants, so no record added was held to "
                "the code it rests on (`unfounded`): each is listed above, whole, for its reviewer"
            )
            continue
        then = functools.partial(shown, merge)
        said = unfounded(before, baseline, then=then, newly=newly_gated(merge))
        failures += [f"{where}: {line}" if len(merges) > 1 else line for line in said]
    return added, failures, uncompared


# -- a mutant run again alone ---------------------------------------------------------------------

# A mutant's tests in a session of their own, as mutmut runs them: from the folder `mutants/`,
# with mutmut's own pytest arguments (`PytestRunner.run_tests`: `-x`, the tests fastest first), the
# mutated source first on the path and the source itself off it (`setup_source_paths`); every
# module imported, and the tests collected, under the code as it is (as mutmut's fork server
# warms up before it forks a mutant's run), and only then the mutant set. Its verdict is the
# report the session writes as it ends (`MENDARI_MUTANT_REPORT`, tests/support/
# mutant_sessions.py), never the process's exit: an exception in mutmut's runner exits 1, which
# reads as a kill.
SESSION = """
import sys
from mutmut.mutation.trampoline import set_mutant_under_test
from mutmut.runners.harness import PytestRunner
from mutmut.utils.file_utils import setup_source_paths

name, tests = sys.argv[1], sys.argv[2:]
setup_source_paths()
set_mutant_under_test("")
runner = PytestRunner()
runner.warm_up()
set_mutant_under_test(name)
runner.run_tests(mutant_name=name or None, tests=tests)
"""


@dataclass(frozen=True)
class Session:
    """A mutant's tests run alone: the report the session wrote (None where it wrote none), how
    long its process lived, and whether it was stopped at its limit."""

    report: Report | None
    seconds: float
    stopped: bool = False

    @property
    def code(self) -> int | None:
        """pytest's exit status, as the session reported it."""
        return None if self.report is None else self.report.exitstatus

    @property
    def passed(self) -> bool:
        """Whether its tests ran, and all passed, as its report confirms."""
        return not self.stopped and confirms(self.report, 0)


# A run of a mutant's tests alone: the mutant ("" for the code as it is), its tests, a limit.
Runner = Callable[[str, Sequence[str], float], Session]


def session(
    command: Sequence[str], report: Path, limit: float, mutant: str = "", cwd: Path = ROOT
) -> Session:
    """`command` run in a process group of its own, stopped (the whole group, what its tests
    started too) at `limit` seconds; what it says is the report its session wrote to `report`
    (`MENDARI_MUTANT_REPORT`) under `mutant`, None where it wrote none."""
    environment = {
        k: v
        for k, v in os.environ.items()
        if k not in {"MUTANT_UNDER_TEST", "MENDARI_TEST_DATABASE_URL", "MENDARI_TEST_POOLER_URL"}
    }
    environment.setdefault("PYTHONHASHSEED", "0")
    environment["MENDARI_MUTANT_REPORT"] = str(report)
    log = report.with_name("output.log")
    started = time.monotonic()
    with log.open("wb") as output:
        process = subprocess.Popen(
            list(command),
            cwd=cwd,
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            process.wait(timeout=limit)
            stopped = False
        except subprocess.TimeoutExpired:
            stopped = True
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)  # what its tests left running, or all of it
        process.wait()
    seconds = time.monotonic() - started
    if stopped:
        return Session(None, seconds, stopped=True)
    said = read_report(report, mutant)
    if said is None:
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
        print("check_mutants: a session wrote no report:", *tail, sep="\n  ", file=sys.stderr)
    return Session(said, seconds)


def run_alone(mutant: str, tests: Sequence[str], limit: float) -> Session:
    """`mutant`'s tests (`mutant` "" for the code as it is) in a session of their own
    (`SESSION`), stopped at `limit` seconds."""
    with tempfile.TemporaryDirectory(prefix="check-mutants-") as folder:
        report = Path(folder) / "report.json"
        command = [sys.executable, "-c", SESSION, mutant, *tests]
        return session(command, report, limit, mutant)


def tests_of(root: Path = ROOT) -> Callable[[str], list[str]]:
    """The tests a mutant runs, from mutmut's own record of which reach its function and what
    each took on the code as it is (`mutants/mutmut-stats.json`): fastest first, as mutmut
    orders them."""
    held = json.loads((root / "mutants" / "mutmut-stats.json").read_text(encoding="utf-8"))
    reaching, took = held["tests_by_mangled_function_name"], held["duration_by_test"]

    def of(name: str) -> list[str]:
        found = reaching.get(name.partition("__mutmut_")[0], [])
        return sorted(found, key=lambda test: (took.get(test, 0.0), test))

    return of


class Spent(Exception):
    """The budget for running again ran out before a mutant's run again ended."""


@dataclass
class Budget:
    """The time all the runs again of one check may take (`RERUN_BUDGET_S`), from when it is
    made, read on `clock`."""

    seconds: float
    clock: Callable[[], float] = time.monotonic
    until: float = field(init=False)

    def __post_init__(self) -> None:
        self.until = self.clock() + self.seconds

    def left(self) -> float:
        return self.until - self.clock()


def rerun(
    mutant: Mutant, tests: Sequence[str], run: Runner = run_alone, budget: Budget | None = None
) -> Mutant:
    """`mutant`, which mutmut stopped at its limits or whose verdict nothing confirmed, judged by
    its tests run again alone (`run`), each session by its own report (`Session`). First the
    same tests on the code as it is, which must pass: what they take sets the
    mutant's limit, `ALONE_TIMES` that and `ALONE_FLOOR_S` at least, measured on this machine as
    it is now. Then the mutant's: ended, their verdict is the mutant's. Stopped at that limit,
    the tests on the code as it is run once more: if they take at most `HANG_TOLERANCE` times
    what they took before, the machine was no slower, and the mutant hangs (a loop it made
    endless, held only by its record); if not, the machine slowed, and the mutant runs again
    with the limit they now give, `ATTEMPTS` times in all. Anything else gives no verdict, which
    fails. Each session's limit is cut to what `budget` has left: a run again the budget does not
    hold leaves the mutant as mutmut left it, saying so."""
    if not tests:
        return replace(mutant, code=None, alone="mutmut records no test that reaches it")
    ran: list[Session] = []

    def within(name: str, limit: float) -> Session:
        left = math.inf if budget is None else budget.left()
        if left <= 0:
            raise Spent("not run again in full" if ran else "not run again")
        done = run(name, tests, min(limit, left))
        ran.append(done)
        if done.stopped and left < limit:
            raise Spent("not run again in full")
        return done

    try:
        return _rerun(mutant, within)
    except Spent as spent:
        assert budget is not None
        return replace(
            mutant,
            alone=f"{spent}: the budget for running again, {budget.seconds:.0f} s, was spent",
        )


def _rerun(mutant: Mutant, run: Callable[[str, float], Session]) -> Mutant:
    """`rerun`'s sessions, each through `run` (a mutant, "" for the code as it is, and a
    limit)."""
    clean = run("", CLEAN_LIMIT_S)
    for _ in range(ATTEMPTS):
        if not clean.passed:
            if clean.stopped:
                ended = f"ran past {CLEAN_LIMIT_S:.0f} s"
            elif clean.report is None:
                ended = "wrote no report"
            else:
                ended = (
                    f"did not pass (pytest's exit {clean.report.exitstatus}, "
                    f"{clean.report.failed} failed)"
                )
            return replace(
                mutant,
                code=None,
                again=True,
                alone=f"run again alone, its tests on the code as it is {ended}: no verdict",
            )
        limit = max(ALONE_FLOOR_S, ALONE_TIMES * clean.seconds)
        done = run(mutant.name, limit)
        if not done.stopped:
            found = verdict_of(done.code, done.report)
            return replace(
                mutant,
                code=done.code,
                report=done.report,
                again=True,
                alone=(
                    f"run again alone: {'no report' if done.report is None else found} in "
                    f"{done.seconds:.1f} s (its tests on the code as it is: {clean.seconds:.1f} s)"
                ),
            )
        after = run("", CLEAN_LIMIT_S)
        if after.passed and after.seconds <= HANG_TOLERANCE * clean.seconds:
            return replace(
                mutant,
                again=True,
                hangs=True,
                alone=(
                    f"run again alone, stopped at {limit:.0f} s, {ALONE_TIMES} times what its "
                    f"tests take on the code as it is ({clean.seconds:.1f} s before, "
                    f"{after.seconds:.1f} s after)"
                ),
            )
        clean = after
    return replace(
        mutant,
        code=None,
        again=True,
        alone=f"run again alone {ATTEMPTS} times, each stopped as the machine slowed: no verdict",
    )


def run_again(
    mutants: Sequence[Mutant],
    tests: Callable[[str], Sequence[str]],
    run: Runner = run_alone,
    budget: Budget | None = None,
) -> list[Mutant]:
    """The mutants, each with no verdict yet run again alone (`rerun`): each mutmut stopped at its
    limits, and each whose verdict nothing confirmed (`confirms`), one after another, within one
    `budget`; none, where more than `MOST_RUN_AGAIN` were (`judge` fails on each, named)."""
    doubted = [m for m in mutants if m.verdict in ("timed out", "unconfirmed") and not m.again]
    if not doubted or len(doubted) > MOST_RUN_AGAIN:
        return list(mutants)
    print(
        f"check_mutants: running again, alone, the {len(doubted)} mutants mutmut stopped or "
        "whose verdict nothing confirmed",
        file=sys.stderr,
    )
    again = {mutant.name: rerun(mutant, tests(mutant.name), run, budget) for mutant in doubted}
    return [again.get(mutant.name, mutant) for mutant in mutants]


def unconfirmed(mutant: Mutant) -> str:
    """Why a mutant's verdict is not confirmed, as its summary says it."""
    if mutant.code in NO_TESTS:
        return f"mutmut's own record lists {mutant.tests} tests that reach its function"
    code = f"exit {mutant.code}"
    report = mutant.report
    if report is None:
        return f"{code}, and no report of its session from this run of mutmut"
    return (
        f"{code}, and its session's report says exit {report.exitstatus}, {report.failed} "
        f"failed of {report.collected}"
    )


# -- the verdict -----------------------------------------------------------------------------------


@dataclass
class Verdict:
    mutants: int = 0
    killed: int = 0
    equivalent: int = 0
    functions: int = 0  # the gate code's functions that have a mutant
    survivors: list[str] = field(default_factory=list)  # fail: not recorded as equivalent
    not_equivalent: list[str] = field(default_factory=list)  # fail: recorded, and killed
    unmatched: list[str] = field(default_factory=list)  # fail: a record no mutant matches
    hung: list[str] = field(default_factory=list)  # detected: hangs alone too, and recorded
    hanging: list[str] = field(default_factory=list)  # fail: hangs, and no record names it
    not_hanging: list[str] = field(default_factory=list)  # fail: recorded as hanging, and ends
    hangs_unmatched: list[str] = field(default_factory=list)  # fail: a hang no mutant matches
    unsure: list[str] = field(default_factory=list)  # fail: a crash, an unknown code, not run
    rerun: list[str] = field(default_factory=list)  # said: each mutant mutmut stopped, run again
    stopped: list[str] = field(default_factory=list)  # fail: mutmut stopped it, not run again
    unconfirmed: list[str] = field(default_factory=list)  # fail: unconfirmed, not run again
    unexplained: list[str] = field(default_factory=list)  # fail: a record with no reason, said
    unmutated: list[str] = field(default_factory=list)  # said: a function with no mutant, recorded
    unrecorded: list[str] = field(default_factory=list)  # fail: no mutant, and no record
    mutated: list[str] = field(default_factory=list)  # fail: recorded as unmutated, and mutated
    undefined: list[str] = field(default_factory=list)  # fail: recorded, and no such function

    @property
    def score(self) -> float:
        considered = self.mutants - self.equivalent
        return 100.0 * self.killed / considered if considered else 100.0

    def failures(self, floor: float) -> list[str]:
        said = [f"survives: {line}" for line in self.survivors]
        said += [
            f"recorded as equivalent, and a test kills it: {line}" for line in self.not_equivalent
        ]
        said += [f"recorded as equivalent, and no mutant is: {line}" for line in self.unmatched]
        said += [
            f"hangs, and no record names it: {line}: record it under `hangs`, with the loop it "
            "makes endless, or make its tests end"
            for line in self.hanging
        ]
        said += [f"recorded as hanging, and its tests end: {line}" for line in self.not_hanging]
        said += [f"recorded as hanging, and no mutant is: {line}" for line in self.hangs_unmatched]
        said += [f"no verdict that holds on any machine: {line}" for line in self.unsure]
        doubted = len(self.stopped) + len(self.unconfirmed)
        if doubted > MOST_RUN_AGAIN:
            said.append(
                f"{doubted} mutants to run again alone, more than {MOST_RUN_AGAIN}, and none was "
                f"run again: {len(self.stopped)} mutmut stopped at its limits (its limits or the "
                f"machine were wrong), {len(self.unconfirmed)} whose verdict no report of this run "
                "of mutmut confirms (`mutants/` holds another run's): run mutmut again, on a fresh "
                "`mutants/` and a quieter machine"
            )
        said += [
            f"mutmut stopped its tests at its limits, and they were not run again alone: {line}"
            for line in self.stopped
        ]
        said += [
            f"mutmut's verdict is not confirmed, and it was not run again alone: {line}"
            for line in self.unconfirmed
        ]
        said += self.unexplained
        said += [
            f"no mutant, and not recorded as unmutated: {line}: move what it does where mutmut "
            "mutates it (a decorated function hands its work to a function of the module), or "
            "record it, with why"
            for line in self.unrecorded
        ]
        said += [f"recorded as unmutated, and mutmut mutates it: {line}" for line in self.mutated]
        said += [
            f"recorded as unmutated, and the gate code defines no such function: {line}"
            for line in self.undefined
        ]
        if self.score < floor:
            said.append(f"the score, {self.score:.2f}%, is under its floor {floor:.2f}%")
        return said


def judge(mutants: Sequence[Mutant], baseline: Baseline, functions: Iterable[str] = ()) -> Verdict:
    """mutmut's verdicts held to the records; `functions` are the gate code's functions, each
    of which has a mutant or is recorded as unmutated."""
    records = {entry.key: entry for entry in baseline.equivalent}
    hangs = {entry.key for entry in baseline.hangs}
    matched: Counter[Key] = Counter()
    hangs_matched: Counter[Key] = Counter()
    verdict = Verdict(mutants=len(mutants))
    for mutant in mutants:
        record = records.get(mutant.key)
        if record is not None:
            matched[mutant.key] += 1
        found = mutant.verdict
        how = f"{found}; {mutant.alone}" if mutant.alone else found
        if mutant.alone:
            verdict.rerun.append(f"{mutant.said()}: {mutant.alone}")
        if mutant.key in hangs:
            hangs_matched[mutant.key] += 1
            if found in ENDED:  # its tests ran to a verdict; any other fails as what it is
                verdict.not_hanging.append(f"{mutant.said()} ({how})")
        if found == "hangs":
            if mutant.key in hangs:
                verdict.killed += 1
                verdict.hung.append(mutant.said())
            else:
                verdict.hanging.append(f"{mutant.said()} ({mutant.alone})")
        elif found == "killed":
            verdict.killed += 1
            if record is not None:
                verdict.not_equivalent.append(
                    f"{mutant.said()} ({how})" if mutant.alone else mutant.said()
                )
        elif found in ("survived", "no tests"):
            if record is not None:
                verdict.equivalent += 1
            else:
                verdict.survivors.append(f"{mutant.said()} ({how})")
        elif found == "timed out":
            verdict.stopped.append(
                f"{mutant.said()} ({mutant.alone})" if mutant.alone else mutant.said()
            )
        elif found == "unconfirmed" and not mutant.again:
            why = unconfirmed(mutant) + (f"; {mutant.alone}" if mutant.alone else "")
            verdict.unconfirmed.append(f"{mutant.said()} ({why})")
        else:
            verdict.unsure.append(f"{mutant.said()} ({how})")
    for entry in baseline.equivalent:
        if not matched[entry.key]:
            verdict.unmatched.append(entry.said())
    for hang in baseline.hangs:
        if not hangs_matched[hang.key]:
            verdict.hangs_unmatched.append(hang.said())
    defined = set(functions)
    with_mutants = {mutant.function for mutant in mutants}
    recorded = {entry.function for entry in baseline.unmutated}
    verdict.functions = len(defined & with_mutants)
    verdict.unmutated = sorted((defined & recorded) - with_mutants)
    verdict.unrecorded = sorted(defined - with_mutants - recorded)
    verdict.mutated = sorted(recorded & with_mutants)
    verdict.undefined = sorted(recorded - defined)
    reasons: list[tuple[str, Recorded | Unmutated]] = [
        *baseline.records(),
        *(("unmutated", held) for held in baseline.unmutated),
    ]
    for kind, held in reasons:
        if len(held.reason.strip()) < 20:
            verdict.unexplained.append(f"recorded as {kind} with no reason: {held.said()}")
    return verdict


def summary(
    verdict: Verdict,
    baseline: Baseline,
    failures: Sequence[str],
    added: Sequence[str] | None = None,
    uncompared: Sequence[str] = (),
) -> str:
    """The report, as Markdown: the score, what failed, and with `--base` each record added
    since a merge base, for its reviewer, and each merge base against which the records added
    were not held to their code (`uncompared`: another mutmut there), with why."""
    targets = ", ".join(f"`{path.removeprefix('src/mendari/')}`" for path in mutated_files())
    out = [
        "## Mutation score of the gate code",
        "",
        f"**{verdict.score:.2f}%** (floor {baseline.floor:.2f}%): {verdict.killed} of the "
        f"{verdict.mutants - verdict.equivalent} mutants of {targets} "
        f"not recorded as equivalent are killed; {verdict.equivalent} are recorded as "
        f"equivalent, of {verdict.mutants} in all.",
        "",
        f"The score covers the {verdict.functions} functions of the gate code that mutmut "
        f"mutates. {len(verdict.unmutated)} have no mutant, each recorded with why (a decorated "
        "function that only hands its work on, or one no operator of mutmut's changes); the code "
        "at module and class level is held by `tests/test_gate_constants.py`, outside the score. "
        "mutmut, as the job runs it (`scripts/run_mutmut.py`), mutates the arguments of `len` "
        "and `isinstance` too, and an f-string's words, which `mutmut run` alone leaves out.",
        "",
    ]
    if verdict.rerun:
        out += [
            f"{len(verdict.rerun)} mutants mutmut stopped at its limits, or whose verdict nothing "
            "confirmed, were to be run again alone: each that ran again to its end is judged by "
            "that run, and each that did not fails, named with why. Of those that hang there too, "
            f"{len(verdict.hung)} are recorded with the loop each makes endless (`hangs`), and "
            f"detected as a kill is, and {len(verdict.hanging)} are not, and fail:",
            "",
        ]
        out += [f"- {line}" for line in verdict.rerun] + [""]
    if failures:
        out += ["### Failed", ""] + [f"- {line}" for line in failures] + [""]
    if added is not None:
        out += ["### Records added since the merge base", ""]
        if added:
            out += [
                "Each for the reviewer to check against the code: a record stands for a mutant "
                "no test can kill.",
                "",
            ]
            out += [f"- {line}" for line in added] + [""]
        else:
            out += ["None.", ""]
        if uncompared:
            out += ["Not held to the code they rest on:", ""]
            out += [f"- {line}" for line in uncompared] + [""]
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--summary", type=Path, help="also write the report here, as Markdown")
    parser.add_argument(
        "--budget",
        type=float,
        default=RERUN_BUDGET_S,
        metavar="SECONDS",
        help="the time the mutants mutmut stopped may take to run again alone, in all",
    )
    parser.add_argument(
        "--base",
        action="append",
        default=[],
        help="a ref a change is measured against: each record it adds is listed, and must rest "
        "on code it changed; given more than once (a pull request's base, and main), against each",
    )
    args = parser.parse_args(argv)
    budget = Budget(max(0.0, args.budget))  # from the check's start: its reading counts too
    try:
        baseline = Baseline.read(args.baseline)
        files = mutated_files()
        mutants = read_mutants(files)
        otherwise = made_otherwise(files)
        functions = functions_of(files)
        graph = graph_of(files)
        tests = tests_of()
        mutants = [replace(mutant, tests=len(tests(mutant.name))) for mutant in mutants]
        mutants = run_again(mutants, tests, budget=budget)
    except (OSError, ValueError, KeyError, TypeError, SyntaxError, RuntimeError) as error:
        print(f"check_mutants: {error}", file=sys.stderr)
        return 2
    verdict = judge(mutants, baseline, functions)
    failures = otherwise + verdict.failures(baseline.floor) + stale(baseline)
    failures += unrelated(baseline, graph) + unreached(baseline, files)
    if read_run() is None:
        failures.insert(
            0,
            f"mutmut's run left no name of itself (`mutants/{REPORTS}/{REPORTS_RUN}`), so no "
            "session's report can be tied to it: run mutmut again, on a fresh `mutants/`",
        )
    added: list[str] | None = None
    uncompared: list[str] = []
    if args.base:
        try:
            added, unfounded_here, uncompared = held_against(args.base, baseline)
        except (subprocess.CalledProcessError, ValueError, KeyError, TypeError) as error:
            print(
                f"check_mutants: no records can be read at {', '.join(args.base)}: {error}",
                file=sys.stderr,
            )
            return 2
        failures += unfounded_here
    text = summary(verdict, baseline, failures, added, uncompared)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as out:
            out.write(text)
    print(text)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
