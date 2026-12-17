# SPDX-License-Identifier: Apache-2.0
"""Batch 0's measuring tools for `mendari-engine/6` (notes/plans/e6-engine-6.md).

It times three things and holds each to a limit written before any was measured (`LIMITS`, the
plan's own table): the processor time a decision would spend to capture its replay member; what
readers fetch and how long sessions hold the chain's lock on records of both shapes; and the two
queue indexes at a million events, with decisions a second beside them (`scripts/bench_chain.py`):
automated ones, which write no entry of either index, and ones that wait, which write both.

**The mark stays `mendari-engine/5`.** A `/6`-shaped record is made here alone (`shaped`), in a
database this tool made and drops. No writer of the product stores one.

The rows are the demo's decisions, made once by the real engine, then copied with new ids,
organizations and times and written by the store's own `_prepared` and `_write`, many to a
statement: the chain, the sealed inputs and the notes are real, and the store verifies."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import shutil
import signal
import sqlite3
import string
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core import db, tenancy
from mendari.core import replay_wire as wire
from mendari.core.actions import Proposed
from mendari.core.audit import Answering
from mendari.core.audit._base import _sha_of_canonical
from mendari.core.canonical import canonical
from mendari.core.decision import DecisionResult
from mendari.core.phi import PhiPolicy
from mendari.core.replay_capture import from_attempt
from mendari.core.spec import AgentManifest, Outcome, Priority
from mendari.evals.harness import load_dataset
from mendari.providers import PROVIDER_TYPES, Provider, ProviderOutput
from tests.support.bench_data import (
    BACKENDS,
    JSON,
    ROOT,
    Borrowed,
    _databases,
    _postgres,
    _Targets,
    encoded,
    latencies,
    local_only,
    peak_bytes,
)
from tests.support.bench_data_engine import HOT, PRIORITIES, owner
from tests.support.bench_data_fixture import _storage
from tests.support.bench_scale_limits import Guard, Limits
from tests.support.child_env import measured
from tests.support.queue_layout import AGENT, MARKER, OWNER, indexes, settle
from tests.support.released import execute, postgres

FORMAT = "mendari-bench-engine-six/1"
FIVE, SIX = "five", "six"
PLAIN, INDEXED = "plain", "indexed"
STAGES = ("capture", "reads", "indexes", "rates")
READS = ("page", "stats", "summary", "workflow", "workflow_last", "verify")
LOCKS = ("review", "ask", "start", "outcome", "erasure")
CHAIN_BASELINE = ROOT / "tests/baselines/bench_chain.json"
WORKER = "from tests.support.engine_six_bench import _worker; _worker()"
DEMO = ROOT / "agents/portal-message-agent"
PHI = PhiPolicy(mode="encrypt", key=bytes(range(32)), hash_key=bytes(range(32, 64)))
LARGEST_PROPOSALS = 16  # the most one response proposes
PAGE = 500  # the queue's longest page
BATCH = 50  # decisions to a statement: under `db.LOCK_WRITE_BYTES`, and 500 events
DAYS = 28  # the decisions' span, inside the summary's 30 days

# The plan's table, and each figure's reason: notes/plans/e6-engine-6.md, batch 0.
LIMITS: Mapping[str, float] = {
    "capture.demo.p50_ms": 0.25,
    "capture.demo.p95_ms": 0.5,
    "capture.many.p50_ms": 2.5,
    "capture.many.p95_ms": 5,
    "capture.largest.p95_ms": 500,
    "reads.bytes_per_record": 2304,
    "reads.stats.extra_bytes": 0,
    "reads.page.rise_p50_ms": 25,
    "reads.page.p95_ms": 500,
    "reads.stats.rise_p50": 0.25,
    "reads.summary.rise_p50": 0.5,
    "reads.summary.p95_ms": 2000,
    "reads.workflow.rise_p50_ms": 5,
    "reads.workflow.p95_ms": 500,
    "reads.workflow_last.bytes_per_link": 56,
    "reads.workflow_last.rise_p50_ms": 5,
    "reads.workflow_last.p95_ms": 500,
    "reads.verify.rise_p50": 0.25,
    "reads.verify.p50_ms": 30000,
    "locks.rise_p50": 0.1,
    "locks.rise_p50_ms": 0.2,
    "locks.rise_p95": 0.2,
    "locks.rise_p95_ms": 1,
    "indexes.build_s": 120,
    "indexes.bytes_per_pending": 400,
    "indexes.page.p95_ms": 500,
    "indexes.page.rise_p50_ms": 25,
    "rates.fall": 0.05,
    "rates.waiting_fall": 0.05,
}

# What the machine must be before a run, and what the run may take of it.
LOAD_PER_CPU = 0.3
FREE_GIB = 60
SETTLE_S = 20 * 60
USAGE_SECONDS = 30  # between two looks at the server's disk while a worker runs
WORKER_LIMITS = Limits(
    rss_mib=3 * 1024, scratch_mib=24 * 1024, reserve_mib=FREE_GIB * 1024, worker_seconds=4 * 3600
)


@dataclass(frozen=True)
class Sizes:
    reads: int  # events in the stores whose reads and locks are timed
    indexes: int  # events in the stores whose indexes are
    rounds: int  # samples of each read on each store, but `verify`
    verify_rounds: int
    locks: int  # samples of each locked session on each store
    inserts: int  # pending decisions recorded, one at a time, on each store
    builds: int
    capture: int
    largest: int
    chain_runs: int  # runs of each layout
    chain_seconds: float
    chain_delays: tuple[float, ...] = (0.0, 1.0, 5.0)


REAL = Sizes(
    reads=100_000, indexes=1_000_000, rounds=40, verify_rounds=4, locks=200, inserts=400,
    builds=3, capture=2_000, largest=40, chain_runs=6, chain_seconds=8.0,
)  # fmt: skip


def smoke(events: int) -> Sizes:
    """Every stage, too small and too few to say anything of cost."""
    return Sizes(
        reads=events, indexes=events, rounds=3, verify_rounds=1, locks=5, inserts=5,
        builds=1, capture=30, largest=2, chain_runs=1, chain_seconds=0.5, chain_delays=(0.0,),
    )  # fmt: skip


def turns(arms: tuple[str, str], rounds: int) -> Iterator[tuple[str, str]]:
    """Which arm goes first, round by round: one, two, two, one."""
    for n in range(rounds):
        yield arms if n % 2 == 0 else (arms[1], arms[0])


# -- the decisions --------------------------------------------------------------------------


class _Answers(Provider):
    """Stands in for the demo's agent service: every label of every question, and proposals."""

    type = "agent"
    proposes = True
    proposals = 1

    def answer(self, inputs: Mapping[str, Any]) -> ProviderOutput:
        rng = random.Random(inputs["message"]["body"])
        answers = {}
        for name in self.questions:
            labels = self.questions[name].labels
            weights = [rng.random() for _ in labels]
            whole = sum(weights)
            shares = [weight / whole for weight in weights]
            answers[name] = self.make_answer(name, dict(zip(labels, shares, strict=True)))
        queues = ("refill", *(f"synthetic_{n}" for n in range(1, self.proposals)))
        actions = tuple(Proposed("assign_queue", {"queue": q}, slot="reader") for q in queues)
        return ProviderOutput(answers, actions=actions)


def _agent(questions: int, labels: int, rules: int, each: int) -> Agent:
    """The demo's actions and output under synthetic questions. An id and a digest of its own."""
    demo = load_agent(DEMO)
    raw = demo.manifest.model_dump()
    raw.update(id="mendari-test/engine-six", evaluation={}, rubrics={}, cds_hooks=None)
    names = [f"label_{n}" for n in range(labels)]
    raw["questions"] = {
        f"question_{n}": {"instructions": "Choose one.", "criteria": {k: k for k in names}}
        for n in range(questions)
    }
    raw["providers"]["reader"]["answers"] = list(raw["questions"])
    raw["policy"].update(
        primary="question_0",
        labels={name: {"allow_auto": False, "auto_threshold": 0.5} for name in names},
        rules=[
            {
                "name": f"rule_{n}",
                "reason": "Synthetic.",
                "when": {
                    "question": f"question_{n % questions}",
                    "labels": [names[(n + k) % labels] for k in range(each)],
                    "min_probability": 1.0,
                },
                "outcome": "HUMAN_REVIEW",
            }
            for n in range(rules)
        ],
    )
    return replace(demo, manifest=AgentManifest.model_validate(raw), digest="sha256:" + "6" * 64)


def _decided(agent: Agent, count: int, proposals: int = 1) -> list[tuple[Agent, DecisionResult]]:
    with (
        patch.dict(PROVIDER_TYPES, agent=_Answers),
        patch.object(_Answers, "proposals", proposals),
    ):
        engine = Decision(agent, origin_cap=False)
        return [
            (agent, engine.decide({"message": {"body": f"synthetic {n}"}})) for n in range(count)
        ]


def capture_cases(demo: int, largest: int) -> dict[str, list[tuple[Agent, DecisionResult]]]:
    """Real decisions of three agents: the demo's own test cases; one question of 255 labels,
    the manifest's most, under twenty rules; and one just inside the member's limits, whose
    values (100,000) are reached before its bytes."""
    agent = load_agent(DEMO)
    data = load_dataset(agent.path("data/test.jsonl"), name="test").records[:demo]
    engine = Decision(agent, origin_cap=False)
    return {
        "demo": [(agent, engine.decide(row["input"])) for row in data],
        "many": _decided(_agent(1, 255, 20, 5), min(demo, 50)),
        "largest": _decided(_agent(128, 128, 512, 16), largest, proposals=LARGEST_PROPOSALS),
    }


def values(document: Any) -> int:
    """A document's values as the member's reader counts them (`replay_wire.bounds`)."""
    if isinstance(document, dict):
        return 1 + sum(values(item) for item in document.values())
    if isinstance(document, list):
        return 1 + sum(values(item) for item in document)
    return 1


def embedded(record: JSON, member: bytes) -> JSON:
    return {**record, "policy_replay": json.loads(member), "record_format": wire.RECORD}


def added_ms(agent: Agent, result: DecisionResult) -> float:
    """The processor time a writer of `/6` would add to this decision before the lock: the
    member, its place in the record, and the longer canonical text and digest."""
    record = {**result.to_record(), "input": None}
    start = time.thread_time_ns()
    _sha_of_canonical(canonical(embedded(record, from_attempt(agent, result))))
    six = time.thread_time_ns()
    _sha_of_canonical(canonical(record))
    return (2 * six - start - time.thread_time_ns()) / 1_000_000


def measure_capture(sizes: Sizes) -> JSON:
    cases = capture_cases(demo=min(600, sizes.capture), largest=min(4, sizes.largest))
    samples: dict[str, list[float]] = {name: [] for name in cases}
    every = max(1, sizes.capture // sizes.largest)
    for made in cases.values():  # unrecorded: imports, caches and the first model builds
        for agent, result in made[:20]:
            wire.read(from_attempt(agent, result))  # an omission would cost little: refuse it
            added_ms(agent, result)
    for n in range(sizes.capture):
        for name in ("demo", "many", *(("largest",) if n % every == every - 1 else ())):
            made = cases[name]
            at = n // every if name == "largest" else n
            samples[name].append(added_ms(*made[at % len(made)]))
    sizes_of = {
        name: {
            "member_bytes_max": max(len(from_attempt(*case)) for case in made),
            "record_bytes_max": max(
                len(canonical({**result.to_record(), "input": None})) for _, result in made
            ),
        }
        for name, made in cases.items()
    }
    return {name: {**latencies(each), **sizes_of[name]} for name, each in samples.items()}


# -- the rows ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Template:
    """A decision the engine made, its input and the member of its attempt."""

    result: DecisionResult
    inputs: JSON
    member: bytes


@dataclass(frozen=True)
class Templates:
    waiting: tuple[tuple[Template, Template], ...]  # a decision that waits, and its follower
    blocked: tuple[Template, ...]
    automated: tuple[Template, ...]
    run: tuple[Template, ...]  # one workflow run, each decision after the last


def templates(cases: int = 240, run: int = 200) -> Templates:
    """The demo's first test cases decided by the real engine, in memory. Each decision that
    waits is made under one of four default priorities in turn: the queue is read by priority,
    and a copy whose priority were changed would no longer be what its member says."""
    agent = load_agent(DEMO)
    data = [r["input"] for r in load_dataset(agent.path("data/test.jsonl"), name="test").records]
    with closing(AuditStore(":memory:", phi=PHI)) as store:

        def decided(
            inputs: JSON,
            after: Sequence[str] = (),
            rejected: Sequence[str] = (),
            served: Agent = agent,
        ) -> Template:
            engine = Decision(served, store=store, origin_cap=False)
            result = engine.decide(inputs, after=after, rejected=rejected)
            return Template(result, inputs, from_attempt(served, result))

        def waits(n: int, inputs: JSON) -> tuple[Template, Template]:
            policy = agent.manifest.policy.model_copy(
                update={"default_priority": Priority(PRIORITIES[n % 4])}
            )
            served = replace(agent, manifest=agent.manifest.model_copy(update={"policy": policy}))
            root = decided(inputs, served=served)
            return root, decided(inputs, [root.result.id], served=served)

        made = [decided(inputs) for inputs in data[:cases]]
        roots = [
            t for t in made if t.result.outcome is Outcome.HUMAN_REVIEW and t.result.recommendation
        ]
        chain = [roots[0]]
        while len(chain) < run:
            chain.append(decided(data[len(chain)], [chain[-1].result.id]))
        found = Templates(
            tuple(waits(n, root.inputs) for n, root in enumerate(roots[:40])),
            # No rule of the demo blocks: these are inputs a standards check refused.
            tuple(decided(t.inputs, rejected=["synthetic"]) for t in made[:20]),
            tuple(t for t in made if t.result.outcome is Outcome.AUTO),
            tuple(chain),
        )
    blocked = all(t.result.outcome is Outcome.BLOCK for t in found.blocked)
    if not blocked or not found.automated:
        raise ValueError("the demo no longer gives each outcome")
    return found


def _id(rng: random.Random) -> str:
    return str(uuid.UUID(bytes=rng.randbytes(16), version=4))


def _copy(
    template: Template,
    rng: random.Random,
    *,
    at: datetime,
    agent_id: str | None = None,
    ids: Mapping[str, str] | None = None,
) -> Template:
    """The same decision at another time under new ids. `ids`: the copies of those it follows."""
    result = template.result
    link, reasons = result.workflow_run, result.reasons
    if link is not None:
        assert ids is not None
        for item in link.upstream:  # a reason names an earlier decision by its id's start
            reasons = tuple(text.replace(item.id[:8], ids[item.id][:8]) for text in reasons)
        link = replace(
            link,
            id=ids[link.id],
            after=tuple(ids[name] for name in link.after),
            upstream=tuple(replace(item, id=ids[item.id]) for item in link.upstream),
        )
    copied = replace(
        result,
        id=_id(rng),
        created_at=at.isoformat(timespec="milliseconds"),
        latency_ms=rng.randrange(1_000, 100_000) / 1_000,  # no clock's: two processes agree
        agent_id=agent_id or result.agent_id,
        actions=None
        if result.actions is None
        else tuple(replace(action, id=_id(rng)) for action in result.actions),
        workflow_run=link,
        reasons=reasons,
    )
    return replace(template, result=copied)


def _traffic(made: Templates, rng: random.Random, base: datetime, step: timedelta) -> Iterator[
    tuple[str, Template]
]:  # fmt: skip
    """Decisions without end, each with its organization: E7's shares (`owner`), two in ten
    waiting for a person, the second after the first, and one blocked. The long run is first."""
    n = 0

    def placed(
        template: Template, agent: str | None = None, ids: Mapping[str, str] | None = None
    ) -> Template:
        nonlocal n
        n += 1
        return _copy(template, rng, at=base + n * step, agent_id=agent, ids=ids)

    ids: dict[str, str] = {}
    for template in made.run:
        copied = placed(template, ids=ids)
        ids[template.result.id] = copied.result.id
        yield HOT, copied
    group = 0
    while True:
        agent = made.run[0].result.agent_id + ("-night" if group % 5 == 4 else "")
        root, follower = made.waiting[group % len(made.waiting)]
        first = placed(root, agent)
        yield owner(group, 0), first
        linked = {root.result.id: first.result.id}
        yield owner(group, 1), placed(follower, agent, linked)
        yield owner(group, 2), placed(made.blocked[group % len(made.blocked)], agent)
        for slot in range(3, 10):
            at = 7 * group + slot - 3
            yield owner(group, slot), placed(made.automated[at % len(made.automated)], agent)
        group += 1


@contextmanager
def shaped(arm: str) -> Iterator[dict[str, bytes]]:
    """While it is open, `DecisionResult.to_record` gives a `/6`-shaped record for each decision
    whose member the caller puts in the dictionary, and only in the arm that asks for it."""
    members: dict[str, bytes] = {}
    original = DecisionResult.to_record

    def to_record(result: DecisionResult) -> JSON:
        return embedded(original(result), members[result.id])

    if arm == SIX:
        with patch.object(DecisionResult, "to_record", to_record):
            yield members
    elif arm == FIVE:
        yield members
    else:
        raise ValueError("the record is of one shape or the other")


def _write(store: AuditStore, batch: Sequence[tuple[str, Template]]) -> int:
    """Record decisions as the store does, many to a statement. How many events they chain."""
    prepared = []
    for org, template in batch:
        with tenancy.acting_for(org):
            prepared.append(
                store._prepared(
                    template.result,
                    template.inputs,
                    store_input="full",
                    answer=Answering(bytes(32)),
                )
            )
    epoch = store._unremembered_epoch()
    marking = store._marking(epoch)
    with store._db.session(exclusive=True, reads=store._opening_read(prepared, epoch)) as session:
        written = store._write(session, prepared, epoch=epoch, marking=marking)
    if written.epoch is not None:
        store._hash_epoch = written.epoch
    return written.inserts[-1].count


def fill(target: str, arm: str, made: Templates, events: int, base: str, seed: int = 41) -> JSON:
    """At least `events` chained events in an empty database: the same decisions in either arm."""
    rng = random.Random(seed)
    # Close to two events a decision: the times stay inside the days the summary reads.
    traffic = _traffic(
        made, rng, datetime.fromisoformat(base), timedelta(days=DAYS) / max(1, events)
    )
    chained = decisions = 0
    with AuditStore(target, phi=PHI) as store, shaped(arm) as members:
        with store._db.snapshot() as session:
            if session.one("SELECT 1 AS n FROM decisions LIMIT 1"):
                raise ValueError("only an empty database is filled")
        while chained < events:
            batch = [next(traffic) for _ in range(BATCH)]
            members.clear()
            members.update({t.result.id: t.member for _, t in batch})
            chained += _write(store, batch)
            decisions += len(batch)
        with store._db.snapshot() as session:
            counted = session.one(
                "SELECT COUNT(*) AS decisions, "
                "SUM(CASE WHEN review_status = 'pending' THEN 1 ELSE 0 END) AS pending, "
                "(SELECT COUNT(*) FROM audit_events) AS events FROM decisions"
            )
    if not counted or counted["events"] != chained or counted["decisions"] != decisions:
        raise ValueError("the rows written are not the rows kept")
    return {name: int(value) for name, value in counted.items()}


# -- reads and locks on both shapes -----------------------------------------------------------


@contextmanager
def _fetched() -> Iterator[list[int]]:
    """The bytes of every value the sessions' reads returned. Never open around a timed read."""
    total = [0]

    def counting(original: Callable[..., list[JSON]]) -> Callable[..., list[JSON]]:
        def counted(session: db.Session, sql: str, params: Sequence[Any] = ()) -> list[JSON]:
            found = original(session, sql, params)
            total[0] += sum(db.param_bytes(value) for row in found for value in row.values())
            return found

        return counted

    with (
        patch.object(db.SqliteSession, "all", counting(db.SqliteSession.all)),
        patch.object(db.PostgresSession, "all", counting(db.PostgresSession.all)),
    ):
        yield total


def _reads(store: AuditStore, agent_id: str, first: str, last: str) -> dict[str, Callable[[], int]]:
    """Each read, and how many records it fetches. A workflow run is opened by its `first`
    decision, whose member is the run's smallest, and by its `last`, whose member lists every
    other: the read fetches the record of the decision it is given."""

    def in_hot(read: Callable[[], int]) -> Callable[[], int]:
        def reading() -> int:
            with tenancy.acting_for(HOT):
                return read()

        return reading

    def verify() -> int:
        checked = store.verify(notes=True)
        if not checked["ok"]:
            raise ValueError("the store does not verify")
        return 0

    def stats() -> int:
        if not store.stats()["decisions"]:
            raise ValueError("no statistics")
        return 0

    def workflow(opened: str) -> int:
        found = store.workflow_run(opened)
        if found is None or len(found["decisions"]) < 2:
            raise ValueError("no workflow run")
        return 1

    return {
        "page": in_hot(lambda: len(store.pending_reviews(limit=PAGE))),
        "stats": in_hot(stats),
        "summary": in_hot(lambda: int(store.validation_summary(agent_id)["total"])),
        "workflow": in_hot(lambda: workflow(first)),
        "workflow_last": in_hot(lambda: workflow(last)),
        "verify": verify,
    }


def _elapsed_ms(work: Callable[[], object]) -> float:
    start = time.perf_counter_ns()
    work()
    return (time.perf_counter_ns() - start) / 1_000_000


def _held_ms(work: Callable[[], object]) -> float:
    with db.timing_the_lock() as held:
        work()
    if held.sessions != 1 or held.held_ms <= 0:
        raise ValueError("not one session under the chain's lock")
    return held.held_ms


class _Desk:
    """What people and runners do to one store's decisions, each in one locked session."""

    def __init__(self, store: AuditStore, agent: Agent) -> None:
        self.store = store
        self.agent = agent
        self.engine = Decision(agent, store=store, origin_cap=False)
        self.released: dict[str, str] = {}

    def review(self, decision_id: str) -> float:
        shown = self.store.get(decision_id)
        assert shown is not None
        held = {a["id"]: a["name"] for a in shown["actions"] if a["disposition"] == "held"}
        self.released[decision_id] = next(
            i for i, name in held.items() if name == "send_acknowledgement"
        )
        return _held_ms(
            lambda: self.store.resolve_review(
                decision_id,
                final_label=shown["recommendation"],
                reviewer="bench",
                note="synthetic",
                texts={o["name"]: "withhold" for o in shown.get("outputs", ())},
                release_actions=list(held),
            )
        )

    def start(self, decision_id: str) -> float:
        action = self.released[decision_id]
        start_id = str(uuid.uuid4())
        return _held_ms(
            lambda: self.engine.start_action(
                decision_id, action, digest=self.agent.digest, runner="bench", start_id=start_id
            )
        )

    def ask(self, decision_id: str) -> float:
        return _held_ms(
            lambda: self.engine.authorize_action(
                decision_id, "assign_queue", {"queue": "front_desk"}
            )
        )

    def outcome(self, decision_id: str) -> float:
        row = self.store.get(decision_id)
        assert row is not None
        return _held_ms(
            lambda: self.store.record_outcome(
                decision_id, final_label=row["recommendation"], source="ehr", recorded_by="bench"
            )
        )

    def erasure(self, decision_id: str) -> float:
        return _held_ms(
            lambda: self.store.erase_input(decision_id, erased_by="bench", reason="request")
        )


def _chosen(store: AuditStore, agent_id: str, where: str, count: int) -> list[str]:
    """Decisions to work on, the same in both stores: their ids are."""
    with store._db.snapshot() as session:
        found = session.all(
            f"SELECT d.id FROM decisions d WHERE d.agent_id = ? AND d.org = ? AND {where} "
            "ORDER BY d.id LIMIT ?",
            (agent_id, HOT, count),
        )
    if len(found) < count:
        raise ValueError("too few decisions to time")
    return [str(row["id"]) for row in found]


def _longest_run(store: AuditStore) -> tuple[str, str, int]:
    """The store's longest workflow run: its first decision, its last, and how many there are.
    Each was made after the one before it, so the last follows all the others."""
    with store._db.snapshot() as session:
        run = session.one(
            "SELECT workflow_run_id AS id, COUNT(*) AS n FROM decisions "
            "WHERE workflow_run_id IS NOT NULL GROUP BY workflow_run_id ORDER BY n DESC LIMIT 1"
        )
        assert run is not None
        last = session.one(
            "SELECT id FROM decisions WHERE workflow_run_id = ? ORDER BY created_at DESC LIMIT 1",
            (run["id"],),
        )
    assert last is not None
    opened = store.get(str(last["id"]))
    assert opened is not None
    return str(run["id"]), str(last["id"]), len(opened["record"]["workflow_run"]["upstream"])


def _autovacuum(target: str) -> str | None:
    if not postgres(target):
        return None
    import psycopg

    with psycopg.connect(target) as served:
        row = served.execute("SHOW autovacuum").fetchone()
    assert row is not None
    return str(row[0])


def compare_shapes(five: str, six: str, sizes: Sizes) -> JSON:
    """Each read and each locked session on `/5` and `/6`-shaped rows, in alternating order.
    Both stores are settled first: they were filled one after the other, and a server's own
    vacuum, left to itself, has done with the first while it still works on the second."""
    for target in (five, six):
        settle(target)
    agent = load_agent(DEMO)
    agent_id = agent.id
    arms = (FIVE, SIX)
    with AuditStore(five, phi=PHI) as first, AuditStore(six, phi=PHI) as second:
        stores = {FIVE: first, SIX: second}
        storage = {arm: _storage(stores[arm], five if arm == FIVE else six) for arm in arms}
        root, last, links = _longest_run(first)
        reads = {arm: _reads(stores[arm], agent_id, root, last) for arm in arms}
        counts = first._db.select(db.Read("SELECT COUNT(*) AS n FROM decisions"))
        made: JSON = {
            "storage": storage, "autovacuum": _autovacuum(five), "reads": {}, "locks": {}
        }  # fmt: skip
        for name in READS:
            fetched, records = {}, {}
            for arm in arms:  # unrecorded: it counts the bytes and warms both stores alike
                with _fetched() as total:
                    records[arm] = reads[arm][name]()
                fetched[arm] = total[0]
            if records[FIVE] != records[SIX]:
                raise ValueError("the two stores answered differently")
            times: dict[str, list[float]] = {arm: [] for arm in arms}
            for order in turns(arms, sizes.verify_rounds if name == "verify" else sizes.rounds):
                for arm in order:
                    times[arm].append(_elapsed_ms(reads[arm][name]))
            figures: JSON = {arm: latencies(times[arm]) for arm in arms}
            extra = fetched[SIX] - fetched[FIVE]
            figures.update(bytes=fetched, extra_bytes=extra)
            if name != "stats":
                whole = int(counts[0]["n"]) if name == "verify" else records[SIX]
                figures.update(records=whole, extra_bytes_per_record=extra / whole)
            if name == "workflow_last":
                figures["links"] = links
            made["reads"][name] = figures
        waiting = _chosen(
            first,
            agent_id,
            "d.review_status = 'pending' AND d.recommendation IS NOT NULL AND EXISTS (SELECT 1 "
            "FROM audit_events e WHERE e.decision_id = d.id AND e.event = 'action.proposed' "
            "AND e.payload LIKE '%send_acknowledgement%')",
            sizes.locks,
        )
        automated = _chosen(first, agent_id, "d.outcome = 'AUTO'", 3 * sizes.locks)
        work = {
            "review": waiting,
            "start": waiting,
            "ask": automated[: sizes.locks],
            "outcome": automated[sizes.locks : 2 * sizes.locks],
            "erasure": automated[2 * sizes.locks :],
        }
        desks = {arm: _Desk(stores[arm], agent) for arm in arms}
        for name, ids in work.items():
            held: dict[str, list[float]] = {arm: [] for arm in arms}
            for decision_id, order in zip(ids, turns(arms, len(ids)), strict=True):
                for arm in order:
                    held[arm].append(getattr(desks[arm], name)(decision_id))
            made["locks"][name] = {arm: latencies(held[arm]) for arm in arms}
    return made


# -- the indexes ------------------------------------------------------------------------------


def _index_bytes(target: str, name: str) -> int:
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as served:
            row = served.execute("SELECT pg_relation_size(%s::regclass)", (name,)).fetchone()
    else:
        with closing(sqlite3.connect(target)) as local:
            row = local.execute("SELECT SUM(pgsize) FROM dbstat WHERE name = ?", (name,)).fetchone()
    assert row is not None and row[0]
    return int(row[0])


def build_indexes(target: str, rounds: int) -> JSON:
    """Build both, several times, each first in turn. The last pair stays, with its layout."""
    statements = dict(zip((OWNER, AGENT), indexes(target), strict=True))
    built: list[dict[str, float]] = []
    for n, order in enumerate(turns((OWNER, AGENT), rounds)):
        if n:
            execute(target, *(f"DROP INDEX {name}" for name in order))
        settle(target)
        built.append({})
        for name in order:
            start = time.perf_counter()
            execute(target, statements[name])
            built[-1][name] = time.perf_counter() - start
    size = {name: _index_bytes(target, name) for name in (OWNER, AGENT)}
    execute(target, MARKER)
    return {"each_s": built, "build_s": [sum(each.values()) for each in built], "bytes": size}


def _page(store: AuditStore) -> list[JSON]:
    with tenancy.acting_for(HOT):
        return store.query(review_status="pending", limit=PAGE)


def compare_indexes(plain: str, indexed: str, made: Templates, sizes: Sizes, base: str) -> JSON:
    """Two stores of the same rows, the second given the indexes: the page and the insert."""
    found = build_indexes(indexed, sizes.builds)
    for target in (plain, indexed):
        settle(target)
    arms = (PLAIN, INDEXED)
    rng = random.Random(6)
    at = datetime.fromisoformat(base) + timedelta(days=DAYS, hours=1)
    with AuditStore(plain, phi=PHI) as first, AuditStore(indexed, phi=PHI) as second:
        stores = {PLAIN: first, INDEXED: second}
        if [store._db.layout_revision for store in stores.values()] != [0, 1]:
            raise ValueError("not the layouts to compare")
        (pending,) = first._db.select(
            db.Read("SELECT COUNT(*) AS n FROM decisions WHERE review_status = 'pending'")
        )
        same = _page(first) == _page(second)  # and warms both
        pages: dict[str, list[float]] = {arm: [] for arm in arms}
        for order in turns(arms, sizes.rounds):
            for arm in order:
                pages[arm].append(_elapsed_ms(lambda arm=arm: _page(stores[arm])))  # type: ignore[misc]
        held: dict[str, list[float]] = {arm: [] for arm in arms}
        whole: dict[str, list[float]] = {arm: [] for arm in arms}
        with shaped(SIX) as members:
            for n, order in enumerate(turns(arms, sizes.inserts)):
                root = made.waiting[n % len(made.waiting)][0]
                new = _copy(root, rng, at=at + n * timedelta(seconds=1))
                members[new.result.id] = new.member
                for arm in order:
                    store = stores[arm]
                    with tenancy.acting_for(owner(n, 0)):
                        start = time.perf_counter_ns()
                        held[arm].append(
                            _held_ms(
                                lambda store=store, new=new: store.record(  # type: ignore[misc]
                                    new.result, new.inputs, store_input="full"
                                )
                            )
                        )
                        whole[arm].append((time.perf_counter_ns() - start) / 1_000_000)
        same = same and _page(first) == _page(second)
        storage = {
            arm: _storage(stores[arm], t) for arm, t in zip(arms, (plain, indexed), strict=True)
        }
    return {
        **found,
        "pending": int(pending["n"]),
        "bytes_per_pending": sum(found["bytes"].values()) / int(pending["n"]),
        "page": {**{arm: latencies(pages[arm]) for arm in arms}, "same": same},
        "insert": {arm: latencies(held[arm]) for arm in arms},
        "insert_whole": {arm: latencies(whole[arm]) for arm in arms},
        "storage": storage,
    }


def longest_ids(target: str, made: Templates) -> JSON:
    """Postgres refuses an index entry past a third of a page. The longest agent id the `/5`
    catalog takes, beside the longest organization, must fit the two queue indexes too. Random
    letters, so that nothing compresses."""
    import psycopg

    rng = random.Random(41)
    letters = "".join(rng.choices(string.ascii_lowercase + string.digits, k=8_192))
    org = "o" + letters[-(tenancy.MAX_ORG_BYTES - 1) :]
    root = made.waiting[0][0]

    def recorded(store: AuditStore, length: int) -> bool:
        new = _copy(root, rng, at=datetime.now(UTC), agent_id="a/" + letters[: length - 2])
        members[new.result.id] = new.member
        try:
            with tenancy.acting_for(org):
                store.record(new.result, new.inputs, store_input="full")
        except psycopg.errors.ProgramLimitExceeded:
            return False
        return True

    with shaped(SIX) as members:
        with AuditStore(target, phi=PHI) as store:
            low, high = 3, len(letters)
            if not recorded(store, low) or recorded(store, high):
                raise ValueError("no bound to find")
            while high - low > 1:
                middle = (low + high) // 2
                low, high = (middle, high) if recorded(store, middle) else (low, middle)
        # The rows the search left hold the longest ids, so each build meets them too.
        try:
            execute(target, "BEGIN", *indexes(target), MARKER, "COMMIT")
        except psycopg.errors.ProgramLimitExceeded:
            inserted = found = False
        else:
            with AuditStore(target, phi=PHI) as store:
                inserted = recorded(store, low)
                agent_id = "a/" + letters[: low - 2]
                with tenancy.acting_for(org):
                    rows = store.query(review_status="pending", agent_id=agent_id, limit=PAGE)
                found = len(rows) == 2 and all(row["agent_id"] == agent_id for row in rows)
    return {
        "inserted": inserted and found,
        "found": found,
        "agent_chars": low,
        "organization_bytes": len(org.encode()),
        "decision_id_chars": 36,
    }


# -- holding the figures to their limits --------------------------------------------------------


def _name(row: Mapping[str, Any], callers: str) -> str:
    return f"{row['target']}, {row['delay_ms']:g} ms, {row['processes']} proc, {callers}"


def falls(plain: JSON, after: JSON, kept: JSON, *, waiting: bool = False) -> list[JSON]:
    """How far decisions a second fell with the indexes, and how far they may (None: reported
    only). At 0 ms with 8 and 28 callers: 5%, or the plain runs' own spread where it is wider.
    At 1 and 5 ms: the figure's own tolerance in the kept baseline, which is of automated
    decisions. `waiting`: these are of decisions that wait for a person, under their own limit."""
    limit = "rates.waiting_fall" if waiting else "rates.fall"
    own = {
        _name(row, callers): got.get("tolerance")
        for row in kept["rows"]
        for callers, got in row["callers"].items()
    }
    lines = []
    for before, now in zip(plain["rows"], after["rows"], strict=True):
        for callers, was in before["callers"].items():
            name = _name(before, callers)
            allowed = None if waiting else own.get(name)
            if not before["delay_ms"]:
                runs = was["decisions_per_s_runs"]
                wide = (max(runs) - min(runs)) / was["decisions_per_s"]
                allowed = max(LIMITS[limit], wide) if callers in ("8", "28") else None
            rate = now["callers"][callers]["decisions_per_s"]
            lines.append(
                {
                    "figure": f"waiting, {name}" if waiting else name,
                    "limit": limit,
                    "plain": was["decisions_per_s"],
                    "indexed": rate,
                    "fall": 1 - rate / was["decisions_per_s"],
                    "allowed": allowed,
                }
            )
    return lines


def judge(report: JSON, stages: Sequence[str] = STAGES) -> list[JSON]:
    """Each of these stages' figures against its limit. A figure that is missing raises: it is
    never a pass."""
    lines: list[JSON] = []

    def held(figure: str, value: float, limit: float, *names: str) -> None:
        lines.append(
            {
                "figure": figure,
                "measured": value,
                "limit": limit,
                "limits": names,
                "holds": value <= limit,
            }
        )

    def at_most(figure: str, value: float, name: str) -> None:
        held(figure, value, LIMITS[name], name)

    def lock(figure: str, one: JSON, two: JSON) -> None:
        for p in ("p50", "p95"):
            share, floor = f"locks.rise_{p}", f"locks.rise_{p}_ms"
            allowed = max(LIMITS[share] * one[f"{p}_ms"], LIMITS[floor])
            rise = two[f"{p}_ms"] - one[f"{p}_ms"]
            held(f"{figure} {p} rise", round(rise, 6), allowed, share, floor)

    def read(figure: str, name: str, got: JSON) -> None:
        five, six = got[FIVE], got[SIX]
        if name == "stats":
            at_most(f"{figure} bytes", got["extra_bytes"], "reads.stats.extra_bytes")
        elif name == "workflow_last":
            link = f"reads.{name}.bytes_per_link"
            allowed = LIMITS["reads.bytes_per_record"] + LIMITS[link] * got["links"]
            held(f"{figure} bytes", got["extra_bytes_per_record"], allowed, link)
        else:
            at_most(f"{figure} bytes", got["extra_bytes_per_record"], "reads.bytes_per_record")
        rise = round(six["p50_ms"] - five["p50_ms"], 6)
        if f"reads.{name}.rise_p50" in LIMITS:
            rise = round(rise / five["p50_ms"], 6)
            at_most(f"{figure} p50 rise", rise, f"reads.{name}.rise_p50")
        else:
            at_most(f"{figure} p50 rise", rise, f"reads.{name}.rise_p50_ms")
        for p in ("p50", "p95"):
            if f"reads.{name}.{p}_ms" in LIMITS:
                at_most(f"{figure} {p}", six[f"{p}_ms"], f"reads.{name}.{p}_ms")

    if "capture" in stages:
        for name in LIMITS:
            if name.startswith("capture."):
                _, case, p = name.split(".")
                at_most(name, report["capture"][case][p], name)
    for backend in BACKENDS if "reads" in stages else ():
        taken = report["reads"][backend]
        for name in READS:
            read(f"{backend} {name}", name, taken["reads"][name])
        for op in LOCKS:
            got = taken["locks"][op]
            lock(f"{backend} {op} lock", got[FIVE], got[SIX])
    for backend in BACKENDS if "indexes" in stages else ():
        got = report["indexes"][backend]
        at_most(f"{backend} index builds", max(got["build_s"]), "indexes.build_s")
        at_most(f"{backend} index size", got["bytes_per_pending"], "indexes.bytes_per_pending")
        page = got["page"]
        rise = round(page[INDEXED]["p50_ms"] - page[PLAIN]["p50_ms"], 6)
        at_most(f"{backend} 500-row page p50 rise", rise, "indexes.page.rise_p50_ms")
        at_most(f"{backend} 500-row page p95", page[INDEXED]["p95_ms"], "indexes.page.p95_ms")
        held(f"{backend} 500-row page content", int(page["same"] is not True), 0)
        lock(f"{backend} pending insert", got["insert"][PLAIN], got["insert"][INDEXED])
        if backend == "postgres":
            held("postgres longest ids", int(got["longest_ids"]["inserted"] is not True), 0)
    for kind in ("automated", "waiting") if "rates" in stages else ():
        for line in report["rates"][kind]:
            if line["allowed"] is not None:
                held(f"rates {line['figure']}", line["fall"], line["allowed"], line["limit"])
    return lines


# -- the run ------------------------------------------------------------------------------------


def refusals(*, load: Sequence[float], cpus: int, free: int, dirty: bool) -> list[str]:
    """Why this machine, now, is none to measure on."""
    said = []
    most = LOAD_PER_CPU * cpus
    if max(load[:2]) > most:
        said.append(
            f"the load is {load[0]:.1f} over one minute and {load[1]:.1f} over five: past "
            f"{most:.1f}, other work is running"
        )
    if free < FREE_GIB * 1024**3:
        said.append(f"{free / 1024**3:.0f} GiB are free, less than {FREE_GIB} GiB")
    if dirty:
        said.append("the checkout is not its commit: commit or remove what differs")
    return said


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


def _machine() -> JSON:
    return {
        "load": os.getloadavg(),
        "cpus": os.cpu_count() or 1,
        "free": shutil.disk_usage(ROOT).free,
        "dirty": bool(_git("status", "--porcelain")),
    }


def _quiet(stage: str) -> None:
    """Wait for the load a stage of this run left to fall. Never measure beside what stays."""
    until = time.monotonic() + SETTLE_S
    while why := [line for line in refusals(**{**_machine(), "dirty": False}) if "load" in line]:
        if time.monotonic() > until:
            raise RuntimeError(f"{stage}: {why[0]}")
        time.sleep(10)


def _worker() -> None:
    """One job in a fresh process, on databases of this run alone."""
    sys.addaudithook(local_only)
    request = json.load(sys.stdin)
    sizes = Sizes(**{**request["sizes"], "chain_delays": tuple(request["sizes"]["chain_delays"])})
    job, targets, base = request["job"], request["targets"], request["base"]
    try:
        if job == "capture":
            result = measure_capture(sizes)
        elif job == "shapes":
            result = compare_shapes(targets[0], targets[1], sizes)
        else:
            made = templates(run=max(5, min(200, sizes.reads // 40)))
            if job == "fill":
                start = time.perf_counter()
                result = fill(targets[0], request["arm"], made, request["events"], base)
                result["fill_s"] = time.perf_counter() - start
            elif job == "indexes":
                result = compare_indexes(targets[0], targets[1], made, sizes, base)
            elif job == "longest":
                result = longest_ids(targets[0], made)
            else:
                raise ValueError("unknown job")
        result["peak_rss_bytes"] = peak_bytes()
    except Exception:
        # Synthetic rows only. The random password of a disposable server is in no message.
        result = {"worker_failed": traceback.format_exc()[-4000:]}
    print(json.dumps(result))


class _Seldom:
    """The size and free space of this run's server, which only a `docker exec` of `du` over its
    whole data directory tells. While a worker runs (`working`), at most every `USAGE_SECONDS`:
    the guard asks twice a second, and the work beside it is timed."""

    def __init__(self, usage: Callable[[], tuple[int, int]]) -> None:
        self.usage = usage
        self.working = False
        self.at = 0.0
        self.last: tuple[int, int] | None = None

    def __call__(self) -> tuple[int, int]:
        if not self.working or self.last is None or time.monotonic() - self.at >= USAGE_SECONDS:
            self.last, self.at = self.usage(), time.monotonic()
        return self.last


def _queues(taken: Mapping[str, Sequence[JSON]], *, waiting: bool) -> dict[str, list[list[JSON]]]:
    """What each arm's runs left in the queue, once every one is known to be what was asked for:
    the indexes in the arm that names them alone, holding every decision that waits."""
    for arm, runs in taken.items():
        for one in runs:
            if (one["queue_indexes"], one["waiting"]) != (arm == INDEXED, waiting):
                raise ValueError("bench_chain measured not the decisions or the layout asked for")
            for row in one["rows"] if arm == INDEXED else ():
                if any(row["queue"][name] != row["queue"]["pending"] for name in (OWNER, AGENT)):
                    raise ValueError("an index does not hold every decision that waits")
    return {
        arm: [[row["queue"] for row in one["rows"] if "queue" in row] for one in runs]
        for arm, runs in taken.items()
    }


@dataclass
class _Run:
    sizes: Sizes
    evidence: bool
    guard: Guard
    borrowed: Borrowed | None
    base: str

    def job(self, job: str, *targets: str, **more: Any) -> JSON:
        print(f"{datetime.now():%H:%M:%S} {job} {more.get('arm', '')}", file=sys.stderr, flush=True)
        request = {
            "job": job, "targets": targets, "sizes": asdict(self.sizes), "base": self.base, **more
        }  # fmt: skip
        output = self.watched(
            [sys.executable, "-c", WORKER], env=self.env(), request=encoded(request)
        )
        result: JSON = json.loads(output.splitlines()[-1])
        if "worker_failed" in result:
            raise RuntimeError(result["worker_failed"])
        self.guard.check_rss(result["peak_rss_bytes"])
        return result

    def watched(self, args: Sequence[str], *, env: dict[str, str], request: bytes) -> bytes:
        """A worker under the guard, whose limits are checked whole before it and after."""
        self.guard.check()
        usage = self.guard.postgres
        if isinstance(usage, _Seldom):
            usage.working = True
        try:
            output = self.guard.run(args, cwd=ROOT, env=env, request=request)
        finally:
            if isinstance(usage, _Seldom):
                usage.working = False
        self.guard.check()
        return output

    def env(self) -> dict[str, str]:
        """No inherited deployment, provider or credential."""
        root = str(self.guard.root)
        return measured(
            {
                "HOME": root,
                "TMPDIR": root,
                "TZ": "UTC",
                "PATH": os.environ["PATH"],
                "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{ROOT}",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )

    @contextmanager
    def databases(self, backend: str, *, autovacuum: bool = True) -> Iterator[_Targets]:
        """A stage's own, gone with it: a server of this run's, or files in a folder. Without
        `autovacuum` the server's own vacuum never starts: the stage settles its stores itself
        (`settle`), and none is vacuumed beside its samples. A borrowed server keeps its own."""
        if backend == "postgres" and self.borrowed is None:
            name = f"mendari-engine-six-evidence-{uuid.uuid4().hex[:8]}"
            settings = () if autovacuum else ("autovacuum=off",)
            with _postgres(self.guard, name=name, settings=settings) as made:
                if self.guard.postgres is not None:
                    self.guard.postgres = _Seldom(self.guard.postgres)
                yield made
            return
        with (
            tempfile.TemporaryDirectory(dir=self.guard.root) as folder,
            _databases(Path(folder), backend, self.guard, self.borrowed) as made,
        ):
            yield made

    def reads(self, backend: str) -> JSON:
        with self.databases(backend, autovacuum=False) as made:
            targets = made("seed"), made("rebuild")
            filled = [
                self.job("fill", target, arm=arm, events=self.sizes.reads)
                for target, arm in zip(targets, (FIVE, SIX), strict=True)
            ]
            found = {"filled": filled, **self.job("shapes", *targets)}
            return found

    def indexes(self, backend: str) -> JSON:
        with self.databases(backend, autovacuum=False) as made:
            plain = made("seed")
            filled = self.job("fill", plain, arm=SIX, events=self.sizes.indexes)
            indexed = made("queue")  # a copy of the seed, whose writer has exited
            found = {"filled": filled, **self.job("indexes", plain, indexed)}
            made.release("queue")
            if backend == "postgres":
                found["longest_ids"] = self.job("longest", made("rebuild"))
                made.release("rebuild")
            return found

    def chain(
        self, url: str, delays: Sequence[float], template: str | None = None
    ) -> dict[str, list[JSON]]:
        """`scripts/bench_chain.py` itself, plain and indexed in turn, one run at a time: of
        automated decisions on new databases, or of ones that wait on copies of `template`."""
        taken: dict[str, list[JSON]] = {PLAIN: [], INDEXED: []}
        kind = "waiting" if template else "automated"
        for order in turns((PLAIN, INDEXED), self.sizes.chain_runs):
            for arm in order:
                print(f"{datetime.now():%H:%M:%S} {kind} {arm}", file=sys.stderr, flush=True)
                out = self.guard.root / f"chain-{kind}-{arm}-{len(taken[arm])}.json"
                self.watched(
                    [
                        sys.executable,
                        str(ROOT / "scripts/bench_chain.py"),
                        f"--delays={','.join(f'{d:g}' for d in delays)}",
                        f"--seconds={self.sizes.chain_seconds}",
                        f"--json={out}",
                        *(["--waiting", f"--template={template}"] if template else []),
                        *(["--queue-indexes"] if arm == INDEXED else []),
                    ],
                    env={**self.env(), "MENDARI_TEST_DATABASE_URL": url},
                    request=b"",
                )
                taken[arm].append(json.loads(out.read_bytes()))
        return taken

    def rates(self) -> JSON:
        """Decisions a second on both layouts. Automated ones, on new databases, write no entry
        of either index: they show only that the indexes cost such a decision nothing. Ones that
        wait for a person write both, on copies of a store of the index stage's size."""
        from scripts import bench_chain

        kept = json.loads(CHAIN_BASELINE.read_bytes())
        with self.databases("postgres") as made:
            automated = self.chain(made("seed"), self.sizes.chain_delays)
        with self.databases("postgres", autovacuum=False) as made:
            seed = made("seed")
            filled = self.job("fill", seed, arm=SIX, events=self.sizes.indexes)
            settle(seed)
            name = urlsplit(seed).path.removeprefix("/")
            waiting = self.chain(made("rebuild"), (0.0,), template=name)
        found: JSON = {"filled": filled, "queues": {}}
        for kind, taken in (("automated", automated), ("waiting", waiting)):
            found["queues"][kind] = _queues(taken, waiting=kind == "waiting")
            found[kind] = falls(
                bench_chain.merge(taken[PLAIN]),
                bench_chain.merge(taken[INDEXED]),
                kept,
                waiting=kind == "waiting",
            )
        return found


def _stages(run: _Run, stages: Sequence[str]) -> Iterator[tuple[str, Any, bool]]:
    """Each of these stages in the plan's order, what it found so far, and whether that is all."""
    if "capture" in stages:
        yield "capture", run.job("capture"), True
    for stage, measure in (("reads", run.reads), ("indexes", run.indexes)):
        found = {}
        for backend in BACKENDS if stage in stages else ():
            if run.evidence:
                _quiet(f"{stage}, {backend}")
            found[backend] = measure(backend)
            yield stage, dict(found), len(found) == len(BACKENDS)
    if "rates" in stages:
        if run.evidence:
            _quiet("rates")
        yield "rates", run.rates(), True


def _show(lines: Sequence[JSON]) -> None:
    for line in lines:
        if not line["holds"]:
            print(f"OVER: {line['figure']}: {line['measured']:g}, limit {line['limit']:g}")


def run(
    sizes: Sizes,
    *,
    evidence: bool,
    out: Path,
    borrowed: Borrowed | None,
    stages: Sequence[str] = STAGES,
    repeats: JSON | None = None,
) -> JSON:
    """Every stage, or these, the report written after each and judged when it is evidence. The
    report is a new file: an earlier one, whatever it says, is never written over. One that
    stops early keeps what it had, and why."""
    report: JSON = {
        "format": FORMAT,
        "evidence": evidence,
        "taken": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": _git("rev-parse", "HEAD"),
        "machine": {
            "system": platform.platform(),
            "cpus": os.cpu_count(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
        },
        "postgres": "a shared test container" if borrowed else "this run's own container",
        "sizes": json.loads(json.dumps(asdict(sizes))),
        "limits": dict(LIMITS),
        "stages": list(stages),
        **({"repeats": repeats} if repeats else {}),
        "load": [["start", *(round(n, 1) for n in os.getloadavg()[:2])]],
    }
    if evidence:
        report["judged"] = []
    out.parent.mkdir(parents=True, exist_ok=True)
    out.touch(exist_ok=False)

    def keep() -> None:
        part = out.with_name(out.name + ".part")
        part.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        part.replace(out)

    keep()
    base = (datetime.now(UTC) - timedelta(days=DAYS + 1)).isoformat(timespec="milliseconds")
    try:
        with tempfile.TemporaryDirectory(prefix="mendari-engine-six-") as folder:
            guard = Guard(Path(folder), WORKER_LIMITS)
            guard.preflight()
            made = _Run(sizes, evidence, guard, borrowed, base)
            for stage, found, whole in _stages(made, stages):
                report[stage] = found
                report["load"].append([stage, *(round(n, 1) for n in os.getloadavg()[:2])])
                report["observed"] = guard.observations()
                if evidence and whole:
                    lines = judge(report, (stage,))
                    report["judged"] += lines
                    _show(lines)  # now: the next stage may take an hour
                keep()
    except BaseException as error:
        report["stopped"] = f"{type(error).__name__}: {error}"[:500]
        keep()
        raise
    return report


def _repeated(path: Path, stage: str) -> tuple[Path, JSON]:
    """Where the second measurement of one stage of an earlier report goes, and what names that
    report in it. Once: the file has one name, and a repeat is not itself repeated."""
    data = path.read_bytes()
    earlier = json.loads(data)
    if earlier.get("format") != FORMAT or not earlier.get("evidence"):
        raise ValueError(f"{path} is no evidence to repeat")
    if "repeats" in earlier:
        raise ValueError(f"{path} is itself a stage taken again")
    if stage not in earlier:
        raise ValueError(f"{path} holds no {stage}: take it with --stage and --out")
    if earlier["commit"] != _git("rev-parse", "HEAD"):
        raise ValueError(f"{path} was taken of another commit")
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    out = path.with_name(f"{path.stem}.{stage}-again.json")
    return out, {"report": path.name, "digest": digest}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="The cost of mendari-engine/6's first writer, on disposable synthetic stores.",
        allow_abbrev=False,
    )
    parser.add_argument("--out", type=Path, help="the report, written after each stage")
    parser.add_argument("--smoke", type=int, metavar="N", help="a trial of N events: no evidence")
    parser.add_argument(
        "--borrow",
        action="store_true",
        help="with --smoke: databases of this run's own on MENDARI_TEST_DATABASE_URL's server",
    )
    parser.add_argument(
        "--stage", action="append", choices=STAGES, help="this stage alone (more than once: these)"
    )
    parser.add_argument(
        "--repeats",
        type=Path,
        metavar="REPORT",
        help="take the one --stage of this report again, once, in a file beside it",
    )
    parser.add_argument("--check-machine", action="store_true", help="only say whether it is ready")
    args = parser.parse_args(argv)
    if args.smoke is not None and not 200 <= args.smoke <= 20_000:
        parser.error("a smoke run has 200 to 20,000 events")
    if args.borrow and args.smoke is None:
        parser.error("the evidence is taken on this run's own server")
    if args.repeats is not None:
        if args.out is not None or args.smoke is not None or len(args.stage or ()) != 1:
            parser.error("--repeats takes one --stage of the evidence, and names its own file")
    elif not args.check_machine and args.out is None:
        parser.error("--out names the report")
    if args.smoke is None:
        try:
            machine = _machine()
        except subprocess.CalledProcessError as error:
            print(f"refused: git does not answer here: {error.stderr or error}", file=sys.stderr)
            return 2
        said = refusals(**machine)
        room = (WORKER_LIMITS.scratch_mib + WORKER_LIMITS.reserve_mib) * 1024**2
        if not said and machine["free"] < room:
            said = [f"{FREE_GIB} GiB must stay free beside the run: {room / 1024**3:.0f} GiB now"]
        for line in said:
            print(f"refused: {line}", file=sys.stderr)
        if said:
            return 2
        if args.check_machine:
            print("ready")
            return 0
    stages = [stage for stage in STAGES if stage in (args.stage or STAGES)]
    out, repeats = args.out, None
    try:
        if args.repeats is not None:
            out, repeats = _repeated(args.repeats, stages[0])
        if out.exists():
            raise FileExistsError(f"{out} exists: a report is never written over")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    borrowed = Borrowed(os.environ.get("MENDARI_TEST_DATABASE_URL", "")) if args.borrow else None
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # so that its server goes with it
    try:
        report = run(
            REAL if args.smoke is None else smoke(args.smoke),
            evidence=args.smoke is None,
            out=out,
            borrowed=borrowed,
            stages=stages,
            repeats=repeats,
        )
    except (ArithmeticError, LookupError, OSError, RuntimeError, ValueError) as error:
        print(f"not measured: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    except subprocess.SubprocessError as error:
        print(f"not measured: {type(error).__name__}", file=sys.stderr)
        return 2
    if args.smoke is not None:
        print(f"the tool ran: {out} is no evidence")
        return 0
    over = [line for line in report["judged"] if not line["holds"]]
    print(f"{len(report['judged']) - len(over)} figures hold, {len(over)} do not: {out}")
    return int(bool(over))
