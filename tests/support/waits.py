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

A module's own names for `time`, `subprocess`, `concurrent.futures` and `asyncio`, and for
what it imports from them (`import time as t`, `from subprocess import run`, `from concurrent
import futures`), are read from its imports (`_aliases`), never assumed: `t.sleep(5)` is a sleep,
`run(args)` a subprocess's wait, `futures.wait(fs)` a wait for futures. A `get`, `join` or
`result` given a constant positionally (`q.get(True)`, `q.get(True, None)`, `t.join(None)`,
`f.result(5)`) is a queue's, a thread's or a future's (a dict's `get` and a string's `join`
take no constant of that kind);
- `advisory lock`: a statement's text that takes a Postgres advisory lock and waits for it
  (`pg_advisory_lock(`, `pg_advisory_xact_lock(`; a `pg_try_` one never waits);
- `client`: an HTTP client the package builds (`httpx.Client(...)`, `httpx.AsyncClient(...)`,
  by those names or one bound to them), and a call of httpx's module functions
  (`httpx.get(...)`, `post`, `put`, `patch`, `delete`, `head`, `options`, `request`, `stream`),
  which read an answer whole on a client of their own: httpx's timeout bounds each read of it,
  never the whole;
- `stream`: an answer read as it comes (`iter_bytes()`, `iter_raw()`, `iter_text()`,
  `iter_lines()` and their `aiter_` forms, httpx's): a client's timeout bounds each read, never
  the whole, so a host that sends a byte a little inside it holds the reader for as long as it
  likes.

**What bounds one, structurally** (`bounded`):

- a `timeout` argument that is a time (and for `acquire`, `blocking=False`; for `get`,
  `block=False`); a positional argument to `wait` or `acquire` that is a time. A time
  (`_a_time`) is a number that is not negative and not infinite, a name or an attribute, or
  arithmetic and `min`/`max` of them; never `None`, a branch that may be `None`, a string, a
  negative number (`acquire(True, -1)` waits for ever), `float('inf')`, `math.inf` or
  `threading.TIMEOUT_MAX`, nor a call of anything else (psycopg's `wait(generator)` is no time).
  A name is no time where it may be one of those: a parameter of the function whose default is
  `None` (`def f(e, t=None): e.wait(t)`), a name or attribute the module sets to `None`
  anywhere (`timeout = None` in a class, `self.timeout = None`), or a local the function
  assigns `None`, an endless value, or the answer of one of the module's functions that may
  return an endless value (`_connection_wait`'s `threading.TIMEOUT_MAX`, the operator's off
  switch);
- a **timer that kills**: in the same function a `threading.Timer(seconds, stop)` is started
  before the wait on every path to it (its `.start()` a statement of a block that holds the
  wait, before it, not inside a branch), not cancelled between, and `stop` (a function defined
  there, or a lambda) kills or terminates the very object waited on (`child.kill()` for
  `child.wait()`);
- a **wait after a kill**: the statement before the wait kills or terminates the object waited
  on (a killed process is reaped at once);
- for `client`: an `httpx.Client` built as the first argument of a call of `read_within`
  (`mendari/retrying.py`), which holds each try of its every request, from when it is sent to
  the last byte of its answer, to its bound in all; an `httpx.AsyncClient` never is
  (`read_within` holds a client that reads as it is called, and the package builds none that
  waits on an event loop), nor a module function of httpx (it builds a client of its own:
  `retrying`'s `get_within` and `post_within` are its bounded forms);
- for `stream`: the read is the iterable of a `for` (or `async for`) loop whose body holds an
  `if` that compares a monotonic clock's reading (a call of `monotonic`, `_monotonic` or
  `perf_counter`, by any receiver: the engine's `clock.monotonic()`, a client's own) and
  raises: the whole answer is held to a deadline, checked as each part arrives. A read that is
  not a loop's (`b"".join(response.iter_bytes())`) is never bounded by its form;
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
    "stream",
    "client",
)
# The one file a sleep may be in: the clock the simulator replaces.
CLOCK = "core/clock.py"
_ADVISORY = ("pg_advisory_lock(", "pg_advisory_xact_lock(")
_KILLS = frozenset({"kill", "terminate"})
_TIME_CALLS = frozenset({"min", "max", "float", "int", "abs", "round"})
# Values that never end a wait: an infinite time, or the most `threading` takes (`TIMEOUT_MAX`,
# what `core/db.py`'s `_connection_wait` gives for a bound of 0, the operator's off switch).
_ENDLESS = frozenset({"inf", "infinity", "TIMEOUT_MAX", "maxsize"})
# The modules whose calls wait, by the canonical name a module's imports resolve to.
_WATCHED_MODULES = ("time", "subprocess", "concurrent", "asyncio", "httpx")
_SLEEPS = frozenset({"time.sleep"})
_SUBPROCESS = frozenset(
    f"subprocess.{name}" for name in ("run", "call", "check_call", "check_output")
)
_FUTURES_WAITS = frozenset({"concurrent.futures.wait", "asyncio.wait"})
# HTTP clients, and httpx's functions that read an answer whole on a client of their own.
_HTTP_CLIENTS = frozenset({"httpx.Client", "httpx.AsyncClient"})
_HTTP_CALLS = frozenset(
    f"httpx.{name}"
    for name in ("get", "post", "put", "patch", "delete", "head", "options", "request", "stream")
)
# An answer read as it comes (httpx's), and the calls that read a monotonic clock.
_STREAM_READS = frozenset(
    prefix + name
    for prefix in ("", "a")
    for name in ("iter_bytes", "iter_raw", "iter_text", "iter_lines")
)
_MONOTONIC_READS = frozenset({"monotonic", "_monotonic", "perf_counter"})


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


@dataclass(frozen=True)
class _Module:
    """What one module binds that judging its waits needs: its names for the watched modules
    and their calls (`_aliases`), its context variables, the names and attributes it sets to
    `None`, and its functions that may return an endless value."""

    aliases: dict[str, str]
    contextvars: frozenset[str]
    nones: frozenset[str]
    endless: frozenset[str]
    # The calls that are the first argument of a call of `read_within` (`id`s of their nodes).
    held: frozenset[int] = frozenset()


def read_source(source: str, path: str, contextvars: frozenset[str] = frozenset()) -> list[Site]:
    """Every wait in one module's source (`path`, as the listing names it); `contextvars`, the
    names other modules bind to `ContextVar(...)`, beside this one's."""
    tree = ast.parse(source)
    module = _Module(
        aliases=_aliases(tree),
        contextvars=contextvars | _bound_to_contextvar(tree),
        nones=_set_to_none(tree),
        endless=_endless_functions(tree),
        held=_held_within(tree),
    )
    sites: list[Site] = []
    for function, node, scope in _calls_and_strings(tree):
        for kind, text, bounded in _judge(node, scope, module, path):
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


def _aliases(tree: ast.Module) -> dict[str, str]:
    """The module's names for the watched modules and what it imports from them, each with its
    canonical dotted name: `import time as t` (`t`: `time`), `from subprocess import run`
    (`run`: `subprocess.run`), `from concurrent import futures` (`futures`:
    `concurrent.futures`); then a name bound to one of their calls by an assignment or a
    parameter's default (`_nap = time.sleep`, `def f(sleep=time.sleep)`)."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _WATCHED_MODULES:
                    if alias.asname:
                        found[alias.asname] = alias.name
                    else:
                        first = alias.name.split(".")[0]
                        found[first] = first
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and not node.level
            and node.module.split(".")[0] in _WATCHED_MODULES
        ):
            for alias in node.names:
                found[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    watched = _SLEEPS | _SUBPROCESS | _FUTURES_WAITS | _HTTP_CLIENTS | _HTTP_CALLS
    for node in ast.walk(tree):
        value, targets = _assigned(node)
        if value is not None and _canonical(_dotted(value), found) in watched:
            for target in targets:
                if name := _target_name(target):
                    found[name] = str(_canonical(_dotted(value), found))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for arg, default in _defaults(node):
                if _canonical(_dotted(default), found) in watched:
                    found[arg.arg] = str(_canonical(_dotted(default), found))
    return found


def _canonical(dotted: str | None, aliases: dict[str, str]) -> str | None:
    """`dotted` with its first part read as the module's imports bind it."""
    if dotted is None:
        return None
    first, _, rest = dotted.partition(".")
    resolved = aliases.get(first, first)
    return f"{resolved}.{rest}" if rest else resolved


def _defaults(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
) -> list[tuple[ast.arg, ast.expr]]:
    """Each parameter of a function that has a default, with it."""
    arguments = node.args
    positional = arguments.posonlyargs + arguments.args
    defaulted = positional[len(positional) - len(arguments.defaults) :]
    pairs = list(zip(defaulted, arguments.defaults, strict=True))
    pairs += [
        (arg, default)
        for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True)
        if default is not None
    ]
    return pairs


def _set_to_none(tree: ast.Module) -> frozenset[str]:
    """The last part of each name or attribute the module sets to `None` outside a function's
    locals: at module or class level (`timeout = None`), or on an object (`self.timeout =
    None`)."""
    found: set[str] = set()

    def visit(node: ast.AST, in_function: bool) -> None:
        value, targets = _assigned(node)
        if _is_none(value):
            for target in targets:
                name = _target_name(target)
                if name and (isinstance(target, ast.Attribute) or not in_function):
                    found.add(name.rsplit(".", 1)[-1])
        for child in ast.iter_child_nodes(node):
            inner = in_function or isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            visit(child, inner)

    visit(tree, False)
    return frozenset(found)


def _endless_functions(tree: ast.Module) -> frozenset[str]:
    """The module's functions that may return an endless value (`_ENDLESS`): one of their
    `return`s holds one (`return bound_s or threading.TIMEOUT_MAX`)."""
    return frozenset(
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(
            isinstance(inner, ast.Return)
            and inner.value is not None
            and _holds_endless(inner.value)
            for inner in ast.walk(node)
        )
    )


def _is_none(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _holds_endless(node: ast.AST) -> bool:
    """Whether an expression holds an endless value: `inf`, `TIMEOUT_MAX` and the like by
    name, or `float('inf')`."""
    for inner in ast.walk(node):
        if isinstance(inner, ast.Name | ast.Attribute) and _last(inner) in _ENDLESS:
            return True
        if (
            isinstance(inner, ast.Call)
            and _name_of(inner.func) == "float"
            and inner.args
            and isinstance(inner.args[0], ast.Constant)
            and isinstance(inner.args[0].value, str)
            and inner.args[0].value.strip().lower().lstrip("+") in ("inf", "infinity")
        ):
            return True
    return False


def _last(node: ast.Name | ast.Attribute) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr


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
    node: ast.AST, scope: _Scope, module: _Module, path: str
) -> Iterator[tuple[str, str, bool]]:
    """The waits `node` is, each with its text and whether its form bounds it."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str) and any(form in node.value for form in _ADVISORY):
            yield "advisory lock", node.value.strip(), _builds_bounds(scope.function)
        return
    assert isinstance(node, ast.Call)
    func, text = node.func, ast.unparse(node)
    name = _name_of(func)
    canonical = _canonical(_dotted(func), module.aliases)
    keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}

    def timed(given: ast.expr | None) -> bool:
        return given is not None and _a_time(given, scope, module)

    # A sleep, by time.sleep's name or one bound to it: never bounded by form; the clock's own.
    if canonical in _SLEEPS:
        if path != CLOCK:
            yield "sleep", text, False
        return
    if canonical in _SUBPROCESS:
        yield "subprocess", text, timed(keywords.get("timeout"))
        return
    if canonical in _HTTP_CLIENTS:
        yield "client", text, canonical == "httpx.Client" and id(node) in module.held
        return
    if canonical in _HTTP_CALLS:
        yield "client", text, False
        return
    if canonical in _FUTURES_WAITS:  # (fs, timeout=None, ...): before any object's `wait`
        given = keywords.get("timeout") or (node.args[1] if len(node.args) > 1 else None)
        yield "futures", text, timed(given)
        return
    if not isinstance(func, ast.Attribute):
        return
    receiver = ast.unparse(func.value)
    constants = bool(node.args) and all(isinstance(arg, ast.Constant) for arg in node.args)
    if name == "connection" and not node.args:
        yield "connection", text, timed(keywords.get("timeout"))
    elif name == "get" and not _a_context_variable(receiver, module.contextvars):
        if node.args and _a_bool(node.args[0]):  # a queue's get(block, timeout)
            block = node.args[0]
            given = node.args[1] if len(node.args) > 1 else keywords.get("timeout")
            yield "get", text, _false(block) or timed(given)
        elif not node.args and (not keywords or {"block", "timeout"} & set(keywords)):
            yield "get", text, timed(keywords.get("timeout")) or _false(keywords.get("block"))
    elif name in ("wait", "wait_for"):
        given = node.args[0] if name == "wait" and node.args else None
        if name == "wait_for" and len(node.args) > 1:
            given = node.args[1]
        bounded = (
            timed(keywords.get("timeout"))
            or timed(given)
            or _timer_kills(scope, receiver, node)
            or _after_a_kill(scope, receiver)
        )
        yield "wait", text, bounded
    elif name == "acquire":
        blocking = node.args[0] if node.args else keywords.get("blocking")
        given = node.args[1] if len(node.args) > 1 else keywords.get("timeout")
        yield "acquire", text, _false(blocking) or timed(given)
    elif name in ("join", "result") and (not node.args or constants):
        given = node.args[0] if node.args else keywords.get("timeout")
        yield name, text, timed(given)
    elif name == "communicate":
        yield "subprocess", text, timed(keywords.get("timeout"))
    elif name in _STREAM_READS:
        yield "stream", text, _read_to_a_deadline(scope, node)


def _a_context_variable(receiver: str, contextvars: frozenset[str]) -> bool:
    """Whether a receiver is a name bound to `ContextVar(...)`, by its last part (a module's
    `tenancy._current` and its own `_current` alike)."""
    return receiver.rsplit(".", 1)[-1] in {name.rsplit(".", 1)[-1] for name in contextvars}


def _a_bool(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, bool)


def _false(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _a_time(
    node: ast.expr, scope: _Scope | None = None, module: _Module | None = None, depth: int = 0
) -> bool:
    """Whether an argument is a time, by its form (the module's docstring, "What bounds one"):
    a number neither negative nor infinite, a name or an attribute that may not be `None` or
    endless, arithmetic and `min`/`max` of times."""
    if depth > 8:
        return False
    if isinstance(node, ast.Constant):
        value = node.value
        return (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and 0 <= value < float("inf")
        )
    if isinstance(node, ast.IfExp):
        return _a_time(node.body, scope, module, depth + 1) and _a_time(
            node.orelse, scope, module, depth + 1
        )
    if isinstance(node, ast.Call):
        return _name_of(node.func) in _TIME_CALLS and all(
            _a_time(arg, scope, module, depth + 1) for arg in node.args
        )
    if isinstance(node, ast.BinOp):
        return _a_time(node.left, scope, module, depth + 1) and _a_time(
            node.right, scope, module, depth + 1
        )
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, ast.UAdd) and _a_time(node.operand, scope, module, depth + 1)
    if isinstance(node, ast.Subscript):
        return True
    if isinstance(node, ast.Name | ast.Attribute):
        if _last(node) in _ENDLESS:
            return False
        if module is not None and isinstance(node, ast.Attribute) and node.attr in module.nones:
            return False
        if isinstance(node, ast.Name):
            return _a_time_name(node.id, scope, module, depth)
        return True
    return False


def _a_time_name(name: str, scope: _Scope | None, module: _Module | None, depth: int) -> bool:
    """A name, as the function it is read in and its module bind it: no time where it is a
    parameter defaulting to `None`, or a local the function sets to `None`, to an endless value
    or to an answer of a function of the module that may return one; else, at module level,
    no time where the module sets it to `None`."""
    function = scope.function if scope is not None else None
    if function is not None:
        for arg, default in _defaults(function):
            if arg.arg == name:
                return not _is_none(default) and _a_time(default, scope, module, depth + 1)
        if name in {arg.arg for arg in _parameters(function)}:
            return True
        values = [
            value
            for inner in ast.walk(function)
            for value, targets in [_assigned_or_walrus(inner)]
            if value is not None and any(_target_name(t) == name for t in targets)
        ]
        if values:
            return not any(_may_be_endless(value, module) for value in values)
    return module is None or name not in module.nones


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.arg]:
    arguments = function.args
    return [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]


def _assigned_or_walrus(node: ast.AST) -> tuple[ast.expr | None, list[ast.expr]]:
    if isinstance(node, ast.NamedExpr):
        return node.value, [node.target]
    return _assigned(node)


def _may_be_endless(value: ast.expr, module: _Module | None) -> bool:
    """Whether a local's value may be `None` or endless: `None` itself or a branch of it, an
    endless value, a negative number, or a call of one of the module's functions that may
    return an endless value."""
    if _is_none(value) or _holds_endless(value):
        return True
    if isinstance(value, ast.IfExp):
        return _may_be_endless(value.body, module) or _may_be_endless(value.orelse, module)
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub):
        return True
    endless = module.endless if module is not None else frozenset()
    return any(
        isinstance(inner, ast.Call) and _name_of(inner.func) in endless for inner in ast.walk(value)
    )


def _kills(node: ast.AST, receiver: str) -> bool:
    """Whether `node` holds a call that kills or terminates `receiver`."""
    return any(
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr in _KILLS
        and ast.unparse(inner.func.value) == receiver
        for inner in ast.walk(node)
    )


def _calls_method(node: ast.AST, receiver: str, method: str) -> bool:
    return any(
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr == method
        and ast.unparse(inner.func.value) == receiver
        for inner in ast.walk(node)
    )


def _before_on_every_path(scope: _Scope) -> list[ast.stmt]:
    """The statements that run before the wait on every path to it, in order: in each block
    that holds it, from its function's body down, those before the statement it is in."""
    return [statement for block, index in scope.blocks for statement in block[:index]]


def _timer_kills(scope: _Scope, receiver: str, wait: ast.Call) -> bool:
    """A `threading.Timer(seconds, stop)` whose `stop` kills or terminates the object waited
    on, started before the wait on every path to it (its `.start()` a statement of a block that
    holds the wait, not inside a branch) and not cancelled between."""
    function = scope.function
    if function is None:
        return False
    killers = {
        inner.name
        for inner in ast.walk(function)
        if isinstance(inner, ast.FunctionDef) and inner is not function and _kills(inner, receiver)
    }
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
    before = _before_on_every_path(scope)
    for timer, kills in timers.items():
        if not kills:
            continue
        starts = [
            index
            for index, statement in enumerate(before)
            if isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Attribute)
            and statement.value.func.attr == "start"
            and ast.unparse(statement.value.func.value) == timer
        ]
        if starts and not any(
            _calls_method(statement, timer, "cancel") for statement in before[starts[-1] + 1 :]
        ):
            return True
    return False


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


def _held_within(tree: ast.Module) -> frozenset[int]:
    """The calls each the first argument of a call of `read_within` (their nodes' `id`s)."""
    return frozenset(
        id(call.args[0])
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and _name_of(call.func) == "read_within" and call.args
    )


def _read_to_a_deadline(scope: _Scope, read: ast.Call) -> bool:
    """Whether a stream's read is the iterable of a loop whose body holds an `if` that compares
    a monotonic clock's reading and raises."""
    if scope.function is None:
        return False
    loops = [
        inner
        for inner in ast.walk(scope.function)
        if isinstance(inner, ast.For | ast.AsyncFor) and inner.iter is read
    ]
    return any(
        isinstance(inner, ast.If)
        and _compares_a_clock(inner.test)
        and any(
            isinstance(statement, ast.Raise) for body in inner.body for statement in ast.walk(body)
        )
        for loop in loops
        for statement in loop.body
        for inner in ast.walk(statement)
    )


def _compares_a_clock(test: ast.expr) -> bool:
    """Whether a test holds a comparison one of whose sides calls a monotonic clock."""
    return any(
        isinstance(compare, ast.Compare)
        and any(
            isinstance(call, ast.Call) and _name_of(call.func) in _MONOTONIC_READS
            for call in ast.walk(compare)
        )
        for compare in ast.walk(test)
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
