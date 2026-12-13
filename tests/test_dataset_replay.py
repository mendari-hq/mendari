# SPDX-License-Identifier: Apache-2.0
"""A dataset key preserves the original selection, check metadata and skipped count."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from mendari.client import Client
from mendari.core import failpoints, store_admin
from mendari.core.agent_store import AgentStore
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from mendari.server.auth import Principal
from tests.support.registry import HTTPS
from tests.test_client_contract import JSON_DROPS, Dropping
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY
from tests.test_store_improvement import BODIES, _corrected
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world

BUILD = "/api/store/agents/{namespace}/{name}/improvement"
AGENT = ORG_A + "/inbox-router"
URL = BUILD.format(namespace=ORG_A, name="inbox-router")


def build(s: Sample, key: str = KEY, limit: int = 1000) -> Any:
    return s.world.client.post(
        URL, headers={**s.headers, HEADER: key}, json={"version": s.version, "limit": limit}
    )


def counts(world: Store) -> tuple[int, int, int]:
    with world.db._db.snapshot() as db:
        sizes = db.all("SELECT datasets FROM store_usage WHERE org=?", (ORG_A,))
        made = db.all("SELECT id FROM store_datasets WHERE org=?", (ORG_A,))
        reads = db.all("SELECT seq FROM audit_events WHERE event='input.read'")
        keys = db.all("SELECT * FROM idempotency_keys WHERE org=?", (ORG_A,))
        assert KEY not in str(keys) and all(text not in str(keys) for text in BODIES)
        return sum(int(r["datasets"] or 0) for r in sizes), len(made), len(reads)


def test_an_improvement_receipt_never_reselects_cases_after_new_reviews_or_erasure(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = counts(sample.world)
    first = build(sample)
    assert first.status_code == 201, first.text
    result = first.json()
    assert result["cases"] == 3 and result["skipped"] == 0
    assert all(text not in first.text for text in BODIES)
    after = counts(sample.world)
    assert tuple(new - old for new, old in zip(after, before, strict=True)) == (1, 1, 3)
    _corrected(sample.world)
    sample.erase()
    before = counts(sample.world)

    def forbid(*a: Any, **kw: Any) -> None:
        pytest.fail("the receipt tried to materialize a case")

    monkeypatch.setattr(AgentStore, "add_dataset", forbid)
    monkeypatch.setattr("mendari.evals.corrections.corrections_dataset", forbid)
    again = build(sample)
    assert again.status_code == 201 and again.headers[REPLAY] == "true"
    assert again.json() == {**result, "replay": COMPLETE}
    assert build(sample, limit=1).status_code == 422
    allowed = Principal.may
    monkeypatch.setattr(
        Principal,
        "may",
        lambda self, permission: permission != "read_input" and allowed(self, permission),
    )
    assert build(sample).status_code == 403
    assert counts(sample.world) == before
    assert sample.world.db.verify(notes=True)["ok"]


def test_an_interrupted_selection_cannot_substitute_new_cases(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("statement")

    before = counts(sample.world)
    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, "add_dataset", busy)
        assert build(sample, limit=2).status_code == 503
    assert counts(sample.world)[:2] == before[:2]
    _corrected(sample.world)
    after = counts(sample.world)
    changed = build(sample, limit=2)
    assert changed.status_code == 409 and "retry-after" not in changed.headers
    assert counts(sample.world) == after
    assert build(sample, key="another-build", limit=2).status_code == 201


def test_an_erasure_between_selection_and_publication_does_not_shorten_the_dataset(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.evals import corrections

    original = corrections.corrections_dataset

    def erased(*a: Any, **kw: Any) -> Any:
        sample.erase()
        return original(*a, **kw)

    monkeypatch.setattr(corrections, "corrections_dataset", erased)
    before = counts(sample.world)
    refused = build(sample)
    assert refused.status_code == 409 and counts(sample.world)[:2] == before[:2]


@pytest.mark.parametrize("cut", JSON_DROPS)
def test_the_python_client_recovers_the_original_dataset_after_a_lost_response(
    sample: Sample,
    cut: str,
) -> None:
    transport = Dropping(sample.world.client, {("POST", BUILD): [cut]})
    with Client(
        HTTPS, session_cookie=sample.headers["cookie"], organization=ORG_A, transport=transport
    ) as client:
        result = client.build_improvement(AGENT, sample.version, key=KEY)
    assert result.replayed == (cut != "before") and result.body["skipped"] == 0
    assert len(transport.sent) == 2
    with sample.world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_datasets SET cases=cases+1 WHERE id=?", (result.body["id"],))
    assert build(sample).status_code == 410


def test_a_late_commit_error_does_not_repeat_a_dataset_or_input_reads(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting: list[str] = []
    commit = store_admin.commit_dataset

    def late(name: str, info: Mapping[str, Any]) -> None:
        assert claimed("store_dataset.improvement") is not None
        waiting.append(name)
        raise StoreBusy("statement")

    def interrupted(*args: Any, **kw: Any) -> None:
        # Input reads have their own commits. Cut only the final guarded
        # save, without doing a second database read inside the failpoint.
        with failpoints.install({"db.commit.after": late}):
            commit(*args, **kw)

    initial = counts(sample.world)
    monkeypatch.setattr(store_admin, "commit_dataset", interrupted)
    reply = build(sample)
    assert waiting == ["db.commit.after"], (waiting, reply.status_code)
    assert reply.status_code == 201 and reply.headers[REPLAY] == "true"
    assert build(sample).json() == reply.json()
    after = counts(sample.world)
    assert tuple(new - old for new, old in zip(after, initial, strict=True)) == (1, 1, 3)


def test_creation_receipt_keeps_the_skipped_count_when_a_source_has_no_input(
    sample: Sample,
) -> None:
    sample.erase()
    made = build(sample)
    assert made.status_code == 201 and made.json()["skipped"] == 1 and made.json()["cases"] == 2
    before = counts(sample.world)
    again = build(sample)
    assert again.json() == {**made.json(), "replay": COMPLETE} and counts(sample.world) == before


def test_the_only_pinned_source_disappears_as_the_builder_reads_it(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.evals import corrections

    selected = corrections.corrections_dataset

    def erased(*args: Any, **kwargs: Any) -> Any:
        sample.erase()
        return selected(*args, **kwargs)

    before = counts(sample.world)
    with monkeypatch.context() as patch:
        patch.setattr(corrections, "corrections_dataset", erased)
        result = build(sample, limit=1)
    assert result.status_code == build(sample, limit=1).status_code == 409
    assert counts(sample.world)[:2] == before[:2]
