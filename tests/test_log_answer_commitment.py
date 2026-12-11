# SPDX-License-Identifier: Apache-2.0
"""The answer's commitment (ADR-0039, point 5; docs/spec/log.md section 9.3): a decision's
`decision.created` chains `answer_sha256`, a salted hash of what the route serves, made before the
chain's lock, and its salt is handed to the caller and kept nowhere.

The bytes each route serves over HTTP, less what section 9.3 leaves out, recompute it: under each
PHI mode, release tokens on and off, with and without `outputs`, the notice in every answer, floats
and text that is not ASCII among them. A record whose `COMMIT` was cut and that the next try met
committed is answered with the committed event's hash, and the salt that event was made with; a
decision rebuilt under a stop that moved is committed to as rebuilt, with the same salt; a caller's
own salt is the one used, and a malformed one is a `400` before anything runs; a replay carries the
receipt and no salt. No table and no log line holds a salt.

Every agent, message, record and key here is synthetic."""

from __future__ import annotations

import base64
import functools
import json
import logging
import secrets
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import log_format
from mendari.core import failpoints
from mendari.core.audit import AuditStore, _chain, _decisions
from mendari.errors import StoreBusy
from mendari.server import smart_routes
from mendari.server.app import create_app
from mendari.standards.fhir_client import FhirClient, GuardedHttp
from tests.conftest import DASHBOARD, HASH_KEY_B64, PHI_KEY_B64, message
from tests.support.fixture_records import us_core_chart
from tests.support.log_http import (
    ABROAD,
    ACTIONS,
    CHART,
    DECIDE,
    FHIR_DECIDE,
    REFILL,
    SMART_DECIDE,
    VISIT,
    WRITTEN,
    committed_to,
    created,
    integrated,
    minis,
    salt_text,
)
from tests.support.log_tables import direct
from tests.test_smart import APP, CLIENT, DECIDE_BODY, EHR, FakeEhr, full_launch

SALT_HEADER = "Mendari-Answer-Salt"
MODES = ("off", "hash", "encrypt")


def phi_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("MENDARI_PHI_MODE", mode)
    if mode != "off":
        monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    if mode == "encrypt":
        monkeypatch.setenv("MENDARI_PHI_KEY", PHI_KEY_B64)


def tokens_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_RELEASE_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://mendari.test/")


@contextmanager
def serving(
    tmp_path: Path, target: str, monkeypatch: pytest.MonkeyPatch, *, mode: str = "off",
    tokens: bool = False,
) -> Iterator[TestClient]:  # fmt: skip
    phi_mode(monkeypatch, mode)
    if tokens:
        tokens_on(monkeypatch)
    app = create_app(db_path=target, agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        yield client


def decision_of(route: str, document: Mapping[str, Any]) -> str:
    return str(document["id"] if route == DECIDE else document["decision"]["id"])


class Served(Protocol):
    """An answer as the test client gives it (its own httpx's `Response`)."""

    @property
    def status_code(self) -> int: ...
    @property
    def text(self) -> str: ...
    @property
    def content(self) -> bytes: ...
    def json(self) -> Any: ...


def checked(client: TestClient, route: str, answered: Served, salt: bytes | None) -> str:
    """The answer's receipt is pending, names the committed event, and its salt (or the caller's)
    recomputes the commitment from the bytes served. The decision's id."""
    assert answered.status_code == 200, answered.text
    document = answered.json()
    receipt = document["receipt"]
    pending = log_format.read_pending(json.dumps(receipt).encode())
    assert receipt["status"] == "pending" and receipt["format"] == log_format.RECEIPT_FORMAT
    decision_id = decision_of(route, document)
    assert pending.subject == decision_id
    assert receipt["url"] == f"/api/log/receipts/{decision_id}"
    served = pending.salt
    assert served is not None and (salt is None or served == salt)
    event = created(client, decision_id)
    assert pending.event_hash == event["hash"]
    payload = event["payload"]
    assert set(payload) <= {"record_sha256", "answer_sha256", "org", "requested_by"}
    assert committed_to(route, answered.content, served) == payload["answer_sha256"]
    return decision_id


# -- what each route serves -----------------------------------------------------------------------


@pytest.mark.parametrize("tokens", [False, True], ids=["tokens-off", "tokens-on"])
@pytest.mark.parametrize("mode", MODES)
def test_the_bytes_each_route_serves_recompute_the_commitment(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch, mode: str, tokens: bool
) -> None:
    with serving(tmp_path, db_target, monkeypatch, mode=mode, tokens=tokens) as client:
        held = client.post("/api/holds", json={"agent_id": WRITTEN, "reason": "a drill"})
        assert held.status_code == 201, held.text
        cases = [
            (DECIDE, f"/api/agents/{ACTIONS}/decide", message(REFILL)),
            (DECIDE, f"/api/agents/{ACTIONS}/decide", message(ABROAD)),
            # Held for a person: the drafts are served, one of them text that is not ASCII.
            (DECIDE, f"/api/agents/{WRITTEN}/decide", message(ABROAD)),
            (FHIR_DECIDE, f"/api/agents/{CHART}/fhir/decide", us_core_chart()),
        ]
        served = []
        for route, path, body in cases:
            answered = client.post(path, json=body)
            checked(client, route, answered, None)
            served.append(answered)
        refill, _, drafted, fhir = served
        assert b'"notice"' in refill.content and b'"notice"' in fhir.content
        assert b'"latency_ms":' in refill.content and b"." in refill.content  # floats served
        assert "outputs" not in refill.json() and "outputs" not in fhir.json()
        assert drafted.json()["outputs"]["reply_draft"] == ABROAD
        assert ABROAD.encode() in drafted.content  # served as UTF-8, escaped when hashed
        released = [a for a in refill.json()["actions"] if "release" in a]
        assert bool(released) is tokens
        assert set(fhir.json()) == {"decision", "task", "notice", "receipt"}


@pytest.mark.parametrize("mode", MODES)
def test_the_smart_launch_s_answer_recomputes_the_commitment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    ehr = FakeEhr()
    phi_mode(monkeypatch, mode)
    monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", CLIENT)
    monkeypatch.setenv("MENDARI_PUBLIC_URL", APP)
    monkeypatch.setenv("MENDARI_FHIR_ALLOWED_SERVERS", EHR)
    transport = httpx.MockTransport(ehr)
    monkeypatch.setattr(
        smart_routes, "GuardedHttp", functools.partial(GuardedHttp, transport=transport)
    )
    monkeypatch.setattr(
        smart_routes, "FhirClient", functools.partial(FhirClient, transport=transport)
    )
    app = create_app(db_path=tmp_path / "smart.db")
    with TestClient(app, base_url=APP, headers=DASHBOARD) as client:
        full_launch(client, ehr)
        own = secrets.token_bytes(32)
        answered = client.post(
            "/api/smart/decide", json=DECIDE_BODY, headers={SALT_HEADER: salt_text(own)}
        )
        checked(client, SMART_DECIDE, answered, own)
        assert set(answered.json()) == {"decision", "task", "notice", "receipt"}


# -- the salt -------------------------------------------------------------------------------------


def test_a_caller_s_own_salt_is_the_one_committed_to(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(tmp_path, db_target, monkeypatch) as client:
        for route, path, body in (
            (DECIDE, f"/api/agents/{ACTIONS}/decide", message(REFILL)),
            (FHIR_DECIDE, f"/api/agents/{CHART}/fhir/decide", us_core_chart()),
        ):
            own = secrets.token_bytes(32)
            answered = client.post(path, json=body, headers={SALT_HEADER: salt_text(own)})
            checked(client, route, answered, own)
        # Two decisions without one: a salt drawn for each, never the same.
        drawn = [
            client.post(f"/api/agents/{ACTIONS}/decide", json=message(REFILL)).json()["receipt"]
            for _ in range(2)
        ]
        assert drawn[0]["answer"]["salt"] != drawn[1]["answer"]["salt"]


@pytest.mark.parametrize(
    "given",
    [
        salt_text(bytes(31)),
        salt_text(bytes(33)),
        salt_text(bytes(32)) + "=",  # padded
        base64.b64encode(b"\xfb" * 32).decode().rstrip("="),  # base64, not base64url
        salt_text(bytes(32))[:-1] + "B",  # trailing bits that are not zero
        "",
        "not a salt at all, but words",
    ],
)
def test_a_malformed_salt_is_400_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    target = str(tmp_path / "salt.db")
    with serving(tmp_path, target, monkeypatch) as client:
        for path, body in (
            (f"/api/agents/{ACTIONS}/decide", message(REFILL)),
            (f"/api/agents/{CHART}/fhir/decide", us_core_chart()),
            ("/api/smart/decide", DECIDE_BODY),
        ):
            refused = client.post(path, json=body, headers={SALT_HEADER: given})
            assert refused.status_code == 400, (path, refused.text)
            assert given not in refused.text or not given
        with AuditStore(target) as store:
            assert store.query(limit=5) == []


def test_no_table_and_no_log_line_holds_a_salt(
    tmp_path: Path,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The canary: a salt the caller sent, and one drawn, are found in no row of any table and in
    no log record, in any of the forms a salt is written in."""
    caplog.set_level(logging.DEBUG)
    own = secrets.token_bytes(32)
    with serving(tmp_path, db_target, monkeypatch, mode="encrypt") as client:
        held = client.post("/api/holds", json={"agent_id": WRITTEN, "reason": "a drill"})
        assert held.status_code == 201
        sent = client.post(
            f"/api/agents/{WRITTEN}/decide",
            json=message(VISIT),
            headers={SALT_HEADER: salt_text(own)},
        )
        drawn = client.post(f"/api/agents/{ACTIONS}/decide", json=message(REFILL))
        salts = [own, log_format.read_salt(drawn.json()["receipt"]["answer"]["salt"])]
        assert sent.status_code == 200
    integrated(db_target)
    forms = [form for salt in salts for form in (salt_text(salt), salt.hex(), repr(salt))]
    forms += [base64.b64encode(salt).decode() for salt in salts]
    with direct(db_target) as db:
        if db.postgres:
            names = [
                row[0]
                for row in db.all(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                )
            ]
        else:
            names = [row[0] for row in db.all("SELECT name FROM sqlite_master WHERE type='table'")]
        rows = {name: db.all(f'SELECT * FROM "{name}"') for name in names}
    stored = json.dumps(rows, default=lambda value: bytes(value).hex() + repr(bytes(value)))
    assert "decisions" in rows and rows["log_leaves"]
    for salt in salts:
        assert salt not in json.dumps(rows, default=lambda value: "").encode()
        for form in (salt_text(salt), salt.hex(), repr(salt), base64.b64encode(salt).decode()):
            assert form not in stored
    logged = "\n".join(record.getMessage() + repr(record.__dict__) for record in caplog.records)
    assert not any(form in logged for form in forms)


# -- a record met committed, a decision rebuilt, a replay -----------------------------------------


def test_a_cut_commit_met_again_names_the_committed_event_and_its_salt(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first try commits and is told nothing (the answer to its `COMMIT` is lost: here
    `StoreBusy` once it committed); the next try meets the decision committed and is answered as
    recorded (`_recorded_already`). The pending receipt names the committed `decision.created`
    event, read back, never the one the answering try hashed over another head; the salt served
    verifies; and once integrated, the leaf holds that same event."""
    made: list[list[tuple[str, str, str, str, str, str]]] = []
    hashed = _chain._hashed

    def kept_hashes(*args: Any, **kwargs: Any) -> Any:
        rows = hashed(*args, **kwargs)
        made.append(rows)
        return rows

    monkeypatch.setattr(_decisions, "_hashed", kept_hashes)
    cut: list[bool] = []

    def lost(name: str, context: Mapping[str, Any]) -> None:
        # The record's own write, hashed under the chain's lock (`made`), its commit kept and its
        # answer lost: on either backend, whatever read sessions committed before it.
        if made and not cut:
            cut.append(True)
            raise StoreBusy("statement", "the answer to the COMMIT was lost")

    with serving(tmp_path, db_target, monkeypatch) as client:
        with failpoints.install({"db.commit.after": lost}):
            answered = client.post(f"/api/agents/{ACTIONS}/decide", json=message(REFILL))
        decision_id = checked(client, DECIDE, answered, None)
        tries = [
            next(row[5] for row in rows if row[0] == decision_id and row[1] == "decision.created")
            for rows in made
            if any(row[0] == decision_id for row in rows)
        ]
        assert len(tries) == 2 and tries[0] != tries[1]  # two tries, over two heads
        pending = answered.json()["receipt"]
        assert pending["event_hash"] == tries[0] != tries[1]
        integrated(db_target)
        full = client.get(pending["url"])
        assert full.status_code == 200, full.text
        leaf = log_format.decoded(base64.b64decode(full.json()["leaf"]), log_format.ENGINE_LOG)
        assert isinstance(leaf, log_format.EventLeaf) and leaf.event_hash == tries[0]


def test_a_decision_rebuilt_under_a_moved_stop_is_committed_to_as_rebuilt(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold placed between the decision and its record's lock (`StopsMoved`): the decision is
    rebuilt under it, its commitment made again over the rebuilt view with the same salt."""
    own = secrets.token_bytes(32)
    placed: list[str] = []

    def hold_now(name: str, context: Mapping[str, Any]) -> None:
        if placed:
            return
        with AuditStore(db_target) as store:
            placed.append(
                store.hold_automation(
                    org=None, agent_id=None, agent_digest=None, reason="a drill", set_by="t"
                )["id"]
            )

    with serving(tmp_path, db_target, monkeypatch) as client:
        with failpoints.install({"decision.record.before": hold_now}):
            answered = client.post(
                f"/api/agents/{ACTIONS}/decide",
                json=message(REFILL),
                headers={SALT_HEADER: salt_text(own)},
            )
        assert placed and answered.json()["outcome"] == "HUMAN_REVIEW"  # rebuilt under the hold
        checked(client, DECIDE, answered, own)


@pytest.mark.parametrize("agent", [WRITTEN, ACTIONS])
def test_a_replay_carries_the_receipt_and_no_salt_and_verifies_with_the_caller_s(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch, agent: str
) -> None:
    own = secrets.token_bytes(32)
    headers = {SALT_HEADER: salt_text(own), "Idempotency-Key": f"replay-{agent}"}
    with serving(tmp_path, db_target, monkeypatch) as client:
        first = client.post(f"/api/agents/{agent}/decide", json=message(REFILL), headers=headers)
        decision_id = checked(client, DECIDE, first, own)
        again = client.post(f"/api/agents/{agent}/decide", json=message(REFILL), headers=headers)
        assert again.status_code == 200, again.text
        replayed = again.json()
        assert replayed["id"] == decision_id and "replay" in replayed
        receipt = replayed["receipt"]
        assert receipt["status"] == "pending" and "answer" not in receipt
        assert receipt["event_hash"] == first.json()["receipt"]["event_hash"]
        payload = created(client, decision_id)["payload"]
        if replayed["replay"]["complete"]:
            assert committed_to(DECIDE, again.content, own) == payload["answer_sha256"]
        else:  # not the whole view: the answer cannot be checked, the leaf and payload can
            assert committed_to(DECIDE, again.content, own) != payload["answer_sha256"]
        integrated(db_target)
        full = client.post(f"/api/agents/{agent}/decide", json=message(REFILL), headers=headers)
        assert "status" not in full.json()["receipt"] and "answer" not in full.json()["receipt"]
