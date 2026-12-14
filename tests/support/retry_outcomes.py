# SPDX-License-Identifier: Apache-2.0
"""Observe a real lost pipeline reply from both the driver and a separate connection."""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
import psycopg
import pytest
from psycopg import sql

from mendari.client import Answer, Client
from mendari.core import failpoints
from mendari.core.db import PostgresSession, Write, Writes
from mendari.core.idempotency import derived_key, key_hash
from mendari.server.security_log import InternalError
from tests.support.contract_world import APP
from tests.support.retry_effects import KEY, SENT, Case, selected
from tests.support.retry_effects_app import (
    Relay,
    _database,
    _expire,
    _replay_only,
    application,
    check_progress,
    snapshot,
)
from tests.support.retry_effects_replies import check_reply
from tests.test_record_write import cut, status_of

SCENARIOS = ("aborted", "unknown-commit", "unknown-abort")


@dataclass(frozen=True)
class Evidence:
    method: str
    backend: str
    status: str | None
    recovered: str | None
    cut: bool


def check_evidence(observed: Evidence, method: str, backend: str, scenario: str) -> None:
    assert scenario in SCENARIOS and backend in ("postgres", "pooler")
    assert observed.method == method and observed.backend == backend
    assert observed.status == ("committed" if scenario == "unknown-commit" else "aborted")
    assert observed.recovered == ("aborted" if scenario == "aborted" else None)
    assert observed.cut


@contextmanager
def _commit_fault(case: Case, target: str, *, abort: bool) -> Iterator[None]:
    """Install the fault before admission. No fixture SQL on the writer's connection.

    The sequence advances even on rollback, so an internal retry is free to commit.
    The isolated schema belongs to just this operation. The independent interceptor
    and transaction observer still have to find the exact business write.
    """
    if not abort:
        yield
        return
    assert case.part != 0
    relation = sql.Identifier(case.keys)
    with psycopg.connect(target) as setup:
        setup.execute("CREATE SEQUENCE trial_commit_number")
        setup.execute(
            "CREATE FUNCTION trial_commit_fault() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN IF nextval('trial_commit_number') = 1 THEN "
            "RAISE unique_violation USING MESSAGE = 'synthetic deferred refusal'; "
            "END IF; RETURN NULL; END $$"
        )
        setup.execute(
            sql.SQL(
                "CREATE CONSTRAINT TRIGGER trial_commit AFTER INSERT OR UPDATE ON {} "
                "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
                "WHEN (NEW.route = {} AND NEW.state = 'committed' AND NEW.status = {}) "
                "EXECUTE FUNCTION trial_commit_fault()"
            ).format(relation, sql.Literal(case.call.operation), sql.Literal(case.call.status))
        )
    try:
        yield
    finally:
        with psycopg.connect(target) as cleanup:
            fired = cleanup.execute("SELECT is_called FROM trial_commit_number").fetchone()
            cleanup.execute(sql.SQL("DROP TRIGGER trial_commit ON {}").format(relation))
            cleanup.execute("DROP FUNCTION trial_commit_fault()")
            cleanup.execute("DROP SEQUENCE trial_commit_number")
    assert fired == (True,)


@contextmanager
def _lost(
    case: Case, scenario: str, backend: str, target: str, secret: bytes
) -> Iterator[list[Evidence]]:
    """Change only the selected transaction. The observer always sees its final state."""
    hits: list[Evidence] = []
    original = PostgresSession.commit_with

    def intercepted(
        db: PostgresSession, inserts: Sequence[Write] | Writes, returning: str
    ) -> list[dict[str, Any]]:
        if hits or not selected(case, db._planned(inserts, returning)[0], secret):
            return original(db, inserts, returning)
        observed: list[str] = []
        recover = db._outcome

        def lookup() -> Literal["committed", "aborted"] | None:
            (status,) = observed
            assert not hits and db.cut and db.counts is None and not db.committed
            recovered = recover() if scenario == "aborted" else None
            evidence = Evidence(case.name, backend, status, recovered, db.cut)
            check_evidence(evidence, case.name, backend, scenario)
            hits.append(evidence)
            return recovered

        def disconnect(name: str, info: Mapping[str, Any]) -> None:
            assert info["session"] is db and db.commit_started and not db.committed
            assert db.opened and not observed
            xid = str(db.opened["xid"])
            end = time.monotonic() + 10
            while (status := status_of(target, xid)) not in ("aborted", "committed"):
                assert time.monotonic() < end, "no terminal transaction observation"
                time.sleep(0.005)
            observed.append(status)
            cut(completed=False, url=target)(name, info)

        with pytest.MonkeyPatch.context() as local, failpoints.install({SENT: disconnect}):
            local.setattr(db, "_outcome", lookup)
            return original(db, inserts, returning)

    with (
        _commit_fault(case, target, abort=scenario != "unknown-commit"),
        pytest.MonkeyPatch.context() as patch,
    ):
        patch.setattr(PostgresSession, "commit_with", intercepted)
        yield hits
    assert len(hits) == 1


class NoReply(Exception):
    """Stop before the client's automatic retry so durable progress can be read."""


def exercise(
    case: Case, scenario: str, path: Path, patch: pytest.MonkeyPatch, backend: str
) -> Evidence:
    with _database(backend, path) as target, application(case, path, patch, target) as app:
        start = snapshot(case, app)
        relay = Relay(case, app)
        secret = derived_key(app.store.phi.hash_key)
        initial = relay.transport.handle_request

        def once(request: httpx.Request) -> httpx.Response:
            response = initial(request)
            if response.status_code in (409, 500, 503):
                response.close()
                raise NoReply(response.status_code)
            return response

        with Client(APP, transport=httpx.MockTransport(relay), **app.auth) as client:

            def send() -> Answer:
                return case.call.method(client, key=KEY, **app.args)

            first = None
            with _lost(case, scenario, backend, target, secret) as hits, patch.context() as local:
                local.setattr(relay.transport, "handle_request", once)
                try:
                    first = send()
                except (NoReply, psycopg.OperationalError, InternalError):
                    assert hits

            (hit,) = hits
            assert len(relay.sent) == 1 and relay.route == case.call.route
            current = snapshot(case, app)
            completed = bool(current.keys and current.keys[0]["state"] == "committed")
            if case.name == "smart_decide":
                assert app.ehr_reads and len(app.service_keys) == 1
                assert sum(row["calls"] for row in current.usage) == int(completed)
            if scenario == "unknown-commit":
                assert completed
            if scenario == "unknown-abort":
                assert not completed
            total = 2 if case.part is not None else 1
            if completed:
                check_progress(case, start, current, total)
                _replay_only(patch)
            else:
                assert first is None or case.name == "cds_invoke"
                assert current.count == start.count + int(case.part is not None)
                if current.keys and current.keys[0]["state"] == "reserved":
                    _expire(case, app, current, send)
            # Only the operation lease expired. The job's original slice
            # is still held and can have paid for a model response. A new
            # owner may observe that hold, never dispatch a second slice.
            observing = case.name == "advance_job" and not completed
            if observing:
                _replay_only(patch)
            answer = send()
            assert answer.replayed == completed
            final = snapshot(case, app)
            if observing:
                (job,) = current.business
                assert job["id"] == app.args["job_id"] and job["claim"]
                assert answer.body["id"] == job["id"]
                assert answer.body["lost"] == answer.body["done"] == job["done"] == 0
                assert answer.body["held_s"] > 0 and answer.body["state"] == "running"
                assert current.business == final.business
                assert current.usage == final.usage and current.hashes == final.hashes
                assert final.count == start.count and final.keys[0]["state"] == "committed"
            else:
                check_progress(case, start, final, total, attempts=1 + int(not completed))
            (key,) = final.keys
            assert key["key_hash"] == key_hash(secret, key["org"], key["principal"], KEY)
            if current.keys:
                previous = current.keys[0]
                assert previous["fingerprint"] == key["fingerprint"]
                if not completed:
                    assert key["generation"] == previous["generation"] + 1
                    assert key["claim"] != previous["claim"]
                    assert key["ids"].split()[0] == previous["ids"].split()[0]
            if completed:
                assert current == final
                if first is not None:
                    check_reply(case, app, key, first, answer)
            elif not observing:
                _replay_only(patch)
            again = send()
            assert again.replayed and snapshot(case, app) == final
            if observing:
                assert again.key == answer.key == KEY
                assert {k: v for k, v in again.body.items() if k != "replay"} == answer.body
            else:
                check_reply(case, app, key, answer, again)
            if case.name == "smart_decide":
                # Losing a provider result with the aborted application write
                # can lose its usage. Reuse the same draw identity on takeover.
                assert len(set(app.service_keys)) == 1
                assert len(app.service_keys) == (1 if completed else 2)
                assert sum(row["calls"] for row in final.usage) == 1
            assert app.store.verify()["ok"]
            if app.registry:
                assert app.registry.verify()["ok"]
            return hit
