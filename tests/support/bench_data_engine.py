# SPDX-License-Identifier: Apache-2.0
"""A fixed mix of real encrypted decisions, workflows and reviews for E7 development."""

from __future__ import annotations

import json
import math
import shutil
import time
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, BinaryIO, TextIO
from unittest.mock import patch

import yaml

from mendari import Agent, AuditStore, Decision, GovernanceOverride, load_agent
from mendari.core import actions, clock, idempotency, ids, tenancy
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.audit._schema import PURGE_BATCH
from mendari.core.db import timing_the_lock
from mendari.core.decision import ApprovedOverride
from mendari.core.idempotency import IdempotencyKeys, KeyScope
from mendari.core.phi import key_id
from mendari.core.written import WrittenStore
from mendari.evals import corrections, resolve_dataset, validation, written
from mendari.evals.store_jobs import JobStore
from mendari.hub.archive import agent_files
from mendari.providers.judge import Judge
from tests.support.bench_data import JSON, ROOT, digest, elapsed, encoded, peak_bytes
from tests.support.bench_data_fixture import Scenario, count, cut, groups, require
from tests.support.bench_data_stream import list_digest, stream

MINI = ROOT / "tests/fixtures/mini-agents"
PRIORITIES = ("stat", "asap", "urgent", "routine")
HOT, SECOND, SMALL, EMPTY = "e7-00", "e7-01", "e7-02", "e7-63"
PRIMARY = f"{HOT}/routing"
DAYS = 30
MARKER = "E7-SYNTHETIC"


def owner(group: int, slot: int) -> str:
    """Every ten groups send 80 decisions to the hot owner and 10 to the second.
    A pair shares a workflow. One tiny owner gets just one pair, the last owner none."""
    if group % 10 < 8:
        return HOT
    if group % 10 == 8:
        return SECOND
    block = group // 10
    if slot < 2:
        return "e7-62" if block == 49 else f"e7-{2 + block % 60:02d}"
    return f"e7-{2 + (8 * block + slot - 2) % 60:02d}"


def _agent(folder: Path, name: str, version: str, risk: int = 0) -> Agent:
    """Only the generated copy changes. The real provider reads its canned responses."""
    root = folder / f"{name}-{version}"
    shutil.copytree(MINI / "actions-mini", root)
    schema = root / "schemas/input.schema.json"
    data = json.loads(schema.read_bytes())
    data["properties"]["message"]["properties"]["body"]["maxLength"] = 65536
    schema.write_bytes(encoded(data))
    path = root / "agent.yaml"
    spec = yaml.safe_load(path.read_bytes())
    spec.update(id=f"{HOT}/{name}", version=version)
    spec["risk"]["level"] = risk
    spec["outputs"] = {
        "reply": {"description": "Synthetic draft", "slot": "reader", "max_chars": 128}
    }
    for priority in PRIORITIES:
        spec["questions"]["request"]["criteria"][priority] = f"Synthetic {priority} case."
        spec["policy"]["rules"].append(
            {
                "name": f"queue-{priority}",
                "when": {"question": "request", "labels": [priority]},
                "priority": priority,
                "outcome": "HUMAN_REVIEW",
                "reason": "Synthetic queue.",
            }
        )
    path.write_text(yaml.safe_dump(spec, sort_keys=False))
    cases = []
    contact = {"name": "send_template", "arguments": {"template": "received"}}
    assign = {"name": "assign_queue", "arguments": {"queue": "refill"}}
    for code in (*PRIORITIES, "review", "abstain", "block", "start", "auto"):
        value = code if code in PRIORITIES else "refill"
        confidence = {"review": 0.7, "abstain": 0.4}.get(code, 0.95)
        for rich in (False, True):
            response: JSON = {
                "answers": {
                    "request": {"value": value, "confidence": confidence},
                    "abusive": {"value": "yes" if code == "block" else "no", "confidence": 0.97},
                }
            }
            if rich:
                response["actions"] = [contact] if code == "review" else [contact, assign]
                response["outputs"] = {"reply": f"{MARKER} draft"}
            if code == "start":
                response["actions"] = [contact]
            cases.append({"match": f"[{code}-{int(rich)}]", "response": response})
    mock = {"model": "synthetic", "service_version": version, "cases": cases}
    (root / "fixtures/mock_agent.json").write_bytes(encoded(mock))
    checks = [
        {
            "name": f"synthetic {code}",
            "input": {"message": {"body": f"[{code}-0]"}},
            "expect": {"outcome": outcome},
        }
        for code, outcome in (
            ("review", "HUMAN_REVIEW"),
            ("abstain", "ABSTAIN"),
            ("block", "BLOCK"),
        )
    ]
    (root / "tests/cases.yaml").write_bytes(encoded(checks))
    agent = load_agent(root)
    validation.validate(agent)
    return agent


def _decider(store: AuditStore, agent: Agent) -> Decision:
    def held(served: Agent) -> str | None:
        hold = store.hold_for(served.id, served.digest, tenancy.current() or HOT)
        return f"hold {hold['id']}" if hold else None

    def approval(served: Agent) -> ApprovedOverride | None:
        row = store.active_approval(served.id, served.digest)
        if not row:
            return None
        return ApprovedOverride(
            GovernanceOverride(approved_by=row["approver"], reference=row["reference"]), row["id"]
        )

    return Decision(
        agent,
        store=store,
        hold_source=held,
        governance_source=approval if agent.manifest.risk.level == 2 else None,
    )


def message(n: int, code: str, rich: bool) -> JSON:
    size = 65536 if n % 1000 == 0 else 8192 if n % 20 == 0 else 1024
    tag = f"{MARKER} {n} [{code}-{int(rich)}]"
    return {"message": {"body": tag.ljust(size - len(encoded({"message": {"body": ""}})), ".")}}


def _reservations(store: AuditStore, *, fresh: bool) -> None:
    # This writer reads SQL's clock, not clock.override. Bind only that expression in the
    # generator. Use two expired keys with the same expiry and a live multipart control.
    scope = KeyScope(HOT, "bench")
    keys = IdempotencyKeys(store._db)
    epoch = clock.epoch_ms()
    for number in range(1 if fresh else 2):
        hashed = idempotency.key_hash(store.phi.hash_key, HOT, scope.principal, f"{fresh}-{number}")
        with patch.dict(idempotency._NOW_MS, {store.backend: str(epoch)}):
            row, won = keys.reserve(
                scope,
                hashed,
                fingerprint=digest(hashed.encode()),
                route="POST /api/decisions",
                result_kind="decisions",
                ids=(str(ids.uuid4()),),
                lease_s=1,
                part_ids=tuple(str(ids.uuid4()) for _ in range(3)),
            )
            require(won and row.parts == 3, "missing reservation")
        if not fresh:
            with patch.dict(idempotency._NOW_MS, {store.backend: str(epoch + 2000)}):
                taken = keys.take_over(scope, hashed, lease_s=60)
                require(taken and taken.generation == 1, "stale reservation not reclaimed")


def _copies(store: AuditStore, agent: Agent, folder: Path, records: list[JSON]) -> int:
    """Keep two source copies and an open written round. Purging the sources currently
    leaves improvement datasets in place. Count their residual separately."""
    agents = AgentStore(store, scratch=folder / "loaded")
    files = {f.relative_to(agent.root).as_posix(): f.read_bytes() for f in agent_files(agent.root)}
    stored = agents.put(HOT, files, by="author", source="upload")
    require(len(records) == 2, "no reviewed sources")
    dataset = agents.add_dataset(
        HOT,
        corrections.jsonl(records),
        by="author",
        name="corrected",
        digest=stored.digest,
        kind="improvement",
    )
    require(agents.dataset_records(HOT, dataset["id"]) == records, "wrong improvement copies")
    jobs = JobStore(agents, served=lambda: {}, decision_for=lambda a, p: Decision(a, providers=p))
    jobs.create(HOT, by="author", digest=stored.digest, dataset={"id": dataset["id"]})
    writer = load_agent(MINI / "written-mini")
    run = written.run(
        Decision(writer),
        resolve_dataset(writer, "written"),
        "reply_quality",
        judge=Judge(writer, "reply_quality", mode="canned"),
    )
    WrittenStore(store).create_round(
        HOT, writer, "reply_quality", run, sample=4, seed=7, created_by="author"
    )
    return len(records)


def _traffic(
    store: AuditStore,
    scenario: Scenario,
    agents: list[Decision],
    folder: Path,
    candidates: TextIO,
    lanes: Mapping[str, BinaryIO],
) -> JSON:
    n_groups = scenario.recipe.events // 20
    pending: list[JSON] = []
    assigned: Counter[str] = Counter()
    sizes: Counter[int] = Counter()
    checkpoint: JSON = {}
    reviewed: list[JSON] = []
    for g in range(n_groups):
        if g == n_groups // 5:
            copies = _copies(store, agents[0].agent, folder, reviewed)
            _reservations(store, fresh=False)
            scenario.step(days=DAYS + 1)
            if not scenario.recipe.engineering:
                _reservations(store, fresh=True)
        if g == n_groups // 2:
            checkpoint = store.record_checkpoint(signer=scenario.signer("checkpoint"))
            require(checkpoint["ok"] and checkpoint["signed"], "unsigned checkpoint")
        # Each group has two pending, two resolved, one block and five automated decisions.
        # Every pending root has one follower. Some runs change version or run in shadow.
        root = ""
        for slot in range(10):
            n, org = 10 * g + slot + 1, owner(g, slot)
            if n_groups == 10 and g == 9:
                org = SMALL
            assigned[org] += 1
            agent = agents[0]
            if slot < 2:
                if g % 5 == 2:
                    agent = agents[2]
                elif slot == 1 and g % 3 == 0:
                    agent = agents[1]
            elif slot == 9 and org == HOT:
                agent = agents[3]
            code = {0: PRIORITIES[g % 4], 2: "review", 3: "abstain", 4: "block"}.get(slot, "auto")
            if slot == 5 and g % 2 == 0:
                code = "start"
            rich = (slot == 0 and g % 3 == 0) or (slot == 2 and g % 2 == 1)
            hold = None
            if slot == 0 and g in (1, 2):
                code = "auto"
                hold = store.hold_automation(
                    org=org if g == 1 else None,
                    agent_id=agent.agent.id if g == 1 else None,
                    agent_digest=None,
                    reason="exercise a stop",
                    set_by="operator",
                )
            payload = message(n, code, rich)
            sizes[len(encoded(payload))] += 1
            with tenancy.acting_for(org, "synthetic"):
                result = agent.decide(
                    payload, after=[root] if slot == 1 else (), shadow=slot < 2 and g % 10 == 4
                )
                expected = ("HUMAN_REVIEW", "HUMAN_REVIEW", "HUMAN_REVIEW", "ABSTAIN", "BLOCK")
                require(
                    result.outcome.value == (expected[slot] if slot < 5 else "AUTO"),
                    "unexpected decision outcome",
                )
                if hold:
                    require(
                        store.lift_hold(hold["id"], lifted_by="operator", org=hold["org"]),
                        "hold not lifted",
                    )
                if slot == 0:
                    root = result.id
                    if rich:
                        store.record_feedback(root, rating="down", reporter="a", note="synthetic")
                        store.record_feedback(root, rating="up", reporter="a", note="revised")
                if slot < 2:
                    pending.append(
                        {
                            "id": result.id,
                            "org": org,
                            "agent": result.agent_id,
                            "priority": result.priority.value,
                            "at": result.created_at,
                            "up": int(rich),
                            "followers": int(slot == 0),
                            "actions": [a.id for a in result.actions or ()],
                            "outputs": sorted(result.outputs),
                            "input": digest(encoded(payload)),
                        }
                    )
                elif slot < 4:
                    store.resolve_review(
                        result.id,
                        final_label="refill",
                        reviewer="reviewer",
                        note="synthetic resolved",
                        texts={name: "withhold" for name in result.outputs},
                    )
                    if g < 2 and slot == 2:
                        # Read one source at a time. A multi-input read uses database row order
                        # to chain its reads, which can differ between SQLite and Postgres.
                        records, skipped = corrections.corrections_dataset(
                            store, org=org, agent_ids=[result.agent_id], limit=1, reader="author"
                        )
                        require(not skipped and records[0]["id"] == result.id, "wrong copy source")
                        reviewed.extend(records)
                elif code == "start":
                    action = (result.actions or ())[0]
                    start_id = actions.new_id()
                    agent.start_action(
                        result.id,
                        action.id,
                        digest=result.agent_digest,
                        runner="runner",
                        start_id=start_id,
                    )
                    store.record_receipt(
                        result.id,
                        action.id,
                        start_id=start_id,
                        outcome="done",
                        reporter="runner",
                        administrator=False,
                        receipt_id=actions.new_id(),
                    )
                if slot >= 5:
                    candidates.write(f"{org} {result.id}\n")
        # All ties are in this group. Each priority is therefore already a sorted run.
        for row in sorted(pending, key=lambda item: (item["at"], item["id"])):
            lanes[row["priority"]].write(encoded(row) + b"\n")
        pending.clear()
        scenario.step(seconds=1)
    if scenario.recipe.engineering:
        # At ten million events up to 400,000 simulated seconds follow the cutoff.
        # Reserve at the cut, with the real writer's ordinary one-day lifetime.
        _reservations(store, fresh=True)

    def witness() -> Iterator[bytes]:
        with (folder / "queue.jsonl").open("xb") as output:
            for lane in lanes.values():
                lane.seek(0)
                for line in lane:
                    output.write(line)
                    yield line.rstrip(b"\n")

    return {
        "queue_sha256": list_digest(witness()),
        "checkpoint": checkpoint["signed"],
        "checkpoint_events": checkpoint["events"],
        "decisions_per_owner": dict(assigned),
        "payload_bytes": {str(size): n for size, n in sizes.items()},
        "expired_copies": copies,
        "copies_sha256": digest(encoded(reviewed)),
    }


def _survey(store: AuditStore, candidates: TextIO, decisions: int, remaining: int) -> None:
    # The same uniformly spaced positions as the development list, in a single pass.
    total = decisions // 2
    require(0 <= remaining <= total, "engine recipe does not fit the cut")
    candidates.seek(0)
    sent = seen = 0
    for line in candidates:
        if sent < remaining and seen == sent * total // remaining:
            org, decision = line.split()
            with tenancy.acting_for(org):
                store.record_feedback(
                    decision,
                    rating="down" if sent % 4 == 0 else "up",
                    reporter="follow-up",
                    note="synthetic rating",
                )
            sent += 1
        seen += 1
    require(sent == remaining and seen == total, "incomplete survey")


def _population(store: AuditStore, scenario: Scenario) -> tuple[JSON, JSON]:
    """Independent expected key sets before the sweep. Hash the survivors, not just counts."""
    cutoff = (scenario.now - timedelta(days=DAYS)).isoformat()
    expired: JSON = {}
    controls: JSON = {}
    with store._db.snapshot(long=True) as db:
        for kind, table, field, present, when, bound in (
            ("inputs", "decision_inputs", "decision_id", "1=1", "created_at < ?", cutoff),
            ("notes", "notes", "id", "sealed IS NOT NULL", "created_at < ?", cutoff),
            ("written", "written_items", "id", "body IS NOT NULL", "created_at < ?", cutoff),
            (
                "idempotency_keys",
                "idempotency_keys",
                "key_hash",
                "1=1",
                "expires_at <= ?",
                int(scenario.now.timestamp() * 1000),
            ),
        ):
            rows = stream(
                db,
                f"SELECT {field} AS item, CASE WHEN {when} THEN 1 ELSE 0 END AS due "
                f"FROM {table} WHERE {present} ORDER BY {field}",
                (bound,),
            )
            expired[kind] = 0
            controls[kind] = list_digest(_survivors(rows, expired, kind))
        controls["parts"] = count(db, "idempotency_parts")
    return expired, controls


def _survivors(rows: Iterator[JSON], expired: JSON, kind: str) -> Iterator[bytes]:
    for row in rows:
        if row["due"]:
            expired[kind] += 1
        else:
            yield encoded(row["item"])


def seed(store: AuditStore, scenario: Scenario, folder: Path, target: str) -> JSON:
    agents = [
        _agent(folder, "routing", "1.0.0"),
        _agent(folder, "routing", "1.1.0"),
        _agent(folder, "other", "1.0.0"),
        _agent(folder, "approved", "1.0.0", risk=2),
    ]
    owners = (
        [HOT, SECOND, SMALL, EMPTY]
        if scenario.recipe.events == 200
        else [f"e7-{n:02d}" for n in range(64)]
    )
    for org in owners:
        store.create_organization(org=org, name=org, created_by="operator")
    with tenancy.acting_for(HOT):
        store.approve_automation(
            agent_id=agents[-1].id,
            agent_digest=agents[-1].digest,
            risk_level=2,
            approver="operator",
            reference="synthetic",
            expires_at="2027-01-01T00:00:00+00:00",
        )
    # The old writer exits before rotation. Verification and serving will have only
    # the new key. The survey below adds fresh notes under that key.
    previous = replace(scenario.phi, key=scenario.key("previous"))
    with ExitStack() as stack, AuditStore(target, phi=previous) as old:
        candidates = stack.enter_context((folder / "candidates").open("x+"))
        lanes = {p: stack.enter_context((folder / p).open("x+b")) for p in PRIORITIES}
        manifest = _traffic(
            old, scenario, [_decider(old, a) for a in agents], folder, candidates, lanes
        )
    for lane in PRIORITIES:
        (folder / lane).unlink()
    moved = store.rotate_phi(to=key_id(store.phi.key))
    require(
        not moved["unopenable"] and moved["inputs"] == scenario.recipe.events // 2,
        "incomplete rotation",
    )
    manifest["rotated"] = {
        k: moved[k] for k in ("inputs", "notes", "batches", "datasets", "written")
    }
    # A final, deterministic survey of automated decisions. Every response is one whole
    # one-event write. The count includes all setup, holds, actions, reviews and copies.
    remaining = scenario.recipe.events - cut(store)[0]
    with (folder / "candidates").open() as source:
        _survey(store, source, scenario.recipe.events // 2, remaining)
    (folder / "candidates").unlink()
    expired, controls = _population(store, scenario)
    with store._db.snapshot() as db:
        decisions = scenario.recipe.events // 2
        assigned = groups(db, "decisions", "org")
        require(
            set(groups(db, "organizations", "id")) == set(owners)
            and set(assigned) == set(owners) - {EMPTY}
            and assigned[HOT] == decisions * 8 // 10
            and assigned[SECOND] == decisions // 10
            and (scenario.recipe.events == 200 or assigned["e7-62"] == 2),
            "wrong owner population",
        )
        priorities = groups(db, "decisions", "priority")
        require(set(priorities) == set(PRIORITIES), "incomplete priority mix")
        shadow = count(db, "decisions", "WHERE held_from IS NOT NULL")
        changed = count(
            db,
            "decisions d JOIN decisions p ON p.id = d.workflow_run_id",
            "WHERE d.agent_digest <> p.agent_digest",
        )
        require(shadow > 0 and changed > 0, "missing shadow or version change")
        reviews = groups(db, "decisions", "review_status")
        outcomes = groups(db, "decisions", "outcome")
        links = count(db, "decisions", "WHERE workflow_run_id IS NOT NULL")
        require(groups(db, "decisions", "org") == manifest["decisions_per_owner"], "wrong owners")
        require(
            reviews
            == {
                "pending": decisions // 5,
                "resolved": decisions // 5,
                "not_required": 3 * decisions // 5,
            },
            "wrong review mix",
        )
        require(
            outcomes
            == {
                "AUTO": decisions // 2,
                "BLOCK": decisions // 10,
                "ABSTAIN": decisions // 10,
                "HUMAN_REVIEW": 3 * decisions // 10,
            },
            "wrong outcome mix",
        )
        require(
            links == decisions // 10 and count(db, "decision_inputs") == decisions,
            "missing links or inputs",
        )
        require(
            expired["inputs"] == scenario.recipe.events // 10
            and expired["notes"]
            and expired["written"]
            and expired["idempotency_keys"] == 2,
            "wrong backlog",
        )
    require(store.phi_check()["ready"], "unreadable sealed row")
    return {
        **manifest,
        "outcomes": outcomes,
        "priorities": priorities,
        "shadow_decisions": shadow,
        "links_across_versions": changed,
        "reviews": reviews,
        "linked": links,
        "agents": [a.digest for a in agents],
        "expired": expired,
        "controls": controls,
    }


class _Interrupted(Exception):
    """A synthetic interruption after a real batch committed."""


class Batches:
    """Record every committed row. Only the small development cuts keep every timing."""

    def __init__(self, expected: int, *, compact: bool) -> None:
        self.expected = expected
        self.total = math.ceil(expected / PURGE_BATCH)
        self.compact = compact
        self.count = self.rows = 0
        self.elapsed_ms = 0.0
        self.samples: JSON = {}
        self.all: list[JSON] = []

    def add(self, rows: int, ms: float) -> None:
        require(
            0 < rows == min(PURGE_BATCH, self.expected - self.rows)
            and math.isfinite(ms)
            and ms > 0,
            "wrong batch",
        )
        self.rows += rows
        self.count += 1
        self.elapsed_ms += ms
        batch = {"rows": rows, "elapsed_ms": ms}
        if not self.compact:
            self.all.append(batch)
        for name, ordinal in (("first", 1), ("middle", 1 + self.total // 2), ("last", self.total)):
            if self.count == ordinal:
                self.samples[name] = {"number": self.count, **batch}

    def result(self) -> JSON | list[JSON]:
        require(self.rows == self.expected and self.count == self.total, "missing batch")
        if not self.compact:
            return self.all
        return {
            "count": self.count,
            "rows": self.rows,
            "elapsed_ms": self.elapsed_ms,
            **self.samples,
        }


def purge(store: AuditStore, scenario: Scenario, fixture: JSON, *, resume: bool) -> JSON:
    expected, controls = _population(store, scenario)
    require(expected == fixture["expired"] and controls == fixture["controls"], "backlog changed")
    batches = {
        name: Batches(expected[name], compact=scenario.recipe.engineering)
        for name in ("inputs", "notes", "written")
    }
    original = store._db.session

    @contextmanager
    def observed(**settings: Any) -> Iterator[Any]:
        # Keep the product's session boundaries. Measure complete, committed batches only.
        opened = time.perf_counter_ns()
        with original(**settings) as db:
            yield db
            size = len(db.found[0]) if db.found else 0
        if settings.get("exclusive") and size:
            sql = settings["reads"][0].sql
            kind = next(
                k
                for k, table in (
                    ("inputs", "decision_inputs"),
                    ("notes", "notes"),
                    ("written", "written_items"),
                )
                if f"FROM {table} " in sql
            )
            batches[kind].add(size, elapsed(opened))
            if resume and kind == "inputs" and batches[kind].count == 1:
                raise _Interrupted

    interrupted = 0
    # The two expired keys share a simulated expiry. Only their SQL clock expression is
    # fixed. Wall and lock times are real. Both attempts use the product purge unchanged.
    with patch.dict(idempotency._NOW_MS, {store.backend: str(clock.epoch_ms())}):
        start = time.perf_counter_ns()
        with timing_the_lock() as locks, patch.object(store._db, "session", observed):
            try:
                summary = store.purge(DAYS, source="command")
            except _Interrupted:
                interrupted = batches["inputs"].rows
                summary = store.purge(DAYS, source="command")
        took = elapsed(start)
        peak = peak_bytes()
        require(bool(interrupted) == resume, "interruption did not run")
        totals = {**summary, "inputs": summary["inputs"] + interrupted}
        require(all(totals.get(k, 0) == v for k, v in expected.items()), "wrong sweep totals")
        empty = time.perf_counter_ns()
        again = store.purge(DAYS, source="command")
        empty_ms = elapsed(empty)
        require(not any(again.get(k, 0) for k in expected), "second sweep was not empty")
    left, after = _population(store, scenario)
    require(
        not any(left.values()) and after["parts"] == 3 and controls["parts"] == 9,
        "work left behind",
    )
    require(all(after[key] == controls[key] for key in left), "deleted a control")
    with store._db.snapshot() as db:
        inputs = count(db, "decision_inputs")
        datasets = db.all(
            "SELECT id, sealed, data, cases FROM store_datasets "
            "WHERE org = ? AND kind = 'improvement'",
            (HOT,),
        )
        events = groups(db, "audit_events", "event")
        require(
            events["input.purged"] == expected["inputs"]
            and events["note.erased"] == expected["notes"]
            and events["written.erased"] == 1
            and events["retention.purged"] == 2,
            "wrong deletion evidence",
        )
    # These development fixtures are synthetic. Use an independent, privileged
    # inspection to distinguish denial by the application from physical cleanup.
    require(len(datasets) == 1, "missing or ambiguous improvement evidence")
    dataset = datasets[0]
    require(dataset["sealed"] == 1, "unprotected synthetic copies")
    text = store.phi.open("dataset", dataset["data"], dataset["id"])[0]
    copies = [json.loads(line) for line in text.splitlines()]
    require(
        len(copies) == dataset["cases"] == fixture["expired_copies"]
        and digest(encoded(copies)) == fixture["copies_sha256"],
        "changed copies",
    )
    try:
        readable = len(AgentStore(store).dataset_records(HOT, dataset["id"]))
    except StoreError as refusal:
        require(refusal.status == 409, "unexpected source refusal")
        readable = 0
    else:
        require(False, "application admitted expired improvement sources")
    return {
        "elapsed_ms": took,
        "peak_at_sweep_bytes": peak,
        "empty_ms": empty_ms,
        "removed": expected,
        "batches": {name: values.result() for name, values in batches.items()},
        "interrupted_after_inputs": interrupted,
        "remaining_inputs": inputs,
        "remaining_copies": len(copies),
        "application_readable": readable,
        "removed_parts": controls["parts"] - after["parts"],
        "lock_sessions": locks.sessions,
        "wait_ms": locks.wait_ms,
        "held_ms": locks.held_ms,
    }
