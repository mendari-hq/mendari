# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial A, Postgres only: forced row security, a non-owner login and an authenticated
transaction binding. Small projections in a disposable tests.conftest.db_target schema.

`Trial` is the superuser's side (provisioning, the trusted issuer of proofs and the independent
inspector). What it hands out with `connect` is an ordinary login that owns nothing.

**The proof** is HMAC-SHA256, under a key only the functions' owner can read, over length-prefixed
fields: the database login, the audience, the scope, the request id and the expiry. **The
binding** that `e7_scope_bind` installs is the scope behind a second HMAC, under a key made in the
database that never leaves it, over the login, the transaction's id, the backend's id and the
scope. It travels in an ordinary setting, which the login may edit: the policies take the scope
from `e7_scope_owner`, which recomputes that HMAC and answers NULL, so no row, for anything else.

**Single use** is a design of its own (ONCE). A transaction keeps its id when a savepoint is rolled
back, so a binding copied out of one still authenticates although the record of its proof is gone.
There the policies ask `e7_scope_once_owner`, which also wants that record to be visible.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

A, B = "clinic-a", "clinic-b"
TABLES = ("e7_scope_decisions", "e7_scope_inputs", "e7_scope_notes", "e7_scope_feedback")
# The rule each design's policies trust. "bound" and "once" are the candidates, the rest controls.
BOUND, ONCE, FIXED, PLAIN = "bound", "once", "fixed", "plain"
BINDING = "mendari.e7_scope"  # the setting that carries the authenticated binding
CHOICE = "mendari.e7_choice"  # a plain setting: what the PLAIN control trusts alone
LIFETIME_US = 60_000_000  # the longest a proof may have left when it is presented
COMMANDS = ("SELECT", "INSERT", "UPDATE", "DELETE")
OWN, LOGIN, MATE = "owner", "login", "mate"  # the trial's roles, by what they are for

_PATH = "pg_catalog, pg_temp"  # a definer's: nothing a caller can create comes first

# `string_agg` passes over NULL, so a NULL part gives no digest at all.
_MAC = """
    SELECT sha256(k.outer_pad || sha256(k.inner_pad || convert_to((
        SELECT string_agg(octet_length(p)::text || ':' || p, '' ORDER BY n)
        FROM unnest(parts) WITH ORDINALITY AS u(p, n)), 'UTF8')))
    FROM {s}.e7_scope_keys AS k WHERE k.name = which AND array_position(parts, NULL) IS NULL
"""
# `_if_assigned`: the bind assigned the transaction its id, so one without an id is unbound.
_OWNER = """
    SELECT CASE WHEN encode({s}.e7_scope_mac('binding', ARRAY['e7-scope-binding/1',
        session_user::text, pg_current_xact_id_if_assigned()::text, pg_backend_pid()::text,
        substr(v, 65)]), 'hex') = left(v, 64) THEN substr(v, 65) END
    FROM (SELECT current_setting('mendari.e7_scope', true)) AS t(v)
"""
# One condition that must be TRUE: a missing key or a NULL argument refuses as a wrong proof
# does, with one message. Digests are compared hashed, so a comparison's time says nothing.
_BIND = """
DECLARE
    now_us bigint := (extract(epoch FROM clock_timestamp()) * 1000000)::bigint;
BEGIN
    IF (expires_us > now_us AND expires_us <= now_us + {lifetime}
        AND {s}.e7_scope_owner() IS NULL
        AND sha256(proof) = sha256({s}.e7_scope_mac('proof', ARRAY['e7-scope-proof/1',
            session_user::text, '{audience}', scope, request, expires_us::text]))) IS NOT TRUE
    THEN
        RAISE EXCEPTION 'scope refused' USING ERRCODE = '28000';
    END IF;
    PERFORM set_config('mendari.e7_scope', encode({s}.e7_scope_mac('binding', ARRAY[
        'e7-scope-binding/1', session_user::text, pg_current_xact_id()::text,
        pg_backend_pid()::text, scope]), 'hex') || scope, true);
END;
"""
# The same, spending the request id, and the transaction's one binding, in the transaction.
_BIND_ONCE = """
BEGIN
    PERFORM {s}.e7_scope_bind(scope, request, expires_us, proof);
    INSERT INTO {s}.e7_scope_uses (request, xid, scope)
        VALUES (request, pg_current_xact_id(), scope) ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'scope refused' USING ERRCODE = '28000';
    END IF;
END;
"""
# The binding, while this transaction's record of a spent proof for that scope is there to see.
_ONCE_OWNER = """
    SELECT u.scope FROM {s}.e7_scope_uses AS u
    WHERE u.xid = pg_current_xact_id_if_assigned() AND u.scope = {s}.e7_scope_owner()
"""
# The control of one login per owner: the mapping decides, and the transaction must agree.
_FIXED = """
    SELECT org FROM {s}.e7_scope_logins
    WHERE login = session_user::text AND org = current_setting('mendari.e7_choice', true)
"""


@dataclass(frozen=True)
class Function:
    arguments: str
    returns: str
    language: str
    volatility: str
    definer: bool
    body: str
    granted: str | None  # the design under which the logins may call it


_PROOF_ARGUMENTS = "scope text, request text, expires_us bigint, proof bytea"
FUNCTIONS = {
    "e7_scope_mac": Function(
        "which text, parts text[]", "bytea", "sql", "STABLE", False, _MAC, None
    ),
    "e7_scope_owner": Function("", "text", "sql", "STABLE", True, _OWNER, BOUND),
    "e7_scope_bind": Function(_PROOF_ARGUMENTS, "void", "plpgsql", "VOLATILE", True, _BIND, BOUND),
    "e7_scope_bind_once": Function(
        _PROOF_ARGUMENTS, "void", "plpgsql", "VOLATILE", True, _BIND_ONCE, ONCE
    ),
    "e7_scope_once_owner": Function("", "text", "sql", "STABLE", True, _ONCE_OWNER, ONCE),
    "e7_scope_fixed_owner": Function("", "text", "sql", "STABLE", True, _FIXED, FIXED),
}
CONTROL_TABLES = ("e7_scope_keys", "e7_scope_uses", "e7_scope_logins")


@dataclass(frozen=True)
class Proof:
    scope: str
    request: str
    expires_us: int
    mac: bytes

    @property
    def params(self) -> tuple[str, str, int, bytes]:
        return self.scope, self.request, self.expires_us, self.mac


class Trial:
    """One disposable schema, its three roles and the superuser's connection to them."""

    def __init__(self, target: str, design: str = BOUND) -> None:
        self.target, self.design = target, design
        self.admin: psycopg.Connection[Any] = psycopg.connect(target, autocommit=True)
        self.schema = str(self._value("SELECT current_schema()"))
        run = uuid.uuid4().hex[:12]
        self.roles = {role: f"e7_scope_{role}_{run}" for role in (OWN, LOGIN, MATE)}
        self.audience = f"engine:{self.schema}"
        self._passwords = {role: secrets.token_hex(16) for role in (LOGIN, MATE)}
        self._key = secrets.token_bytes(32)

    def _value(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        row = self.admin.execute(query, params).fetchone()
        assert row is not None
        return row[0]

    def _in(self, text: str) -> str:
        """A fixed text for this schema. Nothing but the schema and constants goes in it."""
        return text.format(s=self.schema, audience=self.audience, lifetime=LIFETIME_US)

    # -- provisioning ------------------------------------------------------------------------

    def create(self) -> None:
        own, login, mate = (self.roles[role] for role in (OWN, LOGIN, MATE))
        self.admin.execute(f"CREATE ROLE {own} NOLOGIN NOINHERIT")
        for role, password in self._passwords.items():
            self.admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
                    sql.Identifier(self.roles[role]), sql.Literal(password)
                )
            )
        self.admin.execute(f"GRANT USAGE, CREATE ON SCHEMA {self.schema} TO {own}")
        self.admin.execute(f"GRANT USAGE ON SCHEMA {self.schema} TO {login}, {mate}")
        with self.admin.transaction():
            self.admin.execute(f"SET LOCAL ROLE {own}")
            self._tables()
            self._functions()
            self._policies()
        self.admin.execute(f"REVOKE CREATE ON SCHEMA {self.schema} FROM {own}")
        self._seed()

    def _tables(self) -> None:
        parent = "FOREIGN KEY (org, decision_id) REFERENCES e7_scope_decisions (org, id)"
        for table, columns in {
            "e7_scope_decisions": "id text NOT NULL, label text NOT NULL, PRIMARY KEY (org, id)",
            "e7_scope_inputs": "decision_id text NOT NULL, body text NOT NULL, "
            f"PRIMARY KEY (org, decision_id), {parent}",
            "e7_scope_notes": "id text NOT NULL, decision_id text NOT NULL, body text NOT NULL, "
            f"PRIMARY KEY (org, id), {parent}",
            "e7_scope_feedback": "id text NOT NULL, decision_id text NOT NULL, "
            f"rating text NOT NULL, PRIMARY KEY (org, id), {parent}",
        }.items():
            self.admin.execute(f"CREATE TABLE {table} (org text NOT NULL, {columns})")
        for table, columns in {
            "e7_scope_keys": "name text PRIMARY KEY, inner_pad bytea NOT NULL, "
            "outer_pad bytea NOT NULL",
            "e7_scope_uses": "request text PRIMARY KEY, xid xid8 NOT NULL UNIQUE, "
            "scope text NOT NULL",
            "e7_scope_logins": "login text PRIMARY KEY, org text NOT NULL",
        }.items():
            self.admin.execute(f"CREATE TABLE {table} ({columns})")

    def _functions(self) -> None:
        logins = f"{self.roles[LOGIN]}, {self.roles[MATE]}"
        for name, made in FUNCTIONS.items():
            signature = f"{self.schema}.{name}({made.arguments})"
            definer = "SECURITY DEFINER" if made.definer else "SECURITY INVOKER"
            self.admin.execute(
                f"CREATE FUNCTION {signature} RETURNS {made.returns} LANGUAGE {made.language} "
                f"{made.volatility} {definer} SET search_path = {_PATH} "
                f"AS $body${self._in(made.body)}$body$"
            )
            self.admin.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
            if made.granted == self.design:
                self.admin.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {logins}")

    @property
    def trusted(self) -> str:
        """Whose rows a policy lets through, as an expression."""
        return {
            BOUND: f"(SELECT {self.schema}.e7_scope_owner())",
            ONCE: f"(SELECT {self.schema}.e7_scope_once_owner())",
            FIXED: f"(SELECT {self.schema}.e7_scope_fixed_owner())",
            PLAIN: f"current_setting('{CHOICE}', true)",
        }[self.design]

    def _policies(self) -> None:
        logins = f"{self.roles[LOGIN]}, {self.roles[MATE]}"
        for table in TABLES:
            self.admin.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            self.admin.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            self.admin.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {logins}")
            for command in COMMANDS:
                using = "" if command == "INSERT" else f" USING (org = {self.trusted})"
                check = (
                    f" WITH CHECK (org = {self.trusted})" if command in ("INSERT", "UPDATE") else ""
                )
                self.admin.execute(
                    f"CREATE POLICY own_{command.lower()} ON {table} FOR {command} "
                    f"TO {logins}{using}{check}"
                )

    def _seed(self) -> None:
        """Equal natural keys under both owners, and one more decision that only B has. Every
        value of B's names B, so one that escapes can be recognised wherever it appears."""
        block = self._key.ljust(64, b"\0")
        self.admin.execute(
            "INSERT INTO e7_scope_keys VALUES ('proof', %s, %s)",
            (bytes(b ^ 0x36 for b in block), bytes(b ^ 0x5C for b in block)),
        )
        # Two independent random blocks made here, in the server: the key never leaves it.
        half = "sha256(uuid_send(gen_random_uuid()) || uuid_send(gen_random_uuid()))"
        self.admin.execute(
            f"INSERT INTO e7_scope_keys VALUES ('binding', {half} || {half}, {half} || {half})"
        )
        for role, org in ((LOGIN, A), (MATE, B)):
            self.admin.execute(
                "INSERT INTO e7_scope_logins VALUES (%s, %s)", (self.roles[role], org)
            )
        for org, ids in ((A, ("d1", "d2")), (B, ("d1", "d2", "only-b"))):
            for n in ids:
                self.admin.execute(
                    "INSERT INTO e7_scope_decisions VALUES (%s, %s, %s)", (org, n, f"{org} label")
                )
                self.admin.execute(
                    "INSERT INTO e7_scope_inputs VALUES (%s, %s, %s)", (org, n, f"{org} input")
                )
                for table, value in (("notes", "note"), ("feedback", "rating")):
                    self.admin.execute(
                        f"INSERT INTO e7_scope_{table} VALUES (%s, %s, %s, %s)",
                        (org, f"{value}-{n}", n, f"{org} {value}"),
                    )

    # -- the trusted issuer ------------------------------------------------------------------

    def now_us(self) -> int:
        """The server's clock, which is the one the proof is checked against."""
        return int(self._value("SELECT (extract(epoch FROM clock_timestamp()) * 1000000)::bigint"))

    def prove(
        self,
        scope: str,
        *,
        login: str = LOGIN,
        audience: str | None = None,
        left_us: int = LIFETIME_US // 2,
        key: bytes | None = None,
    ) -> Proof:
        request, expires = uuid.uuid4().hex, self.now_us() + left_us
        parts = (
            "e7-scope-proof/1",
            self.roles[login],
            audience or self.audience,
            scope,
            request,
            str(expires),
        )
        message = b"".join(b"%d:%s" % (len(p.encode()), p.encode()) for p in parts)
        return Proof(
            scope,
            request,
            expires,
            hmac.new(key or self._key, message, hashlib.sha256).digest(),
        )

    @property
    def bind(self) -> str:
        name = "e7_scope_bind_once" if self.design == ONCE else "e7_scope_bind"
        return f"SELECT {self.schema}.{name}(%s, %s, %s, %s)"

    def connect(self, login: str = LOGIN, url: str | None = None) -> psycopg.Connection[Any]:
        """A real session of a login that owns nothing, never a role switch. Through a pooler
        (`url`) no startup option goes, so every name the trial sends there is qualified."""
        user = {"user": self.roles[login], "password": self._passwords[login]}
        if url is None:
            return psycopg.connect(make_conninfo(self.target, **user), autocommit=True)
        database = self.admin.info.dbname
        return psycopg.connect(
            make_conninfo(url, dbname=database, **user), autocommit=True, prepare_threshold=None
        )

    # -- the independent inspector -----------------------------------------------------------

    def rows(self, table: str, org: str | None = None) -> list[tuple[Any, ...]]:
        """What is stored, past every policy."""
        found = self.admin.execute(f"SELECT * FROM {table}").fetchall()
        return sorted(row for row in found if org in (None, row[0]))

    def everything(self, org: str | None = None) -> dict[str, list[tuple[Any, ...]]]:
        return {table: self.rows(table, org) for table in TABLES}

    def mac(self, key: str, *parts: str | None) -> bytes | None:
        """The functions' own digest of `parts`, which no login may ask for."""
        found: bytes | None = self._value(
            f"SELECT {self.schema}.e7_scope_mac(%s, %s::text[])", (key, list(parts))
        )
        return found

    def sessions(self) -> int:
        return int(
            self._value(
                "SELECT count(*) FROM pg_stat_activity WHERE usename = ANY(%s)",
                (list(self.roles.values()),),
            )
        )

    def backend(self, conn: psycopg.Connection[Any]) -> int:
        """The backend that runs `conn`'s transaction: through a pooler, only until it ends."""
        row = conn.execute("SELECT pg_backend_pid()").fetchone()
        assert row is not None
        return int(row[0])

    def end(self, backends: set[int]) -> None:
        """End idle backends a pooler keeps for a login of this trial."""
        self.admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE pid = ANY(%s) AND usename = ANY(%s)",
            (list(backends), list(self.roles.values())),
        )

    def catalog(self) -> dict[str, Any]:
        """What the server says it enforces, for everything in the schema and for the roles."""
        names = list(self.roles.values())

        def read(query: str, *params: Any) -> list[tuple[Any, ...]]:
            return sorted(self.admin.execute(query, params).fetchall(), key=repr)

        with self.admin.transaction():
            # Expressions are printed qualified, whatever the session's own path.
            self.admin.execute("SET LOCAL search_path = pg_catalog")
            found: dict[str, Any] = {
                "relations": read(
                    "SELECT relname, relkind::text, pg_get_userbyid(relowner)::text, "
                    "relrowsecurity, relforcerowsecurity FROM pg_class "
                    "WHERE relnamespace = %s::regnamespace AND relkind IN ('r','p','v','m','f')",
                    self.schema,
                ),
                "policies": read(
                    "SELECT c.relname, p.polname, p.polcmd::text, p.polpermissive, "
                    "ARRAY(SELECT CASE WHEN r = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(r)::text END "
                    "FROM unnest(p.polroles) AS r ORDER BY 1), "
                    "pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid) "
                    "FROM pg_policy AS p JOIN pg_class AS c ON c.oid = p.polrelid "
                    "WHERE c.relnamespace = %s::regnamespace",
                    self.schema,
                ),
                "table_grants": read(
                    "SELECT c.relname, CASE WHEN a.grantee = 0 THEN 'PUBLIC' "
                    "ELSE pg_get_userbyid(a.grantee)::text END, a.privilege_type "
                    "FROM pg_class AS c, LATERAL aclexplode(c.relacl) AS a "
                    "WHERE c.relnamespace = %s::regnamespace AND c.relkind <> 'i' "
                    "AND a.grantee <> c.relowner",
                    self.schema,
                ),
                "column_grants": read(
                    "SELECT c.relname, t.attname FROM pg_attribute AS t "
                    "JOIN pg_class AS c ON c.oid = t.attrelid "
                    "WHERE c.relnamespace = %s::regnamespace AND t.attacl IS NOT NULL",
                    self.schema,
                ),
                "functions": read(
                    "SELECT proname, pg_get_userbyid(proowner)::text, prosecdef, "
                    "provolatile::text, proconfig, prosrc FROM pg_proc "
                    "WHERE pronamespace = %s::regnamespace",
                    self.schema,
                ),
                "function_grants": read(
                    "SELECT p.proname, CASE WHEN a.grantee = 0 THEN 'PUBLIC' "
                    "ELSE pg_get_userbyid(a.grantee)::text END "
                    "FROM pg_proc AS p, LATERAL aclexplode("
                    "coalesce(p.proacl, acldefault('f', p.proowner))) AS a "
                    "WHERE p.pronamespace = %s::regnamespace AND a.grantee <> p.proowner",
                    self.schema,
                ),
                "schema_grants": read(
                    "SELECT r.rolname::text, p FROM pg_roles AS r, "
                    "unnest(ARRAY['USAGE','CREATE']) AS p WHERE r.rolname = ANY(%s) "
                    "AND has_schema_privilege(r.oid, %s::regnamespace, p)",
                    names,
                    self.schema,
                ),
                "roles": read(
                    "SELECT rolname::text, rolcanlogin, rolsuper OR rolinherit OR rolcreaterole "
                    "OR rolcreatedb OR rolreplication OR rolbypassrls "
                    "FROM pg_roles WHERE rolname = ANY(%s)",
                    names,
                ),
                "memberships": read(
                    "SELECT pg_get_userbyid(roleid)::text, pg_get_userbyid(member)::text "
                    "FROM pg_auth_members WHERE pg_get_userbyid(roleid) = ANY(%s) "
                    "OR pg_get_userbyid(member) = ANY(%s)",
                    names,
                    names,
                ),
            }
        return found

    def expected(self) -> dict[str, Any]:
        own, login, mate = (self.roles[role] for role in (OWN, LOGIN, MATE))
        logins = sorted((login, mate))
        rule = {
            BOUND: f"(org = ( SELECT {self.schema}.e7_scope_owner() AS e7_scope_owner))",
            ONCE: f"(org = ( SELECT {self.schema}.e7_scope_once_owner() AS e7_scope_once_owner))",
            FIXED: f"(org = ( SELECT {self.schema}.e7_scope_fixed_owner() "
            "AS e7_scope_fixed_owner))",
            PLAIN: f"(org = current_setting('{CHOICE}'::text, true))",
        }[self.design]
        codes = {"SELECT": "r", "INSERT": "a", "UPDATE": "w", "DELETE": "d"}
        volatile = {"STABLE": "s", "VOLATILE": "v"}
        found: dict[str, list[tuple[Any, ...]]] = {
            "relations": [(table, "r", own, True, True) for table in TABLES]
            + [(table, "r", own, False, False) for table in CONTROL_TABLES],
            "policies": [
                (
                    table,
                    f"own_{command.lower()}",
                    codes[command],
                    True,
                    logins,
                    None if command == "INSERT" else rule,
                    rule if command in ("INSERT", "UPDATE") else None,
                )
                for table in TABLES
                for command in COMMANDS
            ],
            "table_grants": [
                (table, role, command)
                for table in TABLES
                for role in logins
                for command in COMMANDS
            ],
            "column_grants": [],
            "functions": [
                (
                    name,
                    own,
                    made.definer,
                    volatile[made.volatility],
                    [f"search_path={_PATH}"],
                    self._in(made.body),
                )
                for name, made in FUNCTIONS.items()
            ],
            "function_grants": [
                (name, role)
                for name, made in FUNCTIONS.items()
                if made.granted == self.design
                for role in logins
            ],
            "schema_grants": [(role, "USAGE") for role in (own, login, mate)],
            "roles": [(own, False, False), (login, True, False), (mate, True, False)],
            "memberships": [],
        }
        return {name: sorted(rows, key=repr) for name, rows in found.items()}

    def drift(self) -> list[str]:
        """The parts of the catalog that are not exactly what the design says."""
        found, expected = self.catalog(), self.expected()
        return [name for name in expected if found[name] != expected[name]]

    # -- teardown ----------------------------------------------------------------------------

    def drop(self, grace: int) -> int:
        """Drop the roles and all they own. Answers how many of their sessions were left, after
        `grace` looks: a closed session's backend takes a moment to leave the view."""
        for _ in range(grace):
            left = self.sessions()
            if not left:
                break
            threading.Event().wait(0.05)
        names = list(self.roles.values())
        self.admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = ANY(%s)",
            (names,),
        )
        present = self.admin.execute(
            "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (names,)
        ).fetchall()
        for (name,) in present:
            self.admin.execute(f"DROP OWNED BY {name} CASCADE")
        for (name,) in present:
            self.admin.execute(f"DROP ROLE {name}")
        return left


@contextmanager
def trial(target: str, design: str = BOUND, *, grace: int = 200) -> Iterator[Trial]:
    """A trial whose roles are always dropped, and which fails if a session of theirs is left."""
    made = Trial(target, design)
    try:
        try:
            made.create()
            yield made
        finally:
            left = made.drop(grace)
    finally:
        made.admin.close()
    assert left == 0, f"{left} sessions of the trial's logins were left open"
