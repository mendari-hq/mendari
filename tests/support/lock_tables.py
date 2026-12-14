# SPDX-License-Identifier: Apache-2.0
"""Which tables the package writes under the chain's lock and which outside it, read from its
source (`ast`), never from a run: a run reaches only the branches its tests take
(`tests/test_lock_tables.py`, invariant W of notes/plans/e3-completion.md, section 2.7).

**A session** is a `with` block whose item calls a backend's `session(...)`, `atomic()` or
`unchained()`: **under the lock** when it says `exclusive=True`, **outside** it when it says
`exclusive=False` or is another kind (a plain session, a counter's, `atomic`, `unchained`), and
**both** when its `exclusive=` is a value; a `snapshot()` only reads. Its site is the
function the block is in (`module:qualified name`, as the lock's ratchet names sites).

**What a session writes** is read from its block and, transitively, from every function of the
package it calls: a `self.` method of its class, its bases or its package's classes; a method of
an attribute (`self.store._append(...)`, `self.a.b.f(...)`) in the class the source gives the
attribute (`self.store: AuditStore`, `self.store = store` for a parameter `store: AuditStore`,
`self.x = X(...)`), or in every class of the package that defines one of that name when the
source gives none; a method of a parameter its annotation names; a function of its module or one
it imports, at the module's top or in the calling function's own body. It reads each statement
the session runs (`.all(sql, ...)`, `.one(sql, ...)`)
whose text names `INSERT INTO t`, `UPDATE t ... SET` or `DELETE FROM t`, and each `Insert("t",
...)` it builds (the rows a `commit_with` writes). A statement's text is read where the source
spells it: a string, an f-string's words, a concatenation, a name bound to one in the function
or its module (or imported). A session opened inside a function it calls is a session of its
own, never the caller's. A table written outside the lock by a statement (`.all`, `.one`), rather
than by a `Write` its session sends with its `COMMIT` (`commit_with`), is noted by its site
(`Inventory.stated`): invariant W's (d) admits none.

**What it cannot read** is reported (`Inventory.unresolved`), each with the function it is in:
a statement whose text is not spelled in the source (a name bound more than once, or extended
with `+=`, is not); a write whose table is a value (`f"UPDATE {table} ..."`, `Insert(table,
...)`); and a call that hands the session (the `with` block's name, or a parameter annotated as
a `Session`) to a function the reader cannot name (`migration(db, found)`, a parameter's
callable; `store._unlisted(db)`, a local's method). A read whose table is a value is a read. A
lambda's body is read where it is written, as if it ran there.

**A store's migration** (the function its open is given as `migration=`) runs in the open's
transaction, under its exclusive lock: what it writes counts as written under the lock, by the
migration's own site (`Inventory.migrations`).

**A cycle of calls** (a function that calls one that calls it back) is read whole: what a
function writes is kept for later sessions only once nothing it read depends on a call still
open above it, so each function of a cycle is given the writes of the whole cycle, wherever a
session enters it.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

# What stands for a value the source does not spell, in a statement's text.
HOLE = "\x00"
# `INSERT INTO t`, `UPDATE [ONLY] t [[AS] alias] SET`, `DELETE FROM [ONLY] t`.
_WRITE = re.compile(
    r"\b(?:INSERT\s+INTO\s+(\S+)"
    r"|UPDATE\s+(?:ONLY\s+)?(\S+)(?:\s+(?:AS\s+)?(?!SET\b)[A-Za-z_][A-Za-z0-9_]*)?\s+SET\b"
    r"|DELETE\s+FROM\s+(?:ONLY\s+)?(\S+))",
    re.IGNORECASE,
)
_TABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# An annotation that names a session (`Session`, `_Session`, `PostgresSession`).
_SESSION_TYPE = re.compile(r"\b\w*Session\b")
SESSION_CALLS = ("session", "atomic", "unchained")
STATEMENT_CALLS = ("all", "one")
LOCKED, OUTSIDE = "locked", "outside"
EITHER = "either"  # a session whose `exclusive=` is a value: counted both ways


@dataclass(frozen=True)
class Function:
    module: str
    qualname: str
    node: ast.FunctionDef | ast.AsyncFunctionDef
    cls: str | None  # the class it is a method of

    @property
    def site(self) -> str:
        return f"{self.module}:{self.qualname}"


@dataclass
class Module:
    name: str
    tree: ast.Module
    imports: dict[str, tuple[str, str | None]] = field(default_factory=dict)  # alias -> (mod, attr)
    constants: dict[str, ast.expr] = field(default_factory=dict)
    extended: set[str] = field(default_factory=set)  # names `+=` changes at the module's top
    functions: dict[str, Function] = field(default_factory=dict)  # qualname -> function
    bases: dict[str, list[str]] = field(default_factory=dict)  # class -> its bases' names


@dataclass
class Inventory:
    """Each table, by where it is written: `tables[table][LOCKED]` the sites whose exclusive
    sessions write it, `[OUTSIDE]` the sites whose other sessions do; and what could not be
    read, as `(the function it is in, what)`."""

    tables: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    unresolved: set[tuple[str, str]] = field(default_factory=set)
    sessions: int = 0
    migrations: set[str] = field(default_factory=set)  # the stores' migrations, read as locked
    # table -> the sites whose sessions outside the lock write it by a statement (`.all`, `.one`),
    # not by a `Write` sent with the session's COMMIT: what invariant W's (d) admits none of.
    stated: dict[str, set[str]] = field(default_factory=dict)

    def both_ways(self) -> set[str]:
        """The tables written both under the lock and outside it."""
        return {t for t, where in self.tables.items() if where[LOCKED] and where[OUTSIDE]}

    def add(self, table: str, how: str, site: str) -> None:
        self.tables.setdefault(table, {LOCKED: set(), OUTSIDE: set()})[how].add(site)


def _module_name(root: Path, path: Path) -> str:
    parts = list(path.relative_to(root.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_relative(module: str, is_package: bool, level: int, name: str | None) -> str:
    base = module.split(".")
    if not is_package:
        base = base[:-1]
    if level > 1:
        base = base[: len(base) - (level - 1)]
    return ".".join(base + ([name] if name else []))


def load(root: Path) -> dict[str, Module]:
    """Every module of the package at `root` (its folder), parsed and indexed."""
    modules: dict[str, Module] = {}
    for path in sorted(root.rglob("*.py")):
        name = _module_name(root, path)
        module = Module(name, ast.parse(path.read_text(encoding="utf-8"), str(path)))
        is_package = path.name == "__init__.py"
        for node in _top_level(module.tree.body):
            if isinstance(node, ast.ImportFrom):
                source = (
                    _resolve_relative(name, is_package, node.level, node.module)
                    if node.level
                    else node.module or ""
                )
                for alias in node.names:
                    module.imports[alias.asname or alias.name] = (source, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    module.imports[alias.asname or alias.name.split(".")[0]] = (alias.name, None)
            elif isinstance(node, ast.Assign | ast.AnnAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name) and node.value is not None:
                        module.constants[target.id] = node.value
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                module.extended.add(node.target.id)

        _index(module, module.tree.body, "", None)
        modules[name] = module
    return modules


def _top_level(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """A module's statements, those of its top-level `if` blocks included (`if TYPE_CHECKING:`
    imports the classes an annotation names)."""
    for node in body:
        if isinstance(node, ast.If):
            yield from _top_level(node.body)
            yield from _top_level(node.orelse)
        else:
            yield node


def _index(module: Module, body: list[ast.stmt], prefix: str, cls: str | None) -> None:
    """Each function and class of `body`, by its qualified name."""
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            qualname = f"{prefix}{node.name}"
            module.functions[qualname] = Function(module.name, qualname, node, cls)
            _index(module, node.body, f"{qualname}.<locals>.", cls)
        elif isinstance(node, ast.ClassDef):
            qualname = f"{prefix}{node.name}"
            module.bases[qualname] = [ast.unparse(base) for base in node.bases]
            _index(module, node.body, f"{qualname}.", qualname)


class Reader:
    """The inventory of a package (`load`), read session by session."""

    def __init__(
        self,
        modules: dict[str, Module],
        package: str,
        spelled: Mapping[tuple[str, str], tuple[str, ...]] | None = None,
    ) -> None:
        self.modules = modules
        self.package = package
        # A write the source does not spell, by its function and what it reads as: the tables
        # its caller says it writes (still reported in `unresolved`, where they are named).
        self.spelled = dict(spelled or {})
        self._kept: dict[str, tuple[set[str], set[str], set[tuple[str, str]]]] = {}

    # -- names ---------------------------------------------------------------------------------

    def _lookup(self, module: Module, name: str, depth: int = 0) -> tuple[Module, str] | None:
        """Where `name`, as `module` sees it, is defined: (its module, its name there)."""
        if name in module.functions or name in module.constants or name in module.bases:
            return module, name
        if name in module.imports and depth < 5:
            source, attr = module.imports[name]
            target = self.modules.get(source)
            if target is not None and attr is not None:
                return self._lookup(target, attr, depth + 1)
        return None

    def _class(self, module: Module, name: str) -> tuple[Module, str] | None:
        found = self._lookup(module, name)
        if found is not None and found[1] in found[0].bases:
            return found
        return None

    def _method(self, module: Module, cls: str, name: str) -> list[Function]:
        """`self.name` in a method of `cls`: in the class or its bases; else in a class of the
        same package (a store's mixins call each other's methods through the class they make
        up together)."""
        seen: set[tuple[str, str]] = set()
        todo = [(module, cls)]
        while todo:
            where, klass = todo.pop()
            if (where.name, klass) in seen:
                continue
            seen.add((where.name, klass))
            found = where.functions.get(f"{klass}.{name}")
            if found is not None:
                return [found]
            for base in where.bases.get(klass, []):
                resolved = self._class(where, base)
                if resolved is not None:
                    todo.append(resolved)
        family = module.name.rsplit(".", 1)[0]
        return [
            function
            for other in self.modules.values()
            if other.name.rsplit(".", 1)[0] == family
            for qualname, function in other.functions.items()
            if function.cls is not None and qualname == f"{function.cls}.{name}"
        ]

    def callees(self, function: Function, call: ast.Call) -> list[Function]:
        """The functions of the package a call may run."""
        module = self.modules[function.module]
        func = call.func
        if isinstance(func, ast.Name):
            # A function defined in this one or one it is defined in, then the module's or an
            # imported one.
            scope = function.qualname
            while True:
                local = module.functions.get(f"{scope}.<locals>.{func.id}")
                if local is not None:
                    return [local]
                if ".<locals>." not in scope:
                    break
                scope = scope.rsplit(".<locals>.", 1)[0]
            found = self._lookup(module, func.id) or self._imported_here(function, func.id)
            if found is not None and found[1] in found[0].functions:
                return [found[0].functions[found[1]]]
            return []
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            receiver = func.value.id
            if receiver in ("self", "cls") and function.cls is not None:
                return self._method(module, function.cls, func.attr)
            source = module.imports.get(receiver)
            if source is not None:  # `import a.b as m` or `from a import b`: m.f, b.f
                named = source[0] if source[1] is None else f"{source[0]}.{source[1]}"
                target = self.modules.get(named)
                if target is not None and func.attr in target.functions:
                    return [target.functions[func.attr]]
                return []
            annotated = self._parameter_class(function, receiver)
            if annotated is not None:  # `def f(store: AuditStore)`: store.g
                return self._hierarchy_method(*annotated, func.attr)
            return []
        if isinstance(func, ast.Attribute) and _rooted_at_self(func.value):
            # `self.store._append(...)`, `self.a.b.f(...)`: by the attribute's class where the
            # source says it (an annotation, a parameter's, a class it is made from), else every
            # method of the package's classes with that name.
            owner = self._receiver_class(function, func.value)
            if owner is not None:
                return self._hierarchy_method(*owner, func.attr)
            return self._any_method(func.attr)
        return []

    def _imported_here(self, function: Function, name: str) -> tuple[Module, str] | None:
        """Where `name` is defined when the function imports it in its own body (`from
        mendari.hub.registry import record_event` inside a method)."""
        module = self.modules[function.module]
        is_package = any(other.startswith(f"{module.name}.") for other in self.modules)
        for node in ast.walk(function.node):
            if not isinstance(node, ast.ImportFrom):
                continue
            source = (
                _resolve_relative(module.name, is_package, node.level, node.module)
                if node.level
                else node.module or ""
            )
            for alias in node.names:
                if (alias.asname or alias.name) == name and source in self.modules:
                    return self._lookup(self.modules[source], alias.name)
        return None

    def _hierarchy_method(self, module: Module, cls: str, name: str) -> list[Function]:
        """`name` in `cls` or its bases (none when the class does not define it: one outside the
        package, or a method it inherits from one)."""
        seen: set[tuple[str, str]] = set()
        todo = [(module, cls)]
        while todo:
            where, klass = todo.pop()
            if (where.name, klass) in seen:
                continue
            seen.add((where.name, klass))
            found = where.functions.get(f"{klass}.{name}")
            if found is not None:
                return [found]
            for base in where.bases.get(klass, []):
                resolved = self._class(where, base)
                if resolved is not None:
                    todo.append(resolved)
        return []

    def _any_method(self, name: str) -> list[Function]:
        """Every method of the package's classes named `name`: a receiver whose class the source
        does not say may be any of them."""
        return [
            function
            for module in self.modules.values()
            for qualname, function in module.functions.items()
            if function.cls is not None and qualname == f"{function.cls}.{name}"
        ]

    def _receiver_class(self, function: Function, node: ast.expr) -> tuple[Module, str] | None:
        """The class of `self.a.b` (rooted at `self` or `cls`), as the source says it."""
        if isinstance(node, ast.Name):
            if function.cls is None:
                return None
            return self.modules[function.module], function.cls
        if not isinstance(node, ast.Attribute):
            return None
        owner = self._receiver_class(function, node.value)
        if owner is None:
            return None
        return self._attribute_class(*owner, node.attr)

    def _attribute_class(self, module: Module, cls: str, attr: str) -> tuple[Module, str] | None:
        """The class of `self.attr` in `cls` (or its bases): `self.attr: T = ...`, `attr: T` in
        the class's body, `self.attr = p` for a parameter `p: T`, or `self.attr = T(...)`."""
        seen: set[tuple[str, str]] = set()
        todo = [(module, cls)]
        while todo:
            where, klass = todo.pop()
            if (where.name, klass) in seen:
                continue
            seen.add((where.name, klass))
            for found in self._attribute_annotations(where, klass, attr):
                resolved = self._annotation_class(where, found)
                if resolved is not None:
                    return resolved
            for base in where.bases.get(klass, []):
                resolved = self._class(where, base)
                if resolved is not None:
                    todo.append(resolved)
        return None

    def _attribute_annotations(self, module: Module, cls: str, attr: str) -> Iterator[ast.expr]:
        """What names the class of `self.attr` in the body of `cls` and its methods."""
        for node in ast.walk(module.tree):
            if isinstance(node, ast.ClassDef) and node.name == cls.rsplit(".", 1)[-1]:
                for item in node.body:
                    if (
                        isinstance(item, ast.AnnAssign)
                        and isinstance(item.target, ast.Name)
                        and item.target.id == attr
                    ):
                        yield item.annotation
        for qualname, method in module.functions.items():
            if method.cls != cls or qualname != f"{cls}.{method.node.name}":
                continue
            for node in ast.walk(method.node):
                if isinstance(node, ast.AnnAssign) and _is_self_attr(node.target, attr):
                    yield node.annotation
                elif isinstance(node, ast.Assign) and any(
                    _is_self_attr(target, attr) for target in node.targets
                ):
                    if isinstance(node.value, ast.Name):
                        parameter = _parameter(method.node, node.value.id)
                        if parameter is not None and parameter.annotation is not None:
                            yield parameter.annotation
                    elif isinstance(node.value, ast.Call):
                        yield node.value.func

    def _parameter_class(self, function: Function, name: str) -> tuple[Module, str] | None:
        parameter = _parameter(function.node, name)
        if parameter is None or parameter.annotation is None:
            return None
        return self._annotation_class(self.modules[function.module], parameter.annotation)

    def _annotation_class(self, module: Module, node: ast.expr) -> tuple[Module, str] | None:
        """The package's class an annotation (or a constructor) names, if it names one."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):  # `T | None`
            return self._annotation_class(module, node.left) or self._annotation_class(
                module, node.right
            )
        if isinstance(node, ast.Subscript):  # `Optional[T]`
            return self._annotation_class(module, node.slice)
        if isinstance(node, ast.Name):
            return self._class(module, node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            source = module.imports.get(node.value.id)
            if source is not None:
                named = source[0] if source[1] is None else f"{source[0]}.{source[1]}"
                target = self.modules.get(named)
                if target is not None:
                    return self._class(target, node.attr)
        return None

    # -- a statement's text -------------------------------------------------------------------

    def text(self, function: Function, node: ast.expr, depth: int = 0) -> str | None:
        """A statement's text as the source spells it, `HOLE` for each value it does not; None
        when nothing of it is spelled."""
        if depth > 8:
            return None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant):
                    parts.append(str(value.value))
                else:
                    inner = (
                        self.text(function, value.value, depth + 1)
                        if isinstance(value, ast.FormattedValue)
                        else None
                    )
                    parts.append(HOLE if inner is None else inner)
            return "".join(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self.text(function, node.left, depth + 1)
            right = self.text(function, node.right, depth + 1)
            if left is None and right is None:
                return None
            return (HOLE if left is None else left) + (HOLE if right is None else right)
        if isinstance(node, ast.Name):
            if self._extended(function, node.id):
                return None  # its value is not one the source spells
            bound = self._local(function, node.id)
            if bound is not None:
                return self.text(function, bound, depth + 1)
            found = self._lookup(self.modules[function.module], node.id)
            if found is not None and found[1] in found[0].extended:
                return None
            if found is not None and found[1] in found[0].constants:
                owner = Function(found[0].name, "", function.node, None)
                return self.text(owner, found[0].constants[found[1]], depth + 1)
        return None

    def _local(self, function: Function, name: str) -> ast.expr | None:
        """The one value a name of the function is bound to, if it is bound once."""
        if not function.qualname:
            return None
        bound = [
            node.value
            for node in ast.walk(function.node)
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
        ]
        return bound[0] if len(bound) == 1 else None

    def _extended(self, function: Function, name: str) -> bool:
        """Whether the function changes a name of its own with `+=` (or another such operator)."""
        if not function.qualname:
            return False
        return any(
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            for node in ast.walk(function.node)
        )

    # -- what a function writes ---------------------------------------------------------------

    def _statements(self, body: Iterable[ast.stmt]) -> Iterator[ast.AST]:
        """Every node of `body`, but a nested session's block and a nested function's (a lambda's
        body is read, as if it ran where it is written)."""
        todo: list[ast.AST] = list(body)
        while todo:
            node = todo.pop()
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if isinstance(node, ast.With | ast.AsyncWith) and _session_kind(node) is not None:
                yield from (item.context_expr for item in node.items)
                continue
            yield node
            todo.extend(ast.iter_child_nodes(node))

    def writes(
        self,
        function: Function,
        body: Iterable[ast.stmt],
        stack: tuple[str, ...] = (),
        sessions: frozenset[str] = frozenset(),
    ) -> tuple[set[str], set[tuple[str, str]]]:
        """The tables `body` (of `function`) writes, and what it could not read, following the
        package's functions it calls; `sessions` names the session in it (beside the function's
        parameters annotated as one)."""
        tables, _, unresolved, _ = self._writes(function, body, stack, sessions)
        return tables, unresolved

    def writes_stated(
        self,
        function: Function,
        body: Iterable[ast.stmt],
        stack: tuple[str, ...] = (),
        sessions: frozenset[str] = frozenset(),
    ) -> tuple[set[str], set[str], set[tuple[str, str]]]:
        """`writes`, with the tables of them written by a statement (`.all`, `.one`)."""
        tables, stated, unresolved, _ = self._writes(function, body, stack, sessions)
        return tables, stated, unresolved

    def _writes(
        self,
        function: Function,
        body: Iterable[ast.stmt],
        stack: tuple[str, ...],
        sessions: frozenset[str],
    ) -> tuple[set[str], set[str], set[tuple[str, str]], int]:
        """`writes_stated`, and the lowest place in `stack` of a call it skipped because that
        call was still open (`len(stack) + 1` when it skipped none): what it found is whole only
        once that call ends."""
        tables: set[str] = set()
        stated: set[str] = set()
        unresolved: set[tuple[str, str]] = set()
        here = (*stack, function.site)
        low = len(here)
        sessions = sessions | _session_parameters(function.node)
        for node in self._statements(body):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if isinstance(func, ast.Attribute) and name in STATEMENT_CALLS and node.args:
                text = self.text(function, node.args[0])
                if text is None:
                    unresolved.add((function.site, f"a statement: {ast.unparse(node.args[0])}"))
                else:
                    for table in _written(text):
                        if table == HOLE:
                            what = f"a write: {_clip(text)}"
                            unresolved.add((function.site, what))
                            tables.update(self.spelled.get((function.site, what), ()))
                        else:
                            tables.add(table)
                            stated.add(table)
                continue
            if name in ("Insert", "Update", "Delete"):
                first = node.args[0] if node.args else _keyword(node, "table")
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    tables.add(first.value)
                else:
                    named = "?" if first is None else ast.unparse(first)
                    what = f"{name}({named}, ...)"
                    unresolved.add((function.site, what))
                    tables.update(self.spelled.get((function.site, what), ()))
            callees = self.callees(function, node)
            if not callees and _hands_over(node, sessions):
                unresolved.add((function.site, f"a call: {ast.unparse(func)}"))
            for callee in callees:
                if callee.site in here:
                    low = min(low, here.index(callee.site))
                    continue
                more, said, unread, below = self._function_writes(callee, here)
                tables |= more
                stated |= said
                unresolved |= unread
                low = min(low, below)
        return tables, stated, unresolved, low

    def _function_writes(
        self, function: Function, stack: tuple[str, ...]
    ) -> tuple[set[str], set[str], set[tuple[str, str]], int]:
        """What a function the package calls writes. It is kept for every later call only when
        nothing in it waited on a call still open above it (a cycle's head reads the whole
        cycle; a member reached inside it, with its head still open, is read again later)."""
        kept = self._kept.get(function.site)
        if kept is not None:
            return kept[0], kept[1], kept[2], len(stack) + 1
        tables, stated, unresolved, low = self._writes(
            function, function.node.body, stack, frozenset()
        )
        if low >= len(stack):  # nothing open above it: whole
            self._kept[function.site] = (tables, stated, unresolved)
        return tables, stated, unresolved, low

    def inventory(self) -> Inventory:
        found = Inventory()
        for module in self.modules.values():
            if not module.name.startswith(self.package):
                continue
            for function in module.functions.values():
                for node in ast.walk(function.node):
                    if not isinstance(node, ast.With | ast.AsyncWith):
                        continue
                    if _owner(function.node, node) is not function.node:
                        continue  # a nested function's: read as its own
                    how = _session_kind(node)
                    if how is None or how == "snapshot":
                        continue
                    found.sessions += 1
                    tables, stated, unresolved = self.writes_stated(
                        function, node.body, (function.site,), _targets(node)
                    )
                    for table in tables:
                        for side in (LOCKED, OUTSIDE) if how == EITHER else (how,):
                            found.add(table, side, function.site)
                    if how in (OUTSIDE, EITHER):
                        for table in stated:
                            found.stated.setdefault(table, set()).add(function.site)
                    found.unresolved |= unresolved
                self._migrations(found, module, function)
        return found

    def _migrations(self, found: Inventory, module: Module, function: Function) -> None:
        """A store's migration (`migration=_migrate`, given to its open) runs in the open's
        transaction, under its exclusive lock, as does the callback it gives `AfterDDL`.
        What either writes is written under the lock, by the function's own site."""
        for node in ast.walk(function.node):
            if not isinstance(node, ast.Call):
                continue
            given = _keyword(node, "migration")
            if isinstance(node.func, ast.Name) and node.func.id == "AfterDDL":
                given = node.args[0] if node.args else _keyword(node, "finish")
            if not isinstance(given, ast.Name):
                continue
            named = self._lookup(module, given.id)
            if named is None or named[1] not in named[0].functions:
                continue  # a parameter handed on: read where it is named
            migration = named[0].functions[named[1]]
            tables, unresolved = self.writes(migration, migration.node.body, (migration.site,))
            for table in tables:
                found.add(table, LOCKED, migration.site)
            found.unresolved |= unresolved
            found.migrations.add(migration.site)


def _owner(root: ast.AST, target: ast.AST) -> ast.AST | None:
    """The innermost function of `root` (itself included) that holds `target`."""
    best: ast.AST | None = None

    def visit(node: ast.AST, owner: ast.AST) -> None:
        nonlocal best
        if node is target:
            best = owner
            return
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else owner
            visit(child, inner)

    visit(root, root)
    return best


def _rooted_at_self(node: ast.expr) -> bool:
    """`self.a`, `self.a.b`, ...: an attribute chain from `self` or `cls`."""
    while isinstance(node, ast.Attribute):
        node = node.value
        if isinstance(node, ast.Name):
            return node.id in ("self", "cls")
    return False


def _is_self_attr(node: ast.expr, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id in ("self", "cls")
    )


def _parameter(node: ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> ast.arg | None:
    arguments = node.args
    every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    return next((argument for argument in every if argument.arg == name), None)


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _session_parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """The parameters of a function annotated as a session."""
    arguments = node.args
    every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    return frozenset(
        argument.arg
        for argument in every
        if argument.annotation is not None
        and _SESSION_TYPE.search(ast.unparse(argument.annotation))
    )


def _targets(node: ast.With | ast.AsyncWith) -> frozenset[str]:
    """The names a `with` block binds (`as db`)."""
    return frozenset(
        target.id
        for item in node.items
        if item.optional_vars is not None
        for target in ast.walk(item.optional_vars)
        if isinstance(target, ast.Name)
    )


def _hands_over(call: ast.Call, sessions: frozenset[str]) -> bool:
    """Whether a call passes one of `sessions` as an argument."""
    values = [*call.args, *(k.value for k in call.keywords)]
    names = [value.value if isinstance(value, ast.Starred) else value for value in values]
    return any(isinstance(name, ast.Name) and name.id in sessions for name in names)


def _session_kind(node: ast.With | ast.AsyncWith) -> str | None:
    """LOCKED, OUTSIDE, EITHER or "snapshot" for a session's block; None for any other `with`.
    A session whose `exclusive=` is not a literal is EITHER: its writes count both ways, so
    that a table it writes is one invariant W must say how it holds for."""
    for item in node.items:
        call = item.context_expr
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
            continue
        if call.func.attr == "snapshot":
            return "snapshot"
        if call.func.attr not in SESSION_CALLS:
            continue
        if call.func.attr != "session":
            return OUTSIDE
        exclusive = next((k.value for k in call.keywords if k.arg == "exclusive"), None)
        if isinstance(exclusive, ast.Constant) and exclusive.value is True:
            return LOCKED
        if isinstance(exclusive, ast.Constant) and exclusive.value is False:
            return OUTSIDE
        return EITHER  # not spelled: it may be either
    return None


def _written(text: str) -> list[str]:
    """The tables a statement's text writes; `HOLE` for one it names by a value."""
    tables = []
    for found in _WRITE.findall(text):
        name = next(part for part in found if part)
        if name.upper() == "SET":  # `ON CONFLICT ... DO UPDATE SET`: the insert's own table
            continue
        match = _TABLE.match(name)
        tables.append(HOLE if HOLE in name or match is None else match.group(0).lower())
    return tables


def _clip(text: str) -> str:
    return " ".join(text.replace(HOLE, "{...}").split())[:80]


def read_package(
    root: Path,
    package: str = "mendari",
    spelled: Mapping[tuple[str, str], tuple[str, ...]] | None = None,
) -> Inventory:
    """The inventory of the package whose folder is `root`; `spelled`, the tables of writes
    whose table is chosen at run time (`Reader.spelled`)."""
    return Reader(load(root), package, spelled).inventory()
