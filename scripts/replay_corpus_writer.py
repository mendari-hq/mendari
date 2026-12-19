# SPDX-License-Identifier: Apache-2.0
"""What writes the replay corpus's records (`scripts/replay_corpus.py`, ADR-0040): decisions made
by an installed Mendari and read back from its own store.

    PYTHONHASHSEED=0 VENV/bin/python -B -P -s scripts/replay_corpus_writer.py

It runs in an environment that holds one wheel of Mendari and what it depends on, and imports
nothing else of this repository: the agent, its cases and the store are the wheel's. Run from
the source tree it refuses, since its records would be evidence of no wheel. The store is a real
one, a SQLite file in PHI mode `hash`, so no input, evidence, written text, argument or note is
kept in it, and the records are read from its rows as they stand. Ids, time and latency are fixed,
so one interpreter's arithmetic and hash seed give the same bytes each time.

It prints JSON lines: first what ran (the engine's version, the interpreter, its arithmetic, its
hash seed, and what the store's own check and scan said), then each record with its file, its case
and the digest its `decision.created` event chained.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mendari import Agent, AuditStore, Decision, __version__, load_agent
from mendari.core import clock, ids, replay_arithmetic
from mendari.core.actions import Proposed
from mendari.core.decision import CallBudget
from mendari.core.phi import PhiPolicy
from mendari.core.policy import GovernanceOverride
from mendari.core.reference import bundled_dir
from mendari.core.spec import AgentManifest
from mendari.errors import ProviderError, StoreBusy
from mendari.evals.harness import load_dataset
from mendari.providers import PROVIDER_TYPES, Provider, ProviderOutput
from mendari.providers.signals import Cap, CapKind, Signals

DEMO, FIXTURES = "demo", "fixtures"
TRIAL = ("filled", "below", "stacked", "shadow")
# Every input, evidence, written text, provider error, action argument and undeclared action's name
# of the cases here holds this word, so the corpus's check finds any of them that a record kept.
# What a record keeps as a reason on purpose holds none of it: a provider's cap, why its answers
# are canned, a refusal, a hold, a code set's name and a list's limitation, each of them a fixed
# synthetic text ("synthetic ...").
PRIVATE = "CORPUS-PRIVATE-"
MOMENT = datetime(2026, 12, 12, 8, 1, 2, tzinfo=UTC)
# The store's hash key is synthetic and public: an input's keyed hash in a record is of a
# synthetic input.
PHI = PhiPolicy("hash", hash_key=bytes(32))


@dataclass(frozen=True)
class Written:
    file: str
    case: str
    record: str
    record_sha256: str


def _demo() -> Agent:
    """The demo agent this Mendari bundles."""
    root = bundled_dir()
    if root is None:
        raise SystemExit("this Mendari bundles no agent")
    return load_agent(root / "portal-message-agent")


def _as_fixture(
    name: str,
    digit: str,
    change: Mapping[str, Any],
    more: Callable[[dict[str, Any]], None] = lambda raw: None,
) -> Agent:
    """The demo's action schemas and output under a synthetic agent of its own id and digest,
    its policy changed by `change` and any other part of its manifest by `more`."""
    demo = _demo()
    raw = demo.manifest.model_dump(by_alias=True)
    raw.update(id=f"mendari-test/{name}", evaluation={}, rubrics={}, cds_hooks=None)
    raw["questions"] = {
        "request": {
            "type": "score",
            "instructions": "Choose a synthetic level.",
            "levels": {k: {"score": i, "criterion": k} for i, k in enumerate("abcd")},
        },
    }
    raw["providers"]["reader"]["answers"] = ["request"]
    raw["policy"].update(change)
    more(raw)
    digest = "sha256:" + digit * 64  # a synthetic identity, never the unmodified demo's
    return replace(demo, manifest=AgentManifest.model_validate(raw), digest=digest)


def trial_agent() -> Agent:
    """The phase-1 trial's agent: a score at its inclusive minimum, and a mass over labels whose
    traversal follows the hash seed."""
    return _as_fixture(
        "replay-trial",
        "4",
        {
            "labels": {"b": {"allow_auto": False}},
            "rules": [
                {
                    "name": "score",
                    "reason": "First.",
                    "when": {"question": "request", "min_score": 2.0},
                    "outcome": "BLOCK",
                    "recommendation": "a",
                    "priority": "stat",
                },
                {
                    "name": "mass",
                    "reason": "Second.",
                    "when": {
                        "question": "request",
                        "labels": ["a", "b", "c", "a"],
                        "min_probability": 0.6000000000000001,
                    },
                    "outcome": "AUTO",
                    "priority": "urgent",
                },
            ],
        },
    )


def zero_agent() -> Agent:
    """Everything the policy reads is the first of its kind: position zero is a real reference."""
    rule = {
        "name": "first",
        "reason": "First.",
        "when": {
            "question": "request",
            "labels": ["a"],
            "min_confidence": 0.0,
            "min_probability": 0.8,
        },
        "outcome": "AUTO",
        "recommendation": "a",
    }
    return _as_fixture(
        "replay-zero",
        "5",
        {
            "labels": {"a": {"allow_auto": False}},
            "automation_requires": {"reader": ["agent"]},
            "rules": [rule],
        },
    )


def plain_agent() -> Agent:
    """One rule over one label, which automates: what stops it is the case's own cap or hold."""
    rule = {
        "name": "only",
        "reason": "Only.",
        "when": {"question": "request", "labels": ["a"], "min_probability": 0.8},
        "outcome": "AUTO",
    }
    return _as_fixture("replay-plain", "8", {"labels": {}, "rules": [rule]})


def wide_agent() -> Agent:
    """One rule more than a member holds (512): its decisions are kept with `bounds`."""
    rules = [
        {
            "name": f"rule-{i}",
            "reason": "Never.",
            "when": {"question": "request", "min_score": 3.5},
            "outcome": "BLOCK",
        }
        for i in range(513)
    ]
    return _as_fixture("replay-wide", "7", {"labels": {}, "rules": rules})


def stops_agent(**change: Any) -> Agent:
    """An agent the thresholds decide (0.9 and 0.5), with a second question whose rules block,
    abstain and automate with nothing to recommend, and an action of each effect, with and without
    free text. Its default answer automates: what stops it is the case's own."""

    def asked(effect: str, values: list[str] | None = None) -> dict[str, Any]:
        """An action whose one argument is a menu, or with none listed, free text."""
        argument = {"type": "string", **({"enum": values} if values else {"maxLength": 200})}
        return {
            "description": f"A synthetic {effect}.",
            "effect": effect,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"value": argument},
            },
        }

    def rule(name: str, outcome: str, when: dict[str, Any], **rest: Any) -> dict[str, Any]:
        return {"name": name, "reason": f"{name}.", "when": when, "outcome": outcome, **rest}

    rules = [
        rule("blocks", "BLOCK", {"question": "second", "labels": ["block"]}),
        rule("abstains", "ABSTAIN", {"question": "second", "labels": ["abstain"]}),
        rule(
            "bounds",
            "HUMAN_REVIEW",
            {"question": "request", "min_confidence": 0.97, "max_score": 0.0},
            priority="asap",
        ),
    ]
    policy: dict[str, Any] = {
        "labels": {"b": {"allow_auto": False}, "c": {"auto_threshold": 0.95}},
        "rules": rules,
    }
    if change.get("risk", 0) < 2:  # no rule may automate an agent of a higher risk level
        rules.append(rule("unnamed", "AUTO", {"question": "second", "labels": ["auto"]}))
    if "requires" in change:
        policy["automation_requires"] = {"reader": change["requires"]}

    def more(raw: dict[str, Any]) -> None:
        raw["risk"]["level"] = change.get("risk", 0)
        choices = ("fine", "block", "abstain", "auto")
        raw["questions"]["second"] = {
            "instructions": "Choose a synthetic option.",
            "criteria": {name: f"Synthetic {name}." for name in choices},
        }
        raw["providers"]["reader"]["answers"] = ["request", "second"]
        raw["actions"] |= {
            "look": asked("read", ["x"]),
            "draft": asked("draft", ["x"]),
            "draft_words": asked("draft"),
            "draft_held": {**asked("draft", ["x"]), "allow_auto": False},
            "write": asked("write", ["x"]),
            "write_words": asked("write"),
            "remind": asked("contact", ["x"]),
            "order": asked("order", ["x"]),
        }

    return _as_fixture("replay-stops", change.get("digit", "6"), policy, more)


def pulled_agent(**change: Any) -> Agent:
    """`stops_agent` as one pulled from a registry, which the deployment does not own."""
    return replace(stops_agent(), origin="hub", **{"origin_record": {}, **change})


def _busy(_: Agent) -> Any:
    raise StoreBusy("connection")


def _use(name: str, argument: str = "x", **rest: Any) -> Proposed:
    return Proposed(name, {"value": argument}, slot="reader", **rest)


QUEUE = Proposed("assign_queue", {"queue": "refill"}, slot="reader")
EVERY_EFFECT = tuple(_use(name) for name in ("look", "draft", "write", "remind", "order"))


@dataclass(frozen=True)
class Said:
    """What the agent's service answers in one case: by default, an answer that automates."""

    request: Mapping[str, float] | None = field(default_factory=lambda: {"a": 0.9, "b": 0.1})
    second: str | None = "fine"
    score: float | None = None  # None: the expected score of `request`
    failures: Mapping[str, str] = field(default_factory=dict)
    down: bool = False  # the whole call failed
    caps: tuple[CapKind, ...] = ()
    canned: str | None = None
    actions: tuple[Proposed, ...] = (QUEUE,)


@dataclass(frozen=True)
class Case:
    """One decision: the agent, what its service answers, how the engine stands (`Decision`'s
    settings), what the call gives (`decide`'s) and the cases it follows."""

    agent: Callable[[], Agent] = stops_agent
    said: Said = field(default_factory=Said)
    engine: Mapping[str, Any] = field(default_factory=dict)
    given: Mapping[str, Any] = field(default_factory=dict)
    after: tuple[str, ...] = ()
    over_quota: bool = False
    apart: bool = False  # recorded by a tool that calls the store itself, with no basis to keep


def _governed(**change: Any) -> GovernanceOverride:
    return GovernanceOverride("synthetic committee", "synthetic-1", **change)


BLOCKS = Said(second="block")
CANNED = "synthetic canned answers"
SET, LIST = "synthetic code set", "synthetic list"
EVERY_CAP: tuple[CapKind, ...] = ("calibration", "repeat", "check")
OTHER = partial(stops_agent, digit="9")  # another version of the agent
HELD = {"hold_source": lambda _: "synthetic hold"}
APPROVED = {"origin_cap": True, "origin_approval": lambda _: True}
WAITS = Said(request={"a": 0.6, "b": 0.4}, actions=())
MANY = ("other-waits-1", "other-waits-2", "other-waits-3", "other-waits-4")
BLOCKED = ("block-stands", "many-blocked-2", "many-blocked-3", "many-blocked-4")

# The fixtures, in the order they are decided: each is a case of `fixtures.jsonl`. No mass in them
# has more than one term, so no hash seed changes their bytes. What each must give is written in
# `replay_corpus.py`, from the specification.
CASES: Mapping[str, Case] = {
    "ordinal-zero": Case(zero_agent),
    "pre-policy-refused": Case(
        plain_agent, given={"rejected": ("synthetic refusal",), "shadow": True}
    ),
    "pre-policy-unreadable": Case(
        plain_agent, given={"unreadable": (("record", "not_fetched"),), "shadow": True}
    ),
    "provider-failed": Case(plain_agent, Said(down=True)),
    "provider-capped": Case(plain_agent, Said(caps=EVERY_CAP)),
    "on-hold": Case(plain_agent, engine=HELD),
    "after-held": Case(zero_agent, after=("ordinal-zero",)),
    "omitted-bounds": Case(wide_agent),
    "omitted-no-basis": Case(plain_agent, apart=True),
    # The thresholds and a rule's bounds, each at its edge, and the two sides of an abstention.
    "auto-at-threshold": Case(),
    "auto-under-threshold": Case(said=Said(request={"a": 0.8999, "b": 0.1001})),
    "review-at-threshold": Case(said=Said(request={"a": 0.5, "b": 0.3, "d": 0.2})),
    "review-under-threshold": Case(
        said=Said(request={"a": 0.4999, "b": 0.3, "d": 0.2001}, actions=EVERY_EFFECT)
    ),
    "label-threshold": Case(said=Said(request={"c": 0.94, "a": 0.06})),
    "label-at-threshold": Case(said=Said(request={"c": 0.95, "a": 0.05})),
    "label-never": Case(said=Said(request={"b": 0.95, "a": 0.05})),
    "rule-bounds": Case(said=Said(request={"a": 0.97, "b": 0.03}, score=0.0)),
    "rule-under-confidence": Case(said=Said(request={"a": 0.9699, "b": 0.0301}, score=0.0)),
    "rule-over-score": Case(
        said=Said(request={"a": 0.97, "b": 0.03}, score=math.nextafter(0.0, 1.0))
    ),
    "rule-noted": Case(
        said=Said(request={"a": 0.97, "b": 0.03}, score=0.0, canned=CANNED),
        engine={"canned_cap": True},
        given={"translated": (SET,), "not_offered": (LIST,)},
    ),
    "rule-abstains": Case(said=Said(second="abstain")),
    "no-recommendation": Case(
        said=Said(request=None, second="auto", failures={"request": "budget_exhausted"})
    ),
    "absent": Case(said=Said(request=None, failures={"request": "timeout"})),
    # A provider's failure and caps, each alone.
    "failure-elsewhere": Case(said=Said(second=None, failures={"second": "quota_exhausted"})),
    "failure-partial": Case(
        said=Said(failures={"request": "timeout", "second": "invalid_response"})
    ),
    "cap-calibration": Case(said=Said(caps=("calibration",))),
    "cap-repeat": Case(said=Said(caps=("repeat",))),
    "cap-check": Case(said=Said(caps=("check",))),
    # What the deployment runs and approved.
    "variant-other": Case(partial(stops_agent, requires=["rules"])),
    "variant-required": Case(partial(stops_agent, requires=["rules", "agent"])),
    "risk-1": Case(partial(stops_agent, risk=1)),
    "risk-2": Case(partial(stops_agent, risk=2)),
    "risk-2-approved": Case(partial(stops_agent, risk=2), engine={"governance": _governed()}),
    "risk-2-refused": Case(
        partial(stops_agent, risk=2), engine={"governance": _governed(allow_auto=False)}
    ),
    "risk-3": Case(partial(stops_agent, risk=3)),
    "risk-3-approved": Case(
        partial(stops_agent, risk=3), engine={"governance_source": lambda _: _governed()}
    ),
    "risk-4-approved": Case(partial(stops_agent, risk=4), engine={"governance": _governed()}),
    # What was known of the input and of the answers.
    "site-code": Case(given={"translated": (SET,)}),
    "not-offered": Case(given={"not_offered": (LIST,)}),
    "canned": Case(said=Said(canned=CANNED), engine={"canned_cap": True}),
    "canned-uncapped": Case(said=Said(canned=CANNED)),
    # Why automation is stopped, by cause.
    "hold-operator": Case(engine=HELD),
    "hold-unavailable": Case(engine={"hold_source": _busy}),
    "over-quota": Case(over_quota=True),
    "origin-unapproved": Case(
        pulled_agent, Said(actions=EVERY_EFFECT[:3]), engine={"origin_cap": True}
    ),
    "origin-unapproved-words": Case(
        pulled_agent, Said(actions=(_use("draft_words", PRIVATE),)), engine={"origin_cap": True}
    ),
    "origin-unavailable": Case(pulled_agent, engine={"origin_cap": True, "origin_approval": _busy}),
    "origin-withdrawn": Case(
        partial(pulled_agent, origin_record={"yank": {"severity": "high"}}), engine=APPROVED
    ),
    "origin-untrusted": Case(
        partial(pulled_agent, registry_withdrawn=lambda *_: False), engine=APPROVED
    ),
    "origin-unknown": Case(
        pulled_agent, engine={**APPROVED, "recall_source": lambda _: "synthetic recall"}
    ),
    # A rule's BLOCK: it stands, or a person decides instead.
    "block-stands": Case(said=replace(BLOCKS, actions=EVERY_EFFECT, caps=("calibration",))),
    "block-site-code": Case(said=BLOCKS, given={"translated": (SET,)}),
    "block-not-offered": Case(said=BLOCKS, given={"not_offered": (LIST,)}),
    "block-canned": Case(said=replace(BLOCKS, canned=CANNED), engine={"canned_cap": True}),
    "block-unapproved": Case(pulled_agent, BLOCKS, engine={"origin_cap": True}),
    # The actions it proposes, each the only stop, and those that stop nothing.
    "action-undeclared": Case(said=Said(actions=(_use(PRIVATE, PRIVATE),))),
    "action-invalid": Case(said=Said(actions=(_use("write", PRIVATE),))),
    "action-composite": Case(said=Said(actions=(_use("write", refused="composite_member"),))),
    "action-disabled": Case(
        said=Said(
            actions=(Proposed("send_acknowledgement", {"template": "received"}, slot="reader"),)
        )
    ),
    "action-disabled-draft": Case(said=Said(actions=(_use("draft_held"),))),
    "action-order": Case(said=Said(actions=(_use("order"),))),
    "action-free-text": Case(said=Said(actions=(_use("write_words", PRIVATE),))),
    "action-disputed": Case(said=Said(actions=(_use("write", disputed=True),))),
    "actions-released": Case(said=Said(actions=(*EVERY_EFFECT[:4], _use("draft_words", PRIVATE)))),
    "actions-held": Case(said=replace(WAITS, actions=EVERY_EFFECT)),
    # The decisions it follows: each state and version, and more of each than a reason names.
    "other-version": Case(OTHER),
    "after-settled": Case(after=("auto-at-threshold",)),
    "after-blocked": Case(after=("block-stands",)),
    "after-other": Case(after=("other-version",)),
    "block-after-blocked": Case(said=BLOCKS, after=("block-stands",)),
    MANY[0]: Case(OTHER, WAITS),
    **{name: Case(OTHER, WAITS, after=(before,)) for before, name in pairwise(MANY)},
    "after-many-waiting": Case(after=MANY[-1:]),
    **{name: Case(said=BLOCKS, after=(before,)) for before, name in pairwise(BLOCKED)},
    "after-many-blocked": Case(after=BLOCKED[-1:]),
    "shadow-automates": Case(given={"shadow": True}),
    "shadow-after-automates": Case(given={"shadow": True}, after=("shadow-automates",)),
    "shadow-on-hold": Case(engine=HELD, given={"shadow": True}),
    # Several at once: their order, and that only the first lowers anything.
    "pre-policy-noted": Case(
        given={
            "rejected": ("synthetic refusal",),
            "unreadable": (("record", "not_fetched"),),
            "not_offered": (LIST,),
        },
        after=("block-stands",),
    ),
    "pre-policy-unread-noted": Case(
        given={"unreadable": (("record", "not_fetched"),), "not_offered": (LIST,)},
        after=("block-stands",),
    ),
    "every-stop": Case(
        said=Said(caps=EVERY_CAP, canned=CANNED, actions=(_use("order"), _use("write_words"))),
        engine={"canned_cap": True, **HELD},
        given={"translated": (SET,), "not_offered": (LIST,), "shadow": True},
        after=("shadow-automates",),
        over_quota=True,
    ),
}
FIXTURE_CASES = tuple(CASES)
# What the trial's service answers (`trial_agent`), in place of the default.
TRIAL_SAID = {
    "filled": Said(request={"a": 0.1, "b": 0.2, "c": 0.3, "d": 0.4}),
    "below": Said(request={"a": 0.1, "b": 0.2, "c": 0.3, "d": 0.4}, score=math.nextafter(2.0, 0.0)),
    "stacked": Said(
        request={"b": 1.0},
        actions=(
            QUEUE,
            Proposed("send_acknowledgement", {"template": "received"}, slot="reader"),
        ),
    ),
    "shadow": Said(request={"a": 1.0}),
}


class _Reader(Provider):
    """Stands in for the agent's service only: `Decision` checks and judges what it returns."""

    type = "agent"
    proposes = True

    def answer(self, inputs: Mapping[str, Any]) -> ProviderOutput:
        name = inputs["message"]["body"].removeprefix(PRIVATE)
        said = TRIAL_SAID[name] if name in TRIAL_SAID else CASES[name].said
        if said.down:
            raise ProviderError("provider_unavailable", PRIVATE + "error")
        answers = {}
        if said.request is not None:
            answer = self.make_answer("request", dict(said.request), (PRIVATE + "evidence",))
            answers["request"] = replace(answer, value=said.score)
        if said.second is not None and "second" in self.questions:
            answers["second"] = self.make_answer("second", {said.second: 1.0})
        return ProviderOutput(
            answers,
            failures=dict(said.failures),
            canned=said.canned,
            actions=said.actions,
            outputs={"acknowledgement": PRIVATE + "text"},
            signals=Signals(caps=tuple(Cap(kind, f"synthetic {kind} cap") for kind in said.caps)),
        )


def _given(case: str) -> dict[str, Any]:
    return {"message": {"body": PRIVATE + case}}


def _decided(store: AuditStore) -> Iterator[tuple[str, str, str]]:
    """Decide every case, each recorded in `store`: its file, its case and its decision's id."""
    agent = _demo()
    engine = Decision(agent, store=store, origin_cap=False)
    for row in load_dataset(agent.path("data/test.jsonl"), name="test").records:
        yield DEMO, str(row["id"]), engine.decide(row["input"]).id
    with patch.dict(PROVIDER_TYPES, agent=_Reader):
        trial = Decision(trial_agent(), store=store)
        for case in TRIAL:
            made = trial.decide(_given(case), shadow=case in ("stacked", "shadow"))
            yield "seed", case, made.id
        ids_of: dict[str, str] = {}
        for name, each in CASES.items():
            settings = {"origin_cap": False, **each.engine}
            if each.over_quota:
                settings["budget"] = CallBudget(store, {}, org_limits={"decisions": 0})
            decision = Decision(each.agent(), store=None if each.apart else store, **settings)
            after = [ids_of[parent] for parent in each.after]
            result = decision.decide(_given(name), after=after, **each.given)
            if each.apart:
                store.record(result, _given(name))
            ids_of[name] = result.id
            yield FIXTURES, name, result.id


def written(path: Path) -> tuple[list[Written], dict[str, Any]]:
    """Every case decided into a new store at `path` and read back from its rows, and what the
    store's own check of its chain and scan of its records counted."""
    with ExitStack() as held:
        held.enter_context(
            clock.override(utc=lambda: MOMENT, monotonic=lambda: 0.0, chain_uses_clock=True)
        )
        held.enter_context(ids.seeded(600))
        store = held.enter_context(AuditStore(str(path), phi=PHI))
        made = list(_decided(store))
        with store._db.snapshot() as db:
            rows = {
                str(row["id"]): row
                for row in db.all(
                    "SELECT d.id, d.record, e.payload FROM decisions d JOIN audit_events e "
                    "ON e.decision_id = d.id WHERE e.event = 'decision.created'"
                )
            }
        found = []
        for file, case, decision_id in made:
            record = str(rows[decision_id]["record"])
            chained = str(json.loads(rows[decision_id]["payload"])["record_sha256"])
            if hashlib.sha256(record.encode()).hexdigest() != chained:
                raise SystemExit(f"{file} {case}: not the record its event chained")
            found.append(Written(file, case, record, chained))
        scan = store.replay_scan(org=None, all_orgs=True, emit=lambda _: None)
        return found, {
            "verified": store.verify()["ok"],
            "decisions": len(rows),
            "scan": scan["counts"],
        }


def main() -> int:
    installed = Path(sys.modules["mendari"].__file__ or "").resolve()
    if sys.prefix == sys.base_prefix or not installed.is_relative_to(Path(sys.prefix).resolve()):
        print("the corpus is written by an installed wheel, not a source tree", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="mendari-corpus-") as scratch:
        found, store = written(Path(scratch) / "corpus.db")
    head = {
        "engine": __version__,
        "python": [sys.implementation.name, *sys.version_info[:2]],
        "profile": replay_arithmetic.native_profile(),
        "seed": os.environ.get("PYTHONHASHSEED", ""),
        "store": store,
    }
    print(json.dumps(head))
    for each in found:
        print(json.dumps(vars(each)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
