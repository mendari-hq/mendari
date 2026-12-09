# SPDX-License-Identifier: Apache-2.0
"""The released 0.1.2, 0.2.0, 0.2.1, 0.2.2, 0.3.0, 0.3.1, 0.3.2, 0.3.3, 0.4.0 and 0.4.1, installed
from PyPI, against this tree on one database, SQLite and Postgres (ADR-0028, point 5): what the
database accepts from a release at an older mark once this tree has moved it forward, and that a
release at this tree's mark shares it with this tree. `uv run pytest -m older`: they need the
network the first time and take minutes, so they are kept out of the default run, and CI runs them
in a job of their own (`older-releases`). What 0.3.1 and this tree make of an agent digest
(ADR-0034) is `tests/test_older_digest.py`.

A release at an older mark (0.1.2 and 0.2.0 write `mendari-engine/1`, 0.2.1 and 0.2.2 write
`mendari-engine/2`, 0.3.0 to 0.3.3 write `mendari-engine/3`, which ADR-0037's keys raised to
`/4`; `Release.mark`):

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

A release at this tree's mark (`AT_THIS_MARK`: 0.4.0, the first to write `mendari-engine/4`,
ADR-0037, and 0.4.1):

- **Both ways.** This tree's named step finds nothing to do on a database the release made and
  writes nothing, and the two then write to it in turn, as an upgrade that rolls out and a
  return to the release do: an engine of each, and the release's running server beside this
  tree. Each decides, resolves a review the other left and asks for an action on it; the
  release started again after this tree has written opens the database and decides; the chain
  verifies with both.
- **Release N beside N+1** (notes/plans/e3-completion.md, section 2.5, "Rollout"; Postgres):
  0.4.0 takes the rows of the sites this tree moved out of the chain's lock (batch 3b)
  `NOWAIT` under it. This tree holds an upload's row in `add_part` and a job's in `_keep` and
  `_release`: 0.4.0's writes of them are refused at once, another organization's chained writes
  of both finish as with nothing held, the declared size is never passed, and no slice is kept
  after its claim was given back. The uploads there are begun by 0.4.0: this tree's
  `begin_upload` and `record_checkpoint` never run beside it.
- **Release N+1 beside N+2** (batch 3c; Postgres): 0.4.1 takes the chain's lock for
  `begin_upload` and `record_checkpoint` and only tries each one's name; this tree takes the
  same name waiting, outside the chain's lock. Beginning uploads for one organization at once,
  held each way and raced, they never pass its bound of uploads under way; signing one new day
  at once, neither waits with the chain's lock held and neither says the chain broke.
- **A site's old nonces, 0.4.1 beside this tree** (E3 batch 6; Postgres): 0.4.1 deletes every
  old nonce in a site record's session, under the chain's lock; this tree forgets them after
  its record's session, outside it. Its forgetting stopped after its opening holds nothing
  0.4.1's withdrawal waits for, and 0.4.1's held delete is passed over, never waited for.

The database is moved forward by `tests/support/older.py`'s `step`: this tree's own way
(`bring_to_current`), or, with `MENDARI_OLDER_STEP=mark`, the marks raised by hand, as the
ADR's reviewers showed what `main` does. A release at this tree's mark meets this tree's own
way only, since raising its mark by hand would fence it as it fences a release at an older one.
Each scenario records what it saw and asserts once, so a failure reports every number. The
messages decided on are synthetic."""

from __future__ import annotations

import base64
import functools
import hashlib
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import AuditStore, Decision, load_agent
from mendari.core import checkpoint, clock, failpoints
from mendari.core import db as db_module
from mendari.core.agent_store import MAX_PENDING_UPLOADS, AgentStore, StoreError
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.spec import Outcome
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.hub import site_signing
from tests.conftest import DEMO_AGENT_DIR, TRIAGE_DIR, Registry, message, releasing
from tests.support.older import (
    DEMO_AGENT,
    RELEASES,
    STEP_SECONDS,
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
from tests.support.timing import time_bound
from tests.test_held_texts import LETTER, held, writing
from tests.test_site_tickets import _post, _request, _site
from tests.test_unchained_sites import THIS_DATABASE, chain_waiters, waiters

pytestmark = pytest.mark.older

# A release at an older mark is fenced once the database is moved forward; one at this tree's
# mark shares the database with it.
OLDER = [version for version, release in RELEASES.items() if release.mark != ENGINE_SCHEMA.mark]
AT_THIS_MARK = [
    version for version, release in RELEASES.items() if release.mark == ENGINE_SCHEMA.mark
]
# The release's bundled demo agent automates a refill, and holds a general question for the
# front desk (a reply it wrote, and two actions, held with it).
AUTOMATED = message("Please refill my lisinopril, I am running low.", subject="Refill")
FOR_REVIEW = message("Hello, I have a question about my bill from last month.")
DECIDE = f"/api/agents/{DEMO_AGENT}/decide"
ACTIONS = f"/api/agents/{DEMO_AGENT}/actions"
OLDER_REVIEWER = "rn-older"
CURRENT_REVIEWER = "rn-current"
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
    # The mark the release is listed with is the one it writes.
    assert snapshot(target).marks["mendari-engine"] == RELEASES[engine.version].mark
    return str(pending.result["id"])


def described(state: Snapshot) -> str:
    marks = ", ".join(mark for mark in state.marks.values() if mark) or "no mark"
    return f"{marks}; {state.events} events"


def refused_as_newer(reply: Reply) -> bool:
    """An older release's refusal of a database a newer Mendari marked (`core/db.py`)."""
    return not reply.ok and "made by a newer Mendari" in (reply.error_message or "")


# -- started after the migration ----------------------------------------------------------------


@pytest.mark.parametrize("version", OLDER)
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


@pytest.mark.parametrize("version", OLDER)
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


@pytest.mark.parametrize("version", OLDER)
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


@pytest.mark.parametrize("version", OLDER)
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


# -- a release at this tree's mark ---------------------------------------------------------------


def this_tree_takes_part(target: str, theirs: str) -> tuple[str | None, list[str]]:
    """This tree opens `target` as a server would (not told to migrate), decides with the demo
    agent once to automate and once for a person, and resolves the review `theirs` that the
    release left, releasing what it holds. The decision it left for a person (None when a step
    was refused or decided otherwise), and what each step said."""
    said: list[str] = []
    try:
        with AuditStore(target) as store:
            decide = Decision(load_agent(DEMO_AGENT_DIR), store=store)
            automated = decide(AUTOMATED)
            pending = decide(FOR_REVIEW)
            said.append(f"decided {automated.outcome.value} and {pending.outcome.value}")
            store.resolve_review(
                theirs,
                final_label="other",
                reviewer=CURRENT_REVIEWER,
                texts=releasing(store.get(theirs)),
            )
            said.append(f"resolved the release's review: {review_status(target, theirs)}")
    except Exception as error:
        said.append(f"{type(error).__name__}: {error}")
        return None, said
    if (automated.outcome, pending.outcome) != (Outcome.AUTO, Outcome.HUMAN_REVIEW):
        return None, said
    return pending.id, said


@pytest.mark.parametrize("version", AT_THIS_MARK)
def test_a_release_at_this_trees_mark_and_this_tree_share_the_database_both_ways(
    db_target: str, version: str, tmp_path: Path
) -> None:
    """The release's engine makes the database and keeps running; this tree's named step finds
    nothing to do and writes nothing, and this tree decides on it and resolves the release's
    review; the running release then decides, resolves this tree's review and asks for an action
    on it, each accepted; the release started again (a return to it) opens the database and
    decides, and its `audit verify` passes; the chain verifies with this tree and with the
    release, at one head."""
    release = installed(version)
    evidence = Evidence()
    attempts: list[Reply] = []
    with older_engine(release, tmp_path / "running") as engine:
        theirs = history(engine, db_target)
        made = snapshot(db_target)
        check = current_command("migrate", "--check", "--db", db_target)
        how = bring_to_current(db_target)
        moved = snapshot(db_target)
        evidence.add(f"{version} made the database: {described(made)}")
        evidence.add(f"mendari migrate --check: exit {check.returncode}")
        evidence.add(f"{how}: {described(moved)}; written: {made.changed(moved) or 'none'}")
        ours, said = this_tree_takes_part(db_target, theirs)
        joined = snapshot(db_target)
        evidence.add(f"this tree, on it: {'; '.join(said)}: {described(joined)}")
        if ours is not None:
            attempts = [
                engine.step("decide", input=AUTOMATED),
                engine.step(
                    "resolve",
                    decision_id=ours,
                    label="other",
                    reviewer=OLDER_REVIEWER,
                    texts="release",
                ),
                engine.step("action", decision_id=ours, **ASKED),
            ]
        evidence.add(f"{version}, running: " + "; ".join(a.summary() for a in attempts))
    ran = snapshot(db_target)
    with older_engine(release, tmp_path / "return") as engine:
        opened = engine.step("open", target=db_target)
        back = [opened, engine.step("decide", input=FOR_REVIEW)] if opened.ok else [opened]
        itself = engine.step("verify") if opened.ok else opened
    evidence.add(f"{version}, started again: " + "; ".join(a.summary() for a in back))
    command = older_command(release, tmp_path / "cli", "audit", "verify", "--db", db_target)
    evidence.add(f"{version} mendari audit verify: exit {command.returncode}")
    final = snapshot(db_target)
    verified = verify_with_current(db_target)
    evidence.add(f"the chain, verified by this tree: {verified}")
    evidence.add(f"the chain, verified by {version}: {itself.result or itself.error}")
    assert (
        check.returncode == 0
        and moved == made
        and ours is not None
        and joined.events > made.events
        and len(attempts) == 3
        and all(attempt.ok for attempt in attempts)
        and ran.events > joined.events
        and all(step.ok for step in back)
        and final.events > ran.events
        and command.returncode == 0
        and verified.get("ok") is True
        and itself.ok
        and (itself.result["events"], itself.result["head"])
        == (verified["events"], verified["head"])
    ), f"{version} and this tree on one database:\n{evidence}"


@pytest.mark.parametrize("version", AT_THIS_MARK)
def test_a_running_server_at_this_trees_mark_keeps_writing_beside_this_tree(
    db_target: str, version: str, tmp_path: Path
) -> None:
    """The release's own server, as a site or the hosted service runs one while an upgrade rolls
    out: it makes the database; this tree's named step finds nothing to do, and this tree decides
    on it and resolves the review the server left; the server then decides, resolves this tree's
    review and asks for an action on it, each accepted; the chain verifies with this tree."""
    release = installed(version)
    evidence = Evidence()
    answers = []
    with older_server(release, db_target, tmp_path / "server") as server:
        automated = server.http.post(DECIDE, json=AUTOMATED)
        assert automated.status_code == 200 and automated.json()["outcome"] == "AUTO", automated
        waiting = server.http.post(DECIDE, json=FOR_REVIEW)
        assert waiting.status_code == 200, waiting.text
        assert waiting.json()["outcome"] == "HUMAN_REVIEW", waiting.text
        made = snapshot(db_target)
        assert made.marks["mendari-engine"] == release.release.mark, made.marks
        how = bring_to_current(db_target)
        moved = snapshot(db_target)
        evidence.add(f"{version}'s server made the database: {described(made)}")
        evidence.add(f"{how}: {described(moved)}; written: {made.changed(moved) or 'none'}")
        ours, said = this_tree_takes_part(db_target, waiting.json()["id"])
        joined = snapshot(db_target)
        evidence.add(f"this tree, on it: {'; '.join(said)}: {described(joined)}")
        if ours is not None:
            with AuditStore(db_target, read_only=True) as store:
                texts = releasing(store.get(ours))
            review: dict[str, Any] = {"final_label": "other", "reviewer": OLDER_REVIEWER}
            answers = [
                server.post("decide", DECIDE, AUTOMATED),
                server.post(
                    "review",
                    f"/api/review/{ours}",
                    {**review, **({"texts": texts} if texts else {})},
                ),
                server.post("action", ACTIONS, {"decision_id": ours, **ASKED}),
            ]
        evidence.add(f"{version}'s server: " + "; ".join(answer.summary() for answer in answers))
    after = snapshot(db_target)
    verified = verify_with_current(db_target)
    evidence.add(f"the chain, verified by this tree: {verified}")
    assert (
        moved == made
        and ours is not None
        and joined.events > made.events
        and len(answers) == 3
        and all(answer.accepted for answer in answers)
        and after.events > joined.events
        and verified.get("ok") is True
    ), f"{version}'s server beside this tree on one database:\n{evidence}"


# -- release N beside release N+1: the eight sites out of the chain's lock (batch 3b) --------------

# Release N of the plan's section 2.5 (notes/plans/e3-completion.md, "Rollout"): its sites lock
# their rows `FOR UPDATE NOWAIT` under the chain's lock; this tree, N+1, takes them in unchained
# transactions that wait for them.
RELEASE_N = "0.4.0"
SIDE_ORG, OTHER_ORG = "org-side", "org-other"
SIZE = 10  # an upload's declared size: two parts of 6 bytes cannot both be kept
# What one statement and its round trip may take here, on a loaded machine, and the lock's bound.
STATEMENT_S = time_bound(1.5)
LOCK_S = 5.0
# How long release N's slice holds its job's row, in the case where N+1 waits for it: room to
# see the wait, well inside the lock's bound N+1 waits for.
N_HOLD_S = 1.5


def until(seen: Callable[[], bool], seconds: float = LOCK_S) -> bool:
    """Whether `seen` came true within `seconds`, asked every 10 ms."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if seen():
            return True
        time.sleep(0.01)
    return False


def row_locks_held(url: str, table: str) -> int:
    """Backends holding row locks on `table` (`FOR UPDATE`: a `RowShareLock` on the table,
    granted) of the url's schema: a session of a release that locked one of its rows."""
    with psycopg.connect(url, autocommit=True) as connection:
        row = connection.execute(
            "SELECT count(DISTINCT pid) FROM pg_locks WHERE relation = to_regclass(%s) "
            f"AND mode = 'RowShareLock' AND granted AND {THIS_DATABASE}",
            (table,),
        ).fetchone()
    assert row is not None
    return int(row[0])


@contextmanager
def paused_at_commit(work: Callable[[], Any]) -> Iterator[list[Any]]:
    """`work` run on a thread of its own and held where its write and its `COMMIT` are about to
    leave (the fail point `db.commit.before`, installed in that thread's context only): its row
    locks taken and held for the block. Let go as the block ends; what it answered (or raised)
    is in the list then."""
    reached, go = threading.Event(), threading.Event()
    ended: list[Any] = []

    def hold(name: str, context: Any) -> None:
        reached.set()
        assert go.wait(STEP_SECONDS), "never let go"

    def run() -> None:
        with failpoints.install({"db.commit.before": hold}):
            try:
                ended.append(work())
            except Exception as error:
                ended.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert reached.wait(STEP_SECONDS), ended
        yield ended
    finally:
        go.set()
        thread.join(STEP_SECONDS)
    assert ended, "the held work never ended"


def timed_step(engine: OlderEngine, op: str, **arguments: Any) -> tuple[Reply, float]:
    started = time.monotonic()
    reply = engine.step(op, **arguments)
    return reply, time.monotonic() - started


def parts_kept(store: AuditStore, upload: str) -> int:
    with store._db.session(exclusive=False) as db:
        row = db.one(
            "SELECT COALESCE(SUM(LENGTH(data)), 0) AS n FROM store_upload_parts "
            "WHERE upload_id = ?",
            (upload,),
        )
    return 0 if row is None else int(row["n"])


def a_claimed_job(store: AuditStore, claim: str) -> str:
    """A job of `SIDE_ORG` under way, its slice held by `claim` (a row as `create` and `advance`
    leave it; no agent is run: the slices here are kept and given back by hand)."""
    job_id = str(uuid.uuid4())
    until = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    with store._db.session(exclusive=True) as db:
        db.all(
            "INSERT INTO store_jobs (id, org, target, dataset, dataset_sha256, dataset_cases, "
            "config, state, done, total, lines, claim, claimed_until, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, 2, '{}', 'running', 0, 2, '[]', ?, ?, 'user:side', ?)",
            (job_id, SIDE_ORG, '{"digest": "d"}', '{"name": "examples"}', "0" * 64, claim,
             until, datetime.now(UTC).isoformat()),
        )  # fmt: skip
    return job_id


def job_row(store: AuditStore, job_id: str) -> dict[str, Any]:
    with store._db.session(exclusive=False) as db:
        row = db.one("SELECT done, lines, claim FROM store_jobs WHERE id = ?", (job_id,))
    assert row is not None
    return dict(row)


LINE: dict[str, Any] = {"case_sha256": "1" * 64, "outcome": "AUTO"}
HEADER: dict[str, Any] = {"ledger": 1}


def n_begins_upload(n: OlderEngine, org: str, sha256: str) -> str:
    """An upload of `SIZE` bytes begun by release N, its id: this tree's `begin_upload` never
    runs beside 0.4.0 (it leaves the chain's lock in N+2, which runs beside 0.4.1 only)."""
    begun = n.step("begin_upload", org=org, size=SIZE, sha256=sha256)
    assert begun.ok and "answer" in begun.result, begun.error or begun.result
    upload: str = begun.result["answer"]["upload"]
    return upload


def test_release_n_and_n_plus_1_share_the_rows_the_eight_sites_lock(
    db_target: str, tmp_path: Path
) -> None:
    """The side-by-side case of the plan's section 2.5, on Postgres: release N (0.4.0) and this
    tree (N+1) on one database. N+1 holds an upload's row in `add_part` and a job's in `_keep`
    and `_release`, across its round trips: N's `add_part`, `_keep` and `_release` on that row
    are refused at once (`StoreBusy("row")`, or a claim left to expire), never after the lock's
    bound, and the chained writes of another organization, N's and this tree's, finish as with
    nothing held. The other order runs at the same moment too: N's `_keep` holds a job's row to
    its commit while N+1's `_release` of that claim waits for it outside the chain's lock (as
    the server says), then finds the slice kept and gives nothing back. The declared size is
    never passed, and no slice is kept after its claim was given back, by either release. The
    uploads are begun by N: this tree's `begin_upload` and `record_checkpoint` left the chain's
    lock in N+2 (batch 3c), which runs beside 0.4.1 only, never beside 0.4.0."""

    if not db_target.startswith("postgres"):
        pytest.skip("release N's row locks and N+1's waits are Postgres's (SQLite has one writer)")
    release = installed(RELEASE_N)
    evidence = Evidence()
    with AuditStore(db_target) as ours, older_engine(release, tmp_path / "n") as n:
        opened = n.step("open", target=db_target)
        assert opened.ok, opened.error
        agents = AgentStore(ours)
        jobs = JobStore(agents, served=dict, decision_for=lambda *_: None)  # type: ignore[arg-type]

        def other_writes() -> tuple[float, float]:
            """N's chained write (a decision) and this tree's (a hold), another organization's."""
            decided, theirs_s = timed_step(n, "decide", input=AUTOMATED)
            assert decided.ok, decided.error
            started = time.monotonic()
            ours.hold_automation(
                org=OTHER_ORG, agent_id=None, agent_digest=None, reason="other", set_by="t"
            )
            return theirs_s, time.monotonic() - started

        # An upload's row, held by N+1's part: N's part of it refused at once.
        whole = b"a" * 6 + b"b" * 4
        upload = n_begins_upload(n, SIDE_ORG, hashlib.sha256(whole).hexdigest())
        b6 = base64.b64encode(b"b" * 6).decode()
        with paused_at_commit(lambda: agents.add_part(SIDE_ORG, upload, 0, b"a" * 6)) as part:
            theirs, _ = timed_step(n, "add_part", org=SIDE_ORG, upload_id=upload, n=1, data=b6)
            others = other_writes()
        evidence.add(f"N's part beside N+1's held one: {theirs.result or theirs.error}")
        evidence.add(f"another organization's writes, N's and N+1's: {others} s")
        again, _ = timed_step(n, "add_part", org=SIDE_ORG, upload_id=upload, n=1, data=b6)
        evidence.add(f"N+1's part: {part}; N's again: {again.result or again.error}")
        size_held = parts_kept(ours, upload)
        evidence.add(f"the upload's parts kept: {size_held} bytes of {SIZE} declared")
        part_ok = (
            theirs.ok
            and theirs.result.get("wait") == "row"
            and theirs.result["took"] < min(STATEMENT_S, LOCK_S)
            and max(others) < STATEMENT_S
            and isinstance(part[0], dict)
            and part[0]["received"] == 6
            and again.ok
            and again.result.get("status") == 413
            and size_held == 6 <= SIZE
        )

        # Many times at once: N's part and N+1's, each of 6 bytes of 10, N's sent again while
        # busy (as a client does): one kept and the other refused, and never past the size.
        # This loop guards the invariant, not the switch: with N+1's `add_part` under the
        # chain's lock as N's is, it passes too (the held cases above and below show the switch).
        raced: list[str] = []
        for attempt in range(6):
            upload = n_begins_upload(n, SIDE_ORG, hashlib.sha256(whole).hexdigest())
            answers: list[Reply] = []

            def n_sends(upload: str = upload, answers: list[Reply] = answers) -> None:
                for _ in range(50):
                    reply = n.step("add_part", org=SIDE_ORG, upload_id=upload, n=1, data=b6)
                    answers.append(reply)
                    if not (reply.ok and reply.result.get("wait") == "row"):
                        return

            thread = threading.Thread(target=n_sends, daemon=True)
            thread.start()
            try:
                mine: Any = agents.add_part(SIDE_ORG, upload, 0, b"a" * 6)
            except StoreError as refused:
                mine = refused.status
            thread.join(STEP_SECONDS)
            last = answers[-1].result if answers and answers[-1].ok else None
            outcomes = sorted(
                [
                    "kept" if isinstance(mine, dict) else str(mine),
                    "kept" if last and "answer" in last else str(last and last.get("status")),
                ]
            )
            raced.append(f"{attempt}: {outcomes}, {parts_kept(ours, upload)} bytes")
            part_ok = part_ok and outcomes == ["413", "kept"] and parts_kept(ours, upload) == 6
            agents.finish_upload(SIDE_ORG, upload)
        evidence.add("N and N+1 at once: " + "; ".join(raced))

        # A job's row held by N+1's `_keep`: N's `_release` of that claim is refused at once and
        # leaves the claim to expire; N+1's slice is kept, and N's release after it does nothing.
        job_id = a_claimed_job(ours, "c1")
        one = store_jobs._Whole([LINE], HEADER, [1], ["case"])
        with paused_at_commit(lambda: jobs._keep(SIDE_ORG, job_id, "c1", 0, one, {})) as kept:
            released, released_s = timed_step(
                n, "job_release", org=SIDE_ORG, job_id=job_id, claim="c1"
            )
            others = other_writes()
        after_keep = job_row(ours, job_id)
        late, _ = timed_step(n, "job_release", org=SIDE_ORG, job_id=job_id, claim="c1")
        evidence.add(
            f"N's release beside N+1's held keep: {released.result or released.error} "
            f"({released_s:.3f} s); others {others}; N+1's keep {kept[0]}; "
            f"the job {after_keep}; N's release after: {late.result or late.error}"
        )
        keep_ok = (
            released.ok
            and released.result["took"] < min(STATEMENT_S, LOCK_S)
            and max(others) < STATEMENT_S
            and kept[0][0] is True
            and after_keep["done"] == 1
            and after_keep["claim"] is None
            and late.ok
            and job_row(ours, job_id) == after_keep
        )

        # A job's row held by N+1's `_release`: N's `_keep` under that claim is refused at once;
        # sent again once the claim was given back, it keeps nothing.
        job_id = a_claimed_job(ours, "c2")
        with paused_at_commit(lambda: jobs._release(SIDE_ORG, job_id, "c2")):
            busy, _ = timed_step(
                n, "job_keep", org=SIDE_ORG, job_id=job_id, claim="c2", done=0, line=LINE,
                header=HEADER,
            )  # fmt: skip
            others = other_writes()
        given_back = job_row(ours, job_id)
        after, _ = timed_step(
            n, "job_keep", org=SIDE_ORG, job_id=job_id, claim="c2", done=0, line=LINE,
            header=HEADER,
        )  # fmt: skip
        evidence.add(
            f"N's keep beside N+1's held release: {busy.result or busy.error}; others {others}; "
            f"the job {given_back}; N's keep after: {after.result or after.error}; "
            f"the job {job_row(ours, job_id)}"
        )
        release_ok = (
            busy.ok
            and busy.result.get("wait") == "row"
            and busy.result["took"] < min(STATEMENT_S, LOCK_S)
            and max(others) < STATEMENT_S
            and given_back["claim"] is None
            and given_back["done"] == 0
            and after.ok
            and after.result.get("answer") == {"kept": False}
            and job_row(ours, job_id)["done"] == 0
        )

        # N's slice given back first, N+1's kept after it under the claim it had: not kept.
        job_id = a_claimed_job(ours, "c3")
        first, _ = timed_step(n, "job_release", org=SIDE_ORG, job_id=job_id, claim="c3")
        late_keep = jobs._keep(SIDE_ORG, job_id, "c3", 0, one, {})
        evidence.add(f"N gave c3 back ({first.summary()}), N+1's keep after: {late_keep[0]}")
        release_ok = release_ok and first.ok and late_keep[0] is False
        release_ok = release_ok and job_row(ours, job_id)["done"] == 0

        # The other order, at the same moment: N's `_keep` holds the job's row (`NOWAIT`, under
        # the chain's lock) to its commit, and N+1's `_release` of that claim, holding no lock
        # of the chain's, waits for it (as the server says), then finds the slice kept and the
        # claim gone, and gives nothing back.
        job_id = a_claimed_job(ours, "c4")
        n_kept: list[tuple[Reply, float]] = []
        keep_c4 = functools.partial(
            timed_step, n, "job_keep", org=SIDE_ORG, job_id=job_id, claim="c4", done=0,
            line=LINE, header=HEADER, hold_s=N_HOLD_S,
        )  # fmt: skip
        n_side = threading.Thread(target=lambda: n_kept.append(keep_c4()), daemon=True)
        n_side.start()
        n_held = until(lambda: row_locks_held(db_target, "store_jobs") > 0 or not n_side.is_alive())
        released_late: list[Any] = []

        def n_plus_1_releases() -> None:
            started = time.monotonic()
            try:
                jobs._release(SIDE_ORG, job_id, "c4")
                released_late.append(None)
            except Exception as error:
                released_late.append(error)
            released_late.append(time.monotonic() - started)

        ours_side = threading.Thread(target=n_plus_1_releases, daemon=True)
        ours_side.start()
        waited = until(lambda: waiters(db_target, "store_jobs") > 0 or not ours_side.is_alive())
        n_side.join(STEP_SECONDS)
        ours_side.join(STEP_SECONDS)
        (n_reply, _), row = n_kept[0], job_row(ours, job_id)
        evidence.add(
            f"N's keep holding c4 ({n_reply.result or n_reply.error}), N held the row: {n_held}, "
            f"N+1's release waited for it: {waited}, and answered {released_late}; the job {row}"
        )
        other_order_ok = (
            n_held
            and waited
            and n_reply.ok
            and n_reply.result.get("answer") == {"kept": True}
            and released_late[:1] == [None]
            and row["done"] == 1
            and row["claim"] is None
        )
        verified = ours.verify()
        evidence.add(f"the chain, verified by this tree: {verified}")
    assert part_ok and keep_ok and release_ok and other_order_ok and verified["ok"] is True, (
        f"{RELEASE_N} (release N) beside this tree:\n{evidence}"
    )


def chain_held(url: str, lock_key: int) -> bool:
    """Whether a backend holds the chain's lock (`pg_advisory_xact_lock(lock_key)`, granted)."""
    with psycopg.connect(url, autocommit=True) as connection:
        row = connection.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
            f"AND {THIS_DATABASE} "
            "AND classid::bigint = %s AND objid::bigint = %s AND objsubid = 1",
            ((lock_key >> 32) & 0xFFFFFFFF, lock_key & 0xFFFFFFFF),
        ).fetchone()
    return row is not None and int(row[0]) > 0


def seen_waiting(url: str, lock_key: int, thread: threading.Thread) -> bool:
    """Whether a backend was seen waiting for the chain's lock while `thread` ran (asked until
    it ends, or for the lock's bound)."""
    seen: list[int] = []

    def waiting() -> bool:
        if chain_waiters(url, lock_key) > 0:
            seen.append(1)
        return bool(seen) or not thread.is_alive()

    until(waiting)
    return bool(seen)


# -- release N+1 beside release N+2: the two sites of batch 3c ---------------------------------

# Release N+1 of batch 3c (notes/plans/e3-completion.md): `begin_upload` and `record_checkpoint`
# under the chain's lock, each alone with a name it only tries (`retried_alone`); this tree,
# N+2, takes the same names waiting, outside the chain's lock.
RELEASE_N_PLUS_1 = "0.4.1"
# How long this tree's session holds its name in the case where 0.4.1 is refused and tries
# again: well inside the half of the lock's bound 0.4.1 tries for.
OURS_HOLD_S = 1.0


def name_waiters(url: str, lock_key: int, name: str) -> int:
    """Backends waiting for the advisory lock of `name` (`_alone_keys`): never 0.4.1's, which
    only tries it."""
    first, second = (key & 0xFFFFFFFF for key in db_module._alone_keys(lock_key, name))
    with psycopg.connect(url, autocommit=True) as connection:
        row = connection.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            f"AND {THIS_DATABASE} "
            "AND classid::bigint = %s AND objid::bigint = %s AND objsubid = 2",
            (first, second),
        ).fetchone()
    assert row is not None
    return int(row[0])


def no_waiter_meanwhile(
    url: str, lock_key: int, name: str, thread: threading.Thread, seconds: float
) -> bool:
    """Whether, for `seconds` or until `thread` ends, no backend was seen waiting for the
    chain's lock or for `name`: a release that holds the chain's lock and only tries the name
    never waits for it."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and thread.is_alive():
        if chain_waiters(url, lock_key) or name_waiters(url, lock_key, name):
            return False
        time.sleep(0.01)
    return True


def chained_elsewhere(ours: AuditStore) -> float:
    """Another organization's chained write by this tree, timed."""
    started = time.monotonic()
    ours.hold_automation(org=OTHER_ORG, agent_id=None, agent_digest=None, reason="o", set_by="t")
    return time.monotonic() - started


def on_a_thread(work: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    ended: list[Any] = []

    def run() -> None:
        try:
            ended.append(work())
        except Exception as error:
            ended.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, ended


@contextmanager
def held_at_insert(work: Callable[[], Any]) -> Iterator[list[Any]]:
    """`work` run on a thread of its own and held just before its insert of the day's row
    leaves (`db.statement.before`, in that thread's context only): this tree's day's name held
    for the block, outside the chain's lock. Let go as the block ends."""
    reached, go = threading.Event(), threading.Event()
    ended: list[Any] = []

    def hold(name: str, context: Any) -> None:
        sql = str(context.get("sql", ""))
        if sql.startswith("INSERT INTO checkpoint_statements") and not reached.is_set():
            reached.set()
            assert go.wait(STEP_SECONDS), "never let go"

    def run() -> None:
        with failpoints.install({"db.statement.before": hold}):
            try:
                ended.append(work())
            except Exception as error:
                ended.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert reached.wait(STEP_SECONDS), ended
        yield ended
    finally:
        go.set()
        thread.join(STEP_SECONDS)
    assert ended, "the held work never ended"


def busy_row(reply: Reply) -> bool:
    """0.4.1 refused, the name still held after its half of the lock's bound of tries."""
    return reply.ok and reply.result.get("refused") == "StoreBusy" and reply.result["wait"] == "row"


def uploads_begun_side_by_side(
    n1: OlderEngine, ours: AuditStore, url: str, evidence: Evidence
) -> bool:
    """0.4.1 and this tree beginning uploads for one organization at once never pass its bound
    of uploads under way (`MAX_PENDING_UPLOADS`): both are alone with `store_uploads:<org>`,
    0.4.1 under the chain's lock trying it, this tree outside it waiting for it. With one short
    of the bound under way: this tree's begin held at its commit (its name held), 0.4.1's is
    refused at once and tried again, never seen waiting (for the name or the chain's lock),
    another organization's chained write running meanwhile, and once let go counts this tree's
    upload and is refused (429; or, the name held past its tries, `StoreBusy("row")`); 0.4.1's
    held at its commit (both locks held), this tree's waits for the name, as the server says,
    never for the chain's lock, then is refused (429); begun at the same moment, many times,
    the count never passes the bound."""
    agents = AgentStore(ours)
    lock_key: int = ours._db.lock_key  # type: ignore[attr-defined]
    sha = "c" * 64

    def an_org(pending: int) -> str:
        org = f"org-begin-{uuid.uuid4().hex[:8]}"
        for _ in range(pending):
            agents.begin_upload(org, by="user:side", size=SIZE, sha256=sha)
        return org

    def under_way(org: str) -> int:
        with ours._db.session(exclusive=False) as db:
            row = db.one("SELECT COUNT(*) AS n FROM store_uploads WHERE org = ?", (org,))
        return 0 if row is None else int(row["n"])

    def n1_begins(org: str, hold_s: float = 0.0) -> tuple[threading.Thread, list[Any]]:
        return on_a_thread(
            lambda: n1.step("begin_upload", org=org, size=SIZE, sha256=sha, hold_s=hold_s)
        )

    def refused_429(reply: Any) -> bool:
        if isinstance(reply, Reply):
            return reply.ok and reply.result.get("status") == 429
        return isinstance(reply, StoreError) and reply.status == 429

    def begin_ours(org: str) -> Any:
        try:
            return agents.begin_upload(org, by="user:side", size=SIZE, sha256=sha)
        except StoreError as refused:
            return refused

    # This tree's begin held at its commit (its name held, not the chain's lock): 0.4.1's is
    # refused and tries again, never waiting, and counts this tree's upload once let go.
    org = an_org(MAX_PENDING_UPLOADS - 1)
    name = f"store_uploads:{org}"
    with paused_at_commit(lambda: begin_ours(org)) as mine:
        thread, theirs = n1_begins(org)
        others_s = chained_elsewhere(ours)
        quiet = no_waiter_meanwhile(url, lock_key, name, thread, OURS_HOLD_S)
    thread.join(STEP_SECONDS)
    first = under_way(org)
    (reply,) = theirs
    evidence.add(
        f"N+1's begin beside N+2's held one: no waiter {quiet}, another organization's write "
        f"{others_s:.3f} s, N+1's {reply.result or reply.error}; N+2's {mine}; "
        f"{first} under way of {MAX_PENDING_UPLOADS}"
    )
    ok = quiet and others_s < STATEMENT_S and isinstance(mine[0], dict)
    ok = ok and (refused_429(reply) or busy_row(reply)) and first == MAX_PENDING_UPLOADS

    # 0.4.1's begin held at its commit (the chain's lock and the name held): this tree's waits
    # for the name, outside the chain's lock, then is refused.
    org = an_org(MAX_PENDING_UPLOADS - 1)
    name = f"store_uploads:{org}"
    thread, theirs = n1_begins(org, hold_s=N_HOLD_S)
    n1_held = until(lambda: chain_held(url, lock_key) or not thread.is_alive())
    ours_side, ended = on_a_thread(lambda: begin_ours(org))
    waited = until(lambda: name_waiters(url, lock_key, name) > 0 or not ours_side.is_alive())
    not_chain = chain_waiters(url, lock_key) == 0
    thread.join(STEP_SECONDS)
    ours_side.join(STEP_SECONDS)
    second = under_way(org)
    evidence.add(
        f"N+2's begin beside N+1's held one: N+1 held {n1_held}, N+2 waited for the name "
        f"{waited} and not the chain's lock {not_chain}, N+1's "
        f"{theirs[0].result or theirs[0].error}, N+2's {ended}; {second} under way"
    )
    ok = ok and n1_held and waited and not_chain and theirs[0].ok and "answer" in theirs[0].result
    ok = ok and refused_429(ended[0]) and second == MAX_PENDING_UPLOADS

    # Many times at the same moment, one short of the bound: never past it.
    raced: list[int] = []
    for _ in range(6):
        org = an_org(MAX_PENDING_UPLOADS - 1)
        thread, theirs = n1_begins(org)
        begin_ours(org)
        thread.join(STEP_SECONDS)
        raced.append(under_way(org))
    evidence.add(f"N+1 and N+2 beginning at once, under way each time: {raced}")
    return ok and all(count == MAX_PENDING_UPLOADS for count in raced)


def raw_key(key: Ed25519PrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    ).hex()


def days_signed_side_by_side(
    n1: OlderEngine, ours: AuditStore, url: str, evidence: Evidence
) -> bool:
    """0.4.1's `record_checkpoint` and this tree's for one new day, with different keys (a key
    rotated while the cron and `mendari checkpoint` run): both are alone with
    `checkpoint_statements:<day>`, 0.4.1 under the chain's lock trying it, this tree outside it,
    taking it before its insert. This tree's held at its insert: 0.4.1's is refused and tries
    again, never seen waiting (for the name or the chain's lock), another organization's
    chained write running meanwhile, and once let go replaces the day's row with its own key's
    statement; 0.4.1's held at its insert (both locks held): this tree's waits for the name, as
    the server says, never for the chain's lock, then replaces it. Many times at once: neither
    says the chain broke, and neither is refused its statement (0.4.1 may give up as busy, the
    name held past its tries, which says nothing of the chain)."""
    lock_key: int = ours._db.lock_key  # type: ignore[attr-defined]
    theirs_key, our_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    theirs_hex = raw_key(theirs_key)

    def new_day() -> str:
        """The day's row removed, so that the day is new to both; the day's name."""
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute("DELETE FROM checkpoint_statements")
        return f"checkpoint_statements:{clock.today().isoformat()}"

    def ours_signs() -> Any:
        return ours.record_checkpoint(signer=our_key)

    def ours_fine(answer: Any) -> bool:
        return (
            isinstance(answer, dict)
            and answer["ok"] is True
            and answer["signed"] is not None
            and "statement_refused" not in answer
        )

    def theirs_fine(reply: Reply, *, may_be_busy: bool) -> bool:
        if may_be_busy and busy_row(reply):
            return True
        answer = reply.result.get("answer") if reply.ok else None
        return (
            isinstance(answer, dict)
            and answer["ok"] is True
            and answer["signed"] is True
            and answer["refused"] is None
        )

    def kept_by() -> str | None:
        (row,) = ours.statements(until="9999-12-31", limit=1)
        key: str | None = row["statement"].get("key_id")
        return key

    ours_id = checkpoint.key_id(our_key.public_key())
    theirs_id = checkpoint.key_id(theirs_key.public_key())

    # This tree's held at its insert (the day's name held, not the chain's lock).
    name = new_day()
    with held_at_insert(ours_signs) as mine:
        thread, theirs = on_a_thread(lambda: n1.step("record_checkpoint", key=theirs_hex))
        others_s = chained_elsewhere(ours)
        quiet = no_waiter_meanwhile(url, lock_key, name, thread, OURS_HOLD_S)
    thread.join(STEP_SECONDS)
    (reply,) = theirs
    first_kept = kept_by()
    evidence.add(
        f"N+1's day beside N+2's held one: no waiter {quiet}, another organization's write "
        f"{others_s:.3f} s, N+1's {reply.result or reply.error}, N+2's {mine}; kept by "
        f"{'N+1' if first_kept == theirs_id else 'N+2' if first_kept == ours_id else first_kept}"
    )
    ok = quiet and others_s < STATEMENT_S and ours_fine(mine[0])
    ok = ok and theirs_fine(reply, may_be_busy=True)
    ok = ok and first_kept == (ours_id if busy_row(reply) else theirs_id)

    # 0.4.1's held at its insert (the chain's lock and the day's name held): this tree's waits
    # for the name, outside the chain's lock, then replaces the row with its own statement.
    name = new_day()
    thread, theirs = on_a_thread(
        lambda: n1.step("record_checkpoint", key=theirs_hex, hold_s=N_HOLD_S)
    )
    n1_held = until(lambda: chain_held(url, lock_key) or not thread.is_alive())
    ours_side, ended = on_a_thread(ours_signs)
    waited = until(lambda: name_waiters(url, lock_key, name) > 0 or not ours_side.is_alive())
    not_chain = chain_waiters(url, lock_key) == 0
    thread.join(STEP_SECONDS)
    ours_side.join(STEP_SECONDS)
    (reply,) = theirs
    second_kept = kept_by()
    evidence.add(
        f"N+2's day beside N+1's held one: N+1 held {n1_held}, N+2 waited for the name {waited} "
        f"and not the chain's lock {not_chain}, N+1's {reply.result or reply.error}, N+2's "
        f"{ended}; kept by {'N+2' if second_kept == ours_id else second_kept}"
    )
    ok = ok and n1_held and waited and not_chain and theirs_fine(reply, may_be_busy=False)
    ok = ok and ours_fine(ended[0]) and second_kept == ours_id

    # Many times at the same moment, the day new each time.
    raced: list[str] = []
    for _ in range(6):
        new_day()
        thread, theirs = on_a_thread(lambda: n1.step("record_checkpoint", key=theirs_hex))
        answer: Any
        try:
            answer = ours_signs()
        except Exception as error:
            answer = error
        thread.join(STEP_SECONDS)
        (reply,) = theirs
        fine = ours_fine(answer) and theirs_fine(reply, may_be_busy=True)
        raced.append(f"{fine}: N+1 {reply.result or reply.error}")
        ok = ok and fine
    evidence.add("N+1 and N+2 signing one new day at once: " + "; ".join(raced))
    return ok


def test_release_n_plus_1_and_n_plus_2_share_the_names_of_the_two_sites(
    db_target: str, tmp_path: Path
) -> None:
    """Batch 3c's side-by-side case, on Postgres: 0.4.1 (N+1) and this tree (N+2) on one
    database, beginning uploads for one organization and signing one day's checkpoint at once
    (`uploads_begun_side_by_side`, `days_signed_side_by_side`). 0.4.1 takes the chain's lock
    and only tries each name, this tree waits for the name outside the chain's lock: neither
    ever waits holding the chain's lock, the bound of uploads under way is never passed, two
    signers of a day never break the chain, and the chain verifies with both releases."""
    if not db_target.startswith("postgres"):
        pytest.skip("N+1's try of a name and N+2's wait for it are Postgres's (SQLite: one writer)")
    release = installed(RELEASE_N_PLUS_1)
    evidence = Evidence()
    with AuditStore(db_target) as ours, older_engine(release, tmp_path / "n1") as n1:
        opened = n1.step("open", target=db_target)
        assert opened.ok, opened.error
        decided = n1.step("decide", input=AUTOMATED)
        assert decided.ok, decided.error  # a chain with events to sign
        begun_ok = uploads_begun_side_by_side(n1, ours, db_target, evidence)
        signed_ok = days_signed_side_by_side(n1, ours, db_target, evidence)
        verified = ours.verify()
        theirs = n1.step("verify")
        evidence.add(f"the chain, verified by this tree: {verified}; by N+1: {theirs.summary()}")
    assert (
        begun_ok
        and signed_ok
        and verified["ok"] is True
        and theirs.ok
        and theirs.result["ok"] is True
    ), f"{RELEASE_N_PLUS_1} (release N+1) beside this tree (N+2):\n{evidence}"


# An old nonce's time: far past twice the skew, so either release forgets it.
OLD_NONCE_AT = "2026-01-01T00:00:00.000+00:00"


def plant_old_nonces(url: str, site: str, count: int) -> None:
    with psycopg.connect(url, autocommit=True) as connection:
        for _ in range(count):
            connection.execute(
                "INSERT INTO hub_site_nonces (site, nonce, created_at) VALUES (%s, %s, %s)",
                (site, uuid.uuid4().hex, OLD_NONCE_AT),
            )


def old_nonces(url: str, *, free: bool = False) -> int:
    """The old nonces the database holds; `free`: those no transaction holds a lock of."""
    locked = " FOR UPDATE SKIP LOCKED" if free else ""
    with psycopg.connect(url) as connection:
        rows = connection.execute(
            f"SELECT nonce FROM hub_site_nonces WHERE created_at = %s{locked}", (OLD_NONCE_AT,)
        ).fetchall()
        connection.rollback()
    return len(rows)


def test_release_n_plus_1_and_this_tree_forget_a_sites_old_nonces_side_by_side(
    db_target: str, registry: Registry, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Batch 6's side-by-side case, on Postgres: 0.4.1 deletes every old nonce in a site
    record's session, under the chain's lock (`DELETE FROM hub_site_nonces WHERE created_at <
    ?`); this tree forgets them after its record's session, outside the lock
    (`SiteStore._forget_nonces`). This tree's forgetting stopped after its opening (its delete
    and `COMMIT` not yet sent) holds no row: 0.4.1's withdrawal, which deletes the same rows,
    runs as with nothing held (seen failing with the opening's `FOR UPDATE SKIP LOCKED`: 0.4.1
    waited under the chain's lock). 0.4.1's withdrawal held with its delete done (the rows and
    the chain's lock held): this tree's forgetting passes over them at once, never waiting,
    and fails nothing. The registry's chain verifies after both."""
    if not db_target.startswith("postgres"):
        pytest.skip("row locks held across releases are Postgres's (SQLite: one writer)")
    release = installed(RELEASE_N_PLUS_1)
    evidence = Evidence()
    assert registry.publish().status_code == 201
    site = _site(registry, tmp_path)
    first = _post(registry, _request(site))
    second = _post(registry, _request(site, commitment=site.commitment(b"another set")))
    assert first.status_code == second.status_code == 201, (first.text, second.text)
    tickets = [first.json()["ticket"]["id"], second.json()["ticket"]["id"]]

    def withdrawal(ticket: str) -> dict[str, Any]:
        return site.sign(site_signing.TICKET_WITHDRAWAL, {"ticket": ticket})

    with older_engine(release, tmp_path / "n1") as n1:
        # This tree's forgetting stopped after its opening: 0.4.1's withdrawal deletes the same
        # old nonces under the chain's lock, and waits for nothing.
        plant_old_nonces(db_target, site.id, 3)
        with paused_at_commit(registry.operator._forget_nonces) as ours_ended:
            theirs, theirs_s = timed_step(
                n1,
                "withdraw_ticket",
                target=db_target,
                ticket_id=tickets[0],
                record=withdrawal(tickets[0]),
            )
        evidence.add(
            "0.4.1's withdrawal beside this tree's stopped forgetting: "
            f"{theirs.result or theirs.error} in {theirs_s:.2f} s; this tree's forgetting "
            f"ended {ours_ended}; old nonces left {old_nonces(db_target)}"
        )
        beside_stopped = (
            theirs.ok
            and theirs.result.get("answer") == "withdrawn"
            and theirs.result["took"] < LOCK_S / 2
            and ours_ended == [None]
            and old_nonces(db_target) == 0
        )
        # 0.4.1's withdrawal held with its delete done: this tree's forgetting passes over the
        # rows it holds, at once.
        plant_old_nonces(db_target, site.id, 3)
        thread, held_ended = on_a_thread(
            lambda: n1.step(
                "withdraw_ticket",
                target=db_target,
                ticket_id=tickets[1],
                record=withdrawal(tickets[1]),
                hold_s=N_HOLD_S,
            )
        )
        held = until(lambda: old_nonces(db_target, free=True) == 0)
        started = time.monotonic()
        registry.operator._forget_nonces()
        ours_s = time.monotonic() - started
        left_meanwhile = old_nonces(db_target)
        thread.join(STEP_SECONDS)
        evidence.add(
            f"this tree's forgetting beside 0.4.1's held delete (held: {held}): {ours_s:.2f} s, "
            f"{left_meanwhile} old nonces left meanwhile; 0.4.1's withdrawal "
            f"{[getattr(reply, 'result', None) or reply for reply in held_ended]}"
        )
        beside_held = (
            held
            and ours_s < N_HOLD_S / 2
            and left_meanwhile == 3  # 0.4.1's, uncommitted then: passed over, never waited for
            and len(held_ended) == 1
            and held_ended[0].ok
            and held_ended[0].result.get("answer") == "withdrawn"
            and old_nonces(db_target) == 0
        )
    not_forgotten = [r.getMessage() for r in caplog.records if "not forgotten" in r.getMessage()]
    verified = registry.operator.verify()
    evidence.add(f"forgettings that failed: {not_forgotten}; the registry's chain: {verified}")
    assert beside_stopped and beside_held and not not_forgotten and verified["ok"] is True, (
        f"{RELEASE_N_PLUS_1} beside this tree, a site's old nonces:\n{evidence}"
    )
