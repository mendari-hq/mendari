# SPDX-License-Identifier: Apache-2.0
"""Machines' credentials: API keys, SMART Backend Services clients and their access tokens,
and the chained history of one of them."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from typing import Any

from mendari.core import clock
from mendari.core.audit._base import _canonical, _key, _later, _now, break_glass_reason
from mendari.core.audit._replay import _Replays
from mendari.core.audit._schema import (
    HISTORY_LIMIT,
    KEY_DAYS,
    KEY_MAX_DAYS,
    KEY_MAX_OVERLAP_HOURS,
    KEY_OVERLAP_HOURS,
    MACHINE_ROLES,
    SUBJECT_TABLES,
)
from mendari.core.db import Delete, Insert, Read, Update, Write
from mendari.core.db import Session as _Session
from mendari.core.idempotency import KeyRow, Replay
from mendari.errors import AuthError


class _Machines(_Replays):
    # -- API keys (server/auth.py) --------------------------------------------------------------
    # Stored as SHA-256 (the secret is in the creation's answer and nowhere else), with a role
    # (viewer or service), optional scopes (server/scopes.py), an expiry and, once revoked, who
    # revoked it. Creating and revoking are chained under "key:<id>", never with the secret or
    # its hash.

    def create_api_key(
        self,
        *,
        name: str,
        role: str,
        org: str,
        created_by: str,
        scopes: str | None = None,
        days: int = KEY_DAYS,
        preset: str | None = None,
    ) -> dict[str, Any]:
        """A new key for a machine; its secret is in the result and nowhere else. `scopes` (the
        caller has checked them, server/scopes.py) narrow the role; None keeps the role's.
        `preset` labels the integration path it was made for (server/presets.py, checked by the
        caller); a label only: never read when the key is used."""
        claim = self.keyed("create_api_key")
        with self._db.session(exclusive=True, reads=self.key_reads(claim)) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            key, made, event = self._insert_key(
                db,
                name=name,
                role=role,
                org=org,
                created_by=created_by,
                scopes=scopes,
                days=days,
                preset=preset,
            )
            self.commit_event(db, claim, event, [made])
        return key

    def _insert_key(
        self,
        db: _Session,
        *,
        name: str,
        role: str,
        org: str,
        created_by: str,
        scopes: str | None,
        days: int,
        replaces: str | None = None,
        preset: str | None = None,
    ) -> tuple[dict[str, Any], Insert, dict[str, Any]]:
        """A new key (hashed) and its `key.created`, chained in `db`, a converted session (with
        `replaces` for a rotation's, `preset` for one made from a preset): the key with its
        secret, which is nowhere else, and its row's write, for the session's list."""
        if role not in MACHINE_ROLES:
            raise ValueError(f"a key's role is one of {MACHINE_ROLES}")
        if not 1 <= days <= KEY_MAX_DAYS:
            raise ValueError(f"a key lives 1 to {KEY_MAX_DAYS} days")
        secret = "ohk_" + secrets.token_urlsafe(32)
        key = {
            "id": secrets.token_hex(6),
            "name": name,
            "role": role,
            "org": org,
            "scope": scopes,
            "created_by": created_by,
            "created_at": _now(),
            "expires_at": _later(timedelta(days=days)),
            **({"replaces": replaces} if replaces else {}),
            **({"preset": preset} if preset else {}),
        }
        row = (
            key["id"],
            _key(secret),
            name,
            role,
            org,
            created_by,
            key["created_at"],
            scopes,
            key["expires_at"],
            preset,
        )
        (event,) = self._append_many(db, "key.created", [(f"key:{key['id']}", key)])
        return {**key, "key": secret}, Insert("api_keys", KEY_COLUMNS, (row,)), event

    def rotate_api_key(
        self,
        key_id: str,
        org: str | None = None,
        *,
        rotated_by: str,
        overlap_hours: int = KEY_OVERLAP_HOURS,
        days: int = KEY_DAYS,
        check_scope: Callable[[str | None, str], str | None] = lambda scope, role: scope,
    ) -> dict[str, Any]:
        """Replace a key of `org` (any, if None) with a new one of the same name, role,
        organization and scope (`check_scope` re-checks the scope for the role, as creating a
        key does; it raises to refuse). The old key keeps working for `overlap_hours` (0 to 168,
        never past its own expiry nor longer than the new key lives), then is refused as an
        expired key is. Chained: the new key's `key.created` (with `replaces`), then
        `key.rotated` on the old one. The new key with its secret, and what it replaces.

        Refused: an unknown key or another organization's (404); a revoked or expired one, one
        of a role no key holds now, or one already replaced (409), unless its replacement was
        revoked (the answer carrying it may have been lost)."""
        if not 0 <= overlap_hours <= KEY_MAX_OVERLAP_HOURS:
            raise ValueError(f"the overlap is 0 to {KEY_MAX_OVERLAP_HOURS} hours")
        if not 1 <= days <= KEY_MAX_DAYS:
            raise ValueError(f"a key lives 1 to {KEY_MAX_DAYS} days")
        if overlap_hours > days * 24:
            raise ValueError("the overlap is longer than the new key lives")
        now = _now()
        # The key, and whether its replacement (if any) was revoked, in the opening.
        claim = self.keyed("rotate_api_key")
        found = Read(
            "SELECT k.id, k.name, k.role, k.org AS owner_org, k.scopes, "
            "k.expires_at AS key_expiry, k.revoked_at, "
            "k.replaced_by, k.preset, r.id AS replacement, r.revoked_at AS replacement_revoked "
            "FROM api_keys k LEFT JOIN api_keys r ON r.id = k.replaced_by WHERE k.id = ?",
            (key_id,),
        )
        with self._db.session(exclusive=True, reads=[self.key_lookup(claim, found)]) as db:
            if claim is not None:
                claim.check_opening(db.found[0][0])
            row = db.found[0][0] if db.found[0] else None
            if row is None or row["id"] is None or (org is not None and row["owner_org"] != org):
                raise AuthError("no such key", 404)
            if row["revoked_at"] is not None:
                raise AuthError("this key is revoked: create a new one", 409)
            if not row["key_expiry"] or row["key_expiry"] <= now:
                raise AuthError("this key has expired: create a new one", 409)
            if row["role"] not in MACHINE_ROLES:
                raise AuthError(
                    f"this key's role, {row['role']}, is not one a key holds now: create a new one",
                    409,
                )
            if row["replaced_by"] and (
                row["replacement"] is None or row["replacement_revoked"] is None
            ):
                raise AuthError(f"this key was already replaced by {row['replaced_by']}", 409)
            scope = check_scope(row["scopes"], row["role"])
            new, made, created = self._insert_key(
                db,
                name=row["name"],
                role=row["role"],
                org=row["owner_org"],
                created_by=rotated_by,
                scopes=scope,
                days=days,
                replaces=key_id,
                preset=row["preset"],  # its label, and its stored scope: never the table's now
            )
            until = min(str(row["key_expiry"]), _later(timedelta(hours=overlap_hours)))
            replaced = Update(
                "api_keys", ("id",), ("expires_at", "replaced_by"), ((key_id, until, new["id"]),)
            )
            rotated = {
                "id": key_id,
                "replaced_by": new["id"],
                "rotated_by": rotated_by,
                "expires_at": until,
                "expires_at_before": row["key_expiry"],
                "overlap_hours": overlap_hours,
            }
            chained = self._bound(rotated, row["owner_org"])
            (event,) = self._append_many(db, "key.rotated", [(f"key:{key_id}", chained)])
            self.commit_event(db, claim, created, [made, replaced], digests=(event["hash"],))
        return {**new, "replaces": {"id": key_id, "expires_at": until}}

    def replay_api_key(self, row: KeyRow) -> Replay | None:
        """Use the creation and, for a rotation, its immediately following event.
        Neither the credential nor the stored credential hash is read on a retry."""
        rotated = row.result_kind == "rotate_api_key"
        if len(row.ids) != (4 if rotated else 3):
            return None
        event = self.replay_event(row.ids[:3], "key.created", row.org, administrative=True)
        if event is None:
            return None
        key = dict(event["payload"])
        if row.ids[0] != f"key:{key.get('id')}" or ("replaces" in key) != rotated:
            return None
        if rotated:
            old = key["replaces"]
            rotation = self.replay_event(
                (f"key:{old}", row.ids[2], row.ids[3]),
                "key.rotated",
                row.org,
                administrative=True,
            )
            if rotation is None:
                return None
            detail = rotation["payload"]
            if detail["id"] != old or detail["replaced_by"] != key["id"]:
                return None
            key["replaces"] = {"id": old, "expires_at": detail["expires_at"]}
        return Replay(key, unavailable={"key": "shown_once"})

    def api_keys(self, org: str | None = None) -> list[dict[str, Any]]:
        """Every key (of `org`, if given), oldest first, with its `status` now (`_key_status`);
        never the secret or its hash."""
        # None is every organization (open mode, the command line); "" is an organization.
        where, params = ("WHERE org = ?", (org,)) if org is not None else ("", ())
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT id, name, role, org, created_by, created_at, revoked_at, scopes AS scope, "
                f"expires_at, revoked_by, replaced_by, preset FROM api_keys {where} "
                "ORDER BY created_at",
                params,
            )
        now = _now()
        return [{**row, "status": _key_status(row, now)} for row in rows]

    def api_key(self, secret: str) -> dict[str, Any] | None:
        """The key a secret belongs to, unless it was revoked or has expired (one query; a key
        without an expiry is refused too)."""
        rows = self._db.select(
            lambda: Read(
                "SELECT id, name, role, org, scopes AS scope, expires_at, replaced_by "
                "FROM api_keys WHERE key_sha256 = ? AND revoked_at IS NULL AND expires_at > ?",
                (_key(secret), _now()),
            )
        )
        # The database checked the expiry at dispatch. Do not admit a
        # result that expired while the server was returning it.
        return rows[0] if rows and rows[0]["expires_at"] > _now() else None

    def revoke_api_key(
        self, key_id: str, org: str | None = None, *, revoked_by: str, reason: str | None = None
    ) -> bool:
        """Revoke a key of `org` (any, if None); False for an unknown or already revoked one.
        The break-glass (`mendari access revoke`) chains why too (`reason`)."""
        why = None if reason is None else break_glass_reason(reason)
        claim = self.keyed("revoke_api_key")
        live = Read(
            "SELECT org AS owner_org FROM api_keys WHERE id = ? AND revoked_at IS NULL", (key_id,)
        )
        with self._db.session(exclusive=True, reads=[self.key_lookup(claim, live)]) as db:
            if claim is not None:
                claim.check_opening(db.found[0][0])
            row = db.found[0][0] if db.found[0] else None
            if (
                row is None
                or row["owner_org"] is None
                or (org is not None and row["owner_org"] != org)
            ):
                return False
            revoked = {"id": key_id, "revoked_by": revoked_by, "revoked_at": _now()}
            if why is not None:
                revoked["reason"] = why
            chained = self._bound(revoked, row["owner_org"])
            (event,) = self._append_many(db, "key.revoked", [(f"key:{key_id}", chained)])
            ended = ((key_id, revoked["revoked_at"], revoked_by),)
            self.commit_event(
                db, claim, event, [Update("api_keys", ("id",), ("revoked_at", "revoked_by"), ended)]
            )
        return True

    # -- SMART Backend Services: clients and access tokens (ADR-0004) -------------------------
    # A client is a machine (viewer or service) of one organization, with the scopes it may be
    # granted and a public JWK Set registered by value (server/backend_services.py checks both).
    # Registering, replacing its key set (LP-12h) and revoking are chained under "client:<id>",
    # with the keys' ids and RFC 7638 thumbprints. An access token is stored as SHA-256 with its
    # client, the scope it was granted, its expiry and the version of the client's key set its
    # assertion was checked against, nothing else: each lookup joins the client, so a change to
    # its role, scopes or organization, its revocation, or a replaced key set (`keys_version`),
    # applies to its tokens at once.

    def register_client(
        self,
        *,
        name: str,
        role: str,
        org: str,
        created_by: str,
        scopes: str,
        jwks: Sequence[Mapping[str, Any]],
        token_endpoint: str | None = None,
    ) -> dict[str, Any]:
        """A new client; `scopes` and `jwks` were checked by the caller. Its id is Mendari's."""
        if role not in MACHINE_ROLES:
            raise ValueError(f"a client's role is one of {MACHINE_ROLES}")
        if not scopes.split() or not jwks:
            raise ValueError("a client is registered with scopes and at least one key")
        client = {
            "client_id": secrets.token_hex(12),
            "name": name,
            "role": role,
            "org": org,
            "scope": scopes,
            "keys": _key_summary(jwks),
            "created_by": created_by,
            "created_at": _now(),
        }
        row = (
            client["client_id"],
            name,
            org,
            role,
            scopes,
            _canonical({"keys": list(jwks)}),
            created_by,
            client["created_at"],
        )
        columns = ("client_id", "name", "org", "role", "scopes", "jwks", "created_by")
        claim = self.keyed("register_client")
        with self._db.session(exclusive=True, reads=self.key_reads(claim)) as db:
            if claim is not None:
                claim.check_opening(db.found[-1][0])
            (event,) = self._append_many(
                db, "client.registered", [(f"client:{client['client_id']}", client)]
            )
            self.commit_event(
                db,
                claim,
                event,
                [Insert("oauth_clients", (*columns, "created_at"), (row,))],
                digests=(_key(token_endpoint),) if token_endpoint is not None else (),
            )
        return client

    def clients(self, org: str | None = None) -> list[dict[str, Any]]:
        """Every client (of `org`, if given), oldest first, with its keys' ids and thumbprints
        and when its key set was last replaced (`keys_replaced_at`, None if never)."""
        # None is every organization (open mode, the command line); "" is an organization.
        where, params = ("WHERE org = ?", (org,)) if org is not None else ("", ())
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT client_id, name, role, org, scopes AS scope, jwks, created_by, "
                f"created_at, revoked_at, revoked_by, keys_replaced_at FROM oauth_clients {where} "
                "ORDER BY created_at",
                params,
            )
        return [
            {**{k: v for k, v in row.items() if k != "jwks"}, "keys": _key_summary(_jwks(row))}
            for row in rows
        ]

    def client(self, client_id: str) -> dict[str, Any] | None:
        """A client that is not revoked, with its public keys and their `keys_version`, read
        together (one row): a token issued after checking an assertion against these keys
        carries that version (`issue_token`). None otherwise."""
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT client_id, name, role, org, scopes AS scope, jwks, "
                "COALESCE(keys_version, 0) AS keys_version FROM oauth_clients "
                "WHERE client_id = ? AND revoked_at IS NULL",
                (client_id,),
            )
        return None if row is None else {**row, "jwks": _jwks(row)}

    def revoke_client(
        self,
        client_id: str,
        org: str | None = None,
        *,
        revoked_by: str,
        reason: str | None = None,
    ) -> bool:
        """Revoke a client of `org` (any, if None) and drop its tokens; False for an unknown or
        already revoked one. Its tokens stop working at once either way (`access_token`). The
        break-glass (`mendari access revoke`) chains why too (`reason`)."""
        why = None if reason is None else break_glass_reason(reason)
        claim = self.keyed("revoke_client")
        live = Read(
            "SELECT org AS owner_org FROM oauth_clients WHERE client_id = ? AND revoked_at IS NULL",
            (client_id,),
        )
        reads = [_tokens_of(client_id), self.key_lookup(claim, live)]
        with self._db.session(exclusive=True, reads=reads) as db:
            tokens, found = db.found
            if claim is not None:
                claim.check_opening(found[0])
            row = found[0] if found else None
            if (
                row is None
                or row["owner_org"] is None
                or (org is not None and row["owner_org"] != org)
            ):
                return False
            revoked = {"client_id": client_id, "revoked_by": revoked_by, "revoked_at": _now()}
            if why is not None:
                revoked["reason"] = why
            chained = self._bound(revoked, row["owner_org"])
            (event,) = self._append_many(db, "client.revoked", [(f"client:{client_id}", chained)])
            ended = ((client_id, revoked["revoked_at"], revoked_by),)
            columns = ("revoked_at", "revoked_by")
            writes: list[Write] = [Update("oauth_clients", ("client_id",), columns, ended)]
            self.commit_event(db, claim, event, [*writes, *_tokens_dropped(tokens)])
        return True

    def replace_client_keys(
        self,
        client_id: str,
        org: str | None = None,
        *,
        replaced_by: str,
        jwks: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Replace the public keys of a client of `org` (any, if None) whole, keeping its id,
        role and scopes; `jwks` was checked by the caller (`check_jwks`). Its tokens are dropped
        in the same transaction, and a token issued meanwhile against the old keys is refused
        (`keys_version`, compared by `access_token`). No overlap: a switch without a gap is two
        replacements (old and new keys, then the new alone). Chained `client.keys_replaced`
        (ids, types and thumbprints, never a key's material), with the organization.

        Refused: an unknown client or another organization's (404); a revoked one (409)."""
        if not jwks:
            raise ValueError("a client keeps at least one key")
        now = _now()
        claim = self.keyed("replace_client_keys")
        found = Read(
            "SELECT org AS owner_org, revoked_at, jwks, keys_version "
            "FROM oauth_clients WHERE client_id = ?",
            (client_id,),
        )
        reads = [_tokens_of(client_id), self.key_lookup(claim, found)]
        with self._db.session(exclusive=True, reads=reads) as db:
            dropped, latest = db.found
            if claim is not None:
                claim.check_opening(latest[0])
            row = latest[0] if latest else None
            if (
                row is None
                or row["owner_org"] is None
                or (org is not None and row["owner_org"] != org)
            ):
                raise AuthError("no such client", 404)
            if row["revoked_at"] is not None:
                raise AuthError("this client is revoked: register a new one", 409)
            version = row["keys_version"]
            keys = (
                client_id,
                _canonical({"keys": list(jwks)}),
                (version or 0) + 1,
                now,
                version,
            )
            columns = ("jwks", "keys_version", "keys_replaced_at")
            writes: list[Write] = [
                Update(
                    "oauth_clients", ("client_id",), columns, (keys,), compared=("keys_version",)
                )
            ]
            replaced = {
                "client_id": client_id,
                "org": row["owner_org"],  # always, in both modes (conflict 3)
                "keys_before": _key_summary(_jwks(row)),
                "keys": _key_summary(jwks),
                "replaced_by": replaced_by,
                "replaced_at": now,
                "tokens_dropped": len(dropped),
            }
            (event,) = self._append_many(
                db, "client.keys_replaced", [(f"client:{client_id}", replaced)]
            )
            self.commit_event(db, claim, event, [*writes, *_tokens_dropped(dropped)])
        return replaced

    def replay_client(self, row: KeyRow, endpoint: str | None) -> Replay | None:
        """Public registration summaries. A moved token endpoint is never substituted."""
        registration = row.result_kind == "register_client"
        if len(row.ids) != (4 if registration else 3):
            return None
        kind = "client.registered" if registration else "client.keys_replaced"
        event = self.replay_event(row.ids[:3], kind, row.org, administrative=True)
        if event is None:
            return None
        answer = Replay(dict(event["payload"]))
        if row.ids[0] != f"client:{answer.body.get('client_id')}":
            return None
        if registration:
            if endpoint is not None and _key(endpoint) == row.ids[3]:
                answer.body["token_endpoint"] = endpoint
            else:
                answer.unavailable["token_endpoint"] = "not_kept"
        return answer

    def issue_token(
        self, client_id: str, scope: str, seconds: int, keys_version: int = 0
    ) -> tuple[str, int]:
        """A new access token for a client (already authenticated) and the scope it was granted;
        the secret and its expiry (Unix time). Stored hashed, with `keys_version`: the version
        of the client's key set its assertion was checked against (`client`), so a token issued
        while that set was being replaced is refused (`access_token`). Expired tokens are
        purged."""
        secret = "mat_" + secrets.token_urlsafe(32)
        now = int(clock.epoch_s())
        expires_at = now + seconds
        with self._db.session(exclusive=False) as db:
            db.all("DELETE FROM oauth_tokens WHERE expires_at <= ?", (now,))
            db.all(
                "INSERT INTO oauth_tokens (token_sha256, client_id, scope, expires_at, "
                "keys_version) VALUES (?, ?, ?, ?, ?)",
                (_key(secret), client_id, scope, expires_at, keys_version),
            )
        return secret, expires_at

    def access_token(self, secret: str) -> dict[str, Any] | None:
        """What an access token stands for, read from its client now (one join): None for an
        unknown or expired token, one whose client was revoked, or one issued against a key set
        the client's has replaced since."""
        with self._db.session(exclusive=False) as db:
            return db.one(
                "SELECT c.client_id, c.name, c.role, c.org, c.scopes AS registered, t.scope, "
                "t.expires_at FROM oauth_tokens t JOIN oauth_clients c "
                "ON c.client_id = t.client_id WHERE t.token_sha256 = ? AND t.expires_at > ? "
                "AND c.revoked_at IS NULL "
                "AND COALESCE(t.keys_version, 0) = COALESCE(c.keys_version, 0)",
                (_key(secret), int(clock.epoch_s())),
            )

    def subject_history(self, kind: str, subject_id: str, org: str | None) -> dict[str, Any] | None:
        """`<kind>:<subject_id>`'s chained events, oldest first (the newest `HISTORY_LIMIT`,
        `truncated` if there were more), if its row is `org`'s (any, if None: open mode, the
        command line); None for an unknown row or another organization's. Each event is
        attributed through the row it names (ADR-0008), and one whose payload names another
        organization than the row's is left out (fail closed). Never `seq` or hashes."""
        table, id_column, org_expression = SUBJECT_TABLES[kind]
        with self._db.session(exclusive=False) as db:
            row = db.one(
                f"SELECT {org_expression} AS org FROM {table} WHERE {id_column} = ?",
                (subject_id,),
            )
            if row is None:
                return None
            # A hold's NULL is the deployment's (every organization's), no one organization's.
            owner = row["org"]
            if org is not None and owner != org:
                return None
            rows = db.all(
                "SELECT event, payload, created_at FROM audit_events WHERE decision_id = ? "
                "ORDER BY seq DESC LIMIT ?",
                (f"{kind}:{subject_id}", HISTORY_LIMIT + 1),
            )
        events = []
        for found in reversed(rows[:HISTORY_LIMIT]):
            payload = json.loads(found["payload"])
            if "org" in payload and payload["org"] != owner:
                continue  # never shown here; LP-12g's verify reports such an event
            events.append({"event": found["event"], "at": found["created_at"], "payload": payload})
        return {
            "subject": f"{kind}:{subject_id}",
            "org": owner,
            "events": events,
            "truncated": len(rows) > HISTORY_LIMIT,
        }


def _key_status(row: Mapping[str, Any], now: str) -> str:
    """An API key's status at `now` (a `_now()` text), as `api_key` refuses it: revoked;
    expired (a key without an expiry is refused too); replaced (rotated, in its overlap); else
    active."""
    if row["revoked_at"] is not None:
        return "revoked"
    if not row["expires_at"] or row["expires_at"] <= now:
        return "expired"
    return "replaced" if row["replaced_by"] else "active"


def _jwks(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    keys: list[dict[str, Any]] = json.loads(row["jwks"])["keys"]
    return keys


def _key_summary(jwks: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """A client's keys as chained and listed: id, type and RFC 7638 thumbprint, which name a
    public key without repeating it."""
    return [{"kid": k["kid"], "kty": k["kty"], "thumbprint": _thumbprint(k)} for k in jwks]


def _thumbprint(jwk: Mapping[str, Any]) -> str:
    """RFC 7638: SHA-256 of the key's required members, in order, without whitespace."""
    members = ("e", "kty", "n") if jwk["kty"] == "RSA" else ("crv", "kty", "x", "y")
    body = json.dumps({m: jwk[m] for m in members}, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(body.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


# A key's row (`api_keys`), its columns in the order `_insert_key` gives them.
KEY_COLUMNS = (
    "id",
    "key_sha256",
    "name",
    "role",
    "org",
    "created_by",
    "created_at",
    "scopes",
    "expires_at",
    "preset",
)


def _tokens_of(client_id: str) -> Read:
    """A client's access tokens, locked in the opening (W's (b), ADR-0038): one an issue holds
    outside the lock (its purge of expired tokens) is `StoreBusy("row")` at once, never waited
    for under it."""
    return Read(
        "SELECT token_sha256 FROM oauth_tokens WHERE client_id = ?", (client_id,), lock=True
    )


def _tokens_dropped(found: Sequence[Mapping[str, Any]]) -> list[Write]:
    """The delete, by key, of the tokens `_tokens_of` read: none for none."""
    keys = tuple((row["token_sha256"],) for row in found)
    return [Delete("oauth_tokens", ("token_sha256",), keys)] if keys else []
