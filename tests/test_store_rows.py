# SPDX-License-Identifier: Apache-2.0
"""The agent store, the connections, the written rounds and the evaluation jobs write, row for
row, what they wrote before E3's batch 5 made each of their exclusive sessions one statement
under the chain's lock (notes/plans/e3-completion.md, section 5, batch 5; ADR-0038).

A scenario (`scenario`) drives every site the batch converts through the branches the suite
reaches: versions put, refused, withdrawn and purged (a withdrawn version's files, and orphans),
an archive in parts, pinned keys, authors' keys added, refused and revoked, datasets of both
kinds, sealed, proposals accepted and dismissed, promotions that retire the one before and a
retirement (`core/agent_store.py`); a connection set with a token, kept, moved, allowed off the
list and cleared (`core/connections.py`); a round made with its usage, assigned, read, graded,
assigned again after a grader's membership ended, and closed (`core/written.py`); and a job
made, run slice by slice and reported, one failed (`evals/store_jobs.py`). Every draw is fixed
(`ids.seeded`, `uuid.uuid4` from a counter, the credentials' `secrets`, fixed keys) and the
clock moves only where the scenario moves it, with the chain stamped from it
(`clock.override`), so the rows are the same bytes at each run.

The original E3 scenario supplied three ordinary upload rows as corrections, with
no source decisions. Its frozen references remain evidence of the precise input
now refused. For parity of all tables, including the chain, run the full scenario
with three actual reviews. The reviewed-* references were written with the prior
writer at be37dec5, before the source checks, at `mendari-engine/5`: the rows `/6` writes are
held to them but for what `/6` changes, each difference checked (`tests/support/rows_at_six.py`).
SQLite and Postgres each have a reference because row types depend on the database."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import secrets
import shutil
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import AuditStore, Decision, load_agent
from mendari.core import clock, ids, tenancy
from mendari.core.agent_store import AgentStore, OrgPins, StoreError
from mendari.core.connections import ConnectionRefused, ConnectionStore
from mendari.core.phi import PhiPolicy
from mendari.core.written import WrittenStore
from mendari.errors import MendariError, NoAssignment
from mendari.evals import harness, resolve_dataset, stats, store_jobs, written
from mendari.evals.corrections import corrections_dataset, jsonl
from mendari.evals.store_jobs import JobStore
from mendari.hub import archive
from mendari.hub.archive import agent_files
from mendari.providers import reach
from mendari.providers.base import Metered
from mendari.providers.http import ALLOWED_ORIGINS_ENV
from mendari.providers.judge import Judge
from tests.conftest import ROOT, TRIAGE_DIR, message
from tests.support import rows_at_six

REFERENCE = ROOT / "tests" / "fixtures" / "store_rows"
WRITER = ROOT / "tests" / "fixtures" / "mini-agents" / "written-mini"
KEY = bytes(range(32))
HASH = bytes(range(32, 64))
ORG, OTHER = "clinic-a", "clinic-b"
ISSUER = "https://idp.example.org"
START = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
LISTED = "https://agents.example.org"
PASS = {"safe_to_send": "yes", "addresses_request": "fully", "plain_language": "yes"}


class Clock:
    """The scenario's clock: still until `step` moves it."""

    def __init__(self) -> None:
        self.now = START

    def step(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def fixed(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    """Every draw fixed and the clock still: ids and nonces from one seed, `uuid.uuid4` and the
    credentials from counters, the chain stamped from the clock; names looked up as public."""
    counter = itertools.count(1)
    made = itertools.count(1)
    monkeypatch.setattr(secrets, "token_hex", lambda n=32: f"{next(counter):0{2 * n}x}")
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n=32: f"t{next(counter):0{n}d}")
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(made), version=4))
    monkeypatch.setattr(reach, "resolve", lambda host, port: ["93.184.216.34"])
    # A report names the engine's version: the one the reference was written with, so that a
    # release's version change is no change of rows.
    monkeypatch.setattr(store_jobs, "_engine", lambda: "0.3.3")
    monkeypatch.setattr(harness, "__version__", "0.3.3")
    monkeypatch.setattr(written, "__version__", "0.3.3")
    monkeypatch.setenv(ALLOWED_ORIGINS_ENV, LISTED)
    # The log's origin given, as the reference was written before a default one drew its digits
    # from the seed: no other draw moves (the default's form is tests/test_log_settings.py's).
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "localhost/mendari/log")
    moved = Clock()
    with (
        ids.seeded(20261208),
        clock.override(
            utc=lambda: moved.now, monotonic=lambda: moved.now.timestamp(), chain_uses_clock=True
        ),
    ):
        yield moved


def scenario(target: str, moved: Clock, scratch: Path) -> None:
    """Every site of the batch, through its branches."""
    with AuditStore(target, phi=PhiPolicy(mode="encrypt", key=KEY, hash_key=HASH)) as store:
        agents = AgentStore(store, scratch=scratch / "loaded")
        first, second = versions(agents, moved, scratch)
        uploads(agents, moved)
        keys(agents, moved)
        datasets = kept_datasets(agents, moved, first)
        jobs = JobStore(
            agents,
            served=lambda: {},
            decision_for=lambda agent, variants: Decision(
                agent, providers=dict(variants), origin_cap=False
            ),
        )
        report = evaluated(jobs, moved, first, datasets["cases"])
        promotions(agents, moved, first, second, report, datasets["improvement"])
        connections(store, moved)
        rounds(store, moved)
        assert agents.purge(orphans=True) == 1  # the orphan only
        moved.step(days=31)
        assert agents.purge() >= 1  # the withdrawn version's files, past their days
        assert agents.purge() == 0
        checked = store.verify()
        assert checked["ok"] is True, checked


def renamed(base: Path, agent_id: str = f"{ORG}/inbox-router") -> dict[str, bytes]:
    """The triage fixture's files under an organization's id."""
    root = base / agent_id.replace("/", "-")
    shutil.copytree(TRIAGE_DIR, root)
    manifest = yaml.safe_load((root / "agent.yaml").read_text())
    manifest["id"] = agent_id
    (root / "agent.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in agent_files(root)}


def versions(agents: AgentStore, moved: Clock, scratch: Path) -> tuple[str, str]:
    files = renamed(scratch / "a")
    first = agents.put(ORG, files, by="ada", source="upload")
    with pytest.raises(StoreError):
        agents.put(ORG, files, by="ada", source="upload")  # held already
    moved.step(seconds=1)
    edited = dict(files)
    edited["tests/cases.yaml"] += b"\n# an edit\n"
    second = agents.put(ORG, edited, by="bea", source="edit", parent=first.digest)
    with pytest.raises(StoreError):
        agents.put(ORG, edited, by="bea", source="edit", parent="sha256:" + "0" * 64)
    moved.step(seconds=1)
    dropped = dict(files)
    dropped["tests/cases.yaml"] += b"\n# withdrawn\n"
    gone = agents.put(ORG, dropped, by="ada", source="upload")
    agents.withdraw(ORG, gone.digest, by="ada", reason="  not  this one ")
    with pytest.raises(StoreError):
        agents.withdraw(ORG, gone.digest, by="ada")
    with pytest.raises(StoreError):
        agents.put(ORG, edited, by="bea", source="edit", parent=gone.digest)
    other = agents.put(OTHER, renamed(scratch / "b", f"{OTHER}/inbox-router"), by="cy",
                       source="upload")  # fmt: skip
    assert other.digest
    # A file kept before the lock by a request refused under it: an orphan the purge removes.
    agents._keep_files({"f" * 64: b"an orphan"})
    moved.step(seconds=1)
    return first.digest, second.digest


def uploads(agents: AgentStore, moved: Clock) -> None:
    data = b"0123456789" * 10
    stale = agents.begin_upload(ORG, by="ada", size=len(data), sha256="a" * 64)
    agents.add_part(ORG, stale["upload"], 0, data[:40])
    moved.step(days=2)
    # Upload leases and the sweep now use the database clock. Move only
    # this temporary fixture's creation time to match the simulated age.
    with agents.store._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_uploads SET created_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00.000+00:00", stale["upload"]),
        )
    made = agents.begin_upload(ORG, by="ada", size=len(data), sha256="b" * 64)  # drops the stale
    agents.add_part(ORG, made["upload"], 0, data[:60])
    agents.add_part(ORG, made["upload"], 1, data[60:])
    agents.add_part(ORG, made["upload"], 1, data[60:])  # sent again: replaced
    with pytest.raises(StoreError):
        agents.add_part(ORG, made["upload"], 2, b"past the size")
    agents.finish_upload(ORG, made["upload"])
    pins = OrgPins(agents.store, ORG, "ada")
    pins.write({"hub": {"acme": ["k1"], "registry": "r1"}})
    pins.write({"hub": {"acme": ["k1", "k2"], "registry": "r1"}})
    moved.step(seconds=1)


def keys(agents: AgentStore, moved: Clock) -> None:
    pems = [
        archive.public_pem(Ed25519PrivateKey.from_private_bytes(bytes([n]) * 32).public_key())
        for n in (1, 2)
    ]
    one = agents.add_key(ORG, pems[0].decode(), by="ada")
    with pytest.raises(StoreError):
        agents.add_key(ORG, pems[0].decode(), by="ada")
    agents.add_key(ORG, pems[1].decode(), by="ada")
    agents.add_key(OTHER, pems[0].decode(), by="cy")
    moved.step(seconds=1)
    agents.revoke_key(ORG, one["key_id"], by="ada")
    with pytest.raises(StoreError):
        agents.revoke_key(ORG, one["key_id"], by="ada")
    with pytest.raises(StoreError):
        agents.revoke_key(ORG, "no-such-key", by="ada")
    moved.step(seconds=1)


def lines(n: int) -> bytes:
    kept = (TRIAGE_DIR / "data" / "test.jsonl").read_bytes().splitlines()[:n]
    return b"\n".join(kept) + b"\n"


def kept_datasets(agents: AgentStore, moved: Clock, digest: str) -> dict[str, str]:
    cases = agents.add_dataset(ORG, lines(4), by="ada", name="cases", digest=digest)
    agent = agents.load(ORG, digest)
    with tenancy.acting_for(ORG):
        decide = Decision(agent, store=agents.store)
        for body in ("hello?", "an appointment", "a follow-up question"):
            result = decide(message(body))
            agents.store.resolve_review(result.id, final_label="billing", reviewer="bea")
            moved.step(seconds=1)
    records, skipped = corrections_dataset(
        agents.store, org=ORG, agent_ids=[agent.id], reader="ada"
    )
    assert not skipped and len(records) == 3
    improvement = agents.add_dataset(
        ORG, jsonl(records), by="ada", name="improvement", digest=digest, kind="improvement"
    )
    moved.step(seconds=1)
    return {"cases": str(cases["id"]), "improvement": str(improvement["id"])}


def evaluated(jobs: JobStore, moved: Clock, digest: str, dataset: str) -> str:
    made = jobs.create(ORG, by="ada", digest=digest, dataset={"id": dataset})
    moved.step(seconds=1)
    state = made
    while state["state"] != "done":
        state = jobs.advance(ORG, made["id"])
        moved.step(seconds=1)
    # A job whose agent is gone by its report is failed with that reason.
    failing = jobs.create(ORG, by="ada", digest=digest, dataset={"name": "test"})
    assert jobs._fail(ORG, failing["id"], None, "its agent changed") is not None
    moved.step(seconds=1)
    return str(state["report_id"])


def promotions(
    agents: AgentStore, moved: Clock, first: str, second: str, report: str, improvement: str
) -> None:
    case_ids = [str(r["id"]) for r in agents.dataset_records(ORG, improvement)]
    agents.decide_proposal(ORG, first, improvement, case_ids[0], by="ada", accept=True)
    agents.decide_proposal(ORG, first, improvement, case_ids[1], by="ada", accept=False)
    agents.decide_proposal(ORG, first, improvement, case_ids[0], by="bea", accept=False)
    moved.step(seconds=1)
    with pytest.raises(StoreError):
        agents.promote(ORG, first, approver="cmo", reports=["no-such-report"], reference="r")
    made = agents.promote(
        ORG, first, approver="cmo", reports=[report], reference="ref-1", note="first"
    )
    moved.step(seconds=1)
    with agents.store._db.session(exclusive=True) as db:  # the second's report, as a job's
        row = db.one("SELECT * FROM eval_reports WHERE id = ?", (report,))
        assert row is not None
        named = json.loads(row["report"])
        named["agent"]["digest"] = second
        db.all(
            "INSERT INTO eval_reports (id, created_at, agent_id, dataset, report, org, ledger) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("report-2", row["created_at"], row["agent_id"], row["dataset"],
             json.dumps(named, sort_keys=True), ORG, row["ledger"]),
        )  # fmt: skip
    replaced = agents.promote(
        ORG, second, approver="cmo", reports=["report-2"], reference="ref-2", automate=True
    )
    assert agents.promotion(ORG, made["id"])["retired_by"] == "cmo"
    moved.step(seconds=1)
    agents.retire(ORG, replaced["id"], by="cmo")
    with pytest.raises(StoreError):
        agents.retire(ORG, replaced["id"], by="cmo")
    moved.step(seconds=1)


def connections(store: AuditStore, moved: Clock) -> None:
    held = ConnectionStore(store)
    agent = f"{ORG}/inbox-router"
    held.set(ORG, agent, endpoint=f"{LISTED}/decide", by="ada", token="tok-1")
    held.set(ORG, agent, endpoint=f"{LISTED}/decide", by="ada")  # nothing changed
    moved.step(seconds=1)
    held.set(ORG, agent, endpoint=f"{LISTED}/other", by="ada")  # the token dropped
    held.set(ORG, agent, endpoint=f"{LISTED}/other", by="ada", token="tok-2")
    moved.step(seconds=1)
    with pytest.raises(ConnectionRefused):
        held.set(ORG, agent, endpoint="https://elsewhere.example.org/x", by="ada")
    held.set(ORG, agent, endpoint="https://elsewhere.example.org/x", by="op", allow_origin=True)
    held.set(ORG, agent, endpoint="https://elsewhere.example.org/y", by="ada", token=None)
    moved.step(seconds=1)
    held.clear(ORG, agent, by="ada")
    with pytest.raises(ConnectionRefused):
        held.clear(ORG, agent, by="ada")
    held.set(OTHER, f"{OTHER}/inbox-router", endpoint=f"{LISTED}/b", by="cy", token="tok-3")
    moved.step(seconds=1)


def labeller(store: AuditStore, subject: str) -> str:
    made = store.record_user(issuer=ISSUER, subject=subject, email=None, name=subject)
    if store.organization(ORG) is None:
        store.create_organization(org=ORG, name="Clinic A", created_by="test")
    store.add_membership(org=ORG, roles=["labeller"], created_by="test", user_id=made["id"])
    return str(made["id"])


def rounds(store: AuditStore, moved: Clock) -> None:
    agent = load_agent(WRITER)
    run = written.run(
        Decision(agent, origin_cap=False),
        resolve_dataset(agent, "written"),
        "reply_quality",
        judge=Judge(agent, "reply_quality", mode="canned"),
    )
    paid = replace(run, usage={"llm": Metered(calls=3, priced=3, input_tokens=9, output_tokens=4,
                                              cost_usd=0.003)})  # fmt: skip
    rounds = WrittenStore(store)
    made = rounds.create_round(ORG, agent, "reply_quality", paid, sample=4, seed=7, created_by="o")
    graders = [labeller(store, name) for name in ("gil", "hal", "ivy")]
    moved.step(seconds=1)
    rounds.assign(made["round"], graders[:2], double=0.5)
    rounds.assign(made["round"], graders[:2], double=0.5)  # every item has its graders
    moved.step(seconds=1)
    shown = rounds.next_item(graders[0], org=ORG)
    assert shown is not None
    rounds.record_grades(shown["assignment"], graders[0], PASS, org=ORG)
    with pytest.raises(NoAssignment):
        rounds.record_grades(shown["assignment"], graders[0], PASS, org=ORG)
    moved.step(seconds=1)
    # The second grader's membership ends: their open items go to the third.
    found = store.membership_in_force(graders[1], ORG)
    assert found is not None
    store.remove_membership(found["id"], org=ORG, removed_by="test")
    rounds.assign(made["round"], [graders[0], graders[2]], double=0.5)
    while (item := rounds.next_item(graders[2], org=ORG)) is not None:
        rounds.record_grades(item["assignment"], graders[2], PASS, org=ORG)
        moved.step(seconds=1)
    rounds.close(made["round"], by="ops", resamples=stats.RESAMPLES)
    with pytest.raises(MendariError):
        rounds.close(made["round"], by="ops")
    moved.step(seconds=1)


# A value longer than this is held by its SHA-256 (a file's bytes, a ledger, a sealed text):
# equal or not all the same, and the reference stays small.
LONG = 256


# A float's last digits are the platform's math library's (macOS and glibc differ in the last
# place of an interval's bound): each is held to 12 significant digits, in a value and in JSON.
DIGITS = 12


def _rounded(value: Any) -> Any:
    if isinstance(value, float):
        return float(f"{value:.{DIGITS}g}")
    if isinstance(value, dict):
        return {key: _rounded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_rounded(item) for item in value]
    return value


def _value(value: Any) -> Any:
    if isinstance(value, memoryview):
        value = bytes(value)
    if isinstance(value, bytes):
        value = value.hex()
    if isinstance(value, float):
        return _rounded(value)
    if isinstance(value, str) and value[:1] in "{[":
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict | list) and _rounded(parsed) != parsed:
            value = json.dumps(_rounded(parsed), sort_keys=True, ensure_ascii=False)
    if isinstance(value, str) and len(value) > LONG:
        return "sha256:" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
    return value


def dump(target: str, *, at_five: bool = False) -> dict[str, list[str]]:
    """Every table's rows, each as canonical JSON, sorted: what the reference holds. `at_five`:
    each row first as the `/5` writer wrote it (`rows_at_six.settle`), less an event's hashes."""
    with AuditStore(target, marks=False, read_only=True) as store, store._db.snapshot() as db:
        if store.backend == "sqlite":
            names = [
                r["name"]
                for r in db.all(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite%'"
                )
            ]
        else:
            names = [
                r["table_name"]
                for r in db.all(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                )
            ]
        tables = {name: db.all(f'SELECT * FROM "{name}"') for name in sorted(names)}
    if at_five:
        kept = rows_at_six.records(tables.get("decisions", []))
        for name, rows in tables.items():
            for row in rows:
                rows_at_six.settle(name, row, kept)
    return {
        name: sorted(
            json.dumps({k: _value(v) for k, v in row.items()}, sort_keys=True, default=str)
            for row in rows
        )
        for name, rows in tables.items()
    }


def test_original_batch_5_dataset_has_no_reviewed_sources(
    db_target: str, tmp_path: Path, fixed: Clock
) -> None:
    with AuditStore(db_target, phi=PhiPolicy(mode="encrypt", key=KEY, hash_key=HASH)) as store:
        expected = json.loads((REFERENCE / f"{store.backend}.json").read_text(encoding="utf-8"))
        rows = [json.loads(row) for row in expected["store_datasets"]]
        (old,) = [row for row in rows if row["kind"] == "improvement"]
        assert old["sha256"] == hashlib.sha256(lines(3)).hexdigest()
        assert old["cases"] == 3 and not expected["decisions"]
        agents = AgentStore(store, scratch=tmp_path / "loaded")
        digest, _ = versions(agents, fixed, tmp_path)
        assert digest == old["digest"]
        with pytest.raises(StoreError) as refused:
            agents.add_dataset(
                ORG, lines(3), by="ada", name="improvement", digest=digest, kind="improvement"
            )
        assert refused.value.status == 409
        assert not agents.datasets(ORG) and store.verify()["ok"]


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
def test_every_site_matches_the_previous_writer_with_reviewed_sources(
    kind: str, tmp_path: Path, fixed: Clock
) -> None:
    if kind == "sqlite":
        target = str(tmp_path / "audit.db")
        scenario(target, fixed, tmp_path)
        found = dump(target, at_five=True)
    else:
        from tests.conftest import postgres_target

        with postgres_target() as target:
            scenario(target, fixed, tmp_path)
            found = dump(target, at_five=True)
    reference = REFERENCE / f"reviewed-{kind}.json"
    # A `/5` writer wrote the reference; this release writes `/6` and never writes it again.
    assert os.environ.get("MENDARI_STORE_ROWS") != "update", (
        "the reference stays as the /5 writer wrote it"
    )
    expected = json.loads(reference.read_text(encoding="utf-8"))
    # Written at `/5`: every byte the same, but for what `/6` changes (`rows_at_six`).
    assert sorted(found) == sorted(expected)
    for table in expected:
        before = rows_at_six.unhashed(table, [json.loads(row) for row in expected[table]])
        assert found[table] == sorted(json.dumps(row, sort_keys=True) for row in before), table
