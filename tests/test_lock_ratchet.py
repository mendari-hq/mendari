# SPDX-License-Identifier: Apache-2.0
"""The ratchet over the suite's exclusive sessions (`tests/lock_ratchet.py`): what it merges,
how it judges a run against a baseline, the file it keeps, and, on Postgres, a run of it under
pytest-xdist from start to end."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests import lock_ratchet
from tests.conftest import POSTGRES_URL, ROOT
from tests.lock_ratchet import (
    BASELINE,
    BASELINE_ENV,
    DIR_ENV,
    ENV,
    FORMAT,
    PRODUCT,
    distribution,
    judge,
    merge,
    read_baseline,
    report,
    write_baseline,
)

# Three of the product's sites, as the baseline names them.
RECORD = "mendari.core.audit._decisions:_Decisions.record"
HOLD = "mendari.core.audit._governance:_Governance.hold_automation"
OPEN = "mendari.core.audit._base:_Base.__init__ [open]"


def test_the_most_any_process_saw_is_kept(tmp_path: Path) -> None:
    one = {"sites": {RECORD: [9, "tests/test_a.py::test_one"], HOLD: [3, "t"]}, "other": 2}
    two = {"sites": {RECORD: [15, "tests/test_b.py::test_two"], OPEN: [40, ""]}, "other": 5}
    for name, wrote in (("sites-1-a.json", one), ("sites-2-b.json", two)):
        (tmp_path / name).write_text(json.dumps(wrote), encoding="utf-8")
    seen, other = merge(sorted(tmp_path.glob("sites-*.json")))
    assert seen == {RECORD: (15, "tests/test_b.py::test_two"), HOLD: (3, "t"), OPEN: (40, "")}
    assert other == 7
    assert merge([]) == ({}, 0)


def test_a_site_over_its_baseline_or_without_one_fails_and_is_named() -> None:
    baseline = {RECORD: 15, HOLD: 3, OPEN: 40}
    same = {RECORD: (15, "t"), HOLD: (3, "t"), OPEN: (40, "")}
    assert not judge(same, baseline).failed and judge(same, baseline).under == []
    verdict = judge({RECORD: (16, "tests/test_a.py::test_one"), "mendari.new:f": (1, "")}, baseline)
    assert verdict.failed
    assert (verdict.over, verdict.new) == ([RECORD], ["mendari.new:f"])
    assert verdict.unseen == sorted([HOLD, OPEN])
    said = report({RECORD: (16, "tests/test_a.py::test_one"), "mendari.new:f": (1, "")}, baseline)
    assert f"OVER  {RECORD}: 16 statements under the lock, baseline 15" in "\n".join(said)
    assert "(tests/test_a.py::test_one)" in "\n".join(said)
    assert "NEW   mendari.new:f: 1 statements under the lock and no baseline" in "\n".join(said)
    assert "tests/baselines/lock_ratchet.json" in "\n".join(said)
    # Fewer than the baseline, or not run: said, and no failure (one file runs few sites).
    fewer = judge({RECORD: (12, "t")}, baseline)
    assert not fewer.failed and fewer.under == [RECORD] and fewer.unseen == sorted([HOLD, OPEN])
    assert f"lower them with {ENV}=update" in report({RECORD: (12, "t")}, baseline)[-1]


def test_the_distribution_names_the_worst() -> None:
    sites = {f"mendari.m:f{number:02}": number for number in range(1, 15)}
    lines = distribution(sites)
    assert lines[0].startswith("14 sites open an exclusive session") and lines[0].endswith(": 14")
    assert [line.split()[0] for line in lines[1:]] == [str(n) for n in range(14, 4, -1)]
    assert distribution({}) == ["no site opened an exclusive session"]


def test_a_baseline_is_written_a_site_a_line_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    assert read_baseline(path) == {}  # none yet: every site is new
    write_baseline(path, {RECORD: (15, "t"), HOLD: (3, "t"), OPEN: (40, "")})
    assert read_baseline(path) == {RECORD: 15, HOLD: 3, OPEN: 40}
    lines = path.read_text(encoding="utf-8").splitlines()
    # By name: the last site has no comma after it.
    assert lines[-4:-2] == [f'    "{RECORD}": 15,', f'    "{HOLD}": 3']
    assert json.loads(path.read_text(encoding="utf-8"))["format"] == FORMAT
    path.write_text('{"format": "something-else/1", "sites": {}}', encoding="utf-8")
    with pytest.raises(pytest.UsageError, match="mendari-lock-ratchet/1"):
        read_baseline(path)


def test_the_repositorys_baseline_is_the_products_sites_by_name() -> None:
    sites = read_baseline(BASELINE)
    assert sites, "write it: MENDARI_LOCK_RATCHET=update on a run of the whole suite on Postgres"
    assert list(sites) == sorted(sites)
    assert {RECORD, HOLD, OPEN} <= set(sites)  # the examples above are real sites
    for site, statements in sites.items():
        assert site.startswith(PRODUCT) and ":" in site, site
        assert type(statements) is int and statements >= 0, site
    assert len(distribution(sites)) == min(len(sites), lock_ratchet.WORST) + 1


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


# A test file of its own for a pytest started here: a function of a module named as the
# product's are, which opens one exclusive session and runs as many statements in it as it is
# told. Two tests, so that under two workers each sees one.
PROBE = """
import os, uuid
import psycopg, pytest
from mendari.core.audit import AuditStore

URL = os.environ["MENDARI_TEST_DATABASE_URL"]
PRODUCT = {"__name__": "mendari.ratchet_probe"}
exec(
    "def write(backend, statements):\\n"
    "    with backend.session(exclusive=True) as db:\\n"
    "        for _ in range(statements):\\n"
    "            db.all('SELECT 1')\\n",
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
    PRODUCT["write"](store._db, statements)
    with store._db.session(exclusive=True) as db:  # the test's own: counted, never held
        db.all("SELECT 1")
"""
PROBE_SITE = "mendari.ratchet_probe:write"


def _run(test_file: Path, baseline: Path, mode: str, statements: int) -> tuple[int, str]:
    env = {
        **os.environ,
        "MENDARI_TEST_DATABASE_URL": POSTGRES_URL,
        "PYTHONPATH": str(ROOT),
        ENV: mode,
        BASELINE_ENV: str(baseline),
        "PROBE_STATEMENTS": str(statements),
    }
    env.pop(DIR_ENV, None)  # a run of its own, also when this suite runs under the ratchet
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]
    command += ["-p", "tests.lock_ratchet", "-n", "2", str(test_file)]
    ran = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True)
    return ran.returncode, ran.stdout + ran.stderr


def test_a_run_under_xdist_is_merged_and_held_to_its_baseline(tmp_path: Path) -> None:
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL: the ratchet counts on Postgres")
    test_file, baseline = tmp_path / "test_probe.py", tmp_path / "baseline.json"
    test_file.write_text(PROBE, encoding="utf-8")
    code, said = _run(test_file, baseline, "update", 4)
    assert code == 0, said
    sites = read_baseline(baseline)
    # The most either worker saw; the store's own open is a site too; the test's own is not.
    assert sites[PROBE_SITE] == 4 and len(sites) == 2 and "[open]" in " ".join(sites)
    assert "(2 exclusive sessions of the tests' own code are not held)" in said
    code, said = _run(test_file, baseline, "check", 4)
    assert code == 0, said
    assert "2 sites open an exclusive session" in said
    # One statement more under the lock: the run fails, and says where.
    code, said = _run(test_file, baseline, "check", 5)
    assert code == 1, said
    assert f"OVER  {PROBE_SITE}: 5 statements under the lock, baseline 4" in said
    assert "test_probe.py::test_writes[5]" in said and "2 passed" in said
    # A site the baseline does not know fails it too.
    write_baseline(baseline, {site: (n, "") for site, n in sites.items() if site != PROBE_SITE})
    code, said = _run(test_file, baseline, "check", 4)
    assert code == 1, said
    assert f"NEW   {PROBE_SITE}: 4 statements under the lock and no baseline" in said
    assert read_baseline(baseline).keys() == sites.keys() - {PROBE_SITE}  # check writes nothing
