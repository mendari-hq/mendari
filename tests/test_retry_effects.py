# SPDX-License-Identifier: Apache-2.0
"""Cut the application's own business COMMIT. MENDARI_RETRY_EFFECTS=all runs the inventory."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path

import httpx
import pytest

from mendari.client import OPERATIONS
from mendari.server.idempotency import ROUTES
from tests.support.retry_effects import (
    AFTER,
    BEFORE,
    CASES,
    Observation,
    Result,
    check_cut,
    inventory,
    problems,
)
from tests.support.retry_effects_app import exercise as run_effect
from tests.test_client_contract import Dropping

SMOKE = ("decide", "cds_invoke", "advance_job", "claim_namespace")
MODE = os.environ.get("MENDARI_RETRY_EFFECTS", "smoke")
BACKEND = os.environ.get("MENDARI_RETRY_BACKEND", "sqlite")
if BACKEND not in {"sqlite", "postgres", "pooler"}:
    raise ValueError("expected sqlite, postgres or pooler")
exercise = partial(run_effect, backend=BACKEND)
SELECTED = (
    tuple(case.name for case in CASES)
    if MODE == "all"
    else (SMOKE if MODE == "smoke" else tuple(MODE.split(",")))
)
if len(SELECTED) != len(set(SELECTED)) or set(SELECTED) - set(OPERATIONS.values()):
    raise ValueError("MENDARI_RETRY_EFFECTS must be smoke, all or unique public method names")


@pytest.fixture(scope="module", autouse=True)
def results(request: pytest.FixtureRequest) -> Iterator[list[Result]]:
    """An all-method run is deliberately strict even if a filter deselects some methods."""
    done: list[Result] = []
    yield done
    if MODE == "all":
        gaps = problems(done, backend=BACKEND)
        assert not gaps, "Missing effect evidence\n" + "\n".join(
            f"{name} {side} {reason}" for (name, side), reason in sorted(gaps.items())
        )
        reporter = request.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(
                f"Verified {len(done)} {BACKEND} effect cuts over {len(OPERATIONS)} methods"
            )


def test_every_keyed_operation_has_one_executable_case() -> None:
    cases = inventory(CASES)
    assert len(cases) == len(OPERATIONS) == 68
    assert {case.call.route: name for name, case in cases.items()} == OPERATIONS
    assert {case.call.route: case.call.status for case in cases.values()} == {
        route: rule.status
        for route, rule in ROUTES.items()
        if rule.policy in {"keyed", "derived", "in_write"}
    }
    assert set(SMOKE) <= cases.keys()


def test_missing_duplicate_and_mislabelled_cases_are_errors() -> None:
    with pytest.raises(AssertionError, match=CASES[-1].name):
        inventory(CASES[:-1])
    with pytest.raises(AssertionError, match=CASES[0].name):
        inventory((*CASES, CASES[0]))
    with pytest.raises(AssertionError, match=CASES[0].name):
        inventory((replace(CASES[0], call=CASES[1].call), *CASES[1:]))


def test_a_missed_or_inconclusive_cut_is_never_counted() -> None:
    hit = Observation(BEFORE, committed=False, fenced=False, counts=(1, 1), expected=(1, 1))
    check_cut(BEFORE, [hit])
    check_cut(AFTER, [replace(hit, point=AFTER, committed=True)])
    for invalid in (
        [],
        [hit, hit],
        [replace(hit, point=AFTER)],
        [replace(hit, committed=True)],
        [replace(hit, fenced=True)],
        [replace(hit, counts=None)],
        [replace(hit, counts=(0, 1))],
        [replace(hit, counts=(1, 0))],
        [replace(hit, counts=(), expected=())],
        [replace(hit, counts=(0,), expected=(0,))],
    ):
        with pytest.raises(AssertionError):
            check_cut(BEFORE, invalid)


@pytest.mark.parametrize("backend", ["postgres", "pooler"])
def test_a_postgres_before_cut_precedes_the_write_pipeline(backend: str) -> None:
    # No result counts can have arrived when the guarded statement has not left.
    hit = Observation(BEFORE, False, False, None, (1, 2), backend=backend)
    check_cut(BEFORE, [hit], backend=backend)
    for wrong in (
        replace(hit, counts=(1, 2)),
        replace(hit, counts=(0, 0)),
        replace(hit, committed=True),
        replace(hit, backend="sqlite"),
    ):
        with pytest.raises(AssertionError):
            check_cut(BEFORE, [wrong], backend=backend)
    after = replace(hit, point=AFTER, committed=True)
    with pytest.raises(AssertionError):
        check_cut(AFTER, [after], backend=backend)
    check_cut(AFTER, [replace(after, counts=hit.expected)], backend=backend)
    with pytest.raises(AssertionError):
        check_cut(AFTER, [replace(after, counts=(1, 0))], backend=backend)


def test_success_cannot_hide_a_missed_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real request and a real key. The selected event is deliberately absent.
    target = replace(inventory(CASES)["decide"], events=("automation.held",))
    with pytest.raises(AssertionError, match=r"missed.*decide"):
        exercise(target, BEFORE, tmp_path, monkeypatch)


@pytest.mark.parametrize("point", [BEFORE, AFTER])
@pytest.mark.parametrize("name", SELECTED)
def test_selected_effect(
    name: str, point: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results: list[Result]
) -> None:
    case = inventory(CASES)[name]
    results.append(Result(name, case.call.route, point, None))
    results[-1] = exercise(case, point, tmp_path, monkeypatch)


@pytest.mark.parametrize("point", [BEFORE, AFTER])
def test_a_wrong_fresh_or_replayed_decision_cannot_pass_on_status_and_row_count(
    point: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Dropping.handle_request
    changed: list[int] = []

    def corrupt(self: Dropping, request: httpx.Request) -> httpx.Response:
        answer = original(self, request)
        if answer.status_code == 200 and (
            ("idempotent-replayed" in answer.headers) == (point == AFTER)
        ):
            body = answer.json()
            changed.append(answer.status_code)
            body["id"] = "00000000-0000-4000-8000-000000000000"
            return httpx.Response(answer.status_code, json=body, headers=answer.headers)
        return answer

    monkeypatch.setattr(Dropping, "handle_request", corrupt)
    with pytest.raises(AssertionError, match="decision identity"):
        exercise(inventory(CASES)["decide"], point, tmp_path, monkeypatch)
    assert len(changed) == (1 if point == BEFORE else 2)


@pytest.mark.parametrize("point", [BEFORE, AFTER])
def test_nonfinal_child_commit_leaves_the_hook_resumable(
    point: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exercise(replace(inventory(CASES)["cds_invoke"], part=0), point, tmp_path, monkeypatch)


@pytest.mark.parametrize("point", [BEFORE, AFTER])
def test_already_acknowledged_notice_commits_only_the_key(
    point: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exercise(
        replace(inventory(CASES)["acknowledge_notice"], events=()), point, tmp_path, monkeypatch
    )


def test_accounting_names_every_missing_duplicate_or_inconclusive_cut() -> None:
    results = [
        Result(
            case.name,
            case.call.route,
            point,
            Observation(
                point, committed=point == AFTER, fenced=False, counts=(1, 1), expected=(1, 1)
            ),
        )
        for case in CASES
        for point in (BEFORE, AFTER)
    ]
    assert not problems(results)
    missing = results.pop()
    duplicate = results[0]
    bad = results[1]
    assert bad.hit is not None
    results[1] = replace(bad, hit=replace(bad.hit, counts=None))
    results.append(duplicate)
    assert problems(results) == {
        (missing.name, AFTER): "unexercised",
        (duplicate.name, BEFORE): "duplicate",
        (bad.name, AFTER): "inconclusive",
    }
    wrong = results[2]
    results[2] = replace(wrong, route=duplicate.route)
    assert problems(results)[wrong.name, BEFORE] == "wrong route"
    results[3] = replace(results[3], hit=None)
    assert problems(results)[results[3].name, AFTER] == "inconclusive"
    assert len(problems([])) == 2 * len(OPERATIONS)


@pytest.mark.parametrize("point", [BEFORE, AFTER])
def test_cut_the_final_decision_while_resuming_an_explicit_partial_hook(
    point: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exercise(inventory(CASES)["cds_invoke"], point, tmp_path, monkeypatch, partial_hook=True)


def test_a_no_op_cannot_stand_in_for_a_job_save() -> None:
    from mendari.core.db import GUARD, Update, Writes
    from mendari.core.idempotency import key_hash
    from tests.support.retry_effects import KEY, selected

    case = inventory(CASES)["advance_job"]
    hashed = key_hash(b"", "org", "person", KEY)
    claim = Update(
        case.keys,
        ("org", "principal", "key_hash"),
        ("state", "status"),
        (("org", "person", hashed, "committed", 200),),
        where="route = ?",
        where_params=(case.call.operation,),
        guard=True,
    )
    setup = Update("store_jobs", ("id",), ("claim",), (("job", "working"),), when=GUARD)
    save = Update(
        "store_jobs",
        ("id",),
        ("done", "lines", "latencies"),
        (("job", 1, "case", "ms"),),
        when=GUARD,
    )
    assert selected(case, Writes((claim, save)), b"")
    assert not selected(case, Writes((claim,)), b"")
    assert not selected(case, Writes((claim, setup)), b"")
    assert not selected(case, Writes((claim, replace(save, when=None))), b"")
    assert not selected(case, Writes((replace(claim, where_params=("POST /other",)), save)), b"")
    assert not selected(case, Writes((claim, save)), b"another")
    extra = Update("memberships", ("id",), ("roles",), (("member", "viewer"),))
    assert not selected(case, Writes((claim, save, extra)), b"")
