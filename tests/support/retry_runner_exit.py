# SPDX-License-Identifier: Apache-2.0
"""Synthetic peers and a single request process for the E4 exit tests."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.client import Client
from mendari.core.decision import DecisionResult
from mendari.core.idempotency import IdempotencyKeys
from mendari.evals.store_jobs import JobStore
from mendari.providers.agent import AgentProvider
from mendari.providers.base import Metered
from mendari.server.app import create_app
from tests.conftest import HASH_KEY_B64, PHI_KEY_B64, ROOT, message
from tests.support.confidence_agents import AGENT_URL, edit_manifest, variant
from tests.support.registry import HTTPS
from tests.test_client_contract import Dropping
from tests.test_effect_receipts import AGENT, REFILL, agents
from tests.test_store_uploads import ORG_A, _env
from tests.test_usage_ledger import CALL_USD, INPUT_TOKENS, OUTPUT_TOKENS, completion, even, gateway

KEY = "synthetic-exit"
CASE = message(REFILL)
EXIT = {"reserved": 81, "metered": 82, "job": 83, "start": 84, "effect": 85, "receipt": 86}


@dataclass(frozen=True)
class Peer:
    """An effect is one fictional row per key. Count all calls, even duplicates."""

    root: Path

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.root / "peer.db")

    @classmethod
    def create(cls, root: Path) -> Peer:
        peer = cls(root)
        with closing(peer.connect()) as db:
            db.execute("CREATE TABLE calls (kind TEXT, identity TEXT)")
            db.execute("CREATE TABLE effects (effect_key TEXT PRIMARY KEY)")
        return peer

    def record(self, kind: str, identity: str) -> None:
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO calls VALUES (?, ?)", (kind, identity))
            if kind == "effect":
                db.execute("INSERT OR IGNORE INTO effects VALUES (?)", (identity,))

    def effect(self, *, effect_key: str) -> None:
        self.record("effect", effect_key)

    def calls(self, kind: str) -> list[str]:
        with closing(self.connect()) as db:
            query = "SELECT identity FROM calls WHERE kind=? ORDER BY rowid"
            return [row[0] for row in db.execute(query, (kind,))]

    def effects(self) -> list[str]:
        with closing(self.connect()) as db:
            return [row[0] for row in db.execute("SELECT effect_key FROM effects")]

    def prepare_agent(self) -> None:
        def repeat(manifest: dict[str, Any]) -> None:
            variant(manifest)["repeat"] = 3

        (base,) = agents(self.root)
        edit_manifest(base / "actions-mini", repeat)

    def answer(self, request: httpx.Request) -> httpx.Response:
        assert request.url == AGENT_URL
        self.record("agent", request.headers["idempotency-key"])
        return httpx.Response(
            200,
            json={
                "answers": {
                    "request": {"value": "refill", "confidence": 0.97},
                    "abusive": {"value": "no", "confidence": 0.98},
                },
                "actions": [{"name": "send_template", "arguments": {"template": "received"}}],
                "usage": {"input_tokens": 7, "output_tokens": 3, "cost_usd": 0.125},
            },
        )


@contextmanager
def application(target: str, peer: Peer, patch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    patch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    patch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", "1")
    original = AgentProvider.__init__
    with httpx.Client(transport=httpx.MockTransport(peer.answer)) as provider:

        def init(self: AgentProvider, *a: Any, **kw: Any) -> None:
            original(self, *a, **{**kw, "client": provider})

        patch.setattr(AgentProvider, "__init__", init)
        app = create_app(
            db_path=target, agents_paths=[peer.root / "agents"], budget_limits={"agent": 20}
        )
        with TestClient(app) as opened:
            yield opened


def model(peer: Peer, patch: pytest.MonkeyPatch) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        peer.record("model", hashlib.sha256(request.content).hexdigest())
        return httpx.Response(200, json=completion(even(request)))

    patch.setenv("MENDARI_ORG_DAILY_LIMITS", "eval_llm=100")
    gateway(patch, respond)


def exit_at(stage: str, target: str, peer: Peer, **job: str) -> None:
    # No service settings or deployment keys. Keep the suite's subprocess coverage.
    env = {name: value for name, value in os.environ.items() if name.startswith("COVERAGE_")}
    env.update(
        PYTHONPATH=str(ROOT / "src"),
        HOME=str(peer.root),
        MENDARI_CONFIG_DIR=str(peer.root / "config"),
        MENDARI_CACHE_DIR=str(peer.root / "cache"),
        MENDARI_RATE_LIMITS="off",
        MENDARI_PHI_MODE="off",
        MENDARI_NOTICE_ACKNOWLEDGEMENT="off",
    )
    if job:
        job.update(phi=PHI_KEY_B64, hashing=HASH_KEY_B64)
    result = subprocess.run(
        [sys.executable, "-m", "tests.support.retry_runner_exit", stage],
        cwd=ROOT,
        input=json.dumps([target, str(peer.root), job]),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == EXIT[stage], (stage, result.returncode, result.stderr)


def arm(stage: str, peer: Peer, patch: pytest.MonkeyPatch) -> None:
    """Stop only after seeing the actual reservation or a complete, priced result."""
    reserve = IdempotencyKeys.reserve

    def reserved(*args: Any, **kwargs: Any) -> NoReturn:
        row, ours = reserve(*args, **kwargs)
        assert ours and row.live and row.result_kind == "decision"
        peer.record("reserved", row.ids[0])
        os._exit(EXIT["reserved"])

    def metered(store: AuditStore, result: DecisionResult, *a: Any, **kw: Any) -> NoReturn:
        assert result.usage == {"agent": Metered(3, 3, 21, 9, 0.375)}
        peer.record("metered", result.id)
        os._exit(EXIT["metered"])

    def unsaved(
        store: JobStore,
        org: str,
        job: str,
        claim: str,
        done: int,
        whole: Any,
        usage: Mapping[str, Metered],
        **kw: Any,
    ) -> NoReturn:
        assert org == ORG_A and done == 0 and len(whole.lines) == 1
        assert usage == {"llm": Metered(1, 1, INPUT_TOKENS, OUTPUT_TOKENS, CALL_USD)}
        peer.record("job", job)
        peer.record("claim", claim)
        os._exit(EXIT["job"])

    if stage == "reserved":
        patch.setattr(IdempotencyKeys, "reserve", reserved)
    elif stage == "metered":
        patch.setattr(AuditStore, "record", metered)
    elif stage == "job":
        patch.setattr(JobStore, "_keep", unsaved)


def runner(stage: str, peer: Peer, app: TestClient) -> httpx.MockTransport:
    """At a successful start or receipt response, or before sending a done receipt."""
    transport = Dropping(app)

    def send(request: httpx.Request) -> httpx.Response:
        operation = request.url.path.rsplit("/", 1)[-1]
        if operation == "receipt":
            assert json.loads(request.content)["outcome"] == "done"
            if stage == "effect":
                os._exit(EXIT["effect"])
        answer = transport.handle_request(request)
        if operation in ("start", "receipt"):
            assert answer.status_code == 200
            peer.record(operation, request.headers["idempotency-key"])
            if stage == operation:
                os._exit(EXIT[operation])
        return answer

    return httpx.MockTransport(send)


def run(stage: str, target: str, peer: Peer, data: dict[str, str]) -> None:
    with pytest.MonkeyPatch.context() as patch:
        arm(stage, peer, patch)
        if stage == "job":
            _env(patch)
            patch.setenv("MENDARI_PHI_KEY", data["phi"])
            patch.setenv("MENDARI_INPUT_HASH_KEY", data["hashing"])
            model(peer, patch)
            with (
                TestClient(
                    create_app(db_path=target, budget_limits={"llm": 200}), base_url=HTTPS
                ) as app,
                Client(
                    HTTPS,
                    session_cookie=data["cookie"],
                    organization=ORG_A,
                    transport=Dropping(app),
                ) as client,
            ):
                client.advance_job(data["job"], key=KEY)
        else:
            with (
                application(target, peer, patch) as app,
                Client(str(app.base_url), transport=runner(stage, peer, app)) as client,
            ):
                made = client.decide(AGENT, CASE, key=KEY)
                if stage in ("start", "effect", "receipt"):
                    client.run_action(made.body, "send_template", peer.effect)


if __name__ == "__main__":
    database, directory, options = json.load(sys.stdin)
    run(sys.argv[1], database, Peer(Path(directory)), options)
