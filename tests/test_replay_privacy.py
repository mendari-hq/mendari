# SPDX-License-Identifier: Apache-2.0
"""What a stored replay member holds, through the real writer (notes/plans/e6-engine-6.md,
section 2, "What the member reveals", and batch 4; ADR-0040).

`Decision.decide` records into a real store in PHI modes `off`, `hash` and `encrypt`. A canary is
placed everywhere a decision can carry text: the input, an answer's evidence, a written output,
an action's arguments, an action no manifest declares, the hold's and the origin's reasons, the
governance reference and approver, a provider's error, a limitation, a code system translated, a
key that could not be read and a refusal. Each branch is recorded: the policy's, a refused
input, an unreadable one, one decided while a hold was set (which moves no stop of a decision
that waits for a person: a member rebuilt under a moved stop is `tests/test_replay_capture.py`'s),
and one whose member could not be made (`unavailable`). The member's raw bytes are read from the
database, and again after erasure, purge and the retirement of a key (a store opened without
it): no canary is in them, in their bytes or in any string they decode to, and no identifier but
the agent's digest (no decision's, upstream's, approval's or action's id), nor in a log line, a
count or a metric's measurement when capture fails.

The member is not free of information. It keeps every score whole, where the record rounds to
six places: a number an agent's service placed past the sixth decimal stays, and no erasure
removes it. That is a known limit, recorded here (`test_digits_past_the_sixth_decimal_stay`)."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from functools import cache
from typing import Any
from unittest.mock import patch

import pytest

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core import replay, replay_arithmetic, replay_capture, replay_wire, telemetry
from mendari.core.actions import Proposed
from mendari.core.audit import _retention
from mendari.core.canonical import canonical
from mendari.core.decision import ApprovedOverride, DecisionResult
from mendari.core.phi import PhiPolicy, key_id
from mendari.core.policy import GovernanceOverride
from mendari.core.spec import AgentManifest
from mendari.errors import ProviderError
from mendari.providers import PROVIDER_TYPES, Provider, ProviderOutput
from mendari.providers.signals import KINDS, Cap, Signals
from tests.conftest import DEMO_AGENT_DIR, INPUT_HASH_KEY
from tests.support.otel_capture import Capture
from tests.test_held_texts import MODES
from tests.test_stops_moved import ORG, in_flight

CANARY = "CANARY-9c1e"
# A number an agent's service could choose, an identifier in its digits past the sixth decimal.
HIDDEN = 0.95 + 4.2424242e-9
NEW_KEY = bytes(range(64, 96))


@cache
def _agent() -> Agent:
    """The demo's manifest under a fixture id, at risk level 2 (so a risk approval governs it)
    and with a variant automation requires, so that every part of the policy holds something."""
    demo = load_agent(DEMO_AGENT_DIR)
    raw = demo.manifest.model_dump()
    raw.update(id="mendari-test/replay-privacy", evaluation={}, rubrics={}, cds_hooks=None)
    raw["risk"]["level"] = 2
    raw["policy"]["automation_requires"] = {"reader": ["agent"]}
    return replace(demo, manifest=AgentManifest.model_validate(raw), digest="sha256:" + "6" * 64)


class _Canary(Provider):
    """Stands in for the agent's service: a canary in every text it may return."""

    type = "agent"
    proposes = True

    def answer(self, inputs: Mapping[str, Any]) -> ProviderOutput:
        if "failed" in inputs["message"]["body"]:
            raise ProviderError("provider_unavailable", f"{CANARY} provider error")
        request = {"refill": HIDDEN, "appointment": 1 - HIDDEN, "other": 0.0}
        answers = {
            "request": self.make_answer("request", request, (f"{CANARY} evidence",)),
            "urgent_symptoms": self.make_answer("urgent_symptoms", {"no": 1.0, "yes": 0.0}),
        }
        return ProviderOutput(
            answers,
            outputs={"acknowledgement": f"{CANARY} written text"},
            actions=(
                Proposed("assign_queue", {"queue": "refill"}, slot="reader"),
                Proposed("send_acknowledgement", {"template": f"{CANARY}"}, slot="reader"),
                Proposed(f"{CANARY}_undeclared", {"why": f"{CANARY} argument"}, slot="reader"),
            ),
            signals=Signals(caps=tuple(Cap(kind, f"{CANARY} {kind} cap") for kind in KINDS)),
        )


@dataclass
class Kept:
    branch: str
    result: DecisionResult
    member: bytes


def members(store: AuditStore) -> dict[str, bytes]:
    """Each decision's member, as the raw bytes of its stored record hold it."""
    with store._db.snapshot() as db:
        rows = db.all("SELECT id, record FROM decisions ORDER BY id")
    found = {}
    for row in rows:
        text = str(row["record"])
        raw = canonical(json.loads(text)["policy_replay"])
        assert f'"policy_replay":{raw}' in text
        found[str(row["id"])] = raw.encode()
    return found


def identifiers(kept: list[Kept], approval: str) -> set[str]:
    """Every identifier a decision has but the agent's digest: its own id, those of the
    decisions it follows, its approval's and its actions'."""
    found = {approval}
    for each in kept:
        found.add(each.result.id)
        found.update(a.id for a in each.result.actions or ())
        if each.result.workflow_run is not None:
            found.update(entry.id for entry in each.result.workflow_run.upstream)
    return found


def strings(value: Any) -> Iterator[str]:
    """Every string a decoded document holds, its keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, held in value.items():
            yield key
            yield from strings(held)
    elif isinstance(value, list):
        for held in value:
            yield from strings(held)


def clean(data: bytes, ids: set[str]) -> None:
    """Neither in the bytes nor in what they decode to (a `\\u` escape would hide a word from
    the bytes alone)."""
    decoded = list(strings(json.loads(data)))
    for text in (data.decode(), *decoded):
        assert CANARY not in text and "CANARY" not in text, text
        for name in ids:
            assert name not in text and name[:8] not in text, name  # nor a telling prefix


@pytest.fixture(params=list(MODES))
def mode(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def listener() -> Capture:
    """A deployment's own meter provider, while capture fails."""
    return Capture()


@pytest.fixture
def recorded(
    db_target: str,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    listener: Capture,
) -> Iterator[tuple[AuditStore, list[Kept], str]]:
    """One decision of each branch, recorded by `decide` into a real store in `mode`."""
    agent = _agent()
    with AuditStore(db_target, phi=MODES[mode]) as store, patch.dict(PROVIDER_TYPES, agent=_Canary):
        approval = store.approve_automation(
            agent_id=agent.id,
            agent_digest=agent.digest,
            risk_level=2,
            approver=f"{CANARY} approver",
            reference=f"{CANARY} reference",
            expires_at="2099-01-01T00:00:00+00:00",
        )

        def held(served: Agent) -> str | None:
            hold = store.hold_for(served.id, served.digest, ORG)
            return None if hold is None else f"{CANARY} hold {hold['id']}"

        def governance(served: Agent) -> ApprovedOverride | None:
            found = store.active_approval(served.id, served.digest)
            if found is None:
                return None
            override = GovernanceOverride(found["approver"], found["reference"])
            return ApprovedOverride(override=override, approval_id=str(found["id"]))

        engine = Decision(agent, store=store, hold_source=held, governance_source=governance)
        kept: list[Kept] = []

        def decide(branch: str, body: str = "please refill", **extra: Any) -> DecisionResult:
            given = {"message": {"subject": CANARY, "body": f"{CANARY} {body}"}}
            made = engine.decide(given, **extra)
            kept.append(Kept(branch, made, b""))
            return made

        first = decide(
            "policy",
            translated=(f"http://{CANARY}.example/codes",),
            not_offered=(f"{CANARY} limitation",),
        )
        decide("policy", after=[first.id])
        decide("refused", rejected=(f"{CANARY} refusal",), after=[first.id])
        decide("unreadable", unreadable=((f"{CANARY} key", "not_fetched"),))
        decide("failed", "failed")  # the provider's error, with its words

        def hold() -> None:
            store.hold_automation(
                org=None, agent_id=None, agent_digest=None, reason=f"{CANARY} hold", set_by="rn"
            )

        with in_flight(hold):
            decide("hold_in_flight")

        def origin(_self: Decision, sources: list[str]) -> list[str]:
            sources.append("unknown")
            return [f"{CANARY} origin hold"]

        with patch.object(Decision, "_origin_holds", origin):
            decide("origin")

        def broken(*_: Any) -> Any:
            raise RuntimeError(f"{CANARY} {first.id}")

        with (
            caplog.at_level(logging.DEBUG),
            telemetry.override(meter_provider=listener.meter_provider),
        ):
            monkeypatch.setattr(replay_capture, "_caps", broken)
            decide("unavailable")
            monkeypatch.undo()
        found = members(store)
        for i, each in enumerate(kept):
            kept[i] = replace(each, member=found[each.result.id])
        yield store, kept, str(approval["id"])


def test_no_canary_and_no_identifier_is_in_a_stored_member(
    recorded: tuple[AuditStore, list[Kept], str],
    mode: str,
    caplog: pytest.LogCaptureFixture,
    listener: Capture,
) -> None:
    _, kept, approval = recorded
    ids = identifiers(kept, approval)
    assert {each.branch for each in kept} == {
        "policy", "refused", "unreadable", "failed", "hold_in_flight", "origin", "unavailable"
    }  # fmt: skip
    for each in kept:
        clean(each.member, ids)
        status = replay.document(each.member).status
        expected = {"refused": "no_policy", "unreadable": "no_policy", "unavailable": "unavailable"}
        assert status == expected.get(each.branch, "same"), each.branch
    # The hold made while `hold_in_flight` was decided moves no stop of a decision that already
    # waits for a person (its stops are read again only where it automates; a rebuild's member
    # is `tests/test_replay_capture.py`'s): it keeps the facts it was decided on, and the next
    # decision has the hold, as a kind, without its reason.
    in_flight_then = next(each for each in kept if each.branch == "hold_in_flight")
    view = replay_wire.read(in_flight_then.member).facts.evaluation
    assert view is not None and view.holds == []
    after = next(each for each in kept if each.branch == "origin")
    view = replay_wire.read(after.member).facts.evaluation
    assert view is not None and view.holds == ["operator"] and view.origin == ["unknown"]
    policy = replay_wire.read(kept[0].member)
    assert policy.facts.evaluation and policy.facts.evaluation.governance
    assert policy.facts.evaluation.governance.source == "external"
    # What capture's failure says, and counts: its cause, and nothing of the decision.
    for line in caplog.messages:
        assert CANARY not in line
        assert not any(name in line for name in ids), line
    assert set(telemetry.replay_tally()["omitted"]) <= set(replay_capture.CAUSES)
    # A deployment's meter provider is given the cause, and nothing of the decision.
    counted = listener.measured(telemetry.REPLAY_UNAVAILABLE)
    assert [m.attributes for m in counted] == [{telemetry.REPLAY_CAUSE: "internal"}]
    for measurement in listener.measurements:
        for value in measurement.attributes.values():
            assert CANARY not in str(value) and not any(name in str(value) for name in ids)


def test_a_member_outlasts_erasure_purge_and_a_key_s_retirement(
    recorded: tuple[AuditStore, list[Kept], str], mode: str, db_target: str
) -> None:
    """The member is the record's, as the record is the chain's: erasure, purge and a key's
    retirement leave it byte for byte (section 2, "Erasure, purge and key retirement")."""
    store, kept, approval = recorded
    before = members(store)
    ids = identifiers(kept, approval)
    if mode != "hash":  # under `hash` nothing is kept apart from the chain to erase
        store.erase_input(kept[0].result.id, erased_by="dpo", reason="request")
    assert members(store) == before
    # In batches of four, each in a session of its own, as a larger store purges: what one
    # session sends under the chain's lock stays what the suite's other purges send.
    with patch.object(_retention, "PURGE_BATCH", 4):
        store.purge(0, source="command")
    assert members(store) == before
    if mode == "encrypt":
        old = MODES["encrypt"]
        ring = PhiPolicy(mode="encrypt", key=NEW_KEY, hash_key=INPUT_HASH_KEY, read_keys=(old.key,))
        with AuditStore(db_target, phi=ring) as rotated:
            rotated.rotate_phi(to=key_id(NEW_KEY))
            assert members(rotated) == before
        # The old key retired: a store opened without it reads the same members.
        retired = PhiPolicy(mode="encrypt", key=NEW_KEY, hash_key=INPUT_HASH_KEY)
        with AuditStore(db_target, phi=retired) as without:
            assert members(without) == before
            assert without.verify()["ok"]
    for data in before.values():
        clean(data, ids)
    assert store.verify()["ok"]


def test_digits_past_the_sixth_decimal_stay(
    recorded: tuple[AuditStore, list[Kept], str],
) -> None:
    """A known limit (section 2): the record rounds a score to six places, the member keeps all
    64 bits, so what an agent's service placed past the sixth decimal is kept, and nothing
    erases it. Rounding the member alone would have replay judge other numbers."""
    store, kept, _ = recorded
    policy = kept[0]
    with store._db.snapshot() as db:
        row = db.one("SELECT record FROM decisions WHERE id = ?", (policy.result.id,))
    assert row is not None
    rounded = json.loads(row["record"])["answers"]["request"]["confidence"]
    assert rounded == round(HIDDEN, 6) != HIDDEN
    view = replay_wire.read(policy.member).facts.evaluation
    assert view is not None
    (answer,) = [a for a in view.answers if a.question == 0]
    assert replay_arithmetic.real(answer.confidence) == HIDDEN
    assert math.isclose(HIDDEN - 0.95, 4.2424242e-9, rel_tol=1e-6)
