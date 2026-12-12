# SPDX-License-Identifier: Apache-2.0
"""The registry and the Hub write the expected rows in one statement under the chain's lock
(notes/plans/e3-completion.md, section 5, batch 6; ADR-0038).

A scenario (`scenario`) drives every site the batch converts through the branches the suite
reaches: namespaces made, refused and retyped, tokens minted past their caps and revoked, keys
added, refused and revoked, versions published (counter-signed or not, one refused under the
lock with its archive dropped, one whose archive a purge took before its session), a
counter-signing after the fact, claims made, refused, approved and decided twice, reviews,
recalls by a publisher and by the registry, a deletion (`hub/registry.py`); sites registered,
verified, refused and closed, their keys added and revoked (`hub/sites.py`); tickets issued,
replayed, corrected and withdrawn, with the nonces' housekeeping, and reports accepted
(`hub/sites.py`, `hub/site_reports.py`); and publisher evaluations published, sent again and
superseded (`hub/evaluations.py`). Every draw is fixed (`secrets`, the keys a site makes) and
the clock moves only where the scenario moves it, with the chain stamped from it
(`clock.override`), so the rows are the same bytes at each run.

Every table's rows, the chain's included, are held equal to the reference
(`tests/fixtures/registry_rows/`, written with `MENDARI_REGISTRY_ROWS=update`). ADR-0039
updated only the chain, mark and log tables for registry /4. The other rows are still
the ones before batch 6. `verify` passes after it. SQLite and Postgres each have their
own reference (a value's type is its database's)."""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import os
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari.core import clock
from mendari.core.agent import Agent, load_agent
from mendari.core.decision import Decision
from mendari.errors import HubError
from mendari.evals import harness
from mendari.evals.harness import Evaluation, evaluation, resolve_dataset
from mendari.hub import archive, evaluations, registry, site_signing, yank
from mendari.hub.registry import RegistryStore
from mendari.hub.site_signing import Site, init_site
from tests.conftest import ROOT, TRIAGE_DIR, shared_benchmark
from tests.support.registry import triage_copy

REFERENCE = ROOT / "tests" / "fixtures" / "registry_rows"
DEMO_DIR = ROOT / "agents" / "portal-message-agent"
START = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
# The registry's own signing key: fixed bytes, so its counter-signatures are the same at each run.
REGISTRY_SEED = bytes(range(64, 96))
# The version of the tree that wrote the reference: an evaluation signs the engine's, so its id
# and its signature follow it. Fixed, so that a release changes no row and the reference stays
# what that tree wrote.
REFERENCE_VERSION = "0.4.1"


class Clock:
    """The scenario's clock: still until `step` moves it."""

    def __init__(self) -> None:
        self.now = START

    def step(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def key(n: int) -> Ed25519PrivateKey:
    """A fixed Ed25519 key, the `n`th."""
    return Ed25519PrivateKey.from_private_bytes(bytes([n]) * 32)


def pem(n: int) -> str:
    return archive.public_pem(key(n).public_key()).decode()


@contextmanager
def fixed_draws(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    """Every draw fixed and the clock still: ids, nonces and secrets from counters, a site's key
    and commitment secret from them too, the chain stamped from the clock; the registry signs
    with a fixed key and runs no regression check in a child process; the engine's version is
    the reference's."""
    for module in (harness, evaluations, registry):
        monkeypatch.setattr(module, "__version__", REFERENCE_VERSION)
    counter = itertools.count(1)
    keys = itertools.count(200)
    monkeypatch.setattr(secrets, "token_hex", lambda n=32: f"{next(counter):0{2 * n}x}")
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n=32: f"t{next(counter):0{n}d}")
    monkeypatch.setattr(secrets, "token_bytes", lambda n=32: bytes([next(counter) % 256]) * n)
    monkeypatch.setattr(
        site_signing.Ed25519PrivateKey, "generate", staticmethod(lambda: key(next(keys)))
    )
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(REGISTRY_SEED).decode())
    monkeypatch.setenv("MENDARI_REGISTRY_REGRESSION", "off")
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "registry.example/test-log")
    moved = Clock()
    with clock.override(
        utc=lambda: moved.now, monotonic=lambda: moved.now.timestamp(), chain_uses_clock=True
    ):
        yield moved


@pytest.fixture
def fixed(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    with fixed_draws(monkeypatch) as moved:
        yield moved


@cache
def demo() -> Agent:
    return load_agent(DEMO_DIR)


@cache
def demo_run() -> Evaluation:
    """The demo agent's run on its synthetic test set with its `agent` variant: a configuration
    that calls a model, which the registry takes signed and never re-runs."""
    agent = demo()
    decision = Decision(agent, providers={"reader": "agent"}, origin_cap=False)
    return evaluation(decision, resolve_dataset(agent, "test"))


def built(base: Path, agent_id: str, version: str, signer: int) -> bytes:
    """The triage fixture under `agent_id` at `version`, as an archive signed by key `signer`
    (made once a folder)."""
    where = base / "built" / f"{agent_id.replace('/', '-')}-{version}"
    if not where.exists():
        triage_copy(where, agent_id, manifest=lambda data: data.update(version=version))
    return archive.build(load_agent(where / agent_id.replace("/", "-")), key(signer))


def scenario(target: str, moved: Clock, scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every site of the batch, through its branches."""
    with RegistryStore(target) as store:
        tokens = namespaces(store, moved)
        versions(store, moved, scratch, tokens, monkeypatch)
        claims(store, moved, scratch)
        recalls(store, moved, tokens)
        site_ids = sites(store, moved, scratch)
        tickets(store, moved, scratch, site_ids)
        published_evaluations(store, moved)
        checked = store.verify()
        assert checked["ok"] is True, checked


def refused(status: int, call: Callable[[], Any]) -> None:
    with pytest.raises(HubError) as raised:
        call()
    assert raised.value.status == status, raised.value


def namespaces(store: RegistryStore, moved: Clock) -> dict[str, str]:
    store.create_namespace("acme", "community", "Acme")
    refused(409, lambda: store.create_namespace("acme", "community", "Acme"))
    store.set_publisher_type("acme", "verified", by="ops")
    moved.step(seconds=1)
    caps: dict[str, Any] = {"live_most": 2, "day_most": 3}
    first = store.mint_token(
        "acme", org="acme-org", owner="ada", name="ci", days=30, by="ops", **caps
    )
    second = store.mint_token(
        "acme", org="acme-org", owner="bea", name="laptop", days=7, by="ops", reason="a laptop"
    )
    refused(409, lambda: store.mint_token("acme", org="acme-org", owner="cy", name="x", days=1,
                                          by="ops", **caps))  # fmt: skip
    store.create_namespace("acme-labs", "community", "")
    store.mint_token("acme-labs", org="acme-org", owner="cy", name="labs", days=1, by="ops")
    refused(429, lambda: store.mint_token("acme-labs", org="acme-org", owner="cy", name="y",
                                          days=1, by="ops", **caps))  # fmt: skip
    moved.step(seconds=1)
    one = store.add_key("acme", pem(1), by="ada", most=3, token=first["token"])
    assert store.add_key("acme", pem(1), by="ada", most=3) == one  # held already: nothing new
    refused(409, lambda: store.add_key("acme", pem(2), by="ada", most=1))
    store.add_key("acme", pem(2), by="ada")
    refused(409, lambda: store.add_key("acme-labs", pem(1), by="cy"))  # another namespace's
    refused(403, lambda: store.add_key("acme", pem(3), by="ada", token="ohr_not-a-token"))
    moved.step(seconds=1)
    two = archive.key_id(key(2).public_key())
    store.revoke_key("acme", two, reason="  lost  ", by="ops")
    refused(409, lambda: store.revoke_key("acme", two, reason="again", by="ops"))
    refused(404, lambda: store.revoke_key("acme-labs", two, reason="not its", by="ops"))
    refused(409, lambda: store.add_key("acme", pem(2), by="ada"))  # revoked: signs nothing again
    moved.step(seconds=1)
    return {"first": first["token"], "second": second["token"], "second_id": second["id"]}


def versions(
    store: RegistryStore,
    moved: Clock,
    scratch: Path,
    tokens: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = "acme/router"
    store.publish("acme", "router", "1.0.0", built(scratch, agent_id, "1.0.0", 1), by="ada",
                  token=tokens["first"])  # fmt: skip
    refused(409, lambda: store.publish("acme", "router", "1.0.0",
                                       built(scratch, agent_id, "1.0.0", 1)))  # fmt: skip
    moved.step(seconds=1)
    keep = RegistryStore._keep_archive

    # A token revoked after the checks on a reader, as the archive is kept: refused under the
    # registry's lock, the archive it kept dropped by the refused session.
    def revoked_meanwhile(self: RegistryStore, sha256: str, data: bytes) -> None:
        keep(self, sha256, data)
        store.revoke_token(tokens["second_id"], org=None, by="ops", reason="left")

    monkeypatch.setattr(RegistryStore, "_keep_archive", revoked_meanwhile)
    refused(403, lambda: store.publish("acme", "router", "1.0.1",
                                       built(scratch, agent_id, "1.0.1", 1),
                                       token=tokens["second"]))  # fmt: skip
    moved.step(seconds=1)
    # An archive a purge removed between its keeping and its version's session: kept again.
    purged: list[str] = []

    def purged_meanwhile(self: RegistryStore, sha256: str, data: bytes) -> None:
        keep(self, sha256, data)
        if not purged:
            purged.extend(store.purge_archives()["removed"])

    monkeypatch.setattr(RegistryStore, "_keep_archive", purged_meanwhile)
    store.publish("acme", "router", "1.0.2", built(scratch, agent_id, "1.0.2", 1), by="ada")
    assert len(purged) == 1
    monkeypatch.setattr(RegistryStore, "_keep_archive", keep)
    moved.step(seconds=1)
    # Published while the registry has no signing key; counter-signed after the fact.
    with monkeypatch.context() as unsigned:
        unsigned.delenv(yank.KEY_ENV)
        store.publish("acme", "router", "1.0.3", built(scratch, agent_id, "1.0.3", 1))
    moved.step(seconds=1)
    signed = store.countersign(by="ops")
    assert signed["signed"] == ["acme/router@1.0.3"], signed
    assert store.countersign(by="ops")["signed"] == []
    moved.step(seconds=1)
    store.review("acme", "router", "1.0.0", risk_level=2, note="looks fine", reviewer="rev")
    moved.step(seconds=1)
    store.review("acme", "router", "1.0.0", risk_level=3, note="on reflection", reviewer="rev")
    store.revoke_token(tokens["second_id"], org=None, by="ops")  # revoked already: nothing
    refused(404, lambda: store.revoke_token(tokens["second_id"], org="another", by="ops"))
    refused(404, lambda: store.revoke_token("not-a-token-id", org=None, by="ops"))
    moved.step(seconds=1)


def claims(store: RegistryStore, moved: Clock, scratch: Path) -> None:
    store.claim("north", org="north-health", by="bea", display_name="North")
    refused(409, lambda: store.claim("north", org="north-health", by="bea"))
    refused(422, lambda: store.claim("mendari-x", org="north-health", by="bea"))
    for n in range(3):
        store.claim(f"busy-{n}", org="busy-org", by="dan", reason=f"claim {n}")
    refused(409, lambda: store.claim("busy-3", org="busy-org", by="dan"))
    store.claim("mendari-ops", org="ops", by="op", reserved=True, reason="the operator's")
    moved.step(seconds=1)
    refused(409, lambda: store.decide_claim("north", approve=True, by="rev"))  # nothing published
    refused(404, lambda: store.decide_claim("nowhere", approve=True, by="rev"))
    store.add_key("north", pem(4), by="bea")
    token = store.mint_token("north", org="north-health", owner="bea", name="ci", days=30,
                             by="bea")["token"]  # fmt: skip
    data = built(scratch / "north", "north/router", "2.0.0", 4)
    store.publish("north", "router", "2.0.0", data, by="bea", token=token)
    moved.step(seconds=1)
    store.decide_claim("north", approve=True, by="rev", note=" approved ")
    refused(409, lambda: store.decide_claim("north", approve=False, by="rev"))
    store.decide_claim("busy-0", approve=False, by="rev")
    moved.step(seconds=1)


def recalls(store: RegistryStore, moved: Clock, tokens: dict[str, str]) -> None:
    found = store.version("acme", "router", "1.0.2")
    record = yank.sign(
        agent="acme/router",
        version="1.0.2",
        digest=found["digest"],
        archive_sha256=found["archive_sha256"],
        reason="a bad rule",
        severity="high",
        signer="publisher",
        key=key(1),
        key_id=archive.key_id(key(1).public_key()),
    )
    store.recall("acme", "router", "1.0.2", record, by="ada", token=tokens["first"])
    refused(409, lambda: store.recall("acme", "router", "1.0.2", record, by="ada"))
    moved.step(seconds=1)
    store.recall_as_registry("acme", "router", "1.0.3", reason="the operator's", severity="low",
                             by="ops")  # fmt: skip
    moved.step(seconds=1)
    store.delete("acme", "router", "1.0.3", reason="content it should not carry", by="ops")
    refused(409, lambda: store.delete("acme", "router", "1.0.3", reason="again", by="ops"))
    moved.step(seconds=1)


def sites(store: RegistryStore, moved: Clock, scratch: Path) -> dict[str, str]:
    north = store.register_site(org="north-health", name="North clinic", by="bea", most=1)["id"]
    refused(409, lambda: store.register_site(org="north-health", name="Again", by="bea", most=1))
    south = store.register_site(org="south-health", name="South", by="ops", reason="by hand")["id"]
    east = store.register_site(org="east-health", name="East", by="eve")["id"]
    moved.step(seconds=1)
    refused(403, lambda: store.decide_site(north, verify=True, by="bea", note="mine",
                                           by_org="north-health"))  # fmt: skip
    store.decide_site(north, verify=True, by="rev", note="checked", by_org="reviewers")
    refused(409, lambda: store.decide_site(north, verify=True, by="rev", note="again",
                                           by_org=None))  # fmt: skip
    store.decide_site(south, verify=False, by="ops", note="not a site", by_org=None)
    refused(404, lambda: store.decide_site("0" * 16, verify=True, by="ops", note="x",
                                           by_org=None))  # fmt: skip
    moved.step(seconds=1)
    made = init_site(north, directory=scratch / "site-north")
    store.add_site_key(north, made["public_pem"], made["proof"], org="north-health", by="bea")
    refused(409, lambda: store.add_site_key(north, made["public_pem"], made["proof"],
                                            org=None, by="ops"))  # fmt: skip
    refused(404, lambda: store.add_site_key(north, made["public_pem"], made["proof"],
                                            org="south-health", by="ops"))  # fmt: skip
    spare = init_site(north, directory=scratch / "site-north-spare")
    store.add_site_key(north, spare["public_pem"], spare["proof"], org=None, by="ops")
    store.revoke_site_key(spare["key_id"], org="north-health", by="bea", reason="leaked",
                          compromised=True)  # fmt: skip
    refused(409, lambda: store.revoke_site_key(spare["key_id"], org=None, by="ops",
                                               reason="again", compromised=False))  # fmt: skip
    refused(404, lambda: store.revoke_site_key("ed25519:" + "0" * 16, org=None, by="ops",
                                               reason="none", compromised=False))  # fmt: skip
    refused_site = init_site(south, directory=scratch / "site-south")
    refused(409, lambda: store.add_site_key(south, refused_site["public_pem"],
                                            refused_site["proof"], org=None, by="ops"))  # fmt: skip
    moved.step(seconds=1)
    store.close_site(east, org="east-health", by="eve", reason="moved away")
    refused(409, lambda: store.close_site(east, org=None, by="ops", reason="again"))
    moved.step(seconds=1)
    return {"north": north, "south": south}


def tickets(store: RegistryStore, moved: Clock, scratch: Path, site_ids: dict[str, str]) -> None:
    triage = load_agent(TRIAGE_DIR)
    namespace, name = triage.id.split("/")
    store.create_namespace(namespace, "community", "Mendari tests")
    store.add_key(namespace, pem(5), by="ops")
    store.publish(namespace, name, triage.version, archive.build(triage, key(5)), by="ops")
    moved.step(seconds=1)
    site = Site(scratch / "site-north")
    report = shared_benchmark(triage.id)
    fields: dict[str, Any] = {
        "agent": report["agent"],
        "configuration": {slot: p["variant"] for slot, p in report["providers"].items()},
        "remote_consent": report["remote_consent"],
        "commitment": site.commitment(json.dumps(report["dataset"]).encode()),
        "n": report["dataset"]["n"],
    }
    asked = site.sign(site_signing.TICKET_REQUEST, fields)
    issued = store.request_ticket(asked)
    refused(409, lambda: store.request_ticket(asked))  # its nonce is spent
    refused(409, lambda: store.request_ticket(site.sign(site_signing.TICKET_REQUEST, fields)))
    moved.step(seconds=1)
    ticket = issued["ticket"]["id"]
    submitted = site.sign(site_signing.SUBMISSION, {"ticket": ticket, "report": report})
    shared = store.accept_submission(
        namespace, name, triage.version, submitted, ticket_id=ticket, by="site"
    )
    refused(409, lambda: store.accept_submission(namespace, name, triage.version, submitted,
                                                 ticket_id=ticket, by="site"))  # fmt: skip
    moved.step(seconds=1)
    # A correction: a ticket that supersedes the report, and its report.
    correcting = store.request_ticket(
        site.sign(site_signing.TICKET_REQUEST, {**fields, "supersedes": shared["id"]})
    )
    second = correcting["ticket"]["id"]
    store.accept_submission(
        namespace,
        name,
        triage.version,
        site.sign(site_signing.SUBMISSION, {"ticket": second, "report": report}),
        ticket_id=second,
        by="site",
    )
    moved.step(seconds=2 * site_signing.MAX_SKEW_S + 1)  # the nonces so far forgotten from here
    other = store.request_ticket(
        site.sign(site_signing.TICKET_REQUEST, {**fields, "commitment": "hmac-sha256:" + "a" * 64})
    )
    withdrawn = other["ticket"]["id"]
    withdrawal = {"ticket": withdrawn}
    store.withdraw_ticket(withdrawn, site.sign(site_signing.TICKET_WITHDRAWAL, withdrawal))
    refused(409, lambda: store.withdraw_ticket(
        withdrawn, site.sign(site_signing.TICKET_WITHDRAWAL, withdrawal)))  # fmt: skip
    moved.step(seconds=1)


def published_evaluations(store: RegistryStore, moved: Clock) -> None:
    agent = demo()
    namespace, name = agent.id.split("/")
    store.create_namespace(namespace, "community", "Mendari")
    token = store.mint_token(namespace, org="mendari", owner="ops", name="ci", days=30,
                             by="ops")["token"]  # fmt: skip
    store.add_key(namespace, pem(6), by="ops", token=token)
    store.publish(namespace, name, agent.version, archive.build(agent, key(6)), by="ops")
    moved.step(seconds=1)
    first = evaluations.build(agent, demo_run(), key=key(6))
    made = store.publish_evaluation(namespace, name, agent.version, first, by="ops", token=token)
    again = store.publish_evaluation(namespace, name, agent.version, first, by="ops")
    assert again == made  # the same record: nothing written
    moved.step(seconds=60)
    later = evaluations.build(agent, demo_run(), key=key(6))
    store.publish_evaluation(namespace, name, agent.version, later, by="ops", token=token)
    refused(409, lambda: store.publish_evaluation(namespace, name, agent.version, first,
                                                  by="ops"))  # fmt: skip
    moved.step(seconds=1)


# A value longer than this is held by its SHA-256 (an archive's bytes, a stored card, a
# report's body): equal or not all the same, and the reference stays small.
LONG = 256


def _value(value: Any) -> Any:
    if isinstance(value, memoryview):
        value = bytes(value)
    if isinstance(value, bytes):
        value = value.hex()
    if isinstance(value, str) and len(value) > LONG:
        return "sha256:" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
    return value


def dump(target: str) -> dict[str, list[str]]:
    """Every table's rows, each as canonical JSON, sorted: what the reference holds."""
    with RegistryStore(target, read_only=True) as store, store._db.snapshot() as db:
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
        return {
            name: sorted(
                json.dumps({k: _value(v) for k, v in row.items()}, sort_keys=True, default=str)
                for row in db.all(f'SELECT * FROM "{name}"')
            )
            for name in sorted(names)
        }


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
def test_every_site_writes_the_rows_of_the_reference(
    kind: str, tmp_path: Path, fixed: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    if kind == "sqlite":
        target = str(tmp_path / "registry.db")
        scenario(target, fixed, tmp_path, monkeypatch)
        found = dump(target)
    else:
        from tests.conftest import postgres_target

        with postgres_target() as target:
            scenario(target, fixed, tmp_path, monkeypatch)
            found = dump(target)
    reference = REFERENCE / f"{kind}.json"
    if os.environ.get("MENDARI_REGISTRY_ROWS") == "update":
        reference.parent.mkdir(parents=True, exist_ok=True)
        reference.write_text(json.dumps(found, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    expected = json.loads(reference.read_text(encoding="utf-8"))
    assert sorted(found) == sorted(expected)
    for table in expected:
        assert found[table] == expected[table], table
