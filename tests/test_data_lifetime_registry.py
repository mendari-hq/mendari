# SPDX-License-Identifier: Apache-2.0
"""What ending a publisher's, a site's or a version's use leaves on the registry's own rows."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mendari.core.idempotency import KeyScope, key_hash
from mendari.core.phi import PhiPolicy
from mendari.evals.share import counted_report
from mendari.hub import archive, regression, yank
from mendari.hub.registry import RegistryStore
from tests.conftest import Registry, share_signed, shared_benchmark, site_ticket, verified_site
from tests.support import data_lifetime as lifetime
from tests.support.data_lifetime_scan import inspect_store
from tests.test_publisher_evaluations import demo, run, send, signed
from tests.test_registry_sites import _key
from tests.test_site_tickets import LONG_AGO, _nonces, _plant_nonces

EVENTS = "hub_events.payload"


def _where(target: str, marks: dict[str, str]) -> dict[str, set[str]]:
    """The fields that hold each marker, each field once."""
    found = inspect_store(target, PhiPolicy(), marks)
    return {name: set(fields) for name, fields in found.items()}


def _rows(store: RegistryStore, sql: str) -> list[dict[str, Any]]:
    with store._db.snapshot() as db:
        return db.all(sql)


def test_covered_registry_retry_keys(db_target: str) -> None:
    """The registry's retention deletes a key and its parts past their day, and no other."""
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
    key, part = "hub_idempotency.", "hub_idempotency_parts."
    live = {"live": {key + "ids", part + "id"}}

    def reserve(store: RegistryStore, who: KeyScope, name: str, ttl_s: float, **given: Any) -> None:
        row, ours = store.idempotency.reserve(
            who, key_hash(b"", who.org, who.principal, name), fingerprint="f" * 64, lease_s=60.0,
            ttl_s=ttl_s, **given,
        )  # fmt: skip
        assert ours and row.parts == 2

    with RegistryStore(db_target) as store:
        reserve(store, other, "live", 3600.0, route="POST /live", result_kind="decisions",
                ids=(marks["live"],), part_ids=(marks["live"], "live-2"))  # fmt: skip
        reserve(store, scope, "old", -1.0, route=marks["route"], result_kind=marks["kind"],
                ids=(marks["id"],), part_ids=(marks["part"], "old-2"))  # fmt: skip
        assert _where(db_target, marks) == {
            "org": {key + "org", part + "org"},
            "principal": {key + "principal", part + "principal"},
            "route": {key + "route"},
            "id": {key + "ids"},
            "part": {part + "id"},
            "kind": {key + "result_kind"},
            **live,
        }
        assert store.purge_keys(timeout_s=5.0) == 1 and store.purge_keys(timeout_s=5.0) == 0
    with RegistryStore(db_target) as reopened:
        assert _where(db_target, marks) == live
        for table, left in (("hub_idempotency", 1), ("hub_idempotency_parts", 2)):
            assert _rows(reopened, f"SELECT org FROM {table}") == [{"org": other.org}] * left
        assert reopened.verify()["ok"]


def test_covered_site_nonces(registry: Registry, db_target: str, tmp_path: Path) -> None:
    """A signed record's one-time value is forgotten, with the site it names, once the record's
    time alone would refuse it."""
    marks = {"old": "synthetic-site-comfrey", "nonce": "0123456789abcdef" * 2}
    _plant_nonces(registry, [(marks["old"], marks["nonce"], LONG_AGO)])
    assert _where(db_target, marks) == {
        "old": {"hub_site_nonces.site"},
        "nonce": {"hub_site_nonces.nonce"},
    }
    assert registry.publish().status_code == 201
    site = verified_site(registry, tmp_path)
    site_ticket(registry, site, shared_benchmark())  # the record whose keeping forgets the rest
    (kept,) = _rows(registry.operator, "SELECT site FROM hub_site_nonces")
    assert kept == {"site": site.id} and len(_nonces(registry)) == 1
    with RegistryStore(db_target) as reopened:
        assert _where(db_target, marks) == {}
        assert reopened.verify()["ok"]


def test_retained_publisher(db_target: str) -> None:
    """A revoked token and a revoked key are refused. The rows name who held, made and ended
    them, and why."""
    marks = {
        "namespace": "synthetic-publisher-tormentil",
        "org": "synthetic-clinic-sanicle",
        "claimer": "synthetic-claimer-betony",
        "decider": "synthetic-decider-bugle",
        "owner": "synthetic-owner-campion",
        "label": "synthetic token label orpine",
        "revoker": "synthetic-revoker-ragwort",
        "why": "synthetic key reason speedwell",
    }
    _, public = archive.generate_key()
    pem = public.decode()

    def revoked(current: RegistryStore) -> None:
        (token,) = _rows(current, "SELECT revoked_at FROM hub_publisher_tokens")
        assert token["revoked_at"] and current.revoked_keys(marks["namespace"]) == {key_id}
        found = _where(db_target, {**marks, "pem": pem, "secret": secret})
        assert "secret" not in found
        assert found == {
            "namespace": {
                "hub_namespaces.name",
                "hub_namespaces.display_name",
                "hub_claims.namespace",
                "hub_keys.namespace",
                "hub_key_revocations.namespace",
                "hub_publisher_tokens.namespace",
                "hub_events.subject",
                EVENTS,
            },
            "org": {"hub_claims.org", "hub_publisher_tokens.org", EVENTS},
            "claimer": {"hub_claims.claimed_by", EVENTS},
            "decider": {"hub_claims.decided_by", EVENTS},
            "owner": {"hub_publisher_tokens.owner", EVENTS},
            "label": {"hub_publisher_tokens.name"},
            "revoker": {
                "hub_publisher_tokens.revoked_by",
                "hub_key_revocations.revoked_by",
                EVENTS,
            },
            "why": {"hub_key_revocations.reason", EVENTS},
            "pem": {"hub_keys.public_pem"},
        }
        assert current.verify()["ok"]

    with RegistryStore(db_target) as store:
        store.claim(marks["namespace"], org=marks["org"], by=marks["claimer"])
        store.decide_claim(marks["namespace"], approve=False, by=marks["decider"], note="no")
        key_id = store.add_key(marks["namespace"], pem, by=marks["claimer"])
        minted = store.mint_token(
            marks["namespace"], org=marks["org"], owner=marks["owner"], name=marks["label"],
            days=1, by=marks["owner"],
        )  # fmt: skip
        secret = str(minted["token"])
        store.revoke_token(minted["id"], org=None, by=marks["revoker"])
        store.revoke_key(marks["namespace"], key_id, reason=marks["why"], by=marks["revoker"])
        revoked(store)
    with RegistryStore(db_target) as reopened:
        revoked(reopened)


def test_retained_site(db_target: str) -> None:
    """A closed site keeps its organization, its name, the reviewer's note and each actor, and
    its revoked key stays with who added and who revoked it."""
    marks = {
        "org": "synthetic-clinic-agrimony",
        "name": "Synthetic Hospital Bistort",
        "note": "synthetic verification note burnet",
        "maker": "synthetic-maker-calamint",
        "decider": "synthetic-decider-chervil",
        "keeper": "synthetic-keeper-cicely",
        "revoker": "synthetic-revoker-clary",
        "closer": "synthetic-closer-colt",
    }

    def closed(current: RegistryStore) -> None:
        (site,) = _rows(current, "SELECT id, status, closed_at FROM hub_sites")
        assert site["status"] == "closed" and site["closed_at"]
        (key,) = _rows(current, "SELECT site, revoked_at FROM hub_site_keys")
        assert key["site"] == site["id"] == site_id and key["revoked_at"]
        assert _where(db_target, {**marks, "pem": pem, "site": site_id}) == {
            "org": {"hub_sites.org", EVENTS},
            "name": {"hub_sites.name", EVENTS},
            "note": {"hub_sites.note", EVENTS},
            "maker": {"hub_sites.created_by", EVENTS},
            "decider": {"hub_sites.decided_by", EVENTS},
            "keeper": {"hub_site_keys.added_by", EVENTS},
            "revoker": {"hub_site_keys.revoked_by", EVENTS},
            "closer": {"hub_sites.closed_by", EVENTS},
            "pem": {"hub_site_keys.public_pem"},
            "site": {"hub_sites.id", "hub_site_keys.site", "hub_events.subject", EVENTS},
        }
        assert current.verify()["ok"]

    with RegistryStore(db_target) as store:
        site_id = str(
            store.register_site(org=marks["org"], name=marks["name"], by=marks["maker"])["id"]
        )
        pem, proof = _key(site_id)
        key = store.add_site_key(site_id, pem, proof, org=None, by=marks["keeper"])
        store.decide_site(
            site_id, verify=True, by=marks["decider"], note=marks["note"], by_org=None
        )
        store.revoke_site_key(
            key["key_id"], org=None, by=marks["revoker"], reason="rotated", compromised=False
        )
        store.close_site(site_id, org=None, by=marks["closer"], reason="done")
        closed(store)
    with RegistryStore(db_target) as reopened:
        closed(reopened)


def _withdraw(registry: Registry, version: tuple[str, str, str], reason: str, by: str) -> None:
    """Recall a version with a record its publisher signed, then delete it."""
    store = registry.operator
    found = store.version(*version)
    namespace, name, number = version
    key = registry.fixtures[1] if registry.fixtures else registry.key
    record = yank.sign(
        agent=f"{namespace}/{name}", version=number, digest=found["digest"],
        archive_sha256=found["archive_sha256"], reason=reason, severity="high",
        signer="publisher", key=key, key_id=found["key_id"],
    )  # fmt: skip
    store.recall(*version, dict(record), by=by)
    store.delete(*version, reason=reason, by=by)


def test_retained_recall(
    registry: Registry, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recalled and deleted version loses its archive. The signed recall, the reason for the
    deletion and the publisher's whole evaluation stay, under the version's name."""
    assert registry.publish(demo()).status_code == 201
    record = signed(registry.key)
    monkeypatch.setenv("MENDARI_REGISTRY_REGRESSION", "on")
    counts = counted_report(run("rules").ledger)  # the registry's own run, here in this process
    monkeypatch.setattr(
        regression, "rerun", lambda *given: {"status": "measured", "counts": counts}
    )
    assert send(registry, record).status_code == 201
    version = ("mendari", "portal-message-agent", demo().version)
    marks = {
        "reason": "synthetic withdrawal reason eyebright",
        "by": "synthetic-remover-figwort",
        "signature": str(record["signature"]),
    }
    registry.operator.review(*version, risk_level=1, reviewer="reviewer", note="synthetic")
    _withdraw(registry, version, marks["reason"], marks["by"])

    with RegistryStore(db_target) as reopened:
        assert not _rows(reopened, "SELECT * FROM hub_archives")
        named = "SELECT namespace, name, version FROM "
        for table in ("versions", "yanks", "deletions", "evaluations", "reviews"):
            (row,) = _rows(reopened, f"{named}hub_{table}")
            assert tuple(row.values()) == version, table
        (kept,) = _rows(reopened, "SELECT configuration, dataset, body FROM hub_evaluations")
        assert kept["dataset"] == "test"
        assert lifetime.parse(kept["configuration"]) == {"reader": "rules"}
        assert lifetime.parse(kept["body"]) == record
        assert _where(db_target, marks) == {
            "reason": {"hub_yanks.record", "hub_deletions.reason", EVENTS},
            "by": {"hub_deletions.deleted_by", EVENTS},
            "signature": {"hub_evaluations.body"},
        }
        assert reopened.verify()["ok"]


def test_retained_site_report(registry: Registry, db_target: str, tmp_path: Path) -> None:
    """Deleting a version and closing the site leave the site's signed report as sent, and the
    ticket's commitment and one-time value."""
    assert registry.publish().status_code == 201
    site = verified_site(registry, tmp_path)
    report = shared_benchmark()
    answer = share_signed(registry, site, report)
    assert answer.status_code == 201, answer.text
    namespace, _, name = report["agent"]["id"].partition("/")
    version = (namespace, name, report["agent"]["version"])
    _withdraw(registry, version, "synthetic reason", "operator")
    registry.operator.close_site(site.id, org=None, by="operator", reason="done")

    with RegistryStore(db_target) as reopened:
        (ended,) = _rows(reopened, "SELECT status FROM hub_sites")
        assert ended["status"] == "closed" and not _rows(reopened, "SELECT * FROM hub_archives")
        for table in ("yanks", "deletions"):
            (row,) = _rows(reopened, f"SELECT namespace, name, version FROM hub_{table}")
            assert tuple(row.values()) == version, table
        named = "SELECT site, namespace, name, version, configuration FROM "
        for table in ("hub_tickets", "hub_site_reports"):
            (row,) = _rows(reopened, named + table)
            assert tuple(row.values())[:4] == (site.id, *version), table
            assert lifetime.parse(row["configuration"]) == {
                slot: each["variant"] for slot, each in report["providers"].items()
            }
        (ticket,) = _rows(reopened, "SELECT commitment, nonce FROM hub_tickets")
        assert ticket["commitment"] == site.commitment(json.dumps(report["dataset"]).encode())
        spent = _rows(reopened, "SELECT nonce FROM hub_site_nonces")
        assert {"nonce": ticket["nonce"]} in spent and len(spent) == 2  # the report's is its own
        (kept,) = _rows(reopened, "SELECT body FROM hub_site_reports")
        body = lifetime.parse(kept["body"])
        assert report in (body, body.get("report"))
        assert reopened.verify()["ok"]
