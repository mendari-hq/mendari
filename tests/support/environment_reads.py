# SPDX-License-Identifier: Apache-2.0
"""Every environment setting the package reads, found in its source (for
`tests/test_secret_settings.py`).

The source of `src/mendari` is parsed, never imported. A read is a call of `os.environ.get`,
`os.environ.pop`, `os.environ.setdefault` or `os.getenv`, an `os.environ[...]` subscript, a
`... in os.environ` test, or the same on a mapping named `environ` (a parameter whose default is
`os.environ`); `environ` and `getenv` imported from `os` are read by whatever name they are
given. A read's name is resolved when it is a string, a module's constant, a constant imported
from another module of the package, or `module.CONSTANT`.

A name built at run time (a helper's parameter, `prefix + suffix`, a loop's variable) cannot be:
such a read is a dynamic site, named `module:function`. Each name it is given is traced
(`_Tracer`): the argument of every call of the helper in the package, its default, the items of
the tuple or list a loop goes over, and a local variable's values. What cannot be traced is said
(`Scan.untraced`), never passed over, so a helper given a new name is seen wherever it is called.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "mendari"
# What a setting's name looks like: capitals, digits and underscores (`CI` too). Used only to
# find the names a module spells out, so a word in capitals that names no setting is harmless.
SETTING_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
_ENVIRON_METHODS = frozenset({"get", "pop", "setdefault"})


@dataclass
class Module:
    name: str
    path: Path
    tree: ast.Module
    constants: dict[str, str] = field(default_factory=dict)
    imported: dict[str, tuple[str, str]] = field(default_factory=dict)  # alias: (module, name)
    modules: dict[str, str] = field(default_factory=dict)  # alias: module
    environs: set[str] = field(default_factory=lambda: {"environ"})  # names of `os.environ`
    getenvs: set[str] = field(default_factory=set)  # names of `os.getenv`


@dataclass
class Scan:
    """What the package's source reads: each resolved name with the modules that read it, each
    dynamic site with the line of each read, every name each dynamic site is given, the lines at
    which what it is given cannot be traced, and every string constant shaped as a setting."""

    reads: dict[str, set[str]]
    dynamic: dict[str, list[int]]
    given: dict[str, set[str]]
    untraced: dict[str, set[str]]  # site: each place, `module:line`
    spelled: dict[str, set[str]]


def _module_name(path: Path, package: Path) -> str:
    parts = list(path.relative_to(package.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _modules(package: Path) -> dict[str, Module]:
    found = {}
    for path in sorted(package.rglob("*.py")):
        name = _module_name(path, package)
        found[name] = Module(name, path, ast.parse(path.read_text(encoding="utf-8")))
    for module in found.values():
        for node in module.tree.body:
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            value = getattr(node, "value", None)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                for target in targets:
                    if isinstance(target, ast.Name):
                        module.constants[target.id] = value.value
        home = module.name if module.path.name == "__init__.py" else module.name.rpartition(".")[0]
        for each in ast.walk(module.tree):
            if isinstance(each, ast.ImportFrom):
                base = each.module or ""
                if base == "os" and not each.level:
                    for alias in each.names:
                        if alias.name == "environ":
                            module.environs.add(alias.asname or alias.name)
                        elif alias.name == "getenv":
                            module.getenvs.add(alias.asname or alias.name)
                if each.level:
                    parts = home.split(".")
                    parts = parts[: len(parts) - (each.level - 1)]
                    base = ".".join([*parts, *([base] if base else [])])
                for alias in each.names:
                    full = f"{base}.{alias.name}"
                    if full in found:
                        module.modules[alias.asname or alias.name] = full
                    elif base in found:
                        module.imported[alias.asname or alias.name] = (base, alias.name)
            elif isinstance(each, ast.Import):
                for alias in each.names:
                    if alias.name in found:
                        module.modules[alias.asname or alias.name] = alias.name
    return found


def _resolve(
    modules: dict[str, Module], module: Module, node: ast.expr, depth: int = 0
) -> str | None:
    if depth > 8:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in module.constants:
            return module.constants[node.id]
        if node.id in module.imported:
            source, name = module.imported[node.id]
            return _resolve(modules, modules[source], ast.Name(name), depth + 1)
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in module.modules
    ):
        target = modules[module.modules[node.value.id]]
        return _resolve(modules, target, ast.Name(node.attr), depth + 1)
    return None


def _is_environ(module: Module, node: ast.expr) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id in module.environs
    )


def _read_name(module: Module, node: ast.AST) -> ast.expr | None:
    """The expression a read names, where `node` is a read of the environment."""
    if isinstance(node, ast.Call):
        called = node.func
        named = node.args[0] if node.args else _keyword(node, "key")
        if isinstance(called, ast.Attribute):
            if called.attr in _ENVIRON_METHODS and _is_environ(module, called.value):
                return named
            if called.attr == "getenv":
                return named
        if isinstance(called, ast.Name) and called.id in module.getenvs:
            return named
    if isinstance(node, ast.Subscript) and _is_environ(module, node.value):
        return node.slice
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.In, ast.NotIn))
        and _is_environ(module, node.comparators[0])
    ):
        return node.left
    return None


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((each.value for each in call.keywords if each.arg == name), None)


Function = ast.FunctionDef | ast.AsyncFunctionDef
Chain = tuple[
    ast.ClassDef | Function, ...
]  # the classes and functions a node is in, outermost first


def _scopes(tree: ast.Module) -> Iterator[tuple[Chain, ast.AST]]:
    """Each node with the chain of what it is in (empty outside every function)."""

    def visit(node: ast.AST, chain: Chain) -> Iterator[tuple[Chain, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            inner = chain
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = (*chain, child)
            yield inner, child
            yield from visit(child, inner)

    yield from visit(tree, ())


class _Tracer:
    """The strings an expression of a function can be, followed through the package's source."""

    def __init__(self, modules: dict[str, Module]) -> None:
        self.modules = modules
        self.nodes = {name: list(_scopes(module.tree)) for name, module in modules.items()}
        # Each use of a name, by the name: what a helper's calls are looked up in.
        self.uses: dict[str, list[tuple[Module, Chain, ast.expr]]] = {}
        for name, nodes in self.nodes.items():
            for chain, node in nodes:
                used = node.func if isinstance(node, ast.Call) else node
                called = getattr(used, "id", None) or getattr(used, "attr", None)
                if called is not None and isinstance(node, (ast.Name, ast.Attribute, ast.Call)):
                    self.uses.setdefault(called, []).append((modules[name], chain, node))
        self.inside: dict[ast.AST, list[ast.AST]] = {}
        self.untraced: set[str] = set()
        self.seen: set[tuple[str, int, str]] = set()

    def lost(self, module: Module, node: ast.expr) -> set[str]:
        self.untraced.add(f"{module.name}:{node.lineno}")
        return set()

    def strings(self, module: Module, chain: Chain, node: ast.expr) -> set[str]:
        """Every string `node` can be."""
        resolved = _resolve(self.modules, module, node)
        if isinstance(node, ast.Name):
            local = self.bound(module, chain, node, items=False)
            if local is not None:
                return local
        if resolved is not None:
            return {resolved}
        if isinstance(node, ast.IfExp):
            return self.strings(module, chain, node.body) | self.strings(module, chain, node.orelse)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self.strings(module, chain, node.left)
            right = self.strings(module, chain, node.right)
            return {a + b for a in left for b in right}
        return self.lost(module, node)

    def items(
        self, module: Module, chain: Chain, node: ast.expr, at: int | None = None
    ) -> set[str]:
        """Every string an item of the sequence `node` can be (`at`: that place of each item)."""
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            found: set[str] = set()
            for each in node.elts:
                if at is None:
                    found |= self.strings(module, chain, each)
                elif isinstance(each, (ast.Tuple, ast.List)) and at < len(each.elts):
                    found |= self.strings(module, chain, each.elts[at])
                else:
                    found |= self.lost(module, each)
            return found
        if isinstance(node, ast.IfExp):
            return self.items(module, chain, node.body, at) | self.items(
                module, chain, node.orelse, at
            )
        if isinstance(node, ast.Name) and at is None:
            local = self.bound(module, chain, node, items=True)
            if local is not None:
                return local
            home = self.home(module, node.id)
            if home is not None:
                owner, name = home
                for stated in owner.tree.body:
                    if isinstance(stated, (ast.Assign, ast.AnnAssign)) and stated.value:
                        targets = (
                            stated.targets if isinstance(stated, ast.Assign) else [stated.target]
                        )
                        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                            return self.items(owner, (), stated.value)
        return self.lost(module, node)

    def bound(
        self, module: Module, chain: Chain, node: ast.Name, *, items: bool
    ) -> set[str] | None:
        """What the function's own name `node` can be, from the innermost function that binds it
        (a parameter, a loop's variable, an assignment); None where no function does."""
        for depth in range(len(chain), 0, -1):
            function = chain[depth - 1]
            if isinstance(function, ast.ClassDef):
                continue
            around = chain[:depth]
            key = (module.name, function.lineno, node.id)
            if key in self.seen:
                return set()  # already followed: a name that only leads back to itself
            self.seen.add(key)
            try:
                found = self.in_function(module, around, function, node, items=items)
            finally:
                self.seen.discard(key)
            if found is not None:
                return found
        return None

    def in_function(
        self, module: Module, chain: Chain, function: Function, node: ast.Name, *, items: bool
    ) -> set[str] | None:
        follow = self.items if items else self.strings
        found: set[str] = set()
        binds = False
        arguments = function.args
        every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        if any(each.arg == node.id for each in every):
            binds = True
            for owner, around, value in self.arguments(module, chain, function, node):
                found |= follow(owner, around, value)
        for each in self.within(function):
            if isinstance(each, (ast.For, ast.AsyncFor, ast.comprehension)):
                target = each.target
                if isinstance(target, ast.Name) and target.id == node.id:
                    binds = True
                    found |= (
                        self.lost(module, node) if items else self.items(module, chain, each.iter)
                    )
                elif isinstance(target, ast.Tuple):
                    for at, part in enumerate(target.elts):
                        if isinstance(part, ast.Name) and part.id == node.id:
                            binds = True
                            found |= self.items(module, chain, each.iter, at)
            elif isinstance(each, ast.Name) and each.id == node.id:
                if isinstance(each.ctx, ast.Store):
                    binds = True  # each way to be stored is followed, here or by `stored`
            elif isinstance(each, ast.Call) and isinstance(each.func, ast.Attribute):
                held = each.func.value
                if items and isinstance(held, ast.Name) and held.id == node.id and each.args:
                    if each.func.attr == "append":
                        found |= self.strings(module, chain, each.args[0])
                    elif each.func.attr in ("extend", "insert", "add", "update"):
                        found |= self.lost(module, each)
        for value in self.stored(module, function, node):
            found |= follow(module, chain, value)
        return found if binds else None

    def within(self, function: Function) -> list[ast.AST]:
        if function not in self.inside:
            self.inside[function] = list(ast.walk(function))
        return self.inside[function]

    def stored(self, module: Module, function: Function, node: ast.Name) -> Iterator[ast.expr]:
        """Each value assigned to `node`'s name in the function; what it is assigned any other
        way than `name = value` is said to be lost."""
        for each in self.within(function):
            if isinstance(each, ast.Assign):
                for target in each.targets:
                    if isinstance(target, ast.Name) and target.id == node.id:
                        yield each.value
                    elif isinstance(target, (ast.Tuple, ast.List)) and any(
                        isinstance(part, ast.Name) and part.id == node.id for part in target.elts
                    ):
                        self.lost(module, each.value)
            elif isinstance(each, (ast.AnnAssign, ast.NamedExpr)):
                if isinstance(each.target, ast.Name) and each.target.id == node.id and each.value:
                    yield each.value
            elif (
                isinstance(each, ast.AugAssign)
                and isinstance(each.target, ast.Name)
                and each.target.id == node.id
            ):
                self.lost(module, each.value)

    def home(self, module: Module, name: str, depth: int = 0) -> tuple[Module, str] | None:
        """The module a name is from, through the package's imports."""
        if name in module.imported and depth < 8:
            source, original = module.imported[name]
            return self.home(self.modules[source], original, depth + 1)
        return module, name

    def arguments(
        self, module: Module, chain: Chain, function: Function, parameter: ast.Name
    ) -> Iterator[tuple[Module, Chain, ast.expr]]:
        """What every call of `function` in the package gives its parameter, its default where a
        call gives none, and each place the function is used otherwise than by a call, lost."""
        arguments = function.args
        positional = [each.arg for each in (*arguments.posonlyargs, *arguments.args)]
        last = positional[len(positional) - len(arguments.defaults) :]
        defaults: dict[str, ast.expr] = dict(zip(last, arguments.defaults, strict=True))
        for each, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True):
            if default is not None:
                defaults[each.arg] = default
        outer = chain[:-1]
        if outer and isinstance(outer[-1], ast.ClassDef):  # a method: its calls name no class
            self.untraced.add(f"{module.name}:{function.lineno}")
            return
        aliases = {
            alias
            for other in self.modules.values()
            for alias, (_, original) in other.imported.items()
            if original == function.name
        }
        called: set[int] = set()
        for name in sorted(aliases | {function.name}):
            for owner, around, node in self.uses.get(name, []):
                used = node.func if isinstance(node, ast.Call) else node
                if not self.names_it(owner, around, used, module, outer, function):
                    continue
                if not isinstance(node, ast.Call):
                    if id(node) not in called:
                        self.lost(owner, node)  # handed on: what it is then given is unknown
                    continue
                called.add(id(node.func))
                given = _keyword(node, parameter.id)
                place = positional.index(parameter.id) if parameter.id in positional else None
                if given is None and place is not None and place < len(node.args):
                    given = node.args[place]
                spread = any(isinstance(a, ast.Starred) for a in node.args) or any(
                    k.arg is None for k in node.keywords
                )
                if spread:
                    self.lost(owner, node)
                elif given is not None:
                    yield owner, around, given
                elif parameter.id in defaults:
                    yield module, outer, defaults[parameter.id]

    def names_it(
        self,
        owner: Module,
        around: Chain,
        used: ast.expr,
        module: Module,
        outer: Chain,
        function: Function,
    ) -> bool:
        """Whether `used`, at `around` in `owner`, is `function` of `module`."""
        if isinstance(used, ast.Name):
            if not isinstance(used.ctx, ast.Load):
                return False
            if outer:
                return used.id == function.name and around[: len(outer)] == outer
            return self.home(owner, used.id) == (module, function.name)
        if isinstance(used, ast.Attribute) and isinstance(used.value, ast.Name) and not outer:
            named = owner.modules.get(used.value.id)
            return named is not None and self.home(self.modules[named], used.attr) == (
                module,
                function.name,
            )
        return False


def scan(package: Path = PACKAGE) -> Scan:
    """What the source of `package` (a folder holding Python modules) reads."""
    modules = _modules(package)
    tracer = _Tracer(modules)
    found = Scan({}, {}, {}, {}, {})
    for module in modules.values():
        for chain, node in tracer.nodes[module.name]:
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and SETTING_NAME.fullmatch(node.value)
            ):
                found.spelled.setdefault(node.value, set()).add(module.name)
            named = _read_name(module, node)
            if named is None:
                continue
            resolved = _resolve(modules, module, named)
            if resolved is not None:
                found.reads.setdefault(resolved, set()).add(module.name)
                continue
            site = f"{module.name}:{'.'.join(each.name for each in chain) or '<module>'}"
            found.dynamic.setdefault(site, []).append(named.lineno)
            tracer.untraced = set()
            found.given.setdefault(site, set()).update(tracer.strings(module, chain, named))
            if tracer.untraced:
                found.untraced.setdefault(site, set()).update(tracer.untraced)
    return found
