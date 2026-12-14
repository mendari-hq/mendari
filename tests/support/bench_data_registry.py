# SPDX-License-Identifier: Apache-2.0
"""A registry of signed synthetic versions with listed, pending and refused publishers."""

from __future__ import annotations

import base64
import gzip
import hmac
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import Decision, load_agent
from mendari.evals.harness import evaluation, resolve_dataset
from mendari.evals.share import shareable
from mendari.hub import archive, evaluations, site_signing, sites
from mendari.hub.registry import RegistryStore
from tests.support.bench_data import JSON, ROOT, digest, elapsed, encoded
from tests.support.bench_data_fixture import Scenario, count, cut, groups, require

NAME = "routing"
VERSIONS = ("1.0.0", "1.1.0", "1.2.0", "1.3.0")


def _template(folder: Path) -> tuple[Path, JSON]:
    root = folder / "publisher"
    shutil.copytree(ROOT / "tests/fixtures/mini-agents/actions-mini", root)
    manifest = yaml.safe_load((root / "agent.yaml").read_bytes())
    manifest["evaluation"] = {"datasets": {"test": "test.jsonl"}, "benchmark_dataset": "test"}
    rows = [
        encoded(
            {
                "id": f"e7-{i}",
                "input": {"message": {"body": f"Synthetic refill {i}"}},
                "labels": {"request": "refill", "abusive": "no"},
            }
        )
        for i in range(120)
    ]
    (root / "test.jsonl").write_bytes(b"\n".join(rows) + b"\n")
    return root, manifest


def _review(store: RegistryStore, publisher: str, version: str, n: int) -> None:
    store.review(
        publisher,
        NAME,
        version,
        risk_level=n % 2,
        note=f"Synthetic assessment {n}",
        reviewer=f"reviewer-{n % 7}",
    )


def _publish(store: RegistryStore, scenario: Scenario, folder: Path, names: list[str]) -> JSON:
    root, template = _template(folder)
    compressed = expanded = 0
    shas: set[str] = set()
    report: JSON = {}
    for i, namespace in enumerate(names):
        store.claim(namespace, org=namespace, by="author")
        signer = scenario.signer(namespace)
        store.add_key(namespace, archive.public_pem(signer.public_key()).decode(), by="author")
        spare = scenario.signer(f"{namespace}/spare")
        key = store.add_key(
            namespace, archive.public_pem(spare.public_key()).decode(), by="author", most=3
        )
        store.revoke_key(namespace, key, reason="retired", by="author")
        for v, version in enumerate(VERSIONS):
            # All non-manifest members are identical across namespaces. A different owner,
            # version and signing key bind each archive.
            (root / "agent.yaml").write_bytes(
                encoded({**template, "id": f"{namespace}/{NAME}", "version": version})
            )
            agent = load_agent(root)
            data = archive.build(agent, signer)
            shas.add(digest(data))
            compressed += len(data)
            expanded += len(gzip.decompress(data))
            stored = store.publish(namespace, NAME, version, data, by="author")
            require(
                stored["digest"] == agent.digest and stored["archive_sha256"] == digest(data),
                "archive did not round trip",
            )
            _review(store, namespace, version, v)
            if v == 0 and i < len(names) // 2:
                store.decide_claim(namespace, approve=True, by="reviewer")
            if i == v == 0:
                # A configuration that may call a model, answered entirely by local fixtures.
                run = evaluation(Decision(agent, origin_cap=False), resolve_dataset(agent, "test"))
                report = shareable(run.ledger, remote_consent=True)
                for _ in range(2):
                    scenario.step(seconds=60)
                    signed = evaluations.build(agent, run, key=signer)
                    store.publish_evaluation(namespace, NAME, version, signed, by="author")
            scenario.step(seconds=1)
        if i >= 3 * len(names) // 4:
            store.decide_claim(namespace, approve=False, by="reviewer")
        store.recall_as_registry(
            namespace, NAME, VERSIONS[1], severity="low", reason="withdrawn", by="reviewer"
        )
        store.delete(namespace, NAME, VERSIONS[2], reason="synthetic deletion", by="reviewer")
    require(len(shas) == 4 * len(names), "reused signed archive")
    return {
        "archives": len(shas),
        "compressed_bytes": compressed,
        "expanded_tar_bytes": expanded,
        "archive_set_sha256": digest(encoded(sorted(shas))),
        "report": report,
    }


@dataclass
class _Site:
    identity: str
    key: Ed25519PrivateKey
    fields: JSON

    def sign(self, kind: str, fields: JSON) -> JSON:
        return site_signing.sign(kind, fields, site=self.identity, key=self.key)

    def ticket(self, store: RegistryStore, **fields: str) -> str:
        request = self.sign(site_signing.TICKET_REQUEST, {**self.fields, **fields})
        return str(store.request_ticket(request)["ticket"]["id"])


def _sites(store: RegistryStore, scenario: Scenario, report: JSON, names: list[str]) -> list[_Site]:
    made = []
    for n, org in enumerate(names * 2):
        identity = store.register_site(org=org, name=f"Synthetic site {n}", by="owner", most=2)[
            "id"
        ]
        store.decide_site(identity, verify=True, by="reviewer", note="checked", by_org="review")
        key = scenario.signer(f"site/{n}")
        pem = archive.public_pem(key.public_key()).decode()
        proof = key.sign(sites.key_proof_bytes(identity, archive.key_id(key.public_key())))
        store.add_site_key(identity, pem, base64.b64encode(proof).decode(), org=org, by="owner")
        commitment = hmac.digest(scenario.key(f"commit/{n}"), encoded(report["dataset"]), "sha256")
        site = _Site(
            identity,
            key,
            {
                "agent": report["agent"],
                "n": report["dataset"]["n"],
                "configuration": {k: v["variant"] for k, v in report["providers"].items()},
                "remote_consent": report["remote_consent"],
                "commitment": "hmac-sha256:" + commitment.hex(),
            },
        )
        correction: dict[str, str] = {}
        for _ in range(2):
            ticket = site.ticket(store, **correction)
            signed = site.sign(site_signing.SUBMISSION, {"ticket": ticket, "report": report})
            accepted = store.accept_submission(
                names[0], NAME, VERSIONS[0], signed, ticket_id=ticket, by="site"
            )
            require(accepted["verified"], "site signature failed")
            correction = {"supersedes": accepted["id"]}
            scenario.step(seconds=1)
        # A distinct run whose ticket never gets a submission, expired at the cut.
        site.ticket(store, commitment="hmac-sha256:" + scenario.key(f"unreported/{n}").hex())
        made.append(site)
    return made


def _history(
    store: RegistryStore, scenario: Scenario, names: list[str], reporters: list[_Site]
) -> None:
    """Keep complete token lifecycles and ticket withdrawals. Only the last 0..5 reviews
    depend on how many events the preceding multi-event operations committed."""
    scenario.step(days=31)
    remaining = scenario.recipe.events - cut(store)[0]
    require(remaining >= 6, "registry recipe does not fit the cut")
    cycles, tail = divmod(remaining, 6)
    for n in range(cycles):
        if n and n % len(names) == 0:
            scenario.step(days=1, seconds=1)
        org = names[n % len(names)]
        made = store.mint_token(
            org,
            org=org,
            owner="author",
            name="temporary",
            days=1,
            by="author",
            live_most=2,
            day_most=3,
        )
        _review(store, org, VERSIONS[0], 2 * n)
        _review(store, org, VERSIONS[-1], 2 * n + 1)
        store.revoke_token(made["id"], org=org, by="author", reason="finished")
        site = reporters[n % len(reporters)]
        ticket = site.ticket(store, commitment="hmac-sha256:" + scenario.key(f"trial/{n}").hex())
        store.withdraw_ticket(ticket, site.sign(site_signing.TICKET_WITHDRAWAL, {"ticket": ticket}))
        scenario.step(seconds=1)
    for n in range(tail):
        _review(store, names[n % len(names)], VERSIONS[-1], cycles * 2 + n)


def seed(store: RegistryStore, scenario: Scenario, folder: Path) -> JSON:
    size = 2 if scenario.recipe.events == 200 else 64
    names = [f"e7-{i:02d}" for i in range(size)]
    manifest = _publish(store, scenario, folder, names)
    reporters = _sites(store, scenario, manifest.pop("report"), names)
    _history(store, scenario, names, reporters)
    listed = store.latest()
    require(
        len(listed) == size // 2 and all(r["version"] == VERSIONS[-1] for r in listed),
        "wrong public version list",
    )
    with store._db.snapshot() as db:
        claims = groups(db, "hub_claims", "status")
        tickets = groups(db, "hub_tickets", "status")
        retained = count(db, "hub_archives")
        expired = count(
            db,
            "hub_tickets",
            "WHERE status = 'open' AND expires_at <= ?",
            (scenario.now.isoformat(timespec="seconds"),),
        )
        require(
            expired == len(reporters)
            and tickets["reported"] == len(reporters) * 2
            and tickets["withdrawn"] > 0,
            "wrong ticket states",
        )
        require(
            count(db, "hub_namespaces") == size and claims["approved"] == size // 2,
            "wrong publisher population",
        )
        require(
            count(db, "hub_versions") == 4 * size and retained == 3 * size,
            "wrong retained archive population",
        )
        require(
            count(db, "hub_sites", "WHERE status = 'verified'") == len(reporters)
            and count(db, "hub_site_reports") == 2 * len(reporters)
            and count(db, "hub_ticket_corrections") == len(reporters),
            "missing signed reports",
        )
        require(
            groups(db, "hub_evaluations", "status") == {"live": 1, "superseded": 1},
            "wrong evaluation states",
        )
        require(
            count(db, "hub_deletions") == size and count(db, "hub_yanks") == size,
            "wrong withdrawals",
        )
    return {
        **manifest,
        "namespaces": size,
        "listed": len(listed),
        "claims": claims,
        "sites": len(reporters),
        "deleted": size,
        "withdrawals": size,
        "retained": retained,
        "tickets": tickets,
        "expired_open_tickets": expired,
        "evaluations": 2,
        "versions": list(VERSIONS),
    }


def purge(store: RegistryStore, fixture: JSON) -> JSON:
    # Model a publisher interrupted immediately after the archive write. No corruption
    # of a submitted version, no extra chain row and no extra archive at the starting cut.
    agent = load_agent(ROOT / "tests/fixtures/mini-agents/actions-mini")
    orphan = archive.build(agent, Ed25519PrivateKey.from_private_bytes(bytes(range(32))))
    sha = digest(orphan)
    store._keep_archive(sha, orphan)
    require(
        store.purge_archives(dry_run=True) == {"found": [sha], "removed": []}, "wrong orphan list"
    )
    start = time.perf_counter_ns()
    removed = store.purge_archives()
    took = elapsed(start)
    require(removed == {"found": [sha], "removed": [sha]}, "wrong orphan removed")
    start = time.perf_counter_ns()
    empty = store.purge_archives()
    empty_ms = elapsed(start)
    with store._db.snapshot() as db:
        require(
            empty == {"found": [], "removed": []}
            and count(db, "hub_archives") == fixture["retained"],
            "wrong archive survivors",
        )
    return {"elapsed_ms": took, "empty_ms": empty_ms, "removed": {"orphan_archives": 1}}
