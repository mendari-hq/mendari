# SPDX-License-Identifier: Apache-2.0
"""Drive real decisions, reviews, actions and holds beside the reference model (ADR-0031).

What a deployment does with one agent, on a real `AuditStore`: holds of every scope are set and
lifted, messages of each kind are decided (live or shadow, by one of two versions of the agent,
alone or after earlier decisions), reviews confirm or override with an answer of their own for
each text and each held action, callers ask for actions after the decision in whatever state it
is, outcomes and ratings are recorded. After every step the decisions the step touched are read
back and must be what `tests/sim/reference_model.py` says; at the end of a sequence every
decision is, the chain verifies, and no stop was passed (`check_stop_order`).

What must be refused is tried too, and must change nothing: a review of a decision that awaits
none (reviewed already, automated, blocked), a review whose verdicts or named actions are not
the decision's, a decision that would join two workflow runs or mix a live run with a shadow
one, an outcome for a decision still awaiting its review.

**Two parts, on the same steps** (`Steps`):

1. `walk`: a fixed sequence that meets every case `REQUIRED` names, once each at least: each
   kind of review (confirming, overriding, an abstention's; texts released, withheld, one of
   each; actions named, left out, denied), each reason a review releases an action only by name,
   each refusal, each scope of hold, a later step capped only through what its parent follows,
   and an action asked for in each state of a decision. A walk that met less fails, so a case
   cannot be dropped from it unseen.
2. A Hypothesis state machine draws random sequences of the same steps, steered so that each
   state of a decision comes up as often as the others. CI runs the same sequences every time
   (derandomized); `MENDARI_FUZZ_EXAMPLES=<n>` runs `n` sequences from fresh seeds, for a sweep.

**Its cost on Postgres.** A step costs about ten times what it costs on SQLite in memory. The
walk runs whole on both; the random part draws 300 sequences on SQLite and the first 30 of
them on Postgres: the rules of a review or a gate are the model's and are held on SQLite, and
the walk asks the database for every kind of step. One store serves a whole run on a database,
on a schema of its own (a schema for each sequence costs more than the sequence): a sequence
reads the chain from where it began and lifts its holds when it ends, and the whole chain is
verified once, at the end. A message carries at most two texts and two proposed actions, which
keeps `_Decisions.record` and `_Review.resolve_review` inside the statements the lock ratchet
allows them (`tests/baselines/lock_ratchet.json`).
"""

from __future__ import annotations

import json
import os
import shutil
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from mendari import AuditStore, Decision, load_agent
from mendari.core.audit._order import check_stop_order
from mendari.errors import NoteError, ReviewError, WorkflowRunConflict
from tests.conftest import message
from tests.sim.reference_model import (
    AGENT,
    INVALID,
    KINDS,
    LABELS,
    ORG,
    Expected,
    Hold,
    Model,
    Refused,
)
from tests.test_action_audit import REFILL
from tests.test_held_texts import LETTER, RUDE, VAGUE, writing

MESSAGES = {"refill": REFILL, "letter": LETTER, "vague": VAGUE, "rude": RUDE}
Entry = tuple[str, Mapping[str, Any]]
# What a caller asks for after a decision: each gate, a proposal of each kind asked again (the
# same name and arguments), arguments the schema refuses, and a name the manifest never declared.
TEMPLATE: Entry = ("send_template", {"template": "refill_queued"})  # a contact, automatable
QUEUE: Entry = ("assign_queue", {"queue": "front_desk"})  # a write, automatable
READ: Entry = ("look_up_medications", {})  # any decision that is not blocked
REPLY: Entry = ("send_reply", {"message": "A synthetic reply."})  # free text: a person's
ORDER: Entry = ("renew_prescription", {})  # an order: a person's
PROPOSED_BY_REFILL: Entry = ("send_template", {"template": "received"})
PROPOSED_BY_LETTER: Entry = ("assign_queue", {"queue": "refill"})
MALFORMED: Entry = ("send_template", INVALID["send_template"])
UNDECLARED: Entry = ("delete_the_chart", {})
# The two an automated decision releases come up twice as often: they are what a gate is for.
MENU: tuple[Entry, ...] = (TEMPLATE, QUEUE, READ, REPLY, ORDER, PROPOSED_BY_REFILL)
MENU += (PROPOSED_BY_LETTER, MALFORMED, UNDECLARED, TEMPLATE, QUEUE)
# A hold's scope, by name: four that cover nothing of the first version of the agent in this
# organization, and four that cover it.
SCOPES: tuple[str, ...] = ("another agent", "that version", "elsewhere", "no version")
SCOPES += ("everyone", "organization", "agent", "this version")
TEXTS = ("release", "withhold", "mixed")
NAMING = ("all", "none", "some", "deny")
FAULTS = ("no verdicts", "a verdict short", "another text", "not held", "twice")
# Faults of their own: what the decision keeps is erased first, its actions' texts and its drafts.
ERASED = "to release, its text erased"
ERASED_DRAFT = "a draft to release, erased"
# The states a decision can be in when something is asked of it, by name.
STATES = ("automated", "pending", "resolved", "blocked")
# A later step's parent: in one of those states, or settled itself while something it follows
# still stops a later step (so the cap is read from the whole run, not from the parent alone).
THROUGH = "a settled decision that follows one that is not"
# The random part's sequences (on SQLite, and on a database) and their length.
EXAMPLES, EXAMPLES_ON_A_DATABASE, STEPS = 300, 30, 40
DRAWN: Counter[tuple[str, ...]] = Counter()
# What the walk must meet.
REQUIRED: set[tuple[str, ...]] = {
    *(("review", kind, texts) for kind in ("confirm", "override") for texts in TEXTS),
    *(("review", "abstention", texts) for texts in ("release", "withhold")),
    *(("review actions", kind, naming) for kind in ("confirm", "override") for naming in NAMING),
    # A held action a review releases on the label alone, and the three it releases only by
    # name (its arguments can hold free text, it was asked for after the decision, a text of the
    # decision is withheld): each named and released, and each left out and denied.
    ("resolved", "on the label", "confirmed"),
    *(
        ("resolved", cause, reason)
        for cause in ("free text", "asked for afterwards", "a text withheld")
        for reason in ("confirmed", "not_named")
    ),
    ("resolved", "the reviewer's word", "reviewer_denied"),
    ("resolved", "the reviewer's word", "overridden"),
    # One whose text was erased while it waited is released by neither.
    ("resolved", "its text erased", "text_erased"),
    ("refused review", ERASED),
    ("refused review", ERASED_DRAFT),
    *(("refused review", state) for state in ("resolved", "automated", "blocked")),
    *(("refused review", fault) for fault in FAULTS),
    *(("refused link", why) for why in ("two runs", "live and shadow")),
    ("refused outcome", "pending"),
    *(("hold", scope) for scope in SCOPES),
    *(("decided", kind, mode) for kind in KINDS for mode in ("live", "shadow")),
    *(("decided under a hold", outcome) for outcome in ("AUTO", "HUMAN_REVIEW")),
    *(("decided after", outcome) for outcome in ("AUTO", "HUMAN_REVIEW")),
    ("decided after", THROUGH),
    ("decided", "the other version"),
    *(
        ("asked", name, disposition)
        for name, dispositions in {
            "look_up_medications": ("released",),  # `rude` proposes it: asked again there
            "send_template": ("released", "held", "blocked"),
            "assign_queue": ("released", "held", "blocked"),
            "send_reply": ("held", "blocked"),
            "renew_prescription": ("held", "blocked"),
        }.items()
        for disposition in dispositions
    ),
    *(
        ("asked", "reason", reason)
        for reason in (
            "with_decision",
            "automated",
            "awaiting_review",
            "review_closed",
            "decision_blocked",
            "no_recommendation",
            "no_reviewer",
            "not_automated",
            "earlier_refusal",
            "invalid_arguments",
            "undeclared",
            "agent_changed",
        )
    ),
    ("asked", "again"),
    ("recorded", "an outcome"),
    *(("recorded", "a rating", rating) for rating in ("up", "down")),
}


def drew(*what: str) -> None:
    DRAWN[what] += 1


def versions(tmp_path: Path) -> list[Decision]:
    """The fixture agent in two versions (one manifest, two digests), with no store yet: each
    message carries at most two texts and two proposed actions."""
    first = writing(tmp_path)
    canned = first / "fixtures/mock_agent.json"
    cases = json.loads(canned.read_text())
    for case in cases["cases"]:
        if case["match"] == "letter":  # its read is left out: a write and a contact, both held
            case["response"]["actions"] = case["response"]["actions"][1:]
    canned.write_text(json.dumps(cases))
    second = tmp_path / "another-version"
    shutil.copytree(first, second)
    manifest = yaml.safe_load((second / "agent.yaml").read_text())
    manifest["version"] = "0.1.1"
    (second / "agent.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    made = [Decision(load_agent(folder)) for folder in (first, second)]
    assert made[0].agent.digest != made[1].agent.digest and made[0].agent.id == AGENT
    return made


class Steps:
    """One sequence on one store, beside its model: each step is done to the store and to the
    model, and what the two say is compared. The walk calls the steps by name; the state
    machine draws them."""

    def __init__(self, store: AuditStore, agents: Sequence[Decision], *, closes: bool) -> None:
        self.store, self.agents, self.closes = store, agents, closes
        self.digests = [agent.agent.digest for agent in agents]
        for agent in agents:
            agent.store, agent.hold_source = store, self.on_hold
        self.model = Model()
        self.ids: list[str] = []
        self.actions: dict[str, list[str]] = {}  # each decision's action ids, in order
        self.touched: set[str] = set()
        with store._db.session(exclusive=False) as db:
            head = db.one("SELECT COALESCE(MAX(seq), 0) AS seq FROM audit_events")
        assert head is not None
        self.began = int(head["seq"])

    def end(self) -> None:
        """Every decision of the sequence is what the model says, and no hold was passed; its
        holds are lifted (the next sequence on this store starts with none)."""
        try:
            self.check(self.ids)
            rows = {ident: self.read(ident) for ident in self.ids}
            assert check_stop_order(self.chain(), rows) == []
            if self.closes:
                assert self.store.verify()["ok"] is True
        finally:
            for hold_id in list(self.model.holds):
                self.store.lift_hold(hold_id, lifted_by="test", org=None)
            if self.closes:
                self.store.close()

    # -- reading the store ----------------------------------------------------------------------

    def on_hold(self, agent: Any) -> str | None:
        return "a drill" if self.store.hold_for(agent.id, agent.digest, ORG) else None

    def chain(self) -> list[dict[str, Any]]:
        """The sequence's own events, in order."""
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT seq, decision_id, event, payload FROM audit_events "
                "WHERE seq > ? ORDER BY seq",
                (self.began,),
            )
        return [{**row, "payload": json.loads(row["payload"])} for row in rows]

    def read(self, ident: str) -> dict[str, Any]:
        item = self.store.get(ident)
        assert item is not None
        return item

    def check(self, idents: Iterable[str]) -> None:
        """Each of these decisions is, in the store, what the model says."""
        for ident in idents:
            item, want = self.read(ident), self.model.decisions[ident]
            held = (item["outcome"], item["review_status"], item["recommendation"])
            assert held == (want.outcome, want.status, want.recommendation), ident
            assert item["held_from"] == want.held_from, ident
            override = None if want.override is None else int(want.override)
            reviewed = (item["final_label"], item["human_override"], item["observed_label"])
            assert reviewed == (want.final, override, want.observed), ident
            assert list(item["after_ids"] or ()) == list(want.after), ident
            assert item["workflow_run_id"] == want.run, ident
            found = item.get("actions", [])
            assert [
                (a["name"], a["effect"], a["disposition"], a["reason"], a["source"]) for a in found
            ] == [action.shown() for action in want.actions], ident
            self.actions[ident] = [a["id"] for a in found]
            texts = {text["name"]: text["state"] for text in item.get("outputs", [])}
            assert texts == want.texts, ident
            ratings = [
                event["payload"]["rating"]
                for event in item["events"]
                if event["event"] == "feedback.recorded"
            ]
            assert ratings == want.ratings, ident

    def checked(self) -> None:
        """What the last step touched agrees with the model."""
        self.check(self.touched)
        self.touched.clear()

    # -- holds ----------------------------------------------------------------------------------

    def hold(self, scope: str) -> str:
        found = {
            "everyone": Hold(None, None, None),
            "organization": Hold(ORG, None, None),
            "agent": Hold(ORG, AGENT, None),
            "this version": Hold(None, AGENT, self.digests[0]),
            "that version": Hold(None, AGENT, self.digests[1]),
            "elsewhere": Hold("another-organization", None, None),
            "another agent": Hold(None, "mendari-test/another", None),
            "no version": Hold(ORG, AGENT, "sha256:" + "0" * 64),
        }[scope]
        made = self.store.hold_automation(
            org=found.org,
            agent_id=found.agent_id,
            agent_digest=found.agent_digest,
            reason="a synthetic drill",
            set_by="test",
        )
        self.model.hold(made["id"], found)
        drew("hold", scope)
        return str(made["id"])

    def lift(self, hold_id: str) -> None:
        assert self.store.lift_hold(hold_id, lifted_by="test", org=None) is True
        self.model.lift(hold_id)

    # -- decisions ------------------------------------------------------------------------------

    def decide(
        self,
        kind: str,
        *,
        version: int = 0,
        shadow: bool = False,
        after: Sequence[str] = (),
        through: bool = False,
    ) -> str | None:
        """A message of this kind decided by a version of the agent, alone or after earlier
        decisions: its id, or None where joining them is refused (and nothing was recorded).
        `through`: the one parent is settled, and something it follows is not."""
        agent, digest = self.agents[version], self.digests[version]
        want = self.model.decide(kind, digest, shadow=shadow, after=after)
        text = message(MESSAGES[kind])
        if isinstance(want, Refused):
            before = len(self.chain())
            with pytest.raises(WorkflowRunConflict):
                agent.decide(text, shadow=shadow, after=list(after))
            assert len(self.chain()) == before
            drew("refused link", "two runs" if "two" in want.why else "live and shadow")
            return None
        result = agent.decide(text, shadow=shadow, after=list(after))
        assert result.outcome.value == want.outcome, (kind, shadow, after)
        self.model.made(result.id, want)
        self.ids.append(result.id)
        self.touched.add(result.id)
        drew("decided", kind, "shadow" if shadow else "live")
        if version:
            drew("decided", "the other version")
        if kind == "refill" and not shadow:  # what would be automated, and may be lowered
            if self.model.holds and not after:
                drew("decided under a hold", want.outcome)
            if after:
                drew("decided after", want.outcome)
            parent = self.model.decisions[after[0]] if len(after) == 1 else None
            # Only what the parent follows stops this one: not the parent's version, not a hold.
            alone = parent is not None and digest == parent.digest
            if through and alone and not self.model.stopped(digest):
                assert want.outcome == "HUMAN_REVIEW"
                drew("decided after", THROUGH)
        return result.id

    def settled_after_one_that_is_not(self, decision: Expected) -> bool:
        settled = decision.status == "resolved" or decision.outcome == "AUTO"
        return settled and self.model.caps(decision.after, decision.digest, shadow=decision.shadow)

    # -- erasures -------------------------------------------------------------------------------

    def erase(self, ident: str) -> None:
        """What a decision keeps apart from the chain is erased on request. Where nothing is
        left to erase, the store says so and nothing changes."""
        before = len(self.chain())
        try:
            self.store.erase_input(ident, erased_by="a reviewer", reason="request")
        except NoteError:
            assert len(self.chain()) == before
            assert all(action.erased for action in self.model.decisions[ident].actions)
        self.model.erase(ident)
        self.touched.add(ident)

    # -- reviews --------------------------------------------------------------------------------

    def review(self, ident: str, *, confirm: bool, texts: str, naming: str, salt: int = 0) -> None:
        """A review of a decision that awaits one: confirming its recommendation or overriding
        it (an abstention has none: any label), each text released or withheld (`mixed`: one of
        each), and its held actions all named, none named, some named and the others denied, or
        all denied. One whose text was erased is never named to release, and a held text that
        was erased is always withheld: the rest are faults."""
        want = self.model.decisions[ident]
        label = LABELS[salt % len(LABELS)]
        if want.recommendation is not None:
            others = [found for found in LABELS if found != want.recommendation]
            label = want.recommendation if confirm else others[salt % len(others)]
        names = sorted(want.texts)
        verdicts = {
            name: ("release", "withhold")[n % 2] if texts == "mixed" else texts
            for n, name in enumerate(names, start=salt)
        }
        if want.texts_erased:
            texts, verdicts = "withhold", dict.fromkeys(names, "withhold")
        held = want.held()
        release = {"all": held, "some": held[::2]}.get(naming, [])
        release = [position for position in release if not want.actions[position].erased]
        deny = {"deny": held, "some": held[1::2]}.get(naming, [])
        # Why a confirming review would release each held action only by name, if it would.
        causes = {
            position: "its text erased"
            if want.actions[position].erased
            else "a text withheld"
            if "withhold" in verdicts.values()
            else "free text"
            if want.actions[position].free_text
            else "asked for afterwards"
            if want.actions[position].source == "request"
            else "on the label"
            for position in held
        }
        ids = self.actions[ident]
        assert self.model.review(ident, label, texts=verdicts, release=release, deny=deny) is None
        self.store.resolve_review(
            ident,
            final_label=label,
            reviewer="a reviewer",
            texts=verdicts or None,
            release_actions=[ids[position] for position in release],
            deny_actions=[ids[position] for position in deny],
        )
        self.touched.add(ident)
        kind = {None: "abstention", False: "confirm", True: "override"}[want.override]
        if names:
            one = len(names) == 1 and texts == "mixed"  # one text: the mix is one verdict
            drew("review", kind, verdicts[names[0]] if one else texts)
        if held:
            drew("review actions", kind, naming)
        for position in held:
            reason = want.actions[position].reason
            said = reason in ("overridden", "reviewer_denied")
            drew("resolved", "the reviewer's word" if said else causes[position], reason)

    def review_what_awaits_none(self, ident: str, label: str = "other") -> None:
        """A decision reviewed already, automated or blocked takes no review."""
        want = self.model.decisions[ident]
        assert isinstance(self.model.review(ident, label), Refused)
        with pytest.raises(ReviewError, match="is not awaiting review"):
            self.store.resolve_review(ident, final_label=label, reviewer="a reviewer")
        self.touched.add(ident)
        found = "resolved" if want.status == "resolved" else want.outcome
        drew("refused review", {"AUTO": "automated", "BLOCK": "blocked"}.get(found, found))

    def review_wrongly(self, ident: str, fault: str, salt: int = 0) -> None:
        """A review whose verdicts are not exactly the held texts', or that names an action the
        decision does not hold, or one to release and to deny, is refused whole."""
        want = self.model.decisions[ident]
        label = want.recommendation or "other"
        verdicts: dict[str, str] = dict.fromkeys(want.texts, "release")
        release: list[int] = []
        deny: list[int] = []
        ids = [*self.actions[ident], "no-such-action"]
        if fault == "no verdicts":
            verdicts = {}
        elif fault == "a verdict short":
            verdicts.pop(sorted(verdicts)[salt % len(verdicts)])
        elif fault == "another text":
            verdicts["a_text_it_does_not_hold"] = "release"
        elif fault == ERASED:
            self.erase(ident)
            verdicts = dict.fromkeys(want.texts, "withhold")
            release = want.held()[:1]
            if not release:
                return  # nothing is held to name
        elif fault == ERASED_DRAFT:
            self.erase(ident)
            if not verdicts:
                return  # it holds no text
        elif fault == "not held":
            free = [n for n in range(len(ids)) if n not in want.held()]
            release = [free[salt % len(free)]]
        elif want.held():
            release = deny = want.held()[:1]
        else:
            return  # nothing is held to name twice
        refused = self.model.review(ident, label, texts=verdicts, release=release, deny=deny)
        assert isinstance(refused, Refused)
        with pytest.raises(ReviewError):
            self.store.resolve_review(
                ident,
                final_label=label,
                reviewer="a reviewer",
                texts=verdicts or None,
                release_actions=[ids[position] for position in release],
                deny_actions=[ids[position] for position in deny],
            )
        self.touched.add(ident)
        drew("refused review", fault)

    # -- actions asked for after the decision -----------------------------------------------------

    def ask(self, ident: str, entry: Entry, *, other: bool = False) -> str:
        """A caller asks whether an action may be run for a decision: the version of the agent
        that made it is asked, or (`other`) the other one. The reason the answer gives."""
        want = self.model.decisions[ident]
        name, arguments = entry
        version = self.digests.index(want.digest) ^ other
        action, again = self.model.ask(ident, name, arguments, self.digests[version])
        answer = self.agents[version].authorize_action(ident, name, arguments)
        said = (answer["name"], answer["effect"], answer["disposition"], answer["reason"])
        assert said == action.shown()[:4], (ident, entry)
        assert answer["repeated"] is again, (ident, entry)
        self.touched.add(ident)
        if again:
            drew("asked", "again")
            return action.reason
        drew("asked", "reason", action.reason)
        if action.name is not None and action.reason != "invalid_arguments":
            drew("asked", action.name, action.disposition)
        return action.reason

    # -- what happened afterwards -----------------------------------------------------------------

    def record(self, ident: str, what: str) -> None:
        """What happened downstream is recorded (a label: refused for a decision still awaiting
        its review), or a person rates the decision (`up`, `down`)."""
        self.touched.add(ident)
        if what in ("up", "down"):
            rating: Literal["up", "down"] = "up" if what == "up" else "down"
            self.store.record_feedback(ident, rating=rating, reporter="a reviewer")
            self.model.feedback(ident, rating)
            drew("recorded", "a rating", what)
        elif self.model.outcome(ident, what) is None:
            self.store.record_outcome(ident, final_label=what, source="ehr", recorded_by="test")
            drew("recorded", "an outcome")
        else:
            with pytest.raises(ReviewError, match="resolve the pending review"):
                self.store.record_outcome(ident, final_label=what, source="ehr", recorded_by="t")
            drew("refused outcome", "pending")


def walk(steps: Steps) -> None:
    """Every case `REQUIRED` names, in a fixed order, each step checked against the model."""

    def made(kind: str, **how: Any) -> str:
        ident = steps.decide(kind, **how)
        assert ident is not None
        steps.checked()
        return ident

    def reviewed(ident: str, **how: Any) -> str:
        steps.review(ident, **how)
        steps.checked()
        return ident

    def asked(ident: str, entry: Entry, reason: str, **how: Any) -> None:
        assert steps.ask(ident, entry, **how) == reason, (entry, reason)
        steps.checked()

    def outcome(ident: str) -> str:
        return steps.model.decisions[ident].outcome

    # A hold of each scope: what covers this version of the agent here lowers a decision that
    # would be automated, and what covers another organization, agent or version does not.
    for position, scope in enumerate(SCOPES):
        hold = steps.hold(scope)
        assert outcome(made("refill")) == ("AUTO" if position < 4 else "HUMAN_REVIEW"), scope
        steps.lift(hold)

    # Each kind of message, live and shadow, and the other version of the agent.
    for kind in KINDS:
        for shadow in (False, True):
            made(kind, shadow=shadow)
    made("refill", version=1)

    # Workflow runs: after a settled decision a step is automated; after a blocked one it goes
    # to a person, and so does the step after that one's review, which its own parent no longer
    # stops; two runs cannot be joined, nor a live run and a shadow one.
    root = made("refill")
    assert outcome(made("refill", after=[root])) == "AUTO"
    blocked = made("rude")
    capped = made("refill", after=[blocked])
    assert outcome(capped) == "HUMAN_REVIEW"
    reviewed(capped, confirm=True, texts="release", naming="all")
    assert steps.settled_after_one_that_is_not(steps.model.decisions[capped])
    assert outcome(made("refill", after=[capped], through=True)) == "HUMAN_REVIEW"
    assert steps.decide("refill", after=[root, blocked]) is None
    assert steps.decide("refill", after=[made("refill", shadow=True)]) is None
    steps.checked()

    # Reviews of a decision with two texts and two held actions (a write whose arguments are
    # enumerated, a contact whose arguments hold free text): confirming and overriding, the
    # texts released, withheld or one of each, the actions named, left out or denied.
    letters = [
        reviewed(made("letter"), confirm=confirm, texts=texts, naming=naming)
        for confirm, texts, naming in (
            (True, "release", "all"),  # the write on the label, the contact by its name
            (True, "release", "none"),  # the write on the label, the contact not named
            (True, "withhold", "all"),  # a text withheld: both by name
            (True, "withhold", "none"),  # a text withheld: neither named
            (True, "mixed", "some"),
            (True, "release", "deny"),
            (False, "release", "all"),  # an override releases nothing, whatever it names
            (False, "withhold", "none"),
            (False, "mixed", "some"),
            (False, "release", "deny"),
        )
    ]
    for texts in ("release", "withhold"):
        reviewed(made("vague"), confirm=True, texts=texts, naming="none")

    # A decision held by a hold awaits its review with one held action, enumerated: an action
    # asked for afterwards is released by that review only when it is named.
    hold = steps.hold("everyone")
    waiting = [made("refill") for _ in range(2)]
    steps.lift(hold)
    for ident, naming in zip(waiting, ("all", "none"), strict=True):
        asked(ident, QUEUE, "awaiting_review")
        reviewed(ident, confirm=True, texts="release", naming=naming)

    # A decision whose text was erased while it waited: the review that releases a draft or
    # names an action to release is refused, the one that withholds the drafts and confirms the
    # label denies both, and an action asked for since the erasure is released by its name.
    gone = made("letter")
    steps.review_wrongly(gone, ERASED)
    steps.review_wrongly(gone, ERASED_DRAFT)
    asked(gone, REPLY, "awaiting_review")
    reviewed(gone, confirm=True, texts="withhold", naming="all")
    assert [steps.model.decisions[gone].actions[n].reason for n in (-3, -2, -1)] == [
        "text_erased",
        "text_erased",
        "confirmed",
    ]

    # What awaits no review takes none; a review that is not the decision's is refused whole;
    # an outcome waits for the review; ratings and outcomes are kept.
    automated, pending = made("refill"), made("letter")
    for ident in (letters[0], automated, blocked):
        steps.review_what_awaits_none(ident)
    for fault in FAULTS:
        steps.review_wrongly(pending, fault)
    for ident, what in ((pending, "refill"), (automated, "appointment"), (letters[0], "other")):
        steps.record(ident, what)
    for what in ("up", "down", "up"):
        steps.record(automated, what)
    steps.checked()

    # An action asked for after the decision, in each state of the decision.
    asked(automated, TEMPLATE, "automated")
    asked(automated, QUEUE, "automated")
    asked(automated, READ, "with_decision")
    asked(automated, REPLY, "no_reviewer")
    asked(automated, ORDER, "no_reviewer")
    asked(automated, PROPOSED_BY_REFILL, "automated")  # asked again: as it stands
    hold = steps.hold("everyone")
    asked(automated, PROPOSED_BY_LETTER, "not_automated")  # a hold set since stops a new release
    steps.lift(hold)
    refused = made("refill")
    asked(refused, MALFORMED, "invalid_arguments")
    asked(refused, TEMPLATE, "earlier_refusal")  # nothing more on this decision's own word
    asked(made("refill"), UNDECLARED, "undeclared")
    asked(made("refill"), TEMPLATE, "agent_changed", other=True)
    for entry in (TEMPLATE, QUEUE, REPLY, ORDER):
        asked(pending, entry, "awaiting_review")
        asked(letters[0], entry, "review_closed")
    asked(pending, READ, "with_decision")
    asked(blocked, TEMPLATE, "decision_blocked")
    asked(made("vague"), TEMPLATE, "no_recommendation")


def run_review_machine(tmp_path: Path, target: str | None = None) -> None:
    """The walk, then the random sequences: on a fresh in-memory SQLite store for each
    sequence, or, given a database (`target`), on one store there for the whole run."""
    agents = versions(tmp_path)
    shared = AuditStore(target) if target is not None else None
    sweep = os.environ.get("MENDARI_FUZZ_EXAMPLES")
    examples = EXAMPLES if shared is None else EXAMPLES_ON_A_DATABASE
    DRAWN.clear()

    def sequence() -> Steps:
        return Steps(shared or AuditStore(":memory:"), agents, closes=shared is None)

    class ReviewMachine(RuleBasedStateMachine):
        def __init__(self) -> None:
            super().__init__()
            self.steps = sequence()
            self.model = self.steps.model

        def teardown(self) -> None:
            self.steps.end()

        # -- which decision a step is done to -------------------------------------------------

        def any_is(self, where: Callable[[Expected], bool]) -> bool:
            return any(where(decision) for decision in self.model.decisions.values())

        def some(
            self, pick: int, where: Callable[[Expected], bool] | None = None
        ) -> tuple[str, Expected]:
            """One of the decisions made so far (those `where` holds for), by a drawn number."""
            ids = self.steps.ids
            found = [i for i in ids if where is None or where(self.model.decisions[i])]
            ident = found[pick % len(found)]
            return ident, self.model.decisions[ident]

        def in_state(self, pick: int, state: str) -> tuple[str, Expected]:
            """A decision in the state drawn, where there is one, so that each state comes up
            as often as the others; any decision otherwise."""

            def there(decision: Expected) -> bool:
                if state in ("pending", "resolved"):
                    return decision.status == state
                if state == "asked":  # it awaits its review, and holds an action asked for since
                    asked = [decision.actions[n].source == "request" for n in decision.held()]
                    return decision.status == "pending" and any(asked)
                if state == THROUGH:
                    return self.steps.settled_after_one_that_is_not(decision)
                return decision.outcome == {"automated": "AUTO", "blocked": "BLOCK"}[state]

            return self.some(pick, there if self.any_is(there) else None)

        # -- the steps, drawn -----------------------------------------------------------------

        @precondition(lambda self: len(self.model.holds) < 2)
        @rule(scope=st.sampled_from(SCOPES))
        def hold(self, scope: str) -> None:
            self.steps.hold(scope)

        @precondition(lambda self: bool(self.model.holds))
        @rule(pick=st.integers(0, 99))
        def lift(self, pick: int) -> None:
            self.steps.lift(list(self.model.holds)[pick % len(self.model.holds)])

        @rule(
            kind=st.sampled_from(list(KINDS)),
            version=st.sampled_from((0, 0, 0, 1)),
            shadow=st.sampled_from((False, False, True)),
        )
        def decide(self, kind: str, version: int, shadow: bool) -> None:
            self.steps.decide(kind, version=version, shadow=shadow)

        @precondition(lambda self: bool(self.steps.ids))
        @rule(
            kind=st.sampled_from(("refill", "refill", "letter", "vague", "rude")),
            other=st.sampled_from((False, False, False, True)),
            state=st.sampled_from((*STATES, THROUGH)),
            pick=st.integers(0, 999),
            second=st.sampled_from(("none", "none", "its run", "its run", "any")),
            mix=st.sampled_from((False, False, False, False, False, True)),
        )
        def decide_after(
            self, kind: str, other: bool, state: str, pick: int, second: str, mix: bool
        ) -> None:
            """A decision after one made earlier, in the state drawn, and perhaps after a second:
            one of the same workflow run, or any (two runs cannot be joined). In the mode of the
            run it joins, unless the draw mixes a live run with a shadow one (refused too)."""
            first, parent = self.in_state(pick, state)
            through = state == THROUGH and self.steps.settled_after_one_that_is_not(parent)
            if through:
                # What this draw is for: a step that would be automated, after that parent alone,
                # by the version that made it, so that only what the parent follows can stop it.
                kind, other, second, mix = "refill", False, "none", False
            after = [first]
            if second == "its run":
                run = self.model.run_of(first)
                ids = [i for i in self.steps.ids if self.model.run_of(i) == run]
                after.append(ids[(pick // 7) % len(ids)])
            elif second == "any":
                after.append(self.some(pick // 7)[0])
            self.steps.decide(
                kind,
                version=self.steps.digests.index(parent.digest) ^ other,
                shadow=parent.shadow != mix,
                after=after,
                through=through,
            )

        @precondition(lambda self: self.any_is(lambda d: d.status == "pending"))
        @rule(
            pick=st.integers(0, 999),
            which=st.sampled_from(("pending", "asked")),
            confirm=st.sampled_from((True, True, False)),
            texts=st.sampled_from(TEXTS),
            naming=st.sampled_from(NAMING),
        )
        def review(self, pick: int, which: str, confirm: bool, texts: str, naming: str) -> None:
            """A review of a decision that awaits one (`which`: any, or one that holds an action
            asked for after it was made)."""
            ident, want = self.in_state(pick, which)
            if want.status != "pending":
                ident, want = self.some(pick, lambda d: d.status == "pending")
            elif which == "asked":
                # What this draw is for: a confirming review that withholds no text, so that an
                # action asked for afterwards is released, or not, by its being named alone.
                confirm, texts = True, "release"
            self.steps.review(ident, confirm=confirm, texts=texts, naming=naming, salt=pick)

        @precondition(lambda self: bool(self.steps.ids))
        @rule(pick=st.integers(0, 999), state=st.sampled_from(("pending", "asked", "automated")))
        def erase(self, pick: int, state: str) -> None:
            self.steps.erase(self.in_state(pick, state)[0])

        @precondition(lambda self: self.any_is(lambda d: d.status != "pending"))
        @rule(
            pick=st.integers(0, 999),
            state=st.sampled_from(("resolved", "automated", "blocked")),
            label=st.sampled_from(LABELS),
        )
        def review_what_awaits_none(self, pick: int, state: str, label: str) -> None:
            ident, want = self.in_state(pick, state)
            if want.status == "pending":
                ident, want = self.some(pick, lambda d: d.status != "pending")
            self.steps.review_what_awaits_none(ident, label)

        @precondition(lambda self: self.any_is(lambda d: d.status == "pending" and bool(d.texts)))
        @rule(pick=st.integers(0, 999), fault=st.sampled_from((*FAULTS, ERASED, ERASED_DRAFT)))
        def review_wrongly(self, pick: int, fault: str) -> None:
            ident, _ = self.some(pick, lambda d: d.status == "pending" and bool(d.texts))
            self.steps.review_wrongly(ident, fault, salt=pick)

        @precondition(lambda self: bool(self.steps.ids))
        @rule(
            pick=st.integers(0, 999),
            state=st.sampled_from(STATES),
            entry=st.sampled_from(MENU),
            other=st.sampled_from((False, False, False, False, False, False, False, True)),
            stop=st.sampled_from((False, False, False, True)),
        )
        def ask(self, pick: int, state: str, entry: Entry, other: bool, stop: bool) -> None:
            """An action asked for, of a decision in the state drawn. An automated decision is
            sometimes asked under a hold set since (`stop`), which stops what it would release
            on its own word."""
            ident, want = self.in_state(pick, state)
            if stop and want.outcome == "AUTO" and len(self.model.holds) < 2:
                self.steps.hold("everyone")
            self.steps.ask(ident, entry, other=other)

        @precondition(lambda self: bool(self.steps.ids))
        @rule(
            pick=st.integers(0, 999),
            state=st.sampled_from(STATES),
            what=st.sampled_from((*LABELS, "up", "down")),
        )
        def afterwards(self, pick: int, state: str, what: str) -> None:
            self.steps.record(self.in_state(pick, state)[0], what)

        @invariant()
        def what_the_step_touched_agrees(self) -> None:
            self.steps.checked()

    try:
        walked = sequence()
        try:
            walk(walked)
        finally:
            walked.end()
        assert set(DRAWN) >= REQUIRED, sorted(REQUIRED - set(DRAWN))
        run_state_machine_as_test(
            ReviewMachine,
            settings=settings(
                max_examples=int(sweep) if sweep else examples,
                stateful_step_count=STEPS,
                deadline=None,
                database=None,
                derandomize=not sweep,
                suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
            ),
        )
        if shared is not None:
            assert shared.verify()["ok"] is True
    finally:
        if shared is not None:
            shared.close()
