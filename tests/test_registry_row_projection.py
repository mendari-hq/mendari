# SPDX-License-Identifier: Apache-2.0
"""A converted registry session hashes the row it lays out, not the row it reads back
(notes/plans/e3-completion.md, section 2.4; ADR-0038): the chain then holds a row's SHA-256 only
if the projection is the row the database gives back, type for type, on both databases.

Each of the 16 kinds of row the chain covers (`ROWS`) is held so: every projection a session
hands `record_event` (`stored=`) is compared, once that session's write has committed, with
`SELECT *` of the row it names, read on a connection of its own, by `_row_sha`; and the columns
`COLUMNS` names for its table (the projection's check, `_projection_problem`) are the columns
the database gives back, in their order. The rows are those of every branch of every converted
site (the parity scenario of `tests/test_registry_rows.py`: nulls, integers, the timestamps the
code stamps, a row inserted and one updated of each table both are done to) and of the text a
request gives, of every class of character, drawn for each kind that holds one
(`test_free_text_of_every_class_is_stored_as_projected`, `DRAWN`).
`verify` passes after each. `hub_archives.data` is never hashed as a row: no kind names it."""

from __future__ import annotations

import base64
import itertools
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from mendari.core.db import PostgresSession, Session, SqliteSession
from mendari.core.text import UNSHOWN
from mendari.errors import HubError
from mendari.hub import archive, yank
from mendari.hub import registry as registry_module
from mendari.hub.registry import COLUMNS, KEYS, ROWS, RegistryStore, _row_sha
from mendari.hub.site_signing import init_site
from tests.conftest import ROOT
from tests.test_registry_rows import REGISTRY_SEED, built, fixed_draws, pem, scenario

KINDS = sorted(ROWS)
DATABASES = ("sqlite", "postgres")


@dataclass
class Seen:
    """What a run's sessions laid out, by kind: the projections held equal to their stored row
    (and of them, those holding a text that is not ASCII), those that were not (with both), and
    the columns each table gave back."""

    equal: dict[str, int] = field(default_factory=dict)
    not_ascii: dict[str, int] = field(default_factory=dict)
    unequal: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = field(default_factory=list)
    columns: dict[str, set[tuple[str, ...]]] = field(default_factory=dict)


@contextmanager
def target_of(database: str, tmp_path: Path) -> Iterator[str]:
    if database == "sqlite":
        yield str(tmp_path / "registry.db")
        return
    from tests.conftest import postgres_target

    with postgres_target() as target:
        yield target


@contextmanager
def watched(target: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Seen]:
    """Every projection a session hands `record_event`, kept with its session, and compared with
    the row stored once that session's `commit_with` returns (a session that raised commits
    nothing, and its projections are dropped with it)."""
    seen = Seen()
    pending: dict[int, tuple[Session, list[tuple[str, dict[str, Any]]]]] = {}
    recorded = registry_module.record_event

    def recording(db: Session, *args: Any, **kwargs: Any) -> None:
        stored = kwargs.get("stored")
        if stored is not None:
            kind, projected = stored
            pending.setdefault(id(db), (db, []))[1].append((kind, dict(projected)))
        recorded(db, *args, **kwargs)

    def compare(laid: list[tuple[str, dict[str, Any]]]) -> None:
        with RegistryStore(target, read_only=True) as reader, reader._db.snapshot() as db:
            for kind, projected in laid:
                table, name = ROWS[kind]
                rows = [
                    row for row in db.all(f"SELECT * FROM {table}") if name(row) == name(projected)
                ]
                stored = rows[0] if len(rows) == 1 else None
                if stored is not None:
                    seen.columns.setdefault(table, set()).add(tuple(stored))
                if stored is not None and _row_sha(stored) == _row_sha(projected):
                    seen.equal[kind] = seen.equal.get(kind, 0) + 1
                    if any(_not_ascii(value) for value in stored.values()):
                        seen.not_ascii[kind] = seen.not_ascii.get(kind, 0) + 1
                else:
                    seen.unequal.append((kind, projected, stored))

    def committing(cls: type[Session]) -> None:
        commit_with = cls.commit_with

        def committed(self: Session, *args: Any, **kwargs: Any) -> Any:
            answer = commit_with(self, *args, **kwargs)
            held = pending.pop(id(self), None)
            if held is not None:
                compare(held[1])
            return answer

        monkeypatch.setattr(cls, "commit_with", committed)

    monkeypatch.setattr(registry_module, "record_event", recording)
    committing(SqliteSession)
    committing(PostgresSession)
    yield seen


def _not_ascii(value: Any) -> bool:
    """Whether a stored value holds a text that is not ASCII: as it is, or inside the JSON it
    is (a record's, kept with its characters escaped)."""
    if isinstance(value, dict | list):
        items = value.values() if isinstance(value, dict) else value
        return any(_not_ascii(item) for item in items)
    if not isinstance(value, str):
        return False
    if not value.isascii():
        return True
    try:
        parsed = json.loads(value)
    except ValueError:
        return False
    return not isinstance(parsed, str) and _not_ascii(parsed)


_RUNS: dict[str, Seen] = {}


def scenario_seen(database: str, tmp_path_factory: pytest.TempPathFactory) -> Seen:
    """The parity scenario's projections on `database`, run once a worker."""
    if database not in _RUNS:
        scratch = tmp_path_factory.mktemp(f"projection-{database}")
        with (
            pytest.MonkeyPatch.context() as monkeypatch,
            target_of(database, scratch) as target,
            fixed_draws(monkeypatch) as moved,
            watched(target, monkeypatch) as seen,
        ):
            scenario(target, moved, scratch, monkeypatch)  # `verify` passes at its end
        _RUNS[database] = seen
    return _RUNS[database]


@pytest.mark.parametrize("database", DATABASES)
@pytest.mark.parametrize("kind", KINDS)
def test_every_row_a_session_lays_out_is_the_row_stored(
    kind: str, database: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    seen = scenario_seen(database, tmp_path_factory)
    table = ROWS[kind][0]
    assert seen.equal.get(kind, 0) > 0, f"no {kind} row laid out by the scenario"
    unequal = [(projected, stored) for named, projected, stored in seen.unequal if named == kind]
    assert not unequal, unequal
    assert seen.columns[table] == {COLUMNS[table]}


def test_the_kinds_are_the_tables_the_chain_covers() -> None:
    """Sixteen kinds, each its own table, none of them the archives' bytes."""
    assert len(ROWS) == 16
    tables = [table for table, _ in ROWS.values()]
    assert len(set(tables)) == 16 and "hub_archives" not in tables


def test_the_declared_columns_are_the_catalogs(db_target: str) -> None:
    """`verify` hashes the columns `COLUMNS` declares and pages by `KEYS`: on a new store they
    are the database's own, in their order, and those pinned for this mark (`tests/pins/`), so a
    column added to the schema cannot join the rows an earlier release hashed unseen."""
    with RegistryStore(db_target) as store, store._db.session(exclusive=False) as db:
        pinned = json.loads((ROOT / "tests/pins/mendari-registry-4.json").read_text())
        for table, columns in COLUMNS.items():
            listed = pinned["schema"]["columns"][table]
            assert columns == tuple(column[0] for column in listed), table
            keys = [column[0] for column in sorted(listed, key=lambda c: c[4]) if column[4]]
            if table in KEYS:
                assert list(KEYS[table]) == keys, table
            if store.backend == "sqlite":
                found = [(r["name"], r["pk"]) for r in db.all(f"PRAGMA table_info({table})")]
                assert [name for name, _ in found] == list(columns)
                live = [name for name, at in sorted(found, key=lambda each: each[1]) if at]
            else:
                found = db.all(
                    "SELECT a.attname AS name, array_position(i.indkey::int[], a.attnum::int) "
                    "AS at FROM pg_attribute a JOIN pg_index i ON i.indrelid = a.attrelid "
                    "AND i.indisprimary WHERE a.attrelid = to_regclass(?) AND a.attnum > 0 "
                    "AND NOT a.attisdropped ORDER BY a.attnum",
                    (table,),
                )
                assert [r["name"] for r in found] == list(columns)
                key = [(r["at"], r["name"]) for r in found if r["at"] is not None]
                live = [name for _, name in sorted(key)]
            assert live == keys, table
    assert set(KEYS) == {table for table, _ in ROWS.values()} | {"hub_archives"}


# Free text of every class of character but a surrogate (UTF-8 has none) and NUL (which no
# stored text holds, ADR-0034): letters of every script, marks, numbers, punctuation, symbols,
# spaces, controls and the private use area. Where it is free (a namespace's display name, a
# reviewer's note).
TEXT = st.text(
    alphabet=st.characters(exclude_categories=["Cs"], exclude_characters="\x00"),
    min_size=1,
    max_size=40,
)
# One printable line of every other class, as `_label` takes it (who acted, why, a name): none
# of `UNSHOWN`'s categories, no line or paragraph separator. Drawn so that every kind with such a
# column stores its draws, not only refuses them.
LABEL = st.text(
    alphabet=st.characters(exclude_categories=cast(Any, sorted(UNSHOWN))),
    min_size=1,
    max_size=40,
).filter(lambda text: bool(text.split()))
# Each kind whose row holds text a request gives, drawn: the rest hold ids, keys, hashes, times,
# states and records a key signs (`versions.metadata`, `acceptances.record`, `evaluations.body`,
# `site_reports.body`: canonical JSON, as `yanks.record` is, whose reason is drawn here; their
# rows are the parity scenario's).
DRAWN = (
    "namespaces",  # display_name
    "publisher_tokens",  # owner, name
    "claims",  # claimed_by, decided_by, note
    "reviews",  # reviewer, note
    "yanks",  # record: its reason
    "deletions",  # reason, deleted_by
    "key_revocations",  # reason, revoked_by
    "sites",  # name, created_by, decided_by, note, closed_by
    "site_keys",  # added_by, revoked_by
)
# How many versions the draws recall and delete, one each a draw (published before the draws).
VERSIONS = 25


def _accepted(call: Any) -> Any:
    """`call`'s answer, or None where the store refuses its text (a refusal writes nothing)."""
    try:
        return call()
    except HubError:
        return None


@pytest.mark.parametrize("database", DATABASES)
def test_free_text_of_every_class_is_stored_as_projected(
    database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every text a request gives a converted session to store, in each kind that holds one
    (`DRAWN`: a namespace's display name, a token's owner and name, a claim's and a site's
    names and notes, a reviewer's note, why a version was recalled or deleted and why a key was
    revoked, who did each), drawn from every class of character, is the row stored as its
    session laid it out. Each such kind stores a draw that is not ASCII (one example is), so
    no kind is held only by refusals."""
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(REGISTRY_SEED).decode())
    monkeypatch.setenv("MENDARI_REGISTRY_REGRESSION", "off")
    numbers = itertools.count()
    with (
        target_of(database, tmp_path) as target,
        RegistryStore(target) as store,
    ):
        store.create_namespace("acme", "community", "Acme")
        store.add_key("acme", pem(1), by="ops")
        for n in range(VERSIONS + 1):
            data = built(tmp_path, "acme/router", f"1.0.{n}", 1)
            store.publish("acme", "router", f"1.0.{n}", data, by="ops")
        site_id = store.register_site(org="site-org", name="Site", by="ops")["id"]
        store.decide_site(site_id, verify=True, by="ops", note="ok", by_org=None)
        with watched(target, monkeypatch) as seen:
            # The same draws at each run (`derandomize`): the sessions they drive are held by
            # the lock's ratchet, whose bytes a random draw would move past `BYTES_ROOM`.
            @settings(
                max_examples=VERSIONS,
                deadline=None,
                database=None,
                derandomize=True,
                suppress_health_check=[HealthCheck.function_scoped_fixture],
            )
            @given(text=TEXT, label=LABEL)
            @example(text="Grüße\u200b\n東京 ✓", label="Grüße — 東京 ✓ Ωμέγα")
            def stored(text: str, label: str) -> None:
                n = next(numbers)
                namespace = f"ns{n}"
                store.create_namespace(namespace, "community", text)
                _accepted(lambda: store.mint_token(namespace, org="org", owner=label, name=label,
                                                   days=1, by="ops", reason=label))  # fmt: skip
                _accepted(lambda: store.mint_token(namespace, org="org", owner="ada", name=text,
                                                   days=1, by="ops"))  # fmt: skip
                claimed = f"claimed{n}"
                if _accepted(lambda: store.claim(claimed, org=f"org{n}", by=label,
                                                 display_name=label)):  # fmt: skip
                    _accepted(lambda: store.decide_claim(claimed, approve=False, by=label,
                                                         note=label))  # fmt: skip
                store.review("acme", "router", "1.0.0", risk_level=2, note=text, reviewer=label)
                if n < VERSIONS:  # a version of its own to recall and delete (none on a shrink)
                    version = f"1.0.{n + 1}"
                    _accepted(lambda: store.recall_as_registry("acme", "router", version,
                                                               reason=label, severity="low",
                                                               by=label))  # fmt: skip
                    _accepted(lambda: store.delete("acme", "router", version, reason=label,
                                                   by=label))  # fmt: skip
                revoked = Ed25519PrivateKey.generate()
                key_id = store.add_key("acme", archive.public_pem(revoked.public_key()).decode())
                _accepted(lambda: store.revoke_key("acme", key_id, reason=label, by=label))
                site = _accepted(lambda: store.register_site(org=f"site-org{n}", name=label,
                                                             by=label, reason=label))  # fmt: skip
                if site is not None:
                    _accepted(lambda: store.decide_site(site["id"], verify=True, by=label,
                                                        note=label, by_org=None))  # fmt: skip
                    _accepted(lambda: store.close_site(site["id"], org=None, by=label,
                                                       reason=label))  # fmt: skip
                made = init_site(site_id, directory=tmp_path / f"site-key-{n}")
                added = _accepted(lambda: store.add_site_key(site_id, made["public_pem"],
                                                             made["proof"], org=None,
                                                             by=label))  # fmt: skip
                if added is not None:
                    _accepted(lambda: store.revoke_site_key(made["key_id"], org=None, by=label,
                                                            reason=label,
                                                            compromised=False))  # fmt: skip

            stored()
        checked = store.verify()
        assert checked["ok"] is True, checked
    assert not seen.unequal, seen.unequal
    # Every draw's namespace is stored, its display name as drawn; each kind that holds a text
    # stores a draw that is not ASCII.
    assert seen.equal.get("namespaces", 0) >= VERSIONS, seen.equal
    missing = [kind for kind in DRAWN if not seen.not_ascii.get(kind)]
    assert not missing, (missing, seen.not_ascii, seen.equal)
