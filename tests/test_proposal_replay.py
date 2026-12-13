# SPDX-License-Identifier: Apache-2.0
"""A retry preserves the author's original choice without changing the current choice."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from mendari.client import Client
from mendari.core import failpoints
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from mendari.server.auth import Principal
from tests.support.registry import HTTPS
from tests.test_client_contract import JSON_DROPS, Dropping
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world

PROPOSAL = "/api/store/versions/{digest}/proposed-tests/{dataset_id}/{case_id}"


def send(context: Sample, accept: bool = True, key: str = KEY, case: int = 0) -> Any:
    return context.world.client.post(
        PROPOSAL.format(
            digest=context.version, dataset_id=context.dataset, case_id=context.cases[case]
        ),
        json={"accept": accept},
        headers={**context.headers, HEADER: key},
    )


def state(context: Sample) -> tuple[list[Any], list[Any]]:
    with context.world.db._db.snapshot() as db:
        return db.all("SELECT state, decided_at FROM store_proposals"), db.all(
            "SELECT event, hash FROM audit_events WHERE event LIKE ? ORDER BY seq",
            ("store_dataset.proposal_%",),
        )


@pytest.mark.parametrize("accept", [True, False])
def test_historical_judgment_survives_replacement_and_stops_at_current_permission(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, accept: bool
) -> None:
    original = send(sample, accept)
    assert original.status_code == 200, original.text
    assert send(sample, not accept).status_code == 422
    assert send(sample, accept, case=1).status_code == 422
    changed = send(sample, not accept, key="fresh-choice")
    assert changed.status_code == 200
    rows, events = state(sample)
    assert len(events) == 2 and rows[0]["state"] == changed.json()["state"]
    sample.erase()
    assert send(sample, accept, key="new-choice").status_code == 409

    def unexpected(*args: Any) -> None:
        pytest.fail("a committed replay tried to read a source")

    monkeypatch.setattr(sample.agents, "checked_dataset", unexpected)
    old = send(sample, accept)
    assert old.headers[REPLAY] == "true"
    assert old.json() == {**original.json(), "replay": COMPLETE}
    allowed = Principal.may
    monkeypatch.setattr(
        Principal,
        "may",
        lambda self, permission: permission != "read_input" and allowed(self, permission),
    )
    assert send(sample, accept).status_code == 403
    assert state(sample) == (rows, events)
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("point", ["db.commit.before", "db.commit.after"])
def test_a_cut_in_the_choice_write_commits_the_choice_and_key_together(
    sample: Sample, point: str
) -> None:
    seen: list[str] = []

    def opened(name: str, info: Mapping[str, Any]) -> None:
        if claimed() and info["lock"]:
            seen.append(name)

    def lose(name: str, info: Mapping[str, Any]) -> None:
        if seen == ["db.session.open"]:
            seen.append(name)
            raise StoreBusy("statement")

    with failpoints.install({"db.session.open": opened, point: lose}):
        first = send(sample)
    assert seen == ["db.session.open", point]
    assert first.status_code == (503 if point.endswith("before") else 200)
    second = send(sample)
    assert second.status_code == 200
    assert (REPLAY in second.headers) == point.endswith("after")
    assert len(state(sample)[1]) == 1


@pytest.mark.parametrize("cut", JSON_DROPS)
def test_a_lost_choice_replays_from_the_verified_event(sample: Sample, cut: str) -> None:
    transport = Dropping(sample.world.client, {("POST", PROPOSAL): [cut]})
    with Client(
        HTTPS, session_cookie=sample.headers["cookie"], organization=ORG_A, transport=transport
    ) as client:
        answer = client.decide_proposed_test(
            sample.version, sample.dataset, sample.cases[0], accept=True, key=KEY
        )
    assert answer.replayed == (cut != "before") and answer.body["state"] == "accepted"
    assert len(transport.sent) == 2
    with sample.world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE idempotency_keys SET ids = 'invalid' WHERE result_kind='store_dataset.proposal'"
        )
    assert send(sample).status_code == 410
    assert len(state(sample)[1]) == 1


@pytest.mark.parametrize("accept", [True, False])
def test_a_reviewed_decision_can_have_a_library_supplied_case_id(
    world: Store, accept: bool
) -> None:
    from dataclasses import replace

    from mendari import Decision
    from mendari.core import tenancy
    from tests.test_store_improvement import _author_reader, _build, _draft
    from tests.test_store_uploads import TRIAGE

    inputs = {"message": {"body": "Synthetic scheduling example"}}
    with tenancy.acting_for(ORG_A):
        result = replace(
            Decision(TRIAGE)(inputs), id="review-00042", input_hash=world.db.phi.input_hash(inputs)
        )
        world.db.record(result, inputs)
        world.db.resolve_review(result.id, final_label="billing", reviewer="user:tester")
    author = _author_reader(world)
    draft = _draft(world, author)
    built = _build(world, author, draft)
    assert built.status_code == 201
    case = Sample(world, author, built.json()["id"], draft, [result.id])
    first = send(case, accept)
    assert first.status_code == 200 and first.json()["case"] == result.id
    assert send(case, not accept, key="later").status_code == 200
    again = send(case, accept)
    assert again.status_code == 200 and again.headers[REPLAY] == "true"
    assert again.json() == {**first.json(), "replay": COMPLETE}
    assert len(state(case)[1]) == 2 and world.db.verify(notes=True)["ok"]
