# SPDX-License-Identifier: Apache-2.0
"""All application clocks come from core.clock, including callable defaults."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import clock

# What reads the operating system's clock, whatever it is given: `time.gmtime`, `time.localtime`,
# `time.strftime`, `time.ctime` and `time.asctime` read it when they are given no time, and a
# call that passes one converts a number, which `datetime.fromtimestamp` does without the doubt.
BANNED = {
    "datetime.datetime.now",
    "datetime.datetime.utcnow",
    "datetime.datetime.today",
    "datetime.date.today",
    "time.time",
    "time.time_ns",
    "time.monotonic",
    "time.monotonic_ns",
    "time.perf_counter",
    "time.perf_counter_ns",
    "time.thread_time",
    "time.gmtime",
    "time.localtime",
    "time.strftime",
    "time.ctime",
    "time.asctime",
}
# The two exemptions (ADR-0031), each by file, name, function and count: a read anywhere else in
# the file fails, and so does one more in a function listed here.
EXEMPT = {
    # The watchdog cancels a stuck socket on the OS clock: a virtual one would cut live sockets.
    ("core/db.py", "time.monotonic"): {"_Watchdog.arm": 1, "_Watchdog._run": 1},
    # A bounded agent's patterns are metered in this thread's CPU time, which is not a clock.
    ("core/patterns.py", "time.thread_time"): {
        "time_budget": 1,
        "cpu": 1,
        "outside_the_budget": 2,
        "check_time": 1,
    },
}


# PyJWT reads the operating system's clock inside `jwt.decode`, to check a token's `iat`, `nbf`
# and `exp`: a read the names above cannot show. So the package decodes a token in one place,
# `standards/jwt_time.py`, which turns those three checks off and makes them on the engine's
# clock (`tests/test_jwt_time.py` holds that under an override); a call anywhere else fails here.
# These are the library's documented ways to decode a token: `jwt.decode`, `jwt.decode_complete`,
# and the class and module that hold them.
LIBRARY_CLOCKS = {"jwt.decode", "jwt.decode_complete", "jwt.PyJWT", "jwt.api_jwt"}
DECODES_TOKENS = "standards/jwt_time.py"


def clock_reads(tree: ast.Module, banned: set[str] = BANNED) -> list[tuple[int, str, str]]:
    """Each reference to a banned name in `tree`: its line, the name, and the function that
    holds it (`Class.method` for a method, "" at module or class level)."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update({a.asname or a.name: a.name for a in node.names})
        elif isinstance(node, ast.ImportFrom) and node.module in {"datetime", "time", "jwt"}:
            aliases.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
    owner: dict[int, str] = {}

    def claim(scope: list[ast.stmt], prefix: str) -> None:
        for item in scope:
            if isinstance(item, ast.ClassDef):
                claim(item.body, f"{prefix}{item.name}.")
            elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner.update({id(n): prefix + item.name for n in ast.walk(item)})

    claim(tree.body, "")
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            name, dot, suffix = ast.unparse(node).partition(".")
            symbol = aliases.get(name, name) + dot + suffix
            if symbol in banned:
                found.append((node.lineno, symbol, owner.get(id(node), "")))
    return found


def unexempt(rel: str, tree: ast.Module, seen: dict[tuple[str, str], dict[str, int]]) -> list[Any]:
    """The banned reads of one file that no exemption covers; those one does are counted."""
    failures = []
    for line, symbol, function in clock_reads(tree):
        if function in EXEMPT.get((rel, symbol), {}):
            counts = seen.setdefault((rel, symbol), {})
            counts[function] = counts.get(function, 0) + 1
        else:
            failures.append((rel, line, symbol))
    return failures


def test_stdlib_clock_reads_are_confined_to_the_clock_and_os_meters() -> None:
    root = Path(__file__).resolve().parents[1] / "src/mendari"
    failures = []
    seen: dict[tuple[str, str], dict[str, int]] = {}
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        if rel != "core/clock.py":
            failures += unexempt(rel, ast.parse(path.read_text()), seen)
    assert failures == []
    assert seen == EXEMPT


@pytest.mark.parametrize(
    ("rel", "source", "symbol"),
    [
        # The names ADR-0031 lists that the guard once let through (the review's F8).
        ("server/limits.py", "import time\n\ndef f():\n    return time.gmtime()\n", "time.gmtime"),
        ("hub/yank.py", "import time\n\ndef f():\n    time.localtime()\n", "time.localtime"),
        ("hub/yank.py", "import time\n\ndef f():\n    time.strftime('%Y')\n", "time.strftime"),
        ("hub/yank.py", "from time import ctime as c\n\ndef f():\n    c()\n", "time.ctime"),
        ("hub/yank.py", "import time as t\n\nstamp = t.asctime\n", "time.asctime"),
        # An exemption holds for its functions only: the same read elsewhere in the file fails.
        (
            "core/patterns.py",
            "import time\n\ndef search():\n    time.thread_time()\n",
            "time.thread_time",
        ),
        ("core/patterns.py", "import time\n\nBEGAN = time.thread_time()\n", "time.thread_time"),
        (
            "core/db.py",
            "import time\n\nclass _Watchdog:\n    def stop(self):\n        time.monotonic()\n",
            "time.monotonic",
        ),
        ("core/db.py", "import time\n\ndef arm():\n    time.monotonic()\n", "time.monotonic"),
    ],
)
def test_the_guard_refuses_a_read_outside_an_exempt_function(
    rel: str, source: str, symbol: str
) -> None:
    assert [(r, s) for r, _, s in unexempt(rel, ast.parse(source), {})] == [(rel, symbol)]


def test_the_guard_counts_the_reads_of_an_exempt_function() -> None:
    """One more read in an exempt function is counted, so the pinned counts no longer match."""
    source = (
        "import time\n\ndef cpu():\n    return time.thread_time() + time.thread_time()\n"
        "\nclass _Watchdog:\n    def arm(self):\n        time.monotonic()\n"
    )
    seen: dict[tuple[str, str], dict[str, int]] = {}
    assert unexempt("core/patterns.py", ast.parse(source), seen) == [
        ("core/patterns.py", 8, "time.monotonic")
    ]
    assert seen == {("core/patterns.py", "time.thread_time"): {"cpu": 2}}


def test_a_token_is_decoded_only_where_its_times_are_read_on_the_engine_s_clock() -> None:
    root = Path(__file__).resolve().parents[1] / "src/mendari"
    found: dict[str, list[tuple[str, str]]] = {}
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        reads = clock_reads(ast.parse(path.read_text()), LIBRARY_CLOCKS)
        if reads:
            found[rel] = [(symbol, function) for _, symbol, function in reads]
    assert found == {DECODES_TOKENS: [("jwt.decode", "decode"), ("jwt.decode", "decode")]}


@pytest.mark.parametrize(
    "source",
    [
        "import jwt\n\ndef f(t, k):\n    return jwt.decode(t, k, algorithms=['ES384'])\n",
        "import jwt as tokens\n\ndef f(t, k):\n    return tokens.decode_complete(t, k)\n",
        "from jwt import decode\n\ndef f(t, k):\n    return decode(t, k)\n",
        "from jwt import decode as read\n\nreader = read\n",
        "import jwt\n\ndef f(t, k):\n    return jwt.PyJWT().decode(t, k)\n",
        "from jwt import api_jwt\n\ndef f(t, k):\n    return api_jwt.decode(t, k)\n",
    ],
)
def test_the_guard_sees_each_documented_way_to_decode_a_token(source: str) -> None:
    assert clock_reads(ast.parse(source), LIBRARY_CLOCKS)


def test_database_clock_survives_process_skew_and_backwards_steps(db_target: str) -> None:
    import time

    before = datetime.now(UTC)
    with AuditStore(db_target) as first, AuditStore(db_target) as second:
        stamps = []
        for store, skew in ((first, 60), (second, -60)):
            instant = before + timedelta(seconds=skew)

            def simulated_now(value: datetime = instant) -> datetime:
                return value

            with (
                clock.override(utc=simulated_now, monotonic=time.monotonic),
                store._db.session(exclusive=True) as db,
            ):
                rows = store._append_many(
                    db,
                    "deployment.recorded",
                    [("deployment:test", {}), ("deployment:test", {})],
                )
                assert rows[0]["created_at"] == rows[1]["created_at"]
                stamps.append(datetime.fromisoformat(rows[0]["created_at"]))
        assert before - timedelta(milliseconds=1) <= stamps[0] <= stamps[1] <= datetime.now(UTC)
        future = before + timedelta(days=1)
        with (
            clock.override(utc=lambda: future, monotonic=time.monotonic, chain_uses_clock=True),
            first._db.session(exclusive=True) as db,
        ):
            first._append(db, "deployment:test", "deployment.recorded", {})
        with second._db.session(exclusive=True) as db:
            rows = second._append_many(db, "deployment.recorded", [("deployment:test", {})])
        assert rows[0]["created_at"] == future.isoformat(timespec="milliseconds")


def test_mixed_precision_head_is_compared_as_an_instant() -> None:
    legacy = "2030-01-01T00:00:00.123456+01:00"
    assert clock.chain_timestamp(legacy, "2029-12-31T23:00:00.123+00:00") == legacy
    newer = "2029-12-31T23:00:00.124+00:00"
    assert clock.chain_timestamp(legacy, newer) == newer


def test_registry_stamps_follow_the_database_across_writers(db_target: str) -> None:
    from mendari.hub.registry import RegistryStore

    future = datetime(2099, 1, 1, tzinfo=UTC)
    with RegistryStore(db_target) as first, RegistryStore(db_target) as second:
        with clock.override(utc=lambda: future, monotonic=lambda: 0):
            first.create_namespace("first", "community", "First")
        with clock.override(utc=lambda: future, monotonic=lambda: 0, chain_uses_clock=True):
            second.create_namespace("second", "community", "Second")
        first.create_namespace("third", "community", "Third")
        with first._db.session(exclusive=False) as db:
            stamps = [
                r["created_at"] for r in db.all("SELECT created_at FROM hub_events ORDER BY seq")
            ]
        assert datetime.fromisoformat(stamps[0]) < future
        assert stamps[1:] == [future.isoformat(timespec="milliseconds")] * 2
        assert first.verify()["ok"]
