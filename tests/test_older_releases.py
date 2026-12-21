# SPDX-License-Identifier: Apache-2.0
"""The latest published release (`tests/support/older.py`'s `LATEST`), installed from PyPI,
against this tree on SQLite and Postgres (ADR-0028, point 5, and its note of 2026-12-15: the
latest release alone, never an earlier one). `uv run pytest -m older`: they need the network the
first time, so they are kept out of the default run, and CI runs them in a job of their own
(`older-releases`). What the release and this tree make of an agent digest (ADR-0034) is
`tests/test_older_digest.py`, and the registry between them `tests/test_older_registry.py`.

Where the release writes this tree's engine mark, the two share the database:

- **Both ways.** This tree's named step finds nothing to do on a database the release made and
  writes nothing, and the two then write to it in turn, as an upgrade that rolls out and a
  return to the release do: an engine of each, and the release's running server beside this
  tree. Each decides, resolves a review the other left and asks for an action on it; the
  release started again after this tree has written opens the database and decides; the chain
  verifies with both.

Where it writes an older one, it is fenced:

- **Started after the migration.** An older engine that opens the database afterwards refuses
  it, and so do its read-only commands, and none of them writes anything.
- **Running through the migration.** An older engine that opened the database before, and is
  still running, decides, resolves a review and asks for an action afterwards: each fails, the
  chain accepts none of its events, nothing of a refused transaction is left in any table, and
  the chain verifies with this tree. The same for an older release's running server, whose
  decide, review and action routes write nothing.
- **A newer engine and an older store.** This tree writes nothing to a database an older
  release made until the named migration has run, and writes once it has.

`is_fenced` says which of the two a run meets, and the other's scenarios are skipped by name
(`tests/test_older_releases_rule.py` holds that one set always runs); the registry's mark is
asked apart, in `tests/test_older_registry.py`. 0.6.0 writes this tree's
mark, `mendari-engine/6`, so no released engine is fenced until the mark next rises: the fence is
held meanwhile on stores made here as earlier releases made them (`tests/test_migrate.py`,
`tests/test_writer_fence.py`).

The database is moved forward by `tests/support/older.py`'s `step`: this tree's own way
(`bring_to_current`), or, with `MENDARI_OLDER_STEP=mark`, the marks raised by hand, as the
ADR's reviewers showed what `main` does. A release at this tree's mark meets this tree's own
way only, since raising its mark by hand would fence it as it fences a release at an older one.
Each scenario records what it saw and asserts once, so a failure reports every number. The
messages decided on are synthetic."""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore, Decision, load_agent
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.spec import Outcome
from mendari.server.app import create_app
from tests.conftest import DEMO_AGENT_DIR, TRIAGE_DIR, message, releasing
from tests.support.older import (
    DEMO_AGENT,
    LATEST,
    Evidence,
    Installed,
    OlderEngine,
    Reply,
    Snapshot,
    bring_to_current,
    current_command,
    install,
    is_fenced,
    older_command,
    older_engine,
    older_server,
    review_status,
    snapshot,
    step,
    verify_with_current,
)

pytestmark = pytest.mark.older

fenced = pytest.mark.skipif(
    not is_fenced(LATEST.mark, ENGINE_SCHEMA.mark),
    reason=f"{LATEST.version} writes this tree's engine mark: no released engine to fence yet",
)
sharing = pytest.mark.skipif(
    is_fenced(LATEST.mark, ENGINE_SCHEMA.mark),
    reason=f"{LATEST.version} writes an older engine mark: it cannot share this tree's database",
)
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
def installed() -> Installed:
    return install(LATEST)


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
    assert snapshot(target).marks["mendari-engine"] == LATEST.mark
    return str(pending.result["id"])


def described(state: Snapshot) -> str:
    marks = ", ".join(mark for mark in state.marks.values() if mark) or "no mark"
    return f"{marks}; {state.events} events"


def refused_as_newer(reply: Reply) -> bool:
    """An older release's refusal of a database a newer Mendari marked (`core/db.py`)."""
    return not reply.ok and "made by a newer Mendari" in (reply.error_message or "")


# -- started after the migration ----------------------------------------------------------------


@fenced
def test_an_older_engine_started_after_the_migration_refuses_the_database(
    db_target: str, tmp_path: Path
) -> None:
    """The database the older release made, moved forward; then that release starts on it: its
    engine refuses it when it opens it, its read-only commands too (`audit verify`, `audit
    export`), each with its message for a newer schema, and nothing is written."""
    release = installed()
    with older_engine(release, tmp_path / "before") as engine:
        history(engine, db_target)
    how = step(db_target)
    moved = snapshot(db_target)
    evidence = Evidence()
    evidence.add(f"{how}: {described(moved)}")
    with older_engine(release, tmp_path / "after") as engine:
        opened = engine.step("open", target=db_target)
        evidence.add(f"{LATEST.version} {opened.summary()}")
        if opened.ok:
            decided = engine.step("decide", input=AUTOMATED)
            evidence.add(f"{LATEST.version} {decided.summary()}")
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
        evidence.add(f"{LATEST.version} mendari {name}: exit {done.returncode}: {said}")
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
    ), f"{LATEST.version}, started after the database was moved forward:\n{evidence}"


# -- running through the migration ---------------------------------------------------------------


@fenced
def test_an_older_engine_running_through_the_migration_writes_nothing_after_it(
    db_target: str, tmp_path: Path
) -> None:
    """The older engine opens the database first and records decisions; this tree moves the
    database forward while that engine is still running; then the engine decides, resolves the
    review it made and asks for an action. Each fails; the chain accepts 0 events from it;
    no table holds anything of the refused transactions; the chain verifies with this tree."""
    release = installed()
    evidence = Evidence()
    with older_engine(release, tmp_path / "engine") as engine:
        pending = history(engine, db_target)
        made = snapshot(db_target)
        seen = engine.step("verify")
        # What this file reads of the database is what the engine itself reads.
        assert seen.ok and (seen.result["events"], seen.result["head"]) == (made.events, made.head)
        how = step(db_target)
        moved = snapshot(db_target)
        evidence.add(f"{LATEST.version} made the database: {described(made)}")
        evidence.add(f"{how}, under the running {LATEST.version}: {described(moved)}")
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
        evidence.add(f"{LATEST.version} " + "; ".join(attempt.summary() for attempt in attempts))
        # As the reviewers saw it: what the running engine says of the chain it went on writing.
        itself = engine.step("verify")
        evidence.add(
            f"the chain, verified by {LATEST.version} itself: {itself.result or itself.error}"
        )
    after = snapshot(db_target)
    accepted = after.events - moved.events
    changed = moved.changed(after)
    verified = verify_with_current(db_target)
    evidence.add(
        f"chained events accepted from {LATEST.version} after it: {accepted} "
        f"({moved.events} -> {after.events})"
    )
    evidence.add(f"tables written after it: {changed or 'none'}")
    evidence.add(f"the chain, verified by this tree: {verified}")
    assert (
        not any(attempt.ok for attempt in attempts)
        and accepted == 0
        and not changed
        and verified.get("ok") is True
    ), f"{LATEST.version}, running through the database being moved forward:\n{evidence}"


@fenced
def test_an_older_server_running_through_the_migration_writes_nothing_after_it(
    db_target: str, tmp_path: Path
) -> None:
    """The same, against the older release's own running server, as a site and the hosted
    service run one: after the database is moved forward, its decide, review and action routes
    answer an error and write nothing, and the chain verifies with this tree."""
    release = installed()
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
        evidence.add(f"{LATEST.version}'s server made the database: {described(made)}")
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
        evidence.add(
            f"{LATEST.version}'s server: " + "; ".join(answer.summary() for answer in answers)
        )
    after = snapshot(db_target)
    accepted = after.events - moved.events
    changed = moved.changed(after)
    verified = verify_with_current(db_target)
    evidence.add(
        f"chained events accepted from {LATEST.version}'s server after it: {accepted} "
        f"({moved.events} -> {after.events})"
    )
    evidence.add(f"tables written after it: {changed or 'none'}")
    evidence.add(f"the chain, verified by this tree: {verified}")
    assert (
        not any(answer.accepted for answer in answers)
        and accepted == 0
        and not changed
        and verified.get("ok") is True
    ), f"{LATEST.version}'s server, running through the database being moved forward:\n{evidence}"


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


@fenced
def test_this_tree_writes_nothing_to_an_older_store_until_the_named_migration_has_run(
    db_target: str, tmp_path: Path
) -> None:
    """A database the older release made, which nobody migrated: this tree reads it (its chain
    verifies), but opening it and deciding writes nothing, not even its schema, and the refusal
    names `mendari migrate`; `mendari migrate --check` writes nothing either. Once the named
    migration has run, the store is at this tree's mark and this tree writes to it."""
    release = installed()
    evidence = Evidence()
    with older_engine(release, tmp_path / "engine") as engine:
        history(engine, db_target)
    made = snapshot(db_target)
    evidence.add(f"{LATEST.version} made the database: {described(made)}")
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
    ), f"this tree, on a database {LATEST.version} made:\n{evidence}"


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


@sharing
def test_a_release_at_this_trees_mark_and_this_tree_share_the_database_both_ways(
    db_target: str, tmp_path: Path
) -> None:
    """The release's engine makes the database and keeps running; this tree's named step finds
    nothing to do and writes nothing, and this tree decides on it and resolves the release's
    review; the running release then decides, resolves this tree's review and asks for an action
    on it, each accepted; the release started again (a return to it) opens the database and
    decides, and its `audit verify` passes; the chain verifies with this tree and with the
    release, at one head."""
    release = installed()
    evidence = Evidence()
    attempts: list[Reply] = []
    with older_engine(release, tmp_path / "running") as engine:
        theirs = history(engine, db_target)
        made = snapshot(db_target)
        check = current_command("migrate", "--check", "--db", db_target)
        how = bring_to_current(db_target)
        moved = snapshot(db_target)
        evidence.add(f"{LATEST.version} made the database: {described(made)}")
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
        evidence.add(f"{LATEST.version}, running: " + "; ".join(a.summary() for a in attempts))
    ran = snapshot(db_target)
    with older_engine(release, tmp_path / "return") as engine:
        opened = engine.step("open", target=db_target)
        back = [opened, engine.step("decide", input=FOR_REVIEW)] if opened.ok else [opened]
        itself = engine.step("verify") if opened.ok else opened
    evidence.add(f"{LATEST.version}, started again: " + "; ".join(a.summary() for a in back))
    command = older_command(release, tmp_path / "cli", "audit", "verify", "--db", db_target)
    evidence.add(f"{LATEST.version} mendari audit verify: exit {command.returncode}")
    final = snapshot(db_target)
    verified = verify_with_current(db_target)
    evidence.add(f"the chain, verified by this tree: {verified}")
    evidence.add(f"the chain, verified by {LATEST.version}: {itself.result or itself.error}")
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
    ), f"{LATEST.version} and this tree on one database:\n{evidence}"


@sharing
def test_a_running_server_at_this_trees_mark_keeps_writing_beside_this_tree(
    db_target: str, tmp_path: Path
) -> None:
    """The release's own server, as a site or the hosted service runs one while an upgrade rolls
    out: it makes the database; this tree's named step finds nothing to do, and this tree decides
    on it and resolves the review the server left; the server then decides, resolves this tree's
    review and asks for an action on it, each accepted; the chain verifies with this tree."""
    release = installed()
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
        evidence.add(f"{LATEST.version}'s server made the database: {described(made)}")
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
        evidence.add(
            f"{LATEST.version}'s server: " + "; ".join(answer.summary() for answer in answers)
        )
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
    ), f"{LATEST.version}'s server beside this tree on one database:\n{evidence}"


@sharing
def test_a_release_at_this_trees_mark_reads_an_action_denied_for_its_erased_text(
    db_target: str, tmp_path: Path
) -> None:
    """This tree denies an action whose text was erased before its review with a reason the
    release does not know (`text_erased`), and chains it as one it does know (`not_named`) with
    a key the release ignores: the release is closed on the reasons, and would answer a new one
    with a 500. Its server shows the denial, answers it to a caller that asks for the action
    again, with no key, with a key of its own and with one this tree answered first, replays
    the review, exports the chain and verifies it."""
    release = installed()
    with older_server(release, db_target, tmp_path / "server") as server:
        waiting = server.http.post(DECIDE, json=FOR_REVIEW)
        assert waiting.status_code == 200, waiting.text
        made = waiting.json()
        held = [action for action in made["actions"] if action["disposition"] == "held"]
        assert made["outcome"] == "HUMAN_REVIEW" and held, made
        app = create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR.parent])
        with TestClient(app) as current, AuditStore(db_target) as store:
            texts = releasing(store.get(made["id"]))
            store.erase_input(made["id"], erased_by="dpo@example.org", reason="request")
            review = {
                "final_label": made["recommendation"],
                "reviewer": CURRENT_REVIEWER,
                "texts": {name: "withhold" for name in texts},  # erased unread too
            }
            url, reviewed = f"/api/review/{made['id']}", {"Idempotency-Key": "the-review"}
            answer = current.post(url, json=review, headers=reviewed)
            assert answer.status_code == 200, answer.text
            assert {a["reason"] for a in answer.json()["actions"]} == {"text_erased"}
            replayed = server.http.post(url, json=review, headers=reviewed)
            assert replayed.status_code == 200, replayed.text
            assert {a["disposition"] for a in replayed.json()["actions"]} == {"denied"}
            shown = server.http.get(f"/api/audit/{made['id']}")
            assert shown.status_code == 200, shown.text
            denied = {
                action["id"]: (action["disposition"], action["reason"])
                for action in shown.json()["actions"]
            }
            assert all(denied[action["id"]] == ("denied", "not_named") for action in held)
            for action in held:
                ask = {
                    "decision_id": made["id"],
                    **{key: action[key] for key in ("name", "arguments")},
                }
                ours = {"Idempotency-Key": f"here-first-{action['id']}"}
                theirs = {"Idempotency-Key": f"there-first-{action['id']}"}
                here = current.post(ACTIONS, json=ask, headers=ours)
                assert here.status_code == 200, here.text
                assert here.json()["reason"] == "text_erased"
                for headers in ({}, theirs, theirs, ours):
                    again = server.http.post(ACTIONS, json=ask, headers=headers)
                    assert again.status_code == 200, (headers, again.text)
                    said = again.json()
                    assert (said["id"], said["disposition"], said["reason"]) == (
                        action["id"],
                        "denied",
                        "not_named",
                    )
                back = current.post(ACTIONS, json=ask, headers=theirs)
                assert back.status_code == 200, back.text
                assert back.json()["reason"] == "text_erased"
        assert server.http.get("/api/audit/verify").json()["ok"] is True
    exported = older_command(release, tmp_path / "cli", "audit", "export", "--db", db_target)
    assert exported.returncode == 0 and "not_named" in exported.stdout, exported.stderr
    command = older_command(release, tmp_path / "cli", "audit", "verify", "--db", db_target)
    assert command.returncode == 0, command.stderr
    assert verify_with_current(db_target).get("ok") is True
