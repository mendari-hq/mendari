# SPDX-License-Identifier: Apache-2.0
"""An independent model of the synthetic agent's policy, review queue and holds."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ExpectedDecision:
    outcome: str
    status: str
    shadow: bool
    held_from: str | None
    actions: dict[str, str]
    texts: dict[str, str]
    final: str | None = None
    observed: str | None = None
    ratings: list[str] = field(default_factory=list)

    @classmethod
    def create(cls, *, letter: bool, held: bool, shadow: bool, waits: bool) -> ExpectedDecision:
        before_shadow = "HUMAN_REVIEW" if letter or held or waits else "AUTO"
        pending = shadow or before_shadow != "AUTO"
        outcome = "HUMAN_REVIEW" if pending else "AUTO"
        if letter:
            actions = {"assign_queue": "held", "send_reply": "held"}
            texts = {"chart_note": "held", "reply_draft": "held"}
        else:
            actions = {}
            texts = {}
        return cls(
            outcome,
            "pending" if pending else "not_required",
            shadow,
            before_shadow if shadow else None,
            actions,
            texts,
        )

    def review(self, *, confirm: bool, release: bool) -> None:
        self.status = "resolved"
        self.final = "refill" if confirm else "other"
        for name in self.texts:
            self.texts[name] = "released" if release else "withheld"
        for name, state in self.actions.items():
            if state == "held":
                self.actions[name] = "released" if confirm and release else "denied"


def check_hold_order(
    events: list[dict[str, Any]], decisions_by_id: dict[str, dict[str, Any]]
) -> None:
    active: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = event["payload"]
        kind = event["event"]
        if kind == "automation.held":
            active[payload["id"]] = payload
        elif kind == "automation.lifted":
            del active[payload["id"]]
        elif kind in {"decision.created", "action.proposed"}:
            row = decisions_by_id[event["decision_id"]]
            automated = (
                row["outcome"] == "AUTO"
                if kind == "decision.created"
                else payload["disposition"] == "released"
                and payload["effect"] in {"write", "contact", "order"}
            )
            if automated:
                assert not any(
                    all(h[k] is None or h[k] == row[k] for k in ("org", "agent_id", "agent_digest"))
                    for h in active.values()
                ), event
