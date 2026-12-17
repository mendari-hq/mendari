# SPDX-License-Identifier: Apache-2.0
"""What the product's own code can put in a column, read from its source.

For each insert and update the package holds, the expression given to each column is followed
back through the names, the rows and the functions it comes from. It is proved to hold no text
only where it ends, on every path, in what the engine makes for itself: a constant of the code,
a time or a day, a digest, a random id, a number. Anything else ends the proof: a parameter of a
function anyone may call, a value read from a row, a call that is not followed, a statement that
is not read. The answer is then "not proved", never "no text".

What a proof does not say: that the database holds what the code sends (a hand, an older
release), or that a digest or an id names nobody."""

from __future__ import annotations

import ast
import functools
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from tests.support import data_lifetime as lifetime
from tests.support import data_lifetime_writes as interception

SOURCE = Path(__file__).resolve().parents[2] / "src"
Kinds = frozenset[str]
# What the engine makes for itself, by the full name of what makes it.
MADE = {
    "secrets.token_hex": "id",
    "mendari.core.ids.token_hex": "id",
    "mendari.core.ids.uuid4": "id",
    "uuid.uuid4": "id",
    "mendari.core.clock.utc_iso": "time",
    "mendari.core.clock.chain_now": "time",
    "mendari.core.clock.epoch_ms": "number",
    "mendari.core.clock.epoch_s": "number",
    "len": "number",
    "int": "number",
    "float": "number",
    "bool": "number",
}
# A method's answer whatever it is called on: only a time has the first, only a hash the second.
METHODS = {"isoformat": "time", "hexdigest": "digest"}
_DEPTH = 24
# Nodes that give a local name a value this reader does not look at.
_NAMED = (
    ast.ExceptHandler,
    ast.MatchAs,
    ast.MatchStar,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)


@dataclass(frozen=True)
class Scope:
    """Where a name is looked up: a module, and the functions around the expression, outermost
    first."""

    module: str
    functions: tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...] = ()


@dataclass
class Module:
    name: str
    tree: ast.Module
    imports: dict[str, str] = field(default_factory=dict)
    constants: dict[str, list[ast.expr | None]] = field(default_factory=lambda: defaultdict(list))
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = field(default_factory=dict)


@dataclass(frozen=True)
class Site:
    """One statement's value for one column, or None where its value is not found."""

    table: str
    column: str
    value: ast.expr | None
    scope: Scope
    where: str


class NotRead(Exception):
    """An expression this reader does not follow."""


@functools.cache
def modules() -> dict[str, Module]:
    found = {}
    for path in sorted((SOURCE / "mendari").rglob("*.py")):
        name = ".".join(path.relative_to(SOURCE).with_suffix("").parts).removesuffix(".__init__")
        module = Module(name, ast.parse(path.read_text()))
        for node in ast.walk(module.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    module.imports[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    module.imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        for node in module.tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                module.functions[node.name] = node
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    _bind(module.constants, target, node.value)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                _bind(module.constants, node.target, node.value)
        found[name] = module
    return found


def _own(function: ast.AST) -> Iterable[ast.AST]:
    """The nodes of one function, a nested function's left out."""
    waiting = list(ast.iter_child_nodes(function))
    while waiting:
        node = waiting.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            waiting.extend(ast.iter_child_nodes(node))


def _names(target: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    a = function.args
    extra = [x for x in (a.vararg, a.kwarg) if x is not None]
    return {p.arg for p in (*a.posonlyargs, *a.args, *a.kwonlyargs, *extra)}


@functools.cache
def _bindings(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> dict[str, list[ast.expr | None]]:
    """Every value each local name is given. None stands for one that is not read here: a
    parameter, a loop's item, a part of a tuple, an `except ... as`."""
    found: dict[str, list[ast.expr | None]] = defaultdict(list)
    for name in _parameters(function):
        found[name].append(None)
    for node in _own(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _bind(found, target, node.value)
        elif isinstance(node, ast.AnnAssign | ast.NamedExpr):
            if node.value is not None:
                _bind(found, node.target, node.value)
        elif isinstance(node, ast.AugAssign | ast.For | ast.AsyncFor | ast.comprehension):
            _bind(found, node.target, None)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            _bind(found, node.optional_vars, None)
        elif isinstance(node, _NAMED):
            if node.name:
                found[node.name].append(None)
        elif isinstance(node, ast.Global | ast.Nonlocal):
            for name in node.names:
                found[name].append(None)
    return found


def _bind(
    found: dict[str, list[ast.expr | None]], target: ast.expr, value: ast.expr | None
) -> None:
    if isinstance(target, ast.Name):
        found[target.id].append(value)
    elif isinstance(target, ast.Tuple | ast.List):
        parts: list[ast.expr | None] = [None] * len(target.elts)
        if (
            isinstance(value, ast.Tuple)
            and len(value.elts) == len(target.elts)
            and not any(isinstance(e, ast.Starred) for e in (*value.elts, *target.elts))
        ):
            parts = list(value.elts)
        for each, part in zip(target.elts, parts, strict=True):
            _bind(found, each.value if isinstance(each, ast.Starred) else each, part)
    # An item set on a local dict is read where the dict is (`_entries`).


def _sole(name: str, scope: Scope) -> tuple[ast.expr, Scope]:
    """The one value a name has, for a row, a list of columns or a table."""
    values = _values(name, scope)
    if len(values) != 1 or values[0][0] is None:
        raise NotRead(name)
    return values[0][0], values[0][1]


def _values(name: str, scope: Scope) -> list[tuple[ast.expr | None, Scope]]:
    for depth in range(len(scope.functions), 0, -1):
        bound = _bindings(scope.functions[depth - 1])
        if name in bound:
            inner = Scope(scope.module, scope.functions[:depth])
            return [(value, inner) for value in bound[name]]
    module = modules()[scope.module]
    if name in module.constants:
        return [(value, Scope(scope.module)) for value in module.constants[name]]
    owner, _, last = module.imports.get(name, "").rpartition(".")
    if owner in modules():
        return _values(last, Scope(owner)) if last != name or owner != scope.module else []
    return []


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f"{inner}.{node.attr}" if inner else ""
    return ""


def _full(node: ast.expr, scope: Scope) -> str:
    """A called name as the module that defines it spells it."""
    first, dot, rest = _dotted(node).partition(".")
    if any(first in _bindings(f) for f in scope.functions):
        return ""
    module = modules()[scope.module]
    if first in module.imports:
        return module.imports[first] + dot + rest
    return first + dot + rest if first not in module.functions else f"{module.name}.{first}"


def _function(full: str) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, Scope] | None:
    seen = set()
    while full not in seen:
        seen.add(full)
        owner, _, name = full.rpartition(".")
        module = modules().get(owner)
        if module is None:
            return None
        if name in module.functions:
            function = module.functions[name]
            return function, Scope(owner, (function,))
        full = module.imports.get(name, full)
    return None


def proof(node: ast.expr | None, scope: Scope, depth: int = 0) -> Kinds | None:
    """What an expression can only be (`id`, `time`, `digest`, `number`, `constant`), or None
    where it is not proved."""
    if node is None or depth > _DEPTH:
        return None
    if isinstance(node, ast.Constant):
        return frozenset({"constant"})
    if isinstance(node, ast.IfExp):
        return _all([node.body, node.orelse], scope, depth)
    if isinstance(node, ast.BoolOp):
        return _all(node.values, scope, depth)
    if isinstance(node, ast.Compare) or (
        isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not)
    ):
        return frozenset({"number"})
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _all([node.left, node.right], scope, depth)
    if isinstance(node, ast.JoinedStr):
        parts = [v.value if isinstance(v, ast.FormattedValue) else v for v in node.values]
        return _all(parts, scope, depth)
    if isinstance(node, ast.Name):
        values = _values(node.id, scope)
        if not values:
            return None
        if _listed(node.id, scope):
            return frozenset({"constant"})
        kinds: Kinds = frozenset()
        for value, where in values:
            each = proof(value, where, depth + 1)
            if each is None:
                return None
            kinds |= each
        return kinds
    if isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Slice):
            whole = proof(node.value, scope, depth + 1)  # a part of a digest is an id
            return whole and frozenset({"id" if kind == "digest" else kind for kind in whole})
        return _item(node, scope, depth)
    if isinstance(node, ast.Attribute):
        # `uuid4().hex` is the id itself.
        return proof(node.value, scope, depth + 1) if node.attr == "hex" else None
    if isinstance(node, ast.Call):
        return _call(node, scope, depth)
    return None


def _listed(name: str, scope: Scope) -> bool:
    """Whether a function refuses, before anything else it does with the name, a parameter that
    is not one of a list the code writes out: `if name not in NAMES: raise`."""
    if not scope.functions or _bindings(scope.functions[-1]).get(name) != [None]:
        return False
    for step in scope.functions[-1].body:
        if not (isinstance(step, ast.If) and isinstance(step.body[-1], ast.Raise)):
            continue
        test = step.test
        if (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == name
            and isinstance(test.ops[0], ast.NotIn)
        ):
            try:
                return bool(_texts(test.comparators[0], scope))
            except NotRead:
                return False
    return False


def _all(nodes: Iterable[ast.expr], scope: Scope, depth: int) -> Kinds | None:
    kinds: Kinds = frozenset()
    for node in nodes:
        each = proof(node, scope, depth + 1)
        if each is None:
            return None
        kinds |= each
    return kinds


def _call(node: ast.Call, scope: Scope, depth: int) -> Kinds | None:
    full = _full(node.func, scope)
    if full in MADE:
        return frozenset({MADE[full]})
    if full in ("str", "min", "max") and node.args and not node.keywords:
        return _all(node.args, scope, depth)
    if isinstance(node.func, ast.Attribute) and node.func.attr in METHODS:
        return frozenset({METHODS[node.func.attr]})
    followed = _function(full)
    if followed is None:
        return None
    function, inner = followed
    if any(isinstance(n, ast.Yield | ast.YieldFrom) for n in _own(function)):
        return None
    answers = [n.value for n in _own(function) if isinstance(n, ast.Return)]
    if not answers or any(a is None for a in answers):
        return None
    return _all([a for a in answers if a is not None], inner, depth)


def _item(node: ast.Subscript, scope: Scope, depth: int) -> Kinds | None:
    if not (
        isinstance(node.value, ast.Name)
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    ):
        return None
    try:
        entries = _entries(node.value, scope)
    except NotRead:
        return None
    given = entries.get(node.slice.value)
    if not given:
        return None
    return _each(given, depth)


def _each(given: Iterable[tuple[ast.expr, Scope]], depth: int = 0) -> Kinds | None:
    kinds: Kinds = frozenset()
    for value, where in given:
        each = proof(value, where, depth + 1)
        if each is None:
            return None
        kinds |= each
    return kinds


Entries = dict[str, list[tuple[ast.expr, Scope]]]


def _entries(node: ast.expr, scope: Scope) -> Entries:
    """The members of a dict written out in the code, in their order, each with every value it
    may have. One changed after it was written out is not read. One handed to a function that
    changes it is not noticed."""
    if isinstance(node, ast.Name):
        value, where = _sole(node.id, scope)
        entries = _entries(value, where)
        for function in where.functions:
            for each in ast.walk(function):
                if (
                    isinstance(each, ast.Attribute)
                    and each.attr in {"update", "setdefault", "pop", "popitem", "clear"}
                    and _dotted(each.value) == node.id
                ):
                    raise NotRead(node.id)
                if not (isinstance(each, ast.Subscript) and _dotted(each.value) == node.id):
                    continue
                if not isinstance(each.ctx, ast.Load):
                    raise NotRead(node.id)
        return entries
    if isinstance(node, ast.IfExp):
        either = _entries(node.body, scope)
        for name, given in _entries(node.orelse, scope).items():
            either[name] = [*either.get(name, ()), *given]
        return either
    if not isinstance(node, ast.Dict):
        raise NotRead("a row that is not written out")
    entries = {}
    for key, value in zip(node.keys, node.values, strict=True):
        if key is None:
            for name, given in _entries(value, scope).items():
                # The member it may replace stays: which of two applies is not known here.
                entries[name] = [*entries.get(name, ()), *given]
        elif isinstance(key, ast.Constant) and isinstance(key.value, str):
            entries[key.value] = [(value, scope)]
        else:
            raise NotRead("a row with a computed column")
    return entries


def _texts(node: ast.expr, scope: Scope) -> tuple[str, ...]:
    """A list of column names the code writes out."""
    if isinstance(node, ast.Name):
        return _texts(*_sole(node.id, scope))
    if isinstance(node, ast.Tuple | ast.List):
        names: list[str] = []
        for each in node.elts:
            if isinstance(each, ast.Starred):
                names += _texts(each.value, scope)
            elif isinstance(each, ast.Constant) and isinstance(each.value, str):
                names.append(each.value)
            else:
                names.append(_text(each, scope))
        return tuple(names)
    if isinstance(node, ast.Call) and _dotted(node.func) == "tuple" and len(node.args) == 1:
        return tuple(_entries(node.args[0], scope))
    raise NotRead("columns")


def _text(node: ast.expr, scope: Scope) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return _text(*_sole(node.id, scope))
    raise NotRead("a table")


Row = list[tuple[ast.expr, Scope]]


def _rows(node: ast.expr, scope: Scope) -> list[Row]:
    if isinstance(node, ast.Name):
        value, where = _sole(node.id, scope)
        added = _appended(node.id, where)
        if isinstance(value, ast.List) and not value.elts:
            if not added:
                raise NotRead("rows gathered elsewhere")
            return [_row(each, where) for each in added]
        return [*_rows(value, where), *(_row(each, where) for each in added)]
    if isinstance(node, ast.Tuple | ast.List):
        if not node.elts:
            raise NotRead("no row")
        return [_row(each, scope) for each in node.elts]
    if isinstance(node, ast.Call) and _dotted(node.func) in {"tuple", "list"} and node.args:
        return _rows(node.args[0], scope)
    if isinstance(node, ast.GeneratorExp | ast.ListComp):
        return [_row(node.elt, scope)]
    raise NotRead("rows")


def _appended(name: str, scope: Scope) -> list[ast.expr]:
    """What a function appends to a list of its own."""
    added = []
    for function in scope.functions:
        for each in ast.walk(function):
            if not (
                isinstance(each, ast.Call)
                and isinstance(each.func, ast.Attribute)
                and _dotted(each.func.value) == name
            ):
                continue
            if each.func.attr == "append" and len(each.args) == 1:
                added.append(each.args[0])
            elif each.func.attr in {"extend", "insert"}:
                raise NotRead(name)
    return added


def _row(node: ast.expr, scope: Scope) -> Row:
    if isinstance(node, ast.Name):
        return _row(*_sole(node.id, scope))
    if isinstance(node, ast.Tuple):
        cells: Row = []
        for each in node.elts:
            if isinstance(each, ast.Starred):
                cells += _spread(each.value, scope)
            else:
                cells.append((each, scope))
        return cells
    return _spread(node, scope)


def _spread(node: ast.expr, scope: Scope) -> Row:
    """`d.values()`, or a tuple made of them."""
    if isinstance(node, ast.Call) and _dotted(node.func) == "tuple" and len(node.args) == 1:
        return _spread(node.args[0], scope)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "values"
        and not node.args
    ):
        return [_only(given) for given in _entries(node.func.value, scope).values()]
    if isinstance(node, ast.Name | ast.Tuple):
        return _row(node, scope)
    raise NotRead("a row")


def _only(given: list[tuple[ast.expr, Scope]]) -> tuple[ast.expr, Scope]:
    if len(given) != 1:
        raise NotRead("a member with two values")
    return given[0]


def _laid(node: ast.expr, scope: Scope) -> tuple[tuple[str, ...], list[Row]]:
    """`*laid(row, ...)`: each row's columns and values, from the dict that is the row."""
    if not (isinstance(node, ast.Call) and _dotted(node.func) == "laid"):
        raise NotRead("a starred argument")
    columns: tuple[str, ...] = ()
    rows = []
    for each in node.args:
        entries = _entries(each, scope)
        columns = tuple(entries)
        rows.append([_only(given) for given in entries.values()])
    return columns, rows


def _argument(call: ast.Call, at: int, name: str) -> ast.expr:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    if at < len(call.args):
        return call.args[at]
    raise NotRead(name)


def _write(call: ast.Call, scope: Scope, where: str, columns_of: dict[str, set[str]]) -> list[Site]:
    """An `Insert` or an `Update`. Where its rows are not read, each column it names is there
    with no value, and where its columns are not, every column of its table."""
    updates = _dotted(call.func).rpartition(".")[2] == "Update"
    try:
        table = _text(call.args[0], scope)
    except (NotRead, IndexError):
        return [Site("*", "*", None, scope, where)]
    if table not in columns_of:
        raise ValueError(f"a write to no known table at {where}")
    try:
        if not updates and len(call.args) > 1 and isinstance(call.args[1], ast.Starred):
            columns, rows = _laid(call.args[1].value, scope)
        else:
            columns = _texts(_argument(call, 2 if updates else 1, "columns"), scope)
            rows = None
    except NotRead:
        return [Site(table, c, None, scope, where) for c in sorted(columns_of[table])]
    if rows is None:
        try:
            key = _texts(_argument(call, 1, "key"), scope) if updates else ()
            rows = []
            for row in _rows(_argument(call, 3 if updates else 2, "rows"), scope):
                if len(row) < len(key) + len(columns):
                    raise NotRead("a row of another width")
                rows.append(row[len(key) : len(key) + len(columns)])
        except NotRead:
            return [Site(table, c, None, scope, where) for c in columns]
    return [
        Site(table, c, value, at, where)
        for row in rows
        for c, (value, at) in zip(columns, row, strict=True)
    ]


_VERB = re.compile(r"\b(?:INSERT\s+INTO|UPDATE)\s+(\w+)\s*(?:\(|\bSET\b)")
_COMPUTED = re.compile(r"\b(?:INSERT\s+INTO|UPDATE)\s+(?:$|\x00)")


def _sql(node: ast.expr, scope: Scope) -> str:
    """A statement's text, each part the code works out left as a NUL."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else ""
    if isinstance(node, ast.JoinedStr):
        return "".join(_sql(v, scope) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        try:
            return _text(node.value, scope)
        except NotRead:
            return "\x00"
    return "\x00"


def _run(call: ast.Call, scope: Scope, where: str) -> list[Site] | None:
    """A statement written out in the call that runs it, with its parameters beside it."""
    if len(call.args) != 2 or not isinstance(call.args[0], ast.Constant | ast.JoinedStr):
        return None
    sql = _sql(call.args[0], scope)
    if _VERB.search(sql) is None:
        return None
    try:
        given = [value for value, _ in _row(call.args[1], scope)]
        sent = interception.statement(sql, given, lambda _: frozenset())
    except (NotRead, StopIteration, RuntimeError, ValueError):
        return None
    if sum(s.count("?") for s in [sql]) != len(given):
        return None
    found = []
    for each in sent:
        for column, values in each.given.items():
            for value in values:
                node = value if isinstance(value, ast.expr) else ast.Constant(value)
                found.append(Site(each.table, column, node, scope, where))
    return found


def _statement(
    node: ast.expr, scope: Scope, where: str, columns_of: dict[str, set[str]]
) -> list[Site]:
    """A statement whose parameters are not read: any column of its table, with no value. One
    whose table the code works out is there as `*`."""
    sql = _sql(node, scope)
    found = [Site("*", "*", None, scope, where)] if _COMPUTED.search(sql) else []
    for table in _VERB.findall(sql):
        found += [Site(table, c, None, scope, where) for c in sorted(columns_of.get(table, ()))]
    return found


@functools.cache
def sites() -> tuple[Site, ...]:
    """Every value the package's inserts and updates give a column."""
    columns_of: dict[str, set[str]] = defaultdict(set)
    for table, column in lifetime.checked(lifetime.read()):
        columns_of[table].add(column)
    found: list[Site] = []

    def visit(node: ast.AST, module: str, around: Scope) -> None:
        for child in ast.iter_child_nodes(node):
            inside = around
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inside = Scope(module, (*around.functions, child))
            where = f"{module}:{getattr(child, 'lineno', 0)}"
            if isinstance(child, ast.Call) and _dotted(child.func).rpartition(".")[2] in (
                "Insert",
                "Update",
            ):
                found.extend(_write(child, around, where, columns_of))
            elif isinstance(child, ast.Call) and (read := _run(child, around, where)) is not None:
                found.extend(read)
                continue
            elif isinstance(child, ast.Constant | ast.JoinedStr):
                found.extend(_statement(child, around, where, columns_of))
                if isinstance(child, ast.JoinedStr):
                    continue
            visit(child, module, inside)

    for name, module in modules().items():
        visit(module.tree, name, Scope(name))
    return tuple(found)


def proved() -> dict[lifetime.Key, Kinds]:
    """The columns every write of the package gives only what the engine makes for itself."""
    by_column: dict[lifetime.Key, list[Site]] = defaultdict(list)
    for site in sites():
        by_column[site.table, site.column].append(site)
    found = {}
    for key, each in by_column.items():
        kinds = _each([(s.value, s.scope) for s in each if s.value is not None])
        if kinds is not None and all(s.value is not None for s in each):
            found[key] = kinds
    return found
