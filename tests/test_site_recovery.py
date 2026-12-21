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


def ordinary_restore(folder: Path) -> Site:
    from tests.test_site_upgrade import configured

    site = Site(folder, image=CURRENT, marks="5.0", writers=WRITERS)
    configured(site, **{k: v for k, v in SIGNERS.items() if k.startswith("MENDARI_LOG_")})
    (site.backups / KEPT).write_bytes(b"synthetic site backup")
    return site


def closed(site: Site) -> None:
    pending = site.backups / ".restore-pending"
    assert pending.is_file()
    original = pending.read_bytes()
    before = (site.site / ".env").read_bytes()
    assert "restore --resume" in site.run("status").stdout
    for command in (
        ("start",),
        ("install", "--no-start"),
        ("rollback",),
        ("upgrade", "--image", CURRENT),
        ("upgrade", "--resume"),
        ("restore", KEPT, "--yes"),
        ("restore", "--resume", KEPT),
        ("lift", "1"),
        ("forget", "mendari_before_1"),
    ):
        refused = site.run(*command)
        assert refused.returncode == 1, (command, refused.stdout)
        assert pending.read_bytes() == original
        assert (site.site / ".env").read_bytes() == before
    assert site.running() == ["postgres"]
    assert not any(line.startswith("up ") for line in site.lines())


@pytest.mark.parametrize(
    ("where", "committed"),
    [
        ("jobs swap", False),
        ("jobs swap", True),
        ("log reopen --new-log", False),
        ("log reopen --new-log", True),
        ("mendari.install log-origin", False),
        ("mendari.install log-origin", True),
        ("automation hold", False),
        ("automation hold", True),
        ("access end-sessions", False),
        ("access end-sessions", True),
        ("recovery erasures --apply", False),
        ("recovery erasures --apply", True),
        ("audit checkpoint", True),
        ('audit verify --db "$DATABASE_URL"', False),
        ("restore.py finish", False),
    ],
)
def test_restore_reconciles_each_cut_before_a_normal_start(
    tmp_path: Path, where: str, committed: bool
) -> None:
    import json
    import stat

    site = ordinary_restore(tmp_path)
    site_state(site, erased_since=True)
    site_state(site, rules=[{"when": where, "status": 1, "committed": committed}])
    cut = site.run("restore", KEPT, "--yes")
    assert cut.returncode != 0, cut.stdout
    assert "restore --resume" in cut.stderr and "./mendari-site start" not in cut.stderr
    pending = site.backups / ".restore-pending"
    assert stat.S_IMODE(pending.stat().st_mode) == 0o600
    assert json.loads(site.state.read_text())["intent_at_swap"] == pending.read_text()
    assert not any(SIGNERS[k] in pending.read_text() for k in SIGNERS if k.endswith("KEY"))
    closed(site)
    site_state(site, rules=[], calls=[])
    resumed = site.run("restore", "--resume")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert not pending.exists() and site.running() == sorted(LONG_RUNNING)
    assert not any("jobs restore-into" in line for line in site.lines())
    repeated = [line for line in site.lines() if where in line]
    if committed:
        assert not repeated, repeated
    else:
        assert repeated
    (path,) = site.backups.glob(".restore-*.json")
    receipt = json.loads(path.read_text())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and receipt["status"] == "verified"
    assert receipt["plan"]["name"] == KEPT
    assert receipt["plan"]["origin"] == site.settings()["MENDARI_LOG_ORIGIN"]
    assert receipt["plan"]["origin"] != SIGNERS["MENDARI_LOG_ORIGIN"]
    assert receipt["progress"][-1]["next"] == "ready"
    assert receipt["progress"][-1]["hold"] != "-"
    assert not any(SIGNERS[k] in path.read_text() for k in SIGNERS if k.endswith("KEY"))
    assert site.run("restore", "--resume").returncode == 1


@pytest.mark.parametrize("where", ["mendari.install image", "jobs swap", "access end-sessions"])
def test_a_rollback_resume_can_only_use_its_original_image_pair_and_staged_copy(
    tmp_path: Path, where: str
) -> None:
    site = site_at(tmp_path)
    assert site.run("upgrade", "--image", CURRENT).returncode == 0
    site_state(site, calls=[], rules=[{"when": where, "status": 1, "committed": True}])
    result = site.run("rollback", "--restore", site.note()["backup"], "--yes")
    assert result.returncode == 1 and "restore --resume" in result.stderr
    closed(site)
    site_state(site, rules=[], calls=[])
    resumed = site.run("restore", "--resume")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert site.settings()["MENDARI_IMAGE"] == site.note()["from"]
    assert site.settings()["MENDARI_IMAGE_PREVIOUS"] == CURRENT
    # Until we know which database owns the live name, the probe must
    # be able to inspect the registry mark the newer image introduced.
    first = next(call for call in site.called() if "restore.py inspect" in call["line"])
    assert first["image"] == CURRENT
    assert f"MENDARI_IMAGE={CURRENT} docker compose" in resumed.stdout
    assert not any("restore-into" in line or "install image" in line for line in site.lines())
    assert sum("jobs swap" in line for line in site.lines()) == int(
        where == "mendari.install image"
    )


@pytest.mark.parametrize("changed", ["before", "staged", "after", "none"])
def test_unnamed_registry_preserves_its_original_name_through_restore(
    tmp_path: Path, changed: str
) -> None:
    site = Site(tmp_path, image=CURRENT, marks="5.4", writers=WRITERS)
    (site.backups / KEPT).write_bytes(b"synthetic site backup")
    if changed == "before":
        site_state(site, copy_registry_origin="another.example/registry")
        refused = site.run("restore", KEPT, "--yes")
        assert refused.returncode != 0
        assert not (site.backups / ".restore-pending").exists()
        assert not any("jobs swap" in line for line in site.lines())
        return
    site_state(site, rules=[{"when": "jobs swap", "status": 1, "committed": changed == "after"}])
    stopped = site.run("restore", KEPT, "--yes")
    assert stopped.returncode != 0 and "restore --resume" in stopped.stderr
    if changed != "none":
        site_state(site, copy_registry_origin="another.example/registry")
    site_state(site, rules=[], calls=[])
    resumed = site.run("restore", "--resume")
    if changed == "none":
        assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    else:
        # The database remains available for evidence checks. No writer
        # or front end may start while the identity is uncertain.
        assert resumed.returncode != 0 and site.running() == ["postgres"]
        assert not any("jobs swap" in line or "log reopen" in line for line in site.lines())


@pytest.mark.parametrize(
    "fault",
    [
        "backup",
        "image",
        "origin",
        "registry",
        "oid",
        "kept",
        "marks",
        "evidence",
        "pending",
        "still-running",
        "lost-hold",
        "session-returned",
        "no-result",
    ],
)
def test_no_uncertain_or_unrelated_restore_can_be_completed(tmp_path: Path, fault: str) -> None:
    from tests.test_site_upgrade import configured

    site = ordinary_restore(tmp_path)
    site_state(site, rules=[{"when": "audit checkpoint", "status": 1}])
    cut = site.run("restore", KEPT, "--yes")
    assert cut.returncode != 0 and "restore --resume" in cut.stderr
    site_state(site, rules=[], calls=[])
    if fault == "backup":
        (site.backups / KEPT).write_bytes(b"substituted")
    elif fault == "image":
        site_state(site, ids={CURRENT: "sha256:" + "9" * 64})
    elif fault == "origin":
        configured(site, MENDARI_LOG_ORIGIN="other.example/log")
    elif fault == "registry":
        site_state(site, history="signed")
    elif fault == "oid":
        site_state(site, database_id="123-44")
    elif fault == "kept":
        site_state(site, kept_id="123-45")
    elif fault == "marks":
        site_state(site, marks="5.3")
    elif fault == "evidence":
        (receipt,) = site.backups.glob(".restore-*.json")
        receipt.write_bytes(b"{}")
    elif fault == "pending":
        (site.backups / ".restore-pending").write_bytes(b"{}")
    elif fault == "still-running":
        site_state(site, running=["postgres", "migrate"])
    elif fault == "lost-hold":
        site_state(site, held=False)
    elif fault == "session-returned":
        site_state(site, sessions=True)
    else:
        site_state(site, rules=[{"when": "restore.py inspect"}])
    refused = site.run("restore", "--resume")
    assert refused.returncode != 0 and (site.backups / ".restore-pending").exists()
    assert site.run("start").returncode != 0
    assert not any(
        "log reopen" in line
        or "jobs swap" in line
        or "audit checkpoint" in line
        or line.startswith("up ")
        for line in site.lines()
    )


def test_no_swap_without_a_durable_restore_intent(tmp_path: Path) -> None:
    site = ordinary_restore(tmp_path)
    site_state(site, rules=[{"when": "restore.py prepare", "status": 1}])
    failed = site.run("restore", KEPT, "--yes")
    assert failed.returncode != 0
    assert not any("jobs swap" in line or "install image" in line for line in site.lines())


@pytest.mark.parametrize("where", ["jobs swap", "log reopen", "automation hold", "end-sessions"])
def test_a_success_reply_without_a_committed_result_never_opens_the_start_gate(
    tmp_path: Path, where: str
) -> None:
    site = ordinary_restore(tmp_path)
    site_state(site, rules=[{"when": where}])
    result = site.run("restore", KEPT, "--yes")
    assert result.returncode != 0 and "restore --resume" in result.stderr
    assert site.run("start").returncode != 0
    assert sum(where in line for line in site.lines()) == 1
    assert site.running() == ["postgres"]


def test_a_restore_erases_again_what_the_replaced_database_had_erased(tmp_path: Path) -> None:
    import json

    site = ordinary_restore(tmp_path)
    site_state(site, erased_since=True)
    done = site.run("restore", KEPT, "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    order = [
        next(n for n, line in enumerate(site.lines()) if word in line)
        for word in ("jobs swap", "automation hold", "end-sessions", "erasures --apply", "up -d")
    ]
    assert order == sorted(order)
    checkpoint = next(n for n, line in enumerate(site.lines()) if "audit checkpoint" in line)
    assert order[3] < checkpoint < order[4]
    (path,) = site.backups.glob(".restore-*.json")
    receipt = json.loads(path.read_text())
    assert receipt["plan"]["again"] == "erasures"
    apply = site.lines()[order[3]]
    assert "--anchor" in apply and f"BACKUP_END={receipt['plan']['audit']}" in apply
    # The two commands can fail where nothing before had to read what is damaged.
    assert "Where one fails" in done.stdout and "go by your own record" in done.stdout
    steps = [one["next"] for one in receipt["progress"]]
    assert steps[-3:] == ["erasures", "checkpoint", "ready"]
    assert receipt["progress"][-1]["audit"].startswith("11:")
    assert "was erased again" in done.stdout and "inputs erased on request" not in done.stdout
    assert "daily retention run empties them again" in done.stdout


@pytest.mark.parametrize("journal", [False, True])
def test_a_restore_that_brings_back_what_was_lost_ends_and_lists_it(
    tmp_path: Path, journal: bool
) -> None:
    """Rows gone with no event, which can be why somebody restores: never a reason to stop, nor
    to erase them before a person has said which it was."""
    import json

    from tests.test_site_upgrade import configured

    site = ordinary_restore(tmp_path)
    site_state(site, lost_since=True)
    if journal:
        configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
        site_state(site, enrolled=True)
    done = site.run("restore", KEPT, "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert site.running() == sorted(LONG_RUNNING)
    assert "NOT IN THE DATABASE THAT WAS KEPT" in done.stdout
    (path,) = site.backups.glob(".restore-*.json")
    listing = next(line for line in done.stdout.splitlines() if "--check --json" in line)
    assert f"--anchor {json.loads(path.read_text())['plan']['audit']} " in listing
    assert "postgres:5432/mendari_before_" in done.stdout
    assert "by hand" not in done.stderr


@pytest.mark.parametrize("table", ["notes", "decision_inputs", "written_items", "audit_events"])
def test_a_restore_made_because_the_database_is_damaged_ends(tmp_path: Path, table: str) -> None:
    """A damaged page is a main reason to restore. What its audit trail names is erased again; one
    that cannot be read says nothing, and the end says that what was erased is back."""
    site = ordinary_restore(tmp_path)
    site_state(site, erased_since=True, damaged=table)
    done = site.run("restore", KEPT, "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert site.running() == sorted(LONG_RUNNING)
    silent = table == "audit_events"
    assert any("erasures --apply" in line for line in site.lines()) is not silent
    assert ("WHAT WAS ERASED AFTER THE BACKUP IS BACK" in done.stdout) is silent
    assert ("THE DATABASE THAT WAS KEPT IS DAMAGED" in done.stdout) is not silent


@pytest.mark.parametrize(
    ("found", "says"),
    [
        ({"put_back": True, "erased_since": True}, "WAS ITSELF PUT BACK"),
        ({"unrelated": True}, "WHAT WAS ERASED AFTER THE BACKUP IS BACK"),
        ({"lost_since": True}, "NOT IN THE DATABASE THAT WAS KEPT"),
        ({"uncounted": True}, "WHICH CANNOT BE TOLD"),
    ],
)
def test_what_is_back_is_said_before_a_start_that_can_fail(
    tmp_path: Path, found: dict[str, bool], says: str
) -> None:
    """`start` then serves, and knows nothing of the restore."""
    site = ordinary_restore(tmp_path)
    site_state(site, **found, rules=[{"when": "up -d", "status": 1}])
    failed = site.run("restore", KEPT, "--yes")
    assert failed.returncode == 1 and "./mendari-site start" in failed.stderr
    assert says in failed.stdout and "is above" in failed.stderr
    site_state(site, rules=[])
    done = site.run("start")
    assert done.returncode == 0 and site.running() == sorted(LONG_RUNNING)


def test_a_kept_database_with_nothing_after_the_backup_is_not_said_to_be_put_back(
    tmp_path: Path,
) -> None:
    """A quiet site that restores its latest backup."""
    site = ordinary_restore(tmp_path)
    site_state(site, quiet=True)
    done = site.run("restore", KEPT, "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "HAS NOTHING AFTER THAT BACKUP" in done.stdout
    assert "PUT BACK" not in done.stdout and "mendari_before_ database" not in done.stdout


def test_a_restore_with_nothing_erased_since_goes_straight_to_its_checkpoint(
    tmp_path: Path,
) -> None:
    site = ordinary_restore(tmp_path)
    done = site.run("restore", KEPT, "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not any("erasures --apply" in line for line in site.lines())
    assert "NOT IN THE DATABASE THAT WAS KEPT" not in done.stdout


def test_a_backup_of_another_database_restores_and_says_nothing_was_erased_again(
    tmp_path: Path,
) -> None:
    """A new machine's first restore replaces a database that shares no history with it."""
    site = ordinary_restore(tmp_path)
    site_state(site, unrelated=True)
    done = site.run("restore", KEPT, "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not any("erasures --apply" in line for line in site.lines())
    assert (
        "not matched to the backup's history" in done.stdout
        and "inputs erased on request" in done.stdout
    )


@pytest.mark.parametrize("kept", ["another database's", "the same store's"])
def test_a_restore_asks_the_recovery_journal_before_its_checkpoint(
    tmp_path: Path, kept: str
) -> None:
    """Configured and enrolled, what no kept database says was erased is erased again too, a cut
    of that step resumes, and the last message says where it was read."""
    from tests.test_site_upgrade import configured

    site = ordinary_restore(tmp_path)
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    site_state(site, enrolled=True, unrelated=kept == "another database's")
    site_state(site, rules=[{"when": "recovery erasures --apply", "status": 1}])
    cut = site.run("restore", KEPT, "--yes")
    assert cut.returncode == 1 and "recovery journal" in cut.stderr
    assert site.running() == ["postgres"]
    site_state(site, rules=[], calls=[])
    done = site.run("restore", "--resume")
    assert done.returncode == 0, done.stdout + done.stderr
    lines = site.lines()
    again, checkpoint = (
        next(n for n, line in enumerate(lines) if word in line)
        for word in ("erasures --apply", "audit checkpoint")
    )
    assert again < checkpoint and "--from" not in lines[again]
    assert "as the recovery journal has it" in done.stdout
    assert "inputs erased on request" not in done.stdout


@pytest.mark.parametrize("where", ["recovery erasures --apply", "audit checkpoint"])
def test_a_restore_cut_after_the_journals_erasures_is_resumed(tmp_path: Path, where: str) -> None:
    """The journal's erasures are chained in the step `checkpoint`: cut after them, the step is the
    same and the chain's last event is not."""
    import json

    from tests.test_site_upgrade import configured

    site = ordinary_restore(tmp_path)
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    cut = {"when": where, "status": 1, "committed": where != "audit checkpoint"}
    site_state(site, enrolled=True, unrelated=True, rules=[cut])
    assert site.run("restore", KEPT, "--yes").returncode == 1
    site_state(site, rules=[])
    done = site.run("restore", "--resume")
    assert done.returncode == 0, done.stdout + done.stderr
    (path,) = site.backups.glob(".restore-*.json")
    progress = json.loads(path.read_text())["progress"]
    assert [one["next"] for one in progress][-3:] == ["checkpoint", "checkpoint", "ready"]
    assert [one["audit"].split(":")[0] for one in progress][-3:] == ["10", "11", "11"]


def test_a_checkpoint_step_whose_chain_went_back_is_not_resumed(tmp_path: Path) -> None:
    from tests.test_site_upgrade import configured

    site = ordinary_restore(tmp_path)
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    cut = {"when": "audit checkpoint", "status": 1}
    site_state(site, enrolled=True, unrelated=True, rules=[cut])
    assert site.run("restore", KEPT, "--yes").returncode == 1
    assert site.run("restore", "--resume").returncode == 1  # it is seen at 11
    site_state(site, rules=[], erased_again=False)
    stopped = site.run("restore", "--resume")
    assert stopped.returncode == 1 and "went backwards" in stopped.stderr


@pytest.mark.parametrize("kept", ["another database's", "the same store's"])
def test_a_backup_from_before_the_journal_is_said_to_be(tmp_path: Path, kept: str) -> None:
    """What was erased between the two is in no journal: only the database that was kept, where it
    is this store's, has it."""
    from tests.test_site_upgrade import configured

    site = ordinary_restore(tmp_path)
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    site_state(site, enrolled=True, begun_after=True, unrelated=kept == "another database's")
    done = site.run("restore", KEPT, "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "as the recovery journal has it" not in done.stdout
    before = "FROM BEFORE THE RECOVERY JOURNAL" in done.stdout
    assert before == (kept == "another database's")
    assert before or "from the database that was kept" in done.stdout
    (path,) = site.backups.glob(".restore-*.json")
    import json

    asked = next(line for line in site.lines() if "--anchor" in line)
    assert f"BACKUP_END={json.loads(path.read_text())['plan']['audit']}" in asked


@pytest.mark.parametrize("journal", [None, "ok", "begun_after", "untold"])
def test_a_kept_database_that_was_itself_put_back_is_not_said_to_have_all(
    tmp_path: Path, journal: str | None
) -> None:
    """Restored twice, or seeded from the archive: an erasure can be in neither of the two."""
    from tests.test_site_upgrade import configured

    site = ordinary_restore(tmp_path)
    site_state(site, put_back=True, erased_since=True)
    if journal is not None:
        configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
        site_state(site, enrolled=True, **({} if journal == "ok" else {journal: True}))
    done = site.run("restore", KEPT, "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "from the database that was kept" not in done.stdout
    says = {
        None: "WAS ITSELF PUT BACK",
        "ok": "as the recovery journal has it",
        "begun_after": "IS FROM BEFORE THE RECOVERY JOURNAL",
        "untold": "MAY BE FROM BEFORE THE RECOVERY JOURNAL",
    }
    assert [one for one, words in says.items() if words in done.stdout] == [journal]


def test_status_says_that_the_journal_cannot_be_asked(tmp_path: Path) -> None:
    from tests.test_site_upgrade import configured

    site = Site(tmp_path, image=CURRENT, previous=OTHER, marks="5.4", writers=WRITERS)
    assert "Recovery journal" not in site.run("status").stdout
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    site_state(site, enrolled=True)
    assert "Recovery journal: ok" in site.run("status").stdout
    for state in ("unavailable", ""):
        site_state(site, journal=state)
        said = site.run("status")
        assert said.returncode == 0 and "Recovery journal: NOT CONFIRMED" in said.stdout


@pytest.mark.parametrize("ready", ["ready", "degraded"])
def test_status_says_that_the_engine_keeps_no_journal(tmp_path: Path, ready: str) -> None:
    """After a rollback to a release from before it: erasures are made, and it has no command to
    put anything right with."""
    from tests.test_site_upgrade import configured

    site = Site(tmp_path, image=CURRENT, previous=OTHER, marks="5.4", writers=WRITERS)
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    before = [{"when": "core.recovery.lane", "status": 1}]
    site_state(site, journal="none", readiness=ready, rules=before)
    said = site.run("status").stdout
    assert "Recovery journal: NOT KEPT" in said and "ERASURES ARE MADE" in said
    assert "may be refused" not in said and "recovery erasures" not in said


def test_status_says_that_the_engine_was_started_before_the_journal_was_set(tmp_path: Path) -> None:
    """Its release can keep one, and it was not started again: the database refuses its erasures
    once enrolled. What it needs is a start, and no backup is to be deleted."""
    from tests.test_site_upgrade import configured

    site = Site(tmp_path, image=CURRENT, previous=OTHER, marks="5.4", writers=WRITERS)
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    site_state(site, journal="none")
    said = site.run("status").stdout
    assert "Recovery journal: NOT IN USE" in said and "EVERY ERASURE IS REFUSED" in said
    assert "./mendari-site start" in said
    assert "ERASURES ARE MADE" not in said and "delete" not in said


def test_a_refused_empty_database_is_pointed_to_a_restore(tmp_path: Path) -> None:
    site = Site(tmp_path, image=CURRENT, previous=OTHER, marks="5.4", writers=WRITERS)
    site_state(site, database_check="erasures_pending", readiness="unready")
    said = site.run("status").stdout
    assert "new and empty" in said and "./mendari-site restore <backup>" in said


@pytest.mark.parametrize("step", ["erasures", "checkpoint"])
def test_a_journal_lost_in_a_restore_is_acknowledged_before_anything_is_erased_by_hand(
    tmp_path: Path, step: str
) -> None:
    from tests.test_site_upgrade import configured

    site = ordinary_restore(tmp_path)
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    site_state(site, enrolled=True, rules=[{"when": "recovery erasures --apply", "status": 1}])
    site_state(site, erased_since=step == "erasures")
    said = site.run("restore", KEPT, "--yes").stderr
    assert "--acknowledge" in said and "Erase nothing by hand before the restore has ended" in said


@pytest.mark.parametrize("journal", [False, True])
def test_a_rollback_to_a_release_with_no_journal_says_what_that_loses(
    tmp_path: Path, journal: bool
) -> None:
    from tests.test_site_upgrade import configured

    site = Site(tmp_path, image=CURRENT, previous=OTHER, marks="5.4", writers=WRITERS)
    configured(site, MENDARI_RECOVERY_CUSTODIAN="https://custodian.example:8443")
    knows = [] if journal else [{"when": "core.recovery.lane", "image": OTHER, "status": 1}]
    site_state(site, rules=knows)
    done = site.run("rollback")
    assert done.returncode == 0, done.stderr
    assert (f"{OTHER} KEEPS NO RECOVERY JOURNAL" in done.stdout) is not journal


@pytest.mark.parametrize("state", ["ok", "erasures_pending", "erasures_unknown"])
def test_a_start_says_where_the_engine_answers_no_request(tmp_path: Path, state: str) -> None:
    site = Site(tmp_path, image=CURRENT, previous=OTHER, marks="5.4", writers=WRITERS)
    site_state(site, database_check=state, readiness="ready" if state == "ok" else "unready")
    for command in ("start", "status", "rollback"):
        done = site.run(command)
        assert done.returncode == 0, done.stderr
        assert (f"ANSWERS NO REQUEST YET ({state})" in done.stdout) is (state != "ok"), command
        how = {"erasures_pending": "--apply", "erasures_unknown": "--check"}.get(state, "Image")
        assert how in done.stdout or state == "ok"


def test_a_restore_says_before_it_is_confirmed_that_it_erases_again(tmp_path: Path) -> None:
    site = ordinary_restore(tmp_path)
    said = site.run("restore", KEPT, stdin="no\n").stdout
    assert "erased again before anything is served" in said and "until you erase" not in said


def test_a_restore_says_first_which_release_erases_nothing_again(tmp_path: Path) -> None:
    """The scripts can be newer than the release that runs, as after a rollback, and no container
    is run before the word to ask it."""
    site = ordinary_restore(tmp_path)
    said = " ".join(site.run("restore", KEPT, stdin="no\n").stdout.split())
    assert "(0.6.0 and earlier) erases nothing again: it is back until you do." in said


def test_without_an_enrolment_no_event_may_follow_the_sign_out(tmp_path: Path) -> None:
    site = ordinary_restore(tmp_path)
    site_state(site, unrelated=True)
    site_state(site, rules=[{"when": "access end-sessions", "status": 1, "committed": True}])
    assert site.run("restore", KEPT, "--yes").returncode == 1
    site_state(site, rules=[], erased_again=True)
    stopped = site.run("restore", "--resume")
    assert stopped.returncode == 1 and "unexpected event after the restore" in stopped.stderr


@pytest.mark.parametrize(
    "odd", [{"again_by": "dpo@site.example"}, {"again_kind": "note.erased"}, {"again_kind": "x"}]
)
def test_an_event_the_replaced_database_does_not_imply_stops_the_restore(
    tmp_path: Path, odd: dict[str, str]
) -> None:
    site = ordinary_restore(tmp_path)
    site_state(site, erased_since=True, **odd)
    stopped = site.run("restore", KEPT, "--yes")
    assert stopped.returncode == 1 and "unexpected event after the restore" in stopped.stderr
    assert site.running() == ["postgres"]


def test_a_rollback_is_not_planned_to_erase_again_and_says_what_to_repeat(tmp_path: Path) -> None:
    """The older image has no such command, and the newer one's mark is refused there."""
    import json

    site = site_at(tmp_path)
    assert site.run("upgrade", "--image", CURRENT).returncode == 0
    site_state(site, calls=[], erased_since=True)
    done = site.run("rollback", "--restore", site.note()["backup"], "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not any("recovery erasures" in line for line in site.lines())
    assert "inputs erased on request" in done.stdout
    assert "NOTHING THAT WAS ERASED AFTER THAT BACKUP WAS ERASED AGAIN" in done.stdout
    (path,) = site.backups.glob(".restore-*.json")
    assert "again" not in json.loads(path.read_text())["plan"]


def test_a_restore_staged_before_the_step_existed_resumes_without_it(tmp_path: Path) -> None:
    """Its record keeps the steps it was confirmed with (`site-restore/2`)."""
    import json

    site = ordinary_restore(tmp_path)
    site_state(site, erased_since=True)
    site_state(site, rules=[{"when": "automation hold", "status": 1}])
    assert site.run("restore", KEPT, "--yes").returncode == 1
    pending = site.backups / ".restore-pending"
    older = pending.read_text().replace("site-restore/4", "site-restore/2")
    assert older != pending.read_text()
    pending.write_text(older)
    (path,) = site.backups.glob(".restore-*.json")
    receipt = json.loads(path.read_text())
    assert receipt["plan"].pop("again") == "erasures"
    path.write_text(json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n")
    site_state(site, rules=[], calls=[])
    resumed = site.run("restore", "--resume")
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert not any("recovery erasures" in line for line in site.lines())
    assert "inputs erased on request" in resumed.stdout
