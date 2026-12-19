# SPDX-License-Identifier: Apache-2.0
"""What revocation, expiry, logout and rotation leave of a person's and a machine's fields."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg
import pytest

from mendari import Agent, AuditStore, Decision, alerts
from mendari.core import clock, failpoints
from mendari.core.agent_store import AgentStore
from mendari.core.audit._schema import KEYS_CHAIN, SESSION_PURGE_BATCH
from mendari.core.audit._sessions import _session_key
from mendari.core.db import Insert
from mendari.core.phi import PhiPolicy, key_id
from mendari.errors import InvitationRefused
from tests.conftest import INPUT_HASH_KEY, PHI_KEY, encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.support.data_lifetime_scan import inspect_store
from tests.test_held_texts import of
from tests.test_idempotency import pooled_database
from tests.test_improvement_sources import ORG_A

START = datetime(2026, 7, 10, 12, tzinfo=UTC)
ADMIN = "synthetic-admin-sorrel"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _rows(store: AuditStore, sql: str, *params: Any) -> list[dict[str, Any]]:
    with store._db.snapshot() as db:
        return db.all(sql, params)


def _person(store: AuditStore, address: str) -> str:
    made = store.record_user(
        issuer="https://synthetic-issuer.invalid",
        subject=f"subject-{_sha(address)[:8]}",
        email=address,
        name=None,
    )
    return str(made["id"])


def test_retained_invitation_address(db_target: str) -> None:
    """An invitation ends by acceptance or revocation. Either way its row keeps the address
    until 30 days after (`test_covered_ended_address`), and who ended it for good."""
    accepted, revoked = "accepted.iris@synthetic.invalid", "revoked.sage@synthetic.invalid"
    marks = {"accepted": accepted, "revoked": revoked}

    def ended(current: AuditStore) -> None:
        rows = _rows(
            current,
            "SELECT org, roles, email, token_sha256, accepted_at, accepted_by, revoked_at, "
            "revoked_by FROM invitations ORDER BY email",
        )
        assert [(r["email"], r["token_sha256"]) for r in rows] == [
            (accepted, _sha(first["token"])),
            (revoked, _sha(second["token"])),
        ]
        assert {(r["org"], r["roles"]) for r in rows} == {(ORG_A, '["viewer"]')}
        assert rows[0]["accepted_at"] and rows[0]["accepted_by"] == user
        assert rows[0]["revoked_at"] is None and rows[0]["revoked_by"] is None
        assert rows[1]["revoked_at"] and rows[1]["revoked_by"] == ADMIN
        assert rows[1]["accepted_at"] is None and rows[1]["accepted_by"] is None
        for token, address in ((first["token"], accepted), (second["token"], revoked)):
            with pytest.raises(InvitationRefused):
                current.accept_invitation(token, user_id=user, verified_email=address)
        # The person who accepted also has a record of their own. The chain has digests alone.
        assert inspect_store(db_target, current.phi, {**marks, "actor": ADMIN}) == {
            "accepted": ["invitations.email", "users.email"],
            "revoked": ["invitations.email"],
            "actor": [
                *["audit_events.payload"] * 4,
                *["invitations.created_by"] * 2,
                "invitations.revoked_by",
                "organizations.created_by",
            ],
        }
        for token in (first["token"], second["token"]):
            assert not inspect_store(db_target, current.phi, {"token": token})
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        store.create_organization(org=ORG_A, name="Synthetic clinic", created_by=ADMIN)
        first, second = (
            store.create_invitation(org=ORG_A, email=email, roles=["viewer"], created_by=ADMIN)
            for email in (accepted, revoked)
        )
        assert inspect_store(db_target, store.phi, marks) == {
            name: ["invitations.email"] for name in marks
        }
        user = _person(store, accepted)
        store.accept_invitation(first["token"], user_id=user, verified_email=accepted)
        assert store.revoke_invitation(second["id"], org=ORG_A, revoked_by=ADMIN)
        assert store.purge(0, source="command")["inputs"] == 0
        ended(store)
    with encrypted_store(db_target) as reopened:
        ended(reopened)


def test_covered_ended_address(db_target: str, moment: Callable[[timedelta], None]) -> None:
    """30 days after it was accepted, revoked or left to expire, an invitation loses its address
    at a retention run. The person who accepted keeps the same address on their own row."""
    marks = {
        each: f"{each}.lovage@synthetic.invalid" for each in ("accepted", "revoked", "expired")
    }
    with encrypted_store(db_target) as store:
        store.create_organization(org=ORG_A, name="Synthetic clinic", created_by=ADMIN)
        made = {
            each: store.create_invitation(
                org=ORG_A, email=email, roles=["viewer"], created_by=ADMIN, days=1
            )
            for each, email in marks.items()
        }
        user = _person(store, marks["accepted"])
        store.accept_invitation(
            made["accepted"]["token"], user_id=user, verified_email=marks["accepted"]
        )
        assert store.revoke_invitation(made["revoked"]["id"], org=ORG_A, revoked_by=ADMIN)
        assert store.erase_invitation_addresses() == 0
        moment(timedelta(days=31, seconds=1))
        assert store.erase_invitation_addresses() == 3
    with encrypted_store(db_target) as reopened:
        assert inspect_store(db_target, reopened.phi, marks) == {"accepted": ["users.email"]}
        assert len(_rows(reopened, "SELECT id FROM invitations WHERE email = ''")) == 3
        assert reopened.verify(notes=True)["ok"]


def test_covered_bound_address(db_target: str) -> None:
    """Signing in binds a pending membership. The address then leaves the membership row."""
    address = "bound.fennel@synthetic.invalid"
    marks = {"address": address}
    with encrypted_store(db_target) as store:
        store.create_organization(org=ORG_A, name="Synthetic clinic", created_by=ADMIN)
        made = store.add_membership(org=ORG_A, roles=["viewer"], created_by=ADMIN, email=address)
        assert inspect_store(db_target, store.phi, marks) == {
            "address": ["memberships.pending_email"]
        }
        user = _person(store, address)
        assert [m["id"] for m in store.bind_pending(user, address)] == [made["id"]]
    with encrypted_store(db_target) as reopened:
        assert _rows(reopened, "SELECT user_id, pending_email FROM memberships") == [
            {"user_id": user, "pending_email": None}
        ]
        assert inspect_store(db_target, reopened.phi, marks) == {"address": ["users.email"]}
        assert reopened.verify(notes=True)["ok"]


def test_retained_removed_membership(db_target: str) -> None:
    """Removal ends access. Both the person's id and an unbound address stay on the rows."""
    member, pending = "member.clover@synthetic.invalid", "pending.thyme@synthetic.invalid"
    marks = {"member": member, "pending": pending}

    def removed(current: AuditStore) -> None:
        assert current.members(ORG_A) == [] and current.member_of(user) == []
        rows = _rows(
            current,
            "SELECT user_id, pending_email, roles, removed_at, removed_by FROM memberships "
            "ORDER BY user_id IS NULL",
        )
        assert [(r["user_id"], r["pending_email"]) for r in rows] == [(user, None), (None, pending)]
        assert all(r["removed_at"] and r["removed_by"] == ADMIN for r in rows)
        assert all(lifetime.parse(r["roles"]) == ["viewer"] for r in rows)
        assert inspect_store(db_target, current.phi, marks) == {
            "member": ["users.email"],
            "pending": ["memberships.pending_email"],
        }
        assert "memberships.user_id" in inspect_store(db_target, current.phi, {"id": user})["id"]
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        store.create_organization(org=ORG_A, name="Synthetic clinic", created_by=ADMIN)
        user = _person(store, member)
        for person in ({"user_id": user}, {"email": pending}):
            made = store.add_membership(org=ORG_A, roles=["viewer"], created_by=ADMIN, **person)
            assert store.remove_membership(made["id"], org=ORG_A, removed_by=ADMIN)
        removed(store)
    with encrypted_store(db_target) as reopened:
        removed(reopened)


@pytest.fixture
def moment(clock_override: Callable[..., None]) -> Callable[[timedelta], None]:
    """The engine's clock at `START` plus an interval, in every thread."""

    def at(after: timedelta) -> None:
        now = START + after
        clock_override(utc=lambda: now, monotonic=time.monotonic)

    at(timedelta())
    return at


def test_retained_api_keys(db_target: str, moment: Callable[[timedelta], None]) -> None:
    """A key stops working at its revocation or expiry. Its label, digest and scope do not go."""
    names = {"revoked": "synthetic-key-marjoram", "expired": "synthetic-key-borage"}
    scope = "system/Task.rs"

    def ended(current: AuditStore) -> None:
        assert current.api_key(revoked["key"]) is None and current.api_key(expired["key"]) is None
        status = {row["name"]: row["status"] for row in current.api_keys(ORG_A)}
        assert status == {names["revoked"]: "revoked", names["expired"]: "expired"}
        rows = _rows(
            current, "SELECT name, key_sha256, scopes, revoked_at, revoked_by FROM api_keys"
        )
        assert {(r["name"], r["key_sha256"], r["scopes"], r["revoked_by"]) for r in rows} == {
            (names["revoked"], _sha(revoked["key"]), scope, ADMIN),
            (names["expired"], _sha(expired["key"]), scope, None),
        }
        assert inspect_store(db_target, current.phi, names) == {
            name: ["api_keys.name", "audit_events.payload"] for name in names
        }
        # The secret itself was in the answer alone, never on a row.
        secrets = {"first": revoked["key"], "second": expired["key"]}
        assert not inspect_store(db_target, current.phi, secrets)
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:
        revoked, expired = (
            store.create_api_key(
                name=name, role="service", org=ORG_A, created_by=ADMIN, scopes=scope, days=1
            )
            for name in names.values()
        )
        assert store.api_key(revoked["key"]) and store.api_key(expired["key"])
        assert store.revoke_api_key(revoked["id"], ORG_A, revoked_by=ADMIN)
        moment(timedelta(days=1))
        ended(store)
        assert store.purge(0, source="command")["inputs"] == 0
    with encrypted_store(db_target) as reopened:
        ended(reopened)


def _client(store: AuditStore, name: str) -> str:
    jwk = {"kty": "EC", "crv": "P-384", "kid": "synthetic", "x": "eA", "y": "eQ"}
    made = store.register_client(
        name=name,
        role="service",
        org=ORG_A,
        created_by=ADMIN,
        scopes="system/Task.rs",
        jwks=[jwk],
    )
    return str(made["client_id"])


def test_covered_access_tokens(db_target: str, moment: Callable[[timedelta], None]) -> None:
    """Revoking a client deletes its tokens. The next issuance deletes every expired one."""
    with encrypted_store(db_target) as store:
        gone, kept = _client(store, "synthetic-gone"), _client(store, "synthetic-kept")
        first, _ = store.issue_token(gone, "system/Task.rs", 60)
        second, _ = store.issue_token(kept, "system/Task.r", 60)
        digests = {"first": _sha(first), "second": _sha(second)}
        assert inspect_store(db_target, store.phi, digests) == {
            name: ["oauth_tokens.token_sha256"] for name in digests
        }
        assert store.revoke_client(gone, ORG_A, revoked_by=ADMIN)
        assert inspect_store(db_target, store.phi, digests) == {
            "second": ["oauth_tokens.token_sha256"]
        }
        moment(timedelta(seconds=60))  # equality is expired
        third, until = store.issue_token(kept, "system/Task.s", 60)
    with encrypted_store(db_target) as reopened:
        assert not inspect_store(db_target, reopened.phi, digests)
        assert _rows(reopened, "SELECT * FROM oauth_tokens") == [
            {
                "token_sha256": _sha(third),
                "client_id": kept,
                "scope": "system/Task.s",
                "expires_at": until,
                "keys_version": 0,
            }
        ]
        assert reopened.verify(notes=True)["ok"]


@pytest.mark.parametrize("after", [timedelta(seconds=60), timedelta(days=30)])
def test_covered_expired_token(
    db_target: str, moment: Callable[[timedelta], None], after: timedelta
) -> None:
    """No later issuance. The retention sweep deletes only expired machine grants."""
    with encrypted_store(db_target) as store:
        client = _client(store, "synthetic-idle")
        secret, until = store.issue_token(client, "system/Task.rs", 60)
        other, later = store.issue_token(client, "system/Task.s", 60 * 60 * 24 * 31)
        live = {
            "token_sha256": _sha(other),
            "client_id": client,
            "scope": "system/Task.s",
            "expires_at": later,
            "keys_version": 0,
        }
        moment(timedelta(seconds=59))
        assert store.purge_access() == 0
        assert sorted(
            _rows(store, "SELECT * FROM oauth_tokens"), key=lambda r: r["expires_at"]
        ) == [
            {**live, "token_sha256": _sha(secret), "scope": "system/Task.rs", "expires_at": until},
            live,
        ]
        moment(after)
        assert store.purge_access() == 1
        assert _rows(store, "SELECT * FROM oauth_tokens") == [live]
    with encrypted_store(db_target) as reopened:
        assert reopened.access_token(secret) is None
        assert reopened.access_token(other)
        assert _rows(reopened, "SELECT * FROM oauth_tokens") == [live]
        assert not inspect_store(db_target, reopened.phi, {"token": secret, "digest": _sha(secret)})
        assert reopened.verify(notes=True)["ok"]


# Each kind with the data a holder leaves: sealed under its cookie, or clear.
HELD = {
    "pending": "synthetic-launch-anise",
    "session": "synthetic-context-basil",
    "member": "synthetic-member-cress",
    "user": "synthetic-claims-dill",
    "oidc-pending": "synthetic-state-elder",
}
CLAIMS = {"jti": "synthetic-assertion-fig", "cds-jti": "synthetic-call-gorse"}
COOKIE = "synthetic-cookie-"


def _open_sessions(store: AuditStore, seconds: int) -> dict[str, str]:
    """One live row of each kind, and the cookie that opens each sealed one."""
    until = int(clock.epoch_s()) + seconds
    for kind, mark in HELD.items():
        store.smart_put(kind, kind, {"held": {"text": mark}}, until, secret=COOKIE + kind)
    for kind, value in CLAIMS.items():
        assert store.smart_claim(kind, value, until)
        assert not store.smart_claim(kind, value, until)  # once
    return {_session_key(kind, kind): COOKIE + kind for kind in HELD}


def _kinds(store: AuditStore) -> list[str]:
    return [r["kind"] for r in _rows(store, "SELECT kind FROM smart_sessions ORDER BY kind")]


def test_covered_sessions(db_target: str, moment: Callable[[timedelta], None]) -> None:
    """Logout, a one-time take and the break-glass each delete their rows. A sweep deletes the
    claims at their expiry, never before."""
    everything = {**HELD, **CLAIMS}
    with encrypted_store(db_target) as store:
        cookies = _open_sessions(store, 60)

        def found() -> dict[str, list[str]]:
            return inspect_store(db_target, store.phi, everything, secrets=cookies)

        live = {kind: ["smart_sessions.data"] for kind in HELD}
        assert found() == live  # a claim's value is never there, only a digest of it
        with pytest.raises(ValueError, match="unreadable fixture envelope in smart_sessions"):
            inspect_store(db_target, store.phi, everything)
        for kind in ("session", "user"):
            store.smart_delete(kind, kind)
        assert store.smart_take("pending", "pending", secret=COOKIE + "pending")
        assert found() == {kind: live[kind] for kind in ("member", "oidc-pending")}
        ended = store.end_sessions("all", ended_by=ADMIN, reason="synthetic incident")
        assert ended["ended"] == 2 and found() == {}
        # The claims outlive every logout: ending one would let its assertion be used again.
        assert _kinds(store) == sorted(CLAIMS)
        assert [
            r["key_sha256"]
            for r in _rows(store, "SELECT key_sha256 FROM smart_sessions ORDER BY kind")
        ] == [_session_key(kind, CLAIMS[kind]) for kind in sorted(CLAIMS)]
        moment(timedelta(seconds=59))
        store.smart_put("later", "user", {}, int(clock.epoch_s()) + 600)
        assert _kinds(store) == ["cds-jti", "jti", "user"]
        moment(timedelta(seconds=60))
        assert store.smart_claim("jti", "synthetic-next-hazel", int(clock.epoch_s()) + 600)
        assert _kinds(store) == ["jti", "user"]
    with encrypted_store(db_target) as reopened:
        (claim,) = _rows(reopened, "SELECT key_sha256, data FROM smart_sessions WHERE kind = 'jti'")
        assert claim == {"key_sha256": _session_key("jti", "synthetic-next-hazel"), "data": "{}"}
        assert not inspect_store(db_target, reopened.phi, everything)
        assert reopened.verify(notes=True)["ok"]


@pytest.mark.parametrize("after", [timedelta(seconds=60), timedelta(days=400)])
def test_covered_idle_sessions(
    db_target: str, moment: Callable[[timedelta], None], after: timedelta
) -> None:
    """All seven kinds expire on their own clock, even if there is no later put or claim."""
    with encrypted_store(db_target) as store:
        cookies = _open_sessions(store, 60)
        expected = sorted([*HELD, *CLAIMS])
        lifetime_s = 401 * 24 * 60 * 60
        later = int(clock.epoch_s()) + lifetime_s
        store.smart_put("later", "user", {"name": "later"}, later)
        assert store.smart_claim("jti", "later", later)
        moment(timedelta(seconds=59))
        assert store.purge_access() == 0
        rows = _rows(store, "SELECT kind, expires_at FROM smart_sessions ORDER BY expires_at, kind")
        assert [(row["kind"], row["expires_at"]) for row in rows] == [
            *((kind, int(START.timestamp()) + 60) for kind in expected),
            ("jti", later),
            ("user", later),
        ]
        assert inspect_store(db_target, store.phi, {**HELD, **CLAIMS}, secrets=cookies) == {
            kind: ["smart_sessions.data"] for kind in HELD
        }
        moment(after)
        assert store.purge_access() == len(expected)
        assert _kinds(store) == ["jti", "user"]
    with encrypted_store(db_target) as reopened:
        assert _rows(
            reopened, "SELECT key_sha256, kind, expires_at FROM smart_sessions ORDER BY kind"
        ) == [
            {"key_sha256": _session_key(kind, "later"), "kind": kind, "expires_at": later}
            for kind in ("jti", "user")
        ]
        assert reopened.smart_read("later", "user") == ({"name": "later"}, later)
        assert not inspect_store(db_target, reopened.phi, {**HELD, **CLAIMS}, secrets=cookies)
        assert reopened.verify(notes=True)["ok"]


ACCESS = pytest.mark.parametrize("table", ["smart_sessions", "oauth_tokens"])


def _expired(store: AuditStore, table: str, count: int) -> list[str]:
    """`count` rows of `table` long past their expiry, oldest first: their keys."""
    keys = [_sha(f"synthetic-{i}") for i in range(count)]
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    if table == "smart_sessions":
        columns = ("key_sha256", "kind", "expires_at", "data")
        rows = tuple((key, "user", at, "{}") for at, key in enumerate(keys, 1))
    else:
        client = _client(store, "synthetic-batch")
        columns = ("token_sha256", "client_id", "scope", "expires_at", "keys_version")
        rows = tuple((key, client, "system/Task.rs", at, 0) for at, key in enumerate(keys, 1))
    with store._db.unchained() as db:
        db.commit_with([Insert(table, columns, rows)], "")
    return keys


def _left(store: AuditStore, table: str) -> list[int]:
    rows = _rows(store, f"SELECT expires_at FROM {table} ORDER BY expires_at")
    return [row["expires_at"] for row in rows]


@ACCESS
def test_a_cut_between_access_sweeps_leaves_one_batch_committed(db_target: str, table: str) -> None:
    """A retry can finish 101 rows after losing the process before the second page commits."""
    with encrypted_store(db_target) as store:
        _expired(store, table, SESSION_PURGE_BATCH + 1)
        pages = 0

        def before_commit(name: str, context: Any) -> None:
            nonlocal pages
            pages += 1
            if pages == 2:
                raise failpoints.Crash(name)

        with (
            failpoints.install({"db.commit.before": before_commit}),
            pytest.raises(failpoints.Crash),
        ):
            store.purge_access()
        assert _left(store, table) == [SESSION_PURGE_BATCH + 1]
    with encrypted_store(db_target) as reopened:
        assert reopened.purge_access() == 1
        assert _left(reopened, table) == []
        assert reopened.purge_access() == 0
        assert reopened.verify(notes=True)["ok"]


@ACCESS
def test_an_access_sweep_passes_over_held_rows_and_keeps_a_renewed_one(
    db_target: str, table: str
) -> None:
    """A row another transaction holds is never waited for. One it renews stays."""
    if not db_target.startswith("postgres"):
        pytest.skip("Postgres row locks")
    renewed = 2_000_000_000
    with encrypted_store(db_target) as store:
        _expired(store, table, 5)
        with psycopg.connect(db_target) as owner:
            owner.execute("SET lock_timeout = 1")  # the holder never waits for the sweep either
            owner.execute(f"SELECT 1 FROM {table} WHERE expires_at = 1 FOR UPDATE")
            owner.execute(f"UPDATE {table} SET expires_at = {renewed} WHERE expires_at = 2")
            assert store.purge_access() == 3
            assert _left(store, table) == [1, 2]
        assert _left(store, table) == [1, renewed]
        assert store.purge_access() == 1
        assert _left(store, table) == [renewed]


@ACCESS
def test_an_access_sweep_finishes_beside_another_purge_of_the_oldest_rows(
    db_target: str, table: str
) -> None:
    """Every sign-in deletes the oldest 100 rows itself. A sweep beside it goes on past them."""
    if not db_target.startswith("postgres"):
        pytest.skip("Postgres row locks")
    with encrypted_store(db_target) as store:
        _expired(store, table, SESSION_PURGE_BATCH * 3 + 1)
        with psycopg.connect(db_target) as sign_in:
            sign_in.execute(f"DELETE FROM {table} WHERE expires_at <= {SESSION_PURGE_BATCH}")
            assert store.purge_access() == SESSION_PURGE_BATCH * 2 + 1
        assert _left(store, table) == []


@ACCESS
def test_an_access_sweep_rechecks_a_row_renewed_after_its_page_was_chosen(
    db_target: str, table: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page's rows are locked until its delete commits, so no renewal fits in between."""
    if not db_target.startswith("postgres"):
        pytest.skip("Postgres row locks")
    refused: list[str] = []

    def renew(name: str, context: Any) -> None:
        with psycopg.connect(db_target) as other:
            try:
                other.execute("SET lock_timeout = '50ms'")
                other.execute(f"UPDATE {table} SET expires_at = 2000000000")
            except psycopg.errors.LockNotAvailable:
                refused.append(table)
                other.rollback()

    with encrypted_store(db_target) as store:
        _expired(store, table, 1)
        with failpoints.install({"db.commit.before": renew}):
            assert store.purge_access() == 1
        assert refused == [table]
        assert _left(store, table) == []


def test_the_access_and_upload_sweeps_run_through_a_transaction_pooler() -> None:
    with pooled_database() as url, encrypted_store(url) as store:
        for table in ("smart_sessions", "oauth_tokens"):
            _expired(store, table, SESSION_PURGE_BATCH + 1)
        agents = AgentStore(store)
        upload = agents.begin_upload(ORG_A, by="user:a", size=3, sha256="a" * 64)["upload"]
        agents.add_part(ORG_A, upload, 0, b"one")
        with store._db.unchained() as db:
            db.all("UPDATE store_uploads SET created_at = '2000-01-01T00:00:00+00:00'")
        assert store.purge_access() == 2 * (SESSION_PURGE_BATCH + 1)
        assert agents.purge_uploads() == 1
        for table in ("smart_sessions", "oauth_tokens", "store_uploads", "store_upload_parts"):
            assert not _rows(store, f"SELECT 1 AS n FROM {table}")
        assert store.verify(notes=True)["ok"]


def test_retained_alerts(
    db_target: str, monkeypatch: pytest.MonkeyPatch, moment: Callable[[timedelta], None]
) -> None:
    """A delivered body stays as sent. So does the code of the last failure of a spent one."""
    marks = {"delivered": "synthetic-alert-juniper", "failed": "synthetic-alert-larch"}
    answers = iter([503, 200, 400])

    def post(*args: Any, **kwargs: Any) -> httpx.Response:
        return httpx.Response(next(answers), text="synthetic-answer-mallow")

    monkeypatch.setattr(alerts, "post_within", post)
    settings = alerts.AlertSettings(webhook="https://synthetic-hook.invalid/secret-path")

    def kept(current: AuditStore) -> None:
        rows = {
            row["status"]: (row["attempts"], row["last_status"], row["last_error"])
            for row in current.alert_deliveries()
        }
        assert rows == {"delivered": (2, 200, None), "failed": (1, 400, "http_400")}
        named = _rows(current, "SELECT event, org FROM alert_deliveries")
        assert named == [{"event": "synthetic", "org": ORG_A}] * 2
        assert inspect_store(
            db_target,
            current.phi,
            {
                **marks,
                "answer": "synthetic-answer-mallow",
                "url": "secret-path",
                "code": "http_400",
            },
        ) == {
            **{name: ["alert_deliveries.body"] for name in marks},
            "code": ["alert_deliveries.last_error"],
        }
        assert current.verify(notes=True)["ok"]

    with encrypted_store(db_target) as store:

        def send(mark: str) -> None:
            alerts.send(
                settings,
                event="synthetic",
                org=ORG_A,
                alerts=[{"id": mark}],
                lines=[],
                attempts=1,
                timeout=1,
                store=store,
            )

        send(marks["delivered"])
        (first,) = store.alert_deliveries()
        assert (first["status"], first["last_error"]) == ("pending", "http_503")
        moment(timedelta(days=1))
        assert alerts.retry_due(store, settings)["delivered"] == 1
        send(marks["failed"])
        moment(timedelta(days=400))
        assert store.purge(0, source="schedule")["inputs"] == 0
        kept(store)
    with encrypted_store(db_target) as reopened:
        kept(reopened)


def test_retained_rotation_settings(db_target: str, triage_agent: Agent) -> None:
    """Rotation replaces the seals and the target. Each retired key keeps its own mark."""
    keys = [
        PHI_KEY,
        hashlib.sha256(b"synthetic-second").digest(),
        hashlib.sha256(b"third").digest(),
    ]
    ids = [key_id(key) for key in keys]
    mark = "synthetic-sealed-nettle"
    with encrypted_store(db_target) as store:
        Decision(triage_agent, store=store)(message(mark))
        (row,) = _rows(store, "SELECT ciphertext FROM decision_inputs")
        old = row["ciphertext"]
    for at in (1, 2):
        policy = PhiPolicy(
            mode="encrypt", key=keys[at], hash_key=INPUT_HASH_KEY, read_keys=(keys[at - 1],)
        )
        with AuditStore(db_target, phi=policy) as store:
            assert store.rotate_phi(to=ids[at])["inputs"] == 1
    policy = PhiPolicy(mode="encrypt", key=keys[2], hash_key=INPUT_HASH_KEY)
    with AuditStore(db_target, phi=policy) as reopened:
        assert reopened.verify(notes=True)["ok"]
        rows = _rows(reopened, "SELECT name, value FROM settings WHERE name LIKE ?", "phi_key_%")
        settings = {row["name"]: row["value"] for row in rows}
        assert settings["phi_key_target"] == ids[2]
        assert {n for n in settings if n.startswith("phi_key_retired:")} == {
            f"phi_key_retired:{each}" for each in ids[:2]
        }
        # The text opens under the last key alone. Its first seal is on no row.
        assert inspect_store(db_target, policy, {"text": mark, "old": old}) == {
            "text": ["decision_inputs.ciphertext"]
        }
        events = of(reopened, KEYS_CHAIN, "phi.rotated")
        assert [event["payload"]["to"] for event in events] == ids[1:]
