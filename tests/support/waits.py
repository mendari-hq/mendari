# SPDX-License-Identifier: Apache-2.0
"""Every wait in the package's source, and whether its form bounds it (ADR-0029: every wait is
bounded; notes/plans/e3-completion.md, batch 8). Read with `ast`, never from a run, which reaches
only the branches its tests take. `tests/test_bounded_waits.py` holds the package to it: a wait
whose form does not bound it is listed there with why, or the test fails.

**What is a wait** (`KINDS`), by the call's form alone, as the source writes it:

- `connection`: a pool's `connection()` (an attribute call of that name, no positional
  argument; the agent store's `connection(org, ...)` takes some);
- `get`: a queue's `get()` (no positional argument; a dict's `get` takes one), but a context
  variable's, which waits for nothing: a name the package binds to `ContextVar(...)`;
- `wait`: an event's, a condition's, a process's or a barrier's `wait()`, and `wait_for()`;
- `acquire`: a lock's or a semaphore's `acquire()` called as such (a `with lock:` block is not a
  call, and holds the lock for work in memory);
- `join`: a thread's or a process's `join()` (no positional argument: a string's takes one);
- `result`: a future's `result()` (no positional argument);
- `futures`: `concurrent.futures.wait(...)` and `asyncio.wait(...)`;
- `subprocess`: `subprocess.run`, `call`, `check_call`, `check_output`, and a process's
  `communicate()`;
- `sleep`: `time.sleep`, called by that name or by a name bound to it (an assignment, an
  import's alias, a parameter's default), outside `core/clock.py`, the one place a sleep may be
  (the simulator's clock replaces it there);
- `advisory lock`: a statement's text that takes a Postgres advisory lock and waits for it
  (`pg_advisory_lock(`, `pg_advisory_xact_lock(`; a `pg_try_` one never waits).

**What bounds one, structurally** (`bounded`):

- a `timeout` argument that is not `None` (and for `acquire`, `blocking=False`; for `get`,
  `block=False`); a first positional argument to `wait` or `acquire` that is a time (a name, a
  number, arithmetic, `min`/`max` of them), not `None`, not a branch that may be `None`, and not
  a call of anything else (psycopg's `wait(generator)` is no time);
- a **timer that kills**: in the same function a `threading.Timer(seconds, stop)` is started
  before the wait, and `stop` (a function defined there, or a lambda) kills or terminates the
  very object waited on (`child.kill()` for `child.wait()`);
- a **wait after a kill**: the statement before the wait kills or terminates the object waited
  on (a killed process is reaped at once);
- for `advisory lock`: the function that builds the statement also builds the transaction's
  bounds (a call of `limits(...)` or `begin(...)`, `core/db.py`'s `Bounds`, whose
  `lock_timeout` the test checks is sent), so the lock is waited for the lock's bound at most;
- `sleep` and `subprocess` are bounded by their `timeout` alone (`subprocess`); a sleep is never
  bounded by its form here: outside `core/clock.py` it is listed with why.

A site is named by its file, the function it is in (qualified), its kind and its call's text
(`ast.unparse`), never by its line, so the listing survives code moving and fails when the call
changes."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

KINDS = (
    "connection",
    "get",
    "wait",
    "acquire",
    "join",
    "result",
    "futures",
    "subprocess",
    "sleep",
    "advisory lock",
)
# The one file a sleep may be in: the clock the simulator replaces.
CLOCK = "core/clock.py"
_SUBPROCESS_CALLS = frozenset({"run", "call", "check_call", "check_output"})
_ADVISORY = ("pg_advisory_lock(", "pg_advisory_xact_lock(")
_KILLS = frozenset({"kill", "terminate"})
_TIME_CALLS = frozenset({"min", "max", "float", "int", "abs", "round"})


@dataclass(frozen=True, order=True)
class Site:
    """One wait: where (`path`, relative to the package, and the qualified function), what kind,
    its call's text, and whether its form bounds it."""

    path: str
    function: str
    kind: str
    text: str
    line: int
    bounded: bool

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.path, self.function, self.kind, self.text)


def read_package(root: Path) -> list[Site]:
    """Every wait in the Python files under `root` (the package's folder)."""
    sources = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*.py"))
    }
    # A context variable is often read in a module that imports it: its name, package-wide.
    contextvars = frozenset().union(
        *(_bound_to_contextvar(ast.parse(source)) for source in sources.values())
    )
    sites: list[Site] = []
    for relative, source in sources.items():
        sites += read_source(source, relative, contextvars)
    return sites


def read_source(source: str, path: str, contextvars: frozenset[str] = frozenset()) -> list[Site]:
    """Every wait in one module's source (`path`, as the listing names it); `contextvars`, the
    names other modules bind to `ContextVar(...)`, beside this one's."""
    tree = ast.parse(source)
    contextvars = contextvars | _bound_to_contextvar(tree)
    sleeps = _bound_to_sleep(tree)
    futures_wait = _imported(tree, {"concurrent.futures": "wait"})
    sites: list[Site] = []
    for function, node, scope in _calls_and_strings(tree):
        for kind, text, bounded in _judge(node, scope, contextvars, sleeps, futures_wait, path):
            sites.append(Site(path, function, kind, text, node.lineno, bounded))
    return sites


# -- what the module binds --------------------------------------------------------------------


def _bound_to_contextvar(tree: ast.Module) -> frozenset[str]:
    """Names (and `self.` attributes) the module binds to `ContextVar(...)`."""
    found: set[str] = set()
    for node in ast.walk(tree):
        value, targets = _assigned(node)
        if isinstance(value, ast.Call) and _name_of(value.func) in ("ContextVar",):
            found.update(_target_name(target) for target in targets)
    return frozenset(name for name in found if name)


def _bound_to_sleep(tree: ast.Module) -> frozenset[str]:
    """Names bound to `time.sleep`: by an assignment, an import's alias, a parameter's
    default."""
    found = {"time.sleep", "_time.sleep"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "time":
            found.update(
                alias.asname or alias.name for alias in node.names if alias.name == "sleep"
            )
        value, targets = _assigned(node)
        if value is not None and _dotted(value) in ("time.sleep", "_time.sleep"):
            found.update(_target_name(target) for target in targets)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            arguments = node.args
            positional = arguments.posonlyargs + arguments.args
            defaulted = positional[len(positional) - len(arguments.defaults) :]
            pairs = list(zip(defaulted, arguments.defaults, strict=True))
            pairs += [
                (arg, default)
                for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True)
                if default is not None
            ]
            for arg, default in pairs:
                if _dotted(default) in ("time.sleep", "_time.sleep"):
                    found.add(arg.arg)
    return frozenset(name for name in found if name)


def _imported(tree: ast.Module, wanted: dict[str, str]) -> frozenset[str]:
    """The names the module imports `wanted`'s names under (`from module import name as x`)."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in wanted:
            found.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == wanted[node.module]
            )
    return frozenset(found)


def _assigned(node: ast.AST) -> tuple[ast.expr | None, list[ast.expr]]:
    if isinstance(node, ast.Assign):
        return node.value, list(node.targets)
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return node.value, [node.target]
    return None, []


def _target_name(target: ast.expr) -> str:
    return _dotted(target) or ""


def _dotted(node: ast.AST | None) -> str | None:
    """`a.b.c` for a name or an attribute chain of names, else None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return None if inner is None else f"{inner}.{node.attr}"
    return None


def _name_of(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


# -- the walk -------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Scope:
    """The innermost function a node is in, its body as `ast` gives it, and the blocks of
    statements on the way down to it (each block with the statement the node is in)."""

    function: ast.FunctionDef | ast.AsyncFunctionDef | None
    blocks: tuple[tuple[list[ast.stmt], int], ...]


def _calls_and_strings(tree: ast.Module) -> Iterator[tuple[str, ast.expr, _Scope]]:
    """Each call and each string constant, with the qualified name of the function it is in
    (`<module>` at module level) and its scope."""

    def visit(
        node: ast.AST,
        names: tuple[str, ...],
        function: ast.FunctionDef | ast.AsyncFunctionDef | None,
        blocks: tuple[tuple[list[ast.stmt], int], ...],
    ) -> Iterator[tuple[str, ast.expr, _Scope]]:
        if isinstance(node, ast.Call | ast.Constant):
            yield ".".join(names) or "<module>", node, _Scope(function, blocks)
        if _words_not_sent(node):
            return
        for field_name, value in ast.iter_fields(node):
            if isinstance(value, list):
                is_block = bool(value) and all(isinstance(item, ast.stmt) for item in value)
                for index, item in enumerate(value):
                    if not isinstance(item, ast.AST):
                        continue
                    inner = (*blocks, (value, index)) if is_block else blocks
                    yield from visit_child(item, names, function, inner)
            elif isinstance(value, ast.AST):
                yield from visit_child(value, names, function, blocks)
            del field_name

    def visit_child(
        node: ast.AST,
        names: tuple[str, ...],
        function: ast.FunctionDef | ast.AsyncFunctionDef | None,
        blocks: tuple[tuple[list[ast.stmt], int], ...],
    ) -> Iterator[tuple[str, ast.expr, _Scope]]:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield from visit(node, (*names, node.name), node, ())
        elif isinstance(node, ast.ClassDef):
            yield from visit(node, (*names, node.name), function, blocks)
        else:
            yield from visit(node, names, function, blocks)

    yield from visit(tree, (), None, ())


def _words_not_sent(node: ast.AST) -> bool:
    """A node whose strings are never a statement sent: a docstring or a comment's string, a
    string compared with (`in`, `==`) or matched against (`startswith`, `endswith`)."""
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
        return True
    if isinstance(node, ast.Compare):
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("startswith", "endswith")
    )


def _judge(
    node: ast.AST,
    scope: _Scope,
    contextvars: frozenset[str],
    sleeps: frozenset[str],
    futures_wait: frozenset[str],
    path: str,
) -> Iterator[tuple[str, str, bool]]:
    """The waits `node` is, each with its text and whether its form bounds it."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str) and any(form in node.value for form in _ADVISORY):
            yield "advisory lock", node.value.strip(), _builds_bounds(scope.function)
        return
    assert isinstance(node, ast.Call)
    func, text = node.func, ast.unparse(node)
    name = _name_of(func)
    dotted = _dotted(func)
    keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
    # A sleep, by time.sleep's name or one bound to it: never bounded by form; the clock's own.
    if dotted in sleeps or (isinstance(func, ast.Name) and func.id in sleeps):
        if path != CLOCK:
            yield "sleep", text, False
        return
    if dotted is not None and dotted.split(".")[0] in ("subprocess",) and name in _SUBPROCESS_CALLS:
        yield "subprocess", text, _timeout(keywords)
        return
    if isinstance(func, ast.Name) and func.id in futures_wait:
        yield "futures", text, _timeout(keywords)
        return
    if dotted == "asyncio.wait":
        yield "futures", text, _timeout(keywords)
        return
    if not isinstance(func, ast.Attribute):
        return
    receiver = ast.unparse(func.value)
    if name == "connection" and not node.args:
        yield "connection", text, _timeout(keywords)
    elif name == "get" and not node.args and not _a_context_variable(receiver, contextvars):
        if not keywords or {"block", "timeout"} & set(keywords):
            yield "get", text, _timeout(keywords) or _false(keywords.get("block"))
    elif name == "get" and not node.args:
        return
    elif name in ("wait", "wait_for"):
        timed = node.args[0] if name == "wait" and node.args else None
        if name == "wait_for" and len(node.args) > 1:
            timed = node.args[1]
        bounded = (
            _timeout(keywords)
            or (timed is not None and _a_time(timed))
            or _timer_kills(scope, receiver, node)
            or _after_a_kill(scope, receiver)
        )
        yield "wait", text, bounded
    elif name == "acquire":
        blocking = node.args[0] if node.args else keywords.get("blocking")
        timed = node.args[1] if len(node.args) > 1 else None
        bounded = _timeout(keywords) or _false(blocking) or (timed is not None and _a_time(timed))
        yield "acquire", text, bounded
    elif name == "join" and not node.args:
        yield "join", text, _timeout(keywords)
    elif name == "result" and not node.args:
        yield "result", text, _timeout(keywords)
    elif name == "communicate":
        yield "subprocess", text, _timeout(keywords)


def _a_context_variable(receiver: str, contextvars: frozenset[str]) -> bool:
    """Whether a receiver is a name bound to `ContextVar(...)`, by its last part (a module's
    `tenancy._current` and its own `_current` alike)."""
    return receiver.rsplit(".", 1)[-1] in {name.rsplit(".", 1)[-1] for name in contextvars}


def _timeout(keywords: dict[str, ast.expr]) -> bool:
    given = keywords.get("timeout")
    return given is not None and _a_time(given)


def _false(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _a_time(node: ast.expr) -> bool:
    """Whether an argument is a time, by its form: not `None`, not a branch that may be `None`,
    and not a call but of arithmetic's (`min`, `max`, ...)."""
    if isinstance(node, ast.Constant):
        return node.value is not None and not isinstance(node.value, bool)
    if isinstance(node, ast.IfExp):
        return _a_time(node.body) and _a_time(node.orelse)
    if isinstance(node, ast.Call):
        return _name_of(node.func) in _TIME_CALLS and all(_a_time(arg) for arg in node.args)
    if isinstance(node, ast.BinOp):
        return _a_time(node.left) and _a_time(node.right)
    if isinstance(node, ast.UnaryOp):
        return _a_time(node.operand)
    return isinstance(node, ast.Name | ast.Attribute | ast.Subscript)


def _kills(node: ast.AST, receiver: str) -> bool:
    """Whether `node` holds a call that kills or terminates `receiver`."""
    return any(
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr in _KILLS
        and ast.unparse(inner.func.value) == receiver
        for inner in ast.walk(node)
    )


def _timer_kills(scope: _Scope, receiver: str, wait: ast.Call) -> bool:
    """A `threading.Timer(seconds, stop)` started before the wait in its function, where `stop`
    kills or terminates the object waited on."""
    function = scope.function
    if function is None:
        return False
    killers = {
        inner.name
        for inner in ast.walk(function)
        if isinstance(inner, ast.FunctionDef) and inner is not function and _kills(inner, receiver)
    }
    started: set[str] = set()
    timers: dict[str, bool] = {}
    for inner in ast.walk(function):
        value, targets = _assigned(inner)
        if (
            isinstance(value, ast.Call)
            and _name_of(value.func) == "Timer"
            and len(value.args) >= 2
            and _a_time(value.args[0])
        ):
            stop = value.args[1]
            kills = (isinstance(stop, ast.Name) and stop.id in killers) or (
                isinstance(stop, ast.Lambda) and _kills(stop, receiver)
            )
            for target in targets:
                timers[_target_name(target)] = kills
        if (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and inner.func.attr == "start"
            and inner.lineno < wait.lineno
        ):
            started.add(ast.unparse(inner.func.value))
    return any(kills and name in started for name, kills in timers.items())


def _after_a_kill(scope: _Scope, receiver: str) -> bool:
    """The statement just before the wait's, in its block, kills or terminates the object."""
    if not scope.blocks:
        return False
    block, index = scope.blocks[-1]
    if index == 0:
        return False
    before = block[index - 1]
    return (
        isinstance(before, ast.Expr)
        and isinstance(before.value, ast.Call)
        and isinstance(before.value.func, ast.Attribute)
        and before.value.func.attr in _KILLS
        and ast.unparse(before.value.func.value) == receiver
    )


def _builds_bounds(function: ast.FunctionDef | ast.AsyncFunctionDef | None) -> bool:
    """Whether the function that builds an advisory lock's statement builds the transaction's
    bounds too: a call of `limits(...)` or `begin(...)` (`core/db.py`'s `Bounds`)."""
    if function is None:
        return False
    return any(
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr in ("limits", "begin")
        for inner in ast.walk(function)
    )
