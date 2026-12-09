# SPDX-License-Identifier: Apache-2.0
"""The most connections a deployment opens to its database (`tests/support/connection_budget.py`,
E3's batch 8): the formula follows the settings, a store holds no more than it in a process,
and the figures the docs state for the install and the hosted service are the formula's.

The load job (`tests/support/load_job.py`, CI's job `load`) holds a server under load to the
same figure, from the pools' own counts and, through PgBouncer, `SHOW CLIENTS` and `SHOW POOLS`.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path

import pytest

from mendari.core.audit import AuditStore
from mendari.core.db import Bounds
from tests.conftest import postgres_target
from tests.support.connection_budget import (
    DEPLOYMENTS,
    LOOKUP,
    OPEN,
    Shape,
    direct,
    most_connections,
    per_process,
    pooled,
)
from tests.support.load_server import install_tally

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "deploying-with-phi.md"


def test_the_budget_is_each_stores_four_pools_and_an_open() -> None:
    bounds = Bounds(readers=4, writers=2, counters=2, unchained=2)
    assert (OPEN, LOOKUP) == (1, 0)
    assert per_process(Shape(bounds=bounds)) == 11
    assert per_process(Shape(stores=2, bounds=bounds)) == 21
    assert most_connections(Shape(processes=3, stores=2, others=1, bounds=bounds)) == 64
    wider = Bounds(readers=9, writers=3, counters=1, unchained=5)
    assert per_process(Shape(bounds=wider)) == 19


def test_the_budget_reads_the_deployments_pool_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MENDARI_DB_POOL", "MENDARI_DB_WRITERS", "MENDARI_DB_COUNTERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("MENDARI_DB_UNCHAINED", raising=False)
    assert most_connections(DEPLOYMENTS["install"]) == 23  # engine 11, an operator's 11, backup 1
    assert per_process(DEPLOYMENTS["hosted"]) == 21
    assert (pooled(DEPLOYMENTS["hosted"]), direct(DEPLOYMENTS["hosted"])) == (20, 1)
    monkeypatch.setenv("MENDARI_DB_POOL", "12")
    monkeypatch.setenv("MENDARI_DB_UNCHAINED", "3")
    assert most_connections(DEPLOYMENTS["install"]) == 2 * ((12 + 2 + 2 + 3) + 1) + 1
    assert per_process(DEPLOYMENTS["hosted"]) == 2 * 19 + 1


def test_the_guide_states_the_formulas_figures(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MENDARI_DB_POOL", "MENDARI_DB_WRITERS", "MENDARI_DB_COUNTERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("MENDARI_DB_UNCHAINED", raising=False)
    guide = " ".join(GUIDE.read_text(encoding="utf-8").split())
    install = most_connections(DEPLOYMENTS["install"])
    hosted = per_process(DEPLOYMENTS["hosted"])
    single = per_process(Shape())
    assert f"a process opens at most {single} connections, or {hosted} with the registry" in guide
    bundled = "against the bundled Postgres's `max_connections` of 100"
    assert f"held to a process's {single}" in guide
    assert f"**{install} at most**, {bundled}" in guide
    assert f"opens **{hosted} for each instance**" in guide
    assert f"**{pooled(DEPLOYMENTS['hosted'])} through Neon's pooled endpoint**" in guide
    assert f"**{direct(DEPLOYMENTS['hosted'])} on the direct endpoint**" in guide
    assert f"the instances times {hosted} must" in guide
    # Every operator command runs in a one-off engine container (`in_engine`), one at a time:
    # what the install's `commands` counts.
    site = (ROOT / "deploy" / "site" / "mendari-site").read_text(encoding="utf-8")
    assert 'in_engine "$VERIFY"' in site and "opens_with" in site
    # The bundled Postgres keeps its default `max_connections`, which the guide names.
    compose = (ROOT / "deploy" / "site" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "max_connections" not in compose
    assert re.search(r"pg_dump --format=custom", (ROOT / "deploy/site/jobs.sh").read_text())


def test_a_store_under_every_kind_of_work_holds_no_more_than_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Postgres store opened and then asked for more of each pool's sessions than the pool
    holds, at once: the connections it held at most are within one process's budget, the open's
    own (`direct`) one at most, and each pool reached its size."""
    with postgres_target() as url:
        for name in ("MENDARI_DB_POOL", "MENDARI_DB_WRITERS", "MENDARI_DB_COUNTERS"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv("MENDARI_DB_UNCHAINED", raising=False)
        tally = install_tally(monkeypatch.setattr)
        with AuditStore(url) as store:
            backend = store._db
            failed: list[BaseException] = []

            def hold(kind: str) -> None:
                try:
                    if kind == "reader":
                        context = backend.session(exclusive=False)
                    elif kind == "writer":
                        context = backend.session(exclusive=True)
                    elif kind == "counter":
                        context = backend.session(exclusive=False, counter=True)
                    else:
                        context = backend.unchained()
                    with context as db:
                        db.one("SELECT 1 AS one")
                        time.sleep(0.5)
                except BaseException as error:  # reported below, with the test's own thread
                    failed.append(error)

            kinds = ["reader"] * 6 + ["writer"] * 3 + ["counter"] * 3 + ["unchained"] * 3
            threads = [threading.Thread(target=hold, args=(kind,)) for kind in kinds]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
            assert not failed, failed
            assert not any(thread.is_alive() for thread in threads)
            taken = tally.take()
        budget = per_process(Shape())
        assert taken["most_total"] <= budget, taken
        assert taken["most"].get("direct", 0) <= OPEN, taken
        bounds = Bounds()
        by_pool = {name.rsplit("-", 1)[-1]: most for name, most in taken["most"].items()}
        assert by_pool["readers"] <= bounds.readers
        assert by_pool["writers"] <= bounds.writers
        assert by_pool["counters"] <= bounds.counters
        assert by_pool["unchained"] <= bounds.unchained
        assert by_pool["readers"] == bounds.readers  # the pool filled: the bound was reached
