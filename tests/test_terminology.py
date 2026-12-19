# SPDX-License-Identifier: Apache-2.0
"""Mendari's CodeSystems and NamingSystems, generated from the code and the agents served
(standards/terminology.py)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from mendari import Agent, Decision, Outcome, __version__, load_agent
from mendari.core.registry import discover
from mendari.core.spec import Priority
from mendari.errors import MendariError
from mendari.sandbox.code_systems import CHANNELS
from mendari.standards import audit_fhir, terminology
from mendari.standards.fhir import (
    AGENT_ID_SYSTEM,
    AGENT_TAG_SYSTEM,
    DISPLAY_LIMIT,
    OUTCOME_SYSTEM,
    FhirAdapter,
    display,
)
from mendari.standards.terminology import Terminology, resource_id
from tests.conftest import FIXTURE_AGENTS, FIXTURE_NAMESPACE, ROOT, TRIAGE_DIR
from tests.test_fhir import BUNDLE

TRIAGE = "mendari-test/triage"  # a message in, a Task to the team it names
CHART = "mendari-test/chart-summary"  # a patient's record in, a Task to one literal performer
CLINICAL = "mendari-test/clinical-review"  # no FHIR mapping: no performer system

ID = re.compile(r"^[A-Za-z0-9\-.]{1,64}$")
NAME = re.compile(r"^[A-Z][A-Za-z0-9_]{0,254}$")
# The fixed resources' content for each Mendari version: a url|version must never name two
# contents. Changing one of them means a new Mendari version (a pre-release's pin may move before
# its version is released). 0.1.0 is released: its fixed resources never change, and a change
# needs a new version.
PINNED = {
    # Only the version carried by the fixed resources changed.
    "0.6.0": {
        "CodeSystem/decision-outcome": "2920d4a9d0c127ac",
        "CodeSystem/audit-event": "1be239b03496f10c",
        "CodeSystem/audit-administrative-event": "078e52d75c029656",
        "CodeSystem/card-override-reasons": "6cb182116816d17c",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "b752cd24e8c615cc",
        "CodeSystem/message-channel": "2be298a4c1c3efe1",
    },
    # Only the version carried by the fixed resources changed.
    "0.5.2": {
        "CodeSystem/decision-outcome": "a0d59d13f38f66c9",
        "CodeSystem/audit-event": "18be52281453305f",
        "CodeSystem/audit-administrative-event": "a3bf9183fa10e73f",
        "CodeSystem/card-override-reasons": "9414de6c3e6c2268",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "307c9f80f4d04063",
        "CodeSystem/message-channel": "3984b6d3ef02f864",
    },
    # E5 phases 4 and 5. The version changes, with the fixed resources otherwise unchanged.
    "0.5.1": {
        "CodeSystem/decision-outcome": "4137d072bc2f09e9",
        "CodeSystem/audit-event": "57a90eaca5e9e044",
        "CodeSystem/audit-administrative-event": "d4ce29ffb0ae547d",
        "CodeSystem/card-override-reasons": "e1a14f696eba1f38",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "0c0310587bdaa4d3",
        "CodeSystem/message-channel": "1bd85cc8347fd1bb",
    },
    # E5 phases 2 and 3 (ADR-0039): `audit-administrative-event` gains `log.reopened`, a new log
    # of a new name on a restored database; each other resource carries the version, so each
    # content is new.
    "0.5.0": {
        "CodeSystem/decision-outcome": "0d0cc3df6888a071",
        "CodeSystem/audit-event": "546fefc3b1d1f6cf",
        "CodeSystem/audit-administrative-event": "da40b1c3d657ea7f",
        "CodeSystem/card-override-reasons": "99719020d88b1368",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "7675d93bc6634505",
        "CodeSystem/message-channel": "06b0be5a88afafc4",
    },
    # E3 batches 3c and 6 to 8: no resource changes but the version each carries, so each
    # content is new.
    "0.4.2": {
        "CodeSystem/decision-outcome": "7a3ba5a016d6022c",
        "CodeSystem/audit-event": "82a9c646d9d1d3cc",
        "CodeSystem/audit-administrative-event": "b9157a991cb9ff7e",
        "CodeSystem/card-override-reasons": "5aaf5db8542e6176",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "274b0688006a8ff9",
        "CodeSystem/message-channel": "957ae30769186de0",
    },
    # E3 batch 3b: no resource changes but the version each carries, so each content is new.
    "0.4.1": {
        "CodeSystem/decision-outcome": "6c8aebaf298d2b43",
        "CodeSystem/audit-event": "e635f9a1ad6230d0",
        "CodeSystem/audit-administrative-event": "ef7a88bd682c4514",
        "CodeSystem/card-override-reasons": "35528d4e1d74f79d",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "3ad7dbdbdd710d8b",
        "CodeSystem/message-channel": "55ef009b2eb55d64",
    },
    # E3 and E4 (ADR-0038, ADR-0037): `audit-event` gains `action.started` and `action.effected`
    # (ADR-0037, section 5); each other resource carries the version, so each content is new.
    "0.4.0": {
        "CodeSystem/decision-outcome": "52256de10d505d8d",
        "CodeSystem/audit-event": "5b1207c4f0b9b95c",
        "CodeSystem/audit-administrative-event": "46f295aac33ce1b2",
        "CodeSystem/card-override-reasons": "44173baf804dffa5",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "7bb81463b11bdb95",
        "CodeSystem/message-channel": "0967650cb6550f85",
    },
    # ADR-0034's second part: no definition changed (each hashes to 0.3.2's with that version);
    # each carries the version, so each content that does is new.
    "0.3.3": {
        "CodeSystem/decision-outcome": "fa81bb8e77a53719",
        "CodeSystem/audit-event": "a2fd5e4cee102d67",
        "CodeSystem/audit-administrative-event": "0a3953ae054b2f1f",
        "CodeSystem/card-override-reasons": "0ccff0a4512cce31",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "e9e5a21c2aec6b89",
        "CodeSystem/message-channel": "8bfb28f3c5e84792",
    },
    # ADR-0034's first part, the instruments (ADR-0031) and the survey's fixes: no definition
    # changed (each hashes to 0.3.1's with that version); each carries the version, so each
    # content that does is new.
    "0.3.2": {
        "CodeSystem/decision-outcome": "b88167943275af04",
        "CodeSystem/audit-event": "5301622f0065c520",
        "CodeSystem/audit-administrative-event": "c5075a72ad845817",
        "CodeSystem/card-override-reasons": "842d39458ea90d10",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "8f6738b566771c24",
        "CodeSystem/message-channel": "1b485e59b4b89248",
    },
    # The fixes for input someone else wrote (#430): no definition changed; each carries the
    # version, so each content is new.
    "0.3.1": {
        "CodeSystem/decision-outcome": "3a5c49d39d2d995b",
        "CodeSystem/audit-event": "6f6fde59ce09b44b",
        "CodeSystem/audit-administrative-event": "97c89acada22f383",
        "CodeSystem/card-override-reasons": "c39a054cf819c7a4",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "de6a139c655bb318",
        "CodeSystem/message-channel": "2eb5a27f8ce6961f",
    },
    # ADR-0030: workflow runs link decisions. Adds NamingSystem/workflow-run-id for
    # Task.groupIdentifier; every other definition is 0.2.2's, each carrying the version.
    "0.3.0": {
        "CodeSystem/decision-outcome": "2cfeea5730f18d5a",
        "CodeSystem/audit-event": "f6bf37ee5688e0e4",
        "CodeSystem/audit-administrative-event": "84e2a76b446fdfb6",
        "CodeSystem/card-override-reasons": "db1368c2b5ab32e8",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/workflow-run-id": "0580e3d20efbfba6",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "7b617e5aea8cf012",
        "CodeSystem/message-channel": "a78bab7a0f66bfc9",
    },
    # ADR-0029: every wait is bounded. No code system changes: every definition is 0.2.1's,
    # each carrying the version.
    "0.2.2": {
        "CodeSystem/decision-outcome": "f94fc4b53d2054ef",
        "CodeSystem/audit-event": "cb523e31ae9048ca",
        "CodeSystem/audit-administrative-event": "f53b180546cc74d2",
        "CodeSystem/card-override-reasons": "6c7fd944794ea4ed",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "4040b997c2613867",
        "CodeSystem/message-channel": "9bb964d3564d9946",
    },
    # ADR-0028: an older writer is refused by the database. No code system changes: every
    # definition is 0.2.0's, each carrying the version.
    "0.2.1": {
        "CodeSystem/decision-outcome": "7198a6a0e32bd938",
        "CodeSystem/audit-event": "08a7959b0c00f6a0",
        "CodeSystem/audit-administrative-event": "6142e90c12fa1be6",
        "CodeSystem/card-override-reasons": "b6a638a1d31c5434",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "ae97370c1ddb72d9",
        "CodeSystem/message-channel": "998d83e7560b2f34",
    },
    # ADR-0027: the audit events gain `output.held` and `output.resolved`, a text held for a
    # decision's reviewer and that reviewer's verdict on it. Every other definition is 0.1.2's,
    # each carrying the version.
    "0.2.0": {
        "CodeSystem/decision-outcome": "234bfafa73294aef",
        "CodeSystem/audit-event": "1f7cea2ffd86c01d",
        "CodeSystem/audit-administrative-event": "05a7fc2baaef72fb",
        "CodeSystem/card-override-reasons": "5f8914430300cdab",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "c0658e0c62246daf",
        "CodeSystem/message-channel": "4eb874973e0ec2af",
    },
    # The audit's fixes: the same definitions as 0.1.1, each carrying the version.
    "0.1.2": {
        "CodeSystem/decision-outcome": "669f25af27b85ce6",
        "CodeSystem/audit-event": "f7c893d403adcb1d",
        "CodeSystem/audit-administrative-event": "2311127d0cf28548",
        "CodeSystem/card-override-reasons": "6e362f2c81756e6d",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "944aa6cb7aeac255",
        "CodeSystem/message-channel": "0a62997c6aabf08b",
    },
    # A security fix: the same definitions as 0.1.0, each carrying the version.
    "0.1.1": {
        "CodeSystem/decision-outcome": "a5a28ba2fbf3cc46",
        "CodeSystem/audit-event": "de226edda3460e51",
        "CodeSystem/audit-administrative-event": "d30a1d2939c62fca",
        "CodeSystem/card-override-reasons": "11217fdd40a17d08",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        "CodeSystem/sandbox": "692fa42e13980e6f",
        "CodeSystem/message-channel": "30e600da5e45a2d6",
    },
    "0.1.0": {
        # Moved in wave 1 (one vocabulary), before 0.1.0's release: its definitions say "agent".
        "CodeSystem/decision-outcome": "7688b8fb74597a15",
        # Moved in LP-23f, before 0.1.0's release: `card.feedback`; and again with actions
        # (spec §13, ADR-0023), before it too: `action.proposed` and `action.resolved`; and in
        # wave 6, before it too: Da Vinci PAS's `pas.submitted` goes (G4).
        "CodeSystem/audit-event": "1b2bfd9b49980fe6",
        # Added in LP-23f, a new url (no earlier content): why a card was overridden.
        "CodeSystem/card-override-reasons": "289761ea34d8c87a",
        "CodeSystem/sandbox": "8a63d292423bdf66",
        "CodeSystem/message-channel": "0c3b329c01cfcc58",
        "NamingSystem/decision-id": "a3ac1c38e9476b4f",
        "NamingSystem/input-hash": "fb7c0678a0c9fdbf",
        # Moved in wave 1, before 0.1.0's release: its title and description say "agent"; and in
        # wave 6, before it too: its id and url say `agent-version`.
        "NamingSystem/agent-version": "1448a6d6492ce83f",
        # Added in LP-12g, new urls (no earlier content): the administrative events' codes and
        # the chain id each is about. Moved in LP-21l, before 0.1.0's release: `sessions.ended`;
        # in LP-11e: the hidden evaluation sets' events and their `evalset:` subject; in
        # LP-11f: their keys' rotation batch and the index rebuilt; in LP-11h: their blind
        # labelling's (sampled, assigned, case read, labelled, measured); in LP-11i: their
        # lifecycle's (frozen, activated, graded, retired); and in LP-18d: a pulled agent's
        # approval and its revocation.
        # Moved in LP-20e, before 0.1.0's release: `store_version.created|held|released|withdrawn`.
        # Moved in LP-20f, before 0.1.0's release: the store's author keys (added, revoked).
        # Moved in LP-20g, before 0.1.0's release: the store's datasets and jobs.
        # Moved in LP-20h, before 0.1.0's release: a store version's promotion and retirement.
        # Moved in LP-20i, before 0.1.0's release: the improvement dataset and its proposed tests.
        # Moved in wave 1, before 0.1.0's release: the displays say "agent".
        # Moved in wave 3, before 0.1.0's release: an agent's connection set, cleared, and its
        # origin allowed by an operator (ADR-0021), with their `agent_connection:` subject.
        # Moved in wave 5, before 0.1.0's release: the six events of a grading round of written
        # output (`written.*`, ADR-0025).
        # Moved in wave 6, before 0.1.0's release: the hidden evaluation sets' events, their
        # `evalset:` subject and the store's holds (`store_version.held|released`,
        # `store_dataset.held`) are gone (G13), and a store version's and a pulled agent's
        # events are `store_version.*` and `registry_agent.*`.
        "CodeSystem/audit-administrative-event": "eaacdc14fcb32d46",
        "NamingSystem/audit-subject": "5804d858d1fb1240",
    },
}
# What a fixed resource gained since the released version it follows, in no release yet: by
# that version, the resource and its content now. A url|version must never name two contents,
# so this is a debt, not a pin: the release that ships these carries a new Mendari version,
# whose own entry in PINNED takes them, and this goes back to empty. PINNED's released entries
# stay what was released.
UNRELEASED: dict[str, dict[str, str]] = {}


@pytest.fixture(scope="module")
def agents() -> dict[str, Agent]:
    """The test fixtures' agents (whatever other agents sit in their folder)."""
    return {
        agent.id: agent
        for agent in discover([FIXTURE_AGENTS]).agents
        if agent.id.split("/")[0] == FIXTURE_NAMESPACE
    }


@pytest.fixture(scope="module")
def served(agents: dict[str, Agent]) -> Terminology:
    return Terminology.for_agents(agents.values())


def question_system(agent_id: str, question: str) -> str:
    """The canonical CodeSystem of a question's labels, which `terminology.py` generates."""
    return f"https://mendari.co/agents/{agent_id}/CodeSystem/{question}"


def triage_variant(tmp_path: Path, agent_id: str, edit: Callable[[dict[str, Any]], None]) -> Agent:
    """The triage fixture under another id, with its FHIR mapping's Task edited."""
    root = tmp_path / agent_id.replace("/", "-")
    shutil.copytree(TRIAGE_DIR, root)
    manifest = yaml.safe_load((root / "agent.yaml").read_text())
    manifest["id"] = agent_id
    (root / "agent.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    mapping = yaml.safe_load((root / "fhir" / "mapping.yaml").read_text())
    edit(mapping["task"])
    (root / "fhir" / "mapping.yaml").write_text(yaml.safe_dump(mapping))
    return load_agent(root)


def code_system(found: Terminology, url: str) -> dict[str, Any]:
    resource = found.by_url(url)
    assert resource is not None, url
    return resource


def codes(resource: dict[str, Any]) -> list[str]:
    return [concept["code"] for concept in resource["concept"]]


def content(resource: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(resource, sort_keys=True).encode()).hexdigest()


def test_outcomes_come_from_the_outcome_enum(served: Terminology) -> None:
    assert set(terminology.OUTCOMES) == set(Outcome)
    outcomes = code_system(served, OUTCOME_SYSTEM)
    assert codes(outcomes) == [outcome.value for outcome in Outcome]
    assert (outcomes["id"], outcomes["version"], outcomes["content"]) == (
        "decision-outcome",
        __version__,
        "complete",
    )
    definitions = {c["code"]: c["definition"] for c in outcomes["concept"]}
    for withheld in ("BLOCK", "ABSTAIN"):
        assert "fallback" in definitions[withheld]
    assert "never the blocked action" in definitions["BLOCK"]


def test_audit_events_are_the_ones_the_export_emits(served: Terminology) -> None:
    events = code_system(served, audit_fhir.EVENT_SYSTEM)
    assert codes(events) == list(audit_fhir._EVENTS)
    assert events["version"] == __version__
    for concept in events["concept"]:
        emitted = audit_fhir.audit_event(
            {
                "event": concept["code"],
                "decision_id": "d1",
                "seq": 1,
                "prev_hash": "0",
                "hash": "1",
                "created_at": "2026-10-01T12:00:00+00:00",
                "payload": {},
                "agent_id": "mendari/x",
                "agent_version": "1",
                "record": {},
            }
        )
        coding = emitted["subtype"][0]
        assert (coding["code"], coding["display"]) == (concept["code"], concept["display"])


def test_agents_served_are_a_fragment(agents: dict[str, Agent], served: Terminology) -> None:
    listed = code_system(served, AGENT_TAG_SYSTEM)
    assert listed["content"] == "fragment" and "count" not in listed
    assert codes(listed) == sorted(agent.ref for agent in agents.values())


def test_performer_codes_follow_the_task_template(
    tmp_path: Path, agents: dict[str, Agent], served: Terminology
) -> None:
    triage = agents[TRIAGE]
    destinations = code_system(served, FhirAdapter.for_agent(triage).mapping.task.performer_system)
    assert codes(destinations) == [*triage.manifest.labels("destination"), "manual-triage"]
    system = "https://mendari.co/fhir/CodeSystem/fixture-urgency-team"
    urgent = triage_variant(
        tmp_path,
        "test/triage-urgency",
        lambda task: task.update(performer="{urgency}", performer_system=system),
    )
    queues = code_system(Terminology.for_agents([urgent]), system)
    assert codes(queues) == [*urgent.manifest.labels("urgency"), "unknown"]  # "{urgency}"
    assert queues["concept"][0]["definition"] == " ".join(
        urgent.manifest.questions["urgency"].criteria["yes"].split()
    )
    chart = FhirAdapter.for_agent(agents[CHART])
    assert codes(code_system(served, chart.mapping.task.performer_system)) == [
        "care-team"  # a literal
    ]
    assert agents[CLINICAL].manifest.inputs.fhir is None
    assert not any(r["url"].endswith("clinical-review") for r in served.resources if "url" in r)


def test_a_performer_template_that_expands_past_the_cap_is_refused_at_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`performer_codes` builds every combination of a template's labels: "{a}{b}{c}{d}" over
    questions of 255 labels is 4 billion codes, built in memory when the terminology is. The
    count is refused at load, before anything is expanded."""
    from mendari.core import templates
    from mendari.errors import AgentValidationError
    from mendari.standards import fhir

    def expand(*_: Any) -> Any:
        raise AssertionError("expanded before the count was checked")

    monkeypatch.setattr(fhir, "expansions", expand)
    monkeypatch.setattr(fhir, "MAX_PERFORMER_CODES", 5)
    wide = triage_variant(
        tmp_path,
        "test/triage-wide",
        lambda task: task.update(performer="{recommendation}-{priority}"),
    )
    with pytest.raises(AgentValidationError):
        Terminology.for_agents([wide])
    with pytest.raises(AgentValidationError) as refused:
        FhirAdapter.for_agent(wide)
    destinations = len(load_agent(TRIAGE_DIR).manifest.labels("destination")) + 1
    count = destinations * len(Priority)
    assert refused.value.problems == [
        f"fhir/mapping.yaml: task.performer can give {count:,} codes (every combination of its "
        "placeholders' labels); a performer template gives at most 5: use fewer placeholders"
    ]
    assert templates.expansion_count("{a}{b}{c}{d}", dict.fromkeys("abcd", ["x"] * 256)) == 2**32


def test_every_shipped_performer_template_is_under_the_cap(agents: dict[str, Agent]) -> None:
    from mendari.core.templates import expansion_count
    from mendari.standards.fhir import MAX_PERFORMER_CODES, _performer_choices

    shipped = [
        *agents.values(),
        *discover([ROOT / "agents", ROOT / "tests" / "fixtures" / "mini-agents"]).agents,
    ]
    counted = [
        expansion_count(adapter.performer_template, _performer_choices(agent.manifest))
        for agent in shipped
        if agent.manifest.inputs.fhir is not None
        for adapter in [FhirAdapter.for_agent(agent)]
    ]
    assert counted and max(counted) <= MAX_PERFORMER_CODES


def test_a_task_performer_is_a_code_of_its_system(triage: Decision, served: Terminology) -> None:
    _, task = triage.decide_fhir(BUNDLE)
    coding = task["performerType"][0]["coding"][0]
    assert coding["code"] in codes(code_system(served, coding["system"]))
    outcome = task["businessStatus"]["coding"][0]
    assert outcome["code"] in codes(code_system(served, outcome["system"]))
    tag = task["meta"]["tag"][0]
    assert tag["code"] in codes(code_system(served, tag["system"]))


def test_agents_sharing_a_performer_system_share_one_code_system(
    tmp_path: Path, triage_agent: Agent
) -> None:
    twin = triage_variant(tmp_path, "test/triage-twin", lambda task: task.update(performer="desk"))
    system = FhirAdapter.for_agent(triage_agent).mapping.task.performer_system

    alone = code_system(Terminology.for_agents([triage_agent]), system)
    shared = code_system(Terminology.for_agents([triage_agent, twin]), system)
    assert codes(shared) == [*codes(alone), "desk"]
    assert "`test/triage-twin@" in shared["description"]
    assert shared["version"] != alone["version"]


def test_question_systems_define_labels_by_their_criteria(
    agents: dict[str, Agent], served: Terminology
) -> None:
    for agent in agents.values():
        version = f"{agent.version}+{agent.digest.removeprefix('sha256:')[:8]}"
        for key, question in agent.manifest.questions.items():
            system = code_system(served, question_system(agent.id, key))
            assert system["version"] == version
            assert codes(system) == question.labels
            for concept in system["concept"]:
                assert concept["display"] == display(question.criteria[concept["code"]])


def test_naming_systems(served: Terminology) -> None:
    engine = served.get("NamingSystem", "agent-version")
    assert engine is not None
    assert engine["uniqueId"] == [{"type": "uri", "value": AGENT_ID_SYSTEM, "preferred": True}]
    assert engine["kind"] == "identifier"
    assert served.by_url(audit_fhir.INPUT_HASH_SYSTEM) == served.get("NamingSystem", "input-hash")
    assert {r["id"] for r in served.resources if r["resourceType"] == "NamingSystem"} == {
        "decision-id",
        "workflow-run-id",
        "input-hash",
        "agent-version",
        "audit-subject",
    }


def test_lookup_by_id_and_url(served: Terminology) -> None:
    outcomes = served.get("CodeSystem", "decision-outcome")
    assert outcomes is not None and outcomes["url"] == OUTCOME_SYSTEM
    assert served.by_url(OUTCOME_SYSTEM, __version__) is outcomes
    assert served.by_url(OUTCOME_SYSTEM, "0.0.0-other") is None
    assert served.by_url("https://example.org/none") is None
    assert served.get("CodeSystem", "nope") is None
    assert served.get("ValueSet", "decision-outcome") is None


def test_versions_change_with_the_agents_served(agents: dict[str, Agent]) -> None:
    triage, chart, clinical = (agents[agent_id] for agent_id in (TRIAGE, CHART, CLINICAL))
    one = Terminology.for_agents([triage])
    two = Terminology.for_agents([triage, chart])
    three = Terminology.for_agents([triage, chart, clinical])
    version = lambda found, url: code_system(found, url)["version"]  # noqa: E731
    assert version(one, AGENT_TAG_SYSTEM) != version(two, AGENT_TAG_SYSTEM)
    assert version(one, AGENT_TAG_SYSTEM).startswith(f"{__version__}+")
    assert version(one, OUTCOME_SYSTEM) == version(three, OUTCOME_SYSTEM) == __version__
    # A performer system's version follows only the agents that route to it.
    destinations = FhirAdapter.for_agent(triage).mapping.task.performer_system
    assert version(one, destinations) == version(three, destinations)


def test_no_url_and_version_names_two_contents(agents: dict[str, Agent]) -> None:
    """Across deployments that serve different sets of the bundled agents."""
    every = sorted(agents.values(), key=lambda agent: agent.id)
    seen: dict[str, str] = {}
    for count in range(len(every) + 1):
        for start in range(len(every)):
            subset = every[start : start + count] if count else []
            for resource in [*terminology.resources(subset), *terminology.sandbox_resources()]:
                if resource["resourceType"] != "CodeSystem":
                    continue
                key = f"{resource['url']}|{resource['version']}"
                assert seen.setdefault(key, content(resource)) == content(resource), key


def test_fixed_resources_are_pinned_to_the_mendari_version(served: Terminology) -> None:
    fixed = [
        *(
            r
            for r in served.resources
            if r["id"]
            in (
                "decision-outcome",
                "audit-event",
                "audit-administrative-event",
                "card-override-reasons",
            )
        ),
        *(r for r in served.resources if r["resourceType"] == "NamingSystem"),
        *terminology.sandbox_resources(),
    ]
    found = {f"{r['resourceType']}/{r['id']}": content(r)[:16] for r in fixed}
    # A new version (a pre-release too: the resources carry it) pins these, as PINNED's entry.
    assert __version__ in PINNED, f"a new Mendari version: pin its fixed resources: {found}"
    # It takes what was not released yet into that entry: nothing is owed across a version.
    assert set(UNRELEASED) <= {__version__}, "a new version: its PINNED entry takes UNRELEASED"
    pinned = {**PINNED[__version__], **UNRELEASED.get(__version__, {})}
    assert found == pinned, "changed a fixed resource: it needs a new version"


def test_every_resource_is_well_formed(served: Terminology) -> None:
    resources = [*served.resources, *terminology.sandbox_resources()]
    ids = [f"{r['resourceType']}/{r['id']}" for r in resources]
    assert len(set(ids)) == len(ids)
    for resource in resources:
        assert ID.match(resource["id"]), resource["id"]
        assert NAME.match(resource["name"]), resource["name"]
        assert resource["status"] == "active"
        assert resource["text"]["status"] == "generated"
        assert resource["text"]["div"].startswith('<div xmlns="http://www.w3.org/1999/xhtml">')
        if resource["resourceType"] == "CodeSystem":
            assert resource["caseSensitive"] is True
            sandbox = ("sandbox", "message-channel")
            assert resource["experimental"] is (resource["id"] in sandbox)
            for concept in resource["concept"]:
                assert f"<td>{concept['code']}</td>" in resource["text"]["div"]


def test_sandbox_systems_are_experimental_and_never_served(served: Terminology) -> None:
    sandbox = terminology.sandbox_resources()
    assert all(r["experimental"] for r in sandbox)
    assert not any(served.by_url(r["url"]) for r in sandbox)
    schema = json.loads((TRIAGE_DIR / "schemas" / "input.schema.json").read_text())
    channels = schema["properties"]["message"]["properties"]["channel"]["enum"]
    assert codes(sandbox[1]) == list(CHANNELS) == channels


def test_one_version_of_each_agent(agents: dict[str, Agent]) -> None:
    triage = agents[TRIAGE]
    with pytest.raises(MendariError, match="one version of each agent"):
        terminology.resources([triage, triage])


def test_an_agent_cannot_redefine_a_fixed_system(tmp_path: Path) -> None:
    rogue = triage_variant(
        tmp_path, "test/rogue", lambda task: task.update(performer_system=OUTCOME_SYSTEM)
    )
    with pytest.raises(MendariError, match="two terminology resources share"):
        terminology.resources([rogue])


def test_resource_ids_are_valid_fhir_ids() -> None:
    assert resource_id("mendari-test/triage-destination") == "mendari-test-triage-destination"
    long_a, long_b = "x/" + "a" * 80, "x/" + "a" * 79 + "b"
    for text in (long_a, long_b, "Ünïcode ünd spaces", "///"):
        assert ID.match(resource_id(text)), text
    assert len(resource_id(long_a)) <= 64
    assert resource_id(long_a) != resource_id(long_b)


def test_display_shortens_on_a_word_boundary() -> None:
    assert display("  Chest pain,\n  trouble breathing.  ") == "Chest pain, trouble breathing."
    words = " ".join(["word"] * 100)
    short = display(words)
    assert len(short) <= DISPLAY_LIMIT and short.endswith("word…")
    assert words.startswith(short.removesuffix("…"))
    unbroken = display("x" * 400)
    assert len(unbroken) == DISPLAY_LIMIT and unbroken.endswith("x…")
    exact = "y" * DISPLAY_LIMIT
    assert display(exact) == exact


def test_a_resource_id_with_a_trailing_line_break_is_not_a_fhir_id() -> None:
    """`$` matches before a final newline, so `outcome\\n` passed the id check."""
    terminology._check([{"resourceType": "CodeSystem", "id": "outcome", "url": "urn:x:1"}])
    with pytest.raises(MendariError, match="not a FHIR id"):
        terminology._check([{"resourceType": "CodeSystem", "id": "outcome\n", "url": "urn:x:2"}])
