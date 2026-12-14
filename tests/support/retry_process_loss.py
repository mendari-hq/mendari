# SPDX-License-Identifier: Apache-2.0
"""Observe a SQLite worker's death from a second, live application and a new SDK client."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
import pytest

from mendari import retrying
from mendari.client import Answer, CallFailed, Client
from mendari.core.idempotency import derived_key, key_hash
from mendari.evals import _job_steps
from tests.conftest import ROOT
from tests.support.contract_world import APP, ORG
from tests.support.retry_effects import AFTER, BEFORE, KEY, Case, Observation, Result, check_cut
from tests.support.retry_effects_app import (
    Application,
    Body,
    Relay,
    State,
    _expire,
    _replay_only,
    application,
    check_progress,
    snapshot,
)
from tests.support.retry_effects_replies import check_reply
from tests.support.retry_process_loss_worker import EXIT, digest, owner, synthetic, wire

TIMEOUT = 60


@dataclass(frozen=True)
class Boundary:
    hit: Observation
    proof: Body


def read_boundary(
    case: Case, point: str, pid: int, code: int, raw: bytes, request_hash: str
) -> Boundary:
    """No credit for a clean return, an unrelated crash, or a cut of an earlier transaction."""
    assert code == EXIT[point], f"{case.name} missed {point}, worker exit {code}"
    try:
        proof = json.loads(raw)
    except ValueError:
        raise AssertionError("missing or malformed worker evidence") from None
    assert isinstance(proof, dict)
    assert proof.get("pid") == pid and pid != os.getpid()
    assert proof.get("request") == request_hash and proof.get("route") == list(case.call.route)
    assert proof.get("point") == point
    assert proof.get("started") is (point == AFTER)
    assert proof.get("in_transaction") is (point == BEFORE)
    assert proof.get("committed") is (point == AFTER) and proof.get("fenced") is False
    assert proof.get("events") == list(case.events)
    hashes = proof.get("hashes")
    assert isinstance(hashes, list) and len(set(hashes)) == len(hashes) == len(case.events)
    for value in [*hashes, proof.get("owner"), proof.get("row")]:
        assert isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)
    for field in ("counts", "expected"):
        values = proof.get(field)
        assert isinstance(values, list) and all(type(n) is int and n >= 0 for n in values)
    tables, guard = proof.get("tables"), proof.get("guard")
    assert isinstance(tables, list) and len(tables) == len(proof["expected"])
    assert type(guard) is int and 0 <= guard < len(tables)
    assert tables[guard] == case.keys and proof["expected"][guard] == 1
    if case.events:
        assert tables.count(case.chain) == 1
        assert proof["expected"][tables.index(case.chain)] == len(case.events)
    if case.count:
        assert case.count.split()[0] in tables
        assert type(proof.get("business_count")) is int
    if case.part is not None:
        assert case.children in tables
    hit = Observation(
        point,
        proof["committed"],
        proof["fenced"],
        tuple(proof["counts"]),
        tuple(proof["expected"]),
        tuple(hashes),
    )
    check_cut(point, [hit])
    return Boundary(hit, proof)


@contextmanager
def _worker(path: Path) -> Iterator[subprocess.Popen[bytes]]:
    # Start an independent interpreter *before* opening the parent's threaded TestClient.
    # No copy of the invoking shell's settings or credentials goes to it.
    home = path / "worker"
    home.mkdir(mode=0o700)
    env = {
        "HOME": str(home),
        "TMPDIR": str(home),
        "PYTHONPYCACHEPREFIX": str(path.parent / "worker-bytecode"),
        "PYTHONPATH": os.pathsep.join((str(ROOT), str(ROOT / "src"))),
    }
    with subprocess.Popen(
        [sys.executable, "-s", "-m", "tests.support.retry_process_loss_worker"],
        env=env,
        cwd=home,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=TIMEOUT)


class Lost(Exception):
    """Stop the first client's retry loop once the worker is gone."""


def _deliver(
    case: Case, point: str, app: Application, process: subprocess.Popen[bytes]
) -> Boundary:
    def send(request: httpx.Request) -> httpx.Response:
        data = wire(request)
        try:
            raw, error = process.communicate(json.dumps([point, data]).encode(), timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=TIMEOUT)
            raise AssertionError(f"{case.name} timed out at {point}") from None
        assert process.returncode == EXIT[point], (
            case.name,
            point,
            process.returncode,
            error.decode(errors="replace")[-1500:],
        )
        raise Lost(read_boundary(case, point, process.pid, process.returncode, raw, digest(data)))

    with (
        Client(APP, transport=httpx.MockTransport(send), **app.auth) as sdk,
        pytest.raises(Lost) as lost,
    ):
        case.call.method(sdk, key=KEY, **app.args)
    (boundary,) = lost.value.args
    assert isinstance(boundary, Boundary)
    return boundary


def _unfinished(case: Case, start: State, cut: State) -> None:
    """A dead worker cannot forget a join key, release an evaluation or return a slice."""
    (key,) = cut.keys
    assert key["state"] == "reserved" and key["status"] is None
    assert key["parts"] == 1 and not cut.parts and not cut.others
    assert cut.count == start.count == 0
    if case.name == "request_access":
        assert key["org"] == "@person" and key["ids"] == ""
        assert replace(cut, keys=[]) == start
        return
    if case.name == "evaluate":
        assert cut.business == start.business
        assert cut.events == (*start.events, "deployment.recorded")
        assert cut.hashes[:-1] == start.hashes
        return
    assert case.name == "advance_job"
    assert (cut.hashes, cut.events, cut.usage) == (start.hashes, start.events, start.usage)
    (job,) = cut.business
    (initial,) = start.business
    assert job["claim"].startswith(_job_steps.ACTIVE) and job["claimed_until"]
    assert job == {
        **initial,
        "state": "running",
        "claim": job["claim"],
        "claimed_until": job["claimed_until"],
    }
    assert job["done"] == 0 and job["report_id"] is None


def _takeover(old: Body, new: Body) -> None:
    for field in ("org", "principal", "key_hash", "route", "fingerprint"):
        assert old[field] == new[field], field
    if old["result_kind"] in ("store_upload.consume", "request_access"):
        assert old["ids"] == new["ids"] == ""
    else:
        assert old["ids"].split()[0] == new["ids"].split()[0]
    assert new["generation"] == old["generation"] + 1 and old["claim"] != new["claim"]


def _job(
    case: Case, app: Application, cut: State, start: State, patch: pytest.MonkeyPatch, original: str
) -> None:
    """A killed worker might have spent money. Its key can only recover a refusal."""
    (job,) = cut.business
    ident = job["id"]
    assert app.args == {"job_id": ident}
    with app.store._db.session(exclusive=False) as writer:
        assert writer.all(
            "UPDATE store_jobs SET claimed_until='2020-01-01T00:00:00+00:00' "
            "WHERE id=? AND claim=? AND claimed_until=? RETURNING id",
            (ident, job["claim"], job["claimed_until"]),
        ) == [{"id": ident}]
    expired = snapshot(case, app)
    relay = Relay(case, app)
    pause = _job_steps.pause_id(ident, job["claim"])

    def request(req: httpx.Request) -> httpx.Response:
        if req.headers["idempotency-key"] == KEY:
            assert digest(wire(req)) == original
        else:
            assert req.headers["idempotency-key"] == confirmation
            assert req.headers["x-mendari-job-pause"] == pause
            assert req.content == b'{"pay_again":true}'
        return relay.transport.handle_request(req)

    confirmation = KEY + "-confirmation"
    with Client(APP, transport=httpx.MockTransport(request), **app.auth) as client:
        with patch.context() as block:
            _replay_only(block)
            for replayed in (False, True):
                with pytest.raises(CallFailed) as caught:
                    client.advance_job(ident, key=KEY)
                refused = caught.value.answer
                assert refused.status == 503 and refused.job_step_settled
                assert refused.key == KEY and refused.replayed is replayed
                assert refused.retry_after_s is None and refused.body["paid_again"] is True
                assert refused.body["pause"] == pause
                settled = snapshot(case, app)
                (row,) = settled.keys
                assert row["state"] == "committed" and row["status"] == 503
                _takeover(cut.keys[0], row)
                assert replace(settled, keys=expired.keys) == expired
                if not replayed:
                    first = settled
                else:
                    assert first == settled

        # A separate simulated user action confirms this exact pause with its own new key.
        def confirm() -> Answer:
            return client.advance_job(ident, key=confirmation, pay_again=True, pause=pause)

        answer = confirm()
        final = snapshot(case, app)
        assert len(final.keys) == 2 and row in final.keys
        (fresh,) = [k for k in final.keys if k != row]
        secret = derived_key(app.store.phi.hash_key)
        assert fresh["key_hash"] == key_hash(secret, row["org"], row["principal"], confirmation)
        check_progress(case, start, replace(final, keys=[fresh]), 1)
        (advanced,) = final.business
        assert advanced["state"] == "running" and advanced["claim"] is None
        assert advanced["done"] == 1 < advanced["total"] and advanced["report_id"] is None
        assert len(json.loads(advanced["lines"])) == len(json.loads(advanced["latencies"])) == 1
        for field in ("id", "state", "done", "total", "report_id"):
            assert answer.body[field] == advanced[field]
        _replay_only(patch)
        again = confirm()
        assert not answer.replayed and again.replayed
        assert answer.status == again.status == 200 and answer.key == again.key == confirmation
        assert again.body == {**answer.body, "replay": {"complete": True, "unavailable": {}}}
        with pytest.raises(CallFailed) as historical:
            client.advance_job(ident, key=KEY)
        old = historical.value.answer
        assert old.replayed and old.job_step_settled and old.status == 503
        assert old.body["pause"] == pause and old.body["paid_again"] is True
        assert snapshot(case, app) == final


def _recover(
    case: Case,
    point: str,
    app: Application,
    start: State,
    boundary: Boundary,
    patch: pytest.MonkeyPatch,
) -> None:
    proof = boundary.proof
    cut = snapshot(case, app)
    total = 2 if case.part is not None else 1
    progress = total - int(point == BEFORE)
    if case.count:
        assert proof["business_count"] == start.count + case.change
    if point == BEFORE and case.name in ("request_access", "evaluate", "advance_job"):
        _unfinished(case, start, cut)
    else:
        check_progress(case, start, cut, progress)
    if cut.keys:
        (key,) = cut.keys
        assert owner(key) == proof["owner"]
        if point == AFTER:
            assert digest(key) == proof["row"]
    hashes = boundary.hit.hashes
    if point == BEFORE:
        assert set(hashes).isdisjoint(cut.hashes)
    elif hashes:
        assert cut.hashes[-len(hashes) :] == hashes
    if case.name == "test_version":
        measured = proof["measured"]
        assert sum(measured["cases"]) == measured["passed"]
        app.measured.append(measured)
    if case.name == "complete_upload":
        assert cut.others[0]["principal"] == "internal:upload:" + app.args["upload_id"]
    relay = Relay(case, app)

    def retry(request: httpx.Request) -> httpx.Response:
        assert digest(wire(request)) == proof["request"]
        return relay(request)

    with Client(APP, transport=httpx.MockTransport(retry), **app.auth) as client:

        def send() -> Answer:
            return case.call.method(client, key=KEY, **app.args)

        if cut.keys and cut.keys[0]["state"] == "reserved":
            _expire(case, app, cut, send)
        if case.name == "advance_job" and point == BEFORE:
            _job(case, app, cut, start, patch, proof["request"])
            return
        if point == AFTER:
            _replay_only(patch)
        answer = send()
        assert answer.status == case.call.status and answer.replayed is (point == AFTER)
        final = snapshot(case, app)
        check_progress(case, start, final, total, attempts=1 + int(point == BEFORE))
        assert final.hashes[: len(cut.hashes)] == cut.hashes
        (key,) = final.keys
        org = "@person" if app.auth.get("joining_only") else app.auth.get("organization", "default")
        assert key["org"] == (ORG if case.name == "smart_decide" else org)
        secret = derived_key(app.store.phi.hash_key)
        assert key["key_hash"] == key_hash(secret, key["org"], key["principal"], KEY)
        if point == AFTER:
            assert cut == final
        else:
            if cut.keys:
                _takeover(cut.keys[0], key)
            if case.part is not None:
                assert cut.parts[0] == final.parts[0]
                assert [p["id"] for p in cut.parts] == [p["id"] for p in final.parts]
            if case.name == "complete_upload":
                _takeover(cut.others[0], final.others[0])
            _replay_only(patch)
        again = send()
        assert again.replayed and again.status == case.call.status
        assert snapshot(case, app) == final
        check_reply(case, app, key, answer, again)
        assert relay.route == case.call.route
        if case.name == "pull_agent":
            assert proof["archive"]
            if point == AFTER:
                assert not app.fetched
        if case.name == "test_version":
            assert len(app.measured) == 1 + int(point == BEFORE)
        if case.name == "smart_decide":
            assert proof["ehr"] > 0 and len(app.ehr_reads) == proof["ehr"] * int(point == BEFORE)
            assert [digest(k) for k in app.service_keys] == [proof["service"]] * int(
                point == BEFORE
            )
            assert sum(row["calls"] for row in cut.usage) == int(point == AFTER)
            assert sum(row["calls"] for row in final.usage) == 1


def exercise(case: Case, point: str, path: Path, patch: pytest.MonkeyPatch) -> Result:
    def unexpected_retry(delay: float) -> None:
        pytest.fail(f"unexpected automatic retry after {delay}s")

    synthetic(path, patch)
    patch.setattr(retrying, "_pause", unexpected_retry)
    with (
        _worker(path) as process,
        application(case, path, patch, str(path / "effect.db")) as app,
    ):
        start = snapshot(case, app)
        assert not start.keys and not start.parts
        boundary = _deliver(case, point, app, process)
        _recover(case, point, app, start, boundary, patch)
        assert app.store.verify()["ok"]
        if app.registry:
            assert app.registry.verify()["ok"]
        return Result(case.name, case.call.route, point, boundary.hit)
