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
code stamps, a row inserted and one updated of each table both are done to) and of free text of
every class of character, drawn (`test_free_text_of_every_class_is_stored_as_projected`).
`verify` passes after each. `hub_archives.data` is never hashed as a row: no kind names it."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mendari.core.db import PostgresSession, Session, SqliteSession
from mendari.errors import HubError
from mendari.hub import registry as registry_module
from mendari.hub.registry import COLUMNS, ROWS, RegistryStore, _row_sha
from tests.test_registry_rows import fixed_draws, scenario

KINDS = sorted(ROWS)
DATABASES = ("sqlite", "postgres")


@dataclass
class Seen:
    """What a run's sessions laid out, by kind: the projections held equal to their stored row,
    those that were not (with both), and the columns each table gave back."""

    equal: dict[str, int] = field(default_factory=dict)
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


# Free text of every class of character but a surrogate (UTF-8 has none) and NUL (which no
# stored text holds, ADR-0034): letters of every script, marks, numbers, punctuation, symbols,
# spaces, controls and the private use area.
TEXT = st.text(
    alphabet=st.characters(exclude_categories=["Cs"], exclude_characters="\x00"),
    min_size=1,
    max_size=40,
)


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
    """Every free text a converted session stores (a namespace's and a claim's display name, a
    token's and a site's name, why an operator acted, a reviewer's note), drawn from every class
    of character, is the row stored as its session laid it out."""
    numbers = itertools.count()
    with (
        target_of(database, tmp_path) as target,
        watched(target, monkeypatch) as seen,
        RegistryStore(target) as store,
    ):

        @settings(
            max_examples=25,
            deadline=None,
            database=None,
            suppress_health_check=[HealthCheck.function_scoped_fixture],
        )
        @given(text=TEXT)
        def stored(text: str) -> None:
            n = next(numbers)
            namespace = f"ns{n}"
            store.create_namespace(namespace, "community", text)
            _accepted(lambda: store.mint_token(namespace, org="org", owner="ada", name=text,
                                               days=1, by="ops", reason=text))  # fmt: skip
            claimed = f"claimed{n}"
            if _accepted(lambda: store.claim(claimed, org=f"org{n}", by="ada", display_name=text)):
                _accepted(lambda: store.decide_claim(claimed, approve=False, by="ops", note=text))
            site = _accepted(lambda: store.register_site(org=f"site-org{n}", name=text, by="ops",
                                                         reason=text))  # fmt: skip
            if site is not None:
                _accepted(lambda: store.decide_site(site["id"], verify=True, by="ops", note=text,
                                                    by_org=None))  # fmt: skip
                _accepted(lambda: store.close_site(site["id"], org=None, by="ops", reason=text))

        stored()
        checked = store.verify()
        assert checked["ok"] is True, checked
    assert not seen.unequal, seen.unequal
    # Every draw's namespace is stored, its display name as drawn; the other texts only where
    # the store takes them (one printable line: a refusal writes nothing).
    assert seen.equal.get("namespaces", 0) >= 25, seen.equal
    for kind in ("publisher_tokens", "claims", "sites"):
        assert seen.equal.get(kind, 0) > 0, (kind, seen.equal)
