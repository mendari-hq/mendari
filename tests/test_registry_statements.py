# SPDX-License-Identifier: Apache-2.0
"""The registry's private records and the public statements of log spec §10.6."""

from __future__ import annotations

import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from mendari.core import failpoints
from mendari.core.audit import _canonical
from mendari.errors import HubError
from mendari.hub import archive, yank
from mendari.hub import registry as registry_module
from mendari.hub.registry import RegistryStore, record_event
from tests.conftest import Registry
from tests.test_hub_client import SHIPPED
from tests.test_registry_chain import NAME, NAMESPACE, TRIAGE
from tests.test_registry_claims import Claimed

PUBLIC = {"agent.published", "agent.yanked"}


def events(store: RegistryStore) -> list[tuple[str, str, dict[str, Any]]]:
    with store._db.snapshot() as db:
        return [
            (r["event"], r["subject"], json.loads(r["payload"]))
            for r in db.all("SELECT * FROM hub_events ORDER BY seq")
        ]


def statements(store: RegistryStore) -> list[tuple[str, str, dict[str, Any]]]:
    return [event for event in events(store) if event[0] in PUBLIC]


def source(store: RegistryStore, table: str, version: str) -> str:
    with store._db.snapshot() as db:
        (row,) = db.all(f"SELECT * FROM {table} WHERE version = ?", (version,))
    return hashlib.sha256(_canonical(row).encode()).hexdigest()


def recall_of(registry: Registry) -> dict[str, Any]:
    found = registry.operator.version(NAMESPACE, NAME, TRIAGE.version)
    _, key = registry.fixture_publisher()
    return dict(
        yank.sign(
            agent=TRIAGE.id,
            version=TRIAGE.version,
            digest=TRIAGE.digest,
            archive_sha256=found["archive_sha256"],
            reason="private reason",
            severity="high",
            signer="publisher",
            key=key,
            key_id=found["key_id"],
        )
    )


@pytest.mark.parametrize("recall", [False, True])
def test_listed_versions_withdraw_exactly_once(registry: Registry, recall: bool) -> None:
    store = registry.operator
    made = registry.publish()
    assert made.status_code == 201, made.text
    version = TRIAGE.version
    subject = f"{TRIAGE.id}@{version}"
    record = recall_of(registry)
    if recall:
        store.recall(NAMESPACE, NAME, version, record, by="private actor")
    store.delete(NAMESPACE, NAME, version, reason="private deletion", by="private reviewer")
    before = events(store)
    with pytest.raises(HubError) as refused:
        store.recall(NAMESPACE, NAME, version, record, by="too late")
    assert refused.value.status == 409 and events(store) == before
    assert statements(store) == [
        (
            "agent.published",
            subject,
            {
                "agent": TRIAGE.id,
                "version": version,
                "digest": TRIAGE.digest,
                "archive_sha256": made.json()["archive_sha256"],
                "source_sha256": source(store, "hub_versions", version),
            },
        ),
        (
            "agent.yanked",
            subject,
            {
                "agent": TRIAGE.id,
                "version": version,
                "cause": "yank" if recall else "delete",
                "source_sha256": source(store, "hub_yanks" if recall else "hub_deletions", version),
            },
        ),
    ]
    private = {kind: payload for kind, _, payload in before if kind not in PUBLIC}
    assert private["agent.submitted"]["row"]["kind"] == "versions"
    assert private["agent.submitted"]["by"].startswith("token:")
    assert private["agent.deleted"]["by"] == "private reviewer"
    if recall:
        assert private["agent.recalled"]["by"] == "private actor"
        assert private["agent.recalled"]["reason"] == "private reason"
        assert private["agent.recalled"]["row"]["kind"] == "yanks"
    assert store.verify()["ok"]


@pytest.mark.parametrize("approve", [False, True])
def test_only_approval_discloses_the_versions_and_their_withdrawals(
    registry: Registry, db_target: str, tmp_path: Path, approve: bool
) -> None:
    store = registry.operator
    claim = Claimed(registry, db_target, tmp_path)
    claim.publish()
    claim.recall()
    claim.publish("2.3.4")
    store.delete("acme", "inbox", "2.3.4", reason="removed", by="reviewer")
    assert not statements(store)
    store.decide_claim("acme", approve=approve, by="reviewer")
    if approve:
        assert {(kind, subject) for kind, subject, _ in statements(store)} == {
            ("agent.published", f"acme/inbox@{SHIPPED}"),
            ("agent.yanked", f"acme/inbox@{SHIPPED}"),
            ("agent.yanked", "acme/inbox@2.3.4"),
        }
        assert len(statements(store)) == 3
        for kind, _, payload in statements(store):
            table = (
                "hub_versions"
                if kind == "agent.published"
                else ("hub_yanks" if payload["cause"] == "yank" else "hub_deletions")
            )
            assert payload["source_sha256"] == source(store, table, payload["version"])
            assert not set(payload) & {"row", "by", "org", "listed", "reason", "key_id"}
    else:
        assert statements(store) == []
    assert store.verify()["ok"]


@pytest.mark.parametrize("first", ["approve", "withdraw"])
@pytest.mark.parametrize("withdraw", ["recall", "delete"])
def test_approval_and_withdrawal_share_one_order(
    registry: Registry, db_target: str, tmp_path: Path, first: str, withdraw: str
) -> None:
    """Hold the first writer at commit while the other is already trying to take its lock."""
    store = registry.operator
    claim = Claimed(registry, db_target, tmp_path)
    made = claim.publish()
    if withdraw == "delete":
        claim.publish("2.3.4")  # still a live version to approve
    record = yank.sign(
        agent="acme/inbox",
        version=SHIPPED,
        digest=made["digest"],
        archive_sha256=made["archive_sha256"],
        reason="withdrawn",
        severity="high",
        signer="publisher",
        key=claim.key,
        key_id=made["key_id"],
    )
    held, second, release = threading.Event(), threading.Event(), threading.Event()

    writing = False

    def opening(name: str, context: Any) -> None:
        nonlocal writing
        writing = context["lock"]

    def hold(name: str, context: Any) -> None:
        if writing:
            held.set()
            assert release.wait(10)

    def started(name: str, context: Any) -> None:
        if context.get("lock"):
            second.set()

    def write(action: str) -> None:
        points = (
            {"db.commit.before": hold, "db.session.open": opening}
            if action == first
            else {"db.session.open": started}
        )
        with failpoints.install(points):
            if action == "approve":
                store.decide_claim("acme", approve=True, by="reviewer")
            elif withdraw == "recall":
                store.recall("acme", "inbox", SHIPPED, record, by="publisher")
            else:
                store.delete("acme", "inbox", SHIPPED, reason="removed", by="reviewer")

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(write, first)
        try:
            assert held.wait(10)
            two = pool.submit(write, "withdraw" if first == "approve" else "approve")
            assert second.wait(10)
        finally:
            release.set()
        one.result(timeout=10)
        two.result(timeout=10)
    public = [kind for kind, subject, _ in statements(store) if subject == f"acme/inbox@{SHIPPED}"]
    unless_deleted = [] if withdraw == "delete" and first == "withdraw" else ["agent.published"]
    assert public == [*unless_deleted, "agent.yanked"]
    assert store.verify()["ok"]


def test_deletion_during_recall_is_seen_again_under_the_lock(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert registry.publish().status_code == 201
    store = registry.operator
    record = recall_of(registry)
    check = yank.problem

    def checked(*args: Any, **kwargs: Any) -> str | None:
        store.delete(NAMESPACE, NAME, TRIAGE.version, by="reviewer", reason="withdrawn")
        return check(*args, **kwargs)

    monkeypatch.setattr(yank, "problem", checked)
    with pytest.raises(HubError) as refused:
        store.recall(NAMESPACE, NAME, TRIAGE.version, record, by="publisher")
    assert refused.value.status == 409
    assert [e[2]["cause"] for e in statements(store) if e[0] == "agent.yanked"] == ["delete"]
    assert "agent.recalled" not in [kind for kind, _, _ in events(store)]
    assert store.verify()["ok"]


def test_revocation_during_signature_check_precedes_the_recall(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert registry.publish().status_code == 201
    record = recall_of(registry)
    store = registry.operator
    original = yank.problem

    def checked(*args: Any, **kwargs: Any) -> str | None:
        store.revoke_key(NAMESPACE, record["key_id"], by="operator", reason="rotated")
        return original(*args, **kwargs)

    monkeypatch.setattr(yank, "problem", checked)
    with pytest.raises(HubError, match="key"):
        store.recall(NAMESPACE, NAME, TRIAGE.version, record, by="publisher")
    assert [item[0] for item in events(store)][-1] == "key.revoked"
    assert store.recalled() == [] and store.verify()["ok"]


@pytest.mark.parametrize("operation", ["publish", "delete", "recall", "approve"])
def test_a_failed_statement_rolls_back_its_private_write(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    store = registry.operator
    if operation == "approve":
        Claimed(registry, db_target, tmp_path).publish()
    elif operation == "publish":
        registry.fixture_publisher()
    else:
        assert registry.publish().status_code == 201
    before = events(store)
    original = registry_module.record_event

    def fail(db: Any, event: str, *args: Any, **kwargs: Any) -> None:
        original(db, event, *args, **kwargs)
        if event in PUBLIC:
            raise HubError("injected statement failure")

    monkeypatch.setattr(registry_module, "record_event", fail)
    with pytest.raises(HubError, match="injected"):
        if operation == "publish":
            _, key = registry.fixture_publisher()
            store.publish(NAMESPACE, NAME, TRIAGE.version, archive.build(TRIAGE, key))
        elif operation == "approve":
            store.decide_claim("acme", approve=True, by="reviewer")
        elif operation == "delete":
            store.delete(NAMESPACE, NAME, TRIAGE.version, by="reviewer", reason="removed")
        else:
            store.recall(NAMESPACE, NAME, TRIAGE.version, recall_of(registry), by="publisher")
    assert events(store) == before and store.verify()["ok"]
    if operation == "approve":
        assert store.claims()[0]["status"] == "pending"


@pytest.mark.parametrize(
    "event",
    [
        "agent.submitted",
        "agent.published",
        "agent.recalled",
        "agent.yanked",
        "agent.accepted",
        "agent.deleted",
        "agent.reviewed",
        "report.shared",
        "site.ticket_issued",
        "evaluation.published",
        "evaluation.superseded",
    ],
)
def test_no_write_can_chain_an_invalid_version(db_target: str, event: str) -> None:
    with RegistryStore(db_target) as store:
        for agent, version in [
            ("acme/inbox", "\u0661.0.0"),
            ("acme/inbox", "1.0.0\n"),
            ("acme/inbox", "1.0.0+" + "v" * 59),
            ("acme/inbox", "1.0.0-rc+1"),
            ("Acme/inbox", "1.0.0"),
            ("acme/-inbox", "1.0.0"),
            ("acme/inbox", "1.0.0\x1f"),
            ("acme/" + "a" * 64, "1.0.0"),
        ]:
            subject = "site:123" if event == "site.ticket_issued" else f"{agent}@{version}"
            payload = (
                {} if event == "evaluation.superseded" else {"agent": agent, "version": version}
            )
            with pytest.raises(HubError, match="version"), store._db.session(exclusive=True) as db:
                record_event(db, event, subject, payload)
        assert store.head()["events"] == 0


def test_invalid_store_writes_refuse_before_accepting_an_archive_or_looking_up_the_version(
    registry: Registry,
) -> None:
    store = registry.operator
    before = events(store)
    invalid = (NAMESPACE, NAME, "\u0661.2.3")
    with pytest.raises(HubError, match="version"):
        store.publish(*invalid, b"invalid")
    with pytest.raises(HubError, match="version"):
        store.delete(*invalid, reason="gone", by="operator")
    with pytest.raises(HubError, match="version"):
        store.review(*invalid, risk_level=1, reviewer="reviewer", note="checked")
    with pytest.raises(HubError, match="version"):
        store.recall(*invalid, {}, by="publisher")
    with pytest.raises(HubError, match="version"):
        store.recall_as_registry(*invalid, by="operator", severity="high", reason="gone")
    assert events(store) == before


@pytest.mark.parametrize("kind", ["agent.published", "agent.yanked"])
def test_a_public_event_cannot_add_private_fields_or_row_evidence(
    db_target: str, kind: str
) -> None:
    subject = "acme/inbox@1.2.3"
    fields = {"agent": "acme/inbox", "version": "1.2.3", "source_sha256": "1" * 64}
    if kind == "agent.published":
        fields.update(digest="sha256:" + "3" * 64, archive_sha256="4" * 64)
        wrong = {"digest": "private text"}
    else:
        fields.update(cause="delete")
        wrong = {"cause": "other"}
    with RegistryStore(db_target) as store:
        extra: dict[str, Any]
        for extra in (
            {"row": {}},
            {"by": "someone"},
            {"source_sha256": 1},
            wrong,
            {"agent": "someone/else"},
            {"version": "1.2.4"},
        ):
            with pytest.raises(HubError), store._db.session(exclusive=True) as db:
                record_event(db, kind, subject, {**fields, **extra})
        assert store.head()["events"] == 0


@pytest.mark.parametrize("kind", ["agent.published", "agent.yanked"])
def test_the_database_refuses_a_second_public_statement_for_the_same_version(
    registry: Registry, kind: str
) -> None:
    """One duplicate withdrawal would make every future head unverifiable (§10.6).
    Even a writer that missed the state check must not be able to commit it."""
    from tests.test_registry_chain import _refused_by_the_database

    assert registry.publish().status_code == 201
    store = registry.operator
    store.delete(NAMESPACE, NAME, TRIAGE.version, reason="removed", by="operator")
    before = store.head()
    with pytest.raises(_refused_by_the_database()), store._db.session(exclusive=True) as db:
        db.all(
            "INSERT INTO hub_events (subject, event, payload, created_at, prev_hash, hash, writer) "
            "SELECT subject, event, payload, created_at, ?, ?, writer FROM hub_events "
            "WHERE event = ?",
            (before["head"], "f" * 64, kind),
        )
    assert store.head() == before and store.verify()["ok"]


def test_no_ticket_or_report_can_carry_a_version_other_than_its_rows(
    registry: Registry,
) -> None:
    store = registry.operator
    before = events(store)
    with pytest.raises(HubError, match="version"), store._db.session(exclusive=True) as db:
        record_event(db, "site.ticket_issued", "site:1", {"agent": "acme/name", "version": 1})
    with pytest.raises(HubError, match="version"), store._db.session(exclusive=True) as db:
        report = dict.fromkeys(registry_module.COLUMNS["hub_site_reports"], "synthetic")
        report.update(namespace="acme", name="name", version="2.0.0")
        record_event(
            db,
            "report.shared",
            "acme/name@1.0.0",
            {"agent": "acme/name", "version": "1.0.0"},
            stored=("site_reports", report),
        )
    with pytest.raises(HubError, match="version"), store._db.session(exclusive=True) as db:
        ticket = dict.fromkeys(registry_module.COLUMNS["hub_tickets"], "synthetic")
        ticket.update(namespace="acme", name="name", version="\u0661.0.0")
        record_event(db, "site.ticket_withdrawn", "site:1", {}, stored=("tickets", ticket))
    assert events(store) == before


def test_an_invalid_claim_name_cannot_widen_an_approval_read(registry: Registry) -> None:
    with pytest.raises(HubError, match="no claim"):
        registry.operator.decide_claim("%", approve=True, by="reviewer")
