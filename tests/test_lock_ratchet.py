# SPDX-License-Identifier: Apache-2.0
"""The ratchet over the suite's exclusive sessions (`tests/lock_ratchet.py`): what it records of
each statement under the lock (its verb and tables, its parameters and their bytes, the rows it
returned; `tests/support/round_trips.py`), what it merges, how it judges a run against its
baselines and `LOCK_EXEMPTIONS`, the files it keeps, a store's open told apart by whether it
changed the schema, and, on Postgres, a run of it under pytest-xdist from start to end."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mendari.core.audit import ENGINE_SCHEMA, AuditStore
from mendari.core.db import LOCK_EXEMPTIONS, PRE_RELEASE, Insert, LockExemption
from mendari.errors import MendariError
from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore
from tests import lock_ratchet
from tests.conftest import POSTGRES_URL, ROOT, postgres_target
from tests.lock_ratchet import (
    BASELINE,
    BASELINE_ENV,
    BYTES_FORMAT,
    BYTES_NAME,
    DIR_ENV,
    ENV,
    FORMAT,
    PRODUCT,
    ROWS_FORMAT,
    ROWS_NAME,
    SHAPES_FORMAT,
    SHAPES_NAME,
    Baselines,
    Site,
    Verdict,
    bytes_allowed,
    distribution,
    judge,
    merge,
    read_baseline,
    read_baselines,
    report,
    same_tables,
    write_baseline,
)
from tests.support import round_trips
from tests.support.released import make_released
from tests.support.round_trips import (
    OPEN_SCHEMA_SUFFIX,
    OPEN_SUFFIX,
    SCHEMA,
    RoundTrips,
    parameters_of,
    shape,
    value_bytes,
    written,
)

# Three of the product's sites, as the baselines name them.
RECORD = "mendari.core.audit._decisions:_Decisions.record"
HOLD = "mendari.core.audit._governance:_Governance.hold_automation"
OPEN = "mendari.core.audit._base:_Base.__init__ [open: schema]"
# Each store's open, as the ratchet names its site (less its `[open]` or `[open: schema]`).
STORE_SITES = {
    "engine": "mendari.core.audit._base:_Base.__init__",
    "registry": "mendari.hub.registry:RegistryStore.__init__",
}


def a_site(statements: int, test: str = "t", **figures: Any) -> Site:
    """A site's record as a run saw it: `statements`, and its other figures (0 unless given)."""
    return Site(
        statements=(statements, test),
        bytes=(figures.get("bytes", 0), test),
        parameters=(figures.get("parameters", 0), test),
        rows=(figures.get("rows", 0), test),
        shapes=dict(figures.get("shapes", {})),
        read_ms=float(figures.get("read_ms", 0.0)),
        writes=set(figures.get("writes", ())),
    )


def held(statements: dict[str, int], **figures: dict[str, int]) -> Baselines:
    """Baselines whose statements are `statements` and every other figure 0 unless given."""
    return Baselines(
        statements=dict(statements),
        bytes={site: figures.get("bytes", {}).get(site, 0) for site in statements},
        parameters={site: figures.get("parameters", {}).get(site, 0) for site in statements},
        rows={site: figures.get("rows", {}).get(site, 0) for site in statements},
    )


# -- what a statement is ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT sha256, size FROM store_files", "SELECT store_files"),
        (
            "SELECT a.x FROM written_items a JOIN written_assignments b ON a.id = b.item",
            "SELECT written_items,written_assignments",
        ),
        (
            "SELECT seq FROM store_jobs WHERE id = %s FOR UPDATE NOWAIT",
            "SELECT FOR UPDATE store_jobs",
        ),
        (
            "SELECT extract(epoch FROM clock_timestamp())::float8 AS ended, x FROM unnest(%s) u",
            "SELECT",
        ),
        ("INSERT INTO api_keys (id, name) VALUES (%s, %s)", "INSERT api_keys"),
        (
            "INSERT INTO usage_ledger (day) VALUES (%s) ON CONFLICT (day) DO UPDATE SET "
            "calls = usage_ledger.calls + excluded.calls",
            "UPSERT usage_ledger",
        ),
        ("UPDATE store_jobs SET state = %s WHERE id = %s", "UPDATE store_jobs"),
        ("UPDATE ONLY store_jobs SET state = %s", "UPDATE store_jobs"),
        ("UPDATE store_jobs AS j SET state = %s WHERE j.id = %s", "UPDATE store_jobs"),
        ("UPDATE ONLY store_jobs j SET state = %s", "UPDATE store_jobs"),
        ("DELETE FROM ONLY store_files WHERE sha256 = %s", "DELETE store_files"),
        ("DELETE FROM store_files WHERE sha256 IN (SELECT sha FROM x)", "DELETE store_files"),
        (
            "WITH w0 AS (INSERT INTO decisions (id) VALUES (%s) RETURNING 1), w1 AS (INSERT "
            "INTO audit_events (seq) VALUES (%s) RETURNING 1) SELECT (SELECT count(*) FROM w1)",
            "WRITE decisions,audit_events",
        ),
        ("WITH r AS (SELECT 1 FROM settings) SELECT * FROM r", "SELECT settings,r"),
        ("CREATE TABLE IF NOT EXISTS t (x INT); CREATE INDEX i ON t (x)", SCHEMA),
        ("SET LOCAL statement_timeout = '60s'; ALTER TABLE t ADD COLUMN y INT", SCHEMA),
        ("SET LOCAL lock_timeout = '5s'; SELECT value FROM settings", "SELECT settings"),
        ("SHOW server_version", "SHOW"),
    ],
)
def test_a_statement_s_shape_is_its_verb_and_its_tables(sql: str, expected: str) -> None:
    assert shape(sql) == expected


def test_a_parameter_s_bytes_are_its_own_size() -> None:
    assert value_bytes(None) == 0 and value_bytes(True) == 1
    assert value_bytes(b"\x00" * 10) == 10 and value_bytes(memoryview(b"abc")) == 3
    assert value_bytes("é") == 2 and value_bytes(12345) == 5 and value_bytes(1.5) == 3
    assert value_bytes(["ab", b"c", None]) == 3
    assert value_bytes(Jsonb({"a": 1})) == len(json.dumps({"a": 1}))
    assert parameters_of(None) == (0, 0)
    assert parameters_of(("ab", 7, None)) == (3, 3)
    assert parameters_of({"a": "xyz"}) == (1, 3)


# -- a run, merged and judged ---------------------------------------------------------------


def test_the_most_any_process_saw_is_kept(tmp_path: Path) -> None:
    one = {
        RECORD: a_site(9, "tests/test_a.py::one", bytes=900, rows=3, shapes={"SELECT x": 2}),
        HOLD: a_site(3, bytes=10, parameters=4, read_ms=0.5),
    }
    two = {
        RECORD: a_site(15, "tests/test_b.py::two", bytes=100, rows=7, shapes={"SELECT x": 1}),
        OPEN: a_site(40, "", shapes={SCHEMA: 2}),
    }
    for name, sites, other in (("sites-1-a.json", one, 2), ("sites-2-b.json", two, 5)):
        wrote = {"sites": {s: r.as_json() for s, r in sites.items()}, "other": other}
        (tmp_path / name).write_text(json.dumps(wrote), encoding="utf-8")
    seen, other = merge(sorted(tmp_path.glob("sites-*.json")))
    assert other == 7 and set(seen) == {RECORD, HOLD, OPEN}
    # Each figure is the most either saw, with the test that drove it there.
    record = seen[RECORD]
    assert record.statements == (15, "tests/test_b.py::two")
    assert record.bytes == (900, "tests/test_a.py::one")
    assert record.rows == (7, "tests/test_b.py::two")
    assert record.shapes == {"SELECT x": 2}
    assert seen[HOLD].parameters == (4, "t") and seen[HOLD].read_ms == 0.5
    assert merge([]) == ({}, 0)


def by_baseline(seen: Mapping[str, Site], baselines: Baselines) -> Verdict:
    """A run judged by its baselines alone: no exemption, and no site held to one statement
    (`HELD_TO_ONE`), so that the baselines' own holding is what is shown."""
    return judge(seen, baselines, {}, held_to_one=False)


def said_by_baseline(seen: Mapping[str, Site], baselines: Baselines) -> list[str]:
    """What `report` says of a run judged by its baselines alone (`by_baseline`)."""
    return report(seen, baselines, {}, held_to_one=False)


def test_a_site_over_its_baseline_or_without_one_fails_and_is_named() -> None:
    baselines = held({RECORD: 15, HOLD: 3, OPEN: 40})
    same = {RECORD: a_site(15), HOLD: a_site(3), OPEN: a_site(40)}
    assert not by_baseline(same, baselines).failed and by_baseline(same, baselines).under == []
    ran = {RECORD: a_site(16, "tests/test_a.py::test_one"), "mendari.new:f": a_site(1, "")}
    verdict = by_baseline(ran, baselines)
    assert verdict.failed
    assert (verdict.over, verdict.new) == ([RECORD], ["mendari.new:f"])
    assert verdict.unseen == sorted([HOLD, OPEN])
    said = "\n".join(said_by_baseline(ran, baselines))
    assert f"OVER  {RECORD}: 16 statements under the lock, baseline 15" in said
    assert "(tests/test_a.py::test_one)" in said
    assert "NEW   mendari.new:f: 1 statements under the lock and no baseline" in said
    assert "tests/baselines" in said
    # Fewer than the baseline, or not run: said, and no failure (one file runs few sites).
    fewer = by_baseline({RECORD: a_site(12)}, baselines)
    assert not fewer.failed and fewer.under == [RECORD] and fewer.unseen == sorted([HOLD, OPEN])
    assert f"lower them with {ENV}=update" in said_by_baseline({RECORD: a_site(12)}, baselines)[-1]
    # Held as the repository holds them, a site within its baseline but over one statement
    # fails unless listed, and a current schema's open that ran one where its baseline is 0.
    strict = judge({HOLD: a_site(3), OPEN: a_site(5)}, held({HOLD: 3, OPEN: 40}))
    assert strict.over == [HOLD] and strict.exempt_over == []
    current = f"{STORE_SITES['engine']}{OPEN_SUFFIX}"
    assert judge({current: a_site(1)}, held({current: 0})).over == [current]


def test_bytes_rows_and_parameters_are_held_each_to_its_own_baseline() -> None:
    baselines = held({RECORD: 1}, bytes={RECORD: 10_000}, parameters={RECORD: 14}, rows={RECORD: 2})
    assert bytes_allowed(10_000) == 10_100 and bytes_allowed(100) == 164
    within = a_site(1, bytes=10_100, parameters=14, rows=2)
    assert not judge({RECORD: within}, baselines).failed
    over = {
        "bytes": a_site(1, "tests/t.py::big", bytes=10_101),
        "parameters": a_site(1, "tests/t.py::many", parameters=15),
        "rows": a_site(1, "tests/t.py::read", rows=3),
    }
    for figure, site in over.items():
        verdict = judge({RECORD: site}, baselines)
        assert verdict.failed and verdict.over == [], figure
        assert getattr(verdict, f"over_{figure}") == [RECORD], figure
    said = "\n".join(report({RECORD: over["bytes"]}, baselines))
    assert f"BYTES {RECORD}: 10101 bytes under the lock, baseline 10000 (passes to 10100)" in said
    assert "(tests/t.py::big)" in said
    said = "\n".join(report({RECORD: over["rows"]}, baselines))
    assert f"ROWS  {RECORD}: 3 rows returned under the lock, baseline 2" in said
    said = "\n".join(report({RECORD: over["parameters"]}, baselines))
    assert f"PARAMETERS {RECORD}: 15 in one statement, baseline 14" in said
    # A site of the statements' baseline missing from the bytes' fails there too.
    assert judge({RECORD: within}, Baselines(statements={RECORD: 1})).over_bytes == [RECORD]


def test_a_shape_new_or_more_is_said_and_never_fails() -> None:
    baselines = held({RECORD: 3})
    baselines.shapes = {RECORD: {"SELECT settings": 1, "WRITE decisions,audit_events": 1}}
    ran = {RECORD: a_site(1, shapes={"SELECT settings": 2})}
    verdict = judge(ran, baselines)
    assert not verdict.failed
    assert verdict.shapes == [f"{RECORD}: SELECT settings 1 -> 2"]
    assert f"shape {RECORD}: SELECT settings 1 -> 2 (kept in {SHAPES_NAME}, not held)" in report(
        ran, baselines
    )


def test_a_site_that_writes_a_table_with_two_verbs_is_listed() -> None:
    """The same-table case of the plan's section 2.2, read from a site's shapes: reported on
    every run, never failing it."""
    shapes = {
        "SELECT written_assignments": 1,
        "UPDATE written_assignments": 1,
        "INSERT written_assignments": 1,
        "WRITE decisions,audit_events": 1,
        "UPSERT usage_ledger": 2,
    }
    assert same_tables(shapes) == {"written_assignments": ["INSERT", "UPDATE"]}
    assert same_tables({"UPSERT usage_ledger": 1, "WRITE usage_ledger,audit_events": 1}) == {
        "usage_ledger": ["UPSERT", "WRITE"]
    }
    ran = {RECORD: a_site(3, shapes=shapes), OPEN: a_site(1, shapes={"INSERT settings": 1})}
    lines = report(ran, held({RECORD: 3, OPEN: 1}))
    assert "1 sites write a table with two verbs or more (section 2.2, reported)" in lines
    assert f"  {RECORD}: written_assignments: INSERT, UPDATE" in lines


def test_a_write_list_that_inserts_and_updates_one_table_is_listed() -> None:
    """A converted session's one `commit_with` is a data-modifying `WITH`, whose shape names
    only its tables (`WRITE t1,t2`): the verbs each of its writes carries (`written`) stand in
    for it in the same-table report, so a table it inserts and updates (`publish_evaluation`'s
    `hub_evaluations`) is listed, and one it only inserts is not."""
    sql = (
        "WITH w0 AS (INSERT INTO hub_evaluations (id) VALUES ($1) RETURNING 1), "
        "w1 AS (UPDATE hub_evaluations SET status = v.column2 FROM (VALUES ($2, $3)) AS v "
        "WHERE hub_evaluations.id = v.column1 RETURNING 1), "
        "w2 AS (INSERT INTO hub_events (seq) VALUES ($4) ON CONFLICT DO NOTHING RETURNING 1), "
        "w3 AS (DELETE FROM hub_site_nonces WHERE nonce = $5 RETURNING 1) "
        "SELECT (SELECT count(*) FROM w0)"
    )
    assert shape(sql) == "WRITE hub_evaluations,hub_events,hub_site_nonces"
    assert written(sql) == (
        "INSERT hub_evaluations",
        "UPDATE hub_evaluations",
        "UPSERT hub_events",
        "DELETE hub_site_nonces",
    )
    assert written("INSERT INTO hub_events (seq) VALUES ($1)") == ()
    shapes = {"WRITE hub_evaluations,hub_events,hub_site_nonces": 1}
    assert same_tables(shapes) == {}
    assert same_tables(shapes, written(sql)) == {"hub_evaluations": ["INSERT", "UPDATE"]}
    site = "mendari.hub.evaluations:EvaluationStore.publish_evaluation"
    ran = {site: a_site(1, shapes=shapes, writes=written(sql))}
    lines = report(ran, held({site: 1}))
    assert "1 sites write a table with two verbs or more (section 2.2, reported)" in lines
    assert f"  {site}: hub_evaluations: INSERT, UPDATE" in lines
    merged = Site.from_json(ran[site].as_json())
    assert merged.writes == set(written(sql))


def test_an_over_line_names_the_bound_it_was_held_to() -> None:
    baselines = held({RECORD: 3, HOLD: 3})
    over = report({HOLD: a_site(2)}, baselines, held_to_one=True)
    assert any(
        line.startswith(
            f"OVER  {HOLD}: 2 statements under the lock, held to 1 (HELD_TO_ONE; baseline 3)"
        )
        for line in over
    ), over
    plain = report({RECORD: a_site(4)}, baselines)
    assert any(
        line.startswith(f"OVER  {RECORD}: 4 statements under the lock, baseline 3")
        for line in plain
    )


def test_a_site_of_lock_exemptions_is_held_to_its_own_bounds() -> None:
    """`LOCK_EXEMPTIONS` (`core/db.py`) is read by the check: a listed site over its bound in
    statements or bytes fails even within its baseline; and once every site is held to one
    statement (`HELD_TO_ONE`, the plan's batch 7), only a listed site may run more."""
    exempt = {OPEN: LockExemption(statements=4, bytes=1_000, reason="a schema's DDL")}
    baselines = held({OPEN: 8, RECORD: 3}, bytes={OPEN: 5_000, RECORD: 50})
    within = {OPEN: a_site(4, bytes=1_000), RECORD: a_site(3, bytes=50)}
    assert not judge(within, baselines, exempt, held_to_one=False).failed
    for over in (a_site(5, bytes=10), a_site(2, bytes=1_001)):
        verdict = judge({OPEN: over}, baselines, exempt)
        assert verdict.exempt_over == [OPEN] and verdict.failed
    unbounded = {OPEN: LockExemption(statements=4, bytes=None, reason="r")}
    assert not judge({OPEN: a_site(4, bytes=5_000)}, baselines, unbounded).failed
    # A bound computed from a setting is read as the check runs.
    computed = {OPEN: LockExemption(statements=8, bytes=lambda: 1_000, reason="r")}
    assert not judge({OPEN: a_site(8, bytes=1_000)}, baselines, computed).failed
    assert judge({OPEN: a_site(8, bytes=1_001)}, baselines, computed).exempt_over == [OPEN]
    one = judge(within, baselines, exempt, held_to_one=True)
    assert one.over == [RECORD] and one.exempt_over == []
    assert lock_ratchet.HELD_TO_ONE, "set by the plan's batch 7: every site held to one"
    # So, by default: a site over one fails whatever its baseline says, unless it is listed.
    assert judge({HOLD: a_site(2)}, held({HOLD: 3})).over == [HOLD]
    assert not judge({OPEN: a_site(4)}, held({OPEN: 8}), exempt).failed


def test_every_exemption_names_a_site_of_the_baseline_with_its_reason() -> None:
    sites = read_baseline(BASELINE)
    for site, exemption in LOCK_EXEMPTIONS.items():
        assert site in sites, f"LOCK_EXEMPTIONS names {site}, which no run reaches"
        assert exemption.statements is None or exemption.statements >= 1, site
        assert exemption.reason.strip(), site
        bound = exemption.bound()
        assert bound is None or bound > 0, site


def test_the_distribution_names_the_worst() -> None:
    sites = {f"mendari.m:f{number:02}": number for number in range(1, 15)}
    lines = distribution(sites)
    assert lines[0].startswith("14 sites open an exclusive session") and lines[0].endswith(": 14")
    assert [line.split()[0] for line in lines[1:]] == [str(n) for n in range(14, 4, -1)]
    assert distribution({}) == ["no site opened an exclusive session"]


def test_the_baselines_are_written_a_site_a_line_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    assert read_baseline(path) == {} and read_baselines(path) == Baselines()  # none yet
    seen = {
        RECORD: a_site(15, bytes=9_000, parameters=60, rows=1, shapes={"WRITE a,b": 1}),
        HOLD: a_site(3, bytes=12, parameters=3, rows=2, shapes={"SELECT c": 2, "INSERT d": 1}),
        OPEN: a_site(40, shapes={SCHEMA: 2}),
    }
    write_baseline(path, seen)
    assert read_baseline(path) == {RECORD: 15, HOLD: 3, OPEN: 40}
    kept = read_baselines(path)
    assert kept.bytes == {RECORD: 9_000, HOLD: 12, OPEN: 0}
    assert kept.parameters == {RECORD: 60, HOLD: 3, OPEN: 0}
    assert kept.rows == {RECORD: 1, HOLD: 2, OPEN: 0}
    assert kept.shapes[HOLD] == {"INSERT d": 1, "SELECT c": 2}
    lines = path.read_text(encoding="utf-8").splitlines()
    # By name: the last site has no comma after it.
    assert lines[-4:-2] == [f'    "{RECORD}": 15,', f'    "{HOLD}": 3']
    for name, form in (
        (BYTES_NAME, BYTES_FORMAT),
        (ROWS_NAME, ROWS_FORMAT),
        (SHAPES_NAME, SHAPES_FORMAT),
    ):
        assert json.loads((tmp_path / name).read_text(encoding="utf-8"))["format"] == form
    assert json.loads(path.read_text(encoding="utf-8"))["format"] == FORMAT
    path.write_text('{"format": "something-else/1", "sites": {}}', encoding="utf-8")
    with pytest.raises(pytest.UsageError, match="mendari-lock-ratchet/1"):
        read_baseline(path)
    (tmp_path / ROWS_NAME).write_text('{"format": "x/1", "sites": {}}', encoding="utf-8")
    with pytest.raises(pytest.UsageError, match=ROWS_FORMAT):
        read_baselines(tmp_path / "missing.json")


def test_the_repository_s_baselines_are_the_product_s_sites_by_name() -> None:
    sites = read_baseline(BASELINE)
    assert sites, "write them: MENDARI_LOCK_RATCHET=update on a run of the whole suite on Postgres"
    assert list(sites) == sorted(sites)
    assert {RECORD, HOLD, OPEN} <= set(sites)  # the examples above are real sites
    for site, statements in sites.items():
        assert site.startswith(PRODUCT) and ":" in site, site
        assert type(statements) is int and statements >= 0, site
    assert len(distribution(sites)) == min(len(sites), lock_ratchet.WORST) + 1
    # The others name the same sites, and a schema's change is an open's of its own.
    kept = read_baselines(BASELINE)
    assert set(kept.bytes) == set(kept.parameters) == set(kept.rows) == set(sites)
    assert set(kept.shapes) == set(sites)
    for site in sites:
        assert type(kept.bytes[site]) is int and kept.bytes[site] >= 0, site
        assert sum(kept.shapes[site].values()) >= sites[site], site
    opens = [site for site in sites if "[open" in site]
    assert all(site.endswith((OPEN_SUFFIX, OPEN_SCHEMA_SUFFIX)) for site in opens)
    assert all((SCHEMA in kept.shapes[site]) == site.endswith(OPEN_SCHEMA_SUFFIX) for site in opens)
    assert any(site.endswith(OPEN_SUFFIX) for site in opens), "a current schema's open"


class _Plugins:
    def __init__(self) -> None:
        self.registered: list[Any] = []

    def register(self, plugin: Any, name: str) -> None:
        self.registered.append(plugin)


class _Config:
    def __init__(self) -> None:
        self.pluginmanager = _Plugins()


def test_it_is_off_unless_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    for value in ("", "0", "off"):
        monkeypatch.setenv(ENV, value)
        config = _Config()
        lock_ratchet.pytest_configure(config)  # type: ignore[arg-type]
        assert config.pluginmanager.registered == []
    monkeypatch.setenv(ENV, "sometimes")
    with pytest.raises(pytest.UsageError, match="check"):
        lock_ratchet.pytest_configure(_Config())  # type: ignore[arg-type]


# -- on Postgres -----------------------------------------------------------------------------


@pytest.fixture
def schema_url() -> Any:
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL: the ratchet counts on Postgres")
    schema = f"ratchet_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    separator = "&" if "?" in POSTGRES_URL else "?"
    try:
        yield f"{POSTGRES_URL}{separator}options=-csearch_path%3D{schema}"
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def trips() -> Any:
    counter = round_trips.install()
    try:
        yield counter
    finally:
        round_trips.uninstall()


def test_each_statement_under_the_lock_is_recorded_with_its_bytes_and_rows(
    schema_url: str, trips: RoundTrips
) -> None:
    """What an exclusive session ran under the lock, statement by statement: its verb and
    tables, its parameters and their bytes, the rows it returned and its opening read's; what
    ran before the lock or as its commit is none of it."""
    with (
        AuditStore(schema_url) as store,
        trips.measure() as measured,
        store._db.session(exclusive=True, reads="SELECT 1 AS one") as db,
    ):
        db.all("SELECT name, value FROM settings WHERE name LIKE ?", ("%",))
        db.all("SELECT name FROM settings WHERE name = ?", ("nothing-here",))
        written = Insert("settings", ("name", "value"), (("ratchet", "x" * 1000),))
        db.commit_with([written], "name")
    (session,) = measured.exclusive
    assert session.statements == 3
    assert dict(session.shapes) == {"SELECT settings": 2, "WRITE settings": 1}
    # The two reads' parameters and the write's: "%", "nothing-here", then the row's two.
    assert session.parameters == 4 and session.most_parameters == 2
    assert session.param_bytes == 1 + len("nothing-here") + len("ratchet") + 1000
    # The first read returned every setting, the second none, the write its one row back.
    assert session.rows >= 2 and session.opening_rows == 1
    assert session.rows_under_lock == session.rows + 1
    assert session.opening_read_s is not None and session.opening_read_s >= 0
    assert {"granted", "arrived"} <= set(session.stamps)


def test_a_store_s_open_is_told_apart_by_whether_it_changed_the_schema(
    schema_url: str, trips: RoundTrips
) -> None:
    """The first open of an empty database makes the schema: `[open: schema]`; the next only
    reads it: `[open]`, the key a cold start of a current schema is held under."""
    with trips.measure() as first, AuditStore(schema_url):
        pass
    with trips.measure() as again, AuditStore(schema_url):
        pass
    made = next(s for s in first.sessions if s.kind == round_trips.OPEN)
    read = next(s for s in again.sessions if s.kind == round_trips.OPEN)
    assert made.schema and made.key.endswith(OPEN_SCHEMA_SUFFIX) and SCHEMA in made.shapes
    assert not read.schema and read.key.endswith(OPEN_SUFFIX) and SCHEMA not in read.shapes
    assert made.site == read.site and read.statements < made.statements


def _open_of(trips: RoundTrips, opens: Any) -> tuple[round_trips.SessionTrips, Any]:
    """The open session `opens` made, as the counter saw it, and what it raised (None)."""
    raised = None
    with trips.measure() as measured:
        try:
            opens()
        except MendariError as error:
            raised = error
    (opened,) = [s for s in measured.sessions if s.kind == round_trips.OPEN]
    return opened, raised


@pytest.mark.parametrize("kind", ["engine", "registry"])
def test_a_cold_start_of_a_current_schema_runs_no_statement_under_the_lock(
    kind: str, trips: RoundTrips
) -> None:
    """The plan's batch 7: an open reads its store's mark and catalog in its opening, the round
    trip that takes the schema's lock (the chain's), then judges them in Python and commits. So
    a cold start of a current schema, which every new instance of the hosted service makes,
    runs no statement under the lock and holds it for one round trip more, its `COMMIT`'s; so
    does an open that refuses (a store an older release made, not told to migrate; one a
    pre-release or a newer Mendari made). Only an open that makes or migrates the schema runs
    statements there, `[open: schema]`, within its bound in `LOCK_EXEMPTIONS`."""
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL: the ratchet counts on Postgres")
    store: Any = AuditStore if kind == "engine" else RegistryStore
    baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
    anchor = baseline.anchor
    bound = LOCK_EXEMPTIONS[f"{STORE_SITES[kind]}{OPEN_SCHEMA_SUFFIX}"].statements

    def held_none(opened: round_trips.SessionTrips) -> None:
        """No statement under the lock, which it holds past its opening for its `COMMIT` (or
        `ROLLBACK`) alone; two round trips in all (its opening and its end)."""
        assert opened.key == f"{STORE_SITES[kind]}{OPEN_SUFFIX}", opened.key
        assert opened.exclusive and opened.entered and opened.statements == 0
        assert not opened.shapes and opened.held_trips == 1 and opened.round_trips == 2

    with postgres_target() as url:
        made, _ = _open_of(trips, lambda: store(url).close())  # an empty database: made
        assert made.key == f"{STORE_SITES[kind]}{OPEN_SCHEMA_SUFFIX}"
        assert made.statements == 3 <= bound  # the schema's script, the fence's, the mark
        current, raised = _open_of(trips, lambda: store(url).close())
        assert raised is None
        held_none(current)
        with psycopg.connect(url, autocommit=True) as connection:  # a newer release's mark
            connection.execute(
                f"UPDATE {baseline.table} SET value = %s WHERE {baseline.key} = 'schema'",
                (f"{baseline.name}/{baseline.version + 1}",),
            )
        newer, raised = _open_of(trips, lambda: store(url).close())
        assert raised is not None and "newer Mendari" in str(raised)
        held_none(newer)
    with postgres_target() as url:
        make_released(url, kind)  # `/1`, as 0.1.2 and 0.2.0 made it
        older, raised = _open_of(trips, lambda: store(url).close())
        assert raised is None
        held_none(older)
        migrated, raised = _open_of(trips, lambda: store(url, migrate=True).close())
        assert raised is None
        assert migrated.key == f"{STORE_SITES[kind]}{OPEN_SCHEMA_SUFFIX}"
        # An empty registry has no version to attest in a fourth statement.
        assert migrated.statements == (3 if kind == "registry" else bound)
        again, raised = _open_of(trips, lambda: store(url).close())
        assert raised is None
        held_none(again)
    with postgres_target() as url:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(f"CREATE TABLE {anchor} (seq BIGINT PRIMARY KEY)")
        pre_release, raised = _open_of(trips, lambda: store(url).close())
        assert raised is not None and str(raised) == PRE_RELEASE
        # Its mark's table is not there: the opening's read of it finds none, and fails nothing.
        held_none(pre_release)


def test_the_registry_migrates_and_attests_in_four_statements(
    trips: RoundTrips, schema_url: str, tmp_path: Path
) -> None:
    from tests.test_registry_migration import as_released
    from tests.test_registry_rows import built, pem

    with RegistryStore(schema_url) as store:
        store.create_namespace("test", "community", "Synthetic")
        store.add_key("test", pem(1), by="operator")
        for version in ("1.0.0", "2.0.0"):
            store.publish("test", "router", version, built(tmp_path, "test/router", version, 1))
        as_released(store, schema_url, mark=1)
    migrated, raised = _open_of(trips, lambda: RegistryStore(schema_url, migrate=True).close())
    assert raised is None
    assert migrated.key == f"{STORE_SITES['registry']}{OPEN_SCHEMA_SUFFIX}"
    assert migrated.statements == LOCK_EXEMPTIONS[migrated.key].statements == 4
    assert migrated.shapes["INSERT hub_events"] == 1


@pytest.mark.parametrize(
    "mark", ["mendari-other/1", "mendari-engine/x", "a & <b>", "mendari-engine\x01/4", ""]
)
def test_a_mark_no_mendari_writes_is_refused_as_the_opening_reads_it(mark: str) -> None:
    """The opening reads the mark through `query_to_xml` (`_SCHEMA_MARK`): a value XML must
    escape, one no XML can hold, and an empty one are each read and refused as a plain read of
    the mark refused them, with the same message."""
    with postgres_target() as url:
        AuditStore(url).close()
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(
                f"UPDATE {ENGINE_SCHEMA.table} SET value = %s WHERE {ENGINE_SCHEMA.key} = 'schema'",
                (mark,),
            )
        with pytest.raises(MendariError, match="marked with something no Mendari writes"):
            AuditStore(url)


# How many instances start at once on an empty database, and how many times, in the test of
# their race: enough that most of them wait for the lock while the first makes the schema.
RACERS = 6
RACES = 3


@pytest.mark.parametrize("kind", ["engine", "registry"])
def test_cold_starts_racing_on_an_empty_database_run_no_statement_under_the_lock_but_one(
    kind: str, trips: RoundTrips
) -> None:
    """Several instances starting at once on an empty database (a first deploy, a scale-out):
    one makes the schema (`[open: schema]`, within its bound), and every other waits for the
    schema's lock in its opening, then finds the schema made and current, and runs no
    statement under the lock (`[open]` at 0, as the strict ratchet holds it). The opening's read
    of the mark cannot fail where its table is not there (`_SCHEMA_MARK`), so no opening is
    rolled back and lets the lock go to read the mark again under it: review of batch 7 found
    the earlier retry ran that read under the lock in 21 of 30 such opens."""
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL: the ratchet counts on Postgres")
    store: Any = AuditStore if kind == "engine" else RegistryStore
    bound = LOCK_EXEMPTIONS[f"{STORE_SITES[kind]}{OPEN_SCHEMA_SUFFIX}"].statements
    for _ in range(RACES):
        with postgres_target() as url:
            start = threading.Barrier(RACERS)
            failed: list[BaseException] = []

            def opens(
                url: str = url,
                start: threading.Barrier = start,
                failed: list[BaseException] = failed,
            ) -> None:
                try:
                    start.wait()
                    store(url).close()
                except BaseException as error:  # said below, on the test's thread
                    failed.append(error)

            with trips.measure() as measured:
                racers = [threading.Thread(target=opens) for _ in range(RACERS)]
                for racer in racers:
                    racer.start()
                for racer in racers:
                    racer.join()
            assert not failed, failed
            opened = [s for s in measured.sessions if s.kind == round_trips.OPEN]
            assert len(opened) == RACERS
            made = [s for s in opened if s.key.endswith(OPEN_SCHEMA_SUFFIX)]
            assert len(made) == 1 and made[0].statements == 3 <= bound
            for current in opened:
                if current is made[0]:
                    continue
                assert current.key == f"{STORE_SITES[kind]}{OPEN_SUFFIX}", current.key
                assert current.statements == 0 and not current.shapes, current.shapes
                assert current.round_trips == 2 and current.held_trips == 1


# A test file of its own for a pytest started here: a function of a module named as the
# product's are, which opens one exclusive session and runs as many statements in it as it is
# told, each with a parameter of PROBE_BYTES bytes. Two tests, so that under two workers each
# sees one.
PROBE = """
import os, uuid
import psycopg, pytest
from mendari.core.audit import AuditStore

URL = os.environ["MENDARI_TEST_DATABASE_URL"]
PRODUCT = {"__name__": "mendari.ratchet_probe"}
exec(
    "def write(backend, statements, size):\\n"
    "    with backend.session(exclusive=True) as db:\\n"
    "        for _ in range(statements):\\n"
    "            db.all('SELECT ? AS x', ('x' * size,))\\n",
    PRODUCT,
)


@pytest.fixture
def store():
    schema = f"ratchet_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(URL, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    try:
        separator = "&" if "?" in URL else "?"
        with AuditStore(f"{URL}{separator}options=-csearch_path%3D{schema}") as opened:
            yield opened
    finally:
        with psycopg.connect(URL, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.mark.parametrize("statements", [1, int(os.environ["PROBE_STATEMENTS"])])
def test_writes(store, statements):
    PRODUCT["write"](store._db, statements, int(os.environ["PROBE_BYTES"]))
    with store._db.session(exclusive=True) as db:  # the test's own: counted, never held
        db.all("SELECT 1")
"""
PROBE_SITE = "mendari.ratchet_probe:write"


def _run(
    test_file: Path, baseline: Path, mode: str, statements: int, size: int = 100
) -> tuple[int, str]:
    env = {
        **os.environ,
        "MENDARI_TEST_DATABASE_URL": POSTGRES_URL,
        "PYTHONPATH": str(ROOT),
        ENV: mode,
        BASELINE_ENV: str(baseline),
        "PROBE_STATEMENTS": str(statements),
        "PROBE_BYTES": str(size),
    }
    env.pop(DIR_ENV, None)  # a run of its own, also when this suite runs under the ratchet
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
    command += ["-p", "tests.lock_ratchet", "-n", "2", str(test_file)]
    ran = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True)
    return ran.returncode, ran.stdout + ran.stderr


def test_a_run_under_xdist_is_merged_and_held_to_its_baselines(tmp_path: Path) -> None:
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL: the ratchet counts on Postgres")
    test_file, baseline = tmp_path / "test_probe.py", tmp_path / "baseline.json"
    test_file.write_text(PROBE, encoding="utf-8")
    code, said = _run(test_file, baseline, "update", 4)
    assert code == 0, said
    sites = read_baseline(baseline)
    # The most either worker saw; the store's open (a new schema) is a site too; the test's own
    # is not.
    assert sites[PROBE_SITE] == 4 and len(sites) == 2 and OPEN_SCHEMA_SUFFIX in " ".join(sites)
    kept = read_baselines(baseline)
    assert kept.bytes[PROBE_SITE] == 400 and kept.parameters[PROBE_SITE] == 1
    assert kept.rows[PROBE_SITE] == 4 and kept.shapes[PROBE_SITE] == {"SELECT": 4}
    assert (tmp_path / SHAPES_NAME).is_file()
    assert (
        "(2 exclusive sessions of the tests' own code, or of a release that does not exist, "
        "are not held)"
    ) in said
    # Held to one statement whatever its baseline says (`HELD_TO_ONE`), since it is not listed
    # in `LOCK_EXEMPTIONS`: the run fails, and says so.
    code, said = _run(test_file, baseline, "check", 4)
    assert code == 1, said
    assert "2 sites open an exclusive session" in said
    held_to_one = f"OVER  {PROBE_SITE}: 4 statements under the lock, held to 1 (HELD_TO_ONE; "
    assert f"{held_to_one}baseline 4)" in said
    # At one statement, as every site not listed: written, then held.
    code, said = _run(test_file, baseline, "update", 1)
    assert code == 0, said
    sites = read_baseline(baseline)
    assert sites[PROBE_SITE] == 1 and read_baselines(baseline).bytes[PROBE_SITE] == 100
    code, said = _run(test_file, baseline, "check", 1)
    assert code == 0, said
    # One statement more under the lock: the run fails, and says where.
    code, said = _run(test_file, baseline, "check", 2)
    assert code == 1, said
    assert f"OVER  {PROBE_SITE}: 2 statements under the lock, baseline 1" in said
    assert "test_probe.py::test_writes[2]" in said and "2 passed" in said
    # As many statements with more bytes each: the bytes' baseline fails it.
    code, said = _run(test_file, baseline, "check", 1, size=200)
    assert code == 1, said
    assert f"BYTES {PROBE_SITE}: 200 bytes under the lock, baseline 100" in said
    # A site the baseline does not know fails it too.
    statements_only = {site: a_site(n) for site, n in sites.items() if site != PROBE_SITE}
    write_baseline(baseline, statements_only)
    code, said = _run(test_file, baseline, "check", 1)
    assert code == 1, said
    assert f"NEW   {PROBE_SITE}: 1 statements under the lock and no baseline" in said
    assert read_baseline(baseline).keys() == sites.keys() - {PROBE_SITE}  # check writes nothing


def test_a_release_that_does_not_exist_opens_no_site_of_the_product() -> None:
    """While the process plays a later release (`later_mark.released`), every session's site
    is named apart, in any thread, so its made-up catalog is held to no baseline of this one."""
    import threading

    from tests.support import round_trips

    def opener() -> str:
        return asker()

    def asker() -> str:
        return round_trips._site()

    assert opener().endswith(
        ":test_a_release_that_does_not_exist_opens_no_site_of_the_product.<locals>.opener"
    )
    with round_trips.another_release():
        named = opener()
        elsewhere: list[str] = []
        thread = threading.Thread(target=lambda: elsewhere.append(opener()))
        thread.start()
        thread.join()
    assert named.startswith(round_trips.LATER) and "mendari." not in named.partition(":")[0]
    assert elsewhere[0].startswith(round_trips.LATER)
    assert not opener().startswith(round_trips.LATER)
