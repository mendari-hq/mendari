# SPDX-License-Identifier: Apache-2.0
"""Offline interruption drills for the one-machine site, using disposable settings and stores."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest

from tests.test_deploy import KEPT, LONG_RUNNING, SITE, Site, posix, site_state
from tests.test_site_upgrade import CURRENT, OTHER, SIGNERS, WRITERS, no_switch, site_at

pytestmark = posix


@pytest.mark.parametrize("history", ["signed", "unknown"])
@pytest.mark.parametrize("operation", ["restore", "rollback"])
def test_a_pre_log_backup_cannot_replace_a_signed_or_unreadable_registry(
    tmp_path: Path, operation: str, history: str
) -> None:
    # No registry signer is configured now. Its removal cannot make a prior
    # signature disappear, and /3 has no log rows from which to infer it.
    site = site_at(tmp_path)
    assert site.run("upgrade", "--image", CURRENT).returncode == 0
    backup = site.note()["backup"]
    site_state(site, calls=[], history=history)
    before = (site.site / ".env").read_bytes()
    args = ("rollback", "--restore") if operation == "rollback" else ("restore",)
    result = site.run(*args, backup, "--yes")
    assert result.returncode == 1, result.stdout
    assert "registry" in result.stderr and "forward" in result.stderr
    assert (site.site / ".env").read_bytes() == before
    assert site.running() == sorted(LONG_RUNNING)
    assert "--restore backups/" not in site.run("rollback").stderr
    no_switch(site)


@pytest.mark.parametrize("which", ["copy_history", "history_stopped"])
def test_registry_history_is_checked_on_both_copies_after_draining_writers(
    tmp_path: Path, which: str
) -> None:
    site = Site(tmp_path, image=CURRENT, marks="5.4", writers=WRITERS, **{which: "signed"})
    (site.backups / KEPT).write_bytes(b"synthetic")
    result = site.run("restore", KEPT, "--yes")
    assert result.returncode != 0
    assert not any("jobs swap" in line or "log reopen" in line for line in site.lines())
    assert site.settings()["MENDARI_IMAGE"] == CURRENT


def test_no_live_database_cannot_prove_that_registry_signing_never_started(tmp_path: Path) -> None:
    site = Site(tmp_path, image=CURRENT, marks="5.3", writers=WRITERS, database=False, running=[])
    (site.backups / KEPT).write_bytes(b"synthetic")
    assert site.run("restore", KEPT, "--yes").returncode != 0
    no_switch(site)


def test_a_signed_registry_still_allows_a_same_mark_binary_return(tmp_path: Path) -> None:
    site = Site(
        tmp_path, image=CURRENT, previous=OTHER, marks="5.4", writers=WRITERS, history="signed"
    )
    result = site.run("rollback")
    assert result.returncode == 0, result.stderr
    assert site.settings()["MENDARI_IMAGE"] == OTHER
    assert not any("jobs swap" in line for line in site.lines())


def test_probe_distinguishes_an_unsigned_bridge_from_signed_or_incomplete_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.db import schema_snapshot
    from mendari.hub.log import RegistryLog
    from mendari.hub.registry import RegistryStore

    for key, value in SIGNERS.items():
        monkeypatch.setenv(key, value)
    source = str(tmp_path / "synthetic.db")
    history = runpy.run_path(str(SITE / "upgrade.py"))["registry_history"]
    with RegistryStore(source) as registry:
        with schema_snapshot(source) as db:
            assert history(db, 4) == "unsigned"  # log.expected alone is not a published root
        assert RegistryLog(registry).integrator().turn().signed
        with schema_snapshot(source) as db:
            assert history(db, 4) == "signed"
            assert history(db, 3) != "unsigned"  # stale or incomplete mark
            assert history(db, 0) != "unsigned"
        with registry._db.session(exclusive=True) as db:
            db.all("DELETE FROM hub_log_heads")
            assert history(db, 4) != "unsigned"  # root evidence survives
            db.all("DELETE FROM hub_meta WHERE key IN ('log.root','log.root-introduction')")
            db.all("DELETE FROM hub_log_leaves")
            assert history(db, 4) == "unknown"
