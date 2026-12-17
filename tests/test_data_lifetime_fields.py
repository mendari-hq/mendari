# SPDX-License-Identifier: Apache-2.0
"""What stays in the fields no other witness reaches: both signed logs, the registry's own
statements, a job's claim, and what a version's checks and its pull recorded."""

from __future__ import annotations

import base64
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import Agent, Decision
from mendari import log_format as fmt
from mendari.core import checkpoint, tenancy
from mendari.core.agent_store import PURGE_AFTER_DAYS, AgentStore, OrgPins
from mendari.core.log import integrator as integration
from mendari.core.log.integrator import Integrator
from mendari.errors import EvaluationUnrecorded, StoreBusy
from mendari.evals.store_jobs import JobPaused
from mendari.hub import archive, yank
from mendari.hub.client import fetch, pinned_in
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore
from mendari.providers.base import waiting_run
from tests.conftest import Registry, encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.test_agent_store import files_of, renamed
from tests.test_data_lifetime_identity import _rows, moment  # noqa: F401 (a fixture)
from tests.test_data_lifetime_records import AGENT, ORG, _dataset, _where
from tests.test_data_lifetime_registry import _rows as _hub_rows
from tests.test_data_lifetime_registry import _where as _hub_where
from tests.test_data_lifetime_registry import _withdraw
from tests.test_data_lifetime_uploads import AUTHOR, _jobs
from tests.test_hub_client import Hub, hub  # noqa: F401 (a fixture)
from tests.test_hub_routes import as_published
from tests.test_improvement_accounting import meter
from tests.test_registry_chain import NAME, NAMESPACE, TRIAGE

ORIGIN = "log.synthetic.invalid/mendari/synthetic-log-saxifrage"
VERSION = (NAMESPACE, NAME, TRIAGE.version)


def _turned(turn: Callable[[], integration.Turn]) -> None:
    """Turns until the log has walked its whole stream and signed, as its schedule drives them."""
    for _ in range(40):
        done = turn()
        assert done.alert is None, done
        if done.signed and not done.more:
            return
    raise AssertionError("the log never caught up")


@pytest.fixture
def signing(monkeypatch: pytest.MonkeyPatch) -> str:
    """The registry's own key and its log's, under a name of the log's that says whose it is.
    Turns are the test's alone."""
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    key = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", key)
    monkeypatch.setattr(RegistryLog, "start", lambda self: None)
    return key


def test_retained_registry_log(
    signing: str, registry: Registry, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting a version and replacing the log's key leave each signed head, the successor's
    introduction, the namespace on its leaves and in the walk, and the log's own name."""
    monkeypatch.setattr(integration, "CHECKED_A_TURN", 2)
    assert registry.publish().status_code == 201
    store = registry.operator
    _turned(lambda: RegistryLog(store).integrator().turn())
    following = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_NEXT_KEY", following)
    assert RegistryLog(store).integrator().turn(introduce=True).introduced
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", following)
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_NEXT_KEY")
    _withdraw(registry, VERSION, "synthetic reason", "operator")
    writer = RegistryLog(store).integrator()
    _turned(lambda: writer.turn(heartbeat=True))
    assert store.purge_keys(timeout_s=5.0) == 0

    with RegistryStore(db_target) as reopened:
        (gone,) = _hub_rows(reopened, "SELECT namespace, name, version FROM hub_deletions")
        assert tuple(gone.values()) == VERSION
        assert not _hub_rows(reopened, "SELECT * FROM hub_archives")
        heads = _hub_rows(reopened, "SELECT note FROM hub_log_heads ORDER BY size")
        assert len(heads) >= 3  # the first key's, the introduction's and the successor's
        assert {
            fmt.read_head(fmt.read_note(row["note"]).text, fmt.REGISTRY_LOG).origin for row in heads
        } == {ORIGIN}
        (entry,) = _hub_rows(
            reopened, "SELECT introduction FROM hub_log_leaves WHERE introduction IS NOT NULL"
        )
        assert ORIGIN in entry["introduction"]
        found = _hub_where(
            db_target,
            {"origin": ORIGIN, "org": NAMESPACE, "key": "log.root-introduction", "secret": signing},
        )
        assert "secret" not in found
        assert found["origin"] == {
            "hub_meta.value",
            "hub_log_heads.note",
            "hub_log_leaves.introduction",
            "hub_log_walked.walk",
        }
        assert found["org"] >= {"hub_log_leaves.org", "hub_log_walked.walk"}
        assert found["key"] == {"hub_meta.key"}
        assert reopened.verify()["ok"]


def test_retained_engine_log(
    db_target: str, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Erasing a decision's input and replacing the log's key leave each signed head, the
    successor's introduction and, in the walk, the organization."""
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ORIGIN)
    monkeypatch.setattr(integration, "CHECKED_A_TURN", 2)
    first, following = os.urandom(32), os.urandom(32)
    text = "synthetic words burdock"
    with encrypted_store(db_target) as store, tenancy.acting_for(ORG):
        case = Decision(triage_agent, store=store)(message(text))
        opening = Integrator(store, first)
        _turned(opening.turn)
        assert Integrator(store, first, following).turn(introduce=True).introduced
        store.erase_input(case.id, erased_by="operator", reason="request")
        assert store.purge(0, source="command")["inputs"] == 0  # there is nothing left to erase
        writer = Integrator(store, following)
        _turned(lambda: writer.turn(heartbeat=True))
    with encrypted_store(db_target) as reopened:
        heads = _rows(reopened, "SELECT note FROM log_heads ORDER BY size")
        assert len(heads) >= 3
        (entry,) = _rows(
            reopened, "SELECT introduction FROM log_leaves WHERE introduction IS NOT NULL"
        )
        assert ORIGIN in entry["introduction"]
        found = _where(db_target, reopened.phi, {"origin": ORIGIN, "org": ORG, "text": text})
        assert "text" not in found
        assert found["origin"] == {
            "settings.value",
            "log_heads.note",
            "log_leaves.introduction",
            "log_walked.walk",
        }
        assert found["org"] >= {"log_leaves.org", "log_walked.walk"}
        assert reopened.verify(notes=True)["ok"]


def test_retained_checkpoint_statement(
    db_target: str,
    triage_agent: Agent,
    moment: Callable[[timedelta], None],  # noqa: F811
) -> None:
    """A day's signed statement outlives the input it was signed over, every purge and the key
    that signed it."""
    keys = [Ed25519PrivateKey.generate() for _ in range(2)]
    with encrypted_store(db_target) as store, tenancy.acting_for(ORG):
        case = Decision(triage_agent, store=store)(message("synthetic words tansy"))
        signed = [store.record_checkpoint(signer=keys[0])["signed"]]
        store.erase_input(case.id, erased_by="operator", reason="request")
        moment(timedelta(days=400))
        signed.append(store.record_checkpoint(signer=keys[1])["signed"])
        assert store.purge(0, source="schedule")["inputs"] == 0
        assert store.purge_access() == 0 and store.purge_keys() == 0
    marks = {f"head{n}": each["head"] for n, each in enumerate(signed)}
    marks |= {f"key{n}": each["key_id"] for n, each in enumerate(signed)}
    assert len(set(marks.values())) == 4
    with encrypted_store(db_target) as reopened:
        rows = _rows(reopened, "SELECT statement FROM checkpoint_statements ORDER BY day")
        kept = [lifetime.parse(row["statement"]) for row in rows]
        assert kept == signed
        for statement, key in zip(kept, keys, strict=True):
            assert checkpoint.problem(statement, key.public_key()) is None
        found = _where(db_target, reopened.phi, marks)
        assert all("checkpoint_statements.statement" in found[name] for name in marks)
        assert found["key0"] == {"checkpoint_statements.statement"}
        assert reopened.verify(notes=True)["ok"]


def test_retained_acceptance(signing: str, registry: Registry, db_target: str) -> None:
    """A version the registry counter-signed, then recalled and deleted, keeps the signed
    statement that names it, its publisher's key and its archive."""
    assert registry.publish().status_code == 201
    (before,) = _hub_rows(registry.operator, "SELECT * FROM hub_acceptances")
    _withdraw(registry, VERSION, "synthetic reason", "operator")
    with RegistryStore(db_target) as reopened:
        assert not _hub_rows(reopened, "SELECT * FROM hub_archives")
        for table in ("yanks", "deletions"):
            (row,) = _hub_rows(reopened, f"SELECT namespace, name, version FROM hub_{table}")
            assert tuple(row.values()) == VERSION, table
        (kept,) = _hub_rows(reopened, "SELECT * FROM hub_acceptances")
        assert kept == before
        assert (kept["namespace"], kept["name"], kept["version"]) == VERSION
        record = lifetime.parse(kept["record"])
        marks = {"agent": TRIAGE.id, "signature": record["signature"]}
        found = _hub_where(db_target, marks)
        assert "hub_acceptances.record" in found["agent"]
        assert "hub_acceptances.record" in found["signature"]
        assert reopened.verify()["ok"]


def test_retained_publisher_use(registry: Registry, db_target: str) -> None:
    """A namespace whose only token and key were revoked keeps what kind of publisher it is
    said to be, and the last day that token was used."""
    store = registry.operator
    assert registry.publish().status_code == 201
    namespace = TRIAGE.id.partition("/")[0]
    store.set_publisher_type(namespace, "institutional", by="operator")
    (token,) = [row for row in store.tokens() if row["namespace"] == namespace]
    (key,) = store.namespace(namespace)["keys"]
    store.revoke_token(token["id"], org=None, by="operator")
    store.revoke_key(namespace, key["key_id"], reason="retired", by="operator")
    assert registry.fixtures and store.publisher(registry.fixtures[0]) is None
    assert registry.publish().status_code == 403  # nothing is published with them again
    assert store.purge_keys(timeout_s=5.0) == 0
    with RegistryStore(db_target) as reopened:
        (row,) = _hub_rows(
            reopened,
            f"SELECT publisher_type FROM hub_namespaces WHERE name = '{namespace}'",
        )
        assert row == {"publisher_type": "institutional"}
        found = _hub_where(db_target, {"type": "institutional", "token": token["id"]})
        assert "hub_namespaces.publisher_type" in found["type"]
        assert {"hub_token_use.token_id", "hub_publisher_tokens.id"} <= found["token"]
        assert reopened.verify()["ok"]


@pytest.mark.parametrize("ended", ["done", "failed"])
def test_covered_job_claim(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    """A slice that dropped a paid case leaves its refusal on the row, in words. Going on with a
    person's confirmation, or failing, clears it."""
    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        version = agents.admit(
            ORG, files_of(renamed(tmp_path, AGENT)), by=AUTHOR, source="upload"
        ).digest
        job = _jobs(agents).create(
            ORG, by=AUTHOR, digest=version, dataset={"id": _dataset(agents, version)}
        )

        def interrupted(_: int) -> None:
            run = waiting_run()
            assert run is not None
            run.mark(StoreBusy("lock"))

        with monkeypatch.context() as patch:
            meter(patch, after=interrupted)
            with pytest.raises(EvaluationUnrecorded) as refused:
                _jobs(agents).advance(ORG, job["id"], reader="reader")
        marks = {"words": str(refused.value)}
        (row,) = _rows(store, "SELECT state, claim, claimed_until FROM store_jobs")
        assert row["claim"].startswith("paused:") and row["claimed_until"] is None
        assert "store_jobs.claim" in _where(db_target, store.phi, marks)["words"]
        with pytest.raises(JobPaused):  # it says so until a person confirms
            _jobs(agents).advance(ORG, job["id"], reader="reader")
        assert "store_jobs.claim" in _where(db_target, store.phi, marks)["words"]
        if ended == "failed":
            agents.withdraw(ORG, version, by=AUTHOR)
        state = _jobs(agents).advance(ORG, job["id"], reader="reader", pay_again=True)
        while state["state"] not in ("done", "failed"):
            state = _jobs(agents).advance(ORG, job["id"], reader="reader")
        assert state["state"] == ended
    with encrypted_store(db_target) as reopened:
        assert _rows(reopened, "SELECT state, claim, claimed_until FROM store_jobs") == [
            {"state": ended, "claim": None, "claimed_until": None}
        ]
        assert _where(db_target, reopened.phi, marks) == {}
        assert reopened.verify(notes=True)["ok"]


def test_retained_version_findings(tmp_path: Path, db_target: str) -> None:
    """A draft whose own test does not fit its schema keeps what was found, the test's name in
    it, after it is withdrawn and its files are gone."""
    marks = {"case": "synthetic case name lungwort"}
    root = renamed(tmp_path, AGENT)
    tests = next(p for p in root.rglob("*.yaml") if p.name != "agent.yaml")
    written = yaml.safe_load(tests.read_text())
    written.append(
        {"name": marks["case"], "input": {"other": 1}, "expect": {"not_outcome": "BLOCK"}}
    )
    tests.write_text(yaml.safe_dump(written, sort_keys=False))
    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        admitted = agents.admit(ORG, files_of(root), by=AUTHOR, source="upload")
        found = agents.version(ORG, admitted.digest)["validation"]
        assert found and all(p["kind"] == "tests" and marks["case"] in p["text"] for p in found)
        assert "store_files.data" in _where(db_target, store.phi, marks)["case"]
        _purged(agents, ORG, admitted.digest)
        assert not _rows(store, "SELECT sha256 FROM store_files")
    with encrypted_store(db_target) as reopened:
        assert _where(db_target, reopened.phi, marks) == {"case": {"store_versions.validation"}}
        assert reopened.verify(notes=True)["ok"]


def _purged(agents: AgentStore, org: str, digest: str) -> None:
    """Withdraw a draft and run the file purge a day before its files are due, then after."""
    at = datetime.fromisoformat(agents.withdraw(org, digest, by=AUTHOR)["state_at"])
    assert not agents.purge(now=at + timedelta(days=PURGE_AFTER_DAYS - 1))
    assert agents.purge(now=at + timedelta(days=PURGE_AFTER_DAYS + 1))


def test_retained_pull_record(
    hub: Hub,  # noqa: F811
    tmp_path: Path,
    db_target: str,
) -> None:
    """A version pulled from a registry, then withdrawn, keeps where it came from after its
    files are gone: the registry's address, the namespace and the key that signed it."""
    name = "synthetic-publisher-lovage"
    token, key = hub.namespace(name)
    hub.client(token).push(as_published(tmp_path, f"{name}/inbox-router"), key)
    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        with pinned_in(OrgPins(store, ORG, AUTHOR)):
            fetched = fetch(f"{name}/inbox-router", hub.client())
        digest = agents.admit_pulled(ORG, fetched, by=AUTHOR).digest
        (row,) = _rows(store, "SELECT source, pulled FROM store_versions")
        origin = lifetime.parse(row["pulled"])
        assert row["source"] == "hub" and origin == fetched.origin
        marks = {"registry": hub.url, "namespace": name, "key": archive.key_id(key.public_key())}
        assert (origin["registry"], origin["key_id"]) == (marks["registry"], marks["key"])
        _purged(agents, ORG, digest)
    with encrypted_store(db_target) as reopened:
        assert not _rows(reopened, "SELECT sha256 FROM store_files")
        (kept,) = _rows(reopened, "SELECT state, pulled FROM store_versions")
        assert kept["state"] == "withdrawn" and lifetime.parse(kept["pulled"]) == origin
        found = _where(db_target, reopened.phi, marks)
        assert all("store_versions.pulled" in found[each] for each in marks)
        assert reopened.verify(notes=True)["ok"]
