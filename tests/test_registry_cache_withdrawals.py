# SPDX-License-Identifier: Apache-2.0
"""An approved agent must still respect its own registry's signed withdrawals offline."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mendari import Decision, load_agent
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore, OrgPins
from mendari.core.audit import AuditStore
from mendari.core.origin import MARKER, pulled_record
from mendari.core.spec import Outcome
from mendari.errors import AgentValidationError, HubError
from mendari.hub import client as hub
from mendari.hub.client import fetch, pinned_in, pull
from mendari.hub.log import RegistryLog
from tests.conftest import Registry
from tests.support.registry import BILL, TRIAGE, outside_agent
from tests.test_registry_acceptance import _client
from tests.test_registry_log import manual_turns, signing  # noqa: F401
from tests.test_registry_pull_log import (
    HEAD,
    OTHER,
    SUBJECT,
    VERSION,
    Recording,
    cached,
    pins,
)
from tests.test_registry_pull_log import (
    alternate as alternate,
)
from tests.test_registry_pull_log import (
    recorded as recorded,
)


def approved(agent: Agent) -> Decision:
    return Decision(agent, origin_approval=lambda current: current.digest == agent.digest)


def held(decision: Decision) -> None:
    result = decision.decide(BILL)
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert any("recalled by its registry" in reason for reason in result.reasons)
    assert not decision.vouched() and decision.automation_stopped()


def check_in_another_process(digest: str) -> None:
    """A fresh interpreter with just the cache and pins, no registry or in-memory holds."""
    child = """
import json, sys
from mendari import Decision
from mendari.core.spec import Outcome
decision = Decision.from_path(sys.argv[1], origin_approval=lambda a: a.digest == sys.argv[2])
answer = decision.decide(json.loads(sys.argv[3]))
assert answer.outcome is Outcome.HUMAN_REVIEW and any(
    'recalled by its registry' in reason for reason in answer.reasons
), answer.outcome
"""
    subprocess.run(
        [sys.executable, "-c", child, str(cached()), digest, json.dumps(BILL)],
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("change", ["deletion", "same digest", "other build"])
def test_a_loaded_agent_keeps_its_own_withdrawal_without_its_directory(
    alternate: Recording, recorded: Recording, change: str, tmp_path: Path
) -> None:
    with alternate.client("https://REGISTRY.example:443/") as client:
        agent = pull(SUBJECT, client)
        loaded = approved(agent)
        offline = Decision.from_hub(SUBJECT, origin_approval=lambda a: a.digest == agent.digest)
        assert loaded.decide(BILL).outcome is offline.decide(BILL).outcome is Outcome.AUTO
        original = agent.pulled
        saved = shutil.copytree(cached(), tmp_path / "before")
        alternate.withdraw("delete" if change == "deletion" else "yank")
        if change == "deletion":
            alternate.served[VERSION]["deleted"] = {"reason": "removed"}
        with pytest.raises(HubError, match="recalled"):
            pull(SUBJECT, client)
    if change == "deletion":
        assert not cached().exists()
    else:
        # Another registry can publish the same files under its own keys.
        other = recorded if change == "other build" else Recording(load_agent(saved))
        with other.client(OTHER) as client:
            replacement = pull(SUBJECT, client)
        assert replacement.pulled["registry"] == OTHER and approved(replacement).vouched()
        assert (agent.digest == replacement.digest) == (change == "same digest")
    for decision in (loaded, offline):
        held(decision)
        assert decision.agent.pulled["registry"] == original["registry"]
        assert decision.agent.pulled["digest"] == agent.digest
    # A backup restored without the recall marker is still this registry's version.
    if cached().exists():
        shutil.rmtree(cached())
    saved.rename(cached())
    held(Decision.from_hub(SUBJECT, origin_approval=lambda a: a.digest == agent.digest))


@pytest.mark.usefixtures("manual_turns", "release_agents")
def test_a_successful_latest_pull_holds_an_older_cached_version(
    registry: Registry, tmp_path: Path
) -> None:
    first = load_agent(outside_agent(tmp_path / "first", agent_id=TRIAGE.id))
    second = load_agent(
        outside_agent(
            tmp_path / "second", agent_id=TRIAGE.id, manifest=lambda m: m.update(version="1.1.0")
        )
    )
    assert registry.publish(first).status_code == 201
    signer = RegistryLog(registry.operator).integrator()
    assert signer.turn().signed
    with _client(registry) as client:
        loaded = approved(pull(first.ref, client))
        assert loaded.decide(BILL).outcome is Outcome.AUTO
        assert registry.publish(second).status_code == 201
        namespace, name = first.id.split("/")
        registry.operator.recall_as_registry(
            namespace, name, first.version, reason="synthetic recall", severity="high", by="op"
        )
        assert signer.turn().signed
        with hub._cache_lock(cached()):
            current = pull(first.id, client)
            assert (
                current.digest == second.digest
                and approved(current).decide(BILL).outcome is Outcome.AUTO
            )
    held(loaded)
    held(Decision.from_hub(first.ref, origin_approval=lambda a: a.digest == first.digest))
    check_in_another_process(first.digest)


def test_a_cache_lock_timeout_cannot_leave_the_withdrawn_version_usable(
    alternate: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hub, "_PIN_WAIT_S", 0)
    with alternate.client() as client:
        loaded = approved(pull(SUBJECT, client))
        assert loaded.decide(BILL).outcome is Outcome.AUTO
        before = (cached() / MARKER).read_bytes()
        alternate.withdraw()
        with hub._cache_lock(cached()):
            with pytest.raises(HubError, match=r"locked|recalled"):
                pull(SUBJECT, client)
            assert (cached() / MARKER).read_bytes() == before
            assert pins()["@log"]["note"] == alternate.served[HEAD]["note"]
            check_in_another_process(loaded.agent.digest)
            held(loaded)
    held(approved(load_agent(cached(), origin="hub")))


def test_store_withdrawals_are_scoped_to_the_organization_that_verified_them(
    alternate: Recording, store: AuditStore, tmp_path: Path
) -> None:
    agents = AgentStore(store, scratch=tmp_path / "first")
    with alternate.client() as client:
        machine = approved(pull(SUBJECT, client))
        for org in ("north", "south"):
            with pinned_in(OrgPins(store, org, "author")):
                agents.admit_pulled(org, fetch(SUBJECT, client), by="author")
        digest = machine.agent.digest
        north = approved(agents.load("north", digest))
        south = approved(agents.load("south", digest))
        assert north.decide(BILL).outcome is south.decide(BILL).outcome is Outcome.AUTO
        alternate.withdraw()
        with (
            pinned_in(OrgPins(store, "north", "author")),
            pytest.raises(HubError, match="recalled"),
        ):
            fetch(SUBJECT, client)
        with pinned_in(OrgPins(store, "south", "author")):
            held(north)
        assert machine.vouched() and south.vouched()
        restarted = AgentStore(store, scratch=tmp_path / "second")
        held(approved(restarted.load("north", digest)))
        assert approved(restarted.load("south", digest)).vouched()
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client)
        assert pulled_record(cached())["yank"] is None
        held(machine)
        assert south.vouched() and approved(restarted.load("south", digest)).vouched()


@pytest.mark.parametrize("existing", [True, False])
def test_failure_loading_the_published_build_rolls_back_the_whole_copy(
    alternate: Recording, recorded: Recording, existing: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if existing:
        with recorded.client() as client:
            pull(SUBJECT, client)
    before = pulled_record(cached())

    def refuse_final_load(root: Path, **kwargs: Any) -> Agent:
        assert root == cached() and pulled_record(root)["registry"] == OTHER
        raise AgentValidationError(SUBJECT, ["failed final load"])

    with alternate.client(OTHER) as client:
        with monkeypatch.context() as patch:
            patch.setattr(hub, "load_agent", refuse_final_load)
            with pytest.raises(AgentValidationError, match="failed final load"):
                pull(SUBJECT, client)
        assert pulled_record(cached()) == before
        if existing:
            assert load_agent(cached(), origin="hub").digest == TRIAGE.digest
        else:
            assert not cached().exists()
        assert pull(SUBJECT, client).digest == alternate.payload["digest"]
