# SPDX-License-Identifier: Apache-2.0
"""An independent model of what the store should hold for one synthetic agent (ADR-0031).

Pure Python, and nothing of the product imported: the rules below are written a second time,
from the specification (holds only lower automation; the action gate of spec section 13.7; a
review's by-name rules, ADR-0027; a workflow run's cap, ADR-0030), so that a fault in the
product is a disagreement here. The state machine (`tests/sim/review_machine.py`) drives the
real `Decision` and `AuditStore` beside a `Model`, step by step, and wave E2's simulator uses
the same model as its oracle.

**The agent.** `tests/test_held_texts.py` `writing`, with at most two texts and two proposed
actions a message (`AGENT`). Four messages, each a kind of decision:

- `refill`: automated, with a draft and a contact released with it;
- `letter`: its answer would be automated, but it proposes a contact whose arguments hold free
  text, so it goes to a person, with two held texts and two held actions;
- `vague`: an abstention, with one held text and no recommendation;
- `rude`: blocked by its rule, its two proposals blocked with it, its text not kept.

**What the model holds.** Holds (each with its scope), and decisions: outcome, review, what a
shadow decision was held from, its workflow run and what it follows, its texts and actions as
they stand, the reviewer's label and whether it overrode the recommendation, the observed
outcome, and each rating. Every method either changes the model and says what the store must
now hold, or returns a `Refused` and changes nothing.

`check_hold_order` reads a chain's events instead: no automated decision, and no action with an
effect released without a person, after a hold that covers it and before that hold is lifted.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

ORG = "default"  # the organization a decision made outside any tenancy is recorded for
AGENT = "mendari-test/actions-mini"
LABELS = ("refill", "appointment", "other")  # the primary question's labels
EFFECTS_WITH_A_GATE = ("write", "contact", "order")  # released only by an AUTO decision or a person

# The agent's declared actions: effect, whether its arguments can hold free text (a string that
# is not enumerated, or no schema at all), and whether the manifest lets it be automated.
DECLARED: dict[str, tuple[str, bool, bool]] = {
    "look_up_medications": ("read", True, True),
    "draft_reply": ("draft", True, True),
    "send_reply": ("contact", True, True),
    "queue_refill": ("write", True, False),
    "file_note": ("write", True, True),
    "renew_prescription": ("order", True, True),
    "send_template": ("contact", False, True),
    "assign_queue": ("write", False, True),
}
# What a caller may ask for with arguments its schema refuses: the name, and such arguments.
INVALID = {"send_template": {"template": "not-a-template"}}


@dataclass(frozen=True)
class Kind:
    """One message of the fixture: what the agent answers, writes and proposes for it."""

    answer: str  # AUTO, ABSTAIN or BLOCK, before any cap
    recommendation: str | None
    texts: tuple[str, ...]  # written, and kept only where a person will read them
    proposals: tuple[tuple[str, Mapping[str, Any]], ...]


KINDS: dict[str, Kind] = {
    "refill": Kind(
        "AUTO",
        "refill",
        (),
        (
            ("draft_reply", {"message": "Your refill request is with the pharmacy."}),
            ("send_template", {"template": "received"}),
        ),
    ),
    "letter": Kind(
        "AUTO",
        "refill",
        ("chart_note", "reply_draft"),
        (
            ("assign_queue", {"queue": "refill"}),
            ("send_reply", {"message": "ZQARGUMENTMARK Received."}),
        ),
    ),
    "vague": Kind("ABSTAIN", None, ("reply_draft",), ()),
    "rude": Kind(
        "BLOCK",
        "other",
        (),
        (("look_up_medications", {}), ("draft_reply", {"message": "We read your message."})),
    ),
}


@dataclass(frozen=True)
class Refused:
    """A step the store must refuse, and how: `conflict` (a workflow run that cannot be
    joined), `review` (a review, a verdict or an outcome that cannot be taken)."""

    how: str
    why: str


@dataclass(frozen=True)
class Hold:
    """A hold's scope: each of the three is one value, or None for every one."""

    org: str | None
    agent_id: str | None
    agent_digest: str | None

    def covers(self, org: str, agent_id: str, digest: str) -> bool:
        return (
            self.org in (None, org)
            and self.agent_id in (None, agent_id)
            and self.agent_digest in (None, digest)
        )


@dataclass
class Action:
    """One action of a decision as it stands: proposed with the answer or asked for afterwards
    (`source`), and what may be done with it (`disposition`, `reason`)."""

    name: str | None  # None: no declared action (undeclared, or asked by another version)
    arguments: str  # canonical JSON: what tells two asks apart
    effect: str | None
    free_text: bool
    source: str
    disposition: str
    reason: str

    def shown(self) -> tuple[str | None, str | None, str, str, str]:
        return self.name, self.effect, self.disposition, self.reason, self.source


@dataclass
class Expected:
    """One decision as the store must hold it."""

    kind: str
    digest: str
    shadow: bool
    outcome: str
    status: str  # not_required, pending or resolved
    recommendation: str | None
    held_from: str | None
    after: tuple[str, ...]
    run: str | None  # the workflow run's id (its first decision's), None for a decision alone
    texts: dict[str, str]
    actions: list[Action]
    final: str | None = None
    override: bool | None = None
    observed: str | None = None
    ratings: list[str] = field(default_factory=list)

    @property
    def refused_before(self) -> bool:
        """Whether an action of this decision was refused for what it is: from then on nothing
        more is released on the decision's own word."""
        refusals = ("undeclared", "invalid_arguments", "agent_changed")
        return any(action.reason in refusals for action in self.actions)

    def held(self) -> list[int]:
        """The positions of the actions that wait for the reviewer."""
        return [n for n, action in enumerate(self.actions) if action.disposition == "held"]


def canonical(arguments: Mapping[str, Any]) -> str:
    return json.dumps(arguments, sort_keys=True, separators=(",", ":"))


def gate(name: str) -> str:
    """What a declared action needs before it is released: any decision that is not blocked
    (`decision`), an automated decision or else its reviewer (`auto`), or a person (`person`)."""
    effect, free_text, allow_auto = DECLARED[name]
    if effect in ("read", "draft"):
        return "decision"
    if effect == "order" or free_text or not allow_auto:
        return "person"
    return "auto"


def stands(
    name: str, decision: Expected, *, automating: bool, refused_before: bool
) -> tuple[str, str]:
    """What may be done with a declared, well-formed action for a decision as it stands (spec
    section 13.7), and why."""
    needs = gate(name)
    if decision.outcome == "BLOCK":
        return "blocked", "decision_blocked"
    if needs == "decision":
        return "released", "with_decision"
    if decision.recommendation is None:
        return "blocked", "no_recommendation"  # nothing for a reviewer to confirm
    if decision.status == "pending":
        return "held", "awaiting_review"
    if decision.status == "resolved":
        return "blocked", "review_closed"  # the reviewer never saw it
    if needs == "auto":  # an automated decision, with nobody to wait for
        if refused_before:
            return "blocked", "earlier_refusal"
        if not automating:
            return "blocked", "not_automated"
        return "released", "automated"
    return "blocked", "no_reviewer"


class Model:
    """Holds and decisions as the store must hold them, for one organization and one agent in
    several versions (`digest`)."""

    def __init__(self) -> None:
        self.holds: dict[str, Hold] = {}
        self.decisions: dict[str, Expected] = {}

    # -- holds ------------------------------------------------------------------------------

    def hold(self, hold_id: str, scope: Hold) -> None:
        self.holds[hold_id] = scope

    def lift(self, hold_id: str) -> None:
        del self.holds[hold_id]

    def stopped(self, digest: str) -> bool:
        """Whether a hold in force covers this version of the agent."""
        return any(hold.covers(ORG, AGENT, digest) for hold in self.holds.values())

    # -- decisions --------------------------------------------------------------------------

    def run_of(self, decision_id: str) -> str:
        return self.decisions[decision_id].run or decision_id

    def upstream(self, after: Sequence[str]) -> list[str]:
        """Every earlier decision of the run that `after` leads back to."""
        seen: list[str] = []
        stack = list(after)
        while stack:
            current = stack.pop()
            if current not in seen:
                seen.append(current)
                stack.extend(self.decisions[current].after)
        return seen

    def caps(self, after: Sequence[str], digest: str, *, shadow: bool) -> bool:
        """Whether anything the step follows through `after` (the transitive closure, not every
        earlier decision of the run) stops it from being automated: it waits for a person, it was
        blocked, or another version of the agent made it."""
        for earlier in map(self.decisions.__getitem__, self.upstream(after)):
            settled = (
                (earlier.outcome == "AUTO" and earlier.status == "not_required")
                or (earlier.outcome in ("HUMAN_REVIEW", "ABSTAIN") and earlier.status == "resolved")
                # A shadow decision that would have been automated waits for nobody's verdict.
                or (shadow and earlier.status == "pending" and earlier.held_from == "AUTO")
            )
            if earlier.outcome == "BLOCK" or not settled or earlier.digest != digest:
                return True
        return False

    def decide(
        self, kind: str, digest: str, *, shadow: bool = False, after: Sequence[str] = ()
    ) -> Expected | Refused:
        """What a decision of this message must be, or why it cannot join `after`. The caller
        files it under the id the store gave it (`made`)."""
        after = tuple(dict.fromkeys(after))
        if len({self.run_of(parent) for parent in after}) > 1:
            return Refused("conflict", "after names decisions of two workflow runs")
        if any(self.decisions[parent].shadow != shadow for parent in after):
            return Refused("conflict", "a live decision and a shadow one never share a run")
        sheet = KINDS[kind]
        outcome = sheet.answer
        if outcome == "AUTO" and (
            self.stopped(digest)  # a hold in force
            or any(gate(name) == "person" for name, _ in sheet.proposals)  # a person's action
            or (bool(after) and self.caps(after, digest, shadow=shadow))  # its workflow run
        ):
            outcome = "HUMAN_REVIEW"
        held_from = outcome if shadow else None
        if shadow and outcome == "AUTO":
            outcome = "HUMAN_REVIEW"
        waits = outcome in ("HUMAN_REVIEW", "ABSTAIN")
        decision = Expected(
            kind=kind,
            digest=digest,
            shadow=shadow,
            outcome=outcome,
            status="pending" if waits else "not_required",
            recommendation=sheet.recommendation,
            held_from=held_from,
            after=after,
            run=self.run_of(after[0]) if after else None,
            texts=dict.fromkeys(sheet.texts, "held") if waits else {},
            actions=[],
        )
        for name, arguments in sheet.proposals:
            found = stands(name, decision, automating=True, refused_before=False)
            effect, free_text, _ = DECLARED[name]
            decision.actions.append(
                Action(name, canonical(arguments), effect, free_text, "answer", *found)
            )
        return decision

    def made(self, decision_id: str, decision: Expected) -> None:
        self.decisions[decision_id] = decision

    # -- reviews ----------------------------------------------------------------------------

    def review(
        self,
        decision_id: str,
        label: str,
        *,
        texts: Mapping[str, str] | None = None,
        release: Iterable[int] = (),
        deny: Iterable[int] = (),
    ) -> Refused | None:
        """A reviewer's label for a decision that awaits one, with a verdict (`release` or
        `withhold`) on each held text, and the held actions it names to release or to deny (by
        position). Refused, and nothing changed: a decision that awaits no review, verdicts
        that are not exactly the held texts', an action named that is not held, or named twice."""
        decision = self.decisions[decision_id]
        named, denied = set(release), set(deny)
        if decision.status != "pending":
            return Refused("review", "the decision is not awaiting review")
        given = dict(texts or {})
        if set(given) != set(decision.texts) or set(given.values()) - {"release", "withhold"}:
            return Refused("review", "texts gives each held text a verdict and names no other")
        held = set(decision.held())
        if (named | denied) - held:
            return Refused("review", "an action is named that the decision does not hold")
        if named & denied:
            return Refused("review", "an action is named to release and to deny")
        # Overriding is disagreeing with a recommendation; an abstention made none.
        override = None if decision.recommendation is None else decision.recommendation != label
        decision.status, decision.final, decision.override = "resolved", label, override
        for name, verdict in given.items():
            decision.texts[name] = "released" if verdict == "release" else "withheld"
        withheld = "withheld" in decision.texts.values()
        for position in sorted(held):
            action = decision.actions[position]
            # Released only when the review names it: arguments that can hold free text, an
            # action asked for after the decision (the reviewer may never have seen it), and
            # every held action once a text is withheld.
            by_name = withheld or action.free_text or action.source == "request"
            if override is not False:
                action.disposition, action.reason = "denied", "overridden"
            elif position in denied:
                action.disposition, action.reason = "denied", "reviewer_denied"
            elif by_name and position not in named:
                action.disposition, action.reason = "denied", "not_named"
            else:
                action.disposition, action.reason = "released", "confirmed"
        return None

    # -- actions asked for after the decision ------------------------------------------------

    def ask(
        self, decision_id: str, name: str, arguments: Mapping[str, Any], digest: str
    ) -> tuple[Action, bool]:
        """A caller asks whether an action may be run for a recorded decision: the action as it
        stands, and whether it was already on the decision (the same name and arguments: then
        nothing new is recorded). `digest` is the version of the agent that is asked."""
        decision = self.decisions[decision_id]
        key = canonical(arguments)
        if decision.digest != digest:
            asked = Action(None, key, None, False, "request", "blocked", "agent_changed")
        elif name not in DECLARED:
            asked = Action(None, key, None, False, "request", "blocked", "undeclared")
        else:
            effect, free_text, _ = DECLARED[name]
            if INVALID.get(name) == dict(arguments):
                found = ("blocked", "invalid_arguments")
            else:
                found = stands(
                    name,
                    decision,
                    automating=not self.stopped(digest),
                    refused_before=decision.refused_before,
                )
            asked = Action(name, key, effect, free_text, "request", *found)
        for action in decision.actions:
            same = action.name == asked.name and action.arguments == key
            # An action with no declared name is the same only if it was refused for the same.
            if same and (asked.name is not None or action.reason == asked.reason):
                return action, True
        decision.actions.append(asked)
        return asked, False

    # -- what happened afterwards -----------------------------------------------------------

    def outcome(self, decision_id: str, label: str) -> Refused | None:
        decision = self.decisions[decision_id]
        if decision.status == "pending":
            return Refused("review", "a decision that awaits review is resolved first")
        decision.observed = label
        return None

    def feedback(self, decision_id: str, rating: str) -> None:
        self.decisions[decision_id].ratings.append(rating)


def check_hold_order(
    events: Sequence[Mapping[str, Any]], decisions_by_id: Mapping[str, Mapping[str, Any]]
) -> None:
    """No decision is automated, and no action with an effect is released without a person,
    after a hold that covers it and before that hold is lifted: `AssertionError` with the event
    that breaks it. `events` are a chain's, in order (`event`, `decision_id`, `payload`), and
    `decisions_by_id` each decision's `outcome`, `org`, `agent_id` and `agent_digest` (a chained
    `decision.created` holds none of them).

    An action released by a review (`action.resolved`) is a person's and is not read. One
    released with any decision that is not blocked (a `read`, a `draft`) changes nothing by
    itself, and a hold does not stop it."""
    active: dict[str, Mapping[str, Any]] = {}
    for event in events:
        payload, kind = event["payload"], event["event"]
        if kind == "automation.held":
            active[payload["id"]] = payload
        elif kind == "automation.lifted":
            del active[payload["id"]]
        elif kind in ("decision.created", "action.proposed"):
            row = decisions_by_id[event["decision_id"]]
            if kind == "decision.created":
                automated = row["outcome"] == "AUTO"
            else:
                released = payload["disposition"] == "released"
                automated = released and payload["effect"] in EFFECTS_WITH_A_GATE
            covering = [
                hold
                for hold in active.values()
                if all(hold[k] in (None, row[k]) for k in ("org", "agent_id", "agent_digest"))
            ]
            assert not (automated and covering), event
