# SPDX-License-Identifier: Apache-2.0
"""People, organizations and memberships (memberships mode): invitations, requests to join,
the owner's bootstrap and the first administrator."""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any, Literal

from mendari.core import accounts
from mendari.core.audit._base import _key, _later, _now, _sha
from mendari.core.audit._replay import _Replays
from mendari.core.audit._schema import FIRST_ADMIN, FIRST_ADMIN_BY
from mendari.core.db import Insert, Read, Update, Write
from mendari.core.db import Session as _Session
from mendari.core.idempotency import PERSON_SCOPE, KeyRow, Replay, claimed, commit_reserved
from mendari.errors import InvitationRefused
from mendari.log_format import event_hash

# The tables whose live rows make an organization known without a record of its own (before
# memberships mode), each with what makes a row live: the smallest first, `decisions` last (no
# index leads with its `org`). Holds name an organization too, but never make it known: a hold
# on a mistyped id would otherwise make the id known.
_NAMING_ORGS = (
    ("api_keys", "revoked_at IS NULL"),
    ("oauth_clients", "revoked_at IS NULL"),
    ("governance_approvals", "revoked_at IS NULL"),
    ("registry_approvals", "revoked_at IS NULL"),
    ("eval_reports", "1 = 1"),
    ("decisions", "1 = 1"),
)
_HOLDS = ("automation_holds", "lifted_at IS NULL")

# Each table's row as a converted site writes it (ADR-0038), its columns in order.
USER_COLUMNS = ("id", "issuer", "subject", "email", "name", "created_at", "last_sign_in_at")
ORG_COLUMNS = ("id", "name", "created_by", "created_at")
MEMBERSHIP_COLUMNS = ("id", "org", "user_id", "pending_email", "roles", "created_by", "created_at")
MEMBERSHIP_ROW = (*MEMBERSHIP_COLUMNS, "removed_at", "removed_by")  # the whole row, as stored
INVITATION_COLUMNS = (
    "id",
    "token_sha256",
    "org",
    "email",
    "roles",
    "created_by",
    "created_at",
    "expires_at",
)
REQUEST_COLUMNS = ("id", "user_id", "org", "created_at")
# What handling a request to join sets on it, in order after its id.
_HANDLED = ("handled_at", "handled_by", "outcome")

# The openings' reads, each keyed by the request's own ids.
_ORG = "SELECT id FROM organizations WHERE id = ?"
_USER = "SELECT id FROM users WHERE id = ?"
# A membership of an organization in force, with its person's recorded address (`user_email`).
_MEMBERSHIP = (
    "SELECT m.*, u.email AS user_email FROM memberships m LEFT JOIN users u ON u.id = m.user_id "
    "WHERE m.id = ? AND m.org = ? AND m.removed_at IS NULL"
)
# An organization's memberships in force bound to a person: who can act for it.
_ACTING = (
    "SELECT id, user_id, roles FROM memberships WHERE org = ? AND removed_at IS NULL "
    "AND user_id IS NOT NULL"
)
# An organization's open invitations made out to a membership's address (its person's recorded
# one, or the pending membership's), in the order they were made.
_INVITED_MEMBER = (
    "SELECT i.id, i.created_at FROM invitations i WHERE i.org = ? AND i.accepted_at IS NULL "
    "AND i.revoked_at IS NULL AND i.email = (SELECT COALESCE(m.pending_email, u.email) "
    "FROM memberships m LEFT JOIN users u ON u.id = m.user_id "
    "WHERE m.id = ? AND m.org = ? AND m.removed_at IS NULL) ORDER BY i.created_at, i.id"
)
# A value an opening's read compares with: SQL that gives it (a `?`, or a keyed subquery), and
# its parameters.
_Expr = tuple[str, tuple[Any, ...]]


class _Accounts(_Replays):
    # -- people, organizations and memberships (LP-12, ADR-0008) --------------------------------
    # Memberships mode reads these; claims mode never does. Each write chains an event of ids and
    # digests only (an e-mail address as `accounts.email_digest`, an organization's name as a
    # digest). The command line (`mendari access`) and, from LP-12e on, the server write them.

    def record_user(
        self, *, issuer: str, subject: str, email: str | None, name: str | None
    ) -> dict[str, Any]:
        """The person signing in, recorded the first time (`user.recorded`) and kept current:
        `email` only when the identity provider verified it. Only a first record takes the
        chain's lock, and under it a person's row is only ever inserted: keeping one current
        is an update outside it, which no write under the lock waits for (`users`, W's (a))."""
        user_id = accounts.person_id(issuer, subject)
        try:  # one no invitation can name (not ASCII) is kept as none: they still sign in
            address = accounts.normalise_email(email) if email else None
        except ValueError:
            address = None
        now = _now()
        kept = self._kept_current(user_id, address, name, now)
        if kept is not None:
            return kept
        # Whether another sign-in recorded them meanwhile, in the opening; their record and
        # its event in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=[Read(_USER, (user_id,))]) as db:
            if not db.found[0]:
                made = self._user_made(
                    db,
                    user_id=user_id,
                    issuer=issuer,
                    subject=subject,
                    email=address,
                    name=name,
                    signed_in=now,
                )
                db.commit_with([made], "")
                return dict(zip(USER_COLUMNS, made.rows[0], strict=True))
        # Recorded by another sign-in since: kept current as any record is, outside the lock.
        return self._kept_current(user_id, address, name, now) or {}

    def _kept_current(
        self, user_id: str, email: str | None, name: str | None, now: str
    ) -> dict[str, Any] | None:
        """A recorded person's row kept current at a sign-in, outside the chain's lock: the row
        as it is now, or None for a person with no record."""
        with self._db.session(exclusive=False) as db:
            kept = db.all(
                "UPDATE users SET email = ?, name = ?, last_sign_in_at = ? WHERE id = ? "
                "RETURNING *",
                (email, name, now, user_id),
            )
        return dict(kept[0]) if kept else None

    def _user_made(
        self,
        db: _Session,
        *,
        user_id: str,
        issuer: str,
        subject: str,
        email: str | None,
        name: str | None,
        signed_in: str | None,
    ) -> Insert:
        """A person's first record (`user.recorded`, chained in `db`), and its row's write."""
        try:
            address = accounts.normalise_email(email) if email else None
        except ValueError:
            address = None
        row = (user_id, issuer, subject, address, name, _now(), signed_in)
        self._append(db, user_id, "user.recorded", {"user": user_id})
        return Insert("users", USER_COLUMNS, (row,))

    def user(self, user_id: str) -> dict[str, Any] | None:
        with self._db.session(exclusive=False) as db:
            row = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        return None if row is None else dict(row)

    def create_organization(self, *, org: str, name: str, created_by: str) -> dict[str, Any]:
        """A new organization's record (`organization.created`). `default` is the owner's,
        created by `bootstrap` only."""
        accounts.check_org_id(org)
        if org == accounts.RESERVED_ORG:
            raise ValueError(
                f"{org!r} is reserved for the owner's data: `mendari access bootstrap`"
            )
        return self._organization(org=org, name=name, created_by=created_by)

    def _organization(self, *, org: str, name: str, created_by: str) -> dict[str, Any]:
        """An organization's record, whatever its id (`default`'s included): whether it has one
        in the opening; the record and its event in one write sent with its COMMIT
        (ADR-0038)."""
        with self._db.session(exclusive=True, reads=[Read(_ORG, (org,))]) as db:
            created, made = self._organization_made(
                db, org=org, name=name, created_by=created_by, exists=bool(db.found[0])
            )
            db.commit_with([made], "")
        return created

    def _organization_made(
        self, db: _Session, *, org: str, name: str, created_by: str, exists: bool
    ) -> tuple[dict[str, Any], Insert]:
        """An organization's record (`organization.created`, chained in `db`) and its row's
        write; refused for a name out of bounds, or an organization that has one (`exists`, as
        the opening read)."""
        name = name.strip()
        if not name or len(name) > 200:
            raise ValueError("an organization's name is 1 to 200 characters")
        if exists:
            raise ValueError(f"organization {org!r} already exists")
        created = {"id": org, "name": name, "created_by": created_by, "created_at": _now()}
        self._append(
            db,
            f"org:{org}",
            "organization.created",
            {
                "id": org,
                "org": org,
                "name_digest": accounts.name_digest(name),
                "created_by": created_by,
            },
        )
        return created, Insert("organizations", ORG_COLUMNS, (tuple(created.values()),))

    def organizations(self) -> list[dict[str, Any]]:
        """Every organization's record."""
        with self._db.session(exclusive=False) as db:
            return [dict(r) for r in db.all("SELECT * FROM organizations ORDER BY id")]

    def organization(self, org: str) -> dict[str, Any] | None:
        with self._db.session(exclusive=False) as db:
            row = db.one("SELECT * FROM organizations WHERE id = ?", (org,))
        return None if row is None else dict(row)

    def memberships(
        self, *, org: str | None = None, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """The memberships in force (of `org`, or `user_id`'s), oldest first, roles as lists."""
        where, params = ["removed_at IS NULL"], []
        if org is not None:
            where.append("org = ?")
            params.append(org)
        if user_id is not None:
            where.append("user_id = ?")
            params.append(user_id)
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                f"SELECT * FROM memberships WHERE {' AND '.join(where)} ORDER BY created_at, id",
                params,
            )
        return [_membership(r) for r in rows]

    def membership_in_force(self, user_id: str, org: str) -> dict[str, Any] | None:
        """`user_id`'s membership of `org` in force, as it is now (one indexed read, nothing
        cached): what a memberships-mode request acts with (server/auth.py)."""
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT * FROM memberships WHERE org = ? AND user_id = ? AND removed_at IS NULL",
                (org, user_id),
            )
        return None if row is None else _membership(row)

    def member_of(self, user_id: str) -> list[dict[str, Any]]:
        """The organizations `user_id` holds a membership of in force, each with its name and
        the roles held: theirs only, never anyone else's or every organization's."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT m.org, o.name, m.roles FROM memberships m "
                "LEFT JOIN organizations o ON o.id = m.org "
                "WHERE m.user_id = ? AND m.removed_at IS NULL ORDER BY m.org",
                (user_id,),
            )
        return [
            {"org": r["org"], "name": r["name"] or r["org"], "roles": json.loads(r["roles"])}
            for r in rows
        ]

    def members(self, org: str) -> list[dict[str, Any]]:
        """`org`'s memberships in force, oldest first, each with its person's name and verified
        address (or, pending, the address it waits for: `pending`), for its administrators."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT m.id, m.user_id, m.roles, m.created_by, m.created_at, u.name, "
                "COALESCE(u.email, m.pending_email) AS email FROM memberships m "
                "LEFT JOIN users u ON u.id = m.user_id "
                "WHERE m.org = ? AND m.removed_at IS NULL ORDER BY m.created_at, m.id",
                (org,),
            )
        return [
            {
                "id": r["id"],
                "user_id": r["user_id"],
                "name": r["name"],
                "email": r["email"],
                "pending": r["user_id"] is None,
                "roles": json.loads(r["roles"]),
                "created_by": r["created_by"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def pending_for(self, email: str) -> bool:
        """Whether a membership waits for whoever signs in with `email` verified."""
        address = accounts.normalise_email(email)
        with self._db.session(exclusive=False) as db:
            return (
                db.one(
                    "SELECT id FROM memberships WHERE pending_email = ? AND user_id IS NULL "
                    "AND removed_at IS NULL",
                    (address,),
                )
                is not None
            )

    def add_membership(
        self,
        *,
        org: str,
        roles: Sequence[str],
        created_by: str,
        user_id: str | None = None,
        email: str | None = None,
    ) -> dict[str, Any]:
        """A membership of `org` for a recorded person (`user_id`) or, pending until they sign
        in with it verified, for an e-mail address (`membership.created`)."""
        reads = _membership_reads(_named(org), _given(user_id), _address(email))
        # What the membership depends on in the opening; it, and the person's open request to
        # join closed, in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            membership, writes = self._membership_made(
                db,
                _Found(db.found),
                org=org,
                roles=roles,
                created_by=created_by,
                user_id=user_id,
                email=email,
            )
            db.commit_with(writes, "")
        return membership

    def _membership_made(
        self,
        db: _Session,
        found: _Found,
        *,
        org: str,
        roles: Sequence[str],
        created_by: str,
        user_id: str | None = None,
        email: str | None = None,
        handled: str | None = None,
    ) -> tuple[dict[str, Any], list[Write]]:
        """A membership (`membership.created`, chained in `db`) from what the opening read of
        it (`found`, `_membership_reads`' rows), refused as it always was; and, for a person,
        their open request to join `org` closed (`_settled`; but `handled`, a request the
        caller closes itself). Its writes."""
        if (user_id is None) == (email is None):
            raise ValueError("a membership is a person's or a pending e-mail address's")
        chosen = accounts.check_roles(roles)
        if not found.org:
            raise ValueError(f"no organization {org!r}")
        address = None if email is None else accounts.normalise_email(email)
        if user_id is not None:
            if not found.user:
                raise ValueError("no such person")
            taken = found.member
        else:
            taken = found.pending
        if taken:
            raise accounts.MembershipRefused(f"already a member of {org!r}", "member")
        membership = {
            "id": secrets.token_hex(8),
            "org": org,
            "user_id": user_id,
            "pending_email": address,
            "roles": chosen,
            "created_by": created_by,
            "created_at": _now(),
        }
        row = (
            membership["id"],
            org,
            user_id,
            address,
            json.dumps(chosen),
            created_by,
            membership["created_at"],
        )
        writes: list[Write] = [Insert("memberships", MEMBERSHIP_COLUMNS, (row,))]
        who = (
            {"user": user_id}
            if user_id
            else {"email_digest": accounts.email_digest(self.phi, address or "")}
        )
        self._append(
            db,
            f"membership:{membership['id']}",
            "membership.created",
            {"id": membership["id"], "org": org, **who, "roles": chosen, "created_by": created_by},
        )
        if user_id is not None:
            requests = [row for row in found.requests if row["id"] != handled]
            settled = self._settled(db, requests, org=org, membership_id=str(membership["id"]))
            if settled:
                writes.append(Update("access_requests", ("id",), _HANDLED, tuple(settled)))
        return membership, writes

    def _settled(
        self, db: _Session, requests: Sequence[Mapping[str, Any]], *, org: str, membership_id: str
    ) -> list[tuple[Any, ...]]:
        """A person's open requests to join `org` (as the opening read them), closed now that
        they hold a membership of it some other way (`access.handled`, outcome `joined`, handled
        by that membership, chained in `db`): no administrator is left to grant one into a
        conflict, and it no longer counts against the person's open requests. Each request's
        key and its values of `_HANDLED`, for the caller's update."""
        at, by = _now(), f"membership:{membership_id}"
        for row in requests:
            self._append(
                db,
                f"access:{row['id']}",
                "access.handled",
                {"id": row["id"], "org": org, "outcome": "joined", "handled_by": by},
            )
        return [(row["id"], at, by, "joined") for row in requests]

    def set_membership_roles(
        self, membership_id: str, roles: Sequence[str], *, org: str, changed_by: str
    ) -> dict[str, Any]:
        """Change a membership of `org`'s roles (`membership.roles_changed`); never leaving
        `org` without an administrator. `accounts.MembershipRefused` (a `ValueError`) for one not
        in force (`no_membership`) or the last administrator's (`last_admin`)."""
        chosen = accounts.check_roles(roles)
        claim = self.keyed("set_membership_roles")
        reads = [
            Read(_MEMBERSHIP, (membership_id, org)),
            Read(_ACTING, (org,)),
            *self.key_reads(claim),
        ]
        # The membership and who else administers `org` in the opening; the change and its
        # event in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            found, acting = db.found[:2]
            row = _membership_row(found)
            previous = json.loads(row["roles"])
            if accounts.ADMIN in previous and accounts.ADMIN not in chosen:
                _keep_an_admin(org, row, acting)
            roles_set = ((membership_id, json.dumps(chosen)),)
            changed = Update("memberships", ("id",), ("roles",), roles_set)
            payload = {
                "id": membership_id,
                "org": org,
                "roles": chosen,
                "previous": previous,
                "changed_by": changed_by,
            }
            (event,) = self._append_many(
                db, "membership.roles_changed", [(f"membership:{membership_id}", payload)]
            )
            answer = _membership({**_columns(row, MEMBERSHIP_ROW), "roles": json.dumps(chosen)})
            digests = self._role_bindings(answer) if claim is not None else ()
            self.commit_event(db, claim, event, [changed], digests=digests)
        return answer

    def _role_bindings(self, body: Mapping[str, Any]) -> tuple[str, str]:
        """Bind creation facts separately from the person who can later claim a pending seat."""
        address = body["pending_email"]
        return (
            _sha([body["id"], body["org"], body["created_at"], body["created_by"]]),
            _sha(
                [
                    body["id"],
                    body["user_id"],
                    accounts.email_digest(self.phi, address) if address else None,
                ]
            ),
        )

    def replay_roles(self, key: KeyRow, review_org: str | None) -> Replay | None:
        """Never disclose a new user's identity through an old pending membership."""
        if len(key.ids) != 5:
            return None
        event = self.replay_event(
            key.ids[:3], "membership.roles_changed", key.org, administrative=True
        )
        if event is None:
            return None
        original = event["payload"]
        if key.ids[0] != f"membership:{original['id']}":
            return None
        if key.org != review_org and set(original["roles"]) & set(accounts.REVIEW_ORG_ONLY):
            return None
        with self._db.snapshot() as db:
            row = db.one(
                "SELECT id,org,created_at,created_by,user_id,pending_email FROM memberships "
                "WHERE id = ? AND org = ?",
                (original["id"], key.org),
            )
        if not row:
            return None
        created, person = self._role_bindings(row)
        if created != key.ids[3]:
            return None
        body = {**row, "roles": original["roles"], "removed_at": None, "removed_by": None}
        if person != key.ids[4]:
            del body["user_id"], body["pending_email"]
            return Replay(body, unavailable={"user_id": "not_kept", "pending_email": "not_kept"})
        return Replay(body)

    def remove_membership(self, membership_id: str, *, org: str, removed_by: str) -> bool:
        """End a membership of `org` (`membership.removed`); never its last administrator's
        (`accounts.MembershipRefused`, `last_admin`). False for one not in force. The open
        invitations of `org` made out to that person's address (recorded, or the pending
        membership's) are revoked with it
        (`invitation.revoked`, by `removed_by`), so no link left open earlier (one they could not
        accept while a member) lets them back in; the invitations, keys and clients they made
        stay as they were."""
        claim = self.keyed("remove_membership")
        reads = [
            Read(_MEMBERSHIP, (membership_id, org)),
            Read(_ACTING, (org,)),
            Read(_INVITED_MEMBER, (org, membership_id, org)),
            *self.key_reads(claim),
        ]
        # The membership, who else administers `org` and the open invitations to its address
        # in the opening; its end, theirs and their events in one write sent with its COMMIT
        # (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            found, acting, invited = db.found[:3]
            try:
                row = _membership_row(found)
            except ValueError:
                return False
            if accounts.ADMIN in json.loads(row["roles"]):
                _keep_an_admin(org, row, acting)
            now = _now()
            ended = ((membership_id, now, removed_by),)
            writes: list[Write] = [
                Update("memberships", ("id",), ("removed_at", "removed_by"), ended)
            ]
            ended_member = {"id": membership_id, "org": org, "removed_by": removed_by}
            (event,) = self._append_many(
                db, "membership.removed", [(f"membership:{membership_id}", ended_member)]
            )
            address = row["pending_email"] if row["user_id"] is None else row["user_email"]
            if address:
                revoked = self._invitations_revoked(db, invited, org=org, by=removed_by)
                if revoked:
                    writes.append(revoked)
            self.commit_event(db, claim, event, writes)
        return True

    def _invitations_revoked(
        self, db: _Session, invited: Sequence[Mapping[str, Any]], *, org: str, by: str
    ) -> Update | None:
        """`org`'s open invitations made out to an address (a person's recorded verified one,
        or a pending membership's), as the opening read them (`invited`), revoked
        (`invitation.revoked` each, chained in `db`, as `revoke_invitation` chains it): their
        update, None for none."""
        at = _now()
        for invitation in invited:
            self._append(
                db,
                f"invitation:{invitation['id']}",
                "invitation.revoked",
                {"id": invitation["id"], "org": org, "revoked_by": by},
            )
        rows = tuple((invitation["id"], at, by) for invitation in invited)
        return Update("invitations", ("id",), ("revoked_at", "revoked_by"), rows) if rows else None

    def bind_pending(self, user_id: str, email: str) -> list[dict[str, Any]]:
        """The pending memberships for `email` (verified by the identity provider at this
        sign-in) made `user_id`'s (`membership.bound`, and their open request to join that
        organization, if any, closed: `access.handled`); one where they are already a member
        stays pending."""
        address = accounts.normalise_email(email)
        bound: list[dict[str, Any]] = []
        if not self.pending_for(address):  # most sign-ins: no lock taken
            return bound
        reads = [
            Read(
                "SELECT * FROM memberships WHERE pending_email = ? AND user_id IS NULL "
                "AND removed_at IS NULL ORDER BY created_at, id",
                (address,),
            ),
            Read(
                "SELECT org FROM memberships WHERE user_id = ? AND removed_at IS NULL", (user_id,)
            ),
            Read(
                "SELECT id, org FROM access_requests WHERE user_id = ? AND handled_at IS NULL "
                "ORDER BY created_at, id",
                (user_id,),
            ),
        ]
        # The pending memberships, where the person is a member and their open requests in
        # the opening; the memberships bound, the requests closed and their events in one write
        # sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            pending, member, requests = db.found
            member_of = {row["org"] for row in member}
            made: list[tuple[Any, ...]] = []
            settled: list[tuple[Any, ...]] = []
            for row in pending:
                if row["org"] in member_of:
                    continue
                made.append((row["id"], user_id, None))
                self._append(
                    db,
                    f"membership:{row['id']}",
                    "membership.bound",
                    {"id": row["id"], "org": row["org"], "user": user_id},
                )
                asked = [each for each in requests if each["org"] == row["org"]]
                settled += self._settled(db, asked, org=row["org"], membership_id=row["id"])
                bound.append(_membership({**row, "user_id": user_id, "pending_email": None}))
            writes: list[Write] = []
            if made:
                columns = ("user_id", "pending_email")
                writes.append(Update("memberships", ("id",), columns, tuple(made)))
            if settled:
                writes.append(Update("access_requests", ("id",), _HANDLED, tuple(settled)))
            if writes:
                db.commit_with(writes, "")
        return bound

    def create_invitation(
        self,
        *,
        org: str,
        email: str,
        roles: Sequence[str],
        created_by: str,
        days: int = accounts.INVITE_DAYS,
    ) -> dict[str, Any]:
        """A single-use invitation to `org` for whoever signs in with `email` verified, valid
        `days` (`invitation.created`). Its token is in the result and nowhere else: Mendari
        sends no e-mail, the inviting admin passes the link on."""
        chosen = accounts.check_roles(roles)
        address = accounts.normalise_email(email)
        if not 1 <= days <= accounts.INVITE_MAX_DAYS:
            raise ValueError(f"an invitation lasts 1 to {accounts.INVITE_MAX_DAYS} days")
        token = accounts.TOKEN_PREFIX + secrets.token_urlsafe(32)
        invitation = {
            "id": secrets.token_hex(8),
            "org": org,
            "email": address,
            "roles": chosen,
            "created_by": created_by,
            "created_at": _now(),
            "expires_at": _later(timedelta(days=days)),
        }
        row = (
            invitation["id"],
            _key(token),
            org,
            address,
            json.dumps(chosen),
            created_by,
            invitation["created_at"],
            invitation["expires_at"],
        )
        # Whether `org` has a record, in the opening; the invitation and its event in one write
        # sent with its COMMIT (ADR-0038).
        claim = self.keyed("create_invitation")
        read = self.key_lookup(claim, Read(_ORG, (org,)))
        with self._db.session(exclusive=True, reads=[read]) as db:
            if claim is not None:
                claim.check_opening(db.found[0][0])
            if not db.found[0] or db.found[0][0]["id"] != org:
                raise ValueError(f"no organization {org!r}")
            created = {
                "id": invitation["id"],
                "org": org,
                "roles": chosen,
                "email_digest": accounts.email_digest(self.phi, address),
                "created_by": created_by,
                "expires_at": invitation["expires_at"],
            }
            (event,) = self._append_many(
                db, "invitation.created", [(f"invitation:{invitation['id']}", created)]
            )
            self.commit_event(db, claim, event, [Insert("invitations", INVITATION_COLUMNS, (row,))])
        return {**invitation, "token": token}

    def replay_invitation(self, key: KeyRow, review_org: str | None) -> Replay | None:
        """The invitation at creation, without opening or issuing any token."""
        event = self.replay_event(key.ids, "invitation.created", key.org, administrative=True)
        if event is None:
            return None
        original = event["payload"]
        if key.ids[0] != f"invitation:{original['id']}":
            return None
        if key.org != review_org and set(original["roles"]) & set(accounts.REVIEW_ORG_ONLY):
            return None
        with self._db.session(exclusive=False) as db:
            item = db.one(
                "SELECT email,created_at FROM invitations WHERE id = ? AND org = ?",
                (original["id"], key.org),
            )
        if not item or accounts.email_digest(self.phi, item["email"]) != original["email_digest"]:
            return None
        body = {name: original[name] for name in ("id", "org", "roles", "created_by", "expires_at")}
        return Replay({**body, **item, "status": "open"}, unavailable={"link": "shown_once"})

    def invitations(self, org: str) -> list[dict[str, Any]]:
        """`org`'s invitations, newest first, each with its `status` (`open`, `accepted`,
        `revoked` or `expired`); never their tokens or their digests."""
        now = _now()
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT id, org, email, roles, created_by, created_at, expires_at, accepted_at, "
                "accepted_by, revoked_at, revoked_by FROM invitations WHERE org = ? "
                "ORDER BY created_at DESC, id",
                (org,),
            )
        return [
            {**dict(r), "roles": json.loads(r["roles"]), "status": _invitation_status(r, now)}
            for r in rows
        ]

    def revoke_invitation(self, invitation_id: str, *, org: str, revoked_by: str) -> bool:
        """Revoke an open invitation of `org` (`invitation.revoked`); False otherwise."""
        claim = self.keyed("revoke_invitation")
        read = Read(
            "SELECT id FROM invitations WHERE id = ? AND org = ? AND accepted_at IS NULL "
            "AND revoked_at IS NULL",
            (invitation_id, org),
        )
        # The invitation in the opening; its revocation and its event in one write sent with
        # its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=[self.key_lookup(claim, read)]) as db:
            if claim is not None:
                claim.check_opening(db.found[0][0])
            if not db.found[0] or db.found[0][0]["id"] is None:
                return False
            revoked = ((invitation_id, _now(), revoked_by),)
            payload = {"id": invitation_id, "org": org, "revoked_by": revoked_by}
            (event,) = self._append_many(
                db, "invitation.revoked", [(f"invitation:{invitation_id}", payload)]
            )
            self.commit_event(
                db,
                claim,
                event,
                [Update("invitations", ("id",), ("revoked_at", "revoked_by"), revoked)],
            )
        return True

    def accept_invitation(
        self,
        token: str,
        *,
        user_id: str,
        verified_email: str | None,
        asker: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Accept an invitation as the signed-in `user_id`, whose identity provider verified
        `verified_email`: once, before it expires, and only for the address it was made for
        (`invitation.accepted`, then `membership.created`). `InvitationRefused`, with its
        reason: no verified address (`unverified`); unknown, used, revoked and expired are one
        answer (`invalid`); another address (`other_address`) and someone already a member of
        its organization (`member`) leave it open, and nothing is written. `asker` (`issuer`,
        `subject`, `email`, `name`: who signed in) records the person, after every check and in
        the same transaction, when they have no record yet (`user.recorded`), as asking to join
        does."""
        if asker is not None and accounts.person_id(asker["issuer"], asker["subject"]) != user_id:
            raise ValueError("the asker is not the person accepting")
        if not verified_email:
            raise InvitationRefused(
                "sign in with the e-mail address the invitation is for, verified", 403, "unverified"
            )
        address = accounts.normalise_email(verified_email)
        digest = _key(token)
        invited_org = ("(SELECT org FROM invitations WHERE token_sha256 = ?)", (digest,))
        claim = self.keyed("accept_invitation")
        reads = [
            Read(
                "SELECT i.*, o.name AS organization_name FROM invitations i "
                "JOIN organizations o ON o.id = i.org WHERE i.token_sha256 = ?",
                (digest,),
            ),
            *_membership_reads(invited_org, _given(user_id), None),
            *self.key_reads(claim),
        ]
        # The invitation and what its membership depends on in the opening; the person's
        # record, the acceptance, the membership and their events in one write sent with its
        # COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            now = _now()  # under the lock: expiry as of this transaction
            invitations, *rest = db.found
            if claim is not None:
                claim.check_opening(rest.pop()[0])
            row = invitations[0] if invitations else None
            if row is None or not _open_at(row, now):
                raise InvitationRefused(
                    "this invitation is not valid: ask for a new one", 404, "invalid"
                )
            if row["email"] != address:
                raise InvitationRefused(
                    "this invitation is for another e-mail address", 403, "other_address"
                )
            found = _Found(rest)
            if found.member:
                raise InvitationRefused(
                    "you are already a member of this organization: ask its administrators to "
                    "change your roles",
                    409,
                    "member",
                )
            writes: list[Write] = []
            if asker is not None and not found.user:
                writes.append(
                    self._user_made(
                        db,
                        user_id=user_id,
                        issuer=str(asker["issuer"]),
                        subject=str(asker["subject"]),
                        email=asker.get("email"),
                        name=asker.get("name"),
                        signed_in=None,  # a sign-in keeps this current, not an invitation
                    )
                )
                found.user = [{"id": user_id}]
            accepted = ((row["id"], now, user_id),)
            writes.append(Update("invitations", ("id",), ("accepted_at", "accepted_by"), accepted))
            payload = {"id": row["id"], "org": row["org"], "user": user_id}
            (event,) = self._append_many(
                db, "invitation.accepted", [(f"invitation:{row['id']}", payload)]
            )
            membership, made = self._membership_made(
                db,
                found,
                org=row["org"],
                roles=json.loads(row["roles"]),
                created_by=f"invitation:{row['id']}",
                user_id=user_id,
            )
            digests = (
                (
                    _sha(
                        [
                            membership["id"],
                            row["org"],
                            user_id,
                            membership["roles"],
                            row["organization_name"],
                        ]
                    ),
                )
                if claim is not None
                else ()
            )
            self.commit_event(db, claim, event, [*writes, *made], digests=digests)
        return membership

    def replay_accepted(self, key: KeyRow, verified_email: str | None, token: str) -> Replay | None:
        """Check the original invitation and live membership of the signed-in person.

        A person may now have a different organization selected. The token and
        verified address, original person and active grant must all match in one
        snapshot. A later membership never revives the old answer.
        """
        if key.org != PERSON_SCOPE or len(key.ids) != 4 or not verified_email:
            return None
        subject, before, expected, binding = key.ids
        try:
            address = accounts.normalise_email(verified_email)
        except ValueError:
            return None
        with self._db.snapshot() as db:
            row = db.one(
                "SELECT i.id, i.org, i.roles, o.name, m.id AS membership_id, "
                "e.payload, e.created_at, e.hash FROM invitations i "
                "JOIN organizations o ON o.id = i.org "
                "JOIN memberships m ON m.org = i.org AND m.user_id = i.accepted_by "
                "AND m.created_by = ? AND m.removed_at IS NULL "
                "JOIN audit_events e ON e.prev_hash = ? AND e.decision_id = ? "
                "AND e.event = 'invitation.accepted' WHERE i.token_sha256 = ? "
                "AND i.email = ? AND i.accepted_by = ? AND i.accepted_at IS NOT NULL",
                (subject, before, subject, _key(token), address, key.principal),
            )
        if not row or subject != f"invitation:{row['id']}" or row["hash"] != expected:
            return None
        if (
            event_hash(before, subject, "invitation.accepted", row["payload"], row["created_at"])
            != expected
        ):
            return None
        try:
            event = json.loads(row["payload"])
            roles = json.loads(row["roles"])
        except (ValueError, RecursionError):
            return None
        if event != {"id": row["id"], "org": row["org"], "user": key.principal}:
            return None
        if _sha([row["membership_id"], row["org"], key.principal, roles, row["name"]]) != binding:
            return None
        return Replay(
            {"org": row["org"], "name": row["name"], "roles": roles},
            unavailable={"selected": "not_kept"},
        )

    def request_access(
        self, *, user_id: str, org: str, asker: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """A person asking to join `org` (`access.requested`); their open request again if they
        asked before. `accounts.AccessRefused` (a `ValueError`) for an organization with no
        record, one they are a member of, or a request past `accounts.OPEN_REQUESTS_MAX` open
        ones. What is refused is refused before the chain's lock is taken: asking costs
        everyone else nothing. `asker` (`issuer`, `subject`, `email`, `name`: who signed in)
        records the person, in the same transaction as the request, when they have no record
        yet (`user.recorded`); a record they have is left as it is (signing in keeps it
        current), so a request never stands without its person."""
        accounts.check_org_id(org)
        if asker is not None and accounts.person_id(asker["issuer"], asker["subject"]) != user_id:
            raise ValueError("the asker is not the person asking")
        reads = _request_reads(user_id, org)
        with self._db.session(exclusive=False) as db:
            found = _open_request([db.all(read.sql, read.params) for read in reads], org)
        if found is not None:
            return found
        # The same facts again in the opening, and whether the person has a record; their
        # record, the request and its events in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=[*reads, Read(_USER, (user_id,))]) as db:
            *facts, person = db.found
            found = _open_request(facts, org)  # again, under the lock
            if found is not None:
                return found
            writes: list[Write] = []
            if asker is not None and not person:
                writes.append(
                    self._user_made(
                        db,
                        user_id=user_id,
                        issuer=str(asker["issuer"]),
                        subject=str(asker["subject"]),
                        email=asker.get("email"),
                        name=asker.get("name"),
                        signed_in=None,  # a sign-in keeps this current, not a request
                    )
                )
            request = {
                "id": secrets.token_hex(8),
                "user_id": user_id,
                "org": org,
                "created_at": _now(),
            }
            writes.append(Insert("access_requests", REQUEST_COLUMNS, (tuple(request.values()),)))
            self._append(
                db,
                f"access:{request['id']}",
                "access.requested",
                {"id": request["id"], "user": user_id, "org": org},
            )
            claim = claimed("request_access")
            if claim is None:
                db.commit_with(writes, "")
            else:
                commit_reserved(claim, db, writes)
        return request

    def access_requests(self, org: str | None = None) -> list[dict[str, Any]]:
        """The open requests (to `org`, if given), oldest first."""
        where, params = ("AND org = ?", (org,)) if org is not None else ("", ())
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                f"SELECT * FROM access_requests WHERE handled_at IS NULL {where} "
                "ORDER BY created_at, id",
                params,
            )
        return [dict(r) for r in rows]

    def open_access_requests(self, org: str) -> list[dict[str, Any]]:
        """`org`'s open requests to join, oldest first, each with the name and verified address
        of the person who asked, for its administrators."""
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT r.id, r.user_id, r.created_at, u.name, u.email FROM access_requests r "
                "LEFT JOIN users u ON u.id = r.user_id "
                "WHERE r.org = ? AND r.handled_at IS NULL ORDER BY r.created_at, r.id",
                (org,),
            )
        return [dict(r) for r in rows]

    def handle_access_request(
        self,
        request_id: str,
        *,
        org: str,
        outcome: Literal["granted", "refused"],
        handled_by: str,
        roles: Sequence[str] = ("viewer",),
    ) -> dict[str, Any] | None:
        """Grant (a membership with `roles`) or refuse an open request to `org`
        (`access.handled`); None for one not open. A request closes by itself when its person
        joins another way (`_settled`); granting one whose person is a member anyway (a
        request left open before that) is refused (`accounts.MembershipRefused`, `member`), and
        the request stays open."""
        if outcome not in ("granted", "refused"):
            raise ValueError("an access request is granted or refused")
        open_one = "FROM access_requests WHERE id = ? AND org = ? AND handled_at IS NULL"
        asker = (f"(SELECT user_id {open_one})", (request_id, org))
        reads = [Read(f"SELECT * {open_one}", (request_id, org))]
        if outcome == "granted":
            reads += _membership_reads(_named(org), asker, None)
        claim = self.keyed("handle_access_request")
        reads += self.key_reads(claim)
        # The request, and what a membership granted depends on, in the opening; the request
        # handled, the membership and their events in one write sent with its COMMIT
        # (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            requested, *rest = db.found
            if claim is not None:
                claim.check_opening(rest.pop()[0])
            if not requested:
                return None
            row = requested[0]
            handled = ((request_id, _now(), handled_by, outcome),)
            writes: list[Write] = [Update("access_requests", ("id",), _HANDLED, handled)]
            payload = {"id": request_id, "org": org, "outcome": outcome, "handled_by": handled_by}
            (event,) = self._append_many(db, "access.handled", [(f"access:{request_id}", payload)])
            membership = None
            if outcome == "granted":  # after: it is no longer open for the membership to close
                membership, made = self._membership_made(
                    db,
                    _Found(rest),
                    org=org,
                    roles=roles,
                    created_by=handled_by,
                    user_id=row["user_id"],
                    handled=request_id,
                )
                writes += made
            digests = (_sha(membership),) if membership and claim is not None else ()
            self.commit_event(db, claim, event, writes, digests=digests)
        return {"id": request_id, "outcome": outcome, "membership": membership}

    def replay_access_handled(self, key: KeyRow, review_org: str | None) -> Replay | None:
        """The grant's membership creation immediately follows its handling on the chain."""
        event = self.replay_event(key.ids[:3], "access.handled", key.org, administrative=True)
        if event is None:
            return None
        original = event["payload"]
        if key.ids[0] != f"access:{original['id']}":
            return None
        body = {"id": original["id"], "outcome": original["outcome"], "membership": None}
        if original["outcome"] == "refused" and len(key.ids) == 3:
            return Replay(body)
        if original["outcome"] != "granted" or len(key.ids) != 4:
            return None
        with self._db.snapshot() as db:
            next_row = db.one(
                "SELECT decision_id,hash FROM audit_events "
                "WHERE prev_hash = ? AND event = 'membership.created'",
                (key.ids[2],),
            )
        if not next_row:
            return None
        ids = (next_row["decision_id"], key.ids[2], next_row["hash"])
        created = self.replay_event(ids, "membership.created", key.org, administrative=True)
        if created is None:
            return None
        member = created["payload"]
        if ids[0] != f"membership:{member['id']}" or member["created_by"] != original["handled_by"]:
            return None
        if key.org != review_org and set(member["roles"]) & set(accounts.REVIEW_ORG_ONLY):
            return None
        with self._db.snapshot() as db:
            row = db.one(
                "SELECT created_at FROM memberships WHERE id = ? AND org = ? AND user_id = ?",
                (member["id"], key.org, member.get("user")),
            )
        if not row:
            return None
        membership = {
            **{name: member[name] for name in ("id", "org", "roles", "created_by")},
            "user_id": member["user"],
            "pending_email": None,
            "created_at": row["created_at"],
        }
        if _sha(membership) != key.ids[3]:
            return None
        return Replay({**body, "membership": membership})

    def bootstrap(self, *, email: str, created_by: str) -> dict[str, Any]:
        """The owner in their existing data: `default`'s record if it has none, and an
        administrator's membership of it pending for `email`, made the owner's at their next
        sign-in with that address verified (`bind_pending`). It never picks a stored person by
        their address (an address stored from an earlier sign-in proves nothing now).
        Idempotent: nothing again while that pending membership, or an administrator's of
        `default` held by a person who signed in with that address, is in force. Adds records
        and rewrites none."""
        address = accounts.normalise_email(email)
        done: dict[str, Any] = {"organization": None, "membership": None}
        org = accounts.RESERVED_ORG
        reads = [
            *_membership_reads(_named(org), None, address),
            Read(
                "SELECT m.roles FROM memberships m JOIN users u ON u.id = m.user_id "
                "WHERE m.org = ? AND u.email = ? AND m.removed_at IS NULL",
                (org, address),
            ),
        ]
        # What the record and the membership depend on in the opening; each made, and their
        # events, in one write sent with its COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            *rest, bound = db.found
            found = _Found(rest)
            writes: list[Write] = []
            if not found.org:
                done["organization"], made = self._organization_made(
                    db,
                    org=org,
                    name="The owner's organization",
                    created_by=created_by,
                    exists=False,
                )
                writes.append(made)
                found.org = [{"id": org}]
            if not found.pending and not any(
                accounts.ADMIN in json.loads(r["roles"]) for r in bound
            ):
                done["membership"], member = self._membership_made(
                    db, found, org=org, roles=[accounts.ADMIN], created_by=created_by, email=address
                )
                writes += member
            if writes:
                db.commit_with(writes, "")
        return done

    def first_admin(self) -> str | None:
        """The membership the first-administrator setting made on this database (`FIRST_ADMIN`),
        or None while it has made none. Once it has, the setting is ignored here."""
        with self._db.session(exclusive=False) as db:
            row = db.one("SELECT value FROM settings WHERE name = ?", (FIRST_ADMIN,))
        return None if row is None else str(row["value"])

    def first_administrator(
        self, *, issuer: str, subject: str, email: str, name: str | None, org: str, org_name: str
    ) -> dict[str, Any] | None:
        """Make the person signing in now (`issuer` and `subject`; `email` the address their
        identity provider verified at this sign-in) the first administrator of `org`, as the
        first-administrator setting asks (`server/auth.py`, which checked that `email` is the
        setting's): `org`'s record when it has none (`organization.created`), theirs when they
        have none (`user.recorded`), and an administrator's membership (`membership.created`,
        or `membership.roles_changed` on one they hold already), each chained as made by
        `FIRST_ADMIN_BY`. The database is marked in the same transaction (`FIRST_ADMIN`).

        Once, and for an organization nobody administers yet: None, with nothing written, when
        this database is marked already or `org` has an administrator who signed in. An
        organization never loses its last one (`_keep_an_admin`), so the setting can never give
        a second administrator, even on a database restored from before its mark."""
        user_id = accounts.person_id(issuer, subject)
        address = accounts.normalise_email(email)
        accounts.check_org_id(org)
        reads = [
            Read("SELECT value FROM settings WHERE name = ?", (FIRST_ADMIN,)),
            Read(_ACTING, (org,)),
            *_membership_reads(_named(org), _given(user_id), None),
        ]
        # The mark, who administers `org` and what a membership depends on in the opening;
        # every record made, the membership and the mark in one write sent with its COMMIT
        # (ADR-0038).
        with self._db.session(exclusive=True, reads=reads) as db:
            marked, held, *rest = db.found
            if marked:
                return None
            if any(accounts.ADMIN in json.loads(row["roles"]) for row in held):
                return None
            found = _Found(rest)
            writes: list[Write] = []
            new_org = not found.org
            if new_org:
                _, made = self._organization_made(
                    db, org=org, name=org_name, created_by=FIRST_ADMIN_BY, exists=False
                )
                writes.append(made)
                found.org = [{"id": org}]
            if not found.user:
                writes.append(
                    self._user_made(
                        db,
                        user_id=user_id,
                        issuer=issuer,
                        subject=subject,
                        email=address,
                        name=name,
                        signed_in=_now(),
                    )
                )
                found.user = [{"id": user_id}]
            theirs = next((row for row in held if row["user_id"] == user_id), None)
            if theirs is None:
                membership, member = self._membership_made(
                    db, found, org=org, roles=[accounts.ADMIN], created_by=FIRST_ADMIN_BY,
                    user_id=user_id,
                )  # fmt: skip
                membership_id = str(membership["id"])
                writes += member
            else:  # a member already, of another role: an administrator from now on
                membership_id = str(theirs["id"])
                previous = json.loads(theirs["roles"])
                chosen = accounts.check_roles([*previous, accounts.ADMIN])
                roles_set = ((membership_id, json.dumps(chosen)),)
                writes.append(Update("memberships", ("id",), ("roles",), roles_set))
                self._append(
                    db,
                    f"membership:{membership_id}",
                    "membership.roles_changed",
                    {"id": membership_id, "org": org, "roles": chosen, "previous": previous,
                     "changed_by": FIRST_ADMIN_BY},
                )  # fmt: skip
            writes.append(Insert("settings", ("name", "value"), ((FIRST_ADMIN, membership_id),)))
            db.commit_with(writes, "")
        return {"org": org, "membership": membership_id, "organization_created": new_org}

    def organizations_in_use(self) -> list[dict[str, Any]]:
        """The preflight before memberships mode (`mendari access check`): each organization
        that keys, clients, approvals, holds, decisions or evaluation reports name, with how
        many of each, whether it has a record, and whether its id can have one (`recordable`).
        Counts and ids only."""
        found: dict[str, dict[str, Any]] = {}
        with self._db.session(exclusive=False) as db:
            recorded = {r["id"] for r in db.all("SELECT id FROM organizations")}
            for table, live in (*_NAMING_ORGS, _HOLDS):
                rows = db.all(f"SELECT org, COUNT(*) AS n FROM {table} WHERE {live} GROUP BY org")
                for row in rows:
                    if row["org"] is None:  # a deployment-wide hold
                        continue
                    entry = found.setdefault(str(row["org"]), {"org": str(row["org"])})
                    entry[table] = int(row["n"])
        return [
            {**found[org], "recorded": org in recorded, "recordable": accounts.is_org_id(org)}
            for org in sorted(found)
        ]

    def organization_named(self, org: str) -> bool:
        """Whether a live row of `_NAMING_ORGS` names `org` (a hold does not): the break-glass's
        check, cheap under load. One `LIMIT 1` probe a table in `_NAMING_ORGS`'s order, stopping
        at the first that finds one, never a count: only an organization nothing else names
        reaches `decisions`, and that probe stops at its first row."""
        with self._db.session(exclusive=False) as db:
            return any(
                db.one(f"SELECT 1 AS found FROM {table} WHERE org = ? AND {live} LIMIT 1", (org,))
                is not None
                for table, live in _NAMING_ORGS
            )


def _named(value: str) -> _Expr:
    """A value the request names, as a read compares with it."""
    return ("?", (value,))


def _given(value: str | None) -> _Expr | None:
    """A value the request may name (`_named`); None for none."""
    return None if value is None else _named(value)


def _address(email: str | None) -> str | None:
    """An address as a membership keeps it, for an opening to read by (None where there is none
    or it is not one: the membership's own check refuses it, in its turn)."""
    try:
        return None if email is None else accounts.normalise_email(email)
    except ValueError:
        return None


def _membership_reads(org: _Expr, user: _Expr | None, address: str | None) -> list[Read]:
    """What a membership depends on, read in an opening (ADR-0038): whether `org` has a record;
    for a person (`user`), whether they have one, whether they are a member of `org`, and their
    open requests to join it; else whether a membership waits for `address` there. `_Found`
    names their rows."""
    org_sql, org_params = org
    reads = [Read(f"SELECT id FROM organizations WHERE id = {org_sql}", org_params)]
    if user is None:
        reads.append(
            Read(
                f"SELECT id FROM memberships WHERE org = {org_sql} AND pending_email = ? "
                "AND user_id IS NULL AND removed_at IS NULL",
                (*org_params, address),
            )
        )
        return reads
    user_sql, user_params = user
    return [
        *reads,
        Read(f"SELECT id FROM users WHERE id = {user_sql}", user_params),
        Read(
            f"SELECT id FROM memberships WHERE org = {org_sql} AND user_id = {user_sql} "
            "AND removed_at IS NULL",
            (*org_params, *user_params),
        ),
        Read(
            f"SELECT id FROM access_requests WHERE user_id = {user_sql} AND org = {org_sql} "
            "AND handled_at IS NULL ORDER BY created_at, id",
            (*user_params, *org_params),
        ),
    ]


class _Found:
    """The rows `_membership_reads` read, by name: `org`; for a person `user`, `member` and
    `requests`, else `pending`. A site that makes the organization's or the person's record in
    the same write says so by setting `org` or `user`."""

    def __init__(self, rows: Sequence[Sequence[Mapping[str, Any]]]) -> None:
        self.org: list[Mapping[str, Any]] = list(rows[0])
        self.user: list[Mapping[str, Any]] = []
        self.member: list[Mapping[str, Any]] = []
        self.requests: list[Mapping[str, Any]] = []
        self.pending: list[Mapping[str, Any]] = []
        if len(rows) == 4:
            self.user, self.member, self.requests = (list(each) for each in rows[1:])
        else:
            self.pending = list(rows[1])


def _request_reads(user_id: str, org: str) -> list[Read]:
    """What a request to join depends on (`_open_request`): the person's open request to
    `org`, whether `org` has a record, whether they are a member, and how many requests they
    have open."""
    return [
        Read(
            "SELECT * FROM access_requests WHERE user_id = ? AND org = ? AND handled_at IS NULL",
            (user_id, org),
        ),
        Read(_ORG, (org,)),
        Read(
            "SELECT id FROM memberships WHERE org = ? AND user_id = ? AND removed_at IS NULL",
            (org, user_id),
        ),
        Read(
            "SELECT COUNT(*) AS n FROM access_requests WHERE user_id = ? AND handled_at IS NULL",
            (user_id,),
        ),
    ]


def _open_request(found: Sequence[Sequence[Mapping[str, Any]]], org: str) -> dict[str, Any] | None:
    """The person's open request, if any, from `_request_reads`' rows; an
    `accounts.AccessRefused` (a `ValueError`) when one may not be made."""
    open_one, recorded, member, counted = found
    if open_one:
        return dict(open_one[0])
    if not recorded:
        raise accounts.AccessRefused(f"no organization {org!r}", "unknown_organization")
    if member:
        raise accounts.AccessRefused(f"already a member of {org!r}", "member")
    if counted and int(counted[0]["n"]) >= accounts.OPEN_REQUESTS_MAX:
        raise accounts.AccessRefused(
            f"at most {accounts.OPEN_REQUESTS_MAX} open requests at once", "open_requests"
        )
    return None


def _membership_row(found: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """The membership an opening read (`_MEMBERSHIP`), or `MembershipRefused` for none."""
    if not found:
        raise accounts.MembershipRefused("no such membership", "no_membership")
    return found[0]


def _keep_an_admin(
    org: str, leaving: Mapping[str, Any], acting: Sequence[Mapping[str, Any]]
) -> None:
    """Refuse what would leave `org` without an administrator who can act: one bound to a
    person who has signed in (`acting`, as the opening read them). A pending membership
    (`user_id` NULL) counts for nothing, either way: removing or demoting one never lowers how
    many can act."""
    if leaving["user_id"] is None:
        return
    others = [row for row in acting if row["id"] != leaving["id"]]
    if not any(accounts.ADMIN in json.loads(row["roles"]) for row in others):
        raise accounts.MembershipRefused(
            f"{org!r} would be left without an administrator", "last_admin"
        )


def _columns(row: Mapping[str, Any], names: Sequence[str]) -> dict[str, Any]:
    """A row read with more columns, as its table's own."""
    return {name: row[name] for name in names}


def _open_at(row: Mapping[str, Any], now: str) -> bool:
    """Whether an invitation is open at `now` (a `_now()` text): neither accepted nor revoked,
    and not expired."""
    return row["accepted_at"] is None and row["revoked_at"] is None and row["expires_at"] > now


def _membership(row: Any) -> dict[str, Any]:
    """A membership row as a dict, its roles a list."""
    data = dict(row)
    data["roles"] = json.loads(data["roles"])
    return data


def _invitation_status(row: Any, now: str) -> str:
    """An invitation's status at `now` (a `_now()` text): accepted, revoked, expired or open."""
    if row["accepted_at"] is not None:
        return "accepted"
    if row["revoked_at"] is not None:
        return "revoked"
    return "expired" if row["expires_at"] <= now else "open"
