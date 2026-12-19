# SPDX-License-Identifier: Apache-2.0
"""What each child process of the predecessor's suite opened, seen from inside the child.

`scripts/previous_suite.py` copies this file beside its observer and, for a run on a template,
adds one line (`line`) to a `.pth` file in the release's own environment for that session alone.
Every Python of that environment then loads it before it runs anything of its own, whatever
environment the test gave it, `-I` included. A fork of an observed process is observed too
(`os.register_at_fork`). The line names the folder of reports. Each process writes one file of
JSON lines there, `<pid>-<ns>.jsonl`, each line in one `write`, as it happens, so that a process
killed part way leaves every line before its death:

- `start`: the process (its pid and, on Linux, its start time), its ancestors nearest first, the
  instant it started (`time.monotonic_ns`) and how (`exec` or `fork`);
- `session`: this process is the collector's own pytest, a controller or worker, whose launches
  its ledger holds (`tests/support/previous_suite.py`); it records nothing more;
- `open`: a store's backend began to open: its number in the process, the backend, the store,
  where (a file's absolute path, or a Postgres URL without its credentials) and whether
  read-only;
- `read`: a check of a catalog (`_checked_layout`), in an open or outside one: the stores the
  catalog holds, its object count and digest, its triggers and its writer and layout marks, in
  the form the tag's own hook reports them (`tests/support/layout_hook.py`);
- `opened`: the open ended: whether it raised, and the versions a migration left;
  `open` and `opened` each hold the instant (`at`);
- `connect`: a connection to a database, by any code: SQLite's own (its `sqlite3.connect` audit
  event) and psycopg's (`psycopg.connect`, `psycopg.Connection.connect`), where, and the open it
  was made in, if any; a connection made outside a store's backend reads what no `read` shows;
  coverage.py's own connection to its data file, when it measures the process, is not one;
- `wrote`: a session of that open committed a write (`mendari.core.db._wrote`);
- `created`: a file this process created or emptied, once a path, with the instant: an `open`
  with `O_TRUNC`, or with `O_CREAT` of a file not there yet, by any code (Python's own `open`
  audit event, raised before the open), or a SQLite connection to a file that is not there yet
  (`sqlite3.connect`, which SQLite creates). An `open` with `O_CREAT` of a file already there
  (an append, a lock) makes nothing;
- `file_read`: a file this process read, once a path, with the instant of the first time: an
  `open` that may read and empties nothing, of a regular file that is no code (`CODE`) and is
  outside the interpreter's own folders, or a SQLite connection to a file already there. A store
  a parent made for a child to read, a copy, is known by both: its maker created it and read a
  store a child made (`scripts/previous_suite.py`, `check_children`);
- `lost`: a record could not be made; the collector refuses the run's evidence.

The release's suite holds the tests of this very tool, so a process it starts can load a second
recorder, this session's and one its test installs, in either order: this file's, or the copy a
published release holds, which cannot change. Each records the whole for itself. So a recorder is
loaded under a name of its own session (`name`), never one a release's tests could load; its
marks on what it wraps bear that name, and it sees its own beneath another's and carries the
other's on (`_wrap`); its finder never asks back one that is asking it; and a fork is told by its
pid, whichever recorder's fork hook runs first (`_audit`). What one recorder writes, the other
sees as any file the process makes.

At startup it imports nothing but `time` (`os` and `sys` are loaded already) and adds itself to
`sys.modules`, an audit hook and a finder to the front of `sys.meta_path`. The finder wraps the
store's modules once they are imported (`TARGETS`), and then leaves. A wrapper records and then
calls what it wraps, which returns or raises as before. Nothing of this module may raise into a
test.
"""

import os
import sys
import time

# No `from __future__` and no `typing` at runtime: each would add modules a fresh interpreter's
# test looks at. Annotations that name Any are strings.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

# What every recorder's name begins with. 0.6.0's, of any session, is this and no more.
PREFIX = "_previous_suite_child"
# The modules that hold a store's check of a catalog by name, as the tag's hook's READERS, and
# the Postgres driver, whose connections are recorded wherever they are made.
TARGETS = ("mendari.core.db", "mendari.core.preflight", "psycopg")
# What a Postgres location keeps: where the database is and which schema, never who or how.
KEPT = ("host", "hostaddr", "port", "dbname", "options")
HELD = {"engine": "table settings", "registry": "table hub_meta"}
DEPTH = 32
# The attribute of a wrapper that holds what it wraps. 0.6.0 names its own the same way.
MARK = "_wraps"
WRAPPED = f"{__name__}{MARK}"
# Bound once: a test may put another in `os`, and a fork is told by the true one.
_getpid = os.getpid

FOLDER: str | None = None
ACTIVE = False
PROCESS: list[int | None] = []
STEM = ""
_fd: int | None = None
_opens = 0
_current: "Any" = None  # threading.local, made when the stores are first wrapped
_backends: dict[int, int] = {}  # id(backend) -> the open that made it
_created: set[str] = set()  # the files this process created, each recorded once
_taken: set[str] = set()  # the files this process read, each recorded once
# Files whose reads are not kept: what an interpreter loads, never a store.
CODE = (".py", ".pyc", ".pyi", ".pyd", ".so", ".dylib", ".pth")
_finding: set[tuple[int, str]] = set()  # the (thread, module) pairs the finder is asking for
_prefixes: tuple[str, ...] | None = None  # the interpreter's own folders, made once


def name(folder: str) -> str:
    """The module name of the recorder that writes to `folder`: one session's, and no other's."""
    import hashlib

    return f"{PREFIX}_{hashlib.sha256(os.fsencode(folder)).hexdigest()[:16]}"


def line(module: str, folder: str) -> str:
    """The `.pth` line that loads this file from `module` and writes to `folder`, once in a
    process: `site` can read the same site-packages twice (a venv's, then the prefix's). Another
    session's recorder in the same process does not stop it."""
    own = name(folder)
    body = (
        f"m = type(sys)({own!r}); m.__file__ = {module!r}; sys.modules[m.__name__] = m; "
        "exec(compile(open(m.__file__, encoding='utf-8').read(), m.__file__, 'exec'), "
        f"m.__dict__); m.start({folder!r})"
    )
    return f"import sys; {own!r} in sys.modules or exec({body!r}, {{'sys': sys}})\n"


# -- who this process is --------------------------------------------------------------------------


def _stat(pid: int) -> tuple[int, int] | None:
    """Its parent and start time (clock ticks since boot), from Linux's /proc; None elsewhere."""
    try:
        fd = os.open(f"/proc/{pid}/stat", os.O_RDONLY)
    except OSError:
        return None
    try:
        raw = os.read(fd, 4096)
    finally:
        os.close(fd)
    fields = raw[raw.rindex(b")") + 2 :].split()
    return int(fields[1]), int(fields[19])


def _ancestry(pid: int) -> tuple[list[int | None], list[list[int | None]]]:
    found = _stat(pid)
    if found is None:  # no /proc: the parent alone, without start times
        return [pid, None], [[os.getppid(), None]]
    parent, started = found
    chain: list[list[int | None]] = []
    while parent > 1 and len(chain) < DEPTH:
        above = _stat(parent)
        if above is None:
            break
        chain.append([parent, above[1]])
        parent = above[0]
    return [pid, started], chain


def _number(value: int | None) -> str:
    return "null" if value is None else str(int(value))


def _begin(how: str) -> None:
    global _fd, STEM, PROCESS, _opens
    assert FOLDER is not None
    now = time.monotonic_ns()
    process, chain = _ancestry(_getpid())
    PROCESS = process
    STEM = f"{_getpid()}-{now}"
    _opens = 0
    _backends.clear()
    _created.clear()
    _taken.clear()
    _fd = os.open(
        os.path.join(FOLDER, f"{STEM}.jsonl"),
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND,
        0o600,
    )
    ancestors = ",".join(f"[{_number(p)},{_number(s)}]" for p, s in chain)
    # By hand: json may not be imported yet, and a fresh interpreter's modules are what some
    # tests look at.
    _write(
        f'{{"start":[{_number(process[0])},{_number(process[1])}],'
        f'"ancestry":[{ancestors}],"at":{now},"how":"{how}"}}\n'
    )


def _write(text: str) -> None:
    if _fd is not None:
        os.write(_fd, text.encode())


def _record(**fields: "Any") -> None:
    import json

    _write(json.dumps(fields, sort_keys=True, separators=(",", ":")) + "\n")


def _lost() -> None:
    import contextlib

    with contextlib.suppress(Exception):  # nothing of this may reach the test
        _write('{"lost":1}\n')


def start(folder: str) -> None:
    """At interpreter startup, from the `.pth` line. Never raises."""
    global FOLDER, ACTIVE
    try:
        FOLDER = folder
        _begin("exec")
        ACTIVE = True
        sys.meta_path.insert(0, Finder)
        os.register_at_fork(after_in_child=_forked)
        sys.addaudithook(_audit)
    except Exception:
        ACTIVE = False


def _audit(event: str, args: tuple["Any", ...]) -> None:
    """A connection SQLite makes, whoever asks for it: SQLite raises the event itself. And a
    file this process creates, whoever creates it: Python raises `open` for every open. In a
    fork, another recorder's fork hook can open its files before this one's has run: the fork
    then begins here, and none of it is written as its parent's."""
    if event not in ("open", "sqlite3.connect") or not ACTIVE:
        return
    if PROCESS[0] != _getpid():
        _forked()
    if event == "sqlite3.connect" and ACTIVE:
        try:
            made = sqlite_made(args[0])
            _creating(made)
            if made is None:
                _taking(sqlite_read(args[0]))
            where = _sqlite_file(args[0])
            if where is not None and not _coverages(sys._getframe(1)):
                _connected("sqlite", where)
        except Exception:
            _lost()
    elif event == "open" and ACTIVE:
        try:
            made = made_file(args[0], args[2])
            _creating(made)
            if made is None:
                _taking(file_read(args[0], args[2]))
        except Exception:
            _lost()


def _creating(where: str | None) -> None:
    if where is None or where in _created or where.startswith(os.path.join(FOLDER or "", "")):
        return
    _created.add(where)
    # By hand, as `start`: the open may be an import's own (its cached bytecode), json's too.
    _write(f'{{"created":{_quoted(where)},"at":{time.monotonic_ns()}}}\n')


def _taking(where: str | None) -> None:
    if where is None or where in _taken or where.startswith(os.path.join(FOLDER or "", "")):
        return
    _taken.add(where)
    _write(f'{{"file_read":{_quoted(where)},"at":{time.monotonic_ns()}}}\n')


def _quoted(text: str) -> str:
    """`text` as a JSON string, without json: a control character, a quote, a backslash or an
    undecodable byte of a path (a lone surrogate) escaped."""
    return (
        '"'
        + "".join(
            f"\\u{ord(c):04x}" if c < " " or c in '"\\' or "\ud800" <= c <= "\udfff" else c
            for c in text
        )
        + '"'
    )


def made_file(path: "Any", flags: "Any") -> str | None:
    """The real path of the file an `open` audit event creates or empties; None for any other
    open, or one of a descriptor, which names no file. The event comes before the open: with
    `O_CREAT` alone, the file is made only where none is there yet."""
    if type(flags) is not int or not isinstance(path, (str, bytes)):
        return None
    name = os.fsdecode(path)
    if flags & os.O_TRUNC or (flags & os.O_CREAT and not os.path.lexists(name)):
        return os.path.realpath(name)
    return None


def file_read(path: "Any", flags: "Any") -> str | None:
    """The real path of the file an `open` audit event may read: one that is there, regular, no
    code (`CODE`) and outside the interpreter's own folders, opened for reading without being
    emptied; None for any other open. Nothing is opened to tell."""
    if (
        type(flags) is not int
        or not isinstance(path, (str, bytes))
        or flags & os.O_TRUNC
        or flags & os.O_ACCMODE == os.O_WRONLY
    ):
        return None
    name = os.fsdecode(path)
    if name.endswith(CODE):
        return None
    try:
        mode = os.stat(name).st_mode
    except (OSError, ValueError):
        return None
    if mode & 0o170000 != 0o100000:  # a regular file (stat.S_ISREG, without importing stat)
        return None
    where = os.path.realpath(name)
    return None if where.startswith(_interpreter()) else where


def _interpreter() -> tuple[str, ...]:
    global _prefixes
    if _prefixes is None:
        _prefixes = tuple(
            {
                os.path.join(os.path.realpath(folder), "")
                for folder in (sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix)
            }
        )
    return _prefixes


def sqlite_read(database: "Any") -> str | None:
    """The file a SQLite connection reads: the one it names, where a regular file is there."""
    where = _sqlite_file(database)
    return where if where is not None and os.path.isfile(where) else None


def sqlite_made(database: "Any") -> str | None:
    """The file a SQLite connection makes: the one it names, where nothing is there yet and the
    connection may write (SQLite creates it, below Python's `open`); None otherwise."""
    name = os.fsdecode(database)
    if name.startswith("file:"):
        from urllib.parse import parse_qsl, urlsplit

        if dict(parse_qsl(urlsplit(name).query)).get("mode") in ("ro", "memory"):
            return None
    where = _sqlite_file(database)
    return None if where is None or os.path.lexists(where) else where


def _coverages(caller: "Any") -> bool:
    """Whether coverage.py, measuring this process, asks for the connection itself: its data file
    is SQLite, and it is the measurement's, never the suite's. Known by the calling code's file
    being in the coverage package this process imported, not by a module's name, which any code
    could take. The caller alone is asked: under `coverage run`, the program's every frame has
    coverage's below it."""
    folder = os.path.dirname(getattr(sys.modules.get("coverage"), "__file__", None) or "")
    return bool(folder) and caller.f_code.co_filename.startswith(os.path.join(folder, ""))


def session() -> None:
    """This process is the collector's pytest: it records nothing, but forks it makes are."""
    global ACTIVE, _fd
    if FOLDER is None:
        return
    ACTIVE = False
    _drop_finder()
    try:
        _write('{"session":1}\n')
    finally:
        if _fd is not None:
            os.close(_fd)
            _fd = None


def _forked() -> None:
    """A fork of an observed process, or of the collector's pytest, is a process of its own,
    begun once."""
    global ACTIVE, _fd
    if FOLDER is None or PROCESS[:1] == [_getpid()]:
        return
    ACTIVE = False  # until it has begun: its own opens are not the parent's to record
    _finding.clear()  # what the parent was asking for, the fork may import itself
    try:
        if _fd is not None:
            os.close(_fd)  # the parent's file: the parent keeps writing to it
            _fd = None
        _begin("fork")
        ACTIVE = True
        _install()
    except Exception:
        ACTIVE = False


# -- what it opens --------------------------------------------------------------------------------


def _drop_finder() -> None:
    while Finder in sys.meta_path:
        sys.meta_path.remove(Finder)


class Finder:
    """Wraps each store module once it has run, then steps aside."""

    @classmethod
    def find_spec(cls, name: str, path: "Any" = None, target: "Any" = None) -> "Any":
        if name not in TARGETS:
            return None
        import _thread  # built in, and loaded by the import system itself

        asking = (_thread.get_ident(), name)
        if asking in _finding:
            return None  # another recorder's finder, which this one asked, asks it back
        _finding.add(asking)
        try:
            spec = cls._below(name, path, target)
        finally:
            _finding.discard(asking)
        if spec is None:
            return None
        loader = spec.loader
        run = getattr(loader, "exec_module", None)
        if run is None:
            return spec

        def exec_module(module: "Any") -> None:
            run(module)
            _patch(name, module)

        loader.exec_module = exec_module
        return spec

    @classmethod
    def _below(cls, name: str, path: "Any", target: "Any") -> "Any":
        """What the finders after this one find: the import asked those before it already."""
        finders = list(sys.meta_path)
        for finder in finders[finders.index(cls) + 1 if cls in finders else 0 :]:
            find = getattr(finder, "find_spec", None)
            spec = find(name, path, target) if find is not None else None
            if spec is not None:
                return spec
        return None


def _install() -> None:
    """In a fork: wrap the store modules already imported, and watch for the others."""
    missing = False
    for name in TARGETS:
        module = sys.modules.get(name)
        if module is None:
            missing = True
        else:
            _patch(name, module)
    if missing and Finder not in sys.meta_path:
        sys.meta_path.insert(0, Finder)


def _patch(name: str, module: "Any") -> None:
    global _current
    try:
        import threading

        if _current is None:
            _current = threading.local()
        if name == "psycopg":
            _wrap(module, "connect", _connecting)
            _wrap_class(module.Connection, "connect", _connecting)
        else:
            _wrap(module, "_checked_layout", _checked)
        if name == "mendari.core.db":
            _wrap(module, "_wrote", _wrote)
            _wrap(module.SqliteBackend, "__init__", _opening("sqlite"))
            _wrap(module.PostgresBackend, "__init__", _opening("postgres"))
        if all(name in sys.modules for name in TARGETS):
            _drop_finder()
    except Exception:
        _lost()


def _marks(function: "Any") -> "dict[str, Any]":
    """What each recorder's wrapper holds as its mark, on this function (a bound method's own)."""
    held = getattr(getattr(function, "__func__", function), "__dict__", {})
    return {k: v for k, v in held.items() if k.startswith(PREFIX) and k.endswith(MARK)}


def _wrapped(found: "Any") -> bool:
    """Whether this process, or the process it was forked from, wrapped it already: this
    recorder's mark is on it, or on what another recorder's wrapper holds."""
    waiting = [found]
    while waiting:
        marks = _marks(waiting.pop())
        if WRAPPED in marks:
            return True
        waiting += marks.values()
    return False


def _mark(wrapper: "Any", found: "Any") -> None:
    """This recorder's mark, with those of the recorders beneath: each, 0.6.0's too, looks for
    its own on the outermost wrapper."""
    for key, value in {**_marks(found), WRAPPED: found}.items():
        setattr(wrapper, key, value)


def _wrap(owner: "Any", attribute: str, make: "Any") -> None:
    found = getattr(owner, attribute)
    if _wrapped(found):
        return
    wrapper = make(found)
    _mark(wrapper, found)
    setattr(owner, attribute, wrapper)


def _wrap_class(owner: "Any", attribute: str, make: "Any") -> None:
    """As `_wrap`, for a class method: the wrapper is given the class it was called on."""
    found = getattr(owner, attribute)
    if _wrapped(found):
        return
    function = found.__func__

    def method(cls: "Any", *args: "Any", **kwargs: "Any") -> "Any":
        return make(lambda *a, **k: function(cls, *a, **k))(*args, **kwargs)

    _mark(method, found)
    setattr(owner, attribute, classmethod(method))


def _connecting(original: "Any") -> "Any":
    def connect(*args: "Any", **kwargs: "Any") -> "Any":
        if ACTIVE:
            try:
                conninfo = args[0] if args else kwargs.get("conninfo", "")
                given = {key: kwargs[key] for key in KEPT if key in kwargs}
                _connected("postgres", _where("postgres", conninfo, given))
            except Exception:
                _lost()
        return original(*args, **kwargs)

    return connect


def _connected(backend: str, where: str) -> None:
    _record(connect=getattr(_current, "open", None), backend=backend, location=where)


def _sqlite_file(database: "Any") -> str | None:
    """The file a SQLite connection names, as a path; None for one in memory or a temporary."""
    name = os.fsdecode(database)
    if name.startswith("file:"):
        from urllib.parse import parse_qsl, unquote, urlsplit

        parts = urlsplit(name)
        if dict(parse_qsl(parts.query)).get("mode") == "memory":
            return None
        name = unquote(parts.path or parts.netloc)
    if name in ("", ":memory:"):
        return None
    return os.path.realpath(name)


def _checked(original: "Any") -> "Any":
    def checked_layout(
        backend: str, baseline: "Any", read: "Any", *args: "Any", **kwargs: "Any"
    ) -> "Any":
        if ACTIVE:
            try:
                _read(backend, baseline, read)
            except Exception:
                _lost()
        return original(backend, baseline, read, *args, **kwargs)

    return checked_layout


def _read(backend: str, baseline: "Any", read: "Any") -> None:
    import hashlib
    import json
    import re

    objects = dict(read.objects)
    body = json.dumps(objects, sort_keys=True, separators=(",", ":"), allow_nan=False)
    _record(
        read=getattr(_current, "open", None),
        backend=backend,
        store=baseline.name,
        present=[store for store, table in HELD.items() if table in objects],
        objects=len(objects),
        catalog_sha256=hashlib.sha256(body.encode()).hexdigest(),
        triggers=sorted(v for k, v in objects.items() if k.startswith("trigger ")),
        marks={
            # As the tag's hook keeps them: a writer's own words, any other as "?".
            table: [
                value if re.fullmatch(r"mendari-[a-z]+/[0-9]+|[0-9]{1,9}", value) else "?"
                for _, value in sorted(rows.items())
            ]
            for table, rows in sorted(read.metadata.items())
        },
    )


def _wrote(original: "Any") -> "Any":
    def wrote() -> None:
        self = None  # by this name: a recorder beneath (0.6.0's) reads its caller's `self`
        try:
            caller: Any = sys._getframe(1)
            while caller.f_globals.get("__name__", "").startswith(PREFIX):
                caller = caller.f_back  # another recorder's wrapper
            self = caller.f_locals.get("self")
            if ACTIVE:
                _record(wrote=_backends.get(id(self)))
        except Exception:
            _lost()
        original()

    return wrote


def _where(backend: str, target: "Any", given: "dict[str, Any] | None" = None) -> str:
    """A SQLite file's real path, or a Postgres database as a URL of its host, port, database
    and options alone, whether it was given as a URL, a libpq string or keywords."""
    if backend == "sqlite":
        path = os.fspath(target)
        return path if path == ":memory:" else os.path.realpath(path)
    from urllib.parse import quote, urlencode

    try:
        from psycopg.conninfo import conninfo_to_dict

        found = conninfo_to_dict(str(target or ""), **(given or {}))
    except Exception:  # what psycopg cannot read it cannot connect to
        return "postgresql:unread"
    host = str(found.get("host") or found.get("hostaddr") or "")
    host = f"[{host}]" if ":" in host else host
    port = f":{found['port']}" if found.get("port") else ""
    dbname = quote(str(found.get("dbname") or ""), safe="")
    options = urlencode([("options", found["options"])]) if found.get("options") else ""
    return f"postgresql://{host}{port}/{dbname}" + (f"?{options}" if options else "")


def _opening(backend: str) -> "Any":
    def make(original: "Any") -> "Any":
        def __init__(self: "Any", target: "Any", *args: "Any", **options: "Any") -> None:
            global _opens
            if not ACTIVE:
                original(self, target, *args, **options)
                return
            number = None
            outer = getattr(_current, "open", None)
            try:
                _opens += 1
                number = _opens
                _backends[id(self)] = number
                _current.open = number
                _record(
                    open=number,
                    at=time.monotonic_ns(),
                    backend=backend,
                    store=options["baseline"].name,
                    location=_where(backend, target),
                    read_only=bool(options.get("read_only")),
                )
            except Exception:
                _lost()
            raised = True
            try:
                original(self, target, *args, **options)
                raised = False
            finally:
                try:
                    _current.open = outer
                    migrated = getattr(self, "migrated", None)
                    _record(
                        opened=number,
                        at=time.monotonic_ns(),
                        raised=raised,
                        migrated=list(migrated) if migrated else None,
                    )
                except Exception:
                    _lost()

        return __init__

    return make
