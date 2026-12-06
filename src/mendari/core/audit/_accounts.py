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
from mendari.core.audit._base import _key, _later, _mark, _now
from mendari.core.audit._chain import _Chain
from mendari.core.audit._schema import FIRST_ADMIN, FIRST_ADMIN_BY
from mendari.core.db import Session as _Session
from mendari.errors import InvitationRefused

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


class _Accounts(_Chain):
    # -- people, organizations and memberships (LP-12, ADR-0008) --------------------------------
    # Memberships mode reads these; claims mode never does. Each write chains an event of ids and
    # digests only (an e-mail address as `accounts.email_digest`, an organization's name as a
    # digest). The command line (`mendari access`) and, from LP-12e on, the server write them.

    def record_user(
        self, *, issuer: str, subject: str, email: str | None, name: str | None
    ) -> dict[str, Any]:
        """The person signing in, recorded the first time (`user.recorded`) and kept current:
        `email` only when the identity provider verified it. Only a first record takes the
        chain's lock; keeping one current does not."""
        user_id = accounts.person_id(issuer, subject)
        try:  # one no invitation can name (not ASCII) is kept as none: they still sign in
            address = accounts.normalise_email(email) if email else None
        except ValueError:
            address = None
        now = _now()
        with self._db.session(exclusive=False) as db:
            kept = db.all(
                "UPDATE users SET email = ?, name = ?, last_sign_in_at = ? WHERE id = ? "
                "RETURNING *",
                (address, name, now, user_id),
            )
        if kept:
            return dict(kept[0])
        with self._db.session(exclusive=True) as db:
            row = db.one("SELECT id FROM users WHERE id = ?", (user_id,))
            if row is None:
                self._insert_user(
                    db,
                    user_id=user_id,
                    issuer=issuer,
                    subject=subject,
                    email=address,
                    name=name,
                    signed_in=now,
                )
            else:
                db.all(
                    "UPDATE users SET email = ?, name = ?, last_sign_in_at = ? WHERE id = ?",
                    (address, name, now, user_id),
                )
            user = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        return dict(user) if user is not None else {}

    def _insert_user(
        self,
        db: _Session,
        *,
        user_id: str,
        issuer: str,
        subject: str,
        email: str | None,
        name: str | None,
        signed_in: str | None,
    ) -> None:
        """A person's first record (`user.recorded`), in the caller's exclusive transaction."""
        try:
            address = accounts.normalise_email(email) if email else None
        except ValueError:
            address = None
        db.all(
            "INSERT INTO users (id, issuer, subject, email, name, created_at, last_sign_in_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, issuer, subject, address, name, _now(), signed_in),
        )
        self._append(db, user_id, "user.recorded", {"user": user_id})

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
        with self._db.session(exclusive=True) as db:
            return self._insert_organization(db, org=org, name=name, created_by=created_by)

    def _insert_organization(
        self, db: _Session, *, org: str, name: str, created_by: str
    ) -> dict[str, Any]:
        name = name.strip()
        if not name or len(name) > 200:
            raise ValueError("an organization's name is 1 to 200 characters")
        if db.one("SELECT id FROM organizations WHERE id = ?", (org,)) is not None:
            raise ValueError(f"organization {org!r} already exists")
        created = {"id": org, "name": name, "created_by": created_by, "created_at": _now()}
        db.all(
            "INSERT INTO organizations (id, name, created_by, created_at) VALUES (?, ?, ?, ?)",
            (org, name, created_by, created["created_at"]),
        )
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
        return created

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
        with self._db.session(exclusive=True) as db:
            return self._insert_membership(
                db, org=org, roles=roles, created_by=created_by, user_id=user_id, email=email
            )

    def _insert_membership(
        self,
        db: _Session,
        *,
        org: str,
        roles: Sequence[str],
        created_by: str,
        user_id: str | None = None,
        email: str | None = None,
    ) -> dict[str, Any]:
        if (user_id is None) == (email is None):
            raise ValueError("a membership is a person's or a pending e-mail address's")
        chosen = accounts.check_roles(roles)
        if db.one("SELECT id FROM organizations WHERE id = ?", (org,)) is None:
            raise ValueError(f"no organization {org!r}")
        address = None if email is None else accounts.normalise_email(email)
        if user_id is not None:
            if db.one("SELECT id FROM users WHERE id = ?", (user_id,)) is None:
                raise ValueError("no such person")
            taken = db.one(
                "SELECT id FROM memberships WHERE org = ? AND user_id = ? AND removed_at IS NULL",
                (org, user_id),
            )
        else:
            taken = db.one(
                "SELECT id FROM memberships WHERE org = ? AND pending_email = ? "
                "AND user_id IS NULL AND removed_at IS NULL",
                (org, address),
            )
        if taken is not None:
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
        db.all(
            "INSERT INTO memberships (id, org, user_id, pending_email, roles, created_by, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                membership["id"],
                org,
                user_id,
                address,
                json.dumps(chosen),
                created_by,
                membership["created_at"],
            ),
        )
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
            self._settle_requests(db, user_id=user_id, org=org, membership_id=str(membership["id"]))
        return membership

    def _settle_requests(self, db: _Session, *, user_id: str, org: str, membership_id: str) -> None:
        """`user_id`'s open request to join `org`, closed in the caller's transaction now that
        they hold a membership of it some other way (`access.handled`, outcome `joined`, handled
        by that membership): no administrator is left to grant it into a conflict, and it no
        longer counts against the person's open requests."""
        settled = db.all(
            "UPDATE access_requests SET handled_at = ?, handled_by = ?, outcome = ? "
            "WHERE user_id = ? AND org = ? AND handled_at IS NULL RETURNING id",
            (_now(), f"membership:{membership_id}", "joined", user_id, org),
        )
        for row in settled:
            self._append(
                db,
                f"access:{row['id']}",
                "access.handled",
                {"id": row["id"], "org": org, "outcome": "joined",
                 "handled_by": f"membership:{membership_id}"},
            )  # fmt: skip

    def set_membership_roles(
        self, membership_id: str, roles: Sequence[str], *, org: str, changed_by: str
    ) -> dict[str, Any]:
        """Change a membership of `org`'s roles (`membership.roles_changed`); never leaving
        `org` without an administrator. `accounts.MembershipRefused` (a `ValueError`) for one not
        in force (`no_membership`) or the last administrator's (`last_admin`)."""
        chosen = accounts.check_roles(roles)
        with self._db.session(exclusive=True) as db:
            row = self._membership_row(db, membership_id, org)
            previous = json.loads(row["roles"])
            if accounts.ADMIN in previous and accounts.ADMIN not in chosen:
                self._keep_an_admin(db, org, row)
            db.all(
                "UPDATE memberships SET roles = ? WHERE id = ?", (json.dumps(chosen), membership_id)
            )
            self._append(
                db,
                f"membership:{membership_id}",
                "membership.roles_changed",
                {"id": membership_id, "org": org, "roles": chosen, "previous": previous,
                 "changed_by": changed_by},
            )  # fmt: skip
            changed = db.one("SELECT * FROM memberships WHERE id = ?", (membership_id,))
        return _membership(changed)

    def remove_membership(self, membership_id: str, *, org: str, removed_by: str) -> bool:
        """End a membership of `org` (`membership.removed`); never its last administrator's
        (`accounts.MembershipRefused`, `last_admin`). False for one not in force. The open
        invitations of `org` made out to that person's address (recorded, or the pending
        membership's) are revoked with it
        (`invitation.revoked`, by `removed_by`), so no link left open earlier (one they could not
        accept while a member) lets them back in; the invitations, keys and clients they made
        stay as they were."""
        with self._db.session(exclusive=True) as db:
            try:
                row = self._membership_row(db, membership_id, org)
            except ValueError:
                return False
            if accounts.ADMIN in json.loads(row["roles"]):
                self._keep_an_admin(db, org, row)
            now = _now()
            db.all(
                "UPDATE memberships SET removed_at = ?, removed_by = ? WHERE id = ?",
                (now, removed_by, membership_id),
            )
            self._append(
                db,
                f"membership:{membership_id}",
                "membership.removed",
                {"id": membership_id, "org": org, "removed_by": removed_by},
            )
            if row["user_id"] is None:
                address = row["pending_email"]
            else:
                person = db.one("SELECT email FROM users WHERE id = ?", (row["user_id"],))
                address = None if person is None else person["email"]
            if address:
                self._revoke_invitations_to(db, address=address, org=org, by=removed_by)
        return True

    def _revoke_invitations_to(self, db: _Session, *, address: str, org: str, by: str) -> None:
        """Revoke `org`'s open invitations made out to `address` (a person's recorded verified
        one, or a pending membership's), in the caller's transaction (`invitation.revoked` each,
        as `revoke_invitation` chains it)."""
        revoked = db.all(
            "UPDATE invitations SET revoked_at = ?, revoked_by = ? WHERE org = ? AND email = ? "
            "AND accepted_at IS NULL AND revoked_at IS NULL RETURNING id, created_at",
            (_now(), by, org, address),
        )
        for invitation in sorted(revoked, key=lambda r: (r["created_at"], r["id"])):
            self._append(
                db,
                f"invitation:{invitation['id']}",
                "invitation.revoked",
                {"id": invitation["id"], "org": org, "revoked_by": by},
            )

    def _membership_row(self, db: _Session, membership_id: str, org: str) -> Any:
        row = db.one(
            "SELECT * FROM memberships WHERE id = ? AND org = ? AND removed_at IS NULL",
            (membership_id, org),
        )
        if row is None:
            raise accounts.MembershipRefused("no such membership", "no_membership")
        return row

    def _keep_an_admin(self, db: _Session, org: str, leaving: Any) -> None:
        """Refuse what would leave `org` without an administrator who can act: one bound to a
        person who has signed in. A pending membership (`user_id` NULL) counts for nothing,
        either way: removing or demoting one never lowers how many can act."""
        if leaving["user_id"] is None:
            return
        others = db.all(
            "SELECT roles FROM memberships WHERE org = ? AND id <> ? AND removed_at IS NULL "
            "AND user_id IS NOT NULL",
            (org, leaving["id"]),
        )
        if not any(accounts.ADMIN in json.loads(r["roles"]) for r in others):
            raise accounts.MembershipRefused(
                f"{org!r} would be left without an administrator", "last_admin"
            )

    def bind_pending(self, user_id: str, email: str) -> list[dict[str, Any]]:
        """The pending memberships for `email` (verified by the identity provider at this
        sign-in) made `user_id`'s (`membership.bound`, and their open request to join that
        organization, if any, closed: `access.handled`); one where they are already a member
        stays pending."""
        address = accounts.normalise_email(email)
        bound: list[dict[str, Any]] = []
        if not self.pending_for(address):  # most sign-ins: no lock taken
            return bound
        with self._db.session(exclusive=True) as db:
            pending = db.all(
                "SELECT * FROM memberships WHERE pending_email = ? AND user_id IS NULL "
                "AND removed_at IS NULL ORDER BY created_at, id",
                (address,),
            )
            for row in pending:
                if db.one(
                    "SELECT id FROM memberships WHERE org = ? AND user_id = ? "
                    "AND removed_at IS NULL",
                    (row["org"], user_id),
                ):
                    continue
                db.all(
                    "UPDATE memberships SET user_id = ?, pending_email = NULL WHERE id = ?",
                    (user_id, row["id"]),
                )
                self._append(
                    db,
                    f"membership:{row['id']}",
                    "membership.bound",
                    {"id": row["id"], "org": row["org"], "user": user_id},
                )
                self._settle_requests(db, user_id=user_id, org=row["org"], membership_id=row["id"])
                bound.append(
                    _membership(db.one("SELECT * FROM memberships WHERE id = ?", (row["id"],)))
                )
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
        with self._db.session(exclusive=True) as db:
            if db.one("SELECT id FROM organizations WHERE id = ?", (org,)) is None:
                raise ValueError(f"no organization {org!r}")
            db.all(
                "INSERT INTO invitations (id, token_sha256, org, email, roles, created_by, "
                "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    invitation["id"],
                    _key(token),
                    org,
                    address,
                    json.dumps(chosen),
                    created_by,
                    invitation["created_at"],
                    invitation["expires_at"],
                ),
            )
            self._append(
                db,
                f"invitation:{invitation['id']}",
                "invitation.created",
                {"id": invitation["id"], "org": org, "roles": chosen,
                 "email_digest": accounts.email_digest(self.phi, address),
                 "created_by": created_by, "expires_at": invitation["expires_at"]},
            )  # fmt: skip
        return {**invitation, "token": token}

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
        with self._db.session(exclusive=True) as db:
            row = db.one(
                "SELECT id FROM invitations WHERE id = ? AND org = ? AND accepted_at IS NULL "
                "AND revoked_at IS NULL",
                (invitation_id, org),
            )
            if row is None:
                return False
            db.all(
                "UPDATE invitations SET revoked_at = ?, revoked_by = ? WHERE id = ?",
                (_now(), revoked_by, invitation_id),
            )
            self._append(
                db,
                f"invitation:{invitation_id}",
                "invitation.revoked",
                {"id": invitation_id, "org": org, "revoked_by": revoked_by},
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
        with self._db.session(exclusive=True) as db:
            now = _now()  # under the lock: expiry as of this transaction
            row = db.one(
                "SELECT * FROM invitations WHERE token_sha256 = ? AND accepted_at IS NULL "
                "AND revoked_at IS NULL AND expires_at > ?",
                (_key(token), now),
            )
            if row is None:
                raise InvitationRefused(
                    "this invitation is not valid: ask for a new one", 404, "invalid"
                )
            if row["email"] != address:
                raise InvitationRefused(
                    "this invitation is for another e-mail address", 403, "other_address"
                )
            if db.one(
                "SELECT id FROM memberships WHERE org = ? AND user_id = ? AND removed_at IS NULL",
                (row["org"], user_id),
            ):
                raise InvitationRefused(
                    "you are already a member of this organization: ask its administrators to "
                    "change your roles",
                    409,
                    "member",
                )
            if (
                asker is not None
                and db.one("SELECT id FROM users WHERE id = ?", (user_id,)) is None
            ):
                self._insert_user(
                    db,
                    user_id=user_id,
                    issuer=str(asker["issuer"]),
                    subject=str(asker["subject"]),
                    email=asker.get("email"),
                    name=asker.get("name"),
                    signed_in=None,  # a sign-in keeps this current, not an invitation
                )
            taken = db.all(
                "UPDATE invitations SET accepted_at = ?, accepted_by = ? WHERE id = ? "
                "AND accepted_at IS NULL AND revoked_at IS NULL AND expires_at > ? RETURNING id",
                (now, user_id, row["id"], now),
            )
            if not taken:  # accepted or revoked since it was read: never twice, on any backend
                raise InvitationRefused(
                    "this invitation is not valid: ask for a new one", 404, "invalid"
                )
            self._append(
                db,
                f"invitation:{row['id']}",
                "invitation.accepted",
                {"id": row["id"], "org": row["org"], "user": user_id},
            )
            return self._insert_membership(
                db,
                org=row["org"],
                roles=json.loads(row["roles"]),
                created_by=f"invitation:{row['id']}",
                user_id=user_id,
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
        with self._db.session(exclusive=False) as db:
            found = self._open_request(db, user_id, org)
        if found is not None:
            return found
        with self._db.session(exclusive=True) as db:
            found = self._open_request(db, user_id, org)  # again, under the lock
            if found is not None:
                return found
            if (
                asker is not None
                and db.one("SELECT id FROM users WHERE id = ?", (user_id,)) is None
            ):
                self._insert_user(
                    db,
                    user_id=user_id,
                    issuer=str(asker["issuer"]),
                    subject=str(asker["subject"]),
                    email=asker.get("email"),
                    name=asker.get("name"),
                    signed_in=None,  # a sign-in keeps this current, not a request
                )
            request = {
                "id": secrets.token_hex(8),
                "user_id": user_id,
                "org": org,
                "created_at": _now(),
            }
            db.all(
                "INSERT INTO access_requests (id, user_id, org, created_at) VALUES (?, ?, ?, ?)",
                (request["id"], user_id, org, request["created_at"]),
            )
            self._append(
                db,
                f"access:{request['id']}",
                "access.requested",
                {"id": request["id"], "user": user_id, "org": org},
            )
        return request

    def _open_request(self, db: _Session, user_id: str, org: str) -> dict[str, Any] | None:
        """`user_id`'s open request to `org`, if any; a `ValueError` when one may not be made."""
        open_one = db.one(
            "SELECT * FROM access_requests WHERE user_id = ? AND org = ? AND handled_at IS NULL",
            (user_id, org),
        )
        if open_one is not None:
            return dict(open_one)
        if db.one("SELECT id FROM organizations WHERE id = ?", (org,)) is None:
            raise accounts.AccessRefused(f"no organization {org!r}", "unknown_organization")
        if db.one(
            "SELECT id FROM memberships WHERE org = ? AND user_id = ? AND removed_at IS NULL",
            (org, user_id),
        ):
            raise accounts.AccessRefused(f"already a member of {org!r}", "member")
        counted = db.one(
            "SELECT COUNT(*) AS n FROM access_requests WHERE user_id = ? AND handled_at IS NULL",
            (user_id,),
        )
        if counted is not None and int(counted["n"]) >= accounts.OPEN_REQUESTS_MAX:
            raise accounts.AccessRefused(
                f"at most {accounts.OPEN_REQUESTS_MAX} open requests at once", "open_requests"
            )
        return None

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
        joins another way (`_settle_requests`); granting one whose person is a member anyway (a
        request left open before that) is refused (`accounts.MembershipRefused`, `member`), and
        the request stays open."""
        if outcome not in ("granted", "refused"):
            raise ValueError("an access request is granted or refused")
        with self._db.session(exclusive=True) as db:
            row = db.one(
                "SELECT * FROM access_requests WHERE id = ? AND org = ? AND handled_at IS NULL",
                (request_id, org),
            )
            if row is None:
                return None
            db.all(
                "UPDATE access_requests SET handled_at = ?, handled_by = ?, outcome = ? "
                "WHERE id = ?",
                (_now(), handled_by, outcome, request_id),
            )
            self._append(
                db,
                f"access:{request_id}",
                "access.handled",
                {"id": request_id, "org": org, "outcome": outcome, "handled_by": handled_by},
            )
            membership = None
            if outcome == "granted":  # after: it is no longer open for the membership to close
                membership = self._insert_membership(
                    db, org=org, roles=roles, created_by=handled_by, user_id=row["user_id"]
                )
        return {"id": request_id, "outcome": outcome, "membership": membership}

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
        with self._db.session(exclusive=True) as db:
            org = accounts.RESERVED_ORG
            if db.one("SELECT id FROM organizations WHERE id = ?", (org,)) is None:
                done["organization"] = self._insert_organization(
                    db, org=org, name="The owner's organization", created_by=created_by
                )
            pending = db.one(
                "SELECT id FROM memberships WHERE org = ? AND pending_email = ? "
                "AND user_id IS NULL AND removed_at IS NULL",
                (org, address),
            )
            bound = db.all(
                "SELECT m.roles FROM memberships m JOIN users u ON u.id = m.user_id "
                "WHERE m.org = ? AND u.email = ? AND m.removed_at IS NULL",
                (org, address),
            )
            if pending is None and not any(accounts.ADMIN in json.loads(r["roles"]) for r in bound):
                done["membership"] = self._insert_membership(
                    db, org=org, roles=[accounts.ADMIN], created_by=created_by, email=address
                )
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
        with self._db.session(exclusive=True) as db:
            if db.one("SELECT value FROM settings WHERE name = ?", (FIRST_ADMIN,)) is not None:
                return None
            held = db.all(
                "SELECT id, user_id, roles FROM memberships WHERE org = ? AND removed_at IS NULL "
                "AND user_id IS NOT NULL",
                (org,),
            )
            if any(accounts.ADMIN in json.loads(row["roles"]) for row in held):
                return None
            new_org = db.one("SELECT id FROM organizations WHERE id = ?", (org,)) is None
            if new_org:
                self._insert_organization(db, org=org, name=org_name, created_by=FIRST_ADMIN_BY)
            if db.one("SELECT id FROM users WHERE id = ?", (user_id,)) is None:
                self._insert_user(
                    db,
                    user_id=user_id,
                    issuer=issuer,
                    subject=subject,
                    email=address,
                    name=name,
                    signed_in=_now(),
                )
            theirs = next((row for row in held if row["user_id"] == user_id), None)
            if theirs is None:
                made = self._insert_membership(
                    db, org=org, roles=[accounts.ADMIN], created_by=FIRST_ADMIN_BY, user_id=user_id
                )
                membership_id = str(made["id"])
            else:  # a member already, of another role: an administrator from now on
                membership_id = str(theirs["id"])
                previous = json.loads(theirs["roles"])
                chosen = accounts.check_roles([*previous, accounts.ADMIN])
                db.all(
                    "UPDATE memberships SET roles = ? WHERE id = ?",
                    (json.dumps(chosen), membership_id),
                )
                self._append(
                    db,
                    f"membership:{membership_id}",
                    "membership.roles_changed",
                    {"id": membership_id, "org": org, "roles": chosen, "previous": previous,
                     "changed_by": FIRST_ADMIN_BY},
                )  # fmt: skip
            _mark(db, FIRST_ADMIN, membership_id)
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
