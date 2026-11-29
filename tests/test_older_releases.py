# SPDX-License-Identifier: Apache-2.0
"""The released 0.1.2 and 0.2.0, installed from PyPI, against this tree on one database, SQLite
and Postgres: what the database accepts from an older engine once this tree has moved it
forward (ADR-0028, point 5). `uv run pytest -m older`: they need the network the first time and
take minutes, so they are kept out of the default run, and CI runs them in a job of their own
(`older-releases`).

- **Started after the migration.** An older engine that opens the database afterwards refuses
  it, and so do its read-only commands, and none of them writes anything.
- **Running through the migration.** An older engine that opened the database before, and is
  still running, decides, resolves a review and asks for an action afterwards: each fails, the
  chain accepts none of its events, nothing of a refused transaction is left in any table, and
  the chain verifies with this tree. The same for an older release's running server, whose
  decide, review and action routes write nothing.
- **The 0.1.2 review.** A running 0.1.2 cannot resolve, with a label alone, a review this tree
  recorded with held texts and held actions (ADR-0027): its texts keep no verdict, and no action
  is chained as released by it.
- **A newer engine and an older store.** This tree writes nothing to a database an older
  release made until the named migration has run, and writes once it has.

The database is moved forward by `tests/support/older.py`'s `step`: this tree's own way
(`bring_to_current`), or, with `MENDARI_OLDER_STEP=mark`, the marks raised by hand, as the
ADR's reviewers showed what `main` does. Each scenario records what it saw and asserts once, so
a failure reports every number. The messages decided on are synthetic."""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore, Decision, load_agent
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.spec import Outcome
from tests.conftest import TRIAGE_DIR, message
from tests.support.older import (
    DEMO_AGENT,
    RELEASES,
    Evidence,
    Installed,
    OlderEngine,
    Reply,
    Snapshot,
    bring_to_current,
    chained_after,
    current_command,
    install,
    last_seq,
    older_command,
    older_engine,
    older_server,
    review_status,
    snapshot,
    step,
    verify_with_current,
)
from tests.test_held_texts import LETTER, held, writing

pytestmark = pytest.mark.older

VERSIONS = list(RELEASES)
# The release's bundled demo agent automates a refill, and holds a general question for the
# front desk (a reply it wrote, and two actions, held with it).
AUTOMATED = message("Please refill my lisinopril, I am running low.", subject="Refill")
FOR_REVIEW = message("Hello, I have a question about my bill from last month.")
DECIDE = f"/api/agents/{DEMO_AGENT}/decide"
ACTIONS = f"/api/agents/{DEMO_AGENT}/actions"
OLDER_REVIEWER = "rn-older"
# An action asked for after the decision, with arguments the agent did not propose: new, so
# asking records it.
ASKED: dict[str, Any] = {"name": "assign_queue", "arguments": {"queue": "scheduling"}}


@functools.cache
def installed(version: str) -> Installed:
    return install(RELEASES[version])


def history(engine: OlderEngine, target: str) -> str:
    """The older engine opens `target` (making the database) and decides twice, once
    automated and once for a person: the id of the decision that awaits review."""
    opened = engine.step("open", target=target)
    assert opened.ok, opened.error
    automated = engine.step("decide", input=AUTOMATED)
    assert automated.ok and automated.result["outcome"] == "AUTO", automated
    pending = engine.step("decide", input=FOR_REVIEW)
    assert pending.ok and pending.result["outcome"] == "HUMAN_REVIEW", pending
    return str(pending.result["id"])


def described(state: Snapshot) -> str:
    marks = ", ".join(mark for mark in state.marks.values() if mark) or "no mark"
    return f"{marks}; {state.events} events"


def refused_as_newer(reply: Reply) -> bool:
    """An older release's refusal of a database a newer Mendari marked (`core/db.py`)."""
    return not reply.ok and "made by a newer Mendari" in (reply.error_message or "")


# -- started after the migration ----------------------------------------------------------------


@pytest.mark.parametrize("version", VERSIONS)
def test_an_older_engine_started_after_the_migration_refuses_the_database(
    db_target: str, version: str, tmp_path: Path
) -> None:
    """The database the older release made, moved forward; then that release starts on it: its
    engine refuses it when it opens it, its read-only commands too (`audit verify`, `audit
    export`), each with its message for a newer schema, and nothing is written."""
    release = installed(version)
    with older_engine(release, tmp_path / "before") as engine:
        history(engine, db_target)
    how = step(db_target)
    moved = snapshot(db_target)
    evidence = Evidence()
    evidence.add(f"{how}: {described(moved)}")
    with older_engine(release, tmp_path / "after") as engine:
        opened = engine.step("open", target=db_target)
        evidence.add(f"{version} {opened.summary()}")
        if opened.ok:
            decided = engine.step("decide", input=AUTOMATED)
            evidence.add(f"{version} {decided.summary()}")
    exported = str(tmp_path / "export.ndjson")
    read_only = {
        "audit verify": older_command(
            release, tmp_path / "cli", "audit", "verify", "--db", db_target
        ),
        "audit export": older_command(
            release, tmp_path / "cli", "audit", "export", "--db", db_target, "--out", exported
        ),
    }
    for name, done in read_only.items():
        said = " ".join(f"{done.stdout} {done.stderr}".split())[:200]
        evidence.add(f"{version} mendari {name}: exit {done.returncode}: {said}")
    after = snapshot(db_target)
    changed = moved.changed(after)
    evidence.add(
        f"tables written after: {changed or 'none'}; events {moved.events} -> {after.events}"
    )
    assert (
        refused_as_newer(opened)
        and all(
            done.returncode != 0 and "made by a newer Mendari" in done.stderr
            for done in read_only.values()
        )
        and not changed
        and after.objects == moved.objects
        and after.marks == moved.marks
    ), f"{version}, started after the database was moved forward:\n{evidence}"


# -- running through the migration ---------------------------------------------------------------


@pytest.mark.parametrize("version", VERSIONS)
def test_an_older_engine_running_through_the_migration_writes_nothing_after_it(
    db_target: str, version: str, tmp_path: Path
) -> None:
    """The older engine opens the database first and records decisions; this tree moves the
    database forward while that engine is still running; then the engine decides, resolves the
    review it made and asks for an action. Each fails; the chain accepts 0 events from it;
    no table holds anything of the refused transactions; the chain verifies with this tree."""
    release = installed(version)
    evidence = Evidence()
    with older_engine(release, tmp_path / "engine") as engine:
        pending = history(engine, db_target)
        made = snapshot(db_target)
        seen = engine.step("verify")
        # What this file reads of the database is what the engine itself reads.
        assert seen.ok and (seen.result["events"], seen.result["head"]) == (made.events, made.head)
        how = step(db_target)
        moved = snapshot(db_target)
        evidence.add(f"{version} made the database: {described(made)}")
        evidence.add(f"{how}, under the running {version}: {described(moved)}")
        attempts = [
            engine.step("decide", input=AUTOMATED),
            engine.step(
                "resolve",
                decision_id=pending,
                label="other",
                reviewer=OLDER_REVIEWER,
                texts="release",
            ),
            engine.step("action", decision_id=pending, **ASKED),
        ]
        evidence.add(f"{version} " + "; ".join(attempt.summary() for attempt in attempts))
        # As the reviewers saw it: what the running engine says of the chain it went on writing.
        itself = engine.step("verify")
        evidence.add(f"the chain, verified by {version} itself: {itself.result or itself.error}")
    after = snapshot(db_target)
    accepted = after.events - moved.events
    changed = moved.changed(after)
    verified = verify_with_current(db_target)
    evidence.add(
        f"chained events accepted from {version} after it: {accepted} "
        f"({moved.events} -> {after.events})"
    )
    evidence.add(f"tables written after it: {changed or 'none'}")
    evidence.add(f"the chain, verified by this tree: {verified}")
    assert (
        not any(attempt.ok for attempt in attempts)
        and accepted == 0
        and not changed
        and verified.get("ok") is True
    ), f"{version}, running through the database being moved forward:\n{evidence}"


@pytest.mark.parametrize("version", VERSIONS)
def test_an_older_server_running_through_the_migration_writes_nothing_after_it(
    db_target: str, version: str, tmp_path: Path
) -> None:
    """The same, against the older release's own running server, as a site and the hosted
    service run one: after the database is moved forward, its decide, review and action routes
    answer an error and write nothing, and the chain verifies with this tree."""
    release = installed(version)
    evidence = Evidence()
    with older_server(release, db_target, tmp_path / "server") as server:
        automated = server.http.post(DECIDE, json=AUTOMATED)
        assert automated.status_code == 200 and automated.json()["outcome"] == "AUTO", automated
        waiting = server.http.post(DECIDE, json=FOR_REVIEW)
        assert waiting.status_code == 200, waiting.text
        assert waiting.json()["outcome"] == "HUMAN_REVIEW", waiting.text
        pending = waiting.json()["id"]
        # A release that holds texts answers them as `outputs` and wants a verdict on each.
        texts = dict.fromkeys(waiting.json().get("outputs") or {}, "release")
        made = snapshot(db_target)
        how = step(db_target)
        moved = snapshot(db_target)
        evidence.add(f"{version}'s server made the database: {described(made)}")
        evidence.add(f"{how}, under the running server: {described(moved)}")
        review: dict[str, Any] = {"final_label": "other", "reviewer": OLDER_REVIEWER}
        answers = [
            server.post("decide", DECIDE, AUTOMATED),
            server.post(
                "review",
                f"/api/review/{pending}",
                {**review, **({"texts": texts} if texts else {})},
            ),
            server.post("action", ACTIONS, {"decision_id": pending, **ASKED}),
        ]
        evidence.add(f"{version}'s server: " + "; ".join(answer.summary() for answer in answers))
    after = snapshot(db_target)
    accepted = after.events - moved.events
    changed = moved.changed(after)
    verified = verify_with_current(db_target)
    evidence.add(
        f"chained events accepted from {version}'s server after it: {accepted} "
        f"({moved.events} -> {after.events})"
    )
    evidence.add(f"tables written after it: {changed or 'none'}")
    evidence.add(f"the chain, verified by this tree: {verified}")
    assert (
        not any(answer.accepted for answer in answers)
        and accepted == 0
        and not changed
        and verified.get("ok") is True
    ), f"{version}'s server, running through the database being moved forward:\n{evidence}"


# -- the 0.1.2 review ----------------------------------------------------------------------------


def test_a_running_0_1_2_cannot_resolve_a_review_this_tree_held_texts_and_actions_for(
    db_target: str, tmp_path: Path
) -> None:
    """0.1.2 opens the database and keeps running; this tree brings the database to its mark
    and records a decision that awaits review with two held texts and held actions
    (`tests/test_held_texts.py`'s writing agent, under a hold); 0.1.2 then resolves it with a
    label alone, as it was built to. That fails: the texts keep no verdict, no action is
    chained as released by it, the decision still awaits its review, and nothing of the refused
    transaction is left."""
    release = installed("0.1.2")
    evidence = Evidence()
    agent = writing(tmp_path)
    with older_engine(release, tmp_path / "engine") as engine:
        opened = engine.step("open", target=db_target)
        assert opened.ok, opened.error
        how = bring_to_current(db_target)
        with AuditStore(db_target) as store:
            recorded = held(store, agent)(message(LETTER))
        assert recorded.outcome is Outcome.HUMAN_REVIEW and len(recorded.outputs) == 2
        before = snapshot(db_target)
        since = last_seq(db_target)
        evidence.add(f"{how}; this tree held {recorded.id}: {described(before)}")
        resolved = engine.step(
            "resolve", decision_id=recorded.id, label=recorded.recommendation, reviewer="rn-0.1.2"
        )
        evidence.add(f"0.1.2 {resolved.summary()}")
    after = snapshot(db_target)
    chained = chained_after(db_target, since)
    released = [
        event["payload"].get("name")
        for event in chained
        if event["event"] == "action.resolved" and event["payload"].get("disposition") == "released"
    ]
    with AuditStore(db_target, read_only=True) as store:
        shown = store.get(recorded.id) or {}
    texts = {text["name"]: text["state"] for text in shown.get("outputs", [])}
    status = review_status(db_target, recorded.id)
    changed = before.changed(after)
    verified = verify_with_current(db_target)
    evidence.add(f"chained after: {[event['event'] for event in chained] or 'nothing'}")
    evidence.add(f"actions chained as released: {released or 'none'}; texts: {texts}")
    evidence.add(f"the decision's review: {status}; tables written: {changed or 'none'}")
    evidence.add(f"the chain, verified by this tree: {verified}")
    assert (
        not resolved.ok
        and not chained
        and not released
        and texts == {"chart_note": "held", "reply_draft": "held"}
        and status == "pending"
        and not changed
        and verified.get("ok") is True
    ), f"0.1.2, resolving a review held with texts and actions:\n{evidence}"


# -- a newer engine and an older store -----------------------------------------------------------


def decided_by_this_tree(target: str) -> tuple[bool, str]:
    """This tree opens `target` as a server would (not told to migrate) and decides once with
    the triage fixture: whether that was accepted, or what refused it."""
    try:
        with AuditStore(target) as store:
            result = Decision(load_agent(TRIAGE_DIR), store=store)(message("Crushing chest pain"))
    except Exception as error:
        return False, f"{type(error).__name__}: {error}"
    return True, f"decided {result.outcome.value}"


@pytest.mark.parametrize("version", VERSIONS)
def test_this_tree_writes_nothing_to_an_older_store_until_the_named_migration_has_run(
    db_target: str, version: str, tmp_path: Path
) -> None:
    """A database the older release made, which nobody migrated: this tree reads it (its chain
    verifies), but opening it and deciding writes nothing, not even its schema, and the refusal
    names `mendari migrate`; `mendari migrate --check` writes nothing either. Once the named
    migration has run, the store is at this tree's mark and this tree writes to it."""
    release = installed(version)
    evidence = Evidence()
    with older_engine(release, tmp_path / "engine") as engine:
        history(engine, db_target)
    made = snapshot(db_target)
    evidence.add(f"{version} made the database: {described(made)}")
    read = verify_with_current(db_target)
    evidence.add(f"this tree's verification, read-only: {read}")
    accepted, said = decided_by_this_tree(db_target)
    opened = snapshot(db_target)
    evidence.add(f"this tree opened it and decided: {said}")
    evidence.add(
        f"written by that: tables {made.changed(opened) or 'none'}, schema objects "
        f"{sorted(opened.objects ^ made.objects) or 'none'}, marks {dict(opened.marks)}"
    )
    check = current_command("migrate", "--check", "--db", db_target)
    checked = snapshot(db_target)
    evidence.add(f"mendari migrate --check: exit {check.returncode}")
    how = bring_to_current(db_target)
    after_ok, after_said = decided_by_this_tree(db_target)
    migrated = snapshot(db_target)
    evidence.add(f"{how}: {described(migrated)}; then this tree decided: {after_said}")
    assert (
        read.get("ok") is True
        and not accepted
        and "mendari migrate" in said
        and opened == made
        and checked == made
        and migrated.marks["mendari-engine"] == ENGINE_SCHEMA.mark
        and after_ok
        and migrated.events > made.events
    ), f"this tree, on a database {version} made:\n{evidence}"
