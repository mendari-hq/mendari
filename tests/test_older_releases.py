# SPDX-License-Identifier: Apache-2.0
"""The released 0.1.2, 0.2.0, 0.2.1, 0.2.2, 0.3.0, 0.3.1, 0.3.2, 0.3.3, 0.4.0, 0.4.1,
0.4.2, 0.5.0 and 0.5.1, installed from PyPI, against this tree on SQLite and Postgres (ADR-0028,
point 5): what the database accepts from a release at an older mark once this tree has moved it
forward, and that a release at this tree's mark shares it with this tree. `uv run pytest -m
older`: they need the network the first time and take minutes, so they are kept out of the
default run, and CI runs them in a job of their own (`older-releases`). What 0.3.1 and this tree
make of an agent digest (ADR-0034) is `tests/test_older_digest.py`.

A release at an older mark (0.1.2 and 0.2.0 write `mendari-engine/1`, 0.2.1 and 0.2.2 write
`mendari-engine/2`, 0.3.0 to 0.3.3 write `mendari-engine/3`, 0.4.0 to 0.4.2 `mendari-engine/4`;
`Release.mark`):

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

A release at this tree's engine mark (`AT_THIS_MARK`: 0.5.0 and 0.5.1 at `/5`):

- **Both ways.** This tree's named step finds nothing to do on a database the release made and
  writes nothing, and the two then write to it in turn, as an upgrade that rolls out and a
  return to the release do: an engine of each, and the release's running server beside this
  tree. Each decides, resolves a review the other left and asks for an action on it; the
  release started again after this tree has written opens the database and decides; the chain
  verifies with both.

The registry's log raises its mark to `mendari-registry/4` (`tests/test_older_registry.py`).
The nonce table stays the same across the upgrade:

- **A site's old nonces, 0.4.1 beside this tree** (E3 batch 6; Postgres): 0.4.1 deletes every
  old nonce in a site record's session, under the chain's lock; this tree forgets them after
  its record's session, outside it. Its forgetting stopped after its opening holds nothing
  0.4.1's withdrawal waits for, and 0.4.1's held delete is passed over, never waited for.

The engines of 0.4.0 and 0.4.1 ran beside the ones after them while the mark was `/4`, and their
side-by-side cases (batches 3b and 3c, notes/plans/e3-completion.md) were held here until it rose:
0.4.0 and 0.4.1 now refuse the database this tree opens, so no such pair can serve.

The database is moved forward by `tests/support/older.py`'s `step`: this tree's own way
(`bring_to_current`), or, with `MENDARI_OLDER_STEP=mark`, the marks raised by hand, as the
ADR's reviewers showed what `main` does. A release at this tree's mark meets this tree's own
way only, since raising its mark by hand would fence it as it fences a release at an older one.
Each scenario records what it saw and asserts once, so a failure reports every number. The
messages decided on are synthetic."""

from __future__ import annotations

import functools
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest

from mendari import AuditStore, Decision, load_agent
from mendari.core import failpoints
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.spec import Outcome
from mendari.hub import site_signing
from mendari.hub.registry import RegistryStore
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
from tests.support.released import contents
from tests.test_held_texts import LETTER, held, writing
from tests.test_registry_migration import as_released
from tests.test_site_tickets import _post, _request, _site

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


# -- the site's nonces across the registry migration --------------------------------------------

NONCE_WRITER = "0.4.1"
LOCK_S = 5.0  # the lock's bound
N_HOLD_S = 1.5  # how long 0.4.1's withdrawal holds what it deleted


def until(seen: Callable[[], bool], seconds: float = LOCK_S) -> bool:
    """Whether `seen` came true within `seconds`, asked every 10 ms."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if seen():
            return True
        time.sleep(0.01)
    return False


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


def test_0_4_1_and_this_tree_forget_a_sites_old_nonces_side_by_side(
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
    release = installed(NONCE_WRITER)
    evidence = Evidence()
    assert registry.publish().status_code == 201
    site = _site(registry, tmp_path)
    first = _post(registry, _request(site))
    second = _post(registry, _request(site, commitment=site.commitment(b"another set")))
    assert first.status_code == second.status_code == 201, (first.text, second.text)
    third = _post(registry, _request(site, commitment=site.commitment(b"a third set")))
    assert third.status_code == 201
    tickets = [answer.json()["ticket"]["id"] for answer in (first, second, third)]
    # Exercise the unchanged, unchained housekeeping code on /3's tables while 0.4.1
    # can still write to the chain. After the migration even its withdrawal must roll back.
    as_released(registry.operator, db_target)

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
        with RegistryStore(db_target, migrate=True) as migrated:
            assert migrated.migrated == (3, 4)
        plant_old_nonces(db_target, site.id, 3)
        before = contents(db_target)
        refused = n1.step(
            "withdraw_ticket", target=db_target, ticket_id=tickets[2], record=withdrawal(tickets[2])
        )
        assert refused.error_type == "WriterFenced", refused
        assert contents(db_target) == before and old_nonces(db_target) == 3
    not_forgotten = [r.getMessage() for r in caplog.records if "not forgotten" in r.getMessage()]
    verified = registry.operator.verify()
    evidence.add(f"forgettings that failed: {not_forgotten}; the registry's chain: {verified}")
    assert beside_stopped and beside_held and not not_forgotten and verified["ok"] is True, (
        f"{NONCE_WRITER} beside this tree, a site's old nonces:\n{evidence}"
    )
