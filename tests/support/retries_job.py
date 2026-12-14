# SPDX-License-Identifier: Apache-2.0
"""The retry contract under load: CI's job `retries` (ADR-0037, phase 4).

    uv run python -m tests.support.retries_job --requests 10000 --agent <dir>
    MENDARI_TEST_DATABASE_URL=... uv run python -m tests.support.retries_job --postgres \\
        --requests 2000 --tokens --agent <dir>

CI's agent is `tests/fixtures/mini-agents/actions-mini`.

Two served instances of one agent on one database, driven through `mendari.client`: decisions,
each proposed action run with `run_action` (an online one under its start, with its receipt),
answers dropped at random before a request reaches an instance and after it answered, each try
sent to the next instance in turn, holds set and lifted on the other instance during the run,
and the first instance killed (`crash`) between a decision's reservation and its record, then
started again. Its key is recovered only once its lease has passed: the decision deadline is
set to its least (`MENDARI_DECISION_DEADLINE_S=10`), so a lease is 27 s. Each online action
that ran is asked to run once more, which must not run it. With `--tokens` the deployment signs
release tokens (`MENDARI_RELEASE_KEY`), and the client checks one on every released answer.

It reports, as JSON, and fails unless each of the first four is 0, every kill asked for
happened (`kills` is `kills_asked`), and, with `--tokens`, a token was checked:

- `duplicates`: an online action's effect run twice (by `effect_key`: asked to run again, it
  must not be; an offline action's effect takes no start, and its runner deduplicates it by its
  key), a decision recorded beyond those asked for (the database's decisions against the
  client's `decide` calls, `decide_calls`), or an action started twice;
- `after_stop`: decisions, releases and starts chained after a stop that covered them
  (`check_stop_order`);
- `trace_refused`: the chain's events that the protocol model does not allow
  (`tests/sim/protocol_model.py`, `check_trace`);
- `receipt_mismatches`: online starts without exactly one matching durable receipt,
  or receipts and runner results without the corresponding earlier start;
- the requests sent, decisions, releases, starts, receipts, tokens checked, drops and kills, the
  time each killed key took to recover (from the kill to its answer), and the run's minutes.

Every message is synthetic. Nothing here is the product's: it drives the product."""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
MESSAGES = (
    "Synthetic: could you refill my lisinopril, please? I have a few days left.",
    "Synthetic: I need to move my appointment to next week.",
    "Synthetic: please refill my metformin.",
)
LEAST_DEADLINE_S = "10"


@dataclass
class Instances(httpx.BaseTransport):
    """Two instances behind one transport: each try to the next in turn (a dead one skipped),
    a keyed try's answer dropped at random (`drop`: the share of those tries; a read without a
    key, the client's `GET`s of who it is and of the release keys, is not asked again and not
    dropped), the first instance killed at a decision's record when `kill` is armed, then
    started again."""

    make: Any  # () -> TestClient, a new instance on the database
    rng: random.Random
    drop: float
    store: Any
    instances: list[Any] = field(default_factory=list)
    tries: int = 0
    drops: Counter[str] = field(default_factory=Counter)
    kills: int = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        from mendari.core import failpoints

        self.tries += 1
        turn = self.tries % 2
        roll = self.rng.random() if "idempotency-key" in request.headers else 1.0
        if roll < self.drop / 2:
            self.drops["before"] += 1
            raise httpx.ConnectError("the connection was cut", request=request)
        try:
            served = self.instances[turn]._transport.handle_request(request)
        except failpoints.Crash:
            self.kills += 1
            self.instances[turn] = self.make()  # started again: a new process
            raise httpx.ReadError("the instance died", request=request) from None
        served.read()
        if roll < self.drop:
            self.drops["after"] += 1
            raise httpx.ReadTimeout("the answer was lost", request=request)
        return httpx.Response(served.status_code, headers=served.headers, content=served.content)


def run(
    *,
    requests: int,
    target: str,
    agent_dir: Path,
    seed: int,
    drop: float,
    kills: int,
    tokens: bool = False,
) -> dict[str, Any]:
    """The run, its report returned; what it sets for itself (the decision deadline, the
    release key, the dead process's keys) is put back after it."""
    from mendari.server import idempotency as served_keys

    given_back = served_keys._Keyed.given_back
    names = ("MENDARI_DECISION_DEADLINE_S", "MENDARI_RELEASE_KEY", "MENDARI_PUBLIC_URL")
    saved = {name: os.environ.get(name) for name in names}
    try:
        return _run(
            requests=requests,
            target=target,
            agent_dir=agent_dir,
            seed=seed,
            drop=drop,
            kills=kills,
            tokens=tokens,
        )
    finally:
        served_keys._Keyed.given_back = given_back  # type: ignore[method-assign]
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _run(
    *,
    requests: int,
    target: str,
    agent_dir: Path,
    seed: int,
    drop: float,
    kills: int,
    tokens: bool,
) -> dict[str, Any]:
    import base64

    from fastapi.testclient import TestClient

    from mendari import retrying
    from mendari.client import Client
    from mendari.core import failpoints
    from mendari.core.audit import AuditStore
    from mendari.core.audit._order import check_stop_order
    from mendari.server import idempotency as served_keys
    from mendari.server.app import create_app
    from tests.sim.protocol_model import check_trace

    os.environ["MENDARI_DECISION_DEADLINE_S"] = LEAST_DEADLINE_S
    rng = random.Random(seed)
    if tokens:
        os.environ["MENDARI_RELEASE_KEY"] = base64.b64encode(rng.randbytes(32)).decode()
        os.environ["MENDARI_PUBLIC_URL"] = "https://mendari.test"
    retrying.random.seed(seed)  # the backoff's jitter, from the seed too
    dead: list[str] = []
    given_back = served_keys._Keyed.given_back  # put back by `run`

    def unless_dead(self: Any, claim: Any) -> None:
        if dead and dead[-1] == "unseen":  # a dead process gives nothing back
            dead[-1] = "seen"
            return
        given_back(self, claim)

    served_keys._Keyed.given_back = unless_dead  # type: ignore[method-assign]
    agent_id = _agent_id(agent_dir)
    started = time.monotonic()
    store = AuditStore(target)

    def make() -> Any:
        return TestClient(create_app(db_path=target, agents_paths=[agent_dir.parent]))

    both = Instances(make, rng, drop, store)
    both.instances = [make(), make()]
    hold_side = make()
    effects: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    reported: list[tuple[str, str, str, str]] = []
    recovery_s: list[float] = []
    hold_id: str | None = None

    def effect(effect_key: str) -> None:
        effects[effect_key] += 1

    online: set[str] = set()

    def crash_once(name: str, context: Mapping[str, Any]) -> None:
        if not dead or dead[-1] == "done":
            dead.append("unseen")
            raise failpoints.Crash(name)

    with Client("http://testserver", transport=both) as client:
        asked = client.ask_action

        def counted(*args: Any, **kwargs: Any) -> Any:
            answer = asked(*args, **kwargs)
            counts["tokens_checked"] += answer.claims is not None
            return answer

        client.ask_action = counted  # type: ignore[method-assign]
        while both.tries < requests:
            number = counts["decisions"]
            if hold_id is None and number % 50 == 25:
                held = hold_side.post("/api/holds", json={"agent_id": agent_id, "reason": "drill"})
                hold_id = held.json()["id"] if held.status_code == 201 else None
            elif hold_id is not None and number % 50 == 35:
                hold_side.delete(f"/api/holds/{hold_id}")
                hold_id = None
            key = f"retries-{seed}-{number}"
            text = MESSAGES[number % len(MESSAGES)]
            # The kills spread over the run: the next once its share of the requests was sent.
            killing = len(recovery_s) < kills and both.tries >= _kill_at(
                len(recovery_s), requests, kills
            )
            if killing:
                at = time.monotonic()
                with failpoints.install({"decision.record.before": crash_once}):
                    answer = client.decide(agent_id, {"message": {"body": text}}, key=key)
                recovery_s.append(round(time.monotonic() - at, 2))
                dead.append("done")
            else:
                answer = client.decide(agent_id, {"message": {"body": text}}, key=key)
            counts["decisions"] += 1
            for proposed in answer.body.get("actions") or ():
                ran = client.run_action(answer.body, str(proposed["name"]), effect)
                counts["releases"] += ran.disposition == "released"
                if ran.start_id is not None:
                    assert ran.outcome is not None and ran.action_id is not None and ran.ran
                    reported.append((answer.body["id"], ran.action_id, ran.start_id, ran.outcome))
                if ran.ran and ran.check == "online":
                    online.add(str(ran.action_id))
                    again = client.run_action(answer.body, str(proposed["name"]), effect)
                    counts["ran_again"] += again.ran
    with store._db.session(exclusive=False) as db:
        events = [
            {**row, "payload": json.loads(row["payload"])}
            for row in db.all(
                "SELECT seq, decision_id, event, payload, created_at, writer FROM audit_events "
                "ORDER BY seq"
            )
        ]
        rows = {
            str(row["id"]): row
            for row in db.all(
                "SELECT id, outcome, org, agent_id, agent_digest, record FROM decisions"
            )
        }
    store.close()
    started_twice = Counter(
        str(e["payload"]["action_id"]) for e in events if e["event"] == "action.started"
    )
    duplicates = (
        sum(1 for key, n in effects.items() if key in online and n > 1)
        + max(0, len(rows) - counts["decisions"])  # only `decide` here makes a decision
        + sum(1 for n in started_twice.values() if n > 1)
    )
    return {
        "requests": both.tries,
        "decide_calls": counts["decisions"],
        "decisions": len(rows),
        "releases": counts["releases"],
        **_receipts(events, reported),
        "callback_mismatches": sum(
            effects[action] != 1 for action in online | started_twice.keys()
        ),
        "ran_again": counts["ran_again"],
        "tokens": tokens,
        "tokens_checked": counts["tokens_checked"],
        "drops": dict(both.drops),
        "kills_asked": kills,
        "kills": both.kills,
        "recovery_s": recovery_s,
        "duplicates": duplicates,
        "after_stop": len(check_stop_order(events, rows)),
        "trace_refused": len(check_trace(events, rows)),
        "minutes": round((time.monotonic() - started) / 60, 2),
        "load": os.getloadavg()[0] if hasattr(os, "getloadavg") else None,
    }


def _receipts(
    events: list[dict[str, Any]], reported: list[tuple[str, str, str, str]]
) -> dict[str, int]:
    """Compare each actual start with one later receipt and the runner's own observation."""
    starts: Counter[tuple[str, str, str]] = Counter()
    receipts: Counter[tuple[str, str, str, str]] = Counter()
    bad: set[str] = set()
    for event in events:
        if event["event"] not in ("action.started", "action.effected"):
            continue
        body = event["payload"]
        start = body["start_id"]
        identity = (event["decision_id"], body["action_id"], start)
        if event["event"] == "action.started":
            starts[identity] += 1
        else:
            if starts[identity] != 1:
                bad.add(start)
            receipts[(*identity, body["outcome"])] += 1
    expected = Counter(reported)
    for row in receipts.keys() | expected.keys():
        if expected[row] != 1 or receipts[row] != 1 or starts[row[:3]] != 1:
            bad.add(row[2])
    started = Counter(start for _, _, start in starts.elements())
    finished = Counter(start for _, _, start, _ in receipts.elements())
    for start in started.keys() | finished.keys():
        if started[start] != 1 or finished[start] != 1:
            bad.add(start)
    return {
        "starts": starts.total(),
        "receipts": receipts.total(),
        "acknowledgements": len(reported),
        "receipt_mismatches": len(bad),
    }


def _kill_at(done: int, requests: int, kills: int) -> int:
    """The tries sent before kill number `done` (from 0): the run cut into `kills + 1` parts."""
    return requests * (done + 1) // (kills + 1)


def _agent_id(agent_dir: Path) -> str:
    from mendari.core.agent import load_agent

    return load_agent(agent_dir).id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--requests", type=int, default=10_000)
    parser.add_argument("--agent", type=Path, default=ROOT / "agents" / "portal-message-agent")
    parser.add_argument("--postgres", action="store_true", help="MENDARI_TEST_DATABASE_URL's")
    parser.add_argument("--seed", type=int, default=4)
    parser.add_argument("--drop", type=float, default=0.1, help="the share of answers dropped")
    parser.add_argument("--kills", type=int, default=2)
    parser.add_argument("--tokens", action="store_true", help="release tokens on, and checked")
    parser.add_argument("--json", type=Path, help="where to write the report too")
    options = parser.parse_args(argv)
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 4000))
    agent_dir = options.agent.resolve()
    with tempfile.TemporaryDirectory() as tmp:
        if options.postgres:
            from tests.conftest import postgres_target

            with postgres_target() as target:
                report = run(
                    requests=options.requests,
                    target=target,
                    agent_dir=agent_dir,
                    seed=options.seed,
                    drop=options.drop,
                    kills=options.kills,
                    tokens=options.tokens,
                )
        else:
            report = run(
                requests=options.requests,
                target=str(Path(tmp) / "retries.db"),
                agent_dir=agent_dir,
                seed=options.seed,
                drop=options.drop,
                kills=options.kills,
                tokens=options.tokens,
            )
    text = json.dumps(report, indent=2)
    print(text)
    if options.json:
        options.json.write_text(text + "\n")
    return 1 if failures(report) else 0


def failures(report: Mapping[str, Any]) -> list[str]:
    """What fails the run, by name: none for a run that holds."""
    found = [name for name in ("duplicates", "after_stop", "trace_refused") if report[name]]
    counts = [report.get(name) for name in ("starts", "receipts", "acknowledgements")]
    if (
        type(report.get("receipt_mismatches")) is not int
        or report["receipt_mismatches"] != 0
        or any(type(n) is not int or n < 0 for n in counts)
        or len(set(counts)) != 1
    ):
        found.append("receipt_mismatches")
    if report["kills"] != report["kills_asked"]:
        found.append("kills")  # a kill asked for that never happened proves nothing
    if report["ran_again"]:
        found.append("ran_again")
    if type(report.get("callback_mismatches")) is not int or report["callback_mismatches"] != 0:
        found.append("callback_mismatches")
    if report["tokens"] and report["releases"] and not report["tokens_checked"]:
        found.append("tokens_checked")
    return found


if __name__ == "__main__":
    raise SystemExit(main())
