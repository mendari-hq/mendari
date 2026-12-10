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

- **Structural.** No pattern holding a `$` anchor anywhere (at its end, or inside, as in
  `(/|$)` or `(?:T|$)`; outside `re.MULTILINE`, where `$` is meant to end a line) is ever used
  with `.match` or `.search`: it says `\\Z`, or it is only ever `fullmatch`ed. A table of
  patterns (the routes' permissions and scopes) is read with `.match` by its loop, so its
  patterns say `\\Z`.
- **The property.** For every pattern that checks a whole text (`\\Z` at its end), read as the
  code reads it (`.match` or `.search`), and every text `s` it takes, `s + "\\n"` is refused.
  The patterns that may take one by their own characters (`[^/]+` takes a line break) are named,
  each with why no line break reaches them; the property is shown to fail the patterns that
  let one through (`test_the_property_fails_a_pattern_that_takes_a_line_break`). And the
  validators themselves (V), not only their patterns: whatever V takes, V refuses it with a
  line break after it (`test_a_validator_refuses_what_it_takes_with_a_line_break_after_it`).

A request's path is the one place where `$`'s reading mattered beyond a check: Starlette's
router compiles each route as `^...$` and `.match`es it, so `/auth/token%0A` was routed to
`/auth/token` while the rate limits compared `path == "/auth/token"` and counted nothing.
Such a path is now refused before any check (`server/auth.py` `path_is_whole`;
`tests/test_auth.py`, `test_a_path_with_a_control_character_is_refused_before_any_check`).
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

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


def _dollar_anchor(text: str) -> bool:
    """Whether `text` holds a `$` that is an anchor, anywhere: not escaped (`\\$`) and not one of
    a character class's characters (`[$]`)."""
    position, in_class = 0, False
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
            continue
        position += 1
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
            position += text.startswith("^", position)
            position += text.startswith("]", position)  # a `]` first is one of its characters
        elif char == "$":
            return True
    return False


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


@functools.cache
def _modules() -> dict[str, tuple[Path, ast.Module]]:
    modules = {}
    for path in sorted(SRC.rglob("*.py")):
        dotted = ".".join(path.relative_to(SRC.parent).with_suffix("").parts)
        modules[dotted.removesuffix(".__init__")] = (path, ast.parse(path.read_text("utf-8")))
    return modules


@functools.cache
def _compiled() -> tuple[dict[tuple[str, str], Pattern], list[Pattern], list[tuple[str, Pattern]]]:
    """Every pattern `src` gives `re`: those bound to a name (module, name), those compiled in
    a table's comprehension, and those written straight into `re.match` or `re.search` (with
    which of the two)."""
    named: dict[tuple[str, str], Pattern] = {}
    tables: list[Pattern] = []
    direct: list[tuple[str, Pattern]] = []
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
                    direct.append((_called(node), Pattern(text, where, _multiline(node, 2))))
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


@functools.cache
def _reads() -> list[tuple[str, str, Pattern]]:
    """Each `.match` or `.search` of a pattern a name holds: where, which of the two, and the
    pattern."""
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
                where = f"{_relative(path)}:{node.lineno}"
                found.append((where, node.func.attr, named[key]))
    return found


def test_no_pattern_with_a_dollar_anchor_is_read_with_match_or_search() -> None:
    _, tables, direct = _compiled()
    wrong = [
        f"{where}: .{method} of {pattern.text!r} ({pattern.where})"
        for where, method, pattern in _reads()
        if _dollar_anchor(pattern.text) and not pattern.multiline
    ]
    wrong += [
        f"{pattern.where}: a table's pattern {pattern.text!r}, read by its loop with .match"
        for pattern in tables
        if _dollar_anchor(pattern.text) and not pattern.multiline
    ]
    wrong += [
        f"{pattern.where}: re.{method} with {pattern.text!r}"
        for method, pattern in direct
        if _dollar_anchor(pattern.text) and not pattern.multiline
    ]
    assert not wrong, "say \\Z, or use fullmatch:\n" + "\n".join(wrong)


def test_the_check_sees_what_it_reads() -> None:
    """The scan is not blind: it finds the tables, the reads and the anchors it judges, at a
    pattern's end and inside it."""
    named, tables, _ = _compiled()
    reads = _reads()
    assert len(named) > 50 and len(tables) > 40 and len(reads) > 30
    where = {pattern.where.split(":")[0] for pattern in tables}
    assert {"src/mendari/server/auth.py", "src/mendari/server/scopes.py"} <= where
    assert _dollar_anchor("^a$") and _dollar_anchor(r"^a\\$")
    assert _dollar_anchor("^/cds-services(/|$)") and _dollar_anchor(r"^(\d{4})(?:T|$)")
    assert not _dollar_anchor(r"^a\$") and not _dollar_anchor(r"^/fhir/\$decide\Z")
    assert (
        not _dollar_anchor("^[$]a") and not _dollar_anchor("^[]$]a") and not _dollar_anchor("^[^$]")
    )


# A whole-text check whose own characters may take a line break (`[^/]+`, `\\W*`), and why none
# reaches it. A request's path is read by these only once `path_is_whole` has refused one that
# holds a control character (`test_a_validator_refuses_...`, `path_is_whole`).
PATH_READ_WHOLE = "a request's path, which by then holds no control character (path_is_whole)"
TAKES_A_LINE_BREAK = {
    r"^\W*(.*?)\W*\Z": "a probe's text transform, which keeps a word's span (any text): no check",
    r"^[^/]+/\d+\.\d+\.\d+/[^/]+\Z": "a vendored file's path on disk, for a cache header: no check",
}


@functools.cache
def _whole_text_checks() -> list[tuple[str, Pattern]]:
    """The patterns read with `.match` or `.search` that check a text to its end (`\\Z`), each
    with how the code reads it."""
    _, tables, direct = _compiled()
    read = [(method, pattern) for _, method, pattern in _reads()]
    read += [("match", pattern) for pattern in tables] + direct
    whole = {
        (method, p.text): (method, p)
        for method, p in read
        if not p.multiline and "{}" not in p.text and p.text.endswith(r"\Z")
    }
    return sorted(whole.values(), key=lambda found: found[1].where)


def _path_pattern(pattern: Pattern) -> bool:
    """A pattern of a request's path, read in the engine's or the registry's request handling."""
    module = pattern.where.split(":")[0]
    return pattern.text.startswith("^/") and module.startswith(
        ("src/mendari/server/", "src/mendari/hub/registry.py")
    )


def _taken_with_a_line_break(compiled: re.Pattern[str], method: str) -> str | None:
    """A text the pattern takes whole whose copy with a line break after it `method` (`match`
    or `search`) still takes, if one is found."""
    found: list[str] = []

    @settings(
        max_examples=20,
        deadline=None,
        derandomize=True,
        database=None,
        suppress_health_check=list(HealthCheck),
    )
    @given(st.from_regex(compiled, fullmatch=True))
    def probe(text: str) -> None:
        if getattr(compiled, method)(text + "\n") is not None:
            found.append(text)

    probe()
    return found[0] if found else None


def test_no_whole_text_check_takes_a_line_break_after_a_text_it_takes() -> None:
    """V(s) implies not V(s + "\\n"), for every pattern that checks a whole text, read as the
    code reads it; the patterns whose own characters may take one are named, and do."""
    checks = _whole_text_checks()
    assert len(checks) > 80
    wrong, named = [], set()
    for method, pattern in checks:
        taken = _taken_with_a_line_break(re.compile(pattern.text), method)
        if pattern.text in TAKES_A_LINE_BREAK or _path_pattern(pattern):
            named.add(pattern.text)
            continue
        if taken is not None:
            wrong.append(
                f"{pattern.where}: .{method} of {pattern.text!r} takes {taken + chr(10)!r}"
            )
    assert not wrong, "\n".join(wrong)
    assert set(TAKES_A_LINE_BREAK) <= named, "a pattern named here is gone"


def test_the_property_fails_a_pattern_that_takes_a_line_break() -> None:
    """The property can fail: a `$` at the end or inside, read with `.match`, and a pattern that
    takes a line break by its own characters are caught; `\\Z` read either way is not."""
    for text in (r"^[a-z]+$", r"^[a-z]+\n?\Z", r"^(\d{4})-(\d{2})(?:T|$)", r"^/a(/|$)"):
        assert _taken_with_a_line_break(re.compile(text), "match") is not None, text
    assert _taken_with_a_line_break(re.compile(r"[a-z]+$"), "search") is not None
    assert _taken_with_a_line_break(re.compile(r"^[a-z]+\Z"), "match") is None
    assert _taken_with_a_line_break(re.compile(r"(?:^|/)[a-z]+\Z"), "search") is None


def _raises_not(call: Callable[[], Any], *errors: type[BaseException]) -> bool:
    try:
        call()
    except errors:
        return False
    return True


def _validators() -> list[tuple[str, Callable[[str], bool], st.SearchStrategy[str]]]:
    """Validators (V) read by the code, each with what it takes: whether V takes a text, and
    texts it takes."""
    from fastapi import HTTPException

    from mendari.errors import MendariError
    from mendari.hub.site_signing import shape_problem
    from mendari.server.auth import path_is_whole
    from mendari.server.limits import parse_rate
    from mendari.server.registry_routes import _a_version
    from mendari.standards.fhir import link_target, stop_after

    ten_days = {"value": 10, "code": "d", "system": "http://unitsofmeasure.org"}
    name = st.from_regex(r"[a-z0-9][a-z0-9-]{0,20}", fullmatch=True)
    version = st.from_regex(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", fullmatch=True)
    hex32 = st.from_regex(r"[0-9a-f]{32}", fullmatch=True)

    def site_record(nonce: str) -> dict[str, str]:
        return {
            "format": "f/1",
            "site": "0123456789abcdef",
            "key_id": "ed25519:0123456789abcdef",
            "nonce": nonce,
            "at": "2026-12-06T00:00:00Z",
            "signature": "s",
        }

    return [
        (
            "standards.fhir.link_target",
            lambda s: link_target(s) is not None,
            st.from_regex(
                r"(https://x\.example/fhir/)?[A-Z][A-Za-z]{0,9}/[A-Za-z0-9.-]{1,20}", fullmatch=True
            ),
        ),
        (
            "standards.fhir.stop_after",
            lambda s: stop_after(s, ten_days) is not None,
            st.dates().map(lambda day: day.isoformat()).filter(lambda s: s[:4] < "9999"),
        ),
        (
            "server.limits.parse_rate",
            lambda s: _raises_not(lambda: parse_rate(s, "decide"), MendariError),
            st.builds("{}/{}".format, st.integers(1, 10_000), st.sampled_from(["s", "min", "h"])),
        ),
        (
            "server.registry_routes._a_version (name)",
            lambda s: _raises_not(lambda: _a_version("ns", s, "1.0.0"), HTTPException),
            name,
        ),
        (
            "server.registry_routes._a_version (version)",
            lambda s: _raises_not(lambda: _a_version("ns", "agent", s), HTTPException),
            version,
        ),
        (
            "server.auth.path_is_whole",
            lambda s: path_is_whole(SimpleNamespace(scope={"path": s})),  # type: ignore[arg-type]
            st.from_regex(r"/[a-z0-9/._-]{0,40}", fullmatch=True),
        ),
        (
            "hub.site_signing.shape_problem (nonce)",
            lambda s: shape_problem(site_record(s), "f/1") is None,
            hex32,
        ),
    ]


def _refuses_a_line_break(
    label: str, takes: Callable[[str], bool], texts: st.SearchStrategy[str]
) -> Callable[[], None]:
    @settings(max_examples=25, deadline=None, derandomize=True, database=None)
    @given(texts)
    def holds(text: str) -> None:
        assert takes(text), (label, text)
        assert not takes(text + "\n"), (label, text)

    return holds


def test_a_validator_refuses_what_it_takes_with_a_line_break_after_it() -> None:
    """V(s) implies not V(s + "\\n"), through the validators themselves."""
    for label, takes, texts in _validators():
        _refuses_a_line_break(label, takes, texts)()


def test_the_checks_the_survey_named_refuse_a_line_break_after_a_good_value() -> None:
    """The sites the engineering survey named (W12), each with a value it takes and the same
    value with a line break after it, through the function that reads it where there is one."""
    from mendari.core import card
    from mendari.errors import MendariError
    from mendari.evals import monitoring
    from mendari.server import serving
    from mendari.server.limits import parse_rate
    from mendari.standards.fhir import link_target, stop_after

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
    ten_days = {"value": 10, "code": "d", "system": "http://unitsofmeasure.org"}
    assert stop_after("2024-01-01", ten_days) == "2024-01-11"
    assert stop_after("2024-01-01T08:00:00Z", ten_days) == "2024-01-11"
    assert stop_after("2024-01-01\n", ten_days) is None  # `(?:T|$)` took it as a whole day
