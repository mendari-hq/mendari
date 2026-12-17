# SPDX-License-Identifier: Apache-2.0
"""A site's continuous archive and the recovery from it, offline: what `mendari-site archive` and
`recover` refuse and in what order they act (against the stand-in `docker` of
`tests/test_deploy.py`, with the real `restore.py`), what the jobs say of an archive that is not
whole, and what the template gives the archiver. The same run for real is
`tests/test_recovery_drill.py`."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_deploy import NEW, SITE, Jobs, Site, first, posix, site_compose

pytestmark = posix

ID = "ab" * 16
PASSWORD = "synthetic-password-before"
TAIL, CHOSEN = "mendari-20261216T140300Z.dump", "mendari-20261216T120000Z.dump"
WINDOW = "2026-12-01T00:00:00Z 2026-12-16T14:03:00Z\n"


def archived(folder: Path, **state: Any) -> Site:
    """A site whose archive is on, in a folder beside it, and whose replays answer with a dump."""
    staged = [
        {"when": "recover stage latest", "out": f"site-archive/1 {TAIL} 1797429780\n"},
        {"when": "recover stage 2026-", "out": f"site-archive/1 {CHOSEN} 1797422400\n"},
        {"when": "recover window", "out": WINDOW},
    ]
    rules = [*state.pop("rules", []), *staged]
    site = Site(folder, image=NEW, rules=rules, copies={TAIL: "3.0", CHOSEN: "3.0"}, **state)
    disk = folder / "disk" / "mendari-archive"
    disk.mkdir(parents=True)
    (disk / "current").write_text("gen-1-1\n")
    with (site.site / ".env").open("a") as env:
        env.write(
            f"SITE_UID={os.getuid()}\nPOSTGRES_PASSWORD={PASSWORD}\nKEPT_BY_THE_OPERATOR=1\n"
            f"SITE_ARCHIVE_DIR={disk}\nSITE_ARCHIVE_ID={ID}\n"
        )
    for name in (TAIL, CHOSEN):
        (site.backups / name).write_text(f"synthetic {name}")
    return site


def lost(site: Site) -> Site:
    state = json.loads(site.state.read_text())
    state.update(database=False, running=["engine", "jobs", "proxy"])
    site.state.write_text(json.dumps(state))
    return site


def unarchived(folder: Path) -> Site:
    site = Site(folder, image=NEW, rules=[{"when": "recover window", "out": WINDOW}])
    with (site.site / ".env").open("a") as env:
        env.write(f"SITE_UID={os.getuid()}\nKEPT_BY_THE_OPERATOR=1\n")
    return site


# -- turning it on and off -------------------------------------------------------------------------


def test_the_archive_is_off_until_a_folder_is_named(tmp_path: Path) -> None:
    site = unarchived(tmp_path)
    assert site.run("start").returncode == 0
    assert "Continuous archive: off" in site.run("archive").stdout
    assert "Continuous archive: off" in site.run("status").stdout
    assert not [line for line in site.lines() if re.search(r"\barchive\b", line)]
    refused = site.run("recover", "--yes")
    assert refused.returncode == 1 and "the continuous archive is not on" in refused.stderr


def test_the_archive_is_turned_on_in_a_folder_of_its_own(tmp_path: Path) -> None:
    site = unarchived(tmp_path)
    before = site.settings()
    disk = tmp_path / "disk"
    disk.mkdir()
    on = site.run("archive", "on", str(disk), "--keep-days", "30")
    assert on.returncode == 0, on.stderr
    store = disk / "mendari-archive"
    assert stat.S_IMODE(store.stat().st_mode) == 0o700
    marker = (store / "ARCHIVE").read_text()
    assert re.fullmatch(r"mendari\.site-archive/1 [0-9a-f]{32}\n", marker)
    added = {
        "SITE_ARCHIVE_DIR": str(store.resolve()),
        "SITE_ARCHIVE_ID": marker.split()[1],
        "SITE_ARCHIVE_KEEP_DAYS": "30",
        "SITE_ARCHIVE_MAX_GB": "50",
    }
    assert site.settings() == {**before, **added}  # every other line as it was
    assert stat.S_IMODE((site.site / ".env").stat().st_mode) == 0o600
    lines = site.lines()
    assert first(lines, "jobs archive-on") < first(lines, "up -d --no-deps archive")
    # What it holds and does not, said where it is turned on.
    assert "It holds everything the database holds" in on.stdout
    assert "An input erased here stays in the archive" in on.stdout
    assert "It does not hold .env or tls/" in on.stdout
    assert "is on the same disk as this install" in on.stderr

    # The same folder again: its archive goes on under its own name.
    assert site.run("archive", "on", str(disk)).returncode == 0
    assert (store / "ARCHIVE").read_text() == marker
    assert site.settings()["SITE_ARCHIVE_KEEP_DAYS"] == "30"

    (store / "current").write_text("gen-1-1\n")
    off = site.run("archive", "off")
    assert off.returncode == 0 and "Delete the folder once nobody needs it" in off.stdout
    assert site.settings() == before and (store / "ARCHIVE").exists()
    assert not (store / "current").exists()
    lines = site.lines()
    assert first(lines, "rm -s -f archive") < first(lines, "jobs archive-off")


@pytest.mark.parametrize(
    ("folder", "said"),
    [
        ("disk", "name a folder by its whole path"),
        ("{tmp}/not-mounted", "Mount the disk first"),
        ("{tmp}/site", "is inside this install"),
        ("{tmp}/site/backups", "is inside this install"),
        ("{tmp}/open", "anyone on this machine can write"),
        ("{tmp}/with a space", "letters, digits and"),
        ("{tmp}/other", "holds something else"),
        ("{tmp}/linked", "is a link"),
    ],
)
def test_a_folder_that_is_not_safe_is_refused(tmp_path: Path, folder: str, said: str) -> None:
    site = unarchived(tmp_path)
    before = (site.site / ".env").read_text()
    for name in ("open", "with a space", "other/mendari-archive", "linked"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "open").chmod(0o777)
    (tmp_path / "other" / "mendari-archive" / "theirs").write_text("x")
    (tmp_path / "linked" / "mendari-archive").symlink_to(tmp_path / "other")
    ran = site.run("archive", "on", folder.format(tmp=tmp_path))
    assert ran.returncode == 1 and said in ran.stderr, ran.stderr
    assert (site.site / ".env").read_text() == before
    assert not (tmp_path / "not-mounted").exists()
    assert not [line for line in site.lines() if line.startswith(("up", "run", "stop"))]


@pytest.mark.parametrize("bound", ["0", "-1", "1.5", "many", "", "100000"])
def test_retention_is_a_whole_number_of_days_or_gigabytes(tmp_path: Path, bound: str) -> None:
    site = unarchived(tmp_path)
    for option in ("--keep-days", "--max-gb"):
        ran = site.run("archive", "on", str(tmp_path), option, bound)
        assert ran.returncode == 1 and "takes a whole number" in ran.stderr


def test_the_engine_serves_when_the_archive_cannot_start(tmp_path: Path) -> None:
    site = archived(tmp_path, rules=[{"when": "up -d --no-deps archive", "status": 1}])
    ran = site.run("start")
    assert ran.returncode == 0 and "Mendari is up" in ran.stdout
    assert "THE CONTINUOUS ARCHIVE DID NOT START" in ran.stderr
    lines = site.lines()
    assert first(lines, r"^up -d --remove-orphans$") < first(lines, "up -d --no-deps archive")


def test_the_archiver_holds_the_least_it_can() -> None:
    services = site_compose()["services"]
    archive, recover = services["archive"], services["recover"]
    assert archive["image"] == recover["image"] == services["postgres"]["image"]
    # Beside the database, with no password given to it; the replay, with no network at all.
    assert archive["network_mode"] == "service:postgres" and recover["network_mode"] == "none"
    for service in (archive, recover):
        assert "env_file" not in service and service["cap_drop"] == ["ALL"]
        assert not [name for name in service["environment"] if "PASSWORD" in name]
        assert service["user"] == "${SITE_UID:-0}:${SITE_GID:-0}"
        (disk,) = [each for each in service["volumes"] if isinstance(each, dict)]
        # A disk that is not mounted is never made by Docker in its place.
        assert disk["bind"]["create_host_path"] is False
        assert disk.get("read_only", False) is (service is recover)
    # Nothing waits for either.
    for name, service in services.items():
        assert not {"archive", "recover"} & set(service.get("depends_on", {})), name


# -- what the jobs say -----------------------------------------------------------------------------


class Watched(Jobs):
    def archive(self, proved: int | None, problem: str = "", gap: str = "") -> None:
        for name, text in (
            (".archive-proved", "" if proved is None else str(int(time.time()) - proved)),
            (".archive-problem", problem),
            (".archive-gap", gap),
        ):
            (self.backups / name).unlink(missing_ok=True)
            if text:
                (self.backups / name).write_text(text + "\n")

    def said(self) -> str | None:
        told = self.backups / ".archive-status"
        return told.read_text().strip() if told.exists() else None


@pytest.mark.parametrize(
    ("proved", "problem", "gap", "said"),
    [
        (5, "", "", None),
        (300, "", "", "what was done in the last 30"),
        (None, "", "", "nothing is archived yet"),
        (5, "a base backup was not taken", "", "a base backup was not taken"),
        (5, "", "A GAP after 2026-12-16T14:03:00Z", "HAS A GAP after 2026-12-16T14:03:00Z"),
    ],
)
def test_the_daily_jobs_fail_by_an_archive_that_is_not_whole(
    tmp_path: Path,
    proved: int | None,
    problem: str,
    gap: str,
    said: str | None,
) -> None:
    jobs = Watched(tmp_path)
    jobs.archive(proved, problem, gap)
    quiet = jobs.run("once")  # off: nothing is asked of it
    assert quiet.returncode == 0 and jobs.said() is None
    ran = jobs.run("once", SITE_ARCHIVE_ID=ID)
    assert ran.returncode == int(said is not None), ran.stderr
    assert jobs.said() == ("failed" if said else "ok")
    if said:
        assert said in ran.stderr and "THE CONTINUOUS ARCHIVE" in ran.stderr
    assert not (jobs.backups / ".archive-gap").exists()  # said by a daily run, once


# -- recovering ------------------------------------------------------------------------------------


def test_a_database_that_is_lost_is_made_again_from_the_archive(tmp_path: Path) -> None:
    site = lost(archived(tmp_path))
    for command in ("start", "backup", "holds"):
        refused = site.run(command)
        assert refused.returncode == 1 and "an empty one would take its place" in refused.stderr
    assert not [line for line in site.lines() if line.startswith("up")]

    ran = site.run("recover", "--to", "2026-12-16T12:00:00Z", "--yes")
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-3000:]
    lines = site.lines()
    order = [
        first(lines, "recover stage 2026-12-16T12:00:00Z"),
        first(lines, "recover stage latest"),
        first(lines, "^stop "),
        first(lines, "rm -s -f archive"),
        first(lines, "^up -d postgres$"),
        first(lines, f"jobs seed {TAIL}"),
        first(lines, f"jobs restore-into mendari_restore_[0-9]+ {CHOSEN}"),
        first(lines, "jobs swap "),
        first(lines, "log reopen --new-log"),
        first(lines, "automation hold --all-orgs"),
        first(lines, "access end-sessions"),
        first(lines, r"^up -d --remove-orphans$"),
        first(lines, "up -d --no-deps archive"),
        first(lines, "system outstanding --cutover"),
    ]
    assert order == sorted(order)
    now = site.settings()
    assert now["POSTGRES_PASSWORD"] != PASSWORD and now["KEPT_BY_THE_OPERATOR"] == "1"
    assert now["POSTGRES_PASSWORD"] not in ran.stdout + ran.stderr  # nor PASSWORD in any call
    assert not [line for line in lines if PASSWORD in line or now["POSTGRES_PASSWORD"] in line]
    assert not (site.backups / ".recover-pending").exists()
    # The archive of the database that was lost ends where it ended.
    assert not (tmp_path / "disk" / "mendari-archive" / "current").exists()


def test_a_database_still_there_gets_another_password_before_the_restore(tmp_path: Path) -> None:
    site = archived(tmp_path)
    asked = site.run("recover", stdin="restore\n")
    assert asked.returncode == 1 and "Type the word recover to go on" in asked.stdout
    assert site.settings()["POSTGRES_PASSWORD"] == PASSWORD
    assert not [line for line in site.lines() if line.startswith("stop")]

    ran = site.run("recover", stdin="recover\n")
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-3000:]
    calls = site.called()
    (changed,) = [call for call in calls if call["line"].startswith("exec -T postgres psql")]
    password = site.settings()["POSTGRES_PASSWORD"]
    assert f"ALTER ROLE mendari PASSWORD '{password}';" in changed["stdin"]
    assert "pg_terminate_backend" in changed["stdin"]
    lines = site.lines()
    assert (
        first(lines, "^stop ") < first(lines, "exec -T postgres psql") < first(lines, "jobs swap")
    )
    assert not [line for line in lines if "jobs seed" in line]
    assert password not in ran.stdout + ran.stderr


@pytest.mark.parametrize(
    ("mode", "at"),
    [
        ("lost", "up -d postgres"),
        ("lost", "jobs seed"),
        ("lost", "jobs restore-into"),
        ("lost", "jobs swap"),
        ("live", "exec -T postgres psql"),
        ("live", "jobs restore-into"),
        ("live", "jobs swap"),
    ],
)
def test_an_unfinished_recovery_starts_nothing_until_it_is_resumed(
    tmp_path: Path, mode: str, at: str
) -> None:
    site = archived(tmp_path, rules=[{"when": at, "status": 1}])
    if mode == "lost":
        lost(site)
    cut = site.run("recover", "--yes")
    assert cut.returncode == 1, cut.stdout
    pending = (site.backups / ".recover-pending").exists()
    if at == "jobs restore-into" and mode == "live":
        # The copy never opened and the database is as it was: it serves again, and the
        # recovery is withdrawn, its new password kept.
        assert not pending and "engine" in site.running()
        assert site.settings()["POSTGRES_PASSWORD"] != PASSWORD
        return
    assert pending and "engine" not in site.running()
    for command in ("start", "upgrade", "backup"):
        refused = site.run(command)
        assert refused.returncode == 1, command
        assert "unfinished" in refused.stderr, refused.stderr
    state = json.loads(site.state.read_text())
    state["rules"] = [rule for rule in state["rules"] if rule["when"] != at]
    site.state.write_text(json.dumps(state))
    resumed = site.run("recover", "--resume")
    assert resumed.returncode == 0, resumed.stdout[-3000:] + resumed.stderr[-3000:]
    assert not (site.backups / ".recover-pending").exists() and "engine" in site.running()
    assert site.run("recover", "--resume").returncode == 1


def test_a_resumed_recovery_refuses_copies_that_changed(tmp_path: Path) -> None:
    site = lost(archived(tmp_path, rules=[{"when": "jobs seed", "status": 1}]))
    assert site.run("recover", "--yes").returncode == 1
    (site.backups / TAIL).write_text("another")
    resumed = site.run("recover", "--resume")
    assert resumed.returncode == 1 and "the archive's copy changed" in resumed.stderr


def test_a_lost_registry_that_signs_is_not_recovered(tmp_path: Path) -> None:
    """What it signed after the archive's last moment cannot be asked of a database that is
    gone, and signing again beside it would fork its log."""
    site = lost(archived(tmp_path))
    with (site.site / ".env").open("a") as env:
        env.write("MENDARI_REGISTRY_LOG_KEY=synthetic\n")
    ran = site.run("recover", "--yes")
    assert ran.returncode == 1 and "this registry signs" in ran.stderr
    assert site.settings()["POSTGRES_PASSWORD"] == PASSWORD
    assert not (site.backups / ".recover-pending").exists()


def test_a_replay_that_fails_changes_nothing(tmp_path: Path) -> None:
    site = archived(tmp_path, rules=[{"when": "recover stage", "status": 1, "err": "damaged"}])
    ran = site.run("recover", "--yes")
    assert ran.returncode == 1 and "Nothing was changed" in ran.stderr
    assert site.settings()["POSTGRES_PASSWORD"] == PASSWORD and "engine" in site.running()


def test_the_archive_says_what_it_holds_and_how_an_erasure_meets_it() -> None:
    words = " ".join((SITE / "archive.sh").read_text().replace("#", " ").split())
    assert "Everything the database holds" in words
    assert "it must be erased again" in words
