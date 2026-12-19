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
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mendari import Agent, AuditStore, Decision, __version__, load_agent
from mendari.core import clock, ids, replay_arithmetic
from mendari.core.actions import Proposed
from mendari.core.phi import PhiPolicy
from mendari.core.reference import bundled_dir
from mendari.core.spec import AgentManifest
from mendari.errors import ProviderError
from mendari.evals.harness import load_dataset
from mendari.providers import PROVIDER_TYPES, Provider, ProviderOutput
from mendari.providers.signals import Cap, Signals

DEMO, FIXTURES = "demo", "fixtures"
TRIAL = ("filled", "below", "stacked", "shadow")
# The fixtures, in the order they are decided: each is a case of `fixtures.jsonl`. No mass in them
# has more than one term, so no hash seed changes their bytes.
FIXTURE_CASES = (
    "ordinal-zero",
    "pre-policy-refused",
    "pre-policy-unreadable",
    "provider-failed",
    "provider-capped",
    "on-hold",
    "after-held",
    "omitted-bounds",
    "omitted-no-basis",
)
# Every input, evidence, written text and provider's words of the cases here holds this word,
# so that the corpus's check finds any of them that a record kept.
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


def _as_fixture(name: str, digit: str, change: Mapping[str, Any]) -> Agent:
    """The demo's action schemas and output under a synthetic agent of its own id and digest."""
    demo = _demo()
    raw = demo.manifest.model_dump()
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


class _Reader(Provider):
    """Stands in for the agent's service only: `Decision` checks and judges what it returns."""

    type = "agent"
    proposes = True

    def answer(self, inputs: Mapping[str, Any]) -> ProviderOutput:
        name = inputs["message"]["body"].removeprefix(PRIVATE)
        if name == "provider-failed":
            raise ProviderError("provider_unavailable", PRIVATE + "error")
        probabilities = {"a": 0.9, "b": 0.1}
        if name in ("filled", "below"):
            probabilities = {"a": 0.1, "b": 0.2, "c": 0.3, "d": 0.4}
        elif name in ("stacked", "shadow"):
            probabilities = {"b" if name == "stacked" else "a": 1.0}
        answer = self.make_answer("request", probabilities, (PRIVATE + "evidence",))
        if name == "below":
            answer = replace(answer, value=math.nextafter(2.0, 0.0))
        actions = [Proposed("assign_queue", {"queue": "refill"}, slot="reader")]
        if name == "stacked":
            actions.append(
                Proposed("send_acknowledgement", {"template": "received"}, slot="reader")
            )
        caps = ("calibration", "repeat", "check") if name == "provider-capped" else ()
        return ProviderOutput(
            {"request": answer},
            actions=tuple(actions),
            outputs={"acknowledgement": PRIVATE + "text"},
            signals=Signals(caps=tuple(Cap(kind, f"synthetic {kind} cap") for kind in caps)),
        )


def _decided(store: AuditStore) -> Iterator[tuple[str, str, str]]:
    """Decide every case, each recorded in `store`: its file, its case and its decision's id."""
    agent = _demo()
    engine = Decision(agent, store=store, origin_cap=False)
    for row in load_dataset(agent.path("data/test.jsonl"), name="test").records:
        yield DEMO, str(row["id"]), engine.decide(row["input"]).id

    def given(case: str) -> dict[str, Any]:
        return {"message": {"body": PRIVATE + case}}

    with patch.dict(PROVIDER_TYPES, agent=_Reader):
        trial = Decision(trial_agent(), store=store)
        zero = Decision(zero_agent(), store=store, origin_cap=False)
        plain = Decision(plain_agent(), store=store, origin_cap=False)
        stopped = Decision(
            plain_agent(), store=store, origin_cap=False, hold_source=lambda _: "synthetic hold"
        )
        wide = Decision(wide_agent(), store=store, origin_cap=False)
        apart = Decision(plain_agent(), origin_cap=False)
    for case in TRIAL:
        made = trial.decide(given(case), shadow=case in ("stacked", "shadow"))
        yield "seed", case, made.id
    first = zero.decide(given("ordinal-zero"))
    direct = given("omitted-no-basis")
    results = {
        "ordinal-zero": first,
        "pre-policy-refused": plain.decide(
            given("pre-policy-refused"), rejected=("synthetic refusal",), shadow=True
        ),
        "pre-policy-unreadable": plain.decide(
            given("pre-policy-unreadable"), unreadable=(("record", "not_fetched"),), shadow=True
        ),
        "provider-failed": plain.decide(given("provider-failed")),
        "provider-capped": plain.decide(given("provider-capped")),
        "on-hold": stopped.decide(given("on-hold")),
        "after-held": zero.decide(given("after-held"), after=[first.id]),
        "omitted-bounds": wide.decide(given("omitted-bounds")),
        "omitted-no-basis": apart.decide(direct),
    }
    # A tool that calls the store itself, with no decision's basis to keep.
    store.record(results["omitted-no-basis"], direct)
    assert tuple(results) == FIXTURE_CASES
    for case, result in results.items():
        yield FIXTURES, case, result.id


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
