# SPDX-License-Identifier: Apache-2.0
"""Branch coverage, held to floors that only rise, and the lines a change touched.

    uv run coverage combine && uv run coverage json      # the run's data, as one report
    uv run python scripts/check_coverage.py [--report var/coverage/coverage.json]
        [--base origin/main] [--summary FILE] [--update] [--history N]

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
  figure under its floor fails. A figure more than `slack` above its floor fails too, and says
  what to raise the floor to, so that a floor never sits far under what the suite runs; nearer
  than that it is only said. A part with no floor fails, and so does a floor of a part that is
  gone. Each module's figure is in the report and nowhere else: splitting a module moves no
  floor. The suite runs the same lines from one run to the next, on a developer's macOS as on
  CI's Linux, whole or in parts (2026-11-29: whole on a Mac, whole on CI, and in CI's three
  parts, not one line or branch apart), so `margin`, the room a floor leaves under what was
  measured, is for a change that rightly lowers a figure a little (a well-tested feature
  removed), not for chance.
- **The lines a change touched.** The statements and branches in `src/` that a change adds or
  modifies, against its merge base with `--base`: their share run must reach
  `changed.threshold`, and in the files `changed.complete` names (the gate code), every one of
  them must run. Each line left out is named. The threshold is set from evidence that
  `--history N` reproduces: what the suite runs of the statements and branches each of main's
  last N changes left standing (`git blame`). On 2026-11-29, of the last 60: the median ran
  95.62%, a fifth under 89.51%, a tenth under 85.81%; 12 under 90% (one in five, most of them
  feature work of October and early November), 2 under 85%, and each of the last 14 at 94.97%
  or more. 90% holds a change to what the suite does now and fails one that leaves a tenth of
  its code unrun, as those 12 did; 85% would have failed 2.

`--update` writes the floors from this report: each figure less `margin`, rounded down, and
never under the floor already there. A floor only rises: `tests/test_coverage_floors.py` fails
one lower than the merge base with main held, unless the file names it under `lowered` with
the reason a reviewer accepted (as a writer's pin records a compatible change); `--update`
clears `lowered`, whose work is done once the change is merged, and until then a reason the
merge base already held excuses no further lowering. Run it on the JSON report the
job `coverage` keeps as its artifact, so that floors are CI's figures. `--summary` writes the
report as Markdown (CI gives it the job's summary).

Exit status: 0 when every figure holds, 1 when one does not, 2 when the report or the baseline
cannot be read.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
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
    "`--update` writes the floors from CI's report; `changed` holds the lines a change touches."
)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")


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

    def percent(self, kind: str) -> float | None:
        """The share run (`lines`) or taken (`branches`), in percent; None for code with none."""
        whole, part = (
            (self.statements, self.run) if kind == "lines" else (self.branches, self.taken)
        )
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


# -- the floors ------------------------------------------------------------------------------------


@dataclass
class Baseline:
    floors: dict[str, dict[str, float]]
    margin: float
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
        changed = held["changed"]
        return cls(
            floors={part: dict(floor) for part, floor in held["floors"].items()},
            margin=float(held["margin"]),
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
            "margin": self.margin,
            "slack": self.slack,
            "changed": {"threshold": self.threshold, "complete": self.complete},
            "lowered": self.lowered,
        }
        text = json.dumps(head, indent=2)[:-2]
        path.write_text(text + ',\n  "floors": {\n' + ",\n".join(lines) + "\n  }\n}\n", "utf-8")


def floor_of(value: float, margin: float) -> float:
    """A figure less the margin, rounded down to a hundredth, and never under 0."""
    return max(0.0, math.floor((value - margin) * 100 + 1e-9) / 100)


@dataclass
class Verdict:
    """The figures against their floors. Each line names the part, the figure and the floor."""

    below: list[str] = field(default_factory=list)  # under the floor: fails
    above: list[str] = field(default_factory=list)  # more than `slack` over it: fails
    raisable: list[str] = field(default_factory=list)  # over it, within `slack`: said
    new: list[str] = field(default_factory=list)  # a part with no floor: fails
    gone: list[str] = field(default_factory=list)  # a floor of a part that is gone: fails

    @property
    def failed(self) -> bool:
        return bool(self.below or self.above or self.new or self.gone)


def judge(figures: Mapping[str, Figure], baseline: Baseline) -> Verdict:
    verdict = Verdict()
    for part in sorted(figures, key=lambda name: (name != TOTAL, name)):
        floors = baseline.floors.get(part)
        if floors is None:
            verdict.new.append(f"{part}: no floor (`--update` writes one)")
            continue
        for kind in KINDS:
            value = figures[part].percent(kind)
            if value is None or kind not in floors:
                continue
            floor = floors[kind]
            if value < floor:
                verdict.below.append(f"{part} {kind}: {value:.2f}% under its floor {floor:.2f}%")
            elif value - floor > baseline.slack:
                raised = floor_of(value, baseline.margin)
                verdict.above.append(
                    f"{part} {kind}: {value:.2f}%, more than {baseline.slack:g} points over its "
                    f"floor {floor:.2f}%: raise the floor to {raised:.2f} (`--update --report` "
                    "on this job's coverage.json)"
                )
            elif floor_of(value, baseline.margin) > floor:
                verdict.raisable.append(
                    f"{part} {kind}: {value:.2f}%, its floor {floor:.2f}% could be "
                    f"{floor_of(value, baseline.margin):.2f}"
                )
    verdict.gone = [
        f"{part}: a floor, and no such part" for part in sorted(set(baseline.floors) - set(figures))
    ]
    return verdict


def updated(figures: Mapping[str, Figure], baseline: Baseline) -> Baseline:
    """The floors this report gives: each figure less the margin, never under the floor there,
    for the parts there are (a part gone loses its floor)."""
    floors: dict[str, dict[str, float]] = {}
    for part, figure in figures.items():
        held = baseline.floors.get(part, {})
        floors[part] = {}
        for kind in KINDS:
            value = figure.percent(kind)
            if value is not None:
                floors[part][kind] = max(held.get(kind, 0.0), floor_of(value, baseline.margin))
    return Baseline(floors, baseline.margin, baseline.slack, baseline.threshold, baseline.complete)


def fallen(before: Baseline, now: Baseline, parts_now: set[str]) -> list[str]:
    """What `now` lowered of what `before` held, with no reason given: a floor (unless `lowered`
    names it, with a reason of a sentence that `before` did not hold: a reason left there by an
    earlier change excuses only that change), the threshold for the lines a change touches, a
    file that must be complete (unless it is gone). A part no longer in the package takes its
    floors with it."""
    said = []
    for part, floors in before.floors.items():
        if part not in parts_now:
            continue
        for kind, floor in floors.items():
            held = now.floors.get(part, {}).get(kind)
            if held is not None and held >= floor:
                continue
            key = f"{part} {kind}"
            reason = now.lowered.get(key, "").strip()
            if len(reason) < 20:
                said.append(f"{key}: {floor} -> {held}, and `lowered` gives no reason")
            elif reason == before.lowered.get(key, "").strip():
                said.append(
                    f"{key}: {floor} -> {held}, and the reason `lowered` gives is an earlier "
                    "change's, which the merge base held already"
                )
    if now.threshold < before.threshold:
        said.append(f"changed.threshold: {before.threshold} -> {now.threshold}")
    for path in before.complete:
        if path not in now.complete and (ROOT / path).is_file():
            said.append(f"changed.complete: {path} is no longer held complete")
    return said


# -- the lines a change touched --------------------------------------------------------------------


def changed_lines(diff: str) -> dict[str, set[int]]:
    """The lines each file has after a change that the change added or modified, from a
    `git diff --unified=0` of it."""
    found: dict[str, set[int]] = {}
    current: set[int] | None = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            name = line[4:]
            current = (
                None if name == "/dev/null" else found.setdefault(name.removeprefix("b/"), set())
            )
        elif line.startswith("@@") and current is not None:
            hunk = _HUNK.match(line)
            if hunk is None:
                raise ValueError(f"a hunk header git did not write: {line!r}")
            count = 1 if hunk["count"] is None else int(hunk["count"])
            start = int(hunk["start"])
            current.update(range(start, start + count))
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


@dataclass
class Touched:
    """What the suite ran of the lines a change touched in one file."""

    path: str
    figure: Figure
    missing: list[int]  # statements the change touched that did not run
    partial: list[tuple[int, int]]  # branches it touched that were not taken: (from, to)


def touched(
    files: Mapping[str, Mapping[str, Any]], changed: Mapping[str, set[int]]
) -> list[Touched]:
    """For each file a change touched, its touched statements and the branches out of its
    touched lines, and what of them ran. A line coverage.py does not count (a comment, a blank,
    an excluded line) is not counted here either."""
    found = []
    for path in sorted(changed):
        file = files.get(path)
        if file is None:
            continue
        lines = changed[path]
        ran = set(file["executed_lines"]) & lines
        missing = sorted(set(file["missing_lines"]) & lines)
        taken = [(a, b) for a, b in file.get("executed_branches", []) if a in lines]
        partial = sorted((a, b) for a, b in file.get("missing_branches", []) if a in lines)
        figure = Figure(len(ran) + len(missing), len(ran), len(taken) + len(partial), len(taken))
        if figure.statements or figure.branches:
            found.append(Touched(path, figure, missing, partial))
    return found


def judge_touched(found: Sequence[Touched], baseline: Baseline) -> list[str]:
    """What fails of the lines a change touched: their share under the threshold, and any line
    of a file that must be complete left out."""
    failures = []
    whole = Figure()
    for item in found:
        whole.add(item.figure)
        if item.path in baseline.complete and (item.missing or item.partial):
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
    return " and ".join(said)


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
    problems = [*verdict.below, *verdict.above, *verdict.new, *verdict.gone, *failures]
    if problems:
        out += ["### Failed", ""] + [f"- {line}" for line in problems] + [""]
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
            "| File | Statements | Branches | Not run |",
            "|---|---:|---:|---|",
        ]
        for item in found:
            out.append(
                f"| `{item.path}` | {item.figure.run}/{item.figure.statements} "
                f"| {item.figure.taken}/{item.figure.branches} | {describe(item) or '-'} |"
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
    failures = judge_touched(found or [], baseline)
    text = summary(figures, modules(files), baseline, verdict, found, failures)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as out:
            out.write(text)
    print(text)
    return 1 if verdict.failed or failures else 0


if __name__ == "__main__":
    sys.exit(main())
