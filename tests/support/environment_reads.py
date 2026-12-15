# SPDX-License-Identifier: Apache-2.0
"""Every environment setting the package reads, found in its source (for
`tests/test_secret_settings.py`).

The source of `src/mendari` is parsed, never imported. A read is a call of `os.environ.get`,
`os.environ.pop`, `os.environ.setdefault` or `os.getenv`, an `os.environ[...]` subscript, a
`... in os.environ` test, or the same on a mapping named `environ` (a parameter whose default is
`os.environ`). A read's name is resolved when it is a string, a module's constant, a constant
imported from another module of the package, or `module.CONSTANT`. A name built at run time (a
helper's parameter, `prefix + suffix`) cannot be: such a read is a dynamic site, named
`module:function`, and the inventory lists the names each one is given.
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


@dataclass
class Scan:
    """What the package's source reads: each resolved name with the modules that read it, each
    dynamic site with the line of each read, and every string constant shaped as a setting."""

    reads: dict[str, set[str]]
    dynamic: dict[str, list[int]]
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


def _is_environ(node: ast.expr) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ"
    )


def _read_name(node: ast.AST) -> ast.expr | None:
    """The expression a read names, where `node` is a read of the environment."""
    if isinstance(node, ast.Call) and node.args:
        called = node.func
        if isinstance(called, ast.Attribute):
            if called.attr in _ENVIRON_METHODS and _is_environ(called.value):
                return node.args[0]
            if called.attr == "getenv":
                return node.args[0]
    if isinstance(node, ast.Subscript) and _is_environ(node.value):
        return node.slice
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.In, ast.NotIn))
        and _is_environ(node.comparators[0])
    ):
        return node.left
    return None


def _scopes(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    """Each node with the qualified name of the function it is in (`<module>` outside one)."""

    def visit(node: ast.AST, scope: str) -> Iterator[tuple[str, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = child.name if scope == "<module>" else f"{scope}.{child.name}"
            yield inner, child
            yield from visit(child, inner)

    yield from visit(tree, "<module>")


def scan(package: Path = PACKAGE) -> Scan:
    """What the source of `package` (a folder holding Python modules) reads."""
    modules = _modules(package)
    reads: dict[str, set[str]] = {}
    dynamic: dict[str, list[int]] = {}
    spelled: dict[str, set[str]] = {}
    for module in modules.values():
        for scope, node in _scopes(module.tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and SETTING_NAME.fullmatch(node.value)
            ):
                spelled.setdefault(node.value, set()).add(module.name)
            named = _read_name(node)
            if named is None:
                continue
            resolved = _resolve(modules, module, named)
            if resolved is None:
                dynamic.setdefault(f"{module.name}:{scope}", []).append(node.lineno)  # type: ignore[attr-defined]
            else:
                reads.setdefault(resolved, set()).add(module.name)
    return Scan(reads, dynamic, spelled)
