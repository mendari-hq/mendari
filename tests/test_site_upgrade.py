# SPDX-License-Identifier: Apache-2.0
"""The default site trials have no Docker, network or real settings. The older-releases
job also runs the probe against an isolated schema with the published predecessor."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import runpy
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from mendari import install
from tests.test_deploy import KEPT, LONG_RUNNING, SITE, STARTS, Jobs, Site, posix, site_state

pytestmark = posix

# These are synthetic image identities. The marks are the released v0.5.0 and this tree's.
PREVIOUS = "registry.example/mendari:v0.5.0@sha256:" + "a" * 64
CURRENT = "registry.example/mendari:v0.5.1@sha256:" + "b" * 64
OTHER = "registry.example/mendari:another@sha256:" + "c" * 64
WRITERS = {PREVIOUS: "5.3", CURRENT: "5.4", OTHER: "5.4"}


def site_at(folder: Path, **options: Any) -> Site:
    return Site(
        folder,
        image=PREVIOUS,
        marks="5.3",
        writers=WRITERS,
        migrate_says="mendari-registry: migrated from /3 to /4\n",
        **options,
    )


def no_switch(site: Site) -> None:
    assert not [
        line
        for line in site.lines()
        if line.startswith(("stop ", "up "))
        or "mendari.install image" in line
        or "mendari.install added" in line
        or line.endswith(" -T migrate")
        or "jobs restore-into" in line
    ]


def test_registry_alone_requires_a_restore_even_when_the_engine_opens(tmp_path: Path) -> None:
    site = Site(tmp_path, image=CURRENT, previous=PREVIOUS, marks="5.4", writers=WRITERS)
    before = (site.site / ".env").read_bytes()
    ran = site.run("rollback")
    assert ran.returncode == 1, ran.stdout
    assert "registry" in ran.stderr and ".upgrade" in ran.stderr
    assert (site.site / ".env").read_bytes() == before
    no_switch(site)


@pytest.mark.parametrize("operation", ["upgrade", "rollback"])
@pytest.mark.parametrize("reason", ["unreachable", "malformed", "missing", "duplicate", "ps"])
def test_a_probe_failure_is_never_permission_to_switch(
    tmp_path: Path, operation: str, reason: str
) -> None:
    rule: dict[str, Any] = {
        "when": "upgrade.py probe",
        "image": CURRENT if operation == "upgrade" else PREVIOUS,
    }
    if reason == "unreachable":
        rule.update(status=1, err="probe failed\n")
    elif reason == "malformed":
        rule.update(out="mendari-engine: /5, up to date\n")
    elif reason == "duplicate":
        rule.update(out="site/3 123-42 5 0 5 3 keep -.- - unsigned 0.5.0 -\n" * 2)
    elif reason == "ps":
        rule = {"when": "ps -a -q postgres", "status": 1}
    if operation == "upgrade":
        site = site_at(tmp_path, rules=[rule])
        args: tuple[str, ...] = ("upgrade", "--image", CURRENT)
    else:
        site = Site(
            tmp_path, image=CURRENT, previous=PREVIOUS, marks="5.0", writers=WRITERS, rules=[rule]
        )
        args = ("rollback",)
    before = (site.site / ".env").read_bytes()
    ran = site.run(*args)
    assert ran.returncode == 1, ran.stdout
    assert (site.site / ".env").read_bytes() == before
    no_switch(site)


# Each raise of a mark, by stand-in images: the marks before and after, then each image's writer
# marks and release. The registry's (0.5.0 to 0.5.1), and the engine's (0.5.2 to 0.6.0) alone
# and beside a registry.
NEXT_RELEASES = {PREVIOUS: "0.5.2", CURRENT: "0.6.0"}
RAISES = {
    "5.3-5.4": ("5.3", "5.4", WRITERS, {}),
    "5.0-6.0": ("5.0", "6.0", {**WRITERS, PREVIOUS: "5.4", CURRENT: "6.4"}, NEXT_RELEASES),
    "5.4-6.4": ("5.4", "6.4", {**WRITERS, PREVIOUS: "5.4", CURRENT: "6.4"}, NEXT_RELEASES),
}


def interrupted(folder: Path, *, committed: bool = True, raised: str = "5.3-5.4") -> Site:
    """The migration's reply lost, with the store at the marks after it or still before."""
    before, after, writers, versions = RAISES[raised]
    site = Site(
        folder,
        image=PREVIOUS,
        migrate_says="mendari-registry: migrated from /3 to /4\n",
        marks=before,
        writers=writers,
        versions=versions,
        rules=[
            {
                "when": "-T migrate",
                "status": 1,
                "marks": after if committed else before,
                "err": "reply lost\n",
            }
        ],
    )
    # This is newer by name than anything the jobs will make. It must never become the note.
    (site.backups / "mendari-20990101T000000Z.dump").write_text("unrelated")
    lost = site.run("upgrade", "--image", CURRENT)
    assert lost.returncode == 1, lost.stdout
    assert site.running() == ["postgres"] and site.settings()["MENDARI_IMAGE"] == PREVIOUS
    assert "--resume" in lost.stderr
    assert not [line for line in site.lines() if re.search(STARTS, line)]
    note = site.note()
    assert note["from"] == PREVIOUS and note["to"] == CURRENT
    assert (note["before"], note["after"]) == (before, after)
    assert note["backup"] == "mendari-20261128T000001Z.dump"
    assert (
        note["sha256"] == hashlib.sha256((site.backups / note["backup"]).read_bytes()).hexdigest()
    )
    assert stat.S_IMODE((site.backups / ".upgrade").stat().st_mode) == 0o600
    assert (
        json.loads(site.state.read_text())["note_at_migration"]
        == (site.backups / ".upgrade").read_text()
    )
    site_state(site, rules=[], calls=[])
    return site


@pytest.mark.parametrize("raised", RAISES)
@pytest.mark.parametrize("committed", [True, False])
def test_lost_reply_reconciles_the_actual_marks_and_preserves_the_first_backup(
    tmp_path: Path, committed: bool, raised: str
) -> None:
    """Committed, the first backup stays the upgrade's: on a store that moved, the version before
    can chain nothing. Not committed, anything may have written since, so the resume takes a new
    stopped backup in its place and renews the record (notes/plans/e6-engine-6.md, section 6).
    The first backup is kept either way."""
    site = interrupted(tmp_path, committed=committed, raised=raised)
    note = site.note()
    first_backup = (site.backups / note["backup"]).read_bytes()
    for args in (("start",), ("rollback",), ("install", "--no-start")):
        assert site.run(*args).returncode == 1
    no_switch(site)
    recovered = site.run("upgrade", "--resume")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert site.settings()["MENDARI_IMAGE"] == CURRENT and site.running() == sorted(LONG_RUNNING)
    assert len([line for line in site.lines() if line.endswith("-T migrate")]) == int(not committed)
    dumps = [line for line in site.lines() if "jobs upgrade-backup" in line]
    assert (site.backups / note["backup"]).read_bytes() == first_backup
    if committed:
        assert site.note() == note and not dumps
    else:
        renewed = site.note()
        assert len(dumps) == 1 and renewed["backup"] not in (note["backup"], KEPT)
        assert renewed["sha256"] == (
            hashlib.sha256((site.backups / renewed["backup"]).read_bytes()).hexdigest()
        )
        assert {**renewed, "backup": "", "sha256": ""} == {**note, "backup": "", "sha256": ""}
    noted = site.note()["backup"]
    assert "rollback --restore backups/" + noted in site.run("rollback").stderr


@pytest.mark.parametrize(
    "fault", ["no-note", "other-image", "changed-image", "backup", "target", "same-image"]
)
def test_ambiguous_migration_will_not_resume_with_unrelated_evidence(
    tmp_path: Path, fault: str
) -> None:
    site = interrupted(tmp_path)
    args: tuple[str, ...] = ("upgrade", "--resume")
    if fault == "no-note":
        (site.backups / ".upgrade").unlink()
    elif fault == "other-image":
        args = ("upgrade", "--image", OTHER)
    elif fault == "same-image":
        record = site.backups / ".upgrade"
        record.write_text(record.read_text().replace(CURRENT, PREVIOUS))
    elif fault == "changed-image":
        site_state(site, ids={CURRENT: "sha256:" + "9" * 64})
    elif fault == "backup":
        (site.backups / site.note()["backup"]).write_text("other database")
    else:
        site_state(site, database_id="123-43")
    before = (site.site / ".env").read_bytes()
    ran = site.run(*args)
    assert ran.returncode == 1
    assert (site.site / ".env").read_bytes() == before
    no_switch(site)


@pytest.mark.parametrize("fault", ["missing", "name", "bytes", "image", "previous", "symlink"])
def test_rollback_restore_requires_both_images_and_the_quiescent_dump(
    tmp_path: Path, fault: str
) -> None:
    site = site_at(tmp_path)
    up = site.run("upgrade", "--image", CURRENT)
    assert up.returncode == 0, up.stdout + up.stderr
    backup = site.note()["backup"]
    if fault == "missing":
        (site.backups / ".upgrade").unlink()
    elif fault == "name":
        backup = KEPT
        (site.backups / backup).write_text("another backup")
    elif fault == "bytes":
        (site.backups / backup).write_text("different bytes")
    elif fault == "image":
        site.write_settings(OTHER, PREVIOUS)
    elif fault == "previous":
        site_state(site, ids={PREVIOUS: "sha256:" + "e" * 64})
    else:
        (site.backups / backup).rename(site.backups / KEPT)
        (site.backups / backup).symlink_to(KEPT)
    before = (site.site / ".env").read_bytes()
    site_state(site, calls=[])
    refused = site.run("rollback", "--restore", f"backups/{backup}", "--yes")
    assert refused.returncode == 1, refused.stdout
    assert (site.site / ".env").read_bytes() == before
    no_switch(site)


def test_a_misleading_success_line_cannot_substitute_for_the_committed_marks(
    tmp_path: Path,
) -> None:
    site = site_at(
        tmp_path,
        rules=[{"when": "-T migrate", "out": "mendari-registry: migrated from /3 to /4\n"}],
    )
    ran = site.run("upgrade", "--image", CURRENT)
    assert ran.returncode == 1, ran.stdout
    assert site.running() == ["postgres"] and site.settings()["MENDARI_IMAGE"] == PREVIOUS
    assert "--resume" in ran.stderr


def test_same_release_return_preserves_work_and_skips_a_missing_registry(tmp_path: Path) -> None:
    site = Site(tmp_path, image=OTHER, marks="5.0", writers=WRITERS)
    up = site.run("upgrade", "--image", CURRENT)
    assert up.returncode == 0, up.stderr
    back = site.run("rollback")
    assert back.returncode == 0, back.stderr
    assert not [line for line in site.lines() if line.startswith("stop") or "restore-into" in line]
    assert site.settings()["MENDARI_IMAGE"] == OTHER
    assert not (site.backups / ".upgrade").exists()
    assert [c for c in site.called() if c["image"] == OTHER and "upgrade.py probe" in c["line"]]


def test_offline_backup_returns_its_own_name_and_never_replaces_a_dump(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    stale = jobs.backups / "mendari-20990101T000000Z.dump"
    stale.write_text("newer by name")
    (jobs.answers / "psql.rows").write_text("123-42\n")
    wrong = jobs.run("upgrade-backup", "123-43")
    assert wrong.returncode == 1 and jobs.dumps() == [stale.name]
    ran = jobs.run("upgrade-backup", "123-42")
    assert ran.returncode == 0 and len(jobs.asked()) == 1
    assert "BEGIN READ ONLY" in jobs.asked()[0] and "pg_control_system()" in jobs.asked()[0]
    name = ran.stdout.strip()
    assert name != stale.name and (jobs.backups / name).read_text() == "a dump\n"
    (jobs.backups / name).write_text("protected")
    (jobs.tools / "date").write_text(f"#!/bin/sh\necho {name[8:-5]}\n")
    refused = jobs.run("upgrade-backup", "123-42")
    assert refused.returncode != 0 and not refused.stdout
    assert (jobs.backups / name).read_text() == "protected"
    assert jobs.dumps() == [name, stale.name]


@pytest.mark.parametrize("exists", [True, False])
def test_check_is_read_only_even_before_first_start(tmp_path: Path, exists: bool) -> None:
    site = site_at(tmp_path, database=exists, running=sorted(LONG_RUNNING) if exists else [])
    before = (site.site / ".env").read_bytes()
    checked = site.run("upgrade", "--image", CURRENT, "--check")
    assert checked.returncode == 0, checked.stderr
    if exists:
        assert "mendari-registry: /3, would be migrated to /4" in checked.stdout
    else:
        assert "No database yet" in checked.stdout
    assert (site.site / ".env").read_bytes() == before and not list(site.backups.iterdir())
    no_switch(site)
    if not exists:
        started = site.run("upgrade", "--image", CURRENT)
        assert started.returncode == 0, started.stderr
        assert "No database yet" in started.stdout
        assert site.settings()["MENDARI_IMAGE"] == CURRENT
        assert not [line for line in site.lines() if "upgrade.py probe" in line]
        assert not list(site.backups.iterdir())


def test_previous_image_must_open_the_registry_in_the_staged_copy(tmp_path: Path) -> None:
    site = site_at(tmp_path)
    assert site.run("upgrade", "--image", CURRENT).returncode == 0
    site_state(site, calls=[], copy_marks="5.4")
    before = (site.site / ".env").read_bytes()
    ran = site.run("rollback", "--restore", site.note()["backup"], "--yes")
    assert ran.returncode == 1 and site.running() == ["postgres"]
    assert "restore --resume" in ran.stderr
    assert (site.site / ".env").read_bytes() == before
    assert not [line for line in site.lines() if "jobs swap" in line or "install image" in line]
    checked = [c for c in site.called() if "upgrade.py probe mendari_restore_" in c["line"]]
    assert len(checked) == 1 and checked[0]["image"] == PREVIOUS


@pytest.mark.parametrize("stage", ["prepare", "finish"])
def test_a_lost_file_command_reply_never_restarts_an_unverified_image(
    tmp_path: Path, stage: str
) -> None:
    site = site_at(tmp_path, rules=[{"when": f"upgrade.py {stage}", "status": 1}])
    result = site.run("upgrade", "--image", CURRENT)
    assert result.returncode == 1 and site.running() == ["postgres"]
    if stage == "prepare":
        assert not [line for line in site.lines() if line.endswith("-T migrate")]
        assert site.settings()["MENDARI_IMAGE"] == PREVIOUS
    else:
        assert site.settings()["MENDARI_IMAGE"] == CURRENT
        site_state(site, calls=[], rules=[])
        assert site.run("start").returncode == 1
        resumed = site.run("upgrade", "--resume")
        assert resumed.returncode == 0, resumed.stderr
        assert site.settings()["MENDARI_IMAGE_PREVIOUS"] == PREVIOUS
        assert not [line for line in site.lines() if line.endswith("-T migrate")]


def test_resume_refuses_to_race_the_first_migration(tmp_path: Path) -> None:
    site = interrupted(tmp_path, committed=False)
    site_state(site, running=["migrate", "postgres"])
    ran = site.run("upgrade", "--resume")
    assert ran.returncode == 1 and "still running" in ran.stderr
    no_switch(site)


def test_a_missing_database_with_a_previous_image_is_not_a_new_install(tmp_path: Path) -> None:
    site = Site(tmp_path, image=CURRENT, previous=PREVIOUS, database=False, running=[])
    for command in (("rollback",), ("upgrade", "--image", CURRENT)):
        result = site.run(*command)
        assert result.returncode == 1 and "database" in result.stderr
        no_switch(site)


def test_an_empty_prepare_reply_without_a_note_never_reaches_migrate(tmp_path: Path) -> None:
    site = site_at(tmp_path, rules=[{"when": "upgrade.py prepare"}])
    result = site.run("upgrade", "--image", CURRENT)
    assert result.returncode == 1 and site.running() == ["postgres"]
    assert not [line for line in site.lines() if line.endswith("-T migrate")]


def test_incompatible_source_without_its_record_cannot_be_reclassified_as_same_mark(
    tmp_path: Path,
) -> None:
    site = Site(tmp_path, image=PREVIOUS, marks="5.4", writers=WRITERS)
    refused = site.run("upgrade", "--image", CURRENT)
    assert refused.returncode == 1 and "backups/.upgrade" in refused.stderr
    no_switch(site)


def test_a_lost_swap_reply_cannot_start_the_newer_image_on_a_restored_database(
    tmp_path: Path,
) -> None:
    site = site_at(tmp_path)
    assert site.run("upgrade", "--image", CURRENT).returncode == 0
    site_state(site, calls=[], rules=[{"when": "jobs swap", "marks": "5.3", "status": 1}])
    ran = site.run("rollback", "--restore", site.note()["backup"], "--yes")
    assert ran.returncode == 1 and "swap" in ran.stderr
    assert site.running() == ["postgres"] and site.settings()["MENDARI_IMAGE"] == PREVIOUS
    assert not [line for line in site.lines() if line.startswith("up ")]


@pytest.mark.older
def test_the_site_probe_answers_alike_for_the_release_and_this_tree(tmp_path: Path) -> None:
    """The probe itself, run by the latest published release and by this tree on one database the
    release made, in the older-releases job: the same marks, each with its own version, and nothing
    to migrate. On a store at `/5`, which a site not converted yet holds, both find `/5` and
    name the marks they write, until the named step. Neither probe writes."""
    import subprocess
    import sys

    from mendari import __version__
    from mendari.core.audit import ENGINE_SCHEMA
    from mendari.core.migration import migrate_database
    from mendari.hub.registry import REGISTRY_SCHEMA
    from tests.conftest import postgres_target
    from tests.support.older import older_engine, snapshot
    from tests.support.queue_layout import five
    from tests.test_older_releases import installed

    with postgres_target() as target:
        release = installed()
        with older_engine(release, tmp_path / "old") as old:
            assert old.step("open", target=target).ok
            assert old.step("registry_open", target=target).ok
            assert old.step("registry_create", name="synthetic").ok

        def probe(python: Path) -> list[str]:
            ran = subprocess.run(
                [python, "-B", SITE / "upgrade.py", "probe"],
                env={"HOME": str(tmp_path), "DATABASE_URL": target},
                cwd=tmp_path,
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            return ran.stdout.split()

        source = probe(release.python)
        marks = [str(ENGINE_SCHEMA.version), str(REGISTRY_SCHEMA.version)]
        config = ["keep", "-.-", "-", "unsigned"]
        previous = [*marks, *config, release.version, "-"]
        candidate = [*marks, *config, __version__, "-"]
        assert source[:1] == ["site/3"]

        def both(found: list[str]) -> None:
            before = snapshot(target)
            assert probe(release.python) == [*source[:2], *found, *previous]
            assert probe(Path(sys.executable)) == [*source[:2], *found, *candidate]
            assert snapshot(target) == before

        both(marks)
        assert not any(s.migrated for s in migrate_database(target))
        five(target, 1)
        both(["5", str(REGISTRY_SCHEMA.version)])
        assert [s.migrated for s in migrate_database(target)] == [True, False]
        both(marks)


def test_a_log_command_failure_does_not_turn_a_restore_into_one_without_a_log(
    tmp_path: Path,
) -> None:
    site = site_at(tmp_path)
    assert site.run("upgrade", "--image", CURRENT).returncode == 0
    site_state(site, calls=[], rules=[{"when": "log reopen", "status": 1}])
    failed = site.run("rollback", "--restore", site.note()["backup"], "--yes")
    assert failed.returncode == 1 and "a new log could not be opened" in failed.stderr
    assert site.settings()["MENDARI_LOG_ORIGIN"]
    assert site.running() == ["postgres"]


def test_a_verified_migration_needs_no_human_output(tmp_path: Path) -> None:
    site = site_at(tmp_path)
    site_state(site, migrate_says="")
    result = site.run("upgrade", "--image", CURRENT)
    assert result.returncode == 0, result.stderr
    assert site.settings()["MENDARI_IMAGE"] == CURRENT and site.note()["before"] == "5.3"
    assert "copy it off this machine" in result.stdout


def test_missing_verifier_reply_never_authorizes_a_restore(tmp_path: Path) -> None:
    site = site_at(tmp_path)
    assert site.run("upgrade", "--image", CURRENT).returncode == 0
    site_state(site, calls=[], rules=[{"when": "upgrade.py verify"}])
    refused = site.run("rollback", "--restore", site.note()["backup"], "--yes")
    assert refused.returncode == 1
    no_switch(site)


def seed(value: int) -> str:
    return base64.b64encode(bytes([value]) * 32).decode()


SIGNERS = {
    "MENDARI_LOG_ORIGIN": "engine.example/log",
    "MENDARI_LOG_KEY": seed(1),
    "MENDARI_LOG_NEXT_KEY": seed(2),
    "MENDARI_REGISTRY_LOG_ORIGIN": "registry.example/log",
    "MENDARI_REGISTRY_LOG_KEY": seed(3),
    "MENDARI_REGISTRY_LOG_NEXT_KEY": seed(4),
    "MENDARI_REGISTRY_SIGNING_KEY": seed(5),
}


def configured(site: Site, **changes: str) -> None:
    values = {**site.settings(), **changes}
    (site.site / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))


def test_original_preflight_checks_stored_log_identities_with_both_marks_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.audit import ENGINE_SCHEMA, AuditStore
    from mendari.core.db import schema_snapshot
    from mendari.core.log.integrator import Integrator
    from mendari.hub.log import RegistryLog
    from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore

    for key, value in SIGNERS.items():
        monkeypatch.setenv(key, value)
    target = str(tmp_path / "synthetic.db")
    with AuditStore(target) as audit, RegistryStore(target) as registry:
        assert (
            Integrator(audit, bytes([1]) * 32, origin=SIGNERS["MENDARI_LOG_ORIGIN"]).turn().signed
        )
        assert RegistryLog(registry).integrator().turn().signed
    helper = runpy.run_path(str(SITE / "upgrade.py"))
    with schema_snapshot(target) as db:
        check = helper["check_identities"]
        check(db, ENGINE_SCHEMA.version, REGISTRY_SCHEMA.version)
        for name in SIGNERS:
            if "NEXT" in name:
                continue  # configured in advance of a rotation, not yet introduced
            with monkeypatch.context() as patch:
                patch.setenv(name, "other.example/log" if name.endswith("ORIGIN") else seed(9))
                with pytest.raises(helper["Refused"]):
                    check(db, ENGINE_SCHEMA.version, REGISTRY_SCHEMA.version)


def test_resume_reads_the_store_writers_actual_evidence_in_order(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the packaged reader against real records, including a restored session."""
    from mendari import AuditStore
    from mendari.core import clock
    from mendari.hub.registry import RegistryStore

    folder = tmp_path / "site"
    folder.mkdir()
    for name in ("restore.py", "upgrade.py"):
        shutil.copyfile(SITE / name, folder / name)
    monkeypatch.syspath_prepend(str(folder))
    monkeypatch.delitem(sys.modules, "upgrade", raising=False)
    restore = runpy.run_path(str(folder / "restore.py"))
    site = restore["site"]
    monkeypatch.delitem(sys.modules, "upgrade")
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "site.example/original")
    with AuditStore(db_target) as audit, RegistryStore(db_target) as registry:
        registry.create_namespace("synthetic", "community", "Synthetic")
        audit.smart_put("synthetic-user", "user", {"sub": "test"}, int(clock.epoch_s()) + 600)
        audit.record_user(issuer="https://site.example", subject="test", name=None, email=None)
        with audit._db.snapshot() as db:
            marks = restore["marks_of"](db)
            held = restore["engine_origin"](db)
            original = site.commitment("origin", held)
            plan = restore["Plan"](
                stamp="20261212000000123456",
                name="mendari-20261212T000000Z.dump",
                source=CURRENT,
                target=CURRENT,
                source_id="sha256:" + "5" * 64,
                target_id="sha256:" + "5" * 64,
                database="123-42",
                staged="123-43",
                before=marks,
                copy=marks,
                after=marks,
                mode="keep",
                origin="site.example/reopened",
                engine_log="-." + original,
                registry_log="-",
                audit=restore["head"](db, "audit_events"),
                registry=restore["head"](db, "hub_events"),
                old_origin=original,
                registry_origin=restore["registry_identity"](db, marks),
                sha256="6" * 64,
                upgrade="-",
            )

        def observed(log: str) -> tuple[str, str]:
            with audit._db.snapshot() as db:
                step, handle = restore["next_step"](db, plan, marks, log)
                return step, handle

        assert observed(plan.engine_log) == ("reopen", "-")
        audit.reopen_log(plan.origin, by="operator", engines_stopped=True)
        assert observed(plan.engine_log) == ("configure", "-")
        assert observed(plan.final_log) == ("hold", "-")
        reason = restore["REASON"]
        hold = audit.hold_automation(
            org=None, agent_id=None, agent_digest=None, reason=reason, set_by="operator"
        )
        assert observed(plan.final_log) == ("sessions", hold["id"])
        ended = audit.end_sessions("all", ended_by="operator", reason=reason)
        assert ended["ended"] == 1 and ended["kinds"] == restore["KINDS"]
        assert observed(plan.final_log) == ("checkpoint", hold["id"])
        assert audit.record_checkpoint()["ok"]
        assert observed(plan.final_log) == ("ready", hold["id"])
        assert audit.verify()["ok"] and registry.verify()["ok"]
        audit.smart_put("new-user", "user", {"sub": "test"}, int(clock.epoch_s()) + 600)
        with pytest.raises(restore["Refused"], match="sign-out"):
            observed(plan.final_log)


def test_an_unsigned_staged_registry_must_match_the_site_before_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    from mendari import AuditStore
    from mendari.core.db import schema_snapshot
    from mendari.hub.registry import RegistryStore

    target = str(tmp_path / "stage.db")
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "registry.example/staged")
    AuditStore(target).close()
    RegistryStore(target).close()
    helper = runpy.run_path(str(SITE / "upgrade.py"))

    @contextmanager
    def staged(name: str) -> Iterator[Any]:
        assert name == "mendari_restore_1"
        with schema_snapshot(target) as db:
            yield db, "123-44", target, False

    probe = helper["probe"]
    monkeypatch.setitem(probe.__globals__, "snapshot", staged)
    probe("mendari_restore_1")
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "registry.example/live")
    with pytest.raises(helper["Refused"], match="ORIGIN"):
        probe("mendari_restore_1")


@pytest.mark.parametrize("source", ["engine", "registry"])
def test_site_probe_supplies_missing_opening_checks_by_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    from mendari.core import migration
    from mendari.core.audit import _schema
    from mendari.core.db import schema_snapshot
    from mendari.errors import MendariError
    from mendari.hub import publications
    from tests.test_layout_bridge import _make

    target = str(tmp_path / "predecessor.db")
    _make(target, "engine", 4)
    _make(target, "registry", 3)
    initial = migration.migrate_database(target, check=True)
    probe = runpy.run_path(str(SITE / "upgrade.py"))["probe"]

    @contextmanager
    def staged(name: str) -> Iterator[Any]:
        with schema_snapshot(target) as db:
            yield db, "123-44", target, False

    monkeypatch.setitem(probe.__globals__, "snapshot", staged)
    # Same release number, but an earlier implementation of --check
    # examines only the catalogs and configured log identities.
    monkeypatch.setattr(migration, "PREFLIGHT_LOG_SOURCES", False, raising=False)
    monkeypatch.setattr(migration, "migrate_database", lambda *a, **kw: initial)
    probe("mendari_restore_1")

    def refuse(db: Any) -> None:
        raise MendariError("synthetic source cannot enter the log")

    if source == "engine":
        monkeypatch.setattr(_schema, "_refuse_unleafable", refuse)
    else:
        monkeypatch.setattr(publications, "at_opening", refuse)
    with pytest.raises(probe.__globals__["Refused"], match="source cannot enter"):
        probe("mendari_restore_1")


def test_readback_syncs_the_selected_image_and_directory_before_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    for name in ("restore.py", "upgrade.py"):
        shutil.copyfile(SITE / name, tmp_path / name)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "upgrade", raising=False)
    helper = runpy.run_path(str(tmp_path / "restore.py"))
    monkeypatch.delitem(sys.modules, "upgrade")
    site = helper["site"]
    called = []
    plan = SimpleNamespace(check_files=lambda **kw: called.append("checked"), line="plan")
    main = helper["main"]
    monkeypatch.setitem(main.__globals__, "load", lambda: (plan, {}))
    monkeypatch.setattr(site, "sync", called.append)
    main("load")
    assert called == ["checked", tmp_path / ".env", tmp_path, site.BACKUPS]


@pytest.mark.parametrize("setting", SIGNERS)
def test_resume_binds_both_log_names_and_public_keys_after_both_marks_commit(
    tmp_path: Path, setting: str
) -> None:
    site = site_at(tmp_path, rules=[{"when": "-T migrate", "status": 1, "marks": "5.4"}])
    configured(site, **SIGNERS)
    cut = site.run("upgrade", "--image", CURRENT)
    assert cut.returncode == 1 and "--resume" in cut.stderr
    pending = site.backups / ".upgrade-pending"
    original = pending.read_bytes()
    changed = "other.example/log" if setting.endswith("ORIGIN") else seed(10)
    configured(site, **{setting: changed})
    site_state(site, calls=[], rules=[])
    for command in (("upgrade", "--resume", "--check"), ("upgrade", "--resume")):
        refused = site.run(*command)
        assert refused.returncode == 1, refused.stdout
        assert pending.read_bytes() == original and site.running() == ["postgres"]
        assert site.settings()["MENDARI_IMAGE"] == PREVIOUS
        no_switch(site)
        exposed = (
            "".join(site.lines()) + cut.stdout + cut.stderr + refused.stderr + original.decode()
        )
        assert not any(seed(i) in exposed for i in (*range(1, 6), 10))
    configured(site, **SIGNERS, SITE_ENGINE_MEMORY="3g")
    resumed = site.run("upgrade", "--resume")
    assert resumed.returncode == 0, resumed.stderr
    assert not [line for line in site.lines() if line.endswith("-T migrate")]


@pytest.mark.parametrize("change", ["MENDARI_LOG_KEY", "MENDARI_REGISTRY_LOG_ORIGIN"])
def test_original_preflight_does_not_authorize_different_signing_settings(
    tmp_path: Path, change: str
) -> None:
    changed = "other.example/log" if change.endswith("ORIGIN") else seed(10)
    site = site_at(tmp_path, rules=[{"when": "jobs forks", "settings": {change: changed}}])
    configured(site, **SIGNERS)
    result = site.run("upgrade", "--image", CURRENT)
    assert result.returncode == 1, result.stdout
    assert site.settings()["MENDARI_IMAGE"] == PREVIOUS
    assert not [line for line in site.lines() if line.endswith("-T migrate")]
    assert not (site.backups / ".upgrade").exists()


@pytest.mark.parametrize("prior", [b"", b"from=earlier\nto=previous\nbackup=older.dump\n"])
def test_resume_repairs_interrupted_note_publication_and_retains_the_prior_note(
    tmp_path: Path, prior: bytes
) -> None:
    site = site_at(tmp_path, cut_publication=True)
    note = site.backups / ".upgrade"
    if prior:
        note.write_bytes(prior)
    cut = site.run("upgrade", "--image", CURRENT)
    assert cut.returncode == 1 and site.running() == ["postgres"]
    assert not [line for line in site.lines() if line.endswith("-T migrate")]
    pending = site.backups / ".upgrade-pending"
    original = pending.read_bytes()
    assert (note.read_bytes() if note.exists() else b"") == prior
    site_state(site, calls=[], cut_publication=False)
    assert site.run("start").returncode == 1
    checked = site.run("upgrade", "--resume", "--check")
    assert checked.returncode == 0, checked.stderr
    assert (note.read_bytes() if note.exists() else b"") == prior
    no_switch(site)
    resumed = site.run("upgrade", "--resume")
    assert resumed.returncode == 0, resumed.stderr
    # Repaired, then renewed by a new stopped backup: the store was still at the old marks.
    assert not pending.exists()
    assert json.loads(site.state.read_text())["note_at_migration"] == note.read_text()
    renewed, first_record = install.parse(note.read_text()), install.parse(original.decode())
    assert renewed["prior"] == first_record["prior"]
    assert {**renewed, "backup": "", "sha256": ""} == {**first_record, "backup": "", "sha256": ""}
    assert len(site.made()) == 2 and first_record["backup"] in site.made()
    if prior:
        assert any(path.read_bytes() == prior for path in site.backups.glob(".upgrade-prior-*"))


def test_resume_never_replaces_an_unrelated_note_during_publication(tmp_path: Path) -> None:
    site = site_at(tmp_path, cut_publication=True)
    assert site.run("upgrade", "--image", CURRENT).returncode == 1
    note = site.backups / ".upgrade"
    note.write_text("a different operation")
    site_state(site, calls=[], cut_publication=False)
    assert site.run("upgrade", "--resume").returncode == 1
    assert note.read_text() == "a different operation"
    no_switch(site)
