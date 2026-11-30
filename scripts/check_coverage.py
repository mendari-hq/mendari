# SPDX-License-Identifier: Apache-2.0
"""Branch coverage, held to floors that only rise, and the lines a change touched.

    uv run coverage combine && uv run coverage json      # the run's data, as one report
    uv run python scripts/check_coverage.py [--report var/coverage/coverage.json]
        [--base origin/main] [--pull-request] [--summary FILE] [--update] [--history N]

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
  write fails, and says what to raise it to, so that a floor never sits far under what the
  suite runs; nearer than that it is only said. On a pull request (`--pull-request`) it is a
  notice and does not fail: main's protection is not strict, so two pull requests measured
  apart, each within `slack`, can together put main over it, and no later pull request is to
  fail for that. A push to main fails, and the floors are raised by a change of their own.
  Raising `slack` or `margin` would switch that off without lowering a floor, so each is held
  to the merge base as a floor is.
- **Every file is measured.** A file of the package the report does not hold fails: a folder
  without `__init__.py` is not walked, and its code would be measured by nothing.
- **The gate code is complete.** Every statement and branch of the files `changed.complete`
  names (`core/policy.py`, `core/spec.py`) runs, and coverage excludes none of their lines.
- **The lines a change touched.** The statements and branches in `src/` that a change adds or
  modifies, against its merge base with `--base`: their share run must reach
  `changed.threshold`, and in the files `changed.complete` names, every one of them must run.
  A change to any line of a statement changes the statement (coverage.py counts it, and the
  branches out of it, by its first line). A file the change touched that the report does not
  hold fails. What coverage does not measure of them is named and not counted: a statement it
  excludes (`# pragma: no cover`, `exclude_also`), whichever of its lines changed, and one
  marked `# pragma: no branch`, whose branches it does not measure; in the gate code each
  fails. Lines a move brought are not counted: a run of lines removed in one place and added
  in another, unchanged but for their indentation (`moved`, as `git diff --color-moved` finds
  a moved block), so that splitting a file is not new code. The threshold is set from evidence
  that `--history N` reproduces: what the
  suite runs of the statements and branches each of main's last N changes left standing (`git
  blame`, each line of a statement counted with it). On 2026-11-30, of the last 60 (the newest
  this change's own move of the validators): the median ran 95.74%, a tenth under 86.34%; 11
  under 90% (most of them feature work of October and early November), 2 under 85%, and each
  of the last 15 at 95.26% or more. 90% holds a change to what the suite does now and fails one
  that leaves a tenth of its code unrun, as those 11 did; 85% would have failed 2.

`--update` writes the floors from this report: each figure less its margin, rounded down, and
never under the floor already there. A floor only rises: `tests/test_coverage_floors.py` fails
one lower than the merge base held (with the branch the change merges into), unless the file
names it under `lowered` with the reason a reviewer accepted (as a writer's pin records a
compatible change); `--update` clears `lowered`, whose work is done once the change is merged,
and until then a reason the merge base already held excuses no further lowering. Run it on the
JSON report the job `coverage` keeps as its artifact, so that floors are CI's figures.
`--summary` writes the report as Markdown (CI gives it the job's summary).

Exit status: 0 when every figure holds, 1 when one does not, 2 when the report or the baseline
cannot be read.
"""

from __future__ import annotations

import argparse
import functools
import json
import math
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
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
_HUNK = re.compile(r"^@@ -\d+(?:,(?P<old>\d+))? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")
# The fewest letters and digits a run of lines holds to count as moved, as `git diff
# --color-moved` counts them: fewer (a `return None`, a closing bracket) is no move.
MOVED_CHARACTERS = 20
# How a file of the checkout is read, by its path relative to the repository; None if none.
Reader = Callable[[str], str | None]


def checkout(path: str) -> str | None:
    file = ROOT / path
    return file.read_text(encoding="utf-8") if file.is_file() else None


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
    """The report's files that belong to the package, by path relative to the repository."""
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
            found[path.as_posix()] = file
    return found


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


def unmeasured(files: Mapping[str, Mapping[str, Any]], root: Path = ROOT) -> list[str]:
    """Each Python file of the package in the checkout that the report does not hold: coverage
    walks a package's folders for files no process imported, but not a folder without
    `__init__.py`, whose code nothing would then measure."""
    on_disk = sorted(path.relative_to(root).as_posix() for path in (root / PACKAGE).rglob("*.py"))
    return [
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


# -- the lines a change touched --------------------------------------------------------------------


@dataclass
class Hunk:
    """What one hunk of a `git diff --unified=0` takes out and puts in: the lines it removes, and
    the lines it adds with their numbers in the file after the change."""

    path: str | None  # the file after the change; None for a file the change deletes
    removed: list[str] = field(default_factory=list)
    added: list[tuple[int, str]] = field(default_factory=list)


def hunks_of(diff: str) -> list[Hunk]:
    """The hunks of a `git diff --unified=0`, in order. A hunk is read by the counts its header
    gives (with no context, its removed lines and then its added ones), so that a line of code
    that begins `++ ` or `-- ` is never taken for a file's header."""
    found: list[Hunk] = []
    path: str | None = None
    current = Hunk(None)
    removing = adding = number = 0
    for line in diff.splitlines():
        if line.startswith("\\"):  # "\ No newline at end of file"
            continue
        if removing and line.startswith("-"):
            current.removed.append(line[1:])
            removing -= 1
        elif adding and line.startswith("+") and not removing:
            current.added.append((number, line[1:]))
            number += 1
            adding -= 1
        elif removing or adding:
            raise ValueError(f"a hunk git did not write: {line!r}")
        elif line.startswith("+++ "):
            name = line[4:]
            path = None if name == "/dev/null" else name.removeprefix("b/")
        elif line.startswith("@@"):
            hunk = _HUNK.match(line)
            if hunk is None:
                raise ValueError(f"a hunk header git did not write: {line!r}")
            removing = 1 if hunk["old"] is None else int(hunk["old"])
            adding = 1 if hunk["count"] is None else int(hunk["count"])
            number = int(hunk["start"])
            current = Hunk(path)
            found.append(current)
    return found


def moved(hunks: Sequence[Hunk]) -> set[tuple[str, int]]:
    """The added lines a move brought, by file and line: a run of consecutive lines one hunk
    adds that equals, but for indentation and trailing space, a run of consecutive lines another
    hunk removes, in any file of the change, and holds `MOVED_CHARACTERS` letters and digits or
    more (as `git diff --color-moved` finds a moved block). A line re-indented in place is not a
    move (the same hunk), and a removed line accounts for one added line at most: code moved and
    also copied is new in one of its places. Longest runs first."""
    removed = [[line.strip() for line in hunk.removed] for hunk in hunks]
    where: dict[str, set[int]] = {}
    for index, lines in enumerate(removed):
        for line in lines:
            if any(character.isalnum() for character in line):
                where.setdefault(line, set()).add(index)
    candidates = []
    for index, hunk in enumerate(hunks):
        added = [line.strip() for _, line in hunk.added]
        sources = set().union(*(where.get(line, set()) for line in added)) - {index}
        for source in sorted(sources):
            matcher = SequenceMatcher(None, removed[source], added, autojunk=False)
            for block in matcher.get_matching_blocks():
                text = added[block.b : block.b + block.size]
                if sum(c.isalnum() for line in text for c in line) >= MOVED_CHARACTERS:
                    candidates.append((block.size, index, block.b, source, block.a))
    used_added: set[tuple[int, int]] = set()
    used_removed: set[tuple[int, int]] = set()
    found: set[tuple[str, int]] = set()
    for size, index, at, source, start in sorted(candidates, key=lambda c: (-c[0], c[1:])):
        into = {(index, at + k) for k in range(size)}
        out = {(source, start + k) for k in range(size)}
        if into & used_added or out & used_removed:
            continue
        used_added |= into
        used_removed |= out
        path = hunks[index].path
        if path is not None:
            found |= {(path, hunks[index].added[at + k][0]) for k in range(size)}
    return found


def changed_lines(diff: str) -> dict[str, set[int]]:
    """The lines each file has after a change that the change added or modified, from a
    `git diff --unified=0` of it; a line a move brought is not one (`moved`)."""
    hunks = hunks_of(diff)
    brought = moved(hunks)
    found: dict[str, set[int]] = {}
    for hunk in hunks:
        if hunk.path is None:
            continue
        lines = {number for number, _ in hunk.added if (hunk.path, number) not in brought}
        found.setdefault(hunk.path, set()).update(lines)
    return {name: lines for name, lines in found.items() if lines}


def git_diff(base: str) -> str:
    """The change from the merge base of `base` and HEAD to HEAD, in the package's Python files,
    with moved files followed (a file moved and not changed adds no line)."""
    merge_base = subprocess.run(
        ["git", "merge-base", base, "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    return subprocess.run(
        ["git", "diff", "--unified=0", "--no-color", "--no-ext-diff", "-M", merge_base, "HEAD",
         "--", f"{PACKAGE}/*.py", f"{PACKAGE}/**/*.py"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip


def statements_of(source: str, lines: Iterable[int]) -> set[int]:
    """The statements `lines` are in, each by its first line: coverage.py counts a statement,
    and the branches out of it, by its first line, and a change to any line of a statement (the
    third of a call written on five) changes it."""
    return set(_parsed(source).first_lines(lines))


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


# -- the evidence for the threshold ----------------------------------------------------------------

_BLAME = re.compile(r"^(?P<commit>[0-9a-f]{40}) \d+ (?P<line>\d+)")


def blamed(porcelain: str) -> dict[str, set[int]]:
    """The lines of one file each commit last changed, from `git blame --line-porcelain`: each
    line's entry opens with the commit, its line in that commit and its line now."""
    found: dict[str, set[int]] = {}
    for row in porcelain.splitlines():
        head = _BLAME.match(row)
        if head:
            found.setdefault(head["commit"], set()).add(int(head["line"]))
    return found


def history(files: Mapping[str, Mapping[str, Any]], count: int) -> list[tuple[str, Figure]]:
    """What `changed.threshold` is set from: the last `count` changes on HEAD's first-parent
    line (on main, each pull request merged) that left statements or branches of the package
    standing (`git blame`), each with what of those ran, by the report of HEAD's tree. Newest
    first; a change none of whose lines stand (one to the tests or the notes) is passed over."""

    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout

    lines_of: dict[str, dict[str, set[int]]] = {}
    for path in files:
        porcelain = git("blame", "--line-porcelain", "--first-parent", "HEAD", "--", path)
        for commit, lines in blamed(porcelain).items():
            lines_of.setdefault(commit, {})[path] = lines
    found: list[tuple[str, Figure]] = []
    for change in git("log", "--first-parent", "--format=%H%x09%s", "HEAD").splitlines():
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
) -> str:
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
    out += ["", "### The lines this change touched", ""]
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
    out += ["", "<details><summary>Each module</summary>", ""]
    out += ["| Module | Lines | Branches |", "|---|---:|---:|"]
    for path, figure in each.items():
        out.append(
            f"| `{path}` | {_pc(figure.percent('lines'))} | {_pc(figure.percent('branches'))} |"
        )
    out += ["", "</details>", ""]
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--report", type=Path, default=REPORT, help="coverage.py's JSON report")
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--base", help="the ref a change is measured against (its merge base)")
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
        print(history_summary(history(files, args.history), baseline.threshold))
        return 0
    figures = parts(files)
    if args.update:
        updated(figures, baseline).write(args.baseline)
        print(f"wrote {args.baseline}")
        return 0
    verdict = judge(figures, baseline)
    try:
        found = touched(files, changed_lines(git_diff(args.base))) if args.base else None
    except subprocess.CalledProcessError as error:
        print(
            f"check_coverage: no change can be read against {args.base}: {error.stderr}",
            file=sys.stderr,
        )
        return 2
    failures = [
        *unmeasured(files),
        *incomplete(files, baseline.complete),
        *judge_touched(found or [], baseline),
    ]
    text = summary(figures, modules(files), baseline, verdict, found, failures, args.pull_request)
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
