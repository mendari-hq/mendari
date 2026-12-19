# SPDX-License-Identifier: Apache-2.0
"""An answer says what Mendari wrote, never what an exception nobody planned carried (the code
alerts 110 to 116, `py/stack-trace-exposure`).

Each route is met by an exception that holds `SECRET`. One of Python's is the server's fixed 500.
One of Mendari's own types, whose words were written for another reader, is named by its type:
in a job's reason to have failed, which is kept on its row and shown to everyone who reads the
job, in why a job is not made, why a version's tests do not run and why two jobs are not
compared, and in why an agent does not load. The last tests read the source: a store's refusal
quotes a caught exception only at the places listed, each with why its words are Mendari's, and
the store's jobs and routes quote none but a refusal written for their caller."""

from __future__ import annotations

import ast
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import Decision
from mendari.core import agent_store
from mendari.core.agent_store import AgentStore, PhiRejected, StoreError
from mendari.core.audit import AuditStore
from mendari.errors import (
    AgentValidationError,
    DatasetError,
    FhirError,
    HubError,
    MendariError,
    NotComparable,
    ProviderError,
)
from mendari.evals import behaviour_tests, paired
from mendari.evals.store_jobs import JobStore
from mendari.server import store_tests
from tests.conftest import DASHBOARD
from tests.support.registry import HTTPS
from tests.test_evaluation_replay import calls as calls
from tests.test_hub_client import hub as hub
from tests.test_hub_routes import Adopting
from tests.test_hub_routes import world as adopting
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_job_advance_replay import advance, job, stored
from tests.test_job_steps import refused_once
from tests.test_store_jobs import SERVED, _author, _copy, _dataset, _job, _run
from tests.test_store_pull_retry import send as pull
from tests.test_store_uploads import Store
from tests.test_store_uploads import world as world
from tests.test_version_test_replay import remote
from tests.test_version_test_replay import send as run_tests

__all__ = ["adopting"]

SRC = Path(agent_store.__file__).resolve().parents[1]
SECRET = "synthetic-secret-4f1d postgresql://operator:synthetic-password@10.0.0.7/mendari"
# Mendari's own types whose words are for another reader, as an unplanned one would reach a job.
FOREIGN: dict[str, Callable[[], MendariError]] = {
    "base": lambda: MendariError(SECRET),
    "fhir": lambda: FhirError(SECRET),
    "hub": lambda: HubError(SECRET),
    "provider": lambda: ProviderError("not_configured", SECRET),
}


def named(kind: str) -> str:
    """What an answer says of `FOREIGN[kind]`: its type, and a provider's fixed code."""
    return type(FOREIGN[kind]()).__name__ + (": not_configured" if kind == "provider" else "")


def raising(error: BaseException) -> Callable[..., Any]:
    def stop(*args: Any, **kwargs: Any) -> Any:
        raise error

    return stop


def outside(world: Any) -> TestClient:
    """The same server as a caller meets it: a bug is an answer, not the test's exception."""
    return TestClient(
        world.client.app, base_url=HTTPS, headers=DASHBOARD, raise_server_exceptions=False
    )


def is_silent(answer: Any) -> None:
    assert answer.status_code == 500, answer.text
    assert answer.json()["detail"] == "internal error"
    for part in SECRET.split():
        assert part not in answer.text and part not in str(answer.headers)


# -- an exception of another library's, at each place --------------------------------------------


@pytest.mark.parametrize("raised", [RuntimeError, ValueError, OSError, KeyError])
def test_an_unplanned_exception_never_reaches_the_answer(
    world: Store, monkeypatch: pytest.MonkeyPatch, raised: type[Exception]
) -> None:
    digest = _copy(world)
    ident = job(world, 1, name="second")
    client, who = outside(world), _author(world)
    stop = raising(raised(SECRET))
    admin = world.as_("clinic-a", "admin")
    with monkeypatch.context() as patch:
        patch.setattr(AuditStore, "hold_automation", stop)
        is_silent(client.post("/api/holds", json={"reason": "synthetic"}, headers=admin))
    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, "admit", stop)
        edit = {"files": [{"path": "CHANGELOG.md", "content": "synthetic\n"}]}
        is_silent(client.post(f"/api/store/versions/{digest}/edits", json=edit, headers=who))
    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, "add_dataset", stop)
        sent = {"name": "sample", "version": digest, "content": "{}\n"}
        is_silent(client.post("/api/store/datasets", json=sent, headers=who))
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "advance", stop)
        is_silent(client.post(f"/api/store/jobs/{ident}/advance", json={}, headers=who))


def test_an_unplanned_exception_while_adding_from_a_registry_never_reaches_the_answer(
    adopting: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    adopting.publish()
    monkeypatch.setattr(AgentStore, "admit_pulled", raising(RuntimeError(SECRET)))
    is_silent(pull(adopting, outside(adopting)))


# -- a person's details: the sentence is made of kinds and counts --------------------------------


def test_a_refusal_for_a_persons_details_says_kinds_and_counts_alone(
    world: Store, adopting: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = {"counts": {"phone": 2, "ssn": 1}, "findings": []}
    words = (
        "refused: files hold what reads as a person's details (phone 2, ssn 1); use synthetic "
        "data only"
    )
    refused = PhiRejected(report)
    refused.args = (SECRET,)  # whatever else the exception carries
    refused.add_note(SECRET)
    digest = _copy(world)
    adopting.publish()
    for method in ("admit", "add_dataset", "admit_pulled"):
        monkeypatch.setattr(AgentStore, method, raising(refused))
    edit = {"files": [{"path": "CHANGELOG.md", "content": "synthetic\n"}]}
    answers = [
        world.client.post(f"/api/store/versions/{digest}/edits", json=edit, headers=_author(world)),
        _dataset(world, digest),
        pull(adopting),
    ]
    for answer in answers:
        assert answer.status_code == 422, answer.text
        body = answer.json()
        assert (body["detail"], body["phi"]) == (words, report) and SECRET not in answer.text


# -- a version's tests, once paid for ------------------------------------------------------------


def test_a_paid_test_run_that_is_refused_says_the_refusals_own_sentence(
    sample: Sample, calls: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = remote(sample)
    refused = StoreError("The synthetic refusal.", 409)
    refused.args = (SECRET,)
    monkeypatch.setattr(store_tests, "_head", raising(refused))
    answer = run_tests(data)
    assert calls and answer.status_code == 409 and answer.json()["paid_again"], answer.text
    assert answer.json()["detail"] == f"The synthetic refusal. {store_tests.PAID_WARNING}"
    assert SECRET not in answer.text


# -- a job's reason to have failed ---------------------------------------------------------------


def _told_nowhere(world: Store, ident: str, answer: Any) -> str:
    """The job failed, and no reader of it, nor its row, holds the secret. Its reason."""
    assert answer.status_code == 200 and answer.json()["state"] == "failed", answer.text
    who = _author(world)
    read = world.client.get(f"/api/store/jobs/{ident}", headers=who)
    listed = world.client.get("/api/store/jobs", headers=who)
    kept = json.dumps(stored(world, ident), default=str)
    for part in SECRET.split():
        for text in (answer.text, read.text, listed.text, kept):
            assert part not in text
    assert read.json()["error"] == answer.json()["error"] == stored(world, ident)["error"]
    return str(answer.json()["error"])


@pytest.mark.parametrize("kind", FOREIGN)
@pytest.mark.parametrize("keyed", [True, False])
def test_a_job_that_cannot_run_keeps_the_type_of_an_error_written_for_another_reader(
    world: Store, monkeypatch: pytest.MonkeyPatch, kind: str, keyed: bool
) -> None:
    ident = job(world, 1)
    monkeypatch.setattr(JobStore, "_agent", raising(FOREIGN[kind]()))
    answer = advance(world, ident) if keyed else advance(world, ident, None)
    assert _told_nowhere(world, ident, answer) == f"the job could not go on ({named(kind)})"


@pytest.mark.parametrize("kind", FOREIGN)
def test_a_job_stopped_part_way_through_a_case_keeps_the_type_alone(
    world: Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    ident = job(world, 1)
    monkeypatch.setattr(Decision, "decide", raising(FOREIGN[kind]()))
    answer = advance(world, ident)
    assert "the job could not go on (" in _told_nowhere(world, ident, answer)


def test_a_job_whose_report_cannot_be_written_keeps_the_type_alone(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    whole = JobStore._agent
    asked: list[int] = []

    def once(self: JobStore, *args: Any) -> Any:
        asked.append(1)
        if len(asked) > 1:  # the slice found it; the report's step does not
            raise FhirError(SECRET)
        return whole(self, *args)

    monkeypatch.setattr(JobStore, "_agent", once)
    answer = advance(world, ident)
    assert _told_nowhere(world, ident, answer) == "the job could not go on (FhirError)"


def test_a_job_still_says_what_is_wrong_in_its_agent(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The words written for whoever made the job stay: a store's refusal and an agent's."""
    ident = job(world, 1)
    problem = AgentValidationError("clinic-a/router", ["missing file 'rules.yaml'"])
    monkeypatch.setattr(JobStore, "_agent", raising(problem))
    assert _told_nowhere(world, ident, advance(world, ident)) == str(problem)


@pytest.mark.parametrize("kind", FOREIGN)
@pytest.mark.parametrize("done", [0, 1])
def test_a_job_the_busy_store_could_not_end_names_the_type_once(
    world: Store, monkeypatch: pytest.MonkeyPatch, kind: str, done: int
) -> None:
    """The write that ends the job is refused, at a slice (`done` 0) and at the report (1), so
    the reason goes into the answer itself, inside a sentence that already says the job cannot
    go on."""
    ident = job(world, 1)
    whole = JobStore._agent
    asked: list[int] = []

    def agent(self: JobStore, *args: Any) -> Any:
        asked.append(1)
        if len(asked) > done:
            raise FOREIGN[kind]()
        return whole(self, *args)

    monkeypatch.setattr(JobStore, "_agent", agent)
    refused_once(monkeypatch, JobStore, "_fail")
    answer = advance(world, ident, None)
    assert answer.status_code == 503, answer.text
    assert answer.json()["detail"] == (
        f"The job keeps the {done} of 1 cases it has decided and cannot "
        f"{'be reported' if done else 'go on'} ({named(kind)}), and the database was too busy to "
        "end it. Advanced again, it is ended, with that reason."
    )
    ended = advance(world, ident, None)
    assert _told_nowhere(world, ident, ended) == f"the job could not go on ({named(kind)})"


# -- a job not made, tests not run, jobs not compared --------------------------------------------


def _is_named(answer: Any, words: str) -> None:
    assert (answer.status_code, answer.json()["detail"]) == (422, words), answer.text
    for part in SECRET.split():
        assert part not in answer.text and part not in str(answer.headers)


@pytest.mark.parametrize("kind", FOREIGN)
def test_a_job_not_made_names_an_error_written_for_another_reader(
    world: Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(JobStore, "_target", raising(FOREIGN[kind]()))
    sent = {"agent": SERVED, "dataset": {"name": "critical"}}
    answer = world.client.post("/api/store/jobs", json=sent, headers=_author(world))
    _is_named(answer, f"the job cannot be made ({named(kind)})")


@pytest.mark.parametrize("kind", FOREIGN)
def test_tests_that_cannot_run_name_an_error_written_for_another_reader(
    world: Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    digest = _copy(world)
    monkeypatch.setattr(behaviour_tests, "run_behaviour_tests", raising(FOREIGN[kind]()))
    answer = world.client.post(f"/api/store/versions/{digest}/tests", headers=_author(world))
    _is_named(answer, f"the tests cannot run: {named(kind)}")


@pytest.mark.parametrize("kind", FOREIGN)
def test_jobs_not_compared_name_an_error_written_for_another_reader(
    world: Store, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    ran = _run(world, _job(world, agent=SERVED, dataset={"name": "critical"})["id"])["id"]
    ask = {"draft": ran, "current": ran}

    def compared() -> Any:
        return world.client.get("/api/store/comparisons", params=ask, headers=_author(world))

    assert compared().status_code == 200
    monkeypatch.setattr(paired, "compare", raising(FOREIGN[kind]()))
    _is_named(compared(), f"the jobs cannot be compared ({named(kind)})")


def test_a_refusal_written_for_the_caller_keeps_its_words(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is wrong in the caller's agent or dataset, and why two runs are not comparable."""
    words = "sample.jsonl:3: each case needs an 'input' object"
    monkeypatch.setattr(JobStore, "_dataset", raising(DatasetError(words)))
    sent = {"agent": SERVED, "dataset": {"name": "critical"}}
    answer = world.client.post("/api/store/jobs", json=sent, headers=_author(world))
    assert (answer.status_code, answer.json()["detail"]) == (422, words)
    problem = AgentValidationError("clinic-a/router", ["missing file 'rules.yaml'"])
    for error in (StoreError("no such job", 404), NotComparable("A and B share no case"), problem):
        assert agent_store.answer_words(error, "unused") == str(error)


# -- why an agent does not load ------------------------------------------------------------------


@pytest.mark.parametrize("kind", FOREIGN)
def test_an_agent_that_does_not_load_names_an_unplanned_error_by_its_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    error = FOREIGN[kind]()
    monkeypatch.setattr(agent_store, "load_agent", raising(error))
    with pytest.raises(StoreError) as refused:
        agent_store._load(tmp_path)
    assert refused.value.said == f"the agent does not load ({type(error).__name__})"
    assert str(refused.value) == refused.value.said


# -- the source ----------------------------------------------------------------------------------

# Where a store's refusal quotes a caught exception, as (file, function): why its words are ours.
QUOTED = {
    ("core/agent_store.py", "_load"): "the loader's refusal: what is wrong in the sender's files",
    ("core/agent_store.py", "_org"): "`check_org_id`'s one sentence",
    ("core/agent_store.py", "admit_pulled"): "`refuse_site_cases`: files and counts",
    ("core/agent_store.py", "add_dataset"): "`load_dataset`: the line and what is wrong with it",
}
REFUSALS = ("StoreError", "StorageFull", "DatasetMoved", "PhiRejected")


NAMED = ("answer_words", "_reason")  # what names an error written for another reader by its type


def _quotes(node: ast.AST, name: str) -> bool:
    """Whether an expression takes anything of the exception `name` but its type's name, or
    what `NAMED` makes of it."""
    if isinstance(node, ast.Call) and ast.unparse(node.func) in NAMED:
        return False
    if isinstance(node, ast.Attribute) and ast.unparse(node) == f"type({name}).__name__":
        return False
    if isinstance(node, ast.Name) and node.id == name:
        return True
    return any(_quotes(child, name) for child in ast.iter_child_nodes(node))


def _quoting(tree: ast.Module) -> set[str]:
    found = set()
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for handler in ast.walk(function):
            if not isinstance(handler, ast.ExceptHandler) or handler.name is None:
                continue
            for call in ast.walk(handler):
                if isinstance(call, ast.Call) and ast.unparse(call.func) in REFUSALS:
                    values = [*call.args, *(keyword.value for keyword in call.keywords)]
                    if any(_quotes(value, handler.name) for value in values):
                        found.add(function.name)
    return found


def test_a_stores_refusal_quotes_a_caught_exception_only_where_listed() -> None:
    found = {
        (path.relative_to(SRC).as_posix(), name)
        for path in SRC.rglob("*.py")
        for name in _quoting(ast.parse(path.read_text()))
    }
    assert found == set(QUOTED)


def test_the_reading_of_the_source_tells_a_quote_from_a_type() -> None:
    body = "def f():\n    try:\n        g()\n    except ValueError as error:\n        raise "
    for quoted in ("StoreError(str(error))", 'StoreError(f"no: {error}", 409)'):
        assert _quoting(ast.parse(body + quoted)) == {"f"}
    for silent in (
        'StoreError(f"no ({type(error).__name__})")',
        'StoreError("no")',
        "StoreError(_reason(error))",
    ):
        assert _quoting(ast.parse(body + silent)) == set()


def _as_text(tree: ast.Module) -> set[tuple[str, str]]:
    """Each caught exception turned into text, as (what is caught, how): `str(error)`, or
    `error` inside an f-string."""
    found = set()
    for handler in ast.walk(tree):
        if not isinstance(handler, ast.ExceptHandler) or handler.name is None:
            continue
        for node in ast.walk(handler):
            text = (
                node.args[0]
                if isinstance(node, ast.Call) and ast.unparse(node.func) == "str" and node.args
                else node.value
                if isinstance(node, ast.FormattedValue)
                else None
            )
            if isinstance(text, ast.Name) and text.id == handler.name:
                assert handler.type is not None
                found.add((ast.unparse(handler.type), ast.unparse(node)))
    return found


@pytest.mark.parametrize("path", ["evals/store_jobs.py", "server/store_routes.py"])
def test_the_stores_jobs_and_routes_never_turn_a_caught_exception_into_text(path: str) -> None:
    assert _as_text(ast.parse((SRC / path).read_text())) == set()


def test_the_reading_of_the_source_finds_an_exception_turned_into_text() -> None:
    body = "try:\n    g()\nexcept MendariError as error:\n    "
    for quoted in ("stop(busy, cannot=str(error))", 'raise HTTPException(422, f"no: {error}")'):
        assert len(_as_text(ast.parse(body + quoted))) == 1
    assert _as_text(ast.parse(body + "stop(busy, cannot=answer_words(error))")) == set()
