# SPDX-License-Identifier: Apache-2.0
"""The change in retry ownership needs an offline cut even on an engine-only /5."""

from __future__ import annotations

import hashlib
import json
import re
import runpy
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.test_deploy import LONG_RUNNING, SITE, STARTS, Site, first, posix, site_state
from tests.test_site_upgrade import (
    CURRENT,
    OTHER,
    PREVIOUS,
    WRITERS,
    configured,
    no_switch,
    seed,
    site_at,
)

pytestmark = posix

NEXT = "registry.example/mendari:next@sha256:" + "d" * 64
FORWARD = ("upgrade", "--image", CURRENT)
RESUME = ("upgrade", "--resume")
STOP = "stop proxy jobs engine"
DUMP = "jobs upgrade-backup 123-42"
SWITCH = "mendari.install image"


def listing(image: str, database: str) -> str:
    """The line that lists what `database` (as the engine's shell reads it) holds outstanding,
    read with `image`: the newer of the two, whichever way the switch goes."""
    return (
        f"  MENDARI_IMAGE={image} docker compose run --rm --no-deps -T engine sh -c "
        f"'mendari system outstanding --db \"{database}\"'"
    )


def listings(output: str) -> list[str]:
    return [line for line in output.splitlines() if "mendari system outstanding" in line]


KEPT = "postgresql://mendari:$POSTGRES_PASSWORD@postgres:5432/"


def engine_only(tmp_path: Path, **state: Any) -> Site:
    return Site(tmp_path, image=PREVIOUS, marks="5.0", writers=WRITERS, **state)


def stopped_cut(site: Site, marker: str) -> None:
    state = json.loads(site.state.read_text())
    assert marker in state["pending_at_stop"]
    assert marker in state["pending_at_backup"]
    assert state["running_at_backup"] == ["postgres"]
    lines = site.lines()
    assert first(lines, STOP) < first(lines, DUMP) < first(lines, SWITCH) < first(lines, STARTS)
    assert not [line for line in lines if "jobs.sh backup" in line]


def test_engine_only_check_reports_the_maintenance_window_without_taking_it(tmp_path: Path) -> None:
    site = engine_only(tmp_path)
    checked = site.run(*FORWARD, "--check")
    assert checked.returncode == 0, checked.stderr
    assert "mendari-engine: /5, up to date" in checked.stdout
    assert "mendari-registry: not in this database" in checked.stdout
    advice = checked.stdout.lower()
    for phrase in ("0.5.0", "0.5.1", "retry", "drain", "backup", "paid", "upload"):
        assert phrase in advice
    assert listings(checked.stdout) == [listing(CURRENT, "$DATABASE_URL")]
    assert "--cutover" in advice and "0.5.2" in advice and "sample" in advice
    assert not list(site.backups.iterdir())
    no_switch(site)


@pytest.mark.parametrize("command", [FORWARD, ("rollback",)])
def test_both_commands_drain_before_a_forward_switch_on_engine_five(
    tmp_path: Path, command: tuple[str, ...]
) -> None:
    site = engine_only(tmp_path, previous=CURRENT)
    ran = site.run(*command)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    stopped_cut(site, ".upgrade-pending")
    assert not [line for line in site.lines() if line.endswith("-T migrate")]
    assert "migrated the database" not in ran.stdout and "cannot open it" not in ran.stdout
    assert "rollback --restore" in ran.stdout and "retry" in ran.stdout.lower()
    note = site.note()
    assert (note["before"], note["after"]) == ("5.0", "5.0")
    assert (note["from"], note["to"]) == (PREVIOUS, CURRENT)
    assert (note["from_version"], note["to_version"]) == ("0.5.0", "0.5.1")
    assert note["database"] == "123-42"
    assert (
        note["sha256"] == hashlib.sha256((site.backups / note["backup"]).read_bytes()).hexdigest()
    )
    assert site.settings()["MENDARI_IMAGE"] == CURRENT
    assert site.running() == sorted(LONG_RUNNING)
    assert not (site.backups / ".upgrade-pending").exists()


@pytest.mark.parametrize("version", ["0.2.0", "0.4.2", "0.5.0"])
def test_the_image_release_decides_even_when_tags_and_writer_pairs_look_alike(
    tmp_path: Path, version: str
) -> None:
    # Deliberately uninformative image names. No mounted registry to distinguish the writers.
    site = Site(
        tmp_path,
        image=OTHER,
        marks="5.0",
        writers={OTHER: "5.4", CURRENT: "5.4"},
        versions={OTHER: version, CURRENT: "0.5.10"},
    )
    ran = site.run(*FORWARD)
    assert ran.returncode == 0, ran.stderr
    stopped_cut(site, ".upgrade-pending")
    assert site.note()["from_version"] == version


@pytest.mark.parametrize("version", ["0.5.0", "0.5.1"])
def test_two_builds_of_one_release_still_switch_in_place(tmp_path: Path, version: str) -> None:
    site = engine_only(tmp_path, versions={PREVIOUS: version, CURRENT: version})
    assert site.run(*FORWARD).returncode == 0
    assert site.run("rollback").returncode == 0
    assert site.settings()["MENDARI_IMAGE"] == PREVIOUS
    assert not [line for line in site.lines() if line.startswith("stop ") or DUMP in line]
    assert not (site.backups / ".upgrade").exists()


@pytest.mark.parametrize("version", ["", "0.05.0", "0.5", "0.5.1-rc1", "mistake"])
def test_an_unrecognised_image_version_never_implies_compatibility(
    tmp_path: Path, version: str
) -> None:
    site = engine_only(tmp_path, versions={PREVIOUS: version})
    assert site.run(*FORWARD).returncode == 1
    no_switch(site)


@pytest.mark.parametrize(
    ("stage", "committed"),
    [
        (STOP, False),
        (STOP, True),
        (DUMP, False),
        (DUMP, True),
        ("upgrade.py prepare", False),
        (SWITCH, False),
        (SWITCH, True),
        ("upgrade.py finish", False),
    ],
)
def test_no_ordinary_start_after_a_cut_and_no_replacement_of_a_verified_dump(
    tmp_path: Path, stage: str, committed: bool
) -> None:
    site = engine_only(tmp_path, rules=[{"when": stage, "status": 1, "committed": committed}])
    cut = site.run(*FORWARD)
    assert cut.returncode == 1, cut.stdout
    assert "upgrade --resume" in cut.stderr
    assert not [line for line in site.lines() if re.search(STARTS, line)]
    pending = site.backups / ".upgrade-pending"
    original = pending.read_bytes()
    note = site.backups / ".upgrade"
    saved = note.read_bytes() if note.exists() else None
    if stage != STOP or committed:
        assert site.running() == ["postgres"]
    site_state(site, calls=[], rules=[])
    before = (site.site / ".env").read_bytes()
    for args in (("start",), ("install", "--no-start"), ("rollback",), FORWARD, ("lift", "1")):
        assert site.run(*args).returncode == 1, args
    checked = site.run(*RESUME, "--check")
    assert checked.returncode == 0, checked.stderr
    assert pending.read_bytes() == original and (site.site / ".env").read_bytes() == before
    no_switch(site)
    assert not [line for line in site.lines() if DUMP in line]
    resumed = site.run(*RESUME)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert not pending.exists() and site.settings()["MENDARI_IMAGE"] == CURRENT
    assert site.settings()["MENDARI_IMAGE_PREVIOUS"] == PREVIOUS
    assert site.running() == sorted(LONG_RUNNING)
    assert not [line for line in site.lines() if line.endswith("-T migrate")]
    if saved is not None:
        assert note.read_bytes() == saved
        assert not [line for line in site.lines() if DUMP in line]
    if stage == "upgrade.py finish" or (stage == SWITCH and committed):
        assert not [line for line in site.lines() if SWITCH in line]


@pytest.mark.parametrize("survivor", ["engine", "jobs", "proxy", "migrate"])
def test_a_stop_reply_cannot_prove_quiescence(tmp_path: Path, survivor: str) -> None:
    site = engine_only(tmp_path, survivors=[survivor])
    refused = site.run(*FORWARD)
    assert refused.returncode == 1 and survivor in refused.stderr
    assert not [line for line in site.lines() if DUMP in line or SWITCH in line]
    assert site.run("start").returncode == 1


@pytest.mark.parametrize("stage", [STOP, SWITCH])
@pytest.mark.parametrize("change", ["image", "database", "marks", "release", "hash-key"])
def test_a_pending_cut_cannot_migrate_to_other_evidence(
    tmp_path: Path, stage: str, change: str
) -> None:
    site = engine_only(tmp_path, rules=[{"when": stage, "status": 1, "committed": True}])
    configured(site, MENDARI_INPUT_HASH_KEY=seed(6))
    cut = site.run(*FORWARD)
    assert cut.returncode == 1
    pending = site.backups / ".upgrade-pending"
    evidence = pending.read_bytes()
    assert seed(6) not in cut.stdout + cut.stderr + evidence.decode() + "".join(site.lines())
    site_state(site, rules=[], calls=[])
    if change == "image":
        site_state(site, ids={CURRENT: "sha256:" + "9" * 64})
    elif change == "database":
        site_state(site, database_id="123-43")
    elif change == "marks":
        site_state(site, marks="5.3")
    elif change == "release":
        site_state(site, versions={PREVIOUS: "0.5.1"})
    else:
        configured(site, MENDARI_INPUT_HASH_KEY=seed(7))
    for args in ((*RESUME, "--check"), RESUME):
        refused = site.run(*args)
        assert refused.returncode == 1, refused.stdout
        assert pending.read_bytes() == evidence and site.running() == ["postgres"]
        assert seed(7) not in refused.stdout + refused.stderr + "".join(site.lines())
        no_switch(site)


@pytest.mark.parametrize("fault", ["empty", "different", "writer", "note"])
def test_same_marks_do_not_let_resume_ignore_an_uncertain_cut(tmp_path: Path, fault: str) -> None:
    site = engine_only(tmp_path, rules=[{"when": SWITCH, "status": 1}])
    assert site.run(*FORWARD).returncode == 1
    site_state(site, rules=[], calls=[])
    dump = site.backups / site.note()["backup"]
    if fault == "writer":
        site_state(site, running=["postgres", "engine"])
    elif fault == "note":
        (site.backups / ".upgrade").write_text("different history")
    else:
        dump.write_bytes(b"" if fault == "empty" else b"different backup")
    for args in ((*RESUME, "--check"), RESUME):
        assert site.run(*args).returncode == 1
        no_switch(site)
    assert site.settings()["MENDARI_IMAGE"] == PREVIOUS


def test_an_older_engine_source_is_fenced_even_if_the_first_dump_fails(tmp_path: Path) -> None:
    site = Site(
        tmp_path,
        image=OTHER,
        marks="4.3",
        writers={OTHER: "4.3", CURRENT: "5.4"},
        versions={OTHER: "0.4.2", CURRENT: "0.5.1"},
        opens_log=True,
        rules=[{"when": DUMP, "status": 1}],
    )
    failed = site.run(*FORWARD)
    assert failed.returncode == 1 and site.running() == ["postgres"]
    origin = site.settings()["MENDARI_LOG_ORIGIN"]
    assert site.run("start").returncode == 1
    site_state(site, calls=[], rules=[{"when": "-T migrate", "status": 1, "marks": "5.3"}])
    assert site.run(*RESUME).returncode == 1
    saved = site.note()
    site_state(site, rules=[], calls=[])
    resumed = site.run(*RESUME)
    assert resumed.returncode == 0, resumed.stderr
    assert site.note() == saved and site.settings()["MENDARI_LOG_ORIGIN"] == origin
    assert not [line for line in site.lines() if "install added" in line or DUMP in line]


def test_startup_failure_cannot_offer_an_in_place_downgrade_even_without_a_registry(
    tmp_path: Path,
) -> None:
    site = engine_only(tmp_path, rules=[{"when": "up -d --remove-orphans", "committed": True}])
    failed = site.run(*FORWARD)
    assert failed.returncode == 1 and site.settings()["MENDARI_IMAGE"] == CURRENT
    assert "./mendari-site rollback'" not in failed.stderr
    assert "admission" in failed.stderr.lower()
    site_state(site, rules=[], calls=[])
    for command in (("rollback",), ("upgrade", "--image", PREVIOUS), ("upgrade", "--resume")):
        result = site.run(*command)
        assert result.returncode == 1, result.stdout
        assert site.settings()["MENDARI_IMAGE"] == CURRENT
        no_switch(site)


def test_rollback_without_a_matching_pre_cutover_record_cannot_run_the_older_reader(
    tmp_path: Path,
) -> None:
    site = Site(tmp_path, image=CURRENT, previous=PREVIOUS, marks="5.0", writers=WRITERS)
    assert site.run("rollback").returncode == 1
    assert site.run("upgrade", "--image", PREVIOUS).returncode == 1
    no_switch(site)


@pytest.mark.parametrize("mounted", [False, True])
def test_retry_rollback_uses_the_original_dump_and_takes_a_stopped_copy_of_the_new_side(
    tmp_path: Path, mounted: bool
) -> None:
    site = site_at(tmp_path) if mounted else engine_only(tmp_path)
    assert site.run(*FORWARD).returncode == 0
    note = site.note()
    original = note["backup"]
    site_state(site, calls=[])
    refusal = site.run("rollback")
    assert refusal.returncode == 1 and "rollback --restore backups/" + original in refusal.stderr
    assert "retry" in refusal.stderr.lower()
    assert listings(refusal.stdout) == [listing(CURRENT, "$DATABASE_URL")]
    assert site.run("rollback", "--restore", original, stdin="no\n").returncode == 1
    no_switch(site)
    ran = site.run("rollback", "--restore", original, "--yes")
    assert ran.returncode == 0, ran.stdout + ran.stderr
    stopped_cut(site, ".restore-pending")
    assert site.note() == note and site.settings()["MENDARI_IMAGE"] == PREVIOUS
    assert any("jobs restore-into " in line and line.endswith(original) for line in site.lines())
    assert any("automation hold" in line for line in site.lines())
    assert "paid" in ran.stdout.lower() and "upload" in ran.stdout.lower()
    (receipt,) = site.backups.glob(".restore-*.json")
    plan = json.loads(receipt.read_text())["plan"]
    assert listings(ran.stdout)[-1] == listing(CURRENT, f"{KEPT}mendari_before_{plan['stamp']}")
    kept = ran.stdout.split("What the kept database holds outstanding", 1)[1]
    assert "--cutover" in kept and "0.5.2" in kept and "sample" in kept
    assert all(f"MENDARI_IMAGE={CURRENT} " in line for line in listings(ran.stdout))
    assert plan["name"] == original and plan["safety"] != original
    assert (
        plan["safety_sha256"]
        == hashlib.sha256((site.backups / plan["safety"]).read_bytes()).hexdigest()
    )


@pytest.mark.parametrize("stage", [STOP, DUMP, "jobs restore-into", SWITCH, "jobs swap"])
def test_a_cut_during_retry_rollback_stays_closed_until_restore_resume(
    tmp_path: Path, stage: str
) -> None:
    site = engine_only(tmp_path)
    assert site.run(*FORWARD).returncode == 0
    original = site.note()["backup"]
    site_state(site, calls=[], rules=[{"when": stage, "committed": True}])
    cut = site.run("rollback", "--restore", original, "--yes")
    assert cut.returncode == 1 and "restore --resume" in cut.stderr
    assert site.running() == ["postgres"] and site.run("start").returncode == 1
    assert not [line for line in site.lines() if re.search(STARTS, line)]
    assert site.run("rollback").returncode == 1
    site_state(site, rules=[], calls=[])
    resumed = site.run("restore", "--resume")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert site.settings()["MENDARI_IMAGE"] == PREVIOUS and site.running() == sorted(LONG_RUNNING)
    if stage not in (STOP, DUMP):
        assert not [line for line in site.lines() if DUMP in line]
    if stage in (SWITCH, "jobs swap"):
        assert not [line for line in site.lines() if SWITCH in line]
    if stage == "jobs swap":
        assert not [line for line in site.lines() if "jobs swap " in line]


def test_the_live_probe_reports_the_installed_version_and_only_a_request_key_commitment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mendari import AuditStore, __version__
    from mendari.core.audit import ENGINE_SCHEMA
    from mendari.core.db import schema_snapshot

    target, mark = str(tmp_path / "engine.db"), str(ENGINE_SCHEMA.version)
    AuditStore(target).close()
    helper = runpy.run_path(str(SITE / "upgrade.py"))
    probe = helper["probe"]

    @contextmanager
    def local(name: str) -> Iterator[Any]:
        with schema_snapshot(target) as db:
            yield db, "123-42", target, True

    monkeypatch.setitem(probe.__globals__, "snapshot", local)
    seen = []
    for key in (seed(6), seed(7)):
        monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", key)
        probe()
        result = capsys.readouterr().out.strip()
        assert key not in result
        fields = result.split()
        assert fields[:5] == ["site/3", "123-42", mark, "0", mark]
        assert fields[-2] == __version__ and re.fullmatch("[a-f0-9]{64}", fields[-1])
        seen.append(fields[-1])
    assert seen[0] != seen[1]


@pytest.mark.parametrize("status", ["paused", "restarting"])
def test_a_suspended_writer_is_not_a_stopped_writer(tmp_path: Path, status: str) -> None:
    site = engine_only(tmp_path, nonrunning={"engine": status})
    failed = site.run(*FORWARD)
    assert failed.returncode == 1 and "engine" in failed.stderr
    assert site.run("start").returncode == 1
    assert not [line for line in site.lines() if DUMP in line or SWITCH in line]


def test_an_offline_backup_crash_checks_the_whole_archive_before_publication(
    tmp_path: Path,
) -> None:
    from tests.test_deploy import Jobs

    jobs = Jobs(tmp_path)
    (jobs.answers / "psql.rows").write_text("123-42\n")
    # A readable table of contents alone cannot rule out a cut in the data.
    (jobs.tools / "pg_restore").write_text(
        '#!/bin/sh\ncase "$1" in --list) exit 0 ;; *) exit 1 ;; esac\n'
    )
    failed = jobs.run("upgrade-backup", "123-42")
    assert failed.returncode != 0 and not failed.stdout and not jobs.dumps()
    query = jobs.asked()[0]
    assert "pg_stat_activity" in query and "pg_prepared_xacts" in query


@pytest.mark.parametrize("fault", ["note", "safety", "old-backup", "hash", "image"])
def test_rollback_revalidates_both_dumps_and_the_image_pair_before_swap(
    tmp_path: Path, fault: str
) -> None:
    site = engine_only(tmp_path)
    configured(site, MENDARI_INPUT_HASH_KEY=seed(6))
    assert site.run(*FORWARD).returncode == 0
    original = site.note()["backup"]
    site_state(site, calls=[], rules=[{"when": SWITCH, "status": 1}])
    stopped = site.run("rollback", "--restore", original, "--yes")
    assert stopped.returncode == 1 and "restore --resume" in stopped.stderr
    assert site.running() == ["postgres"]
    site_state(site, calls=[], rules=[])
    if fault == "note":
        (site.backups / ".upgrade").write_text("unrelated note")
    elif fault == "old-backup":
        (site.backups / original).write_bytes(b"substituted")
    elif fault == "safety":
        (safety,) = [name for name in site.made() if name != original]
        (site.backups / safety).write_bytes(b"substituted")
    elif fault == "hash":
        configured(site, MENDARI_INPUT_HASH_KEY=seed(7))
    else:
        site_state(site, ids={PREVIOUS: "sha256:" + "9" * 64})
    assert site.run("restore", "--resume").returncode == 1 and site.run("start").returncode == 1
    assert not [line for line in site.lines() if "jobs swap " in line or SWITCH in line]
    assert site.running() == ["postgres"]


def test_an_already_switched_image_cannot_explain_a_missing_same_mark_note(tmp_path: Path) -> None:
    site = engine_only(tmp_path, rules=[{"when": SWITCH, "committed": True}])
    assert site.run(*FORWARD).returncode == 1
    assert site.settings()["MENDARI_IMAGE"] == CURRENT
    (site.backups / ".upgrade").unlink()
    site_state(site, rules=[], calls=[])
    for args in ((*RESUME, "--check"), RESUME):
        assert site.run(*args).returncode == 1
        no_switch(site)
    assert not (site.backups / ".upgrade").exists()


def test_a_registry_signing_during_drain_stops_rollback_before_staging(tmp_path: Path) -> None:
    site = site_at(tmp_path)
    assert site.run(*FORWARD).returncode == 0
    site_state(site, calls=[], history_stopped="signed")
    result = site.run("rollback", "--restore", site.note()["backup"], "--yes")
    assert result.returncode == 1 and "repair forward" in result.stderr
    assert site.running() == ["postgres"]
    assert not [line for line in site.lines() if "restore-into" in line or SWITCH in line]
    assert site.run("start").returncode == 1


def test_an_ordinary_restore_cannot_give_the_newer_rollback_copy_to_the_old_engine(
    tmp_path: Path,
) -> None:
    site = engine_only(tmp_path)
    assert site.run(*FORWARD).returncode == 0
    original = site.note()["backup"]
    rolled = site.run("rollback", "--restore", original, "--yes")
    assert rolled.returncode == 0, rolled.stderr
    # The first audit head shown by a restore must belong to the restored copy.
    assert rolled.stdout.count('"head":') == 1
    (safety,) = [name for name in site.made() if name != original]
    assert safety.endswith("-after-0.5.0.dump")
    site_state(site, calls=[])
    renamed = "mendari-20261213T000000Z.dump"
    (site.backups / renamed).write_bytes((site.backups / safety).read_bytes())
    for name in (safety, renamed):
        refused = site.run("restore", name, "--yes")
        assert refused.returncode == 1 and "retry" in refused.stderr.lower()
        assert site.settings()["MENDARI_IMAGE"] == PREVIOUS
        no_switch(site)


def test_a_rollback_dump_keeps_its_release_warning_outside_the_site(tmp_path: Path) -> None:
    from tests.test_deploy import Jobs

    jobs = Jobs(tmp_path)
    (jobs.answers / "psql.rows").write_text("123-42\n")
    result = jobs.run("upgrade-backup", "123-42", "rollback")
    assert result.returncode == 0
    assert jobs.dumps() == [result.stdout.strip()] == ["mendari-20261128T000000Z-after-0.5.0.dump"]


def test_the_running_engine_must_be_the_release_that_preflight_checked(tmp_path: Path) -> None:
    # Two current releases in the settings would normally switch in place.
    site = Site(tmp_path, image=OTHER, marks="5.0", writers=WRITERS, serving_image=PREVIOUS)
    for command in ((*FORWARD, "--check"), FORWARD):
        refused = site.run(*command)
        assert refused.returncode == 1 and "running" in refused.stderr
        no_switch(site)
        assert not site.made()


def test_an_upgrade_in_place_cut_before_its_start_is_finished_by_running_it_again(
    tmp_path: Path,
) -> None:
    """Killed once .env names the new version and before it was started: the one before still
    serves, nothing is pending, and both read each other's records."""
    site = Site(
        tmp_path, image=OTHER, previous=CURRENT, marks="5.0", writers=WRITERS, serving_image=CURRENT
    )
    ran = site.run("upgrade", "--image", OTHER)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert f"{OTHER} is recorded, and {CURRENT} still serves: starting the one recorded." in (
        ran.stdout
    )
    assert len([line for line in site.lines() if re.search(STARTS, line)]) == 1
    assert not [line for line in site.lines() if "backup" in line or SWITCH in line]
    again = site.run("upgrade", "--image", OTHER)
    assert again.returncode == 0 and "Nothing to do" in again.stdout


@pytest.mark.parametrize(
    "command",
    [("upgrade", "--image", OTHER, "--check"), ("upgrade", "--image", NEXT), ("rollback",)],
)
def test_a_switch_cut_before_its_start_names_the_start_that_finishes_it(
    tmp_path: Path, command: tuple[str, ...]
) -> None:
    site = Site(
        tmp_path,
        image=OTHER,
        previous=CURRENT,
        marks="5.0",
        writers={**WRITERS, NEXT: "5.4"},
        serving_image=CURRENT,
    )
    refused = site.run(*command)
    assert refused.returncode == 1
    assert f"{OTHER} is recorded, and {CURRENT} still serves" in refused.stderr
    assert "./mendari-site start" in refused.stderr and "Nothing was changed" in refused.stderr
    no_switch(site)
    assert site.run("start").returncode == 0
    assert "Nothing to do" in site.run("upgrade", "--image", OTHER).stdout


def test_a_rollback_in_place_cut_before_its_start_is_finished_by_start(tmp_path: Path) -> None:
    """Run again it would be the way back to the newer version, so it names `start` instead."""
    cut = {"when": "-T migrate", "status": 1}
    site = Site(
        tmp_path,
        image=OTHER,
        previous=CURRENT,
        marks="5.0",
        writers=WRITERS,
        serving_image=OTHER,
        rules=[cut],
    )
    assert site.run("rollback").returncode == 1
    assert site.settings()["MENDARI_IMAGE"] == CURRENT
    site_state(site, calls=[], rules=[])
    refused = site.run("rollback")
    assert refused.returncode == 1 and "./mendari-site start" in refused.stderr
    assert f"{CURRENT} is recorded, and {OTHER} still serves" in refused.stderr
    no_switch(site)
    assert site.run("start").returncode == 0
    assert "Nothing to do" in site.run("upgrade", "--image", CURRENT).stdout


@pytest.mark.parametrize(
    "fault", ["older-retries", "unknown-image", "recorded-marks", "previous-marks"]
)
def test_no_other_running_engine_is_replaced_by_running_the_upgrade_again(
    tmp_path: Path, fault: str
) -> None:
    """Each case differs from the cut that is finished above in one thing only."""
    older = fault == "older-retries"
    site = Site(
        tmp_path,
        image=OTHER,
        previous=PREVIOUS if older else CURRENT,
        # The registry's mark: the recorded image writes /5 and the one before it /4.
        marks={"recorded-marks": "5.4", "previous-marks": "5.5"}.get(fault, "5.0"),
        writers={**WRITERS, OTHER: "5.5"} if fault.endswith("-marks") else WRITERS,
        versions={OTHER: "0.5.1"},
        serving_image=CURRENT if fault.endswith("-marks") else PREVIOUS,
    )
    refused = site.run("upgrade", "--image", OTHER)
    assert refused.returncode == 1 and "does not match the recorded image" in refused.stderr
    for command in (("upgrade", "--image", OTHER, "--check"), ("rollback",)):
        refused = site.run(*command)
        assert refused.returncode == 1 and "could not be matched" in refused.stderr
        assert "./mendari-site start" not in refused.stderr
    no_switch(site)


@pytest.mark.parametrize("fault", ["wrong-image", "unready"])
def test_after_possible_admission_a_bad_start_can_only_point_forward(
    tmp_path: Path, fault: str
) -> None:
    options = {"started_image": PREVIOUS} if fault == "wrong-image" else {"readiness": "unready"}
    site = engine_only(tmp_path, **options)
    failed = site.run(*FORWARD)
    assert failed.returncode == 1 and "admission" in failed.stderr.lower()
    assert "repair forward" in failed.stderr
    assert site.settings()["MENDARI_IMAGE"] == CURRENT
    assert len([line for line in site.lines() if re.search(STARTS, line)]) == 1
    assert not [line for line in site.lines() if "jobs restore-into" in line or "--back" in line]


def test_an_image_write_reply_must_not_hide_a_change_to_the_store_pair(tmp_path: Path) -> None:
    site = engine_only(tmp_path, marks_at_switch="5.4")
    failed = site.run(*FORWARD)
    assert failed.returncode == 1 and "upgrade --resume" in failed.stderr
    assert site.settings()["MENDARI_IMAGE"] == CURRENT and site.running() == ["postgres"]
    assert site.run("start").returncode == 1
    assert site.run(*RESUME).returncode == 1


def test_a_verified_signature_during_the_drain_can_be_preserved_for_forward_repair(
    tmp_path: Path,
) -> None:
    site = site_at(tmp_path)
    assert site.run(*FORWARD).returncode == 0
    original = site.note()
    site_state(site, calls=[], history_stopped="signed")
    cut = site.run("rollback", "--restore", original["backup"], "--yes")
    assert cut.returncode == 1 and site.run("start").returncode == 1
    pending = site.backups / ".restore-pending"
    evidence = pending.read_bytes()
    # An uncertain history or changed installation cannot authorize clearing the intent.
    site_state(site, calls=[], history_stopped="unknown")
    assert site.run("restore", "--resume").returncode == 1
    assert pending.read_bytes() == evidence
    site_state(site, history_stopped="signed", database_id="123-43")
    assert site.run("restore", "--resume").returncode == 1
    assert pending.read_bytes() == evidence
    site_state(site, database_id="123-42")
    refused = site.run("restore", "--resume")
    assert refused.returncode == 1 and "repair forward" in refused.stderr
    assert not pending.exists() and site.note() == original
    assert site.running() == ["postgres"] and site.settings()["MENDARI_IMAGE"] == CURRENT
    assert any(path.read_bytes() == evidence for path in site.backups.glob(".restore-declined-*"))
    no_switch(site)


def test_a_recorded_dump_cannot_hide_other_database_clients_on_resume(tmp_path: Path) -> None:
    site = engine_only(tmp_path, rules=[{"when": SWITCH, "status": 1}])
    assert site.run(*FORWARD).returncode == 1
    original = site.note()
    for rule in ({"status": 1}, {"out": ""}, {"out": "123-43\n"}):
        site_state(site, calls=[], rules=[{"when": "jobs check-stopped", **rule}])
        for args in ((*RESUME, "--check"), RESUME):
            assert site.run(*args).returncode == 1
            assert site.note() == original and site.running() == ["postgres"]
            no_switch(site)


def test_rechecking_the_stopped_database_is_read_only_and_needs_a_positive_result(
    tmp_path: Path,
) -> None:
    from tests.test_deploy import Jobs

    jobs = Jobs(tmp_path)
    for result in ("", "123-43\n", "123-42\n123-42\n", "123-42\n"):
        (jobs.answers / "psql.rows").write_text(result)
        checked = jobs.run("check-stopped", "123-42")
        assert (checked.returncode == 0) == (result == "123-42\n")
        assert checked.stdout == (result if checked.returncode == 0 else "")
        assert not jobs.dumps()
        (query,) = jobs.asked()
        assert (
            "BEGIN READ ONLY" in query
            and "pg_stat_activity" in query
            and "pg_prepared_xacts" in query
        )


# A raise of the engine's mark (notes/plans/e6-engine-6.md, section 6), with stand-in images of
# the release that writes /5, 0.5.2, and the next, whose engine writes /6. Engine-only (5.0 to
# 6.0) and beside a registry (5.4 to 6.4). Both releases share a retry protocol: no retry cut.
FIVE = "registry.example/mendari:v0.5.2@sha256:" + "5" * 64
SIX = "registry.example/mendari:v0.6.0@sha256:" + "6" * 64
RAISE = ("upgrade", "--image", SIX)
MIGRATE = r"-T migrate$"
TRAIL = "audit verify --db"
FORKS = r"jobs forks$"
IDLE = "jobs check-stopped 123-42"
RENEW = "upgrade.py renew"
# What `mendari audit verify` prints, and exits 1 on, for a trail that does not verify.
BROKEN = '{\n  "ok": false,\n  "events": 7\n}\n'
SHAPES = pytest.mark.parametrize(("before", "after"), [("5.0", "6.0"), ("5.4", "6.4")])


def raising(tmp_path: Path, before: str, **state: Any) -> Site:
    return Site(
        tmp_path,
        image=FIVE,
        marks=before,
        writers={FIVE: "5.4", SIX: "6.4"},
        versions={FIVE: "0.5.2", SIX: "0.6.0"},
        **state,
    )


def record_of(content: bytes) -> dict[str, str]:
    return dict(line.split("=", 1) for line in content.decode().splitlines())


def after_index(lines: list[str], start: str, pattern: str) -> int:
    """Where the first call matching `pattern` after the first matching `start` is."""
    begin = first(lines, start)
    return begin + 1 + first(lines[begin + 1 :], pattern)


def starts(site: Site) -> list[str]:
    return [line for line in site.lines() if re.search(STARTS, line)]


@SHAPES
def test_a_raise_checks_the_stopped_trail_and_the_clients_after_the_dump_and_the_switch(
    tmp_path: Path, before: str, after: str
) -> None:
    site = raising(tmp_path, before)
    ran = site.run(*RAISE)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    lines = site.lines()
    order = [
        first(lines, STOP),
        after_index(lines, STOP, TRAIL),
        after_index(lines, STOP, FORKS),
        first(lines, DUMP),
        first(lines, "upgrade.py prepare"),
        after_index(lines, DUMP, IDLE),
        first(lines, MIGRATE),
        first(lines, SWITCH),
        after_index(lines, SWITCH, IDLE),
        first(lines, "upgrade.py finish"),
        first(lines, STARTS),
    ]
    assert order == sorted(order) and len(set(order)) == len(order)
    assert len([line for line in lines if line.startswith("stop ")]) == 1
    note = site.note()
    assert (note["before"], note["after"]) == (before, after)
    assert (note["from_version"], note["to_version"]) == ("0.5.2", "0.6.0")
    assert f"{FIVE} cannot open it" in ran.stdout
    assert site.settings()["MENDARI_IMAGE"] == SIX and site.running() == sorted(LONG_RUNNING)


@SHAPES
@pytest.mark.parametrize("since", ["writer", "client", "exited"])
def test_a_resume_that_finds_the_old_marks_never_reuses_its_backup(
    tmp_path: Path, before: str, after: str, since: str
) -> None:
    """Section 6's order: the upgrade takes backup B, its migration fails and the store is still
    /5. 0.5.2 is started with `docker compose up`, which reads no pending record, and records
    decisions B lacks. Still running (or any other client), it is refused before anything is
    stopped. Once it has exited no idle check can see it, so the resume takes a new stopped
    backup and renews the record, which keeps its prior note. B stays where it was."""
    site = raising(tmp_path, before, rules=[{"when": "-T migrate", "status": 1}])
    (site.backups / ".upgrade").write_text("an earlier upgrade's note\n")
    assert site.run(*RAISE).returncode == 1
    pending = site.backups / ".upgrade-pending"
    stale_record = pending.read_bytes()
    stale = record_of(stale_record)["backup"]
    stale_bytes = (site.backups / stale).read_bytes()
    assert record_of(stale_record)["prior"] != "-"
    site_state(site, rules=[], calls=[], running=sorted(LONG_RUNNING))  # docker compose up
    if since != "exited":
        if since == "client":
            site_state(site, running=["postgres"], rules=[{"when": IDLE, "status": 1}])
        for args in ((*RESUME, "--check"), RESUME):
            refused = site.run(*args)
            assert refused.returncode == 1, refused.stdout
            assert "new backup" in refused.stderr and "upgrade --resume" in refused.stderr
            assert pending.read_bytes() == stale_record
            assert site.running() == (["postgres"] if since == "client" else sorted(LONG_RUNNING))
            no_switch(site)
            assert not [line for line in site.lines() if DUMP in line or RENEW in line]
    # It stopped, or exited after writing what no check can see now.
    site_state(site, rules=[], calls=[], running=["postgres"])
    resumed = site.run(*RESUME)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    lines = site.lines()
    assert not [line for line in lines if line.startswith("stop ")]
    order = [
        first(lines, IDLE),
        first(lines, DUMP),
        first(lines, RENEW),
        after_index(lines, DUMP, IDLE),
        first(lines, MIGRATE),
        first(lines, SWITCH),
        first(lines, STARTS),
    ]
    assert order == sorted(order)
    assert json.loads(site.state.read_text())["running_at_backup"] == ["postgres"]
    renewed = site.note()
    assert renewed["backup"] != stale and (site.backups / stale).read_bytes() == stale_bytes
    assert (
        renewed["sha256"]
        == hashlib.sha256((site.backups / renewed["backup"]).read_bytes()).hexdigest()
    )
    unchanged = {k: v for k, v in record_of(stale_record).items() if k not in ("backup", "sha256")}
    assert {k: v for k, v in renewed.items() if k not in ("backup", "sha256")} == unchanged
    assert (
        json.loads(site.state.read_text())["note_at_migration"]
        == (site.backups / ".upgrade").read_text()
    )
    assert site.settings()["MENDARI_IMAGE"] == SIX and not pending.exists()
    assert "made with writers stopped" not in resumed.stdout


@SHAPES
@pytest.mark.parametrize("committed", [False, True])
def test_a_stop_not_confirmed_leaves_nothing_pending_and_the_upgrade_runs_again(
    tmp_path: Path, before: str, after: str, committed: bool
) -> None:
    site = raising(tmp_path, before, rules=[{"when": STOP, "status": 1, "committed": committed}])
    cut = site.run(*RAISE)
    assert cut.returncode == 1
    assert "Check each writer, then run the upgrade again" in cut.stderr
    assert "--resume" not in cut.stderr
    assert not (site.backups / ".upgrade-pending").exists()
    assert not [line for line in site.lines() if DUMP in line or re.search(MIGRATE, line)]
    site_state(site, rules=[], calls=[])
    again = site.run(*RAISE)
    assert again.returncode == 0, again.stdout + again.stderr
    assert site.note()["after"] == after


@SHAPES
@pytest.mark.parametrize(
    "rule",
    [
        {"when": TRAIL, "after": STOP, "status": 1, "out": BROKEN},
        {"when": "jobs forks", "after": STOP, "status": 1},
    ],
    ids=["trail", "fork"],
)
def test_a_trail_that_does_not_verify_once_stopped_stays_stopped_with_nothing_pending(
    tmp_path: Path, before: str, after: str, rule: dict[str, Any]
) -> None:
    site = raising(tmp_path, before, rules=[rule])
    cut = site.run(*RAISE)
    assert cut.returncode == 1
    assert "docs/operations/incident-runbook.md" in cut.stderr
    if "out" in rule:  # the verifier's report, which says where the trail breaks
        assert rule["out"] in cut.stderr
    assert "./mendari-site start" in cut.stderr and "--resume" not in cut.stderr
    assert site.running() == ["postgres"] and not starts(site)
    assert not (site.backups / ".upgrade-pending").exists()
    assert not [line for line in site.lines() if DUMP in line or re.search(MIGRATE, line)]
    assert site.settings()["MENDARI_IMAGE"] == FIVE


@SHAPES
@pytest.mark.parametrize("fault", ["check", "backup"])
def test_a_failed_check_or_backup_starts_the_old_version_once_its_marks_are_confirmed(
    tmp_path: Path, before: str, after: str, fault: str
) -> None:
    rule: dict[str, Any] = {"when": DUMP, "status": 1}
    if fault == "check":
        rule = {"when": TRAIL, "after": STOP, "status": 1, "err": "error: cannot read\n"}
    site = raising(tmp_path, before, rules=[rule])
    cut = site.run(*RAISE)
    assert cut.returncode == 1
    assert f"{FIVE} serves again" in cut.stderr
    lines = site.lines()
    confirmed = [
        i
        for i, call in enumerate(site.called())
        if "upgrade.py probe" in call["line"] and call["image"] == FIVE
    ]
    assert first(lines, STOP) < confirmed[-1] < first(lines, STARTS)
    assert len(starts(site)) == 1 and site.running() == sorted(LONG_RUNNING)
    assert not (site.backups / ".upgrade-pending").exists()
    assert not [line for line in lines if re.search(MIGRATE, line)]
    assert site.settings()["MENDARI_IMAGE"] == FIVE


@SHAPES
@pytest.mark.parametrize("fault", ["trail", "check", "backup"])
def test_a_resume_whose_trail_check_or_backup_fails_stays_stopped_and_pending(
    tmp_path: Path, before: str, after: str, fault: str
) -> None:
    """Only the first run starts the old version again. The guide's table says which is which."""
    site = raising(tmp_path, before, rules=[{"when": "-T migrate", "status": 1}])
    assert site.run(*RAISE).returncode == 1
    noted = site.note()
    # The trail is checked once before anything is done, and again for the renewed backup.
    rule: dict[str, Any] = {"when": DUMP, "status": 1}
    if fault == "trail":
        rule = {"when": TRAIL, "after": TRAIL, "status": 1, "out": BROKEN}
    elif fault == "check":
        rule = {"when": TRAIL, "after": TRAIL, "status": 1, "err": "error: cannot read\n"}
    site_state(site, rules=[rule], calls=[])
    cut = site.run(*RESUME)
    assert cut.returncode == 1, cut.stdout
    assert "Nothing was migrated" in cut.stderr and "upgrade --resume" in cut.stderr
    assert "serves again" not in cut.stderr
    assert ("incident-runbook.md" in cut.stderr) is (fault != "backup")
    assert site.running() == ["postgres"] and not starts(site)
    assert (site.backups / ".upgrade-pending").exists() and site.note() == noted
    assert not [line for line in site.lines() if re.search(MIGRATE, line)]


def test_the_guide_says_what_each_stop_leaves_on_the_first_run_and_on_a_resume() -> None:
    guide = (SITE.parents[1] / "docs/guides/install-at-your-site.md").read_text()
    table = guide.partition("#### What each stop leaves")[2].partition("\n### ")[0]
    rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in table.splitlines()
        if line.startswith("| ")
    ]
    head, *body = rows
    assert head == ["Where it stopped", "The database", "On the first run", "On a resume"]
    said = {row[0]: row[1:] for row in body}
    (failed,) = (row for where, row in said.items() if "check or the backup failed" in where)
    assert "started again" in failed[1]
    assert "stays stopped" in failed[2] and "upgrade --resume" in failed[2]
    (moved,) = (
        row for where, row in said.items() if "client" in where and "after the migration" in where
    )
    assert "`/6`" in moved[0]
    assert all("keeps the backup" in way and "upgrade --resume" in way for way in moved[1:])


@SHAPES
@pytest.mark.parametrize("answer", ["other", "none"])
def test_a_failed_check_whose_marks_cannot_be_confirmed_starts_nothing(
    tmp_path: Path, before: str, after: str, answer: str
) -> None:
    probe: dict[str, Any] = {"when": "upgrade.py probe", "image": FIVE, "after": STOP}
    if answer == "other":
        probe["out"] = f"site/3 123-43 {before.replace('.', ' ')} 5 4 keep -.- - unsigned 0.5.2 -\n"
    else:
        probe["status"] = 1
    failed = {"when": TRAIL, "after": STOP, "status": 1, "err": "error: cannot read\n"}
    site = raising(tmp_path, before, rules=[failed, probe])
    cut = site.run(*RAISE)
    assert cut.returncode == 1
    assert "Nothing was started" in cut.stderr or "Nothing was switched" in cut.stderr
    if answer == "other":
        assert "could not be confirmed" in cut.stderr
    assert not starts(site) and site.running() == ["postgres"]
    assert not (site.backups / ".upgrade-pending").exists()
    assert site.settings()["MENDARI_IMAGE"] == FIVE


@SHAPES
def test_a_backup_whose_intent_was_not_confirmed_is_inspected_then_taken_again(
    tmp_path: Path, before: str, after: str
) -> None:
    site = raising(tmp_path, before, rules=[{"when": "upgrade.py prepare", "status": 1}])
    cut = site.run(*RAISE)
    assert cut.returncode == 1 and "If pending, run ./mendari-site upgrade --resume" in cut.stderr
    assert site.running() == ["postgres"] and not starts(site)
    assert not [line for line in site.lines() if re.search(MIGRATE, line)]
    assert not (site.backups / ".upgrade-pending").exists()
    site_state(site, rules=[], calls=[])
    assert site.run(*RESUME).returncode == 1
    again = site.run(*RAISE)
    assert again.returncode == 0, again.stdout + again.stderr
    assert len(site.made()) == 2 and site.note()["backup"] == site.made()[-1]


@SHAPES
def test_a_client_that_connects_after_the_dump_is_stopped_then_resumed_on_a_new_backup(
    tmp_path: Path, before: str, after: str
) -> None:
    site = raising(tmp_path, before, rules=[{"when": IDLE, "after": DUMP, "status": 1}])
    cut = site.run(*RAISE)
    assert cut.returncode == 1
    assert "new backup" in cut.stderr and "upgrade --resume" in cut.stderr
    assert (site.backups / ".upgrade-pending").exists() and site.running() == ["postgres"]
    assert not [line for line in site.lines() if re.search(MIGRATE, line)]
    stale = site.note()["backup"]
    site_state(site, rules=[], calls=[])
    resumed = site.run(*RESUME)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert site.note()["backup"] != stale and stale in site.made() and len(site.made()) == 2
    assert site.note()["after"] == after


@SHAPES
@pytest.mark.parametrize("committed", ["old", "new"])
def test_a_migration_without_a_confirmed_reply_resumes_on_the_marks_it_left(
    tmp_path: Path, before: str, after: str, committed: str
) -> None:
    """At /6, 0.5.2 can write no chained event after the commit: the backup stays. At /5 the
    resume takes a new one."""
    marks = after if committed == "new" else before
    site = raising(tmp_path, before, rules=[{"when": "-T migrate", "status": 1, "marks": marks}])
    assert site.run(*RAISE).returncode == 1
    noted = site.note()
    site_state(site, rules=[], calls=[])
    resumed = site.run(*RESUME)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    lines = site.lines()
    assert len([line for line in lines if re.search(MIGRATE, line)]) == int(committed == "old")
    if committed == "new":
        assert site.note() == noted and not [line for line in lines if DUMP in line]
        assert f"Keeping backups/{noted['backup']}, made with writers stopped." in resumed.stdout
    else:
        assert site.note()["backup"] != noted["backup"] and len(site.made()) == 2
    assert site.settings()["MENDARI_IMAGE"] == SIX


@SHAPES
@pytest.mark.parametrize("committed", ["old", "new"])
@pytest.mark.parametrize("since", ["writer", "client", "client-later"])
def test_a_resume_refused_for_a_writer_or_a_client_says_what_its_marks_mean(
    tmp_path: Path, before: str, after: str, committed: str, since: str
) -> None:
    """A lost reply leaves the old marks or the new. A writer or another client then refuses the
    resume, before anything is stopped or, once all is stopped, before the migration. At the old
    marks nothing was migrated and the resume takes a new backup; at the new, a store was
    migrated and its backup stays the upgrade's."""
    marks = after if committed == "new" else before
    site = raising(tmp_path, before, rules=[{"when": "-T migrate", "status": 1, "marks": marks}])
    assert site.run(*RAISE).returncode == 1
    noted = site.note()
    if since == "writer":
        site_state(site, rules=[], calls=[], running=sorted(LONG_RUNNING))
    else:
        rule: dict[str, Any] = {"when": IDLE, "status": 1}
        if since == "client-later":
            rule["after"] = IDLE  # the first check passes, the one before the migration fails
        site_state(site, rules=[rule], calls=[], running=["postgres"])
    for args in ((*RESUME, "--check"), RESUME) if since != "client-later" else (RESUME,):
        refused = site.run(*args)
        assert refused.returncode == 1, refused.stdout
        assert "upgrade --resume" in refused.stderr
        if committed == "new":
            assert "Nothing was migrated" not in refused.stderr
            assert "new backup" not in refused.stderr
            assert "already migrated" in refused.stderr
            assert f"backups/{noted['backup']}" in refused.stderr
        else:
            assert "Nothing was migrated" in refused.stderr and "new backup" in refused.stderr
        assert not [line for line in site.lines() if re.search(MIGRATE, line)]
        no_switch(site)
    assert site.note() == noted or committed == "old"


@SHAPES
@pytest.mark.parametrize(
    "rule",
    [
        {"when": SWITCH, "status": 1},
        {"when": IDLE, "after": SWITCH, "status": 1},
        {"when": "upgrade.py finish", "status": 1},
    ],
    ids=["switch", "client-after-switch", "finish"],
)
def test_a_cut_after_the_migration_resumes_on_the_same_backup(
    tmp_path: Path, before: str, after: str, rule: dict[str, Any]
) -> None:
    site = raising(tmp_path, before, rules=[rule])
    cut = site.run(*RAISE)
    assert cut.returncode == 1 and "upgrade --resume" in cut.stderr
    assert site.running() == ["postgres"] and not starts(site)
    assert (site.backups / ".upgrade-pending").exists()
    assert site.run("start").returncode == 1
    noted = site.note()
    site_state(site, rules=[], calls=[])
    resumed = site.run(*RESUME)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    lines = site.lines()
    assert not [line for line in lines if DUMP in line or re.search(MIGRATE, line)]
    assert site.note() == noted and (noted["before"], noted["after"]) == (before, after)
    assert site.settings()["MENDARI_IMAGE"] == SIX and site.running() == sorted(LONG_RUNNING)


@SHAPES
def test_a_new_version_that_does_not_start_is_repaired_then_started(
    tmp_path: Path, before: str, after: str
) -> None:
    site = raising(tmp_path, before, rules=[{"when": "up -d --remove-orphans", "status": 1}])
    cut = site.run(*RAISE)
    assert cut.returncode == 1 and "'./mendari-site start' starts it" in cut.stderr
    assert site.settings()["MENDARI_IMAGE"] == SIX
    assert not (site.backups / ".upgrade-pending").exists()
    site_state(site, rules=[], calls=[])
    assert site.run("start").returncode == 0
    assert site.running() == sorted(LONG_RUNNING)


@SHAPES
def test_a_renewal_cut_before_its_record_is_replaced_is_renewed_again(
    tmp_path: Path, before: str, after: str
) -> None:
    site = raising(tmp_path, before, rules=[{"when": "-T migrate", "status": 1}])
    assert site.run(*RAISE).returncode == 1
    pending = site.backups / ".upgrade-pending"
    stale_record = pending.read_bytes()
    site_state(site, rules=[], calls=[], cut_renewal=True)
    cut = site.run(*RESUME)
    assert cut.returncode == 1 and pending.read_bytes() == stale_record
    assert not [line for line in site.lines() if re.search(MIGRATE, line)]
    site_state(site, calls=[], cut_renewal=False)
    checked = site.run(*RESUME, "--check")
    assert checked.returncode == 0, checked.stderr
    assert pending.read_bytes() == stale_record
    resumed = site.run(*RESUME)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert len(site.made()) == 3 and site.note()["backup"] == site.made()[-1]
    assert record_of(stale_record)["backup"] in site.made()


def renewing(site: Site) -> list[str]:
    """The arguments of the upgrade's own record, as a renewal by a later backup gives them."""
    line = next(line for line in site.lines() if "upgrade.py prepare" in line)
    return line.split("/site/upgrade.py ", 1)[1].split()


@pytest.mark.parametrize("fault", ["", "old-dump", "note", "marks", "same", "empty", "source"])
def test_a_renewal_verifies_the_pending_record_against_its_old_backup(
    tmp_path: Path, fault: str
) -> None:
    site = raising(tmp_path, "5.4", rules=[{"when": "-T migrate", "status": 1}])
    assert site.run(*RAISE).returncode == 1
    args = renewing(site)
    args[0] = "renew"
    stale = site.note()["backup"]
    fresh = "mendari-20261128T000009Z.dump"
    (site.backups / fresh).write_text("a later stopped dump")
    args[8] = fresh
    if fault == "old-dump":
        (site.backups / stale).write_text("changed")
    elif fault == "note":
        (site.backups / ".upgrade").write_text("another record")
    elif fault == "marks":
        args[11] = "6.4"
    elif fault == "same":
        args[8] = stale
    elif fault == "empty":
        (site.backups / fresh).write_text("")
    elif fault == "source":
        args[1] = SIX
    pending, note = site.backups / ".upgrade-pending", site.backups / ".upgrade"
    held = pending.read_bytes(), note.read_bytes()
    ran = subprocess.run(
        [sys.executable, "-B", str(site.site / "upgrade.py"), *args],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(Path(__file__).parents[1] / "src")},
        check=False,
    )
    if not fault:
        assert ran.returncode == 0 and ran.stdout == "site-record/1 renew\n", ran.stderr
        renewed = record_of(pending.read_bytes())
        assert note.read_bytes() == pending.read_bytes() and renewed["backup"] == fresh
        assert renewed["prior"] == record_of(held[0])["prior"]
        return
    assert ran.returncode != 0 and "site upgrade:" in ran.stderr
    assert (pending.read_bytes(), note.read_bytes()) == held
