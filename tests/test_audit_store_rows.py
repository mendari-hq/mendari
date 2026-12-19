# SPDX-License-Identifier: Apache-2.0
"""The engine's audit store writes, row for row, what it wrote before E3's batch 4 made each of
its exclusive sessions one statement under the chain's lock (notes/plans/e3-completion.md,
section 5, batch 4; ADR-0038).

A scenario (`scenario`) drives every site the batch converts through the branches the suite
reaches: people, organizations, memberships, invitations and requests to join (`_accounts`),
approvals and holds, keyed or not (`_governance`), machines' keys and clients (`_machines`),
ratings and cards (`_feedback`), reviews, actions asked for and outcomes (`_review`), erasure and
retention (`_retention`), the break-glass's end of sessions (`_sessions`), deployments and a
capability statement's versions (`_operations`), an evaluation report with its usage
(`_reports`), the reads a reader chains (`_decisions`), a PHI key's rotation in batches
(`_rotation`), and the idempotency keys' writes outside the lock (`core/idempotency.py`). Every
draw is fixed (`ids.seeded`, the credentials' `secrets`, fixed keys) and the clock moves only
where the scenario moves it, with the chain stamped from it (`clock.override`), so the rows are
the same bytes at each run.

Every table's rows, the chain's included, are held equal to what the tree before the batch wrote
(`tests/fixtures/audit_store_rows/`, written by that tree with `MENDARI_AUDIT_ROWS=update`): the
reference is today's path's own output, kept in the tests. Written at `mendari-engine/5`, it is
held to the rows `/6` writes but for what `/6` changes, each difference checked
(`tests/support/rows_at_six.py`). `verify` passes after it. SQLite and Postgres, each against its
own reference (a value's type is its database's)."""

from __future__ import annotations

import itertools
import json
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore, Decision
from mendari.core import clock, ids, tenancy
from mendari.core.idempotency import Claim, KeyRaced, KeyScope, claiming, key_hash
from mendari.core.phi import PhiPolicy, key_id
from mendari.errors import (
    AuthError,
    InvitationRefused,
    NoteError,
    ReviewError,
)
from mendari.providers.base import Metered
from tests.conftest import ROOT, message
from tests.support import rows_at_six

MINI = ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini"
REFERENCE = ROOT / "tests" / "fixtures" / "audit_store_rows"
OLD = bytes(range(32))
NEW = bytes(range(32, 64))
HASH = bytes(range(64, 96))
ISSUER = "https://idp.example.org"
JWK = {
    "kty": "EC",
    "crv": "P-256",
    "kid": "k1",
    "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
    "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0",
}
JWK2 = {**JWK, "kid": "k2"}
START = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)


class Clock:
    """The scenario's clock: still until `step` moves it."""

    def __init__(self) -> None:
        self.now = START

    def step(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def fixed(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
    """Every draw fixed and the clock still: ids and nonces from one seed, credentials and short
    ids from counters, the chain stamped from the clock."""
    counter = itertools.count(1)
    monkeypatch.setattr(secrets, "token_hex", lambda n=32: f"{next(counter):0{2 * n}x}")
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n=32: f"t{next(counter):0{n}d}")
    # The log's origin given, as the reference was written before a default one drew its digits
    # from the seed: no other draw moves (the default's form is tests/test_log_settings.py's).
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "localhost/mendari/log")
    moved = Clock()
    with (
        ids.seeded(20261102),
        clock.override(
            utc=lambda: moved.now, monotonic=lambda: moved.now.timestamp(), chain_uses_clock=True
        ),
    ):
        yield moved


def policy(*keys: bytes) -> PhiPolicy:
    return PhiPolicy(mode="encrypt", key=keys[0], hash_key=HASH, read_keys=keys[1:])


def scenario(target: str, moved: Clock) -> None:
    """Every site of the batch, through its branches."""
    with AuditStore(target, phi=policy(OLD)) as store:
        accounts(store, moved)
        governance(store, moved)
        machines(store, moved)
        decisions = reviews(store, moved)
        operations(store, moved)
        keys(store, moved)
        sealed_elsewhere(store)
    with AuditStore(target, phi=policy(NEW, OLD)) as store:
        moved.step(minutes=5)
        store.rotate_phi(to=key_id(NEW), batch=2)
        moved.step(minutes=5)
        retention(store, moved, decisions)
        moved.step(minutes=5)
        later = int(moved.now.timestamp()) + 3600
        for n, kind in enumerate(("session", "user", "member", "jti")):
            store.smart_put(f"k{n}", kind, {"n": n}, later if n else later - 7200)
        store.end_sessions("all", ended_by="ops", reason="the break-glass, in a test")
        checked = store.verify()
        assert checked["ok"] is True, checked


def person(subject: str) -> dict[str, Any]:
    return {
        "issuer": ISSUER,
        "subject": subject,
        "email": f"{subject}@example.org",
        "name": subject.title(),
    }


def accounts(store: AuditStore, moved: Clock) -> None:
    store.bootstrap(email="owner@example.org", created_by="cli")
    store.bootstrap(email="owner@example.org", created_by="cli")  # nothing again
    store.create_organization(org="org-a", name="Org A", created_by="cli")
    with pytest.raises(ValueError):
        store.create_organization(org="org-a", name="Org A", created_by="cli")
    moved.step(seconds=1)
    alice = store.record_user(**person("alice"))["id"]
    moved.step(seconds=1)
    store.record_user(**person("alice"))  # kept current, outside the lock
    made = store.first_administrator(**person("alice"), org="org-a", org_name="Org A")
    assert made is not None
    assert store.first_administrator(**person("alice"), org="org-a", org_name="Org A") is None
    bob = store.record_user(**person("bob"))["id"]
    bobs = store.add_membership(org="org-a", roles=["viewer"], created_by=alice, user_id=bob)
    with pytest.raises(ValueError):
        store.add_membership(org="org-a", roles=["viewer"], created_by=alice, user_id=bob)
    store.add_membership(
        org="org-a", roles=["agent_author"], created_by=alice, email="carol@example.org"
    )
    moved.step(seconds=1)
    # A request to join, recorded with its person; granted. Another refused.
    dave = person("dave")
    dave_id = _id(dave)
    asked = store.request_access(user_id=dave_id, org="org-a", asker=dave)
    assert store.request_access(user_id=dave_id, org="org-a", asker=dave)["id"] == asked["id"]
    store.handle_access_request(asked["id"], org="org-a", outcome="granted", handled_by=alice)
    assert (
        store.handle_access_request(asked["id"], org="org-a", outcome="granted", handled_by=alice)
        is None
    )
    erin = person("erin")
    refused = store.request_access(user_id=_id(erin), org="org-a", asker=erin)
    store.handle_access_request(refused["id"], org="org-a", outcome="refused", handled_by=alice)
    # Carol asks to join, then signs in with the address her pending membership waits for.
    carol = person("carol")
    carol_id = store.record_user(**carol)["id"]
    store.request_access(user_id=carol_id, org="org-a")
    store.request_access(user_id=carol_id, org="default")
    moved.step(seconds=1)
    assert len(store.bind_pending(carol_id, "carol@example.org")) == 1
    assert store.bind_pending(carol_id, "carol@example.org") == []
    # An invitation accepted by a person with no record yet; one to another address refused.
    frank = person("frank")
    invited = store.create_invitation(
        org="org-a", email="frank@example.org", roles=["agent_author"], created_by=alice
    )
    with pytest.raises(InvitationRefused):
        store.accept_invitation(invited["token"], user_id=bob, verified_email="bob@example.org")
    store.accept_invitation(
        invited["token"], user_id=_id(frank), verified_email="frank@example.org", asker=frank
    )
    with pytest.raises(InvitationRefused):
        store.accept_invitation(
            invited["token"], user_id=_id(frank), verified_email="frank@example.org"
        )
    # Gina: pending, invited twice, one invitation revoked; removing her pending membership
    # revokes the other.
    gina = store.add_membership(
        org="org-a", roles=["viewer"], created_by=alice, email="gina@example.org"
    )
    first = store.create_invitation(
        org="org-a", email="gina@example.org", roles=["viewer"], created_by=alice
    )
    moved.step(seconds=1)
    store.create_invitation(
        org="org-a", email="gina@example.org", roles=["viewer"], created_by=alice
    )
    assert store.revoke_invitation(first["id"], org="org-a", revoked_by=alice) is True
    assert store.revoke_invitation(first["id"], org="org-a", revoked_by=alice) is False
    assert store.remove_membership(gina["id"], org="org-a", removed_by=alice) is True
    assert store.remove_membership(gina["id"], org="org-a", removed_by=alice) is False
    # Roles: changed; the last administrator's never dropped.
    store.set_membership_roles(
        bobs["id"], ["viewer", "agent_author"], org="org-a", changed_by=alice
    )
    alices = store.membership_in_force(alice, "org-a")
    assert alices is not None
    with pytest.raises(ValueError):
        store.set_membership_roles(alices["id"], ["viewer"], org="org-a", changed_by=alice)
    with pytest.raises(ValueError):
        store.remove_membership(alices["id"], org="org-a", removed_by=alice)
    # Bob, invited before, removed: his open invitation goes with him.
    store.create_invitation(
        org="org-a", email="bob@example.org", roles=["viewer"], created_by=alice
    )
    store.set_membership_roles(bobs["id"], ["admin"], org="org-a", changed_by=alice)
    assert store.remove_membership(bobs["id"], org="org-a", removed_by=alice) is True
    # A first administrator on an organization whose member they are already.
    moved.step(seconds=1)


def _id(asker: dict[str, Any]) -> str:
    from mendari.core import accounts

    return accounts.person_id(asker["issuer"], asker["subject"])


def governance(store: AuditStore, moved: Clock) -> None:
    with tenancy.acting_for("org-a"):
        approval = store.approve_automation(
            agent_id="mendari-test/actions-mini",
            agent_digest="sha256:" + "a" * 64,
            risk_level=2,
            approver="cmo",
            reference="ref-1",
            expires_at="2027-01-01T00:00:00+00:00",
        )
        assert store.revoke_approval(approval["id"], revoked_by="cmo") is True
        assert store.revoke_approval(approval["id"], revoked_by="cmo") is False
        pulled = store.approve_registry_agent(
            agent_id="acme/agent",
            agent_digest="sha256:" + "b" * 64,
            registry="hub",
            approver="cmo",
            reference="ref-2",
        )
        with pytest.raises(ReviewError):
            store.approve_registry_agent(
                agent_id="acme/agent",
                agent_digest="sha256:" + "b" * 64,
                registry="hub",
                approver="cmo",
                reference="ref-3",
            )
        assert store.revoke_registry_approval(pulled["id"], revoked_by="cmo") is True
        assert store.revoke_registry_approval(pulled["id"], revoked_by="cmo") is False
        assert store.acknowledge_notice("notice:1:p1", version="1", actor="p1") is True
        assert store.acknowledge_notice("notice:1:p1", version="1", actor="p1") is False
    moved.step(seconds=1)
    hold = store.hold_automation(
        org="org-a", agent_id=None, agent_digest=None, reason="a test", set_by="ops"
    )
    assert store.lift_hold(hold["id"], lifted_by="ops", org="org-a") is True
    assert store.lift_hold(hold["id"], lifted_by="ops", org="org-a") is False
    # Keyed: a hold and a lift that reserve their keys inside their one write (ADR-0037); a
    # second request with a key the first holds is raced.
    keyed = claim(store, "hold-key", "hold")
    with claiming(keyed):
        again = store.hold_automation(
            org="org-a",
            agent_id=None,
            agent_digest=None,
            reason="keyed",
            set_by="ops",
            hold_id="h0000001",
        )
    assert keyed.committed
    raced = claim(store, "hold-key", "hold")
    with claiming(raced), pytest.raises(KeyRaced):
        store.hold_automation(
            org="org-a",
            agent_id=None,
            agent_digest=None,
            reason="keyed",
            set_by="ops",
            hold_id="h0000002",
        )
    lift = claim(store, "lift-key", "lift")
    with claiming(lift):
        assert store.lift_hold(again["id"], lifted_by="ops", org=None) is True
    # A hold sent again under its id: answered with the hold it made.
    made = store.hold_automation(
        org="org-a",
        agent_id=None,
        agent_digest=None,
        reason="once",
        set_by="ops",
        hold_id="h0000003",
    )
    assert (
        store.hold_automation(
            org="org-a",
            agent_id=None,
            agent_digest=None,
            reason="once",
            set_by="ops",
            hold_id="h0000003",
        )
        == made
    )
    store.lift_hold("h0000003", lifted_by="ops", org=None)


def claim(store: AuditStore, key: str, kind: str) -> Claim:
    scope = KeyScope("org-a", "principal-1")
    return Claim(
        keys=store.idempotency,
        scope=scope,
        key_hash=key_hash(HASH, "org-a", "principal-1", key),
        fingerprint="f" * 64,
        route=f"POST /{kind}",
        result_kind=kind,
        in_write=True,
    )


def machines(store: AuditStore, moved: Clock) -> None:
    made = store.create_api_key(name="ci", role="service", org="org-a", created_by="alice")
    moved.step(seconds=1)
    rotated = store.rotate_api_key(made["id"], "org-a", rotated_by="alice", overlap_hours=2)
    with pytest.raises(AuthError):
        store.rotate_api_key(made["id"], "org-a", rotated_by="alice")
    with pytest.raises(AuthError):
        store.rotate_api_key(made["id"], "org-b", rotated_by="alice")
    assert store.revoke_api_key(rotated["id"], "org-a", revoked_by="alice") is True
    # Its replacement revoked, the old key is rotated again (the answer may have been lost).
    store.rotate_api_key(made["id"], "org-a", rotated_by="alice")
    assert store.revoke_api_key(rotated["id"], "org-a", revoked_by="alice") is False
    assert store.revoke_api_key(made["id"], revoked_by="ops", reason="leaked") is True
    client = store.register_client(
        name="ehr",
        role="service",
        org="org-a",
        created_by="alice",
        scopes="system/*.read",
        jwks=[JWK],
    )
    store.issue_token(client["client_id"], "system/*.read", 300)
    moved.step(seconds=1)
    store.issue_token(client["client_id"], "system/*.read", 300)
    store.replace_client_keys(client["client_id"], "org-a", replaced_by="alice", jwks=[JWK, JWK2])
    with pytest.raises(AuthError):
        store.replace_client_keys(client["client_id"], "org-b", replaced_by="alice", jwks=[JWK])
    store.issue_token(client["client_id"], "system/*.read", 300, keys_version=1)
    assert store.revoke_client(client["client_id"], "org-a", revoked_by="alice") is True
    assert store.revoke_client(client["client_id"], "org-a", revoked_by="alice") is False
    with pytest.raises(AuthError):
        store.replace_client_keys(client["client_id"], None, replaced_by="alice", jwks=[JWK])
    moved.step(seconds=1)


def reviews(store: AuditStore, moved: Clock) -> dict[str, str]:
    decision = Decision.from_path(MINI, store=store)
    with tenancy.acting_for("org-a"):
        made = {
            "auto": decision(message("Could you refill my lisinopril?")).id,
            "reply": decision(message("Please reply about my lisinopril.")).id,
            "visit": decision(message("I need to move my appointment.")).id,
            "unclear": decision(message("It is unclear what I want.")).id,
        }
        moved.step(seconds=1)
        decision.authorize_action(made["visit"], "queue_refill", {"medication": "x"})
        decision.authorize_action(made["visit"], "queue_refill", {"medication": "x"})  # repeated
        decision.authorize_action(made["auto"], "look_up_medications", {})
        keyed = claim(store, "action-key", "action")
        with claiming(keyed):
            decision.authorize_action(made["visit"], "renew_prescription", {})
        found = store.get(made["visit"])
        assert found is not None
        held = [a["id"] for a in found.get("actions", []) if a["disposition"] == "held"]
        store.resolve_review(
            made["visit"],
            final_label="appointment",
            reviewer="rn-1",
            note="called the patient",
            release_actions=held[:1],
            deny_actions=held[1:],
        )
        with pytest.raises(ReviewError):
            store.resolve_review(made["visit"], final_label="appointment", reviewer="rn-1")
        reply = store.get(made["reply"])
        assert reply is not None
        texts = {t["name"]: "release" for t in reply.get("outputs", [])}
        store.resolve_review(
            made["reply"], final_label="other", reviewer="rn-2", texts=texts or None
        )
        store.resolve_review(made["unclear"], final_label="other", reviewer="rn-2")
        with pytest.raises(ReviewError):
            store.record_outcome(made["auto"], final_label="nope", source="ehr", recorded_by="x")
        store.record_outcome(made["visit"], final_label="refill", source="ehr", recorded_by="x")
        store.record_outcome(made["auto"], final_label="refill", source="ehr", recorded_by="x")
        moved.step(seconds=1)
        store.record_feedback(made["auto"], rating="up", reporter="rn-1", note="good")
        store.record_feedback(made["auto"], rating="down", reporter="rn-1")
        store.record_feedback(made["auto"], rating="down")
        with pytest.raises(ReviewError):
            store.record_feedback("no-such-decision", rating="up")
        item: dict[str, Any] = {
            "outcome": "accepted",
            "accepted_suggestions": [],
            "override_reason": None,
            "outcome_timestamp": "2026-11-02T09:31:00Z",
        }
        store.record_card_feedback(
            "mendari-test/actions-mini",
            "svc",
            [{**item, "card": made["auto"]}, {**item, "card": made["visit"]}],
        )
        store.save_report(
            {
                "run": {"id": "run-1", "created_at": "2026-11-02T09:31:00+00:00"},
                "agent": {"id": "mendari-test/actions-mini", "digest": "sha256:" + "c" * 64},
                "dataset": {"name": "golden", "sha256": "d" * 64},
                "result_sha256": "e" * 64,
            },
            ledger=b"{}",
            usage={
                "judge": Metered(calls=2, priced=2, input_tokens=5, output_tokens=7, cost_usd=0.002)
            },
        )
        assert (
            store.chain_input_reads("org-a", [made["auto"], "gone", made["auto"]], reader="author")
            == 1
        )
        items = [store.get(made["auto"]), store.get(made["visit"])]
        store.reveal_inputs([i for i in items if i is not None], "rn-1")
    moved.step(seconds=1)
    return made


def operations(store: AuditStore, moved: Clock) -> None:
    for release in ("1", "1", "2"):
        store.record_deployment(
            environment="prod",
            release=release,
            agent_id="a/b",
            agent_version="1",
            agent_digest="sha256:" + "f" * 64,
            providers={"x": "y"},
        )
    store.capability_since("prod", "1.0")
    moved.step(seconds=1)
    store.capability_since("prod", "1.1")
    store._capability_since.clear()
    store.capability_since("prod", "1.0")
    store.capability_since("test", "1.0")


def keys(store: AuditStore, moved: Clock) -> None:
    """The idempotency keys' writes outside the lock, each a statement of its own."""
    keys = store.idempotency
    scope = KeyScope("org-a", "principal-2")
    for name, then in (
        ("released", "release"),
        ("partial", "partial"),
        ("forgotten", "forget"),
        ("taken", "take_over"),
    ):
        hashed = key_hash(HASH, "org-a", "principal-2", name)
        row, ours = keys.reserve(
            scope,
            hashed,
            fingerprint="f" * 64,
            route="POST /x",
            result_kind="decision",
            ids=("d-1",),
            lease_s=0.0,
        )
        assert ours
        again, ours = keys.reserve(
            scope,
            hashed,
            fingerprint="f" * 64,
            route="POST /x",
            result_kind="decision",
            ids=("d-2",),
            lease_s=30.0,
        )
        assert not ours and again.generation == row.generation
        held = Claim(
            keys=keys,
            scope=scope,
            key_hash=hashed,
            fingerprint="f" * 64,
            route="POST /x",
            result_kind="decision",
            generation=row.generation,
            owner=row.claim,
        )
        if then == "take_over":
            assert keys.release(held) is True
            assert keys.take_over(scope, hashed, lease_s=30.0) is not None
            assert keys.take_over(scope, hashed, lease_s=30.0) is None
        else:
            assert getattr(keys, then)(held) is True
            assert getattr(keys, then)(held) is False
    parts = key_hash(HASH, "org-a", "principal-2", "parts")
    keys.reserve(
        scope,
        parts,
        fingerprint="f" * 64,
        route="POST /x",
        result_kind="decisions",
        ids=("d-3",),
        lease_s=30.0,
        ttl_s=0.0,
        part_ids=("p-0", "p-1"),
    )
    moved.step(seconds=1)
    keys.reserve(
        scope,
        parts,
        fingerprint="f" * 64,
        route="POST /x",
        result_kind="decisions",
        ids=("d-4",),
        lease_s=30.0,
        ttl_s=0.0,
        part_ids=("p-2", "p-3", "p-4"),
    )
    assert store.purge_keys() == 1  # the parted key's row, past its day


def sealed_elsewhere(store: AuditStore) -> None:
    """A dataset, a connection's token and a written round's texts sealed under the old key,
    as their stores keep them, for the rotation to move."""
    from mendari import load_agent
    from mendari.core.written import WrittenStore
    from mendari.evals import resolve_dataset, written
    from mendari.providers.judge import Judge

    writer = load_agent(ROOT / "tests" / "fixtures" / "mini-agents" / "written-mini")
    run = written.run(
        Decision(writer, origin_cap=False),
        resolve_dataset(writer, "written"),
        "reply_quality",
        judge=Judge(writer, "reply_quality", mode="canned"),
    )
    WrittenStore(store).create_round(
        "org-a", writer, "reply_quality", run, sample=3, created_by="alice"
    )
    phi = store.phi
    with store._db.session(exclusive=True) as db:
        for n in range(3):
            db.all(
                "INSERT INTO store_datasets (id, org, name, agent_id, digest, sha256, cases, data, "
                "sealed, report, created_by, created_at, state) VALUES "
                "(?, 'org-a', 'set', 'a/b', 'sha256:x', 'y', 1, ?, 1, '{}', 'alice', ?, 'ready')",
                (
                    f"ds-{n}",
                    phi.seal("dataset", f"case {n}", f"ds-{n}"),
                    "2026-11-02T09:30:00+00:00",
                ),
            )
            db.all(
                "INSERT INTO agent_connections (id, org, agent_id, token, changed_by, changed_at) "
                "VALUES (?, 'org-a', ?, ?, 'alice', '2026-11-02T09:30:00+00:00')",
                (
                    f"c-{n}",
                    f"a/b{n}",
                    phi.seal("connection", f"tok{n}", f"c-{n}", "org-a", f"a/b{n}"),
                ),
            )


def retention(store: AuditStore, moved: Clock, made: dict[str, str]) -> None:
    with tenancy.acting_for("org-a"):
        found = store.get(made["visit"])
        assert found is not None
        notes = [
            e["payload"]["note_ref"]["id"]
            for e in found["events"]
            if isinstance(e["payload"].get("note_ref"), dict)
        ]
        store.erase_note(notes[0], erased_by="dpo", reason="request")
        with pytest.raises(NoteError):
            store.erase_note(notes[0], erased_by="dpo", reason="request")
        store.erase_input(made["reply"], erased_by="dpo", reason="request")
        with pytest.raises(NoteError):
            store.erase_input(made["reply"], erased_by="dpo", reason="request")
    moved.step(days=2)
    store.purge(1, source="command")
    store.purge(1, source="schedule")  # nothing left


# The database's own time (a key's lease and lifetime, ADR-0037), which no clock of the test
# moves: held as whether it is set, not its value.
DATABASE_TIMES = {"lease_until", "created_at", "expires_at"}
KEY_TABLES = {"idempotency_keys", "idempotency_parts"}


def _value(table: str, column: str, value: Any) -> Any:
    if table in KEY_TABLES and column in DATABASE_TIMES:
        return value is not None
    if isinstance(value, memoryview):
        value = bytes(value)
    return value.hex() if isinstance(value, bytes) else value


def dump(target: str) -> dict[str, list[str]]:
    """Every table's rows, each as canonical JSON, sorted: what the reference holds."""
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
        return {
            name: sorted(
                json.dumps(
                    {k: _value(name, k, v) for k, v in row.items()}, sort_keys=True, default=str
                )
                for row in db.all(f'SELECT * FROM "{name}"')
            )
            for name in sorted(names)
        }


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
def test_every_site_writes_what_it_wrote_before_batch_4(
    kind: str, tmp_path: Path, fixed: Clock, request: pytest.FixtureRequest
) -> None:
    if kind == "sqlite":
        target = str(tmp_path / "audit.db")
        scenario(target, fixed)
        found = dump(target)
    else:
        from tests.conftest import postgres_target

        with postgres_target() as target:
            scenario(target, fixed)
            found = dump(target)
    reference = REFERENCE / f"{kind}.json"
    # A `/5` writer wrote the reference; this release writes `/6` and never writes it again.
    assert os.environ.get("MENDARI_AUDIT_ROWS") != "update", (
        "the reference stays as the /5 writer wrote it"
    )
    expected = json.loads(reference.read_text(encoding="utf-8"))
    # Written at `/5`: every byte the same, but for what `/6` changes (`rows_at_six`).
    rows_at_six.compare(found, expected)


def _chained(events: list[tuple[str, dict[str, Any]]], writer: int, hasher: Any) -> list[str]:
    """`events` (`(decision_id, payload)`) chained from GENESIS by `hasher`, as rows' text."""
    prev, rows = "0" * 64, []
    for seq, (subject, payload) in enumerate(events, start=1):
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        digest = hasher(prev, subject, "decision.recorded", body, START.isoformat())
        rows.append(
            json.dumps(
                {
                    "seq": seq,
                    "decision_id": subject,
                    "event": "decision.recorded",
                    "payload": body,
                    "created_at": START.isoformat(),
                    "prev_hash": prev,
                    "hash": digest,
                    "writer": writer,
                },
                sort_keys=True,
            )
        )
        prev = digest
    return rows


def _rows_both_ways(hasher: Any) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """A decision with its record and an event after it, as `/5` wrote them with the chain's own
    hash, and as `/6` writes them with `hasher`."""
    from mendari.core.audit._base import _canonical
    from mendari.core.audit._chain import _chain_hash

    before = _canonical({"agent": {"id": "mendari-test/mini"}, "outcome": "AUTO"})
    now = _canonical(
        {
            **json.loads(before),
            "policy_replay": {"format": rows_at_six.MEMBER_FORMAT},
            "record_format": rows_at_six.RECORD_FORMAT,
        }
    )

    def rows(record: str, writer: int, chain: Any) -> dict[str, list[str]]:
        digest = rows_at_six._digest(record)
        return {
            "decisions": [json.dumps({"id": "d1", "record": record}, sort_keys=True)],
            "audit_events": _chained(
                [("d1", {"org": "o", "record_sha256": digest}), ("d1", {"org": "o"})],
                writer,
                chain,
            ),
        }

    return rows(now, 6, hasher), rows(before, 5, _chain_hash)


def test_the_rows_at_six_hold_each_event_hash_to_the_one_five_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chain's hashes are compared with the reference's, recomputed from the settled rows:
    a change to what the chain hashes, or to its links, fails though the chain verifies."""
    from mendari.core.audit._chain import _chain_hash

    found, expected = _rows_both_ways(_chain_hash)
    rows_at_six.compare(found, expected)

    def other(prev: str, subject: str, event: str, payload: str, created_at: str) -> str:
        return _chain_hash(prev, subject, event, payload, created_at + "+writer")

    # The chain hashes something else, consistently: it still verifies against itself.
    monkeypatch.setattr(rows_at_six, "_chain_hash", other, raising=False)
    found, expected = _rows_both_ways(other)
    with pytest.raises(AssertionError):
        rows_at_six.compare(found, expected)
    monkeypatch.undo()

    # A link the reference does not hold.
    found, expected = _rows_both_ways(_chain_hash)
    events = [json.loads(row) for row in found["audit_events"]]
    events[1]["prev_hash"] = "1" * 64
    found["audit_events"] = [json.dumps(row, sort_keys=True) for row in events]
    with pytest.raises(AssertionError):
        rows_at_six.compare(found, expected)
