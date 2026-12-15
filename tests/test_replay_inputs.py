# SPDX-License-Identifier: Apache-2.0
"""What a decision's policy reads, and which of it the stored record keeps (statement 7 of
docs/engineering-standard.md: a decision can be replayed from its record alone; ADR-0040,
notes/plans/e6-replay-trial.md).

Persisting the replay inputs on the final decision path is a schema change, still to be made.
This file keeps it achievable: it lists, by introspection, every input the policy decides from
(`apply_policy`'s parameters, the manifest fields its `PolicyView` carries, what `_policed`
folds into them on the live path, and each kind of cap a provider finds), records decisions
through a real store that exercise each, and reads back what is stored. An input is persisted
when a reader of the stored record alone (`READ`) gives back exactly what the policy was given,
on every decision recorded here. Every other input is in `NOT_YET_PERSISTED`, with why, and the
field of the replay member (`core/replay_wire.py`) that would carry it.

`NOT_YET_PERSISTED` only shrinks, as `STILL_TO_HOLD` does in tests/test_engineering_standard.py:
a new input that is neither persisted nor recorded fails, and so does an entry whose input the
record now carries (remove it). A key the stored record gains fails until it is classified."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, fields, replace
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple, get_type_hints
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core import decision as decision_module
from mendari.core import replay, replay_wire, workflow_runs
from mendari.core.actions import Proposed
from mendari.core.decision import DecisionResult
from mendari.core.phi import PhiPolicy
from mendari.core.policy import GovernanceOverride, PolicyInputs, apply_policy
from mendari.core.policy_view import PolicyView
from mendari.core.spec import AgentManifest
from mendari.errors import ProviderError
from mendari.providers import PROVIDER_TYPES, Provider, ProviderOutput
from mendari.providers.signals import KINDS, Cap, Signals

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "docs" / "engineering-standard.md"


class Gap(NamedTuple):
    """Why an input is not yet in the stored record, and the replay member's fields that would
    carry it (`replay_wire.Facts`, `evaluation.` for `replay_wire.Evaluation`)."""

    reason: str
    wire: tuple[str, ...]


# The inputs the stored record does not yet carry. Only shrinks: remove an entry when its input
# is persisted (this file then says so), and never add one but for a new input.
NOT_YET_PERSISTED: dict[str, Gap] = {
    "answers": Gap(
        "kept rounded to 6 places (Answer.to_dict), not as the exact binary64 the policy compared",
        ("evaluation.answers",),
    ),
    "variants": Gap(
        "only a slot that answered names its variant (answers[*].provider); a failed one's is lost",
        ("evaluation.variants",),
    ),
    "hold": Gap(
        "only in the reasons' words: the operator's hold, the quota and shadow mode are not kept",
        ("evaluation.holds", "evaluation.quota", "shadow"),
    ),
    "blocks_to_person": Gap(
        "why nobody vouches for an agent from a registry is only in the reasons' words",
        ("evaluation.origin",),
    ),
    "site_code": Gap(
        "the record keeps the site code map's stamp (site_codes), not the code sets translated",
        ("evaluation.translated",),
    ),
    "not_offered": Gap(
        "the record keeps the EHR declaration's stamp, not the lists read without a source",
        ("limits",),
    ),
    "canned": Gap(
        "that the answers were canned is only in the reasons' words", ("evaluation.canned",)
    ),
    "caps": Gap(
        "the caps a provider found (Signals) are only in the reasons' words",
        ("evaluation.caps",),
    ),
    "actions": Gap(
        "not in the record (to_record); an action.proposed event keeps no allow_auto or disputed",
        ("evaluation.proposals",),
    ),
    "policy.thresholds": Gap(
        "the manifest is named by its digest only, not kept in the record",
        ("evaluation.auto", "evaluation.review"),
    ),
    "policy.rules": Gap(
        "the manifest is named by its digest only, not kept in the record",
        ("evaluation.rules",),
    ),
    "policy.labels": Gap(
        "the manifest is named by its digest only, not kept in the record",
        ("evaluation.labels",),
    ),
    "policy.automation_requires": Gap(
        "the manifest is named by its digest only, not kept in the record",
        ("evaluation.variants",),
    ),
    "policy.default_priority": Gap(
        "the record keeps the decided priority, not the policy's default",
        ("priority",),
    ),
    "policy.fallback": Gap(
        "the record names it only when the outcome falls back (ABSTAIN, BLOCK)",
        ("fallback",),
    ),
    "risk.level": Gap(
        "the manifest is named by its digest only, not kept in the record",
        ("evaluation.risk",),
    ),
    "checked": Gap(
        "the proposals as checked are not in the record; their events lack allow_auto and disputed",
        ("evaluation.proposals",),
    ),
    "hold_read": Gap(
        "the hold read from the store is only in the reasons' words",
        ("evaluation.holds",),
    ),
    "origin_holds": Gap(
        "why nobody vouches for the agent is only in the reasons' words",
        ("evaluation.origin",),
    ),
    "over_quota": Gap(
        "that the organization's quota was used up is only in the reasons' words",
        ("evaluation.quota",),
    ),
    "caps.calibration": Gap(
        "the version cap (calibration against the service version) is only in the reasons",
        ("evaluation.caps",),
    ),
    "caps.repeat": Gap(
        "the repeated runs' second signal is only in the reasons' words",
        ("evaluation.caps",),
    ),
    "caps.check": Gap(
        "the second model's signal is only in the reasons' words",
        ("evaluation.caps",),
    ),
}
# Fields a `PolicyView` carries that no policy step reads: a replay may leave them out
# (`core/replay.py` fills them with placeholders). Shown below by changing them.
NOT_READ: dict[str, str] = {
    "risk.category": "a label for people; the policy reads only the risk level",
    "risk.rationale": "a label for people; the policy reads only the risk level",
}


def _answers(record: Mapping[str, Any]) -> dict[str, tuple[Any, ...]]:
    return {
        question: (a["label"], a["confidence"], a["probabilities"], a.get("value"))
        for question, a in record["answers"].items()
    }


def _run_caps(record: Mapping[str, Any]) -> tuple[str, ...]:
    link = record.get("workflow_run")
    if link is None:
        return ()
    upstream = tuple(workflow_runs.Upstream(**item) for item in link["upstream"])
    return workflow_runs.caps(workflow_runs.RunLink(link["id"], tuple(link["after"]), upstream))


def _governance(record: Mapping[str, Any]) -> GovernanceOverride | None:
    found = record["governance"]
    return None if found is None else GovernanceOverride(**found)


# The best reading of each input from a stored record alone. An input with no reader is in no
# key of the record. A reader that gives back what the policy was given, on every decision
# here, makes its input persisted.
READ: dict[str, Callable[[Mapping[str, Any]], Any]] = {
    "answers": _answers,
    "failures": lambda record: record["errors"],
    "governance": _governance,
    "variants": lambda record: {
        answer["provider"]["slot"]: answer["provider"]["variant"]
        for answer in record["answers"].values()
    },
    "workflow_run": _run_caps,
    "policy.primary": lambda record: record["primary"],
    "policy.fallback": lambda record: record["fallback"],
    "shadow": lambda record: "shadow" in record,
}
# Every key a stored record has, and the input it carries (None: none the policy reads).
RECORD_KEYS: dict[str, str | None] = {
    "id": None,
    "created_at": None,
    "agent": None,  # names the manifest by id, version and digest: not its policy
    "outcome": None,
    "recommendation": None,
    "priority": None,
    "confidence": None,
    "primary": "policy.primary",
    "answers": "answers",
    "reasons": None,  # the policy's words: what it decided, not what it decided from
    "rule": None,
    "fallback": "policy.fallback",
    "errors": "failures",
    "latency_ms": None,
    "cost_usd": None,
    "usage": None,
    "input_hash": None,
    "governance": "governance",
    "input_issues": None,
    "data_coverage": None,
    "site_codes": None,
    "ehr_declaration": None,
    "promotion": None,
    "written": None,
    "workflow_run": "workflow_run",
    "shadow": "shadow",
    "input": None,  # the agent's input: its answers need the model again
}


def inputs() -> set[str]:
    """Every input the policy decides from on the live path, by introspection."""
    found = {name for name in inspect.signature(apply_policy).parameters if name != "manifest"}
    # A decision keeps them as `PolicyInputs`: the same names.
    assert found == {field.name for field in fields(PolicyInputs)}
    hints = get_type_hints(PolicyView)
    for field in fields(PolicyView):
        if field.compare:  # the rest are the observer's, never read by the policy
            model = hints[field.name]
            assert issubclass(model, BaseModel), field.name
            found |= {f"{field.name}.{name}" for name in model.model_fields}
    policed = inspect.signature(decision_module._policed).parameters
    found |= {name for name in policed if name not in ("manifest", "base")}
    found |= {f"caps.{kind}" for kind in KINDS}
    return found


PRIVATE = "SYNTHETIC-"


@cache
def _agent() -> Agent:
    """The demo's manifest under a fixture id, with a synthetic identity: risk level 1 and a
    variant automation requires, so that each manifest field the policy reads holds something."""
    demo = load_agent(ROOT / "agents/portal-message-agent")
    raw = demo.manifest.model_dump()
    raw.update(id="mendari-test/replay-inputs", evaluation={}, rubrics={}, cds_hooks=None)
    raw["risk"]["level"] = 1
    raw["policy"]["automation_requires"] = {"reader": ["agent"]}
    return replace(demo, manifest=AgentManifest.model_validate(raw), digest="sha256:" + "5" * 64)


class _Reader(Provider):
    """Stands in for the agent's service only: what each synthetic case answers."""

    type = "agent"
    proposes = True

    def answer(self, inputs: Mapping[str, Any]) -> ProviderOutput:
        case = inputs["message"]["body"].removeprefix(PRIVATE)
        if case == "failed":
            raise ProviderError("provider_unavailable", "synthetic")
        # Not a number of 6 places: a record that rounds loses it.
        request = {"refill": 0.95 + 1e-9, "appointment": 0.05 - 1e-9, "other": 0.0}
        answers = {
            "request": self.make_answer("request", request, (PRIVATE + "evidence",)),
            "urgent_symptoms": self.make_answer("urgent_symptoms", {"no": 1.0, "yes": 0.0}),
        }
        if case == "plain":
            return ProviderOutput(answers)
        return ProviderOutput(
            answers,
            canned="synthetic answers read from a file",
            actions=(Proposed("send_acknowledgement", {"template": "received"}, slot="reader"),),
            signals=Signals(caps=tuple(Cap(kind, f"synthetic {kind} cap") for kind in KINDS)),
        )


@dataclass(frozen=True)
class Recorded:
    result: DecisionResult
    stored: str  # the record's row, as kept
    record: dict[str, Any]
    policed: dict[str, Any]  # `_policed`'s arguments, on the decision's last word
    sealed: Any  # its `decision_inputs` row, opened: (input, details)


@pytest.fixture(scope="module")
def recorded() -> Iterator[list[Recorded]]:
    """Synthetic decisions through a real store (PHI mode `encrypt`, so `decision_inputs` is
    written), that between them give every input the policy reads that a case can give a value."""
    agent = _agent()
    phi = PhiPolicy("encrypt", bytes(range(32)), bytes(range(32, 64)))
    calls: list[dict[str, Any]] = []
    real = decision_module._policed

    def spy(*args: Any, **kwargs: Any) -> Any:
        bound = inspect.signature(real).bind(*args, **kwargs)
        bound.apply_defaults()
        calls.append(dict(bound.arguments))
        return real(*args, **kwargs)

    found: list[Recorded] = []
    with (
        AuditStore(":memory:", phi=phi) as store,
        patch.dict(PROVIDER_TYPES, agent=_Reader),
        patch.object(decision_module, "_policed", spy),
    ):
        plain = Decision(agent, store=store)
        loaded = Decision(
            agent,
            store=store,
            governance=GovernanceOverride("synthetic approver", "synthetic reference"),
            hold_source=lambda _: "synthetic hold",
            canned_cap=True,
        )

        def decide(engine: Decision, case: str, **kwargs: Any) -> DecisionResult:
            given = {"message": {"subject": "synthetic", "body": PRIVATE + case}}
            result = engine.decide(given, **kwargs)
            with store._db.snapshot() as db:
                row = db.one("SELECT record FROM decisions WHERE id = ?", (result.id,))
                sealed = db.one(
                    "SELECT ciphertext, details FROM decision_inputs WHERE decision_id = ?",
                    (result.id,),
                )
            assert row is not None and sealed is not None
            opened = (
                phi.decrypt(result.id, sealed["ciphertext"]),
                sealed["details"] and phi.open_details(result.id, sealed["details"]),
            )
            assert opened[0] == given
            found.append(
                Recorded(result, row["record"], json.loads(row["record"]), calls[-1], opened)
            )
            return result

        decide(plain, "plain")
        decide(plain, "failed")
        with patch.object(Decision, "_origin_holds", lambda self: ["synthetic origin hold"]):
            first = decide(
                loaded,
                "loaded",
                shadow=True,
                translated=("http://loinc.org",),
                not_offered=("synthetic list read without a source",),
            )
            decide(loaded, "linked", shadow=True, after=[first.id])
    yield found


def live(item: Recorded, name: str) -> Any:
    """What the policy was given as input `name` on this decision."""
    result, inputs_given = item.result, item.result.policy_inputs
    head, _, part = name.partition(".")
    if head in ("policy", "risk"):
        return getattr(getattr(_agent().manifest, head), part)
    if head == "caps" and part:
        return result.signals.reasons([kind for kind in KINDS if kind == part])
    if name in item.policed:
        return item.policed[name]
    assert inputs_given is not None, f"no policy ran on {result.id}"
    value = getattr(inputs_given, name)
    if name == "answers":
        return {
            question: (answer.label, answer.confidence, answer.probabilities, answer.value)
            for question, answer in value.items()
        }
    return tuple(value) if isinstance(value, tuple | list) else value


def persisted(name: str, items: list[Recorded]) -> bool:
    read = READ.get(name)
    return read is not None and all(read(item.record) == live(item, name) for item in items)


def test_every_input_is_classified() -> None:
    found = inputs()
    for name in sorted(found):
        assert name in READ or name in NOT_YET_PERSISTED or name in NOT_READ, (
            f"{name!r} is a new input of the policy: persist it in the decision record (and read "
            "it in READ here), or record it in NOT_YET_PERSISTED with why"
        )
    stale = sorted((set(READ) | set(NOT_YET_PERSISTED) | set(NOT_READ)) - found)
    assert stale == [], f"no longer an input of the policy: remove {stale} here"
    assert not set(NOT_READ) & (set(READ) | set(NOT_YET_PERSISTED))


def test_not_yet_persisted_only_shrinks(recorded: list[Recorded]) -> None:
    """The ratchet: each input is persisted (read back exactly from every stored record here)
    or recorded as not yet; an entry whose input became persisted is to be removed."""
    for name in sorted(inputs() - set(NOT_READ)):
        if persisted(name, recorded):
            assert name not in NOT_YET_PERSISTED, (
                f"{name!r} is now read back exactly from the stored record: remove it from "
                "NOT_YET_PERSISTED"
            )
        else:
            assert name in NOT_YET_PERSISTED, (
                f"{name!r} is not read back from the stored record: persist it, or record it in "
                "NOT_YET_PERSISTED with why"
            )
    for name, gap in NOT_YET_PERSISTED.items():
        assert gap.reason and "\n" not in gap.reason and len(gap.reason) <= 100, name


def test_what_is_persisted_was_given_a_value(recorded: list[Recorded]) -> None:
    """A persisted input agrees on a decision that gave it something, not only on empty ones."""
    for name in sorted(inputs()):
        if name not in NOT_YET_PERSISTED and name not in NOT_READ:
            assert any(live(item, name) for item in recorded), f"no case here gives {name!r}"


def test_the_cases_give_what_is_not_yet_persisted(recorded: list[Recorded]) -> None:
    """Each entry the cases can give is given, so that it is a loss of the record, not of the
    cases, that keeps it here: all but the quota, which needs a day's decisions used up."""
    empty = sorted(
        name
        for name in NOT_YET_PERSISTED
        if not any(live(item, name) for item in recorded) and name != "over_quota"
    )
    assert empty == []


def test_the_record_carries_no_unclassified_key(recorded: list[Recorded]) -> None:
    keys = {key for item in recorded for key in item.record}
    new = sorted(keys - set(RECORD_KEYS))
    assert new == [], (
        f"the stored decision record has new keys {new}: say in RECORD_KEYS which input each "
        "carries, read it in READ, and remove what it persists from NOT_YET_PERSISTED"
    )
    for key, name in RECORD_KEYS.items():
        assert name is None or name in READ, key
    # No replay member yet: the live path writes none (ADR-0040), so a stored record is
    # `legacy` to the replay reader. When one is written, this changes with the entries above.
    for item in recorded:
        assert not {"record_format", "policy_replay"} & item.record.keys()
        assert replay.document(item.stored.encode()) == replay.Report("legacy")


def test_decision_inputs_carry_no_policy_input(recorded: list[Recorded]) -> None:
    """The sealed row keeps the agent's input (asked of the model again, never replayed) and each
    answer's evidence, and nothing the policy reads."""
    for item in recorded:
        _, details = item.sealed
        if details:
            assert set(details) == {"evidence"}
            assert set(details["evidence"]) <= set(item.result.answers)
            assert all(
                isinstance(text, str) for given in details["evidence"].values() for text in given
            )


def test_what_no_policy_step_reads(recorded: list[Recorded]) -> None:
    manifest = _agent().manifest
    other = manifest.risk.model_copy(update={"category": "other", "rationale": "other"})
    for item in recorded:
        if item.result.policy_inputs is None:
            continue
        changed = manifest.model_copy(update={"risk": other})
        given = item.result.policy_inputs
        decided = given.apply(manifest)
        assert decided == given.apply(changed)
        assert (decided.outcome, decided.reasons) == (item.result.outcome, item.result.reasons)
    for name in NOT_READ:
        head, _, part = name.partition(".")
        assert head == "risk" and part in ("category", "rationale")


def test_every_gap_has_a_home_in_the_replay_member() -> None:
    """What persisting an input would fill is already in the replay member's closed shape."""
    for name, gap in NOT_YET_PERSISTED.items():
        assert gap.wire, name
        for path in gap.wire:
            model: type[BaseModel] = replay_wire.Facts
            head, _, part = path.partition(".")
            if part:
                assert head == "evaluation", path
                model, head = replay_wire.Evaluation, part
            assert head in model.model_fields, f"{name}: {path} is no field of the replay member"


def test_statement_7_names_this_file() -> None:
    for line in STANDARD.read_text().splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[0] == "7":
            assert f"`tests/{Path(__file__).name}`" in cells[2]
            assert cells[3], "statement 7 still has its replay inputs to persist"
            return
    raise AssertionError("statement 7 is missing")
