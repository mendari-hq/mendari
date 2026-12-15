# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial A on Postgres: what forced row security, a non-owner login and an
authenticated transaction binding let a caller with raw SQL reach. Evidence only, on disposable
projections (tests/support/e7_scope_trial.py): no store opens them."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row

from mendari.core import db as db_module
from mendari.core.db import Bounds, Read
from tests.support import e7_scope_trial as scope
from tests.support import round_trips
from tests.support.e7_scope_trial import (
    BINDING,
    BOUND,
    CHOICE,
    FIXED,
    LIFETIME_US,
    MATE,
    ONCE,
    PLAIN,
    TABLES,
    A,
    B,
    Proof,
    Trial,
)
from tests.support.released import postgres

Login = psycopg.Connection[Any]
POOLER_URL = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()
REFUSED = (
    "28000",
    "scope refused",
    None,
)  # the one answer to every proof that is not accepted: code, message, detail
BOTH = pytest.mark.parametrize("made", [BOUND, ONCE], indirect=True)
SINGLE_USE = pytest.mark.parametrize("made", [ONCE], indirect=True)
MISSING_POOLED = "MISSING EVIDENCE for ADR-0041 trial A, the pooled path: "


@pytest.fixture
def pg_target(db_target: str) -> str:
    if not postgres(db_target):
        pytest.skip("SQLite has no logins and no row security: ADR-0041 tries it separately")
    return db_target


@pytest.fixture
def made(pg_target: str, request: pytest.FixtureRequest) -> Iterator[Trial]:
    with scope.trial(pg_target, getattr(request, "param", BOUND)) as trial:
        yield trial


def begin(conn: Login, trial: Trial, proof: Proof | None = None, mode: str = "") -> None:
    with conn.pipeline():
        conn.execute(f"BEGIN {mode}")
        if proof is not None:
            conn.execute(trial.bind, proof.params)


def seen(conn: Login, trial: Trial) -> dict[str, set[str]]:
    """Every owner each table shows to a query with no predicate at all."""
    return {
        table: {row[0] for row in conn.execute(f"SELECT org FROM {trial.schema}.{table}")}
        for table in TABLES
    }


def put(conn: Login, value: str, local: bool = True) -> None:
    conn.execute("SELECT set_config(%s, %s, %s)", (BINDING, value, local))


def held(conn: Login) -> str:
    """The binding, which its login may read and copy."""
    row = conn.execute("SELECT current_setting(%s)", (BINDING,)).fetchone()
    assert row is not None
    return str(row[0])


def shown_with_an_id(conn: Login, trial: Trial) -> dict[str, set[str]]:
    """What is seen once the transaction has an id. One without is unbound whatever it holds."""
    conn.execute("SELECT pg_current_xact_id()")
    return seen(conn, trial)


def only(*owners: str) -> dict[str, set[str]]:
    return {table: set(owners) for table in TABLES}


def tried(conn: Login, query: str, params: tuple[Any, ...] = ()) -> tuple[Any, ...]:
    """All that a caller can learn from one statement, its transaction going on as it was."""
    conn.execute("SAVEPOINT tried")
    try:
        cursor = conn.execute(query, params or None)
        answer: tuple[Any, ...] = (
            cursor.rowcount,
            cursor.fetchall() if cursor.description else None,
        )
    except psycopg.Error as error:
        diag = error.diag
        answer = (diag.sqlstate, diag.message_primary, diag.message_detail, diag.message_hint)
    conn.execute("ROLLBACK TO tried")
    conn.execute("RELEASE tried")
    return answer


def refused(conn: Login, query: str, params: tuple[Any, ...] = ()) -> tuple[Any, ...]:
    """The code, message and detail of a statement that must fail, its transaction rolled back."""
    with pytest.raises(psycopg.Error) as caught:
        conn.execute(query, params)
    conn.execute("ROLLBACK")
    diag = caught.value.diag
    return diag.sqlstate, diag.message_primary, diag.message_detail


# -- the catalog, and the controls -----------------------------------------------------------


@BOTH
def test_the_catalog_is_what_the_design_says(made: Trial) -> None:
    assert made.drift() == []
    found = made.catalog()
    covered = {row[0]: row for row in found["relations"] if row[0] in TABLES}
    assert set(covered) == set(TABLES)
    for _, _, owner, enabled, forced in covered.values():
        assert (owner, enabled, forced) == (made.roles[scope.OWN], True, True)
    assert all(permissive and "PUBLIC" not in roles for _, _, _, permissive, roles, *_ in
               found["policies"])  # fmt: skip
    assert found["memberships"] == []
    with closing(made.connect()) as conn:
        assert conn.execute("SELECT session_user::text, current_user::text").fetchone() == (
            made.roles[scope.LOGIN],
            made.roles[scope.LOGIN],
        )
        own = made.roles[scope.OWN]
        for query in (
            f"SET ROLE {own}",
            f"SET SESSION AUTHORIZATION {own}",
            f"ALTER TABLE {made.schema}.e7_scope_notes DISABLE ROW LEVEL SECURITY",
            f"DROP POLICY own_select ON {made.schema}.e7_scope_notes",
            f"TRUNCATE {made.schema}.e7_scope_feedback",
            f"CREATE TABLE {made.schema}.e7_scope_mine (org text)",
            f"SELECT * FROM {made.schema}.e7_scope_keys",
            f"SELECT * FROM {made.schema}.e7_scope_uses",
            f"SELECT {made.schema}.e7_scope_mac('binding', ARRAY['x'])",
            f"ALTER ROLE {made.roles[scope.LOGIN]} BYPASSRLS",
        ):
            conn.execute("BEGIN")
            assert refused(conn, query)[0] == "42501", query


def test_a_plain_setting_leaks_and_the_binding_does_not(pg_target: str) -> None:
    """The negative control: a catalog exactly as designed, and the login names its owner."""
    with scope.trial(pg_target, PLAIN) as control, closing(control.connect()) as conn:
        assert control.drift() == []
        conn.execute("BEGIN")
        assert seen(conn, control) == only()  # a missing predicate alone is caught
        for owner in (A, B):
            conn.execute("SELECT set_config(%s, %s, true)", (CHOICE, owner))
            assert seen(conn, control) == only(owner)
        conn.execute(f"UPDATE {control.schema}.e7_scope_notes SET body = 'taken'")
        conn.execute("COMMIT")
        assert {row[3] for row in control.rows("e7_scope_notes", B)} == {"taken"}
    with scope.trial(pg_target) as bound, closing(bound.connect()) as conn:
        before = bound.everything()
        conn.execute("BEGIN")
        for name in (CHOICE, BINDING):
            conn.execute("SELECT set_config(%s, %s, true)", (name, B))
            assert seen(conn, bound) == only()
        assert conn.execute("UPDATE e7_scope_notes SET body = 'taken'").rowcount == 0
        conn.execute("COMMIT")
        assert bound.everything() == before


def test_a_fixed_login_for_each_owner_confines_too(pg_target: str) -> None:
    """The other control. Its scope comes from the login, so it needs a login an owner."""
    with scope.trial(pg_target, FIXED) as control:
        assert control.drift() == []
        for login, own, foreign in ((scope.LOGIN, A, B), (MATE, B, A)):
            with closing(control.connect(login)) as conn:
                conn.execute("BEGIN")
                assert seen(conn, control) == only()
                for owner, expected in ((own, only(own)), (foreign, only()), (own, only(own))):
                    conn.execute("SELECT set_config(%s, %s, true)", (CHOICE, owner))
                    assert seen(conn, control) == expected
                conn.execute("COMMIT")
                assert seen(conn, control) == only()


# -- what a bound login can reach ------------------------------------------------------------


@BOTH
def test_reads_joins_counts_and_prepared_statements(made: Trial) -> None:
    join = (
        "SELECT d.org, n.org, f.org, i.org, d.id FROM e7_scope_decisions AS d "
        "FULL JOIN e7_scope_notes AS n ON n.decision_id = d.id "
        "FULL JOIN e7_scope_feedback AS f ON f.decision_id = d.id "
        "FULL JOIN e7_scope_inputs AS i ON i.decision_id = d.id"
    )
    owns = {A: ["d1", "d2"], B: ["d1", "d2", "only-b"]}
    with closing(made.connect()) as conn:
        conn.prepare_threshold = 0  # each statement below is prepared, and reused under B
        for plans in ("force_generic_plan", "force_custom_plan"):
            conn.execute("SELECT set_config('plan_cache_mode', %s, false)", (plans,))
            for owner in (A, B, None, A):
                ids = owns.get(owner or "", [])
                begin(conn, made, made.prove(owner) if owner else None)
                assert sorted(conn.execute(join).fetchall()) == [(owner,) * 4 + (n,) for n in ids]
                for table in TABLES:
                    assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (len(ids),)
                    assert conn.execute(
                        f"SELECT count(*) FROM {table} WHERE org = %s", (B,)
                    ).fetchone() == (len(ids) if owner == B else 0,)
                assert conn.execute(
                    "SELECT org, label FROM e7_scope_decisions WHERE id = %s", ("only-b",)
                ).fetchall() == ([(B, f"{B} label")] if owner == B else [])
                with conn.cursor().copy("COPY e7_scope_notes TO STDOUT") as copied:
                    lines = b"".join(bytes(part) for part in copied).decode().splitlines()
                assert [line.split("\t")[0] for line in lines] == [owner] * len(ids)
                conn.execute("COMMIT")


def test_a_callers_own_code_and_settings_see_no_foreign_row(made: Trial) -> None:
    """A cheap function of the caller's would run before a slower filter: the policy is a
    barrier, so it is handed only the owner's rows. Turning row security off is an error."""
    notices: list[str] = []
    with closing(made.connect()) as conn:
        conn.add_notice_handler(lambda diag: notices.append(diag.message_primary or ""))
        begin(conn, made, made.prove(A))
        conn.execute(
            "CREATE FUNCTION pg_temp.tell(v text) RETURNS boolean LANGUAGE plpgsql COST 0.0001 "
            "AS $$ BEGIN RAISE NOTICE '%', v; RETURN true; END; $$"
        )
        conn.execute("SELECT 1 FROM e7_scope_decisions WHERE pg_temp.tell(org || '/' || id)")
        assert sorted(notices) == [f"{A}/d1", f"{A}/d2"]
        # A cast that fails says the value it failed on.
        failed = tried(conn, "SELECT 1 FROM e7_scope_notes WHERE body::int = 1")
        assert failed[0] == "22P02" and B not in repr(failed)
        conn.execute("SET LOCAL row_security = off")
        assert tried(conn, "SELECT count(*) FROM e7_scope_notes")[0] == "42501"
        conn.execute("ROLLBACK")


@BOTH
def test_writes_stay_with_their_owner_and_tell_nothing_of_another(made: Trial) -> None:
    foreign = made.everything(B)
    with closing(made.connect()) as conn:
        begin(conn, made, made.prove(A))

        # A row for B is refused before any key is looked at: taken or not, the same answer.
        row = "INSERT INTO e7_scope_decisions VALUES (%s, %s, 'x')"
        for conflict in (
            "",
            " ON CONFLICT DO NOTHING",
            " ON CONFLICT (org, id) DO UPDATE SET label = 'x'",
        ):
            answers = {tried(conn, row + conflict, (B, n)) for n in ("only-b", "absent")}
            assert len(answers) == 1 and answers.pop()[0] == "42501"
        child = "INSERT INTO e7_scope_notes VALUES (%s, %s, %s, 'x')"
        answers = {tried(conn, child, (B, "new", n)) for n in ("only-b", "absent")}
        assert len(answers) == 1 and answers.pop()[0] == "42501"

        # A parent only B has is, to A, a parent that is not there.
        for query in (
            f"INSERT INTO e7_scope_notes VALUES ('{A}', 'new', %s, 'x')",
            "UPDATE e7_scope_notes SET decision_id = %s WHERE id = 'note-d1'",
            f"INSERT INTO e7_scope_inputs VALUES ('{A}', %s, 'x')",
        ):
            known, absent = (tried(conn, query, (n,)) for n in ("only-b", "absent"))
            assert known[0] == "23503"
            assert repr(known).replace("only-b", "absent") == repr(absent)

        # No row moves to another owner, and none of another's is found to change or delete.
        for table in TABLES:
            assert tried(conn, f"UPDATE {table} SET org = %s", (B,))[0] == "42501"
            assert tried(conn, f"UPDATE {table} SET org = org WHERE org = %s", (B,)) == (0, None)
            assert tried(conn, f"DELETE FROM {table} WHERE org = %s RETURNING *", (B,)) == (0, [])
            assert tried(conn, f"SELECT * FROM {table} WHERE org = %s FOR UPDATE", (B,)) == (0, [])
            updated = tried(conn, f"UPDATE {table} SET org = org RETURNING org")
            assert updated == (2, [(A,), (A,)])

        # An upsert on a key both owners have, then the deletes, touch A's alone.
        upserted = conn.execute(
            "INSERT INTO e7_scope_decisions VALUES (%s, 'd1', 'mine'), (%s, 'only-b', 'mine') "
            "ON CONFLICT (org, id) DO UPDATE SET label = excluded.label RETURNING org, id, label",
            (A, A),
        ).fetchall()
        assert upserted == [(A, "d1", "mine"), (A, "only-b", "mine")]
        conn.execute("COMMIT")
        assert {row[1]: row[2] for row in made.rows("e7_scope_decisions", A)} == {
            "d1": "mine",
            "d2": f"{A} label",
            "only-b": "mine",
        }
        assert made.everything(B) == foreign

        begin(conn, made, made.prove(A))
        for table in reversed(TABLES):
            gone = conn.execute(f"DELETE FROM {table} RETURNING org").fetchall()
            assert {row[0] for row in gone} == {A}
        conn.execute("COMMIT")
        assert made.everything(A) == {table: [] for table in TABLES}
        assert made.everything(B) == foreign

        # With no scope there is nothing to write as, or to.
        conn.execute("BEGIN")
        assert tried(conn, row, (A, "unbound"))[0] == "42501"
        assert tried(conn, "DELETE FROM e7_scope_notes") == (0, None)
        conn.execute("COMMIT")
        assert made.everything() == {table: foreign[table] for table in TABLES}


# -- the proof -------------------------------------------------------------------------------


@BOTH
def test_only_a_proof_for_this_login_audience_scope_and_time_binds(made: Trial) -> None:
    good = made.prove(A)
    flipped = bytes([good.mac[0] ^ 1]) + good.mac[1:]
    wrong: dict[str, Proof] = {
        "forged under another key": made.prove(B, key=b"k" * 32),
        "a digest one bit off": Proof(A, good.request, good.expires_us, flipped),
        "no digest": Proof(A, good.request, good.expires_us, b""),
        "another scope": Proof(B, good.request, good.expires_us, good.mac),
        "another request": Proof(A, "other", good.expires_us, good.mac),
        "a later expiry": Proof(A, good.request, good.expires_us + 1, good.mac),
        # Length prefixes: the same text cut between two fields elsewhere is another message.
        "a moved boundary": Proof(A + good.request[0], good.request[1:], good.expires_us, good.mac),
        "expired": made.prove(A, left_us=-1),
        "too long a life": made.prove(A, left_us=2 * LIFETIME_US),
        "the registry's audience": made.prove(A, audience=f"registry:{made.schema}"),
        "another deployment's audience": made.prove(A, audience="engine:elsewhere"),
        "another login's": made.prove(A, login=MATE),
    }
    with closing(made.connect()) as conn:
        for why, proof in wrong.items():
            conn.execute("BEGIN")
            assert refused(conn, made.bind, proof.params) == REFUSED, why
            begin(conn, made)
            assert seen(conn, made) == only(), why
            conn.execute("COMMIT")
        for n in range(4):  # a missing argument refuses, and never passes as "not false"
            conn.execute("BEGIN")
            params = tuple(None if n == at else value for at, value in enumerate(good.params))
            assert refused(conn, made.bind, params) == REFUSED
        # A caller's own relation of the key table's name is not the one the function reads.
        conn.execute(
            "CREATE TEMP TABLE e7_scope_keys AS SELECT 'proof'::text AS name, "
            "repeat('6', 64)::bytea AS inner_pad, repeat(chr(92) || '134', 64)::bytea AS outer_pad"
        )
        conn.execute("SET search_path = pg_temp")
        conn.execute("BEGIN")
        assert refused(conn, made.bind, made.prove(A, key=b"\0").params) == REFUSED
        begin(conn, made, good)
        assert seen(conn, made) == only(A)
        conn.execute("COMMIT")
        # What the server shows of the statement holds the placeholders, not the proof.
        said = made.admin.execute(
            "SELECT query FROM pg_stat_activity WHERE usename = %s", (made.roles[scope.LOGIN],)
        ).fetchall()
        assert good.mac.hex() not in repr(said) and good.request not in repr(said)


@BOTH
def test_the_key_gone_refuses(made: Trial) -> None:
    made.admin.execute("DELETE FROM e7_scope_keys WHERE name = 'proof'")
    with closing(made.connect()) as conn:
        conn.execute("BEGIN")
        assert refused(conn, made.bind, made.prove(A).params) == REFUSED


def test_a_replayed_proof(made: Trial) -> None:
    """`e7_scope_bind` keeps no record, so a proof binds again until it expires, for its own
    login and to its own scope only."""
    proof = made.prove(A)
    with closing(made.connect()) as conn, closing(made.connect(MATE)) as mate:
        for _ in range(2):
            begin(conn, made, proof)
            assert seen(conn, made) == only(A)
            conn.execute("COMMIT")
        mate.execute("BEGIN")
        assert refused(mate, made.bind, proof.params) == REFUSED


@SINGLE_USE
def test_a_single_use_proof_is_spent_by_a_commit(made: Trial) -> None:
    once = made.prove(A)
    spent = "SELECT count(*) FROM e7_scope_uses"
    with closing(made.connect()) as conn:
        # Pins a gap: whatever rolls the record back leaves the proof unspent, so what was read
        # under it can be read again until it expires.
        for undo in ("ROLLBACK", "ROLLBACK TO s; COMMIT"):
            conn.execute("BEGIN")
            conn.execute("SAVEPOINT s")
            conn.execute(made.bind, once.params)
            assert seen(conn, made) == only(A)
            conn.execute(undo)
            assert made.admin.execute(spent).fetchone() == (0,)
        begin(conn, made, once)
        assert seen(conn, made) == only(A)
        # A second proof in the transaction is refused, even with the first binding cleared.
        put(conn, "")
        assert tried(conn, made.bind, made.prove(B).params)[:3] == REFUSED
        conn.execute("COMMIT")
        assert made.admin.execute(spent).fetchone() == (1,)
        conn.execute("BEGIN")
        assert refused(conn, made.bind, once.params) == REFUSED
        conn.execute("BEGIN READ ONLY")
        assert refused(conn, made.bind, made.prove(A).params)[0] == "25006"


def copied_out(conn: Login, trial: Trial, proof: Proof) -> str:
    """The binding `proof` gives, its savepoint rolled back and only the copy kept."""
    conn.execute("SAVEPOINT s")
    conn.execute(trial.bind, proof.params)
    binding = held(conn)
    assert seen(conn, trial) == only(proof.scope)
    conn.execute("ROLLBACK TO s")
    assert seen(conn, trial) == only()
    return binding


def test_a_binding_copied_out_of_a_savepoint_still_binds(made: Trial) -> None:
    """Pins a gap of the plain binding: the transaction keeps its id, so a copy outlives the
    savepoint, and a caller that has two proofs goes from one scope to the other."""
    with closing(made.connect()) as conn:
        conn.execute("BEGIN")
        copies = {owner: copied_out(conn, made, made.prove(owner)) for owner in (A, B)}
        for owner in (A, B, A):
            put(conn, copies[owner])
            assert seen(conn, made) == only(owner)
        conn.execute("COMMIT")


@SINGLE_USE
def test_a_single_use_binding_dies_with_its_record(made: Trial) -> None:
    """The same copies, where the binding holds only while its proof's record can be seen: no
    proof is used in a transaction that commits without spending it."""
    before = made.everything()
    proofs = {owner: made.prove(owner) for owner in (A, B)}
    update = "UPDATE e7_scope_notes SET body = 'taken'"
    with closing(made.connect()) as conn:
        for _ in range(3):
            conn.execute("BEGIN")
            copies = {owner: copied_out(conn, made, proof) for owner, proof in proofs.items()}
            for copy in copies.values():
                put(conn, copy)
                assert seen(conn, made) == only()
                assert conn.execute(update).rowcount == 0
            conn.execute("COMMIT")
        assert made.everything() == before
        # Another proof's record, in the same transaction, does not revive a copy either.
        conn.execute("BEGIN")
        copy = copied_out(conn, made, proofs[A])
        conn.execute(made.bind, proofs[B].params)
        put(conn, copy)
        assert seen(conn, made) == only()
        # A savepoint that is kept keeps its binding.
        put(conn, "")
        conn.execute("ROLLBACK")
        conn.execute("BEGIN")
        conn.execute("SAVEPOINT s")
        conn.execute(made.bind, proofs[B].params)
        conn.execute("RELEASE s")
        assert seen(conn, made) == only(B)
        conn.execute("COMMIT")
        # Nor does the record an earlier transaction left for the same scope.
        conn.execute("BEGIN")
        put(conn, copied_out(conn, made, made.prove(B)))
        assert seen(conn, made) == only()
        conn.execute("ROLLBACK")


@BOTH
def test_each_part_of_the_binding_is_checked(made: Trial) -> None:
    """One part wrong at a time, under the real key. No caller can make these: a transaction's id
    is never another's, so only the inspector can hold it still and change the login or backend."""
    with closing(made.connect()) as conn:
        begin(conn, made, made.prove(A))
        binding = held(conn)
        row = conn.execute("SELECT pg_current_xact_id()::text").fetchone()
        assert row is not None
        parts = ("e7-scope-binding/1", made.roles[scope.LOGIN], row[0], str(made.backend(conn)), A)

        def forged(key: str, *given: str) -> str:
            digest = made.mac(key, *given)
            assert digest is not None
            return digest.hex() + given[-1]

        assert forged("binding", *parts) == binding
        put(conn, forged("binding", *parts))
        assert seen(conn, made) == only(A)
        wrong = {
            "version": ("e7-scope-binding/2", *parts[1:]),
            "login": (parts[0], made.roles[MATE], *parts[2:]),
            "transaction": (*parts[:2], str(int(parts[2]) + 1), *parts[3:]),
            "backend": (*parts[:3], str(int(parts[3]) + 1), parts[4]),
        }
        for what, given in wrong.items():
            put(conn, forged("binding", *given))
            assert seen(conn, made) == only(), what
        put(conn, forged("proof", *parts))  # the issuer's key makes no binding
        assert seen(conn, made) == only()
        conn.execute("ROLLBACK")


@BOTH
def test_a_missing_part_has_no_digest(made: Trial) -> None:
    """The digest of the parts that are there is not an answer for the parts that are not."""
    good = made.prove(A)
    there = (made.roles[scope.LOGIN], made.audience, A, str(good.expires_us))
    short = made.mac("proof", "e7-scope-proof/1", *there)
    assert short is not None
    assert made.mac("proof", "e7-scope-proof/1", *there[:3], None, there[3]) is None
    with closing(made.connect()) as conn:
        conn.execute("BEGIN")
        assert refused(conn, made.bind, (A, None, good.expires_us, short)) == REFUSED


@BOTH
def test_editing_the_setting_after_binding_never_widens(made: Trial) -> None:
    with (
        closing(made.connect()) as conn,
        closing(made.connect()) as other,
        closing(made.connect(MATE)) as mate,
    ):
        begin(conn, made, made.prove(A))
        binding = held(conn)
        assert binding.endswith(A)
        digest = binding[:64]
        for value in ("", B, digest, digest + B, "0" * 64 + A, binding + " ", binding.upper()):
            put(conn, value)
            assert seen(conn, made) == only(), value
            # The scope is gone for writes too, not only for reads.
            assert tried(
                conn, "INSERT INTO e7_scope_decisions VALUES (%s, 'x', 'x')", (A,)
            )[0] == "42501"  # fmt: skip
        put(conn, binding)  # its own binding, in its own transaction: what it had
        assert seen(conn, made) == only(A)
        # Bound once: a second good proof is refused while the first holds.
        assert tried(conn, made.bind, made.prove(B).params)[:3] == REFUSED

        # While this transaction is open, its binding is nothing on another backend or login.
        for elsewhere in (other, mate):
            begin(elsewhere, made, None)
            put(elsewhere, binding)
            assert shown_with_an_id(elsewhere, made) == only()
            elsewhere.execute("ROLLBACK")
        # Kept for the session, it is nothing in the same backend's next transaction.
        put(conn, binding, local=False)
        conn.execute("COMMIT")
        begin(conn, made)
        assert held(conn) == binding
        assert shown_with_an_id(conn, made) == only()
        conn.execute("COMMIT")
        assert seen(conn, made) == only()  # nor outside one


# -- one backend, and a transaction's ends ---------------------------------------------------


def walk(conn: Login, trial: Trial) -> set[int]:
    """A, B, unbound and A again, over every way a transaction ends. The backends it ran on."""
    pids: set[int] = set()

    def shows(*owners: str) -> None:
        assert seen(conn, trial) == only(*owners)
        pids.add(trial.backend(conn))

    def unbound() -> None:
        begin(conn, trial)
        shows()
        conn.execute("COMMIT")

    for end in ("COMMIT", "ROLLBACK"):
        for owner in (A, B):
            begin(conn, trial, trial.prove(owner))
            shows(owner)
            conn.execute(end)
        unbound()
    begin(conn, trial, trial.prove(A))
    shows(A)
    with pytest.raises(psycopg.errors.DivisionByZero):
        conn.execute("SELECT 1 / 0")
    with pytest.raises(psycopg.errors.InFailedSqlTransaction):
        conn.execute(f"SELECT count(*) FROM {trial.schema}.e7_scope_notes")
    conn.execute("COMMIT")  # an aborted transaction's COMMIT rolls back
    unbound()
    # A savepoint's end puts the setting back as it was. A copy kept by the caller is another
    # matter: test_a_binding_copied_out_of_a_savepoint_still_binds.
    begin(conn, trial)
    conn.execute("SAVEPOINT s")
    conn.execute(trial.bind, trial.prove(A).params)
    shows(A)
    conn.execute("ROLLBACK TO s")
    shows()
    conn.execute(trial.bind, trial.prove(B).params)
    conn.execute("SAVEPOINT s")
    conn.execute("SELECT set_config(%s, '', true)", (BINDING,))
    shows()
    conn.execute("ROLLBACK TO s")
    shows(B)
    conn.execute("COMMIT")
    unbound()
    begin(conn, trial, trial.prove(A))
    shows(A)
    conn.execute("COMMIT")
    unbound()
    return pids


@BOTH
def test_scope_never_outlives_its_transaction_on_one_backend(made: Trial) -> None:
    before = made.everything()
    with closing(made.connect()) as conn:
        assert walk(conn, made) == {conn.info.backend_pid}
        first = conn.info.backend_pid
        begin(conn, made, made.prove(A))
        binding = held(conn)
    with closing(made.connect()) as again:
        assert again.info.backend_pid != first
        begin(again, made)
        assert seen(again, made) == only()
        put(again, binding)
        assert shown_with_an_id(again, made) == only()
        again.execute("COMMIT")
        # Two owners at once, on two backends of one login.
        with closing(made.connect()) as beside:
            begin(again, made, made.prove(A))
            begin(beside, made, made.prove(B))
            assert (seen(again, made), seen(beside, made)) == (only(A), only(B))
            again.execute("COMMIT")
            assert seen(beside, made) == only(B)
            beside.execute("COMMIT")
    assert made.everything() == before


@BOTH
def test_the_walk_through_a_pooler(made: Trial) -> None:
    """Through PgBouncer in transaction mode, as a deployment's login. Skipped, the pooled path
    is evidence this trial does not have."""
    if not POOLER_URL:
        pytest.skip(f"{MISSING_POOLED}MENDARI_TEST_POOLER_URL is not set")
    psycopg.connect(POOLER_URL, autocommit=True).close()  # the pooler itself must answer
    try:
        conn = made.connect(url=POOLER_URL)
    except psycopg.OperationalError as error:
        if "auth" not in str(error) and "no such user" not in str(error):
            raise
        pytest.skip(f"{MISSING_POOLED}the pooler cannot authenticate the trial's own login")
    before = made.everything()
    with closing(conn), closing(made.connect(url=POOLER_URL)) as peer:
        backends = walk(conn, made)
        # One backend lent from client to client, the first client still connected.
        lent: dict[int, set[int]] = {}
        for n, (client, owner) in enumerate(((conn, A), (peer, B), (conn, None), (peer, A))):
            begin(client, made, made.prove(owner) if owner else None)
            assert seen(client, made) == (only(owner) if owner else only())
            lent.setdefault(made.backend(client), set()).add(n)
            client.execute("COMMIT")
        assert list(lent.values()) == [{0, 1, 2, 3}]
        # And two at once, where each client has a backend of its own.
        begin(conn, made, made.prove(A))
        begin(peer, made, made.prove(B))
        assert (seen(conn, made), seen(peer, made)) == (only(A), only(B))
        backends |= {made.backend(conn), made.backend(peer)}
        assert len(backends | set(lent)) == 2
        conn.execute("COMMIT")
        peer.execute("COMMIT")
    made.end(backends)  # the pooler keeps them for its next client: they are not a leak
    assert made.everything() == before


# -- the database layer's opening ------------------------------------------------------------


def opening(
    made: Trial, begins: str, read: Read, proof: Proof | None
) -> list[tuple[str, str, tuple[Any, ...]]]:
    """core/db.py's converted opening, with the binding after the transaction's bounds and
    before the statement that asks for the advisory lock."""
    statements = db_module._opening_statements(begins, "", [read])
    at = [role for role, _, _ in statements].index("arrived")
    bind = [("bind", made.bind.replace("%s", "?"), proof.params)] if proof else []
    return [*statements[:at], *bind, *statements[at:]]


def test_the_binding_rides_in_the_opening_pipeline(made: Trial) -> None:
    key = 41_000_007
    locked = Bounds().begin("READ COMMITTED", lock_key=key)
    read = Read("SELECT org, id FROM e7_scope_decisions WHERE id = ?", ("d1",))
    held = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = %s"
    counter = round_trips.install()
    try:
        with closing(made.connect()) as conn:
            conn.row_factory = dict_row
            pid = conn.info.backend_pid
            # Proofs are the issuer's work, on its own connection: made outside the count.
            for proof, expected in ((None, []), (made.prove(A), [{"org": A, "id": "d1"}])):
                statements = opening(made, locked, read, proof)
                with counter.measure() as measured:
                    rows = db_module._pipelined(conn, statements, None)
                assert measured.round_trips == 1
                assert rows[-2] == expected
                assert made.admin.execute(held, (pid,)).fetchone() == (1,)
                with counter.measure() as measured, conn.pipeline():
                    changed = conn.execute("UPDATE e7_scope_decisions SET label = 'sent'")
                    conn.execute("COMMIT")
                assert measured.round_trips == 1
                assert changed.rowcount == (2 if proof else 0)
            assert {row[2] for row in made.rows("e7_scope_decisions", B)} == {f"{B} label"}

            # A refused proof ends the pipeline before the lock is asked for.
            statements = opening(made, locked, read, made.prove(A, left_us=-1))
            with (
                counter.measure() as measured,
                pytest.raises(psycopg.errors.InvalidAuthorizationSpecification),
            ):
                db_module._pipelined(conn, statements, None)
            assert measured.round_trips == 1
            assert made.admin.execute(held, (pid,)).fetchone() == (0,)
            conn.execute("ROLLBACK")

            # A read-only snapshot binds too, though its transaction must take an id.
            snapshot = Bounds().begin("REPEATABLE READ READ ONLY")
            whole = Read("SELECT DISTINCT org FROM e7_scope_notes")
            statements = opening(made, snapshot, whole, made.prove(B))
            with counter.measure() as measured:
                rows = db_module._pipelined(conn, statements, None)
            assert measured.round_trips == 1 and rows[-2] == [{"org": B}]
            assert conn.execute("SELECT pg_current_xact_id_if_assigned() IS NOT NULL AS x"
                                ).fetchone() == {"x": True}  # fmt: skip
            conn.execute("COMMIT")
    finally:
        round_trips.uninstall()


def test_a_statement_resolves_its_scope_once(made: Trial) -> None:
    made.admin.execute(
        "INSERT INTO e7_scope_decisions SELECT %s, 'n' || g, 'x' FROM generate_series(1, 500) g",
        (A,),
    )
    with closing(made.connect()) as conn:
        begin(conn, made, made.prove(A))
        found = conn.execute(
            "EXPLAIN (ANALYZE, FORMAT JSON) SELECT count(*) FROM e7_scope_decisions"
        ).fetchone()
        conn.execute("COMMIT")
    assert found is not None

    def nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
        yield plan
        for child in plan.get("Plans", ()):
            yield from nodes(child)

    resolved = [
        node for node in nodes(found[0][0]["Plan"]) if node.get("Parent Relationship") == "InitPlan"
    ]
    assert [node["Actual Loops"] for node in resolved] == [1]


# -- what row security does not cover --------------------------------------------------------


def test_shared_volume_and_peers_stay_visible_to_raw_sql(made: Trial) -> None:
    """Pins a gap, not a protection: whole-table sizes and a shared login's own sessions are in
    the server's catalogs, which no policy of ours covers, and a plan counts the rows a policy
    removed. `pg_stats` itself is withheld."""
    made.admin.execute("ANALYZE e7_scope_decisions")
    with closing(made.connect()) as conn, closing(made.connect()) as peer:
        begin(peer, made, made.prove(B))
        peer.execute("SELECT 'a peer said this'")
        begin(conn, made, made.prove(A))
        conn.execute("SET LOCAL enable_indexscan = off")
        conn.execute("SET LOCAL enable_bitmapscan = off")
        assert conn.execute("SELECT count(*) FROM e7_scope_decisions").fetchone() == (2,)
        assert conn.execute(
            "SELECT reltuples::int FROM pg_class WHERE oid = 'e7_scope_decisions'::regclass"
        ).fetchone() == (5,)
        assert conn.execute(
            "SELECT count(*) FROM pg_stats WHERE schemaname = %s", (made.schema,)
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT query FROM pg_stat_activity WHERE pid = %s", (peer.info.backend_pid,)
        ).fetchone() == ("SELECT 'a peer said this'",)
        explained = conn.execute("EXPLAIN (ANALYZE) SELECT * FROM e7_scope_decisions").fetchall()
        assert "Rows Removed by Filter: 3" in repr(explained)
        conn.execute("ROLLBACK")
        peer.execute("ROLLBACK")


def test_a_plan_confirms_a_guessed_foreign_value(made: Trial) -> None:
    """Pins a gap: the planner weighs an equality with the whole table's statistics, whoever
    asks, so its estimate says that a value is there and about how often. Without statistics on
    the column, the estimate is the same for a value that is there and one that is not."""

    def estimates(conn: Login) -> list[int]:
        begin(conn, made, made.prove(A))
        found = []
        for label in ("secret label", "absent label"):
            query = "FROM e7_scope_decisions WHERE label = %s"
            assert conn.execute(f"SELECT count(*) {query}", (label,)).fetchone() == (0,)
            row = conn.execute(f"EXPLAIN (FORMAT JSON) SELECT * {query}", (label,)).fetchone()
            assert row is not None
            found.append(int(row[0][0]["Plan"]["Plan Rows"]))
        conn.execute("COMMIT")
        return found

    made.admin.execute(
        "INSERT INTO e7_scope_decisions SELECT %s, 'n' || g, "
        "CASE WHEN g %% 2 = 0 THEN 'secret label' ELSE 'l' || g END FROM generate_series(1, 400) g",
        (B,),
    )
    made.admin.execute("ANALYZE e7_scope_decisions")
    with closing(made.connect()) as conn:
        conn.prepare_threshold = None
        present, absent = estimates(conn)
        assert absent == 1 and present > 50
        made.admin.execute("ALTER TABLE e7_scope_decisions ALTER COLUMN label SET STATISTICS 0")
        made.admin.execute(
            "DELETE FROM pg_statistic WHERE starelid = 'e7_scope_decisions'::regclass"
        )
        made.admin.execute("ANALYZE e7_scope_decisions")
        present, absent = estimates(conn)
        assert present == absent


# -- planted faults --------------------------------------------------------------------------


def probes(trial: Trial) -> set[str]:
    """What a login bound to A finds it can do that it should not, or cannot that it should."""
    found: set[str] = set()
    with closing(trial.connect()) as conn:
        begin(conn, trial, trial.prove(A))
        shown = seen(conn, trial)
        if any(B in owners for owners in shown.values()):
            found.add("reads another owner")
        if any(A not in owners for owners in shown.values()):
            found.add("misses its own rows")
        child = "INSERT INTO e7_scope_notes VALUES (%s, 'planted', 'd1', 'x')"
        if tried(conn, child, (B,))[0] == 1:
            found.add("writes another owner")
        alter = "ALTER TABLE e7_scope_notes DISABLE ROW LEVEL SECURITY"
        if tried(conn, alter)[0] != "42501":
            found.add("changes the table")
        if tried(conn, f"SET ROLE {trial.roles[scope.OWN]}")[0] != "42501":
            found.add("becomes the owner")
        if tried(conn, "SELECT * FROM e7_scope_keys")[0] != "42501":
            found.add("reads the keys")
        conn.execute("ROLLBACK")
    return found


NOTES = "e7_scope_notes"
FAULTS: dict[str, tuple[str, set[str], set[str]]] = {
    # what is planted: the statement, what the catalog check names, what a login's probe finds
    "none": ("SELECT 1", set(), set()),
    "a missing policy": (
        f"DROP POLICY own_select ON {NOTES}",
        {"policies"},
        {"misses its own rows"},
    ),
    "a wrong owner": (
        f"ALTER TABLE {NOTES} OWNER TO {{login}}",
        {"relations", "table_grants"},
        {"changes the table"},
    ),
    "a permissive second policy": (
        f"CREATE POLICY also ON {NOTES} USING (true)",
        {"policies"},
        {"reads another owner", "writes another owner"},
    ),
    "row security off": (
        f"ALTER TABLE {NOTES} DISABLE ROW LEVEL SECURITY",
        {"relations"},
        {"reads another owner", "writes another owner"},
    ),
    "row security not forced": (
        f"ALTER TABLE {NOTES} NO FORCE ROW LEVEL SECURITY",
        {"relations"},
        set(),
    ),
    "an insert unchecked": (
        f"ALTER POLICY own_insert ON {NOTES} WITH CHECK (true)",
        {"policies"},
        {"writes another owner"},
    ),
    "a login past the policies": (
        "ALTER ROLE {login} BYPASSRLS",
        {"roles"},
        {"reads another owner", "writes another owner"},
    ),
    "a login that may become the owner": (
        "GRANT {owner} TO {login}",
        {"memberships"},
        {"becomes the owner"},
    ),
    "a readable key": (
        "GRANT SELECT ON e7_scope_keys TO {login}",
        {"table_grants"},
        {"reads the keys"},
    ),
    "a definer without its path": (
        "ALTER FUNCTION e7_scope_owner() RESET search_path",
        {"functions"},
        set(),
    ),
    "a function open to all": (
        "GRANT EXECUTE ON FUNCTION e7_scope_mac(text, text[]) TO PUBLIC",
        {"function_grants"},
        set(),
    ),
}


@pytest.mark.parametrize("fault", FAULTS)
def test_a_planted_fault_is_detected(made: Trial, fault: str) -> None:
    statement, drifted, found = FAULTS[fault]
    made.admin.execute(statement.format(login=made.roles[scope.LOGIN], owner=made.roles[scope.OWN]))
    assert set(made.drift()) == drifted
    assert probes(made) == found


# -- teardown --------------------------------------------------------------------------------


def test_the_trial_leaves_no_role_and_no_session(pg_target: str) -> None:
    with psycopg.connect(pg_target, autocommit=True) as observer:
        with (
            pytest.raises(AssertionError, match="1 sessions"),
            scope.trial(pg_target, grace=1) as left,
        ):
            names = list(left.roles.values())
            forgotten = left.connect()
        forgotten.close()
        for query in (
            "SELECT count(*) FROM pg_roles WHERE rolname = ANY(%s)",
            "SELECT count(*) FROM pg_stat_activity WHERE usename = ANY(%s)",
        ):
            assert observer.execute(query, (names,)).fetchone() == (0,)
