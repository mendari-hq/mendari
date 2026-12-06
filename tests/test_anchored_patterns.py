# SPDX-License-Identifier: Apache-2.0
"""A pattern that checks a whole text ends where the text does.

Python's `$` matches at the end of a text *or just before a line break that ends it*, so
`re.match(r"^[a-z]+$", "abc\n")` succeeds: a name, an id, a version, a link or a rate with a
line break after it passed every check that read it this way (six times in the history: FHIR
ids, references, links, ICD-10 codes, and more). `\\Z` is the end and nothing else, and
`fullmatch` asks for the whole text whatever the pattern ends with.

Two checks, over every pattern `src/mendari` gives Python's `re` (`re.compile`, `re.match`,
`re.search`, `re.fullmatch`), whether written in the call, held in a name of the module or
listed in a table a comprehension compiles:

- **Structural.** No pattern ending in `$` (outside `re.MULTILINE`, where `$` is meant to end a
  line) is ever used with `.match` or `.search`: it ends in `\\Z`, or it is only ever
  `fullmatch`ed. A table of patterns (the routes' permissions and scopes) is read with `.match`
  by its loop, so its patterns end in `\\Z`.
- **The property.** For every pattern that checks a whole text (`\\Z` at its end), and every text
  `s` it takes, `s + "\\n"` is taken only when the pattern's own characters take the line break
  too (`fullmatch`): the end anchor lets nothing through after the text.

A request's path is the one place where `$`'s reading mattered beyond a check: Starlette's
router compiles each route as `^...$` and `.match`es it, so `/auth/token%0A` was routed to
`/auth/token` while the rate limits compared `path == "/auth/token"` and counted nothing.
Such a path is now refused before any check (`server/auth.py` `path_is_whole`;
`tests/test_auth.py`, `test_a_path_with_a_control_character_is_refused_before_any_check`).
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

SRC = Path(__file__).resolve().parents[1] / "src" / "mendari"
CALLS = {"compile", "match", "search", "fullmatch"}
READS = {"match", "search"}


@dataclass(frozen=True)
class Pattern:
    """A pattern given to `re`, where it is written, and whether `$` there ends lines."""

    text: str
    where: str
    multiline: bool


def _dollar_at_end(text: str) -> bool:
    """Whether `text` ends with a `$` that is an anchor (not an escaped `\\$`)."""
    if not text.endswith("$"):
        return False
    slashes = len(text[:-1]) - len(text[:-1].rstrip("\\"))
    return slashes % 2 == 0


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """The module's own names bound to a text, for patterns given by name."""
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name) and isinstance(node.value.value, str):
                    found[target.id] = node.value.value
    return found


def _text(node: ast.expr, strings: dict[str, str]) -> str | None:
    """A pattern argument as text, as far as it is known: a literal, a module's text by name,
    `+` of known parts, or an f-string (its literal parts: enough to read how it ends)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return strings.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left, strings), _text(node.right, strings)
        return None if right is None else (left or "") + right
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(part.value) if isinstance(part, ast.Constant) else "{}" for part in node.values
        )
    return None


def _multiline(call: ast.Call, position: int) -> bool:
    """Whether the call's flags (positional at `position`, or `flags=`) hold `re.MULTILINE`."""
    flags = [*call.args[position : position + 1], *(k.value for k in call.keywords)]
    named = {
        part.strip().removeprefix("re.") for flag in flags for part in ast.unparse(flag).split("|")
    }
    return bool(named & {"M", "MULTILINE"})


def _is_re(call: ast.Call, name: str | None = None) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "re"
        and func.attr in CALLS
        and (name is None or func.attr == name)
    )


def _called(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else ""


def _relative(path: Path) -> str:
    return path.relative_to(SRC.parents[1]).as_posix()


def _modules() -> dict[str, tuple[Path, ast.Module]]:
    modules = {}
    for path in sorted(SRC.rglob("*.py")):
        dotted = ".".join(path.relative_to(SRC.parent).with_suffix("").parts)
        modules[dotted.removesuffix(".__init__")] = (path, ast.parse(path.read_text("utf-8")))
    return modules


def _compiled() -> tuple[dict[tuple[str, str], Pattern], list[Pattern], list[Pattern]]:
    """Every pattern `src` gives `re`: those bound to a name (module, name), those compiled in
    a table's comprehension, and those written straight into `re.match` or `re.search`."""
    named: dict[tuple[str, str], Pattern] = {}
    tables: list[Pattern] = []
    direct: list[Pattern] = []
    for module, (path, tree) in _modules().items():
        strings = _module_strings(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(node.value, ast.Call):
                call = node.value
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if _is_re(call, "compile") and call.args:
                    text = _text(call.args[0], strings)
                    if text is not None:
                        where = f"{_relative(path)}:{node.lineno}"
                        for target in targets:
                            name = target.id if isinstance(target, ast.Name) else None
                            name = target.attr if isinstance(target, ast.Attribute) else name
                            if name:
                                named[(module, name)] = Pattern(text, where, _multiline(call, 1))
            if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
                tables.extend(_table(node, path))
            if isinstance(node, ast.Call) and _is_re(node) and _called(node) in READS:
                text = _text(node.args[0], strings) if node.args else None
                if text is not None:
                    where = f"{_relative(path)}:{node.lineno}"
                    direct.append(Pattern(text, where, _multiline(node, 2)))
    return named, tables, direct


def _table(
    node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp, path: Path
) -> list[Pattern]:
    """The patterns a comprehension compiles from a literal table: `re.compile(pattern)` over
    `for ..., pattern, ... in [(..., r"^...", ...), ...]`."""
    found: list[Pattern] = []
    parts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
    calls = [c for part in parts for c in ast.walk(part) if isinstance(c, ast.Call)]
    for call in calls:
        if not (_is_re(call, "compile") and call.args and isinstance(call.args[0], ast.Name)):
            continue
        variable = call.args[0].id
        for generator in node.generators:
            target, rows = generator.target, generator.iter
            if not isinstance(rows, ast.List | ast.Tuple) or not isinstance(target, ast.Tuple):
                continue
            names = [n.id if isinstance(n, ast.Name) else "" for n in target.elts]
            if variable not in names:
                continue
            at = names.index(variable)
            for row in rows.elts:
                if isinstance(row, ast.Tuple) and len(row.elts) == len(names):
                    cell = row.elts[at]
                    if isinstance(cell, ast.Constant) and isinstance(cell.value, str):
                        where = f"{_relative(path)}:{cell.lineno}"
                        found.append(Pattern(cell.value, where, _multiline(call, 1)))
    return found


def _imports(module: str, tree: ast.Module) -> dict[str, tuple[str, str]]:
    """The names a module imports from another of the package: local name -> (module, name)."""
    found: dict[str, tuple[str, str]] = {}
    package = module.rsplit(".", 1)[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            source = node.module
            if node.level:  # relative: from the module's package up
                parts = package.split(".")
                source = ".".join([*parts[: len(parts) - node.level + 1], source])
            for alias in node.names:
                found[alias.asname or alias.name] = (source, alias.name)
    return found


def _reads() -> list[tuple[str, Pattern]]:
    """Each `.match` or `.search` of a pattern a name holds: where, and the pattern."""
    named, _, _ = _compiled()
    found = []
    for module, (path, tree) in _modules().items():
        imported = _imports(module, tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in READS:
                continue
            held = node.func.value
            key: tuple[str, str] | None = None
            if isinstance(held, ast.Name):  # a name of the module's, or one it imports
                key = (module, held.id) if (module, held.id) in named else imported.get(held.id)
            elif isinstance(held, ast.Attribute) and isinstance(held.value, ast.Name):
                owner = held.value.id
                if owner in ("self", "cls"):  # a class's own
                    key = (module, held.attr)
                elif owner in imported:  # a module it imports: `actions.NAME.match`
                    key = (".".join(imported[owner]), held.attr)
            if key is not None and key in named:
                found.append((f"{_relative(path)}:{node.lineno}", named[key]))
    return found


def test_no_pattern_ending_in_a_dollar_is_read_with_match_or_search() -> None:
    _, tables, direct = _compiled()
    wrong = [
        f"{where}: .match/.search of {pattern.text!r} ({pattern.where})"
        for where, pattern in _reads()
        if _dollar_at_end(pattern.text) and not pattern.multiline
    ]
    wrong += [
        f"{pattern.where}: a table's pattern {pattern.text!r}, read by its loop with .match"
        for pattern in tables
        if _dollar_at_end(pattern.text) and not pattern.multiline
    ]
    wrong += [
        f"{pattern.where}: re.match/re.search with {pattern.text!r}"
        for pattern in direct
        if _dollar_at_end(pattern.text) and not pattern.multiline
    ]
    assert not wrong, "end it with \\Z, or use fullmatch:\n" + "\n".join(wrong)


def test_the_check_sees_what_it_reads() -> None:
    """The scan is not blind: it finds the tables, the reads and the end anchors it judges."""
    named, tables, _ = _compiled()
    reads = _reads()
    assert len(named) > 50 and len(tables) > 40 and len(reads) > 30
    where = {pattern.where.split(":")[0] for pattern in tables}
    assert {"src/mendari/server/auth.py", "src/mendari/server/scopes.py"} <= where
    assert _dollar_at_end("^a$") and not _dollar_at_end(r"^a\$") and _dollar_at_end(r"^a\\$")


def _whole_text_checks() -> list[Pattern]:
    """The patterns read with `.match` or `.search` that check a text to its end."""
    _, tables, direct = _compiled()
    read = [pattern for _, pattern in _reads()] + tables + direct
    whole = {
        p.text: p
        for p in read
        if not p.multiline
        and "{}" not in p.text
        and (p.text.endswith(r"\Z") or _dollar_at_end(p.text))
    }
    return sorted(whole.values(), key=lambda p: p.where)


WHOLE = _whole_text_checks()


@pytest.mark.parametrize("pattern", WHOLE, ids=lambda p: p.where)
def test_a_text_with_a_line_break_after_it_is_taken_only_as_the_pattern_itself_reads_it(
    pattern: Pattern,
) -> None:
    """V(s) implies not V(s + "\\n"), unless the pattern's own characters take the line break:
    whatever V takes, its end anchor lets nothing after the text through."""
    compiled = re.compile(pattern.text)

    @settings(max_examples=20, deadline=None, suppress_health_check=list(HealthCheck))
    @given(st.from_regex(compiled, fullmatch=True))
    def holds(text: str) -> None:
        broken = text + "\n"
        taken = compiled.match(broken) is not None
        assert taken == (compiled.fullmatch(broken) is not None), repr(broken)

    holds()


def test_the_checks_the_survey_named_refuse_a_line_break_after_a_good_value() -> None:
    """The sites the engineering survey named (W12), each with a value it takes and the same
    value with a line break after it, through the function that reads it where there is one."""
    from mendari.core import card
    from mendari.errors import MendariError
    from mendari.evals import monitoring
    from mendari.server import serving
    from mendari.server.limits import parse_rate
    from mendari.standards.fhir import link_target

    for pattern, good in (
        (card._LINK, "https://example.org/evidence"),
        (monitoring._LOCAL_MODEL, "rules@0abc"),
        (serving._DATASET_NAME, "test"),
    ):
        assert pattern.match(good) and not pattern.match(good + "\n"), pattern.pattern
    assert parse_rate("600/min", "decide").count == 600
    with pytest.raises(MendariError):
        parse_rate("600/min\n", "decide")
    assert link_target("Patient/p1") == ("Patient", "p1")
    assert link_target("Patient/p1\n") is None
