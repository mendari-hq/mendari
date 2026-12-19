# SPDX-License-Identifier: Apache-2.0
"""Batch 0's measuring tools for `mendari-engine/6` (notes/plans/e6-engine-6.md), at `/6`.

It times two things and holds each to a limit written before any was measured (`LIMITS`, the
plan's own table): the processor time a decision spends to capture its replay member; and what
readers fetch and how long sessions hold the chain's lock on records of both shapes. Batch 0 also
timed the two queue indexes against a store without them, and decisions a second beside them.
`/6` has no layout without them for its writer to write, so those two stages are retired: their
figures, and the owner's decision on them, are the plan's (batch 0, "The run").

**Both shapes are written by this release's writer** (`shaped`): a `/6` record (record /2) with
the decision's member passed as the writer's own `replay`, and a record as `/5` wrote it (record
/1), as a store migrated to `/6` still holds its earlier rows.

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

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core import db, tenancy
from mendari.core import replay_wire as wire
from mendari.core.actions import Proposed
from mendari.core.audit import Answering, _decisions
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
from tests.support.queue_layout import settle
from tests.support.released import postgres

FORMAT = "mendari-bench-engine-six/1"
FIVE, SIX = "five", "six"
STAGES = ("capture", "reads")
READS = ("page", "stats", "summary", "workflow", "workflow_last", "verify")
LOCKS = ("review", "ask", "start", "outcome", "erasure")
WORKER = "from tests.support.engine_six_bench import _worker; _worker()"
DEMO = ROOT / "agents/portal-message-agent"
PHI = PhiPolicy(mode="encrypt", key=bytes(range(32)), hash_key=bytes(range(32, 64)))
LARGEST_PROPOSALS = 16  # the most one response proposes
PAGE = 500  # the queue's longest page
BATCH = 50  # decisions to a statement: under `db.LOCK_WRITE_BYTES`, and 500 events
DAYS = 28  # the decisions' span, inside the summary's 30 days

# The plan's table, and each figure's reason: notes/plans/e6-engine-6.md, batch 0. Its rows
# `indexes.*` and `rates.*` were the retired stages'.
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
    rounds: int  # samples of each read on each store, but `verify`
    verify_rounds: int
    locks: int  # samples of each locked session on each store
    capture: int
    largest: int


REAL = Sizes(
    reads=100_000, rounds=40, verify_rounds=4, locks=200, capture=2_000, largest=40
)  # fmt: skip


def smoke(events: int) -> Sizes:
    """Every stage, too small and too few to say anything of cost."""
    return Sizes(reads=events, rounds=3, verify_rounds=1, locks=5, capture=30, largest=2)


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
def shaped(arm: str) -> Iterator[None]:
    """While it is open, `_write` writes each record as the arm names: in `six`, as this
    release's writer does, the decision's member its `replay` (record /2); in `five`, as `/5`
    wrote it (record /1), as a store migrated to `/6` still holds its earlier rows: the writer
    adds neither key."""
    if arm == SIX:
        yield
    elif arm == FIVE:
        with patch.object(_decisions, "_with_member", lambda record, _: record):
            yield
    else:
        raise ValueError("the record is of one shape or the other")


def _write(store: AuditStore, batch: Sequence[tuple[str, Template]]) -> int:
    """Record decisions as the store does, many to a statement, each with its member as the
    writer's `replay`. How many events they chain."""
    prepared = []
    for org, template in batch:
        with tenancy.acting_for(org):
            prepared.append(
                store._prepared(
                    template.result,
                    template.inputs,
                    store_input="full",
                    answer=Answering(bytes(32)),
                    replay=template.member,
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
    with AuditStore(target, phi=PHI) as store, shaped(arm):
        with store._db.snapshot() as session:
            if session.one("SELECT 1 AS n FROM decisions LIMIT 1"):
                raise ValueError("only an empty database is filled")
        while chained < events:
            batch = [next(traffic) for _ in range(BATCH)]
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


# -- holding the figures to their limits --------------------------------------------------------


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
    sizes = Sizes(**request["sizes"])
    job, targets, base = request["job"], request["targets"], request["base"]
    try:
        if job == "capture":
            result = measure_capture(sizes)
        elif job == "shapes":
            result = compare_shapes(targets[0], targets[1], sizes)
        elif job == "fill":
            made = templates(run=max(5, min(200, sizes.reads // 40)))
            start = time.perf_counter()
            result = fill(targets[0], request["arm"], made, request["events"], base)
            result["fill_s"] = time.perf_counter() - start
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


def _stages(run: _Run, stages: Sequence[str]) -> Iterator[tuple[str, Any, bool]]:
    """Each of these stages in the plan's order, what it found so far, and whether that is all."""
    if "capture" in stages:
        yield "capture", run.job("capture"), True
    found = {}
    for backend in BACKENDS if "reads" in stages else ():
        if run.evidence:
            _quiet(f"reads, {backend}")
        found[backend] = run.reads(backend)
        yield "reads", dict(found), len(found) == len(BACKENDS)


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
