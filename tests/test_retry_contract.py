# SPDX-License-Identifier: Apache-2.0
"""The retry contract's permanent scenario (ADR-0037, "The permanent scenario, written first").

Two parts, so that each phase of wave E4 has one that must pass:

- **`test_the_hold_line_through_two_instances`** (phase 1, no keys). Two served instances of
  the demo agent on one database, under each PHI mode, on SQLite and on Postgres, run on the
  simulator's scheduler (`tests/sim/scheduler.py`) from a committed seed. Decisions that
  propose `assign_queue` (a `write` an AUTO decision releases) are made on the first instance
  while the second sets a hold. The scenario places the hold where each window of 0.3.0 was:

  - decision A's record commits and its answer is lost (`db.commit.after`); the hold commits;
    A's record is tried again and meets its own commit first: answered AUTO, as recorded, and
    not rebuilt (its commit came before the hold);
  - decision B read the holds before the hold (`decision.hold.after_read`, window 1) and is
    recorded after it, its first write refused before its commit (`db.commit.before`) and, on
    Postgres, its write cut once sent (`db.commit.sent`) and looked up;
  - decision C begins after the hold, on the instance that did not set it and that keeps
    what it read of the holds for seconds (`HOLD_SECONDS`, window 3).

  It ends with `check_stop_order` passing the chain, every decision after the hold capped
  (HUMAN_REVIEW, its `assign_queue` held, its acknowledgement held for a person as a draft and
  as `output.held`), and A answered as recorded.
- **`test_one_assignment_through_two_instances`** (the whole contract): the same keyed
  request sent to both instances, with answers dropped around both commits, retries at once,
  a hold on the other instance, the first instance killed between its reservation and its
  commit, and the client's `run_action` for both actions. It passes now that phases 2 to 4
  are built (it was marked `xfail(strict=True)` until they were).

Every message is synthetic."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import AuditStore, DecisionResult
from mendari.core import clock, failpoints, ids, telemetry
from mendari.core import db as db_module
from mendari.core.audit import HOLD_TRIES_S
from mendari.core.db import retried
from mendari.core.phi import PhiPolicy
from mendari.errors import StoreBusy
from mendari.server.serving import Serving, start_serving
from tests.conftest import DEMO_AGENT_DIR, message, postgres_target
from tests.sim.scheduler import Scheduler, Stuck
from tests.sim.simulator import Plan, Reader, _bounds
from tests.test_held_texts import MODES

AGENT = "mendari/portal-message-agent"
REFILL = "Synthetic: could you refill my lisinopril, please? I have a few days left."
BACKENDS = ["sqlite", "postgres"]
SEED = 7  # the committed seed of the hold line: the scenario's order is its own, the rest is it
CUT_WAIT_S = 10.0


@dataclass
class Instance:
    """One process of the deployment: its store and what it serves."""

    name: str
    store: AuditStore
    serving: Serving

    def decide(self, text: str) -> DecisionResult:
        return self.serving.decision_for(AGENT).decide(message(text))


@dataclass
class Line:
    """What the scenario keeps of its run."""

    answers: dict[str, DecisionResult] = field(default_factory=dict)
    flags: set[str] = field(default_factory=set)
    recording: dict[str, str] = field(default_factory=dict)  # worker -> the decision it records
    reached: dict[tuple[str, str], int] = field(default_factory=dict)
    rebuilt: list[str] = field(default_factory=list)
    hold_id: str | None = None
    errors: dict[str, BaseException] = field(default_factory=dict)


def opened(target: str, phi: PhiPolicy, name: str) -> Instance:
    store = AuditStore(target, phi=phi)
    serving = start_serving(
        store=store,
        agents_paths=[DEMO_AGENT_DIR],
        providers=None,
        default_providers=None,
        datasets_dir=None,
        sign_in=None,
        ehrs={},
        cds=None,
        phi=phi,
        budget=None,
        validation="warn",
        deadline_s=120.0,
        connection_for=lambda agent_id: None,
        recall_background=False,
    )
    return Instance(name, store, serving)


@contextmanager
def database(kind: str, tmp_path: Path) -> Iterator[str]:
    if kind == "sqlite":
        yield str(tmp_path / "line.db")
        return
    with postgres_target() as target:
        yield target


def hold_line(target: str, phi: PhiPolicy, seed: int, line: Line) -> list[dict[str, Any]]:
    """The hold line on two instances of `target`, run on the scheduler from `seed`."""
    scheduler: Scheduler
    reader: Reader

    def held(lock: Any) -> bool:
        if lock == "the chain's lock":
            return reader.lock_held()
        return lock not in line.flags  # a step of the scenario: waited for until it is done

    def at(name: str, context: Mapping[str, Any]) -> None:
        worker = scheduler.current()
        if worker is None or worker.name == "quiet":
            return
        me = worker.name
        if name == "decision.record.before":
            line.recording[me] = "record"
        elif name == "decision.record.after":
            line.recording.pop(me, None)
        recording = me in line.recording
        key = (me, name)
        if recording:
            line.reached[key] = line.reached.get(key, 0) + 1
        if name == "db.session.open":
            locked = bool(context["lock"])
            if me == "w0" and recording and "cut" in line.flags:
                scheduler.pause(name, wants="hold")  # A tries again once the hold is in
            scheduler.pause(name, wants="the chain's lock" if locked else None)
            return
        if name == "decision.hold.after_read" and me == "w2" and "hold" not in line.flags:
            scheduler.pause(name, wants="hold")  # B read the holds before the hold
            return
        sql = str(context.get("sql", ""))
        if me == "w0" and recording and "INSERT INTO audit_events" in sql:
            line.flags.add("A writes")  # its record's own write, not a read on the way
        writing = "A writes" in line.flags
        if name == "db.commit.after" and me == "w0" and writing and "cut" not in line.flags:
            line.flags.add("cut")  # A's commit kept, its answer lost
            raise StoreBusy("statement")
        if name == "db.commit.before" and me == "w2" and recording and "refused" not in line.flags:
            line.flags.add("refused")  # B's write refused before its commit: nothing kept
            raise StoreBusy("statement")
        if name == "db.commit.sent" and me == "w2" and recording and "sent" not in line.flags:
            line.flags.add("sent")
            session = context["session"]
            xid = (session.opened or {}).get("xid")
            until = time.monotonic() + CUT_WAIT_S
            while time.monotonic() < until:
                found = reader.all("SELECT pg_xact_status(?::xid8) AS status", (xid,))
                if found and found[0]["status"] == "committed":
                    break
                time.sleep(0.002)
            db_module._shut(session.connection)  # the answer dropped, as a network drops it
            return
        if name in ("db.statement.before", "db.commit.before", "db.commit.after"):
            scheduler.pause(name)

    def decide(instance: Instance, label: str, text: str) -> None:
        try:
            line.answers[label] = instance.decide(text)
        except BaseException as error:
            line.errors[label] = error
            raise

    with ExitStack() as stack:
        stack.enter_context(_bounds(Plan(workers=3)))
        stack.enter_context(ids.seeded(seed))
        scheduler = Scheduler(seed, held=held, stay=0.5)
        stack.enter_context(
            clock.override(
                utc=scheduler.utc,
                monotonic=scheduler.monotonic,
                sleep=scheduler.sleep,
                chain_uses_clock=True,
            )
        )
        first, second = opened(target, phi, "i0"), opened(target, phi, "i1")
        stack.callback(first.store.close)
        stack.callback(second.store.close)
        # Both instances have served the agent before the run (its deployment recorded).
        first.serving.decision_for(AGENT)
        second.serving.decision_for(AGENT)
        reader = Reader(target, getattr(first.store._db, "lock_key", None))
        stack.callback(reader.close)
        stack.enter_context(failpoints.install(every=at))

        def w0() -> None:
            decide(first, "A", REFILL)
            scheduler.pause("after A", wants="hold")
            decide(first, "C", REFILL)

        def w1() -> None:
            scheduler.pause("before the hold", wants="cut")

            def hold() -> dict[str, Any]:
                return second.store.hold_automation(
                    org=None, agent_id=AGENT, agent_digest=None, reason="a drill", set_by="ops"
                )

            made = retried(hold, until=clock.monotonic() + HOLD_TRIES_S)
            line.hold_id = str(made["id"])
            line.flags.add("hold")
            second.serving.forget_holds()  # what the route does, after its commit

        def w2() -> None:
            decide(first, "B", REFILL)

        for name, body in (("w0", w0), ("w1", w1), ("w2", w2)):
            scheduler.spawn(name, body)
        try:
            scheduler.run()
        except Stuck as stuck:
            raise AssertionError(f"the scenario could not go on: {stuck}") from None
        for worker in scheduler.workers:
            if worker.error is not None:
                raise AssertionError(f"{worker.name} raised {worker.error!r}") from worker.error
    with AuditStore(target, phi=phi) as store, store._db.session(exclusive=False) as db:
        rows = db.all(
            "SELECT seq, decision_id, event, payload, created_at, writer FROM audit_events"
        )
        events = [{**row, "payload": json.loads(row["payload"])} for row in rows]
    return sorted(events, key=lambda event: int(event["seq"]))


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("kind", BACKENDS)
def test_the_hold_line_through_two_instances(
    kind: str, mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = Line()
    monkeypatch.setattr(telemetry, "count_rebuilt", line.rebuilt.append, raising=False)
    with database(kind, tmp_path) as target:
        events = hold_line(target, MODES[mode], SEED, line)
        with AuditStore(target, phi=MODES[mode]) as store:
            rows = {
                ident: store.get(ident) for ident in {answer.id for answer in line.answers.values()}
            }
            verified = store.verify()
    a, b, c = (line.answers[label] for label in "ABC")
    # The scenario happened as it says: A's answer lost after its commit and B's write refused
    # before its; on Postgres B's write also cut once sent.
    assert {"cut", "refused", "hold"} <= line.flags
    assert ("sent" in line.flags) is (kind == "postgres")
    # A: its own commit came before the hold, so it was legitimate; answered as recorded.
    assert a.outcome.value == "AUTO"
    assert [(x.name, x.disposition, x.reason) for x in a.actions or ()] == [
        ("assign_queue", "released", "automated"),
    ]
    # B and C: after the hold, each capped with its texts held for a person.
    for after in (b, c):
        assert after.outcome.value == "HUMAN_REVIEW", after.reasons
        assert f"hold {line.hold_id}" in "; ".join(after.reasons)
        assert all(
            x.disposition != "released" or x.reason != "automated" for x in after.actions or ()
        )
        assert ("assign_queue", "held") in [(x.name, x.disposition) for x in after.actions or ()]
        assert set(after.drafts()) == {"acknowledgement"}
        stored = rows[after.id]
        assert stored is not None and stored["review_status"] == "pending"
        held = [e for e in events if e["decision_id"] == after.id and e["event"] == "output.held"]
        assert [e["payload"]["output"] for e in held] == ["acknowledgement"]
        assert (held[0]["payload"]["note_ref"] is None) is (mode == "hash")
    kept_a = rows[a.id]
    assert kept_a is not None and kept_a["outcome"] == "AUTO"
    assert len(line.rebuilt) == 2  # B and C, not A
    assert verified["ok"] is True and "order" not in verified
    from mendari.core.audit._order import check_stop_order

    decided = {ident: row for ident, row in rows.items() if row is not None}
    assert check_stop_order(events, decided) == []


@dataclass
class TwoInstances(httpx.BaseTransport):
    """The transport under `mendari.client`: each try of a request goes to the next instance in
    turn, so a resend lands on the other one. The first try of the decision is the first
    instance's, killed between its reservation and its record (`crash`): it gives nothing back,
    as a dead process does, and its lease is then let lapse (the time a kill takes to be
    noticed), and it serves nothing more. The next try's answer is dropped after the second
    instance did the work."""

    instances: list[Any]
    store: AuditStore
    sent: list[tuple[str, str]] = field(default_factory=list)
    killed: list[str] = field(default_factory=list)
    reserved: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    dead: set[str] = field(default_factory=set)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        turn = len(self.sent) % 2
        if f"i{turn}" in self.dead:
            turn = 1 - turn
        name, app = f"i{turn}", self.instances[turn]
        self.sent.append((name, request.url.path))
        deciding = request.url.path.endswith("/decide")
        try:
            served = app._transport.handle_request(request)
        except failpoints.Crash:
            assert deciding and not self.killed
            self.killed.append(name)
            self.dead.add(name)  # it stays dead: every later try goes to the other
            with self.store._db.session(exclusive=False, counter=True) as db:
                # Check the persisted owner before advancing its clock. A request with
                # an unknown outcome must retain its lease even when no cleanup runs.
                (owner,) = db.all(
                    "SELECT state, generation, lease_until, ids FROM idempotency_keys "
                    "WHERE result_kind = 'decision'"
                )
                assert (owner["state"], owner["generation"]) == ("reserved", 0)
                assert owner["lease_until"] > 0
                self.reserved.append(owner["ids"].split(" ")[0])
                db.all("UPDATE idempotency_keys SET lease_until = 0 WHERE result_kind = 'decision'")
            raise httpx.ReadError("the instance died", request=request) from None
        served.read()
        if deciding and self.killed and not self.dropped:
            self.dropped.append(name)
            raise httpx.ReadTimeout("the answer was lost", request=request)
        return httpx.Response(served.status_code, headers=served.headers, content=served.content)


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("kind", BACKENDS)
def test_one_assignment_through_two_instances(
    kind: str, mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole contract: one decision, at most one assignment and at most one
    acknowledgement, each started at most once, the hold that capped an action or the release
    that allowed it, and replays that agree with the first answer."""
    from fastapi.testclient import TestClient

    from mendari import retrying
    from mendari.client import Client
    from mendari.server.app import create_app

    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)
    if mode != "off":
        monkeypatch.setenv("MENDARI_PHI_MODE", mode)
    if mode == "encrypt":
        from tests.conftest import PHI_KEY_B64

        monkeypatch.setenv("MENDARI_PHI_KEY", PHI_KEY_B64)
    if mode != "off":
        from tests.conftest import HASH_KEY_B64

        monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    crashed: list[str] = []

    def kill_once(name: str, context: Mapping[str, Any]) -> None:
        if not crashed:
            crashed.append(name)
            raise failpoints.Crash(name)

    with database(kind, tmp_path) as target:
        first = TestClient(create_app(db_path=target, agents_paths=[DEMO_AGENT_DIR]))
        second = TestClient(create_app(db_path=target, agents_paths=[DEMO_AGENT_DIR]))
        with second, AuditStore(target, phi=MODES[mode]) as store:
            both = TwoInstances([first, second], store)
            body = message("Synthetic: please reply about my refill and put it in the queue.")
            with Client(str(first.base_url), transport=both) as client:
                with failpoints.install({"decision.record.before": kill_once}):
                    decided = client.decide(AGENT, body, key="a-synthetic-key-000000001")
                # Sent again on the other instance: a replay of the one decision.
                replayed = Client(
                    str(second.base_url), transport=TwoInstances([second, second], store)
                ).decide(AGENT, body, key="a-synthetic-key-000000001")
                assert crashed == ["decision.record.before"]
                assert both.killed == ["i0"] and both.dropped == ["i1"]
                assert both.reserved == [decided.body["id"]]
                # A hold set on the other instance: an assignment asked under it is not run.
                # The runner's system: it is called by `effect_key`, and does each key once.
                calls: dict[str, int] = {}
                effects: dict[str, int] = {}

                def effect(effect_key: str) -> None:
                    calls[effect_key] = calls.get(effect_key, 0) + 1
                    effects.setdefault(effect_key, 1)

                held = second.post("/api/holds", json={"agent_id": AGENT, "reason": "a drill"})
                assert held.status_code == 201, held.text
                arguments = {
                    "assign_queue": {"queue": "refill"},
                    "send_acknowledgement": {"template": "received"},
                }
                stopped = client.run_action(
                    decided.body, "assign_queue", effect, arguments=arguments["assign_queue"]
                )
                assert not stopped.ran and effects == {}
                lifted = second.delete(f"/api/holds/{held.json()['id']}")
                assert lifted.status_code == 204
                ran = {
                    name: client.run_action(decided.body, name, effect, arguments=given)
                    for name, given in arguments.items()
                }
                again = client.run_action(
                    decided.body, "assign_queue", effect, arguments=arguments["assign_queue"]
                )
            verified = store.verify()
            with store._db.session(exclusive=False) as db:
                keys = db.all(
                    "SELECT state, generation FROM idempotency_keys WHERE result_kind = ?",
                    ("decision",),
                )
                decisions = db.one("SELECT COUNT(*) AS n FROM decisions")
                events = [
                    {**row, "payload": json.loads(row["payload"])}
                    for row in db.all(
                        "SELECT seq, decision_id, event, payload, created_at, writer "
                        "FROM audit_events ORDER BY seq"
                    )
                ]
            rows = {decided.body["id"]: store.get(decided.body["id"])}
    # One decision: its record, one committed key row, taken over once from the dead claimant.
    assert decisions is not None and int(decisions["n"]) == 1
    assert [(k["state"], int(k["generation"])) for k in keys] == [("committed", 1)]
    created = [e for e in events if e["event"] == "decision.created"]
    assert [e["decision_id"] for e in created] == [decided.body["id"]]
    # Replays that agree with the first answer on every field they carry.
    assert replayed.replayed and replayed.body["id"] == decided.body["id"]
    for name in ("outcome", "recommendation", "priority", "agent"):
        assert replayed.body[name] == decided.body[name], name
    # At most one assignment and one acknowledgement, each started at most once. The offline
    # assignment run again is called with the same `effect_key`, which the runner's system
    # deduplicates (no start guards an offline action); an online one is never called twice.
    assert len(effects) <= 2 and set(effects) == set(calls)
    assign = ran["assign_queue"]
    assert assign.ran and again.ran and again.action_id == assign.action_id
    assert calls[str(assign.action_id)] == 2 and effects[str(assign.action_id)] == 1
    acknowledged = ran["send_acknowledgement"]
    assert calls.get(str(acknowledged.action_id), 0) <= 1
    started = [e for e in events if e["event"] == "action.started"]
    assert len({e["payload"]["action_id"] for e in started}) == len(started)
    assert ran["send_acknowledgement"].ran is (
        ran["send_acknowledgement"].disposition == "released"
    )
    # The hold capped what was asked under it; the chain's order holds.
    assert verified["ok"] is True and "order" not in verified
    from mendari.core.audit._order import check_stop_order

    decided_rows = {ident: row for ident, row in rows.items() if row is not None}
    assert check_stop_order(events, decided_rows) == []
