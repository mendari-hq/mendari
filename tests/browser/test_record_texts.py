# SPDX-License-Identifier: Apache-2.0
"""Held texts in a decision's record (ADR-0027, points 4 and 6): what the audit trail's drawer
shows of the texts an agent wrote, before and after their review.

- each text by its output's name with where it stands (held, then released or withheld) and,
  for whoever may read it, the text itself, as text: its line breaks kept, markup never run;
- where there is no text to show, why, in words;
- each action with what became of it: one a review did not name says so in plain words;
- the events say that each text was held and what verdict it got, by name, and never the text.

On `tests/browser/held_site.py`'s server, each decision made and reviewed through its API.
Where it cannot make a state (a text sealed or erased), the record's answer is changed on its
way to the page with Playwright's routing, and the test says so. Every message and text is
synthetic. Run with `uv run pytest -m browser`."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route, expect

from tests.browser.held_site import (
    DEMO,
    HOSTILE_KEY,
    IMAGE,
    LETTER,
    MARKUP,
    MARKUP_TEXT,
    ODD,
    SCRIPT,
    UNKEPT,
    WRITER,
    action_of,
    decide,
    drawer,
    held_ids,
    record,
    review,
    text_of,
)
from tests.browser.test_dashboard import open_agent
from tests.test_held_texts import ARGUMENT, NOTE, REPLY

pytestmark = pytest.mark.browser

NOT_NAMED = "not released: the review did not name it"
RENEWAL = "Please renew my prescription for insulin pens. Thank you."  # the demo agent automates it
UNREAD = (
    "No person was to read this decision, so what its agent wrote was returned to nobody "
    "and is kept nowhere."
)
UNREADABLE = (
    "Kept, but this deployment cannot open it: the PHI key or the PHI mode it was kept under is "
    "not here, or it is damaged."
)
POINTER = "Its text is shown above, under “What the agent wrote”."


def test_the_record_of_a_decision_that_waits_shows_its_held_texts(
    held_console: Page, held_server: str
) -> None:
    """Before its review, the decision's record lists each text as held, with its text for
    whoever may read it, and its events say each was held: by name, never the text."""
    decided = decide(held_server, WRITER, LETTER)
    open_agent(held_console, WRITER, "audit")
    shown = drawer(held_console, decided["id"])
    expect(shown.get_by_role("heading", name="What the agent wrote")).to_be_visible()
    for name, mark in (("chart_note", NOTE), ("reply_draft", REPLY)):
        text = text_of(shown, name)
        expect(text.locator(".badge")).to_have_text("Held")
        expect(text.locator(".text-body")).to_contain_text(mark)
    expect(text_of(shown, "reply_draft")).to_contain_text(
        "A short reply to the patient. Staff read it first."  # what its manifest says of it
    )
    expect(shown.get_by_role("radio")).to_have_count(0)  # reviewed in the queue, not here
    kept = shown.locator(".timeline > li", has_text="Text held for review")
    expect(kept).to_have_count(2)
    expect(kept.last).to_contain_text("Reply draft")
    expect(kept.last.locator(".badge")).to_have_text("Held")
    expect(kept.last).to_contain_text(POINTER)
    expect(shown.locator(".timeline")).not_to_contain_text(REPLY)  # shown once, under its name
    kept.last.locator("summary").click()
    expect(kept.last.locator("pre.json")).to_contain_text('"output": "reply_draft"')


def test_the_record_shows_a_text_as_text_with_its_line_breaks_never_as_markup(
    held_console: Page, held_server: str
) -> None:
    """A `<script>` and an `<img onerror>` in what an agent wrote are characters on the screen:
    nothing runs and no element is made of them. The text's line breaks are kept."""
    decided = decide(held_server, WRITER, MARKUP)
    open_agent(held_console, WRITER, "audit")
    shown = drawer(held_console, decided["id"])
    body = text_of(shown, "reply_draft").locator(".text-body")
    assert body.evaluate("(el) => el.textContent") == MARKUP_TEXT
    assert body.inner_text() == MARKUP_TEXT  # as it is laid out: each line on its own
    assert SCRIPT in body.inner_text() and IMAGE in body.inner_text()
    assert body.locator("*").count() == 0  # characters only: no element came of it
    assert shown.locator(".texts-list img, .texts-list script").count() == 0
    assert held_console.evaluate("window.pwned") is None


def test_the_record_shows_what_an_action_would_say_as_text_never_as_markup(
    held_console: Page, held_server: str
) -> None:
    """The record shows an action's arguments twice, under the action and as the note of its
    event, and for an action the agent did not declare, the name it gave. Markup in any of them
    is characters: no element is made and nothing runs. The undeclared name is put into the
    record's answer on its way to the page (Playwright routing): a real one is only letters."""
    decided = decide(held_server, WRITER, ODD)
    hostile = '<img src="z" onerror="window.pwned = 3">'

    def undeclared(route: Route) -> None:
        found = route.fetch().json()
        found["actions"][0].update(name=None, effect=None, proposed_name=hostile)
        route.fulfill(json=found)

    held_console.route(f"**/api/audit/{decided['id']}", undeclared)
    open_agent(held_console, WRITER, "audit")
    shown = drawer(held_console, decided["id"])
    said = action_of(shown, "Send reply").locator("dl.facts dd")
    assert said.evaluate("(el) => el.textContent") == MARKUP_TEXT
    assert said.locator("*").count() == 0
    named = shown.locator(".actions-list > li").first
    expect(named).to_contain_text("An action the agent did not declare")
    assert named.locator("code").evaluate("(el) => el.textContent") == hostile
    assert named.locator("dl.facts dt").evaluate("(el) => el.textContent") == HOSTILE_KEY
    assert named.locator("dl.facts dd").evaluate("(el) => el.textContent") == SCRIPT
    # The same arguments as the note of each proposal's event, as JSON, still characters.
    notes = shown.locator(".timeline > li", has_text="Action proposed").locator(".event-note")
    kept = notes.filter(has_text="Arguments:")
    expect(kept).to_have_count(2)
    assert SCRIPT in kept.first.inner_text() and "onerror" in kept.first.inner_text()
    assert "<script>" in kept.last.inner_text()
    assert shown.locator("img, script").count() == 0
    assert held_console.evaluate("window.pwned") is None


def test_the_record_of_a_reviewed_decision_says_where_each_text_stands_and_why_no_action_went(
    held_console: Page, held_server: str
) -> None:
    """One text released and one withheld, and no action named: the record shows each text
    with its verdict, and still its text to whoever may read it; each held action is denied,
    and says in plain words that the review did not name it. The events give each verdict and
    who gave it."""
    decided = decide(held_server, WRITER, LETTER)
    review(
        held_server,
        decided["id"],
        "refill",
        texts={"chart_note": "release", "reply_draft": "withhold"},
    )
    open_agent(held_console, WRITER, "audit")
    shown = drawer(held_console, decided["id"])
    note, reply = text_of(shown, "chart_note"), text_of(shown, "reply_draft")
    expect(note.locator(".badge")).to_have_text("Released")
    expect(note.locator(".text-body")).to_have_text(f"{NOTE} Asked for a refill.")
    expect(reply.locator(".badge")).to_have_text("Withheld")
    expect(reply.locator(".text-body")).to_contain_text(REPLY)
    for name in ("Assign queue", "Send reply"):
        expect(action_of(shown, name).locator(".badge")).to_have_text("Denied")
        expect(action_of(shown, name)).to_contain_text(NOT_NAMED)
    expect(action_of(shown, "Send reply")).to_contain_text(f"{ARGUMENT} Received.")
    judged = shown.locator(".timeline > li", has_text="Text released or withheld by review")
    expect(judged).to_have_count(2)
    expect(judged.first).to_contain_text("Chart note")
    expect(judged.first.locator(".badge")).to_have_text("Released")
    expect(judged.first).to_contain_text("rn-1")
    expect(judged.last).to_contain_text("Reply draft")
    expect(judged.last.locator(".badge")).to_have_text("Withheld")
    denied = shown.locator(".timeline > li", has_text="Action released or denied by review")
    expect(denied.last).to_contain_text(f"{NOT_NAMED} · rn-1")
    for mark in (NOTE, REPLY):  # shown once, under its name: the timeline repeats no text
        expect(shown.locator(".timeline")).not_to_contain_text(mark)


def test_the_record_shows_an_action_released_by_name(held_console: Page, held_server: str) -> None:
    """A free-text action the review named is released, as the reviewer confirmed it."""
    decided = decide(held_server, WRITER, LETTER)
    ids = held_ids(record(held_server, decided["id"]))
    review(
        held_server,
        decided["id"],
        "refill",
        texts={"chart_note": "release", "reply_draft": "release"},
        release_actions=[ids["send_reply"]],
    )
    open_agent(held_console, WRITER, "audit")
    shown = drawer(held_console, decided["id"])
    for name in ("Assign queue", "Send reply"):
        expect(action_of(shown, name).locator(".badge")).to_have_text("Released")
        expect(action_of(shown, name)).to_contain_text("the reviewer confirmed the decision")


def test_the_record_says_why_a_text_was_not_kept(held_console: Page, held_server: str) -> None:
    """An agent that keeps only its input's hash keeps no text: the record says where each
    stands, and why there is none to show."""
    decided = decide(held_server, UNKEPT, LETTER)
    review(
        held_server,
        decided["id"],
        "refill",
        texts={"chart_note": "release", "reply_draft": "withhold"},
    )
    open_agent(held_console, UNKEPT, "audit")
    shown = drawer(held_console, decided["id"])
    kept = text_of(shown, "reply_draft")
    expect(kept.locator(".badge")).to_have_text("Withheld")
    expect(kept.locator(".text-body")).to_have_count(0)
    expect(kept.locator(".text-missing")).to_have_text(
        "Not kept here: this agent keeps only a hash of its input (audit.store_input)."
    )
    expect(shown).not_to_contain_text(REPLY)


@pytest.mark.parametrize(
    ("status", "phi_mode", "why"),
    [
        ("unreadable", "off", UNREADABLE),
        (
            "sealed",
            "encrypt",
            "Kept sealed: only signed-in reviewers and administrators can read it, and each read "
            "is logged.",
        ),
        ("erased", "off", "Erased, with what this decision kept of its input."),
        ("missing", "off", "Missing: verify the chain with --notes."),
        ("not_kept", "hash", "Not kept here: PHI mode hash keeps no free text."),
    ],
)
def test_the_record_says_why_a_text_cannot_be_shown(
    held_console: Page, held_server: str, status: str, phi_mode: str, why: str
) -> None:
    """A text sealed for this reader, one this deployment cannot open, one erased or missing,
    and one PHI mode `hash` never kept. The server here makes none of these: the record's
    answer and the deployment's PHI mode are changed on their way to the page (Playwright
    routing). The words say which, and the text's event says the same of it."""
    decided = decide(held_server, WRITER, LETTER)

    def unshown(route: Route) -> None:
        found = route.fetch().json()
        for text in found["outputs"]:
            text.pop("text", None)
            text["text_status"] = status
        if status == "unreadable":  # its input too, as with the key gone
            found["record"]["input"] = None
            found.update(input_restricted=True, input_status=status)
        for event in found["events"]:
            if event["event"] == "output.held":
                event["note"] = None
                event["note_status"] = None if status == "not_kept" else status
        route.fulfill(json=found)

    def mode(route: Route) -> None:
        route.fulfill(json={**route.fetch().json(), "phi_mode": phi_mode})

    held_console.route(f"**/api/audit/{decided['id']}", unshown)
    held_console.route("**/api/health", mode)
    open_agent(held_console, WRITER, "audit")
    shown = drawer(held_console, decided["id"])
    for name in ("chart_note", "reply_draft"):
        text = text_of(shown, name)
        expect(text.locator(".text-missing")).to_have_text(why)
        expect(text.locator(".text-body")).to_have_count(0)
    expect(shown.locator(".texts-list")).not_to_contain_text(REPLY)
    if status == "unreadable":
        expect(shown.get_by_text(f"Input k{UNREADABLE[1:]}", exact=True)).to_be_visible()
    kept = shown.locator(".timeline > li", has_text="Text held for review")
    expect(kept).to_have_count(2)
    said = {
        "sealed": "Text (only reviewers and admins can read it)",
        "unreadable": "Text (kept, but this deployment cannot open it)",
        "erased": "Text (erased)",
        "missing": "Text (missing: verify the chain with --notes)",
    }
    if status in said:
        expect(kept.first).to_contain_text(said[status])
    expect(kept.first).not_to_contain_text(POINTER)


def test_the_record_of_an_automated_decision_says_its_text_was_handed_to_nobody(
    held_console: Page, held_server: str
) -> None:
    """A decision no person was to read (ADR-0027, point 1): the demo agent drafts its
    acknowledgement with every message, and this one automated. Its record names the text and
    says that it was returned to nobody and is kept nowhere: there is no text to show, nothing
    was held, and no verdict was asked for."""
    decided = decide(held_server, DEMO, RENEWAL)
    assert decided["outcome"] == "AUTO" and "outputs" not in decided
    assert decided["written"] == {"acknowledgement": {"state": "not_released"}}
    open_agent(held_console, DEMO, "audit")
    shown = drawer(held_console, decided["id"])
    expect(shown.get_by_role("heading", name="What the agent wrote")).to_be_visible()
    expect(shown).to_contain_text(UNREAD)
    text = text_of(shown, "acknowledgement")
    expect(text).to_contain_text("Acknowledgement")
    expect(text.locator(".badge")).to_have_text("Not released")
    expect(shown.locator(".text-body, .text-missing")).to_have_count(0)
    expect(shown.get_by_role("radio")).to_have_count(0)
    expect(shown.locator(".timeline > li", has_text="Text held for review")).to_have_count(0)
