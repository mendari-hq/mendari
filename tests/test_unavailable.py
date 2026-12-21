# SPDX-License-Identifier: Apache-2.0
"""Work that cannot be done now is never mistaken for work that failed (ADR-0029).

`Unavailable` is a store whose database is busy (`StoreBusy`) or writes nothing
(`WritesRefused`), or a process that runs as much as it may (`Overloaded`): nothing of the
work was done, and a route answers `503`. Code that catches `MendariError` to make an answer of
its own (a 404, a 422, a job failed, a token taken as broken, an agent listed as unbuildable, a
chain reported broken) would make one of a wait that ran out. So:

- **Every `try` in the package that catches `MendariError` says first what it does with
  `Unavailable`**: `except Unavailable: raise`, or an answer of its own. A clause that only
  re-raises needs none, and a boundary whose own answer is right for it too is listed in
  `BOUNDARIES` with why.
- **A provider answers it with its own error** (`ProviderError("unavailable")`), as it answers
  every expected failure: the call is not made, and the decision, recorded, goes to a person.
- **Where each such answer was wrong before** (the second engineer's review of the wave found
  each one), it is now a `503` with a `Retry-After`, the provider's `unavailable`, or the work
  resumed.

A busy store is made as `tests/test_store_busy.py` makes one, except in the registry's case,
where another connection really holds the write lock: the store's method refuses with
`StoreBusy`, which is what `PostgresBackend._transaction` raises when a bounded wait runs out."""

from __future__ import annotations

import ast
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari.core.agent_store import AgentStore
from mendari.core.connections import ConnectionStore
from mendari.errors import (
    AccountRefused,
    ChainHeadUnreadable,
    ConnectionsFull,
    Cut,
    DecisionUnrecorded,
    EvaluationCut,
    EvaluationUnrecorded,
    Exhausted,
    JobCaseUnfinished,
    JobPaused,
    JobWaiting,
    LookupUnavailable,
    MendariError,
    NotMigrated,
    OutboundFailed,
    OutOfResources,
    Overloaded,
    PartlyDone,
    ProviderError,
    Stopping,
    StoreBusy,
    Unavailable,
    WriterFenced,
    WritesRefused,
)
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.hub.registry import create_registry_app
from mendari.server import serving
from mendari.server.app import create_app
from tests.conftest import ROOT, message
from tests.support.timing import time_bound
from tests.test_agent_connections import (  # noqa: F401 - fixtures, two of them on their own
    AT,
    DEMO,
    agent,
    looked_up,
    outside,
    put,
    serving_the_agent,
)
from tests.test_agent_provider import agent_response, make_agent_provider
from tests.test_hub_routes import REFILL
from tests.test_registry_mount import APP as MOUNT_APP
from tests.test_registry_mount import sign_in_on as mount_sign_in_on
from tests.test_store_jobs import _author, _copy, _dataset, _job
from tests.test_store_promotion import _decide, _promoted
from tests.test_store_uploads import ORG_A, Store, store_world

PACKAGE = ROOT / "src" / "mendari"
# Where a remote call's daily budget is counted: a busy store there stops the call, as in a
# provider (file under src/mendari, function).
BUDGET = ("core/decision.py", "acquire")
# Boundaries whose own answer to a `MendariError` is right for `Unavailable` too, by file under
# src/mendari and function: what each does with it.
BOUNDARIES = {
    ("mcp.py", "_call"): "a tool's error for the MCP client, in Mendari's words: try again",
    ("install.py", "main"): "the installer's last word: one line on stderr and exit 1",
    ("core/db.py", "outcome"): "a cut COMMIT's fate not told (ADR-0033): never `Unavailable`, "
    "which says nothing was kept, but None, and the cut's own driver's error stands",
    ("core/recovery/lane.py", "recording"): "an erasure refused or its store busy is the same "
    "here: nothing was committed, the journal is told so, and the error goes on",
}


# -- the rule, held over the package ---------------------------------------------------------


def _names(node: ast.expr | None) -> set[str]:
    if node is None:
        return {"<bare>"}
    if isinstance(node, ast.Tuple):
        return {name for element in node.elts for name in _names(element)}
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    return set()


def _only_reraises(handler: ast.ExceptHandler) -> bool:
    [*rest, last] = handler.body
    return not rest and isinstance(last, ast.Raise) and last.exc is None


def _handlers() -> Iterator[tuple[str, str, ast.Try, list[ast.ExceptHandler]]]:
    """Every `try` of the package with its handlers: (file under src/mendari, function)."""
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        owner: dict[int, str] = {}
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                for node in ast.walk(function):
                    owner[id(node)] = function.name  # the innermost function wins
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                yield (
                    path.relative_to(PACKAGE).as_posix(),
                    owner.get(id(node), ""),
                    node,
                    node.handlers,
                )


def _unguarded() -> list[tuple[str, str, int]]:
    """The clauses catching `MendariError` with no clause for `Unavailable` ahead of them."""
    found = []
    for file, function, _, handlers in _handlers():
        guarded = False
        for handler in handlers:
            caught = _names(handler.type)
            if "Unavailable" in caught:
                guarded = True
            elif "MendariError" in caught and not guarded and not _only_reraises(handler):
                found.append((file, function, handler.lineno))
    return found


def test_every_clause_catching_a_mendari_error_lets_unavailable_through_first() -> None:
    unguarded = [
        f"src/mendari/{file}:{line} ({function})"
        for file, function, line in _unguarded()
        if (file, function) not in BOUNDARIES
    ]
    assert not unguarded, (
        "these catch MendariError, and so a busy store, with nothing for Unavailable ahead of "
        "them: add `except Unavailable: raise` above (or an answer of its own), or list a "
        f"boundary in BOUNDARIES with why: {unguarded}"
    )


def test_each_boundary_listed_still_catches_and_the_rule_sees_what_it_should() -> None:
    sites = {(file, function) for file, function, _ in _unguarded()}
    assert set(BOUNDARIES) <= sites, f"no longer a boundary: {set(BOUNDARIES) - sites}"
    # The rule reads what the package writes: one try of each kind, as it would be written.
    sample = ast.parse(
        "try:\n    pass\nexcept Unavailable:\n    raise\nexcept MendariError:\n    pass\n"
        "try:\n    pass\nexcept (KeyError, MendariError):\n    pass\n"
        "try:\n    pass\nexcept MendariError:\n    raise\n"
    )
    tries = [node for node in sample.body if isinstance(node, ast.Try)]
    assert [_names(t.handlers[-1].type) for t in tries] == [
        {"MendariError"},
        {"KeyError", "MendariError"},
        {"MendariError"},
    ]
    assert [_only_reraises(t.handlers[-1]) for t in tries] == [False, False, True]


def test_a_provider_answers_unavailable_with_its_own_error() -> None:
    """Providers raise nothing but `ProviderError` for an expected failure (CLAUDE.md): a busy
    store there is the failure `store_busy` makes (`unavailable`), never let through. Made
    there, it marks the run the call belongs to (an evaluation's, a connection's check), which
    then makes no other call and is never kept (re-check, R1): so does the budget's count."""
    wrong = []
    for file, function, _, handlers in _handlers():
        if not (file.startswith("providers/") or (file, function) == BUDGET):
            continue
        for handler in handlers:
            if not _names(handler.type) & {"Unavailable", "StoreBusy", "WritesRefused"}:
                continue
            raised = [node.exc for node in ast.walk(handler) if isinstance(node, ast.Raise)]
            if not any(
                isinstance(exc, ast.Call) and _names(exc.func) == {"store_busy"} for exc in raised
            ):
                wrong.append(f"src/mendari/{file}:{handler.lineno} ({function})")
    assert not wrong, f"a busy store stops a call without marking its run: {wrong}"


def test_the_failure_of_a_call_a_busy_store_stopped_is_made_in_one_place() -> None:
    """`unavailable` is the code of a call a busy store stopped and of nothing else: the one
    place that makes it (`providers/base.py`: `store_busy`, and the refusal of every later
    call of a run the deployment cut short, `refuse_if_cut`) is where its run is marked."""
    made = []
    for path in sorted(PACKAGE.rglob("*.py")):
        file = path.relative_to(PACKAGE).as_posix()
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if (
                isinstance(node, ast.Call)
                and _names(node.func) == {"ProviderError"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "unavailable"
            ):
                made.append(file)
    assert sorted(made) == ["providers/base.py", "providers/base.py"], made


def test_each_kind_of_unavailable_is_one_and_still_a_mendari_error() -> None:
    """Every error raised on purpose derives from MendariError (`errors.py`), these too."""
    for kind in (
        StoreBusy,
        DecisionUnrecorded,
        EvaluationUnrecorded,
        WritesRefused,
        NotMigrated,
        WriterFenced,
        ChainHeadUnreadable,
        Overloaded,
        Cut,
        Stopping,
        Exhausted,
        ConnectionsFull,
        OutOfResources,
        OutboundFailed,
        AccountRefused,
        EvaluationCut,
        JobWaiting,
        JobCaseUnfinished,
        JobPaused,
        LookupUnavailable,
        PartlyDone,
    ):
        assert issubclass(kind, Unavailable) and issubclass(kind, MendariError), kind
    # Every way the deployment cuts a run short is a `Cut`, which an evaluation's refusal carries.
    for kind in (
        Stopping,
        Exhausted,
        ConnectionsFull,
        OutOfResources,
        OutboundFailed,
        AccountRefused,
    ):
        assert issubclass(kind, Cut), kind


# -- where each answer was wrong ---------------------------------------------------------------


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


@pytest.fixture
def site(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from serving_the_agent(db_target, tmp_path, monkeypatch)


def busy_once(monkeypatch: pytest.MonkeyPatch, owner: type, name: str, wait: str) -> list[int]:
    """The first call of `owner.name` meets a busy store; later ones run as they would."""
    real = getattr(owner, name)
    calls: list[int] = []

    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise StoreBusy(wait)  # type: ignore[arg-type]
        return real(self, *args, **kwargs)

    monkeypatch.setattr(owner, name, method)
    return calls


def busy_answer(response: Any) -> bool:
    """A 503 with a `Retry-After` (an answer of the test client's own `httpx`)."""
    return response.status_code == 503 and "retry-after" in response.headers


def test_a_busy_store_during_a_jobs_slice_is_a_503_and_the_job_runs_on(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It used to fail the job for good: a slice that met a busy store wrote the job failed."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)  # one case a slice
    digest = _copy(world)
    dataset = _dataset(world, digest).json()
    job = _job(world, version=digest, dataset={"id": dataset["id"]})
    calls = busy_once(monkeypatch, AgentStore, "checked_dataset", "connection")
    step = world.client.post(f"/api/store/jobs/{job['id']}/advance", headers=_author(world))
    again = world.client.post(f"/api/store/jobs/{job['id']}/advance", headers=_author(world))
    assert calls and busy_answer(step), step.text
    assert again.json()["state"] in ("running", "queued", "done"), again.json()


def test_a_busy_store_on_the_stores_routes_is_a_503_not_a_422(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft's tests, a job made, and two jobs compared: each said 422 ("cannot run")."""
    digest = _copy(world)
    dataset = _dataset(world, digest).json()
    busy_once(monkeypatch, AgentStore, "load", "lock")
    tests = world.client.post(f"/api/store/versions/{digest}/tests", headers=_author(world))
    busy_once(monkeypatch, JobStore, "create", "statement")
    made = world.client.post(
        "/api/store/jobs",
        json={"version": digest, "dataset": {"id": dataset["id"]}},
        headers=_author(world),
    )

    def compare_busy(*args: Any, **kwargs: Any) -> Any:
        raise StoreBusy("connection")

    monkeypatch.setattr(store_jobs, "compare_jobs", compare_busy)
    monkeypatch.setattr(JobStore, "job", lambda self, org, job_id: {"dataset": {"id": "x"}})
    compared = world.client.get(
        "/api/store/comparisons", params={"draft": "a", "current": "b"}, headers=_author(world)
    )
    assert [busy_answer(r) for r in (tests, made, compared)] == [True] * 3, [
        (r.status_code, r.text[:120]) for r in (tests, made, compared)
    ]


def test_a_provider_whose_connection_meets_a_busy_store_is_unavailable_not_a_broken_token(
    agent: Any,  # noqa: F811
) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json=agent_response())

    provider = make_agent_provider(agent, handler)

    def busy(agent_id: str) -> Any:
        raise StoreBusy("connection")

    provider.use_connection(busy)
    with pytest.raises(ProviderError) as raised:
        provider.answer(message("refill"))
    assert raised.value.code == "unavailable" and not sent, raised.value


def test_a_decision_whose_connection_meets_a_busy_store_goes_to_a_person_as_unavailable(
    site: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It used to be recorded as a token that does not open (`credential_unavailable`)."""
    assert put(site).status_code == 200
    monkeypatch.setattr(serving, "HOLD_SECONDS", 0.0)  # every look-up reads the store
    busy_once(monkeypatch, ConnectionStore, "resolve", "connection")
    answer = site.client.post(
        f"/api/agents/{DEMO}/decide", json=REFILL, headers=site.as_(ORG_A, "reviewer")
    )
    body = answer.json()
    failures = set((body.get("errors") or {}).values())
    assert answer.status_code == 200 and body["outcome"] != "AUTO", body
    assert "unavailable" in failures and "credential_unavailable" not in failures, body


def test_a_busy_store_is_a_503_for_a_promoted_agent_and_never_a_cached_404(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _promoted(world)  # the promotion cleared this organization's cache of promoted versions
    agent_id = f"{ORG_A}/inbox-router"
    busy_once(monkeypatch, AgentStore, "version", "connection")
    first = _decide(world, agent_id)
    second = _decide(world, agent_id)  # the store answers now, and nothing was cached
    assert busy_answer(first), first.text
    assert second.status_code == 200, second.text


def test_the_connection_check_meeting_a_busy_store_is_a_503_not_a_500(
    site: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = site.client.post(
        "/api/store/copies",
        json={"agent": DEMO, "name": "portal-copy"},
        headers=site.as_(ORG_A, "agent_author"),
    )
    assert made.status_code == 201, made.text
    at = f"/api/connections/{ORG_A}/portal-copy"
    assert site.client.get(at, headers=site.as_(ORG_A, "admin")).status_code == 200
    real = AgentStore.versions
    calls: list[int] = []

    def second_busy(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise StoreBusy("connection")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(AgentStore, "versions", second_busy)
    loose = TestClient(
        site.client.app, base_url=str(site.client.base_url), raise_server_exceptions=False
    )
    checked = loose.post(f"{at}/check", headers={**site.client.headers, **site.as_(ORG_A, "admin")})
    assert busy_answer(checked), (checked.status_code, checked.text[:200])


def test_the_connection_check_whose_connection_meets_a_busy_store_is_a_503(
    site: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check's call reads the organization's connection first: a busy store there says
    nothing of the service, and was answered `200` "It could not answer." (re-check, R1)."""
    assert put(site).status_code == 200
    monkeypatch.setattr(serving, "HOLD_SECONDS", 0.0)  # every look-up reads the store
    calls = busy_once(monkeypatch, ConnectionStore, "resolve", "connection")
    checked = site.client.post(f"{AT}/check", headers=site.as_(ORG_A, "admin"))
    assert calls and busy_answer(checked), (checked.status_code, checked.text[:200])
    again = site.client.post(f"{AT}/check", headers=site.as_(ORG_A, "admin"))
    assert again.status_code == 200, again.text  # the store answers: the check runs


@contextmanager
def registry_at(where: str, target: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A registry on `target`, standalone (`mendari registry serve`) or under an engine
    (`MENDARI_REGISTRY=on`, on the engine's database), with a client whose `/v1/...` reaches it."""
    if where == "standalone":
        with TestClient(create_registry_app(target), raise_server_exceptions=False) as client:
            yield client
        return
    mount_sign_in_on(monkeypatch)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    app = create_app(db_path=target)
    try:
        with TestClient(
            app, base_url=f"{MOUNT_APP}/registry", raise_server_exceptions=False
        ) as client:
            yield client
    finally:
        app.state.registry_store.close()


@pytest.mark.parametrize("where", ["standalone", "mounted"])
def test_a_busy_registry_store_is_a_503_with_retry_after_not_a_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Another instance really holds the registry database's write lock past the lock's bound,
    and every request's rate bucket (a write) meets it: the registry served on its own, and the
    one an engine mounts at `/registry` on its own database, answer alike. Nothing is
    patched."""
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.3")
    monkeypatch.setenv("MENDARI_REGISTRY_RATE_LIMITS", "on")
    target = tmp_path / "registry.db"
    with registry_at(where, target, monkeypatch) as client:
        assert client.get("/v1/health").status_code == 200
        other = sqlite3.connect(target, isolation_level=None, check_same_thread=False)
        holding, release = threading.Event(), threading.Event()

        def write() -> None:
            other.execute("BEGIN IMMEDIATE")
            holding.set()
            release.wait(10)
            other.execute("ROLLBACK")

        thread = threading.Thread(target=write, daemon=True)
        thread.start()
        try:
            assert holding.wait(5)
            started = time.monotonic()
            answer = client.get("/v1/health")
            took = time.monotonic() - started
        finally:
            release.set()
            thread.join(5)
            other.close()
        after = client.get("/v1/health")
    assert busy_answer(answer) and took < time_bound(5), (
        answer.status_code,
        answer.text[:120],
        took,
    )
    assert 1 <= int(answer.headers["retry-after"]) <= 3, answer.headers
    assert answer.json()["error"] == "StoreBusy" and "busy" in answer.json()["detail"]
    assert after.status_code == 200, after.text
