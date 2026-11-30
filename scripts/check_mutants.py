# SPDX-License-Identifier: Apache-2.0
"""The gate code's mutation score, held to a floor that only rises; every mutant that survives
is killed by a test or recorded as equivalent, and every function with no mutant is recorded.

    uv run mutmut run                                    # writes mutants/ ([tool.mutmut])
    uv run python scripts/check_mutants.py [--base origin/main] [--summary FILE]

mutmut (`[tool.mutmut]` in pyproject.toml) makes one small change at a time to the gate code,
`core/policy.py` and `core/spec.py`: a mutant (`>=` for `>`, `or` for `and`, a constant or a
string changed, an argument dropped). For each it runs the tests that reach the function it
changed. A mutant they fail on is killed; one they pass survives, and is a change to the gate
code that no test would notice.

**What the score covers.** The body of every function and method of the two modules that mutmut
mutates. mutmut makes no mutant of a decorated function (but one with a bare `@staticmethod` or
`@classmethod`), and none of the code at module or class level. So a model's validators and
properties hand their work to a function of the module that mutmut mutates (`core/spec.py`), and
a function with no mutant at all must be recorded as `unmutated`, with why: a decorated function
that only hands what it is given to one mutmut mutates, or one in which none of mutmut's
operators changes anything. The code at module and class level (each constant and table, each
field's bounds and default, the enumerations) is outside the score: `tests/test_gate_constants.py`
holds it, each value as written and each bound at its edge.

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
  look founded;
- a function with no mutant that is not recorded as unmutated fails, and so does a record of a
  function mutmut mutates or the gate code does not define;
- a mutant whose tests mutmut stopped for taking too long made them hang (its limits: 15 times
  what they take on the code as it is, plus 15 seconds, of wall-clock time, and twice that of
  CPU time): it is detected, as PIT and Stryker count it, and named; more than `MOST_TIMED_OUT`
  of them fail the run, which says mutmut's limits or the machine are wrong, not the tests. One
  whose run crashed, or gave a verdict this check does not know, fails;
- the score, killed over the mutants not recorded as equivalent, under the file's `floor`
  fails. The floor only rises, and a record the merge base (with the branch the change merges
  into) did not hold must rest on code this change made (`unfounded`; in the job `test`,
  `tests/test_mutation_score.py`). With `--base` (a pull request's run), each record the
  change adds is listed in the summary, whole, for its reviewer, who checks its reason against
  the code: no machine can tell that a reason is true, only that it rests on code that changed
  and that its function reaches.

The tests a mutant runs are those `[tool.mutmut]` selects that reach its function, with
Hypothesis's examples fixed and no test failed for its time (`tests/conftest.py`). mutmut runs
them fastest first, by what each took on the code as it is, and stops at the first that fails
(`-x`): which test that is can change with the machine, the verdict cannot. A mutant is killed
when any of its tests fails, whichever ran first, and a hang is detected as a kill is; the tests
share no state (pytest-xdist runs them in any order). `PYTHONHASHSEED=0` fixes the rest: the
order of tests that took the same time, and of every set a test walks. Each mutant's session
keeps its temporary files in a folder of its own (`tests/conftest.py`): hundreds of sessions
side by side once cleaned pytest's shared folder at once, and a walk of it left unclosed failed a
session whose tests all passed, so that a mutant no test kills read as killed (2 fresh runs in
12; none of 4,734 sessions since).

Exit status: 0 when the score holds, 1 when it does not, 2 when mutmut's results cannot be read.
"""

from __future__ import annotations

import argparse
import ast
import copy
import functools
import hashlib
import json
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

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
# The most mutants that may hang their tests in one run. A hang counts as a kill: where a few do,
# each is a loop a mutant made endless, and is named; where many do, mutmut's limits or the
# machine were wrong, and a score made of them says nothing of the tests. On 2026-11-29 none of
# the 1,578 did.
MOST_TIMED_OUT = 5
# A mutant's name here: its function, the lines it takes out, the lines it puts in, and which of
# the identical mutations of that function it is.
Key = tuple[str, str, str, int]
# How a record's code is read: a file of the repository, by its path relative to it, or None.
Reader = Callable[[str], str | None]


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
class Equivalent:
    """A mutant a reviewer agreed changes nothing a caller can observe, why, the code that rests
    on beyond the mutant's own function, and the hash of all of it when the reason was checked."""

    function: str
    before: str
    after: str
    reason: str
    occurrence: int = 1
    rests_on: list[str] = field(default_factory=list)
    hash: str = ""

    @property
    def key(self) -> Key:
        return (self.function, self.before, self.after, self.occurrence)

    def names(self) -> list[str]:
        """The code its reason rests on: its function, and what `rests_on` names."""
        return sorted({self.function, *self.rests_on})

    def said(self) -> str:
        where = f" ({self.occurrence})" if self.occurrence > 1 else ""
        return f"{self.function}: {one_line(self.before)} -> {one_line(self.after)}{where}"


@dataclass
class Unmutated:
    """A function of the gate code mutmut makes no mutant of, why, and its hash when the reason
    was checked."""

    function: str
    reason: str
    hash: str = ""

    def names(self) -> list[str]:
        return [self.function]

    def said(self) -> str:
        return self.function


@dataclass
class Baseline:
    floor: float
    equivalent: list[Equivalent]
    unmutated: list[Unmutated] = field(default_factory=list)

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
        )


def stale(baseline: Baseline, read: Reader = checkout) -> list[str]:
    """Each record whose code is not what it was when its reason was checked: its hash is not
    the code's now, or it names code that is not there. Each says the hash the code has now."""
    said = []
    records: list[tuple[str, Equivalent | Unmutated]] = [
        *(("recorded as equivalent", record) for record in baseline.equivalent),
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


def unfounded(before: Baseline, now: Baseline, then: Reader, read: Reader = checkout) -> list[str]:
    """Each record `now` holds that `before` did not, whose code is what it was where `before`
    was held (`then`, a reader of that tree): a record is new only for code that changed. A
    mutant of code as it was there was a mutant there too, and there a test killed it or a
    record held it (the check holds the branch a change merges into to that): a new record for
    it would stand for a test that got weaker, or for a record dropped. A function with no
    mutant there had a record there too. (mutmut's own version is the exception: another can
    make other mutants of the same code, and the caller leaves this out then.)"""
    said = []
    equivalent_then = {record.key for record in before.equivalent}
    unmutated_then = {record.function for record in before.unmutated}
    added: list[tuple[str, Equivalent | Unmutated]] = [
        *(("equivalent", r) for r in now.equivalent if r.key not in equivalent_then),
        *(("unmutated", r) for r in now.unmutated if r.function not in unmutated_then),
    ]
    for kind, record in added:
        if code_hash(record.names(), then) == code_hash(record.names(), read):
            said.append(
                f"recorded as {kind} since the merge base, and the code it rests on is as the "
                f"merge base holds it: {record.said()} (rests on {', '.join(record.names())})"
            )
    return said


def unrelated(baseline: Baseline, graph: Graph) -> list[str]:
    """Each name a record rests on that is not code its function reaches or is reached by
    (`Graph.related`): a reason rests on the code it is about. A record may not name other code
    to look founded: the re-check added a record for a `_caps` mutant resting on
    `threshold_reason`, which only the change touched, and `unfounded` took it as new. A name
    that is not there is `stale`'s to say."""
    said = []
    for record in baseline.equivalent:
        far = [
            name
            for name in record.rests_on
            if name in graph.owner and not graph.related(record.function, name)
        ]
        if far:
            said.append(
                "recorded as equivalent, and it rests on code its function neither reaches nor "
                f"is reached by: {record.said()} ({', '.join(far)})"
            )
    return said


def added_records(before: Baseline | None, now: Baseline) -> list[str]:
    """Each record `now` holds that `before` (the merge base's) did not, said whole for the
    reviewer of the change, who checks its reason against the code: its function, its
    mutation, its reason and what it rests on. Every record, where the merge base has none."""
    equivalent_then = set() if before is None else {record.key for record in before.equivalent}
    unmutated_then = set() if before is None else {record.function for record in before.unmutated}
    said = []
    for record in now.equivalent:
        if record.key not in equivalent_then:
            rests = ", ".join(f"`{name}`" for name in record.rests_on) or "its function alone"
            said.append(f"equivalent, `{record.said()}`: {record.reason} (rests on {rests})")
    for unmutated in now.unmutated:
        if unmutated.function not in unmutated_then:
            said.append(f"unmutated, `{unmutated.function}`: {unmutated.reason}")
    return said


def pinned_mutmut(pyproject: str) -> list[str]:
    """The mutmut the development dependencies pin, as pyproject.toml writes it: another
    version makes other mutants, so a record of a mutant it now makes is not founded on the
    merge base's."""
    groups = tomllib.loads(pyproject).get("dependency-groups", {})
    return [entry for entry in groups.get("dev", []) if entry.startswith("mutmut")]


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


# -- the verdict -----------------------------------------------------------------------------------


@dataclass
class Verdict:
    mutants: int = 0
    killed: int = 0
    equivalent: int = 0
    skipped: int = 0
    functions: int = 0  # the gate code's functions that have a mutant
    survivors: list[str] = field(default_factory=list)  # fail: not recorded as equivalent
    not_equivalent: list[str] = field(default_factory=list)  # fail: recorded, and killed
    unmatched: list[str] = field(default_factory=list)  # fail: a record no mutant matches
    hung: list[str] = field(default_factory=list)  # detected: the tests hung, said
    unsure: list[str] = field(default_factory=list)  # fail: a crash, an unknown code, not run
    unexplained: list[str] = field(default_factory=list)  # fail: a record with no reason, said
    unmutated: list[str] = field(default_factory=list)  # said: a function with no mutant, recorded
    unrecorded: list[str] = field(default_factory=list)  # fail: no mutant, and no record
    mutated: list[str] = field(default_factory=list)  # fail: recorded as unmutated, and mutated
    undefined: list[str] = field(default_factory=list)  # fail: recorded, and no such function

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
        if len(self.hung) > MOST_TIMED_OUT:
            said.append(
                f"{len(self.hung)} mutants made their tests hang, more than {MOST_TIMED_OUT}: a "
                "hang counts as a kill where a few do, and this many say mutmut's limits or the "
                "machine were wrong"
            )
        if self.score < floor:
            said.append(f"the score, {self.score:.2f}%, is under its floor {floor:.2f}%")
        return said


def judge(mutants: Sequence[Mutant], baseline: Baseline, functions: Iterable[str] = ()) -> Verdict:
    """mutmut's verdicts held to the records; `functions` are the gate code's functions, each
    of which has a mutant or is recorded as unmutated."""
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
    defined = set(functions)
    with_mutants = {mutant.function for mutant in mutants}
    recorded = {entry.function for entry in baseline.unmutated}
    verdict.functions = len(defined & with_mutants)
    verdict.unmutated = sorted((defined & recorded) - with_mutants)
    verdict.unrecorded = sorted(defined - with_mutants - recorded)
    verdict.mutated = sorted(recorded & with_mutants)
    verdict.undefined = sorted(recorded - defined)
    reasons: list[tuple[str, Equivalent | Unmutated]] = [
        *(("equivalent", held) for held in baseline.equivalent),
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
) -> str:
    out = [
        "## Mutation score of the gate code",
        "",
        f"**{verdict.score:.2f}%** (floor {baseline.floor:.2f}%): {verdict.killed} of the "
        f"{verdict.mutants - verdict.equivalent - verdict.skipped} mutants of `core/policy.py` "
        f"and `core/spec.py` not recorded as equivalent are killed; {verdict.equivalent} are "
        f"recorded as equivalent, {verdict.skipped} skipped, of {verdict.mutants} in all.",
        "",
        f"The score covers the {verdict.functions} functions of the gate code that mutmut "
        f"mutates. {len(verdict.unmutated)} have no mutant, each recorded with why (a decorated "
        "function that only hands its work on, or one no operator of mutmut's changes); the code "
        "at module and class level is held by `tests/test_gate_constants.py`, outside the score.",
        "",
    ]
    if verdict.hung:
        out += [f"{len(verdict.hung)} of the killed made the tests hang, and were stopped:", ""]
        out += [f"- {line}" for line in verdict.hung] + [""]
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
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--summary", type=Path, help="also write the report here, as Markdown")
    parser.add_argument(
        "--base",
        help="the ref a change is measured against: each record it adds is listed, and must "
        "rest on code it changed",
    )
    args = parser.parse_args(argv)
    try:
        baseline = Baseline.read(args.baseline)
        files = mutated_files()
        mutants = read_mutants(files)
        functions = functions_of(files)
        graph = graph_of(files)
    except (OSError, ValueError, KeyError, TypeError, SyntaxError) as error:
        print(f"check_mutants: {error}", file=sys.stderr)
        return 2
    verdict = judge(mutants, baseline, functions)
    failures = verdict.failures(baseline.floor) + stale(baseline) + unrelated(baseline, graph)
    added = None
    if args.base:
        try:
            merge_base = git("merge-base", args.base, "HEAD").strip()
            held = shown(merge_base, BASELINE.relative_to(ROOT).as_posix())
            before = None if held is None else Baseline.parse(held, "the merge base's records")
        except (subprocess.CalledProcessError, ValueError, KeyError, TypeError) as error:
            print(f"check_mutants: no records can be read at {args.base}: {error}", file=sys.stderr)
            return 2
        added = added_records(before, baseline)
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        same_mutmut = pinned_mutmut(shown(merge_base, "pyproject.toml") or "") == pinned_mutmut(
            pyproject
        )
        if before is not None and same_mutmut:
            failures += unfounded(before, baseline, then=functools.partial(shown, merge_base))
    text = summary(verdict, baseline, failures, added)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as out:
            out.write(text)
    print(text)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
