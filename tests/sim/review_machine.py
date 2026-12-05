# SPDX-License-Identifier: Apache-2.0
"""Exercise real stores and decisions against a small independent policy model."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from typing import Literal

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from mendari import AuditStore, Decision
from tests.conftest import message
from tests.sim.reference_model import ExpectedDecision, check_hold_order
from tests.test_action_audit import REFILL, chained
from tests.test_held_texts import LETTER, writing


def run_review_machine(tmp_path: Path, database: Callable[[], AbstractContextManager[str]]) -> None:
    folder = writing(tmp_path)
    canned = folder / "fixtures/mock_agent.json"
    cases = json.loads(canned.read_text())
    for case in cases["cases"]:
        # Two held texts and two proposed actions stay inside the store's statement budget.
        if case["match"] == "letter":
            case["response"]["actions"] = case["response"]["actions"][1:]
        elif "refill" in case["match"]:
            case["response"]["actions"] = []
    canned.write_text(json.dumps(cases))

    class ReviewMachine(RuleBasedStateMachine):
        def __init__(self) -> None:
            super().__init__()
            self.stack = ExitStack()
            self.store = self.stack.enter_context(AuditStore(self.stack.enter_context(database())))
            self.agent = Decision.from_path(
                folder,
                store=self.store,
                hold_source=lambda a: (
                    "a drill" if self.store.hold_for(a.id, a.digest, "default") else None
                ),
            )
            self.hold: str | None = None
            self.roots: set[str] = set()
            self.rows: dict[str, ExpectedDecision] = {}

        def teardown(self) -> None:
            self.stack.close()

        @rule()
        def toggle_hold(self) -> None:
            if self.hold:
                assert self.store.lift_hold(self.hold, lifted_by="test", org=None)
                self.hold = None
            else:
                self.hold = self.store.hold_automation(
                    org=None,
                    agent_id=None,
                    agent_digest=None,
                    reason="synthetic drill",
                    set_by="test",
                )["id"]

        @rule(letter=st.booleans(), shadow=st.booleans(), linked=st.booleans())
        def decide(self, letter: bool, shadow: bool, linked: bool) -> None:
            # Link to a root decision. A settled live root permits a new automated step.
            parents = (
                [i for i, r in self.rows.items() if r.shadow == shadow and i in self.roots]
                if linked
                else []
            )
            parent = parents[-1:]
            upstream = self.rows[parent[0]] if parent else None
            waits = bool(upstream and upstream.status == "pending" and upstream.held_from != "AUTO")
            expected = ExpectedDecision.create(
                letter=letter, held=bool(self.hold), shadow=shadow, waits=waits
            )
            result = self.agent.decide(
                message(LETTER if letter else REFILL), shadow=shadow, after=parent
            )
            assert result.outcome.value == expected.outcome
            if parent:
                assert result.workflow_run is not None and result.workflow_run.after == tuple(
                    parent
                )
            else:
                self.roots.add(result.id)
            self.rows[result.id] = expected

        @precondition(lambda self: any(r.status == "pending" for r in self.rows.values()))
        @rule(confirm=st.booleans(), release=st.booleans())
        def review(self, confirm: bool, release: bool) -> None:
            ident, row = next((i, r) for i, r in self.rows.items() if r.status == "pending")
            item = self.store.get(ident)
            assert item is not None
            held = [a["id"] for a in item.get("actions", []) if a["disposition"] == "held"]
            row.review(confirm=confirm, release=release)
            assert row.final is not None
            self.store.resolve_review(
                ident,
                final_label=row.final,
                reviewer="reviewer",
                texts={n: "release" if release else "withhold" for n in row.texts},
                release_actions=held if release else [],
                deny_actions=[] if release else held,
            )

        @precondition(lambda self: bool(self.rows))
        @rule()
        def request_read(self) -> None:
            ident = next(reversed(self.rows))
            expected = self.rows[ident]
            action = self.agent.authorize_action(ident, "look_up_medications", {})
            assert action["repeated"] == ("look_up_medications" in expected.actions)
            expected.actions["look_up_medications"] = "released"

        @precondition(lambda self: bool(self.rows))
        @rule(up=st.booleans())
        def feedback(self, up: bool) -> None:
            ident = next(reversed(self.rows))
            rating: Literal["up", "down"] = "up" if up else "down"
            self.store.record_feedback(ident, rating=rating, reporter="reviewer")
            self.rows[ident].ratings.append(rating)

        @precondition(lambda self: any(r.status != "pending" for r in self.rows.values()))
        @rule()
        def outcome(self) -> None:
            ident, row = next((i, r) for i, r in self.rows.items() if r.status != "pending")
            self.store.record_outcome(
                ident, final_label="refill", source="fixture", recorded_by="test"
            )
            row.observed = "refill"

        @invariant()
        def agrees(self) -> None:
            assert self.store.verify()["ok"] is True
            metadata = {}
            for ident, row in self.rows.items():
                item = self.store.get(ident)
                assert item is not None
                metadata[ident] = item
                assert item["review_status"] == row.status
                assert item["outcome"] == row.outcome
                assert item["held_from"] == row.held_from
                assert item["final_label"] == row.final
                assert item["observed_label"] == row.observed
                assert {a["name"]: a["disposition"] for a in item.get("actions", [])} == row.actions
                assert {t["name"]: t["state"] for t in item.get("outputs", [])} == row.texts
                assert [
                    e["payload"]["rating"]
                    for e in item["events"]
                    if e["event"] == "feedback.recorded"
                ] == row.ratings
            check_hold_order(chained(self.store), metadata)

    run_state_machine_as_test(
        ReviewMachine,
        settings=settings(
            max_examples=12,
            stateful_step_count=12,
            deadline=None,
            database=None,
            derandomize=True,
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )
