# SPDX-License-Identifier: Apache-2.0
"""The pooler trial (`scripts/trial_pooler.py`): ADR-0033's stage 1 through a pooler, which its
owner runs against the hosted pooler (Neon's) before stage 1 is merged, run here through
PgBouncer in transaction mode, so that the script works where it is to be run and a step that
fails says so and fails the run. Synthetic data only, in a database of the trial's own, dropped
at the end; the trial decides with the demo agent the release bundles (`release_agents`). Its
runs are skipped without `MENDARI_TEST_POOLER_URL`."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

import psycopg
import pytest

from mendari.core.db import PostgresBackend

ROOT = Path(__file__).resolve().parents[1]
POSTGRES_URL = os.environ.get("MENDARI_TEST_DATABASE_URL", "").strip()
POOLER_URL = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()

through_a_pooler = pytest.mark.skipif(
    not (POSTGRES_URL and POOLER_URL),
    reason="set MENDARI_TEST_POOLER_URL to run through a pooler (PgBouncer)",
)


def _script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "trial_pooler", ROOT / "scripts" / "trial_pooler.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


trial = _script()


def trial_databases() -> set[str]:
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        rows = connection.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE 'mendari_trial_%'"
        ).fetchall()
    return {row[0] for row in rows}


def run(monkeypatch: pytest.MonkeyPatch) -> int:
    """The script's command, its settings put back after: it leaves this shell's `MENDARI_*`
    out of the engine's way."""
    for name, value in os.environ.items():
        if name.startswith("MENDARI_"):
            monkeypatch.setenv(name, value)
    return int(trial.main(["--database-url", POSTGRES_URL, "--pooler-url", POOLER_URL]))


@through_a_pooler
@pytest.mark.usefixtures("release_agents")
def test_stage_1_holds_through_a_pooler_in_transaction_mode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each step holds through PgBouncer: the records, a write cut once committed answered as
    recorded, a write cut while its `COMMIT` ran ended and answered busy, the chain; and the
    trial's database is gone."""
    before = trial_databases()
    assert run(monkeypatch) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"ok: {trial.RECORDS} decisions recorded through the pooler and read back",
        "ok: a write cut once committed was looked up and answered as recorded",
        "ok: a write cut while its COMMIT ran had its backend ended, was answered busy with "
        "nothing kept, and the next try recorded it",
        "ok: the chain verifies",
    ]
    assert trial_databases() <= before


@through_a_pooler
@pytest.mark.usefixtures("release_agents")
def test_a_step_that_fails_is_said_and_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pooler that does not let the look-up tell (here, its every look-up answers nothing):
    both cut steps fail, each said with its error on a line of its own (the driver's message
    has several), the others still run, and the run fails."""
    monkeypatch.setattr(PostgresBackend, "outcome", lambda self, xid, pid: None)
    assert run(monkeypatch) == 1
    said = capsys.readouterr().out.splitlines()
    assert said[0] == f"ok: {trial.RECORDS} decisions recorded through the pooler and read back"
    assert said[1] == "ok: the chain verifies"
    assert [line.split(": ")[1] for line in said[2:]] == [
        "a cut write the server committed",
        "a cut write the server was still running",
    ]
    assert all(line.startswith("FAIL: ") and "OperationalError: " in line for line in said[2:])


def test_a_database_url_name_and_its_options_are_the_trial_s() -> None:
    """The trial's database replaces the URL's, and a startup `options` (which a pooler in
    transaction mode does not keep) is left out; TLS and the rest are kept, as Neon needs."""
    url = (
        "postgresql://u:p@ep-x-pooler.example.org/neondb?sslmode=require&options=-csearch_path%3Dx"
    )
    assert trial.with_database(url, "mendari_trial_1") == (
        "postgresql://u:p@ep-x-pooler.example.org/mendari_trial_1?sslmode=require"
    )
