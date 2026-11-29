# SPDX-License-Identifier: Apache-2.0
"""The gate code's mutation score, held to a floor that only rises; every mutant that survives
is killed by a test or recorded as equivalent.

    uv run mutmut run                                    # writes mutants/ ([tool.mutmut])
    uv run python scripts/check_mutants.py [--summary FILE]

mutmut (`[tool.mutmut]` in pyproject.toml) makes one small change at a time to the gate code,
`core/policy.py` and `core/spec.py`: a mutant (`>=` for `>`, `or` for `and`, a constant or a
string changed, an argument dropped). For each it runs the tests that reach the function it
changed. A mutant they fail on is killed; one they pass survives, and is a change to the gate
code that no test would notice.

A mutant is named here by what it changes, never by mutmut's running number: the function
(`module.function`, or `module.Class.method`) and the mutation, the lines it takes out and the
lines it puts in, so that an edit elsewhere renames nothing. `tests/baselines/mutation.json`
records the equivalent ones (the change cannot be observed by any caller), each with a
one-line reason a reviewer checks. Then:

- a survivor not recorded as equivalent fails, named by its function and its mutation: kill it
  with a test that pins the behaviour, or record it, with its reason;
- a mutant recorded as equivalent that a test kills fails (it was not equivalent), and so does
  a record that matches no mutant (the code it named changed): remove the record;
- a mutant whose tests mutmut stopped for taking too long made them hang (its limits: 15 times
  what they take on the code as it is, plus 15 seconds, of wall-clock time, and twice that of
  CPU time): it is detected, as PIT and Stryker count it, and named; one whose run crashed, or
  gave a verdict this check does not know, fails;
- the score, killed over the mutants not recorded as equivalent, under the file's `floor`
  fails. The floor only rises (`tests/test_mutation_score.py` holds it against the merge base
  with main).

The tests a mutant runs are those `[tool.mutmut]` selects that reach its function, with
Hypothesis's examples fixed and no test failed for its time (`tests/conftest.py`). mutmut runs
them fastest first, by what each took on the code as it is, and stops at the first that fails
(`-x`): which test that is can change with the machine, the verdict cannot. A mutant is killed
when any of its tests fails, whichever ran first, and a hang is detected as a kill is; the tests
share no state (pytest-xdist runs them in any order). `PYTHONHASHSEED=0` fixes the rest: the
order of tests that took the same time, and of every set a test walks.

Exit status: 0 when the score holds, 1 when it does not, 2 when mutmut's results cannot be read.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "tests" / "baselines" / "mutation.json"
FORMAT = "mendari-mutation/1"
# mutmut's exit codes for a mutant's run (mutmut/stats.py), as the verdicts this check knows.
KILLED = {1, 3}  # the tests failed; 3 is pytest's internal error, which mutmut counts as a kill
SURVIVED = {0}
NO_TESTS = {5, 33}  # no selected test reaches the function: a survivor too
SKIPPED = {34}
# Its tests did not finish inside mutmut's limits (15 times what they take on the code as it is,
# plus 15 seconds, of wall-clock time; twice that of CPU time): the mutant made them hang, which
# is a change no caller misses either. Detected, as PIT and Stryker count it, and named.
TIMED_OUT = {36, 24, -24, 152, 255}
# A mutant's name here: its function, the lines it takes out, the lines it puts in, and which of
# the identical mutations of that function it is.
Key = tuple[str, str, str, int]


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

    @property
    def key(self) -> Key:
        return (self.function, self.before, self.after, self.occurrence)

    @property
    def verdict(self) -> str:
        if self.code in KILLED:
            return "killed"
        if self.code in SURVIVED:
            return "survived"
        if self.code in NO_TESTS:
            return "no tests"
        if self.code in SKIPPED:
            return "skipped"
        if self.code in TIMED_OUT:
            return "timed out"
        return "not run" if self.code is None else f"exit code {self.code}"

    def said(self) -> str:
        where = f" ({self.occurrence} of {self.of})" if self.of > 1 else ""
        return f"{self.function}: {one_line(self.before)} -> {one_line(self.after)}{where}"


def one_line(text: str) -> str:
    return " / ".join(text.splitlines()) or "(nothing)"


def mutation_of(diff: str) -> tuple[str, str]:
    """The lines a unified diff takes out and puts in, each stripped of its indentation, so that
    re-indenting a function changes no mutant's name."""
    before, after = [], []
    for line in diff.splitlines():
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
    """mutmut's mutants of `files` and their verdicts, from its folder `mutants/`. Their diffs
    are mutmut's own (`mutmut show`), read in this process."""
    import os

    from mutmut.mutation.diff_apply import get_diff_for_mutant

    found = []
    here = Path.cwd()
    os.chdir(root)  # mutmut reads its folder relative to the working directory
    try:
        for path in files:
            meta = root / "mutants" / f"{path}.meta"
            codes = json.loads(meta.read_text(encoding="utf-8"))["exit_code_by_key"]
            for name, code in codes.items():
                before, after = mutation_of(get_diff_for_mutant(name, path=path))
                found.append(Mutant(name, function_of(name), before, after, code))
    finally:
        os.chdir(here)
    return counted(found)


@dataclass
class Equivalent:
    """A mutant a reviewer agreed changes nothing a caller can observe, and why."""

    function: str
    before: str
    after: str
    reason: str
    occurrence: int = 1

    @property
    def key(self) -> Key:
        return (self.function, self.before, self.after, self.occurrence)

    def said(self) -> str:
        where = f" ({self.occurrence})" if self.occurrence > 1 else ""
        return f"{self.function}: {one_line(self.before)} -> {one_line(self.after)}{where}"


@dataclass
class Baseline:
    floor: float
    equivalent: list[Equivalent]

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
        )


@dataclass
class Verdict:
    mutants: int = 0
    killed: int = 0
    equivalent: int = 0
    skipped: int = 0
    survivors: list[str] = field(default_factory=list)  # fail: not recorded as equivalent
    not_equivalent: list[str] = field(default_factory=list)  # fail: recorded, and killed
    unmatched: list[str] = field(default_factory=list)  # fail: a record no mutant matches
    hung: list[str] = field(default_factory=list)  # detected: the tests hung, said
    unsure: list[str] = field(default_factory=list)  # fail: a crash, an unknown code, not run
    unexplained: list[str] = field(default_factory=list)  # fail: a record with no reason

    @property
    def score(self) -> float:
        considered = self.mutants - self.equivalent - self.skipped
        return 100.0 * self.killed / considered if considered else 100.0

    def failures(self, floor: float) -> list[str]:
        said = [f"survives: {line}" for line in self.survivors]
        said += [
            f"recorded as equivalent, and a test kills it: {line}" for line in self.not_equivalent
        ]
        said += [f"recorded as equivalent, and no mutant is: {line}" for line in self.unmatched]
        said += [f"no verdict that holds on any machine: {line}" for line in self.unsure]
        said += [f"recorded as equivalent with no reason: {line}" for line in self.unexplained]
        if self.score < floor:
            said.append(f"the score, {self.score:.2f}%, is under its floor {floor:.2f}%")
        return said


def judge(mutants: Sequence[Mutant], baseline: Baseline) -> Verdict:
    records = {entry.key: entry for entry in baseline.equivalent}
    matched: Counter[Key] = Counter()
    verdict = Verdict(mutants=len(mutants))
    for mutant in mutants:
        record = records.get(mutant.key)
        if record is not None:
            matched[mutant.key] += 1
        verdict_of = mutant.verdict
        if verdict_of in ("killed", "timed out"):
            verdict.killed += 1
            if verdict_of == "timed out":
                verdict.hung.append(mutant.said())
            if record is not None:
                verdict.not_equivalent.append(mutant.said())
        elif verdict_of in ("survived", "no tests"):
            if record is not None:
                verdict.equivalent += 1
            else:
                verdict.survivors.append(f"{mutant.said()} ({verdict_of})")
        elif verdict_of == "skipped":
            verdict.skipped += 1
        else:
            verdict.unsure.append(f"{mutant.said()} ({verdict_of})")
    for entry in baseline.equivalent:
        if not matched[entry.key]:
            verdict.unmatched.append(entry.said())
        if len(entry.reason.strip()) < 20:
            verdict.unexplained.append(entry.said())
    return verdict


def summary(verdict: Verdict, baseline: Baseline, failures: Sequence[str]) -> str:
    out = [
        "## Mutation score of the gate code",
        "",
        f"**{verdict.score:.2f}%** (floor {baseline.floor:.2f}%): {verdict.killed} of the "
        f"{verdict.mutants - verdict.equivalent - verdict.skipped} mutants of `core/policy.py` "
        f"and `core/spec.py` not recorded as equivalent are killed; {verdict.equivalent} are "
        f"recorded as equivalent, {verdict.skipped} skipped, of {verdict.mutants} in all.",
        "",
    ]
    if verdict.hung:
        out += [f"{len(verdict.hung)} of the killed made the tests hang, and were stopped:", ""]
        out += [f"- {line}" for line in verdict.hung] + [""]
    if failures:
        out += ["### Failed", ""] + [f"- {line}" for line in failures] + [""]
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--summary", type=Path, help="also write the report here, as Markdown")
    args = parser.parse_args(argv)
    try:
        baseline = Baseline.read(args.baseline)
        mutants = read_mutants(mutated_files())
    except (OSError, ValueError, KeyError) as error:
        print(f"check_mutants: {error}", file=sys.stderr)
        return 2
    verdict = judge(mutants, baseline)
    failures = verdict.failures(baseline.floor)
    text = summary(verdict, baseline, failures)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as out:
            out.write(text)
    print(text)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
