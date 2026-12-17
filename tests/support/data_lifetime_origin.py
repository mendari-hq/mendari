# SPDX-License-Identifier: Apache-2.0
"""What the product's own code can put in a column, read from its source.

For each insert and update the package holds, the expression given to each column is followed
back through the names, the rows and the functions it comes from. It is proved to hold no text
only where it ends, on every path, in what the engine makes for itself: a constant of the code,
a time or a day, a digest, a random id, a number. Anything else ends the proof: a parameter of a
function anyone may call, a value read from a row, a call that is not followed, a dict or a list
handed to code that may change it. A statement that is not read ends the proof of every column
its table has, and one whose table is not known that of every table its module may name
(`COMPUTED`), or of all of them. The answer is then "not proved", never "no text".

What a proof does not say: that the database holds what the code sends (a hand, an older
release), or that a digest or an id names nobody. It takes the annotation `datetime` or `date`
at its word, which mypy holds, and does not look for code that hides a write (`getattr(db,
"Insert")`, `setattr`, a statement put together from pieces of words)."""

from __future__ import annotations

import ast
import functools
import hashlib
import importlib.util
import json
import re
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from mendari.core import idempotency
from tests.support import data_lifetime as lifetime
from tests.support import data_lifetime_writes as interception
from tests.support import writer_pin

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
# What gives a time or a day as an object, and what gives a running hash.
_INSTANTS = {
    f"datetime.{name}"
    for name in ("datetime.now", "datetime.fromisoformat", "date.today", "date.fromisoformat")
}
_HASHES = {"hashlib.sha256", "hmac.new"}
_WRITERS = {"mendari.core.db.Insert": "Insert", "mendari.core.db.Update": "Update"}
# Statements whose table the code works out, by module: the tables each can name. None of these
# tables' columns may be proved from the source, since a write to one may not have been read. A
# module that is not here may name any table.
COMPUTED: dict[str, frozenset[str]] = {
    # The writers of `Insert` and `Update`, which are read where they are made.
    "mendari.core.db": frozenset(),
    "mendari.core.idempotency": frozenset(
        {*idempotency.ENGINE_TABLES, *idempotency.REGISTRY_TABLES}
    ),
    "mendari.core.log.integrator": frozenset({
        "log_leaves", "log_tiles", "log_heads", "log_walked", "settings",
        "hub_log_leaves", "hub_log_tiles", "hub_log_heads", "hub_log_walked", "hub_meta",
    }),
    "mendari.core.log.walked": frozenset({"log_walked", "hub_log_walked"}),
    "mendari.standards.audit_fhir": frozenset(),  # FHIR's code for a change, not a statement
}  # fmt: skip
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
    text: str
    tree: ast.Module
    imports: dict[str, str] = field(default_factory=dict)
    constants: dict[str, list[ast.expr | None]] = field(default_factory=lambda: defaultdict(list))
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = field(default_factory=dict)


@dataclass(frozen=True)
class Site:
    """One statement's value for one column, or None where its value is not found. `scope` is
    where that value is read, which need not be where the statement is."""

    table: str
    column: str
    value: ast.expr | None
    scope: Scope
    where: str
    # The function or method the statement is in, the outermost, or the module's name for it.
    part: str = ""


class NotRead(Exception):
    """An expression this reader does not follow."""


def module(name: str, text: str) -> Module:
    """One module's source, read."""
    read = Module(name, text, ast.parse(text))
    for node in ast.walk(read.tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                read.imports[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                read.imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Global):
            for each in node.names:
                read.constants[each].append(None)
    for node in read.tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            read.functions[node.name] = node
    _gather(read.tree, read.constants)
    return read


@functools.cache
def modules() -> dict[str, Module]:
    found = {}
    for path in sorted((SOURCE / "mendari").rglob("*.py")):
        name = ".".join(path.relative_to(SOURCE).with_suffix("").parts).removesuffix(".__init__")
        found[name] = module(name, path.read_text(encoding="utf-8"))
    for each in found.values():  # a name one module sets on another
        for node in ast.walk(each.tree):
            if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
                owner = each.imports.get(_dotted(node.value), "")
                if owner in found:
                    found[owner].constants[node.attr].append(None)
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
    _gather(function, found)
    return found


def _gather(body: ast.AST, found: dict[str, list[ast.expr | None]]) -> None:
    """Every value the code of a function, or of a module outside its functions, gives a name."""
    for node in _own(body):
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
        elif isinstance(node, ast.MatchMapping) and node.rest:
            found[node.rest].append(None)
        elif isinstance(node, ast.Global | ast.Nonlocal):
            for name in node.names:
                found[name].append(None)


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
    is not one of a list the code writes out: `if name not in NAMES: raise`, and nothing else
    under the `if`."""
    if not scope.functions or _bindings(scope.functions[-1]).get(name) != [None]:
        return False
    for step in scope.functions[-1].body:
        if name not in _names(step):
            continue
        if not (isinstance(step, ast.If) and [type(s) for s in step.body] == [ast.Raise]):
            return False
        match step.test:
            case ast.Compare(left=ast.Name(id=left), ops=[ast.NotIn()], comparators=[names]) if (
                left == name
            ):
                try:
                    return bool(_texts(names, scope))
                except NotRead:
                    return False
        return False
    return False


def _made(node: ast.expr, scope: Scope, what: Callable[[ast.expr, Scope], bool]) -> bool:
    """Whether `what` holds of an expression, or of every value the name it is has."""
    if not isinstance(node, ast.Name):
        return what(node, scope)
    values = _values(node.id, scope)
    return bool(values) and all(v is not None and what(v, at) for v, at in values)


def _hash(node: ast.expr, scope: Scope) -> bool:
    return isinstance(node, ast.Call) and _full(node.func, scope) in _HASHES


def _instant(node: ast.expr, scope: Scope, depth: int = 0) -> bool:
    """Whether an expression is a time or a day: made by the clock or the `datetime` module,
    moved by an interval, or what an annotation says is one."""
    if depth > _DEPTH:
        return False
    if isinstance(node, ast.Name):
        if any(_dated(node.id, function, scope) for function in scope.functions[-1:]):
            return _bindings(scope.functions[-1])[node.id] == [None]
        values = _values(node.id, scope)
        return bool(values) and all(
            v is not None and _instant(v, at, depth + 1) for v, at in values
        )
    if isinstance(node, ast.IfExp):
        return all(_instant(each, scope, depth + 1) for each in (node.body, node.orelse))
    if isinstance(node, ast.BinOp):
        return _instant(node.left, scope, depth + 1)
    if not isinstance(node, ast.Call):
        return False
    full = _full(node.func, scope)
    if full in _INSTANTS:
        return True
    if (followed := _function(full)) is not None:
        return _is_date(followed[0].returns, followed[1])
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in {"astimezone", "date", "replace"}
        and _instant(node.func.value, scope, depth + 1)
    )


def _dated(name: str, function: ast.FunctionDef | ast.AsyncFunctionDef, scope: Scope) -> bool:
    a = function.args
    return any(
        p.arg == name and _is_date(p.annotation, scope)
        for p in (*a.posonlyargs, *a.args, *a.kwonlyargs)
    )


def _is_date(annotation: ast.expr | None, scope: Scope) -> bool:
    return annotation is not None and _full(annotation, Scope(scope.module)) in {
        "datetime.datetime",
        "datetime.date",
    }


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
    if isinstance(node.func, ast.Attribute):
        if node.func.attr == "isoformat" and _instant(node.func.value, scope):
            return frozenset({"time"})
        if node.func.attr == "hexdigest" and _made(node.func.value, scope, _hash):
            return frozenset({"digest"})
    followed = _function(full)
    if followed is None:
        return None
    function, inner = followed
    if any(isinstance(n, ast.Yield | ast.YieldFrom) for n in _own(function)):
        return None
    if any(_full(d, Scope(inner.module)) not in _PLAIN for d in function.decorator_list):
        return None  # the answer is the decorator's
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


# Decorators that leave a function's answer as it is.
_PLAIN = {"functools.cache"}
# What a call or a method reads a dict or a list for, and leaves it as it was.
_READERS = {"tuple", "list", "len", "sorted", "set", "dict", "bool", "any", "all", "zip", "str"}
_READERS |= {"enumerate", "isinstance", "json.dumps", "mendari.hub.opening.laid", *_WRITERS}
# Methods of the stores that chain what they are given as JSON, and change nothing in it.
_CHAINS = {"_append", "_append_many"}
_READS = {"values", "items", "keys", "get", "copy", "index", "count"}


@functools.cache
def _parents(function: ast.AST) -> dict[ast.AST, ast.AST]:
    return {c: node for node in ast.walk(function) for c in ast.iter_child_nodes(node)}


def _steady(name: str, scope: Scope, depth: int = 0) -> None:
    """Refuse a dict or a list that anything but a known reader is handed, or that is changed
    where it is named. One of a module's own is refused whole: any module may change it."""
    if not scope.functions or depth > 4:
        raise NotRead(f"{name} may change")
    function = scope.functions[-1]
    for node, parent in _parents(function).items():
        if not (isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load)):
            continue
        above = _parents(function).get(parent)
        given: ast.AST = node
        while isinstance(parent, ast.Tuple | ast.List):  # handed on inside another, as it is
            assert above is not None  # the function itself is above it
            given, parent, above = parent, above, _parents(function).get(above)
        if isinstance(parent, ast.Attribute):
            # An append is one of its rows (`_appended`).
            called = isinstance(above, ast.Call) and above.func is parent
            if called and parent.attr in {*_READS, "append"}:
                continue
        elif isinstance(parent, ast.Subscript):
            if parent.value is given and isinstance(parent.ctx, ast.Load):
                continue
        elif isinstance(parent, ast.Call | ast.keyword):
            call = above if isinstance(parent, ast.keyword) else parent
            assert isinstance(call, ast.Call)
            if _reads(call, given, parent, scope, depth):
                continue
        elif isinstance(parent, ast.Return) or (
            given is node
            and (
                isinstance(parent, _LOOKS)
                or (isinstance(parent, ast.Dict) and _copied(parent, node))
            )
        ):
            continue
        raise NotRead(f"{name} may change")


# Where a name stands and nothing can change it: a test, a loop, a comparison, a text, a copy
# by `*`.
_LOOKS = (
    ast.If, ast.IfExp, ast.UnaryOp, ast.Compare, ast.For, ast.comprehension,
    ast.FormattedValue, ast.Starred,
)  # fmt: skip


def _copied(written: ast.Dict, node: ast.expr) -> bool:
    """Whether a dict takes another's members (`**node`), not the other itself."""
    return all(k is None for k, v in zip(written.keys, written.values, strict=True) if v is node)


@functools.cache
def _named() -> dict[str, list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, Scope, bool]]]:
    """Every function and method of the package by its last name, and whether it is a method."""
    found = defaultdict(list)
    for each in modules().values():
        for node in ast.walk(each.tree):
            for inner in ast.iter_child_nodes(node):
                if isinstance(inner, ast.FunctionDef | ast.AsyncFunctionDef):
                    kept = (inner, Scope(each.name, (inner,)), isinstance(node, ast.ClassDef))
                    found[inner.name].append(kept)
    return found


def _reads(call: ast.Call, given: ast.AST, parent: ast.AST, scope: Scope, depth: int) -> bool:
    """Whether a call only reads what it is given: it is a known reader, or whatever function
    or method of the package it may be takes it as what cannot be changed (`Mapping`, which
    mypy holds), or leaves it steady in its own code."""
    full = _full(call.func, scope)
    if full in _READERS:
        return isinstance(given, ast.Name)
    if isinstance(call.func, ast.Attribute) and call.func.attr in _CHAINS:
        return True
    followed = _function(full)
    if followed is not None:
        targets = [(*followed, False)]
    elif isinstance(call.func, ast.Attribute):
        targets = _named().get(call.func.attr, [])
    else:
        targets = []
    for function, inner, method in targets:
        if isinstance(parent, ast.keyword):
            name = parent.arg
        else:
            names = [p.arg for p in (*function.args.posonlyargs, *function.args.args)][method:]
            at = next(n for n, each in enumerate(call.args) if each is given)
            starred = any(isinstance(each, ast.Starred) for each in call.args[:at])
            name = names[at] if at < len(names) and not starred else None
        if name is None or name not in _parameters(function):
            return False
        if not _fixed(name, function):
            if followed is None or not isinstance(given, ast.Name):
                return False
            _steady(name, inner, depth + 1)
    return bool(targets)


def _fixed(name: str, function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether a parameter's annotation lets its function change nothing in it."""
    a = function.args
    for p in (*a.posonlyargs, *a.args, *a.kwonlyargs):
        if p.arg == name and p.annotation is not None:
            said = _names(p.annotation)
            return bool(said & {"Mapping", "Sequence"}) and said <= _UNCHANGED
    return False


_UNCHANGED = {"Mapping", "Sequence", "Any", "str", "int", "float", "bool", "tuple", "bytes"}
Entries = dict[str, list[tuple[ast.expr, Scope]]]


def _entries(node: ast.expr, scope: Scope) -> Entries:
    """The members of a dict written out in the code, in their order, each with every value it
    may have. One that may change after it was written out is not read (`_steady`)."""
    if isinstance(node, ast.Name):
        value, where = _sole(node.id, scope)
        _steady(node.id, where)
        return _entries(value, where)
    if isinstance(node, ast.IfExp):
        either = _entries(node.body, scope)
        for name, given in _entries(node.orelse, scope).items():
            either[name] = [*either.get(name, ()), *given]
        return either
    if not isinstance(node, ast.Dict):
        raise NotRead("a row that is not written out")
    entries: Entries = {}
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
        value, where = _sole(node.id, scope)
        if not isinstance(value, ast.Tuple):  # any other may be changed, or is a tuple of one
            _steady(node.id, where)
        return _texts(value, where)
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
        if not isinstance(value, ast.Tuple):
            _steady(node.id, where)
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


def _written(call: ast.Call, scope: Scope) -> str:
    """`Insert` or `Update` where a call makes one, under whatever name it was imported."""
    return _WRITERS.get(_full(call.func, scope), "")


def _write(call: ast.Call, scope: Scope, where: str, columns_of: dict[str, set[str]]) -> list[Site]:
    """An `Insert` or an `Update`. Where its rows are not read, each column it names is there
    with no value, and where its columns or its conflict are not, every column of its table."""
    updates = _written(call, scope) == "Update"
    try:
        table = _text(_argument(call, 0, "table"), scope)
    except NotRead:
        return [Site("*", "*", None, scope, where)]
    if table not in columns_of:
        raise ValueError(f"a write to no known table at {where}")
    unread = [Site(table, c, None, scope, where) for c in sorted(columns_of[table])]
    rows = None
    try:
        if any(keyword.arg is None for keyword in call.keywords):
            raise NotRead("members given whole")
        met = [] if updates else _conflict(call, table, scope, where)
        if not updates and len(call.args) > 1 and isinstance(call.args[1], ast.Starred):
            columns, rows = _laid(call.args[1].value, scope)
        else:
            columns = _texts(_argument(call, 2 if updates else 1, "columns"), scope)
    except NotRead:
        return unread
    if rows is None:
        try:
            key = _texts(_argument(call, 1, "key"), scope) if updates else ()
            rows = []
            for row in _rows(_argument(call, 3 if updates else 2, "rows"), scope):
                if len(row) < len(key) + len(columns):
                    raise NotRead("a row of another width")
                rows.append(row[len(key) : len(key) + len(columns)])
        except NotRead:
            return [*met, *(Site(table, c, None, scope, where) for c in columns)]
    return met + [
        Site(table, c, value, at, where)
        for row in rows
        for c, (value, at) in zip(columns, row, strict=True)
    ]


def _conflict(call: ast.Call, table: str, scope: Scope, where: str) -> list[Site]:
    """What an insert sets where its row is there already, but for the value it brought to the
    same column or the one the row has: a literal, or None for anything else."""
    laid = len(call.args) > 1 and isinstance(call.args[1], ast.Starred)
    if len(call.args) > (2 if laid else 3) or any(k.arg == "then" for k in call.keywords):
        text = _sql(_argument(call, 2 if laid else 3, "then"), scope)
    else:
        return []
    if "\x00" in text:
        raise NotRead("a conflict")
    _, setting = interception._before(text, "SET")
    setting, _ = interception._before(setting, "WHERE", "RETURNING")
    found = []
    for assignment in writer_pin._split(setting) if setting else ():
        column, _, given = (part.strip() for part in assignment.partition("="))
        if not re.fullmatch(r"\w+", column):
            raise NotRead("a conflict")
        if given.lower() in (f"excluded.{column}", f"{table}.{column}"):
            continue
        literal = interception._TEXT.fullmatch(given) or interception._NUMBER.fullmatch(given)
        value = ast.Constant(given) if literal or given.upper() == "NULL" else None
        found.append(Site(table, column, value, scope, where))
    return found


# A write as SQL may spell it, and the name after it, or a NUL where the code works it out.
_INTO = r"\b(?:(?:INSERT|REPLACE)(?:\s+OR\s+\w+)?|MERGE)\s+INTO\s+"
_ONTO = r"\bUPDATE\s+(?:OR\s+\w+\s+)?(?:ONLY\s+)?"
_NAME = r"(?:[\"\[`]?\w+[\"\]`]?\.)?[\"\[`]?(\w+)"
_VERBS = (
    re.compile(_INTO + _NAME, re.I),
    re.compile(_ONTO + _NAME + r"[\"\]`]?(?:\s+(?:AS\s+)?\w+)?\s+SET\b", re.I),
    re.compile(_ONTO + _NAME),  # the rest of it may be elsewhere. In capitals: prose updates too
)
_WORKED_OUT = r"[\"\[`]?(?:$|\x00|\{|%)"
_COMPUTED = (
    re.compile(_INTO + _WORKED_OUT, re.I),
    re.compile(_ONTO + _WORKED_OUT),
    re.compile(_ONTO + r"\x00\S*\s+SET\b", re.I),
    re.compile(r"\b(?:(?:INSERT|REPLACE|MERGE)(?:\s+INTO)?|(?<!FOR )UPDATE)\s*(?:$|\x00)"),
)


def _sql(node: ast.expr, scope: Scope) -> str:
    """A statement's text, each part the code works out left as a NUL."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else "\x00"
    if isinstance(node, ast.JoinedStr):
        return "".join(_sql(v, scope) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _sql(node.left, scope) + _sql(node.right, scope)
    if isinstance(node, ast.FormattedValue):
        return _sql(node.value, scope)
    if isinstance(node, ast.Name):
        try:
            return _sql(*_sole(node.id, scope))
        except (NotRead, RecursionError):
            return "\x00"
    return "\x00"


def _run(
    call: ast.Call, scope: Scope, where: str, columns_of: dict[str, set[str]]
) -> list[Site] | None:
    """A statement written out in the call that runs it, with its parameters beside it."""
    if len(call.args) != 2 or not isinstance(call.args[0], ast.Constant | ast.JoinedStr):
        return None
    sql = _sql(call.args[0], scope)
    if not any(verb.search(sql) for verb in _VERBS):
        return None
    try:
        cells = _row(call.args[1], scope)
        sent = interception.statement(sql, cells, lambda _: frozenset())
    except (NotRead, StopIteration, RuntimeError, ValueError):
        return None
    if sql.count("?") != len(cells):
        return None
    found = []
    for each in sent:
        if each.table not in columns_of:
            return None  # a word before the table (`UPDATE OR IGNORE t`), or its schema
        for column, values in each.given.items():
            for value in values:
                node, at = value if isinstance(value, tuple) else (ast.Constant(value), scope)
                found.append(Site(each.table, column, node, at, where))
    return found


def _statement(
    node: ast.expr, scope: Scope, where: str, columns_of: dict[str, set[str]]
) -> list[Site]:
    """A statement whose parameters are not read: any column of its table, with no value. One
    whose table the code works out is there as `*`."""
    sql = _sql(node, scope)
    found = [Site("*", "*", None, scope, where)] if any(c.search(sql) for c in _COMPUTED) else []
    for table in {t.lower() for verb in _VERBS for t in verb.findall(sql)}:
        found += [Site(table, c, None, scope, where) for c in sorted(columns_of.get(table, ()))]
    return found


def _told(tree: ast.AST) -> set[ast.AST]:
    """Where a class's name says a type and makes nothing: an annotation, `isinstance`."""
    types: list[ast.AST | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.arg | ast.AnnAssign):
            types.append(node.annotation)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            types.append(node.returns)
        elif isinstance(node, ast.Call) and _dotted(node.func) == "isinstance":
            types += node.args[1:]
    return {inner for each in types if each is not None for inner in ast.walk(each)}


def _escapes(node: ast.AST, scope: Scope) -> bool:
    """Whether `Insert` or `Update` is taken as a value, or one made is copied with other rows:
    what is then written is not read."""
    if isinstance(node, ast.Name | ast.Attribute):
        return _full(node, scope) in _WRITERS
    return (
        isinstance(node, ast.Call)
        and _full(node.func, scope) == "dataclasses.replace"
        and any(k.arg in (None, "table", "columns", "rows", "then") for k in node.keywords)
    )


@functools.cache
def sites() -> tuple[Site, ...]:
    """Every value the package's inserts and updates give a column."""
    columns_of: dict[str, set[str]] = defaultdict(set)
    for table, column in lifetime.checked(lifetime.read()):
        columns_of[table].add(column)
    found: list[Site] = []

    def visit(node: ast.AST, around: Scope, told: set[ast.AST], part: str) -> None:
        for child in ast.iter_child_nodes(node):
            inside, within = around, part
            if isinstance(child, _DEFINES):
                if not around.functions:
                    within = f"{part}.{child.name}"
                if not isinstance(child, ast.ClassDef):
                    inside = Scope(around.module, (*around.functions, child))
            elif part == around.module and isinstance(child, ast.Assign | ast.AnnAssign):
                named = child.targets[0] if isinstance(child, ast.Assign) else child.target
                within = f"{part}.{min(_names(named), default='')}"
            where = f"{around.module}:{getattr(child, 'lineno', 0)}"
            read: list[Site] | None = None
            deeper = True
            if isinstance(child, ast.Call) and _written(child, around):
                read = _write(child, around, where, columns_of)
                told = told | {child.func}
            elif (
                isinstance(child, ast.Call)
                and (read := _run(child, around, where, columns_of)) is not None
            ):
                deeper = False
            elif isinstance(child, ast.Call) and _dotted(child.func).endswith(".stage"):
                read = _staged(child, around, where, columns_of)
            elif child not in told and _escapes(child, around):
                read = [Site("*", "*", None, around, where)]
            elif isinstance(child, ast.Constant | ast.JoinedStr | ast.BinOp):
                read = _statement(child, around, where, columns_of)
                deeper = not isinstance(child, ast.JoinedStr)
            found.extend(replace(site, part=within) for site in read or ())
            if deeper:
                visit(child, inside, told, within)

    for name, each in modules().items():
        visit(each.tree, Scope(name), _told(each.tree), name)
    return tuple(found)


_DEFINES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _staged(
    call: ast.Call, scope: Scope, where: str, columns_of: dict[str, set[str]]
) -> list[Site]:
    """Rows a session lays out to write later (`Session.stage`): their values are not read."""
    try:
        table = _text(_argument(call, 0, "table"), scope)
    except NotRead:
        return [Site("*", "*", None, scope, where)]
    return [Site(table, c, None, scope, where) for c in sorted(columns_of.get(table, ()))]


# -- the code a review rests on -------------------------------------------------------------


@functools.cache
def _mutants() -> Any:
    """`scripts/check_mutants.py`, whose records rest on code as a review does."""
    spec = importlib.util.spec_from_file_location(
        "data_lifetime_code", SOURCE.parent / "scripts" / "check_mutants.py"
    )
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = loaded  # its dataclasses look their own module up by name
    spec.loader.exec_module(loaded)
    return loaded


@functools.cache
def _parts(name: str) -> dict[str, Any]:
    return dict(_mutants().parts_of(modules()[name].text, name))


def _part(part: str) -> tuple[str, list[ast.AST]]:
    """The module of one function, class or name, and its nodes."""
    owner = part
    while owner and owner not in modules():
        owner = owner.rpartition(".")[0]
    if not owner or part not in _parts(owner):
        raise ValueError(f"no code named {part}")
    nodes = _parts(owner)[part][1]
    return owner, nodes if isinstance(nodes, list) else [nodes]


@functools.cache
def _code(part: str) -> str:
    """A part's code as plain text, its docstrings, comments and layout left out."""
    shape, bare = _mutants()._shape, _mutants()._without_docstrings
    return json.dumps([part, [shape(bare(node)) for node in _part(part)[1]]])


@functools.cache
def _writers() -> dict[lifetime.Key, frozenset[str]]:
    """The code that writes each column: every statement that names it, and every one that may
    (its table is worked out in a module that may name this one)."""
    found: dict[lifetime.Key, set[str]] = defaultdict(set)
    tables: dict[str, set[str]] = defaultdict(set)
    for site in sites():
        if site.table != "*":
            found[site.table, site.column].add(site.part)
        for table in COMPUTED.get(site.scope.module, ()) if site.table == "*" else ():
            tables[table].add(site.part)
    for table, column in lifetime.checked(lifetime.read()):
        found[table, column] |= tables[table]
    return {key: frozenset(parts) for key, parts in found.items()}


def _constants(part: str) -> set[str]:
    """The names bound at a module's level that a part's code reads: a list of columns, a
    statement, the words a guard allows."""
    owner, nodes = _part(part)
    home = modules()[owner]
    found = set()
    for each in nodes:
        for name in _names(each):
            full = home.imports.get(name, f"{owner}.{name}")
            module = full.rpartition(".")[0]
            if module in modules() and _parts(module).get(full, ("",))[0] == "name":
                found.add(full)
    return found - {part}


def rests_on(key: lifetime.Key, through: Iterable[str] = ()) -> list[str]:
    """The code a review of a column rests on: what writes it, the functions the review names
    (`through`: where the value comes from), and the module-level names all of it reads."""
    parts = {*_writers().get(key, ()), *through}
    return sorted(parts.union(*(_constants(part) for part in parts)))


def code(key: lifetime.Key, through: Iterable[str] = ()) -> str:
    """A short hash of all a review rests on. It changes with what that code does, not with
    its comments or layout."""
    digest = hashlib.sha256("\n".join(_code(part) for part in rests_on(key, through)).encode())
    return digest.hexdigest()[:12]


def proved() -> dict[lifetime.Key, Kinds]:
    """The columns every write of the package gives only what the engine makes for itself."""
    by_column: dict[lifetime.Key, list[Site]] = defaultdict(list)
    unread: set[str] = set()
    for site in sites():
        if site.table != "*":
            by_column[site.table, site.column].append(site)
        elif site.scope.module not in COMPUTED:
            return {}
        else:
            unread |= COMPUTED[site.scope.module]
    found = {}
    for key, each in by_column.items():
        kinds = _each([(s.value, s.scope) for s in each if s.value is not None])
        if kinds is not None and key[0] not in unread and all(s.value is not None for s in each):
            found[key] = kinds
    return found
