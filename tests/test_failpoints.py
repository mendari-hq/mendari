# SPDX-License-Identifier: Apache-2.0
"""Fail points and seeded ids (ADR-0031, wave E2).

A fail point is a named place in the engine where a test makes it fail, stop or hand over
(`core/failpoints.py`). What is held here:

- **Disabled, a point is one false check.** Every site in `src/mendari/` stands alone under
  `if failpoints.ENABLED:`, names a listed point, and the package itself installs nothing: an
  AST walk holds all three, so no branch of the product exists for a test.
- **Installed, a point does what the test says, in its own context only**: an error before a
  commit keeps nothing; a crash after it keeps the write and drops the answer; an upstream
  failure is placed as a real one is.
- **Ids, nonces and a retry's waits are drawn in one place** (`core/ids.py`), and seeded they
  are the same every time: two runs of the same work on an empty store write the same bytes.

SQLite and Postgres. Every message is synthetic."""

from __future__ import annotations

import ast
import contextvars
import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from mendari import AuditStore, Decision, alerts, load_agent
from mendari.core import clock, failpoints, ids
from mendari.core import db as db_module
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.phi import PhiPolicy
from mendari.errors import FhirError, ProviderError, StoreBusy
from mendari.providers import http
from mendari.server import recalls
from mendari.server import serving as serving_module
from mendari.standards.fhir_client import FhirClient
from tests.conftest import INPUT_HASH_KEY, PHI_KEY, message, postgres_target
from tests.test_action_audit import REFILL
from tests.test_held_texts import LETTER, RELEASE, writing

SRC = Path(__file__).resolve().parents[1] / "src" / "mendari"
THE_MODULE = "core/failpoints.py"
# The modules whose ids, salts, nonces and waits a seed fixes (`core/ids.py`): what a decision,
# an action, a note, a review, a hold, a rating, a written round, a sealed session and a
# deployment's record draw, and the wait before a refused write is tried again. Anything else
# keeps its own source: a credential above all, which no seed may reach.
ROUTED = (
    "core/decision.py",
    "core/actions.py",
    "core/phi.py",
    "core/session_seal.py",
    "core/written.py",
    "core/db.py",
    "core/audit/_notes.py",
    "core/audit/_governance.py",
    "core/audit/_feedback.py",
    "core/audit/_operations.py",
)
OWN_SOURCES = {
    "uuid.uuid4",
    "uuid.uuid1",
    "secrets.token_hex",
    "secrets.token_bytes",
    "secrets.token_urlsafe",
    "secrets.randbits",
    "secrets.choice",
    "os.urandom",
    "random.uniform",
    "random.random",
    "random.randint",
    "random.randbytes",
    "random.getrandbits",
    "random.choice",
}
EPOCH = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


class Boom(Exception):
    """An error no part of the engine expects."""


# -- helpers --------------------------------------------------------------------------------


def noted(names: list[str]) -> failpoints.Action:
    """An action that only notes each point it is reached at."""

    def note(name: str, context: Mapping[str, Any]) -> None:
        names.append(name)

    return note


def chained(store: AuditStore) -> list[dict[str, Any]]:
    """The store's chain, in order."""
    with store._db.session(exclusive=False) as db:
        rows = db.all(
            "SELECT seq, decision_id, event, payload, hash FROM audit_events ORDER BY seq"
        )
    return [{**row, "payload": json.loads(row["payload"])} for row in rows]


def hold(store: AuditStore) -> dict[str, Any]:
    return store.hold_automation(
        org=None, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="test"
    )


@contextmanager
def a_database(kind: str, folder: Path, name: str) -> Iterator[str]:
    """An empty database of its own: a SQLite file, or a Postgres schema dropped afterwards."""
    if kind == "sqlite":
        yield str(folder / f"{name}.db")
        return
    with postgres_target() as target:
        yield target


def references(tree: ast.Module, names: set[str]) -> list[tuple[int, str]]:
    """Each reference in `tree` to one of `names` (`module.function`), however imported."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update({a.asname or a.name: a.name for a in node.names})
        elif isinstance(node, ast.ImportFrom) and node.module:
            aliases.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name | ast.Attribute):
            name, dot, rest = ast.unparse(node).partition(".")
            symbol = aliases.get(name, name) + dot + rest
            if symbol in names:
                found.append((node.lineno, symbol))
    return found


# -- disabled: one false check, and nothing in the package installs one --------------------------


def test_a_disabled_point_does_nothing() -> None:
    assert failpoints.ENABLED is False
    failpoints.hit("db.commit.before")  # reached with nothing installed: nothing happens


def _of_the_module(node: ast.AST, bound: set[str]) -> str | None:
    """The attribute of the fail points' module that `node` reads, if it reads one."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.attr if node.value.id in bound else None
    return None


def sites(tree: ast.Module) -> tuple[list[str], list[str]]:
    """What a module of the package does with fail points: the points its sites name, and, in
    words, each thing in it that is not a site: one `hit` of a listed point, named in words,
    alone under `if failpoints.ENABLED:`."""
    names: list[str] = []
    problems: list[str] = []
    part_of_a_site: set[int] = set()
    bound = {"failpoints"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "mendari.core.failpoints":
            problems.append(f"line {node.lineno}: imports from the module, not the module")
        elif isinstance(node, ast.ImportFrom | ast.Import):
            for alias in node.names:
                if alias.name.rpartition(".")[2] == "failpoints" and alias.asname:
                    bound.add(alias.asname)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.If) and _of_the_module(node.test, bound) == "ENABLED"):
            continue
        part_of_a_site.add(id(node.test))
        only = node.body[0] if len(node.body) == 1 and not node.orelse else None
        call = only.value if isinstance(only, ast.Expr) else None
        if not (isinstance(call, ast.Call) and _of_the_module(call.func, bound) == "hit"):
            problems.append(f"line {node.lineno}: a guard holds more than one `hit`")
            continue
        part_of_a_site.add(id(call.func))
        first = call.args[0] if call.args else None
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            problems.append(f"line {node.lineno}: a site names its point in words")
        elif first.value not in failpoints.POINTS:
            problems.append(f"line {node.lineno}: {first.value!r} is no listed point")
        else:
            names.append(first.value)
    for node in ast.walk(tree):
        attribute = _of_the_module(node, bound)
        if attribute is not None and id(node) not in part_of_a_site:
            line = getattr(node, "lineno", 0)
            problems.append(f"line {line}: `failpoints.{attribute}` outside a guarded site")
    return names, problems


def test_every_site_is_one_guarded_hit_of_a_listed_point_and_every_point_has_one() -> None:
    found: list[str] = []
    problems: dict[str, list[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel == THE_MODULE:
            continue
        names, wrong = sites(ast.parse(path.read_text()))
        found += names
        if wrong:
            problems[rel] = wrong
    assert problems == {}
    assert set(found) == set(failpoints.POINTS)


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        # A site outside its guard costs a call where nothing is installed.
        ("from mendari.core import failpoints\nfailpoints.hit('db.commit.before')\n", "outside"),
        # A point nobody listed is never installed, so its site never fires.
        (
            "from mendari.core import failpoints\n"
            "if failpoints.ENABLED:\n    failpoints.hit('db.comit.before')\n",
            "no listed point",
        ),
        (
            "from mendari.core import failpoints\nNAME = 'db.commit.before'\n"
            "if failpoints.ENABLED:\n    failpoints.hit(NAME)\n",
            "in words",
        ),
        # A guard is a site and nothing else: no branch of the product hangs on it.
        (
            "from mendari.core import failpoints\n"
            "if failpoints.ENABLED:\n    failpoints.hit('db.commit.before')\n    skip = True\n",
            "more than one",
        ),
        (
            "from mendari.core import failpoints\n"
            "if failpoints.ENABLED:\n    failpoints.hit('db.commit.before')\n"
            "else:\n    commit()\n",
            "more than one",
        ),
        (
            "from mendari.core import failpoints\n"
            "if failpoints.ENABLED and simulated:\n    take_no_lock()\n",
            "outside",
        ),
        (
            "from mendari.core import failpoints\ncommit() if not failpoints.ENABLED else None\n",
            "outside",
        ),
        # The package installs nothing: fault injection is the tests'.
        (
            "from mendari.core import failpoints\nwith failpoints.install({}):\n    pass\n",
            "outside",
        ),
        ("from mendari.core import failpoints as fp\nfp.crash()\n", "outside"),
        ("from mendari.core.failpoints import install\n", "imports from the module"),
    ],
)
def test_the_walk_refuses_what_is_more_than_one_guarded_hit(source: str, problem: str) -> None:
    assert any(problem in found for found in sites(ast.parse(source))[1])


# -- installed: in its block, in its context, what the test said ---------------------------------


def test_an_install_holds_for_its_block_and_its_context_only() -> None:
    reached: list[str] = []
    inner: list[str] = []

    def reach() -> None:
        failpoints.hit("db.commit.after")

    with failpoints.install({"db.commit.after": noted(reached)}):
        assert failpoints.ENABLED is True
        reach()
        # A thread started as any thread is has its own context, and nothing installed in it.
        apart = threading.Thread(target=reach)
        apart.start()
        apart.join()
        assert reached == ["db.commit.after"]
        # A thread run in a copy of this context is part of it: a simulation's workers are.
        within = threading.Thread(target=contextvars.copy_context().run, args=(reach,))
        within.start()
        within.join()
        assert reached == ["db.commit.after"] * 2
        with failpoints.install({"db.commit.after": noted(inner)}):
            reach()  # the inner install's action, for its block
        reach()
        assert failpoints.ENABLED is True
    assert (reached, inner) == (["db.commit.after"] * 3, ["db.commit.after"])
    assert failpoints.ENABLED is False
    reach()
    assert len(reached) == 3


def test_an_install_ends_with_its_block_however_the_block_ends() -> None:
    with (
        pytest.raises(Boom),
        failpoints.install({"db.commit.before": failpoints.fail(Boom("installed"))}),
    ):
        failpoints.hit("db.commit.before")
    assert failpoints.ENABLED is False
    failpoints.hit("db.commit.before")


def test_an_action_is_given_the_point_and_what_the_site_says_of_it() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def see(name: str, context: Mapping[str, Any]) -> None:
        seen.append((name, dict(context)))

    with failpoints.install({"db.statement.before": see}):
        failpoints.hit("db.statement.before", sql="SELECT 1")
        failpoints.hit("db.statement.after", sql="SELECT 1")  # nothing installed at this one
    assert seen == [("db.statement.before", {"sql": "SELECT 1"})]


def test_one_action_for_every_point_runs_before_a_points_own() -> None:
    order: list[str] = []

    def first(name: str, context: Mapping[str, Any]) -> None:
        order.append(f"every:{name}")

    def then(name: str, context: Mapping[str, Any]) -> None:
        order.append(f"own:{name}")

    with failpoints.install({"db.commit.before": then}, every=first):
        failpoints.hit("db.commit.before")
        failpoints.hit("db.commit.after")
        with failpoints.install({"db.commit.after": then}):  # the outer one's stay in force
            failpoints.hit("db.commit.before")
            failpoints.hit("db.commit.after")
    assert order == [
        "every:db.commit.before",
        "own:db.commit.before",
        "every:db.commit.after",
        "every:db.commit.before",
        "own:db.commit.before",
        "every:db.commit.after",
        "own:db.commit.after",
    ]


def test_a_point_nobody_listed_is_refused_installed_or_reached() -> None:
    with pytest.raises(ValueError, match=r"db\.comit\.before"):
        failpoints.install({"db.comit.before": failpoints.crash()}).__enter__()
    assert failpoints.ENABLED is False
    with failpoints.install({}), pytest.raises(ValueError, match=r"db\.comit\.before"):
        failpoints.hit("db.comit.before")


def test_a_failure_is_raised_new_each_time_when_given_what_makes_one() -> None:
    with failpoints.install({"db.commit.before": failpoints.fail(lambda: Boom("made"))}):
        raised = []
        for _ in range(2):
            with pytest.raises(Boom) as failed:
                failpoints.hit("db.commit.before")
            raised.append(failed.value)
    assert raised[0] is not raised[1]


def test_a_crash_is_no_exception_a_handler_of_errors_catches() -> None:
    assert not issubclass(failpoints.Crash, Exception)
    with (
        failpoints.install({"db.commit.after": failpoints.crash()}),
        pytest.raises(failpoints.Crash) as crashed,
    ):
        try:
            failpoints.hit("db.commit.after")
        except Exception:  # what the engine's own handlers catch: not this
            pytest.fail("a crash was caught as an error")
    assert crashed.value.point == "db.commit.after"


# -- the database's points --------------------------------------------------------------------


def test_an_exclusive_session_reaches_its_points_in_order(store: AuditStore) -> None:
    reached: list[str] = []
    opened: list[dict[str, Any]] = []

    def open_seen(name: str, context: Mapping[str, Any]) -> None:
        opened.append(dict(context))

    with failpoints.install({"db.session.open": open_seen}, every=noted(reached)):
        hold(store)
    # One statement under the lock (ADR-0038): the hold's opening, then its write (the hold's
    # row and its event) sent with its commit, whose point comes before it; on Postgres the
    # commit's send is a point of its own.
    assert reached == [
        "db.session.open",
        "db.statement.before",
        "db.commit.before",
        *(["db.commit.sent"] if store._db.kind == "postgres" else []),
        "db.commit.after",
    ]
    assert opened == [{"backend": store._db, "lock": True}]


def test_a_session_that_takes_no_lock_says_so(store: AuditStore) -> None:
    opened: list[bool] = []

    def open_seen(name: str, context: Mapping[str, Any]) -> None:
        opened.append(context["lock"])

    with failpoints.install({"db.session.open": open_seen}):
        store.holds(everyone=True)  # a read
        with store._db.snapshot() as db:
            db.all("SELECT 1 AS one")
        with store._db.atomic() as db:  # SQLite takes its write lock up front; Postgres none
            db.all("SELECT 1 AS one")
    assert opened == [False, False, store._db.kind == "sqlite"]


def test_an_open_reaches_the_points_of_the_session_it_is(db_target: str) -> None:
    """A store's open makes or checks its schema under the lock its exclusive sessions take:
    it is reached as they are, so that what waits for one of them waits for it too."""
    reached: list[str] = []
    opened: list[bool] = []

    def open_seen(name: str, context: Mapping[str, Any]) -> None:
        opened.append(context["lock"])

    with failpoints.install({"db.session.open": open_seen}, every=noted(reached)):
        store = AuditStore(db_target, marks=False)
    try:
        commit = reached.index("db.commit.before")
        assert (reached[0], opened[0]) == ("db.session.open", True)
        assert "db.statement.before" in reached[:commit]  # its reads of the mark, its schema
        assert reached[commit + 1] == "db.commit.after"
    finally:
        store.close()


def test_an_open_that_fails_before_its_commit_leaves_an_empty_database(db_target: str) -> None:
    """A schema is made and marked in one transaction or not at all: a database whose first
    open died before its commit is opened again as the empty one it is."""
    with (
        failpoints.install({"db.commit.before": failpoints.crash()}),
        pytest.raises(failpoints.Crash),
    ):
        AuditStore(db_target)
    assert db_module.found_version(db_target, ENGINE_SCHEMA) is None  # no table, no mark
    with AuditStore(db_target) as store:
        hold(store)
        assert store.verify()["ok"] is True
    assert db_module.found_version(db_target, ENGINE_SCHEMA) == ENGINE_SCHEMA.version


def test_a_failure_before_the_commit_keeps_nothing(store: AuditStore) -> None:
    with (
        failpoints.install({"db.commit.before": failpoints.fail(Boom("before the commit"))}),
        pytest.raises(Boom),
    ):
        hold(store)
    assert store.holds(everyone=True) == []
    assert chained(store) == []
    # The connection it failed on is given back whole: the next write is kept.
    kept = hold(store)
    assert [found["id"] for found in store.holds(everyone=True)] == [kept["id"]]
    assert store.verify()["ok"] is True


def test_a_crash_after_the_commit_keeps_the_write_and_drops_the_answer(store: AuditStore) -> None:
    with (
        failpoints.install({"db.commit.after": failpoints.crash()}),
        pytest.raises(failpoints.Crash),
    ):
        hold(store)  # its caller is never answered
    assert len(store.holds(everyone=True)) == 1
    assert [event["event"] for event in chained(store)] == ["automation.held"]
    assert store.verify()["ok"] is True


def test_a_failure_in_the_middle_of_a_record_rolls_the_whole_record_back(
    store: AuditStore, tmp_path: Path
) -> None:
    decide = Decision.from_path(writing(tmp_path), store=store)

    def at_the_chain(name: str, context: Mapping[str, Any]) -> None:
        if context["sql"].lstrip().startswith("INSERT INTO audit_events"):
            raise Boom("at the chain's insert")

    with failpoints.install({"db.statement.before": at_the_chain}), pytest.raises(Boom):
        decide(message(REFILL))
    assert store.query() == [] and chained(store) == []  # its row went with its event
    recorded = decide(message(REFILL))
    assert [item["id"] for item in store.query()] == [recorded.id]
    assert store.verify()["ok"] is True


def test_a_statement_that_ran_is_followed_by_its_point(store: AuditStore) -> None:
    ran: list[str] = []

    def after(name: str, context: Mapping[str, Any]) -> None:
        ran.append(context["sql"].split()[0])

    with failpoints.install({"db.statement.after": after}):
        with store._db.session(exclusive=True) as db:
            db.all("SELECT 1 AS one")
            db.all("SELECT 2 AS two")
        assert ran == ["SELECT", "SELECT"]
        hold(store)  # a write sent with its commit: its point is the commit's, not a statement's
    assert ran == ["SELECT", "SELECT"]


# -- a busy store, tried again on the engine's clock ---------------------------------------------


def busy(times: int) -> failpoints.Action:
    """A store too busy to give its lock, the first `times` it is asked for."""
    left = [times]

    def refuse(name: str, context: Mapping[str, Any]) -> None:
        if context["lock"] and left[0]:
            left[0] -= 1
            raise StoreBusy("lock")

    return refuse


class OnlyTheClock:
    """The operating system's time as `core/clock.py` reads it, but its sleep: a wait that
    reaches this one was made on the operating system's clock."""

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)

    def sleep(self, seconds: float) -> None:
        raise AssertionError("waited on the operating system's clock")


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
def test_a_busy_record_is_tried_again_after_waits_a_seed_fixes_on_the_engines_clock(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = writing(tmp_path)
    monkeypatch.setattr(clock, "_time", OnlyTheClock())

    def waits(name: str, seed: int) -> list[float]:
        """The waits between the tries of a record whose first two meet a busy store."""
        now = [1000.0]
        slept: list[float] = []

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            now[0] += seconds

        with a_database(kind, tmp_path, name) as target, AuditStore(target) as store:
            decide = Decision.from_path(folder, store=store)
            with (
                ids.seeded(seed),
                clock.override(
                    utc=lambda: EPOCH + timedelta(seconds=now[0]),
                    monotonic=lambda: now[0],
                    sleep=sleep,
                ),
                failpoints.install({"db.session.open": busy(2)}),
            ):
                decided = decide(message(REFILL))
            assert store.get(decided.id) is not None  # its third try was kept
            assert store.verify()["ok"] is True
        return slept

    first, again, other = waits("first", 7), waits("again", 7), waits("other", 8)
    assert len(first) == 2 and first == again and first != other
    # Each is drawn up to a ceiling that doubles: 0.1 s after the first refusal, then 0.2 s.
    assert 0 <= first[0] <= db_module.RETRY_FIRST_S * 2
    assert 0 <= first[1] <= db_module.RETRY_FIRST_S * 4


def test_work_refused_past_a_thousand_times_waits_its_longest_and_raises_only_store_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each wait's ceiling doubles up to `RETRY_LONGEST_S` and stays there, however many times
    the store refuses: worked out as `2.0 ** refusals`, the 1,024th refusal overflowed
    (`OverflowError`, where the caller is told only of `StoreBusy`). With waits of nothing, a
    far instant is reached only after that many."""
    now = [0.0]
    ceilings: list[float] = []
    refusals = [0]

    def refused() -> None:
        refusals[0] += 1
        raise StoreBusy("lock")

    def jitter(most: float) -> float:
        ceilings.append(most)
        return 0.0 if len(ceilings) < 1_500 else most

    monkeypatch.setattr(ids, "jitter", jitter)
    with (
        clock.override(
            utc=lambda: EPOCH,
            monotonic=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
        ),
        pytest.raises(StoreBusy),
    ):
        db_module.retried(refused, until=1_510.0)
    assert refusals[0] > 1_024
    assert ceilings[:6] == [0.1, 0.2, 0.4, 0.8, 1.0, 1.0]
    assert set(ceilings[4:]) == {db_module.RETRY_LONGEST_S}


def test_a_wait_on_the_clock_is_the_operating_systems_unless_an_override_gives_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waited: list[tuple[str, float]] = []

    class Recording(OnlyTheClock):
        def sleep(self, seconds: float) -> None:
            waited.append(("os", seconds))

    monkeypatch.setattr(clock, "_time", Recording())
    clock.sleep(0.25)
    with clock.override(utc=lambda: EPOCH, monotonic=lambda: 0.0):
        clock.sleep(0.5)  # an override that moves time only still waits for real
    with clock.override(
        utc=lambda: EPOCH, monotonic=lambda: 0.0, sleep=lambda s: waited.append(("given", s))
    ):
        clock.sleep(0.75)
    assert waited == [("os", 0.25), ("os", 0.5), ("given", 0.75)]
    # The store's retries wait there and nowhere else.
    assert references(ast.parse((SRC / "core/db.py").read_text()), {"time.sleep"}) == []


# -- a decision's points ---------------------------------------------------------------------


def counting() -> tuple[list[int], Callable[[Any], str | None]]:
    """A hold source that says no hold is in force, and how often it was asked."""
    reads = [0]

    def on_hold(agent: Any) -> str | None:
        reads[0] += 1
        return None

    return reads, on_hold


def test_a_decision_reaches_its_points_in_order(store: AuditStore, tmp_path: Path) -> None:
    reads, on_hold = counting()
    decide = Decision.from_path(writing(tmp_path), store=store, hold_source=on_hold)
    reached: list[str] = []
    seen: dict[str, tuple[int, int]] = {}

    def see(name: str, context: Mapping[str, Any]) -> None:
        reached.append(name)
        if name.startswith("decision."):
            with failpoints.install(every=lambda name, context: None):  # this read is not noted
                seen[name] = (reads[0], len(store.query()))

    with failpoints.install(every=see):
        decided = decide(message(REFILL))
    points = [name for name in reached if name.startswith("decision.")]
    assert points == ["decision.hold.after_read", "decision.record.before", "decision.record.after"]
    # The holds were read, once, when the first is reached; nothing is recorded until the last.
    assert seen == {
        "decision.hold.after_read": (1, 0),
        "decision.record.before": (1, 0),
        "decision.record.after": (1, 1),
    }
    # The record's own session lies between the two points of the record.
    before, after = reached.index("decision.record.before"), reached.index("decision.record.after")
    assert reached[before + 1] == "db.session.open" and reached[after - 1] == "db.commit.after"
    assert decided.outcome.value == "AUTO"


def test_an_authorization_reaches_its_point_between_its_reads_and_its_session(
    store: AuditStore, tmp_path: Path
) -> None:
    reads, on_hold = counting()
    decide = Decision.from_path(writing(tmp_path), store=store, hold_source=on_hold)
    decided = decide(message(REFILL))
    events = len(chained(store))
    reads[0] = 0
    reached: list[str] = []
    seen: list[tuple[int, int]] = []

    def see(name: str, context: Mapping[str, Any]) -> None:
        reached.append(name)
        if name == "decision.authorize.after_hold_read":
            with failpoints.install(every=lambda name, context: None):
                seen.append((reads[0], len(chained(store))))

    with failpoints.install(every=see):
        answer = decide.authorize_action(decided.id, "send_template", {"template": "refill_queued"})
    assert answer["disposition"] == "released"
    # The holds were read, and nothing chained, when the point is reached; its session follows.
    assert seen == [(1, events)]
    at = reached.index("decision.authorize.after_hold_read")
    assert reached[at + 1] == "db.session.open" and reached.count(reached[at]) == 1
    assert len(chained(store)) == events + 1


# -- upstream: a failure injected is placed as a real one is -------------------------------------


def asked_of(handler: Callable[[httpx.Request], httpx.Response]) -> tuple[list[str], Any]:
    """A transport that answers with `handler`, and the paths it was asked."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return handler(request)

    return asked, httpx.MockTransport(answer)


def post(client: httpx.Client) -> Any:
    return http.post_json(client, "https://agent.test/decide", {}, headers={}, timeout_s=5)


def test_a_provider_that_cannot_be_reached_fails_as_one_that_cannot() -> None:
    asked, transport = asked_of(lambda request: httpx.Response(200, json={"answers": {}}))
    unreachable = failpoints.fail(lambda: httpx.ConnectError("refused"))
    with httpx.Client(transport=transport) as client:
        assert post(client) == {"answers": {}} and asked == ["/decide"]
        with (
            failpoints.install({"upstream.provider.before": unreachable}),
            pytest.raises(ProviderError) as injected,
        ):
            post(client)
        assert asked == ["/decide"]  # nothing was sent

    def refuses(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with (
        httpx.Client(transport=httpx.MockTransport(refuses)) as client,
        pytest.raises(ProviderError) as real,
    ):
        post(client)
    assert (injected.value.code, str(injected.value)) == (real.value.code, str(real.value))


def test_a_providers_answer_lost_on_its_way_fails_the_call_it_answered() -> None:
    asked, transport = asked_of(lambda request: httpx.Response(200, json={"answers": {}}))
    with (
        httpx.Client(transport=transport) as client,
        failpoints.install({"upstream.provider.after": failpoints.fail(httpx.ReadError("cut"))}),
        pytest.raises(ProviderError) as lost,
    ):
        post(client)
    assert asked == ["/decide"]  # the service answered: its answer never arrived
    assert lost.value.code == "provider_unavailable"


def test_a_fhir_server_that_fails_is_a_read_that_failed_with_its_reason() -> None:
    patient = {"resourceType": "Patient", "id": "synthetic-1"}
    asked, transport = asked_of(
        lambda request: httpx.Response(
            200, json=patient, headers={"content-type": "application/fhir+json"}
        )
    )
    allowed = {"https://ehr.test"}
    with FhirClient("https://ehr.test/fhir", allowed=allowed, transport=transport) as ehr:
        assert ehr.read("Patient/synthetic-1") == patient
        for error, reason in (
            (httpx.ConnectError("refused"), "network"),
            (httpx.ReadTimeout("slow"), "timeout"),
        ):
            with (
                failpoints.install({"upstream.fhir.before": failpoints.fail(error)}),
                pytest.raises(FhirError) as failed,
            ):
                ehr.read("Patient/synthetic-1")
            assert failed.value.reason == reason
        assert asked == ["/fhir/Patient/synthetic-1"]  # asked once, before the failures
        with (
            failpoints.install({"upstream.fhir.after": failpoints.fail(httpx.ReadError("cut"))}),
            pytest.raises(FhirError) as lost,
        ):
            ehr.read("Patient/synthetic-1")
        assert lost.value.reason == "network" and len(asked) == 2


def test_every_request_to_a_fhir_server_reaches_the_points(tmp_path: Path) -> None:
    """A read, a raw request (a Bulk export's) and a download: each is one request."""
    _, transport = asked_of(
        lambda request: httpx.Response(
            200, json={"resourceType": "Patient"}, headers={"content-type": "application/json"}
        )
    )
    reached: list[str] = []
    allowed = {"https://ehr.test"}
    with (
        FhirClient("https://ehr.test/fhir", allowed=allowed, transport=transport) as ehr,
        failpoints.install(every=noted(reached)),
    ):
        ehr.read("Patient/synthetic-1")
        ehr._http.raw("GET", "https://ehr.test/fhir/$export")
        ehr._http.download(
            "https://ehr.test/fhir/file", tmp_path / "file.ndjson", headers=None, max_bytes=1000
        )
    assert reached == ["upstream.fhir.before", "upstream.fhir.after"] * 3


def test_an_alert_that_cannot_be_posted_is_a_delivery_that_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[str] = []

    def answered(url: str, **kwargs: Any) -> httpx.Response:
        posted.append(url)
        return httpx.Response(204)

    monkeypatch.setattr(alerts, "post_within", answered)
    settings = alerts.AlertSettings(webhook="https://hooks.test/synthetic")

    def send() -> alerts.Delivery:
        return alerts.send(
            settings, event="alerts.test", org=None, alerts=[], lines=[], attempts=1, timeout=1
        )

    assert send().delivered and len(posted) == 1
    unreachable = failpoints.fail(httpx.ConnectError("refused"))
    with failpoints.install({"upstream.alert.before": unreachable}):
        failed = send()
    assert (failed.status, failed.error, len(posted)) == (None, "ConnectError", 1)
    with failpoints.install({"upstream.alert.after": failpoints.fail(httpx.ReadError("cut"))}):
        lost = send()
    assert (lost.status, lost.error, len(posted)) == (None, "ReadError", 2)


# -- ids, nonces and waits: one source, the same under a seed ------------------------------------


def test_ids_are_random_as_they_were_unless_a_seed_fixes_them() -> None:
    one, other = ids.uuid4(), ids.uuid4()
    assert one != other and one.version == other.version == 4
    assert len(ids.token_hex(8)) == 16 and ids.token_hex(8) != ids.token_hex(8)
    assert len(ids.token_bytes(12)) == 12 and ids.token_bytes(32) != ids.token_bytes(32)
    waits = [ids.jitter(0.5) for _ in range(100)]
    assert all(0 <= wait <= 0.5 for wait in waits) and len(set(waits)) > 1
    assert ids.jitter(0.0) == 0.0


def drawn() -> tuple[Any, ...]:
    return (ids.uuid4(), ids.token_hex(8), ids.token_bytes(12), ids.uuid4(), ids.jitter(0.25))


def test_a_seed_fixes_every_draw_and_ends_with_its_block() -> None:
    with ids.seeded(41):
        first = drawn()
        with ids.seeded(99):
            inner = drawn()
        after_inner = drawn()
    with ids.seeded(41):
        again = drawn()
        assert drawn() == after_inner  # the outer seed's draws went on where they stopped
    with ids.seeded(99):
        assert drawn() == inner
    assert first == again and first != inner
    # What a seed draws is what the engine draws without one: a version 4 UUID, as many bytes.
    made = first[0]
    assert (made.version, made.variant) == (4, uuid.RFC_4122)
    assert uuid.UUID(str(made)) == made and made != first[3]
    assert len(first[1]) == 16 and len(first[2]) == 12 and 0 <= first[4] <= 0.25
    assert drawn() != first  # outside the block: random again


def test_a_seed_is_its_contexts_and_a_copy_of_the_context_shares_it() -> None:
    apart: list[str] = []
    shared: list[str] = []

    def in_a_thread(target: Callable[[], None]) -> None:
        thread = threading.Thread(target=target)
        thread.start()
        thread.join()

    with ids.seeded(5):
        in_a_thread(lambda: apart.append(ids.token_hex(8)))
        copied = contextvars.copy_context()
        in_a_thread(lambda: copied.run(lambda: shared.append(ids.token_hex(8))))
        second = ids.token_hex(8)
    with ids.seeded(5):
        # The copy drew the seed's first, and this context its second: one source, in order.
        assert [ids.token_hex(8), ids.token_hex(8)] == [shared[0], second]
    assert apart[0] not in (shared[0], second)


def test_the_routed_modules_draw_nothing_of_their_own() -> None:
    drew = {rel: references(ast.parse((SRC / rel).read_text()), OWN_SOURCES) for rel in ROUTED}
    assert {rel: found for rel, found in drew.items() if found} == {}


@pytest.mark.parametrize(
    "source",
    [
        "import uuid\n\ndef new_id():\n    return str(uuid.uuid4())\n",
        "from uuid import uuid4 as make\n\nNEW = make\n",
        "import secrets\n\nsalt = secrets.token_bytes(32)\n",
        "from secrets import token_hex\n\ndef hold_id():\n    return token_hex(8)\n",
        "import os\n\nnonce = os.urandom(12)\n",
        "import random\n\nwait = random.uniform(0.0, 1.0)\n",
    ],
)
def test_the_walk_finds_a_draw_however_it_is_imported(source: str) -> None:
    assert references(ast.parse(source), OWN_SOURCES)


def ticking(step_ms: int = 7) -> tuple[Callable[[], datetime], Callable[[], float]]:
    """A clock that moves `step_ms` each time it is read: the same readings every run."""
    read = [0]

    def monotonic() -> float:
        read[0] += 1
        return read[0] * step_ms / 1000

    def utc() -> datetime:
        return EPOCH + timedelta(seconds=monotonic())

    return utc, monotonic


def written_by(target: str, folder: Path, *, seed: int | None) -> dict[str, Any]:
    """One piece of work on an empty store under PHI mode `encrypt`, and every byte it wrote
    that a draw decides: a decision held for a person with two texts and two actions (its id,
    its actions' ids, each note's id, salt and nonce, its sealed input), its review with a
    note, a rating with one, an action asked for afterwards, a hold, and the chain's head."""
    utc, monotonic = ticking()
    policy = PhiPolicy(mode="encrypt", key=PHI_KEY, hash_key=INPUT_HASH_KEY)
    with (
        nullcontext() if seed is None else ids.seeded(seed),
        clock.override(utc=utc, monotonic=monotonic, chain_uses_clock=True),
        AuditStore(target, phi=policy) as store,
    ):
        decide = Decision.from_path(folder, store=store)
        decided = decide(message(LETTER))
        held = store.get(decided.id, reader="a reviewer")
        assert held is not None
        named = [action["id"] for action in held["actions"] if action["disposition"] == "held"]
        store.resolve_review(
            decided.id,
            final_label="refill",
            reviewer="a reviewer",
            note="A synthetic note.",
            texts=RELEASE,
            release_actions=named,
        )
        store.record_feedback(decided.id, rating="up", reporter="a reviewer", note="Synthetic.")
        asked = decide.authorize_action(decided.id, "send_template", {"template": "received"})
        held_by = hold(store)
        with store._db.session(exclusive=False) as db:
            notes = db.all("SELECT id, event, sealed FROM notes ORDER BY id")
            sealed = db.all("SELECT decision_id, ciphertext, details FROM decision_inputs")
            feedback = db.all("SELECT id FROM feedback ORDER BY id")
        events = chained(store)
        assert store.verify()["ok"] is True
    return {
        "decision": decided.id,
        "actions": [action.id for action in decided.actions or ()],
        "asked": asked["id"],
        "hold": held_by["id"],
        "notes": notes,
        "sealed": sealed,
        "feedback": feedback,
        "note_refs": [event["payload"].get("note_ref") for event in events],
        "latency_ms": decided.latency_ms,
        "head": events[-1]["hash"],
        "events": [(event["event"], event["hash"]) for event in events],
    }


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
def test_seeded_work_writes_the_same_bytes_twice_and_unseeded_work_never(
    kind: str, tmp_path: Path
) -> None:
    folder = writing(tmp_path)
    wrote = []
    for name, seed in (("first", 11), ("again", 11), ("other", 12), ("unseeded", None)):
        with a_database(kind, tmp_path, name) as target:
            wrote.append(written_by(target, folder, seed=seed))
    first, again, other, unseeded = wrote
    assert first == again
    # Every one of them is a draw: another seed, or none, changes each.
    for key in ("decision", "actions", "asked", "hold", "notes", "sealed", "feedback", "head"):
        assert first[key] != other[key], key
        assert first[key] != unseeded[key], key
    # A note's commitment is a hash over its salt, and each note is sealed under its nonce:
    # two texts, three proposed actions, the review's note, the rating's, the action asked for.
    refs = [ref for ref in first["note_refs"] if ref]
    assert len(refs) == 8 and refs != [ref for ref in other["note_refs"] if ref]
    assert all(str(note["sealed"]).startswith("v2:") for note in first["notes"])
    assert first["latency_ms"] == other["latency_ms"] > 0  # the clock's, not a draw


# -- a serving that reads no recall in the background ---------------------------------------------


def test_a_serving_told_not_to_starts_no_thread_to_read_a_registrys_recalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several instances in one process (a simulation's) start no thread of their own: an
    agent from a registry starts a read of its recalls with its first decision, unless its
    serving was built without one."""
    registry = "https://registry.test"
    pulled = replace(
        load_agent(writing(tmp_path), origin="hub"), origin_record={"registry": registry}
    )
    monkeypatch.setattr(
        serving_module, "discover", lambda paths: SimpleNamespace(agents=[pulled], problems={})
    )
    read_on: list[str] = []
    read = threading.Event()

    def listed(asked: str, **how: Any) -> list[dict[str, Any]]:
        read_on.append(threading.current_thread().name)
        read.set()
        return []

    monkeypatch.setattr(recalls, "fetch_yanks", listed)
    monkeypatch.setattr(recalls, "fetch_signs", lambda asked: False)

    def serving(store: AuditStore, **how: Any) -> serving_module.Serving:
        return serving_module.start_serving(
            store=store,
            agents_paths=None,
            providers=None,
            default_providers=None,
            datasets_dir=None,
            sign_in=None,
            ehrs={},
            cds=None,
            phi=PhiPolicy(),
            budget=None,
            validation="warn",
            deadline_s=120.0,
            connection_for=lambda agent_id: None,
            **how,
        )

    with AuditStore(str(tmp_path / "quiet.db")) as store:
        quiet = serving(store, recall_background=False)
        decided = quiet.decision_for(pulled.id)(message(REFILL))
        assert not read.wait(0.3) and read_on == []
        # Nothing read its registry, so it is held, as an agent whose registry is unread is.
        assert decided.outcome.value == "HUMAN_REVIEW"
        quiet.recall_watch.refresh(registry)  # read by hand, on this thread
        assert read_on == [threading.current_thread().name]
    read.clear()
    with AuditStore(str(tmp_path / "watching.db")) as store:
        watching = serving(store)  # as a server builds it: the read starts with the decision
        watching.decision_for(pulled.id)(message(REFILL))
        assert read.wait(10)
        assert read_on[-1] != threading.current_thread().name
