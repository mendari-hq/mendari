# SPDX-License-Identifier: Apache-2.0
"""What ending a machine's, a person's or a version's use leaves on the engine's own rows."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import Agent, AuditStore, Decision
from mendari.core import clock, tenancy
from mendari.core.agent_store import AgentStore, OrgPins, StoreError
from mendari.core.connections import ConnectionStore
from mendari.core.idempotency import KeyScope, key_hash
from mendari.core.log.integrator import Integrator
from mendari.core.phi import PhiPolicy
from mendari.core.written import WrittenStore
from mendari.evals import store_jobs
from mendari.evals.corrections import jsonl
from mendari.hub import archive
from mendari.providers import reach
from mendari.providers.base import Metered
from mendari.providers.http import ALLOWED_ORIGINS_ENV
from tests.conftest import encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.support.data_lifetime_scan import inspect_store
from tests.test_agent_store import files_of, renamed
from tests.test_data_lifetime_grading import RUBRIC, _assign
from tests.test_data_lifetime_identity import _rows, moment  # noqa: F401 (a fixture)
from tests.test_data_lifetime_uploads import AUTHOR, GROUP, NAME, TAIL, _jobs

ORG = "synthetic-clinic-aspen"
AGENT = f"{ORG}/inbox-router"


def _where(target: str, phi: PhiPolicy, marks: dict[str, str]) -> dict[str, set[str]]:
    """The fields that hold each marker, each field once."""
    return {name: set(found) for name, found in inspect_store(target, phi, marks).items()}


def test_covered_connection(db_target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Clearing a connection empties its address, its token and who set each. The row keeps the
    organization, the agent and who cleared it, and the events keep the origin."""
    monkeypatch.setenv(ALLOWED_ORIGINS_ENV, "https://synthetic-listed.invalid")
    monkeypatch.setattr(reach, "resolve", lambda host, port: ["1.1.1.1"])
    origin = "https://synthetic-agent-lilac.example.org"
    marks = {
        "path": "synthetic-path-rowan",
        "token": "synthetic-token-teasel",
        "origin": origin,
        "setter": "synthetic-setter-yew",
        "clearer": "synthetic-clearer-vetch",
        "org": ORG,
        "agent": AGENT,
    }
    row = "agent_connections."

    def cleared(current: AuditStore) -> None:
        assert ConnectionStore(current).resolve(ORG, AGENT) is None
        (kept,) = _rows(current, "SELECT * FROM agent_connections")
        assert {name for name, value in kept.items() if value is None} == {
            "endpoint",
            "token",
            "token_set_by",
            "token_set_at",
            "allowed_origin",
            "allowed_by",
            "allowed_at",
        }
        assert (kept["org"], kept["agent_id"], kept["changed_by"]) == (ORG, AGENT, marks["clearer"])
        assert _where(db_target, current.phi, marks) == {
            "origin": {"audit_events.payload"},
            "setter": {"audit_events.payload"},
            "clearer": {row + "changed_by", "audit_events.payload"},
            "org": {row + "org", row + "agent_id", "audit_events.payload"},
            "agent": {row + "agent_id", "audit_events.payload"},
        }
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        connections = ConnectionStore(store)
        connections.set(
            ORG,
            AGENT,
            endpoint=f"{origin}/{marks['path']}",
            token=marks["token"],
            by=marks["setter"],
            allow_origin=True,
        )
        (held,) = _rows(store, "SELECT token_set_at, allowed_at FROM agent_connections")
        assert held["token_set_at"] and held["allowed_at"]
        found = _where(db_target, store.phi, marks)
        assert found["path"] == {row + "endpoint"} and found["token"] == {row + "token"}
        assert found["origin"] == {
            row + "endpoint",
            row + "allowed_origin",
            "audit_events.payload",
        }
        assert found["setter"] == {
            row + "token_set_by",
            row + "allowed_by",
            row + "changed_by",
            "audit_events.payload",
        }
        connections.clear(ORG, AGENT, by=marks["clearer"])
        cleared(store)
    with encrypted_store(db_target) as reopened:
        cleared(reopened)


def test_retained_cleared_connection(db_target: str) -> None:
    """The row of a cleared connection still names its organization, its agent and who cleared
    it, a purge later."""
    marks = {"org": ORG, "agent": AGENT, "clearer": "synthetic-clearer-vetch"}
    row = "agent_connections."
    with encrypted_store(db_target) as store:
        connections = ConnectionStore(store)
        connections.set(ORG, AGENT, endpoint="https://1.1.1.1/decide", by="synthetic-setter-yew")
        connections.clear(ORG, AGENT, by=marks["clearer"])
        assert store.purge(0, source="command")["inputs"] == 0
    with encrypted_store(db_target) as reopened:
        assert _where(db_target, reopened.phi, marks) == {
            "org": {row + "org", row + "agent_id", "audit_events.payload"},
            "agent": {row + "agent_id", "audit_events.payload"},
            "clearer": {row + "changed_by", "audit_events.payload"},
        }
        assert reopened.verify(notes=True)["ok"]


def test_covered_retry_keys(db_target: str) -> None:
    """The retention job deletes a key and its parts past their day, and no other."""
    scope = KeyScope("synthetic-clinic-birch", "synthetic-caller-alder")
    other = KeyScope("synthetic-clinic-cedar", "synthetic-caller-hawthorn")
    marks = {
        "org": scope.org,
        "principal": scope.principal,
        "route": "POST /synthetic/route-osier",
        "id": "synthetic-id-willow",
        "part": "synthetic-part-hazel",
        "kind": "synthetic-kind-elm",
        "live": "synthetic-live-larch",
    }
    key, part = "idempotency_keys.", "idempotency_parts."
    live = {"live": {key + "ids", part + "id"}}

    def reserve(store: AuditStore, who: KeyScope, name: str, ttl_s: float, **given: Any) -> None:
        row, ours = store.idempotency.reserve(
            who, key_hash(b"", who.org, who.principal, name), fingerprint="f" * 64, lease_s=60.0,
            ttl_s=ttl_s, **given,
        )  # fmt: skip
        assert ours and row.parts == 2

    with encrypted_store(db_target) as store:
        reserve(store, other, "live", 3600.0, route="POST /live", result_kind="decisions",
                ids=(marks["live"],), part_ids=(marks["live"], "live-2"))  # fmt: skip
        reserve(store, scope, "old", -1.0, route=marks["route"], result_kind=marks["kind"],
                ids=(marks["id"],), part_ids=(marks["part"], "old-2"))  # fmt: skip
        assert _where(db_target, store.phi, marks) == {
            "org": {key + "org", part + "org"},
            "principal": {key + "principal", part + "principal"},
            "route": {key + "route"},
            "id": {key + "ids"},
            "part": {part + "id"},
            "kind": {key + "result_kind"},
            **live,
        }
        assert store.purge_keys() == 1 and store.purge_keys() == 0
    with encrypted_store(db_target) as reopened:
        assert _where(db_target, reopened.phi, marks) == live
        for table, left in (("idempotency_keys", 1), ("idempotency_parts", 2)):
            assert _rows(reopened, f"SELECT org FROM {table}") == [{"org": other.org}] * left
        assert reopened.verify(notes=True)["ok"]


def test_covered_monitor_days(db_target: str) -> None:
    """Listing a day drops the days more than a week before it, with who claimed each."""
    marks = {"org": "synthetic-clinic-linden", "run": "synthetic-run-poplar"}
    both = {"org": {"monitor_days.org"}, "run": {"monitor_days.claimed_by"}}
    with encrypted_store(db_target) as store:
        store.list_monitoring("2026-07-01", [marks["org"]])
        assert store.claim_monitoring("2026-07-01", marks["org"], marks["run"], stale_before="")
        store.finish_monitoring("2026-07-01", marks["org"], marks["run"])
        store.list_monitoring("2026-07-08", ["synthetic-clinic-other"])
        assert _where(db_target, store.phi, marks) == both  # a week old to the day: kept
        store.list_monitoring("2026-07-09", ["synthetic-clinic-other"])
        assert _where(db_target, store.phi, marks) == {}
    with encrypted_store(db_target) as reopened:
        assert _rows(reopened, "SELECT day, org, claimed_by FROM monitor_days ORDER BY day") == [
            {"day": day, "org": "synthetic-clinic-other", "claimed_by": None}
            for day in ("2026-07-08", "2026-07-09")
        ]
        assert _where(db_target, reopened.phi, marks) == {}
        assert reopened.verify(notes=True)["ok"]


def _dataset(agents: AgentStore, version: str) -> str:
    raw = jsonl(
        [
            {
                "input": message("synthetic refill"),
                "labels": {"destination": "nurse"},
                "attributes": {"channel": GROUP + TAIL},
            },
            {"input": message("synthetic sibling"), "attributes": {"channel": "portal"}},
        ]
    )
    return str(agents.add_dataset(ORG, raw, by=AUTHOR, name=NAME, digest=version)["id"])


def _finished(agents: AgentStore, version: str, dataset: str, by: str) -> dict[str, Any]:
    jobs = _jobs(agents)
    state = jobs.create(ORG, by=by, digest=version, dataset={"id": dataset})
    while state["state"] != "done":
        assert state["state"] in ("queued", "running"), state
        state = jobs.advance(ORG, state["id"], reader="reader")
    return state


@pytest.mark.parametrize("ended", ["done", "failed", "idle"])
def test_covered_job_lines(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    """Between two slices a job's row holds its cases' ledger lines, a subgroup in clear among
    them. Writing the report empties them, and so does failing, and so does retention's idle
    job sweep once the job is more than thirty days old. The report keeps its own copy."""
    marks = {"group": GROUP}
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", -1.0)  # one case a slice
    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        version = agents.admit(
            ORG, files_of(renamed(tmp_path, AGENT)), by=AUTHOR, source="upload"
        ).digest
        dataset = _dataset(agents, version)
        jobs = _jobs(agents)
        job = jobs.create(ORG, by=AUTHOR, digest=version, dataset={"id": dataset})
        state = jobs.advance(ORG, job["id"], reader="reader")
        assert (state["state"], state["done"]) == ("running", 1)
        assert _where(db_target, store.phi, marks) == {
            "group": {"store_datasets.data", "store_jobs.lines"}
        }
        if ended == "failed":
            agents.withdraw(ORG, version, by=AUTHOR)
        if ended == "idle":
            later = clock.utc_now() + timedelta(days=30, seconds=1)
            with clock.override(utc=lambda: later, monotonic=time.monotonic):
                assert agents.end_idle_jobs() == 1
        while state["state"] == "running":
            state = jobs.advance(ORG, job["id"], reader="reader")
        assert state["state"] == ("failed" if ended == "idle" else ended)
    with encrypted_store(db_target) as reopened:
        assert _rows(reopened, "SELECT lines, claim, claimed_until FROM store_jobs") == [
            {"lines": "[]", "claim": None, "claimed_until": None}
        ]
        reported = {"eval_reports.ledger", "eval_reports.report"} if ended == "done" else set()
        assert _where(db_target, reopened.phi, marks) == {
            "group": {"store_datasets.data", *reported}
        }
        assert reopened.verify(notes=True)["ok"]


def test_retained_client(db_target: str) -> None:
    """A revoked client is refused. Its name, keys, scope and who made and ended it stay."""
    marks = {
        "name": "synthetic-client-privet",
        "key": "synthetic-kid-sumac",
        "maker": "synthetic-maker-tansy",
        "ender": "synthetic-ender-woad",
        "org": ORG,
        "scope": "system/Task.rs",
    }
    row = "oauth_clients."

    def revoked(current: AuditStore) -> None:
        (kept,) = _rows(current, "SELECT client_id, revoked_at FROM oauth_clients")
        assert kept["client_id"] == client and kept["revoked_at"]
        assert current.access_token(secret) is None and not _rows(
            current, "SELECT * FROM oauth_tokens"
        )
        assert _where(db_target, current.phi, marks) == {
            "name": {row + "name", "audit_events.payload"},
            "key": {row + "jwks", "audit_events.payload"},
            "maker": {row + "created_by", "audit_events.payload"},
            "ender": {row + "revoked_by", "audit_events.payload"},
            "org": {row + "org", "audit_events.payload"},
            "scope": {row + "scopes", "audit_events.payload"},
        }
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        jwk = {"kty": "EC", "crv": "P-384", "kid": marks["key"], "x": "eA", "y": "eQ"}
        client = store.register_client(
            name=marks["name"], role="service", org=ORG, created_by=marks["maker"],
            scopes=marks["scope"], jwks=[jwk],
        )["client_id"]  # fmt: skip
        secret, _ = store.issue_token(client, marks["scope"], 600)
        assert store.revoke_client(client, ORG, revoked_by=marks["ender"])
        assert store.purge(0, source="command")["inputs"] == 0
        revoked(store)
    with encrypted_store(db_target) as reopened:
        revoked(reopened)


def test_retained_person(db_target: str) -> None:
    """A person keeps a name, an issuer and a subject on a row of their own after the only
    membership they had is removed. The organization, the membership and the request to join
    each keep who acted."""
    marks = {
        "name": "Synthetic Person Quince",
        "issuer": "https://synthetic-issuer-medlar.invalid",
        "subject": "synthetic-subject-damson",
        "display": "Synthetic Clinic Sorb",
        "maker": "synthetic-maker-bullace",
        "handler": "synthetic-handler-sloe",
        "org": ORG,
    }

    def removed(current: AuditStore) -> None:
        assert current.member_of(user) == [] and current.open_access_requests(ORG) == []
        assert _where(db_target, current.phi, {**marks, "user": user}) == {
            "name": {"users.name"},
            "issuer": {"users.issuer"},
            "subject": {"users.subject"},
            "display": {"organizations.name"},
            "maker": {"organizations.created_by", "audit_events.payload"},
            "handler": {
                "access_requests.handled_by",
                "memberships.created_by",
                "memberships.removed_by",
                "audit_events.payload",
            },
            "org": {
                "organizations.id",
                "access_requests.org",
                "memberships.org",
                "audit_events.decision_id",
                "audit_events.payload",
            },
            "user": {
                "users.id",
                "access_requests.user_id",
                "memberships.user_id",
                "audit_events.decision_id",
                "audit_events.payload",
            },
        }
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        store.create_organization(org=ORG, name=marks["display"], created_by=marks["maker"])
        user = str(
            store.record_user(
                issuer=marks["issuer"], subject=marks["subject"], email=None, name=marks["name"]
            )["id"]
        )
        asked = store.request_access(user_id=user, org=ORG)
        handled = store.handle_access_request(
            asked["id"], org=ORG, outcome="granted", handled_by=marks["handler"]
        )
        assert handled is not None
        (membership,) = store.members(ORG)
        assert store.remove_membership(membership["id"], org=ORG, removed_by=marks["handler"])
        assert store.purge(0, source="command")["inputs"] == 0
        removed(store)
    with encrypted_store(db_target) as reopened:
        removed(reopened)


def test_retained_replaced_key(
    db_target: str,
    moment: Callable[[timedelta], None],  # noqa: F811
) -> None:
    """A rotated key past its overlap names its successor, its maker and its organization."""
    marks = {"maker": "synthetic-maker-catkin", "org": ORG, "preset": "synthetic-preset"}

    def replaced(current: AuditStore) -> None:
        assert current.api_key(first["key"]) is None
        rows = _rows(current, "SELECT id, replaced_by, preset FROM api_keys ORDER BY created_at")
        assert rows[0] == {"id": first["id"], "replaced_by": second, "preset": marks["preset"]}
        assert _where(db_target, current.phi, {**marks, "next": second}) == {
            "maker": {"api_keys.created_by", "audit_events.payload"},
            "org": {"api_keys.org", "audit_events.payload"},
            "preset": {"api_keys.preset", "audit_events.payload"},
            "next": {
                "api_keys.id",
                "api_keys.replaced_by",
                "audit_events.decision_id",
                "audit_events.payload",
            },
        }
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        first = store.create_api_key(
            name="synthetic key", role="service", org=ORG, created_by=marks["maker"],
            preset=marks["preset"],
        )  # fmt: skip
        moment(timedelta(seconds=1))
        made = store.rotate_api_key(first["id"], ORG, rotated_by=marks["maker"], overlap_hours=1)
        second = str(made["id"])
        moment(timedelta(days=1))
        replaced(store)
    with encrypted_store(db_target) as reopened:
        replaced(reopened)


def test_retained_promotion(tmp_path: Path, db_target: str) -> None:
    """Retiring a promotion ends its service. Its reference, its note, the authors and the
    approver stay, as do the version, the dataset, the job and the signing key behind it."""
    marks = {
        "reference": "synthetic minutes mulberry",
        "note": "synthetic approval note tamarisk",
        "author": "synthetic-author-barberry",
        "approver": "synthetic-approver-spindle",
        "retirer": "synthetic-retirer-dogwood",
        "keeper": "synthetic-keeper-laurel",
        "org": ORG,
        "agent": AGENT,
    }
    row = "store_promotions."

    def retired(current: AuditStore) -> None:
        agents = AgentStore(current, scratch=tmp_path / "read")
        assert agents.promoted(ORG) == {}
        after = agents.version(ORG, version)
        assert (after["state"], after["version"]) == ("retired", shown)
        with pytest.raises(StoreError):
            agents.retire(ORG, made["id"], by="anyone")
        (job,) = _rows(current, "SELECT org, config, latencies, created_by FROM store_jobs")
        assert (
            lifetime.parse(job["config"]) == {"variants": {}}
            and len(lifetime.parse(job["latencies"])) == 1
        )
        (kept,) = _rows(current, "SELECT authors, reports, version, digest FROM store_promotions")
        assert lifetime.parse(kept["authors"]) == [marks["author"]]
        assert lifetime.parse(kept["reports"]) == [report]
        assert (kept["version"], kept["digest"]) == (shown, version)
        assert _rows(current, "SELECT digest FROM store_datasets") == [{"digest": version}]
        assert _rows(current, "SELECT created_at FROM eval_reports") == [{"created_at": reported}]
        assert {r["org"] for r in _rows(current, "SELECT org FROM store_usage")} == {ORG}
        (key,) = _rows(current, "SELECT key_id, public_pem, revoked_at FROM store_keys")
        assert key["public_pem"] == pem and key["key_id"] == key_id and key["revoked_at"]
        found = _where(db_target, current.phi, {**marks, "report": report, "pem": pem})
        assert found["reference"] == {row + "reference"}
        assert found["note"] == {row + "note"}
        assert found["author"] == {
            row + "authors",
            "store_versions.created_by",
            "store_datasets.created_by",
            "store_jobs.created_by",
            "audit_events.payload",
        }
        assert found["approver"] == {row + "approver", "audit_events.payload"}
        assert found["retirer"] == {row + "retired_by", "audit_events.payload"}
        assert found["keeper"] == {"store_keys.added_by", "audit_events.payload"}
        assert found["report"] >= {row + "reports", "eval_reports.id", "store_jobs.report_id"}
        assert found["pem"] == {"store_keys.public_pem"}
        assert found["org"] >= {
            row + "org",
            "store_versions.org",
            "store_datasets.org",
            "store_jobs.org",
            "store_keys.org",
            "eval_reports.org",
        }
        assert found["agent"] >= {
            row + "agent_id",
            "store_versions.agent_id",
            "store_datasets.agent_id",
            "eval_reports.agent_id",
        }
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        key = Ed25519PrivateKey.generate().public_key()
        pem = archive.public_pem(key).decode()
        key_id = agents.add_key(ORG, pem, by=marks["keeper"])["key_id"]
        agents.revoke_key(ORG, key_id, by=marks["keeper"])
        admitted = agents.admit(
            ORG, files_of(renamed(tmp_path, AGENT)), by=marks["author"], source="upload"
        )
        version = admitted.digest
        shown = str(agents.version(ORG, version)["version"])
        made_data = agents.add_dataset(
            ORG,
            jsonl([{"input": message("synthetic refill"), "labels": {"destination": "nurse"}}]),
            by=marks["author"],
            name=NAME,
            digest=version,
        )
        report = str(_finished(agents, version, made_data["id"], marks["author"])["report_id"])
        (saved,) = _rows(store, "SELECT created_at FROM eval_reports")
        reported = saved["created_at"]
        made = agents.promote(
            ORG, version, approver=marks["approver"], reports=[report],
            reference=marks["reference"], note=marks["note"],
        )  # fmt: skip
        assert set(agents.promoted(ORG)) == {AGENT}
        agents.retire(ORG, made["id"], by=marks["retirer"])
        assert store.purge(0, source="command")["inputs"] == 0
        retired(store)
    with encrypted_store(db_target) as reopened:
        retired(reopened)


def test_retained_governance_names(db_target: str) -> None:
    """Lifting a hold and revoking both approvals leaves who acted, for whom and on what."""
    marks = {
        "agent": "synthetic/agent-acacia",
        "digest": "sha256:" + "b" * 64,
        "holder": "synthetic-holder-cowslip",
        "lifter": "synthetic-lifter-dock",
        "approver": "synthetic-approver-furze",
        "revoker": "synthetic-revoker-gentian",
        "org": ORG,
    }
    hold, risk, local = "automation_holds.", "governance_approvals.", "registry_approvals."

    def ended(current: AuditStore) -> None:
        assert current.holds(ORG) == []
        assert current.active_approval(marks["agent"], marks["digest"]) is None
        assert current.registry_approval(marks["agent"], marks["digest"]) is None
        (kept,) = _rows(current, "SELECT expires_at, revoked_at FROM governance_approvals")
        assert kept["expires_at"] == until and kept["revoked_at"]
        assert _rows(current, "SELECT id FROM automation_holds") == [{"id": held["id"]}]
        chain = {"audit_events.payload"}
        assert _where(db_target, current.phi, marks) == {
            "agent": {hold + "agent_id", risk + "agent_id", local + "agent_id", *chain},
            "digest": {
                hold + "agent_digest",
                risk + "agent_digest",
                local + "agent_digest",
                *chain,
            },
            "holder": {hold + "set_by", *chain},
            "lifter": {hold + "lifted_by", *chain},
            "approver": {risk + "approver", local + "approver", *chain},
            "revoker": {risk + "revoked_by", local + "revoked_by", *chain},
            "org": {hold + "org", risk + "org", local + "org", *chain},
        }
        assert current.verify(notes=True)["ok"]

    until = "2999-01-01T00:00:00+00:00"
    what = {"agent_id": marks["agent"], "agent_digest": marks["digest"]}
    with encrypted_store(db_target) as store, tenancy.acting_for(ORG):
        held = store.hold_automation(org=ORG, reason="stop", set_by=marks["holder"], **what)
        approved = store.approve_automation(
            risk_level=2, approver=marks["approver"], reference="r", expires_at=until, **what
        )
        kept = store.approve_registry_agent(
            registry="https://synthetic.invalid",
            approver=marks["approver"],
            reference="r",
            **what,
        )
        assert store.lift_hold(held["id"], lifted_by=marks["lifter"], org=ORG)
        assert store.revoke_approval(approved["id"], revoked_by=marks["revoker"])
        assert store.revoke_registry_approval(kept["id"], revoked_by=marks["revoker"])
        ended(store)
    with encrypted_store(db_target) as reopened, tenancy.acting_for(ORG):
        ended(reopened)


def test_retained_deployment(db_target: str) -> None:
    """A deployment a later one replaced keeps its environment, release, agent and providers."""
    marks = {
        "environment": "synthetic-site-heather",
        "release": "synthetic-release-iris",
        "agent": "synthetic/agent-jasmine",
        "version": "9.8.7-synthetic",
        "digest": "sha256:" + "c" * 64,
        "provider": "synthetic-variant-lovage",
        "statement": "synthetic-statement-mallow",
    }
    expected = {
        "environment": {
            "deployments.environment",
            "capability_versions.environment",
            "audit_events.payload",
        },
        "release": {"deployments.release", "audit_events.payload"},
        "agent": {"deployments.agent_id", "audit_events.payload"},
        "version": {"deployments.agent_version", "audit_events.payload"},
        "digest": {"deployments.agent_digest", "audit_events.payload"},
        "provider": {"deployments.providers", "audit_events.payload"},
        "statement": {"capability_versions.version"},
    }
    with encrypted_store(db_target) as store:
        for release, variant in ((marks["release"], marks["provider"]), ("next", "rules")):
            assert store.record_deployment(
                environment=marks["environment"], release=release, agent_id=marks["agent"],
                agent_version=marks["version"], agent_digest=marks["digest"],
                providers={"reader": variant},
            )  # fmt: skip
        for statement in (marks["statement"], "next"):
            store.capability_since(marks["environment"], statement)
        assert store.purge(0, source="schedule")["inputs"] == 0
    with encrypted_store(db_target) as reopened:
        (latest,) = reopened.deployments(marks["agent"], 1)
        assert latest["release"] == "next"
        assert _where(db_target, reopened.phi, marks) == expected
        assert reopened.verify(notes=True)["ok"]


def test_retained_decision_names(
    db_target: str,
    triage_agent: Agent,
    moment: Callable[[timedelta], None],  # noqa: F811
) -> None:
    """Erasing a decision's input leaves whose it was, what was recommended, what happened and
    which decisions it followed."""
    marks = {"org": ORG, "agent": triage_agent.id, "eraser": "synthetic-eraser-myrtle"}

    def erased(current: AuditStore) -> None:
        rows = _rows(
            current,
            "SELECT id, org, agent_id, agent_version, recommendation, observed_label, "
            "workflow_run_id, after_ids FROM decisions ORDER BY created_at",
        )
        assert [row["id"] for row in rows] == [first.id, second.id]
        assert {(r["org"], r["agent_id"], r["agent_version"]) for r in rows} == {
            (ORG, triage_agent.id, triage_agent.version)
        }
        assert [r["recommendation"] for r in rows] == [first.recommendation, second.recommendation]
        assert rows[0]["observed_label"] is None and rows[1]["observed_label"] == "nurse"
        assert [r["workflow_run_id"] for r in rows] == [None, first.id]
        assert lifetime.parse(rows[1]["after_ids"]) == [first.id]
        notes = _rows(current, "SELECT org, sealed, erased_by FROM notes")
        assert notes == [{"org": ORG, "sealed": None, "erased_by": marks["eraser"]}]
        found = _where(db_target, current.phi, {**marks, "text": text})
        assert "text" not in found
        assert found["eraser"] == {"notes.erased_by", "audit_events.payload"}
        assert {"decisions.org", "notes.org"} <= found["org"]
        assert {"decisions.agent_id", "feedback.agent_id"} <= found["agent"]
        assert current.verify(notes=True)["ok"]

    text = "synthetic words nettle"
    with encrypted_store(db_target) as store, tenancy.acting_for(ORG):
        decide = Decision(triage_agent, store=store)
        first = decide(message(text))
        moment(timedelta(seconds=1))
        second = decide.decide(message(text), after=[first.id])
        store.resolve_review(second.id, final_label="nurse", reviewer="reviewer")
        store.record_outcome(second.id, final_label="nurse", source="synthetic", recorded_by="x")
        store.record_feedback(second.id, rating="down", note=text, reporter="reporter")
        for each in (first, second):
            store.erase_input(each.id, erased_by=marks["eraser"], reason="request")
        erased(store)
    with encrypted_store(db_target) as reopened, tenancy.acting_for(ORG):
        erased(reopened)


def test_retained_round_names(db_target: str) -> None:
    """Closing a round erases its texts. Its organization, agent, rubric and maker stay."""

    def closed(current: AuditStore) -> None:
        (row,) = _rows(current, "SELECT org, agent_id, rubric, created_by FROM written_rounds")
        assert row["rubric"] == RUBRIC and row["created_by"] == "operator" and row["agent_id"]
        for table in ("written_items", "written_assignments"):
            assert {r["org"] for r in _rows(current, f"SELECT org FROM {table}")} == {row["org"]}
        assert _rows(current, "SELECT body FROM written_items") == [{"body": None}]
        found = _where(db_target, current.phi, {"org": row["org"], "rubric": RUBRIC})
        assert {f"written_{t}.org" for t in ("rounds", "items", "assignments")} <= found["org"]
        assert "written_rounds.rubric" in found["rubric"]
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        round_id, _, _ = _assign(store)
        WrittenStore(store).close(round_id, by="operator")
        closed(store)
    with encrypted_store(db_target) as reopened:
        closed(reopened)


def test_retained_version_checks(tmp_path: Path, db_target: str) -> None:
    """A withdrawn version loses its private files after 30 days. The labels its own datasets
    used and the agent it was copied from stay on its row."""
    original = {
        "id": "synthetic/original-sedge",
        "version": "3.2.1",
        "digest": "sha256:" + "5" * 64,
    }
    marks = {"source": original["id"], "author": AUTHOR, "label": "pharmacy"}

    def purged(current: AuditStore) -> None:
        (row,) = _rows(current, "SELECT copied_from, checks, validation FROM store_versions")
        assert lifetime.parse(row["copied_from"]) == original
        listed = lifetime.parse(row["checks"])["datasets"]
        assert any(marks["label"] in each["labels"]["destination"]["labels"] for each in listed)
        found = _where(db_target, current.phi, marks)
        assert found["source"] >= {"store_versions.copied_from"}
        assert found["label"] == {"store_versions.checks"}
        assert found["author"] >= {"store_versions.created_by"}
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        files = files_of(renamed(tmp_path, AGENT))
        version = agents.admit(ORG, files, by=AUTHOR, source="copy", copied_from=original).digest
        assert "store_files.data" in _where(db_target, store.phi, marks)["label"]
        withdrawn = agents.withdraw(ORG, version, by=AUTHOR)
        later = datetime.fromisoformat(withdrawn["state_at"]) + timedelta(days=31)
        assert agents.purge(now=later) and not _rows(store, "SELECT sha256 FROM store_files")
        purged(store)
    with encrypted_store(db_target) as reopened:
        purged(reopened)


def test_retained_usage(db_target: str, moment: Callable[[timedelta], None]) -> None:  # noqa: F811
    """A day's counts outlive every purge, under the caller's, the organization's and the
    provider's names."""
    marks = {
        "principal": "synthetic-principal-teasel",
        "provider": "synthetic-provider-thrift",
        "metric": "synthetic-metric-valerian",
        "org": ORG,
    }
    with encrypted_store(db_target) as store, tenancy.acting_for(ORG):
        assert store.consume_principal(marks["principal"], daily_limit=5) == 1
        quota = (ORG, marks["metric"], 5)
        assert store.consume_call(marks["provider"], budget=True, daily_limit=5, quota=quota) == 1
        store.add_usage("decision", {marks["provider"]: Metered(calls=1)})
        moment(timedelta(days=400))
        assert store.purge(0, source="schedule")["inputs"] == 0
        assert store.purge_access() == 0 and store.purge_keys() == 0
    with encrypted_store(db_target) as reopened:
        assert _where(db_target, reopened.phi, marks) == {
            "principal": {"principal_usage.principal"},
            "provider": {"provider_usage.provider", "usage_ledger.provider_type"},
            "metric": {"org_usage.metric"},
            "org": {"org_usage.org", "usage_ledger.org"},
        }
        assert reopened.verify(notes=True)["ok"]


def test_retained_pins(db_target: str) -> None:
    """A registry's trusted keys stay with who pinned them. A changed pin replaces the one
    before it."""
    marks = {
        "registry": "https://synthetic-registry-woodruff.invalid",
        "namespace": "synthetic-publisher-yarrow",
        "first": "ed25519:" + "a" * 32,
        "second": "ed25519:" + "b" * 32,
        "actor": "synthetic-pinner-zinnia",
        "later": "synthetic-pinner-aster",
        "org": ORG,
    }
    with encrypted_store(db_target) as store:
        for key, actor in ((marks["first"], marks["actor"]), (marks["second"], marks["later"])):
            pins = OrgPins(store, ORG, actor)
            pins.write({marks["registry"]: {marks["namespace"]: [key]}})
        assert store.purge(0, source="command")["inputs"] == 0
    with encrypted_store(db_target) as reopened:
        assert _where(db_target, reopened.phi, marks) == {
            "registry": {"store_pins.registry"},
            "namespace": {"store_pins.name"},
            "second": {"store_pins.value"},
            "later": {"store_pins.pinned_by"},
            "org": {"store_pins.org"},
        }
        assert reopened.verify(notes=True)["ok"]


def test_retained_log_stream(db_target: str, triage_agent: Agent) -> None:
    """A leaf of the signed log names the organization whose decision it holds. Erasing the
    decision's input leaves the leaf."""
    with encrypted_store(db_target) as store, tenancy.acting_for(ORG):
        case = Decision(triage_agent, store=store)(message("synthetic words oxlip"))
        assert Integrator(store, bytes(range(32))).turn().leaves
        store.erase_input(case.id, erased_by="operator", reason="request")
    with encrypted_store(db_target) as reopened:
        found = _where(db_target, reopened.phi, {"org": ORG, "text": "synthetic words oxlip"})
        assert "log_leaves.org" in found["org"] and "text" not in found
        assert reopened.verify(notes=True)["ok"]


def test_retained_job_error(tmp_path: Path, db_target: str) -> None:
    """A job whose version was withdrawn before its first slice ends with the reason why."""
    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        files = files_of(renamed(tmp_path, AGENT))
        version = agents.admit(ORG, files, by=AUTHOR, source="upload").digest
        dataset = _dataset(agents, version)
        job = _jobs(agents).create(ORG, by=AUTHOR, digest=version, dataset={"id": dataset})
        agents.withdraw(ORG, version, by=AUTHOR)
        assert _jobs(agents).advance(ORG, job["id"], reader="reader")["state"] == "failed"
        assert store.purge(0, source="command")["inputs"] == 0
    with encrypted_store(db_target) as reopened:
        (row,) = _rows(reopened, "SELECT state, error FROM store_jobs")
        assert row == {"state": "failed", "error": f"version {version} is withdrawn"}
        assert "store_jobs.error" in _where(db_target, reopened.phi, {"at": version})["at"]
        assert reopened.verify(notes=True)["ok"]


def test_covered_run_detail(db_target: str) -> None:
    """A maintenance job's next run replaces the detail the last one left."""
    mark = {"detail": "synthetic_detail_henbane"}
    with encrypted_store(db_target) as store:
        store.record_run("retention", "failed", mark["detail"])
        assert _where(db_target, store.phi, mark) == {"detail": {"system_runs.detail"}}
        store.record_run("retention", "ok")
    with encrypted_store(db_target) as reopened:
        assert reopened.runs()["retention"]["detail"] is None
        assert _where(db_target, reopened.phi, mark) == {}
        assert reopened.verify(notes=True)["ok"]
