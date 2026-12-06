# SPDX-License-Identifier: Apache-2.0
"""Keys that meet only inside one organization and one version (ADR-0034, point 4).

Whatever a digest names, these keys should never have let two organizations' or two versions'
records meet, and since 0.3.2 they do not:

- the store's load cache keys every version by its digest and its organization, so two
  organizations' versions with one digest each load their own (`store_cache.py`: one
  organization was served another's agent);
- a site's live result, a correction's target and the registry's ticket and evidence groups key
  on the version beside the digest, so two versions of an agent with one digest are counted,
  corrected and grouped apart (`registry_accepts.py`: their evidence pooled).

The rows with one digest are written as releases up to 0.3.1 admitted them
(`tests/support/collisions.py`); for a version whose digest is its own, no answer changes (the
suites of the store, tickets, reports and evidence). Everything is synthetic."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mendari.core.agent import load_agent
from mendari.core.agent_store import AgentStore
from mendari.core.audit import AuditStore
from tests.conftest import (
    TRIAGE_DIR,
    Registry,
    share_signed,
    shared_benchmark,
    site_ticket,
    verified_site,
)
from tests.support.collisions import (
    as_released_before_the_refusal,
    two_manifests,
    two_versions,
    write,
)

ORG_A, ORG_B = "clinic-a", "clinic-b"


@pytest.fixture
def agents(store: AuditStore, tmp_path: Path) -> Iterator[AgentStore]:
    yield AgentStore(store, scratch=tmp_path / "scratch")


def test_two_organizations_versions_with_one_digest_each_load_their_own(
    agents: AgentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`clinic-a` holds V1 (it never automates), `clinic-b` V2 (it automates at 0.6), one
    digest. Once `clinic-b`'s is built, `clinic-a` is still served its own, and each stays
    cached for its organization alone."""
    v1, v2 = two_manifests(f"{ORG_A}/inbox", f"{ORG_B}/inbox")
    with as_released_before_the_refusal(monkeypatch):
        held = agents.put(ORG_A, v1, by="ada", source="upload")
        other = agents.put(ORG_B, v2, by="bo", source="upload")
        assert held.digest == other.digest
        theirs = agents.load(ORG_B, other.digest)
        mine = agents.load(ORG_A, held.digest)
        assert (theirs.id, theirs.version) == (f"{ORG_B}/inbox", "0.2.0")
        assert (mine.id, mine.version) == (f"{ORG_A}/inbox", "0.1.0")
        assert mine.manifest.policy.thresholds.auto == 0.99
        assert agents.load(ORG_A, held.digest) is mine
        assert agents.load(ORG_B, held.digest) is theirs


def test_two_versions_with_one_digest_are_counted_corrected_and_grouped_apart(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The triage fixture at 1.1.0 and 1.2.0 with one digest, published as a registry up to
    0.3.1 accepted them. A site reports 1.1.0 on a dataset; its ticket for 1.2.0 on the same
    configuration and dataset is a live result of its own, never the one 1.1.0 holds; a
    correction of 1.2.0 supersedes no report of 1.1.0; and the agent's tickets and evidence are
    grouped by version."""
    v1, v2 = two_versions(TRIAGE_DIR, "1.1.0", "1.2.0")
    with as_released_before_the_refusal(monkeypatch):
        first, second = (
            load_agent(write(tmp_path / name, files)) for name, files in (("v1", v1), ("v2", v2))
        )
        assert first.digest == second.digest and (first.version, second.version) == (
            "1.1.0",
            "1.2.0",
        )
        for agent in (first, second):
            published = registry.publish(agent)
            assert published.status_code == 201, published.text
    site = verified_site(registry, tmp_path)
    report = shared_benchmark()
    one, two = (
        {**report, "agent": {"id": agent.id, "version": agent.version, "digest": agent.digest}}
        for agent in (first, second)
    )
    assert share_signed(registry, site, one).status_code == 201
    issued = site_ticket(registry, site, two)  # one live result each version
    assert (issued["ticket"]["version"], issued["ticket"]["digest"]) == ("1.2.0", second.digest)
    (reported,) = registry.client.get(f"/v1/agents/{first.id}/reports").json()["reports"]
    assert reported["version"] == "1.1.0"
    with pytest.raises(AssertionError, match="same version"):
        site_ticket(registry, site, two, supersedes=reported["id"])
    tickets = registry.client.get(f"/v1/agents/{first.id}/tickets").json()["tickets"]
    assert sorted((g["version"], g["reported"], g["unreported"]) for g in tickets) == [
        ("1.1.0", 1, 0),
        ("1.2.0", 0, 1),
    ]
    groups = registry.client.get(f"/v1/agents/{first.id}/site-evidence").json()["groups"]
    assert sorted((g["version"], g["sites"], g["unreported_tickets"]) for g in groups) == [
        ("1.1.0", 1, 0),
        ("1.2.0", 0, 1),
    ]
    assert registry.operator.verify()["ok"]
