# SPDX-License-Identifier: Apache-2.0
"""A refused store submission does not consume an object, receipt or queue position."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from mendari import settings
from mendari.core import agent_store, tenancy
from mendari.core.agent_store import AgentStore, StoreError
from tests.test_dataset_replay import counts
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_store_admin_retry import KEY, agents
from tests.test_store_admission_retry import usage
from tests.test_store_improvement import _author_reader
from tests.test_store_jobs import CASES, _author, _copy
from tests.test_store_part_replay import headers
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world
from tests.test_upload_completion import DATASETS, RAW


def test_incomplete_upload_can_be_continued_in_order_without_an_extra_slot(world: Store) -> None:
    store = agents(world)
    checksum = hashlib.sha256(RAW).hexdigest()
    before = usage(world)
    with pytest.raises(StoreError, match="sha256"):
        store.begin_upload(ORG_A, by="author", size=len(RAW), sha256=checksum[:-1])
    with pytest.raises(StoreError, match="who acts"):
        store.begin_upload(ORG_A, by=" ", size=len(RAW), sha256=checksum)
    ident = store.begin_upload(ORG_A, by="author", size=len(RAW), sha256=checksum)["upload"]
    with pytest.raises(StoreError, match="number"):
        store.add_part(ORG_A, ident, agent_store.MAX_PARTS, RAW)
    with pytest.raises(StoreError, match="at least one byte"):
        store.add_part(ORG_A, ident, 0, b"")
    store.add_part(ORG_A, ident, 1, RAW[1:])
    with pytest.raises(StoreError, match="a part is missing"):
        store.uploaded(ORG_A, ident)
    store.add_part(ORG_A, ident, 0, RAW[:1])
    assert store.uploaded(ORG_A, ident) == RAW
    store.finish_upload(ORG_A, ident)
    store.finish_upload(ORG_A, ident)
    with pytest.raises(StoreError, match="no such upload"):
        store.uploaded(ORG_A, ident)
    assert usage(world) == before and world.db.verify()["ok"]


def test_archive_size_and_file_counts_are_checked_before_staging(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = agents(world)
    before = usage(world)
    with monkeypatch.context() as patch:
        patch.setattr(settings, "store_max_archive_bytes", lambda: 20)
        refused = world.client.post(
            "/api/store/versions", headers=headers(world, KEY), content=b"x" * 21
        )
        assert refused.status_code == 413
        patch.setattr(agent_store, "MAX_FILES", 1)
        patch.setattr(agent_store, "MAX_FILE_BYTES", 8)
        for files, detail in (
            ({}, "no file"),
            ({"agent.yaml": b"a", "policy.yaml": b"b"}, "more than 1 files"),
            ({"agent.yaml": b"x" * 9}, "larger than 8 bytes"),
        ):
            with pytest.raises(StoreError, match=detail):
                store.admit(ORG_A, files, by="author", source="upload")
    assert usage(world) == before and world.db.verify()["ok"]


def test_a_new_version_needs_consistent_parent_and_original_build_metadata(world: Store) -> None:
    store = agents(world)
    version = _copy(world)
    files = store.files(ORG_A, version)
    before = usage(world)
    for source in ("unknown", "edit", "hub"):
        with pytest.raises(ValueError):
            store.admit(ORG_A, files, by="author", source=source)
    with pytest.raises(StoreError, match="manifest names"):
        store.admit(ORG_A, files, by="author", source="upload", expect_digest="sha256:" + "0" * 64)
    with pytest.raises(StoreError, match="version it names"):
        store.admit(ORG_A, files, by="author", source="upload", expect_version=("other", "0.0.1"))
    assert store.files(ORG_A, version) == files
    assert usage(world) == before and world.db.verify()["ok"]


def test_a_refused_edit_preserves_the_only_usable_draft(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = agents(world)
    version = _copy(world)
    files = store.files(ORG_A, version)
    before = usage(world)
    url = f"/api/store/versions/{version}"
    for data, expected in ((b"x" * (1024 * 1024 + 1), 413), (b"\xff", 422)):
        with monkeypatch.context() as patch:
            patch.setattr(
                AgentStore, "files", lambda *args, body=data: {**files, "large.txt": body}
            )
            reply = world.client.get(
                url + "/file", params={"path": "large.txt"}, headers=_author(world)
            )
            assert reply.status_code == expected
    # A cold load checks all the files' hashes. Exercise the editor itself
    # with a draft that has already been loaded and checked.
    assert store.load(ORG_A, version).digest == version
    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, "files", lambda *args: {**files, "binary.txt": b"\xff"})
        changed = world.client.post(
            url + "/edits",
            json={"files": [{"path": "binary.txt", "content": "new"}]},
            headers=headers(world, KEY),
        )
        assert changed.status_code == 422 and "not a text file" in changed.text
    assert store.files(ORG_A, version) == files
    assert usage(world) == before and world.db.verify()["ok"]


def test_dataset_submissions_require_exactly_one_source_and_a_compatible_version(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = agents(world)
    version = _copy(world)
    before = counts(world)
    for extra in ({}, {"content": RAW.decode(), "upload": "00000000-0000-4000-8000-000000000000"}):
        reply = world.client.post(
            DATASETS,
            json={"name": "cases", "version": version, **extra},
            headers=headers(world, None),
        )
        assert reply.status_code == 422 and "send the dataset" in reply.text

    def submit(data: bytes, **kw: Any) -> dict[str, Any]:
        return store.add_dataset(ORG_A, data, name="cases", by="author", digest=version, **kw)

    with pytest.raises(ValueError, match="an upload or an improvement"):
        submit(RAW, kind="other")
    with monkeypatch.context() as patch:
        patch.setattr(agent_store, "_dataset_bytes", lambda: len(RAW) - 1)
        with pytest.raises(StoreError) as large:
            submit(RAW)
        assert large.value.status == 413
    invalid = {**json.loads(CASES[0]), "labels": {"destination": "unlisted"}}
    with pytest.raises(StoreError) as schema:
        submit((json.dumps(invalid) + "\n").encode())
    assert schema.value.status == 422
    store.withdraw(ORG_A, version, by="author")
    with pytest.raises(StoreError) as gone:
        submit(RAW)
    assert gone.value.status == 409
    assert counts(world) == before and world.db.verify()["ok"]


def test_an_ordinary_upload_is_never_a_reviewers_proposed_case(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = agents(world)
    version = _copy(world)
    ident = store.add_dataset(ORG_A, RAW, by="author", name="cases", digest=version)["id"]
    before = counts(world)
    with tenancy.acting_for(ORG_A):
        opened = store.checked_dataset(ORG_A, ident)
        assert opened.head is None
        assert store.refresh_dataset(ORG_A, ident, opened) is opened
        with pytest.raises(StoreError) as error:
            store.refresh_dataset(ORG_A, "another", opened)
        assert error.value.status == 409
        with pytest.raises(StoreError) as refused:
            store.decide_proposal(
                ORG_A, version, ident, opened.records[0]["id"], by="author", accept=True
            )
        assert refused.value.status == 422

    def proposed() -> int:
        response = world.client.get(
            f"/api/store/versions/{version}/proposed-tests",
            params={"dataset": ident},
            headers=_author_reader(world),
        )
        return int(response.status_code)

    assert proposed() == 422
    # Even if a preliminary lookup returns stale metadata, opening the
    # dataset for the run must recheck its actual type.
    monkeypatch.setattr(AgentStore, "dataset_kind", lambda *a: "improvement")
    assert proposed() == 409
    assert counts(world) == before and world.db.verify()["ok"]


def test_absent_case_cannot_be_accepted_into_a_draft(sample: Sample) -> None:
    store = agents(sample.world)
    before = store.proposals(ORG_A, sample.version)
    with tenancy.acting_for(ORG_A), pytest.raises(StoreError) as absent:
        store.decide_proposal(
            ORG_A, sample.version, sample.dataset, "missing", by="author", accept=True
        )
    assert absent.value.status == 404
    assert store.proposals(ORG_A, sample.version) == before and sample.world.db.verify()["ok"]


def test_missing_signoff_evidence_leaves_the_draft_available(world: Store) -> None:
    store = agents(world)
    version = _copy(world)
    before = store.version(ORG_A, version)
    for reference, note in (("  ", None), ("minutes", "a" * 2001), ("minutes", None)):
        with pytest.raises(StoreError):
            store.promote(
                ORG_A, version, approver="reviewer", reports=[], reference=reference, note=note
            )
    with pytest.raises(StoreError, match="a reason"):
        store.withdraw(ORG_A, version, by="author", reason="\n")
    with pytest.raises(StoreError) as unknown:
        store.retire(ORG_A, "absent", by="reviewer")
    assert unknown.value.status == 404
    assert store.version(ORG_A, version) == before and world.db.verify()["ok"]
